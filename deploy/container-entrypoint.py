"""Container entrypoint: start the web UI, the piper-http bridge and the satellite.

Everything is configured through environment variables, so the compose file
only needs `environment:` and volumes:

  CONFIG_PATH       satellite.toml              (default /config/satellite.toml)
  ENV_FILE          UI-managed secrets file    (default /config/.env)
  LOG_FILE          service log for the UI      (default /config/satellite.log)
  STATUS_FILE       JSON status for the UI      (default /config/status.json)
  SATELLITE_PID_FILE satellite PID for restart (default /config/satellite.pid)
  PIPER_VOICES_DIR  Piper voices directory      (default /piper-data)
  UI_HOST / UI_PORT web UI bind                 (default 0.0.0.0:8080)

The satellite runs as a supervised child instead of replacing this process, so
the web UI can restart it (SIGTERM to the PID in SATELLITE_PID_FILE) after a
settings change without restarting the whole container.

Secrets are parsed from ENV_FILE, never executed, and only allowlisted keys
are exported.
"""
import os
import signal
import subprocess
import threading
import time
from pathlib import Path

from hermes_voice_satellite.config import _ALLOWED_SECRET_ENV_KEYS, read_env_values

DEFAULTS = {
    'CONFIG_PATH': '/config/satellite.toml',
    'ENV_FILE': '/config/.env',
    'LOG_FILE': '/config/satellite.log',
    'STATUS_FILE': '/config/status.json',
    'SATELLITE_PID_FILE': '/config/satellite.pid',
    'PIPER_VOICES_DIR': '/piper-data',
    'UI_HOST': '0.0.0.0',
    'UI_PORT': '8080',
}

RESTART_DELAY_SECONDS = 2.0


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


def satellite_command(env: dict[str, str]) -> list[str]:
    return ['hermes-voice-satellite', '--config', env['CONFIG_PATH']]


def supervise_satellite(
    env: dict[str, str],
    *,
    spawn=None,
    sleep=time.sleep,
    stop_event: threading.Event | None = None,
) -> None:
    """Run the satellite, respawn it when it exits, and publish its PID.

    The UI restarts the service by sending SIGTERM to the PID in
    SATELLITE_PID_FILE; this loop then starts a fresh process that reads the
    updated configuration.
    """
    log_path = Path(env['LOG_FILE'])
    log_path.parent.mkdir(parents=True, exist_ok=True)
    pid_file = Path(env['SATELLITE_PID_FILE'])
    stop = stop_event if stop_event is not None else threading.Event()
    current: dict[str, subprocess.Popen | None] = {'child': None}

    def _handle_stop(signum, frame) -> None:
        stop.set()
        child = current['child']
        if child is not None and child.poll() is None:
            child.terminate()

    previous = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}
    for sig in previous:
        signal.signal(sig, _handle_stop)
    with log_path.open('a', buffering=1, encoding='utf-8') as log:
        factory = spawn or (lambda: subprocess.Popen(
            satellite_command(env), env=env, stdout=log, stderr=log))
        try:
            while not stop.is_set():
                child = factory()
                current['child'] = child
                pid_file.write_text(f'{child.pid}\n', encoding='utf-8')
                child.wait()
                if stop.is_set():
                    break
                sleep(RESTART_DELAY_SECONDS)
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
            try:
                pid_file.unlink()
            except FileNotFoundError:
                pass


def main(environ: dict[str, str] | None = None) -> None:
    env = resolve_env(dict(os.environ if environ is None else environ))
    start_children(env)
    supervise_satellite(env)


if __name__ == '__main__':
    main()
