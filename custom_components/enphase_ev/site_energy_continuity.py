"""Track verified daily growth independently of revised lifetime totals."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

from .power_validation import energy_advance_is_plausible

SITE_ENERGY_PRECISION = 2
DAILY_FLOWS = frozenset(
    {
        "solar_production",
        "consumption",
        "grid_import",
        "grid_export",
        "battery_charge",
        "battery_discharge",
    }
)
_YEAR_10000_TIMESTAMP = 253402300800
_MAX_EXACT_INTEGER = 2**53 - 1  # JSON numbers must round-trip through doubles.


def _net_wh(source_wh: int, export_offset_kwh: float) -> int:
    """Keep signed deficits for accounting. Only displayed totals have a zero floor."""
    return source_wh - round(export_offset_kwh * 1000)


def _display_kwh(wh: int) -> float:
    """Match the hundredth-kWh precision of the site energy entities."""
    return round(wh / 1000, SITE_ENERGY_PRECISION)


@dataclass(frozen=True, slots=True)
class DailySource:
    """The lifetime channels, coverage and raw meter reading of one report."""

    start_date: str
    fields: list[str]
    days: int
    timestamp: float
    raw_wh: int


@dataclass(frozen=True, slots=True)
class DailySample(DailySource):
    """Daily counters before applying lifetime guards or export migration."""

    today_wh: int
    yesterday_wh: int | None


@dataclass(frozen=True, slots=True)
class DailyCheckpoint(DailySource):
    """Keep the raw reset baseline separate from energy credited to Recorder."""

    peak_today_wh: int
    credited_today_wh: int
    published_wh: int
    reserved_wh: int = 0

    @property
    def published_kwh(self) -> float:
        return _display_kwh(self.published_wh)

    def remaining_credit_wh(self, today_wh: int) -> int:
        """Energy already published beyond today's current bucket."""
        return max(0, self.credited_today_wh + self.reserved_wh - today_wh)

    @classmethod
    def restore(cls, data: Any, value: float | None) -> DailyCheckpoint | None:
        if not isinstance(data, dict):
            return None
        try:
            saved = cls(**data)
        except TypeError:
            return None
        if (
            not isinstance(saved.start_date, str)
            or not isinstance(saved.fields, list)
            or not isinstance(saved.timestamp, float)
            or not 0 < saved.timestamp < _YEAR_10000_TIMESTAMP
            or not all(
                type(n) is int and 0 <= n <= _MAX_EXACT_INTEGER
                for n in (
                    saved.days,
                    saved.raw_wh,
                    saved.peak_today_wh,
                    saved.credited_today_wh,
                    saved.published_wh,
                    saved.reserved_wh,
                )
            )
            or saved.published_kwh != value
        ):
            return None
        return saved

    def reconcile_floor(
        self, floor_kwh: float, export_offset_kwh: float
    ) -> DailyCheckpoint:
        """Reserve increases already published without a comparable daily report."""
        if floor_kwh <= self.published_kwh:
            return self
        published_wh = round(floor_kwh * 1000)
        increase_wh = published_wh - self.published_wh
        return replace(
            self,
            raw_wh=published_wh + round(export_offset_kwh * 1000),
            reserved_wh=self.reserved_wh + increase_wh,
            published_wh=published_wh,
        )

    @classmethod
    def observe(
        cls,
        previous: DailyCheckpoint | None,
        sample: DailySample,
        floor_kwh: float,
        export_offset_kwh: float,
        *,
        prior_day_matches: bool = False,
    ) -> tuple[DailyCheckpoint, bool]:
        """Return the checkpoint and whether this daily sample was accepted."""
        net_wh = _net_wh(sample.raw_wh, export_offset_kwh)
        published_wh = (
            net_wh if _display_kwh(net_wh) == floor_kwh else round(floor_kwh * 1000)
        )
        reserved_wh = 0
        peak_today_wh = credited_today_wh = sample.today_wh
        if (
            previous
            and previous.start_date == sample.start_date
            and previous.fields == sample.fields
        ):
            elapsed = sample.timestamp - previous.timestamp
            # Wait for a closing counter before retiring yesterday's peak.
            if (
                elapsed <= 0
                or sample.days < previous.days
                or (sample.days == previous.days + 1 and sample.yesterday_wh is None)
            ):
                return previous.reconcile_floor(floor_kwh, export_offset_kwh), False
            # Do not repeatedly round fractional hundredths into new energy.
            if previous.published_kwh == floor_kwh:
                published_wh = max(net_wh, previous.published_wh)
            # A revised previous day cannot tell us how much of an
            # unverified increase belongs to today. Reserve it in full.
            yesterday_growth_wh = 0
            already_credited_wh = previous.reserved_wh
            if sample.days == previous.days:
                already_credited_wh += previous.credited_today_wh
                peak_today_wh = max(peak_today_wh, previous.peak_today_wh)
                # Retain the unconfirmed portion separately so a lower
                # intervening report cannot erase it before midnight.
                reserved_wh = min(
                    previous.reserved_wh, previous.remaining_credit_wh(sample.today_wh)
                )
            elif sample.days == previous.days + 1:
                assert sample.yesterday_wh is not None
                # Energy missing from yesterday may have moved into today.
                # Carry only the observed shortfall, never a synthetic reserve
                # from an earlier day or an upgrade without daily evidence.
                already_credited_wh += max(
                    0, previous.peak_today_wh - sample.yesterday_wh
                )
                if not previous.reserved_wh:
                    yesterday_growth_wh = max(
                        0, sample.yesterday_wh - previous.credited_today_wh
                    )
            else:
                # No comparable previous day. Only seed today's baseline.
                already_credited_wh = max(sample.today_wh, previous.reserved_wh)
            credited_today_wh = max(sample.today_wh, already_credited_wh)
            advance_wh = yesterday_growth_wh + credited_today_wh - already_credited_wh
            # Neither a revised day nor returning history alone proves new
            # energy. Bound growth by both counters, including at midnight.
            advance_wh = min(advance_wh, sample.raw_wh - previous.raw_wh)
            if advance_wh > 0 and energy_advance_is_plausible(
                advance_wh, elapsed, credited_today_wh
            ):
                published_wh = max(published_wh, previous.published_wh + advance_wh)
            published_wh = max(published_wh, previous.published_wh)
        elif previous is not None or not prior_day_matches:
            # Without a comparable checkpoint or a verified prior-day floor,
            # today's missing energy may already be in Recorder.
            credited_today_wh += max(0, published_wh - net_wh)
        checkpoint = cls(
            start_date=sample.start_date,
            fields=sample.fields,
            days=sample.days,
            timestamp=sample.timestamp,
            raw_wh=sample.raw_wh,
            peak_today_wh=peak_today_wh,
            credited_today_wh=credited_today_wh - reserved_wh,
            published_wh=published_wh,
            reserved_wh=reserved_wh,
        )
        return checkpoint, True


@dataclass(frozen=True, slots=True)
class VerifiedFloor:
    """Restored kWh confirmed by Recorder at the start of a local day."""

    start_ts: float
    end_ts: float
    total_kwh: float

    def matches(self, sample: DailySample, value: float) -> bool:
        return (
            self.start_ts <= sample.timestamp < self.end_ts and self.total_kwh == value
        )


@dataclass(slots=True)
class DailyContinuity:
    """Entity-owned daily accounting and evidence for the current report."""

    checkpoint: DailyCheckpoint | None = None
    verified_floor: VerifiedFloor | None = None
    _accepted_sample: DailySample | None = None

    def apply(
        self, sample: object, floor_kwh: float, export_offset_kwh: float
    ) -> float:
        """Credit verified daily growth and retain unverified increases."""
        if not isinstance(sample, DailySample):
            self._accepted_sample = None
            if self.checkpoint is not None:
                self.checkpoint = self.checkpoint.reconcile_floor(
                    floor_kwh, export_offset_kwh
                )
            return floor_kwh

        self.checkpoint, accepted = DailyCheckpoint.observe(
            self.checkpoint,
            sample,
            floor_kwh,
            export_offset_kwh,
            prior_day_matches=self.verified_floor is not None
            and self.verified_floor.matches(sample, floor_kwh),
        )
        self.verified_floor = None
        if accepted:
            self._accepted_sample = sample
        elif sample != self._accepted_sample:
            self._accepted_sample = None
        return self.checkpoint.published_kwh

    def diagnostics(
        self,
        sample: DailySample | None,
        source_wh: int | None,
        published_kwh: float,
        export_offset_kwh: float,
    ) -> dict[str, object]:
        """Use the actual report for the gap and only accepted data for credit."""
        checkpoint = self.checkpoint
        published_wh = (
            checkpoint.published_wh if checkpoint else round(published_kwh * 1000)
        )
        remaining = None
        status = "awaiting_daily_report"
        if checkpoint and sample is not None and sample == self._accepted_sample:
            remaining = checkpoint.remaining_credit_wh(sample.today_wh)
            status = "holding" if remaining else "tracking"
        return {
            "published_kwh": published_kwh,
            "source_wh": source_wh,
            "gap_wh": (
                max(0, published_wh - _net_wh(source_wh, export_offset_kwh))
                if source_wh is not None
                else None
            ),
            "reserved_wh": checkpoint.reserved_wh if checkpoint else None,
            "remaining_credit_wh": remaining,
            "status": status,
        }
