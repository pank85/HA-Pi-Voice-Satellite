# HA speech matching

The HA fast path normalizes Greek accents before recognizing singular and plural imperative forms. Verb matches require a word boundary. Keyword sets (on/off/open/close words and generic device words) are configurable per install (`[homeassistant]` in the TOML, edited in the Settings UI) and fall back to the built-in Greek/English defaults when unset.

Entity matching retains its confidence threshold and ambiguity margin, with a guarded token-level fallback for multi-word STT distortions: each spoken token must independently match a distinct entity-name token above the minimum similarity floor. Candidate names are the friendly name, the entity id and the entity's Assist aliases. Aliases live in the HA entity registry, which the REST API does not expose, so they are read over the HA WebSocket API (`config/entity_registry/list`); any failure degrades to name-only matching instead of failing the turn.

The entity list is cached in `ha_entities.json` next to `satellite.toml` and shared by the satellite process and the web UI. The cache holds entity id, friendly name, domain and aliases, is refreshed lazily after one hour (TTL) or on demand from the Settings button, and keeps serving stale entries when a refresh fails. Tests use mock HTTP transport, a fake websocket and production transcript examples, and cover ambiguous names.
