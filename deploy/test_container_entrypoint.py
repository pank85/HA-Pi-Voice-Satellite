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
        secrets = {'LLM_API_KEY': 'key', 'HASS_TOKEN': 'hass', 'STT_API_KEY': 'stt'}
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
        self.assertEqual(env['PI_AGENT_URL'], 'http://127.0.0.1:8091')
        self.assertEqual(env['PI_SESSION_DIR'], '/data/sessions')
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


class PrepareConfigTests(unittest.TestCase):
    def _env(self, root):
        return {
            'CONFIG_PATH': str(root / 'config' / 'satellite.toml'),
            'ENV_FILE': str(root / 'config' / '.env'),
            'LOG_FILE': str(root / 'config' / 'satellite.log'),
            'STATUS_FILE': str(root / 'config' / 'status.json'),
            'SATELLITE_PID_FILE': str(root / 'config' / 'satellite.pid'),
            'PI_CODING_AGENT_DIR': str(root / 'config' / 'pi-agent'),
            'PI_SESSION_DIR': str(root / 'data' / 'sessions'),
            'PI_WORKSPACE': str(root / 'data'),
        }

    def test_creates_config_and_runtime_directories(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            example = root / 'example.toml'
            example.write_text('whisper = "tcp://127.0.0.1:10300"\npiper = "tcp://127.0.0.1:10200"\n')
            env = self._env(root)
            entrypoint.prepare_config(env, example_path=example)
            text = Path(env['CONFIG_PATH']).read_text()
            self.assertIn('tcp://host.docker.internal:10300', text)
            self.assertIn('tcp://host.docker.internal:10200', text)
            for key in ('PI_CODING_AGENT_DIR', 'PI_SESSION_DIR', 'PI_WORKSPACE'):
                self.assertTrue(Path(env[key]).is_dir())

    def test_keeps_existing_config(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = self._env(root)
            config = Path(env['CONFIG_PATH'])
            config.parent.mkdir(parents=True)
            config.write_text('custom = true\n')
            example = root / 'example.toml'
            example.write_text('whisper = "tcp://127.0.0.1:10300"\n')
            entrypoint.prepare_config(env, example_path=example)
            self.assertEqual(config.read_text(), 'custom = true\n')


class WaitForAgentTests(unittest.TestCase):
    class FakeAgent:
        def __init__(self, returncode=None):
            self.returncode = returncode

        def poll(self):
            return self.returncode

    class FakeResponse:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def test_returns_when_health_is_ready(self):
        calls = []
        entrypoint.wait_for_agent(
            {'PI_PORT': '8091', 'PI_AGENT_STARTUP_TIMEOUT': '1'},
            self.FakeAgent(),
            sleep=lambda seconds: None,
            opener=lambda url, timeout: calls.append((url, timeout)) or self.FakeResponse(),
        )
        self.assertEqual(calls, [('http://127.0.0.1:8091/health', 2)])

    def test_fails_when_agent_exits(self):
        with self.assertRaises(RuntimeError):
            entrypoint.wait_for_agent(
                {'PI_PORT': '8091', 'PI_AGENT_STARTUP_TIMEOUT': '1'},
                self.FakeAgent(returncode=1),
                sleep=lambda seconds: None,
                opener=lambda url, timeout: self.FakeResponse(),
            )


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
