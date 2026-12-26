"""Gateway connection methods use reported interfaces, never IP-based guesses."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiohttp import ClientResponseError
from freezegun import freeze_time

import pytest

from custom_components.enphase_ev.refresh_plan import build_followup_plan
from custom_components.enphase_ev.sensor_gateway import (
    EnphaseGatewayConnectivityStatusSensor,
    _gateway_connection_method,
)


@pytest.fixture
def freezer():
    with freeze_time("2026-12-25 01:00:00", real_asyncio=True) as clock:
        yield clock


@pytest.mark.parametrize(
    ("details", "expected"),
    [
        ({"ethernet": True, "wifi": None, "cellular": False}, "Ethernet"),
        ({"wifi": True}, "Wi-Fi"),
        ({"cellular": True}, "Cellular"),
        ({"ethernet": True, "wifi": True}, "Ethernet, Wi-Fi"),
        ({"ethernet": False, "wifi": None}, None),
        ({"ethernet": "false", "wifi": "true", "cellular": 1}, None),
        ({"interface_ip": {"ethernet": "192.0.2.10"}}, None),
        ({}, None),
        (None, None),
        ("invalid", None),
    ],
)
def test_gateway_connection_method_attributes(coordinator_factory, details, expected):
    coord = coordinator_factory()
    coord.inventory_runtime._set_type_device_buckets(
        {
            "envoy": {
                "count": 1,
                "devices": [
                    {
                        "name": "IQ Gateway",
                        "ip": "192.0.2.10",
                        "connection_details": details,
                    }
                ],
            }
        },
        ["envoy"],
    )
    attrs = EnphaseGatewayConnectivityStatusSensor(coord).extra_state_attributes
    assert attrs["ip_address"] == "192.0.2.10"
    assert attrs["connection_method"] == expected


def test_gateway_connection_method_dashboard_fallback_and_gateway_selection():
    dashboard = {
        "name": "IQ Gateway",
        "ip": "192.0.2.10",
        "connection_details": {"wifi": True},
    }
    coord = SimpleNamespace(
        inventory_view=SimpleNamespace(
            type_bucket=lambda _: {
                "devices": [
                    None,
                    {
                        "name": "Production Meter",
                        "connection_details": {"cellular": True},
                    },
                    {
                        "name": "IQ Gateway",
                        "ip": "192.0.2.11",
                        "connection_details": {"ethernet": True},
                    },
                    {"name": "IQ Gateway", "ip": "192.0.2.10"},
                ]
            }
        ),
        system_dashboard_envoy_detail=lambda: dashboard,
    )
    assert _gateway_connection_method(coord, "192.0.2.10") == "Wi-Fi"
    assert _gateway_connection_method(coord, "192.0.2.12") is None
    dashboard["connection_details"] = {"ethernet": True}
    assert _gateway_connection_method(coord, "192.0.2.10") == "Ethernet"


@pytest.mark.parametrize("devices", [None, [], "invalid"])
def test_gateway_connection_method_without_ip_or_inventory(devices):
    coord = SimpleNamespace(
        inventory_view=SimpleNamespace(type_bucket=lambda _: {"devices": devices}),
        system_dashboard_envoy_detail=None,
    )
    assert _gateway_connection_method(coord, None) is None
    coord.system_dashboard_envoy_detail = lambda: {
        "name": "IQ Gateway",
        "connection_details": {"cellular": True},
    }
    assert _gateway_connection_method(coord, None) == "Cellular"


@pytest.mark.parametrize("details", [{"ethernet": True, "wifi": False}, None, "bad"])
def test_gateway_connection_method_uses_cloud_dashboard_payload(
    coordinator_factory, details
):
    coord = coordinator_factory()
    coord.inventory_runtime._set_type_device_buckets(
        {
            "envoy": {
                "count": 1,
                "devices": [{"name": "IQ Gateway", "ip": "192.0.2.10"}],
            }
        },
        ["envoy"],
    )
    coord._system_dashboard_devices_details_raw = {
        "envoy": {
            "envoys": [
                {
                    "name": "IQ Gateway",
                    "serial_number": "GW-1",
                    "ip": "192.0.2.10",
                    "connection_details": details,
                }
            ]
        }
    }
    coord._system_dashboard_devices_details_raw["envoy"] = {
        "envoys": coord._system_dashboard_devices_details_raw["envoy"]
    }
    sensor = EnphaseGatewayConnectivityStatusSensor(coord)
    attrs = sensor.extra_state_attributes
    assert attrs["ip_address"] == "192.0.2.10"
    assert attrs["connection_method"] == (
        "Ethernet" if isinstance(details, dict) else None
    )
    coord._system_dashboard_devices_details_raw = {
        "envoy": {
            "envoys": [
                {
                    "name": "IQ Gateway",
                    "ip": "192.0.2.10",
                    "connection_details": {
                        "wifi": True,
                        "interface_ip": {"wifi": "192.0.2.10"},
                    },
                }
            ]
        }
    }
    coord._system_dashboard_devices_details_raw["envoy"] = {
        "envoys": coord._system_dashboard_devices_details_raw["envoy"]
    }
    assert sensor.extra_state_attributes["connection_method"] == "Wi-Fi"
    assert coord.system_dashboard_envoy_detail()["connection_details"] == {"wifi": True}


def test_gateway_connection_method_matches_nonfirst_dashboard_gateway(
    coordinator_factory,
):
    coord = coordinator_factory()
    coord.inventory_runtime._set_type_device_buckets(
        {
            "envoy": {
                "count": 1,
                "devices": [
                    {"name": "IQ Gateway", "serial_number": "GW-2", "ip": "192.0.2.20"}
                ],
            }
        },
        ["envoy"],
    )
    coord._system_dashboard_devices_details_raw = {
        "envoy": {
            "envoys": {
                "envoys": [
                    {
                        "name": "IQ Gateway",
                        "serial_number": "GW-1",
                        "ip": "192.0.2.10",
                        "connection_details": {"ethernet": True},
                    },
                    {
                        "name": "IQ Gateway",
                        "serial_number": "GW-2",
                        "ip": "192.0.2.20",
                        "connection_details": {"wifi": True},
                    },
                ]
            }
        }
    }
    attrs = EnphaseGatewayConnectivityStatusSensor(coord).extra_state_attributes
    assert attrs["ip_address"] == "192.0.2.20"
    assert attrs["connection_method"] == "Wi-Fi"


@pytest.mark.asyncio
async def test_gateway_transport_only_change_notifies_entities(coordinator_factory):
    coord = coordinator_factory()
    coord.update_interval = None
    coord.always_update = False
    coord.inventory_runtime._set_type_device_buckets(
        {
            "envoy": {
                "count": 1,
                "devices": [{"name": "IQ Gateway", "ip": "192.0.2.10"}],
            }
        },
        ["envoy"],
    )
    sensor = EnphaseGatewayConnectivityStatusSensor(coord)
    observed = []
    remove = coord.async_add_listener(
        lambda: observed.append(sensor.extra_state_attributes["connection_method"])
    )
    try:
        for method in ("ethernet", "wifi"):
            coord._system_dashboard_devices_details_raw = {
                "envoy": {
                    "envoys": {
                        "envoys": [
                            {
                                "name": "IQ Gateway",
                                "ip": "192.0.2.10",
                                "connection_details": {method: True},
                            }
                        ]
                    }
                }
            }
            coord.inventory_runtime._rebuild_inventory_summary_caches()
            coord.async_set_updated_data(dict(coord.data or {}))
        assert observed == ["Ethernet", "Wi-Fi"]
    finally:
        remove()


@pytest.mark.parametrize("other_ip", ["192.0.2.30", "192.0.2.10"])
def test_gateway_connection_method_tracks_identity_after_ip_change(
    coordinator_factory, other_ip
):
    coord = coordinator_factory()
    coord.inventory_runtime._set_type_device_buckets(
        {
            "envoy": {
                "count": 1,
                "devices": [
                    {"name": "IQ Gateway", "serial_number": "GW-1", "ip": "192.0.2.10"}
                ],
            }
        },
        ["envoy"],
    )
    # Inventory retains the Ethernet address while fresher dashboard data reports Wi-Fi.
    coord._system_dashboard_devices_details_raw = {
        "envoy": {
            "envoys": {
                "envoys": [
                    {
                        "name": "IQ Gateway",
                        "serial_number": "GW-2",
                        "ip": other_ip,
                        "connection_details": {"ethernet": True},
                    },
                    {
                        "name": "IQ Gateway",
                        "serial_number": "GW-1",
                        "ip": "192.0.2.20",
                        "connection_details": {"wifi": True},
                    },
                ]
            }
        }
    }
    attrs = EnphaseGatewayConnectivityStatusSensor(coord).extra_state_attributes
    assert attrs["ip_address"] == "192.0.2.10"
    assert attrs["connection_method"] == "Wi-Fi"


@pytest.mark.asyncio
async def test_today_connectivity_refresh_and_publication(coordinator_factory, freezer):
    coord = coordinator_factory()
    coord.update_interval = None
    coord.always_update = False
    runtime = coord.inventory_runtime
    runtime._set_type_device_buckets(
        {
            "envoy": {
                "count": 1,
                "devices": [
                    {"name": "IQ Gateway", "serial_number": "GW-1", "ip": "192.0.2.10"}
                ],
            }
        },
        ["envoy"],
    )
    coord.client.devices_tree = AsyncMock(return_value={})
    coord.client.devices_details = AsyncMock(return_value={})
    coord.client.pv_system_today = AsyncMock()
    sensor = EnphaseGatewayConnectivityStatusSensor(coord)
    observed = []
    remove = coord.async_add_listener(
        lambda: observed.append(sensor.extra_state_attributes["connection_method"])
    )
    try:
        for transport in ("ethernet", "wifi"):
            coord.client.pv_system_today.return_value = {
                "connectionDetails": [
                    {"serial_num": "GW-other", "cellular": True},
                    {
                        "serial_num": "GW-1",
                        transport: True,
                        "interface_ip": {transport: "192.0.2.99"},
                    },
                ],
                "system": {"connection_type": {"key": "cellular", "name": "Cellular"}},
            }
            await runtime._async_refresh_system_dashboard(force=True)
            coord.async_set_updated_data(dict(coord.data or {}))
        assert observed == ["Ethernet", "Wi-Fi"]
        assert coord.inventory_state._gateway_today_connections["GW-1"] == {
            "wifi": True
        }
        coord.client.pv_system_today.side_effect = RuntimeError("private payload")
        await runtime._async_refresh_system_dashboard(force=True)
        assert sensor.extra_state_attributes["connection_method"] == "Wi-Fi"
        assert (
            coord._system_dashboard_detail_failures["today_connectivity"]
            == "RuntimeError"
        )
        freezer.tick(601)
        coord.client.pv_system_today.side_effect = None
        coord.client.pv_system_today.return_value = None
        await runtime._async_refresh_system_dashboard(force=True)
        assert sensor.extra_state_attributes["connection_method"] == "Wi-Fi"
        coord.client.pv_system_today.return_value = {"connectionDetails": []}
        await runtime._async_refresh_system_dashboard(force=True)
        assert sensor.extra_state_attributes["connection_method"] is None
        coord._selected_type_keys = {"iqevse"}
        coord.client.pv_system_today.reset_mock()
        await runtime._async_refresh_system_dashboard(force=True)
        coord.client.pv_system_today.assert_not_awaited()
        coord._selected_type_keys = None
        runtime._set_type_device_buckets({}, [])
        await runtime._async_refresh_system_dashboard(force=True)
        coord.client.pv_system_today.assert_not_awaited()
    finally:
        remove()


@pytest.mark.parametrize(
    "records,expected",
    [
        (None, {}),
        ([None, {}, {"serial_num": 123}, {"serial_num": " "}], {}),
        (
            [
                {
                    "serial_num": " GW-1 ",
                    "wifi": "true",
                    "ethernet": True,
                    "cellular": False,
                }
            ],
            {"GW-1": {"ethernet": True, "cellular": False}},
        ),
    ],
)
def test_today_connections_normalize(coordinator_factory, records, expected):
    assert (
        coordinator_factory().inventory_runtime._normalize_today_connections(
            {"connectionDetails": records}
        )
        == expected
    )


@pytest.mark.parametrize(
    "flags,expected",
    [({"ethernet": False}, None), ({"wifi": True}, "Wi-Fi"), ({}, "Ethernet")],
)
def test_today_flags_override_dashboard(coordinator_factory, flags, expected):
    coord = coordinator_factory()
    coord.inventory_runtime._set_type_device_buckets(
        {
            "envoy": {
                "count": 1,
                "devices": [
                    {
                        "name": "IQ Gateway",
                        "serial_number": "GW-1",
                        "ip": "192.0.2.10",
                        "connection_details": {"ethernet": True},
                    }
                ],
            }
        },
        ["envoy"],
    )
    coord.inventory_state._gateway_today_connections = {"GW-1": flags}
    assert (
        EnphaseGatewayConnectivityStatusSensor(coord).extra_state_attributes[
            "connection_method"
        ]
        == expected
    )


def test_today_connection_matches_dashboard_supplied_ip(coordinator_factory):
    """An inventory gateway can lack an IP that is present in dashboard details."""
    coord = coordinator_factory()
    coord.inventory_runtime._set_type_device_buckets(
        {
            "envoy": {
                "count": 1,
                "devices": [{"name": "IQ Gateway", "serial_number": "GW-1"}],
            }
        },
        ["envoy"],
    )
    coord._system_dashboard_devices_details_raw = {
        "envoy": {
            "envoys": {
                "envoys": [
                    {"name": "IQ Gateway", "serial_number": "GW-1", "ip": "192.0.2.10"},
                    {
                        "name": "IQ Gateway",
                        "serial_number": "GW-other",
                        "ip": "192.0.2.20",
                    },
                ]
            }
        }
    }
    coord.inventory_state._gateway_today_connections = {
        "GW-other": {"cellular": True},
        "GW-1": {"ethernet": True},
    }
    assert _gateway_connection_method(coord, "192.0.2.10") == "Ethernet"
    attrs = EnphaseGatewayConnectivityStatusSensor(coord).extra_state_attributes
    assert attrs["ip_address"] == "192.0.2.10"
    assert attrs["connection_method"] == "Ethernet"
    assert _gateway_connection_method(coord, "192.0.2.20") == "Cellular"


@pytest.mark.asyncio
async def test_gateway_data_update_pending_inventory(coordinator_factory, freezer):
    coord = coordinator_factory()
    runtime = coord.inventory_runtime
    coord.update_interval = None
    coord.always_update = False
    assert not hasattr(type(coord), "_gateway_data_update_pending")
    assert not hasattr(type(coord), "gateway_today_refresh_after")
    coord._async_update_data_impl = AsyncMock(return_value={})
    coord.client.devices_inventory = AsyncMock(
        return_value={
            "result": [
                {
                    "type": "envoy",
                    "devices": [
                        {
                            "name": "IQ Gateway",
                            "serial_number": "GW-1",
                            "ip": "192.0.2.10",
                            "connected": True,
                        }
                    ],
                }
            ]
        }
    )
    today = coord.client.pv_system_today = AsyncMock(
        return_value={
            "update_pending": True,
            "pending": None,
            "next_report": None,
        }
    )
    sensor = EnphaseGatewayConnectivityStatusSensor(coord)
    assert sensor.extra_state_attributes["data_update_pending"] is None
    observed = []
    remove = coord.async_add_listener(
        lambda: observed.append(sensor.extra_state_attributes["data_update_pending"])
    )
    try:
        coord._selected_type_keys = {"iqevse"}
        await runtime._async_refresh_devices_inventory()
        today.assert_not_awaited()
        coord._selected_type_keys = {"envoy"}
        coord.inventory_state._gateway_today_connections = {"GW-1": {"wifi": True}}
        await runtime._async_refresh_devices_inventory(force=True)
        await coord.async_refresh()
        assert sensor.extra_state_attributes["connection_method"] == "Wi-Fi"
        assert observed == [True]
        status = sensor.native_value
        await runtime._async_refresh_devices_inventory(force=True)
        today.assert_awaited_once_with(allow_reauth=False)
        freezer.tick(601)
        assert sensor.extra_state_attributes["data_update_pending"] is None
        today.return_value = {"update_pending": False}
        await runtime._async_refresh_devices_inventory(force=True)
        await coord.async_refresh()
        assert observed == [True, False]
        coord.inventory_state.gateway_today_refresh_after += 1
        await coord.async_refresh()
        assert observed == [True, False]
        assert sensor.native_value == status
        freezer.tick(602)
        await coord.async_refresh()
        assert observed == [True, False, None]
        coord.client.pv_system_today = None
        await runtime._async_refresh_devices_inventory(force=True)
        assert sensor.extra_state_attributes["data_update_pending"] is None
        coord.client.pv_system_today = today
        for payload in (
            {},
            {"update_pending": None},
            {"update_pending": "false"},
            {"update_pending": 1},
            None,
        ):
            freezer.tick(601)
            today.return_value = payload
            await runtime._async_refresh_devices_inventory(force=True)
            assert sensor.extra_state_attributes["data_update_pending"] is None
        freezer.tick(601)
        today.side_effect = RuntimeError("private payload")
        await runtime._async_refresh_devices_inventory(force=True)
        assert sensor.extra_state_attributes["data_update_pending"] is None
        assert sensor.native_value == status
        today.reset_mock()
        coord.client.devices_inventory.return_value = {
            "result": [{"type": "envoy", "devices": []}]
        }
        await runtime._async_refresh_devices_inventory(force=True)
        today.assert_not_awaited()
    finally:
        remove()


@pytest.fixture
def gateway_coord(coordinator_factory):
    coord = coordinator_factory()
    coord.client.devices_inventory = AsyncMock(
        return_value={
            "result": [{"type": "envoy", "devices": [{"name": "IQ Gateway"}]}]
        }
    )
    return coord


def _rate_limit():
    return ClientResponseError(
        SimpleNamespace(real_url="https://example.invalid/today"),
        (),
        status=429,
        headers={"Retry-After": "1800"},
    )


@pytest.mark.asyncio
async def test_gateway_today_retry_deadlines(
    gateway_coord, coordinator_factory, freezer
):
    coord = gateway_coord
    runtime = coord.inventory_runtime
    coord._selected_type_keys = {"envoy"}
    coord.client.devices_tree = AsyncMock(return_value={})
    coord.client.devices_details = AsyncMock(return_value={})
    today = coord.client.pv_system_today = AsyncMock(
        side_effect=[
            TimeoutError(),
            _rate_limit(),
            {"update_pending": False},
        ]
    )
    await runtime._async_refresh_devices_inventory()
    freezer.tick(31)
    assert runtime.devices_inventory_refresh_due()
    await runtime._async_refresh_devices_inventory()
    assert today.await_count == 2
    coord.client.devices_inventory.assert_awaited_once()
    runtime.record_site_today({"update_pending": True}, now=0.0)
    saved = coord.endpoint_retry_snapshot()
    assert saved["site_today"]["status"] == 429
    freezer.tick(610)
    restored = coordinator_factory()
    restored._selected_type_keys = {"envoy"}
    restored.restore_endpoint_retry(saved)
    restored.client.pv_system_today = today
    restored.client.devices_inventory = coord.client.devices_inventory
    await restored.inventory_runtime._async_refresh_devices_inventory(force=True)
    await runtime._async_refresh_devices_inventory(force=True)
    await runtime._async_refresh_system_dashboard(force=True)
    assert today.await_count == 2
    assert coord.inventory_state.gateway_data_update_pending is None
    freezer.tick(1191)
    await runtime._async_refresh_devices_inventory()
    assert today.await_count == 3
    assert coord.inventory_state.gateway_data_update_pending is False
    assert "site_today" not in coord.endpoint_retry_snapshot()


@pytest.mark.asyncio
async def test_gateway_reuses_heatpump_today_read(gateway_coord, freezer):
    coord = gateway_coord
    coord._battery_timezone = "UTC"
    hems = {
        "data": {
            "hems-devices": {
                "heat-pump": [
                    {
                        "device_type": "HEAT_PUMP",
                        "device_uid": "HP-1",
                        "name": "Heat Pump",
                    }
                ]
            }
        }
    }
    coord.client._hems_site_supported = True
    coord.client.hems_devices = AsyncMock(return_value=hems)
    coord.client.hems_energy_consumption = AsyncMock(return_value={})
    today = coord.client.pv_system_today = AsyncMock(
        return_value={"update_pending": True, "stats": [{"heatpump": [100.0]}]}
    )
    await coord.inventory_runtime._async_refresh_devices_inventory()
    today.assert_not_awaited()
    await coord.inventory_runtime._async_refresh_hems_devices()
    assert (
        coord.inventory_runtime.site_today_retry_source(inventory_due=False)
        == "heatpump"
    )
    today.assert_not_awaited()
    await coord.heatpump_runtime.async_refresh_heatpump_daily_consumption()
    today.assert_awaited_once_with(allow_reauth=False)
    assert coord.inventory_state.gateway_data_update_pending is True
    assert coord.heatpump_daily_consumption["daily_energy_wh"] == 100.0
    freezer.tick(300)
    today.side_effect = _rate_limit()
    await coord.heatpump_runtime.async_refresh_heatpump_daily_consumption(force=True)
    assert coord.inventory_state.gateway_data_update_pending is None
    freezer.tick(901)
    await coord.heatpump_runtime.async_refresh_heatpump_daily_consumption()
    assert coord.heatpump_daily_consumption == {}
    assert today.await_count == 2


@pytest.mark.asyncio
async def test_gateway_today_after_empty_hems_discovery(gateway_coord):
    coord = gateway_coord
    coord.client._hems_site_supported = True
    coord.client.hems_devices = AsyncMock(return_value={"data": {"hems-devices": {}}})
    today = coord.client.pv_system_today = AsyncMock(
        return_value={"update_pending": False}
    )
    await coord.inventory_runtime._async_refresh_devices_inventory()
    today.assert_not_awaited()
    await coord.inventory_runtime._async_refresh_hems_devices()
    today.assert_awaited_once()
    assert coord.inventory_state.gateway_data_update_pending is False


def _seed_repeated_failures(coord, freezer, monkeypatch, *families):
    """Make both battery reads due and order the retries oldest first."""
    for family in ("battery_settings", "battery_status"):
        monkeypatch.setattr(
            coord.battery_runtime, f"{family}_refresh_due", lambda: True
        )
    for family in families:
        for _ in range(2):
            coord.note_endpoint_family_failure(family, TimeoutError())
        freezer.tick(1)


@pytest.mark.asyncio
@pytest.mark.parametrize("expires_during_poll", [False, True])
async def test_gateway_today_shares_incident_retry_budget(
    gateway_coord, freezer, monkeypatch, expires_during_poll
):
    coord = gateway_coord
    coord._selected_type_keys = {"envoy"}
    runtime = coord.inventory_runtime
    today = coord.client.pv_system_today = AsyncMock(
        return_value={"update_pending": True}
    )
    await runtime._async_refresh_devices_inventory()
    _seed_repeated_failures(
        coord, freezer, monkeypatch, "battery_settings", "battery_status", "site_today"
    )
    if expires_during_poll:
        coord.note_endpoint_family_failure("site_today", _rate_limit())
        freezer.tick(1799)
    else:
        freezer.tick(610)
    coord.cloud_incident = replace(coord.cloud_incident, phase="outage")
    build_followup_plan(coord)
    freezer.tick(2)
    await runtime._async_refresh_devices_inventory()
    assert coord.client.devices_inventory.await_count == 2
    today.assert_awaited_once()
    coord.note_endpoint_family_success("battery_settings")
    build_followup_plan(coord)
    await runtime._async_refresh_devices_inventory()
    assert today.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("parent", ["cooldown", "phase_only", "deferred"])
async def test_gateway_retry_cannot_displace_runnable_families(
    gateway_coord, freezer, monkeypatch, parent
):
    coord = gateway_coord
    coord._selected_type_keys = {"envoy"}
    await coord.inventory_runtime._async_refresh_devices_inventory()
    batteries = {"battery_settings", "battery_status"}
    _seed_repeated_failures(
        coord,
        freezer,
        monkeypatch,
        "site_today",
        "battery_settings",
        "battery_status",
        "inventory_topology",
    )
    freezer.tick(610)
    if parent == "phase_only":
        coord.note_endpoint_family_success("inventory_topology")
        coord.client.phase_map_multiple_envoy = AsyncMock(return_value={})
        coord.inventory_runtime._gateway_phase_map_cache_until = None
        coord.inventory_runtime._gateway_phase_map_failure_backoff_until = None
    if parent != "deferred":
        coord.note_endpoint_family_failure("inventory_topology", _rate_limit())
    coord.cloud_incident = replace(coord.cloud_incident, phase="outage")
    plan = build_followup_plan(coord)
    admitted = {
        task.endpoint_family
        for stage in plan.stages
        for task in (*stage.parallel_tasks, *stage.ordered_tasks)
    }
    if parent == "phase_only":
        assert "inventory_topology" in admitted
    assert batteries <= admitted
    assert coord.inventory_runtime.site_today_retry_deferred


@pytest.mark.asyncio
async def test_gateway_today_untracked_timeout_waits_for_inventory(gateway_coord):
    coord = gateway_coord
    coord._selected_type_keys = {"envoy"}
    today = coord.client.pv_system_today = AsyncMock(
        side_effect=ClientResponseError(
            SimpleNamespace(real_url="https://example.invalid/today"), (), status=408
        )
    )
    await coord.inventory_runtime._async_refresh_devices_inventory()
    await coord.inventory_runtime._async_refresh_devices_inventory(force=True)
    today.assert_awaited_once()
