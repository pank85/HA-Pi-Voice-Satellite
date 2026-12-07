import asyncio
import os
import sys

from aioesphomeapi import APIClient
from aioesphomeapi.model import LogLevel

# Stream the satellite's own logs for N seconds (default 360).
# Requires SATELLITE_HOST and (optionally) SATELLITE_NOISE_PSK / SATELLITE_PORT.
# Kill leftover `esphome run` processes first: they hold the log subscription.


async def main() -> None:
    cli = APIClient(
        os.environ["SATELLITE_HOST"],
        int(os.environ.get("SATELLITE_PORT", "6053")),
        noise_psk=os.environ.get("SATELLITE_NOISE_PSK"),
    )
    await cli.connect(login=True)

    def on_log(msg):
        text = (
            msg.message.decode(errors="replace")
            if isinstance(msg.message, bytes)
            else str(msg.message)
        )
        print(f"[{msg.level}] {text}", flush=True)

    # subscribe_logs returns a functools.partial: never await it.
    cli.subscribe_logs(on_log, log_level=LogLevel.LOG_LEVEL_DEBUG)
    await asyncio.sleep(int(sys.argv[1]) if len(sys.argv) > 1 else 360)
    await cli.disconnect()


asyncio.run(main())
