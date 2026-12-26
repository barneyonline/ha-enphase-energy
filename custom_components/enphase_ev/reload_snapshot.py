"""Detached read-only state transferred between config-entry lifecycles."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
import hmac
import json
import secrets
from typing import TYPE_CHECKING, cast

from .cloud_retry import ReadCooldown
from .const import (
    CONF_ACCESS_TOKEN,
    CONF_COOKIE,
    CONF_EAUTH,
    CONF_EMAIL,
    CONF_PASSWORD,
    CONF_REMEMBER_PASSWORD,
    CONF_SESSION_ID,
    CONF_SITE_ID,
    CONF_TOKEN_EXPIRES_AT,
    EVSE_AMP_BOUND_FIELDS,
    EVSE_AMP_SUMMARY_VALID_UNTIL,
    EVSE_CHARGER_SETTINGS_PAYLOAD_FIELDS,
    EVSE_LIVE_POWER,
    EVSE_POWER_VALID_UNTIL,
    EVSE_RESTORED_POWER_UNTIL,
    EVSE_SUMMARY_READ_FIELDS,
    EVSE_SESSION_HISTORY_PAYLOAD_FIELDS,
    EVSE_TIMESERIES_PAYLOAD_FIELDS,
)
from .snapshot_helpers import freeze_snapshot_mapping
from .summary import restore_summary_readings

if TYPE_CHECKING:
    from asyncio import Task
    from typing import Any
    from weakref import ReferenceType

    from .coordinator import EnphaseCoordinator
    from .evse_status_health import EvseStatusHandoff
    from .schedule_sync import ScheduleReadCooldown

_IDENTITY_FIELDS = (
    CONF_SITE_ID,
    CONF_ACCESS_TOKEN,
    CONF_COOKIE,
    CONF_EAUTH,
    CONF_EMAIL,
    CONF_PASSWORD,
    CONF_REMEMBER_PASSWORD,
    CONF_SESSION_ID,
    CONF_TOKEN_EXPIRES_AT,
)
_HANDOFF_KEY = secrets.token_bytes(32)
# Warmup reacquires control authority and optional readings without their own
# reusable publication clocks.
_UNCONFIRMED_CHARGER_FIELDS = {
    *EVSE_SESSION_HISTORY_PAYLOAD_FIELDS,
    *EVSE_TIMESERIES_PAYLOAD_FIELDS,
    EVSE_LIVE_POWER,
    EVSE_AMP_SUMMARY_VALID_UNTIL,
    *(keys.live_value for keys in EVSE_SUMMARY_READ_FIELDS.values()),
    *EVSE_CHARGER_SETTINGS_PAYLOAD_FIELDS,
    "charge_mode",
    "charge_mode_source",
    "charge_mode_pref",
    "charge_mode_pref_source",
    "schedule_type",
    *EVSE_AMP_BOUND_FIELDS,
    "charging_level",
    "charging_level_source",
    "charging_amps_supported",
    "charging_amps_supported_source",
    "connection",
    "ip_address",
    "reporting_interval",
    "is_connected",
    "is_locally_connected",
    "storm_guard_state",
    "storm_evse_enabled",
    *(
        field
        for flag in (
            "charge_mode_supported",
            "storm_guard_supported",
            "auth_feature_supported",
            "rfid_feature_supported",
            "plug_and_charge_supported",
        )
        for field in (flag, f"{flag}_source")
    ),
}


def reload_identity(data: Mapping[str, object]) -> bytes:
    """Compare the same site and credentials across awaits without retaining them."""
    fields = [data.get(key) for key in _IDENTITY_FIELDS]
    return hmac.digest(_HANDOFF_KEY, json.dumps(fields).encode(), "sha256")


@dataclass(frozen=True, slots=True, repr=False)
class ReloadHandoff:
    snapshot: ReloadSnapshot
    identity: bytes
    unload_s: float
    owner: ReferenceType[Task[Any]]


def _mutable_value(value: object) -> object:
    """Restore mutable payload containers without copying lifecycle objects."""

    if isinstance(value, Mapping):
        return {key: _mutable_value(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_mutable_value(item) for item in value]
    if isinstance(value, frozenset):
        return {_mutable_value(item) for item in value}
    return value


@dataclass(frozen=True, slots=True)
class ReloadCooldowns:
    cloud_until: float | None = None
    endpoints: tuple[tuple[str, ReadCooldown], ...] = ()
    scheduler: ReadCooldown | None = None
    schedule_reads: tuple[tuple[str, ScheduleReadCooldown], ...] = ()
    auth_settings: ReadCooldown | None = None
    summary: ReadCooldown | None = None
    charger_status: EvseStatusHandoff | None = None
    session_history: ReadCooldown | None = None
    site_energy: ReadCooldown | None = None
    timeseries: tuple[tuple[str, ReadCooldown], ...] = ()
    charger_config: tuple[tuple[str, float], ...] = ()


@dataclass(frozen=True, slots=True)
class ReloadSnapshot:
    """Read-facing cache only; never retain sessions, managers, tasks, or locks."""

    site_id: str
    discovery: Mapping[str, object]
    chargers: Mapping[str, object]
    configured_serials: frozenset[str]
    last_success_utc: datetime | None
    last_update_success: bool
    charger_read_expires_utc: datetime | None = None
    cooldowns: ReloadCooldowns = ReloadCooldowns()

    @classmethod
    def capture(cls, coordinator: EnphaseCoordinator) -> ReloadSnapshot:
        return cls(
            site_id=coordinator.site_id,
            discovery=freeze_snapshot_mapping(coordinator.discovery_snapshot.capture()),
            chargers=freeze_snapshot_mapping(coordinator.data or {}),
            configured_serials=frozenset(coordinator._configured_serials),
            last_success_utc=coordinator.last_success_utc,
            last_update_success=coordinator.last_update_success,
            charger_read_expires_utc=coordinator.reload_read_deadline,
            cooldowns=coordinator.capture_reload_cooldowns(),
        )

    def apply(self, coordinator: EnphaseCoordinator) -> None:
        """Seed discovery and telemetry, preserving new entry configuration."""

        if coordinator.site_id != self.site_id:
            raise ValueError("Cannot restore reload state for a different site")
        configured_serials = set(coordinator.serials)
        configured_order = list(coordinator._serial_order)
        coordinator.discovery_snapshot.apply(_mutable_value(self.discovery))
        coordinator._discovery_snapshot_loaded = True
        if coordinator.config_entry is not None:
            coordinator.apply_config_entry_data(coordinator.config_entry.data)
        # Entry serials can still contain retired chargers. An unchanged selection
        # must retain the previous lifecycle's discovery, including an empty list,
        # while waiting for fresh inventory. Explicit selection changes take effect
        # immediately and are subsequently reconciled by live discovery.
        if configured_serials == self.configured_serials:
            serial_order = list(cast(tuple[str, ...], self.discovery["serial_order"]))
        else:
            serial_order = configured_order
        if coordinator.site_only:
            serial_order = []
        coordinator._serial_order = serial_order
        coordinator.serials = set(serial_order)
        coordinator.always_update = coordinator.site_only or not coordinator.serials
        chargers = cast(dict[str, dict[str, object]], _mutable_value(self.chargers))
        chargers = {
            serial: {
                field: value
                for field, value in payload.items()
                if field not in _UNCONFIRMED_CHARGER_FIELDS
            }
            for serial, payload in chargers.items()
            if serial in coordinator.serials
        }
        for payload in chargers.values():
            restore_summary_readings(payload)
            if payload.get("derived_power_method") in (
                "idle",
                "lifetime_energy_window",
            ):
                payload.setdefault(
                    EVSE_RESTORED_POWER_UNTIL,
                    payload.get(EVSE_POWER_VALID_UNTIL),
                )
        coordinator.last_success_utc = self.last_success_utc
        coordinator.begin_cached_reload(self.charger_read_expires_utc)
        coordinator.restore_cached_evse_power(chargers)
        coordinator.restore_reload_cooldowns(self.cooldowns)
        coordinator.last_update_success = self.last_update_success
        coordinator.publish_enrichment(chargers)
