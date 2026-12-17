"""Read-only outage observations and measurement clocks for one entry."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Literal

from .const import CLOUD_TELEMETRY_STALE_AFTER_S
from .sensor_battery_helpers import battery_last_reported_snapshot
from .summary import charger_sample_datetime

if TYPE_CHECKING:
    from .coordinator import EnphaseCoordinator
    from .state_models import EndpointFamilyHealth


def transient_failure(health: EndpointFamilyHealth) -> bool:
    """Provider and transport errors do not establish missing capability."""
    return (
        health.transport_failure
        or health.last_status == 429
        or 500 <= (health.last_status or 0) < 600
    )


@dataclass(frozen=True, slots=True)
class CloudIncident:
    """Count affected services once and retain evidence through partial recovery."""

    phase: Literal["ok", "outage", "recovering"] = "ok"
    started: datetime | None = None
    affected: frozenset[str] = frozenset()
    stale: tuple[tuple[str, str], ...] = ()

    def observe(
        self, failed: frozenset[str], stale: dict[str, str], now: datetime
    ) -> CloudIncident:
        readings = tuple(sorted(stale.items()))
        if len(failed) >= 3:
            return CloudIncident(
                "outage", self.started or now, self.affected | failed, readings
            )
        if self.phase == "outage" or self.affected.intersection(failed):
            return CloudIncident("recovering", self.started, self.affected, readings)
        return CloudIncident(stale=readings)


def _report_time(summary: Callable[[], Mapping[str, object]]) -> object:
    """An incomplete device inventory must not erase other source clocks."""
    try:
        return summary().get("latest_reported")
    except (AttributeError, TypeError, ValueError, RuntimeError, OverflowError):
        return None


def measurement_stale(now: datetime, stamp: datetime) -> bool:
    """Use one expiry boundary for telemetry and its status marker."""
    return (now - stamp).total_seconds() >= CLOUD_TELEMETRY_STALE_AFTER_S


def stale_sources(
    coord: EnphaseCoordinator, now: datetime, data: Mapping[str, Mapping[str, object]]
) -> dict[str, str]:
    """Use measurement timestamps, not changing values or HTTP receipt times."""
    sources: dict[str, object] = {
        "site_energy": getattr(coord.energy, "source_timestamp", None),
        "battery": _report_time(lambda: battery_last_reported_snapshot(coord)),
        "gateway": _report_time(coord.gateway_inventory_summary),
        "charger": min(
            (
                stamp
                for row in data.values()
                if (stamp := charger_sample_datetime(row.get("last_reported_at")))
                is not None
            ),
            default=None,
        ),
    }
    sun = coord.hass.states.get("sun.sun")
    if (
        sun is not None
        and sun.state == "above_horizon"
        and (now - sun.last_changed).total_seconds() >= CLOUD_TELEMETRY_STALE_AFTER_S
    ):
        if coord.include_inverters:
            sources["microinverters"] = _report_time(
                coord.microinverter_inventory_summary
            )
        if not coord.mqtt_power_readings_available:
            sources["current_power"] = coord.current_power_snapshot.sample_utc
    return {
        key: stamp.isoformat()
        for key, stamp in sources.items()
        if isinstance(stamp, datetime)
        and stamp.tzinfo is not None
        and measurement_stale(now, stamp)
    }
