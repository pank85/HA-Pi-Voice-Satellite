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


_ACK_TEXT = {
    "el": "Το κοιτάζω.",
    "en": "Let me check.",
}


def build_ack_text(language: str = "el") -> str:
    """Short spoken acknowledgement so the user knows the request started."""
    return _ACK_TEXT.get((language or "el").strip().lower(), _ACK_TEXT["en"])


VOICE_PROMPT_TEMPLATE = (
    "Η απάντησή σου θα ακουστεί από ηχείο ως ομιλία (TTS). "
    "Γράψε ΜΟΝΟ στα {language}. "
    "Απάντα σύντομα (2-4 προτάσεις), σε φυσικό προφορικό λόγο. "
    "Μη χρησιμοποιείς URLs, logs, κώδικα, πίνακες, markdown, emoji, bullets, "
    "παύλες ή άλλα σύμβολα που δεν προφέρονται - μόνο απλές προτάσεις με "
    "τελείες, κόμματα και ερωτηματικά. "
    "Για εντολές σε συσκευές εκτέλεσε αμέσως: μία αναζήτηση με το όνομα της συσκευής "
    "και μετά κατευθείαν την ενέργεια. Μην ανακοινώνεις ενδιάμεσα βήματα και μην "
    "κάνεις δεύτερη αναζήτηση σε άλλη κατηγορία εκτός αν δεν βρεθεί τίποτα."
)


def build_voice_style_prompt(language: str = "el", template: str | None = None) -> str:
    """System instruction for turns whose answer is spoken by the satellite.

    A configured ``template`` replaces the built-in prompt; ``{language}`` and
    ``{language_code}`` are filled with the spoken language name and ISO code.
    """
    code = (language or "el").strip().lower()
    name = _SPOKEN_LANGUAGE_NAMES.get(code, code)
    custom = (template or "").strip()
    if custom:
        return custom.replace("{language}", name).replace("{language_code}", code)
    return VOICE_PROMPT_TEMPLATE.replace("{language}", name)


VOICE_STYLE_PROMPT = build_voice_style_prompt("el")


def spoken_text(text: str) -> str:
    """Convert common Markdown syntax to text suitable for speech."""
    text = re.sub(r"```[^\n]*\n?([\s\S]*?)```", r"\1", text)
    text = re.sub(r"!?\[([^\]]+)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"(?m)^\s{0,3}(?:#{1,6}\s+|[-+*]\s+|\d+[.)]\s+|>\s*)", "", text)
    text = re.sub(r"(`+|\*\*|__|\*)(.+?)\1", r"\2", text)
    text = _ITALIC.sub(r"\1", text)
    return text.strip()


# Underscore emphasis only at word boundaries, so foo_bar_baz and URLs survive.
_ITALIC = re.compile(r"(?<!\w)_(?=\S)(.+?)(?<=\S)_(?!\w)")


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
        fastpath: object | None = None,
        ha_only: bool = False,
        system_prompt: str | None = None,
    ) -> None:
        self._stt = stt
        self._chat = chat
        self._tts = tts
        self._fastpath = fastpath
        self._ha_only = ha_only
        self._ack_text = build_ack_text(language)
        self._voice_prompt = build_voice_style_prompt(language, system_prompt)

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
        fast_reply: str | None = None
        if self._fastpath is not None:
            fast_reply = await self._fastpath.handle(transcript)
        if fast_reply is not None:
            reply = fast_reply.strip()
            if on_stage is not None:
                on_stage("intent_end", reply)
        elif self._ha_only:
            reply = "Δεν το κατάλαβα."
            if on_stage is not None:
                on_stage("intent_end", reply)
        else:
            chat_task = asyncio.create_task(
                self._chat.complete(transcript, system=self._voice_prompt)
            )
            if on_audio is not None:
                # Speak a short acknowledgement while Hermes works; never fail the
                # turn because the ack itself could not be spoken.
                try:
                    ack_pcm = await self._tts.synthesize(self._ack_text)
                    if isinstance(ack_pcm, PCM) and ack_pcm.audio:
                        await on_audio(ack_pcm)
                except (ServiceError, OSError, ValueError):
                    pass
            try:
                raw_reply = await chat_task
            except BaseException:
                chat_task.cancel()
                raise
            if not isinstance(raw_reply, str):
                raise ServiceError("Chat adapter returned non-text reply", stage="pi")
            reply = raw_reply.strip()
            if on_stage is not None:
                on_stage("intent_end", reply)
        speech = spoken_text(reply)
        if not reply or not speech:
            return None

        if on_stage is not None:
            on_stage("tts_start", reply)
        if on_audio is None:
            response_pcm = await self._tts.synthesize(speech)
            if not isinstance(response_pcm, PCM):
                raise ServiceError("TTS adapter returned invalid audio object", stage="tts")
            if on_stage is not None:
                on_stage("tts_end", None)
            if not response_pcm.audio:
                return None
            return response_pcm

        chunks = split_for_speech(speech)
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
