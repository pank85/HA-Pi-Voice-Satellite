"""Small FastAPI web UI for configuring HA Pi Voice Satellite and inspecting status."""

from __future__ import annotations

import argparse
import asyncio
import base64
import binascii
import json
import logging
import os
import re
import signal
import tempfile
import threading
import time
from collections import deque
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import httpx
import uvicorn
from fastapi import FastAPI, Form, Query, Request, WebSocket
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import __version__
from . import firmware_build, firmware_ota
from .config import (
    RUNTIME_ENV_KEYS,
    SUPPORTED_SAMPLE_RATES,
    ConfigError,
    Settings,
    default_non_secret_values,
    load_settings,
    load_toml_values,
    read_secret_status,
    read_env_values,
    validate_env_values,
    validate_env_values,
    write_env_runtime,
    write_env_secrets,
    write_settings_toml,
)
from .device_control import list_device_controls, set_device_control
from .ha_cache import HAEntityCache, cache_path_for_config, read_cache_status
from .ha_fastpath import fetch_entity_aliases
from .pipeline import VOICE_PROMPT_TEMPLATE
from .services import ServiceError, WyomingSTT, WyomingTTS, _encode_wav
from .pi_client import PiChat
from .satellite import JsonLogFormatter, LOGGER_NAME, SatelliteState
from .terminal import DEFAULT_TERMINAL_COMMAND, is_same_origin, serve_terminal

DEFAULT_UI_HOST = "127.0.0.1"
DEFAULT_UI_PORT = 8080
DEFAULT_LOG_LINES = 50
MAX_LOG_LINES = 500
_VOICE_DISCOVERY_TIMEOUT_SECONDS = 5.0
DEFAULT_SATELLITE_PID_FILE = "/config/satellite.pid"
LOG_LEVEL_CHOICES = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
_TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
_STATIC_DIR = Path(__file__).resolve().parent / "static"
_NO_STORE_HEADERS = {"Cache-Control": "no-store"}


def _terminal_working_directory() -> Path:
    candidates = [Path(os.environ["PI_WORKSPACE"])] if os.environ.get("PI_WORKSPACE") else [Path("/data")]
    for candidate in candidates:
        if candidate.is_dir() and os.access(candidate, os.W_OK):
            return candidate
    return Path.home()


def _terminal_environment() -> dict[str, str]:
    env = dict(os.environ)
    env.setdefault("TERM", "xterm-256color")
    env.setdefault("LANG", "C.UTF-8")
    env["COLORTERM"] = "truecolor"
    return env


def _prompt_override(value: Any) -> Any:
    """Treat the built-in default prompt as "no override" so it keeps following updates."""
    if isinstance(value, str) and value.strip() == VOICE_PROMPT_TEMPLATE.strip():
        return ""
    return value


def _wants_json(request: Request) -> bool:
    """True when the caller (the chat fetch) prefers a JSON response over a redirect."""
    return "application/json" in request.headers.get("accept", "").lower()


def _page(items: Sequence[Any], request: Request, parameter: str, *, size: int = 10, latest: bool = False) -> dict[str, Any]:
    total = len(items)
    pages = max(1, (total + size - 1) // size)
    try:
        number = int(request.query_params.get(parameter, str(pages if latest else 1)))
    except ValueError:
        number = pages if latest else 1
    number = max(1, min(number, pages))
    end = total - (pages - number) * size if latest else min(number * size, total)
    start = max(0, end - size) if latest else (number - 1) * size
    def url(page: int) -> str:
        return str(request.url.include_query_params(**{parameter: page})) + f"#{parameter}"
    return {"items": items[start:end], "number": number, "pages": pages,
            "total": total, "start": start + 1 if total else 0, "end": end,
            "previous": url(number - 1) if number > 1 else None,
            "next": url(number + 1) if number < pages else None}


class LogRingHandler(logging.Handler):
    """Thread-safe bounded in-memory log buffer for UI status inspection."""

    def __init__(self, maxlen: int = MAX_LOG_LINES) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self._lines: deque[str] = deque(maxlen=maxlen)
        self.setFormatter(JsonLogFormatter())

    def emit(self, record: logging.LogRecord) -> None:
        try:
            formatted = self.format(record)
        except Exception:
            return
        with self._lock:
            self._lines.append(formatted)

    def tail(self, limit: int) -> list[str]:
        clamped = _clamp_line_limit(limit)
        with self._lock:
            if clamped >= len(self._lines):
                return list(self._lines)
            return list(self._lines)[-clamped:]


def _clamp_line_limit(limit: int) -> int:
    return max(1, min(int(limit), MAX_LOG_LINES))


def _parse_satellite_state(raw: Any) -> SatelliteState | None:
    if isinstance(raw, SatelliteState):
        return raw
    if not isinstance(raw, str):
        return None
    normalized = raw.strip().lower()
    for member in SatelliteState:
        if member.value == normalized:
            return member
    return None


def read_last_log_lines(
    log_path: Path | None,
    limit: int = DEFAULT_LOG_LINES,
    *,
    fallback_lines: Sequence[str] = (),
) -> list[str]:
    """Read up to the last `limit` lines from `log_path`, or fall back to in-memory lines."""
    clamped = _clamp_line_limit(limit)
    if log_path is not None and log_path.is_file():
        try:
            with log_path.open("r", encoding="utf-8", errors="replace") as handle:
                return [line.rstrip("\r\n") for line in deque(handle, maxlen=clamped)]
        except OSError:
            return []
    return list(fallback_lines)[-clamped:]


def parse_session_turns(log_lines: Sequence[str]) -> list[dict[str, str]]:
    """Extract a readable conversation (prompt/response) from structured log lines."""
    turns: list[dict[str, str]] = []
    for line in log_lines:
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            payload = json.loads(stripped)
        except ValueError:
            continue
        if not isinstance(payload, Mapping):
            continue
        event = payload.get("event")
        if event == "ui_reset":
            turns.clear()
            continue
        text = payload.get("text")
        if not isinstance(text, str) or not text.strip():
            continue
        if event in ("stt_transcript", "ui_prompt"):
            role = "user"
        elif event in ("pi_response", "ui_response"):
            role = "assistant"
        else:
            continue
        turn = {"role": role, "text": text.strip()}
        timestamp = payload.get("timestamp")
        if isinstance(timestamp, str) and timestamp.strip():
            turn["timestamp"] = timestamp.strip()
        turns.append(turn)
    return turns


def _session_log_signature(log_path: Path | None) -> tuple[int, int] | None:
    """Cheap change detector for the shared session log."""
    if log_path is None:
        return None
    try:
        info = log_path.stat()
    except OSError:
        return None
    return (info.st_mtime_ns, info.st_size)


def _sse(event: str, payload: Mapping[str, Any]) -> str:
    """Format one server-sent event with a JSON payload."""
    return f"event: {event}\ndata: {json.dumps(payload)}\n\n"


def _format_built_at(value: str) -> str:
    """Render an ISO build timestamp as a compact UTC label."""
    if not value:
        return ""
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return str(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")


def _artifact_view(metadata: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Add display-only fields to build metadata without changing the stored JSON."""
    if not metadata:
        return None
    view = dict(metadata)
    view["built_at_display"] = _format_built_at(str(metadata.get("built_at", "")))
    return view


async def _firmware_event_stream(
    request: Request,
    builder: firmware_build.FirmwareBuilder,
    *,
    keep_alive: float = 15.0,
) -> AsyncIterator[str]:
    """Stream build log lines and status changes until the client leaves."""
    yield "retry: 3000\n\n"
    queue = builder.subscribe()
    try:
        snapshot = builder.status()
        yield _sse(
            "status",
            {
                "event": "status",
                "state": snapshot["state"],
                "error": snapshot["error"],
                "artifact": _artifact_view(snapshot["artifact"]),
            },
        )
        while not await request.is_disconnected():
            try:
                event = await asyncio.wait_for(queue.get(), timeout=keep_alive)
            except TimeoutError:
                yield ": keep-alive\n\n"
                continue
            yield _sse(str(event.get("event", "message")), event)
    finally:
        builder.unsubscribe(queue)


async def _session_event_stream(
    request: Request,
    log_path: Path | None,
    *,
    poll_interval: float = 1.0,
) -> AsyncIterator[str]:
    """Send an SSE update whenever the shared session log changes."""
    last = _session_log_signature(log_path)
    yield "retry: 3000\n\n"
    while not await request.is_disconnected():
        await asyncio.sleep(poll_interval)
        current = _session_log_signature(log_path)
        if current != last:
            last = current
            yield "event: session-update\ndata: refresh\n\n"
        else:
            yield ": keep-alive\n\n"


def append_session_log(log_path: Path | None, event: str, text: str) -> None:
    """Append one structured session line (prompt/response) to the shared log."""
    if log_path is None:
        return
    entry = {
        "timestamp": datetime.now(UTC).isoformat(),
        "level": "INFO",
        "logger": "ha_pi_voice_satellite.ui",
        "event": event,
        "text": text,
    }
    line = json.dumps(entry, ensure_ascii=False) + "\n"
    try:
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(line)
    except OSError:
        logging.getLogger(LOGGER_NAME).warning("session log append failed")


def resolve_service_state(
    *,
    state_provider: Callable[[], SatelliteState] | None = None,
    status_path: Path | None = None,
    log_lines: Sequence[str] = (),
) -> tuple[SatelliteState | None, str]:
    """Resolve current SatelliteState from a live provider, status file, or logs."""
    if state_provider is not None:
        provided = _parse_satellite_state(state_provider())
        if provided is not None:
            return provided, "live"

    if status_path is not None and status_path.is_file():
        try:
            payload = json.loads(status_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            payload = None
        if isinstance(payload, Mapping):
            parsed = _parse_satellite_state(payload.get("state"))
            if parsed is not None:
                return parsed, "status_file"

    for line in reversed(log_lines):
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            payload = json.loads(stripped)
        except ValueError:
            continue
        if isinstance(payload, Mapping):
            parsed = _parse_satellite_state(payload.get("state"))
            if parsed is not None:
                return parsed, "logs"

    return None, "unavailable"


def _load_values_for_view(config_file: Path) -> tuple[dict[str, dict[str, Any]], str | None]:
    try:
        return load_toml_values(config_file), None
    except ConfigError as exc:
        return default_non_secret_values(), str(exc)


def _join_list_field(raw: Any) -> str:
    """Render a TOML list value as the comma-separated text the UI forms edit."""
    if isinstance(raw, (list, tuple)):
        return ", ".join(str(item) for item in raw)
    return "" if raw is None else str(raw)


_HA_STATUS_MESSAGES = {
    "refreshed": "Home Assistant entities refreshed.",
    "failed": "Home Assistant refresh failed. Check the HA URL and token.",
    "missing": "Set the Home Assistant URL and token before refreshing.",
}

_REDIRECT_PAGES = frozenset({"/", "/home-assistant", "/ha-fastpath", "/advanced", "/device", "/voices"})


def _redirect_base(next_path: str) -> str:
    """Only redirect back to known local pages, never to an arbitrary URL."""
    return next_path if next_path in _REDIRECT_PAGES else "/"


def _restart_status(restart: str, detail: str = "") -> tuple[str | None, bool]:
    """Map the restart query flag to a UI message and an error flag."""
    if restart == "done":
        return "Satellite restart requested. It reconnects in a few seconds.", False
    if restart == "unavailable":
        return "Restart is not available from this UI instance. Restart the container instead.", True
    if restart == "error":
        return detail or "Satellite restart failed.", True
    return None, False

_SHARED_RING_HANDLER = LogRingHandler(maxlen=MAX_LOG_LINES)


def _ensure_ring_handler() -> LogRingHandler:
    logger = logging.getLogger(LOGGER_NAME)
    if _SHARED_RING_HANDLER not in logger.handlers:
        logger.addHandler(_SHARED_RING_HANDLER)
    return _SHARED_RING_HANDLER


_PIPER_VOICE_NAME = re.compile(
    r"^(?P<lang>[a-z]{2,3}_[A-Z]{2})-(?P<speaker>[a-z0-9_]+)-(?P<quality>x_low|low|medium|high)$"
)
_PIPER_HF_API = "https://huggingface.co/api/models/rhasspy/piper-voices/tree/main"
_PIPER_HF_DOWNLOAD = "https://huggingface.co/rhasspy/piper-voices/resolve/main"
MAX_VOICE_FILE_BYTES = 200 * 1024 * 1024
CATALOG_TTL_SECONDS = 600.0
_catalog_cache: dict[str, tuple[float, list[str]]] = {}


def piper_voice_urls(name: str) -> list[str]:
    """Map a validated voice name to its HuggingFace (.onnx, .onnx.json) URLs."""
    match = _PIPER_VOICE_NAME.fullmatch(name)
    if match is None:
        raise ConfigError("Invalid piper voice name (expected e.g. el_GR-joy-medium)")
    lang = match.group("lang")
    iso = lang.split("_")[0]
    rel = f"{iso}/{lang}/{match.group('speaker')}/{match.group('quality')}/{name}"
    return [f"{_PIPER_HF_DOWNLOAD}/{rel}.onnx", f"{_PIPER_HF_DOWNLOAD}/{rel}.onnx.json"]


def list_installed_voices(voices_dir: Path) -> list[str]:
    try:
        return sorted(path.name[: -len(".onnx")] for path in voices_dir.glob("*.onnx") if path.with_name(path.name + ".json").is_file())
    except OSError:
        return []


def list_incomplete_voices(voices_dir: Path) -> list[str]:
    names = set()
    for path in voices_dir.glob("*.onnx*"):
        name = path.name
        if name.endswith(".onnx.json"):
            name = name[:-len(".onnx.json")]
        elif name.endswith(".onnx"):
            name = name[:-len(".onnx")]
        else:
            continue
        if _PIPER_VOICE_NAME.fullmatch(name):
            names.add(name)
    return sorted(names - set(list_installed_voices(voices_dir)))


async def fetch_available_voices(
    client: httpx.AsyncClient,
    language: str = "el_GR",
    *,
    now: float | None = None,
) -> list[str]:
    """List downloadable voices for a language from the piper-voices repo (cached)."""
    timestamp = time.monotonic() if now is None else now
    cached = _catalog_cache.get(language)
    if cached is not None and timestamp - cached[0] < CATALOG_TTL_SECONDS:
        return list(cached[1])
    iso = language.split("_")[0]

    async def _subdirs(path: str) -> list[str]:
        try:
            resp = await client.get(f"{_PIPER_HF_API}/{path}", timeout=httpx.Timeout(6.0))
            if resp.status_code != 200:
                return []
            entries = resp.json()
        except (httpx.HTTPError, ValueError):
            return []
        if not isinstance(entries, list):
            return []
        return [
            str(entry.get("path"))
            for entry in entries
            if isinstance(entry, dict) and entry.get("type") == "directory"
        ]

    names: list[str] = []
    try:
        for speaker_dir in await _subdirs(f"{iso}/{language}"):
            speaker = speaker_dir.rsplit("/", 1)[-1]
            for quality_dir in await _subdirs(speaker_dir):
                quality = quality_dir.rsplit("/", 1)[-1]
                candidate = f"{language}-{speaker}-{quality}"
                if _PIPER_VOICE_NAME.fullmatch(candidate):
                    names.append(candidate)
    except (httpx.HTTPError, ValueError, TypeError):
        return []
    if names:
        _catalog_cache[language] = (timestamp, list(names))
    return names


async def download_piper_voice(
    voices_dir: Path,
    name: str,
    *,
    client: httpx.AsyncClient,
) -> list[str]:
    """Download the .onnx and .onnx.json for a voice; returns the written file names."""
    urls = piper_voice_urls(name)
    if not voices_dir.is_dir():
        raise ConfigError("Voices directory not available (is the Piper volume mounted?)")
    written: list[str] = []
    for url in urls:
        target = voices_dir / url.rsplit("/", 1)[-1]
        if target.exists():
            written.append(target.name)
            continue
        tmp = target.with_name(target.name + ".part")
        try:
            async with client.stream("GET", url, follow_redirects=True) as resp:
                if resp.status_code != 200:
                    raise ConfigError(f"Voice download failed with status {resp.status_code}")
                total = 0
                with tmp.open("wb") as handle:
                    async for chunk in resp.aiter_bytes():
                        total += len(chunk)
                        if total > MAX_VOICE_FILE_BYTES:
                            raise ConfigError("Voice file exceeded maximum allowed size")
                        handle.write(chunk)
            tmp.replace(target)
        finally:
            tmp.unlink(missing_ok=True)
        written.append(target.name)
    return written


def satellite_restarter(pid_file: str | Path | None = None) -> Callable[[], str | None]:
    """Return a callable that restarts the satellite via its supervised PID.

    The container entrypoint supervises the satellite and rewrites the PID file
    on every start, so a SIGTERM here makes it respawn with the saved config.
    The callable returns an error message, or None when the signal was sent.
    """

    def _restart() -> str | None:
        path = Path(pid_file or os.environ.get("SATELLITE_PID_FILE", DEFAULT_SATELLITE_PID_FILE))
        try:
            pid = int(path.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return (
                f"Satellite PID file not found at {path}. "
                "Restart the container instead: docker restart ha-satellite-overload-app-1"
            )
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            return f"Satellite process {pid} is not running."
        except PermissionError:
            return f"Not allowed to signal satellite process {pid}."
        return None

    return _restart


def create_app(
    *,
    config_path: str | Path = Path("satellite.toml"),
    env_path: str | Path = Path(".env"),
    log_path: str | Path | None = None,
    status_path: str | Path | None = None,
    state_provider: Callable[[], SatelliteState] | None = None,
    log_provider: Callable[[int], list[str]] | None = None,
    default_log_lines: int = DEFAULT_LOG_LINES,
    piper_voices_dir: str | Path | None = None,
    device_list: Callable | None = None,
    device_set: Callable | None = None,
    restart_service: Callable[[], str | None] | None = None,
    firmware_path: str | Path | None = None,
    backup_dir: str | Path | None = None,
    ota_flash: Callable[[str, Path], firmware_ota.FlashResult] | None = None,
    firmware_builder: firmware_build.FirmwareBuilder | None = None,
    built_firmware_path: str | Path | None = None,
    terminal_command: Sequence[str] | None = None,
) -> FastAPI:
    """Create the FastAPI web UI application."""
    config_file = Path(config_path)
    env_file = Path(env_path)
    resolved_firmware_path = (
        Path(firmware_path)
        if firmware_path is not None
        else Path(os.environ.get("FIRMWARE_IMAGE", firmware_ota.DEFAULT_FIRMWARE_PATH))
    )
    resolved_backup_dir = (
        Path(backup_dir) if backup_dir is not None else config_file.parent / "backups"
    )
    flash_image = ota_flash or firmware_ota.flash_firmware
    resolved_builder = firmware_builder or firmware_build.FirmwareBuilder(
        src_dir=os.environ.get("FIRMWARE_SRC_DIR", firmware_build.DEFAULT_SRC_DIR),
        work_dir=os.environ.get("FIRMWARE_WORK_DIR", firmware_build.DEFAULT_WORK_DIR),
        out_dir=os.environ.get("FIRMWARE_OUT_DIR", firmware_build.DEFAULT_OUT_DIR),
        yaml_override=Path(
            os.environ.get("FIRMWARE_YAML_OVERRIDE", firmware_build.DEFAULT_YAML_OVERRIDE)
        ),
        env_file=env_file,
    )
    resolved_built_firmware_path = (
        Path(built_firmware_path)
        if built_firmware_path is not None
        else resolved_builder.artifact_path
    )
    resolved_log_path = Path(log_path) if log_path is not None else None
    resolved_status_path = Path(status_path) if status_path is not None else None
    if piper_voices_dir is not None:
        resolved_voices_dir: Path | None = Path(piper_voices_dir)
    else:
        env_voices_dir = os.environ.get("PIPER_VOICES_DIR")
        resolved_voices_dir = Path(env_voices_dir) if env_voices_dir else None
    templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))
    ring_handler = _ensure_ring_handler()

    app = FastAPI(title="HA Pi Voice Satellite UI", version=__version__)
    if _STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")
    sample_rates = sorted(SUPPORTED_SAMPLE_RATES)
    valid_states = [member.value for member in SatelliteState]

    def _get_logs(limit: int) -> list[str]:
        clamped = _clamp_line_limit(limit)
        if log_provider is not None:
            return list(log_provider(clamped))[-clamped:]
        return read_last_log_lines(
            resolved_log_path,
            clamped,
            fallback_lines=ring_handler.tail(clamped),
        )

    def _secret_status() -> dict[str, bool]:
        status = read_secret_status(env_file)
        return {key: present or bool(os.environ.get(key, "").strip())
                for key, present in status.items()}

    def _cross_origin(request: Request) -> bool:
        origin = request.headers.get("origin")
        if request.headers.get("sec-fetch-site") == "cross-site":
            return True
        if not origin:
            return False
        # Compare hosts only: behind a TLS-terminating proxy (NPM) the app sees
        # http while the browser's Origin is https, which is still same-site.
        # The Origin header is browser-set, so a foreign host cannot be spoofed.
        origin_host = urlsplit(origin).netloc
        request_host = request.headers.get("host") or request.url.netloc
        return origin_host != request_host

    @app.middleware("http")
    async def protect_settings_mutations(request: Request, call_next: Callable) -> Response:
        if request.method == "POST" and request.url.path in {
            "/settings", "/settings/device", "/settings/voice", "/settings/general",
            "/settings/home-assistant", "/settings/ha-fastpath", "/settings/advanced", "/ha/refresh", "/restart",
            "/device/flash/prepare", "/device/flash",
            "/device/firmware/build", "/device/firmware/build/cancel",
        } and _cross_origin(request):
            return Response(status_code=403, headers=_NO_STORE_HEADERS)
        return await call_next(request)

    def _render_settings(
        request: Request,
        *,
        values: Mapping[str, Mapping[str, Any]],
        saved: bool = False,
        error: str | None = None,
        status_code: int = 200,
        ha_status: str | None = None,
        ha_status_error: bool = False,
        restart_status: str | None = None,
        restart_status_error: bool = False,
        page: str = "conversation",
    ) -> Response:
        # Submitted form values are strings; Jinja treats even "false" as true.
        view_values = {section: dict(items) for section, items in values.items()}
        mode = view_values["homeassistant"]["only"]
        if isinstance(mode, str):
            normalized = mode.strip().lower()
            if normalized in ("1", "true", "yes", "on"):
                view_values["homeassistant"]["only"] = True
            elif normalized in ("0", "false", "no", "off", ""):
                view_values["homeassistant"]["only"] = False
        # Keyword lists are edited as one comma-separated field per keyword set.
        for key in ("on_words", "off_words", "open_words", "close_words", "generic_words"):
            view_values["homeassistant"][key] = _join_list_field(view_values["homeassistant"].get(key))
        # STT candidate languages are edited as one comma-separated field too.
        view_values["stt"]["languages"] = _join_list_field(view_values["stt"].get("languages"))
        cache_status = read_cache_status(cache_path_for_config(config_file))
        # Show the effective prompt: the stored override, or the built-in default
        # so it can be inspected and tweaked instead of retyped from memory.
        view_values["pi"]["system_prompt"] = (
            view_values["pi"].get("system_prompt") or VOICE_PROMPT_TEMPLATE
        )
        effective: dict[str, Any] | None = None
        effective_error: str | None = None
        if page == "advanced":
            environ = dict(os.environ)
            environ.update(read_env_values(env_file))
            try:
                effective_settings = load_settings(str(config_file), environ=environ)
            except ConfigError as exc:
                effective_error = str(exc)
            else:
                effective = {
                    "request_timeout": effective_settings.request_timeout,
                    "max_capture_seconds": effective_settings.max_capture_seconds,
                    "reconnect_initial": effective_settings.reconnect_initial,
                    "reconnect_max": effective_settings.reconnect_max,
                }
        context = {
            "active_page": page,
            "values": view_values,
            "sample_rates": sample_rates,
            "log_levels": LOG_LEVEL_CHOICES,
            "secret_status": _secret_status(),
            "llm_runtime": {key: read_env_values(env_file).get(key, "") for key in RUNTIME_ENV_KEYS},
            "config_path": str(config_file),
            "env_path": str(env_file),
            "saved": saved,
            "error": error,
            "ha_status": ha_status,
            "ha_status_error": ha_status_error,
            "restart_status": restart_status,
            "restart_status_error": restart_status_error,
            "restart_available": restart_service is not None,
            "effective": effective,
            "effective_error": effective_error,
            "ha_cache": {
                "count": cache_status.count,
                "updated": (
                    datetime.fromtimestamp(cache_status.updated_at).strftime("%Y-%m-%d %H:%M")
                    if cache_status.updated_at is not None
                    else ""
                ),
            },
        }
        template = {
            "conversation": "settings.html",
            "home-assistant": "home_assistant.html",
            "ha-fastpath": "ha_fastpath.html",
            "advanced": "advanced.html",
        }[page]
        return templates.TemplateResponse(
            request,
            template,
            context,
            status_code=status_code,
            headers=_NO_STORE_HEADERS,
        )

    @app.get("/healthz")
    async def healthz() -> JSONResponse:
        return JSONResponse({"status": "ok"}, headers=_NO_STORE_HEADERS)

    @app.get("/", response_class=HTMLResponse)
    async def settings_page(request: Request, saved: bool = False, ha: str = "", restart: str = "",
                            detail: str = "") -> Response:
        values, error = _load_values_for_view(config_file)
        restart_status, restart_status_error = _restart_status(restart, detail)
        return _render_settings(
            request,
            values=values,
            saved=saved,
            error=error,
            ha_status=_HA_STATUS_MESSAGES.get(ha),
            ha_status_error=ha in ("failed", "missing"),
            restart_status=restart_status,
            restart_status_error=restart_status_error,
        )

    @app.get("/home-assistant", response_class=HTMLResponse)
    async def home_assistant_page(request: Request, saved: bool = False, ha: str = "") -> Response:
        values, error = _load_values_for_view(config_file)
        return _render_settings(
            request,
            values=values,
            saved=saved,
            error=error,
            ha_status=_HA_STATUS_MESSAGES.get(ha),
            ha_status_error=ha in ("failed", "missing"),
            page="home-assistant",
        )

    @app.get("/ha-fastpath", response_class=HTMLResponse)
    async def ha_fastpath_page(request: Request, saved: bool = False, ha: str = "") -> Response:
        values, error = _load_values_for_view(config_file)
        return _render_settings(
            request,
            values=values,
            saved=saved,
            error=error,
            ha_status=_HA_STATUS_MESSAGES.get(ha),
            ha_status_error=ha in ("failed", "missing"),
            page="ha-fastpath",
        )

    @app.get("/advanced", response_class=HTMLResponse)
    async def advanced_page(request: Request, saved: bool = False, restart: str = "",
                            detail: str = "") -> Response:
        values, error = _load_values_for_view(config_file)
        restart_status, restart_status_error = _restart_status(restart, detail)
        return _render_settings(
            request,
            values=values,
            saved=saved,
            error=error,
            restart_status=restart_status,
            restart_status_error=restart_status_error,
            page="advanced",
        )

    @app.post("/ha/refresh")
    async def ha_refresh(next: str = Query("")) -> Response:
        target = _redirect_base(next)
        values, _ = _load_values_for_view(config_file)
        secrets = read_env_values(env_file)
        ha_url = os.environ.get("HASS_URL") or str(values["homeassistant"]["url"] or "")
        ha_token = secrets.get("HASS_TOKEN") or os.environ.get("HASS_TOKEN", "")
        if not ha_url or not ha_token:
            return RedirectResponse(url=f"{target}?ha=missing", status_code=303, headers=_NO_STORE_HEADERS)
        async with httpx.AsyncClient(timeout=httpx.Timeout(15.0)) as client:
            cache = HAEntityCache(
                cache_path_for_config(config_file),
                ha_url,
                ha_token,
                http_client=client,
                registry_aliases=lambda: fetch_entity_aliases(ha_url, ha_token),
            )
            try:
                await cache.refresh()
            except (ServiceError, OSError):
                return RedirectResponse(url=f"{target}?ha=failed", status_code=303, headers=_NO_STORE_HEADERS)
        return RedirectResponse(url=f"{target}?ha=refreshed", status_code=303, headers=_NO_STORE_HEADERS)

    @app.post("/restart")
    async def restart_satellite(next: str = Query("")) -> Response:
        target = _redirect_base(next)
        if restart_service is None:
            return RedirectResponse(url=f"{target}?restart=unavailable", status_code=303, headers=_NO_STORE_HEADERS)
        detail = restart_service()
        if detail:
            return RedirectResponse(
                url=f"{target}?restart=error&detail=" + quote(detail),
                status_code=303,
                headers=_NO_STORE_HEADERS,
            )
        return RedirectResponse(url=f"{target}?restart=done", status_code=303, headers=_NO_STORE_HEADERS)

    @app.post("/settings")
    async def save_settings(
        request: Request,
        satellite_host: str = Form(""),
        satellite_port: str = Form("6053"),
        stt_uri: str = Form(""),
        stt_model: str = Form(""),
        stt_language: str = Form(""),
        stt_languages: str = Form(""),
        tts_uri: str = Form(""),
        tts_voice: str = Form(""),
        tts_model: str = Form(""),
        tts_length_scale: str = Form(""),
        pi_agent_url: str | None = Form(None),
        ha_url: str | None = Form(None),
        ha_only: str | None = Form(None),
        ha_on_words: str | None = Form(None),
        ha_off_words: str | None = Form(None),
        ha_open_words: str | None = Form(None),
        ha_close_words: str | None = Form(None),
        ha_generic_words: str | None = Form(None),
        system_prompt: str | None = Form(None),
        ha_token: str = Form(""),
        reply_language: str = Form(""),
        output_sample_rate: str = Form(""),
        silence_seconds: str = Form(""),
        speech_threshold: str = Form(""),
        log_level: str = Form(""),
        llm_url: str | None = Form(None),
        llm_model: str | None = Form(None),
        llm_api_key: str = Form(""),
        satellite_noise_psk: str = Form(""),
        stt_api_key: str = Form(""),
        tts_api_key: str = Form(""),
    ) -> Response:
        # Preserve non-form service settings (timeouts, reconnect bounds) from existing TOML or defaults.
        base_values, _ = _load_values_for_view(config_file)
        candidate: dict[str, dict[str, Any]] = {
            "satellite": {
                "host": satellite_host,
                "port": satellite_port,
            },
            "stt": {
                "uri": stt_uri,
                "model": stt_model,
                "language": stt_language,
                "languages": stt_languages,
            },
            "pi": {
                "agent_url": pi_agent_url if pi_agent_url is not None else base_values["pi"].get("agent_url", ""),
                "reply_language": reply_language or base_values["pi"].get("reply_language", "el"),
                "system_prompt": _prompt_override(
                    system_prompt
                    if system_prompt is not None
                    else base_values["pi"].get("system_prompt", "")
                ),
            },
            "tts": {
                "uri": tts_uri,
                "voice": tts_voice,
                "model": tts_model or base_values["tts"].get("model", ""),
                "length_scale": tts_length_scale,
            },
            "homeassistant": {
                "url": ha_url if ha_url is not None else base_values["homeassistant"]["url"],
                "only": ha_only if ha_only is not None else base_values["homeassistant"]["only"],
                "on_words": ha_on_words if ha_on_words is not None else base_values["homeassistant"].get("on_words"),
                "off_words": ha_off_words if ha_off_words is not None else base_values["homeassistant"].get("off_words"),
                "open_words": ha_open_words if ha_open_words is not None else base_values["homeassistant"].get("open_words"),
                "close_words": ha_close_words if ha_close_words is not None else base_values["homeassistant"].get("close_words"),
                "generic_words": ha_generic_words if ha_generic_words is not None else base_values["homeassistant"].get("generic_words"),
            },
            "service": {
                **base_values["service"],
                "output_sample_rate": output_sample_rate,
                "silence_seconds": silence_seconds,
                "speech_threshold": speech_threshold,
                "log_level": log_level,
            },
        }

        runtime_updates = {
            key: value
            for key, value in {
                "LLM_URL": llm_url,
                "LLM_MODEL": llm_model,
            }.items()
            if value is not None
        }

        secret_updates = {
            "LLM_API_KEY": llm_api_key,
            "SATELLITE_NOISE_PSK": satellite_noise_psk,
            "STT_API_KEY": stt_api_key,
            "TTS_API_KEY": tts_api_key,
            "HASS_TOKEN": ha_token,
        }

        try:
            validate_env_values(secret_updates)
            validate_env_values(runtime_updates)
            effective_token = ha_token.strip() or read_env_values(env_file).get("HASS_TOKEN", "").strip() or os.environ.get("HASS_TOKEN", "").strip()
            if str(candidate["homeassistant"]["only"]).lower() in ("true", "1", "yes", "on") and not effective_token:
                raise ConfigError("HASS_TOKEN is required in Home Assistant-only mode")
            write_settings_toml(config_file, candidate)
            write_env_secrets(env_file, secret_updates)
            write_env_runtime(env_file, runtime_updates)
        except ConfigError as exc:
            return _render_settings(
                request,
                values=candidate,
                saved=False,
                error=str(exc),
                status_code=422,
            )

        return RedirectResponse(url="/?saved=1", status_code=303, headers=_NO_STORE_HEADERS)

    def _device_settings():
        environ = dict(os.environ)
        environ.update(read_env_values(env_file))
        return load_settings(str(config_file), environ=environ)

    async def _render_device(request: Request, *, values: Mapping[str, Mapping[str, Any]],
                             saved: bool = False, error: str | None = None,
                             status_code: int = 200, status: str = "",
                             flash_backup: str = "", flash_status: str = "",
                             flash_status_error: bool = False,
                             flash_ready: bool = False,
                             flash_source: str = "bundled") -> Response:
        try:
            controls = await (device_list or list_device_controls)(_device_settings())
        except Exception:
            controls = []
            if error is None:
                error = "Device unavailable. Check the connection and settings."
        controls_page = _page(controls, request, "page")
        build_status = resolved_builder.status()
        bundled_firmware = firmware_ota.firmware_info(resolved_firmware_path)
        built_firmware = firmware_ota.firmware_info(resolved_built_firmware_path)
        flash_source = (flash_source or "bundled").strip().lower()
        if flash_source not in ("bundled", "built"):
            flash_source = "bundled"
        if flash_source == "bundled" and bundled_firmware is None and built_firmware is not None:
            flash_source = "built"
        return templates.TemplateResponse(
            request, "device.html",
            {"active_page": "satellite", "controls": controls_page["items"], "controls_page": controls_page,
             "values": values, "secret_status": _secret_status(), "saved": saved, "error": error,
             "firmware": bundled_firmware,
             "built_firmware": built_firmware,
             "build_state": build_status["state"], "build_error": build_status["error"],
             "build_logs": "\n".join(build_status["logs"][-200:]),
             "build_artifact": _artifact_view(build_status["artifact"]),
             "flash_source": flash_source,
             "flash_backup": flash_backup, "flash_status": flash_status,
             "flash_status_error": flash_status_error, "flash_ready": flash_ready,
             "status": {"sent": "Command submitted.", "failed": "Unable to submit the command."}.get(status)},
            status_code=status_code, headers=_NO_STORE_HEADERS,
        )

    def _firmware_image(source: str) -> tuple[Path, str]:
        """Pick the OTA image for a flash request, defaulting to the bundled one."""
        if (source or "bundled").strip().lower() == "built":
            return resolved_built_firmware_path, "built"
        return resolved_firmware_path, "bundled"

    @app.get("/device", response_class=HTMLResponse)
    async def device_page(request: Request, status: str = "", saved: bool = False,
                          flash: str = "", backup: str = "") -> Response:
        values, error = _load_values_for_view(config_file)
        if backup and not (
            firmware_ota.BACKUP_NAME_RE.fullmatch(backup)
            and (resolved_backup_dir / backup).is_file()
        ):
            backup = ""
        flash_status, flash_status_error = {
            "ok": ("Firmware uploaded. The device is rebooting; verify the satellite connection.", False),
            "failed": ("The firmware upload failed. Check the device address and the container logs.", True),
        }.get(flash, ("", False))
        return await _render_device(
            request, values=values, saved=saved, error=error, status=status,
            flash_backup=backup, flash_status=flash_status,
            flash_status_error=flash_status_error, flash_ready=bool(backup) and flash == "failed",
        )

    @app.post("/device/flash/prepare")
    async def prepare_flash(request: Request, confirm_host: str = Form(""),
                            source: str = Form("bundled")) -> Response:
        values, load_error = _load_values_for_view(config_file)
        image, flash_source = _firmware_image(source)
        try:
            host = _device_settings().satellite_host
        except Exception:
            return await _render_device(
                request, values=values, error="Device settings are unavailable.", status_code=422
            )
        if confirm_host.strip() != host:
            return await _render_device(
                request, values=values,
                error="Type the satellite host exactly to confirm the backup.", status_code=422,
                flash_source=flash_source,
            )
        if firmware_ota.firmware_info(image) is None:
            return await _render_device(
                request, values=values,
                error=f"No {flash_source} firmware image is available.", status_code=422,
                flash_source=flash_source,
            )
        try:
            backup = await asyncio.to_thread(
                firmware_ota.create_pre_flash_backup,
                config_file.parent, resolved_backup_dir, image,
                device_host=host,
            )
        except OSError as exc:
            return await _render_device(
                request, values=values,
                error=f"Could not create the pre-flash backup: {exc}", status_code=500,
                flash_source=flash_source,
            )
        return await _render_device(
            request, values=values, error=load_error,
            flash_backup=backup.name, flash_ready=True, flash_source=flash_source,
            flash_status="Backup created. Download and keep it, then confirm the flash.",
        )

    @app.post("/device/flash")
    async def confirm_flash(request: Request, backup: str = Form("", max_length=120),
                            confirm_host: str = Form(""),
                            source: str = Form("bundled")) -> Response:
        values, load_error = _load_values_for_view(config_file)
        image, flash_source = _firmware_image(source)
        try:
            host = _device_settings().satellite_host
        except Exception:
            return await _render_device(
                request, values=values, error="Device settings are unavailable.", status_code=422
            )
        if confirm_host.strip() != host:
            return await _render_device(
                request, values=values, flash_backup=backup, flash_source=flash_source,
                error="Type the satellite host exactly to confirm the flash.", status_code=422
            )
        if not firmware_ota.BACKUP_NAME_RE.fullmatch(backup) or not (
            resolved_backup_dir / backup
        ).is_file():
            return await _render_device(
                request, values=values,
                error="The pre-flash backup was not found. Create and download it first.",
                status_code=422, flash_source=flash_source,
            )
        if firmware_ota.firmware_info(image) is None:
            return await _render_device(
                request, values=values, flash_backup=backup, flash_ready=True,
                flash_source=flash_source,
                error=f"No {flash_source} firmware image is available.", status_code=422,
            )
        result = await asyncio.to_thread(flash_image, host, image)
        if not result.ok:
            return await _render_device(
                request, values=values, error=result.message, status_code=502,
                flash_backup=backup, flash_ready=True, flash_source=flash_source,
            )
        return RedirectResponse(
            url=f"/device?flash=ok&backup={quote(backup)}",
            status_code=303,
            headers=_NO_STORE_HEADERS,
        )

    @app.get("/device/flash/backup/{name}")
    async def download_flash_backup(name: str) -> Response:
        if not firmware_ota.BACKUP_NAME_RE.fullmatch(name):
            return Response(status_code=404, headers=_NO_STORE_HEADERS)
        path = resolved_backup_dir / name
        if not path.is_file():
            return Response(status_code=404, headers=_NO_STORE_HEADERS)
        return FileResponse(
            path, media_type="application/zip", filename=name, headers=_NO_STORE_HEADERS
        )

    @app.post("/device/firmware/build")
    async def start_firmware_build() -> Response:
        started = await resolved_builder.start()
        payload = resolved_builder.status()
        payload.pop("logs", None)
        payload["started"] = started
        return JSONResponse(
            payload, status_code=202 if started else 409, headers=_NO_STORE_HEADERS
        )

    @app.post("/device/firmware/build/cancel")
    async def cancel_firmware_build() -> Response:
        cancelled = await resolved_builder.cancel()
        return JSONResponse(
            {"cancelled": cancelled},
            status_code=202 if cancelled else 409,
            headers=_NO_STORE_HEADERS,
        )

    @app.get("/device/firmware/build/status")
    async def firmware_build_status() -> JSONResponse:
        payload = resolved_builder.status()
        payload["artifact"] = _artifact_view(payload.get("artifact"))
        if payload.get("artifact"):
            payload["artifact"]["download_url"] = "/device/firmware/built/download"
        return JSONResponse(payload, headers=_NO_STORE_HEADERS)

    @app.get("/device/firmware/build/events")
    async def firmware_build_events(request: Request) -> Response:
        return StreamingResponse(
            _firmware_event_stream(request, resolved_builder),
            media_type="text/event-stream",
            headers={**_NO_STORE_HEADERS, "X-Accel-Buffering": "no"},
        )

    @app.get("/device/firmware/built/download")
    async def download_built_firmware() -> Response:
        path = resolved_built_firmware_path
        if not path.is_file() or path.stat().st_size <= 0:
            return Response(status_code=404, headers=_NO_STORE_HEADERS)
        return FileResponse(
            path,
            media_type="application/octet-stream",
            filename="firmware.ota.bin",
            headers=_NO_STORE_HEADERS,
        )

    @app.post("/device/{key:int}")
    async def device_change(request: Request, key: int, action: str = Form(""), value: str = Form(""), page: int = Form(1, ge=1)) -> Response:
        origin = request.headers.get("origin")
        if request.headers.get("sec-fetch-site") == "cross-site" or (origin and (urlsplit(origin).scheme, urlsplit(origin).netloc) != (request.url.scheme, request.url.netloc)):
            return Response(status_code=403, headers=_NO_STORE_HEADERS)
        try:
            await (device_set or set_device_control)(_device_settings(), key, action, value)
            status = "sent"
        except Exception:
            status = "failed"
        page_query = f"&page={page}" if page > 1 else ""
        return RedirectResponse(url=f"/device?status={status}{page_query}", status_code=303, headers=_NO_STORE_HEADERS)

    async def _render_voices(
        request: Request, *, values: Mapping[str, Mapping[str, Any]], downloaded: str = "",
        error: str | None = None, saved: bool = False, status_code: int = 200,
    ) -> Response:
        installed = list_installed_voices(resolved_voices_dir) if resolved_voices_dir else []
        available: list[str] = []
        if resolved_voices_dir is not None:
            try:
                async with httpx.AsyncClient() as client:
                    available = [
                        name
                        for name in await fetch_available_voices(client)
                        if name not in installed
                    ]
            except httpx.HTTPError:
                available = []
            available = sorted(set(available) | set(list_incomplete_voices(resolved_voices_dir)))
        installed_page = _page(installed, request, "installed_page")
        available_page = _page(available, request, "available_page")
        view_values = {section: dict(items) for section, items in values.items()}
        view_values["stt"]["languages"] = _join_list_field(view_values["stt"].get("languages"))
        tts_uri = str(values.get("tts", {}).get("uri", ""))
        return templates.TemplateResponse(
            request,
            "voices.html",
            {
                "active_page": "speech",
                "values": view_values,
                "secret_status": _secret_status(),
                "saved": saved,
                "installed": installed_page["items"],
                "available": available_page["items"],
                "installed_page": installed_page,
                "available_page": available_page,
                "current_voice": values.get("tts", {}).get("voice", ""),
                "tts_uri": tts_uri,
                "local_piper": tts_uri.startswith("tcp://"),
                "voices_dir": str(resolved_voices_dir) if resolved_voices_dir else "",
                "downloaded": downloaded,
                "error": error,
            },
            status_code=status_code, headers=_NO_STORE_HEADERS,
        )

    @app.get("/voices", response_class=HTMLResponse)
    async def voices_page(request: Request, downloaded: str = Query(""),
                          error: str = Query(""), saved: bool = False) -> Response:
        values, load_error = _load_values_for_view(config_file)
        return await _render_voices(request, values=values, downloaded=downloaded,
                                    error=error or load_error, saved=saved)

    @app.post("/settings/{scope}")
    async def save_scoped_settings(request: Request, scope: str) -> Response:
        fields = {
            "device": {"satellite_host": ("satellite", "host"), "satellite_port": ("satellite", "port"),
                       "ha_url": ("homeassistant", "url")},
            "voice": {"stt_uri": ("stt", "uri"), "stt_model": ("stt", "model"),
                      "stt_language": ("stt", "language"), "stt_languages": ("stt", "languages"),
                      "tts_uri": ("tts", "uri"),
                      "tts_voice": ("tts", "voice"), "tts_model": ("tts", "model"),
                      "tts_length_scale": ("tts", "length_scale")},
            "general": {"pi_agent_url": ("pi", "agent_url"),
                        "ha_only": ("homeassistant", "only"),
                        "reply_language": ("pi", "reply_language"),
                        "system_prompt": ("pi", "system_prompt"),
                        "on_words": ("homeassistant", "on_words"),
                        "off_words": ("homeassistant", "off_words"),
                        "open_words": ("homeassistant", "open_words"),
                        "close_words": ("homeassistant", "close_words"),
                        "generic_words": ("homeassistant", "generic_words"),
                        "output_sample_rate": ("service", "output_sample_rate"),
                        "silence_seconds": ("service", "silence_seconds"),
                        "speech_threshold": ("service", "speech_threshold"), "log_level": ("service", "log_level")},
            "home-assistant": {"ha_url": ("homeassistant", "url")},
            "ha-fastpath": {"ha_only": ("homeassistant", "only"),
                            "on_words": ("homeassistant", "on_words"),
                            "off_words": ("homeassistant", "off_words"),
                            "open_words": ("homeassistant", "open_words"),
                            "close_words": ("homeassistant", "close_words"),
                            "generic_words": ("homeassistant", "generic_words")},
            "advanced": {"output_sample_rate": ("service", "output_sample_rate"),
                         "silence_seconds": ("service", "silence_seconds"),
                         "speech_threshold": ("service", "speech_threshold"),
                         "log_level": ("service", "log_level")},
        }
        secrets = {"device": {"satellite_noise_psk": "SATELLITE_NOISE_PSK", "ha_token": "HASS_TOKEN"},
                   "voice": {"stt_api_key": "STT_API_KEY", "tts_api_key": "TTS_API_KEY"},
                   "general": {"llm_api_key": "LLM_API_KEY",
                               "tavily_api_key": "TAVILY_API_KEY",
                               "brave_search_api_key": "BRAVE_SEARCH_API_KEY"},
                   "home-assistant": {"ha_token": "HASS_TOKEN"}}
        if scope not in fields:
            return Response(status_code=404, headers=_NO_STORE_HEADERS)
        form = await request.form()
        values, load_error = _load_values_for_view(config_file)
        for name, (section, key) in fields[scope].items():
            if name in form and isinstance(form[name], str):
                values[section][key] = form[name]
        if scope == "general":
            values["pi"]["system_prompt"] = _prompt_override(
                values["pi"].get("system_prompt")
            )
        runtime = {"general": {"llm_url": "LLM_URL", "llm_model": "LLM_MODEL"}}
        updates = {key: form[name] for name, key in secrets.get(scope, {}).items()
                   if name in form and isinstance(form[name], str)}
        runtime_updates = {key: form[name] for name, key in runtime.get(scope, {}).items()
                           if name in form and isinstance(form[name], str)}
        try:
            if load_error:
                raise ConfigError(load_error)
            validate_env_values(updates)
            validate_env_values(runtime_updates)
            if scope in {"general", "device", "voice", "home-assistant", "ha-fastpath"}:
                # The satellite entrypoint loads only secrets from the env file.
                file_secrets = read_env_values(env_file)
                token = file_secrets.get("HASS_TOKEN", os.environ.get("HASS_TOKEN", ""))
                token = updates.get("HASS_TOKEN", "").strip() or token
                effective_mode = os.environ.get("HASS_ONLY", values["homeassistant"]["only"])
                if str(effective_mode).strip().lower() in ("true", "1", "yes", "on") and not token.strip():
                    raise ConfigError("HASS_TOKEN is required in Home Assistant-only mode")
            write_settings_toml(config_file, values)
            write_env_secrets(env_file, updates)
            write_env_runtime(env_file, runtime_updates)
        except ConfigError as exc:
            if scope == "device":
                return await _render_device(request, values=values, error=str(exc), status_code=422)
            if scope == "voice":
                return await _render_voices(request, values=values, error=str(exc), status_code=422)
            if scope in {"home-assistant", "ha-fastpath"}:
                return _render_settings(request, values=values, error=str(exc), status_code=422,
                                        page=scope)
            if scope == "advanced":
                return _render_settings(request, values=values, error=str(exc), status_code=422,
                                        page="advanced")
            return _render_settings(request, values=values, error=str(exc), status_code=422)
        return RedirectResponse(url={"device": "/device?saved=1", "voice": "/voices?saved=1",
                                     "general": "/?saved=1", "home-assistant": "/home-assistant?saved=1",
                                     "ha-fastpath": "/ha-fastpath?saved=1",
                                     "advanced": "/advanced?saved=1"}[scope], status_code=303,
                                headers=_NO_STORE_HEADERS)

    @app.post("/voices/preview")
    async def voices_preview(voice: str = Form("")) -> Response:
        if resolved_voices_dir is None or not _PIPER_VOICE_NAME.fullmatch(voice) or voice not in list_installed_voices(resolved_voices_dir):
            return Response("Voice is not installed", status_code=400, headers=_NO_STORE_HEADERS)
        values, _ = _load_values_for_view(config_file)
        uri = str(values["tts"]["uri"])
        if not uri.startswith("tcp://"):
            return Response("Local Piper is not selected", status_code=400, headers=_NO_STORE_HEADERS)
        if uri == Settings(satellite_host="localhost").tts_uri:
            uri = os.environ.get("PIPER_PREVIEW_URI", uri)
        settings = Settings(satellite_host="localhost", tts_uri=uri)
        try:
            audio = await WyomingTTS(settings).synthesize_raw("Hello, this is a voice preview.", voice=voice)
        except ServiceError:
            return Response("Piper preview failed", status_code=502, headers=_NO_STORE_HEADERS)
        return Response(_encode_wav(audio), media_type="audio/wav", headers=_NO_STORE_HEADERS)

    @app.post("/voices/download")
    async def voices_download(voice: str = Form(""), installed_page: int = Form(1, ge=1), available_page: int = Form(1, ge=1)) -> Response:
        page_query = (f"&installed_page={installed_page}" if installed_page > 1 else "") + (f"&available_page={available_page}" if available_page > 1 else "")
        if resolved_voices_dir is None:
            return RedirectResponse(
                url="/voices?error=" + quote("Voices directory is not configured") + page_query,
                status_code=303,
                headers=_NO_STORE_HEADERS,
            )
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(600.0)) as client:
                await download_piper_voice(resolved_voices_dir, voice, client=client)
        except ConfigError as exc:
            detail = str(exc)
        except httpx.HTTPError:
            detail = "Voice download failed (network error)"
        except OSError:
            detail = "Voice download failed (cannot write to voices directory)"
        else:
            return RedirectResponse(
                url="/voices?downloaded=" + quote(voice) + page_query,
                status_code=303,
                headers=_NO_STORE_HEADERS,
            )
        return RedirectResponse(
            url="/voices?error=" + quote(detail) + page_query,
            status_code=303,
            headers=_NO_STORE_HEADERS,
        )

    def _status_redirect() -> RedirectResponse:
        return RedirectResponse(url="/status", status_code=303, headers=_NO_STORE_HEADERS)

    @app.post("/session/send")
    async def session_send(request: Request, text: str = Form("")) -> Response:
        wants_json = _wants_json(request)
        message = text.strip()
        if not message:
            if wants_json:
                return JSONResponse({"ok": False, "error": "Message is required"}, status_code=400, headers=_NO_STORE_HEADERS)
            return _status_redirect()
        environ = dict(os.environ)
        environ.update(read_env_values(env_file))
        try:
            settings = load_settings(str(config_file), environ=environ)
        except ConfigError as exc:
            append_session_log(resolved_log_path, "ui_error", f"Config error: {exc}")
            if wants_json:
                return JSONResponse({"ok": False, "error": "Configuration error"}, status_code=500, headers=_NO_STORE_HEADERS)
            return _status_redirect()

        if not settings.pi_agent_url:
            append_session_log(resolved_log_path, "ui_error", "Pi agent is not configured")
            if wants_json:
                return JSONResponse({"ok": False, "error": "Pi agent is not configured"}, status_code=503, headers=_NO_STORE_HEADERS)
            return _status_redirect()
        append_session_log(resolved_log_path, "ui_prompt", message)
        chat = PiChat(settings.pi_agent_url, settings.request_timeout)
        try:
            reply = await chat.complete(message)
        except ServiceError as exc:
            append_session_log(resolved_log_path, "ui_error", f"Agent error: {exc}")
            if wants_json:
                return JSONResponse({"ok": False, "error": str(exc)}, status_code=502, headers=_NO_STORE_HEADERS)
            return _status_redirect()
        finally:
            await chat.aclose()
        append_session_log(resolved_log_path, "ui_response", reply)
        if wants_json:
            return JSONResponse({"ok": True, "reply": reply}, headers=_NO_STORE_HEADERS)
        return _status_redirect()

    @app.post("/session/reset")
    async def session_reset(request: Request) -> Response:
        wants_json = _wants_json(request)
        environ = dict(os.environ)
        environ.update(read_env_values(env_file))
        try:
            settings = load_settings(str(config_file), environ=environ)
        except ConfigError as exc:
            append_session_log(resolved_log_path, "ui_error", f"Config error: {exc}")
            if wants_json:
                return JSONResponse({"ok": False, "error": "Configuration error"}, status_code=500, headers=_NO_STORE_HEADERS)
            return _status_redirect()
        if not settings.pi_agent_url:
            append_session_log(resolved_log_path, "ui_error", "Pi agent is not configured")
            if wants_json:
                return JSONResponse({"ok": False, "error": "Pi agent is not configured"}, status_code=503, headers=_NO_STORE_HEADERS)
            return _status_redirect()
        chat = PiChat(settings.pi_agent_url, settings.request_timeout)
        try:
            session_id = await chat.reset()
        except ServiceError as exc:
            append_session_log(resolved_log_path, "ui_error", f"Agent error: {exc}")
            if wants_json:
                return JSONResponse({"ok": False, "error": str(exc)}, status_code=502, headers=_NO_STORE_HEADERS)
            return _status_redirect()
        finally:
            await chat.aclose()
        append_session_log(resolved_log_path, "ui_reset", session_id)
        if wants_json:
            return JSONResponse({"ok": True, "id": session_id}, headers=_NO_STORE_HEADERS)
        return _status_redirect()

    @app.post("/terminal/put")
    async def terminal_put(request: Request) -> Response:
        if not is_same_origin(request.headers.get("origin"), request.headers.get("host")):
            return JSONResponse({"error": "Invalid origin"}, status_code=403)
        limit = 10 * 1024 * 1024
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > 4 * ((limit + 2) // 3) + 4096:
                return JSONResponse({"error": "File too large"}, status_code=413)
        try:
            payload = json.loads(body)
            filename = payload["filename"]
            encoded = payload["data_base64"]
            if not isinstance(filename, str) or not isinstance(encoded, str):
                raise TypeError("Invalid fields")
            filename = Path(filename.replace("\\\\", "/")).name
            if filename in ("", ".", "..") or "\x00" in filename:
                raise ValueError("Invalid filename")
            data = base64.b64decode(encoded, validate=True)
        except (ValueError, KeyError, TypeError, binascii.Error):
            return JSONResponse({"error": "Invalid upload"}, status_code=400)
        if len(data) > limit:
            return JSONResponse({"error": "File too large"}, status_code=413)
        directory = Path(tempfile.mkdtemp(prefix="terminal-put-"))
        path = directory / filename
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as output:
                output.write(data)
        except OSError:
            path.unlink(missing_ok=True)
            directory.rmdir()
            return JSONResponse({"error": "Could not save file"}, status_code=400)
        return JSONResponse({"path": str(path), "filename": filename, "size": len(data)})

    @app.websocket("/terminal/ws")
    async def terminal_socket(websocket: WebSocket) -> None:
        if not is_same_origin(websocket.headers.get("origin"), websocket.headers.get("host")):
            await websocket.close(code=1008)
            return
        command = terminal_command if terminal_command is not None else DEFAULT_TERMINAL_COMMAND
        await serve_terminal(
            websocket,
            command=command,
            cwd=_terminal_working_directory(),
            env=_terminal_environment(),
        )

    @app.get("/status", response_class=HTMLResponse)
    async def status_page(
        request: Request,
        lines: int = Query(default=default_log_lines, ge=1, le=MAX_LOG_LINES),
    ) -> Response:
        logs = _get_logs(lines)
        session_turns = parse_session_turns(_get_logs(MAX_LOG_LINES))
        state, state_source = resolve_service_state(
            state_provider=state_provider,
            status_path=resolved_status_path,
            log_lines=logs,
        )
        session_page = _page(session_turns, request, "session_page", size=20, latest=True)
        context = {
            "active_page": "status",
            "session_page": session_page,
            "state": state.value if state is not None else "UNKNOWN",
            "state_source": state_source,
            "valid_states": valid_states,
            "session_turns": session_page["items"],
        }
        return templates.TemplateResponse(
            request,
            "status.html",
            context,
            headers=_NO_STORE_HEADERS,
        )

    @app.get("/session/turns")
    async def session_turns() -> JSONResponse:
        turns = parse_session_turns(_get_logs(MAX_LOG_LINES))[-20:]
        return JSONResponse({"turns": turns}, headers=_NO_STORE_HEADERS)

    @app.get("/session/events")
    async def session_events(request: Request) -> Response:
        return StreamingResponse(
            _session_event_stream(request, resolved_log_path),
            media_type="text/event-stream",
            headers={**_NO_STORE_HEADERS, "X-Accel-Buffering": "no"},
        )

    @app.get("/logs", response_class=HTMLResponse)
    async def logs_page(
        request: Request,
        lines: int = Query(default=default_log_lines, ge=1, le=MAX_LOG_LINES),
    ) -> Response:
        logs = _get_logs(lines)
        logs_pager = _page(logs, request, "log_page", size=20, latest=True)
        context = {
            "active_page": "logs",
            "logs_page": logs_pager,
            "logs": logs_pager["items"],
            "line_limit": lines,
        }
        return templates.TemplateResponse(
            request,
            "logs.html",
            context,
            headers=_NO_STORE_HEADERS,
        )

    @app.get("/api/settings")
    async def api_settings() -> JSONResponse:
        values, error = _load_values_for_view(config_file)
        payload: dict[str, Any] = {
            "settings": values,
            "secrets": _secret_status(),
        }
        if error is not None:
            payload["error"] = error
        return JSONResponse(payload, headers=_NO_STORE_HEADERS)

    @app.get("/api/voices")
    async def api_voices() -> JSONResponse:
        values, _ = _load_values_for_view(config_file)
        settings = Settings(
            satellite_host="localhost",
            stt_uri=str(values["stt"]["uri"]),
            stt_language=str(values["stt"]["language"]),
            tts_uri=str(values["tts"]["uri"]),
            tts_voice=str(values["tts"]["voice"]),
            request_timeout=_VOICE_DISCOVERY_TIMEOUT_SECONDS,
        )
        stt_languages = await WyomingSTT(settings).available_languages()
        tts_voices = await WyomingTTS(settings).available_voices()
        return JSONResponse(
            {
                "stt": {
                    "configured_language": settings.stt_language,
                    "languages": list(stt_languages),
                },
                "tts": {
                    "configured_voice": settings.tts_voice,
                    "voices": [
                        {
                            "name": item.name,
                            "languages": list(item.languages),
                            "speakers": list(item.speakers),
                        }
                        for item in tts_voices
                    ],
                },
            },
            headers=_NO_STORE_HEADERS,
        )

    @app.get("/api/status")
    async def api_status(
        lines: int = Query(default=default_log_lines, ge=1, le=MAX_LOG_LINES),
    ) -> JSONResponse:
        logs = _get_logs(lines)
        state, state_source = resolve_service_state(
            state_provider=state_provider,
            status_path=resolved_status_path,
            log_lines=logs,
        )
        return JSONResponse(
            {
                "state": state.value if state is not None else "UNKNOWN",
                "state_source": state_source,
                "valid_states": valid_states,
                "logs": logs,
            },
            headers=_NO_STORE_HEADERS,
        )

    return app


def build_parser(environ: Mapping[str, str] | None = None) -> argparse.ArgumentParser:
    """Build the CLI argument parser for the web UI server."""
    env = os.environ if environ is None else environ
    default_port = DEFAULT_UI_PORT
    raw_port = env.get("UI_PORT")
    if raw_port is not None and raw_port.strip().isdigit():
        default_port = int(raw_port.strip())

    parser = argparse.ArgumentParser(
        prog="ha-pi-voice-satellite-ui",
        description="Run the local configuration and status web UI for HA Pi Voice Satellite.",
    )
    parser.add_argument(
        "--host",
        default=env.get("UI_HOST", DEFAULT_UI_HOST),
        help=f"Bind address (default: {DEFAULT_UI_HOST}).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=default_port,
        help=f"Bind port (default: {DEFAULT_UI_PORT}).",
    )
    parser.add_argument(
        "--config",
        default=env.get("CONFIG_PATH", "satellite.toml"),
        help="Path to non-secret satellite.toml file.",
    )
    parser.add_argument(
        "--env-file",
        default=env.get("ENV_FILE", ".env"),
        help="Path to write-only .env secrets file (0600 permissions).",
    )
    parser.add_argument(
        "--log-file",
        default=env.get("LOG_FILE"),
        help="Optional path to service log file for the status page.",
    )
    parser.add_argument(
        "--status-file",
        default=env.get("STATUS_FILE"),
        help="Optional path to JSON status file containing service state.",
    )
    parser.add_argument(
        "--piper-voices-dir",
        default=env.get("PIPER_VOICES_DIR"),
        help="Optional directory with Piper voice files (enables the Voices page).",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    runner: Callable[[FastAPI, str, int], Any] | None = None,
) -> int:
    """CLI entrypoint for running the HA Pi Voice Satellite web UI."""
    parser = build_parser(environ=environ)
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        code = exc.code
        return code if isinstance(code, int) else 1

    app = create_app(
        config_path=args.config,
        env_path=args.env_file,
        log_path=args.log_file,
        status_path=args.status_file,
        piper_voices_dir=args.piper_voices_dir,
        restart_service=satellite_restarter(),
    )
    if runner is not None:
        runner(app, args.host, args.port)
    else:
        uvicorn.run(app, host=args.host, port=args.port)
    return 0


__all__ = [
    "DEFAULT_LOG_LINES",
    "DEFAULT_UI_HOST",
    "DEFAULT_UI_PORT",
    "LOG_LEVEL_CHOICES",
    "LogRingHandler",
    "MAX_LOG_LINES",
    "build_parser",
    "create_app",
    "main",
    "read_last_log_lines",
    "resolve_service_state",
    "satellite_restarter",
]

if __name__ == "__main__":
    raise SystemExit(main())
