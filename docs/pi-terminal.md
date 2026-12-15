# Pi terminal and provider setup

The **Status → Terminal** tab is a real PTY running the Pi CLI inside the app
container. It is not a second chat UI and it is not the embedded voice agent.
It starts as `pi --no-session` in `/data`; when you exit Pi (`/quit` or
Ctrl-D), the same terminal drops into a shell (`exec sh`). Type `pi` to start
it again.

`--no-session` means terminal conversations are not saved as Pi sessions. The
voice agent's conversation is durable; the terminal is for administration.

The terminal and the embedded agent share the same agent directory,
`/config/pi-agent`, which holds `settings.json`, `models.json`, `auth.json` and
`skills/`. That directory is backed by the `pi-config` volume (or by
`PI_CONFIG_DIR` when set), so provider logins and skills survive container
recreation.

## Connect a provider

1. Open **Status → Terminal**.
2. Run `/login`, or `/login <provider>` to go straight to one.
3. Choose the provider's browser/OAuth or API-key flow. On a remote or
   headless machine, paste the final redirect URL or authorization code back
   into Pi when prompted.
4. Run `/model` to pick a model, or `/model <provider>/<model>` directly.
5. Use `/logout` to remove a stored credential. It does not revoke the
   credential at the provider and does not unset environment variables.

Credentials are written to `/config/pi-agent/auth.json` (mode `600`). Back up
that directory, and never commit it.

Pi supports the providers documented by Pi itself, including Anthropic,
OpenAI, Google Gemini, GitHub Copilot, Mistral, Groq, Cerebras, xAI,
OpenRouter, Vercel AI Gateway, DeepSeek, NVIDIA NIM, Hugging Face, Fireworks,
Together AI, Baseten, Kimi, Meta, MiniMax, Moonshot, Qwen, Xiaomi, ZAI,
OpenCode Zen/Go, Radius, TypeSafe, Amazon Bedrock, Google Vertex AI, Azure
OpenAI and Cloudflare AI Gateway/Workers AI. `/login` always shows the current
list:

<https://github.com/earendil-works/pi/blob/main/packages/pi-coding-agent/docs/providers.md>

## API keys from the environment

`/login` is the recommended persistent path. For keys from an environment or a
secret manager, set the provider's variable **before** Pi starts. In the
terminal, exit Pi first:

```sh
# after /quit or Ctrl-D
export ANTHROPIC_API_KEY=sk-ant-...
pi
```

Or put the variable in the Compose `.env` and restart the app so the terminal
inherits the container environment.

Common variables: `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY`,
`GROQ_API_KEY`, `MISTRAL_API_KEY`, `XAI_API_KEY`, `OPENROUTER_API_KEY`,
`DEEPSEEK_API_KEY`. The full table is in the Pi providers documentation above.

## Custom and OpenAI-compatible endpoints

If a service speaks an API Pi already supports (Ollama, LM Studio, vLLM,
SGLang, a LiteLLM proxy, and similar), add it to
`/config/pi-agent/models.json` instead of writing a provider extension:

```json
{
  "$schema": "https://pi.dev/schemas/models.schema.json",
  "providers": {
    "ollama": {
      "baseUrl": "http://host.docker.internal:11434/v1",
      "api": "openai-completions",
      "apiKey": "ollama",
      "models": [{ "id": "qwen2.5-coder:7b" }]
    }
  }
}
```

Use `host.docker.internal` for a service on the Docker host. `apiKey` and
header values can interpolate environment variables with `$NAME` or
`${NAME}`. `/model` reloads the file, so a new provider appears without a
container restart. For custom authentication or an unsupported wire protocol,
use a Pi provider extension:
<https://github.com/earendil-works/pi/blob/main/packages/pi-coding-agent/docs/custom-provider.md>

The UI's LLM settings manage a provider named `openai-compatible` in the same
file. The entrypoint refreshes it at startup from `LLM_URL`, `LLM_MODEL` and
`LLM_API_KEY`, but it leaves a different provider selected as default in the
terminal alone.

## Terminal vs. voice agent

- `/login` and `/model` in the terminal affect the **Pi CLI** immediately.
- Voice replies use the **embedded agent**, configured by `LLM_URL`,
  `LLM_MODEL` and `LLM_API_KEY` from the UI settings or `/config/.env`.
  Changing the terminal model does not change the voice agent. Change the UI
  settings and restart the app for voice.
- Both use the same agent directory, so credentials, model definitions and
  skills are shared.

## Skills

Put skills in `/config/pi-agent/skills/<name>/SKILL.md` (or the same path under
a host `PI_CONFIG_DIR`). Pi loads them at startup. The project skill ships in
the image at `/app/skills/ha-pi-voice-satellite` and is copied to that directory
on every start, so the bundled `ha-pi-voice-satellite` skill stays in sync with
the image. Other skills in that directory are left untouched, so your own
skills survive upgrades; the source copy in the repo is
`skill/ha-pi-voice-satellite/`.
Restart the terminal (or the app) after installing or editing a skill.

## Security

The terminal is an unauthenticated administrative shell inside the app
container. Keep the UI on loopback or a trusted network. It can read
`auth.json`, `.env` and the satellite credentials.
