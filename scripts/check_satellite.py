#!/usr/bin/env python3
"""Check whether an ESPHome satellite advertises the native features
hermes-voice-satellite needs.

Usage:
    SATELLITE_HOST=192.0.2.10 SATELLITE_NOISE_PSK='<base64 psk>' \
        python scripts/check_satellite.py

Exit codes:
    0  all required features present
    1  connected, but required features are missing
    2  connection or authentication failed
"""

from __future__ import annotations

import asyncio
import os
import sys

from aioesphomeapi import APIClient, VoiceAssistantFeature

REQUIRED = (
    VoiceAssistantFeature.VOICE_ASSISTANT
    | VoiceAssistantFeature.API_AUDIO
    | VoiceAssistantFeature.SPEAKER
)


async def main() -> int:
    host = os.environ.get("SATELLITE_HOST")
    if not host:
        print("SATELLITE_HOST is required", file=sys.stderr)
        return 2
    port = int(os.environ.get("SATELLITE_PORT", "6053"))
    psk = os.environ.get("SATELLITE_NOISE_PSK") or None
    password = os.environ.get("SATELLITE_PASSWORD") or None

    client = APIClient(host, port, password=password, noise_psk=psk)
    try:
        await client.connect(login=True)
        info = await client.device_info()
    except Exception as exc:  # noqa: BLE001 - report the failure class only
        print(f"connection failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    finally:
        try:
            await client.disconnect()
        except Exception:  # noqa: BLE001
            pass

    flags = info.voice_assistant_feature_flags
    print(f"device: {info.name} ({info.model}), ESPHome {info.esphome_version}")
    print(f"voice_assistant_feature_flags: {flags}")
    for feature in VoiceAssistantFeature:
        if int(feature):
            mark = "*" if flags & int(feature) else " "
            print(f"  [{mark}] {feature.name}")

    missing = [f.name for f in VoiceAssistantFeature if REQUIRED & int(f) and not flags & int(f)]
    if missing:
        print(f"\nMISSING required features: {', '.join(missing)}")
        print(
            "This firmware cannot be used for native raw-PCM playback. "
            "Flash an ESPHome config with a direct `speaker:` component "
            "(voice_assistant -> speaker), or use Home Assistant's own "
            "media_player-based assist pipeline instead."
        )
        return 1
    print("\nAll required features present (VOICE_ASSISTANT, API_AUDIO, SPEAKER).")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
