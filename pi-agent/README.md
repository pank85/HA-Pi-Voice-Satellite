The service uses `@earendil-works/pi-coding-agent`, which provides the full
agent loop, tools, extensions and persistent session storage. Sessions are
append-only files under `PI_SESSION_DIR` and are resumed after a restart; the
lower-level `pi-durable` package was not used because it does not run the full
coding-agent toolset.

# Pi agent service

This service runs one persistent Pi conversation through the Pi SDK and
exposes a minimal internal HTTP interface. The Python application reaches it
through `PI_AGENT_URL` (for example `http://127.0.0.1:8091`); Home Assistant's
fast path stays ahead of it.

```sh
npm ci --prefix pi-agent
npm start --prefix pi-agent
```

## Provider and model

By default the service reads the Pi CLI configuration in `~/.pi/agent`
(`PI_CODING_AGENT_DIR` overrides the path): providers and credentials from
`models.json`/`auth.json`, and the default model saved in `settings.json`.
Configure it with the Pi CLI (`pi`, then `/login`, `/model`, and Ctrl+S to save
the default) or by editing those files. Compose copies this configuration into
its config volume at startup, so restart Compose after changing it.

`PI_PROVIDER` and `PI_MODEL` override the saved default. For a custom
OpenAI-compatible chat-completions server, set `PI_PROVIDER=openai-compatible`,
`PI_BASE_URL` (for example `http://host.docker.internal:11434/v1`),
`PI_MODEL`, and optionally `PI_API_KEY`. These are just another provider option;
they do not replace the CLI configuration.

The runtime uses the Pi SDK from `@earendil-works/pi-coding-agent`. Sessions are
JSONL files under `PI_SESSION_DIR` (default `./sessions`) and survive restarts;
only one process should write to a session directory. `PI_WORKSPACE` sets the
agent working directory. The startup model applies to an existing conversation
too.

## Web search

The agent gets a `web_search` tool when one of these is configured:

- `TAVILY_API_KEY` (takes precedence)
- `BRAVE_SEARCH_API_KEY`
- `SEARXNG_URL`, for a keyless self-hosted SearXNG with its JSON API enabled

Search keys saved through the UI are read from `ENV_FILE` (`/config/.env` in
Compose).

## HTTP API

`GET /health` checks the HTTP process. `POST /turn` accepts JSON such as
`{"text":"Hello","requestId":"unique-turn-id"}` and returns `{"text":"..."}`.
Reuse a request ID to retrieve the same turn's result after a restart; use a
new ID for each new turn. Work can continue after a client disconnects, so do
not blindly retry without the same ID.

The server has **no authentication** and defaults to `127.0.0.1:8091`. Do not
expose it to untrusted clients or publish it directly.

Run the offline tests with `npm test --prefix pi-agent`.
