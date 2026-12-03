# Device control

The UI uses a separate short-lived ESPHome native API connection for device options; it does not share the service's voice subscription. Each command rediscovers the entity and validates its type and value before sending it. Restart, reset, safe-mode, OTA and shutdown identities are excluded. State can be unknown when an initial update does not arrive during the bounded collection window. A submitted command is not confirmation that the device applied it.

Select options are a list of strings; number options contain min, max, step and unit. Tests fake the ESPHome client and inject UI controller functions; no satellite is required.
