"""Single-turn conversation pipeline: STT -> Hermes chat -> TTS."""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol

from .audio import PCM
from .services import ServiceError


class STTAdapter(Protocol):
    """Speech-to-text adapter boundary."""

    async def transcribe(self, pcm: PCM) -> str: ...


class ChatAdapter(Protocol):
    """Chat completion adapter boundary."""

    async def complete(self, text: str) -> str: ...


class TTSAdapter(Protocol):
    """Text-to-speech adapter boundary."""

    async def synthesize(self, text: str) -> PCM: ...


StageCallback = Callable[[str, str | None], None]


class ConversationPipeline:
    """Stateless single-turn orchestrator for STT -> chat -> TTS stage ordering."""

    def __init__(
        self,
        stt: STTAdapter,
        chat: ChatAdapter,
        tts: TTSAdapter,
    ) -> None:
        self._stt = stt
        self._chat = chat
        self._tts = tts

    async def respond(
        self,
        pcm: PCM,
        *,
        on_stage: StageCallback | None = None,
    ) -> PCM | None:
        """Run STT -> chat -> TTS for one utterance; return None if transcript or reply is empty."""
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
        raw_reply = await self._chat.complete(transcript)
        if not isinstance(raw_reply, str):
            raise ServiceError("Chat adapter returned non-text reply", stage="hermes")
        reply = raw_reply.strip()
        if on_stage is not None:
            on_stage("intent_end", reply)
        if not reply:
            return None

        if on_stage is not None:
            on_stage("tts_start", reply)
        response_pcm = await self._tts.synthesize(reply)
        if not isinstance(response_pcm, PCM):
            raise ServiceError("TTS adapter returned invalid audio object", stage="tts")
        if on_stage is not None:
            on_stage("tts_end", None)
        if not response_pcm.audio:
            return None
        return response_pcm


__all__ = [
    "ChatAdapter",
    "ConversationPipeline",
    "STTAdapter",
    "StageCallback",
    "TTSAdapter",
]
