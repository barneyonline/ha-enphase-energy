"""Dashboard surface for the stable Enphase client facade."""

from __future__ import annotations

import asyncio
import re
import uuid
from builtins import ExceptionGroup
from collections.abc import Callable
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from functools import partial
from typing import TYPE_CHECKING, Any, cast

import aiohttp
from yarl import URL

from ..api_models import (
    LiveChargerPower,
    LivePowerReading,
    LivePowerSample,
    LiveStatusFrame,
    LiveStatusObservation,
)
from ..cloud_retry import live_status_retry_delay, retry_after_delay
from ..const import (
    BASE_URL,
)
from ..log_redaction import (
    redact_site_id,
    redact_text,
)
from . import site_surface as api_site_surface
from .mqtt import ChargerMqttSubscription
from .protocols import SessionHistoryClient
from .errors import (
    EnphaseLoginWallUnauthorized,
    EVSETimeseriesUnavailable,
    InvalidPayloadError,
    OptionalEndpointUnavailable,
    SessionHistoryUnavailable,
    SiteEnergyUnavailable,
    Unauthorized,
    _is_hems_invalid_site_error,
    _is_optional_html_payload,
    _is_optional_non_json_payload,
)

if TYPE_CHECKING:
    from ..api import EnphaseEVClient

from .common import (
    _LOGGER,
    _SYSTEM_ALARMS_MAX_PAGES,
    _SYSTEM_ALARMS_PAGE_SIZE,
    _SYSTEM_EVENTS_MAX_PAGES,
    _SYSTEM_EVENTS_PAGE_SIZE,
    JsonDict,
    _system_dashboard_query_type,
    check_enlighten_read_current,
    is_evse_timeseries_unavailable_error,
    is_session_history_unavailable_error,
    is_site_energy_unavailable_error,
)

_LIVE_STATUS_MAX_SESSION_S = 60
LIVE_POWER_MAX_SESSION_S = 15 * 60
_LIVE_POWER_SAMPLE_TIMEOUT_S = 15
_CHARGER_START_TIMEOUT_S = 3
_CHARGER_LEASE_MAX_S = 15 * 60
_COMBINED_SITE_START_TIMEOUT_S = 5
_SITE_FALLBACK_BUDGET_S = 5
_COMBINED_SAMPLE_RETRY_S = 5 * 60
_EVSE_TOPIC = re.compile(r"v1/evse/[a-z0-9_-]{1,32}/live-stream/([A-Za-z0-9_-]{1,64})")


@dataclass(slots=True)
class _ScheduledCombinedRoute:
    """Remember failures where only the site-only connection could read data."""

    gateway: str
    chargers: frozenset[str]
    failed_once: bool = False
    retry_at: float = 0.0

    def record_success(self) -> None:
        self.failed_once = False
        self.retry_at = 0.0

    def record_fallback(self, now: float) -> None:
        if self.failed_once:
            self.retry_at = now + _COMBINED_SAMPLE_RETRY_S
        else:
            self.failed_once = True


class _SiteSampleWindow:
    """Only decode and deliver a fresh site frame when a poll is due."""

    def __init__(self, gateway: str, interval_s: float) -> None:
        self.task: asyncio.Task[None]
        self.gateway = gateway
        self.interval_s = interval_s
        self.deadline = 0.0
        self.limit: asyncio.Timeout | None = None
        self.request: asyncio.Future[LiveStatusFrame | None] = (
            asyncio.get_running_loop().create_future()
        )

    def __call__(self, observation: LiveStatusObservation) -> None:
        if isinstance(observation, LiveStatusFrame):
            self.request.set_result(observation)

    def idle(self) -> bool:
        return self.request.done()

    def begin_poll(self) -> None:
        # A delayed tick still gets a full acquisition timeout within its lease.
        assert self.limit is not None
        self.limit.reschedule(self.deadline)
        self.request = asyncio.get_running_loop().create_future()

    def extend_session(
        self, limit: asyncio.Timeout, now: float, duration: float
    ) -> bool:
        deadline = now + min(duration, LIVE_POWER_MAX_SESSION_S)
        if not self._poll_fits(now + self.interval_s, deadline):
            return False
        self.limit = limit
        self.deadline = deadline
        return True

    @staticmethod
    def _poll_fits(start: float, deadline: float) -> bool:
        return start + _LIVE_POWER_SAMPLE_TIMEOUT_S < deadline

    def reusable(self, gateway: str) -> bool:
        return (
            self.gateway == gateway
            and not self.task.cancelling()
            and not self.task.done()
            and (
                not self.idle()
                or self._poll_fits(asyncio.get_running_loop().time(), self.deadline)
            )
        )

    def finish(self) -> None:
        error = None if self.task.cancelled() else self.task.exception()
        if not self.idle():
            if error is not None:
                self.request.set_exception(error)
            else:
                self.request.set_result(None)

    def disarm(self) -> None:
        if self.limit is not None:
            self.limit.reschedule(None)

    def keep_until_next_poll(self, interval_s: float) -> bool:
        assert self.limit is not None
        next_tick = asyncio.get_running_loop().time() + interval_s
        if not self._poll_fits(next_tick, self.deadline):
            return False
        self.limit.reschedule(next_tick + _LIVE_POWER_SAMPLE_TIMEOUT_S)
        return True


class SiteLiveStatusSessions:
    """Let the optional capture yield to an ordinary grid readback."""

    def __init__(self) -> None:
        self.trial: asyncio.Task[Any] | None = None
        self.readbacks = 0
        self.charger_retry_at = 0.0
        self.charger_topic_lease: tuple[float, dict[str, str]] = (0.0, {})
        self.charger_lease_generation = 0
        self.charger_monitoring_until = 0.0
        self._scheduled_route: _ScheduledCombinedRoute | None = None
        self.site_stream: _SiteSampleWindow | None = None

    async def stop_site_stream(self) -> None:
        """Yield the scheduled connection to a live session or a route change."""
        if self.site_stream is not None:
            window = self.site_stream
            task = window.task
            if not task.cancelling() and not task.done():
                # Don't let an expiring deadline interrupt websocket cleanup.
                window.disarm()
                task.cancel()
            await asyncio.wait((task,))

    async def scheduled_site_sample(
        self, client: EnphaseEVClient, gateway: str, interval_s: float
    ) -> LiveStatusFrame | None:
        """Serialize scheduled requests on one bounded gateway subscription."""
        while (window := self.site_stream) is not None:
            task = window.task
            if not window.reusable(gateway):
                await self.stop_site_stream()
                # Recheck ownership after yielding to other waiting samplers.
                continue
            if not window.idle():
                # Only the original caller owns the timeout and idle timer.
                return await asyncio.shield(window.request)
            window.begin_poll()
            break
        else:
            window = _SiteSampleWindow(gateway, interval_s)

            def finished(_task: asyncio.Task[None]) -> None:
                self.site_stream = None
                window.finish()

            task = asyncio.create_task(
                capture_live_status(
                    client,
                    gateway,
                    window,
                    lambda: None,
                    first_frame_only=True,
                    window=window,
                ),
                name="Enphase scheduled site MQTT",
            )
            window.task = task
            self.site_stream = window
            task.add_done_callback(finished)

        try:
            async with asyncio.timeout(_LIVE_POWER_SAMPLE_TIMEOUT_S):
                frame = await window.request
        except (asyncio.CancelledError, TimeoutError):
            if self.site_stream is window:
                await self.stop_site_stream()
            raise
        if frame is not None and not task.done() and not task.cancelling():
            if window.limit is None:
                # A one-shot subscription is already closing after its first frame.
                await asyncio.wait((task,))
            elif not window.keep_until_next_poll(interval_s):
                await self.stop_site_stream()
        return frame

    def scheduled_route(
        self, gateway: str, serials: tuple[str, ...]
    ) -> _ScheduledCombinedRoute | None:
        """Keep evidence only for the latest gateway and active charger set."""
        chargers = frozenset(serials)
        route = self._scheduled_route
        if not chargers:
            route = None
        elif route is None or route.gateway != gateway or route.chargers != chargers:
            route = _ScheduledCombinedRoute(gateway, chargers)
        self._scheduled_route = route
        return route

    def invalidate_charger_lease(self) -> None:
        """Forget topics after an explicit stop of the shared EVSE stream."""
        self.charger_topic_lease = (0.0, {})
        self.charger_lease_generation += 1

    @asynccontextmanager
    async def readback(self, *, live_debug: bool) -> AsyncIterator[None]:
        if live_debug:
            yield
            return
        self.readbacks += 1
        try:
            await self.stop_site_stream()
            if (trial := self.trial) is not None:
                if not trial.cancelling():
                    trial.cancel()
                await asyncio.wait((trial,))
            yield
        finally:
            self.readbacks -= 1


async def _system_dashboard_get(
    self: EnphaseEVClient,
    modern_url: str,
    legacy_url: str,
) -> JsonDict | None:
    """Fetch a system dashboard payload from the modern route with fallback."""

    headers = self._system_dashboard_headers
    for url in (modern_url, legacy_url):
        try:
            data = await self._json("GET", url, headers=headers)
        except Exception as err:  # noqa: BLE001
            if self._system_dashboard_is_optional_error(err):
                continue
            raise
        return data if isinstance(data, dict) else None

    return None


async def site_tariff_billing_details(self: EnphaseEVClient) -> JsonDict:
    """Return site tariff billing-cycle details."""

    url = f"{BASE_URL}/service/tariff/tariff-ms/systems/{self._site}/billing-details"
    return cast(JsonDict, await self._json("GET", url, headers=self._tariff_headers))


async def site_tariff_billing_update(
    self: EnphaseEVClient,
    payload: dict[str, Any],
    *,
    request_date: date | datetime | str | None = None,
) -> JsonDict:
    """Update site tariff billing-cycle details."""

    if request_date is None:
        request_date_text = date.today().isoformat()
    elif isinstance(request_date, datetime):
        request_date_text = request_date.date().isoformat()
    elif isinstance(request_date, date):
        request_date_text = request_date.isoformat()
    else:
        request_date_text = str(request_date)
    url = f"{BASE_URL}/service/tariff/tariff-ms/systems/{self._site}/billing-details"
    return cast(
        JsonDict,
        await self._json(
            "POST",
            url,
            json=payload,
            params={"date": request_date_text},
            headers=lambda: self._tariff_headers(write=True),
        ),
    )


async def site_tariff(self: EnphaseEVClient) -> JsonDict:
    """Return site import/export tariff configuration."""

    url = f"{BASE_URL}/service/tariff/tariff-ms/systems/{self._site}/tariff"
    return cast(
        JsonDict,
        await self._json(
            "GET",
            url,
            params={"include-site-details": "true"},
            headers=self._tariff_headers,
        ),
    )


async def site_tariff_rates(
    self: EnphaseEVClient,
    *,
    rate_type: str,
    request_date: date | datetime | str | None = None,
) -> JsonDict:
    """Return dated tariff rates for a site tariff branch."""

    if request_date is None:
        request_date_text = date.today().isoformat()
    elif isinstance(request_date, datetime):
        request_date_text = request_date.date().isoformat()
    elif isinstance(request_date, date):
        request_date_text = request_date.isoformat()
    else:
        request_date_text = str(request_date)
    url = f"{BASE_URL}/service/tariff/tariff-ms/systems/{self._site}/tariffs"
    return cast(
        JsonDict,
        await self._json(
            "GET",
            url,
            params={
                "rateType": str(rate_type).upper(),
                "date": request_date_text,
                "includeUtility": "",
            },
            headers=self._tariff_headers,
        ),
    )


async def site_tariff_bundle(self: EnphaseEVClient) -> tuple[JsonDict, JsonDict]:
    """Return billing details and tariff configuration for the site."""

    try:
        async with asyncio.TaskGroup() as task_group:
            billing_task = task_group.create_task(
                self.site_tariff_billing_details(),
                name="enphase_ev_site_tariff_billing",
            )
            tariff_task = task_group.create_task(
                self.site_tariff(),
                name="enphase_ev_site_tariff_config",
            )
    except ExceptionGroup as err:
        raise err.exceptions[0] from err
    return billing_task.result(), tariff_task.result()


async def site_tariff_update(
    self: EnphaseEVClient, payload: dict[str, Any]
) -> JsonDict:
    """Update site import/export tariff configuration."""

    _token, user_id = self._battery_config_auth_context()
    url = f"{BASE_URL}/service/tariff/tariff-ms/systems/{self._site}/tariff"
    params = {"user-id": user_id} if user_id else None
    return cast(
        JsonDict,
        await self._json(
            "PUT",
            url,
            json=payload,
            params=params,
            headers=lambda: self._tariff_headers(write=True),
        ),
    )


async def notify_tariff_change(self: EnphaseEVClient) -> JsonDict:
    """Notify the EVSE scheduler service that site tariff data changed."""

    url = (
        f"{BASE_URL}/service/evse_scheduler/api/v1/siteConfig/"
        f"{self._site}/tariff_change"
    )
    return cast(
        JsonDict,
        await self._json(
            "PUT",
            url,
            json=None,
            headers=lambda: self._tariff_headers(write=True),
        ),
    )


async def lifetime_energy(self: EnphaseEVClient) -> JsonDict | None:
    """Return lifetime energy buckets for the configured site.

    GET /pv/systems/<site_id>/lifetime_energy
    """
    url = f"{BASE_URL}/pv/systems/{self._site}/lifetime_energy"
    try:
        data = await self._json("GET", url, headers=self._layout_headers)
    except aiohttp.ClientResponseError as err:
        if is_site_energy_unavailable_error(err.message, err.status, url):
            raise SiteEnergyUnavailable(str(err)) from err
        raise
    check_enlighten_read_current()
    return self._normalize_lifetime_energy_payload(data)


async def weather(self: EnphaseEVClient, *, locale: str) -> JsonDict:
    """Return the current weather reported for the configured site.

    GET /systems/<site_id>/weather.json?locale=<locale>
    """

    return await api_site_surface.weather(self, base_url=BASE_URL, locale=locale)


async def latest_power(self: EnphaseEVClient) -> dict[str, object] | None:
    """Return the latest site power sample for the configured site.

    GET /app-api/<site_id>/get_latest_power
    """

    return await api_site_surface.latest_power(self, base_url=BASE_URL)


async def show_livestream(
    self: EnphaseEVClient, *, allow_reauth: bool = True
) -> dict[str, object] | None:
    """Return live-status/vitals capability flags when available."""

    return await api_site_surface.show_livestream(
        self,
        base_url=BASE_URL,
        allow_reauth=allow_reauth,
        unauthorized_error=Unauthorized,
        invalid_payload_error=InvalidPayloadError,
        optional_non_json=_is_optional_non_json_payload,
    )


async def site_livestream_authorizer(
    self: EnphaseEVClient,
    serial_num: str,
    *,
    live_debug: bool = False,
    allow_reauth: bool = True,
) -> dict[str, object] | None:
    """Return signed AWS IoT connection details for the site live stream."""

    return await api_site_surface.livestream_authorizer(
        self,
        serial_num,
        base_url=BASE_URL,
        live_debug=live_debug,
        allow_reauth=allow_reauth,
        unauthorized_error=Unauthorized,
        invalid_payload_error=InvalidPayloadError,
        optional_non_json=_is_optional_non_json_payload,
    )


async def site_livestream_payload(
    self: EnphaseEVClient,
    serial_num: str,
    *,
    live_debug: bool = False,
    timeout_s: float = 15.0,
    allow_reauth: bool = True,
) -> dict[str, object] | None:
    """Read and decode one MQTT payload from the signed site live stream."""

    async with self._live_status_sessions.readback(live_debug=live_debug):
        authorizer = await self.site_livestream_authorizer(
            serial_num,
            live_debug=live_debug,
            allow_reauth=allow_reauth,
        )
        topic_key = "live_debug_topic" if live_debug else "live_stream_topic"
        parameters = _site_livestream_mqtt_parameters(self, authorizer, topic_key)
        if parameters is None:
            return None
        payload = await self._read_mqtt_websocket_payload(
            *parameters, timeout_s=timeout_s
        )
    decoded = self._decode_site_livestream_payload(payload)
    return decoded if isinstance(decoded, dict) else None


def _site_livestream_mqtt_parameters(
    client: EnphaseEVClient, authorizer: object, topic_key: str
) -> tuple[str, str, str] | None:
    if not isinstance(authorizer, dict):
        return None
    topic = client._coerce_text(authorizer.get(topic_key))
    endpoint = client._coerce_text(authorizer.get("aws_iot_endpoint"))
    username = client._site_livestream_mqtt_username(authorizer)
    if topic is None or endpoint is None or username is None:
        return None
    return endpoint, topic, username


async def _live_charger_subscription(
    client: EnphaseEVClient,
    serials: tuple[str, ...],
    meter_requests: frozenset[str],
    receive: Callable[[LiveChargerPower], None],
    *,
    requested_until: float | None = None,
) -> ChargerMqttSubscription | None:
    loop = asyncio.get_running_loop()
    sessions = client._live_status_sessions
    now = loop.time()
    if now < sessions.charger_retry_at:
        return None

    def defer_retry(error: Exception) -> bool:
        if (delay := live_status_retry_delay(error)) is None:
            return False
        sessions.charger_retry_at = max(sessions.charger_retry_at, loop.time() + delay)
        return True

    expires_at, leased_topics = sessions.charger_topic_lease
    if now >= expires_at or (
        requested_until is not None and expires_at < requested_until
    ):
        generation = sessions.charger_lease_generation
        try:
            async with asyncio.timeout(_CHARGER_START_TIMEOUT_S):
                response = await client.start_live_stream(allow_reauth=False)
        except (aiohttp.ClientError, OSError, Unauthorized, ValueError) as err:
            defer_retry(err)
            return None
        if generation != sessions.charger_lease_generation:
            return None
        data = response.get("data") if isinstance(response, dict) else None
        if not isinstance(data, dict):
            return None
        raw_topics = data.get("liveStreamTopicList")
        if not isinstance(raw_topics, list):
            return None
        leased_topics = {
            raw: matched[1]
            for raw in raw_topics
            if isinstance(raw, str) and (matched := _EVSE_TOPIC.fullmatch(raw))
        }
        duration = data.get("liveStreamDuration")
        if (
            isinstance(duration, (int, float))
            and not isinstance(duration, bool)
            and 0 < duration <= _CHARGER_LEASE_MAX_S
        ):
            sessions.charger_topic_lease = (now + duration, leased_topics)
    eligible = set(serials)
    topics = {
        topic: serial for topic, serial in leased_topics.items() if serial in eligible
    }
    if not topics:
        return None

    async def request_meter_values(accepted: set[str]) -> None:
        try:
            async with asyncio.timeout(_CHARGER_START_TIMEOUT_S):
                for serial in sorted(accepted & meter_requests):
                    try:
                        await client.trigger_message(
                            serial, "MeterValues", allow_reauth=False
                        )
                    except aiohttp.ClientResponseError as err:
                        if defer_retry(err) or err.status not in {400, 404, 409, 422}:
                            return
        except (aiohttp.ClientError, OSError, Unauthorized, ValueError) as err:
            defer_retry(err)

    return ChargerMqttSubscription(
        topics, receive, request_meter_values if meter_requests else None
    )


async def capture_live_status(
    self: EnphaseEVClient,
    serial_num: str,
    receive: Callable[[LiveStatusObservation], None],
    stream_ended: Callable[[], None],
    *,
    window: _SiteSampleWindow | None = None,
    set_deadline: Callable[[float], None] | None = None,
    first_frame_only: bool = False,
    charger_serials: tuple[str, ...] = (),
    meter_requests: frozenset[str] = frozenset(),
    receive_charger: Callable[[LiveChargerPower], None] | None = None,
) -> None:
    """Read complete Live Status frames in one bounded, optional session."""
    sessions = self._live_status_sessions
    if window is None:
        await sessions.stop_site_stream()
    if sessions.readbacks or sessions.trial is not None:
        return
    sessions.trial = asyncio.current_task()
    loop = asyncio.get_running_loop()
    route = (
        sessions.scheduled_route(serial_num, charger_serials)
        if first_frame_only
        else None
    )
    max_session_s = (
        _LIVE_STATUS_MAX_SESSION_S if set_deadline is None else LIVE_POWER_MAX_SESSION_S
    )
    if first_frame_only:
        max_session_s = _LIVE_POWER_SAMPLE_TIMEOUT_S
    deadline = loop.time() + max_session_s
    limit = asyncio.timeout_at(deadline)
    try:
        async with limit:
            authorizer = await self.site_livestream_authorizer(
                serial_num, allow_reauth=False
            )
            if authorizer is None:
                return
            try:
                parameters = _site_livestream_mqtt_parameters(
                    self, authorizer, "live_stream_topic"
                )
                if parameters is None:
                    return
                _, topic, username = parameters
                if not topic.startswith("v1/live-stream/") or any(
                    char in topic for char in "+#\0"
                ):
                    return
                # Validate MQTT's encoded string lengths before opening a socket.
                self._mqtt_string(topic)
                self._mqtt_string(username)
            except (OverflowError, UnicodeError):
                return
            now = loop.time()
            duration = authorizer.get("live_stream_duration")
            if (
                isinstance(duration, (int, float))
                and not isinstance(duration, bool)
                and 0 < duration < float("inf")
            ):
                if window is not None and window.extend_session(limit, now, duration):
                    first_frame_only = False
                    deadline = window.deadline
                else:
                    deadline = min(deadline, now + duration)
            elif set_deadline is not None:
                deadline = min(deadline, now + _LIVE_STATUS_MAX_SESSION_S)
            limit.reschedule(deadline)
            if set_deadline is not None:
                set_deadline(deadline)
            receive_site_only = receive
            if (
                charger_serials
                and receive_charger is not None
                and (route is None or loop.time() >= route.retry_at)
                and loop.time() + _CHARGER_START_TIMEOUT_S + _SITE_FALLBACK_BUDGET_S
                < deadline
            ):
                sessions.charger_monitoring_until = (
                    loop.time() + _CHARGER_START_TIMEOUT_S
                )
                received_charger = False

                def combined_receive_charger(reading: LiveChargerPower) -> None:
                    nonlocal received_charger
                    received_charger = True
                    assert receive_charger is not None
                    receive_charger(reading)
                    if route is not None:
                        route.record_success()

                try:
                    chargers = await _live_charger_subscription(
                        self,
                        charger_serials,
                        meter_requests,
                        combined_receive_charger,
                        requested_until=deadline if set_deadline is not None else None,
                    )
                finally:
                    sessions.charger_monitoring_until = 0.0
                if chargers is not None:
                    assert isinstance(authorizer, dict)
                    combined_username = self._site_livestream_mqtt_username(
                        authorizer,
                        charger_count=len(charger_serials),
                    )
                    assert combined_username is not None
                    received_site = False

                    def combined_receive(observation: LiveStatusObservation) -> None:
                        nonlocal received_site
                        if isinstance(observation, LiveStatusFrame):
                            if not received_site and route is not None:
                                route.record_success()
                            received_site = True
                        receive(observation)

                    def combined_ended() -> None:
                        if received_site:
                            stream_ended()

                    def set_charger_monitoring(active: bool) -> None:
                        sessions.charger_monitoring_until = deadline if active else 0.0

                    try:
                        first_site_deadline = min(
                            deadline - _SITE_FALLBACK_BUDGET_S,
                            loop.time() + _COMBINED_SITE_START_TIMEOUT_S,
                        )
                        sessions.charger_monitoring_until = first_site_deadline
                        await self._read_live_status_frames(
                            parameters[0],
                            topic,
                            combined_username,
                            connect_deadline=min(
                                first_site_deadline,
                                loop.time() + _CHARGER_START_TIMEOUT_S,
                            ),
                            first_site_deadline=first_site_deadline,
                            receive=combined_receive,
                            stream_ended=combined_ended,
                            first_frame_only=first_frame_only,
                            chargers=replace(
                                chargers, set_window_needed=set_charger_monitoring
                            ),
                        )
                    except (
                        aiohttp.ClientError,
                        TimeoutError,
                        OSError,
                        OverflowError,
                    ) as err:
                        if received_site or live_status_retry_delay(err) is not None:
                            raise
                    else:
                        if received_site:
                            return
                    finally:
                        sessions.charger_monitoring_until = 0.0
                    if route is not None and not received_charger:

                        def receive_after_failed_combined(
                            observation: LiveStatusObservation,
                            observed_route: _ScheduledCombinedRoute = route,
                        ) -> None:
                            if isinstance(observation, LiveStatusFrame):
                                observed_route.record_fallback(loop.time())
                            receive(observation)

                        receive_site_only = receive_after_failed_combined
            await self._read_live_status_frames(
                *parameters,
                connect_deadline=min(deadline, loop.time() + 10),
                receive=receive_site_only,
                skip_site=window.idle if window is not None else None,
                stream_ended=stream_ended,
                first_frame_only=first_frame_only,
            )
    except TimeoutError:
        if not limit.expired():
            raise
    finally:
        sessions.trial = None


async def read_live_power_sample(
    self: EnphaseEVClient, serial_num: str, *, interval_s: float = 0
) -> LiveStatusFrame | None:
    """Request one fresh reading, sharing a bounded site socket across polls."""
    if 0 < interval_s < LIVE_POWER_MAX_SESSION_S:
        return await self._live_status_sessions.scheduled_site_sample(
            self, serial_num, interval_s
        )
    return (
        await read_live_power_with_chargers(
            self, serial_num, (), meter_requests=frozenset()
        )
    ).site


async def read_live_power_with_chargers(
    self: EnphaseEVClient,
    serial_num: str,
    charger_serials: tuple[str, ...],
    *,
    meter_requests: frozenset[str],
    publish: Callable[[LivePowerReading], None] | None = None,
) -> LivePowerSample:
    """Keep receiving until the available site and charger topics have spoken."""
    sample: LiveStatusFrame | None = None
    chargers: dict[str, LiveChargerPower] = {}

    def receive(observation: LiveStatusObservation) -> None:
        nonlocal sample
        if sample is None and isinstance(observation, LiveStatusFrame):
            sample = observation
            if publish is not None:
                publish(observation)

    def receive_charger(observation: LiveChargerPower) -> None:
        chargers[observation.serial] = observation
        if publish is not None:
            publish(observation)

    try:
        await capture_live_status(
            self,
            serial_num,
            receive,
            lambda: None,
            first_frame_only=True,
            charger_serials=charger_serials,
            meter_requests=meter_requests,
            receive_charger=receive_charger,
        )
    except (aiohttp.ClientError, OSError, ValueError) as err:
        # The scheduler has already received partial readings via publish.
        # Return-only callers need the sample itself on a headerless 429.
        retry_delay = (
            live_status_retry_delay if publish is not None else retry_after_delay
        )
        if (sample is None and not chargers) or retry_delay(err) is not None:
            raise
    return LivePowerSample(sample, tuple(chargers.values()))


async def evse_timeseries_daily_energy(
    self: EnphaseEVClient,
    *,
    start_date: str | date | datetime | None = None,
    request_id: str | None = None,
    username: str | None = None,
) -> dict[str, dict[str, object]] | None:
    """Return EVSE daily timeseries keyed by charger serial."""

    request_id = request_id or str(uuid.uuid4())
    if username is None:
        username = self._session_history_username()
    start_date_key = self._parse_evse_timeseries_date_key(start_date)
    if start_date_key is None:
        start_date_key = datetime.now(timezone.utc).date().isoformat()
    query = {
        "site_id": self._site,
        "source": "evse",
        "requestId": request_id,
        "start_date": start_date_key,
    }
    if username:
        query["username"] = username
    url = URL(f"{BASE_URL}/service/timeseries/evse/timeseries/daily_energy").with_query(
        query
    )
    headers = partial(self._evse_timeseries_headers, request_id, username)
    try:
        data = await self._json("GET", str(url), headers=headers)
    except aiohttp.ClientResponseError as err:
        if is_evse_timeseries_unavailable_error(err.message, err.status, url):
            raise EVSETimeseriesUnavailable(str(err)) from err
        raise
    return self._normalize_evse_timeseries_payload(data, daily=True)


async def evse_timeseries_lifetime_energy(
    self: EnphaseEVClient,
    *,
    request_id: str | None = None,
    username: str | None = None,
) -> dict[str, dict[str, object]] | None:
    """Return EVSE lifetime timeseries keyed by charger serial."""

    request_id = request_id or str(uuid.uuid4())
    if username is None:
        username = self._session_history_username()
    query = {"site_id": self._site, "source": "evse", "requestId": request_id}
    if username:
        query["username"] = username
    url = URL(
        f"{BASE_URL}/service/timeseries/evse/timeseries/lifetime_energy"
    ).with_query(query)
    headers = partial(self._evse_timeseries_headers, request_id, username)
    try:
        data = await self._json("GET", str(url), headers=headers)
    except aiohttp.ClientResponseError as err:
        if is_evse_timeseries_unavailable_error(err.message, err.status, url):
            raise EVSETimeseriesUnavailable(str(err)) from err
        raise
    return self._normalize_evse_timeseries_payload(data, daily=False)


def hems_lifetime_read_guard(
    self: EnphaseEVClient, is_current: Callable[[], bool]
) -> Callable[[], bool]:
    """Keep optional HEMS reads tied to their original credentials."""

    revision = self.credential_revision

    def read_is_current() -> bool:
        return is_current() and self.credential_revision == revision

    return read_is_current


async def hems_consumption_lifetime(self: EnphaseEVClient) -> JsonDict | None:
    """Return HEMS lifetime consumption buckets when available.

    GET /systems/<site_id>/hems_consumption_lifetime
    """

    url = f"{BASE_URL}/systems/{self._site}/hems_consumption_lifetime"
    try:
        data = await self._json(
            "GET",
            url,
            headers=self._systems_json_headers,
            log_invalid_payload=False,
            allow_reauth=False,
        )
    except Unauthorized:
        _LOGGER.debug(
            "HEMS lifetime endpoint unavailable for site %s (unauthorized)",
            redact_site_id(self._site),
        )
        raise
    except InvalidPayloadError as err:
        if _is_optional_non_json_payload(err):
            _LOGGER.debug(
                "HEMS lifetime endpoint unavailable for site %s (%s)",
                redact_site_id(self._site),
                redact_text(err.summary, site_ids=(self._site,)),
            )
            return None
        self._log_invalid_payload(err)
        raise
    except aiohttp.ClientResponseError as err:
        if err.status in (401, 403):
            _LOGGER.debug(
                "HEMS lifetime endpoint auth failure for site %s (status=%s)",
                redact_site_id(self._site),
                err.status,
            )
            raise
        invalid_site = _is_hems_invalid_site_error(err)
        if err.status == 404 or invalid_site:
            if invalid_site:
                check_enlighten_read_current()
                self._hems_site_supported = False
            _LOGGER.debug(
                "HEMS lifetime endpoint unavailable for site %s (status=%s)",
                redact_site_id(self._site),
                err.status,
            )
            return None
        raise
    check_enlighten_read_current()
    self._hems_site_supported = True
    return self._normalize_lifetime_energy_payload(data)


async def hems_heatpump_state(
    self: EnphaseEVClient, device_uid: str, *, timezone: str | None = None
) -> JsonDict | None:
    """Return HEMS heat-pump runtime state when available."""

    device_uid = str(device_uid or "").strip()
    if not device_uid:
        return None
    url = URL(
        f"https://hems-integration.enphaseenergy.com/api/v1/hems/{self._site}/heatpump/{device_uid}/state"
    )
    if timezone:
        url = url.update_query({"timezone": str(timezone).strip()})
    try:
        data = await self._json(
            "GET",
            str(url),
            headers=self._hems_headers,
            allow_reauth=False,
        )
        self._hems_site_supported = True
    except Unauthorized:
        _LOGGER.debug(
            "HEMS heat pump state endpoint unavailable for site %s (unauthorized)",
            redact_site_id(self._site),
        )
        raise
    except InvalidPayloadError as err:
        if _is_optional_non_json_payload(err):
            _LOGGER.debug(
                "HEMS heat pump state endpoint unavailable for site %s (%s)",
                redact_site_id(self._site),
                redact_text(err.summary, site_ids=(self._site,)),
            )
            return None
        raise
    except aiohttp.ClientResponseError as err:
        if err.status in (401, 403):
            _LOGGER.debug(
                "HEMS heat pump state endpoint auth failure for site %s (status=%s)",
                redact_site_id(self._site),
                err.status,
            )
            raise
        if err.status == 404 or _is_hems_invalid_site_error(err):
            if _is_hems_invalid_site_error(err):
                self._hems_site_supported = False
            _LOGGER.debug(
                "HEMS heat pump state endpoint unavailable for site %s (status=%s)",
                redact_site_id(self._site),
                err.status,
            )
            return None
        raise
    return self._normalize_hems_heatpump_state_payload(data)


async def hems_energy_consumption(
    self: EnphaseEVClient,
    *,
    start_at: str,
    end_at: str,
    timezone: str,
    step: str = "P1D",
) -> JsonDict | None:
    """Return HEMS daily device energy-consumption buckets when available."""

    url = str(
        URL(
            f"https://hems-integration.enphaseenergy.com/api/v1/hems/{self._site}/energy-consumption"
        ).update_query(
            {
                "from": start_at,
                "to": end_at,
                "timezone": timezone,
                "step": step,
            }
        )
    )
    try:
        data = await self._json(
            "GET",
            url,
            headers=self._hems_headers,
            allow_reauth=False,
        )
        self._hems_site_supported = True
    except Unauthorized:
        _LOGGER.debug(
            "HEMS energy consumption endpoint unavailable for site %s (unauthorized)",
            redact_site_id(self._site),
        )
        raise
    except InvalidPayloadError as err:
        if _is_optional_non_json_payload(err):
            _LOGGER.debug(
                "HEMS energy consumption endpoint unavailable for site %s (%s)",
                redact_site_id(self._site),
                redact_text(err.summary, site_ids=(self._site,)),
            )
            return None
        raise
    except aiohttp.ClientResponseError as err:
        if err.status in (401, 403):
            _LOGGER.debug(
                "HEMS energy consumption endpoint auth failure for site %s (status=%s)",
                redact_site_id(self._site),
                err.status,
            )
            raise
        if err.status == 404 or _is_hems_invalid_site_error(err):
            if _is_hems_invalid_site_error(err):
                self._hems_site_supported = False
            _LOGGER.debug(
                "HEMS energy consumption endpoint unavailable for site %s (status=%s)",
                redact_site_id(self._site),
                err.status,
            )
            return None
        raise
    return self._normalize_hems_energy_consumption_payload(data)


async def pv_system_today(
    self: EnphaseEVClient, *, allow_reauth: bool = True
) -> JsonDict | None:
    """Return the site today payload when available."""

    url = f"{BASE_URL}/pv/systems/{self._site}/today"
    try:
        data = await self._json(
            "GET",
            url,
            headers=self._today_json_headers,
            allow_reauth=allow_reauth,
        )
    except Unauthorized:
        if not allow_reauth:
            raise
        _LOGGER.debug(
            "PV site today endpoint unavailable for site %s (unauthorized)",
            redact_site_id(self._site),
        )
        return None
    except InvalidPayloadError as err:
        if _is_optional_non_json_payload(err):
            _LOGGER.debug(
                "PV site today endpoint unavailable for site %s (%s)",
                redact_site_id(self._site),
                redact_text(err.summary, site_ids=(self._site,)),
            )
            return None
        raise
    except aiohttp.ClientResponseError as err:
        if err.status in (401, 403, 404):
            if not allow_reauth and err.status in (401, 403):
                raise
            _LOGGER.debug(
                "PV site today endpoint unavailable for site %s (status=%s)",
                redact_site_id(self._site),
                err.status,
            )
            return None
        raise
    return self._normalize_pv_system_today_payload(data)


async def heat_pump_events_json(
    self: EnphaseEVClient, device_uid: str
) -> JsonDict | list[Any] | None:
    """Return per-device HEMS heat-pump events payload when available."""

    if not str(device_uid or "").strip():
        return None
    url = str(
        URL(f"{BASE_URL}/systems/{self._site}/heat_pump/{device_uid}/events.json")
    )
    try:
        data = await self._json(
            "GET",
            url,
            headers=self._systems_json_headers,
            log_invalid_payload=False,
            allow_reauth=False,
        )
    except Unauthorized:
        _LOGGER.debug(
            "Heat pump events endpoint unavailable for site %s (unauthorized)",
            redact_site_id(self._site),
        )
        raise
    except InvalidPayloadError as err:
        if _is_optional_non_json_payload(err):
            _LOGGER.debug(
                "Heat pump events endpoint unavailable for site %s (%s)",
                redact_site_id(self._site),
                redact_text(err.summary, site_ids=(self._site,)),
            )
            return None
        if _is_optional_html_payload(err):
            raise OptionalEndpointUnavailable(err.summary) from err
        self._log_invalid_payload(err)
        raise
    except aiohttp.ClientResponseError as err:
        if err.status in (401, 403):
            _LOGGER.debug(
                "Heat pump events endpoint auth failure for site %s (status=%s)",
                redact_site_id(self._site),
                err.status,
            )
            raise
        if err.status == 404 or _is_hems_invalid_site_error(err):
            _LOGGER.debug(
                "Heat pump events endpoint unavailable for site %s (status=%s)",
                redact_site_id(self._site),
                err.status,
            )
            return None
        raise
    if isinstance(data, (dict, list)):
        return data
    return None


async def iq_er_events_json(
    self: EnphaseEVClient, device_uid: str
) -> JsonDict | list[Any] | None:
    """Return per-device HEMS IQ Energy Router events payload when available."""

    if not str(device_uid or "").strip():
        return None
    url = str(URL(f"{BASE_URL}/systems/{self._site}/iq_er/{device_uid}/events.json"))
    try:
        data = await self._json(
            "GET",
            url,
            headers=self._systems_json_headers,
            log_invalid_payload=False,
            allow_reauth=False,
        )
    except Unauthorized:
        _LOGGER.debug(
            "IQ Energy Router events endpoint unavailable for site %s (unauthorized)",
            redact_site_id(self._site),
        )
        raise
    except InvalidPayloadError as err:
        if _is_optional_non_json_payload(err):
            _LOGGER.debug(
                "IQ Energy Router events endpoint unavailable for site %s (%s)",
                redact_site_id(self._site),
                redact_text(err.summary, site_ids=(self._site,)),
            )
            return None
        if _is_optional_html_payload(err):
            raise OptionalEndpointUnavailable(err.summary) from err
        self._log_invalid_payload(err)
        raise
    except aiohttp.ClientResponseError as err:
        if err.status in (401, 403):
            _LOGGER.debug(
                "IQ Energy Router events endpoint auth failure for site %s (status=%s)",
                redact_site_id(self._site),
                err.status,
            )
            raise
        if err.status == 404 or _is_hems_invalid_site_error(err):
            _LOGGER.debug(
                "IQ Energy Router events endpoint unavailable for site %s (status=%s)",
                redact_site_id(self._site),
                err.status,
            )
            return None
        raise
    if isinstance(data, (dict, list)):
        return data
    return None


async def summary_v2(self: EnphaseEVClient) -> list[JsonDict] | None:
    """Fetch charger summary v2 list.

    GET /service/evse_controller/api/v2/<site_id>/ev_chargers/summary?filter_retired=true
    Returns a list of charger objects with serialNumber and other properties.
    """
    url = f"{BASE_URL}/service/evse_controller/api/v2/{self._site}/ev_chargers/summary?filter_retired=true"
    try:
        data = await self._json("GET", url, headers=self._today_headers)
    except InvalidPayloadError as err:
        if _is_optional_non_json_payload(err) or _is_optional_html_payload(err):
            raise OptionalEndpointUnavailable(err.summary) from err
        raise
    try:
        rows = data.get("data")
        return cast(list[JsonDict], rows) if isinstance(rows, list) else []
    except Exception:
        return None


async def evse_fw_details(self: EnphaseEVClient) -> list[dict[str, Any]] | None:
    """Fetch EVSE firmware details for the current site.

    GET /service/evse_management/fwDetails/<site_id>
    Returns a list of charger firmware-detail objects keyed by serialNumber.
    """

    url = f"{BASE_URL}/service/evse_management/fwDetails/{self._site}"
    try:
        data = await self._json(
            "GET",
            url,
            headers=self._today_headers,
            mark_payload_success=False,
        )
    except Unauthorized:
        _LOGGER.debug(
            "EVSE firmware details endpoint unavailable for site %s (unauthorized)",
            redact_site_id(self._site),
        )
        return None
    except aiohttp.ClientResponseError as err:
        if err.status in (403, 404):
            _LOGGER.debug(
                "EVSE firmware details endpoint unavailable for site %s (status=%s)",
                redact_site_id(self._site),
                err.status,
            )
            return None
        raise

    endpoint = f"/service/evse_management/fwDetails/{self._site}"
    if data is None:
        self._mark_payload_healthy(endpoint)
        return []
    if isinstance(data, list):
        self._mark_payload_healthy(endpoint)
        return [item for item in data if isinstance(item, dict)]
    raise self._invalid_payload_error(
        endpoint=endpoint,
        summary="EVSE firmware details payload must be a list",
        failure_kind="shape",
        payload=data,
    )


async def evse_feature_flags(
    self: EnphaseEVClient, *, country: str | None = None
) -> JsonDict | None:
    """Return EVSE feature flags and UI gating details for the site.

    GET /service/evse_management/api/v1/config/feature-flags?site_id=<site_id>[&country=<country>]
    """

    url = str(
        URL(
            f"{BASE_URL}/service/evse_management/api/v1/config/feature-flags"
        ).update_query(
            {
                key: value
                for key, value in {
                    "site_id": self._site,
                    "country": country,
                }.items()
                if value is not None
            }
        )
    )
    try:
        data = await self._json("GET", url, headers=self._today_headers)
    except EnphaseLoginWallUnauthorized:
        raise
    except Unauthorized:
        _LOGGER.debug(
            "EVSE feature flags endpoint unavailable for site %s (unauthorized)",
            redact_site_id(self._site),
        )
        return None
    except aiohttp.ClientResponseError as err:
        if err.status in (401, 403, 404):
            _LOGGER.debug(
                "EVSE feature flags endpoint unavailable for site %s (status=%s)",
                redact_site_id(self._site),
                err.status,
            )
            return None
        raise
    return data if isinstance(data, dict) else None


async def devices_inventory(self: EnphaseEVClient) -> JsonDict:
    """Return site device inventory grouped by hardware type.

    GET /app-api/<site_id>/devices.json
    """
    url = f"{BASE_URL}/app-api/{self._site}/devices.json"
    data = await self._json("GET", url, headers=self._history_headers)
    if isinstance(data, dict):
        return data
    return {}


async def phase_map_multiple_envoy(self: EnphaseEVClient) -> JsonDict | None:
    """Return per-gateway phase and topology metadata for the site.

    GET /app-api/<site_id>/phase_map_multiple_envoy
    """

    url = f"{BASE_URL}/app-api/{self._site}/phase_map_multiple_envoy"
    try:
        data = await self._json("GET", url, headers=self._history_headers)
    except InvalidPayloadError as err:
        if _is_optional_non_json_payload(err) or _is_optional_html_payload(err):
            raise OptionalEndpointUnavailable(err.summary) from err
        raise
    return data if isinstance(data, dict) else None


async def devices_tree(self: EnphaseEVClient) -> JsonDict | None:
    """Return the system dashboard device hierarchy when available.

    GET /service/system_dashboard/api_internal/dashboard/sites/<site_id>/devices-tree
    Fallback: GET /pv/systems/<site_id>/system_dashboard/devices-tree
    """

    modern_url = (
        f"{BASE_URL}/service/system_dashboard/api_internal/dashboard/sites/"
        f"{self._site}/devices-tree"
    )
    legacy_url = f"{BASE_URL}/pv/systems/{self._site}/system_dashboard/devices-tree"
    return await self._system_dashboard_get(modern_url, legacy_url)


async def system_dashboard_summary(
    self: EnphaseEVClient, *, allow_reauth: bool = True
) -> JsonDict | None:
    """Return the system dashboard capability summary when available.

    GET /service/system_dashboard/api_internal/cs/sites/<site_id>/summary
    """

    url = (
        f"{BASE_URL}/service/system_dashboard/api_internal/cs/sites/"
        f"{self._site}/summary"
    )
    headers = self._system_dashboard_headers
    try:
        data = await self._json(
            "GET",
            url,
            headers=headers,
            allow_reauth=allow_reauth,
        )
    except Exception as err:  # noqa: BLE001
        if not allow_reauth and (
            isinstance(err, Unauthorized)
            or (
                isinstance(err, aiohttp.ClientResponseError)
                and err.status in (401, 403)
            )
        ):
            raise
        if self._system_dashboard_is_optional_error(err):
            return None
        raise

    if not isinstance(data, dict):
        return None

    self._system_dashboard_summary_payload = dict(data)
    is_hems = data.get("is_hems")
    if isinstance(is_hems, bool):
        self._hems_site_supported = is_hems

    return data


async def system_dashboard_events(self: EnphaseEVClient) -> JsonDict | None:
    """Return current System Dashboard event rows and lookup catalogs.

    GET /service/system_dashboard/api_internal/cs/sites/<site_id>/events
    """

    base_url = URL(
        f"{BASE_URL}/service/system_dashboard/api_internal/cs/sites/"
        f"{self._site}/events"
    )
    query = {
        "range": "today",
        "cassandra_toggle": "false",
        "filter_columns": (
            "serial_number,device_type,event_date,cleared_date,"
            "event_type,event_state,details,updated_at,alarm_id"
        ),
        "serial_numbers": "",
        "type": "table",
        "event_state": "default",
        "per_page": str(_SYSTEM_EVENTS_PAGE_SIZE),
    }
    merged: JsonDict | None = None
    merged_events: list[object] = []
    last_page_full = False
    for page in range(1, _SYSTEM_EVENTS_MAX_PAGES + 1):
        url = str(base_url.update_query({**query, "page": str(page)}))
        try:
            data = await self._json(
                "GET",
                url,
                headers=self._system_dashboard_headers,
            )
        except Exception as err:  # noqa: BLE001
            if self._system_dashboard_is_optional_error(err):
                return None
            raise
        if not isinstance(data, dict):
            return None
        events = data.get("events")
        if not isinstance(events, list):
            return None
        if merged is None:
            merged = dict(data)
        else:
            for key in ("event_types", "event_states", "event_severities"):
                if key not in merged and key in data:
                    merged[key] = data[key]
        merged_events.extend(events)
        last_page_full = len(events) >= _SYSTEM_EVENTS_PAGE_SIZE
        if not last_page_full:
            break
    if merged is None:  # pragma: no cover - loop always executes
        return None
    merged["events"] = merged_events
    merged["_enphase_ev_truncated"] = (
        page == _SYSTEM_EVENTS_MAX_PAGES and last_page_full
    )
    return merged


async def homeowner_events_page(
    self: EnphaseEVClient,
    *,
    next_cursor: str = "start",
    page_size: int = 200,
    locale: str = "en",
) -> JsonDict | None:
    """Return one cursor-paginated homeowner event-history page.

    GET /service/events-platform-service/v1.0/<site_id>/events/homeowner
    """

    url = str(
        URL(
            f"{BASE_URL}/service/events-platform-service/v1.0/"
            f"{self._site}/events/homeowner"
        ).update_query(
            {
                "next": str(next_cursor or "start"),
                "page_size": str(max(1, min(int(page_size), 200))),
                "locale": str(locale or "en"),
            }
        )
    )
    try:
        data = await self._json(
            "GET",
            url,
            headers=self._homeowner_events_headers,
        )
    except Exception as err:  # noqa: BLE001
        if self._system_dashboard_is_optional_error(err) or isinstance(
            err, InvalidPayloadError
        ):
            return None
        raise
    if not isinstance(data, dict) or not isinstance(data.get("events"), list):
        return None
    cursor = data.get("next")
    if cursor is not None and (
        isinstance(cursor, (dict, list, tuple, set, bool)) or not str(cursor).strip()
    ):
        return None
    return data


async def system_dashboard_standing_alarms(self: EnphaseEVClient) -> JsonDict | None:
    """Return current System Dashboard standing alarms.

    GET /service/system_dashboard/api_internal/dashboard/sites/<site_id>/alarms
    """

    base_url = URL(
        f"{BASE_URL}/service/system_dashboard/api_internal/dashboard/sites/"
        f"{self._site}/alarms"
    )
    query = {
        "range": "today",
        "filter_columns": ("id,severity,type,serial_num,description,first_set"),
        "type": "table",
        "per_page": str(_SYSTEM_ALARMS_PAGE_SIZE),
    }
    merged: JsonDict | None = None
    merged_alarms: list[object] = []
    last_page_full = False
    for page in range(1, _SYSTEM_ALARMS_MAX_PAGES + 1):
        url = str(base_url.update_query({**query, "page": str(page)}))
        try:
            data = await self._json(
                "GET",
                url,
                headers=self._system_dashboard_headers,
            )
        except Exception as err:  # noqa: BLE001
            if self._system_dashboard_is_optional_error(err):
                return None
            raise
        if not isinstance(data, dict):
            return None
        alarms = data.get("alarms")
        if not isinstance(alarms, list):
            return None
        if merged is None:
            merged = dict(data)
        merged_alarms.extend(alarms)
        last_page_full = len(alarms) >= _SYSTEM_ALARMS_PAGE_SIZE
        if not last_page_full:
            break
    if merged is None:  # pragma: no cover - loop always executes
        return None
    merged["alarms"] = merged_alarms
    merged["_enphase_ev_truncated"] = (
        page == _SYSTEM_ALARMS_MAX_PAGES and last_page_full
    )
    return merged


async def devices_details(self: EnphaseEVClient, type_key: str) -> JsonDict | None:
    """Return system dashboard per-type device details when available.

    GET /service/system_dashboard/api_internal/dashboard/sites/<site_id>/devices_details?type=<observed_type>
    Fallback: GET /pv/systems/<site_id>/system_dashboard/devices_details?type=<observed_type>
    """

    normalized = _system_dashboard_query_type(type_key)
    if not normalized:
        return None
    modern_url = str(
        URL(
            f"{BASE_URL}/service/system_dashboard/api_internal/dashboard/sites/{self._site}/devices_details"
        ).update_query({"type": normalized})
    )
    legacy_url = str(
        URL(
            f"{BASE_URL}/pv/systems/{self._site}/system_dashboard/devices_details"
        ).update_query({"type": normalized})
    )
    return await self._system_dashboard_get(modern_url, legacy_url)


async def system_dashboard_master_data(self: EnphaseEVClient) -> JsonDict | None:
    """Return the system-dashboard device and parameter catalogs.

    GET /service/system_dashboard/api_internal/cs/sites/<site_id>/data/master-data
    """

    url = (
        f"{BASE_URL}/service/system_dashboard/api_internal/cs/sites/"
        f"{self._site}/data/master-data"
    )
    try:
        data = await self._json("GET", url, headers=self._system_dashboard_headers)
    except Exception as err:  # noqa: BLE001
        if self._system_dashboard_is_optional_error(err):
            return None
        raise
    return data if isinstance(data, dict) else None


async def system_dashboard_envoy_inverters(
    self: EnphaseEVClient, gateway_serial: str
) -> JsonDict | None:
    """Return flattened microinverter inventory for one gateway."""

    serial = str(gateway_serial).strip()
    if not serial:
        return None
    url = str(
        URL(
            f"{BASE_URL}/service/system_dashboard/api_internal/dashboard/sites/"
            f"{self._site}/envoy_inverters"
        ).update_query({"serial_number": serial})
    )
    try:
        data = await self._json("GET", url, headers=self._system_dashboard_headers)
    except Exception as err:  # noqa: BLE001
        if self._system_dashboard_is_optional_error(err):
            return None
        raise
    return data if isinstance(data, dict) else None


async def system_dashboard_data_columns(
    self: EnphaseEVClient, gateway_serial: str
) -> JsonDict | None:
    """Return device-level parameter column metadata for one gateway."""

    serial = str(gateway_serial).strip()
    if not serial:
        return None
    url = str(
        URL(
            f"{BASE_URL}/service/system_dashboard/api_internal/cs/sites/"
            f"{self._site}/data/columns"
        ).update_query({"serial_num": serial, "type": "device_level"})
    )
    try:
        data = await self._json("GET", url, headers=self._system_dashboard_headers)
    except Exception as err:  # noqa: BLE001
        if self._system_dashboard_is_optional_error(err):
            return None
        raise
    return data if isinstance(data, dict) else None


async def system_dashboard_parameter_view(
    self: EnphaseEVClient,
    serial_numbers: list[str] | tuple[str, ...],
    parameter_id: str,
    *,
    per_page: int = 500,
    page: int = 1,
    range_name: str = "today",
    start_date: str = "",
    end_date: str = "",
    sort_by_date: str = "desc",
) -> JsonDict | None:
    """Return one parameter for many devices in a single dashboard request."""

    serials = tuple(
        dict.fromkeys(
            str(serial).strip() for serial in serial_numbers if str(serial).strip()
        )
    )
    parameter = str(parameter_id).strip()
    if not serials or not parameter:
        return None
    url = str(
        URL(
            f"{BASE_URL}/service/system_dashboard/api_internal/cs/sites/"
            f"{self._site}/data/parameter-view"
        ).update_query(
            {
                "serial_numbers": ",".join(serials),
                "per_page": max(1, int(per_page)),
                "page": max(1, int(page)),
                "range": str(range_name),
                "parameter_id": parameter,
                "start_date": str(start_date),
                "end_date": str(end_date),
                "sort_by_date": str(sort_by_date),
            }
        )
    )
    try:
        data = await self._json("GET", url, headers=self._system_dashboard_headers)
    except Exception as err:  # noqa: BLE001
        if self._system_dashboard_is_optional_error(err):
            return None
        raise
    return data if isinstance(data, dict) else None


async def hems_devices(
    self: EnphaseEVClient, *, refresh_data: bool = False
) -> JsonDict | None:
    """Return dedicated HEMS device inventory when available.

    GET https://hems-integration.enphaseenergy.com/api/v1/hems/<site_id>/hems-devices
    """

    url = str(
        URL(
            f"https://hems-integration.enphaseenergy.com/api/v1/hems/{self._site}/hems-devices"
        ).update_query({"refreshData": str(bool(refresh_data)).lower()})
    )
    try:
        data = await self._json(
            "GET",
            url,
            headers=self._hems_headers,
            allow_reauth=False,
        )
        self._hems_site_supported = True
    except Unauthorized:
        _LOGGER.debug(
            "HEMS devices endpoint unavailable for site %s (unauthorized)",
            redact_site_id(self._site),
        )
        raise
    except InvalidPayloadError as err:
        if _is_optional_non_json_payload(err):
            _LOGGER.debug(
                "HEMS devices endpoint unavailable for site %s (%s)",
                redact_site_id(self._site),
                redact_text(err.summary, site_ids=(self._site,)),
            )
            return None
        raise
    except aiohttp.ClientResponseError as err:
        if err.status in (401, 403):
            _LOGGER.debug(
                "HEMS devices endpoint auth failure for site %s (status=%s)",
                redact_site_id(self._site),
                err.status,
            )
            raise
        if err.status == 404 or _is_hems_invalid_site_error(err):
            if _is_hems_invalid_site_error(err):
                self._hems_site_supported = False
            _LOGGER.debug(
                "HEMS devices endpoint unavailable for site %s (status=%s)",
                redact_site_id(self._site),
                err.status,
            )
            return None
        raise
    return data if isinstance(data, dict) else None


async def grid_control_check(self: EnphaseEVClient) -> JsonDict:
    """Return site-level grid control eligibility guard flags.

    GET /app-api/<site_id>/grid_control_check.json
    """

    url = f"{BASE_URL}/app-api/{self._site}/grid_control_check.json"
    data = await self._json("GET", url, headers=self._history_headers)
    if isinstance(data, dict):
        return data
    return {}


async def off_grid_due_to_grid_outage(self: EnphaseEVClient) -> JsonDict:
    """Return live grid-outage/off-grid context for the site.

    GET /app-api/<site_id>/off_grid_due_to_grid_outage
    """

    url = f"{BASE_URL}/app-api/{self._site}/off_grid_due_to_grid_outage"
    data = await self._json("GET", url, headers=self._history_headers)
    if isinstance(data, dict):
        return data
    return {}


async def request_grid_toggle_otp(self: EnphaseEVClient) -> JsonDict:
    """Request OTP delivery for a site grid-mode toggle.

    GET /app-api/<site_id>/grid_toggle_otp.json
    """

    url = f"{BASE_URL}/app-api/{self._site}/grid_toggle_otp.json"
    headers = partial(self._control_request_headers, self._history_headers)
    data = await self._json("GET", url, headers=headers)
    if isinstance(data, dict):
        return data
    return {}


async def validate_grid_toggle_otp(self: EnphaseEVClient, otp: str) -> bool:
    """Validate a grid-mode OTP for the configured site.

    POST /app-api/grid_toggle_otp.json
    """

    url = f"{BASE_URL}/app-api/grid_toggle_otp.json"
    headers = partial(self._control_request_headers, self._history_form_headers)
    payload = {"otp": str(otp), "site_id": str(self._site)}
    data = await self._json("POST", url, data=payload, headers=headers)
    if not isinstance(data, dict):
        return False
    return data.get("valid") is True


async def set_grid_state(
    self: EnphaseEVClient, envoy_serial_number: str, state: int
) -> JsonDict:
    """Submit a grid relay state-change request.

    POST /pv/settings/grid_state.json
    """

    url = f"{BASE_URL}/pv/settings/grid_state.json"
    headers = partial(self._control_request_headers, self._history_form_headers)
    payload = {
        "envoy_serial_number": str(envoy_serial_number),
        "state": int(state),
    }
    data = await self._json("POST", url, data=payload, headers=headers)
    if isinstance(data, dict):
        return data
    return {}


async def log_grid_change(
    self: EnphaseEVClient,
    envoy_serial_number: str,
    old_state: str,
    new_state: str,
) -> JsonDict:
    """Write grid relay transition audit metadata.

    POST /pv/settings/log_grid_change.json
    """

    url = f"{BASE_URL}/pv/settings/log_grid_change.json"
    headers = partial(self._control_request_headers, self._history_form_headers)
    payload = {
        "envoy_serial_number": str(envoy_serial_number),
        "old_state": str(old_state),
        "new_state": str(new_state),
    }
    data = await self._json("POST", url, data=payload, headers=headers)
    if isinstance(data, dict):
        return data
    return {}


async def battery_backup_history(self: EnphaseEVClient) -> JsonDict:
    """Return battery backup outage history for the site.

    GET /app-api/<site_id>/battery_backup_history.json
    """

    url = f"{BASE_URL}/app-api/{self._site}/battery_backup_history.json"
    data = await self._json("GET", url, headers=self._history_headers)
    if isinstance(data, dict):
        return data
    return {}


async def battery_status(self: EnphaseEVClient) -> JsonDict:
    """Return battery status payload used by the Enlighten battery card.

    GET /pv/settings/<site_id>/battery_status.json
    """

    url = f"{BASE_URL}/pv/settings/{self._site}/battery_status.json"
    data = await self._json("GET", url, headers=self._history_headers)
    if isinstance(data, dict):
        return data
    return {}


async def dry_contacts_settings(self: EnphaseEVClient) -> JsonDict:
    """Return dry-contact settings payload used by site settings views.

    GET /pv/settings/<site_id>/dry_contacts
    """

    url = f"{BASE_URL}/pv/settings/{self._site}/dry_contacts"
    data = await self._json("GET", url, headers=self._history_headers)
    if isinstance(data, dict):
        return data
    return {}


async def inverters_inventory(
    self: EnphaseEVClient,
    *,
    limit: int = 1000,
    offset: int = 0,
    search: str = "",
) -> JsonDict:
    """Return site inverter inventory used by legacy microinverter views.

    GET /app-api/<site_id>/inverters.json
    """

    url = URL(f"{BASE_URL}/app-api/{self._site}/inverters.json").with_query(
        {
            "limit": int(limit),
            "offset": int(offset),
            "search": str(search),
        }
    )
    data = await self._json("GET", str(url), headers=self._history_headers)
    if not isinstance(data, dict):
        return {}
    return data


async def inverter_status(self: EnphaseEVClient) -> dict[str, dict[str, Any]]:
    """Return inverter status map keyed by inverter id.

    GET /systems/<site_id>/inverter_status_x.json
    """

    url = f"{BASE_URL}/systems/{self._site}/inverter_status_x.json"
    data = await self._json("GET", url, headers=self._layout_headers)
    if not isinstance(data, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for key, value in data.items():
        if not isinstance(value, dict):
            continue
        key_text = str(key).strip()
        if not key_text:
            continue
        out[key_text] = dict(value)
    return out


async def inverter_production(
    self: EnphaseEVClient,
    *,
    start_date: str,
    end_date: str,
) -> JsonDict:
    """Return inverter production totals for a date range.

    GET /systems/<site_id>/inverter_data_x/energy.json?start_date=...&end_date=...
    """

    url = URL(
        f"{BASE_URL}/systems/{self._site}/inverter_data_x/energy.json"
    ).with_query({"start_date": str(start_date), "end_date": str(end_date)})
    data = await self._json("GET", str(url), headers=self._layout_headers)
    if not isinstance(data, dict):
        return {}
    production_raw = data.get("production")
    production: dict[str, float] = {}
    if isinstance(production_raw, dict):
        for key, value in production_raw.items():
            key_text = str(key).strip()
            if not key_text:
                continue
            try:
                production[key_text] = float(value)
            except (TypeError, ValueError):
                continue
    return {
        "production": production,
        "start_date": data.get("start_date"),
        "end_date": data.get("end_date"),
    }


async def session_history_filter_criteria(
    self: SessionHistoryClient,
    *,
    request_id: str | None = None,
    username: str | None = None,
) -> JsonDict:
    """Fetch session history filter criteria for a site."""

    request_id = request_id or str(uuid.uuid4())
    if username is None:
        username = self._session_history_username()
    query = {"source": "evse", "requestId": request_id}
    if username:
        query["username"] = username
    url = URL(
        f"{BASE_URL}/service/enho_historical_events_ms/{self._site}/filter_criteria"
    ).with_query(query)
    headers = partial(self._session_history_headers, request_id, username)
    return cast(JsonDict, await self._json("GET", str(url), headers=headers))


async def session_history(
    self: SessionHistoryClient,
    sn: str,
    *,
    start_date: str,
    end_date: str | None = None,
    offset: int = 0,
    limit: int = 20,
    timezone: str | None = None,
    request_id: str | None = None,
    username: str | None = None,
) -> JsonDict:
    """Fetch charging sessions for a charger between the provided dates.

    POST /service/enho_historical_events_ms/<site_id>/sessions/<sn>/history
    Dates must be formatted as DD-MM-YYYY in the site locale.
    """
    url = f"{BASE_URL}/service/enho_historical_events_ms/{self._site}/sessions/{sn}/history"
    request_id = request_id or str(uuid.uuid4())
    if username is None:
        username = self._session_history_username()
    payload: dict[str, Any] = {
        "source": "evse",
        "params": {
            "offset": int(offset),
            "limit": int(limit),
            "startDate": start_date,
            "endDate": end_date or start_date,
        },
    }
    if timezone:
        payload["params"]["timezone"] = timezone
    headers = partial(self._session_history_headers, request_id, username)
    try:
        return cast(
            JsonDict, await self._json("POST", url, json=payload, headers=headers)
        )
    except aiohttp.ClientResponseError as err:
        if is_session_history_unavailable_error(err.message, err.status, url):
            raise SessionHistoryUnavailable(str(err)) from err
        raise


async def array_builder_inventory(self: EnphaseEVClient) -> JsonDict:
    """Read array membership and per-inverter continuous AC capacity."""
    url = f"{BASE_URL}/service/builder/api/v3/systems/{self._site}/arrays"
    data = await self._json(
        "GET", url, headers=self._layout_headers, allow_reauth=False
    )
    if not isinstance(data, dict):
        return {}
    return data


async def array_panel_ratings(self: EnphaseEVClient) -> dict[str, float | None]:
    """Read configured per-array STC ratings without retaining sensitive HTML."""
    from ..array_capacity import PanelRatingsParser

    html = await self._text(
        "GET",
        f"{BASE_URL}/systems/{self._site}/details",
        headers={"Accept": "text/html,application/xhtml+xml", "X-Requested-With": None},
        allow_reauth=False,
        use_cookie_header_only=True,
    )
    parser = PanelRatingsParser()
    parser.feed(html)
    return parser.ratings


async def site_bootstrap(self: EnphaseEVClient) -> JsonDict:
    """Read site context; callers must discard personal bootstrap fields."""
    data = await self._json(
        "GET",
        f"{BASE_URL}/app-api/{self._site}/data.json?app=1&device_status=non_retired&is_mobile=0",
        headers=self._system_dashboard_headers,
        allow_reauth=False,
    )

    if not isinstance(data, dict):
        raise ValueError("Invalid site bootstrap response")
    return dict(data)
