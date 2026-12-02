# Voice PE firmware

Custom ESPHome firmware for the **Home Assistant Voice Preview Edition**
(ESP32-S3) that exposes the device to `hermes-voice-satellite` directly over
the ESPHome native API, without Home Assistant in the loop.

## What this config changes vs. the official firmware

Base: <https://github.com/esphome/home-assistant-voice-pe>
(`home-assistant-voice.yaml`, pinned in `stock/ORIGIN.txt`).

1. `voice_assistant` outputs to a `speaker:` instead of a `media_player:`.
   ESPHome makes these mutually exclusive, and only the `speaker:` variant
   advertises `VoiceAssistantFeature.SPEAKER`.
   - Current value: `speaker: announcement_resampling_speaker`.
   - Do **not** point it at `i2s_audio_speaker` directly: the raw I2S speaker
     expects 32-bit stereo and 16-bit mono PCM comes out distorted
     ("duck-like"). The resampler + mixer chain does the format conversion and
     is the same path used by the clean wake sounds.
2. `voice_assistant` uses a single microphone tap (`channels: 0`). The second
   tap makes the device stream multi-channel audio, which the service
   intentionally rejects.
3. A recovery Wi-Fi AP (`voice-pe-recovery` / `voicepe-recovery`) plus
   captive portal. Existing Wi-Fi credentials stored on the device survive
   OTA updates via NVS.
4. `api.encryption.key` comes from `secrets.yaml` (`api_encryption_key`).

## Prerequisites

- Python 3.11+
- `esphome >= 2026.9.0` (the official config's `min_version`); tested with
  `2026.11.2`
- The device reachable on the LAN (native API on 6053, OTA on 3232)
- Network access for the first compile (downloads the ESP-IDF toolchain)

## Build and flash

```bash
cd firmware
python3 -m venv .venv
.venv/bin/pip install esphome

# secrets.yaml is gitignored; create it with your own values:
#   api_encryption_key: "<32-byte base64 key>"
#   (add wifi_ssid / wifi_password if you want them pinned in the config)

cp secrets.example.yaml secrets.yaml   # then edit

.venv/bin/esphome config home-assistant-voice.yaml   # validate
.venv/bin/esphome run home-assistant-voice.yaml --device <DEVICE_IP>
```

`esphome run` compiles, uploads over OTA and then tails logs. The first
compile takes several minutes; later ones are much faster. Ctrl-C stops the log
tail (the firmware is already flashed at that point).

To check what is actually running on the device:

```bash
.venv/bin/esphome logs home-assistant-voice.yaml --device <DEVICE_IP>
```

## Verify the satellite is usable by the service

From the repo root (with the service venv):

```bash
export SATELLITE_HOST=<DEVICE_IP>
export SATELLITE_NOISE_PSK='<api_encryption_key>'
.venv/bin/python scripts/check_satellite.py
```

It must report `VOICE_ASSISTANT`, `API_AUDIO` and `SPEAKER` present.

## Recovery

- If the device boots but cannot join Wi-Fi, connect to the
  `voice-pe-recovery` hotspot and use the captive portal.
- If it does not boot at all, flash the stock config over USB-C:
  `stock/home-assistant-voice.stock.yaml` (adjust it to your ESPHome version),
  `esphome run ... --device /dev/ttyACM0`.
- Home Assistant will show the device as unavailable after this firmware is
  flashed because the API encryption key changed. That is expected when
  moving the device off HA; remove the ESPHome integration entry if desired.

## Known limitations

- LED ring animations, barge-in and echo cancellation are out of scope.
- The official config's `media_player` entity remains, but the voice assistant
  does not use it.
- Hardware mic/speaker behaviour can only be verified on the physical device;
  the unit tests cannot prove it.
