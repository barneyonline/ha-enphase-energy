"""Select entities for Enphase charge modes and schedule editors."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import json
from typing import TypeVar, cast

import aiohttp
from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant, callback as ha_callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import DeviceInfo, EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import SchedulerUnavailable
from .battery_schedule_editor import (
    BatteryScheduleEditorEntity,
    NEW_SCHEDULE_OPTION,
    battery_schedule_type_options,
    battery_scheduler_enabled,
)
from .control_updates import control_request_status, current_control_value
from .const import DOMAIN, OPT_EXPORT_LIMIT_DEFAULT_WATTS, OPT_EXPORT_LIMIT_SLEW_RATE
from .export_limit_runtime import ExportLimitRuntime, fail
from .entity import battery_schedule_supported
from .entity import (
    battery_write_access_explicitly_denied as _battery_write_access_explicitly_denied,
)
from .coordinator import EnphaseCoordinator
from .entity import EnphaseBaseEntity
from .entity_cleanup import prune_managed_entities
from .evse_schedule_editor import (
    EvseScheduleEditorEntity,
    NEW_SCHEDULE_OPTION as EVSE_NEW_SCHEDULE_OPTION,
    evse_schedule_create_label,
    evse_schedule_editor_active,
)
from .labels import (
    CHARGE_MODE_LABELS,
    battery_profile_label,
    battery_schedule_create_label,
    battery_schedule_type_label,
    charge_mode_label,
)
from .runtime_helpers import (
    inventory_type_available as _type_available,
    inventory_type_device_info as _type_device_info,
)
from .runtime_data import EnphaseConfigEntry, get_runtime_data
from .serial_entity_metadata import CHARGER_SELECT_UNIQUE_SUFFIXES
from .service_validation import raise_translated_service_validation

PARALLEL_UPDATES = 0

_CallbackT = TypeVar("_CallbackT", bound=Callable[..., object])
callback = cast(Callable[[_CallbackT], _CallbackT], ha_callback)


def _smart_charging_context(coord: EnphaseCoordinator, sn: str | None = None) -> bool:
    if sn is None:
        return False
    try:
        data = (coord.data or {}).get(sn, {})
    except Exception:
        data = {}
    for key in ("charge_mode_pref", "charge_mode"):
        try:
            value = str(data.get(key) or "").strip().upper()
        except Exception:
            value = ""
        if value == "SMART_CHARGING":
            return True
    battery_profile_pref = getattr(
        coord, "_battery_profile_charge_mode_preference", None
    )
    if callable(battery_profile_pref):
        try:
            return battery_profile_pref(sn) == "SMART_CHARGING"  # type: ignore[no-any-return]
        except Exception:
            return False
    return False


def _explicit_charge_mode(
    coord: EnphaseCoordinator, sn: str, *, include_cache: bool = True
) -> str | None:
    try:
        data = (coord.data or {}).get(sn, {})
    except Exception:
        data = {}
    for key in ("charge_mode_pref", "charge_mode"):
        if not include_cache:
            source = data.get(f"{key}_source") if isinstance(data, dict) else None
            if source not in {None, "scheduler_endpoint", "explicit_status"}:
                continue
            if (
                key == "charge_mode"
                and source == "explicit_status"
                and data.get("charge_mode_explicit_solar") is not True
            ):
                # Numeric effective mode 1 means solar operation; it does not
                # distinguish the Green and Smart scheduler preferences.
                continue
        normalizer = getattr(coord, "_normalize_charge_mode_preference", None)
        raw = data.get(key) if isinstance(data, dict) else None
        value = normalizer(raw) if callable(normalizer) else raw
        if value is not None:
            return str(value)
    if not include_cache:
        return None
    cached = getattr(coord, "_cached_charge_mode_preference", None)
    value = cached(sn) if callable(cached) else None
    return str(value) if value is not None else None


def _english_charge_mode_label(mode: str) -> str | None:
    key = str(mode).strip().lower()
    aliases = {
        "manual": "manual_charging",
        "manual_charging": "manual_charging",
        "scheduled": "scheduled_charging",
        "scheduled_charging": "scheduled_charging",
        "green": "green_charging",
        "green_charging": "green_charging",
        "smart": "smart_charging",
        "smart_charging": "smart_charging",
    }
    normalized = aliases.get(key)
    if normalized is None:
        return None
    return CHARGE_MODE_LABELS.get(normalized)


def _site_has_battery(coord: EnphaseCoordinator) -> bool:
    has_encharge = getattr(coord, "battery_has_encharge", None)
    return has_encharge is not False


def _retain_system_profile(coord: EnphaseCoordinator) -> bool:
    if not _site_has_battery(coord):
        return False
    if not _type_available(coord, "envoy"):
        return False
    available = getattr(coord, "battery_profile_selection_available", None)
    if available is not None:
        return bool(available and not _battery_write_access_explicitly_denied(coord))
    if not getattr(coord, "battery_controls_available", False):
        return False
    if _battery_write_access_explicitly_denied(coord):
        return False
    return True


def _retain_battery_schedule_editor(
    coord: EnphaseCoordinator, entry: EnphaseConfigEntry
) -> bool:
    client = getattr(coord, "client", None)
    return (
        battery_scheduler_enabled(entry)
        and _site_has_battery(coord)
        and _type_available(coord, "encharge")
        and battery_schedule_supported(client)
    )


def _parse_scheduler_error(message: str) -> tuple[str | None, str | None]:
    if not message:
        return None, None
    try:
        payload = json.loads(message)
    except (TypeError, ValueError):
        return None, None
    if not isinstance(payload, dict):
        return None, None
    error = payload.get("error")
    if not isinstance(error, dict):
        return None, None
    code = error.get("errorMessageCode")
    display = error.get("displayMessage") or error.get("additionalInfo")
    return (str(code) if code else None, str(display) if display else None)


def _scheduler_error_context(
    err: aiohttp.ClientResponseError,
) -> tuple[str | None, str | None]:
    context = getattr(err, "enphase_scheduler_error", None)
    if isinstance(context, dict):
        code = context.get("code")
        display = context.get("display")
        return (str(code) if code else None, str(display) if display else None)
    return _parse_scheduler_error(err.message)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EnphaseConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coord: EnphaseCoordinator = get_runtime_data(entry).coordinator
    ent_reg = er.async_get(hass)
    known_serials: set[str] = set()
    site_entity_added = False
    export_limit_added = False
    battery_schedule_editor_added = False

    def _system_profile_unique_id() -> str:
        return f"{DOMAIN}_site_{coord.site_id}_system_profile"

    def _battery_schedule_select_unique_id() -> str:
        return f"{DOMAIN}_site_{coord.site_id}_battery_schedule_selected"

    def _battery_new_schedule_type_unique_id() -> str:
        return f"{DOMAIN}_site_{coord.site_id}_battery_new_schedule_type"

    def _charge_mode_unique_id(sn: str) -> str:
        return f"{DOMAIN}_{sn}_charge_mode_select"

    def _evse_schedule_select_unique_id(sn: str) -> str:
        return f"{DOMAIN}_{sn}_schedule_selected"

    @callback
    def _async_sync_site_entities() -> None:
        nonlocal site_entity_added
        nonlocal export_limit_added
        nonlocal battery_schedule_editor_added
        inventory_ready = bool(getattr(coord, "_devices_inventory_ready", False))
        retain_system_profile = _retain_system_profile(coord)
        retain_battery_schedule_editor = _retain_battery_schedule_editor(coord, entry)
        export_runtime = getattr(coord, "export_limit_runtime", None)
        retain_export_limit = (
            isinstance(export_runtime, ExportLimitRuntime) and export_runtime.enabled
        )
        if retain_export_limit and not export_limit_added:
            async_add_entities([ExportLimitSelect(coord)], update_before_add=False)
            export_limit_added = True
        if not site_entity_added and retain_system_profile:
            async_add_entities([SystemProfileSelect(coord)], update_before_add=False)
            site_entity_added = True
        if not battery_schedule_editor_added and retain_battery_schedule_editor:
            async_add_entities(
                [
                    BatteryScheduleSelect(coord, entry),
                    BatteryNewScheduleTypeSelect(coord, entry),
                ],
                update_before_add=False,
            )
            battery_schedule_editor_added = True
        if not inventory_ready:
            return
        # Site-level selects are dynamic because BatteryConfig permissions and
        # battery capabilities are learned after setup.
        system_profile_loaded = (
            site_entity_added
            and _site_has_battery(coord)
            and _type_available(coord, "envoy")
        )
        battery_schedule_editor_loaded = (
            battery_schedule_editor_added
            and _site_has_battery(coord)
            and _type_available(coord, "encharge")
        )
        prune_managed_entities(
            ent_reg,
            entry.entry_id,
            domain="select",
            active_unique_ids={
                unique_id
                for unique_id, retained in (
                    (
                        f"{DOMAIN}_site_{coord.site_id}_export_limit",
                        retain_export_limit,
                    ),
                    (
                        _system_profile_unique_id(),
                        retain_system_profile or system_profile_loaded,
                    ),
                    (
                        _battery_schedule_select_unique_id(),
                        retain_battery_schedule_editor
                        or battery_schedule_editor_loaded,
                    ),
                    (
                        _battery_new_schedule_type_unique_id(),
                        retain_battery_schedule_editor
                        or battery_schedule_editor_loaded,
                    ),
                )
                if retained
            },
            is_managed=lambda unique_id: unique_id
            in {
                f"{DOMAIN}_site_{coord.site_id}_export_limit",
                _system_profile_unique_id(),
                _battery_schedule_select_unique_id(),
                _battery_new_schedule_type_unique_id(),
            },
        )

    @callback
    def _async_sync_chargers() -> None:
        inventory_ready = bool(getattr(coord, "_devices_inventory_ready", False))
        current_serials = {sn for sn in coord.iter_serials() if sn}
        serials = [sn for sn in current_serials if sn not in known_serials]
        if not serials:
            entities: list[SelectEntity] = []
        else:
            entities = []
            for sn in serials:
                entities.append(ChargeModeSelect(coord, sn))
                if evse_schedule_editor_active(coord, entry):
                    entities.append(EvseScheduleSelect(coord, entry, sn))
        if entities:
            async_add_entities(entities, update_before_add=False)
        known_serials.intersection_update(current_serials)
        known_serials.update(serials)
        if not inventory_ready:
            return
        active_unique_ids = {_charge_mode_unique_id(sn) for sn in current_serials}
        if evse_schedule_editor_active(coord, entry):
            active_unique_ids.update(
                _evse_schedule_select_unique_id(sn) for sn in current_serials
            )
        prune_managed_entities(
            ent_reg,
            entry.entry_id,
            domain="select",
            active_unique_ids=active_unique_ids,
            is_managed=lambda unique_id: (
                unique_id.endswith(CHARGER_SELECT_UNIQUE_SUFFIXES)
                and not unique_id.startswith(f"{DOMAIN}_site_")
            ),
        )

    topology_listener = getattr(coord, "async_add_topology_listener", None)
    generic_listener = getattr(coord, "async_add_listener", None)
    if callable(generic_listener):
        entry.async_on_unload(generic_listener(_async_sync_site_entities))
    if callable(topology_listener):
        entry.async_on_unload(topology_listener(_async_sync_chargers))
    elif callable(generic_listener):
        entry.async_on_unload(generic_listener(_async_sync_chargers))
    _async_sync_site_entities()
    _async_sync_chargers()


class ExportLimitSelect(CoordinatorEntity, SelectEntity):  # type: ignore[misc]
    """Enable the saved default limit or disable gateway export limiting."""

    _attr_has_entity_name = True
    _attr_translation_key = "export_limit"
    _attr_options = ["enable_limit", "disable_limit"]

    def __init__(self, coord: EnphaseCoordinator) -> None:
        super().__init__(coord)
        self._coord = coord
        self._attr_unique_id = f"{DOMAIN}_site_{coord.site_id}_export_limit"

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        runtime = self._coord.export_limit_runtime
        self.async_on_remove(runtime.async_add_listener(self.async_write_ha_state))

    @property
    def device_info(self) -> DeviceInfo | None:
        return _type_device_info(self._coord, "envoy")

    @property
    def available(self) -> bool:
        runtime = self._coord.export_limit_runtime
        return bool(
            runtime.enabled
            and runtime.write_access_available
            and runtime.snapshot
            and runtime.snapshot.supported
        )

    @property
    def current_option(self) -> str | None:
        snapshot = self._coord.export_limit_runtime.snapshot
        if snapshot is None or not snapshot.supported:
            return None
        return "enable_limit" if snapshot.enabled else "disable_limit"

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        entry = self._coord.config_entry
        options = entry.options if entry is not None else {}
        snapshot = self._coord.export_limit_runtime.snapshot
        override = options.get(OPT_EXPORT_LIMIT_SLEW_RATE)
        return {
            "default_limit_watts": options.get(OPT_EXPORT_LIMIT_DEFAULT_WATTS, 0),
            "default_slew_rate": (
                override
                if override is not None
                else snapshot.slew if snapshot else None
            ),
            "slew_rate_source": "saved_override" if override is not None else "gateway",
        }

    async def async_select_option(self, option: str) -> None:
        if option not in self._attr_options:
            fail("export_limit_invalid")
        entry = self._coord.config_entry
        options = entry.options if entry is not None else {}
        await self._coord.export_limit_runtime.async_apply(
            (
                options.get(OPT_EXPORT_LIMIT_DEFAULT_WATTS, 0)
                if option == "enable_limit"
                else None
            ),
            confirm=True,
            slew_rate=(
                options.get(OPT_EXPORT_LIMIT_SLEW_RATE)
                if option == "enable_limit"
                else None
            ),
        )


class SystemProfileSelect(CoordinatorEntity, SelectEntity):  # type: ignore[misc]
    _attr_has_entity_name = True
    _attr_translation_key = "system_profile"

    def __init__(self, coord: EnphaseCoordinator) -> None:
        super().__init__(coord)
        self._coord = coord
        self._attr_unique_id = f"{DOMAIN}_site_{coord.site_id}_system_profile"

    @property
    def options(self) -> list[str]:
        labels = self._coord.battery_profile_option_labels
        return [
            labels[key]
            for key in self._coord.battery_profile_option_keys
            if key in labels
        ]

    @property
    def available(self) -> bool:
        if not super().available:
            return False
        if not _type_available(self._coord, "envoy"):
            return False
        available = getattr(self._coord, "battery_profile_selection_available", None)
        if available is None:
            if not getattr(self._coord, "battery_controls_available", False):
                return False
            owner = getattr(self._coord, "battery_user_is_owner", None)
            installer = getattr(self._coord, "battery_user_is_installer", None)
            if owner is False and installer is False:
                return False
        elif not available:
            return False
        if _battery_write_access_explicitly_denied(self._coord):
            return False
        return bool(self.options)

    @property
    def current_option(self) -> str | None:
        selected = self._coord.battery_configuration_profile
        if not selected:
            return None
        return battery_profile_label(
            selected,
            hass=getattr(self, "hass", None) or self._coord.hass,
        )

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        return {
            "control_update_status": control_request_status(
                self._coord, "system_profile"
            )
        }

    async def async_select_option(self, option: str) -> None:
        labels = self._coord.battery_profile_option_labels
        selected_key = None
        for key, label in labels.items():
            if label == option:
                selected_key = key
                break
        if selected_key is None:
            raise_translated_service_validation(
                translation_domain=DOMAIN,
                translation_key="selected_system_profile_unavailable",
                message="Selected system profile is not available.",
            )
            return  # pragma: no cover - validation helper always raises
        try:
            await self._coord.battery_runtime.async_set_system_profile(selected_key)
        except ServiceValidationError:
            raise
        except aiohttp.ClientResponseError as err:
            if err.status == 403:
                raise_translated_service_validation(
                    translation_domain=DOMAIN,
                    translation_key="system_profile_update_forbidden",
                    message=(
                        "System profile update was rejected by Enphase "
                        "(HTTP 403 Forbidden)."
                    ),
                )
            if err.status == 401:
                raise_translated_service_validation(
                    translation_domain=DOMAIN,
                    translation_key="system_profile_update_unauthorized",
                    message=(
                        "System profile update could not be authenticated. "
                        "Reauthenticate and try again."
                    ),
                )
            raise_translated_service_validation(
                translation_domain=DOMAIN,
                translation_key="system_profile_update_failed",
                message="System profile update failed.",
            )
        except aiohttp.ClientError:
            raise_translated_service_validation(
                translation_domain=DOMAIN,
                translation_key="system_profile_update_network",
                message="System profile update failed due to a network error. Try again.",
            )
        except asyncio.TimeoutError:
            raise_translated_service_validation(
                translation_domain=DOMAIN,
                translation_key="system_profile_update_timeout",
                message="System profile update timed out. Try again.",
            )

    @property
    def device_info(self) -> DeviceInfo:
        info = _type_device_info(self._coord, "envoy")
        if info is not None:
            return info
        return DeviceInfo(
            identifiers={(DOMAIN, f"type:{self._coord.site_id}:envoy")},
            manufacturer="Enphase",
        )


class _BatteryScheduleEditorSelect(BatteryScheduleEditorEntity, SelectEntity):  # type: ignore[misc]
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coord: EnphaseCoordinator, entry: EnphaseConfigEntry) -> None:
        super().__init__(coord, entry)
        self._attr_has_entity_name = True

    @property
    def available(self) -> bool:
        return (
            super().available
            and battery_scheduler_enabled(self._entry)
            and _retain_battery_schedule_editor(self._coord, self._entry)
            and self._editor is not None
        )

    @property
    def device_info(self) -> DeviceInfo:
        info = _type_device_info(self._coord, "encharge")
        if info is not None:
            return info
        return DeviceInfo(
            identifiers={(DOMAIN, f"type:{self._coord.site_id}:encharge")},
            manufacturer="Enphase",
        )


class BatteryScheduleSelect(_BatteryScheduleEditorSelect):
    _attr_translation_key = "battery_schedule_selected"
    _attr_icon = "mdi:calendar-edit"

    def __init__(self, coord: EnphaseCoordinator, entry: EnphaseConfigEntry) -> None:
        super().__init__(coord, entry)
        self._attr_unique_id = (
            f"{DOMAIN}_site_{coord.site_id}_battery_schedule_selected"
        )

    @property
    def options(self) -> list[str]:
        if self._editor is None:
            return []
        hass = getattr(self, "hass", None) or self._coord.hass
        return [
            *self._editor.option_label_by_schedule_id(hass=hass).values(),
            battery_schedule_create_label(hass=hass),
        ]

    @property
    def current_option(self) -> str | None:
        if self._editor is None:
            return None
        hass = getattr(self, "hass", None) or self._coord.hass
        if self._editor.current_selection == NEW_SCHEDULE_OPTION:
            return battery_schedule_create_label(hass=hass)
        selected_schedule = self._editor.get_schedule(self._editor.current_selection)
        if selected_schedule is None:
            return None
        return self._editor.option_label_by_schedule_id(hass=hass).get(
            selected_schedule.schedule_id
        )

    async def async_select_option(self, option: str) -> None:
        if self._editor is not None:
            hass = getattr(self, "hass", None) or self._coord.hass
            selected = (
                NEW_SCHEDULE_OPTION
                if option == battery_schedule_create_label(hass=hass)
                else self._editor.schedule_id_for_option_label(option, hass=hass)
                or option
            )
            self._editor.select_schedule(selected)


class BatteryNewScheduleTypeSelect(_BatteryScheduleEditorSelect):
    _attr_translation_key = "battery_new_schedule_type"
    _attr_icon = "mdi:calendar-plus"

    def __init__(self, coord: EnphaseCoordinator, entry: EnphaseConfigEntry) -> None:
        super().__init__(coord, entry)
        self._attr_unique_id = (
            f"{DOMAIN}_site_{coord.site_id}_battery_new_schedule_type"
        )

    @property
    def options(self) -> list[str]:
        if self._editor is None:
            return []
        hass = getattr(self, "hass", None) or self._coord.hass
        if not self._editor.is_creating:
            current = battery_schedule_type_label(
                self._editor.edit.schedule_type,
                hass=hass,
            )
            return [current] if current else []
        return [label for _key, label in battery_schedule_type_options(hass=hass)]

    @property
    def available(self) -> bool:
        return super().available and self._editor is not None

    @property
    def current_option(self) -> str | None:
        if self._editor is None:
            return None
        hass = getattr(self, "hass", None) or self._coord.hass
        return battery_schedule_type_label(self._editor.edit.schedule_type, hass=hass)

    async def async_select_option(self, option: str) -> None:
        if self._editor is None or not self._editor.is_creating:
            return
        hass = getattr(self, "hass", None) or self._coord.hass
        for schedule_type, label in battery_schedule_type_options(hass=hass):
            if label == option:
                self._editor.set_new_schedule_type(schedule_type)
                return


class EvseScheduleSelect(EvseScheduleEditorEntity, SelectEntity):  # type: ignore[misc]
    _attr_has_entity_name = True
    _attr_translation_key = "evse_schedule_selected"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:calendar-edit"

    def __init__(
        self, coord: EnphaseCoordinator, entry: EnphaseConfigEntry, sn: str
    ) -> None:
        super().__init__(coord, entry, sn)
        self._attr_unique_id = f"{DOMAIN}_{sn}_schedule_selected"

    @property
    def available(self) -> bool:
        return (
            super().available
            and evse_schedule_editor_active(self._coord, self._entry)
            and self._editor is not None
        )

    @property
    def options(self) -> list[str]:
        if self._editor is None:
            return []
        hass = getattr(self, "hass", None) or self._coord.hass
        return [
            *self._editor.option_label_by_slot_id(self._sn).values(),
            evse_schedule_create_label(hass=hass),
        ]

    @property
    def current_option(self) -> str | None:
        if self._editor is None:
            return None
        hass = getattr(self, "hass", None) or self._coord.hass
        if self._editor.current_selection(self._sn) == EVSE_NEW_SCHEDULE_OPTION:
            return evse_schedule_create_label(hass=hass)
        selected_schedule = self._editor.get_schedule(
            self._sn, self._editor.current_selection(self._sn)
        )
        if selected_schedule is None:
            return None
        return self._editor.option_label_by_slot_id(self._sn).get(
            selected_schedule.slot_id
        )

    async def async_select_option(self, option: str) -> None:
        if self._editor is None:
            return
        hass = getattr(self, "hass", None) or self._coord.hass
        selected = (
            EVSE_NEW_SCHEDULE_OPTION
            if option == evse_schedule_create_label(hass=hass)
            else self._editor.slot_id_for_option_label(self._sn, option) or option
        )
        self._editor.select_schedule(self._sn, selected)


class ChargeModeSelect(EnphaseBaseEntity, SelectEntity):  # type: ignore[misc]
    _requires_fresh_charger_status = True
    _attr_has_entity_name = True
    _attr_translation_key = "charge_mode"

    def __init__(self, coord: EnphaseCoordinator, sn: str) -> None:
        super().__init__(coord, sn)
        self._attr_unique_id = f"{DOMAIN}_{sn}_charge_mode_select"
        self._solar_mode_keys: tuple[str, ...] | None = None
        self._solar_mode_is_hint = False

    def _solar_modes(self) -> tuple[str, ...]:
        advertised = getattr(self._coord.client, "charge_mode_solar_modes", None)
        modes = advertised(self._sn) if callable(advertised) else None
        explicit = _explicit_charge_mode(self._coord, self._sn, include_cache=False)
        explicit_solar = explicit in {"SMART_CHARGING", "GREEN_CHARGING"}
        if (
            isinstance(modes, tuple)
            and modes
            and explicit_solar
            and explicit not in modes
        ):
            # Readback confirmation can publish old coordinator data before the
            # poll commits. Only a newer observation may replace these choices.
            data = (self._coord.data or {}).get(self._sn) or {}
            observed_at = data.get("fetched_at_utc")
            if self._coord.client.invalidate_charge_mode_solar_modes(
                self._sn,
                observed_at=observed_at if isinstance(observed_at, str) else None,
            ):
                modes = None
        if isinstance(modes, tuple):
            self._solar_mode_keys = modes
            self._solar_mode_is_hint = False
        elif explicit_solar:
            self._solar_mode_keys = (cast(str, explicit),)
            self._solar_mode_is_hint = False
        elif self._solar_mode_keys is None or self._solar_mode_is_hint:
            cached_mode = getattr(self._coord, "_cached_charge_mode_preference", None)
            cached = cached_mode(self._sn) if callable(cached_mode) else None
            profile_mode = None
            profile = getattr(
                self._coord, "_battery_profile_charge_mode_preference", None
            )
            if callable(profile):
                try:
                    profile_mode = profile(self._sn)
                except Exception:
                    pass
            if cached in {"SMART_CHARGING", "GREEN_CHARGING"}:
                self._solar_mode_keys = (cast(str, cached),)
                self._solar_mode_is_hint = False
            elif profile_mode in {"SMART_CHARGING", "GREEN_CHARGING"}:
                self._solar_mode_keys = (cast(str, profile_mode),)
                self._solar_mode_is_hint = True
            elif self._solar_mode_keys is None:
                if _smart_charging_context(self._coord, self._sn):
                    self._solar_mode_keys = ("SMART_CHARGING",)
                    self._solar_mode_is_hint = True
                elif _explicit_charge_mode(self._coord, self._sn) == "GREEN_CHARGING":
                    self._solar_mode_keys = ("GREEN_CHARGING",)
                    self._solar_mode_is_hint = True
        # Manual/Scheduled do not establish a different solar mode. Preserve
        # charger-specific observations when the scheduler omits its choices.
        return (
            self._solar_mode_keys
            if self._solar_mode_keys is not None
            else ("GREEN_CHARGING",)
        )

    @property
    def options(self) -> list[str]:
        hass = getattr(self, "hass", None) or self._coord.hass
        return [
            cast(str, charge_mode_label("MANUAL_CHARGING", hass=hass)),
            cast(str, charge_mode_label("SCHEDULED_CHARGING", hass=hass)),
            *(
                cast(str, charge_mode_label(mode, hass=hass))
                for mode in self._solar_modes()
            ),
        ]

    @property
    def available(self) -> bool:
        return super().available and self._coord.evse_charge_mode_control_available(
            self._sn
        )

    @property
    def current_option(self) -> str | None:
        resolve_pref = getattr(self._coord, "_resolve_charge_mode_pref", None)
        val = current_control_value(
            self._coord,
            "charge_mode",
            "mode",
            resolve_pref(self._sn) if callable(resolve_pref) else None,
            self._sn,
        )
        if not val:
            return None
        if val == "MANUAL_CHARGING":
            return charge_mode_label(
                val, hass=getattr(self, "hass", None) or self._coord.hass
            )
        if val == "SCHEDULED_CHARGING":
            return charge_mode_label(
                val, hass=getattr(self, "hass", None) or self._coord.hass
            )
        if val in {"GREEN_CHARGING", "SMART_CHARGING"}:
            if val in self._solar_modes():
                return charge_mode_label(
                    val, hass=getattr(self, "hass", None) or self._coord.hass
                )
        return None

    async def async_select_option(self, option: str) -> None:
        if not self._coord.scheduler_available:
            raise_translated_service_validation(
                translation_domain=DOMAIN,
                translation_key="scheduler_service_unavailable",
                message=(
                    "Charging mode selection is unavailable while the Enphase "
                    "scheduler service is down."
                ),
            )
        hass = getattr(self, "hass", None) or self._coord.hass
        solar_modes = self._solar_modes()
        manual_label = charge_mode_label("MANUAL_CHARGING", hass=hass)
        scheduled_label = charge_mode_label("SCHEDULED_CHARGING", hass=hass)
        option_map: dict[str, str] = {}
        for label, mode in (
            (manual_label, "MANUAL_CHARGING"),
            (scheduled_label, "SCHEDULED_CHARGING"),
            *((charge_mode_label(mode, hass=hass), mode) for mode in solar_modes),
            *((_english_charge_mode_label(mode), mode) for mode in solar_modes),
        ):
            option_map[cast(str, label)] = mode
        if solar_modes == ("SMART_CHARGING",):
            # Preserve the historical Green -> Smart alias only on Smart sites.
            # Smart must never be rewritten to GREEN_CHARGING on a Green site.
            for label in (
                charge_mode_label("GREEN_CHARGING", hass=hass),
                _english_charge_mode_label("GREEN_CHARGING"),
            ):
                option_map[cast(str, label)] = "SMART_CHARGING"
        mode = option_map.get(option)  # type: ignore[assignment]
        if mode is None:
            raise ServiceValidationError(
                "Selected charging mode is not available.",
                translation_domain=DOMAIN,
                translation_key="charge_mode_invalid_option",
            )
        previous_mode = _explicit_charge_mode(self._coord, self._sn)
        if previous_mode == mode:
            return
        try:
            await self._coord.evse_runtime.async_set_charge_mode(
                self._sn, mode, previous_mode=previous_mode
            )
        except SchedulerUnavailable:
            raise_translated_service_validation(
                translation_domain=DOMAIN,
                translation_key="scheduler_service_unavailable",
                message=(
                    "Charging mode selection is unavailable while the Enphase "
                    "scheduler service is down."
                ),
            )
        except aiohttp.ClientResponseError as err:
            code, display = _scheduler_error_context(err)
            if err.status == 400 and (
                code == "iqevc_sch_10031"
                or (display and "No Schedules enabled" in display)
            ):
                # Scheduler returns this opaque code when Scheduled Charging is
                # selected before any schedule is enabled.
                raise ServiceValidationError(
                    "Enable at least one schedule before selecting Scheduled charging.",
                    translation_domain=DOMAIN,
                    translation_key="schedule_required",
                )
            raise
