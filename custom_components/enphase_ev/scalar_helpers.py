"""Normalize scalar values using the integration's explicit payload policies."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
import math
from typing import Any


def mapping_or_empty(value: object) -> dict[str, Any]:
    """Return a mapping payload, or an empty mapping for malformed nested data."""

    return value if isinstance(value, dict) else {}


def first_mapping_or_empty(value: object) -> dict[str, Any]:
    """Return the first mapping from a nested list/dict payload."""

    if isinstance(value, dict):
        return value
    if isinstance(value, list) and value:
        first = value[0]
        if isinstance(first, dict):
            return first
    return {}


def charger_connector_status_value(
    charger: Mapping[str, object], connector: Mapping[str, object]
) -> object:
    """Return the charger-level status with the connector as fallback."""
    return charger.get("connectorStatusType") or connector.get("connectorStatusType")


def charger_last_report(charger: Mapping[str, object]) -> object:
    return (
        charger.get("lst_rpt_at")
        or charger.get("lastReportedAt")
        or charger.get("last_reported_at")
    )


def charger_status_reported_at(charger: Mapping[str, object]) -> object:
    return charger.get("status_reported_at") or charger_last_report(charger)


def coerce_device_serial(value: object) -> str | None:
    """Accept textual and integer serials from device inventories."""
    if type(value) not in (str, int):
        return None
    return str(value or "").strip() or None


def battery_charge_percent(value: float | str | None) -> int | None:
    """Represent aggregate battery charge as a whole percent."""
    if value is None:
        return None
    try:
        return math.floor(float(value))
    except (TypeError, ValueError, OverflowError):
        return None


def coerce_evse_bool(value: object) -> bool:
    """Normalize the charger status and Summary flag encoding."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes", "y")
    return False


def coerce_evse_int(value: object) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            return int(value)
        except Exception:
            return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return int(float(text))
        except Exception:
            return None
    return None


def coerce_snapshot_bool(value: object) -> bool | None:
    """Parse telemetry booleans without interpreting imperative enable/disable."""

    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in ("true", "1", "yes", "y", "enabled", "on"):
            return True
        if normalized in ("false", "0", "no", "n", "disabled", "off"):
            return False
    return None


def coerce_optional_bool(value: object) -> bool | None:
    """Parse capability booleans, including imperative enable/disable values."""

    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized == "enable":
            return True
        if normalized == "disable":
            return False
    return coerce_snapshot_bool(value)


def coerce_binary_bool(value: object) -> bool | None:
    """Parse an explicit flag whose numeric representation is limited to 0 or 1."""
    if isinstance(value, (int, float)) and value not in (0, 1):
        return None
    return coerce_optional_bool(value)


def sum_optional_values(values: object) -> float | None:
    """Sum valid finite samples, preserving missing versus a measured zero."""

    if not isinstance(values, list):
        return None
    total = 0.0
    found = False
    for item in values:
        if item is None:
            continue
        try:
            numeric = float(item)
        except Exception:  # noqa: BLE001 - tolerate malformed cloud scalars
            continue
        if numeric != numeric or numeric in (float("inf"), float("-inf")):
            continue
        total += numeric
        found = True
    return total if found else None


def snapshot_compatible_value(value: object) -> object:
    """Detach discovery values into JSON-compatible containers and scalars."""

    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        out: dict[str, object] = {}
        for key, item in value.items():
            try:
                key_text = str(key)
            except Exception:  # noqa: BLE001 - best-effort discovery metadata
                continue
            out[key_text] = snapshot_compatible_value(item)
        return out
    if isinstance(value, (list, tuple, set)):
        return [snapshot_compatible_value(item) for item in value]
    try:
        return str(value)
    except Exception:  # noqa: BLE001 - best-effort discovery metadata
        return None
