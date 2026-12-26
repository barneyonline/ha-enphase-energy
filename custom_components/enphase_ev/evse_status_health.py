"""Isolate EVSE server failures and retain bounded, credential-free evidence."""

from __future__ import annotations

import logging
import asyncio
from collections.abc import Callable, Mapping
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from types import MappingProxyType
from typing import Any, TypeVar, cast

import aiohttp
from homeassistant.core import HomeAssistant, callback as ha_callback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .cloud_retry import retry_after_delay, transient_backoff_delay
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)
_CallbackT = TypeVar("_CallbackT", bound=Callable[..., object])
callback = cast(Callable[[_CallbackT], _CallbackT], ha_callback)
_HISTORY_LIMIT = 16
_ERROR_CODES = frozenset(
    {"INTERNAL_SERVER_ERROR", "SERVICE_UNAVAILABLE", "GATEWAY_TIMEOUT", "BAD_GATEWAY"}
)
_REQUEST_ID = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)


def _timestamp(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    parsed = dt_util.parse_datetime(value)
    return parsed.isoformat() if parsed is not None and parsed.tzinfo else None


def _safe_record(value: object) -> dict[str, object] | None:
    """Allow only known fields and constrained values, including on restore."""
    if not isinstance(value, dict):
        return None
    stamp = _timestamp(value.get("failed_at"))
    status = value.get("http_status")
    if stamp is None or type(status) is not int or not 500 <= status < 600:
        return None
    code = value.get("error_code")
    request_id = value.get("request_id")
    return {
        "endpoint": "charger_status",
        "failed_at": stamp,
        "http_status": status,
        "next_retry_utc": _timestamp(value.get("next_retry_utc")),
        "error_code": code if isinstance(code, str) and code in _ERROR_CODES else None,
        "request_id": (
            request_id
            if isinstance(request_id, str) and _REQUEST_ID.fullmatch(request_id)
            else None
        ),
    }


def _store(hass: HomeAssistant, identity: str) -> Store[dict[str, Any]]:
    return Store(hass, 1, f"{DOMAIN}.evse_status_health.{identity}")


@dataclass(frozen=True, slots=True)
class EvseStatusIncident:
    """Transfer the incident start along with its full failure count on reload."""

    until: float
    failures: int
    started: datetime | None


@dataclass(frozen=True, slots=True)
class EvseStatusHandoff:
    """The latest status incident or recovery, even if storage is behind."""

    incident: EvseStatusIncident | None
    last_success_utc: str | None
    history: tuple[Mapping[str, object], ...]


@dataclass(slots=True)
class _StatusOutage:
    """Track a server outage independently of retry timers and publication."""

    started: datetime | None = None
    failures: int = 0

    def log_recovery(self, now: datetime) -> None:
        if self.started is None:
            # Legacy storage has only a bounded history spanning multiple outages.
            _LOGGER.info("EV charger status recovered")
            return
        _LOGGER.info(
            "EV charger status recovered after %d seconds (failed requests: %d)",
            max(0, int((now - self.started).total_seconds())),
            self.failures,
        )


async def async_load_status_history(
    hass: HomeAssistant, identity: str
) -> dict[str, Any]:
    """Read safe incident evidence even when config-entry setup is retrying."""
    history, _ = await _async_load(hass, identity)
    return history


async def _async_load(
    hass: HomeAssistant, identity: str
) -> tuple[dict[str, Any], _StatusOutage | None]:
    try:
        saved = await _store(hass, identity).async_load()
    except Exception:
        _LOGGER.warning("Unable to restore charger-status incident history")
        return {}, None
    if not isinstance(saved, dict):
        return {}, None
    values = saved.get("failures")
    records = values[-_HISTORY_LIMIT:] if isinstance(values, list) else []
    history = {
        "last_success_utc": _timestamp(saved.get("last_success_utc")),
        "next_retry_utc": _timestamp(saved.get("next_retry_utc")),
        "failures": [record for value in records if (record := _safe_record(value))],
    }
    started = _timestamp(saved.get("outage_started_utc"))
    count = saved.get("outage_failures")
    if type(count) is int and count > 0:
        # A reload handoff can retain a count without the original start time.
        return history, _StatusOutage(
            dt_util.parse_datetime(started) if started else None, count
        )
    return history, None


@dataclass(frozen=True, slots=True)
class EvseStatusObservation:
    """Current charger-status diagnostics exposed to entities."""

    available: bool = True
    last_success_utc: str | None = None
    next_retry_utc: datetime | None = None
    http_status: int | None = None


class EvseStatusHealth:
    """Own only charger-status cooldown; sibling refreshes remain independent."""

    def __init__(self, coordinator: Any) -> None:
        self.coordinator = coordinator
        entry = getattr(coordinator, "config_entry", None)
        self.identity = getattr(entry, "entry_id", coordinator.site_id)
        self.available = True
        self.last_success_utc: str | None = None
        self.next_retry_utc: datetime | None = None
        self._next_retry_mono: float | None = None
        self._failures: list[dict[str, object]] = []
        self._outage: _StatusOutage | None = None
        self._handoff: EvseStatusHandoff | None = None
        self._cancel: Callable[[], None] | None = None

    @property
    def cooldown_active(self) -> bool:
        return (
            self._next_retry_mono is not None
            and time.monotonic() < self._next_retry_mono
        )

    @property
    def observation(self) -> EvseStatusObservation:
        """Capture the current status without copying persisted incidents."""
        return EvseStatusObservation(
            available=self.available,
            last_success_utc=self.last_success_utc,
            next_retry_utc=self.next_retry_utc if self.cooldown_active else None,
            http_status=(
                cast(int, self._failures[-1]["http_status"])
                if self._failures and not self.available
                else None
            ),
        )

    def diagnostics(self) -> dict[str, object]:
        status = self.observation
        return {
            "endpoint": "charger_status",
            "available": status.available,
            "last_success_utc": status.last_success_utc,
            "next_retry_utc": (
                status.next_retry_utc.isoformat() if status.next_retry_utc else None
            ),
            "http_status": status.http_status,
            "failures": [dict(record) for record in self._failures],
        }

    def capture_handoff(self) -> EvseStatusHandoff | None:
        """Preserve a suspended incident while charger polling is disabled."""
        if not self.coordinator._evse_status_refresh_enabled():
            return self._handoff
        incident = None
        if self._outage is not None:
            incident = EvseStatusIncident(
                self._next_retry_mono or time.monotonic(),
                self._outage.failures,
                self._outage.started,
            )
        return EvseStatusHandoff(
            incident,
            self.last_success_utc,
            tuple(MappingProxyType(dict(record)) for record in self._failures),
        )

    def restore_handoff(self, handoff: EvseStatusHandoff) -> None:
        """Restore the latest incident or recovery before publishing cached data."""
        self._handoff = handoff
        self.last_success_utc = handoff.last_success_utc
        self._failures = [dict(record) for record in handoff.history]
        incident = handoff.incident
        if incident is not None and self.coordinator._evse_status_refresh_enabled():
            self._restore_outage(
                _StatusOutage(incident.started, incident.failures),
                incident.until - time.monotonic(),
            )

    async def async_restore(self) -> None:
        if self._handoff is None:
            saved, outage = await _async_load(self.coordinator.hass, self.identity)
            if not self.coordinator.runtime_active:
                return
            self.last_success_utc = saved.get("last_success_utc")
            self._failures = saved.get("failures", [])
        if not self.coordinator._evse_status_refresh_enabled():
            self.available = True
            self._outage = None
            self.stop()
            self.coordinator.diagnostics.clear_evse_status_issue()
            return
        # A reload already restored the incident or a newer recovery.
        if self._handoff is not None:
            self._handoff = None
            return
        value = saved.get("next_retry_utc")
        if value is None or not self._failures:
            return
        deadline = dt_util.parse_datetime(value)
        assert deadline is not None
        self._restore_outage(
            outage or _StatusOutage(), (deadline - dt_util.utcnow()).total_seconds()
        )

    def _restore_outage(self, outage: _StatusOutage, remaining: float) -> None:
        """Keep the retry stage even when the next attempt is already due."""
        self.available = False
        self._outage = outage
        if remaining > 0:
            self._schedule(remaining)

    async def async_failure(self, error: aiohttp.ClientResponseError) -> None:
        if not self.coordinator.runtime_active:
            raise asyncio.CancelledError
        first_failure = self._outage is None
        self.available = False
        now = dt_util.utcnow()
        self._outage = self._outage or _StatusOutage(now)
        self._outage.failures += 1
        # Server errors differ from account-wide 429 limits. Bound locally chosen
        # recovery delays to ten minutes, while respecting longer provider waits.
        delay = transient_backoff_delay(
            self._outage.failures, max_multiplier=1.25, capped_range=(480.0, 600.0)
        )
        delay = max(delay, retry_after_delay(error) or 0.0)
        self._schedule(delay)
        assert self.next_retry_utc is not None
        _LOGGER.log(
            logging.WARNING if first_failure else logging.DEBUG,
            "EV charger status unavailable (HTTP %s). Next retry at %s",
            error.status,
            self.next_retry_utc.isoformat(),
        )
        record = _safe_record(
            {
                "failed_at": now.isoformat(),
                "http_status": error.status,
                "next_retry_utc": self.next_retry_utc.isoformat(),
                "error_code": getattr(error, "enphase_error_status", None),
                "request_id": (
                    error.headers.get("X-Request-ID") if error.headers else None
                ),
            }
        )
        assert record is not None
        self._failures = [*self._failures, record][-_HISTORY_LIMIT:]
        await self._async_save()

    async def async_success(self, *, publish: bool = True) -> None:
        if not self.coordinator.runtime_active:
            raise asyncio.CancelledError
        recovered = not self.available
        now = dt_util.utcnow()
        self.last_success_utc = now.isoformat()
        self.stop()
        # Endpoint recovery precedes publication during a cached reload.
        if self._outage is not None:
            self._outage.log_recovery(now)
            self._outage = None
        if recovered:
            await self._async_save()
        if publish:
            self.publish_success()

    def publish_success(self) -> None:
        """Enable published charger readings after recovery work completes."""
        self.available = True

    async def _async_save(self) -> None:
        try:
            await _store(self.coordinator.hass, self.identity).async_save(
                {
                    "outage_started_utc": (
                        self._outage.started.isoformat()
                        if self._outage and self._outage.started
                        else None
                    ),
                    "outage_failures": (self._outage.failures if self._outage else 0),
                    "last_success_utc": self.last_success_utc,
                    "next_retry_utc": (
                        self.next_retry_utc.isoformat() if self.next_retry_utc else None
                    ),
                    "failures": self._failures,
                }
            )
        except Exception:
            _LOGGER.warning("Unable to save charger-status incident history")
        if not self.coordinator.runtime_active:
            raise asyncio.CancelledError

    def _schedule(self, delay: float) -> None:
        self.stop()
        self.next_retry_utc = dt_util.utcnow() + timedelta(seconds=delay)
        self._next_retry_mono = time.monotonic() + delay

        @callback
        def retry(_now: datetime) -> None:
            self._cancel = None
            self._next_retry_mono = None
            self.next_retry_utc = None
            if self.coordinator.runtime_active:
                self.coordinator._start_backoff_refresh()

        self._cancel = async_call_later(self.coordinator.hass, delay, retry)

    def stop(self) -> None:
        """Retire the timer without changing persisted incident evidence."""
        if self._cancel is not None:
            self._cancel()
            self._cancel = None
        self.next_retry_utc = None
        self._next_retry_mono = None
