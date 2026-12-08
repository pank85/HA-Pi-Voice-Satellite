# Deployment

## Docker Compose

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

## What runs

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

## Security

The UI and the Pi agent have no authentication. The Pi agent binds to loopback
inside the container and its port is never published. Keep the container on a
private network. Anyone who can reach the UI can change configuration, issue
device actions and read or write the session. Do not expose either port to an
untrusted network. Secret fields are write-only in the UI, not a substitute for
access control.

## First configuration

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

After the container is up, the remaining setup can be done with the built-in AI:
open **Status → Terminal** (a real Pi CLI) and ask it to configure providers,
speech, Home Assistant or the device. See [Pi terminal](pi-terminal.md).
