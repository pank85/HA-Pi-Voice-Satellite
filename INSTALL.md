# INSTALL.md — deployment notes for HA Pi Voice Satellite

This project is a self-contained ESPHome voice satellite with an embedded Pi
conversation agent. Follow the steps in order and verify each one. Never print
secrets (API keys, PSK, passwords) into logs or chat.

For an AI-assisted install, paste `install/INSTALL_PROMPT.md` into an LLM with
repository access. `install/` also has a minimal Compose file (app only, speech
from online credentials or host Wyoming services) and an advanced one (app plus
local faster-whisper and Piper), each with an environment template.

## 0. Understand the goal

The stack bridges an ESPHome voice satellite (Home Assistant Voice Preview
Edition or similar) to:

- a Wyoming STT server (faster-whisper / whisper) or an OpenAI-compatible STT
  endpoint
- the embedded Pi agent (`pi-agent/`, Pi SDK with a durable on-disk session)
- a Wyoming TTS server (piper) or an OpenAI-compatible TTS endpoint

No Home Assistant is involved in the audio or conversation path. It is
optional for the simple-command fast path and for HA-only mode.

## 1. Check the host

Check Docker and Compose (`docker --version`, `docker compose version`). Collect
from the user: the satellite address and API encryption key; an
OpenAI-compatible LLM endpoint, model and optional API key; STT/TTS addresses; and, for the optional
Home Assistant fast path, its URL and long-lived token. Do not print secrets.

A Python 3.11+ source install is an alternative, not a prerequisite for the
Docker stack.

## 2. Start the unified stack

    git clone <repo-url> ha-pi-voice-satellite
    cd ha-pi-voice-satellite
    docker compose -f deploy/docker-compose.yml up -d --build
    docker compose -f deploy/docker-compose.yml ps

The `app` service is the whole stack: its entrypoint starts the embedded Pi
agent on loopback, the satellite bridge, the web UI and the Piper HTTP adapter,
and seeds the shared config volume only when the configuration does not already
exist. The Compose file does not include Whisper, Piper or Home Assistant; point
the app at those services or use HTTP speech endpoints.

Open `http://127.0.0.1:8080/` on the Docker host. Configure the satellite and
its API encryption key on the Device page, speech providers on the Voice page,
and the Pi agent URL, reply language, LLM URL/model, `LLM_API_KEY`
and optional web-search keys on Settings. For HA-only mode, configure the Home
Assistant URL and token and enable HA-only; no LLM model is needed then, but the
mode supports only recognized direct commands, not general conversation.
Secrets are write-only. After saving, restart the affected services and inspect
logs:

    docker compose -f deploy/docker-compose.yml restart app
    docker compose -f deploy/docker-compose.yml logs -f app

The Status page also has a real terminal (Terminal tab) running the Pi CLI in
the app container. Use it to connect providers with `/login` and switch models
with `/model`. These changes apply to the CLI; voice replies use the embedded
agent's `LLM_*` settings, so change those in the UI and restart for voice. Exit
Pi to get a shell in the container. The terminal is an administrative shell, so
keep the UI on a trusted network. See `docs/pi-terminal.md` for the full
provider guide.

The UI and the embedded services share `/config/satellite.toml` (non-secret
settings) and `/config/.env` (secrets and Pi runtime settings, mode `0600`) in a
Docker volume. Services load settings at startup; saving in the UI does not
restart them. Never put secrets into TOML, Git, logs, or chat. Existing config is
not overwritten by the entrypoint on later starts.

Pi CLI and agent state (`settings.json`, `models.json`, `auth.json` and
`skills/`) is kept in `/config/pi-agent`. Compose mounts that directory from
the `pi-config` volume by default, so provider logins, model settings and user
skills survive container recreation. To keep it in a host directory instead,
set `PI_CONFIG_DIR` in `.env` (the path must be writable by container UID
10001). Back it up because `auth.json` may contain credentials.

Host ports 8080 (UI), 8093 (Piper HTTP), 10300 (whisper) and 10200 (piper) are
examples; bind them to loopback by default. The Pi agent listens on loopback
inside the app container and is never published. From another machine use an
SSH tunnel or deliberately secure any changed exposure. Inside a container,
`127.0.0.1` refers to that container, not the Docker host. Use
`host.docker.internal` for a service on the Docker host, or a reachable LAN
address for another machine. Host services must listen on an interface
reachable from Docker. Set `UI_PORT` or `PIPER_HTTP_PORT` before Compose startup
to change host ports; internal service ports stay the same.

## 3. Verify firmware and a voice turn

The device must expose `VOICE_ASSISTANT`, `API_AUDIO`, and `SPEAKER`; stock
Voice PE firmware may lack `SPEAKER`. See `firmware/README.md` for building,
flashing and recovery. An ESPHome firmware dashboard is optional, separate from
the Compose stack, and not required. The satellite health check is only process
liveness, not proof of a connection or working speech.

Check the satellite logs for connection, then ask the human to trigger the wake
word, speak a short sentence, and pause. Check for `turn_started`,
`capture_finalized`, and `playback_completed`, and ask whether playback sounded
clean. No Home Assistant client may hold the device's single voice subscription.

## 4. Alternative: source installation

Install Python 3.11+ and Node with `node:sqlite`, then from the repository root:

    python3 -m venv .venv
    .venv/bin/pip install -e ".[test]"
    npm ci --prefix pi-agent
    .venv/bin/python -m pytest -q
    npm test --prefix pi-agent
    cp .env.example .env
    chmod 600 .env
    cp satellite.example.toml satellite.toml

Configure reachable STT/TTS and LLM settings in `.env`, and put
secrets only in `.env`. Verify firmware with exported `SATELLITE_HOST` and
`SATELLITE_NOISE_PSK` using `.venv/bin/python scripts/check_satellite.py`. Then:

    set -a; . ./.env; set +a
    npm start --prefix pi-agent &
    .venv/bin/ha-pi-voice-satellite --config satellite.toml

For the optional source UI, run `.venv/bin/ha-pi-voice-satellite-ui --config
satellite.toml --env-file .env`; it binds to loopback by default. Restart the
source service after saving settings. For Voice PE firmware in this repository,
set the output sample rate to 48000. See `README.md` for complete settings.

## 5. Optional agent skill

The operational skill is in `skill/ha-pi-voice-satellite/`. The container
installs it into `/config/pi-agent/skills/` on first start; an existing copy is
left untouched, so replace it manually when you want the bundled version. For
another coding agent, install or copy that directory into its skills location
and verify it appears in a new session.

## 6. Common problems

- `UnsupportedDeviceError`: firmware lacks `VOICE_ASSISTANT | API_AUDIO | SPEAKER`.
- `capture_invalid_audio / multi_channel_unsupported`: firmware sends more
  than one mic channel; use a single microphone tap.
- Chipmunk / fast-forward audio: `OUTPUT_SAMPLE_RATE` does not match the
  satellite speaker chain (Voice PE firmware here wants 48000).
- Choppy audio with gaps: do not hand-pace the stream; the service uses an
  absolute schedule with a 100 ms prefill.
- STT mishears Greek: check the whisper model; `small` is the sweet spot on a
  CPU-only host (medium is ~3x slower with marginal gain).
- `pipeline_error ... stage: stt`: the STT service was restarting or
  unreachable; check its logs and retry.
- `pipeline_error ... stage: pi`: check `docker compose ... logs pi`; usually a
  missing model, bad `LLM_URL`/`LLM_MODEL`, an invalid
  `LLM_API_KEY`, or an unreachable endpoint.
