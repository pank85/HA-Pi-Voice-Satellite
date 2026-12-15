# Pi agent

The voice application runs this agent as a supervised child inside its single
container. It listens on loopback (`127.0.0.1:8091` by default) and the Python
application reaches it through `PI_AGENT_URL`; Home Assistant's fast path stays
ahead of it. `deploy/container-entrypoint.py` starts it before the UI and the
satellite.

The agent uses `@earendil-works/pi-coding-agent`, which provides the full agent
loop, tools, extensions and persistent session storage. Sessions are
append-only files under `PI_SESSION_DIR` and are resumed after a restart; the
lower-level `pi-durable` package was not used because it does not run the full
coding-agent toolset.

For local development outside the container:

```sh
npm ci --prefix pi-agent
npm start --prefix pi-agent
```

## Provider and model

The service uses one OpenAI-compatible chat-completions endpoint:

- `LLM_URL` — base URL, normally ending in `/v1`
- `LLM_MODEL` — model id sent to that endpoint
- `LLM_API_KEY` — optional bearer key

These values come from the process environment or from `ENV_FILE`
(`/config/.env` in Docker). No Pi CLI model configuration is used.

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

## Home Assistant

The agent gets a `home_assistant` tool when both `HASS_URL` and `HASS_TOKEN`
are set. It can read the installation identity, list and inspect entities, and
call services. Credentials stay in the deployment environment; the model is
told never to ask for or print them. Without the tool the agent can still
answer general HA questions but cannot act on the installation.

## HTTP API

`GET /health` checks the HTTP process. `POST /turn` accepts JSON such as
`{"text":"Hello","requestId":"unique-turn-id"}` and returns `{"text":"..."}`.
Reuse a request ID to retrieve the same turn's result after a restart; use a
new ID for each new turn. Work can continue after a client disconnects, so do
not blindly retry without the same ID.

`POST /reset` takes no body and returns `{"id":"<new session id>"}`. It waits
for any in-flight turn, disposes the current session, clears the request replay
cache, and starts a new durable session with the same model and tools. Old
request IDs are no longer replayed after a reset.

The server has **no authentication** and defaults to `127.0.0.1:8091`. Do not
expose it to untrusted clients or publish it directly.
Run the offline tests with `npm test --prefix pi-agent`.

## Inactivity and permissions

`PI_SESSION_IDLE_SECONDS` is a non-negative integer, default `1800` (30 minutes);
`0` disables inactivity resets. On the first new request after the timeout,
the agent starts a fresh session and clears its request replay cache. Replay
requests do not reset or extend the session. Old JSONL transcripts remain on disk.
Activity is persisted across restarts. Configure the system clock and `TZ` for
accurate local time and timezone in each turn.

Pi has read, bash, edit and write tools in addition to configured integrations.
These run with the service user privileges and can access its files, environment
and network. Use a dedicated least-privilege account and keep the unauthenticated
agent API on loopback; a container is not protection for mounted secrets.
