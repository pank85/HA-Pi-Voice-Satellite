# INSTALL.md — instructions for a Hermes agent

You are a Hermes agent asked to stand up `hermes-voice-satellite` on a machine.
Follow the steps in order. Verify after each step; do not skip verification.
Never print secrets (API keys, PSK, passwords) into logs or chat.

## 0. Understand the goal

The service bridges an ESPHome voice satellite (Home Assistant Voice Preview
Edition or similar) to:

- a Wyoming STT server (faster-whisper / whisper)
- the Hermes OpenAI-compatible HTTP API
- a Wyoming TTS server (piper)

No Home Assistant is involved in the audio or conversation path.

## 1. Check the host

Check Docker and Compose (`docker --version`, `docker compose version`). Collect
from the user the satellite address and API encryption key; for Hermes mode,
the Hermes API base URL and bearer key; for the optional Home Assistant fast
path, its URL and long-lived token. Do not print secrets. A Python 3.11+ source
install is an alternative, not a prerequisite for the Docker stack.

## 2. Start the unified stack

    git clone <repo-url> hermes-voice-satellite
    cd hermes-voice-satellite
    docker compose -f deploy/docker-compose.yml up -d --build
    docker compose -f deploy/docker-compose.yml ps

Compose builds the bridge and whisper images and starts the satellite bridge,
web UI, Wyoming whisper and piper, and the Piper HTTP adapter. Model downloads
can delay readiness on first start. The one-shot `init` service initializes the
shared config volume only if the configuration does not already exist. Check
service logs if a container fails to start.

Open `http://127.0.0.1:8080/` on the Docker host. Configure the satellite,
its API encryption key, and the Hermes URL and key in Settings. For HA-only mode,
configure the Home Assistant URL and token and enable HA-only instead; no Hermes
key is needed. HA-only still requires the satellite, STT and TTS, and supports
only recognized direct commands, not general conversation. Secrets are write-only.
After saving, restart the bridge and inspect its logs:

    docker compose -f deploy/docker-compose.yml restart satellite
    docker compose -f deploy/docker-compose.yml logs -f satellite

The UI and bridge share `/config/satellite.toml` (non-secret settings) and
`/config/.env` (secrets, mode `0600`) in a Docker volume. The bridge logs to
Docker; its live status is unavailable in the UI. The bridge loads settings on
startup; saving in the UI does not restart it. Never
put secrets into TOML, Git, logs, or chat. Existing config is not overwritten
by `init` on later starts.

Within Compose, Wyoming endpoints are `tcp://whisper:10300` and
`tcp://piper:10200`. Host ports 8080 (UI), 10300 (whisper), 10200 (piper),
and 8093 (Piper HTTP) bind to loopback by default. From another machine use an
SSH tunnel or deliberately secure any changed exposure. Piper HTTP provides
`/healthz`, `/v1/models`, and `POST /v1/audio/speech` returning WAV.
Inside a container, `127.0.0.1` refers to that container, not the Docker host.
Use `host.docker.internal` for a service on the Docker host, or a reachable LAN
address for another machine. Host services must listen on an interface reachable
from Docker. Configure external speech endpoints in Settings if used. Set
`UI_PORT`, `PIPER_PORT`, `WHISPER_PORT`, or `PIPER_HTTP_PORT` before Compose
startup to change host ports; the internal service ports stay the same.
The Compose UI status page does not reliably show bridge status or logs because
the bridge writes to container output; use `docker compose ... logs satellite`.

## 3. Verify firmware and a voice turn

The device must expose `VOICE_ASSISTANT`, `API_AUDIO`, and `SPEAKER`; stock
Voice PE firmware may lack `SPEAKER`. See `firmware/README.md` for building,
flashing and recovery. An ESPHome firmware dashboard is optional, separate from
the Compose stack, and is not required. Do not work around a
missing speaker feature. The satellite's health check is only process liveness,
not proof of a connection or working speech.

Check the satellite logs for connection, then ask the human to trigger the wake
word, speak a short sentence, and pause. Check for `turn_started`,
`capture_finalized`, and `playback_completed`, and ask whether playback sounded
clean. No Home Assistant client may hold the device's single voice subscription.

## 4. Alternative: source installation

Install Python 3.11+, then from the repository root:

    python3 -m venv .venv
    .venv/bin/pip install -e ".[test]"
    .venv/bin/python -m pytest -q
    cp .env.example .env
    chmod 600 .env
    cp satellite.example.toml satellite.toml

Configure reachable Wyoming STT/TTS and Hermes (or HA-only) endpoints in the
TOML and put secrets only in `.env`. Verify firmware with exported
`SATELLITE_HOST` and `SATELLITE_NOISE_PSK` using
`.venv/bin/python scripts/check_satellite.py`. Then run:

    set -a; . ./.env; set +a
    .venv/bin/hermes-voice-satellite --config satellite.toml

For the optional source UI, run `.venv/bin/hermes-voice-satellite-ui --config
satellite.toml --env-file .env`; it binds to loopback by default. Restart the
source service after saving settings. For Voice PE firmware in this repository,
set the output sample rate to 48000. See `README.md` for complete settings.

## 5. Adopt the Hermes skill (optional)

The operational skill is in `skill/hermes-voice-satellite/`. Install it with
`hermes skills install ./skill/hermes-voice-satellite` if supported, or copy it
to `~/.hermes/skills/devops/` and verify it appears in a new session. Replace an
older copy rather than merging it by hand.

## 7. Common problems

- `UnsupportedDeviceError`: firmware lacks `VOICE_ASSISTANT | API_AUDIO | SPEAKER`.
- `capture_invalid_audio / multi_channel_unsupported`: firmware sends more
  than one mic channel; use a single microphone tap.
- Chipmunk / fast-forward audio: `OUTPUT_SAMPLE_RATE` does not match the
  satellite speaker chain (Voice PE firmware here wants 48000).
- Choppy audio with gaps: do not hand-pace the stream; the service uses an
  absolute schedule with a 100 ms prefill.
- STT mishears Greek: check the whisper model; `small` is the sweet spot on a
  CPU-only host (medium is ~3x slower with marginal gain).
- `pipeline_error ... stage: stt`: the STT container was restarting or
  unreachable; check `docker logs whisper` and retry.
