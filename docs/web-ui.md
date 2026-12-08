# Web UI

Every page is served by the app container at `http://127.0.0.1:8080`.

- **Device** (`/device`): satellite connection settings, optional Home
  Assistant command credentials, and controls actually advertised by the
  connected ESPHome device. Missing entities are not fabricated.
- **Voice** (`/voices`): STT/TTS provider settings, installed and downloadable
  voices, and voice preview.
- **Settings** (`/`): conversation mode, Pi agent URL, reply language, system
  prompt, LLM URL/model/API key and web-search keys.
- **Home Assistant** (`/home-assistant`): optional HA URL and long-lived
  access token.
- **HA FastPath** (`/ha-fastpath`): HA-only mode, spoken keyword sets and the
  entity-cache refresh action.
- **Advanced** (`/advanced`): audio, service and other low-level runtime
  settings.
- **Status** (`/status`): service status, the shared conversation (live-updated,
  with Chat/Terminal views and a "New conversation" reset that starts a fresh Pi
  session), and logs. The Terminal view is a real PTY-backed Pi CLI with the
  same agent directory as the embedded agent: run `/login` there to connect a
  provider and `/model` to switch models. These apply to the CLI immediately;
  voice replies use the embedded agent's `LLM_*` settings, so change those in
  Settings and restart for voice. See [Pi terminal](pi-terminal.md).

Each settings form merges its own fields into the existing configuration;
omitted fields and blank secrets are preserved. Validation failures do not save
invalid values. Changes require a restart of the affected service.

## LLM model settings

The embedded agent needs an OpenAI-compatible endpoint, a model id and
optionally an API key:

| Setting | Where |
| --- | --- |
| OpenAI-compatible base URL | Settings page → `LLM_URL`, stored in `/config/.env` |
| Model id | Settings page → `LLM_MODEL`, stored in `/config/.env` |
| API key | Settings page → `LLM_API_KEY`, stored in `/config/.env` |

The app container loads `/config/.env` when it starts; non-empty file values
override same-named Compose environment values. `.env` at the repository root is
still a convenient way to set defaults for Compose, and empty UI values leave
those defaults in place. Restart the `app` service after changing model
settings; this restarts the Pi agent too.
