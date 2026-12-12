"""Verify the installed Home Assistant runtime against the HACS minimum."""

import json
from pathlib import Path

from homeassistant.const import __version__

expected = json.loads((Path(__file__).resolve().parents[1] / "hacs.json").read_text())[
    "homeassistant"
]
if __version__ != expected:
    raise SystemExit(f"Expected Home Assistant {expected}, got {__version__}")
print(f"Home Assistant {__version__}")
