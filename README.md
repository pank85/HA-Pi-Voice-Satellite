# hermes-voice-satellite

Make a Home Assistant Voice satellite (ESPHome) talk to Hermes directly, without Home Assistant in the conversation loop.

## Idea

The satellite is an ESPHome device that exposes its microphone, speaker, LED ring and
voice-assistant events over the ESPHome native API. Home Assistant is only one client of that
API. This project is our own client:

```
satellite mic  ->  ESPHome native API  ->  this service
                                            |-> STT (Wyoming whisper, local)
                                            |-> Hermes API server (OpenAI-compatible, :8642)
                                            |-> TTS (Wyoming piper, local)
satellite speaker  <-  ESPHome native API  <-  audio
```

## MVP scope

- Connect to the satellite over the ESPHome native API (`aioesphomeapi`), with optional
  noise encryption key and password.
- Handle voice-assistant events: wake word, audio chunks, run end.
- STT via the local Wyoming whisper service (default `tcp://172.16.0.50:10300`).
- Chat via the Hermes OpenAI-compatible API server (default `http://127.0.0.1:8642/v1`).
- TTS via the local Wyoming piper service (default `tcp://172.16.0.50:10200`, Greek voice).
- Stream the synthesized answer back to the satellite speaker.
- Config through environment variables / TOML, structured logging, graceful reconnect, CLI entrypoint.
- Unit tests with mocked device / Wyoming / HTTP layers.
- README with architecture, setup and troubleshooting.

## Out of scope (MVP)

- LED ring animations, barge-in, echo cancellation, multi-satellite routing.
- Any Home Assistant dependency.

## Environment notes

- Satellite device: "Home Assistant Voice 0a8044" (MAC `20:f8:3b:0a:80:44`).
- Hermes API server: `http://172.16.0.50:8642/v1`, bearer token in `API_SERVER_KEY`.
- Whisper: `172.16.0.50:10300` (wyoming whisper, small-int8).
- Piper: `172.16.0.50:10200` (wyoming piper, el_GR-rapunzelina-medium).
