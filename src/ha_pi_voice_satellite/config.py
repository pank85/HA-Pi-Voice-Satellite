"""Application configuration loading, validation, and persistence."""

from __future__ import annotations

import json
import math
import os
import re
import tempfile
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .keywords import CLOSE_WORDS, GENERIC_WORDS, OFF_WORDS, ON_WORDS, OPEN_WORDS

SUPPORTED_SAMPLE_RATES = frozenset({8000, 16000, 22050, 24000, 44100, 48000})
SUPPORTED_LOG_LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"})
SECRET_ENV_KEYS = ("LLM_API_KEY", "SATELLITE_NOISE_PSK", "STT_API_KEY", "TTS_API_KEY", "HASS_TOKEN")
# Non-secret agent runtime settings live only in the environment file: the Pi
# container reads them at startup, and docker-compose can override them.
RUNTIME_ENV_KEYS = ("LLM_URL", "LLM_MODEL")
_ALLOWED_SECRET_ENV_KEYS = frozenset({"SATELLITE_NOISE_PSK", "SATELLITE_PASSWORD", "STT_API_KEY", "TTS_API_KEY", "HASS_TOKEN", "TAVILY_API_KEY", "BRAVE_SEARCH_API_KEY", "LLM_API_KEY"})
# The app entrypoints load only secrets into the process environment; Pi
# runtime keys are read by the Pi service directly from the same file.
_ALLOWED_ENV_KEYS = _ALLOWED_SECRET_ENV_KEYS | frozenset(RUNTIME_ENV_KEYS)
_PLAIN_ENV_VALUE_RE = re.compile(r"^[A-Za-z0-9_./:+=-]+$")
_ENV_LINE_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$")

_TOML_SECTIONS: dict[str, frozenset[str]] = {
    "satellite": frozenset({"host", "port"}),
    "stt": frozenset({"uri", "model", "language", "languages"}),
    "pi": frozenset({"agent_url", "reply_language", "system_prompt"}),
    "tts": frozenset({"uri", "voice", "model", "length_scale"}),
    "homeassistant": frozenset({"url", "only", "on_words", "off_words", "open_words", "close_words", "generic_words"}),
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
    ("stt", "api_key"): "STT_API_KEY",
    ("tts", "api_key"): "TTS_API_KEY",
}


class ConfigError(ValueError):
    """Sanitized configuration error without secret values."""


@dataclass(frozen=True, slots=True)
class Settings:
    """Validated runtime settings for HA Pi Voice Satellite."""

    satellite_host: str
    satellite_port: int = 6053
    satellite_noise_psk: str | None = field(default=None, repr=False)
    satellite_password: str | None = field(default=None, repr=False)
    stt_uri: str = "tcp://127.0.0.1:10300"
    stt_model: str = "small"
    stt_language: str = "el"
    stt_languages: tuple[str, ...] = ()
    pi_agent_url: str = "http://127.0.0.1:8091"
    reply_language: str = "el"
    system_prompt: str | None = None
    ha_url: str | None = None
    ha_token: str | None = field(default=None, repr=False)
    ha_only: bool = False
    ha_on_words: tuple[str, ...] | None = None
    ha_off_words: tuple[str, ...] | None = None
    ha_open_words: tuple[str, ...] | None = None
    ha_close_words: tuple[str, ...] | None = None
    ha_generic_words: tuple[str, ...] | None = None
    tts_uri: str = "tcp://127.0.0.1:10200"
    tts_voice: str = "el_GR-rapunzelina-medium"
    tts_model: str = "tts-1"
    tts_length_scale: float = 1.15
    stt_api_key: str | None = field(default=None, repr=False)
    tts_api_key: str | None = field(default=None, repr=False)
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


def _parse_bool(value: Any, name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("1", "true", "yes", "on"):
            return True
        if lowered in ("0", "false", "no", "off", ""):
            return False
    raise ConfigError(f"{name} must be a boolean")


def _parse_non_empty_str(value: Any, name: str) -> str:
    if not isinstance(value, str):
        raise ConfigError(f"{name} must be a string")
    stripped = value.strip()
    if not stripped:
        raise ConfigError(f"{name} must not be empty")
    return stripped


MAX_SYSTEM_PROMPT_CHARS = 4000


def _parse_word_list(value: Any, name: str) -> tuple[str, ...] | None:
    """Parse spoken keywords from a TOML array or a comma-separated UI string."""
    if value is None:
        return None
    if isinstance(value, str):
        items: list[Any] = value.split(",")
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        raise ConfigError(f"{name} must be a list of strings")
    cleaned: list[str] = []
    for item in items:
        if not isinstance(item, str):
            raise ConfigError(f"{name} must contain only strings")
        word = item.strip()
        if word:
            cleaned.append(word)
    return tuple(cleaned)


def _parse_language_list(value: Any, name: str) -> tuple[str, ...]:
    """Parse candidate STT languages from a TOML array or a comma-separated UI string.

    Order is kept (it doubles as the preference order on a tie) and duplicates
    are dropped. Codes are lowercased ISO-639-1 style codes, optionally with a
    region (``el``, ``en``, ``pt-br``).
    """
    if value is None:
        return ()
    items = _parse_word_list(value, name) or ()
    languages: list[str] = []
    for item in items:
        code = item.strip().lower().replace("_", "-")
        if not re.fullmatch(r"[a-z]{2,3}(-[a-z0-9]{2,8})?", code):
            raise ConfigError(f"{name} contains an invalid language code: {item!r}")
        if code not in languages:
            languages.append(code)
    return tuple(languages)


def _parse_system_prompt(value: Any, name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ConfigError(f"{name} must be a string")
    prompt = value.strip()
    if not prompt:
        return None
    if len(prompt) > MAX_SYSTEM_PROMPT_CHARS:
        raise ConfigError(f"{name} must be at most {MAX_SYSTEM_PROMPT_CHARS} characters")
    return prompt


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


def _require_port_for_tcp(uri: str, name: str) -> None:
    """TCP URIs need an explicit port; HTTP(S) endpoints may use defaults."""
    parsed = urlparse(uri)
    if parsed.scheme == "tcp" and parsed.port is None:
        raise ConfigError(f"{name} must include an explicit port")


def _validate_toml_table(data: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(data, Mapping):
        raise ConfigError("TOML root must be a table")

    validated: dict[str, dict[str, Any]] = {}
    for section, table in data.items():
        if section not in _TOML_SECTIONS:
            raise ConfigError(f"Unknown TOML section: {section}")
        if not isinstance(table, Mapping):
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

    return _validate_toml_table(data)


def _build_settings(
    toml_data: Mapping[str, Mapping[str, Any]],
    env: Mapping[str, str],
    *,
    require_secrets: bool = True,
) -> Settings:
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

    pi_agent_url = _validate_uri(
        _pick("pi", "agent_url", "PI_AGENT_URL", "http://127.0.0.1:8091"),
        "pi_agent_url",
        allowed_schemes=frozenset({"http", "https"}),
        require_port=False,
    )
    if urlparse(pi_agent_url).query or urlparse(pi_agent_url).fragment:
        raise ConfigError("pi_agent_url must not contain a query or fragment")
    ha_only = _parse_bool(_pick("homeassistant", "only", "HASS_ONLY", "false"), "ha_only")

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
        _pick("stt", "uri", "STT_URI", "tcp://127.0.0.1:10300"),
        "stt_uri",
        allowed_schemes=frozenset({"tcp", "http", "https"}),
        require_port=False,
    )
    _require_port_for_tcp(stt_uri, "stt_uri")
    stt_model = _parse_non_empty_str(
        _pick("stt", "model", "STT_MODEL", "small"),
        "stt_model",
    )
    stt_language = _parse_non_empty_str(
        _pick("stt", "language", "STT_LANGUAGE", "el"),
        "stt_language",
    )
    stt_languages = _parse_language_list(
        _pick("stt", "languages", "STT_LANGUAGES", None),
        "stt_languages",
    )
    ha_url = _validate_uri(
        _pick("homeassistant", "url", "HASS_URL", "http://127.0.0.1:8123"),
        "ha_url",
        allowed_schemes=frozenset({"http", "https"}),
        require_port=False,
    )
    ha_token = env.get("HASS_TOKEN", "").strip() or None
    if require_secrets and ha_only and not ha_token:
        raise ConfigError("HASS_TOKEN environment variable is required in Home Assistant-only mode")
    ha_on_words = _parse_word_list(_pick("homeassistant", "on_words", "HASS_ON_WORDS", None), "homeassistant.on_words")
    ha_off_words = _parse_word_list(_pick("homeassistant", "off_words", "HASS_OFF_WORDS", None), "homeassistant.off_words")
    ha_open_words = _parse_word_list(_pick("homeassistant", "open_words", "HASS_OPEN_WORDS", None), "homeassistant.open_words")
    ha_close_words = _parse_word_list(_pick("homeassistant", "close_words", "HASS_CLOSE_WORDS", None), "homeassistant.close_words")
    ha_generic_words = _parse_word_list(_pick("homeassistant", "generic_words", "HASS_GENERIC_WORDS", None), "homeassistant.generic_words")
    system_prompt = _parse_system_prompt(
        _pick("pi", "system_prompt", "PI_SYSTEM_PROMPT", None),
        "system_prompt",
    )
    reply_language = _parse_non_empty_str(
        _pick("pi", "reply_language", "PI_REPLY_LANGUAGE", "el"),
        "reply_language",
    )
    tts_uri = _validate_uri(
        _pick("tts", "uri", "TTS_URI", "tcp://127.0.0.1:10200"),
        "tts_uri",
        allowed_schemes=frozenset({"tcp", "http", "https"}),
        require_port=False,
    )
    _require_port_for_tcp(tts_uri, "tts_uri")
    tts_voice = _parse_non_empty_str(
        _pick("tts", "voice", "TTS_VOICE", "el_GR-rapunzelina-medium"),
        "tts_voice",
    )
    tts_model = _parse_non_empty_str(
        _pick("tts", "model", "TTS_MODEL", "tts-1"),
        "tts_model",
    )
    tts_length_scale = _parse_positive_float(
        _pick("tts", "length_scale", "TTS_LENGTH_SCALE", 1.15),
        "tts_length_scale",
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
        stt_model=stt_model,
        stt_language=stt_language,
        stt_languages=stt_languages,
        pi_agent_url=pi_agent_url,
        reply_language=reply_language,
        system_prompt=system_prompt,
        ha_url=ha_url,
        ha_token=ha_token,
        ha_only=ha_only,
        ha_on_words=ha_on_words,
        ha_off_words=ha_off_words,
        ha_open_words=ha_open_words,
        ha_close_words=ha_close_words,
        ha_generic_words=ha_generic_words,
        tts_uri=tts_uri,
        tts_voice=tts_voice,
        tts_model=tts_model,
        tts_length_scale=tts_length_scale,
        stt_api_key=env.get("STT_API_KEY", "").strip() or None,
        tts_api_key=env.get("TTS_API_KEY", "").strip() or None,
        request_timeout=request_timeout,
        max_capture_seconds=max_capture_seconds,
        silence_seconds=silence_seconds,
        speech_threshold=speech_threshold,
        output_sample_rate=output_sample_rate,
        reconnect_initial=reconnect_initial,
        reconnect_max=reconnect_max,
        log_level=log_level,
    )


def load_settings(
    config_path: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> Settings:
    """Load and validate settings from defaults, optional TOML file, and environment."""
    env = os.environ if environ is None else environ
    toml_data = _load_toml(config_path)
    return _build_settings(toml_data, env, require_secrets=True)


def default_non_secret_values() -> dict[str, dict[str, Any]]:
    """Return default non-secret TOML section values derived from Settings."""
    defaults = Settings(satellite_host="placeholder")
    return {
        "satellite": {
            "host": "",
            "port": defaults.satellite_port,
        },
        "stt": {
            "uri": defaults.stt_uri,
            "model": defaults.stt_model,
            "language": defaults.stt_language,
            "languages": list(defaults.stt_languages),
        },
        "pi": {
            "agent_url": defaults.pi_agent_url,
            "reply_language": defaults.reply_language,
            "system_prompt": "",
        },
        "homeassistant": {
            "url": defaults.ha_url or "http://127.0.0.1:8123",
            "only": defaults.ha_only,
            "on_words": list(ON_WORDS),
            "off_words": list(OFF_WORDS),
            "open_words": list(OPEN_WORDS),
            "close_words": list(CLOSE_WORDS),
            "generic_words": sorted(GENERIC_WORDS),
        },
        "tts": {
            "uri": defaults.tts_uri,
            "voice": defaults.tts_voice,
            "model": defaults.tts_model,
            "length_scale": defaults.tts_length_scale,
        },
        "service": {
            "request_timeout": defaults.request_timeout,
            "max_capture_seconds": defaults.max_capture_seconds,
            "silence_seconds": defaults.silence_seconds,
            "speech_threshold": defaults.speech_threshold,
            "output_sample_rate": defaults.output_sample_rate,
            "reconnect_initial": defaults.reconnect_initial,
            "reconnect_max": defaults.reconnect_max,
            "log_level": defaults.log_level,
        },
    }


def load_toml_values(config_path: str | Path | None) -> dict[str, dict[str, Any]]:
    """Load non-secret settings from TOML (if present), overlaid onto Settings defaults."""
    merged = default_non_secret_values()
    if config_path is None:
        return merged
    path = Path(config_path)
    if not path.exists():
        return merged
    toml_data = _load_toml(str(path))
    for section, table in toml_data.items():
        merged[section].update(table)
    return merged


def serialize_settings_toml(settings: Settings) -> str:
    """Serialize non-secret Settings fields into a canonical TOML string."""
    lines = [
        "# Managed by ha-pi-voice-satellite (non-secret settings only).",
        "# Secrets (SATELLITE_NOISE_PSK, SATELLITE_PASSWORD, LLM_API_KEY) belong in .env.",
        "",
        "[satellite]",
        f"host = {json.dumps(settings.satellite_host, ensure_ascii=False)}",
        f"port = {settings.satellite_port}",
        "",
        "[stt]",
        f"uri = {json.dumps(settings.stt_uri, ensure_ascii=False)}",
        f"model = {json.dumps(settings.stt_model, ensure_ascii=False)}",
        f"language = {json.dumps(settings.stt_language, ensure_ascii=False)}",
        f"languages = {json.dumps(list(settings.stt_languages), ensure_ascii=False)}",
        "",
        "[pi]",
        f"agent_url = {json.dumps(settings.pi_agent_url, ensure_ascii=False)}",
        f"reply_language = {json.dumps(settings.reply_language, ensure_ascii=False)}",
        f"system_prompt = {json.dumps(settings.system_prompt or '', ensure_ascii=False)}",
        "",
        "[homeassistant]",
        f"url = {json.dumps(settings.ha_url or '', ensure_ascii=False)}",
        f"only = {json.dumps(settings.ha_only)}",
        *[
            f"{key} = {json.dumps(list(value), ensure_ascii=False)}"
            for key, value in (
                ("on_words", settings.ha_on_words),
                ("off_words", settings.ha_off_words),
                ("open_words", settings.ha_open_words),
                ("close_words", settings.ha_close_words),
                ("generic_words", settings.ha_generic_words),
            )
            if value is not None
        ],
        "",
        "[tts]",
        f"uri = {json.dumps(settings.tts_uri, ensure_ascii=False)}",
        f"voice = {json.dumps(settings.tts_voice, ensure_ascii=False)}",
        f"model = {json.dumps(settings.tts_model, ensure_ascii=False)}",
        f"length_scale = {settings.tts_length_scale}",
        "",
        "[service]",
        f"request_timeout = {settings.request_timeout}",
        f"max_capture_seconds = {settings.max_capture_seconds}",
        f"silence_seconds = {settings.silence_seconds}",
        f"speech_threshold = {settings.speech_threshold}",
        f"output_sample_rate = {settings.output_sample_rate}",
        f"reconnect_initial = {settings.reconnect_initial}",
        f"reconnect_max = {settings.reconnect_max}",
        f"log_level = {json.dumps(settings.log_level, ensure_ascii=False)}",
        "",
    ]
    return "\n".join(lines)


def write_settings_toml(
    config_path: str | Path,
    toml_data: Mapping[str, Mapping[str, Any]],
) -> Settings:
    """Validate non-secret settings against Settings schema and atomically write TOML."""
    validated_table = _validate_toml_table(toml_data)
    settings = _build_settings(validated_table, {}, require_secrets=False)
    rendered = serialize_settings_toml(settings)

    target = Path(config_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".satellite-", suffix=".toml.tmp", dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(rendered)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return settings


def _unquote_env_value(raw: str) -> str:
    value = raw.strip()
    if len(value) < 2 or value[0] != value[-1] or value[0] not in ('"', "'"):
        return value
    inner = value[1:-1]
    if value[0] == "'":
        return inner
    result: list[str] = []
    i = 0
    while i < len(inner):
        if inner[i] == "\\" and i + 1 < len(inner) and inner[i + 1] in '\\"$`':
            i += 1
        result.append(inner[i])
        i += 1
    return "".join(result)


def read_env_values(path: str | Path) -> dict[str, str]:
    """Read environment values, decoding the escapes used by the secret writer."""
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return {}
    values: dict[str, str] = {}
    for line in lines:
        match = _ENV_LINE_RE.match(line)
        if match:
            values[match.group(1)] = _unquote_env_value(match.group(2))
    return values


def _format_env_value(value: str) -> str:
    if _PLAIN_ENV_VALUE_RE.match(value):
        return value
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("$", "\\$")
        .replace("`", "\\`")
    )
    return f'"{escaped}"'


def read_secret_status(env_path: str | Path) -> dict[str, bool]:
    """Return whether each secret key is set in env_path without exposing values."""
    status: dict[str, bool] = {key: False for key in SECRET_ENV_KEYS}
    path = Path(env_path)
    if not path.exists():
        return status
    try:
        content = path.read_text(encoding="utf-8")
    except OSError:
        return status

    for line in content.splitlines():
        match = _ENV_LINE_RE.match(line)
        if not match:
            continue
        key, raw_value = match.group(1), match.group(2)
        if key in status:
            status[key] = bool(_unquote_env_value(raw_value).strip())
    return status


def validate_env_values(values: Mapping[str, str]) -> dict[str, str]:
    """Validate environment updates and return cleaned non-empty values."""
    cleaned: dict[str, str] = {}
    for key, raw_value in values.items():
        if key not in _ALLOWED_ENV_KEYS:
            raise ConfigError(f"Unsupported environment key: {key}")
        if not isinstance(raw_value, str):
            raise ConfigError(f"{key} must be a string")
        if any(ch in raw_value for ch in ("\n", "\r", "\x00")):
            raise ConfigError(f"{key} contains invalid control characters")
        stripped = raw_value.strip()
        if stripped:
            cleaned[key] = stripped
    return cleaned


def write_env_secrets(env_path: str | Path, secrets: Mapping[str, str]) -> None:
    """Update write-only secret keys in env_path atomically with 0600 permissions."""
    _write_env(env_path, validate_env_values(secrets))


def write_env_runtime(env_path: str | Path, values: Mapping[str, str]) -> None:
    """Update Pi runtime keys, allowing empty values to clear them."""
    cleaned = validate_env_values(values)
    cleaned.update({key: "" for key, raw in values.items() if not raw.strip()})
    _write_env(env_path, cleaned)


def _write_env(env_path: str | Path, cleaned: Mapping[str, str]) -> None:
    if not cleaned:
        return

    target = Path(env_path)
    target.parent.mkdir(parents=True, exist_ok=True)

    existing_lines: list[str] = []
    if target.exists():
        try:
            existing_lines = target.read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            raise ConfigError(f"Unable to read environment file: {target}") from exc

    updated_lines: list[str] = []
    written_keys: set[str] = set()
    for line in existing_lines:
        match = _ENV_LINE_RE.match(line)
        if match and match.group(1) in cleaned:
            key = match.group(1)
            if key not in written_keys:
                updated_lines.append(f"{key}={_format_env_value(cleaned[key])}")
                written_keys.add(key)
            continue
        updated_lines.append(line)

    for key, value in cleaned.items():
        if key not in written_keys:
            updated_lines.append(f"{key}={_format_env_value(value)}")

    payload = "\n".join(updated_lines) + "\n"

    tmp_path = target.parent / f".env.{os.getpid()}.{os.urandom(6).hex()}.tmp"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
        os.chmod(target, 0o600)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
