# AI instructions: bring up the whole project in Docker

Use this runbook when an AI agent is asked to install, start, configure, update
or debug the unified container stack. It is the container counterpart to
`docs/prompts/firmware.md`; keep the two concerns separate.

Read first:

- `README.md` and `INSTALL.md` — architecture, settings and deployment notes.
- `deploy/docker-compose.yml` and `.env.example`.
- `.ai/unified-docker.md` — short deployment facts.
- `docs/prompts/firmware.md` if the satellite itself still needs firmware.

## Goal

Bring up one `app` container that runs the web UI, the satellite bridge, the
Piper HTTP bridge and the embedded Pi agent (with its durable session). Whisper,
Piper and Home Assistant are external services; the container does not bundle
them.

## Safety rules

- Never print or commit secrets (`LLM_API_KEY`, `SATELLITE_NOISE_PSK`,
  `HASS_TOKEN`, speech-provider keys, Wi-Fi passwords).
- Inspect existing containers and host ports before starting anything. Do not
  stop unrelated containers to free a port; choose another `UI_PORT` instead.
- Ask before `docker compose down -v`, deleting volumes, pruning Docker data, or
  overwriting an existing `/config`.
- Do not publish the Pi agent port. It is loopback-only inside the container and
  is never part of the Compose port mapping.
- The UI and Pi agent have no authentication. Keep bindings on host loopback
  and use an SSH tunnel for remote administration.
- Do not reintroduce Hermes or a separate agent process. The agent is the
  embedded Pi runtime in `pi-agent/`.

## Inputs to collect from the human

- Satellite host and ESPHome API encryption key (PSK).
- OpenAI-compatible LLM base URL, model id and optional API key.
- STT/TTS endpoints and keys (Wyoming `tcp://` or HTTP(S) base URLs).
- Optional Home Assistant URL and long-lived token.
- Desired host ports, especially `UI_PORT` if `8080` is taken.

Secrets can be entered privately in the UI or in the Compose `.env`; never ask
the human to paste them into chat.

## Procedure

1. **Preflight**

   ```bash
   docker --version
   docker compose version
   git status --short
   ```

   Check host ports without stopping anything:

   ```bash
   ss -ltnp | grep -E ':(8080|8093)\b' || true
   ```

   If `8080` is busy, plan to set `UI_PORT` (for example `UI_PORT=8092`).

2. **Prepare environment defaults**

   ```bash
   cd /path/to/ha-pi-voice-satellite
   cp .env.example .env      # only if .env does not exist
   chmod 600 .env
   ```

   Fill in non-secret defaults and, only with the human's consent, secrets.
   Remember that `/config/.env` inside the container takes precedence over
   same-named Compose environment values once the UI has saved them. Leave
   blank UI values alone so the Compose defaults survive.

3. **Validate the Compose model**

   ```bash
   docker compose -f deploy/docker-compose.yml config
   ```

   If the host uses an override file (for example bind mounts into
   `docker-data` and an external proxy network), include it in every command:

   ```bash
   UI_PORT=8092 docker compose \
     -f deploy/docker-compose.yml \
     -f /path/to/unified.override.yml \
     config
   ```

   Confirm the `app` build context is the repository root, the image is the
   expected local image, and the published ports are what the human wants.

4. **Build and start**

   ```bash
   docker compose -f deploy/docker-compose.yml up -d --build
   docker compose -f deploy/docker-compose.yml ps
   docker compose -f deploy/docker-compose.yml logs --tail=100 app
   ```

   With an override, keep both `-f` flags and the same `UI_PORT`. The app
   entrypoint seeds `/config/satellite.toml` from the example only when it does
   not already exist; it never overwrites an existing configuration.

5. **Configure through the UI**

   Open `http://127.0.0.1:${UI_PORT:-8080}` and walk the pages:

   - **Device** (`/device`): satellite host, port, PSK/password, optional HA
     command credentials, and controls advertised by the connected device.
   - **Voice** (`/voices`): STT/TTS providers, models, languages, voices and
     preview.
   - **Settings** (`/`): conversation mode, Pi agent URL, reply language,
     system prompt, LLM URL/model/API key and web-search keys.
   - **Home Assistant** (`/home-assistant`): HA URL and long-lived token.
   - **HA FastPath** (`/ha-fastpath`): HA-only mode, spoken keywords and
     entity refresh.
   - **Advanced** (`/advanced`): audio, service and low-level runtime settings.

   Save each form, then restart the app so services reload:

   ```bash
   docker compose -f deploy/docker-compose.yml restart app
   ```

6. **Verify**

   ```bash
   curl -fsS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8080/
   docker compose -f deploy/docker-compose.yml ps
   docker compose -f deploy/docker-compose.yml logs --tail=100 app
   ```

   Expect HTTP 200 and a healthy container. Then verify the ESPHome native API
   connection in the logs/status, and ask the human to do a real wake-word,
   microphone and speaker turn. A healthy container or UI 200 does not prove
   audio works.

7. **Update an existing deployment**

   ```bash
   git pull --ff-only
   docker compose -f deploy/docker-compose.yml up -d --build
   docker compose -f deploy/docker-compose.yml ps
   ```

   `up -d` recreates the container when the image changes. Configuration lives
   in the `config` and `pi-data` volumes (or the override bind mounts); back it
   up before risky changes.

8. **Troubleshoot**

   - Port already in use: set `UI_PORT` (and `PIPER_HTTP_PORT` if needed).
   - Container cannot reach a host service: use `host.docker.internal` or the
     host's LAN address, never `127.0.0.1` from inside the container.
   - Missing model or auth errors: check `LLM_URL`, `LLM_MODEL`,
     `LLM_API_KEY` in `/config/.env` and the app logs.
   - Satellite errors: verify host, port and PSK, and ensure no other
     voice-assistant subscriber holds the device.
   - Permission errors in `/config`: the image runs as uid 10001 (`appuser`);
     fix ownership deliberately rather than disabling the user.
   - Do not use `docker compose down -v` to "reset" a broken stack; it deletes
     the durable session and configuration.

9. **Report**

   Summarize the command set used, container status, UI URL, what was
   configured (never the secret values), verification results, and what still
   needs a physical-device or audible test.
