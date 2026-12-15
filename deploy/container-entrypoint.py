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
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from ha_pi_voice_satellite.config import _ALLOWED_SECRET_ENV_KEYS, read_env_values

DEFAULTS = {
    'CONFIG_PATH': '/config/satellite.toml',
    'ENV_FILE': '/config/.env',
    'LOG_FILE': '/config/satellite.log',
    'STATUS_FILE': '/config/status.json',
    'SATELLITE_PID_FILE': '/config/satellite.pid',
    'PIPER_VOICES_DIR': '/piper-data',
    'UI_HOST': '0.0.0.0',
    'UI_PORT': '8080',
    'PI_AGENT_URL': 'http://127.0.0.1:8091',
    'PI_HOST': '127.0.0.1',
    'PI_PORT': '8091',
    'PI_SESSION_DIR': '/data/sessions',
    'PI_WORKSPACE': '/data',
    'PI_CODING_AGENT_DIR': '/config/pi-agent',
    'PI_AGENT_STARTUP_TIMEOUT': '30',
    # In-container firmware builds. ESPHome's build tree and PlatformIO's
    # package/toolchain downloads live on the /data volume so they survive
    # container recreations.
    'ESPHOME_DATA_DIR': '/data/firmware/.esphome',
    'XDG_CACHE_HOME': '/data/esphome-cache',
    'FIRMWARE_SRC_DIR': '/app/firmware-src',
    'FIRMWARE_WORK_DIR': '/data/firmware/work',
    'FIRMWARE_OUT_DIR': '/data/firmware/out',
}

RESTART_DELAY_SECONDS = 2.0
BUNDLED_SKILLS_DIR = '/app/skills'


def load_secrets(path: Path) -> dict[str, str]:
    return {key: value for key, value in read_env_values(path).items()
            if key in _ALLOWED_SECRET_ENV_KEYS}


def resolve_env(environ: dict[str, str]) -> dict[str, str]:
    env = dict(environ)
    for key, value in DEFAULTS.items():
        env.setdefault(key, value)
    env.update(load_secrets(Path(env['ENV_FILE'])))
    return env


def prepare_pi_cli_config(env: dict[str, str]) -> None:
    """Expose the configured LLM_* endpoint to the Pi CLI in the terminal."""
    url = env.get('LLM_URL', '').strip()
    model = env.get('LLM_MODEL', '').strip()
    if not url or not model:
        return
    parsed = urlsplit(url)
    if (parsed.scheme not in ('http', 'https') or not parsed.netloc
            or parsed.username or parsed.password or parsed.query or parsed.fragment):
        return
    api_key = env.get('LLM_API_KEY', '').strip()
    agent_dir = Path(env.get('PI_CODING_AGENT_DIR') or DEFAULTS['PI_CODING_AGENT_DIR'])
    agent_dir.mkdir(parents=True, exist_ok=True)

    models_path = agent_dir / 'models.json'
    models = read_json_object(models_path)
    providers = models.get('providers')
    if not isinstance(providers, dict):
        providers = {}
        models['providers'] = providers
    providers['openai-compatible'] = {
        'name': 'OpenAI-compatible',
        'baseUrl': url.rstrip('/'),
        'api': 'openai-completions',
        'apiKey': '$LLM_API_KEY' if api_key else 'unused',
        'authHeader': bool(api_key),
        'models': [{
            'id': model,
            'name': model,
            'reasoning': False,
            'input': ['text'],
            'cost': {'input': 0, 'output': 0, 'cacheRead': 0, 'cacheWrite': 0},
            'contextWindow': 128000,
            'maxTokens': 4096,
        }],
    }
    write_json_object(models_path, models)

    settings_path = agent_dir / 'settings.json'
    settings = read_json_object(settings_path)
    # Keep a provider the user chose in the terminal. Refresh the default only
    # when it is unset or still the UI-managed OpenAI-compatible provider.
    if settings.get('defaultProvider') in (None, '', 'openai-compatible'):
        settings['defaultProvider'] = 'openai-compatible'
        settings['defaultModel'] = model
    write_json_object(settings_path, settings)


def read_json_object(path: Path) -> dict[str, object]:
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_json_object(path: Path, data: dict[str, object]) -> None:
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + '\n', encoding='utf-8')


def seed_bundled_skills(agent_dir: Path, source_dir: Path | str | None = None) -> None:
    """Update only the bundled project skill, leaving other skills untouched."""
    source = Path(source_dir or BUNDLED_SKILLS_DIR)
    if not source.is_dir():
        return
    target_root = agent_dir / 'skills'
    for skill in sorted(source.iterdir()):
        if not skill.is_dir() or skill.name != 'ha-pi-voice-satellite':
            continue
        target = target_root / skill.name
        target_root.mkdir(parents=True, exist_ok=True)
        shutil.copytree(skill, target, dirs_exist_ok=True)


def prepare_config(
    env: dict[str, str],
    *,
    example_path: Path | None = None,
    skills_path: Path | str | None = None,
) -> None:
    for key in ('CONFIG_PATH', 'ENV_FILE', 'LOG_FILE', 'STATUS_FILE', 'SATELLITE_PID_FILE'):
        Path(env[key]).parent.mkdir(parents=True, exist_ok=True)
    for key in ('PI_CODING_AGENT_DIR', 'PI_SESSION_DIR', 'PI_WORKSPACE'):
        Path(env[key]).mkdir(parents=True, exist_ok=True)
    for key in ('ESPHOME_DATA_DIR', 'XDG_CACHE_HOME', 'FIRMWARE_WORK_DIR', 'FIRMWARE_OUT_DIR'):
        if env.get(key):
            Path(env[key]).mkdir(parents=True, exist_ok=True)
    seed_bundled_skills(Path(env['PI_CODING_AGENT_DIR']), skills_path)
    cli_env = dict(env)
    if env.get('ENV_FILE'):
        file_values = read_env_values(Path(env['ENV_FILE']))
        for key in ('LLM_URL', 'LLM_MODEL', 'LLM_API_KEY'):
            if file_values.get(key):
                cli_env[key] = file_values[key]
    prepare_pi_cli_config(cli_env)
    config_path = Path(env['CONFIG_PATH'])
    if config_path.exists():
        return
    source = example_path or Path('/app/satellite.example.toml')
    text = source.read_text(encoding='utf-8')
    text = text.replace('tcp://127.0.0.1:10300', 'tcp://host.docker.internal:10300')
    text = text.replace('tcp://127.0.0.1:10200', 'tcp://host.docker.internal:10200')
    config_path.write_text(text, encoding='utf-8')


def start_children(env: dict[str, str]) -> list[subprocess.Popen]:
    return [
        subprocess.Popen(
            ['ha-pi-voice-satellite-ui', '--host', env['UI_HOST'], '--port', env['UI_PORT']],
            env=env,
        ),
        subprocess.Popen(['piper-http'], env=env),
    ]


def start_agent(env: dict[str, str]) -> subprocess.Popen:
    return subprocess.Popen(['node', '/app/pi/server.mjs'], env=env)


def wait_for_agent(
    env: dict[str, str],
    agent: subprocess.Popen,
    *,
    timeout: float | None = None,
    sleep=time.sleep,
    opener=urllib.request.urlopen,
) -> None:
    seconds = float(timeout if timeout is not None else env.get('PI_AGENT_STARTUP_TIMEOUT', '30'))
    deadline = time.monotonic() + seconds
    url = f"http://127.0.0.1:{env['PI_PORT']}/health"
    while time.monotonic() < deadline:
        if agent.poll() is not None:
            raise RuntimeError(f'Pi agent exited with status {agent.returncode} during startup')
        try:
            with opener(url, timeout=2) as response:
                if response.status == 200:
                    return
        except OSError:
            pass
        sleep(0.5)
    raise RuntimeError(f'Pi agent did not become healthy at {url}')


def monitor_agent(agent: subprocess.Popen, stop_event: threading.Event) -> None:
    while not stop_event.wait(1.0):
        if agent.poll() is not None:
            print(f'Pi agent exited with status {agent.returncode}; stopping', file=sys.stderr)
            os.kill(os.getpid(), signal.SIGTERM)
            return


def stop_children(children: list[subprocess.Popen]) -> None:
    for child in children:
        if child.poll() is None:
            child.terminate()
    for child in children:
        try:
            child.wait(timeout=10)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()


def satellite_command(env: dict[str, str]) -> list[str]:
    return ['ha-pi-voice-satellite', '--config', env['CONFIG_PATH']]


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
    prepare_config(env)
    agent = start_agent(env)
    stop = threading.Event()
    threading.Thread(target=monitor_agent, args=(agent, stop), daemon=True).start()
    children: list[subprocess.Popen] = []
    try:
        wait_for_agent(env, agent)
        children = start_children(env)
        supervise_satellite(env)
    finally:
        stop.set()
        stop_children([agent, *children])


if __name__ == '__main__':
    main()
