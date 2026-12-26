"""Coordinate Enphase cloud refreshes and expose normalized integration state.

The coordinator owns polling cadence, auth refresh, endpoint health, runtime
managers, and diagnostics state for one Home Assistant config entry. Entity
platforms should read normalized state from here instead of calling the cloud
client directly.
"""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
import inspect
import json
import logging
import random
import time
from dataclasses import dataclass, replace
from datetime import datetime, time as dt_time, timedelta
from datetime import timezone as _tz
from http import HTTPStatus
from numbers import Real
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Collection,
    Coroutine,
    Iterable,
    Mapping,
    TypeGuard,
    TypeVar,
    cast,
)
from zoneinfo import ZoneInfo

import aiohttp
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import State, HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ServiceValidationError,
)  # noqa: F401
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.aiohttp_client import (
    async_get_clientsession as async_get_clientsession,
)
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
    UpdateFailedUnreachable,
)
from homeassistant.util import dt as dt_util

from .cloud_incident import CloudIncident, stale_sources, transient_failure
from .cloud_retry import (
    ReadCooldown,
    is_transport_failure,
    retry_after_delay,
    site_read_delay,
    transient_backoff_delay,
)
from .evse_status_health import EvseStatusHealth, EvseStatusObservation

from .api import (
    AuthTokens,
    EnphaseLoginWallUnauthorized,
    EnphaseEVClient,
    InvalidPayloadError,
    OptionalEndpointUnavailable,
    Unauthorized,
    enlighten_optional_read_scope,
    runtime_read_scope,
    is_scheduler_unavailable_error,
)
from .auth_refresh_runtime import AuthRefreshRuntime, ManualAuthRefreshResult
from .serial_entity_metadata import charger_entity_serial_from_unique_id
from .startup_readiness import StartupReadiness
from .control_updates import (
    cached_evse_dispatch_scope,
    ControlUpdates,
    current_control_value,
    require_evse_control_status,
)
from .const import (
    DIRECTIONAL_BATTERY_ENERGY_FIELDS,
    EVSE_AMP_BOUND_FIELDS,
    EVSE_AMP_SUMMARY_VALID_UNTIL,
    EVSE_CHARGER_SETTINGS_PAYLOAD_FIELDS,
    EVSE_CHARGE_MODE_FALLBACK_SOURCES,
    EVSE_LAST_REPORT_FALLBACK,
    EVSE_LIVE_POWER,
    EVSE_OBSERVED_IDLE,
    EVSE_POWER_VALID_UNTIL,
    EVSE_RESTORED_POWER_UNTIL,
    EVSE_SUMMARY_READ_FIELDS,
    EVSE_STATUS_VALID_UNTIL,
    AUTH_BLOCKED_COOLDOWN_S,
    BATTERY_MIN_SOC_FALLBACK,
    CONF_ACCESS_TOKEN,
    CONF_AUTH_REFRESH_ATTEMPT_COUNT,
    CONF_AUTH_REFRESH_FAILURE_COUNT,
    CONF_AUTH_REFRESH_SUCCESS_COUNT,
    CONF_AUTH_BLOCK_REASON,
    CONF_AUTH_BLOCKED_UNTIL,
    CONF_AUTH_REFRESH_SUSPENDED_UNTIL,
    CONF_COOKIE,
    DEFAULT_CHARGE_LEVEL_SETTING,
    CONF_EAUTH,
    CONF_EMAIL,
    CONF_HEMS_AUTH_BACKOFF_UNTIL,
    CONF_HEMS_AUTH_FAILURE_COUNT,
    CONF_HEMS_AUTH_LAST_ENDPOINT,
    CONF_HEMS_AUTH_LAST_FAILURE_UTC,
    CONF_HEMS_AUTH_LAST_REASON,
    CONF_HEMS_AUTH_LAST_STATUS,
    CONF_HEMS_AUTH_LAST_SUCCESS_UTC,
    CONF_INCLUDE_INVERTERS,
    CONF_PASSWORD,
    CONF_REMEMBER_PASSWORD,
    CONF_SCAN_INTERVAL,
    CONF_SELECTED_TYPE_KEYS,
    CONF_SERIALS,
    CONF_SESSION_ID,
    CONF_SITE_ID,
    CONF_SITE_ONLY,
    CONF_SITE_NAME,
    CONF_TOKEN_EXPIRES_AT,
    DEFAULT_API_TIMEOUT,
    DEFAULT_DEGRADED_SERVICE_REPAIR_ISSUES,
    DEFAULT_DIRECTIONAL_BATTERY_ENERGY_ENABLED,
    DEFAULT_DIRECTIONAL_BATTERY_POWER_ENABLED,
    DEFAULT_FAST_POLL_INTERVAL,
    DEFAULT_GRID_PROFILE_CONTROLS_ENABLED,
    DEFAULT_PRICING_EDITS_ENABLED,
    DEFAULT_SCHEDULE_SYNC_ENABLED,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_SYSTEM_EVENT_REPAIR_ISSUES,
    DEFAULT_VPP_EVENTS_ENABLED,
    MAX_API_TIMEOUT,
    MAX_POLL_INTERVAL,
    MAX_SESSION_HISTORY_INTERVAL_MIN,
    MIN_API_TIMEOUT,
    MIN_FAST_POLL_INTERVAL,
    MIN_SLOW_POLL_INTERVAL,
    MIN_SESSION_HISTORY_INTERVAL_MIN,
    DRY_CONTACT_SETTINGS_STALE_AFTER_S,
    DOMAIN,
    GRID_CONTROL_CHECK_STALE_AFTER_S,
    GRID_MODE_STATUS_STALE_AFTER_S,
    GRID_OUTAGE_CONTEXT_STALE_AFTER_S,
    HEMS_AUTH_BACKOFF_STEPS_S,
    HEMS_AUTH_MANUAL_CLEAR_COOLDOWN_S,
    OPT_API_TIMEOUT,
    OPT_DEGRADED_SERVICE_REPAIR_ISSUES,
    OPT_DIRECTIONAL_BATTERY_ENERGY_ENABLED,
    OPT_DIRECTIONAL_BATTERY_POWER_ENABLED,
    OPT_FAST_POLL_INTERVAL,
    OPT_GRID_PROFILE_CONTROLS_ENABLED,
    OPT_NOMINAL_VOLTAGE,
    OPT_PRICING_EDITS_ENABLED,
    OPT_SCHEDULE_SYNC_ENABLED,
    OPT_SLOW_POLL_INTERVAL,
    OPT_SESSION_HISTORY_INTERVAL,
    OPT_SYSTEM_EVENT_REPAIR_ISSUES,
    OPT_VPP_EVENTS_ENABLED,
    PHASE_SWITCH_CONFIG_SETTING,
    SAVINGS_OPERATION_MODE_SUBTYPE,
    DEFAULT_SESSION_HISTORY_INTERVAL_MIN,
)
from .battery_runtime import BatteryRuntime
from .coordinator_diagnostics import (
    CoordinatorDiagnostics,
    affects_service_status,
    is_visible_endpoint_failure,
)
from .current_power_runtime import CurrentPowerRuntime, CurrentPowerSample
from .directional_battery_energy import (
    directional_battery_entities_loaded,
    directional_battery_store,
    has_directional_battery_entities,
)
from .directional_battery_power import (
    DIRECTIONAL_BATTERY_POWER_FIELDS,
    DirectionalBatteryPowerSnapshot,
)
from .discovery_snapshot import DiscoverySnapshotManager
from .device_types import (
    normalize_type_key,
    parse_type_identifier,
)
from .endpoint_policies import EndpointFamilyPolicy, build_endpoint_family_policies
from .energy import EnergyManager
from .evse_timeseries import EVSETimeseriesManager
from .evse_feature_flags_runtime import (
    EvseFeatureFlagsRuntime,
    EvseFeatureFlagsSnapshot,
)
from .evse_runtime import (
    AMP_RESTART_DELAY_S,
    FAST_TOGGLE_POLL_HOLD_S,
    SUSPENDED_EVSE_STATUS,
    ChargeModeResolution,
    ChargeModeStartPreferences,
    EvseRuntime,
    apply_evse_settings_payload,
    charger_connector_status,
    evse_power_is_actively_charging,
)
from .evse_power import (
    EVSE_ACTIVE_POWER_STATUSES,
    EVSE_INACTIVE_POWER_STATUSES,
    EvseLifetimeObservation,
    evse_power_reading_key,
)
from .export_limit_runtime import ExportLimitRuntime
from .grid_profile_runtime import (
    ACTIVATION_GRID_PROFILE_CATALOG_FAMILY,
    ACTIVATION_GRID_PROFILE_FAMILY,
    ACTIVATION_GRID_PROFILE_RECORD_FAMILY,
    GridProfileRuntime,
)
from .heatpump_runtime import HeatpumpRuntime
from .inventory_runtime import CoordinatorTopologySnapshot, InventoryRuntime
from .inventory_view import InventoryView
from .integration_snapshot import (
    CloudDiagnosticObservation,
    CoordinatorData,
    EnrichmentState,
    IntegrationSnapshot,
    freeze_charger_data,
    freeze_endpoint_health,
)
from .labels import (
    battery_grid_mode_label,
    battery_profile_label as translated_battery_profile_label,
)
from .log_redaction import (
    redact_site_id,
    redact_text,
    truncate_identifier,
)
from . import payload_debug
from .parsing_helpers import (
    coerce_optional_bool,
    coerce_optional_float,
    coerce_optional_text,
    parse_inverter_last_report,
)
from .runtime_helpers import (
    current_local_time,
    coerce_int as helper_coerce_int,
    coerce_optional_int as helper_coerce_optional_int,
    copy_diagnostics_value,
    evse_session_energy_uses_wh,
    normalize_poll_intervals,
    normalize_evse_session_energy,
    normalize_iso_date,
    redact_battery_payload,
    resolve_inverter_start_date,
    resolve_site_local_current_date,
    site_battery_device_available,
)
from .session_history import (
    MIN_SESSION_HISTORY_CACHE_TTL,
    SESSION_HISTORY_CACHE_DAY_RETENTION,
    SESSION_HISTORY_CONCURRENCY,
    SESSION_HISTORY_FAILURE_BACKOFF_S,
    SessionFetchCallback,
    SessionHistoryManager,
)
from .coordinator_refresh_metrics import record_refresh_performance_sample
from .request_metrics import RequestMetrics, request_metrics_scope
from .summary_fallback import CARRIED_METER, apply_outage_summary
from .summary import (
    SummaryStore,
    apply_summary_amp_bounds,
    apply_summary_read_fields,
    charger_sample_datetime,
    evse_amp_evidence_ready,
    evse_charging_level_observed,
    live_summary_value,
    preserve_summary_readings,
    read_deadline_active,
    summary_charger_rows,
)
from .scalar_helpers import (
    battery_charge_percent,
    coerce_device_serial,
    coerce_evse_bool,
    coerce_evse_int as _coerce_intish,
)
from . import system_dashboard_helpers as sd_helpers
from .system_events import SystemEventsRuntime
from .vpp_runtime import (
    VPP_ENROLLMENT_ENDPOINT_FAMILY,
    VPP_EVENTS_ENDPOINT_FAMILY,
    VppRuntime,
)
from .refresh_plan import (
    BoundRefreshCall,
    build_followup_plan,
    build_heatpump_followup_plan,
    build_post_session_followup_plan,
    build_site_only_followup_plan,
)
from .refresh_runner import RefreshRunner
from .reload_snapshot import ReloadCooldowns
from .tariff import TariffRuntime
from .service_validation import raise_translated_service_validation
from .cloud_metadata import CloudMetadataRuntime
from .feature_snapshot import capture_feature_snapshot
from .runtime_data import EnphaseRuntimeData
from .scalar_helpers import (
    charger_last_report,
    charger_status_reported_at,
    coerce_binary_bool,
    coerce_snapshot_bool,
    first_mapping_or_empty as _first_mapping_or_empty,
    mapping_or_empty as _mapping_or_empty,
    snapshot_compatible_value,
    sum_optional_values,
)
from .state_models import (
    BatteryControlCapability,
    BatteryState,
    BatteryStorageDiscoverySnapshot,
    DiscoveryState,
    EndpointFamilyHealth,
    AIGridControl,
    HeatpumpState,
    InventoryState,
    RefreshHealthState,
    install_state_descriptors,
)
from .voltage import (
    coerce_nominal_voltage,
    preferred_operating_voltage,
    resolve_nominal_voltage_for_hass,
)

if TYPE_CHECKING:
    from .inverter_power import InverterPower
    from .live_status import LiveStatusRuntime
    from .reload_snapshot import ReloadSnapshot
    from .runtime_data import EnphaseConfigEntry

_LOGGER = logging.getLogger(__name__)
_CallbackT = TypeVar("_CallbackT", bound=Callable[..., object])
_HEATPUMP_HEMS_AUTH_ENDPOINTS = frozenset(
    {
        "hems_devices",
        "hems_support_preflight",
        "show_livestream",
        "heat_pump_events",
        "iq_er_events",
        "hems_heatpump_state",
        "hems_energy_consumption",
    }
)


def _typed_callback(func: _CallbackT) -> _CallbackT:
    """Apply Home Assistant's callback marker without losing callable typing."""

    return cast(_CallbackT, callback(func))


# Session history can arrive after real-time charging state changes. These
# windows keep recent context available without letting old sessions override
# live charger telemetry.
SESSION_HISTORY_ACTIVE_SOFT_TTL_S = 120.0
SESSION_HISTORY_RECENT_STOP_SOFT_TTL_S = 300.0
SESSION_HISTORY_IDLE_HARD_TTL_GRACE_S = 300.0
SESSION_HISTORY_RECENT_STOP_WINDOW_S = 600.0
GRID_PROFILE_METADATA_REFRESH_DEADLINE_S = 15.0
ENDPOINT_FAILURE_HISTORY_LIMIT = 20
RUNTIME_CLEANUP_TIMEOUT_S = 10.0
EVSE_EMPTY_STATUS_CONFIRMATIONS = 3
BATTERY_GRID_MODE_PERMISSIONS = {
    "importexport": (True, True),
    "importonly": (True, False),
    "exportonly": (False, True),
}
BATTERY_STATUS_SEVERITY = {
    "normal": 0,
    "unknown": 1,
    "warning": 2,
    "error": 3,
}

_OBSERVED_POWER_CONNECTOR_STATUSES = (
    EVSE_ACTIVE_POWER_STATUSES
    | EVSE_INACTIVE_POWER_STATUSES
    | {"AVAILABLE", "PREPARING", "FAULTED", "UNAVAILABLE", "DISCONNECTED", "IDLE"}
)
ACTIVE_CONNECTOR_STATUSES = {"CHARGING", "FINISHING", "SUSPENDED"}
ACTIVE_SUSPENDED_PREFIXES = ("SUSPENDED_EV",)
_SERVICE_VALIDATION_ERROR_COMPAT = ServiceValidationError

COORDINATOR_RUNTIME_CLASSES: dict[str, type] = {
    "current_power_runtime": CurrentPowerRuntime,
    "auth_refresh_runtime": AuthRefreshRuntime,
    "evse_feature_flags_runtime": EvseFeatureFlagsRuntime,
    "grid_profile_runtime": GridProfileRuntime,
    "export_limit_runtime": ExportLimitRuntime,
    "tariff_runtime": TariffRuntime,
    "system_events_runtime": SystemEventsRuntime,
    "vpp_runtime": VppRuntime,
}


def _coerce_epoch_seconds(value: object) -> int | None:
    try:
        timestamp = int(str(value))
    except Exception:
        return None
    if timestamp > 10**12:
        timestamp = timestamp // 1000
    return int(timestamp)


def _coerce_nonnegative_counter(value: object) -> int:
    """Return a persisted counter value or zero for invalid input."""

    try:
        return max(0, int(str(value)))
    except (TypeError, ValueError):
        return 0


def _extract_error_description(raw: str | None) -> str | None:
    """Best-effort extraction of a descriptive message from error payloads."""

    if not raw:
        return None
    text = str(raw).strip()

    def _search(obj: object) -> str | None:
        if isinstance(obj, dict):
            for key in (
                "description",
                "code_description",
                "codeDescription",
                "displayMessage",
                "message",
                "detail",
                "error_description",
                "errorDescription",
                "errorMessage",
            ):
                val = obj.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
            for key in ("error", "details", "data"):
                nested = obj.get(key)
                result = _search(nested)
                if result:
                    return result
        elif isinstance(obj, list):
            for item in obj:
                result = _search(item)
                if result:
                    return result
        elif isinstance(obj, str) and obj.strip():
            return obj.strip()
        return None

    candidates = [text]
    trimmed = text.strip("\"'")
    if trimmed != text:
        candidates.append(trimmed)
    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except Exception:
            continue
        description = _search(cast(object, parsed))
        if description:
            return str(description)
    return None


_coerce_optional_boolish = coerce_optional_bool


def _configured_site_only(
    data: Mapping[str, Any], entry: EnphaseConfigEntry | None
) -> bool:
    value = data.get(CONF_SITE_ONLY)
    if value is None and entry is not None:
        value = entry.options.get(CONF_SITE_ONLY)
    return bool(value)


def _coerce_floatish(value: object, *, precision: int | None = None) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        parsed = float(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            parsed = float(text)
        except Exception:
            return None
    else:
        return None
    if precision is not None:
        try:
            return round(parsed, precision)
        except Exception:
            return parsed
    return parsed


def _coerce_textish(value: object) -> str | None:
    if value is None:
        return None
    try:
        text = str(value).strip()
    except Exception:
        return None
    return text or None


def _coerce_int_list(value: object) -> list[int] | None:
    if not isinstance(value, list):
        return None
    parsed: list[int] = []
    for item in value:
        coerced = _coerce_intish(item)
        if coerced is not None:
            parsed.append(coerced)
    return parsed or None


def _power_as_float(raw: object) -> float | None:
    try:
        return float(str(raw))
    except (TypeError, ValueError):
        return None


@dataclass(slots=True)
class ChargerState:
    sn: str
    name: str | None
    connected: bool
    plugged: bool
    charging: bool
    faulted: bool
    connector_status: str | None
    session_kwh: float | None
    session_start: int | None


@dataclass(slots=True)
class RefreshPipelineContext:
    """Mutable state shared by one coordinator refresh pipeline."""

    started_mono: float
    refresh_started_utc: datetime
    phase_timings: dict[str, float]
    fallback_data: dict[str, dict[str, object]]
    first_refresh: bool
    minimal_setup_refresh: bool = False
    cached_reload_retry: bool = False
    cold_evse_recovery: bool = False
    first_refresh_followups_task: asyncio.Task[None] | None = None
    auth_refresh_rejected_count_at_start: int = 0
    status_used_stale: bool = False
    status_stale_network_failure: bool = False
    status_stale_dns_failure: bool = False
    fast_poll: bool = False
    request_metrics: RequestMetrics | None = None
    performance_recorded: bool = False


class EnphaseCoordinator(
    DataUpdateCoordinator[dict[str, dict[str, object]]]  # type: ignore[misc, unused-ignore]
):
    data: dict[str, dict[str, object]]
    update_interval: timedelta | None
    last_update_success: bool
    last_exception: Exception | None
    last_failure_description: str | None
    _phase_timings: dict[str, float]
    _warmup_task: asyncio.Task[None] | None
    _grid_profile_metadata_task: asyncio.Task[None] | None
    _grid_profile_metadata_refresh_lock: asyncio.Lock
    _entry_background_tasks: set[asyncio.Future[Any]]
    _auto_resume_tasks: dict[str, asyncio.Future[None]]
    _battery_profile_recovery_restore_task: asyncio.Task[None] | None
    _streaming_stop_task: asyncio.Task[None] | None
    _auth_refresh_task: asyncio.Task[bool] | None
    _auth_refresh_rejected_until: float | None
    _email: str | None
    _stored_password: str | None
    _gateway_inventory_summary_source: object
    _microinverter_inventory_summary_source: object
    _heatpump_inventory_summary_source: object
    _heatpump_type_summaries_source: object
    _status_payload_cache: dict[str, object] | None
    _has_successful_refresh: bool
    _backoff_cancel: Callable[[], None] | None
    _auth_settings_failures: int
    _auth_settings_available: bool | None
    _endpoint_family_health: dict[str, EndpointFamilyHealth]
    _session_history_cache_ttl_value: float | None
    _last_error: str | None
    _backoff_until: float | None
    _status_charger_data_serials: list[str] | None
    _empty_status_charger_data_count: int
    last_success_utc: datetime | None
    last_failure_utc: datetime | None
    last_failure_status: int | None
    last_failure_response: str | None
    last_failure_source: str | None
    last_failure_endpoint: str | None
    payload_failure_kind: str | None
    payload_using_stale: bool
    _hems_auth_manual_clear_until: float | None
    _scheduler_last_error: str | None
    _scheduler_last_failure_utc: datetime | None
    _scheduler_backoff_until: float | None
    _scheduler_backoff_ends_utc: datetime | None
    _auth_settings_last_error: str | None
    _auth_settings_last_failure_utc: datetime | None
    _auth_settings_backoff_until: float | None
    _auth_settings_backoff_ends_utc: datetime | None
    backoff_ends_utc: datetime | None
    _storm_guard_state: str | None
    _storm_evse_enabled: bool | None
    _storm_alert_active: bool | None

    @property
    def integration_snapshot(self) -> IntegrationSnapshot | None:
        """Return the latest captured aggregate observation."""

        return self._integration_snapshot

    @property
    def evse_status_health(self) -> EvseStatusHealth:
        """Return endpoint-local status health, including for lightweight hosts."""
        health = self.__dict__.get("_evse_status_health")
        if health is None:
            health = EvseStatusHealth(self)
            self.__dict__["_evse_status_health"] = health
        return cast(EvseStatusHealth, health)

    @property
    def evse_status_available(self) -> bool:
        health = self.__dict__.get("_evse_status_health")
        return health is None or bool(health.available)

    @property
    def evse_read_status_available(self) -> bool:
        return self.evse_runtime.evse_read_status_available

    def evse_summary_read_available(self, serial: str, field: str) -> bool:
        return self.evse_runtime.evse_summary_read_available(serial, field)

    def evse_core_read_status_available_for(self, serial: str) -> bool:
        return self.evse_runtime.evse_core_read_status_available_for(serial)

    def evse_read_attribute_available(
        self, serial: str, summary_field: str | None = None
    ) -> bool:
        return self.evse_runtime.evse_read_attribute_available(serial, summary_field)

    def evse_power_read_status_available(self, serial: str) -> bool:
        return self.evse_runtime.evse_power_read_status_available(serial)

    @property
    def evse_control_status_available(self) -> bool:
        return self.evse_runtime.evse_control_status_available

    def evse_control_status_available_for(self, serial: str) -> bool:
        return self.evse_runtime.evse_control_status_available_for(serial)

    def evse_stop_status_available_for(self, serial: str) -> bool:
        return self.evse_runtime.evse_stop_status_available_for(serial)

    @property
    def reload_read_deadline(self) -> datetime | None:
        return self.evse_runtime.reload_read_deadline

    @property
    def reload_core_refresh_pending(self) -> bool:
        return self._reload_core_pending

    def has_authoritative_evse_status(self) -> bool:
        """Report whether status can reconcile cached charger inventory."""
        return bool(getattr(self, "_status_charger_data_authoritative", False))

    def begin_cached_reload(self, expires: datetime | None) -> None:
        """Restore read availability separately from live control readiness."""
        self.cached_reload = self._reload_core_pending = True
        self.battery_runtime.restore_storage_identities(
            frozenset(self.iter_battery_serials())
        )
        self.evse_runtime.begin_reload_readings(
            self._evse_status_refresh_enabled(), expires
        )

    def restore_cached_evse_power(self, chargers: dict[str, dict[str, object]]) -> None:
        """Restore the calculation baseline and original sample deadlines."""
        self.evse_runtime.restore_power_baseline(chargers)
        self.evse_runtime.schedule_charger_read_expiry(chargers)

    cached_reload = False
    _reload_core_pending = False
    _cold_start_core_pending = False
    _startup_power_task: asyncio.Task[None] | None
    _warmup_last_error: str | None
    startup_readiness: StartupReadiness | None = None

    @property
    def cloud_next_retry_utc(self) -> datetime | None:
        """Expose the global or endpoint-local retry without gating site reads."""
        if self.backoff_ends_utc is not None:
            return self.backoff_ends_utc
        health = self.__dict__.get("_evse_status_health")
        return (
            health.next_retry_utc
            if health is not None and health.cooldown_active
            else None
        )

    @property
    def current_power_snapshot(self) -> CurrentPowerSample:
        """Return the current-power runtime's immutable snapshot."""

        return cast(CurrentPowerSample, self.current_power_runtime.snapshot)

    @property
    def live_status_runtime(self) -> LiveStatusRuntime | None:
        """Return the Live Status runtime after the entry attaches it."""
        runtime = getattr(self.config_entry, "runtime_data", None)
        return runtime.live_status if isinstance(runtime, EnphaseRuntimeData) else None

    @property
    def mqtt_power_readings_available(self) -> bool:
        """Return whether scheduled MQTT is enabled and has a display frame."""
        live_status = self.live_status_runtime
        return (
            live_status is not None
            and live_status.sampling_enabled
            and live_status.snapshot is not None
        )

    @property
    def directional_battery_power_snapshot(
        self,
    ) -> DirectionalBatteryPowerSnapshot | None:
        """Return the published directional battery readings for this site."""
        power = self.energy.directional_battery_power
        return power.snapshot if power is not None else None

    @property
    def evse_feature_flags_snapshot(self) -> EvseFeatureFlagsSnapshot:
        """Return the EVSE feature-flag runtime's immutable snapshot."""

        return cast(EvseFeatureFlagsSnapshot, self.evse_feature_flags_runtime.snapshot)

    def _current_power_value(self, field: str) -> object:
        runtime = self.__dict__.get("current_power_runtime")
        if isinstance(runtime, CurrentPowerRuntime):
            return getattr(runtime.snapshot, field)
        return self.__dict__.get(f"_legacy_current_power_{field}")

    def _set_current_power_value(self, field: str, value: object) -> None:
        runtime = self.__dict__.get("current_power_runtime")
        if isinstance(runtime, CurrentPowerRuntime):
            runtime.replace_snapshot(**{field: value})
            return
        self.__dict__[f"_legacy_current_power_{field}"] = value

    @property
    def _current_power_consumption_w(self) -> float | None:
        return cast(float | None, self._current_power_value("w"))

    @_current_power_consumption_w.setter
    def _current_power_consumption_w(self, value: float | None) -> None:
        self._set_current_power_value("w", value)

    @property
    def _current_power_consumption_sample_utc(self) -> datetime | None:
        return cast(datetime | None, self._current_power_value("sample_utc"))

    @_current_power_consumption_sample_utc.setter
    def _current_power_consumption_sample_utc(self, value: datetime | None) -> None:
        self._set_current_power_value("sample_utc", value)

    @property
    def _current_power_consumption_reported_units(self) -> str | None:
        return cast(str | None, self._current_power_value("reported_units"))

    @_current_power_consumption_reported_units.setter
    def _current_power_consumption_reported_units(self, value: str | None) -> None:
        self._set_current_power_value("reported_units", value)

    @property
    def _current_power_consumption_reported_precision(self) -> int | None:
        return cast(int | None, self._current_power_value("reported_precision"))

    @_current_power_consumption_reported_precision.setter
    def _current_power_consumption_reported_precision(self, value: int | None) -> None:
        self._set_current_power_value("reported_precision", value)

    @property
    def _current_power_consumption_source(self) -> str | None:
        return cast(str | None, self._current_power_value("source"))

    @_current_power_consumption_source.setter
    def _current_power_consumption_source(self, value: str | None) -> None:
        self._set_current_power_value("source", value)

    def _feature_flags_runtime(self) -> EvseFeatureFlagsRuntime | None:
        runtime = self.__dict__.get("evse_feature_flags_runtime")
        return runtime if isinstance(runtime, EvseFeatureFlagsRuntime) else None

    @property
    def _evse_feature_flags_cache_until(self) -> float | None:
        runtime = self._feature_flags_runtime()
        if runtime is not None:
            return runtime.cache_until_mono
        return cast(
            float | None,
            self.__dict__.get("_legacy_evse_feature_flags_cache_until"),
        )

    @_evse_feature_flags_cache_until.setter
    def _evse_feature_flags_cache_until(self, value: float | None) -> None:
        runtime = self._feature_flags_runtime()
        if runtime is not None:
            runtime.cache_until_mono = value
            return
        self.__dict__["_legacy_evse_feature_flags_cache_until"] = value

    @property
    def _evse_feature_flags_payload(self) -> dict[str, object] | None:
        runtime = self._feature_flags_runtime()
        if runtime is not None:
            payload = runtime.snapshot.payload
            return dict(payload) if payload is not None else None
        return cast(
            dict[str, object] | None,
            self.__dict__.get("_legacy_evse_feature_flags_payload"),
        )

    @_evse_feature_flags_payload.setter
    def _evse_feature_flags_payload(self, value: dict[str, object] | None) -> None:
        runtime = self._feature_flags_runtime()
        if runtime is not None:
            runtime.replace_payload(value)
            return
        self.__dict__["_legacy_evse_feature_flags_payload"] = value

    @property
    def _evse_site_feature_flags(self) -> dict[str, object]:
        runtime = self._feature_flags_runtime()
        if runtime is not None:
            return dict(runtime.snapshot.site_feature_flags)
        value = self.__dict__.get("_legacy_evse_site_feature_flags", {})
        return value if isinstance(value, dict) else {}

    @_evse_site_feature_flags.setter
    def _evse_site_feature_flags(self, value: dict[str, object]) -> None:
        runtime = self._feature_flags_runtime()
        if runtime is not None:
            runtime.replace_site_feature_flags(value)
            return
        self.__dict__["_legacy_evse_site_feature_flags"] = value

    @property
    def _evse_feature_flags_by_serial(self) -> dict[str, object]:
        runtime = self._feature_flags_runtime()
        if runtime is not None:
            snapshot = runtime.snapshot
            return {
                str(key): dict(value)
                for key, value in snapshot.charger_feature_flags_by_serial.items()
            }
        value = self.__dict__.get("_legacy_evse_feature_flags_by_serial", {})
        return value if isinstance(value, dict) else {}

    @_evse_feature_flags_by_serial.setter
    def _evse_feature_flags_by_serial(self, value: dict[str, object]) -> None:
        runtime = self._feature_flags_runtime()
        if runtime is not None:
            runtime.replace_charger_feature_flags(value)
            return
        self.__dict__["_legacy_evse_feature_flags_by_serial"] = value

    def __init__(
        self,
        hass: HomeAssistant,
        config: Mapping[str, Any],
        config_entry: EnphaseConfigEntry | None = None,
        *,
        cookie_header_session: aiohttp.ClientSession | None = None,
        session: aiohttp.ClientSession | None = None,
        guarded_read_session: aiohttp.ClientSession | None = None,
    ) -> None:
        self.hass = hass
        self._integration_snapshot: IntegrationSnapshot | None = None
        self._last_listener_snapshot: IntegrationSnapshot | None = None
        self._already_dispatched_core_result: CoordinatorData | None = None
        self._publication_revision = 0
        self._runtime_publication_revisions: dict[str, int] = {}
        self.config_entry = config_entry
        self._pricing_edits_enabled = bool(
            config_entry is None
            or config_entry.options.get(
                OPT_PRICING_EDITS_ENABLED, DEFAULT_PRICING_EDITS_ENABLED
            )
        )
        self.site_id = str(config[CONF_SITE_ID])
        raw_serials = config.get(CONF_SERIALS) or []
        self.serials: set[str] = set()
        self._serial_order: list[str] = []
        if isinstance(raw_serials, (list, tuple, set)):
            normalized_serials: list[str] = []
            for sn in raw_serials:
                if sn is None:
                    continue
                try:
                    normalized = str(sn).strip()
                except Exception:
                    continue
                if not normalized:
                    continue
                normalized_serials.append(normalized)
            self.serials.update(normalized_serials)
            self._serial_order.extend(list(dict.fromkeys(normalized_serials)))
        else:
            try:
                normalized = str(raw_serials).strip()
            except Exception:
                normalized = ""
            if normalized:
                self.serials = {normalized}
                self._serial_order.append(normalized)
        self._configured_serials: set[str] = set(self.serials)
        self.site_only = _configured_site_only(config, config_entry)
        self.include_inverters = bool(config.get(CONF_INCLUDE_INVERTERS, True))
        raw_selected_type_keys = config.get(CONF_SELECTED_TYPE_KEYS, None)
        self._selected_type_keys: set[str] | None = None
        if raw_selected_type_keys is not None:
            if isinstance(raw_selected_type_keys, (list, tuple, set)):
                iterable = raw_selected_type_keys
                selected_keys: set[str] = set()
                for key in iterable:
                    selected_normalized = normalize_type_key(key)
                    if selected_normalized:
                        selected_keys.add(selected_normalized)
                self._selected_type_keys = selected_keys
            elif isinstance(raw_selected_type_keys, str):
                iterable = [raw_selected_type_keys]
                selected_keys = set()
                for key in iterable:
                    selected_normalized = normalize_type_key(key)
                    if selected_normalized:
                        selected_keys.add(selected_normalized)
                self._selected_type_keys = selected_keys

        self.site_name = config.get(CONF_SITE_NAME)
        self._email = config.get(CONF_EMAIL)
        self._remember_password = bool(config.get(CONF_REMEMBER_PASSWORD))
        self._stored_password = config.get(CONF_PASSWORD)
        cookie = config.get(CONF_COOKIE, "") or ""
        access_token = config.get(CONF_EAUTH) or config.get(CONF_ACCESS_TOKEN)
        self._tokens = AuthTokens(
            cookie=cookie,
            session_id=config.get(CONF_SESSION_ID),
            access_token=access_token,
            token_expires_at=config.get(CONF_TOKEN_EXPIRES_AT),
        )
        auth_refresh_suspended_until = self._coerce_utc_datetime(
            config.get(CONF_AUTH_REFRESH_SUSPENDED_UNTIL)
        )
        auth_blocked_until = self._coerce_utc_datetime(
            config.get(CONF_AUTH_BLOCKED_UNTIL)
        )
        raw_auth_block_reason = config.get(CONF_AUTH_BLOCK_REASON)
        auth_block_reason = (
            str(raw_auth_block_reason).strip() if raw_auth_block_reason else None
        )
        hems_auth_backoff_until = self._coerce_utc_datetime(
            config.get(CONF_HEMS_AUTH_BACKOFF_UNTIL)
        )
        hems_auth_last_failure_utc = self._coerce_utc_datetime(
            config.get(CONF_HEMS_AUTH_LAST_FAILURE_UTC)
        )
        hems_auth_last_success_utc = self._coerce_utc_datetime(
            config.get(CONF_HEMS_AUTH_LAST_SUCCESS_UTC)
        )
        raw_hems_auth_failure_count = config.get(CONF_HEMS_AUTH_FAILURE_COUNT, 0)
        try:
            hems_auth_failure_count = max(0, int(raw_hems_auth_failure_count or 0))
        except (TypeError, ValueError):
            hems_auth_failure_count = 0
        raw_hems_auth_last_status = config.get(CONF_HEMS_AUTH_LAST_STATUS)
        try:
            hems_auth_last_status = (
                int(raw_hems_auth_last_status)
                if raw_hems_auth_last_status not in (None, "")
                else None
            )
        except (TypeError, ValueError):
            hems_auth_last_status = None
        raw_hems_auth_last_endpoint = config.get(CONF_HEMS_AUTH_LAST_ENDPOINT)
        raw_hems_auth_last_reason = config.get(CONF_HEMS_AUTH_LAST_REASON)
        timeout = DEFAULT_API_TIMEOUT
        if config_entry:
            timeout = helper_coerce_int(
                config_entry.options.get(OPT_API_TIMEOUT, DEFAULT_API_TIMEOUT),
                default=DEFAULT_API_TIMEOUT,
            )
        timeout = min(MAX_API_TIMEOUT, max(MIN_API_TIMEOUT, timeout))
        self._runtime_stopped = False
        self._entry_background_tasks = set()
        self._inverter_poll_task: asyncio.Task[None] | None = None
        self._inverter_poll_requested = False
        self.client = EnphaseEVClient(
            async_get_clientsession(hass) if session is None else session,
            self.site_id,
            self._tokens.access_token,
            self._tokens.cookie,
            timeout=timeout,
            cookie_header_session=cookie_header_session,
            guarded_read_session=guarded_read_session,
        )
        set_reauth_cb = getattr(self.client, "set_reauth_callback", None)
        if callable(set_reauth_cb):
            result = set_reauth_cb(self._handle_client_unauthorized)
            if inspect.isawaitable(result):
                callback_coro = cast(Coroutine[Any, Any, object], result)
                try:
                    task = self.hass.async_create_task(
                        callback_coro, name=f"{DOMAIN}_set_reauth_callback"
                    )
                except TypeError:
                    task = self.hass.async_create_task(callback_coro)
                self.track_entry_background_task(task)
        from .schedule_sync import ScheduleSync

        self.schedule_sync = ScheduleSync(hass, self, config_entry)
        object.__setattr__(
            self,
            "discovery_state",
            DiscoveryState(
                _topology_snapshot_cache=CoordinatorTopologySnapshot(
                    charger_serials=(),
                    battery_serials=frozenset(),
                    inverter_serials=(),
                    active_type_keys=(),
                    gateway_iq_router_keys=(),
                )
            ),
        )
        object.__setattr__(self, "refresh_state", RefreshHealthState())
        self.auth_refresh_runtime = AuthRefreshRuntime(self)
        self._auth_refresh_attempt_count = _coerce_nonnegative_counter(
            config.get(CONF_AUTH_REFRESH_ATTEMPT_COUNT, 0)
        )
        self._auth_refresh_success_count = _coerce_nonnegative_counter(
            config.get(CONF_AUTH_REFRESH_SUCCESS_COUNT, 0)
        )
        self._auth_refresh_failure_count = _coerce_nonnegative_counter(
            config.get(CONF_AUTH_REFRESH_FAILURE_COUNT, 0)
        )
        object.__setattr__(self, "inventory_state", InventoryState())
        object.__setattr__(self, "heatpump_state", HeatpumpState())
        self.evse_runtime = EvseRuntime(self)
        # Compatibility alias; the EVSE runtime owns the mutable caches.
        object.__setattr__(self, "evse_state", self.evse_runtime.state)
        self.battery_runtime = BatteryRuntime(
            self,
            state=BatteryState(
                _battery_profile_write_lock=asyncio.Lock(),
                _battery_settings_write_lock=asyncio.Lock(),
            ),
        )
        object.__setattr__(self, "battery_state", self.battery_runtime.battery_state)
        self._refresh_lock = asyncio.Lock()
        self._grid_profile_metadata_task = None
        self._grid_profile_metadata_refresh_lock = asyncio.Lock()
        self._auto_resume_tasks = {}
        self._auth_refresh_suspended_until_utc = auth_refresh_suspended_until
        self._auth_blocked_until_utc = auth_blocked_until
        self._auth_block_reason = auth_block_reason
        self._hems_auth_failure_count = hems_auth_failure_count
        self._hems_auth_last_failure_utc = hems_auth_last_failure_utc
        self._hems_auth_last_success_utc = hems_auth_last_success_utc
        self._hems_auth_last_endpoint = (
            str(raw_hems_auth_last_endpoint).strip()
            if raw_hems_auth_last_endpoint
            else None
        )
        self._hems_auth_last_status = hems_auth_last_status
        self._hems_auth_last_reason = (
            str(raw_hems_auth_last_reason).strip()
            if raw_hems_auth_last_reason
            else None
        )
        self._hems_auth_backoff_ends_utc = hems_auth_backoff_until
        self._hems_auth_backoff_until = None
        if isinstance(hems_auth_backoff_until, datetime):
            remaining = (hems_auth_backoff_until - dt_util.utcnow()).total_seconds()
            if remaining > 0:
                self._hems_auth_backoff_until = time.monotonic() + remaining
        # Nominal voltage for estimated power when API omits voltage; user-configurable
        self._nominal_v = resolve_nominal_voltage_for_hass(hass)
        if config_entry is not None:
            configured_nominal = coerce_nominal_voltage(
                config_entry.options.get(OPT_NOMINAL_VOLTAGE)
            )
            if configured_nominal is not None:
                self._nominal_v = configured_nominal
        # Options: allow dynamic fast/slow polling
        interval = helper_coerce_int(
            config.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
            default=DEFAULT_SCAN_INTERVAL,
        )
        interval = min(MAX_POLL_INTERVAL, max(MIN_SLOW_POLL_INTERVAL, interval))
        if config_entry is not None:
            fast_opt = config_entry.options.get(OPT_FAST_POLL_INTERVAL)
            fast_interval = max(
                MIN_FAST_POLL_INTERVAL,
                helper_coerce_int(fast_opt, default=DEFAULT_FAST_POLL_INTERVAL),
            )
            slow_opt = config_entry.options.get(OPT_SLOW_POLL_INTERVAL)
            if slow_opt is not None:
                _fast, interval = normalize_poll_intervals(
                    fast_interval,
                    slow_opt,
                    fast_default=fast_interval,
                    slow_default=interval,
                )
            elif fast_opt is not None:
                interval = max(interval, fast_interval)
        self._configured_slow_poll_interval = interval
        self.summary = SummaryStore(
            lambda: self.client,
            site_id_getter=lambda: self.site_id,
            logger=_LOGGER,
        )
        options = config_entry.options if config_entry is not None else {}
        directional_battery_power_enabled = bool(
            options.get(
                OPT_DIRECTIONAL_BATTERY_POWER_ENABLED,
                DEFAULT_DIRECTIONAL_BATTERY_POWER_ENABLED,
            )
        )
        self.energy = EnergyManager(
            client_provider=lambda: self.client,
            site_id=self.site_id,
            logger=_LOGGER,
            runtime_active=lambda: self.runtime_active,
            summary_invalidator=self.summary.invalidate,
            hems_auth_skip=lambda endpoint: self._skip_hems_polling_due_to_auth_circuit(
                endpoint=endpoint
            ),
            hems_auth_failure=lambda err, endpoint: self._note_hems_auth_failure(
                err,
                endpoint=endpoint,
            ),
            hems_auth_success=lambda endpoint: self._note_hems_auth_success(
                endpoint=endpoint
            ),
            directional_battery_enabled=bool(
                options.get(
                    OPT_DIRECTIONAL_BATTERY_ENERGY_ENABLED,
                    DEFAULT_DIRECTIONAL_BATTERY_ENERGY_ENABLED,
                )
            ),
            directional_battery_store=(
                directional_battery_store(hass, self.site_id)
                if config_entry is not None
                else None
            ),
            directional_battery_power_enabled=directional_battery_power_enabled,
            directional_battery_power_store=(
                directional_battery_store(hass, self.site_id, for_power=True)
                if config_entry is not None and directional_battery_power_enabled
                else None
            ),
            has_directional_battery_entities=lambda: has_directional_battery_entities(
                hass, self.site_id
            ),
            has_directional_battery_power_entities=lambda: has_directional_battery_entities(
                hass, self.site_id, DIRECTIONAL_BATTERY_POWER_FIELDS
            ),
            directional_site_timezone=(
                self._directional_battery_site_timezone
                if config_entry is not None
                else None
            ),
            publish_directional_battery_state=(
                self._publish_directional_battery_state
                if config_entry is not None
                else None
            ),
            directional_energy_active=self._directional_battery_energy_active,
        )
        self.evse_timeseries = EVSETimeseriesManager(
            hass,
            lambda: self.client,
            site_id_getter=lambda: self.site_id,
            logger=_LOGGER,
        )
        self._session_history_interval_min = DEFAULT_SESSION_HISTORY_INTERVAL_MIN
        if config_entry is not None:
            try:
                configured_interval = helper_coerce_int(
                    config_entry.options.get(
                        OPT_SESSION_HISTORY_INTERVAL,
                        DEFAULT_SESSION_HISTORY_INTERVAL_MIN,
                    ),
                    default=DEFAULT_SESSION_HISTORY_INTERVAL_MIN,
                )
                self._session_history_interval_min = min(
                    MAX_SESSION_HISTORY_INTERVAL_MIN,
                    max(MIN_SESSION_HISTORY_INTERVAL_MIN, configured_interval),
                )
            except Exception:
                self._session_history_interval_min = (
                    DEFAULT_SESSION_HISTORY_INTERVAL_MIN
                )
        self._session_history_cache_ttl_value = max(
            MIN_SESSION_HISTORY_CACHE_TTL, self._session_history_interval_min * 60
        )
        self._session_history_day_retention = SESSION_HISTORY_CACHE_DAY_RETENTION
        if config_entry is not None:
            super().__init__(
                hass,
                _LOGGER,
                name=DOMAIN,
                update_interval=timedelta(seconds=self._configured_slow_poll_interval),
                always_update=self.site_only or not self.serials,
                config_entry=config_entry,
            )
        else:
            super().__init__(
                hass,
                _LOGGER,
                name=DOMAIN,
                update_interval=timedelta(seconds=self._configured_slow_poll_interval),
                always_update=self.site_only or not self.serials,
            )
        self.config_entry = config_entry
        self.control_updates = ControlUpdates(self)
        self.session_history = SessionHistoryManager(
            hass,
            lambda: self.client,
            cache_ttl=self._session_history_cache_ttl_value,
            failure_backoff=SESSION_HISTORY_FAILURE_BACKOFF_S,
            concurrency=SESSION_HISTORY_CONCURRENCY,
            data_supplier=lambda: self.data,
            publish_callback=self.publish_enrichment,
            site_id_getter=lambda: self.site_id,
            runtime_active=lambda: self.runtime_active,
            publication_day=self._session_history_day,
            logger=_LOGGER,
        )
        self.heatpump_runtime = HeatpumpRuntime(self, state=self.heatpump_state)
        self._ensure_coordinator_runtime("current_power_runtime")
        self._ensure_coordinator_runtime("auth_refresh_runtime")
        self._ensure_coordinator_runtime("evse_feature_flags_runtime")
        self._ensure_coordinator_runtime("grid_profile_runtime")
        self._ensure_coordinator_runtime("export_limit_runtime")
        self._ensure_coordinator_runtime("tariff_runtime")
        self._ensure_coordinator_runtime("system_events_runtime")
        self._ensure_coordinator_runtime("vpp_runtime")
        self.cloud_metadata_runtime = CloudMetadataRuntime(self)
        self.inventory_runtime = InventoryRuntime(self, state=self.inventory_state)
        self.discovery_snapshot = DiscoverySnapshotManager(self, self.discovery_state)
        self.inventory_view = InventoryView(self)
        self.cloud_incident = CloudIncident()
        self.diagnostics = CoordinatorDiagnostics(self)
        self.refresh_runner = RefreshRunner(self)
        self._endpoint_family_policies = self._build_endpoint_family_policies()

    def capture_reload_snapshot(self) -> ReloadSnapshot:
        """Capture detached discovery/telemetry before retiring this lifecycle."""

        from .reload_snapshot import ReloadSnapshot

        return ReloadSnapshot.capture(self)

    def restore_reload_snapshot(self, snapshot: ReloadSnapshot) -> None:
        """Restore cached entity discovery into a fresh coordinator and client."""

        snapshot.apply(self)

    async def async_bootstrap_cached_refresh(self) -> None:
        """Initialize fresh runtime work without blocking cached entity discovery."""

        await self._async_setup()

    @property
    def runtime_active(self) -> bool:
        """Whether this entry lifecycle may publish state or start new work."""

        return not self.__dict__.get("_runtime_stopped", False)

    def mark_runtime_stopped(self) -> None:
        """Retire this lifecycle before awaited shutdown steps release control."""

        self._stop_runtime_publication()
        self.auth_refresh_runtime.cancel_pending_refresh()
        self.battery_runtime.profile_mismatch.invalidate()

    def _stop_runtime_publication(self) -> None:
        """Prevent new publications from this lifecycle and release its observers."""

        self._runtime_stopped = True
        self.evse_runtime.cancel_charger_read_expiry()
        if self.startup_readiness is not None:
            self.startup_readiness.stop()
        for name, method in (("summary", "stop"), ("evse_timeseries", "stop")):
            retire = getattr(self.__dict__.get(name), method, None)
            if callable(retire):
                retire()
        runtime = getattr(self, "control_updates", None)
        if runtime:
            runtime.cleanup()

    async def async_close(self) -> None:
        """Release config-entry-owned HTTP resources."""

        self.mark_runtime_stopped()
        await self.client.async_close()

    def __setattr__(self, name: str, value: object) -> None:
        if name == "_async_fetch_sessions_today" and hasattr(self, "session_history"):
            object.__setattr__(self, name, value)
            self.session_history.set_fetch_override(cast(SessionFetchCallback, value))
            return
        super().__setattr__(name, value)

    def _build_integration_snapshot(
        self, data: Mapping[str, Mapping[str, object]]
    ) -> IntegrationSnapshot:
        """Build and retain the aggregate state used for update equality."""

        summary = self.__dict__.get("summary")
        current_power_runtime = self.__dict__.get("current_power_runtime")
        current_power = (
            current_power_runtime.snapshot
            if isinstance(current_power_runtime, CurrentPowerRuntime)
            else CurrentPowerSample()
        )
        feature_flags_runtime = self.__dict__.get("evse_feature_flags_runtime")
        feature_flags = (
            feature_flags_runtime.snapshot
            if isinstance(feature_flags_runtime, EvseFeatureFlagsRuntime)
            else EvseFeatureFlagsSnapshot(
                payload=None,
                site_feature_flags={},
                charger_feature_flags_by_serial={},
                charger_serial_count=0,
            )
        )
        # Acquisition clocks do not normally define equality. A first success
        # or a return after the entity grace period is a semantic recovery,
        # even when the normalized family measurements have not changed.
        family_success = cast(
            "dict[str, datetime]",
            self.__dict__.setdefault("_published_family_success", {}),
        )
        battery_health = self._endpoint_family_health.get("battery_status")
        for family, success in (
            (
                "battery_status",
                battery_health.last_success_utc if battery_health else None,
            ),
            ("heatpump_power", self.heatpump_state._heatpump_power_last_success_utc),
        ):
            if not isinstance(success, datetime):
                continue
            previous_success = family_success.get(family)
            if previous_success is None or success - previous_success >= timedelta(
                minutes=30
            ):
                key = f"freshness:{family}"
                self._runtime_publication_revisions[key] = (
                    self._runtime_publication_revisions.get(key, 0) + 1
                )
            family_success[family] = success

        # Compare the choices shown to entities. A newer observation can
        # replace contradictory scheduler choices without changing the mode.
        charger_data = {
            serial: {
                **payload,
                "charge_mode_solar_modes": self.evse_runtime.resolve_charge_mode_solar_choices(
                    serial, payload
                ).effective,
            }
            for serial, payload in data.items()
        }
        endpoint_health = tuple(sorted(self._endpoint_family_health.items()))
        evse_status_health = self.__dict__.get("_evse_status_health")
        previous = self._integration_snapshot
        candidate = IntegrationSnapshot(
            chargers=freeze_charger_data(
                charger_data, previous=previous.chargers if previous else None
            ),
            evse_feature_flags=feature_flags,
            current_power=current_power,
            vpp=self.vpp_runtime.snapshot,
            evse=self.evse_runtime.snapshot,
            charge_mode_readbacks=tuple(
                (serial, self.evse_runtime.latest_charge_mode_readback(serial, row=row))
                for serial, row in sorted(data.items())
            ),
            evse_control_readiness=self.evse_runtime.cached_evse_control_readiness(
                data
            ),
            evse_summary_readiness=(
                frozenset(
                    (serial, field)
                    for serial, row in data.items()
                    for field in EVSE_SUMMARY_READ_FIELDS
                    if self.evse_runtime.cached_summary_source_available(row, field)
                )
                if self.cached_reload
                else frozenset()
            ),
            ev_battery_preference=self.battery_runtime.ev_preferences.snapshot,
            ai_optimisation_settings=self.battery_runtime.ai_optimisation_settings,
            auth=self.auth_refresh_runtime.snapshot,
            features=capture_feature_snapshot(
                self.battery_state,
                self.heatpump_state,
                self.inventory_state,
                previous.features if previous else None,
                site_energy={
                    "flows": self.energy.site_energy,
                    "metadata": self.energy.site_energy_meta,
                    "available": self.energy.service_available,
                    "directional_power": self.directional_battery_power_snapshot,
                },
                tariff={
                    name: getattr(self, name, None)
                    for name in (
                        "tariff_billing",
                        "tariff_import_rate",
                        "tariff_export_rate",
                    )
                },
                system_events={
                    "events": self.system_events_runtime.active_events,
                    "standing_alarms": self.system_events_runtime._standing_alarms,
                    "available": self.system_events_runtime.available,
                    "history_available": self.system_events_runtime.history_available,
                    "truncated": self.system_events_runtime._snapshot_truncated,
                    "repairs_enabled": self.system_events_runtime.repairs_enabled,
                },
            ),
            health=(
                self.evse_status_available,
                self.evse_control_status_available,
                self.scheduler_available,
                self.auth_settings_available,
                getattr(self.session_history, "service_available", None),
                getattr(self.evse_timeseries, "service_available", None),
                self._hems_auth_backoff_remaining_s(clear_expired=False) is not None,
                (
                    (
                        summary.publication_health,
                        summary.gateway_publication_state(data),
                    )
                    if isinstance(summary, SummaryStore)
                    else None
                ),
                self.cloud_next_retry_utc,
                getattr(self, "_last_error", None),
                getattr(self, "last_failure_status", None),
                freeze_endpoint_health(endpoint_health),
                self.cloud_incident,
                self.battery_settings_read_failed,
                self.battery_schedule_read_failed,
            ),
            runtime_revisions=tuple(
                sorted(self._runtime_publication_revisions.items())
            ),
            locked_ai_reserve_edit_range=self.battery_runtime.locked_ai_reserve_edit_range(),
            battery_configuration_profile=self.battery_configuration_profile,
            enrichment_state=EnrichmentState(
                tariff_billing_utc=getattr(self, "tariff_last_refresh_utc", None),
                tariff_rates_utc=getattr(self, "tariff_rates_last_refresh_utc", None),
                system_events_utc=self.system_events_runtime.last_success_utc,
                heatpump=self.heatpump_runtime.entity_freshness,
                cloud_diagnostics=CloudDiagnosticObservation(
                    last_success_utc=self.last_success_utc,
                    last_failure_utc=self.last_failure_utc,
                    latency_ms=self.latency_ms,
                    backoff_ends_utc=self.backoff_ends_utc,
                    evse_status=(
                        evse_status_health.observation
                        if isinstance(evse_status_health, EvseStatusHealth)
                        else EvseStatusObservation()
                    ),
                    endpoint_failures=tuple(
                        (family, state.last_error, state.next_retry_utc)
                        for family, state in endpoint_health
                        if is_visible_endpoint_failure(family, state.last_error)
                    ),
                    failure_description=self.last_failure_description,
                    failure_response=self.last_failure_response,
                    failure_source=self.last_failure_source,
                    failure_endpoint=self.last_failure_endpoint,
                    payload_failure_kind=self.payload_failure_kind,
                    payload_using_stale=self.payload_using_stale,
                ),
            ),
            revision=self._publication_revision,
        )
        if previous is None or candidate != previous:
            self._publication_revision += 1
            candidate = replace(candidate, revision=self._publication_revision)
        self._integration_snapshot = candidate
        return candidate

    def async_set_updated_data(self, data: dict[str, dict[str, object]]) -> None:
        """Publish normalized data using aggregate integration equality."""

        if not self.runtime_active:
            return
        snapshot = self._build_integration_snapshot(data)
        super().async_set_updated_data(CoordinatorData(data, snapshot))

    @callback  # type: ignore[untyped-decorator]
    def async_update_listeners(self) -> None:
        """Record the observed snapshot before notifying the entry's listeners."""
        current = self.data
        dispatched = self._already_dispatched_core_result
        self._already_dispatched_core_result = None
        snapshot = None
        if isinstance(current, CoordinatorData):
            if current is dispatched:
                return
            # A failed core poll keeps the preceding payload. Listeners still
            # read live managers, including warmup work completed during the poll.
            snapshot = (
                current.snapshot
                if self.last_update_success
                else self._build_integration_snapshot(current)
            )
        self._dispatch_snapshot(snapshot)

    def _dispatch_snapshot(self, snapshot: IntegrationSnapshot | None) -> None:
        self._last_listener_snapshot = snapshot
        super().async_update_listeners()

    def publish_enrichment(
        self, data: dict[str, dict[str, object]], *, only_when_changed: bool = False
    ) -> None:
        """Publish enrichment while preserving core poll health and scheduling."""

        if not self.runtime_active:
            return
        previous = self._last_listener_snapshot
        snapshot = self._build_integration_snapshot(data)
        dispatch = (
            not only_when_changed
            or previous is None
            or not previous.matches_enrichment(snapshot)
        )
        current = self.data
        if (
            dispatch
            or not isinstance(current, CoordinatorData)
            or not dict.__eq__(current, data)
            or not current.snapshot.matches_enrichment(snapshot)
        ):
            self.data = CoordinatorData(data, snapshot)
        self.evse_runtime.schedule_charger_read_expiry(data)
        if dispatch:
            self._dispatch_snapshot(snapshot)

    def publish_auth_refresh_update(self) -> None:
        """Publish auth counters independently of core telemetry."""

        self.publish_enrichment(dict(self.data or {}))

    def publish_runtime_state_update(self, source: str) -> None:
        """Publish a manager-owned state transition with unchanged charger data."""

        if not self.runtime_active:
            return
        source_key = str(source).strip() or "runtime"
        self._runtime_publication_revisions[source_key] = (
            self._runtime_publication_revisions.get(source_key, 0) + 1
        )
        current = self.data if isinstance(self.data, dict) else {}
        self.publish_enrichment(dict(current))

    def _publish_directional_battery_state(self, source: str) -> None:
        if self.data is not None:
            self.publish_runtime_state_update(source)

    async def async_prepare_directional_battery_power_registration(self) -> None:
        """Prepare the stored checkpoint before the sensor platform registers."""
        await self.energy.async_prepare_directional_battery_power_registration()

    @property
    def battery_confirmed(self) -> bool:
        """Require positive battery evidence from site settings or inventory."""
        return self.battery_has_encharge is True or self.inventory_view.has_type(
            "encharge"
        )

    def directional_battery_power_supported(self) -> bool:
        """Check the option and require positive evidence for the IQ Battery."""
        power = self.directional_battery_power_snapshot
        return (
            power is not None
            and site_battery_device_available(self)
            and (
                self.battery_confirmed
                or power.qualified
                or has_directional_battery_entities(
                    self.hass,
                    self.site_id,
                    (
                        *DIRECTIONAL_BATTERY_ENERGY_FIELDS,
                        *DIRECTIONAL_BATTERY_POWER_FIELDS,
                    ),
                )
            )
        )

    def _directional_battery_energy_active(self) -> bool:
        """Allow directional writes only while platforms can receive the state."""
        if self.config_entry is not None and (
            not site_battery_device_available(self)
            or (self.last_success_utc is None and not self.last_update_success)
        ):
            return False
        runtime = getattr(self.config_entry, "runtime_data", None)
        unload = getattr(runtime, "unload_task", None)
        if not isinstance(unload, asyncio.Task):
            return True
        if not unload.done():
            return False
        if not unload.cancelled() and unload.exception() is None:
            return True
        # A failed unload can leave the runtime active after its sensor
        # platform has already removed the directional listeners.
        assert self.config_entry is not None
        return directional_battery_entities_loaded(
            self.hass, self.config_entry, self.site_id
        )

    def _ensure_coordinator_runtime(self, attr_name: str) -> object:
        """Instantiate and cache a coordinator sub-runtime (single factory for __init__ / __getattr__)."""

        cls = COORDINATOR_RUNTIME_CLASSES[attr_name]
        existing = self.__dict__.get(attr_name)
        if existing is None:
            existing = cls(self)
            self.__dict__[attr_name] = existing
        return existing

    def __getattr__(self, name: str) -> Any:
        if name == "energy":
            energy = EnergyManager(
                client_provider=lambda: self.client,
                site_id=str(getattr(self, "site_id", "")),
                logger=_LOGGER,
                runtime_active=lambda: self.runtime_active,
                summary_invalidator=getattr(
                    getattr(self, "summary", None), "invalidate", None
                ),
                hems_auth_skip=lambda endpoint: self._skip_hems_polling_due_to_auth_circuit(
                    endpoint=endpoint
                ),
                hems_auth_failure=lambda err, endpoint: self._note_hems_auth_failure(
                    err,
                    endpoint=endpoint,
                ),
                hems_auth_success=lambda endpoint: self._note_hems_auth_success(
                    endpoint=endpoint
                ),
            )
            self.__dict__["energy"] = energy
            return energy
        if name == "evse_timeseries":
            hass = cast(HomeAssistant, self.__dict__.get("hass"))
            manager = EVSETimeseriesManager(
                hass,
                lambda: self.__dict__.get("client"),
                site_id_getter=lambda: getattr(self, "site_id", None),
                logger=_LOGGER,
            )
            self.__dict__["evse_timeseries"] = manager
            return manager
        if name == "diagnostics":
            diagnostics = CoordinatorDiagnostics(self)
            self.__dict__["diagnostics"] = diagnostics
            return diagnostics
        if name == "inventory_view":
            inventory_view = InventoryView(self)
            self.__dict__["inventory_view"] = inventory_view
            return inventory_view
        if name == "refresh_runner":
            refresh_runner = RefreshRunner(self)
            self.__dict__["refresh_runner"] = refresh_runner
            return refresh_runner
        if name in COORDINATOR_RUNTIME_CLASSES:
            return self._ensure_coordinator_runtime(name)
        raise AttributeError(f"{type(self).__name__} has no attribute {name!r}")

    async def _async_setup(self) -> None:
        """Restore coordinator-owned state and start bounded bootstrap work."""

        self._phase_timings = {}
        started = time.monotonic()
        await self.discovery_snapshot.async_restore_state()
        await self.evse_status_health.async_restore()
        if not self._heatpump_hems_polling_enabled():
            self.inventory_runtime._mark_hems_inventory_polling_disabled()
            self._clear_disabled_heatpump_hems_auth_state()
        self.record_setup_phase("snapshot_restore_s", started)
        if not self.cached_reload:
            await self.refresh_runner.async_start_startup_power()

    def begin_setup_tracking(
        self,
        started_mono: float,
        phase_timings: dict[str, float],
        milestones: dict[str, float],
    ) -> None:
        """Attach config-entry setup timing collectors to this coordinator."""

        self._setup_started_mono = started_mono
        self._setup_phase_timings = phase_timings
        self._setup_milestones = milestones
        if self.config_entry is not None:
            self.startup_readiness = StartupReadiness(
                self.hass,
                self.config_entry.entry_id,
                started_mono,
                self._classify_startup_state,
            )

    def start_startup_readiness(self) -> None:
        """Observe Home Assistant state writes during platform forwarding."""
        if self.startup_readiness is not None:
            self.startup_readiness.start()

    def finish_startup_readiness_warmup(self) -> None:
        """Release complete readiness subscriptions after discovery warmup."""
        if self.startup_readiness is not None:
            self.startup_readiness.finish_warmup(
                waiting_for_core=self.startup_core_discovery_pending
            )

    @property
    def startup_core_discovery_pending(self) -> bool:
        """Keep startup discovery open until charger inventory is confirmed."""
        return self.reload_core_refresh_pending or (
            self._cold_start_core_pending and self._evse_status_refresh_enabled()
        )

    def _classify_startup_state(
        self, family: str, unique_id: str, state: State
    ) -> tuple[bool, bool]:
        """Classify a usable state and whether its source was live this startup."""
        if family == "site_power":
            return True, (
                state.attributes.get("sampled_at_utc") is not None
                and state.attributes.get("using_cached") is not True
            )
        if family == "battery_charge":
            charge = battery_charge_percent(
                self.battery_runtime.observed_aggregate_charge
            )
            return True, charge is not None and state.state == str(charge)
        suffix = "status" if family == "charger_status" else "power"
        serial = charger_entity_serial_from_unique_id(unique_id, (f"_{suffix}",))
        payload = (self.data or {}).get(serial or "", {})
        if family == "charger_status":
            status = live_summary_value(payload, "status")
            return True, status is not None and status == state.attributes.get(
                "status_raw"
            )
        method = state.attributes.get("method")
        usable = method != "idle" or payload.get(EVSE_OBSERVED_IDLE) is True
        live = payload.get(EVSE_LIVE_POWER) == evse_power_reading_key(payload)
        live = live and method == payload.get("derived_power_method")
        return usable, live

    def record_setup_phase(self, key: str, started_mono: float) -> None:
        """Record a setup phase when config-entry setup tracking is active."""

        timings = getattr(self, "_setup_phase_timings", None)
        if isinstance(timings, dict):
            timings[key] = round(max(0.0, time.monotonic() - started_mono), 3)

    def mark_setup_milestone(self, key: str) -> None:
        """Record elapsed setup time for a named milestone."""

        started = getattr(self, "_setup_started_mono", None)
        milestones = getattr(self, "_setup_milestones", None)
        if isinstance(started, (int, float)) and isinstance(milestones, dict):
            milestones[key] = round(max(0.0, time.monotonic() - started), 3)

    def finish_setup_tracking(self, total_seconds: float) -> None:
        """Finalize setup timing and milestone state."""

        timings = getattr(self, "_setup_phase_timings", None)
        if isinstance(timings, dict):
            timings["total_s"] = round(max(0.0, total_seconds), 3)
        milestones = getattr(self, "_setup_milestones", None)
        if isinstance(milestones, dict):
            milestones["setup_complete"] = round(max(0.0, total_seconds), 3)

    async def async_bootstrap_first_refresh(self) -> None:
        """Run the minimal setup refresh without exposing private setup flags."""

        started = time.monotonic()
        self._minimal_setup_refresh_active = True
        self._cold_start_core_pending = True
        try:
            await self.async_config_entry_first_refresh()
        finally:
            self._minimal_setup_refresh_active = False
            self.record_setup_phase("first_refresh_s", started)

    def apply_config_entry_data(self, config: Mapping[str, Any]) -> None:
        """Apply topology configuration when reusing a coordinator for reload."""

        site_id = str(config[CONF_SITE_ID])
        if site_id != self.site_id:
            raise ValueError("Cannot reuse a coordinator for a different site")

        raw_serials = config.get(CONF_SERIALS) or []
        if isinstance(raw_serials, (list, tuple, set)):
            serial_order = [
                normalized
                for item in raw_serials
                if item is not None and (normalized := str(item).strip())
            ]
        else:
            normalized = str(raw_serials).strip()
            serial_order = [normalized] if normalized else []
        self.serials = set(serial_order)
        self._serial_order = list(dict.fromkeys(serial_order))
        self._configured_serials = set(self.serials)
        self.site_only = _configured_site_only(config, self.config_entry)
        self.include_inverters = bool(config.get(CONF_INCLUDE_INVERTERS, True))

        raw_selected = config.get(CONF_SELECTED_TYPE_KEYS)
        selected: set[str] | None = None
        if isinstance(raw_selected, (list, tuple, set)):
            selected = {
                normalized_type
                for item in raw_selected
                if (normalized_type := normalize_type_key(item))
            }
        elif isinstance(raw_selected, str):
            normalized_type = normalize_type_key(raw_selected)
            selected = {normalized_type} if normalized_type else set()
        self._selected_type_keys = selected
        self.site_name = config.get(CONF_SITE_NAME)

        for serial in self._serial_order:
            self._ensure_serial_tracked(serial)
        self.always_update = self.site_only or not self.serials

    def apply_auth_storage_config(self, config: Mapping[str, Any]) -> None:
        """Apply credential-storage preferences that do not affect the session."""

        self._email = config.get(CONF_EMAIL)
        self._stored_password = config.get(CONF_PASSWORD)
        self._remember_password = bool(config.get(CONF_REMEMBER_PASSWORD))

    async def async_apply_config_entry_options(
        self,
        previous_options: Mapping[str, Any],
    ) -> None:
        """Apply non-topology config-entry options without reloading entities."""

        config_entry = self.config_entry
        if config_entry is None or not self.runtime_active:
            return
        options = config_entry.options

        timeout = helper_coerce_int(
            options.get(OPT_API_TIMEOUT, DEFAULT_API_TIMEOUT),
            default=DEFAULT_API_TIMEOUT,
        )
        self.client.set_timeout(min(MAX_API_TIMEOUT, max(MIN_API_TIMEOUT, timeout)))

        _fast, slow = normalize_poll_intervals(
            options.get(OPT_FAST_POLL_INTERVAL, DEFAULT_FAST_POLL_INTERVAL),
            options.get(
                OPT_SLOW_POLL_INTERVAL,
                self._configured_slow_poll_interval,
            ),
        )
        self._configured_slow_poll_interval = slow
        current_data = self.data if isinstance(self.data, dict) else {}
        try:
            polling_state = self._determine_polling_state(current_data)
        except (
            Exception
        ):  # noqa: BLE001 - retain the current interval on bad cache data
            polling_state = {"target": slow}
        self._apply_refresh_polling_interval(polling_state)

        nominal = coerce_nominal_voltage(options.get(OPT_NOMINAL_VOLTAGE))
        if nominal is None:
            nominal = resolve_nominal_voltage_for_hass(self.hass)
        self._nominal_v = nominal

        history_interval = helper_coerce_int(
            options.get(
                OPT_SESSION_HISTORY_INTERVAL,
                DEFAULT_SESSION_HISTORY_INTERVAL_MIN,
            ),
            default=DEFAULT_SESSION_HISTORY_INTERVAL_MIN,
        )
        self._session_history_interval_min = min(
            MAX_SESSION_HISTORY_INTERVAL_MIN,
            max(MIN_SESSION_HISTORY_INTERVAL_MIN, history_interval),
        )
        self._session_history_cache_ttl_value = max(
            MIN_SESSION_HISTORY_CACHE_TTL,
            self._session_history_interval_min * 60,
        )
        self.session_history.cache_ttl = self._session_history_cache_ttl_value
        self._pricing_edits_enabled = bool(
            options.get(OPT_PRICING_EDITS_ENABLED, DEFAULT_PRICING_EDITS_ENABLED)
        )

        if not bool(
            options.get(
                OPT_DEGRADED_SERVICE_REPAIR_ISSUES,
                DEFAULT_DEGRADED_SERVICE_REPAIR_ISSUES,
            )
        ):
            self.diagnostics.clear_degraded_service_repair_issues()
        if not bool(
            options.get(
                OPT_SYSTEM_EVENT_REPAIR_ISSUES,
                DEFAULT_SYSTEM_EVENT_REPAIR_ISSUES,
            )
        ):
            self.system_events_runtime.clear_repairs()
        if not bool(options.get(OPT_VPP_EVENTS_ENABLED, DEFAULT_VPP_EVENTS_ENABLED)):
            self.vpp_runtime.clear()
            self._endpoint_family_health.pop(VPP_ENROLLMENT_ENDPOINT_FAMILY, None)
            self._endpoint_family_health.pop(VPP_EVENTS_ENDPOINT_FAMILY, None)
        grid_profile_enabled = bool(
            options.get(
                OPT_GRID_PROFILE_CONTROLS_ENABLED,
                DEFAULT_GRID_PROFILE_CONTROLS_ENABLED,
            )
        )
        grid_profile_was_enabled = bool(
            previous_options.get(
                OPT_GRID_PROFILE_CONTROLS_ENABLED,
                DEFAULT_GRID_PROFILE_CONTROLS_ENABLED,
            )
        )
        if not grid_profile_enabled or not grid_profile_was_enabled:
            self._endpoint_family_health.pop(ACTIVATION_GRID_PROFILE_FAMILY, None)
            self._endpoint_family_health.pop(
                ACTIVATION_GRID_PROFILE_RECORD_FAMILY, None
            )
            self._endpoint_family_health.pop(
                ACTIVATION_GRID_PROFILE_CATALOG_FAMILY, None
            )
        if not grid_profile_enabled:
            metadata_task = self._grid_profile_metadata_task
            if metadata_task is not None and not metadata_task.done():
                metadata_task.cancel()
            self._grid_profile_metadata_task = None
            self.grid_profile_runtime.cancel_pending_refresh()

        schedule_sync_changed = bool(
            previous_options.get(
                OPT_SCHEDULE_SYNC_ENABLED,
                DEFAULT_SCHEDULE_SYNC_ENABLED,
            )
        ) != bool(
            options.get(
                OPT_SCHEDULE_SYNC_ENABLED,
                DEFAULT_SCHEDULE_SYNC_ENABLED,
            )
        )
        if schedule_sync_changed:
            await self.schedule_sync.async_stop()
            if not self.runtime_active:
                return
            await self.schedule_sync.async_start()

        current_data = self.data if isinstance(self.data, dict) else {}
        published = {
            serial: {**payload, "nominal_v": nominal}
            for serial, payload in current_data.items()
            if isinstance(payload, dict)
        }
        self.async_set_updated_data(published)

    async def async_cancel_startup_power(self) -> None:
        """Cancel and await the startup-power task after failed setup."""

        task = self.startup_power_task
        if isinstance(task, asyncio.Future) and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    @property
    def startup_power_task(self) -> asyncio.Task[None] | None:
        """Return the startup power task owned by the entry lifecycle."""
        return self._startup_power_task

    def track_startup_power_task(self, task: asyncio.Task[None]) -> None:
        """Register power acquisition for setup cancellation and entry cleanup."""
        self._startup_power_task = task
        self.track_entry_background_task(task)

    def _build_endpoint_family_policies(self) -> dict[str, EndpointFamilyPolicy]:
        """Return an entry-local mapping of immutable endpoint policies."""

        return build_endpoint_family_policies()

    async def async_request_refresh(self) -> None:
        """Request a coordinator refresh and allow one cooldown-bypass cycle."""

        if not self.runtime_active:
            return
        if self.control_updates.in_command:
            await self.async_request_background_refresh()
            return
        self._endpoint_manual_bypass_requested = True
        self._endpoint_manual_bypass_active = True
        try:
            await super().async_request_refresh()
        finally:
            self._endpoint_manual_bypass_requested = False
            self._endpoint_manual_bypass_active = False

    async def async_request_background_refresh(self) -> None:
        """Request normal polling without the manual endpoint override."""
        if not self.runtime_active:
            return
        if (
            self.cached_reload
            and self.config_entry is not None
            and self.config_entry.state is not ConfigEntryState.LOADED
        ):
            return
        await super().async_request_refresh()

    def endpoint_family_should_run(self, family: str, *, force: bool = False) -> bool:
        """Expose endpoint admission to feature runtimes without private state access."""

        return self._endpoint_family_should_run(family, force=force)

    def endpoint_family_can_refresh_readback(self, family: str) -> bool:
        """Allow a fresh read outside cache TTLs while enforcing cooldowns."""
        if (
            not self.runtime_active
            or self._auth_block_active()
            or (self._backoff_until and time.monotonic() < self._backoff_until)
        ):
            return False
        health = self._endpoint_family_state(family)
        return not health.cooldown_active or not self._endpoint_family_wait_active(
            family
        )

    def note_endpoint_family_success(
        self, family: str, *, success_ttl_s: float | None = None
    ) -> None:
        """Record a runtime-owned endpoint success using the shared health policy."""

        self._note_endpoint_family_success(family, success_ttl_s=success_ttl_s)

    def note_endpoint_family_failure(self, family: str, err: Exception) -> bool:
        """Record a runtime-owned endpoint failure and apply shared backoff."""

        return self._note_endpoint_family_failure(family, err)

    def endpoint_family_next_retry_mono(self, family: str) -> float | None:
        """Return the monotonic deadline shared by readers of an endpoint."""

        return self._endpoint_family_next_retry_mono(family)

    def observe_cloud_incident(self, data: Mapping[str, Mapping[str, object]]) -> None:
        """Observe the pending publication rather than the preceding poll."""
        now = dt_util.utcnow()
        failed = set()
        for family, state in self._endpoint_family_health.items():
            if not affects_service_status(self, family, state.last_status):
                continue
            policy = self._endpoint_family_policies.get(family)
            group = getattr(policy, "service_group", None) or family
            if transient_failure(state) or (
                group in self.cloud_incident.affected and state.consecutive_failures
            ):
                failed.add(group)
        if not self.evse_status_available:
            failed.add("charger")
        if not self.energy.service_available:
            failed.add("energy")
        self.cloud_incident = self.cloud_incident.observe(
            frozenset(failed), stale_sources(self, now, data), now
        )
        self.diagnostics.reconcile_outage(now)

    def endpoint_retry_summary(self, now: datetime) -> tuple[dict[str, str], list[str]]:
        """Return future retry times and families suppressed by capability checks."""
        schedule = {}
        suppressed = []
        for family, health in self._endpoint_family_health.items():
            if (
                health.cooldown_active
                and health.next_retry_utc is not None
                and health.next_retry_utc > now
            ):
                schedule[family] = health.next_retry_utc.isoformat()
            if health.support_state == "suppressed":
                suppressed.append(family)
        return schedule, sorted(suppressed)

    def deferred_retries(self, families: set[str]) -> set[str]:
        """Prefer the oldest repeated failures, preserving the first retry."""
        due = {
            family: (
                state.last_request_utc.timestamp() if state.last_request_utc else 0.0
            )
            for family in families
            if (state := self._endpoint_family_health.get(family))
            and state.consecutive_failures > 1
        }
        return set(sorted(due, key=lambda family: (due[family], family))[2:])

    def _endpoint_family_policy(self, family: str) -> EndpointFamilyPolicy | None:
        return self._endpoint_family_policies.get(family)

    def endpoint_family_last_success_mono(self, family: str) -> float | None:
        """Expose the last successful sample without sharing mutable health state."""
        state = self._endpoint_family_health.get(family)
        return state.last_success_mono if state is not None else None

    def endpoint_family_last_success_utc(self, family: str) -> datetime | None:
        """Return source freshness without creating or changing health state."""

        state = self._endpoint_family_health.get(family)
        return state.last_success_utc if state is not None else None

    def endpoint_family_has_failures(self, family: str) -> bool:
        """Read the current failure streak without creating health state."""
        state = self._endpoint_family_health.get(family)
        return state is not None and state.consecutive_failures > 0

    def _endpoint_family_state(self, family: str) -> EndpointFamilyHealth:
        state = self._endpoint_family_health.get(family)
        if state is None:
            state = EndpointFamilyHealth()
            self._endpoint_family_health[family] = state
        return state

    def _consume_endpoint_manual_bypass(self) -> bool:
        requested = bool(self._endpoint_manual_bypass_requested)
        self._endpoint_manual_bypass_requested = False
        self._endpoint_manual_bypass_active = requested
        return requested

    def _clear_endpoint_manual_bypass(self) -> None:
        self._endpoint_manual_bypass_active = False

    def endpoint_manual_bypass_active(self) -> bool:
        """Return True when the current refresh cycle is bypassing wait windows."""

        return bool(self._endpoint_manual_bypass_active)

    def _endpoint_family_wait_active(self, family: str) -> bool:
        health = self._endpoint_family_state(family)
        next_retry = health.next_retry_mono
        if not isinstance(next_retry, (int, float)):
            return False
        if time.monotonic() < float(next_retry):
            return True
        health.next_retry_mono = None
        health.next_retry_utc = None
        health.cooldown_active = False
        return False

    def _site_read_admission(
        self, family: str, policy: EndpointFamilyPolicy
    ) -> bool | None:
        """Protect site background reads while leaving command confirmation live."""
        if self.control_updates.needs_readback(family) or (
            self.battery_runtime.profile_source_due(family)
        ):
            return not (
                self.endpoint_family_has_failures(family)
                and self._endpoint_family_wait_active(family)
            )
        if not policy.shared_rate_limit:
            return None
        now = time.monotonic()
        limited = {
            name
            for name, state in self._endpoint_family_health.items()
            if state.last_status == 429 and (state.next_retry_mono or 0) > now
        }
        if family in limited:
            # Preserve the existing manual retry for an isolated failure.
            return len(limited) == 1 and self.endpoint_manual_bypass_active()
        if len(limited) >= 2:
            return False
        if family == "battery_settings" and self.battery_runtime.locked_settings_due():
            return self.endpoint_family_can_refresh_readback(family)
        return None

    def _endpoint_family_should_run(self, family: str, *, force: bool = False) -> bool:
        policy = self._endpoint_family_policy(family)
        if policy is None:
            return True
        if (
            not force
            and (allowed := self._site_read_admission(family, policy)) is not None
        ):
            return allowed
        if force or self.endpoint_manual_bypass_active():
            return True
        return not self._endpoint_family_wait_active(family)

    def _endpoint_family_can_use_stale(self, family: str) -> bool:
        policy = self._endpoint_family_policy(family)
        if policy is None or policy.stale_after_s is None:
            return False
        last_success = self._endpoint_family_state(family).last_success_mono
        if not isinstance(last_success, (int, float)):
            return False
        return (time.monotonic() - float(last_success)) <= float(policy.stale_after_s)

    def _endpoint_family_next_retry_mono(self, family: str) -> float | None:
        """Return the current monotonic retry/cache deadline for an endpoint family."""

        next_retry = self._endpoint_family_state(family).next_retry_mono
        if not isinstance(next_retry, (int, float)):
            return None
        return float(next_retry)

    @staticmethod
    def _endpoint_family_status_from_error(err: BaseException | None) -> int | None:
        if isinstance(err, aiohttp.ClientResponseError):
            return int(err.status)
        if isinstance(err, InvalidPayloadError):
            return int(err.status) if isinstance(err.status, int) else None
        return None

    @staticmethod
    def _retry_after_delay(err: Exception) -> float | None:
        """Return a Retry-After delay in seconds when an HTTP error provides one."""

        return retry_after_delay(err)

    def _endpoint_family_backoff_delay(
        self,
        family: str,
        consecutive_failures: int,
    ) -> float:
        policy = self._endpoint_family_policy(family)
        if policy is None or not policy.failure_backoff_schedule_s:
            return 0.0
        delay = policy.failure_delay(consecutive_failures)
        return delay * random.uniform(1.0, 1.1)

    def _endpoint_family_failure_is_cooldown_worthy(
        self,
        family: str,
        err: Exception,
    ) -> bool:
        status = self._endpoint_family_status_from_error(err)
        if isinstance(err, (InvalidPayloadError, OptionalEndpointUnavailable)):
            return True
        if status is not None:
            if status in (406, 429) or status >= 500:
                return True
            policy = self._endpoint_family_policy(family)
            return bool(policy and policy.optional and status in (401, 403, 404))
        if isinstance(err, (aiohttp.ClientError, asyncio.TimeoutError)):
            return True
        return True

    def _record_endpoint_family_transition(
        self,
        family: str,
        *,
        previous_failure_active: bool,
        previous_support_state: str,
        health: EndpointFamilyHealth,
        status: int | None = None,
        delay_s: float | None = None,
    ) -> None:
        site = redact_site_id(self.site_id)
        if (
            previous_support_state != "suppressed"
            and health.support_state == "suppressed"
        ):
            _LOGGER.info(
                "Endpoint family %s suppressed for site %s after repeated failures (status=%s, retry_in_s=%s)",
                family,
                site,
                status,
                round(delay_s, 1) if isinstance(delay_s, (int, float)) else None,
            )
            return
        if not previous_failure_active and health.cooldown_active:
            _LOGGER.info(
                "Endpoint family %s entered cooldown for site %s (status=%s, retry_in_s=%s)",
                family,
                site,
                status,
                round(delay_s, 1) if isinstance(delay_s, (int, float)) else None,
            )
            return
        if (
            (previous_failure_active or previous_support_state == "suppressed")
            and not health.cooldown_active
            and health.support_state in {"unknown", "supported"}
        ):
            _LOGGER.info(
                "Endpoint family %s recovered for site %s",
                family,
                site,
            )

    def _note_endpoint_family_success(
        self,
        family: str,
        *,
        success_ttl_s: float | None = None,
    ) -> None:
        policy = self._endpoint_family_policy(family)
        if policy is None:
            return
        health = self._endpoint_family_state(family)
        previous_failure_active = health.consecutive_failures > 0
        previous_support_state = health.support_state
        now_mono = time.monotonic()
        now_utc = dt_util.utcnow()
        ttl = policy.success_ttl_s if success_ttl_s is None else success_ttl_s
        if policy.success_jitter_s and ttl and success_ttl_s is None:
            ttl += random.uniform(0.0, policy.success_jitter_s)
        health.request_count += 1
        health.last_request_utc = now_utc
        had_retry = self._has_persistent_failure(health)
        health.consecutive_failures = 0
        health.last_status = None
        health.transport_failure = False
        health.last_error = None
        health.last_success_mono = now_mono
        health.last_success_utc = now_utc
        health.cooldown_active = False
        if policy.support_state_on_success or previous_support_state == "suppressed":
            health.support_state = "supported"
        if isinstance(ttl, (int, float)) and ttl > 0:
            health.next_retry_mono = now_mono + float(ttl)
            try:
                health.next_retry_utc = now_utc + timedelta(seconds=float(ttl))
            except Exception:
                health.next_retry_utc = None
        else:
            health.next_retry_mono = None
            health.next_retry_utc = None
        if had_retry:
            self.discovery_snapshot.schedule_save(reuse_inventory=True)
        self._record_endpoint_family_transition(
            family,
            previous_failure_active=previous_failure_active,
            previous_support_state=previous_support_state,
            health=health,
        )

    def _note_endpoint_family_failure(self, family: str, err: Exception) -> bool:
        policy = self._endpoint_family_policy(family)
        if policy is None or not self._endpoint_family_failure_is_cooldown_worthy(
            family, err
        ):
            return False
        health = self._endpoint_family_state(family)
        previous_failure_active = health.consecutive_failures > 0
        previous_support_state = health.support_state
        now_utc = dt_util.utcnow()
        now_mono = time.monotonic()
        # Uncached tariff reads wrap client failures. Access-denied subclasses
        # must retain their own meaning even when chained from a client error.
        cause = err.__cause__ if type(err) is OptionalEndpointUnavailable else err
        status = self._endpoint_family_status_from_error(cause)
        health.request_count += 1
        health.last_request_utc = now_utc
        health.consecutive_failures += 1
        health.last_failure_utc = now_utc
        had_retry = self._has_persistent_failure(health)
        health.last_status = status
        health.transport_failure = is_transport_failure(cause)
        health.last_error = redact_text(err, site_ids=(self.site_id,))
        delay = self._endpoint_family_backoff_delay(family, health.consecutive_failures)
        if policy.retry_first_disconnect_early:
            delay = site_read_delay(cause, health.consecutive_failures, delay)
        # Provider outages do not establish that a site lacks a feature.
        transient = transient_failure(health)
        if transient:
            # Preserve the normal rate-limit window, including slower VPP reads.
            cap = (
                900.0
                if status == 429
                else transient_backoff_delay(health.consecutive_failures)
            )
            delay = min(delay, cap)
            if health.support_state == "suppressed":
                health.support_state = "unknown"
        retry_after_delay = self._retry_after_delay(err)
        if retry_after_delay is not None:
            delay = max(delay, retry_after_delay)
        if (
            policy.preserve_failure_cooldown
            and health.cooldown_active
            and health.next_retry_mono is not None
        ):
            delay = max(delay, health.next_retry_mono - now_mono)
        if (
            not transient
            and policy.suppress_after_failures is not None
            and (health.consecutive_failures >= int(policy.suppress_after_failures))
        ):
            health.support_state = "suppressed"
            if policy.max_backoff_s is not None:
                delay = max(delay, float(policy.max_backoff_s))
        health.cooldown_active = True
        health.next_retry_mono = now_mono + delay
        try:
            health.next_retry_utc = now_utc + timedelta(seconds=delay)
        except Exception:
            health.next_retry_utc = None
        self._endpoint_failure_history.append(
            {
                "family": family,
                "failed_utc": now_utc.isoformat(),
                "status": status,
                "reason": health.last_error,
                "retry_utc": (
                    health.next_retry_utc.isoformat()
                    if isinstance(health.next_retry_utc, datetime)
                    else None
                ),
            }
        )
        del self._endpoint_failure_history[:-ENDPOINT_FAILURE_HISTORY_LIMIT]
        if had_retry or self._has_persistent_failure(health):
            self.discovery_snapshot.schedule_save(reuse_inventory=True)
        self._record_endpoint_family_transition(
            family,
            previous_failure_active=previous_failure_active,
            previous_support_state=previous_support_state,
            health=health,
            status=status,
            delay_s=delay,
        )
        return True

    @property
    def phase_timings(self) -> dict[str, float]:
        """Return the most recent phase timings."""
        return dict(self._phase_timings)

    @property
    def bootstrap_phase_timings(self) -> dict[str, float]:
        """Return the most recent bootstrap timings."""
        return dict(getattr(self, "_bootstrap_phase_timings", {}) or {})

    @property
    def warmup_phase_timings(self) -> dict[str, float]:
        """Return the most recent startup warmup timings."""
        return dict(getattr(self, "_warmup_phase_timings", {}) or {})

    @property
    def deferred_evse_warmup_phase_timings(self) -> dict[str, float]:
        """Return request and stage timings after a delayed core response."""
        return self.refresh_runner.deferred_evse_warmup_timings()

    def begin_warmup_tracking(self) -> None:
        """Begin reporting this startup warmup in entry diagnostics."""
        self._warmup_in_progress = True
        self._warmup_last_error = None

    def finish_warmup_tracking(self, timings: dict[str, float]) -> None:
        """Complete warmup diagnostics with the timings acquired so far."""
        self._warmup_in_progress = False
        self._warmup_phase_timings = timings

    def record_warmup_failure(self, message: str) -> None:
        """Record a redacted error from startup warmup."""
        self._warmup_last_error = message

    @property
    def startup_power_phase_timings(self) -> dict[str, float]:
        """Return startup power acquisition timings."""
        return dict(getattr(self, "_startup_power_phase_timings", {}) or {})

    @property
    def setup_phase_timings(self) -> dict[str, float]:
        """Return full config-entry setup phase timings."""
        return dict(getattr(self, "_setup_phase_timings", {}) or {})

    @property
    def setup_milestones(self) -> dict[str, float]:
        """Return elapsed startup milestone times."""
        return dict(getattr(self, "_setup_milestones", {}) or {})

    @property
    def _summary_cache(
        self,
    ) -> tuple[float, list[dict[str, object]], float] | None:
        """Legacy access to the summary cache tuple."""
        summary = getattr(self, "summary", None)
        if summary is None:
            return getattr(self, "_compat_summary_cache", None)
        return getattr(summary, "_cache", None)

    @_summary_cache.setter
    def _summary_cache(
        self, value: tuple[float, list[dict[str, object]], float] | None
    ) -> None:
        summary = getattr(self, "summary", None)
        if summary is None:
            self.__dict__["_compat_summary_cache"] = value
            return
        setattr(summary, "_cache", value)

    @property
    def _summary_ttl(self) -> float:
        """Legacy access to the current summary TTL."""
        summary = getattr(self, "summary", None)
        if summary is None:
            return getattr(self, "_compat_summary_ttl", 0.0)
        return float(summary.ttl)

    @_summary_ttl.setter
    def _summary_ttl(self, value: float) -> None:
        summary = getattr(self, "summary", None)
        if summary is None:
            self.__dict__["_compat_summary_ttl"] = value
            return
        self.summary._ttl = value

    @property
    def _session_history_cache_ttl(self) -> float | None:
        """Expose the session history TTL for diagnostics/tests."""
        fallback = self.__dict__.get("_session_history_cache_ttl_value")
        session_history = self.__dict__.get("session_history")
        if session_history is None:
            return float(fallback) if isinstance(fallback, (int, float)) else None
        value = getattr(session_history, "cache_ttl", fallback)
        return float(value) if isinstance(value, (int, float)) else None

    @_session_history_cache_ttl.setter
    def _session_history_cache_ttl(self, value: float | None) -> None:
        self._session_history_cache_ttl_value = value
        if hasattr(self, "session_history") and hasattr(
            self.session_history, "cache_ttl"
        ):
            self.session_history.cache_ttl = value

    @property
    def nominal_voltage(self) -> int:
        """Configured/default nominal voltage used when API voltage is missing."""
        return int(self._nominal_v)

    def preferred_nominal_voltage(self) -> int:
        """Best available nominal voltage (API-derived when available)."""
        discovered = self._preferred_operating_voltage()
        if discovered is not None:
            return discovered
        return int(self._nominal_v)

    def _preferred_operating_voltage(self) -> int | None:
        return preferred_operating_voltage(self._operating_v.values())

    def _seed_nominal_voltage_option_from_api(self) -> None:
        if self.config_entry is None:
            return

        options = dict(getattr(self.config_entry, "options", {}) or {})
        configured = coerce_nominal_voltage(options.get(OPT_NOMINAL_VOLTAGE))
        if configured is not None:
            self._nominal_v = configured
            return

        discovered = self._preferred_operating_voltage()
        if discovered is None:
            return

        options[OPT_NOMINAL_VOLTAGE] = discovered
        self._nominal_v = discovered
        try:
            self.hass.config_entries.async_update_entry(
                self.config_entry, options=options
            )
        except Exception:  # noqa: BLE001
            _LOGGER.debug(
                "Failed to persist API-derived nominal voltage", exc_info=True
            )

    def _schedule_session_enrichment(
        self,
        serials: Iterable[str],
        day_local: datetime,
        *,
        max_cache_age: float | None = None,
    ) -> None:
        if max_cache_age is None:
            self.evse_runtime.schedule_session_enrichment(serials, day_local)
            return
        self.evse_runtime.schedule_session_enrichment(
            serials,
            day_local,
            max_cache_age=max_cache_age,
        )

    async def _async_enrich_sessions(
        self,
        serials: Iterable[str],
        day_local: datetime,
        *,
        in_background: bool,
        max_cache_age: float | None = None,
    ) -> dict[str, list[dict[str, object]]]:
        if max_cache_age is None:
            return await self.evse_runtime.async_enrich_sessions(
                serials,
                day_local,
                in_background=in_background,
            )
        return await self.evse_runtime.async_enrich_sessions(
            serials,
            day_local,
            in_background=in_background,
            max_cache_age=max_cache_age,
        )

    def _sum_session_energy(self, sessions: list[dict[str, object]]) -> float:
        return self.evse_runtime.sum_session_energy(sessions)

    @staticmethod
    def _session_history_day(
        payload: dict[str, object], day_local_default: datetime
    ) -> datetime:
        return EvseRuntime.session_history_day(payload, day_local_default)

    def _session_history_soft_ttl(self, payload: dict[str, object]) -> float:
        cache_ttl = self._session_history_cache_ttl
        base_ttl = float(cache_ttl or DEFAULT_SESSION_HISTORY_INTERVAL_MIN * 60)
        if payload.get("actual_charging") or payload.get("charging"):
            return min(base_ttl, SESSION_HISTORY_ACTIVE_SOFT_TTL_S)

        session_end = helper_coerce_optional_int(payload.get("session_end"))
        if session_end is not None:
            try:
                recent_stop_age = max(0.0, time.time() - float(session_end))
            except Exception:
                recent_stop_age = None
            if (
                recent_stop_age is not None
                and recent_stop_age <= SESSION_HISTORY_RECENT_STOP_WINDOW_S
            ):
                return min(base_ttl, SESSION_HISTORY_RECENT_STOP_SOFT_TTL_S)
        return base_ttl

    def _session_history_hard_ttl(self, payload: dict[str, object]) -> float:
        cache_ttl = self._session_history_cache_ttl
        base_ttl = float(cache_ttl or DEFAULT_SESSION_HISTORY_INTERVAL_MIN * 60)
        soft_ttl = self._session_history_soft_ttl(payload)
        if soft_ttl < base_ttl:
            return base_ttl
        return max(base_ttl, soft_ttl + SESSION_HISTORY_IDLE_HARD_TTL_GRACE_S)

    def _session_history_prioritize_inline_refresh(
        self, payload: dict[str, object]
    ) -> bool:
        cache_ttl = self._session_history_cache_ttl
        base_ttl = float(cache_ttl or DEFAULT_SESSION_HISTORY_INTERVAL_MIN * 60)
        return self._session_history_soft_ttl(payload) < base_ttl

    async def _async_fetch_sessions_today(
        self,
        sn: str,
        *,
        day_local: datetime | None = None,
        max_cache_age: float | None = None,
    ) -> list[dict[str, object]]:
        return await self.evse_runtime.async_fetch_sessions_today(
            sn,
            day_local=day_local,
            max_cache_age=max_cache_age,
        )

    @staticmethod
    def _normalize_serials(serials: Iterable[str] | None) -> set[str]:
        return EvseRuntime.normalize_serials(serials)

    def _retained_session_history_days(
        self, keep_day_keys: Iterable[str] | None = None
    ) -> set[str]:
        return self.evse_runtime.retained_session_history_days(keep_day_keys)

    def _prune_session_history_cache_shim(
        self,
        *,
        active_serials: Iterable[str] | None,
        keep_day_keys: Iterable[str] | None = None,
    ) -> None:
        self.evse_runtime.prune_session_history_cache_shim(
            active_serials=active_serials,
            keep_day_keys=keep_day_keys,
        )

    def _set_session_history_cache_shim_entry(
        self,
        serial: str,
        day_key: str,
        sessions: list[dict[str, object]],
    ) -> None:
        self.evse_runtime.set_session_history_cache_shim_entry(
            serial,
            day_key,
            sessions,
        )

    def _prune_serial_runtime_state(self, active_serials: Iterable[str]) -> set[str]:
        return self.evse_runtime.prune_serial_runtime_state(active_serials)

    def _prune_runtime_caches(
        self,
        *,
        active_serials: Iterable[str],
        keep_day_keys: Iterable[str] | None = None,
    ) -> None:
        self.evse_runtime.prune_runtime_caches(
            active_serials=active_serials,
            keep_day_keys=keep_day_keys,
        )

    def cleanup_runtime_state(self) -> tuple[asyncio.Future[Any], ...]:
        """Cancel runtime work and release caches/listeners.

        Return cancelled asyncio tasks so the async unload path can wait for
        their cancellation handlers to finish before closing the client.
        """

        self._stop_runtime_publication()
        cancelled_tasks: list[asyncio.Future[Any]] = []

        def _task_done(task: object) -> bool:
            done = getattr(task, "done", None)
            return callable(done) and done() is True

        if self._warmup_task is not None:
            if not _task_done(self._warmup_task):
                self._warmup_task.cancel()
                cancelled_tasks.append(self._warmup_task)
            self._warmup_task = None
        entry_background_tasks = getattr(self, "_entry_background_tasks", None)
        for task in tuple(entry_background_tasks or ()):
            if not _task_done(task):
                task.cancel()
                cancelled_tasks.append(task)
        if entry_background_tasks is not None:
            entry_background_tasks.clear()
        self._startup_power_task = None
        grid_profile_metadata_task = getattr(self, "_grid_profile_metadata_task", None)
        if grid_profile_metadata_task is not None:
            if not _task_done(grid_profile_metadata_task):
                grid_profile_metadata_task.cancel()
                if isinstance(grid_profile_metadata_task, asyncio.Future):
                    cancelled_tasks.append(grid_profile_metadata_task)
            self._grid_profile_metadata_task = None
        if self._battery_profile_recovery_restore_task is not None:
            if not _task_done(self._battery_profile_recovery_restore_task):
                self._battery_profile_recovery_restore_task.cancel()
                cancelled_tasks.append(self._battery_profile_recovery_restore_task)
            self._battery_profile_recovery_restore_task = None
        self.evse_runtime.invalidate_amp_restart_intents()
        for task in list(self._amp_restart_tasks.values()):
            if task is not None and not _task_done(task):
                task.cancel()
                if isinstance(task, asyncio.Future):
                    cancelled_tasks.append(task)
        self._amp_restart_tasks.clear()
        auto_resume_tasks = getattr(self, "_auto_resume_tasks", None)
        for task in tuple((auto_resume_tasks or {}).values()):
            if not _task_done(task):
                task.cancel()
                cancelled_tasks.append(task)
        if auto_resume_tasks is not None:
            auto_resume_tasks.clear()
        if self._streaming_stop_task is not None:
            if not _task_done(self._streaming_stop_task):
                self._streaming_stop_task.cancel()
                cancelled_tasks.append(self._streaming_stop_task)
            self._streaming_stop_task = None
        auth_refresh = self.auth_refresh_runtime
        auth_task = auth_refresh.cancel_pending_refresh()
        if auth_task is not None:
            auth_refresh.clear_auth_refresh_task(auth_task)
            cancelled_tasks.append(auth_task)
        self._clear_backoff_timer()
        status_health = self.__dict__.get("_evse_status_health")
        if status_health is not None:
            status_health.stop()
        for task in list(self._backoff_refresh_tasks):
            if not _task_done(task):
                task.cancel()
                if isinstance(task, asyncio.Future):
                    cancelled_tasks.append(task)
        self._backoff_refresh_tasks.clear()
        self._backoff_until = None
        clear_streaming_state = getattr(self, "_clear_streaming_state", None)
        if callable(clear_streaming_state):
            clear_streaming_state()
        snapshot_save_task = self.discovery_snapshot.cancel_pending_save()
        if isinstance(snapshot_save_task, asyncio.Future):
            cancelled_tasks.append(snapshot_save_task)
        session_manager = getattr(self, "session_history", None)
        if session_manager is not None and hasattr(session_manager, "clear"):
            enrichment_tasks = tuple(getattr(session_manager, "_enrichment_tasks", ()))
            session_manager.clear()
            cancelled_tasks.extend(
                task for task in enrichment_tasks if isinstance(task, asyncio.Future)
            )
        export_limit_runtime = getattr(self, "export_limit_runtime", None)
        if export_limit_runtime is not None:
            export_task = export_limit_runtime.stop()
            if export_task is not None:
                cancelled_tasks.append(export_task)
        grid_profile_runtime = getattr(self, "grid_profile_runtime", None)
        cancel_grid_profile_pending = getattr(
            grid_profile_runtime, "cancel_pending_refresh", None
        )
        if callable(cancel_grid_profile_pending):
            cancel_grid_profile_pending()
        self._session_history_cache_shim.clear()
        self._prune_runtime_caches(active_serials=(), keep_day_keys=())
        self._topology_listeners.clear()
        return tuple(cancelled_tasks)

    async def async_cleanup_runtime_state(self) -> bool:
        """Cancel entry work and report whether it stopped before shutdown."""

        cancelled_tasks = self.cleanup_runtime_state()
        export_limit_runtime = getattr(self, "export_limit_runtime", None)
        if export_limit_runtime is not None:
            await export_limit_runtime.async_wait_for_intent_transactions()
        energy = self.__dict__.get("energy")
        if isinstance(energy, EnergyManager):
            await energy.async_wait_for_directional_battery_save()
        if cancelled_tasks:
            done, pending = await asyncio.wait(
                cancelled_tasks,
                timeout=RUNTIME_CLEANUP_TIMEOUT_S,
            )
            if done:
                await asyncio.gather(*done, return_exceptions=True)
            if pending:
                _LOGGER.warning(
                    "Timed out waiting for %s Enphase runtime task(s) to stop",
                    len(pending),
                )
                return False
        if self.discovery_snapshot.endpoint_retry_save_pending:
            await self.discovery_snapshot.async_save()
        return True

    @staticmethod
    def _persistent_endpoint_status(status: object) -> TypeGuard[int]:
        return type(status) is int and (status == 429 or 500 <= status < 600)

    def _has_persistent_failure(self, health: EndpointFamilyHealth) -> bool:
        return health.transport_failure or self._persistent_endpoint_status(
            health.last_status
        )

    def _retry_families(self) -> list[str]:
        return [
            family
            for family, policy in self._endpoint_family_policies.items()
            if policy.failure_backoff_schedule_s
        ]

    def endpoint_retry_snapshot(self) -> dict[str, object]:
        """Export only independent provider deadlines for this entry."""
        return {
            family: retry
            for family in self._retry_families()
            if (retry := self._endpoint_retry(family)) is not None
        }

    def _endpoint_retry(self, family: str) -> dict[str, object] | None:
        health = self._endpoint_family_health.get(family)
        if (
            health is None
            or not health.cooldown_active
            or health.next_retry_utc is None
            or not self._has_persistent_failure(health)
        ):
            return None
        return {
            "status": "transport" if health.transport_failure else health.last_status,
            "support_state": health.support_state,
            "failures": health.consecutive_failures,
            "until": health.next_retry_utc.isoformat(),
        }

    def restore_endpoint_retry(
        self, saved: object, *, legacy_grid_profile: bool = False
    ) -> None:
        """Restore only transient provider failures, never credentials or access."""
        if isinstance(saved, dict):
            families = (
                (
                    ACTIVATION_GRID_PROFILE_FAMILY,
                    ACTIVATION_GRID_PROFILE_RECORD_FAMILY,
                    ACTIVATION_GRID_PROFILE_CATALOG_FAMILY,
                )
                if legacy_grid_profile
                else self._retry_families()
            )
            for family in families:
                retry = saved.get(family)
                if isinstance(retry, dict):
                    if legacy_grid_profile:
                        retry = {"support_state": "unknown", **retry}
                    self._restore_endpoint_family(family, retry)

    def _restore_endpoint_family(self, family: str, saved: dict[str, object]) -> None:
        status, failures, until = (
            saved.get("status"),
            saved.get("failures"),
            saved.get("until"),
        )
        support = saved.get("support_state")
        if (
            (status != "transport" and not self._persistent_endpoint_status(status))
            or support not in ("unknown", "supported", "suppressed")
            or type(failures) is not int
            or failures < 1
            or not isinstance(until, str)
        ):
            return
        try:
            deadline = datetime.fromisoformat(until)
        except ValueError:
            return
        if deadline.tzinfo is None:
            return
        self._endpoint_family_state(family).restore_retry(
            deadline,
            status=status if isinstance(status, int) else None,
            failures=failures,
            support_state=str(support),
        )

    def capture_reload_cooldowns(self) -> ReloadCooldowns:
        """Preserve active read admission across coordinator replacement."""
        timeseries = self.__dict__.get("evse_timeseries")
        energy = self.__dict__.get("energy")
        return ReloadCooldowns(
            cloud_until=self._backoff_until,
            endpoints=tuple(
                (family, cooldown)
                for family, health in self._endpoint_family_health.items()
                if health.cooldown_active
                and (
                    cooldown := ReadCooldown.active(
                        health.next_retry_mono, health.consecutive_failures
                    )
                )
                is not None
            ),
            schedule_reads=self.schedule_sync.capture_read_cooldowns(),
            scheduler=ReadCooldown.active(
                self._scheduler_backoff_until, self._scheduler_failures
            ),
            auth_settings=ReadCooldown.active(
                self._auth_settings_backoff_until, self._auth_settings_failures
            ),
            summary=self.summary.capture_cooldown(),
            charger_status=self.evse_status_health.capture_handoff(),
            session_history=self.session_history.capture_cooldown(),
            site_energy=(
                energy.capture_site_energy_cooldown() if energy is not None else None
            ),
            timeseries=timeseries.capture_cooldowns() if timeseries is not None else (),
            charger_config=self.evse_runtime.capture_config_cooldowns(),
        )

    def restore_reload_cooldowns(self, cooldowns: ReloadCooldowns) -> None:
        """Reinstate provider deadlines without reusing runtime state."""
        now = time.monotonic()
        if cooldowns.cloud_until is not None and cooldowns.cloud_until > now:
            self._backoff_until = cooldowns.cloud_until
            self._schedule_backoff_timer(cooldowns.cloud_until - now)
        for family, family_cooldown in cooldowns.endpoints:
            health = self._endpoint_family_state(family)
            health.consecutive_failures = family_cooldown.failures
            health.next_retry_mono = family_cooldown.until
            health.next_retry_utc = family_cooldown.utc_deadline
            health.cooldown_active = True
        self.schedule_sync.restore_read_cooldowns(cooldowns.schedule_reads)
        if cooldown := cooldowns.scheduler:
            self._scheduler_available = False
            self._scheduler_failures = cooldown.failures
            self._scheduler_backoff_until = cooldown.until
            self._scheduler_backoff_ends_utc = cooldown.utc_deadline
        if cooldown := cooldowns.auth_settings:
            self._auth_settings_available = False
            self._auth_settings_failures = cooldown.failures
            self._auth_settings_backoff_until = cooldown.until
            self._auth_settings_backoff_ends_utc = cooldown.utc_deadline
        if cooldown := cooldowns.summary:
            self.summary.restore_cooldown(cooldown)
        if cooldowns.charger_status is not None:
            self.evse_status_health.restore_handoff(cooldowns.charger_status)
        if cooldown := cooldowns.session_history:
            self.session_history.restore_cooldown(cooldown)
        if cooldown := cooldowns.site_energy:
            self.energy.restore_site_energy_cooldown(cooldown)
        if cooldowns.timeseries:
            self.evse_timeseries.restore_cooldowns(cooldowns.timeseries)
        self.evse_runtime.restore_config_cooldowns(cooldowns.charger_config)

    @property
    def cloud_retry_delay(self) -> float:
        """Return time remaining before cloud reads can resume."""
        return max(0.0, (self._backoff_until or 0.0) - time.monotonic())

    async def async_quiesce_for_reload(self) -> bool:
        """Stop entry background work while retaining cached runtime state."""

        self.mark_runtime_stopped()
        energy = self.__dict__.get("energy")
        if isinstance(energy, EnergyManager):
            # A poll holding the refresh lock can be waiting for this write.
            await energy.async_wait_for_directional_battery_save()
        current_task = asyncio.current_task()
        cancelled_tasks: set[asyncio.Future[Any]] = set()
        quiesced = True

        def _cancel(task: object) -> None:
            if (
                isinstance(task, asyncio.Future)
                and task is not current_task
                and not task.done()
            ):
                task.cancel()
                cancelled_tasks.add(task)

        self.evse_runtime.invalidate_amp_restart_intents()
        for task in tuple(self._amp_restart_tasks.values()):
            _cancel(task)

        reload_task_attrs = {
            attr_name: getattr(self, attr_name, None)
            for attr_name in (
                "_warmup_task",
                "_startup_power_task",
                "_grid_profile_metadata_task",
            )
        }
        for task in reload_task_attrs.values():
            _cancel(task)

        entry_background_tasks = getattr(self, "_entry_background_tasks", None)
        for task in tuple(entry_background_tasks or ()):
            _cancel(task)

        session_manager = getattr(self, "session_history", None)
        enrichment_tasks = getattr(session_manager, "_enrichment_tasks", None)
        for task in tuple(enrichment_tasks or ()):
            _cancel(task)

        pending: set[asyncio.Future[Any]] = set()
        if cancelled_tasks:
            done, pending = await asyncio.wait(
                cancelled_tasks,
                timeout=RUNTIME_CLEANUP_TIMEOUT_S,
            )
            if done:
                await asyncio.gather(*done, return_exceptions=True)
            if pending:
                quiesced = False
                _LOGGER.warning(
                    "Timed out waiting for %s Enphase reload task(s) to stop",
                    len(pending),
                )

        for attr_name, task in reload_task_attrs.items():
            if task not in pending and getattr(self, attr_name, None) is task:
                setattr(self, attr_name, None)
        if entry_background_tasks is not None:
            entry_background_tasks.difference_update(
                task for task in tuple(entry_background_tasks) if task not in pending
            )
        if enrichment_tasks is not None:
            enrichment_tasks.difference_update(
                task for task in tuple(enrichment_tasks) if task not in pending
            )

        try:
            async with asyncio.timeout(RUNTIME_CLEANUP_TIMEOUT_S):
                async with self._refresh_lock:
                    pass
        except TimeoutError:
            quiesced = False
            _LOGGER.warning(
                "Timed out waiting for the active Enphase refresh to stop before reload"
            )
        return quiesced

    def track_entry_background_task(self, task: object) -> None:
        """Track config-entry background work for pre-client-close cancellation."""

        if not isinstance(task, asyncio.Future) or task.done():
            return
        if not self.runtime_active:
            task.cancel()
            return
        self._entry_background_tasks.add(task)
        task.add_done_callback(self._entry_background_tasks.discard)

    @_typed_callback
    def async_add_topology_listener(
        self, update_callback: Callable[[], None]
    ) -> Callable[[], None]:
        """Listen for topology-only changes."""
        self._topology_listeners.append(update_callback)

        @_typed_callback
        def _remove_listener() -> None:
            if update_callback in self._topology_listeners:
                self._topology_listeners.remove(update_callback)

        return _remove_listener

    def topology_snapshot(self) -> CoordinatorTopologySnapshot:
        """Return the latest cached topology snapshot."""
        return self.inventory_runtime.topology_snapshot()

    def gateway_inventory_summary(self) -> dict[str, object]:
        source = self.inventory_runtime._gateway_inventory_summary_marker()
        summary = getattr(self, "_gateway_inventory_summary_cache", {}) or {}
        if source != self._gateway_inventory_summary_source:
            summary = self.inventory_runtime._build_gateway_inventory_summary()
            self._gateway_inventory_summary_cache = summary
            self._gateway_inventory_summary_source = source
        return dict(summary)

    def microinverter_inventory_summary(self) -> dict[str, object]:
        source = self.inventory_runtime._microinverter_inventory_summary_marker()
        summary = getattr(self, "_microinverter_inventory_summary_cache", {}) or {}
        if source != self._microinverter_inventory_summary_source:
            summary = self.inventory_runtime._build_microinverter_inventory_summary()
            self._microinverter_inventory_summary_cache = summary
            self._microinverter_inventory_summary_source = source
        return dict(summary)

    def heatpump_inventory_summary(self) -> dict[str, object]:
        source = self.inventory_runtime._heatpump_inventory_summary_marker()
        summary = getattr(self, "_heatpump_inventory_summary_cache", {}) or {}
        if source != self._heatpump_inventory_summary_source:
            summary = self.inventory_runtime._build_heatpump_inventory_summary()
            self._heatpump_inventory_summary_cache = summary
            self._heatpump_inventory_summary_source = source
        return dict(summary)

    def heatpump_type_summary(self, device_type: str) -> dict[str, object]:
        try:
            normalized = str(device_type).strip().upper()
        except Exception:  # noqa: BLE001
            normalized = ""
        source = self.inventory_runtime._heatpump_inventory_summary_marker()
        summaries = getattr(self, "_heatpump_type_summaries_cache", {}) or {}
        if source != self._heatpump_type_summaries_source or (
            normalized and normalized not in summaries
        ):
            summaries = self.inventory_runtime._build_heatpump_type_summaries()
            self._heatpump_type_summaries_cache = summaries
            self._heatpump_type_summaries_source = source
        summary = summaries.get(normalized, {})
        return dict(summary) if isinstance(summary, dict) else {}

    def _current_topology_snapshot(self) -> CoordinatorTopologySnapshot:
        return self.inventory_runtime._current_topology_snapshot()

    @_typed_callback
    def _notify_topology_listeners(self) -> None:
        self.inventory_runtime._notify_topology_listeners()

    @_typed_callback
    def _refresh_cached_topology(self) -> bool:
        return self.inventory_runtime._refresh_cached_topology()

    @_typed_callback
    def _begin_topology_refresh_batch(self) -> None:
        self.inventory_runtime._begin_topology_refresh_batch()

    @_typed_callback
    def _end_topology_refresh_batch(self) -> bool:
        return self.inventory_runtime._end_topology_refresh_batch()

    _snapshot_compatible_value = staticmethod(snapshot_compatible_value)

    _snapshot_bool = staticmethod(coerce_snapshot_bool)

    @staticmethod
    def _snapshot_text(value: object) -> str | None:
        if value is None:
            return None
        try:
            text = str(value).strip()
        except Exception:  # noqa: BLE001
            return None
        return text or None

    def _record_evse_transition_snapshot(
        self,
        serial: str,
        previous: dict[str, object] | None,
        current: dict[str, object],
    ) -> None:
        prev_status = self._snapshot_text(
            previous.get("connector_status") if isinstance(previous, dict) else None
        )
        cur_status = self._snapshot_text(current.get("connector_status"))
        if prev_status is None or cur_status is None or prev_status == cur_status:
            return

        snapshot = {
            "recorded_at_utc": dt_util.utcnow().isoformat(),
            "from_connector_status": prev_status,
            "to_connector_status": cur_status,
            "charging": self._snapshot_bool(current.get("charging")),
            "previous_charging": self._snapshot_bool(
                previous.get("charging") if isinstance(previous, dict) else None
            ),
            "charge_mode": self._snapshot_text(current.get("charge_mode")),
            "charge_mode_source": self._snapshot_text(
                current.get("charge_mode_source")
            ),
            "charge_mode_pref": self._snapshot_text(current.get("charge_mode_pref")),
            "charge_mode_pref_source": self._snapshot_text(
                current.get("charge_mode_pref_source")
            ),
            "charging_level": helper_coerce_optional_int(current.get("charging_level")),
            "charging_level_source": self._snapshot_text(
                current.get("charging_level_source")
            ),
            "last_set_amps": helper_coerce_optional_int(self.last_set_amps.get(serial)),
            "green_battery_enabled": self._snapshot_bool(
                current.get("green_battery_enabled")
            ),
            "safe_limit_state": helper_coerce_optional_int(
                current.get("safe_limit_state")
            ),
            "schedule_type": self._snapshot_text(current.get("schedule_type")),
            "sampled_at_utc": self._snapshot_text(current.get("sampled_at_utc")),
            "fetched_at_utc": self._snapshot_text(current.get("fetched_at_utc")),
            "scheduler_available": self.scheduler_available,
            "scheduler_backoff_active": self.scheduler_backoff_active(),
        }

        history = list(self.evse_state._evse_transition_snapshots.get(serial, []))
        history.append(snapshot)
        self.evse_state._evse_transition_snapshots[serial] = history[-8:]

        _LOGGER.debug(
            "EVSE connector transition for charger %s: %s -> %s "
            "(charging=%s, charge_mode=%s[%s], preferred_mode=%s[%s], "
            "charging_level=%s[%s], green_battery_enabled=%s, safe_limit_state=%s, "
            "scheduler_available=%s, scheduler_backoff_active=%s)",
            self._debug_truncate_identifier(serial) or "[unknown]",
            prev_status,
            cur_status,
            snapshot["charging"],
            snapshot["charge_mode"],
            snapshot["charge_mode_source"],
            snapshot["charge_mode_pref"],
            snapshot["charge_mode_pref_source"],
            snapshot["charging_level"],
            snapshot["charging_level_source"],
            snapshot["green_battery_enabled"],
            snapshot["safe_limit_state"],
            snapshot["scheduler_available"],
            snapshot["scheduler_backoff_active"],
        )

    @staticmethod
    def charge_mode_resolution_parts(
        value: object,
    ) -> tuple[str | None, str | None]:
        """Read the preference and source from live or legacy mode data."""
        mode = None
        source = None
        if value is not None:
            mode = getattr(value, "mode", None)
            source = getattr(value, "source", None)
            if mode is None and source is None:
                mode = value
        return mode, source

    def startup_migrations_ready(self) -> bool:
        return self.device_inventory_ready

    @property
    def device_inventory_ready(self) -> bool:
        """Return whether the device inventory has been acquired."""
        return bool(getattr(self, "_devices_inventory_ready", False))

    def _publish_internal_state_update(self) -> None:
        self.publish_runtime_state_update("coordinator")

    async def async_ensure_system_dashboard_diagnostics(self) -> None:
        await self.inventory_runtime.async_ensure_system_dashboard_diagnostics()

    async def async_ensure_battery_status_diagnostics(self) -> None:
        """Ensure battery-status payloads exist for diagnostics exports."""

        if isinstance(getattr(self, "_battery_status_payload", None), dict):
            return
        await self.battery_runtime.async_refresh_battery_status(force=True)

    async def _async_refresh_hems_support_preflight(
        self, *, force: bool = False
    ) -> None:
        await self.heatpump_runtime.async_refresh_hems_support_preflight(force=force)

    async def async_ensure_heatpump_runtime_diagnostics(
        self, *, force: bool = False
    ) -> None:
        await self.heatpump_runtime.async_ensure_heatpump_runtime_diagnostics(
            force=force
        )

    async def async_start_startup_warmup(self) -> None:
        await self.refresh_runner.async_start_startup_warmup()

    @staticmethod
    def _copy_diagnostics_value(value: object) -> object:  # pragma: no cover
        return copy_diagnostics_value(value)

    @staticmethod
    def _debug_truncate_identifier(value: object) -> str | None:  # pragma: no cover
        """Return a short, non-reversible debug identifier."""
        return truncate_identifier(value)

    @staticmethod
    def _debug_sorted_keys(value: object) -> list[str]:  # pragma: no cover
        """Return sorted string keys from a mapping."""

        return payload_debug.debug_sorted_keys(value)

    @classmethod
    def _debug_field_keys(cls, members: object) -> list[str]:  # pragma: no cover
        """Return sorted field keys present across a list of mappings."""

        return payload_debug.debug_field_keys(members)

    @classmethod
    def _debug_payload_shape(
        cls, payload: object
    ) -> dict[str, object]:  # pragma: no cover
        """Return a payload-shape summary suitable for debug logging."""

        return payload_debug.debug_payload_shape(payload)

    @staticmethod
    def _debug_render_summary(summary: object) -> str:  # pragma: no cover
        """Serialize a debug summary into stable compact JSON."""

        return payload_debug.debug_render_summary(summary)

    def _debug_log_summary_if_changed(  # pragma: no cover - debug helper
        self,
        cache_key: str,
        label: str,
        summary: object,
    ) -> None:
        """Log a debug summary only when it changes."""

        if not _LOGGER.isEnabledFor(logging.DEBUG):
            return
        cached = self._debug_summary_log_cache.get(cache_key)
        if cached == summary:
            return
        self._debug_summary_log_cache[cache_key] = self._copy_diagnostics_value(summary)
        _LOGGER.debug("%s: %s", label, self._debug_render_summary(summary))

    def _debug_devices_inventory_summary(  # pragma: no cover - compatibility shim
        self,
        grouped: dict[str, dict[str, object]],
        ordered_keys: list[str],
    ) -> dict[str, object]:
        return self.inventory_runtime._debug_devices_inventory_summary(
            grouped, ordered_keys
        )

    def _debug_hems_inventory_summary(self) -> dict[str, object]:  # pragma: no cover
        return self.inventory_runtime._debug_hems_inventory_summary()

    def _debug_system_dashboard_summary(  # pragma: no cover - compatibility shim
        self,
        tree_payload: dict[str, object] | None,
        details_payloads: dict[str, dict[str, object]],
        type_summaries: dict[str, dict[str, object]],
        hierarchy_summary: dict[str, object],
    ) -> dict[str, object]:
        return self.inventory_runtime._debug_system_dashboard_summary(
            tree_payload,
            details_payloads,
            type_summaries,
            hierarchy_summary,
        )

    def _debug_evse_feature_flag_summary(self) -> dict[str, object]:  # pragma: no cover
        """Return a sanitized summary of EVSE feature-flag discovery."""

        return cast(
            dict[str, object],
            self.evse_feature_flags_runtime.debug_feature_flag_summary(),
        )

    def _debug_topology_summary(  # pragma: no cover - compatibility shim
        self, snapshot: CoordinatorTopologySnapshot
    ) -> dict[str, object]:
        return self.inventory_runtime._debug_topology_summary(snapshot)

    def _build_system_dashboard_summaries(  # pragma: no cover - compatibility shim
        self,
        tree_payload: dict[str, object] | None,
        details_payloads: dict[str, dict[str, object]],
    ) -> tuple[
        dict[str, dict[str, object]], dict[str, object], dict[str, dict[str, object]]
    ]:
        return sd_helpers.build_system_dashboard_summaries(
            tree_payload,
            details_payloads,
        )

    async def _async_refresh_system_dashboard(  # pragma: no cover - compatibility shim
        self, *, force: bool = False
    ) -> None:
        await self.inventory_runtime._async_refresh_system_dashboard(force=force)

    @staticmethod
    def _coerce_int(value: object, *, default: int = 0) -> int:  # pragma: no cover
        return helper_coerce_int(value, default=default)

    @staticmethod
    def coerce_int(value: object, *, default: int = 0) -> int:  # pragma: no cover
        return EnphaseCoordinator._coerce_int(value, default=default)

    @staticmethod
    def _normalize_iso_date(value: object) -> str | None:  # pragma: no cover
        return normalize_iso_date(value)

    def _inverter_start_date(self) -> str | None:  # pragma: no cover
        energy = getattr(self, "energy", None)
        return resolve_inverter_start_date(
            getattr(energy, "_site_energy_meta", None),
            getattr(self, "_inverter_data", None),
        )

    def _site_local_current_date(self) -> str:  # pragma: no cover
        return resolve_site_local_current_date(
            getattr(self, "_devices_inventory_payload", None),
            getattr(self, "_battery_timezone", None),
        )

    @property
    def site_timezone(self) -> str:
        """Use a reported site zone for schedules and tariffs, then Home Assistant."""
        return (
            self.battery_timezone
            or coerce_optional_text(self.inventory_state.cloud_metadata.get("timezone"))
            or self.hass.config.time_zone
            or "UTC"
        )

    def _site_timezone_name(self) -> str:
        return self.site_timezone

    def _directional_battery_site_timezone(self) -> str | None:
        if not site_battery_device_available(self):
            return None
        return self.battery_timezone or coerce_optional_text(
            self.inventory_state.cloud_metadata.get("timezone")
        )

    @staticmethod
    def _format_inverter_model_summary(model_counts: dict[str, int]) -> str | None:
        return InventoryRuntime._format_inverter_model_summary(model_counts)

    @staticmethod
    def _format_inverter_status_summary(summary_counts: dict[str, int]) -> str:
        return InventoryRuntime._format_inverter_status_summary(summary_counts)

    @staticmethod
    def _normalize_inverter_status(value: object) -> str:
        return InventoryRuntime._normalize_inverter_status(value)

    @staticmethod
    def _inverter_connectivity_state(  # pragma: no cover - compatibility shim
        summary_counts: dict[str, int],
    ) -> str | None:
        return InventoryRuntime._inverter_connectivity_state(summary_counts)

    @staticmethod
    def _parse_inverter_last_report(
        value: object,
    ) -> datetime | None:  # pragma: no cover
        return parse_inverter_last_report(value)

    def _merge_microinverter_type_bucket(self) -> None:  # pragma: no cover
        self.inventory_runtime._merge_microinverter_type_bucket()

    async def async_start_inverter_poll(self) -> None:
        """Keep hourly diagnostic batches off the routine coordinator path."""
        if self._inverter_poll_task is not None and not self._inverter_poll_task.done():
            self._inverter_poll_requested = True
            return
        # A fresh catalogue can add diagnostics mid-poll. Keep the full
        # acquisition under the inventory lock, outside the core update.
        self._inverter_poll_task = self.hass.async_create_background_task(
            self._async_publish_inverter_poll(), name="enphase_ev_inverter_diagnostics"
        )
        self.track_entry_background_task(self._inverter_poll_task)

    async def _async_publish_inverter_poll(self) -> None:
        started = time.monotonic()
        try:
            while True:
                self._inverter_poll_requested = False
                with request_metrics_scope("inverter_poll"):
                    try:
                        await self._async_refresh_inverters()
                    except Exception as err:  # noqa: BLE001 - optional inventory read
                        _LOGGER.debug(
                            "Background inverter poll failed (%s)", type(err).__name__
                        )
                        return
                # Never publish partial changes from an unfinished core refresh.
                async with self._refresh_lock:
                    self.publish_enrichment(
                        dict(self.data or {}), only_when_changed=True
                    )
                # Coalesce intervening polls and recheck cooldowns after the batch.
                if not (
                    self._inverter_poll_requested
                    and self.runtime_active
                    and self.inventory_runtime.inverters_refresh_due()
                ):
                    break
        finally:
            _LOGGER.debug(
                "Background inverter poll took %.3f seconds", time.monotonic() - started
            )

    async def _async_refresh_inverters(self) -> None:
        await self.inventory_runtime._async_refresh_inverters()

    def _heatpump_primary_device_uid(self) -> str | None:
        return self.heatpump_runtime._heatpump_primary_device_uid()

    def _heatpump_runtime_device_uid(self) -> str | None:
        return self.heatpump_runtime._heatpump_runtime_device_uid()

    async def _async_refresh_heatpump_runtime_state(
        self, *, force: bool = False
    ) -> None:
        await self.heatpump_runtime.async_refresh_heatpump_runtime_state(force=force)

    async def _async_refresh_heatpump_daily_consumption(
        self, *, force: bool = False
    ) -> None:
        await self.heatpump_runtime.async_refresh_heatpump_daily_consumption(
            force=force
        )

    def _heatpump_daily_window(self) -> tuple[str, str, str, tuple[str, str]] | None:
        return self.heatpump_runtime._heatpump_daily_window()

    _sum_optional_values = staticmethod(sum_optional_values)

    def _build_heatpump_daily_consumption_snapshot(
        self, split_payload: object, site_today_payload: object | None = None
    ) -> dict[str, object] | None:
        if site_today_payload is None:
            return self.heatpump_runtime._build_heatpump_daily_consumption_snapshot(
                split_payload
            )
        return self.heatpump_runtime._build_heatpump_daily_consumption_snapshot(
            split_payload,
            site_today_payload,
        )

    def _heatpump_member_for_uid(self, uid: object) -> dict[str, object] | None:
        return self.heatpump_runtime._heatpump_member_for_uid(uid)

    @classmethod
    def _heatpump_member_aliases(  # pragma: no cover - compatibility shim
        cls, member: dict[str, object] | None
    ) -> list[str]:
        return HeatpumpRuntime._heatpump_member_aliases(member)

    @classmethod
    def _heatpump_member_primary_id(
        cls, member: dict[str, object] | None
    ) -> str | None:
        return HeatpumpRuntime._heatpump_member_primary_id(member)

    @classmethod
    def _heatpump_member_parent_id(cls, member: dict[str, object] | None) -> str | None:
        return HeatpumpRuntime._heatpump_member_parent_id(member)

    def _heatpump_member_alias_map(self) -> dict[str, str]:
        return self.heatpump_runtime._heatpump_member_alias_map()

    def _heatpump_power_candidate_is_recommended(self, uid: str | None) -> bool:
        return self.heatpump_runtime._heatpump_power_candidate_is_recommended(uid)

    async def _async_refresh_heatpump_power(self, *, force: bool = False) -> None:
        await self.heatpump_runtime.async_refresh_heatpump_power(force=force)

    def _clear_current_power_consumption(self) -> None:
        self.current_power_runtime.clear()

    async def _async_refresh_current_power_consumption(
        self,
    ) -> None:  # pragma: no cover
        await self.current_power_runtime.async_refresh()

    def iter_inverter_serials(self) -> list[str]:
        return self.inventory_runtime.iter_inverter_serials()

    def inverter_array_members(self) -> Mapping[str, tuple[str, ...]]:
        """Return the current read-only array membership index."""
        return self.inventory_runtime.inverter_array_members()

    def inverter_power(self, members: tuple[str, ...]) -> InverterPower | None:
        return self.inventory_runtime.inverter_power(members)

    def inverter_power_received_mono(self, serial: str) -> float | None:
        """Return the acquisition clock for one inverter's power reading."""
        return cast(
            float | None,
            self._inverter_parameter_success_mono.get(serial, {}).get("power"),
        )

    @property
    def inverter_power_expiry_seconds(self) -> float:
        return (
            self._endpoint_family_policies["inverter_parameter_telemetry"].stale_after_s
            or 1800.0
        )

    def inverter_data(self, serial: str) -> dict[str, object] | None:
        return self.inventory_runtime.inverter_data(serial)

    @staticmethod
    def parse_type_identifier(
        identifier: object,
    ) -> tuple[str, str] | None:  # pragma: no cover
        return parse_type_identifier(identifier)

    def collect_site_metrics(self) -> dict[str, object]:
        return self.diagnostics.collect_site_metrics()

    def charge_mode_cache_snapshot(self) -> dict[str, str]:  # pragma: no cover
        """Return scheduler mode cache keyed by charger serial."""

        return {
            str(sn): str(value[0])
            for sn, value in self._charge_mode_cache.items()
            if value and value[0]
        }

    def session_history_diagnostics(self) -> dict[str, object]:
        """Return session-history cache and service diagnostics."""

        session_manager = getattr(self, "session_history", None)
        if session_manager is None:
            return {
                "cache_ttl_seconds": None,
                "cache_keys": 0,
                "interval_minutes": None,
                "in_progress": 0,
            }
        last_failure_utc = getattr(session_manager, "service_last_failure_utc", None)
        return {
            "available": getattr(session_manager, "service_available", None),
            "using_stale": getattr(session_manager, "service_using_stale", None),
            "failures": getattr(session_manager, "service_failures", None),
            "last_error": getattr(session_manager, "service_last_error", None),
            "last_failure_utc": (
                last_failure_utc.isoformat()
                if isinstance(last_failure_utc, datetime)
                else None
            ),
            "last_payload_signature": getattr(
                session_manager,
                "_service_last_payload_signature",
                None,
            ),
            "cache_ttl_seconds": session_manager.cache_ttl,
            "cache_keys": session_manager.cache_key_count,
            "cache_state_counts": getattr(
                session_manager,
                "cache_state_counts",
                lambda: None,
            )(),
            "interval_minutes": getattr(self, "_session_history_interval_min", None),
            "in_progress": session_manager.in_progress,
        }

    def evse_timeseries_diagnostics(self) -> dict[str, object]:
        """Return EVSE-timeseries cache and service diagnostics."""

        manager = getattr(self, "evse_timeseries", None)
        if manager is None:
            return {
                "cache_ttl_seconds": None,
                "daily_cache_days": [],
                "daily_cache_age_seconds": {},
                "lifetime_cache_age_seconds": None,
                "lifetime_serial_count": 0,
            }
        return cast(dict[str, object], manager.diagnostics())

    def scheduler_diagnostics(self) -> dict[str, object]:
        """Return scheduler availability and failure diagnostics."""

        backoff_ends = getattr(self, "_scheduler_backoff_ends_utc", None)
        if isinstance(backoff_ends, datetime):
            backoff_ends = backoff_ends.isoformat()
        return {
            "available": self.scheduler_available,
            "last_error": self.scheduler_last_error,
            "failures": getattr(self, "_scheduler_failures", None),
            "backoff_until_monotonic": getattr(self, "_scheduler_backoff_until", None),
            "backoff_ends_utc": backoff_ends,
        }

    def battery_diagnostics_payloads(self) -> dict[str, object]:
        """Return battery-related payload snapshots used by diagnostics."""

        return {
            "site_settings_payload": getattr(
                self, "_battery_site_settings_payload", None
            ),
            "profile_payload": getattr(self, "_battery_profile_payload", None),
            "settings_payload": getattr(self, "_battery_settings_payload", None),
            "status_payload": getattr(self, "_battery_status_payload", None),
            "grid_control_check_payload": getattr(
                self, "_grid_control_check_payload", None
            ),
            "grid_mode_status_payload": getattr(
                self, "_grid_mode_status_payload", None
            ),
            "grid_outage_context_payload": getattr(
                self, "_grid_outage_context_payload", None
            ),
            "dry_contacts_payload": getattr(
                self, "_dry_contact_settings_payload", None
            ),
            "backup_history_payload": getattr(
                self, "_battery_backup_history_payload", None
            ),
            "hems_devices_payload": getattr(self, "_hems_devices_payload", None),
            "devices_inventory_payload": getattr(
                self, "_devices_inventory_payload", None
            ),
        }

    def heatpump_runtime_diagnostics(self) -> dict[str, object]:
        return self.heatpump_runtime.heatpump_runtime_diagnostics()

    def evse_diagnostics_payloads(self) -> dict[str, object]:
        """Return EVSE capability snapshots used by diagnostics."""

        charger_feature_flags = [
            {"serial": serial, "flags": dict(flags)}
            for serial, flags in sorted(
                getattr(self, "_evse_feature_flags_by_serial", {}).items()
            )
        ]
        charger_support_sources = []
        for serial, snapshot in sorted((self.data or {}).items()):
            if not isinstance(snapshot, dict):
                continue
            sources = {
                key: snapshot.get(f"{key}_source")
                for key in (
                    "charge_mode_supported",
                    "charging_amps_supported",
                    "storm_guard_supported",
                    "auth_feature_supported",
                    "rfid_feature_supported",
                    "plug_and_charge_supported",
                )
                if snapshot.get(f"{key}_source") is not None
            }
            if not sources:
                continue
            charger_support_sources.append({"serial": serial, "sources": sources})
        charger_runtime_sources = []
        for serial, snapshot in sorted((self.data or {}).items()):
            if not isinstance(snapshot, dict):
                continue
            runtime_sources = {
                key: snapshot.get(key)
                for key in (
                    "charge_mode_source",
                    "charge_mode_pref_source",
                    "charging_level_source",
                )
                if snapshot.get(key) is not None
            }
            if snapshot.get("charging_level") is not None:
                runtime_sources["charging_level"] = snapshot.get("charging_level")
            last_set_amps = self.last_set_amps.get(serial)
            if last_set_amps is not None:
                runtime_sources["last_set_amps"] = last_set_amps
            if runtime_sources:
                charger_runtime_sources.append(
                    {"serial": serial, "sources": runtime_sources}
                )
        charger_transition_history = [
            {"serial": serial, "transitions": copy_diagnostics_value(transitions)}
            for serial, transitions in sorted(
                getattr(self, "_evse_transition_snapshots", {}).items()
            )
            if transitions
        ]
        payload = getattr(self, "_evse_feature_flags_payload", None)
        payload_meta = payload.get("meta") if isinstance(payload, dict) else None
        payload_error = payload.get("error") if isinstance(payload, dict) else None
        return {
            "feature_flags_meta": (
                payload_meta if isinstance(payload_meta, dict) else None
            ),
            "feature_flags_error": (
                payload_error if isinstance(payload_error, dict) else None
            ),
            "site_feature_flags": dict(
                getattr(self, "_evse_site_feature_flags", {}) or {}
            ),
            "charger_feature_flags": charger_feature_flags,
            "charger_support_sources": charger_support_sources,
            "charger_runtime_sources": charger_runtime_sources,
            "charger_transition_history": charger_transition_history,
            "timeseries": self.evse_timeseries_diagnostics(),
        }

    def inverter_diagnostics_payloads(self) -> dict[str, object]:
        return self.inventory_runtime.inverter_diagnostics_payloads()

    def _system_dashboard_raw_payloads(  # pragma: no cover - compatibility shim
        self, canonical_type: str
    ) -> dict[str, dict[str, object]]:
        return self.inventory_runtime._system_dashboard_raw_payloads(canonical_type)

    def system_dashboard_envoy_detail(
        self,
    ) -> dict[str, object] | None:  # pragma: no cover
        return self.inventory_runtime.system_dashboard_envoy_detail()

    def system_dashboard_meter_detail(
        self, meter_kind: str
    ) -> dict[str, object] | None:
        return self.inventory_runtime.system_dashboard_meter_detail(meter_kind)

    def system_dashboard_battery_detail(self, serial: str) -> dict[str, object] | None:
        return self.inventory_runtime.system_dashboard_battery_detail(serial)

    def system_dashboard_diagnostics(self) -> dict[str, object]:
        return self.inventory_runtime.system_dashboard_diagnostics()

    def _issue_translation_placeholders(
        self, metrics: dict[str, object]
    ) -> dict[str, str]:
        return self.diagnostics.issue_translation_placeholders(metrics)

    def _issue_context(self) -> tuple[dict[str, object], dict[str, str]]:
        return self.diagnostics.issue_context()

    def _payload_health_state(self, name: str) -> dict[str, object]:
        return self.diagnostics.payload_health_state(name)

    def _mark_payload_endpoint_success(
        self,
        name: str,
        *,
        success_mono: float | None = None,
        success_utc: datetime | None = None,
    ) -> None:
        self.diagnostics.mark_payload_endpoint_success(
            name,
            success_mono=success_mono,
            success_utc=success_utc,
        )

    def _note_payload_endpoint_failure(
        self,
        name: str,
        *,
        error: str,
        signature: dict[str, object] | None = None,
        using_stale: bool = False,
    ) -> None:
        self.diagnostics.note_payload_endpoint_failure(
            name,
            error=error,
            signature=signature,
            using_stale=using_stale,
        )

    def _payload_endpoint_reusable(self, name: str, stale_after_s: float) -> bool:
        return self.diagnostics.payload_endpoint_reusable(name, stale_after_s)

    def _status_stale_window_s(self) -> float:
        return self.evse_runtime.status_stale_window_s()

    def _status_payload_reusable(self, *, first_refresh: bool) -> bool:
        return (
            not first_refresh
            and isinstance(self._status_payload_cache, dict)
            and self._payload_endpoint_reusable("status", self._status_stale_window_s())
        )

    def payload_health_diagnostics(self) -> dict[str, object]:
        return self.diagnostics.payload_health_diagnostics()

    async def _async_run_timed_refresh_lookup(
        self,
        phase_timings: dict[str, float],
        timing_key: str,
        callback: Callable[[], object],
    ) -> object:
        started = time.monotonic()
        result = callback()
        if inspect.isawaitable(result):
            result = await result
        phase_timings[timing_key] = round(time.monotonic() - started, 3)
        return result

    async def _async_resolve_post_status_evse_enrichments(
        self,
        phase_timings: dict[str, float],
        *,
        records: list[tuple[str, dict[str, object]]],
        charge_mode_candidates: list[str],
        first_refresh: bool,
    ) -> tuple[
        dict[str, ChargeModeResolution],
        dict[str, tuple[bool | None, bool]],
        dict[str, tuple[bool | None, bool | None, bool, bool]],
        dict[str, dict[str, object]],
    ]:
        if first_refresh and not self.cached_reload:
            return {}, {}, {}, {}
        charger_config_keys = (
            DEFAULT_CHARGE_LEVEL_SETTING,
            PHASE_SWITCH_CONFIG_SETTING,
        )
        tasks: dict[str, asyncio.Task[object]] = {}
        now = time.monotonic()
        unique_candidates = list(dict.fromkeys(charge_mode_candidates))
        serials = [sn for sn, _obj in records]
        charge_modes = self.evse_runtime.resolve_cached_charge_modes(
            unique_candidates,
            now=now,
        )
        green_settings = self.evse_runtime.resolve_cached_green_battery_settings(
            serials,
            now=now,
        )
        auth_settings = self.evse_runtime.resolve_cached_auth_settings(
            serials,
            now=now,
        )
        charger_config = self.evse_runtime.resolve_cached_charger_config(
            serials,
            keys=charger_config_keys,
            now=now,
        )
        if first_refresh:
            return charge_modes, green_settings, auth_settings, charger_config
        charge_mode_lookup_candidates = self.evse_runtime.charge_mode_lookup_candidates(
            unique_candidates,
            now=now,
        )
        if charge_mode_lookup_candidates:
            tasks["charge_modes"] = asyncio.create_task(
                self._async_run_timed_refresh_lookup(
                    phase_timings,
                    "charge_mode_s",
                    lambda: self.evse_runtime.async_resolve_charge_modes(
                        charge_mode_lookup_candidates
                    ),
                ),
                name=f"{DOMAIN}_resolve_charge_modes",
            )
        green_lookup_candidates = self.evse_runtime.green_battery_lookup_candidates(
            serials,
            now=now,
        )
        if green_lookup_candidates:
            tasks["green_settings"] = asyncio.create_task(
                self._async_run_timed_refresh_lookup(
                    phase_timings,
                    "green_settings_s",
                    lambda: self._async_resolve_green_battery_settings(
                        green_lookup_candidates
                    ),
                ),
                name=f"{DOMAIN}_resolve_green_battery_settings",
            )
        auth_lookup_candidates = self.evse_runtime.auth_settings_lookup_candidates(
            serials,
            now=now,
        )
        if auth_lookup_candidates:
            tasks["auth_settings"] = asyncio.create_task(
                self._async_run_timed_refresh_lookup(
                    phase_timings,
                    "auth_settings_s",
                    lambda: self._async_resolve_auth_settings(auth_lookup_candidates),
                ),
                name=f"{DOMAIN}_resolve_auth_settings",
            )
        charger_config_lookup_candidates = (
            self.evse_runtime.charger_config_lookup_candidates(
                serials,
                keys=charger_config_keys,
                now=now,
            )
        )
        if charger_config_lookup_candidates:
            tasks["charger_config"] = asyncio.create_task(
                self._async_run_timed_refresh_lookup(
                    phase_timings,
                    "charger_config_s",
                    lambda: self._async_resolve_charger_config(
                        charger_config_lookup_candidates,
                        keys=charger_config_keys,
                    ),
                ),
                name=f"{DOMAIN}_resolve_charger_config",
            )
        if not tasks:
            return charge_modes, green_settings, auth_settings, charger_config
        results = await asyncio.gather(*tasks.values())
        resolved = dict(zip(tasks.keys(), results, strict=False))
        charge_modes.update(
            cast(dict[str, ChargeModeResolution], resolved.get("charge_modes", {}))
        )
        green_settings.update(
            cast(
                dict[str, tuple[bool | None, bool]],
                resolved.get("green_settings", {}),
            )
        )
        auth_settings.update(
            cast(
                dict[str, tuple[bool | None, bool | None, bool, bool]],
                resolved.get("auth_settings", {}),
            )
        )
        charger_config.update(
            cast(
                dict[str, dict[str, object]],
                resolved.get("charger_config", {}),
            )
        )
        return (
            charge_modes,
            green_settings,
            auth_settings,
            charger_config,
        )

    def _start_refresh_pipeline(self) -> RefreshPipelineContext:
        refresh_started_utc = dt_util.utcnow()
        if refresh_started_utc.tzinfo is None:
            refresh_started_utc = refresh_started_utc.replace(tzinfo=_tz.utc)
        fallback_data: dict[str, dict[str, object]] = {}
        if isinstance(self.data, dict):
            try:
                fallback_data = dict(self.data)
            except Exception:
                fallback_data = self.data
        return RefreshPipelineContext(
            started_mono=time.monotonic(),
            refresh_started_utc=refresh_started_utc,
            phase_timings={},
            fallback_data=fallback_data,
            first_refresh=self._reload_core_pending or not self._has_successful_refresh,
            minimal_setup_refresh=self._reload_core_pending
            or bool(getattr(self, "_minimal_setup_refresh_active", False)),
            cached_reload_retry=self._reload_core_pending
            and self._has_successful_refresh,
            auth_refresh_rejected_count_at_start=int(
                getattr(self, "_auth_refresh_rejected_count", 0)
            ),
        )

    async def _async_run_site_only_refresh_pipeline(
        self,
        context: RefreshPipelineContext,
        *,
        status_degraded: bool = False,
    ) -> dict[str, dict[str, object]]:
        phase_timings = context.phase_timings
        self._status_charger_data_authoritative = False
        self._status_charger_data_serials = None
        if status_degraded:
            # Switching from active to idle polling must not extend an
            # already accepted Summary observation's original deadline.
            self.summary.prepare_refresh(want_fast=False, target_interval=None)
            await self.summary.async_fetch(
                force=not read_deadline_active(self.summary.read_deadline())
            )
            context.status_used_stale = True
            self.payload_using_stale = True
        if not status_degraded:
            self._empty_status_charger_data_count = 0
            self._backoff_until = None
            self._clear_backoff_timer()
            self._clear_auth_repair_issues_on_success()
            self.diagnostics.clear_network_issue()
            self.diagnostics.clear_cloud_issue()
            self.diagnostics.clear_dns_issue()
            self.diagnostics.clear_rate_limited_issue()
            self._unauth_errors = 0
            self._rate_limit_hits = 0
            self._http_errors = 0
            self._network_errors = 0
            self._dns_failures = 0
            self._last_error = None
            self.backoff_ends_utc = None
        self._has_successful_refresh = True
        if context.first_refresh and not context.minimal_setup_refresh:
            self._start_first_refresh_followups(context)
        if not (
            context.minimal_setup_refresh
            and self.directional_battery_power_snapshot is not None
        ):
            site_energy_start = time.monotonic()
            try:
                await self.energy._async_refresh_site_energy()
                if not self.runtime_active:
                    raise asyncio.CancelledError
            except (asyncio.CancelledError, Exception):
                await self._async_cancel_first_refresh_followups(context)
                raise
            self.discovery_snapshot.sync_site_energy_discovery_state()
            self._sync_site_energy_issue()
            phase_timings["site_energy_s"] = round(
                time.monotonic() - site_energy_start, 3
            )
        if context.first_refresh and not context.minimal_setup_refresh:
            await self._async_await_first_refresh_followups(context)
        elif not context.first_refresh or context.cached_reload_retry:
            followup_plan = build_site_only_followup_plan(
                self,
                force_full=self.endpoint_manual_bypass_active(),
            )
            if followup_plan.stages:
                await self.refresh_runner.async_run_refresh_plan(
                    phase_timings,
                    plan=followup_plan,
                )
        if not self.runtime_active:
            raise asyncio.CancelledError
        self._clear_auth_refresh_rejection_state_if_unchanged(context)
        if not status_degraded:
            self._prune_runtime_caches(active_serials=(), keep_day_keys=())
        self._sync_battery_profile_pending_issue()
        if not status_degraded:
            self.last_success_utc = dt_util.utcnow()
        else:
            # Only actual sibling acquisitions demonstrate cloud reachability.
            # Cached payloads and skipped cooldown polls do not advance it.
            candidates = [
                health.last_success_utc
                for health in self._endpoint_family_health.values()
                if isinstance(health.last_success_utc, datetime)
                and health.last_success_utc >= context.refresh_started_utc
            ]
            stamp = self.energy.site_energy_fetch_diagnostics.get("last_success_utc")
            energy_success = (
                dt_util.parse_datetime(stamp) if isinstance(stamp, str) else None
            )
            if (
                energy_success is not None
                and energy_success >= context.refresh_started_utc
            ):
                candidates.append(energy_success)
            if candidates:
                self.last_success_utc = max(candidates)
        self.latency_ms = int((time.monotonic() - context.started_mono) * 1000)
        self._schedule_grid_profile_metadata_refresh(context)
        self._finish_refresh_pipeline(context)
        return context.fallback_data if status_degraded else {}

    def _record_status_refresh_success(
        self,
        context: RefreshPipelineContext,
        *,
        preserve_backoff: bool = False,
    ) -> None:
        if self._unauth_errors:
            self._clear_auth_repair_issues_on_success()
        self._unauth_errors = 0
        self._rate_limit_hits = 0
        self._http_errors = 0
        self._payload_errors = 0
        self.diagnostics.clear_rate_limited_issue()
        if not getattr(context, "status_stale_network_failure", False):
            self.diagnostics.clear_network_issue()
            self._network_errors = 0
        self.diagnostics.clear_cloud_issue()
        if not preserve_backoff:
            self._backoff_until = None
            self._clear_backoff_timer()
        self._last_error = None
        if not getattr(context, "status_stale_dns_failure", False):
            self.diagnostics.clear_dns_issue()
            self._dns_failures = 0
        if not context.status_used_stale:
            self.last_success_utc = dt_util.utcnow()
            self.payload_using_stale = False
            self.payload_failure_kind = None
            self.last_failure_endpoint = None
        else:
            self._last_error = self.last_failure_description

    async def _async_run_post_status_refresh_pipeline(
        self,
        context: RefreshPipelineContext,
    ) -> None:
        if context.first_refresh and not context.minimal_setup_refresh:
            await self._async_await_first_refresh_followups(context)
        elif not context.first_refresh or (
            context.cached_reload_retry and not self.has_authoritative_evse_status()
        ):
            build_plan = (
                build_site_only_followup_plan
                if context.cached_reload_retry
                else build_followup_plan
            )
            followup_plan = build_plan(
                self,
                force_full=self.endpoint_manual_bypass_active(),
            )
            if followup_plan.stages:
                await self.refresh_runner.async_run_refresh_plan(
                    context.phase_timings,
                    plan=followup_plan,
                )
        if not self.runtime_active:
            raise asyncio.CancelledError
        self._clear_auth_refresh_rejection_state_if_unchanged(context)

    def _first_refresh_followup_calls(
        self,
    ) -> tuple[BoundRefreshCall, ...]:
        calls: list[BoundRefreshCall] = []
        if self._first_refresh_storm_guard_followups_needed():
            calls.extend(
                (
                    (
                        "battery_site_settings_s",
                        "battery site settings",
                        lambda: self._async_refresh_battery_site_settings(),
                        "battery_site_settings",
                    ),
                    (
                        "storm_guard_s",
                        "storm guard",
                        lambda: self._async_refresh_storm_guard_profile(),
                        "storm_guard",
                    ),
                )
            )
        return tuple(calls)

    async def _async_run_first_refresh_followups(
        self,
        phase_timings: dict[str, float],
    ) -> None:
        calls = self._first_refresh_followup_calls()
        if not calls:
            return
        await self.refresh_runner.async_run_refresh_calls(
            phase_timings,
            calls=calls,
        )

    def _start_first_refresh_followups(
        self,
        context: RefreshPipelineContext,
    ) -> None:
        if context.first_refresh_followups_task is not None:
            return
        context.first_refresh_followups_task = asyncio.create_task(
            self._async_run_first_refresh_followups(context.phase_timings),
            name=f"{DOMAIN}_first_refresh_followups",
        )

    async def _async_await_first_refresh_followups(
        self,
        context: RefreshPipelineContext,
    ) -> None:
        task = context.first_refresh_followups_task
        if task is None:
            await self._async_run_first_refresh_followups(context.phase_timings)
            return
        try:
            await task
        finally:
            context.first_refresh_followups_task = None

    async def _async_cancel_first_refresh_followups(
        self,
        context: RefreshPipelineContext,
    ) -> None:
        task = context.first_refresh_followups_task
        if task is None:
            return
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        context.first_refresh_followups_task = None

    def _evse_status_refresh_enabled(self) -> bool:
        """Return True when this entry should continue polling EVSE status."""

        if self.site_only:
            return False
        if self.serials:
            return True
        selected = getattr(self, "_selected_type_keys", None)
        if isinstance(selected, (set, list, tuple)) and selected:
            return any(normalize_type_key(key) == "iqevse" for key in selected)
        if getattr(self, "_configured_serials", None):
            return True
        if getattr(self, "_restored_evse_serial_order", None):
            return True
        return self.has_authoritative_evse_status()

    def _first_refresh_storm_guard_followups_needed(self) -> bool:
        if getattr(self, "_battery_has_encharge", None) is False:
            return False
        selected = getattr(self, "_selected_type_keys", None)
        if isinstance(selected, set):
            if self.site_only or not self.serials:
                return "envoy" in selected
            return bool({"encharge", "envoy", "iqevse"} & selected)
        return bool(self.site_id and (self.serials or self.site_only))

    async def _async_run_post_session_refresh_pipeline(
        self,
        context: RefreshPipelineContext,
        day_local_default: datetime,
    ) -> None:
        if context.first_refresh:
            return
        post_session_plan = build_post_session_followup_plan(
            self,
            day_local_default,
            force_full=self.endpoint_manual_bypass_active(),
        )
        if post_session_plan.stages:
            await self.refresh_runner.async_run_refresh_plan(
                context.phase_timings,
                plan=post_session_plan,
            )
        if not self.runtime_active:
            raise asyncio.CancelledError
        self.discovery_snapshot.sync_site_energy_discovery_state()
        self._sync_site_energy_issue()
        self._sync_battery_profile_pending_issue()
        heatpump_plan = build_heatpump_followup_plan(
            self,
            force_full=self.endpoint_manual_bypass_active(),
        )
        if heatpump_plan.stages:
            await self.refresh_runner.async_run_refresh_plan(
                context.phase_timings,
                plan=heatpump_plan,
            )
        if not self.runtime_active:
            raise asyncio.CancelledError

    def _apply_refresh_polling_interval(self, polling_state: dict[str, object]) -> None:
        if self.config_entry is None:
            return
        target = float(str(polling_state["target"]))
        if (
            not self.update_interval
            or int(self.update_interval.total_seconds()) != target
        ):
            new_interval = timedelta(seconds=target)
            self.update_interval = new_interval
            runtime = getattr(self.config_entry, "runtime_data", None)
            if isinstance(runtime, EnphaseRuntimeData):
                runtime.live_status.update_sampling_interval(new_interval)

    @staticmethod
    def _charger_amp_bounds_missing(data: dict[str, object]) -> bool:
        """Return True when a charger snapshot still lacks number range bounds."""

        charging_amps_supported = _coerce_optional_boolish(
            data.get("charging_amps_supported")
        )
        if charging_amps_supported is False:
            return False
        has_amp_hint = any(
            data.get(key) is not None
            for key in (
                "charging_level",
                "session_charge_level",
                "default_charge_level",
                "max_current",
            )
        )
        if charging_amps_supported is not True and not has_amp_hint:
            return False
        return (
            _coerce_intish(data.get("min_amp")) is None
            or _coerce_intish(data.get("max_amp")) is None
        )

    def evse_amp_control_available(self, serial: str) -> bool:
        """Check the original expiry of Summary-derived amperage capability."""
        return evse_amp_evidence_ready((self.data or {}).get(serial, {}))

    def _summary_refresh_needed_for_amp_bounds(
        self, data: dict[str, dict[str, object]]
    ) -> bool:
        """Return True when cached summary data is missing EVSE amp bounds."""

        previous_data = self.data if isinstance(self.data, dict) else {}
        for sn in self.iter_serials():
            if not sn:
                continue
            snapshot = data.get(sn)
            if not isinstance(snapshot, dict):
                continue
            if self._charger_amp_bounds_missing(snapshot):
                previous = previous_data.get(sn)
                if isinstance(previous, dict) and (
                    not self.cached_reload or evse_amp_evidence_ready(previous)
                ):
                    merged = dict(snapshot)
                    for key in ("min_amp", "max_amp"):
                        if merged.get(key) is None and previous.get(key) is not None:
                            merged[key] = previous.get(key)
                    if not self._charger_amp_bounds_missing(merged):
                        continue
                return True
        return False

    def apply_warmup_evse_summary(
        self,
        summary: list[dict[str, Any]],
        target: dict[str, dict[str, object]],
        *,
        removed_serials: Collection[str] = (),
    ) -> None:
        """Apply startup-critical summary fields without another status request."""

        # A fresh status can already be staged while recovery persistence
        # still holds control readiness closed.
        if not self.evse_status_available and not self.has_authoritative_evse_status():
            apply_outage_summary(self, target, removed_serials=removed_serials)
            return
        previous = self.data if isinstance(self.data, dict) else {}
        _, using_stale, _ = self.summary.publication_health
        summary_until = self.summary.read_deadline()
        if self.cached_reload and not read_deadline_active(summary_until):
            return
        active_serials = (
            target.keys()
            if self.cached_reload or self.has_authoritative_evse_status()
            else self._active_inventory_evse_serials()
        )
        for serial, item in summary_charger_rows(
            summary, allowed=active_serials, removed=removed_serials
        ):
            self._ensure_serial_tracked(serial)
            current = target.setdefault(serial, {})
            previous_entry = previous.get(serial)
            if not isinstance(previous_entry, dict):
                previous_entry = None
            charge_details = item.get("chargeLevelDetails")
            if not isinstance(charge_details, dict):
                charge_details = {}
            apply_summary_amp_bounds(
                current,
                previous_entry or {},
                charge_details,
                item.get("maxCurrent"),
                cached_reload=self.cached_reload,
                valid_until=summary_until,
            )
            # Config readback owns the persistent default, including an explicit
            # unset value. Summary may contain an older value or "disabled".
            has_config_default = (
                "default_charge_level" in current
                and current.get("default_charge_level_supported") is True
                and current.get("default_charge_level_supported_source")
                == "charger_config"
            )
            if not has_config_default:
                default_level = _coerce_intish(charge_details.get("defaultChargeLevel"))
                if default_level is None and previous_entry is not None:
                    default_level = _coerce_intish(
                        previous_entry.get("default_charge_level")
                    )
                if default_level is not None:
                    current["default_charge_level"] = default_level
            operating_voltage = _coerce_intish(item.get("operatingVoltage"))
            if operating_voltage is not None:
                self._operating_v[serial] = operating_voltage
                current["operating_v"] = operating_voltage
            for source, destination in (
                ("displayName", "display_name"),
                ("firmwareVersion", "firmware_version"),
                ("firmwareVersion", "sw_version"),
                ("processorBoardVersion", "hw_version"),
                ("modelId", "model_id"),
                ("modelName", "model_name"),
            ):
                value = item.get(source)
                if value is not None:
                    current[destination] = value
            apply_summary_read_fields(
                current,
                item,
                cached_reload=self.cached_reload,
                using_stale=using_stale,
                valid_until=summary_until,
                preserve_missing=True,
            )
            lifetime_accepted = False
            lifetime = item.get("lifeTimeConsumption")
            if lifetime is not None:
                filtered = self.energy._apply_lifetime_guard(
                    serial,
                    lifetime,
                    previous_entry,
                )
                if filtered is not None:
                    current["lifetime_kwh"] = filtered
                    current.pop(CARRIED_METER, None)
                    lifetime_accepted = True
            current.setdefault("nominal_v", self._nominal_v)
            self.evse_runtime.apply_power_observation(
                serial,
                current,
                previous_entry,
                lifetime=(
                    self._summary_lifetime_observation(item, summary_until)
                    if lifetime_accepted and not using_stale
                    else None
                ),
                has_live_charging_state=False,
            )
        self._seed_nominal_voltage_option_from_api()

    def _summary_lifetime_observation(
        self, item: dict[str, Any], expires_at: datetime | None
    ) -> EvseLifetimeObservation:
        # Some Summary responses omit a per-charger timestamp. Their own
        # accepted response time can anchor a new lifetime sample.
        reported = item.get("lastReportedAt")
        observed = (
            self.summary.observed_at
            if reported is None
            else charger_sample_datetime(reported)
        )
        return EvseLifetimeObservation(observed, expires_at)

    def _record_refresh_pipeline_performance(
        self,
        context: RefreshPipelineContext,
        *,
        outcome: str,
    ) -> None:
        if context.performance_recorded:
            return
        phase_timings = context.phase_timings
        if context.request_metrics is not None:
            phase_timings.update(context.request_metrics.phase_timings())
        phase_timings["total_s"] = round(time.monotonic() - context.started_mono, 3)
        self._phase_timings = phase_timings.copy()
        request_count = (
            context.request_metrics.attempts
            if context.request_metrics is not None
            else None
        )
        if request_count is not None:
            self._last_refresh_cloud_calls = request_count
            if context.fast_poll:
                self._last_fast_refresh_cloud_calls = request_count
            else:
                self._last_steady_refresh_cloud_calls = request_count
        self._refresh_performance_history = record_refresh_performance_sample(
            getattr(self, "_refresh_performance_history", []),
            phase_timings,
            refresh_started_utc=context.refresh_started_utc,
            latency_ms=self.latency_ms,
            cloud_calls=request_count,
            fast_poll=context.fast_poll,
            first_refresh=context.first_refresh,
            payload_using_stale=getattr(context, "status_used_stale", False)
            or bool(getattr(self, "payload_using_stale", False)),
            manual_bypass=self.endpoint_manual_bypass_active(),
            outcome=outcome,
        )
        context.performance_recorded = True
        if context.first_refresh and outcome == "success":
            self._bootstrap_phase_timings = phase_timings.copy()

    def _finish_refresh_pipeline(
        self,
        context: RefreshPipelineContext,
    ) -> None:
        self._record_refresh_pipeline_performance(context, outcome="success")
        self._refresh_cached_topology()
        self.discovery_snapshot.schedule_save(reuse_inventory=True)

    async def async_refresh_grid_profile_metadata(
        self, *, force: bool = False, startup: bool = False
    ) -> None:
        """Refresh optional grid-profile status outside the core pipeline."""

        if not self.grid_profile_controls_enabled:
            return
        runtime = self.grid_profile_runtime
        refresh = getattr(runtime, "async_refresh", None)
        if not callable(refresh):
            return
        try:
            async with AsyncExitStack() as stack:
                await stack.enter_async_context(
                    asyncio.timeout(GRID_PROFILE_METADATA_REFRESH_DEADLINE_S)
                )
                await stack.enter_async_context(
                    self._grid_profile_metadata_refresh_lock
                )
                stack.enter_context(request_metrics_scope("grid_profile_metadata"))
                stack.enter_context(enlighten_optional_read_scope())
                if startup and isinstance(runtime, GridProfileRuntime):
                    health = self._endpoint_family_state(ACTIVATION_GRID_PROFILE_FAMILY)
                    if health.cooldown_active and self._endpoint_family_wait_active(
                        ACTIVATION_GRID_PROFILE_FAMILY
                    ):
                        await runtime.async_resume_cooldown(health.last_status)
                        return
                    # A record outage must not suppress healthy device status.
                    if self._endpoint_family_state(
                        ACTIVATION_GRID_PROFILE_RECORD_FAMILY
                    ).cooldown_active:
                        force = False
                if (
                    isinstance(runtime, GridProfileRuntime)
                    and runtime.pending_profile_id is not None
                ):
                    if self.endpoint_family_should_run(
                        ACTIVATION_GRID_PROFILE_FAMILY, force=force
                    ):
                        await runtime.async_refresh_device_status(force=force)
                else:
                    await refresh(force=force, load_profiles=True)
        except TimeoutError:
            _LOGGER.debug(
                "Stopped optional grid-profile metadata refresh for site %s after %.1f seconds",
                redact_site_id(self.site_id),
                GRID_PROFILE_METADATA_REFRESH_DEADLINE_S,
            )

    def _clear_grid_profile_metadata_task(self, task: asyncio.Task[None]) -> None:
        """Clear the completed background grid-profile refresh task."""

        if self._grid_profile_metadata_task is task:
            self._grid_profile_metadata_task = None

    def _schedule_grid_profile_metadata_refresh(
        self, context: RefreshPipelineContext
    ) -> None:
        """Schedule optional grid-profile status without delaying core state."""

        if context.first_refresh or not self.grid_profile_controls_enabled:
            return
        runtime = self.grid_profile_runtime
        if not getattr(runtime, "metadata_refresh_ready", False):
            return
        task = self._grid_profile_metadata_task
        if task is not None and not task.done():
            return
        task = self.hass.async_create_task(
            self.async_refresh_grid_profile_metadata(),
            name=f"{DOMAIN}_grid_profile_metadata_refresh",
        )
        self._grid_profile_metadata_task = task
        task.add_done_callback(self._clear_grid_profile_metadata_task)

    async def _async_update_data(self) -> dict[str, dict[str, object]]:
        if not self.runtime_active:
            raise asyncio.CancelledError
        previous_data = self.data
        previous_dispatch = self._last_listener_snapshot
        was_available = self.last_update_success
        async with self._refresh_lock:
            if not self.runtime_active:
                raise asyncio.CancelledError
            data = await self._async_update_data_locked()
            if not self.runtime_active:
                raise asyncio.CancelledError
            dispatched = self._last_listener_snapshot
            # Home Assistant compares against data from before the await. If
            # warmup already sent this result, skip that one repeated dispatch.
            if (
                isinstance(data, CoordinatorData)
                and not self.always_update
                and was_available
                and self.last_update_success
                and dispatched is not None
                and dispatched is not previous_dispatch
                and dispatched.matches_enrichment(data.snapshot)
                and previous_data != data
            ):
                self._already_dispatched_core_result = data
            return data

    async def _async_update_data_locked(self) -> dict[str, dict[str, object]]:
        """Run one serialized coordinator refresh."""

        with request_metrics_scope("core_refresh") as request_metrics:
            context = self._start_refresh_pipeline()
            context.request_metrics = request_metrics
            readiness = self.startup_readiness
            discovery_pending = (
                readiness is not None and self.startup_core_discovery_pending
            )
            outcome = "success"
            try:
                data = await self._async_update_data_impl(context)
                if data is context.fallback_data:
                    # A fallback has no new charger rows. Use the latest
                    # publication, including enrichment accepted while waiting.
                    data = {
                        serial: dict(row) for serial, row in (self.data or {}).items()
                    }
                if self.evse_runtime.reload_status_pending:
                    # An inconclusive status response cannot retire cached rows.
                    data = dict(self.data or {})
                elif self._reload_core_pending:
                    self._prepare_new_reload_chargers(data)
                    self._preserve_reload_enrichment(data)
                elif self.cached_reload or context.cold_evse_recovery:
                    preserve_summary_readings(data, self.data or {})
                if not self.evse_runtime.reload_status_pending and (
                    not context.first_refresh
                    or context.cold_evse_recovery
                    or self._reload_core_pending
                ):
                    self.session_history.reconcile_poll_results(
                        data, context.fallback_data
                    )
                    # An independent warmup may have published a new local day's
                    # readings while this poll was awaiting optional followups.
                    day = current_local_time()
                    timeseries_rows = {
                        serial: dict(row) for serial, row in data.items()
                    }
                    try:
                        self.evse_timeseries.merge_charger_payloads(
                            timeseries_rows,
                            day_local=day,
                            fresh_only=self._reload_core_pending,
                        )
                    except RuntimeError:
                        _LOGGER.debug("EVSE timeseries reconciliation was unavailable")
                    else:
                        data = timeseries_rows
                if not self.evse_status_available:
                    data = {sn: dict(row) for sn, row in data.items()}
                    apply_outage_summary(self, data)
                self.evse_runtime.schedule_charger_read_expiry(data)
                self.observe_cloud_incident(data)
                snapshot = self._build_integration_snapshot(data)
                completing_reload = (
                    self._reload_core_pending
                    and not self.evse_runtime.reload_status_pending
                    and self.has_authoritative_evse_status()
                )
                self._reload_core_pending = self.evse_runtime.reload_status_pending
                if completing_reload:
                    self._refresh_cached_topology()
                if self._cold_start_core_pending and (
                    self.has_authoritative_evse_status()
                    or not self._evse_status_refresh_enabled()
                ):
                    self._cold_start_core_pending = False
                if (
                    readiness is not None
                    and discovery_pending
                    and not self.startup_core_discovery_pending
                ):
                    readiness.finish_core_discovery(data)
                return CoordinatorData(data, snapshot)
            except asyncio.CancelledError:
                outcome = "cancelled"
                raise
            except BaseException:
                outcome = "failed"
                self.observe_cloud_incident(self.data or {})
                raise
            finally:
                self._record_refresh_pipeline_performance(context, outcome=outcome)

    def _prepare_new_reload_chargers(self, data: dict[str, dict[str, object]]) -> None:
        """Apply acquired telemetry and arrange settings reads for new chargers."""
        previous = self.data or {}
        new_rows = {
            serial: row for serial, row in data.items() if serial not in previous
        }
        if not new_rows:
            return
        summary = self.summary.fresh_rows()
        if summary:
            self.apply_warmup_evse_summary(summary, new_rows)
        if previous:
            self.refresh_runner.start_evse_warmup_after_status_recovery(
                new_reload_serials=tuple(new_rows)
            )

    def _preserve_reload_enrichment(self, data: dict[str, dict[str, object]]) -> None:
        """Keep early optional results for chargers present in the core response."""
        preserve_summary_readings(data, self.data or {})
        for serial, payload in data.items():
            latest = (self.data or {}).get(serial, {})
            for field in (
                "firmware_version",
                "sw_version",
                "hw_version",
                "model_id",
                "model_name",
                "lifetime_kwh",
                *EVSE_CHARGER_SETTINGS_PAYLOAD_FIELDS,
            ):
                if field in latest:
                    payload.setdefault(field, latest[field])
            if evse_amp_evidence_ready(latest):
                if payload.get("charging_amps_supported") is None:
                    payload["charging_amps_supported"] = True
                    payload["charging_amps_supported_source"] = latest.get(
                        "charging_amps_supported_source"
                    )
                if not any(field in payload for field in EVSE_AMP_BOUND_FIELDS):
                    for field in (*EVSE_AMP_BOUND_FIELDS, EVSE_AMP_SUMMARY_VALID_UNTIL):
                        if field in latest:
                            payload[field] = latest[field]
            if (
                EVSE_LIVE_POWER not in payload
                and (previous_power := latest.get(EVSE_LIVE_POWER)) is not None
                and previous_power == evse_power_reading_key(payload)
            ):
                payload[EVSE_LIVE_POWER] = previous_power
                payload.setdefault(
                    EVSE_RESTORED_POWER_UNTIL, latest.get(EVSE_POWER_VALID_UNTIL)
                )
            if latest.get("charge_mode_pref") and (
                payload.get("charge_mode_pref") is None
                or (
                    latest.get("charge_mode_pref_source") == "scheduler_endpoint"
                    and payload.get("charge_mode_pref_source")
                    in EVSE_CHARGE_MODE_FALLBACK_SOURCES
                )
            ):
                for field in ("charge_mode_pref", "charge_mode_pref_source"):
                    payload[field] = latest.get(field)

    async def _async_read_core_status(self) -> dict[str, Any]:
        """Guard charger status across transport admission and result handling."""

        with runtime_read_scope(lambda: self.runtime_active):
            return await self.client.status()

    async def _async_update_data_impl(
        self,
        context: RefreshPipelineContext,
    ) -> dict[str, dict[str, object]]:
        t0 = context.started_mono
        refresh_started_utc = context.refresh_started_utc
        phase_timings = context.phase_timings
        fallback_data = context.fallback_data

        if self._auth_block_active():
            self.diagnostics.create_auth_block_issue()
            raise self._auth_block_update_failed()

        # Handle backoff window
        if self._backoff_until and time.monotonic() < self._backoff_until:
            # HA truncates the loop clock before adding retry_after. Sub-second
            # delays can therefore schedule in the past and spin until expiry.
            retry_after = max(1.0, self._backoff_until - time.monotonic())
            raise UpdateFailed(
                "In backoff due to rate limiting or server errors",
                retry_after=retry_after,
            )

        if not self._evse_status_refresh_enabled():
            return await self._async_run_site_only_refresh_pipeline(context)

        if self.evse_status_health.cooldown_active:
            return await self._async_run_site_only_refresh_pipeline(
                context, status_degraded=True
            )

        if context.first_refresh and not context.minimal_setup_refresh:
            self._start_first_refresh_followups(context)
        status_refresh_succeeded = False
        provider_delay: float | None = None
        status_received_at: datetime | None = None
        status_charger_data_authoritative = False
        status_charger_data_serials: list[str] | None = None
        status_empty_observed = False
        status_empty_preserved = False
        preserve_normalized_status = False
        try:
            status_control_tokens = self.control_updates.read_tokens()
            status_start = time.monotonic()
            data = await self._async_read_core_status()
            phase_timings["status_s"] = round(time.monotonic() - status_start, 3)
            if isinstance(data, dict):
                fresh_status_payload = dict(data)
                raw_charger_data = data.get("evChargerData")
                if isinstance(raw_charger_data, list):
                    status_charger_data_serials = []
                    status_charger_data_authoritative = True
                    seen_serials: set[str] = set()
                    for charger in raw_charger_data:
                        if not isinstance(charger, dict):
                            status_charger_data_authoritative = False
                            break
                        serial = coerce_device_serial(charger.get("sn"))
                        if serial is None or serial in seen_serials:
                            status_charger_data_authoritative = False
                            break
                        seen_serials.add(serial)
                        status_charger_data_serials.append(serial)
                    self.evse_runtime.record_auto_resume_status(
                        raw_charger_data,
                        authoritative=status_charger_data_authoritative
                        and bool(status_charger_data_serials),
                    )
                    if (
                        status_charger_data_authoritative
                        and not status_charger_data_serials
                    ):
                        status_empty_observed = True
                        self._empty_status_charger_data_count += 1
                        inventory_serials = self._inventory_evse_serials()
                        status_empty_preserved = (
                            self._empty_status_charger_data_count
                            < EVSE_EMPTY_STATUS_CONFIRMATIONS
                            or inventory_serials is None
                            or bool(inventory_serials)
                        )
                        if status_empty_preserved:
                            status_charger_data_authoritative = False
                            status_charger_data_serials = None
                            cached_status = self._status_payload_cache
                            cached_charger_data = (
                                cached_status.get("evChargerData")
                                if isinstance(cached_status, dict)
                                else None
                            )
                            if (
                                isinstance(cached_status, dict)
                                and isinstance(cached_charger_data, list)
                                and bool(cached_charger_data)
                            ):
                                data = dict(cached_status)
                                self.payload_using_stale = True
                            elif fallback_data:
                                preserve_normalized_status = True
                                self.payload_using_stale = True
                            else:
                                self.payload_using_stale = False
                            context.status_used_stale = self.payload_using_stale
                if not status_empty_preserved and (
                    self.evse_status_available or status_charger_data_authoritative
                ):
                    self._status_payload_cache = fresh_status_payload
            if status_empty_preserved:
                confirmation_count = min(
                    self._empty_status_charger_data_count,
                    EVSE_EMPTY_STATUS_CONFIRMATIONS,
                )
                self._note_payload_endpoint_failure(
                    "status",
                    error=(
                        "Empty EVSE status response awaiting confirmation "
                        f"({confirmation_count}/"
                        f"{EVSE_EMPTY_STATUS_CONFIRMATIONS})"
                    ),
                    using_stale=self.payload_using_stale,
                )
            elif (
                not self.evse_status_available and not status_charger_data_authoritative
            ):
                self._note_payload_endpoint_failure(
                    "status",
                    error="Incomplete charger status during recovery",
                    using_stale=False,
                )
            else:
                status_received_at = dt_util.utcnow()
                self._mark_payload_endpoint_success(
                    "status",
                    success_mono=time.monotonic(),
                    success_utc=status_received_at,
                )
            self.last_failure_endpoint = None
            if not status_empty_preserved:
                self.payload_using_stale = False
            self.payload_failure_kind = None
            self._unauth_errors = 0
            self._clear_auth_repair_issues_on_success()
            status_refresh_succeeded = True
        except ConfigEntryAuthFailed:
            raise
        except Unauthorized as err:
            if self._activate_auth_block_from_login_wall(err):
                raise self._auth_block_update_failed() from err
            raise ConfigEntryAuthFailed from err
        except OptionalEndpointUnavailable as err:
            provider_delay = self._retry_after_delay(err)
            reason = (str(err) or "EVSE status endpoint unavailable").strip()
            can_reuse_status = self._status_payload_reusable(
                first_refresh=context.first_refresh
            )
            _LOGGER.debug(
                "EVSE status endpoint unavailable for site %s: %s",
                redact_site_id(self.site_id),
                redact_text(reason, site_ids=(self.site_id,)),
            )
            if can_reuse_status:
                self.payload_using_stale = True
                self._note_payload_endpoint_failure(
                    "status",
                    error=reason,
                    signature=None,
                    using_stale=True,
                )
                phase_timings["status_s"] = round(time.monotonic() - status_start, 3)
                assert self._status_payload_cache is not None
                data = dict(self._status_payload_cache)
                context.status_used_stale = True
            else:
                self.payload_using_stale = False
                self._note_payload_endpoint_failure(
                    "status",
                    error=reason,
                    signature=None,
                    using_stale=False,
                )
                phase_timings["status_s"] = round(time.monotonic() - status_start, 3)
                data = {"evChargerData": [], "ts": None}
                status_charger_data_authoritative = False
            self._unauth_errors = 0
            self._payload_errors = 0
            self._network_errors = 0
            self._http_errors = 0
            self._clear_auth_repair_issues_on_success()
            status_refresh_succeeded = True
        except InvalidPayloadError as err:
            reason = (err.summary or str(err) or "Invalid JSON response").strip()
            signature = err.signature_dict()
            can_reuse_status = self._status_payload_reusable(
                first_refresh=context.first_refresh
            )
            self._last_error = reason
            self.last_failure_endpoint = err.endpoint
            self.payload_failure_kind = err.failure_kind
            self.last_failure_utc = dt_util.utcnow()
            self.last_failure_status = None
            self.last_failure_description = reason
            self.last_failure_response = reason
            self.last_failure_source = "payload"
            self._network_errors = 0
            self._http_errors = 0
            if can_reuse_status:
                self.payload_using_stale = True
                self._note_payload_endpoint_failure(
                    "status",
                    error=reason,
                    signature=signature,
                    using_stale=True,
                )
                phase_timings["status_s"] = round(time.monotonic() - status_start, 3)
                assert self._status_payload_cache is not None
                data = dict(self._status_payload_cache)
                context.status_used_stale = True
                self._payload_errors = 0
                provider_delay = self._retry_after_delay(err)
                self.diagnostics.clear_cloud_issue()
                status_refresh_succeeded = True
            else:
                self.payload_using_stale = False
                self._note_payload_endpoint_failure(
                    "status",
                    error=reason,
                    signature=signature,
                    using_stale=False,
                )
                self._payload_errors += 1
                backoff = self._refresh_backoff_delay(self._payload_errors, 2.5, err)
                self._start_refresh_backoff(backoff)
                if self._payload_errors >= 2:
                    self.diagnostics.report_cloud_issue()
                raise UpdateFailed(
                    f"Invalid API payload: {reason}",
                    retry_after=backoff,
                )
        except aiohttp.ClientResponseError as err:
            url = None
            try:
                url = getattr(err.request_info, "real_url", None)
            except Exception:
                url = None
            if is_scheduler_unavailable_error(err.message, err.status, url):
                self._note_scheduler_unavailable(
                    err, status=err.status, raw_payload=err.message
                )
                self._phase_timings = phase_timings.copy()
                return fallback_data
            # An HTTP response breaks network and malformed-payload streaks,
            # including when a server failure is isolated to charger status.
            self._network_errors = 0
            self._payload_errors = 0
            if 500 <= err.status < 600:
                await self.evse_status_health.async_failure(err)
                self._last_error = f"Charger status HTTP {err.status}"
                self.last_failure_utc = dt_util.utcnow()
                self.last_failure_status = err.status
                self.last_failure_description = self._last_error
                self.last_failure_response = None
                self.last_failure_source = "http"
                self.last_failure_endpoint = "charger_status"
                self.payload_using_stale = True
                self.payload_failure_kind = None
                context.status_used_stale = True
                self.diagnostics.report_evse_status_issue()
                return await self._async_run_site_only_refresh_pipeline(
                    context, status_degraded=True
                )
            # Respect Retry-After and create a warning issue on repeated 429
            self._last_error = f"HTTP {err.status}"
            self._http_errors += 1
            backoff = self._refresh_backoff_delay(self._http_errors, 3.0, err)
            self._start_refresh_backoff(backoff)
            if err.status == 429:
                self._rate_limit_hits += 1
                if self._rate_limit_hits >= 2:
                    self.diagnostics.create_rate_limited_issue()
            else:
                self.diagnostics.clear_cloud_issue()
            raw_payload = redact_text(err.message, site_ids=(self.site_id,))
            description = _extract_error_description(raw_payload)
            reason = redact_text(err.message, site_ids=(self.site_id,))
            if not reason:
                reason = err.__class__.__name__
            now_utc = dt_util.utcnow()
            self.last_failure_utc = now_utc
            self.last_failure_status = err.status
            if description is None:
                try:
                    description = HTTPStatus(int(err.status)).phrase
                except Exception:
                    description = "HTTP error"
            self.last_failure_description = description
            self.last_failure_response = (
                raw_payload if raw_payload is not None else (reason or None)
            )
            self.last_failure_source = "http"
            self.last_failure_endpoint = str(url) if url is not None else None
            self.payload_using_stale = False
            self.payload_failure_kind = None
            raise UpdateFailed(
                f"Cloud error {err.status}: {reason}",
                retry_after=backoff,
            )
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            msg = redact_text(err, site_ids=(self.site_id,))
            if not msg:
                msg = err.__class__.__name__
            can_reuse_status = self._status_payload_reusable(
                first_refresh=context.first_refresh
            )
            self._last_error = msg
            self._network_errors += 1
            self._payload_errors = 0
            msg_lower = msg.lower()
            dns_failure = any(
                token in msg_lower
                for token in (
                    "dns",
                    "name or service not known",
                    "temporary failure in name resolution",
                    "resolv",
                )
            )
            if dns_failure:
                self._dns_failures += 1
            now_utc = dt_util.utcnow()
            self.last_failure_utc = now_utc
            self.last_failure_status = None
            self.last_failure_description = msg
            self.last_failure_response = None
            self.last_failure_source = "network"
            self.last_failure_endpoint = None
            if can_reuse_status:
                self.payload_using_stale = True
                self.payload_failure_kind = None
                self._note_payload_endpoint_failure(
                    "status",
                    error=msg,
                    signature=None,
                    using_stale=True,
                )
                phase_timings["status_s"] = round(time.monotonic() - status_start, 3)
                assert self._status_payload_cache is not None
                data = dict(self._status_payload_cache)
                context.status_used_stale = True
                provider_delay = self._retry_after_delay(err)
                context.status_stale_network_failure = True
                context.status_stale_dns_failure = bool(
                    dns_failure
                    or self._dns_failures
                    or getattr(self, "_dns_issue_reported", False)
                )
                if dns_failure and self._dns_failures >= 2:
                    self.diagnostics.report_dns_issue()
                status_refresh_succeeded = True
            else:
                backoff = self._refresh_backoff_delay(self._network_errors, 2.5, err)
                self._start_refresh_backoff(backoff)
                if self._network_errors >= 3:
                    self.diagnostics.report_network_issue()
                if dns_failure and self._dns_failures >= 2:
                    self.diagnostics.report_dns_issue()
                self.payload_using_stale = False
                self.payload_failure_kind = None
                failure_type = (
                    UpdateFailedUnreachable
                    if getattr(err, "enphase_unreachable", False)
                    else UpdateFailed
                )
                raise failure_type(
                    f"Error communicating with API: {msg}",
                    retry_after=backoff,
                )
        finally:
            if not status_empty_observed:
                self._empty_status_charger_data_count = 0
            self._status_charger_data_authoritative = (
                status_charger_data_authoritative
                and not bool(getattr(self, "payload_using_stale", False))
            )
            self._status_charger_data_serials = (
                list(dict.fromkeys(status_charger_data_serials or []))
                if self._status_charger_data_authoritative
                else None
            )
            if not status_refresh_succeeded:
                await self._async_cancel_first_refresh_followups(context)
            self.latency_ms = int((time.monotonic() - t0) * 1000)

        if provider_delay:
            # Reusing cached status does not cancel a provider retry deadline.
            backoff = max(provider_delay, self._slow_interval_floor())
            self._start_refresh_backoff(backoff)
        if not self.evse_status_available:
            if status_received_at is None:
                # An inconclusive retry still belongs to the current outage.
                return await self._async_run_site_only_refresh_pipeline(
                    context, status_degraded=True
                )
            # Recovery must acquire its own evidence before the normal meter
            # reset and derived power paths can consume Summary again.
            self.summary.invalidate()
        self._record_status_refresh_success(
            context, preserve_backoff=bool(provider_delay)
        )
        if (
            self._cold_start_core_pending
            and not context.first_refresh
            and self._status_charger_data_serials
        ):
            # Publish the first recovered topology before the optional poll work.
            context.cold_evse_recovery = True
            context.first_refresh = context.minimal_setup_refresh = True
            self.refresh_runner.start_evse_warmup_after_status_recovery()
        await self._async_run_post_status_refresh_pipeline(context)
        stage_status_recovery = (
            self._reload_core_pending and status_received_at is not None
        )
        if stage_status_recovery:
            # Drain the incident save before reading the latest accepted charger
            # data. Independent Summary reads can publish while the save waits.
            await self.evse_status_health.async_success(publish=False)

        prev_data = self.data if isinstance(self.data, dict) else {}
        self._has_successful_refresh = True
        out: dict[str, dict[str, object]] = (
            {
                serial: dict(snapshot)
                for serial, snapshot in fallback_data.items()
                if isinstance(snapshot, dict)
            }
            if preserve_normalized_status
            else {}
        )
        raw_charger_data = data.get("evChargerData")
        arr = (
            [charger for charger in raw_charger_data if isinstance(charger, dict)]
            if isinstance(raw_charger_data, list)
            and (not self._reload_core_pending or self.has_authoritative_evse_status())
            else []
        )
        data_ts = data.get("ts")
        records: list[tuple[str, dict[str, object]]] = []
        charge_mode_candidates: list[str] = []
        recorded_serials: set[str] = set()
        for obj in arr:
            sn = coerce_device_serial(obj.get("sn"))
            if sn is None or sn in recorded_serials:
                continue
            recorded_serials.add(sn)
            self._ensure_serial_tracked(sn)
            records.append((sn, obj))
            verify_charge_mode = (
                status_received_at is not None
                and sn in (self._status_charger_data_serials or ())
                and self.evse_runtime.record_charge_mode_status(
                    sn,
                    self.evse_runtime.embedded_charge_mode_preferences(obj),
                    status_received_at,
                    sampled_at=charger_sample_datetime(charger_status_reported_at(obj)),
                )
            )
            if (
                verify_charge_mode
                or self.evse_runtime.charge_mode_readback_pending(sn)
                or not self._has_embedded_charge_mode_preference(obj)
            ):
                charge_mode_candidates.append(sn)

        if (
            not context.first_refresh
            and not charge_mode_candidates
            and records
            and not self.scheduler_available
            and not self._scheduler_backoff_active()
        ):
            try:
                await self._get_charge_mode(records[0][0])
            except Exception:
                pass
        (
            charge_modes,
            green_settings,
            auth_settings,
            charger_config,
        ) = await self._async_resolve_post_status_evse_enrichments(
            phase_timings,
            records=records,
            charge_mode_candidates=charge_mode_candidates,
            first_refresh=context.first_refresh,
        )

        _as_bool = coerce_evse_bool
        _as_optional_bool = _coerce_optional_boolish
        _as_float = _coerce_floatish
        _as_int = _coerce_intish
        _as_text = _coerce_textish
        _as_int_list = _coerce_int_list
        _sec = _coerce_epoch_seconds

        def _support_value_and_source(
            runtime_value: bool | None,
            feature_flag_value: bool | None,
        ) -> tuple[bool | None, str]:
            if runtime_value is not None:
                return runtime_value, "runtime"
            if feature_flag_value is not None:
                return feature_flag_value, "feature_flag"
            return None, "unknown"

        live_charging_serials: set[str] = set()
        for sn, obj in records:
            conn0 = _first_mapping_or_empty(obj.get("connectors"))
            previous_entry = None
            if isinstance(self.data, dict):
                previous_entry = self.data.get(sn)
            has_embedded_charge_mode = self._has_embedded_charge_mode(obj)
            raw_safe_limit = conn0.get("safeLimitState")
            if raw_safe_limit is None:
                raw_safe_limit = conn0.get("safe_limit_state")
            if raw_safe_limit is None:
                raw_safe_limit = obj.get("safeLimitState")
            if isinstance(raw_safe_limit, bool):
                safe_limit_state: int | None = int(raw_safe_limit)
            else:
                safe_limit_state = _as_int(raw_safe_limit)
            charging_level: int | None = None
            charging_level_source: str | None = None
            for key in ("chargingLevel", "charging_level", "charginglevel"):
                if key in obj and obj.get(key) is not None:
                    coerced_level = _as_int(obj.get(key))
                    if coerced_level is None:
                        continue
                    charging_level = coerced_level
                    charging_level_source = "status_payload"
                    break
            if charging_level is None:
                charging_level = _as_int(self.last_set_amps.get(sn))
                if charging_level is not None:
                    charging_level_source = "last_set_amps"
            # On initial load or after restart, seed the local last_set_amps
            # so UI controls (number entity) reflect the current setpoint
            # instead of defaulting to 0/min.
            safe_limit_active = (
                safe_limit_state is not None and int(safe_limit_state) != 0
            )
            skip_seed = safe_limit_active and charging_level_source == "status_payload"
            if (
                sn not in self.last_set_amps
                and charging_level is not None
                and not skip_seed
            ):
                try:
                    self.set_last_set_amps(sn, int(charging_level))
                except Exception:
                    pass
            sch = _mapping_or_empty(obj.get("sch_d"))
            sch_info0 = _first_mapping_or_empty(sch.get("info"))
            sess = _mapping_or_empty(obj.get("session_d"))
            smart_ev = obj.get("smartEV")
            if not isinstance(smart_ev, dict):
                smart_ev = {}
            last_rpt = charger_last_report(obj)
            # Only a charger report can supersede newer MQTT charging watts.
            status_reported_at = charger_status_reported_at(obj)
            report_from_envelope = not last_rpt
            sampled_at = charger_sample_datetime(
                data_ts if report_from_envelope else last_rpt
            )
            sampled_at_utc = sampled_at.isoformat() if sampled_at is not None else None
            sampled_at_ts = sampled_at.timestamp() if sampled_at is not None else None

            # Commissioned key variations
            commissioned_val = obj.get("commissioned")
            if commissioned_val is None:
                commissioned_val = obj.get("isCommissioned") or conn0.get(
                    "commissioned"
                )

            connector_status, connector_status_norm = charger_connector_status(
                obj, conn0
            )
            connector_status_info = conn0.get("connectorStatusInfo")
            suspended_by_evse = False
            reported_charging_flag = coerce_snapshot_bool(obj.get("charging"))
            charging_now_flag = reported_charging_flag is True
            if connector_status_norm == SUSPENDED_EVSE_STATUS:
                suspended_by_evse = True
            if connector_status_norm:
                if connector_status_norm == SUSPENDED_EVSE_STATUS:
                    charging_now_flag = False
                elif connector_status_norm in ACTIVE_CONNECTOR_STATUSES or any(
                    connector_status_norm.startswith(prefix)
                    for prefix in ACTIVE_SUSPENDED_PREFIXES
                ):
                    charging_now_flag = True
            actual_charging_flag = evse_power_is_actively_charging(
                connector_status_norm,
                reported_charging_flag,
                suspended_by_evse=suspended_by_evse,
            )
            if status_received_at is not None and (
                reported_charging_flag is not None
                or connector_status_norm in _OBSERVED_POWER_CONNECTOR_STATUSES
            ):
                live_charging_serials.add(sn)
            idle_reported_at_ts = (
                _as_float(previous_entry.get("idle_reported_at_ts"))
                if isinstance(previous_entry, dict)
                else None
            )
            explicit_charging = coerce_binary_bool(
                obj.get("status_charging", obj.get("charging"))
            )
            explicit_plugged = coerce_binary_bool(
                obj.get("status_plugged", obj.get("pluggedIn", conn0.get("pluggedIn")))
            )
            mqtt_charging = connector_status_norm in EVSE_ACTIVE_POWER_STATUSES or (
                evse_power_is_actively_charging(
                    connector_status_norm, explicit_charging
                )
                and connector_status_norm != "AVAILABLE"
                and explicit_plugged is not False
            )
            if (
                status_received_at is not None
                and not mqtt_charging
                and (
                    connector_status_norm == "AVAILABLE"
                    or connector_status_norm in EVSE_INACTIVE_POWER_STATUSES
                    or explicit_charging is False
                    or explicit_plugged is False
                )
            ):
                if (
                    reported_at := charger_sample_datetime(status_reported_at)
                ) is not None and reported_at <= dt_util.utcnow():
                    idle_reported_at_ts = max(
                        idle_reported_at_ts or 0.0, reported_at.timestamp()
                    )
            self._record_actual_charging(sn, actual_charging_flag)
            if (
                status_refresh_succeeded
                and not context.status_used_stale
                and actual_charging_flag is not None
            ):
                self.control_updates.observe(
                    "charging",
                    sn,
                    {"enabled": actual_charging_flag},
                    status_control_tokens,
                )
            pending_expectation = self._pending_charging.get(sn)
            if pending_expectation:
                target_state, expires_at = pending_expectation
                now_mono = time.monotonic()
                if actual_charging_flag == target_state or now_mono > expires_at:
                    self._pending_charging.pop(sn, None)
                else:
                    charging_now_flag = target_state

            # Keep preference state stable when scheduler lookups temporarily omit it.
            charge_mode_pref_source = None
            charge_mode_resolution = charge_modes.get(sn)
            charge_mode_pref = None
            charge_mode_value, charge_mode_source = self.charge_mode_resolution_parts(
                charge_mode_resolution
            )
            if charge_mode_value is not None:
                charge_mode_pref = self._normalize_charge_mode_preference(
                    charge_mode_value
                )
                if charge_mode_pref is not None:
                    charge_mode_pref_source = charge_mode_source
            if charge_mode_pref is None:
                charge_mode_pref = self._schedule_type_charge_mode_preference(
                    sch_info0.get("type")
                )
                if charge_mode_pref is not None:
                    charge_mode_pref_source = "schedule_type_fallback"
            if charge_mode_pref is None:
                charge_mode_pref = self._cached_charge_mode_preference(sn)
                if charge_mode_pref is not None:
                    charge_mode_pref_source = "cache"
            if charge_mode_pref is None:
                charge_mode_pref = self._battery_profile_charge_mode_preference(sn)
                if charge_mode_pref is not None:
                    charge_mode_pref_source = "battery_profile_fallback"

            charge_mode_source = None
            charge_mode = None
            charge_mode_explicit_solar = False
            for (
                charge_mode_candidate
            ) in self.evse_runtime.effective_charge_mode_candidates(obj):
                charge_mode = self._normalize_effective_charge_mode(
                    charge_mode_candidate
                )
                if charge_mode is not None:
                    charge_mode_source = "explicit_status"
                    charge_mode_explicit_solar = (
                        not context.status_used_stale
                        and self._normalize_charge_mode_preference(
                            charge_mode_candidate
                        )
                        in {"SMART_CHARGING", "GREEN_CHARGING"}
                    )
                    break
            if charge_mode is None:
                if charge_mode_pref:
                    charge_mode = charge_mode_pref
                    charge_mode_source = charge_mode_pref_source
                elif charging_now_flag:
                    charge_mode = "IMMEDIATE"
                    charge_mode_source = "charging_inference"
                else:
                    charge_mode = "IDLE"
                    charge_mode_source = "idle_inference"

            auth_setting = auth_settings.get(sn)

            charge_mode_support, charge_mode_support_source = _support_value_and_source(
                (
                    True
                    if charge_mode_pref is not None or has_embedded_charge_mode
                    else None
                ),
                self.evse_feature_flag_enabled("evse_charging_mode", sn),
            )
            charging_amps_hint = self.evse_feature_flag_enabled(
                "max_current_config_support", sn
            )
            if charging_amps_hint is None:
                charging_amps_hint = self.evse_feature_flag_enabled(
                    "evse_charge_level_control", sn
                )
            charging_amps_support, charging_amps_support_source = (
                _support_value_and_source(
                    (
                        True
                        if evse_charging_level_observed(
                            charging_level,
                            charging_level_source,
                            cached_reload=self.cached_reload,
                        )
                        else None
                    ),
                    charging_amps_hint,
                )
            )
            storm_guard_support, storm_guard_support_source = _support_value_and_source(
                (
                    True
                    if self._storm_guard_state is not None
                    or self._storm_evse_enabled is not None
                    else None
                ),
                self.evse_feature_flag_enabled("evse_storm_guard", sn),
            )
            auth_feature_support, auth_feature_support_source = (
                _support_value_and_source(
                    auth_setting[2] if auth_setting is not None else None,
                    self.evse_feature_flag_enabled("evse_authentication", sn),
                )
            )
            rfid_feature_support, rfid_feature_support_source = (
                _support_value_and_source(
                    auth_setting[3] if auth_setting is not None else None,
                    self.evse_feature_flag_enabled("iqevse_rfid", sn),
                )
            )
            plug_and_charge_support, plug_and_charge_support_source = (
                _support_value_and_source(
                    None,
                    self.evse_feature_flag_enabled("plug_and_charge", sn),
                )
            )

            # Determine a stable session end when not charging
            charging_now = charging_now_flag
            if (
                sn in self._last_charging
                and self._last_charging.get(sn)
                and not charging_now
            ):
                # Transition charging -> not charging: capture a fixed end time
                try:
                    if isinstance(data_ts, (int, float)) or (
                        isinstance(data_ts, str) and data_ts.isdigit()
                    ):
                        val = _sec(data_ts)
                        if val is not None:
                            self._session_end_fix[sn] = val
                        else:
                            self._session_end_fix[sn] = int(time.time())
                    else:
                        self._session_end_fix[sn] = int(time.time())
                except Exception:
                    self._session_end_fix[sn] = int(time.time())
            elif charging_now:
                # Clear fixed end when charging resumes
                self._session_end_fix.pop(sn, None)
            self._last_charging[sn] = charging_now

            session_end = None
            if not charging_now:
                # Prefer fixed end captured at stop; fall back to plug-out timestamp
                session_end = self._session_end_fix.get(sn)
                if session_end is None and sess.get("plg_out_at") is not None:
                    session_end = _sec(sess.get("plg_out_at"))

            session_energy_raw = sess.get("e_c")
            ses_kwh, session_energy_wh, session_energy_unit = (
                normalize_evse_session_energy(
                    session_energy_raw,
                    wh_hint=evse_session_energy_uses_wh(obj, sess),
                )
            )
            if session_energy_raw is not None and ses_kwh is None:
                ses_kwh = session_energy_raw

            display_name = obj.get("displayName") or obj.get("name")
            if display_name is not None:
                try:
                    display_name = str(display_name)
                except Exception:
                    display_name = None
            session_charge_level = None
            for key in (
                "chargeLevel",
                "charge_level",
                "chargingLevel",
                "charging_level",
            ):
                raw_level = sess.get(key)
                if raw_level is not None:
                    session_charge_level = _as_int(raw_level)
                    break
            raw_miles = sess.get("miles")
            session_miles = _as_float(raw_miles, precision=3)
            if session_miles is None:
                session_miles = raw_miles

            session_cost = None
            for key in ("session_cost", "sessionCost"):
                session_cost = _as_float(sess.get(key), precision=3)
                if session_cost is not None:
                    break
            schedule_days = _as_int_list(sch_info0.get("days"))
            schedule_remind = _as_optional_bool(sch_info0.get("remindFlag"))
            if schedule_remind is None:
                schedule_remind = _as_optional_bool(sch_info0.get("reminderEnabled"))
            session_auth_status = _as_int(
                sess.get("auth_status")
                if sess.get("auth_status") is not None
                else sess.get("authStatus")
            )
            session_auth_type = _as_text(
                sess.get("auth_type")
                if sess.get("auth_type") is not None
                else sess.get("authType")
            )
            session_auth_identifier = _as_text(
                sess.get("auth_id")
                if sess.get("auth_id") is not None
                else sess.get("authIdentifier")
            )
            session_auth_token = _as_text(
                sess.get("auth_token")
                if sess.get("auth_token") is not None
                else sess.get("authToken")
            )

            entry = {
                "sn": sn,
                "name": obj.get("name"),
                "display_name": display_name,
                "connected": _as_optional_bool(obj.get("connected")),
                "plugged": _as_bool(obj.get("pluggedIn")),
                "charging": charging_now_flag,
                "actual_charging": actual_charging_flag,
                "faulted": _as_bool(obj.get("faulted")),
                "connector_status": connector_status,
                "connector_reason": conn0.get("connectorStatusReason"),
                "connector_status_info": connector_status_info,
                "safe_limit_state": safe_limit_state,
                "dlb_active": (
                    _as_bool(conn0.get("dlbActive"))
                    if conn0.get("dlbActive") is not None
                    else None
                ),
                "suspended_by_evse": suspended_by_evse,
                "session_energy_raw": session_energy_raw,
                "session_energy_unit": session_energy_unit,
                "session_energy_wh": session_energy_wh,
                "session_kwh": ses_kwh,
                "session_miles": session_miles,
                # Normalize session start epoch if needed
                "session_start": _sec(
                    sess.get("start_time")
                    if sess.get("start_time") is not None
                    else sess.get("strt_chrg")
                ),
                "session_end": session_end,
                "session_plug_in_at": sess.get("plg_in_at"),
                "session_plug_out_at": sess.get("plg_out_at"),
                "session_auth_status": session_auth_status,
                "session_auth_type": session_auth_type,
                "session_auth_identifier": session_auth_identifier,
                "session_auth_token_present": bool(session_auth_token),
                "last_reported_at": sampled_at_utc,
                "sampled_at_utc": sampled_at_utc,
                "sampled_at_ts": sampled_at_ts,
                "mqtt_plugged": explicit_plugged,
                "mqtt_charging": mqtt_charging,
                "idle_reported_at_ts": idle_reported_at_ts,
                "fetched_at_utc": refresh_started_utc.isoformat(),
                "offline_since": obj.get("offlineAt"),
                "commissioned": _as_bool(commissioned_val),
                "schedule_status": sch.get("status"),
                "schedule_type": sch_info0.get("type") or sch.get("status"),
                "schedule_start": sch_info0.get("startTime"),
                "schedule_end": sch_info0.get("endTime"),
                "schedule_slot_id": _as_text(sch_info0.get("id")),
                "schedule_days": schedule_days,
                "schedule_reminder_enabled": schedule_remind,
                "schedule_reminder_min": _as_int(sch_info0.get("remindTime")),
                "charge_mode": charge_mode,
                "charge_mode_source": charge_mode_source,
                "charge_mode_explicit_solar": charge_mode_explicit_solar,
                # Expose scheduler preference explicitly for entities that care
                "charge_mode_pref": charge_mode_pref,
                "charge_mode_pref_source": charge_mode_pref_source,
                "charging_level": charging_level,
                "charging_level_source": charging_level_source,
                "storm_guard_state": self._storm_guard_state,
                "storm_evse_enabled": self._storm_evse_enabled,
                "session_charge_level": session_charge_level,
                "session_cost": session_cost,
                "off_grid_state": _as_text(obj.get("offGrid")),
                "ev_manufacturer_name": _as_text(obj.get("evManufacturerName")),
                "ev_details_set": _as_optional_bool(obj.get("isEVDetailsSet")),
                "smart_ev_has_token": _as_optional_bool(smart_ev.get("hasToken")),
                "smart_ev_has_details": _as_optional_bool(smart_ev.get("hasEVDetails")),
                "operating_v": self._operating_v.get(sn),
                "nominal_v": self._nominal_v,
                "charge_mode_supported": charge_mode_support,
                "charge_mode_supported_source": charge_mode_support_source,
                "charging_amps_supported": charging_amps_support,
                "charging_amps_supported_source": charging_amps_support_source,
                "storm_guard_supported": storm_guard_support,
                "storm_guard_supported_source": storm_guard_support_source,
                "auth_feature_supported": auth_feature_support,
                "auth_feature_supported_source": auth_feature_support_source,
                "rfid_feature_supported": rfid_feature_support,
                "rfid_feature_supported_source": rfid_feature_support_source,
                "plug_and_charge_supported": plug_and_charge_support,
                "plug_and_charge_supported_source": plug_and_charge_support_source,
            }
            if report_from_envelope and sampled_at is not None:
                entry[EVSE_LAST_REPORT_FALLBACK] = True
            if isinstance(previous_entry, dict):
                previous_lifetime_kwh = _power_as_float(
                    previous_entry.get("lifetime_kwh")
                )
                if previous_lifetime_kwh is not None:
                    entry.setdefault("lifetime_kwh", previous_lifetime_kwh)
            apply_evse_settings_payload(
                entry,
                green=green_settings.get(sn),
                auth=auth_setting,
                config=charger_config.get(sn),
            )
            self._record_evse_transition_snapshot(sn, previous_entry, entry)

            out[sn] = entry

        polling_state = self._determine_polling_state(out)
        context.fast_poll = bool(polling_state["want_fast"])

        # Summary enrichment is optional on the first refresh. The startup warmup
        # applies it after entities are forwarded, avoiding a second serial cloud
        # request wave on the config-entry critical path.
        if context.minimal_setup_refresh:
            summary = []
            phase_timings["summary_s"] = 0.0
        else:
            summary_force = self.summary.prepare_refresh(
                want_fast=bool(polling_state["want_fast"]),
                target_interval=float(str(polling_state["target"])),
            )
            if not summary_force and self._summary_refresh_needed_for_amp_bounds(out):
                summary_force = True
            summary_start = time.monotonic()
            summary = await self.summary.async_fetch(force=summary_force)
            phase_timings["summary_s"] = round(time.monotonic() - summary_start, 3)
        lifetime_observations: dict[str, EvseLifetimeObservation] = {}
        summary_until = self.summary.read_deadline() if summary else None
        if summary and (not self.cached_reload or read_deadline_active(summary_until)):
            _, summary_using_stale, _ = self.summary.publication_health
            for sn, item in summary_charger_rows(
                summary, allowed=out.keys() if self.cached_reload else None
            ):
                self._ensure_serial_tracked(sn)
                cur = out.setdefault(sn, {})
                cur.setdefault("nominal_v", self._nominal_v)
                prev_sn = prev_data.get(sn) if isinstance(prev_data, dict) else None
                cld = item.get("chargeLevelDetails") or {}
                if not isinstance(cld, dict):
                    cld = {}
                apply_summary_amp_bounds(
                    cur,
                    prev_sn if isinstance(prev_sn, dict) else {},
                    cld,
                    item.get("maxCurrent"),
                    cached_reload=self.cached_reload,
                    valid_until=summary_until,
                    include_unset=True,
                )
                apply_summary_read_fields(
                    cur,
                    item,
                    cached_reload=self.cached_reload,
                    using_stale=summary_using_stale,
                    valid_until=summary_until,
                )
                supports_use_battery = _as_optional_bool(item.get("supportsUseBattery"))
                if supports_use_battery is not None:
                    cur["green_battery_supported"] = supports_use_battery
                    if not supports_use_battery:
                        cur.pop("green_battery_enabled", None)
                default_charge_level = cld.get("defaultChargeLevel")
                if default_charge_level is not None:
                    cur.setdefault("default_charge_level", default_charge_level)
                conn = item.get("activeConnection")
                if isinstance(conn, str):
                    conn = conn.strip()
                if conn:
                    cur["connection"] = conn
                net_cfg = item.get("networkConfig")
                ip_addr = None
                mac_addr = None
                interface_count = 0
                entries: list[object] = []
                if isinstance(net_cfg, dict):
                    entries = [net_cfg]
                elif isinstance(net_cfg, list):
                    entries = net_cfg
                elif isinstance(net_cfg, str):
                    raw = net_cfg.strip()
                    try:
                        parsed = json.loads(raw)
                    except Exception:
                        parsed = []
                        raw_body = raw.strip("[]\n ")
                        for line in raw_body.splitlines():
                            line = line.strip().strip(",")
                            if line.startswith('"') and line.endswith('"'):
                                line = line[1:-1]
                            if line:
                                parsed.append(line)
                    entries = parsed if isinstance(parsed, list) else []
                for network_entry in entries:
                    parts: dict[str, object] = {}
                    if isinstance(network_entry, dict):
                        parts = network_entry
                    elif isinstance(network_entry, str):
                        for piece in network_entry.split(","):
                            if "=" in piece:
                                network_key, network_value = piece.split("=", 1)
                                parts[network_key.strip()] = network_value.strip()
                    if not parts:
                        continue
                    interface_count += 1
                    candidate = parts.get("ipaddr") or parts.get("ip")
                    candidate_mac = parts.get("mac_addr")
                    if candidate_mac is None:
                        candidate_mac = parts.get("mac")
                    if candidate_mac is not None and mac_addr is None:
                        mac_addr = candidate_mac
                    if candidate and ip_addr is None:
                        ip_addr = candidate
                    if candidate and str(parts.get("connectionStatus")) in (
                        "1",
                        "true",
                        "True",
                    ):
                        ip_addr = candidate
                        if candidate_mac is not None:
                            mac_addr = candidate_mac
                        break
                if isinstance(ip_addr, str) and not ip_addr:
                    ip_addr = None
                if isinstance(mac_addr, str) and not mac_addr:
                    mac_addr = None
                if ip_addr:
                    cur["ip_address"] = str(ip_addr)
                if mac_addr:
                    cur["mac_address"] = str(mac_addr)
                if interface_count > 0:
                    cur["network_interface_count"] = interface_count
                interval = item.get("reportingInterval")
                if interval is not None:
                    try:
                        cur["reporting_interval"] = int(str(interval))
                    except Exception:
                        pass
                if item.get("commissioningStatus") is not None:
                    cur["commissioning_status"] = _as_int(
                        item.get("commissioningStatus")
                    )
                if item.get("timezone") is not None:
                    cur["charger_timezone"] = _as_text(item.get("timezone"))
                if item.get("isConnected") is not None:
                    cur["is_connected"] = _as_optional_bool(item.get("isConnected"))
                if item.get("isLocallyConnected") is not None:
                    cur["is_locally_connected"] = _as_optional_bool(
                        item.get("isLocallyConnected")
                    )
                if item.get("hoControl") is not None:
                    cur["ho_control"] = _as_optional_bool(item.get("hoControl"))
                if item.get("warrantyStartDate") is not None:
                    cur["warranty_start_date"] = item.get("warrantyStartDate")
                if item.get("warrantyDueDate") is not None:
                    cur["warranty_due_date"] = item.get("warrantyDueDate")
                if item.get("warrantyPeriod") is not None:
                    cur["warranty_period_years"] = _as_int(item.get("warrantyPeriod"))
                if item.get("createdAt") is not None:
                    cur["created_at"] = item.get("createdAt")
                if item.get("breakerRating") is not None:
                    cur["breaker_rating"] = _as_int(item.get("breakerRating"))
                if item.get("ratedCurrent") is not None:
                    cur["rated_current"] = _as_int(item.get("ratedCurrent"))
                if item.get("gridType") is not None:
                    cur["grid_type"] = _as_int(item.get("gridType"))
                if item.get("phaseCount") is not None:
                    cur["phase_count"] = _as_int(item.get("phaseCount"))
                if item.get("wifiConfig") is not None:
                    cur["wifi_config"] = _as_text(item.get("wifiConfig"))
                if item.get("cellularConfig") is not None:
                    cur["cellular_config"] = _as_text(item.get("cellularConfig"))
                if item.get("defaultRoute") is not None:
                    cur["default_route"] = _as_text(item.get("defaultRoute"))
                if item.get("wiringConfiguration") is not None:
                    cur["wiring_configuration"] = item.get("wiringConfiguration")
                fval = item.get("functionalValDetails")
                if isinstance(fval, dict):
                    if fval.get("state") is not None:
                        cur["functional_validation_state"] = _as_int(fval.get("state"))
                    if fval.get("lastUpdatedTimestamp") is not None:
                        cur["functional_validation_updated_at"] = _sec(
                            fval.get("lastUpdatedTimestamp")
                        )
                gateway_connectivity = item.get("gatewayConnectivityDetails")
                if isinstance(gateway_connectivity, list):
                    cur["gateway_connection_count"] = len(gateway_connectivity)
                    connected_count = 0
                    gateway_details: list[dict[str, int]] = []
                    gateway_last_connection_at: int | None = None
                    for gateway in gateway_connectivity:
                        if not isinstance(gateway, dict):
                            continue
                        gateway_status = _as_int(gateway.get("gwConnStatus"))
                        gateway_failure_reason = _as_int(
                            gateway.get("gwConnFailureReason")
                        )
                        gateway_last_conn_time = _sec(gateway.get("lastConnTime"))
                        if gateway_status == 0:
                            connected_count += 1
                        detail: dict[str, int] = {}
                        if gateway_status is not None:
                            detail["status"] = gateway_status
                        if gateway_failure_reason is not None:
                            detail["failure_reason"] = gateway_failure_reason
                        if gateway_last_conn_time is not None:
                            detail["last_connection_at"] = gateway_last_conn_time
                            if (
                                gateway_last_connection_at is None
                                or gateway_last_conn_time > gateway_last_connection_at
                            ):
                                gateway_last_connection_at = gateway_last_conn_time
                        if detail:
                            gateway_details.append(detail)
                    cur["gateway_connected_count"] = connected_count
                    if gateway_details:
                        cur["gateway_connectivity_details"] = gateway_details
                    if gateway_last_connection_at is not None:
                        cur["gateway_last_connection_at"] = gateway_last_connection_at
                # Capture operating voltage for better power estimation
                ov = item.get("operatingVoltage")
                if ov is not None:
                    try:
                        self._operating_v[sn] = int(round(float(str(ov))))
                    except Exception:
                        pass
                # Expose operating voltage in the mapped data when known
                if self._operating_v.get(sn) is not None:
                    cur["operating_v"] = self._operating_v.get(sn)
                # Lifetime energy for Energy Dashboard (kWh) with glitch guard
                if item.get("lifeTimeConsumption") is not None:
                    filtered = self.energy._apply_lifetime_guard(
                        sn,
                        item.get("lifeTimeConsumption"),
                        prev_sn,
                    )
                    if filtered is not None:
                        cur["lifetime_kwh"] = filtered
                        if not summary_using_stale:
                            lifetime_observations[sn] = (
                                self._summary_lifetime_observation(item, summary_until)
                            )
                elif isinstance(prev_sn, dict):
                    previous_lifetime_kwh = _power_as_float(prev_sn.get("lifetime_kwh"))
                    if previous_lifetime_kwh is not None:
                        cur["lifetime_kwh"] = previous_lifetime_kwh
                for key_src, key_dst in (
                    ("firmwareVersion", "firmware_version"),
                    ("systemVersion", "system_version"),
                    ("applicationVersion", "application_version"),
                    ("processorBoardVersion", "processor_board_version"),
                    ("powerBoardVersion", "power_board_version"),
                    ("kernelVersion", "kernel_version"),
                    ("bootloaderVersion", "bootloader_version"),
                ):
                    val = item.get(key_src)
                    if val is not None and key_dst not in cur:
                        cur[key_dst] = val
                # Optional device metadata if provided by summary v2
                for key_src, key_dst in (
                    ("firmwareVersion", "sw_version"),
                    ("systemVersion", "sw_version"),
                    ("applicationVersion", "sw_version"),
                    ("softwareVersion", "sw_version"),
                    ("processorBoardVersion", "hw_version"),
                    ("powerBoardVersion", "hw_version"),
                    ("hwVersion", "hw_version"),
                    ("hardwareVersion", "hw_version"),
                    ("modelId", "model_id"),
                    ("sku", "model_id"),
                    ("model", "model_name"),
                    ("modelName", "model_name"),
                    ("partNumber", "part_number"),
                    ("kernelVersion", "kernel_version"),
                    ("bootloaderVersion", "bootloader_version"),
                ):
                    val = item.get(key_src)
                    if val is not None and key_dst not in cur:
                        cur[key_dst] = val
                # Prefer displayName from summary v2 for user-facing names
                if item.get("displayName"):
                    cur["display_name"] = str(item.get("displayName"))
                if cur.get("session_energy_raw") is not None and (
                    cur.get("session_energy_unit") != "Wh"
                    and evse_session_energy_uses_wh(cur, item)
                ):
                    session_kwh, session_wh, session_unit = (
                        normalize_evse_session_energy(
                            cur.get("session_energy_raw"),
                            wh_hint=True,
                        )
                    )
                    if session_kwh is not None:
                        cur["session_kwh"] = session_kwh
                    if session_wh is not None:
                        cur["session_energy_wh"] = session_wh
                    cur["session_energy_unit"] = session_unit
            self._seed_nominal_voltage_option_from_api()

        # Seal the deadline with the accepted charger row, independently of a
        # newer request that might be awaiting enrichment when unload begins.
        status_until = self.evse_runtime.status_read_deadline(status_received_at)
        accepted_status_serials = set(self._status_charger_data_serials or ())
        for sn, cur in out.items():
            previous_entry = prev_data.get(sn)
            if sn in accepted_status_serials:
                cur[EVSE_STATUS_VALID_UNTIL] = status_until
            elif (
                context.status_used_stale
                and isinstance(previous_entry, dict)
                and EVSE_STATUS_VALID_UNTIL in previous_entry
            ):
                cur[EVSE_STATUS_VALID_UNTIL] = previous_entry[EVSE_STATUS_VALID_UNTIL]
            if (
                sn not in lifetime_observations
                and isinstance(previous_entry, dict)
                and CARRIED_METER in previous_entry
            ):
                cur[CARRIED_METER] = previous_entry[CARRIED_METER]
            self.evse_runtime.apply_power_observation(
                sn,
                cur,
                previous_entry if isinstance(previous_entry, dict) else None,
                has_live_charging_state=sn in live_charging_serials,
                lifetime=lifetime_observations.get(sn),
                status_until=status_until,
            )

        # Attach session history using cached data, deferring expensive fetches when possible
        sessions_start = time.monotonic()
        try:
            day_ref = dt_util.now()
        except Exception:
            day_ref = datetime.now(tz=_tz.utc)
        try:
            day_local_default = dt_util.as_local(day_ref)
        except Exception:
            if day_ref.tzinfo is None:
                day_ref = day_ref.replace(tzinfo=_tz.utc)
            day_local_default = dt_util.as_local(day_ref)

        now_mono = time.monotonic()
        immediate_by_day: dict[tuple[str, float | None], list[str]] = {}
        background_by_day: dict[tuple[str, float | None], list[str]] = {}
        day_locals: dict[str, datetime] = {}
        for sn, cur in out.items():
            history_day = self._session_history_day(cur, day_local_default)
            day_key = history_day.strftime("%Y-%m-%d")
            day_locals.setdefault(day_key, history_day)
            view = self.session_history.get_cache_view(sn, day_key, now_mono)
            cur.update(
                self.session_history.history_payload(day_key, view.sessions or [])
            )
            view_needs_refresh = bool(getattr(view, "needs_refresh", False))
            view_blocked = bool(getattr(view, "blocked", False))
            view_has_valid_cache = bool(getattr(view, "has_valid_cache", False))
            soft_ttl = self._session_history_soft_ttl(cur)
            hard_ttl = self._session_history_hard_ttl(cur)
            session_cache_ttl = float(
                self._session_history_cache_ttl
                or DEFAULT_SESSION_HISTORY_INTERVAL_MIN * 60
            )
            max_cache_age = soft_ttl if soft_ttl < session_cache_ttl else None
            cache_age_raw = getattr(view, "cache_age", None)
            cache_age = (
                float(cache_age_raw)
                if isinstance(cache_age_raw, Real)
                and not isinstance(cache_age_raw, bool)
                else None
            )
            needs_refresh = (
                cache_age >= soft_ttl
                if view_has_valid_cache and cache_age is not None
                else view_needs_refresh
            )
            if (
                (context.minimal_setup_refresh and not context.cold_evse_recovery)
                or not needs_refresh
                or view_blocked
            ):
                continue
            if not view_has_valid_cache:
                # Failed/no-cache lookups should retry on the session-history cadence,
                # not on every fast coordinator poll.
                if cache_age is not None and cache_age < session_cache_ttl:
                    continue
                if context.first_refresh:
                    background_by_day.setdefault((day_key, max_cache_age), []).append(
                        sn
                    )
                    continue
                immediate_by_day.setdefault((day_key, max_cache_age), []).append(sn)
                continue
            if cache_age is None:
                if context.first_refresh:
                    background_by_day.setdefault((day_key, max_cache_age), []).append(
                        sn
                    )
                    continue
                target = (
                    immediate_by_day
                    if self._session_history_prioritize_inline_refresh(cur)
                    else background_by_day
                )
                target.setdefault((day_key, max_cache_age), []).append(sn)
                continue
            if context.first_refresh:
                background_by_day.setdefault((day_key, max_cache_age), []).append(sn)
                continue
            # Refresh active or recently-ended sessions sooner in the background,
            # but still force an inline catch-up once cached data ages too far.
            if cache_age is None or cache_age >= hard_ttl:
                immediate_by_day.setdefault((day_key, max_cache_age), []).append(sn)
                continue
            background_by_day.setdefault((day_key, max_cache_age), []).append(sn)
        # Prune after day-keys are known so historical session-day entries in use
        # by current chargers are retained for normal TTL behavior.
        if self.has_authoritative_evse_status():
            self._prune_runtime_caches(
                active_serials=out.keys(), keep_day_keys=day_locals
            )

        async def _async_fetch_immediate_session_updates(
            day_key: str,
            max_cache_age: float | None,
            serials: list[str],
        ) -> dict[str, list[dict[str, object]]]:
            if max_cache_age is None:
                return await self._async_enrich_sessions(
                    serials,
                    day_locals.get(day_key, day_local_default),
                    in_background=False,
                )
            return await self._async_enrich_sessions(
                serials,
                day_locals.get(day_key, day_local_default),
                in_background=False,
                max_cache_age=max_cache_age,
            )

        immediate_updates: dict[str, dict[str, list[dict[str, object]]]] = {}
        immediate_items = tuple(immediate_by_day.items())
        if len(immediate_items) == 1:
            (day_key, max_cache_age), serials = immediate_items[0]
            immediate_updates[day_key] = await _async_fetch_immediate_session_updates(
                day_key, max_cache_age, serials
            )
        elif immediate_items:
            groups: list[
                tuple[str, asyncio.Task[dict[str, list[dict[str, object]]]]]
            ] = []
            async with asyncio.TaskGroup() as task_group:
                for (day_key, max_cache_age), serials in immediate_items:
                    task = task_group.create_task(
                        _async_fetch_immediate_session_updates(
                            day_key, max_cache_age, serials
                        ),
                        name=f"{DOMAIN}_session_history_{day_key}",
                    )
                    groups.append((day_key, task))
            for day_key, task in groups:
                immediate_updates.setdefault(day_key, {}).update(task.result())

        for day_key, updates in immediate_updates.items():
            for sn, sessions in updates.items():
                session_entry = out.get(sn)
                if session_entry is None:
                    continue
                session_entry.update(
                    self.session_history.history_payload(day_key, sessions)
                )
        for (day_key, max_cache_age), serials in background_by_day.items():
            if max_cache_age is None:
                self._schedule_session_enrichment(
                    serials,
                    day_locals.get(day_key, day_local_default),
                )
            else:
                self._schedule_session_enrichment(
                    serials,
                    day_locals.get(day_key, day_local_default),
                    max_cache_age=max_cache_age,
                )
        phase_timings["sessions_s"] = round(time.monotonic() - sessions_start, 3)
        self._sync_session_history_issue()

        await self._async_run_post_session_refresh_pipeline(
            context,
            day_local_default,
        )
        self._apply_refresh_polling_interval(polling_state)

        self._schedule_grid_profile_metadata_refresh(context)
        self._finish_refresh_pipeline(context)
        if _LOGGER.isEnabledFor(logging.DEBUG):
            _LOGGER.debug(
                "Coordinator refresh timings for site %s: %s",
                redact_site_id(self.site_id),
                self._phase_timings,
            )

        # Keep cached charger data unavailable through every awaited recovery
        # step. Once health succeeds, return fresh data without yielding again.
        if status_received_at is not None:
            if stage_status_recovery:
                self.evse_status_health.publish_success()
            else:
                await self.evse_status_health.async_success()
            self.diagnostics.clear_evse_status_issue()
            if self.has_authoritative_evse_status():
                if self.cached_reload:
                    self.evse_runtime.confirm_reload_status(
                        set(live_charging_serials) & out.keys()
                    )
        self._sync_desired_charging(out)
        return out

    def _sync_desired_charging(self, data: dict[str, dict[str, object]]) -> None:
        self.evse_runtime.sync_desired_charging(data)

    async def _async_auto_resume(
        self, sn: str, snapshot: dict[str, object] | None = None
    ) -> None:
        await self.evse_runtime.async_auto_resume(sn, snapshot)

    def _determine_polling_state(
        self, data: dict[str, dict[str, object]]
    ) -> dict[str, object]:
        return self.evse_runtime.determine_polling_state(data)

    def _has_embedded_charge_mode(self, obj: dict[str, object]) -> bool:
        """Check whether the status payload already exposes a charge mode."""
        if not isinstance(obj, dict):
            return False
        if obj.get("mode") is not None or any(
            value is not None
            for value in self.evse_runtime.embedded_charge_mode_preferences(obj)
        ):
            return True
        sch = obj.get("sch_d")
        if isinstance(sch, dict):
            if sch.get("status"):
                return True
            info = sch.get("info")
            if isinstance(info, list):
                for entry in info:
                    if isinstance(entry, dict) and (
                        entry.get("type") or entry.get("mode") or entry.get("status")
                    ):
                        return True
        return False

    def _has_embedded_charge_mode_preference(self, obj: dict[str, object]) -> bool:
        """Check for a preference that can stand in for a scheduler read."""
        return isinstance(obj, dict) and any(
            self._normalize_charge_mode_preference(value) is not None
            for value in self.evse_runtime.embedded_charge_mode_preferences(obj)
        )

    @staticmethod
    def _coerce_utc_datetime(value: object) -> datetime | None:
        """Return a timezone-aware UTC datetime when the value is parseable."""

        if isinstance(value, datetime):
            if value.tzinfo is None:
                return value.replace(tzinfo=_tz.utc)
            return value.astimezone(_tz.utc)
        if value is None:
            return None
        try:
            text = str(value).strip()
        except Exception:  # noqa: BLE001
            return None
        if not text:
            return None
        parsed = dt_util.parse_datetime(text)
        if parsed is None:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=_tz.utc)
        return cast(datetime, parsed.astimezone(_tz.utc))

    @staticmethod
    def _format_auth_blocked_until(value: datetime | None) -> str | None:
        """Return a compact UTC timestamp for repair-issue placeholders."""

        if not isinstance(value, datetime):
            return None
        try:
            return value.astimezone(_tz.utc).strftime("%Y-%m-%d %H:%M UTC")
        except Exception:  # noqa: BLE001
            try:
                return value.isoformat()
            except Exception:
                return str(value)

    def _persist_auth_block_state(self) -> None:
        """Persist the long Enphase auth block metadata on the config entry."""

        config_entry = getattr(self, "config_entry", None)
        if not config_entry:
            return
        merged = dict(config_entry.data)
        if self._auth_blocked_until_utc is None:
            merged.pop(CONF_AUTH_BLOCKED_UNTIL, None)
        else:
            merged[CONF_AUTH_BLOCKED_UNTIL] = self._auth_blocked_until_utc.isoformat()
        if self._auth_block_reason:
            merged[CONF_AUTH_BLOCK_REASON] = self._auth_block_reason
        else:
            merged.pop(CONF_AUTH_BLOCK_REASON, None)
        self._async_update_config_entry_data_internal(
            merged,
            reason="auth_block",
        )

    def _persist_auth_refresh_suspension_state(self) -> None:
        """Persist stored-credential auto-refresh suspension metadata."""

        config_entry = getattr(self, "config_entry", None)
        if not config_entry:
            return
        merged = dict(config_entry.data)
        if self._auth_refresh_suspended_until_utc is None:
            merged.pop(CONF_AUTH_REFRESH_SUSPENDED_UNTIL, None)
        else:
            merged[CONF_AUTH_REFRESH_SUSPENDED_UNTIL] = (
                self._auth_refresh_suspended_until_utc.isoformat()
            )
        self._async_update_config_entry_data_internal(
            merged,
            reason="auth_refresh_suspension",
        )

    def _persist_auth_refresh_counters(self) -> None:
        """Persist cumulative stored-credential authentication counters."""

        config_entry = getattr(self, "config_entry", None)
        if not config_entry:
            return
        merged = dict(config_entry.data)
        merged.update(
            {
                CONF_AUTH_REFRESH_ATTEMPT_COUNT: self._auth_refresh_attempt_count,
                CONF_AUTH_REFRESH_SUCCESS_COUNT: self._auth_refresh_success_count,
                CONF_AUTH_REFRESH_FAILURE_COUNT: self._auth_refresh_failure_count,
            }
        )
        self._async_update_config_entry_data_internal(
            merged,
            reason="auth_refresh_counters",
        )

    def _persist_hems_auth_circuit_state(self) -> None:
        """Persist optional HEMS auth circuit metadata on the config entry."""

        config_entry = getattr(self, "config_entry", None)
        if not config_entry:
            return
        merged = dict(config_entry.data)
        updates = {
            CONF_HEMS_AUTH_BACKOFF_UNTIL: (
                self._hems_auth_backoff_ends_utc.isoformat()
                if isinstance(self._hems_auth_backoff_ends_utc, datetime)
                else None
            ),
            CONF_HEMS_AUTH_FAILURE_COUNT: (
                self._hems_auth_failure_count
                if int(getattr(self, "_hems_auth_failure_count", 0) or 0) > 0
                else None
            ),
            CONF_HEMS_AUTH_LAST_FAILURE_UTC: (
                self._hems_auth_last_failure_utc.isoformat()
                if isinstance(self._hems_auth_last_failure_utc, datetime)
                else None
            ),
            CONF_HEMS_AUTH_LAST_SUCCESS_UTC: (
                self._hems_auth_last_success_utc.isoformat()
                if isinstance(self._hems_auth_last_success_utc, datetime)
                else None
            ),
            CONF_HEMS_AUTH_LAST_ENDPOINT: self._hems_auth_last_endpoint,
            CONF_HEMS_AUTH_LAST_STATUS: self._hems_auth_last_status,
            CONF_HEMS_AUTH_LAST_REASON: self._hems_auth_last_reason,
        }
        for key, value in updates.items():
            if value in (None, ""):
                merged.pop(key, None)
            else:
                merged[key] = value
        self._async_update_config_entry_data_internal(
            merged,
            reason="hems_auth_circuit",
        )

    def _async_update_config_entry_data_internal(
        self,
        merged: dict[str, object],
        *,
        reason: str,
    ) -> bool:
        """Persist coordinator-owned config-entry data without reloading the entry."""

        config_entry = getattr(self, "config_entry", None)
        if not config_entry:
            return False
        old_data = dict(config_entry.data)
        changed_keys = sorted(
            key
            for key in set(old_data) | set(merged)
            if old_data.get(key) != merged.get(key)
        )
        if not changed_keys:
            return False
        self._mark_internal_config_entry_data_update(old_data, merged)
        try:
            changed = self.hass.config_entries.async_update_entry(
                config_entry, data=merged
            )
        except Exception:
            self._unmark_internal_config_entry_data_update()
            raise
        if not changed:
            self._unmark_internal_config_entry_data_update()
            return False
        _LOGGER.debug(
            "Persisted internal Enphase config-entry state for site %s (%s): keys=%s",
            redact_site_id(str(getattr(self, "site_id", ""))),
            reason,
            changed_keys,
        )
        return True

    def _mark_internal_config_entry_data_update(
        self, before: dict[str, object], after: dict[str, object]
    ) -> None:
        """Avoid reloading this entry for coordinator-owned data persistence."""

        config_entry = getattr(self, "config_entry", None)
        runtime_data = getattr(config_entry, "runtime_data", None)
        mark = getattr(runtime_data, "mark_internal_data_update", None)
        if callable(mark):
            mark(before, after)
            return
        if runtime_data is not None and hasattr(
            runtime_data, "reload_suppression_count"
        ):
            runtime_data.reload_suppression_count = (
                int(getattr(runtime_data, "reload_suppression_count", 0)) + 1
            )

    def _unmark_internal_config_entry_data_update(self) -> None:
        """Undo a reload-suppression mark when Home Assistant made no data change."""

        config_entry = getattr(self, "config_entry", None)
        runtime_data = getattr(config_entry, "runtime_data", None)
        unmark = getattr(runtime_data, "unmark_internal_data_update", None)
        if callable(unmark):
            unmark()
            return
        if runtime_data is not None and hasattr(
            runtime_data, "reload_suppression_count"
        ):
            runtime_data.reload_suppression_count = max(
                0,
                int(getattr(runtime_data, "reload_suppression_count", 0)) - 1,
            )

    def _clear_auth_refresh_rejection_state(self) -> None:
        """Clear the short rejected-refresh streak and cooldown state."""

        self._auth_refresh_rejected_count = 0
        self._auth_refresh_rejected_until = None
        self._auth_refresh_rejected_ends_utc = None

    def _clear_auth_refresh_rejection_state_if_unchanged(
        self, context: RefreshPipelineContext
    ) -> None:
        """Clear stale refresh rejections only when this refresh added none."""

        if self._auth_refresh_suspended_active():
            return
        if (
            int(getattr(self, "_auth_refresh_rejected_count", 0))
            != context.auth_refresh_rejected_count_at_start
        ):
            return
        self._clear_auth_refresh_rejection_state()

    def _clear_auth_refresh_suspension(self, *, persist: bool = True) -> None:
        """Clear stored-credential auto-refresh suspension state."""

        had_state = bool(getattr(self, "_auth_refresh_suspended_until_utc", None))
        self._clear_auth_refresh_rejection_state()
        self._auth_refresh_suspended_until_utc = None
        if persist and had_state:
            self._persist_auth_refresh_suspension_state()

    def _auth_refresh_suspended_active(self) -> bool:
        """Return True while stored-credential auto-refresh is suspended."""

        suspended_until = getattr(self, "_auth_refresh_suspended_until_utc", None)
        if not isinstance(suspended_until, datetime):
            return False
        if suspended_until > dt_util.utcnow():
            return True
        self._clear_auth_refresh_suspension()
        return False

    def _note_auth_refresh_suspended(self, *, suspended_until: datetime) -> None:
        """Persist a long suspension after repeated stored-credential rejection."""

        self._auth_refresh_suspended_until_utc = suspended_until.astimezone(_tz.utc)
        self._persist_auth_refresh_suspension_state()
        diagnostics = getattr(self, "diagnostics", None)
        clear_reauth_issue = getattr(diagnostics, "clear_reauth_issue", None)
        if callable(clear_reauth_issue):
            clear_reauth_issue()

    def _clear_auth_repair_issues_on_success(self) -> None:
        """Clear auth repairs unless auto-refresh suspension should keep reauth visible."""

        diagnostics = getattr(self, "diagnostics", None)
        if diagnostics is None:
            return
        if self._auth_refresh_suspended_active():
            diagnostics.clear_auth_block_issue()
            return
        diagnostics.clear_reauth_issue()

    def _clear_auth_block(self, *, persist: bool = True) -> None:
        """Clear the Enphase auth-block state and its repair issue."""

        had_state = bool(
            getattr(self, "_auth_blocked_until_utc", None)
            or getattr(self, "_auth_block_reason", None)
        )
        self._auth_blocked_until_utc = None
        self._auth_block_reason = None
        diagnostics = getattr(self, "diagnostics", None)
        if diagnostics is not None:
            diagnostics.clear_auth_block_issue()
        if persist and had_state:
            self._persist_auth_block_state()

    def _auth_block_active(self) -> bool:
        """Return True while Enphase appears to be blocking API authentication."""

        blocked_until = getattr(self, "_auth_blocked_until_utc", None)
        if not isinstance(blocked_until, datetime):
            return False
        if blocked_until > dt_util.utcnow():
            return True
        self._clear_auth_block()
        return False

    def _note_auth_blocked(
        self,
        *,
        blocked_until: datetime,
        reason: str,
    ) -> None:
        """Persist a long auth block after Enphase serves the browser login wall."""

        self._auth_blocked_until_utc = blocked_until.astimezone(_tz.utc)
        self._auth_block_reason = str(reason).strip() or None
        self._last_error = "auth_blocked"
        self._persist_auth_block_state()
        diagnostics = getattr(self, "diagnostics", None)
        if diagnostics is not None:
            diagnostics.create_auth_block_issue()

    def _activate_auth_block_from_login_wall(self, err: Unauthorized) -> bool:
        """Persist a long auth block when a login wall follows a rejected refresh."""

        if not isinstance(err, EnphaseLoginWallUnauthorized):
            return False
        if not self._auth_refresh_rejected_active():
            return False
        if self._auth_block_active():
            diagnostics = getattr(self, "diagnostics", None)
            if diagnostics is not None:
                diagnostics.create_auth_block_issue()
            return True
        self.auth_refresh_runtime.note_login_wall_block(
            reason="login_wall_after_refresh_reject"
        )
        _LOGGER.warning(
            "Enphase login wall detected for site %s while auth refresh cooldown was active; blocking automatic retries for %s seconds",
            redact_site_id(self.site_id),
            int(AUTH_BLOCKED_COOLDOWN_S),
        )
        return True

    def _hems_auth_backoff_remaining_s(
        self, *, clear_expired: bool = True
    ) -> int | None:
        """Return remaining HEMS auth backoff seconds and optionally clear expiry."""

        backoff_until = getattr(self, "_hems_auth_backoff_until", None)
        if not isinstance(backoff_until, (int, float)):
            return None
        remaining = float(backoff_until) - time.monotonic()
        if remaining <= 0:
            if clear_expired:
                self._clear_hems_auth_circuit(persist=True, reset_failure_count=False)
            return None
        return max(1, int(remaining + 0.999))

    def _hems_auth_circuit_active(self) -> bool:
        """Return True while optional HEMS/Heat Pump polling is paused."""

        return self._hems_auth_backoff_remaining_s() is not None

    def _hems_auth_backoff_delay_s(self) -> float:
        """Return the next HEMS auth backoff duration."""

        count = max(1, int(getattr(self, "_hems_auth_failure_count", 0) or 0))
        index = min(count - 1, len(HEMS_AUTH_BACKOFF_STEPS_S) - 1)
        return float(HEMS_AUTH_BACKOFF_STEPS_S[index])

    def _hems_auth_exception_details(
        self, err: BaseException
    ) -> tuple[int | None, str] | None:
        """Return auth-like HEMS failure details for errors that should isolate HEMS."""

        if isinstance(err, EnphaseLoginWallUnauthorized):
            return getattr(err, "status", 200), "login_wall"
        if isinstance(err, Unauthorized):
            return getattr(err, "status", 401), "unauthorized"
        if isinstance(err, aiohttp.ClientResponseError) and err.status in (401, 403):
            return int(err.status), "forbidden" if err.status == 403 else "unauthorized"
        return None

    def _hems_auth_repair_context_available(self) -> bool:
        """Return True when HEMS auth failures should be surfaced to the user."""

        selected = getattr(self, "_selected_type_keys", None)
        if selected is not None:
            return self._heatpump_hems_polling_enabled()
        inventory_view = getattr(self, "inventory_view", None)
        has_type = getattr(inventory_view, "has_type", None)
        if callable(has_type):
            try:
                if has_type("heatpump"):
                    return True
            except Exception:  # noqa: BLE001 - defensive diagnostics guard
                pass
        if bool(getattr(self, "_heatpump_known_present", False)):
            return True
        runtime = getattr(self, "heatpump_runtime", None)
        established = getattr(runtime, "heatpump_entities_established", None)
        if callable(established):
            try:
                return bool(established())
            except Exception:  # noqa: BLE001 - defensive diagnostics guard
                return False
        return False

    def _heatpump_hems_polling_enabled(self) -> bool:
        """Return whether configured device groups require Heat Pump HEMS polling."""

        selected = getattr(self, "_selected_type_keys", None)
        if selected is None:
            return True
        return any(normalize_type_key(key) == "heatpump" for key in selected)

    def _clear_disabled_heatpump_hems_auth_state(self) -> None:
        """Clear auth state created only by disabled Heat Pump HEMS endpoints."""

        if self._heatpump_hems_polling_enabled():
            return
        if self._hems_auth_last_endpoint not in _HEATPUMP_HEMS_AUTH_ENDPOINTS:
            return
        self._clear_hems_auth_circuit(persist=True, reset_failure_count=True)

    def note_hems_auth_failure(self, err: BaseException, *, endpoint: str) -> bool:
        """Record optional HEMS authentication failure for a feature runtime."""

        return self._note_hems_auth_failure(err, endpoint=endpoint)

    def note_hems_auth_success(self, *, endpoint: str | None = None) -> None:
        """Record optional HEMS authentication recovery for a feature runtime."""

        self._note_hems_auth_success(endpoint=endpoint)

    def skip_hems_polling_due_to_auth_circuit(self, *, endpoint: str) -> bool:
        """Expose HEMS authentication admission to feature runtimes."""

        return self._skip_hems_polling_due_to_auth_circuit(endpoint=endpoint)

    def _note_hems_auth_failure(
        self,
        err: BaseException,
        *,
        endpoint: str,
    ) -> bool:
        """Open the optional HEMS auth circuit for HEMS-only auth failures."""

        details = self._hems_auth_exception_details(err)
        if details is None:
            return False
        status, reason = details
        self._hems_auth_failure_count = (
            int(getattr(self, "_hems_auth_failure_count", 0) or 0) + 1
        )
        delay = self._hems_auth_backoff_delay_s()
        now = dt_util.utcnow()
        self._hems_auth_last_failure_utc = now
        self._hems_auth_last_endpoint = redact_text(
            endpoint,
            site_ids=(self.site_id,),
            max_length=256,
        )
        self._hems_auth_last_status = status
        self._hems_auth_last_reason = reason
        self._hems_auth_backoff_until = time.monotonic() + delay
        self._hems_auth_backoff_ends_utc = now + timedelta(seconds=delay)
        self._last_error = "hems_auth_degraded"
        self._persist_hems_auth_circuit_state()
        repair_context_available = self._hems_auth_repair_context_available()
        diagnostics = getattr(self, "diagnostics", None)
        if diagnostics is not None:
            repairs_enabled = bool(
                getattr(diagnostics, "degraded_service_repair_issues_enabled", True)
            )
            if repair_context_available or not repairs_enabled:
                diagnostics.create_hems_auth_degraded_issue()
            else:
                clear_issue = getattr(
                    diagnostics, "clear_hems_auth_degraded_issue", None
                )
                if callable(clear_issue):
                    clear_issue()
        log_hems_auth_failure = (
            _LOGGER.warning if repair_context_available else _LOGGER.debug
        )
        log_hems_auth_failure(
            "Pausing optional HEMS polling for site %s after HEMS auth failure: endpoint=%s status=%s reason=%s failure_count=%s retry_at=%s",
            redact_site_id(self.site_id),
            self._hems_auth_last_endpoint,
            status,
            reason,
            self._hems_auth_failure_count,
            self._format_auth_blocked_until(self._hems_auth_backoff_ends_utc)
            or self._hems_auth_backoff_ends_utc,
        )
        return True

    def _note_hems_auth_success(self, *, endpoint: str | None = None) -> None:
        """Record successful optional HEMS polling and clear any HEMS auth circuit."""

        had_circuit = bool(
            getattr(self, "_hems_auth_backoff_until", None)
            or getattr(self, "_hems_auth_last_reason", None)
            or int(getattr(self, "_hems_auth_failure_count", 0) or 0)
        )
        self._clear_hems_auth_circuit(persist=False, reset_failure_count=True)
        if endpoint:
            self._hems_auth_last_endpoint = redact_text(
                endpoint,
                site_ids=(self.site_id,),
                max_length=256,
            )
        self._hems_auth_last_success_utc = dt_util.utcnow()
        if had_circuit:
            _LOGGER.info(
                "Optional HEMS polling recovered for site %s",
                redact_site_id(self.site_id),
            )
            self._persist_hems_auth_circuit_state()

    def _clear_hems_auth_circuit(
        self,
        *,
        persist: bool = True,
        reset_failure_count: bool = True,
    ) -> None:
        """Clear optional HEMS auth backoff state without touching global auth."""

        had_state = bool(
            getattr(self, "_hems_auth_backoff_until", None)
            or getattr(self, "_hems_auth_backoff_ends_utc", None)
            or getattr(self, "_hems_auth_last_reason", None)
            or getattr(self, "_hems_auth_last_status", None) is not None
            or getattr(self, "_hems_auth_last_failure_utc", None)
            or int(getattr(self, "_hems_auth_failure_count", 0) or 0)
        )
        backoff_until = getattr(self, "_hems_auth_backoff_until", None)
        self._hems_auth_backoff_until = None
        self._hems_auth_backoff_ends_utc = None
        if backoff_until is not None:
            self.inventory_runtime.clear_hems_auth_backoff()
            self.heatpump_runtime.clear_hems_auth_backoff()
        if reset_failure_count:
            self._hems_auth_last_endpoint = None
            self._hems_auth_last_status = None
            self._hems_auth_last_reason = None
            self._hems_auth_last_failure_utc = None
            self._hems_auth_failure_count = 0
        diagnostics = getattr(self, "diagnostics", None)
        clear_issue = getattr(diagnostics, "clear_hems_auth_degraded_issue", None)
        if callable(clear_issue):
            clear_issue()
        if persist and had_state:
            self._persist_hems_auth_circuit_state()

    def _skip_hems_polling_due_to_auth_circuit(self, *, endpoint: str) -> bool:
        """Return True when a HEMS poll should fail fast due to active backoff."""

        remaining = self._hems_auth_backoff_remaining_s()
        if remaining is None:
            return False
        _LOGGER.debug(
            "Skipping optional HEMS polling for site %s while auth circuit is active: endpoint=%s remaining_s=%s",
            redact_site_id(self.site_id),
            redact_text(endpoint, site_ids=(self.site_id,), max_length=256),
            remaining,
        )
        return True

    def _hems_auth_manual_clear_retry_after_seconds(self) -> int | None:
        """Return remaining seconds for manual HEMS backoff clear throttling."""

        cooldown_until = getattr(self, "_hems_auth_manual_clear_until", None)
        if not isinstance(cooldown_until, (int, float)):
            return None
        remaining = float(cooldown_until) - time.monotonic()
        if remaining > 0:
            return max(1, int(remaining + 0.999))
        self._hems_auth_manual_clear_until = None
        return None

    async def async_clear_hems_auth_backoff(self) -> dict[str, object]:
        """Clear optional HEMS auth backoff without attempting password login."""

        retry_after = self._hems_auth_manual_clear_retry_after_seconds()
        if retry_after is not None:
            response: dict[str, object] = {
                "site_id": str(self.site_id),
                "success": False,
                "reason": "manual_clear_cooldown_active",
                "retry_after_seconds": retry_after,
            }
            if isinstance(self._hems_auth_backoff_ends_utc, datetime):
                response["hems_backoff_until"] = (
                    self._hems_auth_backoff_ends_utc.isoformat()
                )
            return response
        self._hems_auth_manual_clear_until = (
            time.monotonic() + HEMS_AUTH_MANUAL_CLEAR_COOLDOWN_S
        )
        was_active = self._hems_auth_circuit_active()
        backoff_until = (
            self._hems_auth_backoff_ends_utc.isoformat()
            if isinstance(self._hems_auth_backoff_ends_utc, datetime)
            else None
        )
        self._clear_hems_auth_circuit(persist=True, reset_failure_count=False)
        await self.async_request_refresh()
        response = {
            "site_id": str(self.site_id),
            "success": True,
            "reason": "cleared" if was_active else "not_active",
        }
        if backoff_until:
            response["hems_backoff_until"] = backoff_until
        return response

    def _blocked_auth_failure_message(self) -> str:
        """Return the user-facing auth-block failure message."""

        blocked_until = self._format_auth_blocked_until(self._auth_blocked_until_utc)
        if blocked_until:
            return (
                "Enphase authentication is temporarily blocked; wait until "
                f"{blocked_until} before automatic retries resume. Manual "
                "reauthentication can clear the block earlier if Enphase accepts it."
            )
        return "Enphase authentication is temporarily blocked; retry later."

    def _auth_block_retry_after_s(self) -> int | None:
        """Return remaining auth-block seconds for coordinator retry scheduling."""

        blocked_until = getattr(self, "_auth_blocked_until_utc", None)
        if not isinstance(blocked_until, datetime):
            return None
        remaining = (blocked_until - dt_util.utcnow()).total_seconds()
        if remaining <= 0:
            return None
        return max(1, int(remaining + 0.999))

    def _auth_block_update_failed(self) -> UpdateFailed:
        """Return a recoverable update failure while Enphase auth is blocked."""

        self._last_error = "auth_blocked"
        self.last_failure_utc = dt_util.utcnow()
        self.last_failure_status = None
        self.last_failure_description = self._blocked_auth_failure_message()
        self.last_failure_response = self.last_failure_description
        self.last_failure_source = "auth"
        self.last_failure_endpoint = None
        self._network_errors = 0
        self._http_errors = 0
        self._payload_errors = 0
        self.payload_failure_kind = None

        return UpdateFailed(
            self._blocked_auth_failure_message(),
            retry_after=self._auth_block_retry_after_s(),
        )

    async def _attempt_auto_refresh(self) -> bool:
        """Attempt to refresh authentication using stored credentials.

        Implementation lives on :class:`~custom_components.enphase_ev.auth_refresh_runtime.AuthRefreshRuntime`.
        """

        return await self.auth_refresh_runtime.attempt_auto_refresh()

    async def async_try_reauth_now(self) -> ManualAuthRefreshResult:
        """Attempt one manual stored-credential reauthentication."""

        return await self.auth_refresh_runtime.attempt_manual_refresh()

    def _clear_auth_refresh_task(self, task: asyncio.Task[bool]) -> None:
        """Clear the shared auth-refresh task once it completes (delegates to ``AuthRefreshRuntime``)."""

        self.auth_refresh_runtime.clear_auth_refresh_task(task)

    def _auth_refresh_rejected_active(self) -> bool:
        """Return True while stored-credential refresh is in cooldown (delegates to ``AuthRefreshRuntime``)."""

        return self.auth_refresh_runtime.auth_refresh_rejected_active()

    def _note_auth_refresh_rejected(self, message: str) -> None:
        """Start a cooldown after stored credentials are rejected (delegates to ``AuthRefreshRuntime``)."""

        self.auth_refresh_runtime.note_auth_refresh_rejected(message)

    def _auth_refresh_recent_success_active(self) -> bool:
        """Return True when a recent successful refresh can satisfy stale 401s (delegates to ``AuthRefreshRuntime``)."""

        return self.auth_refresh_runtime.auth_refresh_recent_success_active()

    async def _async_run_auto_refresh(self) -> bool:
        """Run one stored-credential refresh attempt for all concurrent waiters (delegates to ``AuthRefreshRuntime``)."""

        return await self.auth_refresh_runtime.async_run_auto_refresh()

    async def _handle_client_unauthorized(self) -> bool:
        """Handle client Unauthorized responses and retry when possible."""

        if not self.runtime_active:
            return False
        self._last_error = "unauthorized"
        self._unauth_errors += 1
        refreshed = await self._attempt_auto_refresh()
        if not self.runtime_active:
            return False
        if refreshed:
            self._unauth_errors = 0
            self.diagnostics.clear_reauth_issue()
            return True

        if self._auth_block_active():
            self.diagnostics.create_auth_block_issue()
            raise self._auth_block_update_failed()

        self.diagnostics.clear_reauth_issue()

        raise ConfigEntryAuthFailed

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
        return await self.evse_runtime.async_start_charging(
            sn,
            requested_amps=requested_amps,
            connector_id=connector_id,
            hold_seconds=hold_seconds,
            allow_unplugged=allow_unplugged,
            fallback_amps=fallback_amps,
        )

    async def async_stop_charging(
        self,
        sn: str,
        *,
        hold_seconds: float = 90.0,
        fast_seconds: int = 60,
        allow_unplugged: bool = True,
    ) -> object:
        return await self.evse_runtime.async_stop_charging(
            sn,
            hold_seconds=hold_seconds,
            fast_seconds=fast_seconds,
            allow_unplugged=allow_unplugged,
        )

    def charging_command_token(self, sn: str) -> object:
        """Capture charger command ordering across an awaited setpoint refresh."""

        return self.evse_runtime.charging_command_token(sn)

    def schedule_amp_restart(
        self,
        sn: str,
        delay: float = AMP_RESTART_DELAY_S,
        *,
        expected_token: object | None = None,
    ) -> None:
        self.evse_runtime.schedule_amp_restart(sn, delay, expected_token=expected_token)

    async def _async_restart_after_amp_change(self, sn: str, delay: float) -> None:
        await self.evse_runtime.async_restart_after_amp_change(sn, delay)

    async def async_trigger_ocpp_message(self, sn: str, message: str) -> object:
        """Trigger an OCPP message with auth retry and fast follow-up poll."""
        sn_str = str(sn)

        if self.cached_reload or not self.runtime_active:
            require_evse_control_status(self, sn_str)
        with cached_evse_dispatch_scope(self, sn_str):
            result = await self.client.trigger_message(sn_str, message)
        if self.runtime_active:
            self.kick_fast(60)
            await self.async_request_refresh()
        return result

    def _persist_tokens(self, tokens: AuthTokens) -> None:
        if not self.config_entry:
            return
        merged = dict(self.config_entry.data)
        updates = {
            CONF_COOKIE: tokens.cookie or "",
            CONF_EAUTH: tokens.access_token,
            CONF_ACCESS_TOKEN: tokens.access_token,
            CONF_SESSION_ID: tokens.session_id,
            CONF_TOKEN_EXPIRES_AT: tokens.token_expires_at,
            CONF_AUTH_REFRESH_ATTEMPT_COUNT: getattr(
                self, "_auth_refresh_attempt_count", 0
            ),
            CONF_AUTH_REFRESH_SUCCESS_COUNT: getattr(
                self, "_auth_refresh_success_count", 0
            ),
            CONF_AUTH_REFRESH_FAILURE_COUNT: getattr(
                self, "_auth_refresh_failure_count", 0
            ),
            CONF_AUTH_REFRESH_SUSPENDED_UNTIL: None,
            CONF_AUTH_BLOCKED_UNTIL: None,
            CONF_AUTH_BLOCK_REASON: None,
            CONF_HEMS_AUTH_BACKOFF_UNTIL: None,
            CONF_HEMS_AUTH_FAILURE_COUNT: None,
            CONF_HEMS_AUTH_LAST_FAILURE_UTC: None,
            CONF_HEMS_AUTH_LAST_ENDPOINT: None,
            CONF_HEMS_AUTH_LAST_STATUS: None,
            CONF_HEMS_AUTH_LAST_REASON: None,
        }
        for key, value in updates.items():
            if value is None:
                merged.pop(key, None)
            else:
                merged[key] = value
        self._clear_auth_refresh_rejection_state()
        self._auth_refresh_suspended_until_utc = None
        self._auth_blocked_until_utc = None
        self._auth_block_reason = None
        self._clear_hems_auth_circuit(persist=False, reset_failure_count=True)
        diagnostics = getattr(self, "diagnostics", None)
        if diagnostics is not None:
            diagnostics.clear_reauth_issue()
        self._async_update_config_entry_data_internal(
            merged,
            reason="tokens",
        )

    def kick_fast(self, seconds: int = 60) -> None:
        self.evse_runtime.kick_fast(seconds)

    def _streaming_active(self) -> bool:
        return self.evse_runtime.streaming_active()

    def _clear_streaming_state(self) -> None:
        self.evse_runtime.clear_streaming_state()

    def _streaming_response_ok(self, response: object) -> bool:
        return EvseRuntime.streaming_response_ok(response)

    def _streaming_duration_s(self, response: object) -> float:
        return EvseRuntime.streaming_duration_s(response)

    async def async_start_streaming(
        self,
        *,
        manual: bool = False,
        serial: str | None = None,
        expected_state: bool | None = None,
    ) -> None:
        await self.evse_runtime.async_start_streaming(
            manual=manual,
            serial=serial,
            expected_state=expected_state,
        )

    async def async_stop_streaming(self, *, manual: bool = False) -> None:
        await self.evse_runtime.async_stop_streaming(manual=manual)

    def _schedule_stream_stop(self, *, force: bool = False) -> None:
        self.evse_runtime.schedule_stream_stop(force=force)

    def _record_actual_charging(self, sn: str, charging: bool | None) -> None:
        self.evse_runtime.record_actual_charging(sn, charging)

    def set_charging_expectation(
        self,
        sn: str,
        should_charge: bool,
        hold_for: float = 90.0,
    ) -> None:
        self.evse_runtime.set_charging_expectation(sn, should_charge, hold_for)

    def _slow_interval_floor(self) -> int:
        return self.evse_runtime.slow_interval_floor()

    def _refresh_backoff_delay(
        self, failures: int, jitter_max: float, error: Exception
    ) -> float:
        """Bound local retries while preserving slow polling and provider limits."""
        floor = float(self._slow_interval_floor())
        ceiling = max(300.0, floor)
        base = floor * float(2 ** min(failures - 1, 3))
        # Sample inside the window so clients stay staggered at saturation.
        low = max(floor, min(base, ceiling * 0.9))
        high = min(ceiling, base * jitter_max)
        return max(
            low, random.uniform(low, high), self._retry_after_delay(error) or 0.0
        )

    def _start_refresh_backoff(self, delay: float) -> None:
        """Keep the request guard and recovery timer on the same schedule."""
        self._backoff_until = time.monotonic() + delay
        self._schedule_backoff_timer(delay)

    def _clear_backoff_timer(self) -> None:
        if self._backoff_cancel:
            try:
                self._backoff_cancel()
            except Exception:
                pass
            self._backoff_cancel = None
        self.backoff_ends_utc = None

    @property
    def scheduler_backoff_until(self) -> float | None:
        """Return the shared monotonic scheduler deadline for deferred reads."""
        return getattr(self, "_scheduler_backoff_until", None)

    def _scheduler_backoff_active(self) -> bool:
        """Return True when scheduler requests are in backoff."""
        backoff_until = self.scheduler_backoff_until
        return bool(backoff_until and time.monotonic() < backoff_until)

    def scheduler_backoff_active(self) -> bool:
        """Public wrapper for scheduler backoff state."""

        return self._scheduler_backoff_active()

    def _scheduler_backoff_delay(self) -> float:
        # Scheduler outages are usually service-side and transient. Tie the
        # retry floor to the slow poll interval so repair issues remain visible
        # without hammering the optional scheduler service.
        slow_floor = float(self._slow_interval_floor())
        backoff_multiplier = 2 ** min(self._scheduler_failures - 1, 3)
        return float(max(30.0, min(600.0, slow_floor * backoff_multiplier)))

    @property
    def scheduler_available(self) -> bool:
        """Return True when scheduler-dependent features are usable."""
        return bool(
            getattr(self, "_scheduler_available", True)
            and not self._scheduler_backoff_active()
        )

    @property
    def scheduler_last_error(self) -> str | None:
        return getattr(self, "_scheduler_last_error", None)

    def evse_schedule_control_available(self, serial: str) -> bool:
        """Require a confirmed schedule read before editing it after reload."""
        return self.schedule_sync.control_available(serial)

    def evse_charge_mode_control_available(self, serial: str) -> bool:
        """Report per-charger scheduler readiness to the platform."""
        return self.evse_runtime.charge_mode_control_ready(serial)

    def evse_app_auth_control_available(self, serial: str) -> bool:
        """Report current charger authentication control capability."""
        return (
            self.auth_settings_available
            and self.evse_runtime.app_auth_control_ready(serial)
        )

    def evse_default_charge_level_control_available(self, serial: str) -> bool:
        """Report current charger default-level control capability."""
        return self.evse_runtime.default_charge_level_control_ready(serial)

    def evse_green_battery_control_available(self, serial: str) -> bool:
        """Report availability for the site's or charger's battery preference."""
        return self.evse_runtime.green_battery_control_ready(serial)

    def battery_ev_preference_control_readiness(self) -> bool | None:
        """Return readiness when the battery owns the site-wide preference."""
        if (
            self.battery_ev_preferences_discovered
            or self.battery_ai_optimisation_active
        ):
            return self.battery_ev_preferences_available
        return None

    def _mark_scheduler_available(self) -> None:
        if getattr(self, "_scheduler_available", True) and not getattr(
            self, "_scheduler_issue_reported", False
        ):
            return
        self._scheduler_available = True
        self._scheduler_failures = 0
        self._scheduler_last_error = None
        self._scheduler_last_failure_utc = None
        self._scheduler_backoff_until = None
        self._scheduler_backoff_ends_utc = None
        self.diagnostics.clear_scheduler_issue()

    def mark_scheduler_available(self) -> None:
        """Public wrapper used by entities and helper managers."""

        self._mark_scheduler_available()

    def _note_scheduler_unavailable(
        self,
        err: Exception | str | None = None,
        *,
        status: int | None = None,
        raw_payload: str | None = None,
    ) -> None:
        """Record scheduler outage and raise a repair issue."""
        reason = redact_text(err, site_ids=(self.site_id,)) if err else ""
        if not reason:
            reason = "Scheduler unavailable"
        self._scheduler_available = False
        self._scheduler_failures += 1
        self._scheduler_last_error = reason
        self._scheduler_last_failure_utc = dt_util.utcnow()
        delay = self._scheduler_backoff_delay()
        self._scheduler_backoff_until = time.monotonic() + delay
        try:
            self._scheduler_backoff_ends_utc = dt_util.utcnow() + timedelta(
                seconds=delay
            )
        except Exception:
            self._scheduler_backoff_ends_utc = None
        self._last_error = reason
        self.last_failure_utc = self._scheduler_last_failure_utc
        self.last_failure_status = status
        self.last_failure_description = "Scheduler unavailable"
        self.last_failure_response = (
            redact_text(raw_payload, site_ids=(self.site_id,))
            if raw_payload
            else reason
        )
        self.last_failure_source = "scheduler"
        self.diagnostics.report_scheduler_issue()

    def note_scheduler_unavailable(
        self,
        err: Exception | str | None = None,
        *,
        status: int | None = None,
        raw_payload: str | None = None,
    ) -> None:
        """Public wrapper used by entities and helper managers."""

        self._note_scheduler_unavailable(err, status=status, raw_payload=raw_payload)

    def _auth_settings_backoff_active(self) -> bool:
        """Return True when auth settings requests are in backoff."""
        backoff_until = getattr(self, "_auth_settings_backoff_until", None)
        return bool(backoff_until and time.monotonic() < backoff_until)

    def _auth_settings_backoff_delay(self) -> float:
        # Auth settings share the EVSE control plane, so use the same bounded
        # exponential shape as scheduler backoff when the optional endpoint is
        # unavailable.
        slow_floor = float(self._slow_interval_floor())
        backoff_multiplier = 2 ** min(self._auth_settings_failures - 1, 3)
        return float(max(30.0, min(600.0, slow_floor * backoff_multiplier)))

    @property
    def auth_settings_available(self) -> bool:
        """Return True when auth settings features are usable."""
        return bool(
            getattr(self, "_auth_settings_available", True)
            and not self._auth_settings_backoff_active()
        )

    @property
    def auth_settings_last_error(self) -> str | None:
        return getattr(self, "_auth_settings_last_error", None)

    @staticmethod
    def _normalize_battery_profile_key(value: object) -> str | None:
        return BatteryRuntime.normalize_battery_profile_key(value)

    def _battery_profile_label(self, profile: str | None) -> str | None:
        return translated_battery_profile_label(profile, hass=self.hass)

    @staticmethod
    def _normalize_battery_sub_type(value: object) -> str | None:
        if value is None:
            return None
        try:
            normalized = str(value).strip().lower()
        except Exception:  # noqa: BLE001
            return None
        return normalized or None

    @staticmethod
    def normalize_battery_sub_type(value: object) -> str | None:
        return EnphaseCoordinator._normalize_battery_sub_type(value)

    @staticmethod
    def _coerce_optional_int(value: object) -> int | None:
        return helper_coerce_optional_int(value)

    @staticmethod
    def coerce_optional_int(value: object) -> int | None:
        return EnphaseCoordinator._coerce_optional_int(value)

    @staticmethod
    def _coerce_optional_float(value: object) -> float | None:
        return coerce_optional_float(value)

    @staticmethod
    def _coerce_optional_kwh(value: object) -> float | None:
        coerced = EnphaseCoordinator._coerce_optional_float(value)
        if coerced is None:
            return None
        try:
            return round(coerced, 2)
        except Exception:  # noqa: BLE001
            return coerced

    @staticmethod
    def _coerce_optional_text(value: object) -> str | None:
        return coerce_optional_text(value)

    @staticmethod
    def coerce_optional_text(value: object) -> str | None:
        return EnphaseCoordinator._coerce_optional_text(value)

    @staticmethod
    def _normalize_battery_grid_mode(value: object) -> str | None:
        if value is None:
            return None
        try:
            raw = str(value).strip()
        except Exception:  # noqa: BLE001
            return None
        if not raw:
            return None
        return raw

    @staticmethod
    def _battery_grid_mode_key(value: str | None) -> str | None:
        if value is None:
            return None
        try:
            normalized = str(value).strip().lower().replace("-", "").replace("_", "")
        except Exception:  # noqa: BLE001
            return None
        return normalized or None

    def _battery_grid_mode_label(self, mode: str | None) -> str | None:
        return battery_grid_mode_label(mode, hass=self.hass)

    @staticmethod
    def _normalize_minutes_of_day(value: object) -> int | None:
        if value is None:
            return None
        try:
            minutes = int(str(value).strip())
        except Exception:  # noqa: BLE001
            return None
        if minutes < 0 or minutes >= 24 * 60:
            return None
        return minutes

    @staticmethod
    def normalize_minutes_of_day(value: object) -> int | None:
        return EnphaseCoordinator._normalize_minutes_of_day(value)

    @staticmethod
    def _minutes_of_day_to_time(value: int | None) -> dt_time | None:
        if value is None:
            return None
        normalized = EnphaseCoordinator._normalize_minutes_of_day(value)
        if normalized is None:
            return None
        hours = normalized // 60
        minutes = normalized % 60
        return dt_time(hour=hours, minute=minutes)

    @staticmethod
    def _time_to_minutes_of_day(value: dt_time | None) -> int | None:
        if value is None:
            return None
        try:
            return int(value.hour) * 60 + int(value.minute)
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def time_to_minutes_of_day(value: dt_time | None) -> int | None:
        return EnphaseCoordinator._time_to_minutes_of_day(value)

    @staticmethod
    def _redact_battery_payload(value: object) -> object:
        return redact_battery_payload(value)

    def redact_battery_payload(self, value: object) -> object:
        return self._redact_battery_payload(value)

    @property
    def battery_pending_age_seconds(self) -> int | None:
        requested_at = getattr(self, "_battery_pending_requested_at", None)
        if requested_at is None:
            return None
        try:
            now = dt_util.utcnow()
            age = int((now - requested_at).total_seconds())
        except Exception:
            return None
        return age if age >= 0 else 0

    @property
    def battery_profile(self) -> str | None:
        return getattr(self, "_battery_profile", None)

    @property
    def battery_live_profile(self) -> str | None:
        return getattr(self, "_battery_live_profile", None)

    @property
    def _battery_live_profile_for_display(self) -> str | None:
        runtime = getattr(self, "battery_runtime", None)
        if isinstance(runtime, BatteryRuntime):
            return runtime.live_profile_for_display
        return self.battery_live_profile

    @property
    def battery_displayed_profile(self) -> str | None:
        live = self._battery_live_profile_for_display
        if live is not None and self.battery_live_profile is None:
            return live
        fallback = live or self.battery_profile
        profile = current_control_value(
            self,
            "system_profile",
            "profile_key",
            fallback,
        )
        return (
            fallback if profile is None and fallback == "ai_optimisation" else profile
        )

    @property
    def battery_ai_optimisation_active(self) -> bool:
        return self.battery_runtime.ai_optimisation_active

    @property
    def battery_ai_optimisation_blocks_writes(self) -> bool:
        return self.battery_runtime.ai_optimisation_blocks_writes

    def assert_ai_managed_battery_settings_writable(self) -> None:
        self.battery_runtime.assert_ai_managed_settings_writable()

    def battery_ai_managed_grid_control_state(
        self, family: AIGridControl
    ) -> bool | None:
        return self.battery_runtime.ai_managed_grid_control_state(family)

    @property
    def battery_ev_charge_limit(self) -> int | None:
        return self.battery_runtime.ev_preferences.displayed_limit

    @property
    def battery_ev_charge_enabled(self) -> bool:
        return self.battery_runtime.ev_preferences.displayed_enabled

    @property
    def battery_ev_charge_minimum(self) -> int:
        return self.battery_runtime.ev_preferences.displayed_minimum

    @property
    def battery_ev_preferences_available(self) -> bool:
        return self.battery_runtime.ev_preferences.available

    @property
    def battery_ev_preferences_discovered(self) -> bool:
        return self.battery_runtime.ev_preferences.seen

    @property
    def battery_effective_profile(self) -> str | None:
        optimistic_profile = self.battery_runtime.optimistic_battery_profile()
        if optimistic_profile is not None:
            return optimistic_profile
        return getattr(self, "_battery_profile", None) or self.battery_live_profile

    @property
    def battery_profile_pending(self) -> bool:
        return getattr(self, "_battery_pending_profile", None) is not None

    @property
    def battery_reserve_acknowledgement_supersedes_backend_pending(self) -> bool:
        """Whether the backend pending flag was observed before the reserve reply."""
        return self.battery_runtime.reserve_acknowledgement_supersedes_backend_pending

    @property
    def battery_pending_requested_at(self) -> datetime | None:
        return getattr(self, "_battery_pending_requested_at", None)

    @property
    def battery_effective_backup_percentage(self) -> int | None:
        optimistic_reserve = self.battery_runtime.optimistic_battery_reserve()
        if optimistic_reserve is not None:
            return optimistic_reserve
        return getattr(self, "_battery_backup_percentage", None)

    @property
    def battery_effective_operation_mode_sub_type(self) -> str | None:
        optimistic_sub_type = self.battery_runtime.optimistic_battery_sub_type()
        if optimistic_sub_type is not None:
            return optimistic_sub_type
        return getattr(self, "_battery_operation_mode_sub_type", None)

    @property
    def battery_selected_profile(self) -> str | None:
        return getattr(self, "_battery_pending_profile", None) or (
            self.battery_effective_profile
        )

    @property
    def battery_selected_backup_percentage(self) -> int | None:
        return (
            getattr(self, "_battery_pending_reserve", None)
            if getattr(self, "_battery_pending_reserve", None) is not None
            and self.battery_runtime.pending_reserve_mqtt_outcome is None
            else self.battery_effective_backup_percentage
        )

    @property
    def battery_selected_operation_mode_sub_type(self) -> str | None:
        return (
            getattr(self, "_battery_pending_sub_type", None)
            if getattr(self, "_battery_pending_profile", None)
            in {"cost_savings", "ai_optimisation"}
            else self.battery_effective_operation_mode_sub_type
        )

    @property
    def battery_pending_profile(self) -> str | None:
        return getattr(self, "_battery_pending_profile", None)

    @property
    def battery_pending_backup_percentage(self) -> int | None:
        return getattr(self, "_battery_pending_reserve", None)

    @property
    def battery_pending_operation_mode_sub_type(self) -> str | None:
        return getattr(self, "_battery_pending_sub_type", None)

    @property
    def battery_has_encharge(self) -> bool | None:
        return getattr(self, "_battery_has_encharge", None)

    @property
    def battery_has_acb(self) -> bool | None:
        return getattr(self, "_battery_has_acb", None)

    @property
    def battery_is_charging_modes_enabled(self) -> bool | None:
        return getattr(self, "_battery_is_charging_modes_enabled", None)

    @property
    def battery_show_battery_backup_percentage(self) -> bool | None:
        return getattr(self, "_battery_show_battery_backup_percentage", None)

    @property
    def battery_is_emea(self) -> bool | None:
        return getattr(self, "_battery_is_emea", None)

    @property
    def battery_show_storm_guard(self) -> bool | None:
        return getattr(self, "_battery_show_storm_guard", None)

    @property
    def battery_show_production(self) -> bool | None:
        return getattr(self, "_battery_show_production", None)

    @property
    def battery_show_consumption(self) -> bool | None:
        return getattr(self, "_battery_show_consumption", None)

    @property
    def battery_has_enpower(self) -> bool | None:
        return getattr(self, "_battery_has_enpower", None)

    @property
    def battery_country_code(self) -> str | None:
        return getattr(self, "_battery_country_code", None)

    @property
    def battery_region(self) -> str | None:
        return getattr(self, "_battery_region", None)

    @property
    def battery_locale(self) -> str | None:
        return getattr(self, "_battery_locale", None)

    @property
    def battery_timezone(self) -> str | None:
        return getattr(self, "_battery_timezone", None)

    @property
    def battery_feature_details(self) -> dict[str, object]:
        details = getattr(self, "_battery_feature_details", None)
        if not isinstance(details, dict):
            return {}
        return dict(details)

    @property
    def battery_user_is_owner(self) -> bool | None:
        return getattr(self, "_battery_user_is_owner", None)

    @property
    def battery_user_is_installer(self) -> bool | None:
        return getattr(self, "_battery_user_is_installer", None)

    @property
    def battery_write_access_confirmed(self) -> bool:
        owner = self.battery_user_is_owner
        installer = self.battery_user_is_installer
        return owner is True or installer is True

    @staticmethod
    def _battery_control_to_dict(
        value: BatteryControlCapability | None,
    ) -> dict[str, bool | None] | None:
        if value is None:
            return None
        return {
            "show": value.show,
            "enabled": value.enabled,
            "locked": value.locked,
            "show_day_schedule": value.show_day_schedule,
            "schedule_supported": value.schedule_supported,
            "force_schedule_supported": value.force_schedule_supported,
            "force_schedule_opted": value.force_schedule_opted,
        }

    @staticmethod
    def _battery_control_field(
        value: BatteryControlCapability | None, field_name: str
    ) -> bool | None:
        if value is None:
            return None
        field = getattr(value, field_name)
        return field if isinstance(field, bool) else None

    @property
    def battery_site_status_code(self) -> str | None:
        return getattr(self, "_battery_site_status_code", None)

    @property
    def battery_site_status_text(self) -> str | None:
        return getattr(self, "_battery_site_status_text", None)

    @property
    def battery_site_status_severity(self) -> str | None:
        return getattr(self, "_battery_site_status_severity", None)

    @property
    def battery_aggregate_charge_pct(self) -> float | None:
        value = getattr(self, "_battery_aggregate_charge_pct", None)
        if value is None:
            return None
        try:
            return float(value)
        except Exception:  # noqa: BLE001
            return None

    @property
    def battery_aggregate_status(self) -> str | None:
        value = getattr(self, "_battery_aggregate_status", None)
        if value is None:
            return None
        try:
            text = str(value).strip().lower()
        except Exception:  # noqa: BLE001
            return None
        return text or None

    @property
    def battery_charge_poll_received_at(self) -> datetime | None:
        """Return the local receipt time of the normalized battery summary."""
        return cast(datetime | None, self.battery_state._battery_summary_sample_utc)

    @property
    def battery_aggregate_status_details(self) -> dict[str, object]:
        details = getattr(self, "_battery_aggregate_status_details", None)
        if not isinstance(details, dict):
            return {}
        return dict(details)

    @property
    def battery_status_payload(self) -> dict[str, object] | None:
        payload = getattr(self, "_battery_status_payload", None)
        if not isinstance(payload, dict):
            return None
        return dict(payload)

    @property
    def battery_backup_history_events(self) -> list[dict[str, object]]:
        events = getattr(self, "_battery_backup_history_events", None)
        if not isinstance(events, list):
            return []
        out: list[dict[str, object]] = []
        for item in events:
            if isinstance(item, dict):
                out.append(dict(item))
        return out

    @property
    def battery_status_summary(self) -> dict[str, object]:
        details = dict(getattr(self, "_battery_aggregate_status_details", {}) or {})
        details["aggregate_charge_pct"] = self.battery_aggregate_charge_pct
        details["aggregate_status"] = self.battery_aggregate_status
        details["battery_order"] = self.iter_battery_serials()
        return details

    @property
    def battery_profile_option_keys(self) -> list[str]:
        options: list[str] = ["self-consumption"]
        if getattr(self, "_battery_show_savings_mode", None):
            options.append("cost_savings")
        if getattr(self, "_battery_show_ai_optimisation_mode", None):
            options.append("ai_optimisation")
        elif getattr(self, "_battery_show_ai_opti_savings_mode", None):
            options.append("ai_optimisation")
        if getattr(self, "_battery_show_full_backup", None):
            options.append("backup_only")
        current = getattr(self, "_battery_profile", None)
        if current:
            options.append(current)
        live = self._battery_live_profile_for_display
        if live:
            options.append(live)
        pending = getattr(self, "_battery_pending_profile", None)
        if pending:
            options.append(pending)
        return [item for item in dict.fromkeys(options) if item]

    @property
    def battery_profile_option_labels(self) -> dict[str, str]:
        labels: dict[str, str] = {}
        for key in self.battery_profile_option_keys:
            label = self._battery_profile_label(key)
            labels[key] = cast(str, label)
        return labels

    @property
    def battery_profile_display(self) -> str | None:
        return self._battery_profile_label(self.battery_selected_profile)

    @property
    def battery_effective_profile_display(self) -> str | None:
        return self._battery_profile_label(self.battery_effective_profile)

    @property
    def battery_controls_available(self) -> bool:
        if getattr(self, "_battery_has_encharge", None) is False:
            return False
        if getattr(self, "_battery_profile", None) is not None:
            return True
        return bool(self.battery_profile_option_keys)

    @property
    def battery_settings_read_failed(self) -> bool:
        """Cached battery settings remain display-only after a failed read."""
        return (
            self.battery_runtime.settings_read_failed
            or self.endpoint_family_has_failures("battery_settings")
        )

    @property
    def battery_schedule_read_failed(self) -> bool:
        """Schedule writes need both the settings and schedule readbacks."""
        return (
            self.battery_settings_read_failed
            or self.battery_runtime.schedules_read_failed
            or self.endpoint_family_has_failures("battery_schedules")
        )

    @property
    def battery_system_task(self) -> bool | None:
        return getattr(self, "_battery_system_task", None)

    @property
    def battery_profile_selection_available(self) -> bool:
        if not self.battery_controls_available:
            return False
        if self.battery_system_task is True:
            return False
        owner = self.battery_user_is_owner
        installer = self.battery_user_is_installer
        return not (owner is False and installer is False)

    @property
    def savings_use_battery_after_peak(self) -> bool | None:
        profile = self.battery_configuration_profile
        if profile != "cost_savings":
            return None
        subtype = getattr(self, "_battery_operation_mode_sub_type", None)
        if subtype is None:
            return False
        return bool(subtype == SAVINGS_OPERATION_MODE_SUBTYPE)

    @property
    def savings_use_battery_switch_available(self) -> bool:
        if not self.battery_profile_selection_available:
            return False
        if getattr(self, "_battery_show_savings_mode", None) is False:
            return False
        return self.battery_configuration_profile == "cost_savings"

    @property
    def battery_configuration_profile(self) -> str | None:
        """Use freshly confirmed Profile readback for profile configuration controls."""
        return (
            self.battery_runtime.confirmed_system_profile
            or self.battery_displayed_profile
        )

    @property
    def battery_reserve_editable(self) -> bool:
        if not self.battery_profile_selection_available:
            return False
        reserve_show = getattr(self, "_battery_show_battery_backup_percentage", None)
        cfg_show = self.battery_cfg_control_show
        is_emea = getattr(self, "_battery_is_emea", None)
        rbd_control = getattr(self, "_battery_rbd_control", None)
        rbd_show = self._battery_control_field(rbd_control, "show")
        if reserve_show is False:
            return False
        # Enlighten exposes reserve edits on configured AI Optimisation even
        # while the discharge schedule is locked.
        if (
            self._battery_control_field(rbd_control, "locked") is True
            or self.battery_runtime.ai_reserve_schedule_locked()
        ):
            if self.battery_runtime.locked_ai_reserve_edit_range() is None:
                return False
        elif is_emea is True:
            if cfg_show is False:
                return False
            if cfg_show is None and rbd_show is False:
                return False
        else:
            if reserve_show is None:
                if rbd_show is False:
                    return False
                if rbd_show is None and cfg_show is False:
                    return False
            elif rbd_show is False and reserve_show is not True:
                return False
        profile = self.battery_configuration_profile
        if profile is None:
            return False
        return profile != "backup_only"

    @property
    def battery_reserve_min(self) -> int:
        profile = self.battery_configuration_profile
        if profile == "backup_only":
            return 100
        locked_range = self.battery_runtime.locked_ai_reserve_edit_range()
        if locked_range is not None:
            return locked_range[0]
        value = self._coerce_optional_int(
            getattr(self, "_battery_backup_percentage_min", None)
        )
        if value is None:
            return self._battery_min_soc_floor()
        return max(0, min(100, int(value)))

    @property
    def battery_reserve_max(self) -> int:
        profile = self.battery_configuration_profile
        if profile == "backup_only":
            return 100
        locked_range = self.battery_runtime.locked_ai_reserve_edit_range()
        if locked_range is not None:
            return locked_range[1]
        value = self._coerce_optional_int(
            getattr(self, "_battery_backup_percentage_max", None)
        )
        if value is None:
            return 100
        return max(0, min(100, int(value)))

    @property
    def battery_grid_mode(self) -> str | None:
        return getattr(self, "_battery_grid_mode", None)

    @property
    def battery_mode_display(self) -> str | None:
        return self._battery_grid_mode_label(self.battery_grid_mode)

    @property
    def battery_charge_from_grid_allowed(self) -> bool | None:
        key = self._battery_grid_mode_key(self.battery_grid_mode)
        permissions = BATTERY_GRID_MODE_PERMISSIONS.get(key or "")
        if permissions is None:
            return None
        return permissions[0]

    @property
    def battery_discharge_to_grid_allowed(self) -> bool | None:
        key = self._battery_grid_mode_key(self.battery_grid_mode)
        permissions = BATTERY_GRID_MODE_PERMISSIONS.get(key or "")
        if permissions is None:
            return None
        return permissions[1]

    @property
    def charge_from_grid_control_available(self) -> bool:
        if getattr(self, "_battery_has_encharge", None) is False:
            return False
        if self.battery_system_task is True:
            return False
        # Prefer cfgControl.show (used by Enlighten app) over the
        # legacy hideChargeFromGrid flag which is unreliable on EMEA
        # sites. cfgControl.enabled appears to reflect current toggle
        # state on some homeowner payloads, so it is not authoritative
        # for control availability.
        cfg_show = self.battery_cfg_control_show
        if cfg_show is not None:
            if cfg_show is False:
                return False
        else:
            if getattr(self, "_battery_hide_charge_from_grid", None) is True:
                return False
        if self.battery_cfg_control_locked is True:
            return False
        owner = self.battery_user_is_owner
        installer = self.battery_user_is_installer
        if owner is False and installer is False:
            return False
        if getattr(self, "_battery_charge_from_grid", None) is not None:
            return True
        if (
            getattr(self, "_battery_charge_from_grid_schedule_enabled", None)
            is not None
        ):
            return True
        if getattr(self, "_battery_cfg_schedule_limit", None) is not None:
            return True
        if getattr(self, "_battery_cfg_schedule_id", None) is not None:
            return True
        begin = getattr(self, "_battery_charge_begin_time", None)
        end = getattr(self, "_battery_charge_end_time", None)
        return begin is not None and end is not None

    @property
    def power_match_control_available(self) -> bool:
        if getattr(self, "_battery_has_encharge", None) is False:
            return False
        if self.battery_system_task is True:
            return False
        control = getattr(self, "_battery_power_match_control", None)
        if not isinstance(control, BatteryControlCapability):
            return False
        if control.show is not True or control.enabled is None:
            return False
        if control.locked is True:
            return False
        owner = self.battery_user_is_owner
        installer = self.battery_user_is_installer
        return not (owner is False and installer is False)

    @property
    def battery_charge_from_grid_enabled(self) -> bool | None:
        return getattr(self, "_battery_charge_from_grid", None)

    @property
    def battery_charge_from_grid_schedule_enabled(self) -> bool | None:
        return getattr(self, "_battery_charge_from_grid_schedule_enabled", None)

    @property
    def charge_from_grid_schedule_supported(self) -> bool:
        if not self.charge_from_grid_control_available:
            return False
        show_day_schedule = self.battery_cfg_control_show_day_schedule
        if show_day_schedule is False:
            return False
        schedule_supported = self.battery_cfg_control_schedule_supported
        if schedule_supported is not None:
            return schedule_supported
        begin = getattr(self, "_battery_charge_begin_time", None)
        end = getattr(self, "_battery_charge_end_time", None)
        return begin is not None and end is not None

    @property
    def charge_from_grid_schedule_available(self) -> bool:
        return self.charge_from_grid_schedule_supported

    @property
    def charge_from_grid_force_schedule_supported(self) -> bool:
        if not self.charge_from_grid_control_available:
            return False
        force_schedule_supported = self.battery_cfg_control_force_schedule_supported
        if force_schedule_supported is not None:
            return force_schedule_supported
        if getattr(self, "_battery_cfg_schedule_limit", None) is not None:
            return True
        if getattr(self, "_battery_cfg_schedule_id", None) is not None:
            return True
        if (
            getattr(self, "_battery_charge_from_grid_schedule_enabled", None)
            is not None
        ):
            return True
        return True

    @property
    def charge_from_grid_force_schedule_available(self) -> bool:
        return self.charge_from_grid_force_schedule_supported

    def _battery_schedule_control_available(
        self, control: BatteryControlCapability | None
    ) -> bool:
        if getattr(self, "_battery_has_encharge", None) is False:
            return False
        if self.battery_system_task is True:
            return False
        if self._battery_control_field(control, "show") is False:
            return False
        if self._battery_control_field(control, "locked") is True:
            return False
        owner = self.battery_user_is_owner
        installer = self.battery_user_is_installer
        if owner is False and installer is False:
            return False
        return True

    def _battery_schedule_supported(
        self,
        control: BatteryControlCapability | None,
        *,
        schedule_id: object,
        start_minutes: object,
        end_minutes: object,
        schedule_status: object = None,
        allow_control_window: bool = False,
    ) -> bool:
        if self._battery_schedule_control_available(control):
            show_day_schedule = self._battery_control_field(
                control, "show_day_schedule"
            )
            schedule_supported = self._battery_control_field(
                control, "schedule_supported"
            )
            if show_day_schedule is False:
                return (
                    allow_control_window
                    and schedule_supported is True
                    and start_minutes is not None
                    and end_minutes is not None
                )
            if schedule_supported is not None:
                return schedule_supported
        elif isinstance(schedule_status, str) and schedule_status.strip():
            return True
        else:
            return False
        if isinstance(schedule_status, str) and schedule_status.strip():
            return True
        return (
            schedule_id is not None
            and start_minutes is not None
            and end_minutes is not None
        )

    def _battery_schedule_available(
        self,
        control: BatteryControlCapability | None,
        *,
        schedule_id: object,
        start_minutes: object,
        end_minutes: object,
        allow_control_window: bool = False,
    ) -> bool:
        if not self._battery_schedule_supported(
            control,
            schedule_id=schedule_id,
            start_minutes=start_minutes,
            end_minutes=end_minutes,
            allow_control_window=allow_control_window,
        ):
            return False
        return (
            (schedule_id is not None or allow_control_window)
            and start_minutes is not None
            and end_minutes is not None
        )

    @property
    def battery_charge_from_grid_start_time(self) -> dt_time | None:
        return self._minutes_of_day_to_time(
            getattr(self, "_battery_charge_begin_time", None)
        )

    @property
    def battery_charge_from_grid_end_time(self) -> dt_time | None:
        return self._minutes_of_day_to_time(
            getattr(self, "_battery_charge_end_time", None)
        )

    @property
    def battery_cfg_schedule_limit(self) -> int | None:
        """Return the CFG schedule charge limit (max SoC %) from /schedules."""
        return getattr(self, "_battery_cfg_schedule_limit", None)

    @property
    def battery_cfg_schedule_status(self) -> str | None:
        """Return the CFG schedule sync status (``pending`` or ``active``)."""
        return getattr(self, "_battery_cfg_schedule_status", None)

    @property
    def battery_cfg_schedule_pending(self) -> bool:
        """Return True if a CFG schedule change is pending Envoy sync."""
        return self.battery_cfg_schedule_status == "pending"

    @property
    def battery_settings_write_age_seconds(self) -> float | None:
        value = getattr(self, "_battery_settings_last_write_mono", None)
        if not isinstance(value, (int, float)):
            return None
        try:
            age = time.monotonic() - float(value)
        except Exception:  # noqa: BLE001
            return None
        return age if age >= 0 else 0.0

    @property
    def battery_settings_write_pending(self) -> bool:
        age = self.battery_settings_write_age_seconds
        return age is not None and age < FAST_TOGGLE_POLL_HOLD_S

    def _battery_dtg_effective_window(self) -> tuple[int | None, int | None]:
        start_minutes = getattr(self, "_battery_dtg_begin_time", None)
        if start_minutes is None:
            start_minutes = getattr(self, "_battery_dtg_control_begin_time", None)
        end_minutes = getattr(self, "_battery_dtg_end_time", None)
        if end_minutes is None:
            end_minutes = getattr(self, "_battery_dtg_control_end_time", None)
        return start_minutes, end_minutes

    @property
    def discharge_to_grid_schedule_supported(self) -> bool:
        start_minutes, end_minutes = self._battery_dtg_effective_window()
        return self._battery_schedule_supported(
            getattr(self, "_battery_dtg_control", None),
            schedule_id=getattr(self, "_battery_dtg_schedule_id", None),
            start_minutes=start_minutes,
            end_minutes=end_minutes,
            schedule_status=getattr(self, "_battery_dtg_schedule_status", None),
            allow_control_window=True,
        )

    @property
    def discharge_to_grid_schedule_available(self) -> bool:
        start_minutes, end_minutes = self._battery_dtg_effective_window()
        return self._battery_schedule_available(
            getattr(self, "_battery_dtg_control", None),
            schedule_id=getattr(self, "_battery_dtg_schedule_id", None),
            start_minutes=start_minutes,
            end_minutes=end_minutes,
            allow_control_window=True,
        )

    def _battery_schedule_effective_enabled(self, schedule_type: str) -> bool | None:
        normalized = str(schedule_type).lower()
        schedule_enabled = getattr(
            self, f"_battery_{normalized}_schedule_enabled", None
        )
        schedule_id = getattr(self, f"_battery_{normalized}_schedule_id", None)
        schedule_status = getattr(self, f"_battery_{normalized}_schedule_status", None)

        if normalized == "dtg":
            control_enabled = self.battery_dtg_control_enabled
        elif normalized == "rbd":
            control_enabled = self.battery_rbd_control_enabled
        elif normalized == "cfg":
            control_enabled = self.battery_cfg_control_force_schedule_opted
        else:
            control_enabled = None

        if control_enabled is False or schedule_enabled is False:
            return False
        if control_enabled is not None:
            return bool(control_enabled)
        if schedule_enabled is not None:
            return bool(schedule_enabled)
        toggle_target = getattr(
            self, f"_battery_{normalized}_toggle_target_enabled", None
        )
        if normalized in {"dtg", "rbd"} and toggle_target is not None:
            return bool(toggle_target)
        if schedule_id is not None:
            return None
        if (
            normalized in {"dtg", "rbd"}
            and isinstance(schedule_status, str)
            and schedule_status.strip()
        ):
            return False
        return None

    @property
    def battery_discharge_to_grid_schedule_enabled(self) -> bool | None:
        return self._battery_schedule_effective_enabled("dtg")

    @property
    def battery_discharge_to_grid_start_time(self) -> dt_time | None:
        minutes, _ = self._battery_dtg_effective_window()
        return self._minutes_of_day_to_time(minutes)

    @property
    def battery_discharge_to_grid_end_time(self) -> dt_time | None:
        _, minutes = self._battery_dtg_effective_window()
        return self._minutes_of_day_to_time(minutes)

    @property
    def battery_dtg_schedule_limit(self) -> int | None:
        return getattr(self, "_battery_dtg_schedule_limit", None)

    @property
    def battery_dtg_schedule_status(self) -> str | None:
        return getattr(self, "_battery_dtg_schedule_status", None)

    @property
    def battery_dtg_schedule_pending(self) -> bool:
        return self.battery_dtg_schedule_status == "pending"

    @property
    def restrict_battery_discharge_schedule_supported(self) -> bool:
        return self._battery_schedule_supported(
            getattr(self, "_battery_rbd_control", None),
            schedule_id=getattr(self, "_battery_rbd_schedule_id", None),
            start_minutes=getattr(self, "_battery_rbd_begin_time", None),
            end_minutes=getattr(self, "_battery_rbd_end_time", None),
            schedule_status=getattr(self, "_battery_rbd_schedule_status", None),
        )

    @property
    def restrict_battery_discharge_schedule_available(self) -> bool:
        return self._battery_schedule_available(
            getattr(self, "_battery_rbd_control", None),
            schedule_id=getattr(self, "_battery_rbd_schedule_id", None),
            start_minutes=getattr(self, "_battery_rbd_begin_time", None),
            end_minutes=getattr(self, "_battery_rbd_end_time", None),
        )

    @property
    def battery_restrict_battery_discharge_schedule_enabled(self) -> bool | None:
        return self._battery_schedule_effective_enabled("rbd")

    @property
    def battery_restrict_battery_discharge_start_time(self) -> dt_time | None:
        minutes = getattr(self, "_battery_rbd_begin_time", None)
        if minutes is None:
            minutes = getattr(self, "_battery_rbd_control_begin_time", None)
        return self._minutes_of_day_to_time(minutes)

    @property
    def battery_restrict_battery_discharge_end_time(self) -> dt_time | None:
        minutes = getattr(self, "_battery_rbd_end_time", None)
        if minutes is None:
            minutes = getattr(self, "_battery_rbd_control_end_time", None)
        return self._minutes_of_day_to_time(minutes)

    @property
    def battery_rbd_schedule_limit(self) -> int | None:
        return getattr(self, "_battery_rbd_schedule_limit", None)

    @property
    def battery_rbd_schedule_status(self) -> str | None:
        return getattr(self, "_battery_rbd_schedule_status", None)

    @property
    def battery_rbd_schedule_pending(self) -> bool:
        return self.battery_rbd_schedule_status == "pending"

    @property
    def battery_shutdown_level(self) -> int | None:
        return getattr(self, "_battery_very_low_soc", None)

    @property
    def battery_shutdown_level_min(self) -> int:
        value = getattr(self, "_battery_very_low_soc_min", None)
        if value is None:
            return self._battery_min_soc_floor()
        return int(value)

    @property
    def battery_shutdown_level_max(self) -> int:
        value = getattr(self, "_battery_very_low_soc_max", None)
        return value if value is not None else 100

    @property
    def battery_shutdown_level_available(self) -> bool:
        state = self.battery_state
        envoy_supports_vls = getattr(
            state,
            "_battery_envoy_supports_vls",
            getattr(self, "_battery_envoy_supports_vls", None),
        )
        if envoy_supports_vls is False:
            return False
        very_low_soc = getattr(
            state,
            "_battery_very_low_soc",
            getattr(self, "_battery_very_low_soc", None),
        )
        if very_low_soc is not None:
            return True
        battery_limit_support = getattr(
            state,
            "_battery_limit_support",
            getattr(self, "_battery_limit_support", None),
        )
        if battery_limit_support is False:
            return False
        return False

    def _battery_min_soc_floor(self) -> int:
        value = self._coerce_optional_int(
            getattr(self, "_battery_very_low_soc_min", None)
        )
        if value is None:
            return BATTERY_MIN_SOC_FALLBACK
        return max(0, min(100, int(value)))

    def _grid_control_is_stale(self) -> bool:
        raw_supported = getattr(self, "_grid_control_supported", None)
        if raw_supported is None:
            return True
        last_success = getattr(self, "_grid_control_check_last_success_mono", None)
        if not isinstance(last_success, (int, float)):
            return False
        age = time.monotonic() - float(last_success)
        if age < 0:
            return False
        return age >= GRID_CONTROL_CHECK_STALE_AFTER_S

    @property
    def grid_control_supported(self) -> bool | None:
        raw_supported = getattr(self, "_grid_control_supported", None)
        if raw_supported is None:
            return None
        if self._grid_control_is_stale():
            return None
        return raw_supported if isinstance(raw_supported, bool) else None

    @property
    def grid_control_disable(self) -> bool | None:
        if self.grid_control_supported is not True:
            return None
        return getattr(self, "_grid_control_disable", None)

    @property
    def grid_control_active_download(self) -> bool | None:
        if self.grid_control_supported is not True:
            return None
        return getattr(self, "_grid_control_active_download", None)

    @property
    def grid_control_sunlight_backup_system_check(self) -> bool | None:
        if self.grid_control_supported is not True:
            return None
        return getattr(self, "_grid_control_sunlight_backup_system_check", None)

    @property
    def grid_control_grid_outage_check(self) -> bool | None:
        if self.grid_control_supported is not True:
            return None
        return getattr(self, "_grid_control_grid_outage_check", None)

    @property
    def grid_control_user_initiated_toggle(self) -> bool | None:
        if self.grid_control_supported is not True:
            return None
        return getattr(self, "_grid_control_user_initiated_toggle", None)

    def _grid_mode_status_is_stale(self) -> bool:
        raw_supported = getattr(self, "_grid_mode_status_supported", None)
        if raw_supported is None:
            return True
        last_success = getattr(self, "_grid_mode_status_last_success_mono", None)
        if not isinstance(last_success, (int, float)):
            return False
        age = time.monotonic() - float(last_success)
        if age < 0:
            return False
        return age >= GRID_MODE_STATUS_STALE_AFTER_S

    @property
    def grid_mode_status_supported(self) -> bool | None:
        raw_supported = getattr(self, "_grid_mode_status_supported", None)
        if raw_supported is None:
            return None
        if self._grid_mode_status_is_stale():
            return None
        return raw_supported if isinstance(raw_supported, bool) else None

    @property
    def grid_mode_status(self) -> str | None:
        if self.grid_mode_status_supported is not True:
            return None
        return getattr(self, "_grid_mode_status", None)

    @property
    def grid_mode_status_raw(self) -> str | None:
        if self.grid_mode_status_supported is not True:
            return None
        return getattr(self, "_grid_mode_status_raw", None)

    def _grid_outage_context_is_stale(self) -> bool:
        raw_supported = getattr(self, "_grid_outage_context_supported", None)
        if raw_supported is None:
            return True
        last_success = getattr(self, "_grid_outage_context_last_success_mono", None)
        if not isinstance(last_success, (int, float)):
            return False
        age = time.monotonic() - float(last_success)
        if age < 0:
            return False
        return age >= GRID_OUTAGE_CONTEXT_STALE_AFTER_S

    @property
    def grid_outage_context_supported(self) -> bool | None:
        raw_supported = getattr(self, "_grid_outage_context_supported", None)
        if raw_supported is None:
            return None
        if self._grid_outage_context_is_stale():
            return None
        return raw_supported if isinstance(raw_supported, bool) else None

    @property
    def grid_outage_is_grid_outage(self) -> bool | None:
        if self.grid_outage_context_supported is not True:
            return None
        return getattr(self, "_grid_outage_is_grid_outage", None)

    @property
    def grid_outage_show_grid_connect(self) -> bool | None:
        if self.grid_outage_context_supported is not True:
            return None
        return getattr(self, "_grid_outage_show_grid_connect", None)

    @property
    def grid_outage_has_battery(self) -> bool | None:
        if self.grid_outage_context_supported is not True:
            return None
        return getattr(self, "_grid_outage_has_battery", None)

    @property
    def grid_outage_is_sunlight_backup(self) -> bool | None:
        if self.grid_outage_context_supported is not True:
            return None
        return getattr(self, "_grid_outage_is_sunlight_backup", None)

    @property
    def grid_toggle_pending(self) -> bool:
        return self.grid_control_user_initiated_toggle is True

    @property
    def pricing_edits_enabled(self) -> bool:
        """Return whether tariff editing controls and writes are enabled."""

        return bool(getattr(self, "_pricing_edits_enabled", True))

    @property
    def grid_profile_controls_enabled(self) -> bool:
        """Return whether installer-only cloud Grid Profile controls are enabled."""

        config_entry = self.config_entry
        options = (
            getattr(config_entry, "options", {}) if config_entry is not None else {}
        )
        return bool(
            options.get(
                OPT_GRID_PROFILE_CONTROLS_ENABLED,
                DEFAULT_GRID_PROFILE_CONTROLS_ENABLED,
            )
        )

    @property
    def grid_toggle_blocked_reasons(self) -> list[str]:
        if self.grid_control_supported is not True:
            return []
        reasons: list[str] = []
        if self.grid_control_disable is True:
            reasons.append("disable_grid_control")
        if self.grid_control_active_download is True:
            reasons.append("active_download")
        if self.grid_control_sunlight_backup_system_check is True:
            reasons.append("sunlight_backup_system_check")
        if self.grid_control_grid_outage_check is True:
            reasons.append("grid_outage_check")
        return reasons

    @property
    def grid_toggle_allowed(self) -> bool | None:
        if self.grid_control_supported is not True:
            return None
        if self.grid_toggle_pending:
            return False
        flags = [
            self.grid_control_disable,
            self.grid_control_active_download,
            self.grid_control_sunlight_backup_system_check,
            self.grid_control_grid_outage_check,
        ]
        if any(value is True for value in flags):
            return False
        if any(value is None for value in flags):
            return None
        return True

    def _dry_contact_settings_is_stale(self) -> bool:
        raw_supported = getattr(self, "_dry_contact_settings_supported", None)
        if raw_supported is None:
            return True
        last_success = getattr(self, "_dry_contact_settings_last_success_mono", None)
        if not isinstance(last_success, (int, float)):
            return False
        age = time.monotonic() - float(last_success)
        if age < 0:
            return False
        return age >= DRY_CONTACT_SETTINGS_STALE_AFTER_S

    @property
    def dry_contact_settings_supported(self) -> bool | None:
        raw_supported = getattr(self, "_dry_contact_settings_supported", None)
        if raw_supported is None:
            return None
        if self._dry_contact_settings_is_stale():
            return None
        return raw_supported if isinstance(raw_supported, bool) else None

    def dry_contact_settings_entries(self) -> list[dict[str, object]]:
        entries = getattr(self, "_dry_contact_settings_entries", [])
        if not isinstance(entries, list):
            return []
        return [
            self.battery_runtime._copy_dry_contact_settings_entry(entry)
            for entry in entries
            if isinstance(entry, dict)
        ]

    def dry_contact_unmatched_settings(self) -> list[dict[str, object]]:
        entries = getattr(self, "_dry_contact_unmatched_settings", [])
        if not isinstance(entries, list):
            return []
        return [
            self.battery_runtime._copy_dry_contact_settings_entry(entry)
            for entry in entries
            if isinstance(entry, dict)
        ]

    @staticmethod
    def _normalize_grid_mode_value(value: object) -> str | None:
        text = EnphaseCoordinator._coerce_optional_text(value)
        if text is None:
            return None
        upper = text.upper()
        if "OFF_GRID" in upper:
            return "off_grid"
        if "ON_GRID" in upper:
            return "on_grid"
        return None

    @property
    def grid_mode_raw_states(self) -> list[str]:
        states: list[str] = []
        status_raw = self.grid_mode_status_raw
        if status_raw is not None:
            states.append(f"grid_relay:{status_raw}")
        outage_state = self.grid_outage_is_grid_outage
        if outage_state is True:
            states.append("is_grid_outage:true")
        elif outage_state is False:
            states.append("is_grid_outage:false")
        show_connect = self.grid_outage_show_grid_connect
        if show_connect is True:
            states.append("show_grid_connect:true")
        elif show_connect is False:
            states.append("show_grid_connect:false")
        return states

    @property
    def grid_mode(self) -> str | None:
        status_mode = self.grid_mode_status
        if status_mode in {"on_grid", "off_grid"}:
            return status_mode
        outage_state = self.grid_outage_is_grid_outage
        show_connect = self.grid_outage_show_grid_connect
        if outage_state is True or show_connect is True:
            return "off_grid"
        if show_connect is False or outage_state is False:
            return "on_grid"
        return None

    @property
    def grid_mode_source(self) -> str | None:
        if self.grid_mode_status in {"on_grid", "off_grid"}:
            return "livestream_grid_relay"
        if self.grid_outage_context_supported is True:
            return "grid_outage_context"
        return None

    def _raise_grid_validation(
        self,
        key: str,
        *,
        placeholders: dict[str, object] | None = None,
        message: str | None = None,
    ) -> None:
        self.raise_grid_validation(
            key,
            placeholders=placeholders,
            message=message,
        )

    def raise_grid_validation(
        self,
        key: str,
        *,
        placeholders: dict[str, object] | None = None,
        message: str | None = None,
    ) -> None:
        raise_translated_service_validation(
            translation_domain=DOMAIN,
            translation_key=key,
            translation_placeholders=placeholders,
            message=message,
        )

    def _grid_envoy_serial(self) -> str | None:  # pragma: no cover
        return self.battery_runtime.grid_envoy_serial()

    async def _async_assert_grid_toggle_allowed(self) -> None:  # pragma: no cover
        await self.battery_runtime.async_assert_grid_toggle_allowed()

    @property
    def storm_guard_state(self) -> str | None:
        return self._storm_guard_state

    @property
    def storm_guard_update_pending(self) -> bool:  # pragma: no cover
        pending_state = getattr(self, "_storm_guard_pending_state", None)
        if pending_state is None:
            return False
        effective_state = self._normalize_storm_guard_state(
            getattr(self, "_storm_guard_state", None)
        )
        if effective_state == pending_state:
            self._storm_guard_pending_state = None
            self._storm_guard_pending_expires_mono = None
            return False
        expires_at = getattr(self, "_storm_guard_pending_expires_mono", None)
        if expires_at is None or time.monotonic() >= float(expires_at):
            self._storm_guard_pending_state = None
            self._storm_guard_pending_expires_mono = None
            return False
        return getattr(self, "_storm_guard_pending_state", None) is not None

    @property
    def storm_evse_enabled(self) -> bool | None:
        return self._storm_evse_enabled

    @property
    def storm_alert_active(self) -> bool | None:
        return self._storm_alert_active

    @property
    def storm_alert_critical_override(self) -> bool | None:
        return getattr(self, "_storm_alert_critical_override", None)

    @property
    def storm_alerts(self) -> list[dict[str, object]]:
        alerts = getattr(self, "_storm_alerts", None)
        if not isinstance(alerts, list):
            return []
        out: list[dict[str, object]] = []
        for item in alerts:
            if isinstance(item, dict):
                out.append(dict(item))
        return out

    @property
    def heatpump_runtime_state(self) -> dict[str, object]:
        return self.heatpump_runtime.heatpump_runtime_state

    @property
    def heatpump_runtime_state_last_error(self) -> str | None:
        return self.heatpump_runtime.heatpump_runtime_state_last_error

    @property
    def heatpump_runtime_state_using_stale(self) -> bool:
        return self.heatpump_runtime.heatpump_runtime_state_using_stale

    @property
    def heatpump_runtime_state_last_success_utc(self) -> datetime | None:
        return self.heatpump_runtime.heatpump_runtime_state_last_success_utc

    @property
    def heatpump_daily_consumption(self) -> dict[str, object]:
        return self.heatpump_runtime.heatpump_daily_consumption

    @property
    def heatpump_daily_consumption_last_error(self) -> str | None:
        return self.heatpump_runtime.heatpump_daily_consumption_last_error

    @property
    def heatpump_daily_consumption_using_stale(self) -> bool:
        return self.heatpump_runtime.heatpump_daily_consumption_using_stale

    @property
    def heatpump_daily_consumption_last_success_utc(self) -> datetime | None:
        return self.heatpump_runtime.heatpump_daily_consumption_last_success_utc

    @property
    def heatpump_daily_split_last_error(self) -> str | None:
        return self.heatpump_runtime.heatpump_daily_split_last_error

    @property
    def heatpump_daily_split_using_stale(self) -> bool:
        return self.heatpump_runtime.heatpump_daily_split_using_stale

    @property
    def heatpump_daily_split_last_success_utc(self) -> datetime | None:
        return self.heatpump_runtime.heatpump_daily_split_last_success_utc

    @property
    def heatpump_power_w(self) -> float | None:
        return self.heatpump_runtime.heatpump_power_w

    @property
    def heatpump_power_sample_utc(self) -> datetime | None:
        return self.heatpump_runtime.heatpump_power_sample_utc

    @property
    def heatpump_power_start_utc(self) -> datetime | None:
        return self.heatpump_runtime.heatpump_power_start_utc

    @property
    def heatpump_power_device_uid(self) -> str | None:
        return self.heatpump_runtime.heatpump_power_device_uid

    @property
    def heatpump_power_source(self) -> str | None:
        return self.heatpump_runtime.heatpump_power_source

    @property
    def heatpump_power_raw_w(self) -> float | None:
        return self.heatpump_runtime.heatpump_power_raw_w

    @property
    def heatpump_power_window_seconds(self) -> float | None:
        return self.heatpump_runtime.heatpump_power_window_seconds

    @property
    def heatpump_power_validation(self) -> str | None:
        return self.heatpump_runtime.heatpump_power_validation

    @property
    def heatpump_power_smoothed(self) -> bool:
        return self.heatpump_runtime.heatpump_power_smoothed

    @property
    def heatpump_power_using_stale(self) -> bool:
        return self.heatpump_runtime.heatpump_power_using_stale

    @property
    def heatpump_power_last_success_utc(self) -> datetime | None:
        return self.heatpump_runtime.heatpump_power_last_success_utc

    @property
    def heatpump_power_last_error(self) -> str | None:
        return self.heatpump_runtime.heatpump_power_last_error

    @property
    def current_power_consumption_w(self) -> float | None:  # pragma: no cover
        value = getattr(self, "_current_power_consumption_w", None)
        if value is None:
            return None
        try:
            numeric = float(value)
        except Exception:
            return None
        if numeric != numeric or numeric in (float("inf"), float("-inf")):
            return None
        return numeric

    @property
    def current_power_consumption_sample_utc(self) -> datetime | None:
        value = getattr(self, "_current_power_consumption_sample_utc", None)
        if isinstance(value, datetime):
            return value
        return None

    @property
    def current_power_consumption_reported_units(
        self,
    ) -> str | None:  # pragma: no cover
        value = getattr(self, "_current_power_consumption_reported_units", None)
        if value is None:
            return None
        try:
            text = str(value).strip()
        except Exception:
            return None
        return text or None

    @property
    def current_power_consumption_reported_precision(
        self,
    ) -> int | None:  # pragma: no cover
        value = getattr(self, "_current_power_consumption_reported_precision", None)
        if value is None:
            return None
        try:
            return int(value)
        except Exception:
            return None

    @property
    def current_power_consumption_source(self) -> str | None:  # pragma: no cover
        value = getattr(self, "_current_power_consumption_source", None)
        if value is None:
            return None
        try:
            text = str(value).strip()
        except Exception:
            return None
        return text or None

    @property
    def battery_supports_mqtt(self) -> bool | None:
        return getattr(self, "_battery_supports_mqtt", None)

    @property
    def battery_profile_polling_interval(self) -> int | None:
        return getattr(self, "_battery_polling_interval_s", None)

    @property
    def battery_profile_evse_device(self) -> dict[str, object] | None:
        value = getattr(self, "_battery_profile_evse_device", None)
        if isinstance(value, dict):
            return dict(value)
        return None

    @property
    def battery_dtg_control(self) -> dict[str, bool | None] | None:
        value = getattr(self, "_battery_dtg_control", None)
        return self._battery_control_to_dict(value)

    @property
    def battery_cfg_control(self) -> dict[str, bool | None] | None:
        value = getattr(self, "_battery_cfg_control", None)
        return self._battery_control_to_dict(value)

    @property
    def battery_rbd_control(self) -> dict[str, bool | None] | None:
        value = getattr(self, "_battery_rbd_control", None)
        return self._battery_control_to_dict(value)

    @property
    def battery_power_match_control(self) -> dict[str, bool | None] | None:
        value = getattr(self, "_battery_power_match_control", None)
        return self._battery_control_to_dict(value)

    @property
    def battery_power_match_enabled(self) -> bool | None:
        value = getattr(self, "_battery_power_match_control", None)
        return self._battery_control_field(value, "enabled")

    @property
    def battery_cfg_control_show(self) -> bool | None:
        value = getattr(self, "_battery_cfg_control", None)
        field = self._battery_control_field(value, "show")
        if field is not None:
            return field
        return getattr(self, "_battery_cfg_control_show", None)

    @property
    def battery_cfg_control_enabled(self) -> bool | None:
        value = getattr(self, "_battery_cfg_control", None)
        field = self._battery_control_field(value, "enabled")
        if field is not None:
            return field
        return getattr(self, "_battery_cfg_control_enabled", None)

    @property
    def battery_dtg_control_enabled(self) -> bool | None:
        value = getattr(self, "_battery_dtg_control", None)
        return self._battery_control_field(value, "enabled")

    @property
    def battery_rbd_control_enabled(self) -> bool | None:
        value = getattr(self, "_battery_rbd_control", None)
        return self._battery_control_field(value, "enabled")

    @property
    def battery_cfg_control_locked(self) -> bool | None:
        value = getattr(self, "_battery_cfg_control", None)
        return self._battery_control_field(value, "locked")

    @property
    def battery_cfg_control_show_day_schedule(self) -> bool | None:
        value = getattr(self, "_battery_cfg_control", None)
        return self._battery_control_field(value, "show_day_schedule")

    @property
    def battery_cfg_control_schedule_supported(self) -> bool | None:
        value = getattr(self, "_battery_cfg_control", None)
        field = self._battery_control_field(value, "schedule_supported")
        if field is not None:
            return field
        return getattr(self, "_battery_cfg_control_schedule_supported", None)

    @property
    def battery_cfg_control_force_schedule_supported(self) -> bool | None:
        value = getattr(self, "_battery_cfg_control", None)
        field = self._battery_control_field(value, "force_schedule_supported")
        if field is not None:
            return field
        return getattr(self, "_battery_cfg_control_force_schedule_supported", None)

    @property
    def battery_cfg_control_force_schedule_opted(self) -> bool | None:
        value = getattr(self, "_battery_cfg_control", None)
        return self._battery_control_field(value, "force_schedule_opted")

    @property
    def battery_use_battery_for_self_consumption(self) -> bool | None:
        return getattr(self, "_battery_use_battery_for_self_consumption", None)

    def _mark_auth_settings_available(self) -> None:
        if self._auth_settings_available and not self._auth_settings_issue_reported:
            return
        self._auth_settings_available = True
        self._auth_settings_failures = 0
        self._auth_settings_last_error = None
        self._auth_settings_last_failure_utc = None
        self._auth_settings_backoff_until = None
        self._auth_settings_backoff_ends_utc = None
        self.diagnostics.clear_auth_settings_issue()

    def mark_auth_settings_available(self) -> None:
        """Public wrapper used by entities."""

        self._mark_auth_settings_available()

    def _note_auth_settings_unavailable(
        self,
        err: Exception | str | None = None,
    ) -> None:
        """Record auth settings outage and raise a repair issue."""
        reason = redact_text(err, site_ids=(self.site_id,)) if err else ""
        if not reason:
            reason = "Auth settings unavailable"
        self._auth_settings_available = False
        self._auth_settings_failures += 1
        self._auth_settings_last_error = reason
        self._auth_settings_last_failure_utc = dt_util.utcnow()
        delay = self._auth_settings_backoff_delay()
        self._auth_settings_backoff_until = time.monotonic() + delay
        try:
            self._auth_settings_backoff_ends_utc = dt_util.utcnow() + timedelta(
                seconds=delay
            )
        except Exception:
            self._auth_settings_backoff_ends_utc = None
        self.diagnostics.report_auth_settings_issue()

    def note_auth_settings_unavailable(
        self,
        err: Exception | str | None = None,
    ) -> None:
        """Public wrapper used by entities."""

        self._note_auth_settings_unavailable(err)

    def _sync_session_history_issue(self) -> None:
        self.diagnostics.sync_session_history_issue()

    def _sync_site_energy_issue(self) -> None:
        self.diagnostics.sync_site_energy_issue()

    def _sync_battery_profile_pending_issue(self) -> None:
        """Raise/clear repair issue when a BatteryConfig profile change stalls."""
        self.diagnostics.sync_battery_profile_pending_issue()

    def sync_battery_profile_pending_issue(self) -> None:
        self._sync_battery_profile_pending_issue()

    def _start_backoff_refresh(self) -> None:
        request = (
            self.async_request_background_refresh
            if self.cached_reload
            else self.async_request_refresh
        )
        task = self.hass.async_create_task(request(), name=f"{DOMAIN}_backoff_refresh")
        if task is None:
            return
        tasks = getattr(self, "_backoff_refresh_tasks", None)
        if tasks is None:
            tasks = set()
            self._backoff_refresh_tasks = tasks
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    def _schedule_backoff_timer(self, delay: float) -> None:
        if delay <= 0:
            self._clear_backoff_timer()
            self._backoff_until = None
            self.backoff_ends_utc = None
            self._start_backoff_refresh()
            return
        self._clear_backoff_timer()
        try:
            self.backoff_ends_utc = dt_util.utcnow() + timedelta(seconds=delay)
        except Exception:
            self.backoff_ends_utc = None

        @_typed_callback
        def _resume(_now: datetime) -> None:
            # Home Assistant should recover from cloud throttling on its own;
            # the timer clears diagnostic state and triggers one refresh when
            # the backoff window ends.
            self._backoff_cancel = None
            self._backoff_until = None
            self.backoff_ends_utc = None
            self._start_backoff_refresh()

        self._backoff_cancel = async_call_later(self.hass, delay, _resume)

    def set_last_set_amps(self, sn: str, amps: int) -> None:
        self.evse_runtime.set_last_set_amps(sn, amps)

    def require_plugged(self, sn: str) -> None:
        self.evse_runtime.require_plugged(sn)

    def _ensure_serial_tracked(self, serial: str) -> bool:
        return self.evse_runtime.ensure_serial_tracked(serial)

    def iter_serials(self) -> list[str]:
        """Return charger serials in a stable order for entity setup."""
        if getattr(self, "site_only", False):
            return []
        active_inventory_serials = self.active_evse_serials()
        if active_inventory_serials is not None:
            return active_inventory_serials
        ordered: list[str] = []
        serial_order = getattr(self, "_serial_order", None)
        known_serials = getattr(self, "serials", None)
        if serial_order:
            ordered.extend(serial_order)
        elif known_serials:
            # Fallback for legacy configs where order could not be preserved
            ordered.extend(sorted(known_serials))
        source = self.data if isinstance(self.data, dict) else {}
        ordered.extend(str(sn) for sn in source.keys())
        # Deduplicate while preserving order
        return [sn for sn in dict.fromkeys(ordered) if sn]

    def active_evse_serials(self) -> list[str] | None:
        """Return authoritative serials for charger registry reconciliation."""
        if self._reload_core_pending:
            return None
        return self._active_inventory_evse_serials()

    def _active_inventory_evse_serials(self) -> list[str] | None:
        """Return active EVSE serials once inventory has authoritatively loaded."""

        if not self.cached_reload and not bool(
            getattr(self, "_devices_inventory_ready", False)
        ):
            return None

        status_serials: list[str] | None = None
        if self.has_authoritative_evse_status():
            cached_serials = getattr(self, "_status_charger_data_serials", None)
            if isinstance(cached_serials, list):
                status_serials = [str(sn) for sn in cached_serials if sn]
            else:
                source = self.data if isinstance(self.data, dict) else {}
                status_serials = [str(sn) for sn in source if sn]
            return status_serials
        if 0 < self._empty_status_charger_data_count < EVSE_EMPTY_STATUS_CONFIRMATIONS:
            return None
        return self._inventory_evse_serials()

    def _inventory_evse_serials(self) -> list[str] | None:
        """Return EVSE serials from the device inventory when it is conclusive."""

        if not bool(getattr(self, "_devices_inventory_ready", False)):
            return None
        if self.inventory_runtime.evse_inventory_explicitly_empty:
            return []
        try:
            bucket = self.inventory_view.type_bucket("iqevse")
        except Exception:  # noqa: BLE001
            return None
        if not isinstance(bucket, dict):
            return None
        members = bucket.get("devices")
        if not isinstance(members, list):
            return None
        serials: list[str] = []
        for member in members:
            if not isinstance(member, dict):
                continue
            for key in ("serial_number", "serial", "serialNumber", "device_sn"):
                raw_serial = member.get(key)
                if raw_serial is None:
                    continue
                try:
                    serial = str(raw_serial).strip()
                except Exception:  # noqa: BLE001
                    continue
                if serial:
                    serials.append(serial)
                    break
        if serials:
            return [serial for serial in dict.fromkeys(serials) if serial]
        if "count" not in bucket:
            return None
        try:
            count = int(str(bucket.get("count")))
        except (TypeError, ValueError):
            return None
        if count == 0:
            return []
        return None

    @property
    def battery_storage_discovery(self) -> BatteryStorageDiscoverySnapshot:
        return self.battery_runtime.storage_discovery

    def iter_battery_serials(self) -> list[str]:
        """Return active battery identities in a stable order."""

        order = getattr(self, "_battery_storage_order", None)
        snapshots = getattr(self, "_battery_storage_data", None)
        if not isinstance(order, list) or not isinstance(snapshots, dict):
            return []
        out: list[str] = []
        for item in order:
            try:
                key = str(item).strip()
            except Exception:  # noqa: BLE001
                continue
            if not key or key not in snapshots:
                continue
            out.append(key)
        return out

    def battery_storage(
        self, serial: str
    ) -> dict[str, object] | None:  # pragma: no cover
        """Return normalized battery snapshot for an active battery identity."""

        snapshots = getattr(self, "_battery_storage_data", None)
        if not isinstance(snapshots, dict):
            return None
        try:
            key = str(serial).strip()
        except Exception:  # noqa: BLE001
            return None
        if not key:
            return None
        payload = snapshots.get(key)
        if not isinstance(payload, dict):
            return None
        out = dict(payload)
        detail = self.system_dashboard_battery_detail(key)
        if isinstance(detail, dict):
            for detail_key, detail_value in detail.items():
                if detail_value is None:
                    continue
                out[detail_key] = detail_value
        return out

    def get_desired_charging(self, sn: str) -> bool | None:
        return self.evse_runtime.get_desired_charging(sn)

    def set_desired_charging(self, sn: str, desired: bool | None) -> None:
        self.evse_runtime.set_desired_charging(sn, desired)

    @staticmethod
    def _coerce_amp(value: object) -> int | None:
        return EvseRuntime.coerce_amp(value)

    def _amp_limits(self, sn: str) -> tuple[int | None, int | None]:
        return self.evse_runtime.amp_limits(sn)

    def _apply_amp_limits(self, sn: str, amps: int | float | str | None) -> int:
        return self.evse_runtime.apply_amp_limits(sn, amps)

    def pick_start_amps(
        self, sn: str, requested: int | float | str | None = None, fallback: int = 32
    ) -> int:
        return self.evse_runtime.pick_start_amps(sn, requested, fallback)

    async def _get_charge_mode(self, sn: str) -> str | None:
        return await self.evse_runtime.async_get_charge_mode(sn)

    async def _get_green_battery_setting(
        self, sn: str
    ) -> tuple[bool | None, bool] | None:
        return await self.evse_runtime.async_get_green_battery_setting(sn)

    async def _get_auth_settings(
        self, sn: str
    ) -> tuple[bool | None, bool | None, bool, bool] | None:
        return await self.evse_runtime.async_get_auth_settings(sn)

    def set_charge_mode_cache(self, sn: str, mode: str) -> None:
        self.evse_runtime.set_charge_mode_cache(sn, mode)

    def set_green_battery_cache(
        self, sn: str, enabled: bool, supported: bool = True
    ) -> None:
        self.evse_runtime.set_green_battery_cache(sn, enabled, supported)

    def set_app_auth_cache(self, sn: str, enabled: bool) -> None:
        self.evse_runtime.set_app_auth_cache(sn, enabled)

    def evse_feature_flag(self, key: str, sn: str | None = None) -> object | None:
        """Return a parsed EVSE feature flag for the site or charger."""

        return cast(
            object | None, self.evse_feature_flags_runtime.feature_flag(key, sn)
        )

    def evse_feature_flag_enabled(self, key: str, sn: str | None = None) -> bool | None:
        """Return a feature flag coerced to a tri-state boolean."""

        return cast(
            bool | None,
            self.evse_feature_flags_runtime.feature_flag_enabled(key, sn),
        )

    @staticmethod
    def _coerce_evse_feature_flags_map(value: object) -> dict[str, object]:
        return EvseFeatureFlagsRuntime.coerce_evse_feature_flags_map(value)

    def _parse_evse_feature_flags_payload(self, payload: object) -> None:
        """Cache site and charger feature flags from the EVSE management payload."""

        self.evse_feature_flags_runtime.parse_payload(payload)

    async def _async_refresh_evse_feature_flags(self, *, force: bool = False) -> None:
        """Refresh EVSE feature flags used for capability gating."""

        await self.evse_feature_flags_runtime.async_refresh(force=force)

    @staticmethod
    def _coerce_optional_bool(value: object) -> bool | None:
        return coerce_optional_bool(value)

    @staticmethod
    def coerce_optional_bool(value: object) -> bool | None:
        return EnphaseCoordinator._coerce_optional_bool(value)

    @staticmethod
    def _parse_percent_value(value: object) -> float | None:
        if value is None:
            return None
        if isinstance(value, bool):
            return float(int(value))
        if isinstance(value, (int, float)):
            try:
                return float(value)
            except Exception:  # noqa: BLE001
                return None
        if not isinstance(value, str):
            return None
        try:
            cleaned = value.strip().replace("%", "")
        except Exception:  # noqa: BLE001
            return None
        if not cleaned:
            return None
        try:
            return float(cleaned)
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _normalize_battery_status_text(value: object) -> str | None:
        if value is None:
            return None
        try:
            text = str(value).strip().lower()
        except Exception:  # noqa: BLE001
            return None
        if not text:
            return None
        normalized = " ".join(text.replace("_", " ").replace("-", " ").split())
        if not normalized:
            return None
        tokens = [token for token in normalized.split(" ") if token]
        token_set = set(tokens)
        if "normal" in token_set and "not" not in token_set:
            return "normal"
        if any(
            token in token_set
            for token in ("error", "fault", "critical", "failed", "alarm")
        ):
            return "error"
        if any(token in token_set for token in ("warning", "warn", "degraded")):
            return "warning"
        if "abnormal" in token_set:
            return "warning"
        if "not reporting" in normalized:
            return "warning"
        if "not" in token_set and "normal" in token_set:
            return "warning"
        return "unknown"

    @staticmethod
    def _battery_status_severity_value(status: str | None) -> int:
        if status is None:
            return BATTERY_STATUS_SEVERITY["unknown"]
        return BATTERY_STATUS_SEVERITY.get(status, BATTERY_STATUS_SEVERITY["unknown"])

    @staticmethod
    def _battery_storage_key(payload: dict[str, object]) -> str | None:
        return BatteryRuntime.storage_key_from_status(payload)

    @staticmethod
    def _normalize_battery_id(value: object) -> str | None:
        return BatteryRuntime.normalize_battery_id(value)

    def _parse_battery_status_payload(
        self, payload: object
    ) -> None:  # pragma: no cover
        self.battery_runtime.parse_battery_status_payload(payload)

    @staticmethod
    def _normalize_storm_guard_state(value: object) -> str | None:  # pragma: no cover
        return BatteryRuntime.normalize_storm_guard_state(value)

    def _clear_storm_guard_pending(self) -> None:  # pragma: no cover
        self.battery_runtime.clear_storm_guard_pending()

    def _set_storm_guard_pending(self, target_state: str) -> None:  # pragma: no cover
        self.battery_runtime.set_storm_guard_pending(target_state)

    def _clear_battery_pending(self) -> None:
        self.battery_runtime.clear_battery_pending()

    def _assert_battery_profile_write_allowed(self) -> None:  # pragma: no cover
        self.battery_runtime.assert_battery_profile_write_allowed()

    def _normalize_battery_reserve_for_profile(self, profile: str, reserve: int) -> int:
        return self.battery_runtime.normalize_battery_reserve_for_profile(
            profile, reserve
        )

    def _effective_profile_matches_pending(self) -> bool:
        return self.battery_runtime.effective_profile_matches_pending()

    def _remember_battery_reserve(
        self, profile: str | None, reserve: int | None
    ) -> None:
        self.battery_runtime.remember_battery_reserve(profile, reserve)

    def dry_contact_settings_matches(
        self, members: Iterable[dict[str, object]]
    ) -> tuple[list[dict[str, object] | None], list[dict[str, object]]]:
        return self.battery_runtime.dry_contact_settings_matches(list(members))

    def _battery_profile_devices_payload(self) -> list[dict[str, object]] | None:
        if not self._battery_profile_devices:
            return None
        payload: list[dict[str, object]] = []
        seen_uuids: set[str] = set()
        for item in self._battery_profile_devices:
            uuid = item.get("uuid")
            if uuid is None:
                continue
            try:
                uuid_text = str(uuid).strip()
            except Exception:  # noqa: BLE001
                continue
            if not uuid_text or uuid_text in seen_uuids:
                continue
            seen_uuids.add(uuid_text)
            entry: dict[str, object] = {
                "uuid": uuid_text,
                "deviceType": "iqEvse",
            }
            enabled = self._coerce_optional_bool(item.get("enable"))
            if enabled is not None:
                entry["enable"] = enabled
            charge_mode = item.get("chargeMode")
            if charge_mode is not None:
                entry["chargeMode"] = str(charge_mode)
            payload.append(entry)
        return payload or None

    def battery_profile_devices_payload(self) -> list[dict[str, object]] | None:
        return self._battery_profile_devices_payload()

    def _target_reserve_for_profile(self, profile: str) -> int:
        return self.battery_runtime.target_reserve_for_profile(profile)

    def _current_savings_sub_type(self) -> str | None:
        return self.battery_runtime.current_savings_sub_type()

    async def _async_apply_battery_profile(
        self,
        *,
        profile: str,
        reserve: int,
        sub_type: str | None = None,
        require_exact_pending_match: bool = True,
    ) -> None:
        await self.battery_runtime.async_apply_battery_profile(
            profile=profile,
            reserve=reserve,
            sub_type=sub_type,
            require_exact_pending_match=require_exact_pending_match,
        )

    def _assert_battery_settings_write_allowed(self) -> None:  # pragma: no cover
        self.battery_runtime.assert_battery_settings_write_allowed()

    def _current_charge_from_grid_schedule_window(self) -> tuple[int, int]:
        return self.battery_runtime.current_charge_from_grid_schedule_window()

    def _battery_itc_disclaimer_value(self) -> str:  # pragma: no cover
        return self.battery_runtime.battery_itc_disclaimer_value()

    def parse_battery_status_payload(self, payload: object) -> None:  # pragma: no cover
        self.battery_runtime.parse_battery_status_payload(payload)

    def _backup_history_tzinfo(self) -> _tz | ZoneInfo:
        return self.battery_runtime.backup_history_tzinfo()

    def _parse_battery_backup_history_payload(
        self,
        payload: object,
    ) -> list[dict[str, object]] | None:
        return self.battery_runtime.parse_battery_backup_history_payload(payload)

    async def _async_refresh_battery_backup_history(
        self, *, force: bool = False
    ) -> None:
        await self.battery_runtime.async_refresh_battery_backup_history(force=force)

    async def _async_refresh_battery_settings(self, *, force: bool = False) -> None:
        await self.battery_runtime.async_refresh_battery_settings(force=force)

    async def _async_refresh_battery_schedules(self) -> None:
        await self.battery_runtime.async_refresh_battery_schedules()

    def parse_battery_schedules_payload(
        self, payload: object
    ) -> None:  # pragma: no cover
        self.battery_runtime.parse_battery_schedules_payload(payload)

    def _parse_battery_schedules_payload(
        self, payload: object
    ) -> None:  # pragma: no cover
        self.battery_runtime.parse_battery_schedules_payload(payload)

    async def _async_refresh_battery_site_settings(
        self, *, force: bool = False
    ) -> None:
        await self.battery_runtime.async_refresh_battery_site_settings(force=force)

    async def _async_refresh_grid_control_check(self, *, force: bool = False) -> None:
        await self.battery_runtime.async_refresh_grid_control_check(force=force)

    async def _async_refresh_grid_outage_context(self, *, force: bool = False) -> None:
        await self.battery_runtime.async_refresh_grid_outage_context(force=force)

    async def _async_refresh_dry_contact_settings(self, *, force: bool = False) -> None:
        await self.battery_runtime.async_refresh_dry_contact_settings(force=force)

    async def async_set_battery_reserve(self, reserve: int) -> None:
        await self.battery_runtime.async_set_battery_reserve(reserve)

    async def async_set_savings_use_battery_after_peak(self, enabled: bool) -> None:
        await self.battery_runtime.async_set_savings_use_battery_after_peak(enabled)

    async def async_cancel_pending_profile_change(self) -> None:
        await self.battery_runtime.async_cancel_pending_profile_change()

    async def async_set_charge_from_grid(self, enabled: bool) -> None:
        await self.battery_runtime.async_set_charge_from_grid(enabled)

    async def async_set_power_match(self, enabled: bool) -> None:
        await self.battery_runtime.async_set_power_match(enabled)

    async def async_set_charge_from_grid_schedule_enabled(self, enabled: bool) -> None:
        await self.battery_runtime.async_set_charge_from_grid_schedule_enabled(enabled)

    async def async_set_charge_from_grid_schedule_time(  # pragma: no cover - compatibility shim
        self,
        *,
        start: dt_time | None = None,
        end: dt_time | None = None,
    ) -> None:
        await self.battery_runtime.async_set_charge_from_grid_schedule_time(
            start=start,
            end=end,
        )

    async def async_set_cfg_schedule_limit(
        self, limit: int
    ) -> None:  # pragma: no cover
        await self.battery_runtime.async_set_cfg_schedule_limit(limit)

    async def async_update_cfg_schedule(
        self,
        *,
        start: dt_time | None = None,
        end: dt_time | None = None,
        limit: int | None = None,
    ) -> None:
        await self.battery_runtime.async_update_cfg_schedule(
            start=start,
            end=end,
            limit=limit,
        )

    async def async_set_discharge_to_grid_schedule_enabled(self, enabled: bool) -> None:
        await self.battery_runtime.async_set_discharge_to_grid_schedule_enabled(enabled)

    async def async_set_discharge_to_grid_schedule_time(
        self,
        *,
        start: dt_time | None = None,
        end: dt_time | None = None,
    ) -> None:
        await self.battery_runtime.async_set_discharge_to_grid_schedule_time(
            start=start,
            end=end,
        )

    async def async_set_discharge_to_grid_schedule_limit(self, limit: int) -> None:
        await self.battery_runtime.async_set_discharge_to_grid_schedule_limit(limit)

    async def async_set_restrict_battery_discharge_schedule_enabled(
        self, enabled: bool
    ) -> None:
        await self.battery_runtime.async_set_restrict_battery_discharge_schedule_enabled(
            enabled
        )

    async def async_set_restrict_battery_discharge_schedule_time(
        self,
        *,
        start: dt_time | None = None,
        end: dt_time | None = None,
    ) -> None:
        await self.battery_runtime.async_set_restrict_battery_discharge_schedule_time(
            start=start,
            end=end,
        )

    async def async_set_restrict_battery_discharge_schedule_limit(
        self, limit: int
    ) -> None:
        await self.battery_runtime.async_set_restrict_battery_discharge_schedule_limit(
            limit
        )

    async def async_request_grid_toggle_otp(self) -> None:
        await self.battery_runtime.async_request_grid_toggle_otp()

    async def async_set_grid_mode(self, mode: str, otp: str) -> None:
        await self.battery_runtime.async_set_grid_mode(mode, otp)

    async def async_set_grid_connection(
        self, enabled: bool, *, otp: str | None = None
    ) -> None:
        await self.battery_runtime.async_set_grid_connection(enabled, otp=otp)

    async def async_set_battery_shutdown_level(
        self, level: int
    ) -> None:  # pragma: no cover
        await self.battery_runtime.async_set_battery_shutdown_level(level)

    def _parse_storm_alert(self, payload: object) -> bool | None:  # pragma: no cover
        return self.battery_runtime.parse_storm_alert(payload)

    def _storm_alert_status_is_inactive(
        self, status: str | None
    ) -> bool:  # pragma: no cover
        return self.battery_runtime.storm_alert_status_is_inactive(status)

    def _storm_alert_is_active(
        self, alert: dict[str, object]
    ) -> bool:  # pragma: no cover
        return self.battery_runtime.storm_alert_is_active(alert)

    async def _async_refresh_storm_guard_profile(self, *, force: bool = False) -> None:
        await self.battery_runtime.async_refresh_storm_guard_profile(force=force)

    async def async_refresh_storm_guard_profile(self, *, force: bool = False) -> None:
        await self._async_refresh_storm_guard_profile(force=force)

    async def _async_refresh_storm_alert(
        self,
        *,
        force: bool = False,
        raise_on_error: bool = False,
    ) -> None:
        if raise_on_error:
            await self.battery_runtime.async_refresh_storm_alert(
                force=force,
                raise_on_error=True,
            )
            return
        await self.battery_runtime.async_refresh_storm_alert(force=force)

    async def async_refresh_storm_alert(
        self,
        *,
        force: bool = False,
        raise_on_error: bool = False,
    ) -> None:
        if raise_on_error:
            await self._async_refresh_storm_alert(force=force, raise_on_error=True)
            return
        await self._async_refresh_storm_alert(force=force)

    async def async_opt_in_all_storm_alerts(self) -> None:
        await self.battery_runtime.async_opt_in_all_storm_alerts()

    async def async_opt_out_all_storm_alerts(self) -> None:
        await self.battery_runtime.async_opt_out_all_storm_alerts()

    async def async_set_storm_guard_enabled(self, enabled: bool) -> None:
        await self.battery_runtime.async_set_storm_guard_enabled(enabled)

    async def async_set_storm_evse_enabled(
        self, enabled: bool, *, serial: str | None = None
    ) -> None:
        if self.cached_reload or not self.runtime_active:
            require_evse_control_status(self, serial)
        with cached_evse_dispatch_scope(
            self, serial, self.battery_runtime.require_storm_evse_control
        ):
            await self.battery_runtime.async_set_storm_evse_enabled(enabled)

    async def _async_resolve_green_battery_settings(
        self, serials: Iterable[str]
    ) -> dict[str, tuple[bool | None, bool]]:
        return await self.evse_runtime.async_resolve_green_battery_settings(serials)

    async def _async_resolve_auth_settings(
        self, serials: Iterable[str]
    ) -> dict[str, tuple[bool | None, bool | None, bool, bool]]:
        return await self.evse_runtime.async_resolve_auth_settings(serials)

    async def _async_resolve_charger_config(
        self,
        serials: Iterable[str],
        *,
        keys: Iterable[str],
    ) -> dict[str, dict[str, object]]:
        return await self.evse_runtime.async_resolve_charger_config(
            serials,
            keys=keys,
        )

    def _resolve_charge_mode_pref(self, sn: str) -> str | None:
        return self.evse_runtime.resolve_charge_mode_pref(sn)

    def _cached_charge_mode_preference(
        self, sn: str, *, now: float | None = None
    ) -> str | None:
        return self.evse_runtime.cached_charge_mode_preference(sn, now=now)

    @staticmethod
    def _schedule_type_charge_mode_preference(schedule_type: object) -> str | None:
        return EvseRuntime.schedule_type_charge_mode_preference(schedule_type)

    def _battery_profile_charge_mode_preference(self, sn: str) -> str | None:
        return self.evse_runtime.battery_profile_charge_mode_preference(sn)

    @staticmethod
    def _normalize_charge_mode_preference(value: object) -> str | None:
        return EvseRuntime.normalize_charge_mode_preference(value)

    def _normalize_effective_charge_mode(self, value: object) -> str | None:
        return self.evse_runtime.normalize_effective_charge_mode(value)

    def _charge_mode_start_preferences(self, sn: str) -> ChargeModeStartPreferences:
        return self.evse_runtime.charge_mode_start_preferences(sn)

    async def _ensure_charge_mode(self, sn: str, target_mode: str) -> None:
        await self.evse_runtime.async_ensure_charge_mode(sn, target_mode)


install_state_descriptors(EnphaseCoordinator)
