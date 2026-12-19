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
    expiry_key: tuple[float | None, datetime | None]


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
    receipt_deadlines: list[float] = []
    source_deadlines: list[datetime] = []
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
            source_deadlines.append(min(prior, now))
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
        receipt_deadlines.append(stamp + age)
        samples = telemetry.get("sampled_at")
        if isinstance(samples, dict) and "power" in samples:
            sample = _gateway_parse_timestamp(samples["power"])
            if sample is None or sample > now:
                return None
            source_deadlines.append(sample + timedelta(seconds=age))
        values.append(value)
    receipt_deadline = min(receipt_deadlines, default=None)
    source_deadline = min(source_deadlines, default=None)
    if receipt_deadline is not None:
        source_deadlines.append(now + timedelta(seconds=receipt_deadline - mono))
    earliest = min(source_deadlines)
    return InverterPower(
        math.fsum(values) if earliest > now else None,
        earliest,
        (receipt_deadline, source_deadline),
    )
