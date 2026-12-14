"""Tests for the FastAPI configuration and status web UI."""

from __future__ import annotations

import json
import asyncio
import re
import signal
import stat
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest

from ha_pi_voice_satellite.config import ConfigError, load_settings, write_settings_toml
from ha_pi_voice_satellite.satellite import SatelliteState
from ha_pi_voice_satellite.services import TtsVoiceInfo, WyomingSTT, WyomingTTS
from ha_pi_voice_satellite.ui import (
    DEFAULT_UI_HOST,
    DEFAULT_UI_PORT,
    _session_event_stream,
    build_parser,
    create_app,
    main,
    parse_session_turns,
    satellite_restarter,
)


def _valid_form(**overrides: str) -> dict[str, str]:
    payload = {
        "satellite_host": "192.0.2.10",
        "satellite_port": "6053",
        "stt_uri": "tcp://127.0.0.1:10300",
        "stt_model": "small",
        "stt_language": "el",
        "tts_uri": "tcp://127.0.0.1:10200",
        "tts_voice": "el_GR-rapunzelina-medium",
        "tts_length_scale": "1.15",
        "pi_agent_url": "http://127.0.0.1:8091",
        "reply_language": "el",
        "llm_model": "gpt-test",
        "llm_url": "https://model.example/v1",
        "output_sample_rate": "48000",
        "silence_seconds": "0.9",
        "speech_threshold": "600",
        "log_level": "INFO",
        "llm_api_key": "",
        "satellite_noise_psk": "",
    }
    payload.update(overrides)
    return payload


async def test_conversation_page_renders_agent_fields_without_other_sections(tmp_path: Path) -> None:
    app = create_app(
        config_path=tmp_path / "satellite.toml",
        env_path=tmp_path / ".env",
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        resp = await client.get("/")

    assert resp.status_code == 200
    assert resp.headers.get("cache-control") == "no-store"
    html = resp.text
    for field_name in ("pi_agent_url", "reply_language", "llm_url", "llm_model", "llm_api_key", "system_prompt", "tavily_api_key", "brave_search_api_key"):
        assert f'name="{field_name}"' in html
    for field_name in ("satellite_host", "ha_url", "ha_token", "on_words", "output_sample_rate", "silence_seconds", "speech_threshold", "log_level"):
        assert f'name="{field_name}"' not in html
    assert 'action="/settings/general"' in html


async def test_api_voices_reports_discovered_capabilities(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_path = tmp_path / "satellite.toml"
    env_path = tmp_path / ".env"
    write_settings_toml(
        cfg_path,
        {
            "satellite": {"host": "192.0.2.10"},
            "stt": {"uri": "tcp://192.0.2.20:10300", "language": "el"},
            "tts": {"uri": "tcp://192.0.2.20:10200", "voice": "configured-voice"},
        },
    )
    queried: list[str] = []

    async def fake_languages(self: WyomingSTT) -> tuple[str, ...]:
        queried.append(self._settings.stt_uri)
        return ("el", "en")

    async def fake_voices(self: WyomingTTS) -> tuple[TtsVoiceInfo, ...]:
        queried.append(self._settings.tts_uri)
        return (TtsVoiceInfo(name="v1", languages=("el_GR",), speakers=("s1",)),)

    monkeypatch.setattr(WyomingSTT, "available_languages", fake_languages)
    monkeypatch.setattr(WyomingTTS, "available_voices", fake_voices)

    app = create_app(config_path=cfg_path, env_path=env_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        resp = await client.get("/api/voices")

    assert resp.status_code == 200
    assert resp.headers.get("cache-control") == "no-store"
    assert resp.json() == {
        "stt": {"configured_language": "el", "languages": ["el", "en"]},
        "tts": {
            "configured_voice": "configured-voice",
            "voices": [{"name": "v1", "languages": ["el_GR"], "speakers": ["s1"]}],
        },
    }
    assert queried == ["tcp://192.0.2.20:10300", "tcp://192.0.2.20:10200"]


async def test_settings_post_round_trip_and_secret_redaction(tmp_path: Path) -> None:
    cfg_path = tmp_path / "satellite.toml"
    env_path = tmp_path / ".env"

    # Seed a non-form setting (request_timeout) to verify UI preserves it on save.
    write_settings_toml(
        cfg_path,
        {
            "satellite": {"host": "192.0.2.1"},
            "service": {"request_timeout": 90.0},
        },
    )

    api_secret = "sk-top-secret-pi-key-98765"
    psk_secret = "super+secret+noise+psk=="

    app = create_app(config_path=cfg_path, env_path=env_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        follow_redirects=False,
    ) as client:
        post_resp = await client.post(
            "/settings",
            data=_valid_form(
                satellite_host="192.0.2.77",
                stt_model="medium",
                stt_language="en",
                tts_voice="en_US-lessac-medium",
                tts_length_scale="1.05",
                output_sample_rate="48000",
                silence_seconds="1.2",
                speech_threshold="750",
                log_level="DEBUG",
                llm_api_key=api_secret,
                satellite_noise_psk=psk_secret,
            ),
        )
        assert post_resp.status_code == 303
        assert post_resp.headers["location"] == "/?saved=1"

        # Verify satellite.toml round-trips via Settings and has NO secrets.
        toml_raw = cfg_path.read_text(encoding="utf-8")
        assert api_secret not in toml_raw
        assert psk_secret not in toml_raw

        settings = load_settings(
            config_path=str(cfg_path),
            environ={"LLM_API_KEY": api_secret, "SATELLITE_NOISE_PSK": psk_secret},
        )
        assert settings.satellite_host == "192.0.2.77"
        assert settings.stt_model == "medium"
        assert settings.stt_language == "en"
        assert settings.tts_voice == "en_US-lessac-medium"
        assert settings.tts_length_scale == 1.05
        assert settings.output_sample_rate == 48000
        assert settings.silence_seconds == 1.2
        assert settings.speech_threshold == 750
        assert settings.log_level == "DEBUG"
        assert settings.request_timeout == 90.0

        # Verify .env has mode 0600 and stores the secrets.
        assert stat.S_IMODE(env_path.stat().st_mode) == 0o600
        env_raw = env_path.read_text(encoding="utf-8")
        assert f"LLM_API_KEY={api_secret}" in env_raw
        assert "LLM_MODEL=gpt-test" in env_raw
        assert "LLM_URL=https://model.example/v1" in env_raw
        assert f"SATELLITE_NOISE_PSK={psk_secret}" in env_raw

        # Verify HTML and JSON endpoints NEVER render secrets back.
        page_resp = await client.get("/?saved=1")
        assert page_resp.status_code == 200
        assert api_secret not in page_resp.text
        assert psk_secret not in page_resp.text
        assert "Settings saved." in page_resp.text
        assert "192.0.2.77" in (await client.get("/device")).text
        assert "configured" in page_resp.text

        api_resp = await client.get("/api/settings")
        assert api_resp.status_code == 200
        assert api_secret not in api_resp.text
        assert psk_secret not in api_resp.text
        body = api_resp.json()
        assert body["settings"]["satellite"]["host"] == "192.0.2.77"
        assert body["settings"]["stt"]["model"] == "medium"
        assert body["settings"]["tts"]["length_scale"] == 1.05
        assert body["secrets"] == {
            "LLM_API_KEY": True,
            "SATELLITE_NOISE_PSK": True,
            "STT_API_KEY": False,
        "TTS_API_KEY": False,
            "HASS_TOKEN": False,
        }

        # Saving again with empty secret inputs must preserve existing secrets.
        second_post = await client.post(
            "/settings",
            data=_valid_form(satellite_host="192.0.2.88", llm_api_key="", satellite_noise_psk=""),
        )
        assert second_post.status_code == 303
        env_after = env_path.read_text(encoding="utf-8")
        assert f"LLM_API_KEY={api_secret}" in env_after
        assert f"SATELLITE_NOISE_PSK={psk_secret}" in env_after


async def test_settings_post_validation_error_never_echoes_secrets(tmp_path: Path) -> None:
    cfg_path = tmp_path / "satellite.toml"
    env_path = tmp_path / ".env"
    app = create_app(config_path=cfg_path, env_path=env_path)

    leaked_api = "sk-must-never-appear-in-error-page"
    leaked_psk = "psk-must-never-appear-in-error-page"

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        resp = await client.post(
            "/settings",
            data=_valid_form(
                stt_uri="ftp://127.0.0.1:10300",  # invalid scheme, must be tcp:// or http(s)://
                llm_api_key=leaked_api,
                satellite_noise_psk=leaked_psk,
            ),
        )

    assert resp.status_code == 422
    assert "Configuration error:" in resp.text
    assert "stt_uri" in resp.text
    assert leaked_api not in resp.text
    assert leaked_psk not in resp.text
    assert not cfg_path.exists()
    assert not env_path.exists()


async def test_settings_post_invalid_secret_control_char_aborts_before_toml_write(tmp_path: Path) -> None:
    cfg_path = tmp_path / "satellite.toml"
    env_path = tmp_path / ".env"
    app = create_app(config_path=cfg_path, env_path=env_path)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        resp = await client.post(
            "/settings",
            data=_valid_form(llm_api_key="bad-key\nEXTRA=1"),
        )

    assert resp.status_code == 422
    assert "bad-key" not in resp.text
    assert not cfg_path.exists()
    assert not env_path.exists()


@pytest.mark.parametrize("state", list(SatelliteState))
async def test_status_endpoints_report_satellite_state_enum_and_logs(
    tmp_path: Path,
    state: SatelliteState,
) -> None:
    log_path = tmp_path / "satellite.log"
    log_lines = [
        json.dumps({"event": f"line_{i:02d}", "state": "idle"}) for i in range(1, 11)
    ]
    log_path.write_text("\n".join(log_lines) + "\n", encoding="utf-8")

    app = create_app(
        config_path=tmp_path / "satellite.toml",
        env_path=tmp_path / ".env",
        log_path=log_path,
        state_provider=lambda: state,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        html_resp = await client.get("/status?lines=3")
        logs_resp = await client.get("/logs?lines=3")
        api_resp = await client.get("/api/status?lines=3")
        health_resp = await client.get("/healthz")

    assert health_resp.status_code == 200
    assert health_resp.json() == {"status": "ok"}

    assert html_resp.status_code == 200
    assert state.value in html_resp.text
    assert "Service State" in html_resp.text
    assert "Conversation" in html_resp.text
    assert '<pre class="logs">' not in html_resp.text
    assert "line_10" not in html_resp.text
    assert "line_08" not in html_resp.text
    assert '<button type="submit">restart' not in html_resp.text.lower()

    assert logs_resp.status_code == 200
    assert logs_resp.headers.get("cache-control") == "no-store"
    assert "line_10" in logs_resp.text
    assert "line_08" in logs_resp.text
    assert "line_01" not in logs_resp.text
    assert "line_07" not in logs_resp.text

    assert api_resp.status_code == 200
    payload = api_resp.json()
    assert payload["state"] == state.value
    assert payload["state_source"] == "live"
    assert payload["valid_states"] == [s.value for s in SatelliteState]
    assert len(payload["logs"]) == 3
    assert "line_10" in payload["logs"][-1]


async def test_status_page_renders_session_prompt_and_response(tmp_path: Path) -> None:
    log_path = tmp_path / "satellite.log"
    log_path.write_text(
        "\n".join(
            [
                json.dumps({"event": "turn_started", "state": "capturing"}),
                json.dumps({"event": "stt_transcript", "stage": "stt", "text": "Τι ώρα είναι;"}),
                json.dumps({"event": "pi_response", "stage": "pi", "text": "Είναι 18:30."}),
                json.dumps({"event": "playback_completed"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    app = create_app(
        config_path=tmp_path / "satellite.toml",
        env_path=tmp_path / ".env",
        log_path=log_path,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        resp = await client.get("/status")

    assert resp.status_code == 200
    assert "Conversation" in resp.text
    assert "Τι ώρα είναι;" in resp.text
    assert "Είναι 18:30." in resp.text
    assert 'msg-user' in resp.text
    assert 'msg-assistant' in resp.text
    assert 'data-session-page=' in resp.text
    assert "EventSource('/session/events')" in resp.text
    assert "'session-update'" in resp.text


async def test_session_turns_api_returns_parsed_conversation(tmp_path: Path) -> None:
    log_path = tmp_path / "satellite.log"
    log_path.write_text(
        "\n".join(
            [
                json.dumps({"event": "ui_prompt", "text": "Γεια σου"}),
                json.dumps({"event": "ui_response", "text": "Γεια!"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    app = create_app(
        config_path=tmp_path / "satellite.toml",
        env_path=tmp_path / ".env",
        log_path=log_path,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        resp = await client.get("/session/turns")

    assert resp.status_code == 200
    assert resp.headers.get("cache-control") == "no-store"
    assert resp.json()["turns"] == [
        {"role": "user", "text": "Γεια σου"},
        {"role": "assistant", "text": "Γεια!"},
    ]


async def test_session_event_stream_signals_log_changes(tmp_path: Path) -> None:
    log_path = tmp_path / "satellite.log"
    log_path.write_text("one\n", encoding="utf-8")

    class ConnectedRequest:
        async def is_disconnected(self) -> bool:
            return False

    stream = _session_event_stream(ConnectedRequest(), log_path, poll_interval=0.01)
    assert await anext(stream) == "retry: 3000\n\n"
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write("two\n")
    event = await asyncio.wait_for(anext(stream), timeout=2)
    assert event == "event: session-update\ndata: refresh\n\n"
    await stream.aclose()


async def test_status_page_has_chat_terminal_view_switch(tmp_path: Path) -> None:
    app = create_app(
        config_path=tmp_path / "satellite.toml",
        env_path=tmp_path / ".env",
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        resp = await client.get("/status")

    assert resp.status_code == 200
    html = resp.text
    assert html.count('id="chat-transcript"') == 1
    assert 'id="chat-view-switch"' in html
    assert 'role="group" aria-label="Conversation view"' in html
    assert 'data-view="chat" aria-pressed="true"' in html
    assert 'data-view="terminal" aria-pressed="false"' in html
    assert 'aria-controls="chat-transcript"' in html
    assert 'aria-controls="pi-terminal"' in html
    # The terminal view is a real PTY-backed Pi CLI, not a styled transcript.
    assert '<div class="terminal-chrome" id="terminal-chrome" aria-hidden="true">' in html
    assert 'id="pi-terminal"' in html
    assert 'id="terminal-reconnect"' in html
    assert 'src="/static/xterm.js' in html
    assert 'src="/static/addon-fit.js' in html
    assert '/static/xterm.css' in html
    assert '/terminal/ws' in html
    assert "ha-pi-conversation-view" in html
    assert "localStorage" in html


async def test_static_terminal_assets_are_served(tmp_path: Path) -> None:
    app = create_app(
        config_path=tmp_path / "satellite.toml",
        env_path=tmp_path / ".env",
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        xterm = await client.get("/static/xterm.js")
        styles = await client.get("/static/xterm.css")

    assert xterm.status_code == 200
    assert "Terminal" in xterm.text
    assert styles.status_code == 200
    assert ".xterm" in styles.text


async def test_logs_page_renders_logs_with_active_nav_and_no_store(tmp_path: Path) -> None:
    log_path = tmp_path / "satellite.log"
    log_path.write_text(
        "\n".join(json.dumps({"event": f"entry_{i:02d}"}) for i in range(1, 6)) + "\n",
        encoding="utf-8",
    )
    app = create_app(
        config_path=tmp_path / "satellite.toml",
        env_path=tmp_path / ".env",
        log_path=log_path,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        resp = await client.get("/logs?lines=2")

    assert resp.status_code == 200
    assert resp.headers.get("cache-control") == "no-store"
    assert "entry_05" in resp.text
    assert "entry_04" in resp.text
    assert "entry_03" not in resp.text
    assert '<a href="/logs" class="active" aria-current="page">Logs</a>' in resp.text


async def test_logs_page_shows_empty_state(tmp_path: Path) -> None:
    app = create_app(
        config_path=tmp_path / "satellite.toml",
        env_path=tmp_path / ".env",
        log_provider=lambda _limit: [],
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        resp = await client.get("/logs")

    assert resp.status_code == 200
    assert "No log lines available yet." in resp.text
    assert '<pre class="logs">' not in resp.text


def test_parse_session_turns_skips_noise_and_keeps_order() -> None:
    lines = [
        "not json",
        json.dumps({"event": "turn_started"}),
        json.dumps({"event": "stt_transcript", "text": "  γεια  "}),
        json.dumps({"event": "pi_response", "text": ""}),
        json.dumps({"event": "pi_response", "text": "γεια σου"}),
        json.dumps({"event": "stt_transcript", "text": "τι κανεις"}),
        "{broken",
    ]
    assert parse_session_turns(lines) == [
        {"role": "user", "text": "γεια"},
        {"role": "assistant", "text": "γεια σου"},
        {"role": "user", "text": "τι κανεις"},
    ]


def test_parse_session_turns_clears_after_ui_reset() -> None:
    lines = [
        json.dumps({"event": "ui_prompt", "text": "old question"}),
        json.dumps({"event": "ui_response", "text": "old answer"}),
        json.dumps({"event": "ui_reset", "text": "session-2"}),
        json.dumps({"event": "ui_prompt", "text": "new question"}),
        json.dumps({"event": "ui_response", "text": "new answer"}),
    ]
    assert parse_session_turns(lines) == [
        {"role": "user", "text": "new question"},
        {"role": "assistant", "text": "new answer"},
    ]


async def test_status_reads_state_from_status_file_and_logs_fallback(tmp_path: Path) -> None:
    status_file = tmp_path / "status.json"
    log_file = tmp_path / "satellite.log"
    log_file.write_text(
        json.dumps({"event": "turn_started", "state": "capturing"}) + "\n",
        encoding="utf-8",
    )

    # 1. Fallback to logs when status file does not exist.
    app = create_app(
        config_path=tmp_path / "satellite.toml",
        env_path=tmp_path / ".env",
        log_path=log_file,
        status_path=status_file,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        resp_logs = await client.get("/api/status")
        assert resp_logs.json()["state"] == SatelliteState.CAPTURING.value
        assert resp_logs.json()["state_source"] == "logs"

        # 2. Status file takes precedence over logs.
        status_file.write_text(json.dumps({"state": "playing"}), encoding="utf-8")
        resp_file = await client.get("/api/status")
        assert resp_file.json()["state"] == SatelliteState.PLAYING.value
        assert resp_file.json()["state_source"] == "status_file"


def test_ui_cli_defaults_to_loopback_host() -> None:
    parser = build_parser(environ={})
    args = parser.parse_args([])
    assert args.host == DEFAULT_UI_HOST == "127.0.0.1"
    assert args.port == DEFAULT_UI_PORT == 8080

    seen: list[tuple[str, int]] = []

    def _runner(_app: Any, host: str, port: int) -> None:
        seen.append((host, port))

    code = main([], environ={}, runner=_runner)
    assert code == 0
    assert seen == [("127.0.0.1", 8080)]

    seen.clear()
    code_override = main(
        ["--host", "127.0.0.1", "--port", "9090"],
        environ={},
        runner=_runner,
    )
    assert code_override == 0
    assert seen == [("127.0.0.1", 9090)]


async def test_session_send_uses_pi_agent_and_logs(tmp_path: Path, monkeypatch) -> None:
    from ha_pi_voice_satellite import ui as ui_module

    cfg_path = tmp_path / "satellite.toml"
    env_path = tmp_path / ".env"
    log_path = tmp_path / "satellite.log"
    write_settings_toml(
        cfg_path,
        {"satellite": {"host": "192.0.2.1"}, "pi": {"agent_url": "http://agent:8091"}},
    )
    env_path.write_text("LLM_API_KEY=test-api-key\n", encoding="utf-8")
    log_path.write_text("", encoding="utf-8")

    calls: dict[str, Any] = {}

    class FakeChat:
        def __init__(self, base_url, timeout, http_client=None) -> None:
            calls["base_url"] = base_url

        async def complete(self, text: str, *, system: str | None = None) -> str:
            calls["text"] = text
            return "Η απάντηση"

        async def aclose(self) -> None:
            calls["closed"] = True

    monkeypatch.setattr(ui_module, "PiChat", FakeChat)

    app = create_app(config_path=cfg_path, env_path=env_path, log_path=log_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        follow_redirects=False,
    ) as client:
        resp = await client.post("/session/send", data={"text": "γεια σου"})
        blank = await client.post("/session/send", data={"text": "  "})

    assert resp.status_code == 303
    assert blank.status_code == 303
    assert calls == {"base_url": "http://agent:8091", "text": "γεια σου", "closed": True}
    turns = parse_session_turns(log_path.read_text(encoding="utf-8").splitlines())
    assert [(turn["role"], turn["text"]) for turn in turns] == [
        ("user", "γεια σου"),
        ("assistant", "Η απάντηση"),
    ]
    assert all(turn.get("timestamp") for turn in turns)


async def test_session_routes_json_chat_and_reset(tmp_path: Path, monkeypatch) -> None:
    from ha_pi_voice_satellite import ui as ui_module
    from ha_pi_voice_satellite.services import ServiceError

    cfg_path = tmp_path / "satellite.toml"
    env_path = tmp_path / ".env"
    log_path = tmp_path / "satellite.log"
    write_settings_toml(
        cfg_path,
        {"satellite": {"host": "192.0.2.1"}, "pi": {"agent_url": "http://agent:8091"}},
    )
    env_path.write_text("LLM_API_KEY=test-api-key\n", encoding="utf-8")
    log_path.write_text("", encoding="utf-8")

    class FakeChat:
        def __init__(self, base_url, timeout, http_client=None) -> None:
            pass

        async def complete(self, text: str, *, system: str | None = None) -> str:
            if text == "fail":
                raise ServiceError("Pi agent request failed", stage="pi")
            return f"reply to {text}"

        async def reset(self) -> str:
            return "session-2"

        async def aclose(self) -> None:
            pass

    monkeypatch.setattr(ui_module, "PiChat", FakeChat)
    app = create_app(config_path=cfg_path, env_path=env_path, log_path=log_path)
    json_headers = {"Accept": "application/json"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        follow_redirects=False,
    ) as client:
        ok = await client.post("/session/send", data={"text": "hello"}, headers=json_headers)
        failed = await client.post("/session/send", data={"text": "fail"}, headers=json_headers)
        blank = await client.post("/session/send", data={"text": "  "}, headers=json_headers)
        reset = await client.post("/session/reset", headers=json_headers)
        reset_form = await client.post("/session/reset")

    assert ok.status_code == 200
    assert ok.json() == {"ok": True, "reply": "reply to hello"}
    assert failed.status_code == 502
    assert failed.json() == {"ok": False, "error": "Pi agent request failed"}
    assert blank.status_code == 400
    assert blank.json() == {"ok": False, "error": "Message is required"}
    assert reset.status_code == 200
    assert reset.json() == {"ok": True, "id": "session-2"}
    assert reset_form.status_code == 303
    raw = log_path.read_text(encoding="utf-8").splitlines()
    assert any(json.loads(line).get("event") == "ui_reset" for line in raw)
    assert parse_session_turns(raw) == []


def test_piper_voice_urls_validate_names() -> None:
    from ha_pi_voice_satellite.ui import piper_voice_urls

    assert piper_voice_urls("el_GR-joy-medium") == [
        "https://huggingface.co/rhasspy/piper-voices/resolve/main/el/el_GR/joy/medium/el_GR-joy-medium.onnx",
        "https://huggingface.co/rhasspy/piper-voices/resolve/main/el/el_GR/joy/medium/el_GR-joy-medium.onnx.json",
    ]
    for bad in ("../../etc/passwd", "el_GR-joy", "el_GR-joy-medium/../x", "", "EL_en-joy-medium", "el_GR-joy-ultra"):
        with pytest.raises(ConfigError):
            piper_voice_urls(bad)


async def test_voice_download_writes_files_atomically(tmp_path: Path) -> None:
    from ha_pi_voice_satellite.ui import download_piper_voice, list_installed_voices

    def handler(request: httpx.Request) -> httpx.Response:
        body = b"onnx-bytes" if request.url.path.endswith(".onnx") else b"{}"
        return httpx.Response(200, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        written = await download_piper_voice(tmp_path, "el_GR-joy-medium", client=client)
        again = await download_piper_voice(tmp_path, "el_GR-joy-medium", client=client)

    assert written == ["el_GR-joy-medium.onnx", "el_GR-joy-medium.onnx.json"]
    assert again == written
    assert list_installed_voices(tmp_path) == ["el_GR-joy-medium"]
    assert (tmp_path / "el_GR-joy-medium.onnx").read_bytes() == b"onnx-bytes"
    assert not list(tmp_path.glob("*.part"))


async def test_voice_download_rejects_bad_name_before_writing(tmp_path: Path) -> None:
    from ha_pi_voice_satellite.ui import download_piper_voice

    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200))) as client:
        with pytest.raises(ConfigError):
            await download_piper_voice(tmp_path, "../../evil", client=client)
    assert list(tmp_path.iterdir()) == []


async def test_voices_page_lists_and_download_route(tmp_path: Path, monkeypatch) -> None:
    from ha_pi_voice_satellite import ui as ui_module

    (tmp_path / "el_GR-joy-medium.onnx").write_bytes(b"x")
    calls: list[str] = []

    async def fake_download(voices_dir, name, *, client):
        calls.append(name)
        return [f"{name}.onnx"]

    async def fake_catalog(client, language="el_GR", *, now=None):
        return ["el_GR-joy-medium", "el_GR-nova-high"]

    monkeypatch.setattr(ui_module, "download_piper_voice", fake_download)
    monkeypatch.setattr(ui_module, "fetch_available_voices", fake_catalog)

    cfg = tmp_path / "satellite.toml"
    env = tmp_path / ".env"
    write_settings_toml(cfg, {"satellite": {"host": "192.0.2.1"}})
    env.write_text("LLM_API_KEY=test-key\n", encoding="utf-8")

    app = create_app(config_path=cfg, env_path=env, piper_voices_dir=tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        follow_redirects=False,
    ) as client:
        page = await client.get("/voices")
        resp = await client.post("/voices/download", data={"voice": "el_GR-nova-high"})

    assert page.status_code == 200
    assert "el_GR-joy-medium" in page.text
    assert "el_GR-nova-high" in page.text
    assert resp.status_code == 303
    assert resp.headers["location"] == "/voices?downloaded=el_GR-nova-high"
    assert calls == ["el_GR-nova-high"]


async def test_voice_download_fails_cleanly_without_directory(tmp_path: Path) -> None:
    from ha_pi_voice_satellite.ui import download_piper_voice

    missing = tmp_path / "nope"
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200))) as client:
        with pytest.raises(ConfigError):
            await download_piper_voice(missing, "el_GR-joy-medium", client=client)
    assert not missing.exists()


async def test_speech_providers_and_separate_write_only_keys(tmp_path: Path) -> None:
    cfg = tmp_path / "satellite.toml"
    env = tmp_path / ".env"
    app = create_app(config_path=cfg, env_path=env)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        page = await client.get("/voices")
        assert 'id="stt_provider"' in page.text
        assert 'id="tts_provider"' in page.text
        assert "LiteLLM" not in page.text
        response = await client.post("/settings", data=_valid_form(stt_api_key="secret-stt", tts_api_key="secret-tts"))
        assert response.status_code == 303
        page = await client.get("/")
        assert "secret-stt" not in page.text and "secret-tts" not in page.text
    assert "secret-stt" in env.read_text() and "secret-tts" in env.read_text()
    assert "secret-stt" not in cfg.read_text() and "secret-tts" not in cfg.read_text()


async def test_local_voice_preview_is_generated_server_side(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from ha_pi_voice_satellite.audio import PCM
    import ha_pi_voice_satellite.ui as ui
    voices = tmp_path / "voices"
    voices.mkdir()
    (voices / "en_US-lessac-medium.onnx").write_bytes(b"model")
    (voices / "en_US-lessac-medium.onnx.json").write_text("{}")
    called = []
    class FakeTTS:
        def __init__(self, settings: Any) -> None:
            called.append(settings.tts_uri)
        async def synthesize_raw(self, text: str, *, voice: str | None = None) -> PCM:
            called.append(voice)
            return PCM(audio=b"\0\0" * 100, rate=16000)
    monkeypatch.setattr(ui, "WyomingTTS", FakeTTS, raising=False)
    app = create_app(config_path=tmp_path / "satellite.toml", env_path=tmp_path / ".env", piper_voices_dir=voices)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.post("/voices/preview", data={"voice": "en_US-lessac-medium"})
    assert response.status_code == 200
    assert response.headers["content-type"] == "audio/wav"
    assert response.content.startswith(b"RIFF")
    assert called == ["tcp://127.0.0.1:10200", "en_US-lessac-medium"]


async def test_partial_voice_download_is_not_installed_and_can_be_retried(tmp_path: Path) -> None:
    from ha_pi_voice_satellite.ui import download_piper_voice, list_installed_voices
    (tmp_path / "el_GR-joy-medium.onnx").write_bytes(b"existing")
    assert list_installed_voices(tmp_path) == []
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=b"{}"))) as client:
        await download_piper_voice(tmp_path, "el_GR-joy-medium", client=client)
    assert list_installed_voices(tmp_path) == ["el_GR-joy-medium"]
    assert (tmp_path / "el_GR-joy-medium.onnx").read_bytes() == b"existing"


async def test_preview_bridge_overrides_only_default_endpoint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from ha_pi_voice_satellite.audio import PCM
    import ha_pi_voice_satellite.ui as ui
    voices = tmp_path / "voices"
    voices.mkdir()
    (voices / "en_US-lessac-medium.onnx").write_bytes(b"model")
    (voices / "en_US-lessac-medium.onnx.json").write_text("{}")
    seen = []
    class FakeTTS:
        def __init__(self, settings: Any) -> None:
            seen.append(settings.tts_uri)
        async def synthesize_raw(self, text: str, *, voice: str | None = None) -> PCM:
            return PCM(audio=b"\0\0" * 100, rate=16000)
    monkeypatch.setenv("PIPER_PREVIEW_URI", "tcp://piper:10200")
    monkeypatch.setattr(ui, "WyomingTTS", FakeTTS)
    cfg = tmp_path / "satellite.toml"
    app = create_app(config_path=cfg, env_path=tmp_path / ".env", piper_voices_dir=voices)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        assert (await client.post("/voices/preview", data={"voice": "en_US-lessac-medium"})).status_code == 200
        write_settings_toml(cfg, {"satellite": {"host": "example"}, "tts": {"uri": "tcp://remote:10200"}})
        assert (await client.post("/voices/preview", data={"voice": "en_US-lessac-medium"})).status_code == 200
    assert seen == ["tcp://piper:10200", "tcp://remote:10200"]


async def test_partial_voice_is_offered_for_retry_when_catalog_unavailable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import ha_pi_voice_satellite.ui as ui
    voices = tmp_path / "voices"
    voices.mkdir()
    (voices / "en_US-lessac-medium.onnx").write_bytes(b"model")
    async def no_catalog(*args: Any, **kwargs: Any) -> list[str]:
        return []
    monkeypatch.setattr(ui, "fetch_available_voices", no_catalog)
    app = create_app(config_path=tmp_path / "config", env_path=tmp_path / ".env", piper_voices_dir=voices)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.get("/voices")
    assert 'name="voice" value="en_US-lessac-medium"' in response.text
    assert "restart the satellite service" in response.text.lower()
    assert "no restart needed" not in response.text.lower()


async def test_voices_page_renders_languages_as_csv(tmp_path: Path) -> None:
    cfg = tmp_path / "satellite.toml"
    write_settings_toml(
        cfg,
        {"satellite": {"host": "192.0.2.1"}, "stt": {"languages": ["el", "en"]}},
    )
    app = create_app(config_path=cfg, env_path=tmp_path / ".env")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.get("/voices")
    assert 'name="stt_languages"' in response.text
    assert 'data-provider="stt:local"' in response.text
    assert 'value="el, en"' in response.text
    assert "&#39;el&#39;" not in response.text


def test_compose_provisions_shared_piper_volume_for_ui() -> None:
    import subprocess
    import shutil
    if not shutil.which("docker"):
        pytest.skip("Docker Compose is not installed")
    compose = Path(__file__).resolve().parents[1] / "deploy" / "docker-compose.yml"
    if subprocess.run(["docker", "compose", "version"], capture_output=True).returncode:
        pytest.skip("Docker Compose plugin is not installed")
    result = subprocess.run(["docker", "compose", "-f", str(compose), "config", "--format", "json"], capture_output=True, text=True, check=True)
    services = json.loads(result.stdout)["services"]
    assert "init" not in services and "pi" not in services
    app_volumes = {v["source"] for v in services["app"]["volumes"]}
    assert any("piper-data" in v for v in app_volumes)
    assert any("pi-data" in v for v in app_volumes)
    # Whisper/Piper run standalone outside this stack; a single app container runs UI+bridge+satellite+agent.
    assert "piper" not in services and "whisper" not in services
    assert "ui" not in services and "satellite" not in services and "piper-http" not in services
    assert services["app"]["environment"]["PIPER_PREVIEW_URI"] == "tcp://host.docker.internal:10200"
    assert services["app"]["environment"]["PI_AGENT_URL"] == "http://127.0.0.1:8091"


async def test_ha_settings_and_session_round_trip(tmp_path: Path) -> None:
    cfg = tmp_path / "satellite.toml"
    env = tmp_path / ".env"
    app = create_app(config_path=cfg, env_path=env)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.post("/settings", data=_valid_form(ha_url="http://ha.example:8123", ha_only="true", ha_token="secret-ha-token", reply_language="en"))
        assert response.status_code == 303
        page = await client.get("/")
        ha_page = await client.get("/home-assistant")
        fastpath_page = await client.get("/ha-fastpath")
        assert 'name="ha_url"' in ha_page.text
        assert 'name="ha_token"' in ha_page.text
        assert 'name="ha_only"' not in ha_page.text
        assert 'name="ha_only"' in fastpath_page.text
        assert 'name="reply_language"' in page.text
        assert "secret-ha-token" not in page.text
        assert "English" in page.text or "en" in page.text
    assert "secret-ha-token" not in cfg.read_text()
    assert "HASS_TOKEN=secret-ha-token" in env.read_text()
    settings = load_settings(str(cfg), environ={"HASS_TOKEN": "secret-ha-token"})
    assert settings.ha_only is True
    assert settings.ha_url == "http://ha.example:8123"
    assert settings.reply_language == "en"


async def test_speech_presets_do_not_replace_container_endpoints_with_localhost(tmp_path: Path) -> None:
    app = create_app(config_path=tmp_path / "satellite.toml", env_path=tmp_path / ".env")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        html = (await client.get("/voices")).text
    assert 'const local = kind ===' not in html
    assert 'const endpoints = { local: "", http: "" }' in html


_SAVE_PAGES = (
    ("/", "settings-form", 'action="/settings/general"', "Save conversation settings"),
    ("/voices", "voice-form", 'action="/settings/voice"', "Save voice settings"),
    ("/advanced", "advanced-form", 'action="/settings/advanced"', "Save advanced settings"),
    ("/device", "device-form", 'action="/settings/device"', "Save satellite settings"),
    ("/home-assistant", "home-assistant-form", 'action="/settings/home-assistant"', "Save Home Assistant settings"),
    ("/ha-fastpath", "ha-fastpath-form", 'action="/settings/ha-fastpath"', "Save HA FastPath settings"),
)


def _form_tags(html: str) -> list[str]:
    return re.findall(r"<form\b[^>]*>", html)


async def test_settings_pages_mark_only_their_save_form(tmp_path: Path) -> None:
    app = create_app(config_path=tmp_path / "satellite.toml", env_path=tmp_path / ".env")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        for path, form_id, action, label in _SAVE_PAGES:
            html = (await client.get(path)).text
            marked = [tag for tag in _form_tags(html) if "data-save-form" in tag]
            assert len(marked) == 1, path
            assert f'id="{form_id}"' in marked[0], path
            assert action in marked[0], path
            # The no-JS submit button and its page-specific label stay in the form.
            assert label in html, path


async def test_non_save_forms_are_not_marked(tmp_path: Path) -> None:
    app = create_app(config_path=tmp_path / "satellite.toml", env_path=tmp_path / ".env")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        advanced = (await client.get("/advanced")).text
        fastpath = (await client.get("/ha-fastpath")).text
        device = (await client.get("/device")).text
        voices = (await client.get("/voices")).text
        status = (await client.get("/status")).text
    for html, action_prefix in ((advanced, 'action="/restart'), (fastpath, 'action="/ha/refresh')):
        tags = [tag for tag in _form_tags(html) if action_prefix in tag]
        assert tags, action_prefix
        assert all("data-save-form" not in tag for tag in tags), action_prefix
    # Device control/flash forms and voice download forms are never marked either.
    for html in (device, voices):
        assert len([tag for tag in _form_tags(html) if "data-save-form" in tag]) == 1
    # Status overrides the scripts block and has no save form at all.
    assert not [tag for tag in _form_tags(status) if "data-save-form" in tag]


async def test_floating_save_script_and_css_are_shared_once(tmp_path: Path) -> None:
    app = create_app(config_path=tmp_path / "satellite.toml", env_path=tmp_path / ".env")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        pages = {path: (await client.get(path)).text for path in ("/", "/status")}
    script_marker = 'document.querySelectorAll("form[data-save-form]")'
    css_marker = 'body.save-ui [data-save-form] > .actions button[type="submit"] {'
    for path, html in pages.items():
        assert html.count(script_marker) == 1, path
        assert html.count(css_marker) == 1, path
        assert html.count("body.save-ui main { padding-bottom: 7rem; }") == 1, path
    # The script lives outside base.html's scripts block, so status.html keeps it.
    assert pages["/status"].index(script_marker) > pages["/status"].index("/static/xterm.js")


async def test_status_is_unknown_without_live_state(tmp_path: Path) -> None:
    app = create_app(config_path=tmp_path / "satellite.toml", env_path=tmp_path / ".env", log_provider=lambda _: [])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        page = await client.get("/status")
        status = await client.get("/api/status")
    assert "Current state: <strong>UNKNOWN</strong>" in page.text
    assert status.json()["state"] == "UNKNOWN"
    assert status.json()["state_source"] == "unavailable"


async def test_ha_only_save_requires_new_or_existing_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HASS_TOKEN", raising=False)
    cfg = tmp_path / "satellite.toml"
    env = tmp_path / ".env"
    app = create_app(config_path=cfg, env_path=env)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.post("/settings", data=_valid_form(ha_only="true"))
        assert response.status_code == 422
        assert "HASS_TOKEN" in response.text
        assert not cfg.exists()
        env.write_text("HASS_TOKEN=existing-token\n")
        response = await client.post("/settings", data=_valid_form(ha_only="true"))
        assert response.status_code == 303


@pytest.mark.parametrize("scope,payload,location", [
    ("device", {"satellite_host": "192.0.2.44", "ha_token": ""}, "/device?saved=1"),
    ("voice", {"stt_language": "en", "stt_languages": "el, en", "tts_model": "model"}, "/voices?saved=1"),
    ("general", {"pi_agent_url": "http://agent:8091", "llm_model": "m", "ha_only": "false"}, "/?saved=1"),
])
async def test_scoped_settings_merge_and_redirect(tmp_path: Path, scope: str, payload: dict[str, str], location: str) -> None:
    cfg = tmp_path / "satellite.toml"
    env = tmp_path / ".env"
    write_settings_toml(cfg, {"satellite": {"host": "192.0.2.1"},
                              "pi": {"agent_url": "http://existing:8091"},
                              "service": {"request_timeout": 90}})
    env.write_text("HASS_TOKEN=existing-token\nLLM_API_KEY=existing-key\n")
    app = create_app(config_path=cfg, env_path=env, device_list=lambda _: [])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.post("/settings/" + scope, data={**payload, "log_level": "ERROR"} if scope != "general" else payload)
        assert response.status_code == 303
        assert response.headers["location"] == location
        assert response.headers["cache-control"] == "no-store"
        api = await client.get("/api/settings")
        assert "existing-token" not in api.text and "existing-key" not in api.text
        values = api.json()["settings"]
        assert values["service"]["request_timeout"] == 90
        assert values["service"]["log_level"] == "INFO"
        if scope == "device":
            assert values["satellite"]["host"] == "192.0.2.44"
        if scope == "voice":
            assert values["stt"]["language"] == "en"
            assert values["stt"]["languages"] == ["el", "en"]
            assert values["tts"]["model"] == "model"
        if scope == "general":
            assert values["pi"]["agent_url"] == "http://agent:8091"
            assert "LLM_MODEL=m" in env.read_text()
        assert "existing-token" in env.read_text()


@pytest.mark.parametrize("scope,field", [("device", "satellite_port"), ("voice", "tts_length_scale"), ("general", "output_sample_rate")])
async def test_scoped_errors_and_origin_protection(tmp_path: Path, scope: str, field: str) -> None:
    cfg = tmp_path / "satellite.toml"
    write_settings_toml(cfg, {"satellite": {"host": "192.0.2.1"}})
    app = create_app(config_path=cfg, env_path=tmp_path / ".env")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        for headers in ({"origin": "https://evil.example"}, {"sec-fetch-site": "cross-site"}):
            forbidden = await client.post("/settings/" + scope, data={field: "invalid"}, headers=headers)
            assert forbidden.status_code == 403
            assert forbidden.headers["cache-control"] == "no-store"
        response = await client.post("/settings/" + scope, data={field: "invalid", "llm_api_key": "never-echo"})
        assert response.status_code == 422
        assert "never-echo" not in response.text
        assert response.headers["cache-control"] == "no-store"


async def test_enhanced_mode_survives_validation_and_resubmission(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = tmp_path / "satellite.toml"
    write_settings_toml(cfg, {"satellite": {"host": "192.0.2.1"}})
    # Process HASS_ONLY forces the token check even though the form posts Enhanced.
    monkeypatch.setenv("HASS_ONLY", "true")
    monkeypatch.delenv("HASS_TOKEN", raising=False)
    app = create_app(config_path=cfg, env_path=tmp_path / ".env")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.post("/settings/ha-fastpath", data={"ha_only": "false"})
        assert response.status_code == 422
        assert '<option value="false" selected>Enhanced</option>' in response.text
        assert '<option value="true" selected>' not in response.text
        assert 'action="/settings/ha-fastpath"' in response.text
        monkeypatch.delenv("HASS_ONLY")
        response = await client.post("/settings/ha-fastpath", data={"ha_only": "false", "on_words": "turn on"})
        assert response.status_code == 303
        assert response.headers["location"] == "/ha-fastpath?saved=1"
        assert (await client.get("/api/settings")).json()["settings"]["homeassistant"]["only"] is False


@pytest.mark.parametrize("toml_mode,process_mode,file_mode,expected", [
    (False, None, "true", 303),
    (True, None, "false", 422),
    (False, "true", "false", 422),
    (True, "false", "true", 303),
])
async def test_scoped_mode_precedence_ignores_nonsecret_env_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, toml_mode: bool,
    process_mode: str | None, file_mode: str, expected: int,
) -> None:
    cfg = tmp_path / "satellite.toml"
    env = tmp_path / ".env"
    write_settings_toml(cfg, {"satellite": {"host": "192.0.2.1"}, "homeassistant": {"only": toml_mode}})
    env.write_text(f"HASS_ONLY={file_mode}\n")
    monkeypatch.delenv("HASS_TOKEN", raising=False)
    if process_mode is None:
        monkeypatch.delenv("HASS_ONLY", raising=False)
    else:
        monkeypatch.setenv("HASS_ONLY", process_mode)
    app = create_app(config_path=cfg, env_path=env)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.post("/settings/general", data={"reply_language": "en"})
    assert response.status_code == expected


async def test_scoped_ha_only_requires_token_or_process_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = tmp_path / "satellite.toml"
    write_settings_toml(cfg, {"satellite": {"host": "192.0.2.1"}})
    monkeypatch.delenv("HASS_TOKEN", raising=False)
    app = create_app(config_path=cfg, env_path=tmp_path / ".env")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.post("/settings/general", data={"ha_only": "true"})
        assert response.status_code == 422
        assert "HASS_TOKEN" in response.text
        monkeypatch.setenv("HASS_ONLY", "true")
        response = await client.post("/settings/general", data={"ha_only": "false"})
        assert response.status_code == 422
        assert "HASS_TOKEN" in response.text
        monkeypatch.setenv("HASS_TOKEN", "process-token")
        response = await client.post("/settings/general", data={"ha_only": "true"})
        assert response.status_code == 303
        assert "process-token" not in (await client.get("/api/settings")).text


async def test_ha_fastpath_page_renders_keywords_and_conversation_page_prompt(tmp_path: Path) -> None:
    from ha_pi_voice_satellite.pipeline import VOICE_PROMPT_TEMPLATE

    app = create_app(config_path=tmp_path / "satellite.toml", env_path=tmp_path / ".env")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        ha_page = await client.get("/ha-fastpath")
        conversation_page = await client.get("/")
    assert ha_page.status_code == 200
    for field_name in ("on_words", "off_words", "open_words", "close_words", "generic_words"):
        assert f'name="{field_name}"' in ha_page.text
    assert 'name="system_prompt"' in conversation_page.text
    # Defaults are prefilled so the user edits the effective keyword sets.
    assert "άναψε" in ha_page.text
    assert "φως" in ha_page.text
    # The base prompt shows the built-in default, ready to tweak.
    assert VOICE_PROMPT_TEMPLATE in conversation_page.text


async def test_saving_the_default_prompt_keeps_the_builtin(tmp_path: Path) -> None:
    from ha_pi_voice_satellite.pipeline import VOICE_PROMPT_TEMPLATE

    cfg = tmp_path / "satellite.toml"
    write_settings_toml(cfg, {"satellite": {"host": "192.0.2.1"}})
    app = create_app(config_path=cfg, env_path=tmp_path / ".env")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver", follow_redirects=False
    ) as client:
        response = await client.post("/settings/general", data={"system_prompt": VOICE_PROMPT_TEMPLATE})
    assert response.status_code == 303
    settings = load_settings(str(cfg), environ={"LLM_API_KEY": "k"})
    assert settings.system_prompt is None
    assert 'system_prompt = ""' in cfg.read_text(encoding="utf-8")


async def test_saving_a_tweaked_prompt_stores_the_override(tmp_path: Path) -> None:
    from ha_pi_voice_satellite.pipeline import VOICE_PROMPT_TEMPLATE

    cfg = tmp_path / "satellite.toml"
    write_settings_toml(cfg, {"satellite": {"host": "192.0.2.1"}})
    app = create_app(config_path=cfg, env_path=tmp_path / ".env")
    tweaked = VOICE_PROMPT_TEMPLATE.replace("(2-4 προτάσεις)", "(1-2 προτάσεις)")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver", follow_redirects=False
    ) as client:
        response = await client.post("/settings/general", data={"system_prompt": tweaked})
        assert response.status_code == 303
        page = await client.get("/")
    settings = load_settings(str(cfg), environ={"LLM_API_KEY": "k"})
    assert settings.system_prompt == tweaked
    assert "(1-2 προτάσεις)" in page.text


async def test_general_and_ha_fastpath_settings_save_keywords_and_prompt(tmp_path: Path) -> None:
    cfg = tmp_path / "satellite.toml"
    env = tmp_path / ".env"
    write_settings_toml(cfg, {"satellite": {"host": "192.0.2.1"}})
    app = create_app(config_path=cfg, env_path=env)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver", follow_redirects=False
    ) as client:
        response = await client.post(
            "/settings/general",
            data={
                "system_prompt": "Μίλα στα {language} σε δύο προτάσεις.",
            },
        )
        assert response.status_code == 303
        response = await client.post(
            "/settings/ha-fastpath",
            data={
                "on_words": "φώτισε, turn on",
                "off_words": "",
                "generic_words": "φως, lamp",
            },
        )
        assert response.status_code == 303
        page = await client.get("/")
        ha_page = await client.get("/ha-fastpath")

    settings = load_settings(str(cfg), environ={"LLM_API_KEY": "k"})
    assert settings.ha_on_words == ("φώτισε", "turn on")
    assert settings.ha_off_words == ()
    assert settings.ha_generic_words == ("φως", "lamp")
    assert settings.system_prompt == "Μίλα στα {language} σε δύο προτάσεις."
    assert "φώτισε, turn on" in ha_page.text
    assert "Μίλα στα {language} σε δύο προτάσεις." in page.text


async def test_refresh_ha_entities_button_updates_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from ha_pi_voice_satellite import ha_cache
    from ha_pi_voice_satellite.ha_fastpath import HAEntity

    cfg = tmp_path / "satellite.toml"
    env = tmp_path / ".env"
    write_settings_toml(cfg, {"satellite": {"host": "192.0.2.1"}, "homeassistant": {"url": "http://ha.local:8123"}})
    env.write_text("HASS_TOKEN=secret-token\n", encoding="utf-8")

    async def fake_fetch(client: Any, url: str, token: str, registry_aliases: Any = None) -> list[HAEntity]:
        assert token == "secret-token"
        return [HAEntity("light.a", "Φως Α", "light", ("βοηθός",))]

    monkeypatch.setattr(ha_cache, "fetch_entities", fake_fetch)
    app = create_app(config_path=cfg, env_path=env)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver", follow_redirects=False
    ) as client:
        response = await client.post("/ha/refresh")
        assert response.status_code == 303
        assert response.headers["location"] == "/?ha=refreshed"
        page = await client.get("/ha-fastpath?ha=refreshed")

    assert "Home Assistant entities refreshed." in page.text
    assert "1 entities cached" in page.text
    assert (tmp_path / "ha_entities.json").is_file()


async def test_https_origin_behind_tls_terminating_proxy_is_same_site(tmp_path: Path) -> None:
    """NPM terminates TLS, so the app sees http while the browser sends an https Origin."""
    app = create_app(config_path=tmp_path / "satellite.toml", env_path=tmp_path / ".env")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://hvs.example", follow_redirects=False
    ) as client:
        for path in ("/ha/refresh", "/settings/general", "/settings/ha-fastpath"):
            response = await client.post(
                path,
                data={},
                headers={"origin": "https://hvs.example", "sec-fetch-site": "same-origin"},
            )
            assert response.status_code != 403, path


async def test_cross_site_posts_are_still_rejected(tmp_path: Path) -> None:
    app = create_app(config_path=tmp_path / "satellite.toml", env_path=tmp_path / ".env")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://hvs.example", follow_redirects=False
    ) as client:
        for path in ("/ha/refresh", "/settings/ha-fastpath"):
            for headers in (
                {"origin": "https://evil.example"},
                {"sec-fetch-site": "cross-site"},
            ):
                response = await client.post(path, data={}, headers=headers)
                assert response.status_code == 403


async def test_refresh_ha_entities_without_token_reports_missing(tmp_path: Path) -> None:
    app = create_app(config_path=tmp_path / "satellite.toml", env_path=tmp_path / ".env")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver", follow_redirects=False
    ) as client:
        response = await client.post("/ha/refresh")
    assert response.status_code == 303
    assert response.headers["location"] == "/?ha=missing"


async def test_refresh_ha_entities_failure_reports_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from ha_pi_voice_satellite import ha_cache
    from ha_pi_voice_satellite.services import ServiceError

    cfg = tmp_path / "satellite.toml"
    env = tmp_path / ".env"
    write_settings_toml(cfg, {"satellite": {"host": "192.0.2.1"}})
    env.write_text("HASS_TOKEN=secret-token\n", encoding="utf-8")

    async def failing_fetch(*args: Any, **kwargs: Any) -> list[Any]:
        raise ServiceError("ha down", stage="ha")

    monkeypatch.setattr(ha_cache, "fetch_entities", failing_fetch)
    app = create_app(config_path=cfg, env_path=env)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver", follow_redirects=False
    ) as client:
        response = await client.post("/ha/refresh")
    assert response.status_code == 303
    assert response.headers["location"] == "/?ha=failed"


async def test_restart_endpoint_signals_the_satellite(tmp_path: Path) -> None:
    calls: list[bool] = []
    app = create_app(
        config_path=tmp_path / "satellite.toml",
        env_path=tmp_path / ".env",
        restart_service=lambda: calls.append(True),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver", follow_redirects=False
    ) as client:
        response = await client.post("/restart")
        assert response.status_code == 303
        assert response.headers["location"] == "/?restart=done"
        page = await client.get("/advanced?restart=done")
    assert calls == [True]
    assert "Satellite restart requested" in page.text
    assert 'action="/restart?next=/advanced"' in page.text


async def test_restart_endpoint_reports_a_restarter_error(tmp_path: Path) -> None:
    app = create_app(
        config_path=tmp_path / "satellite.toml",
        env_path=tmp_path / ".env",
        restart_service=lambda: "Satellite PID file not found at /config/satellite.pid",
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver", follow_redirects=False
    ) as client:
        response = await client.post("/restart")
        assert response.status_code == 303
        assert response.headers["location"].startswith("/?restart=error&detail=")
        page = await client.get(response.headers["location"])
    assert "Satellite PID file not found" in page.text


async def test_restart_endpoint_unavailable_without_restarter(tmp_path: Path) -> None:
    app = create_app(config_path=tmp_path / "satellite.toml", env_path=tmp_path / ".env")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver", follow_redirects=False
    ) as client:
        response = await client.post("/restart")
        page = await client.get("/advanced")
    assert response.status_code == 303
    assert response.headers["location"] == "/?restart=unavailable"
    assert "Restart satellite" in page.text
    assert "disabled" in page.text


async def test_restart_endpoint_rejects_cross_origin(tmp_path: Path) -> None:
    app = create_app(
        config_path=tmp_path / "satellite.toml",
        env_path=tmp_path / ".env",
        restart_service=lambda: None,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://hvs.example", follow_redirects=False
    ) as client:
        response = await client.post("/restart", data={}, headers={"origin": "https://evil.example"})
    assert response.status_code == 403


def test_satellite_restarter_signals_the_pid_file(tmp_path: Path) -> None:
    pid_file = tmp_path / "satellite.pid"
    process = subprocess.Popen(["sleep", "30"])
    try:
        pid_file.write_text(f"{process.pid}\n", encoding="utf-8")
        assert satellite_restarter(pid_file)() is None
        assert process.wait(timeout=10) == -signal.SIGTERM
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)


def test_satellite_restarter_reports_a_missing_pid_file(tmp_path: Path) -> None:
    message = satellite_restarter(tmp_path / "missing.pid")()
    assert message is not None
    assert "PID file not found" in message


def test_satellite_restarter_reports_a_dead_process(tmp_path: Path) -> None:
    process = subprocess.Popen(["true"])
    process.wait(timeout=10)
    pid_file = tmp_path / "satellite.pid"
    pid_file.write_text(f"{process.pid}\n", encoding="utf-8")
    message = satellite_restarter(pid_file)()
    assert message is not None
    assert "not running" in message


async def test_llm_runtime_settings_can_be_cleared(tmp_path: Path) -> None:
    from ha_pi_voice_satellite.config import read_env_values

    cfg = tmp_path / "satellite.toml"
    env = tmp_path / ".env"
    write_settings_toml(cfg, {"satellite": {"host": "192.0.2.1"}})
    env.write_text("LLM_URL=https://example.test/v1\nLLM_MODEL=old-model\n", encoding="utf-8")
    app = create_app(config_path=cfg, env_path=env)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.post("/settings/general", data={"llm_model": ""})
    assert response.status_code == 303
    values = read_env_values(env)
    assert values["LLM_MODEL"] == ""
    assert values["LLM_URL"] == "https://example.test/v1"


async def test_navigation_lists_destinations_in_approved_order(tmp_path: Path) -> None:
    app = create_app(config_path=tmp_path / "satellite.toml", env_path=tmp_path / ".env")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        html = (await client.get("/")).text
    nav = html[html.index("<nav"):html.index("</nav>")]
    hrefs = ['href="/status"', 'href="/"', 'href="/voices"', 'href="/device"', 'href="/home-assistant"', 'href="/ha-fastpath"', 'href="/advanced"', 'href="/logs"']
    positions = [nav.index(href) for href in hrefs]
    assert positions == sorted(positions)
    assert 'aria-current="page"' in nav


async def test_home_assistant_page_renders_only_connection(tmp_path: Path) -> None:
    app = create_app(config_path=tmp_path / "satellite.toml", env_path=tmp_path / ".env")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        page = await client.get("/home-assistant")
    assert page.status_code == 200
    for field_name in ("ha_url", "ha_token"):
        assert f'name="{field_name}"' in page.text
    for field_name in ("ha_only", "on_words", "off_words", "open_words", "close_words", "generic_words"):
        assert f'name="{field_name}"' not in page.text
    assert 'action="/settings/home-assistant"' in page.text
    assert 'action="/ha/refresh?next=/home-assistant"' not in page.text
    assert "Refresh HA entities" not in page.text
    assert "not set" in page.text


async def test_ha_fastpath_page_renders_routing_keywords_and_cache(tmp_path: Path) -> None:
    app = create_app(config_path=tmp_path / "satellite.toml", env_path=tmp_path / ".env")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        page = await client.get("/ha-fastpath")
    assert page.status_code == 200
    for field_name in ("ha_only", "on_words", "off_words", "open_words", "close_words", "generic_words"):
        assert f'name="{field_name}"' in page.text
    for field_name in ("ha_url", "ha_token"):
        assert f'name="{field_name}"' not in page.text
    assert 'action="/settings/ha-fastpath"' in page.text
    assert 'action="/ha/refresh?next=/ha-fastpath"' in page.text
    assert "Refresh HA entities" in page.text
    # The page explains the pipeline and both routing modes.
    assert "How HA FastPath works" in page.text
    assert "Assist aliases" in page.text
    assert "Lite / HA Only" in page.text
    assert "Enhanced" in page.text
    assert 'href="/ha-fastpath"' in page.text


async def test_advanced_page_renders_audio_logging_restart_and_effective_limits(tmp_path: Path) -> None:
    cfg = tmp_path / "satellite.toml"
    write_settings_toml(cfg, {"satellite": {"host": "192.0.2.1"}})
    app = create_app(config_path=cfg, env_path=tmp_path / ".env")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        page = await client.get("/advanced")
    assert page.status_code == 200
    for field_name in ("output_sample_rate", "silence_seconds", "speech_threshold", "log_level"):
        assert f'name="{field_name}"' in page.text
    for field_name in ("pi_agent_url", "ha_url", "satellite_host"):
        assert f'name="{field_name}"' not in page.text
    assert 'action="/settings/advanced"' in page.text
    assert 'action="/restart?next=/advanced"' in page.text
    assert "Effective service limits" in page.text
    for label in ("Request timeout", "Max capture seconds", "Reconnect initial", "Reconnect max"):
        assert label in page.text
    assert "TOML file or environment" in page.text


async def test_scoped_home_assistant_and_advanced_saves(tmp_path: Path) -> None:
    cfg = tmp_path / "satellite.toml"
    write_settings_toml(cfg, {"satellite": {"host": "192.0.2.1"}})
    app = create_app(config_path=cfg, env_path=tmp_path / ".env")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver", follow_redirects=False
    ) as client:
        response = await client.post(
            "/settings/home-assistant",
            data={"ha_url": "http://ha.example:8123"},
        )
        assert response.status_code == 303
        assert response.headers["location"] == "/home-assistant?saved=1"
        response = await client.post(
            "/settings/ha-fastpath",
            data={"ha_only": "false", "on_words": "turn on"},
        )
        assert response.status_code == 303
        assert response.headers["location"] == "/ha-fastpath?saved=1"
        response = await client.post(
            "/settings/advanced",
            data={"output_sample_rate": "48000", "silence_seconds": "1.2", "speech_threshold": "750", "log_level": "DEBUG"},
        )
        assert response.status_code == 303
        assert response.headers["location"] == "/advanced?saved=1"
    settings = load_settings(str(cfg), environ={})
    assert settings.ha_url == "http://ha.example:8123"
    assert settings.ha_only is False
    assert settings.ha_on_words == ("turn on",)
    assert settings.output_sample_rate == 48000
    assert settings.silence_seconds == 1.2
    assert settings.speech_threshold == 750
    assert settings.log_level == "DEBUG"


async def test_advanced_validation_error_rerenders_advanced_page(tmp_path: Path) -> None:
    cfg = tmp_path / "satellite.toml"
    write_settings_toml(cfg, {"satellite": {"host": "192.0.2.1"}})
    app = create_app(config_path=cfg, env_path=tmp_path / ".env")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.post("/settings/advanced", data={"silence_seconds": "not-a-number"})
    assert response.status_code == 422
    assert 'action="/settings/advanced"' in response.text
    assert 'action="/settings/general"' not in response.text
    assert "Advanced" in response.text


async def test_ha_fastpath_validation_error_rerenders_ha_fastpath_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HASS_TOKEN", raising=False)
    cfg = tmp_path / "satellite.toml"
    write_settings_toml(cfg, {"satellite": {"host": "192.0.2.1"}})
    app = create_app(config_path=cfg, env_path=tmp_path / ".env")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.post("/settings/ha-fastpath", data={"ha_only": "true"})
    assert response.status_code == 422
    assert "HASS_TOKEN" in response.text
    assert 'action="/settings/ha-fastpath"' in response.text
    assert '<option value="true" selected>' in response.text
    assert 'action="/settings/home-assistant"' not in response.text


async def test_refresh_and_restart_redirect_to_the_requesting_page(tmp_path: Path) -> None:
    app = create_app(config_path=tmp_path / "satellite.toml", env_path=tmp_path / ".env")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver", follow_redirects=False
    ) as client:
        refresh = await client.post("/ha/refresh?next=/ha-fastpath")
        restart = await client.post("/restart?next=/advanced")
        unsafe = await client.post("/ha/refresh?next=https://evil.example")
    assert refresh.headers["location"] == "/ha-fastpath?ha=missing"
    assert restart.headers["location"] == "/advanced?restart=unavailable"
    assert unsafe.headers["location"] == "/?ha=missing"


async def test_terminal_put(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import base64

    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    app = create_app(config_path=tmp_path / "config", env_path=tmp_path / ".env")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.post("/terminal/put", json={"filename": "../hello.txt", "data_base64": "aGVsbG8="})
        assert response.status_code == 200
        result = response.json()
        path = Path(result["path"])
        assert result["filename"] == "hello.txt" and result["size"] == 5
        assert path.read_bytes() == b"hello"
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert (await client.post("/terminal/put", json={"filename": "x", "data_base64": "!"})).status_code == 400
        assert (await client.post("/terminal/put", json={"filename": "x", "data_base64": base64.b64encode(b"x" * (10 * 1024 * 1024 + 1)).decode()})).status_code == 413
        assert (await client.post("/terminal/put", headers={"origin": "https://evil.example"}, json={})).status_code == 403
