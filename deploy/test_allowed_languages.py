"""Tests for the local STT entrypoint that restricts language detection."""

from __future__ import annotations

import asyncio
import sys
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "faster-whisper"))

import allowed_languages as al  # noqa: E402


class FakeTranscribe:
    TYPE = "transcribe"

    def __init__(self, data: dict | None = None) -> None:
        self.data = data or {}

    @classmethod
    def is_type(cls, event_type: str) -> bool:
        return event_type == cls.TYPE


class FakeEvent:
    def __init__(self, event_type: str, data: dict | None = None) -> None:
        self.type = event_type
        self.data = data or {}


class FakeHandler:
    def __init__(self) -> None:
        self._language: str | None = "el"
        self.seen: list[FakeEvent] = []

    async def handle_event(self, event: FakeEvent) -> bool:
        self.seen.append(event)
        if FakeTranscribe.is_type(event.type):
            self._language = event.data.get("language") or "el"
        return True


class FakeModel:
    def __init__(self, probabilities: dict[str, float] | None, *, fail: bool = False) -> None:
        self.probabilities = probabilities
        self.fail = fail

    def detect_language(self, wav_path: str):
        if self.fail:
            raise RuntimeError("detection failed")
        return ("xx", 0.5, self.probabilities)


class FakeTranscriber:
    def __init__(self, probabilities: dict[str, float] | None = None, *, fail: bool = False) -> None:
        self.model = FakeModel(probabilities, fail=fail)
        self.calls: list[str | None] = []

    def transcribe(self, wav_path, language, beam_size=5, initial_prompt=None) -> str:
        self.calls.append(language)
        return "ok"


def _install_fakes() -> None:
    wyoming = types.ModuleType("wyoming")
    asr = types.ModuleType("wyoming.asr")
    asr.Transcribe = FakeTranscribe  # type: ignore[attr-defined]
    wyoming.asr = asr  # type: ignore[attr-defined]
    sys.modules["wyoming"] = wyoming
    sys.modules["wyoming.asr"] = asr

    package = types.ModuleType("wyoming_faster_whisper")
    dispatch = types.ModuleType("wyoming_faster_whisper.dispatch_handler")
    dispatch.DispatchEventHandler = FakeHandler  # type: ignore[attr-defined]
    handler = types.ModuleType("wyoming_faster_whisper.faster_whisper_handler")
    handler.FasterWhisperTranscriber = FakeTranscriber  # type: ignore[attr-defined]
    package.dispatch_handler = dispatch  # type: ignore[attr-defined]
    package.faster_whisper_handler = handler  # type: ignore[attr-defined]
    sys.modules["wyoming_faster_whisper"] = package
    sys.modules["wyoming_faster_whisper.dispatch_handler"] = dispatch
    sys.modules["wyoming_faster_whisper.faster_whisper_handler"] = handler

    faster_whisper = types.ModuleType("faster_whisper")
    faster_audio = types.ModuleType("faster_whisper.audio")
    faster_audio.decode_audio = lambda path, sampling_rate=16000: path  # type: ignore[attr-defined]
    faster_whisper.audio = faster_audio  # type: ignore[attr-defined]
    sys.modules["faster_whisper"] = faster_whisper
    sys.modules["faster_whisper.audio"] = faster_audio

    al.install()


def setUpModule() -> None:
    _install_fakes()


class SelectLanguageTest(unittest.TestCase):
    def test_picks_most_probable_allowed_base_code(self) -> None:
        probabilities = {"el": 0.2, "en": 0.7, "de": 0.1}
        self.assertEqual(al.select_language(probabilities, ("el", "en")), "en")

    def test_region_codes_compare_on_base_code(self) -> None:
        self.assertEqual(al.select_language({"en": 0.9, "el": 0.1}, ("el", "en-gb")), "en")

    def test_preference_order_on_tie_or_missing_scores(self) -> None:
        self.assertEqual(al.select_language({}, ("el", "en")), "el")
        self.assertEqual(al.select_language({"el": 0.5, "en": 0.5}, ("en", "el")), "en")

    def test_accepts_the_list_of_pairs_faster_whisper_returns(self) -> None:
        pairs = [("en", 0.8), ("el", 0.15), ("de", 0.05)]
        self.assertEqual(al.select_language(pairs, ("el", "en")), "en")


class HandleEventTest(unittest.IsolatedAsyncioTestCase):
    async def test_candidate_set_is_recorded(self) -> None:
        handler = FakeHandler()
        await handler.handle_event(FakeEvent("transcribe", {"allowed_languages": ["el", "en"]}))
        self.assertEqual(al._allowed_languages.get(), ("el", "en"))

    async def test_plain_transcribe_keeps_configured_language(self) -> None:
        handler = FakeHandler()
        await handler.handle_event(FakeEvent("transcribe", {"language": "en"}))
        self.assertEqual(handler._language, "en")

    async def test_candidate_set_ignores_non_string_entries(self) -> None:
        handler = FakeHandler()
        await handler.handle_event(
            FakeEvent("transcribe", {"allowed_languages": ["EL", 3, "", " en "]})
        )
        self.assertEqual(al._allowed_languages.get(), ("el", "en"))


class TranscribeTest(unittest.IsolatedAsyncioTestCase):
    async def _prime(self, codes: list[str]) -> None:
        await FakeHandler().handle_event(FakeEvent("transcribe", {"allowed_languages": codes}))

    async def test_restricted_detection_overrides_the_language_field(self) -> None:
        await self._prime(["el", "en"])
        transcriber = FakeTranscriber({"el": 0.3, "en": 0.6, "de": 0.1})
        transcriber.transcribe("speech.wav", "el")
        self.assertEqual(transcriber.calls, ["en"])

    async def test_explicit_language_is_preserved_without_a_candidate_set(self) -> None:
        al._allowed_languages.set(())
        transcriber = FakeTranscriber({"en": 0.9})
        transcriber.transcribe("speech.wav", "el")
        self.assertEqual(transcriber.calls, ["el"])

    async def test_detection_failure_falls_back_to_the_language_field(self) -> None:
        await self._prime(["el", "en"])
        transcriber = FakeTranscriber(fail=True)
        transcriber.transcribe("speech.wav", "en")
        self.assertEqual(transcriber.calls, ["en"])

    async def test_detection_failure_without_a_language_uses_first_allowed(self) -> None:
        await self._prime(["el", "en"])
        transcriber = FakeTranscriber(fail=True)
        transcriber.transcribe("speech.wav", None)
        self.assertEqual(transcriber.calls, ["el"])

    async def test_no_candidate_set_keeps_auto(self) -> None:
        al._allowed_languages.set(())
        transcriber = FakeTranscriber({"en": 0.9})
        transcriber.transcribe("speech.wav", None)
        self.assertEqual(transcriber.calls, [None])


if __name__ == "__main__":
    unittest.main()
