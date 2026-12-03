# Set up the stack

Paste this into an AI assistant that can inspect your local clone and Docker
host. Do not paste credentials into chat.

```text
Help me set up this repository's unified Docker Compose stack. First read the
README, deploy/docker-compose.yml and the firmware documentation. Check Docker
and Compose availability and check for host port conflicts without stopping or
modifying existing containers. Explain the required device firmware and help me
start the stack using the documented commands after I approve.

Guide me through the local settings UI: satellite address and encryption key,
Home Assistant URL and token, HA-only mode or the optional Hermes endpoint,
speech providers, and speaker/microphone settings. Ask me to enter secrets
privately in the UI, never in chat or source control. Explain that services on
the Docker host must listen on an interface reachable from containers and that
settings require a satellite restart. Help me verify service health, then test a
supported HA command on the physical device. Do not claim that healthchecks
prove end-to-end voice or that HA-only handles every Assist command.
```
