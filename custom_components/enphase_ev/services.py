from __future__ import annotations

import logging
import re
from datetime import date, time
from typing import TYPE_CHECKING, Any, NoReturn, cast

import aiohttp
import voluptuous as vol

from homeassistant.const import CONF_EXCLUDE
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.service import async_register_admin_service

from .api import (
    OCPP_TRIGGER_MESSAGES,
    OCPP_TRIGGER_MESSAGES_REQUIRING_CONFIRMATION,
    validate_ocpp_trigger_message,
)
from .battery_schedule_editor import (
    BatteryScheduleRecord,
    battery_schedule_inventory,
    battery_schedule_overlap_message,
    battery_schedule_overlap_placeholders,
    battery_schedule_overlap_record,
)
from .const import (
    CONF_SITE_ID,
    DOMAIN,
    ISSUE_AUTH_BLOCKED,
    ISSUE_REAUTH_REQUIRED,
    ISSUE_TOO_MANY_ACTIVE_SESSIONS,
)
from .log_redaction import redact_site_id
from .repair_issues import legacy_issue_site_id
from .parsing_helpers import coerce_optional_bool
from .export_limit_runtime import ExportLimitRuntime, validate_watts, validate_slew_rate
from .grid_profile_runtime import SUPPORT_SESSION_EXPIRED, GridProfileRuntime
from .service_routing import ServiceRouter
from .service_validation import raise_translated_service_validation

if TYPE_CHECKING:  # pragma: no cover
    from .coordinator import EnphaseCoordinator


_LOGGER = logging.getLogger(__name__)


def async_setup_services(
    hass: HomeAssistant,
    *,
    supports_response: type[SupportsResponse] = SupportsResponse,
) -> None:
    """Register integration services once."""

    if hass.services.has_service(DOMAIN, "start_charging"):
        return

    router = ServiceRouter(hass)
    _coordinator_from_tariff_entity = router._coordinator_from_tariff_entity
    _get_coordinator_for_entry_id = router._get_coordinator_for_entry_id
    _resolve_charger_targets = router._resolve_charger_targets
    _resolve_single_site_coordinator = router._resolve_single_site_coordinator
    _resolve_site_ids_from_call = router._resolve_site_ids_from_call

    SCHEDULE_TYPE_SCHEMA = vol.In(("cfg", "dtg", "rbd"))
    DAYS_SCHEMA = vol.All(
        cv.ensure_list, [vol.All(vol.Coerce(int), vol.Range(min=1, max=7))]
    )
    SCHEDULE_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")

    def _raise_service_validation(
        key: str,
        *,
        placeholders: dict[str, object] | None = None,
        message: str | None = None,
    ) -> NoReturn:
        raise_translated_service_validation(
            translation_domain=DOMAIN,
            translation_key=key,
            translation_placeholders=placeholders,
            message=message,
        )
        raise AssertionError("unreachable")  # pragma: no cover

    DEVICE_ID_LIST = vol.All(cv.ensure_list, [cv.string])
    ENTRY_SCHEMA: dict[object, object] = {vol.Optional("config_entry_id"): cv.string}

    def _target_schema(fields: dict[object, object]) -> vol.Any:
        """Accept Home Assistant targets while preserving explicit service fields."""
        return vol.Any(
            cv.make_entity_service_schema(fields),
            vol.Schema({vol.Remove("metadata"): dict, **fields}),
        )

    def _validate_trigger_message(value: object) -> str:
        try:
            return str(validate_ocpp_trigger_message(value))
        except ValueError as err:
            raise vol.Invalid(str(err)) from err

    def _service_trigger_message(value: object) -> str:
        try:
            return str(validate_ocpp_trigger_message(value))
        except ValueError as err:
            _raise_service_validation(
                "trigger_message_invalid",
                placeholders={"messages": ", ".join(sorted(OCPP_TRIGGER_MESSAGES))},
                message=str(err),
            )
        raise AssertionError("unreachable")  # pragma: no cover

    def _confirm_trigger_message(message: str, confirmed: object) -> None:
        if message not in OCPP_TRIGGER_MESSAGES_REQUIRING_CONFIRMATION:
            return
        if confirmed is True:
            return
        _raise_service_validation(
            "trigger_message_confirmation_required",
            placeholders={"message": message},
            message=f"{message} requires confirm_advanced.",
        )

    START_SCHEMA = _target_schema(
        {
            vol.Optional("device_id"): DEVICE_ID_LIST,
            vol.Optional("charging_level", default=32): vol.All(
                int, vol.Range(min=6, max=40)
            ),
            vol.Optional("connector_id", default=1): vol.All(
                int, vol.Range(min=1, max=2)
            ),
        }
    )
    STOP_SCHEMA = _target_schema({vol.Optional("device_id"): DEVICE_ID_LIST})
    TRIGGER_SCHEMA = _target_schema(
        {
            vol.Optional("device_id"): DEVICE_ID_LIST,
            vol.Required("requested_message"): vol.All(
                cv.string, _validate_trigger_message
            ),
            vol.Optional("confirm_advanced", default=False): cv.boolean,
        }
    )
    REQUEST_GRID_OTP_SCHEMA = vol.Schema({vol.Required("config_entry_id"): cv.string})
    LIVE_STATUS_TRIAL_SCHEMA = vol.Schema(
        {
            vol.Required("config_entry_id"): cv.string,
            vol.Optional("mode", default="capture"): vol.In(
                ("capture", "display", "stop", "status")
            ),
            vol.Optional("confirm_display", default=False): cv.boolean,
        }
    )
    SET_GRID_MODE_SCHEMA = vol.Schema(
        {
            vol.Required("config_entry_id"): cv.string,
            vol.Required("mode"): vol.In(("on_grid", "off_grid")),
            vol.Required("otp"): cv.string,
        }
    )
    CLEAR_SCHEMA = _target_schema(
        {vol.Optional("device_id"): DEVICE_ID_LIST, vol.Optional("site_id"): cv.string}
    )
    STREAM_SCHEMA = _target_schema(
        {
            vol.Optional("site_id"): cv.string,
            vol.Optional("config_entry_id"): cv.string,
        }
    )
    SYNC_SCHEMA = _target_schema({vol.Optional("device_id"): DEVICE_ID_LIST})
    FORCE_REFRESH_SCHEMA = _target_schema(
        {
            vol.Optional("device_id"): DEVICE_ID_LIST,
            vol.Optional("site_id"): cv.string,
            vol.Optional("config_entry_id"): cv.string,
        }
    )
    BROWSE_GRID_PROFILES_SCHEMA = _target_schema(
        {
            **ENTRY_SCHEMA,
            vol.Optional("device_id"): DEVICE_ID_LIST,
            vol.Optional("site_id"): cv.string,
            vol.Optional("region_code"): cv.string,
            vol.Optional("query"): cv.string,
            vol.Optional("commonly_used", default=True): cv.boolean,
        }
    )
    REFRESH_GRID_PROFILES_SCHEMA = _target_schema(
        {
            **ENTRY_SCHEMA,
            vol.Optional("device_id"): DEVICE_ID_LIST,
            vol.Optional("site_id"): cv.string,
            vol.Optional("region_code"): cv.string,
            vol.Optional("commonly_used", default=True): cv.boolean,
        }
    )
    SET_GRID_PROFILE_SCHEMA = _target_schema(
        {
            **ENTRY_SCHEMA,
            vol.Optional("device_id"): DEVICE_ID_LIST,
            vol.Optional("site_id"): cv.string,
            vol.Optional("region_code"): cv.string,
            vol.Optional("gateway_serial"): cv.string,
            vol.Required("profile_id"): cv.string,
            vol.Required("confirm"): cv.boolean,
        }
    )
    ADD_SCHEDULE_SCHEMA = _target_schema(
        {
            **ENTRY_SCHEMA,
            vol.Optional("device_id"): DEVICE_ID_LIST,
            vol.Optional("site_id"): cv.string,
            vol.Required("schedule_type"): SCHEDULE_TYPE_SCHEMA,
            vol.Required("start_time"): cv.time,
            vol.Required("end_time"): cv.time,
            vol.Required("limit"): vol.All(vol.Coerce(int), vol.Range(min=5, max=100)),
            vol.Required("days"): DAYS_SCHEMA,
        }
    )
    UPDATE_SCHEDULE_SCHEMA = _target_schema(
        {
            **ENTRY_SCHEMA,
            vol.Optional("device_id"): DEVICE_ID_LIST,
            vol.Optional("site_id"): cv.string,
            vol.Required("schedule_id"): cv.string,
            vol.Required("schedule_type"): SCHEDULE_TYPE_SCHEMA,
            vol.Required("start_time"): cv.time,
            vol.Required("end_time"): cv.time,
            vol.Required("limit"): vol.All(vol.Coerce(int), vol.Range(min=5, max=100)),
            vol.Required("days"): DAYS_SCHEMA,
            vol.Required("confirm"): cv.boolean,
        }
    )
    DELETE_SCHEDULE_SCHEMA = _target_schema(
        {
            **ENTRY_SCHEMA,
            vol.Optional("device_id"): DEVICE_ID_LIST,
            vol.Optional("site_id"): cv.string,
            vol.Optional("schedule_id"): cv.string,
            vol.Optional("schedule_ids"): cv.ensure_list,
            vol.Optional("schedule_type"): SCHEDULE_TYPE_SCHEMA,
            vol.Required("confirm"): cv.boolean,
        }
    )
    VALIDATE_SCHEDULE_SCHEMA = _target_schema(
        {
            **ENTRY_SCHEMA,
            vol.Optional("device_id"): DEVICE_ID_LIST,
            vol.Optional("site_id"): cv.string,
            vol.Required("schedule_type"): SCHEDULE_TYPE_SCHEMA,
        }
    )

    def _normalize_schedule_ids(raw: object) -> list[str]:
        schedule_ids: list[str] = []
        if raw is None:
            return schedule_ids
        if isinstance(raw, (list, tuple, set)):
            candidates = [str(value) for value in raw]
        else:
            candidates = re.split(r"[,\s]+", str(raw))
        for candidate in candidates:
            if candidate:
                schedule_ids.append(candidate)
        return [
            schedule_id.strip().strip("'\"")
            for schedule_id in schedule_ids
            if schedule_id.strip().strip("'\"")
        ]

    def _validate_schedule_fields(
        *,
        schedule_type: str,
        start_time: time,
        end_time: time,
        days: list[int],
        limit: int,
    ) -> tuple[str, str]:
        if not days:
            _raise_service_validation(
                "battery_schedule_day_required",
                message="Select at least one day for the schedule.",
            )
        start_str = start_time.strftime("%H:%M")
        end_str = end_time.strftime("%H:%M")
        if start_str == end_str:
            _raise_service_validation(
                "battery_schedule_times_different",
                message="Schedule start and end times must be different.",
            )
        if not 5 <= int(limit) <= 100:
            schedule_type_label = str(schedule_type).upper()
            _raise_service_validation(
                "battery_schedule_limit_range",
                placeholders={
                    "schedule_type": schedule_type_label,
                    "minimum": "5",
                    "maximum": "100",
                },
                message=(
                    f"{schedule_type_label} schedule limit must be between 5 and 100."
                ),
            )
        return start_str, end_str

    async def _validate_schedule_with_api(
        coord: EnphaseCoordinator, schedule_type: str
    ) -> dict[str, object]:
        validator = getattr(coord.client, "validate_battery_schedule", None)
        if not callable(validator):
            return {}
        try:
            result = await validator(schedule_type)
        except aiohttp.ClientResponseError as err:
            if err.status in {403, 404}:
                site_id = getattr(coord, "site_id", None)
                _LOGGER.debug(
                    "Ignoring battery schedule preflight failure for site %s (%s %s)",
                    redact_site_id(site_id),
                    err.status,
                    str(schedule_type).upper(),
                )
                return {}
            raise
        if not isinstance(result, dict):
            return {}
        valid = coerce_optional_bool(result.get("valid"))
        if valid is None and "isValid" in result:
            valid = coerce_optional_bool(result.get("isValid"))
        if valid is False:
            raw_message = result.get("message")
            if isinstance(raw_message, str) and raw_message.strip():
                detail = raw_message.strip()
                _raise_service_validation(
                    "battery_schedule_validation_rejected_detail",
                    placeholders={"message": detail},
                    message=(
                        "Schedule rejected by the Enphase validation endpoint: "
                        f"{detail}"
                    ),
                )
            _raise_service_validation(
                "battery_schedule_validation_rejected",
                message="Schedule rejected by the Enphase validation endpoint.",
            )
        if valid is not None and "valid" not in result:
            return {**result, "valid": bool(valid)}
        return cast(dict[str, object], result)

    def _known_schedule_ids(coord: EnphaseCoordinator) -> set[str]:
        return {schedule.schedule_id for schedule in battery_schedule_inventory(coord)}

    def _schedule_inventory_by_id(
        coord: EnphaseCoordinator,
    ) -> dict[str, BatteryScheduleRecord]:
        return {
            schedule.schedule_id: schedule
            for schedule in battery_schedule_inventory(coord)
        }

    def _remaining_schedule_for_delete_family(
        coord: EnphaseCoordinator,
        schedule_type: str,
        deleted_schedule_ids: set[str],
    ) -> BatteryScheduleRecord | None:
        normalized_schedule_type = str(schedule_type).lower()
        selected_schedule_id = getattr(
            coord, f"_battery_{normalized_schedule_type}_schedule_id", None
        )
        remaining = [
            schedule
            for schedule in battery_schedule_inventory(coord)
            if schedule.schedule_type == normalized_schedule_type
            and schedule.schedule_id not in deleted_schedule_ids
        ]
        if not remaining:
            return None
        if selected_schedule_id is not None:
            for schedule in remaining:
                if schedule.schedule_id == selected_schedule_id:
                    return schedule
        for schedule in remaining:
            if schedule.enabled is True:
                return schedule
        return remaining[0]

    def _apply_schedule_for_update(
        coord: EnphaseCoordinator,
        *,
        schedule_inventory: dict[str, BatteryScheduleRecord],
        schedule_id: str,
        schedule_type: str,
        start_time: str,
        end_time: str,
        enabled: bool | None,
    ) -> tuple[str, str, bool | None]:
        normalized_schedule_type = str(schedule_type).lower()
        selected_schedule_id = getattr(
            coord, f"_battery_{normalized_schedule_type}_schedule_id", None
        )
        if selected_schedule_id is None or selected_schedule_id == schedule_id:
            return start_time, end_time, enabled
        selected_schedule = schedule_inventory.get(str(selected_schedule_id))
        if (
            selected_schedule is not None
            and selected_schedule.schedule_type == normalized_schedule_type
        ):
            return (
                selected_schedule.start_time,
                selected_schedule.end_time,
                selected_schedule.enabled,
            )
        return start_time, end_time, enabled

    def _validate_schedule_overlap(
        coord: EnphaseCoordinator,
        *,
        start_time: str,
        end_time: str,
        days: list[int],
        exclude_schedule_id: str | None = None,
    ) -> None:
        overlapping = battery_schedule_overlap_record(
            coord,
            start_time=start_time,
            end_time=end_time,
            days=days,
            exclude_schedule_id=exclude_schedule_id,
        )
        if overlapping is not None:
            raise_translated_service_validation(
                translation_domain=DOMAIN,
                translation_key="battery_schedule_overlap",
                translation_placeholders=dict(
                    battery_schedule_overlap_placeholders(overlapping, hass=hass)
                ),
                message=battery_schedule_overlap_message(overlapping, hass=hass),
            )

    def _validate_cfg_schedule(data: dict[str, object]) -> dict[str, object]:
        if not any(k in data for k in ("start_time", "end_time", "limit")):
            raise vol.Invalid(
                "At least one of start_time, end_time, or limit must be provided"
            )
        return data

    UPDATE_CFG_SCHEMA = vol.All(
        _target_schema(
            {
                vol.Optional("device_id"): DEVICE_ID_LIST,
                vol.Optional("site_id"): cv.string,
                vol.Optional("start_time"): cv.time,
                vol.Optional("end_time"): cv.time,
                vol.Optional("limit"): vol.All(
                    vol.Coerce(int), vol.Range(min=5, max=100)
                ),
            }
        ),
        _validate_cfg_schedule,
    )
    TARIFF_BILLING_FIELDS = frozenset(
        {"billing_start_date", "billing_frequency", "billing_interval_value"}
    )
    FRIENDLY_RATE_VALUE_FIELDS = frozenset({"rate", "import_rate", "export_rate"})
    TARIFF_STRUCTURE_FIELDS = frozenset(
        {"tariff_payload", "purchase_tariff", "buyback_tariff"}
    )
    TARIFF_TYPE_SCHEMA = vol.In(("flat", "tou", "tiered"))
    TARIFF_VARIATION_SCHEMA = vol.In(
        ("single", "seasonal", "weekends", "seasonal-and-weekends")
    )
    TARIFF_EXPORT_PLAN_SCHEMA = vol.In(("netFit", "grossFit", "nem"))

    def _validate_tariff_billing_start_date(value: object) -> str:
        text = str(value).strip()
        try:
            date.fromisoformat(text)
        except ValueError as err:
            raise vol.Invalid("billing_start_date must be a valid ISO date") from err
        return text

    def _validate_update_tariff(data: dict[str, object]) -> dict[str, object]:
        rates = data.get("rates") or []
        has_rates = bool(rates) or bool(FRIENDLY_RATE_VALUE_FIELDS.intersection(data))
        provided_billing = TARIFF_BILLING_FIELDS.intersection(data)
        has_structure = bool(
            TARIFF_STRUCTURE_FIELDS.intersection(data)
            or data.get("configure_import_tariff")
            or data.get("configure_export_tariff")
        )
        if "rate_entity" in data and "rate" not in data:
            raise vol.Invalid("Provide both rate_entity and rate")
        for rate_key, entity_key in (
            ("import_rate", "import_rate_entity"),
            ("export_rate", "export_rate_entity"),
        ):
            if (rate_key in data) != (entity_key in data):
                raise vol.Invalid(f"Provide both {entity_key} and {rate_key}")
        if not has_rates and not provided_billing and not has_structure:
            raise vol.Invalid("Provide billing details or at least one rate update")
        if provided_billing and provided_billing != TARIFF_BILLING_FIELDS:
            raise vol.Invalid("Provide all billing fields")
        if provided_billing:
            frequency = data["billing_frequency"]
            interval = int(str(data["billing_interval_value"]))
            maximum = 24 if frequency == "MONTH" else 100
            if interval > maximum:
                raise vol.Invalid(
                    f"billing_interval_value must be between 1 and {maximum}"
                )
        return data

    UPDATE_TARIFF_SCHEMA = vol.All(
        _target_schema(
            {
                vol.Optional("entity_id"): cv.entity_ids,
                vol.Optional("device_id"): DEVICE_ID_LIST,
                vol.Optional("site_id"): cv.string,
                vol.Optional("config_entry_id"): cv.string,
                vol.Optional("billing_start_date"): _validate_tariff_billing_start_date,
                vol.Optional("billing_frequency"): vol.In(("MONTH", "DAY")),
                vol.Optional("billing_interval_value"): vol.All(
                    vol.Coerce(int), vol.Range(min=1)
                ),
                vol.Optional("rate_entity"): cv.entity_id,
                vol.Optional("rate"): vol.All(vol.Coerce(float), vol.Range(min=0)),
                vol.Optional("import_rate_entity"): cv.entity_id,
                vol.Optional("import_rate"): vol.All(
                    vol.Coerce(float), vol.Range(min=0)
                ),
                vol.Optional("export_rate_entity"): cv.entity_id,
                vol.Optional("export_rate"): vol.All(
                    vol.Coerce(float), vol.Range(min=0)
                ),
                vol.Optional("tariff_payload"): dict,
                vol.Optional("purchase_tariff"): dict,
                vol.Optional("buyback_tariff"): dict,
                vol.Optional("configure_import_tariff"): cv.boolean,
                vol.Optional("import_tariff_type"): TARIFF_TYPE_SCHEMA,
                vol.Optional("import_variation"): TARIFF_VARIATION_SCHEMA,
                vol.Optional("import_flat_rate"): vol.All(
                    vol.Coerce(float), vol.Range(min=0)
                ),
                vol.Optional("import_periods"): vol.All(cv.ensure_list, [dict]),
                vol.Optional("import_tiers"): vol.All(cv.ensure_list, [dict]),
                vol.Optional("import_off_peak_rate"): vol.All(
                    vol.Coerce(float), vol.Range(min=0)
                ),
                vol.Optional("configure_export_tariff"): cv.boolean,
                vol.Optional("export_tariff_type"): TARIFF_TYPE_SCHEMA,
                vol.Optional("export_variation"): TARIFF_VARIATION_SCHEMA,
                vol.Optional("export_plan"): TARIFF_EXPORT_PLAN_SCHEMA,
                vol.Optional("export_flat_rate"): vol.All(
                    vol.Coerce(float), vol.Range(min=0)
                ),
                vol.Optional("export_periods"): vol.All(cv.ensure_list, [dict]),
                vol.Optional("export_tiers"): vol.All(cv.ensure_list, [dict]),
                vol.Optional("export_off_peak_rate"): vol.All(
                    vol.Coerce(float), vol.Range(min=0)
                ),
                vol.Optional("rates"): vol.All(
                    cv.ensure_list,
                    [
                        vol.Schema(
                            {
                                vol.Required("entity_id"): cv.entity_id,
                                vol.Required("rate"): vol.All(
                                    vol.Coerce(float), vol.Range(min=0)
                                ),
                            }
                        )
                    ],
                ),
            }
        ),
        _validate_update_tariff,
    )

    def _tariff_rate_update_from_entity(
        entity_id: str,
        rate: float,
        *,
        branch: str | None = None,
    ) -> tuple[EnphaseCoordinator, dict[str, object]]:
        coord = _coordinator_from_tariff_entity(entity_id)
        if coord is None:
            _raise_service_validation(
                "tariff_rate_entity_invalid",
                placeholders={"entity_id": entity_id},
                message=f"Entity is not an Enphase tariff rate entity: {entity_id}",
            )
        assert coord is not None
        state = hass.states.get(entity_id)
        locator = None if state is None else state.attributes.get("tariff_locator")
        if not isinstance(locator, dict):
            _raise_service_validation(
                "tariff_rate_target_invalid",
                message="Tariff rate target is invalid.",
            )
        assert isinstance(locator, dict)
        if branch is not None and locator.get("branch") != branch:
            _raise_service_validation(
                "tariff_rate_entity_invalid",
                placeholders={"entity_id": entity_id},
                message=f"Entity is not an Enphase tariff rate entity: {entity_id}",
            )
        return coord, {"locator": locator, "rate": rate}

    def _format_tariff_rate(value: object) -> str:
        try:
            rate = float(str(value))
        except (TypeError, ValueError):
            _raise_service_validation(
                "tariff_rate_invalid",
                message="Tariff rate must be a non-negative number.",
            )
        if rate < 0:
            _raise_service_validation(
                "tariff_rate_invalid",
                message="Tariff rate must be a non-negative number.",
            )
        return f"{rate:.10f}".rstrip("0").rstrip(".") or "0"

    def _tariff_month(value: object, default: int) -> int:
        if value in (None, ""):
            return default
        try:
            month = int(float(str(value).strip()))
        except (TypeError, ValueError):
            _raise_service_validation(
                "tariff_structure_invalid",
                message="Tariff structure is invalid.",
            )
        if month < 1 or month > 12:
            _raise_service_validation(
                "tariff_structure_invalid",
                message="Tariff structure is invalid.",
            )
        return month

    def _tariff_minutes(value: object) -> int | str:
        if value in (None, ""):
            return ""
        if isinstance(value, str) and ":" in value:
            parts = value.strip().split(":", 1)
            try:
                hour = int(parts[0])
                minute = int(parts[1])
            except (TypeError, ValueError):
                _raise_service_validation(
                    "tariff_structure_invalid",
                    message="Tariff structure is invalid.",
                )
            minutes = hour * 60 + minute
        else:
            try:
                minutes = int(float(str(value).strip()))
            except (TypeError, ValueError):
                _raise_service_validation(
                    "tariff_structure_invalid",
                    message="Tariff structure is invalid.",
                )
        if minutes < 0 or minutes > 24 * 60:
            _raise_service_validation(
                "tariff_structure_invalid",
                message="Tariff structure is invalid.",
            )
        return minutes

    def _tariff_days(value: object, day_group_id: str) -> list[int]:
        if value in (None, ""):
            if day_group_id == "weekday":
                return [1, 2, 3, 4, 5]
            if day_group_id == "weekend":
                return [6, 7]
            return [1, 2, 3, 4, 5, 6, 7]
        raw_days = value if isinstance(value, list) else cv.ensure_list(value)
        days: list[int] = []
        for raw_day in raw_days:
            try:
                day = int(float(str(raw_day).strip()))
            except (TypeError, ValueError):
                _raise_service_validation(
                    "tariff_structure_invalid",
                    message="Tariff structure is invalid.",
                )
            if day < 1 or day > 7:
                _raise_service_validation(
                    "tariff_structure_invalid",
                    message="Tariff structure is invalid.",
                )
            days.append(day)
        return sorted(dict.fromkeys(days))

    def _season_key(row: dict[str, object]) -> tuple[str, int, int]:
        return (
            str(row.get("season_id") or row.get("season") or "default"),
            _tariff_month(row.get("start_month"), 1),
            _tariff_month(row.get("end_month"), 12),
        )

    def _guided_tou_seasons(rows: list[dict[str, object]]) -> list[dict[str, object]]:
        if not rows:
            _raise_service_validation(
                "tariff_structure_invalid",
                message="Tariff structure is invalid.",
            )
        seasons: dict[tuple[str, int, int], dict[str, object]] = {}
        day_groups: dict[tuple[str, int, int], dict[str, dict[str, object]]] = {}
        for index, row in enumerate(rows, start=1):
            if not isinstance(row, dict):
                _raise_service_validation(
                    "tariff_structure_invalid",
                    message="Tariff structure is invalid.",
                )
            season_key = _season_key(row)
            season = seasons.get(season_key)
            if season is None:
                season = {
                    "id": season_key[0],
                    "startMonth": str(season_key[1]),
                    "endMonth": str(season_key[2]),
                    "days": [],
                }
                seasons[season_key] = season
            groups = day_groups.setdefault(season_key, {})
            day_group_id = str(
                row.get("day_group_id") or row.get("day_group") or "week"
            )
            day_group = groups.get(day_group_id)
            if day_group is None:
                day_group = {
                    "id": day_group_id,
                    "days": _tariff_days(row.get("days"), day_group_id),
                    "periods": [],
                    "updatedValue": "",
                }
                groups[day_group_id] = day_group
                days_value = season["days"]
                assert isinstance(days_value, list)
                days_value.append(day_group)
            period_id = str(row.get("period_id") or row.get("id") or f"period-{index}")
            periods_value = day_group["periods"]
            assert isinstance(periods_value, list)
            periods_value.append(
                {
                    "id": period_id,
                    "type": str(
                        row.get("period_type") or row.get("type") or "off-peak"
                    ),
                    "rate": _format_tariff_rate(row.get("rate")),
                    "startTime": _tariff_minutes(row.get("start_time")),
                    "endTime": _tariff_minutes(row.get("end_time")),
                    "rateComponents": [],
                }
            )
        return list(seasons.values())

    def _guided_tiered_seasons(
        rows: list[dict[str, object]], off_peak_rate: object | None
    ) -> list[dict[str, object]]:
        if not rows:
            _raise_service_validation(
                "tariff_structure_invalid",
                message="Tariff structure is invalid.",
            )
        seasons: dict[tuple[str, int, int], dict[str, object]] = {}
        for index, row in enumerate(rows, start=1):
            if not isinstance(row, dict):
                _raise_service_validation(
                    "tariff_structure_invalid",
                    message="Tariff structure is invalid.",
                )
            season_key = _season_key(row)
            season = seasons.get(season_key)
            if season is None:
                season = {
                    "id": season_key[0],
                    "startMonth": str(season_key[1]),
                    "endMonth": str(season_key[2]),
                    "offPeak": _format_tariff_rate(
                        row.get(
                            "off_peak_rate",
                            off_peak_rate if off_peak_rate is not None else 0,
                        )
                    ),
                    "tiers": [],
                }
                seasons[season_key] = season
            end_value = row.get("end_value", row.get("endValue", -1))
            tiers_value = season["tiers"]
            assert isinstance(tiers_value, list)
            tiers_value.append(
                {
                    "id": str(row.get("tier_id") or row.get("id") or f"tier-{index}"),
                    "rate": _format_tariff_rate(row.get("rate")),
                    "startValue": str(row.get("start_value", row.get("startValue", 0))),
                    "endValue": (
                        -1
                        if end_value in (None, "", -1, "-1")
                        else str(row.get("end_value", row.get("endValue")))
                    ),
                }
            )
        return list(seasons.values())

    def _guided_tariff_branch(
        data: dict[str, object],
        *,
        prefix: str,
        export: bool = False,
    ) -> dict[str, object] | None:
        if not data.get(f"configure_{prefix}_tariff"):
            return None
        tariff_type = data.get(f"{prefix}_tariff_type")
        if tariff_type is None:
            _raise_service_validation(
                "tariff_structure_invalid",
                message="Tariff structure is invalid.",
            )
        variation = str(data.get(f"{prefix}_variation", "single"))
        branch: dict[str, object] = {
            "typeKind": variation,
            "typeId": str(tariff_type),
            "source": "manual",
        }
        if export:
            branch["exportPlan"] = str(data.get("export_plan", "netFit"))
        if tariff_type == "tiered":
            raw_tiers = data.get(f"{prefix}_tiers")
            tier_rows = raw_tiers if isinstance(raw_tiers, list) else []
            branch["seasons"] = _guided_tiered_seasons(
                cast(list[dict[str, object]], tier_rows),
                data.get(f"{prefix}_off_peak_rate"),
            )
        else:
            raw_periods = data.get(f"{prefix}_periods")
            periods = cast(
                list[dict[str, object]],
                raw_periods if isinstance(raw_periods, list) else [],
            )
            if not periods and tariff_type == "flat":
                flat_rate = data.get(f"{prefix}_flat_rate")
                if flat_rate is None:
                    _raise_service_validation(
                        "tariff_structure_invalid",
                        message="Tariff structure is invalid.",
                    )
                periods = [
                    {
                        "season_id": "default",
                        "day_group_id": "week",
                        "days": [1, 2, 3, 4, 5, 6, 7],
                        "period_id": "off-peak",
                        "period_type": "off-peak",
                        "rate": flat_rate,
                        "start_time": "",
                        "end_time": "",
                    }
                ]
            branch["seasons"] = _guided_tou_seasons(periods)
        return branch

    async def _svc_force_refresh(call: ServiceCall) -> None:
        coord = await _resolve_single_site_coordinator(call)
        await coord.async_request_refresh()

    def _require_grid_profile_session(runtime: GridProfileRuntime) -> None:
        if getattr(runtime, "support_state", None) == SUPPORT_SESSION_EXPIRED:
            _raise_service_validation(
                "grid_profile_session_expired",
                message="The Enlighten session has expired or was rejected.",
            )

    def _require_grid_profile_controls_enabled(coord: object) -> None:
        if getattr(coord, "grid_profile_controls_enabled", False):
            return
        _raise_service_validation(
            "grid_profile_controls_disabled",
            message=(
                "Enable installer Grid Profile controls in the integration options "
                "before using this action."
            ),
        )

    async def _async_grid_profile_catalog(
        call: ServiceCall, *, force: bool
    ) -> dict[str, object]:
        coord = await _resolve_single_site_coordinator(call)
        _require_grid_profile_controls_enabled(coord)
        runtime = cast(GridProfileRuntime, coord.grid_profile_runtime)
        region_code = call.data.get("region_code")
        commonly_used = call.data.get("commonly_used", True)
        await runtime.async_refresh(force=force, load_profiles=False)
        _require_grid_profile_session(runtime)
        await runtime.async_load_profiles(
            region_code=region_code, commonly_used=commonly_used, force=force
        )
        _require_grid_profile_session(runtime)
        filters = {} if force else {"query": call.data.get("query")}
        return runtime.browse_dict(
            region_code=region_code, commonly_used=commonly_used, **filters
        )

    async def _svc_browse_grid_profiles(call: ServiceCall) -> dict[str, object]:
        return await _async_grid_profile_catalog(call, force=False)

    async def _svc_refresh_grid_profiles(call: ServiceCall) -> dict[str, object]:
        return await _async_grid_profile_catalog(call, force=True)

    async def _svc_set_export_limit(call: ServiceCall) -> dict[str, object]:
        coord = await _resolve_single_site_coordinator(call)
        return await cast(ExportLimitRuntime, coord.export_limit_runtime).async_apply(
            call.data["limit_watts"],
            confirm=True,
            slew_rate=call.data.get("slew_rate"),
            **(
                {"expected_gateway": call.data["expected_gateway"]}
                if "expected_gateway" in call.data
                else {}
            ),
        )

    async def _svc_disable_export_limit(call: ServiceCall) -> dict[str, object]:
        coord = await _resolve_single_site_coordinator(call)
        return await cast(ExportLimitRuntime, coord.export_limit_runtime).async_apply(
            None,
            confirm=True,
            slew_rate=call.data.get("slew_rate"),
            **(
                {"expected_gateway": call.data["expected_gateway"]}
                if "expected_gateway" in call.data
                else {}
            ),
        )

    async def _svc_refresh_export_limit(call: ServiceCall) -> dict[str, object]:
        coord = await _resolve_single_site_coordinator(call)
        return await cast(
            ExportLimitRuntime, coord.export_limit_runtime
        ).async_refresh()

    async def _svc_set_grid_profile(call: ServiceCall) -> dict[str, object]:
        if not call.data.get("confirm"):
            _raise_service_validation(
                "grid_profile_confirmation_required",
                message="Confirmation is required to apply a grid profile.",
            )
        coord = await _resolve_single_site_coordinator(call)
        _require_grid_profile_controls_enabled(coord)
        runtime = cast(GridProfileRuntime, coord.grid_profile_runtime)
        await runtime.async_refresh(force=False, load_profiles=False)
        _require_grid_profile_session(runtime)
        region_code = call.data.get("region_code")
        if region_code:
            await runtime.async_load_profiles(
                region_code=region_code,
                commonly_used=True,
                force=False,
            )
            if runtime.profile_for_id(call.data["profile_id"]) is None:
                await runtime.async_load_profiles(
                    region_code=region_code,
                    commonly_used=False,
                    force=False,
                )
        return await runtime.async_apply_grid_profile(
            call.data["profile_id"],
            region_code=region_code,
            gateway_serial=call.data.get("gateway_serial"),
        )

    async def _svc_start(call: ServiceCall) -> None:
        connector_id = int(call.data.get("connector_id", 1))
        for _device_id, sn, coord in await _resolve_charger_targets(call):
            level = call.data.get("charging_level")
            await coord.async_start_charging(
                sn, requested_amps=level, connector_id=connector_id
            )

    async def _svc_stop(call: ServiceCall) -> None:
        for _device_id, sn, coord in await _resolve_charger_targets(call):
            await coord.async_stop_charging(sn)

    async def _svc_trigger(call: ServiceCall) -> dict[str, Any]:
        message = _service_trigger_message(call.data["requested_message"])
        _confirm_trigger_message(message, call.data.get("confirm_advanced", False))
        results: list[dict[str, object]] = []
        for device_id, sn, coord in await _resolve_charger_targets(call):
            reply = await coord.async_trigger_ocpp_message(sn, message)
            results.append(
                {
                    "device_id": device_id,
                    "serial": sn,
                    "site_id": coord.site_id,
                    "response": reply,
                }
            )
        return {"results": results}

    async def _svc_live_status_trial(call: ServiceCall) -> dict[str, object]:
        runtime = router.runtime_for_entry_id(call.data["config_entry_id"])
        if runtime is None:
            _raise_service_validation(
                "live_status_site_unavailable",
                message="The selected Enphase site is unavailable. Select a loaded site.",
            )
        trial = runtime.live_status
        mode = call.data["mode"]
        if mode == "stop":
            await trial.async_stop()
            return trial.report()
        if mode == "status":
            return trial.report(include_polling=True)
        coord = runtime.coordinator
        serial = coord.inventory_view.primary_gateway_serial()
        if serial is None:
            return trial.report("gateway_unavailable")
        if mode == "display":
            if not trial.has_capture_evidence(serial):
                return trial.report("capture_required")
            if not call.data["confirm_display"]:
                return trial.report("confirmation_required")
        return trial.start(
            hass, coord.client.capture_live_status, serial, display=mode == "display"
        )

    async def _svc_request_grid_otp(call: ServiceCall) -> None:
        coord = _get_coordinator_for_entry_id(call.data["config_entry_id"])
        if coord is None:
            _raise_service_validation(
                "grid_control_unavailable",
                message="Grid control is unavailable for this config entry.",
            )
        await coord.async_request_grid_toggle_otp()
        await coord.async_request_refresh()

    async def _svc_set_grid_mode(call: ServiceCall) -> None:
        coord = _get_coordinator_for_entry_id(call.data["config_entry_id"])
        if coord is None:
            _raise_service_validation(
                "grid_control_unavailable",
                message="Grid control is unavailable for this config entry.",
            )
        await coord.async_set_grid_mode(call.data["mode"], call.data["otp"])

    async def _svc_clear_issue(call: ServiceCall) -> None:
        site_ids = await _resolve_site_ids_from_call(call)
        all_sites = not router._has_target(call) and "site_id" not in call.data
        if not all_sites and not site_ids:
            return

        auth_issue_keys = {
            ISSUE_REAUTH_REQUIRED,
            ISSUE_AUTH_BLOCKED,
            ISSUE_TOO_MANY_ACTIVE_SESSIONS,
        }
        # Authentication can fail before runtime_data becomes loaded.
        entry_ids = {
            entry.entry_id
            for entry in hass.config_entries.async_entries(DOMAIN)
            if all_sites or str(entry.data.get(CONF_SITE_ID, "")) in site_ids
        }
        legacy_ids = auth_issue_keys | {
            f"{key}_{site_id}" for key in auth_issue_keys for site_id in site_ids
        }
        issue_ids: list[str] = []
        for (issue_domain, issue_id), issue in ir.async_get(hass).issues.items():
            if issue_domain != DOMAIN:
                continue
            if issue.config_entry_id is not None:
                if (
                    issue.config_entry_id in entry_ids
                    and issue.translation_key in auth_issue_keys
                ):
                    issue_ids.append(issue_id)
            elif issue_id in legacy_ids:
                saved_site = legacy_issue_site_id(issue)
                if all_sites or saved_site is None or saved_site in site_ids:
                    issue_ids.append(issue_id)
        for issue_id in issue_ids:
            ir.async_delete_issue(hass, DOMAIN, issue_id)

    async def _svc_clear_hems_auth_backoff(call: ServiceCall) -> dict[str, Any]:
        coord = await _resolve_single_site_coordinator(call)
        return await coord.async_clear_hems_auth_backoff()

    async def _svc_try_reauth_now(call: ServiceCall) -> dict[str, Any]:
        coord = await _resolve_single_site_coordinator(call)
        site_id = str(getattr(coord, "site_id", ""))
        has_stored_credentials = bool(
            getattr(coord, "_email", None)
            and getattr(coord, "_remember_password", False)
            and getattr(coord, "_stored_password", None)
        )
        if not has_stored_credentials:
            return {
                "site_id": site_id,
                "success": False,
                "reason": "stored_credentials_unavailable",
            }

        success = await coord.async_try_reauth_now()
        response = {
            "site_id": site_id,
            "success": bool(success.success),
            "reason": success.reason,
        }
        if success.retry_after_seconds is not None:
            response["retry_after_seconds"] = success.retry_after_seconds
        if success.success and bool(getattr(success, "performed_refresh", True)):
            await coord.async_request_refresh()
        return response

    async def _svc_start_stream(call: ServiceCall) -> None:
        coord = await _resolve_single_site_coordinator(call)
        await coord.async_start_streaming(manual=True)
        await coord.async_request_refresh()

    async def _svc_stop_stream(call: ServiceCall) -> None:
        coord = await _resolve_single_site_coordinator(call)
        await coord.async_stop_streaming(manual=True)
        await coord.async_request_refresh()

    async def _svc_update_cfg_schedule(call: ServiceCall) -> None:
        coord = await _resolve_single_site_coordinator(call)
        await coord.async_update_cfg_schedule(
            start=call.data.get("start_time"),
            end=call.data.get("end_time"),
            limit=call.data.get("limit"),
        )

    async def _svc_add_schedule(call: ServiceCall) -> None:
        coord = await _resolve_single_site_coordinator(call)
        if not coord.battery_write_access_confirmed:
            _raise_service_validation(
                "battery_schedule_editing_unavailable",
                message="Battery schedule editing is unavailable.",
            )
        schedule_type = str(call.data["schedule_type"]).lower()
        days = sorted({int(day) for day in call.data["days"]})
        limit = int(call.data["limit"])
        start_str, end_str = _validate_schedule_fields(
            schedule_type=schedule_type,
            start_time=call.data["start_time"],
            end_time=call.data["end_time"],
            days=days,
            limit=limit,
        )
        _validate_schedule_overlap(
            coord,
            start_time=start_str,
            end_time=end_str,
            days=days,
        )
        await _validate_schedule_with_api(coord, schedule_type)
        creator = getattr(coord.client, "create_battery_schedule", None)
        if not callable(creator):
            _raise_service_validation(
                "battery_schedule_api_unavailable",
                message="Battery schedule API is unavailable.",
            )
        try:
            await coord.battery_runtime.async_create_battery_schedule(
                schedule_type=str(schedule_type).upper(),
                start_time=start_str,
                end_time=end_str,
                limit=limit,
                days=days,
                timezone=str(
                    getattr(coord, "battery_timezone", None)
                    or hass.config.time_zone
                    or "UTC"
                ),
                is_enabled=True,
            )
        except aiohttp.ClientResponseError as err:
            coord.battery_runtime.raise_schedule_update_validation_error(err)
            raise
        await coord.async_request_refresh()

    async def _svc_update_schedule(call: ServiceCall) -> None:
        coord = await _resolve_single_site_coordinator(call)
        if not coord.battery_write_access_confirmed:
            _raise_service_validation(
                "battery_schedule_editing_unavailable",
                message="Battery schedule editing is unavailable.",
            )
        if not call.data.get("confirm"):
            _raise_service_validation(
                "battery_schedule_update_confirm_required",
                message="Confirmation required to update a schedule.",
            )
        schedule_id = str(call.data["schedule_id"]).strip()
        if not SCHEDULE_ID_PATTERN.match(schedule_id):
            _raise_service_validation(
                "battery_schedule_id_invalid",
                placeholders={"schedule_id": schedule_id},
                message=f"Invalid schedule ID: {schedule_id}",
            )
        schedule_inventory = _schedule_inventory_by_id(coord)
        known_ids = set(schedule_inventory)
        if known_ids and schedule_id not in known_ids:
            _raise_service_validation(
                "battery_schedule_id_not_found",
                placeholders={"schedule_id": schedule_id},
                message=f"Schedule ID not found in current data: {schedule_id}",
            )
        existing_schedule = schedule_inventory.get(schedule_id)
        schedule_type = (
            existing_schedule.schedule_type
            if existing_schedule is not None
            else str(call.data["schedule_type"]).lower()
        )
        days = sorted({int(day) for day in call.data["days"]})
        limit = int(call.data["limit"])
        start_str, end_str = _validate_schedule_fields(
            schedule_type=schedule_type,
            start_time=call.data["start_time"],
            end_time=call.data["end_time"],
            days=days,
            limit=limit,
        )
        _validate_schedule_overlap(
            coord,
            start_time=start_str,
            end_time=end_str,
            days=days,
            exclude_schedule_id=schedule_id,
        )
        await _validate_schedule_with_api(coord, schedule_type)
        updater = getattr(coord.client, "update_battery_schedule", None)
        if not callable(updater):
            _raise_service_validation(
                "battery_schedule_api_unavailable",
                message="Battery schedule API is unavailable.",
            )
        apply_start_str, apply_end_str, apply_enabled = _apply_schedule_for_update(
            coord,
            schedule_inventory=schedule_inventory,
            schedule_id=schedule_id,
            schedule_type=schedule_type,
            start_time=start_str,
            end_time=end_str,
            enabled=(
                existing_schedule.enabled if existing_schedule is not None else None
            ),
        )
        try:
            await coord.battery_runtime.async_update_battery_schedule(
                schedule_id,
                schedule_type=str(schedule_type).upper(),
                start_time=start_str,
                end_time=end_str,
                limit=limit,
                days=days,
                timezone=str(
                    (
                        existing_schedule.timezone
                        if existing_schedule is not None
                        else getattr(coord, "battery_timezone", None)
                    )
                    or hass.config.time_zone
                    or "UTC"
                ),
                settings_override=(
                    apply_start_str,
                    apply_end_str,
                    apply_enabled,
                ),
            )
        except aiohttp.ClientResponseError as err:
            coord.battery_runtime.raise_schedule_update_validation_error(err)
            raise
        await coord.async_request_refresh()

    async def _svc_delete_schedule(call: ServiceCall) -> None:
        coord = await _resolve_single_site_coordinator(call)
        if not coord.battery_write_access_confirmed:
            _raise_service_validation(
                "battery_schedule_editing_unavailable",
                message="Battery schedule editing is unavailable.",
            )
        if not call.data.get("confirm"):
            _raise_service_validation(
                "battery_schedule_delete_confirm_required",
                message="Confirmation required to delete a schedule.",
            )
        raw_schedule_ids = call.data.get("schedule_ids")
        if raw_schedule_ids:
            schedule_ids = _normalize_schedule_ids(raw_schedule_ids)
        else:
            schedule_ids = _normalize_schedule_ids(call.data.get("schedule_id"))
        if not schedule_ids:
            _raise_service_validation(
                "battery_schedule_ids_required",
                message="Provide at least one schedule ID to delete.",
            )
        invalid_ids = [
            schedule_id
            for schedule_id in schedule_ids
            if not SCHEDULE_ID_PATTERN.match(schedule_id)
        ]
        if invalid_ids:
            ids = ", ".join(invalid_ids)
            _raise_service_validation(
                "battery_schedule_ids_invalid",
                placeholders={"schedule_ids": ids},
                message=f"Invalid schedule ID(s): {ids}",
            )
        known_ids = _known_schedule_ids(coord)
        if known_ids:
            missing = [
                schedule_id
                for schedule_id in schedule_ids
                if schedule_id not in known_ids
            ]
            if missing:
                ids = ", ".join(missing)
                _raise_service_validation(
                    "battery_schedule_ids_not_found",
                    placeholders={"schedule_ids": ids},
                    message=f"Schedule ID(s) not found in current data: {ids}",
                )
        deleter = getattr(coord.client, "delete_battery_schedule", None)
        if not callable(deleter):
            _raise_service_validation(
                "battery_schedule_api_unavailable",
                message="Battery schedule API is unavailable.",
            )
        schedule_inventory = _schedule_inventory_by_id(coord)
        requested_schedule_type = call.data.get("schedule_type")
        deleted_schedule_ids_by_family: dict[str, set[str]] = {}
        schedules: list[tuple[str, str]] = []
        for schedule_id in schedule_ids:
            schedule = schedule_inventory.get(schedule_id)
            schedule_type = (
                schedule.schedule_type
                if schedule is not None
                else (
                    str(requested_schedule_type).lower()
                    if requested_schedule_type is not None
                    else "cfg"
                )
            )
            schedules.append((schedule_id, schedule_type))
            deleted_schedule_ids_by_family.setdefault(
                str(schedule_type).lower(), set()
            ).add(schedule_id)
        remaining_schedules = {
            schedule_type: _remaining_schedule_for_delete_family(
                coord, schedule_type, deleted_ids
            )
            for schedule_type, deleted_ids in deleted_schedule_ids_by_family.items()
        }
        await coord.battery_runtime.async_delete_battery_schedule_batch(
            schedules, remaining_schedules
        )
        await coord.async_request_refresh()

    async def _svc_validate_schedule(call: ServiceCall) -> dict[str, Any]:
        coord = await _resolve_single_site_coordinator(call)
        if not coord.battery_write_access_confirmed:
            _raise_service_validation(
                "battery_schedule_editing_unavailable",
                message="Battery schedule editing is unavailable.",
            )
        result = await _validate_schedule_with_api(
            coord, str(call.data["schedule_type"]).lower()
        )
        return result

    async def _svc_sync_schedules(call: ServiceCall) -> None:
        for _device_id, sn, coord in await _resolve_charger_targets(call):
            await coord.schedule_sync.async_refresh(reason="service", serials=[sn])

    async def _svc_update_tariff(call: ServiceCall) -> None:
        target = router._resolve_target(call, primary_entities_only=False)
        has_target = router._has_target(call)
        has_site_selector = bool(
            call.data.get("site_id") or call.data.get("config_entry_id")
        )
        site_coord: EnphaseCoordinator | None = None
        rates = list(call.data.get("rates") or [])
        rate_entity = call.data.get("rate_entity")
        inferred_rate = "rate" in call.data and not rate_entity
        has_explicit_rates = bool(
            rates
            or rate_entity
            or "import_rate" in call.data
            or "export_rate" in call.data
        )
        if "rate" in call.data:
            if rate_entity:
                entity_ids = (
                    target.selection.entity_ids & target.selected.referenced
                ) | {str(rate_entity)}
            else:
                if has_target and has_site_selector:
                    site_coord = await _resolve_single_site_coordinator(
                        call, target=target, restrict_to_target=True
                    )
                entity_ids = router._extract_tariff_entity_ids(
                    target, site_id=str(site_coord.site_id) if site_coord else None
                )
            if len(entity_ids) != 1:
                _raise_service_validation(
                    "tariff_rate_entity_required",
                    message="Select exactly one tariff rate entity.",
                )
            rates.append(
                {"entity_id": next(iter(entity_ids)), "rate": call.data["rate"]}
            )
        if "import_rate" in call.data:
            rates.append(
                {
                    "entity_id": call.data["import_rate_entity"],
                    "rate": call.data["import_rate"],
                    "branch": "purchase",
                }
            )
        if "export_rate" in call.data:
            rates.append(
                {
                    "entity_id": call.data["export_rate_entity"],
                    "rate": call.data["export_rate"],
                    "branch": "buyback",
                }
            )
        billing_requested = bool(TARIFF_BILLING_FIELDS.intersection(call.data))
        guided_purchase_tariff = _guided_tariff_branch(call.data, prefix="import")
        guided_buyback_tariff = _guided_tariff_branch(
            call.data, prefix="export", export=True
        )
        structure_requested = bool(
            TARIFF_STRUCTURE_FIELDS.intersection(call.data)
            or guided_purchase_tariff is not None
            or guided_buyback_tariff is not None
        )
        if not rates and not billing_requested and not structure_requested:
            _raise_service_validation(
                "tariff_update_required",
                message="Provide billing details or at least one tariff rate update.",
            )
        if billing_requested and not TARIFF_BILLING_FIELDS.issubset(call.data):
            _raise_service_validation(
                "tariff_billing_incomplete",
                message="Provide billing start date, frequency, and interval.",
            )

        rate_updates: list[dict[str, object]] = []
        rate_coord: EnphaseCoordinator | None = None
        seen_entities: set[str] = set()
        # The native target has already removed exclusions from inferred rates.
        excluded_entities = (
            router._extract_excluded_entity_ids(target) if has_explicit_rates else set()
        )
        for item in rates:
            entity_id = str(item.get("entity_id", "")).strip()
            if entity_id in excluded_entities:
                _raise_service_validation(
                    "tariff_rate_target_invalid",
                    message="Tariff rate target is invalid.",
                )
            if entity_id in seen_entities:
                _raise_service_validation(
                    "tariff_rate_entity_duplicate",
                    placeholders={"entity_id": entity_id},
                    message=f"Duplicate tariff rate entity: {entity_id}",
                )
            seen_entities.add(entity_id)
            coord, update = _tariff_rate_update_from_entity(
                entity_id,
                float(item["rate"]),
                branch=item.get("branch"),
            )
            if rate_coord is None:
                rate_coord = coord
            elif coord is not rate_coord:
                _raise_service_validation(
                    "tariff_site_mismatch",
                    message="All tariff updates must target the same Enphase site.",
                )
            rate_updates.append(update)

        billing: dict[str, object] | None = None
        if billing_requested:
            billing = {
                "billing_start_date": str(call.data["billing_start_date"]),
                "billing_frequency": str(call.data["billing_frequency"]),
                "billing_interval_value": int(call.data["billing_interval_value"]),
            }
        tariff_payload = call.data.get("tariff_payload")
        purchase_tariff = call.data.get("purchase_tariff") or guided_purchase_tariff
        buyback_tariff = call.data.get("buyback_tariff") or guided_buyback_tariff

        target_coord = rate_coord
        site_update = billing_requested or structure_requested
        selected_site_ids: set[str] | None = None
        if (
            inferred_rate
            and has_target
            and not has_explicit_rates
            and not has_site_selector
            and not site_update
        ):
            selected_site_ids = await _resolve_site_ids_from_call(
                call, target=target, restrict_to_target=True
            )
        elif (
            has_target
            or call.data.get(CONF_EXCLUDE)
            or has_site_selector
            or rate_coord is None
        ):
            if site_coord is None:
                site_coord = await _resolve_single_site_coordinator(
                    call, target=target, restrict_to_target=has_target
                )
            selected_site_ids = {str(site_coord.site_id)}
            if site_update:
                target_coord = site_coord
        if (
            rate_coord is not None
            and selected_site_ids is not None
            and str(rate_coord.site_id) not in selected_site_ids
        ):
            _raise_service_validation(
                "tariff_site_mismatch",
                message="All tariff updates must target the same Enphase site.",
            )
        assert target_coord is not None

        kwargs: dict[str, object] = {"billing": billing, "rate_updates": rate_updates}
        if tariff_payload is not None:
            kwargs["tariff_payload"] = tariff_payload
        if purchase_tariff is not None:
            kwargs["purchase_tariff"] = purchase_tariff
        if buyback_tariff is not None:
            kwargs["buyback_tariff"] = buyback_tariff
        await target_coord.tariff_runtime.async_update_tariff(**kwargs)

    hass.services.async_register(
        DOMAIN, "force_refresh", _svc_force_refresh, schema=FORCE_REFRESH_SCHEMA
    )
    for action, handler, fields in (
        (
            "set_export_limit",
            _svc_set_export_limit,
            {
                vol.Required("limit_watts"): validate_watts,
                vol.Optional("slew_rate"): validate_slew_rate,
                vol.Optional("expected_gateway"): vol.Match(r"^[0-9a-f]{64}$"),
            },
        ),
        (
            "disable_export_limit",
            _svc_disable_export_limit,
            {
                vol.Optional("slew_rate"): validate_slew_rate,
                vol.Optional("expected_gateway"): vol.Match(r"^[0-9a-f]{64}$"),
            },
        ),
        ("refresh_export_limit", _svc_refresh_export_limit, {}),
    ):
        async_register_admin_service(
            hass,
            DOMAIN,
            action,
            handler,
            _target_schema(
                {
                    **ENTRY_SCHEMA,
                    vol.Optional("device_id"): DEVICE_ID_LIST,
                    vol.Optional("site_id"): cv.string,
                    **fields,
                }
            ),
            supports_response=supports_response.OPTIONAL,
        )

    grid_profile_browse_kwargs: dict[str, object] = {
        "schema": BROWSE_GRID_PROFILES_SCHEMA,
        "supports_response": supports_response.OPTIONAL,
    }
    hass.services.async_register(
        DOMAIN,
        "browse_grid_profiles",
        _svc_browse_grid_profiles,
        **grid_profile_browse_kwargs,
    )
    grid_profile_refresh_kwargs: dict[str, object] = {
        "schema": REFRESH_GRID_PROFILES_SCHEMA,
        "supports_response": supports_response.OPTIONAL,
    }
    hass.services.async_register(
        DOMAIN,
        "refresh_grid_profiles",
        _svc_refresh_grid_profiles,
        **grid_profile_refresh_kwargs,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        "set_grid_profile",
        _svc_set_grid_profile,
        SET_GRID_PROFILE_SCHEMA,
        supports_response=supports_response.OPTIONAL,
    )
    async_register_admin_service(
        hass, DOMAIN, "start_charging", _svc_start, START_SCHEMA
    )
    async_register_admin_service(hass, DOMAIN, "stop_charging", _svc_stop, STOP_SCHEMA)
    async_register_admin_service(
        hass,
        DOMAIN,
        "live_status_trial",
        _svc_live_status_trial,
        LIVE_STATUS_TRIAL_SCHEMA,
        supports_response=supports_response.OPTIONAL,
    )

    async_register_admin_service(
        hass,
        DOMAIN,
        "trigger_message",
        _svc_trigger,
        TRIGGER_SCHEMA,
        supports_response=supports_response.OPTIONAL,
    )

    async_register_admin_service(
        hass,
        DOMAIN,
        "request_grid_toggle_otp",
        _svc_request_grid_otp,
        REQUEST_GRID_OTP_SCHEMA,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        "set_grid_mode",
        _svc_set_grid_mode,
        SET_GRID_MODE_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN, "clear_reauth_issue", _svc_clear_issue, schema=CLEAR_SCHEMA
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        "try_reauth_now",
        _svc_try_reauth_now,
        CLEAR_SCHEMA,
        supports_response=supports_response.OPTIONAL,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        "clear_hems_auth_backoff",
        _svc_clear_hems_auth_backoff,
        CLEAR_SCHEMA,
        supports_response=supports_response.OPTIONAL,
    )
    async_register_admin_service(
        hass, DOMAIN, "start_live_stream", _svc_start_stream, STREAM_SCHEMA
    )
    async_register_admin_service(
        hass, DOMAIN, "stop_live_stream", _svc_stop_stream, STREAM_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, "sync_schedules", _svc_sync_schedules, schema=SYNC_SCHEMA
    )
    async_register_admin_service(
        hass, DOMAIN, "add_schedule", _svc_add_schedule, ADD_SCHEDULE_SCHEMA
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        "update_schedule",
        _svc_update_schedule,
        UPDATE_SCHEDULE_SCHEMA,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        "delete_schedule",
        _svc_delete_schedule,
        DELETE_SCHEDULE_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        "validate_schedule",
        _svc_validate_schedule,
        schema=VALIDATE_SCHEDULE_SCHEMA,
        supports_response=supports_response.OPTIONAL,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        "update_cfg_schedule",
        _svc_update_cfg_schedule,
        UPDATE_CFG_SCHEMA,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        "update_tariff",
        _svc_update_tariff,
        UPDATE_TARIFF_SCHEMA,
    )
