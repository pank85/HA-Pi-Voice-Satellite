# Firmware and hardware

The ESPHome device must advertise `VOICE_ASSISTANT`, `API_AUDIO` and `SPEAKER`
for the native client. The custom Voice PE configuration is
`firmware/home-assistant-voice.yaml`; `firmware/README.md` describes its build
environment and recovery, and `docs/prompts/firmware.md` is the AI-assisted
build/flash runbook. Stock firmware should not be assumed to expose a
wake-word selector or the required speaker capability.

Building the firmware inside the container, downloading the image, and
OTA-flashing it is documented in
[`firmware-build-and-flash.md`](firmware-build-and-flash.md).

The bundled custom firmware has no wake-word model selector: its phrase model
is `okay_nabu`. Its separate `Wake word sensitivity` control is not a model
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
