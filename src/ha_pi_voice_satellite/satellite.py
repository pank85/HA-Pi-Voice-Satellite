"""ESPHome native API voice-satellite runtime, capture VAD, playback, and reconnect lifecycle."""

from __future__ import annotations

import asyncio
import enum
import inspect
import json
import logging
import sys
import time
from collections.abc import Awaitable, Callable, Coroutine
from datetime import datetime, timezone
from typing import Any, Protocol, TextIO

from aioesphomeapi import (
    APIClient,
    APIConnectionError,
    APIVersion,
    DeviceInfo,
    VoiceAssistantAudioSettings,
    VoiceAssistantEventType,
    VoiceAssistantFeature,
)

from .audio import (
    DEFAULT_CHANNELS,
    DEFAULT_SAMPLE_RATE,
    DEFAULT_SAMPLE_WIDTH,
    MAX_AUDIO_SECONDS,
    PCM,
    align_pcm_bytes,
    max_pcm_bytes,
    pcm_rms,
    resample_pcm,
    validate_pcm_duration,
)
from .config import Settings
from .pipeline import AudioCallback, StageCallback
from .services import ServiceError

LOGGER_NAME = "ha_pi_voice_satellite"
_LOGGER = logging.getLogger(LOGGER_NAME)

DEFAULT_FRAME_SIZE = DEFAULT_SAMPLE_WIDTH * DEFAULT_CHANNELS
DEFAULT_BYTES_PER_SECOND = DEFAULT_SAMPLE_RATE * DEFAULT_FRAME_SIZE
VAD_FRAME_BYTES = 640  # 20 ms at 16000 Hz, 16-bit mono
SPEECH_PEAK_FLOOR_RATIO = 0.12  # adaptive silence floor as a fraction of peak speech RMS (~-18 dB)
SPEECH_RESUME_BYTES = VAD_FRAME_BYTES * 3  # 60 ms of consecutive speech required to reset silence
PLAYBACK_CHUNK_BYTES = 1024  # 32 ms at 16000 Hz, 16-bit mono
PLAYBACK_PACE_MARGIN = 1.0  # pace at realtime, on an absolute schedule (no drift)
PLAYBACK_PREFILL_SECONDS = 0.10  # send this much audio ahead of the schedule to fill the device buffer
SPEECH_TRIM_MARGIN_SECONDS = 0.3  # keep this much silence around the speech region sent to STT
_DISCONNECT_TIMEOUT_SECONDS = 2.0

REQUIRED_VOICE_FEATURES = (
    VoiceAssistantFeature.VOICE_ASSISTANT
    | VoiceAssistantFeature.API_AUDIO
    | VoiceAssistantFeature.SPEAKER
)

_ALLOWED_LOG_FIELDS = frozenset(
    {
        "stage",
        "attempt",
        "delay_seconds",
        "state",
        "reason",
        "error_type",
        "error_message",
        "generation",
        "sample_rate",
        "chunk_count",
        "expected",
        "missing_features",
        "text",
        "host",
        "port",
        "audio_seconds",
        "speech_seconds",
        "sent_seconds",
        "peak_rms",
    }
)


class SatelliteState(enum.Enum):
    """Explicit single-turn satellite runtime states."""

    IDLE = "idle"
    CAPTURING = "capturing"
    PROCESSING = "processing"
    PLAYING = "playing"


class UnsupportedDeviceError(RuntimeError):
    """Raised when the connected ESPHome firmware lacks required native voice/speaker features."""

    def __init__(self, message: str, *, missing_features: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.missing_features = missing_features


class _StopRequested(Exception):
    """Internal control-flow signal when stop_event interrupts a wait."""


class PipelineProtocol(Protocol):
    """Duck-typed conversation pipeline contract."""

    async def respond(self, pcm: PCM) -> PCM | None: ...


class JsonLogFormatter(logging.Formatter):
    """Sanitized single-line JSON log formatter exposing only allowlisted metadata."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "event": str(getattr(record, "event", record.getMessage())),
        }
        for key in sorted(_ALLOWED_LOG_FIELDS):
            value = getattr(record, key, None)
            if value is not None:
                payload[key] = value
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def configure_logging(level: str = "INFO", *, stream: TextIO | None = None) -> logging.Logger:
    """Configure sanitized JSON logging for the ha_pi_voice_satellite logger hierarchy."""
    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    logger.propagate = False
    for existing in list(logger.handlers):
        logger.removeHandler(existing)
    handler = logging.StreamHandler(stream if stream is not None else sys.stderr)
    handler.setFormatter(JsonLogFormatter())
    logger.addHandler(handler)
    return logger


def log_event(logger: logging.Logger, level: int, event: str, **fields: Any) -> None:
    """Emit a sanitized structured JSON log event with allowlisted fields only."""
    extra: dict[str, Any] = {"event": event}
    for key, value in fields.items():
        if key in _ALLOWED_LOG_FIELDS and value is not None:
            extra[key] = value
    logger.log(level, event, extra=extra)


def _has_wav_header(data: bytes | bytearray) -> bool:
    return len(data) >= 12 and bytes(data[:4]) == b"RIFF" and bytes(data[8:12]) == b"WAVE"


def _supports_callback(pipeline: Any, name: str) -> bool:
    try:
        sig = inspect.signature(pipeline.respond)
    except (AttributeError, TypeError, ValueError):
        return False
    param = sig.parameters.get(name)
    if param is not None and param.kind in (
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
        inspect.Parameter.KEYWORD_ONLY,
    ):
        return True
    return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())


def _supports_stage_callback(pipeline: Any) -> bool:
    return _supports_callback(pipeline, "on_stage")


async def _cancel_and_await_tasks(*tasks: asyncio.Task[Any] | None) -> None:
    """Cancel and await all given tasks cleanly, even during outer cancellation."""
    current = asyncio.current_task()
    pending: list[asyncio.Task[Any]] = []
    for task in tasks:
        if task is not None and task is not current and not task.done():
            task.cancel()
            pending.append(task)
    for task in pending:
        while not task.done():
            try:
                await task
            except asyncio.CancelledError:
                if task.done():
                    break
            except Exception:
                break


class SatelliteService:
    """Manages one ESPHome native API connection and serialized single-turn voice lifecycle."""

    def __init__(
        self,
        settings: Settings,
        pipeline: PipelineProtocol,
        client_factory: Callable[..., Any] | None = None,
        *,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        monotonic: Callable[[], float] | None = None,
    ) -> None:
        self._settings = settings
        self._pipeline = pipeline
        self._client_factory = client_factory
        self._sleep_override = sleep
        self._monotonic = monotonic or time.monotonic

        self._state: SatelliteState = SatelliteState.IDLE
        self._generation: int = 0
        self._turn_id: int = 0
        self._client: Any | None = None
        self._disconnect_event: asyncio.Event | None = None
        self._stop_event: asyncio.Event | None = None

        self._capture_buffer = bytearray()
        self._capture_remainder = b""
        self._capture_header_checked = False
        self._speech_detected = False
        self._vad_start_sent = False
        self._silence_bytes = 0
        self._resume_speech_bytes = 0
        self._speech_first_offset: int | None = None
        self._speech_last_offset = 0
        self._speech_bytes = 0
        self._peak_rms = 0
        self._capture_start_time = 0.0
        self._last_chunk_time = 0.0
        self._chunk_arrived_event: asyncio.Event | None = None
        self._max_capture_bytes = max_pcm_bytes(
            DEFAULT_SAMPLE_RATE,
            settings.max_capture_seconds,
            width=DEFAULT_SAMPLE_WIDTH,
            channels=DEFAULT_CHANNELS,
        )
        self._silence_target_bytes = max(
            DEFAULT_FRAME_SIZE,
            int(round(settings.silence_seconds * DEFAULT_SAMPLE_RATE)) * DEFAULT_FRAME_SIZE,
        )

        self._capture_watchdog_task: asyncio.Task[None] | None = None
        self._turn_task: asyncio.Task[None] | None = None
        self._retired_tasks: set[asyncio.Task[Any]] = set()

    @property
    def state(self) -> SatelliteState:
        """Current explicit turn lifecycle state."""
        return self._state

    @property
    def generation(self) -> int:
        """Monotonic connection generation counter."""
        return self._generation

    def _sleep(self, delay: float) -> Awaitable[None]:
        sleep_fn = self._sleep_override if self._sleep_override is not None else asyncio.sleep
        return sleep_fn(delay)

    def _create_client(self) -> Any:
        if self._client_factory is None:
            return APIClient(
                address=self._settings.satellite_host,
                port=self._settings.satellite_port,
                password=self._settings.satellite_password,
                noise_psk=self._settings.satellite_noise_psk,
                client_info="ha-pi-voice-satellite",
            )
        try:
            sig = inspect.signature(self._client_factory)
            params = list(sig.parameters.values())
            has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
            positional = [
                p
                for p in params
                if p.kind
                in (
                    inspect.Parameter.POSITIONAL_ONLY,
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                )
            ]
            if not has_varargs and len(positional) == 0:
                return self._client_factory()
        except (TypeError, ValueError):
            pass
        return self._client_factory(self._settings)

    async def _await_or_stop(
        self,
        coro: Coroutine[Any, Any, Any],
        stop_event: asyncio.Event,
        *,
        timeout: float | None = None,
    ) -> Any:
        if stop_event.is_set():
            coro.close()
            raise _StopRequested()

        op_task = asyncio.create_task(coro)
        stop_task = asyncio.create_task(stop_event.wait())
        try:
            done, _pending = await asyncio.wait(
                {op_task, stop_task},
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
                await _cancel_and_await_tasks(op_task, stop_task)
                raise TimeoutError()
            if stop_task in done and stop_event.is_set():
                await _cancel_and_await_tasks(op_task)
                raise _StopRequested()
            await _cancel_and_await_tasks(stop_task)
            return op_task.result()
        except asyncio.CancelledError:
            await _cancel_and_await_tasks(op_task, stop_task)
            raise

    async def _wait_backoff(self, delay: float, stop_event: asyncio.Event) -> bool:
        """Sleep for reconnect backoff; return True if interrupted by stop_event."""
        if stop_event.is_set():
            return True
        if self._sleep_override is None:
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=delay)
                return True
            except TimeoutError:
                return stop_event.is_set()

        sleep_task = asyncio.create_task(self._await_sleep(delay))
        stop_task = asyncio.create_task(stop_event.wait())
        try:
            done, _pending = await asyncio.wait(
                {sleep_task, stop_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            await _cancel_and_await_tasks(sleep_task, stop_task)
            return stop_task in done or stop_event.is_set()
        except asyncio.CancelledError:
            await _cancel_and_await_tasks(sleep_task, stop_task)
            raise

    async def _await_sleep(self, delay: float) -> None:
        await self._sleep(delay)

    async def _verify_device_capabilities(
        self,
        client: Any,
        info: DeviceInfo,
        stop_event: asyncio.Event,
    ) -> VoiceAssistantFeature:
        api_version = getattr(client, "api_version", None)
        if isinstance(api_version, APIVersion) and api_version >= APIVersion(1, 15):
            capabilities = await self._await_or_stop(
                client.device_capabilities_compat(info),
                stop_event,
                timeout=self._settings.request_timeout,
            )
            raw_flags = int(capabilities.voice_assistant.feature_flags)
        elif isinstance(api_version, APIVersion):
            raw_flags = int(info.voice_assistant_feature_flags_compat(api_version))
        else:
            raw_flags = int(info.voice_assistant_feature_flags)
            if raw_flags == 0 and info.legacy_voice_assistant_version > 0:
                raw_flags = int(info.voice_assistant_feature_flags_compat(APIVersion(1, 9)))

        features = VoiceAssistantFeature(raw_flags)
        missing: list[str] = []
        for required in (
            VoiceAssistantFeature.VOICE_ASSISTANT,
            VoiceAssistantFeature.API_AUDIO,
            VoiceAssistantFeature.SPEAKER,
        ):
            if not (features & required):
                missing.append(required.name or str(int(required)))

        if missing:
            missing_tuple = tuple(missing)
            missing_list = ", ".join(missing_tuple)
            raise UnsupportedDeviceError(
                f"Satellite firmware lacks required native voice-assistant features: {missing_list}. "
                "Direct native PCM playback requires VOICE_ASSISTANT, API_AUDIO, and SPEAKER "
                "(media_player-only firmware without SPEAKER is unsupported in this MVP).",
                missing_features=missing_tuple,
            )
        return features

    async def run(self, stop_event: asyncio.Event) -> None:
        """Connect, subscribe, handle voice turns, and reconnect until stop_event is set."""
        self._stop_event = stop_event
        backoff = self._settings.reconnect_initial
        attempt = 0

        try:
            while not stop_event.is_set():
                attempt += 1
                self._generation += 1
                gen = self._generation
                client = self._create_client()
                disconnect_event = asyncio.Event()
                self._client = client
                self._disconnect_event = disconnect_event

                unsub: Callable[[], None] | None = None
                connected = False

                async def _on_disconnect(
                    expected_disconnect: bool,
                    *,
                    _gen: int = gen,
                    _disconnect_event: asyncio.Event = disconnect_event,
                ) -> None:
                    if _gen != self._generation:
                        return
                    log_event(
                        _LOGGER,
                        logging.INFO,
                        "satellite_disconnected",
                        stage="connection",
                        generation=_gen,
                        expected=bool(expected_disconnect),
                    )
                    _disconnect_event.set()

                try:
                    log_event(
                        _LOGGER,
                        logging.INFO,
                        "satellite_connecting",
                        stage="connect",
                        attempt=attempt,
                        generation=gen,
                        host=self._settings.satellite_host,
                        port=self._settings.satellite_port,
                    )
                    await self._await_or_stop(
                        client.connect(on_stop=_on_disconnect, login=True),
                        stop_event,
                        timeout=self._settings.request_timeout,
                    )
                    connected = True

                    info = await self._await_or_stop(
                        client.device_info(),
                        stop_event,
                        timeout=self._settings.request_timeout,
                    )
                    await self._verify_device_capabilities(client, info, stop_event)

                    async def _handle_start(
                        conversation_id: str,
                        flags: int,
                        audio_settings: VoiceAssistantAudioSettings,
                        wake_word_phrase: str | None,
                        *,
                        _gen: int = gen,
                    ) -> int | None:
                        return await self._handle_start(
                            _gen,
                            conversation_id,
                            flags,
                            audio_settings,
                            wake_word_phrase,
                        )

                    async def _handle_stop(
                        abort: bool,
                        *,
                        _gen: int = gen,
                    ) -> None:
                        await self._handle_stop(_gen, abort)

                    async def _handle_audio(
                        data: bytes,
                        data2: bytes | None = None,
                        *,
                        _gen: int = gen,
                    ) -> None:
                        await self._handle_audio(_gen, data, data2)

                    unsub = client.subscribe_voice_assistant(
                        handle_start=_handle_start,
                        handle_stop=_handle_stop,
                        handle_audio=_handle_audio,
                    )

                    log_event(
                        _LOGGER,
                        logging.INFO,
                        "satellite_connected",
                        stage="connect",
                        attempt=attempt,
                        generation=gen,
                        sample_rate=self._settings.output_sample_rate,
                    )
                    backoff = self._settings.reconnect_initial
                    attempt = 0

                    await self._wait_for_session_end(stop_event, disconnect_event)

                except _StopRequested:
                    break
                except UnsupportedDeviceError as exc:
                    log_event(
                        _LOGGER,
                        logging.ERROR,
                        "unsupported_device",
                        stage="capabilities",
                        generation=gen,
                        error_type=type(exc).__name__,
                        missing_features=list(exc.missing_features),
                    )
                    raise
                except (APIConnectionError, OSError, TimeoutError) as exc:
                    log_event(
                        _LOGGER,
                        logging.WARNING,
                        "connection_error",
                        stage="connect",
                        attempt=attempt,
                        generation=gen,
                        error_type=type(exc).__name__,
                    )
                finally:
                    # Invalidate this session immediately so stale callbacks/tasks cannot act.
                    self._generation += 1
                    self._turn_id += 1
                    await self._teardown_session(
                        client=client,
                        unsub=unsub,
                        connected=connected,
                    )
                    unsub = None

                if stop_event.is_set():
                    break

                log_event(
                    _LOGGER,
                    logging.INFO,
                    "reconnect_scheduled",
                    stage="reconnect",
                    attempt=attempt,
                    delay_seconds=backoff,
                )
                stopped = await self._wait_backoff(backoff, stop_event)
                if stopped:
                    break
                backoff = min(backoff * 2.0, self._settings.reconnect_max)
        finally:
            self._stop_event = None

    async def _wait_for_session_end(
        self,
        stop_event: asyncio.Event,
        disconnect_event: asyncio.Event,
    ) -> None:
        if stop_event.is_set() or disconnect_event.is_set():
            return
        stop_task = asyncio.create_task(stop_event.wait())
        disconnect_task = asyncio.create_task(disconnect_event.wait())
        try:
            await asyncio.wait(
                {stop_task, disconnect_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            await _cancel_and_await_tasks(stop_task, disconnect_task)

    async def _teardown_session(
        self,
        *,
        client: Any,
        unsub: Callable[[], None] | None,
        connected: bool,
    ) -> None:
        watchdog = self._capture_watchdog_task
        turn_task = self._turn_task
        retired = list(self._retired_tasks)
        self._capture_watchdog_task = None
        self._turn_task = None

        await _cancel_and_await_tasks(watchdog, turn_task, *retired)
        self._retired_tasks.clear()

        self._reset_capture_state()
        self._state = SatelliteState.IDLE

        if unsub is not None:
            try:
                unsub()
            except Exception as exc:
                log_event(
                    _LOGGER,
                    logging.WARNING,
                    "unsubscribe_error",
                    stage="teardown",
                    error_type=type(exc).__name__,
                )

        if connected:
            try:
                async with asyncio.timeout(_DISCONNECT_TIMEOUT_SECONDS):
                    await client.disconnect()
            except (APIConnectionError, OSError, TimeoutError) as exc:
                log_event(
                    _LOGGER,
                    logging.WARNING,
                    "disconnect_error",
                    stage="teardown",
                    error_type=type(exc).__name__,
                )

        if self._client is client:
            self._client = None
            self._disconnect_event = None

    def _reset_capture_state(self) -> None:
        self._capture_buffer.clear()
        self._capture_remainder = b""
        self._capture_header_checked = False
        self._speech_detected = False
        self._vad_start_sent = False
        self._silence_bytes = 0
        self._resume_speech_bytes = 0
        self._speech_first_offset = None
        self._speech_last_offset = 0
        self._speech_bytes = 0
        self._peak_rms = 0
        self._capture_start_time = 0.0
        self._last_chunk_time = 0.0
        self._chunk_arrived_event = None

    def _is_active_generation(self, gen: int) -> bool:
        return gen == self._generation and self._client is not None

    def _is_active_turn(self, gen: int, turn_id: int) -> bool:
        return (
            gen == self._generation
            and turn_id == self._turn_id
            and self._client is not None
            and (self._stop_event is None or not self._stop_event.is_set())
        )

    def _send_event(
        self,
        gen: int,
        turn_id: int,
        event_type: VoiceAssistantEventType,
        data: dict[str, str] | None = None,
    ) -> bool:
        if not self._is_active_turn(gen, turn_id):
            return False
        client = self._client
        if client is None:
            return False
        try:
            client.send_voice_assistant_event(event_type, data)
            return True
        except (APIConnectionError, OSError) as exc:
            log_event(
                _LOGGER,
                logging.WARNING,
                "send_event_failed",
                stage="device",
                generation=gen,
                error_type=type(exc).__name__,
            )
            if self._disconnect_event is not None:
                self._disconnect_event.set()
            return False

    def _send_audio_chunk(self, gen: int, turn_id: int, chunk: bytes) -> bool:
        if not self._is_active_turn(gen, turn_id):
            return False
        client = self._client
        if client is None:
            return False
        try:
            client.send_voice_assistant_audio(chunk)
            return True
        except (APIConnectionError, OSError) as exc:
            log_event(
                _LOGGER,
                logging.WARNING,
                "send_audio_failed",
                stage="playback",
                generation=gen,
                error_type=type(exc).__name__,
            )
            if self._disconnect_event is not None:
                self._disconnect_event.set()
            return False

    async def _handle_start(
        self,
        gen: int,
        conversation_id: str,
        flags: int,
        audio_settings: VoiceAssistantAudioSettings,
        wake_word_phrase: str | None,
    ) -> int | None:
        del conversation_id, flags, audio_settings, wake_word_phrase
        if not self._is_active_generation(gen):
            return None
        if self._stop_event is not None and self._stop_event.is_set():
            return None
        if self._state is not SatelliteState.IDLE:
            log_event(
                _LOGGER,
                logging.WARNING,
                "turn_rejected",
                stage="capture",
                generation=gen,
                state=self._state.value,
                reason="busy",
            )
            return None

        self._turn_id += 1
        turn_id = self._turn_id
        self._reset_capture_state()
        now = self._monotonic()
        self._capture_start_time = now
        self._last_chunk_time = now
        self._chunk_arrived_event = asyncio.Event()
        self._state = SatelliteState.CAPTURING

        log_event(
            _LOGGER,
            logging.INFO,
            "turn_started",
            stage="capture",
            generation=gen,
            state=self._state.value,
        )

        if not self._send_event(gen, turn_id, VoiceAssistantEventType.VOICE_ASSISTANT_RUN_START, None):
            self._state = SatelliteState.IDLE
            self._reset_capture_state()
            return None
        if not self._send_event(gen, turn_id, VoiceAssistantEventType.VOICE_ASSISTANT_STT_START, None):
            self._state = SatelliteState.IDLE
            self._reset_capture_state()
            return None

        self._capture_watchdog_task = asyncio.create_task(
            self._run_capture_watchdog(gen, turn_id)
        )
        return 0

    async def _handle_audio(
        self,
        gen: int,
        data: bytes,
        data2: bytes | None = None,
    ) -> None:
        if not self._is_active_generation(gen):
            return
        if self._state is not SatelliteState.CAPTURING:
            return
        turn_id = self._turn_id

        if data2:
            await self._reject_invalid_audio(gen, turn_id, reason="multi_channel_unsupported")
            return

        if isinstance(data, (bytearray, memoryview)):
            raw = bytes(data)
        elif isinstance(data, bytes):
            raw = data
        else:
            await self._reject_invalid_audio(gen, turn_id, reason="non_bytes_audio")
            return

        if not raw:
            return

        aligned, self._capture_remainder = align_pcm_bytes(
            raw,
            self._capture_remainder,
            frame_size=DEFAULT_FRAME_SIZE,
        )
        self._last_chunk_time = self._monotonic()
        if self._chunk_arrived_event is not None:
            self._chunk_arrived_event.set()

        if not aligned:
            return

        remaining_capacity = self._max_capture_bytes - len(self._capture_buffer)
        if remaining_capacity <= 0:
            self._finalize_capture(gen, turn_id, reason="max_duration")
            return

        accepted = aligned[:remaining_capacity]
        usable = len(accepted) - (len(accepted) % DEFAULT_FRAME_SIZE)
        accepted = accepted[:usable]
        if not accepted:
            self._finalize_capture(gen, turn_id, reason="max_duration")
            return

        self._capture_buffer.extend(accepted)

        if not self._capture_header_checked and len(self._capture_buffer) >= 12:
            self._capture_header_checked = True
            if _has_wav_header(self._capture_buffer):
                await self._reject_invalid_audio(gen, turn_id, reason="wav_header_rejected")
                return

        base_threshold = self._settings.speech_threshold
        buffer_offset = len(self._capture_buffer) - len(accepted)
        for offset in range(0, len(accepted), VAD_FRAME_BYTES):
            frame = accepted[offset : offset + VAD_FRAME_BYTES]
            rms = pcm_rms(frame, width=DEFAULT_SAMPLE_WIDTH)
            if rms > self._peak_rms:
                self._peak_rms = rms
            threshold = (
                max(base_threshold, int(self._peak_rms * SPEECH_PEAK_FLOOR_RATIO))
                if self._speech_detected
                else base_threshold
            )
            if rms >= threshold:
                if not self._speech_detected:
                    self._speech_detected = True
                    self._vad_start_sent = True
                    if not self._send_event(
                        gen,
                        turn_id,
                        VoiceAssistantEventType.VOICE_ASSISTANT_STT_VAD_START,
                        None,
                    ):
                        return
                    self._silence_bytes = 0
                    self._resume_speech_bytes = 0
                    self._speech_first_offset = buffer_offset + offset
                    self._speech_last_offset = buffer_offset + offset + len(frame)
                    self._speech_bytes += len(frame)
                elif self._silence_bytes > 0:
                    # Require sustained speech before resetting trailing silence so brief
                    # ambient clicks/pops cannot keep capture open indefinitely.
                    self._resume_speech_bytes += len(frame)
                    if self._resume_speech_bytes >= SPEECH_RESUME_BYTES:
                        self._silence_bytes = 0
                        self._speech_bytes += self._resume_speech_bytes
                        self._resume_speech_bytes = 0
                        self._speech_last_offset = buffer_offset + offset + len(frame)
                else:
                    self._silence_bytes = 0
                    self._speech_last_offset = buffer_offset + offset + len(frame)
                    self._speech_bytes += len(frame)
            elif self._speech_detected:
                self._resume_speech_bytes = 0
                self._silence_bytes += len(frame)
                if self._silence_bytes >= self._silence_target_bytes:
                    self._finalize_capture(gen, turn_id, reason="vad_silence")
                    return

        if len(self._capture_buffer) >= self._max_capture_bytes:
            self._finalize_capture(gen, turn_id, reason="max_duration")

    async def _reject_invalid_audio(self, gen: int, turn_id: int, *, reason: str) -> None:
        if not self._is_active_turn(gen, turn_id) or self._state is not SatelliteState.CAPTURING:
            return
        log_event(
            _LOGGER,
            logging.WARNING,
            "capture_invalid_audio",
            stage="capture",
            generation=gen,
            reason=reason,
        )
        watchdog = self._capture_watchdog_task
        self._capture_watchdog_task = None
        await _cancel_and_await_tasks(watchdog)
        self._reset_capture_state()
        self._state = SatelliteState.IDLE
        self._send_event(
            gen,
            turn_id,
            VoiceAssistantEventType.VOICE_ASSISTANT_ERROR,
            {"code": "invalid-audio", "message": "incompatible audio input"},
        )
        self._send_event(gen, turn_id, VoiceAssistantEventType.VOICE_ASSISTANT_RUN_END, None)
        self._turn_id += 1

    async def _handle_stop(self, gen: int, abort: bool) -> None:
        if not self._is_active_generation(gen):
            return
        if self._state is SatelliteState.IDLE:
            return

        turn_id = self._turn_id
        if abort:
            log_event(
                _LOGGER,
                logging.INFO,
                "turn_aborted",
                stage=self._state.value,
                generation=gen,
                reason="device_abort",
            )
            self._turn_id += 1
            watchdog = self._capture_watchdog_task
            turn_task = self._turn_task
            self._capture_watchdog_task = None
            self._turn_task = None
            self._reset_capture_state()
            self._state = SatelliteState.IDLE
            await _cancel_and_await_tasks(watchdog, turn_task)
            return

        # abort=False means normal end of incoming audio stream (VoiceAssistantAudio.end=True).
        if self._state is SatelliteState.CAPTURING:
            self._finalize_capture(gen, turn_id, reason="audio_end")

    async def _run_capture_watchdog(self, gen: int, turn_id: int) -> None:
        try:
            while self._is_active_turn(gen, turn_id) and self._state is SatelliteState.CAPTURING:
                now = self._monotonic()
                max_remaining = (
                    self._capture_start_time + self._settings.max_capture_seconds
                ) - now
                if max_remaining <= 0.0:
                    self._finalize_capture(gen, turn_id, reason="max_duration_timeout")
                    return

                wait_time = max_remaining
                timeout_reason = "max_duration_timeout"
                if self._speech_detected:
                    remaining_silence = max(
                        0.0,
                        (self._silence_target_bytes - self._silence_bytes)
                        / DEFAULT_BYTES_PER_SECOND,
                    )
                    silence_remaining = (self._last_chunk_time + remaining_silence) - now
                    if silence_remaining <= 0.0:
                        self._finalize_capture(gen, turn_id, reason="vad_silence_timeout")
                        return
                    if silence_remaining <= wait_time:
                        wait_time = silence_remaining
                        timeout_reason = "vad_silence_timeout"

                chunk_event = self._chunk_arrived_event
                if chunk_event is None:
                    return
                chunk_event.clear()

                sleep_task = asyncio.create_task(self._await_sleep(wait_time))
                chunk_task = asyncio.create_task(chunk_event.wait())
                try:
                    done, _pending = await asyncio.wait(
                        {sleep_task, chunk_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    await _cancel_and_await_tasks(sleep_task, chunk_task)

                if sleep_task in done and not chunk_event.is_set():
                    self._finalize_capture(gen, turn_id, reason=timeout_reason)
                    return
        except asyncio.CancelledError:
            raise

    def _finalize_capture(self, gen: int, turn_id: int, *, reason: str) -> None:
        if not self._is_active_turn(gen, turn_id) or self._state is not SatelliteState.CAPTURING:
            return

        watchdog = self._capture_watchdog_task
        self._capture_watchdog_task = None
        if watchdog is not None and watchdog is not asyncio.current_task() and not watchdog.done():
            self._retired_tasks.add(watchdog)
            watchdog.add_done_callback(self._retired_tasks.discard)
            watchdog.cancel()

        captured = bytes(self._capture_buffer)
        speech_detected = self._speech_detected
        vad_start_sent = self._vad_start_sent
        speech_first = self._speech_first_offset
        speech_last = self._speech_last_offset
        speech_bytes = self._speech_bytes
        peak_rms = self._peak_rms
        self._reset_capture_state()

        margin_bytes = int(round(SPEECH_TRIM_MARGIN_SECONDS * DEFAULT_BYTES_PER_SECOND))
        if speech_first is not None and speech_last > speech_first:
            sent = captured[max(0, speech_first - margin_bytes) : speech_last + margin_bytes]
        else:
            sent = captured

        log_event(
            _LOGGER,
            logging.INFO,
            "capture_finalized",
            stage="capture",
            generation=gen,
            reason=reason,
            audio_seconds=round(len(captured) / DEFAULT_BYTES_PER_SECOND, 2),
            speech_seconds=round(speech_bytes / DEFAULT_BYTES_PER_SECOND, 2),
            sent_seconds=round(len(sent) / DEFAULT_BYTES_PER_SECOND, 2),
            peak_rms=peak_rms,
        )

        if not speech_detected or not captured:
            self._state = SatelliteState.IDLE
            if vad_start_sent:
                self._send_event(
                    gen,
                    turn_id,
                    VoiceAssistantEventType.VOICE_ASSISTANT_STT_VAD_END,
                    None,
                )
            self._send_event(
                gen,
                turn_id,
                VoiceAssistantEventType.VOICE_ASSISTANT_STT_END,
                {"text": ""},
            )
            self._send_event(
                gen,
                turn_id,
                VoiceAssistantEventType.VOICE_ASSISTANT_RUN_END,
                None,
            )
            return

        if not self._send_event(
            gen,
            turn_id,
            VoiceAssistantEventType.VOICE_ASSISTANT_STT_VAD_END,
            None,
        ):
            self._state = SatelliteState.IDLE
            return

        try:
            pcm = PCM(
                audio=sent,
                rate=DEFAULT_SAMPLE_RATE,
                width=DEFAULT_SAMPLE_WIDTH,
                channels=DEFAULT_CHANNELS,
            )
        except (TypeError, ValueError):
            self._state = SatelliteState.IDLE
            self._send_event(
                gen,
                turn_id,
                VoiceAssistantEventType.VOICE_ASSISTANT_ERROR,
                {"code": "invalid-audio", "message": "incompatible audio input"},
            )
            self._send_event(gen, turn_id, VoiceAssistantEventType.VOICE_ASSISTANT_RUN_END, None)
            return

        self._state = SatelliteState.PROCESSING
        self._turn_task = asyncio.create_task(self._run_turn(gen, turn_id, pcm))

    async def _run_turn(self, gen: int, turn_id: int, pcm: PCM) -> None:
        stage_events_sent = False
        current_stage = "stt"

        def _on_stage(stage: str, payload: str | None) -> None:
            nonlocal stage_events_sent, current_stage
            if not self._is_active_turn(gen, turn_id):
                return
            stage_events_sent = True
            if stage == "stt_end":
                current_stage = "stt"
                log_event(
                    _LOGGER,
                    logging.INFO,
                    "stt_transcript",
                    stage="stt",
                    text=payload or "",
                )
                self._send_event(
                    gen,
                    turn_id,
                    VoiceAssistantEventType.VOICE_ASSISTANT_STT_END,
                    {"text": payload or ""},
                )
            elif stage == "intent_start":
                current_stage = "pi"
                self._send_event(
                    gen,
                    turn_id,
                    VoiceAssistantEventType.VOICE_ASSISTANT_INTENT_START,
                    None,
                )
            elif stage == "intent_end":
                current_stage = "pi"
                log_event(
                    _LOGGER,
                    logging.INFO,
                    "pi_response",
                    stage="pi",
                    text=payload or "",
                )
                self._send_event(
                    gen,
                    turn_id,
                    VoiceAssistantEventType.VOICE_ASSISTANT_INTENT_END,
                    None,
                )
            elif stage == "tts_start":
                current_stage = "tts"
                data = {"text": payload} if payload else None
                self._send_event(
                    gen,
                    turn_id,
                    VoiceAssistantEventType.VOICE_ASSISTANT_TTS_START,
                    data,
                )
            elif stage == "tts_end":
                current_stage = "tts"
                self._send_event(
                    gen,
                    turn_id,
                    VoiceAssistantEventType.VOICE_ASSISTANT_TTS_END,
                    None,
                )

        played_audio = False
        stream_started = False

        async def _on_audio(chunk: PCM) -> None:
            nonlocal played_audio, stream_started
            if not self._is_active_turn(gen, turn_id):
                raise asyncio.CancelledError
            if not stream_started:
                if not self._send_event(
                    gen,
                    turn_id,
                    VoiceAssistantEventType.VOICE_ASSISTANT_TTS_STREAM_START,
                    None,
                ):
                    raise asyncio.CancelledError
                stream_started = True
            if await self._play_audio(gen, turn_id, chunk):
                played_audio = True

        try:
            response_pcm = await self._invoke_pipeline(pcm, _on_stage, _on_audio)
            if not self._is_active_turn(gen, turn_id):
                return

            if response_pcm is None or not response_pcm.audio:
                if not stage_events_sent and not played_audio:
                    self._send_event(
                        gen,
                        turn_id,
                        VoiceAssistantEventType.VOICE_ASSISTANT_STT_END,
                        {"text": ""},
                    )
                if played_audio:
                    self._send_event(
                        gen,
                        turn_id,
                        VoiceAssistantEventType.VOICE_ASSISTANT_TTS_STREAM_END,
                        None,
                    )
                self._send_event(
                    gen,
                    turn_id,
                    VoiceAssistantEventType.VOICE_ASSISTANT_RUN_END,
                    None,
                )
                return

            if not stage_events_sent:
                if not self._send_event(
                    gen,
                    turn_id,
                    VoiceAssistantEventType.VOICE_ASSISTANT_STT_END,
                    None,
                ):
                    return
                if not self._send_event(
                    gen,
                    turn_id,
                    VoiceAssistantEventType.VOICE_ASSISTANT_INTENT_START,
                    None,
                ):
                    return
                if not self._send_event(
                    gen,
                    turn_id,
                    VoiceAssistantEventType.VOICE_ASSISTANT_INTENT_END,
                    None,
                ):
                    return
                if not self._send_event(
                    gen,
                    turn_id,
                    VoiceAssistantEventType.VOICE_ASSISTANT_TTS_START,
                    None,
                ):
                    return
                if not self._send_event(
                    gen,
                    turn_id,
                    VoiceAssistantEventType.VOICE_ASSISTANT_TTS_END,
                    None,
                ):
                    return

            await self._play_response(gen, turn_id, response_pcm)

        except asyncio.CancelledError:
            raise
        except ServiceError as exc:
            stage = exc.stage or current_stage
            log_event(
                _LOGGER,
                logging.ERROR,
                "pipeline_error",
                stage=stage,
                generation=gen,
                error_type=type(exc).__name__,
                error_message=str(exc)[:200],
            )
            if self._is_active_turn(gen, turn_id):
                self._send_event(
                    gen,
                    turn_id,
                    VoiceAssistantEventType.VOICE_ASSISTANT_ERROR,
                    {"code": f"{stage}-failed", "message": f"{stage} stage failed"},
                )
                self._send_event(
                    gen,
                    turn_id,
                    VoiceAssistantEventType.VOICE_ASSISTANT_RUN_END,
                    None,
                )
        except Exception as exc:
            log_event(
                _LOGGER,
                logging.ERROR,
                "pipeline_unexpected_error",
                stage=current_stage,
                generation=gen,
                error_type=type(exc).__name__,
            )
            if self._is_active_turn(gen, turn_id):
                self._send_event(
                    gen,
                    turn_id,
                    VoiceAssistantEventType.VOICE_ASSISTANT_ERROR,
                    {"code": "pipeline-failed", "message": "voice pipeline failed"},
                )
                self._send_event(
                    gen,
                    turn_id,
                    VoiceAssistantEventType.VOICE_ASSISTANT_RUN_END,
                    None,
                )
        finally:
            if self._turn_task is asyncio.current_task():
                self._turn_task = None
            if gen == self._generation and turn_id == self._turn_id:
                self._state = SatelliteState.IDLE

    async def _invoke_pipeline(
        self,
        pcm: PCM,
        on_stage: StageCallback,
        on_audio: AudioCallback | None = None,
    ) -> PCM | None:
        if _supports_stage_callback(self._pipeline):
            kwargs: dict[str, Any] = {"on_stage": on_stage}
            if on_audio is not None and _supports_callback(self._pipeline, "on_audio"):
                kwargs["on_audio"] = on_audio
            return await self._pipeline.respond(pcm, **kwargs)
        return await self._pipeline.respond(pcm)

    async def _play_audio(self, gen: int, turn_id: int, response_pcm: PCM) -> int:
        """Play one PCM buffer on the device; returns the number of chunks sent."""
        if not isinstance(response_pcm, PCM):
            raise ServiceError("Playback audio must be a PCM instance", stage="tts")
        if response_pcm.rate != self._settings.output_sample_rate:
            try:
                response_pcm = resample_pcm(response_pcm, self._settings.output_sample_rate)
            except (TypeError, ValueError):
                raise ServiceError("Playback resampling failed", stage="tts") from None
        try:
            validate_pcm_duration(response_pcm, MAX_AUDIO_SECONDS)
        except (TypeError, ValueError):
            raise ServiceError("Playback audio exceeded maximum duration", stage="tts") from None

        if not self._is_active_turn(gen, turn_id):
            return 0

        self._state = SatelliteState.PLAYING
        audio = response_pcm.audio
        bytes_per_second = response_pcm.rate * response_pcm.frame_size
        chunk_count = 0
        deadline = self._monotonic() - PLAYBACK_PREFILL_SECONDS

        for offset in range(0, len(audio), PLAYBACK_CHUNK_BYTES):
            if not self._is_active_turn(gen, turn_id):
                return chunk_count
            chunk = audio[offset : offset + PLAYBACK_CHUNK_BYTES]
            if not self._send_audio_chunk(gen, turn_id, chunk):
                return chunk_count
            chunk_count += 1

            # Absolute schedule: each chunk is due at its own playback time.
            # Sleeping against a fixed deadline (instead of per-chunk elapsed
            # time) keeps the average rate exactly realtime, so the device
            # buffer neither starves (gaps) nor overflows (dropped audio).
            deadline += len(chunk) / bytes_per_second * PLAYBACK_PACE_MARGIN
            remaining = deadline - self._monotonic()
            if remaining > 0.0:
                await self._sleep(remaining)
        return chunk_count

    async def _play_response(self, gen: int, turn_id: int, response_pcm: PCM) -> None:
        if not self._is_active_turn(gen, turn_id):
            return
        if not self._send_event(
            gen,
            turn_id,
            VoiceAssistantEventType.VOICE_ASSISTANT_TTS_STREAM_START,
            None,
        ):
            return

        chunk_count = await self._play_audio(gen, turn_id, response_pcm)
        if not self._is_active_turn(gen, turn_id):
            return

        self._send_event(
            gen,
            turn_id,
            VoiceAssistantEventType.VOICE_ASSISTANT_TTS_STREAM_END,
            None,
        )
        self._send_event(
            gen,
            turn_id,
            VoiceAssistantEventType.VOICE_ASSISTANT_RUN_END,
            None,
        )
        log_event(
            _LOGGER,
            logging.INFO,
            "playback_completed",
            stage="playback",
            generation=gen,
            sample_rate=self._settings.output_sample_rate,
            chunk_count=chunk_count,
        )


__all__ = [
    "DEFAULT_BYTES_PER_SECOND",
    "DEFAULT_FRAME_SIZE",
    "JsonLogFormatter",
    "LOGGER_NAME",
    "PLAYBACK_CHUNK_BYTES",
    "PipelineProtocol",
    "REQUIRED_VOICE_FEATURES",
    "SatelliteService",
    "SatelliteState",
    "UnsupportedDeviceError",
    "VAD_FRAME_BYTES",
    "configure_logging",
    "log_event",
]
