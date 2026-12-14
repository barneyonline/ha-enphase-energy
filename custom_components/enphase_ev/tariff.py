"""Tariff parsing, refresh, and serialized write helpers for Enphase sites."""

from __future__ import annotations

import asyncio
import calendar
import copy
from dataclasses import dataclass
from datetime import UTC, date, datetime, time as dt_time, timedelta, tzinfo
from decimal import Decimal, InvalidOperation
import logging
import math
import re
from time import monotonic
from typing import TYPE_CHECKING, Literal, NoReturn

import aiohttp
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util

from .api import InvalidPayloadError, OptionalEndpointUnavailable
from .control_updates import control_readback, tracked_control
from .const import DOMAIN
from .log_redaction import redact_site_id, redact_text
from .service_validation import raise_translated_service_validation

if TYPE_CHECKING:
    from .coordinator import EnphaseCoordinator

_MINUTES_PER_DAY = 24 * 60
TARIFF_ENDPOINT_FAMILY = "tariff"
TARIFF_DATED_RATES_ENDPOINT_FAMILY = "tariff_dated_rates"
TARIFF_SUCCESS_TTL_S = 300.0
TARIFF_WRITE_RECONCILE_DELAYS_S = (5.0, 15.0, 30.0)
TARIFF_WRITE_ACKNOWLEDGEMENT_TTL_S = 60.0
TARIFF_PARTIAL_WRITE_FOLLOWUP_TIMEOUT_S = 10.0
TARIFF_BRANCH_KEYS = frozenset({"purchase", "buyback"})
TARIFF_TYPE_IDS = frozenset({"flat", "tou", "tiered"})
TARIFF_TYPE_KINDS = frozenset(
    {"single", "seasonal", "weekends", "seasonal-and-weekends"}
)
_EXPORT_RATE_KEY_RE = re.compile(r"[^a-z0-9]+")
_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True, frozen=True)
class TariffRateLocator:
    """Stable location for an editable tariff rate in the raw payload."""

    branch: str
    kind: str
    season_index: int
    season_id: str | None = None
    day_index: int | None = None
    day_group_id: str | None = None
    period_index: int | None = None
    period_id: str | None = None
    period_type: str | None = None
    tier_index: int | None = None
    tier_id: str | None = None

    def as_dict(self) -> dict[str, object]:
        """Return a JSON-serializable locator."""

        return {
            key: value
            for key, value in {
                "branch": self.branch,
                "kind": self.kind,
                "season_index": self.season_index,
                "season_id": self.season_id,
                "day_index": self.day_index,
                "day_group_id": self.day_group_id,
                "period_index": self.period_index,
                "period_id": self.period_id,
                "period_type": self.period_type,
                "tier_index": self.tier_index,
                "tier_id": self.tier_id,
            }.items()
            if value is not None
        }

    @classmethod
    def from_object(cls, value: object) -> "TariffRateLocator | None":
        """Parse a locator from entity state attributes or service data."""

        if isinstance(value, cls):
            return value
        if not isinstance(value, dict):
            return None
        branch = _clean_text(value.get("branch"))
        kind = _clean_text(value.get("kind"))
        season_index = _int_or_none(value.get("season_index"))
        if branch not in {"purchase", "buyback"} or kind not in {
            "period",
            "tier",
            "off_peak",
        }:
            return None
        if season_index is None or season_index < 1:
            return None
        return cls(
            branch=branch,
            kind=kind,
            season_index=season_index,
            season_id=_clean_text(value.get("season_id")),
            day_index=_int_or_none(value.get("day_index")),
            day_group_id=_clean_text(value.get("day_group_id")),
            period_index=_int_or_none(value.get("period_index")),
            period_id=_clean_text(value.get("period_id")),
            period_type=_clean_text(value.get("period_type")),
            tier_index=_int_or_none(value.get("tier_index")),
            tier_id=_clean_text(value.get("tier_id")),
        )


@dataclass(slots=True, frozen=True)
class TariffBillingSnapshot:
    """Normalized billing-cycle metadata."""

    start_date: str | None
    billing_frequency: str | None
    billing_interval_value: int | None
    billing_cycle: str | None

    @property
    def state(self) -> str | None:
        """Return the concise billing-cycle label."""

        return self.billing_cycle

    @property
    def attributes(self) -> dict[str, object]:
        """Return Home Assistant state attributes."""

        return {
            "start_date": self.start_date,
            "billing_frequency": self.billing_frequency,
            "billing_interval_value": self.billing_interval_value,
            "billing_cycle": self.billing_cycle,
        }


@dataclass(slots=True, frozen=True)
class TariffBillingUpdate:
    """Validated tariff billing-cycle update payload."""

    start_date: str
    billing_frequency: str
    billing_interval_value: int

    @property
    def payload(self) -> dict[str, object]:
        """Return the Enphase billing-details write payload."""

        return {
            "anyBillPeriodStartDate": self.start_date,
            "billingFrequency": self.billing_frequency,
            "billingIntervalValue": self.billing_interval_value,
        }

    @classmethod
    def from_object(cls, value: object) -> "TariffBillingUpdate | None":
        """Parse and validate a billing-cycle update."""

        if isinstance(value, cls):
            return value
        if not isinstance(value, dict):
            return None
        start_date = _clean_text(
            value.get("anyBillPeriodStartDate")
            if "anyBillPeriodStartDate" in value
            else value.get("billing_start_date")
        )
        frequency = (
            _clean_text(
                value.get("billingFrequency")
                if "billingFrequency" in value
                else value.get("billing_frequency")
            )
            or ""
        ).upper()
        interval = tariff_integer_or_none(
            value.get("billingIntervalValue")
            if "billingIntervalValue" in value
            else value.get("billing_interval_value")
        )
        if start_date is None:
            _raise_tariff_validation(
                "tariff_billing_start_date_invalid",
                message="Tariff billing start date must be a valid ISO date.",
            )
        try:
            date.fromisoformat(start_date)
        except ValueError:
            _raise_tariff_validation(
                "tariff_billing_start_date_invalid",
                message="Tariff billing start date must be a valid ISO date.",
            )
        if frequency not in {"MONTH", "DAY"}:
            _raise_tariff_validation(
                "tariff_billing_frequency_invalid",
                message="Tariff billing frequency must be MONTH or DAY.",
            )
        max_interval = 24 if frequency == "MONTH" else 100
        if interval is None or interval < 1 or interval > max_interval:
            _raise_tariff_validation(
                "tariff_billing_interval_invalid",
                placeholders={"minimum": "1", "maximum": str(max_interval)},
                message=(
                    "Tariff billing interval must be between " f"1 and {max_interval}."
                ),
            )
        return cls(
            start_date=start_date,
            billing_frequency=frequency,
            billing_interval_value=interval,
        )


@dataclass(slots=True, frozen=True)
class TariffRateSnapshot:
    """Normalized tariff branch metadata."""

    state: str | None
    rate_structure: str | None
    variation_type: str | None
    source: str | None
    currency: str | None
    export_plan: str | None
    seasons: tuple[dict[str, object], ...]
    branch_key: str | None = None
    request_date: date | None = None

    def applies_on(self, day: date) -> bool:
        """Recurring rates remain valid across dates, dated responses expire."""
        return self.request_date in (None, day)

    @property
    def attributes(self) -> dict[str, object]:
        """Return Home Assistant state attributes."""

        attrs: dict[str, object] = {
            "rate_structure": self.rate_structure,
            "variation_type": self.variation_type,
            "source": self.source,
            "currency": self.currency,
            "seasons": [dict(season) for season in self.seasons],
        }
        if self.export_plan is not None:
            attrs["export_plan"] = self.export_plan
        return attrs


@dataclass(slots=True, frozen=True)
class TariffRateUpdate:
    """Validated tariff rate update request."""

    locator: TariffRateLocator
    rate: float

    @classmethod
    def from_object(cls, value: object) -> "TariffRateUpdate | None":
        """Parse a rate update from service/runtime input."""

        if isinstance(value, cls):
            return value
        if isinstance(value, tuple) and len(value) == 2:
            locator_raw, rate_raw = value
        elif isinstance(value, dict):
            locator_raw = value.get("locator", value.get("tariff_locator"))
            rate_raw = value.get("rate")
        else:
            return None
        locator = TariffRateLocator.from_object(locator_raw)
        if locator is None:
            return None
        try:
            rate = float(rate_raw)
        except (TypeError, ValueError):
            _raise_tariff_validation(
                "tariff_rate_invalid",
                message="Tariff rate must be a non-negative number.",
            )
        return cls(locator=locator, rate=rate)


def _clean_text(value: object) -> str | None:
    if value is None:
        return None
    try:
        text = str(value).strip()
    except Exception:
        return None
    return text or None


def _int_or_none(value: object) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return None


def _rate_structure_label(value: object) -> str | None:
    type_id = (_clean_text(value) or "").lower()
    return {
        "flat": "Flat",
        "tou": "Time of use",
        "tiered": "Tiered",
    }.get(type_id, _clean_text(value))


def _variation_label(value: object) -> str | None:
    type_kind = (_clean_text(value) or "").lower()
    return {
        "single": "Single",
        "seasonal": "Seasonal",
        "weekends": "Weekdays and weekends",
        "seasonal-and-weekends": "Seasonal weekdays and weekends",
    }.get(type_kind, _clean_text(value))


def _minutes_to_hhmm(minutes: int | None) -> str | None:
    if minutes is None:
        return None
    minutes %= _MINUTES_PER_DAY
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _normalize_days(values: object) -> list[int]:
    if not isinstance(values, list):
        return []
    days: list[int] = []
    for value in values:
        day = _int_or_none(value)
        if day is not None:
            days.append(day)
    return days


def _time_window(start: int | None, end: int | None) -> tuple[int, int] | None:
    """Missing or equal endpoints represent an unrestricted rate."""
    if start is None or end is None or start == end:
        return None
    return start, end


@dataclass(frozen=True, slots=True)
class _TariffPeriod:
    raw: dict[str, object]
    start: int | None
    end: int | None

    def normalized(self, starts: set[int]) -> dict[str, object]:
        period = self.raw
        start, end = self.start, self.end
        full_day = False
        if window := _time_window(start, end):
            start, end = window
            # Both midnight-to-midnight encodings are baselines, even when
            # a shorter price starts in the final minute of the day.
            if start == 0 and end == _MINUTES_PER_DAY - 1:
                end = _MINUTES_PER_DAY
            elif end not in starts and (
                end + 1 in starts or end + 1 == _MINUTES_PER_DAY
            ):
                end += 1
            full_day = (end - start) % _MINUTES_PER_DAY == 0
        normalized: dict[str, object] = {
            "id": _clean_text(period.get("id")),
            "type": _clean_text(period.get("type")),
            "rate": _clean_text(period.get("rate")),
            "start_time": _minutes_to_hhmm(start),
            "end_time": _minutes_to_hhmm(end),
        }
        if full_day:
            normalized["full_day"] = True
        return {key: value for key, value in normalized.items() if value is not None}


def _normalize_tier(tier: object) -> dict[str, object] | None:
    if not isinstance(tier, dict):
        return None
    normalized: dict[str, object] = {
        "id": _clean_text(tier.get("id")),
        "rate": _clean_text(tier.get("rate")),
        "start_value": _clean_text(tier.get("startValue")),
    }
    end_value = tier.get("endValue")
    if end_value == -1 or _clean_text(end_value) == "-1":
        normalized["end_value"] = None
        normalized["unbounded"] = True
    else:
        normalized["end_value"] = _clean_text(end_value)
    return {key: value for key, value in normalized.items() if value is not None}


def _normalize_day_group(day_group: object) -> dict[str, object] | None:
    if not isinstance(day_group, dict):
        return None
    raw_periods = [
        _TariffPeriod(
            period,
            _int_or_none(period.get("startTime")),
            _int_or_none(period.get("endTime")),
        )
        for period in day_group.get("periods", [])
        if isinstance(period, dict)
    ]
    starts = {
        window[0]
        for period in raw_periods
        if (window := _time_window(period.start, period.end))
    }
    periods = [period.normalized(starts) for period in raw_periods]
    normalized: dict[str, object] = {
        "id": _clean_text(day_group.get("id")),
        "days": _normalize_days(day_group.get("days")),
        "periods": periods,
    }
    return {key: value for key, value in normalized.items() if value not in (None, [])}


def _normalize_season(season: object) -> dict[str, object] | None:
    if not isinstance(season, dict):
        return None
    normalized: dict[str, object] = {
        "id": _clean_text(season.get("id")),
        "start_month": _int_or_none(season.get("startMonth")),
        "end_month": _int_or_none(season.get("endMonth")),
    }
    days = [
        item
        for day_group in season.get("days", [])
        if (item := _normalize_day_group(day_group)) is not None
    ]
    tiers = [
        item
        for tier in season.get("tiers", [])
        if (item := _normalize_tier(tier)) is not None
    ]
    if days:
        normalized["days"] = days
    if tiers:
        normalized["tiers"] = tiers
    off_peak = _clean_text(season.get("offPeak"))
    if off_peak is not None:
        normalized["off_peak"] = off_peak
    return {key: value for key, value in normalized.items() if value is not None}


def _slug(value: object, fallback: str) -> str:
    text = (_clean_text(value) or fallback).lower()
    slug = _EXPORT_RATE_KEY_RE.sub("_", text).strip("_")
    return slug or fallback


def _rate_value(rate: object) -> float | None:
    rate_text = _clean_text(rate)
    if rate_text is None:
        return None
    try:
        return float(rate_text)
    except ValueError:
        return None


def _rate_unit(currency: object) -> str | None:
    currency_text = _clean_text(currency)
    if currency_text is None:
        return None
    if len(currency_text) == 3 and currency_text.isalpha():
        currency_text = currency_text.upper()
    return f"{currency_text}/kWh"


def _format_rate(rate: object, currency: object) -> str | None:
    rate_text = _clean_text(rate)
    if rate_text is None:
        return None
    currency_text = _clean_text(currency)
    if currency_text is None:
        return rate_text
    if len(currency_text) == 3 and currency_text.isalpha():
        return f"{rate_text} {currency_text.upper()}"
    return f"{currency_text}{rate_text}"


def _rate_detail_name(*parts: object) -> str:
    names = [_clean_text(part) for part in parts]
    return " ".join(part.title() for part in names if part)


def _month_matches(
    month: int,
    start_month: object,
    end_month: object,
) -> bool:
    start = _int_or_none(start_month)
    end = _int_or_none(end_month)
    if start is None or end is None:
        return True
    if not 1 <= start <= 12 or not 1 <= end <= 12:
        return True
    if start <= end:
        return start <= month <= end
    return month >= start or month <= end


def _time_to_minutes(value: object) -> int | None:
    text = _clean_text(value)
    if text is None:
        return None
    parts = text.split(":", 1)
    if len(parts) != 2:
        return None
    try:
        hour = int(parts[0])
        minute = int(parts[1])
    except ValueError:
        return None
    if not 0 <= hour <= 23 or not 0 <= minute <= 59:
        return None
    return hour * 60 + minute


def _time_window_matches(
    minute_of_day: int,
    start_time: object,
    end_time: object,
) -> bool:
    window = _time_window(_time_to_minutes(start_time), _time_to_minutes(end_time))
    if window is None:
        return True
    start, end = window
    if start < end:
        return start <= minute_of_day < end
    return minute_of_day >= start or minute_of_day < end


def _time_window_is_constrained(start_time: object, end_time: object) -> bool:
    start = _time_to_minutes(start_time)
    end = _time_to_minutes(end_time)
    return _time_window(start, end) is not None


def _tariff_rate_scope_key(spec: dict[str, object]) -> tuple[object, object]:
    return spec["season_index"], spec["day_index"]


def _without_shadowed_season_fallbacks(
    matches: list[dict[str, object]],
) -> list[dict[str, object]]:
    """Drop season-level off-peak fallbacks covered by a day-group match.

    Enphase stores a season's off-peak rate both as the season ``offPeak`` value
    and as an untimed off-peak period inside the season's day group. The
    season-level value only applies when no day-group period of the same season
    entry covers the moment. Day-group periods carry the positions of their
    season and day group even when the payload omits IDs or day lists.
    """

    day_group_seasons = {
        spec["season_index"] for spec in matches if spec["day_index"] is not None
    }
    return [
        spec
        for spec in matches
        if not spec["is_season_fallback"]
        or spec["season_index"] not in day_group_seasons
    ]


def _tariff_spec_attributes(spec: dict[str, object]) -> dict[str, object]:
    attrs = spec.get("attributes")
    return attrs if isinstance(attrs, dict) else {}


def current_tariff_rate_sensor_spec(
    snapshot: TariffRateSnapshot | None,
    when: datetime,
) -> dict[str, object] | None:
    """Return the unambiguous current rate spec for an Energy price sensor."""

    if snapshot is not None and not snapshot.applies_on(when.date()):
        return None
    specs = tariff_rate_sensor_specs(snapshot)
    if not specs:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=dt_util.DEFAULT_TIME_ZONE)
    month = when.month
    weekday = when.isoweekday()
    minute_of_day = when.hour * 60 + when.minute

    matches: list[dict[str, object]] = []
    for spec in specs:
        attrs = _tariff_spec_attributes(spec)
        if not _month_matches(
            month,
            attrs.get("start_month"),
            attrs.get("end_month"),
        ):
            continue
        days = attrs.get("days")
        if (
            isinstance(days, list)
            and days
            and weekday
            not in {day for item in days if (day := _int_or_none(item)) is not None}
        ):
            continue
        if not _time_window_matches(
            minute_of_day,
            attrs.get("start_time"),
            attrs.get("end_time"),
        ):
            continue
        matches.append(spec)
    if len(matches) > 1:
        matches = _without_shadowed_season_fallbacks(matches)
    if len(matches) != 1:
        preferred_matches = [
            spec
            for spec in matches
            if _time_window_is_constrained(
                _tariff_spec_attributes(spec).get("start_time"),
                _tariff_spec_attributes(spec).get("end_time"),
            )
        ]
        # A full-day price beats only untimed fallbacks, never a shorter window.
        if not preferred_matches:
            preferred_matches = [spec for spec in matches if spec["full_day"]]
        if len(preferred_matches) == 1:
            preferred_scope = _tariff_rate_scope_key(preferred_matches[0])
            if all(_tariff_rate_scope_key(spec) == preferred_scope for spec in matches):
                return preferred_matches[0]
        return None
    return matches[0]


def _tariff_boundaries_utc(
    day: date, zone: tzinfo, times: set[dt_time]
) -> list[datetime]:
    """Include both folds of repeated wall times and skip nonexistent times."""
    candidates: set[datetime] = set()
    for clock in times:
        local = datetime.combine(day, clock, zone)
        for fold in (0, 1):
            instant = local.replace(fold=fold).astimezone(UTC)
            if instant.astimezone(zone) == local:
                candidates.add(instant)

    # The clock jump itself can enter or leave a window without passing
    # through a configured boundary. Find the first minute on the new offset.
    midnight = datetime.combine(day, dt_time.min, zone)
    tomorrow = midnight + timedelta(days=1)
    if midnight.utcoffset() != tomorrow.utcoffset():
        minute = timedelta(minutes=1)
        # A forward jump can start at midnight and skip midnight itself.
        low = midnight.astimezone(UTC) - minute
        high = tomorrow.astimezone(UTC)
        while high - low > minute:
            middle = low + ((high - low) // minute // 2) * minute
            if middle.astimezone(zone).utcoffset() == midnight.utcoffset():
                low = middle
            else:
                high = middle
        candidates.add(high)
    return sorted(candidates)


def next_tariff_rate_change(
    snapshot: TariffRateSnapshot | None,
    when: datetime,
) -> datetime | None:
    """Return the next time the active tariff rate may change."""

    if snapshot is None or not snapshot.applies_on(when.date()):
        return None
    specs = tariff_rate_sensor_specs(snapshot)
    if not specs:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=dt_util.DEFAULT_TIME_ZONE)
    active = current_tariff_rate_sensor_spec(snapshot, when)
    active_key = None if active is None else active.get("key")
    active_state = None if active is None else active.get("state")
    zone = when.tzinfo or dt_util.DEFAULT_TIME_ZONE
    now_utc = when.astimezone(UTC)
    times = {dt_time.min}
    for spec in specs:
        attrs = _tariff_spec_attributes(spec)
        for attr in ("start_time", "end_time"):
            minute_of_day = _time_to_minutes(attrs.get(attr))
            if minute_of_day is not None:
                times.add(dt_time(*divmod(minute_of_day, 60)))

    # A dated response expires at the next local midnight, even for flat rates.
    for day_offset in range(2 if snapshot.request_date else 370):
        day = when.date() + timedelta(days=day_offset)
        for instant in _tariff_boundaries_utc(day, zone, times):
            if instant <= now_utc:
                continue
            candidate = instant.astimezone(zone)
            candidate_spec = current_tariff_rate_sensor_spec(snapshot, candidate)
            candidate_key = (
                None if candidate_spec is None else candidate_spec.get("key")
            )
            candidate_state = (
                None if candidate_spec is None else candidate_spec.get("state")
            )
            if (candidate_key, candidate_state) != (active_key, active_state):
                return candidate
    return None


def tariff_rate_sensor_specs(
    snapshot: TariffRateSnapshot | None,
) -> tuple[dict[str, object], ...]:
    """Return per-rate sensor specs for period and tiered tariffs."""

    if snapshot is None:
        return ()
    specs: list[dict[str, object]] = []
    used_keys: set[str] = set()
    branch_key = (
        snapshot.branch_key if snapshot.branch_key in {"purchase", "buyback"} else None
    )

    def _append_spec(
        base_key: str,
        name: str,
        state: float,
        attrs: dict[str, object],
        *,
        kind: Literal["off_peak", "period", "tier"],
        season_index: int,
        day_index: int | None = None,
        period_index: int | None = None,
        tier_index: int | None = None,
        full_day: bool = False,
    ) -> None:
        key = base_key
        index = 2
        while key in used_keys:
            key = f"{base_key}_{index}"
            index += 1
        used_keys.add(key)
        attributes = {attr: value for attr, value in attrs.items() if value is not None}
        if branch_key is not None:
            attributes["tariff_locator"] = TariffRateLocator(
                branch=branch_key,
                kind=kind,
                season_index=season_index,
                season_id=_clean_text(attrs.get("season_id")),
                day_index=day_index,
                day_group_id=_clean_text(attrs.get("day_group_id")),
                period_index=period_index,
                period_id=_clean_text(attrs.get("period_id")),
                period_type=_clean_text(attrs.get("period_type")),
                tier_index=tier_index,
                tier_id=_clean_text(attrs.get("tier_id")),
            ).as_dict()
        specs.append(
            {
                "key": key,
                "name": name,
                "state": state,
                "unit": _rate_unit(snapshot.currency),
                "attributes": attributes,
                "season_index": season_index,
                "day_index": day_index,
                "is_season_fallback": kind == "off_peak",
                "full_day": full_day,
            }
        )

    base_attrs = {
        "rate_structure": snapshot.rate_structure,
        "variation_type": snapshot.variation_type,
        "source": snapshot.source,
        "currency": snapshot.currency,
        "export_plan": snapshot.export_plan,
    }
    for season_index, season in enumerate(snapshot.seasons, start=1):
        season_attrs = {
            **base_attrs,
            "season_id": season.get("id"),
            "start_month": season.get("start_month"),
            "end_month": season.get("end_month"),
        }
        off_peak_state = _rate_value(season.get("off_peak"))
        if off_peak_state is not None:
            attrs = {
                **season_attrs,
                "rate": season.get("off_peak"),
                "formatted_rate": _format_rate(
                    season.get("off_peak"), snapshot.currency
                ),
            }
            _append_spec(
                "_".join(
                    (
                        _slug(season.get("id"), f"season_{season_index}"),
                        "off_peak",
                    )
                ),
                "Off-Peak",
                off_peak_state,
                attrs,
                kind="off_peak",
                season_index=season_index,
            )
        day_groups = season.get("days")
        if not isinstance(day_groups, list):
            day_groups = []
        for day_index, day_group in enumerate(day_groups, start=1):
            if not isinstance(day_group, dict):
                continue
            day_attrs = {
                **season_attrs,
                "day_group_id": day_group.get("id"),
                "days": day_group.get("days"),
            }
            for period_index, period in enumerate(
                day_group.get("periods", []), start=1
            ):
                if not isinstance(period, dict):
                    continue
                state = _rate_value(period.get("rate"))
                if state is None:
                    continue
                period_type = _clean_text(period.get("type"))
                period_id = _clean_text(period.get("id"))
                name = _rate_detail_name(period_type or period_id) or (
                    f"Period {period_index}"
                )
                key = "_".join(
                    (
                        _slug(season.get("id"), f"season_{season_index}"),
                        _slug(day_group.get("id"), f"days_{day_index}"),
                        _slug(period_type or period_id, f"period_{period_index}"),
                    )
                )
                attrs = {
                    **day_attrs,
                    "period_id": period_id,
                    "period_type": period_type,
                    "start_time": period.get("start_time"),
                    "end_time": period.get("end_time"),
                    "rate": period.get("rate"),
                    "formatted_rate": _format_rate(
                        period.get("rate"), snapshot.currency
                    ),
                }
                _append_spec(
                    key,
                    name,
                    state,
                    attrs,
                    kind="period",
                    season_index=season_index,
                    day_index=day_index,
                    period_index=period_index,
                    full_day=period.get("full_day") is True,
                )
        tiers = season.get("tiers")
        if not isinstance(tiers, list):
            tiers = []
        for tier_index, tier in enumerate(tiers, start=1):
            if not isinstance(tier, dict):
                continue
            state = _rate_value(tier.get("rate"))
            if state is None:
                continue
            tier_id = _clean_text(tier.get("id"))
            name = _rate_detail_name(tier_id) or f"Tier {tier_index}"
            key = "_".join(
                (
                    _slug(season.get("id"), f"season_{season_index}"),
                    _slug(tier_id, f"tier_{tier_index}"),
                )
            )
            attrs = {
                **season_attrs,
                "tier_id": tier_id,
                "start_value": tier.get("start_value"),
                "end_value": tier.get("end_value"),
                "unbounded": tier.get("unbounded"),
                "rate": tier.get("rate"),
                "formatted_rate": _format_rate(tier.get("rate"), snapshot.currency),
            }
            _append_spec(
                key,
                name,
                state,
                attrs,
                kind="tier",
                season_index=season_index,
                tier_index=tier_index,
            )
    return tuple(specs)


def export_rate_sensor_specs(
    snapshot: TariffRateSnapshot | None,
) -> tuple[dict[str, object], ...]:
    """Return per-export-rate sensor specs for period and tiered tariffs."""

    return tariff_rate_sensor_specs(snapshot)


def _add_months_clamped(value: date, months: int) -> date:
    month_index = value.month - 1 + months
    year = value.year + month_index // 12
    month = month_index % 12 + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def next_billing_date(
    snapshot: TariffBillingSnapshot,
    *,
    today: date | None = None,
) -> date | None:
    """Return the next billing date after today for a billing snapshot."""

    if snapshot.start_date is None or snapshot.billing_frequency is None:
        return None
    interval = (
        1
        if snapshot.billing_interval_value is None
        else snapshot.billing_interval_value
    )
    if interval < 1:
        return None
    try:
        start = date.fromisoformat(snapshot.start_date)
    except ValueError:
        return None
    candidate = start
    today = today or dt_util.now().date()
    if snapshot.billing_frequency == "DAY":
        while candidate <= today:
            candidate = candidate + timedelta(days=interval)
        return candidate
    if snapshot.billing_frequency == "MONTH":
        elapsed_months = 0
        while candidate <= today:
            elapsed_months += interval
            candidate = _add_months_clamped(start, elapsed_months)
        return candidate
    return None


def parse_tariff_billing(payload: object) -> TariffBillingSnapshot | None:
    """Return a normalized billing snapshot from a billing-details payload."""

    if not isinstance(payload, dict):
        return None
    frequency = (_clean_text(payload.get("billingFrequency")) or "").upper()
    interval = _int_or_none(payload.get("billingIntervalValue"))
    start_date = _clean_text(payload.get("anyBillPeriodStartDate"))
    if not frequency and interval is None and start_date is None:
        return None
    state: str | None
    if frequency == "MONTH":
        if interval in (None, 1):
            state = "Monthly"
        else:
            state = f"Every {interval} months"
    elif frequency == "DAY":
        if interval in (None, 1):
            state = "Daily"
        else:
            state = f"Every {interval} days"
    else:
        state = _clean_text(payload.get("billingFrequency"))
    return TariffBillingSnapshot(
        start_date=start_date,
        billing_frequency=frequency or None,
        billing_interval_value=interval,
        billing_cycle=state,
    )


def parse_tariff_rate(
    payload: object,
    branch_key: str,
) -> TariffRateSnapshot | None:
    """Return a normalized import/export tariff snapshot."""

    if not isinstance(payload, dict):
        return None
    branch = payload.get(branch_key)
    if not isinstance(branch, dict):
        return None
    seasons = [
        item
        for season in branch.get("seasons", [])
        if (item := _normalize_season(season)) is not None
    ]
    rate_structure = _rate_structure_label(branch.get("typeId"))
    variation_type = _variation_label(branch.get("typeKind"))
    state = rate_structure
    if state is None and not seasons:
        return None
    return TariffRateSnapshot(
        state=state,
        rate_structure=rate_structure,
        variation_type=variation_type,
        source=_clean_text(branch.get("source")),
        currency=_clean_text(payload.get("currency")),
        export_plan=(
            _clean_text(branch.get("exportPlan")) if branch_key == "buyback" else None
        ),
        seasons=tuple(seasons),
        branch_key=branch_key,
    )


def parse_dated_tariff_rate(
    payload: object,
    branch_key: str,
    *,
    request_date: date | None = None,
) -> TariffRateSnapshot | None:
    """Return a read-only tariff snapshot from the dated rates endpoint."""

    if branch_key not in TARIFF_BRANCH_KEYS or not isinstance(payload, dict):
        return None
    data = payload.get("data")
    if not isinstance(data, dict):
        return None
    rate_rows = data.get(branch_key)
    if not isinstance(rate_rows, list):
        return None

    periods: list[dict[str, object]] = []
    for index, row in enumerate(rate_rows, start=1):
        if not isinstance(row, dict) or _rate_value(row.get("rate")) is None:
            continue
        period: dict[str, object] = {
            "id": f"rate-{index}",
            "type": branch_key,
            "rate": _clean_text(row.get("rate")),
        }
        start = _int_or_none(row.get("start"))
        end = _int_or_none(row.get("end"))
        if (
            start is not None
            and end is not None
            and 0 <= start < _MINUTES_PER_DAY
            and 0 <= end < _MINUTES_PER_DAY
        ):
            period["start_time"] = _minutes_to_hhmm(start)
            period["end_time"] = _minutes_to_hhmm(end + 1)
        periods.append(period)

    if not periods:
        return None

    site_details = data.get("siteDetails")
    if not isinstance(site_details, dict):
        site_details = {}
    currency = _clean_text(data.get("currency")) or _clean_text(
        site_details.get("currency")
    )
    rate_structure = "Flat" if len(periods) == 1 else "Time of use"
    export_plan = None
    if branch_key == "buyback":
        export_plan = _clean_text(site_details.get("exportPlanType"))

    return TariffRateSnapshot(
        state=rate_structure,
        rate_structure=rate_structure,
        variation_type="Single",
        source=_clean_text(data.get("tariff-type")) or _clean_text(payload.get("type")),
        currency=currency,
        export_plan=export_plan,
        seasons=(
            {
                "id": _clean_text(data.get("tariff-version-id")) or "current",
                "days": [
                    {
                        "id": "all",
                        "days": [1, 2, 3, 4, 5, 6, 7],
                        "periods": periods,
                    }
                ],
            },
        ),
        branch_key=None,
        request_date=request_date,
    )


def format_tariff_write_rate(value: object) -> str:
    """Validate and serialize a rate for either guided or direct tariff writes."""
    try:
        rate = float(str(value))
    except (TypeError, ValueError):
        _raise_tariff_validation(
            "tariff_rate_invalid",
            message="Tariff rate must be a non-negative number.",
        )
    if not math.isfinite(rate) or rate < 0:
        _raise_tariff_validation(
            "tariff_rate_invalid",
            message="Tariff rate must be a non-negative number.",
        )
    return f"{rate:.10f}".rstrip("0").rstrip(".") or "0"


def tariff_integer_or_none(value: object, maximum: int = 100) -> int | None:
    """Parse whole tariff values exactly, defaulting to the longest billing cycle."""
    text = str(value).strip()
    if "_" in text:  # Decimal silently removes even misplaced separators.
        return None
    try:
        number = Decimal(text)
    except InvalidOperation:
        return None
    if not number.is_finite() or not 0 <= number <= maximum:
        return None
    return int(number) if number == number.to_integral_value() else None


def tariff_integer(value: object, minimum: int, maximum: int) -> int:
    """Validate an integer calendar or clock field before sending a tariff."""
    number = tariff_integer_or_none(value, maximum)
    if number is None or number < minimum:
        _raise_tariff_validation(
            "tariff_structure_invalid",
            message="Tariff structure is invalid.",
        )
    return number


def _minutes_or_empty(value: object) -> int | None:
    return None if value == "" else tariff_integer(value, 0, _MINUTES_PER_DAY)


def _validate_tariff_period(period: object) -> None:
    if not isinstance(period, dict):
        _raise_tariff_validation(
            "tariff_structure_invalid",
            message="Tariff structure is invalid.",
        )
    format_tariff_write_rate(period.get("rate"))
    start = _minutes_or_empty(period.get("startTime", ""))
    end = _minutes_or_empty(period.get("endTime", ""))
    if (start is None) != (end is None) or (
        start is not None and end is not None and start >= end
    ):
        _raise_tariff_validation(
            "tariff_structure_invalid",
            message="Tariff structure is invalid.",
        )


def _validate_tariff_tier(tier: object) -> None:
    if not isinstance(tier, dict):
        _raise_tariff_validation(
            "tariff_structure_invalid",
            message="Tariff structure is invalid.",
        )
    format_tariff_write_rate(tier.get("rate"))
    for key in ("startValue", "endValue"):
        value = tier.get(key)
        if value in (None, "") or (key == "endValue" and _clean_text(value) == "-1"):
            continue
        try:
            numeric = float(str(value).strip())
        except (TypeError, ValueError):
            _raise_tariff_validation(
                "tariff_structure_invalid",
                message="Tariff structure is invalid.",
            )
        if not math.isfinite(numeric) or numeric < 0:
            _raise_tariff_validation(
                "tariff_structure_invalid",
                message="Tariff structure is invalid.",
            )


def _validate_tariff_season(season: object, *, type_id: str) -> None:
    if not isinstance(season, dict):
        _raise_tariff_validation(
            "tariff_structure_invalid",
            message="Tariff structure is invalid.",
        )
    for key in ("startMonth", "endMonth"):
        value = season.get(key)
        if value in (None, ""):
            continue
        tariff_integer(value, 1, 12)
    if type_id == "tiered":
        tiers = season.get("tiers")
        if not isinstance(tiers, list):
            _raise_tariff_validation(
                "tariff_structure_invalid",
                message="Tariff structure is invalid.",
            )
        for tier in tiers:
            _validate_tariff_tier(tier)
        if "offPeak" in season:
            format_tariff_write_rate(season.get("offPeak"))
        return
    days = season.get("days")
    if not isinstance(days, list) or not days:
        _raise_tariff_validation(
            "tariff_structure_invalid",
            message="Tariff structure is invalid.",
        )
    for day_group in days:
        if not isinstance(day_group, dict):
            _raise_tariff_validation(
                "tariff_structure_invalid",
                message="Tariff structure is invalid.",
            )
        if "days" in day_group:
            weekdays = day_group["days"]
            if not isinstance(weekdays, list) or not weekdays:
                _raise_tariff_validation(
                    "tariff_structure_invalid",
                    message="Tariff structure is invalid.",
                )
            for weekday in weekdays:
                tariff_integer(weekday, 1, 7)
        periods = day_group.get("periods")
        if not isinstance(periods, list) or not periods:
            _raise_tariff_validation(
                "tariff_structure_invalid",
                message="Tariff structure is invalid.",
            )
        for period in periods:
            _validate_tariff_period(period)


def _validated_tariff_branch(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        _raise_tariff_validation(
            "tariff_structure_invalid",
            message="Tariff structure is invalid.",
        )
    branch: dict[str, object] = copy.deepcopy(value)
    type_id = (_clean_text(branch.get("typeId")) or "").lower()
    type_kind = (_clean_text(branch.get("typeKind")) or "").lower()
    seasons = branch.get("seasons")
    if (
        type_id not in TARIFF_TYPE_IDS
        or type_kind not in TARIFF_TYPE_KINDS
        or not isinstance(seasons, list)
        or not seasons
    ):
        _raise_tariff_validation(
            "tariff_structure_invalid",
            message="Tariff structure is invalid.",
        )
    for season in seasons:
        _validate_tariff_season(season, type_id=type_id)
    return branch


def _validated_tariff_payload(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        _raise_tariff_validation(
            "tariff_structure_invalid",
            message="Tariff structure is invalid.",
        )
    payload: dict[str, object] = copy.deepcopy(value)
    if not any(branch in payload for branch in TARIFF_BRANCH_KEYS):
        _raise_tariff_validation(
            "tariff_structure_invalid",
            message="Tariff structure is invalid.",
        )
    for branch_key in TARIFF_BRANCH_KEYS:
        if branch_key in payload:
            payload[branch_key] = _validated_tariff_branch(payload[branch_key])
    return payload


def _locator_key(locator: TariffRateLocator) -> tuple[tuple[str, object], ...]:
    """Return a stable hashable key for a tariff locator."""

    return tuple(locator.as_dict().items())


def _raise_tariff_validation(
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
    raise RuntimeError(message or key)  # pragma: no cover


def _index_item(items: object, index: int | None) -> dict[str, object] | None:
    if index is None or index < 1 or not isinstance(items, list):
        return None
    try:
        item = items[index - 1]
    except IndexError:
        return None
    return item if isinstance(item, dict) else None


def _matches_text(actual: object, expected: str | None) -> bool:
    return expected is None or _clean_text(actual) == expected


def _locate_tariff_rate(
    payload: dict[str, object],
    locator: TariffRateLocator,
) -> tuple[dict[str, object], str]:
    branch = payload.get(locator.branch)
    if not isinstance(branch, dict):
        _raise_tariff_validation(
            "tariff_rate_target_not_found",
            message="Tariff rate target was not found in the latest tariff payload.",
        )
    season = _index_item(branch.get("seasons"), locator.season_index)
    if season is None or not _matches_text(season.get("id"), locator.season_id):
        _raise_tariff_validation(
            "tariff_rate_target_not_found",
            message="Tariff rate target was not found in the latest tariff payload.",
        )

    if locator.kind == "off_peak":
        if "offPeak" not in season:
            _raise_tariff_validation(
                "tariff_rate_target_not_found",
                message=(
                    "Tariff rate target was not found in the latest tariff payload."
                ),
            )
        return season, "offPeak"

    if locator.kind == "period":
        day_group = _index_item(season.get("days"), locator.day_index)
        if day_group is None or not _matches_text(
            day_group.get("id"), locator.day_group_id
        ):
            _raise_tariff_validation(
                "tariff_rate_target_not_found",
                message=(
                    "Tariff rate target was not found in the latest tariff payload."
                ),
            )
        period = _index_item(day_group.get("periods"), locator.period_index)
        if (
            period is None
            or not _matches_text(period.get("id"), locator.period_id)
            or not _matches_text(period.get("type"), locator.period_type)
        ):
            _raise_tariff_validation(
                "tariff_rate_target_not_found",
                message=(
                    "Tariff rate target was not found in the latest tariff payload."
                ),
            )
        return period, "rate"

    if locator.kind == "tier":
        tier = _index_item(season.get("tiers"), locator.tier_index)
        if tier is None or not _matches_text(tier.get("id"), locator.tier_id):
            _raise_tariff_validation(
                "tariff_rate_target_not_found",
                message=(
                    "Tariff rate target was not found in the latest tariff payload."
                ),
            )
        return tier, "rate"

    _raise_tariff_validation(
        "tariff_rate_target_invalid",
        message="Tariff rate target is invalid.",
    )


def _site_local_today(coord: EnphaseCoordinator) -> date:
    tz_name = None
    site_tz = getattr(coord, "_site_timezone_name", None)
    if callable(site_tz):
        tz_name = site_tz()
    tzinfo = dt_util.get_time_zone(tz_name) if isinstance(tz_name, str) else None
    today = dt_util.now(tzinfo or dt_util.DEFAULT_TIME_ZONE).date()
    return today if isinstance(today, date) else date.today()


def _endpoint_family_diagnostics(
    coord: EnphaseCoordinator, family: str
) -> dict[str, object]:
    health = coord._endpoint_family_state(family)
    return {
        "support_state": health.support_state,
        "cooldown_active": health.cooldown_active,
        "consecutive_failures": health.consecutive_failures,
        "last_success_utc": (
            health.last_success_utc.isoformat()
            if health.last_success_utc is not None
            else None
        ),
        "last_failure_utc": (
            health.last_failure_utc.isoformat()
            if health.last_failure_utc is not None
            else None
        ),
        "last_status": health.last_status,
        "last_error": health.last_error,
        "next_retry_utc": (
            health.next_retry_utc.isoformat()
            if health.next_retry_utc is not None
            else None
        ),
    }


def _merge_acknowledged_tariff(
    baseline: dict[str, object],
    acknowledged: dict[str, object],
    observed: dict[str, object],
    observed_baseline: dict[str, object] | None = None,
) -> dict[str, object]:
    """Carry unobserved writes forward without replacing unrelated cloud changes.

    Each transition recognizes its effective and actual read baselines, only
    for fields changed by that transition. This keeps a later write independent
    of earlier transitions expiring without renewing unrelated older edits.
    A third value is an external edit and wins. Only lists whose dictionary
    items retain the same explicit IDs can be merged recursively; structural
    changes are atomic so a rate cannot migrate to a different tariff period.
    """

    merged = copy.deepcopy(observed)
    for key in baseline.keys() | acknowledged.keys():
        before = baseline.get(key)
        after = acknowledged.get(key)
        current = observed.get(key)
        alternative = (
            observed_baseline.get(key) if observed_baseline is not None else None
        )
        if before == after and (key in baseline) == (key in acknowledged):
            continue
        if (
            isinstance(before, dict)
            and isinstance(after, dict)
            and isinstance(current, dict)
        ):
            merged[key] = _merge_acknowledged_tariff(
                before,
                after,
                current,
                alternative if isinstance(alternative, dict) else None,
            )
        elif (
            isinstance(before, list)
            and isinstance(after, list)
            and isinstance(current, list)
            and len(before) == len(after) == len(current)
            and all(
                isinstance(old, dict)
                and isinstance(new, dict)
                and isinstance(now, dict)
                and old.get("id") is not None
                and old.get("id") == new.get("id") == now.get("id")
                for old, new, now in zip(before, after, current, strict=True)
            )
        ):
            alternative_items = alternative if isinstance(alternative, list) else []
            merged[key] = [
                _merge_acknowledged_tariff(
                    old,
                    new,
                    now,
                    (
                        alternative_items[index]
                        if index < len(alternative_items)
                        and isinstance(alternative_items[index], dict)
                        and alternative_items[index].get("id") == old.get("id")
                        else None
                    ),
                )
                for index, (old, new, now) in enumerate(
                    zip(before, after, current, strict=True)
                )
            ]
        elif (current == before and (key in observed) == (key in baseline)) or (
            observed_baseline is not None
            and current == alternative
            and (key in observed) == (key in observed_baseline)
        ):
            if key in acknowledged:
                merged[key] = copy.deepcopy(after)
            else:
                merged.pop(key, None)
    return merged


class TariffRuntime:
    """Fetch, normalize, and update site tariff data."""

    def __init__(self, coordinator: EnphaseCoordinator) -> None:
        self.coordinator = coordinator
        self._write_lock = asyncio.Lock()
        self._refresh_lock = asyncio.Lock()
        self._last_write_partial = False
        self._acknowledged_history: tuple[
            tuple[float, dict[str, object], dict[str, object], dict[str, object]], ...
        ] = ()
        self._acknowledged_tariff_deadline = 0.0
        self._acknowledged_tariff: (
            tuple[dict[str, object], dict[str, object]] | None
        ) = None
        self._post_write_reconcile_task: asyncio.Task[None] | None = None

    def _runtime_active(self) -> bool:
        """Respect the owning entry lifecycle, including narrow test hosts."""

        return getattr(self.coordinator, "runtime_active", True) is not False

    def _rate_signature(self) -> tuple[tuple[object, ...], ...]:
        """Return the active editable-rate shape and values."""

        coord = self.coordinator
        signature: list[tuple[object, ...]] = []
        for branch, attr in (
            ("purchase", "tariff_import_rate"),
            ("buyback", "tariff_export_rate"),
        ):
            for spec in tariff_rate_sensor_specs(getattr(coord, attr, None)):
                signature.append((branch, spec.get("key"), spec.get("state")))
        return tuple(signature)

    def _publish_tariff_update(self) -> None:
        """Notify coordinator entities after an out-of-band tariff refresh."""

        if not self._runtime_active():
            return
        coord = self.coordinator
        publish = getattr(coord, "async_set_updated_data", None)
        if not callable(publish):
            return
        data = dict(coord.data) if isinstance(coord.data, dict) else {}
        publish(data)

    def _clear_post_write_reconcile_task(self, task: asyncio.Task[None]) -> None:
        if self._post_write_reconcile_task is task:
            self._post_write_reconcile_task = None

    async def _async_reconcile_after_write(
        self,
        previous_signature: tuple[tuple[object, ...], ...],
    ) -> None:
        """Retry lagging Enphase tariff reads for less than one minute."""

        for delay in TARIFF_WRITE_RECONCILE_DELAYS_S:
            await asyncio.sleep(delay)
            if not self._runtime_active():
                return
            try:
                await self.async_refresh(force=True)
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug(
                    "Post-write tariff reconciliation failed: %s",
                    redact_text(err, site_ids=(self.coordinator.site_id,)),
                )
                return
            self._publish_tariff_update()
            if (
                self._acknowledged_tariff is None
                and self._rate_signature() != previous_signature
            ):
                return

    def _schedule_post_write_reconciliation(
        self,
        previous_signature: tuple[tuple[object, ...], ...],
    ) -> None:
        """Schedule bounded read-after-write reconciliation."""

        if not self._runtime_active():
            return
        existing = self._post_write_reconcile_task
        if existing is not None and not existing.done():
            existing.cancel()
        coord = self.coordinator
        task = coord.hass.async_create_task(
            self._async_reconcile_after_write(previous_signature),
            name=f"{DOMAIN}_tariff_post_write_reconcile",
        )
        self._post_write_reconcile_task = task
        task.add_done_callback(self._clear_post_write_reconcile_task)
        track_task = getattr(coord, "track_entry_background_task", None)
        if callable(track_task):
            track_task(task)

    def refresh_due(self) -> bool:
        """Return whether tariff data should be refreshed this cycle."""

        return bool(
            self.coordinator._endpoint_family_should_run(TARIFF_ENDPOINT_FAMILY)
        )

    async def async_refresh(self, *, force: bool = False) -> None:
        """Refresh tariff billing and rate snapshots."""

        async with self._refresh_lock:
            await self._async_read_tariff(force=force)

    @control_readback("tariff")
    async def _async_read_tariff(self, *, force: bool) -> None:
        coord = self.coordinator
        if not self._runtime_active():
            return
        if not coord._endpoint_family_should_run(TARIFF_ENDPOINT_FAMILY, force=force):
            return
        try:
            site_tariff_bundle = getattr(coord.client, "site_tariff_bundle", None)
            if not callable(site_tariff_bundle):
                raise OptionalEndpointUnavailable("Tariff API is unavailable")
            pending = self._acknowledged_history
            billing_payload, tariff_payload = await site_tariff_bundle()
            if not self._runtime_active():
                return
            if (
                pending
                and self._acknowledged_history is pending
                and isinstance(tariff_payload, dict)
            ):
                self._reconcile_acknowledged_tariff(tariff_payload)
            billing = parse_tariff_billing(billing_payload)
            import_rate = parse_tariff_rate(tariff_payload, "purchase")
            export_rate = parse_tariff_rate(tariff_payload, "buyback")
        except (
            aiohttp.ClientError,
            AttributeError,
            InvalidPayloadError,
            OptionalEndpointUnavailable,
            TimeoutError,
        ) as err:
            if self._has_stale_data():
                coord._note_endpoint_family_failure(TARIFF_ENDPOINT_FAMILY, err)
                return
            raise OptionalEndpointUnavailable("Tariff data is unavailable") from err
        if billing is None and import_rate is None and export_rate is None:
            unavailable_error = OptionalEndpointUnavailable(
                "Tariff payload did not include data"
            )
            if self._has_stale_data():
                coord._note_endpoint_family_failure(
                    TARIFF_ENDPOINT_FAMILY, unavailable_error
                )
                return

        success_ttl = TARIFF_SUCCESS_TTL_S
        if export_rate is not None and not tariff_rate_sensor_specs(export_rate):
            export_rate = await self._async_export_rate_with_dated_fallback(export_rate)
            if not self._runtime_active():
                return
            # The bundle gates dated reads. Its success cache must not hide
            # an earlier retry for a failed export rate.
            retry_at = coord.endpoint_family_next_retry_mono(
                TARIFF_DATED_RATES_ENDPOINT_FAMILY
            )
            if retry_at is not None and coord.endpoint_family_has_failures(
                TARIFF_DATED_RATES_ENDPOINT_FAMILY
            ):
                success_ttl = min(success_ttl, max(0.0, retry_at - monotonic()))
        refresh_time = dt_util.utcnow()
        coord.tariff_billing = billing
        coord.tariff_import_rate = import_rate
        coord.tariff_export_rate = export_rate
        coord.tariff_last_refresh_utc = refresh_time
        if isinstance(tariff_payload, dict) and tariff_payload:
            coord.tariff_rates_last_refresh_utc = refresh_time
        coord.note_endpoint_family_success(
            TARIFF_ENDPOINT_FAMILY, success_ttl_s=success_ttl
        )

    async def _async_export_rate_with_dated_fallback(
        self,
        export_rate: TariffRateSnapshot,
    ) -> TariffRateSnapshot:
        """Fetch dated export rates when the main tariff payload has no rates."""

        coord = self.coordinator
        site_tariff_rates = getattr(coord.client, "site_tariff_rates", None)
        if not callable(site_tariff_rates):
            return export_rate
        request_date = _site_local_today(coord)
        previous = getattr(coord, "tariff_export_rate", None)
        cached = (
            previous
            if previous is not None
            and previous.applies_on(request_date)
            and tariff_rate_sensor_specs(previous)
            else export_rate
        )
        if not coord._endpoint_family_should_run(TARIFF_DATED_RATES_ENDPOINT_FAMILY):
            return cached
        try:
            payload = await site_tariff_rates(
                rate_type="BUYBACK",
                request_date=request_date,
            )
            fallback = parse_dated_tariff_rate(
                payload, "buyback", request_date=request_date
            )
        except (
            aiohttp.ClientError,
            AttributeError,
            InvalidPayloadError,
            OptionalEndpointUnavailable,
            TimeoutError,
        ) as err:
            coord._note_endpoint_family_failure(TARIFF_DATED_RATES_ENDPOINT_FAMILY, err)
            _LOGGER.debug(
                "Dated export tariff rates are unavailable for site %s: %s",
                redact_site_id(coord.site_id),
                redact_text(err, site_ids=(coord.site_id,)),
            )
            return cached
        if fallback is None:
            coord._note_endpoint_family_failure(
                TARIFF_DATED_RATES_ENDPOINT_FAMILY,
                OptionalEndpointUnavailable(
                    "Dated export tariff rates did not include data"
                ),
            )
            return export_rate
        coord._note_endpoint_family_success(TARIFF_DATED_RATES_ENDPOINT_FAMILY)
        return fallback

    async def async_set_tariff_rate(
        self,
        locator: TariffRateLocator | dict[str, object],
        value: float,
    ) -> dict[str, object]:
        """Update one existing tariff rate value."""

        if not bool(getattr(self.coordinator, "pricing_edits_enabled", True)):
            _raise_tariff_validation(
                "pricing_edits_disabled",
                message="Pricing edits are disabled in the integration options.",
            )
        result = await self.async_update_tariff(
            rate_updates=({"locator": locator, "rate": value},)
        )
        tariff = result.get("tariff")
        return tariff if isinstance(tariff, dict) else {}

    def _reconcile_acknowledged_tariff(
        self, payload: dict[str, object]
    ) -> dict[str, object]:
        """Rebase pending acknowledged changes onto the latest cloud response."""

        now = monotonic()
        self._acknowledged_history = tuple(
            record for record in self._acknowledged_history if record[0] > now
        )
        if not self._acknowledged_history:
            self._acknowledged_tariff = None
            return copy.deepcopy(payload)
        # Missing branches are not evidence of a newer external configuration.
        # A deliberate full replacement may remove a branch; only require the
        # branches in the latest acknowledged target and validate observed ones.
        required = TARIFF_BRANCH_KEYS.intersection(self._acknowledged_history[-1][2])
        try:
            if not required.issubset(payload):
                raise ValueError("missing tariff branch")
            for branch in TARIFF_BRANCH_KEYS.intersection(payload):
                _validated_tariff_branch(payload[branch])
        except (ValueError, ServiceValidationError) as err:
            raise OptionalEndpointUnavailable("Tariff readback is incomplete") from err
        merged = copy.deepcopy(payload)
        for (
            _deadline,
            baseline,
            acknowledged,
            observed_baseline,
        ) in self._acknowledged_history:
            merged = _merge_acknowledged_tariff(
                baseline, acknowledged, merged, observed_baseline
            )
        self._acknowledged_tariff = (
            (copy.deepcopy(payload), copy.deepcopy(merged))
            if merged != payload
            else None
        )
        return merged

    @tracked_control("tariff", arguments=())
    async def async_update_tariff(
        self,
        *,
        billing: TariffBillingUpdate | dict[str, object] | None = None,
        rate_updates: (
            tuple[TariffRateUpdate | dict[str, object], ...]
            | list[TariffRateUpdate | dict[str, object]]
        ) = (),
        tariff_payload: dict[str, object] | None = None,
        purchase_tariff: dict[str, object] | None = None,
        buyback_tariff: dict[str, object] | None = None,
    ) -> dict[str, object]:
        """Serialize site writes, including readback and billing side effects."""

        async with self._write_lock:
            if not self._runtime_active():
                return {"tariff": None, "billing": None}
            return await self._async_update_tariff(
                billing=billing,
                rate_updates=rate_updates,
                tariff_payload=tariff_payload,
                purchase_tariff=purchase_tariff,
                buyback_tariff=buyback_tariff,
            )

    async def _async_update_tariff(
        self,
        *,
        billing: TariffBillingUpdate | dict[str, object] | None = None,
        rate_updates: (
            tuple[TariffRateUpdate | dict[str, object], ...]
            | list[TariffRateUpdate | dict[str, object]]
        ) = (),
        tariff_payload: dict[str, object] | None = None,
        purchase_tariff: dict[str, object] | None = None,
        buyback_tariff: dict[str, object] | None = None,
    ) -> dict[str, object]:
        """Update tariff billing details and/or existing rate values."""

        billing_update = TariffBillingUpdate.from_object(billing) if billing else None
        payload_update = (
            _validated_tariff_payload(tariff_payload)
            if tariff_payload is not None
            else None
        )
        purchase_update = (
            _validated_tariff_branch(purchase_tariff)
            if purchase_tariff is not None
            else None
        )
        buyback_update = (
            _validated_tariff_branch(buyback_tariff)
            if buyback_tariff is not None
            else None
        )
        parsed_rate_updates: list[TariffRateUpdate] = []
        seen_locators: set[tuple[tuple[str, object], ...]] = set()
        for update in rate_updates:
            parsed_update = TariffRateUpdate.from_object(update)
            if parsed_update is None:
                _raise_tariff_validation(
                    "tariff_rate_target_invalid",
                    message="Tariff rate target is invalid.",
                )
            locator_key = _locator_key(parsed_update.locator)
            if locator_key in seen_locators:
                _raise_tariff_validation(
                    "tariff_rate_target_duplicate",
                    message="Duplicate tariff rate targets are not allowed.",
                )
            seen_locators.add(locator_key)
            parsed_rate_updates.append(parsed_update)

        tariff_write_requested = any(
            (
                parsed_rate_updates,
                payload_update is not None,
                purchase_update is not None,
                buyback_update is not None,
            )
        )
        if billing_update is None and not tariff_write_requested:
            _raise_tariff_validation(
                "tariff_update_required",
                message="Provide billing details or at least one tariff rate update.",
            )

        coord = self.coordinator
        site_tariff = getattr(coord.client, "site_tariff", None)
        site_tariff_update = getattr(coord.client, "site_tariff_update", None)
        needs_current_tariff = tariff_write_requested
        if tariff_write_requested and not callable(site_tariff_update):
            _raise_tariff_validation(
                "tariff_rate_api_unavailable",
                message="Tariff write API is unavailable.",
            )
        if needs_current_tariff and not callable(site_tariff):
            _raise_tariff_validation(
                "tariff_rate_api_unavailable",
                message="Tariff write API is unavailable.",
            )
        site_tariff_billing_update = getattr(
            coord.client, "site_tariff_billing_update", None
        )
        if billing_update is not None and not callable(site_tariff_billing_update):
            _raise_tariff_validation(
                "tariff_billing_api_unavailable",
                message="Tariff billing write API is unavailable.",
            )

        runtime = getattr(coord, "control_updates", None)
        requested_values: dict[str, object] = {}
        if billing_update is not None:
            billing_snapshot = parse_tariff_billing(billing_update.payload)
            requested_values["billing"] = (
                dict(billing_snapshot.attributes) if billing_snapshot else None
            )
        if runtime:
            runtime.set_requested("tariff", requested_values)
        previous_rate_signature = self._rate_signature()
        tariff_result: dict[str, object] | None = None
        billing_result: dict[str, object] | None = None
        if tariff_write_requested:
            if not callable(site_tariff):  # pragma: no cover - narrowed above
                _raise_tariff_validation(
                    "tariff_rate_api_unavailable",
                    message="Tariff write API is unavailable.",
                )
            payload = await site_tariff()
            if not self._runtime_active():
                return {"tariff": None, "billing": None}
            if not isinstance(payload, dict):
                _raise_tariff_validation(
                    "tariff_rate_api_unavailable",
                    message="Tariff write API is unavailable.",
                )
            baseline = self._reconcile_acknowledged_tariff(payload)
            update_payload = (
                payload_update
                if payload_update is not None
                else copy.deepcopy(baseline)
            )
            if purchase_update is not None:
                update_payload["purchase"] = purchase_update
            if buyback_update is not None:
                update_payload["buyback"] = buyback_update
            located_updates: list[tuple[dict[str, object], str, str]] = []
            for update in parsed_rate_updates:
                rate = format_tariff_write_rate(update.rate)
                target, field = _locate_tariff_rate(update_payload, update.locator)
                located_updates.append((target, field, rate))
            for target, field, rate in located_updates:
                target[field] = rate
            if not callable(site_tariff_update):  # pragma: no cover - narrowed above
                _raise_tariff_validation(
                    "tariff_rate_api_unavailable",
                    message="Tariff write API is unavailable.",
                )
            # Retain only acknowledged writes. Failed/cancelled requests must
            # never become the baseline for a later edit.
            observed_baseline = copy.deepcopy(payload)
            requested_values["rates"] = tuple(
                (branch, spec.get("key"), spec.get("state"))
                for branch in ("purchase", "buyback")
                for spec in tariff_rate_sensor_specs(
                    parse_tariff_rate(update_payload, branch)
                )
            )
            if runtime:
                runtime.set_requested("tariff", requested_values)
            tariff_result = await site_tariff_update(update_payload)
            if not self._runtime_active():
                return {"tariff": tariff_result, "billing": None}
            self._acknowledged_tariff = (baseline, copy.deepcopy(update_payload))
            self._acknowledged_tariff_deadline = (
                monotonic() + TARIFF_WRITE_ACKNOWLEDGEMENT_TTL_S
            )
            self._acknowledged_history += (
                (
                    self._acknowledged_tariff_deadline,
                    baseline,
                    copy.deepcopy(update_payload),
                    observed_baseline,
                ),
            )

        if billing_update is not None:
            if not callable(
                site_tariff_billing_update
            ):  # pragma: no cover - narrowed above
                _raise_tariff_validation(
                    "tariff_billing_api_unavailable",
                    message="Tariff billing write API is unavailable.",
                )
            try:
                billing_result = await site_tariff_billing_update(
                    billing_update.payload
                )
            except (Exception, asyncio.CancelledError) as write_error:
                if tariff_write_requested:
                    self._last_write_partial = True
                    _LOGGER.warning(
                        "Tariff configuration was accepted but billing update did not complete"
                    )
                    try:
                        async with asyncio.timeout(
                            TARIFF_PARTIAL_WRITE_FOLLOWUP_TIMEOUT_S
                        ):
                            await self._async_finish_write(
                                previous_rate_signature,
                                tariff_write_requested=True,
                                schedule_reconciliation=not isinstance(
                                    write_error, asyncio.CancelledError
                                ),
                            )
                    except asyncio.CancelledError:
                        # Unload/cancellation must not enqueue new background work.
                        pass
                    except Exception:  # noqa: BLE001
                        # Cleanup is bounded and must never replace the original
                        # write failure or cancellation delivered to the caller.
                        if not isinstance(write_error, asyncio.CancelledError):
                            try:
                                self._schedule_post_write_reconciliation(
                                    previous_rate_signature
                                )
                            except Exception:  # noqa: BLE001
                                _LOGGER.debug(
                                    "Unable to schedule partial tariff write readback"
                                )
                raise

        self._last_write_partial = False
        await self._async_finish_write(
            previous_rate_signature, tariff_write_requested=tariff_write_requested
        )
        return {"tariff": tariff_result, "billing": billing_result}

    async def _async_finish_write(
        self,
        previous_rate_signature: tuple[tuple[object, ...], ...],
        *,
        tariff_write_requested: bool,
        schedule_reconciliation: bool = True,
    ) -> None:
        """Notify dependent services and publish authoritative readback only."""

        if not self._runtime_active():
            return
        coord = self.coordinator
        notifier = getattr(coord.client, "notify_tariff_change", None)
        if callable(notifier):
            try:
                await notifier()
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug(
                    "Tariff change notification failed for site %s: %s",
                    redact_site_id(coord.site_id),
                    redact_text(err, site_ids=(coord.site_id,)),
                )
        if not self._runtime_active():
            return
        await self.async_refresh(force=True)
        self._publish_tariff_update()
        if (
            schedule_reconciliation
            and tariff_write_requested
            and (
                self._acknowledged_tariff is not None
                or self._rate_signature() == previous_rate_signature
            )
        ):
            self._schedule_post_write_reconciliation(previous_rate_signature)

    def _has_stale_data(self) -> bool:
        """Return whether a prior tariff snapshot can stay visible."""

        coord = self.coordinator
        return (
            getattr(coord, "tariff_billing", None) is not None
            or getattr(coord, "tariff_import_rate", None) is not None
            or getattr(coord, "tariff_export_rate", None) is not None
        )

    def diagnostics(self) -> dict[str, object]:
        """Return tariff refresh diagnostics without raw tariff payloads."""

        coord = self.coordinator
        last_refresh_utc = getattr(coord, "tariff_last_refresh_utc", None)
        rates_last_refresh_utc = getattr(coord, "tariff_rates_last_refresh_utc", None)
        return {
            "last_write_partial": self._last_write_partial,
            "billing_available": getattr(coord, "tariff_billing", None) is not None,
            "import_rate_available": (
                getattr(coord, "tariff_import_rate", None) is not None
            ),
            "export_rate_available": (
                getattr(coord, "tariff_export_rate", None) is not None
            ),
            "last_refresh_utc": (
                last_refresh_utc.isoformat()
                if isinstance(last_refresh_utc, datetime)
                else None
            ),
            "rates_last_refresh_utc": (
                rates_last_refresh_utc.isoformat()
                if isinstance(rates_last_refresh_utc, datetime)
                else None
            ),
            "endpoint_family": _endpoint_family_diagnostics(
                coord, TARIFF_ENDPOINT_FAMILY
            ),
            "dated_rates_endpoint_family": _endpoint_family_diagnostics(
                coord, TARIFF_DATED_RATES_ENDPOINT_FAMILY
            ),
        }
