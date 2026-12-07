import asyncio
import json

import httpx
import pytest

from ha_pi_voice_satellite.cli import run_service
from ha_pi_voice_satellite.config import ConfigError, load_settings
from ha_pi_voice_satellite.pi_client import PiChat
from ha_pi_voice_satellite.services import ServiceError


def test_pi_configuration_validates_agent_url():
    settings = load_settings(environ={'SATELLITE_HOST': 'satellite', 'PI_AGENT_URL': 'http://127.0.0.1:8091'})
    assert settings.pi_agent_url == 'http://127.0.0.1:8091'
    assert load_settings(environ={'SATELLITE_HOST': 'satellite'}).pi_agent_url == 'http://127.0.0.1:8091'
    with pytest.raises(ConfigError):
        load_settings(environ={'SATELLITE_HOST': 'satellite', 'PI_AGENT_URL': 'file:///tmp/agent'})


@pytest.mark.asyncio
async def test_service_selects_pi_chat_when_configured():
    settings = load_settings(environ={'SATELLITE_HOST': 'satellite', 'PI_AGENT_URL': 'http://127.0.0.1:8091'})
    selected = []

    class Service:
        async def run(self, stop_event: asyncio.Event) -> None:
            stop_event.set()

    def factory(_settings, pipeline):
        selected.append(pipeline._chat)
        return Service()

    await run_service(settings, service_factory=factory, install_signals=False)
    assert isinstance(selected[0], PiChat)


@pytest.mark.asyncio
async def test_pi_client_forwards_voice_prompt_and_uses_unique_request_ids():
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        assert str(request.url) == 'http://agent:8091/turn'
        return httpx.Response(200, json={'text': '  Hello there  '})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        chat = PiChat('http://agent:8091', 5, http)
        assert await chat.complete(' hello ', system='Keep it brief') == 'Hello there'
        assert await chat.complete('again') == 'Hello there'
        assert requests[0]['text'] == 'hello'
        assert requests[0]['system'] == 'Keep it brief'
        assert requests[0]['requestId'] != requests[1]['requestId']
        await chat.aclose()
        assert not http.is_closed


@pytest.mark.asyncio
async def test_pi_client_sanitizes_errors():
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(500, text='secret'))) as http:
        with pytest.raises(ServiceError) as error:
            await PiChat('http://agent', 5, http).complete('hello')
        assert error.value.stage == 'pi'
        assert 'secret' not in str(error.value)


@pytest.mark.asyncio
async def test_ui_saves_pi_url_and_sends_session_turns_to_pi(tmp_path, monkeypatch):
    from ha_pi_voice_satellite import ui as ui_module
    from ha_pi_voice_satellite.config import write_settings_toml

    cfg_path = tmp_path / 'satellite.toml'
    env_path = tmp_path / '.env'
    log_path = tmp_path / 'satellite.log'
    write_settings_toml(cfg_path, {'satellite': {'host': '192.0.2.1'}})
    env_path.write_text('PI_AGENT_URL=http://agent:8091\n', encoding='utf-8')
    log_path.write_text('', encoding='utf-8')

    calls = {}

    class FakePi:
        def __init__(self, base_url, timeout, http_client=None):
            calls['base_url'] = base_url

        async def complete(self, text, *, system=None):
            calls['text'] = text
            return 'Pi απάντηση'

        async def aclose(self):
            calls['closed'] = True

    monkeypatch.setattr(ui_module, 'PiChat', FakePi)
    app = ui_module.create_app(config_path=cfg_path, env_path=env_path, log_path=log_path)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://testserver', follow_redirects=False) as client:
        sent = await client.post('/session/send', data={'text': 'γεια'})
        saved = await client.post('/settings/general', data={'pi_agent_url': 'http://other:8091'})

    assert sent.status_code == 303
    assert saved.status_code == 303
    assert calls == {'base_url': 'http://agent:8091', 'text': 'γεια', 'closed': True}
    assert load_settings(str(cfg_path), environ={}).pi_agent_url == 'http://other:8091'


@pytest.mark.asyncio
async def test_pi_client_reset_returns_the_new_session_id():
    requests = []

    def handler(request):
        requests.append(request)
        assert request.method == 'POST'
        assert str(request.url) == 'http://agent:8091/reset'
        return httpx.Response(200, json={'id': '  session-2  '})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        chat = PiChat('http://agent:8091/', 5, http)
        assert await chat.reset() == 'session-2'
        assert len(requests) == 1
        await chat.aclose()
        assert not http.is_closed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'response',
    [
        httpx.Response(200, json={}),
        httpx.Response(200, json={'id': ''}),
        httpx.Response(200, json={'id': 42}),
        httpx.Response(200, text='not json'),
    ],
)
async def test_pi_client_reset_rejects_invalid_payloads(response):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: response)) as http:
        with pytest.raises(ServiceError) as error:
            await PiChat('http://agent', 5, http).reset()
        assert error.value.stage == 'pi'


@pytest.mark.asyncio
async def test_pi_client_reset_sanitizes_errors():
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(500, text='secret'))) as http:
        with pytest.raises(ServiceError) as error:
            await PiChat('http://agent', 5, http).reset()
        assert error.value.stage == 'pi'
        assert 'secret' not in str(error.value)

    def timeout(request):
        raise httpx.ReadTimeout('secret timeout', request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(timeout)) as http:
        with pytest.raises(ServiceError) as error:
            await PiChat('http://agent', 5, http).reset()
        assert error.value.stage == 'pi'
        assert 'secret' not in str(error.value)
