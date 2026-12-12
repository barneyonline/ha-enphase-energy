from __future__ import annotations

import importlib
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er

from custom_components.enphase_ev import (
    DOMAIN,
    _prune_inactive_serial_entities,
    _remove_empty_inactive_serial_devices,
    _serial_entity_group_from_unique_id,
)
from custom_components.enphase_ev.const import (
    CONF_SITE_ID,
    DIRECTIONAL_BATTERY_ENERGY_FIELDS,
)
from custom_components.enphase_ev.directional_battery_power import (
    DIRECTIONAL_BATTERY_POWER_FIELDS,
)
from custom_components.enphase_ev.registry_sync import RegistryCleanupRetry
from custom_components.enphase_ev.serial_discovery import (
    active_battery_serials_for_cleanup,
    active_charger_serials_for_cleanup,
    active_inverter_serials_for_cleanup,
    active_serial_registry_identifiers,
    all_active_serial_registry_identifiers,
    inventory_type_available_for_cleanup,
    inventory_type_bucket_empty_for_cleanup,
    inventory_type_bucket_for_cleanup,
    inventory_type_selected_for_cleanup,
    serials_from_getter,
)
from custom_components.enphase_ev.state_models import BatteryStorageDiscoverySnapshot
from tests.components.enphase_ev.random_ids import RANDOM_SERIAL
from custom_components.enphase_ev.serial_entity_metadata import (
    charger_entity_serial_from_unique_id,
    prefixed_serial_from_unique_id,
)


@pytest.mark.asyncio
async def test_remove_empty_inactive_serial_devices_keeps_devices_with_entities(
    hass: HomeAssistant, config_entry
) -> None:
    site_id = config_entry.data[CONF_SITE_ID]
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    active_serial = RANDOM_SERIAL
    inactive_serial = "EV-RETIRED"

    active_device = dev_reg.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        identifiers={(DOMAIN, active_serial)},
        manufacturer="Enphase",
        name="Active Charger",
    )
    inactive_device = dev_reg.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        identifiers={(DOMAIN, inactive_serial)},
        manufacturer="Enphase",
        name="Retired Charger",
    )
    type_device = dev_reg.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        identifiers={(DOMAIN, f"type:{site_id}:envoy")},
        manufacturer="Enphase",
        name="Gateway",
    )
    stale_entity = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{DOMAIN}_{inactive_serial}_status",
        config_entry=config_entry,
        device_id=inactive_device.id,
    )
    coord = SimpleNamespace(
        _devices_inventory_ready=True,
        _selected_type_keys={"iqevse"},
        inventory_view=SimpleNamespace(has_type_for_entities=lambda _key: False),
        iter_serials=lambda: [active_serial],
        iter_battery_serials=lambda: [],
        iter_inverter_serials=lambda: [],
    )

    assert (
        _remove_empty_inactive_serial_devices(
            hass, config_entry, coord, dev_reg, site_id
        )
        == 0
    )
    assert dev_reg.async_get(inactive_device.id) is not None

    ent_reg.async_remove(stale_entity.entity_id)

    assert (
        _remove_empty_inactive_serial_devices(
            hass, config_entry, coord, dev_reg, site_id
        )
        == 1
    )
    assert dev_reg.async_get(active_device.id) is not None
    assert dev_reg.async_get(inactive_device.id) is None
    assert dev_reg.async_get(type_device.id) is not None


@pytest.mark.asyncio
async def test_remove_empty_inactive_serial_devices_preserves_active_supported_devices(
    hass: HomeAssistant, config_entry
) -> None:
    site_id = config_entry.data[CONF_SITE_ID]
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    active_battery = "BAT-ACTIVE"
    active_inverter = "INV-ACTIVE"
    inactive_battery = "BAT-RETIRED"

    active_battery_device = dev_reg.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        identifiers={(DOMAIN, active_battery)},
        manufacturer="Enphase",
        name="Active Battery",
    )
    active_inverter_device = dev_reg.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        identifiers={(DOMAIN, active_inverter)},
        manufacturer="Enphase",
        name="Active Microinverter",
    )
    inactive_battery_device = dev_reg.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        identifiers={(DOMAIN, inactive_battery)},
        manufacturer="Enphase",
        name="Retired Battery",
    )
    stale_entity = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{DOMAIN}_site_{site_id}_battery_{inactive_battery}_status",
        config_entry=config_entry,
        device_id=inactive_battery_device.id,
    )
    coord = SimpleNamespace(
        _devices_inventory_ready=True,
        _selected_type_keys={"encharge", "microinverter"},
        inventory_view=SimpleNamespace(
            has_type_for_entities=lambda key: key in {"encharge", "microinverter"}
        ),
        battery_storage_discovery=BatteryStorageDiscoverySnapshot(
            roster_authoritative=True,
            confirmed_serials=frozenset({active_battery}),
        ),
        include_inverters=True,
        _inverters_inventory_payload={},
        iter_serials=lambda: [],
        iter_battery_serials=lambda: [active_battery],
        iter_inverter_serials=lambda: [active_inverter],
    )

    assert all_active_serial_registry_identifiers(coord) == {
        active_battery,
        active_inverter,
    }
    assert (
        _remove_empty_inactive_serial_devices(
            hass, config_entry, coord, dev_reg, site_id
        )
        == 0
    )

    ent_reg.async_remove(stale_entity.entity_id)

    assert (
        _remove_empty_inactive_serial_devices(
            hass, config_entry, coord, dev_reg, site_id
        )
        == 1
    )
    assert dev_reg.async_get(active_battery_device.id) is not None
    assert dev_reg.async_get(active_inverter_device.id) is not None
    assert dev_reg.async_get(inactive_battery_device.id) is None


@pytest.mark.asyncio
async def test_prune_inactive_serial_entities_removes_retired_charger_entities(
    hass: HomeAssistant, config_entry
) -> None:
    site_id = config_entry.data[CONF_SITE_ID]
    ent_reg = er.async_get(hass)
    active_serial = RANDOM_SERIAL
    inactive_serial = "EV-RETIRED"
    active_battery = "BAT-ACTIVE"
    inactive_battery = "BAT-RETIRED"
    active_inverter = "INV-ACTIVE"
    inactive_inverter = "INV-RETIRED"
    coord = SimpleNamespace(
        _devices_inventory_ready=True,
        inventory_view=SimpleNamespace(
            has_type_for_entities=lambda key: key
            in {"encharge", "ac_battery", "microinverter"}
        ),
        battery_storage_discovery=BatteryStorageDiscoverySnapshot(
            roster_authoritative=True,
            confirmed_serials=frozenset({active_battery}),
        ),
        battery_has_acb=True,
        include_inverters=True,
        _inverters_inventory_payload={},
        iter_serials=lambda: [active_serial],
        iter_battery_serials=lambda: [active_battery],
        iter_inverter_serials=lambda: [active_inverter],
    )

    stale_sensor = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{DOMAIN}_{inactive_serial}_charging_amps",
        config_entry=config_entry,
    )
    stale_binary = ent_reg.async_get_or_create(
        "binary_sensor",
        DOMAIN,
        f"{DOMAIN}_{inactive_serial}_connected",
        config_entry=config_entry,
    )
    active_sensor = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{DOMAIN}_{active_serial}_last_rpt",
        config_entry=config_entry,
    )
    active_connector_sensor = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{DOMAIN}_{active_serial}_connector_status",
        config_entry=config_entry,
    )
    active_authentication_sensor = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{DOMAIN}_{active_serial}_charger_authentication",
        config_entry=config_entry,
    )
    site_sensor = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{DOMAIN}_site_{site_id}_service_status",
        config_entry=config_entry,
    )
    inverter_sensor = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{DOMAIN}_inverter_{active_inverter}_lifetime_energy",
        config_entry=config_entry,
    )
    stale_battery_sensor = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{DOMAIN}_site_{site_id}_battery_{inactive_battery}_status",
        config_entry=config_entry,
    )
    active_battery_sensor = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{DOMAIN}_site_{site_id}_battery_{active_battery}_status",
        config_entry=config_entry,
    )
    site_battery_sensors = [
        ent_reg.async_get_or_create(
            "sensor",
            DOMAIN,
            f"{DOMAIN}_site_{site_id}_{key}",
            config_entry=config_entry,
        )
        for key in (
            "battery_power",
            "battery_mode",
            "battery_overall_charge",
            "battery_overall_status",
            "battery_available_energy",
            "battery_available_power",
            "battery_last_reported",
            "battery_cfg_schedule_status",
            "battery_schedule_summary",
            "battery_cfg_schedules",
            "battery_dtg_schedules",
            "battery_rbd_schedules",
            *DIRECTIONAL_BATTERY_ENERGY_FIELDS,
            *DIRECTIONAL_BATTERY_POWER_FIELDS,
        )
    ]
    stale_inverter_sensor = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{DOMAIN}_inverter_{inactive_inverter}_lifetime_energy",
        config_entry=config_entry,
    )

    assert _prune_inactive_serial_entities(hass, config_entry, coord, site_id) == 4

    assert ent_reg.async_get(stale_sensor.entity_id) is None
    assert ent_reg.async_get(stale_binary.entity_id) is None
    assert ent_reg.async_get(stale_battery_sensor.entity_id) is None
    assert ent_reg.async_get(stale_inverter_sensor.entity_id) is None
    assert ent_reg.async_get(active_sensor.entity_id) is not None
    assert ent_reg.async_get(active_connector_sensor.entity_id) is not None
    assert ent_reg.async_get(active_authentication_sensor.entity_id) is not None
    assert ent_reg.async_get(active_battery_sensor.entity_id) is not None
    for sensor in site_battery_sensors:
        assert ent_reg.async_get(sensor.entity_id) is not None
    assert ent_reg.async_get(site_sensor.entity_id) is not None
    assert ent_reg.async_get(inverter_sensor.entity_id) is not None


async def test_retired_charger_cleanup_continues_after_device_removal_error(
    hass, config_entry, monkeypatch
):
    devices = dr.async_get(hass)
    entities = er.async_get(hass)
    old_devices = []
    for serial in ("OLD-1", "OLD-2"):
        device = devices.async_get_or_create(
            config_entry_id=config_entry.entry_id, identifiers={(DOMAIN, serial)}
        )
        old_devices.append(device)
        entities.async_get_or_create(
            "sensor",
            DOMAIN,
            f"{DOMAIN}_{serial}_status",
            config_entry=config_entry,
            device_id=device.id,
        )
    remove_device = devices.async_remove_device

    def remove_one(device_id):
        if device_id == old_devices[0].id:
            raise RuntimeError("Registry update failed")
        remove_device(device_id)

    monkeypatch.setattr(devices, "async_remove_device", remove_one)
    coord = SimpleNamespace(
        cached_reload=True, active_evse_serials=lambda: [RANDOM_SERIAL]
    )
    retry = RegistryCleanupRetry()
    arguments = (hass, config_entry, coord, config_entry.data[CONF_SITE_ID])
    assert (
        _prune_inactive_serial_entities(*arguments, dev_reg=devices, retry=retry) == 2
    )
    assert devices.async_get(old_devices[0].id) is not None
    assert devices.async_get(old_devices[1].id) is None
    assert retry.charger_devices == {old_devices[0].id: "OLD-1"}
    monkeypatch.setattr(devices, "async_remove_device", remove_device)
    assert (
        _prune_inactive_serial_entities(*arguments, dev_reg=devices, retry=retry) == 0
    )
    assert devices.async_get(old_devices[0].id) is None
    assert not retry.pending


async def test_retired_charger_retry_handles_registry_entries_without_device(
    hass, config_entry, monkeypatch
):
    devices = dr.async_get(hass)
    entities = er.async_get(hass)
    sensor = entities.async_get_or_create(
        "sensor", DOMAIN, f"{DOMAIN}_OLD-1_status", config_entry=config_entry
    )
    firmware = entities.async_get_or_create(
        "update", DOMAIN, f"{DOMAIN}_OLD-1_charger_firmware", config_entry=config_entry
    )
    real_remove = entities.async_remove
    fail_once = Mock(side_effect=RuntimeError("Registry update failed"))
    monkeypatch.setattr(entities, "async_remove", fail_once)
    coord = SimpleNamespace(
        cached_reload=True, active_evse_serials=lambda: [RANDOM_SERIAL]
    )
    retry = RegistryCleanupRetry()
    arguments = (hass, config_entry, coord, config_entry.data[CONF_SITE_ID])
    assert (
        _prune_inactive_serial_entities(*arguments, dev_reg=devices, retry=retry) == 0
    )
    fail_once.assert_called_once_with(sensor.entity_id)
    assert retry.pending
    assert not retry.charger_devices

    monkeypatch.setattr(entities, "async_remove", real_remove)
    assert (
        _prune_inactive_serial_entities(*arguments, dev_reg=devices, retry=retry) == 1
    )
    assert not retry.pending
    assert entities.async_get(firmware.entity_id) is firmware


async def test_charger_device_retry_keeps_a_charger_back_in_live_inventory(
    hass, config_entry
):
    devices = dr.async_get(hass)
    device = devices.async_get_or_create(
        config_entry_id=config_entry.entry_id, identifiers={(DOMAIN, RANDOM_SERIAL)}
    )
    coord = SimpleNamespace(
        cached_reload=True, active_evse_serials=lambda: [RANDOM_SERIAL]
    )
    retry = RegistryCleanupRetry(charger_devices={device.id: RANDOM_SERIAL})
    assert (
        _prune_inactive_serial_entities(
            hass,
            config_entry,
            coord,
            config_entry.data[CONF_SITE_ID],
            dev_reg=devices,
            retry=retry,
        )
        == 0
    )
    assert devices.async_get(device.id) is device
    assert not retry.pending


@pytest.mark.asyncio
@pytest.mark.parametrize("ac_capability", [True, None])
async def test_prune_inactive_serial_entities_skips_unknown_device_families(
    hass: HomeAssistant, config_entry, ac_capability
) -> None:
    site_id = config_entry.data[CONF_SITE_ID]
    ent_reg = er.async_get(hass)
    inactive_serial = "EV-RETIRED"
    inactive_battery = "BAT-UNKNOWN"
    inactive_inverter = "INV-UNKNOWN"
    coord = SimpleNamespace(
        _devices_inventory_ready=True,
        inventory_view=SimpleNamespace(
            has_type_for_entities=lambda key: key
            in {"encharge", "ac_battery", "microinverter"}
        ),
        battery_has_acb=ac_capability,
        include_inverters=True,
        _battery_status_payload=None,
        _inverters_inventory_payload=None,
        iter_serials=lambda: [RANDOM_SERIAL],
        iter_battery_serials=lambda: [],
        iter_inverter_serials=lambda: [],
    )

    stale_charger_sensor = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{DOMAIN}_{inactive_serial}_charging_amps",
        config_entry=config_entry,
    )
    stale_battery_sensor = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{DOMAIN}_site_{site_id}_battery_{inactive_battery}_status",
        config_entry=config_entry,
    )
    stale_inverter_sensor = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{DOMAIN}_inverter_{inactive_inverter}_lifetime_energy",
        config_entry=config_entry,
    )

    assert active_serial_registry_identifiers(coord) == {
        "charger": {RANDOM_SERIAL},
        "battery": None,
        "inverter": None,
    }
    assert _prune_inactive_serial_entities(hass, config_entry, coord, site_id) == 1

    assert ent_reg.async_get(stale_charger_sensor.entity_id) is None
    assert ent_reg.async_get(stale_battery_sensor.entity_id) is not None
    assert ent_reg.async_get(stale_inverter_sensor.entity_id) is not None


@pytest.mark.asyncio
async def test_remove_empty_inactive_serial_devices_waits_for_authoritative_families(
    hass: HomeAssistant, config_entry
) -> None:
    site_id = config_entry.data[CONF_SITE_ID]
    dev_reg = dr.async_get(hass)
    inactive_serial = "SERIAL-UNKNOWN-FAMILY"
    inactive_device = dev_reg.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        identifiers={(DOMAIN, inactive_serial)},
        manufacturer="Enphase",
        name="Empty Serial Device",
    )
    coord = SimpleNamespace(
        _devices_inventory_ready=True,
        inventory_view=SimpleNamespace(
            has_type_for_entities=lambda key: key
            in {"encharge", "ac_battery", "microinverter"}
        ),
        battery_has_acb=True,
        include_inverters=True,
        _battery_status_payload=None,
        _inverters_inventory_payload=None,
        iter_serials=lambda: [],
        iter_battery_serials=lambda: [],
        iter_inverter_serials=lambda: [],
    )

    assert (
        _remove_empty_inactive_serial_devices(
            hass, config_entry, coord, dev_reg, site_id
        )
        == 0
    )
    assert dev_reg.async_get(inactive_device.id) is not None


def test_prune_inactive_serial_entities_handles_guard_paths(
    hass: HomeAssistant, config_entry, monkeypatch
) -> None:
    site_id = config_entry.data[CONF_SITE_ID]
    module = importlib.import_module("custom_components.enphase_ev")
    coord_not_ready = SimpleNamespace(
        _devices_inventory_ready=False,
        iter_serials=lambda: [],
    )

    assert (
        _prune_inactive_serial_entities(hass, config_entry, coord_not_ready, site_id)
        == 0
    )
    assert charger_entity_serial_from_unique_id(None, ("_power",)) is None
    assert charger_entity_serial_from_unique_id("other_EV_power", ("_power",)) is None
    assert (
        charger_entity_serial_from_unique_id(f"{DOMAIN}_EV_unknown", ("_power",))
        is None
    )

    coord_ready = SimpleNamespace(
        _devices_inventory_ready=True,
        iter_serials=lambda: [],
    )
    original_er = module.er
    monkeypatch.setattr(module, "er", None)
    assert (
        _prune_inactive_serial_entities(hass, config_entry, coord_ready, site_id) == 0
    )
    monkeypatch.setattr(module, "er", original_er)

    monkeypatch.setattr(
        "custom_components.enphase_ev.er.async_get",
        lambda _hass: (_ for _ in ()).throw(RuntimeError("registry boom")),
    )
    assert (
        _prune_inactive_serial_entities(hass, config_entry, coord_ready, site_id) == 0
    )

    removed: list[str] = []

    class FakeRegistry:
        entities = {
            "light.skip": SimpleNamespace(
                entity_id="light.skip",
                domain="light",
                platform=DOMAIN,
                unique_id=f"{DOMAIN}_EVOLD_power",
                config_entry_id=config_entry.entry_id,
            ),
            "sensor.wrong_entry": SimpleNamespace(
                entity_id="sensor.wrong_entry",
                domain="sensor",
                platform=DOMAIN,
                unique_id=f"{DOMAIN}_EVOLD_power",
                config_entry_id="other-entry",
            ),
            "sensor.no_entity_id": SimpleNamespace(
                entity_id=None,
                domain="sensor",
                platform=DOMAIN,
                unique_id=f"{DOMAIN}_EVOLD_power",
                config_entry_id=config_entry.entry_id,
            ),
            "sensor.raise": SimpleNamespace(
                entity_id="sensor.raise",
                domain="sensor",
                platform=DOMAIN,
                unique_id=f"{DOMAIN}_EVOLD_status",
                config_entry_id=config_entry.entry_id,
            ),
            "sensor.domain_from_entity": SimpleNamespace(
                entity_id="sensor.domain_from_entity",
                domain=None,
                platform=DOMAIN,
                unique_id=f"{DOMAIN}_EVOLD_charging_amps",
                config_entry_id=config_entry.entry_id,
            ),
        }

        def async_remove(self, entity_id):
            if entity_id == "sensor.raise":
                raise RuntimeError("remove boom")
            removed.append(entity_id)

    monkeypatch.setattr(
        "custom_components.enphase_ev.er.async_get",
        lambda _hass: FakeRegistry(),
    )

    assert (
        _prune_inactive_serial_entities(hass, config_entry, coord_ready, site_id) == 1
    )
    assert removed == ["sensor.domain_from_entity"]


def test_serial_registry_identifier_helpers_cover_edge_paths(config_entry) -> None:
    site_id = config_entry.data[CONF_SITE_ID]

    class BadIter:
        def __iter__(self):
            raise RuntimeError("boom")

    class BadSelected(tuple):
        def __iter__(self):
            raise RuntimeError("selected boom")

    class BadSite:
        def __str__(self) -> str:
            raise RuntimeError("site boom")

    class EmptyCoord:
        pass

    def _raise_type(_key):
        raise RuntimeError("type boom")

    assert inventory_type_available_for_cleanup(EmptyCoord(), "encharge") is None
    assert (
        inventory_type_available_for_cleanup(
            SimpleNamespace(
                inventory_view=SimpleNamespace(has_type_for_entities=_raise_type)
            ),
            "encharge",
        )
        is None
    )
    assert inventory_type_selected_for_cleanup(EmptyCoord(), " ") is False
    assert (
        inventory_type_selected_for_cleanup(
            SimpleNamespace(_selected_type_keys=BadSelected(("encharge",))),
            "encharge",
        )
        is True
    )
    assert inventory_type_bucket_for_cleanup(EmptyCoord(), " ") is None
    assert (
        inventory_type_bucket_empty_for_cleanup(
            SimpleNamespace(_type_device_buckets={"encharge": {"devices": []}}),
            "encharge",
        )
        is False
    )
    assert serials_from_getter(None) is None
    assert active_serial_registry_identifiers(
        SimpleNamespace(_devices_inventory_ready=False)
    ) == {
        "charger": None,
        "battery": None,
        "inverter": None,
    }
    assert (
        active_serial_registry_identifiers(
            SimpleNamespace(
                _devices_inventory_ready=True,
                _active_inventory_evse_serials=lambda: (_ for _ in ()).throw(
                    RuntimeError("evse boom")
                ),
            )
        )["charger"]
        is None
    )
    assert (
        active_serial_registry_identifiers(
            SimpleNamespace(
                _devices_inventory_ready=True,
                _active_inventory_evse_serials=lambda: None,
            )
        )["charger"]
        is None
    )
    assert (
        active_serial_registry_identifiers(
            SimpleNamespace(
                _devices_inventory_ready=True,
                include_inverters=False,
                iter_serials=lambda: [],
            )
        )["inverter"]
        == set()
    )
    assert active_charger_serials_for_cleanup(
        SimpleNamespace(_devices_inventory_ready=True, iter_serials=lambda: ["EV-1"])
    ) == {"EV-1"}
    assert active_battery_serials_for_cleanup(
        SimpleNamespace(
            _devices_inventory_ready=True,
            inventory_view=SimpleNamespace(
                has_type_for_entities=lambda key: key == "encharge"
            ),
            battery_storage_discovery=BatteryStorageDiscoverySnapshot(
                roster_authoritative=True,
                confirmed_serials=frozenset({"BAT-1"}),
            ),
            iter_battery_serials=lambda: ["BAT-1"],
        )
    ) == {"BAT-1"}
    assert (
        active_battery_serials_for_cleanup(
            SimpleNamespace(
                _devices_inventory_ready=True,
                battery_storage_discovery=BatteryStorageDiscoverySnapshot(
                    roster_authoritative=True
                ),
            )
        )
        is None
    )
    assert (
        active_battery_serials_for_cleanup(
            SimpleNamespace(
                _devices_inventory_ready=True,
                inventory_view=SimpleNamespace(
                    has_type_for_entities=lambda _key: False
                ),
                iter_battery_serials=lambda: ["BAT-STALE"],
            )
        )
        is None
    )
    assert (
        active_battery_serials_for_cleanup(
            SimpleNamespace(
                _devices_inventory_ready=True,
                _selected_type_keys={"iqevse"},
                inventory_view=SimpleNamespace(
                    has_type_for_entities=lambda _key: False
                ),
                iter_battery_serials=lambda: ["BAT-STALE"],
            )
        )
        == set()
    )
    assert (
        active_battery_serials_for_cleanup(
            SimpleNamespace(
                _devices_inventory_ready=True,
                inventory_view=SimpleNamespace(
                    has_type_for_entities=lambda _key: False
                ),
                battery_storage_discovery=BatteryStorageDiscoverySnapshot(
                    roster_authoritative=True,
                    confirmed_serials=frozenset(),
                ),
                iter_battery_serials=lambda: [],
            )
        )
        == set()
    )
    assert (
        active_battery_serials_for_cleanup(
            SimpleNamespace(
                _devices_inventory_ready=True,
                _selected_type_keys={"encharge"},
                inventory_view=SimpleNamespace(
                    has_type_for_entities=lambda _key: False,
                    type_bucket=lambda _key: {"count": "bad", "devices": []},
                ),
                iter_battery_serials=lambda: ["BAT-STALE"],
            )
        )
        is None
    )
    assert (
        active_battery_serials_for_cleanup(
            SimpleNamespace(
                _devices_inventory_ready=True,
                _selected_type_keys={"encharge"},
                inventory_view=SimpleNamespace(
                    has_type_for_entities=lambda _key: False,
                    type_bucket=lambda _key: {"count": 0, "devices": "bad"},
                ),
                iter_battery_serials=lambda: ["BAT-STALE"],
            )
        )
        is None
    )
    assert (
        active_battery_serials_for_cleanup(
            SimpleNamespace(
                _devices_inventory_ready=True,
                _selected_type_keys={"encharge"},
                inventory_view=SimpleNamespace(
                    has_type_for_entities=lambda _key: False,
                    type_bucket=lambda _key: {"count": 0, "devices": []},
                ),
                iter_battery_serials=lambda: ["BAT-STALE"],
            )
        )
        == set()
    )
    assert active_inverter_serials_for_cleanup(
        SimpleNamespace(
            _devices_inventory_ready=True,
            inventory_view=SimpleNamespace(
                has_type_for_entities=lambda key: key == "microinverter"
            ),
            include_inverters=True,
            _inverters_inventory_payload={},
            iter_inverter_serials=lambda: ["INV-1"],
        )
    ) == {"INV-1"}
    assert (
        active_inverter_serials_for_cleanup(
            SimpleNamespace(
                _devices_inventory_ready=True,
                inventory_view=SimpleNamespace(
                    has_type_for_entities=lambda _key: False
                ),
                include_inverters=True,
                iter_inverter_serials=lambda: ["INV-STALE"],
            )
        )
        is None
    )
    assert (
        active_inverter_serials_for_cleanup(
            SimpleNamespace(
                _devices_inventory_ready=True,
                _selected_type_keys={"iqevse"},
                inventory_view=SimpleNamespace(
                    has_type_for_entities=lambda _key: False
                ),
                include_inverters=True,
                iter_inverter_serials=lambda: ["INV-STALE"],
            )
        )
        == set()
    )
    assert (
        active_inverter_serials_for_cleanup(
            SimpleNamespace(
                _devices_inventory_ready=True,
                inventory_view=SimpleNamespace(
                    has_type_for_entities=lambda _key: False
                ),
                include_inverters=True,
                _inverters_inventory_payload={},
                iter_inverter_serials=lambda: [],
            )
        )
        == set()
    )

    coord = SimpleNamespace(
        _devices_inventory_ready=True,
        inventory_view=SimpleNamespace(
            has_type_for_entities=lambda key: key == "encharge"
        ),
        battery_storage_discovery=BatteryStorageDiscoverySnapshot(
            roster_authoritative=True,
            confirmed_serials=frozenset({"BAT-1"}),
        ),
        iter_serials=lambda: BadIter(),
        iter_battery_serials=lambda: [None, " BAT-1 "],
        iter_inverter_serials=lambda: [],
    )

    assert all_active_serial_registry_identifiers(coord) == {"BAT-1"}
    assert (
        prefixed_serial_from_unique_id(
            f"{DOMAIN}_site_{site_id}_battery_overall_status",
            prefix=f"{DOMAIN}_site_{site_id}_battery_",
            suffixes=("_status",),
            blocked_unique_ids={f"{DOMAIN}_site_{site_id}_battery_overall_status"},
        )
        is None
    )
    assert (
        prefixed_serial_from_unique_id(
            f"{DOMAIN}_site_{site_id}_battery_BAT-1_unknown",
            prefix=f"{DOMAIN}_site_{site_id}_battery_",
            suffixes=("_status",),
        )
        is None
    )
    assert (
        _serial_entity_group_from_unique_id(
            f"{DOMAIN}_site_{site_id}_battery_BAT-1_status",
            domain="sensor",
            site_id=BadSite(),
        )
        is None
    )


def test_remove_empty_inactive_serial_devices_handles_guard_paths(
    hass: HomeAssistant, config_entry, monkeypatch
) -> None:
    module = importlib.import_module("custom_components.enphase_ev")
    coord_not_ready = SimpleNamespace(
        _devices_inventory_ready=False,
        iter_serials=lambda: [],
    )
    dev_reg = SimpleNamespace(async_remove_device=Mock())

    assert (
        _remove_empty_inactive_serial_devices(
            hass, config_entry, coord_not_ready, dev_reg, "site-1"
        )
        == 0
    )

    original_er = module.er
    monkeypatch.setattr(module, "er", None)
    coord_ready = SimpleNamespace(
        _devices_inventory_ready=True,
        _selected_type_keys={"iqevse"},
        inventory_view=SimpleNamespace(has_type_for_entities=lambda _key: False),
        iter_serials=lambda: [],
        iter_battery_serials=lambda: [],
        iter_inverter_serials=lambda: [],
    )
    assert (
        _remove_empty_inactive_serial_devices(
            hass, config_entry, coord_ready, dev_reg, "site-1"
        )
        == 0
    )
    monkeypatch.setattr(module, "er", original_er)

    ent_reg = SimpleNamespace(entities={})
    monkeypatch.setattr(
        "custom_components.enphase_ev.er.async_get",
        lambda _hass: ent_reg,
    )
    assert (
        _remove_empty_inactive_serial_devices(
            hass,
            config_entry,
            coord_ready,
            SimpleNamespace(devices={}),
            "site-1",
        )
        == 0
    )

    class BadIdentifier:
        def __str__(self) -> str:
            raise RuntimeError("boom")

    devices = {
        "foreign-entry": SimpleNamespace(
            id="foreign-entry",
            config_entry_id="other-entry",
            identifiers={(DOMAIN, "EV-FOREIGN")},
        ),
        "no-identifiers": SimpleNamespace(
            id="no-identifiers",
            config_entry_id=config_entry.entry_id,
            identifiers=set(),
        ),
        "other-domain": SimpleNamespace(
            id="other-domain",
            config_entry_id=config_entry.entry_id,
            identifiers={("other", "EV-OTHER")},
        ),
        "bad-identifier": SimpleNamespace(
            id="bad-identifier",
            config_entry_id=config_entry.entry_id,
            identifiers={(DOMAIN, BadIdentifier())},
        ),
        "no-id": SimpleNamespace(
            id=None,
            config_entry_id=config_entry.entry_id,
            identifiers={(DOMAIN, "EV-NO-ID")},
        ),
        "remove-fails": SimpleNamespace(
            id="remove-fails",
            config_entry_id=config_entry.entry_id,
            identifiers={(DOMAIN, "EV-REMOVE-FAILS")},
        ),
    }
    dev_reg_failing_remove = SimpleNamespace(
        devices=devices,
        async_remove_device=lambda _device_id: (_ for _ in ()).throw(
            RuntimeError("remove failed")
        ),
    )

    assert (
        _remove_empty_inactive_serial_devices(
            hass, config_entry, coord_ready, dev_reg_failing_remove, "site-1"
        )
        == 0
    )
    monkeypatch.setattr(module, "er", original_er)

    monkeypatch.setattr(
        "custom_components.enphase_ev.er.async_get",
        lambda _hass: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    assert (
        _remove_empty_inactive_serial_devices(
            hass, config_entry, coord_ready, dev_reg, "site-1"
        )
        == 0
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("keep_device", [False, True])
async def test_retire_ac_battery_entities_preserves_other_families_and_owners(
    hass: HomeAssistant, config_entry, keep_device: bool
) -> None:
    from pytest_homeassistant.common import MockConfigEntry

    from custom_components.enphase_ev.registry_migrations import (
        _remove_retired_ac_battery_entities,
    )

    site_id = config_entry.data[CONF_SITE_ID]
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    device = dev_reg.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        identifiers={(DOMAIN, f"type:{site_id}:ac_battery")},
    )
    other_entry = MockConfigEntry(domain=DOMAIN, data={CONF_SITE_ID: "other"})
    other_entry.add_to_hass(hass)
    retired = [
        ent_reg.async_get_or_create(
            domain,
            DOMAIN,
            f"{DOMAIN}_site_{site_id}_{suffix}",
            config_entry=config_entry,
            device_id=device.id,
        )
        for domain, suffix in (
            ("sensor", "ac_battery_overall_status"),
            ("sensor", "ac_battery_BAT-1_charge_level"),
            ("sensor", "ac_battery_BAT-1_last_reported_at"),
            ("sensor", "type_ac_battery_inventory"),
            ("switch", "ac_battery_sleep_mode"),
            ("select", "ac_battery_target_state_of_charge"),
        )
    ]
    retained = [
        ent_reg.async_get_or_create(
            "sensor",
            platform,
            unique_id,
            config_entry=owner,
        )
        for platform, unique_id, owner in (
            (
                DOMAIN,
                f"{DOMAIN}_site_{site_id}_battery_BAT-1_charge_level",
                config_entry,
            ),
            (DOMAIN, f"{DOMAIN}_site_other_ac_battery_power", config_entry),
            (DOMAIN, f"{DOMAIN}_site_{site_id}_ac_battery_other_entry", other_entry),
            (
                "other",
                f"{DOMAIN}_site_{site_id}_ac_battery_other_platform",
                config_entry,
            ),
        )
    ]
    if keep_device:
        retained.append(
            ent_reg.async_get_or_create(
                "sensor",
                "other",
                "unrelated",
                config_entry=config_entry,
                device_id=device.id,
            )
        )

    # Cleanup is idempotent and covers disabled/previously unavailable entities.
    for _ in range(2):
        _remove_retired_ac_battery_entities(hass, config_entry, dev_reg, site_id)
    assert all(ent_reg.async_get(entity.entity_id) is None for entity in retired)
    assert all(ent_reg.async_get(entity.entity_id) is not None for entity in retained)
    assert (dev_reg.async_get(device.id) is not None) is keep_device


@pytest.mark.asyncio
@pytest.mark.parametrize("readiness", ["missing", "failed", "not_ready"])
async def test_retire_ac_battery_without_successful_inventory(
    hass: HomeAssistant, config_entry, readiness: str
) -> None:
    from custom_components.enphase_ev.registry_migrations import (
        _complete_startup_migrations_if_ready,
    )

    site_id = config_entry.data[CONF_SITE_ID]
    hass.config_entries.async_update_entry(
        config_entry, data={**config_entry.data, "startup_migration_version": 6}
    )
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    device = dev_reg.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        identifiers={(DOMAIN, f"type:{site_id}:ac_battery")},
    )
    entity = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{DOMAIN}_site_{site_id}_ac_battery_overall_status",
        config_entry=config_entry,
        device_id=device.id,
    )
    coord = SimpleNamespace()
    if readiness == "failed":
        coord.startup_migrations_ready = Mock(side_effect=RuntimeError("unavailable"))
    elif readiness == "not_ready":
        coord.startup_migrations_ready = Mock(return_value=False)
    for _ in range(2):
        _complete_startup_migrations_if_ready(
            hass, config_entry, coord, dev_reg, site_id
        )
    assert ent_reg.async_get(entity.entity_id) is None
    assert dev_reg.async_get(device.id) is None
    # Inventory-dependent migrations must still run once inventory is available.
    assert config_entry.data["startup_migration_version"] == 6
