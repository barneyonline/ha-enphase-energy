"""Grid Profile write admission and pending readback contracts."""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
import pytest
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.enphase_ev import grid_profile_runtime
from custom_components.enphase_ev import inventory_runtime
from custom_components.enphase_ev.api import (
    ActivationAccessDenied,
    EnphaseEVClient,
    OptionalEndpointUnavailable,
)
from custom_components.enphase_ev.api_client.errors import (
    ActivationReadDeferred,
    ActivationSessionExpired,
    ActivationSettingsRetryError,
    EnlightenReadSuperseded,
    UnclassifiedForbiddenResponse,
)
from custom_components.enphase_ev.cloud_retry import retry_after_delay
from custom_components.enphase_ev.control_updates import CONFIRMATION_WINDOW_S
from custom_components.enphase_ev.grid_profile_runtime import (
    ACTIVATION_GRID_PROFILE_CATALOG_FAMILY,
    ACTIVATION_GRID_PROFILE_FAMILY,
    ACTIVATION_GRID_PROFILE_RECORD_FAMILY,
    SUPPORT_CONFIRMED,
    SUPPORT_DENIED,
    SUPPORT_READ_ONLY,
    SUPPORT_SESSION_EXPIRED,
    SUPPORT_UNKNOWN,
    SUPPORT_UNAVAILABLE,
    GridProfileRuntime,
)
from custom_components.enphase_ev.inventory_runtime import (
    DEVICES_INVENTORY_CACHE_TTL,
    GATEWAY_PHASE_MAP_CACHE_TTL,
)
from custom_components.enphase_ev.sensor import _grid_profile_sensor_discovery
from custom_components.enphase_ev.sensor_control_updates import (
    EnphaseDeviceUpdateStatusSensor,
)

from .test_control_updates import _set_grid_profile_gateway_inventory
from .test_grid_profile_runtime import (
    _FakeCoordinator,
    _FakeGridInventoryView,
    _FakeGridProfileClient,
)

GATEWAY_SERIAL = "122532006376"
REPLACEMENT_SERIAL = "replacement-gateway"


@pytest.mark.parametrize("ensemble", [False, True, None, "false", "no-phase-map"])
async def test_unknown_permission_uses_only_explicit_verified_phase_map_topology(
    ensemble,
):
    client = _FakeGridProfileClient()
    legacy_outage = aiohttp.ClientResponseError(None, (), status=503)
    client.async_get_activation_record = AsyncMock(side_effect=legacy_outage)
    client.async_get_activation_device_list = AsyncMock(side_effect=legacy_outage)
    coordinator = _FakeCoordinator(client)
    coordinator.battery_country_code = "AU"
    coordinator.battery_region = "VIC"
    coordinator.inventory_view = _FakeGridInventoryView(
        verified_primary_gateway_identity=lambda: (GATEWAY_SERIAL, False)
    )
    if ensemble != "no-phase-map":
        coordinator.inventory_runtime = SimpleNamespace(
            gateway_phase_map_expired=False,
            gateway_phase_map_for_serial=Mock(return_value={"is_ensemble": ensemble}),
        )
    runtime = GridProfileRuntime(coordinator)

    await runtime.async_refresh(load_profiles=False)
    assert runtime.regions
    assert [
        profile.profile_id
        for profile in await runtime.async_load_profiles(
            region_code="VIC", commonly_used=False
        )
    ] == ["agf:common", "agf:export"]
    runtime.set_region("VIC")
    runtime.set_list_mode("all_profiles")
    runtime.set_staged_profile("agf:export")

    assert not runtime.installer_access_confirmed
    assert runtime.write_access_available
    if not isinstance(ensemble, bool):
        assert not runtime.apply_available
        with pytest.raises(ServiceValidationError) as error:
            await runtime.async_apply_staged()
        assert error.value.translation_key == "grid_profile_gateway_required"
        assert client.apply_requests == []
        return

    assert runtime.apply_available
    response = await runtime.async_apply_staged()
    assert response["cloud_apply_status"] == "accepted"
    assert client.apply_requests == [
        {
            "gateway_serial": GATEWAY_SERIAL,
            "part_num": None,
            "ensemble_envoy": ensemble,
            "profile_id": "agf:export",
        }
    ]
    assert runtime.pending_profile_id == "agf:export"


async def test_explicit_primary_gateway_can_use_verified_primary_identity():
    client = _FakeGridProfileClient()
    coordinator = _FakeCoordinator(client)
    coordinator.inventory_view = _FakeGridInventoryView(
        verified_primary_gateway_identity=lambda: (GATEWAY_SERIAL, False)
    )
    runtime = GridProfileRuntime(coordinator)
    await runtime.async_refresh(force=True)

    result = await runtime.async_apply_grid_profile(
        "agf:common", region_code="VIC", gateway_serial=GATEWAY_SERIAL
    )

    assert result["cloud_apply_status"] == "accepted"
    assert len(client.apply_requests) == 1
    assert client.apply_requests[0]["gateway_serial"] == GATEWAY_SERIAL


@pytest.mark.parametrize(
    "status",
    ["matching", "reference-denied", "empty", "placeholder", "old-credentials"],
)
async def test_legacy_record_write_requires_a_matching_active_status_without_inventory(
    status,
):
    client = _FakeGridProfileClient()
    client.credential_revision = 0
    if status in {"empty", "placeholder"}:
        client.async_get_activation_device_list = AsyncMock(
            return_value={"devices": []}
        )
    if status == "placeholder":
        client.activation_record.pop("envoys")
        client.activation_record["ensemble_envoy"] = "unknown"
    runtime = GridProfileRuntime(_FakeCoordinator(client))
    await runtime.async_refresh(force=True)
    assert runtime.installer_access_confirmed

    if status == "reference-denied":
        client.async_get_activation_reference_data = AsyncMock(
            side_effect=ActivationAccessDenied("Reference permission denied")
        )
        await runtime.async_refresh(force=True, load_profiles=False)
        assert runtime.installer_access_confirmed
    if status == "old-credentials":
        client.credential_revision += 1
    if status in {"matching", "reference-denied"}:
        result = await runtime.async_apply_grid_profile("agf:common", region_code="VIC")
        assert result["cloud_apply_status"] == "accepted"
        assert len(client.apply_requests) == 1
    else:
        with pytest.raises(ServiceValidationError) as error:
            await runtime.async_apply_grid_profile("agf:common", region_code="VIC")
        assert error.value.translation_key == "grid_profile_gateway_required"
        assert client.apply_requests == []


@pytest.mark.parametrize("session_expired", [False, True])
async def test_grid_cold_catalog_uses_site_region_when_apply_omits_region(
    session_expired,
):
    client = _FakeGridProfileClient()
    outage = aiohttp.ClientResponseError(None, (), status=503)
    client.async_get_activation_record = AsyncMock(side_effect=outage)
    client.async_get_activation_device_list = AsyncMock(side_effect=outage)
    coordinator = _FakeCoordinator(client)
    coordinator.battery_country_code = "AU"
    coordinator.battery_region = "VIC"
    coordinator.inventory_view = _FakeGridInventoryView(
        verified_primary_gateway_identity=lambda: (GATEWAY_SERIAL, False)
    )
    coordinator.inventory_runtime = SimpleNamespace(
        gateway_phase_map_expired=False,
        gateway_phase_map_for_serial=lambda _serial: {"is_ensemble": True},
    )
    runtime = GridProfileRuntime(coordinator)
    await runtime.async_refresh(load_profiles=False)
    assert client.profile_requests == []
    if session_expired:
        client.async_get_grid_profiles_filtered = AsyncMock(
            side_effect=ActivationSessionExpired("expired")
        )
        with pytest.raises(ServiceValidationError) as caught:
            await runtime.async_apply_grid_profile("agf:export")
        assert caught.value.translation_key == "grid_profile_session_expired"
        assert runtime.support_state == SUPPORT_SESSION_EXPIRED
        assert client.apply_requests == []
        return

    result = await runtime.async_apply_grid_profile("agf:export")

    assert result["cloud_apply_status"] == "accepted"
    assert client.profile_requests == [("AU", "VIC", True), ("AU", "VIC", False)]


@pytest.mark.parametrize("preferred", [GATEWAY_SERIAL, REPLACEMENT_SERIAL, None])
async def test_cached_multiple_gateways_use_only_verified_phase_map_preference(
    preferred,
):
    client = _FakeGridProfileClient()
    gateways = client.activation_record["envoys"]
    gateways.append({**gateways[0], "serial_num": REPLACEMENT_SERIAL})
    coordinator = _FakeCoordinator(client)
    runtime = GridProfileRuntime(coordinator)
    await runtime.async_refresh(force=True)
    coordinator.inventory_view = _FakeGridInventoryView(
        verified_primary_gateway_identity=lambda: (preferred, preferred is None)
    )
    client.settings_grid_profiles = [
        (GATEWAY_SERIAL, "Initial gateway"),
        (REPLACEMENT_SERIAL, "Other gateway"),
    ]
    client.async_get_activation_device_list = AsyncMock(
        side_effect=aiohttp.ClientResponseError(None, (), status=503)
    )
    await runtime.async_refresh_device_status(force=True)
    runtime.set_staged_profile("agf:common")

    if preferred is None:
        assert not runtime.apply_available
        assert runtime.current_profile_display() is None
        return
    assert runtime.apply_gateway_serial == preferred
    assert (
        runtime.current_profile_display()
        == dict(client.settings_grid_profiles)[preferred]
    )
    client.async_get_activation_device_list.side_effect = None
    client.async_get_activation_device_list.return_value = {
        "devices": [
            {
                "serial_num": preferred,
                "selected_profile_id": "agf:common",
                "selected_grid_profile_name": "Verified profile",
                "requested_profile_id": None,
            }
        ]
    }
    response = await runtime.async_apply_staged()
    assert client.apply_requests[0]["gateway_serial"] == preferred
    assert response["selected_profile_id"] == "agf:common"
    assert runtime.current_profile_display() == "Verified profile"
    assert runtime.current_profile_attributes()["source"] == "gateway"


@pytest.mark.parametrize("conflict", ["ensemble_envoy", "part_num"])
@pytest.mark.parametrize("has_phase_map", [False, True])
@pytest.mark.parametrize("legacy_outage", [False, True])
async def test_conflicting_activation_rows_cannot_choose_write_metadata(
    conflict, has_phase_map, legacy_outage
):
    client = _FakeGridProfileClient()
    row = {
        "serial_num": GATEWAY_SERIAL,
        "part_num": "gateway-part",
        "ensemble_envoy": True,
    }
    client.activation_record["envoys"] = [
        row,
        {**row, conflict: False if conflict == "ensemble_envoy" else "other-part"},
        row,
    ]
    client.async_get_activation_device_list = (
        AsyncMock(side_effect=aiohttp.ClientResponseError(None, (), status=503))
        if legacy_outage
        else AsyncMock(return_value={"devices": []})
    )
    coordinator = _FakeCoordinator(client)
    coordinator.inventory_view = _FakeGridInventoryView(
        verified_primary_gateway_identity=lambda: (GATEWAY_SERIAL, False)
    )
    if has_phase_map:
        coordinator.inventory_runtime = SimpleNamespace(
            gateway_phase_map_expired=False,
            gateway_phase_map_for_serial=lambda _serial: {
                "is_ensemble": conflict == "part_num"
            },
        )
    runtime = GridProfileRuntime(coordinator)
    await runtime.async_refresh(force=True, load_profiles=False)

    if conflict == "part_num":
        await runtime.async_apply_grid_profile("agf:common", region_code="VIC")
        assert client.apply_requests[0]["ensemble_envoy"] is True
        assert client.apply_requests[0]["part_num"] is None
    else:
        with pytest.raises(ServiceValidationError) as caught:
            await runtime.async_apply_grid_profile("agf:common", region_code="VIC")
        assert caught.value.translation_key == "grid_profile_gateway_required"
        assert client.apply_requests == []


@pytest.mark.parametrize(
    "retired_source",
    ["status", "record-first", "record-last", "record-root", "record-root-with-target"],
)
async def test_retired_activation_status_invalidates_legacy_and_phase_map_target(
    retired_source,
):
    client = _FakeGridProfileClient()
    retired = {"serial_num": GATEWAY_SERIAL, "isRetired": True}
    client.activation_devices_payload = {"devices": []}
    if retired_source == "status":
        client.activation_devices_payload["devices"].append(retired)
    elif retired_source == "record-first":
        client.activation_record["envoys"].insert(0, retired)
    elif retired_source == "record-last":
        client.activation_record["envoys"].append(retired)
    else:
        client.activation_record.update(
            envoys=(
                []
                if retired_source == "record-root"
                else [{"serial_num": REPLACEMENT_SERIAL, "ensemble_envoy": True}]
            ),
            envoy_serial_numbers=[GATEWAY_SERIAL],
            ensemble_envoy=True,
            isRetired=True,
            grid_profile_name="Retired record profile",
        )
    active_status = {
        "serial_num": GATEWAY_SERIAL,
        "ensemble_envoy": True,
        "selected_profile_id": "agf:common",
    }
    if retired_source != "status":
        client.activation_devices_payload["devices"].append(
            active_status
            if retired_source == "record-first"
            else {**active_status, "isRetired": False}
        )
    coordinator = _FakeCoordinator(client)
    runtime = GridProfileRuntime(coordinator)
    await runtime.async_refresh(force=True)
    assert runtime.installer_access_confirmed
    assert GATEWAY_SERIAL not in runtime.gateway_targets
    assert runtime.current_profile_display() != "Retired record profile"
    with pytest.raises(ServiceValidationError) as rejected:
        await runtime.async_apply_grid_profile(
            "agf:common", region_code="VIC", gateway_serial=GATEWAY_SERIAL
        )
    assert rejected.value.translation_key == "grid_profile_gateway_required"

    coordinator.inventory_view = _FakeGridInventoryView(
        verified_primary_gateway_identity=lambda: (GATEWAY_SERIAL, False)
    )
    coordinator.inventory_runtime = SimpleNamespace(
        gateway_phase_map_expired=False,
        gateway_phase_map_for_serial=lambda _serial: {"is_ensemble": True},
    )
    client.async_get_activation_device_list = AsyncMock(
        side_effect=aiohttp.ClientResponseError(None, (), status=503)
    )
    await runtime.async_refresh(force=True, load_profiles=False)
    with pytest.raises(ServiceValidationError) as rejected:
        await runtime.async_apply_grid_profile("agf:common", region_code="VIC")
    assert rejected.value.translation_key == "grid_profile_gateway_required"
    assert client.apply_requests == []
    client.async_get_activation_device_list.side_effect = None
    if retired_source == "status":
        client.async_get_activation_device_list.return_value = {
            "devices": [active_status]
        }
        await runtime.async_refresh_device_status(force=True)
        assert GATEWAY_SERIAL not in runtime.gateway_targets
        client.async_get_activation_device_list.return_value = {
            "devices": [{**active_status, "isRetired": False}]
        }
        await runtime.async_refresh_device_status(force=True)
        assert GATEWAY_SERIAL in runtime.gateway_targets


async def test_grid_enriches_verified_primary_instead_of_first_activation_target():
    client = _FakeGridProfileClient()
    coordinator = _FakeCoordinator(client)
    coordinator.inventory_view = _FakeGridInventoryView(
        verified_primary_gateway_identity=lambda: (GATEWAY_SERIAL, False)
    )
    primary = {
        "serial_num": GATEWAY_SERIAL,
        "ensemble_envoy": True,
        "grid_profile_id": "agf:export",
    }
    client.activation_record["envoys"] = [
        {**primary, "serial_num": REPLACEMENT_SERIAL, "grid_profile_id": "agf:common"},
        {**primary, "part_num": "primary-part"},
        primary,
    ]
    runtime = GridProfileRuntime(coordinator)

    await runtime.async_refresh(force=True)

    assert runtime.gateway_targets[GATEWAY_SERIAL].part_num == "primary-part"
    assert client.profile_requests == [("AU", "VIC", True), ("AU", "VIC", False)]
    assert runtime.current_profile_attributes()["profile_id"] == "agf:export"
    assert runtime.current_profile_attributes()["profile_group"] == "VIC, AU"


@pytest.mark.parametrize("retired", [False, True])
async def test_activation_record_alias_conflicts_never_choose_a_gateway(retired):
    client = _FakeGridProfileClient()
    conflicting = {
        "serial_num": GATEWAY_SERIAL,
        "serial_number": REPLACEMENT_SERIAL,
        "ensemble_envoy": True,
        "isRetired": retired,
    }
    client.activation_record["envoys"] = [
        {"serial_num": REPLACEMENT_SERIAL, "ensemble_envoy": True},
        conflicting,
    ]
    client.activation_devices_payload = {"devices": []}
    runtime = GridProfileRuntime(_FakeCoordinator(client))

    await runtime.async_refresh(force=True)

    assert GATEWAY_SERIAL not in runtime.gateway_targets
    assert (REPLACEMENT_SERIAL in runtime.gateway_targets) is not retired
    if retired:
        with pytest.raises(ServiceValidationError) as caught:
            await runtime.async_apply_grid_profile(
                "agf:common", region_code="VIC", gateway_serial=REPLACEMENT_SERIAL
            )
        assert caught.value.translation_key == "grid_profile_gateway_required"


@pytest.mark.parametrize("write", [False, True])
async def test_grid_outage_recovers_verified_primary_from_partial_legacy_record(write):
    client = _FakeGridProfileClient()
    client.activation_record["envoys"][0]["serial_num"] = REPLACEMENT_SERIAL
    client.settings_grid_profiles = [(GATEWAY_SERIAL, "Settings primary")]
    client.async_get_activation_device_list = AsyncMock(
        side_effect=[
            aiohttp.ClientResponseError(None, (), status=503),
            {
                "devices": [
                    {
                        "serial_num": GATEWAY_SERIAL,
                        "selected_profile_id": "agf:export",
                        "requested_profile_id": None,
                    }
                ]
            },
        ]
    )
    coordinator = _FakeCoordinator(client)
    coordinator.inventory_view = _FakeGridInventoryView(
        verified_primary_gateway_identity=lambda: (GATEWAY_SERIAL, False)
    )
    coordinator.inventory_runtime = SimpleNamespace(
        gateway_phase_map_expired=False,
        gateway_phase_map_for_serial=lambda _serial: {"is_ensemble": True},
    )
    runtime = GridProfileRuntime(coordinator)
    await runtime.async_refresh(force=True, load_profiles=False)
    assert runtime.current_profile_display() == "Settings primary"

    if write:
        result = await runtime.async_apply_grid_profile("agf:export", region_code="VIC")
        assert len(client.apply_requests) == 1
        assert client.apply_requests[0]["gateway_serial"] == GATEWAY_SERIAL
        assert result["selected_profile_id"] == "agf:export"
    else:
        await runtime.async_refresh_device_status(force=True)
        assert not client.apply_requests
        assert runtime.current_profile_display() == "agf:export"
        assert runtime.browse().current_profile == {
            "profile_id": "agf:export",
            "name": None,
        }
    assert runtime.pending_gateway_serial is None


@pytest.mark.parametrize("overlapping_claims", [False, True])
async def test_topology_only_device_status_allows_write_but_cannot_confirm_it(
    overlapping_claims,
):
    client = _FakeGridProfileClient()
    outage = aiohttp.ClientResponseError(None, (), status=503)
    client.async_get_activation_record = AsyncMock(side_effect=outage)
    topology = {"devices": [{"serial_num": GATEWAY_SERIAL, "ensemble_envoy": True}]}
    if overlapping_claims:
        topology["devices"].append(
            {
                "serial_num": REPLACEMENT_SERIAL,
                "serialNumber": GATEWAY_SERIAL,
                "ensemble_envoy": False,
            }
        )
    client.async_get_activation_device_list = AsyncMock(
        side_effect=[outage, topology, topology]
    )
    client.settings_grid_profiles = [(GATEWAY_SERIAL, "Settings primary")]
    coordinator = _FakeCoordinator(client)
    coordinator.battery_country_code = "AU"
    coordinator.battery_region = "VIC"
    coordinator.inventory_view = _FakeGridInventoryView(
        verified_primary_gateway_identity=lambda: (GATEWAY_SERIAL, False)
    )
    runtime = GridProfileRuntime(coordinator)
    await runtime.async_refresh(force=True, load_profiles=False)
    await runtime.async_refresh(force=True, load_profiles=False)

    if overlapping_claims:
        with pytest.raises(ServiceValidationError) as caught:
            await runtime.async_apply_grid_profile("agf:export", region_code="VIC")
        assert caught.value.translation_key == "grid_profile_gateway_required"
        assert client.apply_requests == []
        return

    response = await runtime.async_apply_grid_profile("agf:export", region_code="VIC")

    assert response["cloud_apply_status"] == "accepted"
    assert response["selected_profile_id"] is None
    assert runtime.pending_profile_id == "agf:export"
    assert client.apply_requests[0]["gateway_serial"] == GATEWAY_SERIAL
    assert client.apply_requests[0]["ensemble_envoy"] is True


async def test_record_outage_with_old_status_keeps_replacement_gateway_write_path():
    client = _FakeGridProfileClient()
    coordinator = _FakeCoordinator(client)
    current_serial = GATEWAY_SERIAL
    coordinator.inventory_view = _FakeGridInventoryView(
        verified_primary_gateway_identity=lambda: (current_serial, False)
    )
    coordinator.inventory_runtime = SimpleNamespace(
        gateway_phase_map_expired=False,
        gateway_phase_map_for_serial=lambda _serial: {"is_ensemble": True},
    )
    runtime = GridProfileRuntime(coordinator)
    await runtime.async_refresh(force=True)
    assert runtime.installer_access_confirmed

    current_serial = REPLACEMENT_SERIAL
    outage = aiohttp.ClientResponseError(
        None, (), status=503, headers={"Retry-After": "600"}
    )
    client.async_get_activation_record = AsyncMock(side_effect=outage)
    await runtime.async_refresh(force=True)
    assert not runtime.installer_access_confirmed
    assert coordinator.failures[-1][1] is outage

    result = await runtime.async_apply_grid_profile("agf:export", region_code="VIC")

    assert result["cloud_apply_status"] == "accepted"
    assert client.apply_requests[0]["gateway_serial"] == REPLACEMENT_SERIAL
    assert runtime.pending_gateway_serial == REPLACEMENT_SERIAL


@pytest.mark.parametrize("ensemble", [True, " "])
async def test_legacy_root_fallback_cannot_bypass_conflicting_serial_claims(ensemble):
    client = _FakeGridProfileClient()
    client.activation_record.update(
        envoys=[],
        serial_num=GATEWAY_SERIAL,
        serial_number=REPLACEMENT_SERIAL,
        envoy_serial_numbers=[GATEWAY_SERIAL],
        ensemble_envoy=ensemble,
    )
    client.activation_devices_payload = {"devices": []}
    runtime = GridProfileRuntime(_FakeCoordinator(client))
    await runtime.async_refresh(force=True)

    with pytest.raises(ServiceValidationError) as caught:
        await runtime.async_apply_grid_profile(
            "agf:common", region_code="VIC", gateway_serial=GATEWAY_SERIAL
        )
    assert caught.value.translation_key == "grid_profile_gateway_required"
    assert client.apply_requests == []


@pytest.mark.parametrize(
    "source", ["record", "status", "status-with-record", "status-conflicts-with-record"]
)
@pytest.mark.parametrize("field", ["ensemble", "part"])
async def test_gateway_write_aliases_require_consistent_metadata(source, field):
    client = _FakeGridProfileClient()
    gateway = {"serial_num": GATEWAY_SERIAL, "ensemble_envoy": True}
    if source == "status-conflicts-with-record":
        gateway.update(
            ensemble_envoy=field != "ensemble",
            part_num="different-model",
        )
    elif field == "ensemble":
        gateway["ensembleEnvoy"] = False
    else:
        gateway.update(part_num="model-a", partNum="model-b")
    if source in {"record", "status"}:
        client.activation_record["envoys"] = [gateway] if source == "record" else []
    client.activation_devices_payload = {
        "devices": [] if source == "record" else [gateway]
    }
    coordinator = _FakeCoordinator(client)
    coordinator.inventory_view = _FakeGridInventoryView(
        verified_primary_gateway_identity=lambda: (GATEWAY_SERIAL, False)
    )
    runtime = GridProfileRuntime(coordinator)
    await runtime.async_refresh(force=True)
    if field == "ensemble":
        with pytest.raises(ServiceValidationError) as caught:
            await runtime.async_apply_grid_profile("agf:common", region_code="VIC")
        assert caught.value.translation_key == "grid_profile_gateway_required"
        assert not client.apply_requests
    else:
        await runtime.async_apply_grid_profile("agf:common", region_code="VIC")
        assert client.apply_requests[0]["part_num"] is None


@pytest.mark.parametrize("order", [(0, 1, 2), (1, 0, 2), (2, 1, 0)])
async def test_activation_record_does_not_submit_conflicting_partial_part(order):
    client = _FakeGridProfileClient()
    rows = [
        {"serial_num": GATEWAY_SERIAL, "ensemble_envoy": True, "part_num": "model-a"},
        {"serial_num": GATEWAY_SERIAL, "part_num": "model-b"},
        {"serial_num": GATEWAY_SERIAL, "ensemble_envoy": True, "part_num": "model-b"},
    ]
    client.activation_record["envoys"] = [rows[index] for index in order]
    client.activation_devices_payload = {"devices": [{"serial_num": GATEWAY_SERIAL}]}
    runtime = GridProfileRuntime(_FakeCoordinator(client))
    await runtime.async_refresh(force=True)

    await runtime.async_apply_grid_profile("agf:common", region_code="VIC")

    assert client.apply_requests[0]["part_num"] is None


@pytest.mark.parametrize("with_profile_readback", [False, True])
async def test_phase_map_outage_target_omits_part_conflict_with_native_status(
    with_profile_readback,
):
    client = _FakeGridProfileClient()
    coordinator = _FakeCoordinator(client)
    coordinator.inventory_view = _FakeGridInventoryView(
        verified_primary_gateway_identity=lambda: (GATEWAY_SERIAL, False)
    )
    coordinator.inventory_runtime = SimpleNamespace(
        gateway_phase_map_expired=False,
        gateway_phase_map_for_serial=lambda _serial: {"is_ensemble": False},
    )
    runtime = GridProfileRuntime(coordinator)
    await runtime.async_refresh(force=True)
    if not with_profile_readback:
        client.async_get_activation_device_list = AsyncMock(
            side_effect=aiohttp.ClientResponseError(None, (), status=503)
        )
        await runtime.async_refresh_device_status(force=True)
        client.async_get_activation_device_list.side_effect = None
    client.async_get_activation_record = AsyncMock(
        side_effect=aiohttp.ClientResponseError(None, (), status=503)
    )
    row = {
        "serial_num": GATEWAY_SERIAL,
        "ensembleEnvoy": False,
        "part_num": "different-model",
    }
    if with_profile_readback:
        row["selected_profile_id"] = "agf:common"
    client.activation_devices_payload = {"devices": [row]}
    if not with_profile_readback:
        client.async_get_activation_device_list.return_value = (
            client.activation_devices_payload
        )
    await runtime.async_refresh(force=True, load_profiles=False)
    await runtime.async_apply_grid_profile("agf:common", region_code="VIC")

    assert client.apply_requests[0]["ensemble_envoy"] is False
    assert client.apply_requests[0]["part_num"] is None


@pytest.mark.parametrize("duplicate_status", [False, True])
async def test_ambiguous_profile_status_still_exposes_conflicting_topology_to_apply(
    duplicate_status,
):
    client = _FakeGridProfileClient()
    native = {
        "serial_num": GATEWAY_SERIAL,
        "ensemble_envoy": False,
        "part_num": "different-model",
        "selected_profile_id": "agf:common",
    }
    if duplicate_status:
        rows = [native, {"serial_num": GATEWAY_SERIAL, "part_num": "third-model"}]
    else:
        rows = [{**native, "grid_profile_id": "agf:export"}]
    client.activation_devices_payload = {"devices": rows}
    coordinator = _FakeCoordinator(client)
    coordinator.inventory_view = _FakeGridInventoryView(
        verified_primary_gateway_identity=lambda: (GATEWAY_SERIAL, False)
    )
    runtime = GridProfileRuntime(coordinator)
    await runtime.async_refresh(force=True)

    with pytest.raises(ServiceValidationError) as caught:
        await runtime.async_apply_grid_profile("agf:common", region_code="VIC")

    assert caught.value.translation_key == "grid_profile_gateway_required"
    assert client.apply_requests == []


async def test_verified_native_display_does_not_take_replacement_legacy_profile():
    client = _FakeGridProfileClient()
    coordinator = _FakeCoordinator(client)
    coordinator.inventory_view = _FakeGridInventoryView(
        verified_primary_gateway_identity=lambda: (GATEWAY_SERIAL, False)
    )
    client.activation_devices_payload = {
        "devices": [
            {
                "serial_num": GATEWAY_SERIAL,
                "selected_profile_id": "agf:native",
                "selected_grid_profile_name": "Native profile",
            }
        ]
    }
    runtime = GridProfileRuntime(coordinator)
    await runtime.async_refresh(force=True)
    client.activation_record["envoys"][0].update(
        grid_profile_id="agf:legacy", grid_profile_name="Legacy replacement"
    )
    client.async_get_activation_device_list = AsyncMock(
        side_effect=aiohttp.ClientResponseError(None, (), status=429)
    )
    await runtime.async_refresh(force=True)

    assert runtime.current_profile_available
    assert runtime.current_profile_display() == "Native profile"
    assert runtime.current_profile_attributes()["profile_id"] == "agf:native"


@pytest.mark.parametrize("record_status", [403, 503])
async def test_native_primary_status_wins_when_activation_record_fails(record_status):
    client = _FakeGridProfileClient()
    client.settings_grid_profiles = [(GATEWAY_SERIAL, "Settings old")]
    failed_record = (
        ActivationAccessDenied("Legacy record denied")
        if record_status == 403
        else aiohttp.ClientResponseError(None, (), status=503)
    )
    client.async_get_activation_record = AsyncMock(side_effect=failed_record)
    status = AsyncMock(
        return_value={
            "devices": [
                {
                    "serial_num": GATEWAY_SERIAL,
                    "grid_profile_id": "agf:new",
                    "grid_profile_name": "Native new",
                }
            ]
        }
    )
    client.async_get_activation_device_list = status
    coordinator = _FakeCoordinator(client)
    coordinator.inventory_view = _FakeGridInventoryView(
        verified_primary_gateway_identity=lambda: (GATEWAY_SERIAL, False)
    )
    runtime = GridProfileRuntime(coordinator)
    coordinator.grid_profile_controls_enabled = True
    coordinator.grid_profile_runtime = runtime

    await runtime.async_refresh(force=True, load_profiles=False)
    await runtime.async_refresh(load_profiles=False)

    assert status.await_count == 2
    assert coordinator.failures[-1][1] is failed_record
    assert runtime.current_profile_display() == "Native new"
    assert runtime.browse().current_profile == {
        "profile_id": "agf:new",
        "name": "Native new",
    }
    assert runtime.current_profile_available
    assert _grid_profile_sensor_discovery(coordinator) is True
    client.credential_revision = 1
    assert not runtime.current_profile_available


@pytest.mark.parametrize("reject", [False, True])
async def test_native_status_is_discarded_after_credential_change(reject):
    client = _FakeGridProfileClient()
    client.credential_revision = 0
    coordinator = _FakeCoordinator(client)
    coordinator.inventory_view = _FakeGridInventoryView(
        verified_primary_gateway_identity=lambda: (GATEWAY_SERIAL, False)
    )
    runtime = GridProfileRuntime(coordinator)

    async def read_with_previous_credentials():
        client.credential_revision = 1
        if reject:
            raise ActivationSessionExpired("Credentials for this request were replaced")
        return {
            "devices": [
                {
                    "serial_num": GATEWAY_SERIAL,
                    "grid_profile_id": "agf:stale",
                    "grid_profile_name": "Previous session",
                }
            ]
        }

    client.async_get_activation_device_list = read_with_previous_credentials
    await runtime.async_refresh_device_status(force=True)

    assert not runtime.current_profile_available
    assert runtime.current_profile_display() is None
    assert runtime.write_access_available


@pytest.mark.parametrize("reject", [False, True])
@pytest.mark.parametrize("source", ["reference", "record", "status", "catalog"])
async def test_grid_write_inputs_are_discarded_after_credential_change(source, reject):
    client = _FakeGridProfileClient()
    client.credential_revision = 0
    coordinator = _FakeCoordinator(client)
    runtime = GridProfileRuntime(coordinator)
    await runtime.async_refresh(force=True)
    original_record = runtime.activation_record

    async def respond_with_previous_session(**_kwargs):
        client.credential_revision += 1
        if reject:
            raise ActivationSessionExpired("Credentials for this request were replaced")
        if source == "record":
            return {
                "envoys": [{"serial_num": REPLACEMENT_SERIAL, "ensemble_envoy": True}]
            }
        return client.common_profile_payload

    methods = {
        "reference": "async_get_activation_reference_data",
        "record": "async_get_activation_record",
        "status": "async_get_activation_device_list",
        "catalog": "async_get_grid_profiles_filtered",
    }
    setattr(client, methods[source], respond_with_previous_session)
    if source != "catalog":
        await runtime.async_refresh(force=True, load_profiles=False)
        assert runtime.activation_record is original_record
        assert REPLACEMENT_SERIAL not in runtime.gateway_targets
    else:
        assert await runtime.async_load_profiles(region_code="VIC", force=True) == []
        assert runtime.profile_for_id_in_region("agf:common", "VIC") is None
    assert client.credential_revision == 1
    assert runtime.support_state == SUPPORT_CONFIRMED
    assert coordinator.failures == []
    assert client.apply_requests == []


async def test_grid_partial_primary_does_not_inherit_secondary_status():
    client = _FakeGridProfileClient()
    client.activation_record["envoys"] = [
        {
            "serial_num": REPLACEMENT_SERIAL,
            "ensemble_envoy": True,
            "grid_profile_id": "agf:export",
            "grid_profile_name": "Secondary profile",
        },
        {"serial_num": GATEWAY_SERIAL, "ensemble_envoy": True},
    ]
    coordinator = _FakeCoordinator(client)
    coordinator.inventory_view = _FakeGridInventoryView(
        verified_primary_gateway_identity=lambda: (GATEWAY_SERIAL, False)
    )
    runtime = GridProfileRuntime(coordinator)
    await runtime.async_refresh(force=True)

    assert runtime.current_profile_display() is None
    assert runtime.current_profile_attributes()["profile_id"] is None


@pytest.mark.parametrize("with_explicit_ensemble", [False, True])
async def test_grid_does_not_display_a_sole_secondary_status(with_explicit_ensemble):
    client = _FakeGridProfileClient()
    row = {
        "serial_num": REPLACEMENT_SERIAL,
        "grid_profile_id": "agf:export",
        "grid_profile_name": "Secondary profile",
    }
    if with_explicit_ensemble:
        row["ensemble_envoy"] = True
    client.activation_record["envoys"] = [row]
    coordinator = _FakeCoordinator(client)
    coordinator.inventory_view = _FakeGridInventoryView(
        verified_primary_gateway_identity=lambda: (GATEWAY_SERIAL, False)
    )
    runtime = GridProfileRuntime(coordinator)

    await runtime.async_refresh(force=True)

    assert runtime.current_profile_display() is None
    assert runtime.browse().current_profile is None


@pytest.mark.parametrize("serial", [GATEWAY_SERIAL, REPLACEMENT_SERIAL])
@pytest.mark.parametrize("ambiguous_inventory", [False, True])
async def test_read_only_settings_label_must_match_verified_primary(
    serial, ambiguous_inventory
):
    client = _FakeGridProfileClient()
    client.settings_grid_profiles = [(serial, "Settings profile")]
    denied = ActivationAccessDenied("Legacy metadata denied")
    client.async_get_activation_record = AsyncMock(side_effect=denied)
    client.async_get_activation_device_list = AsyncMock(side_effect=denied)
    coordinator = _FakeCoordinator(client)
    coordinator.inventory_view = _FakeGridInventoryView(
        verified_primary_gateway_identity=lambda: (
            (None, True) if ambiguous_inventory else (GATEWAY_SERIAL, False)
        )
    )
    runtime = GridProfileRuntime(coordinator)

    await runtime.async_refresh(force=True, load_profiles=False)

    assert runtime.current_profile_display() == (
        "Settings profile"
        if serial == GATEWAY_SERIAL and not ambiguous_inventory
        else None
    )
    client.activation_auth_revision = 1
    assert runtime.current_profile_display() is None
    coordinator.inventory_view.verified_primary_gateway_identity = lambda: (
        REPLACEMENT_SERIAL,
        False,
    )
    assert runtime.current_profile_display() is None


async def test_read_only_settings_cannot_override_sole_activation_gateway():
    client = _FakeGridProfileClient()
    client.settings_grid_profiles = [(REPLACEMENT_SERIAL, "Other gateway")]
    client.async_get_activation_device_list = AsyncMock(
        side_effect=ActivationAccessDenied("Legacy status denied")
    )
    runtime = GridProfileRuntime(_FakeCoordinator(client))

    await runtime.async_refresh(force=True, load_profiles=False)

    assert runtime.current_profile_display() != "Other gateway"
    assert runtime.current_profile_attributes()["profile_id"] == "agf:common"


async def test_read_only_label_refresh_does_not_require_activation_jwt():
    client = _FakeGridProfileClient()
    client.settings_grid_profiles = [(GATEWAY_SERIAL, "Previous profile")]
    client.async_prepare_activation_auth = AsyncMock(return_value=False)
    denied = ActivationAccessDenied("Legacy metadata denied")
    client.async_get_activation_record = AsyncMock(side_effect=denied)
    client.async_get_activation_device_list = AsyncMock(side_effect=denied)
    runtime = GridProfileRuntime(_FakeCoordinator(client))
    await runtime.async_refresh(force=True, load_profiles=False)
    assert runtime.current_profile_display() == "Previous profile"

    client.settings_grid_profiles = [(GATEWAY_SERIAL, "Updated profile")]
    await runtime.async_refresh()

    assert runtime.current_profile_display() == "Updated profile"
    client.async_prepare_activation_auth.assert_awaited_with(force=True)


@pytest.mark.parametrize("retired_after_settings", [False, True])
async def test_read_only_settings_cannot_display_a_retired_gateway(
    retired_after_settings,
):
    client = _FakeGridProfileClient()
    client.settings_grid_profiles = [(GATEWAY_SERIAL, "Retired profile")]
    status = AsyncMock(
        side_effect=ActivationAccessDenied("Legacy device status denied")
    )
    client.async_get_activation_device_list = status
    runtime = GridProfileRuntime(_FakeCoordinator(client))
    if not retired_after_settings:
        client.activation_record["envoys"][0]["isRetired"] = True
    await runtime.async_refresh(force=True, load_profiles=False)
    if retired_after_settings:
        assert runtime.current_profile_display() == "Retired profile"
        status.side_effect = None
        status.return_value = {
            "devices": [{"serial_num": GATEWAY_SERIAL, "isRetired": True}]
        }
        await runtime.async_refresh_device_status(force=True)
    assert runtime.current_profile_display() is None


@pytest.mark.parametrize("deny_status_read", [False, True])
async def test_explicit_secondary_grid_write_checks_exact_active_gateway(
    grid_profile_coordinator_factory, deny_status_read
):
    client = _FakeGridProfileClient()
    status_read = client.async_get_activation_device_list
    if deny_status_read:
        client.async_get_activation_device_list = AsyncMock(
            side_effect=ActivationAccessDenied("Device status denied")
        )
    coordinator = grid_profile_coordinator_factory(serials=[], client=client)
    coordinator.inventory_runtime._set_type_device_buckets({}, [])
    coordinator._devices_inventory_ready = False
    primary_record = client.activation_record["envoys"][0]
    client.activation_record["envoys"].append(
        {**primary_record, "serial_num": REPLACEMENT_SERIAL, "part_num": "secondary"}
    )
    runtime = GridProfileRuntime(coordinator)
    runtime._start_pending_refresh = Mock()
    await runtime.async_refresh(force=True)
    assert runtime.installer_access_confirmed is not deny_status_read
    with pytest.raises(ServiceValidationError) as caught:
        await runtime.async_apply_grid_profile(
            "agf:export", region_code="VIC", gateway_serial=REPLACEMENT_SERIAL
        )
    assert caught.value.translation_key == "grid_profile_gateway_required"
    assert client.apply_requests == []
    _set_grid_profile_gateway_inventory(coordinator, GATEWAY_SERIAL, REPLACEMENT_SERIAL)
    coordinator.inventory_runtime._set_shared_state_attr(
        "_gateway_phase_map", {GATEWAY_SERIAL: {"is_primary_gateway": True}}
    )
    row = {
        "serial_num": GATEWAY_SERIAL,
        "selected_profile_id": "agf:export",
        "requested_profile_id": None,
    }
    client.activation_devices_payload = {"devices": [row]}

    await runtime.async_apply_grid_profile(
        "agf:export", region_code="VIC", gateway_serial=REPLACEMENT_SERIAL
    )

    assert client.apply_requests[0]["gateway_serial"] == REPLACEMENT_SERIAL
    assert runtime.pending_gateway_serial == REPLACEMENT_SERIAL
    client.async_get_activation_device_list = status_read
    _set_grid_profile_gateway_inventory(coordinator, GATEWAY_SERIAL)
    row["serial_num"] = REPLACEMENT_SERIAL
    await runtime.async_refresh_device_status(force=True)
    assert runtime.pending_gateway_serial == REPLACEMENT_SERIAL
    _set_grid_profile_gateway_inventory(coordinator, GATEWAY_SERIAL, REPLACEMENT_SERIAL)
    await runtime.async_refresh_device_status(force=True)
    assert runtime.pending_gateway_serial is None
    assert len(client.apply_requests) == 1


@pytest.mark.parametrize("primary_in_same_response", [False, True])
@pytest.mark.parametrize("settings_label", [None, "Settings during outage"])
async def test_secondary_confirmation_preserves_independent_primary_fallback(
    primary_in_same_response, settings_label
):
    client = _FakeGridProfileClient()
    primary_record = client.activation_record["envoys"][0]
    client.activation_record["envoys"].append(
        {**primary_record, "serial_num": REPLACEMENT_SERIAL, "part_num": "secondary"}
    )
    coordinator = _FakeCoordinator(client)
    coordinator.inventory_view = _FakeGridInventoryView(
        verified_primary_gateway_identity=lambda: (GATEWAY_SERIAL, False),
        verified_gateway_identity=lambda serial: (serial, False),
    )
    runtime = GridProfileRuntime(coordinator)
    coordinator.grid_profile_controls_enabled = True
    coordinator.grid_profile_runtime = runtime
    await runtime.async_refresh(force=True)
    if settings_label is not None:
        client.settings_grid_profiles = [(GATEWAY_SERIAL, settings_label)]
    status = AsyncMock(side_effect=aiohttp.ClientResponseError(None, (), status=503))
    client.async_get_activation_device_list = status
    await runtime.async_apply_grid_profile(
        "agf:export", region_code="VIC", gateway_serial=REPLACEMENT_SERIAL
    )
    assert runtime.current_profile_display() == settings_label
    secondary_row = {
        "serial_num": REPLACEMENT_SERIAL,
        "selected_profile_id": "agf:export",
        "requested_profile_id": None,
    }
    primary_row = {
        "serial_num": GATEWAY_SERIAL,
        "selected_profile_id": "agf:common",
        "selected_grid_profile_name": "Recovered primary",
    }
    status.side_effect = None
    status.return_value = {
        "devices": (
            [primary_row, secondary_row]
            if primary_in_same_response
            else [secondary_row]
        )
    }
    await runtime.async_refresh_device_status(force=True)
    assert runtime.pending_gateway_serial is None
    if not primary_in_same_response:
        assert runtime.current_profile_display() == settings_label
        assert runtime.current_profile_available is (settings_label is not None)
        assert _grid_profile_sensor_discovery(coordinator) is True
        status.return_value = {"devices": [primary_row]}
        await runtime.async_refresh_device_status(force=True)
    assert runtime.current_profile_display() == "Recovered primary"


async def test_unclassified_forbidden_grid_response_keeps_write_access_unknown():
    client = _FakeGridProfileClient()
    runtime = GridProfileRuntime(_FakeCoordinator(client))
    await runtime.async_refresh()
    error = UnclassifiedForbiddenResponse(None, (), status=403)

    def reject_write(*, before_write, **_kwargs):
        before_write()
        raise error

    client.async_apply_grid_profile = AsyncMock(side_effect=reject_write)
    with pytest.raises(ServiceValidationError) as caught:
        await runtime.async_apply_grid_profile("agf:common", region_code="VIC")

    assert caught.value.__cause__ is error
    assert runtime.write_access_available
    assert runtime.pending_profile_id is None
    client.async_get_activation_device_list = AsyncMock(side_effect=error)
    await runtime.async_refresh_device_status(force=True)
    assert runtime.write_access_available


@pytest.mark.parametrize("label_serial", [GATEWAY_SERIAL, REPLACEMENT_SERIAL])
@pytest.mark.parametrize("status_outage", [False, True])
async def test_mixed_activation_failures_match_settings_to_inventory(
    label_serial, status_outage
):
    client = _FakeGridProfileClient()
    coordinator = _FakeCoordinator(client)
    coordinator.inventory_view = _FakeGridInventoryView(
        verified_primary_gateway_identity=lambda: (GATEWAY_SERIAL, False)
    )
    client.settings_grid_profiles = [(label_serial, "Settings profile")]
    denied = ActivationAccessDenied("Legacy read denied")
    outage = aiohttp.ClientResponseError(
        None, (), status=503, headers={"Retry-After": "600"}
    )
    client.async_get_activation_record = AsyncMock(
        side_effect=denied if status_outage else outage
    )
    client.async_get_activation_device_list = AsyncMock(
        side_effect=outage if status_outage else denied
    )
    runtime = GridProfileRuntime(coordinator)
    await runtime.async_refresh(force=True, load_profiles=False)

    assert not runtime.installer_access_confirmed
    assert coordinator.failures[-1][1] is outage
    assert runtime.current_profile_display() == (
        "Settings profile" if label_serial == GATEWAY_SERIAL else None
    )


async def test_legacy_role_denial_does_not_prevent_catalog_or_write():
    client = _FakeGridProfileClient()
    client.async_get_activation_device_list = AsyncMock(
        side_effect=ActivationAccessDenied("Legacy devices access denied")
    )
    coordinator = _FakeCoordinator(client)
    coordinator.inventory_view = _FakeGridInventoryView(
        verified_primary_gateway_identity=lambda: (GATEWAY_SERIAL, False)
    )
    runtime = GridProfileRuntime(coordinator)
    await runtime.async_refresh(load_profiles=False)
    assert runtime.regions
    assert not runtime.installer_access_confirmed
    client.async_prepare_activation_auth = AsyncMock(
        side_effect=ActivationAccessDenied("Classic Settings access denied")
    )

    submitted = await runtime.async_apply_grid_profile("agf:export", region_code="VIC")

    assert submitted["cloud_apply_status"] == "accepted"
    assert runtime.pending_profile_id == "agf:export"
    assert len(client.apply_requests) == 1


async def test_grid_profile_readback_continues_when_settings_denies_access():
    client = _FakeGridProfileClient()
    runtime = GridProfileRuntime(_FakeCoordinator(client))
    await runtime.async_refresh(force=True)
    client.async_prepare_activation_auth = AsyncMock(
        side_effect=ActivationAccessDenied("Settings denied access")
    )
    client.async_get_activation_device_list = AsyncMock(
        return_value={
            "devices": [
                {
                    "serial_num": GATEWAY_SERIAL,
                    "selected_profile_id": "agf:export",
                    "requested_profile_id": None,
                }
            ]
        }
    )

    result = await runtime.async_apply_grid_profile("agf:export", region_code="VIC")

    client.async_get_activation_device_list.assert_awaited_once()
    assert result["selected_profile_id"] == "agf:export"
    assert runtime.pending_profile_id is None


@pytest.mark.parametrize("conflicting_parts", [False, True])
async def test_phase_map_apply_keeps_known_part_and_exact_status(conflicting_parts):
    client = _FakeGridProfileClient()
    part = "provider-part"
    row = {"serial_num": GATEWAY_SERIAL, "part_num": part}
    client.activation_record["envoys"] = [row]
    if conflicting_parts:
        client.activation_record["envoys"].append({**row, "part_num": "another-part"})
    client.async_get_activation_device_list = AsyncMock(
        side_effect=[
            aiohttp.ClientResponseError(None, (), status=503),
            {
                "devices": [
                    {
                        "serial_num": GATEWAY_SERIAL,
                        "selected_profile_id": "agf:export",
                        "requested_profile_id": None,
                    }
                ]
            },
        ]
    )
    coordinator = _FakeCoordinator(client)
    coordinator.battery_country_code = "AU"
    coordinator.battery_region = "VIC"
    coordinator.inventory_view = _FakeGridInventoryView(
        verified_primary_gateway_identity=lambda: (GATEWAY_SERIAL, False)
    )
    coordinator.inventory_runtime = SimpleNamespace(
        gateway_phase_map_expired=False,
        gateway_phase_map_for_serial=lambda _serial: {"is_ensemble": True},
    )
    runtime = GridProfileRuntime(coordinator)
    await runtime.async_refresh(load_profiles=False)

    result = await runtime.async_apply_grid_profile("agf:export", region_code="VIC")

    assert client.apply_requests[0]["part_num"] == (None if conflicting_parts else part)
    assert result["selected_profile_id"] == "agf:export"
    assert runtime.pending_profile_id is None


@pytest.mark.parametrize("status", [401, 403, 404, 429, 503, 504])
async def test_grid_write_error_uses_the_actual_provider_response(status, monkeypatch):
    client = _FakeGridProfileClient()
    client.activation_auth_revision = 1
    coordinator = _FakeCoordinator(client)
    coordinator.inventory_view = _FakeGridInventoryView(
        verified_primary_gateway_identity=lambda: (GATEWAY_SERIAL, False)
    )
    runtime = GridProfileRuntime(coordinator)
    await runtime.async_refresh()
    headers = {"Retry-After": "600"} if status in {429, 504} else None
    provider_error = aiohttp.ClientResponseError(
        None, (), status=status, headers=headers
    )
    calls = 0

    async def reject_write(*, before_write, **kwargs):
        nonlocal calls
        before_write()
        calls += 1
        if status == 401:
            raise ActivationSessionExpired("Session expired") from provider_error
        if status in {403, 404}:
            raise ActivationAccessDenied("Provider rejection") from provider_error
        raise provider_error

    client.async_apply_grid_profile = reject_write
    with pytest.raises(ServiceValidationError) as error:
        await runtime.async_apply_grid_profile("agf:common", region_code="VIC")

    assert calls == 1
    assert runtime.pending_profile_id == ("agf:common" if status >= 500 else None)
    assert (
        error.value.translation_key
        == {
            401: "grid_profile_session_expired",
            403: "grid_profile_installer_required",
            404: "grid_profile_apply_failed",
            429: "grid_profile_apply_failed",
            503: "control_change_pending",
            504: "control_change_pending",
        }[status]
    )
    if status == 401:
        assert runtime.support_state == SUPPORT_SESSION_EXPIRED
    if status in {401, 403}:
        assert not runtime.write_access_available
    if status == 403:
        assert runtime.diagnostics()["write_permission_denied"] is True
        with pytest.raises(ServiceValidationError) as denied:
            await runtime.async_apply_grid_profile("agf:common", region_code="VIC")
        assert denied.value.translation_key == "grid_profile_installer_required"
        assert calls == 1
        client.activation_auth_revision += 1
        assert runtime.write_access_available
        assert runtime.diagnostics()["write_permission_denied"] is False
    if status == 404:
        assert runtime.write_access_available
    if status >= 500:
        with pytest.raises(ServiceValidationError) as pending:
            await runtime.async_apply_grid_profile("agf:export", region_code="VIC")
        assert pending.value.translation_key == "control_change_pending"
        assert calls == 1
        assert runtime.write_retry_active is (status == 504)
        if status == 504:
            await runtime.async_refresh_device_status(force=True)
            assert runtime.pending_profile_id == "agf:common"
            after_retry = grid_profile_runtime.time.monotonic() + 601
            monkeypatch.setattr(
                grid_profile_runtime,
                "time",
                SimpleNamespace(monotonic=lambda: after_retry),
            )
        await runtime.async_refresh_device_status(force=True)
        assert runtime.pending_profile_id is None
    if status == 429:
        assert error.value.__cause__ is provider_error
        runtime.set_staged_profile("agf:common")
        assert not runtime.apply_available
        assert runtime.write_retry_active
        with pytest.raises(ServiceValidationError) as limited:
            await runtime.async_apply_grid_profile("agf:common", region_code="VIC")
        assert limited.value.translation_key == "grid_profile_apply_failed"
        assert calls == 1


@pytest.mark.parametrize("status", [403, 404])
async def test_grid_retry_after_survives_wrapped_provider_rejection(status):
    client = _FakeGridProfileClient()
    client.activation_auth_revision = 1
    runtime = GridProfileRuntime(_FakeCoordinator(client))
    await runtime.async_refresh()
    provider_error = aiohttp.ClientResponseError(
        None, (), status=status, headers={"Retry-After": "900"}
    )

    async def reject_write(*, before_write, **_kwargs):
        before_write()
        raise ActivationAccessDenied("Provider rejection") from provider_error

    apply = AsyncMock(side_effect=reject_write)
    client.async_apply_grid_profile = apply

    with pytest.raises(ServiceValidationError) as rejected:
        await runtime.async_apply_grid_profile("agf:common", region_code="VIC")
    assert rejected.value.translation_key == (
        "grid_profile_installer_required"
        if status == 403
        else "grid_profile_apply_failed"
    )
    client.activation_auth_revision += 1
    assert runtime.write_access_available
    assert retry_after_delay(rejected.value.__cause__) == 900
    assert runtime.write_retry_active
    with pytest.raises(ServiceValidationError) as waiting:
        await runtime.async_apply_grid_profile("agf:common", region_code="VIC")
    assert waiting.value.translation_key == "grid_profile_apply_failed"
    apply.assert_awaited_once()


async def test_grid_apply_session_expiry_before_dispatch_blocks_put():
    client = _FakeGridProfileClient()
    runtime = GridProfileRuntime(_FakeCoordinator(client))
    await runtime.async_refresh(force=True)
    error = ActivationSessionExpired("Enlighten session expired")
    client.async_prepare_activation_auth = AsyncMock(side_effect=error)

    with pytest.raises(ServiceValidationError) as expired:
        await runtime.async_apply_grid_profile("agf:common", region_code="VIC")

    assert expired.value.translation_key == "grid_profile_session_expired"
    assert expired.value.__cause__ is error
    assert runtime.support_state == SUPPORT_SESSION_EXPIRED
    assert runtime.pending_profile_id is None
    assert client.apply_requests == []


@pytest.mark.parametrize(
    ("error_class", "status", "key"),
    [
        (ActivationAccessDenied, 403, "grid_profile_installer_required"),
        (ActivationSessionExpired, 401, "grid_profile_session_expired"),
    ],
)
async def test_grid_write_denial_stays_with_dispatched_credentials(
    error_class, status, key
):
    client = _FakeGridProfileClient()
    client.activation_auth_revision = 1
    runtime = GridProfileRuntime(_FakeCoordinator(client))
    await runtime.async_refresh()

    async def reject_write(*, before_write, **kwargs):
        before_write()
        client.activation_auth_revision += 1
        raise error_class("Provider rejection") from aiohttp.ClientResponseError(
            None, (), status=status
        )

    client.async_apply_grid_profile = AsyncMock(side_effect=reject_write)
    with pytest.raises(ServiceValidationError) as caught:
        await runtime.async_apply_grid_profile("agf:common", region_code="VIC")

    assert caught.value.translation_key == key
    assert runtime.write_access_available


async def test_grid_write_late_unauthorized_does_not_reauthenticate_retired_runtime():
    client = _FakeGridProfileClient()
    coordinator = _FakeCoordinator(client)
    entry = SimpleNamespace(async_start_reauth=Mock())
    coordinator.config_entry = entry
    runtime = GridProfileRuntime(coordinator)
    await runtime.async_refresh()

    async def reject_write(*, before_write, **kwargs):
        before_write()
        coordinator.runtime_active = False
        raise ActivationSessionExpired("expired")

    client.async_apply_grid_profile = AsyncMock(side_effect=reject_write)
    with pytest.raises(ServiceValidationError) as caught:
        await runtime.async_apply_grid_profile("agf:common")

    assert caught.value.translation_key == "grid_profile_session_expired"
    entry.async_start_reauth.assert_not_called()
    assert runtime.pending_profile_id is None


@pytest.mark.parametrize(
    ("changed", "expected"),
    [
        ("opt-out", "grid_profile_unavailable"),
        ("credentials", "grid_profile_apply_failed"),
        ("country", "grid_profile_profile_invalid"),
        ("region", "grid_profile_profile_invalid"),
        ("removed-profile", "grid_profile_profile_invalid"),
    ],
)
async def test_grid_write_rechecks_site_and_feature_at_dispatch(changed, expected):
    client = _FakeGridProfileClient()
    coordinator = _FakeCoordinator(client)
    coordinator.grid_profile_controls_enabled = True
    client.activation_auth_revision = 1
    runtime = GridProfileRuntime(coordinator)
    await runtime.async_refresh()
    send = client.async_apply_grid_profile

    async def connect(**kwargs):
        if changed == "opt-out":
            coordinator.grid_profile_controls_enabled = False
        elif changed == "credentials":
            client.activation_auth_revision += 1
        elif changed == "country":
            runtime.country_code = "NZ"
        elif changed == "region":
            runtime.regions_by_country["AU"] = []
        else:
            runtime.catalog_cache[("AU", "VIC", True)][1].clear()
        return await send(**kwargs)

    client.async_apply_grid_profile = AsyncMock(side_effect=connect)
    with pytest.raises(ServiceValidationError) as caught:
        await runtime.async_apply_grid_profile("agf:common", region_code="VIC")

    assert caught.value.translation_key == expected
    assert runtime.pending_profile_id is None
    assert client.apply_requests == []
    if changed == "opt-out":
        runtime.set_staged_profile("agf:common")
        assert not runtime.apply_available
        client.async_get_activation_device_list = AsyncMock()
        await runtime.async_refresh(force=True)
        await runtime.async_refresh_device_status(force=True)
        assert await runtime.async_load_profiles(force=True) == []
        client.async_get_activation_device_list.assert_not_awaited()


async def test_grid_status_without_serial_cannot_replace_write_target_metadata():
    client = _FakeGridProfileClient()
    coordinator = _FakeCoordinator(client)
    coordinator.inventory_view = _FakeGridInventoryView(
        verified_primary_gateway_identity=lambda: (GATEWAY_SERIAL, False)
    )
    runtime = GridProfileRuntime(coordinator)
    await runtime.async_refresh(force=True)
    target = runtime.gateway_targets[GATEWAY_SERIAL]
    client.activation_devices_payload = {
        "devices": [
            {"ensemble_envoy": not target.ensemble_envoy, "part_num": "foreign"}
        ]
    }
    await runtime.async_refresh_device_status(force=True)

    result = await runtime.async_apply_grid_profile("agf:common", region_code="VIC")

    assert result["cloud_apply_status"] == "accepted"
    assert runtime.gateway_targets[GATEWAY_SERIAL] == target
    assert client.apply_requests[0]["part_num"] == target.part_num
    assert client.apply_requests[0]["ensemble_envoy"] is target.ensemble_envoy


async def test_grid_accepted_write_preserves_device_status_retry_after(
    grid_profile_coordinator_factory,
):
    client = _FakeGridProfileClient()
    coordinator = grid_profile_coordinator_factory(serials=[], client=client)
    _set_grid_profile_gateway_inventory(coordinator, GATEWAY_SERIAL)
    runtime = GridProfileRuntime(coordinator)
    runtime._start_pending_refresh = Mock()
    await runtime.async_refresh(force=True)
    client.async_get_activation_device_list = AsyncMock(
        side_effect=aiohttp.ClientResponseError(
            None, (), status=503, headers={"Retry-After": "600"}
        )
    )
    await runtime.async_refresh_device_status(force=True)
    client.async_get_activation_device_list.reset_mock()

    result = await runtime.async_apply_grid_profile("agf:common", region_code="VIC")

    assert result["cloud_apply_status"] == "accepted"
    assert runtime.pending_profile_id == "agf:common"
    client.async_get_activation_device_list.assert_not_awaited()


@pytest.mark.parametrize("retry_after", [None, "0", "7200", "force-recovery"])
async def test_grid_record_outage_preserves_healthy_status_readback(
    grid_profile_coordinator_factory, monkeypatch, retry_after
):
    def status_for(profile_id):
        return {
            "devices": [
                {
                    "serial_num": GATEWAY_SERIAL,
                    "selected_profile_id": profile_id,
                    "requested_profile_id": None,
                }
            ]
        }

    client = _FakeGridProfileClient()
    coordinator = grid_profile_coordinator_factory(serials=[], client=client)
    coordinator._battery_country_code = "AU"
    coordinator._battery_region = "VIC"
    _set_grid_profile_gateway_inventory(coordinator, GATEWAY_SERIAL)
    monkeypatch.setattr(
        coordinator.inventory_runtime,
        "gateway_phase_map_for_serial",
        lambda _serial: {"is_ensemble": True},
    )
    record = AsyncMock(
        side_effect=aiohttp.ClientResponseError(
            None,
            (),
            status=503,
            headers=(
                {"Retry-After": retry_after} if retry_after in {"0", "7200"} else None
            ),
        )
    )
    client.async_get_activation_record = record
    status = AsyncMock(
        side_effect=[
            status_for("agf:common"),
            {"devices": []},
            status_for("agf:export"),
            status_for("agf:export"),
            status_for("agf:common"),
            status_for("agf:common"),
        ]
    )
    client.async_get_activation_device_list = status
    runtime = GridProfileRuntime(coordinator)
    runtime._start_pending_refresh = Mock()
    await runtime.async_refresh(force=True)

    result = await runtime.async_apply_grid_profile("agf:export", region_code="VIC")

    assert result["cloud_apply_status"] == "accepted"
    assert runtime.pending_profile_id == "agf:export"
    if retry_after == "7200":
        status.assert_not_awaited()
        assert coordinator._endpoint_family_state(
            ACTIVATION_GRID_PROFILE_FAMILY
        ).cooldown_active
        return

    assert status.await_count == 2
    record_health = coordinator._endpoint_family_state(
        ACTIVATION_GRID_PROFILE_RECORD_FAMILY
    )
    assert record_health.cooldown_active
    assert runtime.gateway_targets == {}
    await runtime.async_refresh_device_status()
    record.assert_awaited_once()
    assert runtime.pending_profile_id is None
    status_health = coordinator._endpoint_family_state(ACTIVATION_GRID_PROFILE_FAMILY)
    status_health.next_retry_mono = 0.0
    await runtime.async_refresh(load_profiles=False)
    record.assert_awaited_once()

    result = await runtime.async_apply_grid_profile("agf:common", region_code="VIC")
    assert result["selected_profile_id"] == "agf:common"
    assert [request["profile_id"] for request in client.apply_requests] == [
        "agf:export",
        "agf:common",
    ]

    record.side_effect = None
    record.return_value = client.activation_record
    if retry_after != "force-recovery":
        record_health.next_retry_mono = 0.0
        status_health.next_retry_mono = 0.0
    await runtime.async_refresh(
        force=retry_after == "force-recovery", load_profiles=False
    )
    assert not record_health.cooldown_active
    assert record_health.consecutive_failures == 0


async def test_grid_record_outage_disallows_cached_secondary_after_status_recovery(
    grid_profile_coordinator_factory,
    monkeypatch,
):
    client = _FakeGridProfileClient()
    client.activation_record["envoys"].append(
        {"serial_num": REPLACEMENT_SERIAL, "ensemble_envoy": True}
    )
    coordinator = grid_profile_coordinator_factory(serials=[], client=client)
    _set_grid_profile_gateway_inventory(coordinator, GATEWAY_SERIAL, REPLACEMENT_SERIAL)
    monkeypatch.setattr(
        coordinator.inventory_runtime,
        "_gateway_phase_map",
        {GATEWAY_SERIAL: {"is_primary_gateway": True}},
    )
    runtime = GridProfileRuntime(coordinator)
    await runtime.async_refresh(force=True)
    client.async_get_activation_record = AsyncMock(
        side_effect=aiohttp.ClientResponseError(None, (), status=503)
    )
    client.async_get_activation_device_list = AsyncMock(return_value={"devices": []})
    await runtime.async_refresh(force=True, load_profiles=False)
    client.async_get_activation_device_list.return_value = {
        "devices": [{"serial_num": GATEWAY_SERIAL, "selected_profile_id": "agf:common"}]
    }
    await runtime.async_refresh_device_status(force=True)

    assert runtime.installer_access_confirmed
    assert REPLACEMENT_SERIAL in runtime.gateway_targets
    with pytest.raises(ServiceValidationError) as error:
        await runtime.async_apply_grid_profile(
            "agf:common", region_code="VIC", gateway_serial=REPLACEMENT_SERIAL
        )
    assert error.value.translation_key == "grid_profile_gateway_required"
    assert client.apply_requests == []


@pytest.mark.parametrize(
    "evidence", ["missing", "phase-map", "device-status", "conflict"]
)
async def test_grid_record_outage_requires_independent_primary_topology(evidence):
    client = _FakeGridProfileClient()
    client.activation_record["envoys"][0]["ensemble_envoy"] = False
    coordinator = _FakeCoordinator(client)
    coordinator.inventory_view = _FakeGridInventoryView(
        verified_primary_gateway_identity=lambda: (GATEWAY_SERIAL, False)
    )
    client.async_get_activation_device_list = AsyncMock(
        return_value={
            "devices": [{"serial_num": GATEWAY_SERIAL, "ensemble_envoy": False}]
        }
    )
    runtime = GridProfileRuntime(coordinator)
    await runtime.async_refresh(force=True)
    assert runtime.gateway_targets[GATEWAY_SERIAL].ensemble_envoy is False

    client.async_get_activation_record = AsyncMock(
        side_effect=aiohttp.ClientResponseError(None, (), status=503)
    )
    client.async_get_activation_device_list.return_value = {
        "devices": (
            [{"serial_num": GATEWAY_SERIAL, "ensemble_envoy": True}]
            if evidence in {"device-status", "conflict"}
            else []
        )
    }
    if evidence in {"phase-map", "conflict"}:
        coordinator.inventory_runtime = SimpleNamespace(
            gateway_phase_map_expired=False,
            gateway_phase_map_for_serial=lambda _serial: {
                "is_ensemble": evidence == "phase-map"
            },
        )
    await runtime.async_refresh(force=True, load_profiles=False)

    if evidence in {"missing", "conflict"}:
        with pytest.raises(ServiceValidationError) as error:
            await runtime.async_apply_grid_profile("agf:common", region_code="VIC")
        assert error.value.translation_key == "grid_profile_gateway_required"
        assert client.apply_requests == []
    else:
        result = await runtime.async_apply_grid_profile("agf:common", region_code="VIC")
        assert result["cloud_apply_status"] == "accepted"
        assert client.apply_requests[0]["ensemble_envoy"] is True


@pytest.mark.parametrize(
    "raw_ensemble, parsed", [(2, None), (-1, None), (0, False), (1, True)]
)
async def test_grid_outage_write_validates_raw_phase_map_flag(
    grid_profile_coordinator_factory, raw_ensemble, parsed
):
    client = _FakeGridProfileClient()
    client.async_get_activation_record = AsyncMock(
        side_effect=aiohttp.ClientResponseError(None, (), status=503)
    )
    client.async_get_activation_device_list = AsyncMock(
        return_value={"devices": [{"serial_num": GATEWAY_SERIAL, "ensemble_envoy": 2}]}
    )
    client.phase_map_multiple_envoy = AsyncMock(
        return_value={GATEWAY_SERIAL: {"isEnsemble": raw_ensemble}}
    )
    coordinator = grid_profile_coordinator_factory(serials=[], client=client)
    coordinator._battery_country_code = "AU"
    coordinator._battery_region = "VIC"
    _set_grid_profile_gateway_inventory(coordinator, GATEWAY_SERIAL)
    await coordinator.inventory_runtime._async_refresh_gateway_phase_map(force=True)
    runtime = GridProfileRuntime(coordinator)
    runtime._start_pending_refresh = Mock()
    await runtime.async_refresh(force=True)

    if parsed is None:
        with pytest.raises(ServiceValidationError) as error:
            await runtime.async_apply_grid_profile("agf:common", region_code="VIC")
        assert error.value.translation_key == "grid_profile_gateway_required"
        assert client.apply_requests == []
    else:
        result = await runtime.async_apply_grid_profile("agf:common", region_code="VIC")
        assert result["cloud_apply_status"] == "accepted"
        assert client.apply_requests[0]["ensemble_envoy"] is parsed


@pytest.mark.parametrize(
    "stale_source", ["inventory", "phase-map", "phase-only-identity", "both"]
)
@pytest.mark.parametrize("record_missing", [False, True])
async def test_grid_outage_does_not_write_with_expired_dashboard_evidence(
    grid_profile_coordinator_factory, monkeypatch, stale_source, record_missing
):
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(
        inventory_runtime, "time", SimpleNamespace(monotonic=lambda: clock.now)
    )
    unavailable = aiohttp.ClientResponseError(None, (), status=503)
    client = _FakeGridProfileClient()
    client.async_get_activation_record = AsyncMock(
        return_value={}, side_effect=None if record_missing else unavailable
    )
    client.async_get_activation_device_list = AsyncMock(side_effect=unavailable)
    client.devices_inventory = AsyncMock(
        return_value={
            "result": [
                {"type": "envoy", "devices": [{"serial_number": GATEWAY_SERIAL}]}
            ]
        }
    )
    client.phase_map_multiple_envoy = AsyncMock(
        return_value={GATEWAY_SERIAL: {"isEnsemble": True}}
    )
    coord = grid_profile_coordinator_factory(serials=[], client=client)
    coord._battery_country_code = "AU"
    coord._battery_region = "VIC"
    inventory = coord.inventory_runtime
    runtime = GridProfileRuntime(coord)
    await inventory._async_refresh_devices_inventory(force=True)
    await runtime.async_refresh(force=True)
    assert await runtime.async_load_profiles(region_code="VIC", force=True)
    runtime.set_staged_profile("agf:common")
    assert runtime.apply_available

    if stale_source in {"inventory", "both"}:
        client.devices_inventory.side_effect = unavailable
    if stale_source in {"phase-map", "phase-only-identity", "both"}:
        client.phase_map_multiple_envoy.side_effect = unavailable
        clock.now += GATEWAY_PHASE_MAP_CACHE_TTL
    else:
        clock.now += DEVICES_INVENTORY_CACHE_TTL
    await inventory._async_refresh_devices_inventory(force=True)
    if stale_source == "phase-only-identity":
        client.async_get_activation_device_list.side_effect = None
        client.async_get_activation_device_list.return_value = {
            "devices": [{"serial_num": GATEWAY_SERIAL, "ensemble_envoy": True}]
        }
        await runtime.async_refresh(force=True, load_profiles=False)

    assert not runtime.apply_available
    with pytest.raises(ServiceValidationError) as denied:
        await runtime.async_apply_staged()
    assert denied.value.translation_key == "grid_profile_gateway_required"
    assert client.apply_requests == []


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("scenario", ["sole", "competing-primary", "native-status"])
async def test_grid_outage_write_rejects_duplicate_phase_map_gateway_keys(
    grid_profile_coordinator_factory, scenario, reverse
):
    client = _FakeGridProfileClient()
    client.async_get_activation_record = AsyncMock(
        side_effect=aiohttp.ClientResponseError(None, (), status=503)
    )
    client.async_get_activation_device_list = AsyncMock(return_value={"devices": []})
    alias_row = {"isEnsemble": True}
    if scenario == "native-status":
        client.async_get_activation_device_list.return_value = {
            "devices": [{"serial_num": GATEWAY_SERIAL, "ensemble_envoy": True}]
        }
    else:
        alias_row["isPrimaryGateway"] = True
    phase_rows = [
        (GATEWAY_SERIAL, {"isEnsemble": False}),
        (f" {GATEWAY_SERIAL} ", alias_row),
    ]
    serials = [GATEWAY_SERIAL]
    if scenario == "competing-primary":
        phase_rows.append(
            (REPLACEMENT_SERIAL, {"isEnsemble": True, "isPrimaryGateway": True})
        )
        serials.append(REPLACEMENT_SERIAL)
    if reverse:
        phase_rows.reverse()
    client.phase_map_multiple_envoy = AsyncMock(return_value=dict(phase_rows))
    coordinator = grid_profile_coordinator_factory(serials=[], client=client)
    coordinator._battery_country_code = "AU"
    coordinator._battery_region = "VIC"
    _set_grid_profile_gateway_inventory(coordinator, *serials)
    await coordinator.inventory_runtime._async_refresh_gateway_phase_map(force=True)
    assert coordinator.inventory_view.verified_primary_gateway_identity() == (
        None,
        True,
    )
    runtime = GridProfileRuntime(coordinator)
    await runtime.async_refresh(force=True)

    with pytest.raises(ServiceValidationError) as error:
        await runtime.async_apply_grid_profile("agf:common", region_code="VIC")
    assert error.value.translation_key == "grid_profile_gateway_required"
    assert client.apply_requests == []


@pytest.mark.parametrize("read_endpoint", ["record", "status"])
async def test_grid_read_only_fallback_keeps_wrapped_provider_retry_after(
    grid_profile_coordinator_factory, read_endpoint
):
    provider_error = aiohttp.ClientResponseError(
        None, (), status=404, headers={"Retry-After": "7200"}
    )
    denial = ActivationAccessDenied("Legacy read denied")
    denial.__cause__ = provider_error
    client = _FakeGridProfileClient()
    client.settings_grid_profiles = [(GATEWAY_SERIAL, "Verified Settings label")]
    coordinator = grid_profile_coordinator_factory(serials=[], client=client)
    _set_grid_profile_gateway_inventory(coordinator, GATEWAY_SERIAL)
    runtime = GridProfileRuntime(coordinator)
    rejected = AsyncMock(side_effect=denial)

    if read_endpoint == "record":
        client.async_get_activation_record = rejected
        await runtime.async_refresh(force=True)
        assert client.activation_device_requests == 0
    else:
        client.async_get_activation_device_list = rejected
        await runtime.async_refresh_device_status(force=True)

    assert runtime.current_profile_display() == "Verified Settings label"
    health = coordinator._endpoint_family_state(ACTIVATION_GRID_PROFILE_FAMILY)
    assert health.cooldown_active
    assert (health.next_retry_utc - health.last_request_utc).total_seconds() == 7200
    await runtime.async_refresh_device_status()
    rejected.assert_awaited_once()


@pytest.mark.parametrize("conflict", ["aliases", "phase-map", "healthy-phase-map"])
async def test_grid_profile_readback_rejects_conflicting_ensemble(conflict):
    client = _FakeGridProfileClient()
    coordinator = _FakeCoordinator(client)
    coordinator.inventory_view = _FakeGridInventoryView(
        verified_primary_gateway_identity=lambda: (GATEWAY_SERIAL, False)
    )
    phase_ensemble = True
    if conflict != "aliases":
        coordinator.inventory_runtime = SimpleNamespace(
            gateway_phase_map_expired=False,
            gateway_phase_map_for_serial=lambda _serial: {
                "is_ensemble": phase_ensemble
            },
        )
    if conflict == "phase-map":
        coordinator.battery_country_code = "AU"
        coordinator.battery_region = "VIC"
        client.async_get_activation_record = AsyncMock(
            side_effect=aiohttp.ClientResponseError(None, (), status=503)
        )
    client.async_get_activation_device_list = AsyncMock(return_value={"devices": []})
    runtime = GridProfileRuntime(coordinator)
    await runtime.async_refresh(force=True)

    if conflict == "healthy-phase-map":
        phase_ensemble = False
        with pytest.raises(ServiceValidationError) as blocked:
            await runtime.async_apply_grid_profile("agf:common", region_code="VIC")
        assert blocked.value.translation_key == "grid_profile_gateway_required"
        assert client.apply_requests == []
        phase_ensemble = True

    result = await runtime.async_apply_grid_profile("agf:common", region_code="VIC")
    assert result["cloud_apply_status"] == "accepted"
    exact_status = {
        "serial_num": GATEWAY_SERIAL,
        "selected_profile_id": "agf:common",
        "requested_profile_id": None,
    }
    contradictory_status = {**exact_status, "ensemble_envoy": False}
    if conflict == "aliases":
        contradictory_status["ensembleEnvoy"] = True
    elif conflict == "healthy-phase-map":
        contradictory_status["ensemble_envoy"] = True
        phase_ensemble = False
    client.async_get_activation_device_list.return_value = {
        "devices": [contradictory_status]
    }
    await runtime.async_refresh_device_status(force=True)
    assert runtime.pending_profile_id == "agf:common"

    phase_ensemble = True
    client.async_get_activation_device_list.return_value = {
        "devices": [{**exact_status, "ensemble_envoy": True}]
    }
    await runtime.async_refresh_device_status(force=True)
    assert runtime.pending_profile_id is None
    assert len(client.apply_requests) == 1


async def test_grid_catalog_success_does_not_clear_device_cooldown(
    grid_profile_coordinator_factory,
):
    client = _FakeGridProfileClient()
    coordinator = grid_profile_coordinator_factory(serials=[], client=client)
    runtime = GridProfileRuntime(coordinator)
    await runtime.async_refresh(force=True)
    health = coordinator._endpoint_family_state("activation_grid_profile")
    client.async_get_activation_device_list = AsyncMock(
        side_effect=aiohttp.ClientResponseError(
            None, (), status=429, headers={"Retry-After": "600"}
        )
    )
    await runtime.async_refresh_device_status(force=True)
    original_deadline = health.next_retry_mono

    assert await runtime.async_load_profiles(region_code="VIC", force=True)
    assert health.cooldown_active
    assert health.next_retry_mono == original_deadline


@pytest.mark.parametrize("status", [429, 503])
async def test_grid_catalog_outage_does_not_block_pending_readback(
    grid_profile_coordinator_factory, status
):
    client = _FakeGridProfileClient()
    coordinator = grid_profile_coordinator_factory(serials=[], client=client)
    _set_grid_profile_gateway_inventory(coordinator, GATEWAY_SERIAL)
    runtime = GridProfileRuntime(coordinator)
    runtime._start_pending_refresh = Mock()
    await runtime.async_refresh(force=True)
    await runtime.async_apply_grid_profile("agf:export", region_code="VIC")
    assert runtime.pending_profile_id == "agf:export"

    catalog = AsyncMock(
        side_effect=aiohttp.ClientResponseError(None, (), status=status)
    )
    client.async_get_grid_profiles_filtered = catalog
    assert await runtime.async_load_profiles(region_code="VIC", force=True) == []
    assert coordinator._endpoint_family_state(
        ACTIVATION_GRID_PROFILE_CATALOG_FAMILY
    ).cooldown_active
    assert await runtime.async_load_profiles(region_code="VIC", force=True) == []
    catalog.assert_awaited_once()

    client.activation_devices_payload = {
        "devices": [
            {
                "serial_num": GATEWAY_SERIAL,
                "selected_profile_id": "agf:export",
                "requested_profile_id": None,
            }
        ]
    }
    await runtime.async_refresh_device_status()
    assert runtime.pending_profile_id is None


@pytest.mark.parametrize("refresh", ["status", "full", "settings-denied"])
async def test_grid_device_status_outage_without_matching_settings_is_unavailable(
    refresh,
):
    client = _FakeGridProfileClient()
    coordinator = _FakeCoordinator(client)
    coordinator.inventory_view = _FakeGridInventoryView(
        verified_primary_gateway_identity=lambda: (GATEWAY_SERIAL, False)
    )
    runtime = GridProfileRuntime(coordinator)
    await runtime.async_refresh(force=True)
    assert runtime.verified_primary_status_available

    client.async_get_activation_device_list = AsyncMock(
        side_effect=aiohttp.ClientResponseError(None, (), status=503)
    )
    if refresh == "settings-denied":
        client.async_prepare_activation_auth = AsyncMock(
            side_effect=ActivationAccessDenied("Settings denied")
        )
    if refresh != "status":
        await runtime.async_refresh(force=True, load_profiles=False)
    else:
        await runtime.async_refresh_device_status(force=True)

    assert not runtime.verified_primary_status_available
    assert not runtime.current_profile_available
    assert runtime.current_profile_display() is None
    assert runtime.browse_dict()["current_profile"] is None


async def test_grid_catalog_honors_retry_after_independent_of_legacy_status():
    client = _FakeGridProfileClient()
    runtime = GridProfileRuntime(_FakeCoordinator(client))
    await runtime.async_refresh(load_profiles=False)
    client.async_get_grid_profiles_filtered = AsyncMock(
        side_effect=aiohttp.ClientResponseError(
            None, (), status=429, headers={"Retry-After": "600"}
        )
    )

    assert await runtime.async_load_profiles(force=True) == []
    assert await runtime.async_load_profiles(force=True) == []
    client.async_get_grid_profiles_filtered.assert_awaited_once()
    assert runtime.installer_access_confirmed


@pytest.mark.parametrize("first_request_fails", [False, True])
async def test_overlapping_grid_catalog_cannot_erase_cooldown(
    grid_profile_coordinator_factory, first_request_fails
):
    client = _FakeGridProfileClient()
    coordinator = grid_profile_coordinator_factory(serials=[], client=client)
    runtime = GridProfileRuntime(coordinator)
    await runtime.async_refresh(force=True, load_profiles=False)
    started = asyncio.Event()
    release = asyncio.Event()

    async def fetch_catalog(*, commonly_used, **_kwargs):
        if not commonly_used:
            headers = {"Retry-After": "1200"} if first_request_fails else None
            raise aiohttp.ClientResponseError(None, (), status=503, headers=headers)
        started.set()
        await release.wait()
        if first_request_fails:
            raise aiohttp.ClientResponseError(
                None, (), status=503, headers={"Retry-After": "300"}
            )
        return client.common_profile_payload

    catalog = AsyncMock(side_effect=fetch_catalog)
    client.async_get_grid_profiles_filtered = catalog
    first = asyncio.create_task(
        runtime.async_load_profiles(region_code="VIC", force=True)
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        assert (
            await runtime.async_load_profiles(
                region_code="VIC", commonly_used=False, force=True
            )
            == []
        )
        deadline = runtime._catalog_retry_at
    finally:
        release.set()
        profiles = await first

    assert bool(profiles) is not first_request_fails
    assert runtime._catalog_retry_at == deadline
    assert coordinator._endpoint_family_state(
        ACTIVATION_GRID_PROFILE_CATALOG_FAMILY
    ).cooldown_active
    assert await runtime.async_load_profiles(region_code="VIC", force=True) == []
    assert catalog.await_count == 2


async def test_grid_catalog_rechecks_cooldown_after_awaiting_settings(
    grid_profile_coordinator_factory,
):
    client = _FakeGridProfileClient()
    coordinator = grid_profile_coordinator_factory(serials=[], client=client)
    runtime = GridProfileRuntime(coordinator)
    await runtime.async_refresh(force=True, load_profiles=False)
    waiting = asyncio.Event()
    release = asyncio.Event()

    async def prepare(**_kwargs):
        if not waiting.is_set():
            waiting.set()
            await release.wait()
        return True

    client.async_prepare_activation_auth = prepare
    catalog = AsyncMock(
        side_effect=aiohttp.ClientResponseError(
            None, (), status=429, headers={"Retry-After": "600"}
        )
    )
    client.async_get_grid_profiles_filtered = catalog
    queued = asyncio.create_task(
        runtime.async_load_profiles(region_code="VIC", force=True)
    )
    try:
        await asyncio.wait_for(waiting.wait(), timeout=2)
        assert (
            await runtime.async_load_profiles(
                region_code="VIC", commonly_used=False, force=True
            )
            == []
        )
    finally:
        release.set()
        assert await queued == []
    catalog.assert_awaited_once()


async def test_superseded_catalog_settings_cannot_expire_current_session():
    client = _FakeGridProfileClient()
    coordinator = _FakeCoordinator(client)
    runtime = GridProfileRuntime(coordinator)
    await runtime.async_refresh(force=True, load_profiles=False)
    waiting = asyncio.Event()
    release = asyncio.Event()

    async def prepare(**_kwargs):
        if not waiting.is_set():
            waiting.set()
            await release.wait()
            raise ActivationSessionExpired("Earlier Settings request was rejected")
        return True

    client.async_prepare_activation_auth = prepare
    catalog = AsyncMock(return_value=client.common_profile_payload)
    client.async_get_grid_profiles_filtered = catalog
    earlier = asyncio.create_task(
        runtime.async_load_profiles(region_code="VIC", force=True)
    )
    try:
        await asyncio.wait_for(waiting.wait(), timeout=2)
        assert await runtime.async_load_profiles(region_code="VIC", force=True)
    finally:
        release.set()
        assert await earlier == []
    catalog.assert_awaited_once()
    assert runtime.support_state == SUPPORT_CONFIRMED
    assert coordinator.failures == []


@pytest.mark.parametrize("late_rejection", [False, True])
async def test_older_grid_catalog_cannot_restore_a_removed_profile(late_rejection):
    client = _FakeGridProfileClient()
    coordinator = _FakeCoordinator(client)
    runtime = GridProfileRuntime(coordinator)
    await runtime.async_refresh(force=True, load_profiles=False)
    sent = asyncio.Event()
    release = asyncio.Event()

    async def catalog(**_kwargs):
        if not sent.is_set():
            sent.set()
            await release.wait()
            if late_rejection:
                raise ActivationSessionExpired("Earlier query was rejected")
            return client.common_profile_payload
        return {"grid_profiles": {}}

    client.async_get_grid_profiles_filtered = catalog
    earlier = asyncio.create_task(
        runtime.async_load_profiles(region_code="VIC", force=True)
    )
    try:
        await asyncio.wait_for(sent.wait(), timeout=2)
        assert await runtime.async_load_profiles(region_code="VIC", force=True) == []
    finally:
        release.set()
        assert await earlier == []

    assert runtime.profile_for_id_in_region("agf:common", "VIC") is None
    assert runtime.support_state == SUPPORT_CONFIRMED
    assert coordinator.failures == []


async def test_grid_catalog_session_failure_stops_catalog_reads():
    client = _FakeGridProfileClient()
    runtime = GridProfileRuntime(_FakeCoordinator(client))
    client.async_prepare_activation_auth = AsyncMock(
        side_effect=[True, ActivationSessionExpired("Expired")]
    )

    await runtime.async_refresh()
    assert runtime.support_state == SUPPORT_SESSION_EXPIRED
    assert await runtime.async_load_profiles() == []
    assert client.profile_requests == []


@pytest.mark.parametrize("refresh_full", [False, True])
async def test_late_grid_status_cannot_clear_newer_catalog_session_expiry(
    grid_profile_coordinator_factory, refresh_full
):
    client = _FakeGridProfileClient()
    coordinator = grid_profile_coordinator_factory(serials=[], client=client)
    _set_grid_profile_gateway_inventory(coordinator, GATEWAY_SERIAL)
    runtime = GridProfileRuntime(coordinator)
    await runtime.async_refresh(force=True, load_profiles=False)
    status = client.async_get_activation_device_list
    entered = asyncio.Event()
    release = asyncio.Event()

    async def slow_status():
        entered.set()
        await release.wait()
        return await status()

    client.async_get_activation_device_list = slow_status
    client.async_get_grid_profiles_filtered = AsyncMock(
        side_effect=ActivationSessionExpired("Settings session expired")
    )
    refresh = asyncio.create_task(
        runtime.async_refresh(force=True, load_profiles=False)
        if refresh_full
        else runtime.async_refresh_device_status(force=True)
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        entry = coordinator.config_entry
        with patch.object(type(entry), "async_start_reauth") as reauth:
            await runtime.async_load_profiles(region_code="VIC", force=True)
            reauth.assert_called_once_with(coordinator.hass)
        assert runtime.support_state == SUPPORT_SESSION_EXPIRED
    finally:
        release.set()
        await refresh

    assert runtime.support_state == SUPPORT_SESSION_EXPIRED
    assert not runtime.write_access_available
    assert coordinator._endpoint_family_state(
        ACTIVATION_GRID_PROFILE_FAMILY
    ).cooldown_active
    client.async_get_activation_device_list = status
    await runtime.async_refresh_device_status(force=True)
    assert runtime.support_state == SUPPORT_CONFIRMED


@pytest.mark.parametrize("step", ["full", "read-only", "fallback", "apply"])
async def test_superseded_grid_settings_preflight_leaves_current_state_intact(step):
    client = _FakeGridProfileClient()
    runtime = GridProfileRuntime(_FakeCoordinator(client))
    await runtime.async_refresh(force=True)
    superseded = EnlightenReadSuperseded()
    client.async_prepare_activation_auth = AsyncMock(side_effect=superseded)

    if step == "apply":
        with pytest.raises(ServiceValidationError) as blocked:
            await runtime.async_apply_grid_profile("agf:common", region_code="VIC")
        assert blocked.value.translation_key == "grid_profile_unavailable"
        assert client.apply_requests == []
    elif step == "fallback":
        client.async_prepare_activation_auth = AsyncMock(side_effect=[True, superseded])
        client.async_get_activation_device_list = AsyncMock(
            side_effect=aiohttp.ClientResponseError(None, (), status=503)
        )
        assert (
            await runtime.async_refresh_device_status(force=True)
        ).support_state == SUPPORT_UNAVAILABLE
    elif step == "read-only":
        runtime.support_state = SUPPORT_READ_ONLY
        runtime._device_status_denied_revision = 0
        assert (await runtime.async_refresh()).support_state == SUPPORT_READ_ONLY
    else:
        assert (
            await runtime.async_refresh(force=True)
        ).support_state == SUPPORT_CONFIRMED


async def test_grid_region_discovery_cannot_overwrite_newer_session_failure(
    monkeypatch,
):
    client = _FakeGridProfileClient()
    runtime = GridProfileRuntime(_FakeCoordinator(client))

    async def update_region_context():
        runtime._record_activation_failure(ActivationSessionExpired("Session expired"))

    monkeypatch.setattr(runtime, "_async_update_region_context", update_region_context)
    result = await runtime.async_refresh(force=True, load_profiles=False)

    assert result.support_state == SUPPORT_SESSION_EXPIRED
    assert not runtime.write_access_available


@pytest.mark.parametrize("full_refresh", [False, True])
async def test_late_grid_status_preserves_newer_primary_cooldown(full_refresh):
    client = _FakeGridProfileClient()
    coordinator = _FakeCoordinator(client)
    runtime = GridProfileRuntime(coordinator)
    await runtime.async_refresh(force=True, load_profiles=False)
    status = client.async_get_activation_device_list
    failure = aiohttp.ClientResponseError(None, (), status=429)

    async def status_after_cooldown():
        runtime._note_activation_failure(ACTIVATION_GRID_PROFILE_FAMILY, failure)
        return await status()

    client.async_get_activation_device_list = status_after_cooldown
    earlier_successes = len(coordinator.successes)
    if full_refresh:
        await runtime.async_refresh(force=True, load_profiles=False)
    else:
        await runtime.async_refresh_device_status(force=True)

    assert runtime.support_state == SUPPORT_CONFIRMED
    assert coordinator.failures[-1] == (ACTIVATION_GRID_PROFILE_FAMILY, failure)
    assert len(coordinator.successes) == earlier_successes


@pytest.mark.parametrize("outcome", ["cancelled", "timeout", "retired-after-dispatch"])
async def test_grid_pending_tracks_only_attempts_that_could_reach_enphase(outcome):
    client = _FakeGridProfileClient()
    coordinator = _FakeCoordinator(client)
    runtime = GridProfileRuntime(coordinator)
    await runtime.async_refresh(force=True)

    async def submit(*, before_write, **_kwargs):
        if outcome == "cancelled":
            raise asyncio.CancelledError
        if outcome == "retired-after-dispatch":
            before_write()
            coordinator.runtime_active = False
        raise TimeoutError

    client.async_apply_grid_profile = submit
    if outcome == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            await runtime.async_apply_grid_profile("agf:common", region_code="VIC")
    else:
        with pytest.raises(ServiceValidationError) as error:
            await runtime.async_apply_grid_profile("agf:common", region_code="VIC")
        assert error.value.translation_key == (
            "control_change_pending"
            if outcome == "retired-after-dispatch"
            else "grid_profile_apply_failed"
        )
    assert runtime.pending_profile_id == (
        "agf:common" if outcome == "retired-after-dispatch" else None
    )


@pytest.mark.parametrize("rejected", [False, True])
async def test_grid_config_entry_reload_preserves_dispatched_intent(
    grid_profile_coordinator_factory,
    monkeypatch,
    rejected,
):
    from custom_components.enphase_ev import async_remove_entry

    first_client = _FakeGridProfileClient()
    first = grid_profile_coordinator_factory(serials=[], client=first_client)
    _set_grid_profile_gateway_inventory(first, GATEWAY_SERIAL)
    original = GridProfileRuntime(first)
    first.grid_profile_runtime = original
    await original.async_refresh(force=True)
    sent = asyncio.Event()
    receive = asyncio.Event()

    async def submit(*, before_write, **_kwargs):
        before_write()
        sent.set()
        await receive.wait()
        if rejected:
            raise aiohttp.ClientResponseError(None, (), status=400)
        raise TimeoutError

    first_client.async_apply_grid_profile = AsyncMock(side_effect=submit)
    active_apply = asyncio.create_task(
        original.async_apply_grid_profile("agf:export", region_code="VIC")
    )
    replacement_apply = None
    try:
        await asyncio.wait_for(sent.wait(), timeout=2)
        first.mark_runtime_stopped()
        replacement_client = _FakeGridProfileClient()
        second = grid_profile_coordinator_factory(serials=[], client=replacement_client)
        second.config_entry = first.config_entry
        _set_grid_profile_gateway_inventory(second, GATEWAY_SERIAL)
        replacement = GridProfileRuntime(second)
        second.grid_profile_runtime = replacement
        assert replacement.pending_profile_id == "agf:export"
        replacement_client.activation_devices_payload = {
            "devices": [
                {
                    "serial_num": GATEWAY_SERIAL,
                    "selected_profile_id": "agf:export",
                    "requested_profile_id": None,
                }
            ]
        }
        await replacement.async_refresh(force=True, load_profiles=False)
        assert replacement.pending_profile_id == "agf:export"
        await replacement.async_load_profiles(region_code="VIC", force=True)
        replacement.set_staged_profile("agf:common")
        publish = Mock(wraps=second.publish_runtime_state_update)
        monkeypatch.setattr(second, "publish_runtime_state_update", publish)
        if not rejected:
            replacement_apply = asyncio.create_task(
                replacement.async_apply_grid_profile("agf:common", region_code="VIC")
            )
            await asyncio.sleep(0)
            assert not replacement_apply.done()
    finally:
        receive.set()
        with pytest.raises(ServiceValidationError) as uncertain:
            await active_apply
        assert uncertain.value.translation_key == (
            "grid_profile_apply_failed" if rejected else "control_change_pending"
        )

    if rejected:
        assert replacement.pending_profile_id is None
        publish.assert_any_call("grid_profile")
        await replacement.async_refresh(force=True)
        assert replacement.apply_gateway_serial == GATEWAY_SERIAL
        await replacement.async_load_profiles(
            region_code="VIC", commonly_used=False, force=True
        )
        replacement.set_staged_profile("agf:common")
        assert replacement.apply_available
        return

    assert replacement_apply is not None
    with pytest.raises(ServiceValidationError) as pending:
        await replacement_apply
    assert pending.value.translation_key == "control_change_pending"
    assert replacement_client.apply_requests == []
    first_client.async_apply_grid_profile.assert_awaited_once()

    replacement_client.activation_devices_payload = {
        "devices": [
            {
                "serial_num": GATEWAY_SERIAL,
                "selected_profile_id": "agf:export",
                "requested_profile_id": None,
            }
        ]
    }
    await replacement.async_refresh(force=True, load_profiles=False)
    assert replacement.pending_profile_id is None
    assert original.pending_profile_id is None
    other = grid_profile_coordinator_factory(
        serials=[], client=_FakeGridProfileClient()
    )
    GridProfileRuntime(other)
    await async_remove_entry(first.hass, first.config_entry)


async def test_grid_config_entry_reload_keeps_provider_write_deadline(
    grid_profile_coordinator_factory,
):
    client = _FakeGridProfileClient()
    original_host = grid_profile_coordinator_factory(serials=[], client=client)
    _set_grid_profile_gateway_inventory(original_host, GATEWAY_SERIAL)
    original = GridProfileRuntime(original_host)
    await original.async_refresh(force=True)

    async def submit(*, before_write, **_kwargs):
        before_write()
        raise aiohttp.ClientResponseError(
            None, (), status=429, headers={"Retry-After": "600"}
        )

    send = AsyncMock(side_effect=submit)
    client.async_apply_grid_profile = send
    with pytest.raises(ServiceValidationError):
        await original.async_apply_grid_profile("agf:common", region_code="VIC")
    assert original.pending_profile_id is None

    new_client = _FakeGridProfileClient()
    new_host = grid_profile_coordinator_factory(serials=[], client=new_client)
    new_host.config_entry = original_host.config_entry
    replacement = GridProfileRuntime(new_host)
    assert original.write_retry_active
    assert replacement.write_retry_active
    with pytest.raises(ServiceValidationError) as waiting:
        await replacement.async_apply_grid_profile("agf:common", region_code="VIC")
    assert waiting.value.translation_key == "grid_profile_apply_failed"
    send.assert_awaited_once()
    assert new_client.apply_requests == []


@pytest.mark.parametrize("reloaded", ["pending", "expired", "confirmed", "retired"])
async def test_reloaded_grid_status_expires_without_releasing_the_write_intent(
    grid_profile_coordinator_factory, monkeypatch, reloaded
):
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(
        grid_profile_runtime, "time", SimpleNamespace(monotonic=lambda: clock.now)
    )
    cancel = Mock()
    schedule = Mock(return_value=cancel)
    monkeypatch.setattr(grid_profile_runtime, "async_call_later", schedule)
    first = grid_profile_coordinator_factory(
        serials=[], client=_FakeGridProfileClient()
    )
    _set_grid_profile_gateway_inventory(first, GATEWAY_SERIAL)
    original = GridProfileRuntime(first)
    first.grid_profile_runtime = original
    original._start_pending_refresh = Mock()
    await original.async_refresh(force=True)
    result = await original.async_apply_grid_profile("agf:export", region_code="VIC")
    assert result["cloud_apply_status"] == "accepted"
    original.cancel_pending_refresh()
    first.mark_runtime_stopped()

    clock.now = CONFIRMATION_WINDOW_S if reloaded == "expired" else 10.0
    second = grid_profile_coordinator_factory(
        serials=[], client=_FakeGridProfileClient()
    )
    second.config_entry = first.config_entry
    _set_grid_profile_gateway_inventory(second, GATEWAY_SERIAL)
    replacement = GridProfileRuntime(second)
    second.grid_profile_runtime = replacement
    sensor = EnphaseDeviceUpdateStatusSensor(second, "envoy")
    if reloaded == "expired":
        schedule.assert_not_called()
    else:
        schedule.assert_called_once()
        assert sensor.native_value == "pending"
        _, remaining, publish_status = schedule.call_args.args
        assert remaining == CONFIRMATION_WINDOW_S - 10
        if reloaded == "confirmed":
            second.client.activation_devices_payload = {
                "devices": [
                    {
                        "serial_num": GATEWAY_SERIAL,
                        "selected_profile_id": "agf:export",
                        "requested_profile_id": None,
                    }
                ]
            }
            await replacement.async_refresh(force=True, load_profiles=False)
            assert replacement.pending_profile_id is None
            assert sensor.native_value == "idle"
        elif reloaded == "retired":
            second.mark_runtime_stopped()
        clock.now += remaining
        with patch.object(second, "publish_runtime_state_update") as publish:
            publish_status(None)
            if reloaded != "pending":
                publish.assert_not_called()
                return
            publish.assert_called_once_with("grid_profile")

    assert sensor.native_value == "unconfirmed"
    assert replacement.pending_profile_id == "agf:export"
    with pytest.raises(ServiceValidationError) as pending:
        await replacement.async_apply_grid_profile("agf:common", region_code="VIC")
    assert pending.value.translation_key == "control_change_pending"
    assert not second.client.apply_requests


async def test_grid_reference_cooldown_does_not_block_forced_device_status():
    client = _FakeGridProfileClient()
    runtime = GridProfileRuntime(_FakeCoordinator(client))
    await runtime.async_refresh(force=True, load_profiles=False)
    client.async_get_activation_reference_data = AsyncMock(
        side_effect=ActivationReadDeferred("reference retry")
    )
    client.async_get_activation_device_list = AsyncMock(
        wraps=client.async_get_activation_device_list
    )

    await runtime.async_refresh(force=True, load_profiles=False)

    assert runtime.installer_access_confirmed
    assert runtime.regions
    client.async_get_activation_device_list.assert_awaited_once()


@pytest.mark.parametrize(
    ("status", "retry_after"),
    [(429, "600"), (503, "600"), (429, None), (403, None), (503, None)],
)
@pytest.mark.parametrize(
    "legacy", ["healthy", "record-failed", "record-denied", "settings-denied"]
)
async def test_grid_reference_throttle_keeps_pending_device_readback_available(
    grid_profile_coordinator_factory, status, retry_after, legacy
):
    client = _FakeGridProfileClient()
    coordinator = grid_profile_coordinator_factory(serials=[], client=client)
    _set_grid_profile_gateway_inventory(coordinator, GATEWAY_SERIAL)
    runtime = GridProfileRuntime(coordinator)
    coordinator.grid_profile_runtime = runtime
    runtime._start_pending_refresh = Mock()
    await runtime.async_refresh(force=True)
    await runtime.async_apply_grid_profile("agf:export", region_code="VIC")
    client.async_get_activation_reference_data = AsyncMock(
        side_effect=aiohttp.ClientResponseError(
            None,
            (),
            status=status,
            headers={"Retry-After": retry_after} if retry_after is not None else None,
        )
    )
    if legacy != "healthy":
        record_failure = (
            ActivationAccessDenied("Legacy record access denied")
            if legacy == "record-denied"
            else aiohttp.ClientResponseError(None, (), status=503)
        )
        client.async_get_activation_record = AsyncMock(side_effect=record_failure)
    if legacy == "settings-denied":
        client.async_prepare_activation_auth = AsyncMock(
            side_effect=ActivationAccessDenied("Settings access denied")
        )

    await runtime.async_refresh(force=True, load_profiles=False)

    assert (
        runtime.support_state
        == {
            "healthy": SUPPORT_CONFIRMED,
            "record-failed": SUPPORT_UNAVAILABLE,
            "record-denied": SUPPORT_DENIED,
            "settings-denied": SUPPORT_UNAVAILABLE,
        }[legacy]
    )
    assert runtime.pending_profile_id == "agf:export"
    client.activation_devices_payload = {
        "devices": [
            {
                "serial_num": GATEWAY_SERIAL,
                "selected_profile_id": "agf:export",
                "requested_profile_id": None,
            }
        ]
    }

    await runtime.async_refresh_device_status()

    assert runtime.pending_profile_id is None
    assert (
        coordinator.control_updates.updates["grid_profile", None].status == "confirmed"
    )


@pytest.mark.parametrize(
    ("endpoint", "status", "retry_after", "full_refresh"),
    [
        ("settings", 429, "600", False),
        ("settings", 503, "600", True),
        ("record", 429, None, True),
        ("record", 429, "0", True),
    ],
)
async def test_grid_throttle_without_legacy_deadline_keeps_pending_readback_available(
    grid_profile_coordinator_factory, endpoint, status, retry_after, full_refresh
):
    client = _FakeGridProfileClient()
    coord = grid_profile_coordinator_factory(serials=[], client=client)
    _set_grid_profile_gateway_inventory(coord, GATEWAY_SERIAL)
    runtime = GridProfileRuntime(coord)
    coord.grid_profile_runtime = runtime
    runtime._start_pending_refresh = Mock()
    await runtime.async_refresh(force=True)
    await runtime.async_apply_grid_profile("agf:export", region_code="VIC")
    response = aiohttp.ClientResponseError(
        None,
        (),
        status=status,
        headers={"Retry-After": retry_after} if retry_after is not None else None,
    )
    if endpoint == "settings":
        client.async_prepare_activation_auth = AsyncMock(
            side_effect=ActivationSettingsRetryError(response)
        )
    else:
        client.async_get_activation_record = AsyncMock(side_effect=response)
    client.activation_devices_payload = {
        "devices": [
            {
                "serial_num": GATEWAY_SERIAL,
                "selected_profile_id": "agf:export",
                "requested_profile_id": None,
            }
        ]
    }

    if full_refresh:
        await runtime.async_refresh(force=True, load_profiles=False)
    else:
        await runtime.async_refresh_device_status()

    assert runtime.pending_profile_id is None
    assert coord.control_updates.updates["grid_profile", None].status == "confirmed"
    assert not coord._endpoint_family_state(
        ACTIVATION_GRID_PROFILE_FAMILY
    ).cooldown_active
    if endpoint == "record":
        assert coord._endpoint_family_state(
            ACTIVATION_GRID_PROFILE_RECORD_FAMILY
        ).cooldown_active


async def test_grid_status_denial_invalidates_previous_verified_display(
    grid_profile_coordinator_factory,
):
    client = _FakeGridProfileClient()
    coord = grid_profile_coordinator_factory(serials=[], client=client)
    _set_grid_profile_gateway_inventory(coord, GATEWAY_SERIAL)
    runtime = GridProfileRuntime(coord)
    await runtime.async_refresh(force=True, load_profiles=False)
    assert runtime.verified_primary_status_available
    assert runtime.current_profile_available

    client.async_get_activation_device_list = AsyncMock(
        side_effect=aiohttp.ClientResponseError(None, (), status=403)
    )
    await runtime.async_refresh_device_status(force=True)

    assert runtime.support_state == SUPPORT_DENIED
    assert not runtime.verified_primary_status_available
    assert not runtime.current_profile_available


async def test_record_only_denial_does_not_keep_grid_profile_in_settings_only_mode():
    client = _FakeGridProfileClient()
    client.settings_grid_profiles = [(GATEWAY_SERIAL, "Settings profile")]
    client.activation_devices_payload = {"devices": []}
    client.async_get_activation_record = AsyncMock(
        side_effect=ActivationAccessDenied("Legacy record access denied")
    )
    coord = _FakeCoordinator(client)
    coord.inventory_view = _FakeGridInventoryView(
        verified_primary_gateway_identity=lambda: (GATEWAY_SERIAL, False)
    )
    runtime = GridProfileRuntime(coord)
    await runtime.async_refresh(force=True, load_profiles=False)
    assert runtime.support_state == SUPPORT_READ_ONLY
    assert runtime.current_profile_display() == "Settings profile"
    client.activation_devices_payload = {
        "devices": [{"serial_num": GATEWAY_SERIAL, "selected_profile_id": "agf:export"}]
    }

    await runtime.async_refresh()

    assert client.activation_device_requests == 2
    assert runtime.current_profile_attributes()["profile_id"] == "agf:export"


@pytest.mark.parametrize(
    "changed_evidence", ["empty-status", "no-ensemble", "replacement"]
)
async def test_grid_partial_record_requires_current_device_ensemble(changed_evidence):
    client = _FakeGridProfileClient()
    client.activation_record = {}
    client.activation_devices_payload = {
        "devices": [{"serial_num": GATEWAY_SERIAL, "ensemble_envoy": True}]
    }
    coord = _FakeCoordinator(client)
    coord.battery_country_code = "AU"
    coord.battery_region = "VIC"
    coord.inventory_view = _FakeGridInventoryView(
        verified_primary_gateway_identity=lambda: (GATEWAY_SERIAL, False)
    )
    runtime = GridProfileRuntime(coord)
    await runtime.async_refresh(force=True)
    runtime.set_staged_profile("agf:common")
    assert runtime.apply_available
    if changed_evidence == "replacement":
        coord.inventory_view.verified_primary_fallback_gateway_identity = lambda: (
            REPLACEMENT_SERIAL,
            False,
        )
    else:
        client.activation_devices_payload = {
            "devices": (
                [{"serial_num": GATEWAY_SERIAL}]
                if changed_evidence == "no-ensemble"
                else []
            )
        }

    await runtime.async_refresh_device_status(force=True)

    assert not runtime.apply_available
    with pytest.raises(ServiceValidationError) as blocked:
        await runtime.async_apply_staged()
    assert blocked.value.translation_key == "grid_profile_gateway_required"
    assert not client.apply_requests


async def test_grid_cold_reference_stall_allows_status_and_future_steady_poll(
    grid_profile_coordinator_factory,
):
    client = _FakeGridProfileClient()
    coord = grid_profile_coordinator_factory(serials=[], client=client)
    _set_grid_profile_gateway_inventory(coord, GATEWAY_SERIAL)
    runtime = GridProfileRuntime(coord)
    coord.grid_profile_runtime = runtime
    reference = client.async_get_activation_reference_data
    stalled = asyncio.Event()

    async def wait_for_reference():
        stalled.set()
        await asyncio.Future()

    client.async_get_activation_reference_data = wait_for_reference
    startup = asyncio.create_task(runtime.async_refresh(force=True))
    try:
        await asyncio.wait_for(stalled.wait(), timeout=5)
        assert client.activation_device_requests == 1
        assert runtime.current_profile_available
    finally:
        startup.cancel()
        with pytest.raises(asyncio.CancelledError):
            await startup
    client.async_get_activation_reference_data = reference
    coord._endpoint_family_state(ACTIVATION_GRID_PROFILE_FAMILY).next_retry_mono = 0.0
    coord._schedule_grid_profile_metadata_refresh(SimpleNamespace(first_refresh=False))
    assert coord._grid_profile_metadata_task is not None
    await coord._grid_profile_metadata_task
    assert client.activation_device_requests == 2
    assert runtime.support_state == SUPPORT_CONFIRMED


async def test_grid_stalled_reference_does_not_delay_settings_fallback(
    grid_profile_coordinator_factory,
):
    client = _FakeGridProfileClient()
    client.settings_grid_profiles = [(GATEWAY_SERIAL, "Settings profile")]
    client.async_get_activation_device_list = AsyncMock(
        side_effect=aiohttp.ClientResponseError(None, (), status=503)
    )
    coord = grid_profile_coordinator_factory(serials=[], client=client)
    _set_grid_profile_gateway_inventory(coord, GATEWAY_SERIAL)
    runtime = GridProfileRuntime(coord)
    started = asyncio.Event()

    async def stall():
        started.set()
        await asyncio.Future()

    client.async_get_activation_reference_data = stall
    refresh = asyncio.create_task(
        runtime.async_refresh(force=True, load_profiles=False)
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        assert runtime.support_state == SUPPORT_UNAVAILABLE
        assert runtime.current_profile_display() == "Settings profile"
        assert (
            coord._endpoint_family_state(ACTIVATION_GRID_PROFILE_FAMILY).last_status
            == 503
        )
    finally:
        refresh.cancel()
        with pytest.raises(asyncio.CancelledError):
            await refresh


@pytest.mark.parametrize("full_refresh", [False, True])
async def test_late_grid_settings_fallback_does_not_replace_verified_readback(
    grid_profile_coordinator_factory, full_refresh
):
    client = _FakeGridProfileClient()
    client.settings_grid_profiles = [(GATEWAY_SERIAL, "Old Settings profile")]
    coord = grid_profile_coordinator_factory(serials=[], client=client)
    _set_grid_profile_gateway_inventory(coord, GATEWAY_SERIAL)
    runtime = GridProfileRuntime(coord)
    coord.grid_profile_runtime = runtime
    runtime._start_pending_refresh = Mock()
    await runtime.async_refresh(force=True)
    await runtime.async_apply_grid_profile("agf:export", region_code="VIC")
    coord._endpoint_family_state(ACTIVATION_GRID_PROFILE_FAMILY).next_retry_mono = 0.0
    device_read = AsyncMock(
        side_effect=aiohttp.ClientResponseError(None, (), status=503)
    )
    client.async_get_activation_device_list = device_read
    started = asyncio.Event()
    release = asyncio.Event()
    transport = EnphaseEVClient(None, "123", "fixture", None)
    transport._activation_token = "original.header.signature"
    obsolete_settings = (
        f"<div><h4>Gateway - {GATEWAY_SERIAL}</h4>Grid Profile: Obsolete profile"
        ' <button>Change</button></div><iframe src="/app/activation_ui/'
        '?token=obsolete.header.signature&amp;siteid=123"></iframe>'
    )

    async def delayed_text(*_args, **_kwargs):
        started.set()
        await release.wait()
        return obsolete_settings

    transport._text = delayed_text

    async def prepare(*, force=False):
        return (
            await transport.async_prepare_activation_auth(force=True) if force else True
        )

    client.async_prepare_activation_auth = prepare
    earlier = asyncio.create_task(
        runtime.async_refresh(load_profiles=False)
        if full_refresh
        else runtime.async_refresh_device_status(force=True)
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        device_read.side_effect = None
        device_read.return_value = {
            "devices": [
                {
                    "serial_num": GATEWAY_SERIAL,
                    "selected_profile_id": "agf:export",
                    "requested_profile_id": None,
                }
            ]
        }
        await asyncio.wait_for(
            runtime.async_refresh_device_status(force=True), timeout=5
        )
        assert runtime.pending_profile_id is None
        assert runtime.current_profile_attributes()["profile_id"] == "agf:export"
    finally:
        release.set()
        await earlier

    assert not runtime.settings_fallback_available
    assert runtime.current_profile_attributes()["profile_id"] == "agf:export"
    assert transport._activation_token == "original.header.signature"
    assert transport.activation_auth_revision == 0
    assert transport.activation_settings_grid_profiles() == []


@pytest.mark.parametrize("status", [403, 503])
async def test_grid_write_acknowledgement_does_not_await_settings(status):
    client = _FakeGridProfileClient()
    coordinator = _FakeCoordinator(client)
    runtime = GridProfileRuntime(coordinator)
    await runtime.async_refresh(force=True)
    transport = EnphaseEVClient(None, "123", "fixture", None)
    transport._activation_token = "active.header.signature"
    transport._json = AsyncMock(
        side_effect=aiohttp.ClientResponseError(None, (), status=status)
    )
    client.async_get_activation_device_list = transport.async_get_activation_device_list
    forced_settings = asyncio.Event()

    async def prepare(*, force=False):
        if force:
            forced_settings.set()
            await asyncio.Future()
        return True

    client.async_prepare_activation_auth = prepare
    transport.async_prepare_activation_auth = prepare
    result = await asyncio.wait_for(
        runtime.async_apply_grid_profile("agf:export", region_code="VIC"), timeout=5
    )
    assert result["cloud_apply_status"] == "accepted"
    assert runtime.pending_profile_id == "agf:export"
    assert not forced_settings.is_set()
    with pytest.raises(ServiceValidationError) as blocked:
        await runtime.async_apply_grid_profile("agf:common", region_code="VIC")
    assert blocked.value.translation_key == "control_change_pending"


async def test_grid_write_acknowledgement_does_not_wait_for_queued_native_status():
    client = _FakeGridProfileClient()
    runtime = GridProfileRuntime(_FakeCoordinator(client))
    await runtime.async_refresh(force=True)
    put_sent = asyncio.Event()
    release_put = asyncio.Event()
    status_started = asyncio.Event()
    release_status = asyncio.Event()

    async def apply(*, before_write, **_kwargs):
        before_write()
        put_sent.set()
        await release_put.wait()
        return {"accepted": True}

    async def status():
        status_started.set()
        await release_status.wait()
        return {"devices": []}

    client.async_apply_grid_profile = apply
    client.async_get_activation_device_list = status
    writer = asyncio.create_task(
        runtime.async_apply_grid_profile("agf:export", region_code="VIC")
    )
    reader = None
    try:
        await asyncio.wait_for(put_sent.wait(), timeout=5)
        reader = asyncio.create_task(runtime.async_refresh_device_status(force=True))
        await asyncio.sleep(0)
        release_put.set()
        await asyncio.wait_for(status_started.wait(), timeout=5)
        result = await asyncio.wait_for(writer, timeout=5)
        assert result["cloud_apply_status"] == "accepted"
        assert not reader.done()
    finally:
        release_put.set()
        release_status.set()
        if reader is not None:
            await reader
        await writer


async def test_grid_record_transport_failure_uses_only_record_health(
    grid_profile_coordinator_factory,
):
    client = _FakeGridProfileClient()
    coord = grid_profile_coordinator_factory(serials=[], client=client)
    _set_grid_profile_gateway_inventory(coord, GATEWAY_SERIAL)
    runtime = GridProfileRuntime(coord)
    await runtime.async_refresh(force=True, load_profiles=False)
    client.async_get_activation_record = AsyncMock(
        side_effect=aiohttp.ClientConnectionError("Record temporarily unavailable")
    )

    await runtime.async_refresh(force=True, load_profiles=False)

    assert runtime.current_profile_available
    assert coord._endpoint_family_state(
        ACTIVATION_GRID_PROFILE_RECORD_FAMILY
    ).cooldown_active
    assert not coord._endpoint_family_state(
        ACTIVATION_GRID_PROFILE_FAMILY
    ).cooldown_active


@pytest.mark.parametrize(
    "optional_endpoint", ["settings", "record", "reference", "catalog"]
)
async def test_grid_pending_readback_continues_while_optional_discovery_is_stalled(
    grid_profile_coordinator_factory, optional_endpoint
):
    client = _FakeGridProfileClient()
    coord = grid_profile_coordinator_factory(serials=[], client=client)
    _set_grid_profile_gateway_inventory(coord, GATEWAY_SERIAL)
    runtime = GridProfileRuntime(coord)
    coord.grid_profile_runtime = runtime
    runtime._start_pending_refresh = Mock()
    await runtime.async_refresh(force=True)
    await runtime.async_apply_grid_profile("agf:export", region_code="VIC")
    started = asyncio.Event()
    release = asyncio.Event()
    methods = {
        "settings": "async_prepare_activation_auth",
        "record": "async_get_activation_record",
        "reference": "async_get_activation_reference_data",
        "catalog": "async_get_grid_profiles_filtered",
    }
    responses = {
        "settings": True,
        "record": client.activation_record,
        "reference": client.reference_payload,
        "catalog": client.common_profile_payload,
    }

    async def stall(**_kwargs):
        started.set()
        await release.wait()
        return responses[optional_endpoint]

    setattr(client, methods[optional_endpoint], stall)
    refresh = asyncio.create_task(runtime.async_refresh(force=True))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        assert runtime.pending_profile_id == "agf:export"
        client.activation_devices_payload = {
            "devices": [
                {
                    "serial_num": GATEWAY_SERIAL,
                    "selected_profile_id": "agf:export",
                    "requested_profile_id": None,
                }
            ]
        }
        await asyncio.wait_for(runtime.async_refresh_device_status(), timeout=5)
        assert runtime.pending_profile_id is None
        assert not refresh.done()
    finally:
        release.set()
        await refresh


@pytest.mark.parametrize("returns_without_dispatch", [False, True])
async def test_grid_transport_requires_dispatch_before_recording_intent(
    returns_without_dispatch,
):
    client = _FakeGridProfileClient()
    runtime = GridProfileRuntime(_FakeCoordinator(client))
    await runtime.async_refresh(force=True)
    client.async_apply_grid_profile = AsyncMock(
        return_value={},
        side_effect=(
            None
            if returns_without_dispatch
            else OptionalEndpointUnavailable("No authenticated write endpoint")
        ),
    )

    with pytest.raises(ServiceValidationError) as error:
        await runtime.async_apply_grid_profile("agf:export", region_code="VIC")

    assert error.value.translation_key == "grid_profile_apply_failed"
    assert runtime.pending_profile_id is None


@pytest.mark.parametrize(
    "transport_state", ["ready", "cadence", "cooldown", "jwt-401", "jwt-403"]
)
async def test_grid_steady_poll_resumes_pending_readback_after_reload_deferment(
    grid_profile_coordinator_factory, monkeypatch, loopback_sockets, transport_state
):
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from custom_components.enphase_ev.api_client import activation_surface

    first = grid_profile_coordinator_factory(
        serials=[], client=_FakeGridProfileClient()
    )
    _set_grid_profile_gateway_inventory(first, GATEWAY_SERIAL)
    original = GridProfileRuntime(first)
    first.grid_profile_runtime = original
    original._start_pending_refresh = Mock()
    await original.async_refresh(force=True)
    await original.async_apply_grid_profile("agf:export", region_code="VIC")
    first.mark_runtime_stopped()

    client = _FakeGridProfileClient()
    second = grid_profile_coordinator_factory(serials=[], client=client)
    second.config_entry = first.config_entry
    _set_grid_profile_gateway_inventory(second, GATEWAY_SERIAL)
    replacement = GridProfileRuntime(second)
    second.grid_profile_runtime = replacement
    client.activation_devices_payload = {
        "devices": [
            {
                "serial_num": GATEWAY_SERIAL,
                "selected_profile_id": "agf:export",
                "requested_profile_id": None,
            }
        ]
    }
    client.async_get_activation_record = AsyncMock(
        side_effect=AssertionError("optional record")
    )
    client.async_prepare_activation_auth = AsyncMock(
        side_effect=AssertionError("optional Settings")
    )
    if transport_state == "cadence":
        health = second._endpoint_family_state(ACTIVATION_GRID_PROFILE_FAMILY)
        health.next_retry_mono = float("inf")
        await second.async_refresh_grid_profile_metadata()
        assert client.activation_device_requests == 0
        assert replacement.pending_profile_id == "agf:export"
        health.next_retry_mono = 0.0
    elif transport_state == "cooldown":
        read = client.async_get_activation_device_list
        client.async_get_activation_device_list = AsyncMock(
            side_effect=ActivationReadDeferred()
        )
        await second.async_refresh_grid_profile_metadata(force=True)
        assert replacement.support_state == SUPPORT_UNKNOWN
        assert replacement.pending_profile_id == "agf:export"
        client.async_get_activation_device_list = read
    calls: list[tuple[str, str | None]] = []

    async def status(request):
        token = request.headers.get("Authorization")
        calls.append(("status", token))
        if token == "Bearer fresh.header.signature":
            return web.json_response(client.activation_devices_payload)
        return web.Response(status=int(transport_state[-3:]))

    async def settings(_request):
        calls.append(("settings", None))
        return web.Response(
            text='<iframe src="/app/activation_ui/?token=fresh.header.signature&amp;siteid=123"></iframe>',
            content_type="text/html",
        )

    async with AsyncExitStack() as stack:
        if transport_state.startswith("jwt"):
            app = web.Application()
            app.router.add_get(
                "/service/activation_backend/api/gateway/v4/systems/123/devices/list",
                status,
            )
            app.router.add_get("/systems/123/details", settings)
            server = await stack.enter_async_context(TestServer(app))
            session = await stack.enter_async_context(
                aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar())
            )
            monkeypatch.setattr(
                activation_surface, "BASE_URL", str(server.make_url("/")).rstrip("/")
            )
            transport = EnphaseEVClient(session, "123", "stored-token", None)
            client.async_get_activation_device_list = (
                transport.async_get_activation_device_list
            )

        second._schedule_grid_profile_metadata_refresh(
            SimpleNamespace(first_refresh=False)
        )
        assert second._grid_profile_metadata_task is not None
        await second._grid_profile_metadata_task
    assert replacement.support_state == SUPPORT_CONFIRMED
    assert replacement.pending_profile_id is None
    client.async_get_activation_record.assert_not_awaited()
    client.async_prepare_activation_auth.assert_not_awaited()
    if transport_state.startswith("jwt"):
        assert calls == [
            ("status", "Bearer stored-token"),
            ("settings", None),
            ("status", "Bearer fresh.header.signature"),
        ]


async def test_cold_grid_reference_sets_region_during_provider_legacy_wait():
    client = _FakeGridProfileClient()
    client.async_get_activation_record = AsyncMock(
        side_effect=aiohttp.ClientResponseError(
            None, (), status=429, headers={"Retry-After": "600"}
        )
    )
    coordinator = _FakeCoordinator(client)
    coordinator.battery_country_code = "AU"
    coordinator.battery_region = "VIC"
    runtime = GridProfileRuntime(coordinator)

    await runtime.async_refresh(force=True, load_profiles=False)

    assert runtime.site_region_code == "VIC"
    assert await runtime.async_load_profiles(region_code="VIC", force=True)
    assert runtime.support_state == SUPPORT_UNAVAILABLE


async def test_grid_full_refresh_can_read_reference_while_device_status_is_deferred():
    client = _FakeGridProfileClient()
    client.async_get_activation_device_list = AsyncMock(
        side_effect=ActivationReadDeferred()
    )
    runtime = GridProfileRuntime(_FakeCoordinator(client))

    await runtime.async_refresh(force=True, load_profiles=False)

    assert runtime.regions
    assert runtime.metadata_refresh_ready
    assert runtime.support_state == SUPPORT_UNKNOWN


async def test_grid_queued_metadata_read_stops_after_session_expiry():
    client = _FakeGridProfileClient()
    runtime = GridProfileRuntime(_FakeCoordinator(client))
    await runtime.async_refresh(force=True, load_profiles=False)
    ready = asyncio.Event()
    record = client.async_get_activation_record

    async def active_record():
        ready.set()
        return await record()

    client.async_get_activation_record = active_record
    client.async_get_activation_device_list = AsyncMock()
    client.async_get_grid_profiles_filtered = AsyncMock(
        side_effect=ActivationSessionExpired("Session expired during catalog fetch")
    )
    async with runtime._lock:
        refresh = asyncio.create_task(
            runtime.async_refresh(force=True, load_profiles=False)
        )
        await asyncio.wait_for(ready.wait(), timeout=5)
        assert await runtime.async_load_profiles(region_code="VIC", force=True) == []
    await refresh

    assert runtime.support_state == SUPPORT_SESSION_EXPIRED
    client.async_get_activation_device_list.assert_not_awaited()


@pytest.mark.parametrize(
    ("inventory", "inventory_ready", "status_serial"),
    [
        ((REPLACEMENT_SERIAL,), True, GATEWAY_SERIAL),
        ((), True, REPLACEMENT_SERIAL),
        ((), False, REPLACEMENT_SERIAL),
    ],
    ids=[
        "conflicting-inventory",
        "authoritative-empty-inventory",
        "different-from-pending-gateway-before-inventory",
    ],
)
async def test_pending_write_outage_requires_same_gateway(
    grid_profile_coordinator_factory, inventory, inventory_ready, status_serial
):
    client = _FakeGridProfileClient()
    coord = grid_profile_coordinator_factory(serials=[], client=client)
    _set_grid_profile_gateway_inventory(coord, GATEWAY_SERIAL)
    runtime = GridProfileRuntime(coord)
    coord.grid_profile_runtime = runtime
    runtime._start_pending_refresh = Mock()
    await runtime.async_refresh(force=True)
    client.async_get_activation_device_list = AsyncMock(
        side_effect=aiohttp.ClientResponseError(
            SimpleNamespace(real_url="https://example.invalid/activation"),
            (),
            status=503,
        )
    )
    client.settings_grid_profiles = [(GATEWAY_SERIAL, "Read from Settings")]

    result = await runtime.async_apply_grid_profile("agf:export", region_code="VIC")

    assert result["cloud_apply_status"] == "accepted"
    assert runtime.settings_fallback_available
    update = coord.control_updates.updates["grid_profile", None]

    status = {
        "serial_num": status_serial,
        "selected_profile_id": "agf:export",
        "requested_profile_id": None,
    }
    client.async_get_activation_device_list = AsyncMock(
        return_value={"devices": [status]}
    )
    _set_grid_profile_gateway_inventory(coord, *inventory)
    coord._devices_inventory_ready = inventory_ready
    await runtime.async_refresh_device_status(force=True)

    assert not runtime.installer_access_confirmed
    assert runtime.pending_gateway_serial == GATEWAY_SERIAL
    assert update.status == "pending"

    _set_grid_profile_gateway_inventory(coord, GATEWAY_SERIAL)
    status["serial_num"] = GATEWAY_SERIAL
    await runtime.async_refresh_device_status(force=True)

    assert runtime.installer_access_confirmed
    assert runtime.pending_profile_id is None
    assert update.status == "confirmed"
    assert len(client.apply_requests) == 1


async def test_retired_runtime_rejects_grid_profile_before_write():
    client = _FakeGridProfileClient()
    coord = _FakeCoordinator(client)
    runtime = GridProfileRuntime(coord)
    await runtime.async_refresh(force=True)
    coord.runtime_active = False

    with pytest.raises(ServiceValidationError) as caught:
        await runtime.async_apply_grid_profile("agf:common", region_code="VIC")

    assert caught.value.translation_key == "grid_profile_unavailable"
    assert client.apply_requests == []


async def test_pending_poll_stops_when_window_expires_during_wait(monkeypatch):
    client = _FakeGridProfileClient()
    runtime = GridProfileRuntime(_FakeCoordinator(client))
    await runtime.async_refresh(force=True)
    await runtime.async_apply_grid_profile("agf:export", region_code="VIC")
    readback = AsyncMock()
    client.async_get_activation_device_list = readback
    runtime._pending_poll_interval_s = 10
    runtime._pending_poll_window_s = 10
    runtime._pending_refresh_task = asyncio.current_task()
    clock = 1000.0

    async def wait(delay):
        nonlocal clock
        clock += delay

    sleep = AsyncMock(side_effect=wait)
    monkeypatch.setattr(
        grid_profile_runtime, "time", SimpleNamespace(monotonic=lambda: clock)
    )
    monkeypatch.setattr(
        grid_profile_runtime,
        "asyncio",
        SimpleNamespace(sleep=sleep, current_task=asyncio.current_task),
    )
    await runtime._async_poll_pending_profile("agf:export")

    sleep.assert_awaited_once_with(10)
    readback.assert_not_awaited()
    assert runtime._pending_refresh_task is None
    assert runtime.pending_profile_id == "agf:export"
    assert runtime.pending_gateway_serial == GATEWAY_SERIAL


async def test_apply_result_keeps_original_readback_after_gateway_replacement():
    client = _FakeGridProfileClient()
    runtime = GridProfileRuntime(_FakeCoordinator(client))
    await runtime.async_refresh(force=True)

    async def refresh_replaced_gateway(*, force, **_kwargs):
        original = client.activation_record["envoys"][0]
        client.activation_record["envoys"] = [
            {
                **original,
                "serial_num": REPLACEMENT_SERIAL,
                "grid_profile_id": "agf:other",
            }
        ]
        client.activation_devices_payload = {
            "devices": [
                {
                    "serial_num": GATEWAY_SERIAL,
                    "ensemble_envoy": True,
                    "grid_profile_id": "agf:export",
                    "requested_profile_id": None,
                }
            ]
        }
        return await runtime.async_refresh(force=force, load_profiles=False)

    runtime.async_refresh_device_status = refresh_replaced_gateway
    result = await runtime.async_apply_grid_profile("agf:export", region_code="VIC")

    assert result["cloud_apply_status"] == "accepted"
    assert result["selected_profile_id"] == "agf:common"
    assert GATEWAY_SERIAL not in runtime.gateway_targets
    assert runtime.pending_gateway_serial == GATEWAY_SERIAL
    assert runtime.pending_profile_id == "agf:export"


async def test_uncached_grid_profile_resolves_from_common_catalog():
    client = _FakeGridProfileClient()
    runtime = GridProfileRuntime(_FakeCoordinator(client))
    await runtime.async_refresh(force=True, load_profiles=False)
    assert client.profile_requests == []

    result = await runtime.async_apply_grid_profile("agf:common", region_code="VIC")

    assert result["cloud_apply_status"] == "accepted"
    assert client.profile_requests == [("AU", "VIC", True)]
    assert client.apply_requests[0]["profile_id"] == "agf:common"


@pytest.mark.parametrize(
    "inventory",
    [(REPLACEMENT_SERIAL,), (GATEWAY_SERIAL, REPLACEMENT_SERIAL), ()],
    ids=["replacement", "ambiguity", "authoritative-empty"],
)
async def test_grid_profile_dispatch_rechecks_inventory_after_connecting(
    grid_profile_coordinator_factory, inventory
):
    client = _FakeGridProfileClient()
    coord = grid_profile_coordinator_factory(serials=[], client=client)
    _set_grid_profile_gateway_inventory(coord, GATEWAY_SERIAL)
    runtime = GridProfileRuntime(coord)
    coord.grid_profile_runtime = runtime
    await runtime.async_refresh(force=True)
    send = client.async_apply_grid_profile

    async def connect(**kwargs):
        _set_grid_profile_gateway_inventory(coord, *inventory)
        coord._devices_inventory_ready = True
        return await send(**kwargs)

    request = AsyncMock(side_effect=connect)
    client.async_apply_grid_profile = request
    with pytest.raises(ServiceValidationError) as caught:
        await runtime.async_apply_grid_profile("agf:export", region_code="VIC")

    request.assert_awaited_once()
    assert caught.value.translation_key == "grid_profile_gateway_required"
    assert runtime.pending_profile_id is None
    assert client.apply_requests == []


async def test_accepted_grid_profile_survives_settings_auth_recovery_failure():
    client = _FakeGridProfileClient()
    runtime = GridProfileRuntime(_FakeCoordinator(client))
    await runtime.async_refresh(force=True)
    client.async_get_activation_device_list = AsyncMock(
        side_effect=aiohttp.ClientResponseError(
            SimpleNamespace(real_url="https://example.invalid/activation"),
            (),
            status=503,
        )
    )
    prepare_auth = client.async_prepare_activation_auth

    async def pause_auth_recovery(*, force=False):
        if force:
            raise UpdateFailed("Authentication recovery is temporarily blocked")
        return await prepare_auth()

    client.async_prepare_activation_auth = pause_auth_recovery

    result = await runtime.async_apply_grid_profile("agf:common", region_code="VIC")

    assert result["cloud_apply_status"] == "accepted"
    assert runtime.pending_profile_id == "agf:common"
    assert runtime.pending_gateway_serial == GATEWAY_SERIAL
    assert len(client.apply_requests) == 1


@pytest.mark.parametrize("full_refresh", [False, True])
async def test_grid_does_not_repeat_settings_bootstrap_during_provider_cooldown(
    full_refresh,
):
    client = _FakeGridProfileClient()
    coordinator = _FakeCoordinator(client)
    runtime = GridProfileRuntime(coordinator)
    await runtime.async_refresh(force=True)
    throttle = ActivationSettingsRetryError(
        aiohttp.ClientResponseError(
            None, (), status=503, headers={"Retry-After": "600"}
        )
    )
    client.async_get_activation_device_list = AsyncMock(side_effect=throttle)
    client.async_prepare_activation_auth = AsyncMock(return_value=True)

    if full_refresh:
        await runtime.async_refresh(load_profiles=False)
    else:
        await runtime.async_refresh_device_status(force=True)

    client.async_prepare_activation_auth.assert_awaited_once_with(force=False)
    assert not runtime.installer_access_confirmed
    assert coordinator.failures[-1][1] is throttle
    assert not runtime.settings_fallback_available
