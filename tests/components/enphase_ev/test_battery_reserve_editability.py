"""Exercise Battery Reserve through the entity and BatteryConfig readback."""

import asyncio
from contextlib import asynccontextmanager
from datetime import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from time import monotonic

import aiohttp
from homeassistant.exceptions import ServiceValidationError
import pytest
from yarl import URL

from custom_components.enphase_ev import battery_runtime
from custom_components.enphase_ev.const import BATTERY_SETTINGS_CACHE_TTL
from custom_components.enphase_ev.number import (
    BatteryReserveNumber,
    EVBatteryLimitNumber,
)
from custom_components.enphase_ev.switch import RestrictBatteryDischargeScheduleSwitch


@pytest.fixture
async def ai_reserve(coordinator_factory, monkeypatch, request):
    coord = coordinator_factory()
    coord.last_update_success = True
    coord.kick_fast = Mock()
    coord.async_request_refresh = AsyncMock()
    client = coord.client

    # The owner did not report a subtype. Use the subtype from the documented
    # AI Optimisation Profile capture to exercise subtype preservation.
    profile = {
        "profile": "ai_optimisation",
        "operationModeSubType": "prioritize-energy",
        "batteryBackupPercentage": 20,
        "systemTask": False,
        "rbdControl": {
            "show": True,
            "enabled": False,
            "locked": True,
            "scheduleSupported": True,
        },
    }
    if not getattr(request, "param", True):
        del profile["operationModeSubType"]
    settings = {"data": dict(profile)}
    site_settings = {
        "data": {
            "hasEncharge": True,
            "showAiOptiSavingsMode": True,
            "showBatteryBackupPercentage": True,
            "userDetails": {"isOwner": True, "isInstaller": False},
        }
    }
    # Keep the real client parsing, settings merge, and accepted-write callback.
    monkeypatch.setattr(
        client, "battery_site_settings", AsyncMock(return_value=site_settings)
    )
    read = AsyncMock(
        side_effect=[settings, {"data": {**profile, "isBatteryChangePending": False}}]
    )
    monkeypatch.setattr(client, "_battery_config_request", read)
    write = AsyncMock(return_value={"message": "success"})
    monkeypatch.setattr(client, "_json", write)
    runtime = coord.battery_runtime
    await runtime.async_refresh_battery_site_settings(force=True)
    assert await runtime.async_refresh_battery_settings(force=True)
    assert await runtime.async_refresh_storm_guard_profile(force=True)
    read.side_effect = None
    return coord, BatteryReserveNumber(coord), profile, read, write


async def test_ai_reserve_is_editable_with_locked_discharge_schedule(ai_reserve):
    coord, number, profile, read, write = ai_reserve
    assert coord.battery_profile == "ai_optimisation"
    assert coord.battery_write_access_confirmed
    assert coord.battery_system_task is False
    assert coord.battery_show_battery_backup_percentage is True
    assert number.native_value == 20
    assert number.available
    discharge = RestrictBatteryDischargeScheduleSwitch(coord)
    assert discharge.available
    assert discharge.is_on is False
    assert discharge.extra_state_attributes["read_only"] is True
    runtime = coord.battery_runtime
    runtime.ev_preferences.observe_site_capabilities(
        {"isUseBatteryForEVSESupported": True}
    )
    ev_limit = EVBatteryLimitNumber(coord)
    assert ev_limit.native_value == 20
    assert not coord.restrict_battery_discharge_schedule_available

    for setter, args, kwargs in (
        (coord.async_set_restrict_battery_discharge_schedule_enabled, (True,), {}),
        (
            coord.async_set_restrict_battery_discharge_schedule_time,
            (),
            {"start": time(8)},
        ),
        (coord.async_set_restrict_battery_discharge_schedule_limit, (50,), {}),
    ):
        with pytest.raises(ServiceValidationError) as exc_info:
            await setter(*args, **kwargs)
        assert exc_info.value.translation_key == "schedule_unavailable"
    write.assert_not_awaited()

    await number.async_set_native_value(21)
    target = {**profile, "batteryBackupPercentage": 21}
    write.assert_awaited_once()
    method, url = write.await_args.args
    assert method == "PUT"
    assert url.endswith(f"/batterySettings/{coord.site_id}")
    assert write.await_args.kwargs["json"] == {"batteryBackupPercentage": 21}

    # The first Profile read after acknowledgement still reports 20%.
    read.return_value = {"data": {**profile, "isBatteryChangePending": False}}
    assert await runtime.async_refresh_storm_guard_profile(force=True)
    assert number.native_value == 20
    assert number.extra_state_attributes["control_update_status"] == "pending"
    assert number.extra_state_attributes["requested_reserve_percentage"] == 21

    # Settings can echo the requested reserve before Profile confirms it.
    read.return_value = {"data": target}
    assert await runtime.async_refresh_battery_settings(force=True)
    assert number.native_value == 20
    assert ev_limit.native_value == 20
    assert coord.battery_profile_pending

    assert await runtime.async_refresh_storm_guard_profile(force=True)
    assert number.native_value == 21
    assert ev_limit.native_value == 21
    assert number.extra_state_attributes["control_update_status"] == "confirmed"
    assert not coord.battery_profile_pending
    assert coord.battery_profile == profile["profile"]
    assert (
        coord.battery_effective_operation_mode_sub_type
        == profile["operationModeSubType"]
    )
    assert coord.battery_restrict_battery_discharge_schedule_enabled is False
    assert coord.battery_rbd_control["locked"] is True
    assert not coord.restrict_battery_discharge_schedule_available
    write.assert_awaited_once()


@pytest.mark.parametrize(
    ("field", "feedback"),
    [
        ("batteryBackupPercentage", {}),
        ("profile", {}),
        ("profile", {"profile": "cost_savings"}),
        ("operationModeSubType", {}),
        ("operationModeSubType", {"operationModeSubType": None}),
        ("operationModeSubType", {"operationModeSubType": "different-subtype"}),
    ],
)
async def test_ai_reserve_stays_pending_for_inconclusive_profile(
    ai_reserve, field, feedback
):
    coord, number, profile, read, write = ai_reserve
    await number.async_set_native_value(21)
    target = {**profile, "batteryBackupPercentage": 21}
    del target[field]
    target.update(feedback)
    read.return_value = {"data": target}

    assert await coord.battery_runtime.async_refresh_storm_guard_profile(force=True)
    assert number.native_value == 20
    assert number.extra_state_attributes["control_update_status"] == "pending"
    assert coord.battery_profile_pending
    write.assert_awaited_once()


async def test_ai_reserve_stays_pending_after_profile_read_failure(ai_reserve):
    coord, number, profile, read, write = ai_reserve
    await number.async_set_native_value(21)
    read.side_effect = TimeoutError

    assert not await coord.battery_runtime.async_refresh_storm_guard_profile(force=True)
    assert number.native_value == 20
    assert coord.battery_profile_pending

    read.side_effect = None
    read.return_value = {"data": {**profile, "batteryBackupPercentage": 21}}
    assert await coord.battery_runtime.async_refresh_storm_guard_profile(force=True)
    assert number.native_value == 21
    assert not coord.battery_profile_pending
    write.assert_awaited_once()


@pytest.mark.parametrize("from_settings", [False, True])
async def test_protected_confirmation_respects_bounds_learned_after_ack(
    ai_reserve, from_settings
):
    coord, number, profile, read, write = ai_reserve
    runtime = coord.battery_runtime
    await number.async_set_native_value(21)

    read.return_value = {"data": {"batteryBackupPercentageMax": 20}}
    if from_settings:
        await coord.client.battery_settings_details()
    else:
        assert await runtime.async_refresh_storm_guard_profile(force=True)

    requested = {**profile, "batteryBackupPercentage": 21}
    read.return_value = {"data": requested}
    assert await runtime.async_refresh_storm_guard_profile(force=True)
    assert number.native_max_value == 20
    assert coord.battery_profile_pending
    assert number.native_value == 20

    read.return_value = {"data": {**requested, "batteryBackupPercentageMax": 25}}
    assert await runtime.async_refresh_storm_guard_profile(force=True)
    assert not coord.battery_profile_pending
    assert number.native_value == 21
    write.assert_awaited_once()


@pytest.mark.parametrize("direct", [False, True])
async def test_protected_confirmation_ignores_bounds_for_other_settings_profile(
    ai_reserve, direct
):
    coord, number, profile, read, write = ai_reserve
    runtime = coord.battery_runtime
    await number.async_set_native_value(21)

    read.return_value = {
        "data": {
            **profile,
            "profile": "self-consumption",
            "batteryBackupPercentageMax": 20,
        }
    }
    if direct:
        await coord.client.battery_settings_details()
    else:
        assert await runtime.async_refresh_battery_settings(force=True)
    read.return_value = {"data": {**profile, "batteryBackupPercentage": 21}}
    assert await runtime.async_refresh_storm_guard_profile(force=True)

    assert not coord.battery_profile_pending
    assert number.native_value == 21
    write.assert_awaited_once()


@pytest.mark.parametrize(
    "stale_settings",
    [
        {"profile": "self-consumption"},
        {"profile": None},
        {"operationModeSubType": "other-ai-subtype"},
        {"operationModeSubType": None},
        {"systemTask": None},
    ],
)
async def test_locked_ai_reserve_rejects_conflicting_settings_write_base(
    ai_reserve, stale_settings
):
    coord, number, profile, read, write = ai_reserve
    runtime = coord.battery_runtime
    read.return_value = {"data": {**profile, **stale_settings}}
    assert await runtime.async_refresh_battery_settings(force=True)
    refreshed_profile = dict(profile)
    if "systemTask" in stale_settings:
        del refreshed_profile["systemTask"]
    read.return_value = {"data": refreshed_profile}
    assert await runtime.async_refresh_storm_guard_profile(force=True)
    assert coord.battery_profile == "ai_optimisation"
    assert number.native_value == 20

    assert not number.available
    with pytest.raises(ServiceValidationError) as exc_info:
        await number.async_set_native_value(21)
    assert exc_info.value.translation_key == "battery_reserve_unavailable"
    write.assert_not_awaited()

    read.return_value = {"data": profile}
    assert await runtime.async_refresh_battery_settings(force=True)
    assert number.available


@pytest.mark.parametrize("settings_control", [{"locked": False}, None])
@pytest.mark.parametrize("invalid_profile", [False, True])
async def test_later_settings_cannot_clear_profile_reserve_lock(
    ai_reserve, settings_control, invalid_profile
):
    coord, number, profile, read, write = ai_reserve
    read.return_value = {"data": {**profile, "rbdControl": settings_control}}
    assert await coord.battery_runtime.async_refresh_battery_settings(force=True)
    if invalid_profile:
        read.return_value = {
            "data": {**profile, "profile": "invalid", "rbdControl": settings_control}
        }
        assert await coord.battery_runtime.async_refresh_storm_guard_profile(force=True)

    assert not number.available
    with pytest.raises(ServiceValidationError) as exc_info:
        await number.async_set_native_value(21)
    assert exc_info.value.translation_key == "battery_reserve_unavailable"
    write.assert_not_awaited()


@pytest.mark.parametrize("profile_key", [{}, {"profile": "ai_optimisation"}])
async def test_partial_profile_lock_conflict_keeps_reserve_unavailable(
    ai_reserve, profile_key
):
    coord, number, _profile, read, write = ai_reserve
    locked = {"rbdControl": {"locked": False}} if not profile_key else {}
    read.return_value = {"data": {**profile_key, **locked}}
    assert await coord.battery_runtime.async_refresh_storm_guard_profile(force=True)

    assert not number.available
    write.assert_not_awaited()


async def test_supported_settings_fallback_retires_expired_ai_lock(
    ai_reserve, monkeypatch
):
    coord, number, profile, read, write = ai_reserve
    monkeypatch.setattr(
        coord.battery_state,
        "_battery_profile_authoritative_seen_mono",
        monotonic() - 3600,
    )
    read.return_value = {
        "data": {
            **profile,
            "profile": "self-consumption",
            "rbdControl": {"locked": False},
        }
    }
    assert await coord.battery_runtime.async_refresh_battery_settings(force=True)

    assert coord.battery_profile == "self-consumption"
    assert number.available
    await number.async_set_native_value(21)
    write.assert_awaited_once()


async def test_settings_fallback_clears_profile_limits_for_next_ai_period(
    ai_reserve, monkeypatch
):
    coord, number, profile, read, write = ai_reserve
    runtime = coord.battery_runtime
    read.return_value = {"data": {**profile, "batteryBackupPercentageMax": 20}}
    assert await runtime.async_refresh_storm_guard_profile(force=True)
    assert number.native_max_value == 20

    monkeypatch.setattr(
        coord.battery_state,
        "_battery_profile_authoritative_seen_mono",
        monotonic() - 3600,
    )
    read.return_value = {
        "data": {
            **profile,
            "profile": "self-consumption",
            "rbdControl": {"locked": False},
        }
    }
    assert await runtime.async_refresh_battery_settings(force=True)
    assert coord.battery_profile == "self-consumption"

    read.return_value = {"data": profile}
    assert await runtime.async_refresh_battery_settings(force=True)
    assert await runtime.async_refresh_storm_guard_profile(force=True)
    assert number.available
    assert number.native_max_value == 100
    await number.async_set_native_value(21)
    write.assert_awaited_once()


async def test_newer_self_consumption_profile_retires_old_ai_settings_lock(ai_reserve):
    coord, number, profile, read, write = ai_reserve
    runtime = coord.battery_runtime
    read.return_value = {
        "data": {
            **profile,
            "profile": "self-consumption",
            "rbdControl": {"locked": False},
        }
    }
    assert await runtime.async_refresh_storm_guard_profile(force=True)
    read.return_value = {"data": {"batteryBackupPercentage": 20}}
    assert await runtime.async_refresh_battery_settings(force=True)

    assert coord.battery_profile == "self-consumption"
    assert number.available
    await number.async_set_native_value(21)
    write.assert_awaited_once()


async def test_partial_non_ai_profile_cannot_deny_later_ai_regional_control(
    ai_reserve,
):
    coord, number, profile, read, write = ai_reserve
    runtime = coord.battery_runtime
    site = coord.client.battery_site_settings.return_value["data"]
    site["isEmea"] = True
    await runtime.async_refresh_battery_site_settings(force=True)
    read.return_value = {
        "data": {
            **profile,
            "profile": "self-consumption",
            "rbdControl": {"locked": False},
        }
    }
    assert await runtime.async_refresh_storm_guard_profile(force=True)
    read.return_value = {"data": {"cfgControl": {"show": False}}}
    assert await runtime.async_refresh_storm_guard_profile(force=True)

    read.return_value = {"data": profile}
    assert await runtime.async_refresh_battery_settings(force=True)
    assert await runtime.async_refresh_storm_guard_profile(force=True)
    assert number.available
    await number.async_set_native_value(21)
    write.assert_awaited_once()


async def test_delayed_profile_does_not_refresh_expired_reserve_evidence(
    ai_reserve, monkeypatch
):
    coord, number, profile, read, write = ai_reserve
    runtime = coord.battery_runtime
    started = asyncio.Event()
    release = asyncio.Event()
    offset = 0
    monkeypatch.setattr(
        battery_runtime, "time", SimpleNamespace(monotonic=lambda: monotonic() + offset)
    )

    async def profile_response(*args, **_kwargs):
        if "/profile/" in args[1]:
            started.set()
            await release.wait()
        return {"data": profile}

    read.side_effect = profile_response
    pending = asyncio.create_task(runtime.async_refresh_storm_guard_profile(force=True))
    try:
        await started.wait()
        offset = BATTERY_SETTINGS_CACHE_TTL + 1
        await runtime.async_refresh_battery_site_settings(force=True)
        assert await runtime.async_refresh_battery_settings(force=True)
    finally:
        release.set()
        assert await pending

    assert not number.available
    write.assert_not_awaited()


async def test_locked_ai_reserve_rejects_busy_settings_from_direct_read(ai_reserve):
    coord, number, profile, read, write = ai_reserve
    read.return_value = {"data": {**profile, "systemTask": True}}
    await coord.client.battery_settings_details()
    assert coord.battery_system_task is False

    assert not number.available
    with pytest.raises(ServiceValidationError) as exc_info:
        await number.async_set_native_value(21)
    assert exc_info.value.translation_key == "battery_reserve_unavailable"
    write.assert_not_awaited()


def _set_manual_profile_for_ev_preflight(runtime, profile):
    manual = {"data": {**profile, "profile": "self-consumption"}}
    runtime.parse_battery_profile_payload(manual)
    runtime.apply_battery_settings_readback(manual)
    assert not runtime.ai_optimisation_blocks_writes


async def test_delayed_ev_preflight_cannot_override_newer_site_role_denial(ai_reserve):
    coord, number, profile, read, write = ai_reserve
    runtime = coord.battery_runtime
    started = asyncio.Event()
    release = asyncio.Event()

    async def old_settings(*_args, **_kwargs):
        started.set()
        await release.wait()
        return {
            "data": {
                **profile,
                "userDetails": {"isOwner": True, "isInstaller": False},
                "devices": {"iqEvse": {"useBatteryForEVSE": False, "batteryLimit": 20}},
            }
        }

    _set_manual_profile_for_ev_preflight(runtime, profile)
    read.side_effect = old_settings
    update = asyncio.create_task(runtime.ev_preferences.async_update(enabled=True))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        runtime.parse_battery_profile_payload({"data": profile})
        coord.client.battery_site_settings.return_value["data"]["userDetails"] = {
            "isOwner": False,
            "isInstaller": False,
        }
        await runtime.async_refresh_battery_site_settings(force=True)
    finally:
        release.set()
        with pytest.raises(ServiceValidationError):
            await update

    assert not number.available
    assert not coord.battery_write_access_confirmed
    write.assert_not_awaited()


async def test_delayed_ev_preflight_cannot_override_site_regional_cfg_denial(
    ai_reserve,
):
    coord, number, profile, read, write = ai_reserve
    runtime = coord.battery_runtime
    site = coord.client.battery_site_settings.return_value["data"]
    site.update({"isEmea": True, "cfgControl": {"show": True}})
    await runtime.async_refresh_battery_site_settings(force=True)
    assert number.available
    started = asyncio.Event()
    release = asyncio.Event()

    async def old_settings(*_args, **_kwargs):
        started.set()
        await release.wait()
        return {"data": {**profile, "cfgControl": {"show": True}}}

    _set_manual_profile_for_ev_preflight(runtime, profile)
    read.side_effect = old_settings
    update = asyncio.create_task(runtime.ev_preferences.async_update(enabled=True))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        runtime.parse_battery_profile_payload({"data": profile})
        site["cfgControl"] = {"show": False}
        await runtime.async_refresh_battery_site_settings(force=True)
    finally:
        release.set()
        with pytest.raises(ServiceValidationError):
            await update

    assert coord.battery_cfg_control_show is True
    assert not number.available
    with pytest.raises(ServiceValidationError) as exc_info:
        await number.async_set_native_value(21)
    assert exc_info.value.translation_key == "battery_reserve_unavailable"
    write.assert_not_awaited()


@pytest.mark.parametrize("direct", [False, True])
@pytest.mark.parametrize("clear", [None, {"show": None}])
async def test_explicit_regional_cfg_clear_restores_rbd_visibility_fallback(
    ai_reserve, direct, clear
):
    coord, number, profile, read, write = ai_reserve
    runtime = coord.battery_runtime
    site = coord.client.battery_site_settings.return_value["data"]
    site["isEmea"] = True
    await runtime.async_refresh_battery_site_settings(force=True)
    if direct:
        read.return_value = {"data": {**profile, "cfgControl": {"show": True}}}
        await coord.client.battery_settings_details()
    else:
        site["cfgControl"] = {"show": True}
        await runtime.async_refresh_battery_site_settings(force=True)
    assert number.available

    changes = {
        "cfgControl": clear,
        "rbdControl": {**profile["rbdControl"], "show": False},
    }
    if direct:
        read.return_value = {"data": {**profile, **changes}}
        await coord.client.battery_settings_details()
    else:
        site.update(changes)
        await runtime.async_refresh_battery_site_settings(force=True)
    read.return_value = {"data": profile}
    assert await runtime.async_refresh_storm_guard_profile(force=True)

    assert not number.available
    write.assert_not_awaited()


async def test_delayed_settings_cannot_override_newer_profile_regional_denial(
    ai_reserve,
):
    coord, number, profile, read, write = ai_reserve
    runtime = coord.battery_runtime
    site = coord.client.battery_site_settings.return_value["data"]
    site.update({"isEmea": True, "cfgControl": {"show": True}})
    await runtime.async_refresh_battery_site_settings(force=True)
    assert number.available
    started = asyncio.Event()
    release = asyncio.Event()

    async def settings_response(*args, **_kwargs):
        if "/profile/" in args[1]:
            return {"data": {**profile, "cfgControl": {"show": False}}}
        started.set()
        await release.wait()
        return {"data": {**profile, "cfgControl": {"show": True}}}

    read.side_effect = settings_response
    pending = asyncio.create_task(runtime.async_refresh_battery_settings(force=True))
    try:
        await started.wait()
        assert await runtime.async_refresh_storm_guard_profile(force=True)
        assert not number.available
    finally:
        release.set()
        assert await pending

    assert coord.battery_cfg_control_show is True
    assert not number.available
    with pytest.raises(ServiceValidationError) as exc_info:
        await number.async_set_native_value(21)
    assert exc_info.value.translation_key == "battery_reserve_unavailable"
    write.assert_not_awaited()


async def test_newer_site_visibility_permits_reserve_with_delayed_settings_denial(
    ai_reserve,
):
    coord, number, profile, read, write = ai_reserve
    runtime = coord.battery_runtime
    site = coord.client.battery_site_settings.return_value["data"]
    site.update({"isEmea": True, "cfgControl": {"show": True}})
    started = asyncio.Event()
    release = asyncio.Event()

    async def settings_response(*_args, **_kwargs):
        started.set()
        await release.wait()
        return {"data": {**profile, "cfgControl": {"show": False}}}

    read.side_effect = settings_response
    pending = asyncio.create_task(runtime.async_refresh_battery_settings(force=True))
    try:
        await started.wait()
        await runtime.async_refresh_battery_site_settings(force=True)
    finally:
        release.set()
        assert await pending

    assert coord.battery_cfg_control_show is False
    assert number.available
    await number.async_set_native_value(21)
    write.assert_awaited_once()


@pytest.mark.parametrize(
    "sparse_settings",
    [
        {"batteryBackupPercentage": 20},
        {"batteryBackupPercentage": 20, "rbdControl": {"show": True}},
        {"message": "success"},
    ],
)
async def test_sparse_settings_does_not_clear_explicit_direct_task(
    ai_reserve, sparse_settings
):
    coord, number, profile, read, write = ai_reserve
    read.return_value = {"data": {**profile, "systemTask": True}}
    await coord.client.battery_settings_details()
    read.return_value = {"data": sparse_settings}
    await coord.client.battery_settings_details()

    assert not number.available
    write.assert_not_awaited()

    read.return_value = {"data": {**profile, "systemTask": False}}
    await coord.client.battery_settings_details()
    assert number.available


async def test_newer_idle_profile_retires_busy_task_kept_by_sparse_settings(ai_reserve):
    coord, number, profile, read, write = ai_reserve
    runtime = coord.battery_runtime
    read.return_value = {"data": {**profile, "systemTask": True}}
    assert await runtime.async_refresh_battery_settings(force=True)
    assert not number.available
    read.return_value = {"data": {"batteryBackupPercentage": 20}}
    assert await runtime.async_refresh_battery_settings(force=True)
    read.return_value = {"data": profile}
    assert await runtime.async_refresh_storm_guard_profile(force=True)

    assert number.available
    await number.async_set_native_value(21)
    write.assert_awaited_once()


async def test_delayed_busy_settings_cannot_restore_shared_task_after_idle_profile(
    ai_reserve,
):
    coord, number, profile, read, write = ai_reserve
    runtime = coord.battery_runtime
    started = asyncio.Event()
    release = asyncio.Event()

    async def settings_response(*args, **_kwargs):
        if "/profile/" in args[1]:
            return {"data": profile}
        started.set()
        await release.wait()
        return {"data": {**profile, "systemTask": True}}

    read.side_effect = settings_response
    pending = asyncio.create_task(runtime.async_refresh_battery_settings(force=True))
    try:
        await started.wait()
        assert await runtime.async_refresh_storm_guard_profile(force=True)
    finally:
        release.set()
        assert await pending

    assert coord.battery_system_task is False
    assert number.available
    await number.async_set_native_value(21)
    write.assert_awaited_once()


@pytest.mark.parametrize("newer_task", [{}, {"systemTask": False}])
async def test_direct_settings_orders_explicit_task_independently(
    ai_reserve, newer_task
):
    coord, number, profile, read, write = ai_reserve
    started = asyncio.Event()
    release = asyncio.Event()

    async def settings_response(*_args, **_kwargs):
        if started.is_set():
            return {
                "data": {
                    "batteryBackupPercentage": 20,
                    "userDetails": {"isOwner": True, "isInstaller": False},
                    **newer_task,
                }
            }
        started.set()
        await release.wait()
        return {
            "data": {
                **profile,
                "systemTask": True,
                "userDetails": {"isOwner": False, "isInstaller": False},
            }
        }

    read.side_effect = settings_response
    pending = asyncio.create_task(coord.client.battery_settings_details())
    try:
        await started.wait()
        await coord.client.battery_settings_details()
    finally:
        release.set()
        await pending

    assert number.available is bool(newer_task)
    write.assert_not_awaited()


async def test_locked_ai_reserve_requires_settings_after_shutdown_write(ai_reserve):
    coord, number, profile, read, write = ai_reserve
    runtime = coord.battery_runtime
    started = asyncio.Event()
    release = asyncio.Event()

    async def old_settings(*_args, **_kwargs):
        started.set()
        await release.wait()
        return {"data": {**profile, "veryLowSoc": 10}}

    read.side_effect = old_settings
    pending = asyncio.create_task(runtime.async_refresh_battery_settings(force=True))
    try:
        await started.wait()
        await runtime.async_apply_battery_settings({"veryLowSoc": 15})
    finally:
        release.set()
        await pending

    assert not number.available
    with pytest.raises(ServiceValidationError) as exc_info:
        await number.async_set_native_value(21)
    assert exc_info.value.translation_key == "battery_reserve_unavailable"
    write.assert_awaited_once()


@pytest.mark.parametrize(
    ("empty_settings", "read_accepted"),
    [
        ({"type": "battery-details", "data": {}}, False),
        ({"type": "battery-details", "data": None}, False),
        ({"message": "success"}, False),
        ({"data": {"batteryBackupPercentage": None}}, False),
        ({"data": {"batteryBackupPercentageMax": 101}}, True),
    ],
)
async def test_empty_settings_read_does_not_certify_old_reserve_context(
    ai_reserve, empty_settings, read_accepted
):
    coord, number, profile, read, write = ai_reserve
    runtime = coord.battery_runtime
    read.return_value = empty_settings
    assert await runtime.async_refresh_battery_settings(force=True) is read_accepted
    assert coord.battery_settings_read_failed is not read_accepted
    read.return_value = {"data": profile}
    assert await runtime.async_refresh_storm_guard_profile(force=True)

    assert not number.available
    write.assert_not_awaited()


@pytest.mark.parametrize(
    "age_field",
    [
        "_reserve_capability_read_mono",
        "_reserve_settings_read_mono",
        "_reserve_system_task_read_mono",
    ],
)
async def test_locked_ai_reserve_rejects_expired_write_evidence(
    ai_reserve, monkeypatch, age_field
):
    coord, number, _profile, _read, write = ai_reserve
    monkeypatch.setattr(coord.battery_runtime, age_field, monotonic() - 86400)

    assert not number.available
    with pytest.raises(ServiceValidationError) as exc_info:
        await number.async_set_native_value(21)
    assert exc_info.value.translation_key == "battery_reserve_unavailable"
    write.assert_not_awaited()


@pytest.mark.parametrize("older_profile", [False, True])
async def test_locked_ai_reserve_does_not_clear_newer_busy_evidence(
    ai_reserve, older_profile
):
    coord, number, profile, read, write = ai_reserve
    runtime = coord.battery_runtime
    started = asyncio.Event()
    release = asyncio.Event()

    async def read_task(*_args, **_kwargs):
        if not started.is_set():
            started.set()
            await release.wait()
            return {"data": profile}
        return {"data": {**profile, "systemTask": True}}

    read.side_effect = read_task
    read_older = (
        runtime.async_refresh_storm_guard_profile
        if older_profile
        else runtime.async_refresh_battery_settings
    )
    task = asyncio.create_task(read_older(force=True))
    try:
        await started.wait()
        if older_profile:
            coord.client.battery_site_settings.return_value["data"]["systemTask"] = True
            await runtime.async_refresh_battery_site_settings(force=True)
        else:
            assert await runtime.async_refresh_storm_guard_profile(force=True)
    finally:
        release.set()
        await task

    assert not number.available
    with pytest.raises(ServiceValidationError) as exc_info:
        await number.async_set_native_value(21)
    assert exc_info.value.translation_key == "battery_reserve_unavailable"
    write.assert_not_awaited()


@pytest.mark.parametrize("ai_reserve", [False], indirect=True)
async def test_locked_ai_reserve_rejects_subtype_known_only_to_settings(ai_reserve):
    coord, number, profile, read, write = ai_reserve
    runtime = coord.battery_runtime
    read.return_value = {"data": {**profile, "operationModeSubType": "settings-only"}}
    assert await runtime.async_refresh_battery_settings(force=True)
    read.return_value = {"data": profile}
    assert await runtime.async_refresh_storm_guard_profile(force=True)

    assert not number.available
    with pytest.raises(ServiceValidationError) as exc_info:
        await number.async_set_native_value(21)
    assert exc_info.value.translation_key == "battery_reserve_unavailable"
    write.assert_not_awaited()


@pytest.mark.parametrize("latest_subtype", ["missing", None])
async def test_locked_ai_reserve_uses_subtype_from_latest_profile(
    ai_reserve, latest_subtype
):
    coord, number, profile, read, write = ai_reserve
    current = dict(profile)
    if latest_subtype == "missing":
        del current["operationModeSubType"]
    else:
        current["operationModeSubType"] = latest_subtype
    read.return_value = {"data": current}
    assert await coord.battery_runtime.async_refresh_storm_guard_profile(force=True)

    assert not number.available
    with pytest.raises(ServiceValidationError) as exc_info:
        await number.async_set_native_value(21)
    assert exc_info.value.translation_key == "battery_reserve_unavailable"
    write.assert_not_awaited()


@pytest.mark.parametrize("profile_key", [{}, {"profile": "unknown-mode"}])
async def test_locked_ai_reserve_does_not_associate_subtype_from_unverified_profile(
    ai_reserve,
    profile_key,
):
    coord, number, profile, read, write = ai_reserve
    runtime = coord.battery_runtime
    settings = {**profile, "operationModeSubType": "different-ai-subtype"}
    read.return_value = {"data": settings}
    assert await runtime.async_refresh_battery_settings(force=True)
    assert not number.available

    read.return_value = {
        "data": {
            "operationModeSubType": settings["operationModeSubType"],
            **profile_key,
        }
    }
    assert await runtime.async_refresh_storm_guard_profile(force=True)
    assert not number.available
    with pytest.raises(ServiceValidationError) as exc_info:
        await number.async_set_native_value(21)
    assert exc_info.value.translation_key == "battery_reserve_unavailable"
    write.assert_not_awaited()


async def test_locked_ai_reserve_requires_fresh_configured_profile(
    ai_reserve, monkeypatch
):
    coord, number, _profile, _read, write = ai_reserve
    monkeypatch.setattr(
        coord.battery_runtime,
        "_reserve_profile_configured_read_mono",
        monotonic() - 3600,
    )

    assert not number.available
    with pytest.raises(ServiceValidationError) as exc_info:
        await number.async_set_native_value(21)
    assert exc_info.value.translation_key == "battery_reserve_unavailable"
    write.assert_not_awaited()


async def test_locked_ai_reserve_keeps_newer_settings_write_base(ai_reserve):
    coord, number, profile, read, write = ai_reserve
    runtime = coord.battery_runtime
    started = asyncio.Event()
    release = asyncio.Event()
    current_settings = {
        **profile,
        "systemTask": True,
    }

    async def read_settings(*_args, **_kwargs):
        if not started.is_set():
            started.set()
            await release.wait()
            return {"data": profile}
        return {"data": current_settings}

    read.side_effect = read_settings
    old_read = asyncio.create_task(runtime.async_refresh_battery_settings(force=True))
    try:
        await started.wait()
        assert await runtime.async_refresh_battery_settings(force=True)
    finally:
        release.set()
        await old_read

    assert not old_read.result()
    assert coord.client.battery_settings_reserve_context["systemTask"] is True
    assert not number.available
    with pytest.raises(ServiceValidationError) as exc_info:
        await number.async_set_native_value(21)
    assert exc_info.value.translation_key == "battery_reserve_unavailable"
    write.assert_not_awaited()


@pytest.mark.parametrize(
    "capabilities",
    [
        {"showBatteryBackupPercentage": False},
        {},
        {"showBatteryBackupPercentage": True, "hasEncharge": False},
        {
            "showBatteryBackupPercentage": True,
            "isEmea": True,
            "cfgControl": {"show": False},
        },
    ],
)
async def test_locked_ai_reserve_uses_capability_from_permission_refresh(
    ai_reserve, monkeypatch, capabilities
):
    coord, number, _profile, _read, write = ai_reserve
    monkeypatch.setattr(coord.battery_state, "_battery_user_is_owner", None)
    monkeypatch.setattr(coord.battery_state, "_battery_user_is_installer", None)
    payload = {"userDetails": {"isOwner": True}, **capabilities}
    coord.client.battery_site_settings.return_value = {"data": payload}
    assert number.available

    with pytest.raises(ServiceValidationError) as exc_info:
        await number.async_set_native_value(21)

    assert coord.battery_write_access_confirmed
    assert exc_info.value.translation_key == "battery_reserve_unavailable"
    assert not number.available
    write.assert_not_awaited()


@pytest.mark.parametrize("permission_lookup", [False, True])
async def test_malformed_site_settings_withdraws_locked_ai_capability(
    ai_reserve, monkeypatch, permission_lookup
):
    coord, number, _profile, _read, write = ai_reserve
    runtime = coord.battery_runtime
    coord.client.battery_site_settings.return_value = None
    if permission_lookup:
        monkeypatch.setattr(coord.battery_state, "_battery_user_is_owner", None)
        monkeypatch.setattr(coord.battery_state, "_battery_user_is_installer", None)
        with pytest.raises(ServiceValidationError) as exc_info:
            await number.async_set_native_value(21)
        assert exc_info.value.translation_key == "battery_write_access_unconfirmed"
    else:
        await runtime.async_refresh_battery_site_settings(force=True)
    assert not number.available
    write.assert_not_awaited()


async def test_locked_ai_reserve_uses_new_permission_capability_after_site_denial(
    ai_reserve, monkeypatch
):
    coord, number, _profile, _read, _write = ai_reserve
    runtime = coord.battery_runtime
    monkeypatch.setattr(coord.battery_state, "_battery_user_is_owner", None)
    monkeypatch.setattr(coord.battery_state, "_battery_user_is_installer", None)
    fetch = coord.client.battery_site_settings
    fetch.return_value = {"data": {"showBatteryBackupPercentage": False}}
    await runtime.async_refresh_battery_site_settings(force=True)
    assert not number.available

    fetch.return_value = {
        "data": {"showBatteryBackupPercentage": True, "userDetails": {"isOwner": True}}
    }
    await runtime.async_ensure_battery_write_access_confirmed()

    assert number.available


@pytest.mark.parametrize(
    "extra",
    [{}, {"showBatteryBackupPercentage": None}, {"showBatteryBackupPercentage": 2}],
)
async def test_role_only_lookup_preserves_normal_reserve_visibility_denial(
    ai_reserve, monkeypatch, extra
):
    coord, number, profile, read, _write = ai_reserve
    runtime = coord.battery_runtime
    read.return_value = {
        "data": {
            **profile,
            "profile": "self-consumption",
            "rbdControl": {"locked": False},
        }
    }
    assert await runtime.async_refresh_storm_guard_profile(force=True)
    fetch = coord.client.battery_site_settings
    fetch.return_value = {"data": {"showBatteryBackupPercentage": False}}
    await runtime.async_refresh_battery_site_settings(force=True)
    monkeypatch.setattr(coord.battery_state, "_battery_user_is_owner", None)
    monkeypatch.setattr(coord.battery_state, "_battery_user_is_installer", None)

    fetch.return_value = {"data": {"userDetails": {"isOwner": True}, **extra}}
    await runtime.async_ensure_battery_write_access_confirmed()

    assert coord.battery_show_battery_backup_percentage is False
    assert not number.available


@pytest.mark.parametrize("site_capability", [True, False])
async def test_ev_battery_settings_cannot_replace_site_reserve_capability(
    ai_reserve, monkeypatch, site_capability
):
    coord, number, profile, read, _write = ai_reserve
    runtime = coord.battery_runtime
    coord.client.battery_site_settings.return_value["data"][
        "showBatteryBackupPercentage"
    ] = site_capability
    await runtime.async_refresh_battery_site_settings(force=True)
    read.return_value = {
        "data": {
            **profile,
            "showBatteryBackupPercentage": not site_capability,
            "devices": {
                "iqEvse": {
                    "useBatteryForEVSE": True,
                    "batteryLimit": 25,
                    "minBatteryLimit": 10,
                }
            },
        }
    }
    monkeypatch.setattr(
        coord.client,
        "set_ev_battery_preference",
        AsyncMock(
            return_value={
                "type": "iqevse-battery-preference",
                "data": {"message": "success"},
            }
        ),
    )

    _set_manual_profile_for_ev_preflight(runtime, profile)
    with pytest.raises(ServiceValidationError):
        await runtime.ev_preferences.async_update(enabled=True)
    assert runtime.ai_optimisation_blocks_writes
    coord.client.set_ev_battery_preference.assert_not_awaited()

    read.return_value = {"data": profile}
    assert await runtime.async_refresh_storm_guard_profile(force=True)
    assert number.available is site_capability


@pytest.mark.parametrize("permission_first", [False, True])
async def test_locked_ai_reserve_ignores_older_site_settings_response(
    ai_reserve, monkeypatch, permission_first
):
    coord, number, _profile, _read, write = ai_reserve
    monkeypatch.setattr(coord.battery_state, "_battery_user_is_owner", None)
    monkeypatch.setattr(coord.battery_state, "_battery_user_is_installer", None)
    fetch = coord.client.battery_site_settings
    started = asyncio.Event()
    release = asyncio.Event()

    async def read_site_settings():
        if not started.is_set():
            started.set()
            await release.wait()
            return {
                "data": {
                    "userDetails": {"isOwner": True},
                    "showBatteryBackupPercentage": True,
                }
            }
        return {
            "data": {"userDetails": {"isOwner": True}, "showBatteryBackupPercentage": 2}
        }

    fetch.side_effect = read_site_settings

    async def reserve_write_rejected():
        with pytest.raises(ServiceValidationError) as exc_info:
            await number.async_set_native_value(21)
        assert exc_info.value.translation_key == "battery_reserve_unavailable"

    async def poll_site_settings():
        await coord.battery_runtime.async_refresh_battery_site_settings(force=True)

    first, second = (
        (reserve_write_rejected, poll_site_settings)
        if permission_first
        else (poll_site_settings, reserve_write_rejected)
    )
    old_read = asyncio.create_task(first())
    try:
        await started.wait()
        await second()
    finally:
        release.set()
        await old_read

    assert not number.available
    write.assert_not_awaited()


async def test_locked_ai_reserve_availability_is_published_with_settings_context(
    ai_reserve,
):
    coord, number, profile, read, _write = ai_reserve
    runtime = coord.battery_runtime
    original = coord._build_integration_snapshot(coord.data)  # noqa: SLF001
    read.return_value = {"data": {**profile, "profile": "self-consumption"}}
    assert await runtime.async_refresh_battery_settings(force=True)
    changed = coord._build_integration_snapshot(coord.data)  # noqa: SLF001

    assert not number.available
    assert changed.features == original.features
    assert changed != original


async def test_locked_ai_reserve_allows_omitted_settings_fields(ai_reserve):
    coord, number, profile, read, write = ai_reserve
    runtime = coord.battery_runtime
    read.return_value = {"data": {"batteryBackupPercentage": 20}}
    assert await runtime.async_refresh_battery_settings(force=True)
    read.return_value = {"data": profile}
    assert await runtime.async_refresh_storm_guard_profile(force=True)

    assert number.available
    await number.async_set_native_value(21)
    write.assert_awaited_once()
    assert write.await_args.kwargs["json"] == {"batteryBackupPercentage": 21}


@pytest.mark.parametrize("direct_read", [False, True])
@pytest.mark.parametrize("control", [None, {"locked": False}])
async def test_locked_ai_reserve_rejects_conflicting_settings_lock(
    ai_reserve, direct_read, control
):
    coord, number, profile, read, write = ai_reserve
    runtime = coord.battery_runtime
    read.return_value = {"data": {**profile, "rbdControl": control}}
    if direct_read:
        await coord.client.battery_settings_details()
    else:
        assert await runtime.async_refresh_battery_settings(force=True)
    read.return_value = {"data": profile}
    assert await runtime.async_refresh_storm_guard_profile(force=True)

    assert coord.battery_rbd_control["locked"] is True
    assert not number.available
    write.assert_not_awaited()


@pytest.mark.parametrize("old_control_present", [False, True])
async def test_delayed_unlocked_settings_cannot_hide_newer_direct_lock(
    ai_reserve, old_control_present
):
    coord, number, profile, read, write = ai_reserve
    runtime = coord.battery_runtime
    started = asyncio.Event()
    release = asyncio.Event()

    async def settings_response(*_args, **_kwargs):
        if started.is_set():
            return {
                "data": {
                    **profile,
                    "rbdControl": {**profile["rbdControl"], "enabled": True},
                }
            }
        started.set()
        await release.wait()
        return {
            "data": {
                **profile,
                "rbdControl": (
                    {**profile["rbdControl"], "locked": False}
                    if old_control_present
                    else None
                ),
            }
        }

    read.side_effect = settings_response
    pending = asyncio.create_task(runtime.async_refresh_battery_settings(force=True))
    try:
        await started.wait()
        await coord.client.battery_settings_details()
    finally:
        release.set()
        assert await pending

    assert coord.battery_rbd_control["locked"] is True
    assert coord.battery_rbd_control["enabled"] is (
        False if old_control_present else None
    )
    assert coord.battery_restrict_battery_discharge_schedule_enabled is False
    assert not coord.restrict_battery_discharge_schedule_available
    with pytest.raises(ServiceValidationError) as exc_info:
        await coord.async_set_restrict_battery_discharge_schedule_enabled(True)
    assert exc_info.value.translation_key == "schedule_unavailable"
    write.assert_not_awaited()
    assert number.available
    await number.async_set_native_value(21)
    write.assert_awaited_once()


async def test_settings_lock_prevents_legacy_write_until_both_sources_unlock(
    ai_reserve,
):
    coord, number, profile, read, write = ai_reserve
    runtime = coord.battery_runtime
    read.return_value = {"data": {**profile, "rbdControl": {"locked": False}}}
    assert await runtime.async_refresh_storm_guard_profile(force=True)

    assert not number.available
    with pytest.raises(ServiceValidationError) as exc_info:
        await number.async_set_native_value(21)
    assert exc_info.value.translation_key == "battery_reserve_unavailable"
    write.assert_not_awaited()

    assert await runtime.async_refresh_battery_settings(force=True)
    assert number.available
    await number.async_set_native_value(21)
    write.assert_awaited_once()


async def test_locked_ai_reserve_requires_configured_subtype(ai_reserve):
    coord, number, profile, read, write = ai_reserve
    runtime = coord.battery_runtime
    without_subtype = dict(profile)
    del without_subtype["operationModeSubType"]
    read.return_value = {"data": without_subtype}
    assert await runtime.async_refresh_battery_settings(force=True)
    assert await runtime.async_refresh_storm_guard_profile(force=True)

    assert not number.available
    write.assert_not_awaited()


@pytest.mark.parametrize("direct", [False, True])
async def test_locked_ai_reserve_drops_bounds_from_previous_settings_profile(
    ai_reserve, direct, monkeypatch
):
    coord, number, profile, read, write = ai_reserve
    runtime = coord.battery_runtime
    read.return_value = {
        "data": {
            **profile,
            "profile": "self-consumption",
            "batteryBackupPercentageMax": 20,
        }
    }
    assert await runtime.async_refresh_battery_settings(force=True)
    read.return_value = {
        "data": {"profile": profile["profile"], "batteryBackupPercentage": 20}
    }
    if direct:
        await coord.client.battery_settings_details()
    else:
        assert await runtime.async_refresh_battery_settings(force=True)
    read.return_value = {"data": profile}
    assert await runtime.async_refresh_storm_guard_profile(force=True)
    if direct:
        monkeypatch.setattr(
            coord.battery_state, "_battery_live_profile", "self-consumption"
        )

    assert number.available
    assert number.native_max_value == 100
    await number.async_set_native_value(21)
    write.assert_awaited_once()
    assert write.await_args.kwargs["json"] == {"batteryBackupPercentage": 21}


async def test_direct_settings_can_change_reserve_range_for_same_profile(ai_reserve):
    coord, number, profile, read, write = ai_reserve
    runtime = coord.battery_runtime
    read.return_value = {"data": {**profile, "batteryBackupPercentageMax": 20}}
    assert await runtime.async_refresh_battery_settings(force=True)
    assert number.native_max_value == 20

    read.return_value = {"data": {**profile, "batteryBackupPercentageMax": 80}}
    await coord.client.battery_settings_details()
    assert number.native_max_value == 80
    await number.async_set_native_value(21)
    write.assert_awaited_once()
    assert write.await_args.kwargs["json"] == {"batteryBackupPercentage": 21}


@pytest.mark.parametrize("direct", [False, True])
async def test_newer_profileless_limit_applies_during_locked_ai(ai_reserve, direct):
    coord, number, profile, read, write = ai_reserve
    runtime = coord.battery_runtime
    read.return_value = {"data": {**profile, "batteryBackupPercentageMax": 80}}
    assert await runtime.async_refresh_battery_settings(force=True)
    assert number.native_max_value == 80

    read.return_value = {
        "data": {
            "rbdControl": profile["rbdControl"],
            "batteryBackupPercentage": 20,
            "batteryBackupPercentageMax": 20,
        }
    }
    if direct:
        await coord.client.battery_settings_details()
    else:
        assert await runtime.async_refresh_battery_settings(force=True)

    assert number.native_max_value == 20
    with pytest.raises(ServiceValidationError) as exc_info:
        await number.async_set_native_value(21)
    assert exc_info.value.translation_key == "battery_reserve_unavailable"
    write.assert_not_awaited()


@pytest.mark.parametrize(
    "old_settings", [{"profile": "self-consumption"}, {"operationModeSubType": "old"}]
)
async def test_fresh_sparse_settings_allows_newer_authoritative_ai_context(
    ai_reserve, old_settings
):
    coord, number, profile, read, write = ai_reserve
    runtime = coord.battery_runtime
    read.return_value = {"data": {**profile, **old_settings}}
    assert await runtime.async_refresh_battery_settings(force=True)
    read.return_value = {"data": profile}
    assert await runtime.async_refresh_storm_guard_profile(force=True)
    assert not number.available

    read.return_value = {
        "data": {"rbdControl": profile["rbdControl"], "batteryBackupPercentage": 20}
    }
    assert await runtime.async_refresh_battery_settings(force=True)
    assert number.available
    await number.async_set_native_value(21)
    write.assert_awaited_once()


@pytest.mark.parametrize("direct", [False, True])
@pytest.mark.parametrize("recent_denial", [False, True])
async def test_only_applicable_settings_ctls_can_deny_regional_reserve(
    ai_reserve, direct, recent_denial
):
    coord, number, profile, read, write = ai_reserve
    runtime = coord.battery_runtime
    coord.client.battery_site_settings.return_value["data"]["isEmea"] = True
    await runtime.async_refresh_battery_site_settings(force=True)
    read.return_value = {
        "data": {
            **profile,
            "profile": "self-consumption",
            "cfgControl": {"show": False},
        }
    }
    assert await runtime.async_refresh_battery_settings(force=True)
    read.return_value = {"data": {**profile, "cfgControl": {"show": True}}}
    assert await runtime.async_refresh_storm_guard_profile(force=True)

    fresh_settings = {
        "rbdControl": profile["rbdControl"],
        "batteryBackupPercentage": 20,
    }
    if recent_denial:
        fresh_settings["cfgControl"] = {"show": False}
    read.return_value = {"data": fresh_settings}
    if direct:
        await coord.client.battery_settings_details()
    else:
        assert await runtime.async_refresh_battery_settings(force=True)

    assert number.available is not recent_denial
    write.assert_not_awaited()


@pytest.mark.parametrize("stale_mode", ["self-consumption", "unknown-mode", None])
async def test_delayed_settings_for_other_profile_cannot_restore_old_reserve_limits(
    ai_reserve, stale_mode
):
    coord, number, profile, read, write = ai_reserve
    read.return_value = {"data": {**profile, "batteryBackupPercentageMax": 20}}
    await coord.client.battery_settings_details()
    started = asyncio.Event()
    release = asyncio.Event()

    async def settings_response(*_args, **_kwargs):
        if started.is_set():
            return {"data": profile}
        started.set()
        await release.wait()
        return {
            "data": {
                **profile,
                "profile": stale_mode,
                "batteryBackupPercentageMax": 100,
            }
        }

    read.side_effect = settings_response
    pending = asyncio.create_task(coord.client.battery_settings_details())
    try:
        await started.wait()
        await coord.client.battery_settings_details()
    finally:
        release.set()
        await pending

    with pytest.raises(ServiceValidationError) as exc_info:
        await number.async_set_native_value(21)
    assert exc_info.value.translation_key == "battery_reserve_unavailable"
    write.assert_not_awaited()


async def test_profileless_settings_bounds_survive_to_the_next_profile(ai_reserve):
    coord, number, profile, read, write = ai_reserve
    runtime = coord.battery_runtime
    read.return_value = {"data": {"profile": "self-consumption"}}
    await coord.client.battery_settings_details()
    read.return_value = {"data": {"batteryBackupPercentageMax": 20}}
    await coord.client.battery_settings_details()
    read.return_value = {"data": profile}
    assert await runtime.async_refresh_battery_settings(force=True)
    assert await runtime.async_refresh_storm_guard_profile(force=True)

    assert number.native_max_value == 20
    with pytest.raises(ServiceValidationError) as exc_info:
        await number.async_set_native_value(21)
    assert exc_info.value.translation_key == "battery_reserve_unavailable"
    write.assert_not_awaited()


async def test_profile_reserve_bounds_update_entity_range_and_snapshot(ai_reserve):
    coord, number, profile, read, write = ai_reserve
    runtime = coord.battery_runtime
    before = coord._build_integration_snapshot(coord.data)  # noqa: SLF001
    read.return_value = {"data": {**profile, "batteryBackupPercentageMax": 25}}
    assert await runtime.async_refresh_storm_guard_profile(force=True)

    assert number.available
    assert number.native_max_value == 25
    after = coord._build_integration_snapshot(coord.data)  # noqa: SLF001
    assert after != before

    read.return_value = {"data": {"batteryBackupPercentageMin": 30}}
    assert await runtime.async_refresh_storm_guard_profile(force=True)
    assert not number.available
    write.assert_not_awaited()


async def test_late_settings_profile_keeps_newer_explicit_lock_and_site_limit(
    ai_reserve,
):
    coord, number, profile, read, write = ai_reserve
    read.return_value = {"data": {"profile": "self-consumption"}}
    await coord.client.battery_settings_details()
    started = asyncio.Event()
    site_started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def settings_response(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            started.set()
            await release.wait()
            return {"data": profile}
        if calls == 2:
            site_started.set()
            await release.wait()
            return {"data": {"batteryBackupPercentageMax": 100}}
        return {
            "data": {
                "rbdControl": {"locked": False},
                "batteryBackupPercentageMax": 20,
            }
        }

    read.side_effect = settings_response
    pending = asyncio.create_task(coord.client.battery_settings_details())
    try:
        await started.wait()
        site_pending = asyncio.create_task(coord.client.battery_settings_details())
        try:
            await site_started.wait()
            await coord.client.battery_settings_details()
        finally:
            release.set()
            await site_pending
    finally:
        release.set()
        await pending
    assert not number.available
    assert coord.client.battery_settings_site_reserve_bounds == {
        "batteryBackupPercentageMax": 20
    }
    write.assert_not_awaited()


async def test_locked_ai_reserve_compatibility_attempts_send_only_reserve(ai_reserve):
    coord, number, profile, read, write = ai_reserve
    runtime = coord.battery_runtime
    coord._battery_supports_mqtt = True  # noqa: SLF001
    coord.client.set_battery_reserve_confirmed = AsyncMock()
    settings = {
        **profile,
        "veryLowSoc": 10,
        "evseStormEnabled": False,
        "dtgControl": {"enabled": True},
        "chargeFromGridScheduleEnabled": False,
        "chargeBeginTime": 120,
        "chargeEndTime": 240,
        "acceptedItcDisclaimer": False,
    }
    read.return_value = {"data": settings}
    assert await runtime.async_refresh_battery_settings(force=True)
    coord.client._cache_battery_config_write_attempt(  # noqa: SLF001
        "battery_settings",
        "battery_settings_stateful_primary_source",
        supports_mqtt=None,
    )
    url = URL("https://example.com")
    forbidden = aiohttp.ClientResponseError(
        aiohttp.RequestInfo(url, "PUT", {}, url), (), status=403
    )
    write.side_effect = [forbidden, {"message": "success"}]

    await number.async_set_native_value(21)

    assert coord.battery_supports_mqtt is True
    coord.client.set_battery_reserve_confirmed.assert_not_awaited()
    assert write.await_count == 2
    for attempt in write.await_args_list:
        assert attempt.args[0] == "PUT"
        assert attempt.args[1].endswith(f"/batterySettings/{coord.site_id}")
        assert attempt.kwargs["json"] == {"batteryBackupPercentage": 21}


@pytest.mark.parametrize(
    "feedback",
    [{}, {"operationModeSubType": None}, {"operationModeSubType": "unrelated"}],
)
async def test_locked_ai_reserve_confirmation_keeps_subtype_from_dispatch(
    ai_reserve, feedback
):
    coord, number, profile, read, write = ai_reserve
    runtime = coord.battery_runtime

    async def change_subtype_before_ack(*_args, **_kwargs):
        read.return_value = {
            "data": {**profile, "operationModeSubType": "other-subtype"}
        }
        assert await runtime.async_refresh_storm_guard_profile(force=True)
        return {"message": "success"}

    write.side_effect = change_subtype_before_ack
    await number.async_set_native_value(21)

    readback = {**profile, "batteryBackupPercentage": 21}
    del readback["operationModeSubType"]
    read.return_value = {"data": {**readback, **feedback}}
    assert await runtime.async_refresh_storm_guard_profile(force=True)
    assert coord.battery_profile_pending
    assert number.native_value == 20

    read.return_value = {"data": {**profile, "batteryBackupPercentage": 21}}
    assert await runtime.async_refresh_storm_guard_profile(force=True)
    assert not coord.battery_profile_pending
    assert number.native_value == 21


@pytest.mark.parametrize("after_reauth", [False, True])
@pytest.mark.parametrize(
    "change",
    [
        "task",
        "role",
        "lock",
        "mode",
        "unlock",
        "bounds",
        "profile-max",
        "profile-min",
        "profile-partial-max",
        "profile-partial-min",
        "direct-lock",
        "direct-mode",
        "direct-role",
        "direct-regional-cfg",
        "direct-regional-rbd",
        "direct-max",
        "direct-min",
        "direct-floor",
        "subtype",
    ],
)
async def test_locked_ai_reserve_rechecks_before_http_dispatch(
    ai_reserve, monkeypatch, after_reauth, change
):
    coord, number, profile, read, _write = ai_reserve
    client = coord.client
    handler = type(client)._json.__get__(client)  # noqa: SLF001
    monkeypatch.setattr(client, "_json", handler)
    if change in {"lock", "direct-lock", "mode", "direct-mode"}:
        unlocked = {**profile, "rbdControl": {**profile["rbdControl"], "locked": False}}
        if change in {"mode", "direct-mode"}:
            unlocked["profile"] = "self-consumption"
            del unlocked["operationModeSubType"]
        read.return_value = {"data": unlocked}
        assert await coord.battery_runtime.async_refresh_battery_settings(force=True)
        assert await coord.battery_runtime.async_refresh_storm_guard_profile(force=True)
    elif change == "subtype":
        read.return_value = {"data": {"batteryBackupPercentage": 20}}
        assert await coord.battery_runtime.async_refresh_battery_settings(force=True)
        read.return_value = {"data": profile}
        assert await coord.battery_runtime.async_refresh_storm_guard_profile(force=True)
    elif change in {"direct-regional-cfg", "direct-regional-rbd"}:
        site = client.battery_site_settings.return_value["data"]
        site["isEmea"] = True
        if change == "direct-regional-cfg":
            site["cfgControl"] = {"show": True}
        await coord.battery_runtime.async_refresh_battery_site_settings(force=True)

    response = AsyncMock()
    response.__aenter__.return_value = SimpleNamespace(status=401, headers={})
    send = Mock(return_value=response)

    @asynccontextmanager
    async def request_session(**_kwargs):
        yield SimpleNamespace(request=send)

    async def change_write_state(*_args, **_kwargs):
        if change == "bounds":
            read.return_value = {"data": {**profile, "batteryBackupPercentageMax": 20}}
            assert await coord.battery_runtime.async_refresh_battery_settings(
                force=True
            )
            assert number.native_max_value == 20
        elif change.startswith("profile-"):
            bound = (
                {"batteryBackupPercentageMax": 20}
                if change.endswith("max")
                else {"batteryBackupPercentageMin": 22}
            )
            context = {} if "-partial-" in change else profile
            read.return_value = {"data": {**context, **bound}}
            assert await coord.battery_runtime.async_refresh_storm_guard_profile(
                force=True
            )
        elif change in {"direct-lock", "direct-mode"}:
            read.return_value = {"data": profile}
            await client.battery_settings_details()
        elif change == "direct-role":
            read.return_value = {
                "data": {
                    **profile,
                    "userDetails": {"isOwner": False, "isInstaller": False},
                }
            }
            await client.battery_settings_details()
            assert coord.battery_write_access_confirmed
        elif change == "direct-regional-cfg":
            read.return_value = {"data": {**profile, "cfgControl": {"show": False}}}
            await client.battery_settings_details()
        elif change == "direct-regional-rbd":
            read.return_value = {
                "data": {
                    **profile,
                    "rbdControl": {**profile["rbdControl"], "show": False},
                }
            }
            await client.battery_settings_details()
        elif change.startswith("direct-"):
            bounds = {
                "direct-max": {"batteryBackupPercentageMax": 20},
                "direct-min": {"batteryBackupPercentageMin": 22},
                "direct-floor": {"veryLowSocMin": 22},
            }
            read.return_value = {"data": {**profile, **bounds[change]}}
            await client.battery_settings_details()
            read.return_value = {
                "data": {
                    "batteryBackupPercentage": 20,
                    **dict.fromkeys(bounds[change]),
                }
            }
            await client.battery_settings_details()
            assert not number.native_min_value <= 21 <= number.native_max_value
        elif change != "role":
            update = {"systemTask": change == "task"}
            if change == "subtype":
                update = {"operationModeSubType": "other-subtype"}
            elif change == "unlock":
                update = {"rbdControl": {**profile["rbdControl"], "locked": False}}
            read.return_value = {"data": {**profile, **update}}
            assert await coord.battery_runtime.async_refresh_storm_guard_profile(
                force=True
            )
        else:
            # The owner role was confirmed and the installer role was unknown.
            client.battery_site_settings.return_value["data"]["userDetails"] = {
                "isOwner": False
            }
            await coord.battery_runtime.async_refresh_battery_site_settings(force=True)
        return True

    if change == "role":
        monkeypatch.setattr(coord.battery_state, "_battery_user_is_installer", None)
    monkeypatch.setattr(client, "_request_session", request_session)
    monkeypatch.setattr(
        client,
        "_acquire_xsrf_token",
        AsyncMock(side_effect=None if after_reauth else change_write_state),
    )
    monkeypatch.setattr(client, "_reauth_cb", AsyncMock(side_effect=change_write_state))

    with pytest.raises(ServiceValidationError) as exc_info:
        await number.async_set_native_value(21)

    assert exc_info.value.translation_key == "battery_reserve_unavailable"
    assert send.call_count == int(after_reauth)
    assert not coord.battery_profile_pending


@pytest.mark.parametrize(
    ("changes", "error"),
    [
        ({"showBatteryBackupPercentage": None}, "battery_reserve_unavailable"),
        ({"showBatteryBackupPercentage": False}, "battery_reserve_unavailable"),
        ({"showBatteryBackupPercentage": 2}, "battery_reserve_unavailable"),
        (
            {"userDetails": {"isOwner": False, "isInstaller": False}},
            "battery_profile_update_not_permitted",
        ),
        ({"systemTask": True}, "battery_reserve_unavailable"),
        (
            {"isEmea": True, "cfgControl": {"show": False}},
            "battery_reserve_unavailable",
        ),
    ],
)
async def test_locked_ai_reserve_preserves_write_guards(ai_reserve, changes, error):
    coord, number, _profile, _read, write = ai_reserve
    site_settings = coord.client.battery_site_settings.return_value["data"]
    site_settings.update(changes)
    await coord.battery_runtime.async_refresh_battery_site_settings(force=True)

    assert not number.available
    with pytest.raises(ServiceValidationError) as exc_info:
        await number.async_set_native_value(21)
    assert exc_info.value.translation_key == error
    write.assert_not_awaited()


async def test_ai_reserve_write_failure_does_not_create_pending_intent(ai_reserve):
    coord, number, _profile, _read, write = ai_reserve
    write.side_effect = TimeoutError

    with pytest.raises(TimeoutError):
        await number.async_set_native_value(21)

    assert number.native_value == 20
    assert number.extra_state_attributes["control_update_status"] == "failed"
    assert number.extra_state_attributes["requested_reserve_percentage"] is None
    assert not coord.battery_profile_pending
    write.assert_awaited_once()
