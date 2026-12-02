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

    python3 --version        # must be >= 3.11
    docker --version         # optional, for STT/TTS containers

Collect from the user (ask, do not assume):

- satellite IP and its `api: encryption: key`
- Hermes API base URL and `API_SERVER_KEY`
- STT and TTS host/port (defaults `tcp://HOST:10300`, `tcp://HOST:10200`)

## 2. Install the service

    git clone <repo-url> hermes-voice-satellite
    cd hermes-voice-satellite
    python3 -m venv .venv
    .venv/bin/pip install -e ".[test]"
    .venv/bin/python -m pytest -q      # expect: 175 passed

If tests fail, stop and report the failure. Do not continue.

## 2b. Adopt the Hermes skill

The repo ships the operational skill in `skill/hermes-voice-satellite/`. Install
it into your skills directory so future sessions load it automatically:

    mkdir -p ~/.hermes/skills/devops
    cp -r skill/hermes-voice-satellite ~/.hermes/skills/devops/

(If a `hermes` CLI with a skill install command is available, prefer
`hermes skills install ./skill/hermes-voice-satellite`.) Verify with
`skills_list` / a new session: `hermes-voice-satellite` must appear under
`devops`. If an older copy exists, replace it, do not merge by hand.

## 3. Start STT, TTS, and (optional) Web UI

If the user already runs Wyoming whisper/piper, skip those services. Otherwise
use `deploy/docker-compose.yml` (ships `whisper`, `piper`, and `ui`, all
published strictly on `127.0.0.1`):

    docker compose -f deploy/docker-compose.yml up -d whisper piper
    docker logs --tail 5 whisper    # expect a final "Ready"
    docker logs --tail 5 piper     # expect a final "Ready"

The faster-whisper image is local (`local/wyoming-faster-whisper`); build it
from `deploy/faster-whisper/Dockerfile` if it is missing:

    docker build -t local/wyoming-faster-whisper deploy/faster-whisper

To also start the configuration web UI in Compose (mounted read-write on the
shared `config` volume at `/config`, reachable at `http://127.0.0.1:8080`):

    docker compose -f deploy/docker-compose.yml up -d ui

## 4. Verify the satellite firmware

    export SATELLITE_HOST=<ip>
    export SATELLITE_NOISE_PSK='<psk>'
    .venv/bin/python scripts/check_satellite.py    # expect exit 0

Exit 1 lists missing features. The most common blocker is missing `SPEAKER`
on stock Voice PE firmware: flash `firmware/` (see `firmware/README.md`), do
not try to work around it.

## 5. Configure

Settings live in two files:

- **Non-secret settings**: `satellite.toml` (or `/config/satellite.toml` when
  using the shared Docker Compose `config` volume).
- **Secrets**: `.env` with `0600` permissions (or `/config/.env` in the shared
  Docker Compose `config` volume). Secrets are rejected in `satellite.toml`.

To configure manually:

    cp .env.example .env            # fill values in, chmod 600 .env, never commit .env
    cp satellite.example.toml satellite.toml

Or start the local web UI (binds `127.0.0.1:8080` by default) to edit settings
and write `.env` (`0600`) / `satellite.toml` from a browser:

    .venv/bin/hermes-voice-satellite-ui --config satellite.toml --env-file .env

Open `http://127.0.0.1:8080/` for settings (secrets are write-only and never
displayed back) and `http://127.0.0.1:8080/status` for the `SatelliteState` and
recent log lines. The UI intentionally does not include a restart button;
restart the service manually or via systemd/Docker after saving changes.

Required environment variables:

- `API_SERVER_KEY` (Hermes API bearer key)
- `SATELLITE_NOISE_PSK` (or `SATELLITE_PASSWORD`)

Common settings:

- `SATELLITE_HOST`
- `HERMES_BASE_URL` (default `http://127.0.0.1:8642/v1`)
- `HERMES_MODEL` (default `hermes-agent`)
- `STT_URI`, `STT_MODEL` (default `small`), `STT_LANGUAGE` (default `el`)
- `TTS_URI`, `TTS_VOICE`, `TTS_LENGTH_SCALE` (default `1.15`)
- `OUTPUT_SAMPLE_RATE`: set it to the rate the satellite speaker expects.
  For the Voice PE firmware in `firmware/` use `48000`.

## 6. Run and verify

    set -a; . ./.env; set +a
    .venv/bin/hermes-voice-satellite --config satellite.toml

Expect in the logs:

    service_starting ... satellite_connected ...

Then ask the human to trigger the wake word, speak one short sentence and
pause. Expect `turn_started`, `capture_finalized`, `playback_completed`.
`playback_completed` alone does not prove the sound is good: ask the human
if it was clean.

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
