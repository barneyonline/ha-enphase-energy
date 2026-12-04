"""Measure startup state writes of representative Enphase sensors."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
import time
from typing import Any, TypeVar, cast

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN, EntityStateAttribute
from homeassistant.core import Event, HomeAssistant, State, callback as ha_callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_state_report_event,
)
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .serial_entity_metadata import charger_entity_unique_ids

_Callback = TypeVar("_Callback", bound=Callable[..., object])
callback = cast(Callable[[_Callback], _Callback], ha_callback)
_OBSERVATION_TIMEOUT_S = 240
_REPRESENTATIVES = {
    "site_consumption_power": "site_power",
    "battery_overall_charge": "battery_charge",
    "status": "charger_status",
    "power": "charger_power",
}


@dataclass(slots=True)
class _Readiness:
    first_state_s: float | None = None
    first_usable_s: float | None = None
    first_live_publication_s: float | None = None


class StartupReadiness:
    """Observe startup states for one entry and expose identifier-free timings."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        started: float,
        classify: Callable[[str, str, State], tuple[bool, bool]],
    ) -> None:
        self._hass = hass
        self._entry_id = entry_id
        self._started = started
        self._classify = classify
        self._families: dict[str, dict[str, _Readiness]] = {}
        self._listeners: dict[str, tuple[Callable[[], None], ...]] = {}
        self._stop_registry: Callable[[], None] | None = None
        self._stop_timer: Callable[[], None] | None = None
        self._observe_from: datetime | None = None
        self._warmup_finished = False
        self._waiting_for_core = False
        self._pending_charger_registry_ids: set[str] = set()

    @callback
    def start(self) -> None:
        """Watch existing and newly registered sensors before platform forwarding."""
        self._observe_from = dt_util.utcnow()
        registry = er.async_get(self._hass)
        self._stop_registry = self._hass.bus.async_listen(
            er.EVENT_ENTITY_REGISTRY_UPDATED, self._registry_updated
        )
        self._stop_timer = async_call_later(
            self._hass, _OBSERVATION_TIMEOUT_S, self.stop
        )
        for registered in er.async_entries_for_config_entry(registry, self._entry_id):
            self._watch(registered)

    @callback
    def _registry_updated(self, event: Event[dict[str, Any]]) -> None:
        entity_id = event.data["entity_id"]
        old_entity_id = event.data.get("old_entity_id")
        if old_entity_id is not None:
            self._unwatch(old_entity_id)
        registered = er.async_get(self._hass).async_get(entity_id)
        if registered is not None and registered.config_entry_id == self._entry_id:
            self._pending_charger_registry_ids.discard(registered.unique_id)
        if registered is None or registered.disabled_by is not None:
            self._unwatch(entity_id)
        else:
            self._watch(registered)
        self._stop_if_ready()

    @callback
    def _watch(self, registered: er.RegistryEntry) -> None:
        family = _REPRESENTATIVES.get(registered.translation_key or "")
        if (
            family is None
            or registered.config_entry_id != self._entry_id
            or registered.platform != DOMAIN
            or registered.domain != "sensor"
            or registered.disabled_by is not None
        ):
            return
        entity_id = registered.entity_id
        readiness = self._families.setdefault(family, {}).setdefault(
            registered.id, _Readiness()
        )
        if (
            entity_id in self._listeners
            or readiness.first_live_publication_s is not None
        ):
            return

        @callback
        def changed(event: Event[dict[str, Any]]) -> None:
            self._observe(family, registered, event.data["new_state"])

        self._listeners[entity_id] = (
            async_track_state_change_event(self._hass, entity_id, changed),
            async_track_state_report_event(self._hass, entity_id, changed),
        )
        self._observe(family, registered, self._hass.states.get(entity_id))

    @callback
    def _observe(
        self,
        family: str,
        registered: er.RegistryEntry,
        state: State | None,
    ) -> None:
        if (
            state is None
            or self._observe_from is None
            or state.last_reported < self._observe_from
        ):
            return
        if (
            state.state == STATE_UNAVAILABLE
            and state.attributes.get(EntityStateAttribute.RESTORED) is True
        ):
            return
        readiness = self._families[family][registered.id]
        elapsed = self._elapsed()
        if readiness.first_state_s is None:
            readiness.first_state_s = elapsed
        if state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE) or state.attributes.get(
            "method"
        ) in ("seeded", "lifetime_reset"):
            return
        usable, live = self._classify(family, registered.unique_id, state)
        if not usable:
            return
        if readiness.first_usable_s is None:
            readiness.first_usable_s = elapsed
        if readiness.first_live_publication_s is None and live:
            readiness.first_live_publication_s = elapsed
            self._unwatch(registered.entity_id)
        self._stop_if_ready()

    def _elapsed(self) -> float:
        return round(max(0.0, time.monotonic() - self._started), 3)

    @callback
    def _unwatch(self, entity_id: str) -> None:
        if subscriptions := self._listeners.pop(entity_id, None):
            for unsubscribe in subscriptions:
                unsubscribe()

    @callback
    def finish_warmup(self, *, waiting_for_core: bool = False) -> None:
        """Stop once warmup has forwarded its discovered representatives."""
        self._warmup_finished = True
        self._waiting_for_core = waiting_for_core
        self._stop_if_ready()

    @callback
    def finish_core_discovery(self, serials: Iterable[str]) -> None:
        """Wait for newly confirmed charger representatives to register."""
        if self._observe_from is None:
            return
        registry = er.async_get(self._hass)
        self._pending_charger_registry_ids = {
            unique_id
            for serial in serials
            for unique_id in charger_entity_unique_ids(serial, ("_status", "_power"))
            if registry.async_get_entity_id("sensor", DOMAIN, unique_id) is None
        }
        self._waiting_for_core = False
        self._stop_if_ready()

    @callback
    def _stop_if_ready(self) -> None:
        if (
            self._warmup_finished
            and not self._waiting_for_core
            and not self._pending_charger_registry_ids
            and self._families
            and not self._listeners
        ):
            self.stop()

    @callback
    def stop(self, _now: datetime | None = None) -> None:
        """Release all Home Assistant listeners and stop collecting timings."""
        self._observe_from = None
        if self._stop_timer is not None:
            self._stop_timer()
            self._stop_timer = None
        if self._stop_registry is not None:
            self._stop_registry()
            self._stop_registry = None
        for entity_id in tuple(self._listeners):
            self._unwatch(entity_id)

    def diagnostics(self) -> dict[str, dict[str, float | int | None]]:
        result: dict[str, dict[str, float | int | None]] = {}
        for family, entities in self._families.items():
            # Entries retained in the registry can be outside the selection or
            # topology of this setup. A state write confirms participation.
            state_times = [
                value
                for entity in entities.values()
                if (value := entity.first_state_s) is not None
            ]
            if not state_times:
                continue
            metrics: dict[str, float | int | None] = {
                "entities": len(state_times),
                "first_state_s": min(state_times),
                "last_state_s": max(state_times),
            }
            for phase, count, readings in (
                (
                    "usable",
                    "usable_entities",
                    (entity.first_usable_s for entity in entities.values()),
                ),
                (
                    "live_publication",
                    "live_entities",
                    (entity.first_live_publication_s for entity in entities.values()),
                ),
            ):
                times = [value for value in readings if value is not None]
                metrics[count] = len(times)
                metrics[f"first_{phase}_s"] = min(times, default=None)
                metrics[f"last_{phase}_s"] = max(times, default=None)
            result[family] = metrics
        return result
