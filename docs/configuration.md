# Configuration and speech

## Conversation modes and speech providers

By default a transcript goes to the embedded Pi agent. When Home Assistant URL
and token are configured, recognized simple HA commands can use the REST fast
path first. A command that cannot be parsed or resolved falls through to the
agent; an HA request or service-call error is not a guaranteed fallback and can
fail the turn.

Home Assistant-only mode (`HASS_ONLY=true` or `[homeassistant] only = true`)
requires `HASS_TOKEN` and never calls the agent: unmatched transcripts get a
fixed Greek not-understood reply. It supports only simple HA commands and
entity matching, not general conversation. Audio and STT/TTS still use the
configured satellite and speech providers.

Entity matching compares the spoken target against friendly names, entity ids
and Assist aliases (read from the HA entity registry over the WebSocket API;
names only if that is unavailable). The entity list is cached in
`ha_entities.json` next to `satellite.toml`, refreshed in the background after
an hour (a turn always answers from the old cache and never waits for HA) and
on demand from the HA FastPath page. A failed refresh keeps serving the stale
cache. The keyword sets (`on_words`, `off_words`, `open_words`, `close_words`,
`generic_words` in `[homeassistant]`, editable in the UI) replace the built-in
Greek/English defaults when set.

The voice system prompt is configurable as `[pi] system_prompt`
(`PI_SYSTEM_PROMPT`), also on the Settings page. It is prepended to every
transcribed request and may contain `{language}` (spoken language name) and
`{language_code}` (ISO code). Empty means the built-in speakable-answer prompt.

`tcp://` STT and TTS URIs select Wyoming services (normally Whisper and Piper);
HTTP(S) URIs select OpenAI-compatible speech endpoints. Supply their keys as
needed. The UI does not provision a provider. Defaults are Greek
(`STT_LANGUAGE=el`, `PI_REPLY_LANGUAGE=el`) and Piper voice
`el_GR-rapunzelina-medium`.

## Fast path vs. AI

The fast path exists for latency. A simple command such as "turn on the kitchen
light" can be matched to an entity and sent to Home Assistant over REST in
milliseconds. A general LLM turn has to transcribe, build context, call the
model, maybe call a tool, and synthesize an answer, which can take seconds. Keep
basic home control on the fast path and let the agent handle conversation,
ambiguous requests and multi-step work. When the fast path cannot parse or
resolve a command, it falls through to the agent.

## Configuration and credentials

Runtime precedence in the Python app is environment variable, then TOML value,
then built-in default. The device host is required. Secrets are environment
variables, never TOML. In Compose, `/config/.env` supplies them at container
start. The LLM URL and model are environment-only runtime settings (no TOML
equivalent) so the Pi agent can read the same file.

| Purpose | Environment variable | Default / notes |
| --- | --- | --- |
| ESPHome native API | `SATELLITE_HOST`, `SATELLITE_PORT`, `SATELLITE_NOISE_PSK`, `SATELLITE_PASSWORD` | Host required; port 6053; PSK or legacy password as configured on the device |
| Pi agent (app side) | `PI_AGENT_URL` | `http://127.0.0.1:8091` |
| Pi agent (runtime side) | `PI_HOST`, `PI_PORT`, `PI_SESSION_DIR`, `PI_WORKSPACE`, `ENV_FILE`, `PI_CODING_AGENT_DIR` | `127.0.0.1`, `8091`, `./sessions` (Compose: `/data/sessions`), app cwd (Compose: `/data`), unset, unset (Compose: `/config/pi-agent`) |
| LLM | `LLM_URL`, `LLM_MODEL`, `LLM_API_KEY` | URL and model required for the service; key is secret |
| Pi reply | `PI_REPLY_LANGUAGE`, `PI_SYSTEM_PROMPT` | `el`, built-in prompt |
| Web search | `TAVILY_API_KEY`, `BRAVE_SEARCH_API_KEY`, `TAVILY_SEARCH_URL`, `SEARXNG_URL` | Tavily wins, then Brave, then keyless SearXNG if configured |
| Optional HA commands | `HASS_URL`, `HASS_TOKEN`, `HASS_ONLY` | `http://127.0.0.1:8123`, secret token, `false` |
| STT | `STT_URI`, `STT_MODEL`, `STT_LANGUAGE`, `STT_API_KEY` | `tcp://127.0.0.1:10300`, `small`, `el`; key for HTTP provider |
| TTS | `TTS_URI`, `TTS_VOICE`, `TTS_MODEL`, `TTS_LENGTH_SCALE`, `TTS_API_KEY` | `tcp://127.0.0.1:10200`, `el_GR-rapunzelina-medium`, `tts-1`, `1.15` |
| Audio / service | `REQUEST_TIMEOUT`, `MAX_CAPTURE_SECONDS`, `SILENCE_SECONDS`, `SPEECH_THRESHOLD`, `OUTPUT_SAMPLE_RATE`, `RECONNECT_INITIAL`, `RECONNECT_MAX`, `LOG_LEVEL` | `60`, `30`, `0.8`, `500`, `16000`, `1`, `30`, `INFO` |

Loopback defaults apply to source deployments; Compose's initial TOML
substitutes `host.docker.internal` for the default Wyoming addresses. The
ESPHome Noise PSK authenticates the native device connection and is **not** a
Home Assistant long-lived access token. `HASS_TOKEN` is a separate credential
used only for optional HA REST commands. Neither belongs in version control.
