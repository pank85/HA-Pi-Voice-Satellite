# Configure and flash the voice satellite

Paste this into an AI assistant that can inspect your local clone. Use a trusted
computer and network; do not paste Wi-Fi passwords or encryption keys into chat.

```text
Help me configure and flash the ESPHome voice satellite firmware in this repo.
First read firmware/README.md, firmware/home-assistant-voice.yaml and
firmware/secrets.example.yaml. Identify my device model and confirm that the
firmware supports it before changing or flashing anything.

Walk me through creating firmware/secrets.yaml locally without disclosing its
values, validating the YAML with a compatible ESPHome version, compiling it,
and flashing by OTA if the device supports it. Explain how to recover using
USB if OTA fails. Ask for my explicit confirmation before flashing. Preserve
the mono microphone and speaker configuration required by this project.

Then help me verify VOICE_ASSISTANT, API_AUDIO and SPEAKER with
scripts/check_satellite.py and test actual microphone and speaker audio. Explain
that another voice-assistant subscriber may conflict and that changing the API
key can disconnect an existing ESPHome integration. Never commit secrets or
print them in logs or chat.
```
