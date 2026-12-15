---
name: ha-pi-voice-satellite
description: Use when setting up, configuring or debugging an ESPHome voice satellite (Voice PE) bridged to an embedded Pi agent with durable sessions, including the Pi terminal, providers and the HA fast path.
---

# ha-pi-voice-satellite

Direct ESPHome-native-API voice bridge: satellite mic -> local RMS VAD ->
STT (Wyoming whisper or HTTP) -> optional HA fast path -> embedded Pi agent
(`pi-agent/`) -> TTS (Wyoming piper or HTTP) -> satellite speaker. No
Home Assistant in the audio or conversation loop.

## Voice response rules
- Voice turns are spoken through TTS: respond concisely in the requested language,
  using natural sentences, not Markdown, URLs, lists, emoji or code.
- Home Assistant is optional and its tool is used for discovery and service calls;
  never expose credentials, invent entity IDs or claim an action succeeded without
  a successful tool result. The satellite audio path never goes through HA.
- Current date and local time are provided at each turn; do not infer them from memory.

## Layout of the repo
- Repository: <https://github.com/pank85/HA-Pi-Voice-Satellite> - check `README.md`, `docs/`, `install/` and `firmware/` there for the current project state.
- Service source: `src/ha_pi_voice_satellite/`; tests: `.venv/bin/python -m pytest`
- Firmware: `firmware/` with its own `.venv` (ESPHome) and a gitignored `secrets.yaml`
- Stock firmware backup: `firmware/stock/`
- Embedded agent: `pi-agent/` (Pi SDK, durable session files); tests: `npm test --prefix pi-agent`
- Stack definition: `deploy/docker-compose.yml` (one app container running the Pi agent, UI, Piper bridge and satellite; no whisper/piper)
- Agent-driven setup: `INSTALL.md`; human docs: `README.md`, `firmware/README.md`

## Device facts (ESPHome voice satellite)
- Check capabilities before debugging anything else:
  `SATELLITE_HOST=<ip> SATELLITE_NOISE_PSK=<psk> .venv/bin/python scripts/check_satellite.py`
- Stock Voice PE firmware advertises `VOICE_ASSISTANT | API_AUDIO | ANNOUNCE |
  MULTI_CHANNEL_AUDIO` but **not `SPEAKER`** -> the service refuses it by design
  (`UnsupportedDeviceError`). It must be reflashed (see `firmware/`).
- After reflash with your own API key, Home Assistant marks the device
  unavailable. Expected; remove the ESPHome entry from HA when ditching HA.
- `satellite_connected` means the device is reachable; a red LED with an
  immediate close is a capture rejection, not a connection failure.

## Firmware pitfalls (hard-won)
- ESPHome `voice_assistant` treats `media_player:` and `speaker:` as mutually
  exclusive output. Use `speaker: announcement_resampling_speaker` to advertise
  SPEAKER; the announcement resampler feeds the same mixer path as the (clean)
  wake sounds, which beats pointing at `i2s_audio_speaker` or a media resampler.
- The resampling speaker is 48 kHz 16-bit -> set the service
  `OUTPUT_SAMPLE_RATE=48000` (Piper output gets resampled).
- Keep exactly ONE microphone tap. Two taps stream stereo (`data2`) and the
  service rejects it: `capture_invalid_audio reason=multi_channel_unsupported`.
- WiFi credentials stored in NVS survive OTA; keep a fallback `wifi: ap:` +
  `captive_portal:` for recovery.
- `esphome run` stays attached after upload streaming logs, so piped through
  `tail` it looks hung. Use `esphome upload` for flash-only, or kill the run
  once OTA reports success. Verify what actually runs via
  `device_info().compilation_time` over the native API.
- USB-C reflash of the stock config is the recovery path if it does not boot.

## Debugging: turn completes but nothing/something bad is heard
- `playback_completed` only proves the PCM was handed to the speaker. Never
  "fix" STT/LLM on a sound-quality complaint.
- Capture the device's own logs while reproducing: `scripts/sat_logs.py`
  (env `SATELLITE_HOST`, `SATELLITE_NOISE_PSK`, seconds as argv), grep for `[E]`.
  Kill leftover `esphome run` processes first: they hold the log subscription
  and while they do, `sat_logs.py` receives nothing at all.
- `[E][voice_assistant:...]: Cannot receive audio, buffer is full` during a
  reply = TTS PCM dropped because the speaker chain is not draining fast
  enough. The bridge still logs `playback_completed`. Fix in this order:
  1. `speaker: announcement_resampling_speaker` (mixer path), not i2s direct;
  2. `OUTPUT_SAMPLE_RATE` equal to the speaker chain rate (48000);
  3. pace on an absolute deadline with ~100 ms prefill, never per-chunk elapsed;
  4. re-capture logs and confirm the buffer-full lines are gone.
- Sample-rate/format mismatch is audible, never logged: 16 kHz PCM into the
  48 kHz chain plays ~3x fast ("mice in fast forward"); 16-bit mono written
  straight into the 32-bit stereo i2s speaker sounds duck-like/destroyed.
- Per-chunk pacing drifts: sleeping `chunk_duration - elapsed` accumulates
  overshoot, and any margin > 1 makes the stream progressively slower than
  realtime -> underruns (pauses between words).
- An inaudible `media_player` announcement is inconclusive unless the device log
  shows the source played: `[E][speaker_source_media_player]: Announcement
  source error` means the test audio never reached the speaker.
- A wake sound you hear but a silent/bad reply already proves the amplifier and
  DAC work; spend no time on hardware after that.

## Service config gotchas
- Secrets are env-only: `LLM_API_KEY`, `SATELLITE_NOISE_PSK`,
  `SATELLITE_PASSWORD`, `STT_API_KEY`, `TTS_API_KEY`, `HASS_TOKEN`,
  `TAVILY_API_KEY`, `BRAVE_SEARCH_API_KEY`; TOML rejects them.
- LLM runtime keys are env-only too: `LLM_URL`,
  `LLM_MODEL`; the UI writes them to `/config/.env`, which the Pi service
  reads at startup via `ENV_FILE`.
- HTTP STT/TTS (any OpenAI-compatible proxy): the adapter follows
  the URI scheme - `tcp://` = Wyoming whisper/piper, `http(s)://` = HTTP audio
  (`/audio/transcriptions`, `/audio/speech`). Register model groups
  `stt-model`/`tts-model` in the proxy and send those names from the
  satellite, so switching the real model never touches the satellite config.
  Authenticate with a virtual key scoped to those groups, never the master key.
- Route proxy TTS to local Piper with the shipped `piper-http` entrypoint
  (OpenAI-compatible `/v1/audio/speech` -> Wyoming piper). It must also serve
  `GET /v1/models`, or the proxy health check drops the deployment ("no
  healthy deployments"). Bind it where the proxy container can reach it, not
  just loopback.
- Long replies are spoken progressively: the pipeline splits the answer at
  sentence boundaries (~400 chars) and synthesizes the next chunk while the
  current one plays, so first audio starts early and there is no practical
  duration ceiling. Keep one TTS stream start/end pair and one run-end per turn
  when playing chunks.
- Proxy `model_group_alias` shadows model groups: adding a model via the API
  may create `tts-model -> openai-tts-1`, and requests then fail with
  `You passed in model=openai-tts-1 ... no healthy deployments` unless a
  deployment's `model_name` equals the alias target. Removing the alias makes
  the proxy forward the public group name upstream instead (`Invalid model
  name passed in model=...`).
- STT/TTS default to loopback (`tcp://127.0.0.1:10300/10200`). If the Wyoming
  containers publish only on a specific host IP, loopback is refused - either
  publish them on `127.0.0.1:<port>:<port>` or set `STT_URI`/`TTS_URI`
  explicitly. Do not put a personal LAN IP in docs or examples; use
  placeholders.
- The Pi agent has no authentication and binds to `127.0.0.1` by default
  (`PI_HOST`/`PI_PORT`); keep it private. Model providers return 401 for a bad
  `LLM_API_KEY`.
- Logs are JSON on stderr; `LOG_LEVEL=DEBUG` for detail.
- Whisper/piper containers must be up; default Greek voice
  `el_GR-rapunzelina-medium`.
- Piper rate is tunable in its compose command: `--length-scale`
  (Greek voice reads slightly fast; 1.15 is a good start) and
  `--sentence-silence` for pauses. Piper CLI options live only in the
  container venv: `docker exec piper sh -c 'cd /usr/src && .venv/bin/python3 -m
  wyoming_piper --help'`.
- A whisper restart mid-turn shows up as an instant `pipeline_error` stage
  `stt` right after `capture_finalized`; check container uptime first.
- `docker compose up -d <svc>` alone can be classified as a long-lived server by
  agent terminals and refused; append an exit echo:
  `docker compose up -d whisper >/dev/null 2>&1; echo up=$?`, then poll
  `docker logs --tail 3 whisper` for `Ready`.

## Pi terminal, providers and models
- **Status → Terminal** runs `pi --no-session; exec sh` in `/data`: a real PTY Pi CLI, not a chat box. Exit Pi (`/quit` or Ctrl-D) and the same terminal becomes a shell; run `pi` to start again.
- Agent directory is `/config/pi-agent` (`PI_CODING_AGENT_DIR`), shared with the embedded agent: `settings.json`, `models.json`, `auth.json`, `skills/`. It is persisted by the `pi-config` volume or a host `PI_CONFIG_DIR`.
- `/login [provider]` connects any provider Pi supports (OAuth or API key), `/logout` removes it, `/model [provider/model]` selects a model, `/scoped-models` configures interactive cycling. Credentials land in `auth.json` (mode 600); never commit it.
- Headless/remote OAuth: paste the final redirect URL or authorization code back into Pi when asked.
- API-key env vars must exist before Pi starts: exit Pi, `export ANTHROPIC_API_KEY=...`, then `pi`. Compose `.env` values are inherited by the terminal. Common: `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY`, `GROQ_API_KEY`, `MISTRAL_API_KEY`, `XAI_API_KEY`, `OPENROUTER_API_KEY`, `DEEPSEEK_API_KEY`.
- OpenAI-compatible/custom endpoints: edit `/config/pi-agent/models.json` (`baseUrl`, `api`, `apiKey`, `models`); `/model` reloads it. Use a Pi provider extension only for custom auth or an unsupported wire protocol. Pi docs: <https://github.com/earendil-works/pi/tree/main/packages/pi-coding-agent/docs>
- The UI's LLM settings own the `openai-compatible` provider and refresh it from `LLM_URL`/`LLM_MODEL`/`LLM_API_KEY` at startup. `prepare_pi_cli_config` preserves a different default provider selected in the terminal; do not overwrite it.
- Terminal `/model` does **not** change voice replies: the embedded agent always uses `LLM_*`. Change UI Settings and restart for voice.
- Full user doc: `docs/pi-terminal.md`.

## HA fast path
- Simple HA commands are matched and sent over REST before the agent, because an LLM turn can take seconds. Unparsed/unresolved commands fall through; an HA HTTP/service error can fail the turn.
- `HASS_URL` + `HASS_TOKEN` enable it (Device/Home Assistant page); `HASS_ONLY=true` disables the agent and returns a fixed not-understood reply for unmatched text.
- Keyword sets are `[homeassistant] on_words/off_words/open_words/close_words/generic_words`, editable on the HA FastPath page; they replace the built-in Greek/English defaults when set.
- Entity matching uses friendly names, entity ids and Assist aliases from the HA registry. The cache details are in the next section.

## Home Assistant entity cache
- Shared cache file: `ha_entities.json` next to `satellite.toml`
  (`dirname(CONFIG_PATH)/ha_entities.json`, i.e. `/config/ha_entities.json` in
  the container); `HA_ENTITIES_CACHE` overrides the path.
- The satellite and the Pi agent both read it: `entity_id`, `friendly_name`,
  `domain` and Assist aliases. The agent's `home_assistant` tool serves
  `list_entities`/`search_entities` from it first and calls HA only when the
  cache is missing/empty/unreadable or `refresh: true` is passed; a refresh
  rewrites it atomically. Search by name or alias there before
  `get_state`/`call_service`, which stay live.

## Measuring latency
Feed piper output back into whisper, then the chat client, timing each stage.
On a 4-core CPU with no GPU: faster-whisper `small` ~2.7 s per short phrase,
Pi agent chat ~4-5 s, piper ~0.1 s. `medium` is ~7-8 s with no accuracy gain on
short Greek commands -> do not upsize STT without a GPU. The model loads once
at container start and stays in RAM while the container runs.

A slow acknowledgement («Το κοιτάζω») is capture + STT, not the LLM: the ack
is spoken only after the transcript exists. When the VAD never closes the
turn, capture runs to `max_capture_seconds` and whisper transcribes all of it
(9-36 s on CPU for a 2-3 s utterance, and garbage transcripts from the
surrounding noise). `capture_finalized` logs `audio_seconds`, `speech_seconds`,
`sent_seconds` and `peak_rms`: if `audio_seconds` is far above
`speech_seconds`, raise `speech_threshold` based on `peak_rms` instead of
lowering it. Only the speech region plus a 0.3 s margin
(`SPEECH_TRIM_MARGIN_SECONDS`) is sent to STT.

## Validating a voice turn end to end
Prefer an action with an observable side effect (turn on a named light, then check
its state) over log inspection: it proves mic -> STT -> agent -> tool call even
when the spoken reply is silent. Capture may end with `reason=max_duration` in a
noisy room; raise `SPEECH_THRESHOLD` rather than assuming the VAD is broken.

## Docs discipline
Entry points that must stay in sync with any setting change: `README.md`,
`INSTALL.md`, `docs/deployment.md`, `docs/web-ui.md`, `docs/configuration.md`,
`docs/pi-terminal.md`, `firmware/README.md`, `deploy/docker-compose.yml`,
`install/` and the Compose examples. Update them in the same change as the
tuning value (OUTPUT_SAMPLE_RATE, whisper model, piper length-scale) - a stale
INSTALL.md is worse than none, because the next agent follows it blindly.
Firmware `secrets.yaml` stays gitignored; ship `firmware/secrets.example.yaml`.
