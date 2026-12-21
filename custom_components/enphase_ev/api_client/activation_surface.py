"""Activation surface for the stable Enphase client facade."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from contextlib import nullcontext
from datetime import datetime, timezone
import math
import time
from typing import TYPE_CHECKING, Any, Callable

import aiohttp
from homeassistant.exceptions import ConfigEntryAuthFailed
from yarl import URL

from ..api_models import GridProfileApplyAcknowledgement
from ..cloud_retry import retry_after_delay, retry_after_seconds, transient_read_error
from ..const import (
    ACTIVATION_REFERENCE_DATA_URL,
    BASE_URL,
)
from ..log_redaction import (
    redact_site_id,
    redact_text,
)
from .errors import (
    ActivationAccessDenied,
    ActivationReadDeferred,
    ActivationSessionExpired,
    ActivationSettingsRetryError,
    ActivationWriteOutcomeUnknown,
    EnphaseLoginWallUnauthorized,
    EnlightenReadSuperseded,
    HttpUnauthorized,
    InvalidPayloadError,
    OptionalEndpointUnavailable,
    UnclassifiedForbiddenResponse,
    Unauthorized,
    make_response_error,
)
from .request_surface import (
    is_forbidden_login_page,
    is_login_redirect,
    is_retry_response_login_page,
)

if TYPE_CHECKING:
    from ..api import EnphaseEVClient

from .common import (
    _LOGGER,
    JsonDict,
    _activation_context_from_settings_html,
    _activation_grid_profiles_from_settings_html,
    _cookie_header_from_map,
    _cookie_map_from_header,
    _decode_jwt_exp,
    check_enlighten_read_current,
    guarded_read_allows_reauth,
    narrow_read_scope,
    observe_read_response,
)


def _activation_reference_headers(self: EnphaseEVClient) -> dict[str, str | None]:
    """Send only the Activation token to the cross-origin reference-data API."""

    token = self._activation_auth_token()
    if token is None or token != self._activation_token:
        raise OptionalEndpointUnavailable("Activation reference token unavailable")
    return {
        "Accept": "application/json, text/plain, */*",
        "Authorization": None,
        "Cookie": None,
        "e-auth-token": None,
        "enlm-token": token,
        "Origin": BASE_URL,
        "Referer": f"{BASE_URL}/",
        "X-CSRF-Token": None,
        "X-Requested-With": None,
    }


def _activation_headers(
    self: EnphaseEVClient, *, write: bool = False
) -> dict[str, str | None]:
    """Return cloud Activation API headers."""

    token = self._activation_auth_token()
    referer = self._activation_referer or (
        f"{BASE_URL}/app/activation_ui/?system_id={self._site}"
    )
    headers: dict[str, str | None] = {
        "Accept": "application/json, text/plain, */*",
        "Authorization": f"Bearer {token}" if token else None,
        "Cookie": self._activation_cookie(token),
        "Referer": referer,
        "X-Requested-With": None,
        "e-auth-token": None,
    }
    if write:
        headers["Content-Type"] = "application/json"
        headers["Origin"] = str(URL(referer).origin())
    return headers


def _activation_auth_token(self: EnphaseEVClient) -> str | None:
    """Return the settings-page Activation token, with stored-auth fallback."""

    token = self._activation_token
    if token:
        expires_at = _decode_jwt_exp(token)
        if (
            expires_at is None
            or expires_at > int(datetime.now(timezone.utc).timestamp()) + 60
        ):
            return token
        self._clear_activation_auth_context()
    return self._battery_config_single_auth_token()


def _activation_cookie(self: EnphaseEVClient, token: str | None) -> str | None:
    """Return session cookies with the Activation Manager token synchronized."""

    cookies = _cookie_map_from_header(self._cookie)
    if token and token == self._activation_token:
        cookies["enlighten_manager_token_production"] = token
    return _cookie_header_from_map(cookies) or None


async def async_prepare_activation_auth(
    self: EnphaseEVClient, *, force: bool = False, propagate_transient: bool = False
) -> bool:
    """Bootstrap the same Activation JWT embedded by the Enlighten settings UI."""

    cached_token = self._activation_token
    has_cached_auth = bool(
        cached_token and self._activation_auth_token() == cached_token
    )

    def deferred_auth() -> bool:
        if propagate_transient and not has_cached_auth:
            remaining = (
                self._activation_read_retry_until.get("settings", 0.0)
                - time.monotonic()
            )
            deferred = ActivationReadDeferred(
                "Activation settings are waiting to retry"
            )
            deferred.retry_after = str(math.ceil(max(0.0, remaining)))
            raise deferred
        return has_cached_auth

    if has_cached_auth and not force:
        return True
    if time.monotonic() < self._activation_read_retry_until.get("settings", 0.0):
        return deferred_auth()
    self._activation_settings_grid_profiles = []
    url = f"{BASE_URL}/systems/{self._site}/details"
    try:
        for _ in range(2):
            credential_revision = self.credential_revision
            try:
                with narrow_read_scope(
                    lambda: credential_revision == self.credential_revision
                ):
                    payload = await _with_activation_read_retry(
                        self,
                        url,
                        "settings",
                        lambda: self._text(
                            "GET",
                            url,
                            use_cookie_header_only=True,
                            mark_payload_success=False,
                            check_forbidden_login=True,
                            reject_statuses_from_headers=range(400, 600),
                            headers={
                                "Accept": "text/html,application/xhtml+xml",
                                "Referer": f"{BASE_URL}/systems/{self._site}",
                                "X-Requested-With": None,
                            },
                        ),
                    )
                    check_enlighten_read_current()
            except EnlightenReadSuperseded:
                check_enlighten_read_current()
                continue
            break
        else:
            return False
    except ActivationReadDeferred:
        return deferred_auth()
    except (
        aiohttp.ClientError,
        asyncio.TimeoutError,
        EnphaseLoginWallUnauthorized,
        Unauthorized,
        ConfigEntryAuthFailed,
    ) as err:
        check_enlighten_read_current()
        if credential_revision != self.credential_revision:
            return False
        delay = retry_after_delay(err)
        if delay and isinstance(err, (Unauthorized, ConfigEntryAuthFailed)):
            deadlines = self._activation_read_retry_until
            deadlines["settings"] = max(
                deadlines.get("settings", 0.0), time.monotonic() + delay
            )
        if isinstance(err, (Unauthorized, ConfigEntryAuthFailed)) or (
            isinstance(err, aiohttp.ClientResponseError) and err.status == 401
        ):
            self._clear_activation_auth_context()
            raise ActivationSessionExpired(
                "Enlighten session requires reauthentication"
            ) from err
        if (
            isinstance(err, aiohttp.ClientResponseError)
            and err.status == 403
            and not isinstance(err, UnclassifiedForbiddenResponse)
        ):
            raise ActivationAccessDenied("Activation access denied") from err
        if isinstance(err, aiohttp.ClientResponseError) and (
            err.status == 429 or (force and 500 <= err.status < 600 and delay)
        ):
            raise ActivationSettingsRetryError(err) from err
        if propagate_transient and transient_read_error(err):
            raise
        _LOGGER.debug(
            "Activation auth bootstrap unavailable for site %s: %s",
            redact_site_id(self._site),
            redact_text(err, site_ids=(self._site,)),
        )
        return False
    self._activation_settings_grid_profiles = (
        _activation_grid_profiles_from_settings_html(payload)
    )
    context = _activation_context_from_settings_html(payload)
    if context is None:
        _LOGGER.debug(
            "Activation UI token was not present in settings for site %s",
            redact_site_id(self._site),
        )
        return False
    if context != (self._activation_token, self._activation_referer):
        self._activation_token, self._activation_referer = context
        self.activation_auth_revision += 1
    return True


async def _read_activation_status(response: aiohttp.ClientResponse) -> None:
    """Keep access and retry headers available even when the body stalls."""
    if await is_forbidden_login_page(response):
        raise EnphaseLoginWallUnauthorized(
            endpoint=None, request_label="Activation", status=403
        ) from HttpUnauthorized(retry_after=response.headers.get("Retry-After"))
    if response.status >= 400:
        raise make_response_error(response, None)


async def _refresh_activation_read_auth(self: EnphaseEVClient) -> None:
    """Refresh the JWT once, keeping stored auth when Settings denies access."""
    check_enlighten_read_current()
    self._clear_activation_auth_context()
    try:
        await self.async_prepare_activation_auth(force=True)
    except ActivationSessionExpired:
        raise
    except (ActivationAccessDenied, ActivationSettingsRetryError):
        # The catalog and legacy reads decide access independently of Settings.
        pass


async def _activation_payload(
    self: EnphaseEVClient,
    method: str,
    url: str,
    *,
    headers: dict[str, str | None] | Callable[[], dict[str, str | None]],
    refresh_auth: bool = True,
    refresh_without_token: bool = False,
    **kwargs: Any,
) -> object:
    """Return Activation JSON, mapping denied access to optional unavailable."""

    auth_retry_attempted = False
    method = method.upper()
    # The Activation POST only queries the Grid Profile catalog.
    is_read = method in {"GET", "HEAD", "POST"}
    can_refresh_auth = is_read and refresh_auth and guarded_read_allows_reauth()
    kwargs.setdefault("raise_for_status", _read_activation_status)
    kwargs.setdefault("strict_login_html", True)
    while True:
        request_headers = headers() if callable(headers) else headers
        auth_revision = self.activation_auth_revision
        authorization_scope = (
            narrow_read_scope(lambda: self.activation_auth_revision == auth_revision)
            if is_read
            else nullcontext()
        )
        try:
            with authorization_scope:
                try:
                    payload = await self._json(
                        method,
                        url,
                        headers=request_headers,
                        allow_reauth=False,
                        use_cookie_header_only=True,
                        **kwargs,
                    )
                except Exception:
                    check_enlighten_read_current()
                    raise
                check_enlighten_read_current()
                return payload
        except EnphaseLoginWallUnauthorized as err:
            if (
                can_refresh_auth
                and not auth_retry_attempted
                and not retry_after_delay(err)
            ):
                auth_retry_attempted = True
                await _refresh_activation_read_auth(self)
                continue
            raise ActivationSessionExpired("Activation login wall") from err
        except Unauthorized as err:
            if (
                can_refresh_auth
                and not auth_retry_attempted
                and (self._activation_token is not None or refresh_without_token)
                and not retry_after_delay(err)
            ):
                auth_retry_attempted = True
                await _refresh_activation_read_auth(self)
                continue
            if method in {"POST", "PUT"}:
                raise ActivationSessionExpired("Activation session expired") from err
            raise ActivationAccessDenied("Activation access denied") from err
        except InvalidPayloadError as err:
            raise OptionalEndpointUnavailable("Activation payload unavailable") from err
        except aiohttp.ClientResponseError as err:
            if isinstance(err, UnclassifiedForbiddenResponse):
                raise
            if (
                can_refresh_auth
                and err.status in {401, 403}
                and not auth_retry_attempted
                and (self._activation_token is not None or refresh_without_token)
                and not retry_after_delay(err)
            ):
                auth_retry_attempted = True
                await _refresh_activation_read_auth(self)
                continue
            if err.status == 401 and method in {"POST", "PUT"}:
                raise ActivationSessionExpired("Activation session expired") from err
            if err.status in {401, 403, 404}:
                raise ActivationAccessDenied("Activation access denied") from err
            raise


async def _activation_json(
    self: EnphaseEVClient,
    method: str,
    url: str,
    *,
    headers: dict[str, str | None] | Callable[[], dict[str, str | None]],
    retry_family: str,
    **kwargs: Any,
) -> JsonDict:
    """Return Activation object JSON."""

    result = await _activation_read_payload(
        self, method, url, headers=headers, retry_family=retry_family, **kwargs
    )
    if not isinstance(result, dict):
        raise OptionalEndpointUnavailable("Activation payload was not an object")
    return result


async def async_get_activation_reference_data(self: EnphaseEVClient) -> JsonDict:
    """Return Activation country/region reference data."""

    return await self._activation_json(
        "GET",
        ACTIVATION_REFERENCE_DATA_URL,
        headers=self._activation_reference_headers,
        retry_family="reference",
        refresh_auth=False,
        allow_redirects=False,
    )


async def _activation_read_payload(
    client: EnphaseEVClient,
    method: str,
    url: str,
    *,
    headers: dict[str, str | None] | Callable[[], dict[str, str | None]],
    retry_family: str,
    **kwargs: Any,
) -> object:
    return await _with_activation_read_retry(
        client,
        url,
        retry_family,
        lambda: client._activation_payload(method, url, headers=headers, **kwargs),
    )


async def _with_activation_read_retry[ResponseT](
    client: EnphaseEVClient,
    url: str,
    retry_family: str,
    fetch: Callable[[], Awaitable[ResponseT]],
) -> ResponseT:
    """Keep matching retry headers even if the read becomes obsolete."""
    deadlines = client._activation_read_retry_until

    def can_dispatch() -> bool:
        return time.monotonic() >= deadlines.get(retry_family, 0.0)

    if not can_dispatch():
        raise ActivationReadDeferred("Activation reads are waiting to retry")
    endpoint = URL(url)
    observed_retry = False

    def record_delay(delay: float) -> None:
        nonlocal observed_retry
        observed_retry = True
        deadlines[retry_family] = max(
            deadlines.get(retry_family, 0.0), time.monotonic() + delay
        )

    def observe_headers(response: aiohttp.ClientResponse) -> None:
        if (
            response.status >= 400
            and response.url.origin() == endpoint.origin()
            and response.url.path == endpoint.path
        ):
            if delay := retry_after_seconds(response.headers.get("Retry-After")):
                record_delay(delay)

    try:
        with (
            observe_read_response(observe_headers),
            narrow_read_scope(can_dispatch=can_dispatch),
        ):
            return await fetch()
    except (aiohttp.ClientError, OptionalEndpointUnavailable) as err:
        check_enlighten_read_current()
        if not observed_retry and (delay := retry_after_delay(err)):
            record_delay(delay)
        raise


async def async_get_activation_record(self: EnphaseEVClient) -> JsonDict:
    """Return the cloud Activation record for this site."""

    url = (
        f"{BASE_URL}/service/activation_backend/api/gateway/v4/"
        f"activations/{self._site}"
    )
    return await self._activation_json(
        "GET",
        url,
        params={"expand": "owner,host"},
        headers=self._activation_headers,
        retry_family="legacy",
    )


async def async_get_activation_device_list(self: EnphaseEVClient) -> JsonDict:
    """Return Activation device inventory and current grid-profile status."""

    url = (
        f"{BASE_URL}/service/activation_backend/api/gateway/v4/"
        f"systems/{self._site}/devices/list"
    )
    result = await _activation_read_payload(
        self,
        "GET",
        url,
        headers=self._activation_headers,
        retry_family="legacy",
        refresh_without_token=True,
    )
    if isinstance(result, dict):
        return result
    if isinstance(result, list):
        return {"devices": result}
    raise OptionalEndpointUnavailable("Activation payload was not an object")


async def async_get_grid_profiles_filtered(
    self: EnphaseEVClient,
    *,
    country: str,
    state: str,
    commonly_used: bool = True,
) -> JsonDict:
    """Return grid profiles for a country/region from Activation."""

    url = (
        f"{BASE_URL}/service/activation_backend_ms/api/v4/"
        f"systems/{self._site}/grid_profiles_filtered"
    )

    def catalog_headers() -> dict[str, str | None]:
        headers = self._activation_headers(write=True)
        headers["Origin"] = BASE_URL
        return headers

    return await self._activation_json(
        "POST",
        url,
        json={
            "commonly_used": bool(commonly_used),
            "country": country,
            "state": state,
        },
        headers=catalog_headers,
        retry_family="catalog",
        allow_redirects=False,
    )


async def async_apply_grid_profile(
    self: EnphaseEVClient,
    *,
    gateway_serial: str,
    part_num: str | None,
    ensemble_envoy: bool,
    profile_id: str,
    before_write: Callable[[], None] | None = None,
) -> JsonDict | GridProfileApplyAcknowledgement:
    """Apply a cloud Activation grid profile to a Gateway."""

    url = (
        f"{BASE_URL}/service/activation_backend/api/gateway/v4/"
        f"systems/{self._site}/envoys"
    )
    envoy_payload: dict[str, object] = {
        "grid_profile_id": profile_id,
        "serial_num": gateway_serial,
        "ensemble_envoy": ensemble_envoy,
    }
    if part_num:
        envoy_payload["part_num"] = part_num
    acknowledged = False
    response_received = False
    retry_delay: float | None = None

    async def check_response(response: aiohttp.ClientResponse) -> None:
        nonlocal acknowledged, response_received, retry_delay
        response_received = True
        if 300 <= response.status < 400:
            if is_login_redirect(
                response.status, response.headers.get("Location"), url
            ):
                raise ActivationSessionExpired(
                    "Activation login redirect"
                ) from HttpUnauthorized(retry_after=response.headers.get("Retry-After"))
            raise ActivationWriteOutcomeUnknown(
                "Activation apply redirected"
            ) from make_response_error(response, None)
        await _read_activation_status(response)
        success = 200 <= response.status < 300
        no_body = response.status in {204, 205}
        acknowledged = success and (
            no_body
            or response.content_type not in {"text/html", "application/xhtml+xml"}
        )
        retry_after = response.headers.get("Retry-After")
        retry_delay = retry_after_seconds(retry_after)
        if success and retry_delay:
            if not no_body and await is_retry_response_login_page(response):
                raise EnphaseLoginWallUnauthorized(
                    endpoint=None, request_label="Activation", status=response.status
                ) from HttpUnauthorized(retry_after=retry_after)
            raise make_response_error(response, None)

    try:
        result = await self._activation_payload(
            "PUT",
            url,
            json=[envoy_payload],
            headers=lambda: self._activation_headers(write=True),
            allow_empty_success=True,
            allow_redirects=False,
            allow_replay=False,
            raise_for_status=check_response,
            on_dispatch=before_write,
        )
    except OptionalEndpointUnavailable as err:
        cause = err.__cause__
        if (
            isinstance(cause, InvalidPayloadError)
            and cause.status is not None
            and 200 <= cause.status < 300
        ):
            if acknowledged:
                return {}
            raise ActivationWriteOutcomeUnknown(
                "Activation apply returned an unrecognized response"
            ) from err
        raise
    except (aiohttp.ClientPayloadError, TimeoutError, asyncio.CancelledError):
        if not acknowledged or retry_delay:
            raise
        return {}
    except aiohttp.ClientResponseError as err:
        if 200 <= err.status < 300 and retry_delay:
            if acknowledged:
                return GridProfileApplyAcknowledgement(retry_after_s=retry_delay)
            raise ActivationWriteOutcomeUnknown(
                "Activation apply requested delayed confirmation"
            ) from err
        raise
    if response_received and not acknowledged:
        raise ActivationWriteOutcomeUnknown(
            "Activation apply returned an unrecognized response"
        )
    if isinstance(result, dict):
        return result
    if isinstance(result, list):
        return {"envoys": result}
    if acknowledged:
        return {}
    raise ActivationWriteOutcomeUnknown("Activation payload was not an object")
