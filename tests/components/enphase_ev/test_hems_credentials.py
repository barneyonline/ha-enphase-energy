"""HEMS recovery uses only entry credentials and never invokes password login."""

import json
from unittest.mock import AsyncMock

import pytest

from custom_components.enphase_ev import api, diagnostics
from custom_components.enphase_ev.runtime_data import EnphaseRuntimeData
from .api_test_helpers import FakeResponse, FakeSession, make_token
from .test_heatpump_runtime import (
    _seed_heatpump_auth_test_topology,
    _site_today_payload,
)

pytestmark = pytest.mark.no_enphase_session_stubs

ACCOUNT = "synthetic-account"
FUTURE = 4102444800
MANAGER = make_token({"user_id": ACCOUNT, "exp": FUTURE})
ACCESS = make_token({"data": {"userId": ACCOUNT}, "exp": FUTURE})
EXPIRED = make_token({"user_id": ACCOUNT, "exp": 1})
OTHER = make_token({"user_id": "other", "exp": FUTURE})
CONFLICT = make_token({"user_id": ACCOUNT, "data": {"userId": "other"}, "exp": FUTURE})


class HemsRead:
    """Exercise the real client against scripted responses and observe login attempts."""

    def __init__(self, manager, access, *statuses):
        self.session = FakeSession(
            [FakeResponse(status=status, json_body={"data": {}}) for status in statuses]
        )
        self.login = AsyncMock(return_value=True)
        cookie = f"enlighten_manager_token_production={manager}" if manager else ""
        self.client = api.EnphaseEVClient(
            self.session, "SITE", access, cookie, reauth_callback=self.login
        )

    async def assert_rejected_once(self, request):
        with pytest.raises(api.Unauthorized):
            await request
        assert len(self.session.calls) == 1
        self.login.assert_not_awaited()


@pytest.mark.parametrize(
    "manager,access,expected",
    [
        (EXPIRED, ACCESS, ACCESS),
        (make_token({"user_id": ACCOUNT}), ACCESS, ACCESS),
        (EXPIRED, OTHER, None),
        (EXPIRED, CONFLICT, None),
        (EXPIRED, EXPIRED, None),
        (None, EXPIRED, None),
        (None, ACCESS, ACCESS),
        (None, "opaque", "opaque"),
        ("opaque", ACCESS, "opaque"),
        (MANAGER, ACCESS, MANAGER),
    ],
)
async def test_initial_bearer(manager, access, expected):
    read = HemsRead(manager, access, 200)
    await read.client.hems_devices()
    headers = read.session.calls[0][2]["headers"]
    assert headers.get("Authorization") == (f"Bearer {expected}" if expected else None)
    assert headers.get("username") == (
        ACCOUNT if expected in (MANAGER, ACCESS) else None
    )
    assert read.client.scheduler_bearer() == manager
    read.login.assert_not_awaited()


@pytest.mark.parametrize(
    "method,args,kwargs",
    [
        ("hems_devices", (), {}),
        ("hems_heatpump_state", ("HP",), {}),
        (
            "hems_energy_consumption",
            (),
            {"start_at": "2026-12-22", "end_at": "2026-12-23", "timezone": "UTC"},
        ),
    ],
)
async def test_retry_only_one_read_with_distinct_account_bound_access(
    method, args, kwargs
):
    read = HemsRead(MANAGER, ACCESS, 401, 200)
    await getattr(read.client, method)(*args, **kwargs)
    first, second = read.session.calls
    assert first[:2] == second[:2]
    assert first[0] == "GET"
    original = first[2]["headers"]
    retry = second[2]["headers"]
    assert original["Authorization"] == f"Bearer {MANAGER}"
    assert retry["Authorization"] == f"Bearer {ACCESS}"
    assert retry["username"] == ACCOUNT
    assert retry["requestId"] != original["requestId"]
    assert retry["Cookie"] == original["Cookie"]
    assert read.client.scheduler_bearer() == MANAGER
    read.login.assert_not_awaited()


@pytest.mark.parametrize(
    "manager,access",
    [
        (MANAGER, MANAGER),
        (MANAGER, EXPIRED),
        (MANAGER, OTHER),
        (MANAGER, CONFLICT),
        (MANAGER, None),
        (MANAGER, "opaque"),
        ("opaque", ACCESS),
        (None, ACCESS),
        (MANAGER, make_token({"user_id": ACCOUNT})),
        (EXPIRED, ACCESS),
    ],
)
async def test_no_unsafe_retry(manager, access):
    read = HemsRead(manager, access, 401)
    await read.assert_rejected_once(read.client.hems_devices())


@pytest.mark.parametrize("delay", ["120", "invalid"])
async def test_retry_after_prevents_retry(delay):
    read = HemsRead(MANAGER, ACCESS, 401)
    read.session._responses[0].headers["Retry-After"] = delay
    await read.assert_rejected_once(read.client.hems_devices())


async def test_credentials_replaced_during_request(monkeypatch):
    read = HemsRead(MANAGER, ACCESS, 401)
    request = read.session.request

    def rotate(*args, **kwargs):
        read.client.update_credentials(cookie="session=changed")
        return request(*args, **kwargs)

    monkeypatch.setattr(read.session, "request", rotate)
    await read.assert_rejected_once(read.client.hems_devices())


@pytest.mark.parametrize(
    "method,host,allow_replay",
    [
        ("POST", "hems-integration.enphaseenergy.com", True),
        ("GET", "hems-integration.enphaseenergy.com", False),
        ("GET", "other.invalid", True),
    ],
)
async def test_retry_scope(method, host, allow_replay):
    read = HemsRead(MANAGER, ACCESS, 401)
    await read.assert_rejected_once(
        read.client._json(
            method,
            f"https://{host}/api/v1/hems/SITE/hems-devices",
            headers=read.client._hems_headers,
            allow_reauth=False,
            allow_replay=allow_replay,
            hems_token_fallback=True,
        ),
    )


async def test_credentials_changed_during_response_cleanup(monkeypatch):
    read = HemsRead(MANAGER, ACCESS, 401)

    async def rotate(response, *args):
        read.client.update_credentials(eauth=OTHER)

    monkeypatch.setattr(FakeResponse, "__aexit__", rotate)
    await read.assert_rejected_once(read.client.hems_devices())
    assert not read.client._hems_credential_diagnostics["fallback_attempted"]


async def test_retry_builds_username_from_selected_bearer():
    manager = make_token({"user_id": f" {ACCOUNT} ", "exp": FUTURE})
    read = HemsRead(manager, ACCESS, 401, 200)
    await read.client.hems_devices()
    first, retry = read.session.calls
    assert first[2]["headers"]["username"] == f" {ACCOUNT} "
    assert retry[2]["headers"]["username"] == ACCOUNT


async def test_successful_alternate_restores_inventory(coordinator_factory):
    read = HemsRead(MANAGER, ACCESS, 401, 200)
    read.session._responses[-1]._json_body = {
        "data": {
            "hems-devices": {
                "heat-pump": [{"device-uid": "HP-1", "device-type": "HEAT_PUMP"}]
            }
        }
    }
    coord = coordinator_factory(client=read.client)
    coord._hems_auth_failure_count = 2
    read.client._hems_site_supported = True
    await coord.inventory_runtime._async_refresh_hems_devices(force=True)
    assert coord._hems_auth_failure_count == 0
    assert coord._hems_auth_last_success_utc is not None
    assert not coord._hems_auth_circuit_active()
    assert len(read.session.calls) == 2
    read.login.assert_not_awaited()


async def test_missing_energy_split_does_not_reset_failures(coordinator_factory):
    coord = coordinator_factory(serials=[])
    _seed_heatpump_auth_test_topology(coord)
    coord.client.pv_system_today = AsyncMock(return_value=_site_today_payload(100.0))
    coord.client.hems_energy_consumption = AsyncMock(return_value=None)
    coord._hems_auth_failure_count = 2
    await coord.heatpump_runtime._async_refresh_heatpump_daily_consumption(force=True)
    coord.client.hems_energy_consumption.assert_awaited_once()
    assert coord._hems_auth_failure_count == 2
    assert coord._hems_auth_last_success_utc is None


async def test_failed_retry_opens_circuit_and_exports_safe_selection(
    hass, config_entry, coordinator_factory, caplog
):
    read = HemsRead(MANAGER, ACCESS, 401, 401)
    coord = coordinator_factory(client=read.client)
    config_entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    before = await diagnostics.async_get_config_entry_diagnostics(hass, config_entry)
    assert (
        before["coordinator"]["hems_credential_selection"]["source"] == "not_attempted"
    )
    read.client._hems_site_supported = True
    await coord.inventory_runtime._async_refresh_hems_devices(force=True)
    assert coord._hems_auth_failure_count == 1
    assert coord._hems_auth_circuit_active()
    assert len(read.session.calls) == 2
    read.login.assert_not_awaited()
    exported = await diagnostics.async_get_config_entry_diagnostics(hass, config_entry)
    selection = exported["coordinator"]["hems_credential_selection"]
    assert set(selection["candidates"]) == {"stored_manager", "stored_access"}
    assert "retained_candidate_excluded" not in selection
    assert selection["source"] == "stored_access"
    assert selection["fallback_attempted"] is True
    assert selection["account_match"] == "match"
    assert selection["candidates"]["stored_manager"]["expiry"] == "not_expired"
    assert selection["candidates"]["stored_access"]["expiry"] == "not_expired"
    for secret in (MANAGER, ACCESS, ACCOUNT):
        assert secret not in json.dumps(exported) + caplog.text


@pytest.mark.parametrize("status", [200, 404])
async def test_events_do_not_reset_hems_failures(
    status, coordinator_factory, monkeypatch
):
    coord = coordinator_factory(serials=[])
    _seed_heatpump_auth_test_topology(coord)
    runtime = coord.heatpump_runtime
    for name in (
        "_async_refresh_heatpump_runtime_state",
        "_async_refresh_heatpump_daily_consumption",
        "_async_refresh_heatpump_power",
    ):
        monkeypatch.setattr(runtime, name, AsyncMock())
    read = HemsRead(MANAGER, ACCESS, status)
    coord.client.heat_pump_events_json = read.client.heat_pump_events_json
    coord.client.show_livestream = None
    coord._hems_auth_failure_count = 5
    coord._hems_auth_last_success_utc = None
    await runtime.async_ensure_heatpump_runtime_diagnostics(force=True)
    assert "Authorization" not in read.session.calls[0][2]["headers"]
    assert coord._hems_auth_last_success_utc is None
    assert coord._hems_auth_failure_count == 5
