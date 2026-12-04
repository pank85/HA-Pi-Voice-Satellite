"""Run with PYTHONPATH=src python3 -m unittest discover -s deploy -p 'test_*.py'."""
import importlib.util
import tempfile
import unittest
from pathlib import Path

from hermes_voice_satellite.config import write_env_secrets

spec = importlib.util.spec_from_file_location(
    'container_entrypoint', Path(__file__).with_name('container-entrypoint.py'))
entrypoint = importlib.util.module_from_spec(spec)
spec.loader.exec_module(entrypoint)


class ResolveEnvTests(unittest.TestCase):
    def test_defaults_and_secrets(self):
        secrets = {'API_SERVER_KEY': 'key', 'LITELLM_API_KEY': 'litellm', 'STT_API_KEY': 'stt'}
        with tempfile.TemporaryDirectory() as directory:
            env_path = Path(directory) / '.env'
            write_env_secrets(env_path, secrets)
            with env_path.open('a') as handle:
                handle.write('UNRELATED=ignored\n')
            env = entrypoint.resolve_env({'ENV_FILE': str(env_path), 'LOG_FILE': str(Path(directory) / 's.log')})
        self.assertNotIn('UNRELATED', env)
        for key, value in secrets.items():
            self.assertEqual(env[key], value)
        self.assertEqual(env['CONFIG_PATH'], '/config/satellite.toml')
        self.assertEqual(env['STATUS_FILE'], '/config/status.json')
        self.assertEqual(env['PIPER_VOICES_DIR'], '/piper-data')
        self.assertEqual(env['UI_PORT'], '8080')
        self.assertEqual(env['LOG_FILE'], str(Path(directory) / 's.log'))

    def test_explicit_values_win_over_defaults(self):
        with tempfile.TemporaryDirectory() as directory:
            env = entrypoint.resolve_env({
                'ENV_FILE': str(Path(directory) / 'missing.env'),
                'UI_PORT': '9090',
                'CONFIG_PATH': '/tmp/other.toml',
            })
        self.assertEqual(env['UI_PORT'], '9090')
        self.assertEqual(env['CONFIG_PATH'], '/tmp/other.toml')

    def test_missing_env_file(self):
        with tempfile.TemporaryDirectory() as directory:
            env = entrypoint.resolve_env({'ENV_FILE': str(Path(directory) / '.env')})
        self.assertEqual(env['UI_HOST'], '0.0.0.0')


if __name__ == '__main__':
    unittest.main()
