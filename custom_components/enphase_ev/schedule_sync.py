"""Synchronize Enphase EVSE schedules into Home Assistant schedule helpers."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Coroutine, Iterable
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, time as dt_time, timedelta
import inspect
import json
import logging
import time
from typing import TYPE_CHECKING, Any, Callable, Literal, Protocol, TypeVar, cast

from homeassistant.components import websocket_api
from homeassistant.components.schedule.const import (
    CONF_ALL_DAYS,
    CONF_FROM,
    CONF_TO,
    DOMAIN as SCHEDULE_DOMAIN,
)
from homeassistant.core import HomeAssistant, callback as ha_callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import (
    async_call_later,
    async_track_time_interval,
)
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from .api import EnphaseLoginWallUnauthorized, InvalidPayloadError, SchedulerUnavailable
from .api_client.common import evse_write_dispatch_scope
from .cloud_retry import retry_after_delay
from .endpoint_policies import EVSE_SCHEDULE_READ_POLICY
from .control_updates import (
    current_control_value,
    require_evse_control_status,
    tracked_control,
)
from .const import (
    DEFAULT_SCHEDULE_SYNC_ENABLED,
    DOMAIN,
    OPT_SCHEDULE_SYNC_ENABLED,
)
from .log_redaction import redact_identifier, redact_text
from .request_metrics import request_metrics_scope
from .schedule import accepted_slot_map, normalize_slot_payload, slot_enabled

if TYPE_CHECKING:
    from .coordinator import EnphaseCoordinator
    from .runtime_data import EnphaseConfigEntry

_LOGGER = logging.getLogger(__name__)

_CallbackT = TypeVar("_CallbackT", bound=Callable[..., object])


def callback(func: _CallbackT) -> _CallbackT:
    """Apply Home Assistant's callback marker with its identity type preserved."""

    return cast(_CallbackT, ha_callback(func))


class ScheduleStorageCollection(Protocol):
    """Storage operations used by the schedule sync cleanup path."""

    data: dict[str, Any]

    async def async_delete_item(self, item_id: str) -> None: ...


SYNC_INTERVAL = timedelta(minutes=5)
SYNC_REFRESH_CONCURRENCY = 3
type RefreshReason = Literal[
    "startup",
    "interval",
    "coordinator",
    "manual",
    "patch",
    "replace_prepare",
    "service",
    "editor_refresh",
]
# Scheduler writes often return before reads reflect the new slot state.
PATCH_REFRESH_DELAY_S = 1.0
SCHEDULE_SYNC_STOP_TIMEOUT_S = 10.0
SYNC_CAPTURE_ERRORS = (RuntimeError, TypeError, ValueError, AttributeError)


@dataclass(frozen=True, slots=True)
class ScheduleReadCooldown:
    """Allow explicit reads to bypass local delays only."""

    until: float
    failures: int
    provider_until: float
    warned: bool

    def allows_read(self, now: float, *, automatic: bool) -> bool:
        """Always honor the provider deadline, including for verification."""
        return now >= (self.until if automatic else self.provider_until)


@dataclass(frozen=True, slots=True)
class _ScheduleRead:
    slots: dict[str, dict[str, Any]]
    timestamp: str | None
    config: dict[str, Any] | None
    tokens: dict[tuple[str, str | None], object]


type _ReadResult = tuple[str, _ScheduleRead | Exception]


class ScheduleSync:
    """Mirror Enphase scheduler slots into Home Assistant helper entities."""

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator: EnphaseCoordinator,
        config_entry: EnphaseConfigEntry | None = None,
    ) -> None:
        self.hass = hass
        self._coordinator = coordinator
        self._config_entry = config_entry
        self._slot_cache: dict[str, dict[str, dict[str, Any]]] = {}
        self._read_cooldowns: dict[str, ScheduleReadCooldown] = {}
        self._read_serials: set[str] = set()
        self._schedule_confirmed_until: dict[str, datetime] = {}
        self._cancel_schedule_authority_expiry: Callable[[], None] | None = None
        self._meta_cache: dict[str, str | None] = {}
        self._config_cache: dict[str, dict[str, Any]] = {}
        self._lock = asyncio.Lock()
        self._mutation_locks: dict[str, asyncio.Lock] = {}
        self._mutation_revisions: dict[str, int] = {}
        self._lifecycle_lock = asyncio.Lock()
        self._lifecycle_generation = 0
        self._storage_collection: ScheduleStorageCollection | None = None
        self._unsub_interval: Callable[[], None] | None = None
        self._unsub_coordinator: Callable[[], None] | None = None
        self._listeners: list[tuple[Callable[[], None], bool]] = []
        self._disabled_cleanup_done = False
        self._storage_sanitize_done = False
        self._last_refresh_check: datetime | None = None
        self._last_read_attempt: datetime | None = None
        self._last_error: str | None = None
        self._last_status: str | None = None
        self._pending_patch_refresh: set[str] = set()
        self._pending_patch_refresh_cancels: dict[str, Callable[[], None]] = {}
        self._pending_patch_refresh_tasks: dict[str, asyncio.Future[None]] = {}
        self._refresh_tasks: set[asyncio.Future[None]] = set()
        self._stopping = False

    async def async_start(self) -> None:
        async with self._lifecycle_lock:
            self._lifecycle_generation += 1
            generation = self._lifecycle_generation
            self._stopping = True
            await self._async_stop_locked()
            self._stopping = False
            self._disabled_cleanup_done = False
            if not self._sync_enabled():
                await self._async_disable_support_locked()
                return
            await self._remove_all_helpers()
            if self._stopping or generation != self._lifecycle_generation:
                return
            self._unsub_interval = async_track_time_interval(
                self.hass, self._handle_interval, SYNC_INTERVAL
            )
            try:
                self._unsub_coordinator = self._coordinator.async_add_listener(
                    self._handle_coordinator_update
                )
            except Exception:
                self._unsub_coordinator = None
        await self.async_refresh(reason="startup")

    async def async_stop(self) -> bool:
        """Return whether all schedule work stopped within the teardown budget."""
        self._stopping = True
        self._lifecycle_generation += 1
        async with self._lifecycle_lock:
            return await self._async_stop_locked()

    async def _async_stop_locked(self) -> bool:
        """Stop subscriptions and tasks while holding the lifecycle lock."""

        self._schedule_confirmed_until.clear()
        self._schedule_authority_expiry()
        if self._unsub_interval is not None:
            self._unsub_interval()
            self._unsub_interval = None
        if self._unsub_coordinator is not None:
            self._unsub_coordinator()
            self._unsub_coordinator = None
        for cancel in self._pending_patch_refresh_cancels.values():
            cancel()
        self._pending_patch_refresh_cancels.clear()
        tasks = tuple(
            {
                *self._pending_patch_refresh_tasks.values(),
                *self._refresh_tasks,
            }
        )
        for task in tasks:
            task.cancel()
        self._pending_patch_refresh_tasks.clear()
        self._refresh_tasks.clear()
        self._pending_patch_refresh.clear()
        if tasks:
            done, pending = await asyncio.wait(
                tasks,
                timeout=SCHEDULE_SYNC_STOP_TIMEOUT_S,
            )
            if done:
                await asyncio.gather(*done, return_exceptions=True)
            if pending:
                self._refresh_tasks.update(pending)
                for task in pending:
                    task.add_done_callback(self._refresh_tasks.discard)
                _LOGGER.warning(
                    "Timed out waiting for %s Enphase schedule task(s) to stop",
                    len(pending),
                )
                return False
        return True

    def _lifecycle_active(self, generation: int) -> bool:
        """Reject work resumed after stop, including an intervening restart."""
        return not self._stopping and generation == self._lifecycle_generation

    def capture_read_cooldowns(self) -> tuple[tuple[str, ScheduleReadCooldown], ...]:
        """Keep active retry limits across an entry reload."""
        now = time.monotonic()
        return tuple(
            (sn, state)
            for sn, state in self._read_cooldowns.items()
            if state.until > now
        )

    def restore_read_cooldowns(
        self, states: tuple[tuple[str, ScheduleReadCooldown], ...]
    ) -> None:
        """Restore deadlines without carrying over slots or edit authority."""
        self._read_cooldowns.update(states)

    def diagnostics(self) -> dict[str, Any]:
        return {
            "enabled": self._sync_enabled(),
            "last_sync": (
                self._last_read_attempt.isoformat() if self._last_read_attempt else None
            ),
            "last_status": self._last_status,
            "last_error": self._last_error,
            "read_cooldowns": [
                {
                    "charger": f"[schedule_charger_{index}]",
                    "failures": cooldown.failures,
                    "retry_in_s": max(0, round(cooldown.until - time.monotonic())),
                }
                for index, cooldown in enumerate(self._read_cooldowns.values(), start=1)
            ],
            "cached_serials": sorted(self._slot_cache.keys()),
        }

    @callback
    def async_add_listener(
        self, listener: Callable[[], None], *, also_on_coordinator: bool = False
    ) -> Callable[[], None]:
        registration = (listener, also_on_coordinator)
        self._listeners.append(registration)

        def _unsub() -> None:
            if registration in self._listeners:
                self._listeners.remove(registration)

        return _unsub

    @callback
    def _notify_listeners(self, *, coordinator_notified: bool = False) -> None:
        for listener, also_on_coordinator in list(self._listeners):
            if coordinator_notified and also_on_coordinator:
                continue
            try:
                listener()
            except Exception:  # noqa: BLE001 - keep other listeners alive
                _LOGGER.exception("Schedule sync listener error")

    def get_slot(self, sn: str, slot_id: str) -> dict[str, Any] | None:
        return self._confirmed_slots(sn).get(slot_id)

    def schedules_read(self, sn: str) -> bool:
        """Return whether a full scheduler read has succeeded for this charger.

        Optimistic cache writes after a create or patch do not count, so the
        cache is not mistaken for the charger's complete schedule list.
        """
        return sn in self._read_serials

    def _confirmed_slots(self, sn: str) -> dict[str, dict[str, Any]]:
        values = self._slot_cache.get(sn, {})
        for control in (
            "evse_schedule_enabled",
            "evse_schedule_replace",
            "evse_schedule_save",
            "evse_schedule_delete",
        ):
            values = current_control_value(
                self._coordinator, control, "slots", values, sn
            )
        return values

    def iter_slots(self) -> Iterable[tuple[str, str, dict[str, Any]]]:
        for serial, slots in self._slot_cache.items():
            for slot_id, slot in self._confirmed_slots(serial).items():
                yield serial, slot_id, slot

    def is_off_peak_eligible(self, sn: str) -> bool:
        config = self._config_cache.get(sn)
        if not isinstance(config, dict):
            return True
        eligible = config.get("isOffPeakEligible")
        if eligible is None:
            return True
        return bool(eligible)

    def _defer_verification(self, sn: str, shared_until: float = 0.0) -> None:
        """Keep a single verification timer until both provider limits expire."""
        if sn in self._pending_patch_refresh_cancels:
            return
        cooldown = self._read_cooldowns.get(sn)
        deadline = max(shared_until, cooldown.provider_until if cooldown else 0.0)
        self._pending_patch_refresh.discard(sn)
        self._schedule_post_patch_refresh(
            sn, delay=max(PATCH_REFRESH_DELAY_S, deadline - time.monotonic())
        )

    @callback
    def _schedule_post_patch_refresh(
        self, sn: str, *, delay: float = PATCH_REFRESH_DELAY_S
    ) -> None:
        if self._stopping:
            return
        generation = self._lifecycle_generation
        if sn in self._pending_patch_refresh:
            return
        self._pending_patch_refresh.add(sn)

        @callback
        def _run(_now: datetime) -> None:
            if not self._lifecycle_active(generation):
                return
            self._pending_patch_refresh_cancels.pop(sn, None)
            coro = self.async_refresh(reason="patch", serials=[sn])
            try:
                task = self.hass.async_create_task(
                    coro,
                    name=f"{DOMAIN}_schedule_patch_refresh_{redact_identifier(sn)}",
                )
            except TypeError:
                coro.close()
                task = self.hass.async_create_task(
                    self.async_refresh(reason="patch", serials=[sn])
                )
            if task is None:
                self._pending_patch_refresh.discard(sn)
                return
            self._pending_patch_refresh_tasks[sn] = task

            def _clear(completed: asyncio.Future[None]) -> None:
                if self._pending_patch_refresh_tasks.get(sn) is completed:
                    self._pending_patch_refresh_tasks.pop(sn, None)
                    if sn not in self._pending_patch_refresh_cancels:
                        self._pending_patch_refresh.discard(sn)

            task.add_done_callback(_clear)

        self._pending_patch_refresh_cancels[sn] = async_call_later(
            self.hass, delay, _run
        )

    def control_available(self, serial: str) -> bool:
        """Require fresh scheduler slots before edits on a cached reload."""
        until = self._schedule_confirmed_until.get(serial)
        return getattr(self._coordinator, "cached_reload", False) is not True or (
            until is not None
            and until > dt_util.utcnow()
            and not self._scheduler_backoff_active()
        )

    def _schedule_authority_expiry(self) -> None:
        if self._cancel_schedule_authority_expiry is not None:
            self._cancel_schedule_authority_expiry()
            self._cancel_schedule_authority_expiry = None
        if (
            not self._schedule_confirmed_until
            or getattr(self._coordinator, "cached_reload", False) is not True
        ):
            return
        when = min(self._schedule_confirmed_until.values())
        delay = max(0.0, (when - dt_util.utcnow()).total_seconds())
        self._cancel_schedule_authority_expiry = async_call_later(
            self.hass, delay, self._expire_schedule_authority
        )

    @callback
    def _expire_schedule_authority(self, _now: datetime) -> None:
        self._cancel_schedule_authority_expiry = None
        now = dt_util.utcnow()
        expired = [
            serial
            for serial, until in self._schedule_confirmed_until.items()
            if until <= now
        ]
        for serial in expired:
            del self._schedule_confirmed_until[serial]
        self._schedule_authority_expiry()
        if expired:
            self._notify_listeners()

    def _scheduler_backoff_active(self) -> bool:
        backoff_active = getattr(self._coordinator, "scheduler_backoff_active", None)
        if not callable(backoff_active):
            return False
        try:
            return bool(backoff_active())
        except SYNC_CAPTURE_ERRORS:
            return False

    def _scheduler_read_blocked(
        self, serials: Iterable[str], verification: bool
    ) -> bool:
        """Recheck shared admission after waiting for either lock or semaphore."""
        if self._scheduler_backoff_active():
            self._last_status = "scheduler_unavailable"
            self._last_error = getattr(self._coordinator, "scheduler_last_error", None)
            if verification:
                for sn in serials:
                    self._defer_verification(
                        sn, self._coordinator.scheduler_backoff_until or 0.0
                    )
            return True
        return False

    def _mark_scheduler_available(self) -> None:
        # A request dispatched before a sibling failed cannot clear its guard.
        if self._scheduler_backoff_active():
            return
        mark_available = getattr(self._coordinator, "mark_scheduler_available", None)
        if callable(mark_available):
            mark_available()

    def _note_scheduler_unavailable(self, err: Exception) -> None:
        note_unavailable = getattr(
            self._coordinator, "note_scheduler_unavailable", None
        )
        if callable(note_unavailable):
            note_unavailable(err)

    def _note_login_wall_unauthorized(self, err: EnphaseLoginWallUnauthorized) -> None:
        """Let the coordinator activate its auth-block path from scheduler calls."""

        self._last_error = redact_text(
            err,
            site_ids=(getattr(self._coordinator, "site_id", None),),
        )
        self._last_status = "auth_failed"
        activate = getattr(
            self._coordinator, "_activate_auth_block_from_login_wall", None
        )
        if callable(activate) and activate(err):
            self._last_status = "auth_blocked"

    async def _disable_support(self) -> None:
        self._stopping = True
        self._lifecycle_generation += 1
        async with self._lifecycle_lock:
            await self._async_disable_support_locked()

    async def _async_disable_support_locked(self) -> None:
        """Disable schedule support while holding the lifecycle lock."""

        self._stopping = True
        if self._disabled_cleanup_done:
            return
        self._disabled_cleanup_done = True
        await self._async_stop_locked()
        await self._remove_all_helpers()
        self._slot_cache.clear()
        self._read_serials.clear()
        self._meta_cache.clear()
        self._config_cache.clear()
        self._last_status = "disabled"
        self._notify_listeners()

    async def _remove_all_helpers(self) -> None:
        collection = await self._ensure_storage_collection()
        ent_reg = er.async_get(self.hass)
        # Remove both entity-registry and storage-collection records because
        # schedule helpers persist independently of the integration entities.
        slot_keys: set[tuple[str, str]] = {
            (serial, slot_id)
            for serial, slots in self._slot_cache.items()
            for slot_id in slots
            if serial and slot_id
        }

        for entry in list(ent_reg.entities.values()):
            entry_domain = getattr(entry, "domain", None)
            if entry_domain is None:
                entry_domain = entry.entity_id.partition(".")[0]
            if entry_domain != SCHEDULE_DOMAIN:
                continue
            unique_id = getattr(entry, "unique_id", "") or ""
            if not unique_id.startswith(f"{DOMAIN}:"):
                continue
            entry_config_id = getattr(entry, "config_entry_id", None)
            if (
                self._config_entry is not None
                and entry_config_id is not None
                and entry_config_id != self._config_entry.entry_id
            ):
                continue
            serial, slot_id = self._parse_slot_id(unique_id)
            if serial and slot_id:
                slot_keys.add((serial, slot_id))
            ent_reg.async_remove(entry.entity_id)

        if collection is not None:
            for item_id in list(collection.data):
                if not isinstance(item_id, str):
                    continue
                if not item_id.startswith(f"{DOMAIN}:"):
                    continue
                serial, slot_id = self._parse_slot_id(item_id)
                if serial and slot_id:
                    slot_keys.add((serial, slot_id))
                # Deletion awaits the collection listeners and entity removal.
                # Draining all HA tasks here can wait for the update listener
                # whose unload is waiting for our lifecycle lock.
                await collection.async_delete_item(item_id)

        for serial, slot_id in slot_keys:
            switch_unique_id = f"{DOMAIN}:{serial}:schedule:{slot_id}:enabled"
            switch_entity_id = ent_reg.async_get_entity_id(
                "switch", DOMAIN, switch_unique_id
            )
            if switch_entity_id:
                ent_reg.async_remove(switch_entity_id)

        known_serials: set[str] = set()
        serial_provider = getattr(self._coordinator, "iter_serials", None)
        if callable(serial_provider):
            try:
                known_serials = {str(sn) for sn in serial_provider() if sn}
            except Exception:
                known_serials = set()
        if not known_serials:
            serials = getattr(self._coordinator, "serials", None)
            if isinstance(serials, (list, set, tuple)):
                known_serials = {str(sn) for sn in serials if sn}

        for entry in list(ent_reg.entities.values()):
            entry_domain = getattr(entry, "domain", None)
            if entry_domain is None:
                entry_domain = entry.entity_id.partition(".")[0]
            if entry_domain != "switch":
                continue
            entry_platform = getattr(entry, "platform", None)
            if entry_platform is not None and entry_platform != DOMAIN:
                continue
            unique_id = entry.unique_id or ""
            if (
                not unique_id.startswith(f"{DOMAIN}:")
                or ":schedule:" not in unique_id
                or not unique_id.endswith(":enabled")
            ):
                continue
            entry_config_id = getattr(entry, "config_entry_id", None)
            if (
                self._config_entry is not None
                and entry_config_id is not None
                and entry_config_id != self._config_entry.entry_id
            ):
                continue
            base_unique_id = unique_id[: -len(":enabled")]
            serial, slot_id = self._parse_slot_id(base_unique_id)
            if serial is None or slot_id is None:
                continue
            if known_serials and serial not in known_serials:
                continue
            ent_reg.async_remove(entry.entity_id)

    @staticmethod
    def _parse_slot_id(unique_id: str) -> tuple[str | None, str | None]:
        prefix = f"{DOMAIN}:"
        if not unique_id.startswith(prefix):
            return None, None
        rest = unique_id[len(prefix) :]
        serial, sep, slot_id = rest.partition(":schedule:")
        if not sep or not serial or not slot_id:
            return None, None
        return serial, slot_id

    async def _async_mutate_serial(
        self, sn: str, mutation: Callable[[], Awaitable[bool]]
    ) -> bool:
        """Serialize one charger's writes and invalidate older read results."""

        generation = self._lifecycle_generation
        lock = self._mutation_locks.setdefault(sn, asyncio.Lock())
        async with lock:
            if not self._lifecycle_active(generation) or not self._sync_enabled():
                return False
            require_evse_control_status(self._coordinator, sn)
            if not self.control_available(sn):
                return False

            def authorize() -> None:
                require_evse_control_status(self._coordinator, sn)
                if (
                    not self._lifecycle_active(generation)
                    or not self._sync_enabled()
                    or not self.control_available(sn)
                ):
                    raise ServiceValidationError(
                        translation_domain=DOMAIN,
                        translation_key="scheduler_service_unavailable",
                    )

            guard = (
                evse_write_dispatch_scope(authorize)
                if getattr(self._coordinator, "cached_reload", False) is True
                else nullcontext()
            )
            with guard:
                accepted = await mutation()
            if accepted and self._lifecycle_active(generation):
                self._mutation_revisions[sn] = self._mutation_revisions.get(sn, 0) + 1
            return accepted

    @tracked_control(
        "evse_schedule_enabled",
        arguments=("slot_id", "enabled"),
        serial_argument="sn",
        group="evse_schedule",
    )
    async def async_set_slot_enabled(
        self, sn: str, slot_id: str, enabled: bool
    ) -> bool:
        return await self._async_mutate_serial(
            sn, lambda: self._async_set_slot_enabled(sn, slot_id, enabled)
        )

    async def _async_set_slot_enabled(
        self, sn: str, slot_id: str, enabled: bool
    ) -> bool:
        if self._stopping:
            return False
        generation = self._lifecycle_generation
        if not self._sync_enabled():
            return False
        if self._scheduler_backoff_active():
            self._last_status = "scheduler_unavailable"
            self._last_error = getattr(self._coordinator, "scheduler_last_error", None)
            return False
        slot = self._slot_cache.get(sn, {}).get(slot_id)
        if not slot:
            return False
        schedule_type = str(slot.get("scheduleType") or "")
        if schedule_type == "OFF_PEAK" and not self.is_off_peak_eligible(sn):
            _LOGGER.debug(
                "Skipping OFF_PEAK toggle for %s: not eligible for off-peak schedules",
                redact_identifier(sn),
            )
            return False
        slot_states: dict[str, bool] = {}
        for cached_id, cached_slot in self._slot_cache.get(sn, {}).items():
            desired = slot_enabled(cached_slot)
            if cached_id == slot_id:
                desired = bool(enabled)
            slot_states[str(cached_id)] = desired
        if not slot_states:
            return False
        try:
            response = await self._coordinator.client.patch_schedule_states(
                sn, slot_states=slot_states
            )
            if not self._lifecycle_active(generation):
                return True
            self._mark_scheduler_available()
        except EnphaseLoginWallUnauthorized as err:
            if not self._lifecycle_active(generation):
                return False
            self._note_login_wall_unauthorized(err)
            return False
        except SchedulerUnavailable as err:
            if not self._lifecycle_active(generation):
                return False
            self._last_error = redact_text(
                err,
                site_ids=(getattr(self._coordinator, "site_id", None),),
                identifiers=(sn,),
            )
            self._last_status = "scheduler_unavailable"
            self._note_scheduler_unavailable(err)
            return False
        except Exception as err:  # noqa: BLE001
            if not self._lifecycle_active(generation):
                return False
            _LOGGER.warning(
                "Schedule state PATCH failed for %s: %s",
                redact_identifier(sn),
                redact_text(
                    err,
                    site_ids=(getattr(self._coordinator, "site_id", None),),
                    identifiers=(sn,),
                ),
            )
            return False
        for cached_id, desired in slot_states.items():
            updated_slot = self._slot_cache.get(sn, {}).get(cached_id)
            if updated_slot is not None:
                updated_slot["enabled"] = bool(desired)
        needs_refresh = True
        if isinstance(response, dict):
            data = response.get("data")
            body = data if isinstance(data, dict) else {}
            slots_supplied = isinstance(data, list) or "slots" in body
            slot_map = accepted_slot_map(
                data if isinstance(data, list) else body.get("slots")
            )
            if slot_map or not slots_supplied:
                meta = response.get("meta")
                if isinstance(meta, dict) and meta.get("serverTimeStamp"):
                    self._meta_cache[sn] = meta.get("serverTimeStamp")
                config = body.get("config")
                if isinstance(config, dict):
                    self._config_cache[sn] = config
            if slot_map:
                self._slot_cache[sn] = slot_map
                needs_refresh = False
        if needs_refresh:
            self._schedule_post_patch_refresh(sn)
        self._notify_listeners()
        return True

    @callback
    def _handle_interval(self, *_args: object) -> None:
        self._schedule_refresh_task(
            self.async_refresh(reason="interval"),
            f"{DOMAIN}_schedule_interval_refresh",
            fallback=lambda: self.async_refresh(reason="interval"),
        )

    def _schedule_refresh_task(
        self,
        coro: Coroutine[Any, Any, None],
        name: str,
        *,
        fallback: Callable[[], Coroutine[Any, Any, None]],
    ) -> None:
        """Schedule and retain a refresh for deterministic shutdown."""

        if self._stopping:
            coro.close()
            return
        try:
            task = self.hass.async_create_task(coro, name=name)
        except TypeError:
            coro.close()
            task = self.hass.async_create_task(fallback())
        if not isinstance(task, asyncio.Future):
            return
        self._refresh_tasks.add(task)
        task.add_done_callback(self._refresh_tasks.discard)

    def _coordinator_read_targets(self) -> list[str] | None:
        """Return all chargers (None) when stale, otherwise only retries due now."""
        if (
            self._last_refresh_check is None
            or dt_util.utcnow() - self._last_refresh_check >= SYNC_INTERVAL
        ):
            return None
        if not self._read_cooldowns or self._scheduler_backoff_active():
            return []
        now = time.monotonic()
        return [
            sn
            for sn in self._coordinator.iter_serials()
            if (cooldown := self._read_cooldowns.get(sn)) is not None
            and cooldown.allows_read(now, automatic=True)
        ]

    @callback
    def _handle_coordinator_update(self) -> None:
        if self._coordinator_read_targets() == []:
            return
        self._schedule_refresh_task(
            self._refresh_if_stale(),
            f"{DOMAIN}_schedule_coordinator_refresh",
            fallback=self._refresh_if_stale,
        )

    async def _refresh_if_stale(self) -> None:
        targets = self._coordinator_read_targets()
        if targets != []:
            await self.async_refresh(reason="coordinator", serials=targets)

    async def async_refresh(
        self, *, reason: RefreshReason = "manual", serials: Iterable[str] | None = None
    ) -> None:
        await self._async_refresh_impl(reason=reason, serials=serials)

    async def _async_refresh_impl(
        self, *, reason: RefreshReason, serials: Iterable[str] | None
    ) -> bool:
        """Return whether every requested read was published successfully."""
        if self._stopping:
            return False
        generation = self._lifecycle_generation
        if not self._sync_enabled():
            self._last_status = "disabled"
            await self._disable_support()
            return False
        verification = reason == "patch"
        write_related_read = verification or reason == "replace_prepare"
        automatic = not write_related_read and reason not in {
            "manual",
            "editor_refresh",
            "service",
        }
        if self._lock.locked() and not write_related_read:
            # Coordinator updates can arrive while an interval refresh is still
            # running; the next scheduled tick will catch up.
            return False
        async with self._lock:
            if not self._lifecycle_active(generation):
                return False
            serial_list = (
                list(serials)
                if serials is not None
                else self._coordinator.iter_serials()
            )
            unique_serials = [sn for sn in dict.fromkeys(serial_list) if sn]
            if self._scheduler_read_blocked(unique_serials, verification):
                return False
            if not self._has_scheduler_bearer():
                self._last_status = "missing_bearer"
                return False
            now = time.monotonic()
            due = []
            for sn in unique_serials:
                cooldown = self._read_cooldowns.get(sn)
                if cooldown is None or cooldown.allows_read(now, automatic=automatic):
                    due.append(sn)
                elif verification:
                    self._defer_verification(sn)
            success = True
            results: list[_ReadResult] = []
            if due:
                semaphore = asyncio.Semaphore(SYNC_REFRESH_CONCURRENCY)

                async def _fetch_one(
                    sn: str,
                ) -> _ReadResult | None:
                    async with semaphore:
                        if self._scheduler_read_blocked((sn,), verification):
                            return None
                        read_revisions[sn] = self._mutation_revisions.get(sn, 0)
                        outcome = await self._async_fetch_serial_sync(sn)
                        # A sibling may still be waiting when a reload begins.
                        # Record completed reads before the batch can be cancelled.
                        if self._lifecycle_active(generation):
                            self._record_read_outcome(sn, outcome)
                        return sn, outcome

                read_revisions: dict[str, int] = {}
                tasks = []
                with request_metrics_scope("schedule_sync"):
                    async with asyncio.TaskGroup() as group:
                        for sn in due:
                            tasks.append(
                                group.create_task(
                                    _fetch_one(sn),
                                    name=f"{DOMAIN}_schedule_fetch_{redact_identifier(sn)}",
                                )
                            )
                if not self._lifecycle_active(generation):
                    return False
                for task in tasks:
                    result = task.result()
                    if result is None:
                        continue
                    sn, outcome = result
                    current = read_revisions[sn] == self._mutation_revisions.get(sn, 0)
                    if verification and not current:
                        self._defer_verification(sn)
                    if isinstance(outcome, Exception) or current:
                        results.append(result)
                if read_revisions:
                    self._last_read_attempt = dt_util.utcnow()
                success = self._apply_read_batch(results) and len(
                    read_revisions
                ) == len(due)
            self._last_refresh_check = dt_util.utcnow()
            if success and any(sn in self._read_cooldowns for sn in unique_serials):
                self._last_status = "read_cooldown"
            elif success:
                self._last_status = f"ok:{reason}"
            return success and len(results) == len(unique_serials)

    async def _patch_slot(
        self, sn: str, slot_id: str, slot_patch: dict[str, Any]
    ) -> bool:
        if self._stopping:
            return False
        generation = self._lifecycle_generation
        if slot_id not in self._slot_cache.get(sn, {}):
            return False
        if self._scheduler_backoff_active():
            self._last_status = "scheduler_unavailable"
            self._last_error = getattr(self._coordinator, "scheduler_last_error", None)
            return False
        try:
            slot_patch = normalize_slot_payload(slot_patch)
            slot_patch["id"] = str(slot_id)
            response = await self._coordinator.client.patch_schedule(
                sn, slot_id, slot_patch
            )
            if not self._lifecycle_active(generation):
                return True
            self._mark_scheduler_available()
        except EnphaseLoginWallUnauthorized as err:
            if not self._lifecycle_active(generation):
                return False
            self._note_login_wall_unauthorized(err)
            return False
        except SchedulerUnavailable as err:
            if not self._lifecycle_active(generation):
                return False
            self._last_error = redact_text(
                err,
                site_ids=(getattr(self._coordinator, "site_id", None),),
                identifiers=(sn,),
            )
            self._last_status = "scheduler_unavailable"
            self._note_scheduler_unavailable(err)
            return False
        except Exception as err:  # noqa: BLE001
            if not self._lifecycle_active(generation):
                return False
            _LOGGER.warning(
                "Schedule PATCH failed for %s: %s",
                redact_identifier(sn),
                redact_text(
                    err,
                    site_ids=(getattr(self._coordinator, "site_id", None),),
                    identifiers=(sn,),
                ),
            )
            return False
        new_timestamp = None
        if isinstance(response, dict):
            meta = response.get("meta")
            if isinstance(meta, dict):
                new_timestamp = meta.get("serverTimeStamp")
            data = response.get("data")
            if isinstance(data, dict):
                inner_meta = data.get("meta")
                if isinstance(inner_meta, dict) and not new_timestamp:
                    new_timestamp = inner_meta.get("serverTimeStamp")
        if new_timestamp:
            self._meta_cache[sn] = new_timestamp
        self._slot_cache.setdefault(sn, {})[slot_id] = slot_patch
        self._schedule_post_patch_refresh(sn)
        self._notify_listeners()
        return True

    async def _create_slot(
        self,
        sn: str,
        slot: dict[str, Any],
        on_created: Callable[[str], None] | None = None,
    ) -> bool:
        if self._stopping:
            return False
        generation = self._lifecycle_generation
        if self._scheduler_backoff_active():
            self._last_status = "scheduler_unavailable"
            self._last_error = getattr(self._coordinator, "scheduler_last_error", None)
            return False
        slot_payload = normalize_slot_payload(slot)
        previous_ids = set(self._slot_cache.get(sn, {}))
        try:
            response = await self._coordinator.client.create_schedule(sn, slot_payload)
            if not self._lifecycle_active(generation):
                return True
            self._mark_scheduler_available()
        except EnphaseLoginWallUnauthorized as err:
            if not self._lifecycle_active(generation):
                return False
            self._note_login_wall_unauthorized(err)
            return False
        except SchedulerUnavailable as err:
            if not self._lifecycle_active(generation):
                return False
            self._last_error = redact_text(
                err,
                site_ids=(getattr(self._coordinator, "site_id", None),),
                identifiers=(sn,),
            )
            self._last_status = "scheduler_unavailable"
            self._note_scheduler_unavailable(err)
            return False
        except Exception as err:  # noqa: BLE001
            if not self._lifecycle_active(generation):
                return False
            _LOGGER.warning(
                "Schedule create failed for %s: %s",
                redact_identifier(sn),
                redact_text(
                    err,
                    site_ids=(getattr(self._coordinator, "site_id", None),),
                    identifiers=(sn,),
                ),
            )
            self._last_error = redact_text(
                err,
                site_ids=(getattr(self._coordinator, "site_id", None),),
                identifiers=(sn,),
            )
            self._last_status = "create_failed"
            return False

        new_timestamp = None
        created_slot_id = ""
        if isinstance(response, dict):
            meta = response.get("meta")
            if isinstance(meta, dict):
                new_timestamp = meta.get("serverTimeStamp")
            data = response.get("data")
            if isinstance(data, str) and data.strip():
                created_slot_id = data.strip()
            elif isinstance(data, dict):
                inner_meta = data.get("meta")
                if isinstance(inner_meta, dict) and not new_timestamp:
                    new_timestamp = inner_meta.get("serverTimeStamp")
                candidate_id = data.get("id")
                if candidate_id is not None and str(candidate_id).strip():
                    created_slot_id = str(candidate_id).strip()
        if new_timestamp:
            self._meta_cache[sn] = new_timestamp
        if created_slot_id and created_slot_id not in previous_ids:
            slot_payload["id"] = created_slot_id
            runtime = getattr(self._coordinator, "control_updates", None)
            if runtime:
                from .control_values import requested_control_values

                runtime.set_requested(
                    "evse_schedule_save",
                    requested_control_values(
                        "evse_schedule_save", {"slot": slot_payload}, self._coordinator
                    ),
                    sn,
                )
            self._slot_cache.setdefault(sn, {}).setdefault(
                created_slot_id, slot_payload
            )
        elif created_slot_id:
            # A duplicate ID must never transfer the draft to an existing slot.
            self._schedule_post_patch_refresh(sn)
            return False
        if on_created is not None:
            # An empty response leaves the client-generated ID unconfirmed.
            # Only a subsequent inventory containing it can select the slot.
            on_created(created_slot_id or str(slot_payload.get("id") or ""))
        self._schedule_post_patch_refresh(sn)
        self._notify_listeners()
        return True

    def _record_read_outcome(self, sn: str, outcome: _ScheduleRead | Exception) -> None:
        """Track schedule transport health independently of cache publication."""
        if isinstance(outcome, _ScheduleRead):
            self._read_cooldowns.pop(sn, None)
            return
        error = outcome
        if (
            isinstance(error, SchedulerUnavailable)
            and not self._scheduler_backoff_active()
        ):
            # Start the shared guard immediately so a reload can transfer it
            # even while a sibling read is still pending.
            self._note_scheduler_unavailable(error)
        provider_delay = retry_after_delay(error) or 0.0
        login_wall = isinstance(error, EnphaseLoginWallUnauthorized)
        if login_wall and not provider_delay:
            return
        previous = self._read_cooldowns.get(sn)
        failures = previous.failures + 1 if previous else 1
        now = time.monotonic()
        provider_until = now + provider_delay
        delay = EVSE_SCHEDULE_READ_POLICY.failure_delay(failures)
        warned = previous is not None and previous.warned
        individual = not login_wall and not isinstance(error, SchedulerUnavailable)
        self._read_cooldowns[sn] = ScheduleReadCooldown(
            until=max(now + delay, provider_until),
            failures=failures,
            provider_until=provider_until,
            warned=warned or individual,
        )
        if individual and not warned:
            _LOGGER.warning(
                "Failed to fetch schedules for %s: %s",
                redact_identifier(sn),
                self._read_error_text(sn, error),
            )

    def _read_error_text(self, sn: str, error: Exception) -> str:
        return redact_text(
            error,
            site_ids=(getattr(self._coordinator, "site_id", None),),
            identifiers=(sn,),
        )

    async def _async_fetch_serial_sync(self, sn: str) -> _ScheduleRead | Exception:
        runtime = getattr(self._coordinator, "control_updates", None)
        tokens = runtime.read_tokens() if runtime else {}
        try:
            response = await self._coordinator.client.get_schedules(sn)
        except Exception as err:  # noqa: BLE001
            return err
        if (
            not isinstance(response, dict)
            or (slots := accepted_slot_map(response.get("slots"))) is None
        ):
            return InvalidPayloadError("Scheduler response contained invalid slots")
        meta = response.get("meta")
        timestamp = meta.get("serverTimeStamp") if isinstance(meta, dict) else None
        config = response.get("config")
        return _ScheduleRead(
            slots, timestamp, config if isinstance(config, dict) else None, tokens
        )

    def _apply_read_batch(self, results: list[_ReadResult]) -> bool:
        """Resolve shared scheduler health once, regardless of charger order."""
        errors = [(sn, err) for sn, err in results if isinstance(err, Exception)]
        reads = [(sn, read) for sn, read in results if isinstance(read, _ScheduleRead)]
        revoked = False
        for sn, _ in errors:
            if self._schedule_confirmed_until.pop(sn, None) is not None:
                revoked = True
        outage = next(
            ((sn, err) for sn, err in errors if isinstance(err, SchedulerUnavailable)),
            None,
        )
        if outage:
            sn, outage_error = outage
            self._last_error = self._read_error_text(sn, outage_error)
            self._last_status = "scheduler_unavailable"
        # Authentication takes display precedence without losing a sibling's
        # shared outage deadline.
        login_error = next(
            (err for _, err in errors if isinstance(err, EnphaseLoginWallUnauthorized)),
            None,
        )
        if login_error:
            self._note_login_wall_unauthorized(login_error)
            reads.clear()
        elif not outage:
            if reads:
                self._mark_scheduler_available()
                self._last_error = None
            if errors:
                self._last_status = "read_cooldown"
                self._last_error = self._read_error_text(*errors[0])
        publish_controls = False
        for sn, response in reads:
            if self._apply_schedule_read(sn, response):
                publish_controls = True
        if reads or (
            revoked and getattr(self._coordinator, "cached_reload", False) is True
        ):
            self._schedule_authority_expiry()
            if publish_controls:
                self._coordinator.control_updates.publish()
            self._notify_listeners(coordinator_notified=publish_controls)
        return not errors

    def _apply_schedule_read(self, sn: str, response: _ScheduleRead) -> bool:
        """Apply one read and defer control publication until the batch is complete."""
        if response.timestamp:
            self._meta_cache[sn] = response.timestamp
        else:
            self._meta_cache.pop(sn, None)
        if response.config is not None:
            self._config_cache[sn] = response.config
        else:
            self._config_cache.pop(sn, None)
        self._schedule_confirmed_until[sn] = dt_util.utcnow() + SYNC_INTERVAL
        self._slot_cache[sn] = response.slots
        self._read_serials.add(sn)
        runtime = getattr(self._coordinator, "control_updates", None)
        publish_controls = False
        if runtime:
            values = {"slots": response.slots}
            for control in (
                "evse_schedule_enabled",
                "evse_schedule_replace",
                "evse_schedule_save",
                "evse_schedule_delete",
            ):
                if runtime.observe(
                    control, sn, values, response.tokens, batch_read=True
                ):
                    publish_controls = True
        return publish_controls

    def _default_server_timestamp(self) -> str:
        return cast(str, dt_util.utcnow().isoformat(timespec="milliseconds"))

    @tracked_control(
        "evse_schedule_replace",
        arguments=("slots",),
        serial_argument="sn",
        group="evse_schedule",
    )
    async def async_replace_slots(self, sn: str, slots: list[dict[str, Any]]) -> bool:
        return await self._async_mutate_serial(
            sn, lambda: self._async_replace_slots(sn, slots)
        )

    async def _async_replace_slots(self, sn: str, slots: list[dict[str, Any]]) -> bool:
        if self._stopping:
            return False
        generation = self._lifecycle_generation
        if not self._sync_enabled():
            return False
        if self._scheduler_backoff_active():
            self._last_status = "scheduler_unavailable"
            self._last_error = getattr(self._coordinator, "scheduler_last_error", None)
            return False
        server_timestamp = self._meta_cache.get(sn)
        if not server_timestamp:
            # Collection writes need the server timestamp as optimistic
            # concurrency metadata.
            prepared = await self._async_refresh_impl(
                reason="replace_prepare", serials=[sn]
            )
            server_timestamp = self._meta_cache.get(sn)
            if not self._lifecycle_active(generation):
                return False
            require_evse_control_status(self._coordinator, sn)
            if (
                not prepared
                or self._scheduler_backoff_active()
                or not self.control_available(sn)
            ):
                return False
        payload_slots: list[dict[str, Any]] = []
        for slot in slots:
            if not isinstance(slot, dict):
                continue
            payload_slots.append(normalize_slot_payload(slot))
        try:
            response = await self._coordinator.client.patch_schedules(
                sn,
                server_timestamp=server_timestamp or self._default_server_timestamp(),
                slots=payload_slots,
            )
            if not self._lifecycle_active(generation):
                return True
            self._mark_scheduler_available()
        except EnphaseLoginWallUnauthorized as err:
            if not self._lifecycle_active(generation):
                return False
            self._note_login_wall_unauthorized(err)
            return False
        except SchedulerUnavailable as err:
            if not self._lifecycle_active(generation):
                return False
            self._last_error = redact_text(
                err,
                site_ids=(getattr(self._coordinator, "site_id", None),),
                identifiers=(sn,),
            )
            self._last_status = "scheduler_unavailable"
            self._note_scheduler_unavailable(err)
            return False
        except Exception as err:  # noqa: BLE001
            if not self._lifecycle_active(generation):
                return False
            _LOGGER.warning(
                "Schedule collection PATCH failed for %s: %s",
                redact_identifier(sn),
                redact_text(
                    err,
                    site_ids=(getattr(self._coordinator, "site_id", None),),
                    identifiers=(sn,),
                ),
            )
            return False

        new_timestamp = None
        config = None
        response_slots: object = [slot for slot in payload_slots if slot.get("id")]
        if isinstance(response, dict):
            meta = response.get("meta")
            if isinstance(meta, dict):
                new_timestamp = meta.get("serverTimeStamp")
            data = response.get("data")
            if isinstance(data, dict):
                inner_meta = data.get("meta")
                if isinstance(inner_meta, dict) and not new_timestamp:
                    new_timestamp = inner_meta.get("serverTimeStamp")
                config = data.get("config")
                response_slots = data.get("slots", response_slots)
            elif isinstance(data, list):
                response_slots = data
        if (slot_map := accepted_slot_map(response_slots)) is not None:
            if new_timestamp:
                self._meta_cache[sn] = new_timestamp
            if isinstance(config, dict):
                self._config_cache[sn] = config
            self._slot_cache[sn] = slot_map
        self._schedule_post_patch_refresh(sn)
        self._notify_listeners()
        return True

    @tracked_control(
        "evse_schedule_save",
        arguments=("slot",),
        serial_argument="sn",
        group="evse_schedule",
    )
    async def async_upsert_slot(
        self,
        sn: str,
        slot: dict[str, Any],
        *,
        on_created: Callable[[str], None] | None = None,
    ) -> bool:
        return await self._async_mutate_serial(
            sn, lambda: self._async_upsert_slot(sn, slot, on_created)
        )

    async def _async_upsert_slot(
        self, sn: str, slot: dict[str, Any], on_created: Callable[[str], None] | None
    ) -> bool:
        slot_id = str(slot.get("id") or "")
        if slot_id and slot_id in self._slot_cache.get(sn, {}):
            return await self._patch_slot(sn, slot_id, slot)
        return await self._create_slot(sn, slot, on_created)

    @tracked_control(
        "evse_schedule_delete",
        arguments=("slot_id",),
        serial_argument="sn",
        group="evse_schedule",
    )
    async def async_delete_slot(self, sn: str, slot_id: str) -> bool:
        return await self._async_mutate_serial(
            sn, lambda: self._async_delete_slot(sn, slot_id)
        )

    async def _async_delete_slot(self, sn: str, slot_id: str) -> bool:
        if self._stopping:
            return False
        generation = self._lifecycle_generation
        if slot_id not in self._slot_cache.get(sn, {}):
            return False
        if self._scheduler_backoff_active():
            self._last_status = "scheduler_unavailable"
            self._last_error = getattr(self._coordinator, "scheduler_last_error", None)
            return False
        try:
            response = await self._coordinator.client.delete_schedule(sn, slot_id)
            if not self._lifecycle_active(generation):
                return True
            self._mark_scheduler_available()
        except EnphaseLoginWallUnauthorized as err:
            if not self._lifecycle_active(generation):
                return False
            self._note_login_wall_unauthorized(err)
            return False
        except SchedulerUnavailable as err:
            if not self._lifecycle_active(generation):
                return False
            self._last_error = redact_text(
                err,
                site_ids=(getattr(self._coordinator, "site_id", None),),
                identifiers=(sn,),
            )
            self._last_status = "scheduler_unavailable"
            self._note_scheduler_unavailable(err)
            return False
        except Exception as err:  # noqa: BLE001
            if not self._lifecycle_active(generation):
                return False
            _LOGGER.warning(
                "Schedule delete failed for %s: %s",
                redact_identifier(sn),
                redact_text(
                    err,
                    site_ids=(getattr(self._coordinator, "site_id", None),),
                    identifiers=(sn,),
                ),
            )
            return False

        new_timestamp = None
        if isinstance(response, dict):
            meta = response.get("meta")
            if isinstance(meta, dict):
                new_timestamp = meta.get("serverTimeStamp")
            data = response.get("data")
            if isinstance(data, dict):
                inner_meta = data.get("meta")
                if isinstance(inner_meta, dict) and not new_timestamp:
                    new_timestamp = inner_meta.get("serverTimeStamp")
        if new_timestamp:
            self._meta_cache[sn] = new_timestamp
        self._slot_cache.get(sn, {}).pop(slot_id, None)
        self._schedule_post_patch_refresh(sn)
        self._notify_listeners()
        return True

    async def _ensure_storage_collection(self) -> ScheduleStorageCollection | None:
        if self._storage_collection is not None:
            return self._storage_collection
        if not self._storage_sanitize_done:
            self._storage_sanitize_done = True
            await self._sanitize_schedule_storage()
        await async_setup_component(self.hass, SCHEDULE_DOMAIN, {})
        handlers = self.hass.data.get(websocket_api.DOMAIN) or {}
        handler_entry = handlers.get(f"{SCHEDULE_DOMAIN}/create")
        if not handler_entry:
            return None
        handler = handler_entry[0]
        target = inspect.unwrap(handler)
        self._storage_collection = cast(
            ScheduleStorageCollection | None,
            getattr(getattr(target, "__self__", None), "storage_collection", None),
        )
        return self._storage_collection

    async def _sanitize_schedule_storage(self) -> bool:
        path = self.hass.config.path(".storage", SCHEDULE_DOMAIN)

        def _load() -> object:
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    return cast(object, json.load(handle))
            except FileNotFoundError:
                return None
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning(
                    "Failed to load schedule storage: %s",
                    redact_text(err),
                )
                return None

        raw = await self.hass.async_add_executor_job(_load)
        if not isinstance(raw, dict):
            return False
        data = raw.get("data")
        if not isinstance(data, dict):
            return False
        items = data.get("items")
        if not isinstance(items, list):
            return False
        changed = False

        for item in items:
            if not isinstance(item, dict):
                continue
            for day in CONF_ALL_DAYS:
                entries = item.get(day)
                if not isinstance(entries, list):
                    continue
                for entry in entries:
                    if not isinstance(entry, dict):
                        continue
                    for key in (CONF_FROM, CONF_TO):
                        value = entry.get(key)
                        if not isinstance(value, str) or "." not in value:
                            continue
                        trimmed = value.split(".", 1)[0]
                        try:
                            dt_time.fromisoformat(trimmed)
                        except ValueError:
                            continue
                        entry[key] = trimmed
                        changed = True

        if not changed:
            return False

        def _save() -> bool:
            try:
                with open(path, "w", encoding="utf-8") as handle:
                    json.dump(raw, handle, ensure_ascii=False, indent=2)
                return True
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning(
                    "Failed to write schedule storage: %s",
                    redact_text(err),
                )
                return False

        saved = await self.hass.async_add_executor_job(_save)
        if saved:
            _LOGGER.warning("Sanitized schedule storage times with microseconds")
        return bool(saved)

    def _sync_enabled(self) -> bool:
        if not self._config_entry:
            return True
        return bool(
            self._config_entry.options.get(
                OPT_SCHEDULE_SYNC_ENABLED,
                DEFAULT_SCHEDULE_SYNC_ENABLED,
            )
        )

    def _has_scheduler_bearer(self) -> bool:
        client = getattr(self._coordinator, "client", None)
        if not client:
            return False
        control_headers = None
        control_fn = getattr(client, "control_headers", None)
        if callable(control_fn):
            if inspect.iscoroutinefunction(control_fn):
                return False
            try:
                control_headers = control_fn()
            except SYNC_CAPTURE_ERRORS:
                control_headers = None
        if isinstance(control_headers, dict) and control_headers.get("Authorization"):
            return True
        has_bearer = getattr(client, "has_scheduler_bearer", None)
        if callable(has_bearer):
            try:
                return bool(has_bearer())
            except SYNC_CAPTURE_ERRORS:
                return False
        bearer = getattr(client, "scheduler_bearer", None)
        if bearer is None:
            return False
        if inspect.iscoroutinefunction(bearer):
            return False
        try:
            token = bearer()
        except SYNC_CAPTURE_ERRORS:
            return False
        if inspect.isawaitable(token):
            if hasattr(token, "close"):
                token.close()
            return False
        return bool(token)
