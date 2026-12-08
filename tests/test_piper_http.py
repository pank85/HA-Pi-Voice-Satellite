import asyncio

import httpx

from ha_pi_voice_satellite import piper_http
from ha_pi_voice_satellite.audio import PCM
from ha_pi_voice_satellite.piper_http import create_app
from ha_pi_voice_satellite.services import TtsVoiceInfo, VoiceInfo, WyomingTTS


def _run(coro_factory):
    return asyncio.run(coro_factory())


def test_healthz_and_speech(monkeypatch):
    captured = {}

    async def fake_synthesize_raw(self, text, *, voice=None):
        captured["text"] = text
        captured["voice"] = voice
        return PCM(audio=b"\x00\x01" * 100, rate=22050, width=2, channels=1)

    monkeypatch.setattr(WyomingTTS, "synthesize_raw", fake_synthesize_raw)

    async def scenario():
        app = create_app(piper_uri="tcp://127.0.0.1:10200", default_voice="el_GR-rapunzelina-medium")
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            assert (await client.get("/healthz")).json() == {"status": "ok"}
            assert (await client.get("/v1/models")).json()["data"][0]["id"] == "piper"
            resp = await client.post(
                "/v1/audio/speech",
                json={"model": "tts-model", "input": "Γεια", "voice": "el_GR-joy-medium"},
            )
            assert resp.status_code == 200
            assert resp.headers["content-type"] == "audio/wav"
            assert resp.content[:4] == b"RIFF"
            assert captured == {"text": "Γεια", "voice": "el_GR-joy-medium"}
            # OpenAI-style voice names fall back to the configured Piper voice.
            await client.post("/v1/audio/speech", json={"input": "Γεια", "voice": "alloy"})
            assert captured["voice"] == "el_GR-rapunzelina-medium"
            # Empty input is rejected.
            assert (await client.post("/v1/audio/speech", json={"input": "  "})).status_code == 400

    _run(scenario)


def test_audio_voices_lists_described_voices_and_falls_back(monkeypatch):
    replies = [
        VoiceInfo(
            tts_voices=(
                TtsVoiceInfo(name="el_GR-joy-medium", languages=("el_GR",), speakers=("joy",)),
                TtsVoiceInfo(name="en_US-amy-low"),
            )
        ),
        VoiceInfo(),
    ]
    seen = []

    async def fake_describe(uri, *, timeout, client_factory=None):
        seen.append((uri, timeout))
        return replies.pop(0)

    monkeypatch.setattr(piper_http, "describe_wyoming", fake_describe)

    async def scenario():
        app = create_app(
            piper_uri="tcp://127.0.0.1:10200",
            default_voice="el_GR-rapunzelina-medium",
            request_timeout=3.0,
        )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            first = await client.get("/v1/audio/voices")
            second = await client.get("/v1/audio/voices")
            assert first.json() == {
                "object": "list",
                "data": [
                    {
                        "id": "el_GR-joy-medium",
                        "object": "voice",
                        "name": "el_GR-joy-medium",
                        "languages": ["el_GR"],
                        "speakers": ["joy"],
                    },
                    {
                        "id": "en_US-amy-low",
                        "object": "voice",
                        "name": "en_US-amy-low",
                        "languages": [],
                        "speakers": [],
                    },
                ],
            }
            # Discovery failure falls back to the configured Piper voice.
            assert second.json() == {
                "object": "list",
                "data": [
                    {"id": "el_GR-rapunzelina-medium", "object": "voice", "name": "el_GR-rapunzelina-medium"}
                ],
            }

    _run(scenario)
    assert seen == [("tcp://127.0.0.1:10200", 3.0), ("tcp://127.0.0.1:10200", 3.0)]
