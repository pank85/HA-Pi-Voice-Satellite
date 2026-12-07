"""Module entrypoint for `python -m ha_pi_voice_satellite`."""

from __future__ import annotations

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
