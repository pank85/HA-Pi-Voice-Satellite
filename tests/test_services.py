"""Unit tests for Wyoming and HTTP STT/TTS adapters."""

from __future__ import annotations

import asyncio
import json
import math
import struct
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import pytest
from wyoming.asr import Transcribe, Transcript
from wyoming.audio import AudioChunk, AudioStart, AudioStop
from wyoming.client import AsyncClient
from wyoming.error import Error as WyomingError
from wyoming.event import Event, async_read_event, async_write_event
from wyoming.info import AsrModel, AsrProgram, Attribution, Describe, Info, TtsProgram, TtsVoice, TtsVoiceSpeaker
from wyoming.tts import Synthesize, SynthesizeVoice

from ha_pi_voice_satellite.audio import MAX_AUDIO_SECONDS, PCM, max_pcm_bytes, pcm_rms
from ha_pi_voice_satellite.config import Settings
from ha_pi_voice_satellite.services import (
    MAX_HTTP_RESPONSE_BYTES,
    MAX_TEXT_CHARS,
    STT_CHUNK_BYTES,
    ServiceError,
    TtsVoiceInfo,
    VoiceInfo,
    WyomingSTT,
    WyomingTTS,
    describe_wyoming,
)

SECRET_API_KEY = "sk-test-super-secret-token-99999"


def _make_settings(**overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "satellite_host": "192.168.1.50",
        "stt_uri": "tcp://192.0.2.20:10300",
        "tts_uri": "tcp://192.0.2.20:10200",
        "tts_voice": "el_GR-rapunzelina-medium",
        "request_timeout": 5.0,
        "output_sample_rate": 16000,
    }
    defaults.update(overrides)
    return Settings(**defaults)


def _sine_pcm(rate: int, duration: float, *, freq: float = 440.0, amp: int = 10000) -> PCM:
    num_frames = int(round(rate * duration))
    samples = [
        int(amp * math.sin(2.0 * math.pi * freq * i / rate))
        for i in range(num_frames)
    ]
    return PCM(audio=struct.pack(f"<{num_frames}h", *samples), rate=rate)


class _MemoryStreamWriter:
    """In-memory StreamWriter-compatible double for real Wyoming wire framing."""

    def __init__(self) -> None:
        self.buffer = bytearray()
        self.closed = False
        self.wait_closed_called = False

    def write(self, data: bytes) -> None:
        self.buffer.extend(data)

    def writelines(self, data: Any) -> None:
        for chunk in data:
            self.buffer.extend(chunk)

    async def drain(self) -> None:
        await asyncio.sleep(0)

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        self.wait_closed_called = True


async def _serialize_events(events: list[Event]) -> bytes:
    writer = _MemoryStreamWriter()
    for event in events:
        await async_write_event(event, writer)  # type: ignore[arg-type]
    return bytes(writer.buffer)


async def _deserialize_events(wire_bytes: bytes) -> list[Event]:
    reader = asyncio.StreamReader()
    reader.feed_data(wire_bytes)
    reader.feed_eof()
    out: list[Event] = []
    while True:
        event = await async_read_event(reader)
        if event is None:
            break
        out.append(event)
    return out


class WireWyomingClient(AsyncClient):
    """AsyncClient subclass backed by in-memory StreamReader/StreamWriter (no sockets)."""

    def __init__(self, uri: str, response_wire: bytes) -> None:
        super().__init__()
        self.uri = uri
        self._response_wire = response_wire
        self.connected = False
        self.disconnected = False
        self.writer_double = _MemoryStreamWriter()

    async def connect(self) -> None:
        reader = asyncio.StreamReader()
        reader.feed_data(self._response_wire)
        reader.feed_eof()
        self._reader = reader
        self._writer = self.writer_double  # type: ignore[assignment]
        self.connected = True

    async def disconnect(self) -> None:
        self.disconnected = True
        writer = self._writer
        self._reader = None
        self._writer = None
        if writer is not None:
            writer.close()
            await writer.wait_closed()

    async def sent_events(self) -> list[Event]:
        return await _deserialize_events(bytes(self.writer_double.buffer))


class ScriptedWyomingClient(AsyncClient):
    """Deterministic fake Wyoming client for protocol, error, timeout, and cancellation tests."""

    def __init__(
        self,
        uri: str,
        incoming: list[Event | None] | None = None,
        *,
        on_connect: Callable[[], Awaitable[None]] | None = None,
        on_read: Callable[[int], Awaitable[Event | None]] | None = None,
        on_write: Callable[[Event], Awaitable[None]] | None = None,
        on_disconnect: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        super().__init__()
        self.uri = uri
        self._incoming = list(incoming or [])
        self._on_connect = on_connect
        self._on_read = on_read
        self._on_write = on_write
        self._on_disconnect = on_disconnect
        self.sent: list[Event] = []
        self.connect_calls = 0
        self.disconnect_calls = 0
        self.read_calls = 0

    async def connect(self) -> None:
        self.connect_calls += 1
        if self._on_connect is not None:
            await self._on_connect()

    async def disconnect(self) -> None:
        self.disconnect_calls += 1
        if self._on_disconnect is not None:
            await self._on_disconnect()

    async def write_event(self, event: Event) -> None:
        self.sent.append(event)
        if self._on_write is not None:
            await self._on_write(event)

    async def read_event(self) -> Event | None:
        idx = self.read_calls
        self.read_calls += 1
        if self._on_read is not None:
            return await self._on_read(idx)
        if idx < len(self._incoming):
            return self._incoming[idx]
        return None


# ---------------------------------------------------------------------------
# WyomingSTT tests
# ---------------------------------------------------------------------------


async def test_wyoming_stt_wire_protocol_order_metadata_and_greek() -> None:
    greek_text = "Καλημέρα! Τι καιρό κάνει σήμερα στην Αθήνα;"
    response_wire = await _serialize_events([Transcript(text=f"  {greek_text}\n").event()])
    clients: list[WireWyomingClient] = []

    def factory(uri: str) -> AsyncClient:
        client = WireWyomingClient(uri, response_wire)
        clients.append(client)
        return client

    # Use 22050 Hz and > STT_CHUNK_BYTES to verify actual PCM metadata & chunking
    pcm = PCM(audio=b"\x10\x00" * (STT_CHUNK_BYTES // 2 + 123), rate=22050)
    settings = _make_settings(stt_uri="tcp://192.0.2.20:10300")
    stt = WyomingSTT(settings, client_factory=factory)

    transcript = await stt.transcribe(pcm)

    assert transcript == greek_text
    assert len(clients) == 1
    client = clients[0]
    assert client.uri == "tcp://192.0.2.20:10300"
    assert client.connected is True
    assert client.disconnected is True
    assert client.writer_double.closed is True
    assert client.writer_double.wait_closed_called is True

    sent = await client.sent_events()
    assert Transcribe.is_type(sent[0].type)
    assert Transcribe.from_event(sent[0]).language == "el"
    assert AudioStart.is_type(sent[1].type)
    start = AudioStart.from_event(sent[1])
    assert (start.rate, start.width, start.channels) == (22050, 2, 1)

    chunk_events = sent[2:-1]
    assert len(chunk_events) == 2
    reassembled = bytearray()
    for ev in chunk_events:
        assert AudioChunk.is_type(ev.type)
        chunk = AudioChunk.from_event(ev)
        assert (chunk.rate, chunk.width, chunk.channels) == (22050, 2, 1)
        reassembled.extend(chunk.audio)
    assert bytes(reassembled) == pcm.audio
    assert AudioStop.is_type(sent[-1].type)


async def test_wyoming_stt_opens_new_connection_per_turn_and_allows_empty_transcript() -> None:
    created: list[ScriptedWyomingClient] = []
    responses = [[Transcript(text="Πρώτη φράση").event()], [Transcript(text="   ").event()]]

    def factory(uri: str) -> AsyncClient:
        client = ScriptedWyomingClient(uri, responses[len(created)])
        created.append(client)
        return client

    stt = WyomingSTT(_make_settings(), client_factory=factory)
    pcm = PCM(audio=b"\x01\x00" * 100, rate=16000)

    assert await stt.transcribe(pcm) == "Πρώτη φράση"
    assert await stt.transcribe(pcm) == ""
    assert len(created) == 2
    assert created[0] is not created[1]
    assert all(c.connect_calls == 1 and c.disconnect_calls == 1 for c in created)


@pytest.mark.parametrize(
    "incoming_events",
    [
        [None],
        [WyomingError(text="internal-secret-backend-trace", code="500").event()],
        [AudioStart(rate=16000, width=2, channels=1).event()],
        [Event(type="transcript", data={})],
        [Event(type="transcript", data={"text": 12345})],
        [Transcript(text="α" * (MAX_TEXT_CHARS + 1)).event()],
    ],
)
async def test_wyoming_stt_rejects_eof_error_malformed_and_oversize_and_closes(
    incoming_events: list[Event | None],
) -> None:
    client = ScriptedWyomingClient("tcp://192.0.2.20:10300", incoming_events)
    stt = WyomingSTT(_make_settings(), client_factory=lambda _uri: client)
    pcm = PCM(audio=b"\x01\x00" * 16, rate=16000)

    with pytest.raises(ServiceError) as exc_info:
        await stt.transcribe(pcm)

    assert exc_info.value.stage == "stt"
    assert "internal-secret-backend-trace" not in str(exc_info.value)
    assert client.disconnect_calls == 1


async def test_wyoming_stt_rejects_empty_or_oversize_input_before_connecting() -> None:
    connected = False

    def factory(uri: str) -> AsyncClient:
        nonlocal connected
        connected = True
        return ScriptedWyomingClient(uri)

    stt = WyomingSTT(_make_settings(), client_factory=factory)

    with pytest.raises(ServiceError, match="empty"):
        await stt.transcribe(PCM(audio=b"", rate=16000))

    oversize_bytes = max_pcm_bytes(16000, MAX_AUDIO_SECONDS) + 2
    with pytest.raises(ServiceError, match="maximum"):
        await stt.transcribe(PCM(audio=b"\x00" * oversize_bytes, rate=16000))

    assert connected is False


async def test_wyoming_stt_timeout_and_cancellation_cleanup() -> None:
    async def hang_read(_idx: int) -> Event | None:
        await asyncio.sleep(10)
        return None

    timeout_client = ScriptedWyomingClient("tcp://192.0.2.20:10300", on_read=hang_read)
    stt_fast = WyomingSTT(
        _make_settings(request_timeout=0.05),
        client_factory=lambda _uri: timeout_client,
    )
    pcm = PCM(audio=b"\x01\x00" * 16, rate=16000)

    with pytest.raises(ServiceError, match="timed out"):
        await stt_fast.transcribe(pcm)
    assert timeout_client.disconnect_calls == 1

    entered_read = asyncio.Event()

    async def wait_forever(_idx: int) -> Event | None:
        entered_read.set()
        await asyncio.Event().wait()
        return None

    cancel_client = ScriptedWyomingClient("tcp://192.0.2.20:10300", on_read=wait_forever)
    stt_cancel = WyomingSTT(
        _make_settings(request_timeout=5.0),
        client_factory=lambda _uri: cancel_client,
    )
    task = asyncio.create_task(stt_cancel.transcribe(pcm))
    await entered_read.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert cancel_client.disconnect_calls == 1


# ---------------------------------------------------------------------------
# WyomingTTS tests
# ---------------------------------------------------------------------------


async def test_wyoming_tts_wire_voice_greek_and_resampling_22050_to_16000() -> None:
    piper_pcm = _sine_pcm(22050, 0.5)
    half = (len(piper_pcm.audio) // 4) * 2
    response_wire = await _serialize_events(
        [
            AudioStart(rate=22050, width=2, channels=1).event(),
            AudioChunk(rate=22050, width=2, channels=1, audio=piper_pcm.audio[:half]).event(),
            AudioChunk(rate=22050, width=2, channels=1, audio=piper_pcm.audio[half:]).event(),
            AudioStop().event(),
        ]
    )
    clients: list[WireWyomingClient] = []

    def factory(uri: str) -> AsyncClient:
        client = WireWyomingClient(uri, response_wire)
        clients.append(client)
        return client

    settings = _make_settings(
        tts_uri="tcp://192.0.2.20:10200",
        tts_voice="el_GR-rapunzelina-medium",
        output_sample_rate=16000,
    )
    tts = WyomingTTS(settings, client_factory=factory)
    greek_reply = "Ο καιρός στην Αθήνα είναι ηλιόλουστος."

    result = await tts.synthesize(greek_reply)

    assert result.rate == 16000
    assert result.width == 2
    assert result.channels == 1
    assert len(result.audio) % result.frame_size == 0
    assert result.duration_seconds == pytest.approx(piper_pcm.duration_seconds, abs=2 / 16000)
    assert pcm_rms(result.audio) == pytest.approx(pcm_rms(piper_pcm.audio), rel=0.05)

    assert len(clients) == 1
    client = clients[0]
    assert client.uri == "tcp://192.0.2.20:10200"
    assert client.disconnected is True
    sent = await client.sent_events()
    assert len(sent) == 1
    assert Synthesize.is_type(sent[0].type)
    synth = Synthesize.from_event(sent[0])
    assert synth.text == greek_reply
    assert synth.voice == SynthesizeVoice(name="el_GR-rapunzelina-medium")


async def test_wyoming_tts_identity_rate_preservation() -> None:
    source = _sine_pcm(16000, 0.2)
    client = ScriptedWyomingClient(
        "tcp://192.0.2.20:10200",
        [
            AudioStart(rate=16000, width=2, channels=1).event(),
            AudioChunk(rate=16000, width=2, channels=1, audio=source.audio).event(),
            AudioStop().event(),
        ],
    )
    tts = WyomingTTS(
        _make_settings(output_sample_rate=16000, tts_voice="custom-voice"),
        client_factory=lambda _uri: client,
    )

    out = await tts.synthesize("Γεια")
    assert out == source
    assert out.audio == source.audio
    synth = Synthesize.from_event(client.sent[0])
    assert synth.voice == SynthesizeVoice(name="custom-voice")
    assert client.disconnect_calls == 1


@pytest.mark.parametrize(
    "events",
    [
        # EOF before AudioStart
        [None],
        # Wyoming Error before AudioStart
        [WyomingError(text="secret-piper-error", code="voice_missing").event()],
        # Out of order: chunk before start
        [AudioChunk(rate=22050, width=2, channels=1, audio=b"\x00\x01").event()],
        # Out of order: stop before start
        [AudioStop().event()],
        # Unsupported width (8-bit)
        [AudioStart(rate=22050, width=1, channels=1).event()],
        # Unsupported channels (stereo)
        [AudioStart(rate=22050, width=2, channels=2).event()],
        # Invalid rate
        [AudioStart(rate=0, width=2, channels=1).event()],
        # Duplicate AudioStart
        [
            AudioStart(rate=22050, width=2, channels=1).event(),
            AudioStart(rate=22050, width=2, channels=1).event(),
        ],
        # Chunk metadata mismatch
        [
            AudioStart(rate=22050, width=2, channels=1).event(),
            AudioChunk(rate=16000, width=2, channels=1, audio=b"\x00\x00").event(),
            AudioStop().event(),
        ],
        # EOF mid-stream before AudioStop
        [
            AudioStart(rate=22050, width=2, channels=1).event(),
            AudioChunk(rate=22050, width=2, channels=1, audio=b"\x00\x00").event(),
            None,
        ],
        # Error mid-stream
        [
            AudioStart(rate=22050, width=2, channels=1).event(),
            AudioChunk(rate=22050, width=2, channels=1, audio=b"\x00\x00").event(),
            WyomingError(text="secret-midstream-failure").event(),
        ],
        # Absent audio (start immediately followed by stop)
        [
            AudioStart(rate=22050, width=2, channels=1).event(),
            AudioStop().event(),
        ],
        # Odd byte count (incomplete frame)
        [
            AudioStart(rate=22050, width=2, channels=1).event(),
            AudioChunk(rate=22050, width=2, channels=1, audio=b"\x00\x01\x02").event(),
            AudioStop().event(),
        ],
        # WAV header smuggled inside raw PCM payload
        [
            AudioStart(rate=22050, width=2, channels=1).event(),
            AudioChunk(rate=22050, width=2, channels=1, audio=b"RIFF\x24\x00\x00\x00WAVEfmt ").event(),
            AudioStop().event(),
        ],
        # Unexpected event mid-stream
        [
            AudioStart(rate=22050, width=2, channels=1).event(),
            Event(type="transcript", data={"text": "wrong"}),
        ],
    ],
)
async def test_wyoming_tts_rejects_malformed_order_eof_error_absent_audio_and_closes(
    events: list[Event | None],
) -> None:
    client = ScriptedWyomingClient("tcp://192.0.2.20:10200", events)
    tts = WyomingTTS(_make_settings(), client_factory=lambda _uri: client)

    with pytest.raises(ServiceError) as exc_info:
        await tts.synthesize("Δοκιμή")

    assert exc_info.value.stage == "tts"
    assert "secret-piper-error" not in str(exc_info.value)
    assert "secret-midstream-failure" not in str(exc_info.value)
    assert client.disconnect_calls == 1


async def test_wyoming_tts_rejects_oversize_stream_immediately_and_closes() -> None:
    # 22050 Hz, 16-bit mono -> 120s limit is 5,292,000 bytes
    limit = max_pcm_bytes(22050, MAX_AUDIO_SECONDS)
    half_plus = (limit // 2) + 2  # two of these exceed limit immediately on chunk 2
    assert half_plus % 2 == 0

    def make_reader() -> Callable[[int], Awaitable[Event | None]]:
        async def on_read(idx: int) -> Event | None:
            if idx == 0:
                return AudioStart(rate=22050, width=2, channels=1).event()
            if idx in (1, 2):
                return AudioChunk(rate=22050, width=2, channels=1, audio=b"\x00" * half_plus).event()
            raise AssertionError("Should not continue reading after exceeding size cap")

        return on_read

    client = ScriptedWyomingClient("tcp://192.0.2.20:10200", on_read=make_reader())
    tts = WyomingTTS(_make_settings(), client_factory=lambda _uri: client)

    with pytest.raises(ServiceError, match="maximum"):
        await tts.synthesize("Πολύ μεγάλο κείμενο")

    assert client.read_calls == 3  # AudioStart + 2 chunks, stopped immediately
    assert client.disconnect_calls == 1


async def test_wyoming_tts_timeout_and_cancellation_cleanup() -> None:
    async def hang_mid_stream(idx: int) -> Event | None:
        if idx == 0:
            return AudioStart(rate=22050, width=2, channels=1).event()
        await asyncio.sleep(10)
        return None

    timeout_client = ScriptedWyomingClient("tcp://192.0.2.20:10200", on_read=hang_mid_stream)
    tts_fast = WyomingTTS(
        _make_settings(request_timeout=0.05),
        client_factory=lambda _uri: timeout_client,
    )

    with pytest.raises(ServiceError, match="timed out"):
        await tts_fast.synthesize("Δοκιμή")
    assert timeout_client.disconnect_calls == 1

    waiting_chunk = asyncio.Event()

    async def block_on_chunk(idx: int) -> Event | None:
        if idx == 0:
            return AudioStart(rate=22050, width=2, channels=1).event()
        waiting_chunk.set()
        await asyncio.Event().wait()
        return None

    cancel_client = ScriptedWyomingClient("tcp://192.0.2.20:10200", on_read=block_on_chunk)
    tts_cancel = WyomingTTS(_make_settings(), client_factory=lambda _uri: cancel_client)

    task = asyncio.create_task(tts_cancel.synthesize("Δοκιμή"))
    await waiting_chunk.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert cancel_client.disconnect_calls == 1


async def test_http_speech_adapters_use_their_own_keys() -> None:
    from ha_pi_voice_satellite.services import LiteLLMSTT, LiteLLMTTS, _encode_wav
    seen = []
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, request.headers.get("authorization")))
        if request.url.path.endswith("transcriptions"):
            return httpx.Response(200, json={"text": "hello"})
        return httpx.Response(200, content=_encode_wav(_sine_pcm(16000, 0.1)))
    settings = _make_settings(stt_uri="http://localhost/v1", tts_uri="http://localhost/v1", stt_api_key="stt-key", tts_api_key="tts-key")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert await LiteLLMSTT(settings, http_client=client).transcribe(_sine_pcm(16000, 0.1)) == "hello"
        await LiteLLMTTS(settings, http_client=client).synthesize("hello")
    assert seen == [("/v1/audio/transcriptions", "Bearer stt-key"), ("/v1/audio/speech", "Bearer tts-key")]


# ---------------------------------------------------------------------------
# Voice discovery tests
# ---------------------------------------------------------------------------


def _info_event(
    *,
    asr_languages: list[str],
    tts_voices: list[tuple[str, list[str], list[str]]],
) -> Event:
    attribution = Attribution(name="test", url="https://example.test")
    info = Info(
        asr=[
            AsrProgram(
                name="whisper",
                attribution=attribution,
                installed=True,
                description=None,
                version=None,
                models=[
                    AsrModel(
                        name="whisper",
                        attribution=attribution,
                        installed=True,
                        description=None,
                        version=None,
                        languages=asr_languages,
                    )
                ],
            )
        ],
        tts=[
            TtsProgram(
                name="piper",
                attribution=attribution,
                installed=True,
                description=None,
                version=None,
                voices=[
                    TtsVoice(
                        name=name,
                        attribution=attribution,
                        installed=True,
                        description=None,
                        version=None,
                        languages=languages,
                        speakers=[TtsVoiceSpeaker(name=speaker) for speaker in speakers],
                    )
                    for name, languages, speakers in tts_voices
                ],
            )
        ],
    )
    return info.event()


async def test_describe_wyoming_discovers_asr_languages_and_tts_voices() -> None:
    client = ScriptedWyomingClient(
        "tcp://192.0.2.20:10300",
        [
            _info_event(
                asr_languages=["el", "en", "el"],
                tts_voices=[("el_GR-rapunzelina-medium", ["el_GR"], ["rapunzelina"])],
            )
        ],
    )

    info = await describe_wyoming("tcp://192.0.2.20:10300", timeout=1.0, client_factory=lambda _uri: client)

    assert info == VoiceInfo(
        asr_languages=("el", "en"),
        tts_voices=(TtsVoiceInfo(name="el_GR-rapunzelina-medium", languages=("el_GR",), speakers=("rapunzelina",)),),
    )
    assert Describe.is_type(client.sent[0].type)
    assert client.connect_calls == 1
    assert client.disconnect_calls == 1


async def test_describe_wyoming_returns_empty_on_timeout_error_malformed_and_non_tcp() -> None:
    async def hang_read(_idx: int) -> Event | None:
        await asyncio.sleep(10)
        return None

    timeout_client = ScriptedWyomingClient("tcp://192.0.2.20:10300", on_read=hang_read)
    assert (
        await describe_wyoming("tcp://192.0.2.20:10300", timeout=0.05, client_factory=lambda _uri: timeout_client)
        == VoiceInfo()
    )
    assert timeout_client.disconnect_calls == 1

    error_client = ScriptedWyomingClient(
        "tcp://192.0.2.20:10300", [WyomingError(text="boom", code="500").event()]
    )
    assert (
        await describe_wyoming("tcp://192.0.2.20:10300", timeout=1.0, client_factory=lambda _uri: error_client)
        == VoiceInfo()
    )

    malformed_client = ScriptedWyomingClient("tcp://192.0.2.20:10300", [Event(type="info", data={"asr": "nope"})])
    assert (
        await describe_wyoming("tcp://192.0.2.20:10300", timeout=1.0, client_factory=lambda _uri: malformed_client)
        == VoiceInfo()
    )

    def factory(_uri: str) -> AsyncClient:
        raise AssertionError("non-tcp endpoints must not be queried")

    assert await describe_wyoming("http://192.0.2.20:10300", timeout=1.0, client_factory=factory) == VoiceInfo()


async def test_voice_discovery_prefers_advertised_values() -> None:
    def factory(uri: str) -> AsyncClient:
        return ScriptedWyomingClient(
            uri,
            [_info_event(asr_languages=["en"], tts_voices=[("v1", ["en_US"], [])])],
        )

    settings = _make_settings(stt_language="el", tts_voice="configured-voice")

    assert await WyomingSTT(settings, client_factory=factory).available_languages() == ("en",)
    assert await WyomingTTS(settings, client_factory=factory).available_voices() == (
        TtsVoiceInfo(name="v1", languages=("en_US",)),
    )


async def test_voice_discovery_falls_back_to_configured_values() -> None:
    def failing_factory(uri: str) -> AsyncClient:
        return ScriptedWyomingClient(uri, [None])

    settings = _make_settings(stt_language="el", tts_voice="el_GR-rapunzelina-medium")

    assert await WyomingSTT(settings, client_factory=failing_factory).available_languages() == ("el",)
    assert await WyomingTTS(settings, client_factory=failing_factory).available_voices() == (
        TtsVoiceInfo(name="el_GR-rapunzelina-medium"),
    )

    auto = _make_settings(stt_language="auto")
    assert await WyomingSTT(auto, client_factory=failing_factory).available_languages() == ()


@pytest.mark.parametrize(("configured", "expected"), [("el", "el"), ("auto", None), ("", None)])
async def test_wyoming_stt_sends_configured_language(configured: str, expected: str | None) -> None:
    client = ScriptedWyomingClient("tcp://192.0.2.20:10300", [Transcript(text="ok").event()])
    stt = WyomingSTT(_make_settings(stt_language=configured), client_factory=lambda _uri: client)

    await stt.transcribe(PCM(audio=b"\x01\x00" * 8, rate=16000))

    assert Transcribe.from_event(client.sent[0]).language == expected


async def test_wyoming_stt_sends_allowed_languages_instead_of_one_language() -> None:
    client = ScriptedWyomingClient("tcp://192.0.2.20:10300", [Transcript(text="ok").event()])
    stt = WyomingSTT(
        _make_settings(stt_language="el", stt_languages=("el", "en")),
        client_factory=lambda _uri: client,
    )

    await stt.transcribe(PCM(audio=b"\x01\x00" * 8, rate=16000))

    event = client.sent[0]
    assert Transcribe.is_type(event.type)
    assert event.data.get("allowed_languages") == ["el", "en"]
    assert "language" not in event.data
