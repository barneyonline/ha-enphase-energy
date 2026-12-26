from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock, Mock, call

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer
import pytest

from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.util import dt as dt_util

from custom_components.enphase_ev.api import SchedulerUnavailable, guarded_read_scope
from custom_components.enphase_ev.const import (
    AUTH_APP_SETTING,
    DOMAIN,
    EVSE_STATUS_VALID_UNTIL,
)
from custom_components.enphase_ev.evse_runtime import (
    CHARGE_MODE_CACHE_TTL,
    CHARGE_MODE_CONFIRMATION_FAST_S,
    EVSE_LOOKUP_CONCURRENCY,
    FAST_TOGGLE_POLL_HOLD_S,
    ChargeModeResolution,
    ChargeModeStartPreferences,
    EvseRuntime,
    evse_power_is_actively_charging,
)


from .conftest import confirm_cached_reload_chargers, seed_charger_auth
from .random_ids import RANDOM_SERIAL


@pytest.fixture(autouse=True)
def _force_utc_timezone() -> None:
    dt_util.set_default_time_zone(UTC)


def _client_response_error(status: int, *, message: str = "", headers=None):
    req = aiohttp.RequestInfo(
        url=aiohttp.client.URL("https://example"),
        method="GET",
        headers={},
        real_url=aiohttp.client.URL("https://example"),
    )
    return aiohttp.ClientResponseError(
        request_info=req,
        history=(),
        status=status,
        message=message,
        headers=headers or {},
    )


async def test_charge_mode_waits_for_fresh_readback(coordinator_factory):
    from custom_components.enphase_ev.select import ChargeModeSelect
    from custom_components.enphase_ev.sensor import EnphaseChargeModeSensor

    coord = coordinator_factory(serials=["EV1", "EV2"])
    coord.last_update_success = True
    coord.data["EV1"]["charge_mode_pref"] = "MANUAL_CHARGING"
    runtime = coord.evse_runtime
    runtime.set_charge_mode_cache("EV1", "MANUAL_CHARGING")
    coord.client.set_charge_mode = AsyncMock()
    coord.client.charge_mode = AsyncMock(
        side_effect=["MANUAL_CHARGING", None, RuntimeError("offline"), "SCHEDULED"]
    )
    coord.async_request_refresh = AsyncMock()
    notifications = Mock()
    coord.async_add_listener(notifications)
    select = ChargeModeSelect(coord, "EV1")
    sensor = EnphaseChargeModeSensor(coord, "EV1")

    await runtime.async_set_charge_mode("EV1", "SCHEDULED_CHARGING")

    assert notifications.called
    assert select.available
    assert ChargeModeSelect(coord, "EV2").available
    assert sensor.native_value == "MANUAL_CHARGING"
    assert sensor.extra_state_attributes["requested_mode"] == "SCHEDULED_CHARGING"
    assert sensor.extra_state_attributes["preferred_mode"] == "MANUAL_CHARGING"
    assert runtime.charge_mode_lookup_candidates(["EV1"]) == ["EV1"]
    assert runtime.determine_polling_state({})["want_fast"] is True
    with pytest.raises(ServiceValidationError, match="awaiting confirmation"):
        await runtime.async_set_charge_mode("EV1", "GREEN_CHARGING")
    coord.client.set_charge_mode.assert_awaited_once()

    for _ in range(3):
        await runtime.async_get_charge_mode("EV1")
        assert sensor.native_value == "MANUAL_CHARGING"
        assert select.available
    assert await runtime.async_get_charge_mode("EV1") == "SCHEDULED_CHARGING"
    assert select.available
    assert sensor.extra_state_attributes["requested_mode"] is None
    assert runtime.snapshot.charge_modes["EV1"] == "SCHEDULED_CHARGING"
    assert not runtime.snapshot.pending_charge_modes


@pytest.mark.parametrize(
    ("previous_mode", "rejected_put", "confirmed"),
    [
        (None, False, True),
        ("", False, True),
        ("MANUAL_CHARGING", True, True),
        ("MANUAL_CHARGING", False, False),
        ("SCHEDULED_CHARGING", False, False),
    ],
)
async def test_charge_mode_uses_exact_readback_from_the_write_helper(
    coordinator_factory, previous_mode, rejected_put, confirmed
):
    from custom_components.enphase_ev.select import ChargeModeSelect

    coord = coordinator_factory()
    coord.data[RANDOM_SERIAL]["charge_mode_pref"] = "MANUAL_CHARGING"
    coord.client.charge_mode = AsyncMock(return_value="SCHEDULED_CHARGING")
    coord.client._json = AsyncMock(
        return_value={
            "status": "accepted",
            "mode": "SCHEDULED_CHARGING",
            "verified_after_error": True,
        },
        side_effect=_client_response_error(400) if rejected_put else None,
    )
    coord.async_request_refresh = AsyncMock(side_effect=TimeoutError)
    select = ChargeModeSelect(coord, RANDOM_SERIAL)

    with pytest.raises(TimeoutError):
        await coord.evse_runtime.async_set_charge_mode(
            RANDOM_SERIAL, "SCHEDULED_CHARGING", previous_mode=previous_mode
        )

    update = coord.control_updates.updates[("charge_mode", RANDOM_SERIAL)]
    assert update.status == ("confirmed" if confirmed else "pending")
    assert select.current_option == ("Scheduled" if confirmed else "Manual")
    assert coord.client.charge_mode.await_count == int(confirmed)
    assert coord.client._json.await_count == int(previous_mode == "MANUAL_CHARGING")


@pytest.mark.parametrize(
    ("action", "confirm_during_action"),
    [
        ("start_charging", False),
        ("start_charging", True),
        ("stop_charging", False),
        ("stop_charging", True),
        # Scheduled Charging must give way to Manual before auto-resume can start.
        ("auto_resume", False),
    ],
)
async def test_charging_does_not_restore_previous_charge_mode(
    coordinator_factory, action, confirm_during_action
):
    coord = coordinator_factory(
        data={
            RANDOM_SERIAL: {"plugged": True, "charge_mode_pref": "SCHEDULED_CHARGING"}
        }
    )
    runtime = coord.evse_runtime
    coord.client.set_charge_mode = AsyncMock(return_value={})
    coord.client.charge_mode = AsyncMock(return_value="MANUAL_CHARGING")
    coord.async_request_refresh = AsyncMock()
    coord.async_start_streaming = AsyncMock()

    async def confirm_manual():
        await runtime.async_set_charge_mode(RANDOM_SERIAL, "MANUAL_CHARGING")
        await runtime.async_get_charge_mode(RANDOM_SERIAL)
        assert (
            coord.control_updates.updates[("charge_mode", RANDOM_SERIAL)].status
            == "confirmed"
        )
        assert coord.data[RANDOM_SERIAL]["charge_mode_pref"] == "SCHEDULED_CHARGING"

    async def send_charging_action(*_args, **_kwargs):
        if confirm_during_action:
            await confirm_manual()
        return {"status": "ok"}

    send = AsyncMock(side_effect=send_charging_action)
    provider_action = "start_charging" if action == "auto_resume" else action
    setattr(coord.client, provider_action, send)
    if not confirm_during_action:
        await confirm_manual()

    await getattr(runtime, f"async_{action}")(RANDOM_SERIAL)

    send.assert_awaited_once()
    coord.client.set_charge_mode.assert_awaited_once_with(
        RANDOM_SERIAL, "MANUAL_CHARGING", previous_mode=None
    )


async def test_charge_mode_submission_blocks_confirmation(coordinator_factory):
    coord = coordinator_factory(serials=["EV1"])
    runtime = coord.evse_runtime
    entered, release = asyncio.Event(), asyncio.Event()

    async def write(*_args, **_kwargs):
        entered.set()
        await release.wait()

    coord.client.set_charge_mode = write
    coord.client.charge_mode = AsyncMock(return_value="SCHEDULED_CHARGING")
    coord.async_request_refresh = AsyncMock()
    task = asyncio.create_task(
        runtime.async_set_charge_mode("EV1", "SCHEDULED_CHARGING")
    )
    await entered.wait()
    assert await runtime.async_get_charge_mode("EV1") is None
    assert await runtime.async_get_charge_mode("EV1", force_read=True) is None
    coord.client.charge_mode.assert_not_awaited()
    assert runtime.snapshot.pending_charge_modes["EV1"] == "SCHEDULED_CHARGING"
    release.set()
    await task
    assert await runtime.async_get_charge_mode("EV1") == "SCHEDULED_CHARGING"
    assert not runtime.snapshot.pending_charge_modes


@pytest.mark.parametrize(
    "error",
    [RuntimeError("failed"), SchedulerUnavailable("down"), asyncio.CancelledError()],
)
async def test_charge_mode_submission_failure_clears_pending(
    coordinator_factory, error
):
    coord = coordinator_factory(serials=["EV1"])
    runtime = coord.evse_runtime
    runtime.set_charge_mode_cache("EV1", "MANUAL_CHARGING")
    coord.client.set_charge_mode = AsyncMock(side_effect=error)
    coord.async_request_refresh = AsyncMock()
    with pytest.raises(type(error)):
        await runtime.async_set_charge_mode("EV1", "SCHEDULED_CHARGING")
    assert not runtime.snapshot.pending_charge_modes
    assert runtime.snapshot.charge_modes["EV1"] == "MANUAL_CHARGING"
    assert not runtime._charge_mode_submitting
    coord.async_request_refresh.assert_not_awaited()


async def test_charge_mode_ignores_lookup_started_before_request(coordinator_factory):
    coord = coordinator_factory(serials=["EV1"])
    runtime = coord.evse_runtime
    entered, release = asyncio.Event(), asyncio.Event()

    async def read(_sn):
        entered.set()
        await release.wait()
        return "SCHEDULED_CHARGING"

    coord.client.charge_mode = read
    coord.client.set_charge_mode = AsyncMock()
    coord.async_request_refresh = AsyncMock()
    lookup = asyncio.create_task(runtime.async_get_charge_mode("EV1"))
    await entered.wait()
    await runtime.async_set_charge_mode("EV1", "SCHEDULED_CHARGING")
    release.set()
    assert await lookup is None
    assert runtime.snapshot.pending_charge_modes["EV1"] == "SCHEDULED_CHARGING"
    assert not runtime.snapshot.charge_modes


@pytest.mark.parametrize("retired", [False, True])
@pytest.mark.parametrize("unavailable", [False, True])
async def test_charge_mode_readback_preserves_enclosing_read_authority(
    coordinator_factory, retired, unavailable
):
    coord = coordinator_factory()
    runtime = coord.evse_runtime
    started, release = asyncio.Event(), asyncio.Event()
    authorized = True

    async def fetch(*_args, **_kwargs):
        started.set()
        await release.wait()
        if unavailable:
            raise SchedulerUnavailable(
                "Scheduler was unavailable during the old request"
            )
        return {
            "data": {
                "modes": {
                    "smartCharging": {"enabled": True, "chargingMode": "SMART_CHARGING"}
                }
            }
        }

    coord.client._json = AsyncMock(side_effect=fetch)
    coord.note_scheduler_unavailable = Mock()
    with guarded_read_scope(lambda: authorized):
        readback = asyncio.create_task(runtime.async_get_charge_mode(RANDOM_SERIAL))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        if retired:
            coord.mark_runtime_stopped()
        else:
            authorized = False
    finally:
        release.set()
        await asyncio.gather(readback, return_exceptions=True)

    assert readback.result() is None
    assert coord.client.charge_mode_solar_modes(RANDOM_SERIAL) is None
    assert runtime.cached_charge_mode_preference(RANDOM_SERIAL) is None
    coord.note_scheduler_unavailable.assert_not_called()


@pytest.mark.parametrize("expired_request", [False, True])
@pytest.mark.parametrize("mode_changed", [False, True])
async def test_background_scheduler_lookup_preserves_newer_charger_preference(
    coordinator_factory, expired_request, mode_changed
):
    from custom_components.enphase_ev.select import ChargeModeSelect

    coord = coordinator_factory()
    runtime = coord.evse_runtime
    if expired_request:
        expired_at = time.monotonic() - CHARGE_MODE_CONFIRMATION_FAST_S
        runtime.set_charge_mode_cache(RANDOM_SERIAL, "MANUAL_CHARGING")
        runtime.state._charge_mode_cache[RANDOM_SERIAL] = (
            "MANUAL_CHARGING",
            expired_at,
        )
        runtime.state._charge_mode_pending[RANDOM_SERIAL] = (
            "SMART_CHARGING",
            expired_at,
        )
    if not mode_changed:
        sampled = datetime.now(UTC)
        runtime.record_charge_mode_status(
            RANDOM_SERIAL, ("GREEN_CHARGING",), sampled, sampled_at=sampled
        )
    started, release = asyncio.Event(), asyncio.Event()

    async def fetch(*_args, **_kwargs):
        started.set()
        await release.wait()
        return {
            "data": {
                "modes": {
                    "smartCharging": {"enabled": True, "chargingMode": "SMART_CHARGING"}
                }
            }
        }

    coord.client._json = AsyncMock(side_effect=fetch)
    select = ChargeModeSelect(coord, RANDOM_SERIAL)
    readback = asyncio.create_task(runtime.async_get_charge_mode(RANDOM_SERIAL))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        sampled = datetime.now(UTC)
        runtime.record_charge_mode_status(
            RANDOM_SERIAL, ("GREEN_CHARGING",), sampled, sampled_at=sampled
        )
        assert select.current_option == "Green"
    finally:
        release.set()
        await asyncio.gather(readback, return_exceptions=True)

    assert readback.result() is None
    assert coord.client.charge_mode_solar_modes(RANDOM_SERIAL) is None
    assert select.current_option == "Green"


def test_charge_mode_confirmation_fast_polling_is_bounded(
    coordinator_factory, monkeypatch
):
    coord = coordinator_factory(serials=["EV1"])
    runtime = coord.evse_runtime
    monkeypatch.setattr(time, "monotonic", lambda: 700.0)
    runtime.state._charge_mode_pending["EV1"] = ("SCHEDULED_CHARGING", 100.0)
    assert runtime.determine_polling_state({})["want_fast"] is False
    assert runtime.snapshot.pending_charge_modes["EV1"] == "SCHEDULED_CHARGING"


def test_evse_runtime_helper_paths(coordinator_factory) -> None:
    coord = coordinator_factory()
    runtime = coord.evse_runtime

    coord.data = {
        "EV1": {
            "min_amp": "10",
            "max_amp": "40",
            "charging_level": "18",
            "session_charge_level": "20",
            "plugged": True,
            "charge_mode": "scheduled",
        }
    }
    coord.last_set_amps["EV1"] = 24
    coord._charge_mode_cache["EV1"] = ("GREEN_CHARGING", 10.0)  # noqa: SLF001

    assert runtime.normalize_serials([None, " EV1 ", "EV1"]) == {"EV1"}
    assert runtime.session_history_day(
        {"charging": True}, datetime(2025, 1, 1, tzinfo=UTC)
    ) == datetime(2025, 1, 1, tzinfo=UTC)
    assert runtime.coerce_amp("16") == 16
    assert runtime.amp_limits("EV1") == (10, 40)
    assert runtime.apply_amp_limits("EV1", 50) == 40
    assert runtime.pick_start_amps("EV1", requested=None, fallback=16) == 24
    assert runtime.normalize_charge_mode_preference("scheduled") == "SCHEDULED_CHARGING"
    assert runtime.normalize_charge_mode_preference("smart") == "SMART_CHARGING"
    assert runtime.normalize_effective_charge_mode(0) == "MANUAL_CHARGING"
    assert runtime.normalize_effective_charge_mode(1) == "GREEN_CHARGING"
    assert runtime.normalize_effective_charge_mode("1") == "GREEN_CHARGING"
    assert runtime.normalize_effective_charge_mode(False) is None
    assert runtime.normalize_effective_charge_mode("idle") == "IDLE"
    assert runtime.resolve_charge_mode_pref("EV1") == "SCHEDULED_CHARGING"
    prefs = runtime.charge_mode_start_preferences("EV1")
    assert prefs == ChargeModeStartPreferences(
        mode="SCHEDULED_CHARGING",
        include_level=True,
        strict=False,
        enforce_mode="SCHEDULED_CHARGING",
    )


@pytest.mark.asyncio
async def test_evse_runtime_green_battery_write_rebuilds_pending_dict(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    runtime = coord.evse_runtime
    coord._green_battery_pending = None  # noqa: SLF001
    coord.client.set_green_battery_setting = AsyncMock(return_value={"status": "ok"})
    coord.async_request_refresh = AsyncMock()

    await runtime.async_set_green_battery_setting("EV1", enabled=True)

    assert coord._green_battery_pending["EV1"][0] is True  # noqa: SLF001
    coord.client.set_green_battery_setting.assert_awaited_once_with("EV1", enabled=True)
    coord.async_request_refresh.assert_awaited_once()


@pytest.mark.asyncio
async def test_evse_runtime_green_battery_write_marks_scheduler_unavailable(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord.client.set_green_battery_setting = AsyncMock(
        side_effect=SchedulerUnavailable("down")
    )

    with pytest.raises(SchedulerUnavailable):
        await coord.evse_runtime.async_set_green_battery_setting("EV1", enabled=True)

    assert coord.scheduler_available is False


def test_evse_runtime_battery_profile_charge_mode_preference_paths(
    coordinator_factory, monkeypatch
) -> None:
    coord = coordinator_factory(serials=["EV1"])
    runtime = coord.evse_runtime
    clock = {"now": 1000.0}
    monkeypatch.setattr(
        "custom_components.enphase_ev.evse_runtime.time.monotonic",
        lambda: clock["now"],
    )

    assert runtime.battery_profile_charge_mode_preference("EV1") is None

    coord._battery_profile_devices_last_success_mono = 1000.0  # noqa: SLF001
    coord._battery_profile_devices = [  # noqa: SLF001
        {"uuid": "evse-1", "chargeMode": "GREEN", "enable": True}
    ]
    assert runtime.battery_profile_charge_mode_preference("EV1") == "GREEN_CHARGING"

    clock["now"] = 1299.0
    assert runtime.battery_profile_charge_mode_preference("EV1") == "GREEN_CHARGING"

    clock["now"] = 1300.0
    assert runtime.battery_profile_charge_mode_preference("EV1") is None

    clock["now"] = 999.0
    assert runtime.battery_profile_charge_mode_preference("EV1") is None

    clock["now"] = 1000.0
    coord._battery_profile_devices = ["bad"]  # noqa: SLF001
    assert runtime.battery_profile_charge_mode_preference("EV1") is None

    coord._battery_profile_devices = [  # noqa: SLF001
        {"uuid": "evse-1", "chargeMode": "GREEN", "enable": True},
        {"uuid": "evse-2", "chargeMode": "MANUAL", "enable": True},
    ]
    assert runtime.battery_profile_charge_mode_preference("EV1") is None

    coord.serials.add("EV2")
    coord._configured_serials = {"EV1"}  # noqa: SLF001
    coord._battery_profile_devices = [  # noqa: SLF001
        {"uuid": "evse-1", "chargeMode": "GREEN", "enable": True}
    ]
    assert runtime.battery_profile_charge_mode_preference("EV1") == "GREEN_CHARGING"

    coord._configured_serials = {"EV1", "EV2"}  # noqa: SLF001
    assert runtime.battery_profile_charge_mode_preference("EV1") is None

    coord._configured_serials = {"EV1"}  # noqa: SLF001
    coord._battery_profile_devices = [  # noqa: SLF001
        {"uuid": "evse-1", "chargeMode": "SMART", "enable": True}
    ]
    assert runtime.battery_profile_charge_mode_preference("EV1") == "SMART_CHARGING"


def test_evse_runtime_battery_profile_charge_mode_preference_error_paths() -> None:
    runtime = EvseRuntime(
        SimpleNamespace(
            _configured_serials=set(),
            serials={"EV1", "EV2"},
            _battery_profile_devices_last_success_mono=time.monotonic(),
            _battery_profile_devices=[{"chargeMode": "GREEN"}],
        )
    )
    assert runtime.battery_profile_charge_mode_preference("EV1") is None

    runtime = EvseRuntime(
        SimpleNamespace(
            _configured_serials={"EV1"},
            serials={"EV1"},
            _battery_profile_devices_last_success_mono="bad",
            _battery_profile_devices=[{"chargeMode": "GREEN"}],
        )
    )
    assert runtime.battery_profile_charge_mode_preference("EV1") is None

    class _BrokenDevices:
        _configured_serials = {"EV1"}
        serials = {"EV1"}
        _battery_profile_devices_last_success_mono = time.monotonic()

        @property
        def _battery_profile_devices(self):
            raise RuntimeError("boom")

    runtime = EvseRuntime(_BrokenDevices())
    assert runtime.battery_profile_charge_mode_preference("EV1") is None


def test_evse_runtime_schedule_type_charge_mode_preference_paths(
    coordinator_factory,
) -> None:
    runtime = coordinator_factory().evse_runtime

    class BadStr:
        def __str__(self):
            raise ValueError("boom")

    assert (
        runtime.schedule_type_charge_mode_preference("greencharging")
        == "GREEN_CHARGING"
    )
    assert (
        runtime.schedule_type_charge_mode_preference("GREEN_CHARGING")
        == "GREEN_CHARGING"
    )
    assert runtime.schedule_type_charge_mode_preference("   ") is None
    assert runtime.schedule_type_charge_mode_preference("CUSTOM") is None
    assert runtime.schedule_type_charge_mode_preference(BadStr()) is None


@pytest.mark.asyncio
async def test_evse_runtime_resolvers_use_runtime_methods(
    coordinator_factory,
) -> None:
    coord = coordinator_factory(serials=["EV1", "EV2"])
    runtime = coord.evse_runtime

    runtime.async_get_charge_mode = AsyncMock(return_value="GREEN_CHARGING")  # type: ignore[method-assign]
    runtime.async_get_green_battery_setting = AsyncMock(  # type: ignore[method-assign]
        return_value=(True, True)
    )
    runtime.async_get_auth_settings = AsyncMock(  # type: ignore[method-assign]
        return_value=(True, False, True, True)
    )

    assert await runtime.async_resolve_charge_modes(["EV1"]) == {
        "EV1": ChargeModeResolution("GREEN_CHARGING", "scheduler_endpoint")
    }
    assert await runtime.async_resolve_green_battery_settings(["EV1"]) == {
        "EV1": (True, True)
    }
    assert await runtime.async_resolve_auth_settings(["EV1"]) == {
        "EV1": (True, False, True, True)
    }

    runtime.async_get_charge_mode.assert_awaited_once_with("EV1")
    runtime.async_get_green_battery_setting.assert_awaited_once_with("EV1")
    runtime.async_get_auth_settings.assert_awaited_once_with("EV1")


@pytest.mark.asyncio
async def test_evse_runtime_session_history_helpers_pass_max_cache_age(
    coordinator_factory,
) -> None:
    coord = coordinator_factory(serials=["EV1"])
    runtime = coord.evse_runtime
    manager = SimpleNamespace(
        async_enrich=AsyncMock(return_value={"EV1": [{"energy_kwh": 1.0}]}),
        _async_fetch_sessions_today=AsyncMock(return_value=[{"energy_kwh": 1.0}]),
        schedule_enrichment=MagicMock(),
        schedule_enrichment_with_options=MagicMock(),
    )
    coord.session_history = manager
    day = datetime(2025, 1, 1, tzinfo=UTC)

    runtime.schedule_session_enrichment(["EV1"], day, max_cache_age=120.0)
    result = await runtime.async_enrich_sessions(
        ["EV1"],
        day,
        in_background=True,
        max_cache_age=120.0,
    )
    sessions = await runtime.async_fetch_sessions_today(
        "EV1",
        day_local=day,
        max_cache_age=120.0,
    )

    manager.schedule_enrichment_with_options.assert_called_once_with(
        ["EV1"],
        day_local=day,
        max_cache_age=120.0,
    )
    manager.async_enrich.assert_awaited_once_with(
        ["EV1"],
        day,
        in_background=True,
        max_cache_age=120.0,
    )
    manager._async_fetch_sessions_today.assert_awaited_once_with(
        "EV1",
        day_local=day,
        max_cache_age=120.0,
    )
    assert result == {"EV1": [{"energy_kwh": 1.0}]}
    assert sessions == [{"energy_kwh": 1.0}]


@pytest.mark.asyncio
async def test_evse_runtime_async_fetch_sessions_today_ignores_invalid_max_cache_age(
    coordinator_factory,
) -> None:
    coord = coordinator_factory(serials=["EV1"])
    runtime = coord.evse_runtime
    manager = SimpleNamespace(
        _async_fetch_sessions_today=AsyncMock(return_value=[{"energy_kwh": 2.0}]),
        cache_ttl=600,
    )
    coord.session_history = manager
    day = datetime(2025, 1, 2, tzinfo=UTC)

    sessions = await runtime.async_fetch_sessions_today(
        "EV1",
        day_local=day,
        max_cache_age="bad",
    )

    manager._async_fetch_sessions_today.assert_awaited_once_with(
        "EV1",
        day_local=day,
        max_cache_age="bad",
    )
    assert sessions == [{"energy_kwh": 2.0}]


@pytest.mark.asyncio
async def test_evse_runtime_run_lookup_tasks_handles_empty_input(
    coordinator_factory,
) -> None:
    runtime = coordinator_factory().evse_runtime

    assert await runtime._run_lookup_tasks("test", {}) == {}  # noqa: SLF001


@pytest.mark.parametrize(
    ("resolver_name", "getter_name", "kwargs", "expected"),
    [
        (
            "async_resolve_charge_modes",
            "async_get_charge_mode",
            {},
            lambda _sn: "GREEN_CHARGING",
        ),
        (
            "async_resolve_green_battery_settings",
            "async_get_green_battery_setting",
            {},
            lambda _sn: (True, True),
        ),
        (
            "async_resolve_auth_settings",
            "async_get_auth_settings",
            {},
            lambda _sn: (True, False, True, True),
        ),
        (
            "async_resolve_charger_config",
            "async_get_charger_config",
            {"keys": ["DefaultChargeLevel"]},
            lambda _sn: {"DefaultChargeLevel": 80},
        ),
    ],
)
@pytest.mark.asyncio
async def test_evse_runtime_resolvers_limit_lookup_concurrency(
    coordinator_factory,
    resolver_name,
    getter_name,
    kwargs,
    expected,
) -> None:
    coord = coordinator_factory(serials=[f"EV{i:02d}" for i in range(12)])
    runtime = coord.evse_runtime
    current = 0
    peak = 0
    requested = []

    async def _fake_get(sn: str, **_kwargs):
        nonlocal current, peak
        requested.append(sn)
        current += 1
        peak = max(peak, current)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        current -= 1
        return expected(sn)

    setattr(runtime, getter_name, _fake_get)

    resolver = getattr(runtime, resolver_name)
    serials = [f"EV{i:02d}" for i in range(12)]
    result, overlapping = await asyncio.gather(
        resolver(serials, **kwargs), resolver(serials, **kwargs)
    )

    assert peak == EVSE_LOOKUP_CONCURRENCY
    assert requested == serials
    assert overlapping == result
    expected_value = expected(serials[0])
    if resolver_name == "async_resolve_charge_modes":
        assert result[serials[0]] == ChargeModeResolution(
            expected_value,
            "scheduler_endpoint",
        )
    else:
        assert result[serials[0]] == expected_value


async def test_shared_evse_lookup_cancels_only_after_last_waiter(coordinator_factory):
    coord = coordinator_factory(serials=["EV1"])
    started = asyncio.Event()
    release = asyncio.Event()

    async def read_auth(_sn):
        started.set()
        await release.wait()
        return [{"key": AUTH_APP_SETTING, "value": True}]

    coord.client.charger_auth_settings = AsyncMock(side_effect=read_auth)
    first = asyncio.create_task(coord.evse_runtime.async_resolve_auth_settings(["EV1"]))
    await started.wait()
    second = asyncio.create_task(
        coord.evse_runtime.async_resolve_auth_settings(["EV1"])
    )
    await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert not second.done()
    second.cancel()
    with pytest.raises(asyncio.CancelledError):
        await second
    coord.client.charger_auth_settings.assert_awaited_once_with("EV1")

    release.set()
    assert await coord.evse_runtime.async_resolve_auth_settings(["EV1"]) == {
        "EV1": (True, None, True, False)
    }
    assert coord.client.charger_auth_settings.await_count == 2


async def test_shared_evse_lookup_rechecks_completed_serial_in_slow_batch(
    coordinator_factory,
):
    runtime = coordinator_factory().evse_runtime
    fast_completed = asyncio.Event()
    slow_started = asyncio.Event()
    release_slow = asyncio.Event()

    async def read_fast():
        fast_completed.set()
        return "old"

    async def read_slow():
        slow_started.set()
        await release_slow.wait()
        return "slow"

    batch = asyncio.create_task(
        runtime._run_lookup_tasks("test", {"fast": read_fast, "slow": read_slow})
    )
    await fast_completed.wait()
    await slow_started.wait()
    try:
        assert await runtime._run_lookup_tasks(
            "test", {"fast": AsyncMock(return_value="new")}
        ) == {"fast": "new"}
    finally:
        release_slow.set()
        assert await batch == {"fast": "old", "slow": "slow"}


async def test_authoritative_pruning_cancels_only_removed_charger_reads(
    coordinator_factory,
):
    coord = coordinator_factory(serials=["EV1", "EV2"])
    coord._devices_inventory_ready = True
    runtime = coord.evse_runtime
    all_started = asyncio.Event()
    release = asyncio.Event()
    requested = set()

    async def read_auth(serial):
        requested.add(serial)
        if len(requested) == 2:
            all_started.set()
        await release.wait()
        return [{"key": AUTH_APP_SETTING, "value": True}]

    coord.client.charger_auth_settings = AsyncMock(side_effect=read_auth)
    reading = asyncio.create_task(runtime.async_resolve_auth_settings(["EV1", "EV2"]))
    try:
        await asyncio.wait_for(all_started.wait(), timeout=1)
        runtime.prune_serial_runtime_state(["EV2"])
    finally:
        release.set()
        result = await reading

    assert result == {"EV2": (True, None, True, False)}
    assert runtime.resolve_cached_auth_settings(["EV1", "EV2"]) == result


async def _accept_level_start(*args, on_dispatch, **kwargs):
    on_dispatch(True)
    return {"status": "ok"}


@pytest.mark.asyncio
async def test_evse_runtime_start_stop_and_auto_resume_use_coordinator_hooks(
    coordinator_factory,
) -> None:
    coord = coordinator_factory(serials=["EV1"])
    coord.client.charge_mode = AsyncMock(return_value="MANUAL_CHARGING")
    runtime = coord.evse_runtime
    coord.data = {
        "EV1": {
            "plugged": True,
            "display_name": "Driveway",
            "charge_mode_pref": "SCHEDULED_CHARGING",
        }
    }
    coord.pick_start_amps = MagicMock(return_value=28)
    coord.set_last_set_amps = MagicMock()
    coord.set_desired_charging = MagicMock()
    coord.set_charging_expectation = MagicMock()
    coord.kick_fast = MagicMock()
    coord.async_start_streaming = AsyncMock()
    coord._ensure_charge_mode = AsyncMock()
    coord.async_request_refresh = AsyncMock()
    coord.require_plugged = MagicMock()
    coord.client.start_charging = AsyncMock(side_effect=_accept_level_start)
    coord.client.stop_charging = AsyncMock(return_value={"status": "ok"})

    await runtime.async_start_charging("EV1", fallback_amps=24)
    await runtime.async_stop_charging("EV1")
    runtime.set_charge_mode_cache("EV1", "MANUAL_CHARGING")
    await runtime.async_auto_resume("EV1", {"plugged": True})

    assert coord.pick_start_amps.call_count == 2
    coord.require_plugged.assert_any_call("EV1")
    coord.set_last_set_amps.assert_any_call("EV1", 28)
    coord.set_desired_charging.assert_any_call("EV1", True)
    coord.set_desired_charging.assert_any_call("EV1", False)
    coord.async_start_streaming.assert_any_await(
        manual=False,
        serial="EV1",
        expected_state=True,
    )
    coord.async_start_streaming.assert_any_await(
        manual=False,
        serial="EV1",
        expected_state=False,
    )
    coord._ensure_charge_mode.assert_awaited()
    assert coord.async_request_refresh.await_count == 3


@pytest.mark.asyncio
async def test_evse_runtime_start_charging_noops_when_already_charging(
    coordinator_factory,
) -> None:
    coord = coordinator_factory(serials=["EV1"])
    runtime = coord.evse_runtime
    coord.data = {
        "EV1": {
            "plugged": True,
            "connector_status": "CHARGING",
            "charging": True,
            "charge_mode_pref": "MANUAL_CHARGING",
        }
    }
    coord.require_plugged = MagicMock()
    coord.pick_start_amps = MagicMock(return_value=28)
    coord.set_desired_charging = MagicMock()
    coord.set_charging_expectation = MagicMock()
    coord.client.start_charging = AsyncMock()

    result = await runtime.async_start_charging("EV1")

    assert result == {"status": "already_charging"}
    coord.require_plugged.assert_called_once_with("EV1")
    coord.client.start_charging.assert_not_awaited()
    coord.pick_start_amps.assert_not_called()
    coord.set_desired_charging.assert_called_once_with("EV1", True)
    coord.set_charging_expectation.assert_called_once_with(
        "EV1",
        True,
        hold_for=90.0,
    )


@pytest.mark.asyncio
async def test_evse_runtime_start_charging_sends_explicit_amps_when_already_charging(
    coordinator_factory,
) -> None:
    coord = coordinator_factory(serials=["EV1"])
    runtime = coord.evse_runtime
    coord.data = {
        "EV1": {
            "plugged": True,
            "connector_status": "CHARGING",
            "charging": True,
            "charge_mode_pref": "MANUAL_CHARGING",
        }
    }
    coord.require_plugged = MagicMock()
    coord.pick_start_amps = MagicMock(return_value=24)
    coord.set_last_set_amps = MagicMock()
    coord.set_desired_charging = MagicMock()
    coord.set_charging_expectation = MagicMock()
    coord.kick_fast = MagicMock()
    coord.async_start_streaming = AsyncMock()
    coord.async_request_refresh = AsyncMock()
    coord.client.start_charging = AsyncMock(side_effect=_accept_level_start)

    await runtime.async_start_charging("EV1", requested_amps=24)

    coord.client.start_charging.assert_awaited_once_with(
        "EV1",
        24,
        1,
        include_level=True,
        strict_preference=True,
        on_dispatch=ANY,
    )
    coord.set_last_set_amps.assert_called_once_with("EV1", 24)


@pytest.mark.asyncio
async def test_evse_runtime_start_charging_invalid_level_falls_back_and_caches(
    coordinator_factory,
) -> None:
    coord = coordinator_factory(serials=["EV1"])
    runtime = coord.evse_runtime
    coord.data = {"EV1": {"plugged": True, "charge_mode_pref": "MANUAL_CHARGING"}}
    coord.pick_start_amps = MagicMock(return_value=28)
    coord.set_last_set_amps = MagicMock()
    coord.set_desired_charging = MagicMock()
    coord.set_charging_expectation = MagicMock()
    coord.kick_fast = MagicMock()
    coord.async_start_streaming = AsyncMock()
    coord.async_request_refresh = AsyncMock()
    coord.require_plugged = MagicMock()
    coord.client.start_charging = AsyncMock(
        side_effect=[
            _client_response_error(
                500,
                message='{"error":{"displayMessage":"Invalid charge level","code":"500"}}',
            ),
            {"status": "ok"},
        ]
    )

    await runtime.async_start_charging("EV1")

    assert coord.client.start_charging.await_args_list[0] == call(
        "EV1",
        28,
        1,
        include_level=True,
        strict_preference=False,
        on_dispatch=ANY,
    )
    assert coord.client.start_charging.await_args_list[1] == call(
        "EV1",
        28,
        1,
        include_level=False,
        strict_preference=True,
        on_dispatch=ANY,
    )
    assert coord._start_without_level_fallback == {"EV1": True}  # noqa: SLF001


@pytest.mark.asyncio
async def test_evse_runtime_start_charging_invalid_level_flag_falls_back(
    coordinator_factory,
) -> None:
    coord = coordinator_factory(serials=["EV1"])
    runtime = coord.evse_runtime
    coord.data = {"EV1": {"plugged": True, "charge_mode_pref": "MANUAL_CHARGING"}}
    coord.pick_start_amps = MagicMock(return_value=28)
    coord.set_last_set_amps = MagicMock()
    coord.set_desired_charging = MagicMock()
    coord.set_charging_expectation = MagicMock()
    coord.kick_fast = MagicMock()
    coord.async_start_streaming = AsyncMock()
    coord.async_request_refresh = AsyncMock()
    coord.require_plugged = MagicMock()
    invalid_level_error = _client_response_error(
        500,
        message="HTTP error from Enphase endpoint (status=500, body_length=61)",
    )
    invalid_level_error.enphase_invalid_charge_level = True
    coord.client.start_charging = AsyncMock(
        side_effect=[invalid_level_error, {"status": "ok"}]
    )

    await runtime.async_start_charging("EV1")

    assert coord.client.start_charging.await_args_list[1] == call(
        "EV1",
        28,
        1,
        include_level=False,
        strict_preference=True,
        on_dispatch=ANY,
    )
    assert coord._start_without_level_fallback == {"EV1": True}  # noqa: SLF001


@pytest.mark.asyncio
async def test_evse_runtime_start_charging_uses_cached_no_level_fallback(
    coordinator_factory,
) -> None:
    coord = coordinator_factory(serials=["EV1"])
    runtime = coord.evse_runtime
    coord.data = {"EV1": {"plugged": True, "charge_mode_pref": "MANUAL_CHARGING"}}
    coord.pick_start_amps = MagicMock(return_value=28)
    coord.set_last_set_amps = MagicMock()
    coord.set_desired_charging = MagicMock()
    coord.set_charging_expectation = MagicMock()
    coord.kick_fast = MagicMock()
    coord.async_start_streaming = AsyncMock()
    coord.async_request_refresh = AsyncMock()
    coord.require_plugged = MagicMock()
    coord._start_without_level_fallback = {"EV1": True}  # noqa: SLF001
    coord.client.start_charging = AsyncMock(return_value={"status": "ok"})

    await runtime.async_start_charging("EV1")

    coord.client.start_charging.assert_awaited_once_with(
        "EV1",
        28,
        1,
        include_level=False,
        strict_preference=True,
        on_dispatch=ANY,
    )
    assert coord._start_without_level_fallback == {"EV1": True}  # noqa: SLF001


@pytest.mark.asyncio
async def test_evse_runtime_explicit_start_clears_cached_no_level_fallback(
    coordinator_factory,
) -> None:
    coord = coordinator_factory(serials=["EV1"])
    runtime = coord.evse_runtime
    coord.data = {"EV1": {"plugged": True, "charge_mode_pref": "MANUAL_CHARGING"}}
    coord.pick_start_amps = MagicMock(return_value=24)
    coord.set_last_set_amps = MagicMock()
    coord.set_desired_charging = MagicMock()
    coord.set_charging_expectation = MagicMock()
    coord.kick_fast = MagicMock()
    coord.async_start_streaming = AsyncMock()
    coord.async_request_refresh = AsyncMock()
    coord.require_plugged = MagicMock()
    coord._start_without_level_fallback = {"EV1": True}  # noqa: SLF001
    coord.client.start_charging = AsyncMock(return_value={"status": "ok"})

    await runtime.async_start_charging("EV1", requested_amps=24)

    coord.client.start_charging.assert_awaited_once_with(
        "EV1",
        24,
        1,
        include_level=True,
        strict_preference=True,
        on_dispatch=ANY,
    )
    assert coord._start_without_level_fallback == {}  # noqa: SLF001


@pytest.mark.asyncio
async def test_evse_runtime_start_charging_translates_non_fallback_errors(
    coordinator_factory,
) -> None:
    coord = coordinator_factory(serials=["EV1"])
    runtime = coord.evse_runtime
    coord.data = {"EV1": {"plugged": True, "charge_mode_pref": "MANUAL_CHARGING"}}
    coord.pick_start_amps = MagicMock(return_value=28)
    coord.require_plugged = MagicMock()
    coord.client.start_charging = AsyncMock(
        side_effect=_client_response_error(
            500,
            message='{"error":{"displayMessage":"Backend unavailable","code":"500"}}',
        )
    )

    with pytest.raises(HomeAssistantError) as exc:
        await runtime.async_start_charging("EV1")
    assert exc.value.translation_key == "start_charging_rejected"
    assert exc.value.__cause__.status == 500

    coord.client.start_charging.assert_awaited_once_with(
        "EV1",
        28,
        1,
        include_level=True,
        strict_preference=False,
        on_dispatch=ANY,
    )


@pytest.mark.asyncio
async def test_evse_runtime_start_charging_maps_client_errors_to_validation(
    coordinator_factory,
) -> None:
    coord = coordinator_factory(serials=["EV1"])
    runtime = coord.evse_runtime
    coord.data = {"EV1": {"plugged": True, "charge_mode_pref": "MANUAL_CHARGING"}}
    coord.pick_start_amps = MagicMock(return_value=28)
    coord.require_plugged = MagicMock()
    coord.client.start_charging = AsyncMock(
        side_effect=_client_response_error(
            404,
            message="HTTP error from Enphase endpoint (status=404)",
        )
    )

    with pytest.raises(ServiceValidationError) as err:
        await runtime.async_start_charging("EV1")

    assert err.value.translation_key == "start_charging_rejected"
    assert err.value.translation_placeholders == {"status": "404"}
    coord.client.start_charging.assert_awaited_once_with(
        "EV1",
        28,
        1,
        include_level=True,
        strict_preference=False,
        on_dispatch=ANY,
    )


@pytest.mark.asyncio
async def test_evse_runtime_schedule_amp_restart_uses_coordinator_override(
    coordinator_factory, monkeypatch
) -> None:
    coord = coordinator_factory()
    runtime = coord.evse_runtime
    pending = asyncio.Future()
    coord._amp_restart_tasks["EV1"] = pending  # noqa: SLF001
    calls: list[tuple[str, float]] = []

    async def _fake_restart(sn: str, delay: float) -> None:
        calls.append((sn, delay))

    coord.__dict__["_async_restart_after_amp_change"] = _fake_restart
    tasks: list[asyncio.Task[None]] = []
    names: list[str | None] = []

    def _capture(coro, name=None):
        names.append(name)
        task = asyncio.create_task(coro)
        tasks.append(task)
        return task

    monkeypatch.setattr(coord.hass, "async_create_task", _capture)

    runtime.schedule_amp_restart("EV1", delay=12)

    assert pending.cancelled()
    await tasks[0]
    assert calls == [("EV1", 12)]
    assert names == ["enphase_ev_amp_restart_E...1"]


@pytest.mark.asyncio
async def test_evse_runtime_streaming_and_record_actual_paths(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    runtime = coord.evse_runtime
    coord.client.start_live_stream = AsyncMock(return_value={"duration_s": 30})
    coord.client.stop_live_stream = AsyncMock(return_value={"status": "ok"})
    coord.kick_fast = MagicMock()
    coord._schedule_stream_stop = MagicMock()  # noqa: SLF001

    await runtime.async_start_streaming(serial="EV1", expected_state=True)
    runtime.record_actual_charging("EV1", True)
    runtime.record_actual_charging("EV1", False)
    runtime.record_actual_charging("EV1", False)
    await runtime.async_stop_streaming(manual=True)

    coord.kick_fast.assert_called_with(FAST_TOGGLE_POLL_HOLD_S)
    coord._schedule_stream_stop.assert_called_once_with(force=True)
    assert runtime.streaming_active() is False


def test_evse_power_is_actively_charging_coerces_numeric_flags() -> None:
    assert evse_power_is_actively_charging(None, 1) is True
    assert evse_power_is_actively_charging(None, 0) is False


def test_evse_runtime_require_plugged_and_desired_state(coordinator_factory) -> None:
    coord = coordinator_factory()
    runtime = coord.evse_runtime
    coord.data = {"EV1": {"name": "Garage", "plugged": False}}

    with pytest.raises(ServiceValidationError):
        runtime.require_plugged("EV1")

    runtime.set_desired_charging("EV1", True)
    assert runtime.get_desired_charging("EV1") is True
    runtime.set_desired_charging("EV1", None)
    assert runtime.get_desired_charging("EV1") is None


def test_coordinator_evse_runtime_wrapper_delegation(coordinator_factory) -> None:
    coord = coordinator_factory()
    runtime = Mock()
    runtime.sum_session_energy.return_value = 1.5
    runtime.retained_session_history_days.return_value = {"2025-01-01"}
    runtime.prune_serial_runtime_state.return_value = {"EV1"}
    runtime.determine_polling_state.return_value = {"target": 60}
    runtime.streaming_active.return_value = True
    runtime.slow_interval_floor.return_value = 60
    runtime.get_desired_charging.return_value = True
    runtime.amp_limits.return_value = (10, 40)
    runtime.apply_amp_limits.return_value = 32
    runtime.pick_start_amps.return_value = 30
    runtime.resolve_charge_mode_pref.return_value = "GREEN_CHARGING"
    runtime.cached_charge_mode_preference.return_value = "GREEN_CHARGING"
    runtime.normalize_effective_charge_mode.return_value = "IDLE"
    runtime.charge_mode_start_preferences.return_value = ChargeModeStartPreferences()
    coord.evse_runtime = runtime

    assert coord._sum_session_energy([]) == 1.5  # noqa: SLF001
    assert coord._retained_session_history_days() == {"2025-01-01"}  # noqa: SLF001
    coord._set_session_history_cache_shim_entry("EV1", "2025-01-01", [])  # noqa: SLF001
    assert coord._prune_serial_runtime_state(["EV1"]) == {"EV1"}  # noqa: SLF001
    assert coord._determine_polling_state({}) == {"target": 60}  # noqa: SLF001
    assert coord._streaming_active() is True  # noqa: SLF001
    coord._clear_streaming_state()  # noqa: SLF001
    assert coord._slow_interval_floor() == 60  # noqa: SLF001
    assert coord.get_desired_charging("EV1") is True
    assert coord._amp_limits("EV1") == (10, 40)  # noqa: SLF001
    assert coord._apply_amp_limits("EV1", 50) == 32  # noqa: SLF001
    assert coord.pick_start_amps("EV1") == 30
    assert coord._resolve_charge_mode_pref("EV1") == "GREEN_CHARGING"  # noqa: SLF001
    assert (
        coord._cached_charge_mode_preference("EV1") == "GREEN_CHARGING"
    )  # noqa: SLF001
    assert coord._normalize_effective_charge_mode("idle") == "IDLE"  # noqa: SLF001
    assert (
        coord._charge_mode_start_preferences("EV1") == ChargeModeStartPreferences()
    )  # noqa: SLF001

    runtime.sum_session_energy.assert_called_once_with([])
    runtime.retained_session_history_days.assert_called_once_with(None)
    runtime.set_session_history_cache_shim_entry.assert_called_once_with(
        "EV1",
        "2025-01-01",
        [],
    )
    runtime.prune_serial_runtime_state.assert_called_once_with(["EV1"])
    runtime.determine_polling_state.assert_called_once_with({})
    runtime.streaming_active.assert_called_once_with()
    runtime.clear_streaming_state.assert_called_once_with()
    runtime.slow_interval_floor.assert_called_once_with()
    runtime.get_desired_charging.assert_called_once_with("EV1")
    runtime.amp_limits.assert_called_once_with("EV1")
    runtime.apply_amp_limits.assert_called_once_with("EV1", 50)
    runtime.pick_start_amps.assert_called_once_with("EV1", None, 32)
    runtime.resolve_charge_mode_pref.assert_called_once_with("EV1")
    runtime.cached_charge_mode_preference.assert_called_once_with("EV1", now=None)
    runtime.normalize_effective_charge_mode.assert_called_once_with("idle")
    runtime.charge_mode_start_preferences.assert_called_once_with("EV1")


@pytest.mark.parametrize("phase", ["stop", "delay", "start"])
async def test_amp_restart_cancellation_propagates(
    coordinator_factory, monkeypatch, phase
):
    """Cancellation at each await must stop the real restart sequence."""
    coord = coordinator_factory(serials=["EV1"])
    entered = asyncio.Event()
    stopped = asyncio.Event()

    async def blocked(*_args, **_kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    coord.async_stop_charging = AsyncMock(
        side_effect=blocked if phase == "stop" else None
    )
    coord.async_start_charging = AsyncMock(
        side_effect=blocked if phase == "start" else None
    )
    if phase == "delay":
        monkeypatch.setattr(
            "custom_components.enphase_ev.evse_runtime.asyncio",
            SimpleNamespace(**(vars(asyncio) | {"sleep": blocked})),
        )
    task = asyncio.create_task(
        coord.evse_runtime.async_restart_after_amp_change(
            "EV1", 30 if phase == "delay" else 0
        )
    )
    await asyncio.wait_for(entered.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 1)
    assert stopped.is_set()
    assert coord.async_start_charging.await_count == (1 if phase == "start" else 0)


async def test_replacing_amp_restart_cancels_old_sequence(
    coordinator_factory, monkeypatch
):
    """Only the replacement restart may send a start command."""
    coord = coordinator_factory(serials=["EV1"])
    sleeping = asyncio.Event()
    release = asyncio.Event()
    original_sleep = asyncio.sleep

    async def delay(_seconds):
        sleeping.set()
        await release.wait()

    coord.async_stop_charging = AsyncMock()
    coord.async_start_charging = AsyncMock()
    monkeypatch.setattr(
        "custom_components.enphase_ev.evse_runtime.asyncio",
        SimpleNamespace(**(vars(asyncio) | {"sleep": delay})),
    )
    coord.schedule_amp_restart("EV1", delay=30)
    old = coord._amp_restart_tasks["EV1"]
    await asyncio.wait_for(sleeping.wait(), 1)
    coord.schedule_amp_restart("EV1", delay=30)
    current = coord._amp_restart_tasks["EV1"]
    with pytest.raises(asyncio.CancelledError):
        await old
    assert coord._amp_restart_tasks["EV1"] is current
    coord.async_start_charging.assert_not_awaited()
    release.set()
    await asyncio.wait_for(current, 1)
    await original_sleep(0)
    coord.async_start_charging.assert_awaited_once_with("EV1")
    assert coord._amp_restart_tasks == {}


@pytest.mark.parametrize("command", ["start", "stop"])
@pytest.mark.parametrize("phase", ["stop", "delay"])
async def test_explicit_charging_intent_supersedes_amp_restart(
    coordinator_factory, monkeypatch, command, phase
):
    """New commands cancel the actual restart during either stop or delay."""
    coord = coordinator_factory(serials=["EV1"])
    coord.data = {"EV1": {"plugged": True, "charging": True}}
    coord.async_start_streaming = AsyncMock()
    coord.async_request_refresh = AsyncMock()
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def stop(_sn, *, on_dispatch):
        on_dispatch()
        calls.append("stop")
        if phase == "stop" and len(calls) == 1:
            entered.set()
            await release.wait()
        return {"status": "ok"}

    async def start(*_args, **_kwargs):
        calls.append("start")
        return {"status": "ok"}

    async def delay(_seconds):
        entered.set()
        await asyncio.Event().wait()

    coord.client.stop_charging = AsyncMock(side_effect=stop)
    coord.client.start_charging = AsyncMock(side_effect=start)
    monkeypatch.setattr(
        "custom_components.enphase_ev.evse_runtime.asyncio",
        SimpleNamespace(**(vars(asyncio) | {"sleep": delay})),
    )
    coord.schedule_amp_restart("EV1")
    restart = coord._amp_restart_tasks["EV1"]
    await asyncio.wait_for(entered.wait(), 1)
    latest = asyncio.create_task(getattr(coord, f"async_{command}_charging")("EV1"))
    await asyncio.sleep(0)
    if phase == "stop":
        assert not latest.done()
        release.set()
        await restart
    else:
        with pytest.raises(asyncio.CancelledError):
            await restart
    await latest
    assert calls == ["stop", command]
    assert coord.get_desired_charging("EV1") is (command == "start")
    assert coord._amp_restart_tasks == {}


@pytest.mark.parametrize("action", ["stop", "cleanup", "prune"])
async def test_amp_restart_rechecks_ownership_after_suppressed_cancellation(
    coordinator_factory, monkeypatch, action
):
    """A dependency suppressing cancellation cannot revive obsolete intent."""
    coord = coordinator_factory(serials=["EV1"])
    coord.data = {"EV1": {"plugged": True, "charging": False}}
    coord.client.stop_charging = AsyncMock(return_value={"status": "ok"})
    coord.client.start_charging = AsyncMock()
    coord.async_start_streaming = AsyncMock()
    coord.async_request_refresh = AsyncMock()
    entered = asyncio.Event()

    async def delay(_seconds):
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return

    monkeypatch.setattr(
        "custom_components.enphase_ev.evse_runtime.asyncio",
        SimpleNamespace(**(vars(asyncio) | {"sleep": delay})),
    )
    coord.schedule_amp_restart("EV1")
    restart = coord._amp_restart_tasks["EV1"]
    await asyncio.wait_for(entered.wait(), 1)
    if action == "cleanup":
        await coord.async_cleanup_runtime_state()
    elif action == "prune":
        coord._devices_inventory_ready = True
        # A retained charger must keep its pending intent until removal.
        coord.evse_runtime.prune_serial_runtime_state(["EV1"])
        assert coord._amp_restart_tasks["EV1"] is restart
        coord.evse_runtime.prune_serial_runtime_state([])
    else:
        await coord.async_stop_charging("EV1")
    await asyncio.wait_for(restart, 1)
    coord.client.start_charging.assert_not_awaited()
    assert coord.get_desired_charging("EV1") is not True
    assert coord.evse_runtime._amp_restart_intents == {}


async def test_explicit_stop_clears_completed_amp_restart(coordinator_factory):
    """A finished task awaiting its cleanup callback is safe to discard."""
    coord = coordinator_factory(serials=["EV1"])
    coord.client.stop_charging = AsyncMock()
    coord.async_start_streaming = AsyncMock()
    coord.async_request_refresh = AsyncMock()
    completed = asyncio.create_task(asyncio.sleep(0))
    await completed
    coord._amp_restart_tasks["EV1"] = completed
    await coord.async_stop_charging("EV1")
    assert coord._amp_restart_tasks == {}


async def test_amp_restart_preserves_command_token_for_same_intent_retry(
    coordinator_factory, monkeypatch
):
    """Internal stops/starts must not invalidate a later amp edit's valid token."""
    coord = coordinator_factory(serials=["EV1"])
    coord.data = {"EV1": {"plugged": True, "charging": False}}
    coord.client.stop_charging = AsyncMock(return_value={"status": "ok"})
    coord.client.start_charging = AsyncMock(return_value={"status": "ok"})
    coord.async_start_streaming = AsyncMock()
    coord.async_request_refresh = AsyncMock()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def delay(_seconds):
        entered.set()
        await release.wait()

    monkeypatch.setattr(
        "custom_components.enphase_ev.evse_runtime.asyncio",
        SimpleNamespace(**(vars(asyncio) | {"sleep": delay})),
    )
    token = coord.charging_command_token("EV1")
    coord.schedule_amp_restart("EV1", expected_token=token)
    original = coord._amp_restart_tasks["EV1"]
    await asyncio.wait_for(entered.wait(), 1)
    assert coord.charging_command_token("EV1") is token
    coord.set_last_set_amps("EV1", 24)
    coord.schedule_amp_restart("EV1", expected_token=token)
    replacement = coord._amp_restart_tasks["EV1"]
    with pytest.raises(asyncio.CancelledError):
        await original
    release.set()
    await asyncio.wait_for(replacement, 1)

    assert coord.client.stop_charging.await_count == 2
    coord.client.start_charging.assert_awaited_once()
    assert coord.client.start_charging.await_args.args[:2] == ("EV1", 24)
    assert coord.charging_command_token("EV1") is token


async def test_removed_charger_rejects_deferred_amp_restart_without_affecting_retained(
    coordinator_factory,
):
    """Inventory pruning invalidates deferred writes only for retired chargers."""
    coord = coordinator_factory(serials=["EV1", "EV2"])
    coord._devices_inventory_ready = True
    coord.data = {
        "EV1": {"plugged": True, "charging": False},
        "EV2": {"plugged": True, "charging": False},
    }
    coord.client.stop_charging = AsyncMock(return_value={"status": "ok"})
    coord.client.start_charging = AsyncMock(return_value={"status": "ok"})
    coord.async_start_streaming = AsyncMock()
    coord.async_request_refresh = AsyncMock()
    removed_token = coord.charging_command_token("EV1")
    retained_token = coord.charging_command_token("EV2")

    coord.evse_runtime.prune_serial_runtime_state(["EV2"])
    coord.schedule_amp_restart("EV1", delay=0, expected_token=removed_token)

    assert coord._amp_restart_tasks == {}
    coord.client.stop_charging.assert_not_awaited()
    coord.client.start_charging.assert_not_awaited()
    assert coord.charging_command_token("EV2") is retained_token

    coord.schedule_amp_restart("EV2", delay=0, expected_token=retained_token)
    await coord._amp_restart_tasks["EV2"]

    coord.client.stop_charging.assert_awaited_once_with("EV2", on_dispatch=ANY)
    coord.client.start_charging.assert_awaited_once()
    assert coord.client.start_charging.await_args.args[0] == "EV2"
    assert coord.charging_command_token("EV2") is retained_token


@pytest.mark.parametrize("older", ["start", "stop"])
@pytest.mark.parametrize("phase", ["cloud", "streaming", "mode"])
async def test_newer_command_waits_for_inflight_io_and_owns_side_effects(
    coordinator_factory, older, phase
):
    """Newer intent sends last and stale completion cannot republish its state."""
    coord = coordinator_factory(serials=["EV1"])
    coord.data = {"EV1": {"plugged": True, "charging": older == "stop"}}
    coord._charge_mode_start_preferences = lambda _sn: ChargeModeStartPreferences(
        enforce_mode="SCHEDULED_CHARGING"
    )
    entered = asyncio.Event()
    release = asyncio.Event()
    cloud_order = []

    async def cloud(command, *_args, **_kwargs):
        if phase == "cloud" and command == older:
            entered.set()
            await release.wait()
        cloud_order.append(command)
        return {"status": "ok"}

    async def followup(*_args, **_kwargs):
        if not entered.is_set():
            entered.set()
            await release.wait()

    async def start(*args, **kwargs):
        return await cloud("start", *args, **kwargs)

    async def stop(*args, **kwargs):
        return await cloud("stop", *args, **kwargs)

    coord.client.start_charging = AsyncMock(side_effect=start)
    coord.client.stop_charging = AsyncMock(side_effect=stop)
    coord.async_start_streaming = AsyncMock(
        side_effect=followup if phase == "streaming" else None
    )
    coord._ensure_charge_mode = AsyncMock(
        side_effect=followup if phase == "mode" else None
    )
    coord.async_request_refresh = AsyncMock()
    first = asyncio.create_task(getattr(coord, f"async_{older}_charging")("EV1"))
    await asyncio.wait_for(entered.wait(), 1)
    newer = "stop" if older == "start" else "start"
    latest = asyncio.create_task(getattr(coord, f"async_{newer}_charging")("EV1"))
    await asyncio.sleep(0)
    assert not latest.done()
    release.set()
    assert await first == {"status": "superseded"}
    await latest
    assert cloud_order == [older, newer]
    assert coord.get_desired_charging("EV1") is (newer == "start")
    assert coord.evse_runtime.state._pending_charging["EV1"][0] is (newer == "start")
    coord.async_request_refresh.assert_awaited_once()


@pytest.mark.parametrize("automatic", [False, True])
async def test_newer_stop_prevents_start_fallback_retry(coordinator_factory, automatic):
    """A failed old Start must never retry after Stop takes ownership."""
    coord = coordinator_factory(serials=["EV1"])
    coord.client.charge_mode = AsyncMock(return_value="MANUAL_CHARGING")
    coord.evse_runtime.set_charge_mode_cache("EV1", "MANUAL_CHARGING")
    coord.data = {"EV1": {"plugged": True, "charging": False}}
    coord.set_desired_charging("EV1", True)
    coord.evse_runtime.charge_mode_start_preferences = (
        lambda _sn: ChargeModeStartPreferences(include_level=True)
    )
    coord.async_start_streaming = AsyncMock()
    coord.async_request_refresh = AsyncMock()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def start(*_args, **_kwargs):
        entered.set()
        await release.wait()
        raise _client_response_error(500, message="invalid charge level")

    coord.client.start_charging = AsyncMock(side_effect=start)
    coord.client.stop_charging = AsyncMock(return_value={"status": "ok"})
    first = asyncio.create_task(
        coord.evse_runtime.async_auto_resume("EV1")
        if automatic
        else coord.async_start_charging("EV1")
    )
    await asyncio.wait_for(entered.wait(), 1)
    latest = asyncio.create_task(coord.async_stop_charging("EV1"))
    await asyncio.sleep(0)
    coord.client.stop_charging.assert_not_awaited()
    release.set()
    await first
    await latest
    coord.client.start_charging.assert_awaited_once()
    coord.client.stop_charging.assert_awaited_once()
    assert coord.get_desired_charging("EV1") is False
    assert coord.evse_runtime.state._pending_charging["EV1"][0] is False


async def test_amp_restart_starts_despite_stale_charging_telemetry(coordinator_factory):
    coord = coordinator_factory(serials=["EV1"])
    coord.data = {"EV1": {"plugged": True, "charging": True}}
    coord.client.stop_charging = AsyncMock(return_value={"status": "ok"})
    coord.client.start_charging = AsyncMock(return_value={"status": "ok"})
    coord.async_start_streaming = AsyncMock()
    coord.async_request_refresh = AsyncMock()
    coord.schedule_amp_restart("EV1", delay=0)
    await coord._amp_restart_tasks["EV1"]
    coord.client.stop_charging.assert_awaited_once_with("EV1", on_dispatch=ANY)
    coord.client.start_charging.assert_awaited_once()


@pytest.mark.parametrize("queued", ["start", "stop", "auto_resume"])
async def test_newer_intent_supersedes_queued_command(coordinator_factory, queued):
    """A queued operation rechecks intent only after acquiring its own lock."""
    coord = coordinator_factory(serials=["EV1"])
    coord.data = {"EV1": {"plugged": True, "charging": False}}
    coord.evse_runtime.set_charge_mode_cache("EV1", "MANUAL_CHARGING")
    coord.set_desired_charging("EV1", True)
    coord.client.start_charging = AsyncMock(return_value={"status": "ok"})
    coord.client.stop_charging = AsyncMock(return_value={"status": "ok"})
    coord.async_start_streaming = AsyncMock()
    coord.async_request_refresh = AsyncMock()
    lock = coord.evse_runtime._charging_command_lock("EV1")
    await lock.acquire()
    first = asyncio.create_task(
        coord.evse_runtime.async_auto_resume("EV1")
        if queued == "auto_resume"
        else getattr(coord, f"async_{queued}_charging")("EV1")
    )
    await asyncio.sleep(0)
    latest = asyncio.create_task(coord.async_stop_charging("EV1"))
    await asyncio.sleep(0)
    lock.release()
    await first
    await latest
    coord.client.start_charging.assert_not_awaited()
    coord.client.stop_charging.assert_awaited_once()
    assert coord.get_desired_charging("EV1") is False
    # Even without a changed token, the stopped intent must prevent auto-resume.
    await coord.evse_runtime.async_auto_resume("EV1")
    coord.client.start_charging.assert_not_awaited()


async def test_cancelled_waiter_keeps_other_command_lock_and_other_chargers_free(
    coordinator_factory,
):
    coord = coordinator_factory(serials=["EV1", "EV2"])
    coord.data = {sn: {"plugged": True, "charging": False} for sn in ["EV1", "EV2"]}
    coord.client.stop_charging = AsyncMock(return_value={"status": "ok"})
    coord.async_start_streaming = AsyncMock()
    coord.async_request_refresh = AsyncMock()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def start(*_args, **_kwargs):
        entered.set()
        await release.wait()
        return {"status": "ok"}

    coord.client.start_charging = AsyncMock(side_effect=start)
    owner = asyncio.create_task(coord.async_start_charging("EV1"))
    await asyncio.wait_for(entered.wait(), 1)
    waiting = asyncio.create_task(coord.async_stop_charging("EV1"))
    await asyncio.sleep(0)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    assert coord.evse_runtime._charging_command_lock("EV1").locked()
    await asyncio.wait_for(coord.async_stop_charging("EV2"), 1)
    coord.client.stop_charging.assert_awaited_once_with("EV2", on_dispatch=ANY)
    release.set()
    await owner
    assert not coord.evse_runtime._charging_command_lock("EV1").locked()


@pytest.mark.parametrize("cached_reload", [False, True])
@pytest.mark.parametrize("manual_confirmed", [False, True])
async def test_auto_resume_requires_new_mode_after_scheduled_cache_loss(
    coordinator_factory, hass, cached_reload, manual_confirmed
):
    coord = coordinator_factory()
    coord.client.charge_mode = AsyncMock(
        return_value="MANUAL_CHARGING" if manual_confirmed else None
    )
    serial = RANDOM_SERIAL
    runtime = coord.evse_runtime
    coord.data[serial].update(
        plugged=True,
        charging=False,
        connector_status="SUSPENDED_EVSE",
        charge_mode="IDLE",
    )
    if cached_reload:
        coord.begin_cached_reload(None)
        confirm_cached_reload_chargers(coord, serial)
        coord.data[serial]["charge_mode_pref"] = "SCHEDULED_CHARGING"
    else:
        runtime._cache_scheduler_charge_mode(
            serial,
            "SCHEDULED_CHARGING",
            time.monotonic() - CHARGE_MODE_CACHE_TTL - 1,
        )
    if manual_confirmed:
        observed = datetime.now(UTC)
        runtime.record_charge_mode_status(
            serial, ("MANUAL_CHARGING",), observed, sampled_at=observed
        )
    coord.set_desired_charging(serial, True)
    coord.client.start_charging = AsyncMock(return_value={"status": "ok"})
    coord.async_request_refresh = AsyncMock()

    coord._sync_desired_charging(coord.data)
    await hass.async_block_till_done()

    if manual_confirmed:
        coord.client.start_charging.assert_awaited_once()
    else:
        await runtime.async_auto_resume(serial)
        coord.client.start_charging.assert_not_awaited()


async def test_queued_auto_resume_rechecks_scheduled_charging(coordinator_factory):
    coord = coordinator_factory()
    serial = RANDOM_SERIAL
    coord.data[serial].update(
        plugged=True,
        charging=False,
        connector_status="SUSPENDED_EVSE",
        charge_mode_pref="MANUAL_CHARGING",
    )
    coord.set_desired_charging(serial, True)
    coord.client.start_charging = AsyncMock(return_value={"status": "ok"})
    coord.async_request_refresh = AsyncMock()
    coord._ensure_charge_mode = AsyncMock()
    runtime = coord.evse_runtime
    runtime.set_charge_mode_cache(serial, "MANUAL_CHARGING")

    async with runtime._charging_command_lock(serial):
        coord._sync_desired_charging(coord.data)
        resume = coord._auto_resume_tasks[serial]
        await asyncio.sleep(0)
        runtime.set_charge_mode_cache(serial, "SCHEDULED_CHARGING")

    await resume

    coord.client.start_charging.assert_not_awaited()
    coord._ensure_charge_mode.assert_not_awaited()


async def test_new_charger_status_invalidates_auto_resume_waiting_for_lock(
    coordinator_factory,
):
    coord = coordinator_factory()
    serial = RANDOM_SERIAL
    runtime = coord.evse_runtime
    coord.data[serial].update(
        plugged=True, charging=False, connector_status="SUSPENDED_EVSE"
    )
    coord.set_desired_charging(serial, True)
    runtime.set_charge_mode_cache(serial, "MANUAL_CHARGING")
    coord.client.charge_mode = AsyncMock(return_value="MANUAL_CHARGING")
    coord.client.start_charging = AsyncMock(return_value={"status": "ok"})

    async with runtime._charging_command_lock(serial):
        coord._sync_desired_charging(coord.data)
        resume = coord._auto_resume_tasks[serial]
        await asyncio.sleep(0)
        runtime.record_auto_resume_status(
            [
                {
                    "sn": serial,
                    "mode": 0,
                    "pluggedIn": False,
                    "connectorStatusType": "AVAILABLE",
                }
            ],
            authoritative=True,
        )
        coord.data[serial].update(plugged=False, connector_status="AVAILABLE")

    await resume

    coord.client.charge_mode.assert_not_awaited()
    coord.client.start_charging.assert_not_awaited()


@pytest.mark.parametrize(
    ("next_report_offset", "partial", "can_resume"),
    [
        (-1, False, False),
        (0, False, False),
        (None, False, False),
        (999, False, False),
        (1, True, False),
        (1, False, True),
    ],
)
async def test_auto_resume_keeps_current_managed_suspension(
    coordinator_factory, next_report_offset, partial, can_resume
):
    coord = coordinator_factory()
    serial = RANDOM_SERIAL
    runtime = coord.evse_runtime
    coord.data[serial]["plugged"] = True
    coord.set_desired_charging(serial, True)
    runtime.set_charge_mode_cache(serial, "MANUAL_CHARGING")
    coord.client.charge_mode = AsyncMock(return_value="MANUAL_CHARGING")
    coord.client.start_charging = AsyncMock(return_value={"status": "ok"})
    coord.async_request_refresh = AsyncMock()
    reported = dt_util.utcnow() - timedelta(seconds=10)
    charger = {"sn": serial, "mode": 0, "lst_rpt_at": reported.isoformat()}
    runtime.record_auto_resume_status(
        [{**charger, "connectors": [{"connectorStatusReason": "INSUFFICIENT_SOLAR"}]}],
        authoritative=True,
    )
    next_sample = (
        (reported + timedelta(seconds=next_report_offset)).isoformat()
        if next_report_offset is not None
        else None
    )
    runtime.record_auto_resume_status(
        [{**charger, "lst_rpt_at": next_sample}],
        authoritative=not partial,
    )

    await runtime.async_auto_resume(serial)

    assert coord.client.charge_mode.await_count == int(can_resume)
    assert coord.client.start_charging.await_count == int(can_resume)


@pytest.mark.parametrize(
    "window", ["active", "ended", "ends_after_first_report", "second_window_active"]
)
async def test_auto_resume_ignores_only_ended_native_window(
    coordinator_factory, monkeypatch, window
):
    coord = coordinator_factory()
    serial = RANDOM_SERIAL
    runtime = coord.evse_runtime
    coord.data[serial]["plugged"] = True
    coord.set_desired_charging(serial, True)
    runtime.set_charge_mode_cache(serial, "MANUAL_CHARGING")
    coord.client.charge_mode = AsyncMock(return_value="MANUAL_CHARGING")
    coord.client.start_charging = AsyncMock(return_value={"status": "ok"})
    coord.async_request_refresh = AsyncMock()

    reported = dt_util.utcnow() - timedelta(seconds=10)
    ends_at = reported + timedelta(minutes=-10 if window == "ended" else 10)
    slot = {"type": "greencharging", "endTime": ends_at.timestamp()}
    info = (
        [None, {"type": "greencharging", "endTime": reported.timestamp()}, slot]
        if window == "second_window_active"
        else slot
    )
    charger = {
        "sn": serial,
        "mode": 0,
        "lst_rpt_at": reported.isoformat(),
        "connectorStatusType": "SUSPENDED_EVSE",
        "sch_d": {"status": 1, "info": info},
    }
    runtime.record_auto_resume_status([charger], authoritative=True)
    if window == "ends_after_first_report":
        await runtime.async_auto_resume(serial)
        coord.client.start_charging.assert_not_awaited()
        monkeypatch.setattr(dt_util, "utcnow", lambda: ends_at + timedelta(seconds=1))
        runtime.record_auto_resume_status([charger], authoritative=True)

    await runtime.async_auto_resume(serial)

    window_ended = window in {"ended", "ends_after_first_report"}
    assert coord.client.charge_mode.await_count == int(window_ended)
    assert coord.client.start_charging.await_count == int(window_ended)


@pytest.mark.parametrize("new_partial_window", [False, True])
async def test_auto_resume_verifies_manual_despite_older_scheduled_preference(
    coordinator_factory, new_partial_window
):
    coord = coordinator_factory()
    serial = RANDOM_SERIAL
    runtime = coord.evse_runtime
    coord.data[serial]["plugged"] = True
    coord.set_desired_charging(serial, True)
    coord.client.charge_mode = AsyncMock(return_value="MANUAL_CHARGING")
    coord.client.start_charging = AsyncMock(return_value={"status": "ok"})
    coord.async_request_refresh = AsyncMock()

    reported = dt_util.utcnow() - timedelta(seconds=10)
    runtime.record_auto_resume_status(
        [
            {
                "sn": serial,
                "mode": 0,
                "chargeMode": "SCHEDULED_CHARGING",
                "status_reported_at": reported.isoformat(),
            }
        ],
        authoritative=True,
    )
    await runtime.async_auto_resume(serial)
    coord.client.start_charging.assert_not_awaited()

    runtime.set_charge_mode_cache(serial, "MANUAL_CHARGING")
    if new_partial_window:
        runtime.record_auto_resume_status(
            [
                {
                    "sn": serial,
                    "mode": 0,
                    "status_reported_at": dt_util.utcnow().isoformat(),
                    "connectorStatusType": "SUSPENDED_EVSE",
                    "sch_d": {
                        "status": 1,
                        "info": {
                            "type": "greencharging",
                            "endTime": reported.timestamp(),
                        },
                    },
                },
            ],
            authoritative=False,
        )
    await runtime.async_auto_resume(serial)

    coord.client.charge_mode.assert_awaited_once_with(serial)
    coord.client.start_charging.assert_awaited_once()


async def test_explicit_start_does_not_wait_for_auto_resume_verification(
    coordinator_factory,
):
    coord = coordinator_factory()
    serial = RANDOM_SERIAL
    coord.data[serial]["plugged"] = True
    coord.set_desired_charging(serial, True)
    coord.evse_runtime.set_charge_mode_cache(serial, "MANUAL_CHARGING")
    coord.client.start_charging = AsyncMock(return_value={"status": "ok"})
    coord.async_start_streaming = AsyncMock()
    coord.async_request_refresh = AsyncMock()
    started = asyncio.Event()
    release = asyncio.Event()

    async def read_mode(_serial):
        started.set()
        await release.wait()
        return "MANUAL_CHARGING"

    coord.client.charge_mode = AsyncMock(side_effect=read_mode)
    resume = asyncio.create_task(coord.evse_runtime.async_auto_resume(serial))
    try:
        await asyncio.wait_for(started.wait(), 5)
        assert await asyncio.wait_for(coord.async_start_charging(serial), 5) == {
            "status": "ok",
        }
        coord.client.start_charging.assert_awaited_once()
    finally:
        release.set()
        await resume
    coord.client.start_charging.assert_awaited_once()


async def test_auto_resume_rechecks_status_after_verifying_manual(coordinator_factory):
    coord = coordinator_factory()
    serial = RANDOM_SERIAL
    runtime = coord.evse_runtime
    coord.data[serial]["plugged"] = True
    coord.set_desired_charging(serial, True)
    coord.client.start_charging = AsyncMock()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def read_mode(_serial):
        entered.set()
        await release.wait()
        return "MANUAL_CHARGING"

    coord.client.charge_mode = AsyncMock(side_effect=read_mode)
    resume = asyncio.create_task(runtime.async_auto_resume(serial))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        async with asyncio.timeout(5), runtime._charging_command_lock(serial):
            release.set()
            await asyncio.sleep(0)
            assert runtime.cached_charge_mode_preference(serial) == "MANUAL_CHARGING"
            assert not resume.done()
            runtime.record_auto_resume_status(
                [{"sn": serial, "connectorStatusType": "AVAILABLE"}],
                authoritative=True,
            )
            coord.data[serial].update(plugged=False, connector_status="AVAILABLE")
    finally:
        release.set()
        await resume

    coord.client.start_charging.assert_not_awaited()


@pytest.mark.parametrize("superseded", [False, True])
async def test_auto_resume_rechecks_admission_after_scheduler_read(
    coordinator_factory, superseded
):
    coord = coordinator_factory()
    serial = RANDOM_SERIAL
    runtime = coord.evse_runtime
    coord.data[serial]["plugged"] = True
    runtime.set_charge_mode_cache(serial, "MANUAL_CHARGING")
    coord.client.start_charging = AsyncMock()

    async def read_mode(_serial):
        if superseded:
            runtime._begin_charging_command(serial)
        else:
            runtime.record_auto_resume_status(
                [{"sn": serial, "mode": "SCHEDULED_CHARGING"}], authoritative=True
            )
            runtime.record_auto_resume_status([{"sn": serial}], authoritative=True)
        return "MANUAL_CHARGING"

    coord.client.charge_mode = AsyncMock(side_effect=read_mode)
    await runtime.async_auto_resume(serial)

    coord.client.charge_mode.assert_awaited_once_with(serial)
    coord.client.start_charging.assert_not_awaited()


async def test_scheduler_backoff_blocks_auto_resume_and_preserves_explicit_start(
    coordinator_factory,
):
    coord = coordinator_factory()
    serial = RANDOM_SERIAL
    runtime = coord.evse_runtime
    coord.data[serial]["plugged"] = True
    runtime.set_charge_mode_cache(serial, "MANUAL_CHARGING")
    coord.note_scheduler_unavailable("Scheduler unavailable")
    coord.client.charge_mode = AsyncMock(return_value="MANUAL_CHARGING")
    coord.client.start_charging = AsyncMock(return_value={"status": "ok"})
    coord.async_start_streaming = AsyncMock()
    coord.async_request_refresh = AsyncMock()

    await runtime.async_auto_resume(serial)
    coord.client.charge_mode.assert_not_awaited()
    coord.client.start_charging.assert_not_awaited()

    assert await coord.async_start_charging(serial) == {"status": "ok"}
    coord.client.start_charging.assert_awaited_once()
    coord.client.charge_mode.assert_not_awaited()


async def test_auto_resume_transport_failure_does_not_publish_charging(
    coordinator_factory,
):
    coord = coordinator_factory()
    serial = RANDOM_SERIAL
    runtime = coord.evse_runtime
    coord.data[serial]["plugged"] = True
    runtime.set_charge_mode_cache(serial, "MANUAL_CHARGING")
    coord.client.charge_mode = AsyncMock(return_value="MANUAL_CHARGING")
    coord.client.start_charging = AsyncMock(side_effect=RuntimeError("offline"))
    coord.async_request_refresh = AsyncMock()

    await runtime.async_auto_resume(serial)

    coord.client.start_charging.assert_awaited_once()
    coord.async_request_refresh.assert_not_awaited()


async def test_auto_resume_reads_manual_when_an_old_scheduler_cache_expires(
    coordinator_factory,
):
    coord = coordinator_factory()
    serial = RANDOM_SERIAL
    runtime = coord.evse_runtime
    coord.data[serial]["plugged"] = True
    runtime._cache_scheduler_charge_mode(
        serial, "MANUAL_CHARGING", time.monotonic() - CHARGE_MODE_CACHE_TTL - 1
    )
    runtime.record_charge_mode_status(serial, ("MANUAL_CHARGING",), dt_util.utcnow())
    assert runtime.latest_charge_mode_readback(serial, observed_only=True) is None
    coord.client.charge_mode = AsyncMock(return_value="MANUAL_CHARGING")
    coord.client.start_charging = AsyncMock(return_value={"status": "ok"})
    coord.async_request_refresh = AsyncMock()

    await runtime.async_auto_resume(serial)

    coord.client.charge_mode.assert_awaited_once_with(serial)
    coord.client.start_charging.assert_awaited_once()


async def test_auto_resume_verifies_manual_after_solar_suspension_clears(
    coordinator_factory,
):
    coord = coordinator_factory()
    serial = RANDOM_SERIAL
    runtime = coord.evse_runtime
    coord.data[serial]["plugged"] = True
    runtime.set_charge_mode_cache(serial, "MANUAL_CHARGING")
    coord.client.charge_mode = AsyncMock(return_value="MANUAL_CHARGING")
    coord.client.start_charging = AsyncMock(return_value={"status": "ok"})
    coord.async_request_refresh = AsyncMock()
    runtime.record_auto_resume_status(
        [
            {
                "sn": serial,
                "connectors": [{"connectorStatusReason": "INSUFFICIENT_SOLAR"}],
            }
        ],
        authoritative=True,
    )
    runtime.record_auto_resume_status([{"sn": serial}], authoritative=False)

    await runtime.async_auto_resume(serial)
    coord.client.charge_mode.assert_not_awaited()
    coord.client.start_charging.assert_not_awaited()

    runtime.record_auto_resume_status([{"sn": serial}], authoritative=True)
    await runtime.async_auto_resume(serial)
    coord.client.charge_mode.assert_awaited_once_with(serial)
    coord.client.start_charging.assert_awaited_once()


async def test_auto_resume_verifies_manual_after_scheduled_confirmation_expires(
    coordinator_factory,
):
    coord = coordinator_factory()
    serial = RANDOM_SERIAL
    runtime = coord.evse_runtime
    coord.data[serial]["plugged"] = True
    runtime.set_charge_mode_cache(serial, "MANUAL_CHARGING")
    coord.client.set_charge_mode = AsyncMock(return_value={})
    coord.client.charge_mode = AsyncMock(return_value="SCHEDULED_CHARGING")
    coord.client.start_charging = AsyncMock(return_value={"status": "ok"})
    coord.async_request_refresh = AsyncMock()

    await runtime.async_set_charge_mode(serial, "SCHEDULED_CHARGING")
    await runtime.async_auto_resume(serial)
    coord.client.charge_mode.assert_not_awaited()

    expired = time.monotonic() - CHARGE_MODE_CONFIRMATION_FAST_S - 1
    runtime.state._charge_mode_pending[serial] = ("SCHEDULED_CHARGING", expired)
    await runtime.async_auto_resume(serial)
    coord.client.charge_mode.assert_awaited_once_with(serial)
    coord.client.start_charging.assert_not_awaited()

    runtime._cache_scheduler_charge_mode(serial, "SCHEDULED_CHARGING", expired)
    coord.client.charge_mode.return_value = "MANUAL_CHARGING"
    await runtime.async_auto_resume(serial)
    coord.client.start_charging.assert_awaited_once()


async def test_start_after_completed_stop_ignores_stale_charging_telemetry(
    coordinator_factory,
):
    coord = coordinator_factory(serials=["EV1"])
    coord.data = {"EV1": {"plugged": True, "charging": True}}
    coord.client.stop_charging = AsyncMock(return_value={"status": "ok"})
    coord.client.start_charging = AsyncMock(return_value={"status": "ok"})
    coord.async_start_streaming = AsyncMock()
    coord.async_request_refresh = AsyncMock()
    await coord.async_stop_charging("EV1")
    await coord.async_start_charging("EV1")
    coord.client.stop_charging.assert_awaited_once_with("EV1", on_dispatch=ANY)
    coord.client.start_charging.assert_awaited_once()
    assert coord.get_desired_charging("EV1") is True


async def test_pending_charge_mode_refresh_reads_scheduler_despite_embedded_mode(
    coordinator_factory,
):
    coord = coordinator_factory(serials=["EV1"])
    coord._has_successful_refresh = True
    coord.client.status = AsyncMock(
        return_value={
            "evChargerData": [
                {
                    "sn": "EV1",
                    "chargeMode": "MANUAL_CHARGING",
                    "connectors": [{}],
                    "session_d": {},
                }
            ]
        }
    )
    coord.client.charge_mode = AsyncMock(return_value="SCHEDULED_CHARGING")
    coord.client.set_charge_mode = AsyncMock()
    coord.async_request_refresh = AsyncMock()
    runtime = coord.evse_runtime
    runtime.set_charge_mode_cache("EV1", "MANUAL_CHARGING")
    await runtime.async_set_charge_mode("EV1", "SCHEDULED_CHARGING")
    result = await coord._async_update_data()
    coord.client.charge_mode.assert_awaited_once_with("EV1")
    assert result["EV1"]["charge_mode_pref"] == "SCHEDULED_CHARGING"
    assert not runtime.snapshot.pending_charge_modes


@pytest.mark.parametrize("offset_seconds", [None, -30, 0])
def test_lifetime_counter_with_unproven_clock_retains_restored_power(
    coordinator_factory, offset_seconds
):
    from datetime import timedelta
    from homeassistant.util import dt as dt_util
    from custom_components.enphase_ev.const import (
        EVSE_LIVE_POWER,
        EVSE_POWER_VALID_UNTIL,
        EVSE_RESTORED_POWER_UNTIL,
    )
    from custom_components.enphase_ev.evse_power import EvseLifetimeObservation

    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    sampled_at = dt_util.utcnow()
    deadline = sampled_at + timedelta(minutes=2)
    previous = {
        "actual_charging": True,
        "lifetime_kwh": 40.0,
        "derived_last_lifetime_kwh": 40.0,
        "derived_last_energy_ts": sampled_at.timestamp(),
        "derived_last_sample_ts": sampled_at.timestamp(),
        "derived_sampled_at_utc": sampled_at.isoformat(),
        "derived_power_w": 5400,
        "derived_power_method": "lifetime_energy_window",
        EVSE_RESTORED_POWER_UNTIL: deadline,
        EVSE_POWER_VALID_UNTIL: deadline,
    }
    coord.evse_runtime.restore_power_baseline({serial: previous})
    payload = {
        "lifetime_kwh": 40.2,
        "actual_charging": True,
        "sampled_at_ts": (sampled_at + timedelta(seconds=60)).timestamp(),
    }
    new_sample = (
        sampled_at + timedelta(seconds=offset_seconds)
        if offset_seconds is not None
        else None
    )
    coord.evse_runtime.apply_power_observation(
        serial,
        payload,
        previous,
        has_live_charging_state=True,
        lifetime=EvseLifetimeObservation(
            new_sample, sampled_at + timedelta(minutes=10)
        ),
    )

    assert payload["lifetime_kwh"] == 40.2
    assert payload["derived_power_w"] == 5400
    assert payload["derived_last_energy_ts"] == sampled_at.timestamp()
    assert payload["derived_last_sample_ts"] == sampled_at.timestamp()
    assert payload[EVSE_RESTORED_POWER_UNTIL] == deadline
    assert EVSE_LIVE_POWER not in payload


async def test_reload_settings_writes_enable_after_their_own_readbacks(
    coordinator_factory,
):
    import time
    from custom_components.enphase_ev.const import DEFAULT_CHARGE_LEVEL_SETTING
    from custom_components.enphase_ev.switch import GreenBatterySwitch

    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    coord.cached_reload = True
    confirm_cached_reload_chargers(coord, serial)
    coord.async_request_refresh = AsyncMock()
    coord.client.set_app_authentication = AsyncMock()
    coord.client.set_default_charge_level = AsyncMock(return_value={})
    coord.client.set_green_battery_setting = AsyncMock()

    runtime = coord.evse_runtime
    now = time.monotonic()
    runtime.state._auth_settings_cache[serial] = (False, None, True, False, now)
    runtime.state._charger_config_cache[serial] = (
        {DEFAULT_CHARGE_LEVEL_SETTING: 12},
        now,
    )
    runtime.state._green_battery_cache[serial] = (False, True, now)
    assert GreenBatterySwitch(coord, serial).available

    await runtime.async_set_app_authentication(serial, enabled=True)
    await runtime.async_set_default_charge_level(serial, 16)
    await runtime.async_set_green_battery_setting(serial, enabled=True)
    coord.client.set_app_authentication.assert_awaited_once_with(serial, enabled=True)
    coord.client.set_default_charge_level.assert_awaited_once_with(serial, 16)
    coord.client.set_green_battery_setting.assert_awaited_once_with(
        serial, enabled=True
    )


@pytest.mark.parametrize("status_has_timestamp", [False, True])
def test_live_idle_without_meter_sample_supersedes_restored_nonzero_power(
    coordinator_factory, status_has_timestamp
):
    from datetime import timedelta
    from homeassistant.util import dt as dt_util
    from custom_components.enphase_ev.const import (
        EVSE_LIVE_POWER,
        EVSE_RESTORED_POWER_UNTIL,
    )

    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    stamp = dt_util.utcnow()
    expiry = stamp + timedelta(minutes=1)
    previous = {
        "actual_charging": True,
        "derived_last_lifetime_kwh": 40.0,
        "derived_last_energy_ts": stamp.timestamp(),
        "derived_power_w": 5400,
        "derived_power_method": "lifetime_energy_window",
        EVSE_RESTORED_POWER_UNTIL: expiry,
    }
    coord.evse_runtime.restore_power_baseline({serial: previous})
    payload = {"actual_charging": False}
    if status_has_timestamp:
        payload["sampled_at_ts"] = (stamp + timedelta(seconds=30)).timestamp()
    coord.evse_runtime.apply_power_observation(
        serial,
        payload,
        previous,
        has_live_charging_state=True,
        lifetime=None,
        status_until=expiry,
    )
    assert payload["derived_power_w"] == 0
    assert payload["derived_power_method"] == "idle"
    assert payload["derived_last_energy_ts"] == stamp.timestamp()
    assert EVSE_RESTORED_POWER_UNTIL not in payload
    assert EVSE_LIVE_POWER in payload


def test_uncorroborated_status_preserves_restored_observed_idle(coordinator_factory):
    from datetime import timedelta
    from homeassistant.util import dt as dt_util
    from custom_components.enphase_ev.const import (
        EVSE_LIVE_POWER,
        EVSE_OBSERVED_IDLE,
        EVSE_RESTORED_POWER_UNTIL,
    )

    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    expiry = dt_util.utcnow() + timedelta(minutes=1)
    previous = {
        "derived_power_w": 0,
        "derived_power_method": "idle",
        EVSE_OBSERVED_IDLE: True,
        EVSE_RESTORED_POWER_UNTIL: expiry,
    }
    coord.evse_runtime.restore_power_baseline({serial: previous})
    payload = {}
    coord.evse_runtime.apply_power_observation(
        serial, payload, previous, has_live_charging_state=False, lifetime=None
    )
    assert payload[EVSE_RESTORED_POWER_UNTIL] == expiry
    assert payload[EVSE_OBSERVED_IDLE] is True
    assert EVSE_LIVE_POWER not in payload


async def test_reload_auto_resume_does_not_cache_a_level_it_did_not_send(
    coordinator_factory, monkeypatch
):
    coord = coordinator_factory()
    coord.client.charge_mode = AsyncMock(return_value="MANUAL_CHARGING")
    serial = coord.iter_serials()[0]
    coord.begin_cached_reload(None)
    confirm_cached_reload_chargers(coord, serial)

    coord.evse_runtime.set_charge_mode_cache(serial, "MANUAL_CHARGING")

    async def read_capability_during_start(*args, **kwargs):
        coord.data[serial].update(charging_amps_supported=True, charging_level=12)
        return {"status": "not_ready"}

    start = AsyncMock(side_effect=read_capability_during_start)
    monkeypatch.setattr(coord.client, "start_charging", start)
    await coord.evse_runtime.async_auto_resume(serial, {"plugged": True})
    assert start.await_args.kwargs["include_level"] is False
    assert start.await_args.kwargs["strict_preference"] is True
    assert serial not in coord.last_set_amps
    assert coord.pick_start_amps(serial) == 12


async def test_unconfirmed_amp_start_does_not_supersede_an_in_flight_stop(
    coordinator_factory, monkeypatch
):
    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    coord.begin_cached_reload(None)
    confirm_cached_reload_chargers(coord, serial)
    coord.set_desired_charging(serial, True)
    entered, release = asyncio.Event(), asyncio.Event()

    async def stop(_serial, *, on_dispatch):
        on_dispatch()
        entered.set()
        await release.wait()
        return {"status": "ok"}

    start = AsyncMock()
    monkeypatch.setattr(coord.client, "stop_charging", stop)
    monkeypatch.setattr(coord.client, "start_charging", start)
    monkeypatch.setattr(coord, "async_start_streaming", AsyncMock())
    monkeypatch.setattr(coord, "async_request_refresh", AsyncMock())
    stopping = asyncio.create_task(coord.async_stop_charging(serial))
    try:
        await asyncio.wait_for(entered.wait(), timeout=1)
        token = coord.charging_command_token(serial)
        with pytest.raises(ServiceValidationError):
            await coord.async_start_charging(serial, requested_amps=32)
        assert coord.charging_command_token(serial) is token
    finally:
        release.set()
        assert await stopping == {"status": "ok"}
    start.assert_not_called()
    assert coord.get_desired_charging(serial) is False


async def test_queued_start_rechecks_status_after_command_lock(
    coordinator_factory, monkeypatch
):
    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    coord.begin_cached_reload(None)
    confirm_cached_reload_chargers(coord, serial)
    start = AsyncMock()
    monkeypatch.setattr(coord.client, "start_charging", start)
    token = coord.charging_command_token(serial)

    async with coord.evse_runtime._charging_command_lock(serial):
        queued = asyncio.create_task(
            coord.async_start_charging(serial, allow_unplugged=True)
        )
        await asyncio.sleep(0)
        assert coord.charging_command_token(serial) is not token
        assert not queued.done()
        coord.evse_status_health.available = False

    with pytest.raises(ServiceValidationError):
        await queued
    start.assert_not_called()


async def test_start_fallback_rechecks_status_before_retry(
    coordinator_factory, monkeypatch
):
    coord = coordinator_factory()
    serial = coord.iter_serials()[0]

    async def reject_level(*args, **kwargs):
        coord.evse_status_health.available = False
        raise _client_response_error(500, message="invalid charge level")

    start = AsyncMock(side_effect=reject_level)
    monkeypatch.setattr(coord.client, "start_charging", start)
    with pytest.raises(ServiceValidationError):
        await coord.evse_runtime.async_issue_start_charging(
            serial, 16, ChargeModeStartPreferences(include_level=True)
        )
    start.assert_awaited_once()


async def test_explicit_start_amps_require_capability_at_the_dispatch_boundary(
    coordinator_factory, monkeypatch
):
    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    coord.begin_cached_reload(None)
    start = AsyncMock()
    monkeypatch.setattr(coord.client, "start_charging", start)

    with pytest.raises(ServiceValidationError):
        await coord.evse_runtime.async_issue_start_charging(
            serial,
            16,
            ChargeModeStartPreferences(include_level=True),
            requested_amps=16,
        )
    start.assert_not_awaited()


@asynccontextmanager
async def _serve_guarded_charger_requests(coord, monkeypatch, respond):
    from custom_components.enphase_ev.api_client import battery_surface, evse_surface
    from custom_components.enphase_ev.api_client.common import guarded_write_trace

    app = web.Application()
    app.router.add_route("*", "/{path:.*}", respond)
    async with (
        TestServer(app) as server,
        aiohttp.ClientSession(trace_configs=[guarded_write_trace()]) as session,
    ):
        with monkeypatch.context() as patch:
            patch.setattr(
                evse_surface, "BASE_URL", str(server.make_url("/")).rstrip("/")
            )
            patch.setattr(battery_surface, "BASE_URL", evse_surface.BASE_URL)
            patch.setattr(coord.client, "_guarded_read_session", session)
            patch.setattr(coord.client, "_s", session)
            yield


@pytest.mark.parametrize(
    "revoked",
    ["status", "status_expiry", "amp_capability", "command", "runtime", "auth_replay"],
)
@pytest.mark.usefixtures("loopback_sockets")
async def test_reload_start_transport_rechecks_authority_for_each_variant(
    coordinator_factory, monkeypatch, revoked
):
    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    coord.begin_cached_reload(None)
    confirm_cached_reload_chargers(coord, serial)
    coord.data[serial]["charging_amps_supported"] = True

    requests = []

    async def reject_variant(request):
        requests.append(await request.json())
        if revoked == "status":
            coord.evse_status_health.available = False
        elif revoked == "status_expiry":
            coord.data[serial][EVSE_STATUS_VALID_UNTIL] = dt_util.utcnow()
        elif revoked == "amp_capability":
            coord.data[serial]["charging_amps_supported"] = False
        elif revoked == "command":
            coord.evse_runtime._begin_charging_command(serial)
        elif revoked == "runtime":
            coord.mark_runtime_stopped()
        return web.json_response({}, status=401 if revoked == "auth_replay" else 405)

    async def reauthenticate():
        coord.evse_status_health.available = False
        return True

    refresh_auth = AsyncMock(side_effect=reauthenticate)
    monkeypatch.setattr(coord.client, "_reauth_cb", refresh_auth)
    async with _serve_guarded_charger_requests(coord, monkeypatch, reject_variant):
        if revoked in ("command", "runtime"):
            assert await coord.async_start_charging(serial, allow_unplugged=True) == {
                "status": "superseded"
            }
        else:
            with pytest.raises(ServiceValidationError):
                await coord.async_start_charging(serial, allow_unplugged=True)
    assert requests == [{"chargingLevel": 32, "connectorId": 1}]
    assert refresh_auth.await_count == int(revoked == "auth_replay")


@pytest.mark.parametrize("cached_reload", [False, True])
@pytest.mark.parametrize(
    ("mode", "confirmed"),
    [
        ("SCHEDULED_CHARGING", False),
        ("SCHEDULED_CHARGING", True),
        ("GREEN_CHARGING", False),
        ("SMART_CHARGING", False),
    ],
)
@pytest.mark.usefixtures("loopback_sockets")
async def test_auto_resume_rechecks_managed_mode_before_http_retry(
    coordinator_factory, monkeypatch, cached_reload, mode, confirmed
):
    coord = coordinator_factory()
    coord.client.charge_mode = AsyncMock(return_value="MANUAL_CHARGING")
    serial = RANDOM_SERIAL
    if cached_reload:
        coord.begin_cached_reload(None)
        confirm_cached_reload_chargers(coord, serial)
    coord.data[serial].update(
        plugged=True,
        charging_amps_supported=True,
        charge_mode_pref="MANUAL_CHARGING",
    )
    runtime = coord.evse_runtime
    runtime.set_charge_mode_cache(serial, "MANUAL_CHARGING")
    coord.set_desired_charging(serial, True)
    coord.client.set_charge_mode = AsyncMock(return_value={})
    coord.async_request_refresh = AsyncMock()
    requests = []

    async def reject_variant(request):
        requests.append(await request.json())
        if len(requests) == 1:
            if confirmed:
                runtime.set_charge_mode_cache(serial, mode)
            else:
                await runtime.async_set_charge_mode(serial, mode)
                assert runtime.resolve_charge_mode_pref(serial) == "MANUAL_CHARGING"
                coord.async_request_refresh.reset_mock()
            return web.json_response({}, status=405)
        return web.json_response({"status": "ok"})

    async with _serve_guarded_charger_requests(coord, monkeypatch, reject_variant):
        await runtime.async_auto_resume(serial)

    assert requests == [{"chargingLevel": 32, "connectorId": 1}]
    assert serial not in coord.last_set_amps
    coord.async_request_refresh.assert_not_awaited()


@pytest.mark.parametrize("malformed", [False, True])
@pytest.mark.parametrize("window_type", [None, "greencharging", "scheduled"])
@pytest.mark.usefixtures("loopback_sockets")
async def test_auto_resume_retry_observes_status_before_refresh_publication(
    coordinator_factory, monkeypatch, malformed, window_type
):
    coord = coordinator_factory()
    coord.client.charge_mode = AsyncMock(return_value="MANUAL_CHARGING")
    serial = RANDOM_SERIAL
    runtime = coord.evse_runtime
    coord.data[serial]["plugged"] = True
    runtime.set_charge_mode_cache(serial, "MANUAL_CHARGING")
    coord.set_desired_charging(serial, True)
    coord.async_request_refresh = AsyncMock()
    updated = {
        "sn": serial,
        "pluggedIn": True,
        "connectors": [{"connectorStatusType": "SUSPENDED_EVSE"}],
    }
    if window_type is not None:
        updated["mode"] = 0
        updated["sch_d"] = {"status": 1, "info": [{"type": window_type}]}
    else:
        updated["mode"] = "SCHEDULED_CHARGING"
    enriching = asyncio.Event()
    refresh = None
    requests = []

    async def hold_enrichment(_context):
        enriching.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(
        coord, "_async_run_post_status_refresh_pipeline", hold_enrichment
    )

    async def reject_variant(request):
        nonlocal refresh
        if request.path.endswith("/ev_chargers/status"):
            rows = [None, updated] if malformed else [updated]
            return web.json_response({"data": {"chargers": rows}})
        requests.append(await request.json())
        if len(requests) == 1:
            refresh = asyncio.create_task(coord._async_update_data())
            await asyncio.wait_for(enriching.wait(), 5)
            return web.json_response({}, status=405)
        return web.json_response({"status": "ok"})

    try:
        async with _serve_guarded_charger_requests(coord, monkeypatch, reject_variant):
            await runtime.async_auto_resume(serial)
    finally:
        if refresh is not None:
            refresh.cancel()
            await asyncio.gather(refresh, return_exceptions=True)

    assert enriching.is_set()
    assert requests == [{"chargingLevel": 32, "connectorId": 1}]
    assert "charge_mode" not in coord.data[serial]
    coord.async_request_refresh.assert_not_awaited()


@pytest.mark.parametrize("include_level", [False, True])
@pytest.mark.parametrize("cached_reload", [False, True])
@pytest.mark.usefixtures("loopback_sockets")
async def test_start_records_amps_only_for_an_accepted_level_variant(
    coordinator_factory, monkeypatch, include_level, cached_reload
):
    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    if cached_reload:
        coord.begin_cached_reload(None)
        confirm_cached_reload_chargers(coord, serial)
    coord.data[serial].update(
        charging_amps_supported=True,
        charge_mode_pref="MANUAL_CHARGING" if include_level else "SMART_CHARGING",
    )
    requests = []

    async def start(request):
        requests.append(await request.json() if request.can_read_body else {})
        return web.json_response({"status": "ok"})

    monkeypatch.setattr(coord, "async_start_streaming", AsyncMock())
    monkeypatch.setattr(coord, "async_request_refresh", AsyncMock())
    async with _serve_guarded_charger_requests(coord, monkeypatch, start):
        assert await coord.async_start_charging(serial, allow_unplugged=True) == {
            "status": "ok"
        }
    assert len(requests) == 1
    assert ("chargingLevel" in requests[0]) is include_level
    assert (serial in coord.last_set_amps) is include_level


@pytest.mark.parametrize(
    "state", ["outage", "retired", "expired", "expired_before_stop"]
)
@pytest.mark.usefixtures("loopback_sockets")
async def test_reload_stop_checks_target_authority_on_retry(
    coordinator_factory, monkeypatch, state
):
    from datetime import timedelta

    from homeassistant.util import dt as dt_util
    from custom_components.enphase_ev.const import EVSE_STATUS_VALID_UNTIL

    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    coord.begin_cached_reload(None)
    confirm_cached_reload_chargers(coord, serial)
    coord._devices_inventory_ready = True
    requests = []

    def expire_status():
        coord.data[serial][EVSE_STATUS_VALID_UNTIL] = dt_util.utcnow() - timedelta(
            seconds=1
        )

    async def stop(request):
        requests.append(request.method)
        if len(requests) == 1:
            if state == "retired":
                coord.evse_runtime.prune_serial_runtime_state(())
            elif state == "expired":
                expire_status()
            else:
                coord.evse_status_health.available = False
            return web.json_response({}, status=405)
        return web.json_response({"status": "ok"})

    monkeypatch.setattr(coord, "async_start_streaming", AsyncMock())
    monkeypatch.setattr(coord, "async_request_refresh", AsyncMock())
    async with _serve_guarded_charger_requests(coord, monkeypatch, stop):
        if state.startswith("expired"):
            if state == "expired_before_stop":
                expire_status()
            with pytest.raises(ServiceValidationError) as unavailable:
                await coord.async_stop_charging(serial)
            assert unavailable.value.translation_key == "charger_status_unavailable"
        else:
            result = await coord.async_stop_charging(serial)
            assert result == {"status": "ok" if state == "outage" else "superseded"}
    expected = ["PUT", "POST"] if state == "outage" else ["PUT"]
    assert requests == ([] if state == "expired_before_stop" else expected)


@pytest.mark.parametrize("control", ["app_auth", "default_level"])
@pytest.mark.parametrize("revoked", ["charger", "capability"])
@pytest.mark.usefixtures("loopback_sockets")
async def test_reload_config_write_rechecks_capability_on_auth_replay(
    coordinator_factory, monkeypatch, control, revoked
):
    from custom_components.enphase_ev.const import DEFAULT_CHARGE_LEVEL_SETTING

    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    coord.begin_cached_reload(None)
    confirm_cached_reload_chargers(coord, serial)
    runtime = coord.evse_runtime
    now = time.monotonic()
    runtime.state._auth_settings_cache[serial] = (False, None, True, False, now)
    runtime.state._charger_config_cache[serial] = (
        {DEFAULT_CHARGE_LEVEL_SETTING: 12},
        now,
    )
    sent = []

    async def reauthenticate():
        if revoked == "charger":
            coord.evse_runtime.confirm_reload_status(())
        elif control == "app_auth":
            runtime.state._auth_settings_cache.clear()
        else:
            runtime.state._charger_config_cache.clear()
        return True

    async def reject(request):
        sent.append(await request.json())
        return web.json_response({}, status=401)

    monkeypatch.setattr(coord.client, "_reauth_cb", reauthenticate)
    async with _serve_guarded_charger_requests(coord, monkeypatch, reject):
        with pytest.raises(ServiceValidationError):
            if control == "app_auth":
                await runtime.async_set_app_authentication(serial, enabled=True)
            else:
                await runtime.async_set_default_charge_level(serial, 16)
    expected = (
        {"key": "sessionAuthentication", "value": "enabled"}
        if control == "app_auth"
        else {"key": DEFAULT_CHARGE_LEVEL_SETTING, "value": 16}
    )
    assert sent == [[expected]]


@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.usefixtures("loopback_sockets")
async def test_stale_write_scope_does_not_block_charger_config_reads(
    coordinator_factory, monkeypatch, fallback
):
    from custom_components.enphase_ev.api_client.common import evse_write_dispatch_scope
    from custom_components.enphase_ev.const import DEFAULT_CHARGE_LEVEL_SETTING

    coord = coordinator_factory()
    target = coord.iter_serials()[0]
    other = "OTHER-CHARGER"
    requests = []

    def deny_stale_write():
        raise ServiceValidationError("Status expired")

    async def read_config(request):
        requests.append((request.method, request.path))
        if fallback and len(requests) == 1:
            return web.json_response({}, status=403)
        return web.json_response(
            {"data": [{"key": DEFAULT_CHARGE_LEVEL_SETTING, "value": 16}]}
        )

    monkeypatch.setattr(
        coord.client,
        "_control_request_headers",
        lambda headers: {**headers(), "Authorization": "Bearer synthetic"},
    )
    async with _serve_guarded_charger_requests(coord, monkeypatch, read_config):
        with evse_write_dispatch_scope(deny_stale_write):
            assert await coord.client.charger_config(
                other, [DEFAULT_CHARGE_LEVEL_SETTING]
            ) == [{"key": DEFAULT_CHARGE_LEVEL_SETTING, "value": 16}]
            with pytest.raises(ServiceValidationError, match="Status expired"):
                await coord.client.set_default_charge_level(target, 16)
    assert len(requests) == 1 + fallback
    assert all(
        method == "POST" and path.endswith(f"/{other}/ev_charger_config")
        for method, path in requests
    )


@pytest.mark.usefixtures("loopback_sockets")
async def test_reload_charge_mode_write_rechecks_status_after_preference_read(
    coordinator_factory, monkeypatch
):
    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    coord.begin_cached_reload(None)
    confirm_cached_reload_chargers(coord, serial)
    runtime = coord.evse_runtime
    runtime.set_charge_mode_cache(serial, "MANUAL_CHARGING")
    methods = []

    async def preference(request):
        methods.append(request.method)
        coord.evse_runtime.confirm_reload_status(())
        return web.json_response(
            {
                "data": {
                    "modes": {
                        "manualCharging": {
                            "chargingMode": "MANUAL_CHARGING",
                            "enabled": True,
                        },
                    }
                }
            }
        )

    async with _serve_guarded_charger_requests(coord, monkeypatch, preference):
        with pytest.raises(ServiceValidationError):
            await runtime.async_set_charge_mode(serial, "SCHEDULED_CHARGING")
    assert methods == ["GET"]


@pytest.mark.usefixtures("loopback_sockets")
async def test_reload_charge_mode_readback_stops_after_runtime_retires(
    coordinator_factory, monkeypatch
):
    from custom_components.enphase_ev.api_client import evse_surface

    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    coord.begin_cached_reload(None)
    confirm_cached_reload_chargers(coord, serial)
    runtime = coord.evse_runtime
    runtime.set_charge_mode_cache(serial, "MANUAL_CHARGING")
    methods = []

    async def preference(request):
        methods.append(request.method)
        if request.method == "PUT":
            return web.json_response({}, status=400)
        return web.json_response(
            {
                "data": {
                    "modes": {
                        "manualCharging": {
                            "chargingMode": "MANUAL_CHARGING",
                            "enabled": True,
                        },
                    }
                }
            }
        )

    async def retire_during_delay(_seconds):
        coord.mark_runtime_stopped()

    monkeypatch.setattr(
        evse_surface,
        "asyncio",
        SimpleNamespace(**(vars(asyncio) | {"sleep": retire_during_delay})),
    )
    async with _serve_guarded_charger_requests(coord, monkeypatch, preference):
        with pytest.raises(ServiceValidationError):
            await runtime.async_set_charge_mode(
                serial, "SCHEDULED_CHARGING", previous_mode="MANUAL_CHARGING"
            )
    assert methods == ["PUT", "GET"]


@pytest.mark.parametrize("failed", [False, True])
async def test_charge_mode_response_does_not_schedule_reads_after_retirement(
    coordinator_factory, monkeypatch, failed
):
    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    refresh = AsyncMock()
    cooldown = Mock()

    async def set_mode(*_args, **_kwargs):
        coord.mark_runtime_stopped()
        if failed:
            raise SchedulerUnavailable("down")

    monkeypatch.setattr(coord.client, "set_charge_mode", set_mode)
    monkeypatch.setattr(coord, "async_request_refresh", refresh)
    monkeypatch.setattr(coord, "note_scheduler_unavailable", cooldown)
    write = coord.evse_runtime.async_set_charge_mode(serial, "SCHEDULED_CHARGING")
    if failed:
        with pytest.raises(SchedulerUnavailable):
            await write
    else:
        await write
    cooldown.assert_not_called()
    refresh.assert_not_awaited()


@pytest.mark.usefixtures("loopback_sockets")
async def test_reload_ocpp_trigger_rechecks_charger_authority_on_replay(
    coordinator_factory, monkeypatch
):
    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    coord.begin_cached_reload(None)
    confirm_cached_reload_chargers(coord, serial)
    messages = []

    async def reauthenticate():
        coord.evse_runtime.confirm_reload_status(())
        return True

    async def trigger(request):
        messages.append(await request.json())
        return web.json_response({}, status=401)

    monkeypatch.setattr(coord.client, "_reauth_cb", reauthenticate)
    async with _serve_guarded_charger_requests(coord, monkeypatch, trigger):
        coord.evse_status_health.available = False
        with pytest.raises(ServiceValidationError):
            await coord.async_trigger_ocpp_message(serial, "StatusNotification")
        assert not messages
        coord.evse_status_health.available = True
        with pytest.raises(ServiceValidationError):
            await coord.async_trigger_ocpp_message(serial, "StatusNotification")
    assert messages == [{"requestedMessage": "StatusNotification"}]


@pytest.mark.usefixtures("loopback_sockets")
async def test_ocpp_acknowledgement_survives_retirement_without_refresh(
    coordinator_factory, monkeypatch
):
    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    coord.begin_cached_reload(None)
    confirm_cached_reload_chargers(coord, serial)
    refreshed = AsyncMock()
    monkeypatch.setattr(coord, "async_request_refresh", refreshed)

    async def trigger(_request):
        coord.mark_runtime_stopped()
        return web.json_response({"status": "accepted"})

    async with _serve_guarded_charger_requests(coord, monkeypatch, trigger):
        assert await coord.async_trigger_ocpp_message(serial, "StatusNotification") == {
            "status": "accepted"
        }
    refreshed.assert_not_awaited()


@pytest.mark.parametrize("command", ["start", "stop"])
@pytest.mark.usefixtures("loopback_sockets")
async def test_charging_acknowledgement_survives_retirement_without_followups(
    coordinator_factory, monkeypatch, command
):
    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    coord.begin_cached_reload(None)
    confirm_cached_reload_chargers(coord, serial)
    stream, refresh, desired = AsyncMock(), AsyncMock(), Mock()
    monkeypatch.setattr(coord, "async_start_streaming", stream)
    monkeypatch.setattr(coord, "async_request_refresh", refresh)
    monkeypatch.setattr(coord, "set_desired_charging", desired)

    async def acknowledge(_request):
        coord.mark_runtime_stopped()
        return web.json_response({"status": "accepted"})

    async with _serve_guarded_charger_requests(coord, monkeypatch, acknowledge):
        result = await getattr(coord, f"async_{command}_charging")(
            serial, allow_unplugged=True
        )
    assert result == {"status": "accepted"}
    stream.assert_not_awaited()
    refresh.assert_not_awaited()
    desired.assert_not_called()
    assert serial not in coord.last_set_amps


@pytest.mark.usefixtures("loopback_sockets")
async def test_reload_schedule_write_cannot_replay_after_schedule_sync_stops(
    coordinator_factory, monkeypatch
):
    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    coord.begin_cached_reload(None)
    confirm_cached_reload_chargers(coord, serial)
    sync = coord.schedule_sync
    from datetime import timedelta

    sync._schedule_confirmed_until[serial] = dt_util.utcnow() + timedelta(minutes=5)
    sync._slot_cache[serial] = {"first": {"id": "first", "enabled": True}}
    methods = []

    async def reauthenticate():
        await sync.async_stop()
        return True

    async def reject(request):
        methods.append(request.method)
        return web.json_response({}, status=401)

    monkeypatch.setattr(coord.client, "_reauth_cb", reauthenticate)
    async with _serve_guarded_charger_requests(coord, monkeypatch, reject):
        assert not await sync.async_set_slot_enabled(serial, "first", False)
    assert methods == ["PATCH"]


@pytest.mark.parametrize(
    ("control", "revoked"),
    [
        ("storm_guard", "charger"),
        ("storm_guard", "companion"),
        ("storm_guard", "site"),
        ("storm_guard", None),
        ("green_battery", "charger"),
        ("green_battery", "site"),
        ("green_battery", "companion"),
        ("green_battery", None),
    ],
)
@pytest.mark.usefixtures("loopback_sockets")
async def test_reload_battery_backed_charger_write_checks_status_after_xsrf_setup(
    coordinator_factory, monkeypatch, control, revoked
):
    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    coord.begin_cached_reload(None)
    confirm_cached_reload_chargers(coord, serial)
    coord._battery_user_is_owner = True
    coord._storm_guard_state = "enabled"
    coord._storm_evse_enabled = False
    coord.battery_runtime.ev_preferences.seen = True
    methods = []
    monkeypatch.setattr(coord, "async_refresh_storm_guard_profile", AsyncMock())
    monkeypatch.setattr(
        coord.battery_runtime,
        "async_ensure_battery_write_access_confirmed",
        AsyncMock(),
    )
    monkeypatch.setattr(
        coord.client,
        "battery_settings_details",
        AsyncMock(
            side_effect=lambda: {
                "data": {
                    "devices": {
                        "iqEvse": {
                            "useBatteryForEVSE": bool(methods),
                            "batteryLimit": 90,
                            "minBatteryLimit": 10,
                        }
                    }
                }
            }
        ),
    )

    async def prepare_xsrf(*args, **kwargs):
        if revoked == "charger":
            coord.evse_runtime.confirm_reload_status(())
        elif revoked == "site" and control == "storm_guard":
            coord._battery_user_is_owner = False
        elif revoked == "site":
            coord.battery_runtime.ev_preferences.observe_site_capabilities(
                {"isUseBatteryForEVSESupported": False}
            )
        elif revoked == "companion" and control == "storm_guard":
            coord._storm_guard_state = "disabled"
        elif revoked == "companion":
            coord.battery_runtime.ev_preferences.observe(
                {
                    "data": {
                        "devices": {
                            "iqEvse": {
                                "useBatteryForEVSE": False,
                                "batteryLimit": 75,
                                "minBatteryLimit": 10,
                            }
                        }
                    }
                }
            )

    async def write():
        if control == "storm_guard":
            await coord.async_set_storm_evse_enabled(True, serial=serial)
        else:
            await coord.evse_runtime.async_set_green_battery_setting(
                serial, enabled=True
            )

    async def accept(request):
        methods.append(request.method)
        return web.json_response(
            {"type": "iqevse-battery-preference", "data": {"message": "success"}}
        )

    xsrf = AsyncMock(side_effect=prepare_xsrf)
    monkeypatch.setattr(coord.client, "_acquire_xsrf_token", xsrf)
    async with _serve_guarded_charger_requests(coord, monkeypatch, accept):
        if revoked is None:
            await write()
            assert methods == ["PUT"]
            xsrf.assert_awaited_once()
            return
        with pytest.raises(ServiceValidationError) as error:
            await write()
    assert (
        error.value.translation_key
        == {
            ("storm_guard", "charger"): "charger_status_unavailable",
            ("storm_guard", "companion"): "storm_guard_settings_unavailable",
            ("storm_guard", "site"): "storm_guard_update_not_permitted",
            ("green_battery", "charger"): "charger_status_unavailable",
            ("green_battery", "site"): "battery_settings_updates_unavailable",
            ("green_battery", "companion"): "ev_battery_update_unconfirmed",
        }[(control, revoked)]
    )
    xsrf.assert_awaited_once()
    assert not methods


async def test_cached_reload_storm_evse_requires_feature_readback(
    coordinator_factory, monkeypatch
):
    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    coord.begin_cached_reload(None)
    confirm_cached_reload_chargers(coord, serial)
    coord._battery_user_is_owner = True
    coord._storm_guard_state = "enabled"
    monkeypatch.setattr(coord, "async_refresh_storm_guard_profile", AsyncMock())
    write = AsyncMock()
    monkeypatch.setattr(coord.client, "set_storm_guard", write)

    with pytest.raises(ServiceValidationError) as error:
        await coord.async_set_storm_evse_enabled(True, serial=serial)
    assert error.value.translation_key == "storm_guard_settings_unavailable"
    write.assert_not_awaited()


async def test_green_battery_rechecks_lifecycle_before_queued_permission_read(
    coordinator_factory, monkeypatch
):
    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    coord.begin_cached_reload(None)
    confirm_cached_reload_chargers(coord, serial)
    preferences = coord.battery_runtime.ev_preferences
    preferences.seen = True
    site_settings = AsyncMock()
    monkeypatch.setattr(coord.client, "battery_site_settings", site_settings)

    async with preferences._lock:
        pending = asyncio.create_task(
            coord.evse_runtime.async_set_green_battery_setting(serial, enabled=True)
        )
        await asyncio.sleep(0)
        assert not pending.done()
        coord.mark_runtime_stopped()

    with pytest.raises(ServiceValidationError) as error:
        await pending
    assert error.value.translation_key == "charger_status_unavailable"
    site_settings.assert_not_awaited()


@pytest.mark.usefixtures("loopback_sockets")
async def test_storm_evse_ignores_permission_response_after_retirement(
    coordinator_factory, monkeypatch
):
    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    coord.begin_cached_reload(None)
    confirm_cached_reload_chargers(coord, serial)
    coord._battery_user_is_owner = coord._battery_user_is_installer = None
    requests = []

    async def permission(request):
        requests.append(request.method)
        coord.mark_runtime_stopped()
        return web.json_response({"data": {"userDetails": {"isOwner": True}}})

    profile = AsyncMock()
    monkeypatch.setattr(
        coord.client,
        "battery_site_settings",
        type(coord.client).battery_site_settings.__get__(coord.client),
    )
    monkeypatch.setattr(coord, "async_refresh_storm_guard_profile", profile)
    async with _serve_guarded_charger_requests(coord, monkeypatch, permission):
        with pytest.raises(ServiceValidationError) as error:
            await coord.async_set_storm_evse_enabled(True, serial=serial)
    assert error.value.translation_key == "charger_status_unavailable"
    assert requests == ["GET"]
    assert coord.battery_user_is_owner is None
    profile.assert_not_awaited()


async def test_storm_evse_rechecks_lifecycle_after_profile_lock(
    coordinator_factory, monkeypatch
):
    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    coord.begin_cached_reload(None)
    confirm_cached_reload_chargers(coord, serial)
    coord._battery_user_is_owner = True
    profile, write = AsyncMock(), AsyncMock()
    monkeypatch.setattr(coord.client, "storm_guard_profile", profile)
    monkeypatch.setattr(coord.client, "set_storm_guard", write)

    async with coord.battery_runtime._profile_read_locks["storm_guard"]:
        queued = asyncio.create_task(
            coord.async_set_storm_evse_enabled(True, serial=serial)
        )
        await asyncio.sleep(0)
        assert not queued.done()
        coord.mark_runtime_stopped()

    with pytest.raises(ServiceValidationError) as error:
        await queued
    assert error.value.translation_key == "charger_status_unavailable"
    profile.assert_not_called()
    write.assert_not_called()


@pytest.mark.parametrize("retired_at", ["acknowledgement", "readback", "active"])
async def test_green_battery_acknowledgement_retirement_and_readback(
    coordinator_factory, monkeypatch, retired_at
):
    from custom_components.enphase_ev.api_client.errors import EnlightenReadSuperseded

    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    coord.begin_cached_reload(None)
    confirm_cached_reload_chargers(coord, serial)
    coord._battery_user_is_owner = True
    coord.battery_runtime.ev_preferences.seen = True
    monkeypatch.setattr(
        coord.battery_runtime,
        "async_ensure_battery_write_access_confirmed",
        AsyncMock(),
    )
    settings = AsyncMock(
        return_value={
            "data": {
                "devices": {
                    "iqEvse": {
                        "useBatteryForEVSE": False,
                        "batteryLimit": 90,
                        "minBatteryLimit": 10,
                    }
                }
            }
        }
    )

    async def read_settings():
        if settings.await_count == 0:
            return await settings()
        if retired_at == "readback":
            coord.mark_runtime_stopped()
        raise EnlightenReadSuperseded

    read = AsyncMock(side_effect=read_settings)
    monkeypatch.setattr(coord.client, "battery_settings_details", read)

    async def acknowledge(**kwargs):
        if retired_at == "acknowledgement":
            coord.mark_runtime_stopped()
        return {"type": "iqevse-battery-preference", "data": {"message": "success"}}

    write = AsyncMock(side_effect=acknowledge)
    monkeypatch.setattr(coord.client, "set_ev_battery_preference", write)
    action = coord.evse_runtime.async_set_green_battery_setting(serial, enabled=True)
    if retired_at == "active":
        with pytest.raises(ServiceValidationError) as error:
            await action
        assert error.value.translation_key == "charger_status_unavailable"
    else:
        await action
    write.assert_awaited_once_with(enabled=True, limit=90)
    assert read.await_count == (1 if retired_at == "acknowledgement" else 2)


@pytest.fixture
def ready_enphase_charger(coordinator_factory):
    coord = coordinator_factory(serials=["EV1"])
    coord.data["EV1"].update(
        plugged=True,
        charging=False,
        min_amp=6,
        max_amp=32,
        charging_amps_supported=True,
    )
    coord.async_start_streaming = AsyncMock()
    coord.async_request_refresh = AsyncMock()
    coord.kick_fast = Mock()
    return coord


@pytest.mark.parametrize("status", [405, 429])
@pytest.mark.parametrize("first,second", [("start", "stop"), ("stop", "start")])
@pytest.mark.usefixtures("loopback_sockets")
async def test_new_charging_command_blocks_older_http_retry(
    ready_enphase_charger, monkeypatch, first, second, status
):
    coord = ready_enphase_charger
    requests = []
    sent = asyncio.Event()
    release = asyncio.Event()

    async def respond(request):
        requests.append(request.path.split("/")[-1])
        if len(requests) == 1:
            sent.set()
            await release.wait()
            headers = {"Retry-After": "300"} if status == 429 else {}
            return web.json_response({}, status=status, headers=headers)
        return web.json_response({"status": "ok"})

    async with _serve_guarded_charger_requests(coord, monkeypatch, respond):
        initial = asyncio.create_task(getattr(coord, f"async_{first}_charging")("EV1"))
        try:
            await asyncio.wait_for(sent.wait(), 15)
            token = coord.evse_runtime.charging_command_token("EV1")
            newer = asyncio.create_task(
                getattr(coord, f"async_{second}_charging")("EV1")
            )
            await asyncio.sleep(0)
            assert token is not coord.evse_runtime.charging_command_token("EV1")
        finally:
            release.set()
        assert await initial == {"status": "superseded"}
        await newer
    assert requests == [f"{first}_charging", f"{second}_charging"]
    assert coord.evse_runtime._auto_resume_blocked("EV1") is (status == 429)


@pytest.fixture
def enphase_charger_device(
    hass, ready_enphase_charger, config_entry, bind_loaded_enphase_entry
):
    from homeassistant.helpers import device_registry as dr
    from custom_components.enphase_ev.services import async_setup_services

    bind_loaded_enphase_entry(ready_enphase_charger)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=config_entry.entry_id, identifiers={(DOMAIN, "EV1")}
    )
    async_setup_services(hass)
    return device


@pytest.mark.parametrize("action", ["start", "stop"])
@pytest.mark.parametrize(
    "status,headers",
    [
        (429, {}),
        (429, {"Retry-After": "300"}),
        (405, {"Retry-After": "300"}),
        (503, {"Retry-After": "300"}),
        (500, {"Retry-After": "300"}),
        (401, {"Retry-After": "300"}),
    ],
)
@pytest.mark.usefixtures("loopback_sockets")
async def test_rate_limited_command_never_tries_a_second_route(
    hass,
    ready_enphase_charger,
    enphase_charger_device,
    monkeypatch,
    action,
    status,
    headers,
):
    requests = []
    release_body = asyncio.Event()
    refresh = AsyncMock(return_value=True)
    monkeypatch.setattr(ready_enphase_charger.client, "_reauth_cb", refresh)

    async def respond(request):
        requests.append(request.method)
        response = web.StreamResponse(
            status=status,
            headers=headers,
            reason="Invalid charge level" if status == 500 else None,
        )
        await response.prepare(request)
        await release_body.wait()
        return response

    async with _serve_guarded_charger_requests(
        ready_enphase_charger, monkeypatch, respond
    ):
        try:
            with pytest.raises(HomeAssistantError) as exc:
                async with asyncio.timeout(10):
                    await hass.services.async_call(
                        DOMAIN,
                        f"{action}_charging",
                        {},
                        target={"device_id": enphase_charger_device.id},
                        blocking=True,
                    )
            assert not isinstance(exc.value, ServiceValidationError)
            assert exc.value.translation_key == f"{action}_charging_rejected"
            error = exc.value.__cause__
            assert error.status == status
            if status == 401:
                assert error.retry_after == "300"
            else:
                assert error.headers.get("Retry-After") == headers.get("Retry-After")
            refresh.assert_not_awaited()
        finally:
            release_body.set()
    assert len(requests) == 1


@pytest.mark.parametrize("mode", ["SMART_CHARGING", "GREEN_CHARGING"])
@pytest.mark.usefixtures("loopback_sockets")
async def test_managed_start_service_omits_current_and_targets_second_connector(
    hass, ready_enphase_charger, enphase_charger_device, monkeypatch, mode
):
    coord = ready_enphase_charger
    coord.data["EV1"].update(
        charge_mode_pref=mode, charging=True, connector_status="CHARGING"
    )
    requests = []

    async def respond(request):
        requests.append(await request.json())
        return web.json_response({"status": "ok"})

    async with _serve_guarded_charger_requests(coord, monkeypatch, respond):
        await hass.services.async_call(
            DOMAIN,
            "start_charging",
            {"connector_id": 2},
            target={"device_id": enphase_charger_device.id},
            blocking=True,
        )
    assert requests == [{"connectorId": 2}]
    assert "EV1" not in coord.last_set_amps


@pytest.mark.parametrize("mode", ["MANUAL_CHARGING", None])
@pytest.mark.usefixtures("loopback_sockets")
async def test_start_cannot_drop_explicit_connector_or_current(
    ready_enphase_charger, monkeypatch, mode
):
    coord = ready_enphase_charger
    coord.data["EV1"]["charge_mode_pref"] = mode
    coord.last_set_amps["EV1"] = 24
    # Previous success with the default connector and a level-only body.
    coord.client._start_variant_idx_with_level = 7
    requests = []

    async def respond(request):
        requests.append(await request.json() if request.can_read_body else {})
        return web.json_response({}, status=405)

    async with _serve_guarded_charger_requests(coord, monkeypatch, respond):
        with pytest.raises(ServiceValidationError) as exc:
            await coord.async_start_charging("EV1", requested_amps=6, connector_id=2)
    assert exc.value.translation_key == "start_charging_rejected"
    assert len(requests) == 4
    for body in requests:
        assert body.get("chargingLevel", body.get("charging_level")) == 6
        assert body.get("connectorId", body.get("connector_id")) == 2
    assert coord.last_set_amps["EV1"] == 24


@pytest.mark.parametrize(
    "settings,level,reason",
    [
        ({"charge_mode_pref": mode}, 6, "charging_level_managed")
        for mode in ("SMART_CHARGING", "GREEN_CHARGING")
    ]
    + [
        ({"min_amp": 10, "max_amp": 16}, level, "charging_level_invalid")
        for level in (6, 20, 10.5, "invalid", 50)
    ]
    + [({"charging_amps_supported": False}, 6, "charger_status_unavailable")],
)
async def test_unsupported_explicit_level_never_replaces_stop(
    ready_enphase_charger, settings, level, reason
):
    coord = ready_enphase_charger
    coord.data["EV1"].update(settings)
    coord.client.start_charging = AsyncMock()
    token = coord.evse_runtime.charging_command_token("EV1")
    with pytest.raises(ServiceValidationError) as exc:
        await coord.async_start_charging("EV1", requested_amps=level)
    assert exc.value.translation_key == reason
    assert token is coord.evse_runtime.charging_command_token("EV1")
    coord.client.start_charging.assert_not_awaited()


@pytest.mark.parametrize(
    "code,expected",
    [("iqevc_ms-10008", "not_ready"), ("iqevc_ms-10012", "already_charging")],
)
@pytest.mark.usefixtures("loopback_sockets")
async def test_known_start_rejection_stops_http_retries(
    ready_enphase_charger, monkeypatch, code, expected
):
    coord = ready_enphase_charger
    requests = []

    async def respond(request):
        requests.append(request.path)
        return web.json_response({"error": {"errorMessageCode": code}}, status=400)

    async with _serve_guarded_charger_requests(coord, monkeypatch, respond):
        result = await coord.async_start_charging("EV1", requested_amps=10)
    assert result == {"status": expected}
    assert len(requests) == 1
    assert "EV1" not in coord.last_set_amps


@pytest.mark.parametrize("action", ["start", "stop"])
async def test_unreadable_charging_response_is_not_a_rejection(
    ready_enphase_charger, action
):
    from aiohttp.http_exceptions import HttpProcessingError

    coord = ready_enphase_charger
    error = _client_response_error(400)
    error.__cause__ = HttpProcessingError(code=400)
    coord.client._json = AsyncMock(side_effect=error)
    with pytest.raises(HomeAssistantError) as exc:
        await getattr(coord, f"async_{action}_charging")("EV1")
    assert not isinstance(exc.value, ServiceValidationError)
    assert exc.value.translation_key == "charging_command_unconfirmed"
    assert exc.value.__cause__ is error
    coord.client._json.assert_awaited_once()
    coord.async_start_streaming.assert_not_awaited()


async def test_auto_resume_respects_provider_deadline_without_blocking_stop(
    ready_enphase_charger, monkeypatch
):
    from custom_components.enphase_ev import evse_runtime

    coord = ready_enphase_charger
    runtime = coord.evse_runtime
    now = time.monotonic()
    monkeypatch.setattr(evse_runtime, "time", SimpleNamespace(monotonic=lambda: now))
    runtime.async_get_charge_mode = AsyncMock(return_value="MANUAL_CHARGING")
    coord.data["EV1"].update(
        connector_status="SUSPENDED_EVSE", charge_mode_pref="MANUAL_CHARGING"
    )
    coord.set_desired_charging("EV1", True)
    coord.client.start_charging = AsyncMock(
        side_effect=[
            _client_response_error(429, headers={"Retry-After": "300"}),
            {"status": "ok"},
        ]
    )
    runtime.sync_desired_charging(coord.data)
    await coord._auto_resume_tasks["EV1"]
    now += 121
    runtime.sync_desired_charging(coord.data)
    await asyncio.sleep(0)
    coord.client.start_charging.assert_awaited_once()
    runtime.async_get_charge_mode.assert_awaited_once()
    coord.client.stop_charging = AsyncMock(return_value={"status": "ok"})
    await coord.async_stop_charging("EV1")
    coord.client.stop_charging.assert_awaited_once()
    now += 179
    coord.set_desired_charging("EV1", True)
    runtime.sync_desired_charging(coord.data)
    await coord._auto_resume_tasks["EV1"]
    assert coord.client.start_charging.await_count == 2


async def test_negative_amp_capability_allows_automatic_start(
    ready_enphase_charger,
):
    coord = ready_enphase_charger
    coord.data["EV1"].update(
        charging_amps_supported=False, charge_mode_pref="MANUAL_CHARGING"
    )
    coord.client.start_charging = AsyncMock(return_value={"status": "ok"})
    await coord.async_start_charging("EV1")
    assert coord.client.start_charging.await_args.kwargs["include_level"] is False
    assert coord.client.start_charging.await_args.kwargs["strict_preference"] is True


@pytest.mark.parametrize(
    "action,reply",
    [
        ("start", False),
        ("stop", False),
        ("start", {"status": "already_charging", "connectorId": 2}),
        ("start", {"status": "rejected"}),
        ("start", {"status": "accepted", "chargingLevel": 16}),
        ("start", {"status": "accepted", "connectorId": 2}),
        ("stop", {"success": False}),
        ("stop", {"status": "already_charging"}),
        ("start", {"status": "not_active"}),
        ("stop", {"error": {"code": "unavailable"}}),
    ],
)
@pytest.mark.usefixtures("loopback_sockets")
async def test_charging_does_not_apply_contradictory_acknowledgements(
    ready_enphase_charger, monkeypatch, action, reply
):
    coord = ready_enphase_charger
    coord.last_set_amps["EV1"] = 24
    coord.set_charging_expectation = Mock()
    requests = []

    async def respond(request):
        requests.append(request.path)
        return web.json_response(reply)

    async with _serve_guarded_charger_requests(coord, monkeypatch, respond):
        with pytest.raises(HomeAssistantError) as err:
            if action == "start":
                await coord.async_start_charging("EV1", requested_amps=6)
            else:
                await coord.async_stop_charging("EV1")
    assert err.value.translation_key == "charging_command_unconfirmed"
    assert coord.last_set_amps["EV1"] == 24
    assert len(requests) == 1
    coord.set_charging_expectation.assert_not_called()
    coord.async_start_streaming.assert_not_awaited()


@pytest.mark.parametrize("status", [" NOT_READY ", "ALREADY_CHARGING"])
async def test_normalized_benign_start_never_changes_current(
    ready_enphase_charger, status
):
    coord = ready_enphase_charger
    coord.last_set_amps["EV1"] = 24
    coord.client._json = AsyncMock(return_value={"status": status})
    result = await coord.async_start_charging("EV1", requested_amps=6)
    assert result["status"] == status.strip().lower()
    assert coord.last_set_amps["EV1"] == 24
    assert coord.async_start_streaming.called is (status == "ALREADY_CHARGING")


@pytest.mark.asyncio
async def test_profile_charge_mode_refresh_respects_scheduler_backoff(
    coordinator_factory,
):
    coord = coordinator_factory(serials=["first", "second"])
    coord.client.charge_mode = AsyncMock(side_effect=SchedulerUnavailable("down"))
    coord.evse_runtime.schedule_profile_charge_mode_refresh()
    await coord.hass.async_block_till_done()
    assert coord.scheduler_backoff_active()
    coord.evse_runtime.schedule_profile_charge_mode_refresh()
    await coord.hass.async_block_till_done()
    coord.client.charge_mode.assert_awaited_once()


async def test_profile_refresh_supersedes_older_scheduler_read(coordinator_factory):
    coord = coordinator_factory(serials=["EV1"])
    runtime = coord.evse_runtime
    older_started, newer_started = asyncio.Event(), asyncio.Event()
    release_older, release_newer = asyncio.Event(), asyncio.Event()

    async def read(_sn):
        if not older_started.is_set():
            older_started.set()
            await release_older.wait()
            return "SCHEDULED_CHARGING"
        newer_started.set()
        await release_newer.wait()
        return "MANUAL_CHARGING"

    coord.client.charge_mode = read
    older = asyncio.create_task(runtime.async_get_charge_mode("EV1"))
    try:
        await asyncio.wait_for(older_started.wait(), timeout=2)
        runtime.schedule_profile_charge_mode_refresh()
        await asyncio.wait_for(newer_started.wait(), timeout=2)
        release_older.set()
        assert await older is None
    finally:
        release_older.set()
        release_newer.set()
        await asyncio.gather(older, return_exceptions=True)
        await coord.hass.async_block_till_done()
    assert runtime.latest_charge_mode_readback("EV1") == "MANUAL_CHARGING"


async def test_profile_refresh_after_readback_during_submission(coordinator_factory):
    coord = coordinator_factory(serials=["EV1"])
    coord.client.charge_mode = AsyncMock(return_value="MANUAL_CHARGING")
    ledger = coord.control_updates
    key = ("system_profile", None)
    values = {"profile_key": "self-consumption"}
    update = ledger.begin(*key, values, {})
    ledger.observe(*key, values, ledger.read_tokens())
    coord.client.charge_mode.assert_not_awaited()
    ledger.finish(key, update)
    ledger.observe(*key, values, ledger.read_tokens())
    await coord.hass.async_block_till_done()
    coord.client.charge_mode.assert_awaited_once_with("EV1")


@pytest.mark.parametrize("interrupt_retry", [False, True])
async def test_profile_refresh_retries_superseded_status_once(
    coordinator_factory, interrupt_retry
):
    coord = coordinator_factory(serials=["EV1"])
    runtime = coord.evse_runtime
    sampled = datetime.now(UTC) - timedelta(seconds=10)

    async def fetch(*_args, **_kwargs):
        nonlocal sampled
        if interrupt_retry or coord.client._json.await_count == 1:
            sampled += timedelta(seconds=1)
            runtime.record_charge_mode_status(
                "EV1", ("MANUAL_CHARGING",), sampled, sampled_at=sampled
            )
        return {"data": {"modes": {"smartCharging": {"enabled": False}}}}

    coord.client._json = AsyncMock(side_effect=fetch)
    runtime.schedule_profile_charge_mode_refresh()
    await coord.hass.async_block_till_done()
    assert coord.client._json.await_count == 2
    assert coord.client.charge_mode_solar_modes("EV1") == (
        None if interrupt_retry else ("SMART_CHARGING",)
    )
    assert runtime.latest_charge_mode_readback("EV1") == "MANUAL_CHARGING"


@pytest.mark.parametrize("supersede", [False, True])
async def test_profile_refresh_waits_for_failed_mode_write(
    coordinator_factory, supersede
):
    coord = coordinator_factory(serials=["EV1", "EV2"])
    runtime = coord.evse_runtime
    idle_read = asyncio.Event()

    async def read(sn):
        if sn == "EV2":
            idle_read.set()
        return "MANUAL_CHARGING"

    async def write(*_args, **_kwargs):
        runtime.schedule_profile_charge_mode_refresh()
        await asyncio.wait_for(idle_read.wait(), timeout=2)
        coord.client.charge_mode.assert_awaited_once_with("EV2")
        if supersede:
            runtime.schedule_profile_charge_mode_refresh()
        raise RuntimeError("failed")

    coord.client.charge_mode = AsyncMock(side_effect=read)
    coord.client.set_charge_mode = write
    with pytest.raises(RuntimeError, match="failed"):
        await runtime.async_set_charge_mode("EV1", "SCHEDULED_CHARGING")
    await coord.hass.async_block_till_done()
    assert coord.client.charge_mode.await_args_list == [
        *([call("EV2")] * (2 if supersede else 1)),
        call("EV1"),
    ]


@pytest.mark.parametrize("mode", ["GREEN_CHARGING", "SMART_CHARGING"])
@pytest.mark.usefixtures("loopback_sockets")
async def test_start_retry_omits_implicit_current_after_managed_mode_readback(
    ready_enphase_charger, monkeypatch, mode
):
    coord = ready_enphase_charger
    coord.data["EV1"]["charge_mode_pref"] = "MANUAL_CHARGING"
    coord.last_set_amps["EV1"] = 16
    requests = []

    async def respond(request):
        requests.append(await request.json())
        if len(requests) == 1:
            coord.evse_runtime.set_charge_mode_cache("EV1", mode)
            return web.json_response({}, status=405)
        return web.json_response({"status": "ok"})

    async with _serve_guarded_charger_requests(coord, monkeypatch, respond):
        await coord.async_start_charging("EV1", connector_id=2)
    assert requests == [{"chargingLevel": 16, "connectorId": 2}, {"connectorId": 2}]
    assert coord.last_set_amps["EV1"] == 16


@pytest.mark.parametrize(
    "failure",
    [
        TimeoutError("private"),
        aiohttp.ClientPayloadError(),
        ConnectionError(),
        aiohttp.ClientResponseError(None, (), status=429),
    ],
)
async def test_auth_read_failure_is_scoped_and_bounded(
    coordinator_factory, failure, caplog
):
    coord = coordinator_factory(serials=["EV1", "EV2"])
    runtime = coord.evse_runtime
    seed_charger_auth(
        coord, "EV1", app=True, rfid=False, observed_at=time.monotonic() - 301
    )
    healthy = [{"key": AUTH_APP_SETTING, "value": False}]
    coord.client.charger_auth_settings = AsyncMock(
        side_effect=[failure, healthy, failure, healthy]
    )
    with caplog.at_level("DEBUG", logger="custom_components.enphase_ev.evse_runtime"):
        assert await runtime.async_resolve_auth_settings(["EV1"]) == {
            "EV1": (True, False, True, True)
        }
    assert "Charger authentication read failed" in caplog.text
    assert "private" not in caplog.text
    await runtime.async_get_auth_settings("EV2")
    assert runtime.auth_display_fallback("EV1").settings["auth_required"] is True
    assert runtime.app_auth_control_ready("EV2")
    assert not runtime.app_auth_control_ready("EV1")
    seed_charger_auth(
        coord, "EV1", app=True, rfid=False, observed_at=time.monotonic() - 601
    )
    assert await runtime.async_resolve_auth_settings(["EV1"]) == {}
    assert runtime.auth_display_fallback("EV1") is None
    assert not runtime.app_auth_control_ready("EV1")
    assert await runtime.async_get_auth_settings("EV1") == (False, None, True, False)
    assert runtime.app_auth_control_ready("EV1")


async def test_auth_denial_invalidates_cached_display(coordinator_factory):
    coord = coordinator_factory(serials=["EV1"])
    runtime = coord.evse_runtime
    seed_charger_auth(
        coord, "EV1", app=True, rfid=False, observed_at=time.monotonic() - 301
    )
    coord.client.charger_auth_settings = AsyncMock(
        side_effect=aiohttp.ClientResponseError(None, (), status=403)
    )
    assert await runtime.async_resolve_auth_settings(["EV1"]) == {}
    assert runtime.auth_display_fallback("EV1") is None
    assert not runtime.app_auth_control_ready("EV1")
    coord.client.charger_auth_settings.side_effect = TimeoutError()
    assert await runtime.async_resolve_auth_settings(["EV1"]) == {}
    assert runtime.auth_display_fallback("EV1") is None
    assert not runtime.app_auth_control_ready("EV1")


@pytest.mark.parametrize("method", ["app", "rfid"])
async def test_auth_write_requires_current_observation_at_dispatch(
    coordinator_factory, method
):
    from custom_components.enphase_ev.api_client.common import (
        check_evse_write_authority,
    )

    coord = coordinator_factory(serials=["EV1"])
    runtime = coord.evse_runtime
    sent = Mock()

    async def dispatch(*args, **kwargs):
        runtime.state._auth_settings_cache.clear()
        check_evse_write_authority()
        sent()

    writer = AsyncMock(side_effect=dispatch)
    setattr(coord.client, f"set_{method}_authentication", writer)
    setter = getattr(runtime, f"async_set_{method}_authentication")
    for age in (None, 301, 1):
        if age is not None:
            seed_charger_auth(
                coord, "EV1", app=False, rfid=False, observed_at=time.monotonic() - age
            )
        with pytest.raises(ServiceValidationError):
            await setter("EV1", enabled=True)
        coord.control_updates.cleanup()
    writer.assert_awaited_once()
    sent.assert_not_called()


@pytest.mark.parametrize(
    ("gen1", "source", "mode", "requested", "expected"),
    [
        (False, "charger_config", "MANUAL_CHARGING", None, None),
        (True, "charger_config", "MANUAL_CHARGING", None, 16),
        (None, "charger_config", "MANUAL_CHARGING", None, 16),
        (False, "summary", "MANUAL_CHARGING", None, 16),
        (False, "charger_config", "MANUAL_CHARGING", 12, 12),
        (False, "charger_config", "SCHEDULED_CHARGING", None, 16),
        (False, "charger_config", "GREEN_CHARGING", None, None),
        (False, "charger_config", "SMART_CHARGING", None, None),
    ],
)
@pytest.mark.usefixtures("loopback_sockets")
async def test_native_default_current_start_payload(
    coordinator_factory, monkeypatch, gen1, source, mode, requested, expected
):
    """Assert the actual request body, including legacy and explicit starts."""
    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    coord.data[serial].update(
        charging_amps_supported=True,
        default_charge_level_supported=True,
        default_charge_level_supported_source=source,
        default_charge_level=8,
        min_amp=6,
        max_amp=16,
        charge_mode_pref=mode,
    )
    monkeypatch.setattr(
        coord, "evse_feature_flag_enabled", MagicMock(return_value=gen1)
    )
    coord.last_set_amps[serial] = 16
    requests = []

    async def start(request):
        requests.append(await request.json())
        return web.json_response({"status": "ok"})

    monkeypatch.setattr(coord, "async_start_streaming", AsyncMock())
    monkeypatch.setattr(coord, "async_request_refresh", AsyncMock())
    monkeypatch.setattr(coord, "_ensure_charge_mode", AsyncMock())
    async with _serve_guarded_charger_requests(coord, monkeypatch, start):
        assert await coord.async_start_charging(
            serial, allow_unplugged=True, requested_amps=requested
        ) == {"status": "ok"}
    payload = {"connectorId": 1}
    if expected is not None:
        payload["chargingLevel"] = expected
    assert requests == [payload]
    assert coord.last_set_amps[serial] == (expected or 16)


@pytest.mark.parametrize("gen1", [False, True])
@pytest.mark.parametrize("known_intent", [False, True])
@pytest.mark.usefixtures("loopback_sockets")
async def test_native_default_current_auto_resume_payload(
    coordinator_factory, monkeypatch, gen1, known_intent
):
    """Auto-resume shares the generation-aware implicit start policy."""
    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    coord.data[serial].update(
        plugged=True,
        charging_amps_supported=True,
        default_charge_level_supported=True,
        default_charge_level_supported_source="charger_config",
        default_charge_level=8,
        max_amp=16,
        charge_mode_pref="MANUAL_CHARGING",
    )
    monkeypatch.setattr(
        coord, "evse_feature_flag_enabled", MagicMock(return_value=gen1)
    )
    coord.client.charge_mode = AsyncMock(return_value="MANUAL_CHARGING")
    coord.evse_runtime.set_charge_mode_cache(serial, "MANUAL_CHARGING")
    coord.set_desired_charging(serial, True)
    coord.async_request_refresh = AsyncMock()
    coord.async_start_streaming = AsyncMock()
    requests = []

    async def start(request):
        requests.append(await request.json())
        return web.json_response({"status": "ok"})

    async with _serve_guarded_charger_requests(coord, monkeypatch, start):
        if known_intent:
            await coord.async_start_charging(serial)
            requests.clear()
        await coord.evse_runtime.async_auto_resume(serial)
    if gen1:
        assert requests == [{"chargingLevel": 16, "connectorId": 1}]
    elif known_intent:
        assert requests == [{"connectorId": 1}]
    else:
        # A fresh runtime has no evidence that the earlier start was implicit.
        assert not requests


@pytest.mark.parametrize(
    ("action", "expected"),
    [
        ("resume", 6),
        ("new_implicit", None),
        ("new_explicit", 10),
        ("not_ready", 6),
        ("already_charging", 6),
        ("rejected", 6),
        ("incomplete_status", 6),
        ("missing_plug_status", 6),
        ("wrapped_missing_plug", 6),
        ("wrapped_unknown_plug", 6),
        ("wrapped_connected", 6),
        ("wrapped_disconnected", None),
        ("wrapped_gap_then_disconnect", None),
        ("repeated_disconnect", 6),
        ("untimed_disconnect", 6),
        ("older_disconnect", 6),
        ("empty_status_then_stale_disconnect", 6),
        ("prestart_stale_disconnect", 6),
        ("raw_missing_plug", 6),
        ("raw_connector_connected", 6),
        ("raw_connector_disconnected", None),
        ("still_plugged", 6),
        ("old_unplugged", 6),
        ("unplugged", None),
        ("stop", None),
        ("prune", None),
        ("unload", None),
    ],
)
@pytest.mark.usefixtures("loopback_sockets")
async def test_native_explicit_current_intent_lifecycle(
    coordinator_factory, monkeypatch, action, expected
):
    """Retain the accepted explicit limit only for the same charging intent."""
    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    row = coord.data[serial]
    row.update(
        plugged=action != "old_unplugged",
        charging_amps_supported=True,
        default_charge_level_supported=True,
        default_charge_level_supported_source="charger_config",
        default_charge_level=16,
        min_amp=6,
        max_amp=16,
        charge_mode_pref="MANUAL_CHARGING",
    )
    runtime = coord.evse_runtime
    monkeypatch.setattr(
        coord, "evse_feature_flag_enabled", MagicMock(return_value=False)
    )
    coord.client.charge_mode = AsyncMock(return_value="MANUAL_CHARGING")
    runtime.set_charge_mode_cache(serial, "MANUAL_CHARGING")
    coord.async_start_streaming = AsyncMock()
    coord.async_request_refresh = AsyncMock()
    requests = []
    response = {"status": "ok"}

    async def command(request):
        if request.can_read_body:
            requests.append(await request.json())
        return web.json_response(response)

    stamp = dt_util.utcnow() - timedelta(minutes=2)
    if action == "prestart_stale_disconnect":
        runtime.record_auto_resume_status(
            [
                {
                    "sn": serial,
                    "pluggedIn": True,
                    "status_reported_at": stamp.isoformat(),
                }
            ],
            authoritative=True,
        )

    async with _serve_guarded_charger_requests(coord, monkeypatch, command):
        assert (
            await coord.async_start_charging(
                serial, requested_amps=6, allow_unplugged=action == "old_unplugged"
            )
            == response
        )
        assert requests == [{"chargingLevel": 6, "connectorId": 1}]
        # A previous transport cache or unrelated setpoint must not replace intent.
        coord.last_set_amps[serial] = 12

        if action in ("new_implicit", "new_explicit"):
            await coord.async_start_charging(
                serial, requested_amps=10 if action == "new_explicit" else None
            )
        elif action in ("not_ready", "already_charging", "rejected"):
            response = {"status": "failed" if action == "rejected" else action}
            if action == "rejected":
                with pytest.raises(HomeAssistantError):
                    await coord.async_start_charging(serial, requested_amps=10)
            else:
                await coord.async_start_charging(serial, requested_amps=10)
            response = {"status": "ok"}
        elif action in (
            "unplugged",
            "incomplete_status",
            "missing_plug_status",
            "still_plugged",
            "old_unplugged",
        ):
            # A tracked command can publish a new coordinator snapshot.
            # Change the current row rather than the pre-command reference.
            if action == "old_unplugged":
                coord.data[serial]["plugged"] = False
            runtime.record_auto_resume_status(
                [
                    {
                        "sn": serial,
                        "pluggedIn": {
                            "missing_plug_status": None,
                            "still_plugged": True,
                        }.get(action, False),
                    }
                ],
                authoritative=action != "incomplete_status",
            )
            coord.data[serial]["plugged"] = True
        elif action in (
            "wrapped_gap_then_disconnect",
            "repeated_disconnect",
            "untimed_disconnect",
            "older_disconnect",
            "empty_status_then_stale_disconnect",
        ):
            # These samples belong to the new session, after Start was accepted.
            stamp = dt_util.utcnow() + timedelta(seconds=1)
            monkeypatch.setattr(dt_util, "utcnow", lambda: stamp + timedelta(minutes=2))
            runtime.record_auto_resume_status(
                [
                    {
                        "sn": serial,
                        "pluggedIn": True,
                        "status_reported_at": stamp.isoformat(),
                    }
                ],
                authoritative=True,
            )
            if action == "wrapped_gap_then_disconnect":
                with monkeypatch.context() as patch:
                    patch.setattr(
                        coord.client,
                        "_json",
                        AsyncMock(
                            return_value={"data": {"chargers": [{"sn": serial}]}}
                        ),
                    )
                    status = await coord.client.status()
                runtime.record_auto_resume_status(
                    status["evChargerData"], authoritative=True
                )
                # The coordinator publishes the normalized synthetic false.
                coord.data[serial]["plugged"] = False
                report_time = stamp + timedelta(seconds=30)
            elif action == "empty_status_then_stale_disconnect":
                runtime.record_auto_resume_status([], authoritative=True)
                report_time = stamp
            elif action == "repeated_disconnect":
                report_time = stamp
            elif action == "older_disconnect":
                report_time = stamp - timedelta(seconds=1)
            else:
                report_time = None
            runtime.record_auto_resume_status(
                [
                    {
                        "sn": serial,
                        "pluggedIn": False,
                        "status_reported_at": (
                            report_time.isoformat() if report_time is not None else None
                        ),
                    }
                ],
                authoritative=True,
            )
            coord.data[serial]["plugged"] = True
        elif action == "prestart_stale_disconnect":
            # The start must inherit the preexisting status timestamp, even if
            # later complete responses temporarily omit this charger.
            runtime.record_auto_resume_status([], authoritative=True)
            runtime.record_auto_resume_status(
                [
                    {
                        "sn": serial,
                        "pluggedIn": False,
                        "status_reported_at": stamp.isoformat(),
                    }
                ],
                authoritative=True,
            )
        elif action.startswith(("wrapped_", "raw_")):
            plug_fields = {
                "wrapped_missing_plug": {},
                "wrapped_unknown_plug": {"pluggedIn": "unknown"},
                "wrapped_connected": {"connectors": [{"pluggedIn": True}]},
                "wrapped_disconnected": {"pluggedIn": "false"},
                "raw_missing_plug": {},
                "raw_connector_connected": {"connectors": [{"pluggedIn": True}]},
                "raw_connector_disconnected": {"connectors": [{"pluggedIn": False}]},
            }[action]
            rows = [{"sn": serial, **plug_fields}]
            wrapped = action.startswith("wrapped_")
            status_payload = (
                {"data": {"chargers": rows}} if wrapped else {"evChargerData": rows}
            )
            # Exercise the actual API normalization; the wrapped response
            # synthesizes pluggedIn even when no explicit flag was reported.
            with monkeypatch.context() as patch:
                patch.setattr(
                    coord.client, "_json", AsyncMock(return_value=status_payload)
                )
                status = await coord.client.status()
            runtime.record_auto_resume_status(
                status["evChargerData"], authoritative=True
            )
            coord.data[serial]["plugged"] = True
        elif action == "stop":
            await coord.async_stop_charging(serial)
        elif action == "prune":
            coord._configured_serials = set()
            runtime.prune_serial_runtime_state(())
        elif action == "unload":
            runtime.invalidate_amp_restart_intents()

        assert runtime.native_session_fallback_level(serial) == (
            expected if expected is not None else 16
        )
        if action == "prune":
            return

        # Exercise the real transport after a new suspension, not a mock call.
        coord.set_desired_charging(serial, True)
        requests.clear()
        await runtime.async_auto_resume(serial)
        payload = {"connectorId": 1}
        if expected is not None:
            payload["chargingLevel"] = expected
        if expected is None and action != "new_implicit":
            assert not requests
        else:
            assert requests == [payload]


@pytest.mark.usefixtures("loopback_sockets")
async def test_native_explicit_current_resume_rejects_new_incompatible_limit(
    coordinator_factory, monkeypatch
):
    """Do not silently raise or drop an explicit limit on automatic recovery."""
    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    coord.data[serial].update(
        plugged=True,
        charging_amps_supported=True,
        default_charge_level_supported=True,
        default_charge_level_supported_source="charger_config",
        default_charge_level=16,
        min_amp=6,
        max_amp=16,
        charge_mode_pref="MANUAL_CHARGING",
    )
    monkeypatch.setattr(
        coord, "evse_feature_flag_enabled", MagicMock(return_value=False)
    )
    coord.client.charge_mode = AsyncMock(return_value="MANUAL_CHARGING")
    coord.evse_runtime.set_charge_mode_cache(serial, "MANUAL_CHARGING")
    coord.async_start_streaming = AsyncMock()
    coord.async_request_refresh = AsyncMock()
    requests = []

    async def start(request):
        requests.append(await request.json())
        return web.json_response({"status": "ok"})

    async with _serve_guarded_charger_requests(coord, monkeypatch, start):
        await coord.async_start_charging(serial, requested_amps=6)
        coord.data[serial]["min_amp"] = 8
        await coord.evse_runtime.async_auto_resume(serial)
    assert requests == [{"chargingLevel": 6, "connectorId": 1}]


@pytest.mark.parametrize("data", [None, object(), [], {}])
def test_native_current_missing_coordinator_snapshot(coordinator_factory, data):
    """Missing or malformed coordinator data cannot establish native support."""
    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    coord.data = data
    assert not coord.evse_runtime.native_default_charge_control(serial)
    assert coord.evse_runtime.native_default_charge_level(serial) is None


@pytest.mark.usefixtures("loopback_sockets")
async def test_native_implicit_start_rechecks_unknown_mode_before_dispatch(
    coordinator_factory, monkeypatch
):
    """Losing mode evidence after preparation must prevent the transport write."""
    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    coord.data[serial].update(
        charge_mode_pref="MANUAL_CHARGING",
        default_charge_level_supported=True,
        default_charge_level_supported_source="charger_config",
        default_charge_level=8,
        charging_amps_supported=True,
        plugged=True,
        charging=False,
    )
    monkeypatch.setattr(
        coord, "evse_feature_flag_enabled", MagicMock(return_value=False)
    )
    original_start = coord.client.start_charging
    requests = []

    async def lose_mode(*args, **kwargs):
        coord.data[serial].pop("charge_mode_pref")
        return await original_start(*args, **kwargs)

    async def respond(request):
        requests.append(await request.json())
        return web.json_response({"status": "ok"})

    async with _serve_guarded_charger_requests(coord, monkeypatch, respond):
        monkeypatch.setattr(
            coord.client, "start_charging", AsyncMock(side_effect=lose_mode)
        )
        with pytest.raises(ServiceValidationError) as error:
            await coord.evse_runtime.async_issue_start_charging(
                serial,
                8,
                ChargeModeStartPreferences(mode="MANUAL_CHARGING", include_level=True),
            )

    assert error.value.translation_key == "charger_status_unavailable"
    coord.client.start_charging.assert_awaited_once()
    assert not requests


@pytest.mark.usefixtures("loopback_sockets")
@pytest.mark.parametrize("amps", [None, 6])
async def test_native_resume_same_connector(coordinator_factory, monkeypatch, amps):
    """Implicit and explicitly limited sessions retain their original outlet."""
    coord, serial = _native_resume_coordinator(coordinator_factory)
    requests = []

    async def accept(request):
        requests.append(await request.json())
        return web.json_response({"status": "ok"})

    async with _serve_guarded_charger_requests(coord, monkeypatch, accept):
        await coord.async_start_charging(serial, connector_id=2, requested_amps=amps)
        await coord.evse_runtime.async_auto_resume(serial)
    payload = {"connectorId": 2}
    if amps is not None:
        payload["chargingLevel"] = amps
    assert requests == [payload, payload]


def _native_resume_coordinator(coordinator_factory):
    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    coord.data[serial].update(
        plugged=True,
        charging_amps_supported=True,
        default_charge_level_supported=True,
        default_charge_level_supported_source="charger_config",
        default_charge_level=16,
        min_amp=6,
        max_amp=16,
        charge_mode_pref="MANUAL_CHARGING",
    )
    coord._parse_evse_feature_flags_payload(
        {"data": {serial: {"evse_charge_level_gen1": False}}}
    )
    coord.client.charge_mode = AsyncMock(return_value="MANUAL_CHARGING")
    coord.evse_runtime.set_charge_mode_cache(serial, "MANUAL_CHARGING")
    coord.async_start_streaming = AsyncMock()
    coord.async_request_refresh = AsyncMock()
    return coord, serial


@pytest.mark.usefixtures("loopback_sockets")
async def test_superseded_native_start_then_failed_stop(
    coordinator_factory, monkeypatch
):
    """Never replay the old higher limit after a racing Stop fails."""
    coord, serial = _native_resume_coordinator(coordinator_factory)
    coord.client.stop_charging = AsyncMock(
        side_effect=aiohttp.ClientResponseError(None, (), status=403)
    )
    requests = []
    entered = asyncio.Event()
    release = asyncio.Event()

    async def accept(request):
        requests.append(await request.json())
        if len(requests) == 2:
            entered.set()
            await release.wait()
        return web.json_response({"status": "ok"})

    async with _serve_guarded_charger_requests(coord, monkeypatch, accept):
        await coord.async_start_charging(serial, requested_amps=16)
        start = asyncio.create_task(
            coord.async_start_charging(serial, requested_amps=6)
        )
        await asyncio.wait_for(entered.wait(), 5)
        token = coord.charging_command_token(serial)
        stop = asyncio.create_task(coord.async_stop_charging(serial))
        await asyncio.sleep(0)
        release.set()
        assert token is not coord.charging_command_token(serial)
        await start
        with pytest.raises(HomeAssistantError):
            await stop
        await coord.evse_runtime.async_auto_resume(serial)
    assert [request["chargingLevel"] for request in requests] == [16, 6]


@pytest.mark.usefixtures("loopback_sockets")
@pytest.mark.parametrize(
    ("cached", "offset", "resume"),
    [
        (True, -60, True),
        (False, -60, True),
        (True, 0, True),
        (False, 180, True),
        (True, 60, False),
        (False, 60, False),
    ],
)
async def test_native_disconnect_relative_to_start(
    coordinator_factory, monkeypatch, cached, offset, resume
):
    """A delayed disconnect must not discard a newer accepted Start."""
    coord, serial = _native_resume_coordinator(coordinator_factory)
    runtime = coord.evse_runtime
    accepted = datetime(2026, 12, 24, 12, 5, tzinfo=UTC)
    now = accepted
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    requests = []

    def report(plugged, seconds):
        runtime.record_auto_resume_status(
            [
                {
                    "sn": serial,
                    "pluggedIn": plugged,
                    "status_reported_at": (
                        accepted + timedelta(seconds=seconds)
                    ).isoformat(),
                }
            ],
            authoritative=True,
        )

    async def command(request):
        requests.append(await request.json())
        return web.json_response({"status": "ok"})

    async with _serve_guarded_charger_requests(coord, monkeypatch, command):
        if cached:
            report(True, -300)
        await coord.async_start_charging(serial, requested_amps=6, connector_id=2)
        now = accepted + timedelta(minutes=2)
        report(False, offset)
        report(True, 120)
        await runtime.async_auto_resume(serial)

    assert requests == [{"chargingLevel": 6, "connectorId": 2}] * (2 if resume else 1)


@pytest.mark.usefixtures("loopback_sockets")
@pytest.mark.parametrize("phase", ["lock", "dispatch", "retry"])
@pytest.mark.parametrize("mode", ["MANUAL_CHARGING", None])
async def test_amp_restart_rechecks_native_before_stop(
    coordinator_factory, monkeypatch, phase, mode
):
    """A stale current adjustment must neither stop nor restart a native session."""
    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    runtime = coord.evse_runtime
    coord.data[serial].update(
        charging=True,
        plugged=True,
        charging_amps_supported=True,
        default_charge_level_supported=True,
        default_charge_level_supported_source="charger_config",
        default_charge_level=16,
        charge_mode_pref="SCHEDULED_CHARGING",
    )
    coord.set_desired_charging(serial, True)
    coord.last_set_amps[serial] = 6
    coord.async_start_streaming = AsyncMock()
    coord.async_request_refresh = AsyncMock()
    native_flags = {"data": {serial: {"evse_charge_level_gen1": False}}}
    if phase == "lock":
        # Only capability discovery changes while the lock is held.
        coord.data[serial]["charge_mode_pref"] = mode
    else:
        # Native support is known, but Scheduled mode still allows a restart.
        coord._parse_evse_feature_flags_payload(native_flags)
    requests = []
    discovered = False

    def discover():
        nonlocal discovered
        if phase == "lock":
            coord._parse_evse_feature_flags_payload(native_flags)
        else:
            coord.data[serial]["charge_mode_pref"] = mode
        discovered = True

    send = coord.client._json

    async def before_dispatch(*args, **kwargs):
        if phase == "dispatch" and not discovered:
            discover()
        return await send(*args, **kwargs)

    async def respond(request):
        requests.append(request.path.rsplit("/", 1)[-1])
        if phase == "retry" and not discovered:
            discover()
            return web.json_response({}, status=405)
        return web.json_response({"status": "ok"})

    monkeypatch.setattr(coord.client, "_json", before_dispatch)
    async with _serve_guarded_charger_requests(coord, monkeypatch, respond):
        if phase == "lock":
            async with runtime._charging_command_lock(serial):
                coord.schedule_amp_restart(serial, delay=0)
                restart = coord._amp_restart_tasks[serial]
                await asyncio.sleep(0)
                assert runtime._amp_restart_intents[serial].owner is restart
                discover()
        else:
            coord.schedule_amp_restart(serial, delay=0)
            restart = coord._amp_restart_tasks[serial]
        await restart
        assert discovered
        assert requests == (["stop_charging"] if phase == "retry" else [])
        assert coord.get_desired_charging(serial) is True
        assert coord.last_set_amps[serial] == 6
        coord.async_start_streaming.assert_not_awaited()
        coord.async_request_refresh.assert_not_awaited()

        requests.clear()
        await coord.async_stop_charging(serial)
        assert requests == ["stop_charging"]
        assert coord.get_desired_charging(serial) is False


@pytest.mark.usefixtures("loopback_sockets")
@pytest.mark.parametrize("phase", ["refresh", "delay", "dispatch", "retry"])
@pytest.mark.parametrize("change", ["manual", "unknown", "higher_minimum", "managed"])
async def test_restart_preserves_adjustment_after_stop(
    coordinator_factory, monkeypatch, phase, change
):
    """Never replace the requested 6 A with a newly discovered 16 A default."""
    coord = coordinator_factory()
    serial = coord.iter_serials()[0]
    coord.data[serial].update(
        plugged=True,
        charging=True,
        charging_amps_supported=True,
        default_charge_level_supported=True,
        default_charge_level_supported_source="charger_config",
        default_charge_level=16,
        min_amp=6,
        max_amp=16,
        charge_mode_pref="MANUAL_CHARGING",
    )
    coord.set_last_set_amps(serial, 6)
    coord.async_start_streaming = AsyncMock()
    requests = []
    discovered = False

    def discover():
        nonlocal discovered
        coord._parse_evse_feature_flags_payload(
            {"data": {serial: {"evse_charge_level_gen1": False}}}
        )
        if change == "unknown":
            coord.data[serial].pop("charge_mode_pref")
        elif change == "higher_minimum":
            coord.data[serial]["min_amp"] = 10
        elif change == "managed":
            coord.data[serial]["charge_mode_pref"] = "GREEN_CHARGING"
        discovered = True

    async def refresh():
        if len(requests) == 1:
            # A refresh can overwrite the transport cache after Stop.
            coord.last_set_amps[serial] = 16
            if phase == "refresh":
                discover()

    async def delay(seconds):
        assert seconds == 30
        if phase == "delay":
            discover()

    send = coord.client._json

    async def before_dispatch(*args, **kwargs):
        if phase == "dispatch" and len(requests) == 1 and not discovered:
            discover()
        return await send(*args, **kwargs)

    async def respond(request):
        action = request.path.rsplit("/", 1)[-1]
        requests.append(
            (action, await request.json() if request.can_read_body else None)
        )
        if phase == "retry" and action == "start_charging" and not discovered:
            discover()
            return web.json_response({}, status=405)
        return web.json_response({"status": "ok"})

    coord.async_request_refresh = refresh
    monkeypatch.setattr(
        "custom_components.enphase_ev.evse_runtime.asyncio",
        SimpleNamespace(**(vars(asyncio) | {"sleep": delay})),
    )
    monkeypatch.setattr(coord.client, "_json", before_dispatch)
    async with _serve_guarded_charger_requests(coord, monkeypatch, respond):
        coord.schedule_amp_restart(serial, delay=30)
        await coord._amp_restart_tasks[serial]
    assert discovered
    start = ("start_charging", {"connectorId": 1, "chargingLevel": 6})
    expected = [("stop_charging", None)]
    if phase == "retry":
        expected.append(start)
    if change == "manual":
        expected.append(start)
    assert requests == expected
    assert coord.get_desired_charging(serial) is (change == "manual")
    assert coord.data[serial]["default_charge_level"] == 16


@pytest.mark.usefixtures("loopback_sockets")
async def test_amp_restart_without_target_skips_new_native_default(
    coordinator_factory, monkeypatch
):
    """A restart without a captured current cannot use the native default."""
    coord, serial = _native_resume_coordinator(coordinator_factory)
    coord.data[serial].pop("default_charge_level_supported_source")
    coord.last_set_amps.pop(serial, None)
    requests = []

    async def refresh():
        coord.data[serial]["default_charge_level_supported_source"] = "charger_config"

    async def respond(request):
        requests.append(request.path.rsplit("/", 1)[-1])
        return web.json_response({"status": "ok"})

    coord.async_request_refresh = refresh
    async with _serve_guarded_charger_requests(coord, monkeypatch, respond):
        coord.schedule_amp_restart(serial, delay=0)
        await coord._amp_restart_tasks[serial]
    assert requests == ["stop_charging"]
    assert coord.get_desired_charging(serial) is False


async def test_rfid_write_requires_rfid_support(coordinator_factory):
    coord = coordinator_factory(serials=["EV1"])
    seed_charger_auth(coord, "EV1", app=True, observed_at=time.monotonic())
    coord.client.set_rfid_authentication = AsyncMock()
    with pytest.raises(ServiceValidationError):
        await coord.evse_runtime.async_set_rfid_authentication("EV1", enabled=False)
    coord.client.set_rfid_authentication.assert_not_awaited()
    assert coord.evse_runtime.app_auth_control_ready("EV1")
    coord.control_updates.cleanup()
