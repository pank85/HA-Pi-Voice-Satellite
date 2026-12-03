# Speech provider settings

- STT and TTS select local Wyoming services or OpenAI-compatible endpoints using their URI schemes.
- Speech API keys are separate environment secrets: `STT_API_KEY` and `TTS_API_KEY`; do not store them in TOML or render their values in the UI.
- Piper voice management needs the UI and Piper service to share the voices directory. The server previews voices through the configured Wyoming Piper service.
- The HA fast path accepts English on/off commands alongside Greek; percentage commands must retain their existing handling.
