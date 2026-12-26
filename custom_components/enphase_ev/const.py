from typing import NamedTuple


class _EvseSummaryReadKeys(NamedTuple):
    """Provenance keys for one normalized charger Summary field."""

    live_value: str
    restored_until: str
    valid_until: str
    also_read_from_core: bool = False


DOMAIN = "enphase_ev"

# Internal provenance fields carried by normalized charger readings.
EVSE_LIVE_STATUS = "_startup_live_status"
EVSE_STATUS_VALID_UNTIL = "_status_valid_until"
EVSE_LAST_REPORT_FALLBACK = "_last_report_from_status_envelope"
EVSE_AMP_SUMMARY_VALID_UNTIL = "_summary_amp_valid_until"
EVSE_AMP_BOUND_FIELDS = ("min_amp", "max_amp", "max_current", "amp_granularity")
EVSE_LIVE_POWER = "_startup_live_power"
EVSE_POWER_VALID_UNTIL = "derived_power_valid_until"
EVSE_OBSERVED_IDLE = "_startup_observed_idle"
EVSE_RESTORED_SUMMARY_UNTIL = "_reload_summary_until"
EVSE_SUMMARY_READ_FIELDS = {
    "status": _EvseSummaryReadKeys(
        live_value=EVSE_LIVE_STATUS,
        restored_until=EVSE_RESTORED_SUMMARY_UNTIL,
        valid_until="_summary_status_valid_until",
    ),
    "phase_mode": _EvseSummaryReadKeys(
        live_value="_startup_live_phase",
        restored_until="_reload_phase_until",
        valid_until="_summary_phase_valid_until",
    ),
    "last_reported_at": _EvseSummaryReadKeys(
        live_value="_startup_live_last_report",
        restored_until="_reload_last_report_until",
        valid_until="_summary_last_report_valid_until",
        also_read_from_core=True,
    ),
    "commissioned": _EvseSummaryReadKeys(
        live_value="_startup_live_commissioned",
        restored_until="_reload_commissioned_until",
        valid_until="_summary_commissioned_valid_until",
        also_read_from_core=True,
    ),
    "dlb_enabled": _EvseSummaryReadKeys(
        live_value="_startup_live_dlb_enabled",
        restored_until="_reload_dlb_enabled_until",
        valid_until="_summary_dlb_enabled_valid_until",
    ),
}
EVSE_RESTORED_POWER_UNTIL = "_reload_power_until"
EVSE_TIMESERIES_PAYLOAD_FIELDS = (
    "evse_daily_energy_kwh",
    "evse_lifetime_energy_kwh",
    "evse_timeseries_interval_minutes",
    "evse_timeseries_last_reported_at",
    "evse_timeseries_source",
)
EVSE_SESSION_HISTORY_DAY = "energy_today_sessions_day"
EVSE_SESSION_HISTORY_PAYLOAD_FIELDS = (
    EVSE_SESSION_HISTORY_DAY,
    "energy_today_sessions",
    "energy_today_sessions_kwh",
)

CONF_SITE_ID = "site_id"
CONF_SITE_NAME = "site_name"
CONF_SERIALS = "serials"
CONF_SELECTED_TYPE_KEYS = "selected_type_keys"
CONF_HEATPUMP_DISCOVERY_HANDLED = "heatpump_discovery_handled"
CONF_SITE_ONLY = "site_only"
CONF_INCLUDE_INVERTERS = "include_inverters"
CONF_EAUTH = "e_auth_token"
CONF_ACCESS_TOKEN = "access_token"
CONF_COOKIE = "cookie"
CONF_SESSION_ID = "session_id"
CONF_TOKEN_EXPIRES_AT = "token_expires_at"
CONF_AUTH_REFRESH_ATTEMPT_COUNT = "auth_refresh_attempt_count"
CONF_AUTH_REFRESH_SUCCESS_COUNT = "auth_refresh_success_count"
CONF_AUTH_REFRESH_FAILURE_COUNT = "auth_refresh_failure_count"
CONF_AUTH_REFRESH_SUSPENDED_UNTIL = "auth_refresh_suspended_until"
CONF_AUTH_BLOCKED_UNTIL = "auth_blocked_until"
CONF_AUTH_BLOCK_REASON = "auth_block_reason"
CONF_HEMS_AUTH_BACKOFF_UNTIL = "hems_auth_backoff_until"
CONF_HEMS_AUTH_FAILURE_COUNT = "hems_auth_failure_count"
CONF_HEMS_AUTH_LAST_FAILURE_UTC = "hems_auth_last_failure_utc"
CONF_HEMS_AUTH_LAST_SUCCESS_UTC = "hems_auth_last_success_utc"
CONF_HEMS_AUTH_LAST_ENDPOINT = "hems_auth_last_endpoint"
CONF_HEMS_AUTH_LAST_STATUS = "hems_auth_last_status"
CONF_HEMS_AUTH_LAST_REASON = "hems_auth_last_reason"
CONF_EMAIL = "email"
CONF_PASSWORD = "password"
CONF_REMEMBER_PASSWORD = "remember_password"
CONF_SCAN_INTERVAL = "scan_interval"
DEFAULT_SCAN_INTERVAL = 60
DEFAULT_FAST_POLL_INTERVAL = 30
DEFAULT_SLOW_POLL_INTERVAL = 60
MIN_FAST_POLL_INTERVAL = 30
MIN_SLOW_POLL_INTERVAL = 60
MAX_POLL_INTERVAL = 3600

# Option keys
OPT_EXPORT_LIMIT_CONTROLS_ENABLED = "export_limit_controls_enabled"
OPT_EXPORT_LIMIT_DEFAULT_WATTS = "export_limit_default_watts"
OPT_EXPORT_LIMIT_SLEW_RATE = "export_limit_slew_rate"
OPT_FAST_POLL_INTERVAL = "fast_poll_interval"
OPT_SLOW_POLL_INTERVAL = "slow_poll_interval"
OPT_FAST_WHILE_STREAMING = "fast_while_streaming"
OPT_USE_15_MINUTE_POWER_AVERAGE = "use_15_minute_power_average"
OPT_MQTT_READINGS_ENABLED = "mqtt_readings_enabled"
OPT_NOMINAL_VOLTAGE = "nominal_voltage"
OPT_API_TIMEOUT = "api_timeout"
OPT_SESSION_HISTORY_INTERVAL = "session_history_interval"
OPT_SCHEDULE_SYNC_ENABLED = "schedule_sync_enabled"
OPT_BATTERY_SCHEDULES_ENABLED = "battery_schedules_enabled"
OPT_DIRECTIONAL_BATTERY_ENERGY_ENABLED = "directional_battery_energy_enabled"
OPT_DIRECTIONAL_BATTERY_POWER_ENABLED = "directional_battery_power_enabled"
OPT_SYSTEM_EVENT_REPAIR_ISSUES = "system_event_repair_issues"
OPT_DEGRADED_SERVICE_REPAIR_ISSUES = "degraded_service_repair_issues"
OPT_DESCRIPTIVE_ACTIVITY_ENTRIES = "descriptive_activity_entries"
OPT_WEATHER_ENABLED = "weather_enabled"
OPT_VPP_EVENTS_ENABLED = "vpp_events_enabled"
OPT_GRID_PROFILE_CONTROLS_ENABLED = "grid_profile_controls_enabled"
OPT_MICROINVERTER_LIFETIME_ENERGY_ENABLED = "microinverter_lifetime_energy_enabled"
OPT_MICROINVERTER_POWER_ENABLED = "microinverter_power_enabled"
OPT_PRICING_EDITS_ENABLED = "pricing_edits_enabled"
DEFAULT_SCHEDULE_SYNC_ENABLED = True
DEFAULT_BATTERY_SCHEDULES_ENABLED = True
DEFAULT_DIRECTIONAL_BATTERY_ENERGY_ENABLED = True
DEFAULT_DIRECTIONAL_BATTERY_POWER_ENABLED = False
DEFAULT_SYSTEM_EVENT_REPAIR_ISSUES = False
DEFAULT_DEGRADED_SERVICE_REPAIR_ISSUES = False
DEFAULT_DESCRIPTIVE_ACTIVITY_ENTRIES = False
DEFAULT_WEATHER_ENABLED = False
DEFAULT_VPP_EVENTS_ENABLED = False
DEFAULT_GRID_PROFILE_CONTROLS_ENABLED = False
DEFAULT_MICROINVERTER_LIFETIME_ENERGY_ENABLED = False
DEFAULT_MICROINVERTER_POWER_ENABLED = False
DEFAULT_PRICING_EDITS_ENABLED = True

DIRECTIONAL_BATTERY_ENERGY_FIELDS = {
    "battery_energy_from_grid": "grid_battery",
    "battery_energy_from_solar": "solar_battery",
    "battery_energy_to_home": "battery_home",
    "battery_energy_to_grid": "battery_grid",
}

ISSUE_NETWORK_UNREACHABLE = "cloud_unreachable"
ISSUE_DNS_RESOLUTION = "cloud_dns_resolution"
ISSUE_CLOUD_ERRORS = "cloud_service_unavailable"
ISSUE_EVSE_STATUS_UNAVAILABLE = "evse_status_unavailable"
ISSUE_RATE_LIMITED = "rate_limited"
ISSUE_REAUTH_REQUIRED = "reauth_required"
ISSUE_AUTH_BLOCKED = "auth_blocked"
ISSUE_HEMS_AUTH_DEGRADED = "hems_auth_degraded"
ISSUE_TOO_MANY_ACTIVE_SESSIONS = "too_many_active_sessions"
ISSUE_SCHEDULER_UNAVAILABLE = "scheduler_unavailable"
ISSUE_SESSION_HISTORY_UNAVAILABLE = "session_history_unavailable"
ISSUE_SITE_ENERGY_UNAVAILABLE = "site_energy_unavailable"
ISSUE_AUTH_SETTINGS_UNAVAILABLE = "auth_settings_unavailable"
ISSUE_BATTERY_PROFILE_PENDING = "battery_profile_pending"

BASE_URL = "https://enlighten.enphaseenergy.com"
ACTIVATION_REFERENCE_DATA_URL = (
    "https://api.enphaseenergy.com/api/v4/details/reference_data"
)
HEMS_API_BASE_URL = "https://hems-integration.enphaseenergy.com/api/v1/hems/"
GS_BASE_URL = "https://gs.enphaseenergy.com"
ENTREZ_URL = "https://entrez.enphaseenergy.com"
SELF_TOKEN_URL = f"{BASE_URL}/users/self/token"
LOGIN_URL = f"{BASE_URL}/login/login.json"
LOGIN_FORM_URL = f"{BASE_URL}/login/login"
MFA_VALIDATE_URL = f"{BASE_URL}/app-api/validate_login_otp"
MFA_RESEND_URL = f"{BASE_URL}/app-api/generate_mfa_login_otp"
SITE_SEARCH_URL = f"{BASE_URL}/app-api/search_sites.json?searchText=&favourite=false"
DEFAULT_AUTH_TIMEOUT = 15
AUTH_REFRESH_REJECTED_COOLDOWN_S = 300.0
AUTH_REFRESH_MANUAL_RETRY_COOLDOWN_S = 60.0
# Reuse a just-successful stored-credential refresh globally so stale global
# endpoint 401s can settle without another password login.
AUTH_REFRESH_SUCCESS_REUSE_WINDOW_S = 30.0
HEMS_AUTH_BACKOFF_STEPS_S = (900.0, 3600.0, 21600.0)
HEMS_AUTH_MANUAL_CLEAR_COOLDOWN_S = 60.0
AUTH_REFRESH_REJECTED_SUSPEND_THRESHOLD = 3
AUTH_REFRESH_SUSPENDED_COOLDOWN_S = 86400.0
AUTH_BLOCKED_COOLDOWN_S = 86400.0
EVSE_FEATURE_FLAGS_CACHE_TTL = 1800.0
EVSE_FEATURE_FLAGS_FAILURE_BACKOFF_S = 60.0
DEFAULT_API_TIMEOUT = 15
MIN_API_TIMEOUT = 5
MAX_API_TIMEOUT = 120
DEFAULT_SESSION_HISTORY_INTERVAL_MIN = 10
MIN_SESSION_HISTORY_INTERVAL_MIN = 1
MAX_SESSION_HISTORY_INTERVAL_MIN = 1440
DEFAULT_NOMINAL_VOLTAGE = 230
BATTERY_PROFILE_PENDING_TIMEOUT_S = 600.0
HEMS_SUPPORT_PREFLIGHT_CACHE_TTL = 15.0
HEATPUMP_RUNTIME_DIAGNOSTICS_CACHE_TTL = 60.0
HEATPUMP_RUNTIME_STATE_CACHE_TTL = 60.0
HEATPUMP_RUNTIME_STATE_FAILURE_BACKOFF_S = 900.0
HEATPUMP_RUNTIME_STATE_STALE_AFTER_S = 90.0
HEATPUMP_DAILY_CONSUMPTION_CACHE_TTL = 300.0
HEATPUMP_DAILY_CONSUMPTION_FAILURE_BACKOFF_S = 900.0
HEATPUMP_DAILY_CONSUMPTION_STALE_AFTER_S = 900.0
SITE_ENERGY_DEFAULT_INTERVAL_MIN = 5.0
DAILY_ENERGY_BUCKET_MINUTES = 24 * 60
CLOUD_TELEMETRY_STALE_AFTER_S = 1800.0
HEATPUMP_POWER_STALE_AFTER_S = CLOUD_TELEMETRY_STALE_AFTER_S
CURRENT_POWER_CACHE_TTL_S = 300.0
CURRENT_POWER_STALE_AFTER_S = CLOUD_TELEMETRY_STALE_AFTER_S
PRODUCTION_POWER_STALE_AFTER_S = CLOUD_TELEMETRY_STALE_AFTER_S
# The cloud can repeat a residual 2 W dusk interval overnight (#988).
PRODUCTION_POWER_IDLE_MAX_W = 2.0
BATTERY_PROFILE_LABELS = {
    "self-consumption": "Self-Consumption",
    "cost_savings": "Savings",
    "ai_optimisation": "AI Optimisation",
    "backup_only": "Full Backup",
}
BATTERY_PROFILE_DEFAULT_RESERVE = {
    "self-consumption": 20,
    "cost_savings": 20,
    "ai_optimisation": 10,
    "backup_only": 100,
}
SAVINGS_OPERATION_MODE_SUBTYPE = "prioritize-energy"
GREEN_BATTERY_SETTING = "USE_BATTERY_FOR_SELF_CONSUMPTION"
AUTH_APP_SETTING = "sessionAuthentication"
AUTH_RFID_SETTING = "rfidSessionAuthentication"
DEFAULT_CHARGE_LEVEL_SETTING = "DefaultChargeLevel"
PHASE_SWITCH_CONFIG_SETTING = "phase_switch_config"
EVSE_GREEN_BATTERY_PAYLOAD_FIELDS = (
    "green_battery_supported",
    "green_battery_enabled",
)
EVSE_AUTH_SETTINGS_PAYLOAD_FIELDS = (
    "app_auth_supported",
    "app_auth_enabled",
    "rfid_auth_supported",
    "rfid_auth_enabled",
    "auth_required",
)
EVSE_DEFAULT_LEVEL_PAYLOAD_FIELDS = (
    "default_charge_level_supported",
    "default_charge_level_supported_source",
    "default_charge_level",
)
EVSE_CHARGER_SETTINGS_PAYLOAD_FIELDS = (
    *EVSE_GREEN_BATTERY_PAYLOAD_FIELDS,
    *EVSE_AUTH_SETTINGS_PAYLOAD_FIELDS,
    PHASE_SWITCH_CONFIG_SETTING,
    *EVSE_DEFAULT_LEVEL_PAYLOAD_FIELDS,
)
EVSE_CHARGE_MODE_FALLBACK_SOURCES = (
    None,
    "schedule_type_fallback",
    "battery_profile_fallback",
)
EVSE_AUTOMATIC_CURRENT_MODES = frozenset({"GREEN_CHARGING", "SMART_CHARGING"})
SAFE_LIMIT_AMPS = 8
STORM_GUARD_CACHE_TTL = 300.0
STORM_ALERT_CACHE_TTL = 300.0
STORM_GUARD_PENDING_HOLD_S = 90.0
GRID_CONTROL_CHECK_CACHE_TTL = 60.0
GRID_MODE_STATUS_CACHE_TTL = 300.0
GRID_OUTAGE_CONTEXT_CACHE_TTL = 300.0
# Keep the last confirmed grid-control state valid across the initial
# endpoint-family cooldown window after a transient failure. This avoids
# spurious ready/unknown flapping while the retry is intentionally deferred.
GRID_CONTROL_CHECK_STALE_AFTER_S = 360.0
GRID_MODE_STATUS_STALE_AFTER_S = 360.0
GRID_OUTAGE_CONTEXT_STALE_AFTER_S = 360.0
DRY_CONTACT_SETTINGS_CACHE_TTL = 300.0
DRY_CONTACT_SETTINGS_FAILURE_CACHE_TTL = 15.0
DRY_CONTACT_SETTINGS_STALE_AFTER_S = 900.0
BATTERY_SITE_SETTINGS_CACHE_TTL = 300.0
BATTERY_SETTINGS_CACHE_TTL = 300.0
BATTERY_SCHEDULES_CACHE_TTL = 900.0
GRID_OUTAGE_FALLBACK_TTL = 60.0
BATTERY_BACKUP_HISTORY_CACHE_TTL = 300.0
BATTERY_BACKUP_HISTORY_FAILURE_CACHE_TTL = 60.0
BATTERY_PROFILE_WRITE_DEBOUNCE_S = 2.0
BATTERY_SETTINGS_WRITE_DEBOUNCE_S = 2.0
BATTERY_MIN_SOC_FALLBACK = 5
FAST_TOGGLE_POLL_HOLD_S = 60
STORM_ALERT_INACTIVE_STATUSES = frozenset(
    {
        "opted-out",
        "inactive",
        "expired",
        "cleared",
        "ended",
        "resolved",
    }
)
