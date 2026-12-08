"""OpenAI-compatible TTS HTTP bridge in front of a Wyoming Piper server.

Lets LiteLLM (or any OpenAI-compatible client) reach local Piper:
    POST /v1/audio/speech  {"model": ..., "input": "...", "voice": "...", "response_format": "wav"}
    GET  /healthz
"""

from __future__ import annotations

import io
import os
import wave
from typing import Any

import uvicorn
from fastapi import FastAPI
from fastapi.responses import JSONResponse, Response

from .audio import PCM
from .config import Settings
from .services import MAX_TEXT_CHARS, ServiceError, WyomingTTS, describe_wyoming

DEFAULT_PIPER_URI = "tcp://127.0.0.1:10200"


def _pcm_to_wav(pcm: PCM) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(pcm.channels)
        wav.setsampwidth(pcm.width)
        wav.setframerate(pcm.rate)
        wav.writeframes(pcm.audio)
    return buffer.getvalue()


def create_app(
    *,
    piper_uri: str | None = None,
    default_voice: str | None = None,
    request_timeout: float = 60.0,
) -> FastAPI:
    app = FastAPI(title="piper-http", docs_url=None, redoc_url=None)
    uri = piper_uri or os.environ.get("PIPER_URI", DEFAULT_PIPER_URI)
    voice = default_voice or os.environ.get("PIPER_VOICE", "el_GR-rapunzelina-medium")
    settings = Settings(
        satellite_host="127.0.0.1",
        tts_uri=uri,
        tts_voice=voice,
        output_sample_rate=22050,
        request_timeout=request_timeout,
    )
    engine = WyomingTTS(settings)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/v1/models")
    async def models() -> dict[str, Any]:
        return {
            "object": "list",
            "data": [{"id": "piper", "object": "model", "owned_by": "local"}],
        }

    @app.get("/v1/audio/voices")
    async def audio_voices() -> dict[str, Any]:
        info = await describe_wyoming(uri, timeout=request_timeout)
        if info.tts_voices:
            data: list[dict[str, Any]] = [
                {
                    "id": item.name,
                    "object": "voice",
                    "name": item.name,
                    "languages": list(item.languages),
                    "speakers": list(item.speakers),
                }
                for item in info.tts_voices
            ]
        else:
            data = [{"id": voice, "object": "voice", "name": voice}]
        return {"object": "list", "data": data}

    @app.post("/v1/audio/speech")
    async def speech(body: dict[str, Any]) -> Response:
        text = body.get("input")
        if not isinstance(text, str) or not text.strip():
            return JSONResponse({"error": {"message": "input is required"}}, status_code=400)
        if len(text) > MAX_TEXT_CHARS:
            return JSONResponse({"error": {"message": "input too long"}}, status_code=400)
        requested_voice = body.get("voice")
        chosen_voice = requested_voice if isinstance(requested_voice, str) and "-" in requested_voice else voice
        try:
            pcm = await engine.synthesize_raw(text, voice=chosen_voice)
        except ServiceError as exc:
            return JSONResponse({"error": {"message": str(exc)}}, status_code=502)
        return Response(content=_pcm_to_wav(pcm), media_type="audio/wav")

    return app


def main() -> None:
    host = os.environ.get("PIPER_HTTP_HOST", "0.0.0.0")
    port = int(os.environ.get("PIPER_HTTP_PORT", "8093"))
    uvicorn.run(create_app(), host=host, port=port, log_level="info")


if __name__ == "__main__":
    main()
