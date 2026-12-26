"""Confirmed control values and independent command progress.

Successful reads are the only source of observed values. A command response can
resolve request status independently while leaving the observed value unchanged.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field
from functools import partial, wraps
from inspect import signature
import time
from typing import TYPE_CHECKING, Any, Literal, ParamSpec, TypeVar, cast

from homeassistant.core import callback as ha_callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.event import async_call_later

from .api_client.common import evse_write_dispatch_scope
from .const import DEFAULT_CHARGE_LEVEL_SETTING, DOMAIN
from .scalar_helpers import mapping_or_empty

if TYPE_CHECKING:
    from .evse_runtime import EvseRuntime

_AI_MANAGED_GRID_SWITCHES = frozenset(
    {"charge_from_grid", "cfg_schedule", "dtg_schedule", "rbd_schedule"}
)
CONFIRMATION_WINDOW_S = 600.0
FAILURE_DISPLAY_S = 600.0
_P = ParamSpec("_P")
_R = TypeVar("_R")
_V = TypeVar("_V")
_CallbackT = TypeVar("_CallbackT", bound=Callable[..., object])
callback = cast(Callable[[_CallbackT], _CallbackT], ha_callback)
_active_command: ContextVar[tuple[object, object, str, str | None] | None] = ContextVar(
    "enphase_control_command", default=None
)


@dataclass
class ControlUpdate:
    group: str
    requested: dict[str, object]
    started: float
    status: str = "pending"
    submitting: bool = True
    show_requested_value: bool = True
    enphase_reported_success: bool = False
    observed: dict[str, object] | None = None
    cancel_timeout: Callable[[], None] | None = None
    read_token: object = field(default_factory=object)


class ControlUpdates:
    """Own bounded per-control progress without changing device availability."""

    def __init__(self, coordinator: Any) -> None:
        self.coordinator = coordinator
        self.updates: dict[tuple[str, str | None], ControlUpdate] = {}
        self.values: dict[tuple[str, str | None], dict[str, object]] = {}
        self.held_by: dict[tuple[str, str | None], ControlUpdate] = {}

    @property
    def pending_controls(self) -> set[str]:
        """Identify controls still awaiting cloud confirmation."""
        return {
            control
            for (control, _), update in self.updates.items()
            if update.status == "pending"
        }

    @property
    def in_command(self) -> bool:
        """Include acknowledgement tasks inheriting the originating command."""
        active = _active_command.get()
        return active is not None and active[0] is self

    def needs_readback(self, family: str) -> bool:
        """Return whether a pending control uses this source for confirmation."""
        from .control_values import FAMILY_CONTROLS

        return not self.pending_controls.isdisjoint(FAMILY_CONTROLS.get(family, ()))

    def require_write_idle(self, group: str, serial: str | None) -> None:
        """Reject a new write while this control group has an active request."""
        for (_, other_serial), update in self.updates.items():
            if (
                other_serial == serial
                and update.group == group
                and (update.submitting or update.status == "pending")
            ):
                raise ServiceValidationError(
                    "A control change is awaiting confirmation. Refresh its status before submitting another change.",
                    translation_domain=DOMAIN,
                    translation_key="control_change_pending",
                )

    def begin(
        self,
        control: str,
        serial: str | None,
        requested: dict[str, object],
        confirmed: dict[str, object],
        *,
        group: str | None = None,
        supersede: bool = False,
    ) -> ControlUpdate:
        group_key = group or control
        if not supersede:
            self.require_write_idle(group_key, serial)
        key = (control, serial)
        previous = self.held_by.get(key) or self.updates.get(key)
        for other_key, older in self.updates.items():
            if (
                other_key != key
                and other_key[1] == serial
                and older.group == group_key
                and older.status != "confirmed"
            ):
                older.status = "cancelled"
                self._cancel_timeout(older)
        held = self.held_by.pop(key, None)
        if previous and previous.cancel_timeout:
            previous.cancel_timeout()
        if previous is None or (previous.status == "confirmed" and held is None):
            self.values[key] = deepcopy(confirmed)
        update = ControlUpdate(group_key, deepcopy(requested), time.monotonic())
        self.updates[key] = update

        self._schedule_transition(key, update, CONFIRMATION_WINDOW_S, "unconfirmed")
        self.publish()
        return update

    def _schedule_transition(
        self,
        key: tuple[str, str | None],
        update: ControlUpdate,
        delay: float,
        next_status: Literal["unconfirmed", "idle"],
    ) -> None:
        expected = update.status

        @callback
        def expire(_now: object) -> None:
            if self.updates.get(key) is update and update.status == expected:
                update.status = next_status
                update.cancel_timeout = None
                self.publish()

        update.cancel_timeout = async_call_later(self.coordinator.hass, delay, expire)

    def is_submitting(self, key: tuple[str, str | None], update: ControlUpdate) -> bool:
        return self.updates.get(key) is update and update.submitting

    def finish(
        self,
        key: tuple[str, str | None],
        update: ControlUpdate,
        *,
        failed: bool = False,
        acknowledged: bool = False,
    ) -> None:
        if self.updates.get(key) is not update:
            return
        if not update.submitting:
            if failed and update.status == "pending" and update.show_requested_value:
                # The command was accepted, but its caller stopped before readback.
                update.show_requested_value = False
                self.publish()
            return
        update.submitting = False
        update.enphase_reported_success = acknowledged
        if failed:
            update.status = "failed"
            self._cancel_timeout(update)

            # Keep confirmed values and the read token after the failure expires.
            self._schedule_transition(key, update, FAILURE_DISPLAY_S, "idle")
        elif acknowledged or (update.observed is not None and self._matches(update)):
            self._confirm(key, update)
        self.publish()

    def _confirm(self, key: tuple[str, str | None], update: ControlUpdate) -> None:
        """Run follow-up work once, regardless of when the readback arrived."""
        if update.status == "confirmed":
            return
        update.status = "confirmed"
        self._cancel_timeout(update)
        if key == ("system_profile", None):
            self.coordinator.evse_runtime.schedule_profile_charge_mode_refresh()

    def capture_acknowledgement(self, control: str, serial: str) -> Callable[[], bool]:
        """Bind an acknowledgement to this submission, pending a later read."""
        key = (control, serial)
        update = self.updates[key]

        def accept() -> bool:
            if not self.is_submitting(key, update):
                return False
            self.invalidate_observations(control, serial)
            self.finish(key, update)
            return True

        return accept

    def record_uncertain_delivery(
        self, control: str, serial: str | None = None
    ) -> None:
        """Keep the submitted change eligible for confirmation after a lost response."""
        key = (control, serial)
        if (update := self.updates.get(key)) is not None:
            self.finish(key, update)

    @staticmethod
    def _matches(update: ControlUpdate) -> bool:
        from .control_values import matches_requested

        return matches_requested(update.requested, update.observed or {})

    @staticmethod
    def _cancel_timeout(update: ControlUpdate) -> None:
        if update.cancel_timeout:
            update.cancel_timeout()
            update.cancel_timeout = None

    def read_tokens(self) -> dict[tuple[str, str | None], object]:
        return {
            key: update.read_token
            for key, update in {**self.updates, **self.held_by}.items()
        }

    def read_is_current(
        self,
        key: tuple[str, str | None],
        tokens: Mapping[tuple[str, str | None], object],
        *,
        require_submission_complete: bool = False,
    ) -> bool:
        """Reject reads predating the current request or its acknowledgement."""
        owner = self.held_by.get(key) or self.updates.get(key)
        if require_submission_complete and owner and owner.submitting:
            return False
        return (owner.read_token if owner else None) is tokens.get(key)

    def record_confirmed_values(
        self, key: tuple[str, str | None], values: dict[str, object]
    ) -> None:
        """Store observed values without settling the tracked request."""
        self.values.setdefault(key, {}).update(deepcopy(values))

    def observe(
        self,
        control: str,
        serial: str | None,
        values: dict[str, object],
        tokens: Mapping[tuple[str, str | None], object],
        *,
        request_values: dict[str, object] | None = None,
        batch_read: bool = False,
    ) -> bool:
        """Return whether publication is warranted. Batch reads defer it to the caller."""
        key = (control, serial)
        update = self.updates.get(key)
        owner = self.held_by.get(key) or update
        if not self.read_is_current(key, tokens):
            return False
        self.record_confirmed_values(key, values)
        if (
            update is None
            or update is not owner
            or update.status in {"failed", "idle", "cancelled"}
        ):
            return False
        feedback = values if request_values is None else request_values
        if batch_read and update.status == "confirmed" and update.observed == feedback:
            return False
        update.observed = {**(update.observed or {}), **deepcopy(feedback)}
        if not update.submitting and self._matches(update):
            self._confirm(key, update)
            if not batch_read:
                self.publish()
            return True
        return False

    def value(
        self, control: str, field: str, fallback: Any, serial: str | None = None
    ) -> Any:
        key = (control, serial)
        update = self.held_by.get(key) or self.updates.get(key)
        if update is None or (update.status == "confirmed" and key not in self.held_by):
            return fallback
        return self.values.get((control, serial), {}).get(field, fallback)

    def hold_related(
        self,
        control: str,
        serial: str | None,
        update: ControlUpdate,
        confirmed: dict[str, object],
    ) -> None:
        key = (control, serial)
        previous = self.held_by.get(key) or self.updates.get(key)
        if previous is None or (
            previous.status == "confirmed" and key not in self.held_by
        ):
            self.values[key] = deepcopy(confirmed)
        self.held_by[key] = update

    def set_requested(
        self, control: str, requested: dict[str, object], serial: str | None = None
    ) -> None:
        update = self.updates.get((control, serial))
        if update:
            update.requested = deepcopy(requested)
            self.invalidate_observations(control, serial)

    def invalidate_observations(self, control: str, serial: str | None = None) -> None:
        """Require reads started after the latest command acknowledgement."""
        update = self.updates.get((control, serial))
        if update:
            update.observed = None
            update.read_token = object()

    def pending(self, control: str, serial: str | None = None) -> bool:
        update = self.updates.get((control, serial))
        return update is not None and (
            update.submitting or update.status in {"pending", "unconfirmed"}
        )

    def pending_requested_option(
        self, control: str, field: str, serial: str | None = None
    ) -> str | None:
        """Return a requested option while its confirmation is pending."""
        requested = self._pending_requested_value(control, field, serial)
        return requested if isinstance(requested, str) else None

    def switch_value(
        self, control: str, serial: str | None, fallback: bool | None
    ) -> bool | None:
        """Display the requested position until the switch's own write settles."""
        requested = self._pending_requested_value(control, "enabled", serial)
        if isinstance(requested, bool):
            return requested
        # EVSE settings can confirm and publish before the coordinator replaces
        # its charger row. Use the latest observed setting across that boundary.
        key = (control, serial)
        if control in ("green_battery", "app_authentication") and key in self.updates:
            observed = self.values[key].get("enabled")
            if isinstance(observed, bool):
                return observed
        return cast(bool | None, self.value(control, "enabled", fallback, serial))

    def _pending_requested_value(
        self, control: str, field: str, serial: str | None = None
    ) -> object:
        """Expose only the active request's own field to editable entities."""
        update = self.updates.get((control, serial))
        if (
            update is None
            or update.status != "pending"
            or not update.show_requested_value
        ):
            return None
        return update.requested.get(field)

    def attributes(self, serial: str | None = None) -> dict[str, object]:
        return {
            control: {
                "status": update.status,
                "requested": deepcopy(update.requested),
                "confirmed": deepcopy(self.values.get((control, serial), {})),
            }
            for (control, device), update in self.updates.items()
            if device == serial
        }

    def status(self, serial: str | None = None) -> str:
        statuses = {
            update.status
            for (_control, device), update in self.updates.items()
            if device == serial
        }
        for state in ("pending", "unconfirmed", "failed"):
            if state in statuses:
                return state
        return "idle"

    def publish(self) -> None:
        self.coordinator.publish_runtime_state_update("control_updates")

    def cancel_group(self, group: str, serial: str | None = None) -> None:
        for (_control, device), update in self.updates.items():
            if device == serial and update.group == group:
                update.status = "cancelled"
                update.submitting = False
                self._cancel_timeout(update)
        self.publish()

    def prune(self, serials: set[str]) -> None:
        for key in list(self.updates):
            if key[1] is not None and key[1] not in serials:
                self._cancel_timeout(self.updates.pop(key))
                self.values.pop(key, None)
        for key in list(self.held_by):
            if key[1] is not None and key[1] not in serials:
                self.held_by.pop(key)
        for key in list(self.values):
            if key[1] is not None and key[1] not in serials:
                self.values.pop(key)

    def cleanup(self) -> None:
        for update in self.updates.values():
            self._cancel_timeout(update)
        self.updates.clear()
        self.values.clear()
        self.held_by.clear()


def current_control_value(
    coord: Any, control: str, field: str, fallback: _V, serial: str | None = None
) -> _V:
    runtime = getattr(coord, "control_updates", None)
    return (
        cast(_V, runtime.value(control, field, fallback, serial))
        if runtime
        else fallback
    )


def control_request_status(coord: Any, control: str) -> str:
    """Return the status of the control's own site-level request."""
    runtime: ControlUpdates | None = getattr(coord, "control_updates", None)
    update = runtime.updates.get((control, None)) if runtime else None
    return update.status if update is not None else "idle"


def evse_control_status_ready(coord: object, serial: str | None = None) -> bool:
    ready: Callable[[str], object] | None = getattr(
        coord, "evse_control_status_available_for", None
    )
    if getattr(coord, "cached_reload", False) is True:
        return (
            getattr(coord, "runtime_active", False) is True
            and serial is not None
            and callable(ready)
            and ready(serial) is True
        )
    if getattr(coord, "runtime_active", True) is False:
        return False
    if serial is not None and callable(ready):
        return ready(serial) is not False
    return (
        getattr(
            coord,
            "evse_control_status_available",
            getattr(coord, "evse_status_available", True),
        )
        is not False
    )


def require_evse_control_status(
    coord: object, serial: str | None = None, *, stopping: bool = False
) -> None:
    """Require a live charger observation before sending a control command."""
    if stopping:
        if getattr(coord, "cached_reload", False) is not True:
            return
        stop_ready: Callable[[str], object] | None = getattr(
            coord, "evse_stop_status_available_for", None
        )
        ready = (
            serial is not None and callable(stop_ready) and stop_ready(serial) is True
        )
    else:
        ready = evse_control_status_ready(coord, serial)
    if not ready:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="charger_status_unavailable",
        )


def evse_amp_capability_ready(coord: object, serial: str) -> bool:
    """Honor a negative capability on startup and require fresh evidence on reload."""
    if getattr(coord, "cached_reload", False) is not True:
        chargers = mapping_or_empty(getattr(coord, "data", None))
        return (
            mapping_or_empty(chargers.get(serial)).get("charging_amps_supported")
            is not False
        )
    ready = getattr(coord, "evse_amp_control_available", None)
    return callable(ready) and ready(serial) is True


@contextmanager
def cached_evse_dispatch_scope(
    coord: object,
    serial: str | None,
    require_capability: Callable[[], None] | None = None,
    *,
    stopping: bool = False,
    always_check: bool = False,
) -> Iterator[None]:
    """Recheck charger authority on reload or for a time-limited capability."""
    if not always_check and getattr(coord, "cached_reload", False) is not True:
        yield
        return

    def authorize() -> None:
        require_evse_control_status(coord, serial, stopping=stopping)
        if require_capability is not None:
            require_capability()

    with evse_write_dispatch_scope(
        authorize, readback_current=lambda: evse_control_status_ready(coord, serial)
    ):
        yield


def require_evse_amp_capability(coord: object, serial: str) -> None:
    """Reject a setpoint request while charger amp capability is unknown."""
    if not evse_amp_capability_ready(coord, serial):
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="charger_status_unavailable"
        )


def tracked_control(
    control: str,
    *,
    arguments: tuple[str, ...],
    serial_argument: str | None = None,
    group: str | None = None,
    supersede: bool = False,
    fixed_enabled: bool | None = None,
    require_dispatch_capability: Callable[[Any, str], None] | None = None,
) -> Callable[[Callable[_P, Awaitable[_R]]], Callable[_P, Awaitable[_R]]]:
    """Track runtime commands at the boundary shared by entities and services."""

    def decorate(func: Callable[_P, Awaitable[_R]]) -> Callable[_P, Awaitable[_R]]:
        sig = signature(func)

        @wraps(func)
        async def wrapped(*args: _P.args, **kwargs: _P.kwargs) -> _R:
            from .control_values import (
                RELATED_CONTROLS,
                confirmed_control_values,
                requested_control_values,
            )

            bound = sig.bind(*args, **kwargs)
            bound.apply_defaults()
            host = args[0]
            coord = getattr(host, "coordinator", None) or getattr(
                host, "_coordinator", None
            )
            runtime = getattr(coord, "control_updates", None)
            serial = str(bound.arguments[serial_argument]) if serial_argument else None
            stopping = control == "charging" and fixed_enabled is False
            if serial is not None:
                require_evse_control_status(coord, serial, stopping=stopping)
                if (
                    control == "charging"
                    and bound.arguments.get("requested_amps") is not None
                ):
                    cast("EvseRuntime", host).require_start_level(
                        serial, bound.arguments["requested_amps"]
                    )

            async def invoke() -> _R:
                if serial is None:
                    return await func(*args, **kwargs)

                check_capability = (
                    partial(require_dispatch_capability, host, serial)
                    if require_dispatch_capability is not None
                    else None
                )
                with cached_evse_dispatch_scope(
                    coord,
                    serial,
                    check_capability,
                    stopping=stopping,
                    always_check=control
                    in ("app_authentication", "automatic_phase_switching"),
                ):
                    return await func(*args, **kwargs)

            group_key = group or control
            active = _active_command.get()
            task = asyncio.current_task()
            if (
                runtime is None
                or not getattr(coord, "runtime_active", True)
                or active == (runtime, task, group_key, serial)
            ):
                return await invoke()
            # A pending AI profile can make grid toggles read-only before the
            # displayed profile changes. Let the setter reject the command
            # with its own validation error without publishing a switch intent.
            if (
                control in _AI_MANAGED_GRID_SWITCHES
                and "enabled" in arguments
                and getattr(coord, "battery_ai_optimisation_blocks_writes", False)
                is True
            ):
                return await invoke()
            requested = requested_control_values(
                control, {key: bound.arguments[key] for key in arguments}, coord
            )
            if fixed_enabled is not None:
                requested["enabled"] = fixed_enabled
            update = runtime.begin(
                control,
                serial,
                requested,
                confirmed_control_values(coord, control, serial),
                group=group,
                supersede=supersede,
            )
            for related in RELATED_CONTROLS.get(group_key, ()):
                runtime.hold_related(
                    related,
                    serial,
                    update,
                    confirmed_control_values(coord, related, serial),
                )
            token = _active_command.set((runtime, task, group_key, serial))
            try:
                result = await invoke()
            except BaseException:
                runtime.finish((control, serial), update, failed=True)
                raise
            else:
                rejected = result is False or (
                    isinstance(result, dict) and result.get("status") == "not_ready"
                )
                runtime.finish((control, serial), update, failed=rejected)
                return result
            finally:
                _active_command.reset(token)

        return wrapped

    return decorate


def control_readback(
    family: str,
) -> Callable[[Callable[_P, Awaitable[_R]]], Callable[_P, Awaitable[_R]]]:
    """Observe only refreshes that recorded a new endpoint success."""

    def decorate(func: Callable[_P, Awaitable[_R]]) -> Callable[_P, Awaitable[_R]]:
        sig = signature(func)

        @wraps(func)
        async def wrapped(*args: _P.args, **kwargs: _P.kwargs) -> _R:
            from .control_values import (
                EVSE_CACHES,
                confirmed_control_values,
                observe_control_family,
            )

            host = args[0]
            coord = getattr(host, "coordinator", None) or getattr(
                host, "_coordinator", None
            )
            runtime = getattr(coord, "control_updates", None)
            health = getattr(coord, "_endpoint_family_health", {}).get(family)
            stamp = getattr(health, "request_count", 0)
            tokens = runtime.read_tokens() if runtime else {}
            evse_control = (
                family.removeprefix("evse:") if family.startswith("evse:") else None
            )
            serial = (
                str(sig.bind(*args, **kwargs).arguments["sn"]) if evse_control else None
            )
            cache = getattr(
                getattr(coord, "evse_state", None),
                EVSE_CACHES.get(evse_control or "", ""),
                {},
            )
            before = cache.get(serial)
            result = await func(*args, **kwargs)
            health = getattr(coord, "_endpoint_family_health", {}).get(family)
            if (
                runtime
                and evse_control
                and cache.get(serial) is not before
                and (
                    evse_control != "default_charge_level"
                    or (
                        isinstance(result, dict)
                        and DEFAULT_CHARGE_LEVEL_SETTING in result
                    )
                )
            ):
                if evse_control == "charge_mode":
                    # Only the scheduler response can confirm a mode request.
                    if result is not None:
                        runtime.observe(evse_control, serial, {"mode": result}, tokens)
                else:
                    values = confirmed_control_values(coord, evse_control, serial)
                    # During confirmation, empty default-current feedback cannot
                    # erase the last numeric value. Ended commands accept unset reads.
                    if (
                        evse_control != "default_charge_level"
                        or values["amps"] is not None
                        or not runtime.pending(evse_control, serial)
                    ):
                        runtime.observe(evse_control, serial, values, tokens)
            if (
                runtime
                and not evse_control
                and getattr(health, "request_count", 0) > stamp
                and getattr(health, "consecutive_failures", 0) == 0
            ):
                observe_control_family(coord, family, tokens)
            return result

        return wrapped

    return decorate
