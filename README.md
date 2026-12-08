# HA Pi Voice Satellite

Self-contained voice satellite built on the
[Home Assistant Voice Preview Edition (Voice PE)](https://www.home-assistant.io/voice-pe/)
ESPHome device. The ESPHome native API carries microphone and speaker audio;
local or hosted STT/TTS services do the speech conversion; and an embedded
[Pi](https://github.com/earendil-works/pi) agent from the
[Pi SDK](https://github.com/earendil-works/pi) handles the conversation. The Pi agent runs as a supervised child inside the same
container and keeps a durable, append-only Pi session on disk, so
conversation state survives restarts.

Home Assistant is optional and is never in the audio path: when its URL and
token are configured, recognized simple HA commands can take a fast path
instead of calling the agent, and the agent gets a `home_assistant` tool for
the remaining HA reads and service calls.

## Architecture

```text
ESPHome satellite
  └─ app (Python)
       ├─ STT  (Wyoming whisper or OpenAI-compatible HTTP)
       ├─ Home Assistant fast path (optional)
       ├─ PiChat ──HTTP──> Pi agent (Node, loopback)
       │                      └─ Pi SDK + durable session
       └─ TTS  (Wyoming piper or OpenAI-compatible HTTP)
```

- `src/ha_pi_voice_satellite/` is the audio, pipeline, satellite client, web UI
  and configuration code.
- `pi-agent/` is the Pi conversation runtime: `POST /turn` runs one prompt in
  a durable session; `POST /reset` starts a fresh session; `GET /health` reports
  liveness.
- `deploy/docker-compose.yml` runs one app container that starts the Pi agent,
  the web UI, the Piper bridge and the satellite. The app reaches Pi at
  `http://127.0.0.1:8091`; only speech services (and optionally Home Assistant)
  live outside the container.

## Deployment

From the repository root:

```bash
cp .env.example .env      # optional: Compose defaults and model credentials
docker compose -f deploy/docker-compose.yml up -d --build
docker compose -f deploy/docker-compose.yml logs -f app
```

Published images are available on Docker Hub as
`pank85/ha-pi-voice-satellite` (`latest`); Compose builds the same tag locally
unless you pull it first.

For an AI-assisted or step-by-step bring-up, follow
`docs/prompts/container.md`. Minimal and advanced Compose installs (online
speech, or local whisper/piper) plus an LLM installation prompt live in
`install/`.

The Compose stack runs one `app` container:

- `app`: the satellite service, web UI and Piper HTTP bridge, plus a supervised
  Pi agent on loopback with its durable session on the `pi-data` volume. On
  first start the entrypoint seeds `/config/satellite.toml` from the example,
  rewriting loopback speech URIs to `host.docker.internal`; existing
  configuration is never overwritten.

The Compose file does **not** bundle Whisper, Piper or Home Assistant. Run the
speech services you need separately and point the app at reachable addresses,
or use OpenAI-compatible HTTP speech endpoints.

The UI is published at `127.0.0.1:${UI_PORT:-8080}` and the Piper bridge at
`127.0.0.1:${PIPER_HTTP_PORT:-8093}`. These are host-loopback bindings, not LAN
access. For remote administration use an authenticated, encrypted access method
such as an SSH tunnel.

**Security:** the UI and the Pi agent have no authentication. The Pi agent
binds to loopback inside the container and its port is never published. Keep
the container on a private network. Anyone who can
reach the UI can change configuration, issue device actions and read or write
the session. Do not expose either port to an untrusted network. Secret fields
are write-only in the UI, not a substitute for access control.

Open `http://127.0.0.1:8080` on the Docker host. Configure Device, Voice and
Settings, save each form, then restart the app:

```bash
docker compose -f deploy/docker-compose.yml restart app
```

The UI saves non-secret settings in `/config/satellite.toml`, and supported
secrets and Pi runtime settings in `/config/.env` (mode `0600`). The app
entrypoint loads that file at startup and passes the same environment to the Pi
agent, which also reads `LLM_*` model settings and search keys from it. Protect
the volume and its backups.

Pi CLI state lives in `/config/pi-agent`: `settings.json`, `models.json`,
provider logins in `auth.json`, and `skills/`. Compose mounts that directory
from the `pi-config` volume (or from `PI_CONFIG_DIR` when set) so installed
skills, provider logins and model choices survive container recreation. Back it
up too; `auth.json` can contain credentials.

## Web UI

- **Device** (`/device`): satellite connection settings, optional Home
  Assistant command credentials, and controls actually advertised by the
  connected ESPHome device. Missing entities are not fabricated.
- **Voice** (`/voices`): STT/TTS provider settings, installed and downloadable
  voices, and voice preview.
- **Settings** (`/`): conversation mode, Pi agent URL, reply language, system
  prompt, LLM URL/model/API key and web-search keys.
- **Home Assistant** (`/home-assistant`): optional HA URL and long-lived
  access token.
- **HA FastPath** (`/ha-fastpath`): HA-only mode, spoken keyword sets and the
  entity-cache refresh action.
- **Advanced** (`/advanced`): audio, service and other low-level runtime
  settings.
- **Status** (`/status`): service status, the shared conversation (live-updated, with Chat/Terminal views and a "New conversation" reset that starts a fresh Pi session), and logs. The Terminal view is a real PTY-backed Pi CLI: run `/login` there to connect a provider and `/model` to switch models. Provider and model changes apply to the CLI immediately and to the embedded agent on its next start, so restart the app after changing the model.

Each settings form merges its own fields into the existing configuration;
omitted fields and blank secrets are preserved. Validation failures do not save
invalid values. Changes require a restart of the affected service.

### LLM model settings

The embedded agent needs an OpenAI-compatible endpoint, a model id and
optionally an API key:

| Setting | Where |
| --- | --- |
| OpenAI-compatible base URL | Settings page → `LLM_URL`, stored in `/config/.env` |
| Model id | Settings page → `LLM_MODEL`, stored in `/config/.env` |
| API key | Settings page → `LLM_API_KEY`, stored in `/config/.env` |

The app container loads `/config/.env` when it starts; non-empty file values
override same-named Compose environment values. `.env` at the repository root
is still a convenient way to set defaults for Compose, and empty UI values leave
those defaults in place. Restart the `app` service after changing model
settings; this restarts the Pi agent too.

## Conversation modes and speech providers

By default a transcript goes to the embedded Pi agent. When Home Assistant URL
and token are configured, recognized simple HA commands can use the REST fast
path first. A command that cannot be parsed or resolved falls through to the
agent; an HA request or service-call error is not a guaranteed fallback and can
fail the turn.

Home Assistant-only mode (`HASS_ONLY=true` or `[homeassistant] only = true`)
requires `HASS_TOKEN` and never calls the agent: unmatched transcripts get a
fixed Greek not-understood reply. It supports only simple HA commands and
entity matching, not general conversation. Audio and STT/TTS still use the
configured satellite and speech providers.

Entity matching compares the spoken target against friendly names, entity ids
and Assist aliases (read from the HA entity registry over the WebSocket API;
names only if that is unavailable). The entity list is cached in
`ha_entities.json` next to `satellite.toml`, refreshed in the background after
an hour (a turn always answers from the old cache and never waits for HA) and
on demand from the HA FastPath page. A failed refresh keeps serving the stale
cache. The keyword sets (`on_words`, `off_words`, `open_words`, `close_words`,
`generic_words` in `[homeassistant]`, editable in the UI) replace the built-in
Greek/English defaults when set.

The voice system prompt is configurable as `[pi] system_prompt`
(`PI_SYSTEM_PROMPT`), also on the Settings page. It is prepended to every
transcribed request and may contain `{language}` (spoken language name) and
`{language_code}` (ISO code). Empty means the built-in speakable-answer prompt.

`tcp://` STT and TTS URIs select Wyoming services (normally Whisper and Piper);
HTTP(S) URIs select OpenAI-compatible speech endpoints. Supply their
keys as needed. The UI does not provision a provider. Defaults are Greek
(`STT_LANGUAGE=el`, `PI_REPLY_LANGUAGE=el`) and Piper voice
`el_GR-rapunzelina-medium`.

## Configuration and credentials

Runtime precedence in the Python app is environment variable, then TOML value,
then built-in default. The device host is required. Secrets are environment
variables, never TOML. In Compose, `/config/.env` supplies them at container
start. The LLM URL and model are environment-only runtime settings (no
TOML equivalent) so the Pi agent can read the same file.

| Purpose | Environment variable | Default / notes |
| --- | --- | --- |
| ESPHome native API | `SATELLITE_HOST`, `SATELLITE_PORT`, `SATELLITE_NOISE_PSK`, `SATELLITE_PASSWORD` | Host required; port 6053; PSK or legacy password as configured on the device |
| Pi agent (app side) | `PI_AGENT_URL` | `http://127.0.0.1:8091` |
| Pi agent (runtime side) | `PI_HOST`, `PI_PORT`, `PI_SESSION_DIR`, `PI_WORKSPACE`, `ENV_FILE`, `PI_CODING_AGENT_DIR` | `127.0.0.1`, `8091`, `./sessions` (Compose: `/data/sessions`), app cwd (Compose: `/data`), unset, unset (Compose: `/config/pi-agent`) |
| LLM | `LLM_URL`, `LLM_MODEL`, `LLM_API_KEY` | URL and model required for the service; key is secret |
| Pi reply | `PI_REPLY_LANGUAGE`, `PI_SYSTEM_PROMPT` | `el`, built-in prompt |
| Web search | `TAVILY_API_KEY`, `BRAVE_SEARCH_API_KEY`, `TAVILY_SEARCH_URL`, `SEARXNG_URL` | Tavily wins, then Brave, then keyless SearXNG if configured |
| Optional HA commands | `HASS_URL`, `HASS_TOKEN`, `HASS_ONLY` | `http://127.0.0.1:8123`, secret token, `false` |
| STT | `STT_URI`, `STT_MODEL`, `STT_LANGUAGE`, `STT_API_KEY` | `tcp://127.0.0.1:10300`, `small`, `el`; key for HTTP provider |
| TTS | `TTS_URI`, `TTS_VOICE`, `TTS_MODEL`, `TTS_LENGTH_SCALE`, `TTS_API_KEY` | `tcp://127.0.0.1:10200`, `el_GR-rapunzelina-medium`, `tts-1`, `1.15` |
| Audio / service | `REQUEST_TIMEOUT`, `MAX_CAPTURE_SECONDS`, `SILENCE_SECONDS`, `SPEECH_THRESHOLD`, `OUTPUT_SAMPLE_RATE`, `RECONNECT_INITIAL`, `RECONNECT_MAX`, `LOG_LEVEL` | `60`, `30`, `0.8`, `500`, `16000`, `1`, `30`, `INFO` |

Loopback defaults apply to source deployments; Compose's initial TOML
substitutes `host.docker.internal` for the default Wyoming addresses. The
ESPHome Noise PSK authenticates the native device connection and is **not** a
Home Assistant long-lived access token. `HASS_TOKEN` is a separate credential
used only for optional HA REST commands. Neither belongs in version control.

## Source development

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[test]'
npm ci --prefix pi-agent
cp satellite.example.toml satellite.toml
cp .env.example .env && chmod 600 .env
# Edit satellite.toml and .env (LLM_URL, LLM_MODEL, ...).
set -a; . ./.env; set +a
npm start --prefix pi-agent &          # Pi conversation service
.venv/bin/ha-pi-voice-satellite --config satellite.toml
# In a separate terminal, for local administration:
.venv/bin/ha-pi-voice-satellite-ui --config satellite.toml --env-file .env
.venv/bin/python -m pytest -q          # Python tests
npm test --prefix pi-agent            # Pi service tests (offline, mock provider)
```

For source deployment export secrets in the satellite process environment;
starting the UI separately does not restart that process or inject its saved
secrets into it. The Pi service needs a Node runtime with `node:sqlite`.

## Project name

The canonical distribution name is `ha-pi-voice-satellite` (display name
"HA Pi Voice Satellite"); the GitHub repository is `HA-Pi-Voice-Satellite`.
The checkout directory name is local only, not a package or service name.

## Firmware and hardware

The ESPHome device must advertise `VOICE_ASSISTANT`, `API_AUDIO` and `SPEAKER`
for the native client. The custom Voice PE configuration is
`firmware/home-assistant-voice.yaml`; `firmware/README.md` describes its build
environment and recovery, and `docs/prompts/firmware.md` is the AI-assisted
build/flash runbook. Stock firmware should not be assumed to expose a
wake-word selector or the required speaker capability.

The bundled custom firmware has no wake-word model selector: its phrase model is
`okay_nabu`. Its separate `Wake word sensitivity` control is not a model
selector. The UI can show a wake-word selector only if the connected firmware
actually advertises such an entity; stock firmware should not be assumed to do
so.

This UI-only release excludes the proposed modified firmware. That modification
has not been validated or compiled and is not ready for flashing; only the
previous baseline configuration was validated and compiled. No hardware test or
flash was performed. Acoustic detection and the microphone/speaker path require
physical verification. For a known validated firmware build, disconnect other
voice-assistant subscribers, run `scripts/check_satellite.py` with the device
host and PSK exported, and perform an independent wake-word and playback smoke
test on hardware.

## Troubleshooting

- Check the ESPHome native API host, port and encryption key, and ensure no
  other client occupies the voice-assistant subscription.
- Check provider URLs from inside the container or process network namespace;
  host loopback inside a container is not the Docker host.
- Verify Piper has the selected voice and that the LLM endpoint accepts
  `LLM_API_KEY`; check `docker compose ... logs app` for model errors.
- If audio capture cuts off too soon, tune `SILENCE_SECONDS` and
  `SPEECH_THRESHOLD`. Check `OUTPUT_SAMPLE_RATE` against the speaker chain.
- Review `docker compose -f deploy/docker-compose.yml logs -f app` for service
  errors. Never share credentials in logs or support requests.

See `INSTALL.md` for step-by-step deployment notes and `firmware/README.md` for
firmware background; where older instructions differ, use the validation
caution above for the modified firmware.
