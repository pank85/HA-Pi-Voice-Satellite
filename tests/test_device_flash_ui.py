import asyncio
import re
from types import SimpleNamespace

import httpx
import pytest

from ha_pi_voice_satellite import firmware_build, firmware_ota, ui


class StubBuilder:
    """Minimal FirmwareBuilder stand-in for UI route tests."""

    def __init__(self, artifact_path):
        self.state = firmware_build.BuildState.IDLE
        self.calls = []
        self.subscribers = set()
        self.artifact_path = artifact_path
        self._logs = ["build log line"]
        self._artifact = None

    async def start(self):
        self.calls.append("start")
        if self.state is firmware_build.BuildState.BUILDING:
            return False
        self.state = firmware_build.BuildState.BUILDING
        return True

    async def cancel(self):
        self.calls.append("cancel")
        if self.state is not firmware_build.BuildState.BUILDING:
            return False
        self.state = firmware_build.BuildState.CANCELLED
        return True

    def status(self):
        return {
            "state": self.state.value,
            "error": None,
            "started_at": None,
            "finished_at": None,
            "logs": list(self._logs),
            "artifact": self._artifact,
        }

    def subscribe(self):
        queue = asyncio.Queue()
        self.subscribers.add(queue)
        return queue

    def unsubscribe(self, queue):
        self.subscribers.discard(queue)


async def _make_app(tmp_path, monkeypatch, *, flash_result=None, built_image=None, builder=None, bundled_image=True):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "satellite.toml").write_text("[satellite]\nhost = '192.0.2.10'\n", encoding="utf-8")
    (config_dir / ".env").write_text("SATELLITE_NOISE_PSK=secret\n", encoding="utf-8")
    image = tmp_path / "firmware.ota.bin"
    if bundled_image:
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
        firmware_builder=builder,
        built_firmware_path=built_image,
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


async def test_device_page_shows_build_card_and_first_build_note(tmp_path, monkeypatch):
    app, _, _ = await _make_app(tmp_path, monkeypatch)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        page = await client.get("/device")
    assert page.status_code == 200
    assert "Build Firmware from Source" in page.text
    assert "~1.8" in page.text
    assert "several minutes" in page.text
    assert 'id="build-start"' in page.text
    assert 'id="build-cancel"' in page.text
    assert 'id="build-log"' in page.text


async def test_build_start_conflict_cancel_and_status(tmp_path, monkeypatch):
    stub = StubBuilder(tmp_path / "out" / "firmware.ota.bin")
    app, _, _ = await _make_app(tmp_path, monkeypatch, builder=stub)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        first = await client.post("/device/firmware/build")
        assert first.status_code == 202
        second = await client.post("/device/firmware/build")
        assert second.status_code == 409
        status = await client.get("/device/firmware/build/status")
        assert status.status_code == 200
        assert status.json()["state"] == "building"
        assert status.json()["logs"] == ["build log line"]
        cancelled = await client.post("/device/firmware/build/cancel")
        assert cancelled.status_code == 202
        assert cancelled.json() == {"cancelled": True}
        again = await client.post("/device/firmware/build/cancel")
        assert again.status_code == 409
    assert stub.calls == ["start", "start", "cancel", "cancel"]


async def test_build_events_streams_status(tmp_path):
    stub = StubBuilder(tmp_path / "out" / "firmware.ota.bin")

    class ConnectedRequest:
        async def is_disconnected(self):
            return True

    stream = ui._firmware_event_stream(ConnectedRequest(), stub)
    assert await anext(stream) == "retry: 3000\n\n"
    status = await anext(stream)
    assert status.startswith("event: status")
    assert '"state": "idle"' in status
    with pytest.raises(StopAsyncIteration):
        await anext(stream)
    assert stub.subscribers == set()


async def test_built_firmware_download_and_page_link(tmp_path, monkeypatch):
    built = tmp_path / "built" / "firmware.ota.bin"
    built.parent.mkdir()
    built.write_bytes(b"OTA-IMAGE")
    app, _, _ = await _make_app(tmp_path, monkeypatch, built_image=built)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        page = await client.get("/device")
        response = await client.get("/device/firmware/built/download")
    assert page.status_code == 200
    assert 'href="/device/firmware/built/download"' in page.text
    assert response.status_code == 200
    assert response.content == b"OTA-IMAGE"


async def test_built_firmware_download_missing(tmp_path, monkeypatch):
    app, _, _ = await _make_app(tmp_path, monkeypatch)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/device/firmware/built/download")
    assert response.status_code == 404


async def test_build_post_routes_reject_cross_origin(tmp_path, monkeypatch):
    stub = StubBuilder(tmp_path / "out" / "firmware.ota.bin")
    app, _, _ = await _make_app(tmp_path, monkeypatch, builder=stub)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        for path in ("/device/firmware/build", "/device/firmware/build/cancel"):
            blocked = await client.post(path, headers={"Origin": "https://evil.example"})
            assert blocked.status_code == 403
        allowed = await client.post(
            "/device/firmware/build", headers={"Origin": "http://test"}
        )
        assert allowed.status_code == 202


async def test_prepare_and_flash_built_source(tmp_path, monkeypatch):
    built = tmp_path / "built" / "firmware.ota.bin"
    built.parent.mkdir()
    built.write_bytes(b"\xe9" + b"y" * 100)
    app, calls, _ = await _make_app(tmp_path, monkeypatch, built_image=built)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        prepared = await client.post(
            "/device/flash/prepare",
            data={"confirm_host": "192.0.2.10", "source": "built"},
        )
        assert prepared.status_code == 200
        backup = re.search(r"/device/flash/backup/(pre-flash-[^\"]+\.zip)", prepared.text).group(1)
        assert 'name="source" value="built"' in prepared.text
        flashed = await client.post(
            "/device/flash",
            data={"backup": backup, "confirm_host": "192.0.2.10", "source": "built"},
        )
    assert flashed.status_code == 303
    assert calls == [("192.0.2.10", built)]


async def test_prepare_built_source_without_artifact(tmp_path, monkeypatch):
    app, calls, _ = await _make_app(tmp_path, monkeypatch)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/device/flash/prepare",
            data={"confirm_host": "192.0.2.10", "source": "built"},
        )
    assert response.status_code == 422
    assert "No built firmware image" in response.text
    assert calls == []


async def test_prepare_source_defaults_to_built_when_bundled_missing(tmp_path, monkeypatch):
    built = tmp_path / "built" / "firmware.ota.bin"
    built.parent.mkdir()
    built.write_bytes(b"\xe9" + b"y" * 100)
    app, _, _ = await _make_app(tmp_path, monkeypatch, built_image=built, bundled_image=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        page = await client.get("/device")
    assert page.status_code == 200
    assert 'value="bundled" disabled' in page.text
    assert 'value="built" id="flash-source-built-option" selected' in page.text


async def test_build_page_and_status_format_artifact_metadata(tmp_path, monkeypatch):
    stub = StubBuilder(tmp_path / "out" / "firmware.ota.bin")
    stub._artifact = {
        "built_at": "2026-12-15T10:00:00+00:00",
        "sha256": "a" * 64,
        "size_bytes": 1048576,
        "source_yaml": "home-assistant-voice.yaml",
        "esphome_version": "2026.11.2",
    }
    app, _, _ = await _make_app(tmp_path, monkeypatch, builder=stub)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        page = await client.get("/device")
        status = await client.get("/device/firmware/build/status")
    assert "Built 2026-12-15 10:00 UTC" in page.text
    assert status.json()["artifact"]["built_at_display"] == "2026-12-15 10:00 UTC"
    assert status.json()["artifact"]["download_url"] == "/device/firmware/built/download"


async def test_failed_build_renders_error_badge(tmp_path, monkeypatch):
    stub = StubBuilder(tmp_path / "out" / "firmware.ota.bin")
    stub.state = firmware_build.BuildState.FAILED
    app, _, _ = await _make_app(tmp_path, monkeypatch, builder=stub)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        page = await client.get("/device")
    assert 'class="badge badge-err"' in page.text
    assert 'id="build-start" aria-busy="false"' in page.text
    assert 'id="build-cancel" disabled' in page.text
