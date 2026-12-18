"""Calculate one coherent power window for all four site battery directions."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
import math
from types import MappingProxyType
from typing import Literal, TypedDict

from .const import CLOUD_TELEMETRY_STALE_AFTER_S
from .directional_battery_energy import (
    _AGGREGATE_PAIRS,
    _FIELDS,
    _pairs_reconcile,
    OBSERVED_POWER_REPORT_LIMIT,
    DirectionalBatteryIssue,
    DirectionalBatteryPairReference,
    DirectionalBatteryPowerReading,
    DirectionalBatteryPowerReadings,
    DirectionalBatteryPowerReport,
    DirectionalBatteryRecovery,
    DirectionalBatterySource,
    merge_power_recovery,
    power_observed_cumulative,
    trusted_cumulative_recovery,
)
from .power_average import EnergyPowerAverage
from .power_validation import (
    ExtremePowerValidator,
    _energy_delta_to_power_w,
    energy_advance_is_plausible,
    power_recovery_elapsed,
    site_power_sample_is_plausible,
)

DIRECTIONAL_BATTERY_POWER_FIELDS = {
    "battery_power_from_grid": "grid_battery",
    "battery_power_from_solar": "solar_battery",
    "battery_power_to_home": "battery_home",
    "battery_power_to_grid": "battery_grid",
}


@dataclass(frozen=True, slots=True)
class DirectionalBatteryPowerSnapshot:
    """The last published state of the directional sensor group."""

    qualified: bool = False
    readings: DirectionalBatteryPowerReadings | None = None
    checkpoint_load_failed: bool = False
    checkpoint_save_failed: bool = False
    registration_ready: bool = False
    restored_readings: DirectionalBatteryPowerReadings | None = None

    @property
    def checkpoint_blocked(self) -> bool:
        return self.checkpoint_load_failed or self.checkpoint_save_failed

    @property
    def interval(self) -> DirectionalBatteryPowerReading | None:
        return self.readings.interval if self.readings is not None else None

    @property
    def average(self) -> DirectionalBatteryPowerReading | None:
        return self.readings.average if self.readings is not None else None


class _CounterRevision(TypedDict):
    reported_at_utc: str
    decreases_wh: dict[str, float]
    action: Literal["reset_window", "net_reallocation"]


class DirectionalBatteryPower:
    """Derive watts from fresh, independently reconciled source intervals."""

    def __init__(self, minimum_window_seconds: float) -> None:
        self._minimum_window_seconds = minimum_window_seconds
        self.last_revision: _CounterRevision | None = None
        self._corrected_pairs: set[str] = set()
        self._depressed_meters: set[str] = set()
        self._baseline: DirectionalBatteryPowerReport | None = None
        self._last_report: DirectionalBatteryPowerReport | None = None
        self._source_cursor: datetime | None = None
        self._observed_signatures: deque[str] = deque(
            maxlen=OBSERVED_POWER_REPORT_LIMIT
        )
        self._cumulative_signature: str | None = None
        self._recovery_scope: tuple[DirectionalBatterySource, int] | None = None
        self._recovery_references: dict[str, DirectionalBatteryPairReference] = {}
        self._validators = {field: ExtremePowerValidator() for field in _FIELDS}
        self._averages = {field: EnergyPowerAverage(wh_per_unit=1) for field in _FIELDS}
        self._next_readings: DirectionalBatteryPowerReadings | None = None
        self._retaining_for_revision = False
        self._revision_anchor: DirectionalBatteryPowerReport | None = None
        self._snapshot = DirectionalBatteryPowerSnapshot()

    @property
    def snapshot(self) -> DirectionalBatteryPowerSnapshot:
        return self._snapshot

    @property
    def qualified(self) -> bool:
        return self._snapshot.qualified

    @property
    def interval(self) -> DirectionalBatteryPowerReading | None:
        return self._snapshot.interval

    @property
    def average(self) -> DirectionalBatteryPowerReading | None:
        return self._snapshot.average

    @property
    def awaiting_first_report(self) -> bool:
        """Check whether a new cloud report has established local source history."""
        return self._last_report is None

    @property
    def display_baseline(self) -> DirectionalBatteryPowerReport | None:
        """Return the active calculation baseline when it belongs to the displayed group."""
        readings = self._snapshot.readings or self._snapshot.restored_readings
        baseline = self._baseline
        if (
            readings is not None
            and baseline is not None
            # A partial correction needs its validation history after restart.
            and not self._depressed_meters
            and not self._corrected_pairs
            and readings.interval.reported_at == baseline.reported_at
        ):
            return baseline
        return None

    def restore_readings(self, readings: DirectionalBatteryPowerReadings) -> None:
        """Keep the last accepted group visible while its cloud inputs warm up."""
        self._snapshot = replace(self._snapshot, restored_readings=readings)

    def set_checkpoint_load_status(
        self, *, failed: bool, registration_ready: bool
    ) -> None:
        """Record whether stored restart protection could be loaded."""
        self._snapshot = replace(
            self._snapshot,
            checkpoint_load_failed=failed,
            registration_ready=registration_ready,
        )

    def set_checkpoint_save_status(
        self, *, failed: bool, registration_ready: bool
    ) -> None:
        """Keep save failures visible until storage acknowledges a new write."""
        self._snapshot = replace(
            self._snapshot,
            checkpoint_save_failed=failed,
            registration_ready=registration_ready,
        )

    def invalidate(self) -> None:
        """Discard the window while retaining the source timestamp watermark."""
        self._reset_window()
        self._snapshot = replace(self._snapshot, readings=None)

    def publish(self, received_at: datetime) -> None:
        """Expose the staged window after the source checkpoint is acknowledged."""
        previous = self._snapshot.interval
        if (
            self._retaining_for_revision
            and previous is not None
            and (received_at - previous.reported_at).total_seconds()
            < CLOUD_TELEMETRY_STALE_AFTER_S
        ):
            return
        readings = self._next_readings
        self._snapshot = replace(
            self._snapshot,
            qualified=self._snapshot.qualified or readings is not None,
            readings=readings,
            restored_readings=(
                self._snapshot.restored_readings if readings is None else None
            ),
        )

    def source_clock_is_current(self, reported_at: datetime) -> bool:
        """Check the site clock before validating or updating source history."""
        return (
            self._source_cursor is None
            or reported_at > self._source_cursor
            or (
                reported_at == self._source_cursor
                and self._last_report is not None
                and self._last_report.reported_at == reported_at
            )
        )

    def reject_report(
        self,
        reported_at: datetime,
        startup: DirectionalBatteryRecovery | None = None,
        *,
        closed_revision: DirectionalBatteryPowerReport | None = None,
    ) -> None:
        """Break the calculation window without trusting the rejected counters."""
        retain = closed_revision is not None and self._can_retain_revision(
            closed_revision, self._last_report
        )
        self._reset_window(retain_for_revision=retain)
        if self._recovery_scope is None and startup is not None:
            self._restore_recovery(startup)
        if self._source_cursor is not None and reported_at <= self._source_cursor:
            return
        self._source_cursor = reported_at
        self._limit_recovery_elapsed(reported_at)

    def reconcile_cumulative_floor(
        self,
        cumulative: DirectionalBatteryRecovery,
        observed: DirectionalBatteryRecovery | None,
    ) -> None:
        """Rebase when cumulative energy supplies an unobserved trusted floor."""
        if observed is not None and power_observed_cumulative(observed, cumulative):
            return
        if self._recovery_scope is None or self._source_cursor is None:
            self._restore_recovery(
                trusted_cumulative_recovery(cumulative)
                if observed is None
                else merge_power_recovery(observed, cumulative)
            )
            return
        source, bucket_count = self._recovery_scope
        existing = DirectionalBatteryRecovery(
            source,
            self._source_cursor,
            bucket_count,
            self._recovery_references,
            tuple(self._observed_signatures),
            self._cumulative_signature,
        )
        if power_observed_cumulative(existing, cumulative):
            self._cumulative_signature = cumulative.cumulative_signature
            return
        recovery = merge_power_recovery(existing, cumulative)
        if recovery != existing:
            self._restore_recovery(recovery)
            if (
                replace(recovery, cumulative_signature=existing.cumulative_signature)
                != existing
            ):
                self.invalidate()

    def _restore_recovery(self, startup: DirectionalBatteryRecovery) -> None:
        self._recovery_references = dict(startup.pairs)
        self._recovery_scope = startup.source, startup.bucket_count
        self._observed_signatures = deque(
            startup.observed_signatures, maxlen=OBSERVED_POWER_REPORT_LIMIT
        )
        self._cumulative_signature = startup.cumulative_signature
        if self._source_cursor is None or self._source_cursor <= startup.reported_at:
            self._source_cursor = startup.reported_at
        else:
            self._limit_recovery_elapsed(self._source_cursor)

    def implausible_cumulative_pairs(
        self,
        cumulative: DirectionalBatteryRecovery,
    ) -> frozenset[str]:
        """Check a cumulative floor whose raw power report was unusable."""
        if self._recovery_scope != (cumulative.source, cumulative.bucket_count):
            return frozenset()
        totals = cumulative.lifetime_totals_wh
        assert totals is not None
        rejected = set()
        for aggregate, fields in _AGGREGATE_PAIRS.items():
            reference = self._recovery_references.get(aggregate)
            if reference is None:
                continue
            floor = cumulative.pairs[aggregate]
            elapsed = power_recovery_elapsed(
                (floor.reported_at - reference.reported_at).total_seconds(),
                reference.max_elapsed_seconds,
                self._minimum_window_seconds,
            )
            if not _counter_advances_are_plausible(
                {field: floor.wh[field] - reference.wh[field] for field in fields},
                elapsed,
                fields,
                totals,
            ):
                rejected.add(aggregate)
        return frozenset(rejected)

    def _limit_recovery_elapsed(self, reported_at: datetime) -> None:
        for aggregate, reference in self._recovery_references.items():
            elapsed = (reported_at - reference.reported_at).total_seconds()
            self._recovery_references[aggregate] = replace(
                reference,
                max_elapsed_seconds=power_recovery_elapsed(
                    elapsed, reference.max_elapsed_seconds, self._minimum_window_seconds
                ),
            )

    def _set_baseline(self, baseline: DirectionalBatteryPowerReport | None) -> None:
        """Remember meter drops across short reports and verified idle windows."""
        self._baseline = baseline
        self._depressed_meters = {
            key
            for key, reference in self._recovery_references.items()
            if baseline is not None and baseline.wh[key] < reference.wh.get(key, 0.0)
        }

    def _reset_window(
        self,
        *,
        retain_for_revision: bool = False,
        baseline: DirectionalBatteryPowerReport | None = None,
    ) -> None:
        self._set_baseline(baseline)
        self._corrected_pairs.clear()
        self._next_readings = None
        self._retaining_for_revision = retain_for_revision
        if not retain_for_revision:
            self._revision_anchor = None
        for field in _FIELDS:
            self._validators[field].clear()
            self._averages[field].clear()

    def observe(
        self,
        payload: dict[str, object],
        reported_at: datetime,
        received_at: datetime,
        totals: dict[str, tuple[float, int]],
        coerce_bucket: Callable[[object], float | None],
        *,
        source: DirectionalBatterySource,
        source_signature: str | None = None,
        startup: DirectionalBatteryRecovery | None = None,
        restart_baseline: DirectionalBatteryPowerReport | None = None,
    ) -> DirectionalBatteryIssue | None:
        """Use a daily payload accepted for power by the lifetime source validator."""
        wh: dict[str, float] = {}
        directional_buckets = payload[_FIELDS[0]]
        assert isinstance(directional_buckets, list)
        bucket_count = len(directional_buckets)
        # Direct aggregates can contain trailing nulls beyond the current day.
        for field in (*_FIELDS, *_AGGREGATE_PAIRS):
            buckets = payload.get(field)
            if (
                not isinstance(buckets, list)
                or len(buckets) < bucket_count
                or isinstance(raw := buckets[bucket_count - 1], bool)
                or (value := coerce_bucket(raw)) is None
            ):
                self.reject_report(reported_at, startup)
                return DirectionalBatteryIssue("invalid_power_counter", field)
            wh[field] = value
        return self._observe(
            DirectionalBatteryPowerReport(
                source,
                reported_at,
                bucket_count,
                wh,
                {field: total for field, (total, _count) in totals.items()},
            ),
            received_at,
            startup,
            source_signature,
            restart_baseline,
        )

    def _observe(
        self,
        report: DirectionalBatteryPowerReport,
        received_at: datetime,
        startup: DirectionalBatteryRecovery | None,
        source_signature: str | None,
        restart_baseline: DirectionalBatteryPowerReport | None,
    ) -> DirectionalBatteryIssue | None:
        scope = report.scope
        keep_revision = (
            self._retaining_for_revision
            and self._recovery_scope is not None
            and report.source == self._recovery_scope[0]
        )
        if startup is not None and self._recovery_scope != scope:
            self._reset_window(retain_for_revision=keep_revision)
            self._restore_recovery(startup)
        if (
            self._source_cursor is not None
            and report.reported_at <= self._source_cursor
        ):
            if report != self._last_report:
                self._reset_window()
                return DirectionalBatteryIssue("same_clock_revision")
            return None
        baseline = self._baseline
        previous = self._last_report or baseline
        if previous is None:
            # A trusted recovery checkpoint can explain a decrease even before
            # the first displayed window. It cannot by itself seed watts.
            previous = self._restored_previous(report, startup)
            if (
                previous is not None
                and restart_baseline is not None
                and restart_baseline.scope == scope
            ):
                baseline = restart_baseline
        self._source_cursor = report.reported_at
        self._last_report = report
        if self._recovery_scope is not None and scope != self._recovery_scope:
            self._recovery_references.clear()
            self._observed_signatures.clear()
            self._cumulative_signature = None
            self._reset_window(retain_for_revision=keep_revision)
            baseline = None
        self._recovery_scope = scope
        if source_signature is not None:
            self._observed_signatures.append(source_signature)
        decreases: dict[str, float] = {}
        if previous is not None and previous.scope == scope:
            decreases = {
                field: previous.wh[field] - value
                for field, value in report.wh.items()
                if value < previous.wh[field]
            }
        revised = bool(decreases)
        if revised:
            self.last_revision = {
                "reported_at_utc": report.reported_at.isoformat(),
                "decreases_wh": decreases,
                "action": "reset_window",
            }
        retain_for_revision = (
            self._retaining_for_revision or revised
        ) and self._can_retain_revision(report, previous)
        self._retaining_for_revision = retain_for_revision
        totals = report.lifetime_wh
        self._track_recovery(report, totals)
        day = report.source[0] + timedelta(days=report.bucket_count - 1)
        for aggregate, reference in self._recovery_references.items():
            if reference.held:
                self._reset_window(retain_for_revision=retain_for_revision)
                return DirectionalBatteryIssue(
                    "awaiting_counter_recovery", aggregate, day
                )
        if (
            baseline is None
            or (report.reported_at - baseline.reported_at).total_seconds()
            >= CLOUD_TELEMETRY_STALE_AFTER_S
            or (received_at - baseline.reported_at).total_seconds()
            >= CLOUD_TELEMETRY_STALE_AFTER_S
        ):
            self._reset_window(retain_for_revision=retain_for_revision, baseline=report)
            return None

        seconds = (report.reported_at - baseline.reported_at).total_seconds()
        corrected = {
            key
            for key, fields in _AGGREGATE_PAIRS.items()
            if any(field in decreases for field in (key, *fields))
        }
        self._corrected_pairs.update(corrected)
        deltas = _window_deltas(report, baseline, self._corrected_pairs)
        if self._corrected_pairs:
            assert previous is not None and self.last_revision is not None
            # Check a correction against its immediate predecessor as well
            # as the entire window, even if later growth masks the decrease.
            if (
                deltas is None
                or any(deltas[key] > 0 for key in self._depressed_meters)
                or (
                    corrected
                    and previous is not baseline
                    and _window_deltas(report, previous, corrected) is None
                )
            ):
                self.last_revision = {**self.last_revision, "action": "reset_window"}
                self._reset_window(
                    retain_for_revision=retain_for_revision, baseline=report
                )
                return None
            self.last_revision = {**self.last_revision, "action": "net_reallocation"}
        assert deltas is not None
        if seconds < self._minimum_window_seconds:
            self._baseline = baseline
            return None
        self._corrected_pairs.clear()
        watts: dict[str, int] = {}
        for aggregate, fields in _AGGREGATE_PAIRS.items():
            pair_watts = _pair_watts(deltas, seconds, aggregate, fields)
            if pair_watts is None:
                self._reset_window()
                return DirectionalBatteryIssue("window_mismatch", aggregate, day)
            watts.update(pair_watts)
        self._set_baseline(report)
        self._retaining_for_revision = False
        self._revision_anchor = None
        validation = {
            field: validator.evaluate(
                watts[field], sample_ts=report.reported_at.timestamp()
            )
            for field, validator in self._validators.items()
        }
        for field, result in validation.items():
            if not result.accepted or (
                not result.confirmed_extreme
                and not site_power_sample_is_plausible(
                    watts[field], deltas[field] / 1000.0, (totals[field] / 1000.0,)
                )
            ):
                self._next_readings = None
                for average in self._averages.values():
                    average.clear()
                return DirectionalBatteryIssue("power_outlier", field, day)

        for aggregate, fields in _AGGREGATE_PAIRS.items():
            # A quiet window below the trusted meter cannot lower its floor.
            if aggregate in self._depressed_meters:
                continue
            trusted = self._recovery_references[aggregate]
            confirmed = {
                field for field in fields if validation[field].confirmed_extreme
            }
            if confirmed or any(
                report.wh[field] < value for field, value in trusted.wh.items()
            ):
                self._recovery_references[aggregate] = _confirm_pair_revision(
                    trusted, report, totals, aggregate, fields, confirmed
                )
        interval = DirectionalBatteryPowerReading(
            report.reported_at, seconds, MappingProxyType(watts)
        )
        if any(result.confirmed_extreme for result in validation.values()):
            for average in self._averages.values():
                average.clear()
            self._next_readings = DirectionalBatteryPowerReadings(interval, interval)
            return None
        averaged_watts: dict[str, int] = {}
        window = seconds
        for field, average in self._averages.items():
            average.accumulate_verified_increment(
                baseline.reported_at.timestamp(),
                report.reported_at.timestamp(),
                deltas[field],
            )
            value = average.value()
            assert value is not None
            averaged_watts[field], window = value
        average_reading = DirectionalBatteryPowerReading(
            report.reported_at, window, MappingProxyType(averaged_watts)
        )
        self._next_readings = DirectionalBatteryPowerReadings(interval, average_reading)
        return None

    def _restored_previous(
        self,
        report: DirectionalBatteryPowerReport,
        startup: DirectionalBatteryRecovery | None,
    ) -> DirectionalBatteryPowerReport | None:
        """Check revisions against the latest trusted counters after restart."""
        if (
            startup is None
            or self._source_cursor != startup.reported_at
            or (startup.source, startup.bucket_count) != report.scope
        ):
            return None
        wh: dict[str, float] = {}
        for aggregate in _AGGREGATE_PAIRS:
            pair = startup.pairs.get(aggregate)
            if (
                pair is None
                or pair.held
                or pair.reported_at != startup.reported_at
                or aggregate not in pair.wh
            ):
                return None
            wh.update(pair.wh)
        # The restart checkpoint supplies partial-day counters. Plausibility
        # checks use lifetime totals from the newly verified report.
        return DirectionalBatteryPowerReport(
            startup.source, startup.reported_at, startup.bucket_count, wh, {}
        )

    def _can_retain_revision(
        self,
        report: DirectionalBatteryPowerReport,
        previous: DirectionalBatteryPowerReport | None,
    ) -> bool:
        """Keep only a verified reading while checking independent counter pairs."""
        if self._snapshot.interval is None:
            return False
        assert previous is not None
        anchor = self._revision_anchor or self._baseline or previous
        seconds = (report.reported_at - anchor.reported_at).total_seconds()
        if anchor.scope != report.scope:
            # The new day can only have accrued energy since the earlier report.
            if anchor.source != report.source or not _counter_advances_are_plausible(
                report.wh,
                max(self._minimum_window_seconds, seconds),
                _FIELDS,
                report.lifetime_wh,
            ):
                return False
            self._revision_anchor = report
            return True
        if seconds < self._minimum_window_seconds:
            self._revision_anchor = anchor
            return True
        references = (
            self._recovery_references if self._recovery_scope == report.scope else {}
        )
        if not _revision_window_is_plausible(
            anchor, previous, report, seconds, references
        ):
            return False
        self._revision_anchor = report
        return True

    def _track_recovery(
        self,
        report: DirectionalBatteryPowerReport,
        totals: Mapping[str, float],
    ) -> None:
        for aggregate, fields in _AGGREGATE_PAIRS.items():
            reference = self._recovery_references.get(aggregate)
            if reference is None:
                reference = _pair_reference(report, aggregate, fields)
            else:
                reference = _advance_pair_reference(
                    reference,
                    report,
                    totals,
                    aggregate,
                    fields,
                    self._minimum_window_seconds,
                )
            self._recovery_references[aggregate] = reference

    def recovery_checkpoint(
        self, reported_at: datetime
    ) -> DirectionalBatteryRecovery | None:
        """Checkpoint the raw source cursor and recovery state without watts."""
        if (
            self._recovery_scope is None
            or reported_at != self._source_cursor
            or len(self._recovery_references) != len(_AGGREGATE_PAIRS)
        ):
            return None
        source, bucket_count = self._recovery_scope
        return DirectionalBatteryRecovery(
            source,
            reported_at,
            bucket_count,
            self._recovery_references,
            tuple(self._observed_signatures),
            self._cumulative_signature,
        )


def _pair_reference(
    report: DirectionalBatteryPowerReport, aggregate: str, fields: tuple[str, str]
) -> DirectionalBatteryPairReference:
    return DirectionalBatteryPairReference(
        report.reported_at,
        {field: report.wh[field] for field in (aggregate, *fields)},
    )


def _advance_pair_reference(
    reference: DirectionalBatteryPairReference,
    report: DirectionalBatteryPowerReport,
    totals: Mapping[str, float],
    aggregate: str,
    fields: tuple[str, str],
    minimum_window_seconds: float,
) -> DirectionalBatteryPairReference:
    below_aggregate_floor = (
        reference.aggregate_floor_wh is not None
        and report.wh[aggregate] < reference.aggregate_floor_wh
    )
    deltas = {field: report.wh[field] - value for field, value in reference.wh.items()}
    direction_decreased = any(deltas[field] < 0 for field in fields)
    held = (
        reference.held
        or below_aggregate_floor
        or (direction_decreased and (aggregate not in deltas or deltas[aggregate] < 0))
    )
    elapsed = (report.reported_at - reference.reported_at).total_seconds()
    allowed_elapsed = power_recovery_elapsed(
        elapsed, reference.max_elapsed_seconds, minimum_window_seconds
    )
    # Checkpoint a verified transfer even before the minimum window. Otherwise
    # a dropout followed by a return to this report could look like new Wh.
    if not held and direction_decreased:
        net = _net_pair(deltas, aggregate)
        if net is not None:
            deltas.update(net)
    if not _counter_advances_are_plausible(deltas, allowed_elapsed, fields, totals):
        # The directional jump is visible even while the direct aggregate
        # lags. Retain this time allowance until the jump is resolved.
        return replace(reference, held=held, max_elapsed_seconds=allowed_elapsed)
    if below_aggregate_floor:
        return replace(reference, held=True)
    if (
        any(delta > 0 for delta in deltas.values())
        and aggregate in deltas
        and not _pair_deltas_reconcile(deltas, aggregate, fields)
    ):
        # Some counters have advanced and their partners have yet to agree.
        # Keep the first observed interval when evaluating a later catch-up.
        return replace(reference, held=held, max_elapsed_seconds=allowed_elapsed)
    if any(delta < 0 for delta in deltas.values()):
        return replace(reference, held=held)
    return _pair_reference(report, aggregate, fields)


def _confirm_pair_revision(
    reference: DirectionalBatteryPairReference,
    report: DirectionalBatteryPowerReport,
    totals: Mapping[str, float],
    aggregate: str,
    fields: tuple[str, str],
    confirmed: set[str],
) -> DirectionalBatteryPairReference:
    elapsed = reference.max_elapsed_seconds
    if elapsed is not None:
        deltas = {
            field: 0.0 if field in confirmed else report.wh[field] - reference.wh[field]
            for field in fields
        }
        if not _counter_advances_are_plausible(deltas, elapsed, fields, totals):
            return reference
    return _pair_reference(report, aggregate, fields)


def _window_deltas(
    report: DirectionalBatteryPowerReport,
    baseline: DirectionalBatteryPowerReport,
    corrected: set[str],
) -> dict[str, float] | None:
    """Return new Wh only, excluding independently verified transfers."""
    deltas = {field: value - baseline.wh[field] for field, value in report.wh.items()}
    if not corrected:
        return deltas
    if not any(deltas[key] > 0 for key in _AGGREGATE_PAIRS):
        return None
    for aggregate in corrected:
        net = _net_pair(deltas, aggregate)
        if net is None:
            return None
        deltas.update(net)
    return deltas


def _net_pair(deltas: Mapping[str, float], aggregate: str) -> dict[str, float] | None:
    """Return directional increases corroborated by the direct counter."""
    left, right = _AGGREGATE_PAIRS[aggregate]
    direct = deltas[aggregate]
    if direct < 0 or not math.isclose(
        deltas[left] + deltas[right], direct, rel_tol=0, abs_tol=1e-9
    ):
        return None
    if min(deltas[left], deltas[right]) < 0:
        falling, growing = (left, right) if deltas[left] < 0 else (right, left)
        return {falling: 0.0, growing: direct}
    return {left: deltas[left], right: deltas[right]}


def _pair_watts(
    deltas: Mapping[str, float],
    seconds: float,
    aggregate: str,
    fields: tuple[str, str],
) -> dict[str, int] | None:
    if not _pair_deltas_reconcile(deltas, aggregate, fields):
        return None
    return _direction_watts(deltas, seconds, fields)


def _pair_deltas_reconcile(
    deltas: Mapping[str, float], aggregate: str, fields: tuple[str, str]
) -> bool:
    direct = deltas[aggregate]
    left, right = deltas[fields[0]], deltas[fields[1]]
    return (
        direct >= 0
        and (direct == 0) == (left + right == 0)
        and _pairs_reconcile(direct, left, right)
    )


def _revision_window_is_plausible(
    baseline: DirectionalBatteryPowerReport,
    previous: DirectionalBatteryPowerReport,
    report: DirectionalBatteryPowerReport,
    seconds: float,
    references: Mapping[str, DirectionalBatteryPairReference],
) -> bool:
    """Check clean intervals and advances beyond established corrections."""
    last_wh = previous.wh if previous.scope == report.scope else baseline.wh
    for aggregate, fields in _AGGREGATE_PAIRS.items():
        counters = (*fields, aggregate)
        deltas = {field: report.wh[field] - baseline.wh[field] for field in counters}
        revised = any(
            report.wh[field] < max(last_wh[field], baseline.wh[field])
            for field in counters
        )
        reference = references.get(aggregate)
        if reference is not None and reference.held:
            # Returning to previously trusted values contributes no new energy.
            for field in counters:
                deltas[field] = report.wh[field] - reference.wh.get(
                    field, baseline.wh[field]
                )
            if reference.aggregate_floor_wh is not None:
                deltas[aggregate] = min(
                    deltas[aggregate],
                    report.wh[aggregate] - reference.aggregate_floor_wh,
                )
            revised = any(delta < 0 for delta in deltas.values())
        if revised:
            left, right = fields
            directional_advance = max(0.0, deltas[left] + deltas[right])
            direct_advance = max(0.0, deltas[aggregate])
            if not _pair_deltas_reconcile(
                {aggregate: direct_advance, left: directional_advance, right: 0.0},
                aggregate,
                fields,
            ):
                return False
            # A peer's decrease can explain a direction's increase.
            deltas[left], deltas[right] = (
                deltas[left] + min(0, deltas[right]),
                deltas[right] + min(0, deltas[left]),
            )
        elif not _pair_deltas_reconcile(deltas, aggregate, fields):
            return False
        if not _counter_advances_are_plausible(
            deltas, seconds, fields, report.lifetime_wh
        ):
            return False
    return True


def _direction_watts(
    deltas: Mapping[str, float], seconds: float, fields: tuple[str, str]
) -> dict[str, int] | None:
    if not all(
        deltas[field] >= 0 and math.isfinite(deltas[field] * 3600.0 / seconds)
        for field in fields
    ):
        return None
    return {
        field: _energy_delta_to_power_w(deltas[field], window_s=seconds, wh_per_unit=1)
        for field in fields
    }


def _counter_advances_are_plausible(
    deltas: Mapping[str, float],
    elapsed: float,
    fields: tuple[str, ...],
    totals: Mapping[str, float],
) -> bool:
    return all(
        energy_advance_is_plausible(max(0.0, deltas[field]), elapsed, totals[field])
        for field in fields
    )
