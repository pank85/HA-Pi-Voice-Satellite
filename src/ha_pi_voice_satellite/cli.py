"""Command-line entrypoint for Hermes Voice Satellite."""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, TextIO
from urllib.parse import urlsplit

import httpx

from . import __version__
from .config import ConfigError, Settings, load_settings
from .ha_cache import HAEntityCache, cache_path_for_config
from .ha_fastpath import HAFastPath, HAKeywords, fetch_entity_aliases
from .keywords import CLOSE_WORDS, GENERIC_WORDS, OFF_WORDS, ON_WORDS, OPEN_WORDS
from .pipeline import ConversationPipeline
from .satellite import (
    LOGGER_NAME,
    SatelliteService,
    UnsupportedDeviceError,
    configure_logging,
    log_event,
)
from .services import LiteLLMSTT, LiteLLMTTS, WyomingSTT, WyomingTTS
from .pi_client import PiChat

_LOGGER = logging.getLogger(LOGGER_NAME)


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="ha-pi-voice-satellite",
        description=(
            "Bridge an ESPHome voice satellite directly to local Wyoming STT/TTS "
            "and an embedded Pi agent over the ESPHome native API (no Home Assistant)."
        ),
    )
    parser.add_argument(
        "--config",
        metavar="PATH",
        default=None,
        help="Path to optional TOML configuration file (non-secret settings only).",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    return parser


def _make_stt(settings: Settings) -> Any:
    """Pick the STT adapter from the URI scheme: tcp:// = Wyoming, http(s):// = LiteLLM."""
    if urlsplit(settings.stt_uri).scheme in ("http", "https"):
        return LiteLLMSTT(settings)
    return WyomingSTT(settings)


def _make_tts(settings: Settings) -> Any:
    """Pick the TTS adapter from the URI scheme: tcp:// = Wyoming, http(s):// = LiteLLM."""
    if urlsplit(settings.tts_uri).scheme in ("http", "https"):
        return LiteLLMTTS(settings)
    return WyomingTTS(settings)


def _default_http_client(settings: Settings) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=httpx.Timeout(settings.request_timeout),
        follow_redirects=False,
    )


def _ha_keywords(settings: Settings) -> HAKeywords:
    """Build the fast-path keyword sets, falling back to the built-in defaults."""
    return HAKeywords(
        on_words=ON_WORDS if settings.ha_on_words is None else settings.ha_on_words,
        off_words=OFF_WORDS if settings.ha_off_words is None else settings.ha_off_words,
        open_words=OPEN_WORDS if settings.ha_open_words is None else settings.ha_open_words,
        close_words=CLOSE_WORDS if settings.ha_close_words is None else settings.ha_close_words,
        generic_words=(
            GENERIC_WORDS if settings.ha_generic_words is None else frozenset(settings.ha_generic_words)
        ),
    )


def _install_signal_handlers(
    loop: asyncio.AbstractEventLoop,
    stop_event: asyncio.Event,
) -> list[signal.Signals]:
    installed: list[signal.Signals] = []
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _on_signal, sig, stop_event)
            installed.append(sig)
        except (NotImplementedError, RuntimeError, ValueError):
            continue
    return installed


def _on_signal(sig: signal.Signals, stop_event: asyncio.Event) -> None:
    log_event(
        _LOGGER,
        logging.INFO,
        "shutdown_signal_received",
        stage="shutdown",
        reason=sig.name,
    )
    stop_event.set()


async def run_service(
    settings: Settings,
    *,
    stop_event: asyncio.Event | None = None,
    http_client_factory: Callable[[Settings], httpx.AsyncClient] | None = None,
    service_factory: Callable[[Settings, ConversationPipeline], Any] | None = None,
    install_signals: bool = True,
    cache_path: str | Path | None = None,
) -> None:
    """Wire adapters, manage CLI-owned HTTP client lifetime, and run SatelliteService."""
    event = stop_event if stop_event is not None else asyncio.Event()
    loop = asyncio.get_running_loop()
    installed_signals = (
        _install_signal_handlers(loop, event) if install_signals else []
    )
    http_client = (http_client_factory or _default_http_client)(settings)

    try:
        stt = _make_stt(settings)
        chat = PiChat(settings.pi_agent_url, settings.request_timeout, http_client=http_client)
        tts = _make_tts(settings)
        fastpath = None
        if settings.ha_url and settings.ha_token:
            ha_url: str = settings.ha_url
            ha_token: str = settings.ha_token
            cache = (
                HAEntityCache(
                    cache_path,
                    ha_url,
                    ha_token,
                    http_client=http_client,
                    registry_aliases=lambda: fetch_entity_aliases(ha_url, ha_token),
                )
                if cache_path is not None
                else None
            )
            fastpath = HAFastPath(
                ha_url,
                ha_token,
                http_client=http_client,
                keywords=_ha_keywords(settings),
                registry_aliases=lambda: fetch_entity_aliases(ha_url, ha_token),
                entity_provider=cache.entities if cache is not None else None,
            )
        pipeline = ConversationPipeline(
            stt,
            chat,
            tts,
            language=settings.reply_language,
            fastpath=fastpath,
            ha_only=settings.ha_only,
            system_prompt=settings.system_prompt,
        )
        service = (
            service_factory(settings, pipeline)
            if service_factory is not None
            else SatelliteService(settings, pipeline)
        )
        log_event(
            _LOGGER,
            logging.INFO,
            "service_starting",
            stage="startup",
            host=settings.satellite_host,
            port=settings.satellite_port,
            sample_rate=settings.output_sample_rate,
        )
        await service.run(event)
        log_event(
            _LOGGER,
            logging.INFO,
            "service_stopped",
            stage="shutdown",
        )
    finally:
        for sig in installed_signals:
            try:
                loop.remove_signal_handler(sig)
            except (NotImplementedError, RuntimeError, ValueError):
                pass
        await http_client.aclose()


def main(
    argv: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    stderr: TextIO | None = None,
    runner: Callable[[Settings], Any] | None = None,
) -> int:
    """CLI entrypoint returning process exit code."""
    err_stream = stderr if stderr is not None else sys.stderr
    parser = build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        code = exc.code
        return code if isinstance(code, int) else 1

    try:
        settings = load_settings(config_path=args.config, environ=environ)
    except ConfigError as exc:
        err_stream.write(f"Configuration error: {exc}\n")
        return 2

    configure_logging(settings.log_level, stream=err_stream)

    try:
        if runner is not None:
            result = runner(settings)
            if asyncio.iscoroutine(result):
                asyncio.run(result)
        else:
            asyncio.run(
                run_service(
                    settings,
                    cache_path=cache_path_for_config(args.config) if args.config else None,
                )
            )
    except KeyboardInterrupt:
        log_event(
            _LOGGER,
            logging.INFO,
            "service_interrupted",
            stage="shutdown",
            reason="KeyboardInterrupt",
        )
        return 0
    except UnsupportedDeviceError as exc:
        err_stream.write(f"Compatibility error: {exc}\n")
        return 1
    except Exception as exc:
        log_event(
            _LOGGER,
            logging.ERROR,
            "service_fatal_error",
            stage="runtime",
            error_type=type(exc).__name__,
        )
        err_stream.write(f"Fatal error: {type(exc).__name__}\n")
        return 1

    return 0


__all__ = ["build_parser", "main", "run_service"]
