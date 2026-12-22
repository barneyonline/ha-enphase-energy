"""Verify reload handoff contains detached state and respects new topology."""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from custom_components.enphase_ev.cloud_retry import ReadCooldown
from custom_components.enphase_ev.reload_snapshot import ReloadCooldowns, ReloadSnapshot
from custom_components.enphase_ev.runtime_data import (
    EnphaseRuntimeData,
    loaded_runtime_data,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.util import dt as dt_util


@pytest.mark.parametrize("members", [[{"serial_number": "active-device"}], []])
def test_reload_preserves_other_device_inventory(coordinator_factory, members):
    """Other device families retain discovery without config serial overrides."""
    source = coordinator_factory()
    type_keys = ["encharge", "envoy", "microinverter", "heatpump", "dry_contact"]
    source.inventory_runtime._set_type_device_buckets(
        {key: {"count": len(members), "devices": members} for key in type_keys},
        type_keys,
    )
    serials = [member["serial_number"] for member in members]
    source._battery_storage_order = serials
    source._battery_storage_data = {
        member["serial_number"]: member for member in members
    }
    source.inventory_runtime._update_shared_state(
        _inverter_order=serials,
        _inverter_data={member["serial_number"]: member for member in members},
    )
    snapshot = ReloadSnapshot.capture(source)
    target = coordinator_factory()
    # Reload constructs a fresh coordinator with no inventory; undo fixture seeds.
    target.inventory_runtime._set_type_device_buckets({}, [], authoritative=False)
    target._devices_inventory_ready = False
    snapshot.apply(target)
    assert target.iter_battery_serials() == serials
    assert target.iter_inverter_serials() == serials
    for key in type_keys:
        bucket = target.inventory_view.type_bucket(key)
        if members:
            assert bucket["devices"] == members
            assert bucket["count"] == len(members)
        else:
            assert bucket is None
    target._selected_type_keys = {"envoy"}
    assert target.inventory_view.iter_type_keys() == ["envoy"]
    assert not target.inventory_view.has_type_for_entities("encharge")


def test_reload_snapshot_detaches_and_restores_only_selected_chargers():
    data = {"a": {"values": [1, 2], "flags": {"ready"}}, "b": {"value": 3}}
    source = SimpleNamespace(
        site_id="site",
        data=data,
        _configured_serials={"a", "b"},
        discovery_snapshot=SimpleNamespace(
            capture=lambda: {"serial_order": ["a", "b"]}
        ),
        last_success_utc=datetime(2026, 9, 5, tzinfo=timezone.utc),
        last_update_success=False,
        reload_read_deadline=None,
        capture_reload_cooldowns=ReloadCooldowns,
    )
    snapshot = ReloadSnapshot.capture(source)
    data["a"]["values"].append(3)
    publish = Mock()
    target = SimpleNamespace(
        site_id="site",
        serials={"a"},
        _serial_order=["a"],
        site_only=False,
        config_entry=None,
        discovery_snapshot=SimpleNamespace(apply=Mock()),
        publish_enrichment=publish,
        begin_cached_reload=Mock(),
        restore_reload_cooldowns=Mock(),
        restore_cached_evse_power=Mock(),
    )
    snapshot.apply(target)
    publish.assert_called_once_with({"a": {"values": [1, 2], "flags": {"ready"}}})
    assert target.last_success_utc == source.last_success_utc
    assert target.last_update_success is False
    target.begin_cached_reload.assert_called_once_with(None)
    with pytest.raises(TypeError):
        snapshot.chargers["new"] = {}
    with pytest.raises(ValueError, match="different site"):
        snapshot.apply(SimpleNamespace(site_id="other"))


@pytest.mark.parametrize("site_only", [True, False])
def test_reload_snapshot_applies_entry_selection_and_empty_inventory(site_only):
    source = SimpleNamespace(
        site_id="site",
        data=None,
        _configured_serials=set(),
        discovery_snapshot=SimpleNamespace(capture=lambda: {"serial_order": []}),
        last_success_utc=None,
        last_update_success=True,
        reload_read_deadline=None,
        capture_reload_cooldowns=ReloadCooldowns,
    )
    snapshot = ReloadSnapshot.capture(source)
    target = SimpleNamespace(
        site_id="site",
        serials=set(),
        _serial_order=[],
        site_only=site_only,
        config_entry=SimpleNamespace(data={"site_id": "site"}),
        apply_config_entry_data=Mock(),
        discovery_snapshot=SimpleNamespace(apply=Mock()),
        publish_enrichment=Mock(),
        begin_cached_reload=Mock(),
        restore_reload_cooldowns=Mock(),
        restore_cached_evse_power=Mock(),
    )
    snapshot.apply(target)
    target.apply_config_entry_data.assert_called_once_with(target.config_entry.data)
    target.publish_enrichment.assert_called_once_with({})


def test_consecutive_handoffs_keep_original_reading_expiry(
    coordinator_factory, monkeypatch
):
    from custom_components.enphase_ev import coordinator as coordinator_module

    now = dt_util.utcnow()
    expiry = now + timedelta(seconds=5)
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: now)
    schedule = Mock(return_value=Mock())
    monkeypatch.setattr(
        "custom_components.enphase_ev.evse_runtime.async_call_later", schedule
    )
    coord = coordinator_factory()
    coord.begin_cached_reload(expiry)
    publish = Mock()
    monkeypatch.setattr(coord, "publish_runtime_state_update", publish)

    assert coord.evse_read_status_available
    assert not coord.evse_control_status_available
    assert ReloadSnapshot.capture(coord).charger_read_expires_utc == expiry
    now = expiry
    schedule.call_args.args[2](now)
    assert not coord.evse_read_status_available
    publish.assert_called_once_with("charger_read_expiry")
    assert ReloadSnapshot.capture(coord).charger_read_expires_utc == expiry


def test_reload_reacquires_unclocked_charger_settings(coordinator_factory):
    from custom_components.enphase_ev.const import EVSE_STATUS_VALID_UNTIL
    from custom_components.enphase_ev.sensor import (
        EnphaseChargerAuthenticationSensor,
        EnphaseChargeModeSensor,
        EnphaseChargingLevelSensor,
        EnphaseStormGuardStateSensor,
    )

    previous = coordinator_factory()
    serial = previous.iter_serials()[0]
    previous.publish_enrichment(
        {
            serial: {
                EVSE_STATUS_VALID_UNTIL: dt_util.utcnow() + timedelta(minutes=1),
                "auth_required": True,
                "app_auth_enabled": True,
                "rfid_auth_enabled": False,
                "auth_feature_supported": True,
                "rfid_feature_supported": True,
                "plug_and_charge_supported": True,
                "default_charge_level": 24,
                "green_battery_supported": True,
                "green_battery_enabled": True,
                "charge_mode_supported": True,
                "storm_guard_state": "Enabled",
            }
        }
    )
    current = coordinator_factory()
    ReloadSnapshot.capture(previous).apply(current)
    auth = EnphaseChargerAuthenticationSensor(current, serial)
    assert auth.native_value is None
    assert auth.extra_state_attributes["app_auth_enabled"] is None
    assert auth.extra_state_attributes["rfid_auth_enabled"] is None
    assert auth.extra_state_attributes["auth_feature_supported"] is None
    assert auth.extra_state_attributes["rfid_feature_supported"] is None
    assert auth.extra_state_attributes["plug_and_charge_supported"] is None
    amps = EnphaseChargingLevelSensor(current, serial)
    assert amps.extra_state_attributes["default_charge_level"] is None
    mode = EnphaseChargeModeSensor(current, serial)
    assert mode.extra_state_attributes["green_battery_enabled"] is None
    assert mode.extra_state_attributes["charge_mode_supported"] is None
    assert not EnphaseStormGuardStateSensor(current, serial).available


@pytest.mark.parametrize("state", list(ConfigEntryState))
def test_action_runtime_requires_loaded_entry_state(state):
    runtime = EnphaseRuntimeData(coordinator=SimpleNamespace())
    entry = SimpleNamespace(state=state, disabled_by=None, runtime_data=runtime)
    assert loaded_runtime_data(entry) is (
        runtime if state is ConfigEntryState.LOADED else None
    )
    entry.disabled_by = "user"
    assert loaded_runtime_data(entry) is None
    entry.state = ConfigEntryState.LOADED
    entry.disabled_by = None
    entry.runtime_data = None
    assert loaded_runtime_data(entry) is None


def test_snapshot_restores_active_read_cooldowns(coordinator_factory, monkeypatch):
    source = coordinator_factory()
    target = coordinator_factory()
    now = time.monotonic()
    timer = Mock()
    monkeypatch.setattr(target, "_schedule_backoff_timer", timer)
    source._backoff_until = now + 100
    source._scheduler_backoff_until = now + 90
    source._scheduler_failures = 2
    source._auth_settings_backoff_until = now + 80
    source._auth_settings_failures = 3
    source.summary.restore_cooldown(ReadCooldown(now + 70, 4))
    source.evse_status_health.restore_cooldown(ReadCooldown(now - 1, 3))
    assert source.evse_status_health.capture_cooldown() is None
    source.evse_status_health.restore_cooldown(ReadCooldown(now + 68, 3))
    source.session_history.restore_cooldown(ReadCooldown(now + 65, 6))
    source.energy.restore_site_energy_cooldown(ReadCooldown(now + 60, 4))
    source.evse_timeseries.restore_cooldowns((("daily", ReadCooldown(now + 62, 7)),))
    serial = source.iter_serials()[0]
    source.evse_runtime.restore_config_cooldowns(
        ((serial, now + 59), ("expired", now - 1))
    )
    active = source._endpoint_family_state("tariff")
    active.cooldown_active = True
    active.next_retry_mono = now + 60
    active.consecutive_failures = 5
    expired = source._endpoint_family_state("expired")
    expired.cooldown_active = True
    expired.next_retry_mono = now - 1
    source._endpoint_family_state("healthy").next_retry_mono = now + 50

    ReloadSnapshot.capture(source).apply(target)

    timer.assert_called_once()
    assert target.cloud_retry_delay == pytest.approx(100, abs=1)
    assert target.scheduler_backoff_active()
    assert target._scheduler_failures == 2
    assert not target.auth_settings_available
    assert target._auth_settings_failures == 3
    assert target.summary.diagnostics()["backoff_active"]
    assert target.summary.capture_cooldown() == ReadCooldown(now + 70, 4)
    status = target.evse_status_health.capture_cooldown()
    assert status.until == pytest.approx(now + 68, abs=1)
    assert status.failures == 3
    assert target.session_history.capture_cooldown() == ReadCooldown(now + 65, 6)
    assert target.energy.capture_site_energy_cooldown() == ReadCooldown(now + 60, 4)
    assert target.evse_timeseries.capture_cooldowns() == (
        ("daily", ReadCooldown(now + 62, 7)),
    )
    assert target.evse_runtime.capture_config_cooldowns() == ((serial, now + 59),)
    target.evse_status_health.stop()
    source.evse_status_health.stop()
    assert target._endpoint_family_health.keys() == {"tariff"}
    assert target._endpoint_family_health["tariff"].next_retry_mono == now + 60
    assert target._endpoint_family_health["tariff"].consecutive_failures == 5


def test_reload_preserves_provider_cooldown_beyond_utc_datetime_range(
    coordinator_factory,
):
    source = coordinator_factory()
    target = coordinator_factory()
    cooldown = ReadCooldown(time.monotonic() + 10**12, 1)
    source.summary.restore_cooldown(cooldown)

    ReloadSnapshot.capture(source).apply(target)

    assert target.summary.capture_cooldown() == cooldown
    assert target.summary.diagnostics()["backoff_ends_utc"] is None
