"""Bound inverter power by provider sample age and local receipt time."""

from __future__ import annotations
from dataclasses import dataclass
from datetime import datetime, timedelta
import math
import time
from typing import TYPE_CHECKING, cast
from homeassistant.util import dt as dt_util
from .parsing_helpers import coerce_optional_float
from .sensor_snapshot_helpers import parse_gateway_timestamp as _gateway_parse_timestamp

if TYPE_CHECKING:
    from .coordinator import EnphaseCoordinator


@dataclass(frozen=True, slots=True)
class InverterPower:
    """One complete power measurement, bounded by acquisition and provider age."""

    watts: float | None
    deadline: datetime


def inverter_power(
    coord: EnphaseCoordinator,
    members: tuple[str, ...],
    expired: dict[str, datetime],
) -> InverterPower | None:
    """Read one complete sample without changing acquisition state."""
    if not members:
        return None
    now = cast(datetime, dt_util.utcnow())
    mono = time.monotonic()
    age = coord.inverter_power_expiry_seconds
    deadlines: dict[str, datetime] = {}
    values: list[float] = []
    for serial in members:
        snapshot = coord.inverter_data(serial)
        if not snapshot:
            return None
        telemetry = snapshot.get("telemetry")
        if not isinstance(telemetry, dict) or "power" not in telemetry:
            prior = expired.get(serial)
            if prior is None:
                return None
            deadlines[serial] = min(prior, now)
            continue
        raw = telemetry["power"]
        value = coerce_optional_float(raw)
        if (
            isinstance(raw, bool)
            or value is None
            or not math.isfinite(value)
            or value < 0
        ):
            return None
        stamp = coord.inverter_power_received_mono(serial)
        if (
            not isinstance(stamp, (float, int))
            or isinstance(stamp, bool)
            or not 0 <= stamp <= mono
        ):
            return None
        deadline = now + timedelta(seconds=age - (mono - stamp))
        samples = telemetry.get("sampled_at")
        if isinstance(samples, dict) and "power" in samples:
            sample = _gateway_parse_timestamp(samples["power"])
            if sample is None or sample > now:
                return None
            deadline = min(deadline, sample + timedelta(seconds=age))
        deadlines[serial] = deadline
        values.append(value)
    earliest = min(deadlines.values())
    return InverterPower(math.fsum(values) if earliest > now else None, earliest)
