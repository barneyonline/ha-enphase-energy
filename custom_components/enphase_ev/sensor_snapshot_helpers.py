"""Shared normalization helpers for decomposed sensor feature modules."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import cast
import math

from homeassistant.const import UnitOfPower
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util.unit_conversion import PowerConverter

from homeassistant.util import dt as dt_util


def charger_flag_truthiness(value: object) -> bool | None:
    """Preserve Python truthiness for flags that do not parse text tokens."""
    if value is None:
        return None
    try:
        return bool(value)
    except Exception:  # noqa: BLE001
        return None


def localize_charger_timestamp(value: object) -> str | None:
    """Format a charger epoch or ISO timestamp in Home Assistant local time."""
    if isinstance(value, (int, float)):
        try:
            dt = datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (ValueError, OverflowError, OSError):
            return None
    elif isinstance(value, str):
        cleaned = value.strip().removesuffix("[UTC]")
        # A date without a time can also carry Enphase's UTC suffix.
        if cleaned.endswith("Z"):
            cleaned = cleaned[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(cleaned)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
    else:
        return None
    try:
        return dt_util.as_local(dt).isoformat(timespec="seconds")  # type: ignore[no-any-return]
    except OverflowError:
        return None


def parse_gateway_timestamp(value: object) -> datetime | None:
    """Normalize a cloud timestamp to a timezone-aware UTC datetime."""

    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    timestamp_seconds: float | None = None
    if isinstance(value, (int, float)):
        try:
            timestamp_seconds = float(value)
        except Exception:  # noqa: BLE001
            timestamp_seconds = None
    elif isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None
        try:
            timestamp_seconds = float(cleaned)
        except Exception:
            timestamp_seconds = None
        if timestamp_seconds is None:
            normalized = cleaned.replace("[UTC]", "").replace("Z", "+00:00")
            parsed = dt_util.parse_datetime(normalized)
            if parsed is None:
                try:
                    parsed = datetime.fromisoformat(normalized)
                except Exception:  # noqa: BLE001
                    return None
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return cast(datetime, parsed.astimezone(timezone.utc))
    if timestamp_seconds is None:
        return None
    if timestamp_seconds > 1_000_000_000_000:
        timestamp_seconds /= 1000.0
    try:
        return datetime.fromtimestamp(timestamp_seconds, tz=timezone.utc)
    except Exception:  # noqa: BLE001
        return None


# Compatibility name retained for existing sensor tests and imports.
_gateway_parse_timestamp = parse_gateway_timestamp


def restore_power_w(state: object) -> int | None:
    """Convert a legacy restored display value back to native watts."""
    attrs = getattr(state, "attributes", {}) or {}
    unit = attrs.get("unit_of_measurement", UnitOfPower.WATT)
    try:
        raw = getattr(state, "state", None)
        if raw is None:
            return None
        numeric = float(raw)
        value = PowerConverter.convert(numeric, unit, UnitOfPower.WATT)
        return int(round(value)) if math.isfinite(value) else None
    except (TypeError, ValueError, HomeAssistantError):
        return None
