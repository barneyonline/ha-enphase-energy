"""Whole integration lifecycle with real platforms and cloud boundary doubles."""

import asyncio
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from http import HTTPStatus
import inspect
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock

from aiohttp import ClientResponseError, RequestInfo
import pytest
from freezegun import freeze_time
from homeassistant.config_entries import ConfigEntryState, RELOAD_AFTER_UPDATE_DELAY
from homeassistant.components.energy import data as ha_energy
from homeassistant.const import (
    EVENT_HOMEASSISTANT_FINAL_WRITE,
    EVENT_STATE_CHANGED,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import Event, callback
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import (
    async_create_clientsession,
    async_get_clientsession,
)
from homeassistant.setup import async_setup_component
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed
from yarl import URL

from custom_components.enphase_ev import _async_release_runtime
from custom_components.enphase_ev.api import EnphaseEVClient
from custom_components.enphase_ev.api_client import common as api_common, evse_surface
from custom_components.enphase_ev.api_models import (
    LiveChargerPower,
    LivePowerSample,
    LiveStatusFrame,
    LiveStatusPowerMatch,
)
from custom_components.enphase_ev.const import (
    CONF_EAUTH,
    CONF_HEMS_AUTH_FAILURE_COUNT,
    CONF_INCLUDE_INVERTERS,
    CONF_SELECTED_TYPE_KEYS,
    CONF_SERIALS,
    CONF_SITE_ONLY,
    DIRECTIONAL_BATTERY_ENERGY_FIELDS,
    DOMAIN,
    EVSE_SUMMARY_READ_FIELDS,
    ISSUE_BATTERY_PROFILE_PENDING,
    OPT_DIRECTIONAL_BATTERY_ENERGY_ENABLED,
    OPT_DIRECTIONAL_BATTERY_POWER_ENABLED,
    OPT_MICROINVERTER_LIFETIME_ENERGY_ENABLED,
    OPT_MQTT_READINGS_ENABLED,
    OPT_USE_15_MINUTE_POWER_AVERAGE,
    OPT_WEATHER_ENABLED,
)
from custom_components.enphase_ev.diagnostics import async_get_config_entry_diagnostics
from custom_components.enphase_ev.directional_battery_energy import (
    directional_battery_store,
)
from custom_components.enphase_ev.directional_battery_power import (
    DIRECTIONAL_BATTERY_POWER_FIELDS,
)
from custom_components.enphase_ev.live_status import LIVE_STATUS_FIELDS
from custom_components.enphase_ev.serial_entity_metadata import site_sensor_unique_id
from .random_ids import RANDOM_SERIAL


@pytest.fixture
def freezer():
    # aiohttp needs a real localtime result with a timezone offset for access logs.
    with freeze_time(
        "2026-09-05 01:00:00", real_asyncio=True, ignore=["aiohttp.web_log"]
    ) as clock:
        yield clock


@pytest.fixture
def platform_cloud(monkeypatch, load_fixture, freezer):
    """Only replace cloud calls; retain coordinators, sessions and HA platforms."""
    monkeypatch.setattr(
        "custom_components.enphase_ev.async_create_clientsession",
        async_create_clientsession,
    )
    monkeypatch.setattr(
        "custom_components.enphase_ev.coordinator.async_get_clientsession",
        async_get_clientsession,
    )
    monkeypatch.setattr(
        "custom_components.enphase_ev.firmware_catalog.FirmwareCatalogManager.async_get_catalog",
        AsyncMock(return_value=None),
    )
    responses = {
        "site_bootstrap": {
            "app": {
                "timezone": "Australia/Melbourne",
                "user": {
                    "id": 1,
                    "isAdmin": False,
                    "isInstaller": True,
                    "isHost": False,
                    "hasConsumptionDataAccess": True,
                },
                "owner": {"id": 1},
            }
        },
        "system_dashboard_summary": {"country_code": "AU", "currency_unit": "AUD"},
        "status": load_fixture("status_idle.json"),
        "summary_v2": [],
        "site_tariff_bundle": ({}, {}),
        "charger_auth_settings": [],
        "pv_system_today": {"update_pending": False},
        "devices_inventory": {
            "result": [
                {
                    "type": "envoy",
                    "devices": [{"serial_number": "GW-TEST", "name": "IQ Gateway"}],
                }
            ]
        },
        "inverters_inventory": {"inverters": [], "total": 0},
        "array_builder_inventory": {"arrays": [], "inventory_details": []},
        "array_panel_ratings": {},
        "system_dashboard_envoy_inverters": {"inverters": []},
        "inverter_status": {},
        "charge_mode": "MANUAL_CHARGING",
        "evse_timeseries_lifetime_energy": {},
        "evse_timeseries_daily_energy": {},
        "site_livestream_payload": {},
        "battery_site_settings": {"data": {"hasEncharge": False, "hasEnpower": False}},
        "battery_backup_history": {"data": []},
        "battery_settings_details": {"data": {"systemTask": False}},
        "battery_schedules": {"cfg": {"details": []}},
        "battery_status": {"data": {}},
        "storm_guard_profile": {"data": {}},
        "storm_guard_alert": {"criticalAlertActive": False, "stormAlerts": []},
        "off_grid_due_to_grid_outage": {},
        "green_charging_settings": [],
        "charger_config": [],
        "evse_feature_flags": {},
        "evse_fw_details": [],
        "homeowner_events_page": {"events": []},
        "system_dashboard_events": {"events": []},
        "system_dashboard_standing_alarms": {"alarms": []},
        "phase_map_multiple_envoy": {},
        "hems_consumption_lifetime": {},
        "dry_contacts_settings": {},
        "session_history": {"data": []},
        "session_history_filter_criteria": {},
        "weather": {"code": "sunny", "temperature": {"value": 20, "display": "20°C"}},
        "latest_power": {"value": 1250, "units": "W", "precision": 0},
        "lifetime_energy": {
            "production": [1000],
            "consumption": [2000],
            "interval": 15,
            "last_report_date": dt_util.utcnow().timestamp(),
        },
        "get_schedules": {"data": [], "meta": {"serverTimeStamp": 1}},
    }
    calls = {}
    unexpected = []
    for name, method in inspect.getmembers(
        EnphaseEVClient, inspect.iscoroutinefunction
    ):
        if name.startswith("_") or name == "async_close":
            continue

        async def response(*_args, _name=name, **_kwargs):
            if _name not in responses:
                unexpected.append(_name)
                raise AssertionError(f"Unexpected cloud call: {_name}")
            return deepcopy(responses[_name])

        calls[name] = AsyncMock(side_effect=response)
        monkeypatch.setattr(EnphaseEVClient, name, calls[name])
    return responses, calls, unexpected


async def _finish_startup(hass, entry):
    await hass.async_block_till_done()
    warmup = entry.runtime_data.coordinator._warmup_task
    assert warmup is not None
    await asyncio.wait_for(asyncio.shield(warmup), 5)
    await hass.async_block_till_done()


def _hold_cloud_response(read):
    request_started = asyncio.Event()
    release_response = asyncio.Event()
    respond = read.side_effect

    async def hold(*args, **kwargs):
        request_started.set()
        await release_response.wait()
        return await respond(*args, **kwargs)

    read.side_effect = hold
    return request_started, release_response


def _directional_power_entity_ids(registry, site_id):
    return [
        registry.async_get_entity_id(
            "sensor", DOMAIN, site_sensor_unique_id(site_id, key)
        )
        for key in DIRECTIONAL_BATTERY_POWER_FIELDS
    ]


def _stage_directional_grid_report(freezer, lifetime, grid_wh, *, minutes=5):
    freezer.tick(timedelta(minutes=minutes))
    lifetime.update(
        last_report_date=dt_util.utcnow().timestamp(),
        grid_battery=[grid_wh],
        charge=[grid_wh + 300],
    )


async def _publish_directional_report(hass, config_entry):
    coordinator = config_entry.runtime_data.coordinator
    await coordinator.energy._async_refresh_site_energy(force=True)
    coordinator.async_set_updated_data(dict(coordinator.data))
    await hass.async_block_till_done()
    return coordinator


def _configure_directional_battery_site(hass, config_entry, responses):
    responses["devices_inventory"]["result"].append(
        {"type": "encharge", "devices": [{"serial_number": "BAT-TEST"}]}
    )
    responses["battery_site_settings"] = {
        "data": {"hasEncharge": True, "timezone": "Australia/Melbourne"}
    }
    responses["battery_status"] = {
        "storages": [{"serial_number": "BAT-TEST", "current_charge": 70}]
    }
    responses["battery_backup_history"] = {"histories": []}
    responses["site_livestream_payload"] = {
        "meters": {"gridRelay": "OPER_RELAY_CLOSED"}
    }
    responses["lifetime_energy"].pop("interval")
    responses["lifetime_energy"].update(
        start_date="2026-09-05",
        charge=[12300],
        discharge=[500],
        grid_battery=[12000],
        solar_battery=[300],
        battery_home=[500],
        battery_grid=[0],
    )
    hass.config_entries.async_update_entry(
        config_entry,
        data={
            **config_entry.data,
            CONF_INCLUDE_INVERTERS: False,
            CONF_SERIALS: [],
            CONF_SITE_ONLY: True,
            CONF_SELECTED_TYPE_KEYS: ["envoy", "encharge"],
        },
    )


async def test_gateway_connectivity_publishes_pending_site_update(
    hass, config_entry, platform_cloud
):
    responses, calls, unexpected = platform_cloud
    responses["pv_system_today"] = {"update_pending": True}
    hass.config_entries.async_update_entry(
        config_entry,
        data={
            **config_entry.data,
            CONF_INCLUDE_INVERTERS: False,
            CONF_SERIALS: [],
            CONF_SITE_ONLY: True,
            CONF_SELECTED_TYPE_KEYS: ["envoy"],
        },
    )
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await _finish_startup(hass, config_entry)
    coord = config_entry.runtime_data.coordinator
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor",
        DOMAIN,
        site_sensor_unique_id(coord.site_id, "gateway_connectivity_status"),
    )
    assert entity_id
    calls["pv_system_today"].assert_awaited_once()
    assert hass.states.get(entity_id).attributes["data_update_pending"] is True
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    assert unexpected == []


async def test_active_live_status_trial_reloads_to_polling(
    hass, config_entry, platform_cloud
):
    responses, calls, unexpected = platform_cloud
    _configure_directional_battery_site(hass, config_entry, responses)
    responses["battery_status"]["current_charge"] = 70
    available_receivers = asyncio.Queue()

    async def capture(_serial, receive, _stream_ended):
        available_receivers.put_nowait(receive)
        await asyncio.Event().wait()

    calls["capture_live_status"].side_effect = capture
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await _finish_startup(hass, config_entry)
    old_runtime = config_entry.runtime_data
    registry = er.async_get(hass)
    entity_ids = [
        registry.async_get_entity_id(
            "sensor", DOMAIN, f"{DOMAIN}_site_{old_runtime.coordinator.site_id}_{key}"
        )
        for key in LIVE_STATUS_FIELDS
    ]
    assert all(entity_ids)
    grid = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{DOMAIN}_site_{old_runtime.coordinator.site_id}_grid_mode"
    )
    assert grid

    async def action(mode):
        return await hass.services.async_call(
            DOMAIN,
            "live_status_trial",
            {
                "config_entry_id": config_entry.entry_id,
                "mode": mode,
                "confirm_display": True,
            },
            blocking=True,
            return_response=True,
        )

    try:
        frame = LiveStatusFrame(
            1000, 1400, 500, -100, 75, dt_util.utcnow(), "OPER_RELAY_OPEN"
        )
        assert (await action("capture"))["status"] == "capturing"
        receive = await asyncio.wait_for(available_receivers.get(), 5)
        receive(frame)
        await action("stop")
        assert (await action("display"))["status"] == "displaying"
        old_receive = await asyncio.wait_for(available_receivers.get(), 5)
        old_receive(frame)
        assert all(
            hass.states.get(entity_id).attributes["source"] == "live_status"
            for entity_id in entity_ids
        )
        grid_state = hass.states.get(grid)
        assert grid_state.state == "on_grid"
        assert grid_state.attributes["source"] == "livestream_grid_relay"

        assert await hass.config_entries.async_reload(config_entry.entry_id)
        await _finish_startup(hass, config_entry)
        assert config_entry.runtime_data is not old_runtime
        assert old_runtime.live_status.snapshot is None
        assert old_runtime.live_status._task.done()
        assert (await action("status"))["status"] == "idle"
        old_receive(frame)
        await hass.async_block_till_done()
        assert all(
            "source" not in hass.states.get(entity_id).attributes
            for entity_id in entity_ids
        )
        assert unexpected == []
    finally:
        assert await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.parametrize("mqtt_enabled", [False, True])
async def test_live_power_switch_and_optional_mqtt_source(
    hass, config_entry, platform_cloud, monkeypatch, mqtt_enabled
):
    responses, calls, unexpected = platform_cloud
    _configure_directional_battery_site(hass, config_entry, responses)
    responses["battery_status"]["current_charge"] = 70
    if mqtt_enabled:
        responses["battery_site_settings"]["data"]["countryCode"] = "AU"
        responses["status"]["evChargerData"][0].update(
            charging=True, connectorStatusType="CHARGING"
        )
        hass.config_entries.async_update_entry(
            config_entry,
            data={
                **config_entry.data,
                CONF_SERIALS: [RANDOM_SERIAL],
                CONF_SITE_ONLY: False,
                CONF_SELECTED_TYPE_KEYS: ["envoy", "encharge", "iqevse"],
            },
            options={**config_entry.options, OPT_MQTT_READINGS_ENABLED: True},
        )
    pending = asyncio.Queue()
    stream_done = asyncio.Event()
    sample = LiveStatusFrame(
        700,
        1300,
        500,
        100,
        71,
        dt_util.utcnow(),
        "OPER_RELAY_OPEN",
        LiveStatusPowerMatch(True, 2, 12),
    )
    read_sample = AsyncMock(return_value=sample)
    monkeypatch.setattr(EnphaseEVClient, "read_live_power_sample", read_sample)
    scheduled_charger = LiveChargerPower(RANDOM_SERIAL, 7080.29, dt_util.utcnow())
    read_chargers = AsyncMock(
        return_value=LivePowerSample(sample, (scheduled_charger,))
    )
    monkeypatch.setattr(EnphaseEVClient, "read_live_power_with_chargers", read_chargers)

    async def stream(_self, _serial, receive, ended, set_deadline, **kwargs):
        set_deadline(asyncio.get_running_loop().time() + 90)
        pending.put_nowait((receive, ended, kwargs))
        await stream_done.wait()

    monkeypatch.setattr(EnphaseEVClient, "stream_live_power", stream)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    try:
        await _finish_startup(hass, config_entry)
        runtime = config_entry.runtime_data
        registry = er.async_get(hass)
        switch = registry.async_get_entity_id(
            "switch", DOMAIN, f"{DOMAIN}_site_{runtime.coordinator.site_id}_live_power"
        )
        assert switch
        if mqtt_enabled:
            await asyncio.wait_for(runtime.live_status._sample_task, 5)
            read_sample.assert_not_awaited()
            read_chargers.assert_awaited_once_with(
                runtime.coordinator.inventory_view.primary_gateway_serial(),
                (RANDOM_SERIAL,),
                meter_requests=frozenset({RANDOM_SERIAL}),
                publish=ANY,
            )
            interval = runtime.coordinator.update_interval.total_seconds()
            timer = runtime.live_status._sample_timer
            assert timer.when() - asyncio.get_running_loop().time() == pytest.approx(
                interval, abs=5
            )
            faster_interval = interval / 2
            runtime.coordinator._apply_refresh_polling_interval(
                {"target": faster_interval}
            )
            assert timer.cancelled()
            assert runtime.live_status._sample_timer.when() == pytest.approx(
                timer.when() - faster_interval
            )
        else:
            read_sample.assert_not_awaited()
            read_chargers.assert_not_awaited()
        initial = hass.states.get(switch)
        grid = registry.async_get_entity_id(
            "sensor", DOMAIN, f"{DOMAIN}_site_{runtime.coordinator.site_id}_grid_mode"
        )
        assert grid
        grid_state = hass.states.get(grid)
        grid_runtime = runtime.coordinator.battery_runtime
        relay_health = runtime.coordinator._endpoint_family_state("grid_mode_status")
        relay_fetch = calls["site_livestream_payload"]
        if mqtt_enabled:
            assert grid_state.state == "off_grid"
            assert grid_state.attributes["source"] == "mqtt_sample"
            assert grid_state.attributes["live_status_received_at_utc"] == (
                sample.received_at.isoformat()
            )
            runtime.coordinator._grid_mode_status_cache_until = 0
            relay_health.next_retry_mono = 0
            relay_fetch.reset_mock()
            assert not grid_runtime.grid_mode_status_refresh_due()
            await grid_runtime.async_refresh_grid_mode_status()
            calls["site_livestream_payload"].assert_not_awaited()
        else:
            assert grid_state.state == "on_grid"
            assert grid_state.attributes["source"] == "livestream_grid_relay"
        readings = initial.attributes["power_entities"]
        assert set(readings) == set(LIVE_STATUS_FIELDS.values())
        context = initial.attributes["context_entities"]
        profile = registry.async_get_entity_id(
            "sensor",
            DOMAIN,
            f"{DOMAIN}_site_{runtime.coordinator.site_id}_system_profile_status",
        )
        assert profile
        assert context["system_profile"] == profile
        profile_select = registry.async_get_entity_id(
            "select",
            DOMAIN,
            f"{DOMAIN}_site_{runtime.coordinator.site_id}_system_profile",
        )
        assert profile_select
        assert context["system_profile_select"] == profile_select
        assert context["grid_mode"] == grid
        if mqtt_enabled:
            plug = registry.async_get_entity_id(
                "binary_sensor", DOMAIN, f"{DOMAIN}_{RANDOM_SERIAL}_plugged"
            )
            assert plug
            assert context["charger_plugs"] == [plug]
            assert hass.states.get(plug).state == "on"
            power = registry.async_get_entity_id(
                "sensor", DOMAIN, f"{DOMAIN}_{RANDOM_SERIAL}_power"
            )
            assert context["charger_power"] == [power]
            charger_state = hass.states.get(power)
            assert float(charger_state.state) == scheduled_charger.watts
            assert charger_state.attributes["source"] == "mqtt_sample"
        else:
            assert context["charger_plugs"] == []
            assert context["charger_power"] == []
        assert initial.state == "off"
        fallback = "mqtt_sample" if mqtt_enabled else "polling"
        assert initial.attributes["source"] == fallback
        assert hass.states.get(readings["battery_charge_pct"]).state == (
            "71" if mqtt_enabled else "70"
        )
        assert hass.states.get(readings["battery_charge_pct"]).attributes.get(
            "power_match"
        ) == (sample.power_match.as_dict() if mqtt_enabled else None)
        await hass.services.async_call(
            "switch", "turn_off", {"entity_id": switch}, blocking=True
        )
        assert hass.states.get(switch).attributes["source"] == fallback

        serial = runtime.coordinator.inventory_view.primary_gateway_serial()

        async def diagnostic(_serial, _receive, _ended):
            await asyncio.Event().wait()

        runtime.live_status.start(hass, diagnostic, serial, display=False)
        with pytest.raises(ServiceValidationError) as failure:
            await hass.services.async_call(
                "switch", "turn_on", {"entity_id": switch}, blocking=True
            )
        assert failure.value.translation_key == "live_status_site_unavailable"
        await runtime.live_status.async_stop()

        await hass.services.async_call(
            "switch", "turn_on", {"entity_id": switch}, blocking=True
        )
        receive, ended, charger_options = await asyncio.wait_for(pending.get(), 5)
        assert hass.states.get(switch).state == "on"
        assert hass.states.get(switch).attributes["session_ends_at"]
        frame = LiveStatusFrame(
            1100,
            1500,
            500,
            -100,
            76,
            dt_util.utcnow(),
            "OPER_RELAY_CLOSED" if mqtt_enabled else "OPER_RELAY_OPEN",
            LiveStatusPowerMatch(False, 0, 12),
        )
        receive(frame)
        if mqtt_enabled:
            live_charger = LiveChargerPower(RANDOM_SERIAL, 7074.55, dt_util.utcnow())
            assert charger_options["charger_serials"] == (RANDOM_SERIAL,)
            assert charger_options["meter_requests"] == frozenset({RANDOM_SERIAL})
            charger_options["receive_charger"](live_charger)
            charger_state = hass.states.get(power)
            assert float(charger_state.state) == live_charger.watts
            assert charger_state.attributes["source"] == "live_status"
            assert (
                charger_state.attributes["sampled_at_utc"]
                == live_charger.received_at.isoformat()
            )
        else:
            assert charger_options == {}
        runtime.coordinator._grid_mode_status_cache_until = 0
        relay_health.next_retry_mono = 0
        relay_fetch.reset_mock()
        assert not grid_runtime.grid_mode_status_refresh_due()
        await grid_runtime.async_refresh_grid_mode_status()
        relay_fetch.assert_not_awaited()
        assert hass.states.get(switch).attributes["source"] == "live_status"
        assert {
            hass.states.get(entity_id).attributes["live_status_received_at_utc"]
            for entity_id in readings.values()
        } == {frame.received_at.isoformat()}
        assert (
            hass.states.get(readings["battery_charge_pct"]).attributes["power_match"]
            == frame.power_match.as_dict()
        )
        grid_state = hass.states.get(grid)
        assert grid_state.state == ("on_grid" if mqtt_enabled else "off_grid")
        assert grid_state.attributes["source"] == "live_status"
        assert grid_state.attributes["live_status_received_at_utc"] == (
            frame.received_at.isoformat()
        )
        if mqtt_enabled:
            await hass.services.async_call(
                "switch", "turn_off", {"entity_id": switch}, blocking=True
            )
            assert hass.states.get(grid).state == "off_grid"
            charger_state = hass.states.get(power)
            assert float(charger_state.state) == scheduled_charger.watts
            assert charger_state.attributes["source"] == "mqtt_sample"

            control = runtime.coordinator.control_updates
            command = control.begin(
                "grid_mode", None, {"mode": "on_grid"}, {"mode": "off_grid"}
            )
            control.finish(("grid_mode", None), command)
            assert grid_runtime.grid_mode_status_refresh_due()
            await grid_runtime.async_refresh_grid_mode_status()
            calls["site_livestream_payload"].assert_awaited_once()
            assert command.status == "confirmed"
            assert hass.states.get(grid).state == "on_grid"
            assert hass.states.get(grid).attributes["source"] == (
                "livestream_grid_relay"
            )
            runtime.coordinator._grid_mode_status_cache_until = 0
            relay_health.next_retry_mono = 0
            calls["site_livestream_payload"].reset_mock()
            assert grid_runtime.grid_mode_status_refresh_due()
            await grid_runtime.async_refresh_grid_mode_status()
            calls["site_livestream_payload"].assert_awaited_once()
        else:
            ended()
            stream_done.set()
            await runtime.live_status._task
            grid_state = hass.states.get(grid)
            assert grid_state.state == "on_grid"
            assert grid_state.attributes["source"] == "livestream_grid_relay"
        assert hass.states.get(switch).state == "off"
        assert hass.states.get(switch).attributes["source"] == fallback
        assert hass.states.get(readings["battery_charge_pct"]).state == (
            "71" if mqtt_enabled else "70"
        )
        assert hass.states.get(readings["battery_charge_pct"]).attributes.get(
            "power_match"
        ) == (sample.power_match.as_dict() if mqtt_enabled else None)
        registry.async_update_entity(
            profile_select, new_entity_id="select.renamed_live_power_profile"
        )
        await hass.async_block_till_done()
        assert (
            hass.states.get(switch).attributes["context_entities"][
                "system_profile_select"
            ]
            == "select.renamed_live_power_profile"
        )
        registry.async_update_entity(
            profile, new_entity_id="sensor.renamed_live_power_profile"
        )
        registry.async_update_entity(
            readings["home_w"], new_entity_id="sensor.renamed_live_power_home"
        )
        if mqtt_enabled:
            registry.async_update_entity(
                power, new_entity_id="sensor.renamed_charger_power"
            )
        await hass.async_block_till_done()
        assert hass.states.get(switch).attributes["power_entities"]["home_w"] == (
            "sensor.renamed_live_power_home"
        )
        assert hass.states.get(switch).attributes["context_entities"][
            "system_profile"
        ] == ("sensor.renamed_live_power_profile")
        if mqtt_enabled:
            assert hass.states.get(switch).attributes["context_entities"][
                "charger_power"
            ] == ["sensor.renamed_charger_power"]

        monkeypatch.setattr(
            runtime.coordinator.inventory_view, "primary_gateway_serial", lambda: None
        )
        runtime.coordinator.async_update_listeners()
        assert runtime.live_status.source == "polling"
        assert not runtime.start_live_power(hass)
        assert hass.states.get(readings["battery_charge_pct"]).state == "70"
        assert unexpected == []
    finally:
        assert await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.session_history_real
@pytest.mark.parametrize("original_export_wh", [2, 5200])
async def test_directional_battery_energy_holds_correction_across_reload(
    hass, config_entry, platform_cloud, freezer, original_export_wh
):
    responses, _, _ = platform_cloud
    _configure_directional_battery_site(hass, config_entry, responses)
    lifetime = responses["lifetime_energy"]
    lifetime.update(
        battery_grid=[original_export_wh], discharge=[500 + original_export_wh]
    )
    original_export_kwh = str(original_export_wh / 1000)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await _finish_startup(hass, config_entry)
    coord = config_entry.runtime_data.coordinator
    registry = er.async_get(hass)
    ids = {
        field: registry.async_get_entity_id(
            "sensor", DOMAIN, f"{DOMAIN}_site_{coord.site_id}_{key}"
        )
        for key, field in DIRECTIONAL_BATTERY_ENERGY_FIELDS.items()
    }

    def published_totals():
        return {
            field: hass.states.get(entity_id).state for field, entity_id in ids.items()
        }

    assert published_totals() == {
        "grid_battery": "12.0",
        "solar_battery": "0.3",
        "battery_home": "0.5",
        "battery_grid": original_export_kwh,
    }

    freezer.move_to("2026-09-05 14:00:00")
    lifetime.update(
        last_report_date=dt_util.utcnow().timestamp(),
        charge=[12300, 400],
        discharge=[500, 100],
        grid_battery=[12000, 300],
        solar_battery=[300, 100],
        battery_home=[500, 100],
        battery_grid=[0, 0],
    )
    await coord.energy._async_refresh_site_energy(force=True)
    coord.async_set_updated_data(dict(coord.data))
    await hass.async_block_till_done()
    expected = {
        "grid_battery": "12.3",
        "solar_battery": "0.4",
        "battery_home": str(max(500, 600 - original_export_wh) / 1000),
        "battery_grid": original_export_kwh,
    }
    assert published_totals() == expected
    history = await directional_battery_store(hass, coord.site_id).async_load()
    assert history["totals"]["battery_grid"] == original_export_wh
    assert history["raw_totals"]["battery_grid"] == 0

    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await _finish_startup(hass, config_entry)
    coord = config_entry.runtime_data.coordinator
    assert published_totals() == expected

    for export_wh in (
        original_export_wh - 1,
        original_export_wh,
        original_export_wh + 1,
    ):
        freezer.tick(timedelta(minutes=5))
        lifetime.update(
            last_report_date=dt_util.utcnow().timestamp(),
            battery_grid=[0, export_wh],
            discharge=[500, 100 + export_wh],
        )
        await coord.energy._async_refresh_site_energy(force=True)
        coord.async_set_updated_data(dict(coord.data))
        await hass.async_block_till_done()
        published_kwh = str(max(original_export_wh, export_wh) / 1000)
        published_home = str((600 - max(0, original_export_wh - export_wh)) / 1000)
        assert published_totals() == {
            **expected,
            "battery_grid": published_kwh,
            "battery_home": published_home,
        }
    assert await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.session_history_real
async def test_directional_battery_energy_publishes_before_site_followups(
    hass, config_entry, platform_cloud, freezer, monkeypatch
):
    responses, _, _ = platform_cloud
    _configure_directional_battery_site(hass, config_entry, responses)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await _finish_startup(hass, config_entry)
    coord = config_entry.runtime_data.coordinator
    direction = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{DOMAIN}_site_{coord.site_id}_battery_energy_from_grid"
    )
    assert hass.states.get(direction).state == "12.0"

    followup, release_followup = asyncio.Event(), asyncio.Event()

    async def pause_followup(*args, **kwargs):
        followup.set()
        await release_followup.wait()

    monkeypatch.setattr(
        "custom_components.enphase_ev.coordinator.build_site_only_followup_plan",
        lambda *args, **kwargs: SimpleNamespace(stages=(object(),)),
    )
    monkeypatch.setattr(coord.refresh_runner, "async_run_refresh_plan", pause_followup)
    freezer.tick(timedelta(minutes=10))
    responses["lifetime_energy"].update(
        last_report_date=dt_util.utcnow().timestamp(),
        grid_battery=[12100],
        charge=[12400],
    )
    refresh = asyncio.create_task(coord.async_refresh())
    try:
        await asyncio.wait_for(followup.wait(), 3)
        assert hass.states.get(direction).state == "12.1"
    finally:
        release_followup.set()
        await refresh
        assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_directional_battery_ignores_stale_shutdown_restore(hass):
    store = directional_battery_store(hass, "directional-restore-test")
    store.retain_baseline({"totals": {"battery_grid": 100}})
    current = {"totals": {"battery_grid": 101}}
    await store.async_save(current)
    await store._async_restore_before_shutdown(Event(EVENT_HOMEASSISTANT_FINAL_WRITE))
    assert await store.async_load() == current


async def test_directional_battery_serializes_shutdown_restore_and_new_save(
    hass, monkeypatch
):
    site = "directional-restore-concurrency-test"
    old_store = directional_battery_store(hass, site)
    replacement = directional_battery_store(hass, site)
    baseline = {"totals": {"battery_grid": 100}}
    current = {"totals": {"battery_grid": 101}}
    old_store.retain_baseline(baseline)
    restore_started, resume_restore = asyncio.Event(), asyncio.Event()
    write_data = old_store._async_write_data

    async def pause_restore(data):
        restore_started.set()
        await resume_restore.wait()
        await write_data(data)

    monkeypatch.setattr(old_store, "_async_write_data", pause_restore)
    restore = asyncio.create_task(
        old_store._async_restore_before_shutdown(Event(EVENT_HOMEASSISTANT_FINAL_WRITE))
    )
    await asyncio.wait_for(restore_started.wait(), 1)
    save = asyncio.create_task(replacement.async_save(current))
    try:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(save), 0.1)
    finally:
        resume_restore.set()
        await asyncio.gather(restore, save)
    assert await replacement.async_load() == current


@pytest.mark.session_history_real
async def test_directional_battery_discards_write_when_battery_support_disappears(
    hass, config_entry, platform_cloud, freezer, monkeypatch
):
    responses, calls, _ = platform_cloud
    _configure_directional_battery_site(hass, config_entry, responses)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await _finish_startup(hass, config_entry)
    coord = config_entry.runtime_data.coordinator
    store = directional_battery_store(hass, coord.site_id)
    before = await store.async_load()
    direction = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{DOMAIN}_site_{coord.site_id}_battery_energy_from_grid"
    )
    write_data = Store._async_write_data

    async def remove_battery_during_write(target, data):
        if target.key == store.key and data["data"]["totals"]["grid_battery"] == 12100:
            # Change the capability while storage is in flight without also
            # starting unrelated platform discovery and its freshness timers.
            coord._battery_has_encharge = False
            responses["battery_site_settings"]["data"]["hasEncharge"] = False
        await write_data(target, data)

    monkeypatch.setattr(Store, "_async_write_data", remove_battery_during_write)
    monkeypatch.setattr(
        coord.battery_runtime, "async_refresh_battery_site_settings", AsyncMock()
    )

    async def refresh(grid_wh, *, seconds=300, force=True):
        freezer.tick(timedelta(seconds=seconds))
        responses["lifetime_energy"].update(
            last_report_date=dt_util.utcnow().timestamp(),
            grid_battery=[grid_wh],
            charge=[grid_wh + 300],
        )
        await coord.energy._async_refresh_site_energy(force=force)

    try:
        await refresh(12100)
        await hass.async_block_till_done()
        assert coord.battery_has_encharge is False
        assert await store.async_load() == before
        attempts = calls["lifetime_energy"].await_count
        assert not coord.energy.site_energy_refresh_due()
        await refresh(12075, seconds=1, force=False)
        assert calls["lifetime_energy"].await_count == attempts
        coord._battery_has_encharge = True
        responses["battery_site_settings"]["data"]["hasEncharge"] = True
        await hass.async_block_till_done()
        assert coord.energy.site_energy_refresh_due()
        await refresh(12050, seconds=1, force=False)
        assert calls["lifetime_energy"].await_count == attempts + 1
        await hass.async_block_till_done()
        assert hass.states.get(direction).state == "12.05"
    finally:
        assert await hass.config_entries.async_unload(config_entry.entry_id)
        await hass.async_block_till_done()


@pytest.mark.session_history_real
@pytest.mark.parametrize("failed_platform", ["calendar", "sensor"])
async def test_directional_battery_tracks_sensors_after_partial_unload_failure(
    hass,
    config_entry,
    platform_cloud,
    freezer,
    monkeypatch,
    assert_expected_config_entry_unload_error,
    failed_platform,
):
    responses, _, _ = platform_cloud
    _configure_directional_battery_site(hass, config_entry, responses)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await _finish_startup(hass, config_entry)
    coord = config_entry.runtime_data.coordinator
    store = directional_battery_store(hass, coord.site_id)
    before = await store.async_load()
    forward_unload = hass.config_entries.async_forward_entry_unload

    async def fail_platform(entry, platform):
        if platform == failed_platform:
            return False
        return await forward_unload(entry, platform)

    monkeypatch.setattr(
        hass.config_entries, "async_forward_entry_unload", fail_platform
    )
    try:
        assert not await hass.config_entries.async_unload(config_entry.entry_id)
        assert config_entry.state is ConfigEntryState.FAILED_UNLOAD
        assert_expected_config_entry_unload_error(
            config_entry.title, "unload_platforms_failed"
        )
        assert coord.runtime_active
        freezer.tick(timedelta(minutes=5))
        responses["lifetime_energy"].update(
            last_report_date=dt_util.utcnow().timestamp(),
            grid_battery=[12100],
            charge=[12400],
        )
        await coord.energy._async_refresh_site_energy(force=True)
        if failed_platform == "sensor":
            direction = er.async_get(hass).async_get_entity_id(
                "sensor",
                DOMAIN,
                f"{DOMAIN}_site_{coord.site_id}_battery_energy_from_grid",
            )
            assert float(hass.states.get(direction).state) == 12.1
            assert (await store.async_load())["totals"]["grid_battery"] == 12100
        else:
            assert (
                coord.energy.site_energy["battery_energy_from_grid"].value_kwh == 12.0
            )
            assert await store.async_load() == before
    finally:
        await forward_unload(config_entry, failed_platform)
        await _async_release_runtime(config_entry, config_entry.runtime_data)


@pytest.mark.session_history_real
@pytest.mark.parametrize("outcome", ["recovery", "expiry", "same_cursor_invalidation"])
async def test_directional_battery_power_publishes_revision_lifecycle(
    hass, config_entry, platform_cloud, freezer, outcome
):
    responses, calls, _unexpected = platform_cloud
    _configure_directional_battery_site(hass, config_entry, responses)
    hass.config_entries.async_update_entry(
        config_entry,
        options={OPT_DIRECTIONAL_BATTERY_POWER_ENABLED: True},
        data={
            **config_entry.data,
            CONF_SERIALS: [RANDOM_SERIAL],
            CONF_SITE_ONLY: False,
            CONF_SELECTED_TYPE_KEYS: ["envoy", "encharge", "iqevse"],
        },
    )
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await _finish_startup(hass, config_entry)
    coord = config_entry.runtime_data.coordinator
    assert coord.always_update is False

    lifetime = responses["lifetime_energy"]
    freezer.tick(timedelta(minutes=5))
    lifetime.update(
        last_report_date=dt_util.utcnow().timestamp(),
        grid_battery=[12050],
        charge=[12350],
    )
    await coord.async_refresh()
    await hass.async_block_till_done()
    registry = er.async_get(hass)
    ids = {
        key: registry.async_get_entity_id(
            "sensor", DOMAIN, f"{DOMAIN}_site_{coord.site_id}_{key}"
        )
        for key in DIRECTIONAL_BATTERY_POWER_FIELDS
    }
    assert float(hass.states.get(ids["battery_power_from_grid"]).state) == 600
    published = coord.directional_battery_power_snapshot
    assert published.interval.watts["grid_battery"] == 600
    previous_states = {
        key: hass.states.get(entity_id) for key, entity_id in ids.items()
    }

    freezer.tick(timedelta(minutes=5))
    lifetime.update(
        last_report_date=dt_util.utcnow().timestamp(),
        grid_battery=[12048],
        solar_battery=[302],
    )
    await coord.async_refresh()
    await hass.async_block_till_done()
    assert coord.directional_battery_power_snapshot == published
    assert {key: hass.states.get(entity_id) for key, entity_id in ids.items()} == (
        previous_states
    )

    if outcome == "recovery":
        freezer.tick(timedelta(minutes=5))
        lifetime.update(
            last_report_date=dt_util.utcnow().timestamp(),
            grid_battery=[12073],
            charge=[12375],
        )
        await coord.async_refresh()
        await hass.async_block_till_done()
        reading = coord.directional_battery_power_snapshot.interval
        assert reading.watts["grid_battery"] == 300
        assert reading.reported_at == dt_util.utcnow()
        assert float(hass.states.get(ids["battery_power_from_grid"]).state) == 300
        return

    if outcome == "expiry":
        freezer.tick(timedelta(minutes=25))
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done()
        assert all(
            hass.states.get(entity_id).state == STATE_UNAVAILABLE
            for entity_id in ids.values()
        )
        return

    # Force the lifetime read at the same clock. The revised direct charge
    # rounds to the same aggregate kWh.
    previous_flows = dict(coord.energy.site_energy)
    previous_reads = calls["lifetime_energy"].await_count
    coord.energy._site_energy_force_refresh = True
    lifetime["charge"] = [12350.1]
    await coord.async_refresh()
    await hass.async_block_till_done()
    assert calls["lifetime_energy"].await_count == previous_reads + 1
    assert coord.energy.site_energy == previous_flows
    assert coord.directional_battery_power_snapshot.interval is None
    assert published.interval.watts["grid_battery"] == 600
    assert all(
        hass.states.get(entity_id).state == STATE_UNAVAILABLE
        for entity_id in ids.values()
    )


async def _async_start_energy_dashboard(hass, tmp_path):
    from homeassistant.helpers.recorder import async_initialize_recorder

    async_initialize_recorder(hass)
    assert await async_setup_component(
        hass,
        "energy",
        {
            "energy": {},
            "recorder": {"db_url": f"sqlite:///{tmp_path / 'recorder.db'}"},
        },
    )
    await hass.async_block_till_done()


async def _async_add_directional_battery_to_energy_dashboard(hass, site_id):
    """Configure HA Core to calculate net battery power from the four sensors."""
    registry = er.async_get(hass)

    def entity_id(key):
        return registry.async_get_entity_id(
            "sensor", DOMAIN, site_sensor_unique_id(site_id, key)
        )

    suffixes = ("from_grid", "from_solar", "to_home", "to_grid")
    power_config = {
        f"stat_rate_{suffix}": entity_id(f"battery_power_{suffix}")
        for suffix in suffixes
    }
    sources = ha_energy.ENERGY_SOURCE_SCHEMA(
        [
            {
                "type": "battery",
                **{
                    f"stat_energy_{suffix}": entity_id(f"battery_energy_{suffix}")
                    for suffix in suffixes
                },
                "power_config": power_config,
            }
        ]
    )
    energy_manager = await ha_energy.async_get_manager(hass)
    await energy_manager.async_update({"energy_sources": sources})
    await hass.async_block_till_done()
    battery_source = energy_manager.data["energy_sources"][0]
    assert battery_source["power_config"] == power_config
    return battery_source["stat_rate"]


@pytest.mark.session_history_real
@pytest.mark.parametrize("power_enabled", [False, True])
async def test_directional_battery_power_platform_lifecycle(
    hass,
    config_entry,
    platform_cloud,
    freezer,
    power_enabled,
    tmp_path,
):
    responses, calls, unexpected = platform_cloud
    _configure_directional_battery_site(hass, config_entry, responses)
    if power_enabled:
        hass.config_entries.async_update_entry(
            config_entry, options={OPT_DIRECTIONAL_BATTERY_POWER_ENABLED: True}
        )
    dashboard_supported = power_enabled and hasattr(
        ha_energy, "BATTERY_POWER_CONFIG_SCHEMA"
    )
    if dashboard_supported:
        await _async_start_energy_dashboard(hass, tmp_path)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await _finish_startup(hass, config_entry)
    coord = config_entry.runtime_data.coordinator
    registry = er.async_get(hass)
    lifetime = responses["lifetime_energy"]

    def entity_ids(keys):
        return {
            key: registry.async_get_entity_id(
                "sensor", DOMAIN, f"{DOMAIN}_site_{coord.site_id}_{key}"
            )
            for key in keys
        }

    async def publish(minutes=5, *, force=True, report_lag=0, **updates):
        freezer.tick(timedelta(minutes=minutes))
        lifetime.update(
            last_report_date=(
                dt_util.utcnow() - timedelta(minutes=report_lag)
            ).timestamp(),
            **updates,
        )
        await coord.energy._async_refresh_site_energy(force=force)
        coord.async_set_updated_data(dict(coord.data))
        await hass.async_block_till_done()

    initial_power_ids = entity_ids(DIRECTIONAL_BATTERY_POWER_FIELDS)
    if power_enabled:
        assert all(initial_power_ids.values())
        assert {
            hass.states.get(entity_id).state for entity_id in initial_power_ids.values()
        } == {STATE_UNKNOWN}
    else:
        assert set(initial_power_ids.values()) == {None}
    energy_ids = entity_ids(DIRECTIONAL_BATTERY_ENERGY_FIELDS)
    assert all(energy_ids.values())
    net_id = entity_ids(("battery_power",))["battery_power"]
    assert net_id is not None
    lifetime_reads = calls["lifetime_energy"].await_count
    await publish(force=False)
    assert calls["lifetime_energy"].await_count == lifetime_reads + 1
    ids = entity_ids(DIRECTIONAL_BATTERY_POWER_FIELDS)
    if not power_enabled:
        assert set(ids.values()) == {None}
        assert (
            float(hass.states.get(energy_ids["battery_energy_from_grid"]).state) == 12
        )
        assert float(hass.states.get(net_id).state) == 0
        return
    assert all(ids.values())
    assert ids == initial_power_ids
    assert set(ids.values()).isdisjoint(energy_ids.values())
    device_id = registry.async_get(energy_ids["battery_energy_from_grid"]).device_id
    assert {registry.async_get(entity_id).device_id for entity_id in ids.values()} == {
        device_id
    }

    def assert_group(values=None, *, empty_state=STATE_UNAVAILABLE, cached_at=None):
        for key, value in zip(ids, values or (None,) * 4, strict=True):
            state = hass.states.get(ids[key])
            if value is None:
                assert state.state == empty_state
            else:
                assert float(state.state) == value
                assert state.attributes["device_class"] == "power"
                assert state.attributes["state_class"] == "measurement"
                assert state.attributes["unit_of_measurement"] == "W"
                assert state.attributes["sampled_at_utc"] == (
                    cached_at or dt_util.utcnow().isoformat()
                )
                assert state.attributes["using_cached"] is (cached_at is not None)

    assert_group((0, 0, 0, 0))
    await publish(
        grid_battery=[12050],
        solar_battery=[310],
        battery_home=[519],
        battery_grid=[10],
        charge=[12360],
        discharge=[529],
    )
    assert_group((600, 120, 228, 120))
    grid_id = ids["battery_power_from_grid"]
    assert hass.states.get(grid_id).attributes["last_window_seconds"] == 300

    dashboard_power_id = None
    if dashboard_supported:
        dashboard_power_id = await _async_add_directional_battery_to_energy_dashboard(
            hass, coord.site_id
        )
        assert float(hass.states.get(dashboard_power_id).state) == -372

    await publish(battery_grid=[None])
    assert_group()
    if dashboard_power_id is not None:
        assert hass.states.get(dashboard_power_id).state == STATE_UNAVAILABLE
    await publish(battery_grid=[10])
    assert_group()
    await publish()
    assert_group((0, 0, 0, 0))
    freezer.tick(timedelta(minutes=30))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert_group()

    # Options reload the manager and keep the four stable registry IDs.
    hass.config_entries.async_update_entry(
        config_entry,
        options={
            OPT_USE_15_MINUTE_POWER_AVERAGE: True,
            OPT_DIRECTIONAL_BATTERY_POWER_ENABLED: True,
        },
    )
    await _finish_startup(hass, config_entry)
    coord = config_entry.runtime_data.coordinator
    assert entity_ids(DIRECTIONAL_BATTERY_POWER_FIELDS) == ids
    assert_group(empty_state=STATE_UNKNOWN)
    await publish()
    assert_group(empty_state=STATE_UNKNOWN)
    await publish(grid_battery=[12100], charge=[12410])
    assert_group((600, 0, 0, 0))
    await publish()
    assert_group((300, 0, 0, 0))
    last_sampled_at = dt_util.utcnow().isoformat()

    hass.config_entries.async_update_entry(
        config_entry, options={OPT_DIRECTIONAL_BATTERY_POWER_ENABLED: False}
    )
    await _finish_startup(hass, config_entry)
    coord = config_entry.runtime_data.coordinator
    assert coord.energy.directional_battery_power is None
    assert entity_ids(DIRECTIONAL_BATTERY_POWER_FIELDS) == ids
    for entity_id in ids.values():
        state = hass.states.get(entity_id)
        assert state is None or state.state == STATE_UNAVAILABLE
    assert entity_ids(("battery_power",))["battery_power"] == net_id

    assert entity_ids(DIRECTIONAL_BATTERY_ENERGY_FIELDS) == energy_ids
    assert all(hass.states.get(entity_id) for entity_id in energy_ids.values())

    hass.config_entries.async_update_entry(
        config_entry,
        options={
            OPT_DIRECTIONAL_BATTERY_ENERGY_ENABLED: False,
            OPT_DIRECTIONAL_BATTERY_POWER_ENABLED: True,
        },
    )
    await _finish_startup(hass, config_entry)
    coord = config_entry.runtime_data.coordinator
    assert entity_ids(DIRECTIONAL_BATTERY_POWER_FIELDS) == ids
    assert_group((0, 0, 0, 0), cached_at=last_sampled_at)
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await _finish_startup(hass, config_entry)
    coord = config_entry.runtime_data.coordinator
    assert entity_ids(DIRECTIONAL_BATTERY_POWER_FIELDS) == ids
    assert_group((0, 0, 0, 0), cached_at=last_sampled_at)
    await publish()
    assert_group((0, 0, 0, 0))
    await publish(grid_battery=[12150], charge=[12460])
    assert_group((600, 0, 0, 0))
    assert not set(DIRECTIONAL_BATTERY_ENERGY_FIELDS) & coord.energy.site_energy.keys()
    await publish(report_lag=6)
    assert_group()
    await publish()
    assert_group()
    await publish()
    assert_group((0, 0, 0, 0))
    assert unexpected == []


@pytest.mark.session_history_real
@pytest.mark.parametrize("averaging_enabled", [False, True])
@pytest.mark.parametrize("startup_report", ["missing", "unchanged", "stale"])
async def test_battery_power_restores_last_reading_on_cold_start(
    hass,
    config_entry,
    platform_cloud,
    freezer,
    averaging_enabled,
    startup_report,
    tmp_path,
):
    responses, _, _ = platform_cloud
    _configure_directional_battery_site(hass, config_entry, responses)
    hass.config_entries.async_update_entry(
        config_entry,
        options={
            OPT_DIRECTIONAL_BATTERY_POWER_ENABLED: True,
            OPT_USE_15_MINUTE_POWER_AVERAGE: averaging_enabled,
        },
    )
    dashboard_supported = hasattr(ha_energy, "BATTERY_POWER_CONFIG_SCHEMA")
    if dashboard_supported:
        await _async_start_energy_dashboard(hass, tmp_path)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await _finish_startup(hass, config_entry)
    coord = config_entry.runtime_data.coordinator
    registry = er.async_get(hass)
    entity_ids = _directional_power_entity_ids(registry, coord.site_id)
    assert all(entity_ids)

    lifetime = responses["lifetime_energy"]
    for grid_wh in (12050, 12150):
        _stage_directional_grid_report(freezer, lifetime, grid_wh)
        await _publish_directional_report(hass, config_entry)
    sampled_at = dt_util.utcnow().isoformat()
    watts = 900 if averaging_enabled else 1200
    expected_readings = [watts, 0, 0, 0]
    assert [float(hass.states.get(entity_id).state) for entity_id in entity_ids] == (
        expected_readings
    )
    dashboard_power_id = None
    if dashboard_supported:
        dashboard_power_id = await _async_add_directional_battery_to_energy_dashboard(
            hass, coord.site_id
        )
        assert float(hass.states.get(dashboard_power_id).state) == -watts

    assert await hass.config_entries.async_unload(config_entry.entry_id)
    freezer.tick(timedelta(minutes=1))
    if startup_report == "missing":
        responses["lifetime_energy"] = None
    elif startup_report == "stale":
        responses["lifetime_energy"] = {
            **lifetime,
            "last_report_date": (dt_util.utcnow() - timedelta(minutes=31)).timestamp(),
        }
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await _finish_startup(hass, config_entry)
    states = [hass.states.get(entity_id) for entity_id in entity_ids]
    assert [float(state.state) for state in states] == expected_readings
    assert [state.attributes["sampled_at_utc"] for state in states] == [sampled_at] * 4
    assert all(state.attributes["using_cached"] is True for state in states)
    if dashboard_power_id is not None:
        assert float(hass.states.get(dashboard_power_id).state) == -watts

    responses["lifetime_energy"] = lifetime
    _stage_directional_grid_report(freezer, lifetime, 12300)
    await _publish_directional_report(hass, config_entry)
    states = [hass.states.get(entity_id) for entity_id in entity_ids]
    assert [float(state.state) for state in states] == [1500, 0, 0, 0]
    assert [state.attributes["sampled_at_utc"] for state in states] == [
        dt_util.utcnow().isoformat()
    ] * 4
    assert all(state.attributes["using_cached"] is False for state in states)
    if dashboard_power_id is not None:
        assert float(hass.states.get(dashboard_power_id).state) == -1500
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    responses["lifetime_energy"] = None
    freezer.tick(timedelta(minutes=29, seconds=59))
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await _finish_startup(hass, config_entry)
    assert all(
        hass.states.get(entity_id).attributes["using_cached"]
        for entity_id in entity_ids
    )
    freezer.tick(timedelta(seconds=1))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert {hass.states.get(entity_id).state for entity_id in entity_ids} == {
        STATE_UNAVAILABLE
    }
    if dashboard_power_id is not None:
        assert hass.states.get(dashboard_power_id).state == STATE_UNAVAILABLE
    assert await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.session_history_real
@pytest.mark.parametrize(
    "startup", ["legacy_checkpoint", "same_clock_correction", "invalid_baseline"]
)
async def test_directional_power_reseeds_when_saved_baseline_is_unusable(
    hass, config_entry, platform_cloud, freezer, startup
):
    responses, _, _ = platform_cloud
    _configure_directional_battery_site(hass, config_entry, responses)
    hass.config_entries.async_update_entry(
        config_entry, options={OPT_DIRECTIONAL_BATTERY_POWER_ENABLED: True}
    )
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await _finish_startup(hass, config_entry)
    lifetime = responses["lifetime_energy"]
    _stage_directional_grid_report(freezer, lifetime, 12050)
    coord = await _publish_directional_report(hass, config_entry)
    grid_id = _directional_power_entity_ids(er.async_get(hass), coord.site_id)[0]
    store = directional_battery_store(hass, coord.site_id, for_power=True)
    checkpoint = await store.async_load()
    assert float(hass.states.get(grid_id).state) == 600

    assert await hass.config_entries.async_unload(config_entry.entry_id)
    if startup == "legacy_checkpoint":
        del checkpoint["readings"]
        del checkpoint["baseline"]
        await store.async_save(checkpoint)
        waiting_state = STATE_UNKNOWN
    elif startup == "same_clock_correction":
        lifetime.update(grid_battery=[12100], charge=[12400])
        waiting_state = "600"
    else:
        checkpoint["baseline"]["wh"]["charge"] = -1
        await store.async_save(checkpoint)
        waiting_state = "600"
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await _finish_startup(hass, config_entry)
    assert hass.states.get(grid_id).state == waiting_state

    # A second restart cannot make the corrected window eligible again.
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await _finish_startup(hass, config_entry)
    _stage_directional_grid_report(freezer, lifetime, 12150)
    await _publish_directional_report(hass, config_entry)
    assert hass.states.get(grid_id).state == waiting_state
    _stage_directional_grid_report(freezer, lifetime, 12225)
    await _publish_directional_report(hass, config_entry)
    assert float(hass.states.get(grid_id).state) == 900
    assert await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.session_history_real
@pytest.mark.parametrize("energy_enabled", [True, False])
async def test_directional_power_restores_a_partially_elapsed_window(
    hass, config_entry, platform_cloud, freezer, energy_enabled
):
    responses, _, _ = platform_cloud
    _configure_directional_battery_site(hass, config_entry, responses)
    hass.config_entries.async_update_entry(
        config_entry, options={OPT_DIRECTIONAL_BATTERY_POWER_ENABLED: True}
    )
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await _finish_startup(hass, config_entry)
    lifetime = responses["lifetime_energy"]
    _stage_directional_grid_report(freezer, lifetime, 12050)
    coord = await _publish_directional_report(hass, config_entry)
    grid_id = _directional_power_entity_ids(er.async_get(hass), coord.site_id)[0]
    first_sample = hass.states.get(grid_id)
    assert float(first_sample.state) == 600

    if not energy_enabled:
        hass.config_entries.async_update_entry(
            config_entry,
            options={
                OPT_DIRECTIONAL_BATTERY_POWER_ENABLED: True,
                OPT_DIRECTIONAL_BATTERY_ENERGY_ENABLED: False,
            },
        )
        await _finish_startup(hass, config_entry)
    _stage_directional_grid_report(freezer, lifetime, 12060, minutes=2)
    await _publish_directional_report(hass, config_entry)
    assert (
        hass.states.get(grid_id).attributes["sampled_at_utc"]
        == first_sample.attributes["sampled_at_utc"]
    )

    assert await hass.config_entries.async_unload(config_entry.entry_id)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await _finish_startup(hass, config_entry)
    assert hass.states.get(grid_id).state == first_sample.state
    assert hass.states.get(grid_id).attributes["using_cached"] is True

    # Three minutes after the short report, the original window reaches five.
    _stage_directional_grid_report(freezer, lifetime, 12150, minutes=3)
    await _publish_directional_report(hass, config_entry)
    assert float(hass.states.get(grid_id).state) == 1200
    assert hass.states.get(grid_id).attributes["using_cached"] is False
    assert await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.session_history_real
async def test_directional_power_display_write_failure_keeps_previous_restart_reading(
    hass, config_entry, platform_cloud, freezer, monkeypatch, caplog
):
    responses, _, _ = platform_cloud
    _configure_directional_battery_site(hass, config_entry, responses)
    hass.config_entries.async_update_entry(
        config_entry, options={OPT_DIRECTIONAL_BATTERY_POWER_ENABLED: True}
    )
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await _finish_startup(hass, config_entry)
    lifetime = responses["lifetime_energy"]
    _stage_directional_grid_report(freezer, lifetime, 12050)
    coord = await _publish_directional_report(hass, config_entry)
    grid_id = _directional_power_entity_ids(er.async_get(hass), coord.site_id)[0]
    previous = hass.states.get(grid_id)
    power_key = directional_battery_store(hass, coord.site_id, for_power=True).key
    write = Store._async_write_data
    _stage_directional_grid_report(freezer, lifetime, 12150)
    new_clock = dt_util.utcnow().isoformat()

    async def fail_display_write(store, data):
        if (
            store.key == power_key
            and data["data"].get("readings", {}).get("reported_at") == new_clock
        ):
            raise OSError("display write failed")
        await write(store, data)

    monkeypatch.setattr(Store, "_async_write_data", fail_display_write)
    await _publish_directional_report(hass, config_entry)
    assert float(hass.states.get(grid_id).state) == 1200
    assert "Unable to save published directional battery power readings" in caplog.text

    assert await hass.config_entries.async_unload(config_entry.entry_id)
    responses["lifetime_energy"] = None
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await _finish_startup(hass, config_entry)
    restored = hass.states.get(grid_id)
    assert restored.state == previous.state
    assert (
        restored.attributes["sampled_at_utc"] == previous.attributes["sampled_at_utc"]
    )
    assert restored.attributes["using_cached"] is True
    assert await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.session_history_real
@pytest.mark.parametrize("interruption", ["cancelled", "superseded"])
async def test_directional_power_restart_ignores_an_unpublished_storage_write(
    hass, config_entry, platform_cloud, freezer, monkeypatch, interruption
):
    responses, _, _ = platform_cloud
    _configure_directional_battery_site(hass, config_entry, responses)
    hass.config_entries.async_update_entry(
        config_entry, options={OPT_DIRECTIONAL_BATTERY_POWER_ENABLED: True}
    )
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await _finish_startup(hass, config_entry)
    lifetime = responses["lifetime_energy"]
    _stage_directional_grid_report(freezer, lifetime, 12050)
    coord = await _publish_directional_report(hass, config_entry)
    grid_id = _directional_power_entity_ids(er.async_get(hass), coord.site_id)[0]
    previous = hass.states.get(grid_id)
    assert float(previous.state) == 600
    power_key = directional_battery_store(hass, coord.site_id, for_power=True).key
    write = Store._async_write_data
    written, release = asyncio.Event(), asyncio.Event()

    async def hold_power_write(store, data):
        await write(store, data)
        if store.key == power_key:
            written.set()
            await release.wait()

    monkeypatch.setattr(Store, "_async_write_data", hold_power_write)
    _stage_directional_grid_report(freezer, lifetime, 12150)
    refresh = asyncio.create_task(coord.energy._async_refresh_site_energy(force=True))
    try:
        await asyncio.wait_for(written.wait(), timeout=5)
        assert hass.states.get(grid_id) == previous
        if interruption == "cancelled":
            refresh.cancel()
        else:
            coord.energy._invalidate_site_energy_cache()
    finally:
        release.set()
        if refresh.cancelling():
            with pytest.raises(asyncio.CancelledError):
                await refresh
        else:
            await refresh
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    responses["lifetime_energy"] = None
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await _finish_startup(hass, config_entry)
    restored = hass.states.get(grid_id)
    assert restored.state == previous.state
    assert (
        restored.attributes["sampled_at_utc"] == previous.attributes["sampled_at_utc"]
    )
    assert restored.attributes["using_cached"] is True
    assert await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.session_history_real
async def test_pending_directional_energy_survives_reload_and_recovers(
    hass, config_entry, platform_cloud, freezer
):
    responses, _, _ = platform_cloud
    _configure_directional_battery_site(hass, config_entry, responses)
    lifetime = responses["lifetime_energy"]
    del lifetime["grid_battery"]
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await _finish_startup(hass, config_entry)
    site = config_entry.data["site_id"]
    registry = er.async_get(hass)
    ids = [
        registry.async_get_entity_id("sensor", DOMAIN, site_sensor_unique_id(site, key))
        for key in DIRECTIONAL_BATTERY_ENERGY_FIELDS
    ]
    assert all(ids)
    assert {hass.states.get(key).state for key in ids} == {STATE_UNKNOWN}
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await _finish_startup(hass, config_entry)
    assert {hass.states.get(key).state for key in ids} == {STATE_UNKNOWN}
    _stage_directional_grid_report(freezer, lifetime, 12050)
    await _publish_directional_report(hass, config_entry)
    assert [float(hass.states.get(key).state) for key in ids] == [12.05, 0.3, 0.5, 0.0]
    assert await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.session_history_real
async def test_directional_power_registers_before_cloud_readings_and_survives_reload(
    hass, config_entry, platform_cloud, freezer
):
    responses, _, unexpected = platform_cloud
    _configure_directional_battery_site(hass, config_entry, responses)
    lifetime = responses["lifetime_energy"]
    del lifetime["grid_battery"]
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await _finish_startup(hass, config_entry)
    coord = config_entry.runtime_data.coordinator
    registry = er.async_get(hass)

    assert _directional_power_entity_ids(registry, coord.site_id) == [None] * 4

    @callback
    def remove_first_registration(event):
        registered = registry.async_get(event.data["entity_id"])
        if (
            event.data["action"] == "create"
            and registered is not None
            and registered.unique_id
            == site_sensor_unique_id(coord.site_id, "battery_power_from_grid")
        ):
            registry.async_remove(registered.entity_id)

    stop_watching = hass.bus.async_listen(
        er.EVENT_ENTITY_REGISTRY_UPDATED, remove_first_registration
    )
    hass.config_entries.async_update_entry(
        config_entry, options={OPT_DIRECTIONAL_BATTERY_POWER_ENABLED: True}
    )
    await _finish_startup(hass, config_entry)
    stop_watching()
    ids = _directional_power_entity_ids(registry, coord.site_id)
    assert ids[0] is None
    assert all(ids[1:])
    for entity_id in ids[1:]:
        state = hass.states.get(entity_id)
        assert state.state == STATE_UNKNOWN
        assert "sampled_at_utc" not in state.attributes

    power_store = directional_battery_store(hass, coord.site_id, for_power=True)
    assert await power_store.async_load() == {"awaiting_first_window": True}
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await _finish_startup(hass, config_entry)
    restored_ids = _directional_power_entity_ids(registry, coord.site_id)
    assert restored_ids[1:] == ids[1:]
    ids = restored_ids
    assert all(ids)
    assert {hass.states.get(entity_id).state for entity_id in ids} == {STATE_UNKNOWN}

    for grid_wh in (12000, 12050):
        _stage_directional_grid_report(freezer, lifetime, grid_wh)
        await _publish_directional_report(hass, config_entry)
        if grid_wh == 12000:
            assert {hass.states.get(entity_id).state for entity_id in ids} == {
                STATE_UNKNOWN
            }

    assert [float(hass.states.get(entity_id).state) for entity_id in ids] == [
        600,
        0,
        0,
        0,
    ]
    assert await power_store.async_load() is not None
    assert not unexpected
    assert await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.session_history_real
@pytest.mark.parametrize(
    ("failure", "reload"), [("read", False), ("write", False), ("write", True)]
)
async def test_directional_power_retries_initial_checkpoint_before_registration(
    hass, config_entry, platform_cloud, monkeypatch, caplog, failure, reload
):
    responses, calls, _ = platform_cloud
    _configure_directional_battery_site(hass, config_entry, responses)
    if failure == "read":
        hass.config_entries.async_update_entry(
            config_entry,
            data={
                **config_entry.data,
                CONF_SERIALS: [RANDOM_SERIAL],
                CONF_SITE_ONLY: False,
                CONF_SELECTED_TYPE_KEYS: ["envoy", "encharge", "iqevse"],
            },
        )
    del responses["lifetime_energy"]["grid_battery"]
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await _finish_startup(hass, config_entry)
    coord = config_entry.runtime_data.coordinator
    store = directional_battery_store(hass, coord.site_id, for_power=True)
    registry = er.async_get(hass)
    failed_operation = failure
    load = Store.async_load
    write = Store._async_write_data

    async def fail_load(target):
        if failed_operation == "read" and target.key == store.key:
            raise OSError("Checkpoint read temporarily unavailable")
        return await load(target)

    async def fail_write(target, data):
        if failed_operation == "write" and target.key == store.key:
            raise OSError("Checkpoint write temporarily unavailable")
        return await write(target, data)

    monkeypatch.setattr(Store, "async_load", fail_load)
    monkeypatch.setattr(Store, "_async_write_data", fail_write)
    hass.config_entries.async_update_entry(
        config_entry, options={OPT_DIRECTIONAL_BATTERY_POWER_ENABLED: True}
    )
    await _finish_startup(hass, config_entry)
    assert _directional_power_entity_ids(registry, coord.site_id) == [None] * 4
    assert {
        "read": "Unable to load directional battery power checkpoint",
        "write": "Unable to save the initial directional battery power checkpoint",
    }[failure] in caplog.text

    active = config_entry.runtime_data.coordinator
    lifetime_reads = calls["lifetime_energy"]
    if failure == "read":
        failed_operation = "write"
        original_response = lifetime_reads.side_effect
        url = URL("https://example.test/lifetime_energy")
        lifetime_reads.side_effect = ClientResponseError(
            RequestInfo(url, "GET", {}, url),
            (),
            status=429,
            headers={"Retry-After": "600"},
        )
        await active.energy._async_refresh_site_energy(force=True)
        lifetime_reads.side_effect = original_response
        assert _directional_power_entity_ids(registry, coord.site_id) == [None] * 4
        assert (
            "Unable to save the initial directional battery power checkpoint"
            in caplog.text
        )
        assert not active.energy.service_available

    failed_operation = None
    if reload:
        assert await hass.config_entries.async_reload(config_entry.entry_id)
        await _finish_startup(hass, config_entry)
    else:
        attempts = lifetime_reads.await_count
        await active.async_refresh()
        await hass.async_block_till_done()
        assert lifetime_reads.await_count == attempts
    ids = _directional_power_entity_ids(registry, coord.site_id)
    assert all(ids)
    assert {hass.states.get(entity_id).state for entity_id in ids} == {STATE_UNKNOWN}
    assert await store.async_load() == {"awaiting_first_window": True}
    assert await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.session_history_real
@pytest.mark.parametrize(
    "prior_state", ["none", "inventory", "power_entities", "energy_entities"]
)
async def test_directional_power_registers_during_cold_site_only_cloud_wait(
    hass, config_entry, platform_cloud, prior_state
):
    responses, calls, _ = platform_cloud
    _configure_directional_battery_site(hass, config_entry, responses)
    if prior_state == "power_entities":
        hass.config_entries.async_update_entry(
            config_entry, options={OPT_DIRECTIONAL_BATTERY_POWER_ENABLED: True}
        )
    if prior_state != "none":
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await _finish_startup(hass, config_entry)
        if prior_state == "energy_entities":
            site_id = config_entry.data["site_id"]
            assert (
                er.async_get(hass).async_get_entity_id(
                    "sensor",
                    DOMAIN,
                    site_sensor_unique_id(site_id, "battery_energy_from_grid"),
                )
                is not None
            )
        discovery = config_entry.runtime_data.coordinator.discovery_snapshot
        await discovery.async_save()
        assert await hass.config_entries.async_unload(config_entry.entry_id)
        if prior_state in {"power_entities", "energy_entities"}:
            await discovery._store.async_remove()

    request_started, release_response = _hold_cloud_response(calls["lifetime_energy"])
    releases = [release_response]
    if prior_state != "inventory":
        _, release_inventory = _hold_cloud_response(calls["devices_inventory"])
        releases.append(release_inventory)
    if prior_state in {"power_entities", "energy_entities"}:
        _, release_settings = _hold_cloud_response(calls["battery_site_settings"])
        releases.append(release_settings)
    sensors_added = asyncio.Event()
    registry = er.async_get(hass)
    site_id = config_entry.data["site_id"]

    @callback
    def track_initial_power_states(_event):
        ids = _directional_power_entity_ids(registry, site_id)
        if all(
            entity_id is not None and hass.states.is_state(entity_id, STATE_UNKNOWN)
            for entity_id in ids
        ):
            sensors_added.set()

    unsubscribe = hass.bus.async_listen(EVENT_STATE_CHANGED, track_initial_power_states)
    hass.config_entries.async_update_entry(
        config_entry, options={OPT_DIRECTIONAL_BATTERY_POWER_ENABLED: True}
    )
    setup = asyncio.create_task(hass.config_entries.async_setup(config_entry.entry_id))
    try:
        await asyncio.wait_for(request_started.wait(), timeout=5)
        assert await asyncio.wait_for(asyncio.shield(setup), timeout=2)
        await asyncio.wait_for(sensors_added.wait(), timeout=3)
    finally:
        unsubscribe()
        for release in releases:
            release.set()
        await setup
    await _finish_startup(hass, config_entry)
    assert await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.session_history_real
async def test_directional_power_option_does_not_create_sensors_without_a_battery(
    hass, config_entry, platform_cloud
):
    responses, _, _ = platform_cloud
    responses["battery_site_settings"] = {"data": {"timezone": "Australia/Melbourne"}}
    hass.config_entries.async_update_entry(
        config_entry,
        data={
            **config_entry.data,
            CONF_SERIALS: [],
            CONF_SITE_ONLY: True,
            CONF_SELECTED_TYPE_KEYS: ["envoy", "encharge"],
            CONF_INCLUDE_INVERTERS: False,
        },
    )
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await _finish_startup(hass, config_entry)
    assert config_entry.runtime_data.coordinator.battery_has_encharge is None

    hass.config_entries.async_update_entry(
        config_entry, options={OPT_DIRECTIONAL_BATTERY_POWER_ENABLED: True}
    )
    await _finish_startup(hass, config_entry)
    coord = config_entry.runtime_data.coordinator
    registry = er.async_get(hass)
    assert _directional_power_entity_ids(registry, coord.site_id) == [None] * 4
    assert await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.session_history_real
async def test_verified_directional_power_establishes_support_during_inventory_failure(
    hass, config_entry, platform_cloud, freezer
):
    responses, calls, _ = platform_cloud
    _configure_directional_battery_site(hass, config_entry, responses)
    responses["battery_site_settings"] = {"data": {"timezone": "Australia/Melbourne"}}
    responses["battery_status"] = {"data": {}}
    calls["devices_inventory"].side_effect = RuntimeError(
        "Device inventory unavailable"
    )
    hass.config_entries.async_update_entry(
        config_entry,
        options={
            OPT_DIRECTIONAL_BATTERY_ENERGY_ENABLED: False,
            OPT_DIRECTIONAL_BATTERY_POWER_ENABLED: True,
        },
    )
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await _finish_startup(hass, config_entry)
    coord = config_entry.runtime_data.coordinator
    registry = er.async_get(hass)

    assert _directional_power_entity_ids(registry, coord.site_id) == [None] * 4
    _stage_directional_grid_report(freezer, responses["lifetime_energy"], 12050)
    await _publish_directional_report(hass, config_entry)
    ids = _directional_power_entity_ids(registry, coord.site_id)
    assert all(ids)
    assert [float(hass.states.get(entity_id).state) for entity_id in ids] == [
        600,
        0,
        0,
        0,
    ]
    assert await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.session_history_real
@pytest.mark.parametrize("remove", [False, True])
async def test_directional_power_first_reading_during_registry_change(
    hass, config_entry, platform_cloud, freezer, remove
):
    responses, _, _ = platform_cloud
    _configure_directional_battery_site(hass, config_entry, responses)
    hass.config_entries.async_update_entry(
        config_entry, options={OPT_DIRECTIONAL_BATTERY_POWER_ENABLED: True}
    )
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await _finish_startup(hass, config_entry)
    coord = config_entry.runtime_data.coordinator
    registry = er.async_get(hass)
    ids = _directional_power_entity_ids(registry, coord.site_id)
    affected, *remaining = ids
    lifetime = responses["lifetime_energy"]
    freezer.tick(timedelta(minutes=5))
    lifetime.update(last_report_date=dt_util.utcnow().timestamp())
    await coord.energy._async_refresh_site_energy(force=True)
    assert coord.directional_battery_power_snapshot.qualified

    @callback
    def change_registry_before_publication(_event):
        if remove:
            registry.async_remove(affected)
        else:
            registry.async_update_entity(
                affected, disabled_by=er.RegistryEntryDisabler.USER
            )
        coord.async_set_updated_data(dict(coord.data))

    hass.bus.async_listen(
        "test_directional_power_first_reading", change_registry_before_publication
    )
    hass.bus.async_fire("test_directional_power_first_reading")
    await hass.async_block_till_done()
    assert {float(hass.states.get(entity_id).state) for entity_id in remaining} == {0}
    state = hass.states.get(affected)
    assert state is None or state.state == STATE_UNAVAILABLE

    if not remove:
        registry.async_update_entity(affected, disabled_by=None)
    await directional_battery_store(hass, coord.site_id, for_power=True).async_remove()
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await _finish_startup(hass, config_entry)
    assert {hass.states.get(entity_id).state for entity_id in ids} == {
        STATE_UNAVAILABLE
    }
    assert await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.session_history_real
@pytest.mark.parametrize("repeat_cursor", [False, True])
async def test_reenabled_directional_power_uses_latest_energy_baseline(
    hass, config_entry, platform_cloud, freezer, repeat_cursor
):
    responses, _, _ = platform_cloud
    _configure_directional_battery_site(hass, config_entry, responses)
    hass.config_entries.async_update_entry(
        config_entry, options={OPT_DIRECTIONAL_BATTERY_POWER_ENABLED: True}
    )
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await _finish_startup(hass, config_entry)
    lifetime = responses["lifetime_energy"]

    def report(grid_wh):
        _stage_directional_grid_report(freezer, lifetime, grid_wh)

    async def refresh(grid_wh):
        report(grid_wh)
        coordinator = await _publish_directional_report(hass, config_entry)
        return coordinator.directional_battery_power_snapshot

    initial = await refresh(12050)
    assert initial.interval.watts["grid_battery"] == 600
    hass.config_entries.async_update_entry(config_entry, options={})
    await _finish_startup(hass, config_entry)
    assert await refresh(12150) is None

    if not repeat_cursor:
        report(12100)
    hass.config_entries.async_update_entry(
        config_entry,
        options={
            OPT_DIRECTIONAL_BATTERY_ENERGY_ENABLED: False,
            OPT_DIRECTIONAL_BATTERY_POWER_ENABLED: True,
        },
    )
    await _finish_startup(hass, config_entry)
    if repeat_cursor:
        assert (await refresh(12100)).interval is None
    assert (await refresh(12150)).interval is None
    assert (await refresh(12200)).interval.watts["grid_battery"] == 600
    assert await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.session_history_real
async def test_reenabled_directional_power_preserves_the_stronger_power_floor(
    hass, config_entry, platform_cloud, freezer
):
    responses, _, _ = platform_cloud
    _configure_directional_battery_site(hass, config_entry, responses)
    hass.config_entries.async_update_entry(
        config_entry, options={OPT_DIRECTIONAL_BATTERY_POWER_ENABLED: True}
    )
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await _finish_startup(hass, config_entry)

    async def set_options(*, energy, power):
        hass.config_entries.async_update_entry(
            config_entry,
            options={
                OPT_DIRECTIONAL_BATTERY_ENERGY_ENABLED: energy,
                OPT_DIRECTIONAL_BATTERY_POWER_ENABLED: power,
            },
        )
        await _finish_startup(hass, config_entry)

    def report(grid_wh):
        _stage_directional_grid_report(freezer, responses["lifetime_energy"], grid_wh)

    async def publish(grid_wh):
        report(grid_wh)
        return await _publish_directional_report(hass, config_entry)

    await set_options(energy=False, power=True)
    await publish(12050)
    coord = await publish(12300)
    assert (
        coord.directional_battery_power_snapshot.interval.watts["grid_battery"] == 3000
    )
    report(12200)
    await set_options(energy=True, power=False)
    coord = config_entry.runtime_data.coordinator
    assert coord.energy.site_energy["battery_energy_from_grid"].value_kwh == 12.2
    await set_options(energy=False, power=True)
    coord = await publish(12200)
    assert coord.directional_battery_power_snapshot.interval is None
    coord = await publish(12300)
    assert coord.directional_battery_power_snapshot.interval is None
    coord = await publish(12350)
    assert (
        coord.directional_battery_power_snapshot.interval.watts["grid_battery"] == 600
    )
    assert await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.session_history_real
@pytest.mark.parametrize(
    "damage",
    ["missing", "invalid", "empty_timezone", "unknown_timezone", "impossible_count"],
)
@pytest.mark.parametrize("cleanup_fails", [False, True])
async def test_directional_power_holds_when_a_registered_checkpoint_is_lost(
    hass, config_entry, platform_cloud, freezer, monkeypatch, damage, cleanup_fails
):
    responses, calls, _ = platform_cloud
    _configure_directional_battery_site(hass, config_entry, responses)
    hass.config_entries.async_update_entry(
        config_entry, options={OPT_DIRECTIONAL_BATTERY_POWER_ENABLED: True}
    )
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await _finish_startup(hass, config_entry)
    coord = config_entry.runtime_data.coordinator

    async def publish(grid_wh):
        _stage_directional_grid_report(freezer, responses["lifetime_energy"], grid_wh)
        await _publish_directional_report(hass, config_entry)

    await publish(12050)
    registry = er.async_get(hass)
    power_id = registry.async_get_entity_id(
        "sensor",
        DOMAIN,
        site_sensor_unique_id(coord.site_id, "battery_power_from_grid"),
    )
    assert float(hass.states.get(power_id).state) == 600
    energy_store = directional_battery_store(hass, coord.site_id)
    power_store = directional_battery_store(hass, coord.site_id, for_power=True)
    valid_checkpoint = await power_store.async_load()
    history = await energy_store.async_load()
    await energy_store.async_save({**history, "power": valid_checkpoint})
    await power_store.async_remove()
    write_data = Store._async_write_data

    async def fail_cleanup(target, data):
        if (
            cleanup_fails
            and target.key == energy_store.key
            and "power" not in data["data"]
        ):
            raise OSError("embedded checkpoint cleanup failed")
        await write_data(target, data)

    monkeypatch.setattr(Store, "_async_write_data", fail_cleanup)
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await _finish_startup(hass, config_entry)
    if cleanup_fails:
        assert (await energy_store.async_load())["power"] == valid_checkpoint
        assert hass.states.get(power_id).state == STATE_UNAVAILABLE
        cleanup_fails = False
        coord = config_entry.runtime_data.coordinator
        await coord.energy._async_refresh_site_energy(force=True)
    assert await power_store.async_load() == valid_checkpoint
    assert await energy_store.async_load() == history
    damaged_checkpoint = {
        "missing": None,
        "invalid": {"pairs": {}},
        "empty_timezone": {**valid_checkpoint, "timezone": ""},
        "unknown_timezone": {**valid_checkpoint, "timezone": "Invalid/Timezone"},
        "impossible_count": {**valid_checkpoint, "size": 100},
    }[damage]
    if damaged_checkpoint is None:
        hass.config_entries.async_update_entry(config_entry, options={})
        await _finish_startup(hass, config_entry)
        await power_store.async_remove()
        responses["lifetime_energy"]["last_report_date"] = (
            dt_util.utcnow() - timedelta(hours=1)
        ).timestamp()
        request_started, release_response = _hold_cloud_response(
            calls["lifetime_energy"]
        )
        try:
            hass.config_entries.async_update_entry(
                config_entry, options={OPT_DIRECTIONAL_BATTERY_POWER_ENABLED: True}
            )
            await asyncio.wait_for(request_started.wait(), timeout=5)
            assert {
                hass.states.get(entity_id).state
                for entity_id in _directional_power_entity_ids(registry, coord.site_id)
            } == {STATE_UNAVAILABLE}
        finally:
            release_response.set()
    else:
        await power_store.async_save(damaged_checkpoint)
        assert await hass.config_entries.async_reload(config_entry.entry_id)

    await _finish_startup(hass, config_entry)
    coord = config_entry.runtime_data.coordinator
    if damaged_checkpoint is None:
        assert hass.states.get(power_id).state == STATE_UNAVAILABLE
    await publish(12100)
    await publish(12150)
    assert hass.states.get(power_id).state == STATE_UNAVAILABLE
    assert await power_store.async_load() == damaged_checkpoint
    assert coord.energy.site_energy["battery_energy_from_grid"].value_kwh == 12.15
    await power_store.async_save(valid_checkpoint)
    if damaged_checkpoint is None:
        coord.energy._note_service_unavailable(
            "Lifetime energy temporarily unavailable"
        )
        attempts = calls["lifetime_energy"].await_count
        await coord.async_refresh()
        await hass.async_block_till_done()
        assert hass.states.get(power_id).state == "600"
        assert hass.states.get(power_id).attributes["using_cached"] is True
        assert calls["lifetime_energy"].await_count == attempts
        coord.energy._service_backoff_until = None
    await publish(12200)
    assert hass.states.get(power_id).state == "600"
    assert hass.states.get(power_id).attributes["using_cached"] is True
    await publish(12250)
    assert float(hass.states.get(power_id).state) == 600
    assert await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.session_history_real
@pytest.mark.parametrize("previously_enabled", [False, True])
async def test_directional_power_does_not_advance_disabled_energy_history(
    hass, config_entry, platform_cloud, freezer, previously_enabled, monkeypatch
):
    responses, _, unexpected = platform_cloud
    _configure_directional_battery_site(hass, config_entry, responses)
    # Start half an hour before midnight at the site.
    freezer.move_to("2026-09-04T13:30:00Z")
    lifetime = responses["lifetime_energy"]
    lifetime.update(
        start_date="2026-09-04", last_report_date=dt_util.utcnow().timestamp()
    )
    hass.config_entries.async_update_entry(
        config_entry,
        options={
            OPT_DIRECTIONAL_BATTERY_ENERGY_ENABLED: previously_enabled,
            OPT_DIRECTIONAL_BATTERY_POWER_ENABLED: True,
        },
    )
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await _finish_startup(hass, config_entry)
    coord = config_entry.runtime_data.coordinator
    store = directional_battery_store(hass, coord.site_id)
    if previously_enabled:
        assert coord.energy.site_energy["battery_energy_from_grid"].value_kwh == 12
        hass.config_entries.async_update_entry(
            config_entry,
            options={
                OPT_DIRECTIONAL_BATTERY_ENERGY_ENABLED: False,
                OPT_DIRECTIONAL_BATTERY_POWER_ENABLED: True,
            },
        )
        await _finish_startup(hass, config_entry)
        coord = config_entry.runtime_data.coordinator

    async def publish(minutes, previous_grid_wh, current_grid_wh):
        freezer.tick(timedelta(minutes=minutes))
        lifetime.update(
            last_report_date=dt_util.utcnow().timestamp(),
            grid_battery=[previous_grid_wh, current_grid_wh],
            solar_battery=[300, 100],
            charge=[previous_grid_wh + 300, current_grid_wh + 100],
            discharge=[500, 0],
            battery_home=[500, 0],
            battery_grid=[0, 0],
        )
        await coord.energy._async_refresh_site_energy(force=True)
        coord.async_set_updated_data(dict(coord.data))
        await hass.async_block_till_done()

    await publish(30, 12050, 1000)
    await publish(5, 12100, 1050)
    await publish(5, 12100, 1100)
    await publish(5, 12100, 1150)
    assert (
        coord.directional_battery_power_snapshot.interval.watts["grid_battery"] == 600
    )
    power_store = directional_battery_store(hass, coord.site_id, for_power=True)
    checkpoint = await power_store.async_load()
    assert checkpoint["pairs"]["charge"]["wh"]["grid_battery"] == 1150
    saved = await store.async_load()
    battery = coord.energy._directional_battery
    assert battery.power_report_matches_checkpoint(lifetime, dt_util.utcnow())
    assert not battery.power_report_matches_checkpoint(
        {**lifetime, "battery_grid": [0]}, dt_util.utcnow()
    )
    assert not battery.power_report_matches_checkpoint(
        {**lifetime, "grid_battery": [12150, 1150], "charge": [12450, 1250]},
        dt_util.utcnow(),
    )
    if previously_enabled:
        assert saved["totals"]["grid_battery"] == 12000
        cumulative = battery._saved_history
        assert cumulative is not None
        with monkeypatch.context() as scoped:
            # An equally recent cumulative report from a different lifetime
            # start cannot corroborate the power checkpoint's source scope.
            scoped.setattr(
                battery,
                "_saved_history",
                replace(
                    cumulative,
                    start=cumulative.start + timedelta(days=1),
                    reported_at=dt_util.utcnow(),
                ),
            )
            assert battery.power_restart_baseline() is None
    else:
        assert saved is None

    assert await hass.config_entries.async_unload(config_entry.entry_id)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await _finish_startup(hass, config_entry)
    coord = config_entry.runtime_data.coordinator
    await publish(5, 12100, 1225)
    assert (
        coord.directional_battery_power_snapshot.interval.watts["grid_battery"] == 900
    )
    assert await store.async_load() == saved

    hass.config_entries.async_update_entry(
        config_entry,
        options={
            OPT_DIRECTIONAL_BATTERY_ENERGY_ENABLED: True,
            OPT_DIRECTIONAL_BATTERY_POWER_ENABLED: True,
        },
    )
    await _finish_startup(hass, config_entry)
    coord = config_entry.runtime_data.coordinator
    await publish(5, 12100, 1275)
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{DOMAIN}_site_{coord.site_id}_battery_energy_from_grid"
    )
    assert float(hass.states.get(entity_id).state) == 13.375
    assert not unexpected
    assert await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.session_history_real
@pytest.mark.parametrize("history", [None, {"totals": []}])
async def test_directional_power_qualifies_with_lost_energy_history(
    hass, config_entry, platform_cloud, freezer, history, monkeypatch
):
    responses, calls, unexpected = platform_cloud
    _configure_directional_battery_site(hass, config_entry, responses)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await _finish_startup(hass, config_entry)
    coord = config_entry.runtime_data.coordinator
    assert coord.energy.site_energy["battery_energy_from_grid"].value_kwh == 12
    store = directional_battery_store(hass, coord.site_id)
    if history is None:
        await store.async_remove()
    else:
        await store.async_save(history)

    hass.config_entries.async_update_entry(
        config_entry,
        options={
            OPT_DIRECTIONAL_BATTERY_ENERGY_ENABLED: False,
            OPT_DIRECTIONAL_BATTERY_POWER_ENABLED: True,
        },
    )
    await _finish_startup(hass, config_entry)
    coord = config_entry.runtime_data.coordinator
    assert coord.directional_battery_power_snapshot.interval is None
    freezer.tick(timedelta(minutes=5))
    responses["lifetime_energy"].update(
        last_report_date=dt_util.utcnow().timestamp(),
        grid_battery=[12050],
        charge=[12350],
    )
    await coord.energy._async_refresh_site_energy(force=True)
    coord.async_set_updated_data(dict(coord.data))
    await hass.async_block_till_done()

    registry = er.async_get(hass)
    grid_power = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{DOMAIN}_site_{coord.site_id}_battery_power_from_grid"
    )
    assert float(hass.states.get(grid_power).state) == 600
    assert (
        not DIRECTIONAL_BATTERY_ENERGY_FIELDS.keys() & coord.energy.site_energy.keys()
    )
    assert await store.async_load() == history
    request_started, release_response = _hold_cloud_response(calls["lifetime_energy"])
    monkeypatch.setattr(
        coord.energy._directional_battery._store,
        "async_load",
        AsyncMock(side_effect=OSError("History temporarily unreadable")),
    )
    refresh = asyncio.create_task(coord.energy._async_refresh_site_energy(force=True))
    try:
        await asyncio.wait_for(request_started.wait(), timeout=5)
        state = hass.states.get(grid_power)
        assert state.state == STATE_UNAVAILABLE
        assert "sampled_at_utc" not in state.attributes
    finally:
        release_response.set()
        await refresh
    assert not unexpected
    assert await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.session_history_real
@pytest.mark.parametrize(
    "restore_at",
    ["rollback", "reload", "shutdown", "shutdown_failure", "during_platform_unload"],
)
async def test_directional_battery_real_platform_lifecycle(
    hass, config_entry, platform_cloud, freezer, monkeypatch, caplog, restore_at
):
    responses, _, unexpected = platform_cloud
    _configure_directional_battery_site(hass, config_entry, responses)
    read_lifetime = EnphaseEVClient.lifetime_energy
    optional_scopes = []

    async def track_lifetime_scope(client):
        optional_scopes.append(api_common._enlighten_optional_read.get())
        return await read_lifetime(client)

    monkeypatch.setattr(EnphaseEVClient, "lifetime_energy", track_lifetime_scope)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await _finish_startup(hass, config_entry)
    registry = er.async_get(hass)
    coord = config_entry.runtime_data.coordinator
    # The core read keeps its normal scope and the deferred retry is optional.
    assert optional_scopes == [False, True]
    assert "directional_battery_energy_s" in coord._warmup_phase_timings
    ids = {
        key: registry.async_get_entity_id(
            "sensor", DOMAIN, f"{DOMAIN}_site_{coord.site_id}_{key}"
        )
        for key in DIRECTIONAL_BATTERY_ENERGY_FIELDS
    }
    assert all(ids.values())
    assert (
        len({registry.async_get(entity_id).device_id for entity_id in ids.values()})
        == 1
    )
    grid_id = ids["battery_energy_from_grid"]
    disabled_id = ids["battery_energy_to_grid"]
    device = dr.async_get(hass).async_get(registry.async_get(grid_id).device_id)
    assert (DOMAIN, f"type:{coord.site_id}:encharge") in device.identifiers
    state = hass.states.get(grid_id)
    assert float(state.state) == 12.0
    assert state.attributes["unit_of_measurement"] == "kWh"
    assert state.attributes["device_class"] == "energy"
    assert state.attributes["state_class"] == "total_increasing"
    assert float(hass.states.get(disabled_id).state) == 0.0

    async def set_battery_support(supported: bool) -> None:
        responses["battery_site_settings"]["data"]["hasEncharge"] = supported
        await coord._async_refresh_battery_site_settings(force=True)
        coord.async_set_updated_data(dict(coord.data))
        await hass.async_block_till_done()

    await set_battery_support(False)
    assert hass.states.get(grid_id).state == STATE_UNAVAILABLE
    assert registry.async_get(grid_id) is not None
    await set_battery_support(True)
    assert float(hass.states.get(grid_id).state) == 12.0

    registry.async_update_entity(disabled_id, disabled_by=er.RegistryEntryDisabler.USER)
    reload = AsyncMock(wraps=hass.config_entries.async_reload)
    monkeypatch.setattr(hass.config_entries, "async_reload", reload)
    hass.config_entries.async_update_entry(
        config_entry, options={OPT_DIRECTIONAL_BATTERY_ENERGY_ENABLED: False}
    )
    await _finish_startup(hass, config_entry)
    reload.assert_awaited_once_with(config_entry.entry_id)
    assert registry.async_get(grid_id).disabled_by is None
    state = hass.states.get(grid_id)
    assert state is None or state.state == STATE_UNAVAILABLE
    assert registry.async_get(disabled_id).disabled_by is er.RegistryEntryDisabler.USER

    lifetime = responses["lifetime_energy"]
    lifetime["battery_grid"] = [None]
    hass.config_entries.async_update_entry(
        config_entry, options={OPT_DIRECTIONAL_BATTERY_ENERGY_ENABLED: True}
    )
    await _finish_startup(hass, config_entry)
    assert reload.await_count == 2
    previous_data = dict(config_entry.data)
    updated_data = {**previous_data, CONF_HEMS_AUTH_FAILURE_COUNT: 1}
    config_entry.runtime_data.mark_internal_data_update(previous_data, updated_data)
    hass.config_entries.async_update_entry(config_entry, data=updated_data)
    await hass.async_block_till_done()
    assert reload.await_count == 2
    assert registry.async_get(grid_id).disabled_by is None
    assert registry.async_get(disabled_id).disabled_by is er.RegistryEntryDisabler.USER

    def assert_held(entity_id, expected):
        held = hass.states.get(entity_id)
        assert float(held.state) == expected
        assert held.attributes["using_stale"] is True
        assert "last_reset_at" not in held.attributes

    assert_held(grid_id, 12.0)
    freezer.tick(timedelta(seconds=RELOAD_AFTER_UPDATE_DELAY + 1))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert reload.await_count == 2

    # A normal reload starts a fresh guard. A shrinking snapshot at startup
    # must not turn a later recovery into a new Recorder increment.
    lifetime.update(
        charge=[1300],
        grid_battery=[1000],
        battery_grid=[0],
        last_report_date=dt_util.utcnow().timestamp(),
    )
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await _finish_startup(hass, config_entry)
    assert float(hass.states.get(grid_id).state) == 12.0
    coord = config_entry.runtime_data.coordinator

    async def publish_grid(bucket: int, *, advance: bool) -> str:
        lifetime.update(charge=[300 + bucket], grid_battery=[bucket])
        if advance:
            freezer.tick(timedelta(minutes=5))
            lifetime["last_report_date"] = dt_util.utcnow().timestamp()
        await coord.energy._async_refresh_site_energy(force=True)
        coord.async_set_updated_data(dict(coord.data))
        await hass.async_block_till_done()
        return hass.states.get(grid_id).state

    assert float(await publish_grid(1000, advance=False)) == 12.0
    assert float(await publish_grid(1000, advance=False)) == 12.0
    assert float(await publish_grid(12003, advance=True)) == 12.003
    assert float(await publish_grid(0, advance=True)) == 12.003
    assert float(await publish_grid(1000, advance=True)) == 12.003
    assert float(await publish_grid(1000, advance=True)) == 12.003
    assert "last_reset_at" not in hass.states.get(grid_id).attributes
    lifetime.update(grid_battery=[11_900], solar_battery=[403], charge=[12_303])
    await coord.energy._async_refresh_site_energy(force=True)
    coord.async_set_updated_data(dict(coord.data))
    solar_id = ids["battery_energy_from_solar"]
    assert_held(grid_id, 12.003)
    assert_held(solar_id, 0.3)
    lifetime["solar_battery"] = [300]

    # Reject a shifted history before the first platform state write on reload.
    lifetime["start_date"] = "2026-09-06"
    lifetime["grid_battery"] = [24_000]
    lifetime["charge"] = [24_300]
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await _finish_startup(hass, config_entry)
    coord = config_entry.runtime_data.coordinator
    assert_held(grid_id, 12.003)
    await publish_grid(24_000, advance=True)
    assert_held(grid_id, 12.003)
    await publish_grid(24_001, advance=True)
    assert_held(grid_id, 12.003)
    lifetime["start_date"] = "2026-09-05"
    assert float(await publish_grid(12_004, advance=True)) == 12.004

    # Core reports storage loss as an empty store. Existing entity IDs cannot
    # safely treat a rerouted historical total as a fresh Recorder baseline.
    store = directional_battery_store(hass, coord.site_id)
    history = await store.async_load()
    assert history
    await store.async_remove()
    lifetime.update(grid_battery=[12_104], solar_battery=[200], charge=[12_304])
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await _finish_startup(hass, config_entry)
    coord = config_entry.runtime_data.coordinator
    assert_held(grid_id, 12.004)
    assert_held(solar_id, 0.3)
    assert await store.async_load() is None
    await store.async_save(history)
    lifetime["solar_battery"] = [300]
    assert float(await publish_grid(12_005, advance=True)) == 12.005

    assert all(registry.async_get(entity_id) is not None for entity_id in ids.values())
    assert not unexpected, ", ".join(unexpected)
    # Entry removal must join the durable write before a replacement runtime
    # can load the retained site baseline.
    writing, release_write, waiting_for_write = (
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )
    write_data = Store._async_write_data
    wait_for_save = coord.energy.async_wait_for_directional_battery_save
    rollback_fails = restore_at in ("reload", "shutdown", "shutdown_failure")

    async def pause_write(target, data):
        if target.key == store.key:
            if rollback_fails and writing.is_set():
                raise OSError("directional battery rollback blocked for test")
            writing.set()
            await release_write.wait()
        await write_data(target, data)

    async def observe_drain():
        waiting_for_write.set()
        await wait_for_save()

    monkeypatch.setattr(Store, "_async_write_data", pause_write)
    monkeypatch.setattr(
        coord.energy, "async_wait_for_directional_battery_save", observe_drain
    )
    platform_unload, finish_platform_unload = asyncio.Event(), asyncio.Event()
    if restore_at == "during_platform_unload":
        unload_platforms = hass.config_entries.async_unload_platforms_or_raise

        async def pause_after_platforms(entry, platforms):
            await unload_platforms(entry, platforms)
            platform_unload.set()
            await finish_platform_unload.wait()

        monkeypatch.setattr(
            hass.config_entries,
            "async_unload_platforms_or_raise",
            pause_after_platforms,
        )
    freezer.tick(timedelta(minutes=5))
    lifetime.update(
        grid_battery=[12_006],
        charge=[12_306],
        last_report_date=dt_util.utcnow().timestamp(),
    )
    refresh = asyncio.create_task(coord.energy._async_refresh_site_energy(force=True))
    try:
        await asyncio.wait_for(writing.wait(), 3)
        removal = asyncio.create_task(
            hass.config_entries.async_remove(config_entry.entry_id)
        )
        if restore_at == "during_platform_unload":
            await asyncio.wait_for(platform_unload.wait(), 3)
            assert coord.runtime_active
            removed_state = hass.states.get(grid_id)
            assert removed_state.state == STATE_UNAVAILABLE
            assert removed_state.attributes["restored"]
            release_write.set()
            await asyncio.wait_for(refresh, 3)
        else:
            await asyncio.wait_for(waiting_for_write.wait(), 3)
        assert not removal.done()
    finally:
        release_write.set()
        finish_platform_unload.set()
    assert await removal
    await refresh
    disk_store = Store(hass, 1, store.key, private=True)
    if rollback_fails:
        disk_history = await disk_store.async_load()
        assert disk_history["totals"]["grid_battery"] == 12_006
    rollback_fails = restore_at == "shutdown_failure"
    if restore_at in ("shutdown", "shutdown_failure"):
        hass.bus.async_fire(EVENT_HOMEASSISTANT_FINAL_WRITE)
        await hass.async_block_till_done()
        persisted = await disk_store.async_load()
        assert persisted["totals"]["grid_battery"] == (
            12_006 if rollback_fails else 12_005
        )
        if rollback_fails:
            assert (
                "Unable to restore directional battery energy history before shutdown"
                in caplog.messages
            )
    rollback_fails = False
    saved = await store.async_load()
    assert saved["totals"]["grid_battery"] == 12_005

    # Core can assign the old entity IDs and retain their statistics on re-add.
    # The new entry must still hold a direction whose raw total fell.
    freezer.tick(timedelta(minutes=5))
    lifetime.update(
        grid_battery=[12_005],
        solar_battery=[100],
        charge=[12_105],
        last_report_date=dt_util.utcnow().timestamp(),
    )
    replacement = MockConfigEntry(
        domain=DOMAIN,
        data=dict(config_entry.data),
        options=dict(config_entry.options),
        unique_id=config_entry.unique_id,
        version=config_entry.version,
        minor_version=config_entry.minor_version,
    )
    replacement.add_to_hass(hass)
    assert await hass.config_entries.async_setup(replacement.entry_id)
    await _finish_startup(hass, replacement)
    assert float(hass.states.get(grid_id).state) == 12.005
    assert float(hass.states.get(solar_id).state) == 0.3
    assert (await store.async_load())["totals"]["solar_battery"] == 300
    coord = replacement.runtime_data.coordinator
    lifetime["solar_battery"] = [300]
    assert float(await publish_grid(12_007, advance=True)) == 12.007
    assert not unexpected, ", ".join(unexpected)
    assert await hass.config_entries.async_unload(replacement.entry_id)


@pytest.mark.session_history_real
async def test_directional_battery_keeps_disable_new_entities_preference(
    hass, config_entry, platform_cloud, monkeypatch
):
    responses, _, unexpected = platform_cloud
    _configure_directional_battery_site(hass, config_entry, responses)
    hass.config_entries.async_update_entry(config_entry, pref_disable_new_entities=True)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await _finish_startup(hass, config_entry)
    registry = er.async_get(hass)
    site_id = config_entry.runtime_data.coordinator.site_id
    entity_ids = [
        registry.async_get_entity_id("sensor", DOMAIN, f"{DOMAIN}_site_{site_id}_{key}")
        for key in DIRECTIONAL_BATTERY_ENERGY_FIELDS
    ]
    assert all(
        registry.async_get(entity_id).disabled_by
        is er.RegistryEntryDisabler.INTEGRATION
        for entity_id in entity_ids
    )
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await _finish_startup(hass, config_entry)
    assert all(
        registry.async_get(entity_id).disabled_by
        is er.RegistryEntryDisabler.INTEGRATION
        for entity_id in entity_ids
    )
    device_id = registry.async_get(entity_ids[0]).device_id
    devices = dr.async_get(hass)
    devices.async_update_device(device_id, disabled_by=dr.DeviceEntryDisabler.USER)
    await hass.async_block_till_done()
    reload = AsyncMock(wraps=hass.config_entries.async_reload)
    monkeypatch.setattr(hass.config_entries, "async_reload", reload)
    for enabled in (False, True):
        hass.config_entries.async_update_entry(
            config_entry, options={OPT_DIRECTIONAL_BATTERY_ENERGY_ENABLED: enabled}
        )
        await _finish_startup(hass, config_entry)
    assert reload.await_count == 2
    assert devices.async_get(device_id).disabled_by is dr.DeviceEntryDisabler.USER
    assert all(
        registry.async_get(entity_id).disabled_by
        is er.RegistryEntryDisabler.INTEGRATION
        for entity_id in entity_ids
    )
    assert not unexpected, ", ".join(unexpected)
    assert await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.session_history_real
async def test_computed_names_of_grouped_devices_and_main_charger(
    hass, config_entry, platform_cloud
):
    """Core composes names from the device and independent entity names."""
    responses, _, unexpected = platform_cloud
    inverter_serials = ("INV-A", "INV-B")
    battery_names = {"BAT-A": "Rack left", "BAT-B": None}
    responses["devices_inventory"]["result"].append(
        {
            "type": "encharge",
            "devices": [{"serial_number": serial} for serial in battery_names],
        }
    )
    responses["battery_site_settings"] = {"data": {"hasEncharge": True}}
    responses["battery_status"] = {
        "storages": [
            {"serial_number": serial, "name": name, "current_charge": 70}
            for serial, name in battery_names.items()
        ]
    }
    responses["inverters_inventory"] = {
        "inverters": [{"serial_number": serial} for serial in inverter_serials],
        "total": len(inverter_serials),
    }
    responses["system_dashboard_master_data"] = {}
    responses["system_dashboard_data_columns"] = {}
    hass.config_entries.async_update_entry(
        config_entry,
        data={
            **config_entry.data,
            CONF_SELECTED_TYPE_KEYS: ["envoy", "encharge", "microinverter", "iqevse"],
        },
        options={
            **config_entry.options,
            OPT_MICROINVERTER_LIFETIME_ENERGY_ENABLED: True,
        },
    )

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await _finish_startup(hass, config_entry)
    registry = er.async_get(hass)
    entries = {
        entry.unique_id: entry
        for entry in er.async_entries_for_config_entry(registry, config_entry.entry_id)
    }
    site = config_entry.runtime_data.coordinator.site_id

    batteries = [
        entries[f"enphase_ev_site_{site}_battery_{serial}_charge_level"]
        for serial in battery_names
    ]
    assert len({entry.device_id for entry in batteries}) == 1
    assert [er.async_get_full_entity_name(hass, entry) for entry in batteries] == [
        "IQ Battery Rack left",
        "IQ Battery BAT-B",
    ]
    inverters = [
        entries[f"enphase_ev_inverter_{serial}_lifetime_energy"]
        for serial in inverter_serials
    ]
    assert len({entry.device_id for entry in inverters}) == 1
    assert [er.async_get_full_entity_name(hass, entry) for entry in inverters] == [
        "IQ Microinverters INV-A Lifetime Energy",
        "IQ Microinverters INV-B Lifetime Energy",
    ]

    charger = entries[f"enphase_ev_{RANDOM_SERIAL}_charging_switch"]
    assert charger.original_name is None
    assert er.async_get_full_entity_name(hass, charger) == "Garage EV"
    dr.async_get(hass).async_update_device(
        charger.device_id, name_by_user="Driveway EV"
    )
    assert er.async_get_full_entity_name(hass, charger) == "Driveway EV"
    assert registry.async_get_entity_id("switch", "enphase_ev", charger.unique_id) == (
        charger.entity_id
    )
    assert unexpected == [], ", ".join(unexpected)


@pytest.mark.session_history_real
@pytest.mark.parametrize("site_only", [False, True])
async def test_real_platform_setup_reload_and_unload(
    hass, config_entry, platform_cloud, site_only, freezer, monkeypatch
):
    responses, calls, unexpected = platform_cloud
    hass.config_entries.async_update_entry(
        config_entry,
        data={
            **config_entry.data,
            CONF_SERIALS: [] if site_only else [RANDOM_SERIAL],
            CONF_SITE_ONLY: site_only,
            CONF_SELECTED_TYPE_KEYS: ["envoy"] if site_only else ["envoy", "iqevse"],
        },
    )
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await _finish_startup(hass, config_entry)
    assert unexpected == [], ", ".join(unexpected)
    assert config_entry.state is ConfigEntryState.LOADED
    registry = er.async_get(hass)
    entries = er.async_entries_for_config_entry(registry, config_entry.entry_id)
    power = next(
        e for e in entries if e.unique_id.endswith("_current_production_power")
    )
    assert hass.states.get(power.entity_id).state == "unknown"
    # A production average needs two energy observations. Exercise the actual
    # acquisition and platforms while get_latest_power remains at 1250 W.
    freezer.tick(timedelta(minutes=15))
    responses["lifetime_energy"]["production"] = [1375]
    responses["lifetime_energy"]["last_report_date"] = dt_util.utcnow().timestamp()
    coord = config_entry.runtime_data.coordinator
    await coord.energy._async_refresh_site_energy(force=True)
    coord.async_set_updated_data(dict(coord.data))
    await hass.async_block_till_done()
    assert float(hass.states.get(power.entity_id).state) == 1500
    access = next(e for e in entries if e.unique_id.endswith("_account_access"))
    site_info = next(e for e in entries if e.unique_id.endswith("_site_information"))
    access_state = hass.states.get(access.entity_id)
    assert access_state.state == "installer"
    assert access_state.attributes["administrator"] is False
    assert access_state.attributes["installer"] is True
    assert access_state.attributes["owner"] is True
    info_state = hass.states.get(site_info.entity_id)
    assert info_state.attributes["timezone"] == "Australia/Melbourne"
    assert info_state.attributes["country"] == "AU"
    assert info_state.attributes["currency"] == "AUD"
    assert dr.async_get(hass).async_get(access.device_id).sw_version is None

    assert bool([e for e in entries if RANDOM_SERIAL in e.unique_id]) is not site_only
    if not site_only:
        assert hass.states.get("binary_sensor.garage_ev_charging").state == "off"
        calls["get_schedules"].assert_awaited()
    else:
        calls["status"].assert_not_awaited()

    registry.async_update_entity(power.entity_id, name="Roof production")
    identities = {e.unique_id: (e.entity_id, e.device_id) for e in entries}
    old = config_entry.runtime_data
    old_session = old.coordinator.client._cookie_header_session
    # Exercise the real topology option listener and its snapshot handoff.
    hass.config_entries.async_update_entry(
        config_entry, options={**config_entry.options, OPT_WEATHER_ENABLED: True}
    )
    await hass.async_block_till_done()
    await _finish_startup(hass, config_entry)
    current = config_entry.runtime_data
    assert current.coordinator is not old.coordinator
    assert old_session.closed
    assert not current.coordinator.client._cookie_header_session.closed
    assert registry.async_get(power.entity_id).name == "Roof production"
    restored = {
        e.unique_id: (e.entity_id, e.device_id)
        for e in er.async_entries_for_config_entry(registry, config_entry.entry_id)
    }
    # EVSE flag discovery reads site settings during initial startup. Gateway-only
    # sites learn about battery absence on reload and remove provisional controls.
    site = current.coordinator.site_id
    unsupported = {
        f"enphase_ev_site_{site}_storm_guard",
        f"enphase_ev_site_{site}_system_profile",
    }
    provisional = unsupported if site_only else set()
    assert identities.keys() & unsupported == provisional
    assert restored.keys().isdisjoint(unsupported)
    assert identities.keys() - restored.keys() == provisional
    for key in identities.keys() - unsupported:
        assert restored[key] == identities[key], key
    assert float(hass.states.get(power.entity_id).state) == 1500

    before = calls["lifetime_energy"].await_count
    responses["latest_power"]["value"] = 248
    responses["lifetime_energy"]["production"] = [2000]
    responses["lifetime_energy"]["last_report_date"] += 900
    responses["status"]["evChargerData"][0]["charging"] = True
    responses["status"]["evChargerData"][0]["connectorStatusType"] = "CHARGING"
    power_changed = asyncio.Event()

    @callback
    def on_state(event):
        state = event.data.get("new_state")
        if (
            state is not None
            and state.entity_id == power.entity_id
            and state.state == "2500"
        ):
            power_changed.set()

    unsubscribe = hass.bus.async_listen("state_changed", on_state)
    try:
        freezer.tick(timedelta(minutes=16))
        async_fire_time_changed(hass, dt_util.utcnow())
        await asyncio.wait_for(power_changed.wait(), 5)
        await hass.async_block_till_done()
    finally:
        unsubscribe()
    assert unexpected == [], ", ".join(unexpected)
    assert calls["lifetime_energy"].await_count > before
    assert float(hass.states.get(power.entity_id).state) == 2500
    if not site_only:
        assert hass.states.get("binary_sensor.garage_ev_charging").state == "on"

    restart = None
    if not site_only:
        responses.update(
            {
                "stop_charging": {"status": "ok"},
                "start_charging": {"status": "ok"},
                "start_live_stream": {"status": "ok", "duration_s": 90},
                "stop_live_stream": {"status": "ok"},
            }
        )
        sleeping = asyncio.Event()

        async def restart_delay(_seconds):
            sleeping.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(
            "custom_components.enphase_ev.evse_runtime.asyncio",
            SimpleNamespace(**(vars(asyncio) | {"sleep": restart_delay})),
        )
        current.coordinator.schedule_amp_restart(RANDOM_SERIAL, delay=30)
        restart = current.coordinator._amp_restart_tasks[RANDOM_SERIAL]
        await asyncio.wait_for(sleeping.wait(), 5)
        calls["stop_charging"].assert_awaited_once_with(RANDOM_SERIAL, on_dispatch=ANY)
        calls["start_charging"].assert_not_awaited()

    session = current.coordinator.client._cookie_header_session
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()
    assert session.closed
    if restart is not None:
        assert restart.cancelled()
        assert current.coordinator._amp_restart_tasks == {}
        calls["start_charging"].assert_not_awaited()
    assert config_entry.state is ConfigEntryState.NOT_LOADED
    assert getattr(config_entry, "runtime_data", None) is None
    # HA retains a registry placeholder for unloaded entities.
    assert hass.states.get(power.entity_id).state == "unavailable"
    assert registry.async_get(power.entity_id).name == "Roof production"
    call_counts = {name: call.await_count for name, call in calls.items()}
    freezer.tick(timedelta(minutes=16))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert {name: call.await_count for name, call in calls.items()} == call_counts
    assert unexpected == [], ", ".join(unexpected)


@pytest.mark.parametrize("connected", [True, False])
@pytest.mark.parametrize("change", ["failure", "duplicate"])
async def test_gateway_connectivity_publishes_summary_invalidity_and_recovery(
    hass, config_entry, platform_cloud, monkeypatch, connected, change
):
    """An unchanged charger must publish invalid summary evidence immediately."""
    responses, calls, unexpected = platform_cloud
    hass.config_entries.async_update_entry(
        config_entry,
        data={**config_entry.data, CONF_SELECTED_TYPE_KEYS: ["envoy", "iqevse"]},
    )
    responses["summary_v2"] = [
        {
            "serialNumber": RANDOM_SERIAL,
            "isLocallyConnected": connected,
            "lastReportedAt": (dt_util.utcnow() - timedelta(hours=1)).isoformat(),
        }
    ]
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await _finish_startup(hass, config_entry)
    coord = config_entry.runtime_data.coordinator
    # Exercise the normal coordinator refresh/HA equality path. Force only the
    # optional summary acquisition; keep its cache so a failure reuses payload.
    monkeypatch.setattr(coord.summary, "prepare_refresh", lambda **_: True)
    await coord.async_refresh()
    await hass.async_block_till_done()
    registry = er.async_get(hass)
    sensor_id = registry.async_get_entity_id(
        "binary_sensor", "enphase_ev", f"enphase_ev_{RANDOM_SERIAL}_gateway_connected"
    )
    assert sensor_id is not None
    assert coord.always_update is False
    expected_state = "on" if connected else "off"
    assert hass.states.get(sensor_id).state == expected_state
    previous_data = deepcopy(dict(coord.data))
    publications = []
    summary_response = calls["summary_v2"].side_effect
    unsubscribe = coord.async_add_listener(lambda: publications.append(True))
    try:
        if change == "failure":
            calls["summary_v2"].side_effect = RuntimeError("Summary unavailable")
        else:
            responses["summary_v2"] *= 2
        await coord.async_refresh()
        await hass.async_block_till_done()
        assert coord.last_update_success
        expected_data = deepcopy(previous_data)
        if change == "failure":
            last_report = EVSE_SUMMARY_READ_FIELDS["last_reported_at"]
            expected_data[RANDOM_SERIAL].pop(last_report.live_value)
        assert dict(coord.data) == expected_data
        assert coord.summary.diagnostics()["using_stale"] is (change == "failure")
        assert hass.states.get(sensor_id).state == "unknown"
        assert len(publications) == 1

        # Retry/backoff counters alone must not generate duplicate publications.
        await coord.async_refresh()
        await hass.async_block_till_done()
        assert len(publications) == 1

        # Simulate expiry of the existing retry deadline without changing either
        # the cloud payload or the sensor's source timestamps.
        monkeypatch.setitem(coord.summary._state, "backoff_until", None)
        calls["summary_v2"].side_effect = summary_response
        responses["summary_v2"] = responses["summary_v2"][:1]
        await coord.async_refresh()
        await hass.async_block_till_done()
        assert dict(coord.data) == previous_data
        assert hass.states.get(sensor_id).state == expected_state
        assert len(publications) == 2
        await coord.async_refresh()
        await hass.async_block_till_done()
        assert len(publications) == 2

        received = hass.states.get(sensor_id).attributes["telemetry_received_at"]
        next_receipt = received + timedelta(minutes=1)
        monkeypatch.setattr(
            "custom_components.enphase_ev.summary.dt_util",
            SimpleNamespace(utcnow=lambda: next_receipt),
        )
        await coord.async_refresh()
        await hass.async_block_till_done()
        assert hass.states.get(sensor_id).state == expected_state
        assert (
            hass.states.get(sensor_id).attributes["telemetry_received_at"]
            == next_receipt
        )
        assert len(publications) == 3

        # Cache hits keep the actual receipt timestamp and cause no publication.
        monkeypatch.setattr(coord.summary, "prepare_refresh", lambda **_: False)
        summary_calls = calls["summary_v2"].await_count
        await coord.async_refresh()
        await hass.async_block_till_done()
        assert calls["summary_v2"].await_count == summary_calls
        assert (
            hass.states.get(sensor_id).attributes["telemetry_received_at"]
            == next_receipt
        )
        assert len(publications) == 3
        assert unexpected == []
    finally:
        unsubscribe()
        assert await hass.config_entries.async_unload(config_entry.entry_id)
        await hass.async_block_till_done()


async def test_cold_setup_retries_after_enphase_rate_limit(
    hass, config_entry, platform_cloud, freezer
):
    """Let Core schedule a second setup at the first refresh's retry deadline."""
    _, calls, unexpected = platform_cloud
    hass.config_entries.async_update_entry(
        config_entry, data={**config_entry.data, CONF_SELECTED_TYPE_KEYS: ["iqevse"]}
    )
    status = calls["status"]
    healthy_status = status.side_effect
    status_url = URL("https://enphase.example.test/evse/status")
    status.side_effect = ClientResponseError(
        RequestInfo(status_url, "GET", {}, status_url),
        (),
        status=429,
        headers={"Retry-After": "1200"},
    )

    assert not await hass.config_entries.async_setup(config_entry.entry_id)
    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    assert getattr(config_entry, "runtime_data", None) is None
    status.assert_awaited_once()

    status.side_effect = healthy_status
    freezer.tick(timedelta(seconds=1199))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    status.assert_awaited_once()

    loaded = asyncio.Event()

    @callback
    def signal_loaded():
        if config_entry.state is ConfigEntryState.LOADED:
            loaded.set()

    unsubscribe = config_entry.async_on_state_change(signal_loaded)
    try:
        freezer.tick(timedelta(seconds=2))
        async_fire_time_changed(hass, dt_util.utcnow())
        await asyncio.wait_for(loaded.wait(), timeout=5)
    finally:
        unsubscribe()

    assert config_entry.state is ConfigEntryState.LOADED
    await _finish_startup(hass, config_entry)
    assert status.await_count == 2
    assert unexpected == []
    assert await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.parametrize(
    ("enabled_mode", "sensor_state", "select_state", "source"),
    [
        ("scheduledCharging", "SCHEDULED_CHARGING", "Scheduled", "scheduler_endpoint"),
        ("manualCharging", "MANUAL_CHARGING", "Manual", "scheduler_endpoint"),
        ("smartCharging", "SMART_CHARGING", "Smart", "scheduler_endpoint"),
        ("greenCharging", "GREEN_CHARGING", "Green", "scheduler_endpoint"),
        (None, "GREEN_CHARGING", "unknown", "schedule_type_fallback"),
    ],
)
async def test_charge_mode_preference_refresh_reaches_both_entities(
    hass,
    config_entry,
    platform_cloud,
    freezer,
    monkeypatch,
    enabled_mode,
    sensor_state,
    select_state,
    source,
):
    """Recheck scheduler preference when status only describes the policy window."""
    responses, calls, unexpected = platform_cloud
    hass.config_entries.async_update_entry(
        config_entry,
        data={**config_entry.data, CONF_SELECTED_TYPE_KEYS: ["envoy", "iqevse"]},
    )
    charger = responses["status"]["evChargerData"][0]
    charger["mode"] = 1
    responses["get_schedules"]["slots"] = [
        {
            "id": "slot-1",
            "startTime": "08:00:00",
            "endTime": "09:30:00",
            "days": [1, 3, 5],
            "scheduleType": "CUSTOM",
            "enabled": True,
            "chargingLevelAmp": 24,
        }
    ]
    modes = {
        "smartCharging": {"enabled": True, "chargingMode": "SMART_CHARGING"},
        "scheduledCharging": {"enabled": False, "chargingMode": "SCHEDULED_CHARGING"},
        "manualCharging": {"enabled": False, "chargingMode": "MANUAL_CHARGING"},
    }

    async def scheduler_response(method, url, **_kwargs):
        assert method == "GET"
        assert url.endswith(f"/{RANDOM_SERIAL}/preference")
        return {"data": {"modes": deepcopy(modes)}}

    preference_requests = AsyncMock(side_effect=scheduler_response)
    monkeypatch.setattr(EnphaseEVClient, "charge_mode", evse_surface.charge_mode)
    monkeypatch.setattr(EnphaseEVClient, "_json", preference_requests)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    try:
        await _finish_startup(hass, config_entry)
        coordinator = config_entry.runtime_data.coordinator
        assert coordinator.schedule_sync.get_slot(RANDOM_SERIAL, "slot-1")["enabled"]
        registry = er.async_get(hass)
        sensor_id = registry.async_get_entity_id(
            "sensor", "enphase_ev", f"enphase_ev_{RANDOM_SERIAL}_charge_mode"
        )
        select_id = registry.async_get_entity_id(
            "select", "enphase_ev", f"enphase_ev_{RANDOM_SERIAL}_charge_mode_select"
        )
        assert sensor_id is not None
        assert select_id is not None
        assert hass.states.get(sensor_id).state == "SMART_CHARGING"
        assert hass.states.get(select_id).state == "Smart"

        # This status window is independent of which scheduler preference is enabled.
        charger["sch_d"] = {"status": 1, "info": [{"type": "greencharging"}]}
        if enabled_mode == "greenCharging":
            modes["greenCharging"] = {"chargingMode": "GREEN_CHARGING"}
        for key, mode in modes.items():
            mode["enabled"] = key == enabled_mode
        previous_reads = preference_requests.await_count
        previous_status_reads = calls["status"].await_count
        freezer.tick(timedelta(minutes=6))
        await coordinator.async_refresh()
        await hass.async_block_till_done()

        assert calls["status"].await_count == previous_status_reads + 1
        snapshot = coordinator.data[RANDOM_SERIAL]
        assert snapshot["charge_mode_source"] == "explicit_status"
        assert (
            hass.states.get(sensor_id).state,
            hass.states.get(select_id).state,
            snapshot["charge_mode_pref_source"],
        ) == (sensor_state, select_state, source)
        assert preference_requests.await_count == previous_reads + 1
        calls["set_charge_mode"].assert_not_awaited()
        calls["patch_schedules"].assert_not_awaited()
        assert unexpected == []
    finally:
        assert await hass.config_entries.async_unload(config_entry.entry_id)
        await hass.async_block_till_done()


@pytest.mark.session_history_real
async def test_overdue_reserve_repair_opens_on_coordinator_refresh(
    hass, config_entry, platform_cloud, freezer
):
    responses, calls, unexpected = platform_cloud
    hass.config_entries.async_update_entry(
        config_entry,
        data={
            **config_entry.data,
            CONF_SELECTED_TYPE_KEYS: ["envoy", "encharge"],
            CONF_SERIALS: [],
            CONF_SITE_ONLY: True,
        },
    )
    responses["devices_inventory"]["result"].append(
        {"type": "encharge", "devices": [{"serial_number": "BAT-A"}]}
    )
    responses["battery_site_settings"] = {
        "data": {
            "hasEncharge": True,
            "showBatteryBackupPercentage": True,
            "userDetails": {"isOwner": True},
        }
    }
    responses["storm_guard_profile"] = {
        "data": {"profile": "self-consumption", "batteryBackupPercentage": 20}
    }
    responses["battery_status"] = {
        "storages": [
            {
                "serial_number": "BAT-A",
                "current_charge": 90,
                "battery_mode": "Self-Consumption",
                "last_report": dt_util.utcnow().timestamp(),
            }
        ]
    }
    responses["set_battery_settings_compat"] = {}
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    try:
        await _finish_startup(hass, config_entry)
        coord = config_entry.runtime_data.coordinator
        reserve_id = er.async_get(hass).async_get_entity_id(
            "number", DOMAIN, f"{DOMAIN}_site_{coord.site_id}_battery_reserve"
        )
        assert reserve_id is not None
        assert float(hass.states.get(reserve_id).state) == 20
        responses["storm_guard_profile"]["data"].pop("batteryBackupPercentage")
        responses["battery_settings_details"] = {
            "data": {"profile": "self-consumption", "batteryBackupPercentage": 30}
        }
        await hass.services.async_call(
            "number", "set_value", {"entity_id": reserve_id, "value": 30}, blocking=True
        )

        issue_id = f"{ISSUE_BATTERY_PROFILE_PENDING}_{config_entry.entry_id.lower()}"
        registry = ir.async_get(hass)
        assert registry.async_get_issue(DOMAIN, issue_id) is None
        freezer.tick(timedelta(seconds=601))
        responses["battery_status"]["storages"][0][
            "last_report"
        ] = dt_util.utcnow().timestamp()
        await coord.async_refresh()
        await hass.async_block_till_done()

        assert registry.async_get_issue(DOMAIN, issue_id) is not None
        assert float(hass.states.get(reserve_id).state) == 20
        calls["set_battery_settings_compat"].assert_awaited_once_with(
            {"batteryBackupPercentage": 30},
            merged_payload=True,
            strip_devices=True,
            on_accepted_profile=ANY,
            validate_payload=ANY,
        )
        assert unexpected == []
    finally:
        assert await hass.config_entries.async_unload(config_entry.entry_id)
        await hass.async_block_till_done()


@pytest.mark.session_history_real
async def test_coordinator_suppresses_profile_mismatch_during_storm_alert(
    hass, config_entry, platform_cloud, freezer
):
    """Check the repair during normal polling on a charger-only selection."""
    responses, calls, unexpected = platform_cloud
    hass.config_entries.async_update_entry(
        config_entry,
        data={**config_entry.data, CONF_SELECTED_TYPE_KEYS: ["iqevse"]},
    )
    responses["devices_inventory"]["result"].append(
        {"type": "encharge", "devices": [{"serial_number": "BAT-A"}]}
    )
    responses["battery_site_settings"] = {
        "data": {"hasEncharge": True, "userDetails": {"isOwner": True}}
    }
    responses["battery_status"] = {
        "storages": [{"serial_number": "BAT-A", "battery_mode": "Self-Consumption"}]
    }
    responses["storm_guard_profile"] = {"data": {"profile": "backup_only"}}
    responses["storm_guard_alert"] = {"stormAlerts": [{"id": "a", "status": "active"}]}

    async def advance_refresh(coord):
        freezer.tick(timedelta(minutes=5, seconds=1))
        await coord.async_refresh()
        await hass.async_block_till_done()
        assert coord.last_update_success

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    try:
        await _finish_startup(hass, config_entry)
        coord = config_entry.runtime_data.coordinator
        mismatch = coord.battery_runtime.profile_mismatch
        registry = ir.async_get(hass)
        for _ in range(3):
            await advance_refresh(coord)
            assert coord.storm_alert_active is True
            assert mismatch.configured == "backup_only"
            assert mismatch.live == "self-consumption"
            assert registry.async_get_issue(DOMAIN, mismatch.issue_id) is None

        responses["storm_guard_alert"] = {"stormAlerts": []}
        await advance_refresh(coord)
        assert coord.storm_alert_active is False
        assert registry.async_get_issue(DOMAIN, mismatch.issue_id) is None
        await advance_refresh(coord)
        assert registry.async_get_issue(DOMAIN, mismatch.issue_id) is None
        await advance_refresh(coord)
        assert registry.async_get_issue(DOMAIN, mismatch.issue_id) is not None
        calls["set_battery_profile"].assert_not_awaited()
        assert unexpected == []
    finally:
        assert await hass.config_entries.async_unload(config_entry.entry_id)
        await hass.async_block_till_done()


@pytest.mark.session_history_real
@pytest.mark.parametrize(
    "outcome",
    [
        "recovered",
        "pending",
        "rate_limited",
        "status_failed",
        "different_live",
        "stale",
        "empty_storage",
        "queued_work",
        "cooldown",
    ],
)
async def test_storm_guard_stuck_profile_warning_through_repairs(
    hass,
    config_entry,
    platform_cloud,
    freezer,
    hass_client,
    hass_ws_client,
    hass_owner_user,
    outcome,
):
    """Expose the warning and handle Check again through Home Assistant Repairs."""
    responses, calls, unexpected = platform_cloud
    hass.config_entries.async_update_entry(
        config_entry,
        data={
            **config_entry.data,
            CONF_SELECTED_TYPE_KEYS: ["envoy", "encharge", "iqevse"],
        },
    )
    responses["devices_inventory"]["result"].append(
        {"type": "encharge", "devices": [{"serial_number": "BAT-A"}]}
    )
    responses["battery_site_settings"] = {
        "data": {"hasEncharge": True, "userDetails": {"isOwner": True}}
    }
    responses["battery_status"] = {
        "storages": [
            {
                "serial_number": "BAT-A",
                "current_charge": 90,
                "battery_mode": "Self-Consumption",
                "last_report": dt_util.utcnow().timestamp(),
            }
        ]
    }
    responses["storm_guard_profile"] = {
        "data": {
            "profile": "backup_only",
            "batteryBackupPercentage": 100,
            "siteProfileStatus": "PROFILE_SWITCH_PENDING",
            "systemTask": True,
            "requestedConfig": {},
            "requestedConfigMqtt": {},
        }
    }
    advisory_id = "test-private-advisory-id"
    responses["storm_guard_alert"] = {
        "stormAlerts": [
            {
                "id": advisory_id,
                "status": "opted-out",
                "endTime": (dt_util.utcnow() + timedelta(hours=2)).timestamp() * 1000,
            }
        ],
        "criticalAlertActive": False,
    }

    assert await async_setup_component(hass, "http", {})
    assert await async_setup_component(hass, "repairs", {})
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await _finish_startup(hass, config_entry)
    coord = config_entry.runtime_data.coordinator
    issue_id = f"storm_guard_stuck_profile_{config_entry.entry_id}"
    registry = ir.async_get(hass)
    assert registry.async_get_issue(DOMAIN, issue_id) is None
    for _ in range(7):
        freezer.tick(timedelta(minutes=5, seconds=1))
        responses["battery_status"]["storages"][0][
            "last_report"
        ] = dt_util.utcnow().timestamp()
        await coord.async_refresh()
        await hass.async_block_till_done()

    entities = er.async_get(hass)
    profile_id = entities.async_get_entity_id(
        "select", DOMAIN, f"{DOMAIN}_site_{coord.site_id}_system_profile"
    )
    reserve_id = entities.async_get_entity_id(
        "number", DOMAIN, f"{DOMAIN}_site_{coord.site_id}_battery_reserve"
    )
    assert hass.states.get(profile_id).state == STATE_UNAVAILABLE
    assert hass.states.get(reserve_id).state == STATE_UNAVAILABLE

    diagnostics = await async_get_config_entry_diagnostics(hass, config_entry)
    metrics = diagnostics["coordinator"]["site_metrics"]
    assert metrics["storm_guard_stuck_profile"] == {
        "profile_matches": True,
        "live_self_consumption": True,
        "fresh_opt_out": True,
        "repair_reported": True,
    }
    assert diagnostics["entry_data"][CONF_EAUTH] == "**REDACTED**"
    assert advisory_id not in repr(diagnostics)

    refresh_token = await hass.auth.async_create_refresh_token(
        hass_owner_user, client_id="http://localhost"
    )
    access_token = hass.auth.async_create_access_token(refresh_token)
    client = await hass_ws_client(hass, access_token)
    try:
        http_client = await hass_client(access_token)
        await client.send_json({"id": 1, "type": "repairs/list_issues"})
        result = await client.receive_json()
        assert result["success"]
        issues = result["result"]["issues"]
        matching = [issue for issue in issues if issue["issue_id"] == issue_id]
        assert len(matching) == 1
        (issue,) = matching
        assert issue["severity"] == "warning"
        assert issue["is_fixable"] is True
        assert issue["translation_key"] == "storm_guard_stuck_profile"
        assert issue["translation_placeholders"] == {"site_id": coord.site_id}
        assert registry.async_get_issue(DOMAIN, issue_id).config_entry_id == (
            config_entry.entry_id
        )
        assert not any(
            item["translation_key"] == "battery_profile_mismatch" for item in issues
        )

        fix_url = "/api/repairs/issues/fix"
        response = await http_client.post(
            fix_url, json={"handler": DOMAIN, "issue_id": issue_id}
        )
        assert response.status == HTTPStatus.OK
        flow = await response.json()
        assert flow["type"] == FlowResultType.MENU
        assert flow["step_id"] == "init"
        assert flow["menu_options"] == ["check_again"]
        assert flow["description_placeholders"] == {"site_id": coord.site_id}
        check_url = f"{fix_url}/{flow['flow_id']}"

        profile_read = calls["storm_guard_profile"]
        live_read = calls["battery_status"]
        profile_read.reset_mock()
        live_read.reset_mock()
        calls["storm_guard_alert"].reset_mock()

        rate_limit = ClientResponseError(
            RequestInfo(
                URL("https://example.com"), "GET", {}, URL("https://example.com")
            ),
            (),
            status=429,
            headers={"Retry-After": "180"},
        )
        if outcome in {"recovered", "status_failed", "different_live"}:
            responses["storm_guard_profile"] = {
                "data": {
                    "profile": "self-consumption",
                    "batteryBackupPercentage": 20,
                    "siteProfileStatus": "READY",
                    "systemTask": False,
                }
            }
        if outcome == "rate_limited":
            profile_read.side_effect = rate_limit
        elif outcome == "status_failed":
            live_read.side_effect = TimeoutError
        elif outcome == "different_live":
            responses["battery_status"]["storages"][0]["battery_mode"] = "Full Backup"
        elif outcome == "stale":
            responses["battery_status"]["storages"][0]["last_report"] = (
                dt_util.utcnow() - timedelta(minutes=11)
            ).timestamp()
        elif outcome == "empty_storage":
            responses["battery_status"] = {"storages": []}
        elif outcome == "queued_work":
            responses["storm_guard_profile"]["data"]["requestedConfigMqtt"] = {
                "pendingGateways": ["test-gateway"]
            }
        elif outcome == "cooldown":
            coord.note_endpoint_family_failure("storm_guard", rate_limit)

        response = await http_client.post(
            check_url, json={"next_step_id": "check_again"}
        )
        assert response.status == HTTPStatus.OK
        flow = await response.json()
        await hass.async_block_till_done()
        if outcome == "recovered":
            assert flow["type"] == FlowResultType.CREATE_ENTRY
            assert hass.states.get(profile_id).state == "Self-Consumption"
            assert float(hass.states.get(reserve_id).state) == 20
        else:
            assert flow["type"] == FlowResultType.MENU
            assert flow["step_id"] == (
                "pending" if outcome == "pending" else "check_failed"
            )
            assert flow["menu_options"] == ["check_again"]
            assert coord.battery_system_task is True
            assert hass.states.get(profile_id).state == STATE_UNAVAILABLE
            assert hass.states.get(reserve_id).state == STATE_UNAVAILABLE
            response = await http_client.get(check_url)
            assert response.status == HTTPStatus.OK
            assert await response.json() == flow
        assert profile_read.await_count == (0 if outcome == "cooldown" else 1)
        assert live_read.await_count == (
            0 if outcome in {"cooldown", "rate_limited"} else 1
        )
        calls["storm_guard_alert"].assert_not_awaited()

        if outcome == "rate_limited":
            profile_read.reset_mock()
            response = await http_client.post(
                check_url, json={"next_step_id": "check_again"}
            )
            assert response.status == HTTPStatus.OK
            flow = await response.json()
            assert flow["step_id"] == "check_failed"
            profile_read.assert_not_awaited()

        if outcome == "status_failed":
            coord.sync_battery_profile_pending_issue()
        await client.send_json({"id": 2, "type": "repairs/list_issues"})
        result = await client.receive_json()
        assert result["success"]
        assert any(
            item["issue_id"] == issue_id for item in result["result"]["issues"]
        ) is (outcome != "recovered")
        calls["set_battery_profile"].assert_not_awaited()
        calls["set_battery_settings"].assert_not_awaited()
        assert unexpected == [], ", ".join(unexpected)
    finally:
        await client.close()
        await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.parametrize("metered", [True, False])
async def test_battery_free_live_power_discovery_and_mqtt(
    hass, config_entry, platform_cloud, monkeypatch, metered
):
    responses, _, unexpected = platform_cloud
    # Unrestricted device selection also probes the HEMS inventory.
    responses["hems_devices"] = {}
    lifetime = responses["lifetime_energy"]
    if metered:
        lifetime.update({"import": [1000], "export": [0]})
    else:
        lifetime.pop("consumption")
    hass.config_entries.async_update_entry(
        config_entry,
        data={
            **config_entry.data,
            CONF_INCLUDE_INVERTERS: False,
            CONF_SERIALS: [],
            CONF_SITE_ONLY: True,
        },
        options={**config_entry.options, OPT_MQTT_READINGS_ENABLED: True},
    )

    async def sample(client, _gateway, **kwargs):
        # Proto3 omits zero watts in a present meter.
        payload = (
            b"\x1a\x06\x0a\x00\x1a\x00\x22\x00" if metered else b"\x1a\x02\x0a\x00"
        )
        return client._decode_live_status_frame(payload)

    monkeypatch.setattr(EnphaseEVClient, "read_live_power_sample", sample)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    try:
        await _finish_startup(hass, config_entry)
        runtime = config_entry.runtime_data
        registry = er.async_get(hass)
        switch = registry.async_get_entity_id(
            "switch", DOMAIN, f"{DOMAIN}_site_{runtime.coordinator.site_id}_live_power"
        )
        assert switch
        assert runtime.live_status.sensors_ready
        await asyncio.wait_for(runtime.live_status._sample_task, 5)
        state = hass.states.get(switch)
        assert state.state == "off"
        readings = state.attributes["power_entities"]
        assert set(readings) == (
            {"solar_w", "home_w", "grid_w"} if metered else {"solar_w"}
        )
        for entity_id in readings.values():
            assert hass.states.get(entity_id).attributes["source"] == "mqtt_sample"
        # Settings can confirm a battery before inventory gains its device.
        coord = runtime.coordinator
        coord._battery_has_encharge = None
        coord.async_set_updated_data(dict(coord.data))
        assert runtime.live_status.sensors_ready
        coord._battery_has_encharge = True
        coord.async_set_updated_data(dict(coord.data))
        assert not runtime.live_status.sensors_ready
        assert runtime.live_status.snapshot is None
        assert "battery_w" in coord.client.live_power_fields
        assert not unexpected
    finally:
        await hass.config_entries.async_unload(config_entry.entry_id)
