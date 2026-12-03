"""Load UI-managed secrets on each satellite start without executing the env file."""
import os
from pathlib import Path

from hermes_voice_satellite.config import _ALLOWED_SECRET_ENV_KEYS, read_env_values


def load_secrets(path: Path) -> dict[str, str]:
    return {key: value for key, value in read_env_values(path).items()
            if key in _ALLOWED_SECRET_ENV_KEYS}


if __name__ == '__main__':
    os.environ.update(load_secrets(Path('/config/.env')))
    os.execvp('hermes-voice-satellite', ['hermes-voice-satellite', '--config', '/config/satellite.toml'])
