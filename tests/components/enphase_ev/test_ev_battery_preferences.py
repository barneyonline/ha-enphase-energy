"""Regression coverage for the site BatteryConfig EV preference contract."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

from aiohttp import ClientResponseError
import pytest
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.enphase_ev.api_client import battery_surface
from custom_components.enphase_ev.battery_runtime import BatteryRuntime
from custom_components.enphase_ev.ev_battery_preferences import (
    EVBatteryPreference,
    EVBatteryPreferences,
    preferences_for,
)
from custom_components.enphase_ev.number import (
    BatteryReserveNumber,
    EVBatteryLimitNumber,
)
from custom_components.enphase_ev.select import SystemProfileSelect
from custom_components.enphase_ev.switch import (
    ChargeFromGridScheduleSwitch,
    ChargeFromGridSwitch,
    DischargeToGridScheduleSwitch,
    GreenBatterySwitch,
    RestrictBatteryDischargeScheduleSwitch,
    _retained_site_switch_keys,
)

from .random_ids import RANDOM_SERIAL

from .device_info_helpers import device_info_fields


def payload(enabled=False, limit=90, minimum=10):
    return {
        "data": {
            "devices": {
                "iqEvse": {
                    "useBatteryForEVSE": enabled,
                    "batteryLimit": limit,
                    "minBatteryLimit": minimum,
                }
            },
            "batteryBackupPercentage": 37,
            "batteryBackupPercentageMax": 80,
        }
    }


def ai_settings_payload():
    settings = payload(False, 0, 20)
    settings["data"].update(
        {
            "profile": "ai_optimisation",
            "batteryBackupPercentage": 20,
            "cfgControl": {"show": True, "enabled": True, "locked": True},
            "dtgControl": {"show": True, "enabled": True, "locked": True},
            "rbdControl": {"show": True, "enabled": False, "locked": True},
            "chargeFromGrid": True,
            "chargeFromGridScheduleEnabled": False,
        }
    )
    return settings


@pytest.mark.asyncio
async def test_ai_settings_show_effective_values_and_block_writes(
    coordinator_factory,
):
    coord = coordinator_factory()
    coord.battery_state._battery_user_is_owner = True
    runtime = coord.battery_runtime
    settings = ai_settings_payload()
    settings["data"]["batteryBackupPercentageMin"] = 20
    coord.client.battery_settings_details = AsyncMock(return_value=settings)
    assert await runtime.async_refresh_battery_settings(force=True)
    coord.client.set_ev_battery_preference = AsyncMock()
    coord.client.set_battery_settings = AsyncMock()
    number = EVBatteryLimitNumber(coord)
    ev_switch = GreenBatterySwitch(coord, RANDOM_SERIAL)
    grid_charge = ChargeFromGridSwitch(coord)
    grid_discharge = DischargeToGridScheduleSwitch(coord)
    restrict_discharge = RestrictBatteryDischargeScheduleSwitch(coord)

    metrics = coord.collect_site_metrics()
    assert metrics["charge_from_grid_schedule_switch_available"] is False
    assert not ChargeFromGridScheduleSwitch(coord).available
    assert metrics["charge_from_grid_switch_available"] is grid_charge.available
    assert (
        metrics["discharge_to_grid_schedule_switch_available"]
        is grid_discharge.available
    )
    assert (
        metrics["restrict_battery_discharge_schedule_switch_available"]
        is restrict_discharge.available
    )

    assert number.available
    assert number.native_value == 20
    assert number.extra_state_attributes["read_only"] is True
    assert {
        "charge_from_grid",
        "discharge_to_grid_schedule",
        "restrict_battery_discharge_schedule",
    } <= _retained_site_switch_keys(coord)
    for switch, enabled in (
        (ev_switch, True),
        (grid_charge, True),
        (grid_discharge, True),
        (restrict_discharge, False),
    ):
        assert switch.available
        assert switch.is_on is enabled
        assert switch.extra_state_attributes["read_only"] is True
        with pytest.raises(ServiceValidationError):
            await (switch.async_turn_off() if enabled else switch.async_turn_on())
    with pytest.raises(ServiceValidationError):
        await number.async_set_native_value(25)
    with pytest.raises(ServiceValidationError):
        await coord.async_set_charge_from_grid_schedule_enabled(True)
    assert number.native_value == 20
    coord.client.battery_settings_details.assert_awaited_once_with()
    coord.client.set_ev_battery_preference.assert_not_awaited()
    coord.client.set_battery_settings.assert_not_awaited()

    settings["data"]["batteryBackupPercentage"] = 5
    settings["data"]["batteryBackupPercentageMin"] = 5
    settings["data"]["dtgControl"]["show"] = False
    runtime.apply_battery_settings_readback(settings)
    assert number.native_value == 5
    assert number.native_min_value == 0
    assert not grid_discharge.available
    assert "discharge_to_grid_schedule" not in _retained_site_switch_keys(coord)

    manual = payload(False, 95, 10)
    manual["data"]["profile"] = "self-consumption"
    runtime.apply_battery_settings_readback(manual)
    runtime.ev_preferences.observe(manual)
    assert number.native_value == 95
    assert "read_only" not in number.extra_state_attributes
    assert ev_switch.is_on is False
    assert "read_only" not in ev_switch.extra_state_attributes


@pytest.mark.asyncio
async def test_pending_ai_profile_blocks_ev_write_during_settings_read(
    coordinator_factory,
):
    coord = coordinator_factory()
    coord.battery_state._battery_user_is_owner = True
    prefs = coord.battery_runtime.ev_preferences
    prefs.observe(payload())

    async def read_settings():
        coord.battery_state._battery_pending_profile = "ai_optimisation"
        return payload()

    coord.client.battery_settings_details = AsyncMock(side_effect=read_settings)
    coord.client.set_ev_battery_preference = AsyncMock()

    with pytest.raises(ServiceValidationError):
        await EVBatteryLimitNumber(coord).async_set_native_value(25)
    coord.client.set_ev_battery_preference.assert_not_awaited()


@pytest.mark.parametrize("flat", [False, True])
@pytest.mark.asyncio
async def test_fresh_ai_settings_block_ev_writes_before_profile_poll(
    coordinator_factory,
    flat,
):
    coord = coordinator_factory()
    coord.battery_state._battery_user_is_owner = True
    runtime = coord.battery_runtime
    runtime.parse_battery_settings_payload(
        {
            "data": {
                "profile": "self-consumption",
                "dtgControl": {"show": True, "enabled": True},
            }
        }
    )
    prefs = runtime.ev_preferences
    prefs.observe(payload())
    settings = ai_settings_payload()
    del settings["data"]["dtgControl"]
    settings["data"]["isUseBatteryForEVSESupported"] = True
    coord.client.battery_settings_details = AsyncMock(
        return_value=settings["data"] if flat else settings
    )
    coord.client.set_ev_battery_preference = AsyncMock(
        side_effect=ClientResponseError(
            Mock(real_url="battery preference"), (), status=400
        )
    )

    number = EVBatteryLimitNumber(coord)
    with pytest.raises(ServiceValidationError):
        await number.async_set_native_value(25)
    assert number.available
    assert number.native_value == 20
    assert number.extra_state_attributes["read_only"] is True
    assert coord.battery_dtg_control is None
    assert not DischargeToGridScheduleSwitch(coord).available
    coord.client.set_ev_battery_preference.assert_not_awaited()


@pytest.mark.asyncio
async def test_live_profile_controls_display_during_profile_disagreement(
    coordinator_factory,
):
    coord = coordinator_factory()
    coord.battery_state._battery_user_is_owner = True
    coord.battery_runtime.apply_battery_settings_readback(ai_settings_payload())
    coord.battery_state._battery_profile = "self-consumption"
    coord.battery_state._battery_live_profile = "ai_optimisation"
    prefs = coord.battery_runtime.ev_preferences
    prefs.observe(payload(False, 95))
    number = EVBatteryLimitNumber(coord)
    profile = SystemProfileSelect(coord)
    assert profile.current_option == "AI Optimisation"
    assert number.native_value == 20
    assert number.extra_state_attributes["read_only"] is True

    coord.battery_state._battery_profile = "ai_optimisation"
    coord.battery_state._battery_live_profile = "self-consumption"
    assert profile.current_option == "Self-Consumption"
    assert number.native_value == 95
    coord.client.battery_settings_details = AsyncMock()
    with pytest.raises(ServiceValidationError):
        await number.async_set_native_value(25)
    coord.client.battery_settings_details.assert_not_awaited()


@pytest.mark.parametrize("explicit_capability", [False, True])
@pytest.mark.asyncio
async def test_ai_ev_uses_confirmed_reserve_without_manual_preferences(
    coordinator_factory, explicit_capability
):
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    settings = ai_settings_payload()
    del settings["data"]["devices"]
    if explicit_capability:
        settings["data"]["isUseBatteryForEVSESupported"] = True
    else:
        runtime.ev_preferences.observe(payload())
    coord.client.battery_settings_details = AsyncMock(return_value=settings)
    assert await runtime.async_refresh_battery_settings(force=True)

    number = EVBatteryLimitNumber(coord)
    switch = GreenBatterySwitch(coord, RANDOM_SERIAL)
    assert runtime.ev_preferences.value is None
    assert number.available
    assert number.native_value == BatteryReserveNumber(coord).native_value == 20
    assert switch.available
    assert switch.is_on

    runtime.set_battery_pending(profile="self-consumption", reserve=35, sub_type=None)
    assert coord.battery_effective_backup_percentage == 35
    assert number.native_value == 20

    runtime.ev_preferences.observe_site_capabilities(
        {"isUseBatteryForEVSESupported": False}
    )
    assert not number.available
    assert not switch.available
    assert not switch.is_on


@pytest.mark.parametrize("ai_settings_first", [False, True])
def test_ai_display_does_not_mix_manual_profile_readback(
    coordinator_factory, ai_settings_first
):
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    coord.battery_state._battery_live_profile = "ai_optimisation"
    ai = ai_settings_payload()
    manual = {
        "data": {
            "profile": "self-consumption",
            "batteryBackupPercentage": 35,
            "cfgControl": {
                "show": True,
                "enabled": False,
                "locked": False,
                "forceScheduleSupported": True,
            },
            "chargeFromGridScheduleEnabled": True,
            "dtgControl": {"show": True, "enabled": False, "locked": False},
            "rbdControl": {"show": True, "enabled": True, "locked": False},
        }
    }
    if ai_settings_first:
        runtime.apply_battery_settings_readback(ai)
    runtime.parse_battery_profile_payload(manual)
    if not ai_settings_first:
        runtime.apply_battery_settings_readback(ai)
    runtime.ev_preferences.observe(ai)

    assert SystemProfileSelect(coord).current_option == "AI Optimisation"
    assert EVBatteryLimitNumber(coord).native_value == 20
    assert ChargeFromGridSwitch(coord).is_on
    assert not ChargeFromGridScheduleSwitch(coord).available
    discharge = DischargeToGridScheduleSwitch(coord)
    assert discharge.is_on
    assert discharge.extra_state_attributes["schedule_enabled"] is True
    assert "start_time" not in discharge.extra_state_attributes
    assert not RestrictBatteryDischargeScheduleSwitch(coord).is_on


@pytest.mark.asyncio
async def test_ai_settings_arriving_before_live_profile_are_ready_on_transition(
    coordinator_factory,
):
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    manual = {"data": {"profile": "self-consumption", "batteryBackupPercentage": 35}}
    runtime.parse_battery_profile_payload(manual)
    coord.client.battery_settings_details = AsyncMock(
        return_value=ai_settings_payload()
    )
    assert await runtime.async_refresh_battery_settings(force=True)
    runtime.parse_battery_profile_payload(manual)
    assert SystemProfileSelect(coord).current_option == "Self-Consumption"
    with pytest.raises(ServiceValidationError):
        runtime.assert_ai_managed_settings_writable()

    runtime.parse_battery_status_payload(
        {"storages": [{"id": 1, "battery_mode": "AI Optimisation"}]}
    )
    assert SystemProfileSelect(coord).current_option == "AI Optimisation"
    assert EVBatteryLimitNumber(coord).native_value == 20
    assert ChargeFromGridSwitch(coord).is_on

    runtime.parse_battery_status_payload({"storages": [{"id": 1}]})
    runtime.parse_battery_status_payload(
        {"storages": [{"id": 1, "battery_mode": "Self-Consumption"}]}
    )
    assert runtime.ai_optimisation_settings.reserve is None
    runtime.parse_battery_status_payload(
        {"storages": [{"id": 1, "battery_mode": "AI Optimisation"}]}
    )
    assert EVBatteryLimitNumber(coord).native_value is None
    assert not ChargeFromGridSwitch(coord).available


@pytest.mark.asyncio
async def test_only_explicit_manual_settings_can_supersede_an_ai_report(
    coordinator_factory,
):
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    manual = {"data": {"profile": "self-consumption", "batteryBackupPercentage": 35}}
    runtime.parse_battery_profile_payload(manual)
    runtime.apply_battery_settings_readback(ai_settings_payload())
    runtime.ev_preferences.observe(ai_settings_payload())

    for settings in (
        None,
        payload(),
        {"data": {"profile": None}},
        {"profile": "unknown"},
        {"profile": False},
    ):
        runtime.apply_battery_settings_readback(settings)
        assert SystemProfileSelect(coord).current_option == "Self-Consumption"
        with pytest.raises(ServiceValidationError):
            await EVBatteryLimitNumber(coord).async_set_native_value(25)
        with pytest.raises(ServiceValidationError):
            await ChargeFromGridSwitch(coord).async_turn_on()
        assert runtime.ai_optimisation_settings.reserve == 20

    runtime.apply_battery_settings_readback(manual)
    assert not coord.battery_ai_optimisation_blocks_writes
    runtime.parse_battery_status_payload(
        {"storages": [{"id": 1, "battery_mode": "AI Optimisation"}]}
    )
    assert EVBatteryLimitNumber(coord).native_value is None
    assert not ChargeFromGridSwitch(coord).available


@pytest.mark.parametrize("unrecognized_profile", ["unknown", "unexpected"])
@pytest.mark.asyncio
async def test_unknown_settings_profile_keeps_settings_only_ai_display(
    coordinator_factory,
    unrecognized_profile,
):
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    settings = ai_settings_payload()
    settings["data"]["operationModeSubType"] = "prioritize-energy"
    unknown = payload(False, 95, 10)
    unknown["data"]["profile"] = unrecognized_profile
    unknown["data"]["operationModeSubType"] = "unexpected-subtype"
    coord.client.battery_settings_details = AsyncMock(side_effect=[settings, unknown])
    assert await runtime.async_refresh_battery_settings(force=True)
    assert await runtime.async_refresh_battery_settings(force=True)
    runtime.parse_battery_status_payload(
        {
            "included_count": 2,
            "storages": [{"id": 1, "battery_mode": "Self-Consumption"}],
        }
    )

    assert SystemProfileSelect(coord).current_option == "AI Optimisation"
    assert EVBatteryLimitNumber(coord).native_value == 20
    assert BatteryReserveNumber(coord).native_value == 20
    assert coord.battery_effective_operation_mode_sub_type == "prioritize-energy"
    grid_charge = ChargeFromGridSwitch(coord)
    assert grid_charge.available
    assert grid_charge.is_on


@pytest.mark.parametrize("source", ["profile", "status"])
@pytest.mark.parametrize("malformed_mode", ["unknown", False])
def test_profile_placeholders_cannot_replace_ai_display(
    coordinator_factory, source, malformed_mode
):
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    settings = ai_settings_payload()
    runtime.apply_battery_settings_readback(settings)
    runtime.ev_preferences.observe(settings)

    if source == "profile":
        runtime.parse_battery_profile_payload(
            {
                "data": {
                    "profile": malformed_mode,
                    "batteryBackupPercentage": 80,
                }
            }
        )
    else:
        runtime.parse_battery_status_payload(
            {"storages": [{"id": 1, "battery_mode": malformed_mode}]}
        )

    assert SystemProfileSelect(coord).current_option == "AI Optimisation"
    assert EVBatteryLimitNumber(coord).native_value == 20
    assert BatteryReserveNumber(coord).native_value == 20
    assert ChargeFromGridSwitch(coord).is_on


@pytest.mark.parametrize("manual_first", ["profile", "settings"])
@pytest.mark.parametrize("has_ai_settings", [False, True])
@pytest.mark.parametrize("initial_profile", ["self-consumption", "ai_optimisation"])
@pytest.mark.asyncio
async def test_incomplete_status_keeps_live_ai_until_manual_mode_is_confirmed(
    coordinator_factory, manual_first, has_ai_settings, initial_profile
):
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    manual = {"data": {"profile": "self-consumption"}}
    runtime.parse_battery_profile_payload({"data": {"profile": initial_profile}})
    if has_ai_settings:
        settings = ai_settings_payload()
        runtime.apply_battery_settings_readback(settings)
        runtime.ev_preferences.observe(settings)
    else:
        runtime.apply_battery_settings_readback(manual)
    runtime.parse_battery_status_payload(
        {"storages": [{"id": 1, "battery_mode": "AI Optimisation"}]}
    )
    runtime.parse_battery_status_payload(
        {"storages": [{"id": 1, "battery_mode": "unknown"}]}
    )

    assert coord.battery_live_profile is None
    assert runtime.profile_mismatch.live is None
    profile = SystemProfileSelect(coord)
    assert profile.current_option == "AI Optimisation"
    assert "AI Optimisation" in profile.options
    assert EVBatteryLimitNumber(coord).native_value == (20 if has_ai_settings else None)
    with pytest.raises(ServiceValidationError):
        await ChargeFromGridSwitch(coord).async_turn_on()

    if manual_first == "profile":
        runtime.parse_battery_profile_payload(manual)
        assert coord.battery_ai_optimisation_blocks_writes
        runtime.apply_battery_settings_readback(manual)
    else:
        runtime.apply_battery_settings_readback(manual)
        assert coord.battery_ai_optimisation_blocks_writes
        runtime.parse_battery_profile_payload(manual)

    assert SystemProfileSelect(coord).current_option == "Self-Consumption"
    assert not coord.battery_ai_optimisation_blocks_writes
    assert runtime.ai_optimisation_settings.reserve is None


@pytest.mark.parametrize(
    "incomplete_status",
    [
        {
            "storages": [
                {"id": 1, "battery_mode": "Self-Consumption"},
                {"id": 2, "battery_mode": "unknown"},
            ]
        },
        {
            "storages": [
                {"id": 1, "battery_mode": "Self-Consumption"},
                {"id": 2, "battery_mode": "AI Optimisation"},
            ]
        },
        {"storages": [{"id": 1, "battery_mode": False}]},
        {"storages": [{"id": 1, "battery_mode": "N/A"}]},
        {"storages": [{"id": 1, "battery_mode": "unrecognized-label"}]},
        {"storages": [{"battery_mode": "Self-Consumption"}]},
        {
            "included_count": 0,
            "storages": [{"id": 1, "battery_mode": "Self-Consumption"}],
        },
        {
            "included_count": 2,
            "storages": [{"id": 1, "battery_mode": "Self-Consumption"}],
        },
        {
            "included_count": 2,
            "excluded_count": 0,
            "storages": [
                {"id": 1, "battery_mode": "Self-Consumption"},
                {"id": 2, "battery_mode": "Self-Consumption", "excluded": True},
            ],
        },
        {
            "included_count": 1,
            "excluded_count": 1,
            "storages": [
                {"id": 1, "battery_mode": "Self-Consumption"},
                {"id": 1, "battery_mode": "Self-Consumption", "excluded": True},
            ],
        },
    ],
)
def test_incomplete_battery_status_keeps_live_ai(
    coordinator_factory, incomplete_status
):
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    runtime.parse_battery_profile_payload({"data": {"profile": "self-consumption"}})
    runtime.parse_battery_status_payload(
        {"storages": [{"id": 1, "battery_mode": "AI Optimisation"}]}
    )
    runtime.parse_battery_status_payload(incomplete_status)
    assert coord.battery_live_profile is None
    assert SystemProfileSelect(coord).current_option == "AI Optimisation"
    assert coord.battery_ai_optimisation_blocks_writes
    assert runtime.profile_mismatch.live is None


@pytest.mark.parametrize("source", ["live", "settings"])
@pytest.mark.asyncio
async def test_incomplete_status_feedback_cannot_override_ai(
    coordinator_factory, source
):
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    if source == "live":
        runtime.parse_battery_profile_payload({"data": {"profile": "self-consumption"}})
        runtime.parse_battery_status_payload(
            {"storages": [{"id": 1, "battery_mode": "AI Optimisation"}]}
        )
    else:
        runtime.apply_battery_settings_readback(ai_settings_payload())
    coord.control_updates.begin(
        "system_profile",
        None,
        {"profile_key": "self-consumption"},
        {"profile_key": "ai_optimisation"},
        group="battery_profile",
    )
    coord.client.battery_status = AsyncMock(
        return_value={"storages": [{"id": 1, "battery_mode": "unknown"}]}
    )

    await runtime.async_refresh_battery_status(force=True)
    assert coord.control_updates.values[("system_profile", None)]["profile_key"] is None
    assert coord.battery_configuration_profile == "ai_optimisation"
    assert SystemProfileSelect(coord).current_option == "Self-Consumption"
    with pytest.raises(ServiceValidationError):
        await ChargeFromGridSwitch(coord).async_turn_on()


@pytest.mark.parametrize("source", ["settings", "profile", "stale_settings"])
@pytest.mark.asyncio
async def test_rejected_profile_feedback_cannot_override_ai(
    coordinator_factory, source
):
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    settings = ai_settings_payload()
    runtime.apply_battery_settings_readback(settings)
    runtime.ev_preferences.observe(settings)
    if source == "stale_settings":
        runtime.parse_battery_profile_payload(settings)
    coord.control_updates.begin(
        "system_profile",
        None,
        {"profile_key": "self-consumption"},
        {"profile_key": "ai_optimisation"},
        group="battery_profile",
    )
    rejected_profile = "self-consumption" if source == "stale_settings" else False
    response = {"data": {"profile": rejected_profile, "batteryBackupPercentage": 80}}
    if source != "profile":
        coord.client.battery_settings_details = AsyncMock(return_value=response)
        await runtime.async_refresh_battery_settings(force=True)
    else:
        coord.client.storm_guard_profile = AsyncMock(return_value=response)
        await runtime.async_refresh_storm_guard_profile(force=True)

    assert coord.battery_configuration_profile == "ai_optimisation"
    assert SystemProfileSelect(coord).current_option == "Self-Consumption"
    assert EVBatteryLimitNumber(coord).native_value == 20
    assert BatteryReserveNumber(coord).native_value == 20


def test_manual_confirmation_before_incomplete_status_can_release_ai(
    coordinator_factory,
):
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    runtime.parse_battery_status_payload(
        {"storages": [{"id": 1, "battery_mode": "AI Optimisation"}]}
    )
    malformed = {"data": {"profile": False}}
    runtime.parse_battery_profile_payload(malformed)
    runtime.apply_battery_settings_readback(malformed)
    runtime.parse_battery_status_payload({"storages": [{"id": 1}]})
    assert coord.battery_ai_optimisation_blocks_writes

    runtime.parse_battery_status_payload(
        {"storages": [{"id": 1, "battery_mode": "AI Optimisation"}]}
    )
    manual = {"data": {"profile": "self-consumption"}}
    runtime.parse_battery_profile_payload(manual)
    runtime.apply_battery_settings_readback(manual)
    assert coord.battery_ai_optimisation_blocks_writes
    runtime.parse_battery_status_payload({"storages": [{"id": 1}]})
    assert SystemProfileSelect(coord).current_option == "Self-Consumption"
    assert not coord.battery_ai_optimisation_blocks_writes


def test_manual_readbacks_keep_ai_values_while_tracked_profile_is_ai(
    coordinator_factory,
):
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    settings = ai_settings_payload()
    runtime.apply_battery_settings_readback(settings)
    runtime.ev_preferences.observe(settings)
    runtime.parse_battery_status_payload(
        {"storages": [{"id": 1, "battery_mode": "AI Optimisation"}]}
    )
    runtime.parse_battery_status_payload({"storages": [{"id": 1}]})
    coord.control_updates.begin(
        "system_profile",
        None,
        {"profile_key": "self-consumption"},
        {"profile_key": "ai_optimisation"},
        group="battery_profile",
    )

    manual = {"data": {"profile": "self-consumption"}}
    runtime.parse_battery_profile_payload(manual)
    runtime.apply_battery_settings_readback(manual)

    assert not runtime.ai_optimisation_settings.retained_live_profile
    assert coord.battery_configuration_profile == "ai_optimisation"
    assert SystemProfileSelect(coord).current_option == "Self-Consumption"
    assert EVBatteryLimitNumber(coord).native_value == 20
    assert ChargeFromGridSwitch(coord).is_on is True
    assert coord.battery_ai_optimisation_blocks_writes


def test_pending_ai_profile_cannot_replace_confirmed_settings(coordinator_factory):
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    confirmed = ai_settings_payload()
    runtime.apply_battery_settings_readback(confirmed)
    runtime.ev_preferences.observe(confirmed)
    runtime.set_battery_pending(profile="ai_optimisation", reserve=30, sub_type=None)

    unconfirmed = ai_settings_payload()
    unconfirmed["data"]["batteryBackupPercentage"] = 30
    unconfirmed["data"]["cfgControl"]["enabled"] = False
    runtime.apply_battery_settings_readback(unconfirmed)

    assert coord.battery_profile_pending
    assert EVBatteryLimitNumber(coord).native_value == 20
    assert ChargeFromGridSwitch(coord).is_on is True


def test_ai_profile_reserve_is_independent_of_manual_bounds(coordinator_factory):
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    settings = ai_settings_payload()
    settings["data"]["batteryBackupPercentageMin"] = 20
    runtime.apply_battery_settings_readback(settings)
    runtime.ev_preferences.observe(settings)

    runtime.parse_battery_profile_payload(
        {"data": {"profile": "ai_optimisation", "batteryBackupPercentage": 5}}
    )

    number = EVBatteryLimitNumber(coord)
    assert number.native_value == 5
    assert number.extra_state_attributes["read_only"] is True


def test_spaced_live_self_consumption_label_can_release_ai(coordinator_factory):
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    manual = {"data": {"profile": "self-consumption"}}
    runtime.parse_battery_profile_payload(manual)
    runtime.apply_battery_settings_readback(manual)
    runtime.parse_battery_status_payload(
        {"storages": [{"id": 1, "battery_mode": "AI Optimisation"}]}
    )
    assert coord.battery_ai_optimisation_blocks_writes

    runtime.parse_battery_status_payload(
        {"storages": [{"id": 1, "battery_mode": "Self - Consumption"}]}
    )
    assert SystemProfileSelect(coord).current_option == "Self-Consumption"
    assert not coord.battery_ai_optimisation_blocks_writes


@pytest.mark.parametrize("manual_first", ["profile", "settings"])
@pytest.mark.asyncio
async def test_corroborated_regional_settings_can_clear_the_ai_write_lock(
    coordinator_factory,
    manual_first,
):
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    regional = payload(False, 95, 10)
    regional["data"]["profile"] = "regional_special"
    coord.client.battery_settings_details = AsyncMock(
        side_effect=[ai_settings_payload(), regional]
    )
    assert await runtime.async_refresh_battery_settings(force=True)
    runtime.parse_battery_status_payload(
        {"storages": [{"id": 1, "battery_mode": "AI Optimisation"}]}
    )
    runtime.parse_battery_status_payload({"storages": [{"id": 1}]})
    regional_profile = {"data": {"profile": "regional_special"}}
    if manual_first == "profile":
        runtime.parse_battery_profile_payload(regional_profile)
        assert coord.battery_ai_optimisation_blocks_writes
        assert await runtime.async_refresh_battery_settings(force=True)
    else:
        assert await runtime.async_refresh_battery_settings(force=True)
        assert coord.battery_ai_optimisation_blocks_writes
        runtime.parse_battery_profile_payload(regional_profile)
    runtime.assert_ai_managed_settings_writable()
    assert SystemProfileSelect(coord).current_option == "Regional Special"
    assert EVBatteryLimitNumber(coord).native_value == 95


@pytest.mark.parametrize("stale_source", ["settings", "profile"])
def test_manual_profile_confirmation_requires_both_sources_to_be_fresh(
    coordinator_factory, monkeypatch, stale_source
):
    from custom_components.enphase_ev import battery_runtime

    coord = coordinator_factory()
    runtime = coord.battery_runtime
    clock = [1000.0]
    monkeypatch.setattr(
        battery_runtime, "time", SimpleNamespace(monotonic=lambda: clock[0])
    )
    runtime.parse_battery_status_payload(
        {"storages": [{"id": 1, "battery_mode": "AI Optimisation"}]}
    )
    runtime.parse_battery_status_payload({"storages": [{"id": 1}]})
    manual = {"data": {"profile": "self-consumption"}}
    observers = {
        "settings": runtime.apply_battery_settings_readback,
        "profile": runtime.parse_battery_profile_payload,
    }
    fresh_source = "profile" if stale_source == "settings" else "settings"
    clock[0] += 1
    observers[stale_source](manual)
    clock[0] += 1000
    observers[fresh_source](manual)
    assert coord.battery_ai_optimisation_blocks_writes
    clock[0] += 1
    observers[stale_source](manual)
    runtime.assert_ai_managed_settings_writable()


@pytest.mark.parametrize("opted_marker", [False, None])
@pytest.mark.asyncio
async def test_ai_forced_schedule_is_read_only_when_explicitly_supported(
    coordinator_factory, opted_marker
):
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    settings = ai_settings_payload()
    cfg = settings["data"]["cfgControl"]
    cfg["forceScheduleSupported"] = True
    if opted_marker is not None:
        cfg["forceScheduleOpted"] = opted_marker
    settings["data"]["chargeFromGridScheduleEnabled"] = True
    coord.client.battery_settings_details = AsyncMock(return_value=settings)
    assert await runtime.async_refresh_battery_settings(force=True)

    switch = ChargeFromGridScheduleSwitch(coord)
    assert switch.available
    assert switch.is_on is (opted_marker is None)
    assert switch.extra_state_attributes["read_only"] is True
    assert switch.extra_state_attributes["schedule_enabled"] is switch.is_on
    assert coord.collect_site_metrics()["charge_from_grid_schedule_switch_available"]
    assert "charge_from_grid_schedule" in _retained_site_switch_keys(coord)


@pytest.mark.asyncio
async def test_ai_readbacks_publish_with_unchanged_charger_data(coordinator_factory):
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    settings = ai_settings_payload()
    del settings["data"]["devices"]
    settings["data"]["isUseBatteryForEVSESupported"] = True
    coord.client.battery_settings_details = AsyncMock(return_value=settings)
    coord.battery_state._battery_live_profile = "ai_optimisation"
    runtime.parse_battery_profile_payload(
        {"data": {"profile": "self-consumption", "batteryBackupPercentage": 35}}
    )
    assert await runtime.async_refresh_battery_settings(force=True)
    number = EVBatteryLimitNumber(coord)
    assert number.available
    charger_data = dict(coord.data)
    coord.async_set_updated_data(charger_data)
    before = coord.integration_snapshot
    assert before.ev_battery_preference.supported is True

    async def refresh(_context):
        assert await runtime.async_refresh_battery_settings(force=True)
        return charger_data

    coord._async_update_data_impl = AsyncMock(side_effect=refresh)
    published = []
    remove = coord.async_add_listener(
        lambda: published.append(coord.integration_snapshot)
    )
    try:
        settings["data"]["isUseBatteryForEVSESupported"] = False
        await coord.async_refresh()
        assert len(published) == 1
        after = published[0]
        assert after.chargers == before.chargers
        assert after.features == before.features
        assert after.ev_battery_preference.supported is False
        assert before.ev_battery_preference.supported is True
        assert not number.available

        settings["data"]["batteryBackupPercentage"] = 30
        await coord.async_refresh()
        assert len(published) == 2
        assert published[1].chargers == after.chargers
        assert published[1].features == after.features
        assert after.ai_optimisation_settings.reserve == 20
        assert published[1].ai_optimisation_settings.reserve == 30

        await coord.async_refresh()
        assert len(published) == 2
    finally:
        remove()


@pytest.mark.asyncio
async def test_ai_ev_limit_discovered_for_read_only_account(
    hass, config_entry, coordinator_factory
):
    from custom_components.enphase_ev import number
    from custom_components.enphase_ev.runtime_data import EnphaseRuntimeData

    coord = coordinator_factory()
    coord.battery_state._battery_user_is_owner = False
    coord.battery_state._battery_user_is_installer = False
    coord.client.battery_settings_details = AsyncMock(
        return_value=ai_settings_payload()
    )
    assert await coord.battery_runtime.async_refresh_battery_settings(force=True)
    config_entry.runtime_data = EnphaseRuntimeData(coordinator=coord)

    added = []
    await number.async_setup_entry(
        hass, config_entry, lambda entities, **kwargs: added.extend(entities)
    )
    entity = next(
        entity for entity in added if isinstance(entity, EVBatteryLimitNumber)
    )
    assert entity.available
    assert entity.native_value == 20
    assert not any(isinstance(entity, BatteryReserveNumber) for entity in added)


@pytest.mark.parametrize("startup_profile", ["unknown", "ai", "disagreement"])
@pytest.mark.asyncio
async def test_ai_reload_retains_registered_grid_switches_without_state(
    hass, config_entry, coordinator_factory, startup_profile
):
    from homeassistant.helpers import entity_registry as er

    from custom_components.enphase_ev import switch
    from custom_components.enphase_ev.runtime_data import EnphaseRuntimeData

    coord = coordinator_factory()
    coord._devices_inventory_ready = True
    settings = ai_settings_payload()
    del settings["data"]["dtgControl"]
    settings["data"]["cfgControl"]["forceScheduleSupported"] = False
    if startup_profile == "disagreement":
        coord.battery_runtime.parse_battery_profile_payload(
            {"data": {"profile": "self-consumption"}}
        )
    if startup_profile != "unknown":
        coord.battery_runtime.apply_battery_settings_readback(settings)
    if startup_profile == "disagreement":
        assert coord.battery_displayed_profile == "self-consumption"
    config_entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    registry = er.async_get(hass)
    registered = [
        registry.async_get_or_create(
            "switch",
            "enphase_ev",
            f"enphase_ev_site_{coord.site_id}_{key}",
            config_entry=config_entry,
            suggested_object_id=key,
        )
        for key in ("discharge_to_grid_schedule", "charge_from_grid_schedule")
    ]
    for old in registered:
        registry.async_update_entity(old.entity_id, name="My existing schedule switch")

    added = []
    await switch.async_setup_entry(
        hass, config_entry, lambda entities, **kwargs: added.extend(entities)
    )
    if startup_profile == "unknown":
        assert all(registry.async_get(old.entity_id) for old in registered)
        coord.battery_runtime.apply_battery_settings_readback(settings)
        coord.publish_runtime_state_update("test_battery_settings")
    for old in registered:
        assert registry.async_get(old.entity_id).name == "My existing schedule switch"
        entity = next(entity for entity in added if entity.unique_id == old.unique_id)
        assert not entity.available


@pytest.mark.asyncio
async def test_ai_profile_locks_legacy_ev_switch_before_capability_discovery(
    coordinator_factory,
):
    coord = coordinator_factory()
    coord.battery_state._battery_live_profile = "ai_optimisation"
    coord.data[RANDOM_SERIAL].update(
        green_battery_supported=True, green_battery_enabled=False
    )
    coord.client.set_green_battery_setting = AsyncMock()
    switch = GreenBatterySwitch(coord, RANDOM_SERIAL)

    assert not switch.available
    assert switch.extra_state_attributes["read_only"] is True
    with pytest.raises(ServiceValidationError):
        await switch.async_turn_on()
    coord.client.set_green_battery_setting.assert_not_awaited()
    coord.battery_runtime.ev_preferences.observe(ai_settings_payload())
    assert switch.available
    assert switch.is_on


@pytest.mark.asyncio
async def test_legacy_ev_switch_without_site_preference_runtime(
    coordinator_factory, monkeypatch
):
    coord = coordinator_factory()
    monkeypatch.setattr(
        "custom_components.enphase_ev.evse_runtime.preferences_for", lambda _: None
    )
    coord.async_request_refresh = AsyncMock()
    coord.client.set_green_battery_setting = AsyncMock()
    await GreenBatterySwitch(coord, RANDOM_SERIAL).async_turn_on()
    coord.client.set_green_battery_setting.assert_awaited_once_with(
        RANDOM_SERIAL, enabled=True
    )


@pytest.mark.asyncio
async def test_stale_ev_settings_cannot_change_grid_state(coordinator_factory):
    coord = coordinator_factory()
    coord.battery_state._battery_user_is_owner = True
    runtime = coord.battery_runtime
    prefs = runtime.ev_preferences
    prefs.observe(payload(True, 94))

    async def read_settings():
        runtime.set_battery_pending(
            profile="self-consumption", reserve=37, sub_type=None
        )
        return ai_settings_payload()

    coord.client.battery_settings_details = AsyncMock(side_effect=read_settings)
    coord.client.set_ev_battery_preference = AsyncMock()
    with pytest.raises(ServiceValidationError):
        await EVBatteryLimitNumber(coord).async_set_native_value(25)
    assert prefs.value.limit == 94
    assert not coord.battery_ai_optimisation_active
    assert coord.battery_cfg_control is None
    coord.client.set_ev_battery_preference.assert_not_awaited()


@pytest.mark.parametrize("transition_source", ["profile_write", "settings"])
@pytest.mark.asyncio
async def test_profile_transition_can_invalidate_ev_confirmation(
    coordinator_factory, transition_source
):
    coord = coordinator_factory()
    coord.battery_state._battery_user_is_owner = True
    runtime = coord.battery_runtime

    async def read_settings():
        if coord.client.battery_settings_details.await_count == 1:
            return payload(True, 94)
        if transition_source == "profile_write":
            runtime.set_battery_pending(
                profile="ai_optimisation", reserve=37, sub_type=None
            )
            return payload(True, 25)
        settings = ai_settings_payload()
        settings["data"]["devices"]["iqEvse"].update(
            useBatteryForEVSE=True, batteryLimit=25
        )
        return settings

    coord.client.battery_settings_details = AsyncMock(side_effect=read_settings)
    coord.client.set_ev_battery_preference = AsyncMock(
        return_value={
            "type": "iqevse-battery-preference",
            "data": {"message": "success"},
        }
    )
    with pytest.raises(HomeAssistantError, match="not confirmed"):
        await EVBatteryLimitNumber(coord).async_set_native_value(25)
    coord.client.set_ev_battery_preference.assert_awaited_once_with(
        enabled=True, limit=25
    )
    assert runtime.ev_preferences.value is None
    if transition_source == "settings":
        assert EVBatteryLimitNumber(coord).native_value == 20


@pytest.mark.parametrize("route", ["grid_charge", "grid_enable", "grid_discharge"])
@pytest.mark.asyncio
async def test_grid_switch_rechecks_profile_after_preflight(coordinator_factory, route):
    coord = coordinator_factory()
    coord.battery_state._battery_user_is_owner = True
    settings = ai_settings_payload()
    settings["data"]["profile"] = "self-consumption"
    for family in ("cfgControl", "dtgControl", "rbdControl"):
        settings["data"][family].update(locked=False, scheduleSupported=True)
    runtime = coord.battery_runtime
    runtime.parse_battery_settings_payload(settings)
    coord.client.set_battery_settings = AsyncMock()
    coord.client.accept_battery_settings_disclaimer = AsyncMock()

    async def preflight(*_args):
        coord.battery_state._battery_live_profile = "ai_optimisation"

    if route == "grid_charge":
        coord.client.validate_battery_schedule = AsyncMock(side_effect=preflight)
        switch = ChargeFromGridSwitch(coord)
    elif route == "grid_enable":
        runtime.async_assert_battery_settings_write_allowed = AsyncMock(
            side_effect=preflight
        )
        switch = ChargeFromGridSwitch(coord)
    else:
        runtime.async_assert_battery_settings_write_allowed = AsyncMock(
            side_effect=preflight
        )
        switch = DischargeToGridScheduleSwitch(coord)

    with pytest.raises(
        ServiceValidationError, match="settings updates are unavailable"
    ):
        await (
            switch.async_turn_on()
            if route == "grid_enable"
            else switch.async_turn_off()
        )
    coord.client.accept_battery_settings_disclaimer.assert_not_awaited()
    coord.client.set_battery_settings.assert_not_awaited()


@pytest.mark.parametrize(
    "action", ["create", "update", "delete", "delete_batch", "commit_cfg", "commit_dtg"]
)
@pytest.mark.asyncio
async def test_schedule_actions_cannot_mutate_ai_managed_battery_settings(
    coordinator_factory, action
):
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    runtime.apply_battery_settings_readback(ai_settings_payload())
    coord.client.create_battery_schedule = AsyncMock()
    coord.client.update_battery_schedule = AsyncMock()
    coord.client.delete_battery_schedule = AsyncMock()
    coord.client.set_battery_settings = AsyncMock()
    coord.client.set_battery_settings_compat = AsyncMock()
    coord.client.validate_battery_schedule = AsyncMock(return_value={"valid": True})
    schedule = {
        "schedule_type": "RBD",
        "start_time": "09:00",
        "end_time": "10:00",
        "limit": 5,
        "days": [1],
        "timezone": "Australia/Melbourne",
        "is_enabled": True,
    }

    with pytest.raises(
        ServiceValidationError, match="settings updates are unavailable"
    ):
        if action == "create":
            await runtime.async_create_battery_schedule(**schedule)
        elif action == "update":
            await runtime.async_update_battery_schedule("example", **schedule)
        elif action == "delete":
            await runtime.async_delete_battery_schedule("example", schedule_type="dtg")
        elif action == "delete_batch":
            await runtime.async_delete_battery_schedule_batch(
                [("example", "dtg")], {"dtg": None}
            )
        elif action == "commit_cfg":
            await runtime.async_commit_cfg_schedule_write(schedule_enabled=True)
        else:
            await runtime.async_apply_schedule_family_settings("dtg", enabled=False)
    coord.client.create_battery_schedule.assert_not_awaited()
    coord.client.update_battery_schedule.assert_not_awaited()
    coord.client.delete_battery_schedule.assert_not_awaited()
    coord.client.set_battery_settings.assert_not_awaited()
    coord.client.set_battery_settings_compat.assert_not_awaited()


@pytest.fixture
def preferences():
    coord = SimpleNamespace(
        client=SimpleNamespace(
            battery_settings_details=AsyncMock(), set_ev_battery_preference=AsyncMock()
        ),
        battery_write_access_confirmed=True,
        battery_system_task=False,
        publish_runtime_state_update=Mock(),
    )
    runtime = SimpleNamespace(
        coordinator=coord,
        ai_optimisation_active=False,
        ai_optimisation_blocks_writes=False,
        assert_ai_managed_settings_writable=Mock(),
        profile_read_generation=0,
        battery_settings_data=BatteryRuntime.battery_settings_data,
        normalize_battery_profile_key=BatteryRuntime.normalize_battery_profile_key,
        async_ensure_battery_write_access_confirmed=AsyncMock(),
        _apply_battery_permission_payload=Mock(),
        storm_guard_stuck_profile=SimpleNamespace(note_settings=Mock()),
    )
    prefs = EVBatteryPreferences(runtime)
    coord.battery_runtime = runtime
    runtime.ev_preferences = prefs
    state = payload()

    async def read():
        return state

    async def write(*, enabled, limit):
        nonlocal state
        state = payload(enabled, limit)
        return {"type": "iqevse-battery-preference", "data": {"message": "success"}}

    coord.client.battery_settings_details.side_effect = read
    coord.client.set_ev_battery_preference.side_effect = write
    prefs.observe(state)
    return prefs


@pytest.mark.parametrize(
    "enabled,limit,minimum",
    [(False, 0, 20), (False, 95, 10), (True, 91, 20), (True, 100, 10)],
)
@pytest.mark.parametrize("flat", [False, True])
def test_parse_valid(preferences, enabled, limit, minimum, flat):
    settings = payload(enabled, limit, minimum)
    preferences.observe(settings["data"] if flat else settings)
    assert preferences.value == EVBatteryPreference(enabled, limit, minimum)


@pytest.mark.parametrize(
    "bad",
    [
        None,
        {},
        {"data": []},
        {"data": {"devices": []}},
        {"data": {"devices": {"iqEvse": {}}}},
        payload(True, 0, 20),
        payload(False, 9, 10),
        payload(True, 101),
        payload(True, 90, -1),
        payload(True, 90, 101),
        payload("true"),
        payload(True, True),
        payload(True, 90.5),
        payload(True, 90, None),
    ],
)
def test_parse_missing_invalid(preferences, bad):
    preferences.observe(bad)
    assert preferences.value is None


@pytest.mark.asyncio
async def test_all_actions_preserve_companion(preferences):
    prefs = preferences
    await prefs.async_update(enabled=True)
    await prefs.async_update(limit=95)
    await prefs.async_update(enabled=False)
    await prefs.async_update(limit=91)
    assert (
        prefs.runtime.coordinator.client.set_ev_battery_preference.await_args_list
        == [
            call(enabled=True, limit=90),
            call(enabled=True, limit=95),
            call(enabled=False, limit=95),
            call(enabled=False, limit=91),
        ]
    )
    assert prefs.value == EVBatteryPreference(False, 91, 10)


@pytest.mark.asyncio
async def test_concurrent_actions_read_companion_after_lock(preferences):
    await asyncio.gather(
        preferences.async_update(limit=95), preferences.async_update(enabled=True)
    )
    assert preferences.value == EVBatteryPreference(True, 95, 10)
    assert (
        preferences.runtime.coordinator.client.set_ev_battery_preference.await_args_list
        == [
            call(enabled=False, limit=95),
            call(enabled=True, limit=95),
        ]
    )


@pytest.mark.parametrize("minimum", [10, 20])
@pytest.mark.asyncio
async def test_disabled_zero_enable_uses_dynamic_minimum(preferences, minimum):
    client = preferences.runtime.coordinator.client
    client.battery_settings_details.side_effect = [
        payload(False, 0, minimum),
        payload(True, minimum, minimum),
    ]
    await preferences.async_update(enabled=True)
    client.set_ev_battery_preference.assert_awaited_once_with(
        enabled=True, limit=minimum
    )
    assert preferences.value.minimum == minimum


@pytest.mark.parametrize("limit", [9, 101, 90.5, True, float("nan"), float("inf")])
@pytest.mark.asyncio
async def test_invalid_percentage_never_writes(preferences, limit):
    with pytest.raises(ServiceValidationError):
        await preferences.async_update(limit=limit)
    preferences.runtime.coordinator.client.set_ev_battery_preference.assert_not_awaited()


@pytest.mark.parametrize("state", [None, {}, payload(True, 0), payload(True, 95, None)])
@pytest.mark.asyncio
async def test_missing_fields_never_fall_back_or_write(preferences, state):
    preferences.runtime.coordinator.client.battery_settings_details.side_effect = [
        state
    ]
    with pytest.raises(ServiceValidationError):
        await preferences.async_update(enabled=True)
    assert preferences.seen
    assert not preferences.available
    preferences.runtime.coordinator.client.set_ev_battery_preference.assert_not_awaited()


@pytest.mark.parametrize("kind", ["unsupported", "permission", "busy"])
@pytest.mark.asyncio
async def test_capability_permission_guards(preferences, kind):
    if kind == "unsupported":
        preferences.observe_site_capabilities({"isUseBatteryForEVSESupported": False})
    elif kind == "permission":
        preferences.runtime.coordinator.battery_write_access_confirmed = False
    else:
        preferences.runtime.coordinator.battery_system_task = True
    with pytest.raises(ServiceValidationError):
        await preferences.async_update(enabled=True)
    preferences.runtime.coordinator.client.set_ev_battery_preference.assert_not_awaited()


@pytest.mark.parametrize(
    "failure", ["STORM_GUARD_ACTIVE", "permission denied", "timeout"]
)
@pytest.mark.asyncio
async def test_write_failure_not_optimistic(preferences, failure):
    preferences.runtime.coordinator.client.set_ev_battery_preference.side_effect = (
        HomeAssistantError(failure)
    )
    with pytest.raises(HomeAssistantError, match=failure):
        await preferences.async_update(enabled=True)
    assert preferences.value is None
    assert preferences.seen


@pytest.mark.parametrize(
    ("status", "error"), [(400, ServiceValidationError), (503, ClientResponseError)]
)
@pytest.mark.asyncio
async def test_ev_preference_write_http_failure(preferences, status, error):
    preferences.runtime.coordinator.client.set_ev_battery_preference.side_effect = (
        ClientResponseError(Mock(real_url="battery preference"), (), status=status)
    )
    with pytest.raises(error) as exc:
        await preferences.async_update(enabled=True)
    if status == 400:
        assert exc.value.translation_key == "ev_battery_update_unconfirmed"
    assert preferences.value is None


@pytest.mark.asyncio
async def test_success_readback_mismatch(preferences):
    preferences.runtime.coordinator.client.battery_settings_details.side_effect = [
        payload(),
        payload(),
    ]
    with pytest.raises(HomeAssistantError, match="not confirmed"):
        await preferences.async_update(enabled=True)
    assert preferences.value is None


@pytest.mark.parametrize(
    "response",
    [
        {},
        {"type": "iqevse-battery-preference", "data": {"message": "failure"}},
        {"type": "iqevse-battery-preference", "data": None},
    ],
)
@pytest.mark.asyncio
async def test_invalid_success_response(preferences, response):
    client = preferences.runtime.coordinator.client
    client.set_ev_battery_preference.side_effect = None
    client.set_ev_battery_preference.return_value = response
    with pytest.raises(HomeAssistantError, match="acknowledge"):
        await preferences.async_update(enabled=True)


@pytest.mark.asyncio
async def test_readback_failure(preferences):
    preferences.runtime.coordinator.client.battery_settings_details.side_effect = [
        payload(),
        TimeoutError(),
    ]
    with pytest.raises(TimeoutError):
        await preferences.async_update(enabled=True)
    assert not preferences.available


def test_capability_and_accessor(preferences):
    preferences.observe_site_capabilities({"isUseBatteryForEVSESupported": True})
    assert preferences.available
    preferences.observe_site_capabilities({})
    assert preferences.available
    assert preferences_for(preferences.runtime.coordinator) is preferences
    assert preferences_for(object()) is None
    preferences.observe(None)
    assert preferences.seen
    assert not preferences.available


@pytest.mark.asyncio
async def test_api_shape():
    client = SimpleNamespace(_site="site", _battery_config_request=AsyncMock())
    await battery_surface.set_ev_battery_preference(client, enabled=False, limit=95)
    client._battery_config_request.assert_awaited_once_with(
        "PUT",
        "https://enlighten.enphaseenergy.com/service/batteryConfig/api/v1/device/battery/preference/site",
        json_body={"useBatteryForEVSE": False, "batteryLimit": 95},
        endpoint_family="ev_battery_preference",
        bootstrap_xsrf=True,
    )


@pytest.mark.asyncio
async def test_entities_preserve_switch_identity_and_site_number(coordinator_factory):
    coord = coordinator_factory()
    coord.battery_runtime.async_ensure_battery_write_access_confirmed = AsyncMock()
    prefs = coord.battery_runtime.ev_preferences
    prefs.observe(payload(True, 95, 20))
    prefs.async_update = AsyncMock()
    coord.battery_state._battery_user_is_owner = True
    switch = GreenBatterySwitch(coord, RANDOM_SERIAL)
    number = EVBatteryLimitNumber(coord)
    assert switch.unique_id == f"enphase_ev_{RANDOM_SERIAL}_green_battery"
    assert number.unique_id == f"enphase_ev_site_{coord.site_id}_ev_battery_limit"
    assert switch.is_on is True
    assert number.native_value == 95
    assert number.native_min_value == 20
    assert number.native_max_value == 100
    assert number.native_step == 1
    await switch.async_turn_off()
    prefs.async_update.assert_awaited_with(enabled=False)
    await number.async_set_native_value(91)
    prefs.async_update.assert_awaited_with(limit=91)
    prefs.observe(payload(False, 0, 20))
    assert number.native_value is None
    prefs.observe({})
    assert not switch.available
    assert not number.available
    assert number.native_value is None
    assert number.native_min_value == 0


@pytest.mark.asyncio
async def test_discovery_retains_registry_customizations(
    hass, config_entry, coordinator_factory, monkeypatch
):
    from homeassistant.helpers import entity_registry as er
    from custom_components.enphase_ev import number, switch
    from custom_components.enphase_ev.runtime_data import EnphaseRuntimeData

    coord = coordinator_factory()
    coord.battery_state._battery_user_is_owner = True
    coord.battery_runtime.ev_preferences.observe(payload())
    coord.data[RANDOM_SERIAL]["green_battery_supported"] = False
    coord._devices_inventory_ready = True
    monkeypatch.setattr(number, "_type_available", lambda *args: True)
    monkeypatch.setattr(switch, "_site_has_battery", lambda *args: True)
    config_entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    registry = er.async_get(hass)
    old = registry.async_get_or_create(
        "switch",
        "enphase_ev",
        f"enphase_ev_{RANDOM_SERIAL}_green_battery",
        config_entry=config_entry,
    )
    registry.async_update_entity(old.entity_id, name="My existing automation switch")
    added_switches, added_numbers = [], []
    await switch.async_setup_entry(
        hass, config_entry, lambda entities, **kwargs: added_switches.extend(entities)
    )
    await number.async_setup_entry(
        hass, config_entry, lambda entities, **kwargs: added_numbers.extend(entities)
    )
    assert len([e for e in added_switches if isinstance(e, GreenBatterySwitch)]) == 1
    assert len([e for e in added_numbers if isinstance(e, EVBatteryLimitNumber)]) == 1
    coord.battery_runtime.ev_preferences.observe({})
    coord.publish_runtime_state_update("test")
    assert registry.async_get(old.entity_id).name == "My existing automation switch"
    assert len([e for e in added_switches if isinstance(e, GreenBatterySwitch)]) == 1
    assert len([e for e in added_numbers if isinstance(e, EVBatteryLimitNumber)]) == 1


@pytest.mark.asyncio
async def test_client_facade():
    from custom_components.enphase_ev.api import EnphaseEVClient

    client = SimpleNamespace(_site="site", _battery_config_request=AsyncMock())
    await EnphaseEVClient.set_ev_battery_preference(client, enabled=True, limit=91)
    assert client._battery_config_request.await_args.kwargs["json_body"] == {
        "useBatteryForEVSE": True,
        "batteryLimit": 91,
    }


@pytest.mark.asyncio
async def test_poll_discovers_and_invalidates_preferences(coordinator_factory):
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    coord.client.battery_settings_details = AsyncMock(return_value=payload())
    assert await runtime.async_refresh_battery_settings(force=True)
    assert runtime.ev_preferences.value == EVBatteryPreference(False, 90, 10)
    coord.client.battery_settings_details.side_effect = TimeoutError()
    assert not await runtime.async_refresh_battery_settings(force=True)
    assert runtime.ev_preferences.value is None
    assert runtime.ev_preferences.seen


@pytest.mark.asyncio
async def test_inflight_poll_cannot_overwrite_newer_preference(coordinator_factory):
    coord = coordinator_factory()
    runtime = coord.battery_runtime

    async def stale_read():
        runtime.ev_preferences.generation += 2
        runtime.ev_preferences.observe(payload(True, 95))
        return payload(False, 90)

    coord.client.battery_settings_details = AsyncMock(side_effect=stale_read)
    await runtime.async_refresh_battery_settings(force=True)
    assert runtime.ev_preferences.value == EVBatteryPreference(True, 95, 10)


@pytest.mark.asyncio
async def test_cancelled_write_is_unavailable(preferences):
    preferences.runtime.coordinator.client.set_ev_battery_preference.side_effect = (
        asyncio.CancelledError()
    )
    with pytest.raises(asyncio.CancelledError):
        await preferences.async_update(enabled=True)
    assert preferences.value is None
    assert preferences.generation % 2 == 0


def test_preference_path_redaction():
    from custom_components.enphase_ev.log_redaction import redact_text
    from .random_ids import RANDOM_SITE_ID

    url = f"/service/batteryConfig/api/v1/device/battery/preference/{RANDOM_SITE_ID}"
    assert str(RANDOM_SITE_ID) not in redact_text(url)


@pytest.mark.asyncio
async def test_number_without_runtime_is_unavailable(coordinator_factory, monkeypatch):
    from custom_components.enphase_ev import number

    coord = coordinator_factory()
    entity = EVBatteryLimitNumber(coord)
    monkeypatch.setattr(number, "preferences_for", lambda coord: None)
    assert not entity.available
    assert entity.native_value is None
    assert not entity.extra_state_attributes
    assert entity.native_min_value == 0
    assert entity.device_info is not None
    with pytest.raises(ServiceValidationError):
        await entity.async_set_native_value(90)


@pytest.mark.asyncio
async def test_number_registry_survives_cold_optional_warmup(
    hass, config_entry, coordinator_factory, monkeypatch
):
    from homeassistant.helpers import entity_registry as er
    from custom_components.enphase_ev import number
    from custom_components.enphase_ev.runtime_data import EnphaseRuntimeData

    coord = coordinator_factory()
    monkeypatch.setattr(number, "_type_available", lambda *args: True)
    monkeypatch.setattr(number, "_type_device_info", lambda *args: None)
    config_entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    registry = er.async_get(hass)
    old = registry.async_get_or_create(
        "number",
        "enphase_ev",
        f"enphase_ev_site_{coord.site_id}_ev_battery_limit",
        config_entry=config_entry,
    )
    registry.async_update_entity(old.entity_id, name="Existing EV threshold")
    added = []
    await number.async_setup_entry(
        hass, config_entry, lambda entities, **kwargs: added.extend(entities)
    )
    entity = next(e for e in added if isinstance(e, EVBatteryLimitNumber))
    assert not entity.available
    assert device_info_fields(entity.device_info)["identifiers"] == {
        ("enphase_ev", f"type:{coord.site_id}:encharge")
    }
    assert registry.async_get(old.entity_id).name == "Existing EV threshold"


@pytest.mark.asyncio
async def test_enable_and_disable_share_site_state_between_chargers(
    coordinator_factory,
):
    coord = coordinator_factory()
    coord.battery_state._battery_user_is_owner = True
    coord.data["second-charger"] = {"sn": "second-charger"}
    prefs = coord.battery_runtime.ev_preferences
    prefs.observe(payload(True, 95))
    first = GreenBatterySwitch(coord, RANDOM_SERIAL)
    second = GreenBatterySwitch(coord, "second-charger")
    assert first.available
    assert first.is_on and second.is_on
    prefs.observe(payload(False, 95))
    assert not first.is_on and not second.is_on
    assert EVBatteryLimitNumber(coord).available


@pytest.mark.parametrize(
    "guard",
    [{"systemTask": True}, {"userDetails": {"isOwner": False, "isInstaller": False}}],
)
@pytest.mark.asyncio
async def test_fresh_settings_guard_blocks_write(coordinator_factory, guard):
    coord = coordinator_factory()
    coord.battery_state._battery_user_is_owner = True
    coord.battery_state._battery_system_task = False
    fresh = payload()
    fresh["data"].update(guard)
    coord.client.battery_settings_details = AsyncMock(return_value=fresh)
    coord.client.set_ev_battery_preference = AsyncMock()
    with pytest.raises(ServiceValidationError):
        await coord.battery_runtime.ev_preferences.async_update(enabled=True)
    coord.client.set_ev_battery_preference.assert_not_awaited()


@pytest.mark.asyncio
async def test_permission_bootstrap_honors_capability_denial(coordinator_factory):
    coord = coordinator_factory()
    coord.battery_state._battery_user_is_owner = None
    coord.battery_state._battery_user_is_installer = None
    coord.client.battery_site_settings = AsyncMock(
        return_value={
            "data": {
                "userDetails": {"isOwner": True},
                "isUseBatteryForEVSESupported": False,
            }
        }
    )
    settings = payload()
    settings["data"]["isUseBatteryForEVSESupported"] = True
    coord.client.battery_settings_details = AsyncMock(return_value=settings)
    coord.client.set_ev_battery_preference = AsyncMock()
    with pytest.raises(ServiceValidationError):
        await coord.battery_runtime.ev_preferences.async_update(enabled=True)
    assert coord.battery_write_access_confirmed
    assert coord.battery_runtime.ev_preferences.supported is False
    coord.client.set_ev_battery_preference.assert_not_awaited()


@pytest.mark.asyncio
async def test_discovery_persists_only_ownership_and_blocks_legacy_after_restart(
    coordinator_factory,
):
    old = coordinator_factory()
    prefs = old.battery_runtime.ev_preferences
    store = old.discovery_snapshot._store
    store.async_save = AsyncMock()
    # Establish a saved snapshot before discovery, so the new flag must affect revisions.
    old.discovery_snapshot.schedule_save()
    await old.discovery_snapshot.async_save()
    prefs.observe(payload(True, 95))
    await old.discovery_snapshot.async_save()
    saved = store.async_save.await_args.args[0]
    assert saved["ev_battery_preferences_seen"] is True
    assert "batteryLimit" not in str(saved)
    old.discovery_snapshot.cancel_pending_save()

    restored = coordinator_factory()
    restored.discovery_snapshot._store.async_load = AsyncMock(return_value=saved)
    await restored.discovery_snapshot.async_restore_state()
    assert restored.battery_runtime.ev_preferences.seen
    assert restored.battery_runtime.ev_preferences.value is None
    restored.data[RANDOM_SERIAL].update(
        green_battery_supported=True, green_battery_enabled=True
    )
    restored.client.set_green_battery_setting = AsyncMock()
    restored.client.set_ev_battery_preference = AsyncMock()
    restored.client.battery_settings_details = AsyncMock(return_value={})
    restored.battery_state._battery_user_is_owner = True
    with pytest.raises(ServiceValidationError):
        await restored.evse_runtime.async_set_green_battery_setting(
            RANDOM_SERIAL, enabled=True
        )
    restored.client.set_green_battery_setting.assert_not_awaited()
    restored.client.set_ev_battery_preference.assert_not_awaited()
    assert not GreenBatterySwitch(restored, RANDOM_SERIAL).available


def test_reload_handoff_preserves_ownership_without_state(coordinator_factory):
    from custom_components.enphase_ev.reload_snapshot import ReloadSnapshot

    old = coordinator_factory()
    old.battery_runtime.ev_preferences.observe_site_capabilities(
        {"isUseBatteryForEVSESupported": True}
    )
    old.battery_runtime.ev_preferences.observe(payload(True, 95))
    snapshot = ReloadSnapshot.capture(old)
    restored = coordinator_factory()
    snapshot.apply(restored)
    assert restored.battery_runtime.ev_preferences.seen
    assert restored.battery_runtime.ev_preferences.value is None
    assert restored.battery_runtime.ev_preferences.supported is None
    old.discovery_snapshot.cancel_pending_save()


@pytest.mark.parametrize("outcome", ["success", "failure", "retired"])
async def test_shared_toggle_progress(coordinator_factory, outcome):
    from custom_components.enphase_ev.sensor_control_updates import (
        EnphaseChargerUpdateStatusSensor,
    )

    coord = coordinator_factory()
    coord.battery_state._battery_user_is_owner = True
    coord.battery_state._battery_system_task = False
    prefs = coord.battery_runtime.ev_preferences
    prefs.observe(payload(True))
    switch = GreenBatterySwitch(coord, RANDOM_SERIAL)
    other = GreenBatterySwitch(coord, "second")
    status = EnphaseChargerUpdateStatusSensor(coord, "second")
    coord.client.battery_settings_details = AsyncMock(
        side_effect=[payload(True), payload(False)]
    )

    async def write(*, enabled, limit):
        assert enabled is False and limit == 90
        assert not switch.is_on and not other.is_on
        assert prefs.displayed_enabled
        assert status.native_value == "pending"
        if outcome == "failure":
            raise TimeoutError
        if outcome == "retired":
            coord.mark_runtime_stopped()
        return {"type": "iqevse-battery-preference", "data": {"message": "success"}}

    coord.client.set_ev_battery_preference = AsyncMock(side_effect=write)
    if outcome == "failure":
        with pytest.raises(TimeoutError):
            await switch.async_turn_off()
        assert status.native_value == "failed"
        assert not switch.available
        prefs.observe(payload(True))
        assert switch.is_on
        prefs.observe(payload(False))
        assert not switch.is_on
        progress = status.extra_state_attributes["updates"]["ev_battery_preference"]
        assert progress["confirmed"] == {"enabled": False}
        assert progress["status"] == "failed"
    else:
        await switch.async_turn_off()
        assert status.native_value == "idle"
        if outcome == "success":
            assert not switch.is_on and not other.is_on
            assert not prefs.displayed_enabled
    coord.control_updates.cleanup()


@pytest.mark.parametrize(
    "entity_type",
    [
        GreenBatterySwitch,
        ChargeFromGridSwitch,
        ChargeFromGridScheduleSwitch,
        DischargeToGridScheduleSwitch,
        RestrictBatteryDischargeScheduleSwitch,
    ],
)
async def test_pending_ai_rejects_toggle_without_publishing_intent(
    coordinator_factory, entity_type
):
    coord = coordinator_factory()
    coord.battery_state._battery_user_is_owner = True
    coord.battery_runtime.ev_preferences.observe(payload())
    coord.battery_state._battery_pending_profile = "ai_optimisation"
    assert not coord.battery_ai_optimisation_active
    switch = (
        entity_type(coord, RANDOM_SERIAL)
        if entity_type is GreenBatterySwitch
        else entity_type(coord)
    )
    assert switch.extra_state_attributes["read_only"]
    original = switch.is_on
    published = []
    remove = coord.async_add_listener(lambda: published.append(switch.is_on))
    try:
        with pytest.raises(ServiceValidationError):
            await (switch.async_turn_off() if original else switch.async_turn_on())
        assert all(value == original for value in published)
        assert not coord.control_updates.attributes()
    finally:
        remove()
