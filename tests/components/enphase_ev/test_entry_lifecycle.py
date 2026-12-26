"""Regression tests through Home Assistant's actual config-entry lifecycle."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.exceptions import ConfigEntryNotReady, ServiceValidationError
from homeassistant.helpers.aiohttp_client import (
    async_create_clientsession,
    async_get_clientsession,
)
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import async_fire_time_changed

from custom_components.enphase_ev import PLATFORMS, async_unload_entry
from custom_components.enphase_ev.const import (
    CONF_SERIALS,
    DOMAIN,
    EVSE_STATUS_VALID_UNTIL,
    EVSE_SUMMARY_READ_FIELDS,
    PHASE_SWITCH_CONFIG_SETTING,
)
from custom_components.enphase_ev.coordinator import EnphaseCoordinator
from custom_components.enphase_ev.runtime_data import EnphaseRuntimeData
from tests.components.enphase_ev.random_ids import (
    RANDOM_SERIAL,
    RANDOM_SERIAL_ALT,
    generate_serial,
)

_REAL_UPDATE_DATA = EnphaseCoordinator._async_update_data
_REAL_STARTUP_WARMUP = EnphaseCoordinator.async_start_startup_warmup


def _published_reload_deadlines(coord, *, status_at, summary_until=None):
    coord.diagnostics.mark_payload_endpoint_success("status", success_utc=status_at)
    deadline = coord.evse_runtime.status_read_deadline(status_at)
    for payload in coord.data.values():
        payload[EVSE_STATUS_VALID_UNTIL] = deadline
        for field in ("status", "phase_mode", "last_reported_at"):
            keys = EVSE_SUMMARY_READ_FIELDS[field]
            if field in payload:
                payload[keys.valid_until] = summary_until
    return deadline


@pytest.fixture
def lifecycle_cloud(hass, monkeypatch):
    """Mock cloud I/O while preserving framework callbacks and session ownership."""
    monkeypatch.setattr(
        "custom_components.enphase_ev.async_create_clientsession",
        async_create_clientsession,
    )
    monkeypatch.setattr(
        "custom_components.enphase_ev.coordinator.async_get_clientsession",
        async_get_clientsession,
    )
    monkeypatch.setattr(
        "custom_components.enphase_ev.refresh_runner.RefreshRunner.async_start_startup_power",
        AsyncMock(),
    )
    monkeypatch.setattr(EnphaseCoordinator, "async_start_startup_warmup", AsyncMock())
    monkeypatch.setattr(
        "custom_components.enphase_ev.schedule_sync.ScheduleSync.async_start",
        AsyncMock(),
    )
    update = AsyncMock(
        return_value={RANDOM_SERIAL: {"sn": RANDOM_SERIAL, "status": "available"}}
    )
    monkeypatch.setattr(EnphaseCoordinator, "_async_update_data", update)

    async def forward(entry, platforms):
        # Real CoordinatorEntity listeners use the same registration mechanism.
        entry.async_on_unload(
            entry.runtime_data.coordinator.async_add_listener(lambda: None)
        )

    monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", forward)
    monkeypatch.setattr(
        hass.config_entries, "async_forward_entry_unload", AsyncMock(return_value=True)
    )
    return update


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "phase", ["platform", "schedule", "unload_owner", "teardown_owner"]
)
async def test_framework_unload_cancellation_reaches_not_loaded(
    hass,
    config_entry,
    lifecycle_cloud,
    monkeypatch,
    phase,
    assert_expected_config_entry_unload_error,
):
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    coord = config_entry.runtime_data.coordinator
    client = coord.client
    lifetime_session = client._guarded_read_session
    cookie_session = client._cookie_header_session
    entered, release = asyncio.Event(), asyncio.Event()

    async def pause():
        entered.set()
        await release.wait()

    if phase in {"platform", "unload_owner"}:

        async def unload_platform(_entry, platform):
            if platform == "sensor":
                await pause()
            return True

        monkeypatch.setattr(
            hass.config_entries, "async_forward_entry_unload", unload_platform
        )
    else:
        monkeypatch.setattr(coord.schedule_sync, "async_stop", pause)

    unload = asyncio.create_task(
        hass.config_entries.async_unload(config_entry.entry_id)
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=1)
        assert config_entry.state is ConfigEntryState.UNLOAD_IN_PROGRESS
        if phase in {"unload_owner", "teardown_owner"}:
            config_entry.runtime_data.unload_task.cancel()
        else:
            unload.cancel()
            await asyncio.sleep(0)
            assert not unload.done()
            unload.cancel()
    finally:
        release.set()
        (result,) = await asyncio.gather(unload, return_exceptions=True)
        await hass.async_block_till_done()
        if config_entry.state is ConfigEntryState.UNLOAD_IN_PROGRESS:
            await coord.async_close()

    if phase == "unload_owner":
        assert result is False
        assert config_entry.state is ConfigEntryState.FAILED_UNLOAD
        assert coord.runtime_active
        assert_expected_config_entry_unload_error(config_entry.title)
        await coord.async_close()
        return

    assert result is True
    assert config_entry.state is ConfigEntryState.NOT_LOADED
    assert lifetime_session.closed and cookie_session.closed
    assert not client._s.closed
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    assert config_entry.state is ConfigEntryState.LOADED
    assert await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.parametrize("step", ["weather", "snapshot", "coordinator"])
async def test_framework_unload_finishes_after_cleanup_error(
    hass, config_entry, lifecycle_cloud, monkeypatch, caplog, step
):
    from custom_components.enphase_ev import _RUNTIME_HANDOFF_KEY

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    runtime_data = config_entry.runtime_data
    coord = runtime_data.coordinator
    client = coord.client
    sessions = (client._guarded_read_session, client._cookie_header_session)
    runtime_data.preserve_for_reload = True
    monkeypatch.setattr(coord, "async_quiesce_for_reload", AsyncMock(return_value=True))
    capture = Mock(return_value=object())
    monkeypatch.setattr(coord, "capture_reload_snapshot", capture)
    cleanup_error = RuntimeError("fixture cleanup failure")
    weather = None
    if step == "weather":
        entered = asyncio.Event()

        async def discover_weather():
            entered.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                raise cleanup_error from None

        weather = Mock()
        runtime_data.weather_coordinator = weather
        runtime_data.weather_discovery_task = asyncio.create_task(discover_weather())
        await asyncio.wait_for(entered.wait(), timeout=1)
    elif step == "snapshot":
        capture.side_effect = cleanup_error
    else:
        original_cleanup = coord.async_cleanup_runtime_state

        async def cleanup_runtime():
            await original_cleanup()
            raise cleanup_error

        monkeypatch.setattr(coord, "async_cleanup_runtime_state", cleanup_runtime)

    try:
        assert await hass.config_entries.async_unload(config_entry.entry_id)
        assert config_entry.state is ConfigEntryState.NOT_LOADED
        assert getattr(config_entry, "runtime_data", None) is None
        assert not runtime_data.preserve_for_reload
        assert not coord.runtime_active
        assert all(session.closed for session in sessions)
        assert not client._s.closed
        assert config_entry.entry_id not in hass.data.get(_RUNTIME_HANDOFF_KEY, {})
        assert "fixture cleanup failure" in caplog.text
        if weather is not None:
            weather.mark_stopped.assert_called_once()
            assert runtime_data.weather_coordinator is None
            capture.assert_not_called()
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        assert await hass.config_entries.async_unload(config_entry.entry_id)
    finally:
        await coord.async_close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("retry", "replace_runtime"),
    [(False, False), (True, False), (False, True)],
    ids=["cancelled", "retried", "replaced"],
)
async def test_cancelled_unload_finishes_runtime_teardown_in_order(
    hass, config_entry, lifecycle_cloud, monkeypatch, retry, replace_runtime
):
    from custom_components.enphase_ev import _RUNTIME_HANDOFF_KEY
    from custom_components.enphase_ev.api import guarded_read_scope

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    coord = config_entry.runtime_data.coordinator
    if replace_runtime:
        config_entry.runtime_data.preserve_for_reload = True
        monkeypatch.setattr(
            coord, "async_quiesce_for_reload", AsyncMock(return_value=True)
        )
        monkeypatch.setattr(
            coord, "capture_reload_snapshot", Mock(return_value=object())
        )
    client = coord.client
    lifetime_session = client._guarded_read_session
    cookie_session = client._cookie_header_session
    shared_session = client._s
    request_entered, schedule_entered, intent_entered = (
        asyncio.Event() for _ in range(3)
    )
    release_schedule, release_intent = asyncio.Event(), asyncio.Event()
    requests_unwound = asyncio.Event()

    async def lifetime_request():
        with guarded_read_scope(lambda: coord.runtime_active):
            async with client._request_session() as session:
                assert session is lifetime_session
                request_entered.set()
                try:
                    await asyncio.Future()
                finally:
                    requests_unwound.set()

    async def stop_schedule():
        schedule_entered.set()
        await release_schedule.wait()

    async def wait_for_intent():
        intent_entered.set()
        await release_intent.wait()

    schedule_stop = AsyncMock(side_effect=stop_schedule)
    intent_drain = AsyncMock(side_effect=wait_for_intent)
    monkeypatch.setattr(coord.schedule_sync, "async_stop", schedule_stop)
    monkeypatch.setattr(
        coord.export_limit_runtime, "async_wait_for_intent_transactions", intent_drain
    )
    request = asyncio.create_task(lifetime_request())
    await asyncio.wait_for(request_entered.wait(), timeout=1)

    unload = asyncio.create_task(async_unload_entry(hass, config_entry))
    retry_task = None
    try:
        await asyncio.wait_for(schedule_entered.wait(), timeout=1)
        assert not coord.runtime_active
        platform_calls = hass.config_entries.async_forward_entry_unload.await_count
        unload.cancel()
        await asyncio.sleep(0)
        assert not unload.done()
        if retry:
            retry_task = asyncio.create_task(async_unload_entry(hass, config_entry))
            await asyncio.sleep(0)
            assert not retry_task.done()
        release_schedule.set()
        await asyncio.wait_for(intent_entered.wait(), timeout=1)
        assert not requests_unwound.is_set()
        assert not lifetime_session.closed and not cookie_session.closed
        replacement = None
        if replace_runtime:
            replacement = EnphaseRuntimeData(
                coordinator=EnphaseCoordinator(hass, config_entry.data)
            )
            config_entry.runtime_data = replacement
        release_intent.set()
        await asyncio.wait_for(requests_unwound.wait(), timeout=1)
        assert await unload
        if retry_task is not None:
            assert await retry_task
        schedule_stop.assert_awaited_once()
        intent_drain.assert_awaited_once()
        assert (
            hass.config_entries.async_forward_entry_unload.await_count == platform_calls
        )
        assert lifetime_session.closed and cookie_session.closed
        assert not shared_session.closed
        assert config_entry.runtime_data is replacement
        assert config_entry.entry_id not in hass.data.get(_RUNTIME_HANDOFF_KEY, {})
    finally:
        release_schedule.set()
        release_intent.set()
        await asyncio.gather(unload, return_exceptions=True)
        if retry_task is not None:
            await asyncio.gather(retry_task, return_exceptions=True)
        await client.async_close()
        await asyncio.gather(request, return_exceptions=True)


async def test_framework_unload_allows_stored_login_cancellation_to_finish(
    hass, config_entry, lifecycle_cloud, monkeypatch
):
    from custom_components.enphase_ev import auth_refresh_runtime

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    coord = config_entry.runtime_data.coordinator
    login_entered, login_unwinding, cleanup_entered, release_login = (
        asyncio.Event() for _ in range(4)
    )
    login_unwound = asyncio.Event()
    cleanup_state = coord.async_cleanup_runtime_state

    async def authenticate(*_args):
        login_entered.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            login_unwinding.set()
            await release_login.wait()
            login_unwound.set()
            raise

    async def observe_cleanup():
        cleanup_entered.set()
        await cleanup_state()

    monkeypatch.setattr(auth_refresh_runtime, "async_authenticate", authenticate)
    monkeypatch.setattr(coord.schedule_sync, "async_stop", login_unwinding.wait)
    monkeypatch.setattr(coord, "async_cleanup_runtime_state", observe_cleanup)

    manual = asyncio.create_task(coord.async_try_reauth_now())
    await asyncio.wait_for(login_entered.wait(), timeout=1)
    login = coord._auth_refresh_task
    unload = asyncio.create_task(
        hass.config_entries.async_unload(config_entry.entry_id)
    )
    try:
        await asyncio.wait_for(cleanup_entered.wait(), timeout=1)
        assert login.cancelling() == 1
        assert not login.done()
        assert not unload.done()
    finally:
        release_login.set()
        assert await unload
        result = await manual

    assert login_unwound.is_set()
    assert not result.success and result.reason == "reauth_failed"


@pytest.mark.asyncio
async def test_framework_reload_recreates_sessions_and_keeps_polling(
    hass, config_entry, lifecycle_cloud
):
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    old = config_entry.runtime_data
    old_session = old.coordinator.client._cookie_header_session
    old_lifetime_session = old.coordinator.client._guarded_read_session
    shared_session = old.coordinator.client._s
    assert old_lifetime_session.cookie_jar is shared_session.cookie_jar
    assert old_lifetime_session.connector is shared_session.connector
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    current = config_entry.runtime_data
    assert current is not old
    assert current.coordinator is not old.coordinator
    assert old_session.closed
    assert old_lifetime_session.closed
    assert not shared_session.closed
    assert not current.coordinator.client._guarded_read_session.closed
    assert not current.coordinator.client._cookie_header_session.closed
    assert current.coordinator.data[RANDOM_SERIAL]["status"] == "available"
    assert current.coordinator.setup_phase_timings["first_refresh_s"] == 0
    before = lifecycle_cloud.await_count
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=300))
    await hass.async_block_till_done()
    assert lifecycle_cloud.await_count > before
    # Cookie-authenticated requests receive a usable new stateless session.
    async with current.coordinator.client._request_session(
        cookie_header_only=True
    ) as session:
        assert session is not old_session
        assert not session.closed
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    assert hass.services.has_service(DOMAIN, "force_refresh")
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            "request_grid_toggle_otp",
            {"config_entry_id": config_entry.entry_id},
            blocking=True,
        )


@pytest.mark.parametrize("recent", [True, False])
@pytest.mark.parametrize("status_kind", ["healthy", "empty", "non_json"])
async def test_manual_reload_restores_recent_reads_and_waits_for_control_status(
    hass, config_entry, lifecycle_cloud, monkeypatch, recent, status_kind
):
    import time
    from custom_components.enphase_ev.api import OptionalEndpointUnavailable
    from custom_components.enphase_ev.sensor import (
        EnphaseElectricalPhaseSensor,
        EnphaseStatusSensor,
    )
    from custom_components.enphase_ev.switch import ChargingSwitch

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    old = config_entry.runtime_data.coordinator
    power_health = old._endpoint_family_state("current_power")
    power_health.next_retry_mono = time.monotonic() + 120
    power_health.cooldown_active = True
    age = 0 if recent else old._status_stale_window_s() + 1
    old.data[RANDOM_SERIAL].update(
        phase_mode=1,
        commissioned=True,
        faulted=True,
        suspended_by_evse=True,
        offline_since="2025-01-01T00:00:00Z",
        dlb_active=True,
        dlb_enabled=True,
    )
    old.data[RANDOM_SERIAL][PHASE_SWITCH_CONFIG_SETTING] = "auto"
    now = dt_util.utcnow()
    original_deadline = _published_reload_deadlines(
        old,
        status_at=now - timedelta(seconds=age),
        summary_until=now + timedelta(seconds=60 if recent else -1),
    )
    # A newer acquisition has not yet committed to the published row.
    old.diagnostics.mark_payload_endpoint_success("status", success_utc=now)
    first_read, release_read = asyncio.Event(), asyncio.Event()

    async def read_core_status(_coord):
        assert config_entry.state is ConfigEntryState.LOADED
        first_read.set()
        await release_read.wait()
        if status_kind == "non_json":
            raise OptionalEndpointUnavailable("Unsupported body")
        rows = (
            []
            if status_kind == "empty"
            else [{"sn": RANDOM_SERIAL, "connected": True, "charging": False}]
        )
        return {"evChargerData": rows}

    monkeypatch.setattr(EnphaseCoordinator, "_async_update_data", _REAL_UPDATE_DATA)
    monkeypatch.setattr(EnphaseCoordinator, "_async_read_core_status", read_core_status)
    try:
        assert await hass.config_entries.async_reload(config_entry.entry_id)
        await asyncio.wait_for(first_read.wait(), timeout=1)
        coord = config_entry.runtime_data.coordinator
        assert coord.reload_read_deadline == original_deadline
        sensor = EnphaseStatusSensor(coord, RANDOM_SERIAL)
        control = ChargingSwitch(coord, RANDOM_SERIAL)
        assert sensor.available is recent
        assert EnphaseElectricalPhaseSensor(coord, RANDOM_SERIAL).available is recent
        if recent:
            assert sensor.native_value == "Available"
        assert not control.available
        assert not coord.endpoint_family_should_run("current_power")
        assert coord.setup_phase_timings["first_refresh_s"] == 0
        assert "reload_unload_s" in coord.setup_phase_timings
        with pytest.raises(ServiceValidationError) as caught:
            await coord.async_start_charging(RANDOM_SERIAL, requested_amps=16)
        assert caught.value.translation_key == "charger_status_unavailable"
        with pytest.raises(ServiceValidationError) as stopped:
            await coord.async_stop_charging(RANDOM_SERIAL)
        assert stopped.value.translation_key == "charger_status_unavailable"
        with pytest.raises(ServiceValidationError) as storm:
            await coord.async_set_storm_evse_enabled(True)
        assert storm.value.translation_key == "charger_status_unavailable"
        monkeypatch.setattr(
            coord.summary,
            "async_fetch",
            AsyncMock(
                return_value=[
                    {
                        "serialNumber": RANDOM_SERIAL,
                        "status": "NORMAL",
                        "phaseMode": 3,
                        "chargeLevelDetails": {"min": 6, "max": 32},
                    }
                ]
            ),
        )
        monkeypatch.setattr(
            coord.summary,
            "read_deadline",
            lambda: dt_util.utcnow() + timedelta(minutes=1),
        )
        await coord.refresh_runner.async_refresh_evse_summary_for_warmup()
        assert coord.data[RANDOM_SERIAL]["max_amp"] == 32
        fresh_summary = EnphaseStatusSensor(coord, RANDOM_SERIAL)
        assert fresh_summary.available
        assert fresh_summary.native_value == "Normal"
        attributes = fresh_summary.extra_state_attributes
        for key in ("commissioned", "charger_problem", "suspended_by_evse"):
            assert attributes[key] is (True if recent else None)
        assert (attributes["offline_since"] is not None) is recent
        phase = EnphaseElectricalPhaseSensor(coord, RANDOM_SERIAL)
        assert phase.available
        assert phase.native_value == "Three Phase"
        assert phase.extra_state_attributes["dlb_active"] is (True if recent else None)
        assert phase.extra_state_attributes["dlb_enabled"] is None
        assert phase.extra_state_attributes[PHASE_SWITCH_CONFIG_SETTING] is None
        assert not control.available
        coord.client.evse_timeseries_lifetime_energy = AsyncMock(
            return_value={RANDOM_SERIAL: {"energy_kwh": 12}},
        )
        coord.client.evse_timeseries_daily_energy = AsyncMock(
            return_value={RANDOM_SERIAL: {"energy_kwh": 2}},
        )
        await coord.refresh_runner.async_refresh_evse_timeseries_for_warmup()
        assert coord.data[RANDOM_SERIAL]["evse_daily_energy_kwh"] == 2
        release_read.set()
        await hass.async_block_till_done(wait_background_tasks=True)
        assert coord.evse_control_status_available is (status_kind == "healthy")
        assert control.available is (status_kind == "healthy")
        assert EnphaseStatusSensor(coord, RANDOM_SERIAL).native_value == "Normal"
        assert coord.data[RANDOM_SERIAL]["max_amp"] == 32
        assert coord.data[RANDOM_SERIAL]["evse_daily_energy_kwh"] == 2
        assert coord.data[RANDOM_SERIAL]["evse_lifetime_energy_kwh"] == 12
        if status_kind != "healthy":
            return
        with pytest.raises(ServiceValidationError) as mode:
            await coord.evse_runtime.async_set_charge_mode(
                RANDOM_SERIAL, "MANUAL_CHARGING"
            )
        assert mode.value.translation_key == "scheduler_service_unavailable"
        with pytest.raises(ServiceValidationError) as green:
            await coord.evse_runtime.async_set_green_battery_setting(
                RANDOM_SERIAL, enabled=True
            )
        assert green.value.translation_key == "scheduler_service_unavailable"
        with pytest.raises(ServiceValidationError) as auth:
            await coord.evse_runtime.async_set_app_authentication(
                RANDOM_SERIAL, enabled=True
            )
        assert auth.value.translation_key == "auth_settings_service_unavailable"
        with pytest.raises(ServiceValidationError) as default_level:
            await coord.evse_runtime.async_set_default_charge_level(RANDOM_SERIAL, 16)
        assert default_level.value.translation_key == "default_charge_level_unavailable"
    finally:
        release_read.set()
        await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.parametrize("change_credentials", [False, True])
async def test_no_handoff_after_separate_unload_or_changed_credentials(
    hass, config_entry, lifecycle_cloud, monkeypatch, change_credentials
):
    from custom_components.enphase_ev import _RUNTIME_HANDOFF_KEY
    from custom_components.enphase_ev.const import CONF_EAUTH

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    if change_credentials:
        original_capture = config_entry.runtime_data.coordinator.capture_reload_snapshot

        def capture():
            hass.config_entries.async_update_entry(
                config_entry, data={**config_entry.data, CONF_EAUTH: "changed"}
            )
            return original_capture()

        monkeypatch.setattr(
            config_entry.runtime_data.coordinator, "capture_reload_snapshot", capture
        )
        assert await hass.config_entries.async_reload(config_entry.entry_id)
    else:
        assert await hass.config_entries.async_unload(config_entry.entry_id)
        assert await hass.config_entries.async_setup(config_entry.entry_id)
    try:
        coord = config_entry.runtime_data.coordinator
        assert "reload_unload_s" not in coord.setup_phase_timings
        assert config_entry.entry_id not in hass.data.get(_RUNTIME_HANDOFF_KEY, {})
        assert lifecycle_cloud.await_count == 2
    finally:
        await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("active_serials", [["replacement-charger"], []])
async def test_reload_does_not_rediscover_retired_configured_charger(
    hass, config_entry, lifecycle_cloud, monkeypatch, active_serials
):
    """Platform setup must see live discovery instead of historical entry serials."""
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    old = config_entry.runtime_data
    old.coordinator._devices_inventory_ready = True
    old.coordinator._status_charger_data_authoritative = True
    old.coordinator._status_charger_data_serials = active_serials
    # Include stale telemetry to ensure it cannot add the retired serial back.
    old.coordinator.data = {
        serial: {"sn": serial, "status": "available"}
        for serial in [RANDOM_SERIAL, *active_serials]
    }
    assert config_entry.data[CONF_SERIALS] == [RANDOM_SERIAL]
    assert old.coordinator.iter_serials() == active_serials
    forwarded = []

    async def forward(entry, platforms):
        coord = entry.runtime_data.coordinator
        forwarded.append(coord.iter_serials())
        assert set(coord.data) == set(active_serials)
        assert coord._configured_serials == {RANDOM_SERIAL}
        assert not coord._devices_inventory_ready

    monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", forward)
    lifecycle_cloud.return_value = {
        serial: {"sn": serial, "status": "available"} for serial in active_serials
    }
    old.preserve_for_reload = True
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    assert forwarded == [active_serials]
    assert config_entry.runtime_data.coordinator.iter_serials() == active_serials
    assert await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.asyncio
async def test_framework_platform_unload_failure_retains_runtime_and_translation(
    hass,
    config_entry,
    lifecycle_cloud,
    monkeypatch,
    assert_expected_config_entry_unload_error,
):
    """A partially failed unload leaves the runtime active for remaining platforms."""
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    runtime = config_entry.runtime_data
    coord = runtime.coordinator
    platform_unload = AsyncMock(
        side_effect=lambda entry, platform: platform != "calendar"
    )
    monkeypatch.setattr(
        hass.config_entries, "async_forward_entry_unload", platform_unload
    )

    assert not await hass.config_entries.async_unload(config_entry.entry_id)
    assert config_entry.state is ConfigEntryState.FAILED_UNLOAD
    assert config_entry.error_reason_translation_domain == "homeassistant"
    assert config_entry.error_reason_translation_key == "unload_platforms_failed"
    assert_expected_config_entry_unload_error(
        config_entry.title, "unload_platforms_failed"
    )
    assert {call.args[1] for call in platform_unload.await_args_list} == set(PLATFORMS)
    assert config_entry.runtime_data is runtime
    assert coord.runtime_active
    assert not coord.client._cookie_header_session.closed

    await coord.async_close()


async def test_framework_unload_drains_background_schedule_start(
    hass, config_entry, lifecycle_cloud, monkeypatch
):
    """Schedule startup runs in the background and exits before its session closes."""
    started = asyncio.Event()
    finished = asyncio.Event()
    release = asyncio.Event()

    async def block_schedule_start(_manager):
        session = config_entry.runtime_data.coordinator.client._cookie_header_session
        started.set()
        try:
            await release.wait()
        finally:
            assert not session.closed
            finished.set()

    monkeypatch.setattr(
        "custom_components.enphase_ev.schedule_sync.ScheduleSync.async_start",
        block_schedule_start,
    )
    try:
        assert await asyncio.wait_for(
            hass.config_entries.async_setup(config_entry.entry_id), timeout=5
        )
        await asyncio.wait_for(started.wait(), timeout=5)
        await asyncio.wait_for(hass.async_block_till_done(), timeout=5)
        assert not finished.is_set()

        session = config_entry.runtime_data.coordinator.client._cookie_header_session
        assert await hass.config_entries.async_unload(config_entry.entry_id)
        assert finished.is_set()
        assert session.closed
    finally:
        release.set()


@pytest.mark.asyncio
async def test_framework_failed_setup_rolls_back_then_retries(
    hass, config_entry, lifecycle_cloud, monkeypatch
):
    failure = AsyncMock(side_effect=ConfigEntryNotReady("offline"))
    monkeypatch.setattr(EnphaseCoordinator, "async_bootstrap_first_refresh", failure)
    assert not await hass.config_entries.async_setup(config_entry.entry_id)
    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    assert getattr(config_entry, "runtime_data", None) is None
    monkeypatch.setattr(
        EnphaseCoordinator,
        "async_bootstrap_first_refresh",
        EnphaseCoordinator.async_config_entry_first_refresh,
    )
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    assert config_entry.state is ConfigEntryState.LOADED
    assert await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", [False, True])
async def test_framework_setup_failure_cancels_integration_owned_tasks(
    hass, config_entry, lifecycle_cloud, monkeypatch, cancelled
):
    import asyncio

    stopped = asyncio.Event()
    started = asyncio.Event()
    sessions = []
    failure_ready = asyncio.Event()

    async def background():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    async def broken_forward(entry, platforms):
        coordinator = entry.runtime_data.coordinator
        sessions.extend(
            [
                coordinator.client._cookie_header_session,
                coordinator.client._guarded_read_session,
            ]
        )
        task = hass.async_create_background_task(background(), "enphase_setup_probe")
        coordinator.track_entry_background_task(task)
        await started.wait()
        if cancelled:
            failure_ready.set()
            await asyncio.Event().wait()
        raise RuntimeError("platform forwarding failed")

    monkeypatch.setattr(
        hass.config_entries, "async_forward_entry_setups", broken_forward
    )
    if cancelled:
        setup_task = asyncio.create_task(
            hass.config_entries.async_setup(config_entry.entry_id)
        )
        await failure_ready.wait()
        setup_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await setup_task
    else:
        assert not await hass.config_entries.async_setup(config_entry.entry_id)
    assert stopped.is_set()
    assert config_entry.runtime_data is None
    assert all(session.closed for session in sessions)


@pytest.mark.asyncio
@pytest.mark.parametrize("user_change", ["options", "data", "none"])
async def test_internal_persistence_does_not_swallow_queued_user_update(
    hass, config_entry, lifecycle_cloud, user_change
):
    """Exercise callbacks queued by HA before an overlapping user edit."""
    from custom_components.enphase_ev.const import OPT_VPP_EVENTS_ENABLED

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    runtime = config_entry.runtime_data
    coordinator = runtime.coordinator
    before = dict(config_entry.data)
    assert coordinator._async_update_config_entry_data_internal(
        {**before, "internal_cooldown": "2026-09-05"}, reason="test"
    )
    # Both writes occur before HA runs either update listener.
    if user_change == "options":
        hass.config_entries.async_update_entry(
            config_entry,
            options={**config_entry.options, OPT_VPP_EVENTS_ENABLED: True},
        )
    elif user_change == "data":
        hass.config_entries.async_update_entry(
            config_entry, data={**config_entry.data, "username": "new@example.test"}
        )
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.LOADED
    if user_change == "none":
        assert config_entry.runtime_data is runtime
        assert runtime.applied_data["internal_cooldown"] == "2026-09-05"
    else:
        assert config_entry.runtime_data is not runtime
        if user_change == "options":
            assert config_entry.runtime_data.applied_options[OPT_VPP_EVENTS_ENABLED]
        else:
            assert (
                config_entry.runtime_data.applied_data["username"] == "new@example.test"
            )
    assert await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("result", [False, RuntimeError("persistence failed")])
async def test_failed_internal_persistence_clears_pending_delta(
    hass, config_entry, lifecycle_cloud, monkeypatch, result
):
    from unittest.mock import Mock

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    runtime = config_entry.runtime_data
    with monkeypatch.context() as patch:
        update = (
            Mock(side_effect=result)
            if isinstance(result, Exception)
            else Mock(return_value=result)
        )
        patch.setattr(hass.config_entries, "async_update_entry", update)
        if isinstance(result, Exception):
            with pytest.raises(RuntimeError, match="persistence failed"):
                runtime.coordinator._async_update_config_entry_data_internal(
                    {**config_entry.data, "cooldown": True}, reason="test"
                )
        else:
            assert not runtime.coordinator._async_update_config_entry_data_internal(
                {**config_entry.data, "cooldown": True}, reason="test"
            )
    assert runtime.internal_data_updates == []
    assert runtime.reload_suppression_count == 0
    assert await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.parametrize(
    "device_outcome", ["removed", "occupied", "retry_device", "retry_entity"]
)
async def test_first_reload_status_reconciles_before_optional_inventory(
    hass, config_entry, lifecycle_cloud, monkeypatch, device_outcome
):
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er
    from custom_components.enphase_ev.serial_discovery import (
        active_charger_serials_for_cleanup,
    )

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    registry = er.async_get(hass)
    devices = dr.async_get(hass)
    old_device = devices.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        identifiers={(DOMAIN, RANDOM_SERIAL)},
    )
    old_sensor = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{DOMAIN}_{RANDOM_SERIAL}_status",
        config_entry=config_entry,
        device_id=old_device.id,
        translation_key="status",
    )
    if device_outcome == "occupied":
        registry.async_get_or_create(
            "sensor",
            DOMAIN,
            "user-defined-charger-sensor",
            config_entry=config_entry,
            device_id=old_device.id,
        )
    remove_device = devices.async_remove_device
    remove_entity = registry.async_remove
    if device_outcome == "retry_device":

        def temporarily_fail(device_id):
            if device_id == old_device.id:
                raise RuntimeError("Registry temporarily unavailable")
            remove_device(device_id)

        monkeypatch.setattr(devices, "async_remove_device", temporarily_fail)
    elif device_outcome == "retry_entity":

        def temporarily_fail_entity(entity_id):
            if entity_id == old_sensor.entity_id:
                raise RuntimeError("Registry temporarily unavailable")
            remove_entity(entity_id)

        monkeypatch.setattr(registry, "async_remove", temporarily_fail_entity)
    replacement = "replacement-charger"
    monkeypatch.setattr(EnphaseCoordinator, "_async_update_data", _REAL_UPDATE_DATA)
    monkeypatch.setattr(
        EnphaseCoordinator,
        "_async_read_core_status",
        AsyncMock(
            return_value={"evChargerData": [{"sn": replacement, "connected": True}]}
        ),
    )
    try:
        assert await hass.config_entries.async_reload(config_entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        coord = config_entry.runtime_data.coordinator
        assert not coord._devices_inventory_ready
        assert set(coord.data) == coord.serials == {replacement}
        assert active_charger_serials_for_cleanup(coord) == {replacement}
        assert (registry.async_get(old_sensor.entity_id) is None) is (
            device_outcome != "retry_entity"
        )
        assert (devices.async_get(old_device.id) is not None) is (
            device_outcome != "removed"
        )
        if device_outcome.startswith("retry"):
            monkeypatch.setattr(devices, "async_remove_device", remove_device)
            monkeypatch.setattr(registry, "async_remove", remove_entity)
            coord.publish_enrichment(dict(coord.data))
            assert registry.async_get(old_sensor.entity_id) is None
            assert devices.async_get(old_device.id) is None
    finally:
        await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.parametrize("devices_present", ["controls", "firmware", "retry_firmware"])
async def test_first_reload_roster_retires_charger_with_real_control_platforms(
    hass, config_entry, lifecycle_cloud, monkeypatch, devices_present
):
    from homeassistant.helpers import device_registry as dr, entity_registry as er

    from custom_components import enphase_ev
    from custom_components.enphase_ev.evse_firmware import EvseFirmwareDetailsManager
    from custom_components.enphase_ev.firmware_catalog import FirmwareCatalogManager
    from custom_components.enphase_ev.gateway_software_update import (
        GatewaySoftwareUpdateManager,
    )

    entries = hass.config_entries
    assert await entries.async_setup(config_entry.entry_id)
    devices = dr.async_get(hass)
    entities = er.async_get(hass)
    retired = devices.async_get_or_create(
        config_entry_id=config_entry.entry_id, identifiers={(DOMAIN, RANDOM_SERIAL)}
    )
    managed_ids = [("update", "charger_firmware")]
    if devices_present == "controls":
        managed_ids.extend(
            [
                ("switch", "charging_switch"),
                ("number", "amps_number"),
                ("select", "charge_mode_select"),
                ("button", "schedule_save"),
                ("time", "schedule_edit_end_time"),
            ]
        )
    old_entities = [
        entities.async_get_or_create(
            domain,
            DOMAIN,
            f"{DOMAIN}_{RANDOM_SERIAL}_{suffix}",
            config_entry=config_entry,
            device_id=retired.id,
        ).entity_id
        for domain, suffix in managed_ids
    ]
    remove_entity = entities.async_remove
    if devices_present == "retry_firmware":

        def fail_firmware_removal(entity_id):
            if entity_id == old_entities[0]:
                raise RuntimeError("Registry temporarily unavailable")
            remove_entity(entity_id)

        monkeypatch.setattr(entities, "async_remove", fail_firmware_removal)
    monkeypatch.setattr(enphase_ev, "PLATFORMS", [domain for domain, _ in managed_ids])
    monkeypatch.setattr(
        entries,
        "async_forward_entry_setups",
        type(entries).async_forward_entry_setups.__get__(entries),
    )
    monkeypatch.setattr(
        EvseFirmwareDetailsManager, "async_get_details", AsyncMock(return_value={})
    )
    monkeypatch.setattr(
        FirmwareCatalogManager, "async_get_catalog", AsyncMock(return_value={})
    )
    monkeypatch.setattr(
        GatewaySoftwareUpdateManager, "async_get_status", AsyncMock(return_value=None)
    )
    release_core = asyncio.Event()
    roster_published = asyncio.Event()

    async def read_core(_coord):
        await release_core.wait()
        return {"evChargerData": [{"sn": RANDOM_SERIAL_ALT, "charging": False}]}

    monkeypatch.setattr(EnphaseCoordinator, "_async_update_data", _REAL_UPDATE_DATA)
    monkeypatch.setattr(EnphaseCoordinator, "_async_read_core_status", read_core)
    try:
        assert await asyncio.wait_for(entries.async_reload(config_entry.entry_id), 5)
        coord = config_entry.runtime_data.coordinator

        def on_update():
            if not coord.reload_core_refresh_pending:
                roster_published.set()

        config_entry.async_on_unload(coord.async_add_listener(on_update))
        release_core.set()
        await asyncio.wait_for(roster_published.wait(), 5)
        assert not coord._devices_inventory_ready
        if devices_present == "retry_firmware":
            assert entities.async_get(old_entities[0]) is not None
            assert devices.async_get(retired.id) is not None
            monkeypatch.setattr(entities, "async_remove", remove_entity)
            coord.publish_enrichment(dict(coord.data))
        assert all(entities.async_get(entity_id) is None for entity_id in old_entities)
        assert devices.async_get(retired.id) is None
    finally:
        release_core.set()
        monkeypatch.setattr(
            entries,
            "async_forward_entry_unload",
            type(entries).async_forward_entry_unload.__get__(entries),
        )
        await asyncio.wait_for(entries.async_unload(config_entry.entry_id), 5)


async def test_exported_startup_readiness_follows_usable_live_states(
    hass, config_entry, lifecycle_cloud
):
    from homeassistant.helpers import entity_registry as er
    from custom_components.enphase_ev.diagnostics import (
        async_get_config_entry_diagnostics,
    )
    from custom_components.enphase_ev.const import EVSE_LIVE_STATUS

    from custom_components.enphase_ev.sensor import EnphaseBatteryOverallChargeSensor

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    coord = config_entry.runtime_data.coordinator
    registry = er.async_get(hass)
    charger = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{DOMAIN}_{RANDOM_SERIAL}_status",
        config_entry=config_entry,
        translation_key="status",
    )
    site = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        "private-site-power",
        config_entry=config_entry,
        translation_key="site_consumption_power",
    )
    battery = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        "private-battery-charge",
        config_entry=config_entry,
        translation_key="battery_overall_charge",
    )
    try:
        await hass.async_block_till_done()
        hass.states.async_set(
            charger.entity_id, "Available", {"status_raw": "available"}
        )
        hass.states.async_set(
            site.entity_id,
            "100",
            {
                "sampled_at_utc": "2026-12-04T08:00:00+00:00",
                "using_cached": True,
            },
        )
        hass.states.async_set(battery.entity_id, "50")
        await hass.async_block_till_done()
        initial = await async_get_config_entry_diagnostics(hass, config_entry)
        readiness = initial["coordinator"]["site_metrics"]["entity_readiness"]
        assert readiness["charger_status"]["first_usable_s"] is not None
        assert readiness["charger_status"]["first_live_publication_s"] is None
        assert readiness["site_power"]["first_usable_s"] is not None
        assert readiness["site_power"]["first_live_publication_s"] is None
        assert readiness["battery_charge"]["first_usable_s"] is not None
        assert readiness["battery_charge"]["first_live_publication_s"] is None

        coord.publish_enrichment(
            {
                RANDOM_SERIAL: {
                    **coord.data[RANDOM_SERIAL],
                    EVSE_LIVE_STATUS: "available",
                }
            }
        )
        await hass.async_block_till_done()
        before_publication = await async_get_config_entry_diagnostics(
            hass, config_entry
        )
        assert (
            before_publication["coordinator"]["site_metrics"]["entity_readiness"][
                "charger_status"
            ]["first_live_publication_s"]
            is None
        )
        # An unchanged live reading reports a state without changing its value.
        hass.states.async_set(
            charger.entity_id, "Available", {"status_raw": "available"}
        )
        hass.states.async_set(
            site.entity_id,
            "100",
            {
                "sampled_at_utc": "2026-12-04T08:00:00+00:00",
            },
        )
        await hass.async_block_till_done()
        coord.battery_runtime.parse_battery_status_payload({"current_charge": 50.8})
        battery_sensor = EnphaseBatteryOverallChargeSensor(coord)
        assert battery_sensor.native_value == 50
        hass.states.async_set(battery.entity_id, battery_sensor.native_value)
        await hass.async_block_till_done()
        result = await async_get_config_entry_diagnostics(hass, config_entry)
        readiness = result["coordinator"]["site_metrics"]["entity_readiness"]
        for key in ("charger_status", "site_power", "battery_charge"):
            family = readiness[key]
            assert family["entities"] == family["usable_entities"] == 1
            assert family["first_state_s"] <= family["first_usable_s"]
            assert family["first_usable_s"] <= family["first_live_publication_s"]
        for registered in (charger, site, battery):
            assert registered.entity_id not in repr(readiness)
            assert registered.unique_id not in repr(readiness)
        assert RANDOM_SERIAL not in repr(readiness)
    finally:
        await hass.config_entries.async_unload(config_entry.entry_id)


async def test_cached_reload_defers_startup_cloud_work_during_retry_after(
    hass, config_entry, lifecycle_cloud, monkeypatch
):
    import time
    from custom_components.enphase_ev.refresh_runner import RefreshRunner

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    previous = config_entry.runtime_data.coordinator
    previous._backoff_until = time.monotonic() + 120
    warmup = EnphaseCoordinator.async_start_startup_warmup
    warmup.reset_mock()
    power_start = RefreshRunner.async_start_startup_power
    power_start.reset_mock()
    try:
        assert await hass.config_entries.async_reload(config_entry.entry_id)
        await hass.async_block_till_done()
        current = config_entry.runtime_data.coordinator
        assert current.cloud_retry_delay == pytest.approx(120, abs=2)
        assert lifecycle_cloud.await_count == 1
        power_start.assert_not_awaited()
        warmup.assert_not_awaited()
    finally:
        await hass.config_entries.async_unload(config_entry.entry_id)


async def test_cached_reload_retry_does_not_restart_retired_startup_reads(
    hass, config_entry, lifecycle_cloud, monkeypatch
):
    import time
    from custom_components.enphase_ev.refresh_runner import RefreshRunner

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    config_entry.runtime_data.coordinator._backoff_until = time.monotonic() + 120
    power = RefreshRunner.async_start_startup_power
    warmup = EnphaseCoordinator.async_start_startup_warmup
    power.reset_mock()
    warmup.reset_mock()
    waiting, release = asyncio.Event(), asyncio.Event()
    real_sleep = asyncio.sleep

    async def sleep(delay):
        if delay > 60:
            waiting.set()
            await release.wait()
        else:
            await real_sleep(delay)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    try:
        assert await hass.config_entries.async_reload(config_entry.entry_id)
        await asyncio.wait_for(waiting.wait(), timeout=1)
        current = config_entry.runtime_data.coordinator
        current.mark_runtime_stopped()
        current._backoff_until = None
        release.set()
        await hass.async_block_till_done(wait_background_tasks=True)
        assert lifecycle_cloud.await_count == 1
        power.assert_not_awaited()
        warmup.assert_not_awaited()
    finally:
        release.set()
        await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.parametrize("failure", ["apply", "bootstrap"])
async def test_failed_cached_handoff_runs_first_refresh_with_fresh_runtime(
    hass, config_entry, lifecycle_cloud, monkeypatch, caplog, failure
):
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    failed = []

    def fail(coord, _snapshot=None):
        failed.append(coord)
        coord.serials.add("partially-restored-charger")
        raise ValueError("handoff is unusable")

    async def fail_bootstrap(coord):
        fail(coord)

    if failure == "apply":
        monkeypatch.setattr(EnphaseCoordinator, "restore_reload_snapshot", fail)
    else:
        monkeypatch.setattr(
            EnphaseCoordinator, "async_bootstrap_cached_refresh", fail_bootstrap
        )
    try:
        with caplog.at_level("DEBUG", logger="custom_components.enphase_ev"):
            assert await hass.config_entries.async_reload(config_entry.entry_id)
        current = config_entry.runtime_data.coordinator
        assert len(failed) == 1 and not failed[0].runtime_active
        assert current is not failed[0] and current.runtime_active
        assert not current.cached_reload
        assert "partially-restored-charger" not in current.serials
        assert lifecycle_cloud.await_count == 2
        assert f"reload handoff {failure} failed (ValueError)" in caplog.text
        assert "handoff is unusable" not in caplog.text
    finally:
        await hass.config_entries.async_unload(config_entry.entry_id)


async def test_reload_uses_first_refresh_after_runtime_cleanup_times_out(
    hass, config_entry, lifecycle_cloud, monkeypatch, caplog
):
    from custom_components.enphase_ev import coordinator as coordinator_module

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    old = config_entry.runtime_data.coordinator
    old_session = old.client._guarded_read_session
    started, release = asyncio.Event(), asyncio.Event()

    async def pending_restore():
        started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            await release.wait()

    task = asyncio.create_task(pending_restore())
    old._battery_profile_recovery_restore_task = task
    await asyncio.wait_for(started.wait(), timeout=1)
    monkeypatch.setattr(coordinator_module, "RUNTIME_CLEANUP_TIMEOUT_S", 0)
    try:
        assert await hass.config_entries.async_reload(config_entry.entry_id)
        assert "Enphase runtime task(s) to stop" in caplog.text
        assert not config_entry.runtime_data.coordinator.cached_reload
        assert lifecycle_cloud.await_count == 2
        assert old_session.closed
    finally:
        release.set()
        await task
        await hass.config_entries.async_unload(config_entry.entry_id)


async def test_cached_reload_keeps_control_registry_identity_until_capability_is_known(
    hass, config_entry, coordinator_factory
):
    from homeassistant.helpers import entity_registry as er
    from custom_components.enphase_ev import number, switch

    coord = coordinator_factory()
    coord.begin_cached_reload(None)
    coord._devices_inventory_ready = True
    config_entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    registry = er.async_get(hass)
    controls = (
        (
            number,
            "number",
            "default_charge_level_number",
            number.DefaultChargeLevelNumber,
        ),
        (switch, "switch", "app_authentication", switch.AppAuthenticationSwitch),
        (switch, "switch", "rfid_authentication", switch.RfidAuthenticationSwitch),
    )
    existing, added = [], []
    for platform, domain, suffix, entity_type in controls:
        entity = registry.async_get_or_create(
            domain,
            DOMAIN,
            f"{DOMAIN}_{RANDOM_SERIAL}_{suffix}",
            config_entry=config_entry,
        )
        existing.append(
            registry.async_update_entity(entity.entity_id, name="Custom control")
        )
        await platform.async_setup_entry(
            hass, config_entry, lambda entities, **_: added.extend(entities)
        )
        assert not any(isinstance(item, entity_type) for item in added)
    assert all(registry.async_get(entity.entity_id) is entity for entity in existing)

    coord.publish_enrichment(
        {
            RANDOM_SERIAL: {
                "default_charge_level_supported": False,
                "app_auth_supported": False,
                "rfid_auth_supported": False,
            }
        }
    )
    assert all(registry.async_get(entity.entity_id) is None for entity in existing)


async def test_cached_reload_finishes_while_enabled_firmware_reads_are_pending(
    hass, config_entry, lifecycle_cloud, monkeypatch
):
    from homeassistant.helpers import entity_registry as er
    from custom_components import enphase_ev
    from custom_components.enphase_ev.evse_firmware import EvseFirmwareDetailsManager
    from custom_components.enphase_ev.firmware_catalog import FirmwareCatalogManager
    from custom_components.enphase_ev.gateway_software_update import (
        GatewaySoftwareUpdateManager,
    )

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    old = config_entry.runtime_data.coordinator
    old.inventory_runtime._set_type_device_buckets(
        {
            "envoy": {"count": 1, "devices": [{"serial_number": "test-gateway"}]},
            "iqevse": {"count": 1, "devices": [{"serial_number": RANDOM_SERIAL}]},
        },
        ["envoy", "iqevse"],
    )
    registry = er.async_get(hass)
    for unique_id in (
        f"{DOMAIN}_site_{old.site_id}_envoy_firmware",
        f"{DOMAIN}_{RANDOM_SERIAL}_charger_firmware",
    ):
        registry.async_get_or_create(
            "update", DOMAIN, unique_id, config_entry=config_entry
        )

    release = asyncio.Event()
    details_started, catalog_started, core_started = (
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )

    async def details(*args, **kwargs):
        details_started.set()
        await release.wait()
        return {}

    async def catalog(*args, **kwargs):
        catalog_started.set()
        await release.wait()
        return {}

    async def core():
        core_started.set()
        return {RANDOM_SERIAL: {"sn": RANDOM_SERIAL, "status": "available"}}

    lifecycle_cloud.side_effect = core
    monkeypatch.setattr(EvseFirmwareDetailsManager, "async_get_details", details)
    monkeypatch.setattr(FirmwareCatalogManager, "async_get_catalog", catalog)
    monkeypatch.setattr(
        GatewaySoftwareUpdateManager, "async_get_status", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(enphase_ev, "PLATFORMS", ["update"])
    entries = hass.config_entries
    monkeypatch.setattr(
        entries,
        "async_forward_entry_setups",
        type(entries).async_forward_entry_setups.__get__(entries),
    )
    reload = asyncio.create_task(entries.async_reload(config_entry.entry_id))
    try:
        async with asyncio.timeout(2):
            await details_started.wait()
            await catalog_started.wait()
            assert await asyncio.shield(reload)
            await core_started.wait()
        assert config_entry.state is ConfigEntryState.LOADED
        assert config_entry.runtime_data.coordinator.cached_reload
        assert not release.is_set()
    finally:
        release.set()
        await reload
        await hass.async_block_till_done()
        monkeypatch.setattr(
            entries,
            "async_forward_entry_unload",
            type(entries).async_forward_entry_unload.__get__(entries),
        )
        await entries.async_unload(config_entry.entry_id)


@pytest.mark.parametrize(
    ("telemetry", "live"),
    [
        ({}, False),
        ({"connectorStatusType": "NEW_UNKNOWN_STATUS"}, False),
        ({"charging": False}, True),
        ({"charging": "false"}, True),
        ({"connectorStatusType": "AVAILABLE"}, True),
    ],
)
async def test_reload_power_readiness_requires_actual_charging_telemetry(
    hass, config_entry, lifecycle_cloud, monkeypatch, telemetry, live
):
    from homeassistant.helpers import entity_registry as er
    from custom_components.enphase_ev.diagnostics import (
        async_get_config_entry_diagnostics,
    )
    from custom_components.enphase_ev.sensor import EnphasePowerSensor
    from custom_components.enphase_ev.switch import ChargingSwitch

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    registry = er.async_get(hass)
    registered = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{DOMAIN}_{RANDOM_SERIAL}_power",
        config_entry=config_entry,
        translation_key="power",
    )
    # A syntactically valid charger row can still omit all charging telemetry.
    row = {"sn": RANDOM_SERIAL, **telemetry}
    original_read = EnphaseCoordinator._async_read_core_status

    async def nested_read(coord):
        monkeypatch.setattr(
            coord.client,
            "_json",
            AsyncMock(
                return_value={"data": {"chargers": [row]}},
            ),
        )
        return await original_read(coord)

    monkeypatch.setattr(EnphaseCoordinator, "_async_update_data", _REAL_UPDATE_DATA)
    monkeypatch.setattr(EnphaseCoordinator, "_async_read_core_status", nested_read)
    try:
        assert await hass.config_entries.async_reload(config_entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        coord = config_entry.runtime_data.coordinator
        assert ChargingSwitch(coord, RANDOM_SERIAL).available is live
        if not live:
            with pytest.raises(ServiceValidationError) as stopped:
                await coord.async_stop_charging(RANDOM_SERIAL)
            assert stopped.value.translation_key == "charger_status_unavailable"
        sensor = EnphasePowerSensor(coord, RANDOM_SERIAL)
        assert sensor.native_value == 0
        hass.states.async_set(
            registered.entity_id, sensor.native_value, sensor.extra_state_attributes
        )
        await hass.async_block_till_done()
        report = await async_get_config_entry_diagnostics(hass, config_entry)
        power = report["coordinator"]["site_metrics"]["entity_readiness"][
            "charger_power"
        ]
        assert (power["first_usable_s"] is not None) is live
        assert (power["first_live_publication_s"] is not None) is live
    finally:
        await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.parametrize(
    "serials", [[{"unexpected": "object"}], [RANDOM_SERIAL_ALT, RANDOM_SERIAL_ALT]]
)
async def test_cached_reload_retains_registry_until_status_roster_is_valid(
    hass, config_entry, lifecycle_cloud, monkeypatch, serials
):
    from homeassistant.helpers import entity_registry as er

    entries = hass.config_entries
    assert await entries.async_setup(config_entry.entry_id)
    registry = er.async_get(hass)
    charger = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{DOMAIN}_{RANDOM_SERIAL}_status",
        config_entry=config_entry,
        translation_key="status",
    )
    read = AsyncMock(
        side_effect=[
            {
                "evChargerData": [
                    {"sn": serial, "charging": False} for serial in serials
                ]
            },
            {"evChargerData": [{"sn": RANDOM_SERIAL, "charging": False}]},
        ]
    )
    monkeypatch.setattr(EnphaseCoordinator, "_async_update_data", _REAL_UPDATE_DATA)
    monkeypatch.setattr(EnphaseCoordinator, "_async_read_core_status", read)
    try:
        assert await entries.async_reload(config_entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        coord = config_entry.runtime_data.coordinator
        assert coord.reload_core_refresh_pending
        assert not coord.has_authoritative_evse_status()
        assert coord.iter_serials() == [RANDOM_SERIAL]
        assert registry.async_get(charger.entity_id) is charger

        await coord.async_refresh()
        assert not coord.reload_core_refresh_pending
        assert coord.has_authoritative_evse_status()
        assert registry.async_get(charger.entity_id) is charger
    finally:
        await entries.async_unload(config_entry.entry_id)


@pytest.mark.parametrize(
    ("evse_buckets", "authoritative"),
    [
        ([{"type": "iqevse", "devices": [], "count": 0}], True),
        ([{"type": "iqevse", "devices": [None]}], False),
        ([{"type": "iqevse", "devices": [], "count": 1}], False),
        ([], False),
    ],
)
async def test_cached_reload_retires_last_charger_after_confirmed_empty_rosters(
    hass, config_entry, lifecycle_cloud, monkeypatch, evse_buckets, authoritative
):
    from homeassistant.helpers import entity_registry as er

    from custom_components.enphase_ev.coordinator import EVSE_EMPTY_STATUS_CONFIRMATIONS

    entries = hass.config_entries
    assert await entries.async_setup(config_entry.entry_id)
    registry = er.async_get(hass)
    charger = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{DOMAIN}_{RANDOM_SERIAL}_status",
        config_entry=config_entry,
        translation_key="status",
    )
    read_core = AsyncMock(return_value={"evChargerData": []})
    monkeypatch.setattr(EnphaseCoordinator, "_async_update_data", _REAL_UPDATE_DATA)
    monkeypatch.setattr(EnphaseCoordinator, "_async_read_core_status", read_core)
    try:
        assert await entries.async_reload(config_entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        coord = config_entry.runtime_data.coordinator
        assert coord.reload_core_refresh_pending
        assert registry.async_get(charger.entity_id) is charger
        coord.client.devices_inventory = AsyncMock(
            return_value={
                "result": [
                    {
                        "type": "envoy",
                        "devices": [{"serial_number": RANDOM_SERIAL_ALT}],
                    },
                    *evse_buckets,
                ]
            }
        )
        await coord.inventory_runtime._async_refresh_devices_inventory(force=True)
        assert coord.inventory_runtime.evse_inventory_explicitly_empty is authoritative

        for _ in range(EVSE_EMPTY_STATUS_CONFIRMATIONS - read_core.await_count):
            assert registry.async_get(charger.entity_id) is charger
            await coord.async_refresh()
        assert read_core.await_count == EVSE_EMPTY_STATUS_CONFIRMATIONS
        assert coord.reload_core_refresh_pending is not authoritative
        assert coord.has_authoritative_evse_status() is authoritative
        assert registry.async_get(charger.entity_id) is (
            None if authoritative else charger
        )
    finally:
        await entries.async_unload(config_entry.entry_id)


async def test_authoritative_reload_status_does_not_revive_cached_summary(
    hass, config_entry, lifecycle_cloud, monkeypatch
):
    from custom_components.enphase_ev.sensor import (
        EnphaseElectricalPhaseSensor,
        EnphaseStatusSensor,
    )

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    previous = config_entry.runtime_data.coordinator
    previous.data[RANDOM_SERIAL].update(
        phase_mode=1,
        evse_daily_energy_kwh=7.0,
        evse_timeseries_source="evse_timeseries",
        energy_today_sessions=[{"kwh": 7.0}],
    )
    now = dt_util.utcnow()
    _published_reload_deadlines(
        previous, status_at=now, summary_until=now - timedelta(seconds=1)
    )
    core_entered, release_core, summary_entered, release_summary = (
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )

    async def read_core(_coord):
        core_entered.set()
        await release_core.wait()
        return {"evChargerData": [{"sn": RANDOM_SERIAL, "charging": False}]}

    async def read_summary():
        summary_entered.set()
        await release_summary.wait()
        return [{"serialNumber": RANDOM_SERIAL, "status": "NORMAL", "phaseMode": 3}]

    monkeypatch.setattr(EnphaseCoordinator, "_async_update_data", _REAL_UPDATE_DATA)
    monkeypatch.setattr(EnphaseCoordinator, "_async_read_core_status", read_core)
    try:
        assert await hass.config_entries.async_reload(config_entry.entry_id)
        await asyncio.wait_for(core_entered.wait(), timeout=1)
        coord = config_entry.runtime_data.coordinator
        assert coord.evse_read_status_available
        assert not EnphaseStatusSensor(coord, RANDOM_SERIAL).available
        assert not EnphaseElectricalPhaseSensor(coord, RANDOM_SERIAL).available
        assert "evse_daily_energy_kwh" not in coord.data[RANDOM_SERIAL]
        assert "energy_today_sessions" not in coord.data[RANDOM_SERIAL]
        monkeypatch.setattr(coord.summary, "async_fetch", read_summary)
        monkeypatch.setattr(
            coord.summary, "read_deadline", lambda: now + timedelta(minutes=1)
        )
        summary = asyncio.create_task(
            coord.refresh_runner.async_refresh_evse_summary_for_warmup()
        )
        await asyncio.wait_for(summary_entered.wait(), timeout=1)
        release_core.set()
        await hass.async_block_till_done(wait_background_tasks=True)
        assert coord.evse_control_status_available
        assert EnphaseStatusSensor(coord, RANDOM_SERIAL).native_value is None
        release_summary.set()
        await summary
        sensor = EnphaseStatusSensor(coord, RANDOM_SERIAL)
        assert sensor.available
        assert sensor.native_value == "Normal"
        phase = EnphaseElectricalPhaseSensor(coord, RANDOM_SERIAL)
        assert phase.available
        assert phase.native_value == "Three Phase"
    finally:
        release_core.set()
        release_summary.set()
        await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.parametrize("telemetry", ["missing", "expired", "fresh"])
async def test_reload_confirms_new_charger_with_already_acquired_site_telemetry(
    hass, config_entry, lifecycle_cloud, monkeypatch, telemetry
):
    from homeassistant.helpers import entity_registry as er

    from custom_components.enphase_ev.const import AUTH_APP_SETTING
    from custom_components.enphase_ev.sensor import EnphaseStatusSensor
    from custom_components.enphase_ev.switch import AppAuthenticationSwitch

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    registry = er.async_get(hass)
    original_status = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{DOMAIN}_{RANDOM_SERIAL}_status",
        config_entry=config_entry,
        translation_key="status",
    )
    registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{DOMAIN}_{RANDOM_SERIAL}_power",
        config_entry=config_entry,
        translation_key="power",
        disabled_by=er.RegistryEntryDisabler.USER,
    )
    core_entered, release_core = asyncio.Event(), asyncio.Event()

    async def read_core(_coord):
        core_entered.set()
        await release_core.wait()
        return {
            "evChargerData": [
                {
                    "sn": serial,
                    "connected": True,
                    "charging": False,
                    "sch_d": {"info": [{"type": "GREEN_CHARGING"}]},
                }
                for serial in (RANDOM_SERIAL, RANDOM_SERIAL_ALT)
            ]
        }

    monkeypatch.setattr(EnphaseCoordinator, "_async_update_data", _REAL_UPDATE_DATA)
    monkeypatch.setattr(EnphaseCoordinator, "_async_read_core_status", read_core)
    try:
        assert await hass.config_entries.async_reload(config_entry.entry_id)
        await asyncio.wait_for(core_entered.wait(), timeout=1)
        coord = config_entry.runtime_data.coordinator
        summary = AsyncMock(
            return_value=[
                {"serialNumber": RANDOM_SERIAL, "status": "AVAILABLE"},
                {"serialNumber": RANDOM_SERIAL_ALT, "status": "NORMAL"},
            ]
        )
        daily = AsyncMock(return_value={RANDOM_SERIAL_ALT: {"energy_kwh": 2}})
        lifetime = AsyncMock(return_value={RANDOM_SERIAL_ALT: {"energy_kwh": 12}})
        monkeypatch.setattr(coord.client, "summary_v2", summary)
        monkeypatch.setattr(coord.client, "evse_timeseries_daily_energy", daily)
        monkeypatch.setattr(coord.client, "evse_timeseries_lifetime_energy", lifetime)
        auth = AsyncMock(return_value=[{"key": AUTH_APP_SETTING, "value": False}])
        charge_mode = AsyncMock(return_value="MANUAL_CHARGING")
        monkeypatch.setattr(coord.client, "charger_auth_settings", auth)
        monkeypatch.setattr(coord.client, "charge_mode", charge_mode)
        monkeypatch.setattr(
            coord.evse_runtime,
            "async_resolve_green_battery_settings",
            AsyncMock(return_value={}),
        )
        monkeypatch.setattr(
            coord.evse_runtime,
            "async_resolve_charger_config",
            AsyncMock(return_value={}),
        )
        await coord.refresh_runner.async_refresh_secondary_evse_state_for_warmup()
        auth.assert_awaited_once_with(RANDOM_SERIAL)
        if telemetry != "missing":
            await coord.refresh_runner.async_refresh_evse_summary_for_warmup()
            await coord.refresh_runner.async_refresh_evse_timeseries_for_warmup()
        assert list(coord.data) == [RANDOM_SERIAL]
        if telemetry == "fresh":
            hass.states.async_set(
                original_status.entity_id, "Available", {"status_raw": "AVAILABLE"}
            )
            await asyncio.sleep(0)
            coord.finish_startup_readiness_warmup()
            readiness = coord.startup_readiness
            assert readiness.diagnostics()["charger_status"]["live_entities"] == 1
        if telemetry == "expired":
            monkeypatch.setattr(coord.summary, "_read_valid_until", dt_util.utcnow())
            monkeypatch.setattr(
                coord.evse_timeseries, "_daily_cache_fresh", lambda _: False
            )
            monkeypatch.setattr(
                coord.evse_timeseries, "_lifetime_cache_fresh", lambda: False
            )
        release_core.set()
        await hass.async_block_till_done(wait_background_tasks=True)
        new_row = coord.data[RANDOM_SERIAL_ALT]
        assert [call.args[0] for call in auth.await_args_list] == [
            RANDOM_SERIAL,
            RANDOM_SERIAL_ALT,
        ]
        assert AppAuthenticationSwitch(coord, RANDOM_SERIAL_ALT).available
        assert (
            coord.evse_runtime.resolve_charge_mode_pref(RANDOM_SERIAL)
            == "MANUAL_CHARGING"
        )
        status = EnphaseStatusSensor(coord, RANDOM_SERIAL_ALT)
        if telemetry == "fresh":
            assert status.native_value == "Normal"
            assert new_row["evse_daily_energy_kwh"] == 2
            assert new_row["evse_lifetime_energy_kwh"] == 12
            new_status = registry.async_get_or_create(
                "sensor",
                DOMAIN,
                f"{DOMAIN}_{RANDOM_SERIAL_ALT}_status",
                config_entry=config_entry,
                translation_key="status",
            )
            hass.states.async_set(
                new_status.entity_id, "Normal", {"status_raw": "NORMAL"}
            )
            registry.async_get_or_create(
                "sensor",
                DOMAIN,
                f"{DOMAIN}_{RANDOM_SERIAL_ALT}_power",
                config_entry=config_entry,
                translation_key="power",
                disabled_by=er.RegistryEntryDisabler.USER,
            )
            await hass.async_block_till_done()
            assert readiness.diagnostics()["charger_status"]["live_entities"] == 2
            assert readiness._stop_timer is None
        else:
            assert status.native_value != "Normal"
            assert "evse_daily_energy_kwh" not in new_row
            assert "evse_lifetime_energy_kwh" not in new_row
        for request in (summary, daily, lifetime):
            assert request.await_count == (0 if telemetry == "missing" else 1)
    finally:
        release_core.set()
        await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.parametrize("settings_fail", [False, True])
async def test_empty_reload_starts_evse_reads_after_warmup_deadline(
    hass, config_entry, lifecycle_cloud, monkeypatch, settings_fail
):
    from homeassistant.exceptions import ConfigEntryAuthFailed

    from custom_components.enphase_ev.refresh_plan import WARMUP_EVSE_STAGE
    from custom_components.enphase_ev.request_metrics import (
        record_request_attempt,
        record_request_timings,
    )
    from custom_components.enphase_ev.diagnostics import (
        async_get_config_entry_diagnostics,
    )

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    config_entry.runtime_data.coordinator.data = {}
    core_entered, release_core = asyncio.Event(), asyncio.Event()

    async def read_core(_coord):
        core_entered.set()
        await release_core.wait()
        return {"evChargerData": [{"sn": RANDOM_SERIAL, "charging": False}]}

    monkeypatch.setattr(EnphaseCoordinator, "_async_update_data", _REAL_UPDATE_DATA)
    monkeypatch.setattr(EnphaseCoordinator, "_async_read_core_status", read_core)
    try:
        assert await hass.config_entries.async_reload(config_entry.entry_id)
        await asyncio.wait_for(core_entered.wait(), timeout=1)
        coord = config_entry.runtime_data.coordinator
        daily_sampled = asyncio.Event()

        async def read_daily(**_kwargs):
            record_request_attempt()
            record_request_timings(network_s=0.02)
            daily_sampled.set()
            return {RANDOM_SERIAL: {"energy_kwh": 2.0}}

        async def read_charge_mode(_serials):
            if settings_fail:
                await daily_sampled.wait()
                raise ConfigEntryAuthFailed("Deferred charger settings failed")
            return {}

        secondary = AsyncMock(side_effect=read_charge_mode)
        daily = AsyncMock(side_effect=read_daily)
        monkeypatch.setattr(coord.client, "evse_timeseries_daily_energy", daily)
        monkeypatch.setattr(
            coord.client, "evse_timeseries_lifetime_energy", AsyncMock()
        )
        monkeypatch.setattr(coord.evse_runtime, "async_resolve_charge_modes", secondary)
        for name in (
            "async_resolve_green_battery_settings",
            "async_resolve_auth_settings",
            "async_resolve_charger_config",
        ):
            monkeypatch.setattr(coord.evse_runtime, name, AsyncMock(return_value={}))
        timings = {}
        await coord.refresh_runner._run_warmup_evse_stage(
            replace(WARMUP_EVSE_STAGE, deadline_s=0), timings
        )
        assert timings["evse_deadline_exceeded"] == 1.0
        assert not coord.data
        daily.assert_not_awaited()
        secondary.assert_not_awaited()

        release_core.set()
        await hass.async_block_till_done(wait_background_tasks=True)
        if not settings_fail:
            assert coord.data[RANDOM_SERIAL]["evse_daily_energy_kwh"] == 2.0
        daily.assert_awaited_once()
        secondary.assert_awaited_once()
        diagnostics = await async_get_config_entry_diagnostics(hass, config_entry)
        deferred = diagnostics["coordinator"]["site_metrics"][
            "deferred_evse_warmup_phase_timings"
        ]
        assert deferred["cloud_calls"] == 1
        assert deferred["request_network_s"] == 0.02
        assert "evse_s" in deferred
        error = diagnostics["coordinator"]["site_metrics"]["warmup_last_error"]
        assert error == ("Deferred charger settings failed" if settings_fail else None)
    finally:
        release_core.set()
        await hass.config_entries.async_unload(config_entry.entry_id)


async def test_reload_keeps_active_power_baseline_until_next_energy_sample(
    hass, config_entry, lifecycle_cloud, monkeypatch
):
    from custom_components.enphase_ev.sensor import EnphasePowerSensor
    from custom_components.enphase_ev.const import (
        EVSE_LIVE_POWER,
        EVSE_POWER_VALID_UNTIL,
        EVSE_RESTORED_POWER_UNTIL,
    )

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    old = config_entry.runtime_data.coordinator
    stamp = dt_util.utcnow() - timedelta(seconds=60)
    original_expiry = _published_reload_deadlines(old, status_at=stamp)
    old.data[RANDOM_SERIAL].update(
        actual_charging=True,
        lifetime_kwh=40.0,
        derived_power_w=7200,
        derived_power_method="lifetime_energy_window",
        derived_last_lifetime_kwh=40.0,
        derived_last_energy_ts=stamp.timestamp(),
        derived_last_sample_ts=stamp.timestamp(),
        **{EVSE_POWER_VALID_UNTIL: original_expiry},
    )
    monkeypatch.setattr(EnphaseCoordinator, "_async_update_data", _REAL_UPDATE_DATA)
    monkeypatch.setattr(
        EnphaseCoordinator,
        "_async_read_core_status",
        AsyncMock(
            return_value={
                "ts": int(stamp.timestamp()),
                "evChargerData": [{"sn": RANDOM_SERIAL, "charging": True}],
            },
        ),
    )
    try:
        assert await hass.config_entries.async_reload(config_entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        coord = config_entry.runtime_data.coordinator
        sensor = EnphasePowerSensor(coord, RANDOM_SERIAL)
        assert sensor.available
        assert sensor.native_value == 7200
        assert coord.data[RANDOM_SERIAL][EVSE_RESTORED_POWER_UNTIL] == original_expiry
        assert coord.data[RANDOM_SERIAL]["derived_last_energy_ts"] == stamp.timestamp()

        monkeypatch.setattr(
            coord.summary,
            "async_fetch",
            AsyncMock(
                return_value=[
                    {
                        "serialNumber": RANDOM_SERIAL,
                        "lifeTimeConsumption": 40.1,
                        "lastReportedAt": (stamp + timedelta(seconds=60)).isoformat(),
                    }
                ]
            ),
        )
        summary_until = dt_util.utcnow() + timedelta(minutes=10)
        monkeypatch.setattr(coord.summary, "read_deadline", lambda: summary_until)
        await coord.refresh_runner.async_refresh_evse_summary_for_warmup()
        payload = coord.data[RANDOM_SERIAL]
        assert EVSE_RESTORED_POWER_UNTIL not in payload
        assert EVSE_LIVE_POWER in payload
        assert payload["derived_power_w"] == 6000
        assert payload["derived_last_sample_ts"] == stamp.timestamp() + 60
        accepted = EnphasePowerSensor(coord, RANDOM_SERIAL)
        assert (
            accepted.extra_state_attributes["sampled_at_utc"]
            == (stamp + timedelta(seconds=60)).isoformat()
        )
        assert payload[EVSE_POWER_VALID_UNTIL] == summary_until

        assert await hass.config_entries.async_reload(config_entry.entry_id)
        fresh = config_entry.runtime_data.coordinator
        assert fresh.data[RANDOM_SERIAL][EVSE_RESTORED_POWER_UNTIL] == summary_until
    finally:
        await hass.config_entries.async_unload(config_entry.entry_id)


async def test_cached_summary_expires_on_its_own_timer_after_core_refresh(
    hass, config_entry, lifecycle_cloud, monkeypatch
):
    import time

    from custom_components.enphase_ev import coordinator as coordinator_module
    from custom_components.enphase_ev.const import EVSE_RESTORED_SUMMARY_UNTIL
    from custom_components.enphase_ev.sensor import EnphaseStatusSensor

    now = dt_util.utcnow()
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: now)
    timers = []

    def schedule(_hass, _delay, callback):
        cancel = Mock()
        timers.append((callback, cancel))
        return cancel

    monkeypatch.setattr(
        "custom_components.enphase_ev.evse_runtime.async_call_later", schedule
    )
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    previous = config_entry.runtime_data.coordinator
    original_summary_until = now + timedelta(seconds=45)
    _published_reload_deadlines(
        previous, status_at=now, summary_until=original_summary_until
    )
    # An empty accepted Summary response has advanced the store clock but has
    # not authorized the existing label.
    previous.summary._cache = (time.monotonic(), [], 600)
    monkeypatch.setattr(EnphaseCoordinator, "_async_update_data", _REAL_UPDATE_DATA)
    monkeypatch.setattr(
        EnphaseCoordinator,
        "_async_read_core_status",
        AsyncMock(
            return_value={"evChargerData": [{"sn": RANDOM_SERIAL, "charging": False}]},
        ),
    )
    try:
        assert await hass.config_entries.async_reload(config_entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        coord = config_entry.runtime_data.coordinator
        sensor = EnphaseStatusSensor(coord, RANDOM_SERIAL)
        assert coord.evse_control_status_available
        assert sensor.available
        assert sensor.native_value == "Available"
        assert (
            coord.data[RANDOM_SERIAL][EVSE_RESTORED_SUMMARY_UNTIL]
            == original_summary_until
        )
        monkeypatch.setattr(coord.summary, "async_fetch", AsyncMock(return_value=[]))
        await coord.async_refresh()
        sensor = EnphaseStatusSensor(coord, RANDOM_SERIAL)
        assert sensor.available
        assert sensor.native_value == "Available"
        assert (
            coord.data[RANDOM_SERIAL][EVSE_RESTORED_SUMMARY_UNTIL]
            == original_summary_until
        )
        now = original_summary_until
        expire, cancel = timers[-1]
        cancel.assert_not_called()
        expire(now)
        assert not sensor.available
        assert coord.evse_control_status_available
    finally:
        await hass.config_entries.async_unload(config_entry.entry_id)


async def test_first_authoritative_reload_retry_still_uses_minimal_core(
    hass, config_entry, lifecycle_cloud, monkeypatch
):
    from custom_components.enphase_ev.api import OptionalEndpointUnavailable

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    monkeypatch.setattr(EnphaseCoordinator, "_async_update_data", _REAL_UPDATE_DATA)
    replies = AsyncMock(
        side_effect=[
            OptionalEndpointUnavailable("Unsupported body"),
            OptionalEndpointUnavailable("Unsupported body again"),
            {"evChargerData": [{"sn": RANDOM_SERIAL, "charging": False}]},
        ]
    )
    monkeypatch.setattr(EnphaseCoordinator, "_async_read_core_status", replies)

    try:
        assert await hass.config_entries.async_reload(config_entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        coord = config_entry.runtime_data.coordinator
        assert not coord.evse_control_status_available
        assert coord.reload_core_refresh_pending

        optional = AsyncMock()
        monkeypatch.setattr(coord.refresh_runner, "async_run_refresh_plan", optional)
        await coord.async_refresh()
        assert coord.reload_core_refresh_pending
        assert not coord.evse_control_status_available
        optional.assert_awaited_once()

        optional.reset_mock()
        optional.side_effect = AssertionError("optional poll ran ahead of status")
        await coord.async_refresh()
        assert coord.evse_control_status_available
        assert not coord.reload_core_refresh_pending
        optional.assert_not_awaited()
    finally:
        await hass.config_entries.async_unload(config_entry.entry_id)


async def test_manual_reload_uses_cold_setup_if_schedule_task_does_not_drain(
    hass, config_entry, lifecycle_cloud, monkeypatch
):
    from custom_components.enphase_ev import schedule_sync as schedule_sync_mod

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    schedule_sync = config_entry.runtime_data.coordinator.schedule_sync
    started, cancelled, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def refresh(*, reason):
        assert reason == "interval"
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancelled.set()
            await release.wait()

    monkeypatch.setattr(schedule_sync, "async_refresh", refresh)
    monkeypatch.setattr(schedule_sync_mod, "SCHEDULE_SYNC_STOP_TIMEOUT_S", 0)
    schedule_sync._handle_interval()
    await asyncio.wait_for(started.wait(), timeout=1)
    try:
        assert await hass.config_entries.async_reload(config_entry.entry_id)
        assert cancelled.is_set()
        assert lifecycle_cloud.await_count == 2
        assert not config_entry.runtime_data.coordinator.cached_reload
        assert (
            "reload_unload_s"
            not in config_entry.runtime_data.coordinator.setup_phase_timings
        )
    finally:
        release.set()
        await hass.async_block_till_done()
        await hass.config_entries.async_unload(config_entry.entry_id)


async def test_queued_reload_cannot_consume_standalone_unload_handoff(
    hass, config_entry, lifecycle_cloud, monkeypatch
):
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    entered, release = asyncio.Event(), asyncio.Event()

    async def stop_schedule():
        entered.set()
        await release.wait()

    coord = config_entry.runtime_data.coordinator
    monkeypatch.setattr(coord.schedule_sync, "async_stop", stop_schedule)
    standalone = asyncio.create_task(
        hass.config_entries.async_unload(config_entry.entry_id)
    )
    await asyncio.wait_for(entered.wait(), timeout=1)
    queued = asyncio.create_task(
        hass.config_entries.async_reload(config_entry.entry_id)
    )
    await asyncio.sleep(0)
    release.set()
    assert await standalone
    assert await queued
    try:
        assert lifecycle_cloud.await_count == 2
        assert (
            "reload_unload_s"
            not in config_entry.runtime_data.coordinator.setup_phase_timings
        )
    finally:
        await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.parametrize(
    ("boundary", "change"),
    [
        ("import", "credentials"),
        ("import", "disabled"),
        ("cached_bootstrap", "credentials"),
        ("cached_bootstrap", "disabled"),
        ("cached_bootstrap", "options"),
    ],
)
async def test_reload_revalidates_entry_before_platform_forwarding(
    hass, config_entry, lifecycle_cloud, monkeypatch, boundary, change
):
    from custom_components.enphase_ev import _load_setup_modules
    from custom_components.enphase_ev.const import CONF_EAUTH, OPT_FAST_POLL_INTERVAL

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    entered, release = asyncio.Event(), asyncio.Event()
    original_import = hass.async_add_import_executor_job

    async def pause_setup_import(target, *args):
        if target is _load_setup_modules:
            entered.set()
            await release.wait()
        return await original_import(target, *args)

    if boundary == "import":
        monkeypatch.setattr(hass, "async_add_import_executor_job", pause_setup_import)
    else:
        bootstrap = EnphaseCoordinator.async_bootstrap_cached_refresh

        async def pause_cached_bootstrap(coord):
            await bootstrap(coord)
            entered.set()
            await release.wait()

        monkeypatch.setattr(
            EnphaseCoordinator, "async_bootstrap_cached_refresh", pause_cached_bootstrap
        )
    reload = asyncio.create_task(
        hass.config_entries.async_reload(config_entry.entry_id)
    )
    await asyncio.wait_for(entered.wait(), timeout=1)
    if change == "disabled":
        disable = asyncio.create_task(
            hass.config_entries.async_set_disabled_by(
                config_entry.entry_id, ConfigEntryDisabler.USER
            )
        )
        try:
            await asyncio.sleep(0)
            assert config_entry.disabled_by is ConfigEntryDisabler.USER
        finally:
            release.set()
        assert not await reload
        assert await disable
        assert lifecycle_cloud.await_count == 1
        assert getattr(config_entry, "runtime_data", None) is None
        return
    if change == "credentials":
        hass.config_entries.async_update_entry(
            config_entry, data={**config_entry.data, CONF_EAUTH: "replaced"}
        )
    else:
        hass.config_entries.async_update_entry(
            config_entry, options={**config_entry.options, OPT_FAST_POLL_INTERVAL: 37}
        )
    release.set()
    assert await reload
    try:
        assert lifecycle_cloud.await_count == 2
        assert config_entry.runtime_data.applied_data == config_entry.data
        assert config_entry.runtime_data.applied_options == config_entry.options
        assert (
            "reload_unload_s"
            not in config_entry.runtime_data.coordinator.setup_phase_timings
        )
    finally:
        await hass.config_entries.async_unload(config_entry.entry_id)


async def test_reload_retries_in_core_after_another_edit_during_fresh_fallback(
    hass, config_entry, lifecycle_cloud, monkeypatch
):
    from custom_components.enphase_ev.const import OPT_API_TIMEOUT

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    cached_started, release_cached = asyncio.Event(), asyncio.Event()
    first_started, release_first = asyncio.Event(), asyncio.Event()
    cached = EnphaseCoordinator.async_bootstrap_cached_refresh
    first = EnphaseCoordinator.async_bootstrap_first_refresh
    forward = AsyncMock(wraps=hass.config_entries.async_forward_entry_setups)

    async def pause_cached(coord):
        await cached(coord)
        cached_started.set()
        await release_cached.wait()

    async def pause_first(coord):
        first_started.set()
        await release_first.wait()
        await first(coord)

    monkeypatch.setattr(
        EnphaseCoordinator, "async_bootstrap_cached_refresh", pause_cached
    )
    monkeypatch.setattr(
        EnphaseCoordinator, "async_bootstrap_first_refresh", pause_first
    )
    monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", forward)
    reload = asyncio.create_task(
        hass.config_entries.async_reload(config_entry.entry_id)
    )
    try:
        await asyncio.wait_for(cached_started.wait(), timeout=1)
        hass.config_entries.async_update_entry(
            config_entry, options={**config_entry.options, OPT_API_TIMEOUT: 31}
        )
        release_cached.set()
        await asyncio.wait_for(first_started.wait(), timeout=1)
        hass.config_entries.async_update_entry(
            config_entry, options={**config_entry.options, OPT_API_TIMEOUT: 32}
        )
        release_first.set()
        assert not await reload
        assert config_entry.state is ConfigEntryState.SETUP_RETRY
        assert getattr(config_entry, "runtime_data", None) is None
        forward.assert_not_awaited()
    finally:
        release_cached.set()
        release_first.set()
        await reload
        await hass.config_entries.async_unload(config_entry.entry_id)


async def test_cached_reload_honors_legacy_site_only_option(
    hass,
    config_entry,
    lifecycle_cloud,
):
    from custom_components.enphase_ev.const import CONF_SITE_ONLY

    hass.config_entries.async_update_entry(
        config_entry,
        data={
            key: value
            for key, value in config_entry.data.items()
            if key != CONF_SITE_ONLY
        },
        options={**config_entry.options, CONF_SITE_ONLY: True},
    )
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    try:
        assert config_entry.runtime_data.coordinator.site_only
        assert await hass.config_entries.async_reload(config_entry.entry_id)
        coord = config_entry.runtime_data.coordinator
        assert coord.cached_reload and coord.site_only
        assert not coord.iter_serials()
        assert not coord._evse_status_refresh_enabled()
    finally:
        await hass.config_entries.async_unload(config_entry.entry_id)


async def test_gateway_only_reload_publishes_storm_guard_during_warmup(
    hass, config_entry, lifecycle_cloud, monkeypatch
):
    from homeassistant.helpers import entity_registry as er

    from custom_components import enphase_ev
    from custom_components.enphase_ev import refresh_runner
    from custom_components.enphase_ev.api import EnphaseEVClient
    from custom_components.enphase_ev.const import (
        CONF_SELECTED_TYPE_KEYS,
        CONF_SITE_ONLY,
    )
    from custom_components.enphase_ev.refresh_plan import RefreshPlan

    entries = hass.config_entries
    entries.async_update_entry(
        config_entry,
        data={
            **config_entry.data,
            CONF_SELECTED_TYPE_KEYS: ["envoy"],
            CONF_SERIALS: [],
            CONF_SITE_ONLY: True,
        },
    )
    assert await entries.async_setup(config_entry.entry_id)
    profile = AsyncMock(return_value={"data": {"stormGuardState": "enabled"}})
    lifecycle_cloud.reset_mock(return_value=True)
    lifecycle_cloud.return_value = {}
    warmup_plan = refresh_runner.warmup_plan

    def storm_guard_plan(coordinator):
        keys = {"battery_site_settings_s", "battery_settings_s", "storm_guard_s"}
        return RefreshPlan(
            stages=tuple(
                replace(
                    stage,
                    parallel_tasks=tuple(
                        task for task in stage.parallel_tasks if task.timing_key in keys
                    ),
                    ordered_tasks=tuple(
                        task for task in stage.ordered_tasks if task.timing_key in keys
                    ),
                )
                for stage in warmup_plan(coordinator).stages
            )
        )

    monkeypatch.setattr(refresh_runner, "warmup_plan", storm_guard_plan)
    monkeypatch.setattr(enphase_ev, "PLATFORMS", ["switch"])
    monkeypatch.setattr(
        entries,
        "async_forward_entry_setups",
        type(entries).async_forward_entry_setups.__get__(entries),
    )
    monkeypatch.setattr(
        EnphaseCoordinator, "async_start_startup_warmup", _REAL_STARTUP_WARMUP
    )
    monkeypatch.setattr(EnphaseEVClient, "storm_guard_profile", profile)
    monkeypatch.setattr(
        EnphaseEVClient,
        "battery_site_settings",
        AsyncMock(return_value={"data": {"hasEncharge": True, "showStormGuard": True}}),
    )
    monkeypatch.setattr(
        EnphaseEVClient,
        "battery_settings_details",
        AsyncMock(return_value={"data": {}}),
    )
    try:
        async with asyncio.timeout(5):
            assert await entries.async_reload(config_entry.entry_id)
            while config_entry.runtime_data.coordinator._warmup_task is None:
                await asyncio.sleep(0)
            coord = config_entry.runtime_data.coordinator
            await asyncio.shield(coord._warmup_task)
            await hass.async_block_till_done()
        assert coord.cached_reload and coord.site_only
        lifecycle_cloud.assert_awaited_once()
        profile.assert_awaited_once()
        entity_id = er.async_get(hass).async_get_entity_id(
            "switch", DOMAIN, f"{DOMAIN}_site_{coord.site_id}_storm_guard"
        )
        assert hass.states.get(entity_id).state == "on"
    finally:
        monkeypatch.setattr(
            entries,
            "async_forward_entry_unload",
            type(entries).async_forward_entry_unload.__get__(entries),
        )
        await entries.async_unload(config_entry.entry_id)


async def test_restored_retry_timer_waits_for_cached_entry_to_load(
    hass, config_entry, lifecycle_cloud, monkeypatch
):
    import time
    from custom_components.enphase_ev import coordinator as coordinator_module

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    config_entry.runtime_data.coordinator._backoff_until = time.monotonic() + 90
    forwarded = hass.config_entries.async_forward_entry_setups
    entered, release = asyncio.Event(), asyncio.Event()
    timers = {}

    async def hold_forward(entry, platforms):
        await forwarded(entry, platforms)
        entered.set()
        await release.wait()

    def schedule(_hass, _delay, callback):
        timers[callback.__name__] = callback
        return Mock()

    monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", hold_forward)
    monkeypatch.setattr(coordinator_module, "async_call_later", schedule)
    reload = asyncio.create_task(
        hass.config_entries.async_reload(config_entry.entry_id)
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=1)
        timers["_resume"](dt_util.utcnow())
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert config_entry.state is ConfigEntryState.SETUP_IN_PROGRESS
        assert lifecycle_cloud.await_count == 1
        release.set()
        assert await reload
        await hass.async_block_till_done(wait_background_tasks=True)
        assert lifecycle_cloud.await_count == 2
    finally:
        release.set()
        await reload
        await hass.config_entries.async_unload(config_entry.entry_id)


async def test_status_recovery_save_cannot_overwrite_newer_summary_power(
    hass, config_entry, lifecycle_cloud, monkeypatch
):
    from homeassistant.helpers import entity_registry as er
    from custom_components.enphase_ev.evse_status_health import EvseStatusHealth
    from custom_components.enphase_ev.number import ChargingAmpsNumber

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    new_serial = generate_serial()
    old = config_entry.runtime_data.coordinator
    old.serials.add(RANDOM_SERIAL_ALT)
    old.data[RANDOM_SERIAL_ALT] = {"sn": RANDOM_SERIAL_ALT, "status": "available"}
    registry = er.async_get(hass)
    removed = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{DOMAIN}_{RANDOM_SERIAL_ALT}_status",
        config_entry=config_entry,
    )
    stamp = dt_util.utcnow() - timedelta(seconds=60)
    _published_reload_deadlines(old, status_at=stamp)
    old.data[RANDOM_SERIAL].update(
        actual_charging=True,
        charge_mode="SMART",
        charge_mode_pref="SMART",
        charge_mode_pref_source="scheduler",
        schedule_type="SMART",
        min_amp=6,
        max_amp=16,
        charging_level=16,
        charging_level_source="runtime",
        charging_amps_supported=True,
        lifetime_kwh=40.0,
        derived_power_w=7200,
        derived_power_method="lifetime_energy_window",
        derived_last_lifetime_kwh=40.0,
        derived_last_sample_ts=stamp.timestamp(),
        derived_last_energy_ts=stamp.timestamp(),
    )
    entered, release = asyncio.Event(), asyncio.Event()

    async def restored_health(health):
        health.available = False

    async def save_health(_health):
        entered.set()
        await release.wait()

    monkeypatch.setattr(EvseStatusHealth, "async_restore", restored_health)
    monkeypatch.setattr(EvseStatusHealth, "_async_save", save_health)
    monkeypatch.setattr(EnphaseCoordinator, "_async_update_data", _REAL_UPDATE_DATA)
    monkeypatch.setattr(
        EnphaseCoordinator,
        "_async_read_core_status",
        AsyncMock(
            return_value={
                "evChargerData": [
                    {"sn": RANDOM_SERIAL, "charging": True},
                    {"sn": new_serial, "charging": False},
                ]
            },
        ),
    )
    try:
        assert await hass.config_entries.async_reload(config_entry.entry_id)
        await asyncio.wait_for(entered.wait(), timeout=1)
        coord = config_entry.runtime_data.coordinator
        assert not coord.evse_control_status_available
        acquired = stamp + timedelta(seconds=60)
        monkeypatch.setattr(
            coord.summary, "read_deadline", lambda: acquired + timedelta(minutes=1)
        )
        monkeypatch.setattr(
            coord.summary,
            "async_fetch",
            AsyncMock(
                return_value=[
                    {
                        "serialNumber": RANDOM_SERIAL,
                        "lifeTimeConsumption": 40.1,
                        "lastReportedAt": acquired.isoformat(),
                    },
                    {"serialNumber": new_serial, "status": "NORMAL"},
                ]
            ),
        )
        await coord.refresh_runner.async_refresh_evse_summary_for_warmup()
        assert coord.data[RANDOM_SERIAL]["derived_power_w"] == 6000
        assert registry.async_get(removed.entity_id) is removed
        assert coord.active_evse_serials() is None
        assert new_serial not in coord.data
        assert new_serial not in coord.iter_serials()
        release.set()
        await hass.async_block_till_done(wait_background_tasks=True)
        assert new_serial in coord.iter_serials()
        assert registry.async_get(removed.entity_id) is None
        assert coord.data[RANDOM_SERIAL]["derived_power_w"] == 6000
        assert (
            coord.data[RANDOM_SERIAL]["derived_last_sample_ts"] == acquired.timestamp()
        )
        assert coord.evse_control_status_available
        assert coord.evse_runtime.resolve_charge_mode_pref(RANDOM_SERIAL) is None
        amps = ChargingAmpsNumber(coord, RANDOM_SERIAL)
        assert not amps.available
        with pytest.raises(ServiceValidationError):
            await amps.async_set_native_value(32)
        start = AsyncMock(return_value={"status": "not_ready"})
        monkeypatch.setattr(coord.client, "start_charging", start)
        with pytest.raises(ServiceValidationError):
            await coord.async_start_charging(
                RANDOM_SERIAL, requested_amps=32, allow_unplugged=True
            )
        start.assert_not_awaited()
        coord.set_desired_charging(RANDOM_SERIAL, False)
        await coord.async_start_charging(RANDOM_SERIAL, allow_unplugged=True)
        assert start.await_args.kwargs["include_level"] is False
        assert start.await_args.kwargs["strict_preference"] is True
        assert RANDOM_SERIAL not in coord.last_set_amps
        coord.summary.async_fetch.return_value = [
            {"serialNumber": RANDOM_SERIAL, "chargeLevelDetails": {"min": 6, "max": 40}}
        ]
        await coord.refresh_runner.async_refresh_evse_summary_for_warmup()
        assert ChargingAmpsNumber(coord, RANDOM_SERIAL).available
        await coord.async_start_charging(
            RANDOM_SERIAL, requested_amps=32, allow_unplugged=True
        )
        assert start.await_args.args[:2] == (RANDOM_SERIAL, 32)
    finally:
        release.set()
        await hass.config_entries.async_unload(config_entry.entry_id)


async def test_cloud_reachable_reload_preserves_short_site_retry(
    hass,
    config_entry,
    lifecycle_cloud,
    monkeypatch,
    battery_owner_site_settings,
    site_retry_clock,
):
    """A reload can briefly remove reachability while a site read is pending."""
    from homeassistant.helpers import entity_registry as er
    from custom_components import enphase_ev
    from custom_components.enphase_ev.api import EnphaseEVClient
    from custom_components.enphase_ev.const import CONF_SITE_ONLY
    from tests.components.enphase_ev.conftest import _seed_default_type_buckets

    def settings(reserve):
        return {
            "data": {
                "profile": "self-consumption",
                "batteryBackupPercentage": reserve,
                "systemTask": False,
            }
        }

    read = AsyncMock(side_effect=[settings(20), TimeoutError(), settings(35)])
    monkeypatch.setattr(EnphaseEVClient, "battery_settings_details", read)
    monkeypatch.setattr(
        EnphaseEVClient,
        "battery_site_settings",
        AsyncMock(return_value=battery_owner_site_settings),
    )

    async def poll(coord):
        _seed_default_type_buckets(coord)
        await coord.battery_runtime.async_refresh_battery_site_settings()
        await coord.battery_runtime.async_refresh_battery_settings()
        coord.last_success_utc = dt_util.utcnow()
        return {}

    monkeypatch.setattr(EnphaseCoordinator, "_async_update_data", poll)
    entries = hass.config_entries
    entries.async_update_entry(
        config_entry, data={**config_entry.data, CONF_SITE_ONLY: True, CONF_SERIALS: []}
    )
    monkeypatch.setattr(enphase_ev, "PLATFORMS", ["binary_sensor", "number"])
    for method in ("async_forward_entry_setups", "async_forward_entry_unload"):
        monkeypatch.setattr(
            entries, method, getattr(type(entries), method).__get__(entries)
        )
    assert await entries.async_setup(config_entry.entry_id)
    try:
        coord = config_entry.runtime_data.coordinator
        entity_id = er.async_get(hass).async_get_entity_id(
            "binary_sensor", DOMAIN, f"{DOMAIN}_site_{coord.site_id}_cloud_reachable"
        )
        reserve_id = er.async_get(hass).async_get_entity_id(
            "number", DOMAIN, f"{DOMAIN}_site_{coord.site_id}_battery_reserve"
        )
        assert hass.states.get(entity_id).state == "on"
        assert float(hass.states.get(reserve_id).state) == 20
        await coord.battery_runtime.async_refresh_battery_settings(force=True)
        deadline = coord.endpoint_family_next_retry_mono("battery_settings")
        assert deadline == site_retry_clock.value + 30
        forward = entries.async_forward_entry_setups

        async def check_unloaded(entry, platforms):
            assert hass.states.get(entity_id).state == "unavailable"
            assert hass.states.get(reserve_id).state == "unavailable"
            await forward(entry, platforms)

        monkeypatch.setattr(entries, "async_forward_entry_setups", check_unloaded)
        assert await entries.async_reload(config_entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        restored = config_entry.runtime_data.coordinator
        assert hass.states.get(entity_id).state == "on"
        assert restored.endpoint_family_next_retry_mono("battery_settings") == deadline
        assert read.await_count == 2
        site_retry_clock.value += 60
        await restored.async_refresh()
        await hass.async_block_till_done()
        assert read.await_count == 3
        assert restored.battery_reserve_editable
        assert restored.last_update_success
        assert float(hass.states.get(reserve_id).state) == 35
    finally:
        await entries.async_unload(config_entry.entry_id)
