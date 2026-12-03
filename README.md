# hermes-voice-satellite

**Give your ESPHome voice satellite a brain: talk to Hermes directly over the ESPHome native API. No Home Assistant in the audio or conversation loop.**

`hermes-voice-satellite` is a small, focused `asyncio` bridge that turns a
Home Assistant Voice PE (or any ESPHome voice satellite) into a plain
microphone and speaker endpoint for a Hermes agent:

- microphone audio streams in over the ESPHome native API
- local RMS-based voice activity detection decides when you stopped speaking
- a Wyoming STT server (whisper / faster-whisper) transcribes it
- the transcript goes to the Hermes OpenAI-compatible HTTP API
- the reply is synthesized by a Wyoming TTS server (piper) and streamed back
  to the satellite speaker as paced raw PCM

Everything runs as one process, one active turn at a time, with no Home
Assistant dependency.

```
 You ──🎤──> ESPHome satellite ──native API──> hermes-voice-satellite
                                                    │  ├─> Wyoming STT (whisper / faster-whisper)
                                                    │  ├─> Hermes API (/v1/chat/completions)
                                                    │  └─> Wyoming TTS (piper)
 You <──🔊── ESPHome satellite <──native API─────────┘
```

## Highlights

- **No Home Assistant** in the audio or conversation path.
- **Direct ESPHome native API** via `aioesphomeapi` (Noise PSK or legacy password).
- **Local VAD**: bounded RMS silence/max-duration endpointing with odd-byte frame alignment.
- **Stateless Hermes turns**: one `POST /v1/chat/completions` per utterance, UTF-8 safe (Greek included).
- **Clean playback**: absolute-deadline pacing with a 100 ms prefill, so the device buffer neither starves nor overflows.
- **Resilient**: exponential reconnect backoff, graceful shutdown, sanitized single-line JSON logs.
- **Configurable**: TOML file plus environment overrides, optional local Web UI (`127.0.0.1:8080`); secrets are environment-only (`0600`).
- **HA fast path**: simple device commands ("άναψε το φως", "ρολό στο 80%") go straight to the Home Assistant REST API, no LLM round-trip.
- **Speakable replies**: Hermes gets a per-request system prompt with the reply language, and a short spoken acknowledgement ("Το κοιτάζω.") plays while it thinks.
- **Tested**: 211 mocked unit tests, no live hardware needed.

## Repository layout

| Path | What it is |
| --- | --- |
| `src/hermes_voice_satellite/` | the service (satellite client, VAD, pipeline, Wyoming/HTTP clients, config, FastAPI web UI + templates) |
| `Dockerfile` | `python:3.12-slim` non-root container image for the service and UI |
| `.github/workflows/ci.yml` | GitHub Actions workflow (`test` + `master` Docker Hub `publish`) |
| `firmware/` | custom ESPHome config for the Voice PE + build/flash/recovery docs |
| `deploy/` | compose file for local faster-whisper STT + piper TTS + web UI, systemd unit |
| `skill/hermes-voice-satellite/` | adoptable Hermes skill (operational knowledge, pitfalls, log helper) |
| `INSTALL.md` | step-by-step setup written for a Hermes agent to execute |
| `scripts/check_satellite.py` | preflight check of the satellite's capabilities |

## Install

### Docker (recommended)

You need Docker Compose and an ESPHome voice satellite with compatible firmware
(see [Firmware matters](#firmware-matters)). Start the complete stack from the
repository root:

```bash
git clone https://github.com/pank85/hermes-voice-satellite
cd hermes-voice-satellite
docker compose -f deploy/docker-compose.yml up -d --build
docker compose -f deploy/docker-compose.yml ps
```

On first start the satellite container restarts until its required settings are
provided. Open http://127.0.0.1:8080 on the Docker host. In Settings enter the satellite
address and encryption key, and either the Hermes API URL and key or the Home
Assistant-only settings described below. Save, then restart the bridge so it
loads the saved settings and secrets:

```bash
docker compose -f deploy/docker-compose.yml restart satellite
docker compose -f deploy/docker-compose.yml logs -f satellite
```

The `init` service initializes a shared Docker volume with a configuration file
only when it does not already exist. The UI and satellite share that volume at
`/config`: settings are in `satellite.toml` and secrets are in `.env` (mode
`0600`). The satellite reads them on startup and writes logs to Docker; the UI
cannot restart it or show live bridge status. Keep secrets out of TOML, Git, and command output.
Existing volume contents are not replaced on subsequent starts.

Compose includes Wyoming whisper and piper; within the Compose network their
addresses are `tcp://whisper:10300` and `tcp://piper:10200`. The default
configuration uses those names. Container `localhost` means that container,
not the Docker host: use `host.docker.internal` for a service on the Docker
host, or a reachable LAN address for a different machine. Configure Hermes,
Home Assistant, or external STT/TTS accordingly. A host service must listen
on an interface reachable from the container, not just host loopback.

By default, the UI (8080), Wyoming Piper (10200), Wyoming whisper (10300),
and Piper HTTP (8093) are published on host loopback only. To access the UI
from another machine use an SSH tunnel, or deliberately change the binding and
secure access; the UI is not an authenticated public service. Piper HTTP exposes
`GET /healthz`, `GET /v1/models`, and `POST /v1/audio/speech` (WAV output).
The first startup can take time while speech models download. Set Compose host
ports with `UI_PORT`, `PIPER_PORT`, `WHISPER_PORT`, or `PIPER_HTTP_PORT` before
starting; container-to-container ports remain unchanged. An ESPHome firmware
dashboard is optional and is not included in this stack; see
[`firmware/README.md`](firmware/README.md) for standalone firmware tooling.

### Home Assistant fast path

Set the HA URL and a long-lived token (`HASS_URL` / `HASS_TOKEN` in `.env`, or
`[homeassistant] url` in `satellite.toml`; the token is environment-only). Simple commands like
"turn on the Buddha light" are then executed directly against HA, without an LLM.

To run the container as **HA-only**, set `HASS_ONLY=true` (or `only = true` under
`[homeassistant]`): every request goes through the fast path and nothing ever
reaches an LLM - unmatched commands just answer "didn't understand". HA-only
still needs the satellite and working STT/TTS; it handles only supported direct
commands, not general conversation. `HASS_TOKEN` remains required.

## Quick start (from source, for development)

Prerequisites:

- Python 3.11+
- A Wyoming **STT** (whisper / faster-whisper) and **TTS** (piper) server reachable over TCP
- A **Hermes API server** (OpenAI-compatible, e.g. `http://127.0.0.1:8642/v1`) and its Bearer key
- An ESPHome voice satellite whose firmware exposes
  `VOICE_ASSISTANT | API_AUDIO | SPEAKER` (the `speaker:` component matters, see below)

```bash
git clone https://github.com/pank85/hermes-voice-satellite
cd hermes-voice-satellite

python3 -m venv .venv
.venv/bin/pip install -e ".[test]"

# 1. Preflight: does the satellite firmware expose what we need?
export SATELLITE_HOST=192.0.2.10
export SATELLITE_NOISE_PSK='<base64 psk from the device config>'
.venv/bin/python scripts/check_satellite.py    # exit 0 = ready

# 2. Configure
cp .env.example .env            # fill in hosts and keys
cp satellite.example.toml satellite.toml

# 3. Run
set -a; . ./.env; set +a
.venv/bin/hermes-voice-satellite --config satellite.toml
```

Then trigger the device wake word, speak, and pause. The reply plays through
the satellite speaker.

## Firmware matters

> **Stock firmware warning**: the Home Assistant Voice Preview Edition stock
> firmware (verified on ESPHome `2026.6.0`) advertises `VOICE_ASSISTANT`,
> `API_AUDIO`, `ANNOUNCE` and `MULTI_CHANNEL_AUDIO` but **not** `SPEAKER`. This
> service rejects it by design (`UnsupportedDeviceError`). Flash a config with
> a direct `speaker:` component, or stay on Home Assistant's own
> `media_player`-based assist pipeline.

`firmware/` ships a ready-to-build Voice PE config (mic stream fixed to mono,
output routed through the announcement resampling speaker that the wake sounds
use) plus full build/flash/recovery instructions in
[`firmware/README.md`](firmware/README.md). With that firmware run the service
with `OUTPUT_SAMPLE_RATE=48000`.

## Architecture

One `asyncio` process owns one ESPHome native API connection and serializes one
voice turn at a time:

```text
ESPHome satellite mic (16 kHz, 16-bit LE mono PCM)
  -> ESPHome native API (subscribe_voice_assistant with API_AUDIO)
  -> Local bounded RMS silence / max-duration endpointing (VAD)
  -> Wyoming STT (isolated TCP connection per turn)
  -> Hermes OpenAI-compatible HTTP API (POST /v1/chat/completions, stream=false)
  -> Wyoming TTS (isolated TCP connection per turn, resampled to OUTPUT_SAMPLE_RATE)
  -> ESPHome native API speaker (TTS_STREAM_START -> paced 1024 B raw PCM -> TTS_STREAM_END)
```

### Home Assistant fast path (optional)

With `[homeassistant].url` and `HASS_TOKEN` configured, every transcript is first matched against a small command grammar (Greek and English: turn on/off, open/close covers, cover position) before Hermes is called. When exactly one entity matches the spoken name with high confidence, the service calls the Home Assistant REST API directly and speaks a short confirmation - typically 2-3 seconds end to end instead of a full LLM turn. Ambiguous or unmatched commands fall back to Hermes unchanged.

### Reply language and the TTS prompt

Every Hermes request carries a system prompt saying the answer will be spoken: 2-4 short sentences in `[hermes].reply_language`, plain sentences only - no URLs, markdown, bullets, emoji or symbols TTS cannot pronounce. Whisper language can stay `auto` (Greek and English input) while the reply language stays fixed.

### Scope and non-goals

**Included**: single-satellite native API client, optional Noise PSK / API
password from the environment, local RMS endpointing with frame alignment and
bounded buffers, stateless single-turn Hermes completion, Greek UTF-8
preservation, resampled paced raw-PCM playback, reconnect backoff, sanitized
JSON logs, TOML + environment configuration, mocked unit tests.

**Out of scope**: Home Assistant integration/routing, HTTP audio hosting or
`media_player` URL fallback, spawning a Hermes subprocess, LED ring animations,
barge-in, echo cancellation, multi-satellite management, persistent
conversation storage.

## Supported environment

| Component | Requirement | Tested with |
| --- | --- | --- |
| Python | `>= 3.11` (`audioop-lts` pulled in on `>= 3.13`) | 3.12.3 |
| `aioesphomeapi` | `>= 25.0` | 46.33.0 |
| `wyoming` | `>= 1.5` | 1.12.0 |
| `httpx` | `>= 0.27` | 0.29.0 |
| `fastapi` / `uvicorn` / `jinja2` | `>= 0.115` / `>= 0.30` / `>= 3.1` | web UI |
| `pytest` (tests) | `>= 8.0` | 9.2.0 |
| `pytest-asyncio` (tests) | `>= 0.23` | 1.5.0 |

### Device firmware requirements

Capabilities are verified from `device_info()` (and
`device_capabilities_compat()` on API `>= 1.15`) right after login:

1. **Required `VoiceAssistantFeature` flags**: `VOICE_ASSISTANT`, `API_AUDIO`
   (audio over the native connection, port `0`), `SPEAKER` (a direct ESPHome
   `speaker:` component accepting raw PCM).
2. **Wake word + mic format**: onboard wake-word detection (e.g.
   `micro_wake_word`) streaming raw signed 16-bit little-endian mono PCM at
   16000 Hz. WAV headers and multi-channel (`data2`) streams are rejected
   rather than mislabelled as mono.
3. **Playback**: output is resampled to `OUTPUT_SAMPLE_RATE` (default 16000 Hz),
   capped at 120 s, and streamed as bounded 1024-byte frames paced in real time
   between `TTS_STREAM_START` and `TTS_STREAM_END`. Firmware with only
   `media_player:` expects an HTTP URL instead; it is rejected explicitly
   instead of silently failing or adding an out-of-scope HTTP audio server.

## Running tests

All unit tests mock the ESPHome `APIClient`
(`create_autospec(..., spec_set=True)`), Wyoming clients, clocks and HTTP
transport. No live satellite, whisper, piper or Hermes server is required.

```bash
.venv/bin/python -m pytest                                      # full suite
.venv/bin/python -m pytest tests/test_pipeline.py tests/test_satellite.py tests/test_cli.py
```

> Passing mocked tests verifies protocol state transitions, public
> `aioesphomeapi` signatures, VAD, pacing, reconnect and shutdown logic. It does
> **not** prove compatibility with a specific physical firmware build - see
> [Manual hardware smoke test](#manual-hardware-smoke-test-optional).

## Configuration

Precedence is strictly:

```text
built-in defaults  <  optional TOML file (--config)  <  environment variables
```

- There is **no** implicit `.env` loading.
- **Secrets are environment-only**: `API_SERVER_KEY`, `SATELLITE_NOISE_PSK`,
  `SATELLITE_PASSWORD` are rejected inside TOML.
- Unknown TOML sections or keys are rejected with sanitized, value-free errors.
- STT/TTS URIs accept only `tcp://host:port`; the Hermes base URL only
  `http://` or `https://` without embedded credentials.

### Settings reference

| Setting | Environment | TOML | Default | Notes |
| --- | --- | --- | --- | --- |
| `satellite_host` | `SATELLITE_HOST` | `[satellite].host` | *(required)* | hostname or IP |
| `satellite_port` | `SATELLITE_PORT` | `[satellite].port` | `6053` | `1..65535` |
| `satellite_noise_psk` | `SATELLITE_NOISE_PSK` | *(env only)* | `None` | ESPHome Noise PSK, never logged |
| `satellite_password` | `SATELLITE_PASSWORD` | *(env only)* | `None` | legacy API password, never logged |
| `stt_uri` | `STT_URI` | `[stt].uri` | `tcp://127.0.0.1:10300` | `tcp://` with explicit port |
| `stt_model` | `STT_MODEL` | `[stt].model` | `small` | Whisper model name |
| `stt_language` | `STT_LANGUAGE` | `[stt].language` | `el` | Whisper language code, or `auto` to let Whisper detect it (Greek + English input) |
| `tts_uri` | `TTS_URI` | `[tts].uri` | `tcp://127.0.0.1:10200` | `tcp://` with explicit port |
| `tts_voice` | `TTS_VOICE` | `[tts].voice` | `el_GR-rapunzelina-medium` | Piper voice name |
| `tts_length_scale` | `TTS_LENGTH_SCALE` | `[tts].length_scale` | `1.15` | Piper speaking pace (positive float) |
| `hermes_base_url` | `HERMES_BASE_URL` | `[hermes].base_url` | `http://127.0.0.1:8642/v1` | `/chat/completions` appended once |
| `hermes_model` | `HERMES_MODEL` | `[hermes].model` | `hermes-agent` | non-empty |
| `reply_language` | `HERMES_REPLY_LANGUAGE` | `[hermes].reply_language` | `el` | language Hermes answers in, even when STT is `auto` |
| `ha_url` | `HASS_URL` | `[homeassistant].url` | `http://127.0.0.1:8123` | Home Assistant base URL for the fast path |
| `ha_token` | `HASS_TOKEN` | *(env only)* | `None` | HA long-lived token, never logged; fast path is off without it |
| `hermes_api_key` | `API_SERVER_KEY` | *(env only)* | *(required)* | Bearer token, never logged |
| `request_timeout` | `REQUEST_TIMEOUT` | `[service].request_timeout` | `60.0` | positive seconds |
| `max_capture_seconds` | `MAX_CAPTURE_SECONDS` | `[service].max_capture_seconds` | `30.0` | positive seconds |
| `silence_seconds` | `SILENCE_SECONDS` | `[service].silence_seconds` | `0.8` | silence after speech |
| `speech_threshold` | `SPEECH_THRESHOLD` | `[service].speech_threshold` | `500` | RMS `1..32767` |
| `output_sample_rate` | `OUTPUT_SAMPLE_RATE` | `[service].output_sample_rate` | `16000` | `8000/16000/22050/24000/44100/48000` |
| `reconnect_initial` | `RECONNECT_INITIAL` | `[service].reconnect_initial` | `1.0` | positive seconds |
| `reconnect_max` | `RECONNECT_MAX` | `[service].reconnect_max` | `30.0` | `>= reconnect_initial` |
| `log_level` | `LOG_LEVEL` | `[service].log_level` | `INFO` | `DEBUG..CRITICAL` |

### Example TOML (non-secret)

```toml
[satellite]
host = "192.0.2.10"
port = 6053

[stt]
uri = "tcp://127.0.0.1:10300"
model = "small"
language = "el"

[tts]
uri = "tcp://127.0.0.1:10200"
voice = "el_GR-rapunzelina-medium"
length_scale = 1.15

[hermes]
# loopback by default; set a LAN host if Hermes runs elsewhere
base_url = "http://127.0.0.1:8642/v1"
model = "hermes-agent"
reply_language = "el"

[homeassistant]
# optional: direct device commands without the LLM (token in HASS_TOKEN)
url = "http://127.0.0.1:8123"

[service]
silence_seconds = 0.8
speech_threshold = 500
output_sample_rate = 48000     # match the satellite speaker chain
log_level = "INFO"
```

## Running the service

```bash
export API_SERVER_KEY="<your-hermes-api-key>"
export SATELLITE_NOISE_PSK="<optional-esphome-noise-psk>"
# export SATELLITE_PASSWORD="<optional-legacy-esphome-password>"

.venv/bin/hermes-voice-satellite --config satellite.toml
# or purely from environment variables:
SATELLITE_HOST=<ip> .venv/bin/python -m hermes_voice_satellite
```

`SIGINT`/`SIGTERM` shuts down gracefully: active capture/pipeline/playback
tasks are cancelled and awaited, the voice-assistant subscription is
unsubscribed once, the API connection is closed and the HTTP client is closed.

### Web UI

A small FastAPI web UI (`hermes-voice-satellite-ui`) lets you inspect and edit
runtime settings without editing files by hand:

```bash
.venv/bin/hermes-voice-satellite-ui \
  --config satellite.toml \
  --env-file .env
```

- **Loopback by default**: binds to `127.0.0.1:8080` (`--host` / `UI_HOST`,
  `--port` / `UI_PORT`).
- **Single schema**: non-secret settings (Whisper model/language, Piper
  voice/length scale, output sample rate, STT/TTS URIs, Hermes base URL/model,
  satellite host/port, silence seconds, speech threshold, log level) are
  validated through the same `Settings` schema in `config.py` and written
  atomically to `satellite.toml`.
- **Write-only secrets**: `API_SERVER_KEY` and `SATELLITE_NOISE_PSK` are never
  rendered back to the browser. Submitting a value writes it into `.env` with
  `0600` permissions; leaving the input blank preserves the existing secret.
- **Status page** (`/status`, JSON at `/api/status`): reads status and log
  files when the service writes them. In the Compose deployment the satellite
  writes to container output, not those files, so the UI does not reliably show
  bridge state or logs. Use `docker compose -f deploy/docker-compose.yml logs satellite`.
- **No restart button**: restarting the satellite service is handled outside
  the UI (no Docker socket access).

### Docker operations

See [Docker installation](#docker-recommended) for the unified stack. Saving
settings or secrets in the UI does not restart the bridge; run
`docker compose -f deploy/docker-compose.yml restart satellite` after changes.
View logs with `docker compose -f deploy/docker-compose.yml logs -f satellite`.
The bridge health check is a process liveness check, not proof that the satellite
is connected or that speech services are ready. Verify a real voice turn.

The whisper model loads once at container start and stays in RAM. On a
4-core CPU without GPU, `small` is the sweet spot (~2.7 s per short phrase);
`medium` is ~3x slower with little accuracy gain on short Greek commands.

### CI and Docker Hub publishing

`.github/workflows/ci.yml` defines two jobs:

1. `test` (runs on push, pull requests, and manual dispatch): sets up Python
   3.12, runs `python -m pip install -e ".[test]"`, and executes
   `python -m pytest -q`.
2. `publish` (runs on push to `master` only, after `test` succeeds): verifies
   that repository secrets `DOCKERHUB_USER` and `DOCKERHUB_TOKEN` are set
   (failing loudly if either is missing), logs in to Docker Hub, builds the
   `linux/amd64` image, and pushes `pank85/hermes-voice-satellite:<short-sha>`
   and `pank85/hermes-voice-satellite:latest`.

To enable publishing on a fork or repository, add `DOCKERHUB_USER` and
`DOCKERHUB_TOKEN` under GitHub repository **Settings -> Secrets and variables
-> Actions**.

### systemd (optional)

`deploy/hermes-voice-satellite.service` is a ready-to-adapt unit. It expects
the repo at `/opt/hermes-voice-satellite`, a venv there, `satellite.toml` for
non-secret settings and an `EnvironmentFile` with the secrets:

```bash
sudo cp deploy/hermes-voice-satellite.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now hermes-voice-satellite
journalctl -u hermes-voice-satellite -f
```

### Logging

Logs go to `stderr` as single-line JSON with allowlisted operational metadata
only (`timestamp`, `level`, `logger`, `event`, `stage`, `attempt`,
`delay_seconds`, `state`, `reason`, `error_type`, `generation`, `sample_rate`,
`chunk_count`, `expected`, `missing_features`, `host`, `port`). Transcripts,
replies, audio bytes, HTTP bodies and secrets are never logged.

## Manual hardware smoke test (optional)

1. Ensure no other native voice-assistant client (e.g. Home Assistant) is
   subscribed to the satellite.
2. Start the service with your device host and secrets exported.
3. Confirm a `satellite_connected` log event and no `unsupported_device` error.
4. Trigger the wake word, speak a short phrase and pause until the VAD
   finalizes capture.
5. Verify audible playback at natural pitch/speed, then a clean second turn.

## Troubleshooting

- **Voice subscription occupied / Home Assistant conflict**: the ESPHome
  `voice_assistant` supports only one active subscriber. Disconnect HA or any
  other client first.
- **PSK/password errors** (`InvalidEncryptionKeyAPIError`,
  `RequiresEncryptionAPIError`, `InvalidAuthAPIError`): check
  `SATELLITE_NOISE_PSK` against the device's `api: encryption: key:`, or
  `SATELLITE_PASSWORD` against its API password. Keep secrets in the environment.
- **Missing native features**: the firmware must expose `VOICE_ASSISTANT`,
  `API_AUDIO` and `SPEAKER` (a `voice_assistant` with a direct `speaker:`).
  `media_player`-only firmware is rejected explicitly.
- **Chipmunk / fast-forward audio**: `OUTPUT_SAMPLE_RATE` does not match the
  satellite speaker chain. Voice PE firmware in this repo wants `48000`.
- **Choppy audio with gaps**: the stream is being paced wrong or the device
  buffer overflows - keep the absolute-deadline pacing, do not hand-pace with
  a margin above 1.
- **STT/piper unreachable or unknown voice**: verify `STT_URI`, `TTS_URI` and
  that `TTS_VOICE` is installed on the Piper server.
- **Hermes auth or timeouts**: verify `API_SERVER_KEY` against
  `HERMES_BASE_URL`; raise `REQUEST_TIMEOUT` for cold model inference.
- **VAD cuts too early / never triggers**: raise `SPEECH_THRESHOLD`
  (800-1500) in noisy rooms, lower it (200-400) for quiet mics; tune
  `SILENCE_SECONDS` and `MAX_CAPTURE_SECONDS`.

## Documentation

- [`INSTALL.md`](INSTALL.md) - agent-driven installation (checks, containers, verification)
- [`firmware/README.md`](firmware/README.md) - Voice PE firmware build, flash and recovery
- [`skill/hermes-voice-satellite/`](skill/hermes-voice-satellite/) - adoptable Hermes skill with operational pitfalls
