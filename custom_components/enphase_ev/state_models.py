from __future__ import annotations

from dataclasses import dataclass, field, fields
from datetime import datetime
import time
from typing import Any, Literal

from homeassistant.util import dt as dt_util

from .const import BATTERY_PROFILE_DEFAULT_RESERVE
from .auth_refresh_state import AuthRefreshState
from .evse_state import EVSEState as EVSEState

type PayloadMap = dict[str, object]
type PayloadRecords = list[PayloadMap]
type PayloadMapByKey = dict[str, PayloadMap]
type CacheSource = tuple[object, ...]
type AIGridControl = Literal["cfg", "cfg_schedule", "dtg", "rbd"]


@dataclass(slots=True)
class DiscoveryState:
    _discovery_snapshot_loaded: bool = False
    _discovery_snapshot_pending: bool = False
    _discovery_snapshot_save_cancel: Any = None
    _warmup_task: Any = None
    _startup_power_task: Any = None
    _startup_power_phase_timings: dict[str, float] = field(default_factory=dict)
    _warmup_in_progress: bool = False
    _warmup_last_error: str | None = None
    _restored_evse_serial_order: list[str] = field(default_factory=list)
    _restored_site_energy_channels: set[str] = field(default_factory=set)
    _restored_gateway_iq_energy_router_records: PayloadRecords = field(
        default_factory=list
    )
    _topology_listeners: list[Any] = field(default_factory=list)
    _topology_snapshot_cache: object | None = None
    _gateway_inventory_summary_cache: PayloadMap = field(default_factory=dict)
    _gateway_inventory_summary_source: CacheSource | None = None
    _microinverter_inventory_summary_cache: PayloadMap = field(default_factory=dict)
    _microinverter_inventory_summary_source: CacheSource | None = None
    _heatpump_inventory_summary_cache: PayloadMap = field(default_factory=dict)
    _heatpump_inventory_summary_source: CacheSource | None = None
    _heatpump_type_summaries_cache: PayloadMapByKey = field(default_factory=dict)
    _heatpump_type_summaries_source: CacheSource | None = None
    _gateway_iq_energy_router_records_cache: PayloadRecords = field(
        default_factory=list
    )
    _gateway_iq_energy_router_records_source: CacheSource | None = None
    _gateway_iq_energy_router_records_by_key_cache: PayloadMapByKey = field(
        default_factory=dict
    )
    _topology_refresh_suppressed: int = 0
    _topology_refresh_pending: bool = False
    _site_energy_discovery_ready: bool = False
    _hems_inventory_ready: bool = False
    _devices_inventory_ready: bool = False
    _debug_summary_log_cache: PayloadMap = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class BatteryControlCapability:
    show: bool | None = None
    enabled: bool | None = None
    locked: bool | None = None
    show_day_schedule: bool | None = None
    schedule_supported: bool | None = None
    force_schedule_supported: bool | None = None
    force_schedule_opted: bool | None = None


@dataclass(frozen=True, slots=True)
class AIOptimisationSettings:
    reserve: int | None = None
    cfg: bool | None = None
    cfg_schedule: bool | None = None
    dtg: bool | None = None
    rbd: bool | None = None
    settings_profile: str | None = None
    retained_live_profile: bool = False


@dataclass(frozen=True, slots=True)
class BatteryStorageDiscoverySnapshot:
    """Live battery identities and whether they support inventory cleanup."""

    observed_serials: frozenset[str] = frozenset()
    restored_serials: frozenset[str] = frozenset()
    roster_authoritative: bool = False
    confirmed_serials: frozenset[str] | None = None

    @property
    def discoverable_serials(self) -> frozenset[str]:
        return self.observed_serials | self.restored_serials


@dataclass(slots=True)
class EndpointFamilyHealth:
    request_count: int = 0
    last_request_utc: datetime | None = None
    consecutive_failures: int = 0
    last_success_utc: datetime | None = None
    last_success_mono: float | None = None
    last_failure_utc: datetime | None = None
    last_status: int | None = None
    next_retry_mono: float | None = None
    next_retry_utc: datetime | None = None
    cooldown_active: bool = False
    support_state: str = "unknown"
    last_error: str | None = None
    degraded: bool | None = None
    partial_success: bool = False
    successful_items: int | None = None
    total_items: int | None = None
    using_cached_data: bool = False
    cache_stale: bool = False
    transport_failure: bool = False

    def restore_retry(
        self,
        deadline: datetime,
        *,
        status: int | None,
        failures: int,
        support_state: str,
        last_error: str | None = None,
    ) -> None:
        """Apply a validated HTTP or transport retry without shortening a wait."""
        remaining = (deadline - dt_util.utcnow()).total_seconds()
        if remaining <= 0 or (
            self.next_retry_utc is not None and self.next_retry_utc >= deadline
        ):
            return
        self.next_retry_mono = time.monotonic() + remaining
        self.next_retry_utc = deadline
        self.cooldown_active = True
        self.last_status = status
        self.transport_failure = status is None
        self.support_state = support_state
        self.consecutive_failures = failures
        self.last_error = last_error


@dataclass(slots=True)
class RefreshHealthState:
    last_set_amps: dict[str, int] = field(default_factory=dict)
    _amp_restart_tasks: dict[str, Any] = field(default_factory=dict)
    last_success_utc: datetime | None = None
    latency_ms: int | None = None
    last_failure_utc: datetime | None = None
    last_failure_status: int | None = None
    last_failure_description: str | None = None
    last_failure_response: str | None = None
    last_failure_source: str | None = None
    last_failure_endpoint: str | None = None
    payload_using_stale: bool = False
    payload_failure_kind: str | None = None
    backoff_ends_utc: datetime | None = None
    _unauth_errors: int = 0
    _rate_limit_hits: int = 0
    _http_errors: int = 0
    _network_errors: int = 0
    _payload_errors: int = 0
    _cloud_issue_reported: bool = False
    _backoff_until: float | None = None
    _backoff_cancel: Any = None
    _backoff_refresh_tasks: set[Any] = field(default_factory=set)
    _last_error: str | None = None
    _streaming: bool = False
    _streaming_until: float | None = None
    _streaming_manual: bool = False
    _streaming_targets: dict[str, bool] = field(default_factory=dict)
    _streaming_stop_task: Any = None
    _network_issue_reported: bool = False
    _dns_failures: int = 0
    _dns_issue_reported: bool = False
    _rate_limit_issue_reported: bool = False
    _rate_limit_issue_clear_checked: bool = False
    _scheduler_available: bool = True
    _scheduler_failures: int = 0
    _scheduler_last_error: str | None = None
    _scheduler_last_failure_utc: datetime | None = None
    _scheduler_backoff_until: float | None = None
    _scheduler_backoff_ends_utc: datetime | None = None
    _scheduler_issue_reported: bool = False
    _auth_settings_available: bool = True
    _auth_settings_failures: int = 0
    _auth_settings_last_error: str | None = None
    _auth_settings_last_failure_utc: datetime | None = None
    _auth_settings_backoff_until: float | None = None
    _auth_settings_backoff_ends_utc: datetime | None = None
    _auth_settings_issue_reported: bool = False
    _hems_auth_backoff_until: float | None = None
    _hems_auth_backoff_ends_utc: datetime | None = None
    _hems_auth_failure_count: int = 0
    _hems_auth_last_failure_utc: datetime | None = None
    _hems_auth_last_success_utc: datetime | None = None
    _hems_auth_last_endpoint: str | None = None
    _hems_auth_last_status: int | None = None
    _hems_auth_last_reason: str | None = None
    _hems_auth_issue_reported: bool = False
    _hems_auth_manual_clear_until: float | None = None
    _session_history_issue_reported: bool = False
    _site_energy_issue_reported: bool = False
    _payload_health: PayloadMapByKey = field(default_factory=dict)
    _phase_timings: dict[str, float] = field(default_factory=dict)
    _bootstrap_phase_timings: dict[str, float] = field(default_factory=dict)
    _warmup_phase_timings: dict[str, float] = field(default_factory=dict)
    _setup_phase_timings: dict[str, float] = field(default_factory=dict)
    _setup_milestones: dict[str, float] = field(default_factory=dict)
    _setup_started_mono: float | None = None
    _refresh_performance_history: list[dict[str, object]] = field(default_factory=list)
    _has_successful_refresh: bool = False
    _status_charger_data_authoritative: bool = False
    _status_charger_data_serials: list[str] | None = None
    _empty_status_charger_data_count: int = 0
    _session_history_cache_shim: dict[
        tuple[str, str], tuple[float, list[dict[str, object]]]
    ] = field(default_factory=dict)
    _session_history_interval_min: int = 0
    _session_history_cache_ttl_value: float | None = None
    _session_history_day_retention: int = 0
    _operating_v: dict[str, int] = field(default_factory=dict)
    _fast_until: float | None = None
    _endpoint_family_health: dict[str, EndpointFamilyHealth] = field(
        default_factory=dict
    )
    _endpoint_failure_history: list[dict[str, object]] = field(default_factory=list)
    _endpoint_manual_bypass_requested: bool = False
    _endpoint_manual_bypass_active: bool = False


@dataclass(slots=True)
class InventoryState:
    # Publication excludes only explicitly marked internal fields. New observable
    # values participate regardless of their names; raw data and clocks opt out.
    array_capacity: dict[str, Any] = field(default_factory=dict)
    array_capacity_next_refresh: float = field(
        default=0.0, metadata={"publication": False}
    )
    cloud_metadata: dict[str, object] = field(default_factory=dict)
    # Publish expiry even if inventory refresh fails and the raw flag stays unchanged.
    _gateway_data_update_pending: bool | None = field(
        default=None,
        metadata={
            "publication_property": "gateway_data_update_pending",
            "project": False,
        },
    )
    gateway_today_refresh_after: float = field(
        default=0.0, metadata={"publication": False, "project": False}
    )
    _gateway_today_connections: dict[str, dict[str, bool]] = field(default_factory=dict)
    _inverters_inventory_cache_until: float | None = field(
        default=None, metadata={"publication": False}
    )
    _devices_inventory_cache_until: float | None = field(
        default=None, metadata={"publication": False}
    )
    _devices_inventory_payload: PayloadMap | None = field(
        default=None, metadata={"publication": False}
    )
    _status_payload_cache: PayloadMap | None = field(
        default=None, metadata={"publication": False}
    )
    _system_dashboard_cache_until: float | None = field(
        default=None, metadata={"publication": False}
    )
    _system_dashboard_devices_tree_raw: PayloadMap | None = field(
        default=None, metadata={"publication": False}
    )
    _system_dashboard_devices_tree_payload: PayloadMap | None = field(
        default=None, metadata={"publication": False}
    )
    _system_dashboard_devices_details_raw: dict[str, dict[str, PayloadMap]] = field(
        default_factory=dict, metadata={"publication": False}
    )
    _system_dashboard_devices_details_payloads: PayloadMapByKey = field(
        default_factory=dict, metadata={"publication": False}
    )
    _system_dashboard_detail_failures: dict[str, str] = field(default_factory=dict)
    _system_dashboard_hierarchy_index: PayloadMapByKey = field(default_factory=dict)
    _system_dashboard_hierarchy_summary: PayloadMap = field(default_factory=dict)
    _system_dashboard_type_summaries: PayloadMapByKey = field(default_factory=dict)
    _inverters_inventory_payload: PayloadMap | None = field(
        default=None, metadata={"publication": False}
    )
    _inverter_status_cache_until: float | None = field(
        default=None, metadata={"publication": False}
    )
    _inverter_status_payload: PayloadMap | None = field(
        default=None, metadata={"publication": False}
    )
    _inverter_production_cache_until: float | None = field(
        default=None, metadata={"publication": False}
    )
    _inverter_production_payload: PayloadMap | None = field(
        default=None, metadata={"publication": False}
    )
    _inverter_data: PayloadMapByKey = field(default_factory=dict)
    _inverter_order: list[str] = field(default_factory=list)
    _inverter_panel_info: PayloadMap | None = None
    _inverter_status_type_counts: dict[str, int] = field(default_factory=dict)
    _inverter_summary_counts: dict[str, int] = field(
        default_factory=lambda: {
            "total": 0,
            "normal": 0,
            "warning": 0,
            "error": 0,
            "not_reporting": 0,
        }
    )
    _inverter_model_counts: dict[str, int] = field(default_factory=dict)
    _type_device_buckets: PayloadMapByKey = field(default_factory=dict)
    _type_device_order: list[str] = field(default_factory=list)
    _inverter_production_cache_key: tuple[str, str] | None = None
    _inverter_dashboard_inventory: PayloadMapByKey = field(default_factory=dict)
    _inverter_parameter_ids: list[str] = field(default_factory=list)
    _inverter_parameter_columns: list[str] = field(default_factory=list)
    _inverter_parameter_telemetry: PayloadMapByKey = field(default_factory=dict)
    _inverter_parameter_success_mono: dict[str, dict[str, float]] = field(
        default_factory=dict, metadata={"publication": False}
    )

    def set_gateway_data_update_pending(
        self, value: bool | None, *, refresh_after: float
    ) -> None:
        """Keep the observation and its monotonic refresh deadline together."""
        self._gateway_data_update_pending = value
        self.gateway_today_refresh_after = refresh_after

    @property
    def gateway_data_update_pending(self) -> bool | None:
        """Expose only a current site-today observation."""
        if self._gateway_data_update_pending is None:
            return None
        if time.monotonic() >= self.gateway_today_refresh_after:
            return None
        return self._gateway_data_update_pending


@dataclass(slots=True)
class HeatpumpState:
    _hems_support_preflight_cache_until: float | None = field(
        default=None, metadata={"publication": False}
    )
    _hems_devices_cache_until: float | None = field(
        default=None, metadata={"publication": False}
    )
    _hems_devices_payload: PayloadMap | None = field(
        default=None, metadata={"publication": False}
    )
    _hems_devices_last_success_mono: float | None = field(
        default=None, metadata={"publication": False}
    )
    _hems_devices_last_success_utc: datetime | None = field(
        default=None, metadata={"publication": False}
    )
    _hems_devices_using_stale: bool = False
    _heatpump_runtime_diagnostics_cache_until: float | None = field(
        default=None, metadata={"publication": False}
    )
    _show_livestream_payload: PayloadMap | None = field(
        default=None, metadata={"publication": False}
    )
    _heatpump_events_payloads: PayloadRecords = field(
        default_factory=list, metadata={"publication": False}
    )
    _heatpump_runtime_diagnostics_error: str | None = None
    _heatpump_runtime_state: PayloadMap | None = None
    _heatpump_runtime_state_cache_until: float | None = field(
        default=None, metadata={"publication": False}
    )
    _heatpump_runtime_state_backoff_until: float | None = field(
        default=None, metadata={"publication": False}
    )
    _heatpump_runtime_state_last_error: str | None = None
    _heatpump_runtime_state_last_success_mono: float | None = field(
        default=None, metadata={"publication": False}
    )
    _heatpump_runtime_state_last_success_utc: datetime | None = field(
        default=None, metadata={"publication": False}
    )
    _heatpump_runtime_state_using_stale: bool = False
    _heatpump_known_present: bool = False
    _heatpump_daily_consumption: PayloadMap | None = None
    _heatpump_daily_consumption_cache_until: float | None = field(
        default=None, metadata={"publication": False}
    )
    _heatpump_daily_consumption_backoff_until: float | None = field(
        default=None, metadata={"publication": False}
    )
    _heatpump_daily_consumption_last_error: str | None = None
    _heatpump_daily_consumption_cache_key: tuple[str, str] | None = None
    _heatpump_daily_consumption_last_success_mono: float | None = field(
        default=None, metadata={"publication": False}
    )
    _heatpump_daily_consumption_last_success_utc: datetime | None = field(
        default=None, metadata={"publication": False}
    )
    _heatpump_daily_consumption_using_stale: bool = False
    _heatpump_daily_split_last_error: str | None = None
    _heatpump_daily_split_last_success_mono: float | None = field(
        default=None, metadata={"publication": False}
    )
    _heatpump_daily_split_last_success_utc: datetime | None = field(
        default=None, metadata={"publication": False}
    )
    _heatpump_daily_split_using_stale: bool = False
    _heatpump_power_w: float | None = None
    _heatpump_power_sample_utc: datetime | None = None
    _heatpump_power_start_utc: datetime | None = None
    _heatpump_power_device_uid: str | None = None
    _heatpump_power_source: str | None = None
    _heatpump_power_raw_w: float | None = None
    _heatpump_power_window_seconds: float | None = None
    _heatpump_power_validation: str | None = None
    _heatpump_power_smoothed: bool = False
    _heatpump_power_sample_history: PayloadRecords = field(
        default_factory=list, metadata={"publication": False}
    )
    _heatpump_power_cache_until: float | None = field(
        default=None, metadata={"publication": False}
    )
    _heatpump_power_backoff_until: float | None = field(
        default=None, metadata={"publication": False}
    )
    _heatpump_power_last_error: str | None = None
    _heatpump_power_last_success_mono: float | None = field(
        default=None, metadata={"publication": False}
    )
    _heatpump_power_last_success_utc: datetime | None = field(
        default=None, metadata={"publication": False}
    )
    _heatpump_power_using_stale: bool = False
    _heatpump_power_snapshot: PayloadMap | None = None


@dataclass(slots=True)
class BatteryState:
    _storm_guard_state: str | None = None
    _storm_evse_enabled: bool | None = None
    _storm_guard_pending_state: str | None = None
    _storm_guard_pending_expires_mono: float | None = None
    _storm_alert_active: bool | None = None
    _storm_alert_critical_override: bool | None = None
    _storm_alerts: PayloadRecords = field(default_factory=list)
    _storm_guard_cache_until: float | None = field(
        default=None, metadata={"publication": False}
    )
    _storm_alert_cache_until: float | None = field(
        default=None, metadata={"publication": False}
    )
    _grid_control_check_cache_until: float | None = field(
        default=None, metadata={"publication": False}
    )
    _grid_control_check_last_success_mono: float | None = field(
        default=None, metadata={"publication": False}
    )
    _grid_control_check_failures: int = 0
    _grid_control_check_payload: PayloadMap | None = field(
        default=None, metadata={"publication": False}
    )
    _grid_control_disable: bool | None = None
    _grid_control_active_download: bool | None = None
    _grid_control_sunlight_backup_system_check: bool | None = None
    _grid_control_grid_outage_check: bool | None = None
    _grid_control_user_initiated_toggle: bool | None = None
    _grid_control_supported: bool | None = None
    _grid_mode_status_cache_until: float | None = field(
        default=None, metadata={"publication": False}
    )
    _grid_mode_status_last_success_mono: float | None = field(
        default=None, metadata={"publication": False}
    )
    _grid_mode_status_failures: int = 0
    _grid_mode_status_payload: PayloadMap | None = field(
        default=None, metadata={"publication": False}
    )
    _grid_mode_status_supported: bool | None = None
    _grid_mode_status: str | None = None
    _grid_mode_status_raw: str | None = field(
        default=None, metadata={"publication": False}
    )
    _grid_outage_context_cache_until: float | None = field(
        default=None, metadata={"publication": False}
    )
    _grid_outage_context_last_success_mono: float | None = field(
        default=None, metadata={"publication": False}
    )
    _grid_outage_context_failures: int = 0
    _grid_outage_context_payload: PayloadMap | None = field(
        default=None, metadata={"publication": False}
    )
    _grid_outage_context_supported: bool | None = None
    _grid_outage_is_grid_outage: bool | None = None
    _grid_outage_show_grid_connect: bool | None = None
    _grid_outage_has_battery: bool | None = None
    _grid_outage_is_sunlight_backup: bool | None = None
    _dry_contact_settings_cache_until: float | None = field(
        default=None, metadata={"publication": False}
    )
    _dry_contact_settings_last_success_mono: float | None = field(
        default=None, metadata={"publication": False}
    )
    _dry_contact_settings_failures: int = 0
    _dry_contact_settings_payload: PayloadMap | None = field(
        default=None, metadata={"publication": False}
    )
    _dry_contact_settings_supported: bool | None = None
    _dry_contact_settings_entries: PayloadRecords = field(default_factory=list)
    _dry_contact_unmatched_settings: PayloadRecords = field(default_factory=list)
    _battery_site_settings_cache_until: float | None = field(
        default=None, metadata={"publication": False}
    )
    _battery_show_production: bool | None = None
    _battery_show_consumption: bool | None = None
    _battery_show_charge_from_grid: bool | None = None
    _battery_show_savings_mode: bool | None = None
    _battery_show_ai_optimisation_mode: bool | None = None
    _battery_is_emea: bool | None = None
    _battery_show_ai_opti_savings_mode: bool | None = None
    _battery_show_storm_guard: bool | None = None
    _battery_show_full_backup: bool | None = None
    _battery_show_battery_backup_percentage: bool | None = None
    _battery_reserve_explicitly_exposed: bool = False
    _battery_is_charging_modes_enabled: bool | None = None
    _battery_has_encharge: bool | None = None
    _battery_has_acb: bool | None = None
    _battery_has_enpower: bool | None = None
    _battery_limit_support: bool | None = None
    _battery_country_code: str | None = None
    _battery_region: str | None = None
    _battery_locale: str | None = None
    _battery_timezone: str | None = None
    _battery_feature_details: PayloadMap = field(default_factory=dict)
    _battery_user_is_owner: bool | None = None
    _battery_user_is_installer: bool | None = None
    _battery_site_status_code: str | None = None
    _battery_site_status_text: str | None = None
    _battery_site_status_severity: str | None = None
    _battery_profile: str | None = None
    _battery_profile_authoritative_seen: bool = False
    _battery_profile_authoritative_seen_mono: float | None = field(
        default=None, metadata={"publication": False}
    )
    _battery_live_profile: str | None = None
    _battery_live_profile_label: str | None = None
    _battery_live_profile_sample_utc: datetime | None = None
    _battery_backup_percentage: int | None = None
    _battery_backup_percentage_min: int | None = None
    _battery_backup_percentage_max: int | None = None
    _battery_operation_mode_sub_type: str | None = None
    _battery_supports_mqtt: bool | None = None
    _battery_polling_interval_s: int | None = None
    _battery_dtg_control: BatteryControlCapability | None = None
    _battery_cfg_control_show: bool | None = None
    _battery_cfg_control_enabled: bool | None = None
    _battery_cfg_control_schedule_supported: bool | None = None
    _battery_cfg_control_force_schedule_supported: bool | None = None
    _battery_cfg_control: BatteryControlCapability | None = None
    _battery_rbd_control: BatteryControlCapability | None = None
    _battery_power_match_control: BatteryControlCapability | None = None
    _battery_system_task: bool | None = None
    _battery_profile_evse_device: PayloadMap | None = None
    _battery_use_battery_for_self_consumption: bool | None = None
    _battery_profile_devices: PayloadRecords = field(default_factory=list)
    _battery_profile_devices_last_success_mono: float | None = field(
        default=None, metadata={"publication": False}
    )
    _battery_pending_profile: str | None = None
    _battery_pending_reserve: int | None = None
    _battery_pending_sub_type: str | None = None
    _battery_pending_requested_at: datetime | None = None
    _battery_pending_requested_mono: float | None = None
    _battery_pending_require_exact_settings: bool = True
    _battery_pending_authoritative_confirmation_required: bool = False
    _battery_profile_read_generation: int = field(
        default=0, metadata={"publication": False}
    )
    _battery_optimistic_profile: str | None = None
    _battery_optimistic_reserve: int | None = None
    _battery_optimistic_sub_type: str | None = None
    _battery_optimistic_until_mono: float | None = None
    _battery_backend_profile_update_pending: bool | None = None
    _battery_backend_not_pending_observed_at: datetime | None = None
    _battery_profile_reserve_memory: dict[str, int] = field(
        default_factory=lambda: dict(BATTERY_PROFILE_DEFAULT_RESERVE)
    )
    _battery_profile_issue_reported: bool = False
    _battery_profile_write_lock: Any = field(
        default=None, metadata={"publication": False}
    )
    _battery_profile_recovery_restore_task: Any = field(
        default=None, metadata={"publication": False}
    )
    _battery_profile_last_write_mono: float | None = field(
        default=None, metadata={"publication": False}
    )
    _battery_settings_write_lock: Any = field(
        default=None, metadata={"publication": False}
    )
    _battery_settings_last_write_mono: float | None = field(
        default=None, metadata={"publication": False}
    )
    _battery_settings_cache_until: float | None = field(
        default=None, metadata={"publication": False}
    )
    _battery_cfg_pending_charge_from_grid: bool | None = None
    _battery_cfg_pending_schedule_enabled: bool | None = None
    _battery_cfg_pending_begin_time: int | None = None
    _battery_cfg_pending_end_time: int | None = None
    _battery_cfg_pending_expires_mono: float | None = None
    _battery_grid_mode: str | None = None
    _battery_hide_charge_from_grid: bool | None = None
    _battery_envoy_supports_vls: bool | None = None
    _battery_charge_from_grid: bool | None = None
    _battery_charge_from_grid_schedule_enabled: bool | None = None
    _battery_charge_begin_time: int | None = None
    _battery_charge_end_time: int | None = None
    _battery_cfg_schedule_limit: int | None = None
    _battery_cfg_schedule_id: str | None = None
    _battery_cfg_schedule_days: list[int] | None = None
    _battery_cfg_schedule_timezone: str | None = None
    _battery_cfg_schedule_status: str | None = None
    _battery_cfg_schedule_enabled: bool | None = None
    _battery_dtg_begin_time: int | None = None
    _battery_dtg_end_time: int | None = None
    _battery_dtg_control_begin_time: int | None = None
    _battery_dtg_control_end_time: int | None = None
    _battery_dtg_schedule_limit: int | None = None
    _battery_dtg_schedule_id: str | None = None
    _battery_dtg_schedule_days: list[int] | None = None
    _battery_dtg_schedule_timezone: str | None = None
    _battery_dtg_schedule_status: str | None = None
    _battery_dtg_schedule_enabled: bool | None = None
    _battery_dtg_toggle_target_enabled: bool | None = None
    _battery_rbd_begin_time: int | None = None
    _battery_rbd_end_time: int | None = None
    _battery_rbd_control_begin_time: int | None = None
    _battery_rbd_control_end_time: int | None = None
    _battery_rbd_schedule_limit: int | None = None
    _battery_rbd_schedule_id: str | None = None
    _battery_rbd_schedule_days: list[int] | None = None
    _battery_rbd_schedule_timezone: str | None = None
    _battery_rbd_schedule_status: str | None = None
    _battery_rbd_schedule_enabled: bool | None = None
    _battery_rbd_toggle_target_enabled: bool | None = None
    _battery_schedules_payload: PayloadMap | None = None
    _battery_accepted_itc_disclaimer: str | None = None
    _battery_very_low_soc: int | None = None
    _battery_very_low_soc_min: int | None = None
    _battery_very_low_soc_max: int | None = None
    _battery_site_settings_payload: PayloadMap | None = field(
        default=None, metadata={"publication": False}
    )
    _battery_profile_payload: PayloadMap | None = field(
        default=None, metadata={"publication": False}
    )
    _battery_settings_payload: PayloadMap | None = field(
        default=None, metadata={"publication": False}
    )
    _battery_status_cache_until: float | None = field(
        default=None, metadata={"publication": False}
    )
    _battery_status_payload: PayloadMap | None = field(
        default=None, metadata={"publication": False}
    )
    _battery_backup_history_payload: PayloadMap | None = field(
        default=None, metadata={"publication": False}
    )
    _battery_backup_history_events: PayloadRecords = field(default_factory=list)
    _battery_backup_history_cache_until: float | None = field(
        default=None, metadata={"publication": False}
    )
    _battery_storage_data: PayloadMapByKey = field(default_factory=dict)
    _battery_storage_order: list[str] = field(default_factory=list)
    _battery_aggregate_charge_pct: float | None = None
    _battery_aggregate_status: str | None = None
    _battery_aggregate_status_details: PayloadMap = field(default_factory=dict)
    _battery_summary_sample_utc: datetime | None = None


type CoordinatorState = (
    DiscoveryState
    | RefreshHealthState
    | AuthRefreshState
    | InventoryState
    | HeatpumpState
    | EVSEState
    | BatteryState
)
type StateModelRegistry = dict[str, type[CoordinatorState]]


STATE_MODELS: StateModelRegistry = {
    "discovery_state": DiscoveryState,
    "refresh_state": RefreshHealthState,
    "auth_state": AuthRefreshState,
    "inventory_state": InventoryState,
    "heatpump_state": HeatpumpState,
    "evse_state": EVSEState,
    "battery_state": BatteryState,
}


class StateBackedAttribute:
    """Descriptor that stores coordinator fields on grouped runtime state."""

    def __init__(self, state_model_name: str, attribute_name: str) -> None:
        self._state_model_name = state_model_name
        self._attribute_name = attribute_name

    def __get__(self, instance: object, owner: type | None = None) -> Any:
        if instance is None:
            return self
        state_model = getattr(instance, "__dict__", {}).get(self._state_model_name)
        if state_model is not None:
            return getattr(state_model, self._attribute_name)
        if self._attribute_name in getattr(instance, "__dict__", {}):
            return instance.__dict__[self._attribute_name]
        raise AttributeError(
            f"{type(instance).__name__} has no attribute {self._attribute_name!r}"
        )

    def __set__(self, instance: object, value: Any) -> None:
        state_model = getattr(instance, "__dict__", {}).get(self._state_model_name)
        if state_model is not None:
            setattr(state_model, self._attribute_name, value)
            return
        instance.__dict__[self._attribute_name] = value


def install_state_descriptors(target_cls: type) -> None:
    """Install explicit coordinator descriptors for grouped runtime fields."""

    for model_name, model_type in STATE_MODELS.items():
        for model_field in fields(model_type):
            if not model_field.metadata.get("project", True):
                continue
            if model_field.name in target_cls.__dict__:
                continue
            setattr(
                target_cls,
                model_field.name,
                StateBackedAttribute(model_name, model_field.name),
            )
