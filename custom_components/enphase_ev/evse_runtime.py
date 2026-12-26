"""Manage EVSE runtime state, polling, and charger control side effects."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import datetime
from datetime import timedelta
from datetime import timezone as _tz
from collections.abc import Awaitable, Callable, Iterable, Mapping
from functools import partial
from typing import TYPE_CHECKING, NamedTuple, TypeVar, cast

import aiohttp

from homeassistant.core import callback as ha_callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from .api import (
    AuthSettingsUnavailable,
    ChargerConfigUnavailable,
    SchedulerUnavailable,
    runtime_read_scope,
)
from .api_client.common import (
    check_enlighten_read_current,
    guarded_read_scope,
    narrow_read_scope,
)
from .api_client.errors import (
    EnlightenReadSuperseded,
    HttpUnauthorized,
    provider_status_received,
)
from .cloud_retry import retry_after_delay, transient_read_error
from .api_client.evse_surface import (
    PHASE_AUTOMATIC,
    PHASE_SWITCH_ACCEPTED,
    PHASE_SWITCH_APPLIED,
    PHASE_THREE,
    STATUS_CHARGE_MODE_PREFERENCE_FIELDS,
    VerifiedChargeModeResult,
    phase_switch_accepted,
)
from .ev_battery_preferences import preferences_for
from .control_updates import (
    cached_evse_dispatch_scope,
    control_readback,
    current_control_value,
    evse_amp_capability_ready,
    evse_control_status_ready,
    require_evse_amp_capability,
    require_evse_control_status,
    tracked_control,
)
from .const import (
    AUTH_APP_SETTING,
    AUTH_RFID_SETTING,
    DEFAULT_CHARGE_LEVEL_SETTING,
    DEFAULT_FAST_POLL_INTERVAL,
    DEFAULT_SLOW_POLL_INTERVAL,
    DOMAIN,
    EVSE_AMP_SUMMARY_VALID_UNTIL,
    EVSE_AUTOMATIC_CURRENT_MODES,
    EVSE_LIVE_POWER,
    EVSE_STATUS_VALID_UNTIL,
    EVSE_SUMMARY_READ_FIELDS,
    EVSE_OBSERVED_IDLE,
    EVSE_POWER_VALID_UNTIL,
    EVSE_RESTORED_POWER_UNTIL,
    FAST_TOGGLE_POLL_HOLD_S as FAST_TOGGLE_POLL_HOLD_S,
    GREEN_BATTERY_SETTING,
    MIN_FAST_POLL_INTERVAL,
    OPT_FAST_POLL_INTERVAL,
    OPT_FAST_WHILE_STREAMING,
    OPT_SLOW_POLL_INTERVAL,
    PHASE_SWITCH_CONFIG_SETTING,
    STORM_GUARD_CACHE_TTL,
)
from .evse_power import (
    EvseLifetimeObservation,
    SUSPENDED_EVSE_STATUS as SUSPENDED_EVSE_STATUS,
    build_evse_power_snapshot,
    evse_power_is_actively_charging as evse_power_is_actively_charging,
    evse_power_reading_key,
)
from .evse_state import EVSEState, EvseControlSnapshot
from .log_redaction import redact_identifier, redact_text
from .request_metrics import request_metrics_scope
from .runtime_helpers import coerce_int, normalize_poll_intervals
from .scalar_helpers import (
    charger_connector_status_value,
    charger_status_reported_at,
    coerce_binary_bool,
    coerce_device_serial,
    first_mapping_or_empty,
    mapping_or_empty,
)
from .service_validation import MAX_START_AMPS, MIN_START_AMPS
from .session_history import MIN_SESSION_HISTORY_CACHE_TTL
from .summary_fallback import (
    SUMMARY_UNTIL,
    REPORT_UNTIL,
    restored_report_deadline,
    outage_readings,
    uses_outage_summary,
    READINGS,
)
from .summary import (
    charger_sample_datetime,
    evse_amp_evidence_ready,
    read_deadline_active,
    summary_read_available,
)

if TYPE_CHECKING:
    from .coordinator import EnphaseCoordinator


_LOGGER = logging.getLogger(__name__)
_Callback = TypeVar("_Callback", bound=Callable[..., object])
_callback = cast(Callable[[_Callback], _Callback], ha_callback)

# Enphase scheduler/config endpoints are relatively slow and may rate-limit bursts.
GREEN_BATTERY_CACHE_TTL = 300.0
AUTH_SETTINGS_CACHE_TTL = 300.0
CHARGE_MODE_CACHE_TTL = 300.0
CHARGE_MODE_CONFIRMATION_FAST_S = 600.0
CHARGER_CONFIG_CACHE_TTL = 3600.0
PHASE_SWITCH_CONFIG_CACHE_TTL = 300.0
CHARGER_CONFIG_FAILURE_BACKOFF_S = 900.0
EVSE_TOGGLE_PENDING_HOLD_S = 15.0
EVSE_LOOKUP_CONCURRENCY = 5
CHARGE_MODE_PREFERENCE_MAP: dict[str, str] = {
    "MANUAL": "MANUAL_CHARGING",
    "MANUAL_CHARGING": "MANUAL_CHARGING",
    "SCHEDULED": "SCHEDULED_CHARGING",
    "SCHEDULED_CHARGING": "SCHEDULED_CHARGING",
    "GREEN": "GREEN_CHARGING",
    "GREEN_CHARGING": "GREEN_CHARGING",
    "SMART": "SMART_CHARGING",
    "SMART_CHARGING": "SMART_CHARGING",
}
EFFECTIVE_CHARGE_MODE_INTEGER_MAP: dict[int, str] = {
    0: "MANUAL_CHARGING",
    1: "GREEN_CHARGING",
}
EFFECTIVE_CHARGE_MODE_VALUES: frozenset[str] = frozenset(
    {
        *CHARGE_MODE_PREFERENCE_MAP.values(),
        "IDLE",
        "IMMEDIATE",
    }
)
ENPHASE_MANAGED_CHARGE_MODES = frozenset(
    {"GREEN_CHARGING", "SCHEDULED_CHARGING", "SMART_CHARGING"}
)
_START_NOOP_STATUSES = ("not_ready", "already_charging")
AMP_RESTART_DELAY_S = 30.0
STREAMING_DEFAULT_DURATION_S = 900.0
_MISSING_CHARGER_CONFIG_VALUE = object()
# Internal publication metadata. A failed read is not evidence of missing support.
_DEFAULT_LEVEL_UNOBSERVED = "_default_level_unobserved"


@dataclass(slots=True)
class _SharedLookup:
    task: asyncio.Task[object]
    waiters: int = 0


def _unconfirmed_charging_error() -> HomeAssistantError:
    return HomeAssistantError(
        translation_domain=DOMAIN, translation_key="charging_command_unconfirmed"
    )


def _charging_result(
    result: object, *, level: int | None = None, connector: int | None = None
) -> object:
    """Normalize action-specific no-ops and reject contradictory acknowledgements."""
    if result is False:
        raise _unconfirmed_charging_error()
    if not isinstance(result, dict):
        return result
    status = str(result.get("status", "")).strip().lower()
    if (
        status in {"error", "failed", "failure", "rejected", "denied"}
        or result.get("success") is False
        or result.get("error")
    ):
        raise _unconfirmed_charging_error()
    for expected, keys in (
        (level, ("chargingLevel", "charging_level")),
        (connector, ("connectorId", "connector_id")),
    ):
        if expected is not None:
            for key in keys:
                if key in result and result[key] not in (expected, str(expected)):
                    raise _unconfirmed_charging_error()
    if status in _START_NOOP_STATUSES or status == "not_active":
        # Only Start targets a connector. Stop can report an inactive charger.
        valid = ("not_active",) if connector is None else _START_NOOP_STATUSES
        if status not in valid:
            raise _unconfirmed_charging_error()
        return {**result, "status": status}
    return result


class _ChargingCommandSuperseded(Exception):
    """Stop dispatch when a newer charging command owns the charger."""


class _StartWithoutLevel(Exception):
    """A newly confirmed managed mode requires a connector-only start."""


class _AutoResumeBlocked(Exception):
    """Stop an automatic start when the selected charge mode disallows it."""


@dataclass(frozen=True, slots=True)
class _ManagedPreferenceEvidence:
    sampled_at: datetime | None


@dataclass(slots=True)
class _SessionStart:
    """Accepted start and connection evidence for the same charging session."""

    connector: int
    amps: int | None
    seen_plugged: bool
    accepted_at: datetime
    sampled_at: datetime | None

    def accepts_plug_sample(
        self, sampled_at: datetime | None, *, untimed: bool
    ) -> bool:
        """Only newer evidence can change the accepted session's plug state."""
        if sampled_at is None:
            # Preserve support for chargers that never supply a timestamp.
            return untimed and self.sampled_at is None
        return sampled_at > self.accepted_at and (
            self.sampled_at is None or sampled_at > self.sampled_at
        )


@dataclass(frozen=True, slots=True)
class _AutoResumeEvidence:
    sampled_at: datetime | None
    managed_suspension: bool
    managed_preference: _ManagedPreferenceEvidence | None
    managed_window_end: datetime | None


def charger_connector_status(
    charger: Mapping[str, object], connector: Mapping[str, object]
) -> tuple[object, str | None]:
    """Return the reported connector status and its normalized form."""
    raw = charger_connector_status_value(charger, connector)
    return raw, raw.strip().upper() if isinstance(raw, str) else None


def apply_evse_settings_payload(
    payload: dict[str, object],
    *,
    green: tuple[bool | None, bool] | None = None,
    auth: tuple[bool | None, bool | None, bool, bool] | None = None,
    config: dict[str, object] | None = None,
) -> None:
    """Apply the same optional settings to core and warmup charger rows."""
    if green is not None:
        enabled, supported = green
        payload["green_battery_supported"] = supported
        if supported:
            payload["green_battery_enabled"] = enabled
        else:
            payload.pop("green_battery_enabled", None)
    if auth is not None:
        settings = AuthSettings(*auth)
        payload.update(
            app_auth_enabled=settings.app_enabled,
            rfid_auth_enabled=settings.rfid_enabled,
            app_auth_supported=settings.app_supported,
            rfid_auth_supported=settings.rfid_supported,
            auth_required=settings.required,
        )
    if config is not None:
        if PHASE_SWITCH_CONFIG_SETTING in config:
            payload["phase_switch_config"] = config[PHASE_SWITCH_CONFIG_SETTING]
        if config.get(_DEFAULT_LEVEL_UNOBSERVED):
            return
        default_supported = DEFAULT_CHARGE_LEVEL_SETTING in config
        payload["default_charge_level_supported"] = default_supported
        payload["default_charge_level_supported_source"] = "charger_config"
        if default_supported:
            payload["default_charge_level"] = config[DEFAULT_CHARGE_LEVEL_SETTING]
        else:
            payload.pop("default_charge_level", None)


def _observed_charge_mode_preference(data: Mapping[str, object]) -> str | None:
    """Return the explicit charger preference eligible to replace scheduler choices."""
    for key in ("charge_mode_pref", "charge_mode"):
        source = data.get(f"{key}_source")
        if source not in {None, "scheduler_endpoint", "explicit_status"}:
            continue
        if (
            key == "charge_mode"
            and source == "explicit_status"
            and data.get("charge_mode_explicit_solar") is not True
        ):
            # Numeric effective mode 1 cannot distinguish Green from Smart.
            continue
        value = EvseRuntime.normalize_charge_mode_preference(data.get(key))
        if value is not None:
            return value
    return None


@dataclass(frozen=True, slots=True)
class ChargeModeSolarChoices:
    advertised: tuple[str, ...] | None
    effective: tuple[str, ...] | None
    replaces_advertised: bool = False
    observed_at: str | None = None


@dataclass(slots=True)
class ChargeModeStartPreferences:
    mode: str | None = None
    include_level: bool | None = None
    strict: bool = False
    enforce_mode: str | None = None


@dataclass(slots=True)
class ChargeModeResolution:
    mode: str | None = None
    source: str | None = None


@dataclass(slots=True)
class _AmpRestartIntent:
    """Own a restart before Home Assistant eagerly executes its task."""

    requested_amps: int | None
    owner: object | None = None


class AuthSettings(NamedTuple):
    app_enabled: bool | None
    rfid_enabled: bool | None
    app_supported: bool
    rfid_supported: bool

    @property
    def required(self) -> bool | None:
        """A single enabled method suffices. All supported methods must confirm off."""
        values = [
            value
            for value, supported in (
                (self.app_enabled, self.app_supported),
                (self.rfid_enabled, self.rfid_supported),
            )
            if supported
        ]
        if any(values):
            return True
        return False if values and None not in values else None


@dataclass(frozen=True, slots=True)
class RecentAuthSettings:
    values: AuthSettings
    remaining: float


@dataclass(frozen=True, slots=True)
class AuthDisplayFallback:
    """A previous charger settings observation for display only."""

    settings: dict[str, object]
    remaining: float


class EvseRuntime:
    def __init__(self, coordinator: EnphaseCoordinator) -> None:
        self.coordinator = coordinator
        self.state = EVSEState()
        self._lookup_semaphore = asyncio.Semaphore(EVSE_LOOKUP_CONCURRENCY)
        self._shared_lookups: dict[tuple[str, str, frozenset[str]], _SharedLookup] = {}
        self._amp_restart_intents: dict[str, _AmpRestartIntent] = {}
        self._charging_command_tokens: dict[str, object] = {}
        self._charging_command_locks: dict[str, asyncio.Lock] = {}
        self._profile_revision = object()
        self._charge_mode_submitting: dict[str, asyncio.Event] = {}
        self._charge_mode_scheduler_received_at: dict[str, datetime] = {}
        self._charge_mode_status_readbacks: dict[str, tuple[str, datetime]] = {}
        self._phase_readbacks: dict[str, tuple[bool | None, float]] = {}
        self._native_default_charge_serials: set[str] = set()
        self._session_starts: dict[str, _SessionStart] = {}
        self._auto_resume_evidence: dict[str, _AutoResumeEvidence] = {}
        self._auto_resume_retry_at: dict[str, float] = {}
        self._auto_resume_status_revision = object()
        self._reload_needs_fresh_status = False
        self._reload_observed_evse_serials: frozenset[str] = frozenset()
        self._reload_read_expires_utc: datetime | None = None
        self._cancel_charger_read_expiry: Callable[[], None] | None = None

    def begin_reload_readings(
        self, wait_for_status: bool, expires: datetime | None
    ) -> None:
        self._reload_needs_fresh_status = wait_for_status
        self._reload_read_expires_utc = expires
        self.schedule_charger_read_expiry({})

    def confirm_reload_status(self, serials: Iterable[str]) -> None:
        self._reload_needs_fresh_status = False
        self._reload_observed_evse_serials = frozenset(serials)

    @property
    def reload_status_pending(self) -> bool:
        return self._reload_needs_fresh_status

    @property
    def evse_read_status_available(self) -> bool:
        if not self.coordinator.evse_status_available:
            return False
        if not self._reload_needs_fresh_status:
            return True
        expires = self._reload_read_expires_utc
        return expires is not None and dt_util.utcnow() < expires

    def evse_summary_read_available(self, serial: str, field: str) -> bool:
        """Allow recent or live summary readings independently of core status."""
        charger = (self.coordinator.data or {}).get(serial, {})
        if uses_outage_summary(self.coordinator, charger):
            return (
                self.coordinator.runtime_active
                and outage_readings(charger).get(field) is not None
            )
        source_available = self.cached_summary_source_available(charger, field)
        if source_available is not None:
            return source_available
        return self.evse_core_read_status_available_for(serial)

    def evse_core_read_status_available_for(self, serial: str) -> bool:
        """Keep restored core readings through an inconclusive reload poll."""
        if self._reload_needs_fresh_status:
            return self.evse_read_attribute_available(serial)
        return self.coordinator.last_update_success and self.evse_read_status_available

    def status_stale_window_s(self) -> float:
        return float(max(1, 2 * self.slow_interval_floor()))

    def status_read_deadline(self, observed_at: datetime | None) -> datetime | None:
        """Base freshness on the accepted status response's receipt time."""
        if observed_at is None or observed_at.tzinfo is None:
            return None
        return observed_at + timedelta(seconds=self.status_stale_window_s())

    def evse_read_attribute_available(
        self, serial: str, summary_field: str | None = None
    ) -> bool:
        """Apply the original deadline of the attribute's source on reload."""
        row = (self.coordinator.data or {}).get(serial, {})
        if uses_outage_summary(self.coordinator, row):
            return summary_field is not None and self.evse_summary_read_available(
                serial, summary_field
            )
        if not self.coordinator.cached_reload:
            return True
        if summary_field is not None:
            source = self.cached_summary_source_available(row, summary_field)
            if source is not None:
                return source
            if not EVSE_SUMMARY_READ_FIELDS[summary_field].also_read_from_core:
                return False
        return self.coordinator.runtime_active and read_deadline_active(
            row.get(EVSE_STATUS_VALID_UNTIL)
        )

    def cached_summary_source_available(
        self, charger: Mapping[str, object], field: str
    ) -> bool | None:
        """Use the source's own expiry when the value is backed by Summary."""
        if not self.coordinator.cached_reload:
            return None
        if (
            not self.coordinator.evse_status_available
            and field in {"phase_mode", "status"}
            and not read_deadline_active(restored_report_deadline(charger))
        ):
            return False
        available = summary_read_available(charger, field)
        return (
            None if available is None else self.coordinator.runtime_active and available
        )

    def evse_power_read_status_available(self, serial: str) -> bool:
        """Honor the original deadline of an unconfirmed restored power sample."""
        channel = (self.coordinator.data or {}).get(serial, {})
        if EVSE_RESTORED_POWER_UNTIL in channel:
            return self.coordinator.runtime_active and read_deadline_active(
                channel[EVSE_RESTORED_POWER_UNTIL]
            )
        if self._reload_needs_fresh_status and EVSE_LIVE_POWER in channel:
            return self.coordinator.runtime_active and read_deadline_active(
                channel.get(EVSE_POWER_VALID_UNTIL)
            )
        return self.coordinator.last_update_success and self.evse_read_status_available

    @property
    def evse_control_status_available(self) -> bool:
        """Allow commands only after observing charging status in this runtime."""
        return (
            self.coordinator.evse_status_available
            and not self.reload_waiting_for_evse_status
        )

    def evse_control_status_available_for(self, serial: str) -> bool:
        if not self.coordinator.cached_reload:
            return self.evse_control_status_available
        row = (self.coordinator.data or {}).get(serial, {})
        return self.coordinator.last_update_success and self._cached_evse_status_ready(
            serial, row
        )

    def _cached_evse_status_ready(self, serial: str, row: Mapping[str, object]) -> bool:
        return (
            self.evse_control_status_available
            and self._cached_evse_observation_active(serial, row)
        )

    def _cached_evse_observation_active(
        self, serial: str, row: Mapping[str, object]
    ) -> bool:
        return serial in self._reload_observed_evse_serials and read_deadline_active(
            row.get(EVSE_STATUS_VALID_UNTIL)
        )

    def cached_evse_control_readiness(
        self, data: Mapping[str, Mapping[str, object]]
    ) -> frozenset[tuple[str, str]]:
        """Compare control readiness without using the acquisition clocks."""
        phase_ready = frozenset(
            (serial, "automatic_phase_switching")
            for serial, row in data.items()
            if self.automatic_phase_switching(serial, row=row) is not None
        )
        if not self.coordinator.cached_reload:
            return phase_ready | frozenset(
                (serial, name)
                for serial in data
                for name, is_ready in (
                    ("app_authentication", self.app_auth_control_ready),
                    ("rfid_authentication", self.rfid_auth_control_ready),
                )
                if is_ready(serial)
            )
        settings = (
            ("app_authentication", self.app_auth_control_ready),
            ("rfid_authentication", self.rfid_auth_control_ready),
            ("charge_mode", self.charge_mode_control_ready),
            ("default_charge_level", self.default_charge_level_control_ready),
            ("green_battery", self.green_battery_control_ready),
        )
        ready: set[tuple[str, str]] = set()
        for serial, row in data.items():
            if not self._cached_evse_status_ready(serial, row):
                continue
            ready.add((serial, "status"))
            if evse_amp_evidence_ready(row):
                ready.add((serial, "charging_amps"))
            ready.update(
                (serial, name) for name, is_ready in settings if is_ready(serial)
            )
        return phase_ready | ready

    def evse_stop_status_available_for(self, serial: str) -> bool:
        """Allow Stop during outages while the observed target remains current."""
        return self.coordinator.runtime_active and self._cached_evse_observation_active(
            serial, (self.coordinator.data or {}).get(serial, {})
        )

    @property
    def reload_waiting_for_evse_status(self) -> bool:
        """Report whether cached charger controls still require a live read."""
        return self._reload_needs_fresh_status or (
            self.coordinator.cached_reload and not self._reload_observed_evse_serials
        )

    def schedule_charger_read_expiry(
        self, chargers: dict[str, dict[str, object]]
    ) -> None:
        self.cancel_charger_read_expiry()
        if (
            not self.coordinator.cached_reload
            and self.coordinator.evse_status_available
        ):
            return
        now = dt_util.utcnow()
        deadline_fields = [
            SUMMARY_UNTIL,
            REPORT_UNTIL,
            EVSE_RESTORED_POWER_UNTIL,
            EVSE_STATUS_VALID_UNTIL,
            EVSE_AMP_SUMMARY_VALID_UNTIL,
        ]
        deadline_fields.extend(
            keys.restored_until for keys in EVSE_SUMMARY_READ_FIELDS.values()
        )
        deadline_fields.extend(
            keys.valid_until for keys in EVSE_SUMMARY_READ_FIELDS.values()
        )
        if self._reload_needs_fresh_status:
            deadline_fields.append(EVSE_POWER_VALID_UNTIL)
        deadlines = [
            until
            for payload in chargers.values()
            for field in deadline_fields
            if isinstance(until := payload.get(field), datetime) and until > now
        ]
        if (
            self._reload_needs_fresh_status
            and (core_until := self._reload_read_expires_utc) is not None
            and core_until > now
        ):
            deadlines.append(core_until)
        if (
            self.coordinator.cached_reload
            and not self.coordinator.evse_status_available
        ):
            deadlines.extend(
                deadline
                for row in chargers.values()
                if READINGS not in row
                and (deadline := restored_report_deadline(row)) is not None
                and deadline > now
            )
        delays = [(deadline - now).total_seconds() for deadline in deadlines]
        now_mono = time.monotonic()
        if (expiry := self.next_settings_expiry(now_mono)) is not None:
            delays.append(expiry - now_mono)
        if delays:
            self._cancel_charger_read_expiry = async_call_later(
                self.coordinator.hass,
                min(delays),
                self._async_expire_charger_readings,
            )

    @property
    def reload_read_deadline(self) -> datetime | None:
        """Return the original charger freshness deadline for a new handoff."""
        if self._reload_needs_fresh_status:
            return self._reload_read_expires_utc
        return min(
            (
                deadline
                for row in (self.coordinator.data or {}).values()
                if isinstance(deadline := row.get(EVSE_STATUS_VALID_UNTIL), datetime)
            ),
            default=None,
        )

    @_callback
    def _async_expire_charger_readings(self, _now: datetime) -> None:
        self._cancel_charger_read_expiry = None
        self.coordinator.publish_runtime_state_update("charger_read_expiry")

    def cancel_charger_read_expiry(self) -> None:
        if cancel := self._cancel_charger_read_expiry:
            cancel()
            self._cancel_charger_read_expiry = None

    @property
    def snapshot(self) -> EvseControlSnapshot:
        """Return detached user-visible command and capability state."""

        return self.state.snapshot()

    def _instance_override(self, name: str) -> object | None:
        return cast(object | None, self.coordinator.__dict__.get(name))

    async def _run_lookup_tasks[ValueT](
        self,
        family: str,
        pending: Mapping[str, Callable[[], Awaitable[ValueT]]],
        *,
        keys: frozenset[str] = frozenset(),
    ) -> dict[str, ValueT | BaseException]:
        """Share overlapping charger reads within the lookup concurrency limit."""

        if not pending:
            return {}

        async def _fetch(lookup: Callable[[], Awaitable[ValueT]]) -> object:
            async with self._lookup_semaphore:
                return await lookup()

        active: dict[str, _SharedLookup] = {}
        for sn, lookup in pending.items():
            key = (family, sn, keys)
            shared = self._shared_lookups.get(key)
            if shared is None or shared.task.done():
                shared = self._shared_lookups[key] = _SharedLookup(
                    asyncio.create_task(
                        _fetch(lookup),
                        name=f"{DOMAIN}_evse_lookup_{redact_identifier(sn)}",
                    )
                )
            shared.waiters += 1
            active[sn] = shared
        try:
            responses = await asyncio.gather(
                *(asyncio.shield(shared.task) for shared in active.values()),
                return_exceptions=True,
            )
        finally:
            cancelled = []
            for sn, shared in active.items():
                shared.waiters -= 1
                if shared.waiters == 0:
                    key = (family, sn, keys)
                    if self._shared_lookups.get(key) is shared:
                        del self._shared_lookups[key]
                    if not shared.task.done():
                        shared.task.cancel()
                        cancelled.append(shared.task)
            if cancelled:
                await asyncio.gather(*cancelled, return_exceptions=True)
        # Each family and requested key set always uses the same getter result type.
        return {
            sn: cast(ValueT | BaseException, response)
            for sn, response in zip(active, responses, strict=True)
        }

    def schedule_session_enrichment(
        self,
        serials: Iterable[str],
        day_local: datetime,
        *,
        max_cache_age: float | None = None,
    ) -> None:
        manager = getattr(self.coordinator, "session_history", None)
        if manager is not None:
            if max_cache_age is None:
                manager.schedule_enrichment(serials, day_local)
                return
            manager.schedule_enrichment_with_options(
                serials,
                day_local=day_local,
                max_cache_age=max_cache_age,
            )

    async def async_enrich_sessions(
        self,
        serials: Iterable[str],
        day_local: datetime,
        *,
        in_background: bool,
        max_cache_age: float | None = None,
    ) -> dict[str, list[dict[str, object]]]:
        manager = getattr(self.coordinator, "session_history", None)
        if manager is not None:
            if max_cache_age is None:
                return cast(
                    dict[str, list[dict[str, object]]],
                    await manager.async_enrich(
                        serials,
                        day_local,
                        in_background=in_background,
                    ),
                )
            return cast(
                dict[str, list[dict[str, object]]],
                await manager.async_enrich(
                    serials,
                    day_local,
                    in_background=in_background,
                    max_cache_age=max_cache_age,
                ),
            )
        return {}

    @staticmethod
    def _unique_serials(serials: Iterable[str]) -> list[str]:
        return [sn for sn in dict.fromkeys(serials) if sn]

    def sum_session_energy(self, sessions: list[dict[str, object]]) -> float:
        manager = getattr(self.coordinator, "session_history", None)
        if manager is not None:
            return float(manager.sum_energy(sessions))
        total = 0.0
        for entry in sessions or []:
            val = entry.get("energy_kwh")
            if isinstance(val, (int, float)):
                try:
                    total += float(val)
                except Exception:  # noqa: BLE001
                    continue
        return round(total, 2)

    @staticmethod
    def session_history_day(
        payload: dict[str, object],
        day_local_default: datetime,
    ) -> datetime:
        if payload.get("charging"):
            return day_local_default
        for key in ("session_end", "session_start"):
            ts_raw = payload.get(key)
            if ts_raw is None:
                continue
            try:
                ts_val = float(str(ts_raw))
            except Exception:
                ts_val = None
            if ts_val is None:
                continue
            try:
                dt_val = datetime.fromtimestamp(ts_val, tz=_tz.utc)
            except Exception:
                continue
            try:
                return cast(datetime, dt_util.as_local(dt_val))
            except Exception:
                return dt_val
        return day_local_default

    async def async_fetch_sessions_today(
        self,
        sn: str,
        *,
        day_local: datetime | None = None,
        max_cache_age: float | None = None,
    ) -> list[dict[str, object]]:
        if not sn:
            return []
        day_ref = day_local or dt_util.now()
        try:
            local_dt = dt_util.as_local(day_ref)
        except Exception:
            if day_ref.tzinfo is None:
                day_ref = day_ref.replace(tzinfo=_tz.utc)
            local_dt = dt_util.as_local(day_ref)
        day_key = local_dt.strftime("%Y-%m-%d")
        cache_key = (str(sn), day_key)
        tracked_serials = set(self.coordinator.iter_serials())
        tracked_serials.add(str(sn))
        self.prune_session_history_cache_shim(
            active_serials=tracked_serials,
            keep_day_keys={day_key},
        )
        cached = self.coordinator._session_history_cache_shim.get(cache_key)
        ttl = (
            self.coordinator._session_history_cache_ttl or MIN_SESSION_HISTORY_CACHE_TTL
        )
        if max_cache_age is not None:
            try:
                ttl = max(MIN_SESSION_HISTORY_CACHE_TTL, min(ttl, float(max_cache_age)))
            except (TypeError, ValueError):
                pass
        if cached:
            cached_ts, cached_sessions = cached
            if time.monotonic() - cached_ts < ttl:
                return cast(list[dict[str, object]], cached_sessions)
        manager = getattr(self.coordinator, "session_history", None)
        if manager is not None:
            if max_cache_age is None:
                sessions = await manager._async_fetch_sessions_today(
                    sn,
                    day_local=local_dt,
                )
            else:
                sessions = await manager._async_fetch_sessions_today(
                    sn,
                    day_local=local_dt,
                    max_cache_age=max_cache_age,
                )
        else:
            sessions = []
        self.set_session_history_cache_shim_entry(str(sn), day_key, sessions)
        return cast(list[dict[str, object]], sessions)

    @staticmethod
    def normalize_serials(serials: Iterable[str] | None) -> set[str]:
        normalized: set[str] = set()
        if serials is None:
            return normalized
        for serial in serials:
            if serial is None:
                continue
            try:
                sn = str(serial).strip()
            except Exception:  # noqa: BLE001
                continue
            if sn:
                normalized.add(sn)
        return normalized

    def retained_session_history_days(
        self, keep_day_keys: Iterable[str] | None = None
    ) -> set[str]:
        retained = {
            str(day_key).strip()
            for day_key in keep_day_keys or ()
            if day_key is not None and str(day_key).strip()
        }
        try:
            now_local = dt_util.as_local(dt_util.now())
        except Exception:
            now_local = datetime.now(tz=_tz.utc)
        day_retention = max(
            1, int(getattr(self.coordinator, "_session_history_day_retention", 1))
        )
        for day_offset in range(day_retention):
            retained.add((now_local - timedelta(days=day_offset)).strftime("%Y-%m-%d"))
        return retained

    def prune_session_history_cache_shim(
        self,
        *,
        active_serials: Iterable[str] | None,
        keep_day_keys: Iterable[str] | None = None,
    ) -> None:
        coord = self.coordinator
        if not isinstance(getattr(coord, "_session_history_cache_shim", None), dict):
            coord._session_history_cache_shim = {}
            return
        active_set = (
            None if active_serials is None else self.normalize_serials(active_serials)
        )
        retained_days = self.retained_session_history_days(keep_day_keys)
        coord._session_history_cache_shim = {
            (sn, day_key): entry
            for (sn, day_key), entry in coord._session_history_cache_shim.items()
            if day_key in retained_days and (active_set is None or sn in active_set)
        }

    def set_session_history_cache_shim_entry(
        self,
        serial: str,
        day_key: str,
        sessions: list[dict[str, object]],
    ) -> None:
        self.coordinator._session_history_cache_shim[(serial, day_key)] = (
            time.monotonic(),
            sessions,
        )
        keep_serials = self.normalize_serials(self.coordinator.iter_serials())
        keep_serials.add(serial)
        self.prune_session_history_cache_shim(
            active_serials=keep_serials,
            keep_day_keys={day_key},
        )

    def prune_serial_runtime_state(self, active_serials: Iterable[str]) -> set[str]:
        coord = self.coordinator
        keep_serials = self.normalize_serials(active_serials)
        if not (
            getattr(coord, "device_inventory_ready", False)
            or (
                getattr(coord, "cached_reload", False) is True
                and coord.has_authoritative_evse_status()
            )
        ):
            keep_serials.update(
                self.normalize_serials(getattr(coord, "_configured_serials", ()))
            )
        if isinstance(getattr(coord, "serials", None), set):
            coord.serials.intersection_update(keep_serials)
        else:
            coord.serials = set(keep_serials)
        serial_order = getattr(coord, "_serial_order", None)
        if isinstance(serial_order, list):
            coord._serial_order = [sn for sn in serial_order if sn in keep_serials]
        else:
            coord._serial_order = [sn for sn in keep_serials]
        self.state.prune(keep_serials)
        self._native_default_charge_serials.intersection_update(keep_serials)
        for readbacks in (
            self._auto_resume_evidence,
            self._session_starts,
            self._auto_resume_retry_at,
            self._charge_mode_scheduler_received_at,
            self._phase_readbacks,
            self._charge_mode_status_readbacks,
        ):
            for sn in readbacks.keys() - keep_serials:
                del readbacks[sn]
        for (_family, serial, _keys), lookup in self._shared_lookups.items():
            if serial not in keep_serials:
                lookup.task.cancel()
        runtime = getattr(self.coordinator, "control_updates", None)
        if runtime:
            runtime.prune(keep_serials)
        for sn in tuple(self._charging_command_tokens):
            if sn not in keep_serials:
                self._charging_command_tokens.pop(sn)
        for sn in tuple(getattr(coord, "_amp_restart_tasks", {})):
            if sn not in keep_serials:
                self._amp_restart_intents.pop(sn, None)
                self._cancel_pending_amp_restart(sn)
        for attr_name in (
            "last_set_amps",
            "_operating_v",
            "_start_without_level_fallback",
            "_evse_feature_flags_by_serial",
            "_streaming_targets",
        ):
            cache = getattr(coord, attr_name, None)
            if not isinstance(cache, dict):
                continue
            for key in list(cache):
                key_sn = str(key).strip()
                if key_sn not in keep_serials:
                    cache.pop(key, None)
        auto_resume_tasks = getattr(coord, "_auto_resume_tasks", {})
        if isinstance(auto_resume_tasks, dict):
            for key in list(auto_resume_tasks):
                if str(key).strip() in keep_serials:
                    continue
                task = auto_resume_tasks[key]
                if task is None or task.done():
                    auto_resume_tasks.pop(key, None)
                    continue
                task.cancel()
        return keep_serials

    def prune_runtime_caches(
        self,
        *,
        active_serials: Iterable[str],
        keep_day_keys: Iterable[str] | None = None,
    ) -> None:
        keep_serials = self.prune_serial_runtime_state(active_serials)
        self.prune_session_history_cache_shim(
            active_serials=keep_serials,
            keep_day_keys=keep_day_keys,
        )
        manager = getattr(self.coordinator, "session_history", None)
        if manager is not None and hasattr(manager, "prune"):
            manager.prune(active_serials=keep_serials, keep_day_keys=keep_day_keys)
        prune_timeseries = getattr(
            getattr(self.coordinator, "evse_timeseries", None), "prune", None
        )
        if callable(prune_timeseries):
            prune_timeseries(active_serials=keep_serials)

    @staticmethod
    def _embedded_charge_mode_fields(
        charger: Mapping[str, object],
    ) -> tuple[tuple[object, ...], object]:
        aliases = tuple(
            charger.get(key) for key in STATUS_CHARGE_MODE_PREFERENCE_FIELDS
        )
        schedule_mode = mapping_or_empty(charger.get("sch_d")).get("mode")
        return aliases, schedule_mode

    def embedded_charge_mode_preferences(
        self, charger: Mapping[str, object]
    ) -> tuple[object, ...]:
        # The effective mode and schedule activity do not select a preference.
        aliases, schedule_mode = self._embedded_charge_mode_fields(charger)
        return (*aliases, schedule_mode or None)

    def effective_charge_mode_candidates(
        self, charger: Mapping[str, object]
    ) -> tuple[object, ...]:
        aliases, schedule_mode = self._embedded_charge_mode_fields(charger)
        return (charger.get("mode"), *aliases, schedule_mode)

    def _auto_resume_managed_window_end(
        self, charger: Mapping[str, object], connector: Mapping[str, object]
    ) -> datetime | None:
        _, status = charger_connector_status(charger, connector)
        if status != SUSPENDED_EVSE_STATUS:
            return None
        schedule = mapping_or_empty(charger.get("sch_d"))
        if coerce_binary_bool(schedule.get("status")) is not True:
            return None
        info = schedule.get("info")
        slots = info if isinstance(info, list) else [info]
        ends: list[datetime] = []
        for slot in slots:
            if not isinstance(slot, dict):
                continue
            slot_type = slot.get("type")
            mode = self.schedule_type_charge_mode_preference(
                slot_type
            ) or self.normalize_charge_mode_preference(slot_type)
            if mode in ENPHASE_MANAGED_CHARGE_MODES:
                ends.append(
                    charger_sample_datetime(slot.get("endTime"))
                    or datetime.max.replace(tzinfo=_tz.utc)
                )
        return max(ends, default=None)

    def record_auto_resume_status(
        self, rows: Iterable[object], *, authoritative: bool
    ) -> None:
        """Record suspension evidence before the coordinator enriches the status."""
        self._auto_resume_status_revision = object()
        previous = self._auto_resume_evidence
        observations = {} if authoritative else previous.copy()
        received_at = dt_util.utcnow()
        for charger in rows:
            if not isinstance(charger, dict):
                continue
            serial = coerce_device_serial(charger.get("sn"))
            if serial is None:
                continue
            reported_at = charger_status_reported_at(charger)
            sampled_at = charger_sample_datetime(reported_at)
            if sampled_at is not None and sampled_at > received_at:
                sampled_at = None
            old = observations.get(serial) or previous.get(serial)
            if (
                old is not None
                and old.sampled_at is not None
                and sampled_at is not None
                and sampled_at < old.sampled_at
            ):
                observations[serial] = old
                continue
            connector = first_mapping_or_empty(charger.get("connectors"))
            # Missing plug telemetry must not erase the last confirmed connection.
            session = self._session_starts.get(serial)
            if (
                authoritative
                and session is not None
                and session.accepts_plug_sample(sampled_at, untimed=reported_at is None)
            ):
                if sampled_at is not None:
                    session.sampled_at = sampled_at
                plugged = coerce_binary_bool(
                    charger.get(
                        "status_plugged",
                        charger.get("pluggedIn", connector.get("pluggedIn")),
                    )
                )
                if plugged is True:
                    session.seen_plugged = True
                elif plugged is False and session.seen_plugged:
                    self._session_starts.pop(serial, None)
            managed_suspension = (
                connector.get("connectorStatusReason") == "INSUFFICIENT_SOLAR"
                or self.normalize_effective_charge_mode(charger.get("mode"))
                in ENPHASE_MANAGED_CHARGE_MODES
            )
            managed_preference = (
                _ManagedPreferenceEvidence(sampled_at)
                if any(
                    self.normalize_effective_charge_mode(mode)
                    in ENPHASE_MANAGED_CHARGE_MODES
                    for mode in self.embedded_charge_mode_preferences(charger)
                )
                else None
            )
            managed_window_end = self._auto_resume_managed_window_end(
                charger, connector
            )
            if old is not None and (
                not authoritative
                or (
                    old.sampled_at is not None
                    and (sampled_at is None or sampled_at == old.sampled_at)
                )
            ):
                # Incomplete or repeated evidence can add protection without clearing it.
                if (
                    not managed_suspension
                    and not managed_preference
                    and managed_window_end is None
                ):
                    observations[serial] = old
                    continue
                sampled_at = sampled_at or old.sampled_at
                managed_suspension |= old.managed_suspension
                managed_preference = managed_preference or old.managed_preference
                managed_window_end = max(
                    (
                        end
                        for end in (managed_window_end, old.managed_window_end)
                        if end is not None
                    ),
                    default=None,
                )
            observations[serial] = _AutoResumeEvidence(
                sampled_at, managed_suspension, managed_preference, managed_window_end
            )
        self._auto_resume_evidence = observations

    def _record_charging_failure(
        self,
        sn: str,
        error: aiohttp.ClientResponseError | HttpUnauthorized,
        token: object | None,
    ) -> tuple[bool, float | None]:
        """Honor the provider deadline on automatic retries without blocking a manual Stop."""
        delay = retry_after_delay(error)
        if delay is not None:
            self._auto_resume_retry_at[sn] = max(
                self._auto_resume_retry_at.get(sn, 0.0), time.monotonic() + delay
            )
        if token is not None and not self._charging_command_is_current(sn, token):
            return False, delay
        if isinstance(
            error, aiohttp.ClientResponseError
        ) and not provider_status_received(error):
            raise _unconfirmed_charging_error() from error
        return True, delay

    def _auto_resume_blocked(self, sn: str) -> bool:
        if time.monotonic() < self._auto_resume_retry_at.get(sn, 0.0):
            return True
        if self.coordinator.scheduler_backoff_active():
            return True
        evidence = self._auto_resume_evidence.get(sn)
        cached = self.cached_charge_mode_preference(sn)
        if evidence is not None:
            if evidence.managed_suspension or (
                evidence.managed_window_end is not None
                and dt_util.utcnow() < evidence.managed_window_end
            ):
                return True
            if evidence.managed_preference is not None:
                preference_sample = evidence.managed_preference.sampled_at
                scheduler_time = self._charge_mode_scheduler_received_at.get(sn)
                last_confirmation = self.state._charge_mode_cache.get(sn)
                # Older preferences cannot block verification of newer Manual intent.
                if not (
                    last_confirmation is not None
                    and last_confirmation[0] == "MANUAL_CHARGING"
                    and scheduler_time is not None
                    and preference_sample is not None
                    and preference_sample < scheduler_time
                ):
                    return True
        pending = self.state._charge_mode_pending.get(sn)
        if (
            pending is not None
            and pending[0] in ENPHASE_MANAGED_CHARGE_MODES
            and (
                sn in self._charge_mode_submitting
                or self.charge_mode_confirmation_active(sn)
            )
        ):
            return True
        return (
            cached in ENPHASE_MANAGED_CHARGE_MODES
            and self.latest_charge_mode_readback(sn, observed_only=True)
            != "MANUAL_CHARGING"
        )

    def sync_desired_charging(self, data: dict[str, dict[str, object]]) -> None:
        if not data:
            return
        coord = self.coordinator
        now = time.monotonic()
        for sn, info in data.items():
            sn_str = str(sn)
            charging = bool(info.get("charging"))
            desired = self.state._desired_charging.get(sn_str)
            if desired is None:
                self.state._desired_charging[sn_str] = charging
                desired = charging
            if charging:
                self.state._auto_resume_attempts.pop(sn_str, None)
                continue
            if not desired or not info.get("plugged"):
                continue
            status_raw = info.get("connector_status")
            status_norm = ""
            if isinstance(status_raw, str):
                status_norm = status_raw.strip().upper()
            if status_norm != SUSPENDED_EVSE_STATUS:
                continue
            if self._auto_resume_blocked(sn_str):
                _LOGGER.debug(
                    "Skipping auto-resume verification for charger %s",
                    redact_identifier(sn_str),
                )
                continue
            last_attempt = self.state._auto_resume_attempts.get(sn_str)
            # A suspended EVSE can report unchanged state for more than one poll.
            if last_attempt is not None and (now - last_attempt) < 120:
                continue
            self.state._auto_resume_attempts[sn_str] = now
            _LOGGER.debug(
                "Scheduling auto-resume for charger %s after connector reported %s",
                redact_identifier(sn_str),
                status_norm or "unknown",
            )
            snapshot = dict(info)
            status_revision = self._auto_resume_status_revision
            auto_resume_tasks = getattr(coord, "_auto_resume_tasks", None)
            if not isinstance(auto_resume_tasks, dict):
                auto_resume_tasks = {}
                coord._auto_resume_tasks = auto_resume_tasks
            existing_task = auto_resume_tasks.get(sn_str)
            if existing_task is not None and not existing_task.done():
                continue
            task_name = f"enphase_ev_auto_resume_{redact_identifier(sn_str)}"
            try:
                task = coord.hass.async_create_task(
                    self.async_auto_resume(
                        sn_str, snapshot, expected_status_revision=status_revision
                    ),
                    name=task_name,
                )
            except TypeError:
                task = coord.hass.async_create_task(
                    self.async_auto_resume(
                        sn_str, snapshot, expected_status_revision=status_revision
                    )
                )
            if not isinstance(task, asyncio.Future):
                continue
            auto_resume_tasks[sn_str] = task

            def _clear(completed: asyncio.Future[None], serial: str = sn_str) -> None:
                if auto_resume_tasks.get(serial) is completed:
                    auto_resume_tasks.pop(serial, None)

            task.add_done_callback(_clear)

    async def async_auto_resume(
        self,
        sn: str,
        snapshot: dict[str, object] | None = None,
        *,
        expected_status_revision: object | None = None,
    ) -> None:
        sn_str = str(sn)
        token = self.charging_command_token(sn_str)
        status_revision = (
            self._auto_resume_status_revision
            if expected_status_revision is None
            else expected_status_revision
        )
        coord = self.coordinator
        lock = self._charging_command_lock(sn_str)

        def is_current() -> bool:
            return (
                self._charging_command_is_current(sn_str, token)
                and self.get_desired_charging(sn_str) is not False
                and status_revision is self._auto_resume_status_revision
                and evse_control_status_ready(coord, sn_str)
            )

        with request_metrics_scope("write_followup"):
            async with lock:
                if not is_current() or self._auto_resume_blocked(sn_str):
                    return
                try:
                    current = (coord.data or {}).get(sn_str, {})
                except (AttributeError, TypeError):
                    current = {}
                plugged_snapshot = (
                    snapshot.get("plugged") if isinstance(snapshot, dict) else None
                )
                plugged = (
                    plugged_snapshot
                    if plugged_snapshot is not None
                    else current.get("plugged")
                )
                if not plugged:
                    _LOGGER.debug(
                        "Auto-resume aborted for charger %s because it is not plugged in",
                        redact_identifier(sn_str),
                    )
                    return

            # The optional cloud read must not hold up an explicit Start or Stop.
            with narrow_read_scope(is_current=is_current):
                mode = await self.async_get_charge_mode(sn_str, force_read=True)
            if mode != "MANUAL_CHARGING":
                return
            async with lock:
                if not is_current() or self._auto_resume_blocked(sn_str):
                    return
                await self._async_dispatch_auto_resume(sn_str, token, status_revision)

    async def _async_dispatch_auto_resume(
        self, sn_str: str, token: object, status_revision: object
    ) -> None:
        coord = self.coordinator
        prefs = self.charge_mode_start_preferences(sn_str)
        requested_amps = None
        connector = 1
        if self.native_default_charge_control(sn_str):
            # A reload or an externally initiated session may have an explicit
            # limit that is not represented by the persistent default.
            session = self._session_starts.get(sn_str)
            if session is None:
                return
            requested_amps = session.amps
            connector = session.connector
        amps = (
            requested_amps
            if requested_amps is not None
            else coord.pick_start_amps(sn_str)
        )
        try:
            result = await self.async_issue_start_charging(
                sn_str,
                amps,
                prefs,
                connector_id=connector,
                requested_amps=requested_amps,
                expected_token=token,
                expected_status_revision=status_revision,
            )
        except _AutoResumeBlocked:
            return
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug(
                "Auto-resume start_charging failed for charger %s: %s",
                redact_identifier(sn_str),
                redact_text(err, site_ids=(coord.site_id,), identifiers=(sn_str,)),
            )
            return
        if not self._charging_command_is_current(sn_str, token):
            return
        if isinstance(result, dict) and result.get("status") == "not_ready":
            _LOGGER.debug(
                "Auto-resume start_charging for charger %s returned not_ready; will retry later",
                redact_identifier(sn_str),
            )
            return
        _LOGGER.info(
            "Auto-resume start_charging issued for charger %s after suspension",
            redact_identifier(sn_str),
        )
        coord.set_charging_expectation(sn_str, True, hold_for=120)
        coord.kick_fast(120)
        await coord.async_request_refresh()

    def determine_polling_state(
        self, data: dict[str, dict[str, object]]
    ) -> dict[str, object]:
        coord = self.coordinator
        charging_now = any(v.get("charging") for v in data.values()) if data else False
        want_fast = charging_now or (
            getattr(
                getattr(coord, "battery_runtime", None), "profile_readback_fast", False
            )
            is True
        )
        runtime = getattr(coord, "control_updates", None)
        if runtime and any(
            update.status == "pending" for update in runtime.updates.values()
        ):
            want_fast = True
        now_mono = time.monotonic()
        if any(
            now_mono - requested_at < CHARGE_MODE_CONFIRMATION_FAST_S
            for _mode, requested_at in self.state._charge_mode_pending.values()
        ):
            want_fast = True
        if coord._fast_until and now_mono < coord._fast_until:
            want_fast = True
        fast_stream_enabled = True
        if coord.config_entry is not None:
            try:
                fast_stream_enabled = bool(
                    coord.config_entry.options.get(OPT_FAST_WHILE_STREAMING, True)
                )
            except Exception:
                fast_stream_enabled = True
        if self.streaming_active() and fast_stream_enabled:
            want_fast = True
        fast_opt = None
        if coord.config_entry is not None:
            fast_opt = coord.config_entry.options.get(OPT_FAST_POLL_INTERVAL)
        fast_configured = fast_opt is not None
        try:
            int(fast_opt) if fast_opt is not None else DEFAULT_FAST_POLL_INTERVAL
        except Exception:
            fast_configured = False
        slow_default = getattr(
            coord,
            "_configured_slow_poll_interval",
            DEFAULT_SLOW_POLL_INTERVAL,
        )
        slow_opt = None
        if coord.config_entry is not None:
            slow_opt = coord.config_entry.options.get(OPT_SLOW_POLL_INTERVAL)
        fast = max(
            MIN_FAST_POLL_INTERVAL,
            coerce_int(fast_opt, default=DEFAULT_FAST_POLL_INTERVAL),
        )
        slow_default_value = coerce_int(
            slow_default,
            default=DEFAULT_SLOW_POLL_INTERVAL,
        )
        if slow_opt is not None:
            _fast, slow = normalize_poll_intervals(
                fast,
                slow_opt,
                fast_default=fast,
                slow_default=slow_default_value,
            )
        elif fast_opt is not None:
            slow = max(slow_default_value, fast)
        else:
            slow = max(1, slow_default_value)
        target = fast if want_fast else slow
        return {
            "charging_now": charging_now,
            "want_fast": want_fast,
            "fast": fast,
            "slow": slow,
            "target": target,
            "fast_configured": fast_configured,
        }

    async def async_resolve_charge_modes(
        self, serials: Iterable[str]
    ) -> dict[str, ChargeModeResolution]:
        results = self.resolve_cached_charge_modes(serials)
        pending = {
            sn: partial(self.async_get_charge_mode, sn)
            for sn in self.charge_mode_lookup_candidates(serials)
        }
        if pending:
            coord = self.coordinator
            for sn, response in (
                await self._run_lookup_tasks("charge_mode", pending)
            ).items():
                if isinstance(response, BaseException):
                    _LOGGER.debug(
                        "Charge mode lookup failed for %s: %s",
                        redact_identifier(sn),
                        redact_text(
                            response,
                            site_ids=(coord.site_id,),
                            identifiers=(sn,),
                        ),
                    )
                    results[sn] = ChargeModeResolution(source="lookup_failed")
                    continue
                if response:
                    results[sn] = ChargeModeResolution(response, "scheduler_endpoint")
        return results

    def native_default_charge_control(
        self, serial: str, *, row: Mapping[str, object] | None = None
    ) -> bool:
        """Recognize non-Gen1 chargers with a confirmed native current setting.

        Capability survives optional read failures, but does not authorize stale
        writes. It is discarded when the charger is removed.
        """
        if row is None:
            data = mapping_or_empty(getattr(self.coordinator, "data", None))
            row = mapping_or_empty(data.get(serial))
        confirmed = (
            row.get("default_charge_level_supported") is True
            and row.get("default_charge_level_supported_source") == "charger_config"
        )
        if serial not in self._native_default_charge_serials and not confirmed:
            return False
        gen1 = self.coordinator.evse_feature_flag_enabled(
            "evse_charge_level_gen1", serial
        )
        if gen1 is True:
            self._native_default_charge_serials.discard(serial)
            return False
        if serial in self._native_default_charge_serials:
            return True
        if confirmed and gen1 is False:
            self._native_default_charge_serials.add(serial)
            return True
        return False

    def native_manual_charge_control(self, serial: str) -> bool:
        """Use native current control only in the manual charging mode."""
        return (
            self.native_default_charge_control(serial)
            and self.resolve_charge_mode_pref(serial) == "MANUAL_CHARGING"
        )

    def native_current_mode_unknown(self, serial: str) -> bool:
        """Avoid legacy current writes when native charger mode is unknown."""
        return (
            self.native_default_charge_control(serial)
            and self.resolve_charge_mode_pref(serial) is None
        )

    def _record_session_start_intent(
        self, serial: str, connector: int, amps: int | None
    ) -> None:
        evidence = self._auto_resume_evidence.get(serial)
        row = mapping_or_empty(mapping_or_empty(self.coordinator.data).get(serial))
        self._session_starts[serial] = _SessionStart(
            connector=connector,
            amps=amps,
            accepted_at=dt_util.utcnow(),
            seen_plugged=coerce_binary_bool(row.get("mqtt_plugged", row.get("plugged")))
            is True,
            sampled_at=evidence.sampled_at if evidence is not None else None,
        )

    def native_default_charge_level(
        self, serial: str, *, row: Mapping[str, object] | None = None
    ) -> int | None:
        """Use the same confirmed setting as the Default Charge Level entity."""
        if row is None:
            row = mapping_or_empty(mapping_or_empty(self.coordinator.data).get(serial))
        if (
            row.get("default_charge_level_supported") is not True
            or row.get("default_charge_level_supported_source") != "charger_config"
        ):
            return None
        return self._coerce_charge_level(
            current_control_value(
                self.coordinator,
                "default_charge_level",
                "amps",
                row.get("default_charge_level"),
                serial,
            )
        )

    def native_session_fallback_level(
        self, serial: str, *, row: Mapping[str, object] | None = None
    ) -> int | None:
        """Use explicit session intent before the confirmed persistent default."""
        session = self._session_starts.get(serial)
        if session is not None and session.amps is not None:
            return session.amps
        return self.native_default_charge_level(serial, row=row)

    def power_current_inputs(
        self, serial: str, row: Mapping[str, object]
    ) -> dict[str, object]:
        """Exclude synthetic current from native Manual power estimation."""
        inputs = dict(row)
        if (
            self.native_default_charge_control(serial, row=row)
            and self.resolve_charge_mode_pref(serial, row=row) == "MANUAL_CHARGING"
        ):
            inputs["native_manual_current"] = True
            # An external start or reload can hide a limit above the default.
            # Leave the session reading and hardware limits to the estimator.
            inputs["charging_level"] = (
                self.native_session_fallback_level(serial, row=row)
                if serial in self._session_starts
                else None
            )
        return inputs

    def native_default_charge_control_ready(self, serial: str) -> bool:
        """Do not fall back to a restart when native settings are unavailable."""
        row = mapping_or_empty((self.coordinator.data or {}).get(serial))
        return (
            row.get("default_charge_level_supported") is True
            and row.get("default_charge_level_supported_source") == "charger_config"
            and self.default_charge_level_control_ready(serial)
        )

    def _require_native_current(self, serial: str) -> None:
        if not self.native_manual_charge_control(serial):
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="charger_status_unavailable"
            )
        if not self.native_default_charge_control_ready(serial):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="default_charge_level_unavailable",
            )

    def require_start_level(self, serial: str, requested: int | float | str) -> None:
        """Reject an unsupported explicit current before superseding a command."""
        require_evse_amp_capability(self.coordinator, serial)
        if self.charge_mode_start_preferences(serial).include_level is False:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="charging_level_managed"
            )
        level = self.coerce_amp(requested)
        if (
            level is None
            or not MIN_START_AMPS <= level <= MAX_START_AMPS
            or level != float(requested)
            or self.apply_amp_limits(serial, level) != level
        ):
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="charging_level_invalid"
            )

    @tracked_control(
        "charging",
        arguments=(),
        serial_argument="sn",
        supersede=True,
        fixed_enabled=True,
    )
    async def async_start_charging(
        self,
        sn: str,
        *,
        requested_amps: int | float | str | None = None,
        connector_id: int | None = 1,
        hold_seconds: float = 90.0,
        allow_unplugged: bool = False,
        fallback_amps: int | float | str | None = None,
    ) -> object:
        coord = self.coordinator
        sn_str = str(sn)
        amp_restart = self._is_amp_restart_owner(sn_str)
        superseded_command = self._begin_charging_command(sn_str)
        token = self.charging_command_token(sn_str)
        async with self._charging_command_lock(sn_str):
            if not self._charging_command_is_current(sn_str, token):
                return {"status": "superseded"}
            require_evse_control_status(coord, sn_str)
            if not allow_unplugged:
                coord.require_plugged(sn_str)
            try:
                data = (coord.data or {}).get(sn_str, {})
            except Exception:
                data = {}
            if (
                requested_amps is None
                and connector_id in (None, 1)
                and not superseded_command
                and not amp_restart
                and self.get_desired_charging(sn_str) is not False
                and evse_power_is_actively_charging(
                    data.get("connector_status"),
                    data.get("charging"),
                    suspended_by_evse=data.get("suspended_by_evse", False),
                )
            ):
                coord.set_desired_charging(sn_str, True)
                coord.set_charging_expectation(sn_str, True, hold_for=hold_seconds)
                return {"status": "already_charging"}
            if data.get("auth_required") is True:
                display = data.get("display_name") or data.get("name") or sn_str
                _LOGGER.warning(
                    "Start charging requested for %s but session authentication is required; charging will begin after app/RFID auth completes.",
                    redact_identifier(display),
                )
            fallback = int(fallback_amps) if fallback_amps is not None else 32
            amps = coord.pick_start_amps(sn_str, requested_amps, fallback=fallback)
            prefs = coord._charge_mode_start_preferences(sn_str)
            result = await self.async_issue_start_charging(
                sn_str,
                amps,
                prefs,
                connector_id=connector_id,
                requested_amps=requested_amps,
                amp_restart=amp_restart,
                expected_token=token,
            )
            if not self._charging_command_is_current(sn_str, token):
                return self._charging_result_after_command_change(result)
            runtime = getattr(coord, "control_updates", None)
            if runtime:
                runtime.invalidate_observations("charging", sn_str)
            if isinstance(result, dict) and result.get("status") == "not_ready":
                coord.set_desired_charging(sn_str, False)
                return result
            await coord.async_start_streaming(
                manual=False, serial=sn_str, expected_state=True
            )
            if not self._charging_command_is_current(sn_str, token):
                return self._charging_result_after_command_change(result)
            coord.set_desired_charging(sn_str, True)
            coord.set_charging_expectation(sn_str, True, hold_for=hold_seconds)
            coord.kick_fast(int(hold_seconds))
            if prefs.enforce_mode:
                await self._ensure_unchanged_charge_mode(sn_str, prefs.enforce_mode)
            if not self._charging_command_is_current(sn_str, token):
                return self._charging_result_after_command_change(result)
            await coord.async_request_refresh()
            return result

    async def async_issue_start_charging(
        self,
        sn: str,
        amps: int,
        prefs: ChargeModeStartPreferences,
        *,
        connector_id: int | None = 1,
        requested_amps: int | float | str | None = None,
        amp_restart: bool = False,
        expected_token: object | None = None,
        expected_status_revision: object | None = None,
    ) -> object:
        coord = self.coordinator
        sn_str = str(sn)
        amp_ready = evse_amp_capability_ready(coord, sn_str)
        if requested_amps is not None:
            self.require_start_level(sn_str, requested_amps)
        elif self.native_current_mode_unknown(sn_str):
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="charger_status_unavailable"
            )
        connector = connector_id if connector_id is not None else 1
        fallback_cache = getattr(coord, "_start_without_level_fallback", None)
        degraded = bool(
            requested_amps is None
            and prefs.include_level is True
            and not prefs.strict
            and isinstance(fallback_cache, dict)
            and fallback_cache.get(sn_str)
        )
        include_level: bool | None
        if requested_amps is not None:
            # An unknown mode must not allow a connector-only fallback.
            include_level, strict_preference = True, True
        elif (
            degraded
            or not amp_ready
            or (
                prefs.mode == "MANUAL_CHARGING"
                and self.native_default_charge_control(sn_str)
            )
        ):
            include_level, strict_preference = False, True
        else:
            include_level, strict_preference = prefs.include_level, prefs.strict

        level_dispatched = False

        def authorize(has_level: bool) -> None:
            nonlocal level_dispatched
            self._authorize_charging_dispatch(sn_str, expected_token)
            if expected_status_revision is not None and (
                expected_status_revision is not self._auto_resume_status_revision
                or self._auto_resume_blocked(sn_str)
                or self.cached_charge_mode_preference(sn_str) != "MANUAL_CHARGING"
            ):
                raise _AutoResumeBlocked
            require_evse_control_status(coord, sn_str)
            # Discovery can finish after Stop, even between HTTP variants.
            # Never restart a native session with an unknown mode or limit.
            if amp_restart and (
                self.native_current_mode_unknown(sn_str)
                or (
                    requested_amps is None and self.native_manual_charge_control(sn_str)
                )
            ):
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="charger_status_unavailable",
                )
            if requested_amps is not None:
                self.require_start_level(sn_str, requested_amps)
            elif self.native_current_mode_unknown(sn_str):
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="charger_status_unavailable",
                )
            elif has_level:
                if self.charge_mode_start_preferences(
                    sn_str
                ).include_level is False or self.native_manual_charge_control(sn_str):
                    raise _StartWithoutLevel
                require_evse_amp_capability(coord, sn_str)
            level_dispatched = has_level

        used_no_level_fallback = False

        async def dispatch(include_level: bool | None, strict: bool) -> object:
            nonlocal used_no_level_fallback
            try:
                return await coord.client.start_charging(
                    sn_str,
                    amps,
                    connector,
                    include_level=include_level,
                    strict_preference=strict,
                    on_dispatch=authorize,
                )
            except (aiohttp.ClientResponseError, HttpUnauthorized) as err:
                current, delay = self._record_charging_failure(
                    sn_str, err, expected_token
                )
                if not current:
                    return {"status": "superseded"}
                if (
                    requested_amps is None
                    and include_level is True
                    and not strict
                    and err.status == 500
                    and delay is None
                    and (
                        getattr(err, "enphase_invalid_charge_level", False)
                        or "invalid charge level"
                        in str(getattr(err, "message", "")).lower()
                    )
                ):
                    # Retry only implicit levels explicitly rejected by the charger.
                    require_evse_control_status(coord, sn_str)
                    used_no_level_fallback = True
                    return await dispatch(False, True)
                error = (
                    ServiceValidationError
                    if err.status in (400, 404, 405) and delay is None
                    else HomeAssistantError
                )
                raise error(
                    f"Start charging was rejected by Enphase (HTTP {err.status}).",
                    translation_domain=DOMAIN,
                    translation_key="start_charging_rejected",
                    translation_placeholders={"status": str(err.status)},
                ) from err
            except _ChargingCommandSuperseded:
                return {"status": "superseded"}

        try:
            result = await dispatch(include_level, strict_preference)
        except _StartWithoutLevel:
            # The original request did not specify amps. Rebuild the variants
            # without a level, preserving the requested connector.
            include_level = False
            result = await dispatch(False, True)
        if getattr(coord, "runtime_active", True) is False:
            return result
        if expected_token is not None and not self._charging_command_is_current(
            sn_str, expected_token
        ):
            # A dispatched Start may have taken effect before the newer
            # command acquired the lock. Never resume the previous limit.
            self._session_starts.pop(sn_str, None)
            return {"status": "superseded"}
        result = _charging_result(
            result, level=amps if level_dispatched else None, connector=connector
        )
        if used_no_level_fallback:
            if not isinstance(fallback_cache, dict):
                fallback_cache = {}
                coord._start_without_level_fallback = fallback_cache
            fallback_cache[sn_str] = True
        elif include_level is True and prefs.include_level is True:
            if isinstance(fallback_cache, dict):
                fallback_cache.pop(sn_str, None)
        accepted_start = not (
            isinstance(result, dict) and result.get("status") in _START_NOOP_STATUSES
        )
        if expected_token is not None and accepted_start:
            if level_dispatched:
                coord.set_last_set_amps(sn_str, amps)
            if expected_status_revision is None:
                # Only a new accepted Start can replace the session intent.
                if level_dispatched:
                    self._record_session_start_intent(sn_str, connector, amps)
                elif self.native_manual_charge_control(sn_str):
                    self._record_session_start_intent(sn_str, connector, None)
                else:
                    self._session_starts.pop(sn_str, None)
        return result

    @tracked_control(
        "charging",
        arguments=(),
        serial_argument="sn",
        supersede=True,
        fixed_enabled=False,
    )
    async def async_stop_charging(
        self,
        sn: str,
        *,
        hold_seconds: float = 90.0,
        fast_seconds: int = 60,
        allow_unplugged: bool = True,
    ) -> object:
        coord = self.coordinator
        sn_str = str(sn)
        # Capture ownership before waiting for the lock or transport retries.
        amp_restart = self._is_amp_restart_owner(sn_str)
        self._begin_charging_command(sn_str)
        token = self.charging_command_token(sn_str)
        async with self._charging_command_lock(sn_str):
            if not self._charging_command_is_current(sn_str, token):
                return {"status": "superseded"}
            prefs = coord._charge_mode_start_preferences(sn_str)
            if not allow_unplugged:
                coord.require_plugged(sn_str)
            try:
                raw_result = await coord.client.stop_charging(
                    sn_str,
                    on_dispatch=partial(
                        self._authorize_stop_dispatch, sn_str, token, amp_restart
                    ),
                )
            except (aiohttp.ClientResponseError, HttpUnauthorized) as err:
                current, _ = self._record_charging_failure(sn_str, err, token)
                if not current:
                    return {"status": "superseded"}
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="stop_charging_rejected",
                    translation_placeholders={"status": str(err.status)},
                ) from err
            except _ChargingCommandSuperseded:
                return {"status": "superseded"}
            if not self._charging_command_is_current(sn_str, token):
                return self._charging_result_after_command_change(raw_result)
            result = _charging_result(raw_result)
            self._session_starts.pop(sn_str, None)
            runtime = getattr(coord, "control_updates", None)
            if runtime:
                runtime.invalidate_observations("charging", sn_str)
            await coord.async_start_streaming(
                manual=False, serial=sn_str, expected_state=False
            )
            if not self._charging_command_is_current(sn_str, token):
                return self._charging_result_after_command_change(result)
            coord.set_desired_charging(sn_str, False)
            coord.set_charging_expectation(sn_str, False, hold_for=hold_seconds)
            coord.kick_fast(fast_seconds)
            if prefs.enforce_mode == "SCHEDULED_CHARGING":
                await self._ensure_unchanged_charge_mode(sn_str, prefs.enforce_mode)
            if not self._charging_command_is_current(sn_str, token):
                return self._charging_result_after_command_change(result)
            await coord.async_request_refresh()
            return result

    def invalidate_amp_restart_intents(self) -> None:
        """Invalidate delayed commands before lifecycle task cancellation."""
        self._amp_restart_intents.clear()
        self._charging_command_tokens.clear()
        self._session_starts.clear()

    def charging_command_token(self, sn: str) -> object:
        """Identify the latest explicit command for one charger."""
        return self._charging_command_tokens.setdefault(str(sn), object())

    def _charging_command_lock(self, sn: str) -> asyncio.Lock:
        """Serialize cloud commands, retaining locks while older calls may wait."""
        return self._charging_command_locks.setdefault(sn, asyncio.Lock())

    def _charging_command_active(self, sn: str) -> bool:
        lock = self._charging_command_locks.get(sn)
        return lock is not None and lock.locked()

    def _charging_command_is_current(self, sn: str, token: object) -> bool:
        return (
            getattr(self.coordinator, "runtime_active", True) is not False
            and self._charging_command_tokens.get(sn) is token
        )

    def _charging_result_after_command_change(self, result: object) -> object:
        if getattr(self.coordinator, "runtime_active", True) is False:
            return result
        return {"status": "superseded"}

    def _authorize_charging_dispatch(self, sn: str, token: object | None) -> None:
        if not self.coordinator.runtime_active or (
            token is not None and not self._charging_command_is_current(sn, token)
        ):
            raise _ChargingCommandSuperseded

    def _native_current_blocks_restart(self, sn: str) -> bool:
        return self.native_default_charge_control(sn) and self.resolve_charge_mode_pref(
            sn
        ) in (None, "MANUAL_CHARGING")

    def _authorize_stop_dispatch(
        self, sn: str, token: object, amp_restart: bool
    ) -> None:
        self._authorize_charging_dispatch(sn, token)
        require_evse_control_status(self.coordinator, sn, stopping=True)
        if amp_restart and self._native_current_blocks_restart(sn):
            # Abort the whole sequence. A normal Stop result would trigger Start.
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="charger_status_unavailable"
            )

    def _is_amp_restart_owner(self, sn: str) -> bool:
        intent = self._amp_restart_intents.get(sn)
        return intent is not None and intent.owner is asyncio.current_task()

    def _begin_charging_command(self, sn: str) -> bool:
        """Record explicit intent without counting a restart's own commands."""
        if self._is_amp_restart_owner(sn):
            return False
        self._charging_command_tokens[sn] = object()
        superseded_restart = self._cancel_pending_amp_restart(sn)
        return superseded_restart or self._charging_command_active(sn)

    def _cancel_pending_amp_restart(self, sn: str) -> bool:
        """Let a newer explicit command supersede a queued amp restart."""
        task = getattr(self.coordinator, "_amp_restart_tasks", {}).get(sn)
        # The restart's own stop/start commands belong to the same intent.
        if task is None or task is asyncio.current_task():
            return False
        self.coordinator._amp_restart_tasks.pop(sn, None)
        self._amp_restart_intents.pop(sn, None)
        if not task.done() and not self._charging_command_active(sn):
            task.cancel()
        return True

    def schedule_amp_restart(
        self,
        sn: str,
        delay: float = AMP_RESTART_DELAY_S,
        *,
        expected_token: object | None = None,
    ) -> None:
        coord = self.coordinator
        sn_str = str(sn)
        if (
            expected_token is not None
            and self.charging_command_token(sn_str) is not expected_token
        ):
            return
        existing = coord._amp_restart_tasks.pop(sn_str, None)
        if (
            existing
            and not existing.done()
            and not self._charging_command_active(sn_str)
        ):
            existing.cancel()
        # HA may start tasks eagerly, before async_create_task returns.
        # Publish intent before creating the task so its first await can see it.
        self._amp_restart_intents[sn_str] = _AmpRestartIntent(
            requested_amps=coord.last_set_amps.get(sn_str)
        )
        restart = self._instance_override("_async_restart_after_amp_change")
        if not callable(restart):
            restart = self.async_restart_after_amp_change
        try:
            task = coord.hass.async_create_task(
                restart(sn_str, delay),
                name=f"enphase_ev_amp_restart_{redact_identifier(sn_str)}",
            )
        except TypeError:
            task = coord.hass.async_create_task(restart(sn_str, delay))
        coord._amp_restart_tasks[sn_str] = task
        coord.track_entry_background_task(task)

        def _cleanup(_: object) -> None:
            stored = coord._amp_restart_tasks.get(sn_str)
            if stored is task:
                coord._amp_restart_tasks.pop(sn_str, None)
                self._amp_restart_intents.pop(sn_str, None)

        task.add_done_callback(_cleanup)

    async def async_restart_after_amp_change(self, sn: str, delay: float) -> None:
        coord = self.coordinator
        sn_str = str(sn)
        intent = self._amp_restart_intents.get(sn_str)
        if intent is not None:
            intent.owner = asyncio.current_task()
        try:
            delay_s = max(0.0, float(delay))
        except Exception:  # noqa: BLE001
            delay_s = AMP_RESTART_DELAY_S
        fast_seconds = max(60, int(delay_s) if delay_s else 60)
        stop_hold = max(90.0, delay_s)
        # A queued legacy restart must not stop a now-native Manual session.
        if self._native_current_blocks_restart(sn_str):
            return
        # The Enphase app applies amp changes by restarting the active session.
        try:
            await coord.async_stop_charging(
                sn_str,
                hold_seconds=stop_hold,
                fast_seconds=fast_seconds,
                allow_unplugged=True,
            )
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug(
                "Amp restart stop failed for charger %s: %s",
                redact_identifier(sn_str),
                redact_text(err, site_ids=(coord.site_id,), identifiers=(sn_str,)),
            )
            return
        if intent is not None and self._amp_restart_intents.get(sn_str) is not intent:
            return
        if delay_s:
            try:
                await asyncio.sleep(delay_s)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                return
        # Recheck ownership even if a dependency suppressed task cancellation.
        if intent is not None and self._amp_restart_intents.get(sn_str) is not intent:
            return
        try:
            # Stop's follow-up refresh may have replaced the cached current.
            if intent is not None and intent.requested_amps is not None:
                await coord.async_start_charging(
                    sn_str, requested_amps=intent.requested_amps
                )
            else:
                await coord.async_start_charging(sn_str)
        except asyncio.CancelledError:
            raise
        except ServiceValidationError as err:
            reason = "validation error"
            key = getattr(err, "translation_key", "") or ""
            if "charger_not_plugged" in key:
                reason = "not plugged in"
            elif "auth_required" in key:
                reason = "authentication required"
            _LOGGER.debug(
                "Amp restart aborted for charger %s because %s",
                redact_identifier(sn_str),
                reason,
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug(
                "Amp restart start_charging failed for charger %s: %s",
                redact_identifier(sn_str),
                redact_text(err, site_ids=(coord.site_id,), identifiers=(sn_str,)),
            )

    def kick_fast(self, seconds: int = 60) -> None:
        try:
            sec = int(seconds)
        except Exception:
            sec = 60
        self.coordinator._fast_until = time.monotonic() + max(1, sec)

    def streaming_active(self) -> bool:
        coord = self.coordinator
        if not coord._streaming:
            return False
        if coord._streaming_until is None:
            return True
        now = time.monotonic()
        if now >= coord._streaming_until:
            self.clear_streaming_state()
            return False
        return True

    def clear_streaming_state(self) -> None:
        coord = self.coordinator
        coord._streaming = False
        coord._streaming_until = None
        coord._streaming_manual = False
        coord._streaming_targets.clear()

    @staticmethod
    def streaming_response_ok(response: object) -> bool:
        if not isinstance(response, dict):
            return True
        status = response.get("status")
        if status is None:
            return True
        status_norm = str(status).strip().lower()
        return status_norm in ("accepted", "ok", "success")

    @staticmethod
    def streaming_duration_s(response: object) -> float:
        duration = STREAMING_DEFAULT_DURATION_S
        if isinstance(response, dict):
            raw = response.get("duration_s")
            if raw is not None:
                try:
                    duration = float(raw)
                except Exception:
                    duration = STREAMING_DEFAULT_DURATION_S
        return max(1.0, duration)

    async def async_start_streaming(
        self,
        *,
        manual: bool = False,
        serial: str | None = None,
        expected_state: bool | None = None,
    ) -> None:
        coord = self.coordinator
        was_active = self.streaming_active()
        if not manual and coord._streaming_manual:
            return
        response = None
        start_ok = False
        try:
            response = await coord.client.start_live_stream()
        except Exception as err:  # noqa: BLE001
            if not was_active:
                _LOGGER.debug(
                    "Live stream start failed: %s",
                    redact_text(err, site_ids=(coord.site_id,)),
                )
                return
        else:
            start_ok = self.streaming_response_ok(response)
            if not start_ok and not was_active:
                _LOGGER.debug(
                    "Live stream start rejected: %s",
                    redact_text(response, site_ids=(coord.site_id,)),
                )
                return
        if start_ok:
            duration = self.streaming_duration_s(response)
            coord._streaming = True
            coord._streaming_until = time.monotonic() + duration
        if manual:
            coord._streaming_manual = True
            coord._streaming_targets.clear()
        elif (self.streaming_active() or was_active) and serial is not None:
            if expected_state is not None:
                coord._streaming_targets[str(serial)] = bool(expected_state)

    async def async_stop_streaming(self, *, manual: bool = False) -> None:
        coord = self.coordinator
        active = self.streaming_active()
        if not manual and coord._streaming_manual:
            return
        if not manual and not active:
            return
        try:
            await coord.client.stop_live_stream()
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug(
                "Live stream stop failed: %s",
                redact_text(err, site_ids=(coord.site_id,)),
            )
        self.clear_streaming_state()

    def schedule_stream_stop(self, *, force: bool = False) -> None:
        coord = self.coordinator
        existing = coord._streaming_stop_task
        if existing and not existing.done():
            return

        async def _runner() -> None:
            if force:
                # Command confirmation can release its own state while a
                # combined MQTT read still needs the shared fast-stream window.
                if (
                    getattr(coord.client, "charger_monitoring_active", False)
                    is not True
                ):
                    try:
                        await coord.client.stop_live_stream()
                    except Exception as err:  # noqa: BLE001
                        _LOGGER.debug(
                            "Live stream stop failed: %s",
                            redact_text(err, site_ids=(coord.site_id,)),
                        )
                self.clear_streaming_state()
            else:
                await coord.async_stop_streaming()

        try:
            task = coord.hass.async_create_task(
                _runner(), name="enphase_ev_stop_stream"
            )
        except TypeError:
            task = coord.hass.async_create_task(_runner())
        coord._streaming_stop_task = task

        def _cleanup(task: asyncio.Task[None]) -> None:
            if coord._streaming_stop_task is task:
                coord._streaming_stop_task = None

        task.add_done_callback(_cleanup)

    def record_actual_charging(self, sn: str, charging: bool | None) -> None:
        coord = self.coordinator
        sn_str = str(sn)
        if charging is None:
            self.state._last_actual_charging.pop(sn_str, None)
            return
        previous = self.state._last_actual_charging.get(sn_str)
        if previous is not None and previous != charging:
            coord.kick_fast(FAST_TOGGLE_POLL_HOLD_S)
        self.state._last_actual_charging[sn_str] = charging
        if not coord._streaming_manual and self.streaming_active():
            expected = coord._streaming_targets.get(sn_str)
            if expected is not None and charging == expected:
                coord._streaming_targets.pop(sn_str, None)
                if not coord._streaming_targets:
                    coord._streaming = False
                    coord._streaming_until = None
                    coord._schedule_stream_stop(force=True)

    def set_charging_expectation(
        self,
        sn: str,
        should_charge: bool,
        hold_for: float = 90.0,
    ) -> None:
        sn_str = str(sn)
        try:
            hold = float(hold_for)
        except Exception:
            hold = 90.0
        if hold <= 0:
            self.state._pending_charging.pop(sn_str, None)
            return
        expires = time.monotonic() + hold
        self.state._pending_charging[sn_str] = (bool(should_charge), expires)

    def slow_interval_floor(self) -> int:
        coord = self.coordinator
        fast_floor = DEFAULT_FAST_POLL_INTERVAL
        slow_floor = DEFAULT_SLOW_POLL_INTERVAL
        if coord.config_entry is not None:
            fast_floor, slow_floor = normalize_poll_intervals(
                coord.config_entry.options.get(
                    OPT_FAST_POLL_INTERVAL,
                    DEFAULT_FAST_POLL_INTERVAL,
                ),
                coord.config_entry.options.get(
                    OPT_SLOW_POLL_INTERVAL,
                    DEFAULT_SLOW_POLL_INTERVAL,
                ),
            )
        if coord.update_interval:
            try:
                slow_floor = max(slow_floor, int(coord.update_interval.total_seconds()))
            except Exception:
                pass
        # Home Assistant's coordinator interval remains the lower bound for slow mode.
        _, slow_floor = normalize_poll_intervals(fast_floor, slow_floor)
        return int(slow_floor)

    def set_last_set_amps(self, sn: str, amps: int) -> None:
        safe = self.apply_amp_limits(str(sn), amps)
        self.coordinator.last_set_amps[str(sn)] = safe

    def require_plugged(self, sn: str) -> None:
        coord = self.coordinator
        try:
            data = (coord.data or {}).get(str(sn), {})
        except Exception:
            data = {}
        if data.get("plugged") is True:
            return
        display = data.get("display_name") or data.get("name") or sn
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="charger_not_plugged",
            translation_placeholders={"name": str(display)},
        )

    def ensure_serial_tracked(self, serial: str) -> bool:
        coord = self.coordinator
        if not hasattr(coord, "serials") or coord.serials is None:
            coord.serials = set()
        if not hasattr(coord, "_serial_order") or coord._serial_order is None:
            coord._serial_order = []
        if serial is None:
            return False
        try:
            sn = str(serial).strip()
        except Exception:
            return False
        if not sn:
            return False
        if sn not in coord.serials:
            coord.serials.add(sn)
            if sn not in coord._serial_order:
                coord._serial_order.append(sn)
            _LOGGER.info(
                "Discovered Enphase charger serial=%s during update",
                redact_identifier(sn),
            )
            return True
        if sn not in coord._serial_order:
            coord._serial_order.append(sn)
        return False

    def get_desired_charging(self, sn: str) -> bool | None:
        desired = self.state._desired_charging.get(str(sn))
        return desired if isinstance(desired, bool) else None

    def set_desired_charging(self, sn: str, desired: bool | None) -> None:
        sn_str = str(sn)
        if desired is None:
            self.state._desired_charging.pop(sn_str, None)
            return
        self.state._desired_charging[sn_str] = bool(desired)

    @staticmethod
    def coerce_amp(value: object) -> int | None:
        if value is None:
            return None
        try:
            if isinstance(value, str):
                stripped = value.strip()
                if not stripped:
                    return None
                return int(float(stripped))
            if isinstance(value, (int, float)):
                return int(float(value))
        except Exception:
            return None
        return None

    def amp_limits(self, sn: str) -> tuple[int | None, int | None]:
        try:
            data = (self.coordinator.data or {}).get(str(sn))
        except Exception:
            data = None
        data = data or {}
        min_amp = self.coerce_amp(data.get("min_amp"))
        max_amp = self.coerce_amp(data.get("max_amp"))
        if min_amp is not None and max_amp is not None and max_amp < min_amp:
            max_amp = min_amp
        return min_amp, max_amp

    def apply_amp_limits(self, sn: str, amps: int | float | str | None) -> int:
        value = self.coerce_amp(amps)
        if value is None:
            value = 32
        min_amp, max_amp = self.amp_limits(sn)
        if max_amp is not None and value > max_amp:
            value = max_amp
        if min_amp is not None and value < min_amp:
            value = min_amp
        return value

    def pick_start_amps(
        self,
        sn: str,
        requested: int | float | str | None = None,
        fallback: int = 32,
    ) -> int:
        sn_str = str(sn)
        candidates: list[int | float | str | None] = []
        if requested is not None:
            candidates.append(requested)
        candidates.append(self.coordinator.last_set_amps.get(sn_str))
        try:
            data = (self.coordinator.data or {}).get(sn_str)
        except Exception:
            data = None
        data = data or {}
        for key in ("charging_level", "session_charge_level"):
            if key in data:
                raw_candidate = data.get(key)
                if isinstance(raw_candidate, (int, float, str)):
                    candidates.append(raw_candidate)
        candidates.append(fallback)
        for candidate in candidates:
            coerced = self.coerce_amp(candidate)
            if coerced is not None:
                return self.apply_amp_limits(sn_str, coerced)
        return self.apply_amp_limits(sn_str, fallback)

    def control_pending(self, control: str, sn: str) -> bool:
        runtime = getattr(self.coordinator, "control_updates", None)
        return bool(
            runtime
            and (update := runtime.updates.get((control, sn)))
            and update.status == "pending"
        )

    def charge_mode_confirmation_active(self, sn: str) -> bool:
        pending = self.state._charge_mode_pending.get(sn)
        return bool(
            pending and time.monotonic() - pending[1] < CHARGE_MODE_CONFIRMATION_FAST_S
        )

    def schedule_profile_charge_mode_refresh(self) -> None:
        """Read the scheduler choices once after a confirmed system profile write."""
        coord = self.coordinator
        # A read started under the previous profile must not win the cache race.
        self._profile_revision = revision = object()
        serials = coord.iter_serials()
        if not serials or coord.scheduler_backoff_active():
            return

        async def refresh() -> None:
            # The profile read may have finished by the time this task runs.
            with (
                guarded_read_scope(
                    lambda: coord.runtime_active and self._profile_revision is revision
                ),
                request_metrics_scope("write_followup"),
            ):
                # Read idle chargers first. A write can fail without scheduling
                # its own readback, so wait for its outcome before reading.
                for sn in sorted(
                    serials, key=self._charge_mode_submitting.__contains__
                ):
                    for _ in range(2):
                        if submission := self._charge_mode_submitting.get(sn):
                            await submission.wait()
                        if (
                            coord.scheduler_backoff_active()
                            or self._profile_revision is not revision
                        ):
                            return
                        status = self._charge_mode_status_readbacks.get(sn)
                        pending = self.state._charge_mode_pending.get(sn)
                        mode = await self.async_get_charge_mode(sn, force_read=True)
                        # Retry once if newer status or a write superseded the read.
                        if mode or (
                            self._charge_mode_status_readbacks.get(sn) is status
                            and self.state._charge_mode_pending.get(sn) is pending
                        ):
                            break
                    # The scheduler can return choices without an enabled mode.
                    coord.publish_enrichment(
                        dict(coord.data or {}), only_when_changed=True
                    )

        coord.track_entry_background_task(
            coord.hass.async_create_task(
                refresh(), name="enphase_ev_profile_charge_modes"
            )
        )

    @control_readback("evse:charge_mode")
    async def async_get_charge_mode(
        self, sn: str, *, force_read: bool = False
    ) -> str | None:
        pending = self.state._charge_mode_pending.get(sn)
        cached = self.cached_charge_mode_preference(sn)
        if sn in self._charge_mode_submitting:
            return None if force_read else cached
        if (
            not force_read
            and cached is not None
            and not self.charge_mode_confirmation_active(sn)
        ):
            return cached
        profile_revision = self._profile_revision
        previous_readback = self.state._charge_mode_cache.get(sn)
        previous_status_readback = self._charge_mode_status_readbacks.get(sn)

        def is_current() -> bool:
            return (
                self.coordinator.runtime_active
                and profile_revision is self._profile_revision
                and self.state._charge_mode_pending.get(sn) is pending
                and self.state._charge_mode_cache.get(sn) is previous_readback
                and (
                    self.charge_mode_confirmation_active(sn)
                    or self._charge_mode_status_readbacks.get(sn)
                    is previous_status_readback
                )
            )

        now = time.monotonic()
        try:
            with narrow_read_scope(is_current=is_current):
                try:
                    response = await self.coordinator.client.charge_mode(sn)
                except SchedulerUnavailable as err:
                    check_enlighten_read_current()
                    self.coordinator.note_scheduler_unavailable(err)
                    return None
                check_enlighten_read_current()
                mode = self.normalize_charge_mode_preference(response)
        except Exception:
            return None
        if mode:
            self._cache_scheduler_charge_mode(sn, mode, now)
            self.coordinator.mark_scheduler_available()
            if pending is not None and mode == pending[0]:
                self.state._charge_mode_pending.pop(sn)
        return mode

    @control_readback("evse:green_battery")
    async def async_get_green_battery_setting(
        self, sn: str
    ) -> tuple[bool | None, bool] | None:
        now = time.monotonic()
        cached = self.state._green_battery_cache.get(sn)
        if (
            cached
            and (now - cached[2] < GREEN_BATTERY_CACHE_TTL)
            and not self.control_pending("green_battery", sn)
        ):
            return cached[0], cached[1]
        try:
            settings = await self.coordinator.client.green_charging_settings(sn)
        except SchedulerUnavailable as err:
            self.coordinator.note_scheduler_unavailable(err)
            return None
        except Exception:
            return None
        self.coordinator.mark_scheduler_available()
        enabled: bool | None = None
        supported = False

        def _as_bool(value: object) -> bool | None:
            if value is None:
                return None
            if isinstance(value, bool):
                return value
            if isinstance(value, (int, float)):
                return value != 0
            if isinstance(value, str):
                normalized = value.strip().lower()
                if normalized in ("true", "1", "yes", "y"):
                    return True
                if normalized in ("false", "0", "no", "n"):
                    return False
            return None

        if isinstance(settings, list):
            for item in settings:
                if not isinstance(item, dict):
                    continue
                if item.get("chargerSettingName") != GREEN_BATTERY_SETTING:
                    continue
                supported = True
                enabled = _as_bool(item.get("enabled"))
                break
        self.state._green_battery_cache[sn] = (enabled, supported, now)
        return enabled, supported

    def _note_auth_failure(
        self, sn: str, err: BaseException, *, operation: str
    ) -> None:
        _LOGGER.debug(
            "Charger authentication %s failed (%s), HTTP status %s",
            operation,
            type(err).__name__,
            getattr(err, "status", None),
        )
        if isinstance(err, AuthSettingsUnavailable):
            self.coordinator.note_auth_settings_unavailable(err)
        if isinstance(err, AuthSettingsUnavailable) or transient_read_error(err):
            # A transport outage cannot reverse an earlier denial.
            self.state._auth_read_failures.setdefault(sn, "transient")
        else:
            self.state._auth_read_failures[sn] = "invalid"

    async def async_get_auth_settings(
        self, sn: str
    ) -> tuple[bool | None, bool | None, bool, bool] | None:
        coord = self.coordinator
        now = time.monotonic()
        cached = self._fresh_auth_settings(sn, now)
        if cached and not self._auth_confirmation_pending(sn):
            return cached
        if coord._auth_settings_backoff_active():
            # Unsupported auth endpoints are treated as transient so older
            # installs keep working.
            recent = self._auth_observation(sn, time.monotonic())
            return recent.values if recent else None
        tokens = coord.control_updates.read_tokens()
        try:
            settings = await coord.client.charger_auth_settings(sn)
        except Exception as err:
            self._note_auth_failure(sn, err, operation="read")
            return None
        app_enabled: bool | None = None
        rfid_enabled: bool | None = None
        app_supported = False
        app_pending = False
        rfid_supported = False

        def _coerce(value: object) -> bool | None:
            if value is None:
                return None
            if isinstance(value, bool):
                return value
            if isinstance(value, (int, float)):
                return value != 0
            if isinstance(value, str):
                normalized = value.strip().lower()
                if normalized in (
                    "true",
                    "1",
                    "yes",
                    "y",
                    "enabled",
                    "enable",
                    "on",
                ):
                    return True
                if normalized in (
                    "false",
                    "0",
                    "no",
                    "n",
                    "disabled",
                    "disable",
                    "off",
                    "",
                ):
                    return False
            return None

        if isinstance(settings, list):
            for item in settings:
                if not isinstance(item, dict):
                    continue
                key: object = item.get("key")
                raw = item.get("value")
                requested = item.get("reqValue")
                # Some chargers echo the applied value even after confirmation.
                if requested is None:
                    pending = item.get("status", 1) != 1
                else:
                    status = item.get("status")
                    pending = (
                        type(status) is not int
                        or status != 1
                        or type(requested) is not type(raw)
                        or requested != raw
                    )
                if raw is None and ("value" in item or "reqValue" in item):
                    raw = False
                enabled = None if pending else _coerce(raw)
                if key == AUTH_APP_SETTING:
                    app_pending = app_pending or pending
                    app_supported = True
                    app_enabled = enabled
                elif key == AUTH_RFID_SETTING:
                    rfid_supported = True
                    rfid_enabled = enabled
        # A read predating either write must not replace the shared auth cache.
        if not (
            coord.control_updates.read_is_current(("app_authentication", sn), tokens)
            and coord.control_updates.read_is_current(
                ("rfid_authentication", sn), tokens
            )
        ):
            return None
        if not app_supported and not rfid_supported:
            self.state._auth_read_failures[sn] = "invalid"
            return None
        if app_pending:
            cached = self._fresh_auth_settings(sn, time.monotonic())
            app_enabled = cached.app_enabled if cached else None
        self.state._auth_read_failures.pop(sn, None)
        coord.mark_auth_settings_available()
        settings_row = AuthSettings(
            app_enabled, rfid_enabled, app_supported, rfid_supported
        )
        cache = self.state._auth_settings_cache
        if app_pending:
            # Keep independent RFID feedback for outage fallback without
            # renewing app write authority or confirming the requested value.
            if cached is None:
                cache.pop(sn, None)
            else:
                cache[sn] = (*settings_row, cache[sn][-1])
        else:
            cache[sn] = (*settings_row, now)
        if rfid_enabled is not None:
            coord.control_updates.observe(
                "rfid_authentication", sn, {"enabled": rfid_enabled}, tokens
            )
        if not app_pending and app_enabled is not None:
            coord.control_updates.observe(
                "app_authentication", sn, {"enabled": app_enabled}, tokens
            )
        return settings_row

    def _phase_refresh_due_at(self, sn: str, observed: float) -> float:
        """Use the shorter polling interval only on supported installations."""
        return observed + (
            PHASE_SWITCH_CONFIG_CACHE_TTL
            if self.phase_switching_supported(sn)
            else CHARGER_CONFIG_CACHE_TTL
        )

    def _fresh_charger_config(self, sn: str, now: float) -> dict[str, object]:
        """Keep negative cache entries so missing settings do not trigger retries."""
        values, observed = self.state._charger_config_cache.get(sn, ({}, now))
        fresh = dict(values) if now - observed < CHARGER_CONFIG_CACHE_TTL else {}
        if PHASE_SWITCH_CONFIG_SETTING in values:
            _, phase_at = self._phase_readbacks.get(sn, (None, observed))
            if now < self._phase_refresh_due_at(sn, phase_at):
                fresh[PHASE_SWITCH_CONFIG_SETTING] = values[PHASE_SWITCH_CONFIG_SETTING]
            else:
                fresh.pop(PHASE_SWITCH_CONFIG_SETTING, None)
        return fresh

    def _charger_config_backoff_active(self, sn: str, now: float) -> bool:
        until = self.state._charger_config_backoff_until.get(sn)
        return until is not None and until > now

    def _charger_config_due(
        self, sn: str, keys: Iterable[str], now: float
    ) -> list[str]:
        fresh = self._fresh_charger_config(sn, now)
        if self.control_pending("default_charge_level", sn):
            fresh.pop(DEFAULT_CHARGE_LEVEL_SETTING, None)
        if self.control_pending("automatic_phase_switching", sn):
            fresh.pop(PHASE_SWITCH_CONFIG_SETTING, None)
        return [key for key in keys if key not in fresh]

    async def async_get_charger_config(
        self,
        sn: str,
        *,
        keys: Iterable[str],
    ) -> dict[str, object] | None:
        now = time.monotonic()
        requested: list[str] = []
        seen: set[str] = set()
        for key in keys:
            try:
                key_text = str(key).strip()
            except Exception:
                continue
            if not key_text or key_text in seen:
                continue
            seen.add(key_text)
            requested.append(key_text)
        if not requested:
            return {}

        due = self._charger_config_due(sn, requested, now)
        if due and not self._charger_config_backoff_active(sn, now):
            response = await self._async_read_charger_config(sn, due)
            if response is not None:
                # A phase read racing a write may have been discarded.
                if (
                    PHASE_SWITCH_CONFIG_SETTING in due
                    and PHASE_SWITCH_CONFIG_SETTING not in response
                ):
                    seen.discard(PHASE_SWITCH_CONFIG_SETTING)
                return self.resolve_cached_charger_config((sn,), keys=seen).get(sn, {})
        if DEFAULT_CHARGE_LEVEL_SETTING in due:
            return None
        return self.resolve_cached_charger_config((sn,), keys=seen.difference(due)).get(
            sn
        )

    @control_readback("evse:default_charge_level")
    async def _async_read_charger_config(
        self, sn: str, due: list[str]
    ) -> dict[str, object] | None:
        """Only freshly fetched keys may confirm a pending control."""
        coord = self.coordinator
        now = time.monotonic()
        seen = set(due)
        tokens = coord.control_updates.read_tokens()
        try:
            with runtime_read_scope(lambda: coord.runtime_active):
                settings = await coord.client.charger_config(sn, due)
        except Exception:
            self.state._charger_config_backoff_until[sn] = (
                time.monotonic() + CHARGER_CONFIG_FAILURE_BACKOFF_S
            )
            return None

        if not isinstance(settings, list):
            self.state._charger_config_backoff_until[sn] = (
                time.monotonic() + CHARGER_CONFIG_FAILURE_BACKOFF_S
            )
            return None
        phase_key = ("automatic_phase_switching", sn)
        if (
            PHASE_SWITCH_CONFIG_SETTING in seen
            and not coord.control_updates.read_is_current(
                phase_key, tokens, require_submission_complete=True
            )
        ):
            # Discard only stale phase feedback, preserving independent config reads.
            seen.remove(PHASE_SWITCH_CONFIG_SETTING)
            if not seen:
                return None
        phase: dict[str, object] = {}
        previous, observed = self.state._charger_config_cache.get(sn, ({}, now))
        merged = dict(previous)
        returned_keys: set[str] = set()
        for item in settings:
            if not isinstance(item, dict):
                continue
            raw_key: object = item.get("key")
            try:
                key_text = str(raw_key).strip()
            except Exception:
                continue
            if key_text not in seen:
                continue
            if key_text == PHASE_SWITCH_CONFIG_SETTING:
                # Conflicting duplicate rows cannot establish a settled value.
                if key_text in returned_keys:
                    phase = {}
                    merged[key_text] = _MISSING_CHARGER_CONFIG_VALUE
                    continue
                phase = item
            returned_keys.add(key_text)
            if "value" in item:
                merged[key_text] = item.get("value")
            elif "reqValue" in item:
                merged[key_text] = item.get("reqValue")
            else:
                merged[key_text] = _MISSING_CHARGER_CONFIG_VALUE
        for key in seen:
            if key not in returned_keys:
                merged[key] = _MISSING_CHARGER_CONFIG_VALUE

        if PHASE_SWITCH_CONFIG_SETTING in seen:
            # Only a settled read started after acknowledgement can confirm a write.
            value = phase.get("value")
            if (
                type(phase.get("status")) is int
                and phase.get("status") == PHASE_SWITCH_APPLIED
                and phase.get("reqValue") is None
                and value in (PHASE_AUTOMATIC, PHASE_THREE)
            ):
                enabled = value == PHASE_AUTOMATIC
                self._phase_readbacks[sn] = (enabled, now)
                coord.control_updates.observe(
                    "automatic_phase_switching", sn, {"enabled": enabled}, tokens
                )
            else:
                self._phase_readbacks[sn] = (None, now)
                if (
                    phase.get("status") == PHASE_SWITCH_ACCEPTED
                    or phase.get("reqValue") is not None
                ):
                    # Cache the absence of an applied value. Only a pending local
                    # command should bypass the normal configuration interval.
                    merged[PHASE_SWITCH_CONFIG_SETTING] = _MISSING_CHARGER_CONFIG_VALUE

        # A phase-only refresh must not renew the hourly settings.
        if seen != {PHASE_SWITCH_CONFIG_SETTING}:
            observed = now
        self.state._charger_config_cache[sn] = (merged, observed)
        self.state._charger_config_backoff_until.pop(sn, None)
        return {
            key: merged[key]
            for key in seen
            if merged[key] is not _MISSING_CHARGER_CONFIG_VALUE
        }

    def set_charge_mode_cache(self, sn: str, mode: str) -> None:
        normalized = self.normalize_charge_mode_preference(mode)
        if normalized is None:
            return
        self._cache_scheduler_charge_mode(str(sn), normalized, time.monotonic())

    def _cache_scheduler_charge_mode(
        self, sn: str, mode: str, cached_at: float
    ) -> None:
        self.state._charge_mode_cache[sn] = (mode, cached_at)
        self._charge_mode_scheduler_received_at[sn] = dt_util.utcnow()

    def set_green_battery_cache(
        self, sn: str, enabled: bool, supported: bool = True
    ) -> None:
        self.state._green_battery_cache[str(sn)] = (
            bool(enabled),
            bool(supported),
            time.monotonic(),
        )

    def set_app_auth_cache(self, sn: str, enabled: bool) -> None:
        sn_str = str(sn)
        now = time.monotonic()
        cached = self.state._auth_settings_cache.get(sn_str)
        if cached:
            _, rfid_enabled, _app_supported, rfid_supported, _ts = cached
            self.state._auth_settings_cache[sn_str] = (
                bool(enabled),
                rfid_enabled,
                True,
                rfid_supported,
                now,
            )
            return
        self.state._auth_settings_cache[sn_str] = (
            bool(enabled),
            None,
            True,
            False,
            now,
        )

    @staticmethod
    def _coerce_charge_level(value: object) -> int | None:
        if value in (None, ""):
            return None
        try:
            return int(float(str(value).strip()))
        except Exception:  # noqa: BLE001
            return None

    def _set_evse_toggle_pending(self, attr_name: str, sn: str, enabled: bool) -> None:
        pending = getattr(self.coordinator, attr_name, None)
        if not isinstance(pending, dict):
            pending = {}
            setattr(self.coordinator, attr_name, pending)
        pending[str(sn)] = (
            bool(enabled),
            time.monotonic() + EVSE_TOGGLE_PENDING_HOLD_S,
        )

    def charge_mode_readback_pending(self, serial: str) -> bool:
        """Track unconfirmed scheduler capability across optional read failures."""
        return self.charge_mode_confirmation_active(serial) or (
            getattr(self.coordinator, "cached_reload", False) is True
            and self.cached_charge_mode_preference(serial) is None
        )

    def charge_mode_control_ready(self, serial: str) -> bool:
        """Require scheduler evidence from this runtime after a cached reload."""
        return self.coordinator.scheduler_available and (
            getattr(self.coordinator, "cached_reload", False) is not True
            or self.cached_charge_mode_preference(serial) is not None
        )

    def legacy_green_battery_control_ready(self, serial: str) -> bool:
        """Require a learned, supported legacy preference after reload."""
        enabled, supported = self.resolve_cached_green_battery_settings((serial,)).get(
            serial, (None, False)
        )
        return (
            self.coordinator.scheduler_available and supported and enabled is not None
        )

    def green_battery_control_ready(self, serial: str) -> bool:
        """Check the battery-owned preference or the charger's scheduler setting."""
        coordinator = self.coordinator
        if (
            availability := coordinator.battery_ev_preference_control_readiness()
        ) is not None:
            return availability
        if coordinator.cached_reload:
            return self.legacy_green_battery_control_ready(serial)
        row = (coordinator.data or {}).get(serial, {})
        return (
            coordinator.scheduler_available
            and row.get("green_battery_supported") is True
            and row.get("green_battery_enabled") is not None
        )

    def _require_charge_mode_control(self, serial: str) -> None:
        if getattr(
            self.coordinator, "cached_reload", False
        ) is True and not self.charge_mode_control_ready(serial):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="scheduler_service_unavailable",
            )

    @tracked_control(
        "charge_mode",
        arguments=("mode",),
        serial_argument="sn",
        require_dispatch_capability=_require_charge_mode_control,
    )
    async def async_set_charge_mode(
        self,
        sn: str,
        mode: str,
        *,
        previous_mode: str | None = None,
    ) -> None:
        sn_str = str(sn)
        self._require_charge_mode_control(sn_str)
        controls = self.coordinator.control_updates
        key = ("charge_mode", sn_str)
        update = controls.updates[key]
        self.state._charge_mode_pending[sn_str] = (mode, time.monotonic())
        self._charge_mode_submitting[sn_str] = asyncio.Event()
        self.coordinator.publish_runtime_state_update("charge_mode")
        accepted = False
        try:
            result = await self.coordinator.client.set_charge_mode(
                sn_str,
                mode,
                previous_mode=previous_mode,
            )
            accepted = True
        except EnlightenReadSuperseded as err:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="charger_status_unavailable"
            ) from err
        except SchedulerUnavailable as err:
            if self.coordinator.runtime_active:
                self.coordinator.note_scheduler_unavailable(err)
            raise
        finally:
            self._charge_mode_submitting.pop(sn_str).set()
            # Failed/cancelled submissions have no accepted request to confirm.
            if not accepted:
                self.state._charge_mode_pending.pop(sn_str, None)
                self.coordinator.publish_runtime_state_update("charge_mode")
        if self.coordinator.runtime_active:
            if (
                controls.is_submitting(key, update)
                and isinstance(result, VerifiedChargeModeResult)
                and result.get("mode") == mode
            ):
                self.set_charge_mode_cache(sn_str, mode)
                self.state._charge_mode_pending.pop(sn_str, None)
                controls.observe(*key, {"mode": mode}, controls.read_tokens())
            controls.finish(key, update)
            self.coordinator.mark_scheduler_available()
            await self.coordinator.async_request_refresh()

    def _require_legacy_green_battery_control(self, serial: str) -> None:
        if getattr(
            self.coordinator, "cached_reload", False
        ) is True and not self.legacy_green_battery_control_ready(serial):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="scheduler_service_unavailable",
            )

    async def async_set_green_battery_setting(self, sn: str, *, enabled: bool) -> None:
        require_evse_control_status(self.coordinator, str(sn))
        preferences = preferences_for(self.coordinator)
        if preferences is not None:
            if preferences.seen:
                with cached_evse_dispatch_scope(
                    self.coordinator,
                    str(sn),
                    preferences.require_write_capability,
                ):
                    await preferences.async_update(enabled=enabled)
                return
            self.coordinator.assert_ai_managed_battery_settings_writable()
        self._require_legacy_green_battery_control(str(sn))
        await self._async_set_legacy_green_battery_setting(sn, enabled=enabled)

    @tracked_control(
        "green_battery",
        arguments=("enabled",),
        serial_argument="sn",
        require_dispatch_capability=_require_legacy_green_battery_control,
    )
    async def _async_set_legacy_green_battery_setting(
        self, sn: str, *, enabled: bool
    ) -> None:
        sn_str = str(sn)
        try:
            await self.coordinator.client.set_green_battery_setting(
                sn_str, enabled=enabled
            )
        except SchedulerUnavailable as err:
            self.coordinator.note_scheduler_unavailable(err)
            raise
        self.coordinator.mark_scheduler_available()
        self._set_evse_toggle_pending("_green_battery_pending", sn_str, enabled)
        await self.coordinator.async_request_refresh()

    def auth_read_available(self, serial: str) -> bool:
        """Another charger's successful lookup cannot clear this charger's failure."""
        return (
            self.coordinator.auth_settings_available
            and serial not in self.state._auth_read_failures
        )

    def app_auth_control_ready(self, serial: str) -> bool:
        if not self.auth_read_available(serial):
            return False
        auth = self._fresh_auth_settings(serial, time.monotonic())
        return bool(auth and auth.app_supported and auth.app_enabled is not None)

    def _require_app_auth_control(self, serial: str) -> None:
        if not self.app_auth_control_ready(serial):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="auth_settings_service_unavailable",
            )

    @tracked_control(
        "app_authentication",
        arguments=("enabled",),
        serial_argument="sn",
        require_dispatch_capability=_require_app_auth_control,
    )
    async def async_set_app_authentication(self, sn: str, *, enabled: bool) -> None:
        sn_str = str(sn)
        self._require_app_auth_control(sn_str)
        try:
            await self.coordinator.client.set_app_authentication(
                sn_str, enabled=enabled
            )
        except AuthSettingsUnavailable as err:
            self._note_auth_failure(sn_str, err, operation="write")
            raise
        self.coordinator.mark_auth_settings_available()
        self._set_evse_toggle_pending("_app_auth_pending", sn_str, enabled)
        await self.coordinator.async_request_refresh()

    def rfid_auth_control_ready(self, serial: str) -> bool:
        """Require confirmed RFID support and a fresh, settled readback."""
        if not self.auth_read_available(serial):
            return False
        auth = self._fresh_auth_settings(serial, time.monotonic())
        return bool(auth and auth.rfid_supported and auth.rfid_enabled is not None)

    def _require_rfid_auth_control(self, serial: str) -> None:
        if not self.rfid_auth_control_ready(serial):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="auth_settings_service_unavailable",
            )

    @tracked_control(
        "rfid_authentication",
        arguments=("enabled",),
        serial_argument="sn",
        require_dispatch_capability=_require_rfid_auth_control,
    )
    async def async_set_rfid_authentication(self, sn: str, *, enabled: bool) -> None:
        """Write only the RFID setting and wait for tracked readback."""
        sn_str = str(sn)
        self._require_rfid_auth_control(sn_str)
        try:
            await self.coordinator.client.set_rfid_authentication(
                sn_str, enabled=enabled
            )
        except AuthSettingsUnavailable as err:
            self._note_auth_failure(sn_str, err, operation="write")
            raise
        self.coordinator.mark_auth_settings_available()
        await self.coordinator.async_request_refresh()

    def phase_switching_supported(
        self, serial: str, *, row: Mapping[str, object] | None = None
    ) -> bool:
        """Require three-phase wiring regardless of the current charging mode."""
        if row is None:
            row = (self.coordinator.data or {}).get(serial, {})
        return (
            row.get("phase_count") == 3
            and self.coordinator.evse_feature_flag_enabled(
                "evse_phase_switching", serial
            )
            is True
            and self.coordinator.evse_feature_flag_enabled(
                "phase_config_support", serial
            )
            is True
        )

    def automatic_phase_switching(
        self, serial: str, *, row: Mapping[str, object] | None = None
    ) -> bool | None:
        """Return only fresh, applied settings on supported installations."""
        reading = self._phase_readbacks.get(serial)
        if (
            reading is None
            or time.monotonic() - reading[1] >= CHARGER_CONFIG_CACHE_TTL
            or not self.phase_switching_supported(serial, row=row)
        ):
            return None
        return reading[0]

    def _require_phase_control(self, serial: str) -> None:
        if self.automatic_phase_switching(serial) is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="phase_switching_unavailable"
            )

    @tracked_control(
        "automatic_phase_switching",
        arguments=("enabled",),
        serial_argument="sn",
        require_dispatch_capability=_require_phase_control,
    )
    async def async_set_automatic_phase_switching(
        self, sn: str, *, enabled: bool
    ) -> None:
        """Request a setting change and leave confirmation to a fresh config read."""
        self._require_phase_control(sn)
        coord = self.coordinator
        acknowledge = coord.control_updates.capture_acknowledgement(
            "automatic_phase_switching", sn
        )
        try:
            response = await coord.client.set_automatic_phase_switching(
                sn, enabled=enabled
            )
        except (ChargerConfigUnavailable, aiohttp.ClientError, TimeoutError) as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="phase_switching_unavailable"
            ) from err
        if not phase_switch_accepted(response, enabled):
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="phase_switching_unavailable"
            )
        if coord.runtime_active and acknowledge():
            await coord.async_request_refresh()

    def default_charge_level_control_ready(self, serial: str) -> bool:
        if getattr(self.coordinator, "cached_reload", False) is not True:
            return True
        settings = self.resolve_cached_charger_config(
            (serial,), keys=(DEFAULT_CHARGE_LEVEL_SETTING,)
        ).get(serial, {})
        return DEFAULT_CHARGE_LEVEL_SETTING in settings

    def _require_default_charge_level_control(self, serial: str) -> None:
        if not self.default_charge_level_control_ready(serial):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="default_charge_level_unavailable",
            )

    def next_settings_expiry(self, now: float) -> float | None:
        """Return the next expiry of accepted charger settings, on the monotonic clock."""
        deadlines = [
            cached[4] + AUTH_SETTINGS_CACHE_TTL
            for cached in self.state._auth_settings_cache.values()
        ]
        deadlines.extend(
            cached[1] + CHARGER_CONFIG_CACHE_TTL
            for cached in self.state._charger_config_cache.values()
        )
        deadlines.extend(
            # Polling eligibility does not invalidate a confirmed switch reading.
            observed + CHARGER_CONFIG_CACHE_TTL
            for _, observed in self._phase_readbacks.values()
        )
        deadlines.extend(
            cached[2] + GREEN_BATTERY_CACHE_TTL
            for cached in self.state._green_battery_cache.values()
        )
        deadlines.extend(
            cached[1] + CHARGE_MODE_CACHE_TTL
            for cached in self.state._charge_mode_cache.values()
        )
        return min((deadline for deadline in deadlines if deadline > now), default=None)

    @tracked_control(
        "default_charge_level",
        arguments=("amps",),
        serial_argument="sn",
    )
    async def async_set_default_charge_level(
        self, sn: str, amps: int, *, native_slider: bool = False
    ) -> None:
        sn_str = str(sn)
        check = partial(
            (
                self._require_native_current
                if native_slider
                else self._require_default_charge_level_control
            ),
            sn_str,
        )
        check()
        try:
            with cached_evse_dispatch_scope(
                self.coordinator,
                sn_str,
                check,
                always_check=native_slider,
            ):
                response = await self.coordinator.client.set_default_charge_level(
                    sn_str, int(amps)
                )
        except ChargerConfigUnavailable as err:
            raise ServiceValidationError(
                "Default charge level settings are unavailable while the Enphase "
                "service is down.",
                translation_domain=DOMAIN,
                translation_key="default_charge_level_unavailable",
            ) from err

        accepted_amps = int(amps)
        data = response.get("data") if isinstance(response, dict) else None
        if isinstance(data, list):
            for item in data:
                if not isinstance(item, dict):
                    continue
                if item.get("key") != DEFAULT_CHARGE_LEVEL_SETTING:
                    continue
                raw_value = item.get("value")
                if raw_value is None:
                    raw_value = item.get("reqValue")
                coerced = self._coerce_charge_level(raw_value)
                if coerced is not None:
                    accepted_amps = coerced
                break
        runtime = getattr(self.coordinator, "control_updates", None)
        if runtime:
            runtime.set_requested(
                "default_charge_level", {"amps": accepted_amps}, sn_str
            )
        await self.coordinator.async_request_refresh()

    async def async_resolve_green_battery_settings(
        self, serials: Iterable[str]
    ) -> dict[str, tuple[bool | None, bool]]:
        results = self.resolve_cached_green_battery_settings(serials)
        pending = {
            sn: partial(self.async_get_green_battery_setting, sn)
            for sn in self.green_battery_lookup_candidates(serials)
        }
        if pending:
            coord = self.coordinator
            for sn, response in (
                await self._run_lookup_tasks("green_battery", pending)
            ).items():
                if isinstance(response, BaseException):
                    _LOGGER.debug(
                        "Green battery setting lookup failed for %s: %s",
                        redact_identifier(sn),
                        redact_text(
                            response,
                            site_ids=(coord.site_id,),
                            identifiers=(sn,),
                        ),
                    )
                    cached = self.state._green_battery_cache.get(sn)
                    if cached:
                        results[sn] = (cached[0], cached[1])
                    continue
                if response is None:
                    cached = self.state._green_battery_cache.get(sn)
                    if cached:
                        results[sn] = (cached[0], cached[1])
                    continue
                results[sn] = response
        return results

    async def async_resolve_auth_settings(
        self, serials: Iterable[str]
    ) -> dict[str, tuple[bool | None, bool | None, bool, bool]]:
        results = self.resolve_cached_auth_settings(serials)
        pending = {
            sn: partial(self.async_get_auth_settings, sn)
            for sn in self.auth_settings_lookup_candidates(serials)
        }
        if pending:
            for sn, response in (
                await self._run_lookup_tasks("app_authentication", pending)
            ).items():
                if isinstance(response, BaseException):
                    self._note_auth_failure(sn, response, operation="read")
                    response = None
                if response is None:
                    if recent := self._auth_observation(sn, time.monotonic()):
                        results[sn] = recent.values
                    else:
                        results.pop(sn, None)
                    continue
                results[sn] = response
        return results

    async def async_resolve_charger_config(
        self,
        serials: Iterable[str],
        *,
        keys: Iterable[str],
    ) -> dict[str, dict[str, object]]:
        coord = self.coordinator
        requested: list[str] = []
        seen: set[str] = set()
        for key in keys:
            try:
                key_text = str(key).strip()
            except Exception:
                continue
            if not key_text or key_text in seen:
                continue
            seen.add(key_text)
            requested.append(key_text)
        if not requested:
            return {}

        results = self.resolve_cached_charger_config(serials, keys=requested)
        pending = {
            sn: partial(self.async_get_charger_config, sn, keys=requested)
            for sn in self.charger_config_lookup_candidates(serials, keys=requested)
        }
        if pending:
            for sn, response in (
                await self._run_lookup_tasks(
                    "charger_config", pending, keys=frozenset(requested)
                )
            ).items():
                if isinstance(response, BaseException):
                    _LOGGER.debug(
                        "Charger config lookup failed for %s: %s",
                        redact_identifier(sn),
                        redact_text(
                            response,
                            site_ids=(coord.site_id,),
                            identifiers=(sn,),
                        ),
                    )
                    continue
                if response is not None:
                    results[sn] = response
        return results

    def resolve_cached_charge_modes(
        self,
        serials: Iterable[str],
        *,
        now: float | None = None,
    ) -> dict[str, ChargeModeResolution]:
        if now is None:
            now = time.monotonic()
        source = (
            "cache_backoff" if self.coordinator._scheduler_backoff_active() else "cache"
        )
        results: dict[str, ChargeModeResolution] = {}
        for sn in self._unique_serials(serials):
            cached = self.cached_charge_mode_preference(sn, now=now)
            if cached is not None:
                results[sn] = ChargeModeResolution(cached, source)
        return results

    def charge_mode_lookup_candidates(
        self,
        serials: Iterable[str],
        *,
        now: float | None = None,
    ) -> list[str]:
        if self.coordinator._scheduler_backoff_active():
            return []
        if now is None:
            now = time.monotonic()
        return [
            sn
            for sn in self._unique_serials(serials)
            if self.charge_mode_confirmation_active(sn)
            or self.cached_charge_mode_preference(sn, now=now) is None
        ]

    def resolve_cached_green_battery_settings(
        self,
        serials: Iterable[str],
        *,
        now: float | None = None,
    ) -> dict[str, tuple[bool | None, bool]]:
        if now is None:
            now = time.monotonic()
        results: dict[str, tuple[bool | None, bool]] = {}
        for sn in self._unique_serials(serials):
            cached = self.state._green_battery_cache.get(sn)
            if cached and (now - cached[2] < GREEN_BATTERY_CACHE_TTL):
                results[sn] = (cached[0], cached[1])
        return results

    def green_battery_lookup_candidates(
        self,
        serials: Iterable[str],
        *,
        now: float | None = None,
    ) -> list[str]:
        if self.coordinator._scheduler_backoff_active():
            return []
        if now is None:
            now = time.monotonic()
        return [
            sn
            for sn in self._unique_serials(serials)
            if self.control_pending("green_battery", sn)
            or sn not in self.resolve_cached_green_battery_settings((sn,), now=now)
        ]

    def _auth_observation(self, serial: str, now: float) -> RecentAuthSettings | None:
        cached = self.state._auth_settings_cache.get(serial)
        if cached is None or self.state._auth_read_failures.get(serial) == "invalid":
            return None
        app, rfid, app_supported, rfid_supported, observed_at = cached
        remaining = observed_at + 2 * AUTH_SETTINGS_CACHE_TTL - now
        if remaining <= 0:
            return None
        return RecentAuthSettings(
            AuthSettings(app, rfid, app_supported, rfid_supported), remaining
        )

    def _fresh_auth_settings(self, serial: str, now: float) -> AuthSettings | None:
        observation = self._auth_observation(serial, now)
        if (
            observation is None
            or serial in self.state._auth_read_failures
            or observation.remaining <= AUTH_SETTINGS_CACHE_TTL
        ):
            return None
        return observation.values

    def auth_control_expiry_delay(self, serial: str) -> float | None:
        """Cached reloads already schedule expiry for all charger controls."""
        if self.coordinator.cached_reload or not (
            self.app_auth_control_ready(serial) or self.rfid_auth_control_ready(serial)
        ):
            return None
        *_, observed_at = self.state._auth_settings_cache[serial]
        return max(0.0, observed_at + AUTH_SETTINGS_CACHE_TTL - time.monotonic())

    def auth_display_fallback(self, serial: str) -> AuthDisplayFallback | None:
        """Allow one extra cache interval for display only during endpoint backoff."""
        cached = self._auth_observation(serial, time.monotonic())
        if not cached or self.auth_read_available(serial):
            return None
        payload: dict[str, object] = {"readback_stale": True}
        apply_evse_settings_payload(payload, auth=cached.values)
        if payload["auth_required"] is None:
            return None
        return AuthDisplayFallback(payload, cached.remaining)

    def resolve_cached_auth_settings(
        self,
        serials: Iterable[str],
        *,
        now: float | None = None,
    ) -> dict[str, tuple[bool | None, bool | None, bool, bool]]:
        if now is None:
            now = time.monotonic()
        results: dict[str, tuple[bool | None, bool | None, bool, bool]] = {}
        for sn in self._unique_serials(serials):
            if cached := self._fresh_auth_settings(sn, now):
                results[sn] = cached
        return results

    def _auth_confirmation_pending(self, sn: str) -> bool:
        return self.control_pending("app_authentication", sn) or self.control_pending(
            "rfid_authentication", sn
        )

    def auth_settings_lookup_candidates(
        self,
        serials: Iterable[str],
        *,
        now: float | None = None,
    ) -> list[str]:
        if self.coordinator._auth_settings_backoff_active():
            return []
        if now is None:
            now = time.monotonic()
        return [
            sn
            for sn in self._unique_serials(serials)
            if self._auth_confirmation_pending(sn)
            or sn not in self.resolve_cached_auth_settings((sn,), now=now)
        ]

    def resolve_cached_charger_config(
        self,
        serials: Iterable[str],
        *,
        keys: Iterable[str],
        now: float | None = None,
    ) -> dict[str, dict[str, object]]:
        if now is None:
            now = time.monotonic()
        requested = tuple(keys)
        results: dict[str, dict[str, object]] = {}
        for sn in self._unique_serials(serials):
            fresh = self._fresh_charger_config(sn, now)
            if any(key in fresh for key in requested):
                visible = {
                    key: fresh[key]
                    for key in requested
                    if key in fresh and fresh[key] is not _MISSING_CHARGER_CONFIG_VALUE
                }
                if (
                    DEFAULT_CHARGE_LEVEL_SETTING in requested
                    and DEFAULT_CHARGE_LEVEL_SETTING not in fresh
                ):
                    visible[_DEFAULT_LEVEL_UNOBSERVED] = True
                results[sn] = visible
        return results

    def apply_power_observation(
        self,
        serial: str,
        payload: dict[str, object],
        previous_entry: dict[str, object] | None,
        *,
        has_live_charging_state: bool,
        lifetime: EvseLifetimeObservation | None,
        status_until: datetime | None = None,
    ) -> None:
        """Derive power from accepted telemetry and retain its original freshness."""
        previous = self.state._evse_power_snapshots.get(serial, {})
        previous_data = previous_entry or {}
        restored = EVSE_RESTORED_POWER_UNTIL in previous_data
        last_energy_ts = previous.get("derived_last_energy_ts")
        sample_ts = (
            lifetime.sampled_at.timestamp()
            if lifetime is not None and lifetime.sampled_at is not None
            else None
        )
        if sample_ts is None or (
            isinstance(last_energy_ts, (int, float)) and sample_ts <= last_energy_ts
        ):
            lifetime = None
        if restored and not has_live_charging_state and lifetime is None:
            snapshot = previous.copy()
        else:
            power_inputs = self.power_current_inputs(serial, payload)
            if lifetime is not None:
                power_inputs["sampled_at_ts"] = sample_ts
            elif "derived_last_lifetime_kwh" in previous:
                power_inputs["lifetime_kwh"] = previous["derived_last_lifetime_kwh"]
            snapshot = build_evse_power_snapshot(
                power_inputs, previous_entry, previous, self.coordinator.nominal_voltage
            )
        if lifetime is None and "derived_last_lifetime_kwh" in previous:
            # A fresh charging status can change power without sampling the meter.
            snapshot["derived_last_lifetime_kwh"] = previous[
                "derived_last_lifetime_kwh"
            ]
            snapshot["derived_last_energy_ts"] = last_energy_ts
        method = snapshot.get("derived_power_method")
        if (
            method == previous.get("derived_power_method")
            and snapshot.get("derived_last_energy_ts") == last_energy_ts
        ):
            if EVSE_POWER_VALID_UNTIL in previous:
                snapshot[EVSE_POWER_VALID_UNTIL] = previous[EVSE_POWER_VALID_UNTIL]
            if method == "lifetime_energy_window":
                for field in ("derived_sampled_at_utc", "derived_last_sample_ts"):
                    snapshot[field] = previous.get(field)
        live_idle = (
            method == "idle"
            and has_live_charging_state
            and payload.get("actual_charging") is False
        )
        live_lifetime = (
            lifetime is not None
            and method == "lifetime_energy_window"
            and snapshot.get("derived_last_lifetime_kwh")
            != previous.get("derived_last_lifetime_kwh")
        )
        if live_idle or live_lifetime:
            snapshot[EVSE_POWER_VALID_UNTIL] = (
                lifetime.expires_at
                if live_lifetime and lifetime is not None
                else status_until
            )
            if method == "idle":
                payload[EVSE_OBSERVED_IDLE] = True
            payload.pop(EVSE_RESTORED_POWER_UNTIL, None)
            payload[EVSE_LIVE_POWER] = evse_power_reading_key(snapshot)
        elif restored and method in ("idle", "lifetime_energy_window"):
            payload[EVSE_RESTORED_POWER_UNTIL] = previous_data[
                EVSE_RESTORED_POWER_UNTIL
            ]
            if method == "idle" and previous_data.get(EVSE_OBSERVED_IDLE) is True:
                payload[EVSE_OBSERVED_IDLE] = True
        else:
            payload.pop(EVSE_RESTORED_POWER_UNTIL, None)
        self.state._evse_power_snapshots[serial] = snapshot
        payload.update(snapshot)

    def restore_power_baseline(self, chargers: dict[str, dict[str, object]]) -> None:
        for serial, payload in chargers.items():
            if "derived_power_w" in payload:
                self.state._evse_power_snapshots[serial] = {
                    field: value
                    for field, value in payload.items()
                    if field.startswith("derived_")
                }

    def capture_config_cooldowns(self) -> tuple[tuple[str, float], ...]:
        now = time.monotonic()
        return tuple(
            (serial, deadline)
            for serial, deadline in self.state._charger_config_backoff_until.items()
            if deadline > now
        )

    def restore_config_cooldowns(
        self, cooldowns: tuple[tuple[str, float], ...]
    ) -> None:
        self.state._charger_config_backoff_until.update(cooldowns)

    def charger_config_lookup_candidates(
        self,
        serials: Iterable[str],
        *,
        keys: Iterable[str],
        now: float | None = None,
    ) -> list[str]:
        if now is None:
            now = time.monotonic()
        requested = tuple(keys)
        candidates: list[str] = []
        for sn in self._unique_serials(serials):
            if not self._charger_config_due(sn, requested, now):
                continue
            if self._charger_config_backoff_active(sn, now):
                continue
            candidates.append(sn)
        return candidates

    def resolve_charge_mode_pref(
        self, sn: str, *, row: Mapping[str, object] | None = None
    ) -> str | None:
        sn_str = str(sn)
        if row is None:
            try:
                row = (self.coordinator.data or {}).get(sn_str)
            except Exception:
                row = None
        data = row or {}
        raw_mode_pref = data.get("charge_mode_pref")
        raw_mode = data.get("charge_mode")
        candidates: list[str | None] = [
            str(raw_mode_pref) if raw_mode_pref is not None else None,
            str(raw_mode) if raw_mode is not None else None,
            self.schedule_type_charge_mode_preference(data.get("schedule_type")),
        ]
        cached = self.cached_charge_mode_preference(sn_str)
        if cached is not None:
            candidates.append(cached)
        battery_profile = self.battery_profile_charge_mode_preference(sn_str)
        if battery_profile is not None:
            candidates.append(battery_profile)
        for raw in candidates:
            value = self.normalize_charge_mode_preference(raw)
            if value is not None:
                return self.charge_mode_control_value(sn_str, value)
        return self.charge_mode_control_value(sn_str, None)

    def charge_mode_control_value(self, sn: str, fallback: str | None) -> str | None:
        """Resolve the confirmed mode for entities and write admission."""
        if (
            readback := self.latest_charge_mode_readback(sn, observed_only=True)
        ) is not None:
            return readback
        return current_control_value(
            self.coordinator, "charge_mode", "mode", fallback, sn
        )

    def record_charge_mode_status(
        self,
        sn: str,
        candidates: Iterable[object],
        received_at: datetime,
        *,
        sampled_at: datetime | None = None,
    ) -> bool:
        """Record a current charger preference or request scheduler verification."""
        if sampled_at is not None and sampled_at > received_at:
            sampled_at = None
        observed_at = sampled_at or received_at
        previous = self._charge_mode_status_readbacks.get(sn)
        scheduler_time = self._charge_mode_scheduler_received_at.get(sn)
        for candidate in candidates:
            if mode := self.normalize_charge_mode_preference(candidate):
                if sampled_at is None and previous is not None and mode == previous[0]:
                    return mode != self.latest_charge_mode_readback(
                        sn, observed_only=True
                    )
                if (previous is None or observed_at > previous[1]) and (
                    scheduler_time is None
                    or (sampled_at is not None and observed_at > scheduler_time)
                ):
                    self._charge_mode_status_readbacks[sn] = (mode, observed_at)
                    self.coordinator.control_updates.record_confirmed_values(
                        ("charge_mode", sn), {"mode": mode}
                    )
                    return False
                confirmed = self.latest_charge_mode_readback(sn, observed_only=True)
                return confirmed is not None and mode != confirmed
        return False

    def _newer_charge_mode_status(self, sn: str) -> tuple[str, datetime] | None:
        scheduler_time = self._charge_mode_scheduler_received_at.get(sn)
        status = self._charge_mode_status_readbacks.get(sn)
        if status is not None and (
            scheduler_time is None or status[1] > scheduler_time
        ):
            return status
        return None

    def _confirmed_scheduler_charge_mode(self, sn: str) -> str | None:
        cached = self.state._charge_mode_cache.get(sn)
        if cached is None or sn not in self._charge_mode_scheduler_received_at:
            return None
        # Retain a readback that was still valid when the request began, or was
        # acquired later. A new request does not renew an expired cache entry.
        update = self.coordinator.control_updates.updates.get(("charge_mode", sn))
        if update is not None and update.started - cached[1] < CHARGE_MODE_CACHE_TTL:
            return cached[0]
        return self.cached_charge_mode_preference(sn)

    def resolve_charge_mode_solar_choices(
        self, sn: str, data: Mapping[str, object]
    ) -> ChargeModeSolarChoices:
        """Determine visible scheduler choices without altering the cache."""
        client = self.coordinator.client
        advertised = getattr(client, "charge_mode_solar_modes", None)
        modes = advertised(sn) if callable(advertised) else None
        modes = modes if isinstance(modes, tuple) else None
        status = self._newer_charge_mode_status(sn)
        explicit: str | None
        observed_at: str | None
        if status is not None:
            explicit, status_observed_at = status
            observed_at = status_observed_at.isoformat()
        elif (explicit := self._confirmed_scheduler_charge_mode(sn)) is not None:
            observed_at = None
        else:
            explicit = _observed_charge_mode_preference(data)
            fetched_at = data.get("fetched_at_utc")
            observed_at = fetched_at if isinstance(fetched_at, str) else None
        if explicit not in ("SMART_CHARGING", "GREEN_CHARGING"):
            return ChargeModeSolarChoices(modes, modes)
        if modes is None:
            return ChargeModeSolarChoices(None, (explicit,))
        if (
            modes
            and explicit not in modes
            and client.charge_mode_observation_can_replace_solar_modes(
                sn, observed_at=observed_at
            )
        ):
            return ChargeModeSolarChoices(
                modes, (explicit,), replaces_advertised=True, observed_at=observed_at
            )
        return ChargeModeSolarChoices(modes, modes)

    def latest_charge_mode_readback(
        self,
        sn: str,
        *,
        row: Mapping[str, object] | None = None,
        observed_only: bool = False,
    ) -> str | None:
        """Choose between an explicit charger preference and fresh scheduler readback."""
        status = self._newer_charge_mode_status(sn)
        if status is not None:
            return status[0]
        if (scheduler := self._confirmed_scheduler_charge_mode(sn)) is not None:
            return scheduler
        if observed_only:
            return None
        return self.charge_mode_preference_fallback(sn, row=row)

    def charge_mode_preference_fallback(
        self, sn: str, *, row: Mapping[str, object] | None = None
    ) -> str | None:
        """Resolve the normalized row preference or a still-fresh cached value."""
        if row is None:
            try:
                row = (self.coordinator.data or {}).get(sn)
            except Exception:
                row = None
        row = row if isinstance(row, Mapping) else {}
        return (
            self.normalize_charge_mode_preference(row.get("charge_mode_pref"))
            or self.normalize_charge_mode_preference(row.get("charge_mode"))
            or self.cached_charge_mode_preference(sn)
        )

    def battery_profile_charge_mode_preference(self, sn: str) -> str | None:
        coord = self.coordinator
        sn_str = str(sn)
        configured_serials = self.normalize_serials(
            getattr(coord, "_configured_serials", ())
        )
        if configured_serials:
            if len(configured_serials) != 1 or sn_str not in configured_serials:
                return None
        else:
            serials = self.normalize_serials(getattr(coord, "serials", ()))
            if len(serials) != 1 or sn_str not in serials:
                return None
        last_success = getattr(
            coord, "_battery_profile_devices_last_success_mono", None
        )
        if last_success is None:
            return None
        try:
            age = time.monotonic() - float(last_success)
            if age < 0 or age >= STORM_GUARD_CACHE_TTL:
                return None
        except Exception:
            return None
        try:
            devices = getattr(coord, "_battery_profile_devices", None)
        except Exception:
            return None
        if not isinstance(devices, list) or len(devices) != 1:
            return None
        device = devices[0]
        if not isinstance(device, dict):
            return None
        return self.normalize_charge_mode_preference(device.get("chargeMode"))

    def cached_charge_mode_preference(
        self,
        sn: str,
        *,
        now: float | None = None,
    ) -> str | None:
        cache_entry = self.state._charge_mode_cache.get(str(sn))
        if not cache_entry:
            return None
        if now is None:
            now = time.monotonic()
        if now - cache_entry[1] >= CHARGE_MODE_CACHE_TTL:
            return None
        return self.normalize_charge_mode_preference(cache_entry[0])

    @staticmethod
    def schedule_type_charge_mode_preference(schedule_type: object) -> str | None:
        if schedule_type is None:
            return None
        try:
            normalized = str(schedule_type).strip().upper()
        except Exception:
            return None
        if not normalized:
            return None
        compact = normalized.replace("_", "").replace("-", "").replace(" ", "")
        if compact == "GREENCHARGING":
            return "GREEN_CHARGING"
        return None

    @staticmethod
    def normalize_charge_mode_preference(value: object) -> str | None:
        if value is None:
            return None
        try:
            normalized = str(value).strip().upper()
        except Exception:
            return None
        if not normalized:
            return None
        return CHARGE_MODE_PREFERENCE_MAP.get(normalized)

    def normalize_effective_charge_mode(self, value: object) -> str | None:
        if isinstance(value, int) and not isinstance(value, bool):
            return EFFECTIVE_CHARGE_MODE_INTEGER_MAP.get(value)
        preferred = self.normalize_charge_mode_preference(value)
        if preferred is not None:
            return preferred
        if value is None:
            return None
        try:
            normalized = str(value).strip().upper()
        except Exception:
            return None
        if not normalized:
            return None
        if normalized.isdecimal():
            try:
                return EFFECTIVE_CHARGE_MODE_INTEGER_MAP.get(int(normalized))
            except ValueError:
                return None
        if normalized in EFFECTIVE_CHARGE_MODE_VALUES:
            return normalized
        return None

    def charge_mode_start_preferences(self, sn: str) -> ChargeModeStartPreferences:
        mode = self.resolve_charge_mode_pref(sn)
        include_level: bool | None = None
        strict = False
        enforce_mode: str | None = None
        if mode == "MANUAL_CHARGING":
            include_level = True
        elif mode == "SCHEDULED_CHARGING":
            include_level = True
            enforce_mode = "SCHEDULED_CHARGING"
        elif mode in EVSE_AUTOMATIC_CURRENT_MODES:
            include_level = False
            strict = True
        return ChargeModeStartPreferences(
            mode=mode,
            include_level=include_level,
            strict=strict,
            enforce_mode=enforce_mode,
        )

    async def _ensure_unchanged_charge_mode(self, sn: str, target_mode: str) -> None:
        """Skip enforcement if the preference changed during the charging action."""
        observed = self.latest_charge_mode_readback(sn, observed_only=True)
        if observed in (None, target_mode):
            await self.coordinator._ensure_charge_mode(sn, target_mode)

    async def async_ensure_charge_mode(self, sn: str, target_mode: str) -> None:
        sn_str = str(sn)
        try:
            await self.async_set_charge_mode(sn_str, target_mode)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug(
                "Failed to enforce %s charge mode for charger %s: %s",
                target_mode,
                redact_identifier(sn_str),
                redact_text(
                    err,
                    site_ids=(self.coordinator.site_id,),
                    identifiers=(sn_str,),
                ),
            )
            return
