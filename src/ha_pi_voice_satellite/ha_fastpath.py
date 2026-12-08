"""Direct Home Assistant REST fast path for simple device commands.

Simple commands ("άναψε το φως βούδα", "ρολό στο 80%") are parsed and executed
against the Home Assistant REST API without involving the LLM. Anything that
does not resolve confidently returns ``None`` so the caller falls back to the
normal conversation path.
"""

from __future__ import annotations

import asyncio
import difflib
import json
import unicodedata
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace

import httpx
import websockets

from .keywords import CLOSE_WORDS, GENERIC_WORDS, OFF_WORDS, ON_WORDS, OPEN_WORDS
from .services import ServiceError

# Domains that expose turn_on/turn_off and may be targeted by on/off commands.
_ONOFF_DOMAINS = frozenset({"light", "switch", "fan", "input_boolean", "media_player"})
_COVER_DOMAINS = frozenset({"cover"})
_COVER_MARKERS = frozenset({
    "ρολο", "ρολα", "στορι", "στορια", "τεντα", "τεντες", "γριλια", "γριλιες",
    "cover", "covers", "shutter", "shutters", "blind", "blinds", "curtain",
    "curtains", "awning", "awnings", "roller",
})

_ARTICLES = frozenset({"το", "τη", "την", "τον", "τα", "τις", "τους", "οι", "ο", "η", "the", "a", "an"})
_TRAILING_PREPOSITIONS = frozenset({"στο", "στη", "στην", "στον", "στα", "at", "to", "σε"})

_PERCENT_MARKERS = ("τοις εκατό", "τοις εκατο", "%", "percent")



def _normalize(value: str) -> str:
    """Lowercase, strip Greek accents and collapse whitespace."""
    decomposed = unicodedata.normalize("NFD", value.lower())
    stripped = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    return " ".join(stripped.split())


@dataclass(frozen=True)
class HAKeywords:
    """Spoken keyword sets used by the fast-path parser and entity matcher."""

    on_words: tuple[str, ...] = ON_WORDS
    off_words: tuple[str, ...] = OFF_WORDS
    open_words: tuple[str, ...] = OPEN_WORDS
    close_words: tuple[str, ...] = CLOSE_WORDS
    generic_words: frozenset[str] = GENERIC_WORDS


@dataclass(frozen=True)
class HACommand:
    domain: str
    service: str
    target: str
    position: int | None = None


@dataclass(frozen=True)
class HAEntity:
    entity_id: str
    friendly_name: str
    domain: str
    aliases: tuple[str, ...] = ()


def _strip_articles(target: str) -> str:
    words = target.split()
    while words and _normalize(words[0]) in _ARTICLES:
        words.pop(0)
    while words and _normalize(words[-1]) in _TRAILING_PREPOSITIONS:
        words.pop()
    return " ".join(words).strip()


def _extract_percent(text: str) -> tuple[int | None, str]:
    """Return (percent, text-without-percent) if a percentage is present."""
    words = text.split()
    for index, word in enumerate(words):
        cleaned = word.rstrip(".,!?;")
        if cleaned.endswith("%"):
            digits = cleaned[:-1]
            if digits.isdigit():
                return int(digits), " ".join(words[:index] + words[index + 1 :])
        if cleaned.isdigit() and index + 1 < len(words):
            tail = _normalize(" ".join(words[index + 1 : index + 3]))
            if tail.startswith("τοις εκατο"):
                return int(cleaned), " ".join(words[:index] + words[index + 3 :])
            if tail.startswith(("εκατο", "percent")):
                return int(cleaned), " ".join(words[:index] + words[index + 2 :])
    return None, text


def _mentions_cover(target: str) -> bool:
    """Whether a spoken target names a cover, so on/off means open/close."""
    words = set(_normalize(target).replace("-", " ").split())
    return any(marker in words for marker in _COVER_MARKERS)


def parse_ha_command(text: str, keywords: HAKeywords | None = None) -> HACommand | None:
    """Parse a spoken HA command; return ``None`` when it is not one."""
    if not isinstance(text, str) or not text.strip():
        return None
    kw = keywords if keywords is not None else HAKeywords()
    normalized = _normalize(text)
    percent, without_percent = _extract_percent(normalized)

    def _target_after(marker: str, source: str) -> str:
        index = source.find(marker)
        return _strip_articles(source[index + len(marker) :].strip())

    def _starts_with_word(word: str) -> bool:
        return normalized == word or normalized.startswith(word + " ")

    for word in kw.open_words:
        if _starts_with_word(_normalize(word)):
            return HACommand("cover", "open_cover", _target_after(_normalize(word), normalized))
    for word in kw.close_words:
        if _starts_with_word(_normalize(word)):
            return HACommand("cover", "close_cover", _target_after(_normalize(word), normalized))
    if percent is not None and 0 <= percent <= 100:
        target = without_percent
        for marker in ("ρολο", "τεντα", "cover", "shutter"):
            index = target.find(marker)
            if index >= 0:
                target = target[index + len(marker) :]
                break
        else:
            return None
        return HACommand("cover", "set_cover_position", _strip_articles(target.strip()), position=percent)
    english = normalized.removeprefix("please ").removesuffix(" please")
    words = english.split()
    if words and words[0] in {"turn", "switch"}:
        if len(words) >= 2 and words[1] in {"on", "off"}:
            action, target_words = words[1], words[2:]
        elif len(words) >= 3 and words[-1] in {"on", "off"}:
            action, target_words = words[-1], words[1:-1]
        else:
            return None
        if not target_words or any(word in {"on", "off", "and"} for word in target_words):
            return None
        target = _strip_articles(" ".join(target_words))
        return HACommand("", f"turn_{action}", target) if target else None
    for word in kw.on_words:
        if _starts_with_word(_normalize(word)):
            return HACommand("", "turn_on", _target_after(_normalize(word), normalized))
    for word in kw.off_words:
        if _starts_with_word(_normalize(word)):
            return HACommand("", "turn_off", _target_after(_normalize(word), normalized))
    return None


def resolve_entity(
    command: HACommand,
    entities: list[HAEntity],
    threshold: float = 0.82,
    generic_words: frozenset[str] = GENERIC_WORDS,
) -> HAEntity | None:
    """Fuzzy-match the spoken target against entity names, or None if unsure."""
    wanted_domains = _COVER_DOMAINS if command.domain == "cover" else _ONOFF_DOMAINS
    if command.domain == "" and command.service in {"turn_on", "turn_off"} and _mentions_cover(command.target):
        # "άναψε/σβήσε το ρολό" is a cover command, not a light command.
        wanted_domains = _COVER_DOMAINS
    if not command.target:
        # No name spoken: only act when there is exactly one candidate device.
        candidates = [e for e in entities if e.domain in wanted_domains]
        return candidates[0] if len(candidates) == 1 else None
    target = _normalize(command.target)
    meaningful = " ".join(w for w in target.split() if w not in generic_words).strip()
    probes = [t for t in (target, meaningful) if t]
    scored: list[tuple[float, HAEntity]] = []
    for entity in entities:
        if entity.domain not in wanted_domains:
            continue
        # Assist aliases are spoken names too: match them like friendly names.
        names = {_normalize(entity.friendly_name), _normalize(entity.entity_id.split(".", 1)[1].replace("_", " "))}
        names.update(_normalize(alias) for alias in entity.aliases if alias.strip())
        if meaningful and meaningful != target and not any(
            meaningful in name or difflib.SequenceMatcher(None, meaningful, " ".join(
                word for word in name.split() if word not in generic_words
            )).ratio() >= threshold
            for name in names
        ):
            continue
        score = max(
            1.0 if probe in name else difflib.SequenceMatcher(None, probe, name).ratio()
            for probe in probes
            for name in names
        )
        # Only relax full-name matching when every spoken token has its own close match.
        target_words = target.split()
        for name in names:
            name_words = name.split()
            if len(target_words) < 2 or len(target_words) != len(name_words):
                continue
            matches = [
                max(((difflib.SequenceMatcher(None, word, candidate).ratio(), index)
                     for index, candidate in enumerate(name_words)), default=(0.0, -1))
                for word in target_words
            ]
            if min(match[0] for match in matches) >= 0.66 and len({match[1] for match in matches}) == len(matches):
                score = max(score, min(1.0, sum(match[0] for match in matches) / len(matches) + 0.04))
        scored.append((score, entity))
    if not scored:
        return None
    scored.sort(key=lambda item: item[0], reverse=True)
    best_score, best = scored[0]
    if best_score < threshold:
        return None
    if len(scored) > 1 and best_score - scored[1][0] < 0.05:
        return None
    return best


_CONFIRMATIONS = {
    ("turn_on", "el"): "Έτοιμο, άναψα το {name}.",
    ("turn_off", "el"): "Έτοιμο, έκλεισα το {name}.",
    ("open_cover", "el"): "Έτοιμο, άνοιξα το {name}.",
    ("close_cover", "el"): "Έτοιμο, έκλεισα το {name}.",
    ("set_cover_position", "el"): "Έτοιμο, ρύθμισα το {name} στο {position} τοις εκατό.",
    ("turn_on", "en"): "Done, turned on {name}.",
    ("turn_off", "en"): "Done, turned off {name}.",
    ("open_cover", "en"): "Done, opened {name}.",
    ("close_cover", "en"): "Done, closed {name}.",
    ("set_cover_position", "en"): "Done, set {name} to {position} percent.",
}


def _confirmation(service: str, entity: HAEntity, position: int | None) -> str:
    template = _CONFIRMATIONS.get((service, "el"))
    if template is None:
        return ""
    return template.format(name=entity.friendly_name, position=position if position is not None else "")


AliasProvider = Callable[[], Awaitable[Mapping[str, Sequence[str]]]]
EntityProvider = Callable[[], Awaitable[list["HAEntity"]]]


async def fetch_entity_aliases(url: str, token: str, *, timeout: float = 15.0) -> dict[str, tuple[str, ...]]:
    """Read Assist aliases from the Home Assistant entity registry over WebSocket.

    Aliases are registry metadata and are not exposed by the REST API. The
    registry list response omits them in current HA releases, so each entry is
    fetched individually (pipelined on one connection). Any failure returns an
    empty mapping: matching then falls back to friendly names instead of
    failing the voice turn.
    """
    base = url.rstrip("/")
    if base.startswith("https://"):
        ws_url = "wss://" + base[len("https://") :]
    elif base.startswith("http://"):
        ws_url = "ws://" + base[len("http://") :]
    else:
        return {}
    aliases: dict[str, tuple[str, ...]] = {}
    try:
        async with asyncio.timeout(timeout):
            async with websockets.connect(
                f"{ws_url}/api/websocket", open_timeout=timeout, max_size=None
            ) as socket:
                hello = json.loads(await socket.recv())
                if not isinstance(hello, dict) or hello.get("type") != "auth_required":
                    return {}
                await socket.send(json.dumps({"type": "auth", "access_token": token}))
                auth = json.loads(await socket.recv())
                if not isinstance(auth, dict) or auth.get("type") != "auth_ok":
                    return {}
                await socket.send(json.dumps({"id": 1, "type": "config/entity_registry/list"}))
                entity_ids: list[str] = []
                while True:
                    message = json.loads(await socket.recv())
                    if not isinstance(message, dict) or message.get("id") != 1:
                        continue
                    if message.get("type") != "result" or not message.get("success"):
                        return {}
                    registry = message.get("result")
                    if isinstance(registry, list):
                        entity_ids = [
                            entry["entity_id"]
                            for entry in registry
                            if isinstance(entry, dict) and isinstance(entry.get("entity_id"), str)
                        ]
                    break
                if not entity_ids:
                    return {}
                first_id = 1000
                for offset, entity_id in enumerate(entity_ids):
                    await socket.send(json.dumps({
                        "id": first_id + offset,
                        "type": "config/entity_registry/get",
                        "entity_id": entity_id,
                    }))
                pending = set(range(first_id, first_id + len(entity_ids)))
                while pending:
                    message = json.loads(await socket.recv())
                    if not isinstance(message, dict):
                        continue
                    message_id = message.get("id")
                    if message_id not in pending:
                        continue
                    pending.discard(message_id)
                    if message.get("type") != "result" or not message.get("success"):
                        continue
                    entry = message.get("result")
                    if not isinstance(entry, dict):
                        continue
                    entity_id = entry.get("entity_id")
                    raw_aliases = entry.get("aliases")
                    if isinstance(entity_id, str) and isinstance(raw_aliases, list):
                        cleaned = tuple(a for a in raw_aliases if isinstance(a, str) and a.strip())
                        if cleaned:
                            aliases[entity_id] = cleaned
                return aliases
    except (OSError, TimeoutError, ValueError, websockets.WebSocketException):
        return {}


async def fetch_entities(
    client: httpx.AsyncClient,
    url: str,
    token: str,
    registry_aliases: AliasProvider | None = None,
) -> list[HAEntity]:
    """Read HA states over REST and merge Assist aliases when a provider is set."""
    response = await client.get(
        f"{url.rstrip('/')}/api/states",
        headers={"Authorization": f"Bearer {token}"},
    )
    if response.status_code != 200:
        raise ServiceError("Home Assistant states request failed", stage="ha")
    try:
        payload = response.json()
    except ValueError:
        raise ServiceError("Home Assistant states response is not JSON", stage="ha") from None
    entities: list[HAEntity] = []
    if not isinstance(payload, list):
        return entities
    for item in payload:
        if not isinstance(item, dict):
            continue
        entity_id = item.get("entity_id")
        if not isinstance(entity_id, str) or "." not in entity_id:
            continue
        domain = entity_id.split(".", 1)[0]
        raw_attributes = item.get("attributes")
        attributes = raw_attributes if isinstance(raw_attributes, dict) else {}
        friendly = attributes.get("friendly_name")
        entities.append(
            HAEntity(
                entity_id=entity_id,
                friendly_name=friendly if isinstance(friendly, str) and friendly else entity_id.split(".", 1)[1],
                domain=domain,
            )
        )
    if registry_aliases is not None:
        try:
            aliases = await registry_aliases()
        except (OSError, TimeoutError, ValueError, ServiceError):
            aliases = {}
        if aliases:
            entities = [
                replace(entity, aliases=tuple(aliases.get(entity.entity_id, ())))
                for entity in entities
            ]
    return entities


class HAFastPath:
    """Execute simple HA commands over the REST API without the LLM."""

    def __init__(
        self,
        url: str,
        token: str,
        http_client: httpx.AsyncClient | None = None,
        threshold: float = 0.82,
        *,
        keywords: HAKeywords | None = None,
        registry_aliases: AliasProvider | None = None,
        entity_provider: EntityProvider | None = None,
    ) -> None:
        self._url = url.rstrip("/")
        self._token = token
        self._threshold = threshold
        self._keywords = keywords if keywords is not None else HAKeywords()
        self._registry_aliases = registry_aliases
        self._entity_provider = entity_provider
        self._owns_client = http_client is None
        self._client = http_client if http_client is not None else httpx.AsyncClient(timeout=10.0)

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def _entities(self) -> list[HAEntity]:
        if self._entity_provider is not None:
            return await self._entity_provider()
        return await fetch_entities(self._client, self._url, self._token, self._registry_aliases)

    async def handle(self, text: str) -> str | None:
        """Run the command against HA; return a spoken confirmation or None."""
        command = parse_ha_command(text, self._keywords)
        if command is None:
            return None
        entity = resolve_entity(
            command,
            await self._entities(),
            self._threshold,
            generic_words=self._keywords.generic_words,
        )
        if entity is None:
            return None
        service = command.service
        domain = entity.domain
        if domain == "cover" and service == "turn_on":
            service = "open_cover"
        elif domain == "cover" and service == "turn_off":
            service = "close_cover"
        body: dict[str, object] = {"entity_id": entity.entity_id}
        if service == "set_cover_position":
            body["position"] = command.position
        response = await self._client.post(
            f"{self._url}/api/services/{domain}/{service}",
            headers={"Authorization": f"Bearer {self._token}"},
            json=body,
        )
        if response.status_code not in (200, 201):
            raise ServiceError("Home Assistant service call failed", stage="ha")
        return _confirmation(service, entity, command.position)
