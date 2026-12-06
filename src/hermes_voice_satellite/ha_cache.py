"""File-backed Home Assistant entity cache shared by the satellite and the UI.

Matching a spoken device name needs the HA entity list on every turn. Caching
entity_id, friendly name, domain and Assist aliases in a JSON file next to
satellite.toml lets the satellite process and the web UI share the same data:
the satellite refreshes it in the background at most once per TTL (one hour)
and the UI can force a refresh with a button.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import httpx

from .ha_fastpath import AliasProvider, HAEntity, fetch_entities
from .services import ServiceError

DEFAULT_TTL_SECONDS = 3600.0
CACHE_FILE_NAME = "ha_entities.json"


def cache_path_for_config(config_path: str | Path) -> Path:
    """Cache file lives next to satellite.toml so the UI and satellite share it."""
    return Path(config_path).parent / CACHE_FILE_NAME


@dataclass(frozen=True)
class HACacheStatus:
    count: int
    updated_at: float | None


def read_cache_status(path: str | Path) -> HACacheStatus:
    """Read only the cache summary (count and timestamp) without touching HA."""
    payload = _read_payload(Path(path))
    if payload is None:
        return HACacheStatus(count=0, updated_at=None)
    entities, updated_at = payload
    return HACacheStatus(count=len(entities), updated_at=updated_at)


def _read_payload(path: Path) -> tuple[list[HAEntity], float] | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    updated_at = raw.get("updated_at")
    items = raw.get("entities")
    if isinstance(updated_at, bool) or not isinstance(updated_at, (int, float)):
        return None
    if not isinstance(items, list):
        return None
    entities: list[HAEntity] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        entity_id = item.get("entity_id")
        if not isinstance(entity_id, str) or "." not in entity_id:
            continue
        friendly = item.get("friendly_name")
        domain = item.get("domain")
        aliases = item.get("aliases")
        entities.append(
            HAEntity(
                entity_id=entity_id,
                friendly_name=friendly if isinstance(friendly, str) and friendly else entity_id.split(".", 1)[1],
                domain=domain if isinstance(domain, str) and domain else entity_id.split(".", 1)[0],
                aliases=tuple(a for a in aliases if isinstance(a, str)) if isinstance(aliases, list) else (),
            )
        )
    return entities, float(updated_at)


class HAEntityCache:
    """JSON-file entity cache with a TTL, shared between the UI and the satellite."""

    def __init__(
        self,
        path: str | Path,
        url: str,
        token: str,
        *,
        ttl: float = DEFAULT_TTL_SECONDS,
        http_client: httpx.AsyncClient | None = None,
        registry_aliases: AliasProvider | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._path = Path(path)
        self._url = url
        self._token = token
        self._ttl = ttl
        self._http_client = http_client
        self._registry_aliases = registry_aliases
        self._clock = clock
        self._memo: tuple[int, int, list[HAEntity], float] | None = None
        self._refresh_task: asyncio.Task[None] | None = None

    def status(self) -> HACacheStatus:
        payload = self._read()
        if payload is None:
            return HACacheStatus(count=0, updated_at=None)
        return HACacheStatus(count=len(payload[0]), updated_at=payload[1])

    def _read(self) -> tuple[list[HAEntity], float] | None:
        try:
            stat = self._path.stat()
        except OSError:
            self._memo = None
            return None
        key = (stat.st_mtime_ns, stat.st_size)
        if self._memo is not None and self._memo[:2] == key:
            return self._memo[2], self._memo[3]
        payload = _read_payload(self._path)
        if payload is None:
            self._memo = None
            return None
        self._memo = (*key, payload[0], payload[1])
        return payload

    def _write(self, entities: list[HAEntity]) -> float:
        updated_at = self._clock()
        payload = {
            "updated_at": updated_at,
            "entities": [
                {
                    "entity_id": entity.entity_id,
                    "friendly_name": entity.friendly_name,
                    "domain": entity.domain,
                    "aliases": list(entity.aliases),
                }
                for entity in entities
            ],
        }
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".ha-entities-", suffix=".json.tmp", dir=self._path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, self._path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        self._memo = None
        return updated_at

    async def entities(self, *, max_age: float | None = None) -> list[HAEntity]:
        """Return entities immediately; refresh a stale cache in the background.

        A turn must never wait for Home Assistant: when the cache is older than
        the TTL it is still served and a refresh runs after the answer. Only a
        completely empty cache is fetched synchronously (cold start).
        """
        cached = self._read()
        limit = self._ttl if max_age is None else max_age
        if cached is not None:
            if self._clock() - cached[1] >= limit:
                self._refresh_in_background()
            return cached[0]
        return await self.refresh()

    def _refresh_in_background(self) -> None:
        if self._refresh_task is not None and not self._refresh_task.done():
            return
        task = asyncio.create_task(self._refresh_quietly())
        self._refresh_task = task
        task.add_done_callback(self._on_refresh_done)

    def _on_refresh_done(self, task: asyncio.Task[None]) -> None:
        if self._refresh_task is task:
            self._refresh_task = None
        if not task.cancelled():
            # Retrieve the exception so a failed background refresh stays silent.
            task.exception()

    async def _refresh_quietly(self) -> None:
        try:
            await self.refresh()
        except (ServiceError, OSError, TimeoutError):
            pass

    async def refresh(self) -> list[HAEntity]:
        """Fetch entities from HA now and rewrite the cache file."""
        client = self._http_client
        owns_client = client is None
        if client is None:
            client = httpx.AsyncClient(timeout=10.0)
        try:
            entities = await fetch_entities(client, self._url, self._token, self._registry_aliases)
        finally:
            if owns_client:
                await client.aclose()
        self._write(entities)
        return entities


__all__ = [
    "CACHE_FILE_NAME",
    "DEFAULT_TTL_SECONDS",
    "HACacheStatus",
    "HAEntityCache",
    "cache_path_for_config",
    "read_cache_status",
]
