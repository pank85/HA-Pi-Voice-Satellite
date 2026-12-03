"""Single-turn conversation pipeline: STT -> Hermes chat -> TTS."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from typing import Protocol

from .audio import PCM
from .services import ServiceError


class STTAdapter(Protocol):
    """Speech-to-text adapter boundary."""

    async def transcribe(self, pcm: PCM) -> str: ...


class ChatAdapter(Protocol):
    """Chat completion adapter boundary."""

    async def complete(self, text: str, *, system: str | None = None) -> str: ...


class TTSAdapter(Protocol):
    """Text-to-speech adapter boundary."""

    async def synthesize(self, text: str) -> PCM: ...


StageCallback = Callable[[str, str | None], None]
AudioCallback = Callable[[PCM], Awaitable[None]]

# The answer is spoken by the satellite speaker, so ask for speakable output.
_SPOKEN_LANGUAGE_NAMES = {
    "el": "Ελληνικά",
    "en": "Αγγλικά",
    "de": "Γερμανικά",
    "fr": "Γαλλικά",
    "it": "Ιταλικά",
    "es": "Ισπανικά",
    "pt": "Πορτογαλικά",
}


def build_voice_style_prompt(language: str = "el") -> str:
    """System instruction for turns whose answer is spoken by the satellite."""
    code = (language or "el").strip().lower()
    name = _SPOKEN_LANGUAGE_NAMES.get(code, code)
    return (
        "Η απάντησή σου θα ακουστεί από ηχείο ως ομιλία (TTS). "
        f"Γράψε ΜΟΝΟ στα {name}. "
        "Απάντα σύντομα (2-4 προτάσεις), σε φυσικό προφορικό λόγο. "
        "Μη χρησιμοποιείς URLs, logs, κώδικα, πίνακες, markdown, emoji, bullets, "
        "παύλες ή άλλα σύμβολα που δεν προφέρονται - μόνο απλές προτάσεις με "
        "τελείες, κόμματα και ερωτηματικά. "
        "Για εντολές σε συσκευές εκτέλεσε αμέσως: μία αναζήτηση με το όνομα της συσκευής "
        "και μετά κατευθείαν την ενέργεια. Μην ανακοινώνεις ενδιάμεσα βήματα και μην "
        "κάνεις δεύτερη αναζήτηση σε άλλη κατηγορία εκτός αν δεν βρεθεί τίποτα."
    )


VOICE_STYLE_PROMPT = build_voice_style_prompt("el")

_SENTENCE_BOUNDARY = re.compile(r"(?<=[.!?;·…])\s+|\n+")
DEFAULT_SPEECH_CHUNK_CHARS = 400


def split_for_speech(text: str, max_chars: int = DEFAULT_SPEECH_CHUNK_CHARS) -> list[str]:
    """Split a reply into sentence-sized TTS chunks that still read naturally."""
    if not isinstance(text, str):
        raise TypeError("text must be a string")
    if max_chars < 1:
        raise ValueError("max_chars must be positive")
    parts = [part.strip() for part in _SENTENCE_BOUNDARY.split(text) if part.strip()]
    chunks: list[str] = []
    current = ""
    for part in parts:
        while len(part) > max_chars:
            cut = part.rfind(" ", 0, max_chars)
            cut = cut if cut > 0 else max_chars
            if current:
                chunks.append(current)
                current = ""
            chunks.append(part[:cut].strip())
            part = part[cut:].strip()
        if not part:
            continue
        candidate = f"{current} {part}".strip()
        if current and len(candidate) > max_chars:
            chunks.append(current)
            current = part
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks


class ConversationPipeline:
    """Stateless single-turn orchestrator for STT -> chat -> TTS stage ordering."""

    def __init__(
        self,
        stt: STTAdapter,
        chat: ChatAdapter,
        tts: TTSAdapter,
        *,
        language: str = "el",
    ) -> None:
        self._stt = stt
        self._chat = chat
        self._tts = tts
        self._voice_prompt = build_voice_style_prompt(language)

    async def respond(
        self,
        pcm: PCM,
        *,
        on_stage: StageCallback | None = None,
        on_audio: AudioCallback | None = None,
    ) -> PCM | None:
        """Run STT -> chat -> TTS for one utterance; return None if transcript or reply is empty.

        With ``on_audio`` the reply is spoken sentence by sentence: each chunk is
        synthesized (with the next one prefetched during playback) and handed to
        the callback as soon as it is ready, so playback starts before the whole
        answer is synthesized. The return value is then always None.
        """
        if not isinstance(pcm, PCM):
            raise TypeError("pcm must be a PCM instance")
        if not pcm.audio:
            return None

        raw_transcript = await self._stt.transcribe(pcm)
        if not isinstance(raw_transcript, str):
            raise ServiceError("STT adapter returned non-text transcript", stage="stt")
        transcript = raw_transcript.strip()
        if on_stage is not None:
            on_stage("stt_end", transcript)
        if not transcript:
            return None

        if on_stage is not None:
            on_stage("intent_start", None)
        raw_reply = await self._chat.complete(transcript, system=self._voice_prompt)
        if not isinstance(raw_reply, str):
            raise ServiceError("Chat adapter returned non-text reply", stage="hermes")
        reply = raw_reply.strip()
        if on_stage is not None:
            on_stage("intent_end", reply)
        if not reply:
            return None

        if on_stage is not None:
            on_stage("tts_start", reply)
        if on_audio is None:
            response_pcm = await self._tts.synthesize(reply)
            if not isinstance(response_pcm, PCM):
                raise ServiceError("TTS adapter returned invalid audio object", stage="tts")
            if on_stage is not None:
                on_stage("tts_end", None)
            if not response_pcm.audio:
                return None
            return response_pcm

        chunks = split_for_speech(reply)
        pending: asyncio.Task[PCM] | None = None
        try:
            pending = asyncio.create_task(self._tts.synthesize(chunks[0]))
            for index in range(len(chunks)):
                current = pending
                if current is None:
                    break
                pending = None
                chunk_pcm = await current
                if index + 1 < len(chunks):
                    pending = asyncio.create_task(self._tts.synthesize(chunks[index + 1]))
                if not isinstance(chunk_pcm, PCM):
                    raise ServiceError("TTS adapter returned invalid audio object", stage="tts")
                if chunk_pcm.audio:
                    await on_audio(chunk_pcm)
        finally:
            if pending is not None:
                pending.cancel()
                try:
                    await pending
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass
        if on_stage is not None:
            on_stage("tts_end", None)
        return None


__all__ = [
    "ChatAdapter",
    "ConversationPipeline",
    "STTAdapter",
    "StageCallback",
    "TTSAdapter",
]
