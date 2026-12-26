"""Opt-in installer Export Limit controls and configuration verification."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from hashlib import sha256
import logging
import math
import time
from typing import TYPE_CHECKING, Any, NoReturn, cast
from weakref import WeakValueDictionary

import aiohttp
from homeassistant.exceptions import ConfigEntryAuthFailed, ServiceValidationError
from homeassistant.helpers.storage import Store
from homeassistant.helpers import issue_registry as ir

from .api import ActivationAccessDenied, OptionalEndpointUnavailable, Unauthorized
from .api_client.common import (
    enlighten_optional_read_scope,
    runtime_read_scope,
)
from .api_client.errors import (
    ActivationReadDeferred,
    ActivationSessionExpired,
    EnphaseLoginWallUnauthorized,
    UnclassifiedForbiddenResponse,
    provider_status_received,
)
from .runtime_health import request_session_reauthentication
from .api_client.export_limit_surface import (
    ExportLimitRead,
    SiteLimit,
    InvalidExportLimitForm,
    form_matches_configuration,
    export_limit_read_scope,
)
from .cloud_retry import (
    retry_after_delay,
    transient_backoff_delay,
    transient_read_error,
)
from .const import (
    DOMAIN,
    OPT_EXPORT_LIMIT_CONTROLS_ENABLED,
    OPT_EXPORT_LIMIT_SLEW_RATE,
    BATTERY_PROFILE_PENDING_TIMEOUT_S,
    DEFAULT_FAST_POLL_INTERVAL,
    DEFAULT_SLOW_POLL_INTERVAL,
    OPT_FAST_POLL_INTERVAL,
    OPT_SLOW_POLL_INTERVAL,
)
from .control_updates import FAILURE_DISPLAY_S
from .device_types import member_is_retired
from .runtime_helpers import normalize_poll_intervals
from .repair_issues import entry_issue_kwargs
from .storage import AcknowledgedStore, async_finish_storage_operation

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

OBSERVATION_SECONDS = BATTERY_PROFILE_PENDING_TIMEOUT_S
_PROLONGED_UNCONFIRMED_SECONDS = 1800.0
_STORAGE_PREFIX = f"{DOMAIN}.export_limit"
_ENTRY_LOCKS = f"{_STORAGE_PREFIX}.locks"
_LOGGER = logging.getLogger(__name__)
_MAX_READBACK_AGE = 600.0
_MAX_RETRY_DELAY = 300.0
_READ_FAILURES = (
    aiohttp.ClientError,
    ConfigEntryAuthFailed,
    InvalidExportLimitForm,
    OptionalEndpointUnavailable,
    OSError,
    Unauthorized,
)


async def async_clear_export_limit_entry_access(
    hass: HomeAssistant, entry_id: str
) -> None:
    """Remove the cached display and remembered submit denial."""
    hass.data.pop(f"{_STORAGE_PREFIX}.{entry_id}.submit_denied", None)
    await Store[dict[str, Any]](
        hass, 1, f"{_STORAGE_PREFIX}.{entry_id}.display"
    ).async_remove()


def fail(key: str) -> NoReturn:
    """Raise a localized error without exposing a cloud response."""
    raise ServiceValidationError(translation_domain=DOMAIN, translation_key=key)


def validate_watts(value: object) -> int:
    """Accept integer watts only, including zero but excluding booleans."""
    if (
        not isinstance(value, (int, float))
        or isinstance(value, bool)
        or not 0 <= value <= 100000
        or not float(value).is_integer()
    ):
        fail("export_limit_invalid")
    return int(value)


def validate_slew_rate(value: object) -> float:
    """Require a finite positive rate with at most two decimal places."""
    if (
        type(value) not in (int, float)
        or not math.isfinite(cast(float, value))
        or cast(float, value) <= 0
        or round(cast(float, value), 2) != value
    ):
        fail("export_limit_invalid_slew")
    return float(value)


def _gateway_identity(gateway: str) -> str:
    """Match a gateway without disclosing the provider identifier."""
    return sha256(gateway.encode()).hexdigest()


@dataclass(frozen=True)
class ExportLimitSnapshot:
    """Identity-bound settings; never expose gateway identity in diagnostics."""

    gateway: str
    enabled: bool
    export: bool
    dynamic: bool
    reference: float
    watts: float
    slew: float
    site_config: bool = field(default=False, kw_only=True)
    serial_digest: str | None = field(default=None, kw_only=True, repr=False)

    @property
    def inventory_identity(self) -> tuple[str, str | None]:
        """Bind the verification to both values across provider changes."""
        return self.gateway, self.serial_digest

    @property
    def gateway_identity(self) -> str:
        """Identify the gateway without exposing its upstream identifier."""
        return _gateway_identity(self.gateway)

    @property
    def supported(self) -> bool:
        return (
            not self.dynamic
            and (self.slew > 0 or self.site_config)
            and (
                (not self.enabled and self.reference in {1, 2, 3})
                or (
                    self.export
                    and self.reference == 3
                    and self.watts.is_integer()
                    and 0 <= self.watts <= 100000
                )
            )
        )

    @property
    def state(self) -> str:
        if not self.supported:
            return "unsupported"
        if not self.enabled:
            return "disabled"
        return "zero_export" if self.watts == 0 else "limited"


def _form_matches_snapshot(
    fields: list[tuple[str, str]],
    snapshot: ExportLimitSnapshot,
    *,
    allow_zero_slew: bool = False,
) -> bool:
    """Compare the installer form with all supported gateway settings."""
    return form_matches_configuration(
        fields,
        enabled=snapshot.enabled,
        watts=snapshot.watts,
        slew=snapshot.slew,
        export_target=snapshot.export,
        reference=snapshot.reference,
        allow_zero_slew=allow_zero_slew,
    )


def parse_settings(
    payload: object,
    site_id: str,
    *,
    gateway_id: str | None = None,
    serial_digest: str | None = None,
) -> ExportLimitSnapshot | None:
    """Require a single identified gateway; never guess from array ordering."""
    if not isinstance(payload, dict) or payload.get("errors"):
        return None
    data = payload.get("data")
    records = data.get("gateway_settings") if isinstance(data, dict) else None
    if not isinstance(records, list):
        return None
    if gateway_id is not None:
        records = [
            record
            for record in records
            if isinstance(record, dict) and record.get("device_id") == gateway_id
        ]
    if len(records) != 1:
        return None
    record = records[0]
    if (
        not isinstance(record, dict)
        or record.get("site_id") != site_id
        or record.get("device_type") != "ENVOY"
    ):
        return None
    gateway = record.get("device_id")
    settings = record.get("pel_settings_infos")
    if not isinstance(gateway, str) or not gateway or not isinstance(settings, dict):
        return None
    if any(
        type(settings.get(k)) is not bool
        for k in ("enable", "export_limit", "enable_dynamic_limiting")
    ):
        return None
    numbers = [
        settings.get(k) for k in ("reference_value", "free_limit_value", "slew_rate")
    ]
    if any(
        type(v) not in (int, float) or not math.isfinite(cast(float, v))
        for v in numbers
    ):
        return None
    return ExportLimitSnapshot(
        gateway,
        settings["enable"],
        settings["export_limit"],
        settings["enable_dynamic_limiting"],
        *(float(cast(float, v)) for v in numbers),
        serial_digest=serial_digest,
    )


class ExportLimitRuntime:
    """Own all write gates and one durable pending request per config entry."""

    verifies_export_limit_gateway = True

    def __init__(self, coordinator: Any) -> None:
        self.coordinator = coordinator
        self.snapshot: ExportLimitSnapshot | None = None
        self.last_readback: float | None = None
        self._readback_stale = False
        self._readback_deadline = 0.0
        self._readback_timer: asyncio.TimerHandle | None = None
        self.pending: dict[str, Any] | None = None
        self.request_status = "idle"
        self._rejection_timer: asyncio.TimerHandle | None = None
        self._applies_in_progress = 0
        self._select_preflight_enabled: bool | None = None
        self._show_pending_selection = False
        self._loaded = False
        self._wake = asyncio.Event()
        self._poll_due: float | None = None
        self._task: asyncio.Task[None] | None = None
        self._stopped = False
        self._read_failures = 0
        self._read_error: dict[str, str | int] | None = None
        self._retry_at = 0.0
        self._write_retry_at = 0.0
        self._provider_read_until = 0.0
        self._form_denied_revision: int | None = None
        self._portal_summary_pending = True
        self._portal_summary: str | None = None
        self._portal_summary_task: asyncio.Task[None] | None = None
        self._listeners: dict[Callable[[], None], tuple[bool, bool]] = {}
        self._published_state: tuple[object, ...] | None = None
        self._published_readback: float | None = None
        self._pending_issue_visible: bool | None = None
        entry = coordinator.config_entry
        storage_key = (
            f"{_STORAGE_PREFIX}.{getattr(entry, 'entry_id', coordinator.site_id)}"
        )
        self._display_store: Store[dict[str, Any]] = AcknowledgedStore(
            coordinator.hass, 1, f"{storage_key}.display", private=True
        )
        self._next_retry: str | None = None
        # A retiring runtime can still hold a durable reservation while a new
        # runtime starts. Serialize Store access across both lifetimes.
        locks: WeakValueDictionary[str, asyncio.Lock] = (
            coordinator.hass.data.setdefault(_ENTRY_LOCKS, WeakValueDictionary())
        )
        self._lock = locks.setdefault(storage_key, asyncio.Lock())
        # The entry may reload while its old Store still contains unsent intent.
        self._confirmed_cleanup_key = f"{storage_key}.confirmed_cleanup"
        self._cleanup_display_deadline_key = f"{storage_key}.unsent_cleanup"
        self._read_deadline_key = f"{storage_key}.read_deadline"
        self._retry_deadline_key = f"{storage_key}.retry_deadline"
        self._submit_denied_key = f"{storage_key}.submit_denied"
        self._store: Store[dict[str, Any]] = AcknowledgedStore(
            coordinator.hass, 1, storage_key
        )

    @property
    def enabled(self) -> bool:
        entry = self.coordinator.config_entry
        return bool(
            entry and entry.options.get(OPT_EXPORT_LIMIT_CONTROLS_ENABLED, False)
        )

    @property
    def write_access_available(self) -> bool:
        """Disable the selector on stale readback or a rejected session."""
        return (
            not self._readback_stale
            and not self._submit_denied()
            and (
                self._form_denied_revision is None
                or self._form_denied_revision != self._credential_revision()
            )
        )

    @property
    def requested_limit_enabled(self) -> bool | None:
        """Return the enable state to display while preparing or confirming a write."""
        if self._select_preflight_enabled is not None:
            return self._select_preflight_enabled
        if (
            self._show_pending_selection
            and self.request_status == "pending"
            and self.pending is not None
            and self.snapshot is not None
            and self.snapshot.gateway == self.pending["gateway"]
            and not self._unsent_cleanup_pending
        ):
            return self.pending["watts"] is not None
        return None

    def _hide_pending_selection(self) -> None:
        if self._show_pending_selection:
            self._show_pending_selection = False
            self._publish(selection_only=True)

    def _mark_unconfirmed(self) -> None:
        self.request_status = "unconfirmed"
        self._hide_pending_selection()

    def _submit_denied(self) -> bool:
        denied = self.coordinator.hass.data.get(self._submit_denied_key)
        return (
            denied is not None and denied == self.coordinator.client.credential_digest()
        )

    def _credential_revision(self) -> int:
        return int(getattr(self.coordinator.client, "credential_revision", 0))

    @property
    def stopped(self) -> bool:
        """Distinguish a retiring runtime from a disabled control selector."""
        return self._stopped

    def _is_active(self) -> bool:
        return bool(
            self.enabled
            and not self._stopped
            and getattr(self.coordinator, "runtime_active", True)
        )

    def _require_enabled(self) -> None:
        if not self._is_active():
            fail("export_limit_disabled")

    def async_add_listener(
        self,
        listener: Callable[[], None],
        *,
        include_readback: bool = False,
        include_selection: bool = False,
    ) -> Callable[[], None]:
        """Subscribe to this runtime's settings and request state."""
        self._listeners[listener] = (include_readback, include_selection)

        def remove() -> None:
            self._listeners.pop(listener, None)

        return remove

    def _publish(self, *, selection_only: bool = False) -> None:
        if not selection_only:
            self._sync_pending_issue()
        if self._stopped or not getattr(self.coordinator, "runtime_active", True):
            return
        changed = readback_changed = False
        if not selection_only:
            state = (
                self.snapshot,
                self.write_access_available,
                self.request_status,
                self.rejection_visible,
                self._readback_stale,
                self._read_error,
                self._next_retry,
                # Storage-only cooldown changes do not affect entity state.
                self.pending
                and (
                    self.pending["gateway"],
                    self.pending["started"],
                    self.pending["watts"],
                    self.pending["slew"],
                    self._retry_used,
                    self._prolonged_unconfirmed,
                ),
            )
            changed = state != self._published_state
            readback_changed = self.last_readback != self._published_readback
            self._published_state = state
            self._published_readback = self.last_readback
        for listener, (include_readback, include_selection) in tuple(
            self._listeners.items()
        ):
            if (
                include_selection
                if selection_only
                else changed or (include_readback and readback_changed)
            ):
                try:
                    listener()
                except Exception:  # noqa: BLE001 - subscribers are independent
                    _LOGGER.exception("Error notifying Export Limit listener")

    def _sync_pending_issue(self) -> None:
        # Reloads must not turn an ignored, still-unconfirmed request into a new
        # issue. Wait for durable intent to load before checking it again.
        if self.enabled and (self._stopped or not self._loaded):
            return
        entry = self.coordinator.config_entry
        issue_id = f"export_limit_pending_{getattr(entry, 'entry_id', self.coordinator.site_id)}"
        visible = bool(
            self.enabled
            and not self._stopped
            and self.pending
            and (
                self._retry_used
                or time.time() - self.pending["started"] >= OBSERVATION_SECONDS
            )
        )
        if visible == self._pending_issue_visible:
            return
        self._pending_issue_visible = visible
        if visible:
            ir.async_create_issue(
                self.coordinator.hass,
                DOMAIN,
                issue_id,
                **entry_issue_kwargs(entry),
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="export_limit_pending",
                translation_placeholders={
                    "pending_timeout_minutes": str(int(OBSERVATION_SECONDS // 60))
                },
            )
        else:
            ir.async_delete_issue(self.coordinator.hass, DOMAIN, issue_id)

    def _poll_delay(self) -> float:
        entry = self.coordinator.config_entry
        options = entry.options if entry is not None else {}
        fast, slow = normalize_poll_intervals(
            options.get(OPT_FAST_POLL_INTERVAL, DEFAULT_FAST_POLL_INTERVAL),
            options.get(
                OPT_SLOW_POLL_INTERVAL,
                getattr(
                    self.coordinator,
                    "_configured_slow_poll_interval",
                    DEFAULT_SLOW_POLL_INTERVAL,
                ),
            ),
        )
        retry_in = self._retry_at - time.monotonic()
        delay = retry_in if retry_in > 0 else float(slow)
        if self.pending:
            age = time.time() - float(self.pending["started"])
            if age < OBSERVATION_SECONDS:
                return min(
                    retry_in if retry_in > 0 else float(fast), OBSERVATION_SECONDS - age
                )
            # Wake for local publication even while provider reads are paused.
            if age < _PROLONGED_UNCONFIRMED_SECONDS:
                return min(delay, _PROLONGED_UNCONFIRMED_SECONDS - age)
        return delay

    async def _wait_for_poll(self, delay: float) -> None:
        self._poll_due = time.monotonic() + delay
        try:
            await asyncio.wait_for(self._wake.wait(), timeout=delay)
        except TimeoutError:
            pass
        self._wake.clear()

    @property
    def _gateway_verified(self) -> bool:
        return self.snapshot is not None and not self._readback_stale

    @property
    def _retry_used(self) -> bool:
        return self.pending is not None and "retry_of" in self.pending

    @property
    def pending_requested_at(self) -> str | None:
        """Identify the exact request visible when a user selects an option."""
        if self.pending is None:
            return None
        return datetime.fromtimestamp(self.pending["started"], timezone.utc).isoformat()

    @property
    def _prolonged_unconfirmed(self) -> bool:
        return bool(
            self.pending
            and self.request_status == "unconfirmed"
            and time.time() - self.pending["started"] >= _PROLONGED_UNCONFIRMED_SECONDS
        )

    def _saved_site_rate(self, snapshot: ExportLimitSnapshot | None) -> float | None:
        """Only use the local default when v5 supplies its zero placeholder."""
        if not snapshot or not snapshot.site_config or snapshot.slew != 0:
            return None
        return self._configured_rate()

    def _configured_rate(self) -> float | None:
        """Read the saved rate independently of the current provider value."""
        try:
            return validate_slew_rate(
                self.coordinator.config_entry.options.get(OPT_EXPORT_LIMIT_SLEW_RATE)
            )
        except ServiceValidationError:
            return None

    def _pending_rate_matches(
        self, snapshot: ExportLimitSnapshot, pending: dict[str, Any]
    ) -> bool:
        """A saved default can verify a target-only retry, never a rate change."""
        return bool(
            snapshot.slew == pending["slew"]
            or (
                pending.get("site_target_only") is True
                and self._saved_site_rate(snapshot) == pending["slew"]
            )
        )

    def attributes(self) -> dict[str, object]:
        snapshot = self.snapshot
        saved_rate = self._saved_site_rate(snapshot)
        return {
            "confirmed_watts": (
                int(snapshot.watts)
                if snapshot and snapshot.supported and snapshot.enabled
                else None
            ),
            "requested_watts": self.pending.get("watts") if self.pending else None,
            "requested_action": (
                ("disable" if self.pending["watts"] is None else "set")
                if self.pending
                else None
            ),
            "request_status": self.request_status,
            "pending": self.pending is not None,
            "retry_used": self._retry_used,
            "pending_requested_at": self.pending_requested_at,
            "prolonged_unconfirmed": self._prolonged_unconfirmed,
            **(
                {"readback_source": "site_config"}
                if snapshot and snapshot.site_config
                else {}
            ),
            "slew_rate": saved_rate or (snapshot.slew if snapshot else None),
            **(
                {
                    "reported_slew_rate": (
                        0.0 if snapshot and snapshot.enabled else None
                    ),
                    "slew_rate_source": "saved_override",
                    "slew_rate_verified": False,
                }
                if saved_rate
                else {}
            ),
            "requested_slew_rate": self.pending.get("slew") if self.pending else None,
            "last_successful_readback": self.last_readback,
            "gateway_identity": snapshot.gateway_identity if snapshot else None,
            "readback_stale": self._readback_stale,
            **(
                {"read_error": self._read_error, "next_retry_at": self._next_retry}
                if self._read_error
                else {}
            ),
            "gateway_identity_verified": self._gateway_verified,
        }

    def diagnostics(self) -> dict[str, object]:
        """Describe the independent reads without exposing the gateway or its settings."""
        return {
            "gateway_identity_verified": self._gateway_verified,
            "portal_summary": self._portal_summary,
            **(
                {"read_error": self._read_error}
                if self._read_error and "status" in self._read_error
                else {}
            ),
        }

    async def _load(self) -> None:
        confirmed = self._confirmed_cleanup_key in self.coordinator.hass.data
        if confirmed or self._unsent_cleanup_pending:
            try:
                if confirmed:
                    await self._confirm_pending()
                else:
                    await self._clear_unsent_intent()
            except Exception as err:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="export_limit_unavailable",
                ) from err
        if self._loaded:
            return
        saved = await self._store.async_load()
        if isinstance(saved, dict) and isinstance(saved.get("pending"), dict):
            pending = saved["pending"]
            if (
                "watts" in pending
                and isinstance(pending.get("gateway"), str)
                and bool(pending["gateway"])
                and type(pending.get("started")) in (int, float)
                and math.isfinite(pending["started"])
                and type(pending.get("slew")) in (int, float)
                and math.isfinite(pending["slew"])
                and pending["slew"] > 0
                and (
                    pending.get("watts") is None
                    or (
                        type(pending["watts"]) is int
                        and 0 <= pending["watts"] <= 100000
                    )
                )
            ):
                self.pending = pending
                self.request_status = "unconfirmed"
                # Recover both deadlines before retrying a failed storage write.
                shared = self.coordinator.hass.data
                recovered = {}
                for field, key in (
                    ("retry_at_utc", self._retry_deadline_key),
                    ("read_retry_at_utc", self._read_deadline_key),
                ):
                    deadline = shared.get(key, pending.get(field))
                    if (
                        self._restore_deadline(deadline, write=field == "retry_at_utc")
                        and key in shared
                    ):
                        recovered[field] = deadline
                if recovered:
                    self.pending = {**pending, **recovered}
                    await self._save_retry_deadline()
        if self.pending is None:
            if isinstance(saved, dict):
                self._restore_deadline(saved.get("retry_at_utc"), write=True)
            self._clear_shared_deadlines()
        await self._restore_display()
        self._loaded = True

    async def _restore_display(self) -> None:
        """Restore only the remaining display grace, independently of write intent."""
        try:
            saved = await self._display_store.async_load()
        except Exception:
            _LOGGER.warning("Could not load the Export Limit display cache")
            return
        try:
            if not saved or saved["site"] != str(self.coordinator.site_id):
                return
            self._restore_deadline(saved.get("read_retry_at_utc"), write=False)
            stamp = float(saved["time"])
            age = time.time() - stamp
            snapshot = ExportLimitSnapshot(**saved["snapshot"])
            if not (
                0 <= age < _MAX_READBACK_AGE
                and isinstance(snapshot.gateway, str)
                and snapshot.gateway.isdigit()
                and isinstance(snapshot.serial_digest, str)
                and len(snapshot.serial_digest) == 64
                and all(
                    type(flag) is bool
                    for flag in (
                        snapshot.enabled,
                        snapshot.export,
                        snapshot.dynamic,
                        snapshot.site_config,
                    )
                )
                and all(
                    type(value) is float and math.isfinite(value)
                    for value in (snapshot.reference, snapshot.watts, snapshot.slew)
                )
                and snapshot.supported
            ):
                return
        except (KeyError, TypeError, ValueError, OverflowError):
            return
        self.snapshot = snapshot
        self.last_readback = stamp
        self._readback_deadline = self.coordinator.hass.loop.time() + (
            _MAX_READBACK_AGE - age
        )
        self._defer_readback()

    async def _discard_display(self) -> None:
        """Invalidate both copies when credentials or gateway identity fail."""
        self._expire_readback()
        await self._save_display()

    async def _save_display(self) -> None:
        """Keep display data separate from durable command reservations."""
        saved: dict[str, Any] = {}
        if self._provider_read_until > time.time():
            saved["read_retry_at_utc"] = self._provider_read_until
        if self.snapshot is not None:
            saved["snapshot"] = asdict(self.snapshot)
            saved["time"] = self.last_readback
        try:
            if saved:
                saved["site"] = str(self.coordinator.site_id)
                await self._display_store.async_save(saved)
            else:
                await async_finish_storage_operation(self._display_store.async_remove())
        except Exception:
            _LOGGER.warning("Could not persist the Export Limit display cache")

    def _clear_shared_deadlines(self) -> None:
        self.coordinator.hass.data.pop(self._read_deadline_key, None)
        self.coordinator.hass.data.pop(self._retry_deadline_key, None)

    def _restore_deadline(self, retry_at_utc: object, *, write: bool) -> bool:
        if type(retry_at_utc) not in (int, float):
            return False
        deadline = cast(int | float, retry_at_utc)
        if not math.isfinite(deadline):
            return False
        delay = deadline - time.time()
        if delay > 0:
            until = time.monotonic() + delay
            if write:
                self._write_retry_at = until
            else:
                self._provider_read_until = max(self._provider_read_until, deadline)
            self._retry_at = max(self._retry_at, until)
            self._read_error = {"stage": "provider", "reason": "retry_after"}
            self._set_retry_timestamp(time.time() + (self._retry_at - time.monotonic()))
        return True

    @property
    def _unsent_cleanup_pending(self) -> bool:
        """Block writes until storage cleanup succeeds, even after display expiry."""
        return self._cleanup_display_deadline_key in self.coordinator.hass.data

    async def _handle_failed_submission(self) -> None:
        """A rejected retry says nothing about delivery of the original request."""
        if not self._retry_used:
            await self._clear_unsent_intent()
            return
        self._mark_unconfirmed()
        deadline = self.coordinator.hass.data.get(self._retry_deadline_key)
        if deadline is not None:
            assert self.pending is not None
            self.pending = {**self.pending, "retry_at_utc": deadline}
            await self._save_retry_deadline()

    async def _clear_unsent_intent(self) -> None:
        """Keep rejected intent blocked until its removal is acknowledged."""
        # A Store retry or entry reload must not restart the display window.
        self.coordinator.hass.data.setdefault(
            self._cleanup_display_deadline_key,
            self.coordinator.hass.loop.time() + FAILURE_DISPLAY_S,
        )
        self._publish(selection_only=True)
        try:
            await self._clear_intent("rejected")
        except BaseException:
            self._publish()
            self._schedule()
            raise

    @property
    def rejection_visible(self) -> bool:
        """Show a recent rejection independently of the provider retry deadline."""
        return self._rejection_timer is not None

    def _cancel_rejection_timer(self) -> None:
        if self._rejection_timer is not None:
            self._rejection_timer.cancel()
            self._rejection_timer = None

    def _expire_rejection(self) -> None:
        self._rejection_timer = None
        self._publish()

    async def _confirm_pending(self) -> None:
        """Never let a failed or cancelled clear make a confirmed request retryable."""
        self.coordinator.hass.data[self._confirmed_cleanup_key] = True
        await async_finish_storage_operation(self._clear_intent("confirmed"))

    async def _clear_intent(self, status: str) -> None:
        saved: dict[str, Any] = {"pending": None}
        retry_at_utc = self.coordinator.hass.data.get(self._retry_deadline_key)
        if (
            status == "rejected"
            and retry_at_utc is not None
            and retry_at_utc > time.time()
        ):
            saved["retry_at_utc"] = retry_at_utc
        await self._store.async_save(saved)
        self.coordinator.hass.data.pop(self._confirmed_cleanup_key, None)
        self.pending = None
        self._show_pending_selection = False
        display_until = self.coordinator.hass.data.pop(
            self._cleanup_display_deadline_key, 0.0
        )
        self._clear_shared_deadlines()
        self._cancel_rejection_timer()
        self.request_status = status
        loop = self.coordinator.hass.loop
        if status == "rejected" and self._is_active() and display_until > loop.time():
            self._rejection_timer = loop.call_at(display_until, self._expire_rejection)
        self._publish()

    async def _handle_failed_submission_best_effort(self) -> None:
        """Preserve the provider result while retaining failed cleanup for retry."""
        try:
            await self._handle_failed_submission()
        except (OSError, asyncio.CancelledError):
            # Shared markers let a replacement runtime finish initial cleanup
            # or persist a retry deadline without losing the provider result.
            pass

    async def _reject_write(self, translation_key: str, error: Exception) -> NoReturn:
        await self._handle_failed_submission_best_effort()
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key=translation_key
        ) from error

    @asynccontextmanager
    async def _gateway_read_scope(self, source: ExportLimitRead) -> AsyncIterator[None]:
        """Keep provider deadlines received before cancellation of a response probe."""
        try:
            with export_limit_read_scope(self._is_active, source):
                yield
        except asyncio.CancelledError as err:
            # The transport chains the HTTP response when header parsing succeeded.
            await self._persist_read_delay(self._record_read_failure(err, stage=source))
            raise
        except _READ_FAILURES as err:
            if source == "form":
                self._record_read_failure(err, stage=source)
            raise

    async def _active_gateway(
        self, *, serial: str | None = None
    ) -> tuple[str, str] | None:
        async with self._gateway_read_scope("inventory"):
            try:
                details = await self.coordinator.client.devices_details("envoy")
            except aiohttp.ClientResponseError as err:
                # Never override a provider cooldown, denial or ambiguous inventory.
                if (
                    isinstance(err, aiohttp.ClientHttpProxyError)
                    or not 500 <= err.status < 600
                    or retry_after_delay(err)
                ):
                    raise
                self._require_enabled()
                details = await self.coordinator.client.async_get_export_limit_gateway()
        envoys = details.get("envoys") if isinstance(details, dict) else None
        if isinstance(envoys, list) and len(envoys) == 1:
            envoy = envoys[0]
            if (
                isinstance(envoy, dict)
                and not member_is_retired(envoy)
                and isinstance(envoy.get("serial_number"), str)
                and envoy["serial_number"].strip()
                and (serial is None or envoy["serial_number"] == serial)
                and type(envoy.get("id")) in (int, str)
                and str(envoy["id"]).isdigit()
                and int(envoy["id"]) > 0
            ):
                return str(envoy["id"]), _gateway_identity(envoy["serial_number"])
        return None

    def _clear_readback_expiry(self) -> None:
        self._readback_stale = False
        if self._readback_timer is not None:
            self._readback_timer.cancel()
            self._readback_timer = None

    def _expire_readback(self) -> None:
        self._clear_readback_expiry()
        self.snapshot = None
        self._publish()

    def _defer_readback(self) -> None:
        """Expire the last confirmed reading even if polling is deferred longer."""
        loop = self.coordinator.hass.loop
        if (
            self.snapshot is None
            or self._stopped
            or loop.time() >= self._readback_deadline
        ):
            self._expire_readback()
            return
        self._readback_stale = True
        self._schedule_readback_expiry()
        self._publish()

    def _schedule_readback_expiry(self) -> None:
        if self._readback_timer is None:
            self._readback_timer = self.coordinator.hass.loop.call_at(
                self._readback_deadline, self._expire_readback
            )

    def _set_read_error(self, stage: str, err: BaseException) -> int | None:
        status = err.status if isinstance(err, aiohttp.ClientResponseError) else None
        self._read_error = (
            {"stage": stage, "status": status}
            if status
            else {"stage": stage, "reason": type(err).__name__}
        )
        self._next_retry = None
        return status

    def _handle_read_error(
        self, stage: str, err: Exception, *, background: bool
    ) -> None:
        """Apply one display policy to both independent readback requests."""
        _LOGGER.debug(
            "Export Limit %s read failed (%s), HTTP status %s",
            stage,
            type(err).__name__,
            getattr(err, "status", None),
        )
        status = self._set_read_error(stage, err)
        provider_delay = retry_after_delay(err) or 0.0
        self._schedule_read_retry(provider_delay, background=background)
        # The settings service can return 404 while the gateway still exists.
        # Never extend this display grace to a missing gateway identity.
        if background and (
            transient_read_error(err)
            or isinstance(err, ActivationReadDeferred)
            or (stage == "settings" and status == 404)
        ):
            self._defer_readback()
        else:
            self._expire_readback()

    async def _read(
        self,
        *,
        require_gateway_identity: bool = False,
        background: bool = False,
        recheck: ExportLimitSnapshot | None = None,
    ) -> None:
        self._require_enabled()
        previous = self.snapshot
        try:
            await self._read_settings(require_gateway_identity, background, recheck)
        finally:
            # Equal settings can still carry a newer verification time or serial.
            if self._is_active() and self.snapshot is not previous:
                await self._save_display()

    def _matches_cached_gateway(self, payload: Any) -> bool:
        """A cached inventory match can retain display only, never settle intent."""
        assert self.snapshot is not None
        if isinstance(payload, SiteLimit):
            return self.snapshot.serial_digest == _gateway_identity(payload.serial)
        return (
            parse_settings(
                payload, str(self.coordinator.site_id), gateway_id=self.snapshot.gateway
            )
            is not None
        )

    def _identity_failure(self, reason: str, *, background: bool = False) -> None:
        """Expose an unsuccessful identity check even after a successful HTTP read."""
        self._read_error = {"stage": "gateway identity", "reason": reason}
        self._schedule_read_retry(0.0, background=background)
        self._expire_readback()

    async def _read_settings(
        self,
        require_gateway_identity: bool,
        background: bool,
        recheck: ExportLimitSnapshot | None,
    ) -> None:
        try:
            async with self._gateway_read_scope("settings"):
                payload = (
                    await self.coordinator.client.async_get_export_limit_settings()
                )
        except Exception as err:
            self._handle_read_error("settings", err, background=background)
            raise
        # A single settings row can still belong to a replaced gateway.
        try:
            identity = await self._active_gateway(
                serial=payload.serial if isinstance(payload, SiteLimit) else None
            )
        except Exception as err:
            if self.snapshot is not None and not self._matches_cached_gateway(payload):
                self._expire_readback()
            self._handle_read_error("gateway identity", err, background=background)
            raise
        self._read_error = None
        self._next_retry = None
        self._clear_readback_expiry()
        self.snapshot = None
        if (
            recheck is not None
            and identity is not None
            and identity != recheck.inventory_identity
        ):
            self._identity_failure("gateway_changed")
            fail("export_limit_changed")
        gateway_id, serial_digest = identity or (None, None)
        if gateway_id is not None and isinstance(payload, SiteLimit):
            self.snapshot = ExportLimitSnapshot(
                gateway_id,
                payload.enabled,
                payload.export,
                False,
                3.0 if payload.export else 1.0,
                payload.watts,
                payload.slew,
                site_config=True,
                serial_digest=serial_digest,
            )
        elif gateway_id is not None:
            self.snapshot = parse_settings(
                payload,
                str(self.coordinator.site_id),
                gateway_id=gateway_id,
                serial_digest=serial_digest,
            )
        if self.snapshot is None:
            self._identity_failure(
                "unverified_gateway" if gateway_id is None else "settings_mismatch",
                background=background,
            )
            if require_gateway_identity:
                fail("export_limit_unavailable")
        else:
            self.last_readback = time.time()
            self._readback_deadline = (
                self.coordinator.hass.loop.time() + _MAX_READBACK_AGE
            )
            # An explicit read can succeed while automatic polling is deferred.
            if time.monotonic() < self._retry_at and not self._stopped:
                self._schedule_readback_expiry()
        snapshot, pending = self.snapshot, self.pending
        if snapshot is not None and pending is not None:
            # Only a target change made with an unchanged local default
            # can settle without provider confirmation of an explicit rate.
            matches = snapshot.gateway == pending["gateway"]
            matches &= self._pending_rate_matches(snapshot, pending)
            if pending["watts"] is None:
                matches &= not snapshot.enabled
            else:
                matches &= (
                    snapshot.supported
                    and snapshot.enabled
                    and snapshot.watts == pending["watts"]
                )
            if matches:
                await self._confirm_pending()
            elif time.time() - pending["started"] >= OBSERVATION_SECONDS:
                self._mark_unconfirmed()
        self._publish()

    async def async_refresh(self, *, background: bool = False) -> dict[str, object]:
        async with self._lock:
            refreshed = await self._refresh_locked(background=background)
            if refreshed and self._portal_summary_pending and self._is_active():
                self._portal_summary_pending = False
                self._portal_summary_task = (
                    self.coordinator.hass.async_create_background_task(
                        self._async_collect_portal_summary(),
                        "enphase_export_limit_portal_summary",
                    )
                )
            return self.attributes()

    async def _refresh_locked(self, *, background: bool = False) -> bool:
        """Refresh settings with the entry's intent lock held."""
        self._require_enabled()
        await self._load()
        if (
            self.pending
            and time.time() - self.pending["started"] >= OBSERVATION_SECONDS
        ):
            self._mark_unconfirmed()
        if self._write_retry_active() or (
            background and time.monotonic() < self._retry_at
        ):
            self._publish()
            self._schedule()
            return False
        try:
            if background:
                with enlighten_optional_read_scope():
                    await self._read(background=True)
            else:
                await self._read()
        except _READ_FAILURES as err:
            await self._reject_read(err)
        if self.snapshot is not None and time.monotonic() >= self._retry_at:
            self._read_failures = 0
            self._retry_at = 0.0
        self._schedule()
        return True

    async def async_retire_replaced_intent(
        self, replacement_gateway: str, *, original_gateway: str | None
    ) -> bool:
        """Acknowledge an expired intent for a gateway verified to be replaced."""
        async with self._lock:
            self._require_enabled()
            if self._write_retry_active():
                return False
            await self._refresh_locked()
            snapshot = self.snapshot
            if (
                snapshot is None
                or not snapshot.supported
                or snapshot.gateway_identity != replacement_gateway
                or replacement_gateway == original_gateway
            ):
                return False
            pending = self.pending
            if pending is None:
                return True
            if (
                snapshot.gateway == pending["gateway"]
                or (
                    original_gateway is not None
                    and _gateway_identity(pending["gateway"]) != original_gateway
                )
                or time.time() - pending["started"] < OBSERVATION_SECONDS
            ):
                return False
            self._require_enabled()
            try:
                await self._clear_intent("unconfirmed")
            except OSError as err:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="export_limit_unavailable",
                ) from err
            return True

    def _record_read_failure(
        self, error: BaseException, *, stage: str = "submission"
    ) -> float:
        """Honor a cooldown outside the settings and inventory readback path."""
        provider_delay = retry_after_delay(error) or 0.0
        if provider_delay:
            self._set_read_error(stage, error)
            self._schedule_read_retry(provider_delay, background=False)
            self._defer_readback()
        return provider_delay

    def _schedule_read_retry(self, delay: float, *, background: bool) -> None:
        """Use one retry deadline for scheduling and the update status sensor."""
        if background:
            self._read_failures += 1
            delay = max(
                delay,
                min(_MAX_RETRY_DELAY, transient_backoff_delay(self._read_failures)),
            )
        now = time.monotonic()
        due = self._poll_due if self._poll_due is not None else now + self._poll_delay()
        if self._wake.is_set():
            due = now
        if not background and due > now + _MAX_RETRY_DELAY and not delay:
            delay = _MAX_RETRY_DELAY
        if delay > 0:
            self._retry_at = max(self._retry_at, now + delay)
            if not background and self._task is not None:
                # Interrupt an existing sleep. The background admission check
                # prevents a request until the new deadline.
                self._wake.set()
        due = self._retry_at if self._retry_at > now else max(now, due)
        self._set_retry_timestamp(time.time() + (due - now))

    def _set_retry_timestamp(self, timestamp: float) -> None:
        """Keep the cooldown even when its UTC timestamp cannot be represented."""
        try:
            self._next_retry = datetime.fromtimestamp(
                timestamp, timezone.utc
            ).isoformat()
        except (OverflowError, OSError, ValueError):
            self._next_retry = None

    async def _persist_read_delay(self, provider_delay: float | None) -> None:
        """Keep provider throttling independent of the lifetime of a command."""
        if not provider_delay:
            return
        deadline = time.time() + (self._retry_at - time.monotonic())
        self._provider_read_until = max(self._provider_read_until, deadline)
        if self.pending is not None:
            self.pending = {**self.pending, "read_retry_at_utc": deadline}
            self.coordinator.hass.data[self._read_deadline_key] = deadline
            await self._save_retry_deadline()
        await self._save_display()

    async def _reject_read(self, error: Exception) -> NoReturn:
        session_expired = self._session_expired(error)
        if session_expired and self.snapshot is not None:
            await self._discard_display()
        if session_expired:
            request_session_reauthentication(
                self.coordinator, is_active=self._is_active
            )
        await self._persist_read_delay(retry_after_delay(error))
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key=(
                "export_limit_session_expired"
                if session_expired
                else "export_limit_unavailable"
            ),
        ) from error

    @staticmethod
    def _session_expired(error: Exception) -> bool:
        return isinstance(
            error,
            (
                ActivationSessionExpired,
                EnphaseLoginWallUnauthorized,
                ConfigEntryAuthFailed,
            ),
        )

    async def _record_write_retry(self, error: aiohttp.ClientResponseError) -> None:
        """Save the write retry deadline alongside its unconfirmed intent."""
        delay = self._record_read_failure(error)
        if delay <= 0:
            return
        self._write_retry_at = time.monotonic() + delay
        assert self.pending is not None
        retry_at_utc = time.time() + delay
        self.pending = {**self.pending, "retry_at_utc": retry_at_utc}
        self.coordinator.hass.data[self._retry_deadline_key] = retry_at_utc
        await self._save_retry_deadline()

    def _record_rejected_write_retry(
        self, error: Exception, *, dispatched: bool
    ) -> None:
        delay = self._record_read_failure(error)
        if dispatched and delay > 0:
            self._write_retry_at = time.monotonic() + delay
            self.coordinator.hass.data[self._retry_deadline_key] = time.time() + delay

    async def _save_retry_deadline(self) -> None:
        try:
            await self._store.async_save({"pending": self.pending})
        except OSError:
            _LOGGER.warning("Could not save the Export Limit retry deadline")
        else:
            self._clear_shared_deadlines()

    def _write_retry_active(self) -> bool:
        return time.monotonic() < self._write_retry_at

    def _require_write_admission(self) -> None:
        if self._write_retry_active():
            fail("export_limit_pending")
        if self._submit_denied():
            fail("export_limit_unavailable")

    async def _async_collect_portal_summary(self) -> None:
        try:
            with enlighten_optional_read_scope():
                await self._refresh_portal_summary()
        except asyncio.CancelledError:
            self._portal_summary_pending = True
            raise
        finally:
            self._portal_summary_task = None

    async def _refresh_portal_summary(self) -> None:
        self._portal_summary = None
        try:
            with runtime_read_scope(self._is_active):
                payload = await self.coordinator.client.async_get_export_limit_summary()
        except (
            Exception
        ):  # noqa: BLE001 - optional diagnostics must not affect readback
            return
        if isinstance(payload, dict) and payload.get("pel_type") == "Not Configured":
            self._portal_summary = "not_configured"

    async def _read_form(self) -> tuple[list[tuple[str, str]], int]:
        # A form GET can refresh the Enlighten login while recovering a 401.
        # Obtain a token under one stable credential revision before submitting.
        for _ in range(2):
            revision = self._credential_revision()
            try:
                async with self._gateway_read_scope("form"):
                    fields = await self.coordinator.client.async_get_export_limit_form()
            except aiohttp.ClientResponseError as err:
                if err.status == 403 and not isinstance(
                    err, (aiohttp.ClientHttpProxyError, UnclassifiedForbiddenResponse)
                ):
                    if revision != self._credential_revision():
                        if retry_after_delay(err):
                            raise
                        continue
                    self._form_denied_revision = revision
                    self._publish()
                raise
            if revision == self._credential_revision():
                if self._form_denied_revision is not None:
                    self._form_denied_revision = None
                    self._publish()
                return cast(list[tuple[str, str]], fields), revision
        fail("export_limit_changed")

    async def async_prepare(self) -> ExportLimitSnapshot:
        """Check whether the current session can open the editable PEL form."""
        async with self._lock:
            self._require_enabled()
            await self._refresh_locked()
            self._require_write_admission()
            await self._read_or_reject(self._read_form())
            snapshot = self.snapshot
            if snapshot is None:
                fail("export_limit_unavailable")
            return snapshot

    async def async_apply_guarded(
        self,
        watts: int | None,
        *,
        expected: ExportLimitSnapshot,
        before_write: Callable[[], None],
    ) -> dict[str, object]:
        """Apply a prepared setting only while the caller still authorizes it.

        The synchronous guard may raise ServiceValidationError to revoke the
        write. Run it with the provider lock held after persisting intent.
        """
        return await self.async_apply(
            watts, confirm=True, expected=expected, before_write=before_write
        )

    async def _read_or_reject[ResponseT](self, read: Awaitable[ResponseT]) -> ResponseT:
        try:
            return await read
        except _READ_FAILURES as err:
            await self._reject_read(err)

    @asynccontextmanager
    async def _serialize_write(
        self, *, from_select: bool, retry_pending_at: str | None
    ) -> AsyncIterator[None]:
        if from_select:
            self._require_enabled()
            self._require_write_admission()
            if (
                self._applies_in_progress
                or (
                    self.pending is not None
                    and (retry_pending_at is None or self._lock.locked())
                )
                or self._unsent_cleanup_pending
            ):
                fail("export_limit_pending")
        self._applies_in_progress += 1
        try:
            async with self._lock:
                yield
        finally:
            self._applies_in_progress -= 1
            if from_select and self._select_preflight_enabled is not None:
                self._select_preflight_enabled = None
                self._publish(selection_only=True)

    async def _save_pending(self, pending: dict[str, Any]) -> None:
        """Publish the reservation in memory only after storage acknowledges it."""
        await self._store.async_save({"pending": pending})
        self.pending = pending

    async def _reserve_pending(
        self, pending: dict[str, Any], retry_pending_at: str | None
    ) -> None:
        """Only an initial request can discard its intent before dispatch."""
        if retry_pending_at is not None:
            pending["retry_of"] = retry_pending_at
            try:
                # Cancellation must not leave the previous timestamp reusable.
                await async_finish_storage_operation(self._save_pending(pending))
            except asyncio.CancelledError:
                self._publish()
                raise
            return

        try:
            await self._save_pending(pending)
        except asyncio.CancelledError:
            self._select_preflight_enabled = None
            await self._clear_unsent_intent()
            raise
        except Exception:
            self._select_preflight_enabled = None
            await self._handle_failed_submission_best_effort()
            raise

    def _require_retry_target(
        self,
        timestamp: str,
        watts: int | None,
        slew_rate: float | None,
        expected_gateway: str | None,
    ) -> None:
        """Bind explicit consent to one unresolved request under the entry lock."""
        pending = self.pending
        if (
            pending is None
            or timestamp != self.pending_requested_at
            or pending["watts"] != watts
            or (slew_rate is not None and slew_rate != pending["slew"])
            or (
                expected_gateway is not None
                and expected_gateway != _gateway_identity(pending["gateway"])
            )
        ):
            fail("export_limit_changed")
        if (
            time.time() - pending["started"] < OBSERVATION_SECONDS
            or time.monotonic() < self._retry_at
        ):
            fail("export_limit_pending")

    async def async_apply(
        self,
        watts: int | None,
        *,
        confirm: bool,
        expected: ExportLimitSnapshot | None = None,
        expected_gateway: str | None = None,
        slew_rate: float | None = None,
        expected_default_slew: float | None = None,
        before_write: Callable[[], None] | None = None,
        from_select: bool = False,
        retry_pending_at: str | None = None,
    ) -> dict[str, object]:
        if confirm is not True:
            fail("export_limit_confirmation")
        if watts is not None:
            watts = validate_watts(watts)
        if slew_rate is not None:
            slew_rate = validate_slew_rate(slew_rate)
        allows_saved_rate = slew_rate is None or from_select
        async with self._serialize_write(
            from_select=from_select, retry_pending_at=retry_pending_at
        ):
            self._require_enabled()
            await self._load()
            self._require_write_admission()
            if retry_pending_at is not None:
                self._require_retry_target(
                    retry_pending_at, watts, slew_rate, expected_gateway
                )
            if from_select:
                self._select_preflight_enabled = watts is not None
                self._publish(selection_only=True)
            await self._read_or_reject(
                self._read(
                    require_gateway_identity=(
                        expected is not None
                        or expected_gateway is not None
                        or retry_pending_at is not None
                    )
                ),
            )
            retry_target_only = False
            if retry_pending_at is not None:
                # A late confirmation wins. Never turn a retry into a new write.
                if self.pending is None:
                    return self.attributes()
                if (
                    self.request_status != "unconfirmed"
                    or self.snapshot is None
                    or self.snapshot.gateway != self.pending["gateway"]
                    or (
                        slew_rate is None
                        and not self._pending_rate_matches(self.snapshot, self.pending)
                    )
                ):
                    fail("export_limit_changed")
                retry_target_only = (
                    allows_saved_rate
                    and self.snapshot.site_config
                    and self.pending.get("site_target_only") is True
                    and self.snapshot.slew in (0, self.pending["slew"])
                )
                if retry_target_only:
                    # The saved default can change during the form request.
                    expected_default_slew = self.pending["slew"]
            elif self.pending is not None:
                fail("export_limit_pending")
            # Acquire the token after any read-side session renewal.
            fields, form_revision = await self._read_or_reject(self._read_form())
            snapshot = self.snapshot
            if snapshot is None or not snapshot.supported:
                fail("export_limit_unavailable")
            if (expected is not None and snapshot != expected) or (
                expected_gateway is not None
                and snapshot.gateway_identity != expected_gateway
            ):
                fail("export_limit_changed")

            def check_default_slew() -> None:
                """Guard the saved rate across form, storage and gateway awaits."""
                if (
                    expected_default_slew is not None
                    and (self._configured_rate() or 0) != expected_default_slew
                ):
                    fail("export_limit_changed")

            check_default_slew()
            requested_slew = snapshot.slew if slew_rate is None else slew_rate
            if snapshot.site_config and snapshot.slew == 0:
                # A zero portal value is not a usable write rate or evidence
                # that an earlier rate change succeeded.
                if allows_saved_rate and watts == (
                    snapshot.watts if snapshot.enabled else None
                ):
                    return self.attributes()
                if slew_rate is None:
                    requested_slew = validate_slew_rate(
                        self.coordinator.config_entry.options.get(
                            OPT_EXPORT_LIMIT_SLEW_RATE
                        )
                    )
            if requested_slew == snapshot.slew and (
                (watts is None and not snapshot.enabled)
                or (watts is not None and snapshot.enabled and snapshot.watts == watts)
            ):
                return self.attributes()
            if not _form_matches_snapshot(fields, snapshot):
                # Enphase can return a zero form default while the gateway has
                # a positive slew rate. Preserve that rate only when every other
                # form setting matches, then verify identity and settings again.
                if requested_slew != snapshot.slew or not _form_matches_snapshot(
                    fields, snapshot, allow_zero_slew=True
                ):
                    fail("export_limit_mismatch")
                await self._read_or_reject(
                    self._read(require_gateway_identity=True, recheck=snapshot),
                )
                if retry_pending_at is not None and self.pending is None:
                    return self.attributes()
                if self.snapshot != snapshot:
                    fail("export_limit_changed")
                # The read may renew the session, so acquire a fresh form token.
                fields, form_revision = await self._read_or_reject(self._read_form())
                if not _form_matches_snapshot(fields, snapshot, allow_zero_slew=True):
                    fail("export_limit_mismatch")
            pending: dict[str, Any] = {
                "gateway": snapshot.gateway,
                "watts": watts,
                "slew": requested_slew,
                "started": time.time(),
            }
            # Only carry target-only confirmation across a retry that still
            # uses the same saved default, never an explicit rate change.
            if retry_target_only or (
                self.pending is None
                and allows_saved_rate
                and self._saved_site_rate(snapshot) == requested_slew
            ):
                pending["site_target_only"] = True
                expected_default_slew = requested_slew
            try:
                await self._reserve_pending(pending, retry_pending_at)
            except Exception as err:
                if before_write is not None:
                    raise
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="export_limit_unavailable",
                ) from err
            self._cancel_rejection_timer()
            self.request_status = "pending"
            self._show_pending_selection = True
            self._select_preflight_enabled = None
            self._publish()
            dispatched = False
            submitted_credentials: bytes | None = None

            def authorize() -> None:
                nonlocal dispatched, submitted_credentials
                self._require_enabled()
                check_default_slew()
                if form_revision != self._credential_revision():
                    fail("export_limit_changed")
                if before_write is not None:
                    before_write()
                submitted_credentials = self.coordinator.client.credential_digest()
                dispatched = True

            try:
                self._require_enabled()
                # The provider's form targets the site, even when the caller
                # omits an expected gateway. Verify both identifiers again after
                # saving intent, even when the two reads use different providers.
                try:
                    identity = await self._active_gateway()
                except _READ_FAILURES as err:
                    self._handle_read_error("gateway identity", err, background=False)
                    await self._save_display()
                    await self._reject_read(err)
                if identity != snapshot.inventory_identity:
                    self._identity_failure("gateway_changed")
                    await self._save_display()
                    fail("export_limit_changed")
                await self.coordinator.client.async_set_export_limit(
                    fields, watts, requested_slew, before_write=authorize
                )
                self.coordinator.hass.data.pop(self._submit_denied_key, None)
            except asyncio.CancelledError as err:
                if dispatched:
                    response = err.__cause__
                    if isinstance(response, UnclassifiedForbiddenResponse):
                        self._record_rejected_write_retry(response, dispatched=True)
                        await self._handle_failed_submission_best_effort()
                    else:
                        self._mark_unconfirmed()
                        if isinstance(response, aiohttp.ClientResponseError):
                            await self._record_write_retry(response)
                else:
                    await self._handle_failed_submission()
                raise
            except ServiceValidationError:
                if dispatched:
                    self._mark_unconfirmed()
                else:
                    await self._handle_failed_submission_best_effort()
                raise
            except (Unauthorized, ActivationAccessDenied) as err:
                self._record_rejected_write_retry(err, dispatched=dispatched)
                session_expired = self._session_expired(err)
                if session_expired and (
                    not dispatched or form_revision == self._credential_revision()
                ):
                    await self._discard_display()
                    request_session_reauthentication(
                        self.coordinator, is_active=self._is_active
                    )
                await self._reject_write(
                    (
                        "export_limit_session_expired"
                        if session_expired
                        else "export_limit_unavailable"
                    ),
                    err,
                )
            except aiohttp.ClientResponseError as err:
                if not dispatched:
                    self._record_read_failure(err)
                    await self._handle_failed_submission_best_effort()
                    raise ServiceValidationError(
                        translation_domain=DOMAIN,
                        translation_key="export_limit_unavailable",
                    ) from err
                if err.status in (400, 403, 422) and provider_status_received(err):
                    self._record_rejected_write_retry(err, dispatched=True)
                    if err.status == 403 and not isinstance(
                        err, UnclassifiedForbiddenResponse
                    ):
                        assert submitted_credentials is not None
                        self.coordinator.hass.data[self._submit_denied_key] = (
                            submitted_credentials
                        )
                        self._publish()
                    await self._reject_write("export_limit_unavailable", err)
                self._mark_unconfirmed()
                await self._record_write_retry(err)
                if time.monotonic() < self._retry_at:
                    return self.attributes()
            except Exception:
                if not dispatched:
                    await self._handle_failed_submission_best_effort()
                    raise
                self._mark_unconfirmed()
            finally:
                self._publish()
                if self._task is not None and not self._read_error:
                    self._wake.set()
                self._schedule()
            try:
                if self._is_active():
                    await self._read()
            except asyncio.CancelledError:
                if self._is_active():
                    self._hide_pending_selection()
                    raise
            except Exception as err:
                self._mark_unconfirmed()
                if self._session_expired(err):
                    request_session_reauthentication(
                        self.coordinator, is_active=self._is_active
                    )
                self._publish()
                await self._persist_read_delay(retry_after_delay(err))
            return self.attributes()

    def _schedule(self) -> None:
        if self._is_active() and self._task is None:
            self._task = self.coordinator.hass.async_create_background_task(
                self._poll(), "enphase_export_limit"
            )

    async def async_start(self) -> None:
        self._stopped = False
        self._sync_pending_issue()
        if self.enabled:
            try:
                await self.async_refresh(background=True)
            except ServiceValidationError:
                self._schedule()

    async def _poll(self) -> None:
        try:
            while self.enabled and not self._stopped:
                await self._wait_for_poll(self._poll_delay())
                if not self.enabled or self._stopped:
                    break
                try:
                    await self.async_refresh(background=True)
                except ServiceValidationError:
                    pass
        finally:
            self._task = None

    async def async_wait_for_intent_transactions(self) -> None:
        """Drain shared intent work and a cancelled summary before replacement."""
        if self._stopped and (summary := self._portal_summary_task) is not None:
            await asyncio.gather(summary, return_exceptions=True)
        async with self._lock:
            if self._unsent_cleanup_pending:
                await self._handle_failed_submission_best_effort()

    def stop(self) -> asyncio.Task[None] | None:
        self._stopped = True
        if self._readback_timer is not None:
            self._expire_readback()
        self._cancel_rejection_timer()
        self._select_preflight_enabled = None
        self._show_pending_selection = False
        self._sync_pending_issue()
        if self._portal_summary_task is not None:
            self._portal_summary_pending = True
            self._portal_summary_task.cancel()
        task = self._task
        if task is not None:
            task.cancel()
        return task
