"""Exercise endpoint cooldowns across coordinator lifecycles."""

import time
from unittest.mock import AsyncMock

import aiohttp
import pytest

from custom_components.enphase_ev.api_client.errors import ActivationSessionExpired
from custom_components.enphase_ev.grid_profile_runtime import (
    ACTIVATION_GRID_PROFILE_FAMILY,
)
from custom_components.enphase_ev.inverter_telemetry_cooldown import (
    async_restore_inverter_telemetry_cooldown,
    async_save_inverter_telemetry_cooldown,
)

from .test_grid_profile_restart import _activation_error as _http_error


@pytest.mark.parametrize(
    "family",
    [
        "battery_settings",
        "grid_mode_status",
        "dry_contact_settings",
        "inverter_dashboard_inventory",
    ],
)
async def test_optional_endpoint_restart_preserves_and_advances_backoff(
    coordinator_factory, family
):
    original = coordinator_factory(serials=[])
    original.note_endpoint_family_failure(family, _http_error(500))
    health = original._endpoint_family_state(family)
    assert health.cooldown_active
    store = original.discovery_snapshot._store
    assert await original.async_cleanup_runtime_state()
    restored = coordinator_factory(serials=[])
    restored.discovery_snapshot._store = store
    await restored.discovery_snapshot.async_restore_state()
    assert (
        restored._endpoint_family_state(family).next_retry_utc == health.next_retry_utc
    )
    assert not restored.endpoint_family_should_run(family)
    restored._endpoint_manual_bypass_active = True
    assert restored.endpoint_family_should_run(family)
    restored._clear_endpoint_manual_bypass()
    restored._endpoint_family_state(family).next_retry_mono = 0
    assert restored.endpoint_family_should_run(family)
    restored.note_endpoint_family_failure(family, _http_error(500))
    assert restored._endpoint_family_state(family).consecutive_failures == 2
    remaining = (
        restored._endpoint_family_state(family).next_retry_mono - time.monotonic()
    )
    assert 119 <= remaining <= 133


@pytest.mark.parametrize(
    "error",
    [
        TimeoutError(),
        ConnectionResetError(),
        aiohttp.ClientError(),
        aiohttp.ClientConnectionError(),
        _http_error(429),
    ],
)
async def test_restart_suppression(coordinator_factory, error):
    coord = coordinator_factory(serials=[])
    family = "grid_mode_status"
    for _ in range(3):
        coord.note_endpoint_family_failure(family, error)
    restored = coordinator_factory(serials=[])
    restored.discovery_snapshot.apply(coord.discovery_snapshot.capture())
    health = restored._endpoint_family_state(family)
    assert health.support_state == "unknown"
    assert health.consecutive_failures == 3
    assert health.last_status == getattr(error, "status", None)
    assert not restored.endpoint_family_should_run(family)
    assert restored.endpoint_retry_snapshot() == coord.endpoint_retry_snapshot()
    restored.note_endpoint_family_success(family)
    assert not restored.endpoint_retry_snapshot()


async def test_restart_rejects_untrusted_failures(coordinator_factory):
    coord = coordinator_factory(serials=[])
    family = "grid_mode_status"
    for error in (
        _http_error(401),
        _http_error(403),
        ActivationSessionExpired("expired"),
        ValueError(),
        aiohttp.InvalidURL("invalid"),
    ):
        coord.note_endpoint_family_failure(family, TimeoutError())
        coord.note_endpoint_family_failure(family, error)
        assert not coord.endpoint_retry_snapshot()
    saved = {
        "until": coord._endpoint_family_state(family).next_retry_utc.isoformat(),
        "status": 503,
        "failures": 1,
    }
    restored = coordinator_factory(serials=[])
    restored.discovery_snapshot.apply({"endpoint_retry": {family: saved}})
    valid = saved | {"support_state": "unknown"}
    for invalid in (
        {"support_state": "invalid"},
        {"status": 403},
        {"status": None},
        {"failures": True},
    ):
        restored.restore_endpoint_retry(
            {family: valid | invalid, "unknown_family": valid}
        )
    assert not restored.endpoint_retry_snapshot()
    restored.discovery_snapshot.apply(
        {"grid_profile_retry": {ACTIVATION_GRID_PROFILE_FAMILY: saved, family: saved}}
    )
    assert restored.endpoint_family_should_run(family)
    assert not restored.endpoint_family_should_run(ACTIVATION_GRID_PROFILE_FAMILY)


@pytest.mark.parametrize("status", [429, 503, 403])
async def test_tariff_restart_after_wrapped_http_failure(coordinator_factory, status):
    coord = coordinator_factory()
    coord.client.site_tariff_bundle = AsyncMock(
        side_effect=_http_error(status, retry_after=7200)
    )
    await coord.refresh_runner.async_run_refresh_call(
        "tariff_s",
        "tariff",
        coord.tariff_runtime.async_refresh,
        endpoint_family="tariff",
    )
    restored = coordinator_factory()
    restored.discovery_snapshot.apply(coord.discovery_snapshot.capture())
    restored.client.site_tariff_bundle = AsyncMock(return_value=({}, {}))
    await restored.tariff_runtime.async_refresh()
    if status == 403:
        restored.client.site_tariff_bundle.assert_awaited_once()
    else:
        restored.client.site_tariff_bundle.assert_not_awaited()
        assert (
            restored.endpoint_family_next_retry_mono("tariff") > time.monotonic() + 7100
        )


@pytest.mark.parametrize(
    "family,client_method",
    [
        ("battery_settings", "battery_settings_details"),
        ("storm_guard", "storm_guard_profile"),
        ("hems_inventory", "hems_devices"),
        ("inverter_parameter_telemetry", "system_dashboard_parameter_view"),
    ],
)
async def test_manual_retry_reaches_client_after_restart(
    coordinator_factory, family, client_method
):
    original = coordinator_factory()
    original.note_endpoint_family_failure(family, _http_error(429))
    if family == "inverter_parameter_telemetry":
        await async_save_inverter_telemetry_cooldown(original)
    restored = coordinator_factory()
    restored.discovery_snapshot.apply(original.discovery_snapshot.capture())
    fetch = AsyncMock(return_value={})
    setattr(restored.client, client_method, fetch)
    inventory = restored.inventory_runtime
    restored.client._hems_site_supported = True
    restored.heatpump_runtime.async_refresh_hems_support_preflight = AsyncMock()
    restored.client.system_dashboard_master_data = None
    inventory._set_shared_state_attr("_inverter_parameter_ids", ["ac_power"])
    refresh = {
        "battery_settings": restored.battery_runtime.async_refresh_battery_settings,
        "storm_guard": restored.battery_runtime.async_refresh_storm_guard_profile,
        "hems_inventory": inventory._async_refresh_hems_devices,
        "inverter_parameter_telemetry": lambda: inventory._async_refresh_inverter_parameter_telemetry(
            ["INV-A"]
        ),
    }[family]
    await refresh()
    fetch.assert_not_awaited()
    restored._endpoint_manual_bypass_active = True
    if family == "hems_inventory":
        assert inventory.hems_devices_refresh_due()
    await refresh()
    fetch.assert_awaited_once()
    if family == "inverter_parameter_telemetry":
        restarted = coordinator_factory()
        await async_restore_inverter_telemetry_cooldown(restarted)
        assert restarted.endpoint_family_should_run(family)
