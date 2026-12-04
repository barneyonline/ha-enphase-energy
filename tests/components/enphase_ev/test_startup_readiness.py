"""Measure real state writes at startup without exporting identifiers."""

from datetime import timedelta
from time import monotonic

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import async_fire_time_changed

from custom_components.enphase_ev.const import DOMAIN
from custom_components.enphase_ev.startup_readiness import StartupReadiness


async def test_direct_runtime_cleanup_stops_startup_observation(
    hass, config_entry, coordinator_factory
):
    coordinator = coordinator_factory()
    coordinator.config_entry = config_entry
    sensor = er.async_get(hass).async_get_or_create(
        "sensor",
        DOMAIN,
        "site-power",
        config_entry=config_entry,
        translation_key="site_consumption_power",
    )
    coordinator.begin_setup_tracking(monotonic(), {}, {})
    coordinator.start_startup_readiness()
    readiness = coordinator.startup_readiness
    assert readiness._stop_registry is not None

    await coordinator.async_cleanup_runtime_state()
    hass.states.async_set(
        sensor.entity_id, "100", {"sampled_at_utc": dt_util.utcnow().isoformat()}
    )
    await hass.async_block_till_done()

    assert not readiness.diagnostics()
    assert readiness._stop_registry is readiness._stop_timer is None


async def test_readiness_measures_existing_and_new_usable_states(hass, config_entry):
    registry = er.async_get(hass)
    power = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        "site-power",
        config_entry=config_entry,
        translation_key="site_consumption_power",
    )
    hass.states.async_set(power.entity_id, "100")
    readiness = StartupReadiness(
        hass,
        config_entry.entry_id,
        monotonic(),
        lambda family, _unique_id, state: (
            True,
            family == "charger_power" or state.attributes.get("method") == "live",
        ),
    )
    readiness.start()
    try:
        assert "site_power" not in readiness.diagnostics()
        charger = registry.async_get_or_create(
            "sensor",
            DOMAIN,
            "charger-power",
            config_entry=config_entry,
            translation_key="power",
        )
        await hass.async_block_till_done()
        hass.states.async_set(power.entity_id, "100")
        hass.states.async_set(charger.entity_id, "0", {"method": "seeded"})
        await hass.async_block_till_done()
        assert readiness.diagnostics()["site_power"]["first_usable_s"] is not None
        assert readiness.diagnostics()["charger_power"]["first_state_s"] is not None
        assert readiness.diagnostics()["charger_power"]["first_usable_s"] is None
        hass.states.async_set(charger.entity_id, "0", {"method": "idle"})
        hass.states.async_set(power.entity_id, "100", {"method": "live"})
        hass.states.async_set(power.entity_id, "100", {"method": "live"})
        await hass.async_block_till_done()
        result = readiness.diagnostics()
        assert set(result) == {"site_power", "charger_power"}
        for family in result.values():
            assert family["entities"] == family["usable_entities"] == 1
            assert family["first_state_s"] <= family["first_usable_s"]
            assert family["first_usable_s"] <= family["first_live_publication_s"]
        assert power.entity_id not in repr(result)
        assert charger.entity_id not in repr(result)
        readiness.finish_warmup()
        assert readiness._stop_registry is None
        assert readiness._stop_timer is None
    finally:
        readiness.stop()


async def test_readiness_timeout_stops_waiting_for_an_unavailable_sensor(
    hass, config_entry
):
    registry = er.async_get(hass)
    battery = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        "battery-charge",
        config_entry=config_entry,
        translation_key="battery_overall_charge",
    )
    readiness = StartupReadiness(
        hass, config_entry.entry_id, monotonic(), lambda *_args: (True, True)
    )
    readiness.start()
    hass.states.async_set(battery.entity_id, STATE_UNKNOWN)
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=5))
    await hass.async_block_till_done()
    readiness.finish_core_discovery(("late-charger",))
    hass.states.async_set(battery.entity_id, STATE_UNAVAILABLE)
    hass.states.async_set(battery.entity_id, "50")
    await hass.async_block_till_done()
    result = readiness.diagnostics()["battery_charge"]
    assert result["first_state_s"] is not None
    assert result["first_usable_s"] is result["first_live_publication_s"] is None


async def test_readiness_waits_for_each_chargers_unchanged_live_write(
    hass, config_entry
):
    registry = er.async_get(hass)
    restored, live = [
        registry.async_get_or_create(
            "sensor",
            DOMAIN,
            serial,
            config_entry=config_entry,
            translation_key="status",
        )
        for serial in ("restored-charger", "live-charger")
    ]
    live_entities = set()
    readiness = StartupReadiness(
        hass,
        config_entry.entry_id,
        monotonic(),
        lambda _family, unique_id, _state: (True, unique_id in live_entities),
    )
    readiness.start()
    try:
        hass.states.async_set(restored.entity_id, "Available")
        await hass.async_block_till_done()
        readiness.finish_warmup()
        assert readiness._stop_registry is not None
        live_entities.add(live.unique_id)
        hass.states.async_set(live.entity_id, "Available")
        await hass.async_block_till_done()
        first = readiness.diagnostics()["charger_status"]
        assert first["entities"] == first["usable_entities"] == 2
        assert first["live_entities"] == 1
        assert readiness._stop_registry is not None
        live_entities.add(restored.unique_id)
        hass.states.async_set(restored.entity_id, "Available")
        await hass.async_block_till_done()
        final = readiness.diagnostics()["charger_status"]
        assert final["live_entities"] == 2
        assert final["first_live_publication_s"] == first["first_live_publication_s"]
        assert final["last_live_publication_s"] >= final["first_live_publication_s"]
        assert restored.unique_id not in repr(final)
        assert not readiness._listeners
        assert readiness._stop_registry is None
    finally:
        readiness.stop()


async def test_readiness_tracks_a_rename_and_ignores_disabled_and_removed_entities(
    hass, config_entry
):
    registry = er.async_get(hass)
    renamed = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        "charger-status",
        config_entry=config_entry,
        translation_key="status",
    )
    disabled = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        "disabled-power",
        config_entry=config_entry,
        translation_key="power",
        disabled_by=er.RegistryEntryDisabler.USER,
    )
    other = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        "other-charger-status",
        config_entry=config_entry,
        translation_key="status",
    )
    deselected = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        "deselected-charger-status",
        config_entry=config_entry,
        translation_key="status",
    )
    readiness = StartupReadiness(
        hass, config_entry.entry_id, monotonic(), lambda *_args: (True, True)
    )
    readiness.start()
    try:
        deselected.write_unavailable_state(hass)
        new_entity_id = "sensor.renamed_charger_status"
        registry.async_update_entity(renamed.entity_id, new_entity_id=new_entity_id)
        registry.async_remove(disabled.entity_id)
        registry.async_update_entity(other.entity_id, name="Other charger")
        await hass.async_block_till_done()
        hass.states.async_set(new_entity_id, "Normal")
        hass.states.async_set(other.entity_id, "Normal")
        await hass.async_block_till_done()
        registry.async_update_entity(other.entity_id, name="Other renamed charger")
        await hass.async_block_till_done()
        diagnostics = readiness.diagnostics()
        assert set(diagnostics) == {"charger_status"}
        assert diagnostics["charger_status"]["entities"] == 2
        assert diagnostics["charger_status"]["usable_entities"] == 2
    finally:
        readiness.stop()
