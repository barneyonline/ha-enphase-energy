"""Read-only IQ Gateway software-update progress monitoring."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import TYPE_CHECKING, Any, NamedTuple

from homeassistant.util import dt as dt_util

from .cloud_retry import retry_after_delay
from .log_redaction import redact_text
from .parsing_helpers import coerce_optional_text as _text
from .sensor_snapshot_helpers import parse_gateway_timestamp
from .runtime_helpers import (
    iso_or_none as _iso_or_none,
    monotonic_deadline_to_utc_iso as _mono_to_utc_iso,
)

if TYPE_CHECKING:
    from .coordinator import EnphaseCoordinator

_LOGGER = logging.getLogger(__name__)

GATEWAY_UPDATE_IDLE_TTL_SECONDS = 15 * 60
GATEWAY_UPDATE_ACTIVE_TTL_SECONDS = 30
GATEWAY_UPDATE_RETRY_BACKOFF_SECONDS = 15 * 60
GATEWAY_UPDATE_FETCH_TIMEOUT_SECONDS = 15
GATEWAY_UPDATE_MAX_COMPONENTS = 32
GATEWAY_UPDATE_MAX_DEVICE_STATUSES = 32
GATEWAY_UPDATE_MAX_STATUS_TEXT = 160

_CURRENT_RELEASE_STATUSES = frozenset(
    {"up-to-date", "up to date", "software is up to date"}
)
# Confirmation is stricter than progress detection. Unrecognized messages
# cannot corroborate a site confirmation. Enphase includes firmware_images
# labels alongside completed component records (6 = Finished Hash Match).
_CONFIRMATION_COMPATIBLE_STATUSES = _CURRENT_RELEASE_STATUSES | {
    "idle",
    "complete",
    "completed",
    "done",
    "success",
    "finished",
    "firmware_images",
    "finished hash match",
    "0",
    "6",
}

_ACTIVE_STATUS_WORDS = (
    "download",
    "install",
    "transfer",
    "update",
    "updating",
    "upgrade",
    "in progress",
)
_NON_PROGRESS_TERMINAL_STATUS_WORDS = (
    *_CURRENT_RELEASE_STATUSES,
    "done",
    "fail",
    "error",
    "cancel",
    "idle",
    "success",
)
_DURATION_PART_RE = re.compile(
    r"(?P<value>\d+(?:\.\d+)?)\s*(?P<unit>days?|d|hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)",
    re.IGNORECASE,
)


class GatewaySoftwareUpdateManager:
    """Cache sanitized gateway update progress with stale-on-error behavior."""

    @classmethod
    def for_coordinator(cls, coord: EnphaseCoordinator) -> GatewaySoftwareUpdateManager:
        """Bind all three gateway inputs to the same live inventory."""
        return cls(
            lambda: coord.client,
            lambda: coord.inventory_view.type_device_serial_number("envoy"),
            version_getter=lambda: coord.inventory_view.type_device_sw_version("envoy"),
        )

    def __init__(
        self,
        client_getter: Callable[[], Any],
        serial_getter: Callable[[], str | None],
        *,
        version_getter: Callable[[], str | None] = lambda: None,
        idle_ttl_seconds: int = GATEWAY_UPDATE_IDLE_TTL_SECONDS,
        active_ttl_seconds: int = GATEWAY_UPDATE_ACTIVE_TTL_SECONDS,
        retry_backoff_seconds: int = GATEWAY_UPDATE_RETRY_BACKOFF_SECONDS,
        fetch_timeout_seconds: int = GATEWAY_UPDATE_FETCH_TIMEOUT_SECONDS,
    ) -> None:
        self._client_getter = client_getter
        self._serial_getter = serial_getter
        self._version_getter = version_getter
        self._idle_ttl_seconds = max(60, int(idle_ttl_seconds))
        self._active_ttl_seconds = max(15, int(active_ttl_seconds))
        self._retry_backoff_seconds = max(60, int(retry_backoff_seconds))
        self._fetch_timeout_seconds = max(5, int(fetch_timeout_seconds))

        self._status: dict[str, Any] | None = None
        self._status_serial: str | None = None
        self._status_version: str | None = None
        self._expires_mono = 0.0
        self._provider_retry_until = 0.0
        self._last_fetch_utc: datetime | None = None
        self._last_success_utc: datetime | None = None
        self._last_error: str | None = None
        self._using_stale = False
        self._lock = asyncio.Lock()

    @property
    def cached_status(self) -> dict[str, Any] | None:
        """Return the current normalized status."""
        return self._status

    @property
    def next_refresh_seconds(self) -> float:
        """Wake for report expiry without bypassing the network cache."""
        delay = max(1.0, self._expires_mono - time.monotonic())
        remaining = self._confirmation_remaining()
        return min(delay, remaining) if remaining > 0 else delay

    async def async_get_status(
        self, *, force_refresh: bool = False
    ) -> dict[str, Any] | None:
        """Fetch and normalize one live-debug update message."""
        if not force_refresh and time.monotonic() < self._expires_mono:
            return self._status
        async with self._lock:
            now = time.monotonic()
            if now < (
                self._provider_retry_until if force_refresh else self._expires_mono
            ):
                return self._status

            self._last_fetch_utc = dt_util.utcnow()
            serial: str | None = None
            try:
                client = self._client_getter()
                serial = _text(self._serial_getter())
                if client is None:
                    raise RuntimeError("client unavailable")
                if serial is None:
                    raise RuntimeError("gateway serial unavailable")
                version = _text(self._version_getter())
                payload = await asyncio.wait_for(
                    client.site_livestream_payload(
                        serial,
                        live_debug=True,
                        timeout_s=float(self._fetch_timeout_seconds),
                    ),
                    timeout=float(self._fetch_timeout_seconds + 2),
                )
                status = normalize_gateway_software_update(
                    payload,
                    identifiers=(serial,),
                )
                if status is None:
                    raise RuntimeError("software-update status unavailable")
            except Exception as err:  # noqa: BLE001
                self._last_error = redact_text(
                    err,
                    identifiers=(serial,) if serial else (),
                )
                self._using_stale = self._status is not None
                failed_at = time.monotonic()
                self._provider_retry_until = failed_at + (retry_after_delay(err) or 0.0)
                self._expires_mono = max(
                    failed_at + self._retry_backoff_seconds, self._provider_retry_until
                )
                _LOGGER.debug(
                    "Gateway software-update progress refresh failed: %s",
                    self._last_error,
                )
                return self._status

            self._status = status
            self._status_serial = serial
            self._status_version = version
            self._last_success_utc = dt_util.utcnow()
            self._last_error = None
            self._using_stale = False
            ttl = (
                self._active_ttl_seconds
                if status.get("in_progress") is True
                else self._idle_ttl_seconds
            )
            self._expires_mono = time.monotonic() + ttl
            return self._status

    @property
    def confirms_current_release(self) -> bool:
        """Only a fresh, explicit gateway confirmation can replace a missing release."""
        return self._confirmation_remaining() > 0

    def _confirmation_remaining(self) -> float:
        status = self._status
        remaining = self._expires_mono - time.monotonic()
        if (
            not status
            or self._using_stale
            or remaining <= 0
            or self._status_serial != _text(self._serial_getter())
            or self._status_version is None
            or self._status_version != _text(self._version_getter())
            or status["in_progress"] is not False
            or not _explicitly_current(status["current_status_text"])
        ):
            return 0.0
        stamp = status["last_reported_at"]
        if stamp is None:
            return remaining
        reported = parse_gateway_timestamp(stamp)
        if reported is None:
            return 0.0
        age = (dt_util.utcnow() - reported).total_seconds()
        return min(remaining, self._idle_ttl_seconds - age) if age >= -60 else 0.0

    def status_snapshot(self) -> dict[str, Any]:
        """Return diagnostics-safe cache metadata."""
        try:
            expires_utc = _mono_to_utc_iso(self._expires_mono)
        except OverflowError:
            expires_utc = None
        return {
            "cache_expires_utc": expires_utc,
            "last_fetch_utc": _iso_or_none(self._last_fetch_utc),
            "last_success_utc": _iso_or_none(self._last_success_utc),
            "last_error": self._last_error,
            "using_stale": self._using_stale,
        }


def normalize_gateway_software_update(
    payload: Any,
    *,
    identifiers: tuple[object, ...] = (),
) -> dict[str, Any] | None:
    """Extract sanitized software-update fields from a live-debug message."""
    if not isinstance(payload, Mapping):
        return None

    sites = _mapping_list(payload.get("site"))
    if not sites:
        return None
    site = sites[0]
    reports = _mapping_list(site.get("site_update_info"))
    update_info = reports[0] if reports else None
    components, device_statuses, e3_progress = _normalize_device_updates(
        payload.get("devices"), identifiers=identifiers
    )
    if update_info is None and not components and not device_statuses:
        return None

    current_status = _number_or_text(
        update_info.get("Current_Status") if update_info else None,
        identifiers=identifiers,
    )
    current_status_text = _safe_text(
        update_info.get("Current_Status_str") if update_info else None,
        identifiers=identifiers,
    )
    last_status = _number_or_text(
        update_info.get("Last_Status") if update_info else None,
        identifiers=identifiers,
    )
    last_status_text = _safe_text(
        update_info.get("Last_Status_str") if update_info else None,
        identifiers=identifiers,
    )
    estimated = _safe_text(
        update_info.get("Estimated Time Left") if update_info else None,
        identifiers=identifiers,
        max_length=80,
    )
    total = _safe_text(
        update_info.get("Total Duration") if update_info else None,
        identifiers=identifiers,
        max_length=80,
    )
    installed_image_version = _safe_text(
        update_info.get("Current essimg version") if update_info else None,
        identifiers=identifiers,
        max_length=80,
    )
    # Confirmation requires an unambiguous site report and complete device lists.
    incomplete_status = (
        len(sites) > 1
        or len(reports) > 1
        or len(components) > GATEWAY_UPDATE_MAX_COMPONENTS
        or len(device_statuses) > GATEWAY_UPDATE_MAX_DEVICE_STATUSES
    )
    progress = _gateway_progress(components, e3_progress)
    in_progress = _update_in_progress(
        current_status=current_status,
        current_status_text=current_status_text,
        device_statuses=device_statuses,
        components=components,
        progress=progress,
    )
    if (
        incomplete_status
        and _explicitly_current(current_status_text)
        and not in_progress
    ):
        # The omitted items could still be installing.
        in_progress = None
    components = components[:GATEWAY_UPDATE_MAX_COMPONENTS]
    device_statuses = device_statuses[:GATEWAY_UPDATE_MAX_DEVICE_STATUSES]

    return {
        "current_status": current_status,
        "current_status_text": current_status_text,
        "last_status": last_status,
        "last_status_text": last_status_text,
        "estimated_time_left": estimated,
        "estimated_time_left_seconds": duration_seconds(estimated),
        "total_duration": total,
        "total_duration_seconds": duration_seconds(total),
        "installed_image_version": installed_image_version,
        "last_reported_at": _safe_text(
            site.get("timestamp"), identifiers=identifiers, max_length=80
        ),
        "device_statuses": device_statuses,
        "component_updates": components,
        "e3_progress": e3_progress,
        "transfer_speed_bps": _transfer_speed(components),
        "in_progress": in_progress,
        "update_percentage": progress.percentage if in_progress is True else None,
    }


def duration_seconds(value: Any) -> int | None:
    """Convert common live-debug duration strings to whole seconds."""
    text = _text(value)
    if text is None:
        return None
    if text.isdigit():
        return int(text)
    colon_parts = text.split(":")
    if len(colon_parts) in (2, 3) and all(
        part.strip().isdigit() for part in colon_parts
    ):
        numbers = [int(part) for part in colon_parts]
        if len(numbers) == 2:
            return numbers[0] * 60 + numbers[1]
        return numbers[0] * 3600 + numbers[1] * 60 + numbers[2]

    seconds = 0.0
    matches = list(_DURATION_PART_RE.finditer(text))
    if not matches:
        return None
    for match in matches:
        amount = float(match.group("value"))
        unit = match.group("unit").lower()
        if unit.startswith("d"):
            seconds += amount * 86400
        elif unit.startswith("h"):
            seconds += amount * 3600
        elif unit.startswith("m"):
            seconds += amount * 60
        else:
            seconds += amount
    return round(seconds)


def _mapping_list(value: Any) -> list[Mapping[str, Any]]:
    if isinstance(value, Mapping):
        return [value]
    if isinstance(value, list):
        return [item for item in value if isinstance(item, Mapping)]
    return []


def _safe_text(
    value: Any,
    *,
    identifiers: tuple[object, ...] = (),
    max_length: int = GATEWAY_UPDATE_MAX_STATUS_TEXT,
) -> str | None:
    text = _text(value)
    if text is None:
        return None
    return redact_text(text, identifiers=identifiers, max_length=max_length) or None


def _number_or_text(
    value: Any,
    *,
    identifiers: tuple[object, ...] = (),
) -> int | float | str | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return value
    return _safe_text(value, identifiers=identifiers)


def _normalize_device_updates(
    devices_value: Any,
    *,
    identifiers: tuple[object, ...] = (),
) -> tuple[list[dict[str, Any]], list[str], float | None]:
    components: list[dict[str, Any]] = []
    statuses: list[str] = []
    e3_progress: float | None = None
    for device in _mapping_list(devices_value):
        update_info = device.get("update_info")
        parts = update_info if isinstance(update_info, list) else [update_info]
        for part in parts:
            for item in part if isinstance(part, list) else [part]:
                if isinstance(item, str):
                    status = _safe_text(item, identifiers=identifiers)
                    if status and len(statuses) <= GATEWAY_UPDATE_MAX_DEVICE_STATUSES:
                        statuses.append(status)
                elif isinstance(item, Mapping):
                    progress = _percentage(item.get("e3_progress"))
                    if progress is not None and (
                        e3_progress is None
                        or (_partial_progress(progress), progress)
                        > (_partial_progress(e3_progress), e3_progress)
                    ):
                        e3_progress = progress
                    if len(components) <= GATEWAY_UPDATE_MAX_COMPONENTS:
                        component = _normalize_component(item, identifiers=identifiers)
                        if component is not None:
                            components.append(component)
    return components, statuses, e3_progress


def _normalize_component(
    value: Mapping[str, Any],
    *,
    identifiers: tuple[object, ...] = (),
) -> dict[str, Any] | None:
    component = {
        "name": _safe_text(value.get("name"), identifiers=identifiers),
        "type": _safe_text(value.get("type"), identifiers=identifiers),
        "status": _number_or_text(value.get("status"), identifiers=identifiers),
        "status_text": _safe_text(value.get("status_str"), identifiers=identifiers),
        "progress": _percentage(value.get("progress")),
        "latest_speed_bps": _non_negative_number(value.get("latest_speed_bps")),
    }
    return component if any(item is not None for item in component.values()) else None


def _non_negative_number(value: Any) -> int | float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number < 0:
        return None
    return int(number) if number.is_integer() else number


def _percentage(value: Any) -> float | None:
    if isinstance(value, str):
        value = value.strip().rstrip("%")
    number = _non_negative_number(value)
    if number is None:
        return None
    return float(min(100, number))


def _partial_progress(value: float | None) -> bool:
    return value is not None and 0 < value < 100


class _GatewayProgress(NamedTuple):
    """Keep activity independent of rounded display percentages."""

    percentage: float | None
    active: bool


def _gateway_progress(
    components: list[dict[str, Any]], e3_progress: float | None
) -> _GatewayProgress:
    if _partial_progress(e3_progress):
        return _GatewayProgress(e3_progress, True)
    values: list[float] = [
        float(progress)
        for component in components
        if isinstance((progress := component.get("progress")), (int, float))
    ]
    active = any(_partial_progress(value) for value in values)
    if e3_progress is not None and not active:
        return _GatewayProgress(e3_progress, False)
    if not values:
        return _GatewayProgress(None, False)
    average = round(sum(values) / len(values), 1)
    # Rounding must not turn an active component into an idle or finished one.
    return _GatewayProgress(min(99.9, max(0.1, average)) if active else average, active)


def _transfer_speed(components: list[dict[str, Any]]) -> int | float | None:
    values = [
        component["latest_speed_bps"]
        for component in components
        if isinstance(component.get("latest_speed_bps"), (int, float))
    ]
    return sum(values) if values else None


def _explicitly_current(text: str | None) -> bool:
    return text is not None and text.casefold() in _CURRENT_RELEASE_STATUSES


def _terminal_status(value: str | None) -> bool:
    text = value.casefold() if value else ""
    return any(word in text for word in _NON_PROGRESS_TERMINAL_STATUS_WORDS)


def _update_in_progress(
    *,
    current_status: int | float | str | None,
    current_status_text: str | None,
    device_statuses: list[str],
    components: list[dict[str, Any]],
    progress: _GatewayProgress,
) -> bool | None:
    current = _explicitly_current(current_status_text)
    # An average of idle (0) and finished (100) components is not activity.
    if progress.active:
        return current or not _terminal_status(current_status_text)
    # A site-level confirmation cannot override active component work.
    current_state = None if current else _classify_status_text(current_status_text)
    if current_state is not None:
        return current_state
    other_texts = [*device_statuses]
    if isinstance(current_status, str):
        # Site codes and component codes have different meanings.
        if current_status.isdecimal():
            current_status = int(current_status)
        else:
            other_texts.append(current_status)
    other_texts.extend(
        text
        for component in components
        for key in ("status_text", "status")
        if (text := _text(component.get(key))) is not None
    )
    other_states = [
        state
        for text in other_texts
        if (state := _classify_status_text(text)) is not None
    ]
    if any(other_states):
        return True
    if (
        current
        and isinstance(current_status, int | float)
        and current_status not in (0, 9)
    ):
        return None
    if current and any(
        text.casefold() not in _CONFIRMATION_COMPATIBLE_STATUSES for text in other_texts
    ):
        # A stopped or failed update does not confirm the installed release.
        return None
    if other_states:
        return False
    if current or current_status == 0 or progress.percentage == 100:
        return False
    return None


def _classify_status_text(value: str | None) -> bool | None:
    if _terminal_status(value):
        return False
    text = value.casefold() if value else ""
    if any(
        _partial_progress(float(number))
        for number in re.findall(r"(\d+(?:\.\d+)?)\s*%", text)
    ):
        return True
    if re.search(r"\b(?:incomplete|not complete)\b", text):
        return None
    if re.search(r"\bcomplete(?:d)?\b", text):
        return False
    if text == "running" or any(word in text for word in _ACTIVE_STATUS_WORDS):
        return True
    return None
