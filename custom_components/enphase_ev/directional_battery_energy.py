"""Validate directional lifetime energy and retain the published site history."""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone, tzinfo
from decimal import Context, Decimal
from fractions import Fraction
from hashlib import sha256
from sys import float_info
from types import MappingProxyType
from typing import Literal, NamedTuple, cast
from weakref import WeakValueDictionary

from homeassistant.const import EVENT_HOMEASSISTANT_FINAL_WRITE
from homeassistant.core import Event, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import async_get_platforms
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    CURRENT_POWER_STALE_AFTER_S,
    DAILY_ENERGY_BUCKET_MINUTES,
    DIRECTIONAL_BATTERY_ENERGY_FIELDS,
    DOMAIN,
    SITE_ENERGY_DEFAULT_INTERVAL_MIN,
)
from .power_validation import energy_advance_is_plausible, power_recovery_elapsed
from .runtime_data import EnphaseConfigEntry
from .serial_entity_metadata import site_sensor_unique_id
from .storage import AcknowledgedStore, async_finish_storage_operation

_FIELDS = tuple(DIRECTIONAL_BATTERY_ENERGY_FIELDS.values())
_AGGREGATE_PAIRS = {
    "charge": ("grid_battery", "solar_battery"),
    "discharge": ("battery_home", "battery_grid"),
}
SITE_ENERGY_SOURCE_FUTURE_SKEW_S = 60.0
# Retain the five-minute reports of a full local day, including a DST fold.
OBSERVED_POWER_REPORT_LIMIT = 300
_LOGGER = logging.getLogger(__name__)

type DirectionalBatterySource = tuple[date, str]
type _BatteryBucket = tuple[float | None, ...]
_PENDING_ENERGY_RESTORES = f"{DOMAIN}_directional_battery_energy_restores"
_STORE_LOCKS = f"{DOMAIN}_directional_battery_store_locks"
_ENERGY_AWAITING_FIRST_TOTAL = {"awaiting_first_total": True}
_POWER_AWAITING_FIRST_WINDOW = {"awaiting_first_window": True}
_MAX_PAIR_OFFSET_CHARS = len(str(round(float_info.max))) + 1
# Below this Wh value the float kWh conversion round-trips whole Wh safely.
_EXACT_RECORDER_WH_THRESHOLD = 2**50
# Cover the decimal range of finite source floats, including subnormals, plus
# the digits needed to sum even a full datetime range of daily buckets.
_SOURCE_WH_CONTEXT = Context(prec=650)


class VerifiedBatteryTotal(NamedTuple):
    """A published directional total and its original Enphase report clock."""

    value_kwh: float
    reported_at: datetime


type DirectionalTotalStatus = Literal["current", "held", "unknown", "missing"]


def directional_total_status(
    source: object,
    *,
    has_value: bool,
    has_previous: bool,
) -> DirectionalTotalStatus:
    """A missing flow never advances a verified total, even on a fresh report."""
    if source is None and not has_value:
        return "held" if has_previous else "unknown"
    now = dt_util.utcnow()
    if (
        isinstance(source, datetime)
        and source.tzinfo is not None
        and source <= now + timedelta(seconds=SITE_ENERGY_SOURCE_FUTURE_SKEW_S)
        and has_value
    ):
        return "current"
    return "missing"


def _has_unattributed_energy(
    aggregate_wh: float, left_wh: float, right_wh: float
) -> bool:
    """A nonzero direct counter cannot verify two inactive directions."""
    return aggregate_wh > 0 and left_wh == right_wh == 0


def _pairs_reconcile(aggregate_wh: float, left_wh: float, right_wh: float) -> bool:
    if not math.isfinite(aggregate_wh):
        return False
    # Observed daily attribution differed by up to 3.17%.
    # One Wh also accommodates rounding in small buckets.
    directional_wh = left_wh + right_wh
    if not math.isfinite(directional_wh):
        # Compare at half scale when two individually finite readings overflow.
        return (
            abs(aggregate_wh / 2 - (left_wh / 2 + right_wh / 2)) <= aggregate_wh * 0.025
        )
    tolerance = max(1.0, aggregate_wh * 0.05) if directional_wh else 1.0
    return abs(aggregate_wh - directional_wh) <= tolerance


def _recorded_wh(value: float) -> int | Fraction:
    """Measure the publication in Wh at the precision of its kWh state."""
    state = round(value / 1000.0, 3)
    if value >= _EXACT_RECORDER_WH_THRESHOLD:
        # Account for the exact published float as resolution approaches 1 Wh.
        return Fraction(state) * 1000
    return round(state * 1000.0)


def _published_wh(raw_wh: float) -> float:
    """Normalize a direction to its current representable sensor reading."""
    if raw_wh >= _EXACT_RECORDER_WH_THRESHOLD:
        return float(raw_wh)
    return float(_recorded_wh(raw_wh))


def directional_battery_store(
    hass: HomeAssistant, site_id: str, *, for_power: bool = False
) -> Store[dict[str, object]]:
    """Retain the cumulative baseline or power checkpoint across same-site re-adds."""
    site_key = sha256(site_id.encode()).hexdigest()
    feature = "power" if for_power else "energy"
    key = f"{DOMAIN}.directional_battery_{feature}.{site_key}"
    if for_power:
        return _DirectionalBatteryPowerStore(hass, key)
    return _DirectionalBatteryEnergyStore(hass, key)


def _directional_battery_store_lock(hass: HomeAssistant, key: str) -> asyncio.Lock:
    locks: WeakValueDictionary[str, asyncio.Lock] = hass.data.setdefault(
        _STORE_LOCKS, WeakValueDictionary()
    )
    lock = locks.get(key) or asyncio.Lock()
    locks[key] = lock
    return lock


class _DirectionalBatteryPowerStore(AcknowledgedStore):
    """Share checkpoint transactions between runtimes for the same site."""

    def __init__(self, hass: HomeAssistant, key: str) -> None:
        super().__init__(hass, 1, key, private=True)
        self.checkpoint_lock = _directional_battery_store_lock(hass, key)


@dataclass(frozen=True, slots=True)
class _PendingEnergyRestore:
    record: dict[str, object] | None
    unsubscribe: Callable[[], None]


async def _async_write_energy_record(
    store: Store[dict[str, object]], record: dict[str, object] | None
) -> None:
    if record is None:
        await store.async_remove()
    else:
        await store.async_save(record)


class _DirectionalBatteryEnergyStore(AcknowledgedStore):
    """Let a replacement runtime recover the baseline during a storage failure."""

    def __init__(self, hass: HomeAssistant, key: str) -> None:
        super().__init__(hass, 1, key, private=True)
        self._pending_restores: dict[str, _PendingEnergyRestore] = hass.data.setdefault(
            _PENDING_ENERGY_RESTORES, {}
        )
        self._operation_lock = _directional_battery_store_lock(hass, key)

    @property
    def restore_pending(self) -> bool:
        return self.key in self._pending_restores

    def retain_baseline(self, record: dict[str, object] | None) -> None:
        previous = self._pending_restores.get(self.key)
        unsubscribe = (
            previous.unsubscribe
            if previous is not None
            else self.hass.bus.async_listen(
                EVENT_HOMEASSISTANT_FINAL_WRITE, self._async_restore_before_shutdown
            )
        )
        self._pending_restores[self.key] = _PendingEnergyRestore(record, unsubscribe)

    async def _async_restore_before_shutdown(self, _event: Event) -> None:
        # A reloaded runtime has its own Store instance for the same path.
        async with self._operation_lock:
            if (pending := self._pending_restores.get(self.key)) is not None:
                try:
                    await self._async_commit(pending.record)
                except (HomeAssistantError, OSError):
                    _LOGGER.warning(
                        "Unable to restore directional battery energy history before shutdown"
                    )

    async def _async_commit(self, record: dict[str, object] | None) -> None:
        pending = self._pending_restores.get(self.key)
        if record is None:
            await super().async_remove()
        else:
            await super().async_save(record)
        if pending is not None and self._pending_restores.get(self.key) is pending:
            del self._pending_restores[self.key]
            pending.unsubscribe()

    async def async_load(self) -> dict[str, object] | None:
        if self.restore_pending:
            return self._pending_restores[self.key].record
        return cast(dict[str, object] | None, await super().async_load())

    async def async_save(self, data: dict[str, object]) -> None:
        async with self._operation_lock:
            await self._async_commit(data)

    async def async_remove(self) -> None:
        async with self._operation_lock:
            await self._async_commit(None)


def has_directional_battery_entities(
    hass: HomeAssistant,
    site_id: str,
    keys: Iterable[str] = DIRECTIONAL_BATTERY_ENERGY_FIELDS,
) -> bool:
    """Check if this site already has directional entity IDs to protect."""
    registry = er.async_get(hass)
    get_entity_id = getattr(registry, "async_get_entity_id", None)
    deleted = getattr(registry, "deleted_entities", None)
    for flow in keys:
        unique_id = site_sensor_unique_id(site_id, flow)
        if (
            callable(get_entity_id)
            and get_entity_id("sensor", DOMAIN, unique_id) is not None
        ) or (
            isinstance(deleted, Mapping) and ("sensor", DOMAIN, unique_id) in deleted
        ):
            return True
    return False


def directional_battery_entities_loaded(
    hass: HomeAssistant, entry: EnphaseConfigEntry, site_id: str
) -> bool:
    """Check whether the enabled sensors can receive a state after a failed unload."""
    unique_ids = {
        site_sensor_unique_id(site_id, flow)
        for flow in DIRECTIONAL_BATTERY_ENERGY_FIELDS
    }
    enabled_ids = {
        entity.entity_id
        for entity in er.async_entries_for_config_entry(
            er.async_get(hass), entry.entry_id
        )
        if entity.domain == "sensor"
        and entity.unique_id in unique_ids
        and not entity.disabled
    }
    return bool(enabled_ids) and any(
        platform.config_entry is entry and enabled_ids <= platform.entities.keys()
        for platform in async_get_platforms(hass, DOMAIN)
    )


@dataclass(frozen=True, slots=True)
class _BatteryHistory:
    start: date
    timezone: str
    reported_at: datetime
    size: int
    closed: dict[str, float]
    raw_totals: dict[str, float]
    closed_buckets: tuple[_BatteryBucket, ...] = ()
    untrusted_power_pairs: frozenset[str] = frozenset()
    published_totals: dict[str, float] | None = None
    first_covered_bucket: int | None = None
    closed_signature: str | None = None
    recorder_pair_offsets: dict[str, int] | None = None
    latest_power_wh: dict[str, float] | None = None
    daily_tracking: bool = False

    @property
    def source(self) -> DirectionalBatterySource:
        return self.start, self.timezone

    @property
    def recorder_totals(self) -> dict[str, float]:
        return self.published_totals or self.raw_totals

    @property
    def signature(self) -> str:
        """Identify the normalized scope, clock and counters of this report."""
        fields = (
            self.source,
            self.size,
            self.reported_at.isoformat(),
            tuple(self.closed[field] for field in _FIELDS),
            tuple(self.raw_totals[field] for field in _FIELDS),
        )
        return sha256(repr(fields).encode()).hexdigest()

    def as_dict(self) -> dict[str, object]:
        data: dict[str, object] = {
            "start": self.start.isoformat(),
            "timezone": self.timezone,
            "reported_at": self.reported_at.isoformat(),
            "size": self.size,
            "closed": self.closed,
            # Keep the published totals in the original field. Older releases
            # can hold them or reject a reattribution they cannot represent.
            "totals": self.recorder_totals,
        }
        if self.daily_tracking:
            data["daily_tracking"] = True
        if self.published_totals is not None:
            data["raw_totals"] = self.raw_totals
        if self.first_covered_bucket is not None:
            data["first_covered_bucket"] = self.first_covered_bucket
        if self.closed_signature is not None:
            data["closed_signature"] = self.closed_signature
        if self.untrusted_power_pairs:
            data["untrusted_power_pairs"] = sorted(self.untrusted_power_pairs)
        if self.recorder_pair_offsets is not None:
            # Home Assistant's JSON encoder only accepts 64-bit integers.
            data["recorder_pair_offsets"] = {
                pair: str(offset) for pair, offset in self.recorder_pair_offsets.items()
            }
        return data

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> _BatteryHistory | None:
        start = data.get("start")
        zone_name = data.get("timezone")
        raw_reported_at = data.get("reported_at")
        size = data.get("size")
        closed = data.get("closed")
        published_totals = data.get("totals")
        raw_totals = data.get("raw_totals", published_totals)
        first_covered_bucket = data.get("first_covered_bucket")
        closed_signature = data.get("closed_signature")
        raw_offsets = data.get("recorder_pair_offsets")
        daily_tracking = data.get("daily_tracking", False)
        untrusted_pairs = data.get("untrusted_power_pairs", [])
        if (
            not isinstance(daily_tracking, bool)
            or not isinstance(start, str)
            or (start_date := dt_util.parse_date(start)) is None
            or not isinstance(zone_name, str)
            or not zone_name
            or not isinstance(raw_reported_at, str)
            or type(size) is not int
            or size < 1
            or (
                first_covered_bucket is not None
                and (
                    type(first_covered_bucket) is not int
                    or not 0 <= first_covered_bucket < size
                )
            )
            or not isinstance(closed, dict)
            or not isinstance(raw_totals, dict)
            or not isinstance(published_totals, dict)
            or (
                raw_offsets is not None
                and (
                    not isinstance(raw_offsets, dict)
                    or raw_offsets.keys() != _AGGREGATE_PAIRS.keys()
                    or any(
                        not isinstance(value, str)
                        or not 1 <= len(value) <= _MAX_PAIR_OFFSET_CHARS
                        for value in raw_offsets.values()
                    )
                )
            )
            or (
                closed_signature is not None
                and (
                    not isinstance(closed_signature, str) or len(closed_signature) != 64
                )
            )
            or not isinstance(untrusted_pairs, list)
            or any(
                not isinstance(key, str) or key not in _AGGREGATE_PAIRS
                for key in untrusted_pairs
            )
        ):
            return None
        try:
            reported_at = datetime.fromisoformat(raw_reported_at)
            recorder_pair_offsets = (
                {pair: int(offset) for pair, offset in raw_offsets.items()}
                if raw_offsets is not None
                else None
            )
        except ValueError:
            return None
        if reported_at.tzinfo is None or reported_at > dt_util.utcnow() + timedelta(
            seconds=SITE_ENERGY_SOURCE_FUTURE_SKEW_S
        ):
            return None
        for field in _FIELDS:
            closed_value = closed.get(field)
            total_value = raw_totals.get(field)
            published_value = published_totals.get(field)
            if (
                not isinstance(closed_value, int | float)
                or not isinstance(total_value, int | float)
                or not isinstance(published_value, int | float)
                or isinstance(closed_value, bool)
                or isinstance(total_value, bool)
                or isinstance(published_value, bool)
                or not 0 <= closed_value <= total_value <= float_info.max
                or not 0 <= published_value <= float_info.max
            ):
                return None
        if recorder_pair_offsets is None:
            for left, right in _AGGREGATE_PAIRS.values():
                raw_pair = float(raw_totals[left]) + float(raw_totals[right])
                published_pair = float(published_totals[left]) + float(
                    published_totals[right]
                )
                if not (
                    math.isfinite(raw_pair)
                    and math.isfinite(published_pair)
                    and raw_pair - published_pair <= math.ulp(raw_pair)
                ):
                    return None
        return cls(
            start_date,
            zone_name,
            reported_at,
            size,
            {key: closed[key] for key in _FIELDS},
            {key: raw_totals[key] for key in _FIELDS},
            untrusted_power_pairs=frozenset(untrusted_pairs),
            published_totals=(
                {key: published_totals[key] for key in _FIELDS}
                if published_totals != raw_totals
                else None
            ),
            first_covered_bucket=first_covered_bucket,
            closed_signature=closed_signature,
            recorder_pair_offsets=recorder_pair_offsets,
            daily_tracking=daily_tracking,
        )


def _recorder_history(
    history: _BatteryHistory,
    previous: _BatteryHistory | None,
    rounded_pairs: dict[str, int],
) -> _BatteryHistory:
    baseline = previous or history
    published = {
        field: _published_wh(value) for field, value in baseline.recorder_totals.items()
    }
    counted = {field: _recorded_wh(value) for field, value in published.items()}
    offsets = baseline.recorder_pair_offsets
    if offsets is None:
        # Keep the initial difference between independently rounded sensor
        # states and the rounded pair total across refreshes and reloads.
        offsets = {}
        for pair, (left, right) in _AGGREGATE_PAIRS.items():
            rounded_baseline = rounded_pairs[pair]
            if previous is not None:
                left_wh, right_wh = (
                    previous.raw_totals[left],
                    previous.raw_totals[right],
                )
                pair_wh = _SOURCE_WH_CONTEXT.add(
                    Decimal(str(left_wh)), Decimal(str(right_wh))
                )
                if previous.size > 1:
                    # Older checkpoints summed binary floats across days.
                    # Resolve an uncertain rounding boundary toward the old
                    # baseline so migration cannot add phantom energy.
                    ulp = math.ulp(float(left_wh) + float(right_wh))
                    pair_wh = _SOURCE_WH_CONTEXT.add(
                        pair_wh,
                        _SOURCE_WH_CONTEXT.multiply(
                            Decimal(ulp), Decimal(previous.size + 1)
                        ),
                    )
                rounded_baseline = round(pair_wh)
            offsets[pair] = (
                math.floor(counted[left] + counted[right]) - rounded_baseline
            )
    if previous is not None and history.reported_at > previous.reported_at:
        raw = history.raw_totals
        for pair, (left, right) in _AGGREGATE_PAIRS.items():
            remaining = max(
                0,
                rounded_pairs[pair] + offsets[pair] - counted[left] - counted[right],
            )
            for field in (left, right):
                current = counted[field]
                target = _published_wh(raw[field])
                target_recorded = _recorded_wh(target)
                limit = min(target_recorded, current + remaining)
                if limit <= current:
                    continue
                if limit == target_recorded:
                    candidate = target
                elif limit < _EXACT_RECORDER_WH_THRESHOLD:
                    candidate = float(math.floor(limit))
                else:
                    candidate = float(min(limit, target))
                # Converting a budget to a Wh float can round it up past the
                # limit. Step down at the precision of the stored value.
                while candidate > published[field] and _recorded_wh(candidate) > limit:
                    candidate = math.nextafter(candidate, 0.0)
                if candidate > published[field]:
                    remaining -= _recorded_wh(candidate) - current
                    published[field] = candidate
    return replace(
        history,
        published_totals=published if published != history.raw_totals else None,
        recorder_pair_offsets=offsets,
    )


@dataclass(slots=True)
class _PreviousEnergyBucket:
    """Totals on both sides of the previous report's partial bucket."""

    before: dict[str, float]
    after: dict[str, float]
    previous_days_missing: bool


@dataclass(frozen=True, slots=True)
class DirectionalBatteryIssue:
    """A validation failure scoped to one report, without raw telemetry."""

    reason: Literal[
        "awaiting_history_confirmation",
        "awaiting_counter_recovery",
        "awaiting_new_report",
        "checkpoint_replay",
        "boolean_counter",
        "day_count_mismatch",
        "extra_aggregate_days",
        "invalid_power_counter",
        "invalid_payload",
        "future_report",
        "regressed_report",
        "invalid_report_date",
        "invalid_start_date",
        "lifetime_mismatch",
        "lost_coverage",
        "missing_aggregate",
        "missing_directional_data",
        "missing_directional_series",
        "no_verified_activity",
        "nonfinite_totals",
        "pair_mismatch",
        "power_outlier",
        "same_clock_revision",
        "source_changed",
        "stale_report",
        "energy_history_unavailable",
        "energy_checkpoint_save_failed",
        "power_checkpoint_save_failed",
        "power_checkpoint_unavailable",
        "timezone_unavailable",
        "unconfirmed_power_history",
        "unsupported_interval",
        "unverified_legacy_history",
        "update_pending",
        "window_mismatch",
    ]
    field: str | None = None
    day: date | None = None
    historical: bool = False

    def as_dict(self) -> dict[str, str]:
        result: dict[str, str] = {"reason": self.reason}
        if self.field:
            result["field"] = self.field
        if self.day:
            result["day"] = self.day.isoformat()
        return result


@dataclass(frozen=True, slots=True)
class _DailyBatteryReport:
    """Normalized facts shared by the energy and power continuity policies."""

    size: int
    count: int
    totals: dict[str, float]
    closed_totals: dict[str, float]
    closed_buckets: list[_BatteryBucket]
    latest_wh: dict[str, float]
    first_active: int | None
    last_incomplete: int
    boolean_issue: DirectionalBatteryIssue | None
    history_issue: DirectionalBatteryIssue | None
    recorder_pairs_wh: dict[str, int] | None
    previous_energy_bucket: _PreviousEnergyBucket | None
    verified_rollover_days: list[dict[str, float]]

    def for_daily_tracking(
        self, previous: _BatteryHistory | None
    ) -> _DailyBatteryReport | None:
        """Keep repaired history out of Recorder once a closed day is missing."""
        if previous is None:
            baseline = dict.fromkeys(_FIELDS, 0.0)
        elif previous.size < self.size and self.previous_energy_bucket is None:
            # Carry the last partial reading if its final reading is missing.
            baseline = previous.raw_totals
        else:
            baseline = previous.closed

        # Use only verified days from the last open day onward. Adding source
        # Wh before rounding avoids losing a small day to a large prefix.
        closed = {field: Decimal(str(value)) for field, value in baseline.items()}
        for day in self.verified_rollover_days:
            for field, value in day.items():
                closed[field] = _SOURCE_WH_CONTEXT.add(
                    closed[field], Decimal(str(value))
                )
        exact = {
            field: _SOURCE_WH_CONTEXT.add(
                closed[field], Decimal(str(self.latest_wh[field]))
            )
            for field in _FIELDS
        }
        totals = {field: float(value) for field, value in exact.items()}
        if not all(math.isfinite(value) for value in totals.values()):
            return None
        return replace(
            self,
            totals=totals,
            closed_totals={field: float(value) for field, value in closed.items()},
            recorder_pairs_wh={
                key: round(_SOURCE_WH_CONTEXT.add(exact[left], exact[right]))
                for key, (left, right) in _AGGREGATE_PAIRS.items()
            },
        )

    def matches_energy(self, previous: _BatteryHistory) -> bool:
        """Compare energy sums independently of redistribution across closed days."""
        return (
            self.totals == previous.raw_totals and self.closed_totals == previous.closed
        )


@dataclass(frozen=True, slots=True)
class _EnergySaveCheckpoint:
    history: _BatteryHistory | None
    record: dict[str, object] | None


@dataclass(frozen=True, slots=True)
class DirectionalBatteryPairReference:
    """Trusted raw counters and recovery limits for one battery flow pair."""

    reported_at: datetime
    wh: Mapping[str, float]
    held: bool = False
    max_elapsed_seconds: float | None = None
    aggregate_floor_wh: float | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "wh", MappingProxyType(dict(self.wh)))


@dataclass(frozen=True, slots=True)
class DirectionalBatteryPowerReport:
    """Current partial-day raw counters, lifetime totals, and source clock."""

    source: DirectionalBatterySource
    reported_at: datetime
    bucket_count: int
    wh: Mapping[str, float]
    lifetime_wh: Mapping[str, float]

    @property
    def scope(self) -> tuple[DirectionalBatterySource, int]:
        return self.source, self.bucket_count

    def baseline_record(self) -> dict[str, object]:
        """Encode the source counters used as the start of a power window."""
        return {"reported_at": self.reported_at.isoformat(), "wh": dict(self.wh)}


@dataclass(frozen=True, slots=True)
class DirectionalBatteryObservation:
    """Validated totals or a closed revision awaiting a confirming report."""

    totals: dict[str, tuple[float, int]]
    closed_revision: DirectionalBatteryPowerReport | None = None
    issue: DirectionalBatteryIssue | None = None

    @classmethod
    def reject_report(
        cls, issue: DirectionalBatteryIssue
    ) -> tuple[DirectionalBatteryObservation, DirectionalBatteryObservation]:
        """Reject both energy and power when the shared report is invalid."""
        return cls({}, issue=issue), cls({}, issue=issue)


@dataclass(frozen=True, slots=True)
class DirectionalBatteryRecovery:
    """The latest source cursor and each independently trusted pair."""

    source: DirectionalBatterySource
    reported_at: datetime
    bucket_count: int
    pairs: Mapping[str, DirectionalBatteryPairReference]
    observed_signatures: tuple[str, ...] = ()
    cumulative_signature: str | None = None
    untrusted_pairs: frozenset[str] = frozenset()
    lifetime_totals_wh: Mapping[str, float] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "pairs", MappingProxyType(dict(self.pairs)))


@dataclass(frozen=True, slots=True)
class DirectionalBatteryPowerReading:
    """Four readings whose source and calculation windows agree."""

    reported_at: datetime
    window_seconds: float
    watts: Mapping[str, int]

    def as_dict(self) -> dict[str, object]:
        return {
            "window_seconds": self.window_seconds,
            "watts": dict(self.watts),
        }

    @classmethod
    def from_dict(
        cls, raw: object, reported_at: datetime
    ) -> DirectionalBatteryPowerReading | None:
        if not isinstance(raw, dict):
            return None
        window = raw.get("window_seconds")
        watts = raw.get("watts")
        if (
            not isinstance(window, (int, float))
            or isinstance(window, bool)
            or not SITE_ENERGY_DEFAULT_INTERVAL_MIN * 60
            <= window
            < CURRENT_POWER_STALE_AFTER_S
            or not isinstance(watts, dict)
            or watts.keys() != set(_FIELDS)
            or any(
                type(value) is not int or not 0 <= value <= float_info.max
                for value in watts.values()
            )
        ):
            return None
        return cls(reported_at, window, MappingProxyType(dict(watts)))


@dataclass(frozen=True, slots=True)
class DirectionalBatteryPowerReadings:
    """The interval and rolling average from one accepted report."""

    interval: DirectionalBatteryPowerReading
    average: DirectionalBatteryPowerReading

    def as_dict(self) -> dict[str, object]:
        return {
            "reported_at": self.interval.reported_at.isoformat(),
            "interval": self.interval.as_dict(),
            "average": self.average.as_dict(),
        }

    @classmethod
    def from_dict(
        cls, raw: object, latest: datetime
    ) -> DirectionalBatteryPowerReadings | None:
        if not isinstance(raw, dict):
            return None
        reported_at = _checkpoint_time(raw.get("reported_at"))
        if (
            reported_at is None
            or reported_at > latest
            or not -SITE_ENERGY_SOURCE_FUTURE_SKEW_S
            <= (dt_util.utcnow() - reported_at).total_seconds()
            < CURRENT_POWER_STALE_AFTER_S
        ):
            return None
        interval = DirectionalBatteryPowerReading.from_dict(
            raw.get("interval"), reported_at
        )
        average = DirectionalBatteryPowerReading.from_dict(
            raw.get("average"), reported_at
        )
        if interval is None or average is None:
            return None
        return cls(interval, average)


@dataclass(frozen=True, slots=True)
class _PowerCheckpoint:
    """Source identity and trusted raw readings kept across a reload."""

    closed_signature: str | None
    closed_signature_size: int | None
    recovery: DirectionalBatteryRecovery
    readings: DirectionalBatteryPowerReadings | None = None
    baseline: DirectionalBatteryPowerReport | None = None

    def as_dict(self) -> dict[str, object]:
        start, zone_name = self.recovery.source
        return {
            "start": start.isoformat(),
            "timezone": zone_name,
            "reported_at": self.recovery.reported_at.isoformat(),
            "observed_signatures": list(self.recovery.observed_signatures),
            "cumulative_signature": self.recovery.cumulative_signature,
            "size": self.recovery.bucket_count,
            "closed_signature": self.closed_signature,
            "closed_signature_size": self.closed_signature_size,
            **(
                {
                    "readings": self.readings.as_dict(),
                    "baseline": (
                        self.baseline.baseline_record()
                        if self.baseline is not None
                        else None
                    ),
                }
                if self.readings is not None
                else {}
            ),
            "pairs": {
                key: {
                    "reported_at": pair.reported_at.isoformat(),
                    "wh": dict(pair.wh),
                    "held": pair.held,
                    "max_elapsed_seconds": pair.max_elapsed_seconds,
                    "aggregate_floor_wh": pair.aggregate_floor_wh,
                }
                for key, pair in self.recovery.pairs.items()
            },
        }

    @classmethod
    def from_dict(cls, data: object) -> _PowerCheckpoint | None:
        if not isinstance(data, dict):
            return None
        start = data.get("start")
        zone_name = data.get("timezone")
        size = data.get("size")
        signature = data.get("closed_signature")
        signature_size = data.get(
            "closed_signature_size", size if signature is not None else None
        )
        reported_at = _checkpoint_time(data.get("reported_at"))
        observed_signatures = data.get("observed_signatures", [])
        cumulative_signature = data.get("cumulative_signature")
        raw_pairs = data.get("pairs")
        if (
            not isinstance(start, str)
            or (start_date := dt_util.parse_date(start)) is None
            or not isinstance(zone_name, str)
            or not zone_name
            or type(size) is not int
            or size < 1
            or (
                signature is not None
                and (
                    not isinstance(signature, str)
                    or len(signature) != 64
                    or type(signature_size) is not int
                    or not 1 <= signature_size <= size
                )
            )
            or reported_at is None
            or not isinstance(observed_signatures, list)
            or len(observed_signatures) > OBSERVED_POWER_REPORT_LIMIT
            or any(
                not isinstance(item, str) or len(item) != 64
                for item in observed_signatures
            )
            or (
                cumulative_signature is not None
                and (
                    not isinstance(cumulative_signature, str)
                    or len(cumulative_signature) != 64
                )
            )
            or reported_at
            > dt_util.utcnow() + timedelta(seconds=SITE_ENERGY_SOURCE_FUTURE_SKEW_S)
            or not isinstance(raw_pairs, dict)
        ):
            return None
        pairs = {}
        for aggregate, fields in _AGGREGATE_PAIRS.items():
            raw = raw_pairs.get(aggregate)
            reference = _decode_pair_reference(raw, aggregate, fields, reported_at)
            if reference is None:
                return None
            pairs[aggregate] = reference
        recovery = DirectionalBatteryRecovery(
            (start_date, zone_name),
            reported_at,
            size,
            pairs,
            tuple(observed_signatures),
            cumulative_signature,
        )
        readings = DirectionalBatteryPowerReadings.from_dict(
            data.get("readings"), reported_at
        )
        return cls(
            signature,
            signature_size if signature is not None else None,
            recovery,
            readings,
            _decode_power_baseline(data.get("baseline"), recovery, readings),
        )


def _decode_power_baseline(
    raw: object,
    recovery: DirectionalBatteryRecovery,
    readings: DirectionalBatteryPowerReadings | None,
) -> DirectionalBatteryPowerReport | None:
    if readings is None or not isinstance(raw, dict):
        return None
    reported_at = readings.interval.reported_at
    wh = raw.get("wh")
    if (
        _checkpoint_time(raw.get("reported_at")) != reported_at
        or not isinstance(wh, dict)
        or wh.keys() != {*_FIELDS, *_AGGREGATE_PAIRS}
        or any(
            not isinstance(value, (int, float))
            or isinstance(value, bool)
            or not 0 <= value <= float_info.max
            for value in wh.values()
        )
    ):
        return None
    return DirectionalBatteryPowerReport(
        recovery.source,
        reported_at,
        recovery.bucket_count,
        MappingProxyType(dict(wh)),
        {},
    )


def _checkpoint_time(raw: object) -> datetime | None:
    if not isinstance(raw, str):
        return None
    try:
        result = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return result if result.tzinfo is not None else None


def _decode_pair_reference(
    raw: object, aggregate: str, fields: tuple[str, str], latest: datetime
) -> DirectionalBatteryPairReference | None:
    if not isinstance(raw, dict):
        return None
    reported_at = _checkpoint_time(raw.get("reported_at"))
    wh = raw.get("wh")
    held = raw.get("held")
    max_elapsed = raw.get("max_elapsed_seconds")
    aggregate_floor = raw.get("aggregate_floor_wh")
    if (
        reported_at is None
        or reported_at > latest
        or not isinstance(wh, dict)
        or not isinstance(held, bool)
        or (
            max_elapsed is not None
            and (
                not isinstance(max_elapsed, (int, float))
                or isinstance(max_elapsed, bool)
                or not 0 < max_elapsed <= float_info.max
            )
        )
        or (
            aggregate_floor is not None
            and (
                isinstance(aggregate_floor, bool)
                or not isinstance(aggregate_floor, int | float)
                or not 0 <= aggregate_floor <= float_info.max
            )
        )
    ):
        return None
    counters = {}
    for field in (*fields, aggregate) if aggregate in wh else fields:
        value = wh.get(field)
        if (
            not isinstance(value, (int, float))
            or isinstance(value, bool)
            or not 0 <= value <= float_info.max
        ):
            return None
        counters[field] = float(value)
    return DirectionalBatteryPairReference(
        reported_at, counters, held, max_elapsed, aggregate_floor
    )


def _closed_signature(buckets: Sequence[_BatteryBucket], size: int) -> str:
    closed = tuple(buckets[: size - 1])
    return sha256(repr(closed).encode()).hexdigest()


def _legacy_recovery(saved: _BatteryHistory) -> DirectionalBatteryRecovery:
    # The saved cumulative sums can round by a fraction of a raw Wh.
    counters = {
        field: max(
            0.0,
            saved.raw_totals[field]
            - saved.closed[field]
            - math.ulp(saved.raw_totals[field]),
        )
        for field in _FIELDS
    }
    return DirectionalBatteryRecovery(
        saved.source,
        saved.reported_at,
        saved.size,
        {
            aggregate: DirectionalBatteryPairReference(
                saved.reported_at, {field: counters[field] for field in fields}
            )
            for aggregate, fields in _AGGREGATE_PAIRS.items()
        },
        cumulative_signature=saved.signature,
        untrusted_pairs=saved.untrusted_power_pairs,
        lifetime_totals_wh=MappingProxyType(saved.raw_totals),
    )


def merge_power_recovery(
    power: DirectionalBatteryRecovery,
    cumulative: DirectionalBatteryRecovery,
) -> DirectionalBatteryRecovery:
    """Keep both trusted directional floors for the same source day."""
    if (power.source, power.bucket_count) != (
        cumulative.source,
        cumulative.bucket_count,
    ):
        return max(
            power,
            trusted_cumulative_recovery(cumulative),
            key=lambda recovery: recovery.reported_at,
        )
    pairs = dict(power.pairs)
    for aggregate, fields in _AGGREGATE_PAIRS.items():
        if aggregate in cumulative.untrusted_pairs:
            continue
        floor = cumulative.pairs[aggregate]
        previous = pairs.setdefault(aggregate, floor)
        if any(floor.wh[field] > previous.wh[field] for field in fields):
            assert cumulative.lifetime_totals_wh is not None
            elapsed = power_recovery_elapsed(
                (floor.reported_at - previous.reported_at).total_seconds(),
                previous.max_elapsed_seconds,
                SITE_ENERGY_DEFAULT_INTERVAL_MIN * 60,
            )
            if not all(
                energy_advance_is_plausible(
                    max(0, floor.wh[field] - previous.wh[field]),
                    elapsed,
                    cumulative.lifetime_totals_wh[field],
                )
                for field in fields
            ):
                pairs[aggregate] = replace(previous, max_elapsed_seconds=elapsed)
                continue
            # The merged floors may come from different reports. There is no
            # corresponding direct counter for this pair.
            pairs[aggregate] = replace(
                previous,
                reported_at=max(previous.reported_at, floor.reported_at),
                wh={
                    field: max(previous.wh[field], floor.wh[field]) for field in fields
                },
                aggregate_floor_wh=previous.wh.get(
                    aggregate, previous.aggregate_floor_wh
                ),
            )
    return replace(
        power,
        reported_at=max(power.reported_at, cumulative.reported_at),
        pairs=pairs,
        cumulative_signature=cumulative.cumulative_signature,
    )


def trusted_cumulative_recovery(
    cumulative: DirectionalBatteryRecovery,
) -> DirectionalBatteryRecovery:
    """Seed only the cumulative pairs that power has not rejected."""
    return replace(
        cumulative,
        pairs={
            name: reference
            for name, reference in cumulative.pairs.items()
            if name not in cumulative.untrusted_pairs
        },
    )


def _startup_recovery(
    power: DirectionalBatteryRecovery | None, saved: _BatteryHistory | None
) -> DirectionalBatteryRecovery | None:
    if saved is None:
        return power
    cumulative = _legacy_recovery(saved)
    if power is None:
        return trusted_cumulative_recovery(cumulative)
    if power is not None and power_observed_cumulative(power, cumulative):
        return replace(power, cumulative_signature=cumulative.cumulative_signature)
    return merge_power_recovery(power, cumulative)


def power_observed_cumulative(
    power: DirectionalBatteryRecovery, cumulative: DirectionalBatteryRecovery
) -> bool:
    """Check if power already evaluated the cumulative report's source window."""
    return (
        (power.source, power.bucket_count)
        == (cumulative.source, cumulative.bucket_count)
        and cumulative.cumulative_signature is not None
        and (
            cumulative.cumulative_signature == power.cumulative_signature
            or cumulative.cumulative_signature in power.observed_signatures
        )
    )


class DirectionalBatteryEnergy:
    """Accept only independently corroborated, continuous lifetime coverage."""

    def __init__(
        self,
        coerce_bucket: Callable[[object], float | None],
        store: Store[dict[str, object]] | None,
        *,
        enabled: bool,
        power_store: Store[dict[str, object]] | None = None,
        has_previous_entities: Callable[[], bool] | None = None,
        has_previous_power_entities: Callable[[], bool] | None = None,
        site_timezone: Callable[[], str | None] | None = None,
    ) -> None:
        self._coerce_bucket = coerce_bucket
        self._store = store
        self._power_store = power_store
        self._enabled = enabled
        self._has_previous_entities = has_previous_entities
        self._has_previous_power_entities = has_previous_power_entities
        self._site_timezone = site_timezone
        self._zone_name: str | None = "UTC" if site_timezone is None else None
        self._zone: tzinfo | None = timezone.utc if site_timezone is None else None
        self._loaded = store is None
        self._history_readable = store is None
        self._power_loaded = power_store is None
        self._power_checkpoint_lock = (
            power_store.checkpoint_lock
            if isinstance(power_store, _DirectionalBatteryPowerStore)
            else asyncio.Lock()
        )
        self._power_registration_requested = False
        self._power_registration_prepared = False
        self._history: _BatteryHistory | None = None
        self.restored_totals: Mapping[str, VerifiedBatteryTotal] = MappingProxyType({})
        self._saved_history: _BatteryHistory | None = None
        self._history_save_needs_retry = False
        self._stored_history_record: dict[str, object] | None = None
        self._saved_power_checkpoint: _PowerCheckpoint | None = None
        self._power_checkpoint_needs_migration = False
        self._power_recovery_at_load: DirectionalBatteryRecovery | None = None
        self._power_readings_at_load: DirectionalBatteryPowerReadings | None = None
        self._power_source_history: _BatteryHistory | None = None
        self._pending_power_source_history: _BatteryHistory | None = None
        self._load_warning_logged = False
        self._power_load_warning_logged = False
        self._power_registration_warning_logged = False

    def site_context_refresh_due(self) -> bool:
        """Retry once startup supplies site metadata after a lifetime read."""
        if not self._enabled or self._zone is not None or self._site_timezone is None:
            return False
        zone_name = self._site_timezone()
        return bool(zone_name and zone_name != self._zone_name)

    def _warn_load_once(self, message: str) -> None:
        if not self._load_warning_logged:
            _LOGGER.warning(message)
            self._load_warning_logged = True

    @property
    def energy_registration_ready(self) -> bool:
        """Require durable proof of a baseline or a first registration."""
        return self._stored_history_record is not None and self._loaded

    async def async_load(
        self,
        *,
        prepare_energy_registration: bool = False,
        prepare_power_registration: bool = False,
    ) -> tuple[DirectionalBatteryRecovery, DirectionalBatteryRecovery | None] | None:
        """Load both histories and return any cumulative floor discovered late."""
        async with self._power_checkpoint_lock:
            self._power_registration_requested |= prepare_power_registration
            recovery = await self._async_load()
            if (
                prepare_energy_registration
                and self._store is not None
                and self._loaded
                and self._stored_history_record is None
                and self._history is None
            ):
                # A new registry row alone must never look like a lost baseline
                # if Home Assistant restarts before the first usable report.
                marker: dict[str, object] = dict(_ENERGY_AWAITING_FIRST_TOTAL)
                try:
                    await self._store.async_save(marker)
                except (HomeAssistantError, OSError):
                    self._warn_load_once(
                        "Unable to prepare directional battery energy history"
                    )
                else:
                    self._stored_history_record = marker
            if (
                self._power_registration_requested
                and self.power_checkpoint_ready
                and self._power_store is not None
                and self._saved_power_checkpoint is None
                and not self._power_registration_prepared
            ):
                try:
                    await self._power_store.async_save(
                        dict(_POWER_AWAITING_FIRST_WINDOW)
                    )
                except (HomeAssistantError, OSError):
                    if not self._power_registration_warning_logged:
                        _LOGGER.warning(
                            "Unable to save the initial directional battery power checkpoint"
                        )
                        self._power_registration_warning_logged = True
                else:
                    self._power_registration_prepared = True
            return recovery

    async def _async_load(
        self,
    ) -> tuple[DirectionalBatteryRecovery, DirectionalBatteryRecovery | None] | None:
        if not self._enabled:
            return None
        if self._site_timezone is not None:
            zone_name = self._site_timezone()
            if zone_name != self._zone_name:
                self._zone = (
                    await dt_util.async_get_time_zone(zone_name) if zone_name else None
                )
                self._zone_name = zone_name
        had_history = self._loaded
        power_was_loaded = self._power_loaded
        if not self._loaded and self._store is not None:
            await self._async_load_history(self._store)
        if (
            self._history_readable
            and not self._power_loaded
            and self._power_store is not None
        ):
            await self._async_load_power_checkpoint(self._power_store)
        if not had_history and power_was_loaded and self._saved_history is not None:
            return _legacy_recovery(self._saved_history), self._power_recovery_at_load
        return None

    async def _async_load_history(self, store: Store[dict[str, object]]) -> None:
        try:
            saved = await store.async_load()
        except (HomeAssistantError, OSError, KeyError, TypeError, ValueError):
            self._history_readable = False
            self._warn_load_once("Unable to load directional battery energy history")
            return
        self._history_readable = True
        if isinstance(store, _DirectionalBatteryEnergyStore):
            self._history_save_needs_retry = store.restore_pending
        self._stored_history_record = saved if isinstance(saved, dict) else None
        if saved is not None:
            if not isinstance(saved, dict):
                self._warn_load_once("Invalid directional battery energy history")
                return
            if len(saved) == 1 and saved.get("awaiting_first_total") is True:
                self._loaded = True
                return
            history = _BatteryHistory.from_dict(saved)
            if history is None or not await self._saved_scope_is_valid(
                history.source,
                history.size,
                (history.reported_at,),
            ):
                self._warn_load_once("Invalid directional battery energy history")
                return
            self._history = history
            self.restored_totals = MappingProxyType(
                {
                    field: VerifiedBatteryTotal(
                        round(wh / 1000, 3), history.reported_at
                    )
                    for field, wh in history.recorder_totals.items()
                }
            )
        elif self._has_previous_entities is not None and self._has_previous_entities():
            # Core can also return None after renaming a corrupt storage file.
            # An existing entity may still have Recorder history to protect.
            self._warn_load_once(
                "Missing history for existing directional battery sensors"
            )
            return
        self._saved_history = self._history
        self._loaded = True

    async def _async_load_power_checkpoint(
        self, store: Store[dict[str, object]]
    ) -> None:
        try:
            saved = await store.async_load()
        except (HomeAssistantError, OSError, KeyError, TypeError, ValueError):
            self._warn_power_load_once(
                "Unable to load directional battery power checkpoint"
            )
            return
        if (
            isinstance(saved, dict)
            and len(saved) == 1
            and saved.get("awaiting_first_window") is True
        ):
            self._power_registration_prepared = self._power_loaded = True
            return
        checkpoint = await self._decode_power_checkpoint(saved)
        if saved is None and self._stored_history_record is not None:
            checkpoint = await self._decode_power_checkpoint(
                self._stored_history_record.get("power")
            )
            self._power_checkpoint_needs_migration = checkpoint is not None
        if (
            checkpoint is None
            and self._has_previous_power_entities is not None
            and self._has_previous_power_entities()
        ):
            self._warn_power_load_once(
                "Missing or invalid power checkpoint for existing directional battery power sensors"
            )
            return
        if saved is not None and checkpoint is None:
            self._warn_power_load_once("Invalid directional battery power checkpoint")
        self._saved_power_checkpoint = checkpoint
        if checkpoint is not None:
            self._power_recovery_at_load = checkpoint.recovery
            self._power_readings_at_load = checkpoint.readings
        self._power_loaded = True

    def take_restored_power_readings(self) -> DirectionalBatteryPowerReadings | None:
        """Consume the last accepted readings once after loading the checkpoint."""
        readings = self._power_readings_at_load
        self._power_readings_at_load = None
        return readings

    async def _decode_power_checkpoint(self, saved: object) -> _PowerCheckpoint | None:
        checkpoint = _PowerCheckpoint.from_dict(saved)
        if checkpoint is None:
            return None
        recovery = checkpoint.recovery
        if not await self._saved_scope_is_valid(
            recovery.source,
            recovery.bucket_count,
            (pair.reported_at for pair in recovery.pairs.values()),
        ):
            return None
        return checkpoint

    async def _saved_scope_is_valid(
        self,
        source: DirectionalBatterySource,
        bucket_count: int,
        report_times: Iterable[datetime],
    ) -> bool:
        start, zone_name = source
        zone = (
            self._zone
            if zone_name == self._zone_name
            else await dt_util.async_get_time_zone(zone_name)
        )
        if zone is None:
            return False
        try:
            return all(
                (reported_at.astimezone(zone).date() - start).days + 1 == bucket_count
                for reported_at in report_times
            )
        except OverflowError:
            return False

    def _warn_power_load_once(self, message: str) -> None:
        if not self._power_load_warning_logged:
            _LOGGER.warning(message)
            self._power_load_warning_logged = True

    async def async_save(self) -> bool:
        """Persist the cumulative baseline before publishing lifetime energy."""
        history = self._history
        if (
            self._store is None
            or history is None
            or (history == self._saved_history and not self._history_save_needs_retry)
        ):
            return True
        data = history.as_dict()
        # Preserve embedded checkpoints from older builds until a new power
        # checkpoint can be written, including while power is disabled.
        if (
            self._stored_history_record is not None
            and "power" in self._stored_history_record
        ):
            data["power"] = self._stored_history_record["power"]
        try:
            await self._store.async_save(data)
        except (HomeAssistantError, OSError):
            self._history = self._saved_history
            _LOGGER.warning("Unable to save directional battery energy history")
            return False
        self._saved_history = history
        self._stored_history_record = data
        self._history_save_needs_retry = False
        return True

    def energy_save_checkpoint(self) -> _EnergySaveCheckpoint:
        """Capture the energy baseline before evaluating a new report."""
        return _EnergySaveCheckpoint(self._history, self._stored_history_record)

    async def async_restore_energy_save(
        self, checkpoint: _EnergySaveCheckpoint
    ) -> None:
        """Restore the preceding baseline if this refresh cannot publish its write."""
        self._history = checkpoint.history
        if self._store is not None:
            self._saved_history = checkpoint.history
            self._stored_history_record = checkpoint.record
            self._history_save_needs_retry = True
            if isinstance(self._store, _DirectionalBatteryEnergyStore):
                self._store.retain_baseline(checkpoint.record)
            await async_finish_storage_operation(
                self._async_restore_energy_record(self._store, checkpoint.record)
            )

    async def _async_restore_energy_record(
        self, store: Store[dict[str, object]], record: dict[str, object] | None
    ) -> None:
        for _ in range(2):
            try:
                await _async_write_energy_record(store, record)
            except (HomeAssistantError, OSError):
                continue
            self._history_save_needs_retry = False
            return
        _LOGGER.warning(
            "Unable to restore unpublished directional battery energy history"
        )

    async def async_save_power(
        self,
        recovery: DirectionalBatteryRecovery,
        *,
        keep_saved_baseline: bool = False,
    ) -> bool:
        """Persist the power checkpoint before publishing a window."""
        if self._power_store is None:
            return True
        async with self._power_checkpoint_lock:
            return await self._async_save_power(
                self._power_store, recovery, keep_saved_baseline
            )

    async def _async_save_power(
        self,
        store: Store[dict[str, object]],
        recovery: DirectionalBatteryRecovery,
        keep_saved_baseline: bool,
    ) -> bool:
        previous = self._saved_power_checkpoint
        prior_recovery = (
            previous.recovery
            if previous is not None
            and (previous.recovery.source, previous.recovery.bucket_count)
            == (recovery.source, recovery.bucket_count)
            else None
        )
        if self._saved_history is not None:
            cumulative = _legacy_recovery(self._saved_history)
            if power_observed_cumulative(recovery, cumulative) or (
                prior_recovery is not None
                and power_observed_cumulative(prior_recovery, cumulative)
            ):
                recovery = replace(
                    recovery, cumulative_signature=cumulative.cumulative_signature
                )
        power_source = self._power_source_history
        signature = None
        signature_size = None
        if (
            power_source is not None
            and power_source.source == recovery.source
            and power_source.size >= recovery.bucket_count
        ):
            signature = _closed_signature(
                power_source.closed_buckets, recovery.bucket_count
            )
            signature_size = recovery.bucket_count
        elif (
            previous is not None
            and previous.recovery.source == recovery.source
            and previous.closed_signature_size is not None
            and previous.closed_signature_size <= recovery.bucket_count
        ):
            signature = previous.closed_signature
            signature_size = previous.closed_signature_size
        checkpoint = _PowerCheckpoint(
            signature,
            signature_size,
            recovery,
            previous.readings if previous is not None else None,
            (
                previous.baseline
                if keep_saved_baseline
                and prior_recovery is not None
                and previous is not None
                else None
            ),
        )
        if checkpoint != previous or self._power_checkpoint_needs_migration:
            try:
                await store.async_save(checkpoint.as_dict())
            except (HomeAssistantError, OSError):
                _LOGGER.warning("Unable to save directional battery power checkpoint")
                return False
            self._saved_power_checkpoint = checkpoint
            self._power_checkpoint_needs_migration = False
        return await self._async_remove_embedded_checkpoint()

    async def async_save_published_power(
        self,
        readings: DirectionalBatteryPowerReadings,
        baseline: DirectionalBatteryPowerReport | None,
    ) -> None:
        """Save display values only after the runtime has published them."""
        store = self._power_store
        if store is None:
            return
        async with self._power_checkpoint_lock:
            checkpoint = self._saved_power_checkpoint
            assert checkpoint is not None
            if checkpoint.readings == readings:
                return
            updated = replace(checkpoint, readings=readings, baseline=baseline)
            try:
                await store.async_save(updated.as_dict())
            except (HomeAssistantError, OSError):
                _LOGGER.warning(
                    "Unable to save published directional battery power readings"
                )
                return
            self._saved_power_checkpoint = updated

    async def _async_remove_embedded_checkpoint(self) -> bool:
        record = self._stored_history_record
        if self._store is None or record is None or "power" not in record:
            return True
        data = dict(record)
        del data["power"]
        try:
            await self._store.async_save(data)
        except (HomeAssistantError, OSError):
            _LOGGER.warning(
                "Unable to retire embedded directional battery power checkpoint"
            )
            return False
        self._stored_history_record = data
        return True

    def totals(
        self,
        payload: dict[str, object],
        start: date,
        reported_at: datetime,
        *,
        for_power: bool = False,
    ) -> dict[str, tuple[float, int]]:
        """Return all four cumulative Wh totals only for a coherent observation."""
        return self.observe(payload, start, reported_at, for_power=for_power).totals

    def observe(
        self,
        payload: dict[str, object],
        start: date,
        reported_at: datetime,
        *,
        for_power: bool,
    ) -> DirectionalBatteryObservation:
        """Validate the counters and identify a pending closed revision for power."""
        energy, power = self.observe_report(
            payload, start, reported_at, energy=not for_power, power=for_power
        )
        return power if for_power else energy

    def observe_report(
        self,
        payload: dict[str, object],
        start: date,
        reported_at: datetime,
        *,
        energy: bool,
        power: bool,
    ) -> tuple[DirectionalBatteryObservation, DirectionalBatteryObservation]:
        """Scan a report once, then apply each eligible continuity policy."""
        empty = DirectionalBatteryObservation({})
        zone, zone_name = self._zone, self._zone_name
        if not self._enabled or not (energy or power):
            return empty, empty
        if zone is None:
            return DirectionalBatteryObservation.reject_report(
                DirectionalBatteryIssue("timezone_unavailable")
            )
        assert zone_name is not None
        source = start, zone_name

        previous_energy = self._history
        previous_power = self._power_source_history
        energy_issue = (
            self._history_issue(previous_energy, source, reported_at)
            if energy
            else None
        )
        power_issue = (
            self._history_issue(previous_power, source, reported_at) if power else None
        )
        if energy and not self._loaded:
            energy_issue = DirectionalBatteryIssue("energy_history_unavailable")
        if power and not self._history_readable:
            power_issue = DirectionalBatteryIssue("energy_history_unavailable")
        elif power and not self._power_loaded:
            power_issue = DirectionalBatteryIssue("power_checkpoint_unavailable")
        energy = energy and energy_issue is None
        power = power and power_issue is None
        if not energy and not power:
            return DirectionalBatteryObservation(
                {}, issue=energy_issue
            ), DirectionalBatteryObservation({}, issue=power_issue)
        report = self._parse_daily_report(
            payload,
            start,
            reported_at,
            energy=energy,
            power=power,
            previous_energy=previous_energy if energy else None,
        )
        if isinstance(report, DirectionalBatteryIssue):
            return DirectionalBatteryObservation.reject_report(report)

        energy_observation = DirectionalBatteryObservation(
            {}, issue=energy_issue or report.history_issue
        )
        if energy and (
            report.history_issue is None
            or report.history_issue.reason != "nonfinite_totals"
        ):
            energy_observation = self._apply_report(
                report, source, reported_at, previous_energy, for_power=False
            )
        if power and previous_power is None:
            power_issue = self._startup_power_issue(report, source, reported_at)
        power_observation = DirectionalBatteryObservation(
            {}, issue=report.boolean_issue or power_issue
        )
        if power and power_observation.issue is None:
            power_observation = self._apply_report(
                report, source, reported_at, previous_power, for_power=True
            )
        return energy_observation, power_observation

    def _startup_power_issue(
        self,
        report: _DailyBatteryReport,
        source: DirectionalBatterySource,
        reported_at: datetime,
    ) -> DirectionalBatteryIssue | None:
        """Describe why the saved cursor cannot seed a new power window."""
        previous = self._saved_history
        checkpoint = self._saved_power_checkpoint
        if previous is not None and reported_at < previous.reported_at:
            return DirectionalBatteryIssue("regressed_report")
        if checkpoint is not None:
            recovery = checkpoint.recovery
            if reported_at < recovery.reported_at:
                return DirectionalBatteryIssue("regressed_report")
            if reported_at == recovery.reported_at:
                if source != recovery.source:
                    return DirectionalBatteryIssue("source_changed")
                if checkpoint.baseline is not None:
                    return DirectionalBatteryIssue(
                        "checkpoint_replay"
                        if self._matches_checkpoint(report, checkpoint)
                        else "same_clock_revision"
                    )
                return DirectionalBatteryIssue("awaiting_new_report")
        if previous is not None and reported_at == previous.reported_at:
            if source != previous.source:
                return DirectionalBatteryIssue("source_changed")
            if report.history_issue:
                return report.history_issue
            if not report.matches_energy(previous):
                return DirectionalBatteryIssue("same_clock_revision")
            return DirectionalBatteryIssue("awaiting_new_report")
        return None

    @staticmethod
    def _history_issue(
        previous: _BatteryHistory | None,
        source: DirectionalBatterySource,
        reported_at: datetime,
    ) -> DirectionalBatteryIssue | None:
        if previous is not None:
            if previous.source != source:
                return DirectionalBatteryIssue("source_changed")
            if reported_at < previous.reported_at:
                return DirectionalBatteryIssue("regressed_report")
        return None

    def _apply_report(
        self,
        report: _DailyBatteryReport,
        source: DirectionalBatterySource,
        reported_at: datetime,
        previous: _BatteryHistory | None,
        *,
        for_power: bool,
    ) -> DirectionalBatteryObservation:
        history, issue = self._history_from_report(
            report, source, reported_at, previous, for_power=for_power
        )
        if history is None:
            return DirectionalBatteryObservation({}, issue=issue)
        if for_power:
            if not self._accept_power_source_history(history):
                if issue or history != self._pending_power_source_history:
                    return DirectionalBatteryObservation(
                        {},
                        issue=issue
                        or DirectionalBatteryIssue("unconfirmed_power_history"),
                    )
                assert history.latest_power_wh is not None
                return DirectionalBatteryObservation(
                    {},
                    issue=DirectionalBatteryIssue("awaiting_history_confirmation"),
                    closed_revision=DirectionalBatteryPowerReport(
                        history.source,
                        reported_at,
                        history.size,
                        history.latest_power_wh,
                        history.raw_totals,
                    ),
                )
        else:
            if (
                previous is not None
                and previous.untrusted_power_pairs
                and (history.source, history.size) == (previous.source, previous.size)
            ):
                # The same day's cumulative counter still includes the
                # rejected advance until power independently reevaluates it.
                history = replace(
                    history,
                    untrusted_power_pairs=(
                        history.untrusted_power_pairs | previous.untrusted_power_pairs
                    ),
                )
            self._history = history
        return DirectionalBatteryObservation(
            {
                field: (total, report.count)
                for field, total in history.recorder_totals.items()
            },
            issue=issue,
        )

    @property
    def power_registration_ready(self) -> bool:
        """Return whether adding registry rows can preserve restart protection."""
        return (
            self._power_store is None
            or self._power_registration_prepared
            or self._saved_power_checkpoint is not None
            or (
                self._has_previous_power_entities is not None
                and self._has_previous_power_entities()
            )
        )

    @property
    def power_checkpoint_retry_pending(self) -> bool:
        """Retry local checkpoint recovery even when cloud reads are paused."""
        return self._power_registration_requested and (
            not self.power_checkpoint_ready or not self.power_registration_ready
        )

    @property
    def power_checkpoint_ready(self) -> bool:
        """Return whether the stored power and cumulative references can be used."""
        return self._power_loaded and self._history_readable

    @property
    def power_source_context_ready(self) -> bool:
        # A transient read failure can still conceal a newer cumulative floor.
        # A successful read may establish that there is no usable floor.
        return self._enabled and self.power_checkpoint_ready and self._zone is not None

    @property
    def power_history_pending(self) -> bool:
        """Return whether a revision of closed history awaits power confirmation."""
        return self._pending_power_source_history is not None

    @property
    def pending_power_revision_at(self) -> datetime | None:
        pending = self._pending_power_source_history
        return pending.reported_at if pending is not None else None

    @property
    def power_source(self) -> DirectionalBatterySource:
        history = self._power_source_history
        assert history is not None
        return history.source

    @property
    def power_source_signature(self) -> str:
        history = self._power_source_history
        assert history is not None
        return history.signature

    def _accept_power_source_history(self, history: _BatteryHistory) -> bool:
        previous = self._power_source_history
        pending = self._pending_power_source_history
        if pending is not None and history.reported_at <= pending.reported_at:
            return False
        changed = False
        if previous is not None:
            changed = (
                history.closed_buckets[: len(previous.closed_buckets)]
                != previous.closed_buckets
            )
        elif (checkpoint := self._saved_power_checkpoint) is not None:
            saved = checkpoint.recovery
            changed = (
                saved.source == history.source
                and checkpoint.closed_signature_size is not None
                and _closed_signature(
                    history.closed_buckets, checkpoint.closed_signature_size
                )
                != checkpoint.closed_signature
            )
        if changed and (
            pending is None
            or history.closed_buckets[: len(pending.closed_buckets)]
            != pending.closed_buckets
        ):
            # A new version of closed history must persist at an advancing
            # cursor. Reject this report so no window spans the correction.
            self._pending_power_source_history = history
            return False
        self._power_source_history = history
        self._pending_power_source_history = None
        return True

    def power_startup_reference(self) -> DirectionalBatteryRecovery | None:
        """Return saved same-day counters to guard a reload during a dropout."""
        current = self._power_source_history
        assert current is not None
        checkpoint = self._saved_power_checkpoint
        recovery = (
            checkpoint.recovery
            if checkpoint is not None
            and checkpoint.recovery.source == current.source
            and checkpoint.recovery.bucket_count == current.size
            else None
        )
        saved = self._saved_history
        if saved is not None and (saved.source, saved.size) != (
            current.source,
            current.size,
        ):
            saved = None
        return _startup_recovery(recovery, saved)

    def power_restart_baseline(self) -> DirectionalBatteryPowerReport | None:
        """Return saved calculation inputs after checking the cumulative floor."""
        checkpoint = self._saved_power_checkpoint
        if checkpoint is None or checkpoint.baseline is None or not self._loaded:
            return None
        saved = self._saved_history
        if saved is not None:
            recovery = checkpoint.recovery
            if saved.reported_at > recovery.reported_at:
                return None
            if (saved.source, saved.size) == (recovery.source, recovery.bucket_count):
                if saved.untrusted_power_pairs or not power_observed_cumulative(
                    recovery, _legacy_recovery(saved)
                ):
                    return None
            elif saved.reported_at == recovery.reported_at:
                return None
        return checkpoint.baseline

    def power_report_matches_checkpoint(
        self, payload: dict[str, object], reported_at: datetime
    ) -> bool:
        """Distinguish an exact startup replay from a same-clock correction."""
        checkpoint = self._saved_power_checkpoint
        if checkpoint is None or checkpoint.baseline is None:
            return False
        recovery = checkpoint.recovery
        start, zone = recovery.source
        if (
            reported_at != recovery.reported_at
            or self.daily_report_start(payload) != start
            or self._zone_name != zone
        ):
            return False
        report = self._parse_daily_report(
            payload, start, reported_at, energy=False, power=True, previous_energy=None
        )
        return not isinstance(
            report, DirectionalBatteryIssue
        ) and self._matches_checkpoint(report, checkpoint)

    @staticmethod
    def _matches_checkpoint(
        report: _DailyBatteryReport, checkpoint: _PowerCheckpoint
    ) -> bool:
        recovery = checkpoint.recovery
        if (
            report.boolean_issue
            or report.size != recovery.bucket_count
            or report.size != checkpoint.closed_signature_size
            or _closed_signature(report.closed_buckets, report.size)
            != checkpoint.closed_signature
        ):
            return False
        return report.latest_wh == {
            field: value
            for pair in recovery.pairs.values()
            for field, value in pair.wh.items()
        }

    def daily_report_start(
        self, payload: dict[str, object]
    ) -> date | DirectionalBatteryIssue:
        """Identify supported daily reports for both live and replay validation."""
        raw_start = payload.get("start_date")
        interval = payload.get(
            "interval_minutes", payload.get("interval", DAILY_ENERGY_BUCKET_MINUTES)
        )
        if payload.get("update_pending"):
            return DirectionalBatteryIssue("update_pending")
        if self._coerce_bucket(interval) != DAILY_ENERGY_BUCKET_MINUTES:
            return DirectionalBatteryIssue("unsupported_interval")
        if (
            not isinstance(raw_start, str)
            or (start := dt_util.parse_date(raw_start)) is None
        ):
            return DirectionalBatteryIssue("invalid_start_date")
        return cast(date, start)

    def power_startup_for_rejected_report(self) -> DirectionalBatteryRecovery | None:
        """Retain the site clock on the last trusted source checkpoint."""
        checkpoint = self._saved_power_checkpoint
        return _startup_recovery(
            checkpoint.recovery if checkpoint is not None else None,
            self._saved_history,
        )

    def cumulative_power_floor(self) -> DirectionalBatteryRecovery:
        """Return the latest cumulative history after its publication is acknowledged."""
        assert self._history is not None
        return _legacy_recovery(self._history)

    def mark_untrusted_power_pairs(
        self,
        observed: DirectionalBatteryRecovery | None,
        rejected: frozenset[str],
    ) -> None:
        """Record rejections with cumulative energy before either write can fail."""
        history = self._history
        assert history is not None
        if self.power_history_pending:
            self._history = replace(
                history, untrusted_power_pairs=frozenset(_AGGREGATE_PAIRS)
            )
            return
        if observed is None or history.signature not in observed.observed_signatures:
            self._history = replace(
                history, untrusted_power_pairs=history.untrusted_power_pairs | rejected
            )
            return
        cumulative = _legacy_recovery(history)
        untrusted = frozenset(
            aggregate
            for aggregate, fields in _AGGREGATE_PAIRS.items()
            if observed.pairs[aggregate].reported_at < history.reported_at
            and any(
                cumulative.pairs[aggregate].wh[field]
                > observed.pairs[aggregate].wh[field]
                for field in fields
            )
        )
        self._history = replace(history, untrusted_power_pairs=untrusted)

    def _parse_daily_report(
        self,
        payload: dict[str, object],
        start: date,
        reported_at: datetime,
        *,
        energy: bool,
        power: bool,
        previous_energy: _BatteryHistory | None,
    ) -> _DailyBatteryReport | DirectionalBatteryIssue:
        zone = self._zone
        assert zone is not None
        try:
            today = reported_at.astimezone(zone).date()
        except OverflowError:
            return DirectionalBatteryIssue("invalid_report_date")
        size = (today - start).days + 1
        series: dict[str, list[object]] = {}
        for field in _FIELDS:
            values = payload.get(field)
            if not isinstance(values, list) or not values:
                return DirectionalBatteryIssue("missing_directional_series", field)
            if len(values) != size:
                return DirectionalBatteryIssue("day_count_mismatch", field)
            if self._coerce_bucket(values[-1]) is None:
                return DirectionalBatteryIssue("missing_directional_data", field, today)
            series[field] = values

        aggregates: dict[str, list[object]] = {}
        for key in _AGGREGATE_PAIRS:
            values = payload.get(key)
            if isinstance(values, list):
                if any(
                    self._coerce_bucket(value) is not None for value in values[size:]
                ):
                    return DirectionalBatteryIssue("extra_aggregate_days", key)
                aggregates[key] = values

        def day_values(
            channels: dict[str, list[object]], index: int
        ) -> dict[str, float]:
            return {
                field: sample
                for field, values in channels.items()
                if index < len(values)
                and (index == size - 1 or not isinstance(values[index], bool))
                and (sample := self._coerce_bucket(values[index])) is not None
            }

        # API normalization strips booleans. For direct callers, preserve the
        # energy-only zero convention but never count a flag as a positive Wh.
        boolean_issue = None
        for field, values in (series | aggregates).items():
            if len(values) >= size and isinstance(values[size - 1], bool):
                boolean_issue = DirectionalBatteryIssue("boolean_counter", field, today)
                if values[size - 1] is True:
                    return boolean_issue
        totals = dict.fromkeys(_FIELDS, 0.0)
        closed = totals.copy()
        closed_buckets: list[_BatteryBucket] = []
        direct_totals = dict.fromkeys(_AGGREGATE_PAIRS, 0.0)
        recorder_pairs = dict.fromkeys(_AGGREGATE_PAIRS, Decimal(0)) if energy else None
        history_issue: DirectionalBatteryIssue | None = None
        first_active: int | None = None
        last_incomplete = -1
        has_unreported_days = False
        count = 0
        previous_index = previous_energy.size - 1 if previous_energy else -1
        previous_bucket: _PreviousEnergyBucket | None = None
        verified_rollover_days: list[dict[str, float]] = []
        for index in range(size):
            if index == size - 1:
                closed = totals.copy()
            reported = day_values(series, index)
            direct = day_values(aggregates, index)
            if index < size - 1:
                closed_buckets.append(
                    tuple(reported.get(field) for field in _FIELDS)
                    + tuple(direct.get(field) for field in _AGGREGATE_PAIRS)
                )
            if not reported and first_active is None and not any(direct.values()):
                has_unreported_days = True
                last_incomplete = index
                continue
            if first_active is None and (
                any(reported.values()) or any(direct.values())
            ):
                first_active = index

            # Preserve every closed bucket in the revision fingerprint above.
            # A bad closed day invalidates lifetime sums. Today still has
            # to reconcile independently before either feature can use it.
            issue = None
            if len(reported) != len(_FIELDS):
                missing = next(field for field in _FIELDS if field not in reported)
                issue = DirectionalBatteryIssue("missing_directional_data", missing)
            else:
                for key, (left, right) in _AGGREGATE_PAIRS.items():
                    total = direct.get(key)
                    if total is None:
                        if first_active is not None or index == size - 1:
                            issue = DirectionalBatteryIssue("missing_aggregate", key)
                            break
                        last_incomplete = index
                    elif (
                        not total
                        and (reported[left] or reported[right])
                        or (
                            index < size - 1
                            and _has_unattributed_energy(
                                total, reported[left], reported[right]
                            )
                        )
                        or not _pairs_reconcile(total, reported[left], reported[right])
                    ):
                        issue = DirectionalBatteryIssue("pair_mismatch", key)
                        break
            if issue:
                issue = replace(issue, day=start + timedelta(days=index))
                if index == size - 1:
                    return issue
                history_issue = history_issue or issue
                continue

            count += 1
            if index == last_incomplete:
                # Leading zeros without both aggregates count as reported days,
                # but cannot replace a verified partial reading at rollover.
                continue

            for key, (left, right) in _AGGREGATE_PAIRS.items():
                total = direct.get(key)
                if not total:
                    continue
                left_wh, right_wh = reported[left], reported[right]
                direct_totals[key] += total
                if recorder_pairs is not None:
                    # Sum the source buckets in decimal so reattribution
                    # cannot move a binary float across a whole-Wh boundary.
                    recorder_pairs[key] = _SOURCE_WH_CONTEXT.add(
                        recorder_pairs[key],
                        _SOURCE_WH_CONTEXT.add(
                            Decimal(str(left_wh)), Decimal(str(right_wh))
                        ),
                    )
            if 0 <= previous_index <= index < size - 1:
                verified_rollover_days.append(reported)
            before = totals.copy() if index == previous_index else None
            for field, sample in reported.items():
                totals[field] += sample
            if before is not None:
                previous_bucket = _PreviousEnergyBucket(
                    before, totals.copy(), previous_days_missing=has_unreported_days
                )
        if not all(
            math.isfinite(total)
            for total in (*totals.values(), *direct_totals.values())
        ):
            history_issue = DirectionalBatteryIssue("nonfinite_totals")
        for key, (left, right) in _AGGREGATE_PAIRS.items():
            left_wh, right_wh = totals[left], totals[right]
            direct_total = direct_totals[key]
            if _has_unattributed_energy(
                direct_total, left_wh, right_wh
            ) or not _pairs_reconcile(direct_total, left_wh, right_wh):
                history_issue = history_issue or DirectionalBatteryIssue(
                    "lifetime_mismatch", key
                )
        return _DailyBatteryReport(
            size=size,
            count=count,
            totals=totals,
            closed_totals=closed,
            closed_buckets=closed_buckets,
            latest_wh={**reported, **direct},
            first_active=first_active,
            last_incomplete=last_incomplete,
            boolean_issue=boolean_issue if power else None,
            history_issue=(
                replace(history_issue, historical=True) if history_issue else None
            ),
            recorder_pairs_wh=(
                {key: round(total) for key, total in recorder_pairs.items()}
                if recorder_pairs is not None
                else None
            ),
            previous_energy_bucket=previous_bucket,
            verified_rollover_days=verified_rollover_days,
        )

    def _history_from_report(
        self,
        report: _DailyBatteryReport,
        source: DirectionalBatterySource,
        reported_at: datetime,
        previous: _BatteryHistory | None,
        *,
        for_power: bool,
    ) -> tuple[_BatteryHistory | None, DirectionalBatteryIssue | None]:
        issue = report.history_issue
        start, zone_name = source
        size = report.size
        totals = report.totals
        # An acknowledged reading proves support even when all positive
        # historical days subsequently fail reconciliation. It supplies no Wh.
        checkpoint = self._saved_power_checkpoint
        if (
            previous is None
            and not any(totals.values())
            and not (
                for_power
                and checkpoint is not None
                and checkpoint.readings is not None
                and checkpoint.recovery.source == source
            )
        ):
            issue = issue or DirectionalBatteryIssue("no_verified_activity")
            return None, issue

        previous_energy = None if for_power else previous
        required_from = previous.first_covered_bucket if previous is not None else None
        if previous_energy is not None and required_from is None:
            required_from = previous_energy.size - 1
            # Activity in closed history proves the previous day was covered.
            if required_from and any(previous_energy.closed.values()):
                required_from -= 1
        first_covered_bucket = report.first_active
        if required_from is not None:
            if report.last_incomplete >= required_from:
                issue = issue or DirectionalBatteryIssue(
                    "lost_coverage",
                    day=start + timedelta(days=report.last_incomplete),
                    historical=True,
                )
            first_active = (
                size if first_covered_bucket is None else first_covered_bucket
            )
            if required_from < first_active:
                first_covered_bucket = required_from

        untrusted_power_pairs: frozenset[str] = frozenset()
        previous_bucket = report.previous_energy_bucket
        closed_prefix_changed = (
            previous_energy is not None
            and previous_bucket is not None
            and previous_bucket.before != previous_energy.closed
        )
        # Legacy checkpoints retained sums without bucket coverage. Validate
        # their original prefix before switching to a daily baseline.
        if (
            previous_energy is not None
            and previous_energy.first_covered_bucket is None
            and any(previous_energy.closed.values())
            and (
                previous_bucket is None
                or (
                    closed_prefix_changed
                    and (previous_bucket.previous_days_missing or issue is not None)
                )
            )
        ):
            return None, DirectionalBatteryIssue("unverified_legacy_history")
        if previous_energy is not None and previous_bucket is not None:
            if closed_prefix_changed:
                untrusted_power_pairs = frozenset(_AGGREGATE_PAIRS)
            # Keep a downward reattribution out of power recovery until
            # power independently validates the direct counter.
            untrusted_power_pairs |= frozenset(
                aggregate
                for aggregate, fields in _AGGREGATE_PAIRS.items()
                if any(
                    previous_bucket.after[field] < previous_energy.raw_totals[field]
                    for field in fields
                )
            )

        daily_tracking = not for_power and (
            issue is not None or (previous is not None and previous.daily_tracking)
        )
        if daily_tracking:
            # The 1 Wh rounding tolerance cannot establish a measured zero
            # when today's direct counter reports activity.
            for key, (left, right) in _AGGREGATE_PAIRS.items():
                if _has_unattributed_energy(
                    report.latest_wh[key],
                    report.latest_wh[left],
                    report.latest_wh[right],
                ):
                    return None, DirectionalBatteryIssue(
                        "pair_mismatch", key, start + timedelta(days=size - 1)
                    )
            daily_report = report.for_daily_tracking(previous)
            if daily_report is None:
                return None, DirectionalBatteryIssue("nonfinite_totals")
            report = daily_report
            totals = report.totals
            first_covered_bucket = size - 1

        # Earlier verified activity qualifies an idle battery, but partial
        # lifetime sums must never relax the power outlier threshold.
        closed_totals = report.closed_totals
        if for_power and issue:
            totals = {field: report.latest_wh[field] for field in _FIELDS}
            closed_totals = dict.fromkeys(_FIELDS, 0.0)
        closed_buckets = report.closed_buckets
        closed_signature = (
            None if for_power else _closed_signature(closed_buckets, size)
        )
        if previous is not None and reported_at == previous.reported_at:
            if (
                for_power
                and (
                    totals != previous.raw_totals
                    or tuple(closed_buckets) != previous.closed_buckets
                )
            ) or (not for_power and not report.matches_energy(previous)):
                issue = DirectionalBatteryIssue("same_clock_revision")
                return None, issue
            # A redistribution with unchanged closed sums preserves Recorder
            # totals. Power requires the exact daily prefix for its window.
            first_covered_bucket = previous.first_covered_bucket
            closed_signature = previous.closed_signature
        elif not for_power:
            reference_signature = (
                previous_energy.closed_signature
                if previous_energy is not None
                else None
            )
            reference_size = (
                previous_energy.size if previous_energy is not None else None
            )
            # v5.6.0 energy checkpoints only retained sums. A power
            # checkpoint may still prove the closed prefix of the same site.
            checkpoint = self._saved_power_checkpoint
            if (
                reference_signature is None
                and checkpoint is not None
                and checkpoint.recovery.source == source
            ):
                reference_signature = checkpoint.closed_signature
                reference_size = checkpoint.closed_signature_size
            # A legacy prefix without a comparable fingerprint must be
            # observed and validated by power before it can seed recovery.
            unverifiable_closed_history = (
                previous_energy is not None
                and previous_energy.size > 1
                and (
                    reference_signature is None
                    or reference_size is None
                    or not previous_energy.size <= reference_size <= size
                )
            )
            if unverifiable_closed_history or (
                reference_signature is not None
                and reference_size is not None
                and reference_size <= size
                and (
                    closed_signature
                    if size == reference_size
                    else _closed_signature(closed_buckets, reference_size)
                )
                != reference_signature
            ):
                untrusted_power_pairs = frozenset(_AGGREGATE_PAIRS)
        history = _BatteryHistory(
            start,
            zone_name,
            reported_at,
            size,
            closed_totals,
            totals,
            tuple(closed_buckets) if for_power else (),
            untrusted_power_pairs=untrusted_power_pairs,
            first_covered_bucket=first_covered_bucket,
            closed_signature=closed_signature,
            latest_power_wh=report.latest_wh if for_power else None,
            daily_tracking=daily_tracking,
        )
        if not for_power:
            assert report.recorder_pairs_wh is not None
            history = _recorder_history(history, previous, report.recorder_pairs_wh)
        return history, issue
