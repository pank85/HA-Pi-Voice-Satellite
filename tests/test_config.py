"""Tests for application configuration loading and validation."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from hermes_voice_satellite import ConfigError, Settings, load_settings


def _base_env() -> dict[str, str]:
    return {
        "SATELLITE_HOST": "192.168.1.50",
        "API_SERVER_KEY": "super-secret-api-key-123",
    }


def test_defaults_with_required_env() -> None:
    settings = load_settings(environ=_base_env())
    assert isinstance(settings, Settings)
    assert settings.satellite_host == "192.168.1.50"
    assert settings.satellite_port == 6053
    assert settings.satellite_noise_psk is None
    assert settings.satellite_password is None
    assert settings.stt_uri == "tcp://172.16.0.50:10300"
    assert settings.hermes_base_url == "http://127.0.0.1:8642/v1"
    assert settings.hermes_model == "hermes-agent"
    assert settings.hermes_api_key == "super-secret-api-key-123"
    assert settings.tts_uri == "tcp://172.16.0.50:10200"
    assert settings.tts_voice == "el_GR-rapunzelina-medium"
    assert settings.request_timeout == 60.0
    assert settings.max_capture_seconds == 30.0
    assert settings.silence_seconds == 0.8
    assert settings.speech_threshold == 500
    assert settings.output_sample_rate == 16000
    assert settings.reconnect_initial == 1.0
    assert settings.reconnect_max == 30.0
    assert settings.log_level == "INFO"


def test_settings_is_frozen() -> None:
    settings = load_settings(environ=_base_env())
    with pytest.raises(FrozenInstanceError):
        settings.satellite_port = 6054  # type: ignore[misc]


def test_env_overrides_toml(tmp_path: Path) -> None:
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        """
[satellite]
host = "10.0.0.10"
port = 6054

[stt]
uri = "tcp://10.0.0.20:10300"

[hermes]
base_url = "http://10.0.0.30:8642/v1"
model = "toml-model"

[tts]
uri = "tcp://10.0.0.20:10200"
voice = "en_US-lessac-medium"

[service]
request_timeout = 45.0
log_level = "warning"
""",
        encoding="utf-8",
    )
    env = {
        "SATELLITE_HOST": "10.0.0.99",
        "HERMES_MODEL": "env-model",
        "API_SERVER_KEY": "env-secret-key",
        "SATELLITE_NOISE_PSK": "env-psk-secret",
        "SATELLITE_PASSWORD": "env-password-secret",
        "LOG_LEVEL": "debug",
    }
    settings = load_settings(config_path=str(cfg), environ=env)
    assert settings.satellite_host == "10.0.0.99"
    assert settings.satellite_port == 6054
    assert settings.stt_uri == "tcp://10.0.0.20:10300"
    assert settings.hermes_base_url == "http://10.0.0.30:8642/v1"
    assert settings.hermes_model == "env-model"
    assert settings.tts_voice == "en_US-lessac-medium"
    assert settings.request_timeout == 45.0
    assert settings.log_level == "DEBUG"
    assert settings.satellite_noise_psk == "env-psk-secret"
    assert settings.satellite_password == "env-password-secret"


@pytest.mark.parametrize("missing_key", ["SATELLITE_HOST", "API_SERVER_KEY"])
def test_missing_required_values(missing_key: str) -> None:
    env = _base_env()
    del env[missing_key]
    with pytest.raises(ConfigError):
        load_settings(environ=env)


@pytest.mark.parametrize(
    "toml_body",
    [
        '[satellite]\nhost = "10.0.0.1"\nnoise_psk = "leaked-psk"\n',
        '[satellite]\nhost = "10.0.0.1"\npassword = "leaked-password"\n',
        '[hermes]\napi_key = "leaked-api-key"\n',
    ],
)
def test_secret_rejected_in_toml_without_leaking_value(tmp_path: Path, toml_body: str) -> None:
    cfg = tmp_path / "secret.toml"
    cfg.write_text(toml_body, encoding="utf-8")
    with pytest.raises(ConfigError) as exc_info:
        load_settings(config_path=str(cfg), environ=_base_env())
    msg = str(exc_info.value)
    assert "leaked-" not in msg


@pytest.mark.parametrize(
    "toml_body",
    [
        '[unknown_section]\nfoo = "bar"\n',
        '[satellite]\nhost = "10.0.0.1"\nunknown_key = 123\n',
        '[service]\nextra = true\n',
    ],
)
def test_unknown_toml_keys_rejected(tmp_path: Path, toml_body: str) -> None:
    cfg = tmp_path / "unknown.toml"
    cfg.write_text(toml_body, encoding="utf-8")
    with pytest.raises(ConfigError):
        load_settings(config_path=str(cfg), environ=_base_env())


@pytest.mark.parametrize(
    ("env_key", "bad_value"),
    [
        ("STT_URI", "http://127.0.0.1:10300"),
        ("STT_URI", "tcp://127.0.0.1"),
        ("STT_URI", "tcp://user:pass@127.0.0.1:10300"),
        ("TTS_URI", "ws://127.0.0.1:10200"),
        ("HERMES_BASE_URL", "tcp://127.0.0.1:8642/v1"),
        ("HERMES_BASE_URL", "https://user:secret@127.0.0.1:8642/v1"),
        ("SATELLITE_PORT", "0"),
        ("SATELLITE_PORT", "70000"),
        ("SATELLITE_PORT", "not-an-int"),
        ("REQUEST_TIMEOUT", "0"),
        ("REQUEST_TIMEOUT", "-5"),
        ("REQUEST_TIMEOUT", "nan"),
        ("REQUEST_TIMEOUT", "inf"),
        ("SPEECH_THRESHOLD", "0"),
        ("SPEECH_THRESHOLD", "32768"),
        ("OUTPUT_SAMPLE_RATE", "12345"),
        ("LOG_LEVEL", "TRACE"),
    ],
)
def test_invalid_env_values_rejected(env_key: str, bad_value: str) -> None:
    env = _base_env()
    env[env_key] = bad_value
    with pytest.raises(ConfigError) as exc_info:
        load_settings(environ=env)
    assert "super-secret-api-key-123" not in str(exc_info.value)


def test_conflicting_reconnect_bounds_rejected() -> None:
    env = _base_env()
    env["RECONNECT_INITIAL"] = "15"
    env["RECONNECT_MAX"] = "10"
    with pytest.raises(ConfigError):
        load_settings(environ=env)


def test_no_secrets_in_repr() -> None:
    env = _base_env()
    env["SATELLITE_NOISE_PSK"] = "psk-secret-xyz"
    env["SATELLITE_PASSWORD"] = "pw-secret-xyz"
    settings = load_settings(environ=env)
    rendered = repr(settings)
    assert "super-secret-api-key-123" not in rendered
    assert "psk-secret-xyz" not in rendered
    assert "pw-secret-xyz" not in rendered
