"""Check Grid Profile retry persistence across coordinator lifecycles."""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest

from custom_components.enphase_ev.api_client.errors import ActivationSessionExpired
from custom_components.enphase_ev.grid_profile_runtime import (
    ACTIVATION_GRID_PROFILE_FAMILY,
    ACTIVATION_GRID_PROFILE_RECORD_FAMILY,
    ACTIVATION_GRID_PROFILE_CATALOG_FAMILY,
    GridProfileRuntime,
)

from .test_grid_profile_runtime import _FakeGridProfileClient


def _coordinator_with_client(factory, client):
    coord = factory(serials=[], client=client)
    # The factory replaces the client after the runtime captures it.
    coord.grid_profile_runtime = GridProfileRuntime(coord)
    return coord


def _activation_error(
    status: int, *, retry_after: int | None = None
) -> aiohttp.ClientResponseError:
    return aiohttp.ClientResponseError(
        SimpleNamespace(real_url="https://example.invalid/activation"),
        (),
        status=status,
        headers={"Retry-After": str(retry_after)} if retry_after is not None else {},
    )


@pytest.mark.parametrize("status", [503, 429])
async def test_grid_profile_restart_respects_provider_deadline(
    grid_profile_coordinator_factory, status
):
    original = grid_profile_coordinator_factory(serials=[])
    family = ACTIVATION_GRID_PROFILE_FAMILY
    error = _activation_error(status, retry_after=7200)
    original.discovery_snapshot.schedule_save()
    original.note_endpoint_family_failure(family, error)
    store = original.discovery_snapshot._store
    assert await original.async_cleanup_runtime_state()
    snapshot = await store.async_load()
    saved = snapshot["endpoint_retry"][family]
    assert set(saved) == {"status", "failures", "until", "support_state"}
    client = _FakeGridProfileClient()
    client.settings_grid_profiles = [("122532006376", "Matching profile")]
    client.async_get_activation_device_list = AsyncMock(return_value={})
    client.async_get_activation_record = AsyncMock(return_value={})
    restored = _coordinator_with_client(grid_profile_coordinator_factory, client)
    restored.discovery_snapshot._store = store
    await restored.discovery_snapshot.async_restore_state()
    client.devices_inventory = AsyncMock(
        return_value={
            "result": [
                {"type": "envoy", "devices": [{"serial_number": "122532006376"}]}
            ]
        }
    )
    health = restored._endpoint_family_state(family)
    assert (
        health.next_retry_utc == original._endpoint_family_state(family).next_retry_utc
    )
    assert health.consecutive_failures == 1
    assert health.next_retry_mono > time.monotonic() + 7100
    await restored.async_refresh_grid_profile_metadata(force=True, startup=True)
    runtime = restored.grid_profile_runtime
    assert runtime.metadata_refresh_ready
    assert not runtime.settings_fallback_available
    client.phase_map_multiple_envoy = AsyncMock(
        return_value={"122532006376": {"isEnsemble": True}}
    )
    await restored.inventory_runtime._async_refresh_devices_inventory(force=True)
    assert restored.inventory_view.verified_primary_gateway_identity() == (
        "122532006376",
        False,
    )
    assert runtime.settings_fallback_available is (status == 503)
    assert client.activation_auth_prepare_forces == ([True] if status == 503 else [])
    await restored.async_refresh_grid_profile_metadata()
    client.async_get_activation_device_list.assert_not_awaited()
    client.async_get_activation_record.assert_not_awaited()
    health.next_retry_mono = 0
    await restored.async_refresh_grid_profile_metadata()
    client.async_get_activation_device_list.assert_awaited_once()
    assert await restored.async_cleanup_runtime_state()
    assert "endpoint_retry" not in await store.async_load()


async def test_grid_profile_restart_rejects_invalid_retry(
    grid_profile_coordinator_factory,
):
    coord = grid_profile_coordinator_factory(serials=[])
    snapshot = coord.discovery_snapshot
    family = ACTIVATION_GRID_PROFILE_FAMILY
    health = coord._endpoint_family_state(family)
    health.cooldown_active = True
    assert "endpoint_retry" not in snapshot.capture()
    for until in (None, "invalid", "2026-01-01", "2000-01-01T00:00:00+00:00"):
        snapshot.apply(
            {
                "endpoint_retry": {
                    family: {
                        "until": until,
                        "status": 503,
                        "failures": 1,
                        "support_state": "unknown",
                    }
                }
            }
        )
    assert health.next_retry_mono is None
    error = _activation_error(403)
    coord.note_endpoint_family_failure(family, error)
    assert "endpoint_retry" not in snapshot.capture()
    until = health.next_retry_utc.isoformat()
    snapshot.apply(
        {"grid_profile_retry": {family: {"until": until, "status": 503, "failures": 2}}}
    )
    assert health.last_status == 403
    health.next_retry_mono = 0
    coord.grid_profile_runtime.async_refresh = AsyncMock()
    await coord.async_refresh_grid_profile_metadata(force=True, startup=True)
    coord.grid_profile_runtime.async_refresh.assert_awaited_once_with(
        force=True, load_profiles=True
    )


async def test_restart_record_outage_keeps_device_status_live(
    grid_profile_coordinator_factory,
):
    original = grid_profile_coordinator_factory(serials=[])
    for family in (
        ACTIVATION_GRID_PROFILE_RECORD_FAMILY,
        ACTIVATION_GRID_PROFILE_CATALOG_FAMILY,
    ):
        original.note_endpoint_family_failure(
            family,
            _activation_error(503),
        )
    client = _FakeGridProfileClient()
    restored = _coordinator_with_client(grid_profile_coordinator_factory, client)
    restored.discovery_snapshot.apply(original.discovery_snapshot.capture())
    await restored.async_refresh_grid_profile_metadata(force=True, startup=True)
    assert client.activation_record_requests == 0
    assert client.activation_device_requests == 1
    assert not client.profile_requests
    assert restored.endpoint_retry_snapshot() == original.endpoint_retry_snapshot()


@pytest.mark.parametrize("status", [403, 503, None])
async def test_settings_failure_preserves_restored_activation_wait(
    grid_profile_coordinator_factory, status
):
    coord = grid_profile_coordinator_factory(serials=[])
    coord.note_endpoint_family_failure(
        ACTIVATION_GRID_PROFILE_FAMILY,
        _activation_error(503),
    )
    expected = coord.endpoint_retry_snapshot()
    coord.client.async_prepare_activation_auth = AsyncMock(
        side_effect=(
            ActivationSessionExpired("expired")
            if status is None
            else _activation_error(status, retry_after=1)
        )
    )
    await coord.async_refresh_grid_profile_metadata(force=True, startup=True)
    coord.client.async_prepare_activation_auth.assert_awaited_once()
    assert coord.endpoint_retry_snapshot() == expected
    if status is None:
        assert coord.grid_profile_runtime.support_state == "session_expired"
    restored = grid_profile_coordinator_factory(serials=[])
    restored.discovery_snapshot.apply(coord.discovery_snapshot.capture())
    assert restored.endpoint_retry_snapshot() == expected


async def test_recovery_during_interrupted_endpoint_retry_save(
    grid_profile_coordinator_factory, monkeypatch
):
    coord = grid_profile_coordinator_factory(serials=[])
    store = coord.discovery_snapshot._store
    await coord.discovery_snapshot.async_save()
    save = store.async_save
    written = asyncio.Event()

    async def interrupted_save(snapshot):
        await save(snapshot)
        if "endpoint_retry" in snapshot:
            written.set()
            await asyncio.Event().wait()

    monkeypatch.setattr(store, "async_save", interrupted_save)
    family = ACTIVATION_GRID_PROFILE_FAMILY
    coord.note_endpoint_family_failure(
        family,
        _activation_error(503),
    )
    async with asyncio.timeout(3):
        await written.wait()
        coord.note_endpoint_family_success(family)
        assert await coord.async_cleanup_runtime_state()
    assert "endpoint_retry" not in await store.async_load()
