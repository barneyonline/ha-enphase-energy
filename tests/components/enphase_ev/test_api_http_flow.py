"""Coverage-focused tests for HTTP helpers, authentication, and fetch helpers."""

from __future__ import annotations

import base64
import asyncio
import json
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import aiohttp
from homeassistant.util import dt as dt_util
import pytest
from yarl import URL

from custom_components.enphase_ev.api_client import authentication as api_authentication
from custom_components.enphase_ev import api
from custom_components.enphase_ev.api_client import common as api_common
from custom_components.enphase_ev.api_client.errors import (
    ActivationReadDeferred,
    ActivationSessionExpired,
    ActivationSettingsRetryError,
)
from custom_components.enphase_ev.cloud_retry import retry_after_delay

from .api_test_helpers import ResponseContent


def test_runtime_read_scope_skips_work_when_already_retired():
    read = Mock()
    with (
        pytest.raises(asyncio.CancelledError),
        api_common.runtime_read_scope(lambda: False),
    ):
        read()
    read.assert_not_called()


def _build_jwt(exp: int) -> str:
    payload = {"exp": exp}
    payload_b64 = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode()
    return f"hdr.{payload_b64.rstrip('=')}.sig"


def _make_cre(status: int, message: str = "error") -> aiohttp.ClientResponseError:
    req_info = SimpleNamespace(real_url="https://example.test")
    return aiohttp.ClientResponseError(
        request_info=req_info, history=(), status=status, message=message
    )


@pytest.mark.parametrize(
    ("markup", "login"),
    [
        ('<form><input type="password"></form>', True),
        ('<form action="/login/login"></form>', True),
        (
            '<form action="https://other.example/login"><input type="password"></form>',
            False,
        ),
        ('<form action="https://["><input type="password"></form>', False),
        ('<form hidden action="/login/login"><input type="password"></form>', False),
        ('<template><div><input type="password"></div></template>', False),
        ('<textarea><input type="password"></textarea>', False),
        ('<div hidden><input type="password"></div>', False),
        ('<div inert><input type="password"></div>', False),
        ('<fieldset disabled><input type="password"></fieldset>', False),
        (
            '<form><fieldset disabled><legend><input type="password"></legend></fieldset></form>',
            True,
        ),
        (
            '<fieldset disabled><legend>Notice</legend><legend><input type="password"></legend></fieldset>',
            False,
        ),
        (
            '<div hidden><fieldset disabled><legend><input type="password"></legend></fieldset></div>',
            False,
        ),
        ('<input disabled type="password">', False),
        ('<iframe><input type="password"></iframe>', False),
        ('<xmp><input type="password"></xmp>', False),
        ('<input hidden type="password"><input type="password">', True),
        ('<div hidden><p>Notice</div><form action="/login/login"></form>', True),
        ('<div><p hidden>Notice</div><form action="/login/login"></form>', True),
        ('<div hidden><iframe></div><input type="password"></iframe></div>', False),
        ('<ul><li hidden>Notice<li><form action="/login/login"></form></ul>', True),
        ('<p hidden><strong>Notice<form action="/login/login"></form>', True),
        (
            '<details open><p hidden>Notice<summary>Sign in</summary><input type="password"></details>',
            True,
        ),
        (
            '<head hidden><title>Enphase</title><body><form action="/login/login"></form>',
            True,
        ),
        (
            '<head hidden><title>Enphase</title><div hidden><input type="password"></div>',
            False,
        ),
        ('<ul><li hidden><ul><li><form action="/login/login"></form></ul></ul>', False),
        ('<p hidden><template><form action="/login/login"></form></template>', False),
        ('<!--[if IE]><input type="password"><![endif]-->', False),
        ('<form action="/elsewhere"></form><input type="password">', True),
    ],
)
def test_strict_login_detection_requires_an_active_enlighten_control(markup, login):
    from custom_components.enphase_ev.api_client.errors import _is_enphase_login_wall

    assert (
        _is_enphase_login_wall(
            endpoint="/app-api/example",
            payload=f"<html>{markup}</html>",
            expected_html=True,
        )
        is login
    )


def test_strict_login_detection_with_omitted_html_element():
    from custom_components.enphase_ev.api_client.errors import _is_enphase_login_wall

    assert _is_enphase_login_wall(
        endpoint="/app-api/example",
        payload='<!doctype html></p><body><p hidden>Notice<form action="/login/login">',
        expected_html=True,
    )


class FakeResponse:
    """Minimal async response object to exercise request helpers."""

    def __init__(
        self,
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
        json_body: object = None,
        text_body: str = "",
        raise_text: bool = False,
    ) -> None:
        self.status = status
        self._json_body = json_body
        self._text_body = text_body
        self.content = ResponseContent(text_body)
        self._raise_text = raise_text
        self.headers = headers or {"Content-Type": "application/json"}
        self.reason = "reason"
        self.request_info = SimpleNamespace(real_url="https://example.test/request")
        self.history = ()

    async def __aenter__(self) -> "FakeResponse":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False

    def raise_for_status(self) -> None:
        if self.status >= 400:
            raise aiohttp.ClientResponseError(
                self.request_info,
                self.history,
                status=self.status,
                message=self.reason,
                headers=self.headers,
            )

    async def json(self):
        return self._json_body

    async def text(self) -> str:
        if self._raise_text:
            raise RuntimeError("text unavailable")
        return self._text_body


class FakeSession:
    """Stub aiohttp.ClientSession."""

    def __init__(self, responses: list[FakeResponse]):
        self._responses = list(responses)
        self.calls: list[tuple[str, str, dict]] = []
        self.cookie_jar = aiohttp.CookieJar()

    def request(self, method: str, url: str, allow_redirects: bool = True, **kwargs):
        if not self._responses:
            raise AssertionError("No response configured for request")
        resp = self._responses.pop(0)
        resp.request_info = SimpleNamespace(real_url=url)
        self.calls.append((method, url, kwargs))
        return resp


class StubSession:
    """Lightweight object exposing only cookie_jar for auth helper tests."""

    def __init__(self) -> None:
        self.cookie_jar = aiohttp.CookieJar()


def test_should_limit_enlighten_read_request_handles_bad_string_casts() -> None:
    class BadMethod:
        def __str__(self) -> str:
            raise RuntimeError("boom")

    class BadUrl:
        def __str__(self) -> str:
            raise RuntimeError("boom")

    assert api._should_limit_enlighten_read_request(BadMethod(), api.BASE_URL) is False
    assert api._should_limit_enlighten_read_request("GET", BadUrl()) is False


def test_export_limit_readback_post_shares_the_enlighten_read_budget() -> None:
    origin = api.BASE_URL
    assert api._should_limit_enlighten_read_request(
        "POST", f"{origin}/service/site-device/api/v1/123/site-device-settings"
    )
    assert not api._should_limit_enlighten_read_request(
        "PUT", f"{origin}/site_pel_settings/123"
    )


@pytest.mark.asyncio
async def test_export_limit_summary_uses_the_authenticated_portal_get() -> None:
    payload = {"pel_type": "Not Configured", "export_limit": None}
    shared = FakeSession([])
    stateless = FakeSession([FakeResponse(json_body=payload), FakeResponse(status=401)])
    request = Mock(wraps=stateless.request)
    stateless.request = request
    reauthenticate = AsyncMock()
    client = api.EnphaseEVClient(
        shared,
        "123",
        "stored-eauth",
        "session=stored-cookie; xsrf-token=stored-csrf",
        reauth_callback=reauthenticate,
        cookie_header_session=stateless,
    )
    client._h["Authorization"] = "Bearer legacy-authorization"

    assert await client.async_get_export_limit_summary() == payload
    with pytest.raises(api.Unauthorized):
        await client.async_get_export_limit_summary()

    assert not shared.calls
    reauthenticate.assert_not_awaited()
    assert request.call_count == 2
    for call in request.call_args_list:
        assert call.args == (
            "GET",
            f"{api.BASE_URL}/app-api/123/get_pel_details",
        )
        assert call.kwargs["allow_redirects"] is False
        assert call.kwargs["headers"]["Cookie"] == (
            "session=stored-cookie; xsrf-token=stored-csrf"
        )
        assert {"json", "data"}.isdisjoint(call.kwargs)
        assert {"Authorization", "e-auth-token", "X-CSRF-Token"}.isdisjoint(
            call.kwargs["headers"]
        )


def test_activation_reference_data_shares_the_enlighten_read_budget() -> None:
    url = "https://api.enphaseenergy.com/api/v4/details/reference_data"
    assert api._should_limit_enlighten_read_request("GET", url)
    assert api._should_limit_enlighten_read_request("HEAD", url)
    assert not api._should_limit_enlighten_read_request("POST", url)
    assert not api._should_limit_enlighten_read_request("GET", f"{url}/other")
    assert not api._should_limit_enlighten_read_request("GET", f"{url}?extra=1")
    assert not api._should_limit_enlighten_read_request(
        "GET", "https://api.enphaseenergy.com.other.test/api/v4/details/reference_data"
    )


def test_grid_profile_catalog_post_shares_the_enlighten_read_budget() -> None:
    modern = f"{api.BASE_URL}/service/activation_backend_ms/api/v4/systems/123"
    legacy = f"{api.BASE_URL}/service/activation_backend/api/gateway/v4/systems/123"
    assert api._should_limit_enlighten_read_request(
        "POST", f"{modern}/grid_profiles_filtered"
    )
    assert not api._should_limit_enlighten_read_request(
        "POST", f"{legacy}/grid_profiles_filtered"
    )
    assert not api._should_limit_enlighten_read_request("POST", f"{modern}/envoys")
    assert not api._should_limit_enlighten_read_request("PUT", f"{legacy}/envoys")


@pytest.mark.parametrize(
    ("status", "error_type"),
    [(200, None), (401, ActivationSessionExpired), (403, api.ActivationAccessDenied)],
)
async def test_grid_profile_catalog_rebuilds_headers_after_401(status, error_type):
    payload = {"grid_profiles": {}}
    stateless = FakeSession(
        [FakeResponse(status=401), FakeResponse(status=status, json_body=payload)]
    )
    client = api.EnphaseEVClient(
        FakeSession([]),
        "123",
        "stored-eauth",
        "session=stored-cookie",
        cookie_header_session=stateless,
    )
    client._activation_token = "old.header.signature"

    async def renew(*, force):
        assert force
        client._activation_token = "fresh.header.signature"
        return True

    client.async_prepare_activation_auth = AsyncMock(side_effect=renew)
    if error_type is None:
        assert (
            await client.async_get_grid_profiles_filtered(country="AU", state="VIC")
            == payload
        )
    else:
        with pytest.raises(error_type):
            await client.async_get_grid_profiles_filtered(country="AU", state="VIC")

    client.async_prepare_activation_auth.assert_awaited_once_with(force=True)
    assert [method for method, _, _ in stateless.calls] == ["POST", "POST"]
    assert [
        request["headers"]["Authorization"] for _, _, request in stateless.calls
    ] == ["Bearer old.header.signature", "Bearer fresh.header.signature"]


@pytest.mark.parametrize("status", [200, 401])
async def test_grid_catalog_retries_stored_auth_after_settings_denies_access(status):
    payload = {"grid_profiles": {}}
    stateless = FakeSession(
        [FakeResponse(status=401), FakeResponse(status=status, json_body=payload)]
    )
    client = api.EnphaseEVClient(
        FakeSession([]),
        "123",
        "stored-eauth",
        "session=stored-cookie; enlighten_manager_token_production=stored.header.signature",
        cookie_header_session=stateless,
    )
    client._activation_token = "old.header.signature"
    client.async_prepare_activation_auth = AsyncMock(
        side_effect=api.ActivationAccessDenied("Settings denied access")
    )
    if status == 401:
        with pytest.raises(ActivationSessionExpired):
            await client.async_get_grid_profiles_filtered(country="AU", state="VIC")
    else:
        assert (
            await client.async_get_grid_profiles_filtered(country="AU", state="VIC")
            == payload
        )

    client.async_prepare_activation_auth.assert_awaited_once_with(force=True)
    assert [method for method, _, _ in stateless.calls] == ["POST", "POST"]
    assert stateless.calls[1][2]["headers"]["Authorization"] == (
        "Bearer stored.header.signature"
    )


@pytest.mark.parametrize("retry_after", [None, "0"])
async def test_activation_catalog_stops_if_refresh_proves_session_expired(retry_after):
    headers = {"Retry-After": retry_after} if retry_after is not None else {}
    stateless = FakeSession([FakeResponse(status=401, headers=headers)])
    client = api.EnphaseEVClient(
        FakeSession([]),
        "123",
        "stored-eauth",
        "session=fixture",
        cookie_header_session=stateless,
    )
    client._activation_token = "old.header.signature"
    client.async_prepare_activation_auth = AsyncMock(
        side_effect=ActivationSessionExpired("Settings login expired")
    )
    with pytest.raises(ActivationSessionExpired, match="Settings login expired"):
        await client.async_get_grid_profiles_filtered(country="AU", state="VIC")

    assert len(stateless.calls) == 1
    client.async_prepare_activation_auth.assert_awaited_once_with(force=True)


async def test_activation_read_preserves_unclassified_forbidden_response():
    from custom_components.enphase_ev.api_client.errors import (
        UnclassifiedForbiddenResponse,
    )

    client = api.EnphaseEVClient(
        FakeSession([]), "123", "stored-eauth", "session=fixture"
    )
    error = UnclassifiedForbiddenResponse(None, (), status=403)
    client._json = AsyncMock(side_effect=error)
    client.async_prepare_activation_auth = AsyncMock()
    with pytest.raises(UnclassifiedForbiddenResponse) as caught:
        await client.async_get_activation_device_list()

    assert caught.value is error
    client.async_prepare_activation_auth.assert_not_awaited()


async def test_activation_device_read_uses_stored_auth_when_bootstrap_is_throttled():
    payload = {"devices": []}
    stateless = FakeSession([FakeResponse(status=403), FakeResponse(json_body=payload)])
    client = api.EnphaseEVClient(
        FakeSession([]),
        "123",
        "fixture-eauth",
        "enlighten_manager_token_production=stored.header.signature",
        cookie_header_session=stateless,
    )
    client._activation_token = "old.header.signature"
    client.async_prepare_activation_auth = AsyncMock(
        side_effect=ActivationSettingsRetryError(
            aiohttp.ClientResponseError(
                None, (), status=429, headers={"Retry-After": "600"}
            )
        )
    )

    assert await client.async_get_activation_device_list() == payload
    client.async_prepare_activation_auth.assert_awaited_once_with(force=True)
    assert [call[2]["headers"]["Authorization"] for call in stateless.calls] == [
        "Bearer old.header.signature",
        "Bearer stored.header.signature",
    ]


@pytest.mark.parametrize("kind", ["http", "unauthorized", "login-wall"])
async def test_activation_read_retry_after_prevents_inline_reauth(kind):
    from custom_components.enphase_ev.api_client.errors import HttpUnauthorized

    client = api.EnphaseEVClient(
        FakeSession([]), "123", "stored-eauth", "session=fixture"
    )
    client._activation_token = "old.header.signature"
    if kind == "http":
        error = aiohttp.ClientResponseError(
            None, (), status=403, headers={"Retry-After": "600"}
        )
    elif kind == "unauthorized":
        error = HttpUnauthorized(retry_after="600")
    else:
        error = api.EnphaseLoginWallUnauthorized(
            endpoint=None, request_label="Activation", status=403
        )
        error.__cause__ = HttpUnauthorized(retry_after="600")
    client._json = AsyncMock(side_effect=error)
    client.async_prepare_activation_auth = AsyncMock()

    with pytest.raises(api.ActivationAccessDenied) as caught:
        await client.async_get_activation_device_list()

    assert retry_after_delay(caught.value) == 600
    client._json.assert_awaited_once()
    client.async_prepare_activation_auth.assert_not_awaited()


@pytest.mark.parametrize("status", [429, 503])
async def test_activation_provider_deadline_fences_legacy_reads(
    monkeypatch, loopback_sockets, grid_profile_coordinator_factory, status
):
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from custom_components.enphase_ev.api_client import activation_surface
    from custom_components.enphase_ev.grid_profile_runtime import (
        ACTIVATION_GRID_PROFILE_FAMILY,
        GridProfileRuntime,
    )

    from .test_grid_profile_runtime import _FakeGridProfileClient

    requests = []

    async def respond(request):
        requests.append(request.path)
        if request.path.endswith("/activations/123"):
            return web.Response(status=status, headers={"Retry-After": "600"})
        return web.json_response({"devices": []})

    app = web.Application()
    app.router.add_get("/{path:.*}", respond)
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        monkeypatch.setattr(
            activation_surface, "BASE_URL", str(server.make_url("/")).rstrip("/")
        )
        client = api.EnphaseEVClient(
            session, "123", "saved", None, cookie_header_session=session
        )
        grid_client = _FakeGridProfileClient()
        grid_client.share_activation_retry_deadlines = (
            client.share_activation_retry_deadlines
        )
        coordinator = grid_profile_coordinator_factory(serials=[], client=grid_client)
        runtime = GridProfileRuntime(coordinator)
        await runtime.async_refresh(force=True, load_profiles=False)
        grid_client.async_get_activation_record = client.async_get_activation_record
        grid_client.async_get_activation_device_list = (
            client.async_get_activation_device_list
        )
        await runtime.async_refresh(force=True, load_profiles=False)
        health = coordinator._endpoint_family_state(ACTIVATION_GRID_PROFILE_FAMILY)
        deadline = health.next_retry_mono
        assert health.cooldown_active
        assert health.last_status == status
        with pytest.raises(api.OptionalEndpointUnavailable, match="waiting to retry"):
            await client.async_get_activation_device_list()
        with pytest.raises(api.OptionalEndpointUnavailable, match="waiting to retry"):
            await client.async_get_activation_record()
        await runtime.async_refresh(force=True, load_profiles=False)
        await runtime.async_refresh_device_status(force=True)
        assert len(requests) == 1
        assert health.cooldown_active
        assert health.last_status == status
        assert health.next_retry_mono == deadline

        new_api = api.EnphaseEVClient(
            session, "123", "saved", None, cookie_header_session=session
        )
        replacement_client = _FakeGridProfileClient()
        replacement_client.share_activation_retry_deadlines = (
            new_api.share_activation_retry_deadlines
        )
        replacement_client.async_get_activation_record = (
            new_api.async_get_activation_record
        )
        replacement_client.async_get_activation_device_list = (
            new_api.async_get_activation_device_list
        )
        replacement = grid_profile_coordinator_factory(
            serials=[], client=replacement_client
        )
        replacement.config_entry = coordinator.config_entry
        await GridProfileRuntime(replacement).async_refresh(
            force=True, load_profiles=False
        )
        assert len(requests) == 1

        client._activation_read_retry_until["legacy"] = 0.0
        assert await client.async_get_activation_device_list() == {"devices": []}
        assert len(requests) == 2


@pytest.mark.parametrize(
    "family, status",
    [("legacy", 429), ("legacy", 503), ("catalog", 429), ("catalog", 401)],
)
async def test_activation_superseded_response_preserves_provider_delay(
    monkeypatch, loopback_sockets, family, status
):
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from custom_components.enphase_ev.api_client import activation_surface
    from custom_components.enphase_ev.api_client.errors import EnlightenReadSuperseded

    entered = asyncio.Event()
    release = asyncio.Event()
    current = True

    async def respond(_request):
        entered.set()
        await release.wait()
        return web.Response(status=status, headers={"Retry-After": "600"})

    app = web.Application()
    app.router.add_route("*", "/{path:.*}", respond)
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        monkeypatch.setattr(
            activation_surface, "BASE_URL", str(server.make_url("/")).rstrip("/")
        )
        client = api.EnphaseEVClient(
            session, "123", "saved", None, cookie_header_session=session
        )

        async def fetch():
            if family == "catalog":
                await client.async_get_grid_profiles_filtered(country="AU", state="VIC")
            else:
                await client.async_get_activation_device_list()

        async def guarded_fetch():
            with api_common.guarded_read_scope(lambda: current):
                await fetch()

        acquisition = asyncio.create_task(guarded_fetch())
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            if status == 401:
                client._activation_token = "renewed.header.signature"
                client.activation_auth_revision += 1
            else:
                current = False
        finally:
            release.set()
            with pytest.raises(EnlightenReadSuperseded):
                await acquisition
        if status == 401:
            assert client._activation_token == "renewed.header.signature"

        with pytest.raises(api.OptionalEndpointUnavailable, match="waiting to retry"):
            if family == "legacy":
                await client.async_get_activation_record()
            else:
                await fetch()


async def test_activation_record_requires_an_object():
    client = api.EnphaseEVClient(FakeSession([]), "123", "saved", None)
    client._json = AsyncMock(return_value=[])
    with pytest.raises(api.OptionalEndpointUnavailable):
        await client.async_get_activation_record()


async def test_grid_superseded_status_rejection_leaves_new_credentials_alone(
    monkeypatch, loopback_sockets
):
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from custom_components.enphase_ev.api_client import activation_surface
    from custom_components.enphase_ev.grid_profile_runtime import (
        SUPPORT_UNKNOWN,
        GridProfileRuntime,
    )

    from .test_grid_profile_runtime import _FakeCoordinator

    sent = asyncio.Event()
    release = asyncio.Event()

    async def respond(_request):
        sent.set()
        await release.wait()
        return web.Response(status=403)

    app = web.Application()
    app.router.add_get("/{path:.*}", respond)
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        monkeypatch.setattr(
            activation_surface, "BASE_URL", str(server.make_url("/")).rstrip("/")
        )
        client = api.EnphaseEVClient(
            session,
            "123",
            "saved",
            "session=fixture-old",
            cookie_header_session=session,
        )
        client._activation_token = "old.header.signature"
        client.async_prepare_activation_auth = AsyncMock(return_value=True)
        coordinator = _FakeCoordinator(client)
        runtime = GridProfileRuntime(coordinator)
        status = asyncio.create_task(runtime.async_refresh_device_status(force=True))
        try:
            await asyncio.wait_for(sent.wait(), timeout=2)
            client.update_credentials(cookie="session=fixture-new")
            client._activation_token = "new.header.signature"
        finally:
            release.set()
            await status

        assert client._activation_token == "new.header.signature"
        client.async_prepare_activation_auth.assert_awaited_once_with(force=False)
        assert runtime.support_state == SUPPORT_UNKNOWN
        assert coordinator.failures == []


async def test_activation_settings_superseded_401_does_not_reauthenticate(
    monkeypatch, loopback_sockets
):
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from custom_components.enphase_ev.api_client import activation_surface

    sent = asyncio.Event()
    release = asyncio.Event()
    reauth = AsyncMock(return_value=True)
    cookies = []

    async def respond(request):
        cookies.append(request.headers.get("Cookie"))
        if len(cookies) == 1:
            sent.set()
            await release.wait()
            return web.Response(status=401)
        return web.Response(text="<html>Settings</html>", content_type="text/html")

    app = web.Application()
    app.router.add_get("/{path:.*}", respond)
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        monkeypatch.setattr(
            activation_surface, "BASE_URL", str(server.make_url("/")).rstrip("/")
        )
        client = api.EnphaseEVClient(
            session,
            "123",
            "saved",
            "session=fixture-old",
            cookie_header_session=session,
            reauth_callback=reauth,
        )
        settings = asyncio.create_task(client.async_prepare_activation_auth(force=True))
        try:
            await asyncio.wait_for(sent.wait(), timeout=2)
            client.update_credentials(cookie="session=fixture-new")
        finally:
            release.set()
            result = await settings

        assert result is False
        assert cookies == ["session=fixture-old", "session=fixture-new"]
        reauth.assert_not_awaited()


@pytest.mark.asyncio
async def test_activation_reference_data_isolates_credentials_and_redirects() -> None:
    payload = {"countries": [{"id": "AU"}], "country_regions": {"AU": []}}
    shared = FakeSession([])
    stateless = FakeSession(
        [
            FakeResponse(json_body=payload),
            FakeResponse(status=302, headers={"Location": "https://redirect.test"}),
        ]
    )
    request = Mock(wraps=stateless.request)
    stateless.request = request
    client = api.EnphaseEVClient(
        shared,
        "123",
        "stored-eauth",
        "session=stored-cookie; xsrf-token=stored-csrf",
        cookie_header_session=stateless,
    )
    client._h["Authorization"] = "Bearer legacy-authorization"
    client._activation_token = "active.header.signature"
    client._activation_referer = (
        "https://activations-ui.enphaseenergy.com/?token=active.header.signature"
        "&siteid=123"
    )

    assert await client.async_get_activation_reference_data() == payload
    with pytest.raises(api.OptionalEndpointUnavailable):
        await client.async_get_activation_reference_data()

    assert not shared.calls
    assert request.call_count == 2
    for call in request.call_args_list:
        assert call.args == (
            "GET",
            "https://api.enphaseenergy.com/api/v4/details/reference_data",
        )
        assert call.kwargs["allow_redirects"] is False
        assert call.kwargs["headers"] == {
            "Accept": "application/json, text/plain, */*",
            "enlm-token": "active.header.signature",
            "Origin": "https://enlighten.enphaseenergy.com",
            "Referer": "https://enlighten.enphaseenergy.com/",
            "User-Agent": api._ENLIGHTEN_BROWSER_USER_AGENT,
        }


@pytest.mark.asyncio
@pytest.mark.parametrize("has_expired_token", [False, True])
async def test_activation_reference_data_requires_its_own_token(has_expired_token):
    shared = FakeSession([])
    stateless = FakeSession([])
    client = api.EnphaseEVClient(
        shared, "123", "stored-eauth", "session=test", cookie_header_session=stateless
    )
    if has_expired_token:
        client._activation_token = _build_jwt(1)

    with pytest.raises(api.OptionalEndpointUnavailable, match="reference token"):
        await client.async_get_activation_reference_data()

    assert not shared.calls
    assert not stateless.calls


@pytest.mark.parametrize("status", [401, 403])
async def test_reference_denial_preserves_legacy_activation_credentials(status):
    payload = {"devices": []}
    stateless = FakeSession(
        [FakeResponse(status=status), FakeResponse(json_body=payload)]
    )
    client = api.EnphaseEVClient(
        FakeSession([]),
        "123",
        "fixture-eauth",
        "session=fixture-cookie",
        cookie_header_session=stateless,
    )
    client._activation_token = "active.header.signature"
    client.async_prepare_activation_auth = AsyncMock(return_value=False)

    with pytest.raises(api.ActivationAccessDenied):
        await client.async_get_activation_reference_data()
    assert await client.async_get_activation_device_list() == payload

    client.async_prepare_activation_auth.assert_not_awaited()
    assert len(stateless.calls) == 2
    assert stateless.calls[-1][2]["headers"]["Authorization"] == (
        "Bearer active.header.signature"
    )


@pytest.mark.parametrize("endpoint", ["device-status", "catalog"])
async def test_activation_read_ignores_branded_error_html(
    monkeypatch, loopback_sockets, endpoint
):
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from custom_components.enphase_ev.api_client import activation_surface

    async def branded(_request):
        return web.Response(
            text="<html><script>window.OptanonWrapper = function () {}</script>Unavailable</html>",
            content_type="text/html",
        )

    app = web.Application()
    app.router.add_route("*", "/{path:.*}", branded)
    async with (
        TestServer(app) as server,
        aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as session,
    ):
        monkeypatch.setattr(
            activation_surface, "BASE_URL", str(server.make_url("/")).rstrip("/")
        )
        client = api.EnphaseEVClient(session, "123", "fixture", None)
        client.async_prepare_activation_auth = AsyncMock(return_value=False)
        with pytest.raises(api.OptionalEndpointUnavailable) as unavailable:
            if endpoint == "catalog":
                await client.async_get_grid_profiles_filtered(country="AU", state="VIC")
            else:
                await client.async_get_activation_device_list()
        assert not isinstance(unavailable.value, ActivationSessionExpired)
        client.async_prepare_activation_auth.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [429, 503])
async def test_activation_reference_retry_is_shared_and_endpoint_specific(
    monkeypatch, loopback_sockets, status
):
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from custom_components.enphase_ev.api_client import activation_surface

    async def throttled(_request):
        return web.Response(status=status, headers={"Retry-After": "600"})

    async def record(_request):
        return web.json_response({})

    app = web.Application()
    app.router.add_get("/reference", throttled)
    app.router.add_get(
        "/service/activation_backend/api/gateway/v4/activations/123", record
    )
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        monkeypatch.setattr(
            activation_surface,
            "ACTIVATION_REFERENCE_DATA_URL",
            str(server.make_url("/reference")),
        )
        monkeypatch.setattr(
            activation_surface, "BASE_URL", str(server.make_url("/")).rstrip("/")
        )
        original = api.EnphaseEVClient(
            session, "123", "saved", None, cookie_header_session=session
        )
        replacement = api.EnphaseEVClient(
            session, "123", "saved", None, cookie_header_session=session
        )
        deadlines: dict[str, float] = {}
        for client in (original, replacement):
            client._activation_token = "active.header.signature"

        with pytest.raises(aiohttp.ClientResponseError) as error:
            await original.async_get_activation_reference_data()
        assert error.value.status == status
        original.share_activation_retry_deadlines(deadlines)
        replacement.share_activation_retry_deadlines(deadlines)
        with pytest.raises(ActivationReadDeferred):
            await replacement.async_get_activation_reference_data()
        assert await replacement.async_get_activation_record() == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "headers", "error_type"),
    [
        (None, {}, aiohttp.ClientConnectionError),
        (
            307,
            {"Location": "/redirected", "Retry-After": "600"},
            api.OptionalEndpointUnavailable,
        ),
        (
            302,
            {"Location": "/login/login?expired=true", "Retry-After": "600"},
            ActivationSessionExpired,
        ),
        (403, {}, api.ActivationAccessDenied),
        (429, {"Retry-After": "600"}, aiohttp.ClientResponseError),
    ],
)
async def test_grid_profile_cloud_write_is_sent_once(
    monkeypatch, loopback_sockets, status, headers, error_type
) -> None:
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from custom_components.enphase_ev.api_client import activation_surface

    legacy_path = "/service/activation_backend/api/gateway/v4/systems/123/envoys"
    received = []

    async def respond(request):
        received.append((request.path, await request.json()))
        if status is None:
            request.transport.close()
            return web.Response()
        return web.Response(status=status, headers=headers)

    app = web.Application()
    app.router.add_put(legacy_path, respond)
    app.router.add_put("/redirected", respond)
    reauthenticate = AsyncMock()
    async with (
        TestServer(app) as server,
        aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as session,
    ):
        monkeypatch.setattr(
            activation_surface, "BASE_URL", str(server.make_url("/")).rstrip("/")
        )
        client = api.EnphaseEVClient(
            session,
            "123",
            "fixture-token",
            "session=fixture",
            reauth_callback=reauthenticate,
        )
        with pytest.raises(error_type) as caught:
            await client.async_apply_grid_profile(
                gateway_serial="fixture-gateway",
                part_num="800-00555-r01",
                ensemble_envoy=True,
                profile_id="agf:fixture-profile",
            )

    assert received == [
        (
            legacy_path,
            [
                {
                    "serial_num": "fixture-gateway",
                    "part_num": "800-00555-r01",
                    "ensemble_envoy": True,
                    "grid_profile_id": "agf:fixture-profile",
                }
            ],
        )
    ]
    reauthenticate.assert_not_awaited()
    if status == 403:
        cause = caught.value.__cause__
        assert isinstance(cause, aiohttp.ClientResponseError)
        assert cause.status == 403
    elif status == 429:
        assert caught.value.status == 429
    if "Retry-After" in headers:
        assert retry_after_delay(caught.value) == 600


@pytest.mark.parametrize(
    "operation, status",
    [
        ("export-settings", 200),
        ("export-settings", 401),
        ("export-settings", 403),
        ("export-form", 403),
        ("export-write", 200),
        ("export-write", 403),
        ("grid-write", 200),
        ("grid-write", 403),
        ("grid-settings", 403),
    ],
)
async def test_feature_transport_recognizes_login_pages_without_retrying_early(
    monkeypatch, loopback_sockets, operation, status
):
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from custom_components.enphase_ev.api_client import (
        activation_surface,
        export_limit_surface,
    )

    from .test_export_limit import form

    received = []
    reauth = AsyncMock(return_value=True)

    async def show_login(request):
        received.append(request.method)
        return web.Response(
            status=status,
            headers={"Retry-After": "600"},
            content_type="text/html",
            text='<html><form action="/login/login"><input type="password"></form></html>',
        )

    app = web.Application()
    app.router.add_route("*", "/{path:.*}", show_login)
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        url = str(server.make_url("/")).rstrip("/")
        monkeypatch.setattr(activation_surface, "BASE_URL", url)
        monkeypatch.setattr(export_limit_surface, "BASE_URL", url)
        client = api.EnphaseEVClient(
            session,
            "123",
            "saved",
            None,
            cookie_header_session=session,
            reauth_callback=reauth,
        )
        with pytest.raises(ActivationSessionExpired) as error:
            if operation == "export-settings":
                await client.async_get_export_limit_settings()
            elif operation == "export-form":
                await client.async_get_export_limit_form()
            elif operation == "export-write":
                fields = export_limit_surface.parse_form(form(), "123")
                await client.async_set_export_limit(fields, 0, 100)
            elif operation == "grid-settings":
                await client.async_prepare_activation_auth(force=True)
            else:
                await client.async_apply_grid_profile(
                    gateway_serial="fixture-gateway",
                    part_num=None,
                    ensemble_envoy=True,
                    profile_id="agf:fixture",
                )

    assert retry_after_delay(error.value) == 600
    reauth.assert_not_awaited()
    expected = "GET" if operation in {"export-form", "grid-settings"} else "PUT"
    assert received == ["POST" if operation == "export-settings" else expected]


@pytest.mark.parametrize("operation", ["catalog", "device-status", "settings"])
async def test_grid_recognized_login_wall_retries_reads_once(
    monkeypatch, loopback_sockets, operation
):
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from custom_components.enphase_ev.api_client import activation_surface

    received = []

    async def reply(request):
        received.append(request.method)
        if len(received) == 1:
            return web.Response(
                status=403,
                content_type="text/html",
                text='<html><input type="password">',
            )
        if operation == "settings":
            return web.Response(content_type="text/html", text="<html>Settings</html>")
        return web.json_response({"devices": []})

    app = web.Application()
    app.router.add_route("*", "/{path:.*}", reply)
    authenticate = AsyncMock(return_value=True)
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        monkeypatch.setattr(
            activation_surface, "BASE_URL", str(server.make_url("/")).rstrip("/")
        )
        client = api.EnphaseEVClient(
            session,
            "123",
            "saved",
            None,
            reauth_callback=authenticate,
            cookie_header_session=session,
        )
        if operation == "settings":
            assert not await client.async_prepare_activation_auth(force=True)
            authenticate.assert_awaited_once()
        else:
            client.async_prepare_activation_auth = AsyncMock(return_value=True)
            if operation == "catalog":
                result = await client.async_get_grid_profiles_filtered(
                    country="AU", state="VIC"
                )
            else:
                result = await client.async_get_activation_device_list()
            assert result == {"devices": []}
            client.async_prepare_activation_auth.assert_awaited_once_with(force=True)
            authenticate.assert_not_awaited()

    assert received == (["POST", "POST"] if operation == "catalog" else ["GET", "GET"])


@pytest.mark.parametrize(
    "body", ["full", "empty-stall", "partial-stall", "plain-complete", "plain-capped"]
)
async def test_forbidden_login_probe_bounds_its_body_read(body):
    from custom_components.enphase_ev.api_client.errors import (
        UnclassifiedForbiddenResponse,
    )
    from custom_components.enphase_ev.api_client.request_surface import (
        is_forbidden_login_page,
    )

    login = b'<html><input type="password">'
    read = AsyncMock(
        side_effect={
            "full": [login.ljust(65_536)],
            "empty-stall": [TimeoutError],
            "partial-stall": [login, TimeoutError],
            "plain-complete": [b"<html>Access denied", b""],
            "plain-capped": [b" " * 65_536],
        }[body]
    )
    response = FakeResponse(
        status=403, headers={"Content-Type": "text/html; charset=utf-8"}
    )
    response.content = SimpleNamespace(
        read=read, at_eof=lambda: body == "plain-complete"
    )

    if body in {"empty-stall", "plain-capped"}:
        with pytest.raises(UnclassifiedForbiddenResponse):
            await is_forbidden_login_page(response)
    else:
        assert await is_forbidden_login_page(response) is (body != "plain-complete")
    assert read.await_args_list[0].args == (65_536,)
    if body == "partial-stall":
        assert read.await_args_list[1].args == (65_536 - len(login),)


@pytest.mark.parametrize("operation", ["settings", "form"])
async def test_retired_export_read_cannot_start_reauthentication(
    monkeypatch, loopback_sockets, operation
):
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from custom_components.enphase_ev.api_client import (
        export_limit_surface,
        request_surface,
    )

    active = True
    probe = request_surface.is_forbidden_login_page

    async def retire_then_read(response):
        nonlocal active
        active = False
        return await probe(response)

    async def reply(_request):
        return web.Response(
            status=403,
            content_type="text/html",
            text='<html><form action="/login/login"><input type="password"></form>',
        )

    app = web.Application()
    app.router.add_route("*", "/{path:.*}", reply)
    authenticate = AsyncMock(return_value=True)
    monkeypatch.setattr(request_surface, "is_forbidden_login_page", retire_then_read)
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        monkeypatch.setattr(
            export_limit_surface, "BASE_URL", str(server.make_url("/")).rstrip("/")
        )
        client = api.EnphaseEVClient(
            session,
            "123",
            "saved",
            None,
            reauth_callback=authenticate,
            cookie_header_session=session,
        )
        with (
            pytest.raises(asyncio.CancelledError),
            api_common.runtime_read_scope(lambda: active),
        ):
            if operation == "settings":
                await client.async_get_export_limit_settings()
            else:
                await client.async_get_export_limit_form()
    authenticate.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        "malformed",
        "plain",
        "html",
        "empty-html",
        "branded-html",
        "inactive-login-markup",
        "login-html",
        "malformed-location",
        "non-redirect-status",
        "untrusted-login-location",
        "scalar",
        "stalled",
        "vendor-stalled",
        "missing-headers",
        "cancelled",
        "cancelled-before-headers",
        "cancelled-rejection",
        "timed-out-rejection",
        "retry-json",
        "retry-json-markup",
        "retry-no-content",
        "retry-login",
        "retry-plain-login",
        "forbidden-plain-login",
        "retry-cancelled",
        "retry-json-cancelled",
        "retry-timed-out",
    ],
)
async def test_grid_profile_status_acknowledgement_survives_response_body_failure(
    monkeypatch, loopback_sockets, grid_profile_coordinator_factory, body
):
    from aiohttp import web
    from aiohttp.test_utils import TestServer
    from homeassistant.exceptions import ServiceValidationError

    from custom_components.enphase_ev import grid_profile_runtime
    from custom_components.enphase_ev.api_client import (
        activation_surface,
        request_surface,
    )
    from custom_components.enphase_ev.grid_profile_runtime import GridProfileRuntime
    from custom_components.enphase_ev.sensor_control_updates import (
        EnphaseDeviceUpdateStatusSensor,
    )
    from tests.components.enphase_ev.test_control_updates import (
        _set_grid_profile_gateway_inventory,
    )
    from tests.components.enphase_ev.test_grid_profile_runtime import (
        _FakeGridProfileClient,
    )

    release = asyncio.Event()
    release_headers = asyncio.Event()
    received_request = asyncio.Event()
    reading_body = asyncio.Event()
    received = []
    read_json = request_surface._timed_response_json
    probe_login = request_surface._probe_html_login
    interrupted_html = {
        "cancelled-rejection": 403,
        "timed-out-rejection": 403,
        "retry-cancelled": 202,
        "retry-json-cancelled": 202,
        "retry-timed-out": 202,
    }
    login_replies = {
        "login-html": (200, "text/html", None),
        "retry-login": (200, "text/html", "600"),
        "retry-plain-login": (200, "text/plain", "600"),
        "forbidden-plain-login": (403, "text/plain", "600"),
    }

    async def observe_body_read(response):
        reading_body.set()
        return await read_json(response)

    monkeypatch.setattr(request_surface, "_timed_response_json", observe_body_read)

    async def observe_login_probe(response):
        if body in interrupted_html:
            reading_body.set()
        return await probe_login(response)

    monkeypatch.setattr(request_surface, "_probe_html_login", observe_login_probe)

    async def reply(request):
        received.append(await request.json())
        received_request.set()
        if body in interrupted_html:
            response = web.StreamResponse(
                status=interrupted_html[body],
                headers={
                    "Content-Type": (
                        "application/json"
                        if body == "retry-json-cancelled"
                        else "text/html"
                    ),
                    "Retry-After": "600",
                },
            )
            await response.prepare(request)
            await release.wait()
            return response
        if body in {
            "stalled",
            "vendor-stalled",
            "missing-headers",
            "cancelled",
            "cancelled-before-headers",
        }:
            media_type = (
                "application/vnd.enphase+json"
                if body == "vendor-stalled"
                else "application/json"
            )
            response = web.StreamResponse(headers={"Content-Type": media_type})
            if body not in {"missing-headers", "cancelled-before-headers"}:
                await response.prepare(request)
            await release.wait()
            return response
        if body in {"html", "empty-html"}:
            return web.Response(
                text=(
                    "<html>Temporarily unavailable</html>" if body == "html" else " \n"
                ),
                content_type="text/html",
            )
        if body in login_replies:
            status, media_type, retry_delay = login_replies[body]
            return web.Response(
                status=status,
                text='<html><form action="/login/login"><input type="password"></form>',
                content_type=media_type,
                headers={"Retry-After": retry_delay} if retry_delay else None,
            )
        if body == "branded-html":
            return web.Response(
                text="<html><script>window.OptanonWrapper=function(){}</script>Temporarily unavailable</html>",
                content_type="text/html",
            )
        if body == "retry-json":
            await release_headers.wait()
            return web.json_response({}, status=202, headers={"Retry-After": "600"})
        if body == "retry-json-markup":
            return web.json_response(
                {"message": "<html><form action='/login/login'></form></html>"},
                status=202,
                headers={"Retry-After": "600"},
            )
        if body == "retry-no-content":
            return web.Response(
                status=204,
                headers={"Content-Type": "text/html", "Retry-After": "600"},
            )
        if body == "inactive-login-markup":
            return web.Response(
                text=(
                    '<html><!-- <form action="/login/login"></form> -->'
                    '<template><input type="password"></template>'
                    '<div hidden><span></span><input type="password"></div>'
                    '<div inert><input type="password"></div>'
                    '<iframe><input type="password"></iframe>'
                    '<input data-type="password"></html>'
                ),
                content_type="text/html",
            )
        if body == "malformed-location":
            return web.Response(
                status=302, headers={"Location": "https://[", "Retry-After": "600"}
            )
        if body == "untrusted-login-location":
            return web.Response(
                status=302, headers={"Location": "https://other.example/login"}
            )
        if body == "non-redirect-status":
            return web.Response(status=304, headers={"Location": "/login"})
        if body == "plain":
            return web.Response(status=202, text="Accepted")
        return web.Response(
            text="{" if body == "malformed" else "true", content_type="application/json"
        )

    app = web.Application()
    app.router.add_put(
        "/service/activation_backend/api/gateway/v4/systems/123/envoys", reply
    )
    async with (
        TestServer(app) as server,
        aiohttp.ClientSession(
            cookie_jar=aiohttp.DummyCookieJar(),
            trace_configs=[api_common.guarded_write_trace()],
        ) as session,
    ):
        monkeypatch.setattr(
            activation_surface, "BASE_URL", str(server.make_url("/")).rstrip("/")
        )
        http_client = api.EnphaseEVClient(
            session, "123", "saved", None, cookie_header_session=session
        )
        if body in {"timed-out-rejection", "retry-timed-out"}:
            # Start the short deadline after the headers arrive. A busy test
            # host can otherwise time out before reaching the stalled body.
            probe_name = (
                "is_forbidden_login_page"
                if body == "timed-out-rejection"
                else "is_retry_response_login_page"
            )
            login_check = getattr(activation_surface, probe_name)

            async def check_with_body_deadline(response):
                async with request_surface._request_deadline(0.1):
                    return await login_check(response)

            monkeypatch.setattr(
                activation_surface, probe_name, check_with_body_deadline
            )
        else:
            http_client._timeout = 0.5
        devices = _FakeGridProfileClient()
        read_status = AsyncMock(wraps=devices.async_get_activation_device_list)
        devices.async_get_activation_device_list = read_status
        read_record = AsyncMock(wraps=devices.async_get_activation_record)
        devices.async_get_activation_record = read_record
        coordinator = grid_profile_coordinator_factory(serials=[], client=devices)
        _set_grid_profile_gateway_inventory(coordinator, "122532006376")
        runtime = GridProfileRuntime(coordinator)
        coordinator.grid_profile_runtime = runtime
        sensor = EnphaseDeviceUpdateStatusSensor(coordinator, "envoy")
        await runtime.async_refresh(force=True)
        read_status.reset_mock()
        read_record.reset_mock()
        devices.async_apply_grid_profile = http_client.async_apply_grid_profile
        dispatch_waiting = asyncio.Event()
        status_lock = runtime._device_status_lock

        @asynccontextmanager
        async def observe_status_lock():
            dispatch_waiting.set()
            async with status_lock():
                yield

        try:
            delayed_acceptance = {"retry-json", "retry-json-markup", "retry-no-content"}
            if body in interrupted_html or body in delayed_acceptance:
                apply = asyncio.create_task(
                    runtime.async_apply_grid_profile("agf:export", region_code="VIC")
                )
                queued_refresh = None
                if body == "retry-json":
                    await asyncio.wait_for(received_request.wait(), timeout=2)
                    await runtime.async_refresh(force=True, load_profiles=False)
                    read_record.assert_not_awaited()
                    monkeypatch.setattr(
                        runtime, "_device_status_lock", observe_status_lock
                    )
                    queued_refresh = asyncio.create_task(
                        runtime.async_refresh_device_status(force=True)
                    )
                    await asyncio.wait_for(dispatch_waiting.wait(), timeout=2)
                    release_headers.set()
                if body in interrupted_html:
                    await asyncio.wait_for(reading_body.wait(), timeout=2)
                if body in {
                    "cancelled-rejection",
                    "retry-cancelled",
                    "retry-json-cancelled",
                }:
                    apply.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await apply
                elif body in delayed_acceptance:
                    result = await apply
                    assert result["success"] is True
                    assert result["cloud_apply_status"] == "accepted"
                else:
                    with pytest.raises(ServiceValidationError) as rejected:
                        await apply
                    assert rejected.value.translation_key == (
                        "grid_profile_apply_failed"
                        if body == "timed-out-rejection"
                        else "control_change_pending"
                    )
                assert runtime.pending_profile_id == (
                    None if interrupted_html.get(body) == 403 else "agf:export"
                )
                assert runtime.write_retry_active
                if queued_refresh is not None:
                    await queued_refresh
                await runtime.async_refresh_device_status(force=True)
                await runtime.async_refresh(force=True, load_profiles=False)
                read_status.assert_not_awaited()
                read_record.assert_not_awaited()
                assert len(received) == 1
                return
            if body in login_replies:
                with pytest.raises(ServiceValidationError) as expired:
                    await runtime.async_apply_grid_profile(
                        "agf:export", region_code="VIC"
                    )
                assert expired.value.translation_key == "grid_profile_session_expired"
                assert runtime.pending_profile_id is None
                assert runtime.write_retry_active is (
                    login_replies[body][2] is not None
                )
                assert len(received) == 1
                return
            if body in {
                "html",
                "empty-html",
                "branded-html",
                "inactive-login-markup",
                "malformed-location",
                "untrusted-login-location",
                "non-redirect-status",
            }:
                with pytest.raises(ServiceValidationError) as error:
                    await runtime.async_apply_grid_profile(
                        "agf:export", region_code="VIC"
                    )
                assert error.value.translation_key == "control_change_pending"
                assert runtime.pending_profile_id == "agf:export"
                assert sensor.native_value == "pending"
                if body == "malformed-location":
                    assert retry_after_delay(error.value) == 600
            else:
                apply = asyncio.create_task(
                    runtime.async_apply_grid_profile("agf:export", region_code="VIC")
                )
                if body == "cancelled":
                    await asyncio.wait_for(reading_body.wait(), timeout=2)
                    apply.cancel()
                if body == "cancelled-before-headers":
                    await asyncio.wait_for(received_request.wait(), timeout=2)
                    apply.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await apply
                elif body == "missing-headers":
                    with pytest.raises(ServiceValidationError) as uncertain:
                        await apply
                    assert uncertain.value.translation_key == "control_change_pending"
                else:
                    result = await apply
                    assert result["cloud_apply_status"] == "accepted"
            assert runtime.pending_profile_id == "agf:export"
            assert sensor.native_value == "pending"
            with pytest.raises(ServiceValidationError) as error:
                await runtime.async_apply_grid_profile("agf:export", region_code="VIC")
            assert error.value.translation_key == "control_change_pending"
            devices.activation_devices_payload = {
                "devices": [
                    {
                        "serial_num": "122532006376",
                        "selected_profile_id": "agf:export",
                        "requested_profile_id": None,
                    }
                ]
            }
            if body == "malformed-location":
                await runtime.async_refresh_device_status(force=True)
                read_status.assert_not_awaited()
                monkeypatch.setattr(
                    grid_profile_runtime,
                    "time",
                    SimpleNamespace(monotonic=lambda: time.monotonic() + 601),
                )
            await runtime.async_refresh_device_status(force=True)
            assert runtime.pending_profile_id is None
            assert sensor.native_value == "idle"
            assert (
                sensor.extra_state_attributes["updates"]["grid_profile"]["status"]
                == "confirmed"
            )
        finally:
            release.set()
            release_headers.set()
            runtime.cancel_pending_refresh()
    assert len(received) == 1


async def test_grid_put_stays_pending_when_http_response_cannot_be_parsed(
    monkeypatch, loopback_sockets, grid_profile_coordinator_factory
):
    from homeassistant.exceptions import ServiceValidationError

    from custom_components.enphase_ev.api_client import activation_surface
    from custom_components.enphase_ev.grid_profile_runtime import GridProfileRuntime

    from .test_control_updates import _set_grid_profile_gateway_inventory
    from .test_grid_profile_runtime import _FakeGridProfileClient

    received = []

    async def malformed_reply(reader, writer):
        try:
            headers = await reader.readuntil(b"\r\n\r\n")
            length = next(
                int(line.split(b":", 1)[1])
                for line in headers.split(b"\r\n")
                if line.lower().startswith(b"content-length:")
            )
            received.append(json.loads(await reader.readexactly(length)))
            writer.write(b"not an HTTP status line\r\n\r\n")
            await writer.drain()
        finally:
            writer.close()

    server = await asyncio.start_server(malformed_reply, "127.0.0.1", 0)
    async with (
        server,
        aiohttp.ClientSession(
            cookie_jar=aiohttp.DummyCookieJar(),
            trace_configs=[api_common.guarded_write_trace()],
        ) as session,
    ):
        port = server.sockets[0].getsockname()[1]
        monkeypatch.setattr(activation_surface, "BASE_URL", f"http://127.0.0.1:{port}")
        transport = api.EnphaseEVClient(session, "123", "fixture", None)
        client = _FakeGridProfileClient()
        coord = grid_profile_coordinator_factory(serials=[], client=client)
        _set_grid_profile_gateway_inventory(coord, "122532006376")
        runtime = GridProfileRuntime(coord)
        await runtime.async_refresh(force=True)
        client.async_apply_grid_profile = transport.async_apply_grid_profile

        async with asyncio.timeout(5):
            with pytest.raises(ServiceValidationError) as uncertain:
                await runtime.async_apply_grid_profile("agf:export", region_code="VIC")
            assert uncertain.value.translation_key == "control_change_pending"
            assert runtime.pending_profile_id == "agf:export"
            with pytest.raises(ServiceValidationError) as blocked:
                await runtime.async_apply_grid_profile("agf:common", region_code="VIC")
            assert blocked.value.translation_key == "control_change_pending"

    assert [item[0]["grid_profile_id"] for item in received] == ["agf:export"]


@pytest.mark.parametrize("status", [429, 503])
async def test_activation_device_status_surfaces_error_before_body(
    status, monkeypatch, loopback_sockets
):
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from custom_components.enphase_ev.api_client import activation_surface

    release = asyncio.Event()

    async def reply(request):
        response = web.StreamResponse(status=status, headers={"Retry-After": "600"})
        await response.prepare(request)
        await release.wait()
        return response

    app = web.Application()
    app.router.add_get(
        "/service/activation_backend/api/gateway/v4/systems/123/devices/list", reply
    )
    async with (
        TestServer(app) as server,
        aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as session,
    ):
        monkeypatch.setattr(
            activation_surface, "BASE_URL", str(server.make_url("/")).rstrip("/")
        )
        client = api.EnphaseEVClient(
            session, "123", "saved", None, cookie_header_session=session
        )
        try:
            with pytest.raises(aiohttp.ClientResponseError) as error:
                await asyncio.wait_for(
                    client.async_get_activation_device_list(), timeout=2
                )
            assert error.value.status == status
            assert retry_after_delay(error.value) == 600
        finally:
            release.set()


@pytest.mark.parametrize("stage", ["start", "meter_values"])
async def test_optional_charger_stream_honors_retry_after_before_error_body(
    stage, monkeypatch, loopback_sockets
):
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from custom_components.enphase_ev.api_client import dashboard_surface, evse_surface

    from .random_ids import RANDOM_SERIAL, RANDOM_SITE_ID

    activation_path = (
        f"/service/evse_controller/{RANDOM_SITE_ID}/ev_chargers/start_live_stream"
    )
    meter_path = (
        f"/service/evse_controller/{RANDOM_SITE_ID}/ev_charger/{RANDOM_SERIAL}"
        "/trigger_message"
    )
    throttled_path = activation_path if stage == "start" else meter_path
    release_body = asyncio.Event()
    calls = []

    async def reply(request):
        calls.append(request.path)
        if request.path != throttled_path:
            return web.json_response(
                {
                    "data": {
                        "liveStreamTopicList": [
                            f"v1/evse/prod/live-stream/{RANDOM_SERIAL}"
                        ],
                        "liveStreamDuration": 900,
                    }
                }
            )
        response = web.StreamResponse(status=429, headers={"Retry-After": "600"})
        await response.prepare(request)
        await release_body.wait()
        return response

    app = web.Application()
    app.router.add_get(activation_path, reply)
    app.router.add_post(meter_path, reply)
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        monkeypatch.setattr(
            evse_surface, "BASE_URL", str(server.make_url("/")).rstrip("/")
        )
        client = api.EnphaseEVClient(
            session, RANDOM_SITE_ID, "saved", None, cookie_header_session=session
        )

        async def subscribe():
            return await dashboard_surface._live_charger_subscription(
                client, (RANDOM_SERIAL,), frozenset({RANDOM_SERIAL}), Mock()
            )

        try:
            async with asyncio.timeout(2):
                subscription = await subscribe()
                if stage == "start":
                    assert subscription is None
                    assert calls == [activation_path]
                else:
                    assert subscription is not None
                    await subscription.request_readings({RANDOM_SERIAL})
                    assert calls == [activation_path, meter_path]
                assert await subscribe() is None
                assert calls.count(throttled_path) == 1
        finally:
            release_body.set()


@pytest.mark.parametrize(
    ("allow_reauth", "header"), [(True, "600"), (False, "invalid")]
)
async def test_evse_trigger_preserves_error_body_without_optional_retry_delay(
    allow_reauth, header
):
    from .random_ids import RANDOM_SERIAL, RANDOM_SITE_ID

    response = FakeResponse(
        status=429,
        headers={"Retry-After": header},
        text_body='{"error":{"status":"MESSAGE_NOT_SUPPORTED"}}',
    )
    client = api.EnphaseEVClient(FakeSession([response]), RANDOM_SITE_ID, "saved", None)

    with pytest.raises(aiohttp.ClientResponseError) as error:
        await client.trigger_message(
            RANDOM_SERIAL, "MeterValues", allow_reauth=allow_reauth
        )

    assert error.value.enphase_error_status == "MESSAGE_NOT_SUPPORTED"


@pytest.mark.asyncio
async def test_activation_bootstrap_clears_stale_labels_before_fresh_request() -> None:
    client = api.EnphaseEVClient(FakeSession([]), "123", "stored-eauth", "session=test")
    client._activation_token = "active.header.signature"
    client._activation_settings_grid_profiles = [("gateway", "Old profile")]

    async def failed_settings_read(*_args, **_kwargs):
        assert client.activation_settings_grid_profiles() == []
        raise aiohttp.ClientConnectionError("Settings unavailable")

    settings_request = AsyncMock(side_effect=failed_settings_read)
    client._text = settings_request

    assert await client.async_prepare_activation_auth()
    assert client.activation_settings_grid_profiles() == [("gateway", "Old profile")]
    settings_request.assert_not_awaited()

    assert not await client.async_prepare_activation_auth(force=True)
    assert client.activation_settings_grid_profiles() == []
    settings_request.assert_awaited_once()


@pytest.mark.asyncio
async def test_enlighten_request_timeout_includes_limiter_queue(monkeypatch) -> None:
    limiter = asyncio.Semaphore(0)
    monkeypatch.setattr(api_common, "_enlighten_read_semaphore", limiter)
    session = FakeSession([FakeResponse(json_body={"ok": True})])

    with pytest.raises(TimeoutError):
        await api._request_json(
            session, "GET", f"{api.BASE_URL}/service/test", timeout=0.01
        )

    assert session.calls == []


@pytest.mark.parametrize("endpoint", ["lifetime", "status"])
@pytest.mark.parametrize("retired", [False, True])
@pytest.mark.parametrize("replay", ["redirect", "disconnect", "response"])
async def test_guarded_http_replay_checks_entry_lifecycle(
    coordinator_factory, monkeypatch, loopback_sockets, endpoint, replay, retired
):
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from custom_components.enphase_ev.api_client import dashboard_surface, evse_surface

    coord = coordinator_factory()
    entered, release = asyncio.Event(), asyncio.Event()
    dispatched = []
    middleware_calls = []

    async def observe_default(request, handler):
        middleware_calls.append("default")
        response = await handler(request)
        if replay == "response":
            entered.set()
            await release.wait()
        return response

    async def observe_override(request, handler):
        middleware_calls.append("override")
        return await handler(request)

    async def respond(request):
        dispatched.append(request.path)
        if len(dispatched) == 1 and replay != "response":
            entered.set()
            await release.wait()
            if replay == "redirect":
                response = web.Response(status=302, headers={"Location": "/redirected"})
                response.set_cookie("refresh_fixture", "cookie")
                return response
            request.transport.close()
        response = web.json_response(
            {
                "evChargerData": [],
                "consumption": [3000],
                "evse": [100],
                "heatpump": [100],
                "water_heater": [100],
            }
        )
        if replay == "response":
            response.set_cookie("refresh_fixture", "cookie")
        return response

    app = web.Application()
    app.router.add_get("/{path:.*}", respond)
    async with (
        TestServer(app) as server,
        aiohttp.ClientSession(
            cookie_jar=aiohttp.CookieJar(unsafe=True),
            middlewares=(observe_default,),
        ) as session,
    ):
        surface = dashboard_surface if endpoint == "lifetime" else evse_surface
        monkeypatch.setattr(surface, "BASE_URL", str(server.make_url("/")).rstrip("/"))
        monkeypatch.setattr(coord.client, "_s", session)
        expected_middleware = "default"
        if replay == "disconnect":
            expected_middleware = "override"
            original_json = coord.client._json

            async def request_json(method, url, **kwargs):
                return await original_json(
                    method, url, middlewares=(observe_override,), **kwargs
                )

            monkeypatch.setattr(coord.client, "_json", request_json)

        read = (
            coord.energy._async_refresh_site_energy()
            if endpoint == "lifetime"
            else coord._async_read_core_status()
        )
        refresh = asyncio.create_task(read)
        try:
            await asyncio.wait_for(entered.wait(), timeout=1)
            if retired:
                coord.mark_runtime_stopped()
        finally:
            release.set()
            (result,) = await asyncio.gather(refresh, return_exceptions=True)
        if replay != "disconnect":
            cookies = session.cookie_jar.filter_cookies(server.make_url("/"))
            assert ("refresh_fixture" in cookies) is not retired

    assert set(middleware_calls) == {expected_middleware}
    assert len(dispatched) == (1 if retired or replay == "response" else 2)
    if not retired:
        if replay != "response":
            assert dispatched[1] == (
                "/redirected" if replay == "redirect" else dispatched[0]
            )
        if endpoint == "lifetime":
            assert coord.energy.site_energy["consumption"].value_kwh == 3
        else:
            assert result["evChargerData"] == []
    elif endpoint == "status":
        assert isinstance(result, asyncio.CancelledError)


@pytest.mark.parametrize("family", ["storm_guard", "battery_status"])
async def test_repair_read_preserves_dispatched_retry_after_during_global_backoff(
    coordinator_factory, monkeypatch, loopback_sockets, family
):
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from custom_components.enphase_ev.api_client import (
        battery_surface,
        dashboard_surface,
    )

    coord = coordinator_factory()
    entered, release = asyncio.Event(), asyncio.Event()
    requests = []

    async def respond(request):
        requests.append(request.path)
        entered.set()
        await release.wait()
        return web.Response(status=429, headers={"Retry-After": "1800"})

    app = web.Application()
    if family == "storm_guard":
        surface = battery_surface
        path = f"/service/batteryConfig/api/v1/profile/{coord.site_id}"
        refresh = coord.battery_runtime.async_refresh_storm_guard_profile
    else:
        surface = dashboard_surface
        path = f"/pv/settings/{coord.site_id}/battery_status.json"
        refresh = coord.battery_runtime.async_refresh_battery_status
    app.router.add_get(path, respond)
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        monkeypatch.setattr(surface, "BASE_URL", str(server.make_url("/")).rstrip("/"))
        monkeypatch.setattr(coord.client, "_s", session)
        check = asyncio.create_task(refresh(repair=True))
        try:
            await asyncio.wait_for(entered.wait(), timeout=1)
            coord._backoff_until = time.monotonic() + 60
        finally:
            release.set()
            assert not await check

        health = coord._endpoint_family_state(family)
        assert health.last_status == 429
        assert health.next_retry_mono is not None
        assert health.next_retry_mono - time.monotonic() > 1700
        coord._backoff_until = time.monotonic() - 1
        assert not await refresh(repair=True)
        assert requests == [path]


@pytest.mark.parametrize("family", ["storm_guard", "battery_status"])
@pytest.mark.parametrize("login_wall", [False, True])
async def test_repair_auth_failure_leaves_reauthentication_to_normal_reads(
    coordinator_factory, monkeypatch, loopback_sockets, family, login_wall
):
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from custom_components.enphase_ev.api_client import (
        battery_surface,
        dashboard_surface,
    )

    coord = coordinator_factory()
    entered, release = asyncio.Event(), asyncio.Event()
    requests = []

    async def respond(request):
        requests.append(request.method)
        if len(requests) == 1:
            entered.set()
            await release.wait()
        if len(requests) <= 2:
            if login_wall:
                return web.Response(
                    text='<html><form action="/login/login"></form></html>',
                    content_type="text/html",
                )
            return web.Response(status=401)
        return web.json_response(payload)

    if family == "storm_guard":
        surface = battery_surface
        path = f"/service/batteryConfig/api/v1/profile/{coord.site_id}"
        refresh = coord.battery_runtime.async_refresh_storm_guard_profile
        payload = {"data": {"profile": "self-consumption", "systemTask": False}}
    else:
        surface = dashboard_surface
        path = f"/pv/settings/{coord.site_id}/battery_status.json"
        refresh = coord.battery_runtime.async_refresh_battery_status
        payload = {"storages": []}

    reauth = AsyncMock(return_value=True)
    coord.client.set_reauth_callback(reauth)
    app = web.Application()
    app.router.add_get(path, respond)

    async def repair_then_poll():
        assert not await refresh(repair=True)
        reauth.assert_not_awaited()
        assert requests == ["GET"]
        coord._backoff_until = time.monotonic() - 1
        assert await refresh(force=True)
        reauth.assert_awaited_once()
        assert requests == ["GET", "GET", "GET"]

    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        monkeypatch.setattr(surface, "BASE_URL", str(server.make_url("/")).rstrip("/"))
        monkeypatch.setattr(coord.client, "_s", session)
        check = asyncio.create_task(repair_then_poll())
        try:
            await asyncio.wait_for(entered.wait(), timeout=1)
            coord._backoff_until = time.monotonic() + 60
        finally:
            release.set()
            await check


async def test_rejected_repair_profile_cannot_replace_battery_config_write_context(
    coordinator_factory, monkeypatch, loopback_sockets
):
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from custom_components.enphase_ev.api_client import battery_surface

    coord = coordinator_factory()
    client = coord.client
    profile = {
        "profile": "backup_only",
        "batteryBackupPercentage": 100,
        "systemTask": True,
        "supportsMqtt": True,
    }
    responses = iter([profile, {"systemTask": False, "supportsMqtt": False}])
    queries = []

    async def respond(request):
        queries.append(dict(request.query))
        return web.json_response({"data": next(responses)})

    app = web.Application()
    app.router.add_get(
        f"/service/batteryConfig/api/v1/profile/{coord.site_id}", respond
    )
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        monkeypatch.setattr(
            battery_surface, "BASE_URL", str(server.make_url("/")).rstrip("/")
        )
        monkeypatch.setattr(client, "_s", session)
        runtime = coord.battery_runtime

        assert await runtime.async_refresh_storm_guard_profile()
        expected_base = profile.copy()
        del expected_base["supportsMqtt"]
        assert client._battery_config_write_bases["profile"] == expected_base
        assert client._battery_config_supports_mqtt is True
        assert coord.battery_system_task is True

        assert not await runtime.async_refresh_storm_guard_profile(repair=True)
        assert client._battery_config_write_bases["profile"] == expected_base
        assert client._battery_config_supports_mqtt is True
        assert coord.battery_system_task is True
        assert len(queries) == 2
        assert queries[0] == queries[1]
        assert queries[0]["source"] == "enho"


@pytest.mark.parametrize("outcome", ["idle", "stuck", "status_failed", "superseded"])
async def test_repair_commits_profile_write_context_only_after_confirmation(
    coordinator_factory, monkeypatch, loopback_sockets, outcome
):
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from custom_components.enphase_ev.api_client import (
        battery_surface,
        dashboard_surface,
    )

    coord = coordinator_factory()
    client = coord.client
    runtime = coord.battery_runtime
    stuck_profile = {
        "profile": "backup_only",
        "siteProfileStatus": "PROFILE_SWITCH_PENDING",
        "requestedConfig": {},
        "requestedConfigMqtt": {},
        "systemTask": True,
        "supportsMqtt": True,
        "acceptedStormGuardDisclaimer": False,
    }
    repair_profile = (
        stuck_profile | {"acceptedStormGuardDisclaimer": True, "supportsMqtt": False}
        if outcome == "stuck"
        else {
            "profile": "self-consumption",
            "siteProfileStatus": "READY",
            "systemTask": False,
            "supportsMqtt": False,
            "acceptedStormGuardDisclaimer": True,
        }
    )
    responses = iter([stuck_profile, repair_profile])
    requests = []

    async def respond_profile(request):
        requests.append(request.method)
        return web.json_response({"data": next(responses)})

    async def respond_status(request):
        requests.append(request.method)
        assert client._battery_config_write_bases["profile"]["systemTask"] is True
        assert client._battery_config_supports_mqtt is True
        assert coord.battery_system_task is True
        if outcome == "status_failed":
            return web.Response(status=500)
        return web.json_response(
            {
                "storages": [
                    {
                        "id": "battery-a",
                        "battery_mode": "Self-Consumption",
                        "last_report": dt_util.utcnow().timestamp(),
                    }
                ]
            }
        )

    if outcome == "superseded":
        read_status = runtime.async_refresh_battery_status

        async def status_after_new_intent(**kwargs):
            runtime.set_battery_pending(
                profile="self-consumption", reserve=20, sub_type=None
            )
            runtime.clear_battery_pending()
            return await read_status(**kwargs)

        monkeypatch.setattr(
            runtime, "async_refresh_battery_status", status_after_new_intent
        )

    app = web.Application()
    app.router.add_get(
        f"/service/batteryConfig/api/v1/profile/{coord.site_id}", respond_profile
    )
    app.router.add_get(
        f"/pv/settings/{coord.site_id}/battery_status.json", respond_status
    )
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        base_url = str(server.make_url("/")).rstrip("/")
        monkeypatch.setattr(battery_surface, "BASE_URL", base_url)
        monkeypatch.setattr(dashboard_surface, "BASE_URL", base_url)
        monkeypatch.setattr(client, "_s", session)

        assert await runtime.async_refresh_storm_guard_profile()
        assert await runtime.storm_guard_stuck_profile.async_check() is (
            outcome in {"idle", "stuck"}
        )

        recovered = outcome == "idle"
        assert coord.battery_system_task is not recovered
        assert client._battery_config_supports_mqtt is not recovered
        merged = client._battery_config_merged_write_payload(
            "profile", {"profile": "cost_savings"}
        )
        assert merged["systemTask"] is not recovered
        assert merged["acceptedStormGuardDisclaimer"] is recovered
        assert runtime._repair_profile_stage is None
        assert requests == ["GET", "GET", "GET"]


@pytest.mark.parametrize("method", ["GET", "PUT"])
async def test_activation_requests_recheck_admission_after_connector_queue(
    method, monkeypatch, loopback_sockets
):
    from aiohttp import web
    from aiohttp.test_utils import TestServer
    from homeassistant.exceptions import ServiceValidationError

    from custom_components.enphase_ev.api_client import activation_surface

    release = asyncio.Event()
    connected = asyncio.Event()
    queued = asyncio.Event()
    received = []
    active = True

    async def held_connection(_request):
        connected.set()
        await release.wait()
        return web.Response()

    async def reply(request):
        received.append(request.method)
        return web.json_response({})

    async def mark_queued(*_args):
        queued.set()

    def authorize_write():
        if not active:
            raise ServiceValidationError("Runtime retired")

    async def read(client):
        with api_common.runtime_read_scope(lambda: active):
            return await client.async_get_activation_device_list()

    app = web.Application()
    app.router.add_get("/hold", held_connection)
    app.router.add_route("*", "/{path:.*}", reply)
    observe_queue = aiohttp.TraceConfig()
    observe_queue.on_connection_queued_start.append(mark_queued)
    async with (
        TestServer(app) as server,
        aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(limit=1),
            cookie_jar=aiohttp.DummyCookieJar(),
            trace_configs=[
                observe_queue,
                api_common.guarded_read_trace(),
                api_common.guarded_write_trace(),
            ],
        ) as session,
    ):
        monkeypatch.setattr(
            activation_surface, "BASE_URL", str(server.make_url("/")).rstrip("/")
        )
        client = api.EnphaseEVClient(
            session, "123", "saved", None, cookie_header_session=session
        )
        blocker = asyncio.ensure_future(session.get(server.make_url("/hold")))
        await asyncio.wait_for(connected.wait(), timeout=2)
        if method == "GET":
            request = asyncio.create_task(read(client))
            expected_error = asyncio.CancelledError
        else:
            request = asyncio.create_task(
                client.async_apply_grid_profile(
                    gateway_serial="gateway",
                    part_num=None,
                    ensemble_envoy=True,
                    profile_id="agf:example",
                    before_write=authorize_write,
                )
            )
            expected_error = ServiceValidationError
        try:
            await asyncio.wait_for(queued.wait(), timeout=2)
            active = False
            release.set()
            with pytest.raises(expected_error):
                await asyncio.wait_for(request, timeout=2)
        finally:
            release.set()
            (await blocker).release()
            await asyncio.gather(request, return_exceptions=True)
    assert received == []


@pytest.mark.parametrize(
    "superseded",
    ["active", "retired", "invalidated", "credentials", "closed", "retired_status"],
)
async def test_guarded_read_checks_validity_after_connector_queue(
    coordinator_factory, monkeypatch, loopback_sockets, superseded
):
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from custom_components.enphase_ev.api_client import dashboard_surface, evse_surface
    from custom_components.enphase_ev.api_client.common import guarded_read_trace

    coord = coordinator_factory()
    blocked, queued, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    dispatched = []

    async def hold_connection(_request):
        blocked.set()
        await release.wait()
        return web.Response()

    async def respond(request):
        dispatched.append((request.path, request.cookies.get("shared_fixture")))
        return web.json_response(
            {
                "consumption": [3000],
                "evse": [100],
                "heatpump": [100],
                "water_heater": [100],
            }
        )

    async def mark_queued(*_args):
        queued.set()

    app = web.Application()
    app.router.add_get("/hold", hold_connection)
    app.router.add_get("/{path:.*}", respond)
    observe_queue = aiohttp.TraceConfig()
    observe_queue.on_connection_queued_start.append(mark_queued)
    async with (
        TestServer(app) as server,
        aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(limit=1),
            cookie_jar=aiohttp.CookieJar(unsafe=True),
            trace_configs=[observe_queue],
        ) as session,
        aiohttp.ClientSession(
            connector=session.connector,
            connector_owner=False,
            cookie_jar=session.cookie_jar,
            trace_configs=[observe_queue, guarded_read_trace()],
        ) as guarded,
    ):
        surface = evse_surface if superseded == "retired_status" else dashboard_surface
        monkeypatch.setattr(surface, "BASE_URL", str(server.make_url("/")).rstrip("/"))
        monkeypatch.setattr(coord.client, "_s", session)
        monkeypatch.setattr(coord.client, "_guarded_read_session", guarded)
        session.cookie_jar.update_cookies(
            {"shared_fixture": "original"}, response_url=server.make_url("/")
        )
        if superseded == "credentials":
            monkeypatch.setattr(
                coord.client,
                "lifetime_energy",
                AsyncMock(return_value={"consumption": [3000]}),
            )

        async def use_connection():
            async with session.get(server.make_url("/hold")):
                pass

        blocker = asyncio.create_task(use_connection())
        await asyncio.wait_for(blocked.wait(), timeout=1)
        read = (
            coord._async_read_core_status()
            if superseded == "retired_status"
            else coord.energy._async_refresh_site_energy()
        )
        refresh = asyncio.create_task(read)
        try:
            await asyncio.wait_for(queued.wait(), timeout=1)
            if superseded in {"retired", "closed", "retired_status"}:
                coord.mark_runtime_stopped()
                if superseded == "closed":
                    await asyncio.wait_for(coord.async_close(), timeout=1)
                    assert guarded.closed
                    assert not session.closed
            elif superseded == "invalidated":
                coord.energy._invalidate_site_energy_cache()
            elif superseded == "credentials":
                coord.client.update_credentials(cookie="session=replacement")
        finally:
            release.set()
            _, result = await asyncio.gather(blocker, refresh, return_exceptions=True)
        if superseded in {"closed", "retired_status"}:
            assert isinstance(result, asyncio.CancelledError)
        else:
            assert result is None
        await asyncio.wait_for(use_connection(), timeout=1)

    if superseded == "active":
        [(path, cookie)] = dispatched
        assert path.endswith("/lifetime_energy")
        assert cookie == "original"
        assert coord.energy.site_energy["consumption"].value_kwh == 3
    else:
        assert not dispatched
        if superseded == "credentials":
            assert coord.energy.site_energy["consumption"].value_kwh == 3


@pytest.mark.parametrize("already_cancelling", [False, True])
async def test_cancelled_close_still_drains_and_detaches_entry_sessions(
    coordinator_factory, monkeypatch, already_cancelling
):
    from custom_components.enphase_ev.api import guarded_read_scope

    coord = coordinator_factory()
    entered, draining, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    close_started = asyncio.Event()
    cookie_session, lifetime_session = (
        SimpleNamespace(closed=False, detach=Mock()),
        SimpleNamespace(closed=False, detach=Mock()),
    )
    monkeypatch.setattr(coord.client, "_cookie_header_session", cookie_session)
    monkeypatch.setattr(coord.client, "_guarded_read_session", lifetime_session)
    close_sessions = coord.client._async_close_sessions

    async def observe_close():
        close_started.set()
        await close_sessions()

    monkeypatch.setattr(coord.client, "_async_close_sessions", observe_close)

    async def hold_request():
        with guarded_read_scope(lambda: coord.runtime_active):
            async with coord.client._request_session() as session:
                assert session is lifetime_session
                entered.set()
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    draining.set()
                    await release.wait()
                    raise

    request = asyncio.create_task(hold_request())
    await asyncio.wait_for(entered.wait(), timeout=1)
    closes = []
    try:
        if already_cancelling:
            request.cancel()
            await asyncio.wait_for(draining.wait(), timeout=1)
        close = asyncio.create_task(coord.async_close())
        closes.append(close)
        await asyncio.wait_for(close_started.wait(), timeout=1)
        await asyncio.wait_for(draining.wait(), timeout=1)
        assert request.cancelling() == 1
        close.cancel()
        with pytest.raises(asyncio.CancelledError):
            await close

        retry = asyncio.create_task(coord.async_close())
        closes.append(retry)
        await asyncio.sleep(0)
        assert not retry.done()
        cookie_session.detach.assert_not_called()
        lifetime_session.detach.assert_not_called()
    finally:
        release.set()
        results = await asyncio.gather(request, *closes, return_exceptions=True)

    assert isinstance(results[0], asyncio.CancelledError)
    assert results[-1] is None
    cookie_session.detach.assert_called_once_with()
    lifetime_session.detach.assert_called_once_with()


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_optional_enlighten_reads_reserve_capacity_for_core(
    monkeypatch, method
) -> None:
    monkeypatch.setattr(api_common, "_enlighten_read_semaphore", asyncio.Semaphore(3))
    monkeypatch.setattr(
        api_common, "_enlighten_optional_read_semaphore", asyncio.Semaphore(2)
    )
    release = asyncio.Event()
    first_optional_entered = asyncio.Event()
    second_optional_entered = asyncio.Event()
    third_optional_entered = asyncio.Event()
    core_entered = asyncio.Event()

    async def _optional(entered: asyncio.Event) -> None:
        with api.enlighten_optional_read_scope():
            async with api._enlighten_read_request_guard(  # noqa: SLF001
                method,
                f"{api.BASE_URL}/service/enho_historical_events_ms/SITE/sessions/SN/history",
            ):
                entered.set()
                await release.wait()

    async def _core() -> None:
        async with api._enlighten_read_request_guard(  # noqa: SLF001
            "GET", f"{api.BASE_URL}/service/core"
        ):
            core_entered.set()
            await release.wait()

    first = asyncio.create_task(_optional(first_optional_entered))
    await asyncio.wait_for(first_optional_entered.wait(), timeout=1)
    second = asyncio.create_task(_optional(second_optional_entered))
    await asyncio.wait_for(second_optional_entered.wait(), timeout=1)
    third = asyncio.create_task(_optional(third_optional_entered))
    core = asyncio.create_task(_core())
    await asyncio.wait_for(core_entered.wait(), timeout=1)

    assert third_optional_entered.is_set() is False

    release.set()
    await asyncio.gather(first, second, third, core)
    assert third_optional_entered.is_set() is True


@pytest.mark.asyncio
async def test_session_history_transport_waits_for_global_read_capacity(
    monkeypatch,
) -> None:
    monkeypatch.setattr(api_common, "_enlighten_read_semaphore", asyncio.Semaphore(0))
    session = FakeSession([FakeResponse(json_body={"data": {"result": []}})])
    client = api.EnphaseEVClient(session, "SITE", None, None, timeout=0.01)
    with pytest.raises(TimeoutError):
        await client.session_history("SN", start_date="01-01-2026")
    assert session.calls == []


@pytest.mark.asyncio
async def test_optional_read_reauth_does_not_deadlock_on_held_limiter(
    monkeypatch,
) -> None:
    monkeypatch.setattr(api_common, "_enlighten_read_semaphore", asyncio.Semaphore(2))
    monkeypatch.setattr(
        api_common, "_enlighten_optional_read_semaphore", asyncio.Semaphore(1)
    )
    session = FakeSession(
        [
            FakeResponse(status=401),
            FakeResponse(json_body={"refreshed": True}),
            FakeResponse(json_body={"ok": True}),
        ]
    )
    client = api.EnphaseEVClient(session, "SITE", None, None, timeout=1)

    async def _reauth() -> bool:
        payload = await api._request_json(
            session,
            "GET",
            f"{api.BASE_URL}/login/refresh",
            timeout=0.2,
        )
        return payload == {"refreshed": True}

    client.set_reauth_callback(_reauth)
    with api.enlighten_optional_read_scope():
        payload = await asyncio.wait_for(
            client._json("GET", f"{api.BASE_URL}/service/optional"), timeout=0.5
        )

    assert payload == {"ok": True}
    assert [call[1] for call in session.calls] == [
        f"{api.BASE_URL}/service/optional",
        f"{api.BASE_URL}/login/refresh",
        f"{api.BASE_URL}/service/optional",
    ]


def test_cookie_header_from_map_empty() -> None:
    assert api._cookie_header_from_map(None) == ""
    assert api._cookie_header_from_map({}) == ""


def test_seed_cookie_jar_handles_missing_or_error() -> None:
    class NoJarSession:
        cookie_jar = None

    class DummySession:
        cookie_jar = object()

    class BadJar:
        def update_cookies(self, *args, **kwargs) -> None:
            raise RuntimeError("boom")

    class BadSession:
        cookie_jar = BadJar()

    api._seed_cookie_jar(NoJarSession(), {"a": "b"})
    api._seed_cookie_jar(DummySession(), {})
    api._seed_cookie_jar(BadSession(), {"a": "b"})


def test_extract_login_session_non_dict() -> None:
    assert api._extract_login_session(["session"]) == (None, None)


def test_too_many_active_sessions_detection() -> None:
    assert api._is_too_many_active_sessions_response(
        {"message": "Too many active sessions.."}
    )
    assert api._is_too_many_active_sessions_response(
        [{"error": "Too many current active sessions"}]
    )
    assert api._is_too_many_active_sessions_response(
        '{"error":{"message":"Too many active sessions.."}}'
    )
    assert not api._is_too_many_active_sessions_response("[not-json")
    assert not api._is_too_many_active_sessions_response({"message": "invalid login"})


@pytest.mark.asyncio
async def test_request_json_success_builds_kwargs() -> None:
    session = FakeSession([FakeResponse(json_body={"ok": True})])
    payload = await api._request_json(
        session,
        "GET",
        "https://example.test",
        timeout=5,
        headers={"X-Test": "1"},
        data={"form": "value"},
        json_data={"payload": "value"},
    )
    assert payload == {"ok": True}
    method, url, kwargs = session.calls[0]
    assert method == "GET"
    assert url == "https://example.test"
    assert kwargs["headers"]["X-Test"] == "1"
    assert kwargs["data"] == {"form": "value"}
    assert kwargs["json"] == {"payload": "value"}


@pytest.mark.asyncio
async def test_request_json_raises_on_server_error() -> None:
    session = FakeSession([FakeResponse(status=503)])
    with pytest.raises(api.EnlightenAuthUnavailable):
        await api._request_json(session, "GET", "https://example.test", timeout=5)


@pytest.mark.asyncio
async def test_request_json_raises_too_many_sessions_from_error_body() -> None:
    session = FakeSession(
        [
            FakeResponse(
                status=400,
                headers={"Content-Type": "application/json"},
                text_body='{"message":"Too many active sessions.."}',
            )
        ]
    )

    with pytest.raises(api.EnlightenAuthTooManySessions):
        await api._request_json(session, "POST", api.LOGIN_URL, timeout=5)


@pytest.mark.asyncio
async def test_request_json_error_body_text_unavailable_raises_response_error() -> None:
    session = FakeSession(
        [
            FakeResponse(
                status=400,
                headers={"Content-Type": "application/json"},
                raise_text=True,
            )
        ]
    )

    with pytest.raises(aiohttp.ClientResponseError):
        await api._request_json(session, "POST", api.LOGIN_URL, timeout=5)


@pytest.mark.asyncio
async def test_request_json_raises_too_many_sessions_from_success_payload() -> None:
    session = FakeSession(
        [
            FakeResponse(
                headers={"Content-Type": "application/json"},
                json_body={"message": "Too many active sessions.."},
            )
        ]
    )

    with pytest.raises(api.EnlightenAuthTooManySessions):
        await api._request_json(session, "POST", api.LOGIN_URL, timeout=5)


@pytest.mark.asyncio
async def test_request_json_rejects_non_json_content() -> None:
    session = FakeSession(
        [
            FakeResponse(
                headers={"Content-Type": "text/plain"},
                json_body={"ignored": True},
                text_body="Unexpected content" * 10,
            )
        ]
    )
    with pytest.raises(api.EnlightenAuthUnavailable) as err:
        await api._request_json(session, "GET", "https://example.test", timeout=5)
    assert "text/plain" in str(err.value)


@pytest.mark.asyncio
async def test_request_json_raises_too_many_sessions_from_non_json_body() -> None:
    session = FakeSession(
        [
            FakeResponse(
                headers={"Content-Type": "text/plain"},
                text_body="Too many active sessions..",
            )
        ]
    )

    with pytest.raises(api.EnlightenAuthTooManySessions):
        await api._request_json(session, "POST", api.LOGIN_URL, timeout=5)


@pytest.mark.asyncio
async def test_request_mfa_json_allows_text_json() -> None:
    session = FakeSession(
        [
            FakeResponse(
                headers={"Content-Type": "text/plain"},
                text_body='{"success": true}',
            )
        ]
    )
    payload = await api._request_mfa_json(
        session, "GET", "https://example.test", timeout=5
    )
    assert payload == {"success": True}


@pytest.mark.asyncio
async def test_request_mfa_json_raises_too_many_sessions_from_json_payload() -> None:
    session = FakeSession(
        [
            FakeResponse(
                headers={"Content-Type": "application/json"},
                json_body={"message": "Too many active sessions.."},
            )
        ]
    )

    with pytest.raises(api.EnlightenAuthTooManySessions):
        await api._request_mfa_json(session, "POST", api.MFA_VALIDATE_URL, timeout=5)


@pytest.mark.asyncio
async def test_request_mfa_json_raises_too_many_sessions_from_text_payload() -> None:
    session = FakeSession(
        [
            FakeResponse(
                headers={"Content-Type": "text/plain"},
                text_body='{"message":"Too many active sessions.."}',
            )
        ]
    )

    with pytest.raises(api.EnlightenAuthTooManySessions):
        await api._request_mfa_json(session, "POST", api.MFA_VALIDATE_URL, timeout=5)


@pytest.mark.asyncio
async def test_request_mfa_json_raises_too_many_sessions_from_error_body() -> None:
    session = FakeSession(
        [
            FakeResponse(
                status=400,
                headers={"Content-Type": "application/json"},
                text_body='{"message":"Too many active sessions.."}',
            )
        ]
    )

    with pytest.raises(api.EnlightenAuthTooManySessions):
        await api._request_mfa_json(session, "POST", api.MFA_VALIDATE_URL, timeout=5)


@pytest.mark.asyncio
async def test_request_mfa_json_error_body_text_unavailable_raises_response_error() -> (
    None
):
    session = FakeSession(
        [
            FakeResponse(
                status=400,
                headers={"Content-Type": "application/json"},
                raise_text=True,
            )
        ]
    )

    with pytest.raises(aiohttp.ClientResponseError):
        await api._request_mfa_json(session, "POST", api.MFA_VALIDATE_URL, timeout=5)


@pytest.mark.asyncio
async def test_request_mfa_json_raises_too_many_sessions_from_escaped_text_json() -> (
    None
):
    session = FakeSession(
        [
            FakeResponse(
                headers={"Content-Type": "text/plain"},
                text_body='{"message":"Too many active sess\\u0069ons.."}',
            )
        ]
    )

    with pytest.raises(api.EnlightenAuthTooManySessions):
        await api._request_mfa_json(session, "POST", api.MFA_VALIDATE_URL, timeout=5)


@pytest.mark.asyncio
async def test_request_mfa_json_raises_too_many_sessions_from_json_string() -> None:
    session = FakeSession(
        [
            FakeResponse(
                headers={"Content-Type": "text/plain"},
                text_body='"Too many active sess\\u0069ons.."',
            )
        ]
    )

    with pytest.raises(api.EnlightenAuthTooManySessions):
        await api._request_mfa_json(session, "POST", api.MFA_VALIDATE_URL, timeout=5)


@pytest.mark.asyncio
async def test_request_mfa_json_allows_empty_body() -> None:
    session = FakeSession([FakeResponse(status=204)])
    payload = await api._request_mfa_json(
        session, "GET", "https://example.test", timeout=5
    )
    assert payload == {}


@pytest.mark.asyncio
async def test_request_mfa_json_rejects_non_json_text() -> None:
    session = FakeSession(
        [
            FakeResponse(
                headers={"Content-Type": "text/plain"},
                text_body="Not JSON",
            )
        ]
    )
    with pytest.raises(api.EnlightenAuthUnavailable):
        await api._request_mfa_json(session, "GET", "https://example.test", timeout=5)


@pytest.mark.asyncio
async def test_request_mfa_json_builds_kwargs() -> None:
    session = FakeSession([FakeResponse(json_body={"ok": True})])
    payload = await api._request_mfa_json(
        session,
        "POST",
        "https://example.test",
        timeout=5,
        headers={"X-Test": "1"},
        data={"form": "value"},
    )
    assert payload == {"ok": True}
    method, url, kwargs = session.calls[0]
    assert method == "POST"
    assert url == "https://example.test"
    assert kwargs["headers"]["X-Test"] == "1"
    assert kwargs["data"] == {"form": "value"}


@pytest.mark.asyncio
async def test_request_mfa_json_raises_on_server_error() -> None:
    session = FakeSession([FakeResponse(status=503)])
    with pytest.raises(api.EnlightenAuthUnavailable):
        await api._request_mfa_json(session, "GET", "https://example.test", timeout=5)


@pytest.mark.asyncio
async def test_request_mfa_json_empty_text_body_returns_empty() -> None:
    session = FakeSession(
        [
            FakeResponse(
                headers={"Content-Type": "text/plain"},
                text_body="   ",
            )
        ]
    )
    payload = await api._request_mfa_json(
        session, "GET", "https://example.test", timeout=5
    )
    assert payload == {}


def test_mfa_headers_adds_xsrf_and_cookie() -> None:
    headers = api._mfa_headers({"XSRF-TOKEN": "token123", "a": "b"})
    assert headers["X-CSRF-Token"] == "token123"
    assert "Cookie" in headers


def test_login_form_headers_match_browser_flow() -> None:
    assert api._login_form_headers() == {
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Content-Type": "application/x-www-form-urlencoded",
        "Origin": api.BASE_URL,
        "Referer": f"{api.BASE_URL}/",
        "User-Agent": api._ENLIGHTEN_BROWSER_USER_AGENT,
    }


def test_login_headers_match_xhr_flow() -> None:
    assert api._login_headers() == {
        "Accept": "*/*",
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        "Referer": f"{api.BASE_URL}/",
        "User-Agent": api._ENLIGHTEN_BROWSER_USER_AGENT,
        "X-Requested-With": "XMLHttpRequest",
    }


def test_extract_login_session_from_cookies_uses_cookie_and_jwt_fallback() -> None:
    payload = {"data": {"session_id": "sid-cookie"}}
    payload_b64 = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode()
    manager_token = f"hdr.{payload_b64.rstrip('=')}.sig"

    assert api._extract_login_session_from_cookies(
        {
            "_enlighten_4_session": "sid123",
            "enlighten_manager_token_production": "jwt123",
        }
    ) == ("sid123", "jwt123")
    assert api._extract_login_session_from_cookies(
        {"enlighten_manager_token_production": manager_token}
    ) == ("sid-cookie", manager_token)
    assert api._extract_login_session_from_cookies({}) == (None, None)


@pytest.mark.asyncio
async def test_submit_login_form_uses_browser_flow_and_reads_cookies() -> None:
    payload = {"data": {"session_id": "sid-cookie"}}
    payload_b64 = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode()
    manager_token = f"hdr.{payload_b64.rstrip('=')}.sig"
    session = FakeSession(
        [
            FakeResponse(
                headers={"Content-Type": "text/html"},
                text_body="<html></html>",
            )
        ]
    )
    session.cookie_jar.update_cookies(
        {
            "_enlighten_4_session": "sid123",
            "enlighten_manager_token_production": manager_token,
        },
        response_url=URL(api.BASE_URL),
    )

    session_id, token = await api._submit_login_form(
        session, "user@example.com", "secret", timeout=5
    )

    assert (session_id, token) == ("sid123", manager_token)
    method, url, kwargs = session.calls[0]
    assert method == "POST"
    assert url == api.LOGIN_FORM_URL
    assert kwargs["headers"] == api._login_form_headers()
    assert kwargs["data"] == {
        "user[email]": "user@example.com",
        "user[password]": "secret",
    }


@pytest.mark.asyncio
async def test_submit_login_form_raises_unavailable_on_server_error() -> None:
    session = FakeSession(
        [
            FakeResponse(
                status=503,
                headers={"Content-Type": "text/html"},
                text_body="<html></html>",
            )
        ]
    )

    with pytest.raises(api.EnlightenAuthUnavailable):
        await api._submit_login_form(session, "user@example.com", "secret", timeout=5)


@pytest.mark.asyncio
async def test_submit_login_form_raises_too_many_sessions() -> None:
    session = FakeSession(
        [
            FakeResponse(
                status=400,
                headers={"Content-Type": "application/json"},
                text_body='{"message":"Too many active sessions.."}',
            )
        ]
    )

    with pytest.raises(api.EnlightenAuthTooManySessions):
        await api._submit_login_form(session, "user@example.com", "secret", timeout=5)


@pytest.mark.asyncio
async def test_submit_login_form_raises_too_many_sessions_from_success_body() -> None:
    session = FakeSession(
        [
            FakeResponse(
                headers={"Content-Type": "text/html"},
                text_body='{"message":"Too many active sessions.."}',
            )
        ]
    )

    with pytest.raises(api.EnlightenAuthTooManySessions):
        await api._submit_login_form(session, "user@example.com", "secret", timeout=5)


@pytest.mark.asyncio
async def test_submit_login_form_ignores_unreadable_success_body() -> None:
    session = FakeSession(
        [
            FakeResponse(
                headers={"Content-Type": "text/html"},
                raise_text=True,
            )
        ]
    )

    assert await api._submit_login_form(
        session, "user@example.com", "secret", timeout=5
    ) == (None, None)


@pytest.mark.asyncio
async def test_async_authenticate_success_with_jwt_fallback(monkeypatch) -> None:
    login_headers: list[dict[str, str]] = []
    site_headers: list[dict[str, str]] = []

    async def fake_request_json(
        session: StubSession,
        method: str,
        url: str,
        *,
        timeout: int,
        headers: dict[str, str] | None = None,
        data=None,
        json_data=None,
    ):
        if url == api.LOGIN_URL:
            login_headers.append(headers or {})
            session.cookie_jar.update_cookies(
                {
                    "XSRF-TOKEN": "xsrf123",
                    "enlighten_session": "cookie123",
                },
                response_url=URL(api.BASE_URL),
            )
            return {"session_id": "sid123"}
        if url == api.SELF_TOKEN_URL:
            token = _build_jwt(1_700_000_001)
            return {"token": token}
        if url == api.SITE_SEARCH_URL:
            site_headers.append(headers or {})
            return {"sites": [{"id": "9001", "title": "Garage"}]}
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(api_authentication, "_request_json", fake_request_json)

    session = StubSession()
    tokens, sites = await api.async_authenticate(session, "user@example.com", "secret")

    assert tokens.access_token is not None
    assert tokens.token_expires_at == 1_700_000_001
    assert tokens.cookie and "enlighten_session" in tokens.cookie
    assert sites and sites[0].site_id == "9001"
    assert login_headers == [
        {
            "Accept": "*/*",
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "Referer": f"{api.BASE_URL}/",
            "User-Agent": api._ENLIGHTEN_BROWSER_USER_AGENT,
            "X-Requested-With": "XMLHttpRequest",
        }
    ]
    assert any("Authorization" in hdr for hdr in site_headers)
    assert all(hdr.get("Accept") == "*/*" for hdr in site_headers if hdr)
    assert all(hdr.get("X-CSRF-Token") == "xsrf123" for hdr in site_headers if hdr)


@pytest.mark.asyncio
async def test_async_authenticate_falls_back_to_form_login_on_406(monkeypatch) -> None:
    login_headers: list[dict[str, str]] = []
    fallback_calls: list[tuple[str, str, int]] = []
    site_headers: list[dict[str, str]] = []

    async def fake_request_json(
        session: StubSession,
        method: str,
        url: str,
        *,
        timeout: int,
        headers: dict[str, str] | None = None,
        data=None,
        json_data=None,
    ):
        if url == api.LOGIN_URL:
            login_headers.append(headers or {})
            raise _make_cre(406, "Not Acceptable")
        if url == api.SELF_TOKEN_URL:
            return {"token": "token123", "expires_at": 1_700_000_000}
        if url == api.SITE_SEARCH_URL:
            site_headers.append(headers or {})
            return {"sites": [{"id": 7812456, "title": "Garage"}]}
        raise AssertionError(f"Unexpected URL: {url}")

    async def fake_submit_login_form(
        session: StubSession,
        email: str,
        password: str,
        *,
        timeout: int,
    ) -> tuple[str | None, str | None]:
        fallback_calls.append((email, password, timeout))
        session.cookie_jar.update_cookies(
            {
                "_enlighten_4_session": "sid123",
                "XSRF-TOKEN": "xsrf123",
            },
            response_url=URL(api.BASE_URL),
        )
        return ("sid123", None)

    monkeypatch.setattr(api_authentication, "_request_json", fake_request_json)
    monkeypatch.setattr(
        api_authentication, "_submit_login_form", fake_submit_login_form
    )

    session = StubSession()
    tokens, sites = await api.async_authenticate(session, "user@example.com", "secret")

    assert tokens.session_id == "sid123"
    assert tokens.access_token == "token123"
    assert sites and sites[0].site_id == "7812456"
    assert login_headers == [api._login_headers()]
    assert fallback_calls == [("user@example.com", "secret", api.DEFAULT_AUTH_TIMEOUT)]
    assert site_headers and site_headers[0]["Accept"] == "*/*"
    assert site_headers[0]["X-CSRF-Token"] == "xsrf123"


@pytest.mark.asyncio
async def test_async_authenticate_form_login_401_maps_to_invalid_credentials(
    monkeypatch,
) -> None:
    async def fake_request_json(*args, **kwargs):
        raise _make_cre(406, "Not Acceptable")

    async def fake_submit_login_form(*args, **kwargs):
        raise _make_cre(401)

    monkeypatch.setattr(api_authentication, "_request_json", fake_request_json)
    monkeypatch.setattr(
        api_authentication, "_submit_login_form", fake_submit_login_form
    )

    with pytest.raises(api.EnlightenAuthInvalidCredentials):
        await api.async_authenticate(StubSession(), "user@example.com", "secret")


@pytest.mark.asyncio
async def test_async_authenticate_form_login_re_raises_other_response_errors(
    monkeypatch,
) -> None:
    async def fake_request_json(*args, **kwargs):
        raise _make_cre(406, "Not Acceptable")

    async def fake_submit_login_form(*args, **kwargs):
        raise _make_cre(500)

    monkeypatch.setattr(api_authentication, "_request_json", fake_request_json)
    monkeypatch.setattr(
        api_authentication, "_submit_login_form", fake_submit_login_form
    )

    with pytest.raises(aiohttp.ClientResponseError):
        await api.async_authenticate(StubSession(), "user@example.com", "secret")


@pytest.mark.asyncio
async def test_async_authenticate_form_login_client_error_maps_to_unavailable(
    monkeypatch,
) -> None:
    async def fake_request_json(*args, **kwargs):
        raise _make_cre(406, "Not Acceptable")

    async def fake_submit_login_form(*args, **kwargs):
        raise aiohttp.ClientConnectionError()

    monkeypatch.setattr(api_authentication, "_request_json", fake_request_json)
    monkeypatch.setattr(
        api_authentication, "_submit_login_form", fake_submit_login_form
    )

    with pytest.raises(api.EnlightenAuthUnavailable):
        await api.async_authenticate(StubSession(), "user@example.com", "secret")


@pytest.mark.asyncio
async def test_async_authenticate_form_login_manager_token_without_session_fails(
    monkeypatch,
) -> None:
    async def fake_request_json(*args, **kwargs):
        raise _make_cre(406, "Not Acceptable")

    async def fake_submit_login_form(*args, **kwargs):
        return (None, "jwt")

    monkeypatch.setattr(api_authentication, "_request_json", fake_request_json)
    monkeypatch.setattr(
        api_authentication, "_submit_login_form", fake_submit_login_form
    )

    with pytest.raises(api.EnlightenAuthInvalidCredentials, match="Missing session"):
        await api.async_authenticate(StubSession(), "user@example.com", "secret")


@pytest.mark.asyncio
async def test_async_authenticate_form_login_without_auth_state_fails(
    monkeypatch,
) -> None:
    async def fake_request_json(*args, **kwargs):
        raise _make_cre(406, "Not Acceptable")

    async def fake_submit_login_form(*args, **kwargs):
        return (None, None)

    monkeypatch.setattr(api_authentication, "_request_json", fake_request_json)
    monkeypatch.setattr(
        api_authentication, "_submit_login_form", fake_submit_login_form
    )

    with pytest.raises(api.EnlightenAuthInvalidCredentials, match="Unexpected login"):
        await api.async_authenticate(StubSession(), "user@example.com", "secret")


@pytest.mark.asyncio
async def test_async_authenticate_invalid_login_credentials(monkeypatch) -> None:
    async def fake_request_json(*args, **kwargs):
        raise _make_cre(401)

    monkeypatch.setattr(api_authentication, "_request_json", fake_request_json)

    with pytest.raises(api.EnlightenAuthInvalidCredentials):
        await api.async_authenticate(StubSession(), "user@example.com", "wrong")


@pytest.mark.asyncio
async def test_async_authenticate_client_error(monkeypatch) -> None:
    async def fake_request_json(*args, **kwargs):
        raise aiohttp.ClientConnectionError()

    monkeypatch.setattr(api_authentication, "_request_json", fake_request_json)

    with pytest.raises(api.EnlightenAuthUnavailable):
        await api.async_authenticate(StubSession(), "user@example.com", "oops")


@pytest.mark.asyncio
async def test_async_authenticate_re_raises_other_login_errors(monkeypatch) -> None:
    async def fake_request_json(*args, **kwargs):
        raise _make_cre(500)

    monkeypatch.setattr(api_authentication, "_request_json", fake_request_json)

    with pytest.raises(aiohttp.ClientResponseError):
        await api.async_authenticate(StubSession(), "user@example.com", "oops")


@pytest.mark.asyncio
async def test_async_authenticate_requires_mfa(monkeypatch) -> None:
    async def fake_request_json(session, method, url, **kwargs):
        if url == api.LOGIN_URL:
            session.cookie_jar.update_cookies(
                {
                    "login_otp_nonce": "nonce123",
                    "_enlighten_4_session": "preauth",
                },
                response_url=URL(api.BASE_URL),
            )
            return {"success": True, "isBlocked": False}
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(api_authentication, "_request_json", fake_request_json)

    with pytest.raises(api.EnlightenAuthMFARequired) as err:
        await api.async_authenticate(StubSession(), "user@example.com", "secret")
    assert err.value.tokens is not None
    assert err.value.tokens.raw_cookies


@pytest.mark.asyncio
async def test_async_authenticate_requires_mfa_flag(monkeypatch) -> None:
    async def fake_request_json(session, method, url, **kwargs):
        if url == api.LOGIN_URL:
            return {"requires_mfa": True}
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(api_authentication, "_request_json", fake_request_json)

    with pytest.raises(api.EnlightenAuthMFARequired):
        await api.async_authenticate(StubSession(), "user@example.com", "secret")


@pytest.mark.asyncio
async def test_async_authenticate_blocked_account(monkeypatch) -> None:
    async def fake_request_json(session, method, url, **kwargs):
        if url == api.LOGIN_URL:
            return {"isBlocked": True}
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(api_authentication, "_request_json", fake_request_json)

    with pytest.raises(api.EnlightenAuthInvalidCredentials):
        await api.async_authenticate(StubSession(), "user@example.com", "secret")


@pytest.mark.asyncio
async def test_async_authenticate_manager_token_missing_session(monkeypatch) -> None:
    async def fake_request_json(session, method, url, **kwargs):
        if url == api.LOGIN_URL:
            return {"manager_token": "jwt"}
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(api_authentication, "_request_json", fake_request_json)

    with pytest.raises(api.EnlightenAuthInvalidCredentials):
        await api.async_authenticate(StubSession(), "user@example.com", "secret")


@pytest.mark.asyncio
async def test_async_authenticate_success_without_nonce(monkeypatch) -> None:
    async def fake_request_json(session, method, url, **kwargs):
        if url == api.LOGIN_URL:
            return {"success": True}
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(api_authentication, "_request_json", fake_request_json)

    with pytest.raises(api.EnlightenAuthInvalidCredentials):
        await api.async_authenticate(StubSession(), "user@example.com", "secret")


@pytest.mark.asyncio
async def test_async_authenticate_unexpected_response(monkeypatch) -> None:
    async def fake_request_json(session, method, url, **kwargs):
        if url == api.LOGIN_URL:
            return {"foo": "bar"}
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(api_authentication, "_request_json", fake_request_json)

    with pytest.raises(api.EnlightenAuthInvalidCredentials):
        await api.async_authenticate(StubSession(), "user@example.com", "secret")


@pytest.mark.asyncio
async def test_async_validate_login_otp_success(monkeypatch) -> None:
    async def fake_request_mfa_json(session, method, url, **kwargs):
        if url != api.MFA_VALIDATE_URL:
            raise AssertionError(f"Unexpected URL: {url}")
        session.cookie_jar.update_cookies(
            {"_enlighten_4_session": "auth", "XSRF-TOKEN": "xsrf123"},
            response_url=URL(api.BASE_URL),
        )
        return {
            "message": "success",
            "session_id": "sid123",
            "manager_token": "jwt",
        }

    async def fake_request_json(session, method, url, **kwargs):
        if url == api.SELF_TOKEN_URL:
            return {"token": "token123"}
        if url == api.SITE_SEARCH_URL:
            return {"sites": [{"id": 1}]}
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(api_authentication, "_request_mfa_json", fake_request_mfa_json)
    monkeypatch.setattr(api_authentication, "_request_json", fake_request_json)

    tokens, sites = await api.async_validate_login_otp(
        StubSession(),
        "user@example.com",
        "123456",
        {"login_otp_nonce": "nonce123"},
    )

    assert tokens.access_token == "token123"
    assert sites and sites[0].site_id == "1"


@pytest.mark.asyncio
async def test_async_validate_login_otp_invalid(monkeypatch) -> None:
    async def fake_request_json(*args, **kwargs):
        return {"isValid": False, "isBlocked": False}

    monkeypatch.setattr(api_authentication, "_request_mfa_json", fake_request_json)

    with pytest.raises(api.EnlightenAuthInvalidOTP):
        await api.async_validate_login_otp(
            StubSession(),
            "user@example.com",
            "000000",
            {"login_otp_nonce": "nonce123"},
        )


@pytest.mark.asyncio
async def test_async_validate_login_otp_blocked(monkeypatch) -> None:
    async def fake_request_json(*args, **kwargs):
        return {"isValid": False, "isBlocked": True}

    monkeypatch.setattr(api_authentication, "_request_mfa_json", fake_request_json)

    with pytest.raises(api.EnlightenAuthOTPBlocked):
        await api.async_validate_login_otp(
            StubSession(),
            "user@example.com",
            "000000",
            {"login_otp_nonce": "nonce123"},
        )


@pytest.mark.asyncio
async def test_async_validate_login_otp_missing_credentials() -> None:
    with pytest.raises(api.EnlightenAuthInvalidCredentials):
        await api.async_validate_login_otp(
            StubSession(),
            " ",
            "123456",
            {"login_otp_nonce": "nonce123"},
        )


@pytest.mark.asyncio
async def test_async_validate_login_otp_invalid_credentials_error(monkeypatch) -> None:
    async def fake_request_json(*args, **kwargs):
        raise _make_cre(401)

    monkeypatch.setattr(api_authentication, "_request_mfa_json", fake_request_json)

    with pytest.raises(api.EnlightenAuthInvalidCredentials):
        await api.async_validate_login_otp(
            StubSession(),
            "user@example.com",
            "123456",
            {"login_otp_nonce": "nonce123"},
        )


@pytest.mark.asyncio
async def test_async_validate_login_otp_bad_request_maps_invalid(monkeypatch) -> None:
    async def fake_request_json(*args, **kwargs):
        raise _make_cre(400)

    monkeypatch.setattr(api_authentication, "_request_mfa_json", fake_request_json)

    with pytest.raises(api.EnlightenAuthInvalidOTP):
        await api.async_validate_login_otp(
            StubSession(),
            "user@example.com",
            "123456",
            {"login_otp_nonce": "nonce123"},
        )


@pytest.mark.asyncio
async def test_async_validate_login_otp_rate_limited_maps_blocked(
    monkeypatch,
) -> None:
    async def fake_request_json(*args, **kwargs):
        raise _make_cre(429)

    monkeypatch.setattr(api_authentication, "_request_mfa_json", fake_request_json)

    with pytest.raises(api.EnlightenAuthOTPBlocked):
        await api.async_validate_login_otp(
            StubSession(),
            "user@example.com",
            "123456",
            {"login_otp_nonce": "nonce123"},
        )


@pytest.mark.asyncio
async def test_async_validate_login_otp_success_without_session_falls_back(
    monkeypatch,
) -> None:
    async def fake_request_json(*args, **kwargs):
        return {"message": "success"}

    tokens = api.AuthTokens(cookie="jar=1")
    sites = [api.SiteInfo(site_id="1", name="Garage")]

    monkeypatch.setattr(api_authentication, "_request_mfa_json", fake_request_json)
    monkeypatch.setattr(
        api_authentication,
        "_build_tokens_and_sites",
        AsyncMock(return_value=(tokens, sites)),
    )

    out_tokens, out_sites = await api.async_validate_login_otp(
        StubSession(),
        "user@example.com",
        "123456",
        {"login_otp_nonce": "nonce123"},
    )

    assert out_tokens == tokens
    assert out_sites == sites


@pytest.mark.asyncio
async def test_async_validate_login_otp_recovery_failure(monkeypatch) -> None:
    async def fake_request_json(*args, **kwargs):
        return {"message": "success"}

    monkeypatch.setattr(api_authentication, "_request_mfa_json", fake_request_json)
    monkeypatch.setattr(
        api_authentication,
        "_build_tokens_and_sites",
        AsyncMock(side_effect=api.EnlightenAuthInvalidCredentials()),
    )

    with pytest.raises(api.EnlightenAuthInvalidOTP):
        await api.async_validate_login_otp(
            StubSession(),
            "user@example.com",
            "123456",
            {"login_otp_nonce": "nonce123"},
        )


@pytest.mark.asyncio
async def test_async_validate_login_otp_re_raises_other_errors(monkeypatch) -> None:
    async def fake_request_json(*args, **kwargs):
        raise _make_cre(500)

    monkeypatch.setattr(api_authentication, "_request_mfa_json", fake_request_json)

    with pytest.raises(aiohttp.ClientResponseError):
        await api.async_validate_login_otp(
            StubSession(),
            "user@example.com",
            "123456",
            {"login_otp_nonce": "nonce123"},
        )


@pytest.mark.asyncio
async def test_async_validate_login_otp_client_error(monkeypatch) -> None:
    async def fake_request_json(*args, **kwargs):
        raise aiohttp.ClientConnectionError()

    monkeypatch.setattr(api_authentication, "_request_mfa_json", fake_request_json)

    with pytest.raises(api.EnlightenAuthUnavailable):
        await api.async_validate_login_otp(
            StubSession(),
            "user@example.com",
            "123456",
            {"login_otp_nonce": "nonce123"},
        )


@pytest.mark.asyncio
async def test_async_validate_login_otp_missing_session_with_manager(
    monkeypatch,
) -> None:
    async def fake_request_json(*args, **kwargs):
        return {"manager_token": "jwt"}

    monkeypatch.setattr(api_authentication, "_request_mfa_json", fake_request_json)

    with pytest.raises(api.EnlightenAuthInvalidCredentials):
        await api.async_validate_login_otp(
            StubSession(),
            "user@example.com",
            "123456",
            {"login_otp_nonce": "nonce123"},
        )


@pytest.mark.asyncio
async def test_async_validate_login_otp_missing_session(monkeypatch) -> None:
    async def fake_request_json(*args, **kwargs):
        return {"message": "ok"}

    monkeypatch.setattr(api_authentication, "_request_mfa_json", fake_request_json)

    with pytest.raises(api.EnlightenAuthInvalidOTP):
        await api.async_validate_login_otp(
            StubSession(),
            "user@example.com",
            "123456",
            {"login_otp_nonce": "nonce123"},
        )


@pytest.mark.asyncio
async def test_async_resend_login_otp_rotates_cookie(monkeypatch) -> None:
    async def fake_request_json(session, method, url, **kwargs):
        if url != api.MFA_RESEND_URL:
            raise AssertionError(f"Unexpected URL: {url}")
        session.cookie_jar.update_cookies(
            {"login_otp_nonce": "nonce456"},
            response_url=URL(api.BASE_URL),
        )
        return {"success": True, "isBlocked": False}

    monkeypatch.setattr(api_authentication, "_request_mfa_json", fake_request_json)

    tokens = await api.async_resend_login_otp(
        StubSession(), {"login_otp_nonce": "nonce123"}
    )

    assert tokens.raw_cookies
    assert tokens.raw_cookies.get("login_otp_nonce") == "nonce456"


@pytest.mark.asyncio
async def test_async_resend_login_otp_blocked(monkeypatch) -> None:
    async def fake_request_json(*args, **kwargs):
        return {"success": False, "isBlocked": True}

    monkeypatch.setattr(api_authentication, "_request_mfa_json", fake_request_json)

    with pytest.raises(api.EnlightenAuthOTPBlocked):
        await api.async_resend_login_otp(StubSession(), {"login_otp_nonce": "nonce123"})


@pytest.mark.asyncio
async def test_async_resend_login_otp_invalid_response(monkeypatch) -> None:
    async def fake_request_json(*args, **kwargs):
        return {"success": False, "isBlocked": False}

    monkeypatch.setattr(api_authentication, "_request_mfa_json", fake_request_json)

    with pytest.raises(api.EnlightenAuthInvalidCredentials):
        await api.async_resend_login_otp(StubSession(), {"login_otp_nonce": "nonce123"})


@pytest.mark.asyncio
async def test_async_resend_login_otp_rate_limited(monkeypatch) -> None:
    async def fake_request_json(*args, **kwargs):
        raise _make_cre(429)

    monkeypatch.setattr(api_authentication, "_request_mfa_json", fake_request_json)

    with pytest.raises(api.EnlightenAuthOTPBlocked):
        await api.async_resend_login_otp(StubSession(), {"login_otp_nonce": "nonce123"})


@pytest.mark.asyncio
async def test_async_resend_login_otp_unexpected_response(monkeypatch) -> None:
    async def fake_request_json(*args, **kwargs):
        return {"foo": "bar"}

    monkeypatch.setattr(api_authentication, "_request_mfa_json", fake_request_json)

    with pytest.raises(api.EnlightenAuthInvalidCredentials):
        await api.async_resend_login_otp(StubSession(), {"login_otp_nonce": "nonce123"})


@pytest.mark.asyncio
async def test_async_resend_login_otp_reuses_existing_cookie(monkeypatch) -> None:
    async def fake_request_json(*args, **kwargs):
        return {"success": True}

    monkeypatch.setattr(api_authentication, "_request_mfa_json", fake_request_json)
    monkeypatch.setattr(
        api_authentication, "_serialize_cookie_jar", lambda *_args, **_kwargs: ("", {})
    )

    tokens = await api.async_resend_login_otp(
        StubSession(), {"login_otp_nonce": "nonce123"}
    )

    assert tokens.raw_cookies
    assert tokens.raw_cookies.get("login_otp_nonce") == "nonce123"


@pytest.mark.asyncio
async def test_async_resend_login_otp_empty_response(monkeypatch) -> None:
    async def fake_request_json(*args, **kwargs):
        return {}

    monkeypatch.setattr(api_authentication, "_request_mfa_json", fake_request_json)

    tokens = await api.async_resend_login_otp(
        StubSession(), {"login_otp_nonce": "nonce123"}
    )

    assert tokens.raw_cookies
    assert tokens.raw_cookies.get("login_otp_nonce") == "nonce123"


@pytest.mark.asyncio
async def test_async_resend_login_otp_invalid_credentials_error(monkeypatch) -> None:
    async def fake_request_json(*args, **kwargs):
        raise _make_cre(401)

    monkeypatch.setattr(api_authentication, "_request_mfa_json", fake_request_json)

    with pytest.raises(api.EnlightenAuthInvalidCredentials):
        await api.async_resend_login_otp(StubSession(), {"login_otp_nonce": "nonce123"})


@pytest.mark.asyncio
async def test_async_resend_login_otp_re_raises_other_errors(monkeypatch) -> None:
    async def fake_request_json(*args, **kwargs):
        raise _make_cre(500)

    monkeypatch.setattr(api_authentication, "_request_mfa_json", fake_request_json)

    with pytest.raises(aiohttp.ClientResponseError):
        await api.async_resend_login_otp(StubSession(), {"login_otp_nonce": "nonce123"})


@pytest.mark.asyncio
async def test_async_resend_login_otp_client_error(monkeypatch) -> None:
    async def fake_request_json(*args, **kwargs):
        raise aiohttp.ClientOSError()

    monkeypatch.setattr(api_authentication, "_request_mfa_json", fake_request_json)

    with pytest.raises(api.EnlightenAuthUnavailable):
        await api.async_resend_login_otp(StubSession(), {"login_otp_nonce": "nonce123"})


@pytest.mark.asyncio
async def test_async_authenticate_token_endpoint_invalid_credentials(
    monkeypatch,
) -> None:
    async def fake_request_json(session, method, url, **kwargs):
        if url == api.LOGIN_URL:
            session.cookie_jar.update_cookies({}, response_url=URL(api.BASE_URL))
            return {"session_id": "sid123"}
        if url == api.SELF_TOKEN_URL:
            raise _make_cre(403)
        raise AssertionError("Site discovery should not be reached")

    monkeypatch.setattr(api_authentication, "_request_json", fake_request_json)

    with pytest.raises(api.EnlightenAuthInvalidCredentials):
        await api.async_authenticate(StubSession(), "user@example.com", "secret")


@pytest.mark.asyncio
async def test_async_authenticate_token_endpoint_missing(monkeypatch) -> None:
    async def fake_request_json(session, method, url, **kwargs):
        if url == api.LOGIN_URL:
            session.cookie_jar.update_cookies({}, response_url=URL(api.BASE_URL))
            return {"session_id": "sid123"}
        if url == api.SELF_TOKEN_URL:
            raise _make_cre(404)
        if url == api.SITE_SEARCH_URL:
            return {"sites": [{"id": 1}]}
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(api_authentication, "_request_json", fake_request_json)

    tokens, sites = await api.async_authenticate(
        StubSession(), "user@example.com", "secret"
    )
    assert tokens.access_token is None
    assert sites and sites[0].site_id == "1"


@pytest.mark.asyncio
async def test_async_authenticate_token_endpoint_generic_error(monkeypatch) -> None:
    async def fake_request_json(session, method, url, **kwargs):
        if url == api.LOGIN_URL:
            session.cookie_jar.update_cookies({}, response_url=URL(api.BASE_URL))
            return {"session_id": "sid123"}
        if url == api.SELF_TOKEN_URL:
            raise _make_cre(500)
        if url == api.SITE_SEARCH_URL:
            return {"sites": [{"id": 2}]}
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(api_authentication, "_request_json", fake_request_json)

    tokens, sites = await api.async_authenticate(
        StubSession(), "user@example.com", "secret"
    )
    assert tokens.access_token is None
    assert sites and sites[0].site_id == "2"


@pytest.mark.asyncio
async def test_async_authenticate_token_endpoint_unavailable(monkeypatch) -> None:
    async def fake_request_json(session, method, url, **kwargs):
        if url == api.LOGIN_URL:
            session.cookie_jar.update_cookies({}, response_url=URL(api.BASE_URL))
            return {"session_id": "sid123"}
        if url == api.SELF_TOKEN_URL:
            raise api.EnlightenAuthUnavailable("unavailable")
        if url == api.SITE_SEARCH_URL:
            return {"sites": [{"id": "3"}]}
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(api_authentication, "_request_json", fake_request_json)

    tokens, sites = await api.async_authenticate(
        StubSession(), "user@example.com", "secret"
    )
    assert tokens.access_token is None
    assert sites and sites[0].site_id == "3"


@pytest.mark.asyncio
async def test_async_authenticate_token_endpoint_client_error(monkeypatch) -> None:
    async def fake_request_json(session, method, url, **kwargs):
        if url == api.LOGIN_URL:
            session.cookie_jar.update_cookies({}, response_url=URL(api.BASE_URL))
            return {"session_id": "sid123"}
        if url == api.SELF_TOKEN_URL:
            raise aiohttp.ClientOSError()
        if url == api.SITE_SEARCH_URL:
            return {"sites": [{"id": "4"}]}
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(api_authentication, "_request_json", fake_request_json)

    tokens, sites = await api.async_authenticate(
        StubSession(), "user@example.com", "secret"
    )
    assert tokens.access_token is None
    assert sites and sites[0].site_id == "4"


@pytest.mark.asyncio
async def test_async_authenticate_site_discovery_invalid_credentials(
    monkeypatch,
) -> None:
    async def fake_request_json(session, method, url, **kwargs):
        if url == api.LOGIN_URL:
            session.cookie_jar.update_cookies({}, response_url=URL(api.BASE_URL))
            return {}
        raise _make_cre(401)

    monkeypatch.setattr(api_authentication, "_request_json", fake_request_json)

    with pytest.raises(api.EnlightenAuthInvalidCredentials):
        await api.async_authenticate(StubSession(), "user@example.com", "secret")


@pytest.mark.asyncio
async def test_async_authenticate_site_discovery_errors_continue(monkeypatch) -> None:
    async def fake_request_json(session, method, url, **kwargs):
        if url == api.LOGIN_URL:
            session.cookie_jar.update_cookies({}, response_url=URL(api.BASE_URL))
            return {}
        if url == api.SITE_SEARCH_URL:
            raise api.EnlightenAuthUnavailable("down")
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(api_authentication, "_request_json", fake_request_json)

    tokens, sites = await api.async_authenticate(
        StubSession(), "user@example.com", "secret"
    )
    assert tokens.access_token is None
    assert sites == []


@pytest.mark.asyncio
async def test_async_authenticate_site_discovery_handles_client_error(
    monkeypatch,
) -> None:
    async def fake_request_json(session, method, url, **kwargs):
        if url == api.LOGIN_URL:
            session.cookie_jar.update_cookies({}, response_url=URL(api.BASE_URL))
            return {}
        if url == api.SITE_SEARCH_URL:
            raise _make_cre(404)
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(api_authentication, "_request_json", fake_request_json)

    tokens, sites = await api.async_authenticate(
        StubSession(), "user@example.com", "secret"
    )
    assert tokens.access_token is None
    assert sites == []


@pytest.mark.asyncio
async def test_async_authenticate_site_discovery_client_error(monkeypatch) -> None:
    async def fake_request_json(session, method, url, **kwargs):
        if url == api.LOGIN_URL:
            session.cookie_jar.update_cookies({}, response_url=URL(api.BASE_URL))
            return {}
        if url == api.SITE_SEARCH_URL:
            raise aiohttp.ClientError()
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(api_authentication, "_request_json", fake_request_json)

    tokens, sites = await api.async_authenticate(
        StubSession(), "user@example.com", "secret"
    )
    assert tokens.access_token is None
    assert sites == []


@pytest.mark.asyncio
async def test_async_fetch_chargers_requires_site_id() -> None:
    tokens = api.AuthTokens(cookie="")
    assert await api.async_fetch_chargers(MagicMock(), "", tokens) == []


@pytest.mark.asyncio
async def test_async_fetch_chargers_handles_summary_error(monkeypatch) -> None:
    class StubClient:
        def __init__(self, *args, **kwargs) -> None:
            self.summary_v2 = AsyncMock(side_effect=RuntimeError("boom"))

    monkeypatch.setattr(api, "EnphaseEVClient", StubClient)

    tokens = api.AuthTokens(cookie="cook", access_token="tok")
    chargers = await api.async_fetch_chargers(MagicMock(), "site", tokens)
    assert chargers == []


@pytest.mark.asyncio
async def test_async_fetch_chargers_returns_normalized(monkeypatch) -> None:
    class StubClient:
        def __init__(self, *args, **kwargs) -> None:
            self.summary_v2 = AsyncMock(
                return_value={"data": [{"serial": "EV123", "name": "Garage"}]}
            )

    monkeypatch.setattr(api, "EnphaseEVClient", StubClient)

    tokens = api.AuthTokens(cookie="cook", access_token="tok")
    chargers = await api.async_fetch_chargers(MagicMock(), "site", tokens)
    assert chargers and chargers[0].serial == "EV123"


@pytest.mark.asyncio
async def test_async_fetch_devices_inventory_requires_site_id() -> None:
    tokens = api.AuthTokens(cookie="")
    assert await api.async_fetch_devices_inventory(MagicMock(), "", tokens) == {}


@pytest.mark.asyncio
async def test_async_fetch_devices_inventory_handles_non_dict_payload(
    monkeypatch,
) -> None:
    class StubClient:
        def __init__(self, *args, **kwargs) -> None:
            self.devices_inventory = AsyncMock(return_value=["bad"])

    monkeypatch.setattr(api, "EnphaseEVClient", StubClient)
    tokens = api.AuthTokens(cookie="cook", access_token="tok")
    payload = await api.async_fetch_devices_inventory(MagicMock(), "site", tokens)
    assert payload is None


@pytest.mark.asyncio
async def test_async_fetch_devices_inventory_handles_fetch_error(monkeypatch) -> None:
    class StubClient:
        def __init__(self, *args, **kwargs) -> None:
            self.devices_inventory = AsyncMock(side_effect=RuntimeError("boom"))

    monkeypatch.setattr(api, "EnphaseEVClient", StubClient)
    tokens = api.AuthTokens(cookie="cook", access_token="tok")
    payload = await api.async_fetch_devices_inventory(MagicMock(), "site", tokens)
    assert payload is None


@pytest.mark.asyncio
async def test_async_fetch_devices_inventory_returns_dict_payload(monkeypatch) -> None:
    class StubClient:
        def __init__(self, *args, **kwargs) -> None:
            self.devices_inventory = AsyncMock(return_value={"result": []})

    monkeypatch.setattr(api, "EnphaseEVClient", StubClient)
    tokens = api.AuthTokens(cookie="cook", access_token="tok")
    payload = await api.async_fetch_devices_inventory(MagicMock(), "site", tokens)
    assert payload == {"result": []}


@pytest.mark.asyncio
async def test_async_fetch_inverters_inventory_requires_site_id() -> None:
    tokens = api.AuthTokens(cookie="")
    assert await api.async_fetch_inverters_inventory(MagicMock(), "", tokens) == {}


@pytest.mark.asyncio
async def test_async_fetch_inverters_inventory_handles_non_dict_payload(
    monkeypatch,
) -> None:
    class StubClient:
        def __init__(self, *args, **kwargs) -> None:
            self.inverters_inventory = AsyncMock(return_value=["bad"])

    monkeypatch.setattr(api, "EnphaseEVClient", StubClient)
    tokens = api.AuthTokens(cookie="cook", access_token="tok")
    payload = await api.async_fetch_inverters_inventory(MagicMock(), "site", tokens)
    assert payload is None


@pytest.mark.asyncio
async def test_async_fetch_inverters_inventory_handles_fetch_error(monkeypatch) -> None:
    class StubClient:
        def __init__(self, *args, **kwargs) -> None:
            self.inverters_inventory = AsyncMock(side_effect=RuntimeError("boom"))

    monkeypatch.setattr(api, "EnphaseEVClient", StubClient)
    tokens = api.AuthTokens(cookie="cook", access_token="tok")
    payload = await api.async_fetch_inverters_inventory(MagicMock(), "site", tokens)
    assert payload is None


@pytest.mark.asyncio
async def test_async_fetch_inverters_inventory_returns_dict_payload(
    monkeypatch,
) -> None:
    fetch_mock = AsyncMock(return_value={"inverters": [{"serial_number": "INV-1"}]})

    class StubClient:
        def __init__(self, *args, **kwargs) -> None:
            self.inverters_inventory = fetch_mock

    monkeypatch.setattr(api, "EnphaseEVClient", StubClient)
    tokens = api.AuthTokens(cookie="cook", access_token="tok")
    payload = await api.async_fetch_inverters_inventory(MagicMock(), "site", tokens)
    assert payload == {"inverters": [{"serial_number": "INV-1"}], "total": 1}
    fetch_mock.assert_awaited_once_with(limit=1000, offset=0, search="")


@pytest.mark.asyncio
async def test_async_fetch_inverters_inventory_paginates(monkeypatch) -> None:
    fetch_mock = AsyncMock(
        side_effect=[
            {
                "total": 2,
                "inverters": [{"serial_number": "INV-1"}],
            },
            {
                "total": 2,
                "inverters": [{"serial_number": "INV-2"}],
            },
        ]
    )

    class StubClient:
        def __init__(self, *args, **kwargs) -> None:
            self.inverters_inventory = fetch_mock

    monkeypatch.setattr(api, "EnphaseEVClient", StubClient)
    tokens = api.AuthTokens(cookie="cook", access_token="tok")
    payload = await api.async_fetch_inverters_inventory(MagicMock(), "site", tokens)
    assert payload == {
        "total": 2,
        "inverters": [
            {"serial_number": "INV-1"},
            {"serial_number": "INV-2"},
        ],
    }
    assert [call.kwargs for call in fetch_mock.await_args_list] == [
        {"limit": 1000, "offset": 0, "search": ""},
        {"limit": 1000, "offset": 1, "search": ""},
    ]


@pytest.mark.asyncio
async def test_async_fetch_inverters_inventory_paginates_nested_result_payload(
    monkeypatch,
) -> None:
    fetch_mock = AsyncMock(
        side_effect=[
            {
                "total": 2,
                "result": {"inverters": [{"serial_number": "INV-1"}]},
            },
            {
                "total": 2,
                "result": {"inverters": []},
            },
        ]
    )

    class StubClient:
        def __init__(self, *args, **kwargs) -> None:
            self.inverters_inventory = fetch_mock

    monkeypatch.setattr(api, "EnphaseEVClient", StubClient)
    tokens = api.AuthTokens(cookie="cook", access_token="tok")
    payload = await api.async_fetch_inverters_inventory(MagicMock(), "site", tokens)
    assert payload == {
        "total": 2,
        "inverters": [{"serial_number": "INV-1"}],
    }


@pytest.mark.asyncio
async def test_async_fetch_inverters_inventory_legacy_kwargs_fallback_failure(
    monkeypatch,
) -> None:
    class StubClient:
        def __init__(self, *args, **kwargs) -> None:
            self.inverters_inventory = AsyncMock(side_effect=self._fetch)

        async def _fetch(self, *args, **kwargs):
            if kwargs:
                raise TypeError("legacy signature")
            raise RuntimeError("boom")

    monkeypatch.setattr(api, "EnphaseEVClient", StubClient)
    tokens = api.AuthTokens(cookie="cook", access_token="tok")
    payload = await api.async_fetch_inverters_inventory(MagicMock(), "site", tokens)
    assert payload is None


@pytest.mark.asyncio
async def test_async_fetch_inverters_inventory_stops_when_legacy_signature_rejects_next_page(
    monkeypatch,
) -> None:
    class StubClient:
        def __init__(self, *args, **kwargs) -> None:
            self.inverters_inventory = AsyncMock(side_effect=self._fetch)

        async def _fetch(self, *args, **kwargs):
            if kwargs.get("offset") == 0:
                return {
                    "total": 2,
                    "inverters": [{"serial_number": "INV-1"}],
                }
            raise TypeError("legacy signature")

    monkeypatch.setattr(api, "EnphaseEVClient", StubClient)
    tokens = api.AuthTokens(cookie="cook", access_token="tok")
    payload = await api.async_fetch_inverters_inventory(MagicMock(), "site", tokens)
    assert payload == {
        "total": 2,
        "inverters": [{"serial_number": "INV-1"}],
    }


@pytest.mark.asyncio
async def test_async_fetch_inverters_inventory_handles_assembly_error(
    monkeypatch,
) -> None:
    class ExplodingDict(dict):
        def get(self, key, default=None):
            if key == "inverters":
                raise RuntimeError("explode")
            return super().get(key, default)

    class StubClient:
        def __init__(self, *args, **kwargs) -> None:
            self.inverters_inventory = AsyncMock(
                return_value=ExplodingDict({"total": 1, "inverters": []})
            )

    monkeypatch.setattr(api, "EnphaseEVClient", StubClient)
    tokens = api.AuthTokens(cookie="cook", access_token="tok")
    payload = await api.async_fetch_inverters_inventory(MagicMock(), "site", tokens)
    assert payload is None


@pytest.mark.asyncio
async def test_async_fetch_inverters_inventory_handles_missing_inverter_shapes(
    monkeypatch,
) -> None:
    class StubClient:
        def __init__(self, *args, **kwargs) -> None:
            self.inverters_inventory = AsyncMock(
                return_value={"total": 0, "result": []}
            )

    monkeypatch.setattr(api, "EnphaseEVClient", StubClient)
    tokens = api.AuthTokens(cookie="cook", access_token="tok")
    payload = await api.async_fetch_inverters_inventory(MagicMock(), "site", tokens)
    assert payload is None


@pytest.mark.asyncio
async def test_async_fetch_hems_devices_requires_site_id() -> None:
    tokens = api.AuthTokens(cookie="")
    assert await api.async_fetch_hems_devices(MagicMock(), "", tokens) == {}


@pytest.mark.asyncio
async def test_async_fetch_hems_devices_handles_non_dict_payload(monkeypatch) -> None:
    class StubClient:
        def __init__(self, *args, **kwargs) -> None:
            self.hems_devices = AsyncMock(return_value=["bad"])

    monkeypatch.setattr(api, "EnphaseEVClient", StubClient)
    tokens = api.AuthTokens(cookie="cook", access_token="tok")
    payload = await api.async_fetch_hems_devices(MagicMock(), "site", tokens)
    assert payload is None


@pytest.mark.asyncio
async def test_async_fetch_hems_devices_handles_fetch_error(monkeypatch) -> None:
    class StubClient:
        def __init__(self, *args, **kwargs) -> None:
            self.hems_devices = AsyncMock(side_effect=RuntimeError("boom"))

    monkeypatch.setattr(api, "EnphaseEVClient", StubClient)
    tokens = api.AuthTokens(cookie="cook", access_token="tok")
    payload = await api.async_fetch_hems_devices(MagicMock(), "site", tokens)
    assert payload is None


@pytest.mark.asyncio
async def test_async_fetch_hems_devices_returns_dict_payload(monkeypatch) -> None:
    class StubClient:
        def __init__(self, *args, **kwargs) -> None:
            self.hems_devices = AsyncMock(return_value={"data": {"hems-devices": {}}})

    monkeypatch.setattr(api, "EnphaseEVClient", StubClient)
    tokens = api.AuthTokens(cookie="cook", access_token="tok")
    payload = await api.async_fetch_hems_devices(MagicMock(), "site", tokens)
    assert payload == {"data": {"hems-devices": {}}}


@pytest.mark.asyncio
async def test_async_fetch_hems_devices_passes_refresh_flag(monkeypatch) -> None:
    fetch_mock = AsyncMock(return_value={"data": {}})

    class StubClient:
        def __init__(self, *args, **kwargs) -> None:
            self.hems_devices = fetch_mock

    monkeypatch.setattr(api, "EnphaseEVClient", StubClient)
    tokens = api.AuthTokens(cookie="cook", access_token="tok")
    await api.async_fetch_hems_devices(
        MagicMock(),
        "site",
        tokens,
        refresh_data=True,
    )

    fetch_mock.assert_awaited_once_with(refresh_data=True)


@pytest.mark.parametrize("phase", ["criteria", "page"])
@pytest.mark.parametrize("transition", ["cooldown", "prune", "unload", "active"])
async def test_history_checks_cooldown_and_retirement_at_transport_admission(
    coordinator_factory, monkeypatch, loopback_sockets, phase, transition
):
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from custom_components.enphase_ev.api_client import dashboard_surface

    coord = coordinator_factory()
    manager = coord.session_history
    day = dt_util.now()
    if phase == "page":
        manager._criteria_checked_mono = time.monotonic()
    queued = asyncio.Event()

    class ObservableLimiter(asyncio.Semaphore):
        async def acquire(self):
            if self.locked():
                queued.set()
            return await super().acquire()

    limiter = ObservableLimiter(1)
    await limiter.acquire()
    monkeypatch.setattr(
        api_common, "_get_enlighten_optional_read_semaphore", lambda: limiter
    )
    monkeypatch.setattr(
        api_common, "_should_limit_enlighten_read_request", lambda *_args: True
    )
    dispatched = []

    async def respond(request):
        dispatched.append(request.method)
        return web.json_response({"data": {"result": [], "hasMore": False}})

    app = web.Application()
    app.router.add_route("*", "/{path:.*}", respond)
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        monkeypatch.setattr(
            dashboard_surface, "BASE_URL", str(server.make_url("/")).rstrip("/")
        )
        monkeypatch.setattr(coord.client, "_s", session)
        async with asyncio.timeout(3):
            reader = asyncio.create_task(
                manager.async_enrich(["EV-A"], day, in_background=False)
            )
            await queued.wait()
            if transition == "cooldown":
                manager._note_service_unavailable(_make_cre(429))
            elif transition == "prune":
                manager.prune(active_serials=[])
            elif transition == "unload":
                coord.mark_runtime_stopped()
                manager.schedule_enrichment(["EV-B"], day)
                assert not manager._enrichment_tasks
                assert (
                    await manager.async_enrich(["EV-B"], day, in_background=False) == {}
                )
                with pytest.raises(asyncio.CancelledError):
                    await manager._async_fetch_sessions_today("EV-B", day_local=day)
            limiter.release()
            result = await reader

    if transition == "active":
        assert dispatched == (["GET", "POST"] if phase == "criteria" else ["POST"])
        assert result == {"EV-A": []}
    else:
        assert not dispatched
        assert result == ({"EV-A": []} if transition == "cooldown" else {})
    assert manager.service_failures == (transition == "cooldown")
    assert not manager._serial_read_scopes


async def test_retired_criteria_response_retains_provider_cooldown_for_other_charger(
    coordinator_factory, monkeypatch, loopback_sockets
):
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from custom_components.enphase_ev.api_client import dashboard_surface

    coord = coordinator_factory()
    manager = coord.session_history
    day = dt_util.now()
    entered, release = asyncio.Event(), asyncio.Event()
    dispatched = []

    async def respond(request):
        dispatched.append(request.method)
        entered.set()
        await release.wait()
        return web.Response(status=429, headers={"Retry-After": "1800"})

    app = web.Application()
    app.router.add_route("*", "/{path:.*}", respond)
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        monkeypatch.setattr(
            dashboard_surface, "BASE_URL", str(server.make_url("/")).rstrip("/")
        )
        monkeypatch.setattr(coord.client, "_s", session)
        async with asyncio.timeout(3):
            batch = asyncio.create_task(
                manager.async_enrich(["EV-A", "EV-B"], day, in_background=False)
            )
            await entered.wait()
            manager.prune(active_serials=["EV-B"])
            release.set()
            assert await batch == {"EV-B": []}

    assert dispatched == ["GET"]
    assert manager.service_failures == 1
    assert manager._service_backoff_until - time.monotonic() == pytest.approx(
        1800, abs=3
    )
    assert manager.cache_key_count == 0


@pytest.mark.parametrize("status", [200, 401, 429])
async def test_retired_history_response_cannot_apply_cookies_or_reauthenticate(
    coordinator_factory, monkeypatch, loopback_sockets, status
):
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from custom_components.enphase_ev.api_client import dashboard_surface

    coord = coordinator_factory()
    manager = coord.session_history
    manager._criteria_checked_mono = time.monotonic()
    reauth = AsyncMock(return_value=False)
    coord.client.set_reauth_callback(reauth)
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def respond(request):
        calls.append(request.method)
        entered.set()
        await release.wait()
        if status == 200:
            response = web.json_response({"data": {"result": [], "hasMore": False}})
        else:
            response = web.Response(
                status=status,
                text="Session history unavailable",
                headers={"Retry-After": "1800"} if status == 429 else {},
            )
        response.set_cookie("retired_history_fixture", "opaque")
        return response

    app = web.Application()
    app.router.add_post("/{path:.*}", respond)
    async with (
        TestServer(app) as server,
        aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as session,
    ):
        monkeypatch.setattr(
            dashboard_surface, "BASE_URL", str(server.make_url("/")).rstrip("/")
        )
        monkeypatch.setattr(coord.client, "_s", session)
        async with asyncio.timeout(5):
            acquisition = asyncio.create_task(
                manager.async_enrich(["EV-A"], dt_util.now(), in_background=False)
            )
            await entered.wait()
            manager.prune(active_serials=["EV-B"])
            release.set()
            assert await acquisition == {}

        assert "retired_history_fixture" not in session.cookie_jar.filter_cookies(
            server.make_url("/")
        )

    assert calls == ["POST"]
    reauth.assert_not_awaited()
    assert not manager.cache_key_count
    assert manager.service_failures == (status == 429)
    if status == 429:
        assert manager.service_last_error == "Session history rate limited"
        assert manager._service_backoff_until - time.monotonic() == pytest.approx(
            1800, abs=3
        )


async def test_history_429_headers_defer_queued_read_without_waiting_for_body(
    coordinator_factory, monkeypatch, loopback_sockets
):
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from custom_components.enphase_ev.api_client import dashboard_surface

    coord = coordinator_factory()
    manager = coord.session_history
    manager._criteria_checked_mono = time.monotonic()
    limiter = asyncio.Semaphore(1)
    monkeypatch.setattr(
        api_common, "_get_enlighten_optional_read_semaphore", lambda: limiter
    )
    monkeypatch.setattr(
        api_common, "_should_limit_enlighten_read_request", lambda *_args: True
    )
    headers_sent, finish_body = asyncio.Event(), asyncio.Event()
    dispatched = []

    async def respond(request):
        dispatched.append(request.path)
        response = web.StreamResponse(status=429, headers={"Retry-After": "1800"})
        await response.prepare(request)
        headers_sent.set()
        await finish_body.wait()
        return response

    app = web.Application()
    app.router.add_post("/{path:.*}", respond)
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        monkeypatch.setattr(
            dashboard_surface, "BASE_URL", str(server.make_url("/")).rstrip("/")
        )
        monkeypatch.setattr(coord.client, "_s", session)
        async with asyncio.timeout(5):
            batch = asyncio.create_task(
                manager.async_enrich(
                    ["EV-A", "EV-B"], dt_util.now(), in_background=False
                )
            )
            try:
                await headers_sent.wait()
                assert await batch == {"EV-A": [], "EV-B": []}
                assert not finish_body.is_set()
            finally:
                finish_body.set()

    assert len(dispatched) == 1
    assert manager.service_failures == 1
    assert manager._service_backoff_until - time.monotonic() == pytest.approx(
        1800, abs=3
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "status"),
    [
        ("settings", 200),
        ("settings", 408),
        ("settings", 429),
        ("settings", 503),
        ("form", 429),
        ("form", 503),
    ],
)
async def test_export_limit_reads_preserve_retry_headers_before_body(
    monkeypatch, loopback_sockets, source, status
):
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from custom_components.enphase_ev.api_client import export_limit_surface

    release = asyncio.Event()

    async def reply(request):
        if status == 200:
            assert await request.json() == {}
            return web.json_response({"data": []})
        response = web.StreamResponse(status=status, headers={"Retry-After": "600"})
        await response.prepare(request)
        await release.wait()
        return response

    app = web.Application()
    app.router.add_post("/service/site-device/api/v1/123/site-device-settings", reply)
    app.router.add_get("/site_pel_settings/123/edit", reply)
    async with (
        TestServer(app) as server,
        aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as session,
    ):
        monkeypatch.setattr(
            export_limit_surface, "BASE_URL", str(server.make_url("/")).rstrip("/")
        )
        client = api.EnphaseEVClient(
            session, "123", "saved", None, cookie_header_session=session
        )
        read = (
            client.async_get_export_limit_settings
            if source == "settings"
            else client.async_get_export_limit_form
        )
        try:
            if status == 200:
                assert await read() == {"data": []}
            else:
                with pytest.raises(aiohttp.ClientResponseError) as error:
                    await asyncio.wait_for(read(), timeout=2)
                assert error.value.status == status
                assert retry_after_delay(error.value) == 600
        finally:
            release.set()


@pytest.mark.parametrize("retire_first", [False, True])
async def test_settings_retry_fences_queued_and_retired_acquisitions(
    monkeypatch, loopback_sockets, retire_first
):
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from custom_components.enphase_ev.api_client import activation_surface

    arrived = asyncio.Event()
    send_headers = asyncio.Event()
    finish_body = asyncio.Event()
    calls = []
    active = True

    async def settings(request):
        calls.append(request.path)
        arrived.set()
        await send_headers.wait()
        response = web.StreamResponse(status=429, headers={"Retry-After": "600"})
        await response.prepare(request)
        await finish_body.wait()
        return response

    app = web.Application()
    app.router.add_get("/systems/123/details", settings)
    async with (
        TestServer(app) as server,
        aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(limit=1),
            cookie_jar=aiohttp.DummyCookieJar(),
            trace_configs=[api_common.guarded_read_trace()],
        ) as session,
    ):
        monkeypatch.setattr(
            activation_surface, "BASE_URL", str(server.make_url("/")).rstrip("/")
        )
        first = api.EnphaseEVClient(session, "123", "fixture", None)
        second = api.EnphaseEVClient(session, "123", "fixture", None)
        deadlines: dict[str, float] = {}
        first.share_activation_retry_deadlines(deadlines)
        second.share_activation_retry_deadlines(deadlines)

        async def begin():
            with api_common.guarded_read_scope(lambda: active):
                return await first.async_prepare_activation_auth(force=True)

        try:
            async with asyncio.timeout(5):
                first_call = asyncio.create_task(begin())
                await arrived.wait()
                queued = asyncio.create_task(second.async_prepare_activation_auth())
                await asyncio.sleep(0)
                active = not retire_first
                send_headers.set()
                expected = (
                    api_common.EnlightenReadSuperseded
                    if retire_first
                    else ActivationSettingsRetryError
                )
                with pytest.raises(expected):
                    await first_call
                assert not await queued
                assert not await second.async_prepare_activation_auth(force=True)
        finally:
            finish_body.set()

    assert calls == ["/systems/123/details"]
    assert deadlines["settings"] > time.monotonic()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "retry_after", "force"),
    [(429, "600", False), (503, "600", True), (503, None, True), (503, "600", False)],
)
async def test_activation_settings_bootstrap_preserves_retry_before_body(
    monkeypatch, loopback_sockets, status, retry_after, force
):
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from custom_components.enphase_ev.api_client import activation_surface

    release = asyncio.Event()
    requests = []

    async def reply(request):
        requests.append(request.method)
        headers = {"Retry-After": retry_after} if retry_after is not None else {}
        response = web.StreamResponse(status=status, headers=headers)
        await response.prepare(request)
        await release.wait()
        return response

    app = web.Application()
    app.router.add_get("/systems/123/details", reply)
    async with (
        TestServer(app) as server,
        aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as session,
    ):
        monkeypatch.setattr(
            activation_surface, "BASE_URL", str(server.make_url("/")).rstrip("/")
        )
        client = api.EnphaseEVClient(
            session, "123", "saved", None, cookie_header_session=session
        )
        try:
            prepare = client.async_prepare_activation_auth(force=force)
            if status != 429 and (not force or retry_after is None):
                assert await asyncio.wait_for(prepare, timeout=2) is False
            else:
                with pytest.raises(aiohttp.ClientResponseError) as error:
                    await asyncio.wait_for(prepare, timeout=2)
                assert error.value.status == status
                assert retry_after_delay(error.value) == 600
            if retry_after:
                assert not await client.async_prepare_activation_auth()
                assert not await client.async_prepare_activation_auth(force=True)
                assert requests == ["GET"]
        finally:
            release.set()
