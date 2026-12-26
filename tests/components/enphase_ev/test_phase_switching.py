"""Automatic phase switching contracts from Enlighten discussion #814."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.enphase_ev import coordinator, evse_runtime
from custom_components.enphase_ev.const import DEFAULT_CHARGE_LEVEL_SETTING as LEVEL
from custom_components.enphase_ev.const import PHASE_SWITCH_CONFIG_SETTING as KEY
from custom_components.enphase_ev.number import DefaultChargeLevelNumber
from custom_components.enphase_ev.runtime_data import EnphaseRuntimeData
from custom_components.enphase_ev.switch import (
    AutomaticPhaseSwitchingSwitch,
    async_setup_entry,
)
from .api_test_helpers import RequestMock, make_client
from .random_ids import RANDOM_SERIAL as SN

pytestmark = pytest.mark.asyncio


def phase(value, status=1):
    return {"key": KEY, "value": value, "status": status, "reqValue": None}


@pytest.mark.parametrize(("enabled", "value"), [(True, "auto"), (False, "3")])
async def test_phase_request(enabled, value):
    client = make_client()
    response = {"data": [phase(value, 2)], "error": {}}
    client._json = RequestMock(return_value=response)
    assert await client.set_automatic_phase_switching(SN, enabled=enabled) == response
    args, kwargs = client._json.await_args
    assert args[0] == "PUT"
    assert args[1].endswith(
        f"/service/evse_controller/api/v1/SITE/ev_chargers/{SN}/ev_charger_config"
    )
    assert kwargs["json"] == [{"key": "phase_switch_config", "value": value}]
    assert kwargs["headers"] == {
        **client._today_json_headers(),
        **client._control_headers(),
    }


@pytest.fixture
def charger(coordinator_factory):
    coord = coordinator_factory()
    coord.data[SN]["phase_count"] = 3
    coord._evse_site_feature_flags = {"evse_phase_switching": True}
    coord._evse_feature_flags_by_serial = {SN: {"phase_config_support": True}}
    coord.client.charger_config = AsyncMock(return_value=[phase("3")])
    coord.client.set_automatic_phase_switching = AsyncMock(
        return_value={"data": [phase("auto", 2)], "error": {}}
    )
    coord.async_request_refresh = AsyncMock()
    return coord


async def read(coord):
    return await coord.evse_runtime.async_resolve_charger_config([SN], keys=[KEY])


async def read_switch(charger):
    await read(charger)
    return AutomaticPhaseSwitchingSwitch(charger, SN)


async def test_discover_and_confirm_phase_switch(
    hass, config_entry, charger, monkeypatch
):
    coord = charger
    config_entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    added = []
    spy = MagicMock(wraps=coord.async_add_listener)
    monkeypatch.setattr(coord, "async_add_listener", spy)
    await async_setup_entry(
        hass, config_entry, lambda entities, **kw: added.extend(entities)
    )
    sync = spy.call_args.args[0]
    assert not any(isinstance(e, AutomaticPhaseSwitchingSwitch) for e in added)
    assert await read(coord) == {SN: {KEY: "3"}}
    sync()
    sync()
    (switch,) = [e for e in added if isinstance(e, AutomaticPhaseSwitchingSwitch)]
    assert switch.available and switch.is_on is False
    await switch.async_turn_on()
    coord.client.set_automatic_phase_switching.assert_awaited_once_with(
        SN, enabled=True
    )
    coord.async_request_refresh.assert_awaited_once()
    assert switch.is_on is True
    with pytest.raises(ServiceValidationError):
        await switch.async_turn_off()
    for response in (
        [phase("auto", 2)],
        [],
        [dict(phase("3"), reqValue="auto")],
        [phase("3")],
    ):
        coord.client.charger_config.return_value = response
        await read(coord)
        assert coord.control_updates.status(SN) == "pending"
        assert switch.is_on is True
    coord.client.charger_config.return_value = [phase("auto")]
    await read(coord)
    assert coord.control_updates.status(SN) == "idle"
    assert switch.is_on is True
    coord.client.set_automatic_phase_switching.return_value = {"data": [phase("3", 2)]}
    await switch.async_turn_off()
    coord.client.set_automatic_phase_switching.assert_awaited_with(SN, enabled=False)
    assert switch.is_on is False
    coord.client.charger_config.return_value = [phase("3")]
    await read(coord)
    assert switch.is_on is False
    assert coord.control_updates.status(SN) == "idle"


@pytest.mark.parametrize(
    "row", [phase("1"), phase("auto", 2), phase(None), {"key": KEY, "reqValue": "auto"}]
)
async def test_unsupported_phase_read(charger, row):
    charger.client.charger_config.return_value = [row]
    switch = await read_switch(charger)
    assert not switch.available
    with pytest.raises(ServiceValidationError):
        await switch.async_turn_on()
    charger.client.set_automatic_phase_switching.assert_not_awaited()


async def test_phase_feature_gates(charger):
    switch = await read_switch(charger)
    assert switch.available
    charger._evse_site_feature_flags = {"evse_phase_switching": False}
    assert not switch.available
    charger._evse_site_feature_flags = {"evse_phase_switching": True}
    charger._evse_feature_flags_by_serial = {}
    assert not switch.available
    with pytest.raises(ServiceValidationError):
        await switch.async_turn_on()
    charger.client.set_automatic_phase_switching.assert_not_awaited()


@pytest.mark.parametrize(
    "failure",
    [TimeoutError(), {"error": {"code": "rejected"}}, {}, {"data": [phase("3", 2)]}],
)
async def test_phase_failure(charger, failure):
    switch = await read_switch(charger)
    if isinstance(failure, Exception):
        charger.client.set_automatic_phase_switching.side_effect = failure
    else:
        charger.client.set_automatic_phase_switching.return_value = failure
    with pytest.raises(HomeAssistantError):
        await switch.async_turn_on()
    assert charger.control_updates.status(SN) == "failed"
    assert switch.is_on is False


async def test_response_started_before_phase_acknowledgement(charger):
    switch = await read_switch(charger)

    async def delayed(*args):
        charger.control_updates.invalidate_observations("automatic_phase_switching", SN)
        return [phase("auto")]

    await switch.async_turn_on()
    charger.client.charger_config.side_effect = delayed
    assert await charger.evse_runtime.async_get_charger_config(SN, keys=[KEY]) is None
    assert switch.is_on is True
    assert charger.control_updates.status(SN) == "pending"
    charger.control_updates.cleanup()


async def test_stuck_request_resumes_normal_config_polling(charger):
    switch = await read_switch(charger)
    await switch.async_turn_on()
    charger.client.charger_config.return_value = [phase("auto", 2)]
    await read(charger)
    assert switch.available and switch.is_on is True
    update = charger.control_updates.updates[("automatic_phase_switching", SN)]
    update.status = "unconfirmed"
    assert not switch.available
    charger.client.charger_config.reset_mock()
    assert await read(charger) == {SN: {}}
    charger.client.charger_config.assert_not_awaited()
    charger.control_updates.cleanup()


async def test_phase_expiry_blocks_write(charger, monkeypatch):
    switch = await read_switch(charger)
    assert switch.available
    future = evse_runtime.time.monotonic() + evse_runtime.CHARGER_CONFIG_CACHE_TTL
    monkeypatch.setattr(evse_runtime, "time", SimpleNamespace(monotonic=lambda: future))
    assert not switch.available
    with pytest.raises(ServiceValidationError):
        await switch.async_turn_on()
    charger.client.set_automatic_phase_switching.assert_not_awaited()


@pytest.fixture
def enphase_phase_clock(monkeypatch):
    clock = SimpleNamespace(now=10000)
    timer = MagicMock(wraps=evse_runtime.time)
    timer.monotonic.side_effect = lambda: clock.now
    monkeypatch.setattr(evse_runtime, "time", timer)
    monkeypatch.setattr(coordinator, "time", timer)
    return clock


@pytest.fixture
def enphase_polling_charger(charger):
    charger._has_successful_refresh = True
    charger.client.status = AsyncMock(
        return_value={
            "evChargerData": [
                {
                    "sn": SN,
                    "connectors": [{}],
                    "pluggedIn": True,
                    "charging": False,
                    "faulted": False,
                    "session_d": {"e_c": 0},
                }
            ],
            "ts": 0,
        }
    )
    charger.client.charger_auth_settings = AsyncMock(return_value=[])
    charger.client.green_charging_settings = AsyncMock(return_value=[])
    charger.summary.prepare_refresh = MagicMock(return_value=False)
    charger.summary.async_fetch = AsyncMock(
        return_value=[{"serialNumber": SN, "phaseCount": 3}]
    )
    charger.energy._async_refresh_site_energy = AsyncMock()
    return charger


async def test_external_config_changes_through_coordinator(
    enphase_polling_charger, enphase_phase_clock
):
    charger = enphase_polling_charger
    api = charger.client.charger_config
    api.return_value = [{"key": LEVEL, "value": 32}, phase("3")]
    await charger.async_refresh()
    switch = AutomaticPhaseSwitchingSwitch(charger, SN)
    default = DefaultChargeLevelNumber(charger, SN)
    default.async_write_ha_state = MagicMock()
    charger.async_add_listener(default._handle_coordinator_update)  # noqa: SLF001
    assert switch.is_on is False
    assert default.native_value == 32
    api.reset_mock()
    api.return_value = [{"key": LEVEL, "value": 16}, phase("auto")]
    enphase_phase_clock.now += 299
    await charger.async_refresh()
    api.assert_not_awaited()
    assert default.native_value == 32
    assert switch.is_on is False
    enphase_phase_clock.now += 1
    await charger.async_refresh()
    api.assert_awaited_once_with(SN, [LEVEL, KEY])
    assert charger.data[SN][KEY] == "auto"
    assert charger.data[SN]["default_charge_level"] == 16
    assert default.native_value == 16
    assert switch.is_on is True
    enphase_phase_clock.now += 1
    await charger.async_refresh()
    api.assert_awaited_once()
    assert default.native_value == 16

    # A default-only change must also reach listeners without a phase change.
    api.reset_mock()
    api.return_value = [{"key": LEVEL, "value": 8}, phase("auto")]
    enphase_phase_clock.now += 299
    await charger.async_refresh()
    api.assert_awaited_once_with(SN, [LEVEL, KEY])
    assert charger.data[SN]["default_charge_level"] == 8
    assert default.native_value == 8
    assert switch.is_on is True


async def test_phase_confirmation_through_coordinator(enphase_polling_charger):
    charger = enphase_polling_charger
    result = await charger._async_update_data()
    assert result[SN]["phase_count"] == 3
    charger.data = result
    assert result[SN][KEY] == "3"
    switch = AutomaticPhaseSwitchingSwitch(charger, SN)
    await switch.async_turn_on()
    charger.client.charger_config.return_value = [phase("auto")]
    result = await charger._async_update_data()
    charger.data = result
    assert result[SN][KEY] == "auto"
    assert switch.is_on
    assert charger.control_updates.status(SN) == "idle"


@pytest.mark.parametrize("count", [None, 1, 2])
async def test_incompatible_wiring_blocks_automatic_phase_write(charger, count):
    charger.client.charger_config.return_value = [phase("auto")]
    switch = await read_switch(charger)
    charger.data[SN].update(phase_count=3, phase_mode=1)
    assert switch.available
    charger.data[SN]["phase_count"] = count
    assert not switch.available
    with pytest.raises(ServiceValidationError):
        await switch.async_turn_off()
    charger.client.set_automatic_phase_switching.assert_not_awaited()


async def test_pending_switch_respects_capability_loss(charger):
    switch = await read_switch(charger)
    await switch.async_turn_on()
    charger._evse_site_feature_flags = {"evse_phase_switching": False}
    assert not switch.available
    assert charger.control_updates.status(SN) == "pending"
    charger.control_updates.cleanup()


async def test_phase_read_during_submission_preserves_other_settings(charger):
    from custom_components.enphase_ev.const import DEFAULT_CHARGE_LEVEL_SETTING

    switch = await read_switch(charger)

    async def submit(*args, **kwargs):
        charger.client.charger_config.return_value = [
            phase("auto"),
            {"key": DEFAULT_CHARGE_LEVEL_SETTING, "value": 16},
        ]
        assert await charger.evse_runtime.async_get_charger_config(
            SN, keys=[KEY, DEFAULT_CHARGE_LEVEL_SETTING]
        ) == {DEFAULT_CHARGE_LEVEL_SETTING: 16}
        assert switch.is_on is True
        return {"data": [phase("auto", 2)]}

    charger.client.set_automatic_phase_switching.side_effect = submit
    await switch.async_turn_on()
    assert switch.is_on is True
    assert charger.control_updates.status(SN) == "pending"
    await read(charger)
    assert switch.is_on is True
    assert charger.control_updates.status(SN) == "idle"


@pytest.mark.parametrize("retire", [True, False])
async def test_late_phase_acknowledgement_after_removal(charger, retire):
    switch = await read_switch(charger)

    async def submit(*args, **kwargs):
        if retire:
            charger.mark_runtime_stopped()
        else:
            charger.control_updates.prune(set())
        return {"data": [phase("auto", 2)]}

    charger.client.set_automatic_phase_switching.side_effect = submit
    await switch.async_turn_on()
    charger.async_request_refresh.assert_not_awaited()


async def test_ambiguous_phase_rows_do_not_confirm_or_replace_state(charger):
    switch = await read_switch(charger)
    await switch.async_turn_on()
    charger.client.charger_config.return_value = [phase("3"), phase("auto")]
    assert await read(charger) == {SN: {}}
    assert switch.is_on is True
    assert charger.control_updates.status(SN) == "pending"
    charger.control_updates.cleanup()


async def test_phase_readiness_tracks_incoming_wiring(charger):
    switch = await read_switch(charger)
    key = (SN, "automatic_phase_switching")
    for count, available in ((1, False), (3, True), (1, False)):
        charger.publish_enrichment({SN: {**charger.data[SN], "phase_count": count}})
        assert (key in charger.integration_snapshot.evse_control_readiness) is available
        assert switch.available is available


async def test_phase_switch_publishes_before_write_and_stays_on(
    hass, charger, charger_auth_entity
):
    mount, _ = charger_auth_entity
    switch = await read_switch(charger)

    async def submit(*args, **kwargs):
        assert hass.states.get(switch.entity_id).state == "on"
        return {"data": [phase("auto", 2)]}

    charger.client.set_automatic_phase_switching.side_effect = submit
    async with mount("switch", switch):
        assert hass.states.get(switch.entity_id).state == "off"
        await switch.async_turn_on()
        for row in (dict(phase("3", 2), reqValue="auto"), phase("3"), phase("auto")):
            charger.client.charger_config.return_value = [row]
            await read(charger)
            charger.async_update_listeners()
            assert hass.states.get(switch.entity_id).state == "on"
        assert charger.control_updates.status(SN) == "idle"


@pytest.mark.parametrize("delayed", [False, True])
async def test_phase_discovery_uses_site_country(charger, delayed):
    coord = charger
    coord._evse_site_feature_flags = {}
    coord._evse_feature_flags_by_serial = {}
    settings = {"data": {"countryCode": "DE", "hasEncharge": False}}
    coord.client.battery_site_settings = AsyncMock(
        return_value=None if delayed else settings
    )

    async def flags(*, country):
        return {
            "data": {
                "evse_phase_switching": country == "DE",
                SN: {"phase_config_support": True},
            }
        }

    coord.client.evse_feature_flags = AsyncMock(side_effect=flags)
    runtime = coord.evse_feature_flags_runtime
    await runtime.async_refresh()
    if delayed:
        coord.client.evse_feature_flags.assert_awaited_once_with(country=None)
        assert not runtime.refresh_due()
        coord.client.battery_site_settings.return_value = settings
        await coord._async_refresh_battery_site_settings(force=True)
        assert runtime.refresh_due()
        await runtime.async_refresh()
    coord.client.evse_feature_flags.assert_awaited_with(country="DE")
    switch = await read_switch(coord)
    assert switch.available
    assert coord.evse_runtime.automatic_phase_switching(SN) is False
    assert not runtime.refresh_due()
    await runtime.async_refresh()
    assert coord.client.evse_feature_flags.await_count == (2 if delayed else 1)

    previous = coord.evse_feature_flags_snapshot
    coord.client.battery_site_settings.return_value = {"data": {"countryCode": "FR"}}
    await coord._async_refresh_battery_site_settings(force=True)
    assert runtime.refresh_due()
    assert not switch.available
    current = coord.evse_feature_flags_snapshot
    assert current.payload is None
    assert not current.site_feature_flags
    assert not current.charger_feature_flags_by_serial
    assert current.charger_serial_count == 0
    assert previous.site_feature_flags["evse_phase_switching"] is True
    assert previous.charger_feature_flags_by_serial[SN]["phase_config_support"] is True
    coord.client.evse_feature_flags.side_effect = TimeoutError()
    await runtime.async_refresh()
    coord.client.evse_feature_flags.assert_awaited_with(country="FR")
    assert not switch.available
    assert not runtime.refresh_due()


async def test_external_phase_change_does_not_renew_default_level(
    charger, enphase_phase_clock
):
    runtime = charger.evse_runtime
    api = charger.client.charger_config
    keys = [LEVEL, KEY]

    async def refresh():
        return (await runtime.async_resolve_charger_config([SN], keys=keys))[SN]

    api.return_value = [{"key": LEVEL, "value": 32}, phase("3")]
    assert await refresh() == {LEVEL: 32, KEY: "3"}
    switch = AutomaticPhaseSwitchingSwitch(charger, SN)
    assert runtime.next_settings_expiry(enphase_phase_clock.now) == 13600
    api.return_value = [phase("auto")]
    enphase_phase_clock.now = 10299
    assert await refresh() == {LEVEL: 32, KEY: "3"}
    assert switch.is_on is False
    api.assert_awaited_once_with(SN, keys)
    enphase_phase_clock.now = 10300
    assert await read(charger) == {SN: {KEY: "auto"}}
    api.assert_awaited_with(SN, [KEY])
    assert switch.is_on is True

    enphase_phase_clock.now = 13599
    assert await read(charger) == {SN: {KEY: "auto"}}
    api.assert_awaited_with(SN, [KEY])
    enphase_phase_clock.now = 13600
    api.return_value = [{"key": LEVEL, "value": 16}]
    assert await refresh() == {LEVEL: 16, KEY: "auto"}
    api.assert_awaited_with(SN, [LEVEL])
    assert runtime.next_settings_expiry(enphase_phase_clock.now) == 17199
    enphase_phase_clock.now = 13899
    api.side_effect = TimeoutError
    assert await refresh() == {LEVEL: 16}
    api.assert_awaited_with(SN, [KEY])
    assert switch.available and switch.is_on is True
    api.reset_mock()
    assert await refresh() == {LEVEL: 16}
    api.assert_not_awaited()


@pytest.mark.parametrize("supported", [False, True])
async def test_default_current_poll_without_phase_switching(
    charger, enphase_phase_clock, supported
):
    charger.data[SN]["phase_count"] = 1
    runtime = charger.evse_runtime
    api = charger.client.charger_config
    keys = [LEVEL, KEY]
    api.return_value = [{"key": LEVEL, "value": 6}] if supported else []
    expected = {LEVEL: 6} if supported else {}
    assert await runtime.async_resolve_charger_config([SN], keys=keys) == {SN: expected}
    api.assert_awaited_once_with(SN, keys)
    api.reset_mock()
    api.return_value = [{"key": LEVEL, "value": 12}]
    interval = 300 if supported else 3600
    enphase_phase_clock.now += interval - 1
    assert await runtime.async_resolve_charger_config([SN], keys=keys) == {SN: expected}
    api.assert_not_awaited()
    enphase_phase_clock.now += 1
    assert await runtime.async_resolve_charger_config([SN], keys=keys) == {
        SN: {LEVEL: 12}
    }
    api.assert_awaited_once_with(SN, [LEVEL] if supported else keys)


async def test_default_current_poll_failure_preserves_confirmed_value(
    charger, enphase_phase_clock
):
    runtime = charger.evse_runtime
    api = charger.client.charger_config
    keys = [LEVEL, KEY]
    api.return_value = [{"key": LEVEL, "value": 6}, phase("3")]
    assert await runtime.async_resolve_charger_config([SN], keys=keys) == {
        SN: {LEVEL: 6, KEY: "3"}
    }
    enphase_phase_clock.now += 300
    api.side_effect = TimeoutError
    api.reset_mock()
    assert await runtime.async_resolve_charger_config([SN], keys=keys) == {
        SN: {LEVEL: 6}
    }
    api.assert_awaited_once_with(SN, keys)
    assert runtime.next_settings_expiry(enphase_phase_clock.now) == 13600
    enphase_phase_clock.now += 899
    assert await runtime.async_resolve_charger_config([SN], keys=keys) == {
        SN: {LEVEL: 6}
    }
    api.assert_awaited_once()
    enphase_phase_clock.now += 1
    api.side_effect = None
    api.return_value = [{"key": LEVEL, "value": 12}, phase("3")]
    assert await runtime.async_resolve_charger_config([SN], keys=keys) == {
        SN: {LEVEL: 12, KEY: "3"}
    }
    assert api.await_count == 2


async def test_phase_cache_tracks_capability_and_missing_readings(
    charger, enphase_phase_clock
):
    charger.data[SN]["phase_count"] = 1
    api = charger.client.charger_config
    api.return_value = []
    assert await read(charger) == {SN: {}}
    assert charger.evse_runtime.next_settings_expiry(enphase_phase_clock.now) == 13600
    enphase_phase_clock.now += 300
    assert await read(charger) == {SN: {}}
    api.assert_awaited_once()
    charger.data[SN]["phase_count"] = 3
    api.return_value = [phase("auto", 2)]
    assert await read(charger) == {SN: {}}
    assert api.await_count == 2
    enphase_phase_clock.now += 299
    assert await read(charger) == {SN: {}}
    assert api.await_count == 2
    enphase_phase_clock.now += 1
    api.return_value = [phase("auto")]
    assert await read(charger) == {SN: {KEY: "auto"}}


async def test_failed_default_read_does_not_revoke_support(
    charger, enphase_phase_clock
):
    api = charger.client.charger_config
    runtime = charger.evse_runtime
    keys = [LEVEL, KEY]
    api.return_value = [{"key": LEVEL, "value": 32}, phase("3")]
    await runtime.async_resolve_charger_config([SN], keys=keys)
    enphase_phase_clock.now += 3500
    api.return_value = [phase("auto")]
    await read(charger)
    enphase_phase_clock.now += 100
    api.side_effect = TimeoutError
    for _ in range(2):
        config = await runtime.async_resolve_charger_config([SN], keys=keys)
        row = {}
        evse_runtime.apply_evse_settings_payload(row, config=dict(config[SN]))
        assert row == {KEY: "auto"}
    api.assert_awaited_with(SN, [LEVEL])
    assert api.await_count == 3


async def test_phase_refresh_due_does_not_block_local_write(
    charger, enphase_phase_clock
):
    switch = await read_switch(charger)
    enphase_phase_clock.now += 3599
    assert switch.available
    await switch.async_turn_on()
    charger.client.set_automatic_phase_switching.assert_awaited_once_with(
        SN, enabled=True
    )
    charger.client.charger_config.return_value = [phase("auto")]
    await read(charger)
    assert charger.control_updates.status(SN) == "idle"
    assert switch.is_on is True
