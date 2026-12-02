"""Unit tests for raw PCM validation, resampling, and frame helpers."""

from __future__ import annotations

import math
import struct

import pytest

from hermes_voice_satellite.audio import (
    MAX_AUDIO_SECONDS,
    PCM,
    align_pcm_bytes,
    max_pcm_bytes,
    pcm_rms,
    resample_pcm,
    validate_pcm_duration,
)


def _sine_pcm(rate: int, duration: float, *, freq: float = 440.0, amp: int = 12000) -> PCM:
    num_frames = int(round(rate * duration))
    samples = [
        int(amp * math.sin(2.0 * math.pi * freq * i / rate))
        for i in range(num_frames)
    ]
    return PCM(audio=struct.pack(f"<{num_frames}h", *samples), rate=rate)


def test_pcm_valid_and_frozen() -> None:
    raw = struct.pack("<4h", 0, 100, -100, 32767)
    pcm = PCM(audio=raw, rate=16000)
    assert pcm.audio == raw
    assert pcm.rate == 16000
    assert pcm.width == 2
    assert pcm.channels == 1
    assert pcm.frame_size == 2
    assert pcm.num_frames == 4
    assert pcm.duration_seconds == pytest.approx(4 / 16000)

    with pytest.raises(AttributeError):
        pcm.rate = 22050  # type: ignore[misc]


def test_pcm_empty_audio_allowed() -> None:
    pcm = PCM(audio=b"", rate=16000)
    assert pcm.num_frames == 0
    assert pcm.duration_seconds == 0.0


def test_pcm_rejects_non_bytes_audio() -> None:
    with pytest.raises(TypeError, match="bytes"):
        PCM(audio=bytearray(4), rate=16000)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="bytes"):
        PCM(audio="abcd", rate=16000)  # type: ignore[arg-type]


def test_pcm_rejects_wav_header() -> None:
    wav_header = b"RIFF\x24\x00\x00\x00WAVEfmt "
    with pytest.raises(ValueError, match="WAV"):
        PCM(audio=wav_header, rate=16000)


def test_pcm_rejects_odd_byte_length() -> None:
    with pytest.raises(ValueError, match="frame size"):
        PCM(audio=b"\x00\x01\x02", rate=16000)


@pytest.mark.parametrize("bad_rate", [0, -16000, True, False, 16000.0])
def test_pcm_rejects_invalid_rate(bad_rate: object) -> None:
    with pytest.raises(ValueError, match="rate"):
        PCM(audio=b"\x00\x00", rate=bad_rate)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_width", [0, 1, 3, 4, True])
def test_pcm_rejects_non_16bit_width(bad_width: object) -> None:
    with pytest.raises(ValueError, match="16-bit"):
        PCM(audio=b"\x00\x00\x00\x00", rate=16000, width=bad_width)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_channels", [0, 2, -1, True])
def test_pcm_rejects_non_mono_channels(bad_channels: object) -> None:
    with pytest.raises(ValueError, match="mono"):
        PCM(audio=b"\x00\x00\x00\x00", rate=16000, channels=bad_channels)  # type: ignore[arg-type]


def test_resample_identity_preserves_exact_pcm() -> None:
    pcm = _sine_pcm(16000, 0.25)
    out = resample_pcm(pcm, 16000)
    assert out is pcm
    assert out.audio == pcm.audio
    assert out.rate == 16000


@pytest.mark.parametrize("duration", [0.1, 0.5, 1.0, 2.35])
def test_resample_piper_22050_to_16000_preserves_duration_and_frames(duration: float) -> None:
    source = _sine_pcm(22050, duration)
    resampled = resample_pcm(source, 16000)

    assert resampled.rate == 16000
    assert resampled.width == 2
    assert resampled.channels == 1
    assert len(resampled.audio) % resampled.frame_size == 0
    assert resampled.duration_seconds == pytest.approx(source.duration_seconds, abs=2 / 16000)
    assert pcm_rms(resampled.audio) == pytest.approx(pcm_rms(source.audio), rel=0.05)


@pytest.mark.parametrize("src_rate,dst_rate", [(8000, 16000), (24000, 16000), (44100, 16000)])
def test_resample_other_rates_preserve_duration(src_rate: int, dst_rate: int) -> None:
    source = _sine_pcm(src_rate, 0.5)
    resampled = resample_pcm(source, dst_rate)
    assert resampled.rate == dst_rate
    assert len(resampled.audio) % 2 == 0
    assert resampled.duration_seconds == pytest.approx(source.duration_seconds, abs=2 / dst_rate)


def test_resample_empty_pcm() -> None:
    empty = PCM(audio=b"", rate=22050)
    out = resample_pcm(empty, 16000)
    assert out == PCM(audio=b"", rate=16000)


def test_resample_invalid_arguments() -> None:
    pcm = PCM(audio=b"\x00\x00", rate=22050)
    with pytest.raises(TypeError, match="PCM"):
        resample_pcm(b"\x00\x00", 16000)  # type: ignore[arg-type]
    for bad_rate in (0, -1, True, 16000.0):
        with pytest.raises(ValueError, match="target_rate"):
            resample_pcm(pcm, bad_rate)  # type: ignore[arg-type]


def test_max_pcm_bytes_and_duration_validation() -> None:
    assert max_pcm_bytes(16000, MAX_AUDIO_SECONDS) == 16000 * 120 * 2
    assert max_pcm_bytes(22050, MAX_AUDIO_SECONDS) == 22050 * 120 * 2

    at_limit = PCM(audio=b"\x00\x00" * 1600, rate=16000)
    validate_pcm_duration(at_limit, max_seconds=0.1)

    over_limit = PCM(audio=b"\x00\x00" * 1601, rate=16000)
    with pytest.raises(ValueError, match="maximum duration"):
        validate_pcm_duration(over_limit, max_seconds=0.1)

    for bad_seconds in (0, -1.0, float("inf"), float("nan"), True):
        with pytest.raises(ValueError, match="max_seconds"):
            max_pcm_bytes(16000, bad_seconds)  # type: ignore[arg-type]


def test_pcm_rms_and_odd_byte_alignment() -> None:
    assert pcm_rms(b"") == 0
    assert pcm_rms(b"\x00\x00" * 16) == 0
    square = struct.pack("<8h", 1000, -1000, 1000, -1000, 1000, -1000, 1000, -1000)
    assert pcm_rms(square) == 1000

    with pytest.raises(ValueError, match="multiple"):
        pcm_rms(b"\x01\x02\x03")

    full = struct.pack("<5h", 10, -20, 30, -40, 50)
    chunks = [full[:1], full[1:4], full[4:7], full[7:10]]
    rem = b""
    out_parts: list[bytes] = []
    for chunk in chunks:
        aligned, rem = align_pcm_bytes(chunk, rem)
        assert len(aligned) % 2 == 0
        out_parts.append(aligned)
    assert rem == b""
    assert b"".join(out_parts) == full
