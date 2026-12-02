"""Tests for cloud Activation grid profile runtime and API helpers."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
import pytest
from homeassistant.exceptions import ConfigEntryAuthFailed, ServiceValidationError

from custom_components.enphase_ev import api
from custom_components.enphase_ev.api_client import common as api_common
from custom_components.enphase_ev.api_client.errors import ActivationSessionExpired
from custom_components.enphase_ev.api import (
    ActivationAccessDenied,
    EnphaseLoginWallUnauthorized,
    InvalidPayloadError,
    OptionalEndpointUnavailable,
    Unauthorized,
)
from custom_components.enphase_ev.coordinator import EnphaseCoordinator
from custom_components.enphase_ev.grid_profile_runtime import (
    ACTIVATION_GRID_PROFILE_CATALOG_FAMILY,
    ACTIVATION_GRID_PROFILE_FAMILY,
    ACTIVATION_GRID_PROFILE_RECORD_FAMILY,
    ALL_PROFILES_OPTION,
    COMMONLY_USED_OPTION,
    SUPPORT_CONFIRMED,
    SUPPORT_DENIED,
    SUPPORT_READ_ONLY,
    SUPPORT_SESSION_EXPIRED,
    SUPPORT_UNKNOWN,
    SUPPORT_UNAVAILABLE,
    ActivationRegion,
    GatewayGridProfileTarget,
    GridProfile,
    GridProfileRuntime,
    _clean_text,
    _coerce_bool,
    _group_matches_region,
)
from custom_components.enphase_ev.sensor import _grid_profile_sensor_discovery


class _DefaultSession:
    cookie_jar = SimpleNamespace(filter_cookies=lambda _url: {})


def _make_api_client() -> api.EnphaseEVClient:
    return api.EnphaseEVClient(_DefaultSession(), "3381244", "TOKEN", "COOKIE")


async def test_activation_auth_bootstraps_embedded_settings_token() -> None:
    client = _make_api_client()
    client.update_credentials(
        cookie="session=current; enlighten_manager_token_production=stale"
    )
    token = "header.payload.signature"
    client._text = AsyncMock(  # noqa: SLF001
        return_value=(
            '<iframe src="/app/activation_ui/?locale=en-AU&amp;token='
            f'{token}&amp;siteid=3381244&amp;gridprofile=gridprofile"></iframe>'
        )
    )

    assert await client.async_prepare_activation_auth() is True
    assert await client.async_prepare_activation_auth() is True

    headers = client._activation_headers()  # noqa: SLF001
    assert headers["Authorization"] == f"Bearer {token}"
    assert headers["Referer"] == (
        "https://enlighten.enphaseenergy.com/app/activation_ui/"
        f"?locale=en-AU&token={token}&siteid=3381244&gridprofile=gridprofile"
    )
    assert headers["Cookie"] == (
        f"session=current; enlighten_manager_token_production={token}"
    )
    client._text.assert_awaited_once()  # type: ignore[attr-defined]


def test_activation_auth_parser_handles_protocol_relative_and_malformed_urls() -> None:
    token = "header.payload.signature"
    assert api._activation_context_from_settings_html(  # noqa: SLF001
        "//enlighten.enphaseenergy.com/app/activation_ui/"
        f"?locale=en-AU&token={token}&siteid=3381244"
    ) == (
        token,
        "https://enlighten.enphaseenergy.com/app/activation_ui/"
        f"?locale=en-AU&token={token}&siteid=3381244",
    )
    assert (
        api._activation_context_from_settings_html(  # noqa: SLF001
            f"https://example.com/app/activation_ui/?token={token}"
        )
        is None
    )
    assert (
        api._activation_context_from_settings_html(  # noqa: SLF001
            f"https://enlighten.enphaseenergy.com/not-activation/?token={token}"
        )
        is None
    )
    with patch.object(api_common, "URL", side_effect=ValueError):
        assert (
            api._activation_context_from_settings_html(  # noqa: SLF001
                f"/app/activation_ui/?token={token}"
            )
            is None
        )


def test_activation_auth_parser_handles_current_cross_origin_launch_script() -> None:
    token = "header.payload.signature"
    payload = f"""
        <div class="modern_block">
          <h4>Gateway - 122532006376</h4>
          Grid Profile: AS/NZS 4777.2: 2020 Australia A Region
          <button onclick="showGridProfileModal('122532006376')">Change</button>
        </div>
        <script>
          showGridProfileModal = function(serialnum) {{
            var token = "{token}";
            document.getElementById("myFrame").src =
              `https://activations-ui.enphaseenergy.com?locale=en-AU&amp;token=${{token}}&amp;siteid=3381244&amp;gridprofile=gridprofile&amp;envoyserialnumber=${{serialnum}}`;
          }};
        </script>
    """

    assert api._activation_context_from_settings_html(payload) == (  # noqa: SLF001
        token,
        "https://activations-ui.enphaseenergy.com/"
        f"?locale=en-AU&token={token}&siteid=3381244&gridprofile=gridprofile"
        "&envoyserialnumber=122532006376",
    )
    assert api._activation_grid_profiles_from_settings_html(
        payload
    ) == [  # noqa: SLF001
        ("122532006376", "AS/NZS 4777.2: 2020 Australia A Region")
    ]


async def test_activation_auth_bootstrap_caches_settings_profile_labels() -> None:
    client = _make_api_client()
    token = "header.payload.signature"
    settings_html = f"""
            <div><h4>Gateway - 122532006376</h4>
            Grid Profile: Australia A Region <button>Change</button></div>
            <button onclick="showGridProfileModal('122532006376')">Change</button>
            <script>var token = "{token}";
            const url = `https://activations-ui.enphaseenergy.com/?token=${{token}}&envoyserialnumber=${{serialnum}}`;</script>
        """
    client._text = AsyncMock(return_value=settings_html)  # noqa: SLF001

    assert await client.async_prepare_activation_auth()
    assert client.activation_settings_grid_profiles() == [
        ("122532006376", "Australia A Region")
    ]
    assert client._activation_headers(write=True)["Origin"] == (  # noqa: SLF001
        "https://activations-ui.enphaseenergy.com"
    )


async def test_forced_bootstrap_keeps_tokenless_labels_after_cached_jwt_expires():
    client = _make_api_client()
    client._activation_token = "header.eyJleHAiOjF9.signature"
    client._text = AsyncMock(
        return_value=(
            "<div><h4>Gateway - 122532006376</h4>"
            "Grid Profile: Australia A Region <button>Change</button></div>"
        )
    )

    assert not await client.async_prepare_activation_auth(force=True)
    client._activation_headers()

    assert client._activation_token is None
    assert client.activation_settings_grid_profiles() == [
        ("122532006376", "Australia A Region")
    ]


@pytest.mark.parametrize("case", ["renew-once", "renew-twice", "retired", "late-401"])
async def test_settings_bootstrap_discards_stale_session_responses(case):
    from custom_components.enphase_ev.api_client.common import runtime_read_scope

    client = _make_api_client()
    active = True

    async def read_settings(*_args, **_kwargs):
        nonlocal active
        settings_read = client._text.await_count
        if case == "retired":
            active = False
        elif settings_read == 1 or case == "renew-twice":
            client.credential_revision += 1
        if case == "late-401":
            client._activation_token = "new.session.signature"
            raise api.Unauthorized()
        return (
            f"<div><h4>Gateway - 122532006376</h4>Grid Profile: Profile {settings_read}"
            " <button>Change</button></div>"
        )

    client._text = AsyncMock(side_effect=read_settings)
    if case == "retired":
        with pytest.raises(asyncio.CancelledError), runtime_read_scope(lambda: active):
            await client.async_prepare_activation_auth(force=True)
    else:
        assert not await client.async_prepare_activation_auth(force=True)

    if case == "renew-once":
        assert client.activation_settings_grid_profiles() == [
            ("122532006376", "Profile 2")
        ]
    else:
        assert client.activation_settings_grid_profiles() == []
    if case == "late-401":
        assert client._activation_token == "new.session.signature"


def test_activation_auth_parser_rejects_incomplete_cross_origin_template() -> None:
    token = "header.payload.signature"
    payload = (
        f'<script>const token = "{token}"; '
        "const url = `https://activations-ui.enphaseenergy.com/"
        "?token=${token}&envoyserialnumber=${serialnum}`;</script>"
    )

    assert api._activation_context_from_settings_html(payload) is None  # noqa: SLF001
    assert (
        api._activation_grid_profiles_from_settings_html(  # noqa: SLF001
            "<h4>Gateway - serial</h4>Grid Profile: <button>Change</button>"
        )
        == []
    )

    complete_payload = payload.replace(
        "</script>",
        "<button onclick=\"showGridProfileModal('gateway')\">Change</button></script>",
    )
    with patch.object(api_common, "URL", side_effect=ValueError):
        assert (  # noqa: SLF001
            api._activation_context_from_settings_html(complete_payload) is None
        )
    with patch.object(
        api_common,
        "URL",
        return_value=SimpleNamespace(
            host="example.com",
            path="/",
            query={"token": token},
        ),
    ):
        assert (  # noqa: SLF001
            api._activation_context_from_settings_html(complete_payload) is None
        )


def test_activation_auth_expired_cached_token_uses_stored_fallback() -> None:
    client = _make_api_client()
    client._activation_token = "header.eyJleHAiOjF9.signature"  # noqa: SLF001
    client._activation_settings_grid_profiles = [  # noqa: SLF001
        ("gateway", "Old profile")
    ]

    assert client._activation_auth_token() == "TOKEN"  # noqa: SLF001
    assert client._activation_token is None  # noqa: SLF001
    assert client._activation_referer is None  # noqa: SLF001
    assert client.activation_settings_grid_profiles() == []


@pytest.mark.parametrize(
    "payload",
    [
        "<html>No Activation UI</html>",
        '<iframe src="/app/activation_ui/?token=not-a-jwt"></iframe>',
    ],
)
async def test_activation_auth_bootstrap_preserves_fallback_without_valid_token(
    payload: str,
) -> None:
    client = _make_api_client()
    client.update_credentials(eauth="access-token", cookie="session=current")
    client._text = AsyncMock(return_value=payload)  # noqa: SLF001

    assert await client.async_prepare_activation_auth() is False
    headers = client._activation_headers()  # noqa: SLF001
    assert headers["Authorization"] == "Bearer access-token"
    assert headers["Cookie"] == "session=current"


@pytest.mark.parametrize(
    "rejection",
    [
        Unauthorized("expired"),
        aiohttp.ClientResponseError(None, (), status=403),
    ],
)
async def test_activation_request_rebootstraps_rejected_cached_token(
    rejection: Exception,
) -> None:
    client = _make_api_client()
    client.update_credentials(eauth="fallback", cookie="session=current")
    client._activation_token = "old.header.signature"  # noqa: SLF001
    client._activation_referer = (
        "https://enlighten.enphaseenergy.com/old"  # noqa: SLF001
    )
    new_token = "new.header.signature"
    client._text = AsyncMock(  # noqa: SLF001
        return_value=(
            '<iframe src="/app/activation_ui/?token='
            f'{new_token}&amp;siteid=3381244"></iframe>'
        )
    )
    client._json = AsyncMock(  # noqa: SLF001
        side_effect=[rejection, {"activation": "available"}]
    )

    assert await client.async_get_activation_record() == {"activation": "available"}

    assert client._json.await_count == 2  # type: ignore[attr-defined]
    first_headers = client._json.await_args_list[0].kwargs[  # type: ignore[attr-defined]
        "headers"
    ]
    second_headers = client._json.await_args_list[1].kwargs[  # type: ignore[attr-defined]
        "headers"
    ]
    assert first_headers["Authorization"] == "Bearer old.header.signature"
    assert second_headers["Authorization"] == f"Bearer {new_token}"
    assert second_headers["Cookie"] == (
        f"session=current; enlighten_manager_token_production={new_token}"
    )
    client._text.assert_awaited_once()  # type: ignore[attr-defined]


async def test_activation_auth_bootstrap_soft_fails_when_settings_unavailable() -> None:
    client = _make_api_client()
    client._text = AsyncMock(side_effect=asyncio.TimeoutError())  # noqa: SLF001

    assert await client.async_prepare_activation_auth() is False
    assert (
        client._activation_headers()["Authorization"] == "Bearer TOKEN"
    )  # noqa: SLF001


async def test_activation_auth_bootstrap_propagates_rate_limit() -> None:
    client = _make_api_client()
    error = aiohttp.ClientResponseError(
        None, (), status=429, headers={"Retry-After": "600"}
    )
    client._text = AsyncMock(side_effect=error)

    with pytest.raises(aiohttp.ClientResponseError) as caught:
        await client.async_prepare_activation_auth()
    assert caught.value.__cause__ is error


async def test_grid_profile_bootstrap_throttling_preserves_profile(
    grid_profile_coordinator_factory,
) -> None:
    from .test_control_updates import _set_grid_profile_gateway_inventory

    coordinator = grid_profile_coordinator_factory(serials=[])
    _set_grid_profile_gateway_inventory(coordinator, "122532006376")
    runtime = coordinator.grid_profile_runtime
    runtime.support_state = SUPPORT_CONFIRMED
    runtime.installer_access_ever_confirmed = True
    runtime.current_profile_name = "Australia A Region"
    client = coordinator.client
    client._text = AsyncMock(
        side_effect=aiohttp.ClientResponseError(
            SimpleNamespace(real_url="https://example.invalid/settings"),
            (),
            status=429,
            headers={"Retry-After": "7200"},
        )
    )
    fixture = _FakeGridProfileClient()
    fixture.activation_record["envoys"][0]["grid_profile_name"] = "Australia A Region"
    client.async_get_activation_record = AsyncMock(
        return_value=fixture.activation_record
    )
    client.async_get_activation_device_list = AsyncMock(
        side_effect=fixture.async_get_activation_device_list
    )

    result = await runtime.async_refresh(force=True, load_profiles=False)
    await runtime.async_refresh(load_profiles=False)

    assert result.support_state == SUPPORT_CONFIRMED
    assert runtime.current_profile_display() == "Australia A Region"
    health = coordinator._endpoint_family_state(ACTIVATION_GRID_PROFILE_FAMILY)
    assert not health.cooldown_active
    assert client._activation_read_retry_until["settings"] > time.monotonic()
    client._text.assert_awaited_once()
    client.async_get_activation_device_list.assert_awaited_once()


async def test_throttled_first_grid_profile_probe_recovers(coordinator_factory):
    from custom_components.enphase_ev.const import OPT_GRID_PROFILE_CONTROLS_ENABLED

    coordinator = coordinator_factory()
    coordinator.config_entry = SimpleNamespace(
        options={OPT_GRID_PROFILE_CONTROLS_ENABLED: True}
    )
    runtime = coordinator.grid_profile_runtime
    assert runtime.support_state == SUPPORT_UNKNOWN
    client = coordinator.client
    client._text = AsyncMock(return_value="")
    client.async_get_activation_reference_data = AsyncMock(
        return_value={"country_regions": {}}
    )
    client.async_get_activation_record = AsyncMock(return_value={})
    client.async_get_activation_device_list = AsyncMock(
        side_effect=aiohttp.ClientResponseError(
            SimpleNamespace(real_url="https://example.invalid/devices/list"),
            (),
            status=429,
            headers={"Retry-After": "600"},
        )
    )

    await coordinator.async_refresh_grid_profile_metadata(force=True)

    assert runtime.support_state == SUPPORT_UNAVAILABLE
    health = coordinator._endpoint_family_state(ACTIVATION_GRID_PROFILE_FAMILY)
    assert health.last_status == 429
    client.async_get_activation_device_list.reset_mock()
    client.async_get_activation_device_list.side_effect = None
    client.async_get_activation_device_list.return_value = {}

    steady_refresh = SimpleNamespace(first_refresh=False)
    coordinator._schedule_grid_profile_metadata_refresh(steady_refresh)
    await coordinator._grid_profile_metadata_task
    client.async_get_activation_device_list.assert_not_awaited()

    health.next_retry_mono = 0.0
    coordinator._schedule_grid_profile_metadata_refresh(steady_refresh)
    await coordinator._grid_profile_metadata_task
    client.async_get_activation_device_list.assert_awaited_once()
    assert runtime.support_state == SUPPORT_CONFIRMED


async def test_activation_api_helpers_use_cloud_payloads() -> None:
    client = _make_api_client()
    client._activation_token = "TOKEN"  # noqa: SLF001
    modern_referer = "https://activations-ui.enphaseenergy.com/?system_id=3381244"
    client._activation_referer = modern_referer  # noqa: SLF001
    calls: list[tuple[str, str, dict[str, Any]]] = []
    profile_catalog = {
        "grid_profiles": {
            "VIC, AU": [
                {
                    "profile_id": "agf:example",
                    "name": "Australia A Region",
                    "pel_enabled": False,
                    "is_277v_compatible": False,
                    "is_208v_compatible": False,
                }
            ],
        },
    }

    async def fake_json(method: str, url: str, **kwargs: Any) -> object:
        calls.append((method, url, kwargs))
        if method == "GET" and url.endswith("/systems/3381244/devices/list"):
            return [
                {
                    "envoyCombiner": {"IQ Gateway": ["122532006376"]},
                    "envoyGridProfile": {
                        "selected_profile_id": "agf:6643fae616246153786f318b",
                        "requested_profile_id": None,
                    },
                    "ensembleEnvoy": True,
                }
            ]
        if method == "POST" and url.endswith("/grid_profiles_filtered"):
            return profile_catalog
        if method == "PUT":
            return [
                {
                    "serial_num": "122532006376",
                    "part_num": "800-00649-r01",
                    "grid_profile": {
                        "selected_profile_id": "agf:6643fae616246153786f318b",
                        "requested_profile_id": "agf:6643fae616246153786f318b",
                    },
                }
            ]
        return {"ok": True}

    client._json = fake_json  # type: ignore[method-assign]

    await client.async_get_activation_reference_data()
    await client.async_get_activation_record()
    devices_response = await client.async_get_activation_device_list()
    catalog_response = await client.async_get_grid_profiles_filtered(
        country="AU",
        state="VIC",
        commonly_used=False,
    )
    assert catalog_response == profile_catalog
    apply_response = await client.async_apply_grid_profile(
        gateway_serial="122532006376",
        part_num="800-00555-r01",
        ensemble_envoy=True,
        profile_id="agf:6643fae616246153786f318b",
    )
    assert apply_response == {
        "envoys": [
            {
                "serial_num": "122532006376",
                "part_num": "800-00649-r01",
                "grid_profile": {
                    "selected_profile_id": "agf:6643fae616246153786f318b",
                    "requested_profile_id": "agf:6643fae616246153786f318b",
                },
            }
        ]
    }
    assert devices_response == {
        "devices": [
            {
                "envoyCombiner": {"IQ Gateway": ["122532006376"]},
                "envoyGridProfile": {
                    "selected_profile_id": "agf:6643fae616246153786f318b",
                    "requested_profile_id": None,
                },
                "ensembleEnvoy": True,
            }
        ]
    }

    reference = calls[0]
    assert reference[0] == "GET"
    assert reference[1] == (
        "https://api.enphaseenergy.com/api/v4/details/reference_data"
    )
    assert reference[2]["headers"]["enlm-token"] == "TOKEN"
    assert reference[2]["allow_redirects"] is False

    activation_record = calls[1]
    assert activation_record[0] == "GET"
    assert activation_record[1].endswith(
        "/service/activation_backend/api/gateway/v4/activations/3381244"
    )
    assert activation_record[2]["params"] == {"expand": "owner,host"}
    assert activation_record[2]["headers"]["Authorization"] == "Bearer TOKEN"

    envoys = calls[2]
    assert envoys[0] == "GET"
    assert envoys[1].endswith(
        "/service/activation_backend/api/gateway/v4/systems/3381244/devices/list"
    )
    assert envoys[2]["headers"]["Authorization"] == "Bearer TOKEN"

    profiles = calls[3]
    assert profiles[0] == "POST"
    assert profiles[1] == (
        "https://enlighten.enphaseenergy.com/service/activation_backend_ms/api/v4/"
        "systems/3381244/grid_profiles_filtered"
    )
    assert profiles[2]["json"] == {
        "commonly_used": False,
        "country": "AU",
        "state": "VIC",
    }
    assert profiles[2]["headers"]["Authorization"] == "Bearer TOKEN"
    assert profiles[2]["headers"]["Origin"] == "https://enlighten.enphaseenergy.com"
    assert profiles[2]["headers"]["Referer"] == modern_referer
    assert profiles[2]["allow_redirects"] is False

    apply = calls[4]
    assert apply[0] == "PUT"
    assert apply[1].endswith(
        "/service/activation_backend/api/gateway/v4/systems/3381244/envoys"
    )
    assert apply[2]["json"] == [
        {
            "grid_profile_id": "agf:6643fae616246153786f318b",
            "serial_num": "122532006376",
            "part_num": "800-00555-r01",
            "ensemble_envoy": True,
        }
    ]
    assert apply[2]["allow_empty_success"] is True
    await client.async_apply_grid_profile(
        gateway_serial="122532006376",
        part_num=None,
        ensemble_envoy=True,
        profile_id="agf:6643fae616246153786f318b",
    )
    assert calls[5][2]["json"] == [
        {
            "grid_profile_id": "agf:6643fae616246153786f318b",
            "serial_num": "122532006376",
            "ensemble_envoy": True,
        }
    ]


@pytest.mark.parametrize(
    ("error", "expected_exception"),
    [
        (Unauthorized("denied"), ActivationAccessDenied),
        (
            InvalidPayloadError(
                "invalid Activation payload",
                endpoint="/activation",
                status=200,
                content_type="application/json",
                failure_kind="json_decode",
            ),
            OptionalEndpointUnavailable,
        ),
    ],
)
async def test_activation_api_distinguishes_access_denial_from_payload_failure(
    error: Exception,
    expected_exception: type[Exception],
) -> None:
    client = _make_api_client()
    client._json = AsyncMock(side_effect=error)

    with pytest.raises(expected_exception) as raised:
        await client.async_get_activation_record()

    if expected_exception is OptionalEndpointUnavailable:
        assert not isinstance(raised.value, ActivationAccessDenied)


@pytest.mark.parametrize(
    ("error", "expected_exception"),
    [
        (
            EnphaseLoginWallUnauthorized(
                endpoint="/activation",
                request_label="GET /activation",
            ),
            ActivationSessionExpired,
        ),
        (
            aiohttp.ClientResponseError(None, (), status=403),
            ActivationAccessDenied,
        ),
        (
            aiohttp.ClientResponseError(None, (), status=500),
            aiohttp.ClientResponseError,
        ),
    ],
)
async def test_activation_api_classifies_http_access_failures(
    error: Exception,
    expected_exception: type[Exception],
) -> None:
    client = _make_api_client()
    client._json = AsyncMock(side_effect=error)
    client.async_prepare_activation_auth = AsyncMock(return_value=True)

    with pytest.raises(expected_exception):
        await client.async_get_activation_record()


async def test_activation_api_validates_response_shapes() -> None:
    client = _make_api_client()
    client._json = AsyncMock(return_value=[])

    with pytest.raises(OptionalEndpointUnavailable):
        await client.async_get_activation_record()

    client._json = AsyncMock(return_value={"devices": []})
    assert await client.async_get_activation_device_list() == {"devices": []}
    client._json = AsyncMock(return_value={"envoys": []})
    assert await client.async_apply_grid_profile(
        gateway_serial="122532006376",
        part_num=None,
        ensemble_envoy=True,
        profile_id="agf:test",
    ) == {"envoys": []}

    client._json = AsyncMock(return_value="invalid")
    with pytest.raises(OptionalEndpointUnavailable):
        await client.async_get_activation_device_list()
    with pytest.raises(OptionalEndpointUnavailable):
        await client.async_apply_grid_profile(
            gateway_serial="122532006376",
            part_num=None,
            ensemble_envoy=True,
            profile_id="agf:test",
        )


class _FakeGridProfileClient:
    def __init__(self) -> None:
        self.activation_auth_prepare_requests = 0
        self.activation_auth_prepare_forces: list[bool] = []
        self.settings_grid_profiles: list[tuple[str, str]] = []
        self.profile_requests: list[tuple[str, str, bool]] = []
        self.apply_requests: list[dict[str, object]] = []
        self.reference_payload: dict[str, object] = {
            "country_regions": {
                "AU": [
                    {
                        "id": 14,
                        "countryCode": "AU",
                        "regionCode": "VIC",
                        "regionName": "Victoria",
                    }
                ],
                "NZ": [
                    {
                        "id": 1,
                        "countryCode": "NZ",
                        "regionCode": "WGN",
                        "regionName": "Wellington",
                    }
                ],
            }
        }
        self.activation_record: dict[str, object] = {
            "system": {"countryCode": "AU"},
            "address": {"state": "VIC", "country": "AU"},
            "envoys": [
                {
                    "serial_num": "122532006376",
                    "part_num": "800-00555-r01",
                    "ensemble_envoy": True,
                    "grid_profile_id": "agf:common",
                    "grid_profile_name": (
                        "AS/NZS 4777.2: 2020 Australia A Region (1.3.12)"
                    ),
                }
            ],
        }
        self.profile_payload: dict[str, object] = {
            "grid_profiles": {
                "ACT, AU": [
                    {
                        "name": "Australian Capital Territory Profile",
                        "profile_id": "agf:act",
                        "pel_enabled": False,
                    }
                ],
                "VIC, AU": [
                    {
                        "name": "AS/NZS 4777.2: 2020 Australia A Region (1.3.12)",
                        "profile_id": "agf:common",
                        "pel_enabled": False,
                    },
                    {
                        "name": (
                            "AS/NZS 4777.2: 2020 Australia A Region "
                            "0 kW Export (1.3.9)"
                        ),
                        "profile_id": "agf:export",
                        "pel_enabled": True,
                    },
                ],
            },
            "recommended_profile": {"profile_id": "agf:common"},
        }
        self.common_profile_payload: dict[str, object] = {
            "title": {
                "country": "AU",
                "state": "VIC",
                "commonly_used": True,
            },
            "grid_profiles": {
                "VIC, AU": [
                    {
                        "name": (
                            "AS/NZS 4777.2: 2020 Australia A Region "
                            "0 kW Export (1.3.9)"
                        ),
                        "profile_id": "agf:export",
                        "pel_enabled": True,
                    }
                ]
            },
            "recommended_profile": {
                "name": "AS/NZS 4777.2: 2020 Australia A Region (1.3.12)",
                "profile_id": "agf:common",
                "pel_enabled": False,
                "is_277v_compatible": False,
            },
        }
        self.activation_devices_payload: dict[str, object] | None = None
        self.dashboard_summary_payload: dict[str, object] | None = None
        self.dashboard_summary_requests = 0
        self.reference_requests = 0
        self.activation_record_requests = 0
        self.activation_device_requests = 0

    async def async_prepare_activation_auth(self, *, force: bool = False) -> bool:
        self.activation_auth_prepare_requests += 1
        self.activation_auth_prepare_forces.append(force)
        return True

    def activation_settings_grid_profiles(self) -> list[tuple[str, str]]:
        return list(self.settings_grid_profiles)

    async def async_get_activation_reference_data(self) -> dict[str, object]:
        self.reference_requests += 1
        return self.reference_payload

    async def async_get_activation_record(self) -> dict[str, object]:
        self.activation_record_requests += 1
        return self.activation_record

    async def async_get_activation_device_list(self) -> dict[str, object]:
        self.activation_device_requests += 1
        if self.activation_devices_payload is not None:
            return self.activation_devices_payload
        envoys = self.activation_record.get("envoys")
        if not isinstance(envoys, list):
            return {"devices": []}
        records: list[dict[str, object]] = []
        for envoy in envoys:
            if not isinstance(envoy, dict):
                continue
            record = dict(envoy)
            serial = record.pop("serial_num", None)
            ensemble = record.pop("ensemble_envoy", None)
            profile_id = record.pop("grid_profile_id", None)
            profile_name = record.pop("grid_profile_name", None)
            device_record: dict[str, object] = {
                "envoyCombiner": {"IQ Gateway": [serial]} if serial else {},
                "ensembleEnvoy": ensemble,
            }
            if profile_id or profile_name:
                device_record["envoyGridProfile"] = {
                    "selected_profile_id": profile_id,
                    "selected_grid_profile_name": profile_name,
                    "requested_profile_id": record.pop("requested_profile_id", None),
                }
            records.append(device_record)
        return {"devices": records}

    async def system_dashboard_summary(
        self, *, allow_reauth: bool = True
    ) -> dict[str, object] | None:
        self.dashboard_summary_requests += 1
        return self.dashboard_summary_payload

    async def async_get_grid_profiles_filtered(
        self,
        *,
        country: str,
        state: str,
        commonly_used: bool,
    ) -> dict[str, object]:
        self.profile_requests.append((country, state, commonly_used))
        if commonly_used:
            return self.common_profile_payload
        return self.profile_payload

    async def async_apply_grid_profile(self, **kwargs: object) -> dict[str, object]:
        before_write = kwargs.pop("before_write", None)
        if callable(before_write):
            before_write()
        self.apply_requests.append(kwargs)
        return {"accepted": True}


class _FakeGridInventoryView(SimpleNamespace):
    def verified_primary_fallback_gateway_identity(self) -> tuple[str | None, bool]:
        return self.verified_primary_gateway_identity()

    def verified_gateway_identity(self, _serial: str) -> tuple[str | None, bool]:
        return self.verified_primary_gateway_identity()


class _FakeCoordinator:
    def __init__(self, client: _FakeGridProfileClient) -> None:
        self.client = client
        self.inventory_view = _FakeGridInventoryView(
            verified_primary_gateway_identity=lambda: (None, False)
        )
        self.battery_country_code = None
        self.battery_region = None
        self.successes: list[str] = []
        self.record_successes: list[str] = []
        self.catalog_successes: list[str] = []
        self.failures: list[tuple[str, Exception]] = []
        self.listener_updates = 0

    def _endpoint_family_should_run(self, _family: str, *, force: bool = False) -> bool:
        return True

    def _note_endpoint_family_success(
        self,
        family: str,
        *,
        success_ttl_s: float | None = None,
    ) -> None:
        if family == ACTIVATION_GRID_PROFILE_RECORD_FAMILY:
            self.record_successes.append(family)
        elif family == ACTIVATION_GRID_PROFILE_CATALOG_FAMILY:
            self.catalog_successes.append(family)
        else:
            self.successes.append(family)

    def _note_endpoint_family_failure(self, family: str, err: Exception) -> bool:
        self.failures.append((family, err))
        return True

    def publish_runtime_state_update(self, _topic: str) -> None:
        self.listener_updates += 1


async def test_runtime_scopes_regions_profiles_and_applies_exact_payload() -> None:
    client = _FakeGridProfileClient()
    coord = _FakeCoordinator(client)
    runtime = GridProfileRuntime(coord)

    result = await runtime.async_refresh(force=True)

    assert result.support_state == SUPPORT_CONFIRMED
    assert coord.record_successes == [ACTIVATION_GRID_PROFILE_RECORD_FAMILY]
    assert runtime.installer_access_ever_confirmed
    assert runtime.country_code == "AU"
    assert runtime.site_region_code == "VIC"
    assert runtime.region_options == ["VIC, AU - Victoria"]
    assert client.activation_auth_prepare_requests >= 1
    assert runtime.filtered_regions("Wellington") == []
    assert [region.region_code for region in runtime.filtered_regions("VIC")] == ["VIC"]
    assert client.profile_requests == [("AU", "VIC", True)]

    assert [profile.profile_id for profile in runtime.filtered_profiles()] == [
        "agf:common"
    ]
    assert runtime.filtered_profiles("export") == []
    assert runtime.filtered_profiles("capital") == []

    runtime.set_list_mode(ALL_PROFILES_OPTION)
    await runtime.async_load_profiles(
        region_code="VIC",
        commonly_used=False,
        force=True,
    )
    assert [profile.profile_id for profile in runtime.filtered_profiles("export")] == [
        "agf:export"
    ]
    runtime.set_staged_profile("agf:export")
    response = await runtime.async_apply_staged()

    assert response == {
        "success": True,
        "profile_id": "agf:export",
        "profile_name": "AS/NZS 4777.2: 2020 Australia A Region 0 kW Export (1.3.9)",
        "selected_profile_id": "agf:common",
        "requested_profile_id": "agf:export",
        "cloud_apply_status": "accepted",
    }
    assert client.apply_requests[-1] == {
        "gateway_serial": "122532006376",
        "part_num": "800-00555-r01",
        "ensemble_envoy": True,
        "profile_id": "agf:export",
    }
    assert runtime.pending_profile_id == "agf:export"


async def test_runtime_metadata_refresh_does_not_fetch_profile_catalog() -> None:
    client = _FakeGridProfileClient()
    runtime = GridProfileRuntime(_FakeCoordinator(client))

    result = await runtime.async_refresh(force=True, load_profiles=False)

    assert result.support_state == SUPPORT_CONFIRMED
    assert runtime.country_code == "AU"
    assert runtime.region_options == ["VIC, AU - Victoria"]
    assert client.profile_requests == []
    assert runtime.filtered_profiles() == []


async def test_runtime_profile_catalog_reuses_unexpired_cache() -> None:
    client = _FakeGridProfileClient()
    runtime = GridProfileRuntime(_FakeCoordinator(client))
    await runtime.async_refresh(force=True)
    client.profile_requests.clear()

    profiles = await runtime.async_load_profiles(force=False)

    assert [profile.profile_id for profile in profiles] == ["agf:common"]
    assert client.profile_requests == []


async def test_runtime_metadata_refresh_does_not_resolve_uncached_profile() -> None:
    client = _FakeGridProfileClient()
    runtime = GridProfileRuntime(_FakeCoordinator(client))
    await runtime.async_refresh(force=True)
    client.profile_requests.clear()
    client.activation_devices_payload = {
        "devices": [
            {
                "envoyCombiner": {"IQ Gateway": ["122532006376"]},
                "ensembleEnvoy": True,
                "envoyGridProfile": {
                    "selected_profile_id": "agf:export",
                    "selected_grid_profile_name": (
                        "AS/NZS 4777.2: 2020 Australia A Region " "0 kW Export (1.3.9)"
                    ),
                },
            }
        ]
    }

    await runtime.async_refresh(force=False, load_profiles=False)

    assert client.profile_requests == []
    assert runtime.current_profile_attributes()["pel_enabled"] is None


async def test_runtime_rejects_catalog_region_outside_site_country() -> None:
    runtime = GridProfileRuntime(_FakeCoordinator(_FakeGridProfileClient()))
    await runtime.async_refresh(force=True)

    with pytest.raises(ServiceValidationError) as err:
        await runtime.async_load_profiles(region_code="WGN", force=True)

    assert err.value.translation_key == "grid_profile_region_invalid"


async def test_coordinator_refreshes_grid_profile_metadata_after_first_poll() -> None:
    refresh = AsyncMock()
    created_tasks: list[asyncio.Task[None]] = []

    class _Coordinator:
        async_refresh_grid_profile_metadata = (
            EnphaseCoordinator.async_refresh_grid_profile_metadata
        )
        _clear_grid_profile_metadata_task = (
            EnphaseCoordinator._clear_grid_profile_metadata_task
        )
        _schedule_grid_profile_metadata_refresh = (
            EnphaseCoordinator._schedule_grid_profile_metadata_refresh
        )

        def __init__(self) -> None:
            self.site_id = "site"
            self.grid_profile_controls_enabled = True
            self.grid_profile_runtime = SimpleNamespace(
                async_refresh=refresh,
                metadata_refresh_ready=True,
            )
            self._grid_profile_metadata_task = None
            self._grid_profile_metadata_refresh_lock = asyncio.Lock()
            self.hass = SimpleNamespace(async_create_task=self._create_task)

        def _create_task(self, coro, *, name=None):
            task = asyncio.create_task(coro, name=name)
            created_tasks.append(task)
            return task

    coordinator = _Coordinator()
    first_refresh = SimpleNamespace(first_refresh=True)
    steady_refresh = SimpleNamespace(first_refresh=False)

    coordinator._schedule_grid_profile_metadata_refresh(first_refresh)
    refresh.assert_not_awaited()

    coordinator._schedule_grid_profile_metadata_refresh(steady_refresh)
    task = coordinator._grid_profile_metadata_task
    assert task is not None
    coordinator._schedule_grid_profile_metadata_refresh(steady_refresh)
    assert len(created_tasks) == 1
    await task

    refresh.assert_awaited_once_with(force=False, load_profiles=True)
    assert coordinator._grid_profile_metadata_task is None

    refresh.reset_mock()
    coordinator.grid_profile_runtime.metadata_refresh_ready = False
    coordinator._schedule_grid_profile_metadata_refresh(steady_refresh)
    refresh.assert_not_awaited()

    coordinator.grid_profile_runtime.metadata_refresh_ready = True
    coordinator._schedule_grid_profile_metadata_refresh(steady_refresh)
    task = coordinator._grid_profile_metadata_task
    assert task is not None
    await task
    refresh.assert_awaited_once_with(force=False, load_profiles=True)

    refresh.reset_mock()
    coordinator.grid_profile_runtime.support_state = SUPPORT_READ_ONLY
    coordinator._schedule_grid_profile_metadata_refresh(steady_refresh)
    task = coordinator._grid_profile_metadata_task
    assert task is not None
    await task
    refresh.assert_awaited_once_with(force=False, load_profiles=True)

    refresh.reset_mock()
    coordinator.grid_profile_runtime.support_state = SUPPORT_CONFIRMED
    coordinator.grid_profile_runtime.async_refresh = None
    await coordinator.async_refresh_grid_profile_metadata()

    coordinator.grid_profile_controls_enabled = False
    coordinator.grid_profile_runtime.async_refresh = refresh
    coordinator._schedule_grid_profile_metadata_refresh(steady_refresh)
    await coordinator.async_refresh_grid_profile_metadata(force=True)
    refresh.assert_not_awaited()


async def test_coordinator_grid_profile_metadata_refresh_has_deadline() -> None:
    async def _never_finishes(**_kwargs) -> None:
        await asyncio.sleep(60)

    coordinator = SimpleNamespace(
        site_id="site",
        grid_profile_controls_enabled=True,
        grid_profile_runtime=SimpleNamespace(async_refresh=_never_finishes),
        _grid_profile_metadata_refresh_lock=asyncio.Lock(),
    )
    with patch(
        "custom_components.enphase_ev.coordinator.GRID_PROFILE_METADATA_REFRESH_DEADLINE_S",
        0,
    ):
        await EnphaseCoordinator.async_refresh_grid_profile_metadata(
            coordinator, force=True
        )


async def test_coordinator_grid_profile_deadline_includes_lock_wait() -> None:
    refresh = AsyncMock()
    lock = asyncio.Lock()
    await lock.acquire()
    coordinator = SimpleNamespace(
        site_id="site",
        grid_profile_controls_enabled=True,
        grid_profile_runtime=SimpleNamespace(async_refresh=refresh),
        _grid_profile_metadata_refresh_lock=lock,
    )
    with patch(
        "custom_components.enphase_ev.coordinator.GRID_PROFILE_METADATA_REFRESH_DEADLINE_S",
        0,
    ):
        await EnphaseCoordinator.async_refresh_grid_profile_metadata(coordinator)
    lock.release()

    refresh.assert_not_awaited()


async def test_coordinator_serializes_startup_and_steady_grid_profile_refreshes() -> (
    None
):
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    calls: list[bool] = []

    async def _refresh(*, force: bool, load_profiles: bool) -> None:
        assert load_profiles is True
        calls.append(force)
        if force:
            first_started.set()
            await release_first.wait()

    coordinator = SimpleNamespace(
        site_id="site",
        grid_profile_controls_enabled=True,
        grid_profile_runtime=SimpleNamespace(async_refresh=_refresh),
        _grid_profile_metadata_refresh_lock=asyncio.Lock(),
    )
    startup = asyncio.create_task(
        EnphaseCoordinator.async_refresh_grid_profile_metadata(coordinator, force=True)
    )
    await first_started.wait()
    steady = asyncio.create_task(
        EnphaseCoordinator.async_refresh_grid_profile_metadata(coordinator)
    )
    await asyncio.sleep(0)
    assert calls == [True]

    release_first.set()
    await asyncio.gather(startup, steady)
    assert calls == [True, False]


async def test_runtime_apply_rejects_profile_cached_for_another_region() -> None:
    client = _FakeGridProfileClient()
    runtime = GridProfileRuntime(_FakeCoordinator(client))
    await runtime.async_refresh(force=True)
    runtime.catalog_cache[("AU", "ACT", True)] = (
        9_999_999_999.0,
        [
            GridProfile(
                profile_id="agf:act-only",
                name="ACT only profile",
                group="ACT, AU",
                country="AU",
                state="ACT",
            )
        ],
    )

    with pytest.raises(ServiceValidationError) as err:
        await runtime.async_apply_grid_profile(
            "agf:act-only",
            region_code="VIC",
        )

    assert err.value.translation_key == "grid_profile_profile_invalid"
    assert client.apply_requests == []

    with pytest.raises(ServiceValidationError) as err:
        await runtime.async_apply_grid_profile(
            "agf:act-only",
            region_code="INVALID",
        )

    assert err.value.translation_key == "grid_profile_region_invalid"


async def test_runtime_defaults_region_from_activation_site_state() -> None:
    client = _FakeGridProfileClient()
    client.reference_payload = {
        "country_regions": {
            "AU": [
                {
                    "id": 1,
                    "countryCode": "AU",
                    "regionCode": "ACT",
                    "regionName": "Australian Capital Territory",
                },
                {
                    "id": 14,
                    "countryCode": "AU",
                    "regionCode": "VIC",
                    "regionName": "Victoria",
                },
            ]
        }
    }
    client.activation_record = {
        "address": {"state": "VIC", "country": "AU"},
        "grid_profile": "agf:common",
    }
    runtime = GridProfileRuntime(_FakeCoordinator(client))

    await runtime.async_refresh(force=True)

    assert runtime.staged_region_code == "VIC"
    assert client.profile_requests == [("AU", "VIC", True)]


async def test_runtime_denies_feature_when_activation_access_unavailable() -> None:
    client = _FakeGridProfileClient()

    async def denied_reference() -> dict[str, object]:
        raise ActivationAccessDenied("denied")

    client.async_get_activation_reference_data = denied_reference  # type: ignore[method-assign]
    client.async_get_activation_record = denied_reference  # type: ignore[method-assign]
    client.async_get_activation_device_list = denied_reference  # type: ignore[method-assign]
    runtime = GridProfileRuntime(_FakeCoordinator(client))

    result = await runtime.async_refresh(force=True)

    assert result.support_state == SUPPORT_DENIED
    assert not runtime.installer_access_confirmed
    assert runtime.region_options == []


async def test_runtime_retains_read_only_settings_profile_when_activation_denied() -> (
    None
):
    client = _FakeGridProfileClient()
    client.settings_grid_profiles = [
        ("122532006376", "AS/NZS 4777.2: 2020 Australia A Region")
    ]

    activation_calls = 0

    async def denied_reference() -> dict[str, object]:
        nonlocal activation_calls
        activation_calls += 1
        raise ActivationAccessDenied("denied")

    client.async_get_activation_reference_data = denied_reference  # type: ignore[method-assign]
    client.async_get_activation_record = denied_reference  # type: ignore[method-assign]
    client.async_get_activation_device_list = denied_reference  # type: ignore[method-assign]
    coordinator = _FakeCoordinator(client)
    runtime = GridProfileRuntime(coordinator)

    result = await runtime.async_refresh(force=True)

    assert result.support_state == SUPPORT_READ_ONLY
    assert runtime.current_profile_display() == (
        "AS/NZS 4777.2: 2020 Australia A Region"
    )
    assert runtime.current_profile_attributes()["source"] == "enlighten_settings"
    assert coordinator.successes == ["activation_grid_profile"]
    assert coordinator.failures == []

    client.settings_grid_profiles = [
        ("122532006376", "AS/NZS 4777.2: 2020 Australia B Region")
    ]
    refreshed = await runtime.async_refresh(force=False)

    assert refreshed.support_state == SUPPORT_READ_ONLY
    assert runtime.current_profile_display() == (
        "AS/NZS 4777.2: 2020 Australia B Region"
    )
    assert activation_calls == 3
    assert client.activation_auth_prepare_forces == [True, True]
    assert coordinator.successes == [
        "activation_grid_profile",
        "activation_grid_profile",
    ]

    client.async_get_activation_reference_data = AsyncMock(  # type: ignore[method-assign]
        return_value=client.reference_payload
    )
    client.async_get_activation_record = AsyncMock(  # type: ignore[method-assign]
        return_value=client.activation_record
    )
    client.async_get_activation_device_list = AsyncMock(  # type: ignore[method-assign]
        return_value={"devices": []}
    )

    upgraded = await runtime.async_refresh(force=True, load_profiles=False)

    assert upgraded.support_state == SUPPORT_CONFIRMED
    assert runtime.installer_access_confirmed
    assert activation_calls == 3
    assert client.activation_auth_prepare_forces == [True, True, True]
    client.async_get_activation_reference_data.assert_awaited_once()  # type: ignore[attr-defined]
    client.async_get_activation_record.assert_awaited_once()  # type: ignore[attr-defined]
    client.async_get_activation_device_list.assert_awaited_once()  # type: ignore[attr-defined]


async def test_runtime_recovers_preserved_denied_state_from_settings() -> None:
    client = _FakeGridProfileClient()
    client.settings_grid_profiles = [
        ("122532006376", "AS/NZS 4777.2: 2020 Australia A Region")
    ]
    client.async_get_activation_reference_data = AsyncMock()  # type: ignore[method-assign]
    client.async_get_activation_record = AsyncMock()  # type: ignore[method-assign]
    client.async_get_activation_device_list = AsyncMock()  # type: ignore[method-assign]
    coordinator = _FakeCoordinator(client)
    runtime = GridProfileRuntime(coordinator)
    runtime.support_state = SUPPORT_DENIED
    runtime._device_status_denied_revision = 0

    result = await runtime.async_refresh(force=False)

    assert result.support_state == SUPPORT_READ_ONLY
    assert runtime.current_profile_display() == (
        "AS/NZS 4777.2: 2020 Australia A Region"
    )
    assert coordinator.successes == ["activation_grid_profile"]
    assert coordinator.failures == []
    assert client.activation_auth_prepare_forces == [True]
    client.async_get_activation_reference_data.assert_not_awaited()  # type: ignore[attr-defined]
    client.async_get_activation_record.assert_not_awaited()  # type: ignore[attr-defined]
    client.async_get_activation_device_list.assert_not_awaited()  # type: ignore[attr-defined]


async def test_runtime_retries_activation_for_previously_confirmed_installer() -> None:
    client = _FakeGridProfileClient()
    coordinator = _FakeCoordinator(client)
    runtime = GridProfileRuntime(coordinator)
    runtime.support_state = SUPPORT_DENIED
    runtime.installer_access_ever_confirmed = True

    result = await runtime.async_refresh(force=False, load_profiles=False)

    assert result.support_state == SUPPORT_CONFIRMED
    assert runtime.installer_access_confirmed
    assert client.activation_auth_prepare_forces == [False]
    assert client.reference_requests == 1
    assert client.activation_record_requests == 1
    assert client.activation_device_requests == 1
    assert coordinator.successes == ["activation_grid_profile"]
    assert coordinator.failures == []


@pytest.mark.parametrize("prepare_failure", [False, RuntimeError("unavailable")])
async def test_runtime_read_only_refresh_preserves_stale_profile_on_settings_failure(
    prepare_failure: bool | Exception,
) -> None:
    client = _FakeGridProfileClient()
    client.async_prepare_activation_auth = AsyncMock(  # type: ignore[method-assign]
        side_effect=(
            prepare_failure if isinstance(prepare_failure, Exception) else None
        ),
        return_value=prepare_failure if isinstance(prepare_failure, bool) else None,
    )
    coordinator = _FakeCoordinator(client)
    runtime = GridProfileRuntime(coordinator)
    runtime.support_state = SUPPORT_READ_ONLY
    runtime._device_status_denied_revision = 0
    runtime.current_profile_name = "Australia A Region"

    result = await runtime.async_refresh(force=False)

    assert result.support_state == SUPPORT_READ_ONLY
    assert runtime.current_profile_display() == "Australia A Region"
    assert len(coordinator.failures) == 1
    assert coordinator.failures[0][0] == "activation_grid_profile"
    client.async_prepare_activation_auth.assert_awaited_once_with(force=True)  # type: ignore[attr-defined]


async def test_runtime_status_refresh_retains_read_only_settings_profile() -> None:
    client = _FakeGridProfileClient()
    client.settings_grid_profiles = [
        ("gateway-a", "Australia A Region"),
        ("gateway-b", "Australia A Region"),
    ]

    async def denied_devices() -> dict[str, object]:
        raise ActivationAccessDenied("denied")

    client.async_get_activation_device_list = denied_devices  # type: ignore[method-assign]
    coordinator = _FakeCoordinator(client)
    coordinator.inventory_view = _FakeGridInventoryView(
        verified_primary_gateway_identity=lambda: ("gateway-a", False)
    )
    runtime = GridProfileRuntime(coordinator)

    result = await runtime.async_refresh_device_status(force=True)

    assert result.support_state == SUPPORT_READ_ONLY
    assert runtime.current_profile_display() == "Australia A Region"
    assert coordinator.failures == []

    client.settings_grid_profiles = [
        ("gateway-a", "Australia A Region"),
        ("gateway-b", "Australia B Region"),
    ]
    runtime.gateway_targets["stale-gateway"] = GatewayGridProfileTarget(
        serial_num="stale-gateway",
        part_num=None,
        ensemble_envoy=False,
        current_profile_name="Stale profile",
    )
    coordinator.inventory_view.verified_primary_gateway_identity = lambda: (
        "replacement-gateway",
        False,
    )
    assert not runtime._sync_settings_profiles()  # noqa: SLF001
    assert runtime.current_profile_display() is None
    assert set(runtime.gateway_targets) == {"stale-gateway"}


async def test_runtime_settings_profile_compatibility_edge_paths() -> None:
    without_getter = GridProfileRuntime(SimpleNamespace(client=object()))
    assert not without_getter._sync_settings_profiles()  # noqa: SLF001
    assert not await without_getter._async_prepare_activation_auth()  # noqa: SLF001

    raising_client = SimpleNamespace(
        activation_settings_grid_profiles=lambda: (_ for _ in ()).throw(
            RuntimeError("failed")
        )
    )
    raising = GridProfileRuntime(SimpleNamespace(client=raising_client))
    assert not raising._sync_settings_profiles()  # noqa: SLF001

    malformed_client = SimpleNamespace(
        activation_settings_grid_profiles=lambda: [None, ("only-one",)]
    )
    malformed = GridProfileRuntime(SimpleNamespace(client=malformed_client))
    assert not malformed._sync_settings_profiles()  # noqa: SLF001


@pytest.mark.parametrize("malformed_response", [False, True])
async def test_reference_payload_failure_leaves_legacy_status_available(
    malformed_response,
) -> None:
    client = _FakeGridProfileClient()

    async def unavailable_reference() -> dict[str, object]:
        if malformed_response:
            return {"regions": []}
        raise OptionalEndpointUnavailable("invalid payload")

    client.async_get_activation_reference_data = unavailable_reference  # type: ignore[method-assign]
    runtime = GridProfileRuntime(_FakeCoordinator(client))

    result = await runtime.async_refresh(force=True)

    assert result.support_state == SUPPORT_CONFIRMED
    assert runtime.current_profile_available
    assert runtime.reference_payload is None


async def test_runtime_refreshes_device_status_during_partial_metadata_outage() -> None:
    client = _FakeGridProfileClient()
    runtime = GridProfileRuntime(_FakeCoordinator(client))
    await runtime.async_refresh(force=True, load_profiles=False)
    client.activation_devices_payload = {
        "devices": [
            {
                "envoyCombiner": {"IQ Gateway": ["122532006376"]},
                "ensembleEnvoy": True,
                "envoyGridProfile": {
                    "selected_profile_id": "agf:common",
                    "selected_grid_profile_name": "Updated profile",
                    "requested_profile_id": None,
                },
            }
        ]
    }

    async def unavailable_metadata() -> dict[str, object]:
        raise OptionalEndpointUnavailable("metadata unavailable")

    client.async_get_activation_reference_data = unavailable_metadata  # type: ignore[method-assign]
    client.async_get_activation_record = unavailable_metadata  # type: ignore[method-assign]

    result = await runtime.async_refresh(force=True, load_profiles=False)

    assert result.support_state == SUPPORT_CONFIRMED
    assert runtime.current_profile_display() == "Updated profile"
    assert client.activation_device_requests == 2


async def test_runtime_reuses_reference_cache_and_refreshes_status_only() -> None:
    client = _FakeGridProfileClient()
    runtime = GridProfileRuntime(_FakeCoordinator(client))
    await runtime.async_refresh(force=True, load_profiles=False)

    await runtime.async_refresh(force=False, load_profiles=False)

    assert client.reference_requests == 1
    assert client.activation_record_requests == 2
    assert client.activation_device_requests == 2

    await runtime.async_refresh_device_status(force=True)

    assert client.reference_requests == 1
    assert client.activation_record_requests == 2
    assert client.activation_device_requests == 3


async def test_runtime_status_only_refresh_failure_paths() -> None:
    client = _FakeGridProfileClient()
    coordinator = _FakeCoordinator(client)
    runtime = GridProfileRuntime(coordinator)
    coordinator._endpoint_family_should_run = lambda _family, force=False: False  # type: ignore[method-assign]

    assert (
        await runtime.async_refresh_device_status()
    ).support_state == SUPPORT_UNKNOWN
    assert client.activation_device_requests == 0

    coordinator._endpoint_family_should_run = lambda _family, force=False: True  # type: ignore[method-assign]

    async def unavailable_devices() -> dict[str, object]:
        raise OptionalEndpointUnavailable("device status unavailable")

    available_devices = client.async_get_activation_device_list
    client.async_get_activation_device_list = unavailable_devices  # type: ignore[method-assign]
    assert (
        await runtime.async_refresh_device_status(force=True)
    ).support_state == SUPPORT_UNAVAILABLE

    client.async_get_activation_device_list = available_devices  # type: ignore[method-assign]
    await runtime.async_refresh(force=True, load_profiles=False)
    client.async_get_activation_device_list = unavailable_devices  # type: ignore[method-assign]

    assert (
        await runtime.async_refresh_device_status(force=True)
    ).support_state == SUPPORT_CONFIRMED
    assert coordinator.failures


async def test_runtime_full_refresh_contains_device_status_failure() -> None:
    client = _FakeGridProfileClient()

    async def unavailable_devices() -> dict[str, object]:
        raise OptionalEndpointUnavailable("device status unavailable")

    client.async_get_activation_device_list = unavailable_devices  # type: ignore[method-assign]
    runtime = GridProfileRuntime(_FakeCoordinator(client))

    result = await runtime.async_refresh(force=True, load_profiles=False)

    assert result.support_state == SUPPORT_UNAVAILABLE
    assert runtime.activation_record is not None
    assert runtime.reference_payload is not None


@pytest.mark.parametrize(
    "metadata_method",
    ["async_get_activation_reference_data", "async_get_activation_record"],
)
async def test_first_metadata_503_preserves_native_status_once_primary_is_verified(
    monkeypatch, metadata_method: str
) -> None:
    client = _FakeGridProfileClient()
    client.settings_grid_profiles = [("122532006376", "Read from Settings")]
    coordinator = _FakeCoordinator(client)
    runtime = GridProfileRuntime(coordinator)
    error = aiohttp.ClientResponseError(None, (), status=503)
    monkeypatch.setattr(client, metadata_method, AsyncMock(side_effect=error))

    result = await runtime.async_refresh(force=True, load_profiles=False)

    assert client.activation_device_requests == 1
    assert client.activation_auth_prepare_forces == [True]
    record_verified_primary = metadata_method == "async_get_activation_reference_data"
    assert result.support_state == (
        SUPPORT_CONFIRMED if record_verified_primary else SUPPORT_UNAVAILABLE
    )
    assert runtime.installer_access_ever_confirmed is record_verified_primary
    assert runtime.settings_fallback_available is not record_verified_primary
    assert runtime.current_profile_attributes()["profile_id"] == (
        "agf:common" if record_verified_primary else None
    )
    assert runtime.gateway_targets["122532006376"].current_profile_id == "agf:common"
    assert coordinator.successes == (
        [ACTIVATION_GRID_PROFILE_FAMILY] if record_verified_primary else []
    )
    assert coordinator.failures == (
        []
        if record_verified_primary
        else [(ACTIVATION_GRID_PROFILE_RECORD_FAMILY, error)]
    )

    await runtime.async_refresh_device_status(force=True)
    result = await runtime.async_refresh(force=True, load_profiles=False)

    assert result.support_state == (
        SUPPORT_CONFIRMED if record_verified_primary else SUPPORT_UNAVAILABLE
    )
    assert not runtime.settings_fallback_available
    assert runtime.current_profile_attributes()["profile_id"] == "agf:common"
    assert coordinator.successes == [ACTIVATION_GRID_PROFILE_FAMILY] * (
        3 if record_verified_primary else 1
    )
    assert coordinator.failures == (
        []
        if record_verified_primary
        else [(ACTIVATION_GRID_PROFILE_RECORD_FAMILY, error)] * 2
    )


async def test_device_status_429_takes_precedence_over_record_503() -> None:
    client = _FakeGridProfileClient()
    client.settings_grid_profiles = [("122532006376", "Read from Settings")]
    throttled = aiohttp.ClientResponseError(
        None, (), status=429, headers={"Retry-After": "7200"}
    )
    unavailable = aiohttp.ClientResponseError(None, (), status=503)
    client.async_get_activation_record = AsyncMock(side_effect=unavailable)
    client.async_get_activation_device_list = AsyncMock(side_effect=throttled)
    coordinator = _FakeCoordinator(client)
    runtime = GridProfileRuntime(coordinator)

    result = await runtime.async_refresh(force=True, load_profiles=False)

    assert result.support_state == SUPPORT_UNAVAILABLE
    assert not runtime.settings_fallback_available
    assert not runtime.installer_access_ever_confirmed
    assert client.activation_auth_prepare_forces == [True]
    assert coordinator.successes == []
    assert coordinator.failures == [(ACTIVATION_GRID_PROFILE_FAMILY, throttled)]


@pytest.mark.parametrize("short_status", [429, 503])
async def test_grid_metadata_uses_longest_retry_after(
    grid_profile_coordinator_factory, short_status
):
    client = _FakeGridProfileClient()
    client.settings_grid_profiles = [("122532006376", "Matching profile")]
    coordinator = grid_profile_coordinator_factory(serials=[], client=client)
    runtime = GridProfileRuntime(coordinator)
    client.async_get_activation_reference_data = AsyncMock(
        side_effect=OptionalEndpointUnavailable("Reference token unavailable")
    )
    client.async_get_activation_record = AsyncMock(
        side_effect=aiohttp.ClientResponseError(
            None, (), status=503, headers={"Retry-After": "7200"}
        )
    )
    client.async_get_activation_device_list = AsyncMock(
        side_effect=aiohttp.ClientResponseError(
            None, (), status=short_status, headers={"Retry-After": "60"}
        )
    )

    await runtime.async_refresh(force=True, load_profiles=False)

    health = coordinator._endpoint_family_state(ACTIVATION_GRID_PROFILE_FAMILY)
    assert (health.next_retry_utc - health.last_request_utc).total_seconds() == 7200
    assert not runtime.settings_fallback_available
    assert runtime.support_state == SUPPORT_UNAVAILABLE


@pytest.mark.parametrize(
    "reference_error",
    [
        OptionalEndpointUnavailable("Reference token unavailable"),
        ActivationAccessDenied("Reference denied"),
    ],
)
async def test_initial_record_outage_falls_back_when_reference_unavailable(
    reference_error,
):
    client = _FakeGridProfileClient()
    client.settings_grid_profiles = [("122532006376", "Matching profile")]
    client.async_get_activation_reference_data = AsyncMock(side_effect=reference_error)
    client.async_get_activation_record = AsyncMock(
        side_effect=aiohttp.ClientResponseError(None, (), status=503)
    )
    client.activation_devices_payload = {
        "devices": [
            {
                "serial_num": "122532006376",
                "ensemble_envoy": True,
                "grid_profile_id": "agf:common",
            }
        ]
    }
    runtime = GridProfileRuntime(_FakeCoordinator(client))

    await runtime.async_refresh(force=True, load_profiles=False)

    assert runtime.current_profile_display() == "Matching profile"
    assert runtime.support_state == SUPPORT_UNAVAILABLE


async def test_reference_denial_does_not_turn_device_outage_into_read_only_success():
    client = _FakeGridProfileClient()
    client.settings_grid_profiles = [("foreign-gateway", "Foreign profile")]
    error = aiohttp.ClientResponseError(None, (), status=503)
    client.async_get_activation_reference_data = AsyncMock(
        side_effect=ActivationAccessDenied("reference unavailable")
    )
    client.async_get_activation_device_list = AsyncMock(side_effect=error)
    coordinator = _FakeCoordinator(client)
    runtime = GridProfileRuntime(coordinator)

    await runtime.async_refresh(force=True, load_profiles=False)

    assert runtime.support_state == SUPPORT_UNAVAILABLE
    assert not runtime.settings_fallback_available
    assert not coordinator.successes
    assert coordinator.failures == [(ACTIVATION_GRID_PROFILE_FAMILY, error)]


@pytest.mark.parametrize("force", [False, True])
async def test_device_outage_with_reference_throttle_uses_fresh_settings_only(force):
    client = _FakeGridProfileClient()
    client.settings_grid_profiles = [("122532006376", "Matching profile")]
    throttle = aiohttp.ClientResponseError(
        None, (), status=429, headers={"Retry-After": "7200"}
    )
    outage = aiohttp.ClientResponseError(None, (), status=503)
    client.async_get_activation_reference_data = AsyncMock(side_effect=throttle)
    client.async_get_activation_device_list = AsyncMock(side_effect=outage)
    coordinator = _FakeCoordinator(client)
    runtime = GridProfileRuntime(coordinator)

    await runtime.async_refresh(force=force, load_profiles=False)

    assert runtime.settings_fallback_available
    assert client.activation_auth_prepare_forces == ([True] if force else [False, True])
    assert coordinator.failures == [(ACTIVATION_GRID_PROFILE_FAMILY, outage)]


async def test_outage_recovery_waits_for_gateway_inventory_when_target_missing():
    client = _FakeGridProfileClient()
    client.activation_record = {}
    coordinator = _FakeCoordinator(client)
    runtime = GridProfileRuntime(coordinator)
    status = client.async_get_activation_device_list
    client.async_get_activation_device_list = AsyncMock(
        side_effect=aiohttp.ClientResponseError(None, (), status=503)
    )
    await runtime.async_refresh_device_status(force=True)
    client.async_get_activation_device_list = status
    client.activation_devices_payload = {
        "devices": [{"serial_num": "gateway", "grid_profile_id": "agf:common"}]
    }

    await runtime.async_refresh_device_status(force=True)

    assert not runtime.installer_access_confirmed
    assert runtime.current_profile_display() is None
    coordinator.inventory_view = _FakeGridInventoryView(
        verified_primary_gateway_identity=lambda: ("gateway", False)
    )
    await runtime.async_refresh_device_status(force=True)
    assert runtime.installer_access_confirmed


@pytest.mark.parametrize(
    ("profiles", "expected_name"),
    [
        ([("gateway", "Settings profile")], "Settings profile"),
        ([("other", "Foreign profile")], None),
        ([("gateway", "First"), ("gateway", "Second")], None),
        ([], None),
    ],
)
async def test_status_503_uses_only_settings_profile_matching_inventory(
    profiles: list[tuple[str, str]], expected_name: str | None
) -> None:
    client = _FakeGridProfileClient()
    client.activation_record = {}
    client.settings_grid_profiles = profiles
    error = aiohttp.ClientResponseError(
        SimpleNamespace(real_url="https://example.invalid/activation"),
        (),
        status=503,
    )
    client.async_get_activation_device_list = AsyncMock(side_effect=error)
    coordinator = _FakeCoordinator(client)
    inventory = _FakeGridInventoryView(
        verified_primary_gateway_identity=lambda: (None, False)
    )
    coordinator.inventory_view = inventory
    runtime = GridProfileRuntime(coordinator)

    result = await runtime.async_refresh(force=True)

    assert result.support_state == SUPPORT_UNAVAILABLE
    assert runtime.current_profile_display() is None
    assert not runtime.settings_fallback_available
    assert not runtime.installer_access_ever_confirmed
    assert coordinator.successes == []
    assert coordinator.failures == [(ACTIVATION_GRID_PROFILE_FAMILY, error)]
    assert client.activation_auth_prepare_forces == [True]
    assert client.profile_requests == []

    inventory.verified_primary_gateway_identity = lambda: ("gateway", False)
    assert runtime.settings_fallback_available is (expected_name is not None)
    assert runtime.current_profile_display() == expected_name
    if expected_name is not None:
        attributes = runtime.current_profile_attributes()
        assert attributes["source"] == "enlighten_settings"
        assert attributes["profile_id"] is None
        assert runtime.current_profile_id is None
        client.settings_grid_profiles = [("gateway", "Updated Settings profile")]
        await runtime.async_refresh(force=True)
        assert runtime.current_profile_display() == "Updated Settings profile"
        runtime.gateway_targets["other"] = GatewayGridProfileTarget(
            "other", None, False
        )
        assert runtime.settings_fallback_available
        assert runtime.current_profile_display() == "Updated Settings profile"
        runtime.gateway_targets["gateway"] = GatewayGridProfileTarget(
            "gateway", None, False
        )
        assert runtime.settings_fallback_available
        assert runtime.current_profile_display() == "Updated Settings profile"


@pytest.mark.parametrize("recover_with_full_refresh", [False, True])
async def test_status_503_preserves_accepted_write_until_device_recovery(
    grid_profile_coordinator_factory, monkeypatch, recover_with_full_refresh: bool
) -> None:
    client = _FakeGridProfileClient()
    healthy_status = client.async_get_activation_device_list
    coordinator = grid_profile_coordinator_factory(serials=[], client=client)
    runtime = GridProfileRuntime(coordinator)
    coordinator.grid_profile_runtime = runtime
    runtime._start_pending_refresh = lambda _profile_id: None
    await runtime.async_refresh(force=True)
    previous_gateway = runtime.gateway_targets["122532006376"]
    monkeypatch.setattr(
        coordinator.inventory_view,
        "verified_primary_gateway_identity",
        lambda: (previous_gateway.serial_num, False),
    )
    client.settings_grid_profiles = [
        (previous_gateway.serial_num, "Read from Settings")
    ]
    error = aiohttp.ClientResponseError(
        SimpleNamespace(real_url="https://example.invalid/activation"),
        (),
        status=503,
        headers={"Retry-After": "7200"},
    )
    status = AsyncMock(side_effect=error)
    client.async_get_activation_device_list = status

    response = await runtime.async_apply_grid_profile("agf:export", region_code="VIC")

    update = coordinator.control_updates.updates[("grid_profile", None)]
    assert response["cloud_apply_status"] == "accepted"
    assert response["selected_profile_id"] == "agf:common"
    assert runtime.pending_profile_id == "agf:export"
    assert runtime.pending_gateway_serial == previous_gateway.serial_num
    assert runtime.gateway_targets[previous_gateway.serial_num] == previous_gateway
    assert update.status == "pending"
    assert update.observed is None
    assert runtime.support_state == SUPPORT_UNAVAILABLE
    assert not runtime.installer_access_confirmed
    assert runtime.installer_access_ever_confirmed
    assert runtime.current_profile_display() == "Read from Settings"
    assert runtime.current_profile_attributes()["profile_id"] is None
    assert runtime.current_profile_attributes()["source"] == "enlighten_settings"
    health = coordinator._endpoint_family_state(ACTIVATION_GRID_PROFILE_FAMILY)
    assert health.last_status == 503
    assert (health.next_retry_utc - health.last_request_utc).total_seconds() == 7200

    await runtime.async_refresh_device_status(force=True)
    status.side_effect = OptionalEndpointUnavailable("device status still unavailable")
    assert client.activation_auth_prepare_forces.count(True) == 2
    if recover_with_full_refresh:
        await runtime.async_refresh(force=True, load_profiles=False)
    else:
        await runtime.async_refresh_device_status(force=True)
    assert runtime.support_state == SUPPORT_UNAVAILABLE
    assert runtime.pending_profile_id == "agf:export"
    assert update.status == "pending"
    assert len(client.apply_requests) == 1

    client.async_get_activation_device_list = healthy_status
    status_row = {
        "serial_num": previous_gateway.serial_num,
        "envoyGridProfile": {
            "selected_profile_id": "agf:export",
            "requested_grid_profile_name": "Still pending",
        },
    }
    client.activation_devices_payload = {"devices": [status_row]}
    if recover_with_full_refresh:
        await runtime.async_refresh(force=True, load_profiles=False)
    else:
        await runtime.async_refresh_device_status(force=True)
    await runtime.async_refresh_device_status(force=True)
    assert runtime.pending_profile_id == "agf:export"
    assert update.status == "pending"

    client.activation_devices_payload = {
        "devices": [
            {
                "serial_num": previous_gateway.serial_num,
                "envoyGridProfile": {
                    "selected_profile_id": "agf:export",
                    "selected_grid_profile_name": "Verified device profile",
                    "requested_profile_id": None,
                },
            }
        ]
    }
    if recover_with_full_refresh:
        await runtime.async_refresh(force=True, load_profiles=False)
    else:
        await runtime.async_refresh_device_status(force=True)
    assert not runtime.settings_fallback_available
    assert runtime.installer_access_confirmed
    assert runtime.pending_profile_id is None
    assert update.status == "confirmed"
    assert runtime.current_profile_display() == "Verified device profile"
    assert runtime.current_profile_attributes()["profile_id"] == "agf:export"


@pytest.mark.parametrize("full_refresh", [False, True])
async def test_outage_recovery_requires_current_profile_for_the_target(full_refresh):
    client = _FakeGridProfileClient()
    client.activation_auth_revision = 1
    coordinator = _FakeCoordinator(client)
    runtime = GridProfileRuntime(coordinator)
    await runtime.async_refresh(force=True)
    gateway = "122532006376"
    client.settings_grid_profiles = [(gateway, "Matching profile")]
    healthy_status = client.async_get_activation_device_list
    client.async_get_activation_device_list = AsyncMock(
        side_effect=aiohttp.ClientResponseError(None, (), status=503)
    )
    await runtime.async_refresh_device_status(force=True)
    assert runtime.current_profile_display() == "Matching profile"

    async def refresh():
        if full_refresh:
            await runtime.async_refresh(force=True, load_profiles=False)
        else:
            await runtime.async_refresh_device_status(force=True)

    client.async_get_activation_device_list = healthy_status
    for row in (
        {},
        {"serial_num": "old-gateway", "grid_profile_id": "agf:export"},
        {"grid_profile_id": "agf:export"},
        {
            "envoyCombiner": {"IQ Gateway": [gateway, "other-gateway"]},
            "grid_profile_id": "agf:export",
            "requested_profile_id": None,
        },
    ):
        client.activation_devices_payload = {"devices": [row] if row else []}
        await refresh()
        assert runtime.current_profile_display() == "Matching profile"
        with pytest.raises(ServiceValidationError) as error:
            await runtime.async_apply_grid_profile("agf:export", region_code="VIC")
        assert error.value.translation_key == "grid_profile_gateway_required"
    assert not client.apply_requests

    client.activation_devices_payload = {"devices": [{"serial_num": gateway}]}
    await refresh()
    assert runtime.current_profile_display() == "Matching profile"
    response = await runtime.async_apply_grid_profile("agf:export", region_code="VIC")
    assert response["cloud_apply_status"] == "accepted"
    assert runtime.pending_profile_id == "agf:export"

    client.activation_auth_revision += 1
    assert not runtime.settings_fallback_available
    client.activation_devices_payload = None
    await refresh()
    assert runtime.installer_access_confirmed


async def test_conflicting_gateway_rows_do_not_replace_verified_target_metadata():
    client = _FakeGridProfileClient()
    runtime = GridProfileRuntime(_FakeCoordinator(client))
    await runtime.async_refresh(force=True, load_profiles=False)
    target = runtime.gateway_targets["122532006376"]
    client.activation_devices_payload = {
        "devices": [
            {
                "serial_num": "other",
                "part_num": "foreign",
                "grid_profile_id": "agf:export",
            },
            {"serial_num": "other", "part_num": "other", "grid_profile_id": "agf:old"},
        ]
    }

    await runtime.async_refresh_device_status(force=True)

    assert runtime.gateway_targets == {target.serial_num: target}
    assert runtime.current_profile_id == target.current_profile_id

    client.activation_devices_payload = {
        "devices": [
            {
                "serial_num": target.serial_num,
                "grid_profile_id": "agf:old",
                "envoyGridProfile": {
                    "selected_profile_id": "agf:export",
                    "selected_grid_profile_name": "Unverified display name",
                },
            }
        ]
    }
    await runtime.async_refresh_device_status(force=True)
    assert runtime.gateway_targets == {target.serial_num: target}
    assert runtime.current_profile_name == target.current_profile_name


async def test_pending_poller_respects_activation_retry_after(
    grid_profile_coordinator_factory,
):
    client = _FakeGridProfileClient()
    coordinator = grid_profile_coordinator_factory(serials=[], client=client)
    runtime = GridProfileRuntime(coordinator)
    await runtime.async_refresh(force=True)
    device_error = aiohttp.ClientResponseError(
        None, (), status=503, headers={"Retry-After": "7200"}
    )
    settings_error = aiohttp.ClientResponseError(
        None, (), status=429, headers={"Retry-After": "60"}
    )
    client.async_get_activation_device_list = AsyncMock(side_effect=device_error)
    client.async_prepare_activation_auth = AsyncMock(side_effect=[True, settings_error])
    runtime._set_pending_profile("agf:export", "122532006376", explicit=False)
    await runtime.async_refresh_device_status(force=True)
    health = coordinator._endpoint_family_state(ACTIVATION_GRID_PROFILE_FAMILY)
    assert health.last_status == 503
    assert (health.next_retry_utc - health.last_request_utc).total_seconds() == 7200

    sleeps = 0

    async def stop_after_one_poll(_delay):
        nonlocal sleeps
        sleeps += 1
        if sleeps == 2:
            raise asyncio.CancelledError

    with patch(
        "custom_components.enphase_ev.grid_profile_runtime.asyncio.sleep",
        side_effect=stop_after_one_poll,
    ), pytest.raises(asyncio.CancelledError):
        await runtime._async_poll_pending_profile("agf:export")

    client.async_get_activation_device_list.assert_awaited_once()
    assert runtime.pending_profile_id == "agf:export"


async def test_status_503_during_apply_preflight_allows_verified_gateway_write() -> (
    None
):
    client = _FakeGridProfileClient()
    coordinator = _FakeCoordinator(client)
    coordinator.inventory_view = _FakeGridInventoryView(
        verified_primary_gateway_identity=lambda: ("122532006376", False)
    )
    runtime = GridProfileRuntime(coordinator)
    await runtime.async_refresh(force=True)
    prepare_activation_auth = client.async_prepare_activation_auth
    client.async_get_activation_device_list = AsyncMock(
        side_effect=aiohttp.ClientResponseError(None, (), status=503)
    )

    async def detect_status_outage(*, force: bool = False) -> bool:
        client.async_prepare_activation_auth = prepare_activation_auth
        await runtime.async_refresh_device_status(force=True)
        return True

    client.async_prepare_activation_auth = detect_status_outage

    result = await runtime.async_apply_grid_profile("agf:common", region_code="VIC")

    assert result["cloud_apply_status"] == "accepted"
    assert runtime.installer_access_ever_confirmed
    assert runtime.support_state == SUPPORT_UNAVAILABLE
    assert runtime.pending_profile_id == "agf:common"
    assert len(client.apply_requests) == 1


@pytest.mark.parametrize("retain_original_gateway", [False, True])
async def test_gateway_change_during_activation_auth_blocks_apply(
    retain_original_gateway: bool,
) -> None:
    client = _FakeGridProfileClient()
    runtime = GridProfileRuntime(_FakeCoordinator(client))
    await runtime.async_refresh(force=True)
    prepare_activation_auth = client.async_prepare_activation_auth

    async def refresh_gateway_targets(*, force: bool = False) -> bool:
        client.async_prepare_activation_auth = prepare_activation_auth
        original = client.activation_record["envoys"][0]
        replacement = {**original, "serial_num": "replacement-gateway"}
        client.activation_record["envoys"] = (
            [original, replacement] if retain_original_gateway else [replacement]
        )
        await runtime.async_refresh(force=True, load_profiles=False)
        return True

    client.async_prepare_activation_auth = refresh_gateway_targets

    with pytest.raises(ServiceValidationError) as caught:
        await runtime.async_apply_grid_profile("agf:common", region_code="VIC")

    assert caught.value.translation_key == "grid_profile_gateway_required"
    assert client.apply_requests == []
    assert runtime.pending_profile_id is None


@pytest.mark.parametrize("phase", ["preflight", "put", "readback", "cancel"])
async def test_grid_apply_honors_runtime_retirement_and_cancellation(phase):
    client = _FakeGridProfileClient()
    coordinator = _FakeCoordinator(client)
    coordinator.runtime_active = True
    runtime = GridProfileRuntime(coordinator)
    await runtime.async_refresh(force=True)
    runtime._start_pending_refresh = Mock()

    async def retire(*_args, before_write=None, **_kwargs):
        if before_write is not None:
            before_write()
        coordinator.runtime_active = False
        return {}

    client.async_apply_grid_profile = AsyncMock(
        side_effect=retire if phase == "put" else client.async_apply_grid_profile
    )
    client.async_get_activation_device_list = AsyncMock(
        side_effect=asyncio.CancelledError if phase == "cancel" else retire
    )
    if phase == "preflight":
        client.async_prepare_activation_auth = retire
        with pytest.raises(asyncio.CancelledError):
            await runtime.async_apply_grid_profile("agf:common")
        client.async_apply_grid_profile.assert_not_awaited()
    elif phase == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await runtime.async_apply_grid_profile("agf:common")
        client.async_apply_grid_profile.assert_awaited_once()
    else:
        result = await runtime.async_apply_grid_profile("agf:common")
        assert result["cloud_apply_status"] == "accepted"
        client.async_apply_grid_profile.assert_awaited_once()
    if phase in {"readback", "cancel"}:
        runtime._start_pending_refresh.assert_called_once_with("agf:common")
        client.async_get_activation_device_list.assert_awaited_once()
    else:
        runtime._start_pending_refresh.assert_not_called()
        client.async_get_activation_device_list.assert_not_awaited()


async def test_settings_permission_denial_invalidates_outage_fallback():
    client = _FakeGridProfileClient()
    client.settings_grid_profiles = [("122532006376", "Matching profile")]
    client.async_get_activation_device_list = AsyncMock(
        side_effect=aiohttp.ClientResponseError(None, (), status=503)
    )
    runtime = GridProfileRuntime(_FakeCoordinator(client))
    await runtime.async_refresh(force=True, load_profiles=False)
    assert runtime.settings_fallback_available

    client.async_prepare_activation_auth = AsyncMock(
        side_effect=ActivationAccessDenied("Settings denied")
    )
    await runtime.async_refresh(force=True, load_profiles=False)

    assert runtime.support_state == SUPPORT_DENIED
    assert not runtime.settings_fallback_available


async def test_status_503_remains_reported_when_in_flight_catalog_succeeds() -> None:
    client = _FakeGridProfileClient()
    coordinator = _FakeCoordinator(client)
    runtime = GridProfileRuntime(coordinator)
    await runtime.async_refresh(force=True, load_profiles=False)
    error = aiohttp.ClientResponseError(None, (), status=503)
    client.async_get_activation_device_list = AsyncMock(side_effect=error)

    async def load_catalog(**_kwargs: object) -> dict[str, object]:
        await runtime.async_refresh_device_status(force=True)
        return client.common_profile_payload

    client.async_get_grid_profiles_filtered = load_catalog
    profiles = await runtime.async_load_profiles(force=True)

    assert profiles
    assert coordinator.successes == [ACTIVATION_GRID_PROFILE_FAMILY]
    assert coordinator.catalog_successes == [ACTIVATION_GRID_PROFILE_CATALOG_FAMILY]
    assert coordinator.failures == [(ACTIVATION_GRID_PROFILE_FAMILY, error)]
    assert runtime.support_state == SUPPORT_UNAVAILABLE


@pytest.mark.parametrize("reauth", [False, True])
async def test_activation_cooldown_survives_follow_on_failures(
    grid_profile_coordinator_factory, reauth
):
    client = _FakeGridProfileClient()
    coordinator = grid_profile_coordinator_factory(serials=[], client=client)
    runtime = GridProfileRuntime(coordinator)
    await runtime.async_refresh(force=True, load_profiles=False)
    retry_after = 172800
    client.async_get_activation_device_list = AsyncMock(
        side_effect=aiohttp.ClientResponseError(
            None, (), status=503, headers={"Retry-After": str(retry_after)}
        )
    )
    health = coordinator._endpoint_family_state(ACTIVATION_GRID_PROFILE_FAMILY)

    if reauth:
        client.async_prepare_activation_auth = AsyncMock(
            side_effect=[True, ActivationSessionExpired("expired")]
        )
        await runtime.async_refresh_device_status(force=True)
        assert runtime.support_state == SUPPORT_SESSION_EXPIRED
    else:

        async def load_catalog(**_kwargs):
            await runtime.async_refresh_device_status(force=True)
            raise aiohttp.ClientResponseError(None, (), status=503)

        client.async_get_grid_profiles_filtered = load_catalog
        await runtime.async_load_profiles(force=True)
        assert runtime.support_state == SUPPORT_UNAVAILABLE

    assert (
        health.next_retry_utc - health.last_request_utc
    ).total_seconds() == pytest.approx(retry_after, abs=2)
    await runtime.async_refresh_device_status()
    client.async_get_activation_device_list.assert_awaited_once()


@pytest.mark.parametrize(
    ("settings_error", "expected_support", "reported_statuses"),
    [
        (ActivationSessionExpired("expired"), "session_expired", (503, None)),
        (ActivationAccessDenied("denied"), SUPPORT_UNAVAILABLE, (503,)),
        (
            aiohttp.ClientResponseError(None, (), status=429),
            SUPPORT_UNAVAILABLE,
            (503,),
        ),
        (
            aiohttp.ClientResponseError(
                None, (), status=429, headers={"Retry-After": "7200"}
            ),
            SUPPORT_UNAVAILABLE,
            (503, 429),
        ),
    ],
)
async def test_status_503_keeps_settings_authentication_outcomes_distinct(
    settings_error: Exception,
    expected_support: str,
    reported_statuses: tuple[int | None, ...],
) -> None:
    client = _FakeGridProfileClient()
    client.async_prepare_activation_auth = AsyncMock(side_effect=[True, settings_error])
    client.async_get_activation_device_list = AsyncMock(
        side_effect=aiohttp.ClientResponseError(None, (), status=503)
    )
    coordinator = _FakeCoordinator(client)
    runtime = GridProfileRuntime(coordinator)

    await runtime.async_refresh_device_status(force=True)

    assert runtime.support_state == expected_support
    assert not runtime.settings_fallback_available
    assert tuple(
        getattr(error, "status", None) for _, error in coordinator.failures
    ) == (reported_statuses)


async def test_runtime_contains_malformed_profile_catalog() -> None:
    client = _FakeGridProfileClient()
    client.common_profile_payload = {"unexpected": []}
    runtime = GridProfileRuntime(_FakeCoordinator(client))

    result = await runtime.async_refresh(force=True)

    assert result.support_state == SUPPORT_CONFIRMED
    assert runtime.filtered_profiles() == []


async def test_runtime_common_mode_matches_unprefixed_recommended_id() -> None:
    client = _FakeGridProfileClient()
    client.common_profile_payload["grid_profiles"] = {
        "VIC, AU": [
            {
                "name": "AS/NZS 4777.2: 2020 Australia A Region (1.3.12)",
                "profile_id": "agf:common",
            }
        ]
    }
    client.common_profile_payload["recommended_profile"] = {"profile_id": "common"}
    runtime = GridProfileRuntime(_FakeCoordinator(client))

    await runtime.async_refresh(force=True)

    assert [profile.profile_id for profile in runtime.filtered_profiles()] == [
        "agf:common"
    ]


async def test_runtime_common_mode_falls_back_to_grouped_response() -> None:
    client = _FakeGridProfileClient()
    client.common_profile_payload["recommended_profile"] = {"profile_id": "agf:missing"}
    runtime = GridProfileRuntime(_FakeCoordinator(client))

    await runtime.async_refresh(force=True)

    assert [profile.profile_id for profile in runtime.filtered_profiles()] == [
        "agf:export"
    ]


async def test_runtime_common_mode_prefers_complete_recommended_profile() -> None:
    client = _FakeGridProfileClient()
    runtime = GridProfileRuntime(_FakeCoordinator(client))

    await runtime.async_refresh(force=True)

    profiles = runtime.filtered_profiles()

    assert [
        (profile.profile_id, profile.name, profile.recommended) for profile in profiles
    ] == [
        (
            "agf:common",
            "AS/NZS 4777.2: 2020 Australia A Region (1.3.12)",
            True,
        )
    ]


async def test_profile_lookup_prefers_staged_region_cache() -> None:
    client = _FakeGridProfileClient()
    runtime = GridProfileRuntime(_FakeCoordinator(client))

    await runtime.async_refresh(force=True)
    runtime.catalog_cache[("AU", "ACT", True)] = (
        9999999999.0,
        [
            GridProfile(
                profile_id="agf:common",
                name="ACT Common",
                group="ACT, AU",
                country="AU",
                state="ACT",
            )
        ],
    )
    runtime.catalog_cache[("AU", "VIC", True)] = (
        9999999999.0,
        [
            GridProfile(
                profile_id="agf:common",
                name="VIC Common",
                group="VIC, AU",
                country="AU",
                state="VIC",
            )
        ],
    )
    runtime.set_region("VIC")

    profile = runtime.profile_for_id("agf:common")

    assert profile is not None
    assert profile.option_label == "VIC, AU: VIC Common"


async def test_current_profile_attributes_ignore_staged_region_filter() -> None:
    client = _FakeGridProfileClient()
    client.activation_record["address"] = {"state": "VIC", "country": "AU"}
    runtime = GridProfileRuntime(_FakeCoordinator(client))
    await runtime.async_refresh(force=True)
    runtime.regions_by_country["AU"].append(
        ActivationRegion("AU", "ACT", "Australian Capital Territory")
    )
    runtime.catalog_cache[("AU", "ACT", True)] = (
        9_999_999_999.0,
        [
            GridProfile(
                profile_id="agf:common",
                name="ACT Common",
                group="ACT, AU",
                country="AU",
                state="ACT",
                pel_enabled=True,
                is_277v_compatible=True,
            )
        ],
    )

    runtime.set_region("ACT")

    attributes = runtime.current_profile_attributes()
    assert runtime.staged_region_code == "ACT"
    assert attributes["region_code"] == "VIC"
    assert attributes["profile_group"] == "VIC, AU"
    assert attributes["pel_enabled"] is False
    assert attributes["is_277v_compatible"] is False


def test_grid_profile_sensor_survives_only_transient_unavailability() -> None:
    runtime = GridProfileRuntime(_FakeCoordinator(_FakeGridProfileClient()))
    runtime.installer_access_ever_confirmed = True
    runtime.support_state = SUPPORT_UNAVAILABLE
    coordinator = SimpleNamespace(
        grid_profile_controls_enabled=True,
        grid_profile_runtime=runtime,
    )

    assert _grid_profile_sensor_discovery(coordinator) is True

    coordinator.grid_profile_runtime = None
    assert _grid_profile_sensor_discovery(coordinator) is False
    coordinator.grid_profile_runtime = runtime

    runtime.support_state = SUPPORT_DENIED
    assert _grid_profile_sensor_discovery(coordinator) is False

    runtime.support_state = SUPPORT_READ_ONLY
    runtime.current_profile_name = "AS/NZS 4777.2"
    assert _grid_profile_sensor_discovery(coordinator) is True

    runtime.support_state = SUPPORT_UNAVAILABLE
    runtime.installer_access_ever_confirmed = False
    assert _grid_profile_sensor_discovery(coordinator) is None


async def test_runtime_derives_country_from_explicit_site_fields_only() -> None:
    client = _FakeGridProfileClient()
    client.activation_record = {
        "host": {"enlighten_view": "ON"},
        "address": {"state": "VIC", "country": "AU"},
        "grid_profile": "agf:common",
    }
    runtime = GridProfileRuntime(_FakeCoordinator(client))

    await runtime.async_refresh(force=True)

    assert runtime.country_code == "AU"
    assert runtime.region_options == ["VIC, AU - Victoria"]
    assert client.profile_requests == [("AU", "VIC", True)]
    assert (
        runtime.current_profile_display()
        == "AS/NZS 4777.2: 2020 Australia A Region (1.3.12)"
    )


async def test_runtime_uses_dashboard_country_without_guessing_region() -> None:
    client = _FakeGridProfileClient()
    client.reference_payload = {
        "country_regions": {
            "AU": [
                {
                    "countryCode": "AU",
                    "regionCode": "ACT",
                    "regionName": "Australian Capital Territory",
                },
                {
                    "countryCode": "AU",
                    "regionCode": "VIC",
                    "regionName": "Victoria",
                },
            ]
        }
    }
    client.activation_record = {
        "host": {"enlighten_view": "ON"},
        "grid_profile": "agf:common",
    }
    client.dashboard_summary_payload = {"country_code": "AU"}
    runtime = GridProfileRuntime(_FakeCoordinator(client))
    runtime.site_region_code = "WGN"
    runtime.staged_region_code = "WGN"

    await runtime.async_refresh(force=True)

    assert runtime.country_code == "AU"
    assert runtime.site_region_code is None
    assert runtime.staged_region_code is None
    assert client.dashboard_summary_requests == 1
    assert client.profile_requests == []

    runtime.set_region("VIC")
    await runtime.async_load_profiles(
        region_code="VIC",
        commonly_used=True,
        force=True,
    )

    assert runtime.site_region_code == "VIC"
    assert runtime.staged_region_code == "VIC"
    assert client.profile_requests == [("AU", "VIC", True)]


async def test_runtime_dashboard_country_fallback_is_optional() -> None:
    coordinator = _FakeCoordinator(_FakeGridProfileClient())
    coordinator.client = SimpleNamespace()
    runtime = GridProfileRuntime(coordinator)

    assert await runtime._async_derive_country() is None  # noqa: SLF001

    coordinator.client.system_dashboard_summary = AsyncMock(
        side_effect=RuntimeError("dashboard unavailable")
    )
    assert await runtime._async_derive_country() is None  # noqa: SLF001


async def test_runtime_resolves_current_profile_from_all_profiles() -> None:
    client = _FakeGridProfileClient()
    client.activation_record = {
        "address": {"state": "VIC", "country": "AU"},
        "grid_profile": "agf:export",
    }

    async def profile_payload(
        *,
        country: str,
        state: str,
        commonly_used: bool,
    ) -> dict[str, object]:
        client.profile_requests.append((country, state, commonly_used))
        if commonly_used:
            return {
                "grid_profiles": {
                    "VIC, AU": [
                        {
                            "name": "Australia Region A",
                            "profile_id": "agf:common",
                        }
                    ]
                }
            }
        return client.profile_payload

    client.async_get_grid_profiles_filtered = profile_payload  # type: ignore[method-assign]
    runtime = GridProfileRuntime(_FakeCoordinator(client))

    await runtime.async_refresh(force=True)

    assert client.profile_requests == [("AU", "VIC", True), ("AU", "VIC", False)]
    assert (
        runtime.current_profile_display()
        == "AS/NZS 4777.2: 2020 Australia A Region 0 kW Export (1.3.9)"
    )
    assert runtime.current_profile_attributes() == {
        "profile_id": "agf:export",
        "profile_group": "VIC, AU",
        "pel_enabled": True,
        "is_277v_compatible": None,
        "recommended": False,
        "source": "activation_record",
        "country_code": "AU",
        "region_code": "VIC",
        "support_state": SUPPORT_CONFIRMED,
        "gateway_target_count": 0,
    }


async def test_runtime_prefers_activation_envoys_selected_profile() -> None:
    client = _FakeGridProfileClient()
    client.activation_record = {
        "system": {"countryCode": "AU"},
        "address": {"state": "VIC", "country": "AU"},
        "envoys": [
            {
                "serial_num": "122532006376",
                "part_num": "800-00555-r01",
                "ensemble_envoy": True,
                "grid_profile_id": "agf:export",
                "grid_profile_name": (
                    "AS/NZS 4777.2: 2020 Australia A Region 0 kW Export (1.3.9)"
                ),
                "requested_profile_id": "agf:common",
            }
        ],
    }
    client.activation_devices_payload = {
        "devices": [
            {
                "envoyCombiner": {"IQ Gateway": ["122532006376"]},
                "ensembleEnvoy": True,
                "envoyGridProfile": {
                    "selected_profile_id": "agf:common",
                    "selected_grid_profile_name": (
                        "AS/NZS 4777.2: 2020 Australia A Region (1.3.12)"
                    ),
                    "requested_profile_id": None,
                },
            }
        ]
    }
    runtime = GridProfileRuntime(_FakeCoordinator(client))
    runtime._set_pending_profile("agf:common", "122532006376", explicit=False)

    await runtime.async_refresh(force=True)

    assert (
        runtime.current_profile_display()
        == "AS/NZS 4777.2: 2020 Australia A Region (1.3.12)"
    )
    assert runtime.pending_profile_id is None
    assert runtime.requested_profile_id is None
    target = runtime.gateway_targets["122532006376"]
    assert target.current_profile_id == "agf:common"
    assert target.current_profile_name == (
        "AS/NZS 4777.2: 2020 Australia A Region (1.3.12)"
    )
    assert target.part_num == "800-00555-r01"
    assert runtime.current_profile_attributes() == {
        "profile_id": "agf:common",
        "profile_group": "VIC, AU",
        "pel_enabled": False,
        "is_277v_compatible": False,
        "recommended": True,
        "source": "gateway",
        "country_code": "AU",
        "region_code": "VIC",
        "support_state": SUPPORT_CONFIRMED,
        "gateway_target_count": 1,
    }


async def test_runtime_requires_gateway_metadata_before_apply() -> None:
    client = _FakeGridProfileClient()
    client.activation_record = {
        "system": {"countryCode": "AU"},
        "address": {"state": "VIC", "country": "AU"},
        "envoys": [
            {
                "serial_num": "122532006376",
                "part_num": "800-00555-r01",
            }
        ],
    }
    runtime = GridProfileRuntime(_FakeCoordinator(client))

    await runtime.async_refresh(force=True)
    runtime.set_staged_profile("agf:common")

    with pytest.raises(ServiceValidationError):
        await runtime.async_apply_staged()


async def test_runtime_applies_with_activation_root_gateway_without_part_num() -> None:
    client = _FakeGridProfileClient()
    client.activation_record = {
        "system": {"countryCode": "AU"},
        "address": {"state": "VIC", "country": "AU"},
        "ensemble_envoy": "122532006376",
        "grid_profile": "agf:common",
        "requested_profile": "agf:common",
    }
    client.activation_devices_payload = {"devices": [{"serial_num": "122532006376"}]}
    runtime = GridProfileRuntime(_FakeCoordinator(client))

    await runtime.async_refresh(force=True)
    runtime.set_staged_profile("agf:common")
    await runtime.async_apply_staged()

    assert client.apply_requests[-1] == {
        "gateway_serial": "122532006376",
        "part_num": None,
        "ensemble_envoy": True,
        "profile_id": "agf:common",
    }


async def test_runtime_clears_pending_when_target_device_status_matches() -> None:
    client = _FakeGridProfileClient()
    client.activation_record = {
        "system": {"countryCode": "AU"},
        "address": {"state": "VIC", "country": "AU"},
        "ensemble_envoy": "122532006376",
        "grid_profile": "agf:old",
        "requested_profile": "agf:old",
    }
    client.activation_devices_payload = {"devices": [{"serial_num": "122532006376"}]}
    runtime = GridProfileRuntime(_FakeCoordinator(client))

    await runtime.async_refresh(force=True)
    runtime.set_staged_profile("agf:common")
    await runtime.async_apply_staged()

    assert runtime.pending_profile_id == "agf:common"

    client.activation_record = {
        "system": {"countryCode": "AU"},
        "address": {"state": "VIC", "country": "AU"},
        "ensemble_envoy": "122532006376",
        "grid_profile": "agf:common",
        "requested_profile": "agf:common",
    }
    client.activation_devices_payload = {
        "devices": [
            {
                "envoyCombiner": {"IQ Gateway": ["122532006376"]},
                "ensembleEnvoy": True,
                "envoyGridProfile": {
                    "selected_profile_id": "agf:old",
                    "requested_profile_id": "agf:common",
                },
            }
        ]
    }
    await runtime.async_refresh(force=True)

    assert runtime.pending_profile_id == "agf:common"
    assert runtime.pending_gateway_serial == "122532006376"

    client.activation_devices_payload = {
        "devices": [
            {
                "envoyCombiner": {"IQ Gateway": ["122532006376"]},
                "ensembleEnvoy": True,
                "envoyGridProfile": {
                    "selected_profile_id": "agf:common",
                    "requested_profile_id": None,
                },
            }
        ]
    }
    await runtime.async_refresh(force=True)

    assert runtime.pending_profile_id is None
    assert runtime.pending_gateway_serial is None


async def test_runtime_starts_and_cancels_pending_refresh_task() -> None:
    client = _FakeGridProfileClient()
    client.activation_record = {
        "system": {"countryCode": "AU"},
        "address": {"state": "VIC", "country": "AU"},
        "ensemble_envoy": "122532006376",
        "grid_profile": "agf:old",
        "requested_profile": "agf:old",
    }
    client.activation_devices_payload = {"devices": [{"serial_num": "122532006376"}]}
    coord = _FakeCoordinator(client)
    coord.hass = SimpleNamespace(
        async_create_task=lambda coro, name=None: asyncio.create_task(coro, name=name)
    )
    runtime = GridProfileRuntime(coord)

    await runtime.async_refresh(force=True)
    runtime.set_staged_profile("agf:common")
    await runtime.async_apply_staged()

    task = runtime._pending_refresh_task  # noqa: SLF001
    assert task is not None
    assert not task.done()

    runtime.cancel_pending_refresh()
    await asyncio.sleep(0)

    assert runtime._pending_refresh_task is None  # noqa: SLF001
    assert task.cancelled()


async def test_runtime_serializes_and_blocks_pending_grid_profile_writes() -> None:
    client = _FakeGridProfileClient()
    runtime = GridProfileRuntime(_FakeCoordinator(client))
    await runtime.async_refresh(force=True)

    first_started = asyncio.Event()
    release_first = asyncio.Event()

    async def _apply(*, before_write, **_kwargs) -> dict[str, object]:
        before_write()
        first_started.set()
        await release_first.wait()
        return {}

    write = AsyncMock(side_effect=_apply)
    client.async_apply_grid_profile = write
    first = asyncio.create_task(
        runtime.async_apply_grid_profile("agf:export", region_code="VIC")
    )
    await asyncio.wait_for(first_started.wait(), timeout=2)
    second = asyncio.create_task(runtime.async_apply_grid_profile("agf:common"))
    await asyncio.sleep(0)
    try:
        write.assert_awaited_once()
    finally:
        release_first.set()
        first_result, second_result = await asyncio.gather(
            first, second, return_exceptions=True
        )

    assert first_result["cloud_apply_status"] == "accepted"
    assert isinstance(second_result, ServiceValidationError)
    assert second_result.translation_key == "control_change_pending"
    assert runtime.pending_profile_id == "agf:export"
    write.assert_awaited_once()


async def test_runtime_reads_grid_profile_after_write_acknowledgement() -> None:
    client = _FakeGridProfileClient()
    runtime = GridProfileRuntime(_FakeCoordinator(client))
    await runtime.async_refresh(force=True)

    write_started = asyncio.Event()
    release_write = asyncio.Event()

    async def apply(*, before_write, **_kwargs) -> dict[str, object]:
        before_write()
        write_started.set()
        await release_write.wait()
        return {"accepted": True}

    client.async_apply_grid_profile = AsyncMock(side_effect=apply)
    write = asyncio.create_task(
        runtime.async_apply_grid_profile("agf:export", region_code="VIC")
    )
    await asyncio.wait_for(write_started.wait(), timeout=2)
    status = AsyncMock(
        return_value={
            "devices": [
                {
                    "serial_num": "122532006376",
                    "selected_profile_id": "agf:export",
                    "requested_profile_id": None,
                }
            ]
        }
    )
    client.async_get_activation_device_list = status
    refresh = asyncio.create_task(runtime.async_refresh_device_status(force=True))
    await asyncio.sleep(0)
    try:
        status.assert_not_awaited()
    finally:
        release_write.set()
        result, _ = await asyncio.gather(write, refresh)

    assert result["cloud_apply_status"] == "accepted"
    assert runtime.current_profile_id == "agf:export"
    assert runtime.pending_profile_id is None


async def test_runtime_preserves_pending_after_fast_polling_expires() -> None:
    coordinator = _FakeCoordinator(_FakeGridProfileClient())
    runtime = GridProfileRuntime(coordinator)
    await runtime.async_refresh(force=True)
    runtime._set_pending_profile("agf:pending", "gateway", explicit=False)
    started = runtime.pending_started_mono
    runtime._pending_poll_window_s = 0  # noqa: SLF001
    runtime._pending_refresh_task = asyncio.current_task()  # noqa: SLF001

    await runtime._async_poll_pending_profile("agf:pending")  # noqa: SLF001

    assert runtime.pending_profile_id == "agf:pending"
    assert runtime.pending_gateway_serial == "gateway"
    assert runtime.pending_started_mono == started
    assert runtime._pending_refresh_task is None  # noqa: SLF001
    with pytest.raises(ServiceValidationError) as caught:
        await runtime.async_apply_grid_profile("agf:common")
    assert caught.value.translation_key == "control_change_pending"
    assert coordinator.client.apply_requests == []


async def test_runtime_accepts_false_ensemble_envoy_metadata() -> None:
    client = _FakeGridProfileClient()
    client.activation_record = {
        "system": {"countryCode": "AU"},
        "address": {"state": "VIC", "country": "AU"},
        "envoys": [
            {
                "serial_num": "122532006376",
                "part_num": "800-00555-r01",
                "ensemble_envoy": False,
            }
        ],
    }
    runtime = GridProfileRuntime(_FakeCoordinator(client))

    await runtime.async_refresh(force=True)
    runtime.set_staged_profile("agf:common")
    await runtime.async_apply_staged()

    assert client.apply_requests[-1]["ensemble_envoy"] is False


async def test_runtime_apply_button_unavailable_for_ambiguous_gateways() -> None:
    client = _FakeGridProfileClient()
    client.activation_record = {
        "system": {"countryCode": "AU"},
        "address": {"state": "VIC", "country": "AU"},
        "envoys": [
            {
                "serial_num": "122532006376",
                "part_num": "800-00555-r01",
                "ensemble_envoy": True,
                "grid_profile_id": "agf:first",
            },
            {
                "serial_num": "122532006377",
                "part_num": "800-00555-r01",
                "ensemble_envoy": False,
                "grid_profile_id": "agf:second",
            },
        ],
    }
    runtime = GridProfileRuntime(_FakeCoordinator(client))

    await runtime.async_refresh(force=True)
    runtime.set_staged_profile("agf:common")

    assert not runtime.apply_available
    assert runtime.current_profile_display() is None
    assert runtime.current_profile_attributes() == {
        "profile_id": None,
        "profile_group": None,
        "pel_enabled": None,
        "is_277v_compatible": None,
        "recommended": None,
        "source": "ambiguous_gateway",
        "country_code": "AU",
        "region_code": "VIC",
        "support_state": SUPPORT_CONFIRMED,
        "gateway_target_count": 2,
    }
    browse = runtime.browse()
    assert browse.current_profile is None
    assert browse.requested_profile is None


async def test_runtime_apply_response_uses_target_gateway_profile() -> None:
    client = _FakeGridProfileClient()
    client.activation_record = {
        "system": {"countryCode": "AU"},
        "address": {"state": "VIC", "country": "AU"},
        "envoys": [
            {
                "serial_num": "122532006376",
                "part_num": "800-00555-r01",
                "ensemble_envoy": True,
                "grid_profile_id": "agf:first",
            },
            {
                "serial_num": "122532006377",
                "part_num": "800-00555-r01",
                "ensemble_envoy": False,
                "grid_profile_id": "agf:second",
            },
        ],
    }
    coordinator = _FakeCoordinator(client)
    coordinator.inventory_view = _FakeGridInventoryView(
        verified_primary_gateway_identity=lambda: ("122532006376", False),
        verified_gateway_identity=lambda serial: (serial, False),
    )
    runtime = GridProfileRuntime(coordinator)
    await runtime.async_refresh(force=True)

    response = await runtime.async_apply_grid_profile(
        "agf:common",
        region_code="VIC",
        gateway_serial="122532006376",
    )

    assert response["selected_profile_id"] == "agf:first"
    assert runtime.pending_gateway_serial == "122532006376"
    assert client.profile_requests == [
        ("AU", "VIC", True),
        ("AU", "VIC", False),
    ]


def test_grid_profile_runtime_helper_and_lookup_edge_paths() -> None:
    class _Unprintable:
        def __str__(self) -> str:
            raise ValueError

    assert _clean_text(_Unprintable()) is None
    assert _coerce_bool(1) is True
    assert _coerce_bool("yes") is True
    assert _coerce_bool("no") is False
    assert _coerce_bool("maybe") is None
    assert ActivationRegion("AU", "VIC", "").label == "VIC, AU"
    assert _group_matches_region("", country="AU", state="VIC")
    assert not _group_matches_region("VIC, NZ", country="AU", state="VIC")

    runtime = GridProfileRuntime(_FakeCoordinator(_FakeGridProfileClient()))
    runtime.country_code = "AU"
    runtime.regions_by_country = {"AU": [ActivationRegion("AU", "VIC", "Victoria")]}
    runtime.staged_region_code = "VIC"
    profile = GridProfile(
        profile_id="agf:fallback",
        name="Fallback profile",
        group="ACT, AU",
        country="AU",
        state="ACT",
    )
    runtime.catalog_cache[("NZ", "WGN", True)] = (
        9_999_999_999.0,
        [
            GridProfile(
                profile_id="agf:nz",
                name="New Zealand profile",
                group="WGN, NZ",
                country="NZ",
                state="WGN",
            )
        ],
    )
    runtime.catalog_cache[("AU", "ACT", True)] = (
        9_999_999_999.0,
        [profile],
    )
    runtime.catalog_cache[("AU", "VIC", True)] = (
        9_999_999_999.0,
        [
            GridProfile(
                profile_id="agf:vic",
                name="Victoria profile",
                group="VIC, AU",
                country="AU",
                state="VIC",
            )
        ],
    )

    assert runtime.list_mode_option == COMMONLY_USED_OPTION
    assert runtime.staged_region_label == "VIC, AU - Victoria"
    assert runtime.staged_profile_options == ["VIC, AU: Victoria profile"]
    assert runtime.status == "unknown"
    runtime._set_pending_profile("agf:pending", "gateway", explicit=False)
    assert runtime.status == "pending"
    runtime._clear_pending_profile()
    runtime.support_state = SUPPORT_CONFIRMED
    assert runtime.status == "available"
    runtime.support_state = SUPPORT_UNKNOWN
    assert runtime.region_for_code(None) is None
    assert runtime.region_code_for_label("") is None
    assert runtime.region_code_for_label("VIC") == "VIC"
    assert runtime.region_code_for_label("VIC, AU - Victoria") == "VIC"
    assert runtime.region_code_for_label("missing") is None
    assert runtime.profile_for_id("agf:fallback") == profile
    assert runtime.profile_for_id("missing") is None
    assert runtime.profile_for_id_in_region(None, "VIC") is None
    runtime.current_profile_id = "agf:uncached"
    assert runtime.current_profile_display() == "agf:uncached"
    assert runtime.profile_id_for_label("") is None
    assert runtime.profile_id_for_label("VIC, AU: Victoria profile") == "agf:vic"
    assert runtime.profile_id_for_label("Victoria profile") == "agf:vic"
    assert runtime.profile_id_for_label("missing") is None
    runtime.set_search_query("vic")
    assert runtime.staged_query == "vic"

    runtime.activation_record = {}
    runtime.coordinator.battery_country_code = None
    runtime.coordinator.battery_region = None
    assert runtime._derive_country() is None  # noqa: SLF001
    assert runtime._find_country_code("Australia") is None  # noqa: SLF001
    assert runtime._find_country_code(["Australia", "AU"]) == "AU"  # noqa: SLF001
    assert runtime._find_region_code("") is None  # noqa: SLF001
    assert runtime._find_region_code("Victoria") == "VIC"  # noqa: SLF001
    assert runtime._find_region_code("VIC, AU - Victoria") == "VIC"  # noqa: SLF001
    assert runtime._find_region_code(["missing", "VIC"]) == "VIC"  # noqa: SLF001


def test_grid_profile_runtime_parser_edge_paths() -> None:
    runtime = GridProfileRuntime(_FakeCoordinator(_FakeGridProfileClient()))

    assert runtime._envoy_serials_from_record(  # noqa: SLF001
        {"serial_num": "122532006376"}
    ) == {"122532006376"}
    assert runtime._envoy_serials_from_record(  # noqa: SLF001
        {"envoyCombiner": {"IQ Gateway": "122532006376"}}
    ) == {"122532006376"}
    assert (
        runtime._envoy_serials_from_record({"envoyCombiner": {}})
        == set()  # noqa: SLF001
    )
    assert (
        runtime._envoy_serials_from_record(  # noqa: SLF001
            {"envoyCombiner": {"IQ Gateway": []}}
        )
        == set()
    )

    with pytest.raises(ValueError, match="not an object"):
        runtime._parse_reference(None)  # noqa: SLF001
    with pytest.raises(ValueError, match="country regions"):
        runtime._parse_reference({})  # noqa: SLF001
    runtime._parse_reference(  # noqa: SLF001
        {
            "regions": {
                "": [],
                "NZ": "invalid",
                "AU": [
                    None,
                    {"countryCode": "AU"},
                    {
                        "countryCode": "AU",
                        "regionCode": "VIC",
                        "regionName": "",
                        "id": "invalid",
                    },
                ],
            }
        }
    )
    assert runtime.regions_by_country["AU"] == [ActivationRegion("AU", "VIC", "VIC")]

    runtime._parse_activation_record(  # noqa: SLF001
        {
            "envoy_serial_numbers": ["122532006376"],
            "grid_profile": "agf:current",
        }
    )
    assert runtime.gateway_targets == {}
    assert runtime.current_profile_id == "agf:current"
    runtime._parse_activation_devices([None])  # noqa: SLF001
    runtime._parse_activation_devices("invalid")  # noqa: SLF001
    runtime._parse_activation_devices(  # noqa: SLF001
        {
            "requested_profile_id": "agf:requested",
            "requested_grid_profile_name": "Requested profile",
        }
    )
    assert runtime.requested_profile_id == "agf:requested"
    runtime_without_target = GridProfileRuntime(
        _FakeCoordinator(_FakeGridProfileClient())
    )
    runtime_without_target._parse_activation_devices(  # noqa: SLF001
        {"requested_profile_id": "agf:requested-without-target"}
    )
    assert runtime_without_target.requested_profile_id == "agf:requested-without-target"

    with pytest.raises(ValueError, match="not an object"):
        runtime._parse_profiles(  # noqa: SLF001
            None,
            country="AU",
            state="VIC",
            commonly_used=False,
        )
    profiles = runtime._parse_profiles(  # noqa: SLF001
        {
            "grid_profiles": {
                "VIC": "invalid",
                "VIC, AU": [
                    None,
                    {},
                    {"profile_id": "agf:valid", "name": "Valid profile"},
                    {"profile_id": "agf:valid", "name": "Duplicate profile"},
                ],
            }
        },
        country="AU",
        state="VIC",
        commonly_used=False,
    )
    assert [profile.profile_id for profile in profiles] == ["agf:valid"]


async def test_grid_profile_runtime_optional_and_browse_edge_paths() -> None:
    client = _FakeGridProfileClient()
    coordinator = _FakeCoordinator(client)
    runtime = GridProfileRuntime(coordinator)

    runtime._record_activation_failure(  # noqa: SLF001
        aiohttp.ClientResponseError(None, (), status=403)
    )
    assert runtime.support_state == SUPPORT_DENIED

    coordinator._endpoint_family_should_run = lambda _family, force=False: False  # type: ignore[method-assign]
    assert (await runtime.async_refresh()).support_state == SUPPORT_DENIED
    assert await GridProfileRuntime(coordinator).async_load_profiles() == []

    coordinator._endpoint_family_should_run = lambda _family, force=False: True  # type: ignore[method-assign]
    runtime.support_state = SUPPORT_CONFIRMED
    runtime.country_code = None
    runtime.staged_region_code = None
    assert await runtime.async_load_profiles() == []

    await runtime.async_refresh(force=True)
    result = runtime.browse(
        region_code="VIC",
        query="common",
        commonly_used=True,
    )
    assert result.profiles
    assert runtime.browse_dict()["support_state"] == SUPPORT_CONFIRMED
    assert runtime._target_for_serial("122532006376") is not None  # noqa: SLF001
    assert runtime.diagnostics()["profile_count"] == 1


async def test_grid_profile_runtime_pending_and_apply_error_paths() -> None:
    client = _FakeGridProfileClient()
    runtime = GridProfileRuntime(_FakeCoordinator(client))

    with pytest.raises(ServiceValidationError) as raised:
        await runtime.async_apply_grid_profile("agf:common")
    assert raised.value.translation_key == "grid_profile_profile_invalid"

    runtime.support_state = SUPPORT_SESSION_EXPIRED
    with pytest.raises(ServiceValidationError) as raised:
        await runtime.async_apply_grid_profile("agf:common")
    assert raised.value.translation_key == "grid_profile_session_expired"

    await runtime.async_refresh(force=True)
    runtime.set_staged_profile("agf:common")
    task = asyncio.create_task(asyncio.sleep(60))
    runtime._pending_refresh_task = task  # noqa: SLF001
    runtime._clear_pending_profile()  # noqa: SLF001
    await asyncio.sleep(0)
    assert task.cancelled()

    runtime._set_pending_profile("agf:pending", "gateway", explicit=False)
    runtime._pending_poll_interval_s = 0  # noqa: SLF001

    async def clear_pending_after_refresh(*, force: bool = False) -> object:
        runtime._clear_pending_profile()
        return runtime.browse()

    runtime.async_refresh_device_status = AsyncMock(  # type: ignore[method-assign]
        side_effect=clear_pending_after_refresh
    )
    runtime._pending_refresh_task = asyncio.current_task()  # noqa: SLF001
    await runtime._async_poll_pending_profile("agf:pending")  # noqa: SLF001
    runtime.async_refresh_device_status.assert_awaited_once_with(force=False)
    assert runtime._pending_refresh_task is None  # noqa: SLF001

    runtime._set_pending_profile("agf:break", "gateway", explicit=False)

    async def clear_during_sleep(_delay: float) -> None:
        runtime._clear_pending_profile()

    with patch(
        "custom_components.enphase_ev.grid_profile_runtime.asyncio.sleep",
        side_effect=clear_during_sleep,
    ):
        await runtime._async_poll_pending_profile("agf:break")  # noqa: SLF001

    runtime.async_refresh_device_status.reset_mock()
    runtime._set_pending_profile("agf:denied", "gateway", explicit=False)
    runtime.support_state = SUPPORT_DENIED
    await runtime._async_poll_pending_profile("agf:denied")  # noqa: SLF001
    runtime.async_refresh_device_status.assert_awaited_once_with(force=False)

    runtime.async_refresh_device_status.reset_mock()
    runtime._set_pending_profile("agf:denied-during-sleep", "gateway", explicit=False)
    runtime.support_state = SUPPORT_CONFIRMED

    async def deny_during_sleep(_delay: float) -> None:
        runtime.support_state = SUPPORT_DENIED

    with patch(
        "custom_components.enphase_ev.grid_profile_runtime.asyncio.sleep",
        side_effect=deny_during_sleep,
    ):
        await runtime._async_poll_pending_profile(  # noqa: SLF001
            "agf:denied-during-sleep"
        )
    runtime.async_refresh_device_status.assert_awaited_once_with(force=False)
    runtime.support_state = SUPPORT_CONFIRMED

    runtime._set_pending_profile("agf:cancel", "gateway", explicit=False)
    runtime._pending_poll_interval_s = 60  # noqa: SLF001
    poll_task = asyncio.create_task(
        runtime._async_poll_pending_profile("agf:cancel")  # noqa: SLF001
    )
    await asyncio.sleep(0)
    poll_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await poll_task
    runtime._clear_pending_profile()  # noqa: SLF001

    runtime.async_refresh = AsyncMock(return_value=runtime.browse())  # type: ignore[method-assign]
    client.async_apply_grid_profile = AsyncMock(  # type: ignore[method-assign]
        side_effect=ServiceValidationError("invalid")
    )
    with pytest.raises(ServiceValidationError, match="invalid"):
        await runtime.async_apply_staged()

    client.async_apply_grid_profile = AsyncMock(  # type: ignore[method-assign]
        side_effect=RuntimeError("failed")
    )
    with pytest.raises(RuntimeError, match="failed"):
        await runtime.async_apply_staged()


@pytest.mark.parametrize(
    "error",
    [
        Unauthorized(),
        EnphaseLoginWallUnauthorized(
            endpoint="/settings", request_label="GET /settings"
        ),
        aiohttp.ClientResponseError(request_info=None, history=(), status=401),
        ConfigEntryAuthFailed(),
    ],
)
async def test_settings_session_rejection_is_distinct_from_installer_denial(
    error,
) -> None:
    from custom_components.enphase_ev.api_client.errors import ActivationSessionExpired

    client = _make_api_client()
    client._text = AsyncMock(side_effect=error)
    with pytest.raises(ActivationSessionExpired):
        await client.async_prepare_activation_auth()


@pytest.mark.parametrize(
    "operation",
    [
        "async_refresh",
        "async_refresh_device_status",
        "_async_refresh_read_only_settings",
    ],
)
async def test_runtime_reports_session_rejection_without_installer_denial(
    operation,
) -> None:
    from custom_components.enphase_ev.api_client.errors import ActivationSessionExpired

    client = _FakeGridProfileClient()
    client.async_prepare_activation_auth = AsyncMock(
        side_effect=ActivationSessionExpired("session")
    )
    runtime = GridProfileRuntime(_FakeCoordinator(client))
    result = await getattr(runtime, operation)()
    assert result.support_state == "session_expired"
    assert not runtime.installer_access_confirmed
    assert client.reference_requests == 0


async def test_runtime_reports_session_rejection_during_request_retry() -> None:
    from custom_components.enphase_ev.api_client.errors import ActivationSessionExpired

    client = _FakeGridProfileClient()
    client.async_get_activation_record = AsyncMock(
        side_effect=ActivationSessionExpired("session")
    )
    client.settings_grid_profiles = [("gateway", "Australia A")]
    runtime = GridProfileRuntime(_FakeCoordinator(client))
    result = await runtime.async_refresh()
    assert result.support_state == "session_expired"


async def test_session_failure_takes_precedence_over_installer_denial() -> None:
    from custom_components.enphase_ev.api_client.errors import ActivationSessionExpired

    client = _FakeGridProfileClient()
    client.async_get_activation_reference_data = AsyncMock(
        side_effect=ActivationAccessDenied("installer")
    )
    client.async_get_activation_record = AsyncMock(
        side_effect=ActivationSessionExpired("session")
    )
    runtime = GridProfileRuntime(_FakeCoordinator(client))
    result = await runtime.async_refresh()
    assert result.support_state == "session_expired"


@pytest.mark.parametrize("during_sleep", [False, True])
async def test_pending_poll_stops_after_session_rejection(during_sleep) -> None:
    runtime = GridProfileRuntime(_FakeCoordinator(_FakeGridProfileClient()))
    runtime._set_pending_profile("agf:pending", "gateway", explicit=False)
    runtime.support_state = SUPPORT_CONFIRMED if during_sleep else "session_expired"
    runtime.async_refresh_device_status = AsyncMock()

    async def reject_session(_delay: float) -> None:
        runtime.support_state = "session_expired"

    with patch(
        "custom_components.enphase_ev.grid_profile_runtime.asyncio.sleep",
        side_effect=reject_session,
    ), patch(
        "custom_components.enphase_ev.grid_profile_runtime.time.monotonic",
        side_effect=[0, 1, 2, 100000, 100000],
    ):
        await runtime._async_poll_pending_profile("agf:pending")
    runtime.async_refresh_device_status.assert_not_awaited()
    assert runtime.pending_profile_id == "agf:pending"
    assert runtime.pending_gateway_serial == "gateway"


async def test_settings_permission_denial_does_not_request_reauthentication():
    client = _make_api_client()
    client._text = AsyncMock(
        side_effect=aiohttp.ClientResponseError(
            request_info=None, history=(), status=403
        )
    )
    with pytest.raises(ActivationAccessDenied):
        await client.async_prepare_activation_auth()


async def test_grid_session_failure_starts_entry_reauth(hass):
    from unittest.mock import MagicMock
    from custom_components.enphase_ev.api_client.errors import ActivationSessionExpired

    coordinator = _FakeCoordinator(_FakeGridProfileClient())
    coordinator.hass = hass
    coordinator.config_entry = SimpleNamespace(async_start_reauth=MagicMock())
    coordinator.client.async_prepare_activation_auth = AsyncMock(
        side_effect=ActivationSessionExpired("expired")
    )
    runtime = GridProfileRuntime(coordinator)
    result = await runtime.async_refresh()
    assert result.support_state == "session_expired"
    coordinator.config_entry.async_start_reauth.assert_called_once_with(hass)


@pytest.mark.parametrize("method", ["GET", "PUT"])
async def test_activation_login_wall_recovery_never_replays_write(method):
    client = _make_api_client()
    error = EnphaseLoginWallUnauthorized(
        endpoint="/activation", request_label="request"
    )
    client._json = AsyncMock(side_effect=[error, {"recovered": True}])
    client.async_prepare_activation_auth = AsyncMock(return_value=True)
    if method == "GET":
        assert await client._activation_payload(method, "url", headers={}) == {
            "recovered": True
        }
        client.async_prepare_activation_auth.assert_awaited_once_with(force=True)
    else:
        with pytest.raises(ActivationSessionExpired):
            await client._activation_payload(method, "url", headers={})
        client.async_prepare_activation_auth.assert_not_awaited()
    assert client._json.await_count == (2 if method == "GET" else 1)


@pytest.mark.parametrize(
    "provider_error",
    [Unauthorized(), aiohttp.ClientResponseError(None, (), status=401)],
)
async def test_activation_write_401_expires_session_without_replaying(provider_error):
    client = _make_api_client()
    client._json = AsyncMock(side_effect=provider_error)
    client.async_prepare_activation_auth = AsyncMock(return_value=True)

    with pytest.raises(ActivationSessionExpired) as expired:
        await client._activation_payload("PUT", "url", headers={})

    assert expired.value.__cause__ is provider_error
    client._json.assert_awaited_once()
    client.async_prepare_activation_auth.assert_not_awaited()


@pytest.mark.parametrize("settings", [None, [("", "No gateway"), ("gateway", None)]])
async def test_activation_outage_ignores_unusable_settings_labels(settings):
    client = _FakeGridProfileClient()
    client.activation_settings_grid_profiles = Mock(return_value=settings)
    client.async_get_activation_device_list = AsyncMock(
        side_effect=aiohttp.ClientResponseError(None, (), status=503)
    )
    runtime = GridProfileRuntime(_FakeCoordinator(client))

    await runtime.async_refresh_device_status(force=True)

    assert not runtime.settings_fallback_available
    assert runtime.support_state == SUPPORT_UNAVAILABLE


async def test_grid_owner_access_keeps_reference_retry_separate():
    client = _FakeGridProfileClient()
    client.settings_grid_profiles = [("122532006376", "Settings profile")]
    rate_limit = aiohttp.ClientResponseError(
        None, (), status=429, headers={"Retry-After": "600"}
    )
    client.async_get_activation_reference_data = AsyncMock(side_effect=rate_limit)
    client.async_get_activation_record = AsyncMock(
        side_effect=ActivationAccessDenied("Installer access required")
    )
    coordinator = _FakeCoordinator(client)
    runtime = GridProfileRuntime(coordinator)

    await runtime.async_refresh(force=True, load_profiles=False)

    assert runtime.support_state == SUPPORT_READ_ONLY
    assert runtime.current_profile_display() == "Settings profile"
    assert coordinator.failures[0][0] == ACTIVATION_GRID_PROFILE_RECORD_FAMILY
    assert coordinator.successes == [ACTIVATION_GRID_PROFILE_FAMILY]


async def test_grid_status_rate_limit_preserves_pending_request():
    client = _FakeGridProfileClient()
    coordinator = _FakeCoordinator(client)
    runtime = GridProfileRuntime(coordinator)
    await runtime.async_refresh(force=True)
    rate_limit = aiohttp.ClientResponseError(
        None, (), status=429, headers={"Retry-After": "600"}
    )

    async def apply(**kwargs):
        client.async_get_activation_device_list = AsyncMock(side_effect=rate_limit)
        return await original_apply(**kwargs)

    original_apply = client.async_apply_grid_profile
    client.async_apply_grid_profile = apply

    result = await runtime.async_apply_grid_profile("agf:export", region_code="VIC")

    assert result["cloud_apply_status"] == "accepted"
    assert runtime.pending_profile_id == "agf:export"
    assert runtime.support_state == SUPPORT_UNAVAILABLE
    assert coordinator.failures[-1] == (ACTIVATION_GRID_PROFILE_FAMILY, rate_limit)


async def test_ambiguous_inventory_blocks_grid_settings_outage_fallback():
    client = _FakeGridProfileClient()
    client.settings_grid_profiles = [("122532006376", "Settings profile")]
    client.async_get_activation_device_list = AsyncMock(
        side_effect=aiohttp.ClientResponseError(None, (), status=503)
    )
    coordinator = _FakeCoordinator(client)
    coordinator.inventory_view = _FakeGridInventoryView(
        verified_primary_gateway_identity=lambda: (None, True)
    )
    runtime = GridProfileRuntime(coordinator)

    await runtime.async_refresh_device_status(force=True)

    assert runtime.support_state == SUPPORT_UNAVAILABLE
    assert not runtime.settings_fallback_available
    assert runtime.current_profile_display() is None


async def test_grid_refresh_keeps_existing_settings_fallback_during_throttle():
    client = _FakeGridProfileClient()
    client.settings_grid_profiles = [("122532006376", "Settings profile")]
    outage = aiohttp.ClientResponseError(None, (), status=503)
    client.async_get_activation_device_list = AsyncMock(side_effect=outage)
    coordinator = _FakeCoordinator(client)
    coordinator.inventory_view = _FakeGridInventoryView(
        verified_primary_gateway_identity=lambda: ("122532006376", False)
    )
    runtime = GridProfileRuntime(coordinator)
    await runtime.async_refresh_device_status(force=True)
    assert runtime.settings_fallback_available
    rate_limit = aiohttp.ClientResponseError(
        None, (), status=429, headers={"Retry-After": "600"}
    )
    client.async_get_activation_reference_data = AsyncMock(side_effect=rate_limit)

    await runtime.async_refresh(load_profiles=False)

    assert runtime.settings_fallback_available
    assert runtime.current_profile_display() == "Settings profile"
    assert coordinator.failures[-1] == (ACTIVATION_GRID_PROFILE_FAMILY, outage)


async def test_grid_catalog_loads_an_uncached_region_without_force():
    client = _FakeGridProfileClient()
    runtime = GridProfileRuntime(_FakeCoordinator(client))
    await runtime.async_refresh(force=True, load_profiles=False)

    assert await runtime.async_load_profiles(region_code="VIC")
    assert client.profile_requests == [("AU", "VIC", True)]
