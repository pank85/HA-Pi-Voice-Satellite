import httpx

from hermes_voice_satellite import ui
from hermes_voice_satellite.device_control import DeviceControl


async def test_device_page_and_submission(tmp_path, monkeypatch):
    monkeypatch.setattr(ui, "load_settings", lambda *a, **k: object())
    calls = []
    async def listing(settings):
        return [DeviceControl(1, "Wake word", "switch", True), DeviceControl(2, "Mode", "select", "Low", ["Low", "High"])]
    async def setting(settings, key, action, value):
        calls.append((key, action, value))
    app = ui.create_app(config_path=tmp_path / "x", env_path=tmp_path / "env", device_list=listing, device_set=setting)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        page = await client.get("/device")
        assert page.status_code == 200
        assert 'Wake word' in page.text and 'High' in page.text
        assert page.headers['cache-control'] == 'no-store'
        assert 'action="/settings/device"' in page.text
        for name in ('satellite_host', 'satellite_port', 'satellite_noise_psk', 'ha_url', 'ha_token'):
            assert f'name="{name}"' in page.text
        assert 'name="stt_uri"' not in page.text
        assert 'aria-current="page"' in page.text
        assert '<option value="on" selected>' in page.text
        blocked = await client.post('/device/1', data={'action': 'switch', 'value': 'on'}, headers={'Origin': 'https://evil.example'})
        assert blocked.status_code == 403
        response = await client.post('/device/1', data={'action': 'switch', 'value': 'off'})
    assert response.status_code == 303
    assert calls == [(1, 'switch', 'off')]


async def test_device_errors_do_not_expose_secrets(tmp_path, monkeypatch):
    monkeypatch.setattr(ui, "load_settings", lambda *a, **k: object())
    async def listing(settings):
        raise RuntimeError('secret-value')
    app = ui.create_app(config_path=tmp_path / 'x', env_path=tmp_path / 'env', device_list=listing)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        response = await client.get('/device')
    assert 'secret-value' not in response.text
    assert 'unavailable' in response.text.lower()


async def test_wake_word_select_is_discovered_and_submitted(tmp_path, monkeypatch):
    monkeypatch.setattr(ui, "load_settings", lambda *a, **k: object())
    calls = []

    async def listing(settings):
        return [DeviceControl(42, "Wake word", "select", "Hey Jarvis", ["Okay Nabu", "Hey Jarvis", "Hey Mycroft"])]

    async def setting(settings, key, action, value):
        calls.append((key, action, value))

    app = ui.create_app(config_path=tmp_path / "x", env_path=tmp_path / "env", device_list=listing, device_set=setting)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        page = await client.get("/device")
        assert 'action="/device/42"' in page.text
        assert 'value="Hey Jarvis" selected' in page.text
        assert all(word in page.text for word in ("Okay Nabu", "Hey Jarvis", "Hey Mycroft"))
        response = await client.post("/device/42", data={"action": "select", "value": "Hey Mycroft"})
    assert response.status_code == 303
    assert calls == [(42, "select", "Hey Mycroft")]


async def test_no_wake_word_selector_when_not_advertised(tmp_path, monkeypatch):
    monkeypatch.setattr(ui, "load_settings", lambda *a, **k: object())

    async def listing(settings):
        return []

    app = ui.create_app(config_path=tmp_path / "x", env_path=tmp_path / "env", device_list=listing)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        page = await client.get("/device")
    assert page.status_code == 200
    assert "No controllable device options found" in page.text
    assert "Hey Jarvis" not in page.text
    assert "Hey Mycroft" not in page.text
