"""Immutable cache and cooldown policy definitions for cloud endpoint families."""

from __future__ import annotations

from dataclasses import dataclass

from .const import (
    BATTERY_SCHEDULES_CACHE_TTL,
    CURRENT_POWER_CACHE_TTL_S,
    PRODUCTION_POWER_STALE_AFTER_S,
    GRID_CONTROL_CHECK_STALE_AFTER_S,
    GRID_MODE_STATUS_CACHE_TTL,
    GRID_MODE_STATUS_STALE_AFTER_S,
    GRID_OUTAGE_CONTEXT_CACHE_TTL,
    GRID_OUTAGE_CONTEXT_STALE_AFTER_S,
)
from .tariff import TARIFF_SUCCESS_TTL_S


@dataclass(frozen=True, slots=True)
class EndpointFamilyPolicy:
    """Coordinator policy for read-only Enlighten endpoint families."""

    success_ttl_s: float | None = None
    stale_after_s: float | None = None
    failure_backoff_schedule_s: tuple[float, ...] = ()
    max_backoff_s: float | None = None
    optional: bool = False
    suppress_after_failures: int | None = None
    support_state_on_success: bool = False
    preserve_failure_cooldown: bool = False
    retry_first_disconnect_early: bool = False
    service_group: str | None = None
    success_jitter_s: float = 0.0
    shared_rate_limit: bool = False

    def failure_delay(self, consecutive_failures: int) -> float:
        """Return the capped delay for a nonempty retry schedule before jitter."""
        index = min(
            max(consecutive_failures - 1, 0),
            len(self.failure_backoff_schedule_s) - 1,
        )
        delay = float(self.failure_backoff_schedule_s[index])
        if self.max_backoff_s is not None:
            delay = min(delay, float(self.max_backoff_s))
        return delay


EVSE_SCHEDULE_READ_POLICY = EndpointFamilyPolicy(
    failure_backoff_schedule_s=(300.0, 600.0, 1200.0, 1800.0),
)


def build_endpoint_family_policies() -> dict[str, EndpointFamilyPolicy]:
    """Return cooldown/cache policies for read-only endpoint families."""

    grid_profile_policy = EndpointFamilyPolicy(
        service_group="activation",
        success_ttl_s=300.0,
        stale_after_s=3600.0,
        failure_backoff_schedule_s=(3600.0, 21600.0, 86400.0),
        max_backoff_s=86400.0,
        optional=True,
        suppress_after_failures=3,
        support_state_on_success=True,
        preserve_failure_cooldown=True,
    )
    return {
        "core_realtime": EndpointFamilyPolicy(
            failure_backoff_schedule_s=(60.0, 120.0, 300.0, 600.0),
            max_backoff_s=600.0,
        ),
        "current_power": EndpointFamilyPolicy(
            retry_first_disconnect_early=True,
            success_ttl_s=CURRENT_POWER_CACHE_TTL_S,
            stale_after_s=PRODUCTION_POWER_STALE_AFTER_S,
            failure_backoff_schedule_s=(300.0, 900.0, 1800.0, 3600.0),
            max_backoff_s=3600.0,
            optional=True,
            suppress_after_failures=3,
            support_state_on_success=True,
        ),
        "battery_status": EndpointFamilyPolicy(
            shared_rate_limit=True,
            service_group="battery",
            retry_first_disconnect_early=True,
            success_ttl_s=300.0,
            stale_after_s=1800.0,
            failure_backoff_schedule_s=(300.0, 900.0, 1800.0, 3600.0),
            max_backoff_s=3600.0,
            support_state_on_success=True,
        ),
        "system_events": EndpointFamilyPolicy(
            shared_rate_limit=True,
            service_group="system",
            success_ttl_s=900.0,
            success_jitter_s=90.0,
            stale_after_s=21600.0,
            failure_backoff_schedule_s=(300.0, 900.0, 1800.0, 3600.0),
            max_backoff_s=3600.0,
            optional=True,
            suppress_after_failures=3,
            support_state_on_success=True,
        ),
        "system_event_history": EndpointFamilyPolicy(
            service_group="system",
            success_ttl_s=900.0,
            stale_after_s=86400.0,
            failure_backoff_schedule_s=(900.0, 1800.0, 3600.0, 7200.0),
            max_backoff_s=7200.0,
            optional=True,
            suppress_after_failures=3,
            support_state_on_success=True,
        ),
        "vpp_enrollment": EndpointFamilyPolicy(
            service_group="vpp",
            success_ttl_s=21600.0,
            stale_after_s=604800.0,
            failure_backoff_schedule_s=(900.0, 1800.0, 3600.0, 7200.0),
            max_backoff_s=7200.0,
            optional=True,
            suppress_after_failures=3,
            support_state_on_success=True,
        ),
        "vpp_events": EndpointFamilyPolicy(
            service_group="vpp",
            success_ttl_s=300.0,
            stale_after_s=3600.0,
            failure_backoff_schedule_s=(300.0, 900.0, 1800.0, 3600.0),
            max_backoff_s=3600.0,
            optional=True,
            suppress_after_failures=3,
            support_state_on_success=True,
        ),
        "grid_control_check": EndpointFamilyPolicy(
            service_group="grid",
            success_ttl_s=300.0,
            stale_after_s=GRID_CONTROL_CHECK_STALE_AFTER_S,
            failure_backoff_schedule_s=(300.0, 900.0, 1800.0, 3600.0),
            max_backoff_s=3600.0,
            optional=True,
            suppress_after_failures=3,
            support_state_on_success=True,
        ),
        "grid_mode_status": EndpointFamilyPolicy(
            service_group="grid",
            success_ttl_s=GRID_MODE_STATUS_CACHE_TTL,
            stale_after_s=GRID_MODE_STATUS_STALE_AFTER_S,
            failure_backoff_schedule_s=(300.0, 900.0, 1800.0, 3600.0),
            max_backoff_s=3600.0,
            optional=True,
            suppress_after_failures=3,
            support_state_on_success=True,
        ),
        "grid_outage_context": EndpointFamilyPolicy(
            shared_rate_limit=True,
            service_group="grid",
            success_ttl_s=GRID_OUTAGE_CONTEXT_CACHE_TTL,
            stale_after_s=GRID_OUTAGE_CONTEXT_STALE_AFTER_S,
            failure_backoff_schedule_s=(300.0, 900.0, 1800.0, 3600.0),
            max_backoff_s=3600.0,
            optional=True,
            suppress_after_failures=3,
            support_state_on_success=True,
        ),
        "activation_grid_profile": grid_profile_policy,
        "activation_grid_profile_record": grid_profile_policy,
        "activation_grid_profile_catalog": grid_profile_policy,
        "dry_contact_settings": EndpointFamilyPolicy(
            success_ttl_s=300.0,
            stale_after_s=900.0,
            failure_backoff_schedule_s=(300.0, 900.0, 1800.0, 3600.0),
            max_backoff_s=3600.0,
            optional=True,
            suppress_after_failures=3,
            support_state_on_success=True,
        ),
        "battery_backup_history": EndpointFamilyPolicy(
            service_group="battery",
            success_ttl_s=300.0,
            failure_backoff_schedule_s=(300.0, 900.0, 1800.0, 3600.0),
            max_backoff_s=3600.0,
            support_state_on_success=True,
        ),
        "battery_settings": EndpointFamilyPolicy(
            shared_rate_limit=True,
            service_group="battery",
            retry_first_disconnect_early=True,
            success_ttl_s=300.0,
            failure_backoff_schedule_s=(300.0, 900.0, 1800.0, 3600.0),
            max_backoff_s=3600.0,
            support_state_on_success=True,
        ),
        "battery_site_settings": EndpointFamilyPolicy(
            service_group="battery",
            retry_first_disconnect_early=True,
            success_ttl_s=300.0,
            failure_backoff_schedule_s=(300.0, 900.0, 1800.0, 3600.0),
            max_backoff_s=3600.0,
            support_state_on_success=True,
        ),
        "battery_schedules": EndpointFamilyPolicy(
            shared_rate_limit=True,
            service_group="battery",
            retry_first_disconnect_early=True,
            success_ttl_s=BATTERY_SCHEDULES_CACHE_TTL,
            success_jitter_s=90.0,
            failure_backoff_schedule_s=(300.0, 900.0, 1800.0, 3600.0),
            max_backoff_s=3600.0,
            support_state_on_success=True,
        ),
        "storm_guard": EndpointFamilyPolicy(
            shared_rate_limit=True,
            service_group="storm",
            success_ttl_s=300.0,
            failure_backoff_schedule_s=(300.0, 900.0, 1800.0, 3600.0),
            max_backoff_s=3600.0,
            support_state_on_success=True,
        ),
        "mqtt_signed_url": EndpointFamilyPolicy(
            failure_backoff_schedule_s=(60.0, 300.0, 900.0),
            max_backoff_s=900.0,
            optional=True,
        ),
        "storm_alert": EndpointFamilyPolicy(
            shared_rate_limit=True,
            service_group="storm",
            success_ttl_s=300.0,
            failure_backoff_schedule_s=(300.0, 900.0, 1800.0, 3600.0),
            max_backoff_s=3600.0,
            support_state_on_success=True,
        ),
        "tariff": EndpointFamilyPolicy(
            service_group="tariff",
            retry_first_disconnect_early=True,
            success_ttl_s=TARIFF_SUCCESS_TTL_S,
            stale_after_s=86400.0,
            failure_backoff_schedule_s=(60.0, 60.0, 60.0, 60.0),
            max_backoff_s=60.0,
            optional=True,
            suppress_after_failures=3,
            support_state_on_success=True,
        ),
        "tariff_dated_rates": EndpointFamilyPolicy(
            service_group="tariff",
            retry_first_disconnect_early=True,
            success_ttl_s=300.0,
            stale_after_s=86400.0,
            failure_backoff_schedule_s=(3600.0, 21600.0, 86400.0),
            max_backoff_s=86400.0,
            optional=True,
            suppress_after_failures=3,
            support_state_on_success=True,
        ),
        "site_today": EndpointFamilyPolicy(
            service_group="inventory_topology",
            retry_first_disconnect_early=True,
            failure_backoff_schedule_s=(300.0, 600.0, 900.0),
            optional=True,
            preserve_failure_cooldown=True,
        ),
        "inventory_topology": EndpointFamilyPolicy(
            retry_first_disconnect_early=True,
            # The inventory runtime owns the ten-minute cache for gateway reports.
            success_ttl_s=None,
            failure_backoff_schedule_s=(1800.0, 3600.0, 7200.0, 21600.0),
            max_backoff_s=21600.0,
            optional=True,
            suppress_after_failures=3,
            support_state_on_success=True,
        ),
        "hems_inventory": EndpointFamilyPolicy(
            success_ttl_s=None,
            stale_after_s=900.0,
            failure_backoff_schedule_s=(300.0, 900.0, 1800.0, 3600.0),
            max_backoff_s=3600.0,
            optional=True,
            suppress_after_failures=3,
            support_state_on_success=True,
        ),
        "inverter_inventory": EndpointFamilyPolicy(
            service_group="inverter",
            retry_first_disconnect_early=True,
            success_ttl_s=21600.0,
            failure_backoff_schedule_s=(1800.0, 3600.0, 7200.0, 21600.0),
            max_backoff_s=21600.0,
            optional=True,
            suppress_after_failures=3,
            support_state_on_success=True,
        ),
        "inverter_status": EndpointFamilyPolicy(
            service_group="inverter",
            retry_first_disconnect_early=True,
            success_ttl_s=300.0,
            stale_after_s=1800.0,
            failure_backoff_schedule_s=(300.0, 900.0, 1800.0, 3600.0),
            max_backoff_s=3600.0,
            optional=True,
            suppress_after_failures=3,
            support_state_on_success=True,
        ),
        "inverter_production": EndpointFamilyPolicy(
            service_group="inverter",
            retry_first_disconnect_early=True,
            success_ttl_s=600.0,
            stale_after_s=1800.0,
            failure_backoff_schedule_s=(300.0, 900.0, 1800.0, 3600.0),
            max_backoff_s=3600.0,
            optional=True,
            suppress_after_failures=3,
            support_state_on_success=True,
        ),
        "inverter_dashboard_inventory": EndpointFamilyPolicy(
            service_group="inverter",
            retry_first_disconnect_early=True,
            success_ttl_s=21600.0,
            stale_after_s=86400.0,
            failure_backoff_schedule_s=(1800.0, 3600.0, 7200.0, 21600.0),
            max_backoff_s=21600.0,
            optional=True,
            suppress_after_failures=3,
            support_state_on_success=True,
        ),
        "inverter_parameter_catalog": EndpointFamilyPolicy(
            service_group="inverter",
            retry_first_disconnect_early=True,
            success_ttl_s=21600.0,
            stale_after_s=86400.0,
            failure_backoff_schedule_s=(1800.0, 3600.0, 7200.0, 21600.0),
            max_backoff_s=21600.0,
            optional=True,
            suppress_after_failures=3,
            support_state_on_success=True,
        ),
        "inverter_parameter_telemetry": EndpointFamilyPolicy(
            service_group="inverter",
            retry_first_disconnect_early=True,
            success_ttl_s=900.0,
            stale_after_s=1800.0,
            failure_backoff_schedule_s=(3600.0, 7200.0, 14400.0, 21600.0),
            max_backoff_s=21600.0,
            optional=True,
            suppress_after_failures=3,
            support_state_on_success=True,
        ),
    }
