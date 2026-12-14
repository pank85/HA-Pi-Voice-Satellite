import select
import signal
import time
from unittest.mock import patch

import pytest

from ha_pi_voice_satellite.terminal import TerminalProcess, is_same_origin


def _read_until(terminal: TerminalProcess, needle: bytes, timeout: float = 5.0) -> bytes:
    deadline = time.monotonic() + timeout
    data = b""
    while needle not in data and time.monotonic() < deadline:
        ready, _, _ = select.select([terminal.master_fd], [], [], max(0.0, deadline - time.monotonic()))
        if not ready:
            break
        try:
            data += terminal.read()
        except BlockingIOError:
            continue
    return data


def test_terminal_process_round_trip() -> None:
    with TerminalProcess(["sh", "-c", "printf ready; cat"]) as terminal:
        assert b"ready" in _read_until(terminal, b"ready")
        terminal.resize(120, 30)
        terminal.write(b"hello\n")
        assert b"hello" in _read_until(terminal, b"hello")


def test_terminal_process_rejects_empty_command() -> None:
    with pytest.raises(ValueError):
        TerminalProcess([])


def test_terminal_resize_clamps_to_sane_bounds() -> None:
    with TerminalProcess(["sh", "-c", "sleep 5"]) as terminal:
        terminal.resize(0, 0)
        terminal.resize(10_000, 10_000)


@pytest.mark.parametrize(
    ("origin", "host", "expected"),
    [
        (None, "satellite.local:8080", True),
        ("http://satellite.local:8080", "satellite.local:8080", True),
        ("https://satellite.local", "satellite.local", True),
        ("http://evil.example", "satellite.local:8080", False),
        ("http://satellite.local:8080", None, False),
    ],
)
def test_is_same_origin(origin: str | None, host: str | None, expected: bool) -> None:
    assert is_same_origin(origin, host) is expected


def test_resize_signals_process_group() -> None:
    with TerminalProcess(["sh", "-c", "sleep 5"]) as terminal, patch(
        "ha_pi_voice_satellite.terminal.os.killpg"
    ) as killpg:
        terminal.resize(80, 24)
        killpg.assert_called_once_with(terminal.pid, signal.SIGWINCH)
        killpg.side_effect = ProcessLookupError
        terminal.resize(80, 24)
