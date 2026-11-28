"""Runtime integration for MQTT-confirmed battery reserve writes (#1025).

These assert how ``async_apply_battery_reserve_only`` consumes the
``set_battery_reserve_confirmed`` result into the pending lifecycle:

- ``status: 1`` clears Pending immediately (no readback required).
- a reported failure surfaces the recovery Repair now.
- ``timeout`` / ``stream_unavailable`` keep the existing readback poll path.
- non-MQTT sites keep the merged ``/batterySettings`` write unchanged.
- an MQTT-confirmed reserve survives a lagging read until the read agrees.
"""

from __future__ import annotations

import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.enphase_ev.api_client.common import BatteryReserveWriteResult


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
        return_value=BatteryReserveWriteResult(
            confirmed=True, status=1, applied_reserve=30, source="mqtt"
        )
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
    assert coord._battery_backup_percentage == 30  # noqa: SLF001
    assert coord._battery_pending_apply_unconfirmed is False  # noqa: SLF001
    assert coord._battery_mqtt_confirmed_reserve == 30  # noqa: SLF001


@pytest.mark.asyncio
async def test_reserve_mqtt_failure_surfaces_repair_and_keeps_pending(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    _prime_reserve_writer(coord)
    coord._battery_supports_mqtt = True  # noqa: SLF001
    coord.client.set_battery_reserve_confirmed = AsyncMock(
        return_value=BatteryReserveWriteResult(
            confirmed=False, status=0, applied_reserve=30, source="mqtt"
        )
    )

    await coord.battery_runtime.async_apply_battery_reserve_only(
        profile="self-consumption",
        reserve=30,
    )

    coord.client.set_battery_settings_compat.assert_not_awaited()
    assert coord._battery_pending_apply_unconfirmed is True  # noqa: SLF001
    assert coord._battery_pending_profile == "self-consumption"  # noqa: SLF001


@pytest.mark.parametrize("source", ["timeout", "stream_unavailable"])
@pytest.mark.asyncio
async def test_reserve_mqtt_unconfirmed_keeps_readback_poll(
    coordinator_factory, source
) -> None:
    coord = coordinator_factory()
    _prime_reserve_writer(coord)
    coord._battery_supports_mqtt = True  # noqa: SLF001
    coord.client.set_battery_reserve_confirmed = AsyncMock(
        return_value=BatteryReserveWriteResult(
            confirmed=False, status=None, applied_reserve=None, source=source
        )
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
    assert coord._battery_pending_apply_unconfirmed is False  # noqa: SLF001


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
    coord.client.set_battery_reserve_confirmed = AsyncMock(
        return_value=BatteryReserveWriteResult(
            confirmed=True, status=1, applied_reserve=25, source="mqtt"
        )
    )

    await coord.battery_runtime.async_set_battery_reserve(25)

    update = coord.control_updates.updates[("battery_reserve", None)]
    assert update.status == "confirmed"
    assert coord.control_updates.pending("battery_reserve") is False


@pytest.mark.asyncio
async def test_set_battery_reserve_mqtt_failure_fails_tracked_control(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    _prime_tracked_reserve_writer(coord)
    coord.client.set_battery_reserve_confirmed = AsyncMock(
        return_value=BatteryReserveWriteResult(
            confirmed=False, status=0, applied_reserve=25, source="mqtt"
        )
    )

    result = await coord.battery_runtime.async_set_battery_reserve(25)

    assert result is False
    update = coord.control_updates.updates[("battery_reserve", None)]
    assert update.status == "failed"


def test_store_read_reserve_stale_hold_preserves_confirmed(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord._battery_backup_percentage = 30  # noqa: SLF001
    coord._battery_mqtt_confirmed_reserve = 30  # noqa: SLF001

    coord.battery_runtime._store_read_reserve(20, "self-consumption")  # noqa: SLF001

    assert coord._battery_backup_percentage == 30  # noqa: SLF001
    assert coord._battery_mqtt_confirmed_reserve == 30  # noqa: SLF001


def test_store_read_reserve_matching_read_releases_hold(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord._battery_backup_percentage = 30  # noqa: SLF001
    coord._battery_mqtt_confirmed_reserve = 30  # noqa: SLF001

    coord.battery_runtime._store_read_reserve(30, "self-consumption")  # noqa: SLF001

    assert coord._battery_backup_percentage == 30  # noqa: SLF001
    assert coord._battery_mqtt_confirmed_reserve is None  # noqa: SLF001


def test_store_read_reserve_without_hold_applies_value(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord._battery_mqtt_confirmed_reserve = None  # noqa: SLF001

    coord.battery_runtime._store_read_reserve(15, "self-consumption")  # noqa: SLF001

    assert coord._battery_backup_percentage == 15  # noqa: SLF001
    assert coord._battery_mqtt_confirmed_reserve is None  # noqa: SLF001
