import re
from types import SimpleNamespace

import httpx

from ha_pi_voice_satellite import firmware_ota, ui


async def _make_app(tmp_path, monkeypatch, *, flash_result=None):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "satellite.toml").write_text("[satellite]\nhost = '192.0.2.10'\n", encoding="utf-8")
    (config_dir / ".env").write_text("SATELLITE_NOISE_PSK=secret\n", encoding="utf-8")
    image = tmp_path / "firmware.ota.bin"
    image.write_bytes(b"\xe9" + b"x" * 100)

    monkeypatch.setattr(
        ui, "load_settings", lambda *a, **k: SimpleNamespace(satellite_host="192.0.2.10")
    )
    calls = []

    def flash(host, path):
        calls.append((host, path))
        return flash_result or firmware_ota.FlashResult(True, "uploaded")

    async def listing(settings):
        return []

    app = ui.create_app(
        config_path=config_dir / "satellite.toml",
        env_path=config_dir / ".env",
        device_list=listing,
        firmware_path=image,
        backup_dir=tmp_path / "backups",
        ota_flash=flash,
    )
    return app, calls, image


async def test_device_page_shows_firmware_and_disclaimer(tmp_path, monkeypatch):
    app, _, _ = await _make_app(tmp_path, monkeypatch)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        page = await client.get("/device")
    assert page.status_code == 200
    assert "firmware.ota.bin" in page.text
    assert "We are not responsible" in page.text
    assert 'action="/device/flash/prepare"' in page.text
    assert 'action="/device/flash"' not in page.text


async def test_prepare_backup_then_flash(tmp_path, monkeypatch):
    app, calls, image = await _make_app(tmp_path, monkeypatch)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        rejected = await client.post("/device/flash/prepare", data={"confirm_host": "wrong"})
        assert rejected.status_code == 422
        assert not (tmp_path / "backups").exists()

        prepared = await client.post(
            "/device/flash/prepare", data={"confirm_host": "192.0.2.10"}
        )
        assert prepared.status_code == 200
        match = re.search(r"/device/flash/backup/(pre-flash-[^\"]+\.zip)", prepared.text)
        assert match, prepared.text
        backup = match.group(1)
        assert (tmp_path / "backups" / backup).is_file()
        assert "download it now" in prepared.text
        assert 'action="/device/flash"' in prepared.text

        download = await client.get(f"/device/flash/backup/{backup}")
        assert download.status_code == 200
        assert download.headers["content-type"] == "application/zip"

        flashed = await client.post(
            "/device/flash", data={"backup": backup, "confirm_host": "192.0.2.10"}
        )
    assert flashed.status_code == 303
    assert calls == [("192.0.2.10", image)]
    assert f"backup={backup}" in flashed.headers["location"]


async def test_flash_failure_keeps_backup_link(tmp_path, monkeypatch):
    app, calls, _ = await _make_app(
        tmp_path, monkeypatch, flash_result=firmware_ota.FlashResult(False, "OTA upload failed")
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        prepared = await client.post(
            "/device/flash/prepare", data={"confirm_host": "192.0.2.10"}
        )
        backup = re.search(r"/device/flash/backup/(pre-flash-[^\"]+\.zip)", prepared.text).group(1)
        response = await client.post(
            "/device/flash", data={"backup": backup, "confirm_host": "192.0.2.10"}
        )
    assert response.status_code == 502
    assert "OTA upload failed" in response.text
    assert backup in response.text
    assert calls


async def test_flash_rejects_unknown_backup_and_cross_origin(tmp_path, monkeypatch):
    app, calls, _ = await _make_app(tmp_path, monkeypatch)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        blocked = await client.post(
            "/device/flash/prepare",
            data={"confirm_host": "192.0.2.10"},
            headers={"Origin": "https://evil.example"},
        )
        assert blocked.status_code == 403
        missing = await client.post(
            "/device/flash",
            data={"backup": "../secrets.zip", "confirm_host": "192.0.2.10"},
        )
        assert missing.status_code == 422
        not_found = await client.get("/device/flash/backup/not-a-backup.zip")
        assert not_found.status_code == 404
    assert calls == []
