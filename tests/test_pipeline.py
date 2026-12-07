"""Unit tests for ConversationPipeline stage ordering and short-circuit behavior."""

from __future__ import annotations

import asyncio
import struct
from unittest.mock import create_autospec

import pytest

from ha_pi_voice_satellite.audio import PCM
from ha_pi_voice_satellite.pipeline import VOICE_STYLE_PROMPT, ConversationPipeline
from ha_pi_voice_satellite.pi_client import PiChat
from ha_pi_voice_satellite.services import ServiceError, WyomingSTT, WyomingTTS


def _sample_pcm(value: int = 1000, samples: int = 160, rate: int = 16000) -> PCM:
    return PCM(audio=struct.pack(f"<{samples}h", *([value] * samples)), rate=rate)


class FakeSTT:
    def __init__(self, result: str = "hello", error: Exception | None = None) -> None:
        self.result = result
        self.error = error
        self.calls: list[PCM] = []

    async def transcribe(self, pcm: PCM) -> str:
        self.calls.append(pcm)
        if self.error is not None:
            raise self.error
        return self.result


class FakeChat:
    def __init__(self, result: str = "world", error: Exception | None = None) -> None:
        self.result = result
        self.error = error
        self.calls: list[str] = []

    async def complete(self, text: str, *, system: str | None = None) -> str:
        self.calls.append(text)
        if self.error is not None:
            raise self.error
        return self.result


class FakeTTS:
    def __init__(self, result: PCM | None = None, error: Exception | None = None) -> None:
        self.result = result if result is not None else _sample_pcm(2000, 320, 16000)
        self.error = error
        self.calls: list[str] = []

    async def synthesize(self, text: str) -> PCM:
        self.calls.append(text)
        if self.error is not None:
            raise self.error
        return self.result


async def test_pipeline_ordered_happy_path_and_greek_unicode() -> None:
    order: list[str] = []
    stages: list[tuple[str, str | None]] = []

    class OrderedSTT:
        async def transcribe(self, pcm: PCM) -> str:
            order.append("stt")
            return "  Γεια σου Ερμή  "

    class OrderedChat:
        async def complete(self, text: str, *, system: str | None = None) -> str:
            order.append(f"chat:{text}")
            return "  Καλημέρα! Τι κάνεις;  "

    expected_pcm = _sample_pcm(3000, 640, 16000)

    class OrderedTTS:
        async def synthesize(self, text: str) -> PCM:
            order.append(f"tts:{text}")
            return expected_pcm

    pipeline = ConversationPipeline(OrderedSTT(), OrderedChat(), OrderedTTS())
    result = await pipeline.respond(
        _sample_pcm(),
        on_stage=lambda stage, payload: stages.append((stage, payload)),
    )

    assert result == expected_pcm
    assert order == [
        "stt",
        "chat:Γεια σου Ερμή",
        "tts:Καλημέρα! Τι κάνεις;",
    ]
    assert stages == [
        ("stt_end", "Γεια σου Ερμή"),
        ("intent_start", None),
        ("intent_end", "Καλημέρα! Τι κάνεις;"),
        ("tts_start", "Καλημέρα! Τι κάνεις;"),
        ("tts_end", None),
    ]


async def test_pipeline_with_real_adapter_autospecs() -> None:
    stt = create_autospec(WyomingSTT, instance=True, spec_set=True)
    chat = create_autospec(PiChat, instance=True, spec_set=True)
    tts = create_autospec(WyomingTTS, instance=True, spec_set=True)

    input_pcm = _sample_pcm(1200, 320, 16000)
    output_pcm = _sample_pcm(2400, 480, 16000)
    stt.transcribe.return_value = "check status"
    chat.complete.return_value = "all green"
    tts.synthesize.return_value = output_pcm

    pipeline = ConversationPipeline(stt, chat, tts)
    result = await pipeline.respond(input_pcm)

    assert result == output_pcm
    stt.transcribe.assert_awaited_once_with(input_pcm)
    chat.complete.assert_awaited_once_with("check status", system=VOICE_STYLE_PROMPT)
    tts.synthesize.assert_awaited_once_with("all green")


async def test_pipeline_empty_input_skips_all_stages() -> None:
    stt = FakeSTT("hello")
    chat = FakeChat("hi")
    tts = FakeTTS()
    pipeline = ConversationPipeline(stt, chat, tts)

    result = await pipeline.respond(PCM(audio=b"", rate=16000))

    assert result is None
    assert stt.calls == []
    assert chat.calls == []
    assert tts.calls == []


async def test_pipeline_empty_transcript_skips_chat_and_tts() -> None:
    stt = FakeSTT("   \n\t  ")
    chat = FakeChat("should not run")
    tts = FakeTTS()
    stages: list[tuple[str, str | None]] = []
    pipeline = ConversationPipeline(stt, chat, tts)

    result = await pipeline.respond(
        _sample_pcm(),
        on_stage=lambda stage, payload: stages.append((stage, payload)),
    )

    assert result is None
    assert len(stt.calls) == 1
    assert chat.calls == []
    assert tts.calls == []
    assert stages == [("stt_end", "")]


async def test_pipeline_empty_reply_skips_tts() -> None:
    stt = FakeSTT("hello")
    chat = FakeChat("   ")
    tts = FakeTTS()
    stages: list[tuple[str, str | None]] = []
    pipeline = ConversationPipeline(stt, chat, tts)

    result = await pipeline.respond(
        _sample_pcm(),
        on_stage=lambda stage, payload: stages.append((stage, payload)),
    )

    assert result is None
    assert len(stt.calls) == 1
    assert chat.calls == ["hello"]
    assert tts.calls == []
    assert stages == [
        ("stt_end", "hello"),
        ("intent_start", None),
        ("intent_end", ""),
    ]


async def test_pipeline_empty_tts_audio_returns_none() -> None:
    stt = FakeSTT("hello")
    chat = FakeChat("hi")
    tts = FakeTTS(result=PCM(audio=b"", rate=16000))
    pipeline = ConversationPipeline(stt, chat, tts)

    result = await pipeline.respond(_sample_pcm())
    assert result is None


async def test_pipeline_propagates_service_error_and_cancellation() -> None:
    stt = FakeSTT(error=ServiceError("stt failed", stage="stt"))
    chat = FakeChat()
    tts = FakeTTS()
    pipeline = ConversationPipeline(stt, chat, tts)

    with pytest.raises(ServiceError) as exc_info:
        await pipeline.respond(_sample_pcm())
    assert exc_info.value.stage == "stt"
    assert chat.calls == []
    assert tts.calls == []

    class CancellingChat:
        async def complete(self, text: str, *, system: str | None = None) -> str:
            raise asyncio.CancelledError()

    cancel_pipeline = ConversationPipeline(FakeSTT("hi"), CancellingChat(), tts)
    with pytest.raises(asyncio.CancelledError):
        await cancel_pipeline.respond(_sample_pcm())
    assert tts.calls == []


async def test_pipeline_rejects_non_pcm_input() -> None:
    pipeline = ConversationPipeline(FakeSTT(), FakeChat(), FakeTTS())
    with pytest.raises(TypeError):
        await pipeline.respond(b"\x00\x00")  # type: ignore[arg-type]


def test_split_for_speech_keeps_sentences_and_respects_limit() -> None:
    from ha_pi_voice_satellite.pipeline import split_for_speech

    text = "Πρώτη πρόταση. Δεύτερη πρόταση;\n\nΤρίτη πρόταση!"
    # Short sentences are merged into one natural chunk under the limit.
    assert split_for_speech(text) == ["Πρώτη πρόταση. Δεύτερη πρόταση; Τρίτη πρόταση!"]
    assert split_for_speech(text, max_chars=16) == ["Πρώτη πρόταση.", "Δεύτερη πρόταση;", "Τρίτη πρόταση!"]
    assert split_for_speech("   ") == []
    long_sentence = "λέξη " * 40
    for chunk in split_for_speech(long_sentence, max_chars=50):
        assert 0 < len(chunk) <= 50
    with pytest.raises(TypeError):
        split_for_speech(None)  # type: ignore[arg-type]


async def test_pipeline_streams_speech_chunks_to_on_audio() -> None:
    from ha_pi_voice_satellite.pipeline import split_for_speech

    sentence = "Αυτή είναι μια αρκετά μεγάλη πρόταση για να γεμίσει το όριο του κομματιού. "
    reply = sentence * 6
    expected = split_for_speech(reply)
    assert len(expected) > 1
    stt = FakeSTT("ερώτηση")
    chat = FakeChat(reply.strip())
    tts = FakeTTS()
    pipeline = ConversationPipeline(stt, chat, tts)
    played: list[PCM] = []

    async def on_audio(chunk: PCM) -> None:
        played.append(chunk)

    result = await pipeline.respond(_sample_pcm(), on_audio=on_audio)

    assert result is None
    from ha_pi_voice_satellite.pipeline import build_ack_text

    assert tts.calls == [build_ack_text("el"), *expected]
    assert played == [tts.result] * (len(expected) + 1)


async def test_pipeline_chunked_mode_propagates_tts_error() -> None:
    tts = FakeTTS(error=ServiceError("boom", stage="tts"))
    pipeline = ConversationPipeline(FakeSTT("q"), FakeChat("Μία. Δύο."), tts)
    played: list[PCM] = []

    async def on_audio(chunk: PCM) -> None:
        played.append(chunk)

    with pytest.raises(ServiceError):
        await pipeline.respond(_sample_pcm(), on_audio=on_audio)
    assert played == []


async def test_pipeline_marks_answer_for_tts_style() -> None:
    from ha_pi_voice_satellite.pipeline import VOICE_STYLE_PROMPT

    seen: list[str | None] = []

    class RecordingChat:
        async def complete(self, text: str, *, system: str | None = None) -> str:
            seen.append(system)
            return "Ok."

    pipeline = ConversationPipeline(FakeSTT("q"), RecordingChat(), FakeTTS())
    await pipeline.respond(_sample_pcm())
    assert seen == [VOICE_STYLE_PROMPT]


async def test_pipeline_voice_prompt_follows_configured_language() -> None:
    from ha_pi_voice_satellite.pipeline import build_voice_style_prompt

    seen: list[str | None] = []

    class RecordingChat:
        async def complete(self, text: str, *, system: str | None = None) -> str:
            seen.append(system)
            return "Ok."

    pipeline = ConversationPipeline(FakeSTT("q"), RecordingChat(), FakeTTS(), language="en")
    await pipeline.respond(_sample_pcm())
    assert seen == [build_voice_style_prompt("en")]
    assert "Αγγλικά" in seen[0]
    assert "Ελληνικά" not in seen[0]


async def test_pipeline_custom_system_prompt_replaces_builtin_and_fills_language() -> None:
    seen: list[str | None] = []

    class RecordingChat:
        async def complete(self, text: str, *, system: str | None = None) -> str:
            seen.append(system)
            return "Ok."

    pipeline = ConversationPipeline(
        FakeSTT("q"),
        RecordingChat(),
        FakeTTS(),
        language="en",
        system_prompt="Answer briefly in {language} ({language_code}).",
    )
    await pipeline.respond(_sample_pcm())
    assert seen == ["Answer briefly in Αγγλικά (en)."]


async def test_pipeline_ha_only_skips_chat_when_fastpath_misses() -> None:
    class NeverFastpath:
        async def handle(self, text: str) -> str | None:
            return None

    class FailingChat:
        async def complete(self, text: str, *, system: str | None = None) -> str:
            raise AssertionError("chat must not be called in HA-only mode")

    pipeline = ConversationPipeline(
        FakeSTT("q"), FailingChat(), FakeTTS(), fastpath=NeverFastpath(), ha_only=True
    )
    result = await pipeline.respond(_sample_pcm())
    assert result is not None and result.audio
