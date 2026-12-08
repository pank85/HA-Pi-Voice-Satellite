# Project rules for AI agents

- Home Assistant is optional and never in the audio or conversation path. Do not route audio through HA.
- The satellite is an ESPHome device built for the Home Assistant Voice PE: use the ESPHome native API (`aioesphomeapi`) as the client.
- The conversation agent is the embedded Pi agent in `pi-agent/` (Pi SDK with a durable session), reached over its loopback HTTP API. Never spawn a separate agent process or reintroduce Hermes.
- STT/TTS are local Wyoming services (whisper/piper) or OpenAI-compatible HTTP endpoints. Keep hosts and ports configurable.
- Secrets (API keys, ESPHome noise PSK, Home Assistant token) come from environment variables only; never commit them.
- Tests must not require the real satellite, whisper, piper or the Pi agent/LLM provider: mock the boundaries.
- Keep the MVP small: no LED effects, no barge-in, no echo cancellation unless explicitly planned.
- Firmware work: read `firmware/README.md` and `docs/prompts/firmware.md` first. Container bring-up: read `docs/prompts/container.md` first.
