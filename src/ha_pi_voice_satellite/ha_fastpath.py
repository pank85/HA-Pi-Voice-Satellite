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

_ARTICLES = frozenset({"το", "τη", "την", "τον", "τα", "τις", "τους", "οι", "ο", "η", "της", "του", "των", "the", "a", "an"})
_TRAILING_PREPOSITIONS = frozenset({"στο", "στη", "στην", "στον", "στα", "at", "to", "σε"})

# Spoken device words that stand for a family of entity-name words: "φως" for a
# "Φωτιστικό", "λάμπα" for a "Lamp". Matching maps the spoken token onto any
# name token starting with one of these prefixes.
_DEVICE_SYNONYM_PREFIXES: dict[str, tuple[str, ...]] = {
    "φως": ("φωτ", "λαμπ"),
    "φωτα": ("φωτ", "λαμπ"),
    "φωτιστικο": ("φωτ",),
    "φωτιστικα": ("φωτ",),
    "λαμπα": ("λαμπ", "φωτ"),
    "λαμπακι": ("λαμπ", "φωτ"),
    "light": ("light", "lamp"),
    "lights": ("light", "lamp"),
    "lamp": ("light", "lamp"),
    "lamps": ("light", "lamp"),
}

_PERCENT_MARKERS = ("τοις εκατό", "τοις εκατο", "%", "percent")



_PUNCT_TRANSLATION = str.maketrans({ch: " " for ch in ".,!?;:-_'\"/()[]"})


def _normalize(value: str) -> str:
    """Lowercase, strip Greek accents and collapse whitespace."""
    decomposed = unicodedata.normalize("NFD", value.lower())
    stripped = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    return " ".join(stripped.split())


def _clean_name(value: str) -> str:
    """Normalize and replace punctuation/separators with spaces for matching."""
    return " ".join(_normalize(value).translate(_PUNCT_TRANSLATION).split())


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
    """Drop article words anywhere in a spoken target, plus trailing prepositions."""
    words = [word.strip(".,!?;:") for word in target.split()]
    words = [word for word in words if word and _normalize(word) not in _ARTICLES]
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


def _starts_with_keyword(normalized: str, keyword: str) -> bool:
    """Whether the utterance starts with a keyword, tolerating Greek verb inflection."""
    word = _normalize(keyword)
    if not word:
        return False
    if normalized == word or normalized.startswith(word + " "):
        return True
    # STT writes «ανάψω»/«άναψες» for the keyword «άναψε»: share the stem instead
    # of demanding the exact form. Only for Greek verb-like keywords.
    if len(word) >= 4 and word[-1] in "εαοηιουω" and all("\u0370" <= ch <= "\u03ff" for ch in word):
        stem = word[:-1]
        first = normalized.split(" ", 1)[0]
        if first.startswith(stem):
            rest = first[len(stem):]
            if 0 < len(rest) <= 3 and all("\u0370" <= ch <= "\u03ff" for ch in rest):
                return True
    return False


def parse_ha_command(text: str, keywords: HAKeywords | None = None) -> HACommand | None:
    """Parse a spoken HA command; return ``None`` when it is not one."""
    if not isinstance(text, str) or not text.strip():
        return None
    kw = keywords if keywords is not None else HAKeywords()
    normalized = _normalize(text)
    percent, without_percent = _extract_percent(normalized)

    def _target_after(marker: str, source: str) -> str:
        # Drop the keyword's own words from the front: the matched form may be an
        # inflected variant («ανάψω» for «άναψε»), so searching for the literal
        # marker would leave the inflection's tail inside the target.
        return _strip_articles(" ".join(source.split()[len(marker.split()) :]))

    def _starts_with_word(word: str) -> bool:
        return _starts_with_keyword(normalized, word)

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
    english = normalized.strip(".,!?;:").removeprefix("please ").removesuffix(" please").strip(".,!?;:")
    words = [word.strip(".,!?;:") for word in english.split()]
    words = [word for word in words if word]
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


def _token_similarity(query: str, candidate: str) -> float:
    """Similarity between a spoken token and an entity-name token."""
    if query == candidate:
        return 1.0
    for prefix in _DEVICE_SYNONYM_PREFIXES.get(query, ()):
        if candidate.startswith(prefix):
            return 1.0
    ratio = difflib.SequenceMatcher(None, query, candidate).ratio()
    shorter = min(len(query), len(candidate))
    diff = abs(len(query) - len(candidate))
    if shorter >= 4 and (candidate.startswith(query) or query.startswith(candidate)):
        if diff <= 2:
            return max(ratio, 0.92)
        if diff == 3 and shorter >= 5:
            return max(ratio, 0.88)
    return ratio


def _token_match_score(query_tokens: list[str], cand_tokens: list[str]) -> float:
    """Order-independent 1-to-1 fuzzy token match score."""
    if not query_tokens or not cand_tokens or len(query_tokens) > len(cand_tokens):
        return 0.0
    pairs: list[tuple[float, int, int]] = [
        (_token_similarity(q, c), qi, ci)
        for qi, q in enumerate(query_tokens)
        for ci, c in enumerate(cand_tokens)
    ]
    pairs.sort(key=lambda item: item[0], reverse=True)
    used_q: set[int] = set()
    used_c: set[int] = set()
    matched: list[float] = []
    for sim, qi, ci in pairs:
        if qi in used_q or ci in used_c:
            continue
        used_q.add(qi)
        used_c.add(ci)
        matched.append(sim)
        if len(matched) == len(query_tokens):
            break
    if len(matched) != len(query_tokens):
        return 0.0
    min_sim = min(matched)
    if len(query_tokens) == 1:
        if min_sim < 0.75:
            return 0.0
    elif min_sim < 0.66:
        return 0.0
    avg_sim = sum(matched) / len(matched)
    extra = len(cand_tokens) - len(query_tokens)
    if extra == 0:
        if len(query_tokens) >= 2:
            return min(0.99, avg_sim + 0.04)
        return avg_sim
    return max(0.0, avg_sim - 0.03 * extra)


def _merged_tokens_match(query_tokens: list[str], cand_tokens: list[str]) -> bool:
    """Whether the query matches with one spoken token covering two name words.

    STT blends adjacent words («φως τραπεζαρίας» -> «φωστραπεζαρίες»), so one
    query token has to stand for the concatenation of two adjacent name tokens.
    The remaining tokens must still line up one-to-one.
    """
    if len(query_tokens) + 1 != len(cand_tokens):
        return False
    for index in range(len(cand_tokens) - 1):
        merged = cand_tokens[index] + cand_tokens[index + 1]
        token = query_tokens[index]
        if difflib.SequenceMatcher(None, token, merged).ratio() < 0.75:
            continue
        # The token must really split between the two words, not just share a
        # suffix with one of them («φωστραπεζαριες» also looks like
        # «τραπεζαριας» alone, but «φωστ|ραπεζαριες» covers both).
        split_ok = any(
            min(
                difflib.SequenceMatcher(None, token[:k], cand_tokens[index]).ratio(),
                difflib.SequenceMatcher(None, token[k:], cand_tokens[index + 1]).ratio(),
            )
            >= 0.55
            for k in range(1, len(token))
        )
        if not split_ok:
            continue
        rest_q = query_tokens[:index] + query_tokens[index + 1 :]
        rest_c = cand_tokens[:index] + cand_tokens[index + 2 :]
        if all(_token_similarity(q, c) >= 0.8 for q, c in zip(rest_q, rest_c)):
            return True
    return False


def _all_tokens_match(query_tokens: list[str], cand_tokens: list[str]) -> bool:
    """Whether every spoken token has its own sufficiently similar name token."""
    if not query_tokens:
        return False
    if _merged_tokens_match(query_tokens, cand_tokens):
        return True
    if len(query_tokens) > len(cand_tokens):
        return False
    pairs = sorted(
        (
            (_token_similarity(q, c), qi, ci)
            for qi, q in enumerate(query_tokens)
            for ci, c in enumerate(cand_tokens)
        ),
        reverse=True,
    )
    used_q: set[int] = set()
    used_c: set[int] = set()
    matched: list[float] = []
    for sim, qi, ci in pairs:
        if qi in used_q or ci in used_c:
            continue
        used_q.add(qi)
        used_c.add(ci)
        matched.append(sim)
        if len(matched) == len(query_tokens):
            break
    # Covering only part of a longer name needs near-exact similarity: one token
    # matching one word of a two-word name at 0.8 is not evidence enough.
    required = 0.9 if len(query_tokens) < len(cand_tokens) else 0.8
    return len(matched) == len(query_tokens) and min(matched) >= required


def _fuzzy_name_score(
    target: str,
    meaningful: str,
    name: str,
    generic_words: frozenset[str],
) -> float:
    """Fuzzy similarity between a spoken target and a single normalized entity name."""
    if not name:
        return 0.0
    name_tokens = name.split()
    name_meaningful_tokens = [w for w in name_tokens if w not in generic_words]
    name_meaningful = " ".join(name_meaningful_tokens)

    if meaningful:
        query_str = meaningful
        query_tokens = meaningful.split()
        cand_str = name_meaningful
        cand_tokens = name_meaningful_tokens
    else:
        query_str = target
        query_tokens = target.split()
        cand_str = name
        cand_tokens = name_tokens

    if not cand_tokens:
        return 0.0

    # Whole-string similarity, plus space-collapsed for compound/split words ("bed room" vs "bedroom").
    score = difflib.SequenceMatcher(None, query_str, cand_str).ratio()
    query_compact = query_str.replace(" ", "")
    cand_compact = cand_str.replace(" ", "")
    if query_compact != query_str or cand_compact != cand_str:
        score = max(score, difflib.SequenceMatcher(None, query_compact, cand_compact).ratio())

    # Order-independent 1-to-1 fuzzy token matching (handles typos, inflections,
    # reordered words, and extra words on the entity name).
    score = max(score, _token_match_score(query_tokens, cand_tokens))
    return score


def _resolve_in_domains(
    command: HACommand,
    entities: list[HAEntity],
    wanted_domains: frozenset[str],
    threshold: float,
    generic_words: frozenset[str],
) -> HAEntity | None:
    """Match the spoken target against entity names in ``wanted_domains``."""
    if not command.target:
        # No name spoken: only act when there is exactly one candidate device.
        candidates = [e for e in entities if e.domain in wanted_domains]
        return candidates[0] if len(candidates) == 1 else None

    target = _strip_articles(_clean_name(command.target))
    if not target:
        return None
    meaningful = " ".join(w for w in target.split() if w not in generic_words).strip()

    prepared: list[tuple[HAEntity, set[str], set[str]]] = []
    for entity in entities:
        if entity.domain not in wanted_domains:
            continue
        # Assist aliases are spoken names too: match them like friendly names.
        names = {
            _clean_name(entity.friendly_name),
            _clean_name(entity.entity_id.split(".", 1)[1]),
        }
        names.update(_clean_name(alias) for alias in entity.aliases if alias.strip())
        names.discard("")
        if not names:
            continue
        meaningful_names = {
            " ".join(w for w in name.split() if w not in generic_words).strip()
            for name in names
        }
        meaningful_names.discard("")
        prepared.append((entity, names, meaningful_names))

    if not prepared:
        return None

    # 1. Exact full-name match (unambiguous winner, even if another entity contains it as a prefix).
    exact_full = [entity for entity, names, _ in prepared if target in names]
    if exact_full:
        return exact_full[0] if len(exact_full) == 1 else None

    # 2. Exact match after stripping generic device words (e.g. "bedroom bulbs" -> "Bedroom lamp").
    if meaningful:
        exact_meaningful = [
            entity
            for entity, names, meaningful_names in prepared
            if meaningful in names or meaningful in meaningful_names
        ]
        if exact_meaningful:
            return exact_meaningful[0] if len(exact_meaningful) == 1 else None

    # 3. Every spoken token matched one-to-one against a name token, with spoken
    #    device words ("φως") accepted for the name's own word ("φωτιστικό").
    #    A unique winner here beats the fuzzy score, which would see only the
    #    non-generic remainder ("τραπεζαρίας") and call it ambiguous.
    aligned = [
        entity
        for entity, names, _ in prepared
        if any(_all_tokens_match(target.split(), name.split()) for name in names)
    ]
    if len(aligned) == 1:
        return aligned[0]

    # 4. Fuzzy fallback when exact matching fails.
    scored: list[tuple[float, HAEntity]] = []
    for entity, names, _ in prepared:
        score = max(_fuzzy_name_score(target, meaningful, name, generic_words) for name in names)
        scored.append((score, entity))

    scored.sort(key=lambda item: item[0], reverse=True)
    best_score, best = scored[0]
    if best_score < threshold:
        return None
    if len(scored) > 1 and best_score - scored[1][0] < 0.05:
        return None
    return best


def resolve_entity(
    command: HACommand,
    entities: list[HAEntity],
    threshold: float = 0.82,
    generic_words: frozenset[str] = GENERIC_WORDS,
) -> HAEntity | None:
    """Match the spoken target against entity names: exact first, then fuzzy.

    On/off and open/close commands resolve the entity first across every
    actionable domain; the matched entity's own domain then decides the
    service. A cover is preferred only as a tie-breaker when the spoken target
    or the verb points at a cover, never as a filter that hides other matches.
    """
    if command.service == "set_cover_position":
        # Position commands only make sense for covers.
        return _resolve_in_domains(
            command, entities, _COVER_DOMAINS, threshold, generic_words
        )
    cover_oriented = command.domain in _COVER_DOMAINS
    if not command.target:
        # No name spoken: only act when there is exactly one candidate device.
        wanted_domains = _COVER_DOMAINS if cover_oriented else _ONOFF_DOMAINS
        return _resolve_in_domains(
            command, entities, wanted_domains, threshold, generic_words
        )

    prefer_cover = cover_oriented or _mentions_cover(command.target)
    non_cover = _resolve_in_domains(
        command, entities, _ONOFF_DOMAINS, threshold, generic_words
    )
    cover = _resolve_in_domains(
        command, entities, _COVER_DOMAINS, threshold, generic_words
    )
    if prefer_cover:
        return cover if cover is not None else non_cover
    return non_cover if non_cover is not None else cover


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
        # The matched entity's domain decides the service: an open/close verb
        # on a switch is turn_on/turn_off, an on/off verb on a cover is
        # open_cover/close_cover.
        if service in {"turn_on", "open_cover"}:
            service = "open_cover" if domain == "cover" else "turn_on"
        elif service in {"turn_off", "close_cover"}:
            service = "close_cover" if domain == "cover" else "turn_off"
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
