"""Default spoken keyword sets for the Home Assistant fast path.

Kept in their own module so the matcher, the configuration defaults and the
web UI can share them without a config <-> services import cycle.
"""

from __future__ import annotations

# Verbs that start an on/off/open/close command, after normalization.
ON_WORDS: tuple[str, ...] = ("αναψε", "αναψτε", "ανοιξε", "ανοιξτε", "turn on", "switch on", "enable")
OFF_WORDS: tuple[str, ...] = (
    "κλεισε",
    "κλειστε",
    "σβησε",
    "σβηστε",
    "σβησετε",
    "turn off",
    "switch off",
    "disable",
)
OPEN_WORDS: tuple[str, ...] = ("ανεβασε", "ανεβαστε", "open the cover", "open cover")
CLOSE_WORDS: tuple[str, ...] = ("κατεβασε", "κατεβαστε", "close the cover", "close cover")

# Generic device words: dropped when matching so "το φως βούδα" finds "Σποτ Βούδας".
GENERIC_WORDS: frozenset[str] = frozenset(
    {
        "φως",
        "φωτα",
        "light",
        "lights",
        "lamp",
        "lamps",
        "bulb",
        "bulbs",
        "λαμπα",
        "λαμπακι",
        "switch",
        "switches",
        "plug",
        "plugs",
        "πριζα",
        "διακοπτης",
        "ρολο",
        "ρολα",
        "τεντα",
        "cover",
        "shutter",
    }
)

__all__ = [
    "CLOSE_WORDS",
    "GENERIC_WORDS",
    "OFF_WORDS",
    "ON_WORDS",
    "OPEN_WORDS",
]
