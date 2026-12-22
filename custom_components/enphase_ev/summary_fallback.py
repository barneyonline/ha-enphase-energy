"""Read-only charger observations during a charger status server outage."""

from __future__ import annotations

from datetime import datetime, timedelta
from collections.abc import Collection, Mapping
from typing import Any, TYPE_CHECKING

from homeassistant.util import dt as dt_util

from .scalar_helpers import coerce_snapshot_bool, coerce_evse_int
from .const import EVSE_LAST_REPORT_FALLBACK
from .summary import (
    SUMMARY_IDLE_TTL,
    charger_sample_datetime,
    read_deadline_active,
    normalized_summary_value,
)

if TYPE_CHECKING:
    from .coordinator import EnphaseCoordinator

SUMMARY_UNTIL = "outage_summary_until"
REPORT_UNTIL = "outage_report_until"
READINGS = "outage_summary"
LATEST_REPORT = "outage_latest_report"
CARRIED_METER = "outage_lifetime_kwh"


def _report_deadline(stamp: datetime) -> datetime:
    """Give live and restored device reports the same freshness window."""
    return stamp + timedelta(seconds=SUMMARY_IDLE_TTL)


def restored_report_deadline(row: Mapping[str, object]) -> datetime | None:
    """Bound pre-outage reload evidence by the device report as well as its cache."""
    stamp = charger_sample_datetime(row.get("last_reported_at"))
    if row.get(EVSE_LAST_REPORT_FALLBACK) or stamp is None or stamp > dt_util.utcnow():
        return None
    return _report_deadline(stamp)


def uses_outage_summary(coord: EnphaseCoordinator, row: Mapping[str, object]) -> bool:
    """Select the same evidence for availability and published values."""
    return READINGS in row and not coord.evse_status_available


def outage_readings(row: dict[str, Any]) -> dict[str, Any]:
    """Expire live observations independently of the historical readings."""
    if not read_deadline_active(row.get(SUMMARY_UNTIL)):
        return {}
    readings: dict[str, Any] = row[READINGS]
    if read_deadline_active(row.get(REPORT_UNTIL)):
        return readings
    return {
        key: readings[key]
        for key in ("last_reported_at", "lifetime_kwh", "sampled_at_utc")
        if key in readings
    }


def guarded_meter_reading(
    reading: dict[str, Any], restored: float | None
) -> dict[str, Any]:
    """Pair a restored higher total with no timestamp from a rejected sample."""
    sample = reading.get("lifetime_kwh")
    if restored is not None and sample is not None and round(sample, 2) < restored:
        return {"lifetime_kwh": restored}
    return reading


def apply_outage_summary(
    coord: EnphaseCoordinator,
    data: dict[str, dict[str, object]],
    *,
    removed_serials: Collection[str] = (),
) -> None:
    """Never merge fallback values into control, discovery or power inputs."""
    summary = coord.summary
    available, stale, _ = summary.publication_health
    if coord.cached_reload and (not available or stale):
        # Retain the original per-field deadlines until a successful response.
        return
    for row in data.values():
        # An empty result supersedes any earlier reload evidence only once
        # the degraded poll has actually evaluated this charger.
        for key in (READINGS, SUMMARY_UNTIL, REPORT_UNTIL):
            row.pop(key, None)
        if coord.cached_reload:
            row[READINGS] = {}
    for serial, item, snapshot in summary.fresh_charger_observations(
        coord.serials.difference(removed_serials)
    ):
        received = snapshot.received_at
        assert received is not None
        stamp = charger_sample_datetime(item.get("lastReportedAt"))
        if stamp is None or stamp > received:
            continue
        row = data.setdefault(serial, {})
        # Keep the latest device timestamp across empty and failed reads.
        # Envelope timestamps are cloud observations, not charger reports.
        previous = charger_sample_datetime(row.get(LATEST_REPORT))
        if not row.get(EVSE_LAST_REPORT_FALLBACK):
            core = charger_sample_datetime(row.get("last_reported_at"))
            if (
                core is not None
                and core <= received
                and (previous is None or core > previous)
            ):
                previous = core
        if previous is not None and stamp < previous:
            continue
        row[LATEST_REPORT] = stamp
        row[SUMMARY_UNTIL] = summary.read_deadline()
        fields: dict[str, Any] = {"last_reported_at": stamp.isoformat()}
        row[READINGS] = fields
        lifetime = coord.energy.outage_lifetime_kwh(
            serial, item.get("lifeTimeConsumption"), row
        )
        if lifetime is not None:
            fields.update(lifetime_kwh=lifetime, sampled_at_utc=stamp.isoformat())
            # This carry-forward belongs only to the historical meter.
            row[CARRIED_METER] = lifetime
        deadline = _report_deadline(stamp)
        if received >= deadline:
            continue
        row[REPORT_UNTIL] = deadline
        status = normalized_summary_value(item.get("status"))
        if isinstance(status, str) and status:
            fields["status"] = status
        fields["commissioned"] = coerce_snapshot_bool(item.get("commissioningStatus"))
        fields["dlb_enabled"] = coerce_snapshot_bool(item.get("dlbEnabled"))
        fields["reporting_interval"] = coerce_evse_int(item.get("reportingInterval"))
        phase = normalized_summary_value(item.get("phaseMode"))
        if str(phase) in {"1", "3", "1P", "3P"}:
            fields["phase_mode"] = phase
        connected = item.get("isConnected")
        if (connected is True and status == "NORMAL") or (
            connected is False and status == "OFFLINE"
        ):
            fields.update(
                connected=connected,
                is_connected=connected,
                connection=item.get("activeConnection"),
            )
        fields["gateway_connected"] = snapshot.connected
