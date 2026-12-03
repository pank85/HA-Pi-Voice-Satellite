"""Run with PYTHONPATH=src python3 -m unittest discover -s deploy -p 'test_*.py'."""
import importlib.util
import tempfile
import unittest
from pathlib import Path

from hermes_voice_satellite.config import write_env_secrets

spec = importlib.util.spec_from_file_location('satellite_entrypoint', Path(__file__).with_name('satellite-entrypoint.py'))
entrypoint = importlib.util.module_from_spec(spec)
spec.loader.exec_module(entrypoint)


class SecretLoadingTests(unittest.TestCase):
    def test_ui_secrets_round_trip(self):
        secrets = {
            'API_SERVER_KEY': 'spaces "quotes" $dollar `tick` \\slash',
            'HASS_TOKEN': 'home assistant token',
            'SATELLITE_PASSWORD': 'password',
            'LITELLM_API_KEY': 'litellm',
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / '.env'
            write_env_secrets(path, secrets)
            with path.open('a') as f:
                f.write('UNRELATED=ignored\n')
            self.assertEqual(entrypoint.load_secrets(path), secrets)

    def test_missing_file(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(entrypoint.load_secrets(Path(directory) / '.env'), {})


if __name__ == '__main__':
    unittest.main()
