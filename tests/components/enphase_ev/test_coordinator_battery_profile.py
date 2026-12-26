from __future__ import annotations

import asyncio
import time
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from unittest.mock import ANY, AsyncMock, MagicMock

import aiohttp
from homeassistant.exceptions import ServiceValidationError
import pytest

from custom_components.enphase_ev import battery_runtime as battery_runtime_mod
from custom_components.enphase_ev.api_client.common import (
    check_enlighten_read_admission,
)
from custom_components.enphase_ev.const import FAST_TOGGLE_POLL_HOLD_S
from custom_components.enphase_ev.select import ChargeModeSelect, SystemProfileSelect
from custom_components.enphase_ev.state_models import BatteryControlCapability
from custom_components.enphase_ev.switch import RestrictBatteryDischargeScheduleSwitch


def _profile_payload(
    *,
    profile: str = "self-consumption",
    reserve: int = 20,
    subtype: str | None = None,
) -> dict:
    data: dict[str, object] = {
        "profile": profile,
        "batteryBackupPercentage": reserve,
        "stormGuardState": "disabled",
        "evseStormEnabled": False,
        "devices": {
            "iqEvse": [{"uuid": "evse-1", "chargeMode": "MANUAL", "enable": False}]
        },
    }
    if subtype is not None:
        data["operationModeSubType"] = subtype
    return {"data": data}


async def _accept_profile_write(*, on_profile_dispatch, **_):
    on_profile_dispatch()
    return {}


@pytest.mark.asyncio
async def test_refresh_battery_site_settings_parses_flags(coordinator_factory) -> None:
    coord = coordinator_factory()
    coord.client.battery_site_settings = AsyncMock(
        return_value={
            "data": {
                "showProduction": True,
                "showConsumption": True,
                "showChargeFromGrid": True,
                "showSavingsMode": True,
                "showAiOptiSavingsMode": True,
                "showStormGuard": True,
                "showFullBackup": False,
                "showBatteryBackupPercentage": True,
                "isChargingModesEnabled": True,
                "hasEncharge": True,
                "hasEnpower": False,
                "countryCode": "US",
                "region": "CA",
                "locale": "en-US",
                "timezone": "America/Los_Angeles",
                "featureDetails": {"HEMS_EV_Custom_Schedule": True},
                "userDetails": {"isOwner": True, "isInstaller": False},
                "siteStatus": {"code": "normal", "text": "Normal", "severity": "info"},
            }
        }
    )

    await coord._async_refresh_battery_site_settings(force=True)  # noqa: SLF001

    assert coord.battery_has_encharge is True
    assert coord.battery_has_enpower is False
    assert coord.battery_is_charging_modes_enabled is True
    assert coord.battery_show_storm_guard is True
    assert coord.battery_show_production is True
    assert coord.battery_show_consumption is True
    assert coord.battery_country_code == "US"
    assert coord.battery_region == "CA"
    assert coord.battery_locale == "en-US"
    assert coord.battery_timezone == "America/Los_Angeles"
    assert coord.battery_feature_details == {"HEMS_EV_Custom_Schedule": True}
    assert coord.battery_user_is_owner is True
    assert coord.battery_user_is_installer is False
    assert coord.battery_site_status_code == "normal"
    assert coord.battery_profile_option_keys == [
        "self-consumption",
        "cost_savings",
        "ai_optimisation",
    ]


@pytest.mark.asyncio
async def test_refresh_battery_site_settings_parses_ai_optimisation_flag(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord.client.battery_site_settings = AsyncMock(
        return_value={
            "data": {
                "showChargeFromGrid": True,
                "showSavingsMode": False,
                "showAiOptiSavingsMode": True,
                "isEmea": False,
                "showFullBackup": True,
                "showBatteryBackupPercentage": True,
                "hasEncharge": True,
                "hasEnpower": True,
                "userDetails": {"isOwner": True, "isInstaller": False},
            }
        }
    )

    await coord._async_refresh_battery_site_settings(force=True)  # noqa: SLF001

    assert coord._battery_show_ai_optimisation_mode is True  # noqa: SLF001
    assert coord.battery_is_emea is False
    assert coord.battery_profile_option_keys == [
        "self-consumption",
        "ai_optimisation",
        "backup_only",
    ]
    assert coord.battery_profile_option_labels["ai_optimisation"] == "AI Optimisation"


@pytest.mark.asyncio
async def test_set_system_profile_uses_remembered_reserve(coordinator_factory) -> None:
    coord = coordinator_factory()
    # Isolate API validation from the separately tested confirmation guard.
    coord.control_updates = None
    coord._battery_show_charge_from_grid = True  # noqa: SLF001
    coord._battery_show_savings_mode = True  # noqa: SLF001
    coord._battery_show_ai_opti_savings_mode = True  # noqa: SLF001
    coord._battery_show_full_backup = True  # noqa: SLF001
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    coord._battery_profile_reserve_memory["cost_savings"] = 35  # noqa: SLF001
    coord._battery_profile_reserve_memory["ai_optimisation"] = 12  # noqa: SLF001
    coord.async_request_refresh = AsyncMock()
    coord.kick_fast = MagicMock()
    coord.client.set_battery_profile = AsyncMock(return_value={"message": "success"})

    await coord.battery_runtime.async_set_system_profile("cost_savings")

    coord.client.set_battery_profile.assert_awaited_once()
    kwargs = coord.client.set_battery_profile.await_args.kwargs
    assert kwargs["profile"] == "cost_savings"
    assert kwargs["battery_backup_percentage"] == 35
    assert kwargs["devices"] is None
    assert coord.battery_pending_profile == "cost_savings"
    assert coord.battery_pending_backup_percentage == 35
    assert coord._battery_pending_require_exact_settings is False  # noqa: SLF001

    # Unknown regional profile should remain selectable as passthrough.
    coord.client.set_battery_profile.reset_mock()
    coord._battery_profile_last_write_mono = time.monotonic() - 10  # noqa: SLF001
    coord._battery_profile = "regional_special"  # noqa: SLF001
    await coord.battery_runtime.async_set_system_profile("regional_special")
    kwargs = coord.client.set_battery_profile.await_args.kwargs
    assert kwargs["profile"] == "regional_special"
    assert kwargs["battery_backup_percentage"] == 20

    coord.client.set_battery_profile.reset_mock()
    coord._battery_profile_last_write_mono = time.monotonic() - 10  # noqa: SLF001
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    await coord.battery_runtime.async_set_system_profile("ai_optimisation")
    kwargs = coord.client.set_battery_profile.await_args.kwargs
    assert kwargs["profile"] == "ai_optimisation"
    assert kwargs["battery_backup_percentage"] == 12
    assert kwargs["operation_mode_sub_type"] == "prioritize-energy"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario",
    [
        "stale",
        "regional",
        "early",
        "retry_after_hint",
        "still_stale",
        "read_failed",
        "current",
        "partial_initial",
        "unknown_initial",
        "different_initial",
        "unmatched",
        "unavailable",
        "cooldown",
        "ticket_cooldown",
        "ticket_cooldown_before_dispatch",
        "pre_accept_value",
        "pre_accept_profile",
        "replaced",
        "cancelled",
        "expired",
        "timeout",
    ],
)
async def test_system_profile_mqtt_wakes_one_read_after_normal_refresh(
    coordinator_factory, monkeypatch, scenario
) -> None:
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    previous_profile = "regional" if scenario == "regional" else "backup_only"
    old = _profile_payload(profile=previous_profile, reserve=100)
    requested = _profile_payload()
    runtime.parse_battery_profile_payload(old)
    coord._battery_supports_mqtt = True
    coord._battery_user_is_owner = True
    coord._battery_show_savings_mode = True
    coord.kick_fast = MagicMock()
    subscribed = asyncio.Event()
    release = asyncio.Event()
    message_delivered = asyncio.Event()
    ticket_allowed = True
    if scenario == "retry_after_hint":
        monkeypatch.setattr(battery_runtime_mod.time, "time_ns", lambda: 10_000_000_000)
    second_read = {
        "still_stale": old,
        "read_failed": aiohttp.ClientConnectionError("test connection lost"),
    }.get(scenario, requested)
    first_read = {
        "current": requested,
        "partial_initial": {"data": {"stormGuardState": "disabled"}},
        "unknown_initial": _profile_payload(profile="unknown"),
        "different_initial": _profile_payload(profile="cost_savings"),
    }.get(scenario, old)
    first_reads = (
        [requested, first_read] if scenario == "pre_accept_profile" else [first_read]
    )
    coord.client.storm_guard_profile = AsyncMock(
        side_effect=[*first_reads, second_read]
    )
    monkeypatch.setattr(
        coord,
        "endpoint_family_can_refresh_readback",
        lambda family: (family != "mqtt_signed_url" or ticket_allowed)
        and (scenario, family)
        not in {("cooldown", "storm_guard"), ("ticket_cooldown", "mqtt_signed_url")},
    )

    async def listen(*, on_subscribed, current_dispatch, **_):
        nonlocal ticket_allowed
        if scenario == "timeout":
            await release.wait()
        if scenario == "unavailable":
            return None
        if scenario == "ticket_cooldown_before_dispatch":
            ticket_allowed = False
        check_enlighten_read_admission()
        if scenario == "pre_accept_value":
            coord.control_updates.observe(
                "system_profile",
                None,
                {"profile_key": "self-consumption", "profile_ready": True},
                coord.control_updates.read_tokens(),
            )
        assert current_dispatch() is None
        subscribed.set()
        on_subscribed()
        await release.wait()
        dispatch = current_dispatch()
        assert dispatch is not None
        message_delivered.set()
        return None if scenario in {"unmatched", "pre_accept_value"} else dispatch

    async def write(*, on_profile_dispatch, **_):
        assert subscribed.is_set() is (
            scenario
            not in {
                "timeout",
                "unavailable",
                "ticket_cooldown",
                "ticket_cooldown_before_dispatch",
            }
        )
        on_profile_dispatch()
        if scenario in {"early", "retry_after_hint"}:
            release.set()
            await asyncio.wait_for(message_delivered.wait(), timeout=5)
            coord.client.storm_guard_profile.assert_not_awaited()
        if scenario == "retry_after_hint":
            on_profile_dispatch()
        if scenario == "pre_accept_profile":
            assert await runtime.async_refresh_storm_guard_profile(force=True)
        return {"message": "success"}

    async def first_refresh():
        await runtime.async_refresh_storm_guard_profile(force=True)

    coord.client.wait_for_battery_profile_readback_signal = AsyncMock(
        side_effect=listen
    )
    coord.client.set_battery_profile = AsyncMock(side_effect=write)
    coord.async_request_refresh = AsyncMock(side_effect=first_refresh)
    if scenario == "timeout":
        monkeypatch.setattr(
            battery_runtime_mod, "_SYSTEM_PROFILE_MQTT_SETUP_TIMEOUT_S", 0.001
        )

    await runtime.async_set_system_profile("self-consumption")
    assert coord.client.storm_guard_profile.await_count == len(first_reads)
    assert coord.battery_displayed_profile == (
        "self-consumption"
        if scenario in {"current", "pre_accept_value", "pre_accept_profile"}
        else previous_profile
    )
    if scenario == "ticket_cooldown":
        coord.client.wait_for_battery_profile_readback_signal.assert_not_awaited()
    if scenario in {"timeout", "unavailable"}:
        assert (
            coord.endpoint_family_next_retry_mono("mqtt_signed_url") > time.monotonic()
        )
    if scenario == "replaced":
        runtime.set_battery_pending(profile="cost_savings", reserve=20, sub_type=None)
    if scenario == "cancelled":
        runtime.clear_battery_pending()
    update = coord.control_updates.updates[("system_profile", None)]
    if scenario == "pre_accept_profile":
        assert update.status == "pending"
    if scenario == "expired":
        update.status = "unconfirmed"
    tasks = tuple(coord._entry_background_tasks)
    release.set()
    await asyncio.gather(*tasks)

    coord.client.set_battery_profile.assert_awaited_once()
    expected_reads = len(first_reads)
    if scenario in {
        "stale",
        "regional",
        "early",
        "pre_accept_profile",
        "still_stale",
        "read_failed",
    }:
        expected_reads += 1
    assert coord.client.storm_guard_profile.await_count == expected_reads
    assert update.status == (
        "confirmed"
        if scenario in {"stale", "regional", "early", "current", "pre_accept_profile"}
        else "unconfirmed" if scenario == "expired" else "pending"
    )
    assert not update.enphase_reported_success
    assert coord.battery_displayed_profile == (
        "self-consumption"
        if scenario
        in {
            "stale",
            "regional",
            "early",
            "current",
            "pre_accept_value",
            "pre_accept_profile",
        }
        else previous_profile
    )


@pytest.mark.asyncio
async def test_reapplying_system_profile_requires_post_write_readback(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    profile = _profile_payload()
    runtime.parse_battery_profile_payload(profile)
    coord._battery_user_is_owner = True
    coord._battery_supports_mqtt = True
    coord.kick_fast = MagicMock()
    coord.async_request_refresh = AsyncMock()
    coord.client.wait_for_battery_profile_readback_signal = AsyncMock()
    coord.client.storm_guard_profile = AsyncMock(return_value=profile)
    select = SystemProfileSelect(coord)

    async def write(*, on_profile_dispatch, **_):
        on_profile_dispatch()
        assert await runtime.async_refresh_storm_guard_profile(force=True)
        return {}

    coord.client.set_battery_profile = AsyncMock(side_effect=write)
    await runtime.async_set_system_profile("self-consumption")
    coord.client.wait_for_battery_profile_readback_signal.assert_not_awaited()
    assert select.extra_state_attributes["control_update_status"] == "pending"

    assert await runtime.async_refresh_storm_guard_profile(force=True)
    assert select.extra_state_attributes["control_update_status"] == "confirmed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario",
    [
        "write_error",
        "retired",
        "busy",
        "revoked",
        "unknown_access",
        "cancelled",
        "retired_after_dispatch",
        "cancelled_after_dispatch",
    ],
)
async def test_system_profile_mqtt_retires_listener_when_write_cannot_continue(
    coordinator_factory, scenario
) -> None:
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    runtime.parse_battery_profile_payload(
        _profile_payload(profile="backup_only", reserve=100)
    )
    coord._battery_supports_mqtt = True
    coord._battery_user_is_owner = True
    stopped = asyncio.Event()

    async def listen(*, on_subscribed, **_):
        if scenario == "retired":
            coord.mark_runtime_stopped()
        elif scenario == "busy":
            coord._battery_system_task = True
        elif scenario in {"revoked", "unknown_access"}:
            coord._battery_user_is_owner = False if scenario == "revoked" else None
            coord._battery_user_is_installer = False
        elif scenario == "cancelled":
            coord.control_updates.cancel_group("battery_profile")
        on_subscribed()
        try:
            await asyncio.Future()
        finally:
            stopped.set()

    coord.client.wait_for_battery_profile_readback_signal = AsyncMock(
        side_effect=listen
    )

    async def write(*, on_profile_dispatch, **_):
        on_profile_dispatch()
        if scenario == "write_error":
            raise RuntimeError("write error")
        if scenario == "retired_after_dispatch":
            coord.mark_runtime_stopped()
        else:
            coord.control_updates.cancel_group("battery_profile")
        return {}

    coord.client.set_battery_profile = AsyncMock(side_effect=write)
    coord.async_request_refresh = AsyncMock()

    if scenario in {"retired_after_dispatch", "cancelled_after_dispatch"}:
        await runtime.async_set_system_profile("self-consumption")
    else:
        error_type = {
            "retired": asyncio.CancelledError,
            "write_error": RuntimeError,
        }.get(scenario, ServiceValidationError)
        with pytest.raises(error_type):
            await runtime.async_set_system_profile("self-consumption")

    assert stopped.is_set()
    assert coord.client.set_battery_profile.await_count == (
        1
        if scenario
        in {"write_error", "retired_after_dispatch", "cancelled_after_dispatch"}
        else 0
    )
    coord.async_request_refresh.assert_not_awaited()
    assert coord.battery_pending_profile is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario",
    ["queued", "slow", "read_timeout", "no_stream", "live_gap", "partial_before_write"],
)
async def test_system_profile_mqtt_follows_the_actual_profile_read(
    coordinator_factory, monkeypatch, scenario
) -> None:
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    old = _profile_payload(profile="backup_only", reserve=100)
    runtime.parse_battery_profile_payload(old)
    runtime.parse_battery_status_payload(
        {
            "included_count": 1,
            "excluded_count": 0,
            "storages": [{"id": "123", "battery_mode": "Full Backup"}],
        }
    )
    coord._battery_supports_mqtt = True
    coord._battery_user_is_owner = True
    coord.kick_fast = MagicMock()
    profile_read = asyncio.Event()
    finish_refresh = asyncio.Event()
    release_mqtt = asyncio.Event()
    mqtt_delivered = asyncio.Event()
    refresh_queued = scenario != "slow"
    read_timeout = scenario == "read_timeout"
    no_stream = scenario == "no_stream"
    if read_timeout:
        monkeypatch.setattr(
            battery_runtime_mod, "_SYSTEM_PROFILE_FIRST_READ_TIMEOUT_S", 0.001
        )
    coord.client.set_battery_profile = AsyncMock(side_effect=_accept_profile_write)
    coord.client.storm_guard_profile = AsyncMock(
        side_effect=[_profile_payload()] if no_stream else [old, _profile_payload()]
    )

    async def listen(*, on_subscribed, current_dispatch, **_):
        if no_stream:
            mqtt_delivered.set()
            return None
        on_subscribed()
        await release_mqtt.wait()
        mqtt_delivered.set()
        return current_dispatch()

    async def coordinator_refresh():
        if refresh_queued:
            return
        await runtime.async_refresh_storm_guard_profile(force=True)
        profile_read.set()
        await finish_refresh.wait()

    coord.client.wait_for_battery_profile_readback_signal = AsyncMock(
        side_effect=listen
    )
    coord.async_request_refresh = AsyncMock(side_effect=coordinator_refresh)
    select = SystemProfileSelect(coord)
    if scenario == "partial_before_write":
        runtime.parse_battery_status_payload(
            {
                "storages": [{"id": "123", "battery_mode": "Savings"}],
                "included_count": 2,
            }
        )
        assert not runtime.live_system_profile_is_explicit
    write = asyncio.create_task(runtime.async_set_system_profile("self-consumption"))
    try:
        if refresh_queued:
            await write
        else:
            await asyncio.wait_for(profile_read.wait(), timeout=5)

        if scenario == "live_gap":
            coord.client.battery_status = AsyncMock(return_value={"storages": []})
            assert await runtime.async_refresh_battery_status(force=True)
            assert coord.battery_live_profile is None
            assert coord.battery_configuration_profile == "backup_only"
            assert select.current_option == "Self-Consumption"

        release_mqtt.set()
        await asyncio.wait_for(mqtt_delivered.wait(), timeout=5)
        if refresh_queued and not read_timeout:
            coord.client.storm_guard_profile.assert_not_awaited()
            assert await runtime.async_refresh_storm_guard_profile(force=True)
        await asyncio.gather(*tuple(coord._entry_background_tasks))

        assert coord.client.storm_guard_profile.await_count == (
            0 if read_timeout else 1 if no_stream else 2
        )
        assert coord.battery_live_profile == (
            None
            if scenario == "live_gap"
            else "cost_savings" if scenario == "partial_before_write" else "backup_only"
        )
        assert select.current_option == "Self-Consumption"
        update = coord.control_updates.updates[("system_profile", None)]
        assert update.status == ("pending" if read_timeout else "confirmed")
        if not read_timeout:
            stale_live = {"storages": [{"id": "123", "battery_mode": "Full Backup"}]}
            coord.client.battery_status = AsyncMock(return_value=stale_live)
            assert await runtime.async_refresh_battery_status(force=True)
            assert select.current_option == "Self-Consumption"
            if no_stream:
                coord.client.storm_guard_profile = AsyncMock(return_value=old)
                assert await runtime.async_refresh_storm_guard_profile(force=True)
            else:
                coord.client.battery_status.return_value = {
                    "storages": [{"id": "123", "battery_mode": "Self-Consumption"}]
                }
                assert await runtime.async_refresh_battery_status(force=True)
                coord.client.battery_status.return_value = stale_live
                assert await runtime.async_refresh_battery_status(force=True)
                assert select.current_option == "Self-Consumption"

                last_report = int(time.time()) + 2
                batteries = (
                    ("123", "124") if scenario == "partial_before_write" else ("123",)
                )
                coord.client.battery_status.return_value = {
                    "included_count": len(batteries),
                    "excluded_count": 0,
                    "storages": [
                        {
                            "id": battery,
                            "battery_mode": "Self-Consumption",
                            "last_report": last_report,
                        }
                        for battery in batteries
                    ],
                }
                assert await runtime.async_refresh_battery_status(force=True)
                assert await runtime.async_refresh_battery_status(force=True)
                coord.client.battery_status.return_value = {
                    "storages": [{"id": "123", "battery_mode": "Savings"}]
                }
                assert await runtime.async_refresh_battery_status(force=True)
                assert select.current_option == "Self-Consumption"
                coord.client.battery_status.return_value = {
                    "storages": [
                        {
                            "id": "123",
                            "battery_mode": "Full Backup",
                            "last_report": last_report - 10,
                        }
                    ]
                }
                assert await runtime.async_refresh_battery_status(force=True)
                assert select.current_option == "Self-Consumption"
                coord.client.battery_status.return_value = {
                    "storages": [
                        {
                            "id": battery,
                            "battery_mode": "Full Backup",
                            "last_report": last_report + 1,
                        }
                        for battery in batteries
                    ]
                }
                assert await runtime.async_refresh_battery_status(force=True)
            assert select.current_option == "Full Backup"
        if not refresh_queued:
            assert not write.done()
    finally:
        finish_refresh.set()
        await write


@pytest.mark.asyncio
async def test_system_profile_rate_limited_ticket_keeps_polling(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    runtime.parse_battery_profile_payload(
        _profile_payload(profile="backup_only", reserve=100)
    )
    coord._battery_supports_mqtt = True
    coord._battery_user_is_owner = True
    coord.kick_fast = MagicMock()
    coord.async_request_refresh = AsyncMock()
    coord.client.set_battery_profile = AsyncMock(return_value={})
    coord.client.battery_mqtt_signed_url = AsyncMock(
        side_effect=aiohttp.ClientResponseError(
            MagicMock(), (), status=429, headers={"Retry-After": "120"}
        )
    )
    await runtime.async_set_system_profile("self-consumption")

    retry = coord.endpoint_family_next_retry_mono("mqtt_signed_url")
    assert retry is not None and 110 < retry - time.monotonic() <= 120
    assert not coord.endpoint_family_can_refresh_readback("mqtt_signed_url")
    coord.client.storm_guard_profile = AsyncMock(return_value=_profile_payload())
    assert await runtime.async_refresh_storm_guard_profile(force=True)
    assert coord.battery_displayed_profile == "self-consumption"

    coord._battery_show_full_backup = True
    coord._battery_profile_last_write_mono = None
    await runtime.async_set_system_profile("backup_only")
    coord.client.battery_mqtt_signed_url.assert_awaited_once()
    assert coord.client.set_battery_profile.await_count == 2
    assert coord.async_request_refresh.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "initial,target,before,after",
    [
        ("ai_optimisation", "self-consumption", "Smart", "Green"),
        ("ai_optimisation", "self-consumption", "Smart", "Smart"),
        ("self-consumption", "ai_optimisation", "Green", "Smart"),
    ],
)
async def test_confirmed_profile_refreshes_manual_charger_choices(
    coordinator_factory, initial, target, before, after
):
    coord = coordinator_factory()
    sn = coord.iter_serials()[0]
    runtime = coord.battery_runtime
    runtime.parse_battery_profile_payload(_profile_payload(profile=initial))
    coord._battery_show_ai_optimisation_mode = True
    coord._battery_user_is_owner = True
    coord.client.set_battery_profile = AsyncMock(side_effect=_accept_profile_write)
    coord.client.storm_guard_profile = AsyncMock(
        return_value=_profile_payload(profile=target)
    )
    coord.async_request_refresh = AsyncMock()
    coord.kick_fast = MagicMock()
    modes = {
        "manualCharging": {"enabled": True, "chargingMode": "MANUAL_CHARGING"},
        f"{before.lower()}Charging": {"enabled": False},
    }
    coord.client._json = AsyncMock(return_value={"data": {"modes": modes}})
    await coord.evse_runtime.async_get_charge_mode(sn)
    select = ChargeModeSelect(coord, sn)
    assert select.options == ["Manual", "Scheduled", before]
    del modes["manualCharging"]  # Choices can arrive without an enabled mode.
    modes[f"{before.lower()}Charging"]["isHidden"] = True
    modes[f"{after.lower()}Charging"] = {"enabled": False}
    coord.client._json.reset_mock()
    await runtime.async_set_system_profile(target)
    coord.client._json.assert_not_awaited()
    seen = []
    coord.async_add_listener(lambda: seen.append(select.options))
    assert await runtime.async_refresh_storm_guard_profile(force=True)
    await coord.hass.async_block_till_done()
    assert seen[-1] == ["Manual", "Scheduled", after]
    assert select.current_option == "Manual"
    assert await runtime.async_refresh_storm_guard_profile(force=True)
    await coord.hass.async_block_till_done()
    coord.client._json.assert_awaited_once()
    coord.client.set_charge_mode = AsyncMock(return_value={"status": "accepted"})
    await select.async_handle_select_option(after)
    coord.client.set_charge_mode.assert_awaited_once_with(
        sn, f"{after.upper()}_CHARGING", previous_mode="MANUAL_CHARGING"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("second_write", ["accepted", "failed"])
async def test_system_profile_select_displays_request_and_preserves_confirmed_mode(
    coordinator_factory, second_write
) -> None:
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    starting = _profile_payload(profile="ai_optimisation")
    starting["data"]["rbdControl"] = {"show": True, "locked": True, "enabled": True}
    runtime.parse_battery_profile_payload(starting)
    runtime.parse_battery_status_payload(
        {"storages": [{"id": "123", "battery_mode": "AI Optimisation"}]}
    )
    coord._battery_show_full_backup = True
    coord._battery_user_is_owner = True
    coord._battery_rbd_schedule_enabled = False
    coord.client.set_battery_profile = AsyncMock(return_value={})
    coord.client.storm_guard_profile = AsyncMock(return_value=_profile_payload())
    coord.async_request_refresh = AsyncMock()
    coord.kick_fast = MagicMock()
    select = SystemProfileSelect(coord)
    restrict_discharge = RestrictBatteryDischargeScheduleSwitch(coord)

    await runtime.async_set_system_profile("self-consumption")
    assert await runtime.async_refresh_storm_guard_profile(force=True)
    assert select.current_option == "Self-Consumption"
    assert coord.battery_live_profile == "ai_optimisation"
    assert coord.battery_ai_optimisation_active
    assert restrict_discharge.is_on

    async def write(*, on_profile_dispatch, **_):
        assert select.current_option == "Full Backup"
        assert coord.battery_configuration_profile == "self-consumption"
        on_profile_dispatch()
        if second_write == "failed":
            raise RuntimeError("Profile write failed")
        return {}

    coord.client.set_battery_profile.side_effect = write
    coord._battery_profile_last_write_mono = None
    if second_write == "failed":
        with pytest.raises(RuntimeError, match="Profile write failed"):
            await runtime.async_set_system_profile("backup_only")
    else:
        await runtime.async_set_system_profile("backup_only")
    assert select.current_option == (
        "Self-Consumption" if second_write == "failed" else "Full Backup"
    )
    assert coord.battery_configuration_profile == "self-consumption"
    assert restrict_discharge.is_on


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_replacement", [False, True])
async def test_ambiguous_savings_telemetry_does_not_confirm_profile(
    coordinator_factory, failed_replacement
) -> None:
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    savings = _profile_payload(profile="cost_savings")
    ai = _profile_payload(profile="ai_optimisation", subtype="prioritize-energy")
    runtime.parse_battery_profile_payload(savings)
    coord._battery_show_savings_mode = True
    coord._battery_show_ai_optimisation_mode = True
    coord._battery_show_full_backup = True
    coord._battery_supports_mqtt = True
    coord._battery_user_is_owner = True
    coord.kick_fast = MagicMock()
    coord.async_request_refresh = AsyncMock()
    coord.client.set_battery_profile = AsyncMock(side_effect=_accept_profile_write)
    coord.client.storm_guard_profile = AsyncMock(side_effect=[savings, ai])
    coord.client.battery_status = AsyncMock(
        return_value={"storages": [{"id": "123", "battery_mode": "Savings"}]}
    )
    deliver = asyncio.Event()

    async def listen(*, on_subscribed, current_dispatch, **_):
        on_subscribed()
        await deliver.wait()
        return current_dispatch()

    coord.client.wait_for_battery_profile_readback_signal = AsyncMock(
        side_effect=listen
    )
    select = SystemProfileSelect(coord)
    await runtime.async_set_system_profile("ai_optimisation")
    if failed_replacement:
        first = coord.control_updates.updates[("system_profile", None)]
        first.status = "unconfirmed"
        coord._battery_profile_last_write_mono = None
        coord._battery_supports_mqtt = False
        coord.client.set_battery_profile.side_effect = RuntimeError(
            "Profile write rejected"
        )
        with pytest.raises(RuntimeError, match="Profile write rejected"):
            await runtime.async_set_system_profile("backup_only")
    assert await runtime.async_refresh_battery_status(force=True)
    assert await runtime.async_refresh_storm_guard_profile(force=True)
    assert coord.battery_pending_profile == "ai_optimisation"
    assert coord.battery_configuration_profile == "cost_savings"
    assert select.current_option == (
        "Savings" if failed_replacement else "AI Optimisation"
    )
    assert select.extra_state_attributes["control_update_status"] == (
        "failed" if failed_replacement else "pending"
    )

    deliver.set()
    await asyncio.gather(*tuple(coord._entry_background_tasks))
    if failed_replacement:
        coord.client.storm_guard_profile.assert_awaited_once()
        assert coord.battery_profile == "cost_savings"
        assert await runtime.async_refresh_storm_guard_profile(force=True)
        assert coord.battery_profile == "ai_optimisation"
        assert select.current_option == "AI Optimisation"
        assert select.extra_state_attributes["control_update_status"] == "failed"
        return
    assert coord.client.storm_guard_profile.await_count == 2
    assert select.current_option == "AI Optimisation"
    assert select.extra_state_attributes["control_update_status"] == "confirmed"
    assert await runtime.async_refresh_battery_status(force=True)
    assert runtime.confirmed_system_profile == "ai_optimisation"
    coord.client.battery_status.return_value = {
        "storages": [{"id": "123", "battery_mode": "AI Optimization"}]
    }
    assert await runtime.async_refresh_battery_status(force=True)
    assert runtime.confirmed_system_profile == "ai_optimisation"


@pytest.mark.asyncio
@pytest.mark.parametrize("live_label", ["AI Optimisation", "ai-optimization"])
async def test_explicit_live_ai_mode_can_confirm_profile(
    coordinator_factory, live_label
) -> None:
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    runtime.parse_battery_profile_payload(_profile_payload(profile="cost_savings"))
    coord._battery_show_ai_optimisation_mode = True
    coord._battery_user_is_owner = True
    coord.kick_fast = MagicMock()
    coord.async_request_refresh = AsyncMock()
    coord.client.set_battery_profile = AsyncMock(return_value={})
    last_report = int(time.time())
    coord.client.battery_status = AsyncMock(
        return_value={
            "included_count": 2,
            "excluded_count": 0,
            "storages": [
                {
                    "id": "123",
                    "serial_number": "123456789001",
                    "battery_mode": live_label,
                    "last_report": last_report,
                },
                {
                    "id": "124",
                    "serial_number": "123456789002",
                    "battery_mode": live_label,
                    "last_report": last_report + 20,
                },
            ],
        }
    )
    select = SystemProfileSelect(coord)
    await runtime.async_set_system_profile("ai_optimisation")
    assert await runtime.async_refresh_battery_status(force=True)
    assert coord.battery_pending_profile is None
    assert select.current_option == "AI Optimisation"
    assert select.extra_state_attributes["control_update_status"] == "confirmed"
    coord.client.battery_status.return_value = {
        "storages": [
            {"id": "123", "battery_mode": "Savings", "last_report": last_report},
            {"id": "124", "battery_mode": "Savings", "last_report": last_report + 20},
        ]
    }
    assert await runtime.async_refresh_battery_status(force=True)
    assert select.current_option == "AI Optimisation"
    coord.client.battery_status.return_value = {
        "storages": [
            {"id": "123", "battery_mode": "Full Backup"},
            {"serial_number": "123456789002", "battery_mode": "Full Backup"},
        ]
    }
    assert await runtime.async_refresh_battery_status(force=True)
    assert select.current_option == "AI Optimisation"
    first_battery = {
        "id": "123",
        "battery_mode": "Full Backup",
        "last_report": last_report + 1,
    }
    second_battery = {
        "id": "124",
        "battery_mode": "Full Backup",
        "last_report": last_report + 10,
    }
    coord.client.battery_status.return_value = {
        "storages": [first_battery, second_battery]
    }
    assert await runtime.async_refresh_battery_status(force=True)
    assert select.current_option == "AI Optimisation"

    first_battery["last_report"] = last_report
    second_battery["last_report"] = last_report + 20
    assert await runtime.async_refresh_battery_status(force=True)
    assert select.current_option == "AI Optimisation"

    first_battery["last_report"] = last_report + 1
    second_battery["last_report"] = last_report + 21
    assert await runtime.async_refresh_battery_status(force=True)
    assert select.current_option == "Full Backup"


@pytest.mark.parametrize(
    ("id_mode", "id_at", "combined_mode", "combined_at", "current"),
    [
        (None, None, "Full Backup", 10, False),
        ("Full Backup", 10, "Full Backup", 15, False),
        ("Full Backup", 20, "Full Backup", 20, False),
        ("Self-Consumption", 20, "Self-Consumption", 20, True),
        ("Full Backup", 25, "Full Backup", 24, False),
    ],
)
def test_profile_report_history_follows_linked_battery_identifiers(
    coordinator_factory, id_mode, id_at, combined_mode, combined_at, current
) -> None:
    runtime = coordinator_factory().battery_runtime
    last_report = int(time.time())
    serial = {"serial_number": "123456789001"}
    battery_id = {"id": "123"}

    def observe(identity, mode, age):
        runtime.parse_battery_status_payload(
            {
                "storages": [
                    {
                        **identity,
                        "battery_mode": mode,
                        "last_report": last_report + age,
                    }
                ]
            }
        )

    observe(serial, "Self-Consumption", 20)
    if id_at is not None:
        observe(battery_id, id_mode, id_at)
    observe({**serial, **battery_id}, combined_mode, combined_at)
    assert runtime.live_system_profile_is_explicit is current

    observe(serial, "Full Backup", 30)
    assert runtime.live_system_profile_is_explicit


@pytest.mark.asyncio
async def test_linking_identifiers_preserves_undated_profile_evidence(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    old = _profile_payload(profile="backup_only", reserve=100)
    runtime.parse_battery_profile_payload(old)
    coord._battery_user_is_owner = True
    coord.kick_fast = MagicMock()
    coord.async_request_refresh = AsyncMock()
    coord.client.set_battery_profile = AsyncMock(return_value={})
    coord.client.storm_guard_profile = AsyncMock(return_value=old)
    target = {"serial_number": "123456789001", "battery_mode": "Self-Consumption"}
    runtime.parse_battery_status_payload(
        {"storages": [{"id": "123", "battery_mode": "Full Backup"}]}
    )
    runtime.parse_battery_status_payload({"storages": [target]})
    runtime.parse_battery_status_payload(
        {"storages": [{"id": "123", "serial_number": "123456789001"}]}
    )

    await runtime.async_set_system_profile("self-consumption")
    coord.client.battery_status = AsyncMock(return_value={"storages": [target]})
    assert await runtime.async_refresh_battery_status(force=True)
    assert await runtime.async_refresh_storm_guard_profile(force=True)
    select = SystemProfileSelect(coord)
    assert select.extra_state_attributes["control_update_status"] == "pending"
    assert coord.battery_profile == "backup_only"


@pytest.mark.asyncio
@pytest.mark.parametrize("include_last_report", [False, True])
async def test_pre_write_live_mode_cannot_confirm_a_new_profile_request(
    coordinator_factory, include_last_report
) -> None:
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    old = _profile_payload(profile="backup_only", reserve=100)
    runtime.parse_battery_profile_payload(old)
    coord._battery_user_is_owner = True
    coord.kick_fast = MagicMock()
    coord.async_request_refresh = AsyncMock()
    coord.client.storm_guard_profile = AsyncMock(return_value=old)
    battery = {"id": "123", "battery_mode": "Self-Consumption"}
    if include_last_report:
        battery["last_report"] = int(time.time()) - 30
    coord.client.battery_status = AsyncMock(
        return_value={"included_count": 1, "excluded_count": 0, "storages": [battery]}
    )

    async def write(*, on_profile_dispatch, **_):
        on_profile_dispatch()
        return {}

    coord.client.set_battery_profile = AsyncMock(side_effect=write)
    assert await runtime.async_refresh_battery_status(force=True)
    coord.client.battery_status.return_value = {"storages": []}
    assert await runtime.async_refresh_battery_status(force=True)
    assert coord.battery_live_profile is None
    await runtime.async_set_system_profile("self-consumption")
    coord.client.battery_status.return_value = {"storages": [battery]}
    assert await runtime.async_refresh_battery_status(force=True)
    assert await runtime.async_refresh_storm_guard_profile(force=True)
    assert coord.battery_profile == "backup_only"
    assert coord.battery_pending_profile == "self-consumption"
    select = SystemProfileSelect(coord)
    assert select.extra_state_attributes["control_update_status"] == "pending"

    if include_last_report:
        battery.pop("last_report")
        assert await runtime.async_refresh_battery_status(force=True)
        assert select.extra_state_attributes["control_update_status"] == "pending"
    battery["last_report"] = int(time.time()) + 120
    assert await runtime.async_refresh_battery_status(force=True)
    assert select.extra_state_attributes["control_update_status"] == "pending"
    battery["last_report"] = int(time.time()) + 2
    assert await runtime.async_refresh_battery_status(force=True)
    assert coord.battery_pending_profile is None
    assert select.extra_state_attributes["control_update_status"] == "confirmed"


@pytest.mark.asyncio
@pytest.mark.parametrize("incomplete", [False, True])
@pytest.mark.parametrize(
    "setup_report", ["unseen", "undated", "dated", "dated_without_mode"]
)
async def test_profile_dispatch_excludes_reports_seen_during_subscription(
    coordinator_factory, incomplete, setup_report
) -> None:
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    old = _profile_payload(profile="backup_only", reserve=100)
    runtime.parse_battery_profile_payload(old)
    coord._battery_supports_mqtt = True
    coord._battery_user_is_owner = True
    coord.kick_fast = MagicMock()
    coord.async_request_refresh = AsyncMock()
    coord.client.storm_guard_profile = AsyncMock(return_value=old)
    battery = {"id": "123", "battery_mode": "Self-Consumption"}
    dated = setup_report in {"dated", "dated_without_mode"}
    if dated:
        battery["last_report"] = int(time.time()) + 10
    coord.client.battery_status = AsyncMock()

    async def subscribe(*, on_subscribed, **_):
        if setup_report == "unseen":
            on_subscribed()
            return None
        sample = dict(battery)
        if setup_report == "dated_without_mode":
            sample.pop("battery_mode")
        coord.client.battery_status.return_value = {
            "included_count": 2 if incomplete else 1,
            "storages": [sample],
        }
        assert await runtime.async_refresh_battery_status(force=True)
        if dated:
            sample.pop("last_report")
            assert await runtime.async_refresh_battery_status(force=True)
        on_subscribed()
        return None

    async def write(*, on_profile_dispatch, **_):
        on_profile_dispatch()
        return {}

    coord.client.wait_for_battery_profile_readback_signal = AsyncMock(
        side_effect=subscribe
    )
    coord.client.set_battery_profile = AsyncMock(side_effect=write)
    await runtime.async_set_system_profile("self-consumption")
    coord.client.battery_status.return_value = {"storages": [battery]}
    assert await runtime.async_refresh_battery_status(force=True)
    assert await runtime.async_refresh_storm_guard_profile(force=True)
    select = SystemProfileSelect(coord)
    assert select.extra_state_attributes["control_update_status"] == "pending"
    assert coord.battery_profile == "backup_only"

    coord.client.storm_guard_profile.return_value = _profile_payload()
    assert await runtime.async_refresh_storm_guard_profile(force=True)
    assert select.extra_state_attributes["control_update_status"] == "confirmed"
    assert select.current_option == "Self-Consumption"


@pytest.mark.asyncio
async def test_confirmed_profile_rejects_replay_after_a_companion_write(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    runtime.parse_battery_profile_payload(
        _profile_payload(profile="backup_only", reserve=100)
    )
    runtime.parse_battery_status_payload(
        {
            "included_count": 1,
            "excluded_count": 0,
            "storages": [{"id": "123", "battery_mode": "Full Backup"}],
        }
    )
    coord._battery_user_is_owner = True
    coord.kick_fast = MagicMock()
    coord.async_request_refresh = AsyncMock()
    coord.client.storm_guard_profile = AsyncMock(return_value=_profile_payload())
    last_report = int(time.time()) - 10

    async def write(*, on_profile_dispatch, **_):
        on_profile_dispatch()
        return {}

    coord.client.set_battery_profile = AsyncMock(side_effect=write)
    await runtime.async_set_system_profile("self-consumption")
    assert await runtime.async_refresh_storm_guard_profile(force=True)
    coord.client.battery_status = AsyncMock(
        return_value={"storages": [{"id": "123", "battery_mode": "Self-Consumption"}]}
    )
    assert await runtime.async_refresh_battery_status(force=True)

    runtime.set_battery_pending(profile="self-consumption", reserve=25, sub_type=None)
    coord.client.battery_status.return_value = {
        "storages": [
            {"id": "123", "battery_mode": "Full Backup", "last_report": last_report},
        ]
    }
    assert await runtime.async_refresh_battery_status(force=True)
    assert SystemProfileSelect(coord).current_option == "Self-Consumption"
    assert coord.battery_profile == "self-consumption"


@pytest.mark.asyncio
async def test_cached_target_mode_does_not_count_as_live_catch_up(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    runtime.parse_battery_profile_payload(
        _profile_payload(profile="backup_only", reserve=100)
    )
    counts = {"included_count": 1, "excluded_count": 0}
    runtime.parse_battery_status_payload(
        {**counts, "storages": [{"id": "123", "battery_mode": "Self-Consumption"}]}
    )
    coord._battery_user_is_owner = True
    coord.kick_fast = MagicMock()
    coord.async_request_refresh = AsyncMock()
    coord.client.set_battery_profile = AsyncMock(side_effect=_accept_profile_write)
    coord.client.storm_guard_profile = AsyncMock(return_value=_profile_payload())
    coord.client.battery_status = AsyncMock()
    select = SystemProfileSelect(coord)
    await runtime.async_set_system_profile("self-consumption")
    assert await runtime.async_refresh_storm_guard_profile(force=True)

    last_report = int(time.time()) + 2

    async def refresh_live(label, seconds):
        coord.client.battery_status.return_value = {
            **counts,
            "storages": [
                {
                    "id": "123",
                    "battery_mode": label,
                    "last_report": last_report + seconds,
                }
            ],
        }
        assert await runtime.async_refresh_battery_status(force=True)

    await refresh_live("Full Backup", 0)
    assert select.current_option == "Self-Consumption"
    assert select.extra_state_attributes["control_update_status"] == "confirmed"
    snapshot = coord._build_integration_snapshot({})
    assert snapshot.battery_configuration_profile == "self-consumption"
    assert snapshot.features.battery["_battery_live_profile"] == "backup_only"

    await refresh_live("Self-Consumption", 1)
    await refresh_live("Full Backup", 2)
    assert select.current_option == "Full Backup"


@pytest.mark.asyncio
@pytest.mark.parametrize("link_seen", [False, True])
async def test_two_aliases_do_not_count_as_two_batteries_for_profile_confirmation(
    coordinator_factory, link_seen
) -> None:
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    runtime.parse_battery_profile_payload(
        _profile_payload(profile="backup_only", reserve=100)
    )
    coord._battery_user_is_owner = True
    coord.kick_fast = MagicMock()
    coord.async_request_refresh = AsyncMock()
    coord.client.set_battery_profile = AsyncMock(return_value={})
    device_id = {"id": "123"}
    serial = {"serial_number": "123456789001"}
    if link_seen:
        runtime.parse_battery_status_payload(
            {"storages": [{**device_id, **serial, "battery_mode": "Full Backup"}]}
        )

    await runtime.async_set_system_profile("self-consumption")
    sample = {"battery_mode": "Self-Consumption", "last_report": int(time.time())}
    second_identity = device_id if link_seen else {**device_id, **serial}
    coord.client.battery_status = AsyncMock(
        return_value={
            "included_count": 2,
            "excluded_count": 0,
            "storages": [{**serial, **sample}, {**second_identity, **sample}],
        }
    )
    assert await runtime.async_refresh_battery_status(force=True)
    assert coord.battery_pending_profile == "self-consumption"
    select = SystemProfileSelect(coord)
    assert select.extra_state_attributes["control_update_status"] == "pending"

    coord.client.battery_status.return_value = {
        "included_count": 2,
        "excluded_count": 0,
        "storages": [{**device_id, **serial, **sample}, {"id": "124", **sample}],
    }
    assert await runtime.async_refresh_battery_status(force=True)
    assert select.extra_state_attributes["control_update_status"] == "confirmed"


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["partial", "missing_mode", "split"])
async def test_mixed_live_reports_block_older_unanimous_profile_confirmation(
    coordinator_factory, scenario
) -> None:
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    runtime.parse_battery_profile_payload(
        _profile_payload(profile="backup_only", reserve=100)
    )
    coord._battery_user_is_owner = True
    coord.kick_fast = MagicMock()
    coord.async_request_refresh = AsyncMock()
    coord.client.set_battery_profile = AsyncMock(return_value={})
    coord.client.battery_status = AsyncMock()
    last_report = int(time.time())

    async def refresh(*reports):
        coord.client.battery_status.return_value = {
            "included_count": 2,
            "excluded_count": 0,
            "storages": [
                {
                    "id": str(device),
                    "battery_mode": mode,
                    "last_report": last_report + age if age is not None else None,
                }
                for device, mode, age in reports
            ],
        }
        assert await runtime.async_refresh_battery_status(force=True)

    await runtime.async_set_system_profile("self-consumption")
    newer = [(123, None if scenario == "missing_mode" else "Full Backup", 20)]
    if scenario != "partial":
        newer.append((124, "Self-Consumption", 20))
    await refresh(*newer)
    assert coord.battery_pending_profile == "self-consumption"

    await refresh((123, "Self-Consumption", None), (124, "Self-Consumption", 20))
    select = SystemProfileSelect(coord)
    assert select.extra_state_attributes["control_update_status"] == "pending"

    # Both rows match, but the first battery has reported a newer mode.
    await refresh((123, "Self-Consumption", 10), (124, "Self-Consumption", 21))
    assert select.extra_state_attributes["control_update_status"] == "pending"
    # The fresh peer in the previous poll must also have advanced its timestamp.
    await refresh((123, "Self-Consumption", 21), (124, "Self-Consumption", 20))
    assert select.extra_state_attributes["control_update_status"] == "pending"

    await refresh((123, "Self-Consumption", 22), (124, "Self-Consumption", 22))
    assert coord.battery_pending_profile is None
    assert select.current_option == "Self-Consumption"
    assert select.extra_state_attributes["control_update_status"] == "confirmed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "initial_status", ["unseen", "uncounted", "partial", "verified_then_expanded"]
)
async def test_uncounted_partial_battery_status_cannot_prove_site_profile(
    coordinator_factory, initial_status
) -> None:
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    runtime.parse_battery_profile_payload(
        _profile_payload(profile="backup_only", reserve=100)
    )
    if initial_status != "unseen":
        storages = [{"id": "123", "battery_mode": "Full Backup"}]
        initial = {"storages": storages}
        if initial_status == "partial":
            initial["included_count"] = 2
        if initial_status == "verified_then_expanded":
            initial.update(included_count=1, excluded_count=0)
        runtime.parse_battery_status_payload(initial)
    coord._battery_user_is_owner = True
    coord.kick_fast = MagicMock()
    coord.async_request_refresh = AsyncMock()
    coord.client.set_battery_profile = AsyncMock(side_effect=_accept_profile_write)
    await runtime.async_set_system_profile("self-consumption")
    sample = {"battery_mode": "Self-Consumption", "last_report": int(time.time()) + 2}
    uncounted = [{"id": "123", **sample}]
    if initial_status == "verified_then_expanded":
        uncounted.append({"id": "124", **sample})
    coord.client.battery_status = AsyncMock(return_value={"storages": uncounted})
    select = SystemProfileSelect(coord)
    assert await runtime.async_refresh_battery_status(force=True)
    assert await runtime.async_refresh_battery_status(force=True)
    assert select.extra_state_attributes["control_update_status"] == "pending"
    assert coord.battery_profile == "backup_only"

    coord.client.battery_status.return_value = {
        "included_count": 2,
        "excluded_count": 0,
        "storages": [{"id": "123", **sample}, {"id": "124", **sample}],
    }
    assert await runtime.async_refresh_battery_status(force=True)
    assert select.extra_state_attributes["control_update_status"] == "confirmed"


@pytest.mark.asyncio
@pytest.mark.parametrize("dated", [False, True])
async def test_live_profile_requires_known_batteries_and_resolves_same_time_conflicts(
    coordinator_factory, dated
) -> None:
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    last_report = int(time.time())
    runtime.parse_battery_profile_payload(
        _profile_payload(profile="backup_only", reserve=100)
    )
    initial = {"battery_mode": "Full Backup"}
    if dated:
        initial["last_report"] = last_report - 20
    runtime.parse_battery_status_payload(
        {
            "included_count": 2,
            "excluded_count": 0,
            "storages": [
                {"id": "123", **initial},
                {"id": "124", **initial},
            ],
        }
    )
    coord._battery_user_is_owner = True
    coord.kick_fast = MagicMock()
    coord.async_request_refresh = AsyncMock()
    coord.client.set_battery_profile = AsyncMock(return_value={})
    coord.client.battery_status = AsyncMock()
    select = SystemProfileSelect(coord)

    async def refresh(*reports):
        coord.client.battery_status.return_value = {
            "storages": [
                {
                    "id": str(device),
                    "battery_mode": mode,
                    "last_report": last_report + age,
                }
                for device, mode, age in reports
            ],
        }
        assert await runtime.async_refresh_battery_status(force=True)

    await runtime.async_set_system_profile("self-consumption")
    empty_counts = {"included_count": 0, "excluded_count": 0}
    for empty_response in (empty_counts, {**empty_counts, "storages": []}):
        coord.client.battery_status.return_value = empty_response
        assert await runtime.async_refresh_battery_status(force=True)
    smaller_report = (
        {"id": "123", "battery_mode": "Full Backup", "last_report": last_report - 30}
        if dated
        else {"id": "123", "battery_mode": "Self-Consumption"}
    )
    coord.client.battery_status.return_value = {
        "included_count": 1,
        "excluded_count": 0,
        "storages": [smaller_report],
    }
    assert await runtime.async_refresh_battery_status(force=True)
    await refresh((123, "Self-Consumption", 0))
    assert select.extra_state_attributes["control_update_status"] == "pending"

    await refresh((123, "Full Backup", 0))
    await refresh((123, "Self-Consumption", 0), (124, "Self-Consumption", 0))
    assert select.extra_state_attributes["control_update_status"] == "pending"

    await refresh((123, "Self-Consumption", 1), (124, "Self-Consumption", 1))
    assert select.extra_state_attributes["control_update_status"] == "confirmed"
    assert select.current_option == "Self-Consumption"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario", ["during", "before", "before_mixed", "between_members"]
)
async def test_replayed_nonmember_does_not_change_known_profile_fleet(
    coordinator_factory, scenario
) -> None:
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    runtime.parse_battery_profile_payload(
        _profile_payload(profile="backup_only", reserve=100)
    )
    now = int(time.time())
    before_dispatch = scenario != "during"
    initial = {"id": "123", "battery_mode": "Full Backup"}
    if before_dispatch:
        initial["last_report"] = now - (40 if scenario == "between_members" else 10)
    originals = [initial]
    if scenario in {"before_mixed", "between_members"}:
        other = {"id": "125", "battery_mode": "Full Backup"}
        if scenario == "between_members":
            other["last_report"] = now - 10
        originals.append(other)
    runtime.parse_battery_status_payload({"storages": originals})
    coord._battery_user_is_owner = True
    coord.kick_fast = MagicMock()
    coord.async_request_refresh = AsyncMock()
    coord.client.set_battery_profile = AsyncMock(side_effect=_accept_profile_write)
    counts = {"included_count": 1, "excluded_count": 0}
    coord.client.battery_status = AsyncMock(
        return_value={
            **counts,
            "storages": [
                {"id": "124", "battery_mode": "Full Backup", "last_report": now - 30}
            ],
        }
    )

    if not before_dispatch:
        await runtime.async_set_system_profile("self-consumption")
    assert await runtime.async_refresh_battery_status(force=True)
    assert not runtime.live_system_profile_is_explicit
    if before_dispatch:
        await runtime.async_set_system_profile("self-consumption")

    matching = {"id": "123", "battery_mode": "Self-Consumption"}
    if before_dispatch:
        matching["last_report"] = now + 2
    expected = [matching]
    if scenario in {"before_mixed", "between_members"}:
        other = {"id": "125", "battery_mode": "Self-Consumption"}
        if scenario == "between_members":
            other["last_report"] = now + 2
        expected.append(other)
    coord.client.battery_status.return_value = {
        "included_count": len(expected),
        "excluded_count": 0,
        "storages": expected,
    }
    assert await runtime.async_refresh_battery_status(force=True)
    assert (
        SystemProfileSelect(coord).extra_state_attributes["control_update_status"]
        == "confirmed"
    )


@pytest.mark.parametrize("reported_at", [None, "same"])
def test_removed_battery_needs_a_new_report_to_rejoin_profile_fleet(
    coordinator_factory, reported_at
) -> None:
    runtime = coordinator_factory().battery_runtime
    last_report = int(time.time())
    active = {"id": "123", "battery_mode": "Full Backup", "last_report": last_report}
    removed = {"id": "124", "battery_mode": "Full Backup", "last_report": last_report}
    runtime.parse_battery_status_payload({"storages": [active, removed]})
    counts = {"included_count": 1, "excluded_count": 0}
    runtime.parse_battery_status_payload(
        {**counts, "storages": [{**active, "last_report": last_report + 1}]}
    )
    assert runtime.live_system_profile_is_explicit

    replayed = dict(removed)
    if reported_at is None:
        replayed.pop("last_report")
    runtime.parse_battery_status_payload({**counts, "storages": [replayed]})
    assert not runtime.live_system_profile_is_explicit

    runtime.parse_battery_status_payload(
        {**counts, "storages": [{**removed, "last_report": last_report + 2}]}
    )
    assert runtime.live_system_profile_is_explicit


@pytest.mark.asyncio
@pytest.mark.parametrize("prior_confirmation", [False, True])
async def test_unconfirmed_profile_request_does_not_freeze_other_observed_modes(
    coordinator_factory, prior_confirmation
) -> None:
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    runtime.parse_battery_profile_payload(
        _profile_payload(profile="backup_only", reserve=100)
    )
    coord._battery_user_is_owner = True
    coord._battery_show_savings_mode = True
    coord._battery_show_ai_optimisation_mode = True
    coord.kick_fast = MagicMock()
    coord.async_request_refresh = AsyncMock()
    coord.client.set_battery_profile = AsyncMock(return_value={})
    coord.client.battery_status = AsyncMock(
        return_value={
            "included_count": 1,
            "excluded_count": 0,
            "storages": [{"id": "123", "battery_mode": "Full Backup"}],
        }
    )
    select = SystemProfileSelect(coord)
    assert await runtime.async_refresh_battery_status(force=True)
    await runtime.async_set_system_profile("self-consumption")
    assert coord.battery_configuration_profile == "backup_only"
    assert select.current_option == "Self-Consumption"
    if prior_confirmation:
        coord.client.storm_guard_profile = AsyncMock(return_value=_profile_payload())
        assert await runtime.async_refresh_storm_guard_profile(force=True)
        assert select.current_option == "Self-Consumption"
        await runtime.async_set_system_profile("cost_savings")
        assert coord.battery_configuration_profile == "self-consumption"
        assert select.current_option == "Savings"

    coord.control_updates.updates[("system_profile", None)].status = "unconfirmed"
    coord.client.battery_status.return_value = {
        "storages": [{"id": "123", "battery_mode": "AI Optimisation"}]
    }
    assert await runtime.async_refresh_battery_status(force=True)
    assert select.current_option == "AI Optimisation"
    assert select.extra_state_attributes["control_update_status"] == "unconfirmed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("previous_mode", "live_label", "changed_live"),
    [
        ("backup_only", "Full Backup", None),
        ("cost_savings", "Savings", None),
        ("backup_only", "Full Backup", "AI Optimisation"),
    ],
)
async def test_profile_settings_use_confirmed_configuration_before_live_catches_up(
    coordinator_factory, previous_mode, live_label, changed_live
) -> None:
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    runtime.parse_battery_profile_payload(_profile_payload(profile=previous_mode))
    runtime.parse_battery_status_payload(
        {
            "included_count": 1,
            "excluded_count": 0,
            "storages": [{"id": "123", "battery_mode": live_label}],
        }
    )
    coord._battery_show_savings_mode = True
    coord._battery_show_battery_backup_percentage = True
    coord._battery_user_is_owner = True
    coord.kick_fast = MagicMock()
    coord.async_request_refresh = AsyncMock()
    coord.client.set_battery_profile = AsyncMock(return_value={})
    coord.client.storm_guard_profile = AsyncMock(return_value=_profile_payload())
    runtime.async_apply_battery_reserve_only = AsyncMock()

    await runtime.async_set_system_profile("self-consumption")
    if changed_live:
        coord.client.battery_status = AsyncMock(
            return_value={
                "storages": [
                    {
                        "id": "123",
                        "battery_mode": changed_live,
                        "last_report": int(time.time()) + 1,
                    }
                ]
            }
        )
        assert await runtime.async_refresh_battery_status(force=True)
    assert await runtime.async_refresh_storm_guard_profile(force=True)
    if changed_live:
        select = SystemProfileSelect(coord)
        assert select.current_option == changed_live
        assert select.extra_state_attributes["control_update_status"] == "confirmed"
        return
    assert coord.battery_displayed_profile == previous_mode
    assert SystemProfileSelect(coord).current_option == "Self-Consumption"
    if previous_mode == "cost_savings":
        assert not coord.savings_use_battery_switch_available
        with pytest.raises(
            ServiceValidationError, match="Savings profile must be active"
        ):
            await runtime.async_set_savings_use_battery_after_peak(True)
        coord.client.set_battery_profile.assert_awaited_once()
    else:
        assert coord.battery_reserve_editable
        assert coord.battery_reserve_min < 100
        await runtime.async_set_battery_reserve(25)
        runtime.async_apply_battery_reserve_only.assert_awaited_once_with(
            profile="self-consumption", reserve=25, update=ANY
        )


@pytest.mark.asyncio
async def test_savings_subtype_payload_on_and_off(coordinator_factory) -> None:
    coord = coordinator_factory()
    # Isolate API validation from the separately tested confirmation guard.
    coord.control_updates = None
    coord._battery_profile = "cost_savings"  # noqa: SLF001
    coord._battery_backup_percentage = 21  # noqa: SLF001
    coord._battery_show_savings_mode = True  # noqa: SLF001
    coord._battery_show_charge_from_grid = True  # noqa: SLF001
    coord.async_request_refresh = AsyncMock()
    coord.kick_fast = MagicMock()
    coord.client.set_battery_profile = AsyncMock(return_value={"message": "success"})

    await coord.async_set_savings_use_battery_after_peak(True)
    kwargs = coord.client.set_battery_profile.await_args.kwargs
    assert kwargs["operation_mode_sub_type"] == "prioritize-energy"
    assert coord._battery_pending_require_exact_settings is True  # noqa: SLF001

    coord.client.set_battery_profile.reset_mock()
    coord._battery_profile_last_write_mono = time.monotonic() - 10  # noqa: SLF001
    await coord.async_set_savings_use_battery_after_peak(False)
    kwargs = coord.client.set_battery_profile.await_args.kwargs
    assert kwargs["operation_mode_sub_type"] == ""


@pytest.mark.asyncio
async def test_savings_off_requires_explicit_authoritative_readback(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord._battery_profile = "cost_savings"  # noqa: SLF001
    coord._battery_backup_percentage = 21  # noqa: SLF001
    coord._battery_operation_mode_sub_type = "prioritize-energy"  # noqa: SLF001
    coord._battery_show_savings_mode = True  # noqa: SLF001
    coord._battery_show_charge_from_grid = True  # noqa: SLF001
    coord.async_request_refresh = AsyncMock()
    coord.client.set_battery_profile = AsyncMock(return_value={"message": "success"})

    await coord.async_set_savings_use_battery_after_peak(False)

    assert coord.client.set_battery_profile.await_args.kwargs == {
        "profile": "cost_savings",
        "battery_backup_percentage": 21,
        "operation_mode_sub_type": "",
        "devices": None,
    }
    assert coord.battery_pending_operation_mode_sub_type is None
    assert coord.savings_use_battery_after_peak is True
    assert coord.battery_profile_pending is True

    # A matching profile/reserve with no subtype cannot confirm Savings off.
    coord.battery_runtime.parse_battery_profile_payload(
        _profile_payload(profile="cost_savings", reserve=21)
    )
    assert coord.savings_use_battery_after_peak is True
    assert coord.battery_profile_pending is True

    # Settings alone cannot override a write awaiting authoritative readback.
    coord.battery_runtime.parse_battery_settings_payload(
        _profile_payload(profile="cost_savings", reserve=21, subtype="")
    )
    assert coord.savings_use_battery_after_peak is True
    assert coord.battery_profile_pending is True

    coord.battery_runtime.parse_battery_profile_payload(
        _profile_payload(profile="cost_savings", reserve=21, subtype="")
    )
    assert coord.savings_use_battery_after_peak is False
    assert coord.battery_profile_pending is False


@pytest.mark.parametrize("subtype", [None, "prioritize-energy"])
@pytest.mark.parametrize("write", ["reserve", "profile"])
@pytest.mark.asyncio
async def test_savings_reserve_and_profile_writes_preserve_subtype(
    coordinator_factory, subtype, write
) -> None:
    coord = coordinator_factory()
    coord.battery_runtime.parse_battery_profile_payload(
        _profile_payload(profile="cost_savings", reserve=21, subtype=subtype)
    )
    coord._battery_show_savings_mode = True  # noqa: SLF001
    coord._battery_show_charge_from_grid = True  # noqa: SLF001
    coord._battery_show_battery_backup_percentage = True  # noqa: SLF001
    coord._battery_user_is_owner = True  # noqa: SLF001
    coord.async_request_refresh = AsyncMock()
    coord.client.set_battery_profile = AsyncMock(return_value={"message": "success"})
    coord.client.set_battery_settings_compat = AsyncMock(return_value={})

    if write == "reserve":
        await coord.async_set_battery_reserve(30)
        coord.client.set_battery_settings_compat.assert_awaited_once_with(
            {"batteryBackupPercentage": 30},
            merged_payload=True,
            strip_devices=True,
            on_accepted_profile=ANY,
            validate_payload=ANY,
        )
        coord.client.set_battery_profile.assert_not_awaited()
    else:
        await coord.battery_runtime.async_set_system_profile("cost_savings")
        assert coord.client.set_battery_profile.await_args.kwargs[
            "operation_mode_sub_type"
        ] == (subtype or "")
    assert coord.battery_pending_operation_mode_sub_type == subtype


@pytest.mark.asyncio
async def test_cancel_pending_profile_change(
    coordinator_factory, mock_issue_registry
) -> None:
    from custom_components.enphase_ev.const import (
        DOMAIN,
        ISSUE_BATTERY_PROFILE_PENDING,
    )

    coord = coordinator_factory()
    coord._battery_pending_profile = "self-consumption"  # noqa: SLF001
    coord._battery_pending_reserve = 20  # noqa: SLF001
    coord._battery_pending_requested_at = datetime.now(timezone.utc)  # noqa: SLF001
    coord.async_request_refresh = AsyncMock()
    coord.kick_fast = MagicMock()
    coord.client.cancel_battery_profile_update = AsyncMock(
        return_value={"message": "success"}
    )

    await coord.async_cancel_pending_profile_change()

    coord.client.cancel_battery_profile_update.assert_awaited_once()
    assert coord.battery_profile_pending is False

    # Idempotent: no pending => no backend call, pending issue is cleared.
    coord.client.cancel_battery_profile_update.reset_mock()
    coord._battery_profile_issue_reported = True  # noqa: SLF001
    await coord.async_cancel_pending_profile_change()
    coord.client.cancel_battery_profile_update.assert_not_called()
    assert (DOMAIN, ISSUE_BATTERY_PROFILE_PENDING) in mock_issue_registry.deleted


@pytest.mark.asyncio
async def test_cancel_pending_profile_change_ignores_already_processed_conflict(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord._battery_pending_profile = "self-consumption"  # noqa: SLF001
    coord._battery_pending_reserve = 20  # noqa: SLF001
    coord._battery_pending_requested_at = datetime.now(timezone.utc)  # noqa: SLF001
    coord.async_request_refresh = AsyncMock()
    coord.kick_fast = MagicMock()
    coord.client.cancel_battery_profile_update = AsyncMock(
        side_effect=aiohttp.ClientResponseError(
            request_info=None,
            history=(),
            status=409,
            message='{"error":{"status":"ALREADY_PROCESSED","message":"Changes already processed."}}',
        )
    )

    await coord.async_cancel_pending_profile_change()

    coord.client.cancel_battery_profile_update.assert_awaited_once()
    assert coord.battery_profile_pending is False


@pytest.mark.asyncio
async def test_cancel_pending_profile_change_reraises_non_benign_conflict(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord._battery_pending_profile = "self-consumption"  # noqa: SLF001
    coord._battery_pending_reserve = 20  # noqa: SLF001
    coord._battery_pending_requested_at = datetime.now(timezone.utc)  # noqa: SLF001
    coord.async_request_refresh = AsyncMock()
    coord.kick_fast = MagicMock()
    coord.client.cancel_battery_profile_update = AsyncMock(
        side_effect=aiohttp.ClientResponseError(
            request_info=None,
            history=(),
            status=409,
            message='{"error":{"status":"NOT_ALLOWED","message":"Denied."}}',
        )
    )
    coord.client.cancel_battery_profile_update.side_effect.enphase_error_status = (
        "NOT_ALLOWED"
    )

    with pytest.raises(aiohttp.ClientResponseError):
        await coord.async_cancel_pending_profile_change()

    assert coord.battery_profile_pending is True


def test_pending_profile_timeout_issue_lifecycle(
    coordinator_factory, mock_issue_registry
) -> None:
    from custom_components.enphase_ev.const import (
        BATTERY_PROFILE_PENDING_TIMEOUT_S,
        DOMAIN,
        ISSUE_BATTERY_PROFILE_PENDING,
    )

    coord = coordinator_factory()
    coord._battery_pending_profile = "cost_savings"  # noqa: SLF001
    coord._battery_pending_requested_at = datetime.now(
        timezone.utc
    ) - timedelta(  # noqa: SLF001
        seconds=BATTERY_PROFILE_PENDING_TIMEOUT_S + 30
    )
    coord._hems_auth_failure_count = 25  # noqa: SLF001
    coord._hems_auth_last_endpoint = "hems_consumption_lifetime"  # noqa: SLF001
    coord._hems_auth_last_status = 200  # noqa: SLF001
    coord._hems_auth_last_reason = "login_wall"  # noqa: SLF001
    coord._hems_auth_backoff_until = time.monotonic() + 3600  # noqa: SLF001
    coord._hems_auth_backoff_ends_utc = datetime.now(
        timezone.utc
    ) + timedelta(  # noqa: SLF001
        hours=1
    )
    coord._last_error = "hems_auth_degraded"  # noqa: SLF001

    coord._sync_battery_profile_pending_issue()  # noqa: SLF001

    assert mock_issue_registry.created
    domain, issue_id, payload = mock_issue_registry.created[-1]
    assert domain == DOMAIN
    assert issue_id == ISSUE_BATTERY_PROFILE_PENDING
    placeholders = payload["translation_placeholders"]
    assert placeholders["pending_timeout_minutes"] == "10"
    assert not {key for key in placeholders if key.startswith("hems_")}
    assert {"failure_count", "reason"}.isdisjoint(placeholders)
    metrics = payload["data"]["site_metrics"]
    assert not {key for key in metrics if key.startswith("hems_auth_")}
    assert metrics.get("last_error") != "hems_auth_degraded"
    assert "hems_auth" not in metrics["degraded_services"]

    coord._battery_pending_requested_at = datetime.now(timezone.utc)  # noqa: SLF001
    coord._sync_battery_profile_pending_issue()  # noqa: SLF001
    assert (DOMAIN, ISSUE_BATTERY_PROFILE_PENDING) in mock_issue_registry.deleted


@pytest.mark.asyncio
async def test_battery_profile_write_lock_blocks_parallel_updates(
    coordinator_factory,
) -> None:
    import asyncio

    from custom_components.enphase_ev.coordinator import ServiceValidationError

    coord = coordinator_factory()
    coord.client.set_battery_profile = AsyncMock(return_value={"message": "success"})
    await coord._battery_profile_write_lock.acquire()  # noqa: SLF001
    try:
        with pytest.raises(ServiceValidationError, match="already in progress"):
            await coord._async_apply_battery_profile(  # noqa: SLF001
                profile="self-consumption",
                reserve=20,
            )
    finally:
        coord._battery_profile_write_lock.release()  # noqa: SLF001

    # Concurrent writes: second caller should be rejected while first is in flight.
    gate = asyncio.Event()
    coord._battery_profile_last_write_mono = None  # noqa: SLF001

    async def _slow_set(**_kwargs):
        await gate.wait()
        return {"message": "success"}

    coord.client.set_battery_profile = AsyncMock(side_effect=_slow_set)
    coord.async_request_refresh = AsyncMock()
    coord.kick_fast = MagicMock()
    task1 = asyncio.create_task(
        coord._async_apply_battery_profile(  # noqa: SLF001
            profile="self-consumption",
            reserve=20,
        )
    )
    await asyncio.sleep(0)
    with pytest.raises(ServiceValidationError, match="already in progress|too quickly"):
        await coord._async_apply_battery_profile(  # noqa: SLF001
            profile="cost_savings",
            reserve=30,
        )
    gate.set()
    await task1
    assert coord.client.set_battery_profile.await_count == 1


@pytest.mark.asyncio
async def test_battery_profile_write_debounce_applies_to_set_and_cancel(
    coordinator_factory,
) -> None:
    from custom_components.enphase_ev.coordinator import ServiceValidationError

    coord = coordinator_factory()
    coord.client.set_battery_profile = AsyncMock(return_value={"message": "success"})
    coord.client.cancel_battery_profile_update = AsyncMock(
        return_value={"message": "success"}
    )
    coord.async_request_refresh = AsyncMock()
    coord.kick_fast = MagicMock()
    coord._battery_profile_last_write_mono = time.monotonic()  # noqa: SLF001

    with pytest.raises(ServiceValidationError, match="too quickly"):
        await coord._async_apply_battery_profile(  # noqa: SLF001
            profile="self-consumption",
            reserve=20,
        )

    coord._battery_pending_profile = "self-consumption"  # noqa: SLF001
    coord._battery_pending_reserve = 20  # noqa: SLF001
    coord._battery_pending_requested_at = datetime.now(timezone.utc)  # noqa: SLF001
    with pytest.raises(ServiceValidationError, match="too quickly"):
        await coord.async_cancel_pending_profile_change()

    coord._battery_profile_last_write_mono = time.monotonic() - 10  # noqa: SLF001
    coord._battery_pending_profile = "self-consumption"  # noqa: SLF001
    coord._battery_pending_reserve = 20  # noqa: SLF001
    coord._battery_pending_requested_at = datetime.now(timezone.utc)  # noqa: SLF001
    await coord.async_cancel_pending_profile_change()
    coord.client.cancel_battery_profile_update.assert_awaited_once()


@pytest.mark.asyncio
async def test_site_only_update_refreshes_battery_profile_and_settings(
    coordinator_factory,
) -> None:
    coord = coordinator_factory(serials=[])
    coord.site_only = True
    coord._has_successful_refresh = True  # noqa: SLF001
    coord.energy._async_refresh_site_energy = AsyncMock()  # noqa: SLF001
    coord.client.battery_site_settings = AsyncMock(
        return_value={
            "data": {
                "showChargeFromGrid": True,
                "showSavingsMode": True,
                "showAiOptiSavingsMode": True,
                "showFullBackup": True,
                "showBatteryBackupPercentage": True,
                "hasEncharge": True,
            }
        }
    )
    coord.client.storm_guard_profile = AsyncMock(
        return_value=_profile_payload(profile="self-consumption", reserve=20)
    )
    coord.client.storm_guard_alert = AsyncMock(
        return_value={"criticalAlertActive": False, "stormAlerts": []}
    )

    result = await coord._async_update_data()  # noqa: SLF001

    assert result == {}
    assert coord.battery_profile == "self-consumption"
    assert coord.battery_profile_option_keys == [
        "self-consumption",
        "cost_savings",
        "ai_optimisation",
        "backup_only",
    ]
    # Stale caches should keep site-only updates stable without extra fetches.
    coord._battery_site_settings_cache_until = time.monotonic() + 300  # noqa: SLF001
    coord._storm_guard_cache_until = time.monotonic() + 300  # noqa: SLF001
    coord._storm_alert_cache_until = time.monotonic() + 300  # noqa: SLF001
    coord.client.battery_site_settings.reset_mock()
    coord.client.storm_guard_profile.reset_mock()
    coord.client.storm_guard_alert.reset_mock()
    result_cached = await coord._async_update_data()  # noqa: SLF001
    assert result_cached == {}
    coord.client.battery_site_settings.assert_not_called()
    coord.client.storm_guard_profile.assert_not_called()
    coord.client.storm_guard_alert.assert_not_called()
    assert coord.battery_controls_available is True


@pytest.mark.asyncio
async def test_set_battery_reserve_rejects_full_backup(coordinator_factory) -> None:
    from custom_components.enphase_ev.coordinator import ServiceValidationError

    coord = coordinator_factory()
    coord._battery_profile = "backup_only"  # noqa: SLF001
    coord._battery_backup_percentage = 100  # noqa: SLF001

    with pytest.raises(ServiceValidationError, match="fixed at 100%"):
        await coord.async_set_battery_reserve(50)


@pytest.mark.asyncio
async def test_battery_profile_write_blocked_for_read_only_user(
    coordinator_factory,
) -> None:
    from custom_components.enphase_ev.coordinator import ServiceValidationError

    coord = coordinator_factory()
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    coord._battery_show_battery_backup_percentage = True  # noqa: SLF001
    coord._battery_show_charge_from_grid = True  # noqa: SLF001
    coord._battery_user_is_owner = False  # noqa: SLF001
    coord._battery_user_is_installer = False  # noqa: SLF001
    coord.client.set_battery_settings_compat = AsyncMock(
        return_value={"message": "success"}
    )

    assert coord.battery_reserve_editable is False
    with pytest.raises(ServiceValidationError, match="not permitted"):
        await coord.async_set_battery_reserve(30)
    coord.client.set_battery_settings_compat.assert_not_awaited()


@pytest.mark.asyncio
async def test_battery_reserve_write_succeeds_when_role_unknown(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    coord._battery_show_battery_backup_percentage = True  # noqa: SLF001
    coord._battery_show_charge_from_grid = True  # noqa: SLF001
    coord._battery_user_is_owner = None  # noqa: SLF001
    coord._battery_user_is_installer = None  # noqa: SLF001
    coord.client.set_battery_settings_compat = AsyncMock(
        return_value={"message": "success"}
    )
    coord.async_request_refresh = AsyncMock()
    coord.kick_fast = MagicMock()

    await coord.async_set_battery_reserve(30)

    coord.client.set_battery_settings_compat.assert_awaited_once_with(
        {"batteryBackupPercentage": 30},
        merged_payload=True,
        strip_devices=True,
        on_accepted_profile=ANY,
        validate_payload=ANY,
    )


@pytest.mark.asyncio
async def test_battery_profile_forbidden_translates_to_validation_error(
    coordinator_factory,
) -> None:
    from custom_components.enphase_ev.coordinator import ServiceValidationError

    coord = coordinator_factory()
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    coord._battery_show_battery_backup_percentage = True  # noqa: SLF001
    coord._battery_show_charge_from_grid = True  # noqa: SLF001
    coord.client.set_battery_settings_compat = AsyncMock(
        side_effect=aiohttp.ClientResponseError(
            request_info=None,
            history=(),
            status=403,
            message="Forbidden",
        )
    )

    with pytest.raises(ServiceValidationError, match="HTTP 403 Forbidden"):
        await coord.async_set_battery_reserve(30)


@pytest.mark.asyncio
async def test_battery_profile_forbidden_read_only_user_translates_to_permission_error(
    coordinator_factory,
) -> None:
    from custom_components.enphase_ev.coordinator import ServiceValidationError

    coord = coordinator_factory()
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    coord._battery_show_battery_backup_percentage = True  # noqa: SLF001
    coord._battery_show_charge_from_grid = True  # noqa: SLF001
    coord._battery_user_is_owner = False  # noqa: SLF001
    coord._battery_user_is_installer = False  # noqa: SLF001
    coord.client.set_battery_profile = AsyncMock(
        side_effect=aiohttp.ClientResponseError(
            request_info=None,
            history=(),
            status=403,
            message="Forbidden",
        )
    )

    with pytest.raises(ServiceValidationError, match="not permitted"):
        await coord._async_apply_battery_profile(  # noqa: SLF001
            profile="self-consumption",
            reserve=30,
        )


@pytest.mark.asyncio
async def test_battery_profile_forbidden_after_permission_change_returns_permission_error(
    coordinator_factory,
) -> None:
    from custom_components.enphase_ev.coordinator import ServiceValidationError

    coord = coordinator_factory()
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    coord._battery_show_battery_backup_percentage = True  # noqa: SLF001
    coord._battery_show_charge_from_grid = True  # noqa: SLF001
    coord._battery_user_is_owner = True  # noqa: SLF001
    coord._battery_user_is_installer = False  # noqa: SLF001

    async def _forbidden_after_role_change(**_kwargs):
        coord._battery_user_is_owner = False  # noqa: SLF001
        coord._battery_user_is_installer = False  # noqa: SLF001
        raise aiohttp.ClientResponseError(
            request_info=None,
            history=(),
            status=403,
            message="Forbidden",
        )

    coord.client.set_battery_profile = AsyncMock(
        side_effect=_forbidden_after_role_change
    )

    with pytest.raises(ServiceValidationError, match="not permitted"):
        await coord._async_apply_battery_profile(  # noqa: SLF001
            profile="self-consumption",
            reserve=30,
        )


@pytest.mark.asyncio
async def test_battery_reserve_write_calls_client_set_battery_settings_compat(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    coord._battery_show_battery_backup_percentage = True  # noqa: SLF001
    coord._battery_show_charge_from_grid = True  # noqa: SLF001
    coord._battery_user_is_owner = True  # noqa: SLF001
    coord._battery_user_is_installer = False  # noqa: SLF001
    coord._battery_profile_devices = [  # noqa: SLF001
        {"uuid": "evse-1", "enable": False, "chargeMode": "MANUAL"}
    ]
    coord.async_request_refresh = AsyncMock()
    coord.kick_fast = MagicMock()
    coord.client.set_battery_settings_compat = AsyncMock(
        return_value={"message": "success"}
    )

    await coord.async_set_battery_reserve(30)

    coord.client.set_battery_settings_compat.assert_awaited_once_with(
        {"batteryBackupPercentage": 30},
        merged_payload=True,
        strip_devices=True,
        on_accepted_profile=ANY,
        validate_payload=ANY,
    )


@pytest.mark.asyncio
async def test_battery_profile_write_forbidden_translates_from_client_call(
    coordinator_factory,
) -> None:
    from custom_components.enphase_ev.coordinator import ServiceValidationError

    coord = coordinator_factory()
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    coord._battery_show_battery_backup_percentage = True  # noqa: SLF001
    coord._battery_show_charge_from_grid = True  # noqa: SLF001
    coord._battery_user_is_owner = True  # noqa: SLF001
    coord._battery_user_is_installer = False  # noqa: SLF001
    coord.client.set_battery_settings_compat = AsyncMock(
        side_effect=aiohttp.ClientResponseError(
            request_info=None,
            history=(),
            status=403,
            message="Forbidden",
        )
    )

    with pytest.raises(ServiceValidationError, match="HTTP 403 Forbidden"):
        await coord.async_set_battery_reserve(30)


@pytest.mark.asyncio
async def test_battery_profile_write_read_only_user_translates_permission_error(
    coordinator_factory,
) -> None:
    from custom_components.enphase_ev.coordinator import ServiceValidationError

    coord = coordinator_factory()
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    coord._battery_show_battery_backup_percentage = True  # noqa: SLF001
    coord._battery_show_charge_from_grid = True  # noqa: SLF001
    coord._battery_user_is_owner = False  # noqa: SLF001
    coord._battery_user_is_installer = False  # noqa: SLF001
    coord.client.set_battery_settings_compat = AsyncMock(
        side_effect=aiohttp.ClientResponseError(
            request_info=None,
            history=(),
            status=403,
            message="Forbidden",
        )
    )

    with pytest.raises(ServiceValidationError, match="not permitted"):
        await coord.async_set_battery_reserve(30)


@pytest.mark.asyncio
async def test_battery_reserve_write_direct_helper_rejects_missing_profile(
    coordinator_factory,
) -> None:
    from custom_components.enphase_ev.coordinator import ServiceValidationError

    coord = coordinator_factory()

    with pytest.raises(ServiceValidationError, match="Battery profile is unavailable"):
        await coord.battery_runtime.async_apply_battery_reserve_only(
            profile="",
            reserve=30,
        )


@pytest.mark.asyncio
async def test_battery_reserve_write_direct_helper_forbidden_read_only_user(
    coordinator_factory,
) -> None:
    from custom_components.enphase_ev.coordinator import ServiceValidationError

    coord = coordinator_factory()
    coord._battery_user_is_owner = False  # noqa: SLF001
    coord._battery_user_is_installer = False  # noqa: SLF001
    coord.client.set_battery_settings_compat = AsyncMock(
        side_effect=aiohttp.ClientResponseError(
            request_info=None,
            history=(),
            status=403,
            message="Forbidden",
        )
    )

    with pytest.raises(ServiceValidationError, match="not permitted"):
        await coord.battery_runtime.async_apply_battery_reserve_only(
            profile="self-consumption",
            reserve=30,
        )


@pytest.mark.asyncio
async def test_battery_reserve_write_direct_helper_forbidden_after_permission_change(
    coordinator_factory,
) -> None:
    from custom_components.enphase_ev.coordinator import ServiceValidationError

    coord = coordinator_factory()
    coord._battery_user_is_owner = True  # noqa: SLF001
    coord._battery_user_is_installer = False  # noqa: SLF001

    async def _forbidden_after_role_change(*_args, **_kwargs):
        coord._battery_user_is_owner = False  # noqa: SLF001
        coord._battery_user_is_installer = False  # noqa: SLF001
        raise aiohttp.ClientResponseError(
            request_info=None,
            history=(),
            status=403,
            message="Forbidden",
        )

    coord.client.set_battery_settings_compat = AsyncMock(
        side_effect=_forbidden_after_role_change
    )

    with pytest.raises(ServiceValidationError, match="not permitted"):
        await coord.battery_runtime.async_apply_battery_reserve_only(
            profile="self-consumption",
            reserve=30,
        )


@pytest.mark.asyncio
async def test_battery_reserve_write_direct_helper_translates_auth_and_reraises(
    coordinator_factory,
) -> None:
    from custom_components.enphase_ev.coordinator import ServiceValidationError

    coord = coordinator_factory()
    coord.client.set_battery_settings_compat = AsyncMock(
        side_effect=aiohttp.ClientResponseError(
            request_info=None,
            history=(),
            status=401,
            message="Unauthorized",
        )
    )

    with pytest.raises(ServiceValidationError, match="Reauthenticate"):
        await coord.battery_runtime.async_apply_battery_reserve_only(
            profile="self-consumption",
            reserve=30,
        )

    coord.client.set_battery_settings_compat = AsyncMock(
        side_effect=aiohttp.ClientResponseError(
            request_info=None,
            history=(),
            status=500,
            message="boom",
        )
    )
    coord._battery_profile_last_write_mono = time.monotonic() - 10  # noqa: SLF001
    coord._battery_settings_last_write_mono = time.monotonic() - 10  # noqa: SLF001

    with pytest.raises(aiohttp.ClientResponseError) as err:
        await coord.battery_runtime.async_apply_battery_reserve_only(
            profile="self-consumption",
            reserve=30,
        )
    assert err.value.status == 500
    assert err.value.message == "boom"


@pytest.mark.asyncio
async def test_battery_reserve_write_direct_helper_refreshes_unknown_write_access(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    coord._battery_backup_percentage = 20  # noqa: SLF001
    coord._battery_user_is_owner = None  # noqa: SLF001
    coord._battery_user_is_installer = None  # noqa: SLF001
    coord.client.battery_site_settings = AsyncMock(
        return_value={"data": {"userDetails": {"isOwner": True, "isInstaller": False}}}
    )
    coord.client.set_battery_settings_compat = AsyncMock(return_value={})
    coord.async_request_refresh = AsyncMock()
    coord.kick_fast = MagicMock()

    await coord.battery_runtime.async_apply_battery_reserve_only(
        profile="self-consumption",
        reserve=30,
    )

    coord.client.battery_site_settings.assert_awaited_once()
    coord.client.set_battery_settings_compat.assert_awaited_once_with(
        {"batteryBackupPercentage": 30},
        merged_payload=True,
        strip_devices=True,
        on_accepted_profile=ANY,
        validate_payload=ANY,
    )
    assert coord.battery_user_is_owner is True
    assert coord.battery_write_access_confirmed is True


@pytest.mark.asyncio
async def test_battery_reserve_write_direct_helper_rejects_settings_debounce(
    coordinator_factory,
) -> None:
    from custom_components.enphase_ev.coordinator import ServiceValidationError

    coord = coordinator_factory()
    coord._battery_user_is_owner = True  # noqa: SLF001
    coord._battery_user_is_installer = False  # noqa: SLF001
    coord._battery_profile_last_write_mono = time.monotonic() - 10  # noqa: SLF001
    coord._battery_settings_last_write_mono = time.monotonic()  # noqa: SLF001
    coord.client.set_battery_settings_compat = AsyncMock(return_value={})

    with pytest.raises(ServiceValidationError, match="too quickly"):
        await coord.battery_runtime.async_apply_battery_reserve_only(
            profile="self-consumption",
            reserve=30,
        )

    coord.client.set_battery_settings_compat.assert_not_awaited()


@pytest.mark.asyncio
async def test_battery_reserve_write_direct_helper_rejects_settings_lock(
    coordinator_factory,
) -> None:
    from custom_components.enphase_ev.coordinator import ServiceValidationError

    coord = coordinator_factory()
    coord._battery_user_is_owner = True  # noqa: SLF001
    coord._battery_user_is_installer = False  # noqa: SLF001
    coord._battery_profile_last_write_mono = time.monotonic() - 10  # noqa: SLF001
    coord._battery_settings_last_write_mono = time.monotonic() - 10  # noqa: SLF001
    coord.client.set_battery_settings_compat = AsyncMock(return_value={})

    await coord._battery_settings_write_lock.acquire()  # noqa: SLF001
    try:
        with pytest.raises(ServiceValidationError, match="already in progress"):
            await coord.battery_runtime.async_apply_battery_reserve_only(
                profile="self-consumption",
                reserve=30,
            )
    finally:
        coord._battery_settings_write_lock.release()  # noqa: SLF001

    coord.client.set_battery_settings_compat.assert_not_awaited()


@pytest.mark.asyncio
async def test_battery_reserve_write_direct_helper_holds_settings_lock_during_write(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord._battery_user_is_owner = True  # noqa: SLF001
    coord._battery_user_is_installer = False  # noqa: SLF001
    coord._battery_profile_last_write_mono = time.monotonic() - 10  # noqa: SLF001
    coord._battery_settings_last_write_mono = time.monotonic() - 10  # noqa: SLF001
    coord.async_request_refresh = AsyncMock()
    coord.kick_fast = MagicMock()

    async def _fake_write(*args, **kwargs):
        assert coord._battery_profile_write_lock.locked()  # noqa: SLF001
        assert coord._battery_settings_write_lock.locked()  # noqa: SLF001
        return {}

    coord.client.set_battery_settings_compat = AsyncMock(side_effect=_fake_write)

    await coord.battery_runtime.async_apply_battery_reserve_only(
        profile="self-consumption",
        reserve=30,
    )

    coord.client.set_battery_settings_compat.assert_awaited_once()


@pytest.mark.asyncio
async def test_ai_profile_write_defaults_required_subtype(coordinator_factory) -> None:
    coord = coordinator_factory()
    coord.client.set_battery_profile = AsyncMock(return_value={"message": "success"})
    coord.async_request_refresh = AsyncMock()
    coord.kick_fast = MagicMock()

    await coord._async_apply_battery_profile(  # noqa: SLF001
        profile="ai_optimisation",
        reserve=10,
        sub_type=None,
    )

    kwargs = coord.client.set_battery_profile.await_args.kwargs
    assert kwargs["profile"] == "ai_optimisation"
    assert kwargs["operation_mode_sub_type"] == "prioritize-energy"


@pytest.mark.asyncio
async def test_battery_profile_unauthorized_translates_to_reauth_error(
    coordinator_factory,
) -> None:
    from custom_components.enphase_ev.coordinator import ServiceValidationError

    coord = coordinator_factory()
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    coord._battery_show_battery_backup_percentage = True  # noqa: SLF001
    coord._battery_show_charge_from_grid = True  # noqa: SLF001
    coord.client.set_battery_profile = AsyncMock(
        side_effect=aiohttp.ClientResponseError(
            request_info=None,
            history=(),
            status=401,
            message="Unauthorized",
        )
    )

    with pytest.raises(ServiceValidationError, match="Reauthenticate"):
        await coord._async_apply_battery_profile(  # noqa: SLF001
            profile="self-consumption",
            reserve=30,
        )


@pytest.mark.asyncio
async def test_battery_profile_forbidden_translates_to_http_403_error(
    coordinator_factory,
) -> None:
    from custom_components.enphase_ev.coordinator import ServiceValidationError

    coord = coordinator_factory()
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    coord._battery_show_battery_backup_percentage = True  # noqa: SLF001
    coord._battery_show_charge_from_grid = True  # noqa: SLF001
    coord._battery_user_is_owner = True  # noqa: SLF001
    coord._battery_user_is_installer = False  # noqa: SLF001
    coord.client.set_battery_profile = AsyncMock(
        side_effect=aiohttp.ClientResponseError(
            request_info=None,
            history=(),
            status=403,
            message="Forbidden",
        )
    )

    with pytest.raises(ServiceValidationError, match="HTTP 403 Forbidden"):
        await coord._async_apply_battery_profile(  # noqa: SLF001
            profile="self-consumption",
            reserve=30,
        )


@pytest.mark.asyncio
async def test_battery_profile_unexpected_http_error_reraises(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    coord._battery_show_battery_backup_percentage = True  # noqa: SLF001
    coord._battery_show_charge_from_grid = True  # noqa: SLF001
    coord.client.set_battery_profile = AsyncMock(
        side_effect=aiohttp.ClientResponseError(
            request_info=None,
            history=(),
            status=500,
            message="boom",
        )
    )

    with pytest.raises(aiohttp.ClientResponseError):
        await coord._async_apply_battery_profile(  # noqa: SLF001
            profile="self-consumption",
            reserve=30,
        )


def test_battery_profile_property_helpers_cover_branches(coordinator_factory) -> None:
    coord = coordinator_factory()

    class BadStr:
        def __str__(self):
            raise ValueError("boom")

    assert coord._normalize_battery_profile_key(BadStr()) is None  # noqa: SLF001
    assert coord._battery_profile_label(BadStr()) is None  # noqa: SLF001
    assert coord._normalize_battery_sub_type(BadStr()) is None  # noqa: SLF001
    assert coord._coerce_optional_int(BadStr()) is None  # noqa: SLF001

    coord._battery_pending_requested_at = datetime.now(timezone.utc)  # noqa: SLF001
    coord._battery_backup_percentage = 33  # noqa: SLF001
    coord._battery_operation_mode_sub_type = "prioritize-energy"  # noqa: SLF001
    coord._battery_pending_profile = "cost_savings"  # noqa: SLF001
    coord._battery_pending_sub_type = "prioritize-energy"  # noqa: SLF001
    coord._battery_pending_reserve = 22  # noqa: SLF001
    coord._battery_has_encharge = True  # noqa: SLF001
    coord._battery_show_battery_backup_percentage = True  # noqa: SLF001
    coord._battery_show_charge_from_grid = True  # noqa: SLF001
    coord._battery_show_savings_mode = True  # noqa: SLF001
    coord._battery_show_ai_opti_savings_mode = True  # noqa: SLF001
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    coord._battery_show_full_backup = True  # noqa: SLF001

    assert coord.battery_pending_requested_at is not None
    assert coord.battery_effective_backup_percentage == 33
    assert coord.battery_effective_operation_mode_sub_type == "prioritize-energy"
    assert coord.battery_pending_operation_mode_sub_type == "prioritize-energy"
    coord.battery_runtime.set_battery_optimistic_profile(
        "ai_optimisation",
        22,
        "prioritize-energy",
    )
    assert coord.battery_effective_operation_mode_sub_type == "prioritize-energy"
    coord.battery_runtime.clear_battery_optimistic_profile()
    assert coord.battery_has_encharge is True
    assert coord.battery_show_battery_backup_percentage is True
    assert "cost_savings" in coord.battery_profile_option_keys
    assert "ai_optimisation" in coord.battery_profile_option_keys
    assert coord.battery_profile_display == "Savings"
    assert coord.battery_effective_profile_display == "Self-Consumption"
    coord._battery_live_profile = "backup_only"  # noqa: SLF001
    assert coord.battery_live_profile == "backup_only"
    assert coord.battery_effective_profile == "self-consumption"
    assert coord.battery_selected_profile == "cost_savings"
    assert "backup_only" in coord.battery_profile_option_keys
    coord._battery_pending_profile = None  # noqa: SLF001
    assert coord.battery_selected_profile == "self-consumption"
    assert coord.battery_effective_profile_display == "Self-Consumption"
    coord._battery_live_profile = None  # noqa: SLF001
    coord._battery_pending_profile = "cost_savings"  # noqa: SLF001
    assert coord.savings_use_battery_after_peak is None

    coord._battery_pending_profile = "ai_optimisation"  # noqa: SLF001
    assert coord.battery_selected_operation_mode_sub_type == "prioritize-energy"
    assert coord.savings_use_battery_after_peak is None

    coord._battery_has_encharge = False  # noqa: SLF001
    assert coord.battery_controls_available is False
    coord._battery_has_encharge = True  # noqa: SLF001
    coord._battery_pending_profile = "self-consumption"  # noqa: SLF001
    assert coord.savings_use_battery_after_peak is None
    coord._battery_show_savings_mode = False  # noqa: SLF001
    assert coord.savings_use_battery_switch_available is False
    coord._battery_show_savings_mode = True  # noqa: SLF001
    coord._battery_show_battery_backup_percentage = False  # noqa: SLF001
    assert coord.battery_reserve_editable is False
    coord._battery_show_battery_backup_percentage = True  # noqa: SLF001
    coord._battery_pending_profile = None  # noqa: SLF001
    coord._battery_profile = None  # noqa: SLF001
    assert coord.battery_reserve_editable is False
    coord._battery_profile = "cost_savings"  # noqa: SLF001
    coord._battery_show_savings_mode = True  # noqa: SLF001
    coord._battery_user_is_owner = False  # noqa: SLF001
    coord._battery_user_is_installer = False  # noqa: SLF001
    assert coord.savings_use_battery_switch_available is False


def test_battery_reserve_editable_uses_rbd_control_when_present(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    coord._battery_user_is_owner = True  # noqa: SLF001
    coord._battery_user_is_installer = False  # noqa: SLF001
    coord._battery_rbd_control = BatteryControlCapability(
        show=True, locked=False
    )  # noqa: SLF001
    coord._battery_show_battery_backup_percentage = False  # noqa: SLF001

    assert coord.battery_reserve_editable is False


def test_battery_reserve_editable_non_emea_ignores_rbd_control_false(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    coord._battery_user_is_owner = True  # noqa: SLF001
    coord._battery_user_is_installer = False  # noqa: SLF001
    coord._battery_is_emea = False  # noqa: SLF001
    coord._battery_rbd_control = BatteryControlCapability(
        show=False, locked=False
    )  # noqa: SLF001
    coord._battery_show_battery_backup_percentage = True  # noqa: SLF001

    assert coord.battery_reserve_editable is True


def test_battery_reserve_editable_prefers_reserve_flag_over_cfg_control(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    coord._battery_user_is_owner = True  # noqa: SLF001
    coord._battery_user_is_installer = False  # noqa: SLF001
    coord._battery_is_emea = False  # noqa: SLF001
    coord._battery_cfg_control_show = False  # noqa: SLF001
    coord._battery_show_battery_backup_percentage = True  # noqa: SLF001
    coord._battery_rbd_control = BatteryControlCapability(
        show=False, locked=False
    )  # noqa: SLF001

    assert coord.battery_reserve_editable is True


def test_battery_reserve_editable_emea_prefers_cfg_control(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    coord._battery_user_is_owner = True  # noqa: SLF001
    coord._battery_user_is_installer = False  # noqa: SLF001
    coord._battery_is_emea = True  # noqa: SLF001
    coord._battery_cfg_control_show = False  # noqa: SLF001
    coord._battery_show_battery_backup_percentage = True  # noqa: SLF001

    assert coord.battery_reserve_editable is False


def test_battery_reserve_editable_emea_uses_rbd_when_cfg_control_missing(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    coord._battery_user_is_owner = True  # noqa: SLF001
    coord._battery_user_is_installer = False  # noqa: SLF001
    coord._battery_is_emea = True  # noqa: SLF001
    coord._battery_cfg_control_show = None  # noqa: SLF001
    coord._battery_rbd_control = BatteryControlCapability(
        show=False, locked=False
    )  # noqa: SLF001
    coord._battery_show_battery_backup_percentage = True  # noqa: SLF001

    assert coord.battery_reserve_editable is False


def test_battery_reserve_editable_non_emea_uses_rbd_when_reserve_flag_missing(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    coord._battery_user_is_owner = True  # noqa: SLF001
    coord._battery_user_is_installer = False  # noqa: SLF001
    coord._battery_is_emea = False  # noqa: SLF001
    coord._battery_show_battery_backup_percentage = None  # noqa: SLF001
    coord._battery_rbd_control = BatteryControlCapability(
        show=False, locked=False
    )  # noqa: SLF001

    assert coord.battery_reserve_editable is False


def test_battery_reserve_editable_non_emea_uses_cfg_when_other_flags_missing(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    coord._battery_user_is_owner = True  # noqa: SLF001
    coord._battery_user_is_installer = False  # noqa: SLF001
    coord._battery_is_emea = False  # noqa: SLF001
    coord._battery_show_battery_backup_percentage = None  # noqa: SLF001
    coord._battery_cfg_control_show = False  # noqa: SLF001
    coord._battery_rbd_control = BatteryControlCapability(
        show=None, locked=False
    )  # noqa: SLF001

    assert coord.battery_reserve_editable is False


def test_battery_reserve_editable_non_emea_honors_rbd_when_reserve_not_true(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    coord._battery_user_is_owner = True  # noqa: SLF001
    coord._battery_user_is_installer = False  # noqa: SLF001
    coord._battery_is_emea = False  # noqa: SLF001
    coord._battery_show_battery_backup_percentage = False  # noqa: SLF001
    coord._battery_rbd_control = BatteryControlCapability(
        show=False, locked=False
    )  # noqa: SLF001

    assert coord.battery_reserve_editable is False


def test_battery_reserve_editable_non_emea_rejects_invalid_reserve_flag_value(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    coord._battery_user_is_owner = True  # noqa: SLF001
    coord._battery_user_is_installer = False  # noqa: SLF001
    coord._battery_is_emea = False  # noqa: SLF001
    coord._battery_show_battery_backup_percentage = "unexpected"  # noqa: SLF001
    coord._battery_rbd_control = BatteryControlCapability(
        show=False, locked=False
    )  # noqa: SLF001

    assert coord.battery_reserve_editable is False


@pytest.mark.parametrize("reserve_show", [None, True])
def test_battery_reserve_editable_honors_rbd_control_locked(
    coordinator_factory,
    reserve_show,
) -> None:
    coord = coordinator_factory()
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    coord._battery_user_is_owner = True  # noqa: SLF001
    coord._battery_user_is_installer = False  # noqa: SLF001
    coord._battery_show_battery_backup_percentage = reserve_show  # noqa: SLF001
    coord._battery_rbd_control = BatteryControlCapability(
        show=True, locked=True
    )  # noqa: SLF001

    assert coord.battery_reserve_editable is False


def test_battery_profile_selection_available_false_when_system_task_active(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    coord._battery_user_is_owner = True  # noqa: SLF001
    coord._battery_system_task = True  # noqa: SLF001

    assert coord.battery_profile_selection_available is False


@pytest.mark.asyncio
async def test_battery_profile_write_blocked_when_system_task_active(
    coordinator_factory,
) -> None:
    from custom_components.enphase_ev.coordinator import ServiceValidationError

    coord = coordinator_factory()
    coord._battery_system_task = True  # noqa: SLF001
    coord.client.set_battery_profile = AsyncMock()

    with pytest.raises(
        ServiceValidationError, match="Battery profile updates are unavailable"
    ):
        await coord.battery_runtime.async_apply_battery_profile(
            profile="self-consumption",
            reserve=20,
        )
    coord.client.set_battery_profile.assert_not_awaited()


@pytest.mark.asyncio
async def test_battery_profile_write_blocked_when_refresh_discovers_system_task(
    coordinator_factory,
) -> None:
    from custom_components.enphase_ev.coordinator import ServiceValidationError

    coord = coordinator_factory()
    coord._battery_user_is_owner = None  # noqa: SLF001
    coord._battery_user_is_installer = None  # noqa: SLF001
    coord.client.battery_site_settings = AsyncMock(
        return_value={
            "data": {
                "userDetails": {"isOwner": True, "isInstaller": False},
                "systemTask": True,
            }
        }
    )
    coord.client.set_battery_profile = AsyncMock()

    with pytest.raises(
        ServiceValidationError, match="Battery profile updates are unavailable"
    ):
        await coord.battery_runtime.async_apply_battery_profile(
            profile="self-consumption",
            reserve=20,
        )
    coord.client.set_battery_profile.assert_not_awaited()


def test_battery_write_access_confirmed_requires_explicit_role(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord._battery_user_is_owner = None  # noqa: SLF001
    coord._battery_user_is_installer = None  # noqa: SLF001
    assert coord.battery_write_access_confirmed is False

    coord._battery_user_is_owner = True  # noqa: SLF001
    assert coord.battery_write_access_confirmed is True

    coord._battery_user_is_owner = None  # noqa: SLF001
    coord._battery_user_is_installer = True  # noqa: SLF001
    assert coord.battery_write_access_confirmed is True


def test_charge_from_grid_control_unavailable_when_system_task_active(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord._battery_charge_from_grid = True  # noqa: SLF001
    coord._battery_user_is_owner = True  # noqa: SLF001
    coord._battery_system_task = True  # noqa: SLF001

    assert coord.charge_from_grid_control_available is False


def test_charge_from_grid_schedule_supported_honors_schedule_supported_false(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord._battery_charge_from_grid = True  # noqa: SLF001
    coord._battery_user_is_owner = True  # noqa: SLF001
    coord._battery_cfg_control = BatteryControlCapability(  # noqa: SLF001
        show=True,
        locked=False,
        show_day_schedule=True,
        schedule_supported=False,
        force_schedule_supported=True,
    )
    coord._battery_charge_begin_time = 120  # noqa: SLF001
    coord._battery_charge_end_time = 300  # noqa: SLF001

    assert coord.charge_from_grid_schedule_supported is False


def test_battery_cfg_control_enabled_falls_back_to_legacy_scalar(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord._battery_cfg_control = BatteryControlCapability(  # noqa: SLF001
        show=True,
        enabled=None,
    )
    coord._battery_cfg_control_enabled = False  # noqa: SLF001

    assert coord.battery_cfg_control_enabled is False


def test_charge_from_grid_force_schedule_supported_falls_back_to_schedule_id(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord._battery_charge_from_grid = True  # noqa: SLF001
    coord._battery_user_is_owner = True  # noqa: SLF001
    coord._battery_cfg_schedule_id = "cfg-1"  # noqa: SLF001

    assert coord.charge_from_grid_force_schedule_supported is True


def test_battery_pending_age_handles_datetime_failures(
    coordinator_factory, monkeypatch
) -> None:
    from custom_components.enphase_ev import coordinator as coord_mod

    coord = coordinator_factory()
    coord._battery_pending_requested_at = datetime.now(timezone.utc)  # noqa: SLF001

    monkeypatch.setattr(
        coord_mod.dt_util,
        "utcnow",
        lambda: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    assert coord.battery_pending_age_seconds is None


def test_additional_battery_and_storm_property_helpers(coordinator_factory) -> None:
    coord = coordinator_factory()

    coord._battery_feature_details = "bad"  # noqa: SLF001
    assert coord.battery_feature_details == {}

    coord._battery_site_status_text = "Normal"  # noqa: SLF001
    coord._battery_site_status_severity = "warning"  # noqa: SLF001
    assert coord.battery_site_status_text == "Normal"
    assert coord.battery_site_status_severity == "warning"

    coord._storm_alerts = "bad"  # noqa: SLF001
    assert coord.storm_alerts == []
    assert coord.battery_profile_polling_interval is None
    assert coord.battery_profile_evse_device is None

    coord._battery_profile_evse_device = {"uuid": "evse-1"}  # noqa: SLF001
    snapshot = coord.battery_profile_evse_device
    assert snapshot == {"uuid": "evse-1"}
    snapshot["uuid"] = "mutated"
    assert coord._battery_profile_evse_device["uuid"] == "evse-1"  # noqa: SLF001


def test_battery_pending_match_and_memory_branches(coordinator_factory) -> None:
    coord = coordinator_factory()
    coord._battery_pending_profile = "cost_savings"  # noqa: SLF001
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    assert coord._effective_profile_matches_pending() is False  # noqa: SLF001

    coord._battery_profile = "cost_savings"  # noqa: SLF001
    coord._battery_pending_reserve = 20  # noqa: SLF001
    coord._battery_backup_percentage = 25  # noqa: SLF001
    assert coord._effective_profile_matches_pending() is False  # noqa: SLF001

    coord._battery_backup_percentage = 20  # noqa: SLF001
    coord._battery_pending_sub_type = "prioritize-energy"  # noqa: SLF001
    coord._battery_operation_mode_sub_type = "other"  # noqa: SLF001
    assert coord._effective_profile_matches_pending() is False  # noqa: SLF001

    coord._battery_pending_sub_type = None  # noqa: SLF001
    coord._battery_operation_mode_sub_type = "prioritize-energy"  # noqa: SLF001
    assert coord._effective_profile_matches_pending() is False  # noqa: SLF001
    coord._battery_operation_mode_sub_type = "custom-backend-default"  # noqa: SLF001
    assert coord._effective_profile_matches_pending() is True  # noqa: SLF001

    coord._battery_pending_sub_type = "regional-saving"  # noqa: SLF001
    coord._battery_operation_mode_sub_type = "another-regional-saving"  # noqa: SLF001
    assert coord._effective_profile_matches_pending() is False  # noqa: SLF001

    coord._battery_pending_profile = "ai_optimisation"  # noqa: SLF001
    coord._battery_profile = "ai_optimisation"  # noqa: SLF001
    coord._battery_pending_reserve = 18  # noqa: SLF001
    coord._battery_backup_percentage = 18  # noqa: SLF001
    coord._battery_pending_sub_type = "prioritize-energy"  # noqa: SLF001
    coord._battery_operation_mode_sub_type = "prioritize-energy"  # noqa: SLF001
    assert coord._effective_profile_matches_pending() is True  # noqa: SLF001

    coord._remember_battery_reserve(None, 20)  # noqa: SLF001

    class BadProfile:
        def __str__(self):
            raise ValueError("boom")

    coord._remember_battery_reserve(BadProfile(), 20)  # noqa: SLF001
    coord._remember_battery_reserve("regional_special", 20)  # noqa: SLF001


@pytest.mark.parametrize("savings_label", ["Savings", "Cost Savings", "Savings Mode"])
def test_live_battery_mode_profile_normalization(
    coordinator_factory, savings_label
) -> None:
    coord = coordinator_factory()
    runtime = coord.battery_runtime

    class BadStr:
        def __str__(self) -> str:
            raise ValueError("boom")

    assert runtime.normalize_live_battery_mode_profile(BadStr()) is None
    assert runtime.normalize_live_battery_mode_profile("   ") is None
    assert runtime.normalize_live_battery_mode_profile("Full Backup") == "backup_only"
    assert (
        runtime.normalize_live_battery_mode_profile("Self-Consumption")
        == "self-consumption"
    )
    assert runtime.normalize_live_battery_mode_profile("backup_only") == "backup_only"
    assert runtime.normalize_live_battery_mode_profile("not-a-mode") == "not-a-mode"
    assert runtime.normalize_live_battery_mode_profile(None) is None

    assert runtime.normalize_live_battery_mode_profile(savings_label) == "cost_savings"
    coord._battery_profile = "ai_optimisation"  # noqa: SLF001
    assert (
        runtime.normalize_live_battery_mode_profile(savings_label) == "ai_optimisation"
    )
    coord._battery_pending_profile = "cost_savings"  # noqa: SLF001
    assert runtime.normalize_live_battery_mode_profile(savings_label) == "cost_savings"
    coord._battery_profile = "cost_savings"  # noqa: SLF001
    coord._battery_pending_profile = "ai_optimisation"  # noqa: SLF001
    assert (
        runtime.normalize_live_battery_mode_profile(f"  {savings_label.upper()}  ")
        == "ai_optimisation"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("profile", "label"),
    [("cost_savings", "Savings"), ("ai_optimisation", "AI Optimisation")],
)
async def test_savings_mode_readback_confirms_profile_and_preserves_controls(
    coordinator_factory, profile, label
) -> None:
    from custom_components.enphase_ev.select import SystemProfileSelect
    from custom_components.enphase_ev.sensor import EnphaseSystemProfileStatusSensor

    coord = coordinator_factory()
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    coord._battery_backup_percentage = 20  # noqa: SLF001
    coord._battery_show_savings_mode = True  # noqa: SLF001
    coord._battery_show_ai_optimisation_mode = (
        profile == "ai_optimisation"
    )  # noqa: SLF001
    coord._battery_show_full_backup = True  # noqa: SLF001
    coord._battery_user_is_owner = True  # noqa: SLF001
    coord.client.set_battery_profile = AsyncMock(return_value={"message": "success"})
    coord.async_request_refresh = AsyncMock()
    coord.client.battery_status = AsyncMock(
        return_value={"storages": [{"id": "123", "battery_mode": "Savings Mode"}]}
    )
    coord.client.storm_guard_profile = AsyncMock(
        return_value=_profile_payload(
            profile=profile,
            subtype="prioritize-energy" if profile == "ai_optimisation" else None,
        )
    )

    await coord.battery_runtime.async_set_system_profile(profile)
    update = coord.control_updates.updates[("system_profile", None)]
    assert update.status == "pending"

    await coord.battery_runtime.async_refresh_battery_status(force=True)
    assert update.status == "pending"
    await coord.battery_runtime.async_refresh_storm_guard_profile(force=True)
    await coord.battery_runtime.async_refresh_battery_status(force=True)

    assert update.status == "confirmed"
    assert coord.control_updates.pending("system_profile") is False
    assert coord.battery_profile_pending is False
    assert coord.battery_live_profile == profile
    select = SystemProfileSelect(coord)
    assert select.current_option == label
    assert select.options == (
        ["Self-Consumption", "Savings", "AI Optimisation", "Full Backup"]
        if profile == "ai_optimisation"
        else ["Self-Consumption", "Savings", "Full Backup"]
    )
    sensor = EnphaseSystemProfileStatusSensor(coord)
    assert sensor.native_value == label
    assert sensor.extra_state_attributes["live_profile"] == profile
    assert sensor.extra_state_attributes["effective_profile"] == profile
    assert coord.savings_use_battery_switch_available is (profile == "cost_savings")


def test_battery_status_payload_tracks_live_profile_without_clearing_pending(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    coord._battery_pending_profile = "backup_only"  # noqa: SLF001
    coord._battery_pending_reserve = 100  # noqa: SLF001
    coord._battery_pending_require_exact_settings = False  # noqa: SLF001
    coord._battery_pending_authoritative_confirmation_required = True  # noqa: SLF001

    coord.battery_runtime.parse_battery_status_payload(
        {
            "storages": [
                {
                    "id": "123",
                    "battery_mode": "Full Backup",
                    "current_charge": "75%",
                    "available_energy": "7.5",
                    "max_capacity": "10",
                    "status": "normal",
                }
            ]
        }
    )

    assert coord._battery_live_profile == "backup_only"  # noqa: SLF001
    assert coord._battery_live_profile_label == "Full Backup"  # noqa: SLF001
    assert coord._battery_live_profile_sample_utc is not None  # noqa: SLF001
    assert coord.battery_profile_pending is True
    assert coord.battery_selected_profile == "backup_only"

    coord.battery_runtime.parse_battery_status_payload({"storages": [{"id": "123"}]})
    assert coord._battery_live_profile is None  # noqa: SLF001
    assert coord._battery_live_profile_label is None  # noqa: SLF001
    assert coord._battery_live_profile_sample_utc is None  # noqa: SLF001

    coord._battery_live_profile = "backup_only"  # noqa: SLF001
    coord._battery_live_profile_label = "Full Backup"  # noqa: SLF001
    coord._battery_live_profile_sample_utc = datetime.now(timezone.utc)  # noqa: SLF001
    coord.battery_runtime.parse_battery_status_payload(None)
    assert coord._battery_live_profile is None  # noqa: SLF001
    assert coord._battery_live_profile_label is None  # noqa: SLF001
    assert coord._battery_live_profile_sample_utc is None  # noqa: SLF001


def test_battery_status_payload_clears_pending_when_no_profile_endpoint_value(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord._battery_pending_profile = "backup_only"  # noqa: SLF001
    coord._battery_pending_reserve = 100  # noqa: SLF001
    coord._battery_pending_require_exact_settings = False  # noqa: SLF001

    coord.battery_runtime.parse_battery_status_payload(
        {
            "storages": [
                {
                    "id": "123",
                    "battery_mode": "Full Backup",
                    "current_charge": "75%",
                }
            ]
        }
    )

    assert coord.battery_profile_pending is False
    assert coord.battery_profile == "backup_only"
    assert coord.battery_effective_profile == "backup_only"


def test_either_configured_or_live_profile_confirms_pending(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    coord._battery_live_profile = "backup_only"  # noqa: SLF001
    coord._battery_backup_percentage = 20  # noqa: SLF001
    coord._battery_pending_profile = "self-consumption"  # noqa: SLF001
    coord._battery_pending_reserve = 20  # noqa: SLF001
    coord._battery_pending_require_exact_settings = False  # noqa: SLF001

    assert coord._effective_profile_matches_pending() is True  # noqa: SLF001

    coord._battery_profile = "backup_only"  # noqa: SLF001
    coord._battery_live_profile = "self-consumption"  # noqa: SLF001
    assert coord._effective_profile_matches_pending() is True  # noqa: SLF001


def test_configured_profile_wins_over_stale_live_profile(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord._battery_profile = "backup_only"  # noqa: SLF001
    coord._battery_live_profile = "self-consumption"  # noqa: SLF001

    assert coord.battery_effective_profile == "backup_only"
    assert coord.battery_selected_profile == "backup_only"
    assert coord.battery_effective_profile_display == "Full Backup"
    assert "self-consumption" in coord.battery_profile_option_keys


def test_live_profile_confirmation_promotes_pending_profile(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord._battery_profile = "backup_only"  # noqa: SLF001
    coord._battery_backup_percentage = 100  # noqa: SLF001
    coord._battery_live_profile = "self-consumption"  # noqa: SLF001
    coord._battery_pending_profile = "self-consumption"  # noqa: SLF001
    coord._battery_pending_reserve = 20  # noqa: SLF001
    coord._battery_pending_require_exact_settings = False  # noqa: SLF001

    coord.battery_runtime.confirm_battery_pending()

    assert coord.battery_profile_pending is False
    assert coord.battery_profile == "self-consumption"
    assert coord.battery_effective_profile == "self-consumption"
    assert coord.battery_effective_backup_percentage == 20
    assert coord.battery_selected_profile == "self-consumption"
    assert coord.battery_selected_backup_percentage == 20


@pytest.mark.asyncio
async def test_cancel_pending_profile_change_does_not_promote_live_match(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord._battery_profile = "backup_only"  # noqa: SLF001
    coord._battery_backup_percentage = 100  # noqa: SLF001
    coord._battery_live_profile = "self-consumption"  # noqa: SLF001
    coord._battery_pending_profile = "self-consumption"  # noqa: SLF001
    coord._battery_pending_reserve = 20  # noqa: SLF001
    coord._battery_pending_requested_at = datetime.now(timezone.utc)  # noqa: SLF001
    coord.client.cancel_battery_profile_update = AsyncMock(
        return_value={"message": "success"}
    )
    coord.async_request_refresh = AsyncMock()
    coord.kick_fast = MagicMock()

    await coord.async_cancel_pending_profile_change()

    coord.client.cancel_battery_profile_update.assert_awaited_once()
    assert coord.battery_profile_pending is False
    assert coord.battery_profile == "backup_only"
    assert coord.battery_effective_backup_percentage == 100


def test_collect_site_metrics_includes_live_battery_profile(
    coordinator_factory,
) -> None:
    sample_utc = datetime(2026, 4, 25, tzinfo=timezone.utc)
    coord = coordinator_factory()
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    coord._battery_live_profile = "backup_only"  # noqa: SLF001
    coord._battery_live_profile_label = "Full Backup"  # noqa: SLF001
    coord._battery_live_profile_sample_utc = sample_utc  # noqa: SLF001

    metrics = coord.collect_site_metrics()

    assert metrics["battery_profile"] == "self-consumption"
    assert metrics["battery_live_profile"] == "backup_only"
    assert metrics["battery_live_profile_label"] == "Full Backup"
    assert metrics["battery_live_profile_raw"] == "Full Backup"
    assert metrics["battery_live_profile_sample_utc"] == sample_utc.isoformat()


@pytest.mark.asyncio
async def test_split_profile_recovery_nudges_reserve_then_restores(
    coordinator_factory, monkeypatch
) -> None:
    from custom_components.enphase_ev import battery_runtime as battery_runtime_module

    monkeypatch.setattr(
        battery_runtime_module, "_PROFILE_RECOVERY_RESERVE_RESTORE_DELAY_S", 0
    )
    monkeypatch.setattr(battery_runtime_module, "BATTERY_PROFILE_WRITE_DEBOUNCE_S", 0)
    monkeypatch.setattr(battery_runtime_module, "BATTERY_SETTINGS_WRITE_DEBOUNCE_S", 0)
    coord = coordinator_factory()
    coord._battery_user_is_owner = True  # noqa: SLF001
    coord._battery_user_is_installer = False  # noqa: SLF001
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    coord._battery_live_profile = "backup_only"  # noqa: SLF001
    coord._battery_backup_percentage = 20  # noqa: SLF001
    coord._battery_backup_percentage_min = 5  # noqa: SLF001
    coord._battery_backup_percentage_max = 100  # noqa: SLF001
    coord._battery_show_full_backup = True  # noqa: SLF001
    coord.client.set_battery_settings_compat = AsyncMock(
        return_value={"message": "success"}
    )
    coord.async_request_refresh = AsyncMock()
    coord.kick_fast = MagicMock()

    recovered = await coord.battery_runtime.async_recover_split_battery_profile(
        profile="self-consumption",
        reserve=20,
    )
    task = coord._battery_profile_recovery_restore_task  # noqa: SLF001
    assert task is not None
    await task

    assert recovered is True
    assert coord.client.set_battery_settings_compat.await_count == 2
    first_call, second_call = coord.client.set_battery_settings_compat.await_args_list
    assert first_call.args[0] == {"batteryBackupPercentage": 25}
    assert first_call.kwargs == {
        "merged_payload": True,
        "strip_devices": True,
        "on_accepted_profile": None,
    }
    assert second_call.args[0] == {"batteryBackupPercentage": 20}
    assert second_call.kwargs == {
        "merged_payload": True,
        "strip_devices": True,
        "on_accepted_profile": None,
    }
    assert coord._battery_profile_recovery_restore_task is None  # noqa: SLF001


@pytest.mark.asyncio
async def test_battery_reserve_only_and_recovery_edge_branches(
    coordinator_factory, monkeypatch
) -> None:
    from custom_components.enphase_ev import battery_runtime as battery_runtime_module
    from homeassistant.exceptions import ServiceValidationError

    monkeypatch.setattr(
        battery_runtime_module, "_PROFILE_RECOVERY_RESERVE_RESTORE_DELAY_S", 60
    )
    coord = coordinator_factory()
    runtime = coord.battery_runtime

    with pytest.raises(ServiceValidationError, match="unavailable"):
        await runtime.async_apply_battery_reserve_only(profile="", reserve=20)

    assert (
        runtime._profile_recovery_reserve_nudge("backup_only", 100) is None
    )  # noqa: SLF001
    coord._battery_backup_percentage_min = 5  # noqa: SLF001
    coord._battery_backup_percentage_max = 100  # noqa: SLF001
    assert (
        runtime._profile_recovery_reserve_nudge("self-consumption", 100) == 95
    )  # noqa: SLF001
    coord._battery_backup_percentage_min = 20  # noqa: SLF001
    coord._battery_backup_percentage_max = 20  # noqa: SLF001
    assert (
        runtime._profile_recovery_reserve_nudge("self-consumption", 20) is None
    )  # noqa: SLF001

    coord.hass = object()
    runtime._schedule_profile_recovery_reserve_restore(
        "self-consumption", 20
    )  # noqa: SLF001
    first_task = coord._battery_profile_recovery_restore_task  # noqa: SLF001
    runtime._schedule_profile_recovery_reserve_restore(
        "self-consumption", 20
    )  # noqa: SLF001
    second_task = coord._battery_profile_recovery_restore_task  # noqa: SLF001
    await asyncio.sleep(0)
    assert first_task.cancelled() or first_task.done()
    assert second_task is not first_task
    second_task.cancel()
    with suppress(asyncio.CancelledError):
        await second_task


@pytest.mark.asyncio
async def test_profile_recovery_restore_logs_and_clears_failed_restore(
    coordinator_factory, monkeypatch
) -> None:
    from custom_components.enphase_ev import battery_runtime as battery_runtime_module

    monkeypatch.setattr(
        battery_runtime_module, "_PROFILE_RECOVERY_RESERVE_RESTORE_DELAY_S", 0
    )
    coord = coordinator_factory()
    coord.hass = object()
    coord.battery_runtime.async_apply_battery_reserve_only = AsyncMock(
        side_effect=RuntimeError("boom")
    )

    coord.battery_runtime._schedule_profile_recovery_reserve_restore(  # noqa: SLF001
        "self-consumption",
        20,
    )
    task = coord._battery_profile_recovery_restore_task  # noqa: SLF001
    await task

    assert coord._battery_profile_recovery_restore_task is None  # noqa: SLF001
    coord.battery_runtime.async_apply_battery_reserve_only.assert_awaited_once_with(
        profile="self-consumption",
        reserve=20,
        require_exact_pending_match=False,
    )


@pytest.mark.asyncio
async def test_split_profile_recovery_skips_when_not_applicable(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord._battery_user_is_owner = True  # noqa: SLF001
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    coord._battery_backup_percentage = 20  # noqa: SLF001
    coord.client.set_battery_profile = AsyncMock(return_value={"message": "success"})

    assert (
        await coord.battery_runtime.async_recover_split_battery_profile(
            profile="",
            reserve=20,
        )
        is False
    )

    assert (
        await coord.battery_runtime.async_recover_split_battery_profile(
            profile="self-consumption",
            reserve=20,
        )
        is False
    )

    coord._battery_live_profile = "self-consumption"  # noqa: SLF001
    assert (
        await coord.battery_runtime.async_recover_split_battery_profile(
            profile="self-consumption",
            reserve=20,
        )
        is False
    )

    coord._battery_live_profile = "backup_only"  # noqa: SLF001
    coord._battery_profile = "cost_savings"  # noqa: SLF001
    assert (
        await coord.battery_runtime.async_recover_split_battery_profile(
            profile="self-consumption",
            reserve=20,
        )
        is False
    )

    coord._battery_profile = "backup_only"  # noqa: SLF001
    coord._battery_live_profile = "self-consumption"  # noqa: SLF001
    assert (
        await coord.battery_runtime.async_recover_split_battery_profile(
            profile="backup_only",
            reserve=100,
        )
        is False
    )
    coord.client.set_battery_profile.assert_not_awaited()


@pytest.mark.asyncio
async def test_system_profile_setter_returns_after_split_recovery(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord._battery_user_is_owner = True  # noqa: SLF001
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    coord.client.set_battery_profile = AsyncMock(return_value={"message": "success"})
    coord.battery_runtime.async_recover_split_battery_profile = AsyncMock(
        return_value=True
    )

    await coord.battery_runtime.async_set_system_profile("self-consumption")

    coord.battery_runtime.async_recover_split_battery_profile.assert_awaited_once()
    coord.client.set_battery_profile.assert_not_awaited()


def test_pending_profile_issue_noop_when_already_reported(
    coordinator_factory, mock_issue_registry
) -> None:
    from custom_components.enphase_ev.const import BATTERY_PROFILE_PENDING_TIMEOUT_S

    coord = coordinator_factory()
    mock_issue_registry.deleted.clear()
    coord._battery_profile_issue_reported = True  # noqa: SLF001
    coord._battery_pending_profile = "cost_savings"  # noqa: SLF001
    coord._battery_pending_requested_at = datetime.now(
        timezone.utc
    ) - timedelta(  # noqa: SLF001
        seconds=BATTERY_PROFILE_PENDING_TIMEOUT_S + 60
    )

    coord._sync_battery_profile_pending_issue()  # noqa: SLF001

    assert mock_issue_registry.created == []
    assert mock_issue_registry.deleted == []


@pytest.mark.asyncio
async def test_battery_profile_setter_validation_and_fallbacks(
    coordinator_factory,
) -> None:
    from custom_components.enphase_ev.coordinator import ServiceValidationError

    coord = coordinator_factory()
    # Isolate API validation from the separately tested confirmation guard.
    coord.control_updates = None
    coord.client.set_battery_profile = AsyncMock(return_value={"message": "success"})
    coord.client.set_battery_settings_compat = AsyncMock(return_value={})
    coord.client.battery_site_settings = AsyncMock(return_value={"data": {}})
    coord.async_request_refresh = AsyncMock()
    coord.kick_fast = MagicMock()

    with pytest.raises(ServiceValidationError, match="unavailable"):
        await coord._async_apply_battery_profile(profile="", reserve=10)  # noqa: SLF001

    coord._battery_site_settings_cache_until = 10**12  # noqa: SLF001
    await coord._async_refresh_battery_site_settings()  # noqa: SLF001
    coord.client.battery_site_settings.assert_not_called()

    with pytest.raises(ServiceValidationError, match="unavailable"):
        await coord.battery_runtime.async_set_system_profile("")

    coord._battery_show_charge_from_grid = True  # noqa: SLF001
    with pytest.raises(ServiceValidationError, match="not supported"):
        await coord.battery_runtime.async_set_system_profile("cost_savings")

    coord._battery_profile = None  # noqa: SLF001
    with pytest.raises(ServiceValidationError, match="unavailable"):
        await coord.async_set_battery_reserve(30)

    coord._battery_user_is_owner = True  # noqa: SLF001
    coord._battery_user_is_installer = False  # noqa: SLF001
    coord.battery_runtime.parse_battery_profile_payload(
        _profile_payload(
            profile="cost_savings", reserve=25, subtype="prioritize-energy"
        )
    )
    await coord.async_set_battery_reserve(5)
    args = coord.client.set_battery_settings_compat.await_args.args
    kwargs = coord.client.set_battery_settings_compat.await_args.kwargs
    assert args[0] == {"batteryBackupPercentage": 5}
    assert kwargs == {
        "merged_payload": True,
        "strip_devices": True,
        "on_accepted_profile": ANY,
        "validate_payload": ANY,
    }
    assert coord._battery_pending_sub_type == "prioritize-energy"  # noqa: SLF001

    coord._clear_battery_pending()  # noqa: SLF001
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    with pytest.raises(ServiceValidationError, match="Savings profile must be active"):
        await coord.async_set_savings_use_battery_after_peak(False)

    coord.battery_runtime.parse_battery_profile_payload(
        _profile_payload(
            profile="ai_optimisation", reserve=10, subtype="prioritize-energy"
        )
    )
    coord._battery_profile_last_write_mono = time.monotonic() - 10  # noqa: SLF001
    coord._battery_settings_last_write_mono = time.monotonic() - 10  # noqa: SLF001
    coord.client.set_battery_settings_compat.reset_mock()
    await coord.async_set_battery_reserve(5)
    args = coord.client.set_battery_settings_compat.await_args.args
    kwargs = coord.client.set_battery_settings_compat.await_args.kwargs
    assert args[0] == {"batteryBackupPercentage": 5}
    assert kwargs == {
        "merged_payload": True,
        "strip_devices": True,
        "on_accepted_profile": ANY,
        "validate_payload": ANY,
    }
    kwargs["validate_payload"]({"batteryBackupPercentage": 5})
    assert coord._battery_pending_sub_type == "prioritize-energy"  # noqa: SLF001

    coord._clear_battery_pending()  # noqa: SLF001
    coord._battery_profile = "cost_savings"  # noqa: SLF001
    coord._battery_backup_percentage = None  # noqa: SLF001
    coord._battery_profile_reserve_memory.pop("cost_savings", None)  # noqa: SLF001
    coord._battery_profile_last_write_mono = time.monotonic() - 10  # noqa: SLF001
    coord.client.set_battery_profile.reset_mock()
    await coord.async_set_savings_use_battery_after_peak(True)
    kwargs = coord.client.set_battery_profile.await_args.kwargs
    assert kwargs["battery_backup_percentage"] == 20


def test_profile_only_pending_match_allows_reserve_drift(coordinator_factory) -> None:
    coord = coordinator_factory()
    coord._battery_pending_profile = "self-consumption"  # noqa: SLF001
    coord._battery_pending_reserve = 20  # noqa: SLF001
    coord._battery_pending_sub_type = None  # noqa: SLF001
    coord._battery_pending_require_exact_settings = False  # noqa: SLF001
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    coord._battery_backup_percentage = 45  # noqa: SLF001

    assert coord._effective_profile_matches_pending() is True  # noqa: SLF001


def test_profile_payload_keeps_recent_local_pending_when_backend_still_mismatched(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord._battery_pending_profile = "backup_only"  # noqa: SLF001
    coord._battery_pending_reserve = 100  # noqa: SLF001
    coord._battery_pending_requested_at = datetime.now(timezone.utc)  # noqa: SLF001
    coord._battery_profile = "self-consumption"  # noqa: SLF001

    coord.battery_runtime.parse_battery_profile_payload(
        {
            "data": {
                "profile": "self-consumption",
                "batteryBackupPercentage": 20,
                "isBatteryChangePending": False,
            }
        }
    )

    assert coord.battery_profile_pending is True
    assert coord._battery_backend_profile_update_pending is False  # noqa: SLF001
    assert coord._battery_backend_not_pending_observed_at is not None  # noqa: SLF001


def test_settings_payload_clears_stale_local_pending_when_backend_change_completed(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord._battery_pending_profile = "backup_only"  # noqa: SLF001
    coord._battery_pending_reserve = 100  # noqa: SLF001
    now = datetime.now(timezone.utc)
    coord._battery_pending_requested_at = now - timedelta(
        seconds=FAST_TOGGLE_POLL_HOLD_S + 5
    )  # noqa: SLF001
    coord._battery_backend_not_pending_observed_at = now - timedelta(
        seconds=5
    )  # noqa: SLF001
    coord._battery_profile = "self-consumption"  # noqa: SLF001

    coord.battery_runtime.parse_battery_settings_payload(
        {
            "data": {
                "profile": "self-consumption",
                "batteryBackupPercentage": 20,
                "isBatteryChangePending": False,
            }
        }
    )

    assert coord.battery_profile_pending is False
    assert coord._battery_backend_profile_update_pending is None  # noqa: SLF001
    assert coord._battery_backend_not_pending_observed_at is None  # noqa: SLF001


@pytest.mark.asyncio
async def test_battery_payload_snapshots_are_saved_and_redacted(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord.client.battery_site_settings = AsyncMock(
        return_value={"data": {"showSavingsMode": True}, "userId": "123"}
    )
    coord.client.storm_guard_profile = AsyncMock(
        return_value={
            "data": {
                "profile": "self-consumption",
                "batteryBackupPercentage": 20,
                "stormGuardState": "enabled",
            },
            "token": "secret-token",
        }
    )

    await coord._async_refresh_battery_site_settings(force=True)  # noqa: SLF001
    await coord._async_refresh_storm_guard_profile(force=True)  # noqa: SLF001

    assert coord._battery_site_settings_payload is not None  # noqa: SLF001
    assert (
        coord._battery_site_settings_payload["userId"] == "[redacted]"
    )  # noqa: SLF001
    assert coord._battery_profile_payload is not None  # noqa: SLF001
    assert coord._battery_profile_payload["token"] == "[redacted]"  # noqa: SLF001
    nested = {
        "userId": "123",
        "device_link": "https://enlighten.example/systems/9990001/envoys/200001",
        "connection_details": {
            "interface_ip": {"ethernet": "192.0.2.10"},
        },
        "nested": {
            "Authorization": "Bearer abc",
            "X-XSRF-Token": "xsrf",
            "refresh-token": "refresh",
            "items": [
                {"cookie": "a=b"},
                {"username": "user@example.com"},
                {
                    "default_route": "192.168.1.1 (Ethernet)",
                    "mac_addr": "00:11:22:33:44:55",
                    "ip_addr": "192.0.2.10",
                    "gateway_ip_addr": "192.0.2.1",
                },
                {"safe": "ok"},
            ],
        },
    }
    redacted_nested = coord._redact_battery_payload(nested)  # noqa: SLF001
    assert redacted_nested["userId"] == "[redacted]"
    assert redacted_nested["nested"]["Authorization"] == "[redacted]"
    assert redacted_nested["nested"]["X-XSRF-Token"] == "[redacted]"
    assert redacted_nested["nested"]["refresh-token"] == "[redacted]"
    assert redacted_nested["device_link"] == "[redacted]"
    assert redacted_nested["connection_details"]["interface_ip"] == "[redacted]"
    assert redacted_nested["nested"]["items"][0]["cookie"] == "[redacted]"
    assert redacted_nested["nested"]["items"][1]["username"] == "[redacted]"
    assert redacted_nested["nested"]["items"][2]["default_route"] == "[redacted]"
    assert redacted_nested["nested"]["items"][2]["mac_addr"] == "[redacted]"
    assert redacted_nested["nested"]["items"][2]["ip_addr"] == "[redacted]"
    assert redacted_nested["nested"]["items"][2]["gateway_ip_addr"] == "[redacted]"
    assert redacted_nested["nested"]["items"][3]["safe"] == "ok"


@pytest.mark.asyncio
async def test_battery_payload_snapshots_wrap_non_dict_payloads(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord.client.battery_site_settings = AsyncMock(return_value=["unexpected"])
    coord.client.storm_guard_profile = AsyncMock(return_value=["unexpected"])

    await coord._async_refresh_battery_site_settings(force=True)  # noqa: SLF001
    await coord._async_refresh_storm_guard_profile(force=True)  # noqa: SLF001

    assert coord._battery_site_settings_payload == {
        "value": ["unexpected"]
    }  # noqa: SLF001
    assert coord._battery_profile_payload == {"value": ["unexpected"]}  # noqa: SLF001


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "live",
    [
        "cost_savings",
        "backup_only",
        "limited",
        "invalid",
        "below_floor",
        "new_settings",
    ],
)
async def test_savings_partial_edit_rechecks_reserve(coordinator_factory, live):
    coord = coordinator_factory()
    coord._battery_profile = "cost_savings"
    coord._battery_backup_percentage = 21
    coord._battery_show_savings_mode = True
    coord._battery_show_charge_from_grid = True
    coord.async_request_refresh = AsyncMock()
    coord.kick_fast = MagicMock()
    coord.client.set_battery_profile = AsyncMock(return_value={"message": "success"})
    coord.note_endpoint_family_success("storm_guard")
    health = coord._endpoint_family_state("storm_guard")
    health.last_success_mono -= 120
    health.cooldown_active = live == "limited"
    coord.client.storm_guard_profile = AsyncMock(
        return_value=_profile_payload(
            profile="backup_only" if live == "backup_only" else "cost_savings",
            reserve={"invalid": 150, "below_floor": 2}.get(live, 40),
        )
    )
    if live == "new_settings":
        coord.client.storm_guard_profile.return_value = _profile_payload(
            profile="cost_savings", reserve=20
        )
        await coord.battery_runtime.async_refresh_storm_guard_profile(force=True)
        coord.battery_runtime.apply_battery_settings_readback(
            _profile_payload(profile="cost_savings", reserve=40)
        )
        assert coord.battery_selected_backup_percentage == 40
    if live in ("cost_savings", "new_settings"):
        await coord.async_set_savings_use_battery_after_peak(True)
        coord.client.storm_guard_profile.assert_awaited_once()
        assert (
            coord.client.set_battery_profile.await_args.kwargs[
                "battery_backup_percentage"
            ]
            == 40
        )
    else:
        with pytest.raises(ServiceValidationError):
            await coord.async_set_savings_use_battery_after_peak(True)
        coord.client.set_battery_profile.assert_not_awaited()
        assert coord.client.storm_guard_profile.await_count == int(live != "limited")

        if live == "invalid":
            coord.control_updates.cleanup()
            with pytest.raises(ServiceValidationError):
                await coord.async_set_savings_use_battery_after_peak(True)
            coord.client.set_battery_profile.assert_not_awaited()
