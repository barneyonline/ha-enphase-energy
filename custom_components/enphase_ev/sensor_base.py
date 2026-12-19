"""Shared base classes for Enphase sensor feature modules."""

from __future__ import annotations

from typing import Any, cast
from datetime import datetime, timedelta
from collections.abc import Callable

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import State
from homeassistant.core_config import DATA_CUSTOMIZE
from homeassistant.helpers import restore_state
from homeassistant.helpers.restore_state import RestoreEntity, StoredState
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.helpers.event import async_track_point_in_utc_time
from .entity import callback
from homeassistant.util import dt as dt_util

from .const import CLOUD_TELEMETRY_STALE_AFTER_S, DOMAIN
from .coordinator import EnphaseCoordinator
from .device_info_helpers import _cloud_device_info
from .api_models import LiveStatusFrame
from .live_status import LIVE_STATUS_FIELDS, LiveStatusRuntime, PollingComparison
from .runtime_data import EnphaseRuntimeData
from .runtime_helpers import (
    inventory_type_available,
    inventory_type_device_info,
)


class EnphaseSiteSensorEntity(CoordinatorEntity, SensorEntity):  # type: ignore[misc]
    """Base entity for sensors associated with site-level equipment."""

    _attr_has_entity_name = True
    _unrecorded_attributes = frozenset(
        {
            "last_success_utc",
            "last_failure_utc",
            "backoff_ends_utc",
            "last_failure_response",
        }
    )

    def __init__(
        self,
        coord: EnphaseCoordinator,
        key: str,
        _name: str,
        type_key: str | None = "envoy",
    ) -> None:
        super().__init__(coord)
        self._coord = coord
        self._key = key
        self._type_key = type_key
        self._cancel_freshness_expiry: Callable[[], None] | None = None
        self._scheduled_freshness_deadline: datetime | None = None
        self._scheduled_freshness_key: object = None
        self._source_first_observed: datetime | None = None
        self._attr_unique_id = f"{DOMAIN}_site_{coord.site_id}_{key}"

    @property
    def available(self) -> bool:
        """Return whether the site sensor is available."""

        if self._type_key is not None and not inventory_type_available(
            self._coord, self._type_key
        ):
            return False
        deadline = self._freshness_deadline()
        if deadline is not None and dt_util.utcnow() >= deadline:
            return False
        if getattr(self._coord, "last_success_utc", None) is not None:
            return True
        return super().available  # type: ignore[no-any-return]

    def _freshness_deadline(self) -> datetime | None:
        """Bound live readings while preserving cumulative and diagnostic state."""

        if self.device_class not in {
            SensorDeviceClass.POWER,
            SensorDeviceClass.BATTERY,
            SensorDeviceClass.ENERGY_STORAGE,
        }:
            return None
        source_success: datetime | None = None
        family_source = self._type_key in {"heatpump", "encharge"}
        if self._type_key == "heatpump":
            source_success = getattr(
                self._coord, "heatpump_power_last_success_utc", None
            )
        elif self._type_key == "encharge":
            getter = getattr(self._coord, "endpoint_family_last_success_utc", None)
            if callable(getter):
                source_success = getter("battery_status")
        if family_source and not isinstance(source_success, datetime):
            if self._source_first_observed is None:
                self._source_first_observed = dt_util.utcnow()
            source_success = self._source_first_observed
        if not isinstance(source_success, datetime):
            source_success = (
                getattr(self._coord, "last_success_utc", None)
                if not self._coord.last_update_success
                else None
            )
        return (
            source_success + timedelta(seconds=CLOUD_TELEMETRY_STALE_AFTER_S)
            if source_success is not None
            else None
        )

    def _freshness_schedule(self) -> tuple[datetime | None, object]:
        """Return the deadline and its identity across coordinator updates."""
        deadline = self._freshness_deadline()
        return deadline, deadline

    def _clear_freshness_expiry(self, *, fired: bool = False) -> None:
        if not fired and self._cancel_freshness_expiry is not None:
            self._cancel_freshness_expiry()
        self._cancel_freshness_expiry = None
        self._scheduled_freshness_deadline = None
        self._scheduled_freshness_key = None

    @callback
    def _schedule_freshness_expiry(self) -> None:
        deadline, key = self._freshness_schedule()
        if self._cancel_freshness_expiry is not None and (
            deadline == self._scheduled_freshness_deadline
            or key == self._scheduled_freshness_key
        ):
            self._scheduled_freshness_key = key
            return
        self._clear_freshness_expiry()
        if self.hass is None or deadline is None or deadline <= dt_util.utcnow():
            return

        @callback
        def expire(_now: datetime) -> None:
            self._clear_freshness_expiry(fired=True)
            self._handle_freshness_expiry()

        self._scheduled_freshness_deadline = deadline
        self._scheduled_freshness_key = key
        self._cancel_freshness_expiry = async_track_point_in_utc_time(
            self.hass, expire, deadline
        )

    @callback
    def _handle_freshness_expiry(self) -> None:
        # Successful unchanged polls may advance source freshness without
        # notifying listeners; follow their new deadline before publishing.
        self._schedule_freshness_expiry()
        self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._schedule_freshness_expiry()

    async def async_will_remove_from_hass(self) -> None:
        self._clear_freshness_expiry()
        await super().async_will_remove_from_hass()

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Keep the object-owned freshness timer and coordinator subscription.

        The timer reads self.entity_id when it fires. Re-adding or resubscribing
        here would duplicate work and reset restored source freshness.
        """
        super().async_entity_id_changed(old_entity_id)

    @callback
    def _handle_coordinator_update(self) -> None:
        self._schedule_freshness_expiry()
        super()._handle_coordinator_update()

    def _cloud_diag_attrs(
        self, *, include_last_success: bool = True
    ) -> dict[str, object]:
        """Return sanitized cloud diagnostic attributes."""

        attrs: dict[str, object] = {}
        if include_last_success and self._coord.last_success_utc:
            attrs["last_success_utc"] = self._coord.last_success_utc.isoformat()
        if self._coord.last_failure_utc:
            attrs["last_failure_utc"] = self._coord.last_failure_utc.isoformat()
        if self._coord.last_failure_status is not None:
            attrs["last_failure_status"] = self._coord.last_failure_status
        if self._coord.last_failure_description:
            attrs["code_description"] = self._coord.last_failure_description
        if self._coord.last_failure_response:
            attrs["last_failure_response"] = self._coord.last_failure_response
        if self._coord.last_failure_source:
            attrs["last_failure_source"] = self._coord.last_failure_source
        if last_failure_endpoint := getattr(self._coord, "last_failure_endpoint", None):
            attrs["last_failure_endpoint"] = last_failure_endpoint
        if payload_failure_kind := getattr(self._coord, "payload_failure_kind", None):
            attrs["payload_failure_kind"] = payload_failure_kind
        if bool(getattr(self._coord, "payload_using_stale", False)):
            attrs["payload_using_stale"] = True
        if self._coord.backoff_ends_utc:
            attrs["backoff_ends_utc"] = self._coord.backoff_ends_utc.isoformat()
        health = getattr(self._coord, "_evse_status_health", None)
        if health is not None:
            status = health.diagnostics()
            attrs["charger_status_available"] = status["available"]
            attrs["charger_status_http_status"] = status["http_status"]
            attrs["charger_status_next_retry_utc"] = status["next_retry_utc"]
            attrs["charger_status_last_success_utc"] = status["last_success_utc"]
        return attrs

    def _backoff_remaining_seconds(self) -> int | None:
        """Return seconds remaining in the coordinator backoff window."""

        ends = self._coord.backoff_ends_utc
        if ends is None:
            return None
        try:
            remaining = (ends - dt_util.utcnow()).total_seconds()
        except Exception:
            return None
        if remaining <= 0:
            return 0
        rounded = int(round(remaining))
        return rounded if rounded > 0 else 1

    @property
    def extra_state_attributes(self) -> Any:
        """Return cloud diagnostic state attributes."""

        return self._cloud_diag_attrs()

    @property
    def device_info(self) -> Any:
        """Return device information for the site equipment family."""

        if self._type_key is None:
            return _cloud_device_info(self._coord.site_id)
        if info := inventory_type_device_info(self._coord, self._type_key):
            return info

        from homeassistant.helpers.entity import DeviceInfo

        return DeviceInfo(
            identifiers={(DOMAIN, f"type:{self._coord.site_id}:{self._type_key}")},
            manufacturer="Enphase",
        )


# Compatibility alias for existing feature modules and third-party imports.
_SiteBaseEntity = EnphaseSiteSensorEntity


class EnphaseLiveStatusSensor(EnphaseSiteSensorEntity):
    """Overlay a trial frame on an existing site sensor's polled reading."""

    _unrecorded_attributes = EnphaseSiteSensorEntity._unrecorded_attributes | {
        "live_status_received_at_utc"
    }
    _live_status: LiveStatusRuntime | None = None
    _trial_polled_state: State | None = None
    _calculating_polled_state = False

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        entry = getattr(self._coord, "config_entry", None)
        runtime = getattr(entry, "runtime_data", None)
        if isinstance(runtime, EnphaseRuntimeData) and self._key in LIVE_STATUS_FIELDS:
            self._live_status = runtime.live_status
            self.async_on_remove(
                runtime.live_status.subscribe(
                    self._key,
                    self._handle_trial_update,
                    self._polling_comparison,
                    entity_id=lambda: self.entity_id,
                )
            )

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        super().async_entity_id_changed(old_entity_id)
        if self._live_status is not None:
            self._live_status.notify_session()

    @callback
    def _handle_trial_update(self) -> None:
        if self._live_frame is None:
            self._trial_polled_state = None
        elif self._trial_polled_state is None:
            self._trial_polled_state = self.hass.states.get(self.entity_id)
        self.async_write_ha_state()

    @callback
    def _handle_coordinator_update(self) -> None:
        self._update_trial_polled_state()
        super()._handle_coordinator_update()

    @callback
    def async_registry_entry_updated(self) -> None:
        super().async_registry_entry_updated()
        self._update_trial_polled_state()

    @callback
    def _handle_freshness_expiry(self) -> None:
        self._update_trial_polled_state()
        super()._handle_freshness_expiry()

    @callback
    def _update_trial_polled_state(self) -> None:
        if self._live_frame is not None:
            self._trial_polled_state = self._read_polled_state()

    def _cached_polled_state(self) -> State | None:
        if self._live_frame is not None:
            return self._trial_polled_state
        return self.hass.states.get(self.entity_id)

    def _polling_comparison(self) -> PollingComparison | None:
        state = self._cached_polled_state()
        return PollingComparison(state) if state is not None else None

    @property
    def _live_frame(self) -> LiveStatusFrame | None:
        if self._calculating_polled_state or self._live_status is None:
            return None
        return self._live_status.frame_for(self._key)

    @property
    def available(self) -> bool:
        return self._live_frame is not None or self._polled_available()

    @property
    def native_value(self) -> float | int | None:
        if (frame := self._live_frame) is not None:
            return cast(float | int, getattr(frame, LIVE_STATUS_FIELDS[self._key]))
        return self._polled_native_value()

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        if (frame := self._live_frame) is not None:
            assert self._live_status is not None
            return {
                "source": self._live_status.source,
                "live_status_received_at_utc": frame.received_at.isoformat(),
            }
        return self._polled_attributes()

    def _polled_available(self) -> bool:
        return super().available

    def _polled_native_value(self) -> float | int | None:
        raise NotImplementedError  # pragma: no cover

    def _polled_attributes(self) -> dict[str, object]:
        return {}

    def _read_polled_state(self) -> State:
        """Represent a normal poll publication while the live overlay is on."""
        # Use the same conversion, availability and attribute rules as an HA
        # publication, without writing the polling state to the state machine.
        self._calculating_polled_state = True
        try:
            polled = self._async_calculate_state()
        finally:
            self._calculating_polled_state = False
        attributes = polled.attributes
        customizations = self.hass.data.get(DATA_CUSTOMIZE)
        if customizations is not None and (
            custom := customizations.get(self.entity_id)
        ):
            attributes |= custom
        previous = self._trial_polled_state
        last_updated = None
        if (
            previous is not None
            and previous.state == polled.state
            and previous.attributes == attributes
        ):
            last_updated = previous.last_updated
        return State(
            self.entity_id, polled.state, attributes, last_updated=last_updated
        )


class EnphaseRestorableLiveStatusSensor(EnphaseLiveStatusSensor, RestoreEntity):  # type: ignore[misc]
    """Keep Home Assistant's restore data on polling during a display trial."""

    _paused_restore: StoredState | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._prepare_restore_removal)

    @callback
    def _handle_trial_update(self) -> None:
        if self._live_frame is None:
            if self._paused_restore is not None:
                restore_state.async_get(self.hass).async_restore_entity_added(self)
                self._paused_restore = None
        elif self._paused_restore is None:
            state = self.hass.states.get(self.entity_id) or State(
                self.entity_id, STATE_UNAVAILABLE
            )
            self._pause_restore(state)
        super()._handle_trial_update()

    @callback
    def _update_trial_polled_state(self) -> None:
        """Update the stored polling reading without registering a live state."""
        super()._update_trial_polled_state()
        if self._paused_restore is not None:
            assert self._trial_polled_state is not None
            restore_state.async_get(self.hass).async_restore_entity_added(self)
            self._pause_restore(self._trial_polled_state)

    @callback
    def _pause_restore(self, state: State) -> None:
        # Core dumps the published state for registered RestoreEntity instances.
        # Save the polling state under its stable registry ID before detaching.
        self._paused_restore = StoredState(
            state,
            self.extra_restore_state_data,
            dt_util.utcnow(),
            self.registry_entry.id if self.registry_entry is not None else None,
        )
        self._store_polled_restore(self._paused_restore)

    @callback
    def _store_polled_restore(self, saved: StoredState) -> None:
        restore_state.async_get(self.hass).async_restore_entity_removed(
            self.entity_id, saved.state, saved.extra_data, saved.entity_registry_id
        )

    @callback
    def _prepare_restore_removal(self) -> None:
        if self._paused_restore is not None:
            # Let Core perform its normal unregister and state transition.
            restore_state.async_get(self.hass).async_restore_entity_added(self)

    async def async_will_remove_from_hass(self) -> None:
        if (saved := self._paused_restore) is not None:
            # Core's in-memory unregister reads the displayed state. Restore
            # the saved polling entry before this hook yields to any store dump.
            restore_state.async_get(self.hass).async_restore_entity_added(self)
            self._store_polled_restore(saved)
            self._paused_restore = None
        await super().async_will_remove_from_hass()
