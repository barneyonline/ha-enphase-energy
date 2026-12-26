"""Set up Enphase EV config entries, services, devices, and registry migrations."""

from __future__ import annotations

import asyncio
import importlib
import inspect
import logging
import time as _time
from collections.abc import Callable
from contextlib import ExitStack, nullcontext
from pathlib import Path
from typing import TYPE_CHECKING, Any, Coroutine, cast
from weakref import ReferenceType, ref

from homeassistant.config_entries import ConfigEntryState, OperationNotAllowed
from homeassistant.core import HomeAssistant, SupportsResponse
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import (
    config_validation as cv,
    device_registry as dr,
    entity_registry as er,
)

from .const import (
    CONF_EMAIL,
    CONF_INCLUDE_INVERTERS,
    CONF_PASSWORD,
    CONF_REMEMBER_PASSWORD,
    CONF_SELECTED_TYPE_KEYS,
    CONF_SERIALS,
    CONF_SITE_NAME,
    CONF_SITE_ONLY,
    DOMAIN,
    DEFAULT_DIRECTIONAL_BATTERY_ENERGY_ENABLED,
    DEFAULT_DIRECTIONAL_BATTERY_POWER_ENABLED,
    DEFAULT_GRID_PROFILE_CONTROLS_ENABLED,
    DEFAULT_DESCRIPTIVE_ACTIVITY_ENTRIES,
    OPT_DESCRIPTIVE_ACTIVITY_ENTRIES,
    OPT_DIRECTIONAL_BATTERY_ENERGY_ENABLED,
    OPT_DIRECTIONAL_BATTERY_POWER_ENABLED,
    OPT_EXPORT_LIMIT_CONTROLS_ENABLED,
    OPT_GRID_PROFILE_CONTROLS_ENABLED,
    OPT_MICROINVERTER_LIFETIME_ENERGY_ENABLED,
    OPT_MICROINVERTER_POWER_ENABLED,
    OPT_MQTT_READINGS_ENABLED,
    OPT_WEATHER_ENABLED,
    OPT_VPP_EVENTS_ENABLED,
    OPT_USE_15_MINUTE_POWER_AVERAGE,
)
from .device_info_helpers import (
    _cloud_device_info as _cloud_device_info,
    _compose_charger_model_display as _compose_charger_model_display,
    _normalize_evse_model_name as _normalize_evse_model_name,
    async_prime_integration_version,
)
from .entity_cleanup import (
    entries_for_device,
    find_entity_id_by_unique_id,
    is_owned_entity,
    iter_device_registry_entries,
    iter_entity_registry_entries,
)
from .export_limit_runtime import async_clear_export_limit_entry_access
from .grid_profile_runtime import clear_grid_profile_entry_writes
from .log_redaction import redact_site_id, redact_text
from .runtime_data import EnphaseConfigEntry, EnphaseRuntimeData, get_runtime_data
from .reload_snapshot import ReloadHandoff, ReloadSnapshot, reload_identity
from .repair_issues import async_remove_entry_issues
from .config_selection import (
    normalize_selected_type_keys as _normalize_selected_type_keys,
)

from .registry_sync import (
    RegistryCleanupRetry,
    _sync_type_devices as _sync_type_devices,
    _inventory_type_device_sw_version_for_registry as _inventory_type_device_sw_version_for_registry,
    _sync_charger_devices as _sync_charger_devices,
    _serial_entity_group_from_unique_id as _serial_entity_group_from_unique_id,
    _prune_inactive_serial_entities,
    _remove_empty_inactive_serial_devices,
    _sync_registry_devices,
    _registry_type_metadata_signature as _registry_type_metadata_signature,
    _registry_charger_metadata_signature as _registry_charger_metadata_signature,
    _registry_metadata_signature,
)
from .registry_migrations import (
    _remove_legacy_inventory_entities as _remove_legacy_inventory_entities,
    _migrate_cloud_entity_unique_ids as _migrate_cloud_entity_unique_ids,
    _migrate_cloud_entities_to_cloud_device as _migrate_cloud_entities_to_cloud_device,
    _migrate_legacy_gateway_type_devices as _migrate_legacy_gateway_type_devices,
    _is_legacy_site_device as _is_legacy_site_device,
    _remove_legacy_site_device as _remove_legacy_site_device,
    _migrate_orphaned_update_entities_to_type_devices as _migrate_orphaned_update_entities_to_type_devices,
    _remove_evse_type_device_and_entities as _remove_evse_type_device_and_entities,
    _complete_startup_migrations_if_ready,
    _remove_retired_grid_profile_device_entities as _remove_retired_grid_profile_device_entities,
    _is_disabled_by_integration as _is_disabled_by_integration,
    _startup_migration_version as _startup_migration_version,
)

from .registry_sync import (
    _CHARGER_ENTITY_UNIQUE_ID_SUFFIXES_BY_DOMAIN as _CHARGER_ENTITY_UNIQUE_ID_SUFFIXES_BY_DOMAIN,
)
from .registry_migrations import _LEGACY_GATEWAY_TYPE_KEYS as _LEGACY_GATEWAY_TYPE_KEYS
from .registry_migrations import (
    _SITE_ENERGY_ENTITY_UNIQUE_ID_SUFFIXES as _SITE_ENERGY_ENTITY_UNIQUE_ID_SUFFIXES,
)
from .registry_migrations import (
    _CLOUD_ENTITY_UNIQUE_ID_SUFFIXES_BY_DOMAIN as _CLOUD_ENTITY_UNIQUE_ID_SUFFIXES_BY_DOMAIN,
)
from .registry_migrations import (
    _LEGACY_CLOUD_ENTITY_SUFFIX_ALIASES_BY_DOMAIN as _LEGACY_CLOUD_ENTITY_SUFFIX_ALIASES_BY_DOMAIN,
)
from .registry_migrations import (
    _STARTUP_MIGRATION_VERSION as _STARTUP_MIGRATION_VERSION,
)
from .registry_migrations import (
    _STARTUP_MIGRATION_VERSION_KEY as _STARTUP_MIGRATION_VERSION_KEY,
)

if TYPE_CHECKING:  # pragma: no cover
    import aiohttp

    from .coordinator import EnphaseCoordinator as EnphaseCoordinator

_LOGGER = logging.getLogger(__name__)

_RUNTIME_HANDOFF_KEY = f"{DOMAIN}_runtime_handoffs"
_RELOAD_REQUIRED_OPTION_KEYS = frozenset(
    {
        OPT_USE_15_MINUTE_POWER_AVERAGE,
        OPT_MQTT_READINGS_ENABLED,
        OPT_DESCRIPTIVE_ACTIVITY_ENTRIES,
        OPT_DIRECTIONAL_BATTERY_ENERGY_ENABLED,
        OPT_DIRECTIONAL_BATTERY_POWER_ENABLED,
        OPT_EXPORT_LIMIT_CONTROLS_ENABLED,
        OPT_GRID_PROFILE_CONTROLS_ENABLED,
        OPT_MICROINVERTER_LIFETIME_ENERGY_ENABLED,
        OPT_MICROINVERTER_POWER_ENABLED,
        OPT_WEATHER_ENABLED,
        OPT_VPP_EVENTS_ENABLED,
    }
)
_HOT_APPLY_DATA_KEYS = frozenset({CONF_EMAIL, CONF_PASSWORD, CONF_REMEMBER_PASSWORD})
_RUNTIME_HANDOFF_DATA_KEYS = frozenset(
    {
        CONF_INCLUDE_INVERTERS,
        CONF_SELECTED_TYPE_KEYS,
        CONF_SERIALS,
        CONF_SITE_NAME,
        CONF_SITE_ONLY,
    }
)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

_SETUP_MODULES = (
    "aiohttp",
    f"{__package__}.battery_schedule_editor",
    f"{__package__}.coordinator",
    f"{__package__}.evse_firmware",
    f"{__package__}.evse_schedule_editor",
    f"{__package__}.firmware_catalog",
    f"{__package__}.gateway_software_update",
    f"{__package__}.labels",
)


def _load_setup_modules() -> None:
    """Load setup-only modules from Home Assistant's executor."""

    for module_name in _SETUP_MODULES:
        importlib.import_module(module_name)


def async_create_clientsession(*args: Any, **kwargs: Any) -> aiohttp.ClientSession:
    """Create a Home Assistant client session without loading it at import time."""

    from homeassistant.helpers.aiohttp_client import (
        async_create_clientsession as create_clientsession,
    )

    return create_clientsession(*args, **kwargs)


def async_setup_services(
    hass: HomeAssistant, *, supports_response: type[Any] = SupportsResponse
) -> None:
    """Register integration services without importing service schemas at module load."""

    from .services import async_setup_services as setup_services

    setup_services(hass, supports_response=supports_response)


PLATFORMS: list[str] = [
    "sensor",
    "binary_sensor",
    "button",
    "select",
    "number",
    "switch",
    "time",
    "calendar",
    "update",
    "weather",
]

_LEGACY_GRID_TOGGLE_OPTION = "grid_toggle_enabled"


_entries_for_device = entries_for_device
_find_entity_id_by_unique_id = find_entity_id_by_unique_id
_is_owned_entity = is_owned_entity
_iter_device_registry_entries = iter_device_registry_entries
_iter_entity_registry_entries = iter_entity_registry_entries


def _site_entry_title(site_id: str) -> str:
    return f"Site: {site_id}"


def _migrate_selected_type_keys(entry: EnphaseConfigEntry) -> dict[str, object] | None:
    if CONF_SELECTED_TYPE_KEYS not in entry.data:
        return None
    raw_selected = entry.data.get(CONF_SELECTED_TYPE_KEYS, [])
    normalized_selected = _normalize_selected_type_keys(raw_selected)
    include_inverters = bool(entry.data.get(CONF_INCLUDE_INVERTERS, True))
    if include_inverters and "microinverter" not in normalized_selected:
        normalized_selected.append("microinverter")
    if not include_inverters:
        normalized_selected = [
            key for key in normalized_selected if key != "microinverter"
        ]
    if raw_selected == normalized_selected:
        return None
    updated = dict(entry.data)
    updated[CONF_SELECTED_TYPE_KEYS] = normalized_selected
    return updated


def _remove_retired_grid_control_entities(
    hass: HomeAssistant, entry: EnphaseConfigEntry
) -> None:
    """Remove Grid Mode control entities retired in config-entry minor version 2."""

    site_id = str(entry.data.get("site_id", "") or "").strip()
    if not site_id:
        return
    ent_reg = er.async_get(hass)
    for domain, suffix in (
        ("button", "request_grid_toggle_otp"),
        ("sensor", "grid_control_status"),
    ):
        entity_id = find_entity_id_by_unique_id(
            ent_reg,
            domain,
            f"{DOMAIN}_site_{site_id}_{suffix}",
            entry_id=entry.entry_id,
        )
        if entity_id is not None:
            ent_reg.async_remove(entity_id)


async def async_migrate_entry(hass: HomeAssistant, entry: EnphaseConfigEntry) -> bool:
    """Migrate Enphase config entries to the latest schema."""

    if entry.version != 1:
        _LOGGER.error(
            "Cannot migrate config entry schema version %s: supported major version "
            "is 1. Check that the installed Energy Manager for Enphase integration version "
            "matches the config entry",
            entry.version,
        )
        return False
    if entry.minor_version < 2:
        options = dict(entry.options)
        options.pop(_LEGACY_GRID_TOGGLE_OPTION, None)
        _remove_retired_grid_control_entities(hass, entry)
        hass.config_entries.async_update_entry(
            entry,
            options=options,
            version=1,
            minor_version=2,
        )
    if entry.minor_version < 3:
        options = dict(entry.options)
        if OPT_GRID_PROFILE_CONTROLS_ENABLED not in options:
            site_id = str(entry.data.get("site_id", "") or "").strip()
            ent_reg = er.async_get(hass)
            current_profile_entity_id = None
            if site_id:
                current_profile_entity_id = find_entity_id_by_unique_id(
                    ent_reg,
                    "sensor",
                    f"{DOMAIN}_site_{site_id}_current_grid_profile",
                    entry_id=entry.entry_id,
                )
            options[OPT_GRID_PROFILE_CONTROLS_ENABLED] = bool(current_profile_entity_id)
        hass.config_entries.async_update_entry(
            entry,
            options=options,
            version=1,
            minor_version=3,
        )
    return True


async def _async_update_listener_locked(
    hass: HomeAssistant,
    entry: EnphaseConfigEntry,
    runtime_data: EnphaseRuntimeData | None,
) -> None:
    target_data = dict(entry.data)
    target_options = dict(entry.options)
    if isinstance(runtime_data, EnphaseRuntimeData):
        # HA schedules update callbacks after mutating the entry. A user update
        # may therefore be visible to an earlier internal persistence callback.
        runtime_data.consume_internal_data_updates()
    if getattr(entry, "disabled_by", None) is not None:
        return
    loaded_state = getattr(ConfigEntryState, "LOADED", None)
    if loaded_state is not None and entry.state is not loaded_state:
        return
    if isinstance(runtime_data, EnphaseRuntimeData):
        previous_data = runtime_data.applied_data
        previous_options = runtime_data.applied_options
        preserve_runtime = False
        if previous_data is not None and previous_options is not None:
            changed_data_keys = {
                key
                for key in previous_data.keys() | target_data.keys()
                if previous_data.get(key) != target_data.get(key)
            }
            changed_option_keys = {
                key
                for key in previous_options.keys() | target_options.keys()
                if previous_options.get(key) != target_options.get(key)
            }
            if not changed_data_keys and not changed_option_keys:
                return
            changed_reload_options = changed_option_keys & _RELOAD_REQUIRED_OPTION_KEYS
            # Saving Polling may materialize the new default-off checkbox.
            # Reload only when the effective averaging mode actually changes.
            if bool(
                previous_options.get(OPT_USE_15_MINUTE_POWER_AVERAGE, False)
            ) == bool(target_options.get(OPT_USE_15_MINUTE_POWER_AVERAGE, False)):
                changed_reload_options.discard(OPT_USE_15_MINUTE_POWER_AVERAGE)
            # Saving Notifications adds the default-off key to older entries.
            # Only changing its effective value needs a publisher restart.
            if bool(
                previous_options.get(
                    OPT_DESCRIPTIVE_ACTIVITY_ENTRIES,
                    DEFAULT_DESCRIPTIVE_ACTIVITY_ENTRIES,
                )
            ) == bool(
                target_options.get(
                    OPT_DESCRIPTIVE_ACTIVITY_ENTRIES,
                    DEFAULT_DESCRIPTIVE_ACTIVITY_ENTRIES,
                )
            ):
                changed_reload_options.discard(OPT_DESCRIPTIVE_ACTIVITY_ENTRIES)
            for key, default in (
                (OPT_MQTT_READINGS_ENABLED, False),
                (
                    OPT_DIRECTIONAL_BATTERY_ENERGY_ENABLED,
                    DEFAULT_DIRECTIONAL_BATTERY_ENERGY_ENABLED,
                ),
                (
                    OPT_DIRECTIONAL_BATTERY_POWER_ENABLED,
                    DEFAULT_DIRECTIONAL_BATTERY_POWER_ENABLED,
                ),
            ):
                if bool(previous_options.get(key, default)) == bool(
                    target_options.get(key, default)
                ):
                    changed_reload_options.discard(key)
            reload_required = bool(
                changed_data_keys - _HOT_APPLY_DATA_KEYS or changed_reload_options
            )
            preserve_runtime = not bool(
                changed_data_keys - _HOT_APPLY_DATA_KEYS - _RUNTIME_HANDOFF_DATA_KEYS
            )
            if not reload_required:
                coord = runtime_data.coordinator
                try:
                    coord.apply_auth_storage_config(target_data)
                    await coord.async_apply_config_entry_options(previous_options)
                except Exception:  # noqa: BLE001 - fall back to the proven reload path
                    _LOGGER.exception(
                        "Failed to apply Enphase options live; reloading entry %s",
                        entry.entry_id,
                    )
                else:
                    runtime_data.applied_data = target_data
                    runtime_data.applied_options = target_options
                    return

        runtime_data.preserve_for_reload = preserve_runtime
    try:
        reloaded = await hass.config_entries.async_reload(entry.entry_id)
        if reloaded is False and isinstance(runtime_data, EnphaseRuntimeData):
            runtime_data.preserve_for_reload = False
    except OperationNotAllowed as err:
        if isinstance(runtime_data, EnphaseRuntimeData):
            runtime_data.preserve_for_reload = False
        _LOGGER.debug(
            "Skipping reload for entry %s while state is changing: %s",
            entry.entry_id,
            err,
        )
    except BaseException:
        if isinstance(runtime_data, EnphaseRuntimeData):
            runtime_data.preserve_for_reload = False
        raise


async def _async_update_listener(
    hass: HomeAssistant, entry: EnphaseConfigEntry
) -> None:
    runtime_data = getattr(entry, "runtime_data", None)
    if not isinstance(runtime_data, EnphaseRuntimeData):
        await _async_update_listener_locked(hass, entry, None)
        return
    async with runtime_data.update_listener_lock:
        if getattr(entry, "runtime_data", None) is not runtime_data:
            return
        await _async_update_listener_locked(hass, entry, runtime_data)


async def async_setup(hass: HomeAssistant, _config: dict[str, Any]) -> bool:
    """Set up the integration domain and register services."""

    async_setup_services(hass, supports_response=SupportsResponse)
    if (http := getattr(hass, "http", None)) is not None:
        from homeassistant.components.http import StaticPathConfig

        await http.async_register_static_paths(
            [
                StaticPathConfig(
                    "/enphase_energy/live-power-card.js",
                    str(Path(__file__).with_name("frontend") / "live-power-card.js"),
                    cache_headers=False,
                )
            ]
        )
    return True


async def _async_setup_entry_impl(
    hass: HomeAssistant,
    entry: EnphaseConfigEntry,
    handoff: ReloadHandoff | None,
) -> bool:
    setup_started = _time.monotonic()
    setup_timings: dict[str, float] = {}

    def _record_phase(key: str, started: float) -> None:
        setup_timings[key] = round(max(0.0, _time.monotonic() - started), 3)

    migrated_data = _migrate_selected_type_keys(entry)
    if migrated_data is not None:
        hass.config_entries.async_update_entry(entry, data=migrated_data)

    site_id_text = str(entry.data.get("site_id", "")).strip()
    if site_id_text:
        desired_title = _site_entry_title(site_id_text)
        if entry.title != desired_title:
            hass.config_entries.async_update_entry(entry, title=desired_title)

    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    import_started = _time.monotonic()
    await hass.async_add_import_executor_job(_load_setup_modules)
    _record_phase("setup_import_s", import_started)
    # Core can set the flag before a queued disable acquires the setup lock.
    if entry.disabled_by is not None:
        return False
    if handoff is not None and handoff.identity != reload_identity(entry.data):
        handoff = None

    # Create and prime the coordinator once, used by all platforms
    from .coordinator import (
        EnphaseCoordinator as EnphaseCoordinator,
        async_get_clientsession,
    )
    from .battery_schedule_editor import (
        BatteryScheduleEditorManager as BatteryScheduleEditorManager,
    )
    from .evse_schedule_editor import (
        EvseScheduleEditorManager as EvseScheduleEditorManager,
    )
    from .evse_firmware import EvseFirmwareDetailsManager as EvseFirmwareDetailsManager
    from .firmware_catalog import get_firmware_catalog_manager
    from .gateway_software_update import (
        GatewaySoftwareUpdateManager as GatewaySoftwareUpdateManager,
    )
    from .labels import async_prime_label_translations as async_prime_label_translations

    import aiohttp

    from .api_client.common import guarded_read_trace, guarded_write_trace

    shared_session = async_get_clientsession(hass)
    setup_milestones: dict[str, float] = {}

    def _create_coordinator() -> EnphaseCoordinator:
        coordinator_started = _time.monotonic()
        with ExitStack() as sessions:
            guarded_session = async_create_clientsession(
                hass,
                auto_cleanup=True,
                cookie_jar=shared_session.cookie_jar,
                trace_configs=[guarded_read_trace(), guarded_write_trace()],
            )
            sessions.callback(guarded_session.detach)
            cookie_header_session = async_create_clientsession(
                hass,
                auto_cleanup=True,
                cookie_jar=aiohttp.DummyCookieJar(),
                trace_configs=[guarded_read_trace(), guarded_write_trace()],
            )
            sessions.callback(cookie_header_session.detach)
            coord = EnphaseCoordinator(
                hass,
                entry.data,
                config_entry=entry,
                session=shared_session,
                cookie_header_session=cookie_header_session,
                guarded_read_session=guarded_session,
            )
            entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
            sessions.pop_all()
        firmware_catalog = get_firmware_catalog_manager(hass)
        evse_firmware_details = EvseFirmwareDetailsManager(lambda: coord.client)
        gateway_software_update = GatewaySoftwareUpdateManager.for_coordinator(coord)
        battery_schedule_editor = BatteryScheduleEditorManager(coord)
        evse_schedule_editor = EvseScheduleEditorManager(coord)
        setattr(coord, "firmware_catalog_manager", firmware_catalog)
        setattr(coord, "evse_firmware_details_manager", evse_firmware_details)
        entry.runtime_data.firmware_catalog = firmware_catalog
        entry.runtime_data.evse_firmware_details = evse_firmware_details
        entry.runtime_data.gateway_software_update = gateway_software_update
        entry.runtime_data.battery_schedule_editor = battery_schedule_editor
        entry.runtime_data.evse_schedule_editor = evse_schedule_editor
        entry.runtime_data.applied_data = dict(entry.data)
        entry.runtime_data.applied_options = dict(entry.options)
        _record_phase("coordinator_init_s", coordinator_started)
        begin_setup_tracking = getattr(coord, "begin_setup_tracking", None)
        if callable(begin_setup_tracking):
            begin_setup_tracking(setup_started, setup_timings, setup_milestones)
        else:
            # Compatibility for lightweight coordinators supplied by downstream tests.
            coord._setup_started_mono = setup_started
            coord._setup_phase_timings = setup_timings
            coord._setup_milestones = setup_milestones
        return coord

    coord = _create_coordinator()
    reused_runtime = handoff is not None

    async def _prime_labels() -> None:
        started = _time.monotonic()
        try:
            await async_prime_label_translations(hass)
        finally:
            _record_phase("translations_s", started)

    async def _prime_version() -> None:
        started = _time.monotonic()
        try:
            await async_prime_integration_version(hass)
        finally:
            _record_phase("integration_version_s", started)

    async def _bootstrap_first_refresh() -> None:
        bootstrap_first_refresh = getattr(coord, "async_bootstrap_first_refresh", None)
        if callable(bootstrap_first_refresh):
            await bootstrap_first_refresh()
        else:
            # Compatibility for lightweight coordinators supplied by downstream tests.
            discovery_snapshot = getattr(coord, "discovery_snapshot", None)
            restore_discovery_state = getattr(
                discovery_snapshot, "async_restore_state", None
            )
            snapshot_started = _time.monotonic()
            if callable(restore_discovery_state):
                await restore_discovery_state()
            _record_phase("snapshot_restore_s", snapshot_started)

            refresh_runner = getattr(coord, "refresh_runner", None)
            start_power = getattr(refresh_runner, "async_start_startup_power", None)
            if callable(start_power):
                await start_power()

            first_refresh_started = _time.monotonic()
            await coord.async_config_entry_first_refresh()
            _record_phase("first_refresh_s", first_refresh_started)

    async def _discard_setup_runtime() -> None:
        await _async_release_runtime(entry, entry.runtime_data)
        entry.runtime_data = None

    label_task = asyncio.create_task(
        _prime_labels(), name=f"{DOMAIN}_startup_translations"
    )
    version_task = asyncio.create_task(
        _prime_version(), name=f"{DOMAIN}_startup_version"
    )
    try:
        if handoff is not None:
            phase = "apply"
            try:
                coord.restore_reload_snapshot(handoff.snapshot)
                phase = "bootstrap"
                await coord.async_bootstrap_cached_refresh()
            except Exception as err:  # noqa: BLE001 - discard partially restored state
                _LOGGER.debug(
                    "Enphase reload handoff %s failed (%s), using first refresh",
                    phase,
                    type(err).__name__,
                )
                await _discard_setup_runtime()
                coord = _create_coordinator()
                reused_runtime = False
            else:
                setup_timings["reload_unload_s"] = handoff.unload_s
                setup_timings["first_refresh_s"] = 0.0
        restarted = False
        while True:
            if entry.disabled_by is None:
                if not reused_runtime:
                    await _bootstrap_first_refresh()
                mark_setup_milestone = getattr(coord, "mark_setup_milestone", None)
                if callable(mark_setup_milestone):
                    mark_setup_milestone("core_ready")
                else:
                    setup_milestones["core_ready"] = round(
                        _time.monotonic() - setup_started, 3
                    )
            await asyncio.gather(label_task, version_task)
            if entry.disabled_by is not None:
                await _discard_setup_runtime()
                return False
            runtime = entry.runtime_data
            runtime.consume_internal_data_updates()
            if (
                runtime.applied_data == entry.data
                and runtime.applied_options == entry.options
            ):
                break
            # Give concurrent edits one fresh setup attempt before Core retries.
            if restarted:
                _LOGGER.debug("Enphase configuration changed again during setup")
                raise ConfigEntryNotReady
            await _discard_setup_runtime()
            setup_timings.pop("reload_unload_s", None)
            reused_runtime = False
            restarted = True
            coord = _create_coordinator()
    except BaseException:
        for task in (label_task, version_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(label_task, version_task, return_exceptions=True)
        cancel_startup_power = getattr(coord, "async_cancel_startup_power", None)
        if callable(cancel_startup_power):
            await cancel_startup_power()
        else:  # pragma: no cover - lightweight downstream coordinator compatibility
            startup_power_task = getattr(coord, "_startup_power_task", None)
            if (
                isinstance(startup_power_task, asyncio.Future)
                and not startup_power_task.done()
            ):
                startup_power_task.cancel()
                await asyncio.gather(startup_power_task, return_exceptions=True)
        raise

    battery_schedule_editor = entry.runtime_data.battery_schedule_editor
    evse_schedule_editor = entry.runtime_data.evse_schedule_editor
    assert battery_schedule_editor is not None and evse_schedule_editor is not None
    editor_sync_started = _time.monotonic()
    battery_schedule_editor.sync_from_coordinator()
    evse_schedule_editor.sync_from_coordinator()
    _record_phase("editor_sync_s", editor_sync_started)

    site_id = entry.data.get("site_id")
    dev_reg = dr.async_get(hass)
    registry_started = _time.monotonic()
    _sync_registry_devices(entry, coord, dev_reg, site_id, hass=hass, cleanup=False)
    _complete_startup_migrations_if_ready(hass, entry, coord, dev_reg, site_id)
    last_registry_signature = _registry_metadata_signature(coord)
    _record_phase("registry_reconcile_s", registry_started)

    reload_topology_pending = reused_runtime
    registry_cleanup_retry = RegistryCleanupRetry()

    def _reload_topology_ready() -> bool:
        return (
            reload_topology_pending
            and not coord.reload_core_refresh_pending
            and coord.has_authoritative_evse_status()
        )

    def _sync_registry_on_update(*, cleanup: bool = True) -> None:
        nonlocal last_registry_signature, reload_topology_pending

        try:
            current_signature = _registry_metadata_signature(coord)
            if not cleanup and current_signature == last_registry_signature:
                return
            if current_signature != last_registry_signature:
                _sync_registry_devices(
                    entry, coord, dev_reg, site_id, hass=hass, cleanup=False
                )
                last_registry_signature = current_signature
            if cleanup:
                _prune_inactive_serial_entities(
                    hass,
                    entry,
                    coord,
                    site_id,
                    dev_reg=dev_reg,
                    retry=registry_cleanup_retry,
                )
                _remove_empty_inactive_serial_devices(
                    hass, entry, coord, dev_reg, site_id
                )
            _complete_startup_migrations_if_ready(hass, entry, coord, dev_reg, site_id)
            if cleanup and _reload_topology_ready():
                reload_topology_pending = False
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug(
                "Skipping registry sync for site %s after update: %s",
                redact_site_id(site_id),
                redact_text(err, site_ids=(site_id,)),
            )

    add_topology_listener = getattr(coord, "async_add_topology_listener", None)
    if callable(add_topology_listener):
        entry.async_on_unload(add_topology_listener(_sync_registry_on_update))
        entry.async_on_unload(
            add_topology_listener(entry.runtime_data.sync_live_status_gateway)
        )

    def _sync_registry_on_state() -> None:
        _sync_registry_on_update(
            cleanup=_reload_topology_ready() or registry_cleanup_retry.pending
        )

    add_state_listener = getattr(coord, "async_add_listener", None)
    if callable(add_state_listener):
        entry.async_on_unload(add_state_listener(_sync_registry_on_state))
        entry.async_on_unload(
            add_state_listener(battery_schedule_editor.sync_from_coordinator)
        )
        entry.async_on_unload(
            add_state_listener(evse_schedule_editor.sync_from_coordinator)
        )
        entry.async_on_unload(
            add_state_listener(entry.runtime_data.sync_live_status_gateway)
        )

    schedule_sync = getattr(coord, "schedule_sync", None)
    if schedule_sync is not None and hasattr(schedule_sync, "async_add_listener"):
        entry.async_on_unload(
            schedule_sync.async_add_listener(
                evse_schedule_editor.sync_from_coordinator,
                also_on_coordinator=callable(add_state_listener),
            )
        )

    def _schedule_background_task(coro: Coroutine[Any, Any, Any], name: str) -> None:
        task = hass.async_create_background_task(coro, name)
        track_background_task = getattr(coord, "track_entry_background_task", None)
        if callable(track_background_task):
            track_background_task(task)

    coord.start_startup_readiness()

    platform_started = _time.monotonic()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    if entry.options.get(OPT_MQTT_READINGS_ENABLED, False):
        live_status = entry.runtime_data.live_status
        live_status.start_sampling(
            hass,
            coord.inventory_view.primary_gateway_serial,
            entry.runtime_data.read_live_power_sample,
            interval=coord.update_interval,
        )
    _record_phase("platform_forward_s", platform_started)
    mark_setup_milestone = getattr(coord, "mark_setup_milestone", None)
    if callable(mark_setup_milestone):
        mark_setup_milestone("entities_forwarded")
    else:
        setup_milestones["entities_forwarded"] = round(
            _time.monotonic() - setup_started, 3
        )
    if entry.options.get(
        OPT_DESCRIPTIVE_ACTIVITY_ENTRIES, DEFAULT_DESCRIPTIVE_ACTIVITY_ENTRIES
    ):
        activity_started = _time.monotonic()
        from .activity import ActivityPublisher

        publisher = ActivityPublisher(hass, entry, coord)
        entry.runtime_data.activity_publisher = publisher
        entry.async_on_unload(publisher.stop)
        _record_phase("activity_setup_s", activity_started)

    if reused_runtime:

        async def _refresh_after_reload() -> None:
            # Core commits LOADED after this setup callback returns.
            await asyncio.sleep(0)
            if (
                entry.state is ConfigEntryState.LOADED
                and coord.runtime_active
                and coord.cloud_retry_delay == 0
            ):
                await coord.async_request_background_refresh()

        _schedule_background_task(
            _refresh_after_reload(),
            f"{DOMAIN}_reload_refresh",
        )

    def _schedule_startup_read(
        callback: Callable[[], Coroutine[Any, Any, Any]], name: str
    ) -> None:
        async def read() -> None:
            if reused_runtime:
                while (delay := coord.cloud_retry_delay) > 0:
                    await asyncio.sleep(delay)
                if not coord.runtime_active:
                    return
            await callback()

        _schedule_background_task(read(), name)

    # Start background work only after entities have been forwarded so restored
    # topology can create entities first and warmup can fill in live state later.
    # Schedule warmup first so the bounded startup power stage gets priority over
    # other optional background work competing for the shared read limiter.
    startup_warmup = getattr(coord, "async_start_startup_warmup", None)
    if not callable(startup_warmup):
        refresh_runner = getattr(coord, "refresh_runner", None)
        startup_warmup = getattr(refresh_runner, "async_start_startup_warmup", None)
    if callable(startup_warmup):
        _schedule_startup_read(
            startup_warmup,
            f"{DOMAIN}_startup_warmup",
        )

    export_runtime = getattr(coord, "export_limit_runtime", None)
    if export_runtime is not None and export_runtime.enabled:
        _schedule_startup_read(
            export_runtime.async_start, f"{DOMAIN}_export_limit_start"
        )

    grid_profile_startup_probe = getattr(
        coord, "async_refresh_grid_profile_metadata", None
    )
    grid_profile_controls_enabled = bool(
        entry.options.get(
            OPT_GRID_PROFILE_CONTROLS_ENABLED,
            DEFAULT_GRID_PROFILE_CONTROLS_ENABLED,
        )
    )
    if grid_profile_controls_enabled and callable(grid_profile_startup_probe):
        _schedule_startup_read(
            lambda: grid_profile_startup_probe(force=not reused_runtime, startup=True),
            f"{DOMAIN}_grid_profile_startup_probe",
        )

    schedule_sync = getattr(coord, "schedule_sync", None)
    if schedule_sync is not None and hasattr(schedule_sync, "async_start"):
        _schedule_startup_read(
            schedule_sync.async_start,
            f"{DOMAIN}_schedule_sync_start",
        )

    total_setup_seconds = _time.monotonic() - setup_started
    finish_setup_tracking = getattr(coord, "finish_setup_tracking", None)
    if callable(finish_setup_tracking):
        finish_setup_tracking(total_setup_seconds)
    else:
        setup_timings["total_s"] = round(total_setup_seconds, 3)
        coord._setup_phase_timings = dict(setup_timings)
        setup_milestones["setup_complete"] = setup_timings["total_s"]
    return True


async def _async_release_runtime(
    entry: EnphaseConfigEntry,
    runtime_data: EnphaseRuntimeData,
    *,
    preserve_for_reload: bool = False,
) -> ReloadSnapshot | None:
    """Run all cleanup steps and retain a handoff only after a clean release."""

    coord = runtime_data.coordinator
    snapshot: ReloadSnapshot | None = None
    cleanup_failed = False

    async def prepare_handoff() -> None:
        nonlocal snapshot
        if cleanup_failed:
            return
        quiesce = getattr(coord, "async_quiesce_for_reload", None)
        if callable(quiesce) and await quiesce() is False:
            runtime_data.preserve_for_reload = False
            return
        capture = getattr(coord, "capture_reload_snapshot", None)
        if callable(capture):
            snapshot = capture()

    cleanup_runtime = getattr(coord, "async_cleanup_runtime_state", None)
    if not callable(cleanup_runtime):
        cleanup_runtime = getattr(coord, "cleanup_runtime_state", None)
    cleanup_steps = (
        getattr(coord, "mark_runtime_stopped", None),
        getattr(runtime_data.activity_publisher, "stop", None),
        runtime_data.live_status.async_stop_sampling,
        runtime_data.live_status.async_stop,
        runtime_data.async_stop_weather,
        getattr(getattr(coord, "schedule_sync", None), "async_stop", None),
        prepare_handoff if preserve_for_reload else None,
        cleanup_runtime,
        getattr(coord, "async_close", None),
    )
    for cleanup in cleanup_steps:
        if not callable(cleanup):
            continue
        try:
            result = cleanup()
            if inspect.isawaitable(result):
                result = await result
            if result is False:
                cleanup_failed = True
        except Exception:  # noqa: BLE001 - continue releasing the remaining resources
            cleanup_failed = True
            _LOGGER.exception(
                "Failed cleaning up runtime for entry %s",
                entry.entry_id,
            )
    if cleanup_failed:
        runtime_data.preserve_for_reload = False
        return None
    return snapshot


async def async_setup_entry(hass: HomeAssistant, entry: EnphaseConfigEntry) -> bool:
    """Set up an Enphase config entry, restoring detached cached state when safe."""

    handoffs = hass.data.get(_RUNTIME_HANDOFF_KEY)
    handoff = handoffs.pop(entry.entry_id, None) if isinstance(handoffs, dict) else None
    if (
        isinstance(handoff, ReloadHandoff)
        and handoff.owner() is not asyncio.current_task()
    ):
        handoff = None
    try:
        return await _async_setup_entry_impl(
            hass, entry, handoff if isinstance(handoff, ReloadHandoff) else None
        )
    except BaseException:
        runtime_data = getattr(entry, "runtime_data", None)
        if isinstance(runtime_data, EnphaseRuntimeData):
            await _async_release_runtime(entry, runtime_data)
            if getattr(entry, "runtime_data", None) is runtime_data:
                entry.runtime_data = None
        raise


async def async_remove_entry(hass: HomeAssistant, entry: EnphaseConfigEntry) -> None:
    """Clean up retained control state and Repairs on entry removal."""
    await async_clear_export_limit_entry_access(hass, entry.entry_id)
    clear_grid_profile_entry_writes(hass, entry.entry_id)
    async_remove_entry_issues(hass, entry)


async def _async_finish_unload(
    hass: HomeAssistant,
    entry: EnphaseConfigEntry,
    runtime_data: EnphaseRuntimeData,
    started: float,
    owner: ReferenceType[asyncio.Task[Any]],
) -> bool:
    """Release the runtime and publish a handoff only if the entry still owns it."""

    runtime_data.consume_internal_data_updates()
    applied = runtime_data.applied_data
    identity = reload_identity(entry.data)
    can_handoff = (
        entry.setup_lock.locked()
        and not hass.is_stopping
        and entry.disabled_by is None
        and applied is not None
        and reload_identity(applied) == identity
        and (runtime_data.preserve_for_reload or applied == entry.data)
    )
    snapshot = await _async_release_runtime(
        entry, runtime_data, preserve_for_reload=can_handoff
    )
    if getattr(entry, "runtime_data", None) is runtime_data:
        if isinstance(snapshot, ReloadSnapshot):
            handoffs = hass.data.setdefault(_RUNTIME_HANDOFF_KEY, {})
            handoff = ReloadHandoff(
                snapshot, identity, round(_time.monotonic() - started, 3), owner
            )
            handoffs[entry.entry_id] = handoff

            async def expire_after_unload() -> None:
                # The owner check rejects requests queued ahead of this cleanup.
                # Core calls setup in the same task when it holds the reload lock.
                async with entry.setup_lock:
                    if handoffs.get(entry.entry_id) is handoff:
                        handoffs.pop(entry.entry_id)

            hass.async_create_background_task(
                expire_after_unload(),
                f"{DOMAIN}_expire_reload_handoff",
                eager_start=True,
            )
        entry.runtime_data = None
    return True


async def _async_unload_platforms_and_runtime(
    hass: HomeAssistant,
    entry: EnphaseConfigEntry,
    runtime_data: EnphaseRuntimeData | None,
    owner: ReferenceType[asyncio.Task[Any]],
) -> bool:
    started = _time.monotonic()
    trial_unload = (
        runtime_data.live_status.defer_removal_fallback()
        if runtime_data is not None
        else nullcontext()
    )
    with trial_unload:
        await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)
    if runtime_data is None:
        entry.runtime_data = None
        return True

    # Platform unload has succeeded. Keep release running even if the
    # operation that unloaded the platforms is cancelled.
    teardown = asyncio.create_task(
        _async_finish_unload(hass, entry, runtime_data, started, owner),
        name=f"{DOMAIN}_release_runtime",
        eager_start=True,
    )
    return await _async_wait_for_unload_result(teardown)


async def async_unload_entry(hass: HomeAssistant, entry: EnphaseConfigEntry) -> bool:
    try:
        runtime_data = get_runtime_data(entry)
    except RuntimeError:
        runtime_data = None

    unload = runtime_data.unload_task if runtime_data is not None else None
    if unload is None or unload.done():
        owner = ref(cast(asyncio.Task[Any], asyncio.current_task()))
        unload = hass.async_create_task(
            _async_unload_platforms_and_runtime(hass, entry, runtime_data, owner),
            f"{DOMAIN}_unload",
        )
        if runtime_data is not None:
            runtime_data.unload_task = unload

    return await _async_wait_for_unload_result(unload)


async def _async_wait_for_unload_result(unload: asyncio.Task[bool]) -> bool:
    """Keep the unload waiter alive until Home Assistant has a result."""

    while True:
        try:
            return await asyncio.shield(unload)
        except asyncio.CancelledError:
            if unload.cancelled():
                return False
            waiter = asyncio.current_task()
            assert waiter is not None
            waiter.uncancel()
