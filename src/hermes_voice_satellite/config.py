"""Application configuration loading and validation."""

from __future__ import annotations

import math
import os
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

SUPPORTED_SAMPLE_RATES = frozenset({8000, 16000, 22050, 24000, 44100, 48000})
SUPPORTED_LOG_LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"})

_TOML_SECTIONS: dict[str, frozenset[str]] = {
    "satellite": frozenset({"host", "port"}),
    "stt": frozenset({"uri"}),
    "hermes": frozenset({"base_url", "model"}),
    "tts": frozenset({"uri", "voice"}),
    "service": frozenset(
        {
            "request_timeout",
            "max_capture_seconds",
            "silence_seconds",
            "speech_threshold",
            "output_sample_rate",
            "reconnect_initial",
            "reconnect_max",
            "log_level",
        }
    ),
}

_TOML_SECRET_KEYS: dict[tuple[str, str], str] = {
    ("satellite", "noise_psk"): "SATELLITE_NOISE_PSK",
    ("satellite", "password"): "SATELLITE_PASSWORD",
    ("hermes", "api_key"): "API_SERVER_KEY",
}


class ConfigError(ValueError):
    """Sanitized configuration error without secret values."""


@dataclass(frozen=True, slots=True)
class Settings:
    """Validated runtime settings for Hermes Voice Satellite."""

    satellite_host: str
    hermes_api_key: str = field(repr=False)
    satellite_port: int = 6053
    satellite_noise_psk: str | None = field(default=None, repr=False)
    satellite_password: str | None = field(default=None, repr=False)
    stt_uri: str = "tcp://172.16.0.50:10300"
    hermes_base_url: str = "http://127.0.0.1:8642/v1"
    hermes_model: str = "hermes-agent"
    tts_uri: str = "tcp://172.16.0.50:10200"
    tts_voice: str = "el_GR-rapunzelina-medium"
    request_timeout: float = 60.0
    max_capture_seconds: float = 30.0
    silence_seconds: float = 0.8
    speech_threshold: int = 500
    output_sample_rate: int = 16000
    reconnect_initial: float = 1.0
    reconnect_max: float = 30.0
    log_level: str = "INFO"


def _parse_int(value: Any, name: str, *, min_value: int | None = None, max_value: int | None = None) -> int:
    if isinstance(value, bool):
        raise ConfigError(f"{name} must be an integer, not a boolean")
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise ConfigError(f"{name} must be an integer")
        try:
            parsed = int(stripped)
        except ValueError as exc:
            raise ConfigError(f"{name} must be an integer") from exc
    else:
        raise ConfigError(f"{name} must be an integer")

    if min_value is not None and parsed < min_value:
        raise ConfigError(f"{name} must be >= {min_value}")
    if max_value is not None and parsed > max_value:
        raise ConfigError(f"{name} must be <= {max_value}")
    return parsed


def _parse_positive_float(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise ConfigError(f"{name} must be a number, not a boolean")
    if isinstance(value, (int, float)):
        parsed = float(value)
    elif isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise ConfigError(f"{name} must be a finite positive number")
        try:
            parsed = float(stripped)
        except ValueError as exc:
            raise ConfigError(f"{name} must be a finite positive number") from exc
    else:
        raise ConfigError(f"{name} must be a finite positive number")

    if not math.isfinite(parsed) or parsed <= 0.0:
        raise ConfigError(f"{name} must be a finite positive number")
    return parsed


def _parse_non_empty_str(value: Any, name: str) -> str:
    if not isinstance(value, str):
        raise ConfigError(f"{name} must be a string")
    stripped = value.strip()
    if not stripped:
        raise ConfigError(f"{name} must not be empty")
    return stripped


def _validate_uri(value: Any, name: str, *, allowed_schemes: frozenset[str], require_port: bool) -> str:
    uri = _parse_non_empty_str(value, name)
    try:
        parsed = urlparse(uri)
    except ValueError as exc:
        raise ConfigError(f"{name} is not a valid URI") from exc

    if parsed.scheme not in allowed_schemes:
        schemes = "/".join(sorted(allowed_schemes))
        raise ConfigError(f"{name} must use {schemes} scheme")
    if parsed.username is not None or parsed.password is not None:
        raise ConfigError(f"{name} must not contain embedded credentials")
    if not parsed.hostname:
        raise ConfigError(f"{name} must include a valid host")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ConfigError(f"{name} must include a valid port") from exc
    if require_port and port is None:
        raise ConfigError(f"{name} must include an explicit port")
    if port is not None and not (1 <= port <= 65535):
        raise ConfigError(f"{name} port must be between 1 and 65535")
    return uri


def _load_toml(config_path: str | None) -> dict[str, dict[str, Any]]:
    if config_path is None:
        return {}
    path = Path(config_path)
    try:
        raw_bytes = path.read_bytes()
    except OSError as exc:
        raise ConfigError(f"Unable to read config file: {config_path}") from exc
    try:
        data = tomllib.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"Invalid TOML in config file: {config_path}") from exc

    if not isinstance(data, dict):
        raise ConfigError("TOML root must be a table")

    validated: dict[str, dict[str, Any]] = {}
    for section, table in data.items():
        if section not in _TOML_SECTIONS:
            raise ConfigError(f"Unknown TOML section: {section}")
        if not isinstance(table, dict):
            raise ConfigError(f"TOML section [{section}] must be a table")
        allowed_keys = _TOML_SECTIONS[section]
        section_values: dict[str, Any] = {}
        for key, val in table.items():
            env_name = _TOML_SECRET_KEYS.get((section, key))
            if env_name is not None:
                raise ConfigError(
                    f"Secret key '{section}.{key}' is not allowed in TOML; set {env_name} in environment"
                )
            if key not in allowed_keys:
                raise ConfigError(f"Unknown TOML key: {section}.{key}")
            section_values[key] = val
        validated[section] = section_values
    return validated


def load_settings(
    config_path: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> Settings:
    """Load and validate settings from defaults, optional TOML file, and environment."""
    env = os.environ if environ is None else environ
    toml_data = _load_toml(config_path)

    def _pick(section: str, key: str, env_name: str, default: Any = None) -> Any:
        if env_name in env:
            return env[env_name]
        if section in toml_data and key in toml_data[section]:
            return toml_data[section][key]
        return default

    raw_host = _pick("satellite", "host", "SATELLITE_HOST")
    if raw_host is None:
        raise ConfigError("SATELLITE_HOST (or [satellite].host) is required")
    satellite_host = _parse_non_empty_str(raw_host, "satellite_host")

    raw_api_key = env.get("API_SERVER_KEY")
    if raw_api_key is None or not raw_api_key.strip():
        raise ConfigError("API_SERVER_KEY environment variable is required")
    hermes_api_key = raw_api_key.strip()

    raw_psk = env.get("SATELLITE_NOISE_PSK")
    satellite_noise_psk = raw_psk.strip() if raw_psk and raw_psk.strip() else None

    raw_password = env.get("SATELLITE_PASSWORD")
    satellite_password = raw_password.strip() if raw_password and raw_password.strip() else None

    satellite_port = _parse_int(
        _pick("satellite", "port", "SATELLITE_PORT", 6053),
        "satellite_port",
        min_value=1,
        max_value=65535,
    )
    stt_uri = _validate_uri(
        _pick("stt", "uri", "STT_URI", "tcp://172.16.0.50:10300"),
        "stt_uri",
        allowed_schemes=frozenset({"tcp"}),
        require_port=True,
    )
    hermes_base_url = _validate_uri(
        _pick("hermes", "base_url", "HERMES_BASE_URL", "http://127.0.0.1:8642/v1"),
        "hermes_base_url",
        allowed_schemes=frozenset({"http", "https"}),
        require_port=False,
    )
    hermes_model = _parse_non_empty_str(
        _pick("hermes", "model", "HERMES_MODEL", "hermes-agent"),
        "hermes_model",
    )
    tts_uri = _validate_uri(
        _pick("tts", "uri", "TTS_URI", "tcp://172.16.0.50:10200"),
        "tts_uri",
        allowed_schemes=frozenset({"tcp"}),
        require_port=True,
    )
    tts_voice = _parse_non_empty_str(
        _pick("tts", "voice", "TTS_VOICE", "el_GR-rapunzelina-medium"),
        "tts_voice",
    )
    request_timeout = _parse_positive_float(
        _pick("service", "request_timeout", "REQUEST_TIMEOUT", 60.0),
        "request_timeout",
    )
    max_capture_seconds = _parse_positive_float(
        _pick("service", "max_capture_seconds", "MAX_CAPTURE_SECONDS", 30.0),
        "max_capture_seconds",
    )
    silence_seconds = _parse_positive_float(
        _pick("service", "silence_seconds", "SILENCE_SECONDS", 0.8),
        "silence_seconds",
    )
    speech_threshold = _parse_int(
        _pick("service", "speech_threshold", "SPEECH_THRESHOLD", 500),
        "speech_threshold",
        min_value=1,
        max_value=32767,
    )
    output_sample_rate = _parse_int(
        _pick("service", "output_sample_rate", "OUTPUT_SAMPLE_RATE", 16000),
        "output_sample_rate",
        min_value=1,
    )
    if output_sample_rate not in SUPPORTED_SAMPLE_RATES:
        supported = ", ".join(str(r) for r in sorted(SUPPORTED_SAMPLE_RATES))
        raise ConfigError(f"output_sample_rate must be one of: {supported}")

    reconnect_initial = _parse_positive_float(
        _pick("service", "reconnect_initial", "RECONNECT_INITIAL", 1.0),
        "reconnect_initial",
    )
    reconnect_max = _parse_positive_float(
        _pick("service", "reconnect_max", "RECONNECT_MAX", 30.0),
        "reconnect_max",
    )
    if reconnect_max < reconnect_initial:
        raise ConfigError("reconnect_max must be >= reconnect_initial")

    log_level = _parse_non_empty_str(
        _pick("service", "log_level", "LOG_LEVEL", "INFO"),
        "log_level",
    ).upper()
    if log_level not in SUPPORTED_LOG_LEVELS:
        raise ConfigError("log_level must be one of: DEBUG, INFO, WARNING, ERROR, CRITICAL")

    return Settings(
        satellite_host=satellite_host,
        satellite_port=satellite_port,
        satellite_noise_psk=satellite_noise_psk,
        satellite_password=satellite_password,
        stt_uri=stt_uri,
        hermes_base_url=hermes_base_url,
        hermes_model=hermes_model,
        hermes_api_key=hermes_api_key,
        tts_uri=tts_uri,
        tts_voice=tts_voice,
        request_timeout=request_timeout,
        max_capture_seconds=max_capture_seconds,
        silence_seconds=silence_seconds,
        speech_threshold=speech_threshold,
        output_sample_rate=output_sample_rate,
        reconnect_initial=reconnect_initial,
        reconnect_max=reconnect_max,
        log_level=log_level,
    )
