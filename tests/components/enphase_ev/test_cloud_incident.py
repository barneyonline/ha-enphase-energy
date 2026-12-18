"""Outage, recovery and frozen source regressions."""

import asyncio
import time
from datetime import timedelta
from types import SimpleNamespace
from dataclasses import replace
from unittest.mock import AsyncMock

from homeassistant.util import dt as dt_util

from custom_components.enphase_ev.binary_sensor import (
    SiteActiveSystemEventsBinarySensor,
)
from custom_components.enphase_ev.cloud_incident import stale_sources
from custom_components.enphase_ev.const import OPT_DEGRADED_SERVICE_REPAIR_ISSUES
from custom_components.enphase_ev.refresh_plan import build_followup_plan
from custom_components.enphase_ev.sensor import EnphaseSiteServiceStatusSensor
from custom_components.enphase_ev.sensor_site_energy import (
    EnphaseDirectionalBatteryEnergySensor,
)

from .test_grid_profile_restart import _activation_error


async def test_correlated_outage_recovery(
    coordinator_factory, monkeypatch, mock_issue_registry
):
    coord = coordinator_factory(serials=[])
    now = dt_util.utcnow()
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    coord.config_entry = SimpleNamespace(
        options={OPT_DEGRADED_SERVICE_REPAIR_ISSUES: True}, entry_id="test"
    )
    monkeypatch.setattr(coord, "_async_update_data_impl", AsyncMock(return_value={}))
    observe = coord.async_refresh

    def status():
        return EnphaseSiteServiceStatusSensor(coord)

    families = [
        "battery_settings",
        "battery_status",
        "system_events",
        "grid_mode_status",
    ]
    for family in families[:-1]:
        coord.note_endpoint_family_failure(family, _activation_error(503))
    await observe()
    assert status().native_value == "degraded"
    coord.note_endpoint_family_failure(families[-1], TimeoutError())
    await observe()
    sensor = status()
    assert sensor.native_value == "outage"
    assert sensor.icon == "mdi:cloud-off-outline"
    attrs = sensor.extra_state_attributes
    assert attrs["outage_started_utc"] == now.isoformat()
    assert attrs["next_retry_utc"] == min(attrs["retry_schedule"].values())
    mock_issue_registry.deleted.clear()
    now += timedelta(minutes=16)
    await observe()
    await observe()
    assert (
        len(
            [
                i
                for i in mock_issue_registry.created
                if i[2]["translation_key"] == "cloud_outage"
            ]
        )
        == 1
    )
    for family in families:
        coord.note_endpoint_family_failure(
            family, _activation_error(429, retry_after=120)
        )
    await observe()
    assert status().native_value == "outage"
    assert not any(i[1] == "cloud_outage_test" for i in mock_issue_registry.deleted)
    coord.note_endpoint_family_success("system_events")
    await observe()
    assert status().native_value == "recovering"
    assert status().icon == "mdi:cloud-sync"
    await observe()
    assert status().native_value == "recovering"
    for family in families:
        coord.note_endpoint_family_success(family)
    await observe()
    assert status().native_value == "ok"
    assert any(i[1] == "cloud_outage_test" for i in mock_issue_registry.deleted)


async def test_frozen_sources_and_mqtt(coordinator_factory, monkeypatch, hass):
    now = dt_util.utcnow()
    old = now - timedelta(hours=2)
    coord = coordinator_factory(data={"EVSE": {"last_reported_at": old.isoformat()}})
    coord._battery_status_payload = {"storages": [{"last_report": old.isoformat()}]}
    coord.energy._record_site_energy_source(old, "initial")
    coord.energy._record_site_energy_source(old, "unchanged")
    coord.current_power_runtime.replace_snapshot(sample_utc=old, w=0.0)
    coord.gateway_inventory_summary = lambda: {"latest_reported": old}
    coord.microinverter_inventory_summary = lambda: {"latest_reported": old}
    hass.states.async_set("sun.sun", "above_horizon")
    later = now + timedelta(hours=1)
    assert set(stale_sources(coord, later, coord.data)) == {
        "site_energy",
        "battery",
        "charger",
        "current_power",
        "gateway",
        "microinverters",
    }
    monkeypatch.setattr(type(coord), "mqtt_power_readings_available", True)
    assert "current_power" not in stale_sources(coord, later, coord.data)
    coord.include_inverters = False
    assert "microinverters" not in stale_sources(coord, later, coord.data)
    hass.states.async_set("sun.sun", "below_horizon")
    coord.observe_cloud_incident(coord.data)
    sensor = EnphaseSiteServiceStatusSensor(coord)
    assert sensor.native_value == "degraded"
    assert (
        sensor.extra_state_attributes["stale_sources"]["site_energy"] == old.isoformat()
    )
    coord.energy._record_site_energy_source(now, "advanced")
    assert "site_energy" not in stale_sources(coord, now, coord.data)


async def test_failed_event_read_unknown_and_bounded(coordinator_factory, monkeypatch):
    coord = coordinator_factory()
    sensor = SiteActiveSystemEventsBinarySensor(coord)
    runtime = coord.system_events_runtime
    await runtime.async_refresh()
    assert sensor.is_on is False
    timeout = asyncio.timeout

    def expire(seconds):
        assert seconds == 8
        return timeout(0)

    monkeypatch.setattr(asyncio, "timeout", expire)
    await coord.refresh_runner.async_run_refresh_call(
        "system_events_s",
        "system events",
        asyncio.Event().wait,
        endpoint_family="system_events",
    )
    assert sensor.is_on is None
    assert sensor.extra_state_attributes["using_cached_data"]
    monkeypatch.setattr(type(runtime), "problem_active", True)
    assert sensor.is_on is True


async def test_retry_budget_and_provider_deadline(coordinator_factory, monkeypatch):
    coord = coordinator_factory()
    families = ["battery_settings", "battery_schedules", "battery_status"]
    for family in families:
        monkeypatch.setattr(
            coord.battery_runtime, f"{family}_refresh_due", lambda: True
        )
        coord.note_endpoint_family_failure(family, TimeoutError())
        coord._endpoint_family_state(family).next_retry_mono = 0
    coord.cloud_incident = replace(coord.cloud_incident, phase="recovering")

    def planned():
        return [
            t.endpoint_family
            for stage in build_followup_plan(coord).stages
            for t in (*stage.parallel_tasks, *stage.ordered_tasks)
            if t.endpoint_family in families
        ]

    assert planned() == families
    for family in families:
        coord.note_endpoint_family_failure(family, TimeoutError())
        coord._endpoint_family_state(family).next_retry_mono = 0
    assert planned() == families[:2]
    coord.note_endpoint_family_success(families[0])
    assert planned() == families
    health = coord._endpoint_family_state("activation_grid_profile")
    health.support_state = "suppressed"
    for _ in range(8):
        coord.note_endpoint_family_failure(
            "activation_grid_profile", _activation_error(503)
        )
    assert health.support_state == "unknown"
    assert (health.next_retry_utc - dt_util.utcnow()).total_seconds() <= 900
    coord.note_endpoint_family_failure(
        "activation_grid_profile", _activation_error(503, retry_after=7200)
    )
    assert (health.next_retry_utc - dt_util.utcnow()).total_seconds() > 7190


async def test_directional_total_hold(coordinator_factory, monkeypatch):
    coord = coordinator_factory()
    coord.last_update_success = True
    monkeypatch.setattr(
        "custom_components.enphase_ev.sensor_site_energy.site_battery_device_available",
        lambda _: True,
    )
    sensor = EnphaseDirectionalBatteryEnergySensor(coord, "battery_grid")
    old = dt_util.utcnow() - timedelta(hours=1)
    coord.energy._record_site_energy_source(old, "initial")
    assert sensor.available and sensor.native_value is None
    assert "using_stale" not in sensor.extra_state_attributes
    assert "last_verified_utc" not in sensor.extra_state_attributes
    coord.energy.site_energy["battery_grid"] = {
        "last_report_date": old,
        "value_kwh": 1.25,
    }
    assert sensor.available and sensor.native_value == 1.25
    coord.energy.site_energy["battery_grid"][
        "last_report_date"
    ] = dt_util.utcnow() + timedelta(hours=1)
    assert not sensor.available
    coord.energy.site_energy.clear()
    assert sensor.available and sensor.native_value == 1.25
    assert sensor.extra_state_attributes["using_stale"]
    coord.energy._record_site_energy_source(dt_util.utcnow(), "advanced")
    assert sensor.available and sensor.native_value == 1.25
    assert sensor.extra_state_attributes["using_stale"]
    coord.energy._note_service_unavailable(TimeoutError())
    assert sensor.available and sensor.native_value == 1.25
    assert sensor.extra_state_attributes["using_stale"]


async def test_independent_sources_and_stale_settings(coordinator_factory):
    from custom_components.enphase_ev.sensor import EnphaseSystemProfileStatusSensor

    coord = coordinator_factory()
    coord.last_update_success = False
    coord.evse_status_health.available = False
    coord.energy._service_available = False
    coord.energy._service_backoff_ends_utc = dt_util.utcnow() + timedelta(minutes=5)
    coord.note_endpoint_family_failure("battery_settings", TimeoutError())
    coord.observe_cloud_incident(coord.data)
    sensor = EnphaseSiteServiceStatusSensor(coord)
    assert sensor.available and sensor.native_value == "outage"
    assert "site_energy" in sensor.extra_state_attributes["retry_schedule"]
    assert "cloud" in sensor.extra_state_attributes["degraded_services"]
    profile = EnphaseSystemProfileStatusSensor(coord)
    assert profile.extra_state_attributes["settings_last_success_utc"] is None
    coord.note_endpoint_family_success("battery_settings")
    assert "settings_stale" not in profile.extra_state_attributes
    coord.note_endpoint_family_failure("battery_settings", TimeoutError())
    assert profile.extra_state_attributes["settings_stale"]
    assert profile.extra_state_attributes["settings_last_success_utc"]


async def test_cache_hits_never_log_recovery(coordinator_factory, caplog):
    coord = coordinator_factory()
    family = "battery_settings"
    with caplog.at_level("INFO"):
        coord.note_endpoint_family_success(family)
        coord.note_endpoint_family_success(family)
        assert "battery_settings recovered" not in caplog.text
        coord.note_endpoint_family_failure(family, TimeoutError())
        coord._endpoint_family_state(family).next_retry_mono = 0
        assert coord.endpoint_family_should_run(family)
        coord.note_endpoint_family_failure(family, TimeoutError())
        assert caplog.text.count("battery_settings entered cooldown") == 1
        coord.note_endpoint_family_success(family)
        assert caplog.text.count("battery_settings recovered") == 1


async def test_partial_inventory_and_new_charger_rows(coordinator_factory, monkeypatch):
    from homeassistant.helpers.update_coordinator import UpdateFailed
    from dataclasses import FrozenInstanceError
    import pytest

    coord = coordinator_factory(serials=["EVSE"])
    now = dt_util.utcnow()
    old = now - timedelta(hours=2)
    coord.gateway_inventory_summary = lambda: (_ for _ in ()).throw(ValueError())
    coord.energy._record_site_energy_source(old, "initial")
    monkeypatch.setattr(
        coord,
        "_async_update_data_impl",
        AsyncMock(
            side_effect=[
                {"EVSE": {"last_reported_at": old.isoformat()}},
                {"EVSE": {"last_reported_at": now.isoformat()}},
                UpdateFailed("cloud temporarily unavailable"),
            ]
        ),
    )
    await coord.async_refresh()
    original = coord.cloud_incident
    assert dict(original.stale) == {
        "charger": old.isoformat(),
        "site_energy": old.isoformat(),
    }
    with pytest.raises(FrozenInstanceError):
        original.phase = "outage"
    await coord.async_refresh()
    assert "charger" not in dict(coord.cloud_incident.stale)
    assert "charger" in dict(original.stale)
    await coord.async_refresh()
    assert not coord.last_update_success
    assert (
        "cloud"
        in EnphaseSiteServiceStatusSensor(coord).extra_state_attributes[
            "degraded_services"
        ]
    )


async def test_idle_fallback_does_not_block_recovery(coordinator_factory, monkeypatch):
    coord = coordinator_factory()
    coord.note_endpoint_family_failure(
        "activation_grid_profile", _activation_error(503)
    )
    coord.note_endpoint_family_failure(
        "inverter_parameter_telemetry", _activation_error(429)
    )
    coord.note_endpoint_family_failure("battery_status", TimeoutError())
    coord.observe_cloud_incident(coord.data)
    assert EnphaseSiteServiceStatusSensor(coord).native_value == "degraded"
    for family in ("system_events", "current_power"):
        coord.note_endpoint_family_failure(family, TimeoutError())
    coord.observe_cloud_incident(coord.data)
    assert coord.cloud_incident.phase == "outage"
    monkeypatch.setattr(type(coord), "mqtt_power_readings_available", True)
    for family in ("system_events", "battery_status"):
        coord.note_endpoint_family_success(family)
    coord.observe_cloud_incident(coord.data)
    assert coord.cloud_incident.phase == "recovering"
    coord.observe_cloud_incident(coord.data)
    assert EnphaseSiteServiceStatusSensor(coord).native_value == "ok"


async def test_gateway_inventory_refresh_prevents_false_degradation(
    coordinator_factory, monkeypatch
):
    coord = coordinator_factory(serials=[])
    runtime = coord.inventory_runtime
    start = dt_util.utcnow().replace(microsecond=0)
    base = time.monotonic()
    elapsed = 0
    clock = SimpleNamespace(monotonic=lambda: base + elapsed)
    monkeypatch.setattr("custom_components.enphase_ev.coordinator.time", clock)
    monkeypatch.setattr("custom_components.enphase_ev.inventory_runtime.time", clock)
    monkeypatch.setattr(dt_util, "utcnow", lambda: start + timedelta(seconds=elapsed))

    def inventory(stamp):
        gateway = {
            "serial_number": "GW1",
            "status": "normal",
            "last_report": stamp.isoformat(),
        }
        return {"result": [{"type": "envoy", "devices": [gateway]}]}

    recent = start + timedelta(minutes=29)
    coord.client.devices_inventory = AsyncMock(
        side_effect=[
            inventory(start),
            inventory(start),
            inventory(recent),
            inventory(recent),
        ]
    )
    coord.client.phase_map_multiple_envoy = None

    async def poll():
        if runtime.devices_inventory_refresh_due():
            await runtime._async_refresh_devices_inventory()
        coord.observe_cloud_incident({})
        return EnphaseSiteServiceStatusSensor(coord)

    await poll()
    assert coord.gateway_inventory_summary()["latest_reported"] == start
    elapsed = 599
    await poll()
    assert coord.client.devices_inventory.await_count == 1
    elapsed = 600
    await poll()
    assert coord.client.devices_inventory.await_count == 2
    elapsed = 1800
    sensor = await poll()
    assert sensor.native_value == "ok"
    assert coord.gateway_inventory_summary()["latest_reported"] == recent
    elapsed = 3540
    sensor = await poll()
    assert coord.client.devices_inventory.await_count == 4
    assert sensor.native_value == "degraded"
    assert (
        sensor.extra_state_attributes["stale_sources"]["gateway"] == recent.isoformat()
    )
    coord.note_endpoint_family_failure(
        "inventory_topology", _activation_error(429, retry_after=1200)
    )
    elapsed += 601
    await poll()
    assert coord.client.devices_inventory.await_count == 4
