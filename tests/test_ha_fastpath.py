"""Tests for the direct Home Assistant fast path."""

import json

import httpx
import pytest

from ha_pi_voice_satellite.ha_fastpath import (
    HACommand,
    HAEntity,
    HAFastPath,
    HAKeywords,
    _normalize,
    fetch_entity_aliases,
    parse_ha_command,
    resolve_entity,
)
from ha_pi_voice_satellite.services import ServiceError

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
        ("άναψε το φωτιστικό της τραπεζαρίας", HACommand("", "turn_on", "φωτιστικο τραπεζαριας")),
        ("άναψε το φωτιστικό του σαλονιού", HACommand("", "turn_on", "φωτιστικο σαλονιου")),
        ("Ανάψω το φως τραπεζαρίας.", HACommand("", "turn_on", "φως τραπεζαριας")),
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


def test_resolve_entity_ignores_spoken_articles():
    entities = [HAEntity("switch.dining_light", "Φωτιστικό τραπεζαρίας", "switch")]
    command = HACommand("", "turn_on", "φωτιστικό της τραπεζαρίας")
    entity = resolve_entity(command, entities)
    assert entity is not None and entity.entity_id == "switch.dining_light"


def test_resolve_entity_spoken_light_word_matches_named_light():
    entities = [
        HAEntity("switch.dining_light", "Φωτιστικό τραπεζαρίας", "switch"),
        HAEntity("switch.dining_rail", "Ραγα Τραπεζαρίας", "switch"),
        HAEntity("cover.dining_cover", "Ρολό τραπεζαρίας", "cover"),
    ]
    entity = resolve_entity(HACommand("", "turn_on", "φως τραπεζαρίας"), entities)
    assert entity is not None and entity.entity_id == "switch.dining_light"


def test_resolve_entity_spoken_light_word_ambiguous_returns_none():
    entities = [
        HAEntity("switch.a", "Φωτιστικό τραπεζαρίας Α", "switch"),
        HAEntity("switch.b", "Φωτιστικό τραπεζαρίας Β", "switch"),
    ]
    assert resolve_entity(HACommand("", "turn_on", "φως τραπεζαρίας"), entities) is None


def test_resolve_entity_merged_stt_token_matches_two_name_words():
    entities = [
        HAEntity("switch.dining_light", "Φωτιστικό τραπεζαρίας", "switch"),
        HAEntity("switch.dining_rail", "Ραγα Τραπεζαρίας", "switch"),
    ]
    entity = resolve_entity(HACommand("", "turn_on", "φωστραπεζαρίες"), entities)
    assert entity is not None and entity.entity_id == "switch.dining_light"


def test_resolve_entity_ambiguous_returns_none():
    entities = [HAEntity("light.a", "Φως σαλονιού Α", "light"), HAEntity("light.b", "Φως σαλονιού Β", "light")]
    command = HACommand("", "turn_on", "φως σαλονιου")
    assert resolve_entity(command, entities) is None


def test_resolve_entity_cover_matches_onoff_command():
    entities = [HAEntity("cover.rolo", "Ρολό σαλονιού", "cover")]
    command = HACommand("", "turn_on", "ρολό σαλονιού")
    entity = resolve_entity(command, entities)
    assert entity is not None and entity.entity_id == "cover.rolo"


def test_resolve_entity_english_onoff_cover():
    entities = [HAEntity("cover.office", "Office Shutter", "cover")]
    command = HACommand("", "turn_on", "office shutter")
    entity = resolve_entity(command, entities)
    assert entity is not None and entity.entity_id == "cover.office"


def test_resolve_entity_plain_onoff_still_matches_lights():
    entities = [HAEntity("light.salon", "Φως σαλονιού", "light"), HAEntity("cover.rolo", "Ρολό σαλονιού", "cover")]
    command = HACommand("", "turn_on", "φως σαλονιου")
    entity = resolve_entity(command, entities)
    assert entity is not None and entity.entity_id == "light.salon"


def test_resolve_entity_no_target_ignores_covers_for_onoff():
    entities = [HAEntity("cover.rolo", "Ρολό σαλονιού", "cover")]
    assert resolve_entity(HACommand("", "turn_on", ""), entities) is None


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
@pytest.mark.parametrize("text,service,reply", [
    ("άναψε το ρολό σαλονιού", "open_cover", "Έτοιμο, άνοιξα το Ρολό σαλονιού."),
    ("σβήσε το ρολό σαλονιού", "close_cover", "Έτοιμο, έκλεισα το Ρολό σαλονιού."),
    ("άνοιξε το ρολό σαλονιού", "open_cover", "Έτοιμο, άνοιξα το Ρολό σαλονιού."),
    ("κλείσε το ρολό σαλονιού", "close_cover", "Έτοιμο, έκλεισα το Ρολό σαλονιού."),
])
async def test_handle_onoff_words_open_and_close_cover(text, service, reply):
    requests: list[httpx.Request] = []
    async with _client(requests) as client:
        result = await HAFastPath("http://ha.local:8123", "tok", http_client=client).handle(text)
    assert result == reply
    calls = [r for r in requests if r.url.path.startswith("/api/services/")]
    assert len(calls) == 1
    assert calls[0].url.path == f"/api/services/cover/{service}"
    assert json.loads(calls[0].content)["entity_id"] == "cover.rolo_salon"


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


def test_custom_keywords_replace_the_defaults():
    keywords = HAKeywords(on_words=("fire up",), off_words=())
    assert parse_ha_command("fire up the lamp", keywords) == HACommand("", "turn_on", "lamp")
    assert parse_ha_command("άναψε το φως", keywords) is None
    assert parse_ha_command("σβήσε το φως", keywords) is None


def test_custom_generic_words_change_matching():
    entities = [HAEntity("light.bedroom", "Bedroom lamp", "light")]
    command = HACommand("", "turn_on", "bedroom lamp")
    narrow = resolve_entity(command, entities, generic_words=frozenset({"lamp"}))
    broad = resolve_entity(command, entities, generic_words=frozenset())
    assert narrow is not None and narrow.entity_id == "light.bedroom"
    assert broad is not None


def test_assist_alias_matches_like_a_friendly_name():
    entities = [HAEntity("light.spot", "Σποτ Βούδας", "light", aliases=("βοηθός φωτός",))]
    command = HACommand("", "turn_on", "βοηθός φωτός")
    matched = resolve_entity(command, entities)
    assert matched is not None and matched.entity_id == "light.spot"


def test_alias_can_be_ambiguous():
    entities = [
        HAEntity("light.a", "Λάμπα Α", "light", aliases=("γωνία",)),
        HAEntity("light.b", "Λάμπα Β", "light", aliases=("γωνία",)),
    ]
    assert resolve_entity(HACommand("", "turn_on", "γωνία"), entities) is None


@pytest.mark.asyncio
async def test_handle_matches_registry_alias():
    requests: list[httpx.Request] = []

    async def aliases() -> dict[str, tuple[str, ...]]:
        return {"light.spot_bouda": ("γωνιακό σποτ",)}

    fastpath = HAFastPath(
        "http://ha.local:8123", "tok", http_client=_client(requests), registry_aliases=aliases
    )
    reply = await fastpath.handle("άναψε το γωνιακό σποτ")
    assert reply == "Έτοιμο, άναψα το Σποτ Βούδας."


@pytest.mark.asyncio
async def test_registry_alias_failure_falls_back_to_friendly_names():
    requests: list[httpx.Request] = []

    async def broken() -> dict[str, tuple[str, ...]]:
        raise OSError("websocket unavailable")

    fastpath = HAFastPath(
        "http://ha.local:8123", "tok", http_client=_client(requests), registry_aliases=broken
    )
    reply = await fastpath.handle("άναψε το σποτ βούδα")
    assert reply == "Έτοιμο, άναψα το Σποτ Βούδας."


@pytest.mark.asyncio
async def test_handle_uses_entity_provider_instead_of_ha_states():
    requests: list[httpx.Request] = []

    async def provider() -> list[HAEntity]:
        return [HAEntity("light.spot_bouda", "Σποτ Βούδας", "light")]

    fastpath = HAFastPath(
        "http://ha.local:8123", "tok", http_client=_client(requests), entity_provider=provider
    )
    reply = await fastpath.handle("άναψε το σποτ βούδα")
    assert reply == "Έτοιμο, άναψα το Σποτ Βούδας."
    assert not [request for request in requests if request.url.path == "/api/states"]


class _FakeSocket:
    def __init__(self, replies: list[str]) -> None:
        self._replies = list(replies)
        self.sent: list[str] = []

    async def recv(self) -> str:
        return self._replies.pop(0)

    async def send(self, payload: str) -> None:
        self.sent.append(payload)

    async def __aenter__(self) -> "_FakeSocket":
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


@pytest.mark.asyncio
async def test_fetch_entity_aliases_parses_registry(monkeypatch):
    socket = _FakeSocket(
        [
            json.dumps({"type": "auth_required"}),
            json.dumps({"type": "auth_ok"}),
            json.dumps(
                {
                    "id": 1,
                    "type": "result",
                    "success": True,
                    "result": [
                        {"entity_id": "light.a"},
                        {"entity_id": "switch.b"},
                    ],
                }
            ),
            json.dumps(
                {
                    "id": 1000,
                    "type": "result",
                    "success": True,
                    "result": {"entity_id": "light.a", "aliases": ["σποτ", None, 3, "  "]},
                }
            ),
            json.dumps(
                {
                    "id": 1001,
                    "type": "result",
                    "success": True,
                    "result": {"entity_id": "switch.b", "aliases": []},
                }
            ),
        ]
    )
    connect_kwargs: dict[str, object] = {}

    def fake_connect(*args: object, **kwargs: object) -> _FakeSocket:
        connect_kwargs.update(kwargs)
        return socket

    monkeypatch.setattr("ha_pi_voice_satellite.ha_fastpath.websockets.connect", fake_connect)
    aliases = await fetch_entity_aliases("http://ha.local:8123/", "tok")
    assert aliases == {"light.a": ("σποτ",)}
    # The registry payload can exceed the websockets 1 MiB default.
    assert connect_kwargs.get("max_size") is None
    assert json.loads(socket.sent[0]) == {"type": "auth", "access_token": "tok"}
    assert json.loads(socket.sent[1]) == {"id": 1, "type": "config/entity_registry/list"}
    assert json.loads(socket.sent[2]) == {
        "id": 1000,
        "type": "config/entity_registry/get",
        "entity_id": "light.a",
    }
    assert json.loads(socket.sent[3]) == {
        "id": 1001,
        "type": "config/entity_registry/get",
        "entity_id": "switch.b",
    }


@pytest.mark.asyncio
async def test_fetch_entity_aliases_degrades_on_auth_failure(monkeypatch):
    socket = _FakeSocket(
        [json.dumps({"type": "auth_required"}), json.dumps({"type": "auth_invalid"})]
    )
    monkeypatch.setattr("ha_pi_voice_satellite.ha_fastpath.websockets.connect", lambda *a, **k: socket)
    assert await fetch_entity_aliases("http://ha.local:8123", "bad") == {}


@pytest.mark.asyncio
async def test_fetch_entity_aliases_rejects_non_http_url():
    assert await fetch_entity_aliases("tcp://ha.local:8123", "tok") == {}

@pytest.mark.parametrize("text,expected", [
    ("turn on the bedroom light to 50 percent", None),
    ("turn on the cover bedroom to 50 percent", HACommand("cover", "set_cover_position", "bedroom", 50)),
])
def test_english_percent_commands_do_not_become_on_off_commands(text, expected):
    assert parse_ha_command(text) == expected


def test_exact_match_beats_prefix_superset_entity():
    entities = [
        HAEntity("light.salon", "Φως σαλονιού", "light"),
        HAEntity("light.salon_corner", "Φως σαλονιού γωνία", "light"),
    ]
    matched = resolve_entity(HACommand("", "turn_on", "φως σαλονιου"), entities)
    assert matched is not None and matched.entity_id == "light.salon"


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Turn the office lamp on.", HACommand("", "turn_on", "office lamp")),
        ("Turn off the kitchen lights, please.", HACommand("", "turn_off", "kitchen lights")),
        ("Άναψε το σποτ βούδα.", HACommand("", "turn_on", "σποτ βουδα")),
    ],
)
def test_parse_ha_command_strips_sentence_punctuation(text, expected):
    assert parse_ha_command(text) == expected


@pytest.mark.parametrize(
    "target,entities,expected_id",
    [
        ("kichen lamp", [HAEntity("light.kitchen", "Kitchen Ceiling Light", "light")], "light.kitchen"),
        ("φως τραπεζαριες", [HAEntity("light.dining", "Ράγα τραπεζαρίας", "light")], "light.dining"),
        ("γραφιο", [HAEntity("switch.office", "Πρίζα γραφείου", "switch")], "switch.office"),
        ("living room", [HAEntity("light.lr", "Living-Room Lamp", "light")], "light.lr"),
        ("ceiling living room", [HAEntity("light.lr", "Living Room Ceiling Light", "light")], "light.lr"),
        ("living room ceiling", [HAEntity("light.lr", "Living Room Main Ceiling Light", "light")], "light.lr"),
        ("bed room light", [HAEntity("light.bedroom", "Bedroom Light", "light")], "light.bedroom"),
        ("livingroom light", [HAEntity("light.lr", "Living Room Light", "light")], "light.lr"),
    ],
)
def test_fuzzy_fallback_matches_typos_reordering_and_compounds(target, entities, expected_id):
    matched = resolve_entity(HACommand("", "turn_on", target), entities)
    assert matched is not None and matched.entity_id == expected_id


@pytest.mark.parametrize(
    "target,entities",
    [
        ("living light", [HAEntity("light.dining", "Dining Light", "light")]),
        ("hall light", [HAEntity("light.wall", "Wall Light", "light")]),
        ("desk light", [HAEntity("light.deck", "Deck Light", "light")]),
        ("air", [HAEntity("light.stairs", "Stairs Light", "light")]),
        ("bedroom lamp", [HAEntity("light.lamp", "Lamp", "light")]),
        (
            "kichen",
            [
                HAEntity("light.a", "Kitchen Ceiling", "light"),
                HAEntity("light.b", "Kitchen Table", "light"),
            ],
        ),
    ],
)
def test_fuzzy_fallback_rejects_unrelated_or_ambiguous_entities(target, entities):
    assert resolve_entity(HACommand("", "turn_on", target), entities) is None


# --- entity-first resolution for open/close and on/off verbs -----------------

SPOT_SWITCH = HAEntity("switch.spot_esochi", "Σποτ Βούδας", "switch")
SALON_COVER = HAEntity("cover.rolo_salon", "Ρολό σαλονιού", "cover")

# A configuration where the open/close verbs are the ones that used to lock the
# command to the cover domain.
OPEN_CLOSE_KEYWORDS = HAKeywords(
    open_words=("αναψε", "ανοιξε"),
    close_words=("σβησε", "κλεισε"),
    on_words=(),
    off_words=(),
)


@pytest.mark.parametrize(
    "text,expected_verb_service",
    [
        ("Αναψέ το Βούδα.", "open_cover"),
        ("Άνοιξε το Βούδα", "open_cover"),
        ("Σβήσε το Βούδα.", "close_cover"),
        ("Κλείσε το Βούδα", "close_cover"),
    ],
)
def test_open_close_verbs_resolve_non_cover_entity_first(text, expected_verb_service):
    command = parse_ha_command(text, OPEN_CLOSE_KEYWORDS)
    assert command is not None and command.service == expected_verb_service
    entity = resolve_entity(
        command, [SPOT_SWITCH, SALON_COVER], generic_words=OPEN_CLOSE_KEYWORDS.generic_words
    )
    assert entity is not None and entity.entity_id == "switch.spot_esochi"


@pytest.mark.parametrize(
    "text,expected_service",
    [
        ("Άνοιξε το Βούδα", "turn_on"),
        ("Κλείσε το Βούδα", "turn_off"),
    ],
)
def test_onoff_verbs_still_resolve_non_cover_entity(text, expected_service):
    command = parse_ha_command(text)
    assert command is not None
    entity = resolve_entity(command, [SPOT_SWITCH, SALON_COVER])
    assert entity is not None and entity.entity_id == "switch.spot_esochi"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text,expected_service,expected_reply",
    [
        ("Αναψέ το Βούδα.", "turn_on", "Έτοιμο, άναψα το Σποτ Βούδας."),
        ("Κλείσε το Βούδα", "turn_off", "Έτοιμο, έκλεισα το Σποτ Βούδας."),
    ],
)
async def test_handle_open_close_verbs_call_switch_services(
    text, expected_service, expected_reply
):
    requests: list[httpx.Request] = []

    async def provider() -> list[HAEntity]:
        return [SPOT_SWITCH, SALON_COVER]

    async with _client(requests) as client:
        fastpath = HAFastPath(
            "http://ha.local:8123",
            "tok",
            http_client=client,
            keywords=OPEN_CLOSE_KEYWORDS,
            entity_provider=provider,
        )
        reply = await fastpath.handle(text)
    assert reply == expected_reply
    calls = [r for r in requests if r.url.path.startswith("/api/services/")]
    assert len(calls) == 1
    assert calls[0].url.path == f"/api/services/switch/{expected_service}"
    assert json.loads(calls[0].content)["entity_id"] == "switch.spot_esochi"


@pytest.mark.parametrize("keywords", [HAKeywords(), OPEN_CLOSE_KEYWORDS])
@pytest.mark.parametrize(
    "text",
    ["Άνοιξε το ρολό", "Κλείσε το ρολό", "Άναψε το ρολό"],
)
def test_cover_targets_still_resolve_to_cover(keywords, text):
    command = parse_ha_command(text, keywords)
    assert command is not None
    entity = resolve_entity(
        command, [SPOT_SWITCH, SALON_COVER], generic_words=keywords.generic_words
    )
    assert entity is not None and entity.entity_id == "cover.rolo_salon"


@pytest.mark.asyncio
async def test_handle_open_verb_on_cover_calls_open_cover():
    requests: list[httpx.Request] = []

    async def provider() -> list[HAEntity]:
        return [SPOT_SWITCH, SALON_COVER]

    async with _client(requests) as client:
        fastpath = HAFastPath(
            "http://ha.local:8123",
            "tok",
            http_client=client,
            keywords=OPEN_CLOSE_KEYWORDS,
            entity_provider=provider,
        )
        reply = await fastpath.handle("Άνοιξε το ρολό")
    assert reply == "Έτοιμο, άνοιξα το Ρολό σαλονιού."
    calls = [r for r in requests if r.url.path.startswith("/api/services/")]
    assert len(calls) == 1
    assert calls[0].url.path == "/api/services/cover/open_cover"


def test_cover_oriented_verb_breaks_tie_towards_cover():
    entities = [
        HAEntity("cover.salon", "Σαλόνι", "cover"),
        HAEntity("light.salon", "Σαλόνι", "light"),
    ]
    command = parse_ha_command(
        "Άνοιξε το Σαλόνι", HAKeywords(open_words=("ανοιξε",), on_words=())
    )
    assert command is not None
    entity = resolve_entity(command, entities)
    assert entity is not None and entity.entity_id == "cover.salon"


def test_spoken_cover_word_breaks_tie_towards_cover():
    entities = [
        HAEntity("cover.salon", "Σαλόνι", "cover"),
        HAEntity("light.salon", "Σαλόνι", "light"),
    ]
    command = parse_ha_command("Άναψε το ρολό Σαλόνι")
    assert command is not None
    entity = resolve_entity(command, entities)
    assert entity is not None and entity.entity_id == "cover.salon"


def test_without_cover_hint_non_cover_wins_the_tie():
    entities = [
        HAEntity("cover.salon", "Σαλόνι", "cover"),
        HAEntity("light.salon", "Σαλόνι", "light"),
    ]
    command = parse_ha_command("Άναψε το Σαλόνι")
    assert command is not None
    entity = resolve_entity(command, entities)
    assert entity is not None and entity.entity_id == "light.salon"
