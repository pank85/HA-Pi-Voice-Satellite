# Summary: Web UI, Docker Packaging & GitHub Actions CI

## Changed and Added Files

### Modified
- `pyproject.toml`: added `fastapi`, `uvicorn`, `jinja2`, `python-multipart` dependencies, `hermes-voice-satellite-ui` console script entrypoint, and `templates/*.html` package data.
- `src/hermes_voice_satellite/config.py`: extended the single `Settings` schema with `stt_model` (`[stt].model`, `STT_MODEL`), `stt_language` (`[stt].language`, `STT_LANGUAGE`), and `tts_length_scale` (`[tts].length_scale`, `TTS_LENGTH_SCALE`); added atomic TOML persistence (`write_settings_toml`, `load_toml_values`, `serialize_settings_toml`) reusing `_validate_toml_table` + `_build_settings`, and write-only `0600` secret persistence (`read_secret_status`, `validate_env_secrets`, `write_env_secrets`).
- `satellite.example.toml`: added `[stt].model`, `[stt].language`, and `[tts].length_scale` examples and loopback URIs.
- `deploy/docker-compose.yml`: added `ui` service next to `piper` and `whisper` (keeping `piper` and `whisper` pinned to `127.0.0.1` port publishing, and pinning `ui` to `127.0.0.1:8080:8080`) with a shared `config` volume mounted read-write at `/config`.
- `tests/test_config.py`: added tests for the extended STT/TTS settings, TOML writer round-trip, secret rejection in TOML, and `0600` `.env` secret writer + preservation.
- `README.md`: added Web UI section, Docker section, badge-free CI/Docker Hub publishing section, updated settings reference table and repository layout.
- `INSTALL.md`: documented how to start the UI (locally and via Compose), where non-secret settings (`satellite.toml`) and secrets (`.env`, mode `0600`) live, and updated test expectations.

### Added
- `src/hermes_voice_satellite/ui.py`: FastAPI + uvicorn web UI defaulting to `127.0.0.1:8080`, reusing `Settings` validation and `SatelliteState` enum, with HTML (`/`, `POST /settings`, `/status`) and JSON (`/api/settings`, `/api/status`, `/healthz`) endpoints, write-only secret handling, and bounded tail log reading. No restart button.
- `src/hermes_voice_satellite/templates/base.html`: base layout and inline styles.
- `src/hermes_voice_satellite/templates/settings.html`: settings form covering all requested fields + write-only secret inputs.
- `src/hermes_voice_satellite/templates/status.html`: service state view (`SatelliteState`) + last N log lines.
- `Dockerfile`: `python:3.12-slim` image with non-root `appuser` (uid 10001), `/config` directory, and `hermes-voice-satellite` entrypoint.
- `.dockerignore`: excludes `.git`, `.venv`, `.env`, `satellite.toml`, `firmware`, tests, and caches from the Docker build context.
- `.github/workflows/ci.yml`: `test` job (Python 3.12, `pip install -e ".[test]"`, `pytest -q`) and `publish` job (push to `master` only, needs `test`, fails loudly if `DOCKERHUB_USER`/`DOCKERHUB_TOKEN` are missing, builds and pushes `pank85/hermes-voice-satellite:<short-sha>` and `:latest`).
- `tests/test_ui.py`: UI endpoint tests via `httpx.ASGITransport`, round-trip persistence, secret redaction on success and 422 errors, `0600` file permissions, `SatelliteState` status reporting, log tailing, and loopback bind default.

## Verification Commands and Real Output

### 1. Unit tests (`.venv/bin/python -m pytest -q`)
```text
........................................................................ [ 41%]
........................................................................ [ 82%]
...............................                                          [100%]
175 passed in 4.26s
```
(All 156 existing tests + 19 new config/UI tests pass.)

### 2. Docker build (`docker build --progress=plain .`)
```text
#1 [internal] load build definition from Dockerfile
#1 DONE 0.0s
#4 [1/5] FROM docker.io/library/python:3.12-slim
#4 CACHED
#5 [2/5] WORKDIR /app
#5 DONE 0.0s
#7 [3/5] COPY pyproject.toml README.md ./
#7 DONE 0.0s
#8 [4/5] COPY src ./src
#8 DONE 0.0s
#9 [5/5] RUN pip install --no-cache-dir . && useradd --create-home --uid 10001 --shell /usr/sbin/nologin appuser && mkdir -p /config && chown -R appuser:appuser /app /config
#9 14.48 Successfully built hermes-voice-satellite
#9 16.96 Successfully installed ... hermes-voice-satellite-0.1.0 ...
#9 DONE 17.5s
#10 exporting to image
#10 writing image sha256:37f284d815bfa64aa86bcdf306cb0cab96ace660adf84ccba346268199ade781 done
#10 DONE 0.5s
```

Smoke check inside the built image:
```text
uid=10001(appuser) gid=10001(appuser) groups=10001(appuser)
hermes-voice-satellite 0.1.0
hermes-voice-satellite-ui 0.1.0
['base.html', 'settings.html', 'status.html']
```

### 3. Docker Compose validation (`docker compose -f deploy/docker-compose.yml config`)
Exited with code `0`; validated services `piper` (`127.0.0.1:10200:10200`), `whisper` (`127.0.0.1:10300:10300`), and `ui` (`127.0.0.1:8080:8080`, `entrypoint: [hermes-voice-satellite-ui]`, volume `config:/config`), plus volumes `config`, `piper-data`, `whisper-data`.

### 4. Workflow YAML parse (`python3 -c "import yaml; data = yaml.safe_load(open('.github/workflows/ci.yml')); print('YAML OK, jobs:', list(data['jobs'].keys()))"`)
```text
YAML OK, jobs: ['test', 'publish']
```

## Notes / Left Open

- `stt_model`, `stt_language`, and `tts_length_scale` are persisted in `satellite.toml` via the unified `Settings` schema; applying changed Whisper model/language or Piper length scale to the separate `whisper`/`piper` containers still requires restarting/reconfiguring those containers outside the UI (service/container restart is out of scope for this round).
- Live service state in standalone Compose mode reads from `/config/status.json` or falls back to structured JSON logs in `/config/satellite.log` (and defaults to `idle` if neither file is present yet). Wiring `SatelliteService` to actively emit `/config/status.json` or tee logs into `/config/satellite.log` can be added in a follow-up if needed.
- Git working tree is left uncommitted and unpushed as requested.
