"""Read-only charger observations during a charger status server outage."""

from __future__ import annotations

from datetime import timedelta
from typing import Any, TYPE_CHECKING

from .summary import SUMMARY_IDLE_TTL, read_deadline_active

if TYPE_CHECKING:
    from .coordinator import EnphaseCoordinator

SUMMARY_UNTIL = "outage_summary_until"
REPORT_UNTIL = "outage_report_until"
READINGS = "outage_summary"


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


def apply_outage_summary(
    coord: EnphaseCoordinator, data: dict[str, dict[str, object]]
) -> None:
    """Never merge fallback values into control, discovery or power inputs."""
    summary = coord.summary
    for row in data.values():
        # An empty result supersedes any earlier reload evidence only once
        # the degraded poll has actually evaluated this charger.
        for key in (READINGS, SUMMARY_UNTIL, REPORT_UNTIL):
            row.pop(key, None)
        if coord.cached_reload:
            row[READINGS] = {}
    for item in summary.fresh_rows():
        if not isinstance(item, dict) or item.get("isRetired"):
            continue
        serial = str(item.get("serialNumber"))
        if serial not in coord.serials:
            continue
        # Reuse the gateway parser's duplicate, source health and timezone checks.
        snapshot = summary.gateway_connectivity(serial)
        if snapshot is None or snapshot.received_at is None:
            continue
        stamp = snapshot.reported_at
        if stamp is None or stamp > snapshot.received_at:
            continue
        row = data.setdefault(serial, {})
        row[SUMMARY_UNTIL] = summary.read_deadline()
        fields: dict[str, Any] = {"last_reported_at": stamp.isoformat()}
        row[READINGS] = fields
        lifetime = coord.energy._apply_lifetime_guard(
            serial, item.get("lifeTimeConsumption"), row, allow_reset=False
        )
        if lifetime is not None:
            fields.update(lifetime_kwh=lifetime, sampled_at_utc=stamp.isoformat())
        if (snapshot.received_at - stamp).total_seconds() >= SUMMARY_IDLE_TTL:
            continue
        row[REPORT_UNTIL] = stamp + timedelta(seconds=SUMMARY_IDLE_TTL)
        status = item.get("status")
        if isinstance(status, str) and status.strip():
            fields["status"] = status.strip()
        phase = item.get("phaseMode")
        if str(phase) in {"1", "3"}:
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
