"""Background polling and command readback under cloud pressure."""

import asyncio
import time
from unittest.mock import AsyncMock

import pytest

from custom_components.enphase_ev.control_updates import ControlUpdate


def test_rate_limits_protect_idle_reads_and_allow_confirmation(coordinator_factory):
    coord = coordinator_factory()
    coord._endpoint_manual_bypass_active = True
    now = time.monotonic()
    for family in ("battery_status", "system_events"):
        state = coord._endpoint_family_state(family)
        state.last_status = 429
        state.cooldown_active = True
        state.next_retry_mono = now + 60
    assert not coord.endpoint_family_should_run("system_events")
    assert not coord.endpoint_family_should_run("storm_alert")
    assert coord.endpoint_family_should_run("battery_site_settings")
    coord.control_updates.updates["cfg_schedule", None] = ControlUpdate(
        "battery_settings", {}, now
    )
    coord.note_endpoint_family_success("battery_schedules")
    coord._endpoint_manual_bypass_active = False
    assert coord.endpoint_family_should_run("battery_schedules")
    assert not coord.endpoint_family_should_run("storm_guard")
    state.next_retry_mono = now - 1
    assert coord.endpoint_family_should_run("storm_guard")
    coord.note_endpoint_family_success("system_events")
    assert 900 <= state.next_retry_mono - state.last_success_mono <= 990
    assert not coord.endpoint_family_should_run("system_events")
    assert not coord.endpoint_family_should_run("battery_status")


@pytest.mark.asyncio
async def test_overlapping_outage_reads_share_sample(coordinator_factory):
    coord = coordinator_factory()

    async def read():
        await asyncio.sleep(0)
        return {"is_grid_outage": False, "has_battery": True}

    coord.client.off_grid_due_to_grid_outage = AsyncMock(side_effect=read)
    refresh = coord.battery_runtime.async_refresh_grid_outage_context
    await asyncio.gather(refresh(), refresh())
    coord.client.off_grid_due_to_grid_outage.assert_awaited_once_with()
    await refresh(force=True)
    assert coord.client.off_grid_due_to_grid_outage.await_count == 2


def test_http_attempts_roll_off_independently_of_poll_reset(coordinator_factory):
    coord = coordinator_factory()
    now = time.monotonic()
    coord.client._request_attempts.extend([now - 3601, now - 10, now])
    coord.client.reset_request_count()
    assert coord.collect_site_metrics()["http_attempts_last_hour"] == 2


def test_locked_ai_keeps_short_confirmation_window(coordinator_factory):
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    runtime._reserve_profile_lock = True
    coord._battery_profile = "ai_optimisation"
    coord._battery_polling_interval_s = 60
    assert runtime._idle_profile_ttl(
        300.0
    ) == runtime._battery_profile_refresh_cache_ttl_seconds(300.0)


@pytest.mark.asyncio
async def test_targeted_schedule_readback_skips_unrelated_events(coordinator_factory):
    coord = coordinator_factory()
    coord.client.battery_schedules = AsyncMock(return_value={"cfg": {"details": []}})
    coord.client.system_dashboard_events = AsyncMock()
    coord.note_endpoint_family_success("battery_schedules")
    coord.note_endpoint_family_success("system_events")
    coord.control_updates.updates["cfg_schedule", None] = ControlUpdate(
        "battery_settings", {}, time.monotonic()
    )
    await coord.system_events_runtime.async_refresh()
    await coord.battery_runtime.async_refresh_battery_schedules()
    coord.client.system_dashboard_events.assert_not_awaited()
    coord.client.battery_schedules.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_profile_confirmation_reads_live_status_during_cache(coordinator_factory):
    coord = coordinator_factory()
    coord.client.battery_status = AsyncMock(return_value={})
    runtime = coord.battery_runtime
    await runtime.async_refresh_battery_status()
    assert not runtime.battery_status_refresh_due()
    coord.control_updates.updates["system_profile", None] = ControlUpdate(
        "battery_profile", {}, time.monotonic()
    )
    assert runtime.battery_status_refresh_due()
    await runtime.async_refresh_battery_status()
    assert coord.client.battery_status.await_count == 2
    coord.note_endpoint_family_success("tariff")
    assert not coord.endpoint_family_should_run("tariff")


@pytest.mark.asyncio
async def test_grid_outage_fallback_keeps_early_retry(coordinator_factory, monkeypatch):
    from .test_grid_profile_restart import _activation_error

    coord = coordinator_factory()
    now = time.monotonic()
    monkeypatch.setattr(time, "monotonic", lambda: now)
    coord.client.off_grid_due_to_grid_outage = AsyncMock(
        side_effect=[
            {
                "is_grid_outage": False,
                "show_grid_connect": False,
                "has_battery": True,
                "is_sunlight_backup": False,
            },
            _activation_error(429),
        ]
    )
    refresh = coord.battery_runtime.async_refresh_grid_outage_context
    await refresh()
    now += 60
    await refresh()
    assert coord.client.off_grid_due_to_grid_outage.await_count == 2
    now += 299
    assert coord.grid_mode == "on_grid"


@pytest.mark.asyncio
async def test_grid_mode_confirmation_bypasses_success_only(coordinator_factory):
    from .test_grid_profile_restart import _activation_error

    coord = coordinator_factory()
    runtime = coord.battery_runtime
    coord.client.site_livestream_payload = AsyncMock(
        return_value={"meters": {"gridRelay": "OPER_RELAY_CLOSED"}}
    )
    await runtime.async_refresh_grid_mode_status(force=True)
    assert not runtime.grid_mode_status_refresh_due()
    coord.control_updates.updates["grid_mode", None] = ControlUpdate(
        "grid_mode", {"mode": "off_grid"}, time.monotonic()
    )
    assert runtime.grid_mode_status_refresh_due()
    await runtime.async_refresh_grid_mode_status()
    assert coord.client.site_livestream_payload.await_count == 2
    coord.note_endpoint_family_failure("grid_mode_status", _activation_error(429))
    assert not runtime.grid_mode_status_refresh_due()


@pytest.mark.asyncio
async def test_acknowledged_command_refresh_stays_targeted(
    coordinator_factory, monkeypatch
):
    from custom_components.enphase_ev.control_updates import tracked_control
    from custom_components.enphase_ev.coordinator import DataUpdateCoordinator

    coord = coordinator_factory()
    coord.note_endpoint_family_success("system_events")
    observed = []

    async def refresh(self):
        observed.append(self.endpoint_family_should_run("system_events"))

    monkeypatch.setattr(DataUpdateCoordinator, "async_request_refresh", refresh)

    @tracked_control("battery_reserve", arguments=("reserve",), group="battery_profile")
    async def reserve_command(runtime, reserve):
        key = ("battery_reserve", None)
        controls = runtime.coordinator.control_updates
        controls.finish(key, controls.updates[key], acknowledged=True)
        assert not controls.pending_controls
        await asyncio.create_task(runtime.coordinator.async_request_refresh())

    await reserve_command(coord.battery_runtime, 20)
    await coord.async_request_refresh()
    assert observed == [False, True]


@pytest.mark.asyncio
async def test_outage_check_tracks_expiring_relay(coordinator_factory):
    coord = coordinator_factory()
    coord._grid_mode_status_supported = True
    coord._grid_mode_status = "on_grid"
    coord._grid_mode_status_last_success_mono = time.monotonic() - 301
    coord.client.off_grid_due_to_grid_outage = AsyncMock(
        return_value={"is_grid_outage": False}
    )
    await coord.battery_runtime.async_refresh_grid_outage_context()
    state = coord._endpoint_family_state("grid_outage_context")
    assert state.next_retry_mono - state.last_success_mono == pytest.approx(60)


@pytest.mark.asyncio
async def test_queued_outage_refresh_respects_retirement(coordinator_factory):
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    coord.client.off_grid_due_to_grid_outage = AsyncMock()
    async with runtime._outage_refresh_lock:
        queued = asyncio.create_task(
            runtime.async_refresh_grid_outage_context(force=True)
        )
        await asyncio.sleep(0)
        coord.mark_runtime_stopped()
    await queued
    coord.client.off_grid_due_to_grid_outage.assert_not_awaited()


@pytest.mark.parametrize(
    "begin,end,expected",
    [(None, None, (90, 240)), (0, None, (0, 240)), (None, 15, (90, 15))],
)
def test_cfg_omitted_hours_use_matching_schedule(
    coordinator_factory, begin, end, expected
):
    coord = coordinator_factory()
    coord._battery_cfg_schedule_id = "chosen"
    coord._battery_charge_begin_time = begin
    coord._battery_charge_end_time = end
    coord._battery_schedules_payload = {
        "cfg": {
            "details": [
                {"scheduleId": "other"},
                {"scheduleId": "chosen", "startTime": "01:30", "endTime": "04:00"},
            ]
        }
    }
    assert coord.battery_runtime.current_charge_from_grid_schedule_window() == expected
    for payload in ({}, {"cfg": {"details": []}}):
        coord._battery_schedules_payload = payload
        assert coord.battery_runtime.current_charge_from_grid_schedule_window() == (
            120 if begin is None else begin,
            300 if end is None else end,
        )


def test_settings_preceding_ai_lock_expire_early(coordinator_factory):
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    coord._battery_polling_interval_s = 60
    coord._battery_settings_cache_until = time.monotonic() + 240
    coord.note_endpoint_family_success("battery_settings", success_ttl_s=300)
    health = coord._endpoint_family_state("battery_settings")
    health.last_success_mono -= 61
    assert not runtime.battery_settings_refresh_due()
    coord._battery_profile = "ai_optimisation"
    runtime._reserve_profile_lock = True
    assert runtime.battery_settings_refresh_due()
    health.cooldown_active = True
    assert not runtime.battery_settings_refresh_due()


@pytest.mark.asyncio
async def test_edit_shares_pending_profile_read(coordinator_factory):
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    coord.note_endpoint_family_success("storm_guard")
    coord._endpoint_family_state("storm_guard").last_success_mono -= 90
    lock = runtime._profile_read_locks["storm_guard"]
    fetch = AsyncMock()
    async with lock:
        waiting = asyncio.create_task(
            runtime._async_prepare_edit_source("storm_guard", lock, fetch)
        )
        await asyncio.sleep(0)
        coord.note_endpoint_family_success("storm_guard")
    await waiting
    fetch.assert_not_awaited()
