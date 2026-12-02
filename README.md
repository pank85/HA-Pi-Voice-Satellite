# hermes-voice-satellite

Direct ESPHome native API voice-satellite bridge to local Wyoming STT/TTS and the Hermes OpenAI-compatible HTTP API — with **no Home Assistant dependency** in the audio or conversation loop.

## Quickstart

Prerequisites:

- Python 3.11+
- A Wyoming **whisper** (STT) and **piper** (TTS) server reachable over TCP
- A **Hermes API server** (OpenAI-compatible, e.g. `http://127.0.0.1:8642/v1`) plus its Bearer key
- An ESPHome voice satellite whose firmware exposes `VOICE_ASSISTANT | API_AUDIO | SPEAKER` (the `speaker:` component matters — see below)

1. Install:

   ```bash
   git clone <your-repo-url> hermes-voice-satellite
   cd hermes-voice-satellite
   python3 -m venv .venv
   .venv/bin/pip install -e ".[test]"
   ```

2. Check the satellite before anything else (the firmware capability check is the most common blocker):

   ```bash
   export SATELLITE_HOST=192.0.2.10
   export SATELLITE_NOISE_PSK='<base64 psk>'   # api: encryption: key: from the device config
   .venv/bin/python scripts/check_satellite.py
   ```

   Exit `0` means all required features are present. Exit `1` prints exactly which features are missing.

3. Configure: copy `.env.example` and `satellite.example.toml`, fill in your hosts, and export the secrets in your shell (see [Configuration](#configuration)).

4. Run:

   ```bash
   .venv/bin/hermes-voice-satellite --config satellite.toml
   ```

5. Talk: trigger the device wake word, speak, and pause. The reply plays through the satellite speaker.

> **Stock firmware warning**: the Home Assistant Voice Preview Edition stock firmware (verified on ESPHome `2026.6.0`) advertises `VOICE_ASSISTANT`, `API_AUDIO`, `ANNOUNCE` and `MULTI_CHANNEL_AUDIO` but **not** `SPEAKER`. It will be rejected by this service. Flash a config with a direct `speaker:` component, or use Home Assistant's own `media_player`-based assist pipeline instead.

> **Voice PE owners**: `firmware/` contains a ready custom ESPHome config for the Voice PE plus full build/flash/recovery instructions (`firmware/README.md`). With that firmware, run the service with `OUTPUT_SAMPLE_RATE=48000` to match the speaker chain.

> **Agent-driven install**: `INSTALL.md` is written for a Hermes agent to execute step by step (checks, STT/TTS containers, verification, common failures). `deploy/docker-compose.yml` brings up local faster-whisper STT and piper TTS.

## Architecture

One Python 3.11+ `asyncio` process owns one ESPHome native API connection (`aioesphomeapi`) and serializes one active voice turn at a time:

```text
ESPHome satellite mic (16 kHz, 16-bit LE mono PCM)
  -> ESPHome native API (subscribe_voice_assistant with API_AUDIO)
  -> Local bounded RMS silence/max-duration endpointing (VAD)
  -> Wyoming whisper STT (isolated TCP connection per turn)
  -> Hermes OpenAI-compatible HTTP API (POST /v1/chat/completions, stream=false)
  -> Wyoming piper TTS (isolated TCP connection per turn, resampled to OUTPUT_SAMPLE_RATE)
  -> ESPHome native API speaker (TTS_STREAM_START -> paced 1024 B raw PCM chunks -> TTS_STREAM_END)
```

### MVP Scope and Non-Goals

- **Included**: single-satellite ESPHome native API client, optional Noise PSK / API password from environment, local RMS silence endpointing with odd-byte frame alignment and bounded capture buffers, stateless single-turn Hermes chat completion, Greek UTF-8 transcript/reply preservation, resampled paced raw-PCM playback, exponential reconnect backoff, sanitized single-line JSON logs, TOML + environment configuration, and mocked unit tests.
- **Out of scope**: Home Assistant integration/routing, HTTP audio hosting or `media_player` URL playback fallback, spawning a Hermes subprocess, LED ring animations, barge-in, echo cancellation, multi-satellite management, and persistent conversation storage.

## Supported Environment and Tested Versions

- **Python**: `>= 3.11` (tested with Python `3.12.3`; `audioop-lts>=0.2.1` is automatically pulled in on Python `>= 3.13`).
- **Runtime dependency ranges** (declared in `pyproject.toml`):
  - `aioesphomeapi>=25.0` (tested with `46.33.0`)
  - `wyoming>=1.5` (tested with `1.12.0`)
  - `httpx>=0.27` (tested with `0.29.0`)
  - `audioop-lts>=0.2.1` (Python `>= 3.13` only)
- **Test dependencies**: `pytest>=8.0` (tested `9.2.0`), `pytest-asyncio>=0.23` (tested `1.5.0`).

### Device Firmware Requirements and Native Playback Limitations

This service connects directly over the ESPHome native API and verifies capabilities from `device_info()` (and `device_capabilities_compat()` on API `>= 1.15`) immediately after login:

1. **Required `VoiceAssistantFeature` flags**:
   - `VOICE_ASSISTANT`
   - `API_AUDIO` (audio streamed over the native API connection, port `0`)
   - `SPEAKER` (direct ESPHome `speaker:` component accepting raw PCM via `send_voice_assistant_audio`)
2. **Onboard wake word & mic format**:
   - The satellite firmware is expected to run onboard wake-word detection (e.g. `micro_wake_word`) and stream raw signed 16-bit little-endian mono PCM at `16000 Hz`.
   - WAV headers and multi-channel (`data2`) streams are rejected instead of being mislabelled as mono PCM.
3. **Native playback limitation (`SPEAKER` vs `media_player`)**:
   - Firmware configured with `media_player:` only (advertising `VOICE_ASSISTANT | API_AUDIO` **without** `SPEAKER`) expects an HTTP URL in `VOICE_ASSISTANT_TTS_END` rather than raw native PCM chunks.
   - When `SPEAKER` (or `VOICE_ASSISTANT` / `API_AUDIO`) is absent, `hermes-voice-satellite` disconnects cleanly and exits with an actionable compatibility error (`UnsupportedDeviceError`) instead of failing silently or adding an out-of-scope HTTP audio server.
   - Output audio is resampled to `OUTPUT_SAMPLE_RATE` (default `16000 Hz`), capped at 120 seconds, and streamed in bounded `1024`-byte raw PCM frames paced in real time between `VOICE_ASSISTANT_TTS_STREAM_START` and `VOICE_ASSISTANT_TTS_STREAM_END`.

## Installation

Create a virtual environment and install the package (with test extras for local verification):

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[test]"
```

## Running Tests

All unit tests mock the ESPHome `APIClient` (using `create_autospec(..., spec_set=True)`), Wyoming clients, timers/clocks, and HTTP transport. No live satellite, whisper, piper, or Hermes server is required.

```bash
# Run targeted Task 3 runtime/pipeline/CLI tests
.venv/bin/python -m pytest tests/test_pipeline.py tests/test_satellite.py tests/test_cli.py

# Run the full test suite
.venv/bin/python -m pytest
```

> **Note**: Passing mocked unit tests verifies protocol state transitions, public `aioesphomeapi` signatures, VAD, pacing, reconnect, and shutdown logic. They do **not** prove compatibility with a specific physical satellite firmware build; see [Manual Hardware Smoke Test](#manual-hardware-smoke-test-optional) below.

## Configuration

Configuration precedence is strictly:

```text
built-in defaults  <  optional TOML file (--config)  <  environment variables
```

- There is **no** implicit `.env` file loading.
- **Secrets are environment-only**: `API_SERVER_KEY`, `SATELLITE_NOISE_PSK`, and `SATELLITE_PASSWORD` are rejected if placed in TOML.
- Unknown TOML sections or keys are rejected with sanitized, value-free errors.
- STT/TTS URIs allow only `tcp://host:port`; Hermes base URL allows only `http://` or `https://` without embedded credentials.

### Settings Reference

| Setting field | Environment variable | TOML key | Default | Validation / notes |
| --- | --- | --- | --- | --- |
| `satellite_host` | `SATELLITE_HOST` | `[satellite].host` | *(required)* | Hostname or IP; no built-in device IP |
| `satellite_port` | `SATELLITE_PORT` | `[satellite].port` | `6053` | Integer `1..65535` |
| `satellite_noise_psk` | `SATELLITE_NOISE_PSK` | *(env only)* | `None` | Optional ESPHome Noise PSK (excluded from repr/logs) |
| `satellite_password` | `SATELLITE_PASSWORD` | *(env only)* | `None` | Optional legacy API password (excluded from repr/logs) |
| `stt_uri` | `STT_URI` | `[stt].uri` | `tcp://172.16.0.50:10300` | `tcp://` URI with explicit port |
| `hermes_base_url` | `HERMES_BASE_URL` | `[hermes].base_url` | `http://127.0.0.1:8642/v1` | `http://` or `https://`; `/chat/completions` appended once |
| `hermes_model` | `HERMES_MODEL` | `[hermes].model` | `hermes-agent` | Non-empty model identifier |
| `hermes_api_key` | `API_SERVER_KEY` | *(env only)* | *(required)* | Bearer token for Hermes (excluded from repr/logs) |
| `tts_uri` | `TTS_URI` | `[tts].uri` | `tcp://172.16.0.50:10200` | `tcp://` URI with explicit port |
| `tts_voice` | `TTS_VOICE` | `[tts].voice` | `el_GR-rapunzelina-medium` | Configured Piper voice name |
| `request_timeout` | `REQUEST_TIMEOUT` | `[service].request_timeout` | `60.0` | Finite positive seconds |
| `max_capture_seconds` | `MAX_CAPTURE_SECONDS` | `[service].max_capture_seconds` | `30.0` | Finite positive seconds |
| `silence_seconds` | `SILENCE_SECONDS` | `[service].silence_seconds` | `0.8` | Finite positive seconds after detected speech |
| `speech_threshold` | `SPEECH_THRESHOLD` | `[service].speech_threshold` | `500` | Integer RMS energy `1..32767` |
| `output_sample_rate` | `OUTPUT_SAMPLE_RATE` | `[service].output_sample_rate` | `16000` | One of `8000, 16000, 22050, 24000, 44100, 48000` |
| `reconnect_initial` | `RECONNECT_INITIAL` | `[service].reconnect_initial` | `1.0` | Finite positive seconds |
| `reconnect_max` | `RECONNECT_MAX` | `[service].reconnect_max` | `30.0` | Finite positive seconds, `>= reconnect_initial` |
| `log_level` | `LOG_LEVEL` | `[service].log_level` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL` |

### Hermes Loopback vs Remote URL

- **Default (`http://127.0.0.1:8642/v1`)**: targets a Hermes API server running on the same host as this bridge.
- **Remote deployment example (`http://172.16.0.50:8642/v1`)**: set `HERMES_BASE_URL` or `[hermes].base_url` when Hermes runs on another LAN host.

### Non-Secret TOML Example

Save non-secret configuration as e.g. `satellite.toml` (never place `API_SERVER_KEY`, `SATELLITE_NOISE_PSK`, or `SATELLITE_PASSWORD` in this file):

```toml
[satellite]
host = "192.0.2.10"
port = 6053

[stt]
uri = "tcp://172.16.0.50:10300"

[hermes]
# Default is "http://127.0.0.1:8642/v1"; set a remote LAN host if Hermes runs elsewhere:
base_url = "http://172.16.0.50:8642/v1"
model = "hermes-agent"

[tts]
uri = "tcp://172.16.0.50:10200"
voice = "el_GR-rapunzelina-medium"

[service]
request_timeout = 60.0
max_capture_seconds = 30.0
silence_seconds = 0.8
speech_threshold = 500
output_sample_rate = 16000
reconnect_initial = 1.0
reconnect_max = 30.0
log_level = "INFO"
```

## Running the Service

Verify CLI help via either the installed console script or the Python module entrypoint:

```bash
.venv/bin/hermes-voice-satellite --help
.venv/bin/python -m hermes_voice_satellite --help
```

Export secrets in the environment (placeholders shown below) and launch with `--config`:

```bash
export API_SERVER_KEY="<your-hermes-api-key>"
export SATELLITE_NOISE_PSK="<optional-base64-esphome-noise-psk>"
# export SATELLITE_PASSWORD="<optional-legacy-esphome-password>"

.venv/bin/hermes-voice-satellite --config satellite.toml
```

Or run purely from environment variables without a TOML file:

```bash
export SATELLITE_HOST="<your-satellite-ip-or-hostname>"
export API_SERVER_KEY="<your-hermes-api-key>"
.venv/bin/python -m hermes_voice_satellite
```

Send `SIGINT` (Ctrl-C) or `SIGTERM` for graceful shutdown: active capture/pipeline/playback tasks are cancelled and awaited, the voice-assistant subscription is unsubscribed once, the ESPHome API connection is disconnected, and the HTTP client is closed.

### Running as a systemd service (optional)

`deploy/hermes-voice-satellite.service` is a ready-to-adapt unit. It expects the repo at `/opt/hermes-voice-satellite`, a venv there, `satellite.toml` for non-secret settings, and an `EnvironmentFile` holding the secrets:

```bash
sudo cp deploy/hermes-voice-satellite.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now hermes-voice-satellite
journalctl -u hermes-voice-satellite -f
```

### Logging

Logs are emitted to `stderr` as single-line JSON objects containing only allowlisted operational metadata (`timestamp`, `level`, `logger`, `event`, `stage`, `attempt`, `delay_seconds`, `state`, `reason`, `error_type`, `generation`, `sample_rate`, `chunk_count`, `expected`, `missing_features`, `host`, `port`). Transcripts, chat replies, audio bytes, HTTP response bodies, and secrets are never logged.

## Manual Hardware Smoke Test (Optional)

Hardware verification requires a real configured ESPHome satellite and live Wyoming/Hermes services and is intentionally outside automated unit tests:

1. Ensure no other native API voice-assistant client (such as Home Assistant) is subscribed to the satellite.
2. Start `hermes-voice-satellite` with your device host and secrets exported.
3. Confirm a `satellite_connected` JSON log event (and no `unsupported_device` error).
4. Trigger the device's onboard wake word, speak a short phrase (e.g., Greek or English), and pause until local VAD finalizes capture.
5. Verify audible playback from the satellite speaker at natural pitch/speed and confirm a clean second turn works after playback completes.

## Troubleshooting

- **Occupied native voice subscription / Home Assistant client conflict**: ESPHome's `voice_assistant` component only supports one active voice-assistant subscriber at a time. If Home Assistant (or another process) is connected to the satellite, disable or disconnect that client from the satellite before running `hermes-voice-satellite`.
- **API Noise PSK / password errors (`InvalidEncryptionKeyAPIError`, `RequiresEncryptionAPIError`, `InvalidAuthAPIError`)**: Confirm `SATELLITE_NOISE_PSK` matches the device's `api: encryption: key:` (base64 32-byte key) or `SATELLITE_PASSWORD` matches its API password. Keep secrets strictly in environment variables.
- **Native audio / speaker feature mismatch (`Compatibility error: Satellite firmware lacks required native voice-assistant features: ...`)**: Your firmware must expose `VOICE_ASSISTANT`, `API_AUDIO`, and `SPEAKER` (an ESPHome `voice_assistant` configured with a direct `speaker:`). Firmwares that only expose `media_player:` without `SPEAKER` cannot receive raw PCM over `send_voice_assistant_audio` and are explicitly rejected rather than falling back to HTTP playback.
- **Wyoming whisper / piper reachability or unknown voice**: Verify `STT_URI` and `TTS_URI` (`tcp://host:port`) are reachable from the host running this service, and verify `TTS_VOICE` (default `el_GR-rapunzelina-medium`) is installed on your Piper server. Stage failures emit a sanitized `VOICE_ASSISTANT_ERROR` + `RUN_END` without disconnecting the satellite.
- **Wrong speaker pitch or playback speed (`OUTPUT_SAMPLE_RATE`)**: Piper commonly synthesizes at `22050 Hz`; this service resamples to `OUTPUT_SAMPLE_RATE` (default `16000 Hz`). Set `OUTPUT_SAMPLE_RATE` to match the sample rate configured on your ESPHome `speaker:` component.
- **Hermes authentication or timeouts**: Verify `API_SERVER_KEY` is accepted by the Hermes server at `HERMES_BASE_URL` (remember default is loopback `http://127.0.0.1:8642/v1`, while a LAN host like `http://172.16.0.50:8642/v1` must be configured explicitly). Increase `REQUEST_TIMEOUT` if cold model inference exceeds 60 seconds.
- **Local VAD cuts off too early or never triggers**: Raise `SPEECH_THRESHOLD` (e.g., `800`–`1500`) in noisy rooms if background noise prevents silence detection, or lower it (e.g., `200`–`400`) for quiet microphones. Adjust `SILENCE_SECONDS` (default `0.8`) for longer pauses between words, and `MAX_CAPTURE_SECONDS` (default `30.0`) to bound maximum turn duration.
