"""Entrypoint for the local STT image: restrict language detection to a candidate set.

The satellite sends ``allowed_languages`` as an extra field on the Wyoming
``Transcribe`` event when its STT endpoint is this local Whisper. Detection then
picks the best language among those codes instead of all ~100 Whisper languages,
which keeps short Greek/English commands from being misdetected as some
unrelated language.

Without the field the server behaves exactly like the upstream
``wyoming-faster-whisper`` entrypoint.
"""

from __future__ import annotations

import contextvars
import logging
from collections.abc import Sequence
from typing import Any

_LOGGER = logging.getLogger(__name__)

_allowed_languages: contextvars.ContextVar[tuple[str, ...]] = contextvars.ContextVar(
    "allowed_languages", default=()
)
_cached_encoder_output: contextvars.ContextVar[Any] = contextvars.ContextVar(
    "cached_encoder_output", default=None
)


def select_language(
    probabilities: dict[str, float] | Sequence[tuple[str, float]], allowed: Sequence[str]
) -> str:
    """Return the most probable allowed language, preferring earlier entries on ties.

    Whisper probabilities are keyed by base code (``en``) and may arrive as a
    dict or as a list of pairs, while an allowed entry may carry a region
    (``en-gb``); the entry's base code is what is compared and returned.
    """
    scores = (
        dict(probabilities)
        if not isinstance(probabilities, dict)
        else probabilities
    )
    best = allowed[0].split("-", 1)[0]
    best_probability = -1.0
    for code in allowed:
        base = code.split("-", 1)[0]
        probability = float(scores.get(base, 0.0))
        if probability > best_probability:
            best, best_probability = base, probability
    return best


def _detect_with_encoder_reuse(model: Any, wav_path: Any) -> tuple[Any, Any]:
    """Encode the first window once, detect language probabilities, and return both."""
    from faster_whisper.audio import decode_audio, pad_or_trim

    sampling_rate = model.feature_extractor.sampling_rate
    audio = decode_audio(str(wav_path), sampling_rate=sampling_rate)
    features = model.feature_extractor(audio)
    content_frames = max(0, features.shape[-1] - 1)
    segment_size = min(model.feature_extractor.nb_max_frames, content_frames)
    segment = pad_or_trim(features[:, :segment_size])
    encoder_output = model.encode(segment)
    results = model.model.detect_language(encoder_output)[0]
    probabilities = [(token[2:-2], prob) for token, prob in results]
    return probabilities, encoder_output


def _detect_probabilities(model: Any, wav_path: Any, *, reuse_encoder: bool = True) -> tuple[Any, Any]:
    """Return (probabilities, reusable_encoder_output) for a WAV file, or (None, None)."""
    try:
        can_reuse = (
            reuse_encoder
            and hasattr(model, "feature_extractor")
            and hasattr(model, "encode")
            and hasattr(getattr(model, "model", None), "detect_language")
        )
        if can_reuse:
            return _detect_with_encoder_reuse(model, wav_path)

        from faster_whisper.audio import decode_audio

        audio = decode_audio(str(wav_path), sampling_rate=16000)
        _language, _probability, probabilities = model.detect_language(audio)
        return probabilities, None
    except Exception:  # noqa: BLE001 - detection must never fail the turn
        _LOGGER.warning("Language detection failed", exc_info=True)
        return None, None


def install() -> None:
    """Patch the Wyoming faster-whisper server in place."""
    import faster_whisper
    from wyoming.asr import Transcribe
    from wyoming_faster_whisper import dispatch_handler, faster_whisper_handler

    whisper_model_cls = getattr(faster_whisper, "WhisperModel", None)
    if whisper_model_cls is not None and hasattr(whisper_model_cls, "encode"):
        original_encode = whisper_model_cls.encode

        def encode(self: Any, features: Any) -> Any:
            cached = _cached_encoder_output.get()
            if cached is not None:
                _cached_encoder_output.set(None)
                return cached
            return original_encode(self, features)

        whisper_model_cls.encode = encode

    original_handle_event = dispatch_handler.DispatchEventHandler.handle_event

    async def handle_event(self: Any, event: Any) -> Any:
        if Transcribe.is_type(event.type) and isinstance(event.data, dict):
            raw = event.data.get("allowed_languages")
            codes = (
                tuple(code.strip().lower() for code in raw if isinstance(code, str) and code.strip())
                if isinstance(raw, list)
                else ()
            )
            if codes:
                _allowed_languages.set(codes)
        return await original_handle_event(self, event)

    dispatch_handler.DispatchEventHandler.handle_event = handle_event

    original_transcribe = faster_whisper_handler.FasterWhisperTranscriber.transcribe

    def transcribe(
        self: Any,
        wav_path: Any,
        language: str | None,
        beam_size: int = 5,
        initial_prompt: str | None = None,
    ) -> str:
        allowed = _allowed_languages.get()
        encoder_output = None
        if allowed:
            reuse_encoder = not getattr(self, "vad_filter", False)
            probabilities, encoder_output = _detect_probabilities(
                self.model, wav_path, reuse_encoder=reuse_encoder
            )
            if probabilities:
                language = select_language(probabilities, allowed)
            else:
                language = (language or allowed[0]).split("-", 1)[0]
            _LOGGER.info("Restricted language detection picked %s from %s", language, list(allowed))
        if encoder_output is not None:
            _cached_encoder_output.set(encoder_output)
        try:
            return original_transcribe(self, wav_path, language, beam_size, initial_prompt)
        finally:
            _cached_encoder_output.set(None)

    faster_whisper_handler.FasterWhisperTranscriber.transcribe = transcribe


def run() -> None:
    install()
    from wyoming_faster_whisper.__main__ import run as server_run

    server_run()


if __name__ == "__main__":
    run()
