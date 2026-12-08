# Bundled firmware image

This directory is copied into the container at `/app/firmware`. The Device page
can OTA-flash `firmware.ota.bin` from here.

Stage an image before building:

```bash
cp firmware/.esphome/build/home-assistant-voice/build/firmware.ota.bin \
  deploy/firmware/firmware.ota.bin
docker compose -f deploy/docker-compose.yml up -d --build
```

`*.bin` is gitignored on purpose: a compiled image can contain the device API
encryption key and other build-time secrets. Never commit it. A fresh clone or
CI build simply has no image, and the UI reports that nothing is bundled.

The image is not a backup of the device. ESPHome OTA cannot read firmware back;
use USB and `esptool read_flash` if a full device dump is required.
