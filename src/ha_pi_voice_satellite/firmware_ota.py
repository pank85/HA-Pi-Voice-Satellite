"""Bundle, back up and OTA-flash the Voice PE firmware image."""

from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import subprocess
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

LOGGER = logging.getLogger(__name__)

DEFAULT_FIRMWARE_PATH = Path("/app/firmware/firmware.ota.bin")
BACKUP_NAME_RE = re.compile(r"^pre-flash-\d{8}T\d{6}Z(?:-\d+)?\.zip$")
_HOST_RE = re.compile(r"^[A-Za-z0-9._:%-]+$")
_MAX_HOST_LENGTH = 253
_OTA_PORT = 3232
_OTA_TIMEOUT_SECONDS = 180.0
_SKIPPED_NAMES = frozenset({"satellite.pid", "status.json"})
_SKIPPED_SUFFIXES = frozenset({".log"})


@dataclass(frozen=True)
class FirmwareInfo:
    """Metadata for the firmware image bundled in the container."""

    name: str
    size: int
    sha256: str
    modified: datetime


@dataclass(frozen=True)
class FlashResult:
    """Outcome of an OTA upload, safe to show in the UI."""

    ok: bool
    message: str


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def firmware_info(path: Path) -> FirmwareInfo | None:
    """Return image metadata, or None when no usable image is bundled."""
    try:
        stat = path.stat()
    except OSError:
        return None
    if not path.is_file() or stat.st_size <= 0:
        return None
    try:
        digest = _sha256(path)
    except OSError:
        return None
    return FirmwareInfo(
        name=path.name,
        size=stat.st_size,
        sha256=digest,
        modified=datetime.fromtimestamp(stat.st_mtime, tz=UTC),
    )


def _backup_target(backup_dir: Path, now: datetime) -> Path:
    stem = f"pre-flash-{now.strftime('%Y%m%dT%H%M%SZ')}"
    target = backup_dir / f"{stem}.zip"
    counter = 1
    while target.exists():
        target = backup_dir / f"{stem}-{counter}.zip"
        counter += 1
    return target


def _manifest(now: datetime, device_host: str, firmware: FirmwareInfo | None) -> str:
    lines = [
        "HA Pi Voice Satellite pre-flash backup",
        f"Created: {now.isoformat()}",
        f"Satellite host: {device_host}",
    ]
    if firmware is not None:
        lines += [
            f"Firmware image: {firmware.name}",
            f"Firmware size: {firmware.size} bytes",
            f"Firmware sha256: {firmware.sha256}",
        ]
    else:
        lines.append("Firmware image: not bundled")
    lines += [
        "",
        "This is NOT a read-back dump of the device's current firmware.",
        "ESPHome OTA cannot read firmware back from the device. This archive",
        "contains the service configuration and the image that is about to be",
        "flashed. For a full device backup, connect USB and use esptool",
        "read_flash before flashing.",
        "",
        "The archive may contain secrets from /config/.env (API keys, tokens,",
        "the satellite PSK). Keep it private and store it encrypted.",
        "",
        "Restore: stop the app, extract config/ over /config, restore file modes,",
        "then restart. firmware/ holds the image that was flashed, not the",
        "device's previous firmware.",
    ]
    return "\n".join(lines) + "\n"


def create_pre_flash_backup(
    config_dir: Path,
    backup_dir: Path,
    firmware_image: Path | None,
    *,
    device_host: str,
    now: datetime | None = None,
) -> Path:
    """Archive config plus the image being flashed; returns the backup path.

    The archive is written with mode 0600 because it can contain secrets.
    """
    timestamp = now or datetime.now(UTC)
    backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = _backup_target(backup_dir, timestamp)
    temporary = target.with_name(target.name + ".part")
    info = firmware_info(firmware_image) if firmware_image is not None else None
    try:
        with zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED) as archive:
            if config_dir.is_dir():
                for path in sorted(config_dir.rglob("*")):
                    if not path.is_file():
                        continue
                    relative = path.relative_to(config_dir)
                    if relative.parts and relative.parts[0] == "backups":
                        continue
                    if path.name in _SKIPPED_NAMES or path.suffix in _SKIPPED_SUFFIXES:
                        continue
                    archive.write(path, arcname=f"config/{relative.as_posix()}")
            if firmware_image is not None and info is not None:
                archive.write(firmware_image, arcname=f"firmware/{firmware_image.name}")
            archive.writestr("MANIFEST.txt", _manifest(timestamp, device_host, info))
        os.chmod(temporary, 0o600)
        temporary.replace(target)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    return target


def _valid_host(host: str) -> bool:
    return (
        bool(host)
        and len(host) <= _MAX_HOST_LENGTH
        and not host.startswith("-")
        and _HOST_RE.fullmatch(host) is not None
    )


def flash_firmware(
    host: str,
    image: Path,
    *,
    esphome_bin: str | None = None,
    ota_port: int = _OTA_PORT,
    ota_password: str | None = None,
    timeout: float = _OTA_TIMEOUT_SECONDS,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> FlashResult:
    """Upload a prebuilt OTA image with the ESPHome CLI.

    The caller must have confirmed the target host and downloaded the backup.
    """
    if not _valid_host(host):
        return FlashResult(False, "The satellite host is not a valid OTA target.")
    if not image.is_file() or image.stat().st_size <= 0:
        return FlashResult(False, "No firmware image is bundled in this container.")
    binary = esphome_bin or os.environ.get("ESPHOME_BIN") or shutil.which("esphome")
    if not binary:
        return FlashResult(False, "The ESPHome OTA tool is not installed.")
    command = [
        binary,
        "upload",
        "--file",
        str(image),
        "--device",
        host,
        "--ota-port",
        str(ota_port),
        "--ota-platform",
        "esphome",
    ]
    if ota_password:
        command += ["--ota-password", ota_password]
    try:
        completed = runner(
            command,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return FlashResult(False, "The OTA upload timed out. Check the device and retry.")
    except OSError:
        return FlashResult(False, "The OTA uploader could not be started.")
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()
        if ota_password:
            detail = detail.replace(ota_password, "***")
        LOGGER.warning(
            "ESPHome OTA to %s failed with exit %s: %s",
            host,
            completed.returncode,
            detail[-1000:],
        )
        return FlashResult(False, "The OTA upload failed. Check the device address and the container logs.")
    return FlashResult(True, "Firmware uploaded. The device is rebooting.")
