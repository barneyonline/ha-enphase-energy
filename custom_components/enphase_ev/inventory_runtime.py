"""Maintain Enphase inventory topology and diagnostics payload caches."""

from __future__ import annotations

import asyncio
import inspect
import logging
import math
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal, TypeVar, cast
from zoneinfo import ZoneInfo

from homeassistant.core import callback
from homeassistant.util import dt as dt_util

from .array_capacity import async_refresh_array_capacity
from .api import OptionalEndpointUnavailable, runtime_read_scope
from .cloud_retry import retry_after_delay, transient_read_error
from .const import DEFAULT_FAST_POLL_INTERVAL, DOMAIN
from .device_types import (
    member_is_retired as device_member_is_retired,
    normalize_type_key,
    sanitize_member,
    type_display_label,
)
from .log_redaction import redact_site_id, redact_text
from .inventory_payload_helpers import hems_devices_groups
from .inverter_inventory import async_fetch_inverter_pages
from .inverter_power import InverterPower, inverter_power
from .inverter_telemetry_cooldown import (
    async_clear_inverter_telemetry_cooldown,
    async_restore_inverter_telemetry_cooldown,
    async_save_inverter_telemetry_cooldown,
)
from .payload_debug import debug_field_keys, debug_render_summary, debug_sorted_keys
from .parsing_helpers import heatpump_worst_status_text
from .parsing_helpers import (
    ENVOY_SERIAL_KEYS,
    coerce_optional_bool,
    coerce_optional_text,
    envoy_serial_claims,
    heatpump_member_device_type,
    heatpump_status_text,
    parse_inverter_last_report,
    type_member_text,
)
from .runtime_helpers import (
    coerce_int,
    coerce_optional_int,
    copy_diagnostics_value,
    normalize_iso_date,
    redact_battery_payload,
    resolve_inverter_start_date,
    resolve_site_local_current_date,
    resolve_site_timezone_name,
)
from .runtime_health import RuntimeAuthServices, RuntimeHealthServices
from .scalar_helpers import coerce_binary_bool
from .serial_discovery import battery_storage_discovery
from .state_models import (
    InventoryState,
    StateBackedAttribute,
    install_state_descriptors,
)
from .system_dashboard_helpers import (
    _format_inverter_model_summary,
    build_system_dashboard_summaries,
    system_dashboard_battery_detail_subset,
    system_dashboard_detail_records,
    system_dashboard_meter_kind,
    system_dashboard_type_key,
)

if TYPE_CHECKING:  # pragma: no cover
    from .api import EnphaseEVClient
    from .coordinator import EnphaseCoordinator

_LOGGER = logging.getLogger(__name__)
_CallbackT = TypeVar("_CallbackT", bound=Callable[..., object])


def _typed_callback(func: _CallbackT) -> _CallbackT:
    """Apply Home Assistant's callback marker without losing the callable type."""

    return cast(_CallbackT, callback(func))


DEVICES_INVENTORY_CACHE_TTL = 600.0
GATEWAY_PHASE_MAP_CACHE_TTL = 21600.0
GATEWAY_PHASE_MAP_FAILURE_BACKOFF_S = 3600.0
HEMS_INVENTORY_ENDPOINT_FAMILY = "hems_inventory"
HEMS_DEVICES_STALE_AFTER_S = 90.0
HEMS_DEVICES_CACHE_TTL = 60.0
# System-dashboard detail calls are fan-out requests against the same cloud service.
SYSTEM_DASHBOARD_DETAIL_CONCURRENCY = 3
SYSTEM_DASHBOARD_DIAGNOSTIC_TYPES: tuple[str, ...] = (
    "envoys",
    "meters",
    "enpowers",
    "encharges",
    "modems",
    "inverters",
)
INVERTER_PARAMETER_ALIASES: dict[str, str] = {
    "power": "power",
    "ac_power": "power",
    "ac_voltage": "ac_voltage",
    "voltage": "ac_voltage",
    "acv": "ac_voltage",
    "dc_voltage": "dc_voltage",
    "dcv": "dc_voltage",
    "ac_current": "ac_current",
    "current": "ac_current",
    "dc_current": "dc_current",
    "dca": "dc_current",
    "ac_frequency": "ac_frequency",
    "frequency": "ac_frequency",
    "achz": "ac_frequency",
    "temperature": "temperature",
    "tmpi": "temperature",
    "signal_strength": "signal_strength",
    "rssi": "signal_strength",
    "firmware": "firmware",
    "sw_version": "firmware",
}
INVERTER_PARAMETER_REQUEST_TIMEOUT_S = 15.0
INVERTER_PARAMETER_REQUEST_GAP_S = 1.0
INVERTER_DIAGNOSTIC_INTERVAL_S = 3600.0
INVERTER_DIAGNOSTIC_STALE_AFTER_S = 7200.0
INVERTER_PARAMETER_BATCH_CONCURRENCY = 2
INVERTER_PARAMETER_MIN_PAGE_SIZE = 50
INVERTER_PARAMETER_MAX_PAGE_SIZE = 500
INVERTER_PARAMETER_MAX_PAGES = (
    INVERTER_PARAMETER_MAX_PAGE_SIZE // INVERTER_PARAMETER_MIN_PAGE_SIZE
)


@dataclass(frozen=True)
class CoordinatorTopologySnapshot:
    charger_serials: tuple[str, ...]
    battery_serials: frozenset[str]
    inverter_serials: tuple[str, ...]
    active_type_keys: tuple[str, ...]
    gateway_iq_router_keys: tuple[str, ...]
    devices_inventory_ready: bool = False
    hems_inventory_ready: bool = False
    inverter_telemetry_serials: tuple[str, ...] = ()
    # Registry cleanup requires a complete live roster.
    confirmed_battery_serials: frozenset[str] | None = None
    discoverable_battery_serials: frozenset[str] = frozenset()
    inverter_inventory_ready: bool = False
    gateway_router_inventory_ready: bool = False
    charger_inventory_ready: bool = False

    @property
    def inventory_ready(self) -> bool:
        return self.devices_inventory_ready or self.hems_inventory_ready


@dataclass(frozen=True)
class InverterParameterFetchResult:
    """Per-parameter readings plus the serials they can update authoritatively."""

    readings: dict[str, tuple[object, object | None]]
    authoritative_serials: frozenset[str]
    error: Exception | None = None


class InventoryRuntime:
    """Inventory, topology, and system-dashboard runtime helpers."""

    _debug_summary_log_cache: dict[str, object]
    _topology_snapshot_cache: CoordinatorTopologySnapshot
    _topology_listeners: list[Callable[[], object]]
    _topology_refresh_suppressed: int
    _topology_refresh_pending: bool
    _gateway_inventory_summary_cache: dict[str, object]
    _gateway_inventory_summary_source: object
    _microinverter_inventory_summary_cache: dict[str, object]
    _microinverter_inventory_summary_source: object
    _heatpump_inventory_summary_cache: dict[str, object]
    _heatpump_inventory_summary_source: object
    _heatpump_type_summaries_cache: dict[str, dict[str, object]]
    _heatpump_type_summaries_source: object
    _gateway_iq_energy_router_records_cache: list[dict[str, object]]
    _gateway_iq_energy_router_records_source: object
    _gateway_iq_energy_router_records_by_key_cache: dict[str, dict[str, object]]
    _gateway_phase_map: dict[str, dict[str, object]]
    _gateway_phase_map_cache_until: float | None
    _gateway_phase_map_failure_backoff_until: float | None
    _devices_inventory_cache_until: float | None
    _devices_inventory_ready: bool
    _hems_inventory_ready: bool
    _hems_devices_cache_until: float | None
    _hems_devices_using_stale: bool
    _system_dashboard_cache_until: float | None
    _system_dashboard_type_summaries: dict[str, dict[str, object]]
    _system_dashboard_hierarchy_summary: dict[str, object]
    _system_dashboard_devices_tree_raw: dict[str, object] | None
    _system_dashboard_devices_details_raw: dict[str, dict[str, object]]
    _inverter_model_counts: dict[str, int]
    _inverter_summary_counts: dict[str, int]

    def __init__(
        self, coordinator: EnphaseCoordinator, *, state: InventoryState | None = None
    ) -> None:
        self.coordinator = coordinator
        self.health = RuntimeHealthServices(coordinator)
        self.auth = RuntimeAuthServices(coordinator)
        self._devices_inventory_lock = asyncio.Lock()
        self._hems_devices_lock = asyncio.Lock()
        self._inverters_lock = asyncio.Lock()
        self._gateway_today_waiting_for_hems = False
        self._gateway_today_eligible = False
        self.site_today_retry_deferred = False
        self._hems_devices_auth_backoff_until: float | None = None
        self._inverter_parameter_last_request_mono: float | None = None
        self._inverter_diagnostic_attempts: dict[str, float] = {}
        self._expired_inverter_power: dict[str, datetime] = {}
        self._inverter_array_source: object = None
        self._inverter_array_names: dict[str, str] = {}
        self._inverter_array_members: Mapping[str, tuple[str, ...]] = MappingProxyType(
            {}
        )
        self._unverified_gateway_serials: frozenset[str] = frozenset()
        self._gateway_inventory_empty = False
        self._gateway_inventory_observed = False
        self._gateway_inventory_verified_until: float | None = None
        self._gateway_inventory_restored = False
        self._dashboard_inventory_observed = False
        self._dashboard_router_groups: list[dict[str, object]] = []
        self._explicit_empty_evse_inventory = False
        self._gateway_router_inventory_source: tuple[object, object, bool] | None = None
        self._gateway_router_inventory_confirmed = False
        self._ambiguous_gateway_preferences: set[str] = set()
        self._ambiguous_phase_map_serials: set[str] = set()
        self.discovery_state = coordinator.discovery_state
        self.refresh_state = coordinator.refresh_state
        self.inventory_state = (
            state if state is not None else coordinator.inventory_state
        )
        self.heatpump_state = coordinator.heatpump_state
        self._update_shared_state(
            _gateway_phase_map={},
            _gateway_phase_map_cache_until=None,
            _gateway_phase_map_failure_backoff_until=None,
        )

    def _set_shared_state_attr(self, name: str, value: object) -> None:
        object.__setattr__(self, name, value)
        # Production descriptors already address the injected shared state.
        # Keep the legacy non-descriptor fallback for older runtime adapters.
        if not isinstance(getattr(type(self), name, None), StateBackedAttribute):
            setattr(self.coordinator, name, value)

    def _update_shared_state(self, **values: object) -> None:
        for name, value in values.items():
            self._set_shared_state_attr(name, value)

    def _coordinator_backed_attr(self, name: str, default: object = None) -> object:
        if name in self.__dict__:
            return self.__dict__[name]
        try:
            return getattr(self, name)
        except AttributeError:
            return getattr(self.coordinator, name, default)

    @property
    def client(self) -> EnphaseEVClient:
        return self.coordinator.client

    @property
    def site_id(self) -> str:
        return str(self.coordinator.site_id)

    @property
    def include_inverters(self) -> bool:
        return bool(self.coordinator.include_inverters)

    def iter_serials(self) -> list[str]:
        return list(self.coordinator.iter_serials())

    def iter_battery_serials(self) -> list[str]:
        return list(self.coordinator.iter_battery_serials())

    def iter_type_keys(self) -> list[str]:
        return list(self.coordinator.inventory_view.iter_type_keys())

    def gateway_iq_energy_router_records(self) -> list[dict[str, object]]:
        return self.coordinator.inventory_view.gateway_iq_energy_router_records()

    def type_bucket(self, type_key: object) -> dict[str, object] | None:
        return self.coordinator.inventory_view.type_bucket(type_key)

    @staticmethod
    def _normalize_gateway_phase_map(
        payload: object,
        *,
        ambiguous_preferences: set[str] | None = None,
        ambiguous_serials: set[str] | None = None,
    ) -> dict[str, dict[str, object]]:
        """Normalize the dynamic gateway-keyed phase-map response."""

        if not isinstance(payload, dict):
            return {}
        preference_aliases = {
            "isDefaultGateway": "is_default_gateway",
            "isPrimaryGateway": "is_primary_gateway",
        }
        field_aliases = {
            "connectedLoadControl": "connected_load_control",
            "hasGenerator": "has_generator",
            "hasIqBattery": "has_iq_battery",
            "hasAcb": "has_acb",
            "isSplitPhase": "is_split_phase",
            "isProductionOnly": "is_production_only",
            "isConsumptionOnly": "is_consumption_only",
            "showSmartMeterConsumption": "show_smart_meter_consumption",
            "hasEnpower": "has_enpower",
            "hasEncharge": "has_encharge",
            "showStorage": "show_storage",
            "isEnsemble": "is_ensemble",
            **preference_aliases,
            "any": "any_phase",
            "all": "all_phases",
        }
        normalized: dict[str, dict[str, object]] = {}
        duplicate_serials: set[str] = set()
        control_flags = {"isEnsemble", *preference_aliases}
        for raw_serial, raw_details in payload.items():
            serial = coerce_optional_text(raw_serial)
            if serial is None or not isinstance(raw_details, dict):
                continue
            if serial in normalized:
                duplicate_serials.add(serial)
                if ambiguous_preferences is not None:
                    ambiguous_preferences.update(
                        target
                        for source, target in preference_aliases.items()
                        if normalized[serial].get(target) is True
                        or coerce_binary_bool(raw_details.get(source)) is True
                    )
                continue
            details: dict[str, object] = {}
            for source_key, target_key in field_aliases.items():
                raw_value = raw_details.get(source_key)
                value = (
                    coerce_binary_bool(raw_value)
                    if source_key in control_flags
                    else coerce_optional_bool(raw_value)
                )
                if value is not None:
                    details[target_key] = value
            total_phase = coerce_int(raw_details.get("totalPhase"), default=0)
            if total_phase > 0:
                details["total_phase"] = total_phase
            gateway_status = coerce_optional_text(raw_details.get("gatewayStatus"))
            if gateway_status is not None:
                details["gateway_status"] = gateway_status
            phases_raw = raw_details.get("phases")
            if isinstance(phases_raw, dict):
                phases: dict[str, bool] = {}
                for raw_phase, raw_enabled in phases_raw.items():
                    phase = coerce_optional_text(raw_phase)
                    enabled = coerce_optional_bool(raw_enabled)
                    if phase is not None and enabled is not None:
                        phases[phase] = enabled
                if phases:
                    details["phases"] = phases
            normalized[serial] = details
        for serial in duplicate_serials:
            del normalized[serial]
        if ambiguous_serials is not None:
            ambiguous_serials.update(duplicate_serials)
        return normalized

    def gateway_phase_map(self) -> dict[str, dict[str, object]]:
        """Return a defensive copy of normalized gateway topology metadata."""

        raw = getattr(self, "_gateway_phase_map", None)
        if not isinstance(raw, dict):
            return {}
        copied: dict[str, dict[str, object]] = {}
        for serial, details in raw.items():
            if not isinstance(details, dict):
                continue
            item = dict(details)
            phases = item.get("phases")
            if isinstance(phases, dict):
                item["phases"] = dict(phases)
            copied[str(serial)] = item
        return copied

    def gateway_phase_map_for_serial(self, serial: object) -> dict[str, object] | None:
        """Return phase-map metadata for one gateway serial."""

        serial_text = coerce_optional_text(serial)
        if serial_text is None:
            return None
        details = self.gateway_phase_map().get(serial_text)
        return dict(details) if isinstance(details, dict) else None

    def gateway_phase_map_preferred_serial(self) -> str | None:
        """Return the primary/default gateway serial advertised by the phase map."""

        phase_map = self.gateway_phase_map()
        for flag in ("is_primary_gateway", "is_default_gateway"):
            for serial, details in phase_map.items():
                if details.get(flag) is True:
                    return serial
        if len(phase_map) == 1:
            return next(iter(phase_map))
        return None

    @property
    def unverified_gateway_serials(self) -> frozenset[str]:
        """Return retired or conflicting serials even if old display data is retained."""
        return self._unverified_gateway_serials.union(self._ambiguous_phase_map_serials)

    @property
    def gateway_inventory_empty(self) -> bool:
        """Return whether the last explicit Envoy bucket listed no active devices."""
        return self._gateway_inventory_empty

    @property
    def gateway_inventory_ready(self) -> bool:
        """Distinguish missing Gateway data from an authoritative Envoy bucket."""
        return self._gateway_inventory_observed or (
            not self._dashboard_inventory_observed
            and not self._gateway_inventory_restored
            and self.coordinator.device_inventory_ready
        )

    @property
    def gateway_inventory_expired(self) -> bool:
        """Return whether the last explicit Gateway inventory passed its TTL."""
        deadline = self._gateway_inventory_verified_until
        return deadline is not None and time.monotonic() >= deadline

    @property
    def gateway_phase_map_expired(self) -> bool:
        """Return whether the cached phase map passed its TTL."""
        deadline = self._gateway_phase_map_cache_until
        return deadline is not None and time.monotonic() >= deadline

    def gateway_phase_map_explicit_preference(self) -> tuple[str | None, bool]:
        """Return the unique advertised preference or flag conflicting claims."""
        phase_map = self.gateway_phase_map()
        for flag in ("is_primary_gateway", "is_default_gateway"):
            if flag in self._ambiguous_gateway_preferences:
                return None, True
            serials = [
                serial
                for serial, details in phase_map.items()
                if details.get(flag) is True
            ]
            if serials:
                return (serials[0], False) if len(serials) == 1 else (None, True)
        return None, False

    def gateway_phase_map_summary(self) -> dict[str, object]:
        """Return a compact topology summary suitable for diagnostics/entities."""

        phase_map = self.gateway_phase_map()
        if not phase_map:
            return {}
        preferred = self.gateway_phase_map_preferred_serial()
        primary = next(
            (
                serial
                for serial, details in phase_map.items()
                if details.get("is_primary_gateway") is True
            ),
            None,
        )
        default = next(
            (
                serial
                for serial, details in phase_map.items()
                if details.get("is_default_gateway") is True
            ),
            None,
        )
        preferred_details = phase_map.get(preferred or "", {})
        return {
            "gateway_count": len(phase_map),
            "multi_gateway": len(phase_map) > 1,
            "primary_gateway_serial": primary,
            "default_gateway_serial": default,
            "preferred_gateway_serial": preferred,
            "preferred_gateway_phase_count": preferred_details.get("total_phase"),
            "split_phase_gateway_count": sum(
                details.get("is_split_phase") is True for details in phase_map.values()
            ),
            "three_phase_gateway_count": sum(
                details.get("total_phase") == 3 for details in phase_map.values()
            ),
            "production_only_gateway_count": sum(
                details.get("is_production_only") is True
                for details in phase_map.values()
            ),
            "consumption_only_gateway_count": sum(
                details.get("is_consumption_only") is True
                for details in phase_map.values()
            ),
            "storage_gateway_count": sum(
                details.get("show_storage") is True
                or details.get("has_iq_battery") is True
                or details.get("has_encharge") is True
                for details in phase_map.values()
            ),
        }

    def gateway_phase_map_refresh_due(self, *, force: bool = False) -> bool:
        """Return whether the optional gateway phase map should be refreshed."""

        fetcher = getattr(self.client, "phase_map_multiple_envoy", None)
        if not callable(fetcher):
            return False
        if force:
            return True
        now = time.monotonic()
        cache_until = getattr(self, "_gateway_phase_map_cache_until", None)
        if isinstance(cache_until, (int, float)) and now < float(cache_until):
            return False
        backoff_until = getattr(self, "_gateway_phase_map_failure_backoff_until", None)
        return not (
            isinstance(backoff_until, (int, float)) and now < float(backoff_until)
        )

    async def _async_refresh_gateway_phase_map(self, *, force: bool = False) -> None:
        """Refresh optional multi-gateway topology without failing inventory."""

        if not self.gateway_phase_map_refresh_due(force=force):
            return
        fetcher = cast(
            Callable[[], Awaitable[object]],
            getattr(self.client, "phase_map_multiple_envoy"),
        )
        now = time.monotonic()
        try:
            with runtime_read_scope(lambda: self.coordinator.runtime_active):
                payload = await fetcher()
        except Exception as err:  # noqa: BLE001
            self._set_shared_state_attr(
                "_gateway_phase_map_failure_backoff_until",
                now + GATEWAY_PHASE_MAP_FAILURE_BACKOFF_S,
            )
            _LOGGER.debug(
                "Gateway phase-map refresh failed for site %s: %s",
                redact_site_id(self.site_id),
                redact_text(err, site_ids=(self.site_id,)),
            )
            return
        if not isinstance(payload, dict):
            self._set_shared_state_attr(
                "_gateway_phase_map_failure_backoff_until",
                now + GATEWAY_PHASE_MAP_FAILURE_BACKOFF_S,
            )
            return
        ambiguous_preferences: set[str] = set()
        ambiguous_serials: set[str] = set()
        normalized = self._normalize_gateway_phase_map(
            payload,
            ambiguous_preferences=ambiguous_preferences,
            ambiguous_serials=ambiguous_serials,
        )
        metadata_changed = (
            normalized != getattr(self, "_gateway_phase_map", None)
            or ambiguous_preferences != self._ambiguous_gateway_preferences
            or ambiguous_serials != self._ambiguous_phase_map_serials
        )
        self._ambiguous_gateway_preferences = ambiguous_preferences
        self._ambiguous_phase_map_serials = ambiguous_serials
        self._update_shared_state(
            _gateway_phase_map=normalized,
            _gateway_phase_map_cache_until=now + GATEWAY_PHASE_MAP_CACHE_TTL,
            _gateway_phase_map_failure_backoff_until=None,
        )
        if metadata_changed:
            self._invalidate_device_metadata()

    def _type_member_text(self, member: dict[str, object], *keys: str) -> str | None:
        value = type_member_text(member, *keys)
        return str(value) if value is not None else None

    def _gateway_member_ip_address(self, member: dict[str, object]) -> str | None:
        return self._type_member_text(member, "ip", "ip_address", "ip-address")

    def _gateway_member_is_not_primary_gateway(self, member: dict[str, object]) -> bool:
        member_kind = self.coordinator.inventory_view._envoy_member_kind(member)
        return member_kind in {"production", "consumption", "controller"}

    def _gateway_member_preferred_for_ip(self, member: dict[str, object]) -> bool:
        if self._gateway_member_is_not_primary_gateway(member):
            return False
        name = (self._type_member_text(member, "name") or "").lower()
        if "gateway" in name:
            return True
        return any(
            member.get(key) is not None
            for key in (
                "envoy_sw_version",
                "ap_mode",
                "supportsEntrez",
                "show_connection_details",
            )
        )

    def _gateway_summary_ip_address(
        self,
        members: list[dict[str, object]],
        dashboard_envoy: object,
    ) -> str | None:
        candidate_members = list(members)
        if isinstance(dashboard_envoy, dict):
            candidate_members.append(dashboard_envoy)
        for member in candidate_members:
            if self._gateway_member_preferred_for_ip(member):
                ip_address = self._gateway_member_ip_address(member)
                if ip_address:
                    return ip_address
        for member in candidate_members:
            ip_address = self._gateway_member_ip_address(member)
            if ip_address and not self._gateway_member_is_not_primary_gateway(member):
                return ip_address
        return None

    def _coerce_optional_text(self, value: object) -> str | None:
        text = coerce_optional_text(value)
        return str(text) if text is not None else None

    def _coerce_optional_bool(self, value: object) -> bool | None:
        result = coerce_optional_bool(value)
        return bool(result) if result is not None else None

    def _coerce_int(self, value: object, *, default: int = 0) -> int:
        return int(coerce_int(value, default=default))

    def _copy_diagnostics_value(self, value: object) -> object:
        return copy_diagnostics_value(value)

    def _normalize_iso_date(self, value: object) -> str | None:
        result = normalize_iso_date(value)
        return str(result) if result is not None else None

    def _site_local_current_date(self) -> str:
        return str(
            resolve_site_local_current_date(
                getattr(self, "_devices_inventory_payload", None),
                getattr(self.coordinator, "_battery_timezone", None),
            )
        )

    def _seconds_until_next_site_local_day(self) -> float:
        tz_name = resolve_site_timezone_name(
            getattr(self.coordinator, "_battery_timezone", None)
        )
        now_local = datetime.now(ZoneInfo(tz_name))
        next_midnight = datetime.combine(
            now_local.date() + timedelta(days=1),
            datetime.min.time(),
            tzinfo=now_local.tzinfo,
        )
        return max(1.0, (next_midnight - now_local).total_seconds())

    def _redact_battery_payload(self, payload: object) -> object:
        return redact_battery_payload(payload)

    def _hems_refresh_floor_s(self) -> float:
        runtime = getattr(self.coordinator, "heatpump_runtime", None)
        helper = getattr(runtime, "hems_refresh_floor_s", None)
        if callable(helper):
            try:
                return max(float(helper()), float(DEFAULT_FAST_POLL_INTERVAL))
            except (TypeError, ValueError):
                pass
        return float(DEFAULT_FAST_POLL_INTERVAL)

    def _hems_devices_cache_ttl_s(self) -> float:
        return max(HEMS_DEVICES_CACHE_TTL, self._hems_refresh_floor_s())

    @staticmethod
    def _debug_sorted_keys(value: object) -> list[str]:
        return list(debug_sorted_keys(value))

    @classmethod
    def _debug_field_keys(cls, members: object) -> list[str]:
        return list(debug_field_keys(members))

    @staticmethod
    def _debug_render_summary(summary: object) -> str:
        return str(debug_render_summary(summary))

    def _debug_log_summary_if_changed(
        self, summary_key: str, log_label: str, summary: object
    ) -> None:
        if not _LOGGER.isEnabledFor(logging.DEBUG):
            return
        cached = self._debug_summary_log_cache.get(summary_key)
        if cached == summary:
            return
        self._debug_summary_log_cache[summary_key] = self._copy_diagnostics_value(
            summary
        )
        _LOGGER.debug("%s: %s", log_label, self._debug_render_summary(summary))

    def _debug_devices_inventory_summary(
        self,
        grouped: dict[str, dict[str, object]],
        ordered_keys: list[str],
    ) -> dict[str, object]:
        types: dict[str, dict[str, object]] = {}
        for type_key in ordered_keys:
            bucket = grouped.get(type_key)
            if not isinstance(bucket, dict):
                continue
            members = bucket.get("devices")
            count = self._coerce_int(bucket.get("count"), default=0)
            summary: dict[str, object] = {
                "count": max(count, len(members) if isinstance(members, list) else 0),
                "field_keys": self._debug_field_keys(members),
            }
            status_counts = bucket.get("status_counts")
            if isinstance(status_counts, dict) and status_counts:
                summary["status_counts"] = {
                    str(key): self._coerce_int(value, default=0)
                    for key, value in status_counts.items()
                }
            device_type_counts = bucket.get("device_type_counts")
            if isinstance(device_type_counts, dict) and device_type_counts:
                summary["device_type_counts"] = {
                    str(key): self._coerce_int(value, default=0)
                    for key, value in device_type_counts.items()
                }
            types[type_key] = summary
        return {
            "ordered_type_keys": list(ordered_keys),
            "type_count": len(types),
            "types": types,
        }

    def _debug_hems_inventory_summary(self) -> dict[str, object]:
        grouped_devices = self._hems_grouped_devices()
        group_keys: set[str] = set()
        for grouped in grouped_devices:
            if not isinstance(grouped, dict):
                continue
            for key, value in grouped.items():
                if isinstance(value, list):
                    try:
                        key_text = str(key).strip()
                    except Exception:  # noqa: BLE001
                        continue
                    if key_text:
                        group_keys.add(key_text)

        gateway_members = self._hems_group_members("gateway")
        heatpump_members = self._hems_group_members(
            "heat-pump", "heat_pump", "heatpump"
        )
        heatpump_summary = self._build_heatpump_inventory_summary()
        router_records = self.gateway_iq_energy_router_summary_records()
        device_type_counts = heatpump_summary.get("device_type_counts")
        status_counts = heatpump_summary.get("status_counts")

        return {
            "site_supported": getattr(self.client, "hems_site_supported", None),
            "using_stale": bool(getattr(self, "_hems_devices_using_stale", False)),
            "group_keys": sorted(group_keys),
            "gateway_member_count": len(gateway_members),
            "gateway_field_keys": self._debug_field_keys(gateway_members),
            "heatpump_member_count": self._coerce_int(
                heatpump_summary.get("total_devices"),
                default=len(heatpump_members),
            ),
            "heatpump_field_keys": self._debug_field_keys(heatpump_members),
            "heatpump_device_type_counts": (
                dict(device_type_counts) if isinstance(device_type_counts, dict) else {}
            ),
            "heatpump_status_counts": (
                dict(status_counts) if isinstance(status_counts, dict) else {}
            ),
            "router_count": len(router_records),
        }

    def _debug_system_dashboard_summary(
        self,
        tree_payload: dict[str, object] | None,
        details_payloads: dict[str, dict[str, object]],
        type_summaries: dict[str, dict[str, object]],
        hierarchy_summary: dict[str, object],
    ) -> dict[str, object]:
        types: dict[str, dict[str, object]] = {}
        for canonical_type, payloads_by_source in details_payloads.items():
            records = self._system_dashboard_detail_records(
                payloads_by_source, *sorted(payloads_by_source)
            )
            raw_type_summary = type_summaries.get(canonical_type, {})
            type_summary = (
                raw_type_summary if isinstance(raw_type_summary, dict) else {}
            )
            summary: dict[str, object] = {
                "sources": sorted(payloads_by_source),
                "record_count": len(records),
                "field_keys": self._debug_field_keys(records),
            }
            hierarchy = type_summary.get("hierarchy")
            if isinstance(hierarchy, dict):
                summary["hierarchy_count"] = self._coerce_int(
                    hierarchy.get("count"), default=0
                )
            counts = type_summary.get("counts_by_type")
            if isinstance(counts, dict) and counts:
                summary["counts_by_type"] = {
                    str(key): self._coerce_int(value, default=0)
                    for key, value in counts.items()
                }
            status_counts = type_summary.get("status_counts")
            if isinstance(status_counts, dict) and status_counts:
                summary["status_counts"] = {
                    str(key): self._coerce_int(value, default=0)
                    for key, value in status_counts.items()
                }
            types[canonical_type] = summary

        hierarchy_counts = hierarchy_summary.get("counts_by_type")
        return {
            "tree_keys": self._debug_sorted_keys(tree_payload),
            "hierarchy_total_nodes": self._coerce_int(
                hierarchy_summary.get("total_nodes"), default=0
            ),
            "hierarchy_counts_by_type": (
                {
                    str(key): self._coerce_int(value, default=0)
                    for key, value in hierarchy_counts.items()
                }
                if isinstance(hierarchy_counts, dict)
                else {}
            ),
            "types": types,
        }

    def _debug_topology_summary(
        self, snapshot: CoordinatorTopologySnapshot
    ) -> dict[str, object]:
        return {
            "inventory_ready": snapshot.inventory_ready,
            "devices_inventory_ready": snapshot.devices_inventory_ready,
            "hems_inventory_ready": snapshot.hems_inventory_ready,
            "charger_count": len(snapshot.charger_serials),
            "battery_count": len(snapshot.battery_serials),
            "inverter_count": len(snapshot.inverter_serials),
            "inverter_telemetry_count": len(snapshot.inverter_telemetry_serials),
            "active_type_keys": list(snapshot.active_type_keys),
            "gateway_iq_router_count": len(snapshot.gateway_iq_router_keys),
            "site_energy_channels": sorted(
                self.coordinator.discovery_snapshot.live_site_energy_channels()
            ),
        }

    def _build_system_dashboard_summaries(
        self,
        tree_payload: dict[str, object] | None,
        details_payloads: dict[str, dict[str, object]],
    ) -> tuple[
        dict[str, dict[str, object]],
        dict[str, object],
        dict[str, dict[str, object]],
    ]:
        return build_system_dashboard_summaries(tree_payload, details_payloads)

    def _system_dashboard_type_key(self, raw_type: object) -> str | None:
        key = system_dashboard_type_key(raw_type)
        return str(key) if key is not None else None

    def topology_snapshot(self) -> CoordinatorTopologySnapshot:
        """Return the latest cached topology snapshot."""
        return self._topology_snapshot_cache

    def gateway_inventory_summary(self) -> dict[str, object]:
        source = self._gateway_inventory_summary_marker()
        summary = getattr(self, "_gateway_inventory_summary_cache", {}) or {}
        if source != self._gateway_inventory_summary_source:
            summary = self._build_gateway_inventory_summary()
            self._gateway_inventory_summary_cache = summary
            self._gateway_inventory_summary_source = source
        return dict(summary)

    def microinverter_inventory_summary(self) -> dict[str, object]:
        source = self._microinverter_inventory_summary_marker()
        summary = getattr(self, "_microinverter_inventory_summary_cache", {}) or {}
        if source != self._microinverter_inventory_summary_source:
            summary = self._build_microinverter_inventory_summary()
            self._microinverter_inventory_summary_cache = summary
            self._microinverter_inventory_summary_source = source
        return dict(summary)

    def heatpump_inventory_summary(self) -> dict[str, object]:
        source = self._heatpump_inventory_summary_marker()
        summary = getattr(self, "_heatpump_inventory_summary_cache", {}) or {}
        if source != self._heatpump_inventory_summary_source:
            summary = self._build_heatpump_inventory_summary()
            self._heatpump_inventory_summary_cache = summary
            self._heatpump_inventory_summary_source = source
        return dict(summary)

    def heatpump_type_summary(self, device_type: str) -> dict[str, object]:
        try:
            normalized = str(device_type).strip().upper()
        except Exception:  # noqa: BLE001
            normalized = ""
        source = self._heatpump_inventory_summary_marker()
        summaries = getattr(self, "_heatpump_type_summaries_cache", {}) or {}
        if source != self._heatpump_type_summaries_source or (
            normalized and normalized not in summaries
        ):
            summaries = self._build_heatpump_type_summaries()
            self._heatpump_type_summaries_cache = summaries
            self._heatpump_type_summaries_source = source
        summary = summaries.get(normalized, {})
        return dict(summary) if isinstance(summary, dict) else {}

    def gateway_iq_energy_router_summary_records(self) -> list[dict[str, object]]:
        source = self._gateway_iq_energy_router_records_marker()
        records = getattr(self, "_gateway_iq_energy_router_records_cache", [])
        if source != self._gateway_iq_energy_router_records_source:
            records = self._gateway_iq_energy_router_summary_records(
                self.gateway_iq_energy_router_records()
            )
            self._gateway_iq_energy_router_records_cache = records
            self._gateway_iq_energy_router_records_source = source
            self._gateway_iq_energy_router_records_by_key_cache = {
                str(record["key"]): record
                for record in records
                if isinstance(record, dict) and isinstance(record.get("key"), str)
            }
        return [dict(record) for record in records if isinstance(record, dict)]

    @staticmethod
    def _router_record_key(record: object) -> str | None:
        if not isinstance(record, dict):
            return None
        key = record.get("key")
        if key is None:
            return None
        try:
            key_text = str(key).strip()
        except Exception:  # noqa: BLE001
            return None
        return key_text or None

    def gateway_iq_energy_router_record(
        self, router_key: object
    ) -> dict[str, object] | None:
        try:
            key = str(router_key).strip()
        except Exception:  # noqa: BLE001
            return None
        if not key:
            return None
        self.gateway_iq_energy_router_summary_records()
        record = getattr(
            self, "_gateway_iq_energy_router_records_by_key_cache", {}
        ).get(key)
        return dict(record) if isinstance(record, dict) else None

    @property
    def _inverter_inventory_ready(self) -> bool:
        """Have we received a dedicated inventory, including an empty one?"""
        return isinstance(
            getattr(self.coordinator, "_inverters_inventory_payload", None), dict
        )

    def _current_topology_snapshot(self) -> CoordinatorTopologySnapshot:
        router_records = self.gateway_iq_energy_router_summary_records()
        router_keys = tuple(
            key
            for key in (self._router_record_key(record) for record in router_records)
            if key
        )
        inverter_serials = tuple(self.iter_inverter_serials())
        battery_discovery = battery_storage_discovery(self.coordinator)
        return CoordinatorTopologySnapshot(
            charger_serials=tuple(self.iter_serials()),
            battery_serials=frozenset(self.iter_battery_serials()),
            confirmed_battery_serials=battery_discovery.confirmed_serials,
            discoverable_battery_serials=battery_discovery.discoverable_serials,
            inverter_serials=inverter_serials,
            inverter_inventory_ready=self._inverter_inventory_ready,
            active_type_keys=tuple(self.iter_type_keys()),
            gateway_iq_router_keys=router_keys,
            devices_inventory_ready=bool(
                getattr(self, "_devices_inventory_ready", False)
            ),
            hems_inventory_ready=bool(getattr(self, "_hems_inventory_ready", False)),
            gateway_router_inventory_ready=self.gateway_router_inventory_ready,
            charger_inventory_ready=self.coordinator.active_evse_serials() is not None,
            inverter_telemetry_serials=tuple(
                serial
                for serial in inverter_serials
                if bool((self.inverter_data(serial) or {}).get("telemetry"))
            ),
        )

    @_typed_callback
    def _notify_topology_listeners(self) -> None:
        for listener in list(self._topology_listeners):
            try:
                listener()
            except Exception:  # noqa: BLE001
                _LOGGER.debug(
                    "Topology listener failed for site %s",
                    redact_site_id(self.site_id),
                    exc_info=True,
                )

    @_typed_callback
    def _refresh_cached_topology(self) -> bool:
        if self._topology_refresh_suppressed > 0:
            # Batch refreshes coalesce Home Assistant entity-registry notifications.
            self._topology_refresh_pending = True
            return False
        return self._publish_topology()

    def _publish_topology(self) -> bool:
        try:
            self._rebuild_inventory_summary_caches()
            snapshot = self._current_topology_snapshot()
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug(
                "Skipping topology cache rebuild for site %s: %s",
                redact_site_id(self.site_id),
                redact_text(err, site_ids=(self.site_id,)),
            )
            return False
        if snapshot == self._topology_snapshot_cache:
            return False
        self._topology_snapshot_cache = snapshot
        self._debug_log_summary_if_changed(
            "topology",
            "Discovery topology summary updated",
            self._debug_topology_summary(snapshot),
        )
        self._notify_topology_listeners()
        return True

    @_typed_callback
    def _begin_topology_refresh_batch(self) -> None:
        self._topology_refresh_suppressed += 1

    @_typed_callback
    def _end_topology_refresh_batch(self) -> bool:
        if self._topology_refresh_suppressed > 0:
            self._topology_refresh_suppressed -= 1
        if self._topology_refresh_suppressed > 0:
            return False
        return self.publish_pending_topology()

    @_typed_callback
    def publish_pending_topology(self) -> bool:
        """Publish completed discovery even when another refresh has an open batch."""
        if not self._topology_refresh_pending:
            return False
        self._topology_refresh_pending = False
        if not self.coordinator.runtime_active:
            return False
        override = getattr(self.coordinator, "__dict__", {}).get(
            "_refresh_cached_topology"
        )
        if callable(override):
            return bool(override())
        return self._publish_topology()

    async def async_ensure_system_dashboard_diagnostics(self) -> None:
        if (
            self._system_dashboard_type_summaries
            or self._system_dashboard_hierarchy_summary
        ):
            return
        override = getattr(self.coordinator, "__dict__", {}).get(
            "_async_refresh_system_dashboard"
        )
        if callable(override):
            await override(force=True)
            return
        await self._async_refresh_system_dashboard(force=True)

    @staticmethod
    async def _async_call_refreshable_fetcher(
        fetcher: Callable[..., Awaitable[object]], *, force: bool = False
    ) -> object:
        if not force:
            return await fetcher()
        try:
            signature = inspect.signature(fetcher)
        except (TypeError, ValueError):
            signature = None
        if signature is not None:
            if "refresh_data" in signature.parameters or any(
                parameter.kind is inspect.Parameter.VAR_KEYWORD
                for parameter in signature.parameters.values()
            ):
                return await fetcher(refresh_data=True)
            return await fetcher()
        return await fetcher()

    def _parse_devices_inventory_payload(
        self, payload: object, *, gateway_claims: dict[str, bool] | None = None
    ) -> tuple[bool, dict[str, dict[str, object]], list[str]]:
        result: object
        if isinstance(payload, list):
            result = payload
        elif isinstance(payload, dict):
            result = payload.get("result")
        else:
            return False, {}, []
        if not isinstance(result, list):
            return False, {}, []

        grouped: dict[str, dict[str, object]] = {}
        seen_per_type: dict[str, set[str]] = {}
        gateway_identities: dict[str, tuple[str | None, ...]] = {}
        ordered_keys: list[str] = []

        def _clean_text(value: object) -> str | None:
            if value is None:
                return None
            try:
                text = str(value).strip()
            except Exception:  # noqa: BLE001
                return None
            return text or None

        def _dry_contact_member_dedupe_key(
            raw_type: object,
            member: Mapping[str, object],
            member_index: int,
        ) -> str:
            source_type = _clean_text(raw_type)
            serial = _clean_text(
                member.get("serial_number")
                if member.get("serial_number") is not None
                else (
                    member.get("serial")
                    if member.get("serial") is not None
                    else (
                        member.get("serialNumber")
                        if member.get("serialNumber") is not None
                        else member.get("device_sn")
                    )
                )
            )
            identity_parts: list[str] = []
            for key in (
                "device_uid",
                "device-uid",
                "uid",
                "contact_id",
                "contactId",
                "id",
                "channel_type",
                "channelType",
                "meter_type",
            ):
                value = _clean_text(member.get(key))
                if value is None:
                    continue
                identity_parts.append(f"{key}:{value}")
            if serial is not None:
                identity_parts.append(f"serial:{serial}")
            if identity_parts:
                identity_parts.insert(0, f"source:{source_type}")
                return "|".join(identity_parts)

            fingerprint_parts: list[str] = []
            for key in sorted(member):
                field_value = member.get(key)
                if field_value is None or not isinstance(
                    field_value, (str, int, float, bool)
                ):
                    continue
                fingerprint_parts.append(f"{key}:{field_value}")
            if fingerprint_parts:
                fingerprint = "|".join(fingerprint_parts)
                if source_type is not None:
                    return f"source:{source_type}|{fingerprint}|idx:{member_index}"
                return f"{fingerprint}|idx:{member_index}"

            if source_type is not None:
                return f"source:{source_type}|idx:{member_index}"
            return f"idx:{member_index}:dry_contact"

        for bucket in result:
            if not isinstance(bucket, dict):
                continue
            raw_type, devices = self._device_inventory_group(bucket)
            type_key = normalize_type_key(raw_type)
            if not type_key or devices is None:
                continue
            if type_key not in grouped:
                grouped[type_key] = {
                    "type_key": type_key,
                    "type_label": type_display_label(type_key),
                    "count": 0,
                    "devices": [],
                }
                seen_per_type[type_key] = set()
                ordered_keys.append(type_key)
            raw_members = grouped[type_key]["devices"]
            assert isinstance(raw_members, list)
            members: list[object] = raw_members
            seen_keys = seen_per_type[type_key]
            for member_index, member in enumerate(devices):
                if not isinstance(member, dict):
                    continue
                retired = self.member_is_retired(member)
                if gateway_claims is not None and type_key == "envoy":
                    serials = envoy_serial_claims(member)
                    channel_claims = {
                        channel.casefold()
                        for key in ("channel_type", "channelType")
                        if (channel := type_member_text(member, key))
                    }
                    identity = (
                        type_member_text(member, "name"),
                        type_member_text(member, "device_type", "deviceType", "type"),
                        type_member_text(member, "meter_type", "meterType", "subtype"),
                        type_member_text(member, "channel_type", "channelType"),
                        type_member_text(
                            member, "model", "model_number", "modelNumber"
                        ),
                    )
                    for gateway_serial in serials:
                        gateway_claims[gateway_serial] = (
                            gateway_claims.get(gateway_serial, True)
                            and not retired
                            and len(serials) == 1
                            and len(channel_claims) <= 1
                            and gateway_identities.setdefault(gateway_serial, identity)
                            == identity
                        )
                if retired:
                    continue
                sanitized = sanitize_member(member)
                if not sanitized:
                    continue
                sanitized_member = sanitized
                if type_key == "dry_contact":
                    dedupe_key = _dry_contact_member_dedupe_key(
                        raw_type, sanitized_member, member_index
                    )
                else:
                    serial = (
                        type_member_text(member, *ENVOY_SERIAL_KEYS)
                        if type_key == "envoy"
                        else sanitized_member.get("serial_number")
                    )
                    name = sanitized_member.get("name")
                    if isinstance(serial, str) and serial.strip():
                        dedupe_key = f"sn:{serial.strip()}"
                    elif isinstance(name, str) and name.strip():
                        dedupe_key = f"name:{name.strip()}"
                    else:
                        dedupe_key = f"idx:{len(members)}:{type_key}"
                if dedupe_key in seen_keys:
                    continue
                seen_keys.add(dedupe_key)
                members.append(sanitized_member)

        valid = True
        for type_key, bucket in grouped.items():
            bucket_members = bucket.get("devices")
            count = len(bucket_members) if isinstance(bucket_members, list) else 0
            bucket["count"] = count
            bucket["type_label"] = bucket.get("type_label") or type_display_label(
                type_key
            )
            if type_key == "encharge" and isinstance(bucket_members, list):
                name_counts: dict[str, int] = {}
                for member in bucket_members:
                    if not isinstance(member, dict):
                        continue
                    raw_name = member.get("name")
                    if raw_name is None:
                        continue
                    try:
                        name_text = str(raw_name).strip()
                    except Exception:  # noqa: BLE001
                        continue
                    if not name_text:
                        continue
                    name_counts[name_text] = name_counts.get(name_text, 0) + 1
                if name_counts:
                    bucket["model_counts"] = dict(name_counts)
                    summary = self._format_inverter_model_summary(name_counts)
                    bucket["model_summary"] = summary

        return valid, dict(grouped), list(dict.fromkeys(ordered_keys))

    def _set_type_device_buckets(
        self,
        grouped: dict[str, dict[str, object]],
        ordered_keys: list[str],
        *,
        authoritative: bool = True,
    ) -> None:
        normalized_order = [
            key
            for key in ordered_keys
            if key in grouped
            and isinstance(grouped[key].get("devices"), list)
            and int(str(grouped[key].get("count", 0))) > 0
        ]
        buckets_out = {
            key: value
            for key, value in grouped.items()
            if int(str(value.get("count", 0))) > 0
        }
        self._set_shared_state_attr("_type_device_buckets", buckets_out)
        self._set_shared_state_attr("_type_device_order", normalized_order)
        if authoritative:
            self._set_shared_state_attr("_devices_inventory_ready", True)
        elif "envoy" in buckets_out:
            self._gateway_inventory_restored = True

    @staticmethod
    def _device_inventory_group(
        bucket: dict[str, object],
    ) -> tuple[object, list[object] | None]:
        raw_type = bucket.get("type")
        if raw_type is None:
            raw_type = bucket.get("deviceType")
        if raw_type is None:
            raw_type = bucket.get("device_type")
        for field in ("devices", "items", "members"):
            members = bucket.get(field)
            if isinstance(members, list):
                return raw_type, members
        return raw_type, None

    def _dashboard_confirms_empty_evse(self, payload: object) -> bool:
        found = False
        for bucket in self._devices_inventory_buckets(payload, strict=True):
            raw_type, members = self._device_inventory_group(bucket)
            if normalize_type_key(raw_type) != "iqevse":
                continue
            if members != [] or (
                "count" in bucket and coerce_optional_int(bucket["count"]) != 0
            ):
                return False
            found = True
        return found

    @property
    def evse_inventory_explicitly_empty(self) -> bool:
        return self._explicit_empty_evse_inventory

    @staticmethod
    def _devices_inventory_buckets(
        payload: object, *, strict: bool = False
    ) -> list[dict[str, object]]:
        if isinstance(payload, list):
            result: object = payload
        elif isinstance(payload, dict):
            result = payload.get("result")
            if not isinstance(result, list) and isinstance(
                wrapped := payload.get("value"), dict
            ):
                result = wrapped.get("result")
        else:
            result = None
        if not isinstance(result, list):
            return []
        buckets = [item for item in result if isinstance(item, dict)]
        return [] if strict and len(buckets) != len(result) else buckets

    _hems_devices_groups = staticmethod(hems_devices_groups)

    @classmethod
    def _legacy_hems_devices_groups(
        cls, payload: object, *, strict: bool = False
    ) -> list[dict[str, object]]:
        groups: list[dict[str, object]] = []
        for bucket in cls._devices_inventory_buckets(payload, strict=strict):
            bucket_type = cls._hems_bucket_type(
                bucket.get("type")
                if bucket.get("type") is not None
                else (
                    bucket.get("deviceType")
                    if bucket.get("deviceType") is not None
                    else bucket.get("device_type")
                )
            )
            if bucket_type != "hemsdevices":
                continue
            grouped_devices = bucket.get("devices")
            if not isinstance(grouped_devices, list):
                if strict:
                    return []
                continue
            if strict and any(not isinstance(group, dict) for group in grouped_devices):
                return []
            groups.extend(
                grouped for grouped in grouped_devices if isinstance(grouped, dict)
            )
        return groups

    def _hems_grouped_devices(self) -> list[dict[str, object]]:
        groups = self._hems_devices_groups(getattr(self, "_hems_devices_payload", None))
        if groups:
            return groups
        return self._legacy_hems_devices_groups(
            getattr(self, "_devices_inventory_payload", None)
        )

    @staticmethod
    def _normalize_hems_member(member: dict[str, object]) -> dict[str, object]:
        normalized: dict[str, object] = dict(member)
        alias_pairs = (
            ("device-type", "device_type"),
            ("deviceType", "device_type"),
            ("device-uid", "device_uid"),
            ("deviceUid", "device_uid"),
            ("last-report", "last_report"),
            ("lastReport", "last_report"),
            ("last-reported", "last_reported"),
            ("lastReported", "last_reported"),
            ("last-reported-at", "last_reported_at"),
            ("lastReportedAt", "last_reported_at"),
            ("firmware-version", "firmware_version"),
            ("firmwareVersion", "firmware_version"),
            ("software-version", "software_version"),
            ("softwareVersion", "software_version"),
            ("hardware-version", "hardware_version"),
            ("hardwareVersion", "hardware_version"),
            ("hardware-sku", "hardware_sku"),
            ("hardwareSku", "hardware_sku"),
            ("part-number", "part_number"),
            ("partNumber", "part_number"),
            ("hems-device-id", "hems_device_id"),
            ("hems-device-facet-id", "hems_device_facet_id"),
            ("pairing-status", "pairing_status"),
            ("device-state", "device_state"),
            ("iqer-uid", "iqer_uid"),
            ("ip-address", "ip_address"),
            ("created-at", "created_at"),
            ("fvt-time", "fvt_time"),
        )
        for source, dest in alias_pairs:
            if dest not in normalized and source in normalized:
                normalized[dest] = normalized[source]
        if "status_text" not in normalized and "statusText" in normalized:
            normalized["status_text"] = normalized.get("statusText")
        if "serial_number" not in normalized and "serial" in normalized:
            normalized["serial_number"] = normalized.get("serial")
        if "uid" not in normalized and "device_uid" in normalized:
            normalized["uid"] = normalized.get("device_uid")
        return normalized

    @staticmethod
    def _normalize_heatpump_member(member: dict[str, object]) -> dict[str, object]:
        return InventoryRuntime._normalize_hems_member(member)

    def _extract_hems_group_members(
        self,
        groups: list[dict[str, object]],
        requested_keys: set[str],
    ) -> tuple[bool, list[dict[str, object]]]:
        members: list[dict[str, object]] = []
        seen_keys: set[tuple[str, str]] = set()
        found_group = False
        for grouped in groups:
            for group_key in requested_keys:
                if group_key in grouped:
                    found_group = True
                raw_members = grouped.get(group_key)
                if not isinstance(raw_members, list):
                    continue
                for raw_member in raw_members:
                    if not isinstance(raw_member, dict):
                        continue
                    if self.member_is_retired(raw_member):
                        continue
                    normalized = self._normalize_hems_member(raw_member)
                    if not normalized:
                        continue
                    if (
                        group_key == "gateway"
                        and self._hems_gateway_device_type(normalized)
                        == "IQ_ENERGY_ROUTER"
                    ):
                        kind = "router"
                        identity = self._gateway_router_uid(normalized)
                    else:
                        kind = "device"
                        identity = self._type_member_text(
                            normalized, "device_uid", "uid", "serial_number", "name"
                        )
                    dedupe = kind, identity or f"idx:{len(members)}"
                    if dedupe in seen_keys:
                        continue
                    seen_keys.add(dedupe)
                    members.append(normalized)
        return found_group, members

    def _hems_group_members(self, *group_keys: str) -> list[dict[str, object]]:
        requested_keys = {key for key in group_keys if key}
        dedicated_found, dedicated_members = self._extract_hems_group_members(
            self._hems_devices_groups(getattr(self, "_hems_devices_payload", None)),
            requested_keys,
        )
        if dedicated_found:
            return dedicated_members
        legacy_groups = (
            self._dashboard_router_groups
            if requested_keys == {"gateway"} and self._dashboard_inventory_observed
            else self._legacy_hems_devices_groups(
                getattr(self, "_devices_inventory_payload", None)
            )
        )
        _legacy_found, legacy_members = self._extract_hems_group_members(
            legacy_groups, requested_keys
        )
        return legacy_members

    @staticmethod
    def _hems_gateway_device_type(member: dict[str, object]) -> str | None:
        raw_type = member.get("device-type")
        if raw_type is None:
            raw_type = member.get("device_type", member.get("deviceType"))
        return (raw_type.strip().upper() or None) if isinstance(raw_type, str) else None

    def hems_gateway_router_members(self) -> list[dict[str, object]]:
        """Return the router rows used by discovery and entity presentation."""
        return [
            member
            for member in self._hems_group_members("gateway")
            if isinstance(member, dict)
            and self._hems_gateway_device_type(member) == "IQ_ENERGY_ROUTER"
        ]

    @property
    def gateway_router_inventory_ready(self) -> bool:
        """Require an explicit, usable gateway roster before retiring routers."""
        hems_payload = getattr(self, "_hems_devices_payload", None)
        dashboard_groups = self._dashboard_router_groups
        stale = bool(getattr(self, "_hems_devices_using_stale", False))
        previous = self._gateway_router_inventory_source
        if (
            previous is None
            or previous[0] is not hems_payload
            or previous[1] is not dashboard_groups
            or previous[2] != stale
        ):
            self._gateway_router_inventory_confirmed = (
                self._validate_gateway_router_inventory(
                    hems_payload,
                    dashboard_groups,
                    stale=stale,
                )
            )
            self._gateway_router_inventory_source = (
                hems_payload,
                dashboard_groups,
                stale,
            )
        return self._gateway_router_inventory_confirmed

    def _validate_gateway_router_inventory(
        self,
        hems_payload: object,
        dashboard_groups: list[dict[str, object]],
        *,
        stale: bool,
    ) -> bool:
        groups = self._hems_devices_groups(hems_payload, strict=True)
        gateway_lists = [group["gateway"] for group in groups if "gateway" in group]
        if gateway_lists and stale:
            return False
        if not gateway_lists and dashboard_groups:
            if any(
                "gateway" in group for group in self._hems_devices_groups(hems_payload)
            ):
                return False
            gateway_lists = [group["gateway"] for group in dashboard_groups]
        if not gateway_lists:
            return False
        seen_routers: set[str] = set()
        for members in gateway_lists:
            if not isinstance(members, list):
                return False
            for member in members:
                if not isinstance(member, dict):
                    return False
                device_type = self._hems_gateway_device_type(member)
                if device_type is None:
                    return False
                if device_type != "IQ_ENERGY_ROUTER":
                    continue
                # Unstable fallback keys are useful for display but can't prove
                # that a UID-keyed registry entry belongs to a removed router.
                uid = self._gateway_router_uid(
                    self._normalize_hems_member(member), require_text=True
                )
                if not uid or uid in seen_routers:
                    return False
                seen_routers.add(uid)
        return True

    @staticmethod
    def _hems_bucket_type(raw_type: object) -> str | None:
        normalized = normalize_type_key(raw_type)
        if normalized:
            return str(normalized).replace("_", "")
        try:
            text = str(raw_type).strip().lower()
        except Exception:
            return None
        if not text:
            return None
        return "".join(ch for ch in text if ch.isalnum())

    @staticmethod
    def _heatpump_member_device_type(member: dict[str, object] | None) -> str | None:
        device_type = heatpump_member_device_type(member)
        return str(device_type) if device_type is not None else None

    _heatpump_worst_status_text = staticmethod(heatpump_worst_status_text)

    def _merge_heatpump_type_bucket(self) -> None:
        ready_before = bool(getattr(self, "_devices_inventory_ready", False))
        buckets = dict(getattr(self, "_type_device_buckets", {}) or {})
        ordered = list(getattr(self, "_type_device_order", []) or [])
        key = "heatpump"

        members_out = (
            self._hems_group_members("heat-pump", "heat_pump", "heatpump")
            if self.coordinator._heatpump_hems_polling_enabled()
            else []
        )
        if members_out:
            status_counts: dict[str, int] = {
                "total": len(members_out),
                "normal": 0,
                "warning": 0,
                "error": 0,
                "not_reporting": 0,
                "unknown": 0,
            }
            device_type_counts: dict[str, int] = {}
            model_counts: dict[str, int] = {}
            firmware_counts: dict[str, int] = {}
            latest_reported: datetime | None = None
            latest_reported_device: dict[str, object] | None = None
            overall_status_text: str | None = None

            for member in members_out:
                device_type = self._heatpump_member_device_type(member) or "UNKNOWN"
                device_type_counts[device_type] = (
                    device_type_counts.get(device_type, 0) + 1
                )
                status_text = self._heatpump_status_text(member)
                normalized_status = self._normalize_inverter_status(status_text)
                status_counts[normalized_status] = (
                    int(status_counts.get(normalized_status, 0)) + 1
                )
                if device_type == "HEAT_PUMP" and status_text:
                    overall_status_text = status_text

                model = self._type_member_text(
                    member,
                    "model",
                    "model_id",
                    "sku_id",
                    "part_number",
                    "hardware_sku",
                )
                if model:
                    model_counts[model] = model_counts.get(model, 0) + 1
                firmware = self._type_member_text(
                    member,
                    "firmware_version",
                    "sw_version",
                    "software_version",
                    "application_version",
                )
                if firmware:
                    firmware_counts[firmware] = firmware_counts.get(firmware, 0) + 1

                parsed_last = self._parse_inverter_last_report(
                    self._type_member_text(
                        member,
                        "last_report",
                        "last_reported",
                        "last_reported_at",
                    )
                )
                if parsed_last is not None and (
                    latest_reported is None or parsed_last > latest_reported
                ):
                    latest_reported = parsed_last
                    latest_reported_device = {
                        "device_type": device_type,
                        "device_uid": self._type_member_text(
                            member, "device_uid", "uid", "serial_number"
                        ),
                        "name": self._type_member_text(member, "name"),
                        "status": status_text,
                    }

            if not overall_status_text:
                overall_status_text = self._heatpump_worst_status_text(status_counts)

            buckets[key] = {
                "type_key": key,
                "type_label": "Heat Pump",
                "count": len(members_out),
                "devices": members_out,
                "status_counts": status_counts,
                "status_summary": self._format_inverter_status_summary(status_counts),
                "device_type_counts": device_type_counts,
                "model_counts": model_counts,
                "model_summary": self._format_inverter_model_summary(model_counts),
                "firmware_counts": firmware_counts,
                "firmware_summary": self._format_inverter_model_summary(
                    firmware_counts
                ),
                "overall_status_text": overall_status_text,
                "latest_reported_utc": (
                    latest_reported.isoformat() if latest_reported is not None else None
                ),
                "latest_reported_device": latest_reported_device,
            }
            if key not in ordered:
                if "iqevse" in ordered:
                    ordered.insert(ordered.index("iqevse") + 1, key)
                else:
                    ordered.append(key)
        else:
            buckets.pop(key, None)
            ordered = [item for item in ordered if item != key]

        self._set_type_device_buckets(buckets, ordered)
        if not ready_before:
            self._devices_inventory_ready = False
        self._refresh_cached_topology()

    @staticmethod
    def _summary_text(value: object) -> str | None:
        if value is None:
            return None
        try:
            text = str(value).strip()
        except Exception:  # noqa: BLE001
            return None
        return text or None

    @classmethod
    def _summary_identity(cls, value: object) -> str | None:
        text = cls._summary_text(value)
        if not text:
            return None
        normalized = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")
        return normalized or None

    def _summary_type_bucket_source(self, type_key: object) -> dict[str, object] | None:
        normalized = normalize_type_key(type_key)
        if not normalized:
            return None
        buckets = getattr(self, "_type_device_buckets", None)
        if not isinstance(buckets, dict):
            return None
        bucket = buckets.get(normalized)
        return bucket if isinstance(bucket, dict) else None

    def _gateway_inventory_summary_marker(self) -> tuple[object, ...]:
        dashboard_payloads = getattr(
            self, "_system_dashboard_devices_details_raw", None
        )
        dashboard_envoy = (
            dashboard_payloads.get("envoy")
            if isinstance(dashboard_payloads, dict)
            else None
        )
        return (
            id(self._summary_type_bucket_source("envoy")),
            id(dashboard_envoy),
            id(getattr(self, "_gateway_phase_map", None)),
            self.inventory_state.gateway_data_update_pending,
        )

    def _microinverter_inventory_summary_marker(self) -> tuple[object, ...]:
        return (id(self._summary_type_bucket_source("microinverter")),)

    def _heatpump_inventory_summary_marker(self) -> tuple[object, ...]:
        return (
            id(self._summary_type_bucket_source("heatpump")),
            id(getattr(self, "_hems_devices_payload", None)),
            bool(getattr(self, "_hems_devices_using_stale", False)),
            getattr(self, "_hems_devices_last_success_utc", None),
            getattr(self, "_hems_devices_last_success_mono", None),
        )

    def _gateway_iq_energy_router_records_marker(self) -> tuple[object, ...]:
        return (
            id(getattr(self, "_hems_devices_payload", None)),
            id(
                self._dashboard_router_groups
                if self._dashboard_inventory_observed
                else getattr(self, "_devices_inventory_payload", None)
            ),
            self.gateway_router_inventory_ready,
            self.coordinator.discovery_snapshot.router_identity_marker,
        )

    @staticmethod
    def _heatpump_status_text(member: dict[str, object] | None) -> str | None:
        status = heatpump_status_text(member)
        return str(status) if status is not None else None

    @classmethod
    def _gateway_router_uid(
        cls, member: dict[str, object], *, require_text: bool = False
    ) -> str | None:
        for key in ("device-uid", "device_uid", "uid"):
            value = member.get(key)
            if identity := cls._summary_identity(value):
                return identity if not require_text or isinstance(value, str) else None
        return None

    @classmethod
    def _gateway_iq_energy_router_summary_records(
        cls, members: list[dict[str, object]]
    ) -> list[dict[str, object]]:
        records: list[dict[str, object]] = []
        key_counts: dict[str, int] = {}
        for member in members:
            index = len(records) + 1
            base_key = cls._gateway_router_uid(member)
            if base_key is None:
                name_identity = cls._summary_identity(member.get("name"))
                base_key = (
                    f"name_{name_identity}" if name_identity else f"index_{index}"
                )
            key_counts[base_key] = key_counts.get(base_key, 0) + 1
            key = base_key
            if key_counts[base_key] > 1:
                key = f"{base_key}_{key_counts[base_key]}"
            records.append(
                {
                    "key": key,
                    "index": index,
                    "name": cls._summary_text(member.get("name"))
                    or f"IQ Energy Router_{index}",
                    "member": dict(member),
                }
            )
        return records

    def _build_gateway_inventory_summary(self) -> dict[str, object]:
        bucket = self.type_bucket("envoy") or {}
        members_raw = bucket.get("devices")
        members = (
            [item for item in members_raw if isinstance(item, dict)]
            if isinstance(members_raw, list)
            else []
        )
        dashboard_envoy_fetcher = self.__dict__.get("system_dashboard_envoy_detail")
        if callable(dashboard_envoy_fetcher):
            dashboard_envoy = dashboard_envoy_fetcher()
        else:
            dashboard_envoy = self.coordinator.system_dashboard_envoy_detail()
        if not members and isinstance(dashboard_envoy, dict):
            members = [dict(dashboard_envoy)]
        ip_address = self._gateway_summary_ip_address(members, dashboard_envoy)
        try:
            total_devices = int(str(bucket.get("count", len(members)) or 0))
        except Exception:
            total_devices = len(members)
        total_devices = max(total_devices, len(members))
        status_counts: dict[str, int] = {
            "normal": 0,
            "warning": 0,
            "error": 0,
            "not_reporting": 0,
            "unknown": 0,
        }
        model_counts: dict[str, int] = {}
        firmware_counts: dict[str, int] = {}
        property_keys: set[str] = set()
        connected_devices = 0
        disconnected_devices = 0
        latest_reported: datetime | None = None
        latest_reported_device: dict[str, object] | None = None
        without_last_report_count = 0

        for member in members:
            property_keys.update(str(key) for key in member.keys())
            status_source = None
            for key in ("statusText", "status_text", "status"):
                if member.get(key) is not None:
                    status_source = member.get(key)
                    break
            status = self._normalize_inverter_status(status_source)
            status_counts[status] = status_counts.get(status, 0) + 1

            connected = member.get("connected")
            if isinstance(connected, str):
                normalized_connected = connected.strip().lower()
                if normalized_connected in {"true", "1", "yes", "y"}:
                    connected = True
                elif normalized_connected in {"false", "0", "no", "n"}:
                    connected = False
                else:
                    connected = None
            elif isinstance(connected, (int, float)):
                connected = connected != 0
            else:
                connected = None
            if connected is None:
                if status == "normal":
                    connected = True
                elif status == "not_reporting":
                    connected = False
            if connected is True:
                connected_devices += 1
            elif connected is False:
                disconnected_devices += 1

            model_name = self._type_member_text(
                member, "model", "model_name", "part_number", "device_type"
            )
            if model_name:
                model_counts[model_name] = model_counts.get(model_name, 0) + 1
            firmware_version = self._type_member_text(
                member, "firmware_version", "sw_version", "software_version"
            )
            if firmware_version:
                firmware_counts[firmware_version] = (
                    firmware_counts.get(firmware_version, 0) + 1
                )

            parsed_last_report = None
            for key in (
                "last_report",
                "last_reported",
                "last_reported_at",
                "last-report",
            ):
                parsed_last_report = self._parse_inverter_last_report(member.get(key))
                if parsed_last_report is not None:
                    break
            if parsed_last_report is None:
                without_last_report_count += 1
                continue
            if latest_reported is None or parsed_last_report > latest_reported:
                latest_reported = parsed_last_report
                latest_reported_device = {
                    "name": self._summary_text(member.get("name")),
                    "serial_number": self._summary_text(member.get("serial_number")),
                    "status": self._summary_text(status_source),
                }

        unknown_connection_devices = max(
            0, total_devices - connected_devices - disconnected_devices
        )
        status_summary = (
            f"Normal {status_counts.get('normal', 0)} | "
            f"Warning {status_counts.get('warning', 0)} | "
            f"Error {status_counts.get('error', 0)} | "
            f"Not Reporting {status_counts.get('not_reporting', 0)} | "
            f"Unknown {status_counts.get('unknown', 0)}"
            if total_devices > 0
            else None
        )
        if latest_reported is None and isinstance(dashboard_envoy, dict):
            fallback_last = None
            for key in ("last_report", "last_interval_end_date"):
                fallback_last = self._parse_inverter_last_report(
                    dashboard_envoy.get(key)
                )
                if fallback_last is not None:
                    break
            if fallback_last is not None:
                latest_reported = fallback_last
                latest_reported_device = {
                    "name": self._summary_text(dashboard_envoy.get("name"))
                    or "IQ Gateway",
                    "serial_number": self._summary_text(
                        dashboard_envoy.get("serial_number")
                    ),
                    "status": self._summary_text(
                        dashboard_envoy.get("statusText")
                        if dashboard_envoy.get("statusText") is not None
                        else dashboard_envoy.get("status")
                    ),
                }
        return {
            "total_devices": total_devices,
            "connected_devices": connected_devices,
            "disconnected_devices": disconnected_devices,
            "unknown_connection_devices": unknown_connection_devices,
            "without_last_report_count": without_last_report_count,
            "status_counts": status_counts,
            "status_summary": status_summary,
            "model_counts": model_counts,
            "model_summary": self._format_inverter_model_summary(model_counts),
            "firmware_counts": firmware_counts,
            "firmware_summary": self._format_inverter_model_summary(firmware_counts),
            "ip_address": ip_address,
            "data_update_pending": self.inventory_state.gateway_data_update_pending,
            "latest_reported": latest_reported,
            "latest_reported_utc": (
                latest_reported.isoformat() if latest_reported is not None else None
            ),
            "latest_reported_device": latest_reported_device,
            "property_keys": sorted(property_keys),
            **self.gateway_phase_map_summary(),
        }

    def _build_microinverter_inventory_summary(self) -> dict[str, object]:
        bucket = self.type_bucket("microinverter") or {}
        members = bucket.get("devices")
        safe_members = (
            [dict(item) for item in members if isinstance(item, dict)]
            if isinstance(members, list)
            else []
        )
        status_counts_raw = bucket.get("status_counts")
        status_counts: dict[str, int] = {}
        has_status_counts = isinstance(status_counts_raw, dict)
        if isinstance(status_counts_raw, dict):
            for key in (
                "total",
                "normal",
                "warning",
                "error",
                "not_reporting",
                "unknown",
            ):
                try:
                    status_counts[key] = int(status_counts_raw.get(key, 0) or 0)
                except Exception:
                    status_counts[key] = 0
        try:
            total_inverters = int(str(bucket.get("count", len(safe_members)) or 0))
        except Exception:
            total_inverters = len(safe_members)
        if status_counts.get("total", 0) > 0:
            total_inverters = max(total_inverters, int(status_counts.get("total", 0)))
        not_reporting = max(0, int(status_counts.get("not_reporting", 0)))
        unknown = max(0, int(status_counts.get("unknown", 0)))
        if not has_status_counts:
            unknown = total_inverters
        elif (
            total_inverters > 0
            and int(status_counts.get("total", 0) or 0) <= 0
            and max(
                0,
                int(status_counts.get("normal", 0) or 0)
                + int(status_counts.get("warning", 0) or 0)
                + int(status_counts.get("error", 0) or 0)
                + not_reporting
                + unknown,
            )
            == 0
        ):
            unknown = total_inverters
        known_status_total = not_reporting + unknown
        if known_status_total > total_inverters:
            unknown = max(0, unknown - (known_status_total - total_inverters))
        reporting = max(0, total_inverters - not_reporting - unknown)
        latest_reported = self._parse_inverter_last_report(
            bucket.get("latest_reported_utc")
            if bucket.get("latest_reported_utc") is not None
            else bucket.get("latest_reported")
        )
        latest_device_value = bucket.get("latest_reported_device")
        latest_reported_device = (
            dict(latest_device_value) if isinstance(latest_device_value, dict) else None
        )
        for member in safe_members:
            parsed_last = None
            for key in (
                "last_report",
                "last_reported",
                "last_reported_at",
                "last-report",
            ):
                parsed_last = self._parse_inverter_last_report(member.get(key))
                if parsed_last is not None:
                    break
            if parsed_last is None:
                continue
            if latest_reported is None or parsed_last > latest_reported:
                latest_reported = parsed_last
                latest_reported_device = {
                    "serial_number": self._summary_text(member.get("serial_number")),
                    "name": self._summary_text(member.get("name")),
                    "status": self._summary_text(
                        member.get("statusText")
                        if member.get("statusText") is not None
                        else member.get("status")
                    ),
                }
        snapshot: dict[str, object] = {
            "total_inverters": total_inverters,
            "reporting_inverters": reporting,
            "not_reporting_inverters": not_reporting,
            "unknown_inverters": unknown,
            "status_counts": status_counts,
            "status_summary": bucket.get("status_summary"),
            "model_summary": bucket.get("model_summary"),
            "firmware_summary": bucket.get("firmware_summary"),
            "array_summary": bucket.get("array_summary"),
            "panel_info": (
                dict(panel_info)
                if isinstance(panel_info := bucket.get("panel_info"), dict)
                else None
            ),
            "status_type_counts": (
                dict(status_types)
                if isinstance(status_types := bucket.get("status_type_counts"), dict)
                else None
            ),
            "latest_reported": latest_reported,
            "latest_reported_utc": (
                latest_reported.isoformat() if latest_reported is not None else None
            ),
            "latest_reported_device": latest_reported_device,
            "production_start_date": bucket.get("production_start_date"),
            "production_end_date": bucket.get("production_end_date"),
        }
        connectivity_state = bucket.get("connectivity_state")
        if not isinstance(connectivity_state, str) or not connectivity_state.strip():
            connectivity_state = "degraded"
            if total_inverters <= 0:
                connectivity_state = None
            elif reporting >= total_inverters:
                connectivity_state = "online"
            elif reporting == 0 and not_reporting > 0:
                connectivity_state = "offline"
            elif reporting > 0 and reporting < total_inverters:
                connectivity_state = "degraded"
            else:
                connectivity_state = "unknown"
        snapshot["connectivity_state"] = connectivity_state
        return snapshot

    def _build_heatpump_inventory_summary(self) -> dict[str, object]:
        bucket = self.type_bucket("heatpump") or {}
        members = bucket.get("devices")
        safe_members = (
            [dict(item) for item in members if isinstance(item, dict)]
            if isinstance(members, list)
            else []
        )
        status_counts_raw = bucket.get("status_counts")
        status_counts: dict[str, int] | None = None
        if isinstance(status_counts_raw, dict):
            parsed_counts = {
                "total": 0,
                "normal": 0,
                "warning": 0,
                "error": 0,
                "not_reporting": 0,
                "unknown": 0,
            }
            try:
                for key in parsed_counts:
                    parsed_counts[key] = int(status_counts_raw.get(key, 0) or 0)
                status_counts = parsed_counts
            except Exception:
                status_counts = None
        if status_counts is None:
            status_counts = {
                "total": len(safe_members),
                "normal": 0,
                "warning": 0,
                "error": 0,
                "not_reporting": 0,
                "unknown": 0,
            }
            for member in safe_members:
                status_key = self._normalize_inverter_status(
                    self._heatpump_status_text(member)
                )
                status_counts[status_key] = int(status_counts.get(status_key, 0)) + 1
        try:
            total_devices = int(str(bucket.get("count", len(safe_members)) or 0))
        except Exception:
            total_devices = len(safe_members)
        total_devices = max(total_devices, len(safe_members))
        status_counts["total"] = max(
            int(status_counts.get("total", 0) or 0), total_devices
        )
        latest_reported = self._parse_inverter_last_report(
            bucket.get("latest_reported_utc")
            if bucket.get("latest_reported_utc") is not None
            else bucket.get("latest_reported")
        )
        latest_device_value = bucket.get("latest_reported_device")
        latest_reported_device = (
            dict(latest_device_value) if isinstance(latest_device_value, dict) else None
        )
        without_last_report_count = 0
        if latest_reported is None:
            for member in safe_members:
                member_last = None
                for key in (
                    "last_report",
                    "last_reported",
                    "last_reported_at",
                    "last-report",
                ):
                    member_last = self._parse_inverter_last_report(member.get(key))
                    if member_last is not None:
                        break
                if member_last is None:
                    without_last_report_count += 1
                    continue
                if latest_reported is None or member_last > latest_reported:
                    latest_reported = member_last
                    latest_reported_device = {
                        "device_type": self._heatpump_member_device_type(member),
                        "name": self._summary_text(member.get("name")),
                        "device_uid": self._type_member_text(
                            member, "device_uid", "device-uid", "uid"
                        ),
                        "status": self._heatpump_status_text(member),
                    }
        overall_status_text = self._summary_text(bucket.get("overall_status_text"))
        if not overall_status_text:
            for member in safe_members:
                if self._heatpump_member_device_type(member) != "HEAT_PUMP":
                    continue
                overall_status_text = self._heatpump_status_text(member)
                if overall_status_text:
                    break
        if not overall_status_text:
            overall_status_text = self._heatpump_worst_status_text(status_counts)
        device_type_counts: dict[str, int] = {}
        raw_device_type_counts = bucket.get("device_type_counts")
        if isinstance(raw_device_type_counts, dict):
            for key, value in raw_device_type_counts.items():
                if key is None:
                    continue
                try:
                    count = int(value)
                except Exception:
                    continue
                if count > 0:
                    device_type_counts[str(key)] = count
        else:
            for member in safe_members:
                device_type = self._heatpump_member_device_type(member) or "UNKNOWN"
                device_type_counts[device_type] = (
                    device_type_counts.get(device_type, 0) + 1
                )
        status_summary = bucket.get("status_summary")
        if not isinstance(status_summary, str) or not status_summary.strip():
            status_summary = self._format_inverter_status_summary(status_counts)
        hems_last_success_utc = getattr(self, "_hems_devices_last_success_utc", None)
        if not isinstance(hems_last_success_utc, datetime):
            hems_last_success_utc = None
        hems_last_success_mono = getattr(self, "_hems_devices_last_success_mono", None)
        hems_last_success_age_s: float | None = None
        if isinstance(hems_last_success_mono, (int, float)):
            age = time.monotonic() - float(hems_last_success_mono)
            if age >= 0:
                hems_last_success_age_s = round(age, 1)
        return {
            "total_devices": total_devices,
            "members": safe_members,
            "status_counts": status_counts,
            "status_summary": status_summary,
            "device_type_counts": device_type_counts,
            "model_summary": bucket.get("model_summary"),
            "firmware_summary": bucket.get("firmware_summary"),
            "latest_reported": latest_reported,
            "latest_reported_utc": (
                latest_reported.isoformat() if latest_reported is not None else None
            ),
            "latest_reported_device": latest_reported_device,
            "without_last_report_count": without_last_report_count,
            "overall_status_text": overall_status_text,
            "hems_data_stale": bool(getattr(self, "_hems_devices_using_stale", False)),
            "hems_last_success_utc": (
                hems_last_success_utc.isoformat()
                if hems_last_success_utc is not None
                else None
            ),
            "hems_last_success_age_s": hems_last_success_age_s,
        }

    def _build_heatpump_type_summaries(self) -> dict[str, dict[str, object]]:
        snapshot = self._build_heatpump_inventory_summary()
        raw_members = snapshot.get("members")
        members = (
            [member for member in raw_members if isinstance(member, dict)]
            if isinstance(raw_members, list)
            else []
        )
        summaries: dict[str, dict[str, object]] = {}
        device_types: set[str] = set()
        for member in members:
            device_type = self._heatpump_member_device_type(member)
            if device_type:
                device_types.add(device_type)
        for device_type in sorted(device_types):
            type_members = [
                member
                for member in members
                if self._heatpump_member_device_type(member) == device_type
            ]
            counts = {
                "total": len(type_members),
                "normal": 0,
                "warning": 0,
                "error": 0,
                "not_reporting": 0,
                "unknown": 0,
            }
            latest_reported: datetime | None = None
            latest_device: dict[str, object] | None = None
            status_texts: list[str] = []
            for member in type_members:
                status_text = self._heatpump_status_text(member)
                if status_text:
                    status_texts.append(status_text)
                status_key = self._normalize_inverter_status(status_text)
                counts[status_key] = int(counts.get(status_key, 0)) + 1
                parsed_last = None
                for key in (
                    "last_report",
                    "last_reported",
                    "last_reported_at",
                    "last-report",
                ):
                    parsed_last = self._parse_inverter_last_report(member.get(key))
                    if parsed_last is not None:
                        break
                if parsed_last is not None and (
                    latest_reported is None or parsed_last > latest_reported
                ):
                    latest_reported = parsed_last
                    latest_device = {
                        "name": self._summary_text(member.get("name")),
                        "device_uid": self._type_member_text(
                            member, "device_uid", "device-uid", "uid"
                        ),
                        "status": status_text,
                    }
            unique_statuses = list(dict.fromkeys(status_texts))
            native_status: str | None
            if len(unique_statuses) == 1:
                native_status = unique_statuses[0]
            else:
                native_status = self._heatpump_worst_status_text(counts)
            summaries[device_type] = {
                "device_type": device_type,
                "members": type_members,
                "member_count": len(type_members),
                "status_counts": counts,
                "status_summary": self._format_inverter_status_summary(counts),
                "native_status": native_status,
                "latest_reported": latest_reported,
                "latest_reported_utc": (
                    latest_reported.isoformat() if latest_reported is not None else None
                ),
                "latest_reported_device": latest_device,
                "hems_data_stale": snapshot.get("hems_data_stale"),
                "hems_last_success_utc": snapshot.get("hems_last_success_utc"),
                "hems_last_success_age_s": snapshot.get("hems_last_success_age_s"),
            }
        return summaries

    def _invalidate_device_metadata(self) -> None:
        """Invalidate presentation dependencies independently of inventory TTLs."""

        view = getattr(self.coordinator, "inventory_view", None)
        invalidate_metadata = getattr(view, "invalidate_device_metadata", None)
        if callable(invalidate_metadata):
            invalidate_metadata()

    @_typed_callback
    def _rebuild_inventory_summary_caches(self) -> None:
        self._invalidate_device_metadata()
        gateway_source = self._gateway_inventory_summary_marker()
        micro_source = self._microinverter_inventory_summary_marker()
        heatpump_source = self._heatpump_inventory_summary_marker()
        router_source = self._gateway_iq_energy_router_records_marker()
        updates: dict[str, object] = {}

        if gateway_source != self._gateway_inventory_summary_source:
            updates["_gateway_inventory_summary_cache"] = (
                self._build_gateway_inventory_summary()
            )
            updates["_gateway_inventory_summary_source"] = gateway_source

        if micro_source != self._microinverter_inventory_summary_source:
            updates["_microinverter_inventory_summary_cache"] = (
                self._build_microinverter_inventory_summary()
            )
            updates["_microinverter_inventory_summary_source"] = micro_source

        if heatpump_source != self._heatpump_inventory_summary_source:
            updates["_heatpump_inventory_summary_cache"] = (
                self._build_heatpump_inventory_summary()
            )
            updates["_heatpump_inventory_summary_source"] = heatpump_source

        if heatpump_source != self._heatpump_type_summaries_source:
            updates["_heatpump_type_summaries_cache"] = (
                self._build_heatpump_type_summaries()
            )
            updates["_heatpump_type_summaries_source"] = heatpump_source

        if router_source != self._gateway_iq_energy_router_records_source:
            router_records = self._gateway_iq_energy_router_summary_records(
                self.gateway_iq_energy_router_records()
            )
            updates["_gateway_iq_energy_router_records_cache"] = router_records
            updates["_gateway_iq_energy_router_records_source"] = router_source
            updates["_gateway_iq_energy_router_records_by_key_cache"] = {
                record["key"]: record
                for record in router_records
                if isinstance(record, dict) and isinstance(record.get("key"), str)
            }

        if updates:
            self._update_shared_state(**updates)

    async def _async_refresh_devices_inventory(self, *, force: bool = False) -> None:
        async with self._devices_inventory_lock:
            if not self.coordinator.runtime_active:
                raise asyncio.CancelledError
            await self._async_read_devices_inventory(force=force)

    async def _async_read_devices_inventory(self, *, force: bool) -> None:
        now = time.monotonic()
        await self._async_refresh_gateway_phase_map(force=force)
        family = "inventory_topology"
        if not self.health.endpoint_family_should_run(family, force=force):
            return
        if not force and self._devices_inventory_cache_until:
            if now < self._devices_inventory_cache_until:
                await self._async_refresh_gateway_today(now)
                return
        fetcher = getattr(self.client, "devices_inventory", None)
        if not callable(fetcher):
            return
        try:
            with runtime_read_scope(lambda: self.coordinator.runtime_active):
                payload = await self._async_call_refreshable_fetcher(
                    fetcher, force=force
                )
        except Exception as err:  # noqa: BLE001
            self.health.note_endpoint_family_failure(family, err)
            return
        override = getattr(self.coordinator, "__dict__", {}).get(
            "_parse_devices_inventory_payload"
        )
        gateway_claims: dict[str, bool] = {}
        if callable(override):
            valid, grouped, ordered = override(payload)
        else:
            valid, grouped, ordered = self._parse_devices_inventory_payload(
                payload, gateway_claims=gateway_claims
            )
        if not valid:
            self.health.note_endpoint_family_failure(
                family, ValueError("Device inventory payload shape was invalid")
            )
            return
        # A partial response can retain old gateway members for display only.
        self._gateway_today_eligible = bool(grouped.get("envoy", {}).get("devices"))
        gateway_inventory_ready = self.gateway_inventory_ready
        self._dashboard_inventory_observed = True
        router_groups = [
            {"gateway": self._redact_battery_payload(group["gateway"])}
            for group in self._legacy_hems_devices_groups(payload, strict=True)
            if "gateway" in group
        ]
        router_inventory_changed = router_groups != self._dashboard_router_groups
        if router_inventory_changed:
            self._dashboard_router_groups = router_groups
        self._gateway_inventory_observed |= "envoy" in grouped
        if "envoy" in grouped:
            self._gateway_inventory_verified_until = now + DEVICES_INVENTORY_CACHE_TTL
        gateway_inventory_empty = (
            not bool(grouped["envoy"].get("devices"))
            if "envoy" in grouped
            else self._gateway_inventory_empty
        )
        unverified = (
            self._unverified_gateway_serials
            - {serial for serial, usable in gateway_claims.items() if usable}
        ) | {serial for serial, usable in gateway_claims.items() if not usable}
        gateway_verification_changed = (
            unverified != self._unverified_gateway_serials
            or gateway_inventory_empty != self._gateway_inventory_empty
        )
        self._unverified_gateway_serials = unverified
        self._gateway_inventory_empty = gateway_inventory_empty
        summary = self._debug_devices_inventory_summary(grouped, ordered)
        has_active_members = False
        for bucket in grouped.values():
            try:
                if int(bucket.get("count", 0)) > 0:
                    has_active_members = True
                    break
            except Exception:
                continue
        self._explicit_empty_evse_inventory = (
            has_active_members and self._dashboard_confirms_empty_evse(payload)
        )
        if has_active_members:
            if "envoy" not in grouped and (
                previous_envoys := self._summary_type_bucket_source("envoy")
            ):
                grouped = {**grouped, "envoy": previous_envoys}
                ordered = [*ordered, "envoy"]
            # Once observed, the dedicated inventory owns the whole inverter
            # list, including an authoritative empty response.
            if self.include_inverters and self._inverter_inventory_ready:
                grouped.pop("microinverter", None)
                ordered = [key for key in ordered if key != "microinverter"]
                if inverters := self._summary_type_bucket_source("microinverter"):
                    grouped["microinverter"] = inverters
                    ordered.append("microinverter")
            self._set_type_device_buckets(grouped, ordered)
            redacted_payload = self._redact_battery_payload(payload)
            self._set_shared_state_attr(
                "_devices_inventory_payload",
                (
                    redacted_payload
                    if isinstance(redacted_payload, dict)
                    else {"value": redacted_payload}
                ),
            )
        self.coordinator.discovery_snapshot.remember_gateway_router_identities()
        if has_active_members:
            self._merge_heatpump_type_bucket()
        elif router_inventory_changed:
            self._refresh_cached_topology()
        if grouped and not has_active_members:
            _LOGGER.debug(
                "Device inventory refresh returned no active members; keeping previous type mapping: %s",
                redact_text(summary, site_ids=(self.site_id,)),
            )
            self._devices_inventory_cache_until = now + DEVICES_INVENTORY_CACHE_TTL
        else:
            self._set_shared_state_attr(
                "_devices_inventory_cache_until", now + DEVICES_INVENTORY_CACHE_TTL
            )
            self._debug_log_summary_if_changed(
                "devices_inventory",
                "Device inventory discovery summary",
                summary,
            )
        self.health.note_endpoint_family_success(family)
        if (
            gateway_verification_changed
            or gateway_inventory_ready != self.gateway_inventory_ready
        ):
            self.coordinator.publish_runtime_state_update("inventory")

        if (
            not self._gateway_today_eligible
            or not self.coordinator.inventory_view.has_type_for_entities("envoy")
        ):
            self.inventory_state.set_gateway_data_update_pending(
                None, refresh_after=0.0
            )
        else:
            # Cold discovery runs device inventory before HEMS. Let that stage
            # identify a heat pump before deciding whether to request today.
            self._gateway_today_waiting_for_hems = (
                not self._hems_inventory_ready and self.hems_devices_refresh_due()
            )
            if not self._gateway_today_waiting_for_hems:
                await self._async_refresh_gateway_today(now)

    def devices_inventory_refresh_due(self, *, force: bool = False) -> bool:
        now = time.monotonic()
        phase_map_due = self.gateway_phase_map_refresh_due(force=force)
        if not self.health.endpoint_family_should_run(
            "inventory_topology", force=force
        ):
            return phase_map_due
        if not force and self._devices_inventory_cache_until:
            if now < self._devices_inventory_cache_until:
                return phase_map_due or self._gateway_today_due(now)
        fetcher = getattr(self.client, "devices_inventory", None)
        return phase_map_due or callable(fetcher)

    async def _async_refresh_hems_devices(self, *, force: bool = False) -> None:
        async with self._hems_devices_lock:
            if self.coordinator.runtime_active:
                await self._async_read_hems_devices(force=force)
                if self._gateway_today_waiting_for_hems:
                    self._gateway_today_waiting_for_hems = False
                    await self._async_refresh_gateway_today(time.monotonic())

    async def _async_read_hems_devices(self, *, force: bool) -> None:
        coord = self.coordinator
        if not coord._heatpump_hems_polling_enabled():
            self._mark_hems_inventory_polling_disabled()
            coord._clear_disabled_heatpump_hems_auth_state()
            return
        now = time.monotonic()
        cache_ttl = self._hems_devices_cache_ttl_s()
        family = HEMS_INVENTORY_ENDPOINT_FAMILY
        previous_payload = getattr(self, "_hems_devices_payload", None)
        if self.auth.skip_hems_polling_due_to_auth_circuit(endpoint="hems_devices"):
            self._mark_hems_devices_auth_backoff(
                now=now,
                cache_ttl=cache_ttl,
                previous_payload=previous_payload,
            )
            return
        if not self.health.endpoint_family_should_run(family):
            if previous_payload is not None and coord._endpoint_family_can_use_stale(
                family
            ):
                self._update_shared_state(
                    _hems_devices_payload=previous_payload,
                    _hems_devices_using_stale=True,
                    _hems_inventory_ready=True,
                    _hems_devices_cache_until=(
                        coord._endpoint_family_next_retry_mono(family)
                        or now + cache_ttl
                    ),
                )
                self._merge_heatpump_type_bucket()
                self._debug_log_summary_if_changed(
                    "hems_inventory",
                    "HEMS discovery summary",
                    self._debug_hems_inventory_summary(),
                )
            return
        if not force and self._hems_devices_cache_until:
            if now < self._hems_devices_cache_until:
                return
        await coord.heatpump_runtime.async_refresh_hems_support_preflight(force=force)
        if self.auth.skip_hems_polling_due_to_auth_circuit(endpoint="hems_devices"):
            self._mark_hems_devices_auth_backoff(
                now=now,
                cache_ttl=cache_ttl,
                previous_payload=previous_payload,
            )
            return
        if getattr(self.client, "hems_site_supported", None) is False:
            self._update_shared_state(
                _hems_devices_payload=None,
                _hems_devices_using_stale=False,
                _hems_inventory_ready=True,
            )
            self._merge_heatpump_type_bucket()
            self._set_shared_state_attr("_hems_devices_cache_until", now + cache_ttl)
            self._debug_log_summary_if_changed(
                "hems_inventory",
                "HEMS discovery summary",
                self._debug_hems_inventory_summary(),
            )
            return
        fetcher = getattr(self.client, "hems_devices", None)
        if not callable(fetcher):
            return

        stale_allowed = False
        if previous_payload is not None:
            last_success = getattr(self, "_hems_devices_last_success_mono", None)
            if isinstance(last_success, (int, float)):
                stale_allowed = now - float(last_success) <= HEMS_DEVICES_STALE_AFTER_S

        try:
            payload = await fetcher(refresh_data=force)
        except Exception as err:  # noqa: BLE001
            if self.auth.note_hems_auth_failure(err, endpoint="hems_devices"):
                self._mark_hems_devices_auth_backoff(
                    now=now,
                    cache_ttl=cache_ttl,
                    previous_payload=previous_payload,
                )
                return
            if getattr(self.client, "hems_site_supported", None) is not False:
                self.health.note_endpoint_family_failure(family, err)
            _LOGGER.debug(
                "HEMS device inventory fetch failed: %s",
                redact_text(err, site_ids=(self.site_id,)),
            )
            if getattr(self.client, "hems_site_supported", None) is False:
                self._update_shared_state(
                    _hems_devices_payload=None,
                    _hems_devices_using_stale=False,
                    _hems_inventory_ready=True,
                    _hems_devices_cache_until=now + cache_ttl,
                )
            elif stale_allowed:
                # A short stale window avoids removing heat-pump entities during
                # cloud blips.
                self._update_shared_state(
                    _hems_devices_payload=previous_payload,
                    _hems_devices_using_stale=True,
                    _hems_inventory_ready=True,
                    _hems_devices_cache_until=now + cache_ttl,
                )
            else:
                self._update_shared_state(
                    _hems_devices_payload=None,
                    _hems_devices_using_stale=False,
                    _hems_inventory_ready=False,
                    _hems_devices_cache_until=now + cache_ttl,
                )
            self._merge_heatpump_type_bucket()
            self._debug_log_summary_if_changed(
                "hems_inventory",
                "HEMS discovery summary",
                self._debug_hems_inventory_summary(),
            )
            return

        if not isinstance(payload, dict):
            if getattr(self.client, "hems_site_supported", None) is False:
                self._update_shared_state(
                    _hems_devices_payload=None,
                    _hems_devices_using_stale=False,
                    _hems_inventory_ready=True,
                )
                self._merge_heatpump_type_bucket()
                self._set_shared_state_attr(
                    "_hems_devices_cache_until", now + cache_ttl
                )
                self._debug_log_summary_if_changed(
                    "hems_inventory",
                    "HEMS discovery summary",
                    self._debug_hems_inventory_summary(),
                )
                return
            if stale_allowed:
                self.health.note_endpoint_family_failure(
                    family,
                    OptionalEndpointUnavailable("HEMS device inventory unavailable"),
                )
                self._update_shared_state(
                    _hems_devices_payload=previous_payload,
                    _hems_devices_using_stale=True,
                    _hems_inventory_ready=True,
                )
                self._merge_heatpump_type_bucket()
                self._set_shared_state_attr(
                    "_hems_devices_cache_until", now + cache_ttl
                )
                self._debug_log_summary_if_changed(
                    "hems_inventory",
                    "HEMS discovery summary",
                    self._debug_hems_inventory_summary(),
                )
                return
            self.health.note_endpoint_family_failure(
                family,
                OptionalEndpointUnavailable("HEMS device inventory unavailable"),
            )
            self._update_shared_state(
                _hems_devices_payload=None,
                _hems_devices_using_stale=False,
                _hems_inventory_ready=False,
            )
            self._merge_heatpump_type_bucket()
            self._set_shared_state_attr("_hems_devices_cache_until", now + cache_ttl)
            self._debug_log_summary_if_changed(
                "hems_inventory",
                "HEMS discovery summary",
                self._debug_hems_inventory_summary(),
            )
            return

        redacted_payload = self._redact_battery_payload(payload)
        if isinstance(redacted_payload, dict):
            self._set_shared_state_attr("_hems_devices_payload", redacted_payload)
        else:
            self._set_shared_state_attr(
                "_hems_devices_payload", {"value": redacted_payload}
            )
        self._update_shared_state(
            _hems_devices_last_success_mono=now,
            _hems_devices_last_success_utc=dt_util.utcnow(),
            _hems_devices_using_stale=False,
            _hems_inventory_ready=True,
        )
        coord.discovery_snapshot.remember_gateway_router_identities()
        self._merge_heatpump_type_bucket()
        self._set_shared_state_attr("_hems_devices_cache_until", now + cache_ttl)
        self.auth.note_hems_auth_success(endpoint="hems_devices")
        self.health.note_endpoint_family_success(family)
        self._debug_log_summary_if_changed(
            "hems_inventory",
            "HEMS discovery summary",
            self._debug_hems_inventory_summary(),
        )

    def _mark_hems_devices_auth_backoff(
        self,
        *,
        now: float,
        cache_ttl: float,
        previous_payload: object,
    ) -> None:
        """Keep HEMS inventory stale while the coordinator auth circuit is open."""

        coord = self.coordinator
        self._hems_devices_auth_backoff_until = (
            getattr(coord, "_hems_auth_backoff_until", None) or now + cache_ttl
        )
        self._update_shared_state(
            _hems_devices_payload=previous_payload,
            _hems_devices_using_stale=previous_payload is not None,
            _hems_inventory_ready=True,
            _hems_devices_cache_until=self._hems_devices_auth_backoff_until,
        )
        self._merge_heatpump_type_bucket()
        self._debug_log_summary_if_changed(
            "hems_inventory",
            "HEMS discovery summary",
            self._debug_hems_inventory_summary(),
        )

    def clear_hems_auth_backoff(self) -> None:
        """Release an inventory cache delay inherited from the shared auth pause."""

        if (
            self._hems_devices_auth_backoff_until is not None
            and self._hems_devices_cache_until == self._hems_devices_auth_backoff_until
        ):
            self._set_shared_state_attr("_hems_devices_cache_until", None)
        self._hems_devices_auth_backoff_until = None

    def _mark_hems_inventory_polling_disabled(self) -> None:
        """Discard Heat Pump HEMS inventory state when its group is disabled."""

        self._update_shared_state(
            _hems_devices_payload=None,
            _hems_devices_last_success_mono=None,
            _hems_devices_last_success_utc=None,
            _hems_devices_using_stale=False,
            _hems_inventory_ready=True,
            _hems_devices_cache_until=None,
        )
        self._merge_heatpump_type_bucket()

    def hems_devices_refresh_due(self, *, force: bool = False) -> bool:
        coord = self.coordinator
        if not coord._heatpump_hems_polling_enabled():
            return False
        now = time.monotonic()
        if not self.health.endpoint_family_should_run(HEMS_INVENTORY_ENDPOINT_FAMILY):
            return False
        if coord._hems_auth_circuit_active():
            return False
        if not force and self._hems_devices_cache_until:
            if now < self._hems_devices_cache_until:
                return False
        fetcher = getattr(self.client, "hems_devices", None)
        return callable(fetcher)

    def _system_dashboard_detail_records(
        self,
        payloads: Mapping[str, object],
        *source_types: str,
    ) -> list[dict[str, object]]:
        return system_dashboard_detail_records(dict(payloads), *source_types)

    def _system_dashboard_meter_kind(self, payload: dict[str, object]) -> str | None:
        meter_kind = system_dashboard_meter_kind(payload)
        return str(meter_kind) if meter_kind is not None else None

    def _system_dashboard_battery_detail_subset(
        self,
        payload: dict[str, object] | None,
    ) -> dict[str, object]:
        return system_dashboard_battery_detail_subset(payload)

    def _gateway_today_due(self, now: float) -> bool:
        """Use the scheduled heat-pump read when both consumers need today."""
        return (
            self._gateway_today_ready(now)
            and not self.coordinator.heatpump_runtime.site_today_read_due()
        )

    def _gateway_today_ready(self, now: float) -> bool:
        if now < max(
            self.site_today_retry_until,
            self.inventory_state.gateway_today_refresh_after,
        ):
            return False
        if not self._gateway_today_eligible:
            return False
        return self.coordinator.inventory_view.has_type_for_entities("envoy")

    def site_today_retry_source(
        self, *, inventory_due: bool
    ) -> Literal["heatpump", "inventory"] | None:
        """Identify which scheduled task can actually retry today."""
        now = time.monotonic()
        if now < self.site_today_retry_until:
            return None
        if self.coordinator.heatpump_runtime.site_today_read_due():
            return "heatpump"
        # A phase-map-only poll can run during inventory cooldown.
        if (
            inventory_due
            and self.health.endpoint_family_should_run("inventory_topology")
            and self._gateway_today_ready(now)
        ):
            return "inventory"
        return None

    @property
    def site_today_retry_until(self) -> float:
        """Share the persisted cooldown across all readers, including forced reads."""
        return self.coordinator.endpoint_family_next_retry_mono("site_today") or 0.0

    def site_today_read_blocked(self, now: float) -> bool:
        """Manual polling can bypass the per-poll budget but not a cooldown."""
        return now < self.site_today_retry_until or (
            self.site_today_retry_deferred
            and not self.coordinator.endpoint_manual_bypass_active()
        )

    def record_site_today_failure(self, err: Exception) -> None:
        """Keep a failed optional read independent of the device inventory."""
        # Keep application and authentication failures local to the caller.
        if (
            transient_read_error(err) or retry_after_delay(err) is not None
        ) and self.health.note_endpoint_family_failure("site_today", err):
            deadline = self.site_today_retry_until
        else:
            deadline = time.monotonic() + DEVICES_INVENTORY_CACHE_TTL
        self.inventory_state.set_gateway_data_update_pending(
            None, refresh_after=deadline
        )

    def record_site_today(self, payload: object, now: float) -> None:
        """Retain the top-level site update flag across all readers."""
        # A response already in flight cannot cancel a newer provider deadline.
        if now < self.site_today_retry_until:
            return
        self.health.note_endpoint_family_success("site_today")
        pending = payload.get("update_pending") if isinstance(payload, dict) else None
        self.inventory_state.set_gateway_data_update_pending(
            pending if isinstance(pending, bool) else None,
            refresh_after=now + DEVICES_INVENTORY_CACHE_TTL,
        )

    async def async_read_site_today(self, now: float) -> tuple[bool, object]:
        """Return whether the read ran and its payload, which may itself be absent."""
        if self.site_today_read_blocked(now):
            return False, None
        fetcher = getattr(self.client, "pv_system_today", None)
        if not callable(fetcher):
            self.inventory_state.set_gateway_data_update_pending(
                None, refresh_after=now + DEVICES_INVENTORY_CACHE_TTL
            )
            return False, None
        try:
            with runtime_read_scope(lambda: self.coordinator.runtime_active):
                payload = await fetcher(allow_reauth=False)
        except Exception as err:
            self.record_site_today_failure(err)
            raise
        self.record_site_today(payload, now)
        return True, payload

    async def _async_refresh_gateway_today(
        self, now: float, *, dashboard: bool = False
    ) -> str | None:
        if not dashboard and not self._gateway_today_due(now):
            return None
        try:
            _, payload = await self.async_read_site_today(now)
        except Exception as err:  # noqa: BLE001
            return err.__class__.__name__
        if dashboard and isinstance(payload, dict):
            self.inventory_state._gateway_today_connections = (
                self._normalize_today_connections(payload)
            )
        return None

    async def _async_refresh_system_dashboard(self, *, force: bool = False) -> None:
        coord = self.coordinator
        now = time.monotonic()
        family = "inventory_topology"
        if not self.health.endpoint_family_should_run(family, force=force):
            return
        if not force and self._system_dashboard_cache_until:
            if now < self._system_dashboard_cache_until:
                return
        tree_fetcher = getattr(self.client, "devices_tree", None)
        details_fetcher = getattr(self.client, "devices_details", None)
        if not callable(tree_fetcher) and not callable(details_fetcher):
            return

        tree_payload = getattr(self, "_system_dashboard_devices_tree_raw", None)
        first_error: Exception | None = None
        fetched_payload = False
        if callable(tree_fetcher):
            try:
                tree_payload = await tree_fetcher()
            except Exception as err:  # noqa: BLE001
                first_error = err
            else:
                if isinstance(tree_payload, dict):
                    fetched_payload = True

        details_payloads = (
            dict(getattr(self, "_system_dashboard_devices_details_raw", {}) or {})
            if isinstance(
                getattr(self, "_system_dashboard_devices_details_raw", {}), dict
            )
            else {}
        )
        detail_failures: dict[str, str] = {}
        if callable(details_fetcher):
            semaphore = asyncio.Semaphore(SYSTEM_DASHBOARD_DETAIL_CONCURRENCY)

            async def _fetch_detail(
                source_type: str,
            ) -> tuple[str, dict[str, object] | None, Exception | None]:
                async with semaphore:
                    try:
                        payload = await details_fetcher(source_type)
                    except Exception as err:  # noqa: BLE001
                        return source_type, None, err
                return source_type, payload if isinstance(payload, dict) else None, None

            detail_tasks: list[
                asyncio.Task[tuple[str, dict[str, object] | None, Exception | None]]
            ] = []
            async with asyncio.TaskGroup() as task_group:
                for source_type in SYSTEM_DASHBOARD_DIAGNOSTIC_TYPES:
                    detail_tasks.append(
                        task_group.create_task(
                            _fetch_detail(source_type),
                            name=f"{DOMAIN}_system_dashboard_detail_{source_type}",
                        )
                    )
            detail_results = [task.result() for task in detail_tasks]
            for source_type, payload, detail_error in detail_results:
                if detail_error is not None:
                    if first_error is None:
                        first_error = detail_error
                    detail_failures[source_type] = (
                        redact_text(detail_error, site_ids=(self.site_id,))
                        or detail_error.__class__.__name__
                    )
                    continue
                if payload is None:
                    continue
                fetched_payload = True
                canonical_type = self._system_dashboard_type_key(source_type)
                if not canonical_type:
                    continue
                details_payloads.setdefault(canonical_type, {})[source_type] = payload

        if coord.inventory_view.has_type(
            "envoy"
        ) and coord.inventory_view.has_type_for_entities("envoy"):
            if failure := await self._async_refresh_gateway_today(now, dashboard=True):
                detail_failures["today_connectivity"] = failure

        (
            type_summaries,
            hierarchy_summary,
            hierarchy_index,
        ) = self._build_system_dashboard_summaries(tree_payload, details_payloads)
        tree_raw = tree_payload if isinstance(tree_payload, dict) else None
        details_raw = {
            canonical_type: {
                str(source_type): dict(payload)
                for source_type, payload in payloads.items()
                if isinstance(payload, dict)
            }
            for canonical_type, payloads in details_payloads.items()
            if isinstance(payloads, dict)
        }
        self._update_shared_state(
            _system_dashboard_devices_tree_raw=tree_raw,
            _system_dashboard_devices_details_raw=details_raw,
        )
        if isinstance(tree_raw, dict):
            # Raw dashboard payloads are kept separately; diagnostics only
            # exposes redacted copies.
            redacted_tree = self._redact_battery_payload(tree_raw)
            tree_payload_out = (
                redacted_tree if isinstance(redacted_tree, dict) else None
            )
        else:
            tree_payload_out = None

        redacted_details: dict[str, dict[str, object]] = {}
        for (
            canonical_type,
            payloads_by_source,
        ) in details_raw.items():
            merged: dict[str, object] = {}
            for source_type, payload in payloads_by_source.items():
                redacted = self._redact_battery_payload(payload)
                merged[source_type] = cast(dict[str, object], redacted)
            redacted_details[canonical_type] = merged
        self._update_shared_state(
            _system_dashboard_devices_tree_payload=tree_payload_out,
            _system_dashboard_devices_details_payloads=redacted_details,
            _system_dashboard_detail_failures=detail_failures,
            _system_dashboard_type_summaries=type_summaries,
            _system_dashboard_hierarchy_summary=hierarchy_summary,
            _system_dashboard_hierarchy_index=hierarchy_index,
            _system_dashboard_cache_until=now + DEVICES_INVENTORY_CACHE_TTL,
        )
        self._debug_log_summary_if_changed(
            "system_dashboard",
            "System dashboard discovery summary",
            self._debug_system_dashboard_summary(
                self._system_dashboard_devices_tree_raw,
                self._system_dashboard_devices_details_raw,
                type_summaries,
                hierarchy_summary,
            ),
        )
        if fetched_payload or tree_raw is not None or details_raw:
            self.health.note_endpoint_family_success(family)
        elif first_error is not None:
            self.health.note_endpoint_family_failure(family, first_error)

    def _inverter_start_date(self) -> str | None:
        energy = getattr(self.coordinator, "energy", None)
        site_energy_meta = getattr(energy, "_site_energy_meta", None)
        start_date = resolve_inverter_start_date(
            site_energy_meta, self._coordinator_backed_attr("_inverter_data")
        )
        return str(start_date) if start_date is not None else None

    _format_inverter_model_summary = staticmethod(_format_inverter_model_summary)

    @staticmethod
    def _format_inverter_status_summary(summary_counts: dict[str, int]) -> str:
        normal = int(summary_counts.get("normal", 0))
        warning = int(summary_counts.get("warning", 0))
        error = int(summary_counts.get("error", 0))
        not_reporting = int(summary_counts.get("not_reporting", 0))
        summary = (
            f"Normal {normal} | Warning {warning} | "
            f"Error {error} | Not Reporting {not_reporting}"
        )
        unknown = int(summary_counts.get("unknown", 0))
        if unknown > 0:
            summary = f"{summary} | Unknown {unknown}"
        return summary

    @staticmethod
    def _normalize_inverter_status(value: object) -> str:
        if value is None:
            return "unknown"
        try:
            normalized = str(value).strip().lower().replace("-", "_").replace(" ", "_")
        except Exception:
            return "unknown"
        if not normalized:
            return "unknown"
        if any(token in normalized for token in ("fault", "error", "critical")):
            return "error"
        if "warn" in normalized:
            return "warning"
        if any(
            token in normalized
            for token in ("not_reporting", "offline", "disconnected")
        ):
            return "not_reporting"
        if any(
            token in normalized
            for token in (
                "inactive",
                "unpaired",
                "not_paired",
                "notpaired",
                "deactivated",
                "decommissioned",
                "retired",
            )
        ):
            return "not_reporting"
        if any(token in normalized for token in ("pairing", "pending")):
            return "warning"
        if any(
            token in normalized
            for token in ("normal", "online", "connected", "ok", "recommended")
        ):
            return "normal"
        return "unknown"

    @staticmethod
    def _inverter_connectivity_state(summary_counts: dict[str, int]) -> str | None:
        total = int(summary_counts.get("total", 0))
        not_reporting = int(summary_counts.get("not_reporting", 0))
        unknown = int(summary_counts.get("unknown", 0))
        reporting = max(0, total - not_reporting - unknown)
        if total <= 0:
            return None
        if reporting >= total:
            return "online"
        if reporting == 0 and unknown > 0 and not_reporting <= 0:
            return "unknown"
        if reporting > 0:
            return "degraded"
        return "offline"

    @staticmethod
    def _parse_inverter_last_report(value: object) -> datetime | None:
        return parse_inverter_last_report(value)

    def _merge_microinverter_type_bucket(self) -> None:
        ready_before = bool(getattr(self, "_devices_inventory_ready", False))
        buckets = dict(getattr(self, "_type_device_buckets", {}) or {})
        ordered = list(getattr(self, "_type_device_order", []) or [])
        key = "microinverter"

        devices_out: list[dict[str, object]] = []
        for serial in self.iter_inverter_serials():
            payload = self.inverter_data(serial)
            if not isinstance(payload, dict):
                continue
            devices_out.append(
                {
                    "name": payload.get("name"),
                    "serial_number": payload.get("serial_number"),
                    "sku_id": payload.get("sku_id"),
                    "status": payload.get("status"),
                    "statusText": payload.get("status_text"),
                    "last_report": payload.get("last_report"),
                    "array_name": payload.get("array_name"),
                    "warranty_end_date": payload.get("warranty_end_date"),
                    "device_id": payload.get("device_id"),
                    "inverter_id": payload.get("inverter_id"),
                    "fw1": payload.get("fw1"),
                    "fw2": payload.get("fw2"),
                }
            )

        if devices_out:
            model_counts = dict(self._inverter_model_counts)
            model_summary = self._format_inverter_model_summary(model_counts)
            summary_counts = dict(self._inverter_summary_counts)
            status_counts = {
                "total": int(summary_counts.get("total", len(devices_out))),
                "normal": int(summary_counts.get("normal", 0)),
                "warning": int(summary_counts.get("warning", 0)),
                "error": int(summary_counts.get("error", 0)),
                "not_reporting": int(summary_counts.get("not_reporting", 0)),
                "unknown": int(summary_counts.get("unknown", 0)),
            }
            latest_reported: datetime | None = None
            latest_reported_device: dict[str, object] | None = None
            array_counts: dict[str, int] = {}
            firmware_counts: dict[str, int] = {}
            for member in devices_out:
                parsed_last = self._parse_inverter_last_report(
                    member.get("last_report")
                )
                if parsed_last is not None and (
                    latest_reported is None or parsed_last > latest_reported
                ):
                    latest_reported = parsed_last
                    latest_reported_device = {
                        "serial_number": member.get("serial_number"),
                        "name": member.get("name"),
                        "status": (
                            member.get("statusText")
                            if member.get("statusText") is not None
                            else member.get("status")
                        ),
                    }
                raw_array = member.get("array_name")
                if raw_array is not None:
                    try:
                        array_name = str(raw_array).strip()
                    except Exception:
                        array_name = ""
                    if array_name:
                        array_counts[array_name] = array_counts.get(array_name, 0) + 1
                raw_firmware = member.get("fw1") or member.get("fw2")
                if raw_firmware is not None:
                    try:
                        firmware = str(raw_firmware).strip()
                    except Exception:
                        firmware = ""
                    if firmware:
                        firmware_counts[firmware] = firmware_counts.get(firmware, 0) + 1
            array_summary = self._format_inverter_model_summary(array_counts)
            firmware_summary = self._format_inverter_model_summary(firmware_counts)
            buckets[key] = {
                "type_key": key,
                "type_label": "Microinverters",
                "count": len(devices_out),
                "devices": devices_out,
                "model_counts": model_counts,
                "model_summary": model_summary or "Microinverters",
                "status_counts": status_counts,
                "status_summary": self._format_inverter_status_summary(summary_counts),
                "connectivity_state": self._inverter_connectivity_state(status_counts),
                "reporting_count": max(
                    0,
                    int(status_counts.get("total", len(devices_out)))
                    - int(status_counts.get("not_reporting", 0))
                    - int(status_counts.get("unknown", 0)),
                ),
                "latest_reported_utc": (
                    latest_reported.isoformat() if latest_reported is not None else None
                ),
                "latest_reported_device": latest_reported_device,
                "array_counts": array_counts,
                "array_summary": array_summary,
                "firmware_counts": firmware_counts,
                "firmware_summary": firmware_summary,
            }
            panel_info = getattr(self, "_inverter_panel_info", None)
            if isinstance(panel_info, dict):
                buckets[key]["panel_info"] = dict(panel_info)
            production_payload = getattr(self, "_inverter_production_payload", None)
            if isinstance(production_payload, dict):
                start_date = self._normalize_iso_date(
                    production_payload.get("start_date")
                )
                end_date = self._normalize_iso_date(production_payload.get("end_date"))
                if start_date:
                    buckets[key]["production_start_date"] = start_date
                if end_date:
                    buckets[key]["production_end_date"] = end_date
            status_type_counts = getattr(self, "_inverter_status_type_counts", None)
            if isinstance(status_type_counts, dict) and status_type_counts:
                buckets[key]["status_type_counts"] = dict(status_type_counts)
            if key not in ordered:
                ordered.append(key)
        else:
            buckets.pop(key, None)
            ordered = [item for item in ordered if item != key]

        self._set_type_device_buckets(buckets, ordered)
        if not ready_before:
            self._devices_inventory_ready = False

    def _gateway_serials_for_inverter_telemetry(self) -> list[str]:
        """Return gateway serials without retaining any identifiers in diagnostics."""

        bucket = self.type_bucket("envoy") or {}
        members = bucket.get("devices")
        if not isinstance(members, list):
            return []
        serials: list[str] = []
        for member in members:
            if not isinstance(member, dict):
                continue
            serial = self._type_member_text(
                member, "serial_number", "serial_num", "serialNumber", "serial"
            )
            if serial:
                serials.append(serial)
        return list(dict.fromkeys(serials))

    async def _async_inverter_dashboard_inventory(
        self, inverters: list[dict[str, object]]
    ) -> list[dict[str, object]]:
        """Merge optional per-gateway dashboard inventory into legacy inventory."""

        family = "inverter_dashboard_inventory"
        cached = getattr(self, "_inverter_dashboard_inventory", None)
        cached_by_serial = dict(cached) if isinstance(cached, dict) else {}
        dashboard_health = self.coordinator._endpoint_family_state(family)
        if (
            dashboard_health.last_success_mono is not None
            and not self.coordinator._endpoint_family_can_use_stale(family)
        ):
            cached_by_serial = {}
        fetcher = getattr(self.client, "system_dashboard_envoy_inverters", None)
        gateway_serials = self._gateway_serials_for_inverter_telemetry()
        if not callable(fetcher) or not gateway_serials:
            dashboard_by_serial = cached_by_serial
        elif not self.health.endpoint_family_should_run(family):
            dashboard_by_serial = cached_by_serial
        else:
            results = await asyncio.gather(
                *(fetcher(serial) for serial in gateway_serials),
                return_exceptions=True,
            )
            first_error = next(
                (result for result in results if isinstance(result, Exception)), None
            )
            fresh_by_serial: dict[str, dict[str, object]] = {}
            valid_response_count = 0
            for result in results:
                if not isinstance(result, dict):
                    continue
                records = result.get("data")
                if not isinstance(records, list):
                    continue
                valid_response_count += 1
                for record in records:
                    if not isinstance(record, dict):
                        continue
                    serial = str(record.get("serial_number") or "").strip()
                    if serial:
                        # Device/parent IDs are not needed by entities and must not
                        # be retained in inventory diagnostics.
                        fresh_by_serial[serial] = {
                            key: record[key]
                            for key in (
                                "name",
                                "serial_number",
                                "status",
                                "sub_status",
                                "type",
                            )
                            if record.get(key) is not None
                        }
            if valid_response_count == len(gateway_serials):
                dashboard_by_serial = fresh_by_serial
                self.health.note_endpoint_family_success(family)
                self._set_shared_state_attr(
                    "_inverter_dashboard_inventory", dashboard_by_serial
                )
            else:
                error = first_error or ValueError(
                    "Dashboard inverter inventory was partially unavailable"
                )
                self.health.note_endpoint_family_failure(family, error)
                dashboard_by_serial = dict(cached_by_serial)
                dashboard_by_serial.update(fresh_by_serial)
                if valid_response_count:
                    self._set_shared_state_attr(
                        "_inverter_dashboard_inventory", dashboard_by_serial
                    )

        merged_by_serial: dict[str, dict[str, object]] = {}
        order: list[str] = []
        for item in inverters:
            serial = str(item.get("serial_number") or "").strip()
            if not serial:
                continue
            merged = dict(dashboard_by_serial.get(serial, {}))
            merged.update(item)
            merged_by_serial[serial] = merged
            order.append(serial)
        for serial, item in dashboard_by_serial.items():
            if serial in merged_by_serial:
                continue
            merged_by_serial[serial] = dict(item)
            order.append(serial)
        return [merged_by_serial[serial] for serial in order]

    @staticmethod
    def _inverter_parameter_value(value: object) -> object | None:
        """Normalize a dashboard reading without accepting containers or NaN."""

        if value is None or isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            number = float(value)
            return number if math.isfinite(number) else None
        if isinstance(value, str):
            text = value.strip()
            if not text or text.lower() in {"n/a", "na", "none", "null", "-"}:
                return None
            try:
                number = float(text)
            except ValueError:
                return text
            return number if math.isfinite(number) else None
        return None

    @classmethod
    def _inverter_parameter_rows(
        cls, payload: dict[str, object], parameter_id: str
    ) -> dict[str, tuple[object, object | None]]:
        """Extract latest per-serial values from observed parameter-view shapes."""

        rows = payload.get("intervals")
        if not isinstance(rows, list):
            rows = payload.get("data")
        if not isinstance(rows, list):
            return {}
        columns = payload.get("columns")
        column_records = (
            [item for item in columns if isinstance(item, dict)]
            if isinstance(columns, list)
            else []
        )
        out: dict[str, tuple[object, object | None]] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            sampled_at = next(
                (
                    row.get(key)
                    for key in ("timestamp", "date", "reported_at", "sampled_at")
                    if row.get(key) is not None
                ),
                None,
            )
            serial = str(
                row.get("serial_number")
                or row.get("serial_num")
                or row.get("device_serial")
                or ""
            ).strip()
            if serial and serial not in out:
                value = next(
                    (
                        row.get(key)
                        for key in (parameter_id, "value", "reading")
                        if row.get(key) is not None
                    ),
                    None,
                )
                normalized = cls._inverter_parameter_value(value)
                if normalized is not None:
                    out[serial] = (normalized, sampled_at)
            for column in column_records:
                column_serial = str(column.get("serial_number") or "").strip()
                if not column_serial or column_serial in out:
                    continue
                attribute = str(column.get("attribute_name") or "").strip()
                raw_value = row.get(attribute) if attribute else None
                if raw_value is None:
                    raw_value = row.get(column_serial)
                normalized = cls._inverter_parameter_value(raw_value)
                if normalized is not None:
                    out[column_serial] = (normalized, sampled_at)
        return out

    @staticmethod
    def _inverter_parameter_payload_is_valid(payload: object) -> bool:
        """Return whether a parameter response has an authoritative row list."""

        if not isinstance(payload, dict):
            return False
        return isinstance(payload.get("intervals"), list) or isinstance(
            payload.get("data"), list
        )

    @staticmethod
    def _inverter_parameter_has_more_pages(
        payload: dict[str, object], current_page: int
    ) -> bool | None:
        """Return explicit paging state, or ``None`` when the payload omits it."""

        metadata_records: list[Mapping[str, object]] = []
        for key in ("pagination", "paging", "meta"):
            metadata = payload.get(key)
            if isinstance(metadata, dict):
                metadata_records.append(metadata)
        metadata_records.append(payload)

        def _positive_int(value: object) -> int | None:
            if isinstance(value, int) and not isinstance(value, bool):
                return value if value > 0 else None
            if isinstance(value, str) and value.strip().isdigit():
                parsed = int(value.strip())
                return parsed if parsed > 0 else None
            return None

        def _first_positive_int(
            metadata: Mapping[str, object], keys: tuple[str, ...]
        ) -> int | None:
            for key in keys:
                parsed = _positive_int(metadata.get(key))
                if parsed is not None:
                    return parsed
            return None

        for metadata in metadata_records:
            for key in ("has_next", "has_next_page", "hasNext", "hasNextPage"):
                has_next = metadata.get(key)
                if isinstance(has_next, bool):
                    return has_next
            for key in ("next_page", "nextPage"):
                if key not in metadata:
                    continue
                next_page = metadata.get(key)
                if next_page in (None, False, ""):
                    return False
                parsed_next_page = _positive_int(next_page)
                if parsed_next_page is not None:
                    return parsed_next_page > current_page
            for key in (
                "total_pages",
                "totalPages",
                "last_page",
                "lastPage",
                "page_count",
                "pageCount",
            ):
                total_pages = _positive_int(metadata.get(key))
                if total_pages is not None:
                    return current_page < total_pages
            total = _first_positive_int(
                metadata,
                (
                    "total",
                    "total_count",
                    "totalCount",
                    "total_records",
                    "totalRecords",
                ),
            )
            per_page = _first_positive_int(
                metadata,
                ("per_page", "perPage", "page_size", "pageSize"),
            )
            response_page = _first_positive_int(
                metadata,
                ("page", "current_page", "currentPage"),
            )
            if total is not None and per_page is not None:
                page = response_page or current_page
                return page * per_page < total
        return None

    async def _async_fetch_complete_inverter_parameter(
        self,
        fetcher: Callable[..., Awaitable[object]],
        serials: list[str],
        parameter_id: str,
        *,
        per_page: int,
    ) -> InverterParameterFetchResult:
        """Fetch pages without discarding readings resolved before a failure."""

        requested_serials = set(serials)
        readings: dict[str, tuple[object, object | None]] = {}
        deadline = time.monotonic() + INVERTER_PARAMETER_REQUEST_TIMEOUT_S
        for page in range(1, INVERTER_PARAMETER_MAX_PAGES + 1):
            try:
                async with asyncio.timeout(max(0.0, deadline - time.monotonic())):
                    last_request = self._inverter_parameter_last_request_mono
                    if last_request is not None:
                        delay = INVERTER_PARAMETER_REQUEST_GAP_S - (
                            time.monotonic() - last_request
                        )
                        if delay > 0:
                            await asyncio.sleep(delay)
                    try:
                        payload = await fetcher(
                            serials,
                            parameter_id,
                            per_page=per_page,
                            page=page,
                        )
                    finally:
                        self._inverter_parameter_last_request_mono = time.monotonic()
            except Exception as err:  # noqa: BLE001 - retain completed serials
                if not readings:
                    raise
                return InverterParameterFetchResult(
                    readings,
                    frozenset(readings),
                    err,
                )
            if not self._inverter_parameter_payload_is_valid(payload):
                return InverterParameterFetchResult(
                    readings,
                    frozenset(readings),
                    ValueError(
                        f"Dashboard parameter response was invalid for {parameter_id}"
                    ),
                )
            assert isinstance(payload, dict)
            raw_rows = payload.get("intervals")
            if not isinstance(raw_rows, list):
                raw_rows = payload.get("data")
            assert isinstance(raw_rows, list)
            for serial, reading in self._inverter_parameter_rows(
                payload, parameter_id
            ).items():
                if serial in requested_serials:
                    # Pages are newest-first, so retain the first reading seen.
                    readings.setdefault(serial, reading)
            has_more_pages = self._inverter_parameter_has_more_pages(payload, page)
            if (
                requested_serials.issubset(readings)
                or has_more_pages is False
                or (has_more_pages is None and not raw_rows)
            ):
                return InverterParameterFetchResult(
                    readings,
                    frozenset(requested_serials),
                )
        return InverterParameterFetchResult(
            readings,
            frozenset(readings),
            ValueError(
                f"Dashboard parameter pagination limit reached for {parameter_id}"
            ),
        )

    @staticmethod
    def _inverter_parameter_snapshot_has_values(snapshot: object) -> bool:
        """Return whether a telemetry snapshot contains at least one reading."""

        return isinstance(snapshot, dict) and any(
            key not in {"parameter_ids", "sampled_at"} for key in snapshot
        )

    @classmethod
    def _remove_inverter_parameter(
        cls,
        telemetry_by_serial: dict[str, dict[str, object]],
        canonical: str,
        *,
        serials: frozenset[str] | None = None,
    ) -> None:
        """Remove one canonical reading and its metadata from every inverter."""

        for serial, snapshot in list(telemetry_by_serial.items()):
            if serials is not None and serial not in serials:
                continue
            snapshot.pop(canonical, None)
            for metadata_key in ("parameter_ids", "sampled_at"):
                metadata = snapshot.get(metadata_key)
                if not isinstance(metadata, dict):
                    continue
                metadata.pop(canonical, None)
                if not metadata:
                    snapshot.pop(metadata_key, None)
            if not cls._inverter_parameter_snapshot_has_values(snapshot):
                telemetry_by_serial.pop(serial, None)

    async def _async_refresh_inverter_parameter_telemetry(
        self, serials: list[str]
    ) -> dict[str, dict[str, object]]:
        """Refresh supported parameters in bulk, preserving stale optional data."""

        coord = self.coordinator
        await async_restore_inverter_telemetry_cooldown(coord)
        cached = getattr(self, "_inverter_parameter_telemetry", None)
        cached_items = cached.items() if isinstance(cached, dict) else ()
        cached_by_serial = {
            serial: {
                key: (
                    dict(item)
                    if key in {"parameter_ids", "sampled_at"} and isinstance(item, dict)
                    else item
                )
                for key, item in value.items()
            }
            for serial, value in cached_items
            if isinstance(serial, str) and isinstance(value, dict)
        }
        telemetry_family = "inverter_parameter_telemetry"
        telemetry_health = coord._endpoint_family_state(telemetry_family)
        freshness_raw = getattr(self, "_inverter_parameter_success_mono", None)
        freshness_by_serial: dict[str, dict[str, float]] = {}
        if isinstance(freshness_raw, dict):
            for key, value in freshness_raw.items():
                if isinstance(key, str) and isinstance(value, dict):
                    parsed_freshness = {
                        str(canonical): float(timestamp)
                        for canonical, timestamp in value.items()
                        if isinstance(canonical, str)
                        and isinstance(timestamp, (int, float))
                    }
                    if key in cached_by_serial and parsed_freshness:
                        freshness_by_serial[key] = parsed_freshness
                    continue
                # Accept the pre-4.1.1 parameter-wide shape during a live reload.
                if isinstance(key, str) and isinstance(value, (int, float)):
                    for serial, snapshot in cached_by_serial.items():
                        if key in snapshot:
                            freshness_by_serial.setdefault(serial, {})[key] = float(
                                value
                            )
        policy = coord._endpoint_family_policy(telemetry_family)
        stale_after_s = policy.stale_after_s if policy is not None else None
        now_mono = time.monotonic()
        cached_pairs = {
            (serial, canonical)
            for serial, snapshot in cached_by_serial.items()
            for canonical in snapshot
            if canonical not in {"parameter_ids", "sampled_at"}
        }
        stale_pairs: set[tuple[str, str]] = set()
        if isinstance(stale_after_s, (int, float)) and stale_after_s > 0:
            for serial, canonical in cached_pairs:
                last_success = freshness_by_serial.get(serial, {}).get(
                    canonical,
                    telemetry_health.last_success_mono,
                )
                parameter_stale_after = (
                    float(stale_after_s)
                    if canonical == "power"
                    else INVERTER_DIAGNOSTIC_STALE_AFTER_S
                )
                if (
                    last_success is not None
                    and now_mono - last_success > parameter_stale_after
                ):
                    stale_pairs.add((serial, canonical))
                    if canonical == "power":
                        self._expired_inverter_power[serial] = dt_util.utcnow()
            for serial, canonical in stale_pairs:
                self._remove_inverter_parameter(
                    cached_by_serial,
                    canonical,
                    serials=frozenset({serial}),
                )
                freshness_for_serial = freshness_by_serial.get(serial)
                if freshness_for_serial is not None:
                    freshness_for_serial.pop(canonical, None)
                    if not freshness_for_serial:
                        freshness_by_serial.pop(serial, None)
        if stale_pairs:
            self._update_shared_state(
                _inverter_parameter_telemetry=cached_by_serial,
                _inverter_parameter_success_mono=freshness_by_serial,
            )
            if isinstance(telemetry_health.degraded, bool):
                telemetry_health.degraded = True
                telemetry_health.cache_stale = True
                telemetry_health.using_cached_data = bool(cached_by_serial)
        if not serials:
            return cached_by_serial
        rate_limited = (
            telemetry_health.last_status == 429
            and telemetry_health.cooldown_active
            and coord._endpoint_family_wait_active(telemetry_family)
        )
        if rate_limited and not coord.endpoint_manual_bypass_active():
            return cached_by_serial

        master_fetcher = getattr(self.client, "system_dashboard_master_data", None)
        columns_fetcher = getattr(self.client, "system_dashboard_data_columns", None)
        parameter_ids = list(getattr(self, "_inverter_parameter_ids", None) or [])
        catalog_family = "inverter_parameter_catalog"
        if callable(master_fetcher) and self.health.endpoint_family_should_run(
            catalog_family
        ):
            try:
                master_payload = await master_fetcher()
            except Exception as err:  # noqa: BLE001
                self.health.note_endpoint_family_failure(catalog_family, err)
                if not coord._endpoint_family_can_use_stale(catalog_family):
                    parameter_ids = []
                    self._set_shared_state_attr("_inverter_parameter_ids", [])
            else:
                parameters = (
                    master_payload.get("parameters")
                    if isinstance(master_payload, dict)
                    else None
                )
                available: list[str] = []
                if isinstance(parameters, list):
                    for parameter in parameters:
                        if not isinstance(parameter, dict):
                            continue
                        parameter_id = str(parameter.get("id") or "").strip()
                        if parameter_id.lower() in INVERTER_PARAMETER_ALIASES:
                            available.append(parameter_id)
                if isinstance(master_payload, dict):
                    selected: list[str] = []
                    canonical_seen: set[str] = set()
                    for parameter_id in available:
                        canonical = INVERTER_PARAMETER_ALIASES[parameter_id.lower()]
                        if canonical in canonical_seen:
                            continue
                        canonical_seen.add(canonical)
                        selected.append(parameter_id)
                    parameter_ids = selected
                    self._set_shared_state_attr(
                        "_inverter_parameter_ids", parameter_ids
                    )
                    self.health.note_endpoint_family_success(catalog_family)
                else:
                    self.health.note_endpoint_family_failure(
                        catalog_family,
                        ValueError("Dashboard parameter catalog was unavailable"),
                    )

            gateway_serials = self._gateway_serials_for_inverter_telemetry()
            if callable(columns_fetcher) and gateway_serials:
                typed_columns_fetcher = cast(
                    Callable[[str], Awaitable[object]], columns_fetcher
                )
                column_results = await self._async_run_bounded_optional_batch(
                    [
                        partial(typed_columns_fetcher, serial)
                        for serial in gateway_serials
                    ]
                )
                column_names: set[str] = set()
                for result in column_results:
                    if not isinstance(result, dict):
                        continue
                    columns = result.get("columns")
                    if not isinstance(columns, list):
                        continue
                    for column in columns:
                        if not isinstance(column, dict):
                            continue
                        name = str(
                            column.get("attribute_name") or column.get("name") or ""
                        ).strip()
                        if name:
                            column_names.add(name)
                self._set_shared_state_attr(
                    "_inverter_parameter_columns", sorted(column_names)
                )

        parameter_fetcher = getattr(
            self.client, "system_dashboard_parameter_view", None
        )
        if (
            not callable(parameter_fetcher)
            or not parameter_ids
            or not self.health.endpoint_family_should_run(telemetry_family)
        ):
            return cached_by_serial

        typed_parameter_fetcher = cast(
            Callable[..., Awaitable[object]], parameter_fetcher
        )
        # Keep each response small enough for high-rate power queries, but follow
        # explicit paging metadata (or an empty metadata-free page) until every
        # requested inverter is resolved. This avoids treating a truncated first
        # page as an authoritative parameter snapshot.
        parameter_page_size = min(
            INVERTER_PARAMETER_MAX_PAGE_SIZE,
            max(INVERTER_PARAMETER_MIN_PAGE_SIZE, len(serials) * 2),
        )
        # Power is operational telemetry; slower diagnostic fields must not
        # consume its request budget or renew on every power poll.
        parameter_ids = [
            parameter_id
            for parameter_id in sorted(
                parameter_ids,
                key=lambda item: INVERTER_PARAMETER_ALIASES[item.lower()] != "power",
            )
            if INVERTER_PARAMETER_ALIASES[parameter_id.lower()] == "power"
            or now_mono
            - self._inverter_diagnostic_attempts.get(parameter_id, -math.inf)
            >= INVERTER_DIAGNOSTIC_INTERVAL_S
        ]
        if not parameter_ids:
            return cached_by_serial
        results: list[InverterParameterFetchResult | Exception] = []
        throttled_error: Exception | None = None
        for parameter_id in parameter_ids:
            if throttled_error is not None:
                # Do not send the remaining queued requests after a rate limit.
                # Treat their existing samples as retained, nonauthoritative data.
                results.append(throttled_error)
                continue
            if INVERTER_PARAMETER_ALIASES[parameter_id.lower()] != "power":
                self._inverter_diagnostic_attempts[parameter_id] = time.monotonic()
            try:
                result = await self._async_fetch_complete_inverter_parameter(
                    typed_parameter_fetcher,
                    serials,
                    parameter_id,
                    per_page=parameter_page_size,
                )
            except Exception as err:  # noqa: BLE001 - preserve optional results
                result = err
            results.append(result)
            error = result if isinstance(result, Exception) else result.error
            if (
                error is not None
                and coord._endpoint_family_status_from_error(error) == 429
            ):
                throttled_error = error
        if rate_limited and throttled_error is None:
            # A manual retry supersedes the separate legacy 429 deadline.
            await async_clear_inverter_telemetry_cooldown(coord)
        successful_parameter_count = 0
        updated_parameter_count = 0
        first_error: Exception | None = None
        rate_limit_error: Exception | None = None
        telemetry_by_serial = {
            serial: value
            for serial, value in cached_by_serial.items()
            if serial in serials
        }
        retained_cached_pairs = set(cached_pairs - stale_pairs)
        failed_pairs: set[tuple[str, str]] = set()
        for parameter_id, result in zip(parameter_ids, results, strict=True):
            canonical = INVERTER_PARAMETER_ALIASES[parameter_id.lower()]
            if isinstance(result, Exception):
                first_error = first_error or result
                if (
                    rate_limit_error is None
                    and coord._endpoint_family_status_from_error(result) == 429
                ):
                    rate_limit_error = result
                failed_pairs.update((serial, canonical) for serial in serials)
                continue
            assert isinstance(result, InverterParameterFetchResult)
            if result.error is None:
                successful_parameter_count += 1
            else:
                first_error = first_error or result.error
                if (
                    rate_limit_error is None
                    and coord._endpoint_family_status_from_error(result.error) == 429
                ):
                    rate_limit_error = result.error
                failed_pairs.update(
                    (serial, canonical)
                    for serial in set(serials) - result.authoritative_serials
                )
            if result.authoritative_serials:
                updated_parameter_count += 1
            for serial in result.authoritative_serials:
                if canonical == "power":
                    self._expired_inverter_power.pop(serial, None)
                retained_cached_pairs.discard((serial, canonical))
                freshness_for_serial = freshness_by_serial.get(serial)
                if freshness_for_serial is not None:
                    freshness_for_serial.pop(canonical, None)
                    if not freshness_for_serial:
                        freshness_by_serial.pop(serial, None)
            self._remove_inverter_parameter(
                telemetry_by_serial,
                canonical,
                serials=result.authoritative_serials,
            )
            for serial, (value, sampled_at) in result.readings.items():
                snapshot = telemetry_by_serial.setdefault(serial, {})
                snapshot[canonical] = value
                snapshot.setdefault("parameter_ids", {})[canonical] = parameter_id
                freshness_by_serial.setdefault(serial, {})[canonical] = now_mono
                if sampled_at is not None:
                    snapshot.setdefault("sampled_at", {})[canonical] = sampled_at
        if updated_parameter_count:
            self._update_shared_state(
                _inverter_parameter_telemetry=telemetry_by_serial,
                _inverter_parameter_success_mono=freshness_by_serial,
            )
        useful_telemetry = any(
            self._inverter_parameter_snapshot_has_values(snapshot)
            for snapshot in telemetry_by_serial.values()
        )
        current_pairs = {
            (serial, canonical)
            for serial, snapshot in telemetry_by_serial.items()
            for canonical in snapshot
            if canonical not in {"parameter_ids", "sampled_at"}
        }
        using_cached_data = bool(retained_cached_pairs & current_pairs & failed_pairs)
        failed_cache_stale = bool(failed_pairs & stale_pairs)
        if successful_parameter_count == len(parameter_ids):
            self.health.note_endpoint_family_success(telemetry_family)
            telemetry_health.degraded = False
            telemetry_health.partial_success = False
            telemetry_health.successful_items = successful_parameter_count
            telemetry_health.total_items = len(parameter_ids)
            telemetry_health.using_cached_data = False
            telemetry_health.cache_stale = False
            return telemetry_by_serial
        batch_error = (
            rate_limit_error
            or first_error
            or ValueError("Dashboard parameter readings were unavailable")
        )
        reported_error = (
            rate_limit_error
            if updated_parameter_count and rate_limit_error is not None
            else batch_error
        )
        safe_batch_error = redact_text(
            reported_error,
            site_ids=(coord.site_id,),
            identifiers=serials,
            max_length=160,
        )
        batch_status = coord._endpoint_family_status_from_error(reported_error)
        if batch_status == 429:
            # aiohttp includes the request URL in ClientResponseError.__str__.
            # Keep entity attributes concise and avoid exposing endpoint details.
            safe_batch_error = "Enphase rate limit (HTTP 429)"
        if updated_parameter_count:
            if rate_limit_error is not None:
                self.health.note_endpoint_family_failure(
                    telemetry_family,
                    rate_limit_error,
                )
            else:
                self.health.note_endpoint_family_success(telemetry_family)
            telemetry_health.last_error = safe_batch_error
            telemetry_health.degraded = bool(failed_cache_stale or not useful_telemetry)
            telemetry_health.partial_success = True
        else:
            self.health.note_endpoint_family_failure(telemetry_family, batch_error)
            telemetry_health.last_error = safe_batch_error
            telemetry_health.degraded = bool(failed_cache_stale or not useful_telemetry)
            telemetry_health.partial_success = False
        if rate_limit_error is not None:
            await async_save_inverter_telemetry_cooldown(coord)
        telemetry_health.successful_items = successful_parameter_count
        telemetry_health.total_items = len(parameter_ids)
        telemetry_health.using_cached_data = using_cached_data
        telemetry_health.cache_stale = failed_cache_stale
        return telemetry_by_serial if updated_parameter_count else cached_by_serial

    @staticmethod
    async def _async_run_bounded_optional_batch(
        factories: list[Callable[[], Awaitable[object]]],
        *,
        timeout_s: float | None = INVERTER_PARAMETER_REQUEST_TIMEOUT_S,
        concurrency: int = INVERTER_PARAMETER_BATCH_CONCURRENCY,
    ) -> list[object]:
        """Run optional requests with bounded concurrency and per-request timeout."""

        semaphore = asyncio.Semaphore(max(1, concurrency))

        async def _run(factory: Callable[[], Awaitable[object]]) -> object:
            try:
                async with semaphore:
                    if timeout_s is None:
                        return await factory()
                    async with asyncio.timeout(max(0.0, timeout_s)):
                        return await factory()
            except Exception as err:  # noqa: BLE001 - preserve partial optional data
                return err

        return list(await asyncio.gather(*(_run(factory) for factory in factories)))

    async def _async_refresh_inverters(self) -> None:
        """Refresh inverter metadata/status/production and build serial snapshots."""
        async with self._inverters_lock:
            if self.coordinator.runtime_active:
                await self._async_read_inverters()

    async def _async_read_inverters(self) -> None:
        await async_refresh_array_capacity(self)
        coord = self.coordinator
        now = time.monotonic()
        if not self.include_inverters:
            self._expired_inverter_power.clear()
            self._update_shared_state(
                _inverters_inventory_cache_until=None,
                _inverters_inventory_payload=None,
                _inverter_status_cache_until=None,
                _inverter_status_payload=None,
                _inverter_production_cache_until=None,
                _inverter_production_payload=None,
                _inverter_data={},
                _inverter_order=[],
                _inverter_panel_info=None,
                _inverter_status_type_counts={},
                _inverter_model_counts={},
                _inverter_production_cache_key=None,
                _inverter_dashboard_inventory={},
                _inverter_parameter_ids=[],
                _inverter_parameter_columns=[],
                _inverter_parameter_telemetry={},
                _inverter_parameter_success_mono={},
                _inverter_summary_counts={
                    "total": 0,
                    "normal": 0,
                    "warning": 0,
                    "error": 0,
                    "not_reporting": 0,
                },
            )
            self._merge_microinverter_type_bucket()
            self._merge_heatpump_type_bucket()
            self._refresh_cached_topology()
            return

        fetch_inventory = getattr(self.client, "inverters_inventory", None)
        fetch_status = getattr(self.client, "inverter_status", None)
        fetch_production = getattr(self.client, "inverter_production", None)
        if not callable(fetch_inventory) or not callable(fetch_status):
            return

        inventory_family = "inverter_inventory"
        status_family = "inverter_status"
        production_family = "inverter_production"
        cached_inventory_payload = getattr(self, "_inverters_inventory_payload", None)
        if not isinstance(cached_inventory_payload, dict):
            cached_inventory_payload = None
        inventory_cache_until = getattr(self, "_inverters_inventory_cache_until", None)
        if not isinstance(inventory_cache_until, (int, float)):
            inventory_cache_until = None

        async def _fetch_inventory_page(offset: int) -> dict[str, object] | None:
            try:
                payload = await fetch_inventory(
                    limit=1000,
                    offset=offset,
                    search="",
                )
            except TypeError:
                if offset != 0:
                    return None
                payload = await fetch_inventory()
            if not isinstance(payload, dict):
                return None
            return payload

        inventory_payload: dict[str, object] | None = None
        inventory_fetched_complete = False
        fetch_inventory_now = True
        if inventory_cache_until is not None and now < float(inventory_cache_until):
            fetch_inventory_now = False
        else:
            fetch_inventory_now = self.health.endpoint_family_should_run(
                inventory_family
            )
        if fetch_inventory_now:
            try:
                inventory_result = await async_fetch_inverter_pages(
                    _fetch_inventory_page
                )
                if not inventory_result.complete:
                    raise ValueError(
                        f"Incomplete inverter inventory: {inventory_result.reason}"
                    )
                inventory_payload = inventory_result.payload
                rows = inventory_payload["inverters"]
                known_serials = (
                    {
                        str(item.get("serial_number") or "").strip()
                        for item in rows
                        if isinstance(item, dict)
                    }
                    if isinstance(rows, list)
                    else set()
                )
                known_serials.discard("")
                if len(known_serials) < self._coerce_int(
                    inventory_payload.get("total"), default=0
                ):
                    raise ValueError("Incomplete inverter inventory: missing serials")
                inventory_fetched_complete = True
            except Exception as err:  # noqa: BLE001
                self.health.note_endpoint_family_failure(inventory_family, err)
                self._set_shared_state_attr(
                    "_inverters_inventory_cache_until",
                    coord._endpoint_family_next_retry_mono(inventory_family),
                )
                inventory_payload = cached_inventory_payload
        else:
            inventory_payload = cached_inventory_payload
        if inventory_payload is None:
            return

        inverters_raw = inventory_payload.get("inverters")
        if not isinstance(inverters_raw, list):
            inverters_raw = []
        inverters_list = [item for item in inverters_raw if isinstance(item, dict)]
        inverters_list = await self._async_inverter_dashboard_inventory(inverters_list)
        inventory_payload = dict(inventory_payload)
        inventory_payload["inverters"] = inverters_list
        telemetry_by_serial = await self._async_refresh_inverter_parameter_telemetry(
            [
                str(item.get("serial_number") or "").strip()
                for item in inverters_list
                if str(item.get("serial_number") or "").strip()
            ]
        )
        if inventory_fetched_complete:
            self.health.note_endpoint_family_success(inventory_family)
            self._set_shared_state_attr(
                "_inverters_inventory_cache_until",
                coord._endpoint_family_next_retry_mono(inventory_family),
            )

        cached_status_payload = getattr(self, "_inverter_status_payload", None)
        if not isinstance(cached_status_payload, dict):
            cached_status_payload = {}
        status_payload: dict[str, object] = {}
        status_cache_until = getattr(self, "_inverter_status_cache_until", None)
        if isinstance(status_cache_until, (int, float)) and now < float(
            status_cache_until
        ):
            status_payload = dict(cached_status_payload)
        elif self.health.endpoint_family_should_run(status_family):
            try:
                fetched_status = await fetch_status()
            except Exception as err:  # noqa: BLE001
                self.health.note_endpoint_family_failure(status_family, err)
                self._set_shared_state_attr(
                    "_inverter_status_cache_until",
                    coord._endpoint_family_next_retry_mono(status_family),
                )
                if coord._endpoint_family_can_use_stale(status_family):
                    status_payload = dict(cached_status_payload)
            else:
                if isinstance(fetched_status, dict):
                    status_payload = fetched_status
                    self.health.note_endpoint_family_success(status_family)
                    self._set_shared_state_attr(
                        "_inverter_status_cache_until",
                        coord._endpoint_family_next_retry_mono(status_family),
                    )
                else:
                    self.health.note_endpoint_family_failure(
                        status_family,
                        ValueError("Inverter status payload was not a dictionary"),
                    )
                    self._set_shared_state_attr(
                        "_inverter_status_cache_until",
                        coord._endpoint_family_next_retry_mono(status_family),
                    )
                    if coord._endpoint_family_can_use_stale(status_family):
                        status_payload = dict(cached_status_payload)
        elif coord._endpoint_family_can_use_stale(status_family):
            status_payload = dict(cached_status_payload)

        start_date = self._inverter_start_date()
        end_date = self._site_local_current_date()
        production_payload: dict[str, object] = {}
        cached_production_payload = getattr(self, "_inverter_production_payload", None)
        if not isinstance(cached_production_payload, dict):
            cached_production_payload = {}
        current_production_cache_key = (
            (start_date, end_date) if start_date is not None else None
        )
        production_cache_until = getattr(
            self,
            "_inverter_production_cache_until",
            None,
        )
        cached_production_matches = (
            current_production_cache_key is not None
            and getattr(self, "_inverter_production_cache_key", None)
            == current_production_cache_key
            and bool(cached_production_payload)
        )
        if callable(fetch_production) and start_date is not None:
            if (
                cached_production_matches
                and isinstance(production_cache_until, (int, float))
                and now < float(production_cache_until)
            ):
                production_payload = dict(cached_production_payload)
            elif self.health.endpoint_family_should_run(production_family):
                try:
                    fetched_production = await fetch_production(
                        start_date=start_date, end_date=end_date
                    )
                except Exception as err:  # noqa: BLE001
                    self.health.note_endpoint_family_failure(production_family, err)
                    self._set_shared_state_attr(
                        "_inverter_production_cache_until",
                        coord._endpoint_family_next_retry_mono(production_family),
                    )
                    if cached_production_matches:
                        production_payload = dict(cached_production_payload)
                else:
                    if isinstance(fetched_production, dict):
                        production_payload = fetched_production
                        self.health.note_endpoint_family_success(production_family)
                        self._set_shared_state_attr(
                            "_inverter_production_cache_key",
                            current_production_cache_key,
                        )
                        self._set_shared_state_attr(
                            "_inverter_production_cache_until",
                            coord._endpoint_family_next_retry_mono(production_family),
                        )
                    else:
                        self.health.note_endpoint_family_failure(
                            production_family,
                            ValueError(
                                "Inverter production payload was not a dictionary"
                            ),
                        )
                        self._set_shared_state_attr(
                            "_inverter_production_cache_until",
                            coord._endpoint_family_next_retry_mono(production_family),
                        )
                        if cached_production_matches:
                            production_payload = dict(cached_production_payload)
            elif cached_production_matches:
                production_payload = dict(cached_production_payload)
        elif start_date is None:
            _LOGGER.debug(
                "Skipping inverter production fetch for site %s: start date unknown",
                redact_site_id(self.site_id),
            )
        production_raw = production_payload.get("production")
        if not isinstance(production_raw, dict):
            production_raw = {}

        status_by_serial: dict[str, dict[str, object]] = {}
        for raw_inverter_id, payload in status_payload.items():
            if not isinstance(payload, dict):
                continue
            serial = str(payload.get("serialNum") or "").strip()
            if not serial:
                continue
            item = dict(payload)
            item["inverter_id"] = str(raw_inverter_id)
            status_by_serial[serial] = item

        previous_data = self._coordinator_backed_attr("_inverter_data")
        if not isinstance(previous_data, dict):
            previous_data = {}

        inverter_data: dict[str, dict[str, object]] = {}
        inverter_order: list[str] = []
        model_counts: dict[str, int] = {}
        status_type_counts: dict[str, int] = {}
        derived_status_counts: dict[str, int] = {
            "normal": 0,
            "warning": 0,
            "error": 0,
            "not_reporting": 0,
        }
        for item in inverters_list:
            if self.member_is_retired(item):
                continue
            serial = str(item.get("serial_number") or "").strip()
            if not serial:
                continue  # pragma: no cover - filtered by dashboard merge
            previous_item = previous_data.get(serial)
            if not isinstance(previous_item, dict):
                previous_item = {}
            status_item = status_by_serial.get(serial, {})
            inverter_id = (
                str(
                    status_item.get("inverter_id")
                    or previous_item.get("inverter_id")
                    or ""
                ).strip()
                or None
            )
            production_wh = None
            if inverter_id:
                try:
                    raw_val = production_raw.get(inverter_id)
                    production_wh = float(raw_val) if raw_val is not None else None
                except (TypeError, ValueError):
                    production_wh = None
            prev_wh: float | None = None
            try:
                raw_prev_wh = previous_item.get("lifetime_production_wh")
                prev_wh = float(raw_prev_wh) if raw_prev_wh is not None else None
            except (TypeError, ValueError):
                prev_wh = None
            if prev_wh is not None and (not math.isfinite(prev_wh) or prev_wh < 0):
                prev_wh = None
            if (
                production_wh is None
                or not math.isfinite(production_wh)
                or production_wh < 0
            ):
                production_wh = prev_wh
            elif prev_wh is not None and production_wh < prev_wh:
                production_wh = prev_wh

            query_start = self._normalize_iso_date(production_payload.get("start_date"))
            query_end = self._normalize_iso_date(production_payload.get("end_date"))
            if query_start is None:
                query_start = self._normalize_iso_date(
                    previous_item.get("lifetime_query_start_date")
                )
            if query_end is None:
                query_end = self._normalize_iso_date(
                    previous_item.get("lifetime_query_end_date")
                )
            if query_start is None:
                query_start = start_date
            if query_end is None:
                query_end = end_date

            model_name = str(item.get("name") or "").strip()
            if model_name:
                model_counts[model_name] = model_counts.get(model_name, 0) + 1
            status_type = status_item.get("type")
            if status_type is not None:
                try:
                    status_type_text = str(status_type).strip()
                except Exception:
                    status_type_text = ""
                if status_type_text:
                    status_type_counts[status_type_text] = (
                        status_type_counts.get(status_type_text, 0) + 1
                    )
            status_bucket = self._normalize_inverter_status(
                status_item.get("statusCode")
                if status_item.get("statusCode") is not None
                else (
                    status_item.get("status")
                    if status_item.get("status") is not None
                    else item.get("status")
                )
            )
            if status_bucket in derived_status_counts:
                derived_status_counts[status_bucket] += 1
            inverter_data[serial] = {
                "serial_number": serial,
                "name": item.get("name"),
                "array_name": item.get("array_name"),
                "sku_id": item.get("sku_id"),
                "part_num": item.get("part_num"),
                "sku": item.get("sku"),
                "status": item.get("status"),
                "status_text": item.get("statusText"),
                "last_report": item.get("last_report"),
                "fw1": item.get("fw1"),
                "fw2": item.get("fw2"),
                "warranty_end_date": item.get("warranty_end_date"),
                "inverter_id": inverter_id,
                "device_id": status_item.get(
                    "deviceId", previous_item.get("device_id")
                ),
                "inverter_type": status_item.get(
                    "type", previous_item.get("inverter_type")
                ),
                "status_code": status_item.get(
                    "statusCode", previous_item.get("status_code")
                ),
                "show_sig_str": status_item.get(
                    "show_sig_str", previous_item.get("show_sig_str")
                ),
                "emu_version": status_item.get(
                    "emu_version", previous_item.get("emu_version")
                ),
                "issi": status_item.get("issi", previous_item.get("issi")),
                "rssi": status_item.get("rssi", previous_item.get("rssi")),
                "lifetime_production_wh": production_wh,
                "lifetime_query_start_date": query_start,
                "lifetime_query_end_date": query_end,
                "telemetry": dict(telemetry_by_serial.get(serial, {})),
            }
            inverter_order.append(serial)

        total_count = len(inverter_data)
        normal_count = int(
            derived_status_counts.get("normal")
            or self._coerce_int(inventory_payload.get("normal_count"), default=0)
        )
        warning_count = int(
            derived_status_counts.get("warning")
            or self._coerce_int(inventory_payload.get("warning_count"), default=0)
        )
        error_count = int(
            derived_status_counts.get("error")
            or self._coerce_int(inventory_payload.get("error_count"), default=0)
        )
        not_reporting_count = int(
            derived_status_counts.get("not_reporting")
            or self._coerce_int(inventory_payload.get("not_reporting"), default=0)
        )
        normal_count = max(0, normal_count)
        warning_count = max(0, warning_count)
        error_count = max(0, error_count)
        not_reporting_count = max(0, not_reporting_count)
        counts = {
            "normal": normal_count,
            "warning": warning_count,
            "error": error_count,
            "not_reporting": not_reporting_count,
        }
        known_total = sum(counts.values())
        if known_total > total_count:
            overflow = known_total - total_count
            for key in ("not_reporting", "error", "warning", "normal"):
                if overflow <= 0:
                    break
                reducible = min(counts[key], overflow)
                counts[key] -= reducible
                overflow -= reducible
        known_total = sum(counts.values())
        unknown_count = max(0, total_count - known_total)

        summary_counts = {
            "total": total_count,
            "normal": counts["normal"],
            "warning": counts["warning"],
            "error": counts["error"],
            "not_reporting": counts["not_reporting"],
            "unknown": unknown_count,
        }
        panel_info_out: dict[str, object] | None = None
        panel_info_raw = inventory_payload.get("panel_info")
        if isinstance(panel_info_raw, dict):
            panel_info_out = {}
            for key, value in panel_info_raw.items():
                if value is None:
                    continue
                if isinstance(value, (str, int, float, bool)):
                    if isinstance(value, str):
                        value = value.strip()
                        if not value:
                            continue
                    panel_info_out[str(key)] = value
            if not panel_info_out:
                panel_info_out = None

        self._expired_inverter_power = {
            serial: expired
            for serial, expired in self._expired_inverter_power.items()
            if serial in inverter_data
        }
        self._update_shared_state(
            _inverters_inventory_payload=inventory_payload,
            _inverter_status_payload=status_payload,
            _inverter_production_payload=production_payload,
            _inverter_data=inverter_data,
            _inverter_order=inverter_order,
            _inverter_panel_info=panel_info_out,
            _inverter_status_type_counts=status_type_counts,
            _inverter_model_counts=model_counts,
            _inverter_summary_counts=summary_counts,
        )
        self._merge_microinverter_type_bucket()
        self._merge_heatpump_type_bucket()
        self._refresh_cached_topology()

    def inverters_refresh_due(self, *, force: bool = False) -> bool:
        now = time.monotonic()
        if not self.include_inverters:
            return False
        fetch_inventory = getattr(self.client, "inverters_inventory", None)
        fetch_status = getattr(self.client, "inverter_status", None)
        if not callable(fetch_inventory) or not callable(fetch_status):
            return False
        inventory_cache_until = getattr(self, "_inverters_inventory_cache_until", None)
        inventory_due = True
        if isinstance(inventory_cache_until, (int, float)) and now < float(
            inventory_cache_until
        ):
            inventory_due = False
        else:
            inventory_due = self.health.endpoint_family_should_run(
                "inverter_inventory", force=force
            )
        status_cache_until = getattr(self, "_inverter_status_cache_until", None)
        status_due = False
        if isinstance(status_cache_until, (int, float)) and now < float(
            status_cache_until
        ):
            status_due = False
        else:
            status_due = self.health.endpoint_family_should_run(
                "inverter_status", force=force
            )
        start_date = self._inverter_start_date()
        production_due = False
        if start_date is not None:
            end_date = self._site_local_current_date()
            current_key = (start_date, end_date)
            cached_payload = getattr(self, "_inverter_production_payload", None)
            cached_matches = (
                getattr(self, "_inverter_production_cache_key", None) == current_key
                and isinstance(cached_payload, dict)
                and bool(cached_payload)
            )
            production_cache_until = getattr(
                self,
                "_inverter_production_cache_until",
                None,
            )
            if not (
                cached_matches
                and isinstance(production_cache_until, (int, float))
                and now < float(production_cache_until)
            ):
                production_fetcher = getattr(self.client, "inverter_production", None)
                production_due = callable(
                    production_fetcher
                ) and self.health.endpoint_family_should_run(
                    "inverter_production", force=force
                )
        catalog_fetcher = getattr(self.client, "system_dashboard_master_data", None)
        catalog_due = callable(
            catalog_fetcher
        ) and self.health.endpoint_family_should_run(
            "inverter_parameter_catalog", force=force
        )
        parameter_ids = getattr(self, "_inverter_parameter_ids", None)
        telemetry_fetcher = getattr(
            self.client, "system_dashboard_parameter_view", None
        )
        telemetry_due = (
            bool(parameter_ids)
            and callable(telemetry_fetcher)
            and self.health.endpoint_family_should_run(
                "inverter_parameter_telemetry", force=force
            )
        )
        dashboard_fetcher = getattr(
            self.client, "system_dashboard_envoy_inverters", None
        )
        dashboard_due = (
            bool(self._gateway_serials_for_inverter_telemetry())
            and callable(dashboard_fetcher)
            and self.health.endpoint_family_should_run(
                "inverter_dashboard_inventory", force=force
            )
        )
        return (
            inventory_due
            or status_due
            or production_due
            or catalog_due
            or telemetry_due
            or dashboard_due
        )

    def iter_inverter_serials(self) -> list[str]:
        """Return currently active inverter serials in a stable order."""
        order = self._coordinator_backed_attr("_inverter_order", []) or []
        data = self._coordinator_backed_attr("_inverter_data")
        if not isinstance(data, dict):
            return []
        order_values = order if isinstance(order, (list, tuple)) else []
        serials = [str(sn) for sn in order_values if sn in data]
        serials.extend(str(sn) for sn in data.keys())
        return [sn for sn in dict.fromkeys(serials) if sn]

    def inverter_array_members(self) -> Mapping[str, tuple[str, ...]]:
        """Group normalized inverter rows once per change in array assignment."""
        data = self._coordinator_backed_attr("_inverter_data")
        # Refresh replaces the published mapping even when only telemetry changes.
        if data is not self._inverter_array_source:
            rows = data.items() if isinstance(data, dict) else ()
            names: dict[str, str] = {}
            for serial, snapshot in rows:
                name = (
                    snapshot.get("array_name") if isinstance(snapshot, dict) else None
                )
                if isinstance(name, str) and (name := name.strip()):
                    names[serial] = name
            if names != self._inverter_array_names:
                groups: dict[str, list[str]] = {}
                for serial in sorted(names):
                    groups.setdefault(names[serial], []).append(serial)
                self._inverter_array_members = MappingProxyType(
                    {name: tuple(serials) for name, serials in groups.items()}
                )
                self._inverter_array_names = names
            self._inverter_array_source = data
        return self._inverter_array_members

    def inverter_power(self, members: tuple[str, ...]) -> InverterPower | None:
        """Share expiry evidence between individual and array sensors."""
        return inverter_power(self.coordinator, members, self._expired_inverter_power)

    def inverter_data(self, serial: str) -> dict[str, object] | None:
        """Return normalized inverter snapshot for a serial."""
        data = self._coordinator_backed_attr("_inverter_data")
        if not isinstance(data, dict):
            return None
        try:
            key = str(serial).strip()
        except Exception:
            return None
        if not key:
            return None
        payload = data.get(key)
        if not isinstance(payload, dict):
            return None
        return dict(payload)

    def inverter_diagnostics_payloads(self) -> dict[str, object]:
        """Return inverter-related payload snapshots used by diagnostics."""
        cache_until = getattr(self, "_inverter_production_cache_until", None)
        cache_key = getattr(self, "_inverter_production_cache_key", None)
        cache_remaining_s = None
        cache_age_s = None
        if isinstance(cache_until, (int, float)):
            cache_remaining_s = max(0.0, float(cache_until) - time.monotonic())
        production_health = self.coordinator._endpoint_family_state(
            "inverter_production"
        )
        last_success_mono = getattr(production_health, "last_success_mono", None)
        if isinstance(last_success_mono, (int, float)):
            cache_age_s = max(0.0, time.monotonic() - float(last_success_mono))
        bucket_snapshot = self.type_bucket("microinverter")
        return {
            "enabled": bool(getattr(self, "include_inverters", True)),
            "summary_counts": getattr(self, "_inverter_summary_counts", None),
            "model_counts": getattr(self, "_inverter_model_counts", None),
            "status_type_counts": getattr(self, "_inverter_status_type_counts", None),
            "panel_info": getattr(self, "_inverter_panel_info", None),
            "inventory_payload": getattr(self, "_inverters_inventory_payload", None),
            "status_payload": getattr(self, "_inverter_status_payload", None),
            "production_payload": getattr(self, "_inverter_production_payload", None),
            "production_cache_key": cache_key,
            "production_cache_remaining_seconds": cache_remaining_s,
            "production_cache_age_seconds": cache_age_s,
            "bucket_snapshot": bucket_snapshot,
        }

    def _system_dashboard_raw_payloads(
        self, canonical_type: str
    ) -> dict[str, dict[str, object]]:
        payloads = getattr(self, "_system_dashboard_devices_details_raw", None)
        if not isinstance(payloads, dict):
            return {}
        raw = payloads.get(canonical_type)
        if not isinstance(raw, dict):
            return {}
        return {
            str(source_type): dict(payload)
            for source_type, payload in raw.items()
            if isinstance(payload, dict)
        }

    @staticmethod
    def _normalize_today_connections(
        payload: dict[str, object],
    ) -> dict[str, dict[str, bool]]:
        records = payload.get("connectionDetails")
        connections: dict[str, dict[str, bool]] = {}
        if not isinstance(records, list):
            return connections
        for record in records:
            if not isinstance(record, dict):
                continue
            serial = record.get("serial_num")
            if not isinstance(serial, str) or not serial.strip():
                continue
            connections[serial.strip()] = {
                key: value
                for key in ("ethernet", "wifi", "cellular")
                if isinstance(value := record.get(key), bool)
            }
        return connections

    def system_dashboard_envoy_detail(self) -> dict[str, object] | None:
        records = self.system_dashboard_envoy_details()
        return (records[0] or None) if records else None

    def system_dashboard_envoy_details(self) -> list[dict[str, object]]:
        """Return detached gateway details for matching multi-gateway attributes."""
        records = self._system_dashboard_detail_records(
            self._system_dashboard_raw_payloads("envoy"),
            "envoys",
            "envoy",
        )
        details: list[dict[str, object]] = []
        for record in records:
            out: dict[str, object] = {}
            for key in (
                "name",
                "serial_number",
                "ip",
                "status",
                "statusText",
                "connected",
                "last_report",
                "last_interval_end_date",
                "envoy_sw_version",
                "ap_mode",
                "sku_id",
            ):
                value = record.get(key)
                if value is not None:
                    out[key] = value
            connection_details = record.get("connection_details")
            if isinstance(connection_details, dict):
                out["connection_details"] = {
                    key: connection_details.get(key)
                    for key in ("ethernet", "wifi", "cellular")
                    if isinstance(connection_details.get(key), bool)
                }
            details.append(out)
        return details

    def system_dashboard_meter_detail(
        self, meter_kind: str
    ) -> dict[str, object] | None:
        for record in self._system_dashboard_detail_records(
            self._system_dashboard_raw_payloads("envoy"),
            "meters",
            "meter",
        ):
            if self._system_dashboard_meter_kind(record) != meter_kind:
                continue
            out: dict[str, object] = {}
            for key in (
                "name",
                "serial_number",
                "channel_type",
                "status",
                "statusText",
                "last_report",
                "meter_state",
                "config_type",
                "meter_type",
            ):
                value = record.get(key)
                if value is not None:
                    out[key] = value
            return out or None
        return None

    def system_dashboard_battery_detail(self, serial: str) -> dict[str, object] | None:
        snapshots = getattr(self, "_battery_storage_data", None)
        snapshot = snapshots.get(serial) if isinstance(snapshots, dict) else None
        candidates: set[str] = set()
        for value in (
            serial,
            snapshot.get("serial_number") if isinstance(snapshot, dict) else None,
            snapshot.get("identity") if isinstance(snapshot, dict) else None,
            snapshot.get("battery_id") if isinstance(snapshot, dict) else None,
            snapshot.get("id") if isinstance(snapshot, dict) else None,
        ):
            text = self._coerce_optional_text(value)
            if text:
                candidates.add(text)
        if not candidates:
            return None
        for record in self._system_dashboard_detail_records(
            self._system_dashboard_raw_payloads("encharge"),
            "encharges",
            "encharge",
        ):
            record_serial = self._coerce_optional_text(record.get("serial_number"))
            record_id = self._coerce_optional_text(record.get("id"))
            if record_serial not in candidates and record_id not in candidates:
                continue
            detail = self._system_dashboard_battery_detail_subset(record)
            return detail or None
        return None

    def system_dashboard_diagnostics(self) -> dict[str, object]:
        devices_tree_payload = getattr(
            self, "_system_dashboard_devices_tree_payload", None
        )
        devices_details_payloads = getattr(
            self, "_system_dashboard_devices_details_payloads", None
        )
        detail_failures = getattr(self, "_system_dashboard_detail_failures", None)
        hierarchy_summary = getattr(self, "_system_dashboard_hierarchy_summary", None)
        type_summaries = getattr(self, "_system_dashboard_type_summaries", None)
        out: dict[str, object] = {
            "devices_tree_payload": (
                self._copy_diagnostics_value(devices_tree_payload)
                if isinstance(devices_tree_payload, dict)
                else None
            ),
            "devices_details_payloads": (
                self._copy_diagnostics_value(devices_details_payloads)
                if isinstance(devices_details_payloads, dict)
                else {}
            ),
            "detail_failures": (
                self._copy_diagnostics_value(detail_failures)
                if isinstance(detail_failures, dict)
                else {}
            ),
            "hierarchy_summary": (
                self._copy_diagnostics_value(hierarchy_summary)
                if isinstance(hierarchy_summary, dict)
                else {}
            ),
            "type_summaries": (
                self._copy_diagnostics_value(type_summaries)
                if isinstance(type_summaries, dict)
                else {}
            ),
        }
        return out

    @staticmethod
    def member_is_retired(member: dict[str, object]) -> bool:
        return bool(device_member_is_retired(member))


install_state_descriptors(InventoryRuntime)
