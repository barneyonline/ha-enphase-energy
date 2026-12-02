"""Tests for multi-gateway phase-map topology support."""

from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.enphase_ev.inventory_runtime import (
    GATEWAY_PHASE_MAP_CACHE_TTL,
    GATEWAY_PHASE_MAP_FAILURE_BACKOFF_S,
    InventoryRuntime,
)
from custom_components.enphase_ev.sensor import EnphaseGatewayConnectivityStatusSensor

from .device_info_helpers import device_info_fields

PHASE_MAP = {
    "GW-1": {
        "isPrimaryGateway": False,
        "isDefaultGateway": False,
        "isProductionOnly": True,
        "isConsumptionOnly": False,
        "isSplitPhase": False,
        "totalPhase": 1,
        "hasIqBattery": False,
        "hasEncharge": False,
        "showStorage": False,
        "gatewayStatus": "normal",
        "phases": {"0": True, "1": False},
        "any": True,
        "all": False,
    },
    "GW-2": {
        "isPrimaryGateway": True,
        "isDefaultGateway": True,
        "isProductionOnly": False,
        "isConsumptionOnly": False,
        "isSplitPhase": False,
        "totalPhase": 3,
        "hasIqBattery": True,
        "hasEncharge": True,
        "showStorage": True,
        "hasEnpower": True,
        "isEnsemble": True,
        "gatewayStatus": "normal",
        "phases": {"0": True, "1": True, "2": True},
        "any": True,
        "all": True,
    },
}


def _set_gateway_members(coord) -> None:
    coord._type_device_buckets = {  # noqa: SLF001
        "envoy": {
            "type_key": "envoy",
            "type_label": "IQ Gateway",
            "count": 2,
            "devices": [
                {"name": "Gateway One", "serial_number": "GW-1"},
                {"name": "Gateway Two", "serial_number": "GW-2"},
            ],
        }
    }
    coord._type_device_order = ["envoy"]  # noqa: SLF001
    coord._devices_inventory_ready = True  # noqa: SLF001


def test_normalize_gateway_phase_map() -> None:
    normalized = InventoryRuntime._normalize_gateway_phase_map(
        PHASE_MAP
    )  # noqa: SLF001

    assert normalized["GW-2"] == {
        "has_iq_battery": True,
        "is_split_phase": False,
        "is_production_only": False,
        "is_consumption_only": False,
        "has_enpower": True,
        "has_encharge": True,
        "show_storage": True,
        "is_ensemble": True,
        "is_default_gateway": True,
        "is_primary_gateway": True,
        "any_phase": True,
        "all_phases": True,
        "total_phase": 3,
        "gateway_status": "normal",
        "phases": {"0": True, "1": True, "2": True},
    }


def test_normalize_gateway_phase_map_skips_invalid_values() -> None:
    class _BadText:
        def __str__(self) -> str:
            raise RuntimeError("bad")

    payload = {
        _BadText(): {},
        "": {},
        "GW": {
            "totalPhase": "bad",
            "gatewayStatus": " ",
            "phases": {"0": "yes", _BadText(): True, "1": "unknown"},
        },
        "BAD": [],
    }

    assert InventoryRuntime._normalize_gateway_phase_map(payload) == {  # noqa: SLF001
        "GW": {"phases": {"0": True}}
    }
    assert InventoryRuntime._normalize_gateway_phase_map([]) == {}  # noqa: SLF001


def test_phase_map_normalization_drops_duplicate_canonical_serials() -> None:
    assert (
        InventoryRuntime._normalize_gateway_phase_map(  # noqa: SLF001
            {"GW": {"isEnsemble": True}, " GW ": {"isEnsemble": False}}
        )
        == {}
    )


def test_phase_map_prefers_primary_gateway_for_inventory_and_grid_control(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    _set_gateway_members(coord)
    coord.inventory_runtime._gateway_phase_map = (  # noqa: SLF001
        coord.inventory_runtime._normalize_gateway_phase_map(PHASE_MAP)  # noqa: SLF001
    )

    assert coord.inventory_view.primary_gateway_serial() == "GW-2"
    assert coord.inventory_view.verified_primary_gateway_identity() == ("GW-2", False)
    assert coord.battery_runtime.grid_envoy_serial() == "GW-2"


def test_phase_map_falls_back_to_default_then_single_gateway(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    _set_gateway_members(coord)
    assert coord.inventory_view.verified_primary_gateway_identity() == (None, True)
    coord.inventory_runtime._gateway_phase_map = {  # noqa: SLF001
        "GW-1": {"is_default_gateway": True},
        "GW-2": {"is_primary_gateway": False},
    }
    assert coord.inventory_view.primary_gateway_serial() == "GW-1"

    coord.inventory_runtime._gateway_phase_map = {  # noqa: SLF001
        "GW-2": {"total_phase": 3}
    }
    assert coord.inventory_runtime.gateway_phase_map_preferred_serial() == "GW-2"


def test_verified_gateway_identity_detects_serial_less_inventory(coordinator_factory):
    coord = coordinator_factory()
    _set_gateway_members(coord)
    devices = coord._type_device_buckets["envoy"]["devices"]
    devices[0].pop("serial_number")
    assert coord.inventory_view.primary_gateway_serial() is None
    assert coord.inventory_view.verified_primary_gateway_identity() == (None, True)


def test_verified_gateway_identity_distinguishes_authoritative_empty_inventory(
    coordinator_factory,
):
    coord = coordinator_factory()
    coord.inventory_runtime._set_type_device_buckets({}, [])
    coord._devices_inventory_ready = False
    assert coord.inventory_view.verified_primary_gateway_identity() == (None, False)

    coord._devices_inventory_ready = True
    assert coord.inventory_view.verified_primary_gateway_identity() == (None, True)


def test_verified_gateway_identity_rejects_unmatched_phase_map(coordinator_factory):
    coord = coordinator_factory()
    _set_gateway_members(coord)
    devices = coord._type_device_buckets["envoy"]["devices"]
    devices.pop()
    coord.inventory_runtime._gateway_phase_map = {"GW-2": {"is_primary_gateway": True}}
    assert coord.inventory_view.primary_gateway_serial() == "GW-1"
    assert coord.inventory_view.verified_primary_gateway_identity() == (None, True)


def test_gateway_phase_map_summary_and_sensor_attributes(coordinator_factory) -> None:
    coord = coordinator_factory()
    _set_gateway_members(coord)
    coord.inventory_runtime._gateway_phase_map = (  # noqa: SLF001
        coord.inventory_runtime._normalize_gateway_phase_map(PHASE_MAP)  # noqa: SLF001
    )

    summary = coord.inventory_runtime.gateway_phase_map_summary()
    assert summary == {
        "gateway_count": 2,
        "multi_gateway": True,
        "primary_gateway_serial": "GW-2",
        "default_gateway_serial": "GW-2",
        "preferred_gateway_serial": "GW-2",
        "preferred_gateway_phase_count": 3,
        "split_phase_gateway_count": 0,
        "three_phase_gateway_count": 1,
        "production_only_gateway_count": 1,
        "consumption_only_gateway_count": 0,
        "storage_gateway_count": 1,
    }

    sensor = EnphaseGatewayConnectivityStatusSensor(coord)
    attributes = sensor.extra_state_attributes
    assert attributes["gateway_count"] == 2
    assert attributes["multi_gateway"] is True
    assert attributes["preferred_gateway_serial"] == "GW-2"
    assert attributes["preferred_gateway_phase_count"] == 3
    assert attributes["storage_gateway_count"] == 1


def test_gateway_phase_map_accessors_return_defensive_copies(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    assert coord.inventory_runtime.gateway_phase_map_summary() == {}
    assert (
        "gateway_count"
        not in EnphaseGatewayConnectivityStatusSensor(coord).extra_state_attributes
    )
    coord.inventory_runtime._gateway_phase_map = {  # noqa: SLF001
        "GW-1": {"phases": {"0": True}}
    }

    copied = coord.inventory_runtime.gateway_phase_map()
    copied["GW-1"]["total_phase"] = 3

    assert coord.inventory_runtime.gateway_phase_map_for_serial("GW-1") == {
        "phases": {"0": True}
    }
    assert coord.inventory_runtime.gateway_phase_map_for_serial("missing") is None
    assert coord.inventory_runtime.gateway_phase_map_for_serial(None) is None

    coord.inventory_runtime._gateway_phase_map = "bad"  # type: ignore[assignment]  # noqa: SLF001
    assert coord.inventory_runtime.gateway_phase_map() == {}
    coord.inventory_runtime._gateway_phase_map = {"GW-1": "bad"}  # type: ignore[dict-item]  # noqa: SLF001
    assert coord.inventory_runtime.gateway_phase_map() == {}


@pytest.mark.asyncio
async def test_refresh_gateway_phase_map_success(
    coordinator_factory, monkeypatch
) -> None:
    coord = coordinator_factory()
    fetcher = AsyncMock(return_value=PHASE_MAP)
    coord.client = SimpleNamespace(phase_map_multiple_envoy=fetcher)
    monkeypatch.setattr(
        "custom_components.enphase_ev.inventory_runtime.time.monotonic", lambda: 100.0
    )

    await coord.inventory_runtime._async_refresh_gateway_phase_map()  # noqa: SLF001

    fetcher.assert_awaited_once_with()
    assert coord.inventory_runtime.gateway_phase_map_preferred_serial() == "GW-2"
    assert coord._gateway_phase_map_cache_until == (  # noqa: SLF001
        100.0 + GATEWAY_PHASE_MAP_CACHE_TTL
    )
    assert coord._gateway_phase_map_failure_backoff_until is None  # noqa: SLF001


@pytest.mark.asyncio
async def test_refresh_gateway_phase_map_preserves_stale_on_error(
    coordinator_factory, monkeypatch
) -> None:
    coord = coordinator_factory()
    coord.inventory_runtime._gateway_phase_map = {  # noqa: SLF001
        "GW-OLD": {"is_default_gateway": True}
    }
    coord.client = SimpleNamespace(
        phase_map_multiple_envoy=AsyncMock(side_effect=RuntimeError("network"))
    )
    monkeypatch.setattr(
        "custom_components.enphase_ev.inventory_runtime.time.monotonic", lambda: 200.0
    )

    await coord.inventory_runtime._async_refresh_gateway_phase_map()  # noqa: SLF001

    assert coord.inventory_runtime.gateway_phase_map_preferred_serial() == "GW-OLD"
    assert coord._gateway_phase_map_failure_backoff_until == (  # noqa: SLF001
        200.0 + GATEWAY_PHASE_MAP_FAILURE_BACKOFF_S
    )


@pytest.mark.asyncio
async def test_refresh_gateway_phase_map_invalid_payload_sets_backoff(
    coordinator_factory, monkeypatch
) -> None:
    coord = coordinator_factory()
    coord.inventory_runtime._gateway_phase_map = {  # noqa: SLF001
        "GW-OLD": {"is_default_gateway": True}
    }
    coord.client = SimpleNamespace(
        phase_map_multiple_envoy=AsyncMock(side_effect=[["bad"], None])
    )
    monkeypatch.setattr(
        "custom_components.enphase_ev.inventory_runtime.time.monotonic", lambda: 300.0
    )

    await coord.inventory_runtime._async_refresh_gateway_phase_map()  # noqa: SLF001

    assert coord._gateway_phase_map_failure_backoff_until == (  # noqa: SLF001
        300.0 + GATEWAY_PHASE_MAP_FAILURE_BACKOFF_S
    )
    assert coord.inventory_runtime.gateway_phase_map_preferred_serial() == "GW-OLD"

    await coord.inventory_runtime._async_refresh_gateway_phase_map(  # noqa: SLF001
        force=True
    )
    assert coord.inventory_runtime.gateway_phase_map_preferred_serial() == "GW-OLD"


@pytest.mark.asyncio
async def test_inventory_refresh_runs_due_phase_map_inside_inventory_cache(
    coordinator_factory, monkeypatch
) -> None:
    coord = coordinator_factory()
    phase_fetcher = AsyncMock(return_value=PHASE_MAP)
    inventory_fetcher = AsyncMock(return_value={"result": []})
    coord.client = SimpleNamespace(
        phase_map_multiple_envoy=phase_fetcher,
        devices_inventory=inventory_fetcher,
    )
    coord.inventory_runtime._devices_inventory_cache_until = 1000.0  # noqa: SLF001
    monkeypatch.setattr(
        "custom_components.enphase_ev.inventory_runtime.time.monotonic", lambda: 100.0
    )

    await coord.inventory_runtime._async_refresh_devices_inventory()  # noqa: SLF001

    phase_fetcher.assert_awaited_once_with()
    inventory_fetcher.assert_not_awaited()


@pytest.mark.asyncio
async def test_phase_map_invalidates_cached_gateway_metadata_with_inventory_cached(
    coordinator_factory, monkeypatch
) -> None:
    coord = coordinator_factory()
    _set_gateway_members(coord)
    bucket = coord._type_device_buckets["envoy"]
    bucket["devices"][0]["sw_version"] = "1.0"
    bucket["devices"][1]["sw_version"] = "2.0"
    old_phase_map = deepcopy(PHASE_MAP)
    old_phase_map["GW-1"]["isPrimaryGateway"] = True
    old_phase_map["GW-1"]["isDefaultGateway"] = True
    old_phase_map["GW-2"]["isPrimaryGateway"] = False
    old_phase_map["GW-2"]["isDefaultGateway"] = False
    coord.inventory_runtime._set_shared_state_attr(
        "_gateway_phase_map",
        InventoryRuntime._normalize_gateway_phase_map(old_phase_map),
    )
    view = coord.inventory_view
    before = device_info_fields(view.type_device_info("envoy"))
    assert before["serial_number"] == "GW-1"
    assert before["sw_version"] == "1.0"
    phase_fetcher = AsyncMock(return_value=PHASE_MAP)
    inventory_fetcher = AsyncMock()
    coord.client = SimpleNamespace(
        phase_map_multiple_envoy=phase_fetcher,
        devices_inventory=inventory_fetcher,
    )
    coord.inventory_runtime._devices_inventory_cache_until = 1000.0
    monkeypatch.setattr(
        "custom_components.enphase_ev.inventory_runtime.time.monotonic", lambda: 100.0
    )
    with patch.object(
        view, "invalidate_device_metadata", wraps=view.invalidate_device_metadata
    ) as invalidate:
        await coord.inventory_runtime._async_refresh_devices_inventory()
        after = device_info_fields(view.type_device_info("envoy"))
        assert after["serial_number"] == "GW-2"
        assert after["sw_version"] == "2.0"
        assert after["model"] == "Gateway Two"
        assert coord._type_device_buckets["envoy"] is bucket
        invalidate.assert_called_once_with()
        # An unchanged phase map extends its own cache without rebuilding metadata.
        await coord.inventory_runtime._async_refresh_gateway_phase_map(force=True)
        invalidate.assert_called_once_with()
    inventory_fetcher.assert_not_awaited()


@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        ({"GW-1": {"isPrimaryGateway": True}}, ("GW-1", False)),
        ({"GW-2": {"isDefaultGateway": True}}, ("GW-2", False)),
        (
            {
                "GW-1": {"isPrimaryGateway": True},
                "GW-2": {"isPrimaryGateway": True},
            },
            (None, True),
        ),
        (
            {
                "GW-1": {"isDefaultGateway": True},
                "GW-2": {"isDefaultGateway": True},
            },
            (None, True),
        ),
        ({"GW-2": {}}, (None, True)),
        ({"GW-3": {"isPrimaryGateway": True}}, (None, True)),
    ],
)
def test_verified_gateway_requires_an_unambiguous_explicit_preference(
    coordinator_factory, flags, expected
) -> None:
    coord = coordinator_factory()
    _set_gateway_members(coord)
    coord.inventory_runtime._set_shared_state_attr(
        "_gateway_phase_map", InventoryRuntime._normalize_gateway_phase_map(flags)
    )

    assert coord.inventory_view.verified_primary_gateway_identity() == expected
    assert coord.inventory_view.primary_gateway_serial() in {"GW-1", "GW-2"}


@pytest.mark.parametrize("has_preference", [False, True])
def test_verified_gateway_rejects_conflicting_inventory_serial_aliases(
    coordinator_factory, has_preference
) -> None:
    coord = coordinator_factory()
    _set_gateway_members(coord)
    members = coord._type_device_buckets["envoy"]["devices"]
    members.pop()
    members[0]["serialNumber"] = "GW-2"
    if has_preference:
        coord.inventory_runtime._set_shared_state_attr(
            "_gateway_phase_map", {"GW-1": {"is_primary_gateway": True}}
        )

    assert coord.inventory_view.primary_gateway_serial() == "GW-1"
    assert coord.inventory_view.verified_primary_gateway_identity() == (None, True)
    assert coord.inventory_view.verified_gateway_identity("GW-1") == (None, True)
    assert coord.inventory_view.verified_gateway_identity("GW-2") == (None, True)


@pytest.mark.asyncio
@pytest.mark.parametrize("conflict_first", [False, True])
@pytest.mark.parametrize(
    "conflict_kind", ["serial-alias", "name", "channel_type", "channelType"]
)
async def test_inventory_ingestion_preserves_conflict_for_write_verification(
    coordinator_factory, conflict_first, conflict_kind
) -> None:
    coord = coordinator_factory()
    clean = {"serial_number": "GW-1", "name": "IQ Gateway"}
    conflict = {
        "serial-alias": {"serialNumber": "GW-2"},
        "name": {"name": "Production Meter"},
        "channel_type": {"channel_type": "production"},
        "channelType": {"channelType": "production"},
    }
    conflicting = {**clean, **conflict[conflict_kind]}
    records = [conflicting, clean] if conflict_first else [clean, conflicting]
    coord.client = SimpleNamespace(
        devices_inventory=AsyncMock(
            return_value={"result": [{"type": "envoy", "devices": records}]}
        )
    )

    await coord.inventory_runtime._async_refresh_devices_inventory(force=True)

    if conflict_kind == "serial-alias":
        assert coord.inventory_view.primary_gateway_serial() == "GW-1"
    assert coord.inventory_view.verified_primary_gateway_identity() == (None, True)
    assert coord.inventory_view.verified_gateway_identity("GW-1") == (None, True)


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse", [False, True])
async def test_gateway_role_aliases_must_agree_within_one_row(
    coordinator_factory, reverse
) -> None:
    coord = coordinator_factory()
    channel, alias = ("production", "gateway") if reverse else ("gateway", "production")
    gateway = {
        "serial_number": "GW-1",
        "name": "IQ Gateway",
        "channel_type": channel,
        "channelType": alias,
    }
    coord.client = SimpleNamespace(
        devices_inventory=AsyncMock(
            return_value={"result": [{"type": "envoy", "devices": [gateway]}]}
        )
    )
    await coord.inventory_runtime._async_refresh_devices_inventory(force=True)
    assert coord.inventory_view.verified_primary_gateway_identity() == (None, True)
    assert coord.inventory_view.verified_gateway_identity("GW-1") == (None, True)


@pytest.mark.asyncio
@pytest.mark.parametrize("explicitly_retired", [False, True])
async def test_inactive_inventory_revokes_write_identity_without_removing_display(
    coordinator_factory, explicitly_retired
) -> None:
    coord = coordinator_factory()
    gateway = {"serial_number": "GW-1", "name": "IQ Gateway"}
    fetcher = AsyncMock(
        side_effect=[
            {"result": [{"type": "envoy", "devices": [gateway]}]},
            {
                "result": [
                    {
                        "type": "envoy",
                        "devices": (
                            [{**gateway, "isRetired": True}]
                            if explicitly_retired
                            else []
                        ),
                    }
                ]
            },
            {"result": []},
            {
                "result": [
                    {"type": "envoy", "devices": [{**gateway, "isRetired": False}]}
                ]
            },
        ]
    )
    coord.client = SimpleNamespace(devices_inventory=fetcher)
    runtime = coord.inventory_runtime
    await runtime._async_refresh_devices_inventory(force=True)
    assert coord.inventory_view.verified_primary_gateway_identity() == ("GW-1", False)

    for _ in range(2):
        await runtime._async_refresh_devices_inventory(force=True)
        assert coord.inventory_view.primary_gateway_serial() == "GW-1"
        assert coord.inventory_view.verified_primary_gateway_identity() == (None, True)
        assert coord.inventory_view.verified_gateway_identity("GW-1") == (None, True)

    await runtime._async_refresh_devices_inventory(force=True)
    assert coord.inventory_view.verified_primary_gateway_identity() == ("GW-1", False)


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse", [False, True])
async def test_inventory_publishes_restored_and_new_gateways_together(
    coordinator_factory, reverse
) -> None:
    coord = coordinator_factory()
    first = {"serialNumber": "GW-1", "name": "IQ Gateway"}
    second = {"serialNumber": "GW-2", "name": "IQ Gateway"}
    active = [second, first] if reverse else [first, second]
    fetcher = AsyncMock(
        side_effect=[
            {"result": [{"type": "envoy", "devices": [first]}]},
            {"result": [{"type": "envoy", "devices": [{**first, "isRetired": True}]}]},
            {"result": [{"type": "envoy", "devices": active}]},
        ]
    )
    coord.client = SimpleNamespace(devices_inventory=fetcher)
    runtime = coord.inventory_runtime
    await runtime._async_refresh_devices_inventory(force=True)
    await runtime._async_refresh_devices_inventory(force=True)
    seen = []

    def observe():
        seen.append(coord.inventory_view.verified_primary_gateway_identity())

    remove = coord.async_add_listener(observe)
    try:
        await runtime._async_refresh_devices_inventory(force=True)
    finally:
        remove()

    assert seen == [(None, True)]
    assert coord.inventory_view.verified_gateway_identity("GW-1") == ("GW-1", False)
    assert coord.inventory_view.verified_gateway_identity("GW-2") == ("GW-2", False)


@pytest.mark.asyncio
async def test_explicit_empty_gateway_inventory_is_authoritative_on_cold_start(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord.client = SimpleNamespace(
        devices_inventory=AsyncMock(
            return_value={"result": [{"type": "envoy", "devices": []}]}
        )
    )

    await coord.inventory_runtime._async_refresh_devices_inventory(force=True)

    assert coord.inventory_view.verified_primary_gateway_identity() == (None, True)
    assert coord.inventory_view.verified_gateway_identity("GW-1") == (None, True)


@pytest.mark.asyncio
@pytest.mark.parametrize("previous_gateway", ["none", "restored", "live"])
async def test_inventory_without_envoy_bucket_does_not_replace_gateway_verification(
    coordinator_factory, previous_gateway
) -> None:
    coord = coordinator_factory()
    other_devices = {
        "result": [{"type": "encharge", "devices": [{"serial_number": "battery"}]}]
    }
    fetcher = AsyncMock()
    coord.client = SimpleNamespace(devices_inventory=fetcher)
    runtime = coord.inventory_runtime
    gateway = {"serialNumber": "GW-1", "name": "IQ Gateway"}
    if previous_gateway == "restored":
        coord.discovery_snapshot.apply(
            {
                "type_device_buckets": {"envoy": {"devices": [gateway]}},
                "type_device_order": ["envoy"],
            }
        )
        assert coord.inventory_view.primary_gateway_serial() == "GW-1"
        assert coord.inventory_view.verified_primary_gateway_identity() == (None, False)
        assert coord.inventory_view.verified_gateway_identity("GW-1") == (None, False)
    elif previous_gateway == "live":
        fetcher.return_value = {"result": [{"type": "envoy", "devices": [gateway]}]}
        await runtime._async_refresh_devices_inventory(force=True)

    fetcher.return_value = other_devices
    await runtime._async_refresh_devices_inventory(force=True)

    expected = ("GW-1", False) if previous_gateway == "live" else (None, False)
    assert coord.inventory_view.verified_primary_gateway_identity() == expected
    assert coord.inventory_view.verified_gateway_identity("GW-1") == expected
    if previous_gateway == "restored":
        assert coord.inventory_view.primary_gateway_serial() == "GW-1"


def test_devices_inventory_refresh_due_when_only_phase_map_is_due(
    coordinator_factory, monkeypatch
) -> None:
    coord = coordinator_factory()
    coord.client = SimpleNamespace(phase_map_multiple_envoy=AsyncMock())
    coord.inventory_runtime._devices_inventory_cache_until = 1000.0  # noqa: SLF001
    coord.inventory_runtime._gateway_phase_map_cache_until = None  # noqa: SLF001
    monkeypatch.setattr(
        "custom_components.enphase_ev.inventory_runtime.time.monotonic", lambda: 100.0
    )
    monkeypatch.setattr(coord, "_endpoint_family_should_run", lambda *_a, **_k: False)

    assert coord.inventory_runtime.devices_inventory_refresh_due() is True


def test_gateway_phase_map_refresh_due_cache_backoff_and_missing_fetcher(
    coordinator_factory, monkeypatch
) -> None:
    coord = coordinator_factory()
    monkeypatch.setattr(
        "custom_components.enphase_ev.inventory_runtime.time.monotonic", lambda: 100.0
    )
    coord.client = SimpleNamespace()
    assert coord.inventory_runtime.gateway_phase_map_refresh_due() is False

    coord.client = SimpleNamespace(phase_map_multiple_envoy=AsyncMock())
    coord.inventory_runtime._gateway_phase_map_cache_until = 101.0  # noqa: SLF001
    assert coord.inventory_runtime.gateway_phase_map_refresh_due() is False

    coord.inventory_runtime._gateway_phase_map_cache_until = None  # noqa: SLF001
    coord.inventory_runtime._gateway_phase_map_failure_backoff_until = (  # noqa: SLF001
        101.0
    )
    assert coord.inventory_runtime.gateway_phase_map_refresh_due() is False
    assert coord.inventory_runtime.gateway_phase_map_refresh_due(force=True) is True
