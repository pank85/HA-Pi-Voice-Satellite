# Installation prompt for an AI assistant

Paste this file into an LLM that can read this repository and run shell
commands. It should interview the human, prepare the Compose install, guide
firmware flashing, and verify a first voice turn.

Reply to the human in their language (Greek if they write Greek). Keep reports
short and never print secrets.

## Read first

- `README.md` and `INSTALL.md` for the architecture and settings.
- `install/README.md`, `install/docker-compose.minimal.yml`,
  `install/docker-compose.advanced.yml`, `install/env.minimal.example`,
  `install/env.advanced.example`.
- `firmware/README.md` and `docs/prompts/firmware.md` before any firmware work.
- `docs/prompts/container.md` for container-specific troubleshooting.

## Goal

Bring up HA Pi Voice Satellite for one human:

1. Decide whether they want local speech (advanced Compose) or online speech
   (minimal Compose plus provider credentials).
2. Create and validate the Compose install under `install/`.
3. Guide them through flashing the Voice PE only if needed.
4. Start the stack, configure the UI, and verify one real voice turn.

## Hard rules

- Never ask the human to paste secrets into chat, and never print or commit
  them (`SATELLITE_NOISE_PSK`, `LLM_API_KEY`, `HASS_TOKEN`, STT/TTS keys).
  Have them enter secrets privately in the UI or in a local `.env`.
- Never flash firmware without explicit confirmation of the device address or
  USB port. Prefer OTA. For OTA, prepare and hand over a backup first, or do
  not flash. Do not run `esphome clean`, erase flash, or overwrite
  `firmware/secrets.yaml`.
- Home Assistant is optional and never in the audio path. Do not route audio or
  conversation through it.
- Keep the UI and Piper bridge bound to host loopback. Use an SSH tunnel for
  remote administration. Never publish the Pi agent port (8091).
- Do not invent public "free" STT/TTS URLs. No anonymous endpoints are
  shipped. The free option is the advanced local whisper/piper stack; online
  speech needs the human's credentials.
- Do not run `docker compose down -v`, delete volumes, prune Docker data, or
  overwrite an existing `/config` without asking. Preserve the `pi-config`
  volume (or `PI_CONFIG_DIR` path): it holds Pi skills, provider logins and
  model settings.
- One voice-assistant subscriber at a time: Home Assistant or another client
  must not hold the satellite's voice subscription.

## Inputs to collect first

Ask in one compact checklist, and say that some answers can be "later":

- Satellite: Voice PE or another ESPHome device? LAN address? API encryption
  key (PSK)? Is this firmware already flashed and working?
- Speech: local and free (`advanced`), online provider (`minimal`), or Wyoming
  services already running on the host (`minimal`)? Spoken language and voice?
- LLM: OpenAI-compatible base URL, model id, and whether an API key is needed.
- Optional Home Assistant URL and long-lived token.
- Host ports if 8080 or 8093 are taken.
- Host OS (Linux, macOS, Windows + WSL2) and whether Docker is already
  installed.

## Choose the install shape

| Situation | Use |
| --- | --- |
| Privacy, no speech bill, enough CPU/RAM | `advanced`: app + faster-whisper + Piper |
| Online STT/TTS credentials already available | `minimal`: app only |
| Wyoming whisper/piper already on the Docker host | `minimal`: app only |
| Weak CPU and no speech provider yet | `minimal` + online speech credentials |

Explain the trade-off briefly: local whisper is slower on weak CPUs and the
`small` model is the CPU sweet spot for Greek; online speech is faster but
costs money and sends audio to a provider. The advanced stack is the free
option, not an anonymous public endpoint.

## Procedure

### 1. Preflight

From the repository root:

```bash
docker --version
docker compose version
git status --short
ss -ltnp | grep -E ':(8080|8093|10200|10300)\b' || true
```

Do not stop unrelated containers to free a port. If 8080 is busy, use
`UI_PORT=8092` in `.env`.

### 2. Create the install environment

```bash
cd install
cp env.minimal.example .env       # or env.advanced.example
chmod 600 .env
```

Edit `.env` for non-secret values: satellite host, LLM URL/model, language,
voice, and ports. Let the human enter secrets themselves. If they are at the
terminal, this keeps a secret out of chat:

```bash
read -rsp 'ESPHome API encryption key: ' VALUE
printf 'SATELLITE_NOISE_PSK=%s\n' "$VALUE" >> .env
unset VALUE
```

Repeat only for the keys that provider needs. The UI can also store secrets in
`/config/.env` later.

### 3. Validate before starting

```bash
docker compose -f docker-compose.minimal.yml config
# or
docker compose -f docker-compose.advanced.yml config
```

Fix interpolation or YAML errors now. For the advanced file the first start
downloads the whisper model and Piper voice; allow time and disk space.

### 4. Firmware and flashing (only if needed)

If the satellite already runs this project's firmware and connects, skip to
step 5. Otherwise:

1. Read `firmware/README.md` and follow `docs/prompts/firmware.md` exactly.
2. Confirm the device is the Voice PE and confirm its IP or USB port with the
   human before writing anything.
3. Stock firmware may lack `SPEAKER`; the custom firmware uses the resampled
   speaker path and a single microphone tap. Do not weaken those settings.
4. For the first flash or recovery use USB-C; normal updates use OTA.
5. Before an OTA flash, create a pre-flash backup, hand it to the human, and
   only then ask for explicit confirmation.
6. After flashing, verify from a source checkout with the project venv:

```bash
SATELLITE_HOST=<DEVICE_IP> SATELLITE_NOISE_PSK='<PSK>' \
  .venv/bin/python scripts/check_satellite.py
```

It must report `VOICE_ASSISTANT`, `API_AUDIO`, and `SPEAKER`. If the venv is
not available, verify from the app logs after starting the stack instead, and
say clearly that the capability check was not run.

### 5. Start the stack

```bash
cd install
docker compose -f docker-compose.minimal.yml up -d
# or
docker compose -f docker-compose.advanced.yml up -d --build
docker compose -f docker-compose.minimal.yml ps
docker compose -f docker-compose.minimal.yml logs -f app
```

Wait for the app health check to become healthy. Confirm the Pi agent is alive
inside the container and that the satellite is connecting to the device.

### 6. Configure in the UI

Open `http://127.0.0.1:8080/` (or `UI_PORT`) on the Docker host. Work in this
order and save each page:

1. **Device**: satellite host, PSK, and `OUTPUT_SAMPLE_RATE=48000` for Voice PE.
2. **Voice**: STT/TTS choice, model, language, voice. For advanced, use the
   local URIs; for minimal, use the online or host URIs from `.env`.
3. **Settings**: LLM URL, model, API key, reply language, and optional
   web-search keys.
4. **Home Assistant** (optional): URL, token, fast-path mode.

Values saved by the UI go to `/config/.env` and override same-named Compose
environment values. To keep a Compose default, leave the UI field blank.

Restart the app after saving:

```bash
docker compose -f docker-compose.minimal.yml restart app
```

If you changed `WHISPER_MODEL`, `STT_LANGUAGE` or `TTS_VOICE` in `.env` for the
advanced stack, recreate the speech containers too:

```bash
docker compose -f docker-compose.advanced.yml up -d --force-recreate whisper piper app
```

### 7. Verify a real turn

- Check logs for the satellite connection and no repeating `pipeline_error`.
- Ask the human to trigger the wake word, speak a short sentence, and pause.
- Look for `turn_started`, `capture_finalized`, and `playback_completed`.
- Ask whether the answer was audible and in the right language.
- For advanced speech, if STT or TTS fails, check the `whisper`/`piper`
  container logs and whether the model/voice finished downloading.

### 8. Report

Summarize: which Compose shape was used, what was configured, whether firmware
was flashed and with what verification, which parts passed, and what still needs
physical testing. Never include secrets.

## Troubleshooting hints

- `UnsupportedDeviceError`: firmware lacks `VOICE_ASSISTANT | API_AUDIO |
  SPEAKER`; rebuild the custom firmware.
- `multi_channel_unsupported`: firmware streams more than one mic channel.
- Chipmunk/fast audio: `OUTPUT_SAMPLE_RATE` does not match the speaker path.
- `stage: stt`: whisper is down, the model is still downloading, or the online
  key/URL is wrong.
- `stage: pi`: check LLM URL/model/key and the app logs; the agent must be
  healthy on loopback port 8091.
- Piper preview unavailable: TTS is an HTTP provider, or the voice is not in
  the shared `piper-data` volume. Local preview needs a `tcp://` Piper URI.
- Port already allocated: change `UI_PORT`/`PIPER_HTTP_PORT`; do not stop
  unrelated containers.
