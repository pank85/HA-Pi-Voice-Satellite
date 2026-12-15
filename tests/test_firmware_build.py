"""Tests for in-container firmware builds and the ``ha-pi-firmware`` CLI."""

import asyncio
import hashlib
import json
import stat

from ha_pi_voice_satellite import firmware_build, firmware_cli, firmware_ota

YAML = "esphome:\n  name: test-voice\n"


def _script(tmp_path, body: str):
    path = tmp_path / "esphome"
    path.write_text("#!/bin/sh\nset -eu\n" + body + "\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def _builder(tmp_path, script, *, psk="s3cr3t-psk", override=None):
    source = tmp_path / "src"
    source.mkdir(exist_ok=True)
    (source / "home-assistant-voice.yaml").write_text(YAML, encoding="utf-8")
    return firmware_build.FirmwareBuilder(
        src_dir=source,
        work_dir=tmp_path / "work",
        out_dir=tmp_path / "out",
        yaml_override=override,
        esphome_bin=str(script),
        psk=psk,
        esphome_data_dir=tmp_path / "data",
        xdg_cache_home=tmp_path / "cache",
    )


def _success_script(tmp_path):
    return _script(
        tmp_path,
        'echo "INFO ESPHome version 2026.11.2"\n'
        'echo "api_encryption_key: $(cat secrets.yaml)"\n'
        'echo "Compiling"\n'
        'build_dir="$ESPHOME_DATA_DIR/build/test-voice/.pioenvs/test-voice"\n'
        'mkdir -p "$build_dir"\n'
        'printf "OTA-IMAGE" > "$build_dir/firmware.ota.bin"',
    )


def test_prepare_writes_secrets_with_0600(tmp_path):
    builder = _builder(tmp_path, _script(tmp_path, "true"))
    paths = builder.prepare()

    assert stat.S_IMODE(paths.secrets.stat().st_mode) == 0o600
    content = paths.secrets.read_text(encoding="utf-8")
    assert content == 'api_encryption_key: "s3cr3t-psk"\n'
    assert paths.yaml.read_text(encoding="utf-8") == YAML
    assert paths.esphome_data_dir.is_dir()
    assert paths.xdg_cache_home.is_dir()


def test_prepare_requires_psk(tmp_path, monkeypatch):
    monkeypatch.delenv("SATELLITE_NOISE_PSK", raising=False)
    builder = _builder(tmp_path, _script(tmp_path, "true"), psk="")
    try:
        builder.prepare()
    except firmware_build.FirmwareBuildError as exc:
        assert "SATELLITE_NOISE_PSK" in str(exc)
    else:  # pragma: no cover - explicit failure is clearer than assertRaises here
        raise AssertionError("prepare() should fail without a PSK")


def test_resolve_psk_prefers_env_file_over_environment(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("SATELLITE_NOISE_PSK=from-file\n", encoding="utf-8")
    monkeypatch.setenv("SATELLITE_NOISE_PSK", "from-environment")

    assert firmware_build.resolve_psk(env_file=env_file) == "from-file"
    assert firmware_build.resolve_psk("explicit", env_file=env_file) == "explicit"


def test_resolve_psk_falls_back_to_environment(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("OTHER=1\n", encoding="utf-8")
    monkeypatch.setenv("SATELLITE_NOISE_PSK", "from-environment")

    assert firmware_build.resolve_psk(env_file=env_file) == "from-environment"


def test_prepare_uses_custom_yaml_override(tmp_path):
    override = tmp_path / "override.yaml"
    override.write_text("# custom marker\n" + YAML, encoding="utf-8")
    builder = _builder(tmp_path, _script(tmp_path, "true"), override=override)

    paths = builder.prepare()

    assert paths.source_yaml == override
    assert "custom marker" in paths.yaml.read_text(encoding="utf-8")


def test_prepare_falls_back_when_override_is_missing(tmp_path):
    builder = _builder(
        tmp_path, _script(tmp_path, "true"), override=tmp_path / "absent.yaml"
    )

    paths = builder.prepare()

    assert paths.source_yaml == tmp_path / "src" / "home-assistant-voice.yaml"


async def test_build_redacts_secret_and_saves_artifact(tmp_path):
    builder = _builder(tmp_path, _success_script(tmp_path))

    assert await builder.start() is True
    assert await builder.wait() is firmware_build.BuildState.SUCCEEDED

    logs = "\n".join(builder.logs())
    assert "s3cr3t-psk" not in logs
    assert firmware_build._SECRET_PLACEHOLDER in logs

    artifact = tmp_path / "out" / "firmware.ota.bin"
    assert artifact.read_bytes() == b"OTA-IMAGE"
    metadata = builder.metadata()
    assert metadata is not None
    assert metadata.size_bytes == len(b"OTA-IMAGE")
    assert metadata.sha256 == hashlib.sha256(b"OTA-IMAGE").hexdigest()
    assert metadata.esphome_version == "2026.11.2"
    assert metadata.source_yaml == str(tmp_path / "src" / "home-assistant-voice.yaml")
    assert metadata.built_at
    saved = json.loads((tmp_path / "out" / "metadata.json").read_text(encoding="utf-8"))
    assert saved["sha256"] == metadata.sha256
    assert not list((tmp_path / "out").glob("*.tmp"))
    assert not list((tmp_path / "out").glob(".*.tmp"))


async def test_build_is_single_flight_and_can_be_cancelled(tmp_path):
    builder = _builder(
        tmp_path, _script(tmp_path, 'echo "started"\nsleep 30\n')
    )

    assert await builder.start() is True
    for _ in range(500):
        if builder._process is not None and "started" in builder.logs():
            break
        await asyncio.sleep(0.01)
    assert builder.is_building
    assert await builder.start() is False

    assert await builder.cancel() is True
    assert await builder.wait() is firmware_build.BuildState.CANCELLED
    assert await builder.cancel() is False


async def test_build_failure_records_state(tmp_path):
    builder = _builder(tmp_path, _script(tmp_path, 'echo "boom"\nexit 3'))

    assert await builder.start() is True
    assert await builder.wait() is firmware_build.BuildState.FAILED
    assert "status 3" in (builder.status()["error"] or "")
    assert builder.metadata() is None


def test_cli_parser_exposes_subcommands():
    parser = firmware_cli.build_parser()
    assert parser.parse_args(["build"]).command == "build"
    assert parser.parse_args(["status"]).command == "status"
    flash = parser.parse_args(["flash", "--host", "192.0.2.10"])
    assert flash.command == "flash"
    assert flash.host == "192.0.2.10"
    assert flash.source == "bundled"


def test_cli_status_prints_metadata(tmp_path, capsys):
    out = tmp_path / "out"
    out.mkdir()
    image = out / "firmware.ota.bin"
    image.write_bytes(b"OTA")
    metadata = firmware_build.BuildMetadata(
        built_at="2026-12-15T10:00:00+00:00",
        sha256=hashlib.sha256(b"OTA").hexdigest(),
        size_bytes=3,
        source_yaml="/app/firmware-src/home-assistant-voice.yaml",
        esphome_version="2026.11.2",
    )
    (out / "metadata.json").write_text(json.dumps(metadata.to_dict()), encoding="utf-8")

    assert firmware_cli.main(["status"], out_dir=out) == 0
    printed = capsys.readouterr().out
    assert metadata.sha256 in printed
    assert "esphome_version: 2026.11.2" in printed


def test_cli_status_without_artifact(tmp_path, capsys):
    assert firmware_cli.main(["status"], out_dir=tmp_path / "empty") == 1
    assert "No built firmware" in capsys.readouterr().out


def test_cli_flash_uses_built_or_bundled_image(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    built = out / "firmware.ota.bin"
    built.write_bytes(b"OTA")
    bundled = tmp_path / "bundled.ota.bin"
    bundled.write_bytes(b"BUNDLED")
    calls = []

    def flash(host, path, ota_password=None):
        calls.append((host, path, ota_password))
        return firmware_ota.FlashResult(True, "uploaded")

    assert firmware_cli.main(
        ["flash", "--host", "192.0.2.10", "--source", "built"],
        out_dir=out,
        flash=flash,
    ) == 0
    assert firmware_cli.main(
        ["flash", "--host", "192.0.2.11"], out_dir=out, bundled_image=bundled, flash=flash
    ) == 0
    assert calls == [
        ("192.0.2.10", built, None),
        ("192.0.2.11", bundled, None),
    ]


def test_cli_flash_missing_image(tmp_path, capsys):
    calls = []
    code = firmware_cli.main(
        ["flash", "--host", "192.0.2.10", "--source", "built"],
        out_dir=tmp_path / "empty",
        flash=lambda *a, **k: calls.append(a),
    )
    assert code == 1
    assert calls == []
    assert "Firmware image not found" in capsys.readouterr().out


def test_cli_build_streams_and_writes_artifact(tmp_path, monkeypatch, capsys):
    source = tmp_path / "src"
    source.mkdir()
    (source / "home-assistant-voice.yaml").write_text(YAML, encoding="utf-8")
    script = _success_script(tmp_path)
    out = tmp_path / "out"
    monkeypatch.setenv("ESPHOME_BIN", str(script))
    monkeypatch.setenv("FIRMWARE_SRC_DIR", str(source))
    monkeypatch.setenv("FIRMWARE_WORK_DIR", str(tmp_path / "work"))
    monkeypatch.setenv("FIRMWARE_OUT_DIR", str(out))
    monkeypatch.setenv("ESPHOME_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("SATELLITE_NOISE_PSK", "s3cr3t-psk")

    assert firmware_cli.main(["build"]) == 0
    printed = capsys.readouterr().out
    assert "[build] succeeded" in printed
    assert "s3cr3t-psk" not in printed
    assert (out / "firmware.ota.bin").read_bytes() == b"OTA-IMAGE"
    assert firmware_cli.main(["status"], out_dir=out) == 0
