"""Raw PCM audio representation, validation, resampling, and frame helpers."""

from __future__ import annotations

import math
import warnings
from dataclasses import dataclass

with warnings.catch_warnings():
    warnings.simplefilter("ignore", DeprecationWarning)
    import audioop

DEFAULT_SAMPLE_RATE = 16000
DEFAULT_SAMPLE_WIDTH = 2
DEFAULT_CHANNELS = 1
MAX_AUDIO_SECONDS = 120.0


def _validate_positive_int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _validate_pcm_format(rate: object, width: object, channels: object) -> tuple[int, int, int]:
    valid_rate = _validate_positive_int(rate, "rate")
    if isinstance(width, bool) or not isinstance(width, int) or width != DEFAULT_SAMPLE_WIDTH:
        raise ValueError("Only 16-bit (width=2) signed little-endian PCM is supported")
    if isinstance(channels, bool) or not isinstance(channels, int) or channels != DEFAULT_CHANNELS:
        raise ValueError("Only mono (channels=1) PCM is supported")
    return valid_rate, width, channels


def _has_wav_header(data: bytes) -> bool:
    return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE"


@dataclass(frozen=True, slots=True)
class PCM:
    """Immutable raw 16-bit signed little-endian mono PCM audio container."""

    audio: bytes
    rate: int
    width: int = DEFAULT_SAMPLE_WIDTH
    channels: int = DEFAULT_CHANNELS

    def __post_init__(self) -> None:
        if not isinstance(self.audio, bytes):
            raise TypeError("audio must be bytes")
        _validate_pcm_format(self.rate, self.width, self.channels)
        if _has_wav_header(self.audio):
            raise ValueError("PCM audio must contain raw samples, not a WAV header")
        frame_size = self.width * self.channels
        if len(self.audio) % frame_size != 0:
            raise ValueError(
                f"PCM audio byte length ({len(self.audio)}) must be a multiple of frame size ({frame_size})"
            )

    @property
    def frame_size(self) -> int:
        """Bytes per audio frame."""
        return self.width * self.channels

    @property
    def num_frames(self) -> int:
        """Total number of complete audio frames."""
        return len(self.audio) // self.frame_size

    @property
    def duration_seconds(self) -> float:
        """Audio duration in seconds."""
        return self.num_frames / self.rate


def max_pcm_bytes(
    rate: int,
    max_seconds: float = MAX_AUDIO_SECONDS,
    *,
    width: int = DEFAULT_SAMPLE_WIDTH,
    channels: int = DEFAULT_CHANNELS,
) -> int:
    """Return the maximum byte length for PCM audio of the given duration bound."""
    valid_rate, valid_width, valid_channels = _validate_pcm_format(rate, width, channels)
    if (
        isinstance(max_seconds, bool)
        or not isinstance(max_seconds, (int, float))
        or not math.isfinite(max_seconds)
        or max_seconds <= 0.0
    ):
        raise ValueError("max_seconds must be a finite positive number")
    max_frames = int(math.floor(valid_rate * max_seconds))
    return max_frames * valid_width * valid_channels


def validate_pcm_duration(pcm: PCM, max_seconds: float = MAX_AUDIO_SECONDS) -> None:
    """Ensure PCM audio does not exceed the configured maximum duration."""
    if not isinstance(pcm, PCM):
        raise TypeError("pcm must be a PCM instance")
    limit = max_pcm_bytes(pcm.rate, max_seconds, width=pcm.width, channels=pcm.channels)
    if len(pcm.audio) > limit:
        raise ValueError(
            f"PCM audio exceeds maximum duration of {max_seconds:g}s"
        )


def resample_pcm(pcm: PCM, target_rate: int) -> PCM:
    """Resample 16-bit mono PCM to target_rate using audioop.ratecv."""
    if not isinstance(pcm, PCM):
        raise TypeError("pcm must be a PCM instance")
    valid_target = _validate_positive_int(target_rate, "target_rate")
    if pcm.rate == valid_target:
        return pcm
    if not pcm.audio:
        return PCM(audio=b"", rate=valid_target, width=pcm.width, channels=pcm.channels)
    converted, _state = audioop.ratecv(
        pcm.audio,
        pcm.width,
        pcm.channels,
        pcm.rate,
        valid_target,
        None,
    )
    return PCM(audio=converted, rate=valid_target, width=pcm.width, channels=pcm.channels)


def pcm_rms(audio: bytes, *, width: int = DEFAULT_SAMPLE_WIDTH) -> int:
    """Return deterministic RMS energy of raw 16-bit PCM frames."""
    if not isinstance(audio, bytes):
        raise TypeError("audio must be bytes")
    if isinstance(width, bool) or not isinstance(width, int) or width != DEFAULT_SAMPLE_WIDTH:
        raise ValueError("Only 16-bit (width=2) PCM is supported")
    if len(audio) % width != 0:
        raise ValueError("PCM audio byte length must be a multiple of sample width")
    if not audio:
        return 0
    return int(audioop.rms(audio, width))


def align_pcm_bytes(
    chunk: bytes,
    remainder: bytes = b"",
    *,
    frame_size: int = DEFAULT_SAMPLE_WIDTH * DEFAULT_CHANNELS,
) -> tuple[bytes, bytes]:
    """Combine buffered trailing bytes with chunk and return (whole_frames, new_remainder)."""
    if not isinstance(chunk, bytes) or not isinstance(remainder, bytes):
        raise TypeError("chunk and remainder must be bytes")
    valid_frame_size = _validate_positive_int(frame_size, "frame_size")
    if not remainder:
        data = chunk
    elif not chunk:
        data = remainder
    else:
        data = remainder + chunk
    usable = len(data) - (len(data) % valid_frame_size)
    return data[:usable], data[usable:]


__all__ = [
    "DEFAULT_CHANNELS",
    "DEFAULT_SAMPLE_RATE",
    "DEFAULT_SAMPLE_WIDTH",
    "MAX_AUDIO_SECONDS",
    "PCM",
    "align_pcm_bytes",
    "max_pcm_bytes",
    "pcm_rms",
    "resample_pcm",
    "validate_pcm_duration",
]
