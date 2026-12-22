"""Cross-boundary authentication and concurrent publication regressions."""

from __future__ import annotations

import asyncio
import logging
import time
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from time import monotonic
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_component import EntityComponent
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util

from custom_components.enphase_ev import api
from custom_components.enphase_ev.auth_refresh_state import AuthRefreshState
from custom_components.enphase_ev.binary_sensor import (
    SiteActiveSystemEventsBinarySensor,
)
from custom_components.enphase_ev.const import (
    AUTH_APP_SETTING,
    DOMAIN,
    EVSE_SESSION_HISTORY_DAY,
    GREEN_BATTERY_SETTING,
)
from custom_components.enphase_ev.refresh_plan import RefreshPlan, WARMUP_HISTORY_STAGE
from custom_components.enphase_ev.refresh_runner import merge_warmup_enrichment
from custom_components.enphase_ev.sensor import (
    EnphaseCloudLatencySensor,
    EnphaseSiteServiceStatusSensor,
)
from custom_components.enphase_ev.state_models import EndpointFamilyHealth

from .conftest import confirm_cached_reload_chargers

from .test_api_client_methods import _FakeResponse, _FakeSession
from .test_evse_status_health import server_error


@pytest.mark.asyncio
@pytest.mark.parametrize("poll_succeeded", [False, True])
@pytest.mark.parametrize("login_succeeded", [False, True])
async def test_auth_counters_preserve_poll_health_and_schedule(
    hass,
    config_entry,
    coordinator_factory,
    monkeypatch,
    poll_succeeded,
    login_succeeded,
):
    from custom_components.enphase_ev import auth_refresh_runtime
    from custom_components.enphase_ev.sensor import (
        EnphaseAuthRefreshCounterSensor,
        EnphasePowerSensor,
    )

    coord = coordinator_factory()
    coord._email = "synthetic@example.test"
    coord._remember_password = True
    coord._stored_password = "synthetic-password"
    coord.last_success_utc = dt_util.utcnow() - timedelta(hours=1)
    coord.last_update_success = poll_succeeded
    poll_error = RuntimeError("previous poll failed")
    coord.last_exception = poll_error
    counters = [
        EnphaseAuthRefreshCounterSensor(
            coord,
            key=f"auth_refresh_{key}",
            translation_key=f"auth_refresh_{key}",
            state_attr=f"_auth_refresh_{attr}_count",
        )
        for key, attr in (
            ("attempts", "attempt"),
            ("successes", "success"),
            ("failures", "failure"),
        )
    ]
    power = EnphasePowerSensor(coord, next(iter(coord.serials)))
    entities = [*counters, power]
    for index, entity in enumerate(entities):
        entity.entity_id = f"sensor.auth_publication_{index}"
        entity._attr_entity_registry_enabled_default = True
    component = EntityComponent(logging.getLogger(__name__), "sensor", hass)
    component._platforms["sensor"].config_entry = config_entry
    await component.async_add_entities(entities)
    await hass.async_block_till_done()
    power_state = hass.states.get(power.entity_id).state
    if not poll_succeeded:
        assert power_state == "unavailable"

    cancel_refresh = Mock(wraps=coord._async_unsub_refresh)
    schedule_refresh = Mock()
    cancel_debounce = Mock()
    monkeypatch.setattr(coord, "_async_unsub_refresh", cancel_refresh)
    monkeypatch.setattr(coord, "_schedule_refresh", schedule_refresh)
    monkeypatch.setattr(coord._debounced_refresh, "async_cancel", cancel_debounce)
    before = deepcopy(coord.data)

    async def login(*_args):
        assert hass.states.get(counters[0].entity_id).state == "1"
        assert coord.last_update_success is poll_succeeded
        assert hass.states.get(power.entity_id).state == power_state
        if not login_succeeded:
            raise api.EnlightenAuthUnavailable("offline")
        return api.AuthTokens("cookie", "session", "token", None), {}

    monkeypatch.setattr(auth_refresh_runtime, "async_authenticate", login)
    result = await coord.async_try_reauth_now()

    assert result.success is login_succeeded
    assert coord.last_update_success is poll_succeeded
    assert coord.last_exception is poll_error
    assert dict(coord.data) == dict(before)
    assert coord.data.snapshot.auth.attempt_count == 1
    assert coord.data.snapshot.auth.success_count == int(login_succeeded)
    assert coord.data.snapshot.auth.failure_count == int(not login_succeeded)
    assert [hass.states.get(entity.entity_id).state for entity in counters] == [
        "1",
        str(int(login_succeeded)),
        str(int(not login_succeeded)),
    ]
    assert hass.states.get(power.entity_id).state == power_state
    cancel_refresh.assert_not_called()
    schedule_refresh.assert_not_called()
    cancel_debounce.assert_not_called()
    for entity in entities:
        await entity.async_remove()


@pytest.mark.asyncio
async def test_poll_401_refreshes_credentials_without_waiting_on_poll_lock(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord._email = "synthetic@example.test"
    coord._remember_password = True
    coord._stored_password = "synthetic-password"
    session = _FakeSession(
        [
            _FakeResponse(status=401, json_body={}),
            _FakeResponse(status=200, json_body={"data": []}),
        ]
    )
    coord.client = api.EnphaseEVClient(session, "SITE", "old", "session=old")
    coord.client.set_reauth_callback(coord._handle_client_unauthorized)

    async def login() -> bool:
        coord.client.update_credentials(eauth="new", cookie="session=new")
        return True

    login_mock = AsyncMock(side_effect=login)
    coord.auth_refresh_runtime.async_run_auto_refresh = login_mock

    async def refresh(_context):
        await coord.client.status()
        return {"EVSE": {"charging": False}}

    coord._async_update_data_impl = refresh
    result = await asyncio.wait_for(coord._async_update_data(), timeout=1)
    assert result["EVSE"]["charging"] is False
    login_mock.assert_awaited_once()
    assert [call[2]["headers"]["e-auth-token"] for call in session.calls] == [
        "old",
        "new",
    ]
    assert [call[2]["headers"]["Cookie"] for call in session.calls] == [
        "session=old",
        "session=new",
    ]


@pytest.mark.asyncio
async def test_auth_waiters_share_login_and_cancellation_isolated(coordinator_factory):
    coord = coordinator_factory()
    coord._email = "synthetic@example.test"
    coord._remember_password = True
    coord._stored_password = "synthetic-password"
    entered = asyncio.Event()
    finish = asyncio.Event()

    async def login() -> bool:
        entered.set()
        await finish.wait()
        return True

    coord.auth_refresh_runtime.async_run_auto_refresh = AsyncMock(side_effect=login)
    first = asyncio.create_task(coord._attempt_auto_refresh())
    await asyncio.wait_for(entered.wait(), timeout=1)
    second = asyncio.create_task(coord._attempt_auto_refresh())
    manual = asyncio.create_task(coord.async_try_reauth_now())
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    finish.set()
    assert await asyncio.wait_for(second, timeout=1) is True
    assert (await asyncio.wait_for(manual, timeout=1)).success is True
    coord.auth_refresh_runtime.async_run_auto_refresh.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("family", ["scheduler", "text", "tariff", "battery"])
async def test_endpoint_policy_rebuilt_after_authentication(family):
    session = _FakeSession(
        [
            _FakeResponse(status=401, json_body={}),
            _FakeResponse(
                status=200,
                json_body={"data": {"slots": []} if family == "scheduler" else {}},
                text_body="telemetry",
            ),
        ]
    )
    client = api.EnphaseEVClient(
        session, "SITE", "old", "session=old; bp-xsrf-token=old-xsrf"
    )

    async def reauth():
        client.update_credentials(
            eauth="new", cookie="session=new; bp-xsrf-token=new-xsrf"
        )
        return True

    client.set_reauth_callback(reauth)
    if family == "scheduler":
        await client.get_schedules("EVSE")
    elif family == "text":
        response = await client._text_response(
            "GET", "https://enlighten.enphaseenergy.com/test"
        )
        assert response.text == "telemetry"
    elif family == "tariff":
        await client.site_tariff_billing_details()
    else:
        await client.battery_site_settings()
    headers = session.calls[-1][2]["headers"]
    if family == "battery":
        assert "e-auth-token" not in headers
        assert "X-Requested-With" not in headers
    else:
        assert headers.get("e-auth-token") == "new"
    assert "session=new" in headers["Cookie"]
    if family == "scheduler":
        assert headers["Authorization"] == "Bearer new"


def test_warmup_merge_preserves_concurrent_changes_and_removals():
    baseline = {"A": {"charging": False, "mode": "old", "remove": 1}, "B": {"x": 1}}
    enriched = {
        "A": {"charging": False, "mode": "warm", "added": 2},
        "B": {"x": 2},
        "C": {"new": 3},
    }
    current = {"A": {"charging": True, "mode": "command", "remove": 1}}
    result = merge_warmup_enrichment(baseline, enriched, current)
    assert result == {
        "A": {"charging": True, "mode": "command", "added": 2},
        "C": {"new": 3},
    }
    assert current["A"]["remove"] == 1


@pytest.mark.asyncio
async def test_warmup_publishes_current_charger_state_between_stages(
    coordinator_factory,
):
    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    coord.data = {serial: {"charging": False}}

    summary_read = asyncio.Event()
    release_summary = asyncio.Event()

    async def fetch_summary():
        summary_read.set()
        await release_summary.wait()
        return [{"serialNumber": serial, "status": "NORMAL"}]

    coord.summary.async_fetch = fetch_summary
    warmup = asyncio.create_task(
        coord.refresh_runner.async_refresh_evse_summary_for_warmup()
    )
    await asyncio.wait_for(summary_read.wait(), timeout=1)
    coord.data = {serial: {"charging": True}}
    release_summary.set()
    await warmup
    assert coord.data[serial]["charging"] is True
    assert coord.data[serial]["derived_power_method"] == "seeded"
    assert (
        coord.evse_state._evse_power_snapshots[serial]["derived_power_method"]
        == "seeded"
    )
    assert coord.data[serial]["status"] == "NORMAL"


@pytest.mark.parametrize("stale", [False, True])
async def test_warmup_summary_keeps_reload_topology_and_accepts_only_live_status(
    coordinator_factory, monkeypatch, stale
):
    from custom_components.enphase_ev.const import (
        EVSE_LIVE_POWER,
        EVSE_LIVE_STATUS,
    )

    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    coord.data = {serial: {"charging": False}}
    coord.begin_cached_reload(None)
    monkeypatch.setattr(coord, "_active_inventory_evse_serials", lambda: None)
    monkeypatch.setattr(
        coord.summary,
        "async_fetch",
        AsyncMock(
            return_value=[
                {"serialNumber": serial, "status": "NORMAL", "lifeTimeConsumption": -1},
                {"serialNumber": "retired", "status": "NORMAL"},
            ]
        ),
    )
    coord.summary._state["using_stale"] = stale
    deadline = dt_util.utcnow() + timedelta(minutes=1)
    monkeypatch.setattr(coord.summary, "read_deadline", lambda: deadline)
    monkeypatch.setattr(coord.energy, "_apply_lifetime_guard", Mock(return_value=None))
    await coord.refresh_runner.async_refresh_evse_summary_for_warmup()

    assert set(coord.data) == {serial}
    assert "lifetime_kwh" not in coord.data[serial]
    assert coord.data[serial]["status"] == "NORMAL"
    assert (EVSE_LIVE_STATUS in coord.data[serial]) is not stale
    assert EVSE_LIVE_POWER not in coord.data[serial]


async def test_core_does_not_treat_stale_summary_as_new_power_sample(
    coordinator_factory, monkeypatch
):
    from custom_components.enphase_ev.const import EVSE_LIVE_POWER

    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    coord._has_successful_refresh = True
    monkeypatch.setattr(
        coord,
        "_async_read_core_status",
        AsyncMock(return_value={"evChargerData": [{"sn": serial, "charging": True}]}),
    )
    coord.summary._state["using_stale"] = True
    monkeypatch.setattr(
        coord.summary,
        "async_fetch",
        AsyncMock(return_value=[{"serialNumber": serial, "lifeTimeConsumption": 40}]),
    )
    observation = Mock()
    monkeypatch.setattr(coord, "_summary_lifetime_observation", observation)
    data = await coord._async_update_data()
    assert data[serial]["lifetime_kwh"] == 40
    assert EVSE_LIVE_POWER not in data[serial]
    observation.assert_not_called()


async def test_stale_status_poll_preserves_published_deadline_for_reload(
    coordinator_factory, monkeypatch
):
    from custom_components.enphase_ev.const import EVSE_STATUS_VALID_UNTIL
    from custom_components.enphase_ev.reload_snapshot import ReloadSnapshot

    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    monkeypatch.setattr(
        coord,
        "_async_read_core_status",
        AsyncMock(
            side_effect=[
                {"evChargerData": [{"sn": serial, "charging": True}]},
                api.InvalidPayloadError("temporary response error"),
            ]
        ),
    )
    coord.async_set_updated_data(await coord._async_update_data())
    deadline = coord.data[serial][EVSE_STATUS_VALID_UNTIL]
    assert deadline > dt_util.utcnow()
    coord.async_set_updated_data(await coord._async_update_data())
    assert coord.payload_using_stale
    assert coord.data[serial][EVSE_STATUS_VALID_UNTIL] == deadline
    assert ReloadSnapshot.capture(coord).charger_read_expires_utc == deadline


async def test_reload_local_amp_request_does_not_confirm_charger_capability(
    coordinator_factory, monkeypatch
):
    from custom_components.enphase_ev.number import ChargingAmpsNumber

    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    coord.begin_cached_reload(None)
    coord.last_set_amps[serial] = 32
    monkeypatch.setattr(
        coord,
        "_async_read_core_status",
        AsyncMock(return_value={"evChargerData": [{"sn": serial, "charging": False}]}),
    )
    summary = AsyncMock(return_value=[{"serialNumber": serial, "status": "NORMAL"}])
    monkeypatch.setattr(coord.summary, "async_fetch", summary)
    monkeypatch.setattr(
        coord.summary, "read_deadline", lambda: dt_util.utcnow() + timedelta(minutes=1)
    )
    coord.async_set_updated_data(await coord._async_update_data())
    assert coord.evse_control_status_available_for(serial)
    assert coord.data[serial]["charging_level"] == 32
    assert not ChargingAmpsNumber(coord, serial).available
    await coord.refresh_runner.async_refresh_evse_summary_for_warmup()
    assert not ChargingAmpsNumber(coord, serial).available
    summary.return_value[0]["chargeLevelDetails"] = {"min": 6, "max": 40}
    await coord.refresh_runner.async_refresh_evse_summary_for_warmup()
    assert ChargingAmpsNumber(coord, serial).available


@pytest.mark.parametrize("warmup", [False, True])
async def test_cached_summary_amp_evidence_must_be_fresh_for_explicit_amps(
    coordinator_factory, monkeypatch, warmup
):
    from homeassistant.exceptions import ServiceValidationError

    from custom_components.enphase_ev.const import EVSE_AMP_SUMMARY_VALID_UNTIL
    from custom_components.enphase_ev.number import ChargingAmpsNumber

    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    now = dt_util.utcnow()
    deadline = now - timedelta(seconds=1)
    coord.begin_cached_reload(None)
    monkeypatch.setattr(
        coord,
        "_async_read_core_status",
        AsyncMock(
            return_value={
                "evChargerData": [{"sn": serial, "charging": False}],
            }
        ),
    )
    await coord.async_refresh()
    summary = AsyncMock(
        return_value=[
            {
                "serialNumber": serial,
                "chargeLevelDetails": {"min": 6, "max": 40},
            }
        ]
    )
    monkeypatch.setattr(coord.summary, "async_fetch", summary)
    monkeypatch.setattr(coord.summary, "read_deadline", lambda: deadline)
    refresh = (
        coord.refresh_runner.async_refresh_evse_summary_for_warmup
        if warmup
        else coord.async_refresh
    )
    await refresh()
    assert coord.evse_control_status_available_for(serial)
    assert not ChargingAmpsNumber(coord, serial).available

    deadline = now + timedelta(seconds=10)
    await refresh()
    assert ChargingAmpsNumber(coord, serial).available
    original = deadline
    summary.return_value[0].update(
        maxCurrent=" ", chargeLevelDetails={"granularity": 1}
    )
    deadline = now + timedelta(seconds=20)
    await refresh()
    assert coord.data[serial]["max_amp"] == 40
    assert coord.data[serial][EVSE_AMP_SUMMARY_VALID_UNTIL] == original
    confirmed_core = {serial: {"charging_amps_supported": True, "max_amp": 24}}
    coord._preserve_reload_enrichment(confirmed_core)
    assert confirmed_core[serial]["max_amp"] == 24
    assert "min_amp" not in confirmed_core[serial]
    monkeypatch.setattr(dt_util, "utcnow", lambda: original)
    assert not ChargingAmpsNumber(coord, serial).available
    start = AsyncMock()
    monkeypatch.setattr(coord.client, "start_charging", start)
    with pytest.raises(ServiceValidationError):
        await coord.async_start_charging(
            serial, requested_amps=16, allow_unplugged=True
        )
    start.assert_not_awaited()
    core = {
        serial: {
            "charging_amps_supported": True,
            "charging_level_source": "status_payload",
        }
    }
    coord._preserve_reload_enrichment(core)
    assert "max_amp" not in core[serial]
    await refresh()
    assert coord.data[serial].get("max_amp") is None
    assert ChargingAmpsNumber(coord, serial).available


async def test_warmup_blanks_cannot_erase_accepted_summary_values(
    coordinator_factory, monkeypatch
):
    from custom_components.enphase_ev.sensor import EnphaseElectricalPhaseSensor

    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    coord.begin_cached_reload(None)
    deadline = dt_util.utcnow() + timedelta(minutes=1)
    monkeypatch.setattr(coord.summary, "read_deadline", lambda: deadline)
    monkeypatch.setattr(
        coord.summary,
        "async_fetch",
        AsyncMock(
            side_effect=[
                [{"serialNumber": serial, "phaseMode": 3}],
                [{"serialNumber": serial, "phaseMode": "  "}],
            ]
        ),
    )
    await coord.refresh_runner.async_refresh_evse_summary_for_warmup()
    await coord.refresh_runner.async_refresh_evse_summary_for_warmup()
    phase = EnphaseElectricalPhaseSensor(coord, serial)
    assert phase.available
    assert phase.native_value == "Three Phase"


@pytest.mark.parametrize("cached_reload", [False, True])
async def test_late_summary_cannot_recreate_a_pruned_charger(
    coordinator_factory, monkeypatch, cached_reload
):
    from aiohttp import ClientResponseError, RequestInfo
    from yarl import URL

    coord = coordinator_factory(serials=["EV1", "EV2"])
    if cached_reload:
        coord.begin_cached_reload(None)
    coord.publish_enrichment(
        {"EV1": {"status": "AVAILABLE"}, "EV2": {"status": "NORMAL"}}
    )
    summary_entered, release_summary = asyncio.Event(), asyncio.Event()

    async def summary(**_kwargs):
        if not summary_entered.is_set():
            summary_entered.set()
            await release_summary.wait()
        return [{"serialNumber": sn, "status": "NORMAL"} for sn in ("EV1", "EV2")]

    path = URL("https://enphase.example.test/evse/status")
    read_status = AsyncMock(
        side_effect=[
            {"evChargerData": [{"sn": "EV1", "charging": False}]},
            {"evChargerData": [{"sn": "EV1", "charging": False}]},
            ClientResponseError(RequestInfo(path, "GET", {}, path), (), status=429),
        ]
    )
    monkeypatch.setattr(coord, "_async_read_core_status", read_status)
    monkeypatch.setattr(coord.summary, "async_fetch", summary)
    monkeypatch.setattr(
        coord.summary, "read_deadline", lambda: dt_util.utcnow() + timedelta(minutes=1)
    )
    warmup = asyncio.create_task(
        coord.refresh_runner.async_refresh_evse_summary_for_warmup()
    )
    try:
        await asyncio.wait_for(summary_entered.wait(), timeout=1)
        if not cached_reload:
            # Cold setup completed before warmup. The next normal Summary read
            # is already in flight, so model the authoritative removal directly.
            coord.publish_enrichment({"EV1": {"status": "AVAILABLE"}})
        else:
            await coord.async_refresh()
            assert set(coord.data) == {"EV1"}
            await coord.async_refresh()
            assert set(coord.data) == {"EV1"}
            assert coord.last_update_success
            await coord.async_refresh()
            assert not coord.last_update_success
        assert not coord.has_authoritative_evse_status()
    finally:
        release_summary.set()
        await warmup
    assert set(coord.data) == {"EV1"}
    assert coord.data["EV1"]["status"] == "NORMAL"


async def test_expired_summary_bounds_do_not_block_fresh_core_amp_evidence(
    coordinator_factory, monkeypatch
):
    from custom_components.enphase_ev.const import EVSE_AMP_SUMMARY_VALID_UNTIL
    from custom_components.enphase_ev.number import ChargingAmpsNumber

    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    now = dt_util.utcnow()
    coord.begin_cached_reload(None)
    confirm_cached_reload_chargers(coord, serial)
    coord.data[serial].update(
        {
            "charging_level": 16,
            "charging_level_source": "status_payload",
            "charging_amps_supported": True,
            "max_amp": 40,
            EVSE_AMP_SUMMARY_VALID_UNTIL: now - timedelta(seconds=1),
        }
    )
    monkeypatch.setattr(
        coord.summary, "read_deadline", lambda: now + timedelta(minutes=1)
    )
    monkeypatch.setattr(
        coord.summary, "async_fetch", AsyncMock(return_value=[{"serialNumber": serial}])
    )
    await coord.refresh_runner.async_refresh_evse_summary_for_warmup()
    assert "max_amp" not in coord.data[serial]
    assert EVSE_AMP_SUMMARY_VALID_UNTIL not in coord.data[serial]
    assert ChargingAmpsNumber(coord, serial).available


@pytest.mark.parametrize("cached_reload", [False, True])
async def test_storm_guard_control_enables_after_late_evse_setting(
    coordinator_factory, cached_reload
):
    from custom_components.enphase_ev.switch import StormGuardEvseSwitch

    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    if cached_reload:
        coord.begin_cached_reload(None)
        confirm_cached_reload_chargers(coord, serial)
    coord._battery_user_is_owner = True
    coord._battery_user_is_installer = False
    coord._storm_guard_state = "enabled"
    coord._storm_evse_enabled = None
    entity = StormGuardEvseSwitch(coord, serial)
    assert not entity.available
    ready = []
    unsubscribe = coord.async_add_listener(lambda: ready.append(entity.available))

    async def read_storm_settings():
        coord._storm_evse_enabled = True

    try:
        await coord.refresh_runner.async_refresh_storm_guard_for_warmup(
            read_storm_settings
        )
        assert ready == [True]
        assert entity.is_on
        assert "storm_evse_enabled" not in coord.data[serial]
    finally:
        unsubscribe()


@pytest.mark.parametrize(
    ("core_source", "expected"),
    [
        (None, "SCHEDULED_CHARGING"),
        ("schedule_type_fallback", "SCHEDULED_CHARGING"),
        ("scheduler_endpoint", "GREEN_CHARGING"),
    ],
)
def test_first_core_keeps_charge_mode_that_warmup_confirmed(
    coordinator_factory, core_source, expected
):
    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    coord.begin_cached_reload(None)
    coord.publish_enrichment(
        {
            serial: {
                "charge_mode_pref": "SCHEDULED_CHARGING",
                "charge_mode_pref_source": "scheduler_endpoint",
            }
        }
    )
    core = {serial: {"actual_charging": False}}
    if core_source is not None:
        core[serial].update(
            charge_mode_pref="GREEN_CHARGING", charge_mode_pref_source=core_source
        )
    coord._preserve_reload_enrichment(core)
    assert core[serial]["charge_mode_pref"] == expected
    assert core[serial]["charge_mode_pref_source"] == "scheduler_endpoint"


@pytest.mark.parametrize("reported_charging", [False, "on"])
async def test_identity_only_poll_withdraws_cached_charger_write_authority(
    coordinator_factory, monkeypatch, reported_charging
):
    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    coord.begin_cached_reload(None)
    monkeypatch.setattr(
        coord,
        "_async_read_core_status",
        AsyncMock(
            side_effect=[
                {"evChargerData": [{"sn": serial, "charging": reported_charging}]},
                {"evChargerData": [{"sn": serial}]},
            ]
        ),
    )
    coord.async_set_updated_data(await coord._async_update_data())
    assert coord.evse_control_status_available_for(serial)
    assert coord.data[serial]["actual_charging"] is (reported_charging == "on")
    coord.async_set_updated_data(await coord._async_update_data())
    assert serial in coord.data
    assert not coord.evse_control_status_available_for(serial)


async def test_cached_control_status_expires_at_the_accepted_status_deadline(
    coordinator_factory, monkeypatch
):
    from homeassistant.exceptions import ServiceValidationError

    from custom_components.enphase_ev.const import EVSE_STATUS_VALID_UNTIL
    from custom_components.enphase_ev.switch import ChargingSwitch

    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    callbacks = []

    def schedule(_hass, _delay, callback):
        callbacks.append(callback)
        return lambda: None

    monkeypatch.setattr(
        "custom_components.enphase_ev.evse_runtime.async_call_later", schedule
    )
    coord.begin_cached_reload(None)
    monkeypatch.setattr(
        coord,
        "_async_read_core_status",
        AsyncMock(return_value={"evChargerData": [{"sn": serial, "charging": False}]}),
    )
    coord.async_set_updated_data(await coord._async_update_data())
    deadline = coord.data[serial][EVSE_STATUS_VALID_UNTIL]
    switch = ChargingSwitch(coord, serial)
    assert switch.available
    start = AsyncMock()
    monkeypatch.setattr(coord.client, "start_charging", start)
    observed = []
    unsubscribe = coord.async_add_listener(lambda: observed.append(switch.available))
    try:
        monkeypatch.setattr(dt_util, "utcnow", lambda: deadline)
        callbacks[-1](deadline)
        assert observed == [False]
        with pytest.raises(ServiceValidationError) as error:
            await coord.async_start_charging(serial, allow_unplugged=True)
        assert error.value.translation_key == "charger_status_unavailable"
        start.assert_not_awaited()

        # Home Assistant uses snapshot equality for an ordinary refresh. A new
        # deadline must restore availability even when telemetry is identical.
        fresh = {
            serial: {
                **coord.data[serial],
                EVSE_STATUS_VALID_UNTIL: deadline + timedelta(minutes=1),
            }
        }
        update = AsyncMock(return_value=fresh)
        monkeypatch.setattr(coord, "_async_update_data_impl", update)
        await coord.async_refresh()
        assert observed == [False, True]

        fresh[serial][EVSE_STATUS_VALID_UNTIL] += timedelta(minutes=1)
        await coord.async_refresh()
        assert observed == [False, True]
    finally:
        unsubscribe()


@pytest.mark.parametrize("control", ["app_auth", "default_level", "green_battery"])
async def test_cached_control_expiry_republishes_entity_availability(
    coordinator_factory, monkeypatch, control
):
    import time
    from functools import partial
    from homeassistant.exceptions import ServiceValidationError
    from custom_components.enphase_ev.const import DEFAULT_CHARGE_LEVEL_SETTING
    from custom_components.enphase_ev.evse_runtime import (
        AUTH_SETTINGS_CACHE_TTL,
        CHARGER_CONFIG_CACHE_TTL,
        GREEN_BATTERY_CACHE_TTL,
    )
    from custom_components.enphase_ev.number import DefaultChargeLevelNumber
    from custom_components.enphase_ev.switch import (
        AppAuthenticationSwitch,
        GreenBatterySwitch,
    )

    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    coord.begin_cached_reload(None)
    confirm_cached_reload_chargers(coord, serial)
    runtime = coord.evse_runtime
    scheduled = []

    def schedule(_hass, delay, callback):
        scheduled.append((delay, callback))
        return lambda: None

    monkeypatch.setattr(
        "custom_components.enphase_ev.evse_runtime.async_call_later", schedule
    )
    if control == "app_auth":
        ttl = AUTH_SETTINGS_CACHE_TTL

        def record(when):
            runtime.state._auth_settings_cache[serial] = (
                False,
                None,
                True,
                False,
                when,
            )

        entity_type = AppAuthenticationSwitch
        write = partial(runtime.async_set_app_authentication, serial, enabled=True)
    elif control == "default_level":
        ttl = CHARGER_CONFIG_CACHE_TTL

        def record(when):
            runtime.state._charger_config_cache[serial] = (
                {DEFAULT_CHARGE_LEVEL_SETTING: 12},
                when,
            )

        entity_type = DefaultChargeLevelNumber
        write = partial(runtime.async_set_default_charge_level, serial, 16)
    else:
        ttl = GREEN_BATTERY_CACHE_TTL

        def record(when):
            runtime.state._green_battery_cache[serial] = (False, True, when)

        entity_type = GreenBatterySwitch
        write = partial(runtime.async_set_green_battery_setting, serial, enabled=True)

    record(time.monotonic() - ttl + 10)
    coord.publish_enrichment(
        {
            serial: {
                **coord.data[serial],
                "app_auth_supported": True,
                "default_charge_level_supported": True,
            }
        }
    )
    entity = entity_type(coord, serial)
    assert entity.available
    delay, expire = scheduled[-1]
    assert delay == pytest.approx(10, abs=1)
    observed = []
    unsubscribe = coord.async_add_listener(lambda: observed.append(entity.available))
    try:
        record(time.monotonic() - ttl - 1)
        expire(dt_util.utcnow())
        assert observed == [False]
        with pytest.raises(ServiceValidationError):
            await write()
        observed.clear()
        record(time.monotonic())
        update = AsyncMock(return_value=deepcopy(dict(coord.data)))
        monkeypatch.setattr(coord, "_async_update_data_impl", update)
        await coord.async_refresh()
        assert observed == [True]
    finally:
        unsubscribe()


@pytest.mark.parametrize("during_power_start", [True, False])
async def test_warmup_stops_before_followup_when_retired(
    coordinator_factory, monkeypatch, during_power_start
):
    from custom_components.enphase_ev import refresh_runner as runner_module
    from custom_components.enphase_ev.refresh_plan import RefreshPlan, RefreshStage

    coord = coordinator_factory()
    runner = coord.refresh_runner
    begin_power = AsyncMock(
        side_effect=coord.mark_runtime_stopped if during_power_start else None
    )
    plan = Mock(return_value=RefreshPlan(stages=(RefreshStage(stage_key="evse"),)))
    run_plan = AsyncMock(
        side_effect=lambda *args, **kwargs: coord.mark_runtime_stopped()
    )
    monkeypatch.setattr(runner, "async_start_startup_power", begin_power)
    monkeypatch.setattr(runner_module, "warmup_plan", plan)
    monkeypatch.setattr(runner, "async_run_refresh_plan", run_plan)
    save = Mock()
    monkeypatch.setattr(coord.discovery_snapshot, "schedule_save", save)
    await runner.async_startup_warmup_runner()

    assert not coord.runtime_active
    assert run_plan.await_count == (0 if during_power_start else 1)
    save.assert_not_called()


async def test_warmup_publishes_cached_power(coordinator_factory, monkeypatch):
    coord = coordinator_factory()
    coord._current_power_consumption_w = 1200
    coord.current_power_runtime.using_stale = True
    published = Mock()
    monkeypatch.setattr(coord.current_power_runtime, "async_refresh", AsyncMock())
    monkeypatch.setattr(coord, "publish_enrichment", published)
    await coord.refresh_runner.async_refresh_current_power_for_warmup()
    published.assert_called_once()


@pytest.mark.parametrize("aggregate_charge", [False, True])
async def test_warmup_publishes_battery_sample_shared_with_poll(
    hass, config_entry, coordinator_factory, monkeypatch, aggregate_charge
):
    from custom_components.enphase_ev.sensor import (
        EnphaseBatteryOverallChargeSensor,
        EnphaseBatteryOverallStatusSensor,
        EnphaseBatteryStorageChargeSensor,
        async_setup_entry,
    )
    from custom_components.enphase_ev.runtime_data import EnphaseRuntimeData

    coord = coordinator_factory()
    config_entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    coord._devices_inventory_ready = True
    added_entities = []

    def collect_entities(entities, **_kwargs):
        added_entities.extend(entities)

    await async_setup_entry(hass, config_entry, collect_entities)
    assert not any(
        isinstance(entity, EnphaseBatteryStorageChargeSensor)
        for entity in added_entities
    )
    if aggregate_charge:
        battery = EnphaseBatteryOverallChargeSensor(coord)
        payload = {"current_charge": "47%", "storages": []}
        expected = "47"
    else:
        battery = EnphaseBatteryOverallStatusSensor(coord)
        payload = {
            "storages": [{"id": "123", "current_charge": "47%", "status": "normal"}]
        }
        expected = "normal"
    battery.entity_id = "sensor.startup_battery"
    component = EntityComponent(logging.getLogger(__name__), "sensor", hass)
    component._platforms["sensor"].config_entry = config_entry
    await component.async_add_entities([battery])
    assert hass.states.get(battery.entity_id).state == "unavailable"

    reading, release_read = asyncio.Event(), asyncio.Event()
    history, release_history = asyncio.Event(), asyncio.Event()

    async def read_battery():
        reading.set()
        await release_read.wait()
        return payload

    async def poll():
        coord._begin_topology_refresh_batch()
        try:
            assert await coord.battery_runtime.async_refresh_battery_status()
            history.set()
            await release_history.wait()
        finally:
            coord._end_topology_refresh_batch()

    read = AsyncMock(side_effect=read_battery)
    monkeypatch.setattr(coord.client, "battery_status", read)
    polling = asyncio.create_task(poll())
    warmup = None
    try:
        async with asyncio.timeout(2):
            await reading.wait()
            warmup = asyncio.create_task(
                coord.refresh_runner.async_refresh_battery_status_for_warmup()
            )
            release_read.set()
            await history.wait()
            await warmup
        read.assert_awaited_once()
        assert not polling.done()
        assert hass.states.get(battery.entity_id).state == expected
        if not aggregate_charge:
            assert any(
                isinstance(entity, EnphaseBatteryStorageChargeSensor)
                for entity in added_entities
            )
    finally:
        release_read.set()
        release_history.set()
        await polling
        if warmup is not None:
            await warmup
        await battery.async_remove()
        await config_entry._async_process_on_unload(hass)


@pytest.mark.parametrize(
    "partial",
    [
        {},
        {"storages": None},
        {"storages": [None]},
        {
            "storages": [{"id": 123, "available_energy": 2, "max_capacity": 5}],
            "included_count": 2,
        },
        {"storages": []},
        {"storages": [], "included_count": 1},
        {
            "storages": [{"serial_number": {}, "id": 123}],
            "included_count": 1,
            "excluded_count": 0,
        },
        {
            "storages": [{"id": 123, "excluded": 2}],
            "included_count": 1,
            "excluded_count": 0,
        },
    ],
)
async def test_partial_battery_status_does_not_remove_registered_storage(
    hass, config_entry, coordinator_factory, monkeypatch, partial
):
    from custom_components.enphase_ev.runtime_data import EnphaseRuntimeData
    from custom_components.enphase_ev.sensor import async_setup_entry

    coord = coordinator_factory()
    config_entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    coord._devices_inventory_ready = True
    coord._battery_storage_order = ["id_123"]
    coord._battery_storage_data = {
        "id_123": {"battery_id": "123", "current_charge_pct": 47, "status": "normal"}
    }
    confirmed = {
        "storages": [{"id": 123, "current_charge": "47%"}],
        "included_count": 1,
        "excluded_count": 0,
    }
    status = AsyncMock(
        side_effect=[
            {**partial, "current_charge": "52%"},
            confirmed,
            {"storages": [], "included_count": 0, "excluded_count": 0},
        ]
    )
    monkeypatch.setattr(coord.client, "battery_status", status)
    registry = er.async_get(hass)
    battery = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{DOMAIN}_site_{coord.site_id}_battery_id_123_charge_level",
        config_entry=config_entry,
    )
    stale = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{DOMAIN}_site_{coord.site_id}_battery_stale_charge_level",
        config_entry=config_entry,
    )
    mismatch = coord.battery_runtime.profile_mismatch
    note_live = Mock(wraps=mismatch.note_live)
    monkeypatch.setattr(mismatch, "note_live", note_live)
    coord._begin_topology_refresh_batch()
    try:
        assert await coord.battery_runtime.async_refresh_battery_status(force=True)
        await async_setup_entry(hass, config_entry, Mock())
        await coord.refresh_runner.async_refresh_battery_status_for_warmup()
        assert not coord.battery_storage_discovery.roster_authoritative
        assert coord.battery_aggregate_charge_pct == 52
        assert coord.iter_battery_serials() == ["id_123"]
        assert coord.battery_storage("id_123").get("current_charge_pct") is None
        assert registry.async_get(battery.entity_id) is not None
        assert registry.async_get(stale.entity_id) is not None
        note_live.assert_called_with(None, authoritative_absence=False)

        assert await coord.battery_runtime.async_refresh_battery_status(force=True)
        await coord.refresh_runner.async_refresh_battery_status_for_warmup()
        assert registry.async_get(battery.entity_id) is not None
        assert registry.async_get(stale.entity_id) is None
        previous_discovery = coord.battery_storage_discovery

        assert await coord.battery_runtime.async_refresh_battery_status(force=True)
        await coord.refresh_runner.async_refresh_battery_status_for_warmup()
        assert registry.async_get(battery.entity_id) is None
        assert previous_discovery.observed_serials == frozenset({"id_123"})
        note_live.assert_called_with(None, authoritative_absence=True)
    finally:
        coord._end_topology_refresh_batch()
        await config_entry._async_process_on_unload(hass)


async def test_devices_inventory_confirms_battery_cleanup_after_hems_is_ready(
    hass, config_entry, coordinator_factory
):
    from custom_components.enphase_ev.runtime_data import EnphaseRuntimeData
    from custom_components.enphase_ev.sensor import async_setup_entry

    coord = coordinator_factory()
    config_entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    coord._hems_inventory_ready = True
    coord._devices_inventory_ready = False
    coord.battery_runtime.parse_battery_status_payload(
        {
            "storages": [{"serial_number": "BAT-1"}],
            "included_count": 1,
            "excluded_count": 0,
        }
    )
    registry = er.async_get(hass)
    retired = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{DOMAIN}_site_{coord.site_id}_battery_retired_charge_level",
        config_entry=config_entry,
    )
    try:
        await async_setup_entry(hass, config_entry, Mock())
        assert registry.async_get(retired.entity_id) is not None
        coord._devices_inventory_ready = True
        assert coord._refresh_cached_topology()
        assert registry.async_get(retired.entity_id) is None
    finally:
        await config_entry._async_process_on_unload(hass)


def test_hems_readiness_publishes_with_devices_inventory_already_ready(
    coordinator_factory,
):
    coord = coordinator_factory()
    coord._devices_inventory_ready = True
    coord._hems_inventory_ready = False
    coord._refresh_cached_topology()
    published = Mock()
    unsubscribe = coord.async_add_topology_listener(published)
    try:
        coord._hems_inventory_ready = True
        assert coord._refresh_cached_topology()
        published.assert_called_once()
    finally:
        unsubscribe()


def test_equivalent_battery_observations_do_not_republish_topology(coordinator_factory):
    coord = coordinator_factory()
    batteries = [{"serial_number": "BAT-1"}, {"serial_number": "BAT-2"}]
    status = {"storages": batteries, "included_count": 2, "excluded_count": 0}
    coord.battery_runtime.parse_battery_status_payload(status)
    reconcile = Mock()
    cancel = coord.async_add_topology_listener(reconcile)
    try:
        coord.battery_runtime.parse_battery_status_payload(
            {**status, "storages": list(reversed(batteries))}
        )
        assert coord.iter_battery_serials() == ["BAT-2", "BAT-1"]
        reconcile.assert_not_called()

        coord.battery_runtime.parse_battery_status_payload({"storages": batteries[:1]})
        coord.battery_runtime.parse_battery_status_payload({"storages": batteries[1:]})
        coord.battery_runtime.parse_battery_status_payload(status)
        reconcile.assert_not_called()
    finally:
        cancel()


@pytest.mark.parametrize("canonical_serials", [{"BAT-1"}, {"BAT-1", "BAT-2"}])
def test_unlabelled_battery_status_preserves_known_serials(
    coordinator_factory, canonical_serials
):
    coord = coordinator_factory()
    coord.battery_runtime.parse_battery_status_payload(
        {
            "storages": [
                {"serial_number": serial, "id": 123}
                for serial in sorted(canonical_serials)
            ]
        }
    )

    coord.battery_runtime.parse_battery_status_payload(
        {
            "storages": [
                {"serial_number": serial} for serial in sorted(canonical_serials)
            ]
        }
    )
    coord.battery_runtime.parse_battery_status_payload(
        {
            "storages": [{"id": 123, "current_charge": "50%"}],
            "included_count": 1,
            "excluded_count": 0,
        }
    )

    assert set(coord.iter_battery_serials()) == canonical_serials
    assert coord.battery_storage_discovery.roster_authoritative is (
        len(canonical_serials) == 1
    )
    if len(canonical_serials) == 1:
        assert coord.battery_storage("BAT-1")["current_charge_pct"] == 50


@pytest.mark.parametrize(
    ("raw_id", "numeric_id"),
    [(123, 123), ("+00123", 123), ("1,023", 1023), (123.0, 123)],
)
def test_battery_serial_discovery_preserves_registered_id_fallback(
    coordinator_factory, raw_id, numeric_id
):
    coord = coordinator_factory()
    status = {
        "storages": [{"id": raw_id, "current_charge": "47%"}],
        "included_count": 1,
        "excluded_count": 0,
    }
    coord.battery_runtime.parse_battery_status_payload(status)
    coord.battery_runtime.parse_battery_status_payload(
        {
            "storages": [
                {"serial_number": "BAT-1", "id": numeric_id, "current_charge": "50%"}
            ]
        }
    )
    storage_key = f"id_{numeric_id}"
    assert coord.iter_battery_serials() == [storage_key]
    assert coord.battery_storage(storage_key)["current_charge_pct"] == 50

    coord.battery_runtime.parse_battery_status_payload(
        {
            "storages": [{"serial_number": "BAT-1", "current_charge": "51%"}],
            "included_count": 1,
            "excluded_count": 0,
        }
    )
    assert coord.iter_battery_serials() == [storage_key]
    assert coord.battery_storage(storage_key)["current_charge_pct"] == 51

    coord.battery_runtime.parse_battery_status_payload(status)
    assert coord.battery_storage_discovery.confirmed_serials == frozenset({storage_key})
    assert coord.battery_storage_discovery.roster_authoritative


def test_battery_counted_status_defers_ambiguous_id_to_serial_mapping(
    coordinator_factory,
):
    coord = coordinator_factory()
    coord.battery_runtime.parse_battery_status_payload(
        {"storages": [{"id": 123}], "included_count": 1, "excluded_count": 0}
    )
    complete = {
        "storages": [
            {"id": 123, "serial_number": "BAT-1"},
            {"id": 123, "serial_number": "BAT-2"},
        ],
        "included_count": 2,
        "excluded_count": 0,
    }
    coord.battery_runtime.parse_battery_status_payload(complete)
    assert coord.iter_battery_serials() == ["id_123"]
    assert not coord.battery_storage_discovery.roster_authoritative

    coord.battery_runtime.parse_battery_status_payload(
        {"storages": [{"id": 123, "serial_number": "BAT-1"}]}
    )
    coord.battery_runtime.parse_battery_status_payload(complete)
    assert coord.iter_battery_serials() == ["id_123", "BAT-2"]
    assert coord.battery_storage_discovery.roster_authoritative


def test_battery_profile_evidence_survives_an_ambiguous_storage_alias(
    coordinator_factory,
):
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    runtime.parse_battery_status_payload(
        {
            "storages": [
                {"id": 123, "serial_number": "BAT-1"},
                {"id": 123, "serial_number": "BAT-2"},
            ]
        }
    )
    runtime.parse_battery_status_payload(
        {"storages": [{"id": 123, "battery_mode": "Full Backup"}]}
    )

    assert runtime.live_profile_for_display == "backup_only"
    assert set(coord.iter_battery_serials()) == {"BAT-1", "BAT-2"}
    assert not coord.battery_storage_discovery.roster_authoritative


@pytest.mark.parametrize("retire", [True, False])
async def test_warmup_timeseries_skips_removed_charger_state(
    coordinator_factory, monkeypatch, retire
):
    coord = coordinator_factory()
    assert coord.data

    async def refresh(**_kwargs):
        if retire:
            coord.mark_runtime_stopped()
        else:
            coord.data = {}

    merge = Mock()
    publish = Mock()
    monkeypatch.setattr(coord.evse_timeseries, "async_refresh", refresh)
    monkeypatch.setattr(coord.evse_timeseries, "merge_charger_payloads", merge)
    monkeypatch.setattr(coord, "publish_enrichment", publish)
    await coord.refresh_runner.async_refresh_evse_timeseries_for_warmup()
    merge.assert_not_called()
    publish.assert_not_called()


async def test_reload_quiesces_a_runtime_without_an_energy_manager(coordinator_factory):
    coord = coordinator_factory()
    coord.energy = None
    assert await coord.async_quiesce_for_reload()
    assert not coord.runtime_active


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        "none",
        "tariff",
        "event_history",
        "current_power",
        "_hems_devices_last_success_utc",
        "_heatpump_runtime_state_last_success_utc",
        "_heatpump_daily_consumption_last_success_utc",
        "_heatpump_daily_split_last_success_utc",
        "_heatpump_power_last_success_utc",
    ],
)
async def test_warmup_dispatches_only_observable_stage_changes(
    coordinator_factory, monkeypatch, change
):
    class SessionHistory(list):
        def __deepcopy__(self, _memo):
            pytest.fail("Warmup must share unchanged session history")

    coord = coordinator_factory(data={})
    sessions = SessionHistory([{"energy_kwh": 1.5}])
    data = (
        {"EVSE": {"energy_today_sessions": sessions}}
        if change == "none" or change.startswith("_")
        else {}
    )
    coord.publish_enrichment(data, only_when_changed=True)
    first_publication = coord.data
    listener = Mock()
    remove_listener = coord.async_add_listener(listener)
    monkeypatch.setattr(coord.refresh_runner, "async_start_startup_power", AsyncMock())
    monkeypatch.setattr(coord.discovery_snapshot, "schedule_save", Mock())

    async def run_stage(_timings, *, plan):
        stage = "heatpump" if change.startswith("_heatpump") else "state"
        if plan.stages[0].stage_key != stage:
            return
        now = datetime(2026, 12, 5, tzinfo=UTC)
        if change == "tariff":
            coord.tariff_rates_last_refresh_utc = now
        elif change == "event_history":
            coord.system_events_runtime._history_last_success_utc = now
        elif change == "current_power":
            coord._current_power_consumption_w = 123.0
        elif change.startswith("_"):
            setattr(coord.heatpump_state, change, now)

    monkeypatch.setattr(
        coord.refresh_runner, "async_run_refresh_plan", AsyncMock(side_effect=run_stage)
    )
    try:
        await coord.refresh_runner.async_startup_warmup_runner()
    finally:
        remove_listener()

    if change == "none":
        listener.assert_not_called()
        assert coord.data is first_publication
    else:
        listener.assert_called_once_with()
        assert coord.data == data
    assert coord.integration_snapshot.chargers is first_publication.snapshot.chargers
    coord.discovery_snapshot.schedule_save.assert_called_once()


def test_enrichment_updates_raw_acquisition_time_without_dispatch(coordinator_factory):
    coord = coordinator_factory(serials=["EVSE"])
    coord.async_set_updated_data({"EVSE": {"fetched_at_utc": "old"}})
    listener = Mock()
    remove_listener = coord.async_add_listener(listener)
    try:
        coord.publish_enrichment(
            {"EVSE": {"fetched_at_utc": "new"}}, only_when_changed=True
        )
    finally:
        remove_listener()

    assert coord.data["EVSE"]["fetched_at_utc"] == "new"
    listener.assert_not_called()


@pytest.mark.asyncio
async def test_silent_core_poll_does_not_consume_warmup_freshness(
    coordinator_factory, monkeypatch
):
    coord = coordinator_factory(serials=["EVSE"])
    data = {"EVSE": {"charging": False}}
    coord.tariff_last_refresh_utc = datetime(2026, 12, 5, tzinfo=UTC)
    coord.async_set_updated_data(data)
    listener = Mock()
    remove_listener = coord.async_add_listener(listener)
    monkeypatch.setattr(coord, "_async_update_data_impl", AsyncMock(return_value=data))
    refreshed_at = coord.tariff_last_refresh_utc + timedelta(minutes=1)
    try:
        # The warmup read advances a displayed timestamp while the rest of its
        # stage is still running. An equal core poll installs it silently.
        coord.tariff_last_refresh_utc = refreshed_at
        await coord.async_refresh()
        listener.assert_not_called()

        coord.publish_enrichment(data, only_when_changed=True)
        listener.assert_called_once_with()

        coord.publish_enrichment(data, only_when_changed=True)
        listener.assert_called_once_with()
    finally:
        remove_listener()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "always_update",
        "initially_healthy",
        "distinct_core_result",
        "latency_ms",
        "expected_calls",
    ),
    [
        (False, True, False, None, 1),
        (False, True, False, 125, 2),
        (False, True, True, None, 2),
        (False, False, False, None, 2),
        (True, True, False, None, 2),
    ],
)
async def test_in_flight_core_poll_after_warmup_publication(
    coordinator_factory,
    monkeypatch,
    always_update,
    initially_healthy,
    distinct_core_result,
    latency_ms,
    expected_calls,
):
    coord = coordinator_factory(serials=["EVSE"])
    coord.always_update = always_update
    data = {"EVSE": {"charging": False}}
    coord.async_set_updated_data(data)
    if not initially_healthy:
        coord.async_set_update_error(UpdateFailed("earlier poll failed"))
    polling = asyncio.Event()
    finish_poll = asyncio.Event()

    async def run_core(_context):
        polling.set()
        await finish_poll.wait()
        coord.latency_ms = latency_ms
        return {"EVSE": {"charging": distinct_core_result}}

    monkeypatch.setattr(coord, "_async_update_data_impl", run_core)
    sensor = EnphaseCloudLatencySensor(coord)
    observations = []
    remove_listener = coord.async_add_listener(
        lambda: observations.append(sensor.native_value)
    )
    refresh = asyncio.create_task(coord.async_refresh())
    try:
        await polling.wait()
        coord.note_scheduler_unavailable()
        coord.publish_enrichment(data, only_when_changed=True)
        assert observations == [None]

        finish_poll.set()
        await refresh
        assert coord.last_update_success
        assert coord.data["EVSE"]["charging"] is distinct_core_result
        assert len(observations) == expected_calls
        assert observations[-1] == latency_ms

        coord.async_set_updated_data(dict(coord.data))
        assert len(observations) == expected_calls + 1
    finally:
        finish_poll.set()
        await refresh
        remove_listener()


@pytest.mark.asyncio
async def test_in_flight_core_poll_publishes_late_charger_status_success(
    coordinator_factory, monkeypatch
):
    coord = coordinator_factory(serials=["EVSE"])
    data = {"EVSE": {"charging": False}}
    observed_at = datetime(2026, 12, 5, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: observed_at)
    await coord.evse_status_health.async_success()
    coord.async_set_updated_data(data)
    polling = asyncio.Event()
    finish_poll = asyncio.Event()

    async def run_core(_context):
        # Core-wide timestamps are available while optional work is still running.
        coord.last_success_utc = observed_at
        polling.set()
        await finish_poll.wait()
        await coord.evse_status_health.async_success()
        return data

    monkeypatch.setattr(coord, "_async_update_data_impl", run_core)
    sensor = EnphaseSiteServiceStatusSensor(coord)
    observations = []
    remove_listener = coord.async_add_listener(
        lambda: observations.append(
            sensor.extra_state_attributes["charger_status_last_success_utc"]
        )
    )
    refresh = asyncio.create_task(coord.async_refresh())
    try:
        await polling.wait()
        original_status_success = observed_at.isoformat()
        observed_at += timedelta(seconds=1)
        coord.note_scheduler_unavailable()
        coord.publish_enrichment(data, only_when_changed=True)
        assert observations == [original_status_success]

        finish_poll.set()
        await refresh
        assert observations == [original_status_success, observed_at.isoformat()]
    finally:
        finish_poll.set()
        await refresh
        remove_listener()


@pytest.mark.asyncio
async def test_failed_core_poll_dispatches_live_warmup_observations_only_once(
    coordinator_factory, monkeypatch
):
    coord = coordinator_factory(serials=["EVSE"])
    data = {"EVSE": {"charging": False}}
    coord.async_set_updated_data(data)
    event_sensor = SiteActiveSystemEventsBinarySensor(coord)
    observations = []
    remove_listener = coord.async_add_listener(
        lambda: observations.append(
            event_sensor.extra_state_attributes["last_success_utc"]
        )
    )
    failure = AsyncMock(side_effect=UpdateFailed("charger poll failed"))
    monkeypatch.setattr(coord, "_async_update_data_impl", failure)
    refreshed_at = datetime(2026, 12, 5, tzinfo=UTC)

    try:
        # An events read succeeds before the rest of its warmup stage finishes.
        coord.system_events_runtime._last_success_utc = refreshed_at
        await coord.async_refresh()
        assert coord.last_update_success is False
        assert event_sensor.available
        assert observations == [refreshed_at.isoformat()]

        coord.publish_enrichment(data, only_when_changed=True)
        assert observations == [refreshed_at.isoformat()]
        assert coord.last_update_success is False
    finally:
        remove_listener()


@pytest.mark.asyncio
async def test_noop_enrichment_replaces_silently_advanced_freshness(
    coordinator_factory, monkeypatch
):
    coord = coordinator_factory(serials=["EVSE"])
    data = {"EVSE": {"charging": False}}
    original = datetime(2026, 12, 5, tzinfo=UTC)
    coord.tariff_last_refresh_utc = original
    coord.async_set_updated_data(data)
    listener = Mock()
    remove_listener = coord.async_add_listener(listener)
    monkeypatch.setattr(coord, "_async_update_data_impl", AsyncMock(return_value=data))

    try:
        coord.tariff_last_refresh_utc = original + timedelta(minutes=1)
        await coord.async_refresh()
        observed = coord.data.snapshot.enrichment_state
        listener.assert_not_called()

        coord.tariff_last_refresh_utc = original
        coord.publish_enrichment(data, only_when_changed=True)
        listener.assert_not_called()
        assert coord.data.snapshot.enrichment_state != observed
        assert (
            coord.data.snapshot.enrichment_state
            == coord.integration_snapshot.enrichment_state
        )
    finally:
        remove_listener()


@pytest.mark.asyncio
@pytest.mark.parametrize("family", ["scheduler", "auth_settings"])
async def test_warmup_notifies_after_control_family_recovers_with_unchanged_settings(
    coordinator_factory, monkeypatch, family
):
    coord = coordinator_factory(serials=["EVSE"])
    serial = "EVSE"
    data = {serial: {}}
    runtime = coord.evse_runtime
    if family == "scheduler":
        method = "green_charging_settings"
        payload = [{"chargerSettingName": GREEN_BATTERY_SETTING, "enabled": False}]
        read = runtime.async_get_green_battery_setting
        fail = coord.note_scheduler_unavailable
        cache = runtime.state._green_battery_cache
    else:
        method = "charger_auth_settings"
        payload = [{"key": AUTH_APP_SETTING, "value": False}]
        read = runtime.async_get_auth_settings
        fail = coord.note_auth_settings_unavailable
        cache = runtime.state._auth_settings_cache
    source = AsyncMock(return_value=payload)
    monkeypatch.setattr(coord.client, method, source)
    first = await read(serial)
    fail("temporarily unavailable")
    setattr(coord, f"_{family}_backoff_until", 0)
    cache[serial] = (*cache[serial][:-1], -1e9)
    coord.publish_enrichment(data, only_when_changed=True)
    assert getattr(coord, f"{family}_available") is False
    listener = Mock()
    remove_listener = coord.async_add_listener(listener)

    try:
        assert await read(serial) == first
        assert source.await_count == 2
        coord.publish_enrichment(data, only_when_changed=True)
        assert getattr(coord, f"{family}_available") is True
        listener.assert_called_once_with()
    finally:
        remove_listener()


@pytest.mark.asyncio
async def test_new_scheduler_failure_diagnostics_notify_with_same_reason(
    coordinator_factory, monkeypatch
):
    coord = coordinator_factory(serials=["EVSE"])
    data = {"EVSE": {"charging": False}}
    now = datetime(2026, 12, 5, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    source = AsyncMock(side_effect=api.SchedulerUnavailable("scheduler unavailable"))
    monkeypatch.setattr(coord.client, "green_charging_settings", source)

    await coord.evse_runtime.async_get_green_battery_setting("EVSE")
    coord.publish_enrichment(data, only_when_changed=True)
    sensor = EnphaseSiteServiceStatusSensor(coord)
    observations = []
    remove_listener = coord.async_add_listener(
        lambda: observations.append(sensor.extra_state_attributes["last_failure_utc"])
    )
    try:
        now += timedelta(minutes=2)
        coord._scheduler_backoff_until = 0
        await coord.evse_runtime.async_get_green_battery_setting("EVSE")
        coord.publish_enrichment(data, only_when_changed=True)
        assert source.await_count == 2
        assert observations == [now.isoformat()]
    finally:
        remove_listener()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("family", "visible"),
    [("inverter_parameter_telemetry", True), ("activation_grid_profile", False)],
)
async def test_warmup_compares_visible_partial_read_failures(
    coordinator_factory, monkeypatch, family, visible
):
    coord = coordinator_factory(serials=["EVSE"])
    data = {"EVSE": {"charging": False}}
    now = datetime(2026, 12, 5, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    health = coord._endpoint_family_state(family)

    def record_partial_read(reason):
        coord.note_endpoint_family_success(family, success_ttl_s=300)
        health.partial_success = True
        health.degraded = False
        health.last_error = reason

    record_partial_read("First failed parameter")
    coord.publish_enrichment(data, only_when_changed=True)
    sensor = EnphaseSiteServiceStatusSensor(coord)
    listener = Mock()
    monkeypatch.setattr(sensor, "async_write_ha_state", listener)
    remove_listener = coord.async_add_listener(sensor._handle_coordinator_update)
    try:
        now += timedelta(minutes=10)
        record_partial_read("Second failed parameter")
        coord.publish_enrichment(data, only_when_changed=True)
        details = sensor.extra_state_attributes["endpoint_failure_details"]
        if visible:
            assert details[family] == {
                "reason": "Second failed parameter",
                "retry_utc": (now + timedelta(seconds=300)).isoformat(),
            }
            listener.assert_called_once_with()
        else:
            assert family not in details
            listener.assert_not_called()
    finally:
        remove_listener()


def test_warmup_ignores_new_default_endpoint_health(coordinator_factory):
    coord = coordinator_factory(serials=["EVSE"])
    data = {"EVSE": {"charging": False}}
    coord.async_set_updated_data(data)
    listener = Mock()
    remove_listener = coord.async_add_listener(listener)
    try:
        # Platform setup can inspect these endpoints before their first read.
        coord._endpoint_family_state("system_events")
        coord._endpoint_family_state("system_event_history")
        coord.publish_enrichment(data, only_when_changed=True)
        listener.assert_not_called()
    finally:
        remove_listener()


@pytest.mark.asyncio
@pytest.mark.parametrize("family", ["session_history", "evse_timeseries", "hems_auth"])
async def test_warmup_updates_service_status_when_cached_charger_data_is_unchanged(
    coordinator_factory, monkeypatch, family
):
    coord = coordinator_factory(serials=["EVSE"])
    serial = "EVSE"
    day_key = dt_util.as_local(dt_util.now()).date().isoformat()
    expired = time.monotonic() - 7200
    sensor = EnphaseSiteServiceStatusSensor(coord)
    monkeypatch.setattr(sensor, "async_write_ha_state", Mock())
    if family == "session_history":
        sessions = [{"session_id": "fixture", "energy_kwh": 1.25}]
        coord.session_history._cache[(serial, day_key)] = (expired, sessions)
        data = {
            serial: {
                "energy_today_sessions": sessions,
                "energy_today_sessions_kwh": 1.25,
                EVSE_SESSION_HISTORY_DAY: day_key,
            }
        }
        monkeypatch.setattr(
            coord.client,
            "session_history_filter_criteria",
            AsyncMock(side_effect=api.SessionHistoryUnavailable("fixture outage")),
        )
    elif family == "evse_timeseries":
        cached = {serial: {"energy_kwh": 1.25}}
        timeseries = coord.evse_timeseries
        timeseries._daily_cache[day_key] = (expired, cached)
        timeseries._lifetime_cache = (expired, cached)
        data = {
            serial: {
                "evse_daily_energy_kwh": 1.25,
                "evse_lifetime_energy_kwh": 1.25,
                "evse_timeseries_source": "evse_timeseries",
            }
        }
        for endpoint in ("daily", "lifetime"):
            monkeypatch.setattr(
                coord.client,
                f"evse_timeseries_{endpoint}_energy",
                AsyncMock(side_effect=api.EVSETimeseriesUnavailable("fixture outage")),
            )
    else:
        data = {serial: {}}
    remove_listener = coord.async_add_listener(sensor._handle_coordinator_update)

    try:
        coord.publish_enrichment(data, only_when_changed=True)
        assert family not in sensor.extra_state_attributes["degraded_services"]
        if family == "session_history":
            await coord.refresh_runner.async_refresh_session_state_for_warmup()
        elif family == "evse_timeseries":
            await coord.refresh_runner.async_refresh_evse_timeseries_for_warmup()
        else:
            coord._hems_auth_backoff_until = time.monotonic() + 60
            coord.publish_enrichment(data, only_when_changed=True)

        assert coord.data == data
        assert family in sensor.extra_state_attributes["degraded_services"]
    finally:
        remove_listener()


def test_snapshot_comparison_does_not_clear_or_persist_expired_hems_backoff(
    coordinator_factory, monkeypatch
):
    coord = coordinator_factory(serials=["EVSE"])
    data = {"EVSE": {"charging": False}}
    coord.async_set_updated_data(data)
    expired = time.monotonic() - 1
    coord._hems_auth_backoff_until = expired
    persist = Mock()
    monkeypatch.setattr(coord, "_persist_hems_auth_circuit_state", persist)
    listener = Mock()
    remove_listener = coord.async_add_listener(listener)
    try:
        coord.publish_enrichment(data, only_when_changed=True)
        assert coord._hems_auth_backoff_until == expired
        persist.assert_not_called()
        listener.assert_not_called()

        assert coord._hems_auth_backoff_remaining_s() is None
        assert coord._hems_auth_backoff_until is None
        persist.assert_called_once_with()
    finally:
        remove_listener()


def test_observation_timestamp_excluded_but_command_auth_health_changes_publish(
    coordinator_factory,
):
    from custom_components.enphase_ev.const import EVSE_POWER_VALID_UNTIL

    coord = coordinator_factory()
    before = {
        "EVSE": {
            "charging": False,
            "fetched_at_utc": "old",
            EVSE_POWER_VALID_UNTIL: "old-deadline",
        }
    }
    coord.async_set_updated_data(before)
    snapshot = coord.integration_snapshot
    coord.async_set_updated_data(
        {
            "EVSE": {
                "charging": False,
                "fetched_at_utc": "new",
                EVSE_POWER_VALID_UNTIL: "new-deadline",
            }
        }
    )
    assert coord.integration_snapshot == snapshot
    assert coord.data["EVSE"]["fetched_at_utc"] == "new"
    coord.evse_runtime.state._desired_charging["EVSE"] = True
    coord.async_set_updated_data(coord.data)
    assert coord.integration_snapshot != snapshot
    snapshot = coord.integration_snapshot
    coord.auth_refresh_runtime.state._auth_refresh_last_failure_reason = (
        "invalid_credentials"
    )
    coord.async_set_updated_data(coord.data)
    assert coord.integration_snapshot != snapshot
    snapshot = coord.integration_snapshot
    coord.auth_refresh_runtime.state._auth_refresh_attempt_count += 1
    coord.async_set_updated_data(coord.data)
    assert coord.integration_snapshot != snapshot
    snapshot = coord.integration_snapshot
    coord._endpoint_family_health["battery"] = EndpointFamilyHealth(
        degraded=True, cache_stale=True
    )
    coord.async_set_updated_data(coord.data)
    assert coord.integration_snapshot != snapshot
    assert coord.auth_state is coord.auth_refresh_runtime.state
    assert isinstance(coord.auth_state, AuthRefreshState)


@pytest.mark.asyncio
async def test_refresh_callback_contract_rejects_nonawaitable(coordinator_factory):
    coord = coordinator_factory()
    with pytest.raises(TypeError):
        await coord.refresh_runner.async_run_refresh_call(
            "broken_callback_s", "broken callback", lambda: None
        )
    assert coord.last_failure_source == "refresh_stage"
    assert coord.last_failure_endpoint == "broken_callback_s"


@pytest.mark.asyncio
async def test_text_request_awaits_header_factory_on_each_auth_attempt():
    session = _FakeSession(
        [
            _FakeResponse(status=401, json_body={}),
            _FakeResponse(status=200, json_body={}, text_body="telemetry"),
        ]
    )
    client = api.EnphaseEVClient(session, "SITE", "old", "session=old")

    async def headers():
        await asyncio.sleep(0)
        return client._today_headers()

    async def reauth():
        client.update_credentials(eauth="new", cookie="session=new")
        return True

    client.set_reauth_callback(reauth)
    assert await client._text("GET", api.BASE_URL, headers=headers) == "telemetry"
    assert [call[2]["headers"]["e-auth-token"] for call in session.calls] == [
        "old",
        "new",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("family", ["session", "secondary"])
async def test_direct_warmup_helpers_preserve_concurrent_control(
    coordinator_factory, family
):
    coord = coordinator_factory()
    coord.async_set_updated_data({"EVSE": {"charging": False}})

    async def concurrent_update(*args, **kwargs):
        coord.async_set_updated_data({"EVSE": {"charging": True}})
        return {"EVSE": []} if family == "session" else {}

    if family == "session":
        coord.evse_runtime.async_enrich_sessions = AsyncMock(
            side_effect=concurrent_update
        )
        coord.diagnostics.sync_session_history_issue = Mock()
        await coord.refresh_runner.async_refresh_session_state_for_warmup()
        assert coord.data["EVSE"]["energy_today_sessions_kwh"] == 0
    else:
        coord.iter_serials = Mock(return_value=["EVSE"])
        coord.evse_runtime.async_resolve_charge_modes = AsyncMock(
            side_effect=concurrent_update
        )
        coord.evse_runtime.async_resolve_green_battery_settings = AsyncMock(
            return_value={}
        )
        coord.evse_runtime.async_resolve_auth_settings = AsyncMock(return_value={})
        coord.evse_runtime.async_resolve_charger_config = AsyncMock(return_value={})
        await coord.refresh_runner.async_refresh_secondary_evse_state_for_warmup()
    assert coord.data["EVSE"]["charging"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("recent_success", [False, True])
async def test_login_wall_joins_shared_401_refresh(
    coordinator_factory, monkeypatch, recent_success
):
    from custom_components.enphase_ev import auth_refresh_runtime
    from .test_api_client_methods import _login_wall_response

    coord = coordinator_factory()
    coord._email = "synthetic@example.test"
    coord._remember_password = True
    coord._stored_password = "synthetic-password"
    session = _FakeSession(
        [
            _FakeResponse(status=401, json_body={}),
            *(
                [
                    _FakeResponse(status=200, json_body={"ok": True}),
                    _login_wall_response(),
                ]
                if recent_success
                else [
                    _login_wall_response(),
                    _FakeResponse(status=200, json_body={"ok": True}),
                ]
            ),
            _FakeResponse(status=200, json_body={"ok": True}),
        ]
    )
    coord.client = api.EnphaseEVClient(session, "SITE", "old", "session=old")
    entered = asyncio.Event()
    finish = asyncio.Event()
    joined = asyncio.Event()

    async def authenticate(*args, **kwargs):
        entered.set()
        await finish.wait()
        return (
            api.AuthTokens(
                cookie="session=new",
                session_id="new",
                access_token="new",
                token_expires_at=9999999999,
            ),
            {},
        )

    login = AsyncMock(side_effect=authenticate)
    monkeypatch.setattr(auth_refresh_runtime, "async_authenticate", login)

    async def refresh():
        if entered.is_set():
            joined.set()
        return await coord._handle_client_unauthorized()

    coord.client.set_reauth_callback(refresh)

    async def request():
        return await coord.client._json("GET", "https://example.test/service/test")

    first = asyncio.create_task(request())
    second = None
    try:
        await asyncio.wait_for(entered.wait(), 1)
        if recent_success:
            finish.set()
            assert await asyncio.wait_for(first, 1) == {"ok": True}
        second = asyncio.create_task(request())
        await asyncio.wait_for(joined.wait(), 1)
        finish.set()
        assert await asyncio.wait_for(first, 1) == {"ok": True}
        assert await asyncio.wait_for(second, 1) == {"ok": True}
    finally:
        finish.set()
        await asyncio.gather(
            first, *([second] if second else []), return_exceptions=True
        )
    login.assert_awaited_once()
    assert [call[2]["headers"]["e-auth-token"] for call in session.calls] == (
        ["old", "new", "new", "new"] if recent_success else ["old", "old", "new", "new"]
    )


@pytest.mark.asyncio
async def test_login_wall_preserves_battery_variant_without_stored_credentials(
    coordinator_factory,
):
    from .test_api_client_methods import _login_wall_response

    coord = coordinator_factory()
    coord._remember_password = False
    session = _FakeSession(
        [
            _login_wall_response(),
            _FakeResponse(status=200, json_body={"message": "success"}),
        ]
    )
    coord.client = api.EnphaseEVClient(
        session, "SITE", "EAUTH", "_enlighten_4_session=fresh-session"
    )
    coord.client.set_reauth_callback(coord._handle_client_unauthorized)
    result = await coord.client._battery_config_request(
        "GET",
        "https://example.test/service/batteryConfig/api/v1/siteSettings/SITE",
        endpoint_family="profile",
        cache_on_success=True,
    )
    assert result == {"message": "success"}
    assert len(session.calls) == 2
    first, second = [call[2]["headers"] for call in session.calls]
    assert first["Cookie"] == "_enlighten_4_session=fresh-session"
    assert "e-auth-token" not in first
    assert "Cookie" not in second
    assert second["e-auth-token"] == "EAUTH"


@pytest.mark.asyncio
async def test_login_wall_preserves_rejected_refresh_cooldown(
    coordinator_factory,
    monkeypatch,
):
    from homeassistant.helpers.update_coordinator import UpdateFailed
    from custom_components.enphase_ev import auth_refresh_runtime
    from .test_api_client_methods import _login_wall_response

    coord = coordinator_factory()
    coord._email = "synthetic@example.test"
    coord._remember_password = True
    coord._stored_password = "synthetic-password"
    session = _FakeSession([_login_wall_response()])
    coord.client = api.EnphaseEVClient(session, "SITE", "old", "session=old")
    coord.client.set_reauth_callback(coord._handle_client_unauthorized)
    login = AsyncMock(side_effect=api.EnlightenAuthInvalidCredentials())
    monkeypatch.setattr(auth_refresh_runtime, "async_authenticate", login)

    async def request():
        return await coord.client._json("GET", "https://example.test/service/test")

    with pytest.raises(UpdateFailed, match="temporarily blocked") as caught:
        await coord.refresh_runner.async_run_refresh_call("test", "test", request)
    login.assert_awaited_once()
    assert len(session.calls) == 1
    assert coord._auth_block_reason == "login_wall_after_refresh_reject"
    assert 86390 <= caught.value.retry_after <= 86400


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked", [False, True])
async def test_login_wall_preserves_production_auth_failure(
    coordinator_factory, blocked
):
    from homeassistant.helpers.update_coordinator import UpdateFailed
    from .test_api_client_methods import _login_wall_response

    coord = coordinator_factory()
    coord._remember_password = False
    if blocked:
        coord.auth_refresh_runtime.note_login_wall_block(
            reason="too_many_active_sessions"
        )
    session = _FakeSession([_login_wall_response()])
    coord.client = api.EnphaseEVClient(session, "SITE", "old", "session=old")
    coord.client.set_reauth_callback(coord._handle_client_unauthorized)

    async def request():
        return await coord.client._json("GET", "https://example.test/service/test")

    with pytest.raises(UpdateFailed if blocked else ConfigEntryAuthFailed):
        await coord.refresh_runner.async_run_refresh_call("test", "test", request)
    assert len(session.calls) == 1


@pytest.mark.parametrize("mode_received", [True, False])
async def test_secondary_warmup_accepts_legacy_mode_and_unsupported_auth(
    coordinator_factory, mode_received
):
    from custom_components.enphase_ev.evse_runtime import ChargeModeResolution

    coord = coordinator_factory()
    coord.async_set_updated_data(
        {"EVSE": {"charging": False, "default_charge_level": 24, "auth_required": True}}
    )
    coord.iter_serials = Mock(return_value=["EVSE"])
    coord.evse_runtime.async_resolve_charge_modes = AsyncMock(
        return_value={
            "EVSE": (
                "MANUAL"
                if mode_received
                else ChargeModeResolution(source="lookup_failed")
            )
        }
    )
    coord.evse_runtime.async_resolve_green_battery_settings = AsyncMock(return_value={})
    coord.evse_runtime.async_resolve_auth_settings = AsyncMock(
        return_value={"EVSE": (None, None, False, False)}
    )
    coord.evse_runtime.async_resolve_charger_config = AsyncMock(
        return_value={"EVSE": {}}
    )
    await coord.refresh_runner.async_refresh_secondary_evse_state_for_warmup()
    assert coord.data["EVSE"].get("charge_mode_pref") == (
        "MANUAL" if mode_received else None
    )
    assert "charge_mode_pref_source" not in coord.data["EVSE"]
    assert coord.data["EVSE"]["auth_required"] is None
    assert coord.data["EVSE"]["default_charge_level_supported"] is False
    assert "default_charge_level" not in coord.data["EVSE"]


@pytest.mark.parametrize(
    "blocked_read", ["charger_config", "other_charger_auth", "same_charger_scheduler"]
)
async def test_warmup_enables_confirmed_app_auth_without_waiting_for_other_reads(
    hass, config_entry, coordinator_factory, monkeypatch, blocked_read
):
    from custom_components.enphase_ev.const import (
        AUTH_APP_SETTING,
        DEFAULT_CHARGE_LEVEL_SETTING,
    )
    from custom_components.enphase_ev.number import DefaultChargeLevelNumber
    from custom_components.enphase_ev.runtime_data import EnphaseRuntimeData
    from custom_components.enphase_ev.switch import (
        AppAuthenticationSwitch,
        async_setup_entry,
    )

    serials = ["READY", "HELD"] if blocked_read == "other_charger_auth" else ["READY"]
    coord = coordinator_factory(serials=serials)
    config_entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    coord.begin_cached_reload(None)
    confirm_cached_reload_chargers(coord, *serials)
    added = []
    entered, release, published = asyncio.Event(), asyncio.Event(), asyncio.Event()

    def add_entities(entities, **_kwargs):
        added.extend(entities)
        if any(
            isinstance(entity, AppAuthenticationSwitch)
            and entity.unique_id == f"{DOMAIN}_READY_app_authentication"
            for entity in entities
        ):
            published.set()

    await async_setup_entry(hass, config_entry, add_entities)
    assert not any(isinstance(entity, AppAuthenticationSwitch) for entity in added)

    async def read_config(_serial, _requested):
        if blocked_read == "charger_config":
            entered.set()
            await release.wait()
        return [{"key": DEFAULT_CHARGE_LEVEL_SETTING, "value": 16}]

    async def read_mode(_serials):
        if blocked_read == "same_charger_scheduler":
            entered.set()
            await release.wait()
        return {}

    async def read_auth(serial):
        if serial == "HELD":
            entered.set()
            await release.wait()
        return [{"key": AUTH_APP_SETTING, "value": True}]

    evse = coord.evse_runtime
    monkeypatch.setattr(evse, "async_resolve_charge_modes", read_mode)
    monkeypatch.setattr(
        evse, "async_resolve_green_battery_settings", AsyncMock(return_value={})
    )
    config_ready = asyncio.Event()
    unsub = coord.async_add_listener(
        lambda: (
            config_ready.set()
            if DefaultChargeLevelNumber(coord, "READY").available
            else None
        )
    )
    monkeypatch.setattr(
        coord.client, "charger_config", AsyncMock(side_effect=read_config)
    )
    monkeypatch.setattr(
        coord.client,
        "charger_auth_settings",
        AsyncMock(side_effect=read_auth),
    )
    warmup = asyncio.create_task(
        coord.refresh_runner.async_refresh_secondary_evse_state_for_warmup()
    )
    try:
        async with asyncio.timeout(1):
            await entered.wait()
            await published.wait()
            if blocked_read == "same_charger_scheduler":
                await config_ready.wait()
        (switch,) = [
            entity for entity in added if isinstance(entity, AppAuthenticationSwitch)
        ]
        assert switch.available
        assert switch.is_on
        assert not warmup.done()
    finally:
        release.set()
        await warmup
        unsub()
    assert coord.client.charger_auth_settings.await_count == len(serials)


async def test_secondary_warmup_preserves_a_newer_feature_observation(
    coordinator_factory, monkeypatch
):
    coord = coordinator_factory(serials=["EV-1"])
    coord.publish_enrichment({"EV-1": {"green_battery_supported": True}})

    async def read_green(_serials):
        coord.publish_enrichment({"EV-1": {"green_battery_supported": False}})
        return {"EV-1": (True, True)}

    evse = coord.evse_runtime
    monkeypatch.setattr(evse, "async_resolve_green_battery_settings", read_green)
    for method in (
        "async_resolve_charge_modes",
        "async_resolve_auth_settings",
        "async_resolve_charger_config",
    ):
        monkeypatch.setattr(evse, method, AsyncMock(return_value={}))
    await coord.refresh_runner.async_refresh_secondary_evse_state_for_warmup()
    assert coord.data["EV-1"] == {"green_battery_supported": False}


@pytest.mark.parametrize("from_scheduler", [False, True])
async def test_warmup_charge_mode_supersedes_status_inference_only(
    coordinator_factory, monkeypatch, from_scheduler
):
    from custom_components.enphase_ev.evse_runtime import ChargeModeResolution

    coord = coordinator_factory(serials=["EV-1"])
    source = "scheduler_endpoint" if from_scheduler else "schedule_type_fallback"

    async def read_modes(_serials):
        coord.publish_enrichment(
            {
                "EV-1": {
                    "charge_mode_pref": "SCHEDULED_CHARGING",
                    "charge_mode_pref_source": source,
                }
            }
        )
        return {"EV-1": ChargeModeResolution("MANUAL_CHARGING", "scheduler_endpoint")}

    evse = coord.evse_runtime
    monkeypatch.setattr(evse, "async_resolve_charge_modes", read_modes)
    for method in (
        "async_resolve_green_battery_settings",
        "async_resolve_auth_settings",
        "async_resolve_charger_config",
    ):
        monkeypatch.setattr(evse, method, AsyncMock(return_value={}))
    await coord.refresh_runner.async_refresh_secondary_evse_state_for_warmup()
    assert evse.resolve_charge_mode_pref("EV-1") == (
        "SCHEDULED_CHARGING" if from_scheduler else "MANUAL_CHARGING"
    )
    assert coord.data["EV-1"]["charge_mode_pref_source"] == "scheduler_endpoint"


@pytest.mark.parametrize("from_config", [False, True])
@pytest.mark.parametrize("confirmed_level", [None, 16])
async def test_warmup_charger_config_supersedes_summary_default_only(
    coordinator_factory, monkeypatch, from_config, confirmed_level
):
    from custom_components.enphase_ev.const import (
        DEFAULT_CHARGE_LEVEL_SETTING,
        PHASE_SWITCH_CONFIG_SETTING,
    )

    coord = coordinator_factory(serials=["EV-1"])

    async def read_config(_serials, *, keys):
        assert DEFAULT_CHARGE_LEVEL_SETTING in keys
        intervening = {"default_charge_level": 24, PHASE_SWITCH_CONFIG_SETTING: "auto"}
        if from_config:
            intervening.update(
                default_charge_level_supported=True,
                default_charge_level_supported_source="charger_config",
            )
        coord.publish_enrichment({"EV-1": intervening})
        return {
            "EV-1": {
                DEFAULT_CHARGE_LEVEL_SETTING: confirmed_level,
                PHASE_SWITCH_CONFIG_SETTING: "single",
            }
        }

    evse = coord.evse_runtime
    monkeypatch.setattr(evse, "async_resolve_charger_config", read_config)
    for method in (
        "async_resolve_charge_modes",
        "async_resolve_green_battery_settings",
        "async_resolve_auth_settings",
    ):
        monkeypatch.setattr(evse, method, AsyncMock(return_value={}))
    await coord.refresh_runner.async_refresh_secondary_evse_state_for_warmup()
    assert coord.data["EV-1"] == {
        "default_charge_level": 24 if from_config else confirmed_level,
        "default_charge_level_supported": True,
        "default_charge_level_supported_source": "charger_config",
        PHASE_SWITCH_CONFIG_SETTING: "auto",
    }


@pytest.mark.parametrize(
    "error_type", [ConfigEntryAuthFailed, RuntimeError, asyncio.CancelledError]
)
async def test_multi_charger_warmup_preserves_error_and_cancellation(
    coordinator_factory, monkeypatch, error_type
):
    coord = coordinator_factory(serials=["EV-1", "EV-2"])

    async def read_modes(serials):
        if serials == ("EV-1",):
            raise error_type()
        return {}

    evse = coord.evse_runtime
    monkeypatch.setattr(evse, "async_resolve_charge_modes", read_modes)
    for method in (
        "async_resolve_green_battery_settings",
        "async_resolve_auth_settings",
        "async_resolve_charger_config",
    ):
        monkeypatch.setattr(evse, method, AsyncMock(return_value={}))
    with pytest.raises(error_type):
        await coord.refresh_runner.async_refresh_secondary_evse_state_for_warmup()


async def test_unchanged_charger_settings_do_not_notify_startup_listeners(
    coordinator_factory, monkeypatch
):
    coord = coordinator_factory(serials=["EV-1", "EV-2"])

    async def read_modes(serials):
        return {serial: "MANUAL_CHARGING" for serial in serials}

    evse = coord.evse_runtime
    monkeypatch.setattr(evse, "async_resolve_charge_modes", read_modes)
    for method in (
        "async_resolve_green_battery_settings",
        "async_resolve_auth_settings",
        "async_resolve_charger_config",
    ):
        monkeypatch.setattr(evse, method, AsyncMock(return_value={}))
    refreshed = Mock()
    remove_listener = coord.async_add_listener(refreshed)
    try:
        await coord.refresh_runner.async_refresh_secondary_evse_state_for_warmup()
        assert refreshed.call_count == 2
        refreshed.reset_mock()
        await coord.refresh_runner.async_refresh_secondary_evse_state_for_warmup()
        refreshed.assert_not_called()
    finally:
        remove_listener()


@pytest.mark.parametrize("cached_reload", [False, True])
async def test_warmup_timeseries_starts_when_charger_records_first_publish(
    coordinator_factory, monkeypatch, cached_reload
):
    from custom_components.enphase_ev.refresh_plan import WARMUP_EVSE_STAGE

    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    coord.data = {}
    if cached_reload:
        coord.begin_cached_reload(None)
    summary_entered, release_summary, timeseries_entered = (
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )

    async def blocked_summary():
        summary_entered.set()
        await release_summary.wait()
        return [{"serialNumber": serial, "status": "NORMAL"}]

    async def timeseries(**_kwargs):
        timeseries_entered.set()

    monkeypatch.setattr(coord.summary, "async_fetch", blocked_summary)
    monkeypatch.setattr(coord.evse_timeseries, "async_refresh", timeseries)
    for name in (
        "async_resolve_charge_modes",
        "async_resolve_green_battery_settings",
        "async_resolve_auth_settings",
        "async_resolve_charger_config",
    ):
        monkeypatch.setattr(coord.evse_runtime, name, AsyncMock(return_value={}))
    warmup = asyncio.create_task(
        coord.refresh_runner._run_warmup_evse_stage(WARMUP_EVSE_STAGE, {})
    )
    try:
        await asyncio.wait_for(summary_entered.wait(), timeout=1)
        assert not timeseries_entered.is_set()
        coord.publish_enrichment({})
        await asyncio.sleep(0)
        assert not timeseries_entered.is_set()
        if cached_reload:
            coord.publish_enrichment({serial: {"status": "NORMAL"}})
            await asyncio.wait_for(timeseries_entered.wait(), timeout=1)
            assert not release_summary.is_set()
        else:
            release_summary.set()
            await asyncio.wait_for(timeseries_entered.wait(), timeout=1)
    finally:
        release_summary.set()
        await warmup


@pytest.mark.parametrize("second_rollover", [False, True])
async def test_evse_timeseries_warmup_does_not_publish_yesterdays_daily_energy(
    coordinator_factory, monkeypatch, second_rollover
):
    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    day = dt_util.utcnow().replace(hour=23, minute=59)
    today = day + timedelta(minutes=2)
    clock = day
    monkeypatch.setattr(
        "custom_components.enphase_ev.refresh_runner._warmup_local_time", lambda: clock
    )
    coord.data[serial]["evse_daily_energy_kwh"] = 11.0
    pending_reads = asyncio.Queue()
    release_yesterday, release_today = asyncio.Event(), asyncio.Event()

    async def daily(*, start_date):
        pending_reads.put_nowait(start_date)
        if start_date == day:
            await release_yesterday.wait()
            return {serial: {"energy_kwh": 12.0}}
        await release_today.wait()
        return {serial: {"energy_kwh": 2.0}}

    daily_read = AsyncMock(side_effect=daily)
    lifetime = AsyncMock(return_value={serial: {"energy_kwh": 100.0}})
    monkeypatch.setattr(coord.client, "evse_timeseries_daily_energy", daily_read)
    monkeypatch.setattr(coord.client, "evse_timeseries_lifetime_energy", lifetime)
    warmup = asyncio.create_task(
        coord.refresh_runner.async_refresh_evse_timeseries_for_warmup()
    )
    try:
        assert await asyncio.wait_for(pending_reads.get(), timeout=1) == day
        clock = today
        release_yesterday.set()
        assert await asyncio.wait_for(pending_reads.get(), timeout=1) == today
        assert "evse_daily_energy_kwh" not in coord.data[serial]
        assert coord.data[serial]["evse_lifetime_energy_kwh"] == 100.0
        if second_rollover:
            clock += timedelta(days=1)
    finally:
        release_yesterday.set()
        release_today.set()
        await warmup
    assert coord.data[serial].get("evse_daily_energy_kwh") == (
        None if second_rollover else 2.0
    )
    assert daily_read.await_count == 2
    lifetime.assert_awaited_once()


@pytest.mark.parametrize("summary_first", [False, True])
async def test_cold_recovery_starts_timeseries_while_optional_work_is_held(
    hass, config_entry, coordinator_factory, monkeypatch, summary_first
):
    coord = coordinator_factory()
    coord.config_entry = config_entry
    registry = er.async_get(hass)
    site_power = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        "site-power",
        config_entry=config_entry,
        translation_key="site_consumption_power",
    )
    serial = "late-charger"
    coord.serials.clear()
    coord._configured_serials.clear()
    coord._selected_type_keys = {"iqevse"}
    coord.data = {}
    coord.begin_setup_tracking(monotonic(), {}, {})
    readiness = coord.startup_readiness
    history_started, release_history = asyncio.Event(), asyncio.Event()
    summary_started, release_summary = asyncio.Event(), asyncio.Event()

    async def read_history():
        history_started.set()
        await release_history.wait()

    async def read_summary(**_kwargs):
        summary_started.set()
        await release_summary.wait()
        return [{"serialNumber": serial, "status": "NORMAL"}]

    monkeypatch.setattr(
        coord,
        "_async_read_core_status",
        AsyncMock(
            side_effect=[
                server_error(503),
                {},
                {"evChargerData": [{"sn": serial, "charging": False}]},
            ]
        ),
    )
    monkeypatch.setattr(coord.refresh_runner, "async_start_startup_power", AsyncMock())
    monkeypatch.setattr(coord.energy, "_async_refresh_site_energy", AsyncMock())
    monkeypatch.setattr(coord.client, "summary_v2", AsyncMock(return_value=[]))
    daily_read = AsyncMock(return_value={serial: {"energy_kwh": 2.0}})
    monkeypatch.setattr(coord.client, "evse_timeseries_daily_energy", daily_read)
    monkeypatch.setattr(
        coord.client, "evse_timeseries_lifetime_energy", AsyncMock(return_value={})
    )
    monkeypatch.setattr(coord, "_schedule_session_enrichment", Mock())
    history = None
    try:
        config_entry._async_set_state(hass, ConfigEntryState.SETUP_IN_PROGRESS, None)
        await coord.async_bootstrap_first_refresh()
        assert not coord.evse_status_available
        coord.evse_status_health.stop()
        coord.start_startup_readiness()
        hass.states.async_set(
            site_power.entity_id,
            "100",
            {"sampled_at_utc": dt_util.utcnow().isoformat()},
        )
        await hass.async_block_till_done()
        assert readiness.diagnostics()["site_power"]["live_entities"] == 1
        coord.finish_startup_readiness_warmup()
        assert readiness._stop_registry is not None

        # An inconclusive response cannot reopen controls before discovery.
        with monkeypatch.context() as inconclusive:
            # Leave site-wide energy uncached so recovery must acquire it.
            inconclusive.setattr(
                coord, "_async_run_post_session_refresh_pipeline", AsyncMock()
            )
            await coord.async_refresh()
        assert not coord.evse_status_available
        assert not coord.has_authoritative_evse_status()
        assert readiness._stop_registry is not None
        assert not coord.data
        daily_read.assert_not_awaited()

        if summary_first:
            coord._devices_inventory_ready = False
            coord.summary.invalidate()
            monkeypatch.setattr(
                coord.client,
                "summary_v2",
                AsyncMock(
                    return_value=[
                        {
                            "serialNumber": serial,
                            "status": "NORMAL",
                            "lastReportedAt": dt_util.utcnow().isoformat(),
                        }
                    ]
                ),
            )
            await coord.refresh_runner.async_refresh_evse_summary_for_warmup()
            # An outage summary cannot discover a previously untracked charger.
            assert serial not in coord.data
            assert serial not in coord.serials

        monkeypatch.setattr(coord.summary, "async_fetch", read_summary)
        history_read = AsyncMock(side_effect=read_history)
        monkeypatch.setattr(
            coord.system_events_runtime, "async_refresh_history", history_read
        )
        monkeypatch.setattr(
            coord.system_events_runtime, "history_refresh_due", Mock(return_value=True)
        )
        history = asyncio.create_task(
            coord.refresh_runner.async_run_refresh_plan(
                {}, plan=RefreshPlan(stages=(WARMUP_HISTORY_STAGE,))
            )
        )
        post_status = coord._async_run_post_status_refresh_pipeline

        async def publish_before_core_is_committed(context):
            assert coord.startup_core_discovery_pending
            coord.publish_runtime_state_update("inventory")
            daily_read.assert_not_awaited()
            await post_status(context)

        async with asyncio.timeout(2):
            await history_started.wait()
            with monkeypatch.context() as early_publish:
                early_publish.setattr(
                    coord,
                    "_async_run_post_status_refresh_pipeline",
                    publish_before_core_is_committed,
                )
                await coord.async_refresh()
            await summary_started.wait()
        assert coord.data[serial]["actual_charging"] is False
        assert coord.evse_status_available
        assert coord.has_authoritative_evse_status()
        assert not release_history.is_set()
        history_read.assert_awaited_once()
        assert readiness._stop_registry is not None

        status = registry.async_get_or_create(
            "sensor",
            DOMAIN,
            f"{DOMAIN}_{serial}_status",
            config_entry=config_entry,
            translation_key="status",
        )
        registry.async_get_or_create(
            "sensor",
            DOMAIN,
            f"{DOMAIN}_{serial}_power",
            config_entry=config_entry,
            translation_key="power",
            disabled_by=er.RegistryEntryDisabler.USER,
        )
        release_summary.set()
        release_history.set()
        await history
        await hass.async_block_till_done(wait_background_tasks=True)
        assert coord.data[serial]["evse_daily_energy_kwh"] == 2.0
        daily_read.assert_awaited_once()

        hass.states.async_set(status.entity_id, "Normal", {"status_raw": "NORMAL"})
        await hass.async_block_till_done()
        assert readiness.diagnostics()["charger_status"]["live_entities"] == 1
        assert readiness._stop_registry is None
    finally:
        release_summary.set()
        release_history.set()
        if history is not None:
            await history
        coord.evse_status_health.stop()
        readiness.stop()


async def test_startup_power_failure_logging_redacts_original_error(
    coordinator_factory, caplog
):
    import logging

    coord = coordinator_factory()
    failed = asyncio.get_running_loop().create_future()
    failed.set_exception(RuntimeError(f"power request failed for site {coord.site_id}"))
    with caplog.at_level(logging.DEBUG):
        await coord.refresh_runner._collect_power_timings(failed, {})
    assert "power request failed" in caplog.text
    assert coord.site_id not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)


async def test_summary_without_charger_timestamp_derives_power_from_accepted_response(
    coordinator_factory, monkeypatch
):
    from datetime import timedelta
    from homeassistant.util import dt as dt_util
    from custom_components.enphase_ev.const import EVSE_LIVE_POWER

    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    observed_at = dt_util.utcnow()
    monkeypatch.setattr(dt_util, "utcnow", lambda: observed_at)
    coord.data = {
        serial: {
            "actual_charging": True,
            "sampled_at_ts": observed_at.timestamp(),
        }
    }
    coord.client.summary_v2 = AsyncMock(
        side_effect=[
            [{"serialNumber": serial, "lifeTimeConsumption": 40.0}],
            [{"serialNumber": serial, "lifeTimeConsumption": 40.1}],
        ]
    )

    await coord.refresh_runner.async_refresh_evse_summary_for_warmup()
    assert EVSE_LIVE_POWER not in coord.data[serial]
    assert coord.data[serial]["derived_power_method"] == "seeded"
    observed_at += timedelta(seconds=60)
    coord.summary.invalidate()
    await coord.refresh_runner.async_refresh_evse_summary_for_warmup()

    assert coord.data[serial]["derived_power_w"] == 6000
    assert coord.data[serial]["derived_last_energy_ts"] == observed_at.timestamp()
    assert EVSE_LIVE_POWER in coord.data[serial]


async def test_startup_session_history_ignores_results_for_replaced_session_day(
    coordinator_factory, monkeypatch
):
    from datetime import timedelta
    from homeassistant.util import dt as dt_util
    from custom_components.enphase_ev.const import EVSE_SESSION_HISTORY_DAY

    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    now = dt_util.now()
    yesterday = now - timedelta(days=1)
    coord.data = {serial: {"charging": False, "session_end": yesterday.timestamp()}}

    async def yesterday_history(_serials, day, **_kwargs):
        assert day.date() == yesterday.date()
        coord.publish_enrichment({serial: {"charging": True}})
        return {serial: [{"energy_kwh": 7}]}

    monkeypatch.setattr(coord.evse_runtime, "async_enrich_sessions", yesterday_history)
    await coord.refresh_runner.async_refresh_session_state_for_warmup()
    assert coord.data[serial] == {"charging": True}

    latest_yesterday = {
        EVSE_SESSION_HISTORY_DAY: yesterday.date().isoformat(),
        "energy_today_sessions": [{"energy_kwh": 7}],
        "energy_today_sessions_kwh": 7,
    }
    coord.publish_enrichment({serial: latest_yesterday})
    core_today = {serial: {"charging": True, "energy_today_sessions_kwh": 2}}
    coord.session_history.reconcile_poll_results(core_today, {})
    assert core_today[serial]["energy_today_sessions_kwh"] == 2

    coord.publish_enrichment(
        {
            serial: {
                **latest_yesterday,
                EVSE_SESSION_HISTORY_DAY: now.date().isoformat(),
            }
        }
    )
    coord.session_history.reconcile_poll_results(core_today, {})
    assert core_today[serial]["energy_today_sessions_kwh"] == 7
    baseline = dict(coord.data)
    core_today[serial]["energy_today_sessions_kwh"] = 8
    coord.session_history.reconcile_poll_results(core_today, baseline)
    assert core_today[serial]["energy_today_sessions_kwh"] == 8


async def test_cached_reload_accepts_fresh_summary_during_status_cooldown(
    coordinator_factory, monkeypatch
):
    import time
    from homeassistant.helpers.update_coordinator import UpdateFailed
    from homeassistant.util import dt as dt_util
    from custom_components.enphase_ev.cloud_retry import ReadCooldown
    from custom_components.enphase_ev.sensor import (
        EnphaseElectricalPhaseSensor,
        EnphaseStatusSensor,
    )
    from custom_components.enphase_ev.switch import ChargingSwitch

    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    now = dt_util.utcnow()
    expiry = now + timedelta(minutes=1)
    coord.begin_cached_reload(None)
    coord.evse_status_health.restore_cooldown(ReadCooldown(time.monotonic() + 120, 1))
    monkeypatch.setattr(coord.summary, "read_deadline", lambda: expiry)
    coord.publish_enrichment({serial: {"status": "available", "phase_mode": "1P"}})
    assert not EnphaseStatusSensor(coord, serial).available

    coord.client.summary_v2 = AsyncMock(
        return_value=[
            {
                "serialNumber": serial,
                "status": "available",
                "phaseMode": "1P",
                "lastReportedAt": now.isoformat(),
            }
        ]
    )
    await coord.refresh_runner.async_refresh_evse_summary_for_warmup()
    coord.async_set_update_error(UpdateFailed("core refresh failed"))
    assert EnphaseStatusSensor(coord, serial).available
    assert EnphaseElectricalPhaseSensor(coord, serial).available
    assert not ChargingSwitch(coord, serial).available

    monkeypatch.setattr(dt_util, "utcnow", lambda: expiry)
    assert not EnphaseStatusSensor(coord, serial).available
    assert not EnphaseElectricalPhaseSensor(coord, serial).available
    core = {serial: {"actual_charging": True}}
    coord._preserve_reload_enrichment(core)
    assert "status" not in core[serial]
    assert "phase_mode" not in core[serial]


def test_reload_restores_recent_summary_during_core_status_cooldown(
    coordinator_factory, monkeypatch
):
    import time
    from homeassistant.helpers.update_coordinator import UpdateFailed
    from custom_components.enphase_ev.cloud_retry import ReadCooldown
    from custom_components.enphase_ev.reload_snapshot import ReloadSnapshot
    from custom_components.enphase_ev.sensor import (
        EnphaseElectricalPhaseSensor,
        EnphaseStatusSensor,
    )
    from custom_components.enphase_ev.switch import ChargingSwitch

    previous = coordinator_factory()
    serial = previous.iter_serials()[0]
    expiry = dt_util.utcnow() + timedelta(minutes=1)
    monkeypatch.setattr(previous.summary, "read_deadline", lambda: expiry)
    update = {}
    previous.apply_warmup_evse_summary(
        [
            {
                "serialNumber": serial,
                "status": "available",
                "phaseMode": "1P",
                "lastReportedAt": dt_util.utcnow().isoformat(),
            }
        ],
        update,
    )
    previous.publish_enrichment(update)
    previous.evse_status_health.restore_cooldown(
        ReadCooldown(time.monotonic() + 120, 1)
    )

    current = coordinator_factory()
    ReloadSnapshot.capture(previous).apply(current)
    current.async_set_update_error(UpdateFailed("core refresh failed"))
    assert not current.evse_status_available
    assert EnphaseStatusSensor(current, serial).available
    assert EnphaseElectricalPhaseSensor(current, serial).available
    assert not ChargingSwitch(current, serial).available

    monkeypatch.setattr(dt_util, "utcnow", lambda: expiry)
    assert not EnphaseStatusSensor(current, serial).available
    assert not EnphaseElectricalPhaseSensor(current, serial).available


@pytest.mark.parametrize("summary_owned", [False, True])
def test_last_reported_reload_respects_timestamp_source(
    coordinator_factory, monkeypatch, summary_owned
):
    from custom_components.enphase_ev.const import EVSE_STATUS_VALID_UNTIL
    from custom_components.enphase_ev.reload_snapshot import ReloadSnapshot
    from custom_components.enphase_ev.sensor import EnphaseLastReportedSensor

    previous = coordinator_factory()
    serial = previous.iter_serials()[0]
    now = dt_util.utcnow()
    summary_expiry = now + timedelta(seconds=5)
    payload = {
        serial: {
            EVSE_STATUS_VALID_UNTIL: now + timedelta(minutes=1),
            "last_reported_at": None if summary_owned else now.isoformat(),
            "reporting_interval": 5,
            "connection": "WIFI",
            "is_connected": True,
        }
    }
    if summary_owned:
        monkeypatch.setattr(previous.summary, "read_deadline", lambda: summary_expiry)
        previous.apply_warmup_evse_summary(
            [{"serialNumber": serial, "lastReportedAt": now.isoformat()}], payload
        )
    previous.publish_enrichment(payload)
    current = coordinator_factory()
    ReloadSnapshot.capture(previous).apply(current)
    sensor = EnphaseLastReportedSensor(current, serial)
    assert sensor.available
    assert all(value is None for value in sensor.extra_state_attributes.values())

    if summary_owned:
        for incoming_report in (now - timedelta(seconds=1), now + timedelta(seconds=1)):
            core = {serial: {"last_reported_at": incoming_report.isoformat()}}
            current._preserve_reload_enrichment(core)
            assert (
                core[serial]["last_reported_at"]
                == max(now, incoming_report).isoformat()
            )

    monkeypatch.setattr(dt_util, "utcnow", lambda: summary_expiry)
    assert current.evse_read_status_available
    assert sensor.available is (not summary_owned)


def test_expired_summary_keeps_core_report_and_stale_phase_has_no_live_marker():
    from custom_components.enphase_ev.const import (
        EVSE_LAST_REPORT_FALLBACK,
        EVSE_SUMMARY_READ_FIELDS,
    )
    from custom_components.enphase_ev.summary import apply_summary_read_fields

    now = dt_util.utcnow()
    phase = {}
    apply_summary_read_fields(
        phase,
        {"phaseMode": 3},
        cached_reload=False,
        using_stale=True,
        valid_until=now,
        preserve_missing=True,
    )
    assert phase == {"phase_mode": 3}
    row = {"last_reported_at": now.isoformat(), EVSE_LAST_REPORT_FALLBACK: True}
    apply_summary_read_fields(
        row,
        {"lastReportedAt": now + timedelta(seconds=1)},
        cached_reload=True,
        using_stale=True,
        valid_until=now - timedelta(seconds=1),
    )
    assert row["last_reported_at"] == now.isoformat()
    assert row[EVSE_LAST_REPORT_FALLBACK]
    assert EVSE_SUMMARY_READ_FIELDS["last_reported_at"].valid_until not in row


async def test_summary_diagnostic_attributes_keep_their_own_deadline_on_reload(
    coordinator_factory, monkeypatch
):
    from custom_components.enphase_ev.const import EVSE_STATUS_VALID_UNTIL
    from custom_components.enphase_ev.reload_snapshot import ReloadSnapshot
    from custom_components.enphase_ev.sensor import (
        EnphaseElectricalPhaseSensor,
        EnphaseStatusSensor,
    )

    previous = coordinator_factory()
    serial = previous.iter_serials()[0]
    now = dt_util.utcnow()
    summary_until = now + timedelta(seconds=5)
    previous.publish_enrichment(
        {
            serial: {
                "faulted": True,
                "status": "normal",
                "phase_mode": 3,
                EVSE_STATUS_VALID_UNTIL: now + timedelta(minutes=1),
            }
        }
    )
    monkeypatch.setattr(previous.summary, "read_deadline", lambda: summary_until)
    monkeypatch.setattr(
        previous.summary,
        "async_fetch",
        AsyncMock(
            return_value=[
                {
                    "serialNumber": serial,
                    "commissioningStatus": 0,
                    "dlbEnabled": True,
                }
            ]
        ),
    )
    await previous.refresh_runner.async_refresh_evse_summary_for_warmup()
    current = coordinator_factory()
    ReloadSnapshot.capture(previous).apply(current)
    status = EnphaseStatusSensor(current, serial)
    phase = EnphaseElectricalPhaseSensor(current, serial)
    assert status.extra_state_attributes["commissioned"] is False
    assert phase.extra_state_attributes["dlb_enabled"] is True

    monkeypatch.setattr(dt_util, "utcnow", lambda: summary_until)
    assert status.extra_state_attributes["commissioned"] is None
    assert status.extra_state_attributes["charger_problem"] is True
    assert phase.extra_state_attributes["dlb_enabled"] is None


async def test_summary_cadence_cannot_change_the_original_deadline():
    from custom_components.enphase_ev.summary import SummaryStore

    client = Mock(summary_v2=AsyncMock(return_value=[{"serialNumber": "EV1"}]))
    store = SummaryStore(lambda: client)
    assert store.prepare_refresh(want_fast=True, target_interval=5)
    await store.async_fetch()
    original = store.observed_at + timedelta(seconds=5)
    assert store.read_deadline() == original

    assert not store.prepare_refresh(want_fast=False, target_interval=None)
    assert store.read_deadline() == original
    await store.async_fetch()
    client.summary_v2.assert_awaited_once()
    store.invalidate()
    assert store.read_deadline() is None


@pytest.mark.parametrize("warmup", [True, False])
@pytest.mark.parametrize("expired", [True, False])
async def test_cached_summary_fallback_respects_its_original_deadline(
    coordinator_factory, monkeypatch, warmup, expired
):
    from custom_components.enphase_ev.const import EVSE_SUMMARY_READ_FIELDS

    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    now = dt_util.utcnow().replace(microsecond=0)
    core_report = now - timedelta(minutes=2)
    summary_report = now - timedelta(minutes=1)
    expiry = now + timedelta(seconds=-1 if expired else 20)
    coord.begin_cached_reload(None)
    monkeypatch.setattr(
        coord,
        "_async_read_core_status",
        AsyncMock(
            return_value={
                "evChargerData": [
                    {
                        "sn": serial,
                        "charging": False,
                        "lst_rpt_at": core_report.isoformat(),
                    }
                ],
            }
        ),
    )
    await coord.async_refresh()
    coord.summary._state["using_stale"] = True
    monkeypatch.setattr(coord.summary, "read_deadline", lambda: expiry)
    monkeypatch.setattr(
        coord.summary,
        "async_fetch",
        AsyncMock(
            return_value=[
                {
                    "serialNumber": serial,
                    "phaseMode": "1P",
                    "status": "available",
                    "commissioningStatus": 0,
                    "dlbEnabled": True,
                    "lastReportedAt": summary_report.isoformat(),
                }
            ]
        ),
    )
    if warmup:
        await coord.refresh_runner.async_refresh_evse_summary_for_warmup()
    else:
        await coord.async_refresh()

    row = coord.data[serial]
    assert row.get("status") == (None if expired else "available")
    assert row.get("phase_mode") == (None if expired else "1P")
    assert row.get("dlb_enabled") == (None if expired else True)
    assert (
        row["last_reported_at"]
        == (core_report if expired else summary_report).isoformat()
    )
    for keys in EVSE_SUMMARY_READ_FIELDS.values():
        assert keys.live_value not in row
        assert row.get(keys.restored_until) == (None if expired else expiry)


async def test_cached_summary_expiry_and_identical_recovery_notify_listeners(
    coordinator_factory, monkeypatch
):
    from custom_components.enphase_ev.const import EVSE_SUMMARY_READ_FIELDS
    from custom_components.enphase_ev.sensor import EnphaseStatusSensor

    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    now = dt_util.utcnow()
    deadline = now + timedelta(seconds=5)
    timers = []

    def schedule(_hass, _delay, callback):
        timers.append(callback)
        return lambda: None

    coord.begin_cached_reload(None)
    confirm_cached_reload_chargers(coord, serial)
    monkeypatch.setattr(
        "custom_components.enphase_ev.evse_runtime.async_call_later", schedule
    )
    monkeypatch.setattr(coord.summary, "read_deadline", lambda: deadline)
    data = deepcopy(dict(coord.data))
    coord.apply_warmup_evse_summary(
        [{"serialNumber": serial, "status": "available"}], data
    )
    coord.publish_enrichment(data)
    assert EnphaseStatusSensor(coord, serial).available
    observed = []
    remove = coord.async_add_listener(
        lambda: observed.append(EnphaseStatusSensor(coord, serial).available)
    )
    try:
        monkeypatch.setattr(dt_util, "utcnow", lambda: deadline)
        timers[-1](deadline)
        assert observed == [False]

        renewed = deepcopy(dict(coord.data))
        renewed[serial][EVSE_SUMMARY_READ_FIELDS["status"].valid_until] = (
            deadline + timedelta(seconds=5)
        )
        monkeypatch.setattr(
            coord, "_async_update_data_impl", AsyncMock(return_value=renewed)
        )
        await coord.async_refresh()
        assert observed == [False, True]
    finally:
        remove()


@pytest.mark.parametrize("summary_age", [60, 0])
async def test_late_summary_preserves_a_current_core_last_report(
    coordinator_factory, monkeypatch, summary_age
):
    from custom_components.enphase_ev.const import EVSE_SUMMARY_READ_FIELDS

    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    now = dt_util.utcnow()
    started, release = asyncio.Event(), asyncio.Event()

    async def blocked_summary():
        started.set()
        await release.wait()
        timestamp = (now - timedelta(seconds=summary_age)).strftime(
            "%Y-%m-%dT%H:%M:%S.%fZ[UTC]"
        )
        return [{"serialNumber": serial, "lastReportedAt": timestamp}]

    monkeypatch.setattr(coord.summary, "async_fetch", blocked_summary)
    monkeypatch.setattr(
        coord.summary, "read_deadline", lambda: now + timedelta(seconds=10)
    )
    warmup = asyncio.create_task(
        coord.refresh_runner.async_refresh_evse_summary_for_warmup()
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        coord.publish_enrichment({serial: {"last_reported_at": now.isoformat()}})
    finally:
        release.set()
        await warmup

    row = coord.data[serial]
    assert row["last_reported_at"] == now.isoformat()
    assert EVSE_SUMMARY_READ_FIELDS["last_reported_at"].valid_until not in row


@pytest.mark.parametrize("numeric", [False, True])
async def test_core_last_report_is_published_in_utc_without_requiring_summary(
    coordinator_factory, monkeypatch, numeric
):
    from datetime import timezone

    from custom_components.enphase_ev.sensor import EnphaseLastReportedSensor

    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    now = dt_util.utcnow().replace(microsecond=0)
    reported = (
        int(now.timestamp())
        if numeric
        else now.astimezone(timezone(timedelta(hours=10))).isoformat()
    )
    coord.begin_cached_reload(None)
    monkeypatch.setattr(
        coord,
        "_async_read_core_status",
        AsyncMock(
            return_value={"evChargerData": [{"sn": serial, "lst_rpt_at": reported}]}
        ),
    )
    coord.async_set_updated_data(await coord._async_update_data())
    report = EnphaseLastReportedSensor(coord, serial)
    assert report.available
    assert report.native_value == now


async def test_boolean_is_not_a_charger_last_report(coordinator_factory, monkeypatch):
    from custom_components.enphase_ev.sensor import EnphaseLastReportedSensor

    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    coord.begin_cached_reload(None)
    monkeypatch.setattr(
        coord,
        "_async_read_core_status",
        AsyncMock(
            return_value={
                "evChargerData": [{"sn": serial, "lst_rpt_at": True}],
            }
        ),
    )
    await coord.async_refresh()
    monkeypatch.setattr(
        coord.summary, "read_deadline", lambda: dt_util.utcnow() + timedelta(minutes=1)
    )
    coord.apply_warmup_evse_summary(
        [{"serialNumber": serial, "lastReportedAt": True}], coord.data
    )
    report = EnphaseLastReportedSensor(coord, serial)
    assert not report.available
    assert report.native_value is None


@pytest.mark.parametrize("summary_first", [True, False])
async def test_charger_report_takes_precedence_over_the_status_response_time(
    coordinator_factory, monkeypatch, summary_first
):
    from custom_components.enphase_ev.const import EVSE_LAST_REPORT_FALLBACK
    from custom_components.enphase_ev.sensor import EnphaseLastReportedSensor

    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    now = dt_util.utcnow().replace(microsecond=0)
    reported = now - timedelta(minutes=1)
    coord.begin_cached_reload(None)
    monkeypatch.setattr(
        coord,
        "_async_read_core_status",
        AsyncMock(
            return_value={
                "ts": int(now.timestamp() * 1000),
                "evChargerData": [{"sn": serial, "charging": False}],
            }
        ),
    )
    monkeypatch.setattr(
        coord.summary,
        "async_fetch",
        AsyncMock(
            return_value=[
                {"serialNumber": serial, "lastReportedAt": reported.isoformat()}
            ]
        ),
    )
    monkeypatch.setattr(
        coord.summary, "read_deadline", lambda: now + timedelta(minutes=1)
    )
    if summary_first:
        await coord.refresh_runner.async_refresh_evse_summary_for_warmup()
    await coord.async_refresh()
    if not summary_first:
        assert coord.data[serial][EVSE_LAST_REPORT_FALLBACK] is True
        await coord.refresh_runner.async_refresh_evse_summary_for_warmup()

    sensor = EnphaseLastReportedSensor(coord, serial)
    assert sensor.available
    assert sensor.native_value == reported
    assert EVSE_LAST_REPORT_FALLBACK not in coord.data[serial]


async def test_lifetime_power_expires_while_reload_waits_for_core_and_stays_expired(
    coordinator_factory, monkeypatch
):
    from homeassistant.helpers.update_coordinator import UpdateFailed
    from custom_components.enphase_ev.const import (
        EVSE_LIVE_POWER,
        EVSE_POWER_VALID_UNTIL,
        EVSE_STATUS_VALID_UNTIL,
    )
    from custom_components.enphase_ev.evse_power import evse_power_reading_key
    from custom_components.enphase_ev.sensor import EnphasePowerSensor

    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    now = dt_util.utcnow()
    status_expiry = now + timedelta(seconds=30)
    expiry = now + timedelta(minutes=1)
    coord.begin_cached_reload(status_expiry)
    derived = {
        "actual_charging": True,
        "derived_power_w": 4000,
        "derived_power_method": "lifetime_energy_window",
        "derived_last_sample_ts": now.timestamp(),
        EVSE_POWER_VALID_UNTIL: expiry,
        EVSE_STATUS_VALID_UNTIL: status_expiry,
    }
    coord.publish_enrichment(
        {serial: {**derived, EVSE_LIVE_POWER: evse_power_reading_key(derived)}}
    )
    coord.async_set_update_error(UpdateFailed("core refresh failed"))
    power = EnphasePowerSensor(coord, serial)
    assert power.available
    assert power.native_value == 4000
    assert power.extra_state_attributes["actual_charging"] is True
    monkeypatch.setattr(dt_util, "utcnow", lambda: status_expiry)
    assert power.available
    assert power.native_value == 4000
    assert power.extra_state_attributes["actual_charging"] is None
    monkeypatch.setattr(dt_util, "utcnow", lambda: expiry)
    assert not EnphasePowerSensor(coord, serial).available

    coord.evse_runtime.confirm_reload_status(())
    coord.last_update_success = True
    core = {serial: dict(derived)}
    coord._preserve_reload_enrichment(core)
    coord.publish_enrichment(core)
    assert not EnphasePowerSensor(coord, serial).available


def test_reload_keeps_recent_core_and_power_readings_during_failed_first_poll(
    coordinator_factory, monkeypatch
):
    from homeassistant.helpers.update_coordinator import UpdateFailed
    from custom_components.enphase_ev.binary_sensor import (
        ChargingBinarySensor,
        ConnectedBinarySensor,
        PluggedInBinarySensor,
    )
    from custom_components.enphase_ev.const import (
        EVSE_POWER_VALID_UNTIL,
        EVSE_STATUS_VALID_UNTIL,
    )
    from custom_components.enphase_ev.reload_snapshot import ReloadSnapshot
    from custom_components.enphase_ev.sensor import (
        EnphaseLastReportedSensor,
        EnphasePowerSensor,
    )
    from custom_components.enphase_ev.switch import ChargingSwitch

    previous = coordinator_factory()
    serial = previous.iter_serials()[0]
    now = dt_util.utcnow()
    expiry = now + timedelta(minutes=1)
    previous.publish_enrichment(
        {
            serial: {
                "actual_charging": True,
                "connected": True,
                "plugged": True,
                "last_reported_at": now.isoformat(),
                "derived_power_w": 4000,
                "derived_power_method": "lifetime_energy_window",
                "derived_last_sample_ts": now.timestamp(),
                EVSE_POWER_VALID_UNTIL: expiry,
                EVSE_STATUS_VALID_UNTIL: expiry,
            }
        }
    )
    current = coordinator_factory()
    ReloadSnapshot.capture(previous).apply(current)
    current.async_set_update_error(UpdateFailed("core refresh failed"))

    power = EnphasePowerSensor(current, serial)
    assert power.available
    assert power.native_value == 4000
    status = EnphaseLastReportedSensor(current, serial)
    binaries = [
        cls(current, serial)
        for cls in (ChargingBinarySensor, ConnectedBinarySensor, PluggedInBinarySensor)
    ]
    assert status.available and status.native_value == now
    assert all(entity.available and entity.is_on for entity in binaries)
    assert not ChargingSwitch(current, serial).available
    monkeypatch.setattr(dt_util, "utcnow", lambda: expiry)
    assert not power.available
    assert not status.available
    assert all(not entity.available for entity in binaries)


def test_reload_does_not_treat_fresh_identity_as_an_idle_power_sample(
    coordinator_factory,
):
    from custom_components.enphase_ev.const import EVSE_STATUS_VALID_UNTIL
    from custom_components.enphase_ev.reload_snapshot import ReloadSnapshot
    from custom_components.enphase_ev.sensor import EnphasePowerSensor

    previous = coordinator_factory()
    serial = previous.iter_serials()[0]
    status_expiry = dt_util.utcnow() + timedelta(minutes=1)
    previous.publish_enrichment(
        {
            serial: {
                "derived_power_w": 0,
                "derived_power_method": "idle",
                EVSE_STATUS_VALID_UNTIL: status_expiry,
            }
        }
    )
    snapshot = ReloadSnapshot.capture(previous)
    assert snapshot.charger_read_expires_utc == status_expiry

    current = coordinator_factory()
    snapshot.apply(current)
    assert current.evse_read_status_available
    assert not EnphasePowerSensor(current, serial).available


async def test_retired_coordinator_does_not_request_background_refresh(
    coordinator_factory,
):
    coord = coordinator_factory()
    assert coord.startup_readiness is None
    coord.start_startup_readiness()
    coord.mark_runtime_stopped()
    await coord.async_request_background_refresh()


def test_evse_status_freshness_requires_a_timezone_aware_observation(
    coordinator_factory,
):
    coord = coordinator_factory()
    accepted = dt_util.utcnow()
    read_deadline = coord.evse_runtime.status_read_deadline
    assert read_deadline(None) is None
    assert read_deadline(accepted.replace(tzinfo=None)) is None
    assert read_deadline(accepted) == accepted + timedelta(
        seconds=coord._status_stale_window_s()
    )


@pytest.mark.parametrize(
    "family",
    [
        "inventory",
        "battery_site_settings",
        "battery_backup_history",
        "battery_settings",
        "battery_schedules",
        "system_events",
        "tariff",
        "hems",
        "inverters",
    ],
)
@pytest.mark.parametrize("retire", [False, True])
async def test_startup_and_poll_share_optional_reads(
    coordinator_factory, monkeypatch, family, retire
):
    coord = coordinator_factory()
    started = asyncio.Event()
    release = asyncio.Event()

    async def fetch(*args, **kwargs):
        started.set()
        await release.wait()
        return {
            "inventory": {
                "result": [
                    {"type": "encharge", "devices": [{"serial_number": "new-battery"}]}
                ]
            },
            "battery_site_settings": {"hasEncharge": True},
            "battery_backup_history": {"histories": []},
            "battery_settings": {"data": {"systemTask": False}},
            "battery_schedules": {"cfg": {"details": []}},
            "system_events": {"events": []},
            "tariff": (None, {}),
            "hems": {"result": []},
            "inverters": {"inverters": [], "total": 0},
        }[family]

    getter = AsyncMock(side_effect=fetch)
    if family == "inventory":
        coord.client.devices_inventory = getter
        coord._devices_inventory_cache_until = None
        refresh = coord.inventory_runtime._async_refresh_devices_inventory
    elif family == "battery_site_settings":
        coord.client.battery_site_settings = getter
        coord._battery_site_settings_cache_until = None
        refresh = coord.battery_runtime.async_refresh_battery_site_settings
    elif family == "battery_backup_history":
        coord.client.battery_backup_history = getter
        coord._battery_backup_history_cache_until = None
        refresh = coord.battery_runtime.async_refresh_battery_backup_history
    elif family == "battery_settings":
        coord.client.battery_settings_details = getter
        refresh = coord.battery_runtime.async_refresh_battery_settings
    elif family == "battery_schedules":
        coord.client.battery_schedules = getter
        refresh = coord.battery_runtime.async_refresh_battery_schedules
    elif family == "system_events":
        coord.client.system_dashboard_events = getter
        refresh = coord.system_events_runtime.async_refresh
    elif family == "tariff":
        coord.client.site_tariff_bundle = getter
        refresh = coord.tariff_runtime.async_refresh
    elif family == "hems":
        monkeypatch.setattr(coord, "_heatpump_hems_polling_enabled", lambda: True)
        monkeypatch.setattr(
            coord.heatpump_runtime, "async_refresh_hems_support_preflight", AsyncMock()
        )
        coord.client.hems_devices = getter
        coord._hems_devices_cache_until = None
        refresh = coord.inventory_runtime._async_refresh_hems_devices
    else:
        coord.client.inverters_inventory = getter
        coord.client.inverter_status = AsyncMock(return_value={})
        coord.client.inverter_production = AsyncMock(return_value={})
        coord._inverters_inventory_cache_until = None
        refresh = coord.inventory_runtime._async_refresh_inverters

    startup = asyncio.create_task(refresh())
    await asyncio.wait_for(started.wait(), timeout=1)
    poll = asyncio.create_task(refresh())
    try:
        await asyncio.sleep(0)
        getter.assert_awaited_once()
        if retire:
            coord.mark_runtime_stopped()
    finally:
        release.set()
        startup_result, poll_result = await asyncio.gather(
            startup, poll, return_exceptions=True
        )

    getter.assert_awaited_once()
    if retire and family == "inventory":
        assert isinstance(startup_result, asyncio.CancelledError)
        assert isinstance(poll_result, asyncio.CancelledError)
    elif retire and family in {"battery_schedules", "system_events"}:
        assert isinstance(startup_result, asyncio.CancelledError)
        assert poll_result is None
    elif family == "battery_settings":
        assert startup_result is poll_result is not retire
    else:
        assert startup_result is None
        assert poll_result is None
    if family == "inventory":
        bucket = coord.inventory_view.type_bucket("encharge") or {}
        members = {item.get("serial_number") for item in bucket.get("devices", [])}
        assert ("new-battery" in members) is not retire


@pytest.mark.parametrize("cancel", [None, "warmup", "poll"])
async def test_startup_and_poll_share_planned_feature_flag_acquisition(
    coordinator_factory, monkeypatch, cancel
):
    from custom_components.enphase_ev.refresh_plan import (
        WARMUP_STATE_STAGE,
        bind_refresh_tasks,
        build_followup_plan,
    )

    coord = coordinator_factory()
    runner = coord.refresh_runner
    started = asyncio.Event()
    release = asyncio.Event()

    async def fetch_flags(**_kwargs):
        started.set()
        await release.wait()
        return {}

    getter = AsyncMock(side_effect=fetch_flags)
    monkeypatch.setattr(coord.client, "evse_feature_flags", getter, raising=False)

    async def run_plan_calls(tasks):
        calls = tuple(
            task for task in tasks if task.timing_key == "evse_feature_flags_s"
        )
        ((key, label, acquire, family),) = bind_refresh_tasks(coord, calls)
        return await runner.async_run_refresh_call(
            key, label, acquire, endpoint_family=family
        )

    warmup = asyncio.create_task(run_plan_calls(WARMUP_STATE_STAGE.parallel_tasks))
    await asyncio.wait_for(started.wait(), timeout=1)
    poll_tasks = tuple(
        task
        for stage in build_followup_plan(coord).stages
        for task in (*stage.parallel_tasks, *stage.ordered_tasks)
    )
    poll = asyncio.create_task(run_plan_calls(poll_tasks))
    try:
        await asyncio.sleep(0)
        if cancel:
            caller = warmup if cancel == "warmup" else poll
            caller.cancel()
            with pytest.raises(asyncio.CancelledError):
                await caller
    finally:
        release.set()
        warmup_result, poll_result = await asyncio.gather(
            warmup, poll, return_exceptions=True
        )

    for caller, result in (("warmup", warmup_result), ("poll", poll_result)):
        if cancel == caller:
            assert isinstance(result, asyncio.CancelledError)
        else:
            assert result[0] == "evse_feature_flags_s"
    assert getter.await_count == (2 if cancel == "warmup" else 1)


@pytest.mark.parametrize("failed", [False, True])
async def test_older_battery_settings_result_cannot_replace_fresh_forced_read(
    coordinator_factory, failed
):
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    started, release = asyncio.Event(), asyncio.Event()
    latest = {"data": {"powerMatchEnabled": True}}

    async def older():
        started.set()
        await release.wait()
        if failed:
            raise TimeoutError
        return {"data": {"powerMatchEnabled": False}}

    coord.client.battery_settings_details = AsyncMock(side_effect=older)
    warmup = asyncio.create_task(runtime.async_refresh_battery_settings())
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        coord.client.battery_settings_details = AsyncMock(return_value=latest)
        assert await runtime.async_refresh_battery_settings(force=True)
        confirmed = deepcopy(coord.battery_diagnostics_payloads()["settings_payload"])
        assert confirmed["data"]["powerMatchEnabled"] is True
    finally:
        release.set()
        await warmup

    assert coord.battery_diagnostics_payloads()["settings_payload"] == confirmed
    assert not coord._endpoint_family_health["battery_settings"].consecutive_failures


async def test_startup_power_leaves_transport_capacity_for_entity_reads(
    coordinator_factory, monkeypatch
):
    from custom_components.enphase_ev.api_client.common import (
        BASE_URL,
        _enlighten_read_request_guard,
        enlighten_optional_read_scope,
    )

    coord = coordinator_factory()
    runner = coord.refresh_runner
    current_started, energy_started, release = (
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )
    url = f"{BASE_URL}/app-api/123/devices.json"

    def blocked_read(started):
        async def read():
            async with _enlighten_read_request_guard("GET", url):
                started.set()
                await release.wait()

        return read

    monkeypatch.setattr(
        runner, "async_refresh_current_power_for_warmup", blocked_read(current_started)
    )
    monkeypatch.setattr(
        runner, "async_refresh_site_energy_for_warmup", blocked_read(energy_started)
    )

    async def read_summary():
        async with _enlighten_read_request_guard("GET", url):
            return []

    summary = AsyncMock(side_effect=read_summary)
    monkeypatch.setattr(coord.summary, "async_fetch", summary)

    async def read_timeseries(**_kwargs):
        async with _enlighten_read_request_guard("GET", url):
            return None

    timeseries = AsyncMock(side_effect=read_timeseries)
    monkeypatch.setattr(coord.evse_timeseries, "async_refresh", timeseries)
    power = asyncio.create_task(runner._async_startup_power_runner_impl())
    try:
        async with asyncio.timeout(1):
            await current_started.wait()
            await energy_started.wait()
            with enlighten_optional_read_scope():
                await runner.async_refresh_evse_summary_for_warmup()
                await runner.async_refresh_evse_timeseries_for_warmup()
            summary.assert_awaited_once()
            timeseries.assert_awaited_once()
            assert not power.done()
    finally:
        release.set()
        await power
    assert energy_started.is_set()


async def test_startup_power_deadline_does_not_skip_mixed_site_energy(
    coordinator_factory, monkeypatch
):
    from dataclasses import replace
    from custom_components.enphase_ev import refresh_runner as runner_module
    from custom_components.enphase_ev.refresh_plan import (
        RefreshPlan,
        RefreshStage,
        callback_task,
    )

    coord = coordinator_factory()
    runner = coord.refresh_runner
    state_started, release_state, energy_started = (
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )

    async def blocked_power():
        await asyncio.Future()

    async def blocked_state():
        state_started.set()
        await release_state.wait()

    monkeypatch.setattr(runner, "async_refresh_current_power_for_warmup", blocked_power)
    site_energy = AsyncMock(side_effect=energy_started.set)
    monkeypatch.setattr(runner, "async_refresh_site_energy_for_warmup", site_energy)
    (power_stage,) = runner_module.STARTUP_POWER_PLAN.stages
    monkeypatch.setattr(
        runner_module,
        "STARTUP_POWER_PLAN",
        RefreshPlan(stages=(replace(power_stage, deadline_s=0.05),)),
    )
    monkeypatch.setattr(
        runner_module,
        "warmup_plan",
        lambda _owner: RefreshPlan(
            stages=(
                RefreshStage(
                    stage_key="state",
                    ordered_tasks=(
                        callback_task(
                            "state_s", "state", lambda _owner: blocked_state()
                        ),
                    ),
                ),
            )
        ),
    )
    monkeypatch.setattr(
        coord.energy, "directional_battery_context_refresh_due", lambda: False
    )

    warmup = asyncio.create_task(runner.async_startup_warmup_runner())
    try:
        async with asyncio.timeout(1):
            await state_started.wait()
            await energy_started.wait()
        assert not warmup.done()
    finally:
        release_state.set()
        await warmup
    assert coord.warmup_phase_timings["power_deadline_exceeded"]
    site_energy.assert_awaited_once()


async def test_poll_publishes_topology_before_held_history(
    coordinator_factory, monkeypatch
):
    from dataclasses import replace
    from custom_components.enphase_ev.refresh_plan import build_followup_plan

    coord = coordinator_factory()
    runtime = coord.inventory_runtime
    runtime._refresh_cached_topology()
    published, history_started, release = (
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )
    remove = coord.async_add_topology_listener(published.set)

    async def read_history():
        history_started.set()
        await release.wait()

    monkeypatch.setattr(runtime, "devices_inventory_refresh_due", lambda: True)
    coord._devices_inventory_cache_until = None
    coord.client.devices_inventory = AsyncMock(
        return_value={
            "result": [
                {"type": "encharge", "devices": [{"serial_number": "new-battery"}]}
            ]
        }
    )
    events = coord.system_events_runtime
    monkeypatch.setattr(events, "history_refresh_due", lambda: True)
    monkeypatch.setattr(events, "async_refresh_history", read_history)
    full_plan = build_followup_plan(coord)
    plan = replace(
        full_plan,
        stages=tuple(
            replace(
                stage,
                ordered_tasks=tuple(
                    task
                    for task in stage.ordered_tasks
                    if task.timing_key == "devices_inventory_s"
                ),
                parallel_tasks=tuple(
                    task
                    for task in stage.parallel_tasks
                    if task.timing_key == "system_event_history_s"
                ),
            )
            for stage in full_plan.stages
        ),
    )
    poll = asyncio.create_task(
        coord.refresh_runner.async_run_refresh_plan({}, plan=plan)
    )
    try:
        await asyncio.wait_for(history_started.wait(), timeout=1)
        assert published.is_set()
        assert not poll.done()
    finally:
        release.set()
        await poll
        remove()


def test_legacy_coordinator_charger_reads_fall_back_to_status_health(
    coordinator_factory, monkeypatch
):
    from custom_components.enphase_ev.sensor import (
        EnphasePowerSensor,
        EnphaseStatusSensor,
    )

    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    coord.data = {serial: {"status": "available"}}
    monkeypatch.setattr(coord, "evse_summary_read_available", None)
    monkeypatch.setattr(coord, "evse_power_read_status_available", None)
    assert EnphaseStatusSensor(coord, serial).available
    assert EnphasePowerSensor(coord, serial).available


async def test_startup_session_history_cannot_overwrite_newer_same_day_result(
    coordinator_factory, monkeypatch
):
    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    old = [{"energy_kwh": 2}]
    recent = [{"energy_kwh": 5}]
    coord.data = {serial: {"charging": True, "energy_today_sessions": old}}

    async def delayed_old_result(_serials, _day, **_kwargs):
        coord.publish_enrichment(
            {
                serial: {
                    "charging": True,
                    "energy_today_sessions": recent,
                    "energy_today_sessions_kwh": 5,
                }
            }
        )
        return {serial: old}

    monkeypatch.setattr(coord.evse_runtime, "async_enrich_sessions", delayed_old_result)
    await coord.refresh_runner.async_refresh_session_state_for_warmup()
    assert coord.data[serial]["energy_today_sessions"] == recent
    assert coord.data[serial]["energy_today_sessions_kwh"] == 5


async def test_warmup_timeseries_does_not_replace_current_day_at_rollover(
    coordinator_factory, monkeypatch
):
    from datetime import datetime, timedelta, timezone
    from homeassistant.util import dt as dt_util

    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    before_midnight = datetime(2026, 12, 4, 23, 59, tzinfo=timezone.utc)
    after_midnight = before_midnight + timedelta(minutes=2)
    now = before_midnight
    monkeypatch.setattr(dt_util, "now", lambda: now)
    monkeypatch.setattr(dt_util, "as_local", lambda when: when)
    timeseries = coord.evse_timeseries

    async def refresh(*, day_local):
        nonlocal now
        if day_local == after_midnight:
            return
        assert day_local == before_midnight
        now = after_midnight
        coord.publish_enrichment(
            {
                serial: {
                    "evse_daily_energy_kwh": 2.0,
                    "evse_lifetime_energy_kwh": 100.0,
                }
            }
        )
        timeseries._daily_cache["2026-12-04"] = (
            0,
            {serial: {"energy_kwh": 17.0}},
        )
        timeseries._lifetime_cache = (0, {serial: {"energy_kwh": 101.0}})

    monkeypatch.setattr(timeseries, "async_refresh", refresh)
    await coord.refresh_runner.async_refresh_evse_timeseries_for_warmup()

    assert coord.data[serial]["evse_daily_energy_kwh"] == 2.0
    assert coord.data[serial]["evse_lifetime_energy_kwh"] == 101.0


@pytest.mark.parametrize(
    "mode", ["ordinary", "cached_steady", "cached_first", "cached_first_no_daily"]
)
async def test_poll_finishing_after_midnight_keeps_new_warmup_energy(
    coordinator_factory, monkeypatch, mode
):
    from custom_components.enphase_ev.const import EVSE_SESSION_HISTORY_DAY

    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    coord.data[serial]["charging"] = True
    now = dt_util.utcnow().replace(hour=23, minute=59, second=0, microsecond=0)
    yesterday = now.date()
    monkeypatch.setattr(dt_util, "now", lambda: now)
    monkeypatch.setattr(dt_util, "as_local", lambda value: value)
    if mode != "ordinary":
        coord.begin_cached_reload(None)
    if mode == "cached_steady":
        coord.evse_runtime.confirm_reload_status((serial,))
        coord._reload_core_pending = False
    coord._has_successful_refresh = mode in {"ordinary", "cached_steady"}
    monkeypatch.setattr(
        coord,
        "_async_read_core_status",
        AsyncMock(return_value={"evChargerData": [{"sn": serial, "charging": True}]}),
    )

    async def daily(*, start_date):
        return {serial: {"energy_kwh": 15.0 if start_date.date() == yesterday else 2.0}}

    monkeypatch.setattr(
        coord.client, "evse_timeseries_daily_energy", AsyncMock(side_effect=daily)
    )
    monkeypatch.setattr(
        coord.client, "evse_timeseries_lifetime_energy", AsyncMock(return_value={})
    )

    async def sessions(_serials, day, **_kwargs):
        return {serial: [{"energy_kwh": 15.0 if day.date() == yesterday else 2.0}]}

    monkeypatch.setattr(coord, "_async_enrich_sessions", sessions)
    monkeypatch.setattr(coord.evse_runtime, "async_enrich_sessions", sessions)
    await coord.refresh_runner.async_refresh_evse_timeseries_for_warmup()
    await coord.refresh_runner.async_refresh_session_state_for_warmup()
    assert coord.data[serial]["evse_daily_energy_kwh"] == 15.0
    assert coord.data[serial]["energy_today_sessions_kwh"] == 15.0
    followups = coord._async_run_post_session_refresh_pipeline
    poll_waiting, release_poll = asyncio.Event(), asyncio.Event()

    async def hold_before_publication(*args, **kwargs):
        await followups(*args, **kwargs)
        poll_waiting.set()
        await release_poll.wait()

    monkeypatch.setattr(
        coord, "_async_run_post_session_refresh_pipeline", hold_before_publication
    )
    poll = asyncio.create_task(coord.async_refresh())
    try:
        await asyncio.wait_for(poll_waiting.wait(), timeout=1)
        now += timedelta(minutes=2)
        if mode != "cached_first_no_daily":
            await coord.refresh_runner.async_refresh_evse_timeseries_for_warmup()
            await coord.refresh_runner.async_refresh_session_state_for_warmup()
            assert coord.data[serial]["evse_daily_energy_kwh"] == 2.0
            assert coord.data[serial]["energy_today_sessions_kwh"] == 2.0
    finally:
        release_poll.set()
        await poll
    expected = None if mode == "cached_first_no_daily" else 2.0
    assert coord.data[serial].get("evse_daily_energy_kwh") == expected
    assert coord.data[serial].get("energy_today_sessions_kwh") == expected
    expected_day = now.date().isoformat() if expected is not None else None
    assert coord.data[serial].get(EVSE_SESSION_HISTORY_DAY) == expected_day


async def test_degraded_poll_reconciles_history_without_mutating_published_rows(
    coordinator_factory, monkeypatch
):
    import time

    from custom_components.enphase_ev.cloud_retry import ReadCooldown
    from custom_components.enphase_ev.const import EVSE_SESSION_HISTORY_DAY
    from custom_components.enphase_ev.session_history import (
        SESSION_CACHE_STATE_VALID,
        SessionCacheEntry,
    )

    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    now = dt_util.utcnow().replace(hour=0, minute=1, second=0, microsecond=0)
    monkeypatch.setattr(dt_util, "now", lambda: now)
    monkeypatch.setattr(dt_util, "as_local", lambda value: value)
    yesterday = (now - timedelta(days=1)).date().isoformat()
    today = now.date().isoformat()
    coord.publish_enrichment(
        {
            serial: {
                "charging": True,
                **coord.session_history.history_payload(
                    yesterday, [{"energy_kwh": 15.0}]
                ),
            }
        }
    )
    published = coord.data
    coord._has_successful_refresh = True
    coord._devices_inventory_ready = False
    coord.evse_status_health.restore_cooldown(ReadCooldown(time.monotonic() + 60, 1))
    coord.session_history._set_cache_entry(
        serial,
        today,
        SessionCacheEntry(
            time.monotonic(),
            [{"energy_kwh": 2.0}],
            SESSION_CACHE_STATE_VALID,
            None,
            True,
        ),
    )

    fallback_ready, release_poll = asyncio.Event(), asyncio.Event()
    site_followups = coord._async_run_site_only_refresh_pipeline

    async def hold_fallback(*args, **kwargs):
        fallback = await site_followups(*args, **kwargs)
        fallback_ready.set()
        await release_poll.wait()
        return fallback

    monkeypatch.setattr(coord, "_async_run_site_only_refresh_pipeline", hold_fallback)
    from custom_components.enphase_ev.summary_fallback import outage_readings

    coord.client.summary_v2 = AsyncMock(
        return_value=[
            {
                "serialNumber": serial,
                "phaseMode": 3,
                "lastReportedAt": dt_util.utcnow().isoformat(),
            }
        ]
    )
    poll = asyncio.create_task(coord.async_refresh())
    try:
        await asyncio.wait_for(fallback_ready.wait(), timeout=1)
        await coord.refresh_runner.async_refresh_evse_summary_for_warmup()
        enriched = coord.data
        assert outage_readings(enriched[serial])["phase_mode"] == 3
    finally:
        release_poll.set()
        await poll
    assert published[serial][EVSE_SESSION_HISTORY_DAY] == yesterday
    assert published[serial]["energy_today_sessions_kwh"] == 15.0
    assert not outage_readings(published[serial])
    assert "phase_mode" not in published[serial]
    assert enriched[serial][EVSE_SESSION_HISTORY_DAY] == yesterday
    assert outage_readings(coord.data[serial])["phase_mode"] == 3
    assert coord.data[serial][EVSE_SESSION_HISTORY_DAY] == today
    assert coord.data[serial]["energy_today_sessions_kwh"] == 2.0
