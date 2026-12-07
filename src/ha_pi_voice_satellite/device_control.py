"""Short-lived, restricted ESPHome connections for the device options UI."""

import asyncio
import math
import re
from dataclasses import dataclass
from typing import Any

from aioesphomeapi import APIClient, ButtonInfo, NumberInfo, SelectInfo, SwitchInfo


@dataclass
class DeviceControl:
    key: int
    name: str
    kind: str
    value: Any = None
    options: Any = None


class DeviceControlError(Exception):
    """A safe, user-facing device control error."""


_TYPES = {SwitchInfo: "switch", SelectInfo: "select", NumberInfo: "number", ButtonInfo: "button"}
_UNSAFE = re.compile(r"restart|reboot|reset|safe.?mode|\bota(?:\b|update)|firmware.?update|shutdown|erase|wipe", re.I)


def _eligible(entities):
    safe = []
    for entity in entities:
        kind = _TYPES.get(type(entity))
        identity = " ".join(str(getattr(entity, field, "")) for field in ("name", "object_id", "device_class", "icon"))
        if kind and entity.name and entity.object_id and not _UNSAFE.search(identity.replace("_", " ").replace("-", " ")):
            safe.append((entity, kind))
    # The public route identifies entities by key alone; reject ambiguous keys.
    counts = {e.key: sum(other.key == e.key for other, _ in safe) for e, _ in safe}
    return [(e, kind) for e, kind in safe if counts[e.key] == 1]


def _options(entity, kind):
    if kind == "select":
        return list(entity.options)
    if kind == "number":
        return {"min": entity.min_value, "max": entity.max_value, "step": entity.step, "unit": entity.unit_of_measurement}
    return None


async def _operate(settings, key=None, action=None, value=None):
    client = None
    deadline = asyncio.get_running_loop().time() + 8.0
    try:
        async with asyncio.timeout_at(deadline):
            client = APIClient(settings.satellite_host, settings.satellite_port, settings.satellite_password, noise_psk=settings.satellite_noise_psk, client_info="Hermes Voice Satellite UI")
            try:
                async with asyncio.timeout(5):
                    await client.connect(login=True, log_errors=False)
                entities, _ = await client.list_entities_services()
                eligible = _eligible(entities)
                if key is not None:
                    match = next(((e, k) for e, k in eligible if e.key == key and k == action), None)
                    if match is None:
                        raise DeviceControlError("Control is unavailable or invalid.")
                    entity, kind = match
                    device_id = entity.device_id
                    if kind == "switch" and value in ("on", "off", True, False):
                        client.switch_command(key, value in ("on", True), device_id=device_id)
                    elif kind == "select" and isinstance(value, str) and value in entity.options:
                        client.select_command(key, value, device_id=device_id)
                    elif kind == "number":
                        try:
                            number = float(value)
                        except (TypeError, ValueError):
                            raise DeviceControlError("Invalid control value.") from None
                        step = entity.step
                        if not math.isfinite(number) or not entity.min_value <= number <= entity.max_value or (step > 0 and not math.isclose((number - entity.min_value) / step, round((number - entity.min_value) / step), abs_tol=1e-5)):
                            raise DeviceControlError("Invalid control value.")
                        client.number_command(key, number, device_id=device_id)
                    elif kind == "button" and value in (None, ""):
                        client.button_command(key, device_id=device_id)
                    else:
                        raise DeviceControlError("Invalid control value.")
                    return None
                states = {}
                def on_state(state):
                    states[(state.key, state.device_id)] = None if getattr(state, "missing_state", False) else getattr(state, "state", None)
                client.subscribe_states(on_state)
                # ponytail: bounded initial-state window; late states show as unknown until refreshed.
                await asyncio.sleep(0.35)
                return sorted((DeviceControl(e.key, e.name, kind, states.get((e.key, e.device_id)), _options(e, kind)) for e, kind in eligible), key=lambda item: item.name.casefold())
            finally:
                remaining = deadline - asyncio.get_running_loop().time()
                try:
                    if remaining > 0:
                        await asyncio.wait_for(client.disconnect(), timeout=remaining)
                except Exception:
                    pass
                finally:
                    client.force_disconnect()
    except DeviceControlError:
        raise
    except Exception:
        raise DeviceControlError("Cannot connect to the device or authenticate.") from None


async def list_device_controls(settings) -> list[DeviceControl]:
    return await _operate(settings)


async def set_device_control(settings, key, action, value=None):
    await _operate(settings, key, action, value)
