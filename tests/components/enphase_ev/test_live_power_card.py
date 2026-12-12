"""Check the translated flow and control labels used by the Live Power card."""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3] / "custom_components" / "enphase_ev"


def test_live_power_card_distinguishes_directions_and_actions() -> None:
    """Every locale must distinguish opposite flows, idle and session actions."""
    for path in [ROOT / "strings.json", *(ROOT / "translations").glob("*.json")]:
        messages = json.loads(path.read_text(encoding="utf-8"))["common"]
        for states in (
            ("importing", "exporting", "idle"),
            ("charging", "discharging", "idle"),
            ("producing", "consuming"),
            ("start_short", "stop_short"),
            ("enabled", "disabled"),
        ):
            labels = {
                messages[f"live_power_card_{state}"].strip().casefold()
                for state in states
            }
            assert len(labels) == len(states), f"{path.name}: {states}"
