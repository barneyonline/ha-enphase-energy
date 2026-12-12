"""Track verified daily growth independently of revised lifetime totals."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

from .power_validation import energy_advance_is_plausible

SITE_ENERGY_PRECISION = 2
_YEAR_10000_TIMESTAMP = 253402300800
_MAX_EXACT_INTEGER = 2**53 - 1  # JSON numbers must round-trip through doubles.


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
    ) -> DailyCheckpoint:
        """Count new daily energy even if older days change in the same report."""
        net_wh = sample.raw_wh - round(export_offset_kwh * 1000)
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
            if elapsed <= 0 or sample.days < previous.days:
                return previous.reconcile_floor(floor_kwh, export_offset_kwh)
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
                    previous.reserved_wh, max(0, already_credited_wh - sample.today_wh)
                )
            elif sample.days == previous.days + 1:
                if sample.yesterday_wh is None:
                    # Wait for the closing counter before retiring the old peak.
                    return previous.reconcile_floor(floor_kwh, export_offset_kwh)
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
        else:
            # Without a comparable checkpoint, today's missing energy may
            # already be in Recorder. Keep that uncertainty within this day.
            credited_today_wh += max(0, published_wh - net_wh)
        return cls(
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
