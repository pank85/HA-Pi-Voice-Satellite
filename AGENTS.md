# Project rules for AI agents

- This project has NO Home Assistant dependency. Never route audio or conversation through HA.
- The satellite is an ESPHome device: use the ESPHome native API (`aioesphomeapi`) as the client.
- Hermes is reached through its OpenAI-compatible API server (`/v1/chat/completions`), never by spawning an agent process.
- STT/TTS are local Wyoming services (whisper/piper). Keep hosts and ports configurable.
- Secrets (API keys, ESPHome noise PSK) come from environment variables only; never commit them.
- Tests must not require the real satellite, whisper, piper or the Pi agent/LLM provider: mock the boundaries.
- Keep the MVP small: no LED effects, no barge-in, no echo cancellation unless explicitly planned.
