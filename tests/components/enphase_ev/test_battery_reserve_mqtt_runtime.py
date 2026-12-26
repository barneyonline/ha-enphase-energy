"""Runtime integration for MQTT-confirmed battery reserve writes (#1025).

These assert how ``async_apply_battery_reserve_only`` consumes the
``set_battery_reserve_confirmed`` result into the pending lifecycle:

- ``status: 1`` clears Pending immediately without adopting the requested
  value; the displayed reserve keeps following Enphase polling.
- a reported failure surfaces the recovery Repair now.
- Unavailable stream responses keep the existing readback poll path.
- non-MQTT sites keep the merged ``/batterySettings`` write unchanged.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.exceptions import ServiceValidationError

from custom_components.enphase_ev.api import EnphaseEVClient
from custom_components.enphase_ev import battery_runtime as battery_runtime_module
from custom_components.enphase_ev.api_client.common import BatteryReserveWriteOutcome
from custom_components.enphase_ev.const import ISSUE_BATTERY_PROFILE_PENDING
from custom_components.enphase_ev.number import BatteryReserveNumber
from custom_components.enphase_ev.sensor import EnphaseSystemProfileStatusSensor

from .api_test_helpers import FakeResponse, FakeSession, login_wall_response


def _prime_reserve_writer(coord) -> None:
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    coord._battery_backup_percentage = 20  # noqa: SLF001
    coord._battery_user_is_owner = True  # noqa: SLF001
    coord._battery_user_is_installer = False  # noqa: SLF001
    coord._battery_profile_last_write_mono = time.monotonic() - 10  # noqa: SLF001
    coord._battery_settings_last_write_mono = time.monotonic() - 10  # noqa: SLF001
    coord.async_request_refresh = AsyncMock()
    coord.kick_fast = MagicMock()
    coord.client.set_battery_settings_compat = AsyncMock(return_value={})


@pytest.mark.asyncio
async def test_reserve_mqtt_success_confirms_without_readback(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    _prime_reserve_writer(coord)
    coord._battery_supports_mqtt = True  # noqa: SLF001
    coord.client.set_battery_reserve_confirmed = AsyncMock(
        return_value=BatteryReserveWriteOutcome.ACKNOWLEDGED
    )

    await coord.battery_runtime.async_apply_battery_reserve_only(
        profile="self-consumption",
        reserve=30,
    )

    kwargs = coord.client.set_battery_reserve_confirmed.await_args.kwargs
    assert kwargs["profile"] == "self-consumption"
    assert kwargs["battery_backup_percentage"] == 30
    coord.client.set_battery_settings_compat.assert_not_awaited()
    assert coord._battery_pending_profile is None  # noqa: SLF001
    assert coord._battery_backup_percentage == 20  # noqa: SLF001
    assert coord.battery_runtime.pending_reserve_mqtt_outcome is None


@pytest.mark.asyncio
async def test_reserve_mqtt_failure_surfaces_repair_and_keeps_pending(
    coordinator_factory,
    mock_issue_registry,
) -> None:
    coord = coordinator_factory()
    _prime_reserve_writer(coord)
    coord._battery_supports_mqtt = True  # noqa: SLF001
    coord.client.set_battery_reserve_confirmed = AsyncMock(
        return_value=BatteryReserveWriteOutcome.REJECTED
    )

    await coord.battery_runtime.async_apply_battery_reserve_only(
        profile="self-consumption",
        reserve=30,
    )

    coord.client.set_battery_settings_compat.assert_not_awaited()
    assert (
        coord.battery_runtime.pending_reserve_mqtt_outcome
        is BatteryReserveWriteOutcome.REJECTED
    )
    assert coord._battery_pending_profile == "self-consumption"  # noqa: SLF001
    issue = next(
        payload
        for _, issue_id, payload in mock_issue_registry.created
        if issue_id.startswith(ISSUE_BATTERY_PROFILE_PENDING)
    )
    assert issue["is_fixable"] is True
    assert issue["data"]["reserve_rejected"] is True
    assert (
        issue["data"]["requested_at"] == coord.battery_pending_requested_at.isoformat()
    )
    assert coord.battery_selected_backup_percentage == 20
    coord.client.storm_guard_profile = AsyncMock(
        return_value={
            "data": {"profile": "self-consumption", "isBatteryChangePending": True}
        }
    )
    await coord.battery_runtime.async_refresh_storm_guard_profile(force=True)
    coord.client.storm_guard_profile.return_value["data"][
        "isBatteryChangePending"
    ] = False
    await coord.battery_runtime.async_refresh_storm_guard_profile(force=True)
    assert coord.battery_profile_pending
    assert (
        coord.battery_runtime.pending_reserve_mqtt_outcome
        is BatteryReserveWriteOutcome.REJECTED
    )


@pytest.mark.asyncio
async def test_reserve_mqtt_unconfirmed_keeps_readback_poll(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    _prime_reserve_writer(coord)
    coord._battery_supports_mqtt = True  # noqa: SLF001
    coord.client.set_battery_reserve_confirmed = AsyncMock(
        return_value=BatteryReserveWriteOutcome.NEEDS_READBACK
    )

    await coord.battery_runtime.async_apply_battery_reserve_only(
        profile="self-consumption",
        reserve=30,
    )

    coord.client.set_battery_settings_compat.assert_not_awaited()
    assert coord._battery_pending_profile == "self-consumption"  # noqa: SLF001
    assert (
        coord._battery_pending_authoritative_confirmation_required is True
    )  # noqa: SLF001
    assert (
        coord.battery_runtime.pending_reserve_mqtt_outcome
        is BatteryReserveWriteOutcome.NEEDS_READBACK
    )
    assert coord.battery_selected_backup_percentage == 20


@pytest.mark.asyncio
async def test_reserve_without_mqtt_uses_battery_settings_compat(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    _prime_reserve_writer(coord)
    coord._battery_supports_mqtt = False  # noqa: SLF001
    coord.client.set_battery_reserve_confirmed = AsyncMock()

    await coord.battery_runtime.async_apply_battery_reserve_only(
        profile="self-consumption",
        reserve=30,
    )

    coord.client.set_battery_reserve_confirmed.assert_not_awaited()
    coord.client.set_battery_settings_compat.assert_awaited_once()
    assert coord._battery_pending_profile == "self-consumption"  # noqa: SLF001
    assert (
        coord._battery_pending_authoritative_confirmation_required is True
    )  # noqa: SLF001


def _prime_tracked_reserve_writer(coord) -> None:
    coord.last_update_success = True
    coord._battery_profile = "cost_savings"  # noqa: SLF001
    coord._battery_backup_percentage = 20  # noqa: SLF001
    coord._battery_show_battery_backup_percentage = True  # noqa: SLF001
    coord._battery_show_savings_mode = True  # noqa: SLF001
    coord._battery_user_is_owner = True  # noqa: SLF001
    coord._battery_supports_mqtt = True  # noqa: SLF001
    coord.async_request_refresh = AsyncMock()
    coord.kick_fast = MagicMock()


@pytest.mark.asyncio
async def test_set_battery_reserve_mqtt_success_confirms_tracked_control(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    _prime_tracked_reserve_writer(coord)

    async def acknowledge(**_kwargs):
        coord.battery_runtime.sync_backend_battery_profile_pending(True)
        return BatteryReserveWriteOutcome.ACKNOWLEDGED

    coord.client.set_battery_reserve_confirmed = AsyncMock(side_effect=acknowledge)

    entered_refresh = asyncio.Event()
    release_refresh = asyncio.Event()

    async def refresh():
        entered_refresh.set()
        await release_refresh.wait()

    coord.async_request_refresh.side_effect = refresh
    number = BatteryReserveNumber(coord)
    command = asyncio.create_task(number.async_set_native_value(25))
    try:
        await asyncio.wait_for(entered_refresh.wait(), timeout=5)
        assert (
            number.extra_state_attributes["control_update_status"]
            == "enphase_reported_success"
        )
        assert number.extra_state_attributes["backend_pending"] is True
        assert number.extra_state_attributes["pending"] is False
        published = []
        unsubscribe = coord.async_add_listener(
            lambda: published.append(number.extra_state_attributes["pending"])
        )
        try:
            coord.battery_runtime.sync_backend_battery_profile_pending(True)
            assert published == [True]
            assert number.extra_state_attributes["backend_pending"] is True
            assert number.extra_state_attributes["pending"] is True
        finally:
            unsubscribe()
        assert number.native_value == 20
        profile_sensor = EnphaseSystemProfileStatusSensor(coord)
        assert (
            profile_sensor.extra_state_attributes["selected_reserve_percentage"] == 20
        )
        coord.control_updates.cancel_group("battery_profile")
        assert number.extra_state_attributes["control_update_status"] == "cancelled"
    finally:
        release_refresh.set()
        await command


@pytest.mark.asyncio
async def test_set_battery_reserve_mqtt_failure_fails_tracked_control(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    _prime_tracked_reserve_writer(coord)
    coord.client.set_battery_reserve_confirmed = AsyncMock(
        return_value=BatteryReserveWriteOutcome.REJECTED
    )

    await coord.battery_runtime.async_set_battery_reserve(25)
    update = coord.control_updates.updates[("battery_reserve", None)]
    assert update.status == "failed"


@pytest.mark.asyncio
async def test_mqtt_acknowledgement_does_not_reopen_cancelled_request(
    coordinator_factory,
):
    coord = coordinator_factory()
    _prime_tracked_reserve_writer(coord)
    dispatched = asyncio.Event()
    resolved = asyncio.Event()

    async def write(**_kwargs):
        dispatched.set()
        await resolved.wait()
        return BatteryReserveWriteOutcome.ACKNOWLEDGED

    coord.client.set_battery_reserve_confirmed = AsyncMock(side_effect=write)
    command = asyncio.create_task(coord.battery_runtime.async_set_battery_reserve(25))
    key = ("battery_reserve", None)
    try:
        await asyncio.wait_for(dispatched.wait(), timeout=5)
        cancelled = coord.control_updates.updates[key]
        await coord.battery_runtime.async_cancel_pending_profile_change()
        replacement = coord.control_updates.begin(
            *key, {"reserve": 27}, {"reserve": 20}, group="battery_profile"
        )
    finally:
        resolved.set()
        await command
    assert cancelled.status == "cancelled"
    assert replacement.status == "pending"
    assert not coord.battery_profile_pending
    coord.async_request_refresh.assert_not_awaited()


@pytest.mark.parametrize(
    "change",
    ["none", "cancelled", "locked", "profile", "access", "task", "range", "capability"],
)
@pytest.mark.asyncio
async def test_mqtt_revalidates_immediately_before_dispatch(
    coordinator_factory, monkeypatch, change
):
    coord = coordinator_factory()
    _prime_tracked_reserve_writer(coord)
    runtime = coord.battery_runtime

    async def write(*, validate_payload, **_kwargs):
        if change == "cancelled":
            coord.control_updates.cancel_group("battery_profile")
        elif change == "locked":
            monkeypatch.setattr(runtime, "ai_reserve_schedule_locked", lambda: True)
        elif change == "profile":
            coord._battery_profile = "self-consumption"  # noqa: SLF001
        elif change == "access":
            coord._battery_user_is_owner = None  # noqa: SLF001
        elif change == "task":
            coord._battery_system_task = True  # noqa: SLF001
        elif change == "range":
            coord._battery_backup_percentage_max = 21  # noqa: SLF001
        elif change == "capability":
            runtime.parse_battery_profile_payload({"supportsMqtt": False})
        validate_payload({"profile": "cost_savings", "batteryBackupPercentage": 25})
        return BatteryReserveWriteOutcome.ACKNOWLEDGED

    coord.client.set_battery_reserve_confirmed = AsyncMock(side_effect=write)
    if change == "none":
        await runtime.async_set_battery_reserve(25)
    else:
        with pytest.raises(ServiceValidationError):
            await runtime.async_set_battery_reserve(25)
        coord.async_request_refresh.assert_not_awaited()
    assert not coord.battery_profile_pending


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "finish",
    [
        "fallback",
        "mismatch",
        "no_poll",
        "timeout",
        "cancel",
        "caller",
        "caller_no_poll",
        "caller_after_result",
        "caller_after_ack",
        "caller_after_reject",
        "caller_after_error",
        "partial",
        "partial_same_reserve",
        "partial_different_reserve",
        "partial_empty_subtype",
        "partial_stale",
        "partial_subtype_changed",
        "partial_profile_changed",
        "partial_invalid_reserve",
        "ack",
        "cancel_after_result",
        "cancel_and_caller",
    ],
)
@pytest.mark.parametrize("tracked", [False, True])
async def test_waiting_for_mqtt_releases_locks_and_starts_pending(
    coordinator_factory, monkeypatch, mock_issue_registry, finish, tracked
):
    coord = coordinator_factory()
    _prime_reserve_writer(coord)
    coord._battery_supports_mqtt = True  # noqa: SLF001
    coord._battery_show_battery_backup_percentage = True  # noqa: SLF001
    runtime = coord.battery_runtime
    resolve = asyncio.Event()
    if finish == "timeout":
        monkeypatch.setattr(
            "custom_components.enphase_ev.battery_runtime.BATTERY_PROFILE_PENDING_TIMEOUT_S",
            0.15,
        )

    caller_cancels = finish.startswith("caller") or finish == "cancel_and_caller"

    async def write(*, on_submitted, **_kwargs):
        on_submitted()
        await resolve.wait()
        if finish == "ack":
            return BatteryReserveWriteOutcome.ACKNOWLEDGED
        if finish.startswith("caller_after"):
            asyncio.get_running_loop().call_soon(command.cancel)
        if finish == "caller_after_ack":
            return BatteryReserveWriteOutcome.ACKNOWLEDGED
        if finish == "caller_after_reject":
            return BatteryReserveWriteOutcome.REJECTED
        if finish == "caller_after_error":
            raise RuntimeError("response stream failed during cancellation")
        if finish in {"cancel_after_result", "cancel_and_caller"}:
            asyncio.get_running_loop().call_soon(runtime.clear_battery_pending)
        if finish == "cancel_and_caller":
            asyncio.get_running_loop().call_soon(command.cancel)
        return BatteryReserveWriteOutcome.NEEDS_READBACK

    coord.client.set_battery_reserve_confirmed = AsyncMock(side_effect=write)
    number = BatteryReserveNumber(coord)
    command = asyncio.create_task(
        number.async_set_native_value(25)
        if tracked
        else runtime.async_apply_battery_reserve_only(
            profile="self-consumption", reserve=25
        )
    )
    try:
        async with asyncio.timeout(5):
            while not coord.battery_profile_pending:
                await asyncio.sleep(0)
        started = coord.battery_pending_requested_at
        assert (
            runtime.pending_reserve_mqtt_outcome
            is BatteryReserveWriteOutcome.AWAITING_RESPONSE
        )
        assert not coord._battery_profile_write_lock.locked()  # noqa: SLF001
        assert not coord._battery_settings_write_lock.locked()  # noqa: SLF001
        if finish not in {"no_poll", "caller_no_poll"}:
            polled_reserve = 20 if finish == "mismatch" else 25
            coord.client.storm_guard_profile = AsyncMock(
                return_value={
                    "data": {
                        "profile": "self-consumption",
                        "batteryBackupPercentage": polled_reserve,
                    }
                }
            )
            await runtime.async_refresh_storm_guard_profile(force=True)
            assert coord.battery_profile_pending
            assert coord.battery_selected_backup_percentage == polled_reserve
        if finish.startswith("partial"):
            partial_profile = {
                "partial_profile_changed": {"profile": "cost_savings"},
                "partial_same_reserve": {"batteryBackupPercentage": 25},
                "partial_different_reserve": {"batteryBackupPercentage": 22},
                "partial_empty_subtype": {
                    "profile": "self-consumption",
                    "operationModeSubType": "",
                },
                "partial_subtype_changed": {
                    "profile": "self-consumption",
                    "operationModeSubType": "prioritize-energy",
                },
                "partial_invalid_reserve": {
                    "profile": "self-consumption",
                    "batteryBackupPercentage": None,
                },
            }.get(finish, {"profile": "self-consumption"})
            if finish == "partial_stale":
                pending = runtime._pending_reserve_readback  # noqa: SLF001
                pending.last_profile_read = replace(
                    pending.last_profile_read, observed_mono=time.monotonic() - 3600
                )
            coord.client.storm_guard_profile.return_value = {"data": partial_profile}
            await runtime.async_refresh_storm_guard_profile(force=True)
        if finish == "cancel":
            runtime.clear_battery_pending()
        elif finish in {"caller", "caller_no_poll"}:
            command.cancel()
        elif finish != "timeout":
            resolve.set()
        if caller_cancels:
            with pytest.raises(asyncio.CancelledError):
                await command
        else:
            await asyncio.wait_for(command, timeout=5)
        if finish in {"caller_no_poll", "mismatch", "no_poll"} or (
            finish.startswith("partial_") and finish != "partial_same_reserve"
        ):
            assert (
                runtime.pending_reserve_mqtt_outcome
                is BatteryReserveWriteOutcome.NEEDS_READBACK
            )
            assert coord.battery_pending_requested_at == started
        elif finish == "caller_after_reject":
            assert (
                runtime.pending_reserve_mqtt_outcome
                is BatteryReserveWriteOutcome.REJECTED
            )
            if tracked:
                assert (
                    number.extra_state_attributes["control_update_status"] == "failed"
                )
        else:
            assert not coord.battery_profile_pending
            if tracked and finish in {"ack", "caller_after_ack"}:
                assert (
                    number.extra_state_attributes["control_update_status"]
                    == "enphase_reported_success"
                )
            if tracked and finish in {
                "caller",
                "caller_after_error",
                "caller_after_result",
                "fallback",
                "partial",
                "partial_same_reserve",
                "timeout",
            }:
                assert (
                    number.extra_state_attributes["control_update_status"]
                    == "confirmed"
                )
                assert number.extra_state_attributes["pending"] is False
        assert any(
            issue_id.startswith(ISSUE_BATTERY_PROFILE_PENDING)
            for _, issue_id, _ in mock_issue_registry.created
        ) is (finish == "caller_after_reject")
    finally:
        resolve.set()
        if not command.done():
            await command


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["preflight", "submitted"])
async def test_entry_shutdown_cancels_the_confirmation_task(coordinator_factory, phase):
    coord = coordinator_factory()
    _prime_tracked_reserve_writer(coord)
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def write(*, on_dispatched, on_submitted, **_kwargs):
        if phase == "submitted":
            on_dispatched()
            on_submitted()
        started.set()
        try:
            await asyncio.Future()
        finally:
            stopped.set()

    coord.client.set_battery_reserve_confirmed = AsyncMock(side_effect=write)
    command = asyncio.create_task(coord.async_set_battery_reserve(25))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        if phase == "submitted":
            async with asyncio.timeout(5):
                while not coord.battery_profile_pending:
                    await asyncio.sleep(0)
        await coord.async_cleanup_runtime_state()
        assert stopped.is_set()
        result = await asyncio.gather(command, return_exceptions=True)
        if phase == "preflight":
            assert isinstance(result[0], asyncio.CancelledError)
        else:
            assert result == [None]
    finally:
        if not command.done():
            command.cancel()
            await asyncio.gather(command, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("dispatched", [False, True])
@pytest.mark.parametrize("tracked", [False, True])
async def test_cancel_while_http_is_in_progress_tracks_only_a_dispatched_put(
    coordinator_factory, dispatched, tracked
):
    coord = coordinator_factory()
    _prime_tracked_reserve_writer(coord)
    started = asyncio.Event()
    previous_write = coord._battery_profile_last_write_mono  # noqa: SLF001

    async def write(*, on_dispatched, **_kwargs):
        if dispatched:
            on_dispatched()
        started.set()
        await asyncio.Future()

    coord.client.set_battery_reserve_confirmed = AsyncMock(side_effect=write)
    command = asyncio.create_task(
        coord.async_set_battery_reserve(25)
        if tracked
        else coord.battery_runtime.async_apply_battery_reserve_only(
            profile="cost_savings",
            reserve=25,
        )
    )
    await asyncio.wait_for(started.wait(), timeout=5)
    assert not coord.battery_profile_pending
    command.cancel()
    with pytest.raises(asyncio.CancelledError):
        await command
    assert coord.battery_profile_pending is dispatched
    if not dispatched:
        assert coord._battery_profile_last_write_mono == previous_write  # noqa: SLF001
    if dispatched:
        assert (
            coord.battery_runtime.pending_reserve_mqtt_outcome
            is BatteryReserveWriteOutcome.NEEDS_READBACK
        )
        assert coord.battery_selected_backup_percentage == 20
        number = BatteryReserveNumber(coord)
        if tracked:
            assert number.extra_state_attributes["control_update_status"] == "pending"
        coord.client.storm_guard_profile = AsyncMock(
            return_value={
                "data": {
                    "profile": "cost_savings",
                    "batteryBackupPercentage": 25,
                    "operationModeSubType": "prioritize-energy",
                }
            }
        )
        await coord.battery_runtime.async_refresh_storm_guard_profile(force=True)
        if tracked:
            assert number.extra_state_attributes["control_update_status"] == "confirmed"
        assert not coord.battery_profile_pending


@pytest.mark.asyncio
@pytest.mark.parametrize("login_wall", [False, True])
async def test_mqtt_real_http_unauthorized_uses_translated_service_error(
    coordinator_factory,
    login_wall,
):
    response = (
        login_wall_response() if login_wall else FakeResponse(status=401, json_body={})
    )
    session = FakeSession([response])
    client = EnphaseEVClient(session, "123", None, None)
    client.battery_mqtt_signed_url = AsyncMock(return_value={})
    client._acquire_xsrf_token = AsyncMock(return_value="xsrf")  # noqa: SLF001
    coord = coordinator_factory(client=client)
    _prime_tracked_reserve_writer(coord)
    with pytest.raises(ServiceValidationError) as err:
        await coord.async_set_battery_reserve(25)
    assert err.value.translation_key == "battery_profile_update_unauthorized"
    assert len(session.calls) == 1
    assert not coord.battery_profile_pending


@pytest.mark.asyncio
async def test_confirmation_cancelled_before_its_first_step_releases_write_locks(
    coordinator_factory,
):
    coord = coordinator_factory()
    _prime_reserve_writer(coord)
    coord._battery_supports_mqtt = True  # noqa: SLF001
    coord.client.set_battery_reserve_confirmed = AsyncMock()
    coord.mark_runtime_stopped()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(
            coord.battery_runtime.async_apply_battery_reserve_only(
                profile="self-consumption", reserve=25
            ),
            timeout=5,
        )

    coord.client.set_battery_reserve_confirmed.assert_not_awaited()
    assert not coord._battery_profile_write_lock.locked()  # noqa: SLF001
    assert not coord._battery_settings_write_lock.locked()  # noqa: SLF001


@pytest.mark.asyncio
async def test_mqtt_cooldown_starts_when_put_is_dispatched(
    coordinator_factory, monkeypatch
):
    coord = coordinator_factory()
    _prime_tracked_reserve_writer(coord)
    now = time.monotonic()
    clock = SimpleNamespace(monotonic=lambda: now)
    monkeypatch.setattr(battery_runtime_module, "time", clock)

    async def write(*, on_dispatched, **_kwargs):
        nonlocal now
        now += 10
        on_dispatched()
        return BatteryReserveWriteOutcome.ACKNOWLEDGED

    coord.client.set_battery_reserve_confirmed = AsyncMock(side_effect=write)
    await coord.async_set_battery_reserve(25)

    with pytest.raises(ServiceValidationError) as err:
        await coord.async_set_battery_reserve(27)
    assert err.value.translation_key == "battery_profile_update_debounced"
    coord.client.set_battery_reserve_confirmed.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome",
    [BatteryReserveWriteOutcome.ACKNOWLEDGED, BatteryReserveWriteOutcome.REJECTED],
)
@pytest.mark.parametrize("superseded", [False, True])
async def test_cancellation_while_waiting_for_submission_keeps_definitive_reply(
    coordinator_factory, mock_issue_registry, outcome, superseded
):
    coord = coordinator_factory()
    _prime_tracked_reserve_writer(coord)
    number = BatteryReserveNumber(coord)

    async def confirm(*, on_dispatched, **_kwargs):
        on_dispatched()
        # The response won the race with HTTP, so on_submitted was not invoked.
        loop = asyncio.get_running_loop()
        if superseded:
            loop.call_soon(coord.control_updates.cancel_group, "battery_profile")
        loop.call_soon(command.cancel)
        return outcome

    coord.client.set_battery_reserve_confirmed = AsyncMock(side_effect=confirm)
    command = asyncio.create_task(number.async_set_native_value(25))
    with pytest.raises(asyncio.CancelledError):
        await command

    if superseded:
        assert number.extra_state_attributes["control_update_status"] == "cancelled"
        assert not coord.battery_profile_pending
    elif outcome is BatteryReserveWriteOutcome.ACKNOWLEDGED:
        assert (
            number.extra_state_attributes["control_update_status"]
            == "enphase_reported_success"
        )
        assert not coord.battery_profile_pending
    else:
        assert number.extra_state_attributes["control_update_status"] == "failed"
        assert coord.battery_runtime.reserve_request_rejected
        assert any(
            issue_id.startswith(ISSUE_BATTERY_PROFILE_PENDING)
            for _, issue_id, _ in mock_issue_registry.created
        )
    assert number.native_value == 20


@pytest.mark.asyncio
async def test_reserve_ack_rechecks_only_healthy_profile_sources(coordinator_factory):
    coord = coordinator_factory()
    _prime_reserve_writer(coord)
    runtime = coord.battery_runtime
    coord._battery_supports_mqtt = True
    coord.client.set_battery_reserve_confirmed = AsyncMock(
        return_value=BatteryReserveWriteOutcome.ACKNOWLEDGED
    )
    coord.client.battery_settings_details = AsyncMock(
        return_value={
            "data": {"profile": "self-consumption", "batteryBackupPercentage": 30}
        }
    )
    coord.client.storm_guard_profile = AsyncMock(
        return_value={"data": {"stormGuardState": "disabled"}}
    )
    for family in ("battery_settings", "storm_guard", "system_events"):
        coord.note_endpoint_family_success(family)
    coord._battery_settings_cache_until = coord._storm_guard_cache_until = (
        time.monotonic() + 300
    )
    await runtime.async_apply_battery_reserve_only(
        profile="self-consumption", reserve=30
    )
    assert runtime.battery_settings_refresh_due()
    assert runtime.storm_guard_refresh_due()
    assert not coord.endpoint_family_should_run("system_events")
    await runtime.async_refresh_battery_settings()
    await runtime.async_refresh_storm_guard_profile()
    coord.client.battery_settings_details.assert_awaited_once()
    coord.client.storm_guard_profile.assert_awaited_once()
    assert coord._battery_backup_percentage == 30
    assert not runtime.storm_guard_refresh_due()
