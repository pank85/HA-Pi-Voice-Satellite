"""Async local Wyoming STT/TTS and Hermes OpenAI-compatible chat adapters."""

from __future__ import annotations

import asyncio
import io
import json
import math
import wave
from collections.abc import Callable
from urllib.parse import urlsplit, urlunsplit

import httpx
from wyoming.asr import Transcribe, Transcript
from wyoming.audio import AudioChunk, AudioStart, AudioStop
from wyoming.client import AsyncClient
from wyoming.error import Error as WyomingError
from wyoming.event import Event
from wyoming.tts import Synthesize, SynthesizeVoice

from .audio import (
    DEFAULT_CHANNELS,
    DEFAULT_SAMPLE_WIDTH,
    MAX_AUDIO_SECONDS,
    PCM,
    max_pcm_bytes,
    resample_pcm,
    validate_pcm_duration,
)
from .config import Settings

STT_CHUNK_BYTES = 4096
MAX_TEXT_CHARS = 16_384
MAX_CHAT_OUTPUT_CHARS = 32_768
MAX_HTTP_RESPONSE_BYTES = 1_048_576
MAX_TTS_RESPONSE_BYTES = 64_000_000
_MAX_TTS_EVENTS = 65_536
_MAX_EMPTY_AUDIO_CHUNKS = 64
_DISCONNECT_TIMEOUT_SECONDS = 2.0


class ServiceError(RuntimeError):
    """Sanitized service-layer error without credentials or raw upstream payloads."""

    def __init__(
        self,
        message: str,
        *,
        stage: str | None = None,
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.stage = stage
        self.status_code = status_code


def _validate_timeout(timeout: float) -> float:
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not math.isfinite(timeout)
        or timeout <= 0.0
    ):
        raise ValueError("request_timeout must be a finite positive number")
    return float(timeout)


def _is_valid_positive_int(value: object) -> bool:
    return not isinstance(value, bool) and isinstance(value, int) and value > 0


def _build_chat_completions_url(base_url: str) -> str:
    parts = urlsplit(base_url.strip())
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ServiceError("Invalid Hermes base URL", stage="hermes")
    if parts.username is not None or parts.password is not None:
        raise ServiceError("Hermes base URL must not contain embedded credentials", stage="hermes")
    if parts.query or parts.fragment:
        raise ServiceError("Hermes base URL must not contain query or fragment", stage="hermes")
    path = parts.path.rstrip("/")
    if not path.endswith("/chat/completions"):
        path = f"{path}/chat/completions"
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


async def _close_wyoming_client(client: AsyncClient) -> None:
    """Close a Wyoming client with a bounded timeout, preserving cancellation."""
    try:
        async with asyncio.timeout(_DISCONNECT_TIMEOUT_SECONDS):
            await client.disconnect()
    except (OSError, TimeoutError):
        pass


class WyomingSTT:
    """Wyoming speech-to-text client opening an isolated connection per turn."""

    def __init__(
        self,
        settings: Settings,
        *,
        client_factory: Callable[[str], AsyncClient] | None = None,
    ) -> None:
        _validate_timeout(settings.request_timeout)
        self._settings = settings
        self._client_factory = client_factory

    def _create_client(self) -> AsyncClient:
        factory = self._client_factory or AsyncClient.from_uri
        return factory(self._settings.stt_uri)

    async def transcribe(self, pcm: PCM) -> str:
        """Send raw PCM to Wyoming STT and return the transcribed text."""
        if not isinstance(pcm, PCM):
            raise TypeError("pcm must be a PCM instance")
        if not pcm.audio:
            raise ServiceError("STT input audio must not be empty", stage="stt")
        try:
            validate_pcm_duration(pcm, MAX_AUDIO_SECONDS)
        except ValueError:
            raise ServiceError("STT input audio exceeds maximum allowed duration", stage="stt") from None

        client = self._create_client()
        try:
            async with asyncio.timeout(self._settings.request_timeout):
                await client.connect()
                await client.write_event(Transcribe().event())
                await client.write_event(
                    AudioStart(
                        rate=pcm.rate,
                        width=pcm.width,
                        channels=pcm.channels,
                    ).event()
                )
                for offset in range(0, len(pcm.audio), STT_CHUNK_BYTES):
                    chunk = pcm.audio[offset : offset + STT_CHUNK_BYTES]
                    await client.write_event(
                        AudioChunk(
                            rate=pcm.rate,
                            width=pcm.width,
                            channels=pcm.channels,
                            audio=chunk,
                        ).event()
                    )
                await client.write_event(AudioStop().event())

                event = await client.read_event()
                return self._parse_transcript_event(event)
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            raise ServiceError("Wyoming STT request timed out", stage="stt") from None
        except ServiceError:
            raise
        except (OSError, ValueError, KeyError, TypeError, RuntimeError):
            raise ServiceError("Wyoming STT communication failed", stage="stt") from None
        finally:
            await _close_wyoming_client(client)

    @staticmethod
    def _parse_transcript_event(event: Event | None) -> str:
        if event is None:
            raise ServiceError("Wyoming STT connection closed before transcript", stage="stt")
        if WyomingError.is_type(event.type):
            raise ServiceError("Wyoming STT returned an error", stage="stt")
        if not Transcript.is_type(event.type):
            raise ServiceError("Wyoming STT returned an unexpected event", stage="stt")
        if not isinstance(event.data, dict):
            raise ServiceError("Wyoming STT returned a malformed transcript event", stage="stt")
        try:
            transcript = Transcript.from_event(event)
        except (KeyError, TypeError, ValueError):
            raise ServiceError("Wyoming STT returned a malformed transcript event", stage="stt") from None
        if not isinstance(transcript.text, str):
            raise ServiceError("Wyoming STT returned non-text transcript", stage="stt")
        text = transcript.text.strip()
        if len(text) > MAX_TEXT_CHARS:
            raise ServiceError("Wyoming STT transcript exceeded maximum allowed length", stage="stt")
        return text


class HermesChat:
    """Stateless OpenAI-compatible HTTP chat completions client for Hermes."""

    def __init__(
        self,
        settings: Settings,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        timeout = _validate_timeout(settings.request_timeout)
        self._settings = settings
        self._url = _build_chat_completions_url(settings.hermes_base_url)
        self._owns_client = http_client is None
        self._closed = False
        self._client = (
            http_client
            if http_client is not None
            else httpx.AsyncClient(
                timeout=httpx.Timeout(timeout),
                follow_redirects=False,
            )
        )

    async def aclose(self) -> None:
        """Close the internally owned HTTP client; caller-owned clients are untouched."""
        if self._owns_client and not self._closed:
            self._closed = True
            await self._client.aclose()

    async def __aenter__(self) -> HermesChat:
        return self

    async def __aexit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        await self.aclose()

    async def complete(self, text: str, *, system: str | None = None) -> str:
        """Send a user message to Hermes and return non-empty reply text.

        ``system`` prepends a system message for this request only (the
        satellite uses it to ask for short, speakable answers).
        """
        if not isinstance(text, str):
            raise TypeError("text must be a string")
        prompt = text.strip()
        if not prompt:
            raise ServiceError("Hermes prompt text must not be empty", stage="hermes")
        if len(prompt) > MAX_TEXT_CHARS:
            raise ServiceError("Hermes prompt text exceeds maximum allowed length", stage="hermes")
        if self._closed:
            raise ServiceError("Hermes HTTP client is closed", stage="hermes")

        headers = {
            "Authorization": f"Bearer {self._settings.hermes_api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if self._settings.hermes_session_id:
            # Continue the same Hermes session across turns (and across the UI).
            headers["X-Hermes-Session-Id"] = self._settings.hermes_session_id
        messages: list[dict[str, str]] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})
        payload = {
            "model": self._settings.hermes_model,
            "messages": messages,
            "stream": False,
        }

        try:
            async with asyncio.timeout(self._settings.request_timeout):
                async with self._client.stream(
                    "POST",
                    self._url,
                    headers=headers,
                    json=payload,
                    follow_redirects=False,
                    timeout=httpx.Timeout(self._settings.request_timeout),
                ) as response:
                    if response.status_code != 200:
                        raise ServiceError(
                            f"Hermes HTTP request failed with status {response.status_code}",
                            stage="hermes",
                            status_code=response.status_code,
                        )
                    raw_body = await self._read_bounded_body(response)
        except asyncio.CancelledError:
            raise
        except (TimeoutError, httpx.TimeoutException):
            raise ServiceError("Hermes HTTP request timed out", stage="hermes") from None
        except ServiceError:
            raise
        except httpx.HTTPError:
            raise ServiceError("Hermes HTTP request failed", stage="hermes") from None

        return self._parse_completion_body(raw_body)

    @staticmethod
    async def _read_bounded_body(response: httpx.Response) -> bytes:
        content_length = response.headers.get("content-length")
        if content_length is not None:
            try:
                declared_length = int(content_length)
            except ValueError:
                declared_length = -1
            if declared_length > MAX_HTTP_RESPONSE_BYTES:
                raise ServiceError("Hermes response exceeded maximum allowed size", stage="hermes")

        chunks: list[bytes] = []
        total_bytes = 0
        async for chunk in response.aiter_bytes():
            total_bytes += len(chunk)
            if total_bytes > MAX_HTTP_RESPONSE_BYTES:
                raise ServiceError("Hermes response exceeded maximum allowed size", stage="hermes")
            chunks.append(chunk)
        return b"".join(chunks)

    @staticmethod
    def _parse_completion_body(raw_body: bytes) -> str:
        try:
            decoded = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ServiceError("Hermes returned invalid JSON response", stage="hermes") from None

        if not isinstance(decoded, dict):
            raise ServiceError("Hermes returned malformed completion payload", stage="hermes")
        choices = decoded.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ServiceError("Hermes returned no completion choices", stage="hermes")
        first_choice = choices[0]
        if not isinstance(first_choice, dict):
            raise ServiceError("Hermes returned malformed completion choice", stage="hermes")
        message = first_choice.get("message")
        if not isinstance(message, dict):
            raise ServiceError("Hermes returned malformed completion message", stage="hermes")
        content = message.get("content")
        if not isinstance(content, str):
            raise ServiceError("Hermes returned non-textual completion content", stage="hermes")
        reply = content.strip()
        if not reply:
            raise ServiceError("Hermes returned empty completion content", stage="hermes")
        if len(reply) > MAX_CHAT_OUTPUT_CHARS:
            raise ServiceError("Hermes completion exceeded maximum allowed length", stage="hermes")
        return reply


class WyomingTTS:
    """Wyoming text-to-speech client opening an isolated connection per turn."""

    def __init__(
        self,
        settings: Settings,
        *,
        client_factory: Callable[[str], AsyncClient] | None = None,
    ) -> None:
        _validate_timeout(settings.request_timeout)
        if not _is_valid_positive_int(settings.output_sample_rate):
            raise ValueError("output_sample_rate must be a positive integer")
        self._settings = settings
        self._client_factory = client_factory

    def _create_client(self) -> AsyncClient:
        factory = self._client_factory or AsyncClient.from_uri
        return factory(self._settings.tts_uri)

    async def synthesize(self, text: str) -> PCM:
        """Synthesize text via Wyoming TTS and resample raw PCM to configured output rate."""
        raw_pcm = await self.synthesize_raw(text)
        try:
            resampled = resample_pcm(raw_pcm, self._settings.output_sample_rate)
            validate_pcm_duration(resampled, MAX_AUDIO_SECONDS)
        except (TypeError, ValueError):
            raise ServiceError("Wyoming TTS audio resampling failed", stage="tts") from None
        return resampled

    async def synthesize_raw(self, text: str, *, voice: str | None = None) -> PCM:
        """Synthesize text via Wyoming TTS and return the native-rate PCM."""
        if not isinstance(text, str):
            raise TypeError("text must be a string")
        spoken = text.strip()
        if not spoken:
            raise ServiceError("TTS input text must not be empty", stage="tts")
        if len(spoken) > MAX_TEXT_CHARS:
            raise ServiceError("TTS input text exceeds maximum allowed length", stage="tts")

        client = self._create_client()
        try:
            async with asyncio.timeout(self._settings.request_timeout):
                await client.connect()
                await client.write_event(
                    Synthesize(
                        text=spoken,
                        voice=SynthesizeVoice(name=voice or self._settings.tts_voice),
                    ).event()
                )
                return await self._consume_audio_stream(client)
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            raise ServiceError("Wyoming TTS request timed out", stage="tts") from None
        except ServiceError:
            raise
        except (OSError, ValueError, KeyError, TypeError, RuntimeError):
            raise ServiceError("Wyoming TTS communication failed", stage="tts") from None
        finally:
            await _close_wyoming_client(client)

    async def _consume_audio_stream(self, client: AsyncClient) -> PCM:
        first_event = await client.read_event()
        if first_event is None:
            raise ServiceError("Wyoming TTS connection closed before audio-start", stage="tts")
        if WyomingError.is_type(first_event.type):
            raise ServiceError("Wyoming TTS returned an error", stage="tts")
        if not AudioStart.is_type(first_event.type):
            raise ServiceError("Wyoming TTS returned unexpected event before audio-start", stage="tts")
        if not isinstance(first_event.data, dict):
            raise ServiceError("Wyoming TTS returned malformed audio-start event", stage="tts")

        try:
            start = AudioStart.from_event(first_event)
        except (KeyError, TypeError, ValueError):
            raise ServiceError("Wyoming TTS returned malformed audio-start event", stage="tts") from None

        if (
            not _is_valid_positive_int(start.rate)
            or isinstance(start.width, bool)
            or start.width != DEFAULT_SAMPLE_WIDTH
            or isinstance(start.channels, bool)
            or start.channels != DEFAULT_CHANNELS
        ):
            raise ServiceError("Wyoming TTS returned unsupported audio format", stage="tts")

        max_bytes = max_pcm_bytes(
            start.rate,
            MAX_AUDIO_SECONDS,
            width=start.width,
            channels=start.channels,
        )

        chunks: list[bytes] = []
        total_bytes = 0
        event_count = 0
        empty_chunks = 0

        while True:
            event = await client.read_event()
            if event is None:
                raise ServiceError("Wyoming TTS connection closed before audio-stop", stage="tts")
            if WyomingError.is_type(event.type):
                raise ServiceError("Wyoming TTS returned an error", stage="tts")
            if AudioStop.is_type(event.type):
                break
            if not AudioChunk.is_type(event.type):
                raise ServiceError("Wyoming TTS returned unexpected event during audio stream", stage="tts")
            if not isinstance(event.data, dict):
                raise ServiceError("Wyoming TTS returned malformed audio-chunk event", stage="tts")

            event_count += 1
            if event_count > _MAX_TTS_EVENTS:
                raise ServiceError("Wyoming TTS exceeded maximum audio chunk count", stage="tts")

            try:
                chunk = AudioChunk.from_event(event)
            except (KeyError, TypeError, ValueError):
                raise ServiceError("Wyoming TTS returned malformed audio-chunk event", stage="tts") from None

            if (
                isinstance(chunk.rate, bool)
                or isinstance(chunk.width, bool)
                or isinstance(chunk.channels, bool)
                or chunk.rate != start.rate
                or chunk.width != start.width
                or chunk.channels != start.channels
            ):
                raise ServiceError("Wyoming TTS chunk metadata did not match audio-start", stage="tts")

            if not isinstance(chunk.audio, bytes):
                raise ServiceError("Wyoming TTS returned non-bytes audio chunk", stage="tts")

            if not chunk.audio:
                empty_chunks += 1
                if empty_chunks > _MAX_EMPTY_AUDIO_CHUNKS:
                    raise ServiceError("Wyoming TTS returned too many empty audio chunks", stage="tts")
                continue

            total_bytes += len(chunk.audio)
            if total_bytes > max_bytes:
                raise ServiceError("Wyoming TTS audio exceeded maximum allowed duration", stage="tts")
            chunks.append(chunk.audio)

        raw_audio = b"".join(chunks)
        if not raw_audio:
            raise ServiceError("Wyoming TTS returned no audio", stage="tts")

        try:
            return PCM(
                audio=raw_audio,
                rate=start.rate,
                width=start.width,
                channels=start.channels,
            )
        except (TypeError, ValueError):
            raise ServiceError("Wyoming TTS returned invalid raw PCM audio", stage="tts") from None


def _build_audio_url(base_url: str, endpoint: str) -> str:
    """Build an OpenAI-compatible audio endpoint URL (e.g. LiteLLM)."""
    parts = urlsplit(base_url.strip())
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ServiceError("Invalid LiteLLM audio base URL", stage="litellm")
    if parts.username is not None or parts.password is not None:
        raise ServiceError("LiteLLM audio base URL must not contain embedded credentials", stage="litellm")
    if parts.query or parts.fragment:
        raise ServiceError("LiteLLM audio base URL must not contain query or fragment", stage="litellm")
    path = parts.path.rstrip("/")
    if not path.endswith(endpoint):
        path = f"{path}{endpoint}"
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def _encode_wav(pcm: PCM) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(pcm.channels)
        wav.setsampwidth(pcm.width)
        wav.setframerate(pcm.rate)
        wav.writeframes(pcm.audio)
    return buffer.getvalue()


def _decode_wav(data: bytes) -> PCM:
    try:
        with wave.open(io.BytesIO(data), "rb") as wav:
            channels = wav.getnchannels()
            width = wav.getsampwidth()
            rate = wav.getframerate()
            frames = wav.readframes(wav.getnframes())
    except (wave.Error, EOFError):
        raise ServiceError("LiteLLM TTS returned invalid WAV audio", stage="tts") from None
    if width != DEFAULT_SAMPLE_WIDTH:
        raise ServiceError("LiteLLM TTS returned unsupported sample width", stage="tts")
    if not frames:
        raise ServiceError("LiteLLM TTS returned no audio", stage="tts")
    try:
        return PCM(audio=frames, rate=rate, width=width, channels=channels)
    except (TypeError, ValueError):
        raise ServiceError("LiteLLM TTS returned invalid raw PCM audio", stage="tts") from None


class LiteLLMSTT:
    """OpenAI-compatible /audio/transcriptions client (LiteLLM and similar)."""

    def __init__(
        self,
        settings: Settings,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        timeout = _validate_timeout(settings.request_timeout)
        self._settings = settings
        self._url = _build_audio_url(settings.stt_uri, "/audio/transcriptions")
        self._owns_client = http_client is None
        self._closed = False
        self._client = (
            http_client
            if http_client is not None
            else httpx.AsyncClient(timeout=httpx.Timeout(timeout), follow_redirects=False)
        )

    async def aclose(self) -> None:
        if self._owns_client and not self._closed:
            self._closed = True
            await self._client.aclose()

    async def transcribe(self, pcm: PCM) -> str:
        """Send PCM audio (as WAV) to the HTTP STT endpoint and return text."""
        if not isinstance(pcm, PCM):
            raise TypeError("pcm must be a PCM instance")
        if not pcm.audio:
            raise ServiceError("STT input audio must not be empty", stage="stt")
        try:
            validate_pcm_duration(pcm, MAX_AUDIO_SECONDS)
        except ValueError:
            raise ServiceError("STT input audio exceeds maximum allowed duration", stage="stt") from None
        if self._closed:
            raise ServiceError("LiteLLM STT HTTP client is closed", stage="stt")

        headers = {}
        if self._settings.litellm_api_key:
            headers["Authorization"] = f"Bearer {self._settings.litellm_api_key}"
        data = {
            "model": self._settings.stt_model,
            "response_format": "json",
        }
        if self._settings.stt_language not in ("", "auto"):
            data["language"] = self._settings.stt_language
        files = {"file": ("audio.wav", _encode_wav(pcm), "audio/wav")}

        try:
            async with asyncio.timeout(self._settings.request_timeout):
                response = await self._client.post(
                    self._url,
                    headers=headers,
                    data=data,
                    files=files,
                    follow_redirects=False,
                    timeout=httpx.Timeout(self._settings.request_timeout),
                )
        except asyncio.CancelledError:
            raise
        except (TimeoutError, httpx.TimeoutException):
            raise ServiceError("LiteLLM STT request timed out", stage="stt") from None
        except httpx.HTTPError:
            raise ServiceError("LiteLLM STT request failed", stage="stt") from None

        if response.status_code != 200:
            raise ServiceError(
                f"LiteLLM STT request failed with status {response.status_code}",
                stage="stt",
                status_code=response.status_code,
            )
        raw_body = response.content
        if len(raw_body) > MAX_HTTP_RESPONSE_BYTES:
            raise ServiceError("LiteLLM STT response exceeded maximum allowed size", stage="stt")
        return self._parse_transcription_body(raw_body)

    @staticmethod
    def _parse_transcription_body(raw_body: bytes) -> str:
        try:
            decoded = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ServiceError("LiteLLM STT returned invalid JSON response", stage="stt") from None
        if not isinstance(decoded, dict):
            raise ServiceError("LiteLLM STT returned malformed payload", stage="stt")
        text = decoded.get("text")
        if not isinstance(text, str):
            raise ServiceError("LiteLLM STT returned non-text transcript", stage="stt")
        text = text.strip()
        if len(text) > MAX_TEXT_CHARS:
            raise ServiceError("LiteLLM STT transcript exceeded maximum allowed length", stage="stt")
        return text


class LiteLLMTTS:
    """OpenAI-compatible /audio/speech client (LiteLLM and similar)."""

    def __init__(
        self,
        settings: Settings,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        timeout = _validate_timeout(settings.request_timeout)
        self._settings = settings
        self._url = _build_audio_url(settings.tts_uri, "/audio/speech")
        self._owns_client = http_client is None
        self._closed = False
        self._client = (
            http_client
            if http_client is not None
            else httpx.AsyncClient(timeout=httpx.Timeout(timeout), follow_redirects=False)
        )

    async def aclose(self) -> None:
        if self._owns_client and not self._closed:
            self._closed = True
            await self._client.aclose()

    async def synthesize(self, text: str) -> PCM:
        """Send text to the HTTP TTS endpoint and decode the WAV reply into PCM."""
        if not isinstance(text, str):
            raise TypeError("text must be a string")
        phrase = text.strip()
        if not phrase:
            raise ServiceError("TTS input text must not be empty", stage="tts")
        if len(phrase) > MAX_TEXT_CHARS:
            raise ServiceError("TTS input text exceeds maximum allowed length", stage="tts")
        if self._closed:
            raise ServiceError("LiteLLM TTS HTTP client is closed", stage="tts")

        headers = {"Content-Type": "application/json", "Accept": "audio/wav"}
        if self._settings.litellm_api_key:
            headers["Authorization"] = f"Bearer {self._settings.litellm_api_key}"
        payload = {
            "model": self._settings.tts_model,
            "input": phrase,
            "voice": self._settings.tts_voice,
            "response_format": "wav",
        }

        try:
            async with asyncio.timeout(self._settings.request_timeout):
                response = await self._client.post(
                    self._url,
                    headers=headers,
                    json=payload,
                    follow_redirects=False,
                    timeout=httpx.Timeout(self._settings.request_timeout),
                )
        except asyncio.CancelledError:
            raise
        except (TimeoutError, httpx.TimeoutException):
            raise ServiceError("LiteLLM TTS request timed out", stage="tts") from None
        except httpx.HTTPError:
            raise ServiceError("LiteLLM TTS request failed", stage="tts") from None

        if response.status_code != 200:
            raise ServiceError(
                f"LiteLLM TTS request failed with status {response.status_code}",
                stage="tts",
                status_code=response.status_code,
            )
        audio_bytes = response.content
        # TTS audio is capped by duration after decoding, not by the generic
        # response-size limit: 120 s of PCM easily exceeds 1 MB.
        if len(audio_bytes) > MAX_TTS_RESPONSE_BYTES:
            raise ServiceError("LiteLLM TTS response exceeded maximum allowed size", stage="tts")
        pcm = _decode_wav(audio_bytes)
        max_bytes = max_pcm_bytes(pcm.rate, MAX_AUDIO_SECONDS, width=pcm.width, channels=pcm.channels)
        if len(pcm.audio) > max_bytes:
            raise ServiceError("LiteLLM TTS audio exceeded maximum allowed duration", stage="tts")
        return pcm


__all__ = [
    "HermesChat",
    "LiteLLMSTT",
    "LiteLLMTTS",
    "MAX_CHAT_OUTPUT_CHARS",
    "MAX_HTTP_RESPONSE_BYTES",
    "MAX_TEXT_CHARS",
    "STT_CHUNK_BYTES",
    "ServiceError",
    "WyomingSTT",
    "WyomingTTS",
]
