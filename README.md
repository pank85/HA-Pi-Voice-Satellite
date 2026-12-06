# Hermes Voice Satellite

Connect an ESPHome voice satellite directly to a speech pipeline. The service
uses the ESPHome native API for microphone and speaker audio, STT and TTS
providers for speech, and the Hermes OpenAI-compatible chat API. Home Assistant
is optional and is never in the audio or conversation path.

## Deployment

The supplied Compose file runs an init container and one application container
with the satellite service, web UI and `piper-http` bridge. It does **not**
bundle the Whisper or Piper Wyoming servers, Hermes, or Home Assistant. Run the
services you need separately, configure their reachable addresses, and install
the desired voice on the Piper server. The Compose defaults use the host gateway
for Whisper, Piper and Hermes; a host gateway address does not itself make those
services available or expose their ports.

From the repository root:

```bash
docker compose -f deploy/docker-compose.yml up -d
docker compose -f deploy/docker-compose.yml logs -f app
```

Compose pulls `pank85/ha-satellite-overload:${HVS_TAG:-latest}`. Its named
`config` and `piper-data` volumes persist configuration and UI-managed voice
data. On first initialization only, the example config is copied to
`/config/satellite.toml` with host-gateway addresses. The example satellite
address `192.0.2.10` is a placeholder: set your device address in the UI.
The UI is published at `127.0.0.1:${UI_PORT:-8080}` and the bridge at
`127.0.0.1:${PIPER_HTTP_PORT:-8093}`. These are host-loopback bindings, not
LAN access. For remote administration use an authenticated, encrypted access
method such as an SSH tunnel.

**Security:** the UI has no authentication. Anyone who can reach it can change
configuration, issue device actions and use its other controls. Do not expose it
directly to an untrusted network; protect access even on a trusted LAN. Secret
fields are write-only in the UI, not a substitute for access control.

Open `http://127.0.0.1:8080` on the Docker host. Configure Device, Voice and
Settings, save each form, then restart to apply changes:

```bash
docker compose -f deploy/docker-compose.yml restart app
```

The UI saves non-secret settings in `/config/satellite.toml` and supported
secrets in `/config/.env`; the satellite entrypoint loads that file when the
container starts. Protect the volume and its backups. A blank secret input keeps
the existing value; it does not clear it. An environment override can make a
saved TOML setting appear not to take effect.

## Web UI

- **Device** (`/device`): satellite connection settings, optional Home
  Assistant command credentials, and controls actually advertised by the
  connected ESPHome device. Missing entities are not fabricated.
- **Voice** (`/voices`): STT/TTS provider settings, installed and downloadable
  voices, and voice preview. Downloads and preview depend on the configured
  services and storage; a downloaded voice must be selected and applied with a
  restart.
- **Settings** (`/`): conversation mode, Hermes, audio and service settings.
- **Status** (`/status`): service status, session text and logs. Restarts are
  managed outside the UI.

Each settings form merges its own fields into the existing configuration;
omitted fields and blank secrets are preserved. Validation failures do not save
invalid values. Changes require a service restart.

## Conversation modes and speech providers

With the default Hermes mode, recognized simple Home Assistant commands can
use the optional REST fast path when a URL and token are configured. Other
transcripts go to Hermes `/v1/chat/completions`. A command that cannot be
parsed or resolved also falls through to Hermes; an HA request or service-call
error is not a guaranteed fallback and can fail the turn. STT, Hermes and TTS
errors do not automatically switch providers.

Home Assistant-only mode (`HASS_ONLY=true` or `[homeassistant] only = true`)
requires `HASS_TOKEN`, does not require `API_SERVER_KEY`, and never sends an
unmatched transcript to Hermes: it returns a fixed Greek not-understood reply.
It is limited to the supported simple HA commands and entity matching; it is
not a general Home Assistant conversation agent. Audio and STT/TTS still use
the configured satellite and speech providers.

Entity matching compares the spoken target against each entity's friendly
name, entity id and Assist aliases (read from the HA entity registry over the
WebSocket API; if that is unavailable, matching falls back to names only).
The entity list is cached in `ha_entities.json` next to `satellite.toml`
(entity id, friendly name, domain, aliases), refreshed in the background after
an hour (a turn always answers from the old cache and never waits for Home
Assistant) and on demand with the Settings button. A failed refresh keeps
serving the stale cache.
The spoken keyword sets (`on_words`, `off_words`, `open_words`, `close_words`,
`generic_words` in `[homeassistant]`, editable on the Settings page) replace
the built-in Greek/English defaults when set.

The voice system prompt is configurable as `[hermes] system_prompt`
(`HERMES_SYSTEM_PROMPT`), also on the Settings page. It is prepended to every
transcribed voice request and may contain `{language}` (spoken language name)
and `{language_code}` (ISO code). Empty means the built-in speakable-answer
prompt.

`tcp://` STT and TTS URIs select Wyoming services, normally Whisper and Piper;
HTTP(S) URIs select OpenAI-compatible/LiteLLM speech endpoints. Supply their
own keys as needed. Changing provider requires a reachable compatible service;
the UI does not provision it. Defaults are Greek (`STT_LANGUAGE=el`,
`HERMES_REPLY_LANGUAGE=el`) and Piper voice `el_GR-rapunzelina-medium`.

## Configuration and credentials

Runtime precedence is environment variable, then TOML value, then built-in
default. The device host is required. `API_SERVER_KEY` is required except in
HA-only mode. Secrets must be environment variables, not TOML. In Compose, the
entrypoint loads allowed secret keys from `/config/.env` into the process
environment at startup; those file values override same-named container
environment values. The UI stores only supported secret keys there.

| Purpose | Environment variable | Default / notes |
| --- | --- | --- |
| ESPHome native API | `SATELLITE_HOST`, `SATELLITE_PORT`, `SATELLITE_NOISE_PSK`, `SATELLITE_PASSWORD` | Host required; port 6053; PSK or legacy password as configured on device |
| Hermes | `HERMES_BASE_URL`, `HERMES_MODEL`, `HERMES_CHAT_SESSION_ID`, `HERMES_REPLY_LANGUAGE`, `API_SERVER_KEY` | `http://127.0.0.1:8642/v1`, `hermes-agent`, optional session, `el`; key secret |
| STT | `STT_URI`, `STT_MODEL`, `STT_LANGUAGE`, `STT_API_KEY` | `tcp://127.0.0.1:10300`, `small`, `el`; key for HTTP provider |
| TTS | `TTS_URI`, `TTS_VOICE`, `TTS_MODEL`, `TTS_LENGTH_SCALE`, `TTS_API_KEY` | `tcp://127.0.0.1:10200`, `el_GR-rapunzelina-medium`, `tts-1`, `1.15` |
| Legacy key | `LITELLM_API_KEY` | Accepted in configuration; current HTTP speech adapters use their provider-specific keys |
| Optional HA commands | `HASS_URL`, `HASS_TOKEN`, `HASS_ONLY` | `http://127.0.0.1:8123`, secret token, `false` |
| Audio / service | `REQUEST_TIMEOUT`, `MAX_CAPTURE_SECONDS`, `SILENCE_SECONDS`, `SPEECH_THRESHOLD`, `OUTPUT_SAMPLE_RATE`, `RECONNECT_INITIAL`, `RECONNECT_MAX`, `LOG_LEVEL` | `60`, `30`, `0.8`, `500`, `16000`, `1`, `30`, `INFO` |

Loopback defaults apply to source deployments; Compose's initial TOML substitutes
`host.docker.internal` for the default Wyoming and Hermes addresses. The ESPHome
Noise PSK authenticates the native device connection and is **not** a Home
Assistant long-lived access token. `HASS_TOKEN` is a separate credential used
only for optional HA REST commands. Neither belongs in version control.

## Source development

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[test]'
cp satellite.example.toml satellite.toml
# Edit satellite.toml; export API_SERVER_KEY and, if required, SATELLITE_NOISE_PSK.
.venv/bin/hermes-voice-satellite --config satellite.toml
# In a separate terminal, for local administration:
.venv/bin/hermes-voice-satellite-ui --config satellite.toml --env-file .env
.venv/bin/python -m pytest -q
```

For source deployment export secrets in the satellite process environment;
starting the UI separately does not restart that process or inject its saved
secrets into it. See `satellite.example.toml` and `deploy/` for examples.

## Firmware and hardware

The ESPHome device must advertise `VOICE_ASSISTANT`, `API_AUDIO` and `SPEAKER`
for the native client. The custom Voice PE configuration is
`firmware/home-assistant-voice.yaml`; `firmware/README.md` describes its build
environment and recovery. Stock firmware should not be assumed to expose a
wake-word selector or the required speaker capability.

The bundled custom firmware has no wake-word model selector: its phrase model is
`okay_nabu`. Its separate `Wake word sensitivity` control is not a model
selector. The UI can show a wake-word selector only if the connected firmware
actually advertises such an entity; stock firmware should not be assumed to do so.

This UI-only release excludes the proposed modified firmware. That modification
has not been validated or compiled and is not ready for flashing; only the
previous baseline configuration was validated and compiled. No hardware test or
flash was performed. Acoustic detection and the microphone/speaker path require
physical verification. For a known validated firmware build, disconnect other
voice-assistant subscribers, run
`scripts/check_satellite.py` with the device host and PSK exported, and perform
an independent wake-word and playback smoke test on hardware.

## Troubleshooting

- Check the ESPHome native API host, port and encryption key, and ensure no
  other client occupies the voice-assistant subscription.
- Check provider URLs from inside the container or process network namespace;
  host loopback inside a container is not the Docker host.
- Verify Piper has the selected voice and Hermes accepts its API key.
- If audio capture cuts off too soon, tune `SILENCE_SECONDS` and
  `SPEECH_THRESHOLD`. Check `OUTPUT_SAMPLE_RATE` against the speaker chain.
- Review `docker compose -f deploy/docker-compose.yml logs -f app` for service
  errors. Never share credentials in logs or support requests.

See `INSTALL.md` for additional deployment notes and `firmware/README.md` for
firmware background; where older instructions differ, use the validation
caution above for the modified firmware.
