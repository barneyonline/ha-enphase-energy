import datetime as _dt
from unittest.mock import AsyncMock

import pytest


@pytest.mark.asyncio
async def test_power_restore_continues_from_last_sample(monkeypatch):
    from homeassistant.helpers.update_coordinator import CoordinatorEntity
    from homeassistant.util import dt as dt_util

    from custom_components.enphase_ev.coordinator import EnphaseCoordinator
    from custom_components.enphase_ev.evse_runtime import EvseRuntime
    from custom_components.enphase_ev.sensor import EnphasePowerSensor

    sn = "555555555555"

    # Prepare a fixed day and a prior sample at t0
    t0 = _dt.datetime(2025, 9, 9, 10, 0, 0, tzinfo=_dt.timezone.utc)
    today_str = t0.strftime("%Y-%m-%d")
    last_ts = t0.timestamp()

    # Build coordinator stub and initial data
    coord = EnphaseCoordinator.__new__(EnphaseCoordinator)
    coord.data = {
        sn: {
            "sn": sn,
            "name": "Garage EV",
            "lifetime_kwh": 10.5,
            "operating_v": 230,
            "charging": True,
        }
    }
    coord.serials = {sn}
    coord.site_id = "1234567"
    coord.last_update_success = True
    coord.evse_runtime = EvseRuntime(coord)

    ent = EnphasePowerSensor(coord, sn)

    # Provide a fake last state via monkeypatch without relying on hass restore cache
    class _FakeState:
        def __init__(self, state: str, attrs: dict):
            self.state = state
            self.attributes = attrs

    async def _fake_get_last_state(self):
        return _FakeState(
            "3600",
            {
                "baseline_kwh": 10.0,
                "baseline_day": today_str,
                "last_energy_today_kwh": 0.5,
                "last_ts": last_ts,
            },
        )

    # Avoid calling the CoordinatorEntity async_added_to_hass implementation
    async def _noop(*args, **kwargs):
        return None

    monkeypatch.setattr(
        EnphasePowerSensor, "async_get_last_state", _fake_get_last_state
    )
    monkeypatch.setattr(
        EnphasePowerSensor,
        "async_get_last_extra_data",
        lambda self: _async_none(),
    )
    monkeypatch.setattr(CoordinatorEntity, "async_added_to_hass", _noop)

    await ent.async_added_to_hass()

    # Advance time by 60s and increase lifetime by 0.1 kWh → 6000 W
    t1 = t0 + _dt.timedelta(seconds=60)
    monkeypatch.setattr(dt_util, "now", lambda: t1)
    coord.data[sn]["lifetime_kwh"] = 10.6

    assert ent.native_value == 6000


async def _async_none():
    return None


async def test_charger_mqtt_state_without_restore_data_does_not_seed_estimated_power(
    coordinator_factory,
    monkeypatch,
):
    from homeassistant.core import State

    from custom_components.enphase_ev.sensor import EnphasePowerSensor

    coord = coordinator_factory()
    sensor = EnphasePowerSensor(coord, next(iter(coord.serials)))
    monkeypatch.setattr(
        sensor, "async_get_last_extra_data", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        sensor,
        "async_get_last_state",
        AsyncMock(
            return_value=State(
                "sensor.charger_power",
                "7074.55",
                {"method": "charger_mqtt", "source": "live_status"},
            )
        ),
    )
    await sensor.async_added_to_hass()
    assert sensor.native_value == 0
    assert sensor.extra_state_attributes["method"] == "idle"


@pytest.mark.parametrize(
    ("status", "reported_at", "suppressed"),
    [
        ({"charging": False}, "2025-09-09T10:01:00Z[UTC]", True),
        (
            {"charging": "false", "pluggedIn": "0"},
            "2025-09-09T10:01:00Z",
            True,
        ),
        ({"pluggedIn": False}, "2025-09-09T10:01:00Z[UTC]", True),
        ({"connectors": [{"pluggedIn": False}]}, "2025-09-09T10:01:00Z", True),
        (
            {"connectors": [{"connectorStatusType": "AVAILABLE"}]},
            "2025-09-09T10:01:00Z",
            True,
        ),
        (
            {"connectors": [{"connectorStatusType": "SUSPENDED_EV"}]},
            "2025-09-09T10:01:00Z",
            True,
        ),
        ({"charging": False}, "2025-09-09T10:00:00Z", False),
        ({"charging": False}, "2025-09-09T09:59:00Z", False),
        ({"charging": False}, None, False),
        ({"charging": False}, "²", False),
        pytest.param({"charging": False}, "9" * 5000, False, id="oversized-epoch"),
        ({"charging": False}, "0001-01-01T00:00:00+01:00", False),
        ({"charging": False}, "2999-09-09T10:01:00Z", False),
        ({"charging": True, "pluggedIn": False}, "2025-09-09T10:01:00Z", True),
        (
            {
                "charging": True,
                "connectors": [{"connectorStatusType": "AVAILABLE"}],
            },
            "2025-09-09T10:01:00Z",
            True,
        ),
        (
            {
                "charging": "false",
                "pluggedIn": "0",
                "connectors": [{"connectorStatusType": "CHARGING"}],
            },
            "2025-09-09T10:01:00Z",
            False,
        ),
        ({}, "2025-09-09T10:01:00Z", False),
    ],
)
async def test_only_a_newer_explicit_idle_report_supersedes_scheduled_charger_power(
    coordinator_factory, status, reported_at, suppressed
):
    from custom_components.enphase_ev.api_models import LiveChargerPower
    from custom_components.enphase_ev.live_status import LiveStatusRuntime
    from custom_components.enphase_ev.sensor import EnphasePowerSensor

    coord = coordinator_factory()
    serial = next(iter(coord.serials))
    mqtt_received = _dt.datetime(2025, 9, 9, 10, 0, tzinfo=_dt.timezone.utc)
    server_timestamp = mqtt_received + _dt.timedelta(minutes=2)
    coord.client._json = AsyncMock(
        return_value={
            "data": {"chargers": [{"sn": serial, "lst_rpt_at": reported_at, **status}]},
            "meta": {"serverTimeStamp": int(server_timestamp.timestamp() * 1000)},
        }
    )
    coord._minimal_setup_refresh_active = True
    coord.data = await coord._async_update_data()

    sensor = EnphasePowerSensor(coord, serial)
    power = LiveChargerPower(serial, 7100, mqtt_received)
    runtime = LiveStatusRuntime()
    runtime._charger_samples[serial] = power
    sensor._charger_live_status = runtime

    assert coord.data[serial]["sampled_at_ts"] == server_timestamp.timestamp()
    assert sensor.native_value == (0 if suppressed else 7100)
    attributes = sensor.extra_state_attributes
    if suppressed:
        assert "source" not in attributes
    else:
        assert attributes["source"] == "mqtt_sample"

    runtime._live_chargers[serial] = power
    assert sensor.native_value == 7100
    assert sensor.extra_state_attributes["source"] == "live_status"

    restarted = LiveChargerPower(serial, 1000, server_timestamp)
    del runtime._live_chargers[serial]
    runtime._charger_samples[serial] = restarted
    assert sensor.native_value == 1000


async def test_wrapped_explicit_idle_flags_do_not_change_existing_control_normalization(
    coordinator_factory,
):
    coord = coordinator_factory()
    serial = next(iter(coord.serials))
    coord.client._json = AsyncMock(
        return_value={
            "data": {
                "chargers": [{"sn": serial, "pluggedIn": "0", "charging": "false"}]
            },
        }
    )

    status = (await coord.client.status())["evChargerData"][0]
    assert status["pluggedIn"] is True
    assert status["charging"] == "false"
    assert status["status_plugged"] is False
    assert status["status_charging"] is False


def test_power_restore_data_rejects_invalid_values():
    """Private restore payload parsing tolerates stale or corrupt data."""
    from custom_components.enphase_ev.sensor import _PowerRestoreData

    empty = _PowerRestoreData.from_dict(None)
    assert empty.as_dict() == {
        "last_lifetime_kwh": None,
        "last_energy_ts": None,
        "last_sample_ts": None,
        "last_power_w": None,
        "last_window_seconds": None,
        "method": None,
        "last_reset_at": None,
    }

    invalid = _PowerRestoreData.from_dict(
        {
            "last_lifetime_kwh": object(),
            "last_energy_ts": object(),
            "last_sample_ts": object(),
            "last_power_w": object(),
            "last_window_seconds": object(),
            "method": "",
            "last_reset_at": object(),
        }
    )
    assert invalid == empty


@pytest.mark.asyncio
async def test_power_restore_uses_private_extra_data(monkeypatch):
    """Derived power baselines survive restart without public attributes."""
    from homeassistant.helpers.update_coordinator import CoordinatorEntity

    from custom_components.enphase_ev.coordinator import EnphaseCoordinator
    from custom_components.enphase_ev.evse_runtime import EvseRuntime
    from custom_components.enphase_ev.sensor import EnphasePowerSensor

    sn = "555555555555"
    coord = EnphaseCoordinator.__new__(EnphaseCoordinator)
    coord.data = {
        sn: {
            "sn": sn,
            "name": "Garage EV",
            "lifetime_kwh": 10.6,
            "last_reported_at": "2025-09-09T10:01:00Z",
            "charging": True,
        }
    }
    coord.serials = {sn}
    coord.site_id = "1234567"
    coord.last_update_success = True

    coord.evse_runtime = EvseRuntime(coord)
    sensor = EnphasePowerSensor(coord, sn)

    class _LastExtra:
        def as_dict(self):
            return {
                "last_lifetime_kwh": 10.5,
                "last_energy_ts": 1_757_412_000.0,
                "last_sample_ts": 1_757_412_000.0,
                "last_power_w": 3600,
                "last_window_seconds": 300.0,
                "method": "lifetime_energy_window",
                "last_reset_at": None,
            }

    class _LastState:
        state = "3600"
        attributes = {}

    async def _last_extra():
        return _LastExtra()

    async def _last_state():
        return _LastState()

    async def _noop(*args, **kwargs):
        return None

    monkeypatch.setattr(sensor, "async_get_last_extra_data", _last_extra)
    monkeypatch.setattr(sensor, "async_get_last_state", _last_state)
    monkeypatch.setattr(CoordinatorEntity, "async_added_to_hass", _noop)

    await sensor.async_added_to_hass()

    assert sensor.native_value == 6000
    assert sensor.extra_state_attributes == {
        "sampled_at_utc": "2025-09-09T10:01:00+00:00",
        "last_window_seconds": pytest.approx(60.0),
        "method": "lifetime_energy_window",
        "actual_charging": True,
    }
    assert sensor.extra_restore_state_data.as_dict() == {
        "last_lifetime_kwh": 10.6,
        "last_energy_ts": 1_757_412_060.0,
        "last_sample_ts": 1_757_412_060.0,
        "last_power_w": 6000,
        "last_window_seconds": 60.0,
        "method": "lifetime_energy_window",
        "last_reset_at": None,
    }
