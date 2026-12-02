"""Unit tests for CLI argument parsing, config errors, HTTP client lifecycle, and signal shutdown."""

from __future__ import annotations

import asyncio
import io
import json
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import httpx
import pytest

from hermes_voice_satellite.cli import main, run_service
from hermes_voice_satellite.config import Settings
from hermes_voice_satellite.satellite import UnsupportedDeviceError


def _valid_env(**overrides: str) -> dict[str, str]:
    env = {
        "SATELLITE_HOST": "192.0.2.20",
        "API_SERVER_KEY": "super-secret-hermes-token",
        "SATELLITE_NOISE_PSK": "super-secret-noise-key",
        "SATELLITE_PASSWORD": "super-secret-password",
    }
    env.update(overrides)
    return env


def test_cli_help_returns_zero(capsys: pytest.CaptureFixture[str]) -> None:
    code = main(["--help"])
    captured = capsys.readouterr()
    assert code == 0
    assert "--config" in captured.out
    assert "hermes-voice-satellite" in captured.out


def test_cli_module_entrypoint_help() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "hermes_voice_satellite", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    assert "--config" in result.stdout


def test_cli_invalid_config_exits_nonzero_without_traceback_or_secrets(tmp_path: Path) -> None:
    bad_toml = tmp_path / "bad.toml"
    bad_toml.write_text('[hermes]\napi_key = "leaked-toml-secret"\n', encoding="utf-8")

    err = io.StringIO()
    code = main(
        ["--config", str(bad_toml)],
        environ=_valid_env(),
        stderr=err,
    )
    output = err.getvalue()
    assert code == 2
    assert "Configuration error:" in output
    assert "Traceback" not in output
    assert "leaked-toml-secret" not in output
    assert "super-secret-hermes-token" not in output
    assert "super-secret-noise-key" not in output
    assert "super-secret-password" not in output


def test_cli_missing_required_env_exits_nonzero_cleanly() -> None:
    err = io.StringIO()
    code = main([], environ={}, stderr=err)
    output = err.getvalue()
    assert code == 2
    assert "Configuration error:" in output
    assert "Traceback" not in output


def test_cli_loads_toml_and_env_precedence(tmp_path: Path) -> None:
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        '[satellite]\nhost = "192.0.2.99"\nport = 6055\n'
        '[hermes]\nbase_url = "http://172.16.0.50:8642/v1"\nmodel = "custom-model"\n'
        '[service]\noutput_sample_rate = 22050\n',
        encoding="utf-8",
    )
    seen: list[Settings] = []

    def _runner(settings: Settings) -> None:
        seen.append(settings)

    env = {"API_SERVER_KEY": "env-only-key", "SATELLITE_PORT": "6060"}
    err = io.StringIO()
    code = main(["--config", str(cfg)], environ=env, stderr=err, runner=_runner)

    assert code == 0
    assert len(seen) == 1
    assert seen[0].satellite_host == "192.0.2.99"
    assert seen[0].satellite_port == 6060  # env overrides TOML
    assert seen[0].hermes_base_url == "http://172.16.0.50:8642/v1"
    assert seen[0].hermes_model == "custom-model"
    assert seen[0].output_sample_rate == 22050


def test_cli_unsupported_device_error_exits_nonzero_without_traceback() -> None:
    err = io.StringIO()

    def _runner(_settings: Settings) -> None:
        raise UnsupportedDeviceError(
            "Missing SPEAKER capability",
            missing_features=("SPEAKER",),
        )

    code = main([], environ=_valid_env(), stderr=err, runner=_runner)
    output = err.getvalue()
    assert code == 1
    assert "Compatibility error:" in output
    assert "SPEAKER" in output
    assert "Traceback" not in output


def test_cli_unexpected_exception_sanitized_no_secret_or_raw_message() -> None:
    err = io.StringIO()

    def _runner(_settings: Settings) -> None:
        raise RuntimeError("sensitive internal detail super-secret-hermes-token")

    code = main([], environ=_valid_env(), stderr=err, runner=_runner)
    output = err.getvalue()
    assert code == 1
    assert "Traceback" not in output
    assert "sensitive internal detail" not in output
    assert "super-secret-hermes-token" not in output
    assert "Fatal error: RuntimeError" in output
    json_lines = [line for line in output.splitlines() if line.startswith("{")]
    assert len(json_lines) == 1
    parsed = json.loads(json_lines[0])
    assert parsed["event"] == "service_fatal_error"
    assert parsed["error_type"] == "RuntimeError"


async def test_run_service_closes_http_client_on_normal_error_and_cancel() -> None:
    settings = Settings(satellite_host="192.0.2.10", hermes_api_key="test-key")

    # 1. Normal stop
    client1 = create_autospec(httpx.AsyncClient, instance=True, spec_set=True)

    class NormalService:
        async def run(self, stop_event: asyncio.Event) -> None:
            stop_event.set()

    await run_service(
        settings,
        http_client_factory=lambda _s: client1,
        service_factory=lambda _s, _p: NormalService(),
        install_signals=False,
    )
    client1.aclose.assert_awaited_once()

    # 2. Failure inside service.run
    client2 = create_autospec(httpx.AsyncClient, instance=True, spec_set=True)

    class FailingService:
        async def run(self, stop_event: asyncio.Event) -> None:
            raise UnsupportedDeviceError("missing SPEAKER", missing_features=("SPEAKER",))

    with pytest.raises(UnsupportedDeviceError):
        await run_service(
            settings,
            http_client_factory=lambda _s: client2,
            service_factory=lambda _s, _p: FailingService(),
            install_signals=False,
        )
    client2.aclose.assert_awaited_once()

    # 3. Task cancellation
    client3 = create_autospec(httpx.AsyncClient, instance=True, spec_set=True)
    started = asyncio.Event()

    class HangingService:
        async def run(self, stop_event: asyncio.Event) -> None:
            started.set()
            await stop_event.wait()

    task = asyncio.create_task(
        run_service(
            settings,
            http_client_factory=lambda _s: client3,
            service_factory=lambda _s, _p: HangingService(),
            install_signals=False,
        )
    )
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    client3.aclose.assert_awaited_once()


async def test_run_service_signal_shutdown_sets_stop_event_and_cleans_handlers() -> None:
    settings = Settings(satellite_host="192.0.2.10", hermes_api_key="test-key")
    client = create_autospec(httpx.AsyncClient, instance=True, spec_set=True)
    loop = asyncio.get_running_loop()

    registered: dict[signal.Signals, Any] = {}
    removed: list[signal.Signals] = []
    orig_add = loop.add_signal_handler
    orig_remove = loop.remove_signal_handler

    def _fake_add(sig: signal.Signals, callback: Any, *args: Any) -> None:
        registered[sig] = (callback, args)

    def _fake_remove(sig: signal.Signals) -> bool:
        removed.append(sig)
        return True

    started = asyncio.Event()
    stopped_cleanly = asyncio.Event()

    class WaitingService:
        async def run(self, stop_event: asyncio.Event) -> None:
            started.set()
            await stop_event.wait()
            stopped_cleanly.set()

    loop.add_signal_handler = _fake_add  # type: ignore[method-assign]
    loop.remove_signal_handler = _fake_remove  # type: ignore[method-assign]
    try:
        task = asyncio.create_task(
            run_service(
                settings,
                http_client_factory=lambda _s: client,
                service_factory=lambda _s, _p: WaitingService(),
                install_signals=True,
            )
        )
        await started.wait()
        assert signal.SIGINT in registered
        assert signal.SIGTERM in registered

        # Simulate SIGTERM delivery
        cb, args = registered[signal.SIGTERM]
        cb(*args)
        await asyncio.wait_for(task, timeout=1.0)
    finally:
        loop.add_signal_handler = orig_add  # type: ignore[method-assign]
        loop.remove_signal_handler = orig_remove  # type: ignore[method-assign]

    assert stopped_cleanly.is_set()
    assert signal.SIGINT in removed
    assert signal.SIGTERM in removed
    client.aclose.assert_awaited_once()
