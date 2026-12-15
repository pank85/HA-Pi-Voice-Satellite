"""``ha-pi-firmware``: build, inspect and flash Voice PE firmware in the container."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TextIO

from . import firmware_build, firmware_ota

_PROG = "ha-pi-firmware"


def _out_dir() -> Path:
    return Path(os.environ.get("FIRMWARE_OUT_DIR", firmware_build.DEFAULT_OUT_DIR))


def _bundled_image() -> Path:
    return Path(os.environ.get("FIRMWARE_IMAGE", firmware_ota.DEFAULT_FIRMWARE_PATH))


def _builder_from_env() -> firmware_build.FirmwareBuilder:
    return firmware_build.FirmwareBuilder(
        src_dir=os.environ.get("FIRMWARE_SRC_DIR", firmware_build.DEFAULT_SRC_DIR),
        work_dir=os.environ.get("FIRMWARE_WORK_DIR", firmware_build.DEFAULT_WORK_DIR),
        out_dir=_out_dir(),
        yaml_override=Path(
            os.environ.get("FIRMWARE_YAML_OVERRIDE", firmware_build.DEFAULT_YAML_OVERRIDE)
        ),
        env_file=Path(os.environ["ENV_FILE"]) if os.environ.get("ENV_FILE") else None,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=_PROG,
        description="Build the Voice PE firmware inside the container and flash it over OTA.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("build", help="Compile the firmware and stream the build log.")

    subparsers.add_parser("status", help="Print metadata for the last built firmware.")

    flash = subparsers.add_parser("flash", help="Upload a firmware image to the satellite.")
    flash.add_argument("--host", required=True, help="Satellite IP address or hostname.")
    flash.add_argument(
        "--source",
        choices=("bundled", "built"),
        default="bundled",
        help="Use the image bundled in the image (default) or the last in-container build.",
    )
    flash.add_argument(
        "--ota-password",
        default=os.environ.get("SATELLITE_PASSWORD") or None,
        help="Legacy ESPHome OTA password, when the device still uses one.",
    )
    return parser


async def _stream_build(
    builder: firmware_build.FirmwareBuilder,
    out: TextIO,
    *,
    poll_timeout: float = 30.0,
) -> int:
    queue = builder.subscribe()
    try:
        started = await builder.start()
        if not started and not builder.is_building:
            print("A firmware build is not running.", file=out)
            return 1
        if not started:
            print("A firmware build is already running; streaming its output.", file=out)
        while True:
            try:
                event = await asyncio.wait_for(queue.get(), timeout=poll_timeout)
            except TimeoutError:
                continue
            if event.get("event") == "log":
                print(event.get("line", ""), file=out)
            elif event.get("event") == "status":
                state = event.get("state")
                if state == firmware_build.BuildState.BUILDING.value:
                    print("[build] compiling…", file=out)
                    continue
                print(f"[build] {state}", file=out)
                error = event.get("error")
                if error:
                    print(f"[build] {error}", file=out)
                if state == firmware_build.BuildState.SUCCEEDED.value:
                    return 0
                if state == firmware_build.BuildState.CANCELLED.value:
                    return 130
                return 1
    finally:
        builder.unsubscribe(queue)


def _print_status(out_dir: Path, out: TextIO) -> int:
    metadata = firmware_build.read_metadata(out_dir / "metadata.json")
    image = out_dir / "firmware.ota.bin"
    if metadata is None or not image.is_file():
        print(f"No built firmware found in {out_dir}.", file=out)
        return 1
    print(f"image: {image}", file=out)
    print(f"size_bytes: {metadata.size_bytes}", file=out)
    print(f"sha256: {metadata.sha256}", file=out)
    print(f"built_at: {metadata.built_at}", file=out)
    print(f"source_yaml: {metadata.source_yaml}", file=out)
    print(f"esphome_version: {metadata.esphome_version}", file=out)
    return 0


def main(
    argv: Sequence[str] | None = None,
    *,
    builder: firmware_build.FirmwareBuilder | None = None,
    out_dir: str | Path | None = None,
    bundled_image: str | Path | None = None,
    flash: Callable[..., firmware_ota.FlashResult] | None = None,
    out: TextIO | None = None,
) -> int:
    args = build_parser().parse_args(argv)
    stream = out or sys.stdout
    resolved_out_dir = Path(out_dir) if out_dir is not None else _out_dir()

    if args.command == "build":
        resolved_builder = builder or _builder_from_env()
        return asyncio.run(_stream_build(resolved_builder, stream))

    if args.command == "status":
        return _print_status(resolved_out_dir, stream)

    image = (
        resolved_out_dir / "firmware.ota.bin"
        if args.source == "built"
        else Path(bundled_image) if bundled_image is not None else _bundled_image()
    )
    if not image.is_file():
        print(f"Firmware image not found: {image}", file=stream)
        return 1
    result = (flash or firmware_ota.flash_firmware)(
        args.host, image, ota_password=args.ota_password
    )
    print(result.message, file=stream)
    return 0 if result.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
