# Troubleshoot the stack

Paste this into an AI assistant with access to your clone and Docker host. Never
share access tokens, API keys, Wi-Fi passwords or encryption keys in chat.

```text
Help me troubleshoot this voice satellite installation. Read the repo README,
Compose file and firmware documentation first. Do not edit files or restart
services without explaining why and asking me first. Inspect container status,
health and relevant sanitized logs; do not print environment variables, secret
files or credentials. Verify the configured ESPHome native API connection,
Wyoming STT/TTS connectivity, and the selected HA-only or embedded Pi agent path in that
order. Remember that localhost inside a container is not the Docker host.

Explain each finding and give me the smallest safe next check. Distinguish a
container being alive from its model being ready, and explain which checks
require a real satellite and audible mic/speaker testing. Do not route audio
through Home Assistant or spawn a separate agent process.
```
