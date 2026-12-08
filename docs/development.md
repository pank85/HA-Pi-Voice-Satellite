# Source development

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[test]'
npm ci --prefix pi-agent
cp satellite.example.toml satellite.toml
cp .env.example .env && chmod 600 .env
# Edit satellite.toml and .env (LLM_URL, LLM_MODEL, ...).
set -a; . ./.env; set +a
npm start --prefix pi-agent &          # Pi conversation service
.venv/bin/ha-pi-voice-satellite --config satellite.toml
# In a separate terminal, for local administration:
.venv/bin/ha-pi-voice-satellite-ui --config satellite.toml --env-file .env
.venv/bin/python -m pytest -q          # Python tests
npm test --prefix pi-agent            # Pi service tests (offline, mock provider)
```

For source deployment export secrets in the satellite process environment;
starting the UI separately does not restart that process or inject its saved
secrets into it. The Pi service needs a Node runtime with `node:sqlite`.

## Project name

The canonical distribution name is `ha-pi-voice-satellite` (display name
"HA Pi Voice Satellite"); the GitHub repository is `HA-Pi-Voice-Satellite`.
The checkout directory name is local only, not a package or service name.

Repository: <https://github.com/pank85/HA-Pi-Voice-Satellite>
