import httpx

from ha_pi_voice_satellite import ui
from ha_pi_voice_satellite.device_control import DeviceControl


async def test_device_pages_clamp_and_show_distinct_controls(tmp_path, monkeypatch):
    monkeypatch.setattr(ui, "load_settings", lambda *a, **k: object())
    async def listing(settings):
        return [DeviceControl(i, f"Control {i:02}", "switch", False) for i in range(25)]
    async def setting(settings, key, action, value):
        pass
    app = ui.create_app(config_path=tmp_path / 'config', env_path=tmp_path / 'env', device_list=listing, device_set=setting)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        first = await client.get('/device')
        last = await client.get('/device?page=999')
        sent = await client.post('/device/24', data={'action': 'switch', 'value': 'on', 'page': '3'})
    assert 'page=3' in sent.headers['location']
    assert 'Control 00' in first.text and 'Control 24' not in first.text
    assert 'Control 24' in last.text and 'Control 00' not in last.text
    assert 'Page 3 of 3' in last.text


async def test_logs_pages_keep_lines_and_latest_by_default(tmp_path):
    logs = [f'line-{i:03}' for i in range(50)]
    app = ui.create_app(config_path=tmp_path / 'config', env_path=tmp_path / 'env', log_provider=lambda limit: logs[-limit:])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        latest = await client.get('/logs?lines=50')
        first = await client.get('/logs?lines=50&log_page=1')
        status = await client.get('/status?lines=50')
    assert 'line-049' in latest.text and 'line-030' in latest.text and 'line-029' not in latest.text
    assert 'line-000' in first.text and 'line-049' not in first.text
    assert 'lines=50' in first.text
    assert 'line-049' not in status.text and '<pre class="logs">' not in status.text


async def test_voice_pages_are_independent(tmp_path, monkeypatch):
    async def catalog(client):
        return [f'available-{i:02}' for i in range(25)]
    monkeypatch.setattr(ui, 'list_installed_voices', lambda directory: [f'installed-{i:02}' for i in range(25)])
    monkeypatch.setattr(ui, 'fetch_available_voices', catalog)
    app = ui.create_app(config_path=tmp_path / 'config', env_path=tmp_path / 'env', piper_voices_dir=tmp_path)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        page = await client.get('/voices?installed_page=2&available_page=1')
    assert 'installed-10' in page.text and 'installed-00' not in page.text
    assert 'available-00' in page.text and 'available-10' not in page.text
    assert 'available_page=1' in page.text
