# Unified Docker deployment

- The ESPHome native API carries satellite audio directly; Home Assistant is an optional REST command target, not an audio transport.
- HA-only mode uses the existing fast path, which supports a limited set of commands rather than the full Home Assistant Assist conversation API.
- Compose networking requires service DNS names for local Wyoming services; `localhost` inside a container is not the Docker host.
- The satellite and UI share configuration and environment secrets; settings load when the satellite starts. The bridge logs to Docker and the UI reports status unavailable without a live source.
- Firmware requires mono microphone audio and the ESPHome speaker capability. Physical audio and OTA flashing need real hardware verification.
- Pytest must prioritize this checkout's `src`: an editable install from another worktree otherwise imports stale code. Run the suite without a `PYTHONPATH` override to verify the default configuration.
