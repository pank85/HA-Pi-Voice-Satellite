# HA Pi Voice Satellite

A self-contained voice satellite for the
[Home Assistant Voice Preview Edition (Voice PE)](https://www.home-assistant.io/voice-pe/)
ESPHome device. It speaks the ESPHome native API, converts speech with local or
hosted STT/TTS, and runs an embedded
[Pi](https://github.com/earendil-works/pi) agent with a durable session on disk.
Home Assistant is optional and never sits in the audio path.

## Why it exists

- **Fast home control.** Simple HA commands ("turn on the kitchen light") are
  matched and sent straight to Home Assistant over REST, without an LLM round
  trip. AI is great at conversation but adds seconds of latency; the fast path
  keeps basic home control instant. Anything it cannot parse falls through to
  the Pi agent.
- **Conversational when needed.** The agent handles follow-up questions,
  ambiguity, multi-step requests and the optional `home_assistant` tool.
- **Speech your way.** Local Wyoming whisper/piper, or any OpenAI-compatible
  HTTP STT/TTS endpoint.
- **Survives restarts.** The Pi session is append-only on disk, so conversation
  state survives container restarts.
- **One container.** The satellite bridge, web UI, Piper HTTP bridge and Pi
  agent all run in the same `app` container.

## Quick start

```bash
cp .env.example .env      # optional: Compose defaults and model credentials
docker compose -f deploy/docker-compose.yml up -d --build
docker compose -f deploy/docker-compose.yml logs -f app
```

Open `http://127.0.0.1:8080` on the Docker host. The image is published on
Docker Hub as `pank85/ha-pi-voice-satellite:latest`.

Prefer to let an agent do the setup? Paste
[`install/INSTALL_PROMPT.md`](install/INSTALL_PROMPT.md) into your LLM/agent and
let it handle the Compose file, speech choice and firmware guidance. Minimal and
advanced Compose examples are in [`install/`](install/).

## After it is up, the AI can configure it

Once the container is running, open the UI and use **Status → Terminal**. It is
a real Pi CLI with a shell and the project's agent directory, so the rest of the
setup can be done fully with AI:

- connect any provider Pi supports with `/login`, then choose a model with
  `/model`;
- inspect and edit settings, logs and configuration files;
- choose local whisper/piper or online speech credentials;
- walk through flashing the Voice PE;
- debug the HA fast path and the entity cache.

The project ships a skill in `skill/ha-pi-voice-satellite/`; the container
syncs it into `/config/pi-agent/skills/` on every start, so Pi knows how this
project works without manual copying. See
[Pi terminal and provider setup](docs/pi-terminal.md).

## Architecture

```text
ESPHome satellite
  └─ app (Python)
       ├─ STT  (Wyoming whisper or OpenAI-compatible HTTP)
       ├─ Home Assistant fast path (optional)
       ├─ PiChat ──HTTP──> Pi agent (Node, loopback)
       │                      └─ Pi SDK + durable session
       └─ TTS  (Wyoming piper or OpenAI-compatible HTTP)
```

## Documentation

Every guide in the repository, including the AI-assisted runbooks under
[`docs/prompts/`](docs/prompts/):

| Topic | Where |
| --- | --- |
| Deployment, volumes, security | [docs/deployment.md](docs/deployment.md) |
| Web UI pages and LLM settings | [docs/web-ui.md](docs/web-ui.md) |
| Conversation modes, fast path, env vars | [docs/configuration.md](docs/configuration.md) |
| Pi terminal, providers and models | [docs/pi-terminal.md](docs/pi-terminal.md) |
| Firmware and hardware | [docs/firmware.md](docs/firmware.md) |
| Build firmware in the container and OTA-flash it | [docs/firmware-build-and-flash.md](docs/firmware-build-and-flash.md) |
| Voice PE firmware source, build and recovery | [firmware/README.md](firmware/README.md) |
| Troubleshooting | [docs/troubleshooting.md](docs/troubleshooting.md) |
| Source development | [docs/development.md](docs/development.md) |
| Step-by-step install | [INSTALL.md](INSTALL.md), [install/](install/) |
| AI runbooks (firmware, container, troubleshooting) | [docs/prompts/firmware.md](docs/prompts/firmware.md), [docs/prompts/container.md](docs/prompts/container.md), [docs/prompts/troubleshooting.md](docs/prompts/troubleshooting.md) |
| Project rules for AI agents | [AGENTS.md](AGENTS.md) |

The container's bundled Pi skill lives in
[`skill/ha-pi-voice-satellite/`](skill/ha-pi-voice-satellite/).

## Security

The UI and the Pi agent have no authentication. The agent binds to loopback
inside the container and is never published. Keep the container on a private
network; anyone who can reach the UI can change configuration and control the
device. See [Deployment](docs/deployment.md#security) for details.
