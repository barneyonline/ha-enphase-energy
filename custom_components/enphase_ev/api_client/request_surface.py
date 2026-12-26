"""Request surface for the stable Enphase client facade."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from time import monotonic
from typing import TYPE_CHECKING, Any, cast

import aiohttp
from yarl import URL

from ..api_models import (
    TextResponse,
)
from ..cloud_retry import retry_after_seconds
from ..const import BASE_URL, HEMS_API_BASE_URL
from ..log_redaction import (
    redact_site_id,
    redact_text,
)
from ..request_metrics import record_request_attempt
from .header_surface import hems_retry_headers
from .vpp_auth import select_vpp_fallback
from .errors import (
    EnphaseLoginWallUnauthorized,
    EnlightenReadSuperseded,
    InvalidPayloadError,
    PayloadRetry,
    HttpUnauthorized,
    UnclassifiedForbiddenResponse,
    _interpret_start_error,
    _is_enphase_login_wall,
    _is_scheduler_charging_mode_endpoint,
    _scheduler_error_context_from_text,
    make_response_error,
)

if TYPE_CHECKING:
    from ..api import EnphaseEVClient

from .common import (
    authorize_write_headers,
    _LOGGER,
    _cookie_names_from_header,
    _enlighten_reauth_read_scope,
    _payload_preview_and_hash,
    _redact_debug_json_body,
    _request_failure_debug_family,
    _request_label,
    _timed_enlighten_read_request_guard,
    _timed_response_context,
    _timed_response_json,
    _timed_response_text,
    check_enlighten_read_admission,
    check_enlighten_read_current,
    check_guarded_read_response,
    evse_write_authorizer,
    guarded_read_allows_reauth,
    has_guarded_read_scope,
)


@dataclass(slots=True)
class _JsonRequestPhase:
    awaiting_headers: bool = False
    retry_after: str | None = None


@asynccontextmanager
async def _request_deadline(seconds: float) -> AsyncIterator[None]:
    """Keep response headers observed before the request deadline expired."""
    try:
        async with asyncio.timeout(seconds):
            yield
    except TimeoutError as err:
        cancellation = err.__cause__
        if not isinstance(cancellation, asyncio.CancelledError) or not isinstance(
            response := cancellation.__cause__, aiohttp.ClientResponseError
        ):
            raise
    else:
        return
    raise response


@asynccontextmanager
async def _json_request_deadline(seconds: float) -> AsyncIterator[_JsonRequestPhase]:
    """Identify transport failures while waiting for an HTTP response."""

    phase = _JsonRequestPhase()
    try:
        async with _request_deadline(seconds):
            yield phase
    except (
        aiohttp.ClientConnectionError,
        aiohttp.ClientPayloadError,
        TimeoutError,
    ) as err:
        if phase.retry_after:
            setattr(err, "retry_after", phase.retry_after)
        # The same timeout can expire in the local queue, while awaiting
        # headers, or while reading the body or refreshing credentials.
        if phase.awaiting_headers and not isinstance(
            err,
            (
                aiohttp.ClientSSLError,
                aiohttp.ServerFingerprintMismatch,
                aiohttp.ClientPayloadError,
            ),
        ):
            setattr(err, "enphase_unreachable", True)
        raise


def _mark_payload_healthy(self: EnphaseEVClient, endpoint: str | None) -> None:
    """Log endpoint recovery once after a prior invalid payload."""

    endpoint_key = str(endpoint or "").strip() or "<unknown>"
    previous = self._payload_failure_log_state.pop(endpoint_key, None)
    if previous is None:
        return
    endpoint_safe = redact_text(endpoint_key, site_ids=(self._site,))
    _LOGGER.info(
        "Payload recovered for site %s endpoint %s",
        redact_site_id(self._site),
        endpoint_safe,
    )


def _log_invalid_payload(self: EnphaseEVClient, err: InvalidPayloadError) -> None:
    """Log invalid payload details once per endpoint failure transition."""

    signature = err.signature
    endpoint_key = str(signature.endpoint or "").strip() or "<unknown>"
    previous = self._payload_failure_log_state.get(endpoint_key)
    self._payload_failure_log_state[endpoint_key] = signature
    if previous is not None:
        return
    endpoint_safe = redact_text(endpoint_key, site_ids=(self._site,))
    _LOGGER.warning(
        "Invalid payload for site %s endpoint %s "
        "(status=%s, content_type=%s, failure_kind=%s, decode_error=%s, "
        "body_length=%s, body_sha256=%s, preview=%s)",
        redact_site_id(self._site),
        endpoint_safe,
        signature.status,
        signature.content_type or "<missing>",
        signature.failure_kind or "<unknown>",
        signature.decode_error or "<none>",
        signature.body_length,
        signature.body_sha256 or "<none>",
        signature.body_preview_redacted or "<empty>",
    )


def _invalid_payload_error(
    self: EnphaseEVClient,
    *,
    endpoint: str | None,
    summary: str | None = None,
    status: int | None = None,
    content_type: str | None = None,
    failure_kind: str,
    decode_error: str | None = None,
    payload: object = None,
    log_warning: bool = True,
    retry_after: str | None = None,
) -> InvalidPayloadError:
    """Build and log a structured invalid payload error."""

    body_length, body_sha256, body_preview = _payload_preview_and_hash(
        payload,
        site_ids=(self._site,),
    )
    err = InvalidPayloadError(
        summary or "",
        status=status,
        content_type=content_type,
        endpoint=endpoint,
        failure_kind=failure_kind,
        decode_error=decode_error,
        body_length=body_length,
        body_sha256=body_sha256,
        body_preview_redacted=body_preview,
    )
    err.retry_after = retry_after
    if log_warning:
        self._log_invalid_payload(err)
    return err


def _login_wall_unauthorized(
    self: EnphaseEVClient,
    *,
    endpoint: str | None,
    request_label: str,
    status: int | None,
    content_type: str | None,
    payload: object,
) -> EnphaseLoginWallUnauthorized:
    """Build a structured unauthorized error for Enlighten login-wall responses."""

    _, _, body_preview = _payload_preview_and_hash(payload, site_ids=(self._site,))
    return EnphaseLoginWallUnauthorized(
        endpoint=endpoint,
        request_label=request_label,
        status=status,
        content_type=content_type,
        body_preview_redacted=body_preview,
    )


async def _json(
    self: EnphaseEVClient,
    method: str,
    url: str,
    *,
    mark_payload_success: bool = True,
    log_invalid_payload: bool = True,
    retry_after_from_headers: bool = False,
    payload_retry: PayloadRetry | None = None,
    **kwargs: Any,
) -> Any:
    """Perform an HTTP request returning JSON with sane header handling.

    Accepts optional ``headers`` in kwargs which will be merged with the
    default headers for this client, allowing call-sites to add/override
    fields (e.g. Authorization) without causing duplicate parameter errors.
    Header values explicitly set to ``None`` are removed from the merged
    request headers, which allows per-request suppression of defaults such
    as ``e-auth-token``.
    ``headers`` may also be a zero-argument callable so retries can rebuild
    auth-sensitive headers after a successful reauthentication callback.
    ``allow_empty_success`` accepts an empty body after a successful status while
    preserving normal JSON validation for non-empty responses.
    ``retry_after_from_headers`` surfaces a valid error retry delay without
    waiting for the body. Charging commands also surface a bare 429 immediately.
    """
    extra_headers = kwargs.pop("headers", None)
    use_cookie_header_only = kwargs.pop("use_cookie_header_only", False)
    debug_auth_source = kwargs.pop("debug_auth_source", None)
    debug_battery_attempt_id = kwargs.pop("debug_battery_attempt_id", None)
    debug_battery_attempt_changes = kwargs.pop(
        "debug_battery_attempt_changes",
        None,
    )
    redaction_identifiers = kwargs.pop("redaction_identifiers", None)
    sensitive_response = bool(kwargs.pop("sensitive_response", False))
    allow_replay = bool(kwargs.pop("allow_replay", True))
    check_forbidden_login = bool(kwargs.pop("check_forbidden_login", False))
    strict_login_html = bool(kwargs.pop("strict_login_html", False))
    on_dispatch = kwargs.pop("on_dispatch", None)
    allow_reauth = (
        bool(kwargs.pop("allow_reauth", True))
        and allow_replay
        and guarded_read_allows_reauth()
    )
    allow_empty_success = bool(kwargs.pop("allow_empty_success", False))
    vpp_token_fallback = bool(kwargs.pop("vpp_token_fallback", False))
    hems_token_fallback = bool(kwargs.pop("hems_token_fallback", False))
    credential_revision = self.credential_revision if hems_token_fallback else None
    rejected_hems_auth: tuple[str | None, int] | None = None
    attempt = 0
    request_label = _request_label(method, url)
    safe_request_label = redact_text(
        request_label,
        site_ids=(self._site,),
        identifiers=redaction_identifiers,
        max_length=256,
    )
    endpoint = ""
    try:
        endpoint = URL(url).path
    except Exception:  # noqa: BLE001 - defensive URL parsing
        endpoint = ""
    if on_dispatch is None:
        on_dispatch = evse_write_authorizer(method, endpoint)
    while True:
        base_headers = dict(self._h)
        if callable(extra_headers):
            attempt_headers = extra_headers()
            if inspect.isawaitable(attempt_headers):
                attempt_headers = await attempt_headers
        else:
            attempt_headers = extra_headers
        if isinstance(attempt_headers, dict):
            base_headers = self._merge_request_headers(base_headers, attempt_headers)

        async with _json_request_deadline(self._timeout) as phase:
            async with _timed_enlighten_read_request_guard(method, url):
                async with self._request_session(
                    cookie_header_only=use_cookie_header_only,
                    **({"guarded_write": True} if on_dispatch is not None else {}),
                ) as request_session:
                    check_enlighten_read_admission()
                    if rejected_hems_auth is not None:
                        # Recheck expiry and credential revision after response cleanup
                        # and any wait for read admission, immediately before dispatch.
                        alternate = hems_retry_headers(self, *rejected_hems_auth)
                        if alternate is None:
                            raise HttpUnauthorized()
                        base_headers = alternate
                    request_kwargs = kwargs
                    if on_dispatch is not None:
                        if isinstance(
                            request_session, aiohttp.ClientSession
                        ) and not any(
                            authorize_write_headers in trace.on_request_headers_sent
                            for trace in request_session.trace_configs
                        ):
                            raise RuntimeError(
                                "Guarded write requires the request trace"
                            )
                        request_kwargs = {**kwargs, "trace_request_ctx": on_dispatch}
                    if not allow_replay:
                        request_kwargs = {
                            **request_kwargs,
                            "middlewares": (
                                *_request_middlewares(
                                    request_session, request_kwargs.get("middlewares")
                                ),
                                _single_attempt_middleware(),
                            ),
                        }
                    request_kwargs = _guarded_read_request_kwargs(
                        request_session, request_kwargs
                    )
                    self.request_attempts.append(monotonic())
                    self._request_count += 1
                    record_request_attempt()
                    phase.awaiting_headers = True
                    async with _timed_response_context(
                        request_session.request(
                            method, url, headers=base_headers, **request_kwargs
                        )
                    ) as r:
                        phase.awaiting_headers = False
                        check_enlighten_read_current()
                        try:
                            retry_after = r.headers.get("Retry-After")
                        except (
                            Exception
                        ):  # noqa: BLE001 - tolerate unavailable response headers
                            retry_after = None
                        if r.status == 401 or (
                            check_forbidden_login and await is_forbidden_login_page(r)
                        ):
                            check_enlighten_read_current()
                            self._last_unauthorized_request = safe_request_label
                            hems_api_endpoint = self._is_hems_api_endpoint(
                                endpoint or None
                            )
                            reauth_allowed = (
                                allow_reauth
                                and not hems_api_endpoint
                                and not (
                                    (check_forbidden_login or retry_after_from_headers)
                                    and retry_after_seconds(retry_after)
                                )
                            )
                            if not reauth_allowed:
                                _LOGGER.debug(
                                    "Received 401 for %s with stored-credential refresh disabled for this endpoint family",
                                    safe_request_label,
                                )
                            elif self._reauth_cb and attempt == 0:
                                _LOGGER.debug(
                                    "Received 401 for %s; attempting stored-credential refresh",
                                    safe_request_label,
                                )
                                attempt += 1
                                with _enlighten_reauth_read_scope():
                                    reauth_ok = await self._reauth_cb()
                                check_enlighten_read_current()
                                if reauth_ok:
                                    _LOGGER.debug(
                                        "Stored-credential refresh succeeded for %s; retrying request",
                                        safe_request_label,
                                    )
                                    continue
                                _LOGGER.debug(
                                    "Stored-credential refresh failed for %s",
                                    safe_request_label,
                                )
                            else:
                                _LOGGER.debug(
                                    "Received 401 for %s with no stored-credential refresh available",
                                    safe_request_label,
                                )
                            can_retry_with_alternate = (
                                not allow_reauth
                                and attempt == 0
                                and retry_after is None
                            )
                            if (
                                credential_revision is not None
                                and can_retry_with_alternate
                                and r.status == 401
                                and url.startswith(HEMS_API_BASE_URL)
                                and method == "GET"
                                and allow_replay
                            ):
                                rejected_hems_auth = (
                                    base_headers.get("Authorization"),
                                    credential_revision,
                                )
                                extra_headers = None
                                attempt += 1
                                continue
                            if vpp_token_fallback and can_retry_with_alternate:
                                diagnostics = dict(
                                    self._vpp_credential_diagnostics or {}
                                )
                                token = select_vpp_fallback(
                                    self._bearer(),
                                    self._eauth,
                                    getattr(self._s, "cookie_jar", None),
                                    rejected_token=base_headers.get("Authorization"),
                                    ignored_live_token=self._vpp_ignored_live_token,
                                    diagnostics=diagnostics,
                                )
                                if token is not None:
                                    self._vpp_credential_diagnostics = diagnostics
                                    # Freeze the isolated header profile for this one retry.
                                    extra_headers = {
                                        **dict(attempt_headers),
                                        "Authorization": token,
                                    }
                                    attempt += 1
                                    continue
                            raise HttpUnauthorized(retry_after=retry_after)
                        if payload_retry is not None:
                            phase.retry_after = payload_retry.retry_after = retry_after
                        if r.status in (204, 205):
                            if mark_payload_success:
                                self._mark_payload_healthy(endpoint or None)
                            return {}
                        if r.status >= 400:
                            if retry_after_from_headers and (
                                (
                                    r.status == 429
                                    and endpoint.endswith(
                                        ("/start_charging", "/stop_charging")
                                    )
                                )
                                or retry_after_seconds(retry_after) is not None
                            ):
                                raise make_response_error(r, None)
                            if (
                                on_dispatch is not None
                                and not allow_replay
                                and r.status < 500
                            ):
                                # A guarded write's rejection is definitive at the headers.
                                raise make_response_error(r, None)
                            body_text: str | None = None
                            try:
                                body_text = await _timed_response_text(r)
                            except (
                                Exception
                            ):  # noqa: BLE001 - fall back to generic message
                                body_text = None
                            check_enlighten_read_current()
                            response_error = make_response_error(
                                r, None if sensitive_response else body_text
                            )
                            message = response_error.message
                            family = _request_failure_debug_family(
                                method,
                                endpoint or url,
                            )
                            if family is not None:
                                params = kwargs.get("params")
                                if isinstance(params, dict):
                                    params_summary: object = _redact_debug_json_body(
                                        params,
                                        site_ids=(self._site,),
                                    )
                                elif params is None:
                                    params_summary = None
                                else:
                                    params_summary = redact_text(
                                        params,
                                        site_ids=(self._site,),
                                        max_length=256,
                                    )
                                payload_summary: object = None
                                json_payload = kwargs.get("json")
                                data_payload = kwargs.get("data")
                                if isinstance(json_payload, dict):
                                    payload_summary = {
                                        "scheduleType": json_payload.get(
                                            "scheduleType"
                                        ),
                                        "json_keys": sorted(
                                            str(key) for key in json_payload.keys()
                                        ),
                                    }
                                elif isinstance(json_payload, list):
                                    key_union: set[str] = set()
                                    for item in json_payload:
                                        if isinstance(item, dict):
                                            key_union.update(
                                                str(key) for key in item.keys()
                                            )
                                    payload_summary = {
                                        "json_item_count": len(json_payload),
                                        "json_keys": sorted(key_union),
                                    }
                                elif isinstance(data_payload, dict):
                                    payload_summary = {
                                        "data_keys": sorted(
                                            str(key) for key in data_payload.keys()
                                        )
                                    }
                                header_flags = self._battery_config_header_debug_flags(
                                    base_headers,
                                    auth_source_override=debug_auth_source,
                                )
                                _LOGGER.debug(
                                    "%s failed for %s: status=%s params=%s payload=%s "
                                    "attempt_id=%s attempt_changes=%s header_flags=%s "
                                    "cookie_names=%s headers=%s response=%s",
                                    family,
                                    safe_request_label,
                                    r.status,
                                    params_summary,
                                    payload_summary,
                                    debug_battery_attempt_id,
                                    debug_battery_attempt_changes,
                                    header_flags,
                                    _cookie_names_from_header(
                                        base_headers.get("Cookie")
                                    ),
                                    self._redact_headers(base_headers),
                                    redact_text(
                                        (
                                            message
                                            if sensitive_response
                                            else body_text or message
                                        ),
                                        site_ids=(self._site,),
                                        max_length=256,
                                    ),
                                )
                            setattr(
                                response_error,
                                "enphase_routing_not_found",
                                (
                                    r.status == 404
                                    and self._is_routing_not_found(body_text)
                                ),
                            )
                            setattr(
                                response_error,
                                "enphase_invalid_charge_level",
                                (
                                    r.status == 500
                                    and self._is_invalid_charge_level_error(body_text)
                                ),
                            )
                            if r.status == 400 and endpoint.endswith("/start_charging"):
                                # Preserve only the known outcome before discarding the body.
                                setattr(
                                    response_error,
                                    "enphase_start_result",
                                    _interpret_start_error(body_text or ""),
                                )
                            if _is_scheduler_charging_mode_endpoint(endpoint):
                                code, display = _scheduler_error_context_from_text(
                                    body_text
                                )
                                if code or display:
                                    setattr(
                                        response_error,
                                        "enphase_scheduler_error",
                                        {
                                            "code": code,
                                            "display": display,
                                        },
                                    )
                            raise response_error
                        try:
                            payload = await _timed_response_json(r)
                        except (aiohttp.ContentTypeError, ValueError) as err:
                            status = int(getattr(r, "status", 0) or 0)
                            try:
                                content_type = str(
                                    r.headers.get("Content-Type", "")
                                ).strip()
                            except Exception:  # noqa: BLE001 - defensive header parsing
                                content_type = ""
                            try:
                                body_text = await _timed_response_text(r)
                            except Exception as text_err:  # noqa: BLE001
                                body_text = (
                                    f"<unavailable:{text_err.__class__.__name__}>"
                                )
                            check_enlighten_read_current()
                            if _is_enphase_login_wall(
                                endpoint=endpoint or None,
                                payload=body_text,
                                expected_html=strict_login_html,
                            ):
                                self._last_unauthorized_request = safe_request_label
                                if (
                                    allow_reauth
                                    and not self._is_hems_api_endpoint(endpoint or None)
                                    and self._reauth_cb
                                    and attempt == 0
                                    and not retry_after_seconds(retry_after)
                                ):
                                    # Join the same shared refresh as concurrent 401s
                                    # before exposing a whole-entry auth failure.
                                    from homeassistant.exceptions import (
                                        ConfigEntryAuthFailed,
                                    )

                                    attempt += 1
                                    try:
                                        with _enlighten_reauth_read_scope():
                                            reauth_ok = await self._reauth_cb()
                                    except ConfigEntryAuthFailed:
                                        # Preserve login-wall-specific token variants
                                        # and rejected-refresh cooldown handling.
                                        reauth_ok = False
                                    check_enlighten_read_current()
                                    if reauth_ok:
                                        continue
                                raise self._login_wall_unauthorized(
                                    endpoint=endpoint or None,
                                    request_label=safe_request_label,
                                    status=status or None,
                                    content_type=content_type or None,
                                    payload=None if sensitive_response else body_text,
                                ) from (
                                    HttpUnauthorized(retry_after=retry_after)
                                    if retry_after is not None
                                    else err
                                )
                            if allow_empty_success and not body_text.strip():
                                if mark_payload_success:
                                    self._mark_payload_healthy(endpoint or None)
                                return {}
                            failure_kind = (
                                "content_type"
                                if isinstance(err, aiohttp.ContentTypeError)
                                else "json_decode"
                            )
                            raise self._invalid_payload_error(
                                endpoint=endpoint or None,
                                status=status or None,
                                content_type=content_type or None,
                                failure_kind=failure_kind,
                                decode_error=err.__class__.__name__,
                                payload=None if sensitive_response else body_text,
                                log_warning=log_invalid_payload,
                                retry_after=phase.retry_after,
                            ) from err
                        check_enlighten_read_current()
                        if allow_empty_success and payload is None:
                            payload = {}
                        if mark_payload_success:
                            self._mark_payload_healthy(endpoint or None)
                        return payload


def _request_middlewares(
    session: aiohttp.ClientSession,
    override: Sequence[aiohttp.ClientMiddlewareType] | None,
) -> Sequence[aiohttp.ClientMiddlewareType]:
    """Resolve an explicit middleware chain or the session defaults."""

    if override is not None:
        return override
    # aiohttp has no public accessor for the injected session's defaults.
    return cast(
        Sequence[aiohttp.ClientMiddlewareType], getattr(session, "_middlewares", ())
    )


def _guarded_read_request_kwargs(
    session: aiohttp.ClientSession, kwargs: dict[str, Any]
) -> dict[str, Any]:
    if not has_guarded_read_scope():
        return kwargs
    return {
        **kwargs,
        "middlewares": (
            _guard_enlighten_read_response,
            *_request_middlewares(session, kwargs.get("middlewares")),
            _guard_enlighten_read_attempt,
        ),
    }


async def _guard_enlighten_read_attempt(
    request: aiohttp.ClientRequest,
    handler: Callable[[aiohttp.ClientRequest], Awaitable[aiohttp.ClientResponse]],
) -> aiohttp.ClientResponse:
    """Check again on each redirect or transparent retry before sending it."""

    check_enlighten_read_admission()
    return await handler(request)


async def _guard_enlighten_read_response(
    request: aiohttp.ClientRequest,
    handler: Callable[[aiohttp.ClientRequest], Awaitable[aiohttp.ClientResponse]],
) -> aiohttp.ClientResponse:
    """Reject obsolete responses before aiohttp applies shared session cookies."""

    response = await handler(request)
    try:
        await check_guarded_read_response(response)
    except (EnlightenReadSuperseded, aiohttp.ClientResponseError):
        response.close()
        raise
    return response


def _single_attempt_middleware() -> aiohttp.ClientMiddlewareType:
    """Stop aiohttp or another middleware from sending the same request twice."""
    attempted = False

    async def send_once(
        request: aiohttp.ClientRequest,
        handler: Callable[[aiohttp.ClientRequest], Awaitable[aiohttp.ClientResponse]],
    ) -> aiohttp.ClientResponse:
        nonlocal attempted
        if attempted:
            # A ClientConnectionError is not one of aiohttp's retryable subclasses.
            raise aiohttp.ClientConnectionError("Automatic request replay disabled")
        attempted = True
        return await handler(request)

    return send_once


async def _probe_html_login(response: aiohttp.ClientResponse) -> bool | None:
    """Identify login controls without waiting indefinitely for an HTML body."""
    page = bytearray()
    limit = 65_536
    try:
        async with asyncio.timeout(0.25):
            while len(page) < limit:
                chunk = await response.content.read(limit - len(page))
                if not chunk:
                    break
                page.extend(chunk)
    except (TimeoutError, aiohttp.ClientError):
        pass
    if _is_enphase_login_wall(
        endpoint=None,
        payload=page.decode("utf-8", errors="replace"),
        expected_html=True,
    ):
        return True
    return False if response.content.at_eof() else None


async def is_forbidden_login_page(response: aiohttp.ClientResponse) -> bool:
    """Identify actual login controls in a bounded HTTP 403 HTML response."""
    if response.status != 403:
        return False
    try:
        is_login = await _probe_html_login(response)
    except asyncio.CancelledError as err:
        raise err from make_response_error(
            response, None, error_type=UnclassifiedForbiddenResponse
        )
    if is_login is None:
        raise make_response_error(
            response, None, error_type=UnclassifiedForbiddenResponse
        )
    return is_login


async def is_retry_response_login_page(response: aiohttp.ClientResponse) -> bool:
    """Check a response carrying a provider deadline for login controls."""
    try:
        return bool(await _probe_html_login(response))
    except asyncio.CancelledError as err:
        raise err from make_response_error(response, None)


def is_login_redirect(status: int, location: str | None, request_url: str) -> bool:
    """Recognize a login redirect to the request origin or Enlighten."""
    if status not in {301, 302, 303, 307, 308}:
        return False
    try:
        source = URL(request_url)
        target = source.join(URL(location or ""))
        return (
            target.path.rstrip("/") in {"/login", "/login/login"}
            and target.user is None
            and target.password is None
            and target.origin() in {source.origin(), URL(BASE_URL).origin()}
        )
    except ValueError:
        return False


async def _text_response(
    self: EnphaseEVClient,
    method: str,
    url: str,
    *,
    expected_statuses: tuple[int, ...] | None = None,
    mark_payload_success: bool = True,
    **kwargs: Any,
) -> TextResponse:
    """Perform an HTTP request returning text plus response metadata."""

    use_cookie_header_only = bool(kwargs.pop("use_cookie_header_only", False))
    allow_reauth = bool(kwargs.pop("allow_reauth", True))
    check_forbidden_login = bool(kwargs.pop("check_forbidden_login", False))
    reject_statuses_from_headers = kwargs.pop("reject_statuses_from_headers", ())
    raise_on_retry_after = bool(kwargs.pop("raise_on_retry_after", False))
    if not kwargs.pop("allow_replay", True):
        allow_reauth = False
        kwargs["middlewares"] = (
            *_request_middlewares(self._s, kwargs.get("middlewares")),
            _single_attempt_middleware(),
        )
    extra_headers = kwargs.pop("headers", None)
    attempt = 0
    request_label = _request_label(method, url)
    safe_request_label = redact_text(
        request_label, site_ids=(self._site,), max_length=256
    )
    endpoint = ""
    try:
        endpoint = URL(url).path
    except Exception:  # noqa: BLE001
        endpoint = ""
    while True:
        check_enlighten_read_current()
        base_headers = dict(self._h)
        if callable(extra_headers):
            attempt_headers = extra_headers()
            if inspect.isawaitable(attempt_headers):
                attempt_headers = await attempt_headers
        else:
            attempt_headers = extra_headers
        if isinstance(attempt_headers, dict):
            base_headers = self._merge_request_headers(base_headers, attempt_headers)

        async with _request_deadline(self._timeout):
            async with _timed_enlighten_read_request_guard(method, url):
                async with self._request_session(
                    cookie_header_only=use_cookie_header_only
                ) as request_session:
                    check_enlighten_read_admission()
                    request_kwargs = _guarded_read_request_kwargs(
                        request_session, kwargs
                    )
                    self.request_attempts.append(monotonic())
                    self._request_count += 1
                    record_request_attempt()
                    async with _timed_response_context(
                        request_session.request(
                            method, url, headers=base_headers, **request_kwargs
                        )
                    ) as r:
                        check_enlighten_read_current()
                        retry_after = (
                            r.headers.get("Retry-After")
                            if check_forbidden_login or raise_on_retry_after
                            else None
                        )
                        retry_delay = retry_after_seconds(retry_after)
                        if r.status == 401 or (
                            check_forbidden_login and await is_forbidden_login_page(r)
                        ):
                            check_enlighten_read_current()
                            self._last_unauthorized_request = safe_request_label
                            if (
                                allow_reauth
                                and self._reauth_cb
                                and attempt == 0
                                and not retry_delay
                            ):
                                attempt += 1
                                with _enlighten_reauth_read_scope():
                                    reauth_ok = await self._reauth_cb()
                                if reauth_ok:
                                    continue
                            raise HttpUnauthorized(retry_after=retry_after)
                        if r.status in reject_statuses_from_headers:
                            raise make_response_error(r, None)
                        login_response = is_login_redirect(
                            r.status, r.headers.get("Location"), url
                        )
                        if raise_on_retry_after and retry_delay and not login_response:
                            login_response = (
                                200 <= r.status < 300
                                and await is_retry_response_login_page(r)
                            )
                            if not login_response:
                                raise make_response_error(r, None)
                        if r.status >= 400 and not (
                            expected_statuses and r.status in expected_statuses
                        ):
                            body_text: str | None = None
                            try:
                                body_text = await _timed_response_text(r)
                            except Exception:  # noqa: BLE001
                                body_text = None
                            response_error = make_response_error(r, body_text)
                            raise response_error
                        text = "" if login_response else await _timed_response_text(r)
                        check_enlighten_read_current()
                        if login_response or _is_enphase_login_wall(
                            endpoint=endpoint or None, payload=text, expected_html=True
                        ):
                            self._last_unauthorized_request = safe_request_label
                            if (
                                allow_reauth
                                and not self._is_hems_api_endpoint(endpoint or None)
                                and self._reauth_cb
                                and attempt == 0
                                and not retry_delay
                            ):
                                from homeassistant.exceptions import (
                                    ConfigEntryAuthFailed,
                                )

                                attempt += 1
                                try:
                                    with _enlighten_reauth_read_scope():
                                        reauth_ok = await self._reauth_cb()
                                except ConfigEntryAuthFailed:
                                    reauth_ok = False
                                if reauth_ok:
                                    continue
                            raise self._login_wall_unauthorized(
                                endpoint=endpoint or None,
                                request_label=safe_request_label,
                                status=int(r.status),
                                content_type=r.headers.get("Content-Type"),
                                payload=text,
                            ) from (
                                HttpUnauthorized(retry_after=retry_after)
                                if retry_after is not None
                                else None
                            )
                        if mark_payload_success:
                            self._mark_payload_healthy(endpoint or None)
                        return TextResponse(
                            status=int(r.status),
                            text=text,
                            url=str(r.url),
                            headers={str(k): str(v) for k, v in r.headers.items()},
                            location=r.headers.get("Location"),
                        )


async def _text(
    self: EnphaseEVClient,
    method: str,
    url: str,
    *,
    expected_statuses: tuple[int, ...] | None = None,
    mark_payload_success: bool = True,
    **kwargs: Any,
) -> str:
    """Perform an HTTP request returning text only."""

    response = await self._text_response(
        method,
        url,
        expected_statuses=expected_statuses,
        mark_payload_success=mark_payload_success,
        **kwargs,
    )
    return str(response.text)
