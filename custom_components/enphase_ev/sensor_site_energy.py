"""Site energy and power sensor models with native restore state."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import math
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from itertools import chain
from typing import Any, cast

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorExtraStoredData,
    SensorStateClass,
)
from homeassistant.const import UnitOfEnergy, UnitOfPower
from homeassistant.core import Event
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util.unit_conversion import PowerConverter
from homeassistant.helpers.restore_state import ExtraStoredData
from homeassistant.util import dt as dt_util

from .cloud_incident import measurement_stale
from .const import (
    CLOUD_TELEMETRY_STALE_AFTER_S,
    DOMAIN,
    CURRENT_POWER_STALE_AFTER_S,
    OPT_USE_15_MINUTE_POWER_AVERAGE,
)
from .coordinator import EnphaseCoordinator
from .current_power_runtime import is_idle_power_sample
from .device_info_helpers import _cloud_device_info
from .directional_battery_energy import (
    DirectionalBatteryPowerReading,
    DirectionalTotalStatus,
    directional_total_status,
)
from .directional_battery_power import DIRECTIONAL_BATTERY_POWER_FIELDS
from .energy import (
    EnergyManager,
    LIFETIME_RESET_DROP_THRESHOLD_KWH,
    LIFETIME_RESET_FLOOR_KWH,
    LIFETIME_RESET_RATIO,
    SiteEnergyFlow,
)
from .power_validation import (
    EXTREME_SITE_POWER_W,
    ExtremePowerValidator,
    site_power_sample_is_plausible,
)
from .power_average import (
    AverageUpdate,
    EnergyPowerAverage,
    IMPORT_PENDING,
    WINDOW_SECONDS,
)
from .power_restore import (
    PowerHistory,
    PowerReading,
    PowerStoredData,
    power_restore_data,
)
from .runtime_helpers import inventory_type_device_info as _type_device_info
from .runtime_helpers import site_battery_device_available, site_has_battery
from .serial_entity_metadata import site_sensor_unique_id
from .sensor_base import EnphaseSiteSensorEntity as _SiteBaseEntity
from .sensor_base import EnphaseRestorableLiveStatusSensor
from .sensor_common import (
    callback,
    _energy_delta_to_power_w,
    _has_type,
    _lifetime_energy_delta,
    _resolve_lifetime_power_window,
    _restore_optional_float_attribute,
    _restore_optional_int_value,
)
from .sensor_snapshot_helpers import parse_gateway_timestamp, restore_power_w
from .site_energy_continuity import (
    DAILY_FLOWS,
    SITE_ENERGY_PRECISION,
    DailyCheckpoint,
    DailySample,
    DailyContinuity,
    VerifiedFloor,
)

# Legacy sensor facade export; freshness now follows the endpoint-family policy.
CURRENT_POWER_CACHE_TTL_MULTIPLIER = 2


SITE_LIFETIME_FLOW_BUCKET_LENGTH_KEYS: dict[str, tuple[str, ...]] = {
    "solar_production": ("production",),
    "grid_import": ("import", "grid_home", "grid_battery"),
    "grid_export": ("solar_grid", "battery_grid", "generator_grid"),
    "battery_charge": ("charge", "solar_battery", "grid_battery"),
    "battery_discharge": ("discharge", "battery_home", "battery_grid"),
}


def _power_averaging_enabled(coord: EnphaseCoordinator) -> bool:
    entry = getattr(coord, "config_entry", None)
    return bool(entry and entry.options.get(OPT_USE_15_MINUTE_POWER_AVERAGE, False))


@dataclass
class _SiteEnergyRestoreData(SensorExtraStoredData):  # type: ignore[misc]
    """Persist sensor state and site-energy composition migration state."""

    composition_offset_kwh: float
    composition_offset_reset_at: str | None
    composition_source_start_date: str | None
    composition_migration_checked: bool
    daily: DailyCheckpoint | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            **super().as_dict(),
            **({"daily": asdict(self.daily)} if self.daily else {}),
            "composition_offset_kwh": self.composition_offset_kwh,
            "composition_offset_reset_at": self.composition_offset_reset_at,
            "composition_source_start_date": self.composition_source_start_date,
            "composition_migration_checked": self.composition_migration_checked,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "_SiteEnergyRestoreData":
        if not isinstance(data, dict):
            return cls(None, None, 0.0, None, None, False)
        sensor_restore = SensorExtraStoredData.from_dict(data)
        try:
            offset = float(data.get("composition_offset_kwh", 0.0))
        except (TypeError, ValueError):
            offset = 0.0
        if not math.isfinite(offset) or offset < 0:
            offset = 0.0
        reset_at = data.get("composition_offset_reset_at")
        start_date = data.get("composition_source_start_date")
        return cls(
            native_value=(
                sensor_restore.native_value if sensor_restore is not None else None
            ),
            native_unit_of_measurement=(
                sensor_restore.native_unit_of_measurement
                if sensor_restore is not None
                else None
            ),
            composition_offset_kwh=offset,
            composition_offset_reset_at=(
                reset_at if isinstance(reset_at, str) else None
            ),
            composition_source_start_date=(
                start_date if isinstance(start_date, str) else None
            ),
            composition_migration_checked=(
                data.get("composition_migration_checked") is True
            ),
        )


@dataclass(frozen=True)
class _DemandSample:
    """Concurrent energy counters and the meters that supplied them."""

    counters: dict[str, float]
    sources: dict[str, tuple[str, ...]]


@dataclass
class _SiteLifetimePowerRestoreData(ExtraStoredData):  # type: ignore[misc]
    """Persist the last two live lifetime-energy samples across restarts."""

    previous_live_flow_kwh: dict[str, float]
    previous_live_energy_ts: float | None
    previous_live_sample_ts: float | None
    last_live_interval_minutes: float | None
    last_live_flow_sources: dict[str, tuple[str, ...]] = field(default_factory=dict)
    previous_live_flow_sources: dict[str, tuple[str, ...]] = field(default_factory=dict)
    demand: _DemandSample | None = None

    def as_dict(self) -> dict[str, object]:
        data: dict[str, object] = {
            "previous_live_flow_kwh": dict(self.previous_live_flow_kwh),
            "previous_live_energy_ts": self.previous_live_energy_ts,
            "previous_live_sample_ts": self.previous_live_sample_ts,
            "last_live_interval_minutes": self.last_live_interval_minutes,
            "last_live_flow_sources": {
                key: list(value) for key, value in self.last_live_flow_sources.items()
            },
            "previous_live_flow_sources": {
                key: list(value)
                for key, value in self.previous_live_flow_sources.items()
            },
        }
        if self.demand is not None:
            data["demand_counters"] = dict(self.demand.counters)
            data["demand_sources"] = {
                key: list(value) for key, value in self.demand.sources.items()
            }
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "_SiteLifetimePowerRestoreData":
        if not isinstance(data, dict):
            return cls({}, None, None, None)

        def _counters(key: str) -> dict[str, float]:
            raw = data.get(key)
            if not isinstance(raw, dict):
                return {}
            counters: dict[str, float] = {}
            for flow_key, raw_value in raw.items():
                if not isinstance(flow_key, str):
                    continue
                try:
                    numeric = float(raw_value)
                except Exception:
                    continue
                if not math.isfinite(numeric) or numeric < 0:
                    continue
                counters[flow_key] = numeric
            return counters

        def _as_float(value: object) -> float | None:
            try:
                return float(value) if value is not None else None  # type: ignore[arg-type]
            except Exception:
                return None

        def _source_map(key: str) -> dict[str, tuple[str, ...]]:
            raw_map = data.get(key)
            if not isinstance(raw_map, dict):
                return {}
            parsed: dict[str, tuple[str, ...]] = {}
            for raw_flow_key, raw_sources in raw_map.items():
                if not isinstance(raw_flow_key, str) or not isinstance(
                    raw_sources, (list, tuple)
                ):
                    continue
                sources = tuple(
                    sorted(
                        {
                            str(source).strip()
                            for source in raw_sources
                            if str(source).strip()
                        }
                    )
                )
                if sources:
                    parsed[raw_flow_key] = sources
            return parsed

        counters = _counters("demand_counters")
        return cls(
            previous_live_flow_kwh=_counters("previous_live_flow_kwh"),
            demand=(
                _DemandSample(counters, _source_map("demand_sources"))
                if counters
                else None
            ),
            previous_live_energy_ts=_as_float(data.get("previous_live_energy_ts")),
            previous_live_sample_ts=_as_float(data.get("previous_live_sample_ts")),
            last_live_interval_minutes=_as_float(
                data.get("last_live_interval_minutes")
            ),
            last_live_flow_sources=_source_map("last_live_flow_sources"),
            previous_live_flow_sources=_source_map("previous_live_flow_sources"),
        )


@dataclass
class _SiteConsumptionPowerRestoreData(ExtraStoredData):  # type: ignore[misc]
    """Persist validated consumption baselines and the last power balance."""

    latest_bucket_wh: float | None
    raw_bucket_count: int | None
    start_date: str | None
    energy_ts: float | None
    interval_minutes: float | None
    last_power_w: int | None
    last_window_seconds: float | None
    method: str | None
    power_sample_ts: float | None = None
    balance_power_w: int | None = None
    balance_sample_ts: float | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "latest_bucket_wh": self.latest_bucket_wh,
            "raw_bucket_count": self.raw_bucket_count,
            "start_date": self.start_date,
            "energy_ts": self.energy_ts,
            "interval_minutes": self.interval_minutes,
            "last_power_w": self.last_power_w,
            "last_window_seconds": self.last_window_seconds,
            "method": self.method,
            "power_sample_ts": (
                self.power_sample_ts
                if self.power_sample_ts is not None
                else self.energy_ts
            ),
            "balance_power_w": self.balance_power_w,
            "balance_sample_ts": self.balance_sample_ts,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> _SiteConsumptionPowerRestoreData:
        if not isinstance(data, dict):
            return cls(None, None, None, None, None, None, None, None)

        def _as_float(value: object) -> float | None:
            try:
                numeric = float(value)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                return None
            return numeric if math.isfinite(numeric) else None

        def _as_int(value: object) -> int | None:
            return _restore_optional_int_value(value)

        start_date = data.get("start_date")
        method = data.get("method")
        balance = _as_float(data.get("balance_power_w"))
        return cls(
            latest_bucket_wh=_as_float(data.get("latest_bucket_wh")),
            raw_bucket_count=_as_int(data.get("raw_bucket_count")),
            start_date=start_date if isinstance(start_date, str) else None,
            energy_ts=_as_float(data.get("energy_ts")),
            interval_minutes=_as_float(data.get("interval_minutes")),
            last_power_w=_as_int(data.get("last_power_w")),
            last_window_seconds=_as_float(data.get("last_window_seconds")),
            method=method if isinstance(method, str) else None,
            power_sample_ts=_as_float(
                data.get("power_sample_ts", data.get("energy_ts"))
            ),
            balance_power_w=(
                int(balance)
                if balance is not None
                and balance >= 0
                and balance.is_integer()
                and not isinstance(data.get("balance_power_w"), bool)
                else None
            ),
            balance_sample_ts=_as_float(data.get("balance_sample_ts")),
        )


class EnphaseSiteEnergySensor(_SiteBaseEntity, RestoreSensor):  # type: ignore[misc]
    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Preserve restored energy and source composition across renames."""
        super().async_entity_id_changed(old_entity_id)

    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_suggested_display_precision = 2
    _attr_entity_registry_enabled_default = True
    _value_precision = SITE_ENERGY_PRECISION
    _infer_reset_on_restore = True

    def __init__(
        self,
        coord: EnphaseCoordinator,
        flow_key: str,
        translation_key: str,
        name: str,
        *,
        type_key: str = "envoy",
    ) -> None:
        super().__init__(coord, flow_key, name, type_key=type_key)
        self._flow_key = flow_key
        self._attr_translation_key = translation_key
        self._attr_unique_id = site_sensor_unique_id(coord.site_id, flow_key)
        self._verified_at: str | None = None
        self._restored_value: float | None = None
        self._restored_reset_at: str | None = None
        self._last_source_value: float | None = None
        self._composition_offset_kwh = 0.0
        self._composition_offset_reset_at: str | None = None
        self._composition_source_start_date: str | None = None
        self._continuity = DailyContinuity()
        self._daily_active = False
        self._restore_complete = False
        self._composition_migration_checked = flow_key != "grid_export"

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_sensor_data()
        if last is not None:
            try:
                restored = (
                    float(last.native_value) if last.native_value is not None else None
                )
            except Exception:  # noqa: BLE001
                restored = None
            if restored is not None and math.isfinite(restored) and restored >= 0:
                self._restored_value = restored
                self._attr_native_value = restored
        try:
            last_state = await self.async_get_last_state()
        except Exception:  # noqa: BLE001
            last_state = None
        if last_state is not None:
            attributes = last_state.attributes or {}
            self._verified_at = attributes.get("last_verified_utc") or attributes.get(
                "sampled_at_utc"
            )
            reset_attr = attributes.get("last_reset_at")
            if isinstance(reset_attr, str):
                self._restored_reset_at = reset_attr
        if self._flow_key == "grid_export" or self._restored_value is not None:
            last_extra = await self.async_get_last_extra_data()
            restored_data = last_extra.as_dict() if last_extra is not None else {}
            self._continuity.checkpoint = DailyCheckpoint.restore(
                restored_data.get("daily"), self._restored_value
            )
        if self._flow_key == "grid_export":
            composition_restore = _SiteEnergyRestoreData.from_dict(restored_data)
            if composition_restore.composition_migration_checked:
                self._composition_offset_kwh = (
                    composition_restore.composition_offset_kwh
                )
                self._composition_offset_reset_at = (
                    composition_restore.composition_offset_reset_at
                )
                self._composition_source_start_date = (
                    composition_restore.composition_source_start_date
                )
                self._composition_migration_checked = True
        if self._restored_value is not None:
            self._last_source_value = self._raw_baseline_kwh(self._restored_value)
            if (
                self._continuity.checkpoint is None
                and self._flow_key in DAILY_FLOWS
                and "recorder" in self.hass.config.components
            ):
                await self._async_verify_prior_day(self._restored_value)

        energy = getattr(self._coord, "energy", None)
        if self._flow_key in DAILY_FLOWS and isinstance(energy, EnergyManager):
            self.async_on_remove(
                energy.register_continuity_reader(
                    self._flow_key, self._continuity_diagnostics
                )
            )

        self._restore_complete = True
        self._process_daily_report()

    @callback
    def _handle_coordinator_update(self) -> None:
        # The subscription is live while Recorder is still checking history.
        if not self._restore_complete:
            return
        self._process_daily_report()
        super()._handle_coordinator_update()

    def _process_daily_report(self) -> None:
        """Apply a report once before HA reads the value and restore data."""
        if self._flow_key not in DAILY_FLOWS:
            return
        if (
            self._daily_active
            or self._continuity.checkpoint is not None
            or self._continuity.verified_floor is not None
            or isinstance(self._flow_data().get("daily_sample"), DailySample)
        ):
            self._daily_active = True
            self._update_lifetime_total()

    def _continuity_diagnostics(
        self, sample: DailySample | None, source_wh: int | None
    ) -> dict[str, object] | None:
        if self._restored_value is None:
            return None
        return self._continuity.diagnostics(
            sample,
            source_wh,
            self._restored_value,
            self._composition_offset_kwh,
        )

    async def _async_verify_prior_day(self, restored: float) -> None:
        """Check a legacy floor once, off the event loop, before seeding today."""
        from homeassistant.components.recorder import get_instance

        start = dt_util.start_of_local_day()
        midnight = dt_util.as_utc(start)
        hass, entity_id = self.hass, self.entity_id

        reset_at = self._restored_reset_at
        parse_total = self._coerce_nonnegative_float

        def history_matches() -> bool:
            from homeassistant.components.recorder import history

            try:
                rows = history.get_significant_states(
                    hass,
                    midnight - timedelta(minutes=5),
                    None,
                    [entity_id],
                    significant_changes_only=False,
                )
            except Exception:  # A failed history read cannot establish a floor.
                return False
            # Decode lazy attributes here. A matching closing state alone
            # cannot rule out newer credits missing from a stale restore.
            for state in reversed(rows.get(entity_id, [])):
                if (
                    state.attributes.get("unit_of_measurement")
                    != UnitOfEnergy.KILO_WATT_HOUR
                    or state.attributes.get("last_reset_at") != reset_at
                    or parse_total(state.state) != restored
                ):
                    return False
                if state.last_updated < midnight:
                    return True
            return False

        try:
            verified = await get_instance(hass).async_add_executor_job(history_matches)
        except (KeyError, RuntimeError):  # Recorder unavailable during startup.
            return
        if verified:
            self._continuity.verified_floor = VerifiedFloor(
                start.timestamp(), (start + timedelta(days=1)).timestamp(), restored
            )

    def _raw_baseline_kwh(self, published_kwh: float) -> float:
        """Compare potential meter resets against the source before adjustments."""
        if self._continuity.checkpoint is not None:
            return self._continuity.checkpoint.raw_wh / 1000
        return published_kwh + self._composition_offset_kwh

    @staticmethod
    def _coerce_nonnegative_float(value: object) -> float | None:
        try:
            numeric = float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return None
        return numeric if math.isfinite(numeric) and numeric >= 0 else None

    def _flow_data(self) -> dict[str, object]:
        energy = getattr(self._coord, "energy", None)
        flows = (
            getattr(energy, "site_energy", None)
            if energy is not None
            else getattr(self._coord, "site_energy", None)
        ) or {}
        entry = flows.get(self._flow_key)
        if isinstance(entry, SiteEnergyFlow):
            return {
                "value_kwh": entry.value_kwh,
                **({"daily_sample": entry.daily_sample} if entry.daily_sample else {}),
                "bucket_count": entry.bucket_count,
                "fields_used": entry.fields_used,
                "start_date": entry.start_date,
                "last_report_date": entry.last_report_date,
                "update_pending": entry.update_pending,
                "source_unit": entry.source_unit,
                "last_reset_at": entry.last_reset_at,
                "interval_minutes": entry.interval_minutes,
                "legacy_offset_kwh": entry.legacy_offset_kwh,
            }
        if isinstance(entry, dict):
            return entry
        return {}

    def _current_value(self) -> float | None:
        data = self._flow_data()
        val = data.get("value_kwh")
        if val is None:
            return None
        try:
            value = float(val)  # type: ignore[arg-type]
        except Exception:  # noqa: BLE001
            return None
        return value if math.isfinite(value) else None

    def _ensure_composition_migration(self) -> None:
        """Preserve total-increasing continuity across export composition changes."""

        data = self._flow_data()
        current_value = self._coerce_nonnegative_float(data.get("value_kwh"))
        if current_value is None:
            # Invalid flow metadata cannot retire the retained raw baseline.
            return
        reset_at = data.get("last_reset_at")
        current_reset_at = reset_at if isinstance(reset_at, str) else None
        start_date = data.get("start_date")
        current_start_date = start_date if isinstance(start_date, str) else None
        if self._composition_migration_checked:
            reset_marker_changed = (
                current_reset_at is not None
                and current_reset_at != self._composition_offset_reset_at
            )
            source_start_changed = (
                current_start_date is not None
                and self._composition_source_start_date is not None
                and current_start_date != self._composition_source_start_date
            )
            offset_exceeds_total = (
                current_value is not None
                and current_value < self._composition_offset_kwh
            )
            if reset_marker_changed or source_start_changed or offset_exceeds_total:
                self._composition_offset_kwh = 0.0
                self._composition_offset_reset_at = current_reset_at
                self._composition_source_start_date = current_start_date
            return
        if self._restored_value is not None:
            legacy_offset = self._coerce_nonnegative_float(
                data.get("legacy_offset_kwh")
            )
            if legacy_offset is not None:
                legacy_value = max(current_value - legacy_offset, 0.0)
                restored_to_legacy = abs(self._restored_value - legacy_value)
                restored_to_composite = abs(self._restored_value - current_value)
                # A takeover can restore a total from another integration. Only
                # remove the newly added channels when the prior value actually
                # tracks the legacy solar-only composition.
                if restored_to_legacy <= restored_to_composite:
                    self._composition_offset_kwh = legacy_offset
        self._composition_offset_reset_at = current_reset_at
        self._composition_source_start_date = current_start_date
        self._composition_migration_checked = True

    @property
    def available(self) -> bool:
        if self._coord.last_success_utc is None and not bool(
            getattr(self._coord, "last_update_success", False)
        ):
            return False
        if self._current_value() is not None:
            return True
        return self._restored_value is not None

    @property
    def device_info(self) -> Any:
        if self._type_key == "encharge":
            return super().device_info
        heatpump_available = self._flow_key == "heat_pump" and _has_type(
            self._coord, "heatpump"
        )
        if self._flow_key == "heat_pump" and heatpump_available:
            heatpump_info = _type_device_info(self._coord, "heatpump")
            if heatpump_info is not None:
                return heatpump_info
        info = _type_device_info(self._coord, "cloud")
        if info is not None:
            return info
        return _cloud_device_info(self._coord.site_id)

    @property
    def native_value(self) -> Any:
        if self._daily_active:
            return self._restored_value
        # Other lifetime channels retain the existing direct read path.
        return self._update_lifetime_total()

    def _update_lifetime_total(self) -> float | None:
        current = self._current_value()
        if current is not None:
            self._ensure_composition_migration()
            value = round(
                max(current - self._composition_offset_kwh, 0.0), self._value_precision
            )
            flow = self._flow_data()
            reset_at = flow.get("last_reset_at")
            previous = self._restored_value
            previous_source = self._last_source_value
            decreased = previous is not None and value < previous
            new_reset = reset_at is not None and reset_at != self._restored_reset_at
            # The manager's in-memory guard cannot protect the restored total
            # after a restart. Keep that baseline through cloud corrections,
            # while allowing confirmed resets and the manager's reset policy.
            if (
                decreased
                and not new_reset
                and not (
                    previous_source is not None
                    and self._infer_reset_on_restore
                    and previous_source - current >= LIFETIME_RESET_DROP_THRESHOLD_KWH
                    and (
                        current <= LIFETIME_RESET_FLOOR_KWH
                        or current <= previous_source * LIFETIME_RESET_RATIO
                    )
                )
            ):
                assert previous is not None
                value = round(previous, self._value_precision)
            elif decreased or new_reset:
                self._continuity = DailyContinuity()
            if self._daily_active:
                value = self._continuity.apply(
                    flow.get("daily_sample"), value, self._composition_offset_kwh
                )
            self._restored_value = value
            # Attribute reads may already have cleared a migration offset.
            # Keep the corresponding raw baseline independently for resets.
            self._last_source_value = self._raw_baseline_kwh(value)
            if isinstance(reset_at, str):
                self._restored_reset_at = reset_at
            return value
        if self._restored_value is None:
            return None
        return round(self._restored_value, self._value_precision)

    @property
    def extra_restore_state_data(self) -> ExtraStoredData | None:
        if self._flow_key != "grid_export" and self._continuity.checkpoint is None:
            return super().extra_restore_state_data
        sensor_restore = super().extra_restore_state_data
        return _SiteEnergyRestoreData(
            native_value=sensor_restore.native_value,
            native_unit_of_measurement=sensor_restore.native_unit_of_measurement,
            composition_offset_kwh=self._composition_offset_kwh,
            composition_offset_reset_at=self._composition_offset_reset_at,
            composition_source_start_date=self._composition_source_start_date,
            composition_migration_checked=self._composition_migration_checked,
            daily=self._continuity.checkpoint,
        )

    @property
    def extra_state_attributes(self) -> Any:
        data = self._flow_data()
        if not self._daily_active:
            self._ensure_composition_migration()
        attrs: dict[str, object] = {}
        last_report_raw = data.get("last_report_date")
        parsed_sample_ts = _EnphaseSiteLifetimePowerSensor._parse_sample_timestamp(
            last_report_raw
        )
        if parsed_sample_ts is not None:
            attrs["sampled_at_utc"] = datetime.fromtimestamp(
                parsed_sample_ts, tz=timezone.utc
            ).isoformat()

        if (
            self._flow_key != "heat_pump"
            and parsed_sample_ts is not None
            and measurement_stale(
                dt_util.utcnow(),
                datetime.fromtimestamp(parsed_sample_ts, tz=timezone.utc),
            )
        ):
            attrs["using_stale"] = True
        reset_at = data.get("last_reset_at") or self._restored_reset_at
        if reset_at:
            attrs["last_reset_at"] = reset_at

        if self._flow_key != "heat_pump":
            return attrs

        heatpump_power = getattr(self._coord, "heatpump_power_w", None)
        if heatpump_power is not None:
            try:
                attrs["heat_pump_power_w"] = round(float(heatpump_power), 3)
            except Exception:  # noqa: BLE001
                attrs["heat_pump_power_w"] = None

        daily = getattr(self._coord, "heatpump_daily_consumption", None)
        if not isinstance(daily, dict):
            return attrs

        for key in (
            "daily_energy_wh",
            "daily_solar_wh",
            "daily_battery_wh",
            "daily_grid_wh",
            "device_uid",
            "device_name",
            "member_name",
            "member_device_type",
            "pairing_status",
            "device_state",
            "endpoint_type",
            "endpoint_timestamp",
            "day_key",
            "timezone",
            "source",
        ):
            if key not in daily:
                continue
            attr_key = {
                "device_uid": "daily_device_uid",
                "device_name": "daily_device_name",
                "member_name": "daily_member_name",
                "member_device_type": "daily_member_device_type",
                "pairing_status": "daily_pairing_status",
                "device_state": "daily_device_state",
                "endpoint_type": "daily_endpoint_type",
                "endpoint_timestamp": "daily_endpoint_timestamp",
                "source": "daily_source",
            }.get(key, key)
            attrs[attr_key] = daily.get(key)

        return attrs


class EnphaseDirectionalBatteryEnergySensor(EnphaseSiteEnergySensor):
    """A cumulative site battery direction attached to the IQ Battery device."""

    _value_precision = 3
    _infer_reset_on_restore = False
    _unrecorded_attributes = EnphaseSiteEnergySensor._unrecorded_attributes | frozenset(
        {"sampled_at_utc", "last_verified_utc"}
    )

    def __init__(self, coord: EnphaseCoordinator, flow_key: str) -> None:
        super().__init__(coord, flow_key, flow_key, flow_key, type_key="encharge")

    @property
    def available(self) -> bool:
        return (
            site_battery_device_available(self._coord)
            and self._total_status() != "missing"
        )

    def _current_value(self) -> float | None:
        current = super()._current_value()
        if current is None:
            self._restore_checkpoint()
        return current

    def _restore_checkpoint(self) -> None:
        saved = self._coord.energy.restored_battery_total(self._flow_key)
        if saved is None:
            return
        if saved.value_kwh == self._restored_value:
            if self._verified_at == saved.reported_at.isoformat():
                return
            verified = parse_gateway_timestamp(self._verified_at)
            if verified is not None and verified >= saved.reported_at:
                return
        if self._restored_value is None or saved.value_kwh >= self._restored_value:
            self._restored_value = saved.value_kwh
            self._verified_at = saved.reported_at.isoformat()

    def _total_status(self) -> DirectionalTotalStatus:
        current = self._current_value()
        if (
            current is not None
            and self._restored_value is not None
            and round(current, self._value_precision) < self._restored_value
        ):
            # A fresh report below the restored floor cannot verify that floor.
            return "held"
        return directional_total_status(
            self._flow_data().get("last_report_date"),
            has_value=current is not None,
            has_previous=self._restored_value is not None,
        )

    @property
    def extra_state_attributes(self) -> Any:
        attrs = super().extra_state_attributes
        status = self._total_status()
        if status == "current":
            self._verified_at = attrs["sampled_at_utc"]
        else:
            if status == "held":
                attrs["using_stale"] = True
            issue = self._coord.energy.directional_battery_energy_issue
            if issue:
                attrs["directional_battery_issue"] = issue
        if self._verified_at is not None:
            attrs["last_verified_utc"] = self._verified_at
        return attrs

    def _freshness_deadline(self) -> datetime | None:
        source = self._flow_data().get("last_report_date")
        if not isinstance(source, datetime) or source.tzinfo is None:
            return None
        return source + timedelta(seconds=CLOUD_TELEMETRY_STALE_AFTER_S)


class _EnphaseSiteLifetimePowerSensor(EnphaseRestorableLiveStatusSensor):
    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Preserve power history and its freshness deadline across renames."""
        super().async_entity_id_changed(old_entity_id)

    _attr_device_class = SensorDeviceClass.POWER
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_registry_enabled_default = True
    _unrecorded_attributes = (
        EnphaseRestorableLiveStatusSensor._unrecorded_attributes
        | frozenset(
            {
                "last_flow_kwh",
                "last_energy_ts",
                "last_sample_ts",
                "last_power_w",
                "last_window_seconds",
                "last_report_date",
                "freshness_reference_utc",
                "last_reset_at",
                "method",
                "source_flows",
            }
        )
    )

    _DEFAULT_WINDOW_S = 300.0
    _MIN_DELTA_KWH = 0.0005
    _RESET_DROP_KWH = 0.25

    def __init__(
        self,
        coord: EnphaseCoordinator,
        key: str,
        name: str,
        *,
        translation_key: str,
        flow_signs: dict[str, int],
        type_key: str | None = None,
    ) -> None:
        super().__init__(coord, key, name, type_key=type_key)
        self._attr_translation_key = translation_key
        self._flow_signs = dict(flow_signs)
        self._demand_sample: _DemandSample | None = None
        self._last_flow_kwh: dict[str, float] = {}
        self._last_energy_ts: float | None = None
        self._last_sample_ts: float | None = None
        self._last_power_w: int = 0
        self._last_window_s: float | None = None
        self._last_method: str = "seeded"
        self._last_reset_at: float | None = None
        self._last_report_date_iso: str | None = None
        self._restored_power_w: int | None = None
        self._synthetic_zero_flows: set[str] = set()
        self._live_flow_sample_count: int = 0
        self._previous_live_flow_kwh: dict[str, float] = {}
        self._previous_live_energy_ts: float | None = None
        self._previous_live_sample_ts: float | None = None
        self._last_live_interval_minutes: float | None = None
        self._last_live_flow_sources: dict[str, tuple[str, ...]] = {}
        self._previous_live_flow_sources: dict[str, tuple[str, ...]] = {}
        self._extreme_power_validator = ExtremePowerValidator()
        self._restored_method_explicit = False
        self._accepted_power_freshness: datetime | None = None
        self._power_history = PowerHistory()
        self._using_restored_power = False
        self._averaged_value: int | None = None
        self._average = EnergyPowerAverage()
        self._averaging_enabled = _power_averaging_enabled(coord)

    def _clear_restored_live_history(self, *, discard_power: bool = False) -> None:
        """Drop restored live-history samples that are not safe to reuse."""

        self._previous_live_flow_kwh = {}
        self._previous_live_energy_ts = None
        self._previous_live_sample_ts = None
        self._previous_live_flow_sources = {}
        if discard_power:
            self._restored_power_w = None

    def _discard_restored_baseline(self) -> None:
        """Drop a restored baseline sample that is not safe to reuse."""

        self._last_flow_kwh = {}
        self._last_energy_ts = None
        self._last_sample_ts = None
        self._last_window_s = None
        self._last_live_flow_sources = {}
        self._extreme_power_validator.clear()
        self._last_method = "seeded"

    def _restored_flows_zeroed(self, flows: dict[str, float]) -> bool:
        """Return True when every restored flow is effectively zero."""

        return bool(flows) and all(
            abs(value) <= self._MIN_DELTA_KWH for value in flows.values()
        )

    async def async_added_to_hass(self) -> None:
        await self._async_restore_power()
        cached = self._power_history.latest(dt_util.utcnow().timestamp())
        if cached is not None:
            self._accepted_power_freshness = datetime.fromtimestamp(
                cached.freshness_ts, tz=timezone.utc
            )
            self._using_restored_power = True
        self._update_averaged_power()
        await super().async_added_to_hass()

    async def _async_restore_power(self) -> None:
        last_state = await self.async_get_last_state()
        last_extra = await self.async_get_last_extra_data()
        raw_extra = power_restore_data(last_extra)
        extra_data = _SiteLifetimePowerRestoreData.from_dict(raw_extra)
        self._power_history.restore(
            raw_extra.get("power_history"), dt_util.utcnow().timestamp()
        )
        baseline = raw_extra.get("power_baseline")
        # Untagged beta restore data belongs to the original calculation mode.
        stored_averaging = (
            bool(baseline.get("averaging_enabled", False))
            if isinstance(baseline, dict)
            else False
        )
        if stored_averaging != self._averaging_enabled:
            self._power_history = PowerHistory()
            return
        if not last_state and not isinstance(baseline, dict):
            return
        attrs = baseline if isinstance(baseline, dict) else last_state.attributes or {}
        raw_last_flow_kwh = attrs.get("last_flow_kwh")
        if isinstance(raw_last_flow_kwh, dict):
            restored_flows: dict[str, float] = {}
            for flow_key in self._flow_signs:
                raw_value = raw_last_flow_kwh.get(flow_key)
                try:
                    if raw_value is not None:
                        value = float(raw_value)
                        if math.isfinite(value) and value >= 0:
                            restored_flows[flow_key] = value
                except Exception:
                    continue
            self._last_flow_kwh = restored_flows
        self._last_energy_ts = _restore_optional_float_attribute(
            attrs, "last_energy_ts"
        )
        self._last_sample_ts = _restore_optional_float_attribute(
            attrs, "last_sample_ts"
        )
        restored_power = restore_power_w(last_state) if last_state is not None else None
        if restored_power is None:
            self._restored_power_w = None
        else:
            self._last_power_w = restored_power
            self._restored_power_w = restored_power
            self._last_power_w = 0
        attr_power = _restore_optional_int_value(attrs.get("last_power_w"))
        if attr_power is not None:
            self._restored_power_w = attr_power
        self._last_window_s = _restore_optional_float_attribute(
            attrs, "last_window_seconds"
        )
        self._last_reset_at = _restore_optional_float_attribute(attrs, "last_reset_at")
        last_method = attrs.get("method")
        if isinstance(last_method, str) and last_method.strip():
            self._last_method = last_method
            self._restored_method_explicit = True
        last_report_date = attrs.get("last_report_date")
        if isinstance(last_report_date, str) and last_report_date.strip():
            self._last_report_date_iso = last_report_date
        self._previous_live_flow_kwh = {
            flow_key: value
            for flow_key, value in extra_data.previous_live_flow_kwh.items()
            if flow_key in self._flow_signs
        }
        self._demand_sample = extra_data.demand
        self._previous_live_energy_ts = extra_data.previous_live_energy_ts
        self._previous_live_sample_ts = extra_data.previous_live_sample_ts
        self._last_live_interval_minutes = extra_data.last_live_interval_minutes
        self._last_live_flow_sources = {
            flow_key: sources
            for flow_key, sources in extra_data.last_live_flow_sources.items()
            if flow_key in self._flow_signs
        }
        self._previous_live_flow_sources = {
            flow_key: sources
            for flow_key, sources in extra_data.previous_live_flow_sources.items()
            if flow_key in self._flow_signs
        }
        if isinstance(baseline, dict) and any(
            stamp is not None
            and (
                not math.isfinite(stamp)
                or not 0 < stamp <= dt_util.utcnow().timestamp()
            )
            for stamp in (
                self._last_sample_ts,
                self._last_energy_ts,
                self._previous_live_sample_ts,
                self._previous_live_energy_ts,
            )
        ):
            self._discard_restored_baseline()
            self._clear_restored_live_history(discard_power=True)
        self._restore_live_history()
        if self._live_flow_sample_count >= 2:
            restored_reference = self._parse_sample_timestamp(
                attrs.get("freshness_reference_utc")
            )
            reference = self._last_sample_ts
            if reference is not None and math.isfinite(reference):
                if restored_reference is not None and math.isfinite(restored_reference):
                    reference = min(reference, restored_reference)
                try:
                    self._accepted_power_freshness = datetime.fromtimestamp(
                        reference, tz=timezone.utc
                    )
                except (OverflowError, OSError, ValueError):
                    self._clear_restored_live_history(discard_power=True)
                    self._discard_restored_baseline()
                    self._live_flow_sample_count = 0
        if (
            "power_history" not in raw_extra
            and self._live_flow_sample_count >= 2
            and self._last_sample_ts is not None
            and self._accepted_power_freshness is not None
            and 0
            <= (dt_util.utcnow() - self._accepted_power_freshness).total_seconds()
            < CURRENT_POWER_STALE_AFTER_S
            and self._last_sample_ts <= dt_util.utcnow().timestamp()
        ):
            self._power_history.remember(
                PowerReading(
                    float(self._last_power_w),
                    self._last_sample_ts,
                    self._accepted_power_freshness.timestamp(),
                    {
                        "method": self._last_method,
                        "last_window_seconds": self._last_window_s,
                    },
                )
            )

        self._average.restore(
            (
                baseline.get("averaging_history")
                if self._averaging_enabled and isinstance(baseline, dict)
                else None
            ),
            dt_util.utcnow().timestamp(),
        )
        if self._average.samples and (
            self._average.samples[-1]
            != (
                self._last_sample_ts,
                sum(
                    self._last_flow_kwh.get(key, 0) * sign
                    for key, sign in self._flow_signs.items()
                ),
            )
            or any(
                key not in self._last_live_flow_sources for key in self._last_flow_kwh
            )
        ):
            self._average.clear()
        if self._average.samples:
            # A validated saved point is a live baseline, even when the old
            # two-point format cannot reconstruct watts. Check the first new
            # delta for resets/outliers instead of treating it as a cold seed.
            self._live_flow_sample_count = max(1, self._live_flow_sample_count)
        # Old two-sample baselines cannot reconstruct a rolling window. They
        # may bridge display warmup, but must never become fictitious history.
        averaged = self._average.value()
        if (
            averaged is not None
            and self._average.samples[-1][0] == self._last_sample_ts
        ):
            self._last_power_w, self._last_window_s = averaged

    def _restore_live_history(self) -> None:
        """Restore a valid two-sample live history when available."""

        restored_baseline_zeroed = self._restored_flows_zeroed(self._last_flow_kwh)
        restored_previous_zeroed = self._restored_flows_zeroed(
            self._previous_live_flow_kwh
        )

        if (
            self._last_flow_kwh
            and self._previous_live_flow_kwh
            and (
                any(
                    flow_key not in self._last_live_flow_sources
                    for flow_key in self._last_flow_kwh
                )
                or any(
                    flow_key not in self._previous_live_flow_sources
                    for flow_key in self._previous_live_flow_kwh
                )
            )
        ):
            self._clear_restored_live_history(discard_power=True)
            self._discard_restored_baseline()
            return

        if any(
            self._last_live_flow_sources.get(flow_key)
            != self._previous_live_flow_sources.get(flow_key)
            for flow_key in self._flow_signs
            if flow_key in self._last_flow_kwh
            and flow_key in self._previous_live_flow_kwh
        ):
            self._clear_restored_live_history(discard_power=True)
            self._discard_restored_baseline()
            return

        if self._restored_method_explicit and self._last_method in {
            "seeded",
            "no_live_data",
            "source_changed_reseed",
        }:
            self._clear_restored_live_history(discard_power=True)
            return

        if restored_baseline_zeroed and not self._restored_method_explicit:
            self._clear_restored_live_history(discard_power=True)
            return

        if (
            self._restored_method_explicit
            and self._last_method in {"lifetime_reset", "restored_lifetime_reset"}
            and restored_baseline_zeroed
        ):
            self._clear_restored_live_history(discard_power=True)
            return

        if (
            restored_previous_zeroed
            and not restored_baseline_zeroed
            and any(
                value > self._RESET_DROP_KWH for value in self._last_flow_kwh.values()
            )
        ):
            self._clear_restored_live_history(discard_power=True)
            return

        if (
            not self._last_flow_kwh
            or not self._previous_live_flow_kwh
            or self._last_sample_ts is None
            or self._previous_live_sample_ts is None
            or self._previous_live_sample_ts >= self._last_sample_ts
        ):
            self._clear_restored_live_history(discard_power=True)
            return

        reset_detected = False
        signed_delta_kwh = 0.0
        for flow_key, sign in self._flow_signs.items():
            current = self._last_flow_kwh.get(flow_key)
            previous = self._previous_live_flow_kwh.get(flow_key)
            if current is None or previous is None:
                continue
            delta, flow_reset = _lifetime_energy_delta(
                current_kwh=current,
                previous_kwh=previous,
                reset_drop_kwh=self._RESET_DROP_KWH,
            )
            if flow_reset:
                reset_detected = True
                break
            signed_delta_kwh += cast(float, delta) * sign

        if reset_detected:
            self._last_power_w = 0
            self._last_method = "restored_lifetime_reset"
            self._last_reset_at = self._last_sample_ts
        else:
            window_s = _resolve_lifetime_power_window(
                sample_ts=self._last_sample_ts,
                previous_energy_ts=(
                    self._previous_live_energy_ts or self._previous_live_sample_ts
                ),
                default_window_s=self._DEFAULT_WINDOW_S,
            )
            window_s = max(window_s, self._DEFAULT_WINDOW_S)
            if self._last_live_interval_minutes is not None:
                window_s = max(window_s, self._last_live_interval_minutes * 60.0)
            self._last_window_s = window_s
            if abs(signed_delta_kwh) <= self._MIN_DELTA_KWH:
                self._last_power_w = 0
                if self._last_method != IMPORT_PENDING:
                    self._last_method = "restored_no_change"
            else:
                restored_power_w = _energy_delta_to_power_w(
                    signed_delta_kwh,
                    window_s=window_s,
                )
                if abs(restored_power_w) >= EXTREME_SITE_POWER_W:
                    self._clear_restored_live_history(discard_power=True)
                    self._discard_restored_baseline()
                    return
                if not site_power_sample_is_plausible(
                    restored_power_w,
                    signed_delta_kwh,
                    chain(
                        self._last_flow_kwh.values(),
                        self._previous_live_flow_kwh.values(),
                    ),
                ):
                    self._clear_restored_live_history(discard_power=True)
                    self._discard_restored_baseline()
                    return
                self._last_power_w = restored_power_w
                self._last_method = "restored_lifetime_energy_window"

        self._restored_power_w = self._last_power_w
        self._live_flow_sample_count = 2

    @staticmethod
    def _coerce_flow_value(entry: object) -> float | None:
        value = None
        if isinstance(entry, SiteEnergyFlow):
            value = entry.value_kwh
        elif isinstance(entry, dict):
            value = entry.get("value_kwh")
        if value is None:
            return None
        try:
            numeric = float(value)
        except Exception:
            return None
        if numeric < 0:
            return None
        return round(numeric, 3)

    @staticmethod
    def _parse_sample_timestamp(raw: object) -> float | None:
        if raw is None:
            return None
        if isinstance(raw, datetime):
            if raw.tzinfo is None:
                return raw.replace(tzinfo=timezone.utc).timestamp()
            return raw.astimezone(timezone.utc).timestamp()
        if isinstance(raw, (int, float)):
            value = float(raw)
            if value > 10**12:
                value = value / 1000.0
            return value if value > 0 else None
        if isinstance(raw, str):
            stripped = raw.strip()
            if not stripped:
                return None
            if stripped.isdigit():
                return _EnphaseSiteLifetimePowerSensor._parse_sample_timestamp(
                    int(stripped)
                )
            normalized = stripped.replace("[UTC]", "").replace("Z", "+00:00")
            try:
                dt_obj = datetime.fromisoformat(normalized)
            except ValueError:
                dt_obj = dt_util.parse_datetime(stripped)
            if dt_obj is None:
                try:
                    date_obj = dt_util.parse_date(stripped)
                except Exception:
                    date_obj = None
                if date_obj is None:
                    return None
                dt_obj = datetime.combine(
                    date_obj, datetime.min.time(), tzinfo=timezone.utc
                )
            elif dt_obj.tzinfo is None:
                dt_obj = dt_obj.replace(tzinfo=timezone.utc)
            return dt_obj.astimezone(timezone.utc).timestamp()
        return None

    def _site_energy_flows(self) -> dict[str, object]:
        energy = getattr(self._coord, "energy", None)
        flows = (
            getattr(energy, "site_energy", None)
            if energy is not None
            else getattr(self._coord, "site_energy", None)
        )
        return flows if isinstance(flows, dict) else {}

    def _site_energy_meta(self) -> dict[str, object]:
        energy = getattr(self._coord, "energy", None)
        meta = (
            getattr(energy, "site_energy_meta", None)
            if energy is not None
            else getattr(self._coord, "site_energy_meta", None)
        )
        return meta if isinstance(meta, dict) else {}

    def _flow_supported(self, flow_key: str) -> bool:
        if flow_key in self._site_energy_flows():
            return True

        known_channel = getattr(
            getattr(self._coord, "discovery_snapshot", None),
            "site_energy_channel_known",
            None,
        )
        if callable(known_channel):
            try:
                if known_channel(flow_key):
                    return True
            except Exception:  # noqa: BLE001
                pass

        bucket_lengths = self._site_energy_meta().get("bucket_lengths")
        if not isinstance(bucket_lengths, dict):
            return False
        for bucket_key in SITE_LIFETIME_FLOW_BUCKET_LENGTH_KEYS.get(
            flow_key, (flow_key,)
        ):
            bucket_length = bucket_lengths.get(bucket_key)
            try:
                if int(bucket_length) > 0:  # type: ignore[arg-type]
                    return True
            except (TypeError, ValueError):
                if bucket_length:
                    return True
        return False

    def _current_flow_values(self) -> tuple[dict[str, float], set[str]]:
        flows = self._site_energy_flows()
        values: dict[str, float] = {}
        synthetic_zero_flows: set[str] = set()
        for flow_key in self._flow_signs:
            current = self._coerce_flow_value(flows.get(flow_key))
            if current is not None:
                values[flow_key] = current
            elif self._flow_supported(flow_key):
                values[flow_key] = 0.0
                synthetic_zero_flows.add(flow_key)
        return values, synthetic_zero_flows

    @staticmethod
    def _current_flow_sources(
        flows: dict[str, object], current_values: dict[str, float]
    ) -> dict[str, tuple[str, ...]]:
        """Return normalized cumulative-source signatures for live flows."""

        signatures: dict[str, tuple[str, ...]] = {}
        for flow_key in current_values:
            entry = flows.get(flow_key)
            fields_used: object = None
            if isinstance(entry, SiteEnergyFlow):
                fields_used = entry.fields_used
            elif isinstance(entry, dict):
                fields_used = entry.get("fields_used")
            if not isinstance(fields_used, (list, tuple)):
                continue
            normalized: set[str] = set()
            for raw_field in fields_used:
                try:
                    field_text = str(raw_field).strip()
                except Exception:
                    continue
                if field_text:
                    normalized.add(field_text)
            if normalized:
                signatures[flow_key] = tuple(sorted(normalized))
        return signatures

    def _flow_source_changed(
        self,
        current_values: dict[str, float],
        current_sources: dict[str, tuple[str, ...]],
    ) -> bool:
        """Return True when a contributing cumulative channel changed source."""

        for flow_key in self._flow_signs:
            if flow_key not in current_values or flow_key not in self._last_flow_kwh:
                continue
            previous = self._last_live_flow_sources.get(flow_key)
            current = current_sources.get(flow_key)
            if previous is not None and current is not None and previous != current:
                return True
        return False

    @staticmethod
    def _has_live_flow_values(
        current_values: dict[str, float], synthetic_zero_flows: set[str]
    ) -> bool:
        """Return True when at least one flow has a live reading."""

        return any(flow_key not in synthetic_zero_flows for flow_key in current_values)

    @staticmethod
    def _flow_report_date(entry: object) -> object:
        if isinstance(entry, SiteEnergyFlow):
            return entry.last_report_date
        if isinstance(entry, dict):
            return entry.get("last_report_date")
        return None

    def _source_sample_timestamp(self, flows: dict[str, object]) -> float | None:
        """Return only a timestamp reported by the site-energy payload."""

        for flow_key in self._flow_signs:
            raw_report_date = self._flow_report_date(flows.get(flow_key))
            parsed = self._parse_sample_timestamp(raw_report_date)
            if parsed is not None:
                return parsed

        meta_report_date = self._site_energy_meta().get("last_report_date")
        return self._parse_sample_timestamp(meta_report_date)

    def _sample_timestamp(self, flows: dict[str, object]) -> tuple[float, str | None]:
        parsed = self._source_sample_timestamp(flows)
        if parsed is not None:
            iso = datetime.fromtimestamp(parsed, tz=timezone.utc).isoformat()
            return parsed, iso

        last_success_utc = getattr(self._coord, "last_success_utc", None)
        parsed = self._parse_sample_timestamp(last_success_utc)
        if parsed is not None:
            iso = datetime.fromtimestamp(parsed, tz=timezone.utc).isoformat()
            return parsed, iso

        now = dt_util.utcnow()
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        return now.timestamp(), now.isoformat()

    @staticmethod
    def _coerce_interval_minutes(raw: object) -> float | None:
        try:
            interval_minutes = float(raw)  # type: ignore[arg-type]
        except Exception:
            return None
        return interval_minutes if interval_minutes > 0 else None

    def _minimum_window_seconds(
        self,
        flows: dict[str, object],
        current_values: dict[str, float],
    ) -> float | None:
        interval_minutes_values: list[float] = []

        for flow_key in self._flow_signs:
            if flow_key not in current_values:
                continue
            entry = flows.get(flow_key)
            raw_interval = None
            if isinstance(entry, SiteEnergyFlow):
                raw_interval = entry.interval_minutes
            elif isinstance(entry, dict):
                raw_interval = entry.get("interval_minutes")
            interval_minutes = self._coerce_interval_minutes(raw_interval)
            if interval_minutes is not None:
                interval_minutes_values.append(interval_minutes)

        meta_interval_minutes = self._coerce_interval_minutes(
            self._site_energy_meta().get("interval_minutes")
        )
        if meta_interval_minutes is not None:
            interval_minutes_values.append(meta_interval_minutes)

        if not interval_minutes_values:
            return None
        return max(interval_minutes_values) * 60.0

    def _freshness_deadline(self) -> datetime | None:
        """Bound derived watts by the oldest contributing source sample."""

        deadline = self._power_freshness_deadline()
        core_deadline: datetime | None = super()._freshness_deadline()
        if core_deadline is not None:
            return min(deadline, core_deadline) if deadline else core_deadline
        return deadline

    def _power_freshness_deadline(self) -> datetime | None:
        """Keep the accepted source clock independent of coordinator health."""

        # Timers and HA availability run before native_value during publication.
        # Rejected source clocks must not rebase the next valid calculation.
        deadline = self._source_freshness_deadline()
        if (
            deadline is not None
            and dt_util.utcnow() < deadline
            and self._site_energy_flows()
            and (
                self._accepted_power_freshness is not None
                or self._last_method
                in {"extreme_pending", "outlier_ignored", "source_changed_reseed"}
            )
        ):
            _ = self._polled_native_value()
            deadline = self._source_freshness_deadline()
        if not self._current_flow_values()[0]:
            cached = self._power_history.latest(dt_util.utcnow().timestamp())
            if cached is not None:
                return datetime.fromtimestamp(
                    cached.freshness_ts, tz=timezone.utc
                ) + timedelta(seconds=CURRENT_POWER_STALE_AFTER_S)
            if self._accepted_power_freshness is not None:
                accepted_deadline = self._accepted_power_freshness + timedelta(
                    seconds=CURRENT_POWER_STALE_AFTER_S
                )
                return (
                    min(deadline, accepted_deadline) if deadline else accepted_deadline
                )
            return deadline
        if self._accepted_power_freshness is None and self._last_method in {
            "extreme_pending",
            "outlier_ignored",
            "source_changed_reseed",
        }:
            now: datetime = dt_util.utcnow()
            return now
        if self._accepted_power_freshness is not None:
            accepted_deadline = self._accepted_power_freshness + timedelta(
                seconds=CURRENT_POWER_STALE_AFTER_S
            )
            return min(deadline, accepted_deadline) if deadline else accepted_deadline
        return deadline

    def _source_freshness_deadline(self) -> datetime | None:
        """Return the current payload's deadline independently of retained watts."""

        now: datetime = dt_util.utcnow()
        timestamps: list[float] = []
        flows = self._site_energy_flows()
        meta_timestamp = self._site_energy_meta().get("last_report_date")
        current_values, _synthetic_zero_flows = self._current_flow_values()
        for flow_key in current_values:
            source = self._flow_report_date(flows.get(flow_key))
            timestamp = self._parse_sample_timestamp(source or meta_timestamp)
            if timestamp is None:
                # A missing clock cannot be renewed by unrelated core polls.
                if self._source_first_observed is None:
                    self._source_first_observed = now
                timestamp = min(
                    self._source_first_observed.timestamp(),
                    self._last_sample_ts or self._source_first_observed.timestamp(),
                )
            if not math.isfinite(timestamp) or timestamp > now.timestamp() + 60:
                return now
            timestamps.append(timestamp)
        if not timestamps:
            return None
        deadline = datetime.fromtimestamp(min(timestamps), tz=timezone.utc) + timedelta(
            seconds=CURRENT_POWER_STALE_AFTER_S
        )
        return deadline

    def _polled_available(self) -> bool:
        if not super()._polled_available():
            return False
        current_values, _synthetic_zero_flows = self._current_flow_values()
        return (
            bool(current_values)
            or self._power_history.latest(dt_util.utcnow().timestamp()) is not None
        )

    @callback
    def _handle_coordinator_update(self) -> None:
        self._update_averaged_power()
        super()._handle_coordinator_update()

    def _update_averaged_power(self) -> None:
        if self._averaging_enabled:
            self._averaged_value = self._evaluate_power()

    def _polled_native_value(self) -> Any:
        if self._averaging_enabled:
            return self._averaged_value
        return self._evaluate_power()

    def _evaluate_power(self) -> Any:
        previous_sample = self._last_sample_ts
        current_values, synthetic = self._current_flow_values()
        cached = self._power_history.latest(dt_util.utcnow().timestamp())
        source_sample_ts = self._source_sample_timestamp(self._site_energy_flows())
        if cached is not None and (
            not self._has_live_flow_values(current_values, synthetic)
            or (source_sample_ts is not None and source_sample_ts < cached.sampled_ts)
        ):
            # Accepted watts can survive an absent/discarded baseline. Older
            # live reports must not reconstruct an estimate that replaces them.
            self._using_restored_power = True
            return cached.watts
        value = self._calculate_power()
        # Do not present an old zero (or export) as a new demand reading.
        if self._last_method == IMPORT_PENDING:
            self._using_restored_power = False
            self._accepted_power_freshness = None
            return None
        if value is not None and self._last_sample_ts != previous_sample:
            if self._last_method in {
                "lifetime_energy_window",
                "no_change",
                "lifetime_reset",
                "extreme_confirmed",
            }:
                deadline = self._source_freshness_deadline()
                self._accepted_power_freshness = (
                    deadline - timedelta(seconds=CURRENT_POWER_STALE_AFTER_S)
                    if deadline is not None
                    else None
                )
                if (
                    deadline is not None
                    and dt_util.utcnow() < deadline
                    and self._last_sample_ts is not None
                ):
                    self._using_restored_power = False
                    self._power_history.remember(
                        PowerReading(
                            float(value),
                            self._last_sample_ts,
                            (
                                deadline
                                - timedelta(seconds=CURRENT_POWER_STALE_AFTER_S)
                            ).timestamp(),
                            {
                                "sampled_at_utc": self._last_report_date_iso,
                                "method": self._last_method,
                                "last_window_seconds": self._last_window_s,
                            },
                        )
                    )
        if cached is not None and (
            value is None
            or self._using_restored_power
            or self._last_method
            in {
                "seeded",
                "no_live_data",
                "source_changed_reseed",
                "extreme_pending",
                "outlier_ignored",
            }
        ):
            self._using_restored_power = True
            return cached.watts
        return value

    def _calculate_power(self) -> Any:
        """Average accepted cumulative observations over at most 15 minutes."""

        if not self._averaging_enabled:
            return self._calculate_interval_power()

        deadline = self._source_freshness_deadline()
        if deadline is not None and deadline <= dt_util.utcnow():
            self._using_restored_power = True
            return None
        previous_sample = self._last_sample_ts
        value = self._calculate_interval_power()
        current_values, synthetic = self._current_flow_values()
        update = self._average.observe_lifetime(
            timestamp=self._last_sample_ts,
            values=(
                self._last_flow_kwh
                if self._has_live_flow_values(current_values, synthetic)
                else {}
            ),
            signs=self._flow_signs,
            source_clock=self._source_sample_timestamp(self._site_energy_flows())
            is not None,
            advanced=previous_sample != self._last_sample_ts,
            interval=AverageUpdate(value, self._last_window_s, self._last_method),
        )
        if update.watts is not None:
            self._last_power_w = update.watts
        self._last_window_s = update.window_seconds
        self._last_method = update.method
        return update.watts

    def _observe_import_demand(
        self, flows: dict[str, object], source_ts: float | None
    ) -> bool | None:
        """Return expected import, or None if demand continuity was lost."""
        return False

    def _calculate_interval_power(self) -> Any:
        """Advance calculation baselines without renewing rejected power."""

        flows = self._site_energy_flows()
        current_values, synthetic_zero_flows = self._current_flow_values()
        has_live_flow_values = self._has_live_flow_values(
            current_values, synthetic_zero_flows
        )

        source_sample_ts = self._source_sample_timestamp(flows)
        sample_ts, sample_iso = self._sample_timestamp(flows)
        # Placeholder clocks are not cumulative-energy baselines: the first
        # valid source may predate a placeholder's receipt or metadata clock.
        # Real and rejected restored histories still reject repeated/older data.
        if (
            self._last_sample_ts is not None
            and sample_ts <= self._last_sample_ts
            and (
                self._live_flow_sample_count > 0
                or self._last_method not in {"seeded", "no_live_data"}
            )
        ):
            return self._last_power_w if self._live_flow_sample_count >= 2 else None
        self._last_report_date_iso = sample_iso
        import_expected = self._observe_import_demand(flows, source_sample_ts)

        if self._last_flow_kwh:
            for flow_key in self._flow_signs:
                if flow_key in current_values or flow_key not in self._last_flow_kwh:
                    continue
                current_values[flow_key] = 0.0
                synthetic_zero_flows.add(flow_key)

        current_sources = self._current_flow_sources(flows, current_values)
        synthetic_flow_changed = any(
            flow_key in self._last_flow_kwh
            and (
                (flow_key in synthetic_zero_flows)
                != (flow_key in self._synthetic_zero_flows)
            )
            for flow_key in self._flow_signs
        )
        self._synthetic_zero_flows = synthetic_zero_flows
        if not current_values:
            return None
        if not has_live_flow_values:
            # Missing channels are placeholders, never a cumulative-energy
            # baseline. Warmup/reload can temporarily publish no lifetime data.
            self._live_flow_sample_count = 0
            self._clear_restored_live_history(discard_power=True)
            self._extreme_power_validator.clear()
            if self._last_flow_kwh:
                self._last_flow_kwh.update(current_values)
                self._last_energy_ts = sample_ts
                self._last_sample_ts = sample_ts
                self._last_live_flow_sources.update(current_sources)
                self._last_power_w = 0
                self._last_method = "no_live_data"
                self._last_window_s = None
            else:
                self._last_sample_ts = sample_ts
                self._last_power_w = 0
                self._last_method = "seeded"
                self._last_window_s = None
            return 0

        if self._live_flow_sample_count == 0:
            self._previous_live_flow_kwh = {}
            self._previous_live_energy_ts = None
            self._previous_live_sample_ts = None
            self._previous_live_flow_sources = {}
            self._last_flow_kwh = dict(current_values)
            self._last_live_flow_sources = dict(current_sources)
            self._last_energy_ts = sample_ts
            self._last_sample_ts = sample_ts
            self._last_power_w = 0
            self._last_method = "seeded"
            self._last_window_s = None
            self._live_flow_sample_count = 1
            return None

        if not self._last_flow_kwh:
            self._previous_live_flow_kwh = {}
            self._previous_live_energy_ts = None
            self._previous_live_sample_ts = None
            self._previous_live_flow_sources = {}
            self._last_flow_kwh = dict(current_values)
            self._last_live_flow_sources = dict(current_sources)
            self._last_energy_ts = sample_ts
            self._last_sample_ts = sample_ts
            self._last_power_w = 0
            self._last_method = "seeded"
            self._last_window_s = None
            return None

        prior_last_power_w = self._last_power_w
        prior_live_sample_count = self._live_flow_sample_count

        if (
            synthetic_flow_changed
            or self._flow_source_changed(current_values, current_sources)
            or (
                self._averaging_enabled
                and current_values.keys() != self._last_flow_kwh.keys()
            )
        ):
            self._previous_live_flow_kwh = dict(self._last_flow_kwh)
            self._previous_live_energy_ts = self._last_energy_ts
            self._previous_live_sample_ts = self._last_sample_ts
            self._previous_live_flow_sources = dict(self._last_live_flow_sources)
            self._last_flow_kwh = dict(current_values)
            self._last_live_flow_sources = dict(current_sources)
            self._last_energy_ts = sample_ts
            self._last_sample_ts = sample_ts
            self._last_window_s = None
            self._last_method = "source_changed_reseed"
            self._live_flow_sample_count += 1
            self._extreme_power_validator.clear()
            return prior_last_power_w if prior_live_sample_count >= 2 else None

        reset_detected = False
        signed_delta_kwh = 0.0
        previous_live_flow_kwh = dict(self._last_flow_kwh)
        previous_live_energy_ts = self._last_energy_ts
        previous_live_sample_ts = self._last_sample_ts
        previous_live_flow_sources = dict(self._last_live_flow_sources)
        for flow_key, sign in self._flow_signs.items():
            current = current_values.get(flow_key)
            if current is None:
                continue
            previous = self._last_flow_kwh.get(flow_key)
            if previous is None:
                continue
            delta, flow_reset = _lifetime_energy_delta(
                current_kwh=current,
                previous_kwh=previous,
                reset_drop_kwh=self._RESET_DROP_KWH,
            )
            if flow_reset:
                reset_detected = True
                break
            signed_delta_kwh += cast(float, delta) * sign

        self._previous_live_flow_kwh = previous_live_flow_kwh
        self._previous_live_energy_ts = previous_live_energy_ts
        self._previous_live_sample_ts = previous_live_sample_ts
        self._previous_live_flow_sources = previous_live_flow_sources
        self._last_flow_kwh = dict(current_values)
        self._last_live_flow_sources = dict(current_sources)
        self._last_sample_ts = sample_ts

        if reset_detected:
            self._last_energy_ts = sample_ts
            self._last_power_w = 0
            self._last_method = "lifetime_reset"
            self._last_window_s = None
            self._last_reset_at = sample_ts
            self._extreme_power_validator.clear()
            return 0

        # Bound gaps between reports, not the duration of a continuously
        # observed stall. Never spread export over a delayed import window.
        continuous_reports = (
            previous_live_sample_ts is not None
            and sample_ts - previous_live_sample_ts < CURRENT_POWER_STALE_AFTER_S
        )
        if (
            "grid_import" in self._flow_signs
            and previous_live_energy_ts is not None
            and previous_live_energy_ts != previous_live_sample_ts
            and (
                import_expected is None
                or not continuous_reports
                or current_values.get("grid_export")
                != previous_live_flow_kwh.get("grid_export")
                or signed_delta_kwh < 0
            )
        ):
            self._previous_live_energy_ts = previous_live_sample_ts
        window_s = _resolve_lifetime_power_window(
            sample_ts=sample_ts,
            previous_energy_ts=self._previous_live_energy_ts,
            default_window_s=self._DEFAULT_WINDOW_S,
        )
        minimum_window_s = self._minimum_window_seconds(flows, current_values)
        self._last_live_interval_minutes = (
            minimum_window_s / 60.0 if minimum_window_s is not None else None
        )
        if minimum_window_s is not None and window_s < minimum_window_s:
            window_s = minimum_window_s
        self._last_energy_ts = sample_ts
        self._last_window_s = window_s
        self._live_flow_sample_count += 1

        if abs(signed_delta_kwh) <= self._MIN_DELTA_KWH:
            if (
                import_expected
                and continuous_reports
                and "grid_import" not in synthetic_zero_flows
                and "grid_import" in current_values
                and current_values == previous_live_flow_kwh
            ):
                self._last_energy_ts = self._previous_live_energy_ts
                self._last_method = IMPORT_PENDING
                self._extreme_power_validator.clear()
                return None
            self._last_power_w = 0
            self._last_method = "no_change"
            self._extreme_power_validator.clear()
            return 0

        candidate_power_w = _energy_delta_to_power_w(
            signed_delta_kwh,
            window_s=window_s,
        )
        extreme_validation = self._extreme_power_validator.evaluate(
            candidate_power_w, sample_ts=source_sample_ts
        )
        if not extreme_validation.accepted:
            self._last_power_w = prior_last_power_w
            self._last_method = "extreme_pending"
            return prior_last_power_w if prior_live_sample_count >= 2 else None
        if extreme_validation.confirmed_extreme:
            self._last_power_w = candidate_power_w
            self._last_method = "extreme_confirmed"
            return self._last_power_w
        if not site_power_sample_is_plausible(
            candidate_power_w,
            signed_delta_kwh,
            chain(current_values.values(), previous_live_flow_kwh.values()),
        ):
            self._last_power_w = prior_last_power_w
            self._last_method = "outlier_ignored"
            return prior_last_power_w if prior_live_sample_count >= 2 else None
        if (
            self._averaging_enabled
            and self._previous_live_energy_ts is not None
            and previous_live_sample_ts is not None
            and self._previous_live_energy_ts < previous_live_sample_ts
            and "grid_import" in self._flow_signs
        ):
            self._average.spread_delayed_increment(
                end=sample_ts, duration=window_s, increment=signed_delta_kwh
            )
        self._last_power_w = candidate_power_w
        self._last_method = "lifetime_energy_window"
        return self._last_power_w

    def _polled_attributes(self) -> dict[str, object]:
        deadline = self._power_freshness_deadline()
        attrs: dict[str, object] = {
            "sampled_at_utc": self._last_report_date_iso,
            "freshness_reference_utc": (
                (deadline - timedelta(seconds=CURRENT_POWER_STALE_AFTER_S)).isoformat()
                if deadline is not None
                else None
            ),
            "last_flow_kwh": dict(self._last_flow_kwh),
            "last_energy_ts": self._last_energy_ts,
            "last_sample_ts": self._last_sample_ts,
            "last_power_w": self._last_power_w,
            "last_window_seconds": self._last_window_s,
            "last_reset_at": self._last_reset_at,
            "method": self._last_method,
            "source_flows": list(self._flow_signs),
        }

        cached = self._power_history.latest(dt_util.utcnow().timestamp())
        if (
            self._using_restored_power
            and cached is not None
            and (
                self._averaging_enabled
                or self._last_method in {"seeded", "no_live_data"}
                or not self._has_live_flow_values(*self._current_flow_values())
            )
        ):
            attrs.update(cached.attributes)
            attrs["sampled_at_utc"] = datetime.fromtimestamp(
                cached.sampled_ts, tz=timezone.utc
            ).isoformat()
            attrs["freshness_reference_utc"] = datetime.fromtimestamp(
                cached.freshness_ts, tz=timezone.utc
            ).isoformat()
        attrs["using_cached"] = self._using_restored_power
        return attrs

    @property
    def extra_restore_state_data(self) -> ExtraStoredData | None:
        # A reseed or confirmed extreme establishes a valid new point even
        # when its predecessor cannot be restored as watts. The rolling
        # buffer retains that point independently of the unsafe old interval.
        # A synthetic or unidentified flow must still fail legacy validation.
        keep_previous = not (
            self._averaging_enabled
            and self._last_method in {"source_changed_reseed", "extreme_confirmed"}
            and all(key in self._last_live_flow_sources for key in self._last_flow_kwh)
        )
        legacy = _SiteLifetimePowerRestoreData(
            demand=self._demand_sample,
            previous_live_flow_kwh=(
                dict(self._previous_live_flow_kwh) if keep_previous else {}
            ),
            previous_live_energy_ts=(
                self._previous_live_energy_ts if keep_previous else None
            ),
            previous_live_sample_ts=(
                self._previous_live_sample_ts if keep_previous else None
            ),
            last_live_interval_minutes=self._last_live_interval_minutes,
            last_live_flow_sources=dict(self._last_live_flow_sources),
            previous_live_flow_sources=(
                dict(self._previous_live_flow_sources) if keep_previous else {}
            ),
        )

        return PowerStoredData(
            legacy,
            self._power_history,
            {
                "last_flow_kwh": dict(self._last_flow_kwh),
                "last_energy_ts": self._last_energy_ts,
                "last_sample_ts": self._last_sample_ts,
                "last_power_w": self._last_power_w,
                "last_window_seconds": self._last_window_s,
                "last_reset_at": self._last_reset_at,
                "method": self._last_method,
                "last_report_date": self._last_report_date_iso,
                "freshness_reference_utc": (
                    self._accepted_power_freshness.isoformat()
                    if self._accepted_power_freshness is not None
                    else None
                ),
                "averaging_history": self._average.as_dict(),
                "averaging_enabled": self._averaging_enabled,
            },
        )


class EnphaseSiteConsumptionPowerSensor(EnphaseRestorableLiveStatusSensor):
    """Site power balance, with consumption energy as a fallback."""

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Keep the source-state listener and restored power history."""
        super().async_entity_id_changed(old_entity_id)

    _attr_device_class = SensorDeviceClass.POWER
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_registry_enabled_default = True
    _attr_translation_key = "site_consumption_power"
    _unrecorded_attributes = (
        EnphaseRestorableLiveStatusSensor._unrecorded_attributes
        | frozenset({"sampled_at_utc", "last_window_seconds", "method"})
    )

    _DEFAULT_INTERVAL_MINUTES = 5.0
    _MAX_POWER_WINDOW_SECONDS = 1800.0
    _MAX_FUTURE_SKEW_SECONDS = 60.0

    def __init__(self, coord: EnphaseCoordinator) -> None:
        super().__init__(
            coord,
            "site_consumption_power",
            "Consumption Power",
            type_key=None,
        )
        self._balance_power_w: int | None = None
        self._balance_power_ts: float | None = None
        self._balance_sources: dict[str, str] = {}
        self._balance_using_cached = False
        self._balance_source_times: dict[str, object] = {}
        self._balance_source_freshness: dict[str, str] = {}
        self._balance_window_s: float | None = None
        self._balance_sample_ts: float | None = None
        self._average = EnergyPowerAverage()
        self._averaging_enabled = _power_averaging_enabled(coord)
        self._balance_blocker: dict[str, str] | None = None
        self._last_bucket_wh: float | None = None
        self._last_bucket_count: int | None = None
        self._last_start_date: str | None = None
        self._last_energy_ts: float | None = None
        self._last_interval_minutes: float | None = None
        self._last_power_w: int | None = None
        self._last_power_ts: float | None = None
        self._last_window_s: float | None = None
        self._last_method = "seeded"
        self._restored_pending_validation = False
        self._using_cached = False
        self._last_rejection: dict[str, object] | None = None
        self._last_rejected_sample: dict[str, object] | None = None
        self._power_history = PowerHistory()
        self._restored_reading: PowerReading | None = None
        self._power_source_ids: tuple[str, ...] = ()
        self._remove_power_sources: Callable[[], None] | None = None
        self._power_update_handle: asyncio.Handle | None = None
        self._tracking_power_sources = False

    # Pending grid import also affects the bucket fallback, even when the
    # production entity is unavailable and a balance cannot be calculated.
    _POWER_SOURCES = ("grid_power", "current_production_power", "battery_power")

    @callback
    def _bind_power_sources(self) -> None:
        registry = er.async_get(self.hass)
        source_ids = tuple(
            entity_id
            for key in self._POWER_SOURCES
            if (
                entity_id := registry.async_get_entity_id(
                    "sensor", DOMAIN, f"{DOMAIN}_site_{self._coord.site_id}_{key}"
                )
            )
            is not None
        )
        if source_ids == self._power_source_ids:
            return
        self._unbind_power_sources()
        self._power_source_ids = source_ids
        if source_ids:
            self._remove_power_sources = async_track_state_change_event(
                self.hass, source_ids, self._power_source_changed
            )
        self._queue_power_update()

    @callback
    def _unbind_power_sources(self) -> None:
        if self._remove_power_sources is not None:
            self._remove_power_sources()
            self._remove_power_sources = None
        self._power_source_ids = ()

    @callback
    def _power_registry_changed(self, event: Event[Any]) -> None:
        entity_id = event.data["entity_id"]
        old_id = event.data.get("changes", {}).get("entity_id", entity_id)
        entry = er.async_get(self.hass).async_get(entity_id)
        if old_id in self._power_source_ids or (
            entry is not None
            and entry.platform == DOMAIN
            and entry.domain == "sensor"
            and entry.unique_id
            in {
                f"{DOMAIN}_site_{self._coord.site_id}_{key}"
                for key in self._POWER_SOURCES
            }
        ):
            self._bind_power_sources()
            if self._live_frame is not None:
                self._queue_power_update()

    @callback
    def _power_source_changed(self, _event: Event[Any]) -> None:
        if self._live_frame is None:
            self._queue_power_update()

    @callback
    def _queue_power_update(self) -> None:
        if self._power_update_handle is None:
            self._power_update_handle = self.hass.loop.call_soon(
                self._flush_power_update
            )

    @callback
    def _flush_power_update(self) -> None:
        self._power_update_handle = None
        self._process_current_sample()
        self._schedule_freshness_expiry()
        self._update_trial_polled_state()
        self.async_write_ha_state()

    @callback
    def _stop_power_updates(self) -> None:
        self._unbind_power_sources()
        if self._power_update_handle is not None:
            self._power_update_handle.cancel()
            self._power_update_handle = None
        self._tracking_power_sources = False

    def _update_power_balance(self) -> None:
        """Use published source values, including user-selected power units."""
        self._balance_using_cached = self._balance_power_w is not None
        if self.hass is None:
            return
        registry = er.async_get(self.hass)
        sources: dict[str, str] = {}
        source_times: dict[str, object] = {}
        source_freshness: dict[str, str] = {}
        timestamps: list[float] = []
        using_cached = False
        total = 0.0
        windows: list[tuple[float, float]] = []
        for key in self._POWER_SOURCES:
            self._balance_blocker = {"source": key, "reason": "missing_entity"}
            entity_id = registry.async_get_entity_id(
                "sensor", DOMAIN, f"{DOMAIN}_site_{self._coord.site_id}_{key}"
            )
            if entity_id is None:
                if (
                    key == "battery_power"
                    and self._coord.battery_has_encharge is False
                    and self._coord.battery_has_acb is False
                ):
                    continue
                return
            live_status = self._live_status
            state = (
                live_status.polled_state(key)
                if live_status is not None and live_status.snapshot is not None
                else self.hass.states.get(entity_id)
            )
            self._balance_blocker["reason"] = "missing_state"
            if state is None:
                return
            if state.attributes.get("method") == IMPORT_PENDING:
                self._balance_blocker["reason"] = IMPORT_PENDING
                # A fresh consumption bucket can supersede a cached balance
                # while the grid meter has yet to catch up.
                if (
                    self._last_power_w
                    and not self._restored_pending_validation
                    and self._last_power_ts is not None
                    and self._last_power_ts > (self._balance_power_ts or 0)
                ):
                    self._balance_power_w = None
                return
            self._balance_blocker["reason"] = "invalid_power"
            try:
                value = PowerConverter.convert(
                    float(state.state),
                    state.attributes.get("unit_of_measurement"),
                    UnitOfPower.WATT,
                )
            except (TypeError, ValueError, HomeAssistantError):
                return
            if not math.isfinite(value):
                return
            self._balance_blocker["reason"] = "incomplete_source"
            if state.attributes.get("method") in {"seeded", "no_live_data"}:
                return
            window = self._coerce_nonnegative_float(
                state.attributes.get("last_window_seconds")
            )
            sample = _EnphaseSiteLifetimePowerSensor._parse_sample_timestamp(
                state.attributes.get("sampled_at_utc")
            )
            self._balance_blocker["reason"] = "unaligned_window"
            if self._averaging_enabled:
                if window is None or not 0 < window <= WINDOW_SECONDS or sample is None:
                    return
                windows.append((sample, window))
                if any(pair != windows[0] for pair in windows):
                    return
            using_cached |= bool(
                state.attributes.get("using_stale")
                or state.attributes.get("using_cached")
                or state.attributes.get("method")
                in {"source_changed_reseed", "extreme_pending", "outlier_ignored"}
            )
            raw_source_ts = state.attributes.get("sampled_at_utc")
            raw_received_ts = state.attributes.get("cached_at_utc")
            raw_freshness_ts = state.attributes.get("freshness_reference_utc")
            source_ts = _EnphaseSiteLifetimePowerSensor._parse_sample_timestamp(
                raw_source_ts
            )
            received_ts = _EnphaseSiteLifetimePowerSensor._parse_sample_timestamp(
                raw_received_ts
            )
            freshness_ts = _EnphaseSiteLifetimePowerSensor._parse_sample_timestamp(
                raw_freshness_ts
            )
            self._balance_blocker["reason"] = "invalid_timestamp"
            for raw_timestamp, timestamp in (
                (raw_source_ts, source_ts),
                (raw_received_ts, received_ts),
                (raw_freshness_ts, freshness_ts),
            ):
                if raw_timestamp is not None and (
                    timestamp is None
                    or not math.isfinite(timestamp)
                    or timestamp <= 0
                    or self._timestamp_is_too_far_in_future(timestamp)
                ):
                    return
            if (
                key == "current_production_power"
                and received_ts is not None
                and is_idle_power_sample(
                    value,
                    (
                        datetime.fromtimestamp(source_ts, tz=timezone.utc)
                        if source_ts is not None
                        else None
                    ),
                    datetime.fromtimestamp(received_ts, tz=timezone.utc),
                )
            ):
                source_ts = received_ts
            elif received_ts is not None:
                source_ts = (
                    min(source_ts, received_ts)
                    if source_ts is not None
                    else received_ts
                )
            if source_ts is None:
                source_ts = state.last_updated.timestamp()
            if freshness_ts is not None:
                source_ts = min(source_ts, freshness_ts)
            if not math.isfinite(source_ts) or self._timestamp_is_too_far_in_future(
                source_ts
            ):
                return
            self._balance_blocker["reason"] = "stale_source"
            if self._timestamp_age_seconds(source_ts) >= CURRENT_POWER_STALE_AFTER_S:
                return
            total += value
            timestamps.append(source_ts)
            sources[key] = entity_id
            source_times[key] = state.attributes.get("sampled_at_utc")
            source_freshness[key] = datetime.fromtimestamp(
                source_ts, tz=timezone.utc
            ).isoformat()
        balance_ts = min(timestamps)
        self._balance_power_w = max(round(total), 0)
        self._balance_power_ts = balance_ts
        if windows:
            self._balance_sample_ts, self._balance_window_s = windows[0]
        self._balance_sources = sources
        self._balance_source_times = source_times
        self._balance_source_freshness = source_freshness
        self._balance_using_cached = using_cached
        self._balance_blocker = None

    @staticmethod
    def _timestamp_age_seconds(timestamp: float) -> float:
        now = dt_util.utcnow()
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        return float(now.timestamp()) - timestamp

    def _timestamp_is_too_far_in_future(self, timestamp: float) -> bool:
        return self._timestamp_age_seconds(timestamp) < -self._MAX_FUTURE_SKEW_SECONDS

    async def async_added_to_hass(self) -> None:
        await self._async_restore_power()
        self._process_current_sample()
        self._tracking_power_sources = True
        await super().async_added_to_hass()
        self.async_on_remove(
            self.hass.bus.async_listen(
                er.EVENT_ENTITY_REGISTRY_UPDATED, self._power_registry_changed
            )
        )
        self.async_on_remove(self._stop_power_updates)
        self._bind_power_sources()

    async def _async_restore_power(self) -> None:
        last_extra = await self.async_get_last_extra_data()
        raw_extra = power_restore_data(last_extra)
        baseline = raw_extra.get("power_baseline")
        # Untagged beta restore data belongs to the original calculation mode.
        stored_averaging = (
            bool(baseline.get("averaging_enabled", False))
            if isinstance(baseline, dict)
            else False
        )
        if stored_averaging != self._averaging_enabled:
            return
        restored = _SiteConsumptionPowerRestoreData.from_dict(raw_extra)
        self._power_history.restore(
            raw_extra.get("power_history"),
            dt_util.utcnow().timestamp(),
            nonnegative=True,
        )
        self._restored_reading = self._power_history.latest(
            dt_util.utcnow().timestamp()
        )
        if "power_history" not in raw_extra:
            await self._async_restore_power_balance(restored)
        self._schedule_freshness_expiry()
        if (
            restored.latest_bucket_wh is None
            or restored.latest_bucket_wh < 0
            or restored.raw_bucket_count is None
            or restored.raw_bucket_count <= 0
            or restored.energy_ts is None
            or restored.energy_ts <= 0
            or restored.interval_minutes is None
            or restored.interval_minutes <= 0
            or restored.last_power_w is None
            or restored.last_power_w < 0
            or (
                self._averaging_enabled
                and restored.last_power_w >= EXTREME_SITE_POWER_W
            )
            or restored.power_sample_ts is None
            or restored.power_sample_ts <= 0
            or restored.power_sample_ts > restored.energy_ts
        ):
            return
        if self._timestamp_is_too_far_in_future(restored.energy_ts):
            return
        self._last_bucket_wh = restored.latest_bucket_wh
        self._last_bucket_count = restored.raw_bucket_count
        self._last_start_date = restored.start_date
        self._last_energy_ts = restored.energy_ts
        self._last_interval_minutes = restored.interval_minutes
        self._last_power_w = restored.last_power_w
        self._last_power_ts = restored.power_sample_ts
        self._last_window_s = restored.last_window_seconds
        self._last_method = restored.method or "restored"
        self._restored_pending_validation = True
        self._using_cached = restored.power_sample_ts != restored.energy_ts
        self._average.restore(
            (
                baseline.get("averaging_history")
                if self._averaging_enabled and isinstance(baseline, dict)
                else None
            ),
            dt_util.utcnow().timestamp(),
        )
        if (
            self._average.samples
            and self._average.samples[-1][0] != self._last_energy_ts
        ):
            self._average.clear()
        self._schedule_freshness_expiry()

    async def _async_restore_power_balance(
        self, restored: _SiteConsumptionPowerRestoreData
    ) -> None:
        """Bridge startup with a recent reading, independently of delta baselines."""
        if self._balance_power_w is not None:
            return
        power_w = restored.balance_power_w
        timestamp = restored.balance_sample_ts
        if power_w is None and timestamp is None:
            # Older versions recorded the balance and its contributing clocks
            # in the display state. Restore watts with HA's stored unit.
            last_state = await self.async_get_last_state()
            if (
                last_state is None
                or last_state.attributes.get("method") != "power_balance"
            ):
                return
            source_times = last_state.attributes.get("source_sampled_at_utc")
            if not isinstance(source_times, dict):
                return
            keys = {"current_production_power", "grid_power"}
            if (
                self._coord.battery_has_encharge is not False
                or self._coord.battery_has_acb is not False
            ):
                keys.add("battery_power")
            timestamps = [
                _EnphaseSiteLifetimePowerSensor._parse_sample_timestamp(
                    source_times.get(key)
                )
                for key in keys
            ]
            if any(
                stamp is None
                or not math.isfinite(stamp)
                or stamp <= 0
                or self._timestamp_age_seconds(stamp) < 0
                for stamp in timestamps
            ):
                return
            timestamp = min(stamp for stamp in timestamps if stamp is not None)
            power_w = restore_power_w(last_state)
        if (
            power_w is None
            or not 0 <= power_w < EXTREME_SITE_POWER_W
            or timestamp is None
            or timestamp <= 0
            or not 0
            <= self._timestamp_age_seconds(timestamp)
            < CURRENT_POWER_STALE_AFTER_S
        ):
            return
        self._balance_power_w = power_w
        self._balance_power_ts = timestamp
        self._balance_using_cached = True

    @staticmethod
    def _coerce_nonnegative_float(value: object) -> float | None:
        try:
            numeric = float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return None
        return numeric if math.isfinite(numeric) and numeric >= 0 else None

    @staticmethod
    def _coerce_positive_int(value: object) -> int | None:
        numeric = _restore_optional_int_value(value)
        return numeric if numeric is not None and numeric > 0 else None

    def _flow_data(self) -> dict[str, object]:
        energy = getattr(self._coord, "energy", None)
        flows = (
            getattr(energy, "site_energy", None)
            if energy is not None
            else getattr(self._coord, "site_energy", None)
        )
        if not isinstance(flows, dict):
            return {}
        entry = flows.get("consumption")
        if isinstance(entry, SiteEnergyFlow):
            return {
                "latest_bucket_wh": entry.latest_bucket_wh,
                "previous_bucket_wh": entry.previous_bucket_wh,
                "raw_bucket_count": entry.raw_bucket_count,
                "start_date": entry.start_date,
                "last_report_date": entry.last_report_date,
                "update_pending": entry.update_pending,
                "interval_minutes": entry.interval_minutes,
                "power_sample_error": entry.power_sample_error,
            }
        return entry if isinstance(entry, dict) else {}

    @staticmethod
    def _diagnostic_number(value: object) -> float | None:
        try:
            numeric = float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return None
        return numeric if math.isfinite(numeric) else None

    def _reject_sample(
        self, reason: str, data: dict[str, object], *, method: str | None = None
    ) -> None:
        """Retain the last valid reading and a numeric rejection snapshot."""

        self._using_cached = self._last_power_w is not None
        if not self._restored_pending_validation and (
            not self._averaging_enabled or not self._using_cached
        ):
            self._last_method = method or reason
        rejected = {
            "reason": reason,
            "latest_bucket_wh": self._diagnostic_number(data.get("latest_bucket_wh")),
            "previous_bucket_wh": self._diagnostic_number(
                data.get("previous_bucket_wh")
            ),
            "raw_bucket_count": self._diagnostic_number(data.get("raw_bucket_count")),
            "source_timestamp": self._diagnostic_number(
                _EnphaseSiteLifetimePowerSensor._parse_sample_timestamp(
                    data.get("last_report_date")
                )
            ),
            "interval_minutes": self._diagnostic_number(data.get("interval_minutes")),
            "start_date": (
                data.get("start_date")
                if isinstance(data.get("start_date"), str)
                else None
            ),
            "baseline_bucket_wh": self._last_bucket_wh,
            "baseline_bucket_count": self._last_bucket_count,
            "baseline_timestamp": self._last_energy_ts,
            "baseline_start_date": self._last_start_date,
        }
        if rejected != self._last_rejected_sample:
            self._last_rejected_sample = rejected
            self._last_rejection = {
                **rejected,
                "observed_at_utc": dt_util.utcnow().isoformat(),
            }

    def _freshness_deadline(self) -> datetime | None:
        """Bound retained watts by the last valid contributing source sample."""
        if not self._averaging_enabled and not self._tracking_power_sources:
            self._process_current_sample()
        timestamp = (
            self._balance_power_ts
            if self._balance_power_w is not None
            else self._last_power_ts
        )
        if self._restored_reading is not None and self._balance_power_w is None:
            timestamp = self._restored_reading.freshness_ts
        return (
            datetime.fromtimestamp(timestamp, tz=timezone.utc)
            + timedelta(seconds=CURRENT_POWER_STALE_AFTER_S)
            if timestamp is not None
            else None
        )

    def _discard_unvalidated_fallback(self) -> None:
        # The saved bucket cursor can advance without validating saved watts.
        if self._restored_pending_validation:
            self._last_power_w = None
            self._last_power_ts = None
            self._last_window_s = None
            self._using_cached = False

    def _seed(
        self,
        *,
        latest_bucket_wh: float,
        bucket_count: int,
        start_date: str | None,
        energy_ts: float,
        interval_minutes: float,
        method: str,
    ) -> None:
        self._average.clear()
        self._discard_unvalidated_fallback()
        self._last_bucket_wh = latest_bucket_wh
        self._last_bucket_count = bucket_count
        self._last_start_date = start_date
        self._last_energy_ts = energy_ts
        self._last_interval_minutes = interval_minutes
        if not self._averaging_enabled or self._last_power_w is None:
            self._last_method = method
        self._restored_pending_validation = False

    @callback
    def _handle_coordinator_update(self) -> None:
        self._queue_power_update()

    @callback
    def _handle_freshness_expiry(self) -> None:
        self._process_current_sample()
        super()._handle_freshness_expiry()

    def _update_averaged_power(self) -> None:
        if self._averaging_enabled:
            self._process_current_sample()

    def _balance_reading(self) -> PowerReading | None:
        """Use one calculation/freshness clock policy for display and restore."""

        if self._balance_power_w is None or self._balance_power_ts is None:
            return None
        sampled = (
            self._balance_sample_ts
            if self._averaging_enabled and self._balance_sample_ts is not None
            else self._balance_power_ts
        )
        attrs: dict[str, Any] = {
            "method": "power_balance",
            "last_window_seconds": self._balance_window_s,
            "sampled_at_utc": datetime.fromtimestamp(
                sampled, tz=timezone.utc
            ).isoformat(),
            "source_entities": dict(self._balance_sources),
            "source_sampled_at_utc": dict(self._balance_source_times),
        }
        if self._averaging_enabled:
            attrs["freshness_reference_utc"] = datetime.fromtimestamp(
                self._balance_power_ts, tz=timezone.utc
            ).isoformat()
        return PowerReading(
            float(self._balance_power_w), sampled, self._balance_power_ts, attrs
        )

    def _process_current_sample(self) -> None:
        self._process_consumption_sample()
        self._update_power_balance()
        if (
            self._balance_power_ts is not None
            and self._timestamp_age_seconds(self._balance_power_ts)
            >= CURRENT_POWER_STALE_AFTER_S
        ):
            self._balance_power_w = None
        if (
            self._restored_reading is not None
            and self._timestamp_age_seconds(self._restored_reading.freshness_ts)
            >= CURRENT_POWER_STALE_AFTER_S
        ):
            self._restored_reading = None
        reading = self._balance_reading()
        if (
            reading is None
            and not self._restored_pending_validation
            and (self._averaging_enabled or not self._using_cached)
            and self._last_power_w is not None
            and self._last_power_ts is not None
        ):
            attrs: dict[str, Any] = {
                "method": self._last_method,
                "last_window_seconds": self._last_window_s,
                "sampled_at_utc": datetime.fromtimestamp(
                    self._last_power_ts, tz=timezone.utc
                ).isoformat(),
            }
            if self._averaging_enabled:
                attrs["freshness_reference_utc"] = attrs["sampled_at_utc"]
            reading = PowerReading(
                float(self._last_power_w),
                self._last_power_ts,
                self._last_power_ts,
                attrs,
            )
        if (
            reading is not None
            and 0
            <= self._timestamp_age_seconds(reading.freshness_ts)
            < CURRENT_POWER_STALE_AFTER_S
        ):
            if (
                self._restored_reading is None
                or reading.freshness_ts > self._restored_reading.freshness_ts
            ):
                self._restored_reading = None
            self._power_history.remember(reading)
        cached = self._restored_reading if self._balance_power_w is None else None
        energy = getattr(self._coord, "energy", None)
        if energy is not None:
            diagnostics = {
                "last_valid_power_w": (
                    self._balance_power_w
                    if self._balance_power_w is not None
                    else self._last_power_w
                ),
                "last_valid_sample_timestamp": (
                    self._balance_power_ts
                    if self._balance_power_w is not None
                    else self._last_power_ts
                ),
                "retention_seconds": CURRENT_POWER_STALE_AFTER_S,
                "max_window_seconds": self._MAX_POWER_WINDOW_SECONDS,
                "last_window_seconds": (
                    self._balance_window_s
                    if self._balance_power_w is not None
                    else self._last_window_s
                ),
                "using_cached": (
                    self._balance_using_cached
                    if self._balance_power_w is not None
                    else self._using_cached
                ),
                "restored_pending_validation": (
                    self._balance_power_w is None and self._restored_pending_validation
                ),
                "power_balance_w": self._balance_power_w,
                "power_balance_sources": dict(self._balance_sources),
                "power_balance_source_timestamps": dict(self._balance_source_times),
                "power_balance_source_freshness": dict(self._balance_source_freshness),
                "power_balance_blocker": (
                    dict(self._balance_blocker) if self._balance_blocker else None
                ),
                "method": (
                    "power_balance"
                    if self._balance_power_w is not None
                    else self._last_method
                ),
                "last_rejection": self._last_rejection,
            }
            if cached is not None:
                diagnostics.update(
                    {
                        "last_valid_power_w": cached.watts,
                        "last_valid_sample_timestamp": cached.sampled_ts,
                        "last_window_seconds": cached.attributes.get(
                            "last_window_seconds"
                        ),
                        "method": cached.attributes.get("method", self._last_method),
                        "using_cached": True,
                    }
                )
            energy.consumption_power_diagnostics = diagnostics

    def _process_consumption_sample(self) -> None:
        data = self._flow_data()
        if not data:
            self._reject_sample("missing_consumption", data)
            return
        if data.get("update_pending") is True:
            self._reject_sample("update_pending", data)
            return
        if data.get("power_sample_error") is not None:
            self._reject_sample("zero_lifetime_dropout", data, method="invalid_bucket")
            return

        latest_bucket_wh = self._coerce_nonnegative_float(data.get("latest_bucket_wh"))
        bucket_count = self._coerce_positive_int(data.get("raw_bucket_count"))
        energy_ts = _EnphaseSiteLifetimePowerSensor._parse_sample_timestamp(
            data.get("last_report_date")
        )
        interval_minutes = self._coerce_nonnegative_float(data.get("interval_minutes"))
        if interval_minutes is None or interval_minutes <= 0:
            interval_minutes = self._DEFAULT_INTERVAL_MINUTES
        start_date_raw = data.get("start_date")
        start_date = start_date_raw if isinstance(start_date_raw, str) else None

        if latest_bucket_wh is None or bucket_count is None:
            self._reject_sample("invalid_bucket", data)
            return
        if energy_ts is None or not math.isfinite(energy_ts) or energy_ts <= 0:
            self._reject_sample("invalid_timestamp", data)
            return
        if self._timestamp_is_too_far_in_future(energy_ts):
            self._reject_sample("future_timestamp", data)
            return

        if (
            self._last_bucket_wh is None
            or self._last_bucket_count is None
            or self._last_energy_ts is None
            or self._last_interval_minutes is None
        ):
            self._seed(
                latest_bucket_wh=latest_bucket_wh,
                bucket_count=bucket_count,
                start_date=start_date,
                energy_ts=energy_ts,
                interval_minutes=interval_minutes,
                method="seeded",
            )
            return

        if energy_ts == self._last_energy_ts:
            if not self._restored_pending_validation:
                return
            if (
                bucket_count == self._last_bucket_count
                and start_date == self._last_start_date
                and math.isclose(
                    latest_bucket_wh,
                    self._last_bucket_wh,
                    rel_tol=0.0,
                    abs_tol=1e-6,
                )
                and math.isclose(
                    interval_minutes,
                    self._last_interval_minutes,
                    rel_tol=0.0,
                    abs_tol=1e-6,
                )
            ):
                self._restored_pending_validation = False
                self._using_cached = self._last_power_ts != energy_ts
                restored = self._restored_reading
                if (
                    restored is not None
                    and self._last_power_ts == energy_ts == restored.freshness_ts
                    and restored.attributes.get("method") == self._last_method
                    and restored.watts == self._last_power_w
                ):
                    # The cloud confirmed the exact restored bucket reading.
                    self._restored_reading = None
                return
            self._reject_sample("restore_mismatch", data)
            self._seed(
                latest_bucket_wh=latest_bucket_wh,
                bucket_count=bucket_count,
                start_date=start_date,
                energy_ts=energy_ts,
                interval_minutes=interval_minutes,
                method="restore_mismatch",
            )
            return

        elapsed_s = energy_ts - self._last_energy_ts
        interval_s = interval_minutes * 60.0
        if elapsed_s < 0:
            self._reject_sample("out_of_order_timestamp", data)
            return
        # Bound the averaging window independently of retained-value age.
        if max(
            elapsed_s, interval_s
        ) > self._MAX_POWER_WINDOW_SECONDS or not math.isclose(
            interval_minutes,
            self._last_interval_minutes,
            rel_tol=0.0,
            abs_tol=1e-6,
        ):
            self._reject_sample("interval_discontinuity", data)
            self._seed(
                latest_bucket_wh=latest_bucket_wh,
                bucket_count=bucket_count,
                start_date=start_date,
                energy_ts=energy_ts,
                interval_minutes=interval_minutes,
                method="interval_discontinuity",
            )
            return

        delta_wh: float | None = None
        method = "consumption_bucket_delta"
        if (
            start_date == self._last_start_date
            and bucket_count == self._last_bucket_count
        ):
            delta_wh = latest_bucket_wh - self._last_bucket_wh
        elif (
            start_date == self._last_start_date
            and bucket_count == self._last_bucket_count + 1
        ):
            previous_bucket_wh = self._coerce_nonnegative_float(
                data.get("previous_bucket_wh")
            )
            if (
                previous_bucket_wh is not None
                and previous_bucket_wh >= self._last_bucket_wh
            ):
                delta_wh = (
                    previous_bucket_wh - self._last_bucket_wh
                ) + latest_bucket_wh
                method = "consumption_bucket_rollover"

        if delta_wh is not None and delta_wh < 0:
            self._reject_sample("bucket_decreased", data, method="bucket_discontinuity")
            return
        if delta_wh is None:
            self._reject_sample("bucket_discontinuity", data)
            # An incomplete/corrected rollover must not replace a valid bucket.
            if (
                start_date == self._last_start_date
                and bucket_count == self._last_bucket_count + 1
            ):
                return
            self._seed(
                latest_bucket_wh=latest_bucket_wh,
                bucket_count=bucket_count,
                start_date=start_date,
                energy_ts=energy_ts,
                interval_minutes=interval_minutes,
                method="bucket_discontinuity",
            )
            return

        window_s = max(elapsed_s, interval_s)
        if self._averaging_enabled:
            update = self._average.add_delta(
                self._last_energy_ts, energy_ts, delta_wh / 1000, method
            )
        else:
            update = AverageUpdate(
                round(delta_wh * 3600.0 / window_s), window_s, method
            )
        if update.method == "extreme_pending" or update.watts is None:
            self._discard_unvalidated_fallback()
            self._reject_sample("extreme_pending", data)
        else:
            self._last_power_w = max(update.watts, 0)
            self._last_power_ts = energy_ts
            self._using_cached = False
            self._last_window_s = update.window_seconds
            self._last_method = update.method
        # Advance the bucket cursor independently of the accepted power clock.
        self._last_bucket_wh = latest_bucket_wh
        self._last_bucket_count = bucket_count
        self._last_start_date = start_date
        self._last_energy_ts = energy_ts
        self._last_interval_minutes = interval_minutes
        self._restored_pending_validation = False

    def _polled_available(self) -> bool:
        if not self._averaging_enabled and not self._tracking_power_sources:
            self._process_current_sample()
        if not super()._polled_available():
            return False
        return (
            self._restored_reading is not None
            or self._balance_power_w is not None
            or bool(
                self._last_power_w is not None and not self._restored_pending_validation
            )
        )

    def _polled_native_value(self) -> int | None:
        if not self._averaging_enabled and not self._tracking_power_sources:
            self._process_current_sample()
        value = self._balance_power_w
        if value is None:
            value = (
                round(self._restored_reading.watts)
                if self._restored_reading is not None
                else self._last_power_w
            )
        if (
            value == 0
            and self._balance_blocker
            and self._balance_blocker["reason"] == IMPORT_PENDING
        ):
            return None
        return value

    def _polled_attributes(self) -> dict[str, object]:
        if self._restored_reading is not None and self._balance_power_w is None:
            return {
                **self._restored_reading.attributes,
                "sampled_at_utc": datetime.fromtimestamp(
                    self._restored_reading.sampled_ts, tz=timezone.utc
                ).isoformat(),
                "freshness_reference_utc": datetime.fromtimestamp(
                    self._restored_reading.freshness_ts, tz=timezone.utc
                ).isoformat(),
                "using_cached": True,
            }
        reading = self._balance_reading()
        if reading is not None:
            return {**reading.attributes, "using_cached": self._balance_using_cached}
        sampled_at = None
        if self._last_power_ts is not None:
            sampled_at = datetime.fromtimestamp(
                self._last_power_ts, tz=timezone.utc
            ).isoformat()
        return {
            "sampled_at_utc": sampled_at,
            "last_window_seconds": self._last_window_s,
            "method": self._last_method,
            **({"using_cached": True} if self._using_cached else {}),
        }

    @property
    def extra_restore_state_data(self) -> ExtraStoredData | None:
        legacy = _SiteConsumptionPowerRestoreData(
            latest_bucket_wh=self._last_bucket_wh,
            raw_bucket_count=self._last_bucket_count,
            start_date=self._last_start_date,
            energy_ts=self._last_energy_ts,
            interval_minutes=self._last_interval_minutes,
            last_power_w=self._last_power_w,
            last_window_seconds=self._last_window_s,
            method=self._last_method,
            power_sample_ts=self._last_power_ts,
            balance_power_w=self._balance_power_w,
            balance_sample_ts=self._balance_power_ts,
        )

        return PowerStoredData(
            legacy,
            self._power_history,
            {
                "averaging_history": self._average.as_dict(),
                "averaging_enabled": self._averaging_enabled,
            },
        )


class EnphaseGridPowerSensor(_EnphaseSiteLifetimePowerSensor):
    def __init__(self, coord: EnphaseCoordinator) -> None:
        super().__init__(
            coord,
            "grid_power",
            "Grid Power",
            translation_key="site_grid_power",
            flow_signs={"grid_import": 1, "grid_export": -1},
            type_key=None,
        )

    def _observe_import_demand(
        self, flows: dict[str, object], source_ts: float | None
    ) -> bool | None:
        """Distinguish a valid zero-demand interval from an invalid comparison.

        A valid interval can complete a pending import even when demand has
        dropped. An invalid one must discard the extended window immediately.
        """
        previous, self._demand_sample = self._demand_sample, None
        if source_ts is None:
            return None
        # Generator output to local loads is absent from the energy balance.
        if self._coord.inventory_view.has_generator():
            return None
        counters: dict[str, float] = {}
        signs = {
            "solar_production": -1,
            "battery_discharge": -1,
            "battery_charge": 1,
            "consumption": 1,
        }
        for key in signs:
            entry = flows.get(key)
            value = self._coerce_flow_value(entry)
            if value is None:
                continue
            report = self._flow_report_date(entry)
            if self._parse_sample_timestamp(report) != source_ts:
                return None
            counters[key] = value
        self._demand_sample = _DemandSample(
            counters, self._current_flow_sources(flows, counters)
        )
        if (
            "solar_production" not in counters
            or ("battery_charge" in counters) != ("battery_discharge" in counters)
            or (
                "battery_discharge" not in counters
                and (site_has_battery(self._coord) or self._coord.battery_has_acb)
            )
            or previous is None
            or counters.keys() != previous.counters.keys()
            or self._demand_sample.sources != previous.sources
            or any(value < previous.counters[key] for key, value in counters.items())
        ):
            return None
        # Each cumulative counter is rounded to Wh at both endpoints.
        demand = sum(
            signs[key] * (value - previous.counters[key])
            for key, value in counters.items()
        )
        return round(demand * 1000) > len(counters) if math.isfinite(demand) else None


class EnphaseBatteryPowerSensor(_EnphaseSiteLifetimePowerSensor):
    def __init__(self, coord: EnphaseCoordinator) -> None:
        super().__init__(
            coord,
            "battery_power",
            "Battery Power",
            translation_key="site_battery_power",
            flow_signs={"battery_discharge": 1, "battery_charge": -1},
            type_key=None,
        )


class EnphaseDirectionalBatteryPowerSensor(_SiteBaseEntity):
    """One source-window average in a verified group on the IQ Battery device."""

    _attr_device_class = SensorDeviceClass.POWER
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_state_class = SensorStateClass.MEASUREMENT
    _unrecorded_attributes = _SiteBaseEntity._unrecorded_attributes | frozenset(
        {"sampled_at_utc", "last_window_seconds", "using_cached"}
    )

    def __init__(self, coord: EnphaseCoordinator, key: str) -> None:
        super().__init__(coord, key, key, type_key="encharge")
        self._attr_translation_key = key
        self._field = DIRECTIONAL_BATTERY_POWER_FIELDS[key]
        self._averaging_enabled = _power_averaging_enabled(coord)

    def _reading(self) -> DirectionalBatteryPowerReading | None:
        snapshot = self._coord.directional_battery_power_snapshot
        if snapshot is None or snapshot.checkpoint_blocked:
            return None
        restored = snapshot.restored_readings
        if restored is not None:
            return restored.average if self._averaging_enabled else restored.interval
        return snapshot.average if self._averaging_enabled else snapshot.interval

    def _freshness_deadline(self) -> datetime | None:
        reading = self._reading()
        if reading is None:
            return None
        return reading.reported_at + timedelta(seconds=CURRENT_POWER_STALE_AFTER_S)

    @property
    def available(self) -> bool:
        snapshot = self._coord.directional_battery_power_snapshot
        waiting = (
            snapshot is not None
            and not snapshot.qualified
            and not snapshot.checkpoint_blocked
        )
        return (
            (waiting or self._reading() is not None)
            and site_battery_device_available(self._coord)
            and super().available
        )

    @property
    def native_value(self) -> int | None:
        reading = self._reading()
        return reading.watts[self._field] if reading is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        reading = self._reading()
        if reading is None:
            return {}
        snapshot = self._coord.directional_battery_power_snapshot
        assert snapshot is not None
        return {
            "sampled_at_utc": reading.reported_at.isoformat(),
            "last_window_seconds": reading.window_seconds,
            "using_cached": snapshot.restored_readings is not None,
        }


class EnphaseCurrentPowerConsumptionSensor(_EnphaseSiteLifetimePowerSensor):
    """Production average from the same lifetime-energy source as grid/battery."""

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Keep source freshness and restored power on in-place renames."""
        super().async_entity_id_changed(old_entity_id)

    def __init__(self, coord: EnphaseCoordinator) -> None:
        super().__init__(
            coord,
            "current_production_power",
            "Production Power",
            translation_key="current_production_power",
            flow_signs={"solar_production": 1},
            type_key=None,
        )

    def _polled_native_value(self) -> Any:
        value = super()._polled_native_value()
        # Missing/invalid production buckets can establish only placeholders,
        # never a measured zero before two valid observations or saved watts.
        if (
            self._live_flow_sample_count < 2
            and self._power_history.latest(dt_util.utcnow().timestamp()) is None
        ):
            return None
        return value

    async def _async_restore_power(self) -> None:
        await super()._async_restore_power()
        # The entity identity is unchanged, but old get_latest_power readings
        # are not energy-derived averages. Restore only this calculation's data.
        self._power_history.samples = [
            reading
            for reading in self._power_history.samples
            if reading.attributes.get("method")
            in (
                "lifetime_energy_window",
                "no_change",
                "lifetime_reset",
                "extreme_confirmed",
                "restored_lifetime_energy_window",
                "restored_no_change",
                "restored_lifetime_reset",
            )
        ]

    @property
    def device_info(self) -> Any:
        info = _type_device_info(self._coord, "cloud")
        if info is not None:
            return info
        return _cloud_device_info(self._coord.site_id)
