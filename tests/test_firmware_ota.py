import subprocess
import zipfile
from datetime import UTC, datetime

from ha_pi_voice_satellite import firmware_ota


def _config(tmp_path):
    config = tmp_path / "config"
    config.mkdir()
    (config / "satellite.toml").write_text("[satellite]\nhost = '192.0.2.10'\n", encoding="utf-8")
    (config / ".env").write_text("SATELLITE_NOISE_PSK=secret\n", encoding="utf-8")
    (config / "satellite.log").write_text("log\n", encoding="utf-8")
    (config / "satellite.pid").write_text("123\n", encoding="utf-8")
    (config / "backups").mkdir()
    (config / "backups" / "old.zip").write_bytes(b"old")
    return config


def test_backup_contains_config_and_flash_image(tmp_path):
    config = _config(tmp_path)
    image = tmp_path / "firmware.ota.bin"
    image.write_bytes(b"\xe9" + b"x" * 100)
    now = datetime(2026, 12, 8, 9, 0, 0, tzinfo=UTC)

    backup = firmware_ota.create_pre_flash_backup(
        config, tmp_path / "backups", image, device_host="192.0.2.10", now=now
    )

    assert backup.name == "pre-flash-20261208T090000Z.zip"
    assert backup.stat().st_mode & 0o777 == 0o600
    with zipfile.ZipFile(backup) as archive:
        names = set(archive.namelist())
        assert "config/satellite.toml" in names
        assert "config/.env" in names
        assert "firmware/firmware.ota.bin" in names
        assert "MANIFEST.txt" in names
        assert "config/satellite.log" not in names
        assert "config/satellite.pid" not in names
        assert not any(name.startswith("config/backups") for name in names)
        manifest = archive.read("MANIFEST.txt").decode()
    assert "NOT a read-back dump" in manifest
    assert "192.0.2.10" in manifest
    assert str(image.stat().st_size) in manifest


def test_backup_does_not_overwrite_same_second(tmp_path):
    config = _config(tmp_path)
    now = datetime(2026, 12, 8, 9, 0, 0, tzinfo=UTC)
    first = firmware_ota.create_pre_flash_backup(
        config, tmp_path / "backups", None, device_host="192.0.2.10", now=now
    )
    second = firmware_ota.create_pre_flash_backup(
        config, tmp_path / "backups", None, device_host="192.0.2.10", now=now
    )
    assert first != second
    assert second.name.endswith("-1.zip")


def test_flash_builds_esphome_ota_command(tmp_path):
    image = tmp_path / "firmware.ota.bin"
    image.write_bytes(b"\xe9" + b"x" * 100)
    calls = []

    class Completed:
        returncode = 0
        stdout = ""
        stderr = ""

    def runner(command, **kwargs):
        calls.append((command, kwargs))
        return Completed()

    result = firmware_ota.flash_firmware(
        "192.0.2.10",
        image,
        esphome_bin="/opt/esphome/bin/esphome",
        ota_password="secret",
        runner=runner,
    )

    assert result.ok
    command, kwargs = calls[0]
    assert command[:3] == ["/opt/esphome/bin/esphome", "upload", "--file"]
    assert command[3] == str(image)
    assert command[command.index("--device") + 1] == "192.0.2.10"
    assert command[command.index("--ota-port") + 1] == "3232"
    assert command[command.index("--ota-platform") + 1] == "esphome"
    assert command[-2:] == ["--ota-password", "secret"]
    assert kwargs["timeout"] == 180.0
    assert kwargs["check"] is False


def test_flash_rejects_invalid_target_and_missing_image(tmp_path):
    image = tmp_path / "firmware.ota.bin"
    image.write_bytes(b"\xe9")
    calls = []
    assert not firmware_ota.flash_firmware("-rf", image, runner=lambda *a, **k: calls.append(a)).ok
    assert not firmware_ota.flash_firmware("192.0.2.10", tmp_path / "missing.bin", runner=lambda *a, **k: calls.append(a)).ok
    assert calls == []


def test_flash_reports_failure_without_leaking_password(tmp_path, caplog):
    image = tmp_path / "firmware.ota.bin"
    image.write_bytes(b"\xe9")

    class Failed:
        returncode = 1
        stdout = ""
        stderr = "auth secret failed"

    result = firmware_ota.flash_firmware(
        "192.0.2.10",
        image,
        esphome_bin="/opt/esphome/bin/esphome",
        ota_password="secret",
        runner=lambda *a, **k: Failed(),
    )

    assert not result.ok
    assert "failed" in result.message.lower()
    assert "secret" not in result.message
    assert "secret" not in caplog.text


def test_flash_handles_timeout(tmp_path):
    image = tmp_path / "firmware.ota.bin"
    image.write_bytes(b"\xe9")

    def runner(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd="esphome", timeout=1)

    result = firmware_ota.flash_firmware(
        "192.0.2.10", image, esphome_bin="/opt/esphome/bin/esphome", runner=runner
    )
    assert not result.ok
    assert "timed out" in result.message
