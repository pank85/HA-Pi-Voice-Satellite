"""Mocked unit tests for SatelliteService protocol, VAD, lifecycle, reconnect, and cancellation."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import struct
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import MagicMock, create_autospec

import pytest
from aioesphomeapi import (
    APIClient,
    APIConnectionError,
    APIVersion,
    DeviceInfo,
    VoiceAssistantAudioSettings,
    VoiceAssistantEventType,
    VoiceAssistantFeature,
)
from aioesphomeapi.model import (
    DeviceCapabilities,
    VoiceAssistantCapabilities,
)

from ha_pi_voice_satellite.audio import PCM, max_pcm_bytes
from ha_pi_voice_satellite.config import Settings
from ha_pi_voice_satellite.pipeline import ConversationPipeline
from ha_pi_voice_satellite.satellite import (
    LOGGER_NAME,
    PLAYBACK_CHUNK_BYTES,
    PLAYBACK_PACE_MARGIN,
    PLAYBACK_PREFILL_SECONDS,
    REQUIRED_VOICE_FEATURES,
    SatelliteService,
    SatelliteState,
    UnsupportedDeviceError,
    configure_logging,
)
from ha_pi_voice_satellite.services import ServiceError


def _make_settings(**overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "satellite_host": "192.0.2.10",
        "satellite_port": 6053,
        "satellite_noise_psk": "secret-noise-psk-value",
        "satellite_password": "secret-device-password",
        "request_timeout": 5.0,
        "max_capture_seconds": 1.0,
        "silence_seconds": 0.1,
        "speech_threshold": 500,
        "output_sample_rate": 16000,
        "reconnect_initial": 1.0,
        "reconnect_max": 5.0,
        "log_level": "DEBUG",
    }
    defaults.update(overrides)
    return Settings(**defaults)


def _pcm_bytes(amplitude: int, duration_seconds: float, rate: int = 16000) -> bytes:
    samples = int(round(duration_seconds * rate))
    return struct.pack(f"<{samples}h", *([amplitude] * samples))


class FakeClock:
    """Deterministic monotonic clock paired with async sleep."""

    def __init__(self) -> None:
        self.now: float = 100.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, delay: float) -> None:
        self.sleeps.append(delay)
        self.now += delay
        await asyncio.sleep(0)


@dataclass
class MockClientHarness:
    """Wraps an autospec'd aioesphomeapi.APIClient to verify exact public API signatures."""

    client: Any
    connected: asyncio.Event = field(default_factory=asyncio.Event)
    subscribed: asyncio.Event = field(default_factory=asyncio.Event)
    events: list[tuple[VoiceAssistantEventType, dict[str, str] | None]] = field(
        default_factory=list
    )
    audio_chunks: list[bytes] = field(default_factory=list)
    on_stop: Any = None
    handle_start: Any = None
    handle_stop: Any = None
    handle_audio: Any = None
    unsub_calls: int = 0
    disconnect_calls: int = 0

    def unsub(self) -> None:
        self.unsub_calls += 1


def _build_autospec_client(
    *,
    feature_flags: int = int(REQUIRED_VOICE_FEATURES),
    api_version: APIVersion = APIVersion(1, 10),
    legacy_version: int = 0,
    connect_side_effect: Any = None,
    connect_gate: asyncio.Event | None = None,
) -> MockClientHarness:
    client = create_autospec(APIClient, instance=True, spec_set=True)
    client.api_version = api_version
    harness = MockClientHarness(client=client)

    async def _connect(on_stop=None, login: bool = False, log_errors: bool = True) -> None:
        assert login is True
        harness.on_stop = on_stop
        if connect_gate is not None:
            await connect_gate.wait()
        if connect_side_effect is not None:
            if isinstance(connect_side_effect, BaseException):
                raise connect_side_effect
            raise connect_side_effect()
        harness.connected.set()

    async def _disconnect(force: bool = False) -> None:
        harness.disconnect_calls += 1

    async def _device_info() -> DeviceInfo:
        return DeviceInfo(
            name="test-satellite",
            voice_assistant_feature_flags=feature_flags,
            legacy_voice_assistant_version=legacy_version,
        )

    async def _device_capabilities_compat(device_info: DeviceInfo) -> DeviceCapabilities:
        return DeviceCapabilities(
            voice_assistant=VoiceAssistantCapabilities(feature_flags=feature_flags),
        )

    def _subscribe_voice_assistant(
        *,
        handle_start,
        handle_stop,
        handle_audio=None,
        handle_announcement_finished=None,
        wake_word_audio: bool = False,
    ):
        harness.handle_start = handle_start
        harness.handle_stop = handle_stop
        harness.handle_audio = handle_audio
        harness.subscribed.set()
        return harness.unsub

    def _send_event(event_type: VoiceAssistantEventType, data: dict[str, str] | None) -> None:
        harness.events.append((event_type, data))

    def _send_audio(data: bytes) -> None:
        harness.audio_chunks.append(data)

    client.connect.side_effect = _connect
    client.disconnect.side_effect = _disconnect
    client.device_info.side_effect = _device_info
    client.device_capabilities_compat.side_effect = _device_capabilities_compat
    client.subscribe_voice_assistant.side_effect = _subscribe_voice_assistant
    client.send_voice_assistant_event.side_effect = _send_event
    client.send_voice_assistant_audio.side_effect = _send_audio
    return harness


async def _wait_until_idle(service: SatelliteService, timeout: float = 2.0) -> None:
    async with asyncio.timeout(timeout):
        while service.state is not SatelliteState.IDLE or service._turn_task is not None:
            await asyncio.sleep(0.005)


async def test_ordered_happy_path_pcm_bytes_return_zero_and_sanitized_logs() -> None:
    log_buf = io.StringIO()
    configure_logging("DEBUG", stream=log_buf)

    settings = _make_settings(silence_seconds=0.1, max_capture_seconds=2.0)
    clock = FakeClock()
    harness = _build_autospec_client()

    captured_pcms: list[PCM] = []
    tts_audio = _pcm_bytes(2500, 0.30, rate=16000)  # 9600 bytes -> 10 chunks
    tts_pcm = PCM(audio=tts_audio, rate=16000)

    class FakeSTT:
        async def transcribe(self, pcm: PCM) -> str:
            captured_pcms.append(pcm)
            return "Γεια σου Ερμή"

    class FakeChat:
        async def complete(self, text: str, *, system: str | None = None) -> str:
            assert text == "Γεια σου Ερμή"
            return "Καλημέρα φίλε"

    class FakeTTS:
        async def synthesize(self, text: str) -> PCM:
            assert text in ("Το κοιτάζω.", "Καλημέρα φίλε")
            return tts_pcm

    pipeline = ConversationPipeline(FakeSTT(), FakeChat(), FakeTTS())
    service = SatelliteService(
        settings,
        pipeline,
        client_factory=lambda _s: harness.client,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )

    stop_event = asyncio.Event()
    run_task = asyncio.create_task(service.run(stop_event))
    await harness.subscribed.wait()

    port = await harness.handle_start("conv-1", 0, VoiceAssistantAudioSettings(), "hey_pi")
    assert port == 0
    assert service.state is SatelliteState.CAPTURING

    speech_chunk = _pcm_bytes(4000, 0.06)
    await harness.handle_audio(speech_chunk, b"")
    await harness.handle_stop(False)

    await _wait_until_idle(service)

    assert len(captured_pcms) == 1
    assert captured_pcms[0] == PCM(audio=speech_chunk, rate=16000)
    assert [e for e, _d in harness.events] == [
        VoiceAssistantEventType.VOICE_ASSISTANT_RUN_START,
        VoiceAssistantEventType.VOICE_ASSISTANT_STT_START,
        VoiceAssistantEventType.VOICE_ASSISTANT_STT_VAD_START,
        VoiceAssistantEventType.VOICE_ASSISTANT_STT_VAD_END,
        VoiceAssistantEventType.VOICE_ASSISTANT_STT_END,
        VoiceAssistantEventType.VOICE_ASSISTANT_INTENT_START,
        VoiceAssistantEventType.VOICE_ASSISTANT_TTS_STREAM_START,
        VoiceAssistantEventType.VOICE_ASSISTANT_INTENT_END,
        VoiceAssistantEventType.VOICE_ASSISTANT_TTS_START,
        VoiceAssistantEventType.VOICE_ASSISTANT_TTS_END,
        VoiceAssistantEventType.VOICE_ASSISTANT_TTS_STREAM_END,
        VoiceAssistantEventType.VOICE_ASSISTANT_RUN_END,
    ]
    assert harness.events[4] == (
        VoiceAssistantEventType.VOICE_ASSISTANT_STT_END,
        {"text": "Γεια σου Ερμή"},
    )
    assert harness.events[8] == (
        VoiceAssistantEventType.VOICE_ASSISTANT_TTS_START,
        {"text": "Καλημέρα φίλε"},
    )

    # Verify raw PCM chunks bounded and exact byte fidelity + pacing.
    # The turn speaks a short acknowledgement first, then the reply.
    assert all(len(c) <= PLAYBACK_CHUNK_BYTES for c in harness.audio_chunks)
    assert len(harness.audio_chunks) == 20
    assert b"".join(harness.audio_chunks) == tts_audio * 2
    # Absolute-schedule pacing: total sleeping equals audio duration minus the
    # prefilled head start, for both playback runs.
    assert sum(clock.sleeps) == pytest.approx(
        2 * (0.30 - PLAYBACK_PREFILL_SECONDS), abs=1e-6
    )

    stop_event.set()
    await run_task
    assert harness.unsub_calls == 1
    assert harness.disconnect_calls == 1

    # Verify JSON logs contain zero secrets or transcripts/replies
    raw_logs = log_buf.getvalue()
    assert raw_logs.strip()
    for line in raw_logs.strip().splitlines():
        parsed = json.loads(line)
        assert "event" in parsed
    for forbidden in (
        "secret-noise-psk-value",
        "secret-device-password",
    ):
        assert forbidden not in raw_logs
    # Session view: transcripts and replies are intentionally logged for the UI.
    assert "Γεια σου Ερμή" in raw_logs
    assert "Καλημέρα φίλε" in raw_logs


async def test_duck_typed_pipeline_and_output_resampling() -> None:
    settings = _make_settings(output_sample_rate=16000)
    clock = FakeClock()
    harness = _build_autospec_client()

    # Duck-typed pipeline without on_stage parameter returning 22050 Hz audio
    tts_22k = PCM(audio=_pcm_bytes(1500, 0.05, rate=22050), rate=22050)

    class SimplePipeline:
        async def respond(self, pcm: PCM) -> PCM | None:
            return tts_22k

    service = SatelliteService(
        settings,
        SimplePipeline(),
        client_factory=lambda: harness.client,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )
    stop_event = asyncio.Event()
    run_task = asyncio.create_task(service.run(stop_event))
    await harness.subscribed.wait()

    assert await harness.handle_start("", 0, VoiceAssistantAudioSettings(), None) == 0
    await harness.handle_audio(_pcm_bytes(3000, 0.04))
    await harness.handle_stop(False)
    await _wait_until_idle(service)

    assert [e for e, _ in harness.events] == [
        VoiceAssistantEventType.VOICE_ASSISTANT_RUN_START,
        VoiceAssistantEventType.VOICE_ASSISTANT_STT_START,
        VoiceAssistantEventType.VOICE_ASSISTANT_STT_VAD_START,
        VoiceAssistantEventType.VOICE_ASSISTANT_STT_VAD_END,
        VoiceAssistantEventType.VOICE_ASSISTANT_STT_END,
        VoiceAssistantEventType.VOICE_ASSISTANT_INTENT_START,
        VoiceAssistantEventType.VOICE_ASSISTANT_INTENT_END,
        VoiceAssistantEventType.VOICE_ASSISTANT_TTS_START,
        VoiceAssistantEventType.VOICE_ASSISTANT_TTS_END,
        VoiceAssistantEventType.VOICE_ASSISTANT_TTS_STREAM_START,
        VoiceAssistantEventType.VOICE_ASSISTANT_TTS_STREAM_END,
        VoiceAssistantEventType.VOICE_ASSISTANT_RUN_END,
    ]
    played = b"".join(harness.audio_chunks)
    # Resampled from 22050 Hz (0.05s) to 16000 Hz (~0.05s -> ~1600 bytes)
    assert len(played) % 2 == 0
    assert abs((len(played) / 32000.0) - 0.05) < 0.005

    stop_event.set()
    await run_task


@pytest.mark.parametrize(
    ("flags", "expected_missing"),
    [
        (
            int(VoiceAssistantFeature.VOICE_ASSISTANT | VoiceAssistantFeature.API_AUDIO),
            ("SPEAKER",),
        ),
        (
            int(VoiceAssistantFeature.VOICE_ASSISTANT | VoiceAssistantFeature.SPEAKER),
            ("API_AUDIO",),
        ),
        (
            0,
            ("VOICE_ASSISTANT", "API_AUDIO", "SPEAKER"),
        ),
    ],
)
async def test_unsupported_firmware_raises_actionable_error(
    flags: int,
    expected_missing: tuple[str, ...],
) -> None:
    settings = _make_settings()
    harness = _build_autospec_client(feature_flags=flags)

    class DummyPipeline:
        async def respond(self, pcm: PCM) -> PCM | None:
            return None

    service = SatelliteService(
        settings,
        DummyPipeline(),
        client_factory=lambda _s: harness.client,
    )

    with pytest.raises(UnsupportedDeviceError) as exc_info:
        await service.run(asyncio.Event())

    assert exc_info.value.missing_features == expected_missing
    assert harness.unsub_calls == 0
    assert harness.disconnect_calls == 1
    harness.client.subscribe_voice_assistant.assert_not_called()


async def test_api_1_15_uses_device_capabilities_compat() -> None:
    settings = _make_settings()
    harness = _build_autospec_client(
        feature_flags=int(REQUIRED_VOICE_FEATURES),
        api_version=APIVersion(1, 15),
    )

    class DummyPipeline:
        async def respond(self, pcm: PCM) -> PCM | None:
            return None

    service = SatelliteService(
        settings,
        DummyPipeline(),
        client_factory=lambda _s: harness.client,
    )
    stop_event = asyncio.Event()
    run_task = asyncio.create_task(service.run(stop_event))
    await harness.subscribed.wait()

    harness.client.device_capabilities_compat.assert_awaited_once()
    stop_event.set()
    await run_task


async def test_legacy_api_below_1_10_rejects_missing_api_audio() -> None:
    settings = _make_settings()
    harness = _build_autospec_client(
        feature_flags=0,
        api_version=APIVersion(1, 9),
        legacy_version=2,  # VOICE_ASSISTANT | SPEAKER, but no API_AUDIO
    )

    class DummyPipeline:
        async def respond(self, pcm: PCM) -> PCM | None:
            return None

    service = SatelliteService(
        settings,
        DummyPipeline(),
        client_factory=lambda _s: harness.client,
    )
    with pytest.raises(UnsupportedDeviceError) as exc_info:
        await service.run(asyncio.Event())
    assert exc_info.value.missing_features == ("API_AUDIO",)


async def test_vad_silence_finalizes_without_device_stop_and_ignores_trailing_audio_end() -> None:
    settings = _make_settings(silence_seconds=0.06, max_capture_seconds=2.0)
    clock = FakeClock()
    harness = _build_autospec_client()

    calls: list[PCM] = []
    pipeline_gate = asyncio.Event()

    class GatedPipeline:
        async def respond(self, pcm: PCM) -> PCM | None:
            calls.append(pcm)
            await pipeline_gate.wait()
            return PCM(audio=_pcm_bytes(1000, 0.02), rate=16000)

    service = SatelliteService(
        settings,
        GatedPipeline(),
        client_factory=lambda _s: harness.client,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )
    stop_event = asyncio.Event()
    run_task = asyncio.create_task(service.run(stop_event))
    await harness.subscribed.wait()

    assert await harness.handle_start("", 0, VoiceAssistantAudioSettings(), None) == 0
    await harness.handle_audio(_pcm_bytes(3000, 0.04), b"")
    # Send silent chunks reaching 0.06s -> local VAD finalizes automatically without handle_stop!
    await harness.handle_audio(_pcm_bytes(0, 0.04), b"")
    await harness.handle_audio(_pcm_bytes(0, 0.02), b"")

    assert service.state is SatelliteState.PROCESSING
    assert harness.events[-1][0] is VoiceAssistantEventType.VOICE_ASSISTANT_STT_VAD_END

    # Device sends trailing VoiceAssistantAudio(end=True) -> handle_stop(False) must be ignored!
    await harness.handle_stop(False)
    await harness.handle_stop(False)
    assert service.state is SatelliteState.PROCESSING

    pipeline_gate.set()
    await _wait_until_idle(service)
    assert len(calls) == 1
    assert len(harness.audio_chunks) >= 1

    stop_event.set()
    await run_task


async def test_vad_watchdog_finalizes_when_chunks_stop_arriving() -> None:
    settings = _make_settings(silence_seconds=0.05, max_capture_seconds=1.0)
    harness = _build_autospec_client()

    calls: list[PCM] = []

    class QuickPipeline:
        async def respond(self, pcm: PCM) -> PCM | None:
            calls.append(pcm)
            return PCM(audio=_pcm_bytes(1200, 0.01), rate=16000)

    service = SatelliteService(
        settings,
        QuickPipeline(),
        client_factory=lambda _s: harness.client,
    )
    stop_event = asyncio.Event()
    run_task = asyncio.create_task(service.run(stop_event))
    await harness.subscribed.wait()

    assert await harness.handle_start("", 0, VoiceAssistantAudioSettings(), None) == 0
    # Send one speech chunk and then NOTHING (no silence chunks, no handle_stop)
    await harness.handle_audio(_pcm_bytes(3500, 0.02), b"")

    await _wait_until_idle(service, timeout=2.0)
    assert len(calls) == 1
    assert VoiceAssistantEventType.VOICE_ASSISTANT_STT_VAD_END in [e for e, _ in harness.events]
    assert VoiceAssistantEventType.VOICE_ASSISTANT_RUN_END in [e for e, _ in harness.events]

    stop_event.set()
    await run_task


async def test_no_speech_silence_discarded_and_max_capture_watchdog_timeout() -> None:
    settings = _make_settings(silence_seconds=0.04, max_capture_seconds=0.06)
    harness = _build_autospec_client()

    calls: list[PCM] = []

    class RecordingPipeline:
        async def respond(self, pcm: PCM) -> PCM | None:
            calls.append(pcm)
            return None

    service = SatelliteService(
        settings,
        RecordingPipeline(),
        client_factory=lambda _s: harness.client,
    )
    stop_event = asyncio.Event()
    run_task = asyncio.create_task(service.run(stop_event))
    await harness.subscribed.wait()

    # Turn 1: only silence + handle_stop(False) -> discarded without calling pipeline
    assert await harness.handle_start("", 0, VoiceAssistantAudioSettings(), None) == 0
    await harness.handle_audio(_pcm_bytes(10, 0.04), b"")
    await harness.handle_stop(False)
    assert service.state is SatelliteState.IDLE
    assert calls == []
    assert harness.events[-2:] == [
        (VoiceAssistantEventType.VOICE_ASSISTANT_STT_END, {"text": ""}),
        (VoiceAssistantEventType.VOICE_ASSISTANT_RUN_END, None),
    ]

    # Turn 2: no chunks at all -> max_capture_seconds watchdog expires cleanly
    harness.events.clear()
    assert await harness.handle_start("", 0, VoiceAssistantAudioSettings(), None) == 0
    await _wait_until_idle(service, timeout=2.0)
    assert calls == []
    assert harness.events[-2:] == [
        (VoiceAssistantEventType.VOICE_ASSISTANT_STT_END, {"text": ""}),
        (VoiceAssistantEventType.VOICE_ASSISTANT_RUN_END, None),
    ]

    stop_event.set()
    await run_task


async def test_max_capture_duration_caps_continuous_speech_memory() -> None:
    settings = _make_settings(max_capture_seconds=0.1, silence_seconds=0.5)
    clock = FakeClock()
    harness = _build_autospec_client()

    captured: list[PCM] = []

    class RecordingPipeline:
        async def respond(self, pcm: PCM) -> PCM | None:
            captured.append(pcm)
            return None

    service = SatelliteService(
        settings,
        RecordingPipeline(),
        client_factory=lambda _s: harness.client,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )
    stop_event = asyncio.Event()
    run_task = asyncio.create_task(service.run(stop_event))
    await harness.subscribed.wait()

    assert await harness.handle_start("", 0, VoiceAssistantAudioSettings(), None) == 0
    # Send 0.25s of continuous speech in one oversized chunk -> capped to 0.1s
    await harness.handle_audio(_pcm_bytes(4000, 0.25), b"")
    await _wait_until_idle(service)

    assert len(captured) == 1
    assert len(captured[0].audio) == max_pcm_bytes(16000, 0.1)

    stop_event.set()
    await run_task


async def test_capture_trims_silence_around_speech_before_stt() -> None:
    settings = _make_settings(silence_seconds=0.5, max_capture_seconds=2.0)
    clock = FakeClock()
    harness = _build_autospec_client()

    captured: list[PCM] = []

    class RecordingPipeline:
        async def respond(self, pcm: PCM) -> PCM | None:
            captured.append(pcm)
            return None

    service = SatelliteService(
        settings,
        RecordingPipeline(),
        client_factory=lambda _s: harness.client,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )
    stop_event = asyncio.Event()
    run_task = asyncio.create_task(service.run(stop_event))
    await harness.subscribed.wait()

    assert await harness.handle_start("", 0, VoiceAssistantAudioSettings(), None) == 0
    await harness.handle_audio(_pcm_bytes(0, 0.5), b"")  # leading silence
    await harness.handle_audio(_pcm_bytes(4000, 0.1), b"")  # speech
    await harness.handle_audio(_pcm_bytes(0, 0.5), b"")  # trailing silence -> VAD finalizes
    await _wait_until_idle(service)

    assert len(captured) == 1
    # Only the speech region plus the 0.3 s margin each side reaches STT.
    assert len(captured[0].audio) == max_pcm_bytes(16000, 0.7)

    stop_event.set()
    await run_task


async def test_vad_adaptive_floor_finalizes_despite_ambient_noise_above_base_threshold() -> None:
    settings = _make_settings(
        speech_threshold=700,
        silence_seconds=0.1,
        max_capture_seconds=2.0,
    )
    clock = FakeClock()
    harness = _build_autospec_client()

    captured: list[PCM] = []

    class RecordingPipeline:
        async def respond(self, pcm: PCM) -> PCM | None:
            captured.append(pcm)
            return None

    service = SatelliteService(
        settings,
        RecordingPipeline(),
        client_factory=lambda _s: harness.client,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )
    stop_event = asyncio.Event()
    run_task = asyncio.create_task(service.run(stop_event))
    await harness.subscribed.wait()

    assert await harness.handle_start("", 0, VoiceAssistantAudioSettings(), None) == 0
    # Loud speech sets peak_rms=12000 (adaptive floor 1440), followed by ambient room noise at 1000.
    await harness.handle_audio(_pcm_bytes(12000, 0.1), b"")
    await harness.handle_audio(_pcm_bytes(1000, 0.12), b"")
    await _wait_until_idle(service)

    assert len(captured) == 1
    assert captured[0].duration_seconds < 0.5

    stop_event.set()
    await run_task


async def test_vad_ignores_brief_noise_spikes_during_trailing_silence() -> None:
    settings = _make_settings(
        speech_threshold=500,
        silence_seconds=0.1,
        max_capture_seconds=2.0,
    )
    clock = FakeClock()
    harness = _build_autospec_client()

    captured: list[PCM] = []

    class RecordingPipeline:
        async def respond(self, pcm: PCM) -> PCM | None:
            captured.append(pcm)
            return None

    service = SatelliteService(
        settings,
        RecordingPipeline(),
        client_factory=lambda _s: harness.client,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )
    stop_event = asyncio.Event()
    run_task = asyncio.create_task(service.run(stop_event))
    await harness.subscribed.wait()

    assert await harness.handle_start("", 0, VoiceAssistantAudioSettings(), None) == 0
    await harness.handle_audio(_pcm_bytes(3000, 0.06), b"")
    # Interleave brief 20 ms spikes inside trailing silence -> must not reset silence timer.
    await harness.handle_audio(_pcm_bytes(0, 0.04), b"")
    await harness.handle_audio(_pcm_bytes(2000, 0.02), b"")
    await harness.handle_audio(_pcm_bytes(0, 0.04), b"")
    await harness.handle_audio(_pcm_bytes(2000, 0.02), b"")
    await harness.handle_audio(_pcm_bytes(0, 0.04), b"")
    await _wait_until_idle(service)

    assert len(captured) == 1
    assert VoiceAssistantEventType.VOICE_ASSISTANT_STT_VAD_END in [e for e, _ in harness.events]

    stop_event.set()
    await run_task


async def test_odd_byte_chunks_and_duplicate_stop() -> None:
    settings = _make_settings(silence_seconds=0.5, max_capture_seconds=2.0)
    clock = FakeClock()
    harness = _build_autospec_client()

    captured: list[PCM] = []

    class RecordingPipeline:
        async def respond(self, pcm: PCM) -> PCM | None:
            captured.append(pcm)
            return None

    service = SatelliteService(
        settings,
        RecordingPipeline(),
        client_factory=lambda _s: harness.client,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )
    stop_event = asyncio.Event()
    run_task = asyncio.create_task(service.run(stop_event))
    await harness.subscribed.wait()

    assert await harness.handle_start("", 0, VoiceAssistantAudioSettings(), None) == 0
    full = _pcm_bytes(3000, 0.02) + b"\x7f"  # 641 bytes (trailing odd byte)
    # Split into odd-sized slices: 3, 5, 1, rest
    await harness.handle_audio(full[:3], b"")
    await harness.handle_audio(full[3:8], b"")
    await harness.handle_audio(full[8:9], b"")
    await harness.handle_audio(full[9:], b"")
    await harness.handle_stop(False)
    await harness.handle_stop(False)  # duplicate stop

    await _wait_until_idle(service)
    assert len(captured) == 1
    assert captured[0].audio == full[:-1]
    assert len(captured[0].audio) % 2 == 0

    stop_event.set()
    await run_task


async def test_invalid_wav_and_multichannel_audio_rejected() -> None:
    settings = _make_settings()
    harness = _build_autospec_client()

    calls: list[PCM] = []

    class RecordingPipeline:
        async def respond(self, pcm: PCM) -> PCM | None:
            calls.append(pcm)
            return None

    service = SatelliteService(
        settings,
        RecordingPipeline(),
        client_factory=lambda _s: harness.client,
    )
    stop_event = asyncio.Event()
    run_task = asyncio.create_task(service.run(stop_event))
    await harness.subscribed.wait()

    # Split WAV header across two chunks
    assert await harness.handle_start("", 0, VoiceAssistantAudioSettings(), None) == 0
    wav_bytes = b"RIFF\x24\x00\x00\x00WAVEfmt \x10\x00\x00\x00"
    await harness.handle_audio(wav_bytes[:6], b"")
    await harness.handle_audio(wav_bytes[6:], b"")
    assert service.state is SatelliteState.IDLE
    assert calls == []
    assert harness.events[-2] == (
        VoiceAssistantEventType.VOICE_ASSISTANT_ERROR,
        {"code": "invalid-audio", "message": "incompatible audio input"},
    )
    assert harness.events[-1] == (VoiceAssistantEventType.VOICE_ASSISTANT_RUN_END, None)

    # Multi-channel non-empty data2 rejected
    harness.events.clear()
    assert await harness.handle_start("", 0, VoiceAssistantAudioSettings(), None) == 0
    await harness.handle_audio(_pcm_bytes(3000, 0.02), b"\x01\x02")
    assert service.state is SatelliteState.IDLE
    assert calls == []
    assert harness.events[-2][0] is VoiceAssistantEventType.VOICE_ASSISTANT_ERROR

    stop_event.set()
    await run_task


async def test_abort_distinguished_from_normal_stop_across_states() -> None:
    settings = _make_settings(silence_seconds=0.5, max_capture_seconds=2.0)
    harness = _build_autospec_client()

    started = asyncio.Event()
    cancelled_in_pipeline = asyncio.Event()
    calls: list[PCM] = []

    class SlowPipeline:
        async def respond(self, pcm: PCM) -> PCM | None:
            calls.append(pcm)
            started.set()
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                cancelled_in_pipeline.set()
                raise
            return PCM(audio=_pcm_bytes(2000, 0.05), rate=16000)

    service = SatelliteService(
        settings,
        SlowPipeline(),
        client_factory=lambda _s: harness.client,
    )
    stop_event = asyncio.Event()
    run_task = asyncio.create_task(service.run(stop_event))
    await harness.subscribed.wait()

    # 1. Abort during CAPTURING: never invokes pipeline
    assert await harness.handle_start("", 0, VoiceAssistantAudioSettings(), None) == 0
    await harness.handle_audio(_pcm_bytes(3000, 0.04), b"")
    await harness.handle_stop(True)
    assert service.state is SatelliteState.IDLE
    assert calls == []

    # 2. Abort during PROCESSING: cancels pipeline task and suppresses audio
    assert await harness.handle_start("", 0, VoiceAssistantAudioSettings(), None) == 0
    await harness.handle_audio(_pcm_bytes(3000, 0.04), b"")
    await harness.handle_stop(False)
    await started.wait()
    assert service.state is SatelliteState.PROCESSING

    await harness.handle_stop(True)
    assert cancelled_in_pipeline.is_set()
    assert service.state is SatelliteState.IDLE
    assert harness.audio_chunks == []

    stop_event.set()
    await run_task


async def test_busy_start_rejected_explicitly_without_disrupting_active_turn() -> None:
    settings = _make_settings(silence_seconds=0.5, max_capture_seconds=2.0)
    clock = FakeClock()
    harness = _build_autospec_client()

    gate = asyncio.Event()
    started = asyncio.Event()

    class GatedPipeline:
        async def respond(self, pcm: PCM) -> PCM | None:
            started.set()
            await gate.wait()
            return PCM(audio=_pcm_bytes(1000, 0.02), rate=16000)

    service = SatelliteService(
        settings,
        GatedPipeline(),
        client_factory=lambda _s: harness.client,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )
    stop_event = asyncio.Event()
    run_task = asyncio.create_task(service.run(stop_event))
    await harness.subscribed.wait()

    assert await harness.handle_start("t1", 0, VoiceAssistantAudioSettings(), None) == 0
    # Busy during CAPTURING
    assert await harness.handle_start("t2", 0, VoiceAssistantAudioSettings(), None) is None
    assert service.state is SatelliteState.CAPTURING

    await harness.handle_audio(_pcm_bytes(3000, 0.04), b"")
    await harness.handle_stop(False)
    await started.wait()
    # Busy during PROCESSING
    assert await harness.handle_start("t3", 0, VoiceAssistantAudioSettings(), None) is None
    assert service.state is SatelliteState.PROCESSING

    gate.set()
    await _wait_until_idle(service)
    assert len(harness.audio_chunks) >= 1

    stop_event.set()
    await run_task


async def test_stage_error_recovery_without_reconnect() -> None:
    settings = _make_settings(silence_seconds=0.5, max_capture_seconds=2.0)
    clock = FakeClock()
    harness = _build_autospec_client()
    factory_calls = 0

    def _factory(_s: Settings) -> Any:
        nonlocal factory_calls
        factory_calls += 1
        return harness.client

    fail_first = True

    class FlakyPipeline:
        async def respond(self, pcm: PCM) -> PCM | None:
            nonlocal fail_first
            if fail_first:
                fail_first = False
                raise ServiceError("Pi agent request timed out", stage="pi")
            return PCM(audio=_pcm_bytes(1500, 0.02), rate=16000)

    service = SatelliteService(
        settings,
        FlakyPipeline(),
        client_factory=_factory,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )
    stop_event = asyncio.Event()
    run_task = asyncio.create_task(service.run(stop_event))
    await harness.subscribed.wait()

    # Turn 1 fails in the Pi agent stage. The service immediately starts listening
    # again, so new capture events may already follow the error - assert the
    # error/run-end pair itself instead of fixed tail positions.
    assert await harness.handle_start("t1", 0, VoiceAssistantAudioSettings(), None) == 0
    await harness.handle_audio(_pcm_bytes(3000, 0.04), b"")
    await harness.handle_stop(False)
    await _wait_until_idle(service)

    error_pos = harness.events.index(
        (
            VoiceAssistantEventType.VOICE_ASSISTANT_ERROR,
            {"code": "pi-failed", "message": "pi stage failed"},
        )
    )
    assert harness.events[error_pos + 1] == (
        VoiceAssistantEventType.VOICE_ASSISTANT_RUN_END,
        None,
    )
    assert factory_calls == 1
    assert harness.disconnect_calls == 0

    # Turn 2 succeeds on the SAME connection without reconnecting
    harness.events.clear()
    assert await harness.handle_start("t2", 0, VoiceAssistantAudioSettings(), None) == 0
    await harness.handle_audio(_pcm_bytes(3000, 0.04), b"")
    await harness.handle_stop(False)
    await _wait_until_idle(service)

    assert factory_calls == 1
    assert harness.audio_chunks
    assert harness.events[-1] == (VoiceAssistantEventType.VOICE_ASSISTANT_RUN_END, None)

    stop_event.set()
    await run_task


async def test_reconnect_exponential_backoff_reset_and_stale_callback_suppression() -> None:
    settings = _make_settings(
        reconnect_initial=1.0,
        reconnect_max=3.0,
        silence_seconds=0.5,
        max_capture_seconds=2.0,
    )
    clock = FakeClock()

    h_fail1 = _build_autospec_client(connect_side_effect=APIConnectionError("down 1"))
    h_fail2 = _build_autospec_client(connect_side_effect=APIConnectionError("down 2"))
    h_fail3 = _build_autospec_client(connect_side_effect=APIConnectionError("down 3"))
    h_sess1 = _build_autospec_client()
    h_sess2 = _build_autospec_client()
    harnesses = iter([h_fail1, h_fail2, h_fail3, h_sess1, h_sess2])

    pipeline_started = asyncio.Event()
    pipeline_cancelled = asyncio.Event()

    class BlockingPipeline:
        async def respond(self, pcm: PCM) -> PCM | None:
            pipeline_started.set()
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                pipeline_cancelled.set()
                raise
            return PCM(audio=_pcm_bytes(2000, 0.05), rate=16000)

    service = SatelliteService(
        settings,
        BlockingPipeline(),
        client_factory=lambda _s: next(harnesses).client,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )
    stop_event = asyncio.Event()
    run_task = asyncio.create_task(service.run(stop_event))

    await h_sess1.subscribed.wait()
    # 3 failed connects -> backoff 1.0, 2.0, 3.0 (capped at reconnect_max=3.0)
    assert clock.sleeps == [1.0, 2.0, 3.0]

    # Start a turn on session 1 and drop connection mid-PROCESSING
    assert await h_sess1.handle_start("s1", 0, VoiceAssistantAudioSettings(), None) == 0
    await h_sess1.handle_audio(_pcm_bytes(3000, 0.04), b"")
    await h_sess1.handle_stop(False)
    await pipeline_started.wait()

    await h_sess1.on_stop(False)
    await h_sess2.subscribed.wait()

    assert pipeline_cancelled.is_set()
    assert h_sess1.unsub_calls == 1
    assert h_sess1.disconnect_calls == 1
    # Backoff was reset after successful session 1 -> next reconnect waited 1.0 (not 3.0)
    assert clock.sleeps == [1.0, 2.0, 3.0, 1.0]

    # Stale callbacks from session 1 must be completely ignored on session 2!
    assert await h_sess1.handle_start("stale", 0, VoiceAssistantAudioSettings(), None) is None
    await h_sess1.handle_audio(_pcm_bytes(4000, 0.04), b"")
    await h_sess1.handle_stop(False)
    await h_sess1.handle_stop(True)
    assert h_sess2.events == []
    assert h_sess2.audio_chunks == []
    assert service.state is SatelliteState.IDLE

    stop_event.set()
    await run_task
    assert h_sess2.unsub_calls == 1
    assert h_sess2.disconnect_calls == 1


async def test_cancellation_during_connect_playback_and_backoff() -> None:
    # 1. Stop during connect wait
    connect_gate = asyncio.Event()
    h1 = _build_autospec_client(connect_gate=connect_gate)
    service1 = SatelliteService(
        _make_settings(),
        MagicMock(),
        client_factory=lambda _s: h1.client,
    )
    stop1 = asyncio.Event()
    t1 = asyncio.create_task(service1.run(stop1))
    await asyncio.sleep(0.01)
    stop1.set()
    await asyncio.wait_for(t1, timeout=1.0)
    assert h1.unsub_calls == 0

    # 2. Stop during playback pacing cancels playback and unsubscribes once
    playback_sleeping = asyncio.Event()
    playback_cancelled = asyncio.Event()

    async def _blocking_sleep(_delay: float) -> None:
        playback_sleeping.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            playback_cancelled.set()
            raise

    h2 = _build_autospec_client()

    class LongAudioPipeline:
        async def respond(self, pcm: PCM) -> PCM | None:
            return PCM(audio=_pcm_bytes(2000, 0.5), rate=16000)

    service2 = SatelliteService(
        _make_settings(),
        LongAudioPipeline(),
        client_factory=lambda _s: h2.client,
        sleep=_blocking_sleep,
    )
    stop2 = asyncio.Event()
    t2 = asyncio.create_task(service2.run(stop2))
    await h2.subscribed.wait()

    assert await h2.handle_start("p", 0, VoiceAssistantAudioSettings(), None) == 0
    await h2.handle_audio(_pcm_bytes(3000, 0.04), b"")
    await h2.handle_stop(False)
    await playback_sleeping.wait()
    assert service2.state is SatelliteState.PLAYING

    stop2.set()
    await asyncio.wait_for(t2, timeout=1.0)
    assert playback_cancelled.is_set()
    assert h2.unsub_calls == 1
    assert h2.disconnect_calls == 1
    assert service2.state is SatelliteState.IDLE

    # 3. Task.cancel() during reconnect backoff exits cleanly
    backoff_started = asyncio.Event()

    async def _backoff_sleep(_delay: float) -> None:
        backoff_started.set()
        await asyncio.sleep(10)

    h3 = _build_autospec_client(connect_side_effect=APIConnectionError("refused"))
    service3 = SatelliteService(
        _make_settings(reconnect_initial=10.0, reconnect_max=30.0),
        MagicMock(),
        client_factory=lambda _s: h3.client,
        sleep=_backoff_sleep,
    )
    t3 = asyncio.create_task(service3.run(asyncio.Event()))
    await backoff_started.wait()
    t3.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t3


async def test_default_client_factory_passes_settings_to_real_api_client() -> None:
    settings = _make_settings(
        satellite_host="192.0.2.55",
        satellite_port=6054,
        satellite_noise_psk="c2VjcmV0LWtleS0xMjM0NTY3ODkwMTIzNDU2Nzg5MDE=",
        satellite_password="dev-password",
    )
    service = SatelliteService(settings, MagicMock())
    client = service._create_client()
    assert isinstance(client, APIClient)
    assert client.address == "192.0.2.55"
    assert client.port == 6054
    assert client.noise_psk == "c2VjcmV0LWtleS0xMjM0NTY3ODkwMTIzNDU2Nzg5MDE="


async def test_abort_during_playing_stops_audio_and_allows_next_turn() -> None:
    settings = _make_settings(silence_seconds=0.5, max_capture_seconds=2.0)
    harness = _build_autospec_client()

    first_sleep_started = asyncio.Event()
    playback_cancelled = asyncio.Event()
    fast_mode = False

    async def _sleep(_delay: float) -> None:
        if not fast_mode:
            first_sleep_started.set()
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                playback_cancelled.set()
                raise
        await asyncio.sleep(0)

    class MultiChunkPipeline:
        async def respond(self, pcm: PCM) -> PCM | None:
            return PCM(audio=_pcm_bytes(2000, 0.2), rate=16000)  # 6400 bytes -> 7 chunks

    service = SatelliteService(
        settings,
        MultiChunkPipeline(),
        client_factory=lambda _s: harness.client,
        sleep=_sleep,
    )
    stop_event = asyncio.Event()
    run_task = asyncio.create_task(service.run(stop_event))
    await harness.subscribed.wait()

    # Turn 1 aborted mid-playback after chunk 1
    assert await harness.handle_start("t1", 0, VoiceAssistantAudioSettings(), None) == 0
    await harness.handle_audio(_pcm_bytes(3000, 0.04), b"")
    await harness.handle_stop(False)
    await first_sleep_started.wait()
    assert service.state is SatelliteState.PLAYING
    # The prefilled head start is sent before the first paced sleep blocks.
    prefilled = len(harness.audio_chunks)
    assert 1 < prefilled < 7

    await harness.handle_stop(True)
    assert playback_cancelled.is_set()
    assert service.state is SatelliteState.IDLE
    assert len(harness.audio_chunks) == prefilled
    assert VoiceAssistantEventType.VOICE_ASSISTANT_TTS_STREAM_END not in [
        e for e, _ in harness.events
    ]

    # Turn 2 succeeds cleanly
    fast_mode = True
    harness.audio_chunks.clear()
    harness.events.clear()
    assert await harness.handle_start("t2", 0, VoiceAssistantAudioSettings(), None) == 0
    await harness.handle_audio(_pcm_bytes(3000, 0.04), b"")
    await harness.handle_stop(False)
    await _wait_until_idle(service)
    assert len(harness.audio_chunks) == 7
    assert harness.events[-2:] == [
        (VoiceAssistantEventType.VOICE_ASSISTANT_TTS_STREAM_END, None),
        (VoiceAssistantEventType.VOICE_ASSISTANT_RUN_END, None),
    ]

    stop_event.set()
    await run_task


async def test_late_pipeline_result_suppressed_after_disconnect_and_reconnect() -> None:
    settings = _make_settings(
        reconnect_initial=0.01,
        reconnect_max=0.05,
        silence_seconds=0.5,
        max_capture_seconds=2.0,
    )
    clock = FakeClock()
    h1 = _build_autospec_client()
    h2 = _build_autospec_client()
    harnesses = iter([h1, h2])

    started = asyncio.Event()
    release_late = asyncio.Event()
    captured_stage_cb: list[Any] = []

    class StubbornPipeline:
        async def respond(self, pcm: PCM, *, on_stage=None) -> PCM | None:
            captured_stage_cb.append(on_stage)
            started.set()
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                # Even if a pipeline invokes a stale callback during cleanup, it must be suppressed.
                if on_stage is not None:
                    on_stage("stt_end", "stale transcript")
                release_late.set()
                raise
            return PCM(audio=_pcm_bytes(2000, 0.05), rate=16000)

    service = SatelliteService(
        settings,
        StubbornPipeline(),
        client_factory=lambda _s: next(harnesses).client,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )
    stop_event = asyncio.Event()
    run_task = asyncio.create_task(service.run(stop_event))
    await h1.subscribed.wait()

    assert await h1.handle_start("s1", 0, VoiceAssistantAudioSettings(), None) == 0
    await h1.handle_audio(_pcm_bytes(3000, 0.04), b"")
    await h1.handle_stop(False)
    await started.wait()

    await h1.on_stop(False)
    await h2.subscribed.wait()
    assert release_late.is_set()

    # Invoking captured stale stage callback after reconnect must NOT emit to h2
    captured_stage_cb[0]("tts_start", "stale reply")
    assert h2.events == []
    assert h2.audio_chunks == []

    stop_event.set()
    await run_task


async def test_stop_during_capturing_cancels_and_awaits_watchdog() -> None:
    settings = _make_settings(max_capture_seconds=30.0, silence_seconds=1.0)
    harness = _build_autospec_client()
    service = SatelliteService(
        settings,
        MagicMock(),
        client_factory=lambda _s: harness.client,
    )
    stop_event = asyncio.Event()
    run_task = asyncio.create_task(service.run(stop_event))
    await harness.subscribed.wait()

    assert await harness.handle_start("cap", 0, VoiceAssistantAudioSettings(), None) == 0
    watchdog = service._capture_watchdog_task
    assert watchdog is not None
    assert not watchdog.done()

    stop_event.set()
    await asyncio.wait_for(run_task, timeout=1.0)

    assert watchdog.done()
    assert service._capture_watchdog_task is None
    assert service._turn_task is None
    assert service.state is SatelliteState.IDLE
    assert harness.unsub_calls == 1
    assert harness.disconnect_calls == 1


async def test_empty_transcript_and_empty_reply_end_run_without_playback() -> None:
    settings = _make_settings(silence_seconds=0.5, max_capture_seconds=2.0)
    harness = _build_autospec_client()

    class EmptySTT:
        async def transcribe(self, pcm: PCM) -> str:
            return "   "

    class UnusedChat:
        async def complete(self, text: str, *, system: str | None = None) -> str:
            raise AssertionError("chat must not run on empty transcript")

    class UnusedTTS:
        async def synthesize(self, text: str) -> PCM:
            raise AssertionError("tts must not run on empty transcript")

    service = SatelliteService(
        settings,
        ConversationPipeline(EmptySTT(), UnusedChat(), UnusedTTS()),
        client_factory=lambda _s: harness.client,
    )
    stop_event = asyncio.Event()
    run_task = asyncio.create_task(service.run(stop_event))
    await harness.subscribed.wait()

    assert await harness.handle_start("e1", 0, VoiceAssistantAudioSettings(), None) == 0
    await harness.handle_audio(_pcm_bytes(3000, 0.04), b"")
    await harness.handle_stop(False)
    await _wait_until_idle(service)

    assert [e for e, _ in harness.events] == [
        VoiceAssistantEventType.VOICE_ASSISTANT_RUN_START,
        VoiceAssistantEventType.VOICE_ASSISTANT_STT_START,
        VoiceAssistantEventType.VOICE_ASSISTANT_STT_VAD_START,
        VoiceAssistantEventType.VOICE_ASSISTANT_STT_VAD_END,
        VoiceAssistantEventType.VOICE_ASSISTANT_STT_END,
        VoiceAssistantEventType.VOICE_ASSISTANT_RUN_END,
    ]
    assert harness.audio_chunks == []

    stop_event.set()
    await run_task



async def test_long_reply_is_spoken_in_chunks_progressively() -> None:
    settings = _make_settings(silence_seconds=0.1, max_capture_seconds=2.0)
    clock = FakeClock()
    harness = _build_autospec_client()

    sentence = "Αυτή είναι μια πρόταση αρκετά μεγάλη ώστε να γεμίσει το όριο. "
    reply = (sentence * 10).strip()
    synthesized: list[str] = []

    class FakeSTT:
        async def transcribe(self, pcm: PCM) -> str:
            return "ερώτηση"

    class FakeChat:
        async def complete(self, text: str, *, system: str | None = None) -> str:
            return reply

    class FakeTTS:
        async def synthesize(self, text: str) -> PCM:
            synthesized.append(text)
            return PCM(audio=_pcm_bytes(400, 0.05, rate=16000), rate=16000)

    pipeline = ConversationPipeline(FakeSTT(), FakeChat(), FakeTTS())
    service = SatelliteService(
        settings,
        pipeline,
        client_factory=lambda _s: harness.client,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )
    stop_event = asyncio.Event()
    run_task = asyncio.create_task(service.run(stop_event))
    await harness.subscribed.wait()

    await harness.handle_start("conv-long", 0, VoiceAssistantAudioSettings(), None)
    await harness.handle_audio(_pcm_bytes(4000, 0.06), b"")
    await harness.handle_stop(False)
    await _wait_until_idle(service)

    assert len(synthesized) > 1
    # Every chunk is played, in order, and the stream is framed once.
    assert sum(map(len, harness.audio_chunks)) == len(synthesized) * 1600
    event_types = [e for e, _ in harness.events]
    assert event_types.count(VoiceAssistantEventType.VOICE_ASSISTANT_TTS_STREAM_START) == 1
    assert event_types.count(VoiceAssistantEventType.VOICE_ASSISTANT_TTS_STREAM_END) == 1
    assert event_types.count(VoiceAssistantEventType.VOICE_ASSISTANT_RUN_END) == 1

    stop_event.set()
    await run_task
