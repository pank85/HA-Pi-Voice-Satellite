"""Direct Home Assistant REST fast path for simple device commands.

Simple commands ("άναψε το φως βούδα", "ρολό στο 80%") are parsed and executed
against the Home Assistant REST API without involving the LLM. Anything that
does not resolve confidently returns ``None`` so the caller falls back to the
normal conversation path.
"""

from __future__ import annotations

import difflib
import unicodedata
from dataclasses import dataclass

import httpx

from .services import ServiceError

# Domains that expose turn_on/turn_off and may be targeted by on/off commands.
_ONOFF_DOMAINS = frozenset({"light", "switch", "fan", "input_boolean", "media_player"})
_COVER_DOMAINS = frozenset({"cover"})

_ARTICLES = frozenset({"το", "τη", "την", "τον", "τα", "τις", "τους", "οι", "ο", "η", "the", "a", "an"})
_TRAILING_PREPOSITIONS = frozenset({"στο", "στη", "στην", "στον", "στα", "at", "to", "σε"})

_ON_WORDS = ("αναψε", "αναψτε", "ανοιξε", "ανοιξτε", "turn on", "switch on", "enable")
_OFF_WORDS = ("κλεισε", "κλειστε", "σβησε", "σβηστε", "σβησετε", "turn off", "switch off", "disable")
_COVER_OPEN_WORDS = ("ανεβασε", "ανεβαστε", "open the cover", "open cover")
_COVER_CLOSE_WORDS = ("κατεβασε", "κατεβαστε", "close the cover", "close cover")
_PERCENT_MARKERS = ("τοις εκατό", "τοις εκατο", "%", "percent")
# Generic device words: dropped when matching so "το φως βούδα" finds "Σποτ Βούδας".
_GENERIC_WORDS = frozenset(
    {"φως", "φωτα", "light", "lights", "lamp", "lamps", "bulb", "bulbs", "λαμπα", "λαμπακι", "switch", "switches", "plug", "plugs", "πριζα", "διακοπτης", "ρολο", "ρολα", "τεντα", "cover", "shutter"}
)


def _normalize(value: str) -> str:
    """Lowercase, strip Greek accents and collapse whitespace."""
    decomposed = unicodedata.normalize("NFD", value.lower())
    stripped = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    return " ".join(stripped.split())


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


def parse_ha_command(text: str) -> HACommand | None:
    """Parse a spoken HA command; return ``None`` when it is not one."""
    if not isinstance(text, str) or not text.strip():
        return None
    normalized = _normalize(text)
    percent, without_percent = _extract_percent(normalized)

    def _target_after(marker: str, source: str) -> str:
        index = source.find(marker)
        return _strip_articles(source[index + len(marker) :].strip())

    def _starts_with_word(word: str) -> bool:
        return normalized == word or normalized.startswith(word + " ")

    for word in _COVER_OPEN_WORDS:
        if _starts_with_word(_normalize(word)):
            return HACommand("cover", "open_cover", _target_after(_normalize(word), normalized))
    for word in _COVER_CLOSE_WORDS:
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
    for word in _ON_WORDS:
        if _starts_with_word(_normalize(word)):
            return HACommand("", "turn_on", _target_after(_normalize(word), normalized))
    for word in _OFF_WORDS:
        if _starts_with_word(_normalize(word)):
            return HACommand("", "turn_off", _target_after(_normalize(word), normalized))
    return None


def resolve_entity(
    command: HACommand,
    entities: list[HAEntity],
    threshold: float = 0.82,
) -> HAEntity | None:
    """Fuzzy-match the spoken target against entity names, or None if unsure."""
    wanted_domains = _COVER_DOMAINS if command.domain == "cover" else _ONOFF_DOMAINS
    if not command.target:
        # No name spoken: only act when there is exactly one candidate device.
        candidates = [e for e in entities if e.domain in wanted_domains]
        return candidates[0] if len(candidates) == 1 else None
    target = _normalize(command.target)
    meaningful = " ".join(w for w in target.split() if w not in _GENERIC_WORDS).strip()
    probes = [t for t in (target, meaningful) if t]
    scored: list[tuple[float, HAEntity]] = []
    for entity in entities:
        if entity.domain not in wanted_domains:
            continue
        names = {_normalize(entity.friendly_name), _normalize(entity.entity_id.split(".", 1)[1].replace("_", " "))}
        if meaningful and meaningful != target and not any(
            meaningful in name or difflib.SequenceMatcher(None, meaningful, " ".join(
                word for word in name.split() if word not in _GENERIC_WORDS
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


class HAFastPath:
    """Execute simple HA commands over the REST API without the LLM."""

    def __init__(
        self,
        url: str,
        token: str,
        http_client: httpx.AsyncClient | None = None,
        threshold: float = 0.82,
    ) -> None:
        self._url = url.rstrip("/")
        self._token = token
        self._threshold = threshold
        self._owns_client = http_client is None
        self._client = http_client if http_client is not None else httpx.AsyncClient(timeout=10.0)

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def _entities(self) -> list[HAEntity]:
        response = await self._client.get(
            f"{self._url}/api/states",
            headers={"Authorization": f"Bearer {self._token}"},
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
        return entities

    async def handle(self, text: str) -> str | None:
        """Run the command against HA; return a spoken confirmation or None."""
        command = parse_ha_command(text)
        if command is None:
            return None
        entity = resolve_entity(command, await self._entities(), self._threshold)
        if entity is None:
            return None
        service = command.service
        domain = entity.domain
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
