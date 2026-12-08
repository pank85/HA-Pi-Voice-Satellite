# AI instructions: build and flash the Voice PE firmware

Use this runbook when an AI agent is asked to create, validate, compile or flash
the ESPHome firmware in this repository. The target is the
[Home Assistant Voice Preview Edition (Voice PE)](https://www.home-assistant.io/voice-pe/),
an ESP32-S3 device.

Read first:

- `firmware/README.md` — what this configuration changes and why.
- `firmware/home-assistant-voice.yaml` — the actual firmware configuration.
- `firmware/secrets.example.yaml` and `firmware/.gitignore`.
- `docs/prompts/container.md` — how the voice service is brought up separately.

## Goal

Produce firmware that exposes `VOICE_ASSISTANT`, `API_AUDIO` and `SPEAKER`
over the ESPHome native API, with mono microphone audio and the resampled
speaker path required by this project. The voice service runs outside the
device; never route audio through Home Assistant.

## Safety rules

- Never print, commit or paste secrets (API encryption key, Wi-Fi password,
  tokens) into chat, logs, issues or commits.
- Never flash without explicit human confirmation of the target device and the
  artifact. State the device address or serial port in the confirmation.
- Prefer OTA. Use USB only for the first flash or recovery, and confirm that the
  device is the Voice PE before writing.
- Before any OTA flash, create a pre-flash backup and hand the archive to the
  human to keep. If no backup can be produced, do not flash. We are not
  responsible for a bricked or misconfigured device.
- Do not run `esphome clean`, erase the flash, or overwrite `secrets.yaml`
  without confirmation.
- Do not weaken `api`, `ota`, `voice_assistant` or the microphone/speaker
  configuration just to make a build pass.
- One voice-assistant subscriber at a time. Home Assistant or another client
  holding the device subscription will conflict with this service.
- Hardware audio quality and wake-word behaviour can only be verified on the
  physical device. Compilation is not hardware validation.

## Inputs to collect from the human

- Device IP address (OTA) or serial port (USB).
- ESPHome API encryption key: reuse the device's existing key, or generate one.
- Wi-Fi credentials only if the device is not already provisioned.
- Confirmation before flashing.

## Procedure

1. **Inspect before changing anything**

   ```bash
   cd firmware
   git status --short
   .venv/bin/esphome version   # must satisfy the YAML min_version (>= 2026.9.0)
   ```

   Read the YAML and confirm the board is the Voice PE / ESP32-S3, that
   `voice_assistant` uses the resampled speaker output and a single microphone
   tap (`channels: 0`), and that `api.encryption.key` comes from
   `secrets.yaml`.

2. **Prepare secrets locally**

   Do not echo the key. If `firmware/secrets.yaml` does not exist:

   ```bash
   cd firmware
   umask 077
   printf 'api_encryption_key: "%s"\n' \
     "$(python3 -c 'import base64,os;print(base64.b64encode(os.urandom(32)).decode())')" \
     > secrets.yaml
   chmod 600 secrets.yaml
   ```

   Add optional `wifi_ssid` / `wifi_password` only if the human wants them
   pinned. Otherwise rely on credentials already stored in the device NVS
   (they survive OTA) or the recovery captive portal.

3. **Validate the configuration**

   ```bash
   cd firmware
   .venv/bin/esphome config home-assistant-voice.yaml
   ```

   Report only the outcome and any non-secret errors. Fix real errors; do not
   remove required capabilities or encryption to silence them.

4. **Compile**

   ```bash
   cd firmware
   .venv/bin/esphome compile home-assistant-voice.yaml
   ```

   The first compile downloads the ESP-IDF toolchain and takes several
   minutes. On success, report the artifact paths under
   `firmware/.esphome/build/home-assistant-voice/build/` (for example
   `firmware.ota.bin`) without dumping the binary.

5. **Flash after confirmation**

   OTA (normal case):

   ```bash
   cd firmware
   .venv/bin/esphome run home-assistant-voice.yaml --device <DEVICE_IP>
   ```

   USB (first flash or recovery):

   ```bash
   cd firmware
   .venv/bin/esphome run home-assistant-voice.yaml --device /dev/ttyACM0
   ```

   `esphome run` compiles if needed, uploads, then tails logs. Ctrl-C stops the
   log tail; the upload has already finished. Stop immediately if the device
   model, port or address does not match what the human confirmed.

   OTA from the container UI (bundled image):

   1. Stage the compiled image: copy
      `firmware/.esphome/build/home-assistant-voice/build/firmware.ota.bin` to
      `deploy/firmware/firmware.ota.bin`. This file is gitignored and must
      never be committed: it can embed the API key and Wi-Fi credentials.
   2. Rebuild/restart the app container. ESPHome is installed in
      `/opt/esphome`; the image is served at `/app/firmware/firmware.ota.bin`.
   3. Open the Device page, type the satellite host, and click
      **Prepare backup**. The app writes a `0600` zip under
      `/config/backups/pre-flash-<UTC>.zip` containing `/config`, the firmware
      image and `MANIFEST.txt`.
   4. Download the backup and keep it. Only then confirm the flash with the
      same typed host. The UI shows the disclaimer that we are not responsible
      for a bricked device.

   The backup is a configuration copy, not a read-back of the running
   firmware: OTA cannot read firmware back. A full image dump requires USB and
   `esptool read_flash`. The archive may contain `/config/.env` secrets, so
   store it privately.

6. **Verify the satellite is usable by the service**

   ```bash
   cd /path/to/ha-pi-voice-satellite
   export SATELLITE_HOST=<DEVICE_IP>
   export SATELLITE_NOISE_PSK='<api_encryption_key>'
   .venv/bin/python scripts/check_satellite.py
   ```

   It must report `VOICE_ASSISTANT`, `API_AUDIO` and `SPEAKER`. Then, from the
   service UI or configuration, set the satellite host/PSK and
   `OUTPUT_SAMPLE_RATE=48000` for the Voice PE. A healthcheck only proves
   process liveness; finish with a real wake-word, microphone and speaker test.

7. **Recovery**

   - Wi-Fi failure: connect to the `voice-pe-recovery` hotspot and use the
     captive portal.
   - Non-booting device: flash the stock configuration over USB-C using
     `firmware/stock/home-assistant-voice.stock.yaml` (adjust it to the
     installed ESPHome version).
   - Home Assistant will show the device as unavailable after the API key
     changes. That is expected when moving it off HA; remove or update the
     ESPHome integration entry if desired.

8. **Report**

   Summarize what was validated, what was compiled, whether anything was
   flashed, the verification output (non-secret), and what still needs physical
   testing. Never include the encryption key, Wi-Fi password or tokens.
