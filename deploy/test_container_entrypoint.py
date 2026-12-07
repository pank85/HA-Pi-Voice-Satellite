"""Run with PYTHONPATH=src python3 -m unittest discover -s deploy -p 'test_*.py'."""
import importlib.util
import tempfile
import threading
import unittest
from pathlib import Path

from ha_pi_voice_satellite.config import write_env_secrets

spec = importlib.util.spec_from_file_location(
    'container_entrypoint', Path(__file__).with_name('container-entrypoint.py'))
entrypoint = importlib.util.module_from_spec(spec)
spec.loader.exec_module(entrypoint)


class ResolveEnvTests(unittest.TestCase):
    def test_defaults_and_secrets(self):
        secrets = {'LLM_OPENAI_COMPATIBLE_API_KEY': 'key', 'HASS_TOKEN': 'hass', 'STT_API_KEY': 'stt'}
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


class SuperviseSatelliteTests(unittest.TestCase):
    def test_respawns_after_exit_and_unlinks_pid_file(self):
        stop = threading.Event()
        pid_path_holder = {}

        class FakeChild:
            def __init__(self, pid):
                self.pid = pid

            def wait(self):
                pid_path_holder['seen'].append(
                    pid_path_holder['path'].read_text().strip())
                if len(pid_path_holder['seen']) == 2:
                    stop.set()
                return 0

            def poll(self):
                return 0

            def terminate(self):
                pass

        with tempfile.TemporaryDirectory() as directory:
            pid_path = Path(directory) / 'satellite.pid'
            pid_path_holder['path'] = pid_path
            pid_path_holder['seen'] = []
            env = {
                'LOG_FILE': str(Path(directory) / 'satellite.log'),
                'SATELLITE_PID_FILE': str(pid_path),
                'CONFIG_PATH': '/config/satellite.toml',
            }
            pids = iter([111, 222])
            entrypoint.supervise_satellite(
                env,
                spawn=lambda: FakeChild(next(pids)),
                sleep=lambda seconds: None,
                stop_event=stop,
            )
            self.assertFalse(pid_path.exists())
        self.assertEqual(pid_path_holder['seen'], ['111', '222'])


if __name__ == '__main__':
    unittest.main()
