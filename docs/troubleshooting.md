# Troubleshooting

- Check the ESPHome native API host, port and encryption key, and ensure no
  other client occupies the voice-assistant subscription.
- Check provider URLs from inside the container or process network namespace;
  host loopback inside a container is not the Docker host.
- Verify Piper has the selected voice and that the LLM endpoint accepts
  `LLM_API_KEY`; check `docker compose ... logs app` for model errors.
- If audio capture cuts off too soon, tune `SILENCE_SECONDS` and
  `SPEECH_THRESHOLD`. Check `OUTPUT_SAMPLE_RATE` against the speaker chain.
- Review `docker compose -f deploy/docker-compose.yml logs -f app` for service
  errors. Never share credentials in logs or support requests.

See [Deployment](deployment.md) for step-by-step deployment notes and
`firmware/README.md` for firmware background; where older instructions differ,
use the validation caution in [Firmware](firmware.md) for the modified
firmware.
