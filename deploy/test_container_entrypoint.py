"""Run with PYTHONPATH=src python3 -m unittest discover -s deploy -p 'test_*.py'."""
import importlib.util
import json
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

    def test_configures_pi_cli_from_env_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = self._env(root)
            env['LLM_MODEL'] = 'from-env'
            Path(env['ENV_FILE']).parent.mkdir(parents=True)
            Path(env['ENV_FILE']).write_text(
                'LLM_URL=http://llm.example/v1\nLLM_MODEL=from-file\nLLM_API_KEY=secret\n')
            example = root / 'example.toml'
            example.write_text('')
            entrypoint.prepare_config(env, example_path=example)
            agent_dir = Path(env['PI_CODING_AGENT_DIR'])
            models = json.loads((agent_dir / 'models.json').read_text())
            provider = models['providers']['openai-compatible']
            self.assertEqual(provider['baseUrl'], 'http://llm.example/v1')
            self.assertEqual(provider['models'][0]['id'], 'from-file')
            settings = json.loads((agent_dir / 'settings.json').read_text())
            self.assertEqual(settings['defaultModel'], 'from-file')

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

    def test_syncs_bundled_skill_without_touching_other_skills(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = self._env(root)
            example = root / 'example.toml'
            example.write_text('')
            source = root / 'bundled' / 'ha-pi-voice-satellite'
            source.mkdir(parents=True)
            (source / 'SKILL.md').write_text('bundled\n')
            entrypoint.prepare_config(env, example_path=example, skills_path=root / 'bundled')
            target = Path(env['PI_CODING_AGENT_DIR']) / 'skills' / 'ha-pi-voice-satellite' / 'SKILL.md'
            self.assertEqual(target.read_text(), 'bundled\n')
            unrelated = target.parent.parent / 'other' / 'SKILL.md'
            unrelated.parent.mkdir()
            unrelated.write_text('keep')
            target.write_text('user edit\n')
            (source / 'SKILL.md').write_text('updated bundle\n')
            entrypoint.seed_bundled_skills(Path(env['PI_CODING_AGENT_DIR']), root / 'bundled')
            self.assertEqual(target.read_text(), 'updated bundle\n')
            self.assertEqual(unrelated.read_text(), 'keep')


class PreparePiCliConfigTests(unittest.TestCase):
    def _env(self, root, **extra):
        env = {'PI_CODING_AGENT_DIR': str(root / 'pi-agent')}
        env.update(extra)
        return env

    def test_registers_llm_provider_and_default_model(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = self._env(
                root,
                LLM_URL='https://llm.example/v1/',
                LLM_MODEL='my-model',
                LLM_API_KEY='secret',
            )
            entrypoint.prepare_pi_cli_config(env)
            models = json.loads((root / 'pi-agent' / 'models.json').read_text())
            provider = models['providers']['openai-compatible']
            self.assertEqual(provider['baseUrl'], 'https://llm.example/v1')
            self.assertEqual(provider['api'], 'openai-completions')
            self.assertEqual(provider['apiKey'], '$LLM_API_KEY')
            self.assertTrue(provider['authHeader'])
            self.assertEqual(provider['models'][0]['id'], 'my-model')
            settings = json.loads((root / 'pi-agent' / 'settings.json').read_text())
            self.assertEqual(settings['defaultProvider'], 'openai-compatible')
            self.assertEqual(settings['defaultModel'], 'my-model')

    def test_merges_existing_provider_and_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            agent_dir = root / 'pi-agent'
            agent_dir.mkdir()
            (agent_dir / 'models.json').write_text(json.dumps({
                'providers': {'other': {'baseUrl': 'https://other.example/v1'}},
            }))
            (agent_dir / 'settings.json').write_text(json.dumps({'theme': 'dark'}))
            entrypoint.prepare_pi_cli_config(self._env(
                root, LLM_URL='http://llm.example/v1', LLM_MODEL='other-model'))
            models = json.loads((agent_dir / 'models.json').read_text())
            self.assertIn('other', models['providers'])
            provider = models['providers']['openai-compatible']
            self.assertEqual(provider['apiKey'], 'unused')
            self.assertFalse(provider['authHeader'])
            settings = json.loads((agent_dir / 'settings.json').read_text())
            self.assertEqual(settings['theme'], 'dark')
            self.assertEqual(settings['defaultModel'], 'other-model')

    def test_preserves_provider_selected_in_terminal(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            agent_dir = root / 'pi-agent'
            agent_dir.mkdir()
            (agent_dir / 'settings.json').write_text(json.dumps({
                'defaultProvider': 'anthropic',
                'defaultModel': 'claude-sonnet',
            }))
            entrypoint.prepare_pi_cli_config(self._env(
                root, LLM_URL='http://llm.example/v1', LLM_MODEL='ui-model'))
            models = json.loads((agent_dir / 'models.json').read_text())
            self.assertIn('openai-compatible', models['providers'])
            settings = json.loads((agent_dir / 'settings.json').read_text())
            self.assertEqual(settings['defaultProvider'], 'anthropic')
            self.assertEqual(settings['defaultModel'], 'claude-sonnet')

    def test_noop_without_llm_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            entrypoint.prepare_pi_cli_config(self._env(root))
            self.assertFalse((root / 'pi-agent' / 'models.json').exists())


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
