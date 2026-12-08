# Install helpers

Two Compose shapes plus an LLM-ready installation prompt.

| File | Purpose |
| --- | --- |
| `INSTALL_PROMPT.md` | Paste into an LLM with repository access; it interviews you, prepares the install, guides flashing and verifies a first turn. |
| `docker-compose.minimal.yml` | App container only. Speech comes from online HTTP providers or Wyoming services already on the Docker host. |
| `env.minimal.example` | Environment template for the minimal file. |
| `docker-compose.advanced.yml` | App plus local faster-whisper and Piper containers (free speech after model downloads). |
| `env.advanced.example` | Environment template for the advanced file. |

## Quick start

```bash
cd install
cp env.advanced.example .env      # or env.minimal.example
chmod 600 .env
# Edit .env. Keep secrets out of chat and version control.
docker compose -f docker-compose.advanced.yml up -d --build
```

Open `http://127.0.0.1:8080/` on the Docker host, configure the Device, Voice
and Settings pages, then restart the app if the UI asks you to.

## Speech choices

- **Minimal**: the app connects to `STT_URI` and `TTS_URI` from `.env`. Use an
  OpenAI-compatible HTTP endpoint with credentials, or Wyoming whisper/piper
  running on the host at `host.docker.internal`.
- **Advanced**: Compose provides `tcp://whisper:10300` and
  `tcp://piper:10200`. The first start downloads the whisper model and Piper
  voice; later starts reuse the volumes. Greek defaults are `small`,
  `el`, and `el_GR-rapunzelina-medium`.

There are no anonymous public STT/TTS endpoints bundled. Public "free" URLs are
unreliable and often rate-limited; the advanced local stack is the free option,
while online speech requires your own provider credentials.

## Changing advanced speech settings

`WHISPER_MODEL`, `STT_LANGUAGE` and `TTS_VOICE` are container arguments. After
editing `.env`, recreate the speech containers and the app:

```bash
docker compose -f docker-compose.advanced.yml up -d --force-recreate whisper piper app
```

## Firmware

Flashing is a separate concern from the container stack. Follow
`firmware/README.md`; `INSTALL_PROMPT.md` includes the same safety rules
(confirm the device, back up before OTA, never print the API key).

## Notes

- The UI and Piper bridge bind to loopback by default. Use an SSH tunnel for
  remote access; the UI has no authentication.
- The Pi agent port 8091 is internal to the app container and must not be
  published.
- UI-saved values in `/config/.env` override same-named Compose environment
  values. Leave a UI field blank to keep the Compose default.
- Pi CLI/agent state (skills, provider logins, model settings) lives in
  `/config/pi-agent`, mounted from the `pi-config` volume. Set `PI_CONFIG_DIR`
  to a host path to expose it, and keep that volume or directory across
  container recreates.
- Home Assistant is optional and is never in the audio path.
