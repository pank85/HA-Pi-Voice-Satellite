"""Tests for the shared Home Assistant entity cache."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from hermes_voice_satellite.ha_cache import (
    HAEntityCache,
    cache_path_for_config,
    read_cache_status,
)
from hermes_voice_satellite.services import ServiceError

STATES = [{"entity_id": "light.spot", "attributes": {"friendly_name": "Σποτ"}}]


def _client(requests: list[httpx.Request], status: int = 200) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/api/states":
            return httpx.Response(status, json=STATES if status == 200 else {})
        return httpx.Response(404)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _seed(path: Path, updated_at: float = 100.0) -> None:
    path.write_text(
        json.dumps(
            {
                "updated_at": updated_at,
                "entities": [
                    {"entity_id": "light.a", "friendly_name": "Φως Α", "domain": "light", "aliases": ["βοηθός"]}
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def test_cache_path_sits_next_to_the_config(tmp_path: Path) -> None:
    assert cache_path_for_config(tmp_path / "satellite.toml") == tmp_path / "ha_entities.json"


async def test_refresh_writes_entities_and_aliases(tmp_path: Path) -> None:
    requests: list[httpx.Request] = []
    path = tmp_path / "ha_entities.json"

    async def aliases() -> dict[str, tuple[str, ...]]:
        return {"light.spot": ("σποτάκι",)}

    async with _client(requests) as client:
        cache = HAEntityCache(path, "http://ha.local:8123", "tok", http_client=client, registry_aliases=aliases)
        entities = await cache.refresh()

    assert [entity.entity_id for entity in entities] == ["light.spot"]
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["entities"] == [
        {"entity_id": "light.spot", "friendly_name": "Σποτ", "domain": "light", "aliases": ["σποτάκι"]}
    ]
    assert read_cache_status(path).count == 1
    assert len(requests) == 1


async def test_fresh_cache_does_not_call_ha(tmp_path: Path) -> None:
    path = tmp_path / "ha_entities.json"
    _seed(path, updated_at=100.0)

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("Home Assistant must not be called while the cache is fresh")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        cache = HAEntityCache(path, "http://ha.local:8123", "tok", http_client=client, clock=lambda: 200.0)
        entities = await cache.entities()

    assert [entity.entity_id for entity in entities] == ["light.a"]
    assert entities[0].aliases == ("βοηθός",)


async def test_stale_cache_serves_old_data_and_refreshes_in_background(tmp_path: Path) -> None:
    path = tmp_path / "ha_entities.json"
    _seed(path, updated_at=100.0)
    requests: list[httpx.Request] = []
    async with _client(requests) as client:
        cache = HAEntityCache(
            path, "http://ha.local:8123", "tok", http_client=client, clock=lambda: 100.0 + 3601
        )
        entities = await cache.entities()

        # The turn is answered from the old cache without touching Home Assistant.
        assert [entity.entity_id for entity in entities] == ["light.a"]
        assert requests == []
        task = cache._refresh_task
        assert task is not None
        # A second read while the refresh runs does not start another one.
        await cache.entities()
        assert cache._refresh_task is task
        await task

    assert len(requests) == 1
    assert read_cache_status(path).updated_at == 100.0 + 3601


async def test_refresh_failure_serves_stale_cache(tmp_path: Path) -> None:
    path = tmp_path / "ha_entities.json"
    _seed(path, updated_at=100.0)
    requests: list[httpx.Request] = []
    async with _client(requests, status=500) as client:
        cache = HAEntityCache(
            path, "http://ha.local:8123", "tok", http_client=client, clock=lambda: 100.0 + 3601
        )
        entities = await cache.entities()
        assert [entity.entity_id for entity in entities] == ["light.a"]
        task = cache._refresh_task
        assert task is not None
        await task  # a failed background refresh never raises into the turn

    assert read_cache_status(path).updated_at == 100.0


async def test_refresh_failure_without_cache_raises(tmp_path: Path) -> None:
    requests: list[httpx.Request] = []
    async with _client(requests, status=500) as client:
        cache = HAEntityCache(tmp_path / "ha_entities.json", "http://ha.local:8123", "tok", http_client=client)
        with pytest.raises(ServiceError):
            await cache.entities()


async def test_corrupt_cache_is_replaced(tmp_path: Path) -> None:
    path = tmp_path / "ha_entities.json"
    path.write_text("{broken", encoding="utf-8")
    requests: list[httpx.Request] = []
    async with _client(requests) as client:
        cache = HAEntityCache(path, "http://ha.local:8123", "tok", http_client=client)
        entities = await cache.entities()

    assert [entity.entity_id for entity in entities] == ["light.spot"]
    assert read_cache_status(path).count == 1
