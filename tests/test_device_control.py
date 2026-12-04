from types import SimpleNamespace

import pytest
from aioesphomeapi import ButtonInfo, NumberInfo, SelectInfo, SelectState, SwitchInfo, SwitchState

from hermes_voice_satellite import device_control


class FakeClient:
    def __init__(self, *args, **kwargs):
        self.commands = []
        self.disconnected = False
        self.entities = [
            SwitchInfo(key=1, name="Wake word", object_id="wake_word"),
            SelectInfo(key=2, name="Mode", object_id="mode", options=["Low", "High"]),
            NumberInfo(key=3, name="Sensitivity", object_id="sensitivity", min_value=0, max_value=10, step=1),
            ButtonInfo(key=4, name="Identify", object_id="identify"),
            ButtonInfo(key=5, name="Restart", object_id="restart"),
            ButtonInfo(key=6, name="OTAUpdate", object_id="otaUpdate"),
        ]

    async def connect(self, **kwargs):
        pass

    async def disconnect(self):
        self.disconnected = True

    def force_disconnect(self):
        self.disconnected = True

    async def list_entities_services(self):
        return self.entities, []

    def subscribe_states(self, callback):
        callback(SwitchState(key=1, state=True))

    def switch_command(self, *args, **kwargs):
        self.commands.append(("switch", args, kwargs))

    def select_command(self, *args, **kwargs):
        self.commands.append(("select", args, kwargs))

    def number_command(self, *args, **kwargs):
        self.commands.append(("number", args, kwargs))

    def button_command(self, *args, **kwargs):
        self.commands.append(("button", args, kwargs))


@pytest.fixture
def client(monkeypatch):
    instance = FakeClient()
    monkeypatch.setattr(device_control, "APIClient", lambda *a, **k: instance)
    return instance


@pytest.fixture
def settings():
    return SimpleNamespace(satellite_host="localhost", satellite_port=6053, satellite_noise_psk="secret", satellite_password=None)


@pytest.mark.asyncio
async def test_lists_safe_controls_and_current_state(client, settings):
    controls = await device_control.list_device_controls(settings)
    assert [c.name for c in controls] == ["Identify", "Mode", "Sensitivity", "Wake word"]
    assert controls[-1].value is True
    assert client.disconnected


@pytest.mark.asyncio
@pytest.mark.parametrize("key,action,value", [(1, "switch", "on"), (2, "select", "Low"), (3, "number", "3"), (4, "button", None)])
async def test_sends_supported_commands(client, settings, key, action, value):
    await device_control.set_device_control(settings, key, action, value)
    assert client.commands[0][0] == action
    assert client.disconnected


@pytest.mark.asyncio
@pytest.mark.parametrize("key,action,value", [(5, "button", None), (6, "button", None), (1, "button", None), (2, "select", "bad"), (3, "number", "nan"), (3, "number", "11"), (4, "button", "bad")])
async def test_rejects_unsafe_or_invalid_commands(client, settings, key, action, value):
    with pytest.raises(device_control.DeviceControlError):
        await device_control.set_device_control(settings, key, action, value)
    assert not client.commands
    assert client.disconnected


@pytest.mark.asyncio
async def test_wake_word_select_discovery_and_state(client, settings):
    client.entities.append(SelectInfo(key=7, name="Wake word", object_id="wake_word", options=["Okay Nabu", "Hey Jarvis", "Hey Mycroft"]))
    client.subscribe_states = lambda callback: callback(SelectState(key=7, state="Hey Jarvis"))
    controls = await device_control.list_device_controls(settings)
    select = next(control for control in controls if control.key == 7)
    assert select.kind == "select"
    assert select.options == ["Okay Nabu", "Hey Jarvis", "Hey Mycroft"]
    assert select.value == "Hey Jarvis"


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["Okay Nabu", "Hey Jarvis", "Hey Mycroft"])
async def test_wake_word_select_commands(client, settings, value):
    client.entities.append(SelectInfo(key=7, name="Wake word", object_id="wake_word", options=["Okay Nabu", "Hey Jarvis", "Hey Mycroft"]))
    await device_control.set_device_control(settings, 7, "select", value)
    assert client.commands == [("select", (7, value), {"device_id": 0})]


@pytest.mark.asyncio
async def test_wake_word_select_rejects_unadvertised_option(client, settings):
    client.entities.append(SelectInfo(key=7, name="Wake word", object_id="wake_word", options=["Okay Nabu", "Hey Jarvis", "Hey Mycroft"]))
    with pytest.raises(device_control.DeviceControlError):
        await device_control.set_device_control(settings, 7, "select", "hey jarvis")
    assert not client.commands


@pytest.mark.asyncio
async def test_connection_errors_are_sanitized_and_disconnected(client, settings):
    async def fail(**kwargs):
        raise RuntimeError("secret")
    client.connect = fail
    with pytest.raises(device_control.DeviceControlError) as error:
        await device_control.list_device_controls(settings)
    assert "secret" not in str(error.value)
    assert client.disconnected
