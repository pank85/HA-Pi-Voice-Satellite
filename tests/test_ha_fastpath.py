"""Tests for the direct Home Assistant fast path."""

import httpx
import pytest

from hermes_voice_satellite.ha_fastpath import (
    HACommand,
    HAEntity,
    HAFastPath,
    _normalize,
    parse_ha_command,
    resolve_entity,
)
from hermes_voice_satellite.services import ServiceError

STATES = [
    {"entity_id": "light.spot_bouda", "attributes": {"friendly_name": "Σποτ Βούδας"}},
    {"entity_id": "light.salon", "attributes": {"friendly_name": "Φως σαλονιού"}},
    {"entity_id": "light.rail_dining", "attributes": {"friendly_name": "Ράγα τραπεζαρίας"}},
    {"entity_id": "switch.priza", "attributes": {"friendly_name": "Πρίζα γραφείου"}},
    {"entity_id": "cover.rolo_salon", "attributes": {"friendly_name": "Ρολό σαλονιού"}},
    {"entity_id": "sensor.temp", "attributes": {"friendly_name": "Θερμοκρασία"}},
]


def _transport(requests: list[httpx.Request], service_status: int = 200) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/api/states":
            return httpx.Response(200, json=STATES)
        if request.url.path.startswith("/api/services/"):
            return httpx.Response(service_status, json=[])
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def _client(requests: list[httpx.Request], service_status: int = 200) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=_transport(requests, service_status))


def test_normalize_strips_accents_and_case():
    assert _normalize("  Σποτ Βούδας ") == "σποτ βουδας"


@pytest.mark.parametrize(
    "text,expected",
    [
        ("άναψε το φως βούδα", HACommand("", "turn_on", "φως βουδα")),
        ("σβήσε το φως βούδα", HACommand("", "turn_off", "φως βουδα")),
        ("turn on the office lamp", HACommand("", "turn_on", "office lamp")),
        ("ανέβασε το ρολό σαλονιού", HACommand("cover", "open_cover", "ρολο σαλονιου")),
        ("κατέβασε το ρολό σαλονιού", HACommand("cover", "close_cover", "ρολο σαλονιου")),
        ("ρολό σαλονιού στο 80%", HACommand("cover", "set_cover_position", "σαλονιου", 80)),
        ("βάλε το ρολό στο 40 τοις εκατό", HACommand("cover", "set_cover_position", "", 40)),
        ("τι καιρός κάνει", None),
        ("", None),
    ],
)
def test_parse_ha_command(text, expected):
    assert parse_ha_command(text) == expected


def test_resolve_entity_exact_and_fuzzy():
    command = parse_ha_command("άναψε το σποτ βούδα")
    assert command is not None
    entity = resolve_entity(command, [HAEntity(e["entity_id"], e["attributes"]["friendly_name"], e["entity_id"].split(".")[0]) for e in STATES])
    assert entity is not None and entity.entity_id == "light.spot_bouda"


def test_resolve_entity_ambiguous_returns_none():
    entities = [HAEntity("light.a", "Φως σαλονιού Α", "light"), HAEntity("light.b", "Φως σαλονιού Β", "light")]
    command = HACommand("", "turn_on", "φως σαλονιου")
    assert resolve_entity(command, entities) is None


def test_resolve_entity_wrong_domain_returns_none():
    entities = [HAEntity("cover.rolo", "Ρολό σαλονιού", "cover")]
    command = HACommand("", "turn_on", "ρολό σαλονιού")
    assert resolve_entity(command, entities) is None


def test_resolve_entity_low_score_returns_none():
    entities = [HAEntity("light.a", "Κουζίνα", "light")]
    command = HACommand("", "turn_on", "μπάνιο")
    assert resolve_entity(command, entities) is None


@pytest.mark.parametrize("text,service,entity", [
    ("Αναψέ το σπότ βόδα", "turn_on", "light.spot_bouda"),
    ("Σβήσε το σπονδ βούδα", "turn_off", "light.spot_bouda"),
    ("Σβήστε τη ράγα τραπεζαρίας", "turn_off", "light.rail_dining"),
])
async def test_real_transcripts_call_expected_device(text, service, entity):
    requests = []
    async with _client(requests) as client:
        reply = await HAFastPath("http://ha.local:8123", "tok", http_client=client).handle(text)
    assert reply is not None
    calls = [request for request in requests if request.url.path.startswith("/api/services/")]
    assert len(calls) == 1
    assert calls[0].url.path == f"/api/services/light/{service}"
    import json
    assert json.loads(calls[0].content)["entity_id"] == entity


@pytest.mark.parametrize("verb,service", [
    ("άναψε", "turn_on"), ("ανάψτε", "turn_on"), ("άνοιξε", "turn_on"), ("ανοίξτε", "turn_on"),
    ("σβήσε", "turn_off"), ("σβήστε", "turn_off"), ("σβήσετε", "turn_off"), ("κλείσε", "turn_off"), ("κλείστε", "turn_off"),
])
def test_greek_imperatives_require_word_boundary(verb, service):
    assert parse_ha_command(f"{verb} το φως") == HACommand("", service, "φως")
    assert parse_ha_command(f"{verb}xyz το φως") is None


def test_different_room_does_not_match_through_generic_device_word():
    command = HACommand("", "turn_on", "lamp bedroom")
    assert resolve_entity(command, [HAEntity("light.x", "lamp bathroom", "light")]) is None


def test_distorted_names_remain_ambiguous():
    entities = [HAEntity("light.a", "Σποτ Βούδας", "light"), HAEntity("light.b", "Σποτ Βούδα", "light")]
    command = parse_ha_command("Σβήσε το σπονδ βούδα")
    assert resolve_entity(command, entities) is None


@pytest.mark.asyncio
async def test_handle_turn_on_calls_service_and_speaks_confirmation():
    requests: list[httpx.Request] = []
    fastpath = HAFastPath("http://ha.local:8123", "tok", http_client=_client(requests))
    reply = await fastpath.handle("άναψε το σποτ βούδα")
    assert reply == "Έτοιμο, άναψα το Σποτ Βούδας."
    service = [r for r in requests if r.url.path.startswith("/api/services/")][0]
    assert service.url.path == "/api/services/light/turn_on"
    assert service.headers["Authorization"] == "Bearer tok"
    assert service.content


@pytest.mark.asyncio
async def test_handle_cover_position_sends_position():
    requests: list[httpx.Request] = []
    fastpath = HAFastPath("http://ha.local:8123", "tok", http_client=_client(requests))
    reply = await fastpath.handle("ρολό σαλονιού στο 80%")
    assert reply == "Έτοιμο, ρύθμισα το Ρολό σαλονιού στο 80 τοις εκατό."
    service = [r for r in requests if r.url.path.startswith("/api/services/")][0]
    assert service.url.path == "/api/services/cover/set_cover_position"
    assert service.read() == b'{"entity_id":"cover.rolo_salon","position":80}'


@pytest.mark.asyncio
async def test_handle_falls_back_when_nothing_matches():
    requests: list[httpx.Request] = []
    fastpath = HAFastPath("http://ha.local:8123", "tok", http_client=_client(requests))
    assert await fastpath.handle("τι καιρός κάνει") is None
    assert await fastpath.handle("άναψε το ασανσέρ") is None
    assert not [r for r in requests if r.url.path.startswith("/api/services/")]


@pytest.mark.asyncio
async def test_handle_service_failure_raises_service_error():
    fastpath = HAFastPath(
        "http://ha.local:8123", "tok", http_client=_client([], service_status=500)
    )
    with pytest.raises(ServiceError):
        await fastpath.handle("άναψε το σποτ βούδα")

@pytest.mark.parametrize("text,service,target", [
    ("turn the office lamp on", "turn_on", "office lamp"),
    ("switch the office lamp off", "turn_off", "office lamp"),
    ("please turn on the office lamp", "turn_on", "office lamp"),
    ("turn off the kitchen lights please", "turn_off", "kitchen lights"),
])
def test_english_on_off_variants(text, service, target):
    assert parse_ha_command(text) == HACommand("", service, target)

def test_english_generic_device_matching():
    command = parse_ha_command("turn on the bedroom bulbs")
    assert resolve_entity(command, [HAEntity("light.bedroom", "Bedroom lamp", "light")]).entity_id == "light.bedroom"

@pytest.mark.parametrize("text", ["turn the light on and off", "turn on the light off", "turn on", "turn offbeat"])
def test_english_unsafe_or_incomplete_commands_fall_back(text):
    assert parse_ha_command(text) is None

@pytest.mark.parametrize("text,expected", [
    ("turn on the bedroom light to 50 percent", None),
    ("turn on the cover bedroom to 50 percent", HACommand("cover", "set_cover_position", "bedroom", 50)),
])
def test_english_percent_commands_do_not_become_on_off_commands(text, expected):
    assert parse_ha_command(text) == expected
