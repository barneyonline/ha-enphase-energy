"""Switch entities for Enphase charger, battery, and schedule controls."""

from __future__ import annotations

from collections.abc import Callable
import logging
import re
from typing import Any, NamedTuple, TypeVar, cast

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import STATE_ON
from homeassistant.core import Event, HomeAssistant, callback as ha_callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import DeviceInfo, EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import AuthSettingsUnavailable
from .battery_schedule_editor import (
    BatteryScheduleEditorEntity,
    DAY_ORDER,
    battery_scheduler_enabled,
)
from .control_updates import control_request_status
from .const import DOMAIN
from .ev_battery_preferences import EV_BATTERY_PREFERENCE_CONTROL
from .entity import (
    battery_write_access_explicitly_denied as _battery_write_access_explicitly_denied,
)
from .entity import battery_write_access_confirmed as _battery_write_access_confirmed
from .coordinator import EnphaseCoordinator
from .entity import (
    ChargerAuthEntity,
    EnphaseBaseEntity,
    battery_schedule_extra_state_attributes,
)
from .entity_cleanup import prune_managed_entities
from .evse_schedule_editor import (
    EvseScheduleEditorEntity,
    DAY_ORDER as EVSE_DAY_ORDER,
    evse_schedule_editor_active,
)
from .evse_runtime import FAST_TOGGLE_POLL_HOLD_S
from .log_redaction import redact_identifier
from .runtime_helpers import (
    inventory_type_available as _type_available,
    inventory_type_device_info as _type_device_info,
)
from .runtime_data import EnphaseConfigEntry, EnphaseRuntimeData, get_runtime_data
from .serial_entity_metadata import (
    CHARGER_SCHEDULE_DAY_SWITCH_SUFFIXES,
    CHARGER_SWITCH_UNIQUE_SUFFIXES,
)
from .service_validation import raise_translated_service_validation
from .state_models import AIGridControl

PARALLEL_UPDATES = 0
_LOGGER = logging.getLogger(__name__)
_AUTO_SUFFIX_RE = re.compile(r"^\d+$")
_CallbackT = TypeVar("_CallbackT", bound=Callable[..., object])
callback = cast(Callable[[_CallbackT], _CallbackT], ha_callback)


def _write_state_if_available(entity: SwitchEntity) -> None:
    """Push the local entity state when coordinator fields changed synchronously."""

    if getattr(entity, "hass", None) is None or not getattr(entity, "entity_id", None):
        return
    entity.async_write_ha_state()


def _switch_value(
    coord: EnphaseCoordinator,
    control: str,
    fallback: bool | None,
    serial: str | None = None,
) -> bool | None:
    """Show a pending toggle without changing confirmed telemetry or companion values."""
    tracker = getattr(coord, "control_updates", None)
    if tracker is None:
        return fallback
    return cast(bool | None, tracker.switch_value(control, serial, fallback))


def _effective_storm_guard_state(coord: EnphaseCoordinator) -> str | None:
    """Return the displayed Storm Guard setting."""

    enabled = _switch_value(
        coord,
        "storm_guard",
        getattr(coord, "storm_guard_state", None) == "enabled",
    )
    return "enabled" if enabled else "disabled"


def _is_disabled_by_integration(disabled_by: object) -> bool:
    if disabled_by is None:
        return False
    return getattr(disabled_by, "value", disabled_by) == "integration"


def _reenable_integration_disabled_entity(
    ent_reg: er.EntityRegistry, *, domain: str, unique_id: str
) -> None:
    entity_id = ent_reg.async_get_entity_id(domain, DOMAIN, unique_id)
    if entity_id is None:
        return
    reg_entry = ent_reg.async_get(entity_id)
    if reg_entry is None:
        return
    if not _is_disabled_by_integration(getattr(reg_entry, "disabled_by", None)):
        return
    ent_reg.async_update_entity(entity_id, disabled_by=None)


def _switch_entity_id_migrations(coord: EnphaseCoordinator) -> dict[str, str]:
    return {
        f"{DOMAIN}_site_{coord.site_id}_charge_from_grid_schedule": (
            "switch.charge_from_grid_schedule"
        )
    }


def _migrate_storm_guard_evse_entity_id(current_entity_id: str) -> str | None:
    """Return canonical EVSE storm guard entity_id preserving numeric suffixes."""

    # Home Assistant may append numeric suffixes after entity collisions; keep
    # those user-visible IDs stable during the spelling migration.
    base_entity_id = current_entity_id
    numeric_suffix = ""
    base, _, suffix = current_entity_id.rpartition("_")
    if base and _AUTO_SUFFIX_RE.fullmatch(suffix):
        base_entity_id = base
        numeric_suffix = f"_{suffix}"
    if not base_entity_id.endswith("_storm_guard_ev_charge"):
        return None
    return (
        f"{base_entity_id[: -len('_storm_guard_ev_charge')]}"
        f"_storm_guard_evse_charge{numeric_suffix}"
    )


def _migrated_switch_entity_id(
    current_entity_id: str, target_entity_id: str
) -> str | None:
    """Return canonical ID target for migration, preserving numeric suffixes."""
    if current_entity_id == target_entity_id:
        return None

    target_prefix = f"{target_entity_id}_"
    if current_entity_id.startswith(target_prefix):
        suffix = current_entity_id[len(target_prefix) :]
        if _AUTO_SUFFIX_RE.fullmatch(suffix):
            return None

    base, _, suffix = current_entity_id.rpartition("_")
    if base and _AUTO_SUFFIX_RE.fullmatch(suffix):
        return f"{target_entity_id}_{suffix}"
    return target_entity_id


def _site_has_battery(coord: EnphaseCoordinator) -> bool:
    has_encharge = getattr(coord, "battery_has_encharge", None)
    return has_encharge is not False


def _storm_guard_visible(coord: EnphaseCoordinator) -> bool:
    show_storm_guard = getattr(coord, "battery_show_storm_guard", None)
    return show_storm_guard is not False


def _charge_from_grid_retained(coord: EnphaseCoordinator) -> bool:
    if getattr(coord, "battery_system_task", None) is True:
        return False
    cfg_show = getattr(coord, "battery_cfg_control_show", None)
    if cfg_show is False:
        return False
    if (
        cfg_show is None
        and getattr(coord, "_battery_hide_charge_from_grid", None) is True
    ):
        return False
    if getattr(coord, "battery_cfg_control_locked", None) is True:
        return False
    return True


def _charge_from_grid_schedule_retained(coord: EnphaseCoordinator) -> bool:
    if not _charge_from_grid_retained(coord):
        return False
    show_day_schedule = getattr(coord, "battery_cfg_control_show_day_schedule", None)
    if show_day_schedule is False:
        return False
    force_supported = getattr(
        coord,
        "battery_cfg_control_force_schedule_supported",
        None,
    )
    return force_supported is not False


def _power_match_retained(coord: EnphaseCoordinator) -> bool:
    control = getattr(coord, "battery_power_match_control", None)
    if not isinstance(control, dict):
        return False
    return (
        control.get("show") is True
        and isinstance(control.get("enabled"), bool)
        and control.get("locked") is not True
    )


def _grid_switch_available(
    coord: EnphaseCoordinator, family: AIGridControl, manual_available: bool
) -> bool:
    if not _type_available(coord, "encharge"):
        return False
    if getattr(coord, "battery_ai_optimisation_active", False) is True:
        return coord.battery_ai_managed_grid_control_state(family) is not None
    return manual_available and not _battery_write_access_explicitly_denied(coord)


def _add_grid_switch_read_only(
    coord: EnphaseCoordinator, attrs: dict[str, object]
) -> dict[str, object]:
    if coord.battery_ai_optimisation_blocks_writes:
        attrs["read_only"] = True
    return attrs


def _grid_schedule_switch_attributes(
    coord: EnphaseCoordinator, control: AIGridControl, attrs: dict[str, object]
) -> dict[str, object]:
    if coord.battery_ai_optimisation_active:
        attrs = battery_schedule_extra_state_attributes(
            coord, schedule_enabled=coord.battery_ai_managed_grid_control_state(control)
        )
    return _add_grid_switch_read_only(coord, attrs)


def _retained_site_switch_keys(
    coord: EnphaseCoordinator, entry: EnphaseConfigEntry | None = None
) -> set[str]:
    retained: set[str] = set()
    client = getattr(coord, "client", None)
    if (
        _site_has_battery(coord)
        and _type_available(coord, "envoy")
        and not _battery_write_access_explicitly_denied(coord)
        and _storm_guard_visible(coord)
    ):
        retained.add("storm_guard")
    if _type_available(
        coord, "encharge"
    ) and not _battery_write_access_explicitly_denied(coord):
        if getattr(coord, "savings_use_battery_switch_available", None) is not False:
            retained.add("savings_use_battery_after_peak")
        if _power_match_retained(coord):
            retained.add("power_match")
    for key, spec in _GRID_SWITCHES.items():
        if _grid_switch_available(coord, spec.control, spec.retain_manual(coord)):
            retained.add(key)
    if (
        battery_scheduler_enabled(entry)
        and _site_has_battery(coord)
        and _type_available(coord, "encharge")
        and callable(getattr(client, "battery_schedules", None))
        and callable(getattr(client, "create_battery_schedule", None))
        and callable(getattr(client, "update_battery_schedule", None))
        and callable(getattr(client, "delete_battery_schedule", None))
    ):
        for day_key, _ in DAY_ORDER:
            retained.add(f"battery_schedule_edit_{day_key}")
    return retained


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EnphaseConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    runtime = get_runtime_data(entry)
    coord: EnphaseCoordinator = runtime.coordinator
    ent_reg = er.async_get(hass)
    rename_by_unique = _switch_entity_id_migrations(coord)
    for registry_entry in er.async_entries_for_config_entry(ent_reg, entry.entry_id):
        target_entity_id = rename_by_unique.get(registry_entry.unique_id)
        if target_entity_id is not None:
            migrated_entity_id = _migrated_switch_entity_id(
                registry_entry.entity_id, target_entity_id
            )
        elif getattr(registry_entry, "unique_id", "").endswith(
            "_storm_guard_evse_charge"
        ):
            migrated_entity_id = _migrate_storm_guard_evse_entity_id(
                registry_entry.entity_id
            )
        else:
            continue
        if migrated_entity_id is None:
            continue
        try:
            ent_reg.async_update_entity(
                registry_entry.entity_id,
                new_entity_id=migrated_entity_id,
            )
        except ValueError:
            _LOGGER.debug(
                "Could not rename switch during migration (%s -> %s)",
                redact_identifier(registry_entry.entity_id),
                redact_identifier(migrated_entity_id),
            )

    site_entity_keys: set[str] = set()
    known_serials: set[str] = set()
    known_storm_guard: set[str] = set()
    known_green_battery: set[str] = set()
    known_phase: set[str] = set()
    known_app_auth: set[str] = set()
    known_rfid_auth: set[str] = set()
    known_evse_schedule_days: set[tuple[str, str]] = set()

    @callback
    def _async_sync_site_entities() -> None:
        inventory_ready = bool(getattr(coord, "_devices_inventory_ready", False))
        site_entities: list[SwitchEntity] = []
        retain_site_entity_keys = _retained_site_switch_keys(coord, entry)
        # Wait for gateway discovery so the switch has a stable device on first setup.
        if (
            "live_power" not in site_entity_keys
            and _type_available(coord, "envoy")
            and _type_device_info(coord, "envoy") is not None
        ):
            site_entities.append(LivePowerSwitch(runtime))
            site_entity_keys.add("live_power")
        if (
            (
                getattr(coord, "battery_profile", None) is None
                or getattr(coord, "battery_ai_optimisation_blocks_writes", False)
                is True
            )
            and _site_has_battery(coord)
            and _type_available(coord, "encharge")
        ):
            for key in _GRID_SWITCHES:
                if (
                    ent_reg.async_get_entity_id(
                        "switch", DOMAIN, f"{DOMAIN}_site_{coord.site_id}_{key}"
                    )
                    is not None
                ):
                    retain_site_entity_keys.add(key)
        power_match_unique_id = f"{DOMAIN}_site_{coord.site_id}_power_match"
        registered_power_match_entity_id = ent_reg.async_get_entity_id(
            "switch", DOMAIN, power_match_unique_id
        )
        if (
            isinstance(registered_power_match_entity_id, str)
            and registered_power_match_entity_id
            and _site_has_battery(coord)
            and _type_available(coord, "encharge")
        ):
            retain_site_entity_keys.add("power_match")
        if (
            "storm_guard" in retain_site_entity_keys
            and "storm_guard" not in site_entity_keys
            and _site_has_battery(coord)
            and _type_available(coord, "envoy")
        ):
            site_entities.append(StormGuardSwitch(coord))
            site_entity_keys.add("storm_guard")
        if _site_has_battery(coord) and _type_available(coord, "encharge"):
            if (
                "savings_use_battery_after_peak" in retain_site_entity_keys
                and "savings_use_battery_after_peak" not in site_entity_keys
            ):
                site_entities.append(SavingsUseBatteryAfterPeakSwitch(coord))
                site_entity_keys.add("savings_use_battery_after_peak")
            if (
                "power_match" in retain_site_entity_keys
                and "power_match" not in site_entity_keys
            ):
                site_entities.append(PowerMatchSwitch(coord))
                site_entity_keys.add("power_match")
            for key, spec in _GRID_SWITCHES.items():
                if key in retain_site_entity_keys and key not in site_entity_keys:
                    site_entities.append(spec.factory(coord))
                    site_entity_keys.add(key)
        if _site_has_battery(coord) and _type_available(coord, "encharge"):
            for day_key, _ in DAY_ORDER:
                edit_key = f"battery_schedule_edit_{day_key}"
                if (
                    edit_key in retain_site_entity_keys
                    and edit_key not in site_entity_keys
                ):
                    _reenable_integration_disabled_entity(
                        ent_reg,
                        domain="switch",
                        unique_id=f"{DOMAIN}_site_{coord.site_id}_{edit_key}",
                    )
                    site_entities.append(
                        BatteryScheduleEditorDaySwitch(coord, entry, day_key=day_key)
                    )
                    site_entity_keys.add(edit_key)
        if site_entities:
            async_add_entities(site_entities, update_before_add=False)
        if not _site_has_battery(coord):
            site_entity_keys.difference_update(
                {
                    "storm_guard",
                    "savings_use_battery_after_peak",
                    "power_match",
                    *_GRID_SWITCHES,
                    *(f"battery_schedule_edit_{day_key}" for day_key, _ in DAY_ORDER),
                }
            )
        elif not _type_available(coord, "encharge"):
            site_entity_keys.difference_update(
                {
                    "savings_use_battery_after_peak",
                    "power_match",
                    *_GRID_SWITCHES,
                    *(f"battery_schedule_edit_{day_key}" for day_key, _ in DAY_ORDER),
                }
            )
        if not _type_available(coord, "envoy"):
            site_entity_keys.discard("storm_guard")
        if not inventory_ready:
            return
        prune_managed_entities(
            ent_reg,
            entry.entry_id,
            domain="switch",
            active_unique_ids={
                f"{DOMAIN}_site_{coord.site_id}_{key}" for key in site_entity_keys
            },
            is_managed=lambda unique_id: unique_id
            in {
                f"{DOMAIN}_site_{coord.site_id}_storm_guard",
                f"{DOMAIN}_site_{coord.site_id}_savings_use_battery_after_peak",
                f"{DOMAIN}_site_{coord.site_id}_power_match",
                *(f"{DOMAIN}_site_{coord.site_id}_{key}" for key in _GRID_SWITCHES),
                *(
                    f"{DOMAIN}_site_{coord.site_id}_battery_schedule_edit_{day_key}"
                    for day_key, _ in DAY_ORDER
                ),
                *(
                    f"{DOMAIN}_site_{coord.site_id}_battery_new_schedule_{day_key}"
                    for day_key, _ in DAY_ORDER
                ),
            },
        )

    @callback
    def _async_sync_chargers() -> None:
        _async_sync_site_entities()
        inventory_ready = bool(getattr(coord, "_devices_inventory_ready", False))
        site_has_battery = _site_has_battery(coord)
        current_serials = {sn for sn in coord.iter_serials() if sn}
        serials = [sn for sn in current_serials if sn not in known_serials]
        entities: list[SwitchEntity] = []
        if serials:
            entities.extend(ChargingSwitch(coord, sn) for sn in serials)
        retain_storm_guard = (
            current_serials
            if site_has_battery and _storm_guard_visible(coord)
            else set()
        )
        if _battery_write_access_confirmed(coord):
            for sn in retain_storm_guard - known_storm_guard:
                entities.append(StormGuardEvseSwitch(coord, sn))
                known_storm_guard.add(sn)
        data_source = coord.data or {}
        retain_green_battery: set[str] = set()
        retain_app_auth: set[str] = set()
        retain_rfid_auth: set[str] = set()
        if isinstance(data_source, dict):
            if site_has_battery:
                site_preferences_discovered = (
                    getattr(coord, "battery_ev_preferences_discovered", False) is True
                )
                for sn in coord.iter_serials():
                    if not sn:
                        continue
                    data = data_source.get(sn) or {}
                    # Keep registry identity through optional endpoint warmup/failure.
                    if (
                        sn in known_green_battery
                        or ent_reg.async_get_entity_id(
                            "switch", DOMAIN, f"{DOMAIN}_{sn}_green_battery"
                        )
                        is not None
                    ):
                        retain_green_battery.add(sn)
                    supported = (
                        data.get("green_battery_supported") is True
                        or site_preferences_discovered
                    )
                    if supported:
                        retain_green_battery.add(sn)
                    if supported and sn not in known_green_battery:
                        entities.append(GreenBatterySwitch(coord, sn))
                        known_green_battery.add(sn)
            for sn in coord.iter_serials():
                if not sn:
                    continue
                data = data_source.get(sn) or {}
                if (
                    sn not in known_phase
                    and coord.evse_runtime.automatic_phase_switching(sn) is not None
                ):
                    entities.append(AutomaticPhaseSwitchingSwitch(coord, sn))
                    known_phase.add(sn)
                app_supported = data.get("app_auth_supported")
                # An unavailable settings endpoint does not withdraw support.
                if app_supported is not False:
                    retain_app_auth.add(sn)
                if app_supported is True and sn not in known_app_auth:
                    entities.append(AppAuthenticationSwitch(coord, sn))
                    known_app_auth.add(sn)
                rfid_supported = data.get("rfid_auth_supported")
                if rfid_supported is not False:
                    retain_rfid_auth.add(sn)
                if rfid_supported is True and sn not in known_rfid_auth:
                    entities.append(RfidAuthenticationSwitch(coord, sn))
                    known_rfid_auth.add(sn)
        if evse_schedule_editor_active(coord, entry):
            for sn in current_serials:
                for day_key, _day in EVSE_DAY_ORDER:
                    key = (sn, day_key)
                    if key in known_evse_schedule_days:
                        continue
                    _reenable_integration_disabled_entity(
                        ent_reg,
                        domain="switch",
                        unique_id=f"{DOMAIN}_{sn}_schedule_edit_{day_key}",
                    )
                    entities.append(
                        EvseScheduleEditorDaySwitch(coord, entry, sn, day_key)
                    )
                    known_evse_schedule_days.add(key)
        if entities:
            async_add_entities(entities, update_before_add=False)
        known_serials.intersection_update(current_serials)
        known_serials.update(serials)
        known_storm_guard.intersection_update(retain_storm_guard)
        known_green_battery.intersection_update(retain_green_battery)
        known_phase.intersection_update(current_serials)
        known_app_auth.intersection_update(retain_app_auth)
        known_rfid_auth.intersection_update(retain_rfid_auth)
        known_evse_schedule_days.intersection_update(
            {
                (sn, day_key)
                for sn in current_serials
                for day_key, _day in EVSE_DAY_ORDER
            }
        )
        if not inventory_ready:
            return
        active_unique_ids = {f"{DOMAIN}_{sn}_charging_switch" for sn in current_serials}
        active_unique_ids.update(
            f"{DOMAIN}_{sn}_storm_guard_evse_charge" for sn in retain_storm_guard
        )
        active_unique_ids.update(
            f"{DOMAIN}_{sn}_green_battery" for sn in retain_green_battery
        )
        # Preserve the registry entry while optional config and flags warm up.
        active_unique_ids.update(
            f"{DOMAIN}_{sn}_automatic_phase_switching" for sn in current_serials
        )
        active_unique_ids.update(
            f"{DOMAIN}_{sn}_app_authentication" for sn in retain_app_auth
        )
        active_unique_ids.update(
            f"{DOMAIN}_{sn}_rfid_authentication" for sn in retain_rfid_auth
        )
        if evse_schedule_editor_active(coord, entry):
            active_unique_ids.update(
                f"{DOMAIN}_{sn}_schedule_edit_{day_key}"
                for sn in current_serials
                for day_key, _day in EVSE_DAY_ORDER
            )
        prune_managed_entities(
            ent_reg,
            entry.entry_id,
            domain="switch",
            active_unique_ids=active_unique_ids,
            is_managed=lambda unique_id: (
                unique_id.endswith(CHARGER_SWITCH_UNIQUE_SUFFIXES)
                or (
                    unique_id.endswith(CHARGER_SCHEDULE_DAY_SWITCH_SUFFIXES)
                    and not unique_id.startswith(f"{DOMAIN}_site_")
                )
            ),
        )

    add_topology_listener = getattr(coord, "async_add_topology_listener", None)
    if callable(add_topology_listener):
        entry.async_on_unload(add_topology_listener(_async_sync_chargers))
    add_listener = getattr(coord, "async_add_listener", None)
    if callable(add_listener):
        entry.async_on_unload(add_listener(_async_sync_chargers))
    _async_sync_chargers()


class LivePowerSwitch(CoordinatorEntity, SwitchEntity):  # type: ignore[misc]
    """Toggle the site's bounded Live Power session."""

    _attr_has_entity_name = True
    _attr_translation_key = "live_power"

    def __init__(self, runtime: EnphaseRuntimeData) -> None:
        coord = runtime.coordinator
        super().__init__(coord)
        self._coord = coord
        self._entry_runtime = runtime
        self._runtime = runtime.live_status
        self._attr_unique_id = f"{DOMAIN}_site_{coord.site_id}_live_power"

    @property
    def device_info(self) -> DeviceInfo | None:
        return _type_device_info(self._coord, "envoy")

    @property
    def available(self) -> bool:
        return (
            self._runtime.sensors_ready
            and self._coord.inventory_view.primary_gateway_serial() is not None
        )

    @property
    def is_on(self) -> bool:
        return self._runtime.live_power_active

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        runtime = self._runtime
        registry = er.async_get(self.hass)
        site_prefix = f"{DOMAIN}_site_{self._coord.site_id}"
        return {
            "power_entities": runtime.sensor_entity_ids,
            "context_entities": {
                "grid_mode": registry.async_get_entity_id(
                    "sensor", DOMAIN, f"{site_prefix}_grid_mode"
                ),
                "system_profile": registry.async_get_entity_id(
                    "sensor", DOMAIN, f"{site_prefix}_system_profile_status"
                ),
                "system_profile_select": registry.async_get_entity_id(
                    "select", DOMAIN, f"{site_prefix}_system_profile"
                ),
                "charger_plugs": [
                    entity_id
                    for serial in self._coord.iter_serials()
                    if (
                        entity_id := registry.async_get_entity_id(
                            "binary_sensor", DOMAIN, f"{DOMAIN}_{serial}_plugged"
                        )
                    )
                    is not None
                ],
                "charger_power": [
                    entity_id
                    for serial in self._coord.iter_serials()
                    if (
                        entity_id := registry.async_get_entity_id(
                            "sensor", DOMAIN, f"{DOMAIN}_{serial}_power"
                        )
                    )
                    is not None
                ],
            },
            "source": runtime.source,
            "session_ends_at": (
                runtime.live_power_ends_at.isoformat()
                if runtime.live_power_ends_at is not None
                else None
            ),
        }

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._runtime.subscribe_session(self.async_write_ha_state))
        self.async_on_remove(
            self.hass.bus.async_listen(
                er.EVENT_ENTITY_REGISTRY_UPDATED, self._context_registry_changed
            )
        )

    @callback
    def _context_registry_changed(self, event: Event[Any]) -> None:
        registered = er.async_get(self.hass).async_get(event.data["entity_id"])
        if (
            registered is not None
            and self.registry_entry is not None
            and registered.config_entry_id == self.registry_entry.config_entry_id
            and registered.translation_key
            in {
                "grid_mode",
                "system_profile_status",
                "system_profile",
                "plugged_in",
                "power",
            }
        ):
            self.async_write_ha_state()

    async def async_turn_on(self, **kwargs: Any) -> None:
        if not self._entry_runtime.start_live_power(self.hass):
            raise_translated_service_validation(
                translation_domain=DOMAIN,
                translation_key="live_status_site_unavailable",
                message="The selected Enphase site is unavailable. Select a loaded site.",
            )

    async def async_turn_off(self, **kwargs: Any) -> None:
        if self.is_on:
            await self._runtime.async_stop()


class StormGuardSwitch(CoordinatorEntity, SwitchEntity):  # type: ignore[misc]
    _attr_has_entity_name = True
    _attr_translation_key = "storm_guard"

    def __init__(self, coord: EnphaseCoordinator) -> None:
        super().__init__(coord)
        self._coord = coord
        self._attr_unique_id = f"{DOMAIN}_site_{coord.site_id}_storm_guard"

    @property
    def available(self) -> bool:
        if not super().available:
            return False
        if _battery_write_access_explicitly_denied(self._coord):
            return False
        if not _storm_guard_visible(self._coord):
            return False
        if not _type_available(self._coord, "envoy"):
            return False
        return self._coord.storm_guard_state is not None

    @property
    def is_on(self) -> bool:
        return _effective_storm_guard_state(self._coord) == "enabled"

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._coord.async_set_storm_guard_enabled(True)
        _write_state_if_available(self)
        self._coord.kick_fast(FAST_TOGGLE_POLL_HOLD_S)
        await self._coord.async_request_refresh()

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._coord.async_set_storm_guard_enabled(False)
        _write_state_if_available(self)
        self._coord.kick_fast(FAST_TOGGLE_POLL_HOLD_S)
        await self._coord.async_request_refresh()

    @property
    def device_info(self) -> DeviceInfo:
        info = _type_device_info(self._coord, "envoy")
        if info is not None:
            return info
        return DeviceInfo(
            identifiers={(DOMAIN, f"type:{self._coord.site_id}:envoy")},
            manufacturer="Enphase",
        )


class SavingsUseBatteryAfterPeakSwitch(CoordinatorEntity, SwitchEntity):  # type: ignore[misc]
    _attr_has_entity_name = True
    _attr_translation_key = "savings_use_battery_after_peak"

    def __init__(self, coord: EnphaseCoordinator) -> None:
        super().__init__(coord)
        self._coord = coord
        self._attr_unique_id = (
            f"{DOMAIN}_site_{coord.site_id}_savings_use_battery_after_peak"
        )

    @property
    def available(self) -> bool:
        if not super().available:
            return False
        return (
            _type_available(self._coord, "encharge")
            and not _battery_write_access_explicitly_denied(self._coord)
            and not self._coord.battery_settings_read_failed
            and self._coord.savings_use_battery_switch_available
        )

    @property
    def is_on(self) -> bool:
        return bool(
            _switch_value(
                self._coord,
                "savings_use_battery_after_peak",
                self._coord.savings_use_battery_after_peak,
            )
        )

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._coord.async_set_savings_use_battery_after_peak(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._coord.async_set_savings_use_battery_after_peak(False)

    @property
    def device_info(self) -> DeviceInfo:
        info = _type_device_info(self._coord, "encharge")
        if info is not None:
            return info
        return DeviceInfo(
            identifiers={(DOMAIN, f"type:{self._coord.site_id}:encharge")},
            manufacturer="Enphase",
        )


class ChargeFromGridSwitch(CoordinatorEntity, SwitchEntity):  # type: ignore[misc]
    _attr_has_entity_name = True
    _attr_translation_key = "charge_from_grid"

    def __init__(self, coord: EnphaseCoordinator) -> None:
        super().__init__(coord)
        self._coord = coord
        self._attr_unique_id = f"{DOMAIN}_site_{coord.site_id}_charge_from_grid"

    @property
    def available(self) -> bool:
        return bool(
            super().available
            and not self._coord.battery_settings_read_failed
            and _grid_switch_available(
                self._coord, "cfg", self._coord.charge_from_grid_control_available
            )
        )

    @property
    def is_on(self) -> bool:
        managed = self._coord.battery_ai_managed_grid_control_state("cfg")
        if managed is not None:
            return managed
        return bool(
            _switch_value(
                self._coord,
                "charge_from_grid",
                self._coord.battery_charge_from_grid_enabled,
            )
        )

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        return _add_grid_switch_read_only(
            self._coord, battery_schedule_extra_state_attributes(self._coord)
        )

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._coord.async_set_charge_from_grid(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._coord.async_set_charge_from_grid(False)

    @property
    def device_info(self) -> DeviceInfo:
        info = _type_device_info(self._coord, "encharge")
        if info is not None:
            return info
        return DeviceInfo(
            identifiers={(DOMAIN, f"type:{self._coord.site_id}:encharge")},
            manufacturer="Enphase",
        )


class PowerMatchSwitch(CoordinatorEntity, SwitchEntity):  # type: ignore[misc]
    _attr_has_entity_name = True
    _attr_translation_key = "power_match"

    def __init__(self, coord: EnphaseCoordinator) -> None:
        super().__init__(coord)
        self._coord = coord
        self._attr_unique_id = f"{DOMAIN}_site_{coord.site_id}_power_match"

    @property
    def available(self) -> bool:
        if not super().available:
            return False
        return (
            _type_available(self._coord, "encharge")
            and not _battery_write_access_explicitly_denied(self._coord)
            and not self._coord.battery_settings_read_failed
            and self._coord.power_match_control_available
        )

    @property
    def is_on(self) -> bool:
        return (
            _switch_value(
                self._coord,
                "power_match",
                self._coord.battery_power_match_enabled,
            )
            is True
        )

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        return battery_schedule_extra_state_attributes(self._coord)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._coord.async_set_power_match(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._coord.async_set_power_match(False)

    @property
    def device_info(self) -> DeviceInfo:
        info = _type_device_info(self._coord, "encharge")
        if info is not None:
            return info
        return DeviceInfo(
            identifiers={(DOMAIN, f"type:{self._coord.site_id}:encharge")},
            manufacturer="Enphase",
        )


class ChargeFromGridScheduleSwitch(CoordinatorEntity, SwitchEntity):  # type: ignore[misc]
    _attr_has_entity_name = True
    _attr_translation_key = "charge_from_grid_schedule"

    def __init__(self, coord: EnphaseCoordinator) -> None:
        super().__init__(coord)
        self._coord = coord
        self._attr_unique_id = (
            f"{DOMAIN}_site_{coord.site_id}_charge_from_grid_schedule"
        )

    @property
    def suggested_object_id(self) -> str | None:
        return "charge_from_grid_schedule"

    @property
    def available(self) -> bool:
        return bool(
            super().available
            and not self._coord.battery_schedule_read_failed
            and _grid_switch_available(
                self._coord,
                "cfg_schedule",
                self._coord.charge_from_grid_force_schedule_available,
            )
        )

    @property
    def is_on(self) -> bool:
        managed = self._coord.battery_ai_managed_grid_control_state("cfg_schedule")
        if managed is not None:
            return managed
        return bool(
            _switch_value(
                self._coord,
                "cfg_schedule",
                self._coord.battery_charge_from_grid_schedule_enabled,
            )
        )

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        return _grid_schedule_switch_attributes(
            self._coord,
            "cfg_schedule",
            battery_schedule_extra_state_attributes(
                self._coord,
                start_time=self._coord.battery_charge_from_grid_start_time,
                end_time=self._coord.battery_charge_from_grid_end_time,
                schedule_status=self._coord.battery_cfg_schedule_status,
                schedule_pending=self._coord.battery_cfg_schedule_pending,
                schedule_enabled=self._coord.battery_charge_from_grid_schedule_enabled,
                schedule_limit=self._coord.battery_cfg_schedule_limit,
            ),
        )

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._coord.async_set_charge_from_grid_schedule_enabled(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._coord.async_set_charge_from_grid_schedule_enabled(False)

    @property
    def device_info(self) -> DeviceInfo:
        info = _type_device_info(self._coord, "encharge")
        if info is not None:
            return info
        return DeviceInfo(
            identifiers={(DOMAIN, f"type:{self._coord.site_id}:encharge")},
            manufacturer="Enphase",
        )


class _BaseBatteryScheduleSwitch(CoordinatorEntity, SwitchEntity):  # type: ignore[misc]
    _attr_has_entity_name = True

    def __init__(
        self,
        coord: EnphaseCoordinator,
        *,
        unique_suffix: str,
        schedule_family: AIGridControl,
        availability_attr: str,
        enabled_attr: str,
        setter_name: str,
        suggested_object_id: str,
    ) -> None:
        super().__init__(coord)
        self._coord = coord
        self._schedule_family = schedule_family
        self._availability_attr = availability_attr
        self._enabled_attr = enabled_attr
        self._setter_name = setter_name
        self._suggested_object_id = suggested_object_id
        self._attr_unique_id = f"{DOMAIN}_site_{coord.site_id}_{unique_suffix}"

    @property
    def suggested_object_id(self) -> str | None:
        return self._suggested_object_id

    @property
    def available(self) -> bool:
        return bool(
            super().available
            and not self._coord.battery_schedule_read_failed
            and _grid_switch_available(
                self._coord,
                self._schedule_family,
                bool(getattr(self._coord, self._availability_attr, False)),
            )
        )

    @property
    def is_on(self) -> bool:
        managed = self._coord.battery_ai_managed_grid_control_state(
            self._schedule_family
        )
        if managed is not None:
            return managed
        return bool(
            _switch_value(
                self._coord,
                f"{self._schedule_family}_schedule",
                getattr(self._coord, self._enabled_attr, None),
            )
        )

    def _extra_schedule_state_attributes(self) -> dict[str, object]:
        return {}

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        return _grid_schedule_switch_attributes(
            self._coord,
            self._schedule_family,
            battery_schedule_extra_state_attributes(
                self._coord,
                **self._extra_schedule_state_attributes(),  # type: ignore[arg-type]
            ),
        )

    async def async_turn_on(self, **kwargs: Any) -> None:
        await getattr(self._coord, self._setter_name)(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await getattr(self._coord, self._setter_name)(False)

    @property
    def device_info(self) -> DeviceInfo:
        info = _type_device_info(self._coord, "encharge")
        if info is not None:
            return info
        return DeviceInfo(
            identifiers={(DOMAIN, f"type:{self._coord.site_id}:encharge")},
            manufacturer="Enphase",
        )


class DischargeToGridScheduleSwitch(_BaseBatteryScheduleSwitch):
    _attr_translation_key = "discharge_to_grid_schedule"

    def __init__(self, coord: EnphaseCoordinator) -> None:
        super().__init__(
            coord,
            unique_suffix="discharge_to_grid_schedule",
            schedule_family="dtg",
            availability_attr="discharge_to_grid_schedule_available",
            enabled_attr="battery_discharge_to_grid_schedule_enabled",
            setter_name="async_set_discharge_to_grid_schedule_enabled",
            suggested_object_id="discharge_to_grid_schedule",
        )

    def _extra_schedule_state_attributes(self) -> dict[str, object]:
        return {
            "start_time": self._coord.battery_discharge_to_grid_start_time,
            "end_time": self._coord.battery_discharge_to_grid_end_time,
            "schedule_status": self._coord.battery_dtg_schedule_status,
            "schedule_pending": self._coord.battery_dtg_schedule_pending,
            "schedule_enabled": self._coord.battery_discharge_to_grid_schedule_enabled,
            "schedule_limit": self._coord.battery_dtg_schedule_limit,
        }


class RestrictBatteryDischargeScheduleSwitch(_BaseBatteryScheduleSwitch):
    _attr_translation_key = "restrict_battery_discharge_schedule"

    def __init__(self, coord: EnphaseCoordinator) -> None:
        super().__init__(
            coord,
            unique_suffix="restrict_battery_discharge_schedule",
            schedule_family="rbd",
            availability_attr="restrict_battery_discharge_schedule_supported",
            enabled_attr="battery_restrict_battery_discharge_schedule_enabled",
            setter_name="async_set_restrict_battery_discharge_schedule_enabled",
            suggested_object_id="restrict_battery_discharge_schedule",
        )

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        attrs = super().extra_state_attributes
        attrs["control_update_status"] = control_request_status(
            self._coord, "rbd_schedule"
        )
        return attrs

    def _extra_schedule_state_attributes(self) -> dict[str, object]:
        return {
            "start_time": self._coord.battery_restrict_battery_discharge_start_time,
            "end_time": self._coord.battery_restrict_battery_discharge_end_time,
            "schedule_status": self._coord.battery_rbd_schedule_status,
            "schedule_pending": self._coord.battery_rbd_schedule_pending,
            "schedule_enabled": self._coord.battery_restrict_battery_discharge_schedule_enabled,
            "schedule_limit": self._coord.battery_rbd_schedule_limit,
        }


class _GridSwitchSpec(NamedTuple):
    control: AIGridControl
    factory: Callable[[EnphaseCoordinator], SwitchEntity]
    retain_manual: Callable[[EnphaseCoordinator], bool]


_GRID_SWITCHES = {
    "charge_from_grid": _GridSwitchSpec(
        "cfg", ChargeFromGridSwitch, _charge_from_grid_retained
    ),
    "charge_from_grid_schedule": _GridSwitchSpec(
        "cfg_schedule",
        ChargeFromGridScheduleSwitch,
        _charge_from_grid_schedule_retained,
    ),
    "discharge_to_grid_schedule": _GridSwitchSpec(
        "dtg",
        DischargeToGridScheduleSwitch,
        lambda coord: getattr(coord, "discharge_to_grid_schedule_available", None)
        is not False,
    ),
    "restrict_battery_discharge_schedule": _GridSwitchSpec(
        "rbd",
        RestrictBatteryDischargeScheduleSwitch,
        lambda coord: getattr(
            coord, "restrict_battery_discharge_schedule_supported", None
        )
        is not False,
    ),
}


class ChargingSwitch(EnphaseBaseEntity, RestoreEntity, SwitchEntity):  # type: ignore[misc]
    _requires_fresh_charger_status = True
    _attr_has_entity_name = True
    _attr_translation_key = "charging"
    # Main feature of the device; let entity name equal device name
    _attr_name = None

    def __init__(self, coord: EnphaseCoordinator, sn: str) -> None:
        super().__init__(coord, sn)
        self._attr_unique_id = f"{DOMAIN}_{sn}_charging_switch"
        self._restored_state: bool | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last_state = await self.async_get_last_state()
        if last_state is not None:
            desired = last_state.state == STATE_ON
            self._restored_state = desired
            self._coord.set_desired_charging(self._sn, desired)
            if desired and not self.is_on:
                self._coord.kick_fast(60)
                try:
                    await self._coord.async_request_refresh()
                except Exception:  # noqa: BLE001
                    return
            self.async_write_ha_state()
        else:
            if self.available:
                self._coord.set_desired_charging(self._sn, self.is_on)
                self._restored_state = self.is_on

    @property
    def is_on(self) -> bool:
        if not self.available and self._restored_state is not None:
            return self._restored_state
        actual = getattr(self._coord, "_last_actual_charging", {}).get(
            self._sn, self.data.get("charging")
        )
        return bool(_switch_value(self._coord, "charging", actual, self._sn))

    async def async_turn_on(self, **kwargs: Any) -> None:
        try:
            result = await self._coord.async_start_charging(self._sn)
        except ServiceValidationError:
            self._schedule_failure_refresh()
            self._force_write_state()
            raise
        if isinstance(result, dict) and result.get("status") == "not_ready":
            self._schedule_failure_refresh()
            self._force_write_state()
            return
        _write_state_if_available(self)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._coord.async_stop_charging(self._sn)
        _write_state_if_available(self)

    def _schedule_failure_refresh(self) -> None:
        self._coord.kick_fast(FAST_TOGGLE_POLL_HOLD_S)
        if self.hass is None:
            return
        task = self.hass.async_create_task(
            self._coord.async_request_refresh(), name=f"{DOMAIN}_switch_failure_refresh"
        )
        track_background_task = getattr(
            self._coord, "track_entry_background_task", None
        )
        if callable(track_background_task):
            track_background_task(task)

    def _force_write_state(self) -> None:
        if self.hass is None or not self.entity_id:
            return
        prev_force = getattr(self, "_attr_force_update", False)
        self._attr_force_update = True
        try:
            self.async_write_ha_state()
        finally:
            self._attr_force_update = prev_force

    @callback
    def _handle_coordinator_update(self) -> None:
        self._restored_state = None
        super()._handle_coordinator_update()


class GreenBatterySwitch(EnphaseBaseEntity, SwitchEntity):  # type: ignore[misc]
    _requires_fresh_charger_status = True
    _attr_has_entity_name = True
    _attr_translation_key = "green_battery"

    def __init__(self, coord: EnphaseCoordinator, sn: str) -> None:
        super().__init__(coord, sn)
        self._attr_unique_id = f"{DOMAIN}_{sn}_green_battery"

    @property
    def available(self) -> bool:
        return super().available and self._coord.evse_green_battery_control_available(
            self._sn
        )

    @property
    def is_on(self) -> bool:
        if self._coord.battery_ai_optimisation_active:
            return self._coord.battery_ev_charge_enabled
        if self._coord.battery_ev_preferences_discovered:
            return bool(
                _switch_value(
                    self._coord,
                    EV_BATTERY_PREFERENCE_CONTROL,
                    self._coord.battery_ev_charge_enabled,
                )
            )
        return bool(
            _switch_value(
                self._coord,
                "green_battery",
                self.data.get("green_battery_enabled"),
                self._sn,
            )
        )

    @property
    def extra_state_attributes(self) -> dict[str, bool]:
        if self._coord.battery_ai_optimisation_blocks_writes:
            return {"read_only": True}
        return {}

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._coord.evse_runtime.async_set_green_battery_setting(
            self._sn, enabled=True
        )
        _write_state_if_available(self)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._coord.evse_runtime.async_set_green_battery_setting(
            self._sn, enabled=False
        )
        _write_state_if_available(self)


class AutomaticPhaseSwitchingSwitch(EnphaseBaseEntity, SwitchEntity):  # type: ignore[misc]
    """Allow the charger to select phases automatically."""

    _requires_fresh_charger_status = True
    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = "automatic_phase_switching"

    def __init__(self, coord: EnphaseCoordinator, sn: str) -> None:
        super().__init__(coord, sn)
        self._attr_unique_id = f"{DOMAIN}_{sn}_automatic_phase_switching"

    @property
    def available(self) -> bool:
        runtime = self._coord.evse_runtime
        return super().available and (
            runtime.automatic_phase_switching(self._sn) is not None
            or (
                runtime.phase_switching_supported(self._sn)
                and runtime.control_pending("automatic_phase_switching", self._sn)
            )
        )

    @property
    def is_on(self) -> bool | None:
        return _switch_value(
            self._coord,
            "automatic_phase_switching",
            self._coord.evse_runtime.automatic_phase_switching(self._sn),
            self._sn,
        )

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._coord.evse_runtime.async_set_automatic_phase_switching(
            self._sn, enabled=True
        )

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._coord.evse_runtime.async_set_automatic_phase_switching(
            self._sn, enabled=False
        )


class AppAuthenticationSwitch(ChargerAuthEntity, SwitchEntity):  # type: ignore[misc]
    _requires_fresh_charger_status = True
    _attr_has_entity_name = True
    _attr_translation_key = "app_authentication"

    def __init__(self, coord: EnphaseCoordinator, sn: str) -> None:
        super().__init__(coord, sn)
        self._attr_unique_id = f"{DOMAIN}_{sn}_app_authentication"

    @property
    def available(self) -> bool:
        if not super().available:
            return False
        if not self._coord.evse_app_auth_control_available(self._sn):
            return False
        return self.data.get("app_auth_supported") is True

    @property
    def is_on(self) -> bool:
        return bool(
            _switch_value(
                self._coord,
                "app_authentication",
                self.data.get("app_auth_enabled"),
                self._sn,
            )
        )

    async def async_turn_on(self, **kwargs: Any) -> None:
        try:
            await self._coord.evse_runtime.async_set_app_authentication(
                self._sn, enabled=True
            )
        except AuthSettingsUnavailable:
            raise_translated_service_validation(
                translation_domain=DOMAIN,
                translation_key="auth_settings_service_unavailable",
                message=(
                    "Authentication settings are unavailable while the Enphase "
                    "service is down."
                ),
            )
        _write_state_if_available(self)

    async def async_turn_off(self, **kwargs: Any) -> None:
        try:
            await self._coord.evse_runtime.async_set_app_authentication(
                self._sn, enabled=False
            )
        except AuthSettingsUnavailable:
            raise_translated_service_validation(
                translation_domain=DOMAIN,
                translation_key="auth_settings_service_unavailable",
                message=(
                    "Authentication settings are unavailable while the Enphase "
                    "service is down."
                ),
            )
        _write_state_if_available(self)


class RfidAuthenticationSwitch(ChargerAuthEntity, SwitchEntity):  # type: ignore[misc]
    """Control RFID authentication without changing app authentication."""

    _requires_fresh_charger_status = True
    _attr_has_entity_name = True
    _attr_translation_key = "rfid_authentication"

    def __init__(self, coord: EnphaseCoordinator, sn: str) -> None:
        super().__init__(coord, sn)
        self._attr_unique_id = f"{DOMAIN}_{sn}_rfid_authentication"

    @property
    def available(self) -> bool:
        return (
            super().available
            and self._coord.evse_runtime.rfid_auth_control_ready(self._sn)
            and self.data.get("rfid_auth_supported") is True
        )

    @property
    def is_on(self) -> bool | None:
        return _switch_value(
            self._coord,
            "rfid_authentication",
            self.data.get("rfid_auth_enabled"),
            self._sn,
        )

    async def _async_set_enabled(self, enabled: bool) -> None:
        try:
            await self._coord.evse_runtime.async_set_rfid_authentication(
                self._sn, enabled=enabled
            )
        except AuthSettingsUnavailable:
            raise_translated_service_validation(
                translation_domain=DOMAIN,
                translation_key="auth_settings_service_unavailable",
                message=(
                    "Authentication settings are unavailable while the Enphase "
                    "service is down."
                ),
            )
        _write_state_if_available(self)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._async_set_enabled(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_set_enabled(False)


class StormGuardEvseSwitch(EnphaseBaseEntity, SwitchEntity):  # type: ignore[misc]
    _requires_fresh_charger_status = True
    _attr_has_entity_name = True
    _attr_translation_key = "storm_guard_evse_charge"

    def __init__(self, coord: EnphaseCoordinator, sn: str) -> None:
        super().__init__(coord, sn)
        self._attr_unique_id = f"{DOMAIN}_{sn}_storm_guard_evse_charge"

    @property
    def available(self) -> bool:
        if not super().available:
            return False
        if not _battery_write_access_confirmed(self._coord):
            return False
        if not _storm_guard_visible(self._coord):
            return False
        state = self._coord.storm_guard_state
        enabled = self._coord.storm_evse_enabled
        if not self._coord.cached_reload:
            if state is None:
                state = self.data.get("storm_guard_state")
            if enabled is None:
                enabled = self.data.get("storm_evse_enabled")
        return state is not None and enabled is not None

    @property
    def is_on(self) -> bool:
        value = self._coord.storm_evse_enabled
        if value is None:
            value = self.data.get("storm_evse_enabled")
        return bool(_switch_value(self._coord, "storm_evse", value))

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._coord.async_set_storm_evse_enabled(True, serial=self._sn)
        _write_state_if_available(self)
        self._coord.kick_fast(FAST_TOGGLE_POLL_HOLD_S)
        await self._coord.async_request_refresh()

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._coord.async_set_storm_evse_enabled(False, serial=self._sn)
        _write_state_if_available(self)
        self._coord.kick_fast(FAST_TOGGLE_POLL_HOLD_S)
        await self._coord.async_request_refresh()


class BatteryScheduleEditorDaySwitch(BatteryScheduleEditorEntity, SwitchEntity):  # type: ignore[misc]
    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_entity_registry_enabled_default = True

    def __init__(
        self,
        coord: EnphaseCoordinator,
        entry: EnphaseConfigEntry,
        *,
        day_key: str,
    ) -> None:
        super().__init__(coord, entry)
        self._day_key = day_key
        self._attr_unique_id = (
            f"{DOMAIN}_site_{coord.site_id}_battery_schedule_edit_{day_key}"
        )
        self._attr_translation_key = f"battery_schedule_edit_{day_key}"

    @property
    def available(self) -> bool:
        client = getattr(self._coord, "client", None)
        return (
            super().available
            and battery_scheduler_enabled(self._entry)
            and _type_available(self._coord, "encharge")
            and _battery_write_access_confirmed(self._coord)
            and callable(getattr(client, "battery_schedules", None))
            and callable(getattr(client, "create_battery_schedule", None))
            and callable(getattr(client, "update_battery_schedule", None))
            and callable(getattr(client, "delete_battery_schedule", None))
            and self._editor is not None
        )

    @property
    def is_on(self) -> bool:
        if self._editor is None:
            return False
        return bool(self._editor.edit.days.get(self._day_key))

    async def async_turn_on(self, **kwargs: Any) -> None:
        if self._editor is None:
            return
        self._editor.set_edit_day(self._day_key, True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        if self._editor is None:
            return
        self._editor.set_edit_day(self._day_key, False)

    @property
    def device_info(self) -> DeviceInfo:
        info = _type_device_info(self._coord, "encharge")
        if info is not None:
            return info
        return DeviceInfo(
            identifiers={(DOMAIN, f"type:{self._coord.site_id}:encharge")},
            manufacturer="Enphase",
        )


class EvseScheduleEditorDaySwitch(EvseScheduleEditorEntity, SwitchEntity):  # type: ignore[misc]
    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_entity_registry_enabled_default = True

    def __init__(
        self,
        coord: EnphaseCoordinator,
        entry: EnphaseConfigEntry,
        sn: str,
        day_key: str,
    ) -> None:
        super().__init__(coord, entry, sn)
        self._day_key = day_key
        self._attr_translation_key = f"evse_schedule_edit_{day_key}"
        self._attr_unique_id = f"{DOMAIN}_{sn}_schedule_edit_{day_key}"

    @property
    def available(self) -> bool:
        return (
            super().available
            and evse_schedule_editor_active(self._coord, self._entry)
            and self._editor is not None
        )

    @property
    def is_on(self) -> bool:
        if self._editor is None:
            return False
        return bool(self._editor.form_state(self._sn).days.get(self._day_key))

    async def async_turn_on(self, **kwargs: Any) -> None:
        if self._editor is not None:
            self._editor.set_edit_day(self._sn, self._day_key, True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        if self._editor is not None:
            self._editor.set_edit_day(self._sn, self._day_key, False)
