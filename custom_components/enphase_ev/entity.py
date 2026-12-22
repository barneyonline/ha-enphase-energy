from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, time as dt_time
from typing import Any, TypeVar, cast

from homeassistant.core import callback as ha_callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .summary_fallback import READINGS, outage_readings
from .control_updates import evse_control_status_ready
from .const import DOMAIN, EVSE_AUTOMATIC_CURRENT_MODES
from .scalar_helpers import coerce_snapshot_bool
from .coordinator import EnphaseCoordinator
from .device_info_helpers import (
    _compose_charger_model_display,
    _site_configuration_url,
    _is_redundant_model_id,
    _normalize_evse_display_name,
    _normalize_evse_model_name,
)
from .log_redaction import redact_identifier, redact_text
from .runtime_helpers import coerce_optional_text as _clean_text

_LOGGER = logging.getLogger(__name__)

_CallbackT = TypeVar("_CallbackT", bound=Callable[..., object])
callback = cast(Callable[[_CallbackT], _CallbackT], ha_callback)


def evse_resolved_charge_mode(coord: EnphaseCoordinator, serial: str) -> str | None:
    """Return the best available resolved charge mode for an EVSE."""

    resolve_pref = getattr(coord, "_resolve_charge_mode_pref", None)
    if callable(resolve_pref):
        try:
            mode = resolve_pref(serial)
        except Exception:  # noqa: BLE001
            mode = None
        if isinstance(mode, str):
            normalized = mode.strip().upper()
            if normalized:
                return normalized

    try:
        data = (coord.data or {}).get(serial, {})
    except Exception:  # noqa: BLE001
        data = {}
    for key in ("charge_mode_pref", "charge_mode"):
        value = data.get(key)
        if not isinstance(value, str):
            continue
        normalized = value.strip().upper()
        if normalized:
            return normalized
    return None


def _evse_amp_managing_mode(coord: EnphaseCoordinator, serial: str) -> str | None:
    """Return the charging mode that manages current automatically, if any."""
    mode = evse_resolved_charge_mode(coord, serial)
    return mode if mode in EVSE_AUTOMATIC_CURRENT_MODES else None


def evse_amp_control_applicable(coord: EnphaseCoordinator, serial: str) -> bool:
    """Return whether direct amp control applies for the charger's current mode."""

    return _evse_amp_managing_mode(coord, serial) is None


def evse_amp_control_attributes(
    coord: EnphaseCoordinator, serial: str
) -> dict[str, object]:
    """Describe current control consistently on Current Amps and Charge Mode."""
    mode = _evse_amp_managing_mode(coord, serial)
    return {
        "amp_control_applicable": mode is None,
        "amp_control_managed_by_mode": mode,
    }


def battery_schedule_extra_state_attributes(
    coord: object,
    *,
    start_time: dt_time | None = None,
    end_time: dt_time | None = None,
    schedule_status: str | None = None,
    schedule_pending: bool | None = None,
    schedule_enabled: bool | None = None,
    schedule_limit: int | None = None,
) -> dict[str, object]:
    """Return shared battery schedule attributes for UI-facing entities."""

    attrs: dict[str, object] = {
        "write_pending": bool(getattr(coord, "battery_settings_write_pending", False)),
        "write_age_seconds": getattr(coord, "battery_settings_write_age_seconds", None),
    }
    if start_time is not None:
        attrs["start_time"] = start_time.isoformat(timespec="minutes")
    if end_time is not None:
        attrs["end_time"] = end_time.isoformat(timespec="minutes")
    if schedule_status is not None:
        attrs["schedule_status"] = schedule_status
    if schedule_pending is not None:
        attrs["schedule_pending"] = schedule_pending
    if schedule_enabled is not None:
        attrs["schedule_enabled"] = schedule_enabled
    if schedule_limit is not None:
        attrs["schedule_limit"] = schedule_limit
    return attrs


class EnphaseBaseEntity(
    CoordinatorEntity[EnphaseCoordinator],  # type: ignore[misc]
):
    _attr_has_entity_name = True
    _requires_fresh_charger_status = False

    def __init__(self, coordinator: EnphaseCoordinator, serial: str) -> None:
        super().__init__(coordinator, context=serial)
        self._coord = coordinator
        self._sn = serial
        self._data: dict[str, Any] = {}
        self._has_data = False
        self._unavailable_logged = False
        self._ever_had_data = False
        source = coordinator.data or {}
        if isinstance(source, dict):
            self._has_data = serial in source
            if self._has_data:
                self._data = source.get(serial) or {}
                self._ever_had_data = True

    _summary_read_field: str | None = None
    _outage_field: str | None = None

    @property
    def _using_outage_summary(self) -> bool:
        return READINGS in self.data and not self._coord.evse_status_available

    @property
    def _summary_reading(self) -> dict[str, Any]:
        if self._using_outage_summary:
            return outage_readings(self.data)
        return self.data

    def _charger_read_attribute_available(
        self, summary_field: str | None = None
    ) -> bool:
        ready = getattr(self._coord, "evse_read_attribute_available", None)
        return not callable(ready) or ready(self._sn, summary_field) is True

    def _charger_read_status_available(self) -> bool:
        field = self._summary_read_field or self._outage_field
        if field and self._using_outage_summary:
            return (
                self.coordinator.last_update_success
                and self._summary_reading.get(field) is not None
            )
        if self._summary_read_field is not None:
            ready = getattr(self._coord, "evse_summary_read_available", None)
            if callable(ready):
                return bool(ready(self._sn, self._summary_read_field))
        ready = getattr(self._coord, "evse_core_read_status_available_for", None)
        if callable(ready):
            return bool(ready(self._sn))
        return super().available and bool(
            getattr(
                self._coord,
                "evse_read_status_available",
                getattr(self._coord, "evse_status_available", True),
            )
        )

    @property
    def available(self) -> bool:
        if not self._has_data:
            return False
        if self._requires_fresh_charger_status:
            return super().available and evse_control_status_ready(
                self._coord, self._sn
            )
        return self._charger_read_status_available()

    @property
    def data(self) -> dict[str, Any]:
        if hasattr(self, "_data"):
            return self._data
        source = getattr(self, "_coord", None)
        if source is not None:
            try:
                coord_data = source.data or {}
            except AttributeError:
                coord_data = {}
            if isinstance(coord_data, dict):
                return coord_data.get(getattr(self, "_sn", ""), {}) or {}
        return {}

    @callback
    def _handle_coordinator_update(self) -> None:
        source = self._coord.data or {}
        prev_has_data = self._has_data
        self._has_data = self._sn in source
        self._data = source.get(self._sn) or {}
        if self._has_data:
            self._ever_had_data = True
            if self._unavailable_logged:
                _LOGGER.info(
                    "Enphase charger %s data available again",
                    redact_identifier(self._sn),
                )
                self._unavailable_logged = False
        else:
            if self._ever_had_data and not self._unavailable_logged and prev_has_data:
                last_error = getattr(self._coord, "_last_error", None)
                if last_error:
                    _LOGGER.info(
                        "Enphase charger %s data unavailable (%s)",
                        redact_identifier(self._sn),
                        redact_text(
                            last_error,
                            site_ids=(self._coord.site_id,),
                            identifiers=(self._sn,),
                        ),
                    )
                else:
                    _LOGGER.info(
                        "Enphase charger %s data unavailable",
                        redact_identifier(self._sn),
                    )
                self._unavailable_logged = True
        super()._handle_coordinator_update()

    @property
    def device_info(self) -> DeviceInfo:
        d = self.data
        display_name = _normalize_evse_display_name(
            d.get("display_name")
            if d.get("display_name") is not None
            else d.get("name")
        )
        model_name_raw = d.get("model_name")
        model_name = _normalize_evse_model_name(model_name_raw)

        if display_name:
            dev_name = display_name
        elif model_name:
            dev_name = model_name
        else:
            dev_name = "Enphase Energy Charger"

        model_display = _compose_charger_model_display(display_name, model_name_raw)
        info = DeviceInfo(
            identifiers={(DOMAIN, self._sn)},
            manufacturer="Enphase",
            name=dev_name,
            serial_number=str(self._sn),
            configuration_url=_site_configuration_url(self._coord.site_id),
        )
        if model_display:
            info.model = model_display
        model_id_value = _clean_text(d.get("model_id") or model_name_raw)
        if model_id_value and not _is_redundant_model_id(model_display, model_id_value):
            info.model_id = model_id_value
        if hw_version := d.get("hw_version"):
            info.hw_version = str(hw_version)
        if sw_version := d.get("sw_version"):
            info.sw_version = str(sw_version)
        return info


class ChargerAuthEntity(EnphaseBaseEntity):
    """Refresh authentication entities at their display or control deadline."""

    def __init__(self, coordinator: EnphaseCoordinator, serial: str) -> None:
        super().__init__(coordinator, serial)
        self._cancel_auth_expiry: Callable[[], None] | None = None

    def _cancel_expiry(self) -> None:
        if self._cancel_auth_expiry is not None:
            self._cancel_auth_expiry()
            self._cancel_auth_expiry = None

    def _schedule_auth_expiry(self) -> None:
        self._cancel_expiry()
        runtime = self._coord.evse_runtime
        if self._requires_fresh_charger_status:
            delay = runtime.auth_control_expiry_delay(self._sn)
        else:
            fallback = runtime.auth_display_fallback(self._sn)
            delay = fallback.remaining if fallback else None
        if delay is not None:
            self._cancel_auth_expiry = async_call_later(
                self.hass, delay, self._expire_auth
            )

    @callback
    def _expire_auth(self, _now: datetime) -> None:
        self._cancel_auth_expiry = None
        # Publish expiry even if the next settings response has identical values.
        self._coord.publish_runtime_state_update("charger_auth_expiry")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._cancel_expiry)
        self._schedule_auth_expiry()

    @callback
    def _handle_coordinator_update(self) -> None:
        self._schedule_auth_expiry()
        super()._handle_coordinator_update()


def evse_safe_limit_active(value: object) -> bool:
    """Interpret the EVSE integer safe-limit flag."""
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    try:
        return int(str(value).strip()) != 0
    except Exception:  # noqa: BLE001
        return False


def evse_charging_active(value: object) -> bool:
    """Interpret the EVSE charging flag using its narrower boolean vocabulary."""
    if isinstance(value, str) and value.strip().lower() in {"enabled", "disabled"}:
        return False
    return coerce_snapshot_bool(value) is True


def battery_write_access_confirmed(coord: object) -> bool:
    """Return established write permission, preserving unknown startup roles."""
    owner = getattr(coord, "battery_user_is_owner", None)
    installer = getattr(coord, "battery_user_is_installer", None)
    if owner is True or installer is True:
        return True
    return bool(getattr(coord, "battery_write_access_confirmed", False))


def battery_write_access_explicitly_denied(coord: object) -> bool:
    """Keep unknown permissions distinct from explicit denial."""
    if getattr(coord, "battery_write_access_confirmed", None) is True:
        return False
    return (
        getattr(coord, "battery_user_is_owner", None) is False
        and getattr(coord, "battery_user_is_installer", None) is False
    )


def battery_schedule_supported(client: object) -> bool:
    """Return whether the client exposes the complete schedule CRUD contract."""
    return all(
        callable(getattr(client, method, None))
        for method in (
            "battery_schedules",
            "create_battery_schedule",
            "update_battery_schedule",
            "delete_battery_schedule",
        )
    )
