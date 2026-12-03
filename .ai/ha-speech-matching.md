# HA speech matching

The HA fast path normalizes Greek accents before recognizing singular and plural imperative forms. Verb matches require a word boundary. Entity matching retains its confidence threshold and ambiguity margin, with a guarded token-level fallback for multi-word STT distortions: each spoken token must independently match a distinct entity-name token above the minimum similarity floor. Tests use mock HTTP transport and cover production transcript examples and ambiguous names.
