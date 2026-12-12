"""Tests for application configuration loading and validation."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from ha_pi_voice_satellite import ConfigError, Settings, load_settings


def _base_env() -> dict[str, str]:
    return {
        "SATELLITE_HOST": "192.168.1.50",
    }


def test_defaults_with_required_env() -> None:
    settings = load_settings(environ=_base_env())
    assert isinstance(settings, Settings)
    assert settings.satellite_host == "192.168.1.50"
    assert settings.satellite_port == 6053
    assert settings.satellite_noise_psk is None
    assert settings.satellite_password is None
    assert settings.stt_uri == "tcp://127.0.0.1:10300"
    assert settings.pi_agent_url == "http://127.0.0.1:8091"
    assert settings.reply_language == "el"
    assert settings.system_prompt is None
    assert settings.tts_uri == "tcp://127.0.0.1:10200"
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


def test_pi_agent_url_parsed_and_validated() -> None:
    env = {**_base_env(), "PI_AGENT_URL": "http://agent:8091"}
    assert load_settings(environ=env).pi_agent_url == "http://agent:8091"
    assert load_settings(environ=_base_env()).pi_agent_url == "http://127.0.0.1:8091"
    for bad in ("file:///tmp/agent", "http://user:secret@agent:8091", "http://agent:8091?x=1"):
        with pytest.raises(ConfigError):
            load_settings(environ={**_base_env(), "PI_AGENT_URL": bad})


def test_env_overrides_toml(tmp_path: Path) -> None:
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        """
[satellite]
host = "10.0.0.10"
port = 6054

[stt]
uri = "tcp://10.0.0.20:10300"

[pi]
agent_url = "http://10.0.0.30:8091"
reply_language = "en"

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
        "PI_REPLY_LANGUAGE": "de",
        "SATELLITE_NOISE_PSK": "env-psk-secret",
        "SATELLITE_PASSWORD": "env-password-secret",
        "LOG_LEVEL": "debug",
    }
    settings = load_settings(config_path=str(cfg), environ=env)
    assert settings.satellite_host == "10.0.0.99"
    assert settings.satellite_port == 6054
    assert settings.stt_uri == "tcp://10.0.0.20:10300"
    assert settings.pi_agent_url == "http://10.0.0.30:8091"
    assert settings.reply_language == "de"
    assert settings.tts_voice == "en_US-lessac-medium"
    assert settings.request_timeout == 45.0
    assert settings.log_level == "DEBUG"
    assert settings.satellite_noise_psk == "env-psk-secret"
    assert settings.satellite_password == "env-password-secret"


@pytest.mark.parametrize("missing_key", ["SATELLITE_HOST"])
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
        '[pi]\napi_key = "leaked-api-key"\n',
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
        ("STT_URI", "ftp://127.0.0.1:10300"),
        ("STT_URI", "tcp://127.0.0.1"),
        ("STT_URI", "tcp://user:pass@127.0.0.1:10300"),
        ("TTS_URI", "ws://127.0.0.1:10200"),
        ("PI_AGENT_URL", "tcp://127.0.0.1:8091"),
        ("PI_AGENT_URL", "https://user:secret@127.0.0.1:8091"),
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
    assert "secret" not in str(exc_info.value)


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
    assert "psk-secret-xyz" not in rendered
    assert "pw-secret-xyz" not in rendered


def test_stt_and_tts_extended_settings_defaults_and_overrides(tmp_path: Path) -> None:
    defaults = load_settings(environ=_base_env())
    assert defaults.stt_model == "small"
    assert defaults.stt_language == "el"
    assert defaults.tts_length_scale == 1.15

    cfg = tmp_path / "extended.toml"
    cfg.write_text(
        '[satellite]\nhost = "192.0.2.10"\n'
        '[stt]\nmodel = "medium"\nlanguage = "en"\n'
        '[tts]\nlength_scale = 0.95\n',
        encoding="utf-8",
    )
    from_toml = load_settings(config_path=str(cfg), environ={})
    assert from_toml.stt_model == "medium"
    assert from_toml.stt_language == "en"
    assert from_toml.tts_length_scale == 0.95

    from_env = load_settings(
        config_path=str(cfg),
        environ={
            "STT_MODEL": "tiny",
            "STT_LANGUAGE": "de",
            "TTS_LENGTH_SCALE": "1.35",
        },
    )
    assert from_env.stt_model == "tiny"
    assert from_env.stt_language == "de"
    assert from_env.tts_length_scale == 1.35


@pytest.mark.parametrize(
    ("env_key", "bad_value"),
    [
        ("STT_MODEL", "   "),
        ("STT_LANGUAGE", ""),
        ("TTS_LENGTH_SCALE", "0"),
        ("TTS_LENGTH_SCALE", "-1.2"),
        ("TTS_LENGTH_SCALE", "not-a-float"),
    ],
)
def test_invalid_extended_settings_rejected(env_key: str, bad_value: str) -> None:
    env = _base_env()
    env[env_key] = bad_value
    with pytest.raises(ConfigError):
        load_settings(environ=env)


def test_stt_languages_parse_normalize_and_round_trip(tmp_path: Path) -> None:
    from ha_pi_voice_satellite.config import serialize_settings_toml

    defaults = load_settings(environ=_base_env())
    assert defaults.stt_languages == ()

    cfg = tmp_path / "languages.toml"
    cfg.write_text(
        '[satellite]\nhost = "192.0.2.10"\n'
        '[stt]\nlanguages = ["EL", "en", "el"]\n',
        encoding="utf-8",
    )
    from_toml = load_settings(config_path=str(cfg), environ={})
    assert from_toml.stt_languages == ("el", "en")

    from_env = load_settings(config_path=str(cfg), environ={"STT_LANGUAGES": "el, EN_gb"})
    assert from_env.stt_languages == ("el", "en-gb")

    out = tmp_path / "round.toml"
    out.write_text(serialize_settings_toml(from_toml), encoding="utf-8")
    assert load_settings(config_path=str(out), environ={}).stt_languages == ("el", "en")


@pytest.mark.parametrize("value", ["e", "english", "el, 12", "el, en, !!"])
def test_invalid_stt_languages_rejected(value: str) -> None:
    env = _base_env()
    env["STT_LANGUAGES"] = value
    with pytest.raises(ConfigError):
        load_settings(environ=env)


def test_write_settings_toml_round_trip(tmp_path: Path) -> None:
    from ha_pi_voice_satellite.config import load_toml_values, write_settings_toml

    cfg = tmp_path / "satellite.toml"
    written = write_settings_toml(
        cfg,
        {
            "satellite": {"host": "192.0.2.42", "port": 6054},
            "stt": {"uri": "tcp://192.0.2.20:10300", "model": "base", "language": "en"},
            "pi": {"agent_url": "http://192.0.2.30:8091", "reply_language": "en"},
            "tts": {
                "uri": "tcp://192.0.2.20:10200",
                "voice": "en_US-lessac-medium",
                "length_scale": 1.25,
            },
            "service": {
                "request_timeout": 45.0,
                "max_capture_seconds": 25.0,
                "silence_seconds": 1.1,
                "speech_threshold": 650,
                "output_sample_rate": 48000,
                "reconnect_initial": 2.0,
                "reconnect_max": 60.0,
                "log_level": "debug",
            },
        },
    )
    reloaded = load_settings(config_path=str(cfg), environ={})
    assert reloaded.satellite_host == written.satellite_host == "192.0.2.42"
    assert reloaded.satellite_port == 6054
    assert reloaded.stt_uri == "tcp://192.0.2.20:10300"
    assert reloaded.stt_model == "base"
    assert reloaded.stt_language == "en"
    assert reloaded.pi_agent_url == "http://192.0.2.30:8091"
    assert reloaded.reply_language == "en"
    assert reloaded.tts_uri == "tcp://192.0.2.20:10200"
    assert reloaded.tts_voice == "en_US-lessac-medium"
    assert reloaded.tts_length_scale == 1.25
    assert reloaded.request_timeout == 45.0
    assert reloaded.max_capture_seconds == 25.0
    assert reloaded.silence_seconds == 1.1
    assert reloaded.speech_threshold == 650
    assert reloaded.output_sample_rate == 48000
    assert reloaded.reconnect_initial == 2.0
    assert reloaded.reconnect_max == 60.0
    assert reloaded.log_level == "DEBUG"

    loaded_dict = load_toml_values(cfg)
    assert loaded_dict["stt"]["model"] == "base"
    assert loaded_dict["tts"]["length_scale"] == 1.25
    raw_text = cfg.read_text(encoding="utf-8")
    assert "api_key =" not in raw_text
    assert "noise_psk =" not in raw_text


def test_write_settings_toml_rejects_secrets_without_writing(tmp_path: Path) -> None:
    from ha_pi_voice_satellite.config import write_settings_toml

    cfg = tmp_path / "satellite.toml"
    with pytest.raises(ConfigError) as exc_info:
        write_settings_toml(
            cfg,
            {
                "satellite": {"host": "192.0.2.10", "noise_psk": "secret-psk-leaked"},
                "pi": {"api_key": "secret-api-leaked"},
            },
        )
    assert "secret-psk-leaked" not in str(exc_info.value)
    assert "secret-api-leaked" not in str(exc_info.value)
    assert not cfg.exists()


def test_write_env_secrets_mode_0600_and_preservation(tmp_path: Path) -> None:
    import stat

    from ha_pi_voice_satellite.config import read_secret_status, write_env_secrets

    env_file = tmp_path / ".env"
    env_file.write_text("# existing comment\nUNRELATED_VAR=keep-me\n", encoding="utf-8")

    assert read_secret_status(env_file) == {
        "LLM_API_KEY": False,
        "SATELLITE_NOISE_PSK": False,
        "STT_API_KEY": False,
        "TTS_API_KEY": False,
        "HASS_TOKEN": False,
    }

    write_env_secrets(
        env_file,
        {
            "SATELLITE_NOISE_PSK": "base64+psk/value==",
        },
    )
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    assert read_secret_status(env_file) == {
        "LLM_API_KEY": False,
        "SATELLITE_NOISE_PSK": True,
        "STT_API_KEY": False,
        "TTS_API_KEY": False,
        "HASS_TOKEN": False,
    }

    # Updating one secret while leaving the other blank keeps the other intact.
    write_env_secrets(
        env_file,
        {
            "STT_API_KEY": "sk-secret-value-2",
            "SATELLITE_NOISE_PSK": "",
        },
    )
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    content = env_file.read_text(encoding="utf-8")
    assert "# existing comment" in content
    assert "UNRELATED_VAR=keep-me" in content
    assert "STT_API_KEY=sk-secret-value-2" in content
    assert "SATELLITE_NOISE_PSK=base64+psk/value==" in content

    # Control characters are rejected without echoing the secret value.
    with pytest.raises(ConfigError) as exc_info:
        write_env_secrets(env_file, {"STT_API_KEY": "bad-secret\nINJECTED=1"})
    assert "bad-secret" not in str(exc_info.value)


def test_speech_api_keys_are_separate_and_hidden() -> None:
    settings = load_settings(environ={**_base_env(), "STT_API_KEY": "stt-secret", "TTS_API_KEY": "tts-secret"})
    assert settings.stt_api_key == "stt-secret"
    assert settings.tts_api_key == "tts-secret"
    assert "stt-secret" not in repr(settings)
    assert "tts-secret" not in repr(settings)


def test_ha_only_requires_token() -> None:
    with pytest.raises(ConfigError, match="HASS_TOKEN"):
        load_settings(environ={"SATELLITE_HOST": "satellite", "HASS_ONLY": "true"})
    settings = load_settings(environ={"SATELLITE_HOST": "satellite", "HASS_ONLY": "true", "HASS_TOKEN": "token"})
    assert settings.ha_only


def test_ha_keywords_and_system_prompt_round_trip(tmp_path: Path) -> None:
    from ha_pi_voice_satellite.config import write_settings_toml

    cfg = tmp_path / "ha.toml"
    write_settings_toml(
        cfg,
        {
            "satellite": {"host": "192.0.2.1"},
            "pi": {"system_prompt": "Μίλα στα {language}."},
            "homeassistant": {"on_words": ["άναψε", "turn on"], "generic_words": "φως, lamp"},
        },
    )
    settings = load_settings(config_path=str(cfg), environ={})
    assert settings.ha_on_words == ("άναψε", "turn on")
    assert settings.ha_generic_words == ("φως", "lamp")
    assert settings.ha_off_words is None
    assert settings.system_prompt == "Μίλα στα {language}."


def test_ha_keywords_and_prompt_default_to_unset() -> None:
    settings = load_settings(environ=_base_env())
    assert settings.ha_on_words is None
    assert settings.ha_generic_words is None
    assert settings.system_prompt is None


@pytest.mark.parametrize("value", [5, ["ok", 3], {"a": 1}])
def test_invalid_keyword_list_rejected(tmp_path: Path, value: object) -> None:
    from ha_pi_voice_satellite.config import write_settings_toml

    cfg = tmp_path / "bad.toml"
    with pytest.raises(ConfigError):
        write_settings_toml(cfg, {"satellite": {"host": "192.0.2.1"}, "homeassistant": {"on_words": value}})
    assert not cfg.exists()


def test_overlong_system_prompt_rejected() -> None:
    with pytest.raises(ConfigError):
        load_settings(environ={**_base_env(), "PI_SYSTEM_PROMPT": "x" * 4001})
    assert load_settings(environ={**_base_env(), "PI_SYSTEM_PROMPT": "  "}).system_prompt is None


def test_env_reader_round_trips_escaped_secrets(tmp_path: Path) -> None:
    from ha_pi_voice_satellite.config import read_env_values, write_env_secrets

    path = tmp_path / ".env"
    secret = 'a\\"$`b'
    write_env_secrets(path, {"HASS_TOKEN": secret})
    assert read_env_values(path)["HASS_TOKEN"] == secret
