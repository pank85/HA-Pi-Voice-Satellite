"""Container entrypoint: start the web UI, the piper-http bridge and the satellite.

Everything is configured through environment variables, so the compose file
only needs `environment:` and volumes:

  CONFIG_PATH       satellite.toml              (default /config/satellite.toml)
  ENV_FILE          UI-managed secrets file    (default /config/.env)
  LOG_FILE          service log for the UI      (default /config/satellite.log)
  STATUS_FILE       JSON status for the UI      (default /config/status.json)
  PIPER_VOICES_DIR  Piper voices directory      (default /piper-data)
  UI_HOST / UI_PORT web UI bind                 (default 0.0.0.0:8080)

Secrets are parsed from ENV_FILE, never executed, and only allowlisted keys
are exported.
"""
import os
import subprocess
from pathlib import Path

from hermes_voice_satellite.config import _ALLOWED_SECRET_ENV_KEYS, read_env_values

DEFAULTS = {
    'CONFIG_PATH': '/config/satellite.toml',
    'ENV_FILE': '/config/.env',
    'LOG_FILE': '/config/satellite.log',
    'STATUS_FILE': '/config/status.json',
    'PIPER_VOICES_DIR': '/piper-data',
    'UI_HOST': '0.0.0.0',
    'UI_PORT': '8080',
}


def load_secrets(path: Path) -> dict[str, str]:
    return {key: value for key, value in read_env_values(path).items()
            if key in _ALLOWED_SECRET_ENV_KEYS}


def resolve_env(environ: dict[str, str]) -> dict[str, str]:
    env = dict(environ)
    for key, value in DEFAULTS.items():
        env.setdefault(key, value)
    env.update(load_secrets(Path(env['ENV_FILE'])))
    return env


def start_children(env: dict[str, str]) -> list[subprocess.Popen]:
    return [
        subprocess.Popen(
            ['hermes-voice-satellite-ui', '--host', env['UI_HOST'], '--port', env['UI_PORT']],
            env=env,
        ),
        subprocess.Popen(['piper-http'], env=env),
    ]


def run_satellite(env: dict[str, str]) -> None:
    log_path = Path(env['LOG_FILE'])
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open('a', buffering=1, encoding='utf-8') as log:
        os.dup2(log.fileno(), 1)
        os.dup2(log.fileno(), 2)
        os.execvpe(
            'hermes-voice-satellite',
            ['hermes-voice-satellite', '--config', env['CONFIG_PATH']],
            env,
        )


def main(environ: dict[str, str] | None = None) -> None:
    env = resolve_env(dict(os.environ if environ is None else environ))
    start_children(env)
    run_satellite(env)


if __name__ == '__main__':
    main()
