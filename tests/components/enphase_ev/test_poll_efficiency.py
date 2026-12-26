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
    coord._endpoint_manual_bypass_active = True
    assert not coord.endpoint_family_should_run("storm_guard")
    state.next_retry_mono = now - 1
    assert coord.endpoint_family_should_run("storm_guard")
    coord.note_endpoint_family_success("system_events")
    assert 900 <= state.next_retry_mono - state.last_success_mono <= 930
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
    coord.client.request_attempts.extend([now - 3601, now - 10, now])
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
    assert runtime._idle_profile_ttl(900.0) == 900.0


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
    coord._endpoint_manual_bypass_active = True
    await coord.system_events_runtime.async_refresh()
    await coord.battery_runtime.async_refresh_battery_schedules()
    coord.client.system_dashboard_events.assert_not_awaited()
    coord.client.battery_schedules.assert_awaited_once_with()
