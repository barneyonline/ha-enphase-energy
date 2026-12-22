from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from datetime import timezone as _tz
from typing import Callable, Iterable, Protocol, runtime_checkable

import aiohttp
from homeassistant.const import UnitOfPower
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .api import SiteEnergyUnavailable, guarded_read_scope
from .cloud_retry import (
    ReadCooldown,
    retry_after_delay,
    site_read_delay,
    transient_backoff_delay,
)
from .const import (
    CLOUD_TELEMETRY_STALE_AFTER_S,
    DAILY_ENERGY_BUCKET_MINUTES,
    DIRECTIONAL_BATTERY_ENERGY_FIELDS,
    SITE_ENERGY_DEFAULT_INTERVAL_MIN,
)
from .directional_battery_energy import (
    SITE_ENERGY_SOURCE_FUTURE_SKEW_S,
    DirectionalBatteryEnergy,
    DirectionalBatteryIssue,
    DirectionalBatteryObservation,
    VerifiedBatteryTotal,
)
from .directional_battery_power import DirectionalBatteryPower
from .log_redaction import redact_site_id, redact_text
from .site_energy_continuity import DAILY_FLOWS, DailySample
from .storage import async_finish_storage_operation

LIFETIME_DROP_JITTER_KWH = 0.02
LIFETIME_RESET_DROP_THRESHOLD_KWH = 0.5
LIFETIME_RESET_FLOOR_KWH = 5.0
LIFETIME_RESET_RATIO = 0.5
LIFETIME_CONFIRM_TOLERANCE_KWH = 0.05
LIFETIME_CONFIRM_COUNT = 2
LIFETIME_CONFIRM_WINDOW_S = 180.0
SITE_ENERGY_CACHE_TTL = 300.0
SITE_ENERGY_FAILURE_BACKOFF_S = 15 * 60
HEMS_LIFETIME_FAILURE_BACKOFF_S = 60 * 60
DEVICE_LIFETIME_CHANNELS: tuple[str, ...] = ("evse", "heatpump", "water_heater")
HEMS_DEVICE_CHANNELS_META_KEY = "_hems_device_channels"
HEMS_DEVICE_METADATA_KEY = "_hems_device_metadata"


def directional_battery_source_is_fresh(source: datetime | None) -> bool:
    """Require an available cloud report that still represents current energy."""
    if source is None or source.tzinfo is None:
        return False
    now: datetime = dt_util.utcnow()
    age = (now - source).total_seconds()
    return -SITE_ENERGY_SOURCE_FUTURE_SKEW_S <= age < CLOUD_TELEMETRY_STALE_AFTER_S


type ContinuityReader = Callable[
    [DailySample | None, int | None], dict[str, object] | None
]


class EnergyClient(Protocol):
    async def lifetime_energy(self) -> dict[str, object] | None: ...


@runtime_checkable
class HemsLifetimeCredentialGuard(Protocol):
    """Optional credential binding for providers that own a HEMS session."""

    def hems_lifetime_read_guard(
        self, is_current: Callable[[], bool]
    ) -> Callable[[], bool]: ...


@dataclass(slots=True)
class LifetimeGuardState:
    last: float | None = None
    pending_value: float | None = None
    pending_ts: float | None = None
    pending_count: int = 0


@dataclass(slots=True)
class SiteEnergyFlow:
    """Aggregated site-level energy flow."""

    value_kwh: float | None
    bucket_count: int
    fields_used: list[str]
    start_date: str | None
    last_report_date: datetime | None
    update_pending: bool | None
    source_unit: str = UnitOfPower.WATT
    last_reset_at: str | None = None
    interval_minutes: float | None = None
    legacy_offset_kwh: float = 0.0
    latest_bucket_wh: float | None = None
    previous_bucket_wh: float | None = None
    raw_bucket_count: int = 0
    daily_sample: DailySample | None = None
    power_sample_error: str | None = None


@dataclass(frozen=True, slots=True)
class _DirectionalValidation:
    """The most recent power cursor and the issue that took priority."""

    cursor: datetime
    issue: DirectionalBatteryIssue | None

    def replay_issue(
        self, cursor: datetime, current: DirectionalBatteryIssue | None
    ) -> DirectionalBatteryIssue | None:
        """Keep a current-window rejection ahead of a repeated historical gap."""
        if (
            self.cursor == cursor
            and self.issue is not None
            and (current is None or current.historical)
        ):
            return self.issue
        return current


class EnergyManager:
    def __init__(
        self,
        *,
        client_provider: Callable[[], EnergyClient],
        site_id: str,
        logger: logging.Logger,
        runtime_active: Callable[[], bool] | None = None,
        summary_invalidator: Callable[[], None] | None = None,
        hems_auth_skip: Callable[[str], bool] | None = None,
        hems_auth_failure: Callable[[BaseException, str], bool] | None = None,
        hems_auth_success: Callable[[str], None] | None = None,
        directional_battery_enabled: bool = True,
        directional_battery_power_enabled: bool = False,
        directional_battery_store: Store[dict[str, object]] | None = None,
        directional_battery_power_store: Store[dict[str, object]] | None = None,
        has_directional_battery_entities: Callable[[], bool] | None = None,
        has_directional_battery_power_entities: Callable[[], bool] | None = None,
        directional_site_timezone: Callable[[], str | None] | None = None,
        publish_directional_battery_state: Callable[[str], None] | None = None,
        directional_energy_active: Callable[[], bool] | None = None,
    ) -> None:
        self._client_provider = client_provider
        self.site_id = site_id
        self._logger = logger
        self._runtime_active = (
            runtime_active if runtime_active is not None else (lambda: True)
        )
        self._summary_invalidator = summary_invalidator
        self._hems_auth_skip = hems_auth_skip
        self._hems_auth_failure = hems_auth_failure
        self._hems_auth_success = hems_auth_success
        self.site_energy: dict[str, SiteEnergyFlow] = {}
        # Diagnostic-only data stays out of coordinator publication equality.
        self._source_readings: dict[str, tuple[SiteEnergyFlow, int | None]] = {}
        self._continuity_readers: dict[str, ContinuityReader] = {}
        self.consumption_power_diagnostics: dict[str, object] = {}
        self._site_energy_fetch_attempts = 0
        self._site_energy_fetch_failures = 0
        self._site_energy_unchanged_responses = 0
        self._site_energy_source_timestamp: datetime | None = None
        self._directional_battery_report_date: datetime | None = None
        self._site_energy_fetch_diagnostics: dict[str, object] = {}
        self._site_energy_meta: dict[str, object] = {}
        self._directional_energy_issue: DirectionalBatteryIssue | None = None
        self._site_energy_cache_ts: float | None = None
        self._site_energy_refresh_ts: float | None = None
        self._site_energy_cache_ttl: float = SITE_ENERGY_CACHE_TTL
        self._site_energy_guard: dict[str, LifetimeGuardState] = {}
        self._site_energy_last_reset: dict[str, str | None] = {}
        self._directional_battery_energy_enabled = directional_battery_enabled
        self._publish_directional_battery_state = publish_directional_battery_state
        self._directional_energy_active = directional_energy_active or (lambda: True)
        self._directional_energy_waiting = False
        self._last_directional_validation: _DirectionalValidation | None = None
        self._directional_battery = DirectionalBatteryEnergy(
            self._coerce_lifetime_bucket,
            directional_battery_store,
            enabled=directional_battery_enabled or directional_battery_power_enabled,
            power_store=directional_battery_power_store,
            has_previous_entities=has_directional_battery_entities,
            has_previous_power_entities=has_directional_battery_power_entities,
            site_timezone=directional_site_timezone,
        )
        self._directional_battery_save_idle = asyncio.Event()
        self._directional_battery_save_idle.set()
        self.directional_battery_power = (
            DirectionalBatteryPower(SITE_ENERGY_DEFAULT_INTERVAL_MIN * 60.0)
            if directional_battery_power_enabled
            else None
        )
        self._site_energy_force_refresh = False
        self._site_energy_refresh_lock = asyncio.Lock()
        self._site_energy_completed_attempts = 0
        self._site_energy_last_completed_generation = -1
        self._site_energy_cache_generation = 0
        self._lifetime_guard: dict[str, LifetimeGuardState] = {}
        self._service_available = True
        self._service_failures = 0
        self._transient_failures = 0
        self._service_last_error: str | None = None
        self._service_last_failure_utc: datetime | None = None
        self._service_backoff_until: float | None = None
        self._service_backoff_ends_utc: datetime | None = None
        self._hems_lifetime_source_timestamp: datetime | None = None
        self._hems_lifetime_supported: bool | None = None
        self._hems_lifetime_backoff_until: float | None = None
        self._hems_lifetime_last_error: str | None = None

    def _site_energy_cache_age(self) -> float | None:
        """Return the age of the cached site energy payload."""
        if self._site_energy_cache_ts is None:
            return None
        return time.monotonic() - self._site_energy_cache_ts

    @property
    def site_energy_cache_age(self) -> float | None:
        """Return the age of cached site energy data."""

        return self._site_energy_cache_age()

    @property
    def site_energy_meta(self) -> dict[str, object]:
        """Return a copy of cached site energy metadata."""

        return dict(self._site_energy_meta)

    @property
    def source_timestamp(self) -> datetime | None:
        """Return the accepted report clock even when directional flows expire."""
        return self._site_energy_source_timestamp

    @property
    def site_energy_fetch_diagnostics(self) -> dict[str, object]:
        """Return detached fetch outcomes without exception text or payloads."""
        return dict(self._site_energy_fetch_diagnostics)

    def _record_site_energy_fetch(self, outcome: str) -> None:
        self._site_energy_fetch_diagnostics.pop("directional_battery_issue", None)
        self._site_energy_fetch_diagnostics.update(
            last_outcome=outcome,
            last_completed_utc=dt_util.utcnow().isoformat(),
        )
        if outcome in ("request_error", "service_unavailable", "invalid_payload"):
            self._site_energy_fetch_failures += 1
            self._site_energy_fetch_diagnostics.update(
                last_failure_utc=self._site_energy_fetch_diagnostics[
                    "last_completed_utc"
                ],
                last_failure_outcome=outcome,
            )
        self._site_energy_fetch_diagnostics["failure_count"] = (
            self._site_energy_fetch_failures
        )

    def _site_energy_source_progress(
        self, source: datetime | None, previous: datetime | None
    ) -> str:
        """Classify a source clock before applying lifetime guards."""
        if source is None:
            return "missing"
        if (
            source - dt_util.utcnow()
        ).total_seconds() > SITE_ENERGY_SOURCE_FUTURE_SKEW_S:
            return "future"
        if previous is None:
            return "initial"
        if source > previous:
            return "advanced"
        return "unchanged" if source == previous else "regressed"

    def _record_site_energy_source(
        self, source: datetime | None, progress: str
    ) -> None:
        """Track the source watermark separately from successful HTTP requests."""
        previous = self._site_energy_source_timestamp
        delta = (source - previous).total_seconds() if source and previous else None
        if progress in {"initial", "advanced"}:
            self._site_energy_source_timestamp = source
            self._site_energy_fetch_diagnostics["last_source_advance_utc"] = (
                dt_util.utcnow().isoformat()
            )
        self._site_energy_unchanged_responses = (
            self._site_energy_unchanged_responses + 1 if progress == "unchanged" else 0
        )
        self._site_energy_fetch_diagnostics.update(
            last_success_utc=dt_util.utcnow().isoformat(),
            source_progress=progress,
            source_timestamp=source.isoformat() if source else None,
            source_delta_seconds=delta,
            consecutive_unchanged_responses=self._site_energy_unchanged_responses,
        )

    def _invalidate_site_energy_cache(self) -> None:
        """Drop the cached site energy payload."""
        self._site_energy_cache_generation += 1
        self._site_energy_cache_ts = None
        self._site_energy_refresh_ts = None

    def site_energy_refresh_due(self, *, force: bool = False) -> bool:
        """Return True when the site-energy cache should be refreshed."""

        if not self._runtime_active():
            return False
        if self._directional_battery.power_checkpoint_retry_pending:
            return True
        if self._service_backoff_active():
            return False
        force_refresh = (
            force
            or self._site_energy_force_refresh
            or self.directional_battery_context_refresh_due()
            or self._directional_energy_resume_due()
        )
        now_mono = time.monotonic()
        if (
            not force_refresh
            and self._site_energy_refresh_ts is not None
            and (now_mono - self._site_energy_refresh_ts) < self._site_energy_cache_ttl
        ):
            return False
        client = self._client_provider()
        fetcher = getattr(client, "lifetime_energy", None)
        return callable(fetcher)

    @property
    def service_available(self) -> bool:
        """Return True when site energy service is available."""
        return bool(self._service_available and not self._service_backoff_active())

    @property
    def service_last_error(self) -> str | None:
        return self._service_last_error

    @property
    def service_failures(self) -> int:
        return self._service_failures

    @property
    def service_backoff_active(self) -> bool:
        return self._service_backoff_active()

    @property
    def service_backoff_ends_utc(self) -> datetime | None:
        return self._service_backoff_ends_utc

    @property
    def service_last_failure_utc(self) -> datetime | None:
        return self._service_last_failure_utc

    def capture_site_energy_cooldown(self) -> ReadCooldown | None:
        return ReadCooldown.active(self._service_backoff_until, self._service_failures)

    def restore_site_energy_cooldown(self, cooldown: ReadCooldown) -> None:
        self._service_available = False
        self._service_failures = cooldown.failures
        self._service_backoff_until = cooldown.until
        self._service_backoff_ends_utc = cooldown.utc_deadline

    def _service_backoff_active(self) -> bool:
        return bool(
            self._service_backoff_until
            and time.monotonic() < self._service_backoff_until
        )

    def _mark_service_available(self) -> None:
        self._transient_failures = 0
        if self._service_available:
            return
        self._service_available = True
        self._service_failures = 0
        self._service_last_error = None
        self._service_last_failure_utc = None
        self._service_backoff_until = None
        self._service_backoff_ends_utc = None

    def _note_service_unavailable(
        self, err: Exception | str | None, *, transient: bool = False
    ) -> None:
        reason = redact_text(err, site_ids=(self.site_id,)) if err else ""
        if not reason:
            reason = "Site energy unavailable"
        self._service_available = False
        self._service_failures += 1
        self._service_last_error = reason
        self._service_last_failure_utc = dt_util.utcnow()
        delay = max(
            SITE_ENERGY_FAILURE_BACKOFF_S, SITE_ENERGY_DEFAULT_INTERVAL_MIN * 60
        )
        if transient:
            self._transient_failures += 1
            regular_delay = transient_backoff_delay(self._transient_failures)
            delay = site_read_delay(err, self._transient_failures, regular_delay)
            if delay < regular_delay:
                # A reset confirmation can fail inside the previous success
                # window. Keep its data, but let the retry deadline govern.
                self._site_energy_refresh_ts = None
        if isinstance(err, BaseException):
            delay = max(delay, retry_after_delay(err) or 0.0)
        delay = max(delay, (self._service_backoff_until or 0.0) - time.monotonic())
        self._service_backoff_until = time.monotonic() + delay
        try:
            self._service_backoff_ends_utc = dt_util.utcnow() + timedelta(seconds=delay)
        except Exception:
            self._service_backoff_ends_utc = None

    def _parse_site_energy_timestamp(
        self, value: object, *, require_time: bool = False
    ) -> datetime | None:
        """Best-effort parsing for last_report_date fields."""
        if value is None or isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            try:
                iv = int(value)
                if iv > 10**12:
                    iv = iv // 1000
                return datetime.fromtimestamp(iv, tz=_tz.utc)
            except Exception:  # noqa: BLE001
                return None
        if isinstance(value, str):
            cleaned = value.strip()
            if not cleaned:
                return None
            if cleaned.isdigit():
                try:
                    numeric = int(cleaned)
                except ValueError:
                    return None
                return self._parse_site_energy_timestamp(numeric)
            if require_time and "T" not in cleaned.upper() and " " not in cleaned:
                return None
            parsed_dt = None
            try:
                parsed_dt = dt_util.parse_datetime(cleaned)
            except Exception:  # noqa: BLE001
                parsed_dt = None
            if parsed_dt is None and not require_time:
                try:
                    parsed_date = dt_util.parse_date(cleaned)
                except Exception:  # noqa: BLE001
                    parsed_date = None
                if parsed_date is not None:
                    parsed_dt = datetime.combine(
                        parsed_date, datetime.min.time(), tzinfo=_tz.utc
                    )
            if parsed_dt is None:
                return None
            if parsed_dt.tzinfo is None:
                parsed_dt = parsed_dt.replace(tzinfo=_tz.utc)
            try:
                return parsed_dt.astimezone(_tz.utc)
            except OverflowError:
                return None
        return None

    @staticmethod
    def _coerce_energy_value(value: object) -> float | None:
        """Normalize numeric bucket values into floats."""
        if isinstance(value, (int, float)):
            try:
                return float(value)
            except Exception:  # noqa: BLE001
                return None
        if isinstance(value, str):
            s = value.strip()
            if not s:
                return None
            try:
                return float(s)
            except Exception:  # noqa: BLE001
                return None
        return None

    def _site_energy_interval_minutes(self, payload: dict[str, object] | None) -> float:
        """Read the reporting interval in minutes, defaulting to five."""
        if not isinstance(payload, dict):
            payload = {}
        interval_raw = payload.get("interval_minutes")
        if interval_raw is None and "interval" in payload:
            interval_raw = payload.get("interval")
        minutes = self._coerce_energy_value(interval_raw)
        if minutes is None or not math.isfinite(minutes) or minutes <= 0:
            return SITE_ENERGY_DEFAULT_INTERVAL_MIN
        return minutes

    def _coerce_lifetime_bucket(self, value: object) -> float | None:
        numeric = self._coerce_energy_value(value)
        return (
            numeric
            if numeric is not None and math.isfinite(numeric) and numeric >= 0
            else None
        )

    def _sum_energy_buckets(self, values: object) -> tuple[float, int]:
        """Return total Wh and bucket count for a field.

        The lifetime_energy endpoint returns bucket values already expressed in Wh.
        We sum them directly; the reporting interval is retained only for metadata.
        """
        total = 0.0
        count = 0
        if not isinstance(values, list):
            return total, count
        for val in values:
            bucket_wh = self._coerce_lifetime_bucket(val)
            if bucket_wh is not None:
                total += bucket_wh
                count += 1
        return total, count

    def _latest_energy_buckets(
        self, values: object
    ) -> tuple[float | None, float | None, int]:
        """Return the latest two valid-position bucket values and raw length."""

        if not isinstance(values, list) or not values:
            return None, None, 0

        def _bucket_at(index: int) -> float | None:
            return self._coerce_lifetime_bucket(values[index])

        return (
            _bucket_at(-1),
            _bucket_at(-2) if len(values) > 1 else None,
            len(values),
        )

    def _sum_energy_fields(
        self,
        bucket_total: Callable[[str], tuple[float, int]],
        fields: Iterable[str],
    ) -> tuple[float, int, list[str]]:
        """Aggregate Wh totals across multiple fields."""
        total = 0.0
        max_count = 0
        used: list[str] = []
        for field in fields:
            field_total, field_count = bucket_total(field)
            if field_count <= 0 or field_total <= 0:
                continue
            total += field_total
            max_count = max(max_count, field_count)
            used.append(field)
        return total, max_count, used

    def _diff_energy_fields(
        self,
        bucket_total: Callable[[str], tuple[float, int]],
        minuend: str,
        subtrahend: str,
    ) -> tuple[float, int, list[str]]:
        """Derive a flow by subtracting one field from another."""
        pos_total, pos_count = bucket_total(minuend)
        neg_total, neg_count = bucket_total(subtrahend)
        if pos_total <= 0 or pos_count <= 0:
            return 0.0, 0, []
        if neg_count <= 0:
            return 0.0, 0, []
        if neg_total <= 0:
            bucket_count = max(min(pos_count, neg_count), 1)
            return pos_total, bucket_count, [minuend, subtrahend]
        if pos_total <= neg_total:
            return 0.0, 0, []
        bucket_count = max(min(pos_count, neg_count), 1)
        return pos_total - neg_total, bucket_count, [minuend, subtrahend]

    def _diff_energy_fields_multi(
        self,
        bucket_total: Callable[[str], tuple[float, int]],
        minuend: str,
        subtrahends: Iterable[str],
    ) -> tuple[float, int, list[str]]:
        """Derive a flow by subtracting multiple fields from another."""

        pos_total, pos_count = bucket_total(minuend)
        if pos_total <= 0 or pos_count <= 0:
            return 0.0, 0, []

        neg_total = 0.0
        neg_counts: list[int] = []
        used_fields: list[str] = []
        for field in subtrahends:
            field_total, field_count = bucket_total(field)
            if field_count <= 0:
                continue
            neg_total += field_total
            neg_counts.append(field_count)
            used_fields.append(field)

        if not used_fields:
            return 0.0, 0, []

        derived_total = pos_total - neg_total
        if derived_total <= 0:
            return 0.0, 0, []

        bucket_count = max(min(pos_count, *neg_counts), 1)
        return derived_total, bucket_count, [minuend, *used_fields]

    @staticmethod
    def _prefer_direct_energy_source(
        *,
        direct_total: float,
        direct_count: int,
        direct_fields: list[str],
        fallback_total: float,
        fallback_count: int,
        fallback_fields: list[str],
    ) -> tuple[float, int, list[str]]:
        """Prefer direct channels unless they are zero-only or sparsely populated."""

        if (
            direct_count > 0
            and fallback_count > direct_count
            and fallback_total > direct_total
        ):
            return fallback_total, fallback_count, fallback_fields
        if direct_count > 0 and (
            direct_total > 0 or fallback_count <= 0 or fallback_total <= 0
        ):
            return direct_total, direct_count, direct_fields
        return fallback_total, fallback_count, fallback_fields

    def _apply_site_energy_guard(
        self,
        flow: str,
        sample: float | None,
        prev: float | None,
    ) -> tuple[float | None, str | None]:
        """Apply monotonic guard to a site energy flow."""
        state = self._site_energy_guard.setdefault(flow, LifetimeGuardState())
        if state.last is None and prev is not None:
            state.last = prev

        try:
            value = float(sample) if sample is not None else None
        except Exception:  # noqa: BLE001
            value = None

        if value is None or value < 0:
            return (state.last if state.last is not None else prev), None

        value = round(value, 3)
        last = state.last
        if last is None:
            state.last = value
            state.pending_value = None
            state.pending_ts = None
            state.pending_count = 0
            return value, None

        drop = last - value
        if drop < 0:
            state.last = value
            state.pending_value = None
            state.pending_ts = None
            state.pending_count = 0
            return value, None

        if drop <= LIFETIME_DROP_JITTER_KWH:
            state.pending_value = None
            state.pending_ts = None
            state.pending_count = 0
            return last, None

        is_reset_candidate = drop >= LIFETIME_RESET_DROP_THRESHOLD_KWH and (
            value <= LIFETIME_RESET_FLOOR_KWH or value <= (last * LIFETIME_RESET_RATIO)
        )
        if is_reset_candidate:
            now = time.monotonic()
            if (
                state.pending_value is not None
                and abs(value - state.pending_value) <= LIFETIME_CONFIRM_TOLERANCE_KWH
            ):
                state.pending_count += 1
            else:
                state.pending_value = value
                state.pending_ts = now
                state.pending_count = 1
                self._site_energy_force_refresh = True
                self._logger.debug(
                    "Ignoring suspected site energy reset for %s: %.3f -> %.3f",
                    flow,
                    last,
                    value,
                )
            if state.pending_count >= LIFETIME_CONFIRM_COUNT or (
                state.pending_ts is not None
                and (now - state.pending_ts) >= LIFETIME_CONFIRM_WINDOW_S
            ):
                confirm_count = state.pending_count
                state.last = value
                state.pending_value = None
                state.pending_ts = None
                state.pending_count = 0
                reset_at = dt_util.utcnow().isoformat()
                self._logger.debug(
                    "Accepting site energy reset for %s after %d samples: %.3f -> %.3f",
                    flow,
                    confirm_count,
                    last,
                    value,
                )
                return value, reset_at
            return last, None

        state.pending_value = None
        state.pending_ts = None
        state.pending_count = 0
        return last, None

    def _directional_battery_observations(
        self,
        payload: dict[str, object],
        source: datetime | None,
        *,
        energy: bool,
        power: bool,
    ) -> tuple[DirectionalBatteryObservation, DirectionalBatteryObservation]:
        if source is None or not (energy or power):
            return DirectionalBatteryObservation({}), DirectionalBatteryObservation({})
        start_date = self._directional_battery.daily_report_start(payload)
        if isinstance(start_date, DirectionalBatteryIssue):
            return DirectionalBatteryObservation.reject_report(start_date)
        return self._directional_battery.observe_report(
            payload, start_date, source, energy=energy, power=power
        )

    def directional_battery_context_refresh_due(self) -> bool:
        """Check whether later site metadata can qualify a fresh lifetime read."""
        if not self._directional_battery.site_context_refresh_due():
            return False
        lengths = self._site_energy_meta.get("raw_bucket_lengths")
        return (
            directional_battery_source_is_fresh(self._directional_battery_report_date)
            and isinstance(lengths, dict)
            and all(
                lengths.get(field)
                for field in DIRECTIONAL_BATTERY_ENERGY_FIELDS.values()
            )
        )

    def _directional_energy_resume_due(self) -> bool:
        return self._directional_energy_waiting and self._directional_energy_active()

    async def async_wait_for_directional_battery_save(self) -> None:
        """Drain an in-flight storage write once the coordinator retires."""
        await self._directional_battery_save_idle.wait()

    def _clear_directional_battery_flows(self) -> None:
        for flow in DIRECTIONAL_BATTERY_ENERGY_FIELDS:
            self.site_energy.pop(flow, None)
        if self.directional_battery_power is not None:
            self.directional_battery_power.invalidate()

    def register_continuity_reader(
        self,
        key: str,
        reader: ContinuityReader,
    ) -> Callable[[], None]:
        """Read entity-owned credit only when diagnostics are requested."""
        self._continuity_readers[key] = reader

        def remove() -> None:
            if self._continuity_readers.get(key) is reader:
                del self._continuity_readers[key]

        return remove

    def continuity_diagnostics(self, key: str) -> dict[str, object] | None:
        reader = self._continuity_readers.get(key)
        source = self._source_readings.get(key)
        if reader is None or source is None:
            return None
        flow, raw_wh = source
        if self.site_energy.get(key) is not flow:
            return None
        return reader(flow.daily_sample, raw_wh)

    def _aggregate_site_energy(
        self,
        payload: dict[str, object] | None,
        *,
        apply_guards: bool = True,
        device_totals: Mapping[str, tuple[float, int]] | None = None,
        directional_totals: dict[str, tuple[float, int]] | None = None,
    ) -> tuple[dict[str, SiteEnergyFlow], dict[str, object]] | None:
        """Aggregate energy, reusing any totals for this payload's device arrays."""
        if not isinstance(payload, dict):
            return None

        start_date_raw = payload.get("start_date")
        start_date = str(start_date_raw) if start_date_raw is not None else None
        last_report_date = self._parse_site_energy_timestamp(
            payload.get("last_report_date")
        )
        update_pending = payload.get("update_pending")
        prev = self.site_energy or {}
        flows: dict[str, SiteEnergyFlow] = {}
        interval_minutes = self._site_energy_interval_minutes(payload)
        totals = dict(device_totals or {})
        directional_totals = directional_totals or {}

        def bucket_total(field: str) -> tuple[float, int]:
            if field not in totals:
                totals[field] = self._sum_energy_buckets(payload.get(field))
            return totals[field]

        source_unit = "Wh"
        hems_device_channels_raw = payload.get(HEMS_DEVICE_CHANNELS_META_KEY)
        hems_device_channels = (
            {
                str(channel).strip()
                for channel in hems_device_channels_raw
                if str(channel).strip()
            }
            if isinstance(hems_device_channels_raw, (set, tuple, list))
            else set()
        )

        hems_start_date = start_date
        hems_report_date = last_report_date
        hems_pending = update_pending
        hems_interval_minutes = interval_minutes
        hems_metadata = payload.get(HEMS_DEVICE_METADATA_KEY)
        if isinstance(hems_metadata, dict):
            hems_start_date_raw = hems_metadata.get("start_date")
            hems_start_date = (
                str(hems_start_date_raw) if hems_start_date_raw is not None else None
            )
            hems_report_date = self._parse_site_energy_timestamp(
                hems_metadata.get("last_report_date")
            )
            hems_pending = hems_metadata.get("update_pending")
            hems_interval_minutes = self._site_energy_interval_minutes(hems_metadata)

        consumption_buckets = self._latest_energy_buckets(payload.get("consumption"))
        daily_start = (
            dt_util.parse_date(start_date)
            if start_date
            and not update_pending
            and self._coerce_lifetime_bucket(
                payload.get(
                    "interval_minutes",
                    payload.get("interval", DAILY_ENERGY_BUCKET_MINUTES),
                )
            )
            == DAILY_ENERGY_BUCKET_MINUTES
            else None
        )

        def daily_sample(
            flow: str, fields: list[str], source_wh: int | None
        ) -> DailySample | None:
            # Only additive channels have the same composition in the daily
            # and lifetime calculations. Exclude subtractive import fallbacks.
            if (
                flow not in DAILY_FLOWS
                or (
                    flow == "grid_import"
                    and not set(fields) <= {"import", "grid_home", "grid_battery"}
                )
                or (
                    flow in self._site_energy_guard
                    and self._site_energy_guard[flow].pending_value is not None
                )
                or daily_start is None
                or last_report_date is None
                or source_wh is None
            ):
                return None
            days = (dt_util.as_local(last_report_date).date() - daily_start).days + 1
            today = yesterday = 0.0
            for field in fields:
                latest, prior, size = (
                    consumption_buckets
                    if field == "consumption"
                    else self._latest_energy_buckets(payload.get(field))
                )
                if size != days or latest is None:
                    return None
                today += latest
                if prior is None:
                    yesterday = math.nan
                else:
                    yesterday += prior
            return DailySample(
                start_date=daily_start.isoformat(),
                fields=fields.copy(),
                days=days,
                timestamp=last_report_date.timestamp(),
                raw_wh=source_wh,
                today_wh=round(today),
                yesterday_wh=round(yesterday) if math.isfinite(yesterday) else None,
            )

        def _store(
            flow: str,
            total_wh: float,
            fields: list[str],
            bucket_count: int,
            *,
            allow_zero: bool = False,
            hold_zero_after_positive: bool = False,
            legacy_offset_wh: float = 0.0,
            latest_bucket_wh: float | None = None,
            previous_bucket_wh: float | None = None,
            raw_bucket_count: int = 0,
        ) -> None:
            if bucket_count <= 0 or total_wh < 0:
                return
            if total_wh == 0 and not allow_zero:
                return
            total_kwh = round(total_wh / 1000.0, 3)
            directional = flow in DIRECTIONAL_BATTERY_ENERGY_FIELDS
            prev_entry = prev.get(flow)
            prev_value = None
            prev_reset_at = None
            if isinstance(prev_entry, SiteEnergyFlow):
                prev_value = prev_entry.value_kwh
                prev_reset_at = prev_entry.last_reset_at
            guard_state = self._site_energy_guard.get(flow)
            accepted_baseline = (
                guard_state.last
                if guard_state is not None
                and guard_state.last is not None
                and guard_state.last > 0
                else prev_value
            )
            filtered: float | None
            reset_at: str | None
            power_sample_error = None
            if not apply_guards or directional:
                # Keep enough parsed information to recognize a valid response,
                # without changing any counter or reset state. The directional
                # group has its own persisted monotonic baseline.
                filtered, reset_at = total_kwh, None
            elif (
                hold_zero_after_positive
                and total_kwh == 0
                and accepted_baseline is not None
                and accepted_baseline > 0
            ):
                guard_state = self._site_energy_guard.setdefault(
                    flow, LifetimeGuardState()
                )
                guard_state.last = accepted_baseline
                guard_state.pending_value = None
                guard_state.pending_ts = None
                guard_state.pending_count = 0
                filtered = accepted_baseline
                reset_at = None
                # Preserve the rejected bucket for diagnostics, but never use
                # this zero dropout as a power calculation baseline.
                power_sample_error = "zero_lifetime_dropout"
                self._logger.debug(
                    "Holding site energy flow %s at %.3f after a zero dropout",
                    flow,
                    accepted_baseline,
                )
            else:
                filtered, reset_at = self._apply_site_energy_guard(
                    flow,
                    total_kwh,
                    prev_value,
                )
            if filtered is None:
                return
            last_reset = (
                reset_at or prev_reset_at or self._site_energy_last_reset.get(flow)
            )
            from_hems = fields[0] in hems_device_channels
            pending = hems_pending if from_hems else update_pending
            flow_interval = hems_interval_minutes if from_hems else interval_minutes
            if directional:
                flow_interval = DAILY_ENERGY_BUCKET_MINUTES
            source_wh = round(total_wh) if math.isfinite(total_wh) else None
            flows[flow] = SiteEnergyFlow(
                value_kwh=filtered,
                bucket_count=bucket_count,
                fields_used=fields,
                start_date=hems_start_date if from_hems else start_date,
                last_report_date=hems_report_date if from_hems else last_report_date,
                update_pending=bool(pending) if pending is not None else None,
                source_unit=source_unit,
                last_reset_at=last_reset,
                interval_minutes=flow_interval,
                legacy_offset_kwh=round(legacy_offset_wh / 1000.0, 3),
                latest_bucket_wh=latest_bucket_wh,
                previous_bucket_wh=previous_bucket_wh,
                raw_bucket_count=raw_bucket_count,
                daily_sample=(
                    daily_sample(flow, fields, source_wh) if total_wh > 0 else None
                ),
                power_sample_error=power_sample_error,
            )
            if apply_guards and flow in DAILY_FLOWS:
                self._source_readings[flow] = (flows[flow], source_wh)
            if last_reset and apply_guards:
                self._site_energy_last_reset[flow] = last_reset

        # Solar production
        prod_total, prod_count = bucket_total("production")
        _store("solar_production", prod_total, ["production"], prod_count)

        # Site consumption (total energy consumed)
        cons_total, cons_count = bucket_total("consumption")
        cons_latest, cons_previous, cons_raw_count = consumption_buckets
        _store(
            "consumption",
            cons_total,
            ["consumption"],
            cons_count,
            allow_zero=True,
            hold_zero_after_positive=True,
            latest_bucket_wh=cons_latest,
            previous_bucket_wh=cons_previous,
            raw_bucket_count=cons_raw_count,
        )

        # EVSE lifetime charging energy when the backend provides a dedicated flow.
        evse_total, evse_count = bucket_total("evse")
        _store(
            "evse_charging",
            evse_total,
            ["evse"],
            evse_count,
            allow_zero="evse" in hems_device_channels,
        )

        # Heat pump lifetime consumption.
        heat_pump_total, heat_pump_count = bucket_total("heatpump")
        _store(
            "heat_pump",
            heat_pump_total,
            ["heatpump"],
            heat_pump_count,
            allow_zero="heatpump" in hems_device_channels,
        )

        # Water heater lifetime consumption.
        water_heater_total, water_heater_count = bucket_total("water_heater")
        _store(
            "water_heater",
            water_heater_total,
            ["water_heater"],
            water_heater_count,
            allow_zero="water_heater" in hems_device_channels,
        )

        # Grid import (total site import).
        direct_import_total, direct_import_count = bucket_total("import")
        direct_grid_home_total, direct_grid_home_count = bucket_total("grid_home")
        derived_grid_home_total, derived_grid_home_count, derived_grid_home_fields = (
            self._diff_energy_fields_multi(
                bucket_total, "consumption", ("solar_home", "battery_home")
            )
        )
        grid_home_total, grid_home_count, grid_home_fields = (
            self._prefer_direct_energy_source(
                direct_total=direct_grid_home_total,
                direct_count=direct_grid_home_count,
                direct_fields=["grid_home"],
                fallback_total=derived_grid_home_total,
                fallback_count=derived_grid_home_count,
                fallback_fields=derived_grid_home_fields,
            )
        )

        direct_grid_battery_total, direct_grid_battery_count = bucket_total(
            "grid_battery"
        )
        (
            derived_grid_battery_total,
            derived_grid_battery_count,
            derived_grid_battery_fields,
        ) = self._diff_energy_fields(bucket_total, "charge", "solar_battery")
        grid_battery_total, grid_battery_count, grid_battery_fields = (
            self._prefer_direct_energy_source(
                direct_total=direct_grid_battery_total,
                direct_count=direct_grid_battery_count,
                direct_fields=["grid_battery"],
                fallback_total=derived_grid_battery_total,
                fallback_count=derived_grid_battery_count,
                fallback_fields=derived_grid_battery_fields,
            )
        )

        import_total = 0.0
        import_fields: list[str] = []
        import_count = 0
        if grid_home_fields and grid_home_count > 0:
            import_total += grid_home_total
            import_fields.extend(grid_home_fields)
            import_count = max(import_count, grid_home_count)
        if grid_battery_fields and grid_battery_count > 0:
            import_total += grid_battery_total
            import_fields.extend(grid_battery_fields)
            import_count = max(import_count, grid_battery_count)

        import_total, import_count, import_fields = self._prefer_direct_energy_source(
            direct_total=direct_import_total,
            direct_count=direct_import_count,
            direct_fields=["import"],
            fallback_total=import_total,
            fallback_count=import_count,
            fallback_fields=import_fields,
        )
        if import_fields and import_count > 0:
            _store(
                "grid_import",
                import_total,
                import_fields,
                import_count,
                allow_zero=True,
            )

        # Grid export (all energy delivered through the site meter).
        exp_total = 0.0
        exp_count = 0
        exp_fields: list[str] = []
        legacy_offset_wh = 0.0
        for field in ("solar_grid", "battery_grid", "generator_grid"):
            field_total, field_count = bucket_total(field)
            if field_count <= 0:
                continue
            exp_total += field_total
            exp_count = max(exp_count, field_count)
            exp_fields.append(field)
            if field in ("battery_grid", "generator_grid"):
                legacy_offset_wh += field_total
        if exp_fields:
            _store(
                "grid_export",
                exp_total,
                exp_fields,
                exp_count,
                allow_zero=True,
                legacy_offset_wh=legacy_offset_wh,
            )

        # Battery charge (into battery)
        charge_total, charge_count = bucket_total("charge")
        if charge_total > 0 and charge_count > 0:
            _store("battery_charge", charge_total, ["charge"], charge_count)
        else:
            charge_total, charge_count, charge_fields = self._sum_energy_fields(
                bucket_total, ("solar_battery", "grid_battery")
            )
            if charge_total > 0 and charge_fields:
                _store("battery_charge", charge_total, charge_fields, charge_count)

        # Battery discharge (out of battery)
        discharge_total, discharge_count = bucket_total("discharge")
        if discharge_total > 0 and discharge_count > 0:
            _store(
                "battery_discharge",
                discharge_total,
                ["discharge"],
                discharge_count,
            )
        else:
            discharge_total, discharge_count, discharge_fields = (
                self._sum_energy_fields(bucket_total, ("battery_home", "battery_grid"))
            )
            if discharge_total > 0 and discharge_fields:
                _store(
                    "battery_discharge",
                    discharge_total,
                    discharge_fields,
                    discharge_count,
                )

        for flow, field in DIRECTIONAL_BATTERY_ENERGY_FIELDS.items():
            if field in directional_totals:
                total, count = directional_totals[field]
                _store(
                    flow,
                    total,
                    [field],
                    count,
                    allow_zero=True,
                )

        raw_bucket_lengths = {
            key: len(value) for key, value in payload.items() if isinstance(value, list)
        }
        bucket_lengths = dict(raw_bucket_lengths)
        for channel in DEVICE_LIFETIME_CHANNELS:
            if bucket_total(channel)[0] > 0:
                continue
            if channel in hems_device_channels:
                continue
            if channel in bucket_lengths:
                bucket_lengths[channel] = 0

        meta: dict[str, object] = {
            "start_date": start_date,
            "last_report_date": last_report_date,
            "update_pending": (
                bool(update_pending) if update_pending is not None else None
            ),
            "interval_minutes": interval_minutes,
            "bucket_lengths": bucket_lengths,
            "raw_bucket_lengths": raw_bucket_lengths,
        }
        return flows, meta

    def _merge_device_lifetime_channels(
        self,
        primary: dict[str, object],
        fallback: dict[str, object],
        device_totals: dict[str, tuple[float, int]],
    ) -> dict[str, object]:
        """Merge fallback device channels and update their request-local totals."""

        merged = dict(primary)
        hems_device_channels: set[str] = set()
        for channel in DEVICE_LIFETIME_CHANNELS:
            if device_totals[channel][0] > 0:
                continue
            fallback_values = fallback.get(channel)
            if isinstance(fallback_values, list):
                total, count = self._sum_energy_buckets(fallback_values)
                if count > 0:
                    device_totals[channel] = (total, count)
                    merged[channel] = fallback_values
                    hems_device_channels.add(channel)

        if not hems_device_channels:
            return primary
        merged[HEMS_DEVICE_CHANNELS_META_KEY] = hems_device_channels
        merged[HEMS_DEVICE_METADATA_KEY] = {
            key: fallback.get(key)
            for key in (
                "start_date",
                "last_report_date",
                "update_pending",
                "interval_minutes",
            )
        }
        return merged

    def _hems_lifetime_backoff_active(self) -> bool:
        return bool(
            self._hems_lifetime_backoff_until
            and time.monotonic() < self._hems_lifetime_backoff_until
        )

    def _mark_hems_lifetime_available(self) -> None:
        self._hems_lifetime_supported = True
        self._hems_lifetime_backoff_until = None
        self._hems_lifetime_last_error = None

    def _note_hems_lifetime_unavailable(self, err: Exception | str | None) -> None:
        reason = redact_text(err, site_ids=(self.site_id,)) if err else ""
        if not reason:
            reason = "HEMS lifetime unavailable"
        self._hems_lifetime_last_error = reason
        if err is None:
            self._hems_lifetime_supported = False
            self._hems_lifetime_backoff_until = None
            return
        self._hems_lifetime_backoff_until = max(
            self._hems_lifetime_backoff_until or 0.0,
            time.monotonic()
            + max(
                HEMS_LIFETIME_FAILURE_BACKOFF_S,
                (
                    (retry_after_delay(err) or 0.0)
                    if isinstance(err, BaseException)
                    else 0.0
                ),
            ),
        )

    async def _async_refresh_site_energy(self, *, force: bool = False) -> None:
        """Serialize acquisition and coalesce callers waiting on the same read."""
        if not self._runtime_active():
            return
        completed_attempts = self._site_energy_completed_attempts
        async with self._site_energy_refresh_lock:
            if not self._runtime_active():
                return
            generation = self._site_energy_cache_generation
            if (
                completed_attempts != self._site_energy_completed_attempts
                and generation == self._site_energy_last_completed_generation
            ):
                return
            attempts = self._site_energy_fetch_attempts
            reset_confirmation_due = self._site_energy_force_refresh
            try:
                await self._async_refresh_site_energy_locked(force=force)
            except asyncio.CancelledError:
                if reset_confirmation_due and self._site_energy_read_is_current(
                    generation
                ):
                    self._site_energy_force_refresh = True
                self._record_site_energy_fetch("cancelled")
                raise
            if (
                self._site_energy_fetch_attempts != attempts
                and self._site_energy_read_is_current(generation)
            ):
                self._site_energy_completed_attempts += 1
                self._site_energy_last_completed_generation = generation

    def _site_energy_read_is_current(self, generation: int) -> bool:
        return (
            self._runtime_active() and generation == self._site_energy_cache_generation
        )

    def _site_energy_read_superseded(self, generation: int) -> bool:
        if self._site_energy_read_is_current(generation):
            return False
        self._record_site_energy_fetch("superseded")
        return True

    async def _async_read_hems_lifetime(
        self, client: EnergyClient, generation: int
    ) -> dict[str, object] | None:
        endpoint = "hems_consumption_lifetime"
        fetch = getattr(client, endpoint, None)
        if not callable(fetch):
            return None
        support = getattr(client, "hems_site_supported", None)
        if isinstance(support, bool):
            self._hems_lifetime_supported = support
        if (
            self._hems_lifetime_supported is False
            or self._hems_lifetime_backoff_active()
            or (self._hems_auth_skip is not None and self._hems_auth_skip(endpoint))
        ):
            return None

        def acquisition_is_current() -> bool:
            return self._site_energy_read_is_current(generation)

        is_current = (
            client.hems_lifetime_read_guard(acquisition_is_current)
            if isinstance(client, HemsLifetimeCredentialGuard)
            else acquisition_is_current
        )

        try:
            with guarded_read_scope(is_current):
                payload = await fetch()
        except Exception as err:  # noqa: BLE001
            if not is_current():
                return None
            if self._hems_auth_failure is not None:
                self._hems_auth_failure(err, endpoint)
            self._note_hems_lifetime_unavailable(err)
            self._logger.debug(
                "Optional HEMS lifetime fallback failed for site %s: %s",
                redact_site_id(self.site_id),
                redact_text(err, site_ids=(self.site_id,)),
            )
            return None

        if not is_current():
            return None
        if not isinstance(payload, dict):
            self._note_hems_lifetime_unavailable(None)
            return None
        if self._hems_auth_success is not None:
            self._hems_auth_success(endpoint)
        self._mark_hems_lifetime_available()
        return payload

    @property
    def directional_battery_energy_issue(self) -> Mapping[str, object] | None:
        """Report the energy rejection even when power has a separate failure."""
        outcome = self._site_energy_fetch_diagnostics.get("last_outcome")
        if outcome in ("request_error", "service_unavailable"):
            return {"reason": outcome}
        if self._service_backoff_active():
            return {"reason": "service_backoff"}
        rejected = self._site_energy_fetch_diagnostics.get("directional_battery_issue")
        if isinstance(rejected, Mapping):
            return dict(rejected)
        return (
            self._directional_energy_issue.as_dict()
            if self._directional_energy_issue
            else None
        )

    def restored_battery_total(self, flow: str) -> VerifiedBatteryTotal | None:
        """Return the verified startup checkpoint separately from current flows."""
        return self._directional_battery.restored_totals.get(
            DIRECTIONAL_BATTERY_ENERGY_FIELDS.get(flow, "")
        )

    @property
    def battery_energy_registration_ready(self) -> bool:
        """Allow pending sensors only after safeguarding their first registration."""
        return self._directional_battery.energy_registration_ready

    async def async_prepare_battery_energy_registration(self) -> None:
        """Restore totals even if the first cloud read fails or is delayed."""
        await self._async_load_directional_battery_history(
            self._site_energy_cache_generation
        )

    async def async_prepare_directional_battery_power_registration(self) -> None:
        """Record first-use checkpoint state before creating the power entities."""
        await self._async_load_directional_battery_history(
            self._site_energy_cache_generation, prepare_power_registration=True
        )

    async def _async_load_directional_battery_history(
        self, generation: int, *, prepare_power_registration: bool = False
    ) -> bool:
        loaded = await self._directional_battery.async_load(
            prepare_energy_registration=(
                self._directional_battery_energy_enabled
                and self._publish_directional_battery_state is not None
                and self._directional_energy_active()
            ),
            prepare_power_registration=prepare_power_registration,
        )
        if self._site_energy_read_superseded(generation):
            return False
        power = self.directional_battery_power
        if power is not None:
            previous = power.snapshot
            power.set_checkpoint_load_status(
                failed=not self._directional_battery.power_checkpoint_ready,
                registration_ready=self._directional_battery.power_registration_ready,
            )
            if loaded is not None:
                power.reconcile_cumulative_floor(*loaded)
            if (
                readings := self._directional_battery.take_restored_power_readings()
            ) is not None:
                power.restore_readings(readings)
            if (
                previous != power.snapshot
                and self._publish_directional_battery_state is not None
            ):
                self._publish_directional_battery_state("directional_battery_power")
        return True

    async def _async_refresh_site_energy_locked(self, *, force: bool) -> None:
        """Refresh lifetime energy cache with TTL enforcement."""
        generation = self._site_energy_cache_generation
        context_retry = self.directional_battery_context_refresh_due()
        resume_directional = self._directional_energy_resume_due()
        force_refresh = (
            force
            or self._site_energy_force_refresh
            or context_retry
            or resume_directional
        )
        now_mono = time.monotonic()
        cloud_due = not (
            not force_refresh
            and self._site_energy_refresh_ts is not None
            and (now_mono - self._site_energy_refresh_ts) < self._site_energy_cache_ttl
        )
        if (
            not cloud_due
            and not self._directional_battery.power_checkpoint_retry_pending
        ):
            return
        # Check storage independently of cloud reporting. A metadata retry also
        # needs to consume the new site context even if the response is malformed.
        power = self.directional_battery_power
        if (
            power is not None or self._directional_battery_energy_enabled
        ) and not await self._async_load_directional_battery_history(generation):
            return
        if not cloud_due or self._service_backoff_active():
            return
        self._site_energy_force_refresh = False
        if resume_directional:
            self._directional_energy_waiting = False
        self._site_energy_fetch_attempts += 1
        self._site_energy_fetch_diagnostics.update(
            attempt_count=self._site_energy_fetch_attempts,
            last_attempt_utc=dt_util.utcnow().isoformat(),
            last_outcome="in_progress",
        )
        try:
            client = self._client_provider()
            with guarded_read_scope(
                lambda: self._site_energy_read_is_current(generation)
            ):
                payload = await client.lifetime_energy()
        except SiteEnergyUnavailable as err:
            if self._site_energy_read_superseded(generation):
                return
            self._clear_directional_battery_flows()
            self._record_site_energy_fetch("service_unavailable")
            self._logger.debug(
                "Site energy service unavailable for site %s: %s",
                redact_site_id(self.site_id),
                redact_text(err, site_ids=(self.site_id,)),
            )
            self._note_service_unavailable(err)
            return
        except Exception as err:  # noqa: BLE001
            if self._site_energy_read_superseded(generation):
                return
            self._clear_directional_battery_flows()
            self._record_site_energy_fetch("request_error")
            self._note_service_unavailable(
                err,
                transient=not (
                    isinstance(err, aiohttp.ClientResponseError) and err.status == 429
                ),
            )
            self._logger.debug(
                "Failed to fetch lifetime energy for site %s: %s",
                redact_site_id(self.site_id),
                redact_text(err, site_ids=(self.site_id,)),
            )
            return
        if self._site_energy_read_superseded(generation):
            return
        raw_source = (
            payload.get("last_report_date") if isinstance(payload, dict) else None
        )
        source = self._parse_site_energy_timestamp(raw_source)
        directional_source = self._parse_site_energy_timestamp(
            raw_source, require_time=True
        )
        malformed_source = raw_source is not None and source is None
        progress = self._site_energy_source_progress(
            source, self._site_energy_source_timestamp
        )
        accept = not malformed_source and progress not in {"future", "regressed"}
        accepted_hems_source = None
        device_totals = {}
        if accept and isinstance(payload, dict):
            device_totals = {
                channel: self._sum_energy_buckets(payload.get(channel))
                for channel in DEVICE_LIFETIME_CHANNELS
            }
            if any(total == 0 for total, _ in device_totals.values()):
                hems_payload = await self._async_read_hems_lifetime(client, generation)
                if hems_payload is not None:
                    raw_hems_source = hems_payload.get("last_report_date")
                    hems_source = self._parse_site_energy_timestamp(raw_hems_source)
                    hems_progress = self._site_energy_source_progress(
                        hems_source, self._hems_lifetime_source_timestamp
                    )
                    if (
                        raw_hems_source is None or hems_source is not None
                    ) and hems_progress not in {"future", "regressed"}:
                        merged = self._merge_device_lifetime_channels(
                            payload, hems_payload, device_totals
                        )
                        if merged is not payload:
                            accepted_hems_source = hems_source
                            payload = merged
        if self._site_energy_read_superseded(generation):
            return
        directional_totals: dict[str, tuple[float, int]] = {}
        report_issue = None
        energy_issue = None
        directional_energy_blocked = False
        power_totals: dict[str, tuple[float, int]] = {}
        publish_power = False
        if (
            accept
            and isinstance(payload, dict)
            and directional_source is not None
            and directional_battery_source_is_fresh(directional_source)
        ):
            if (
                self._directional_battery.site_context_refresh_due()
            ) and not await self._async_load_directional_battery_history(generation):
                return
            energy_checkpoint = self._directional_battery.energy_save_checkpoint()
            if self._directional_battery_energy_enabled:
                directional_energy_blocked = not self._directional_energy_active()
                self._directional_energy_waiting = directional_energy_blocked
            energy_observation, power_observation = (
                self._directional_battery_observations(
                    payload,
                    directional_source,
                    energy=self._directional_battery_energy_enabled
                    and not directional_energy_blocked,
                    power=power is not None
                    and (
                        power.source_clock_is_current(directional_source)
                        or self._directional_battery.pending_power_revision_at
                        == directional_source
                    ),
                )
            )
            energy_issue = energy_observation.issue
            report_issue = power_observation.issue or energy_issue
            directional_totals = energy_observation.totals
            recovery = None
            if power is not None:
                power_totals = power_observation.totals
                publish_power = (
                    bool(power_totals) or power_observation.closed_revision is not None
                )
                if power_totals:
                    window_issue = power.observe(
                        payload,
                        directional_source,
                        dt_util.utcnow(),
                        power_totals,
                        self._coerce_lifetime_bucket,
                        source=self._directional_battery.power_source,
                        source_signature=self._directional_battery.power_source_signature,
                        startup=self._directional_battery.power_startup_reference(),
                        restart_baseline=(
                            self._directional_battery.power_restart_baseline()
                            if power.snapshot.restored_readings is not None
                            else None
                        ),
                    )
                    report_issue = window_issue or report_issue
                elif self._directional_battery.power_source_context_ready:
                    power.reject_report(
                        directional_source,
                        self._directional_battery.power_startup_for_rejected_report(),
                        closed_revision=power_observation.closed_revision,
                    )
                recovery = power.recovery_checkpoint(directional_source)
            if directional_totals or recovery is not None:
                self._directional_battery_save_idle.clear()
                try:
                    if (
                        power is not None
                        and directional_totals
                        and self._directional_battery.power_source_context_ready
                    ):
                        rejected = (
                            frozenset()
                            if power_totals
                            else power.implausible_cumulative_pairs(
                                self._directional_battery.cumulative_power_floor(),
                            )
                        )
                        self._directional_battery.mark_untrusted_power_pairs(
                            recovery, rejected
                        )
                    if (
                        directional_totals
                        and not await self._directional_battery.async_save()
                    ):
                        report_issue = energy_issue = DirectionalBatteryIssue(
                            "energy_checkpoint_save_failed"
                        )
                        directional_totals = {}
                    if (
                        power is not None
                        and directional_totals
                        and not power_totals
                        and self._directional_battery.power_source_context_ready
                        and not self._directional_battery.power_history_pending
                        and self._site_energy_read_is_current(generation)
                    ):
                        power.reconcile_cumulative_floor(
                            self._directional_battery.cumulative_power_floor(),
                            recovery,
                        )
                        recovery = power.recovery_checkpoint(directional_source)
                    if recovery is not None and self._site_energy_read_is_current(
                        generation
                    ):
                        assert power is not None
                        saved = await self._directional_battery.async_save_power(
                            recovery,
                            keep_saved_baseline=power.display_baseline is not None
                            or (
                                power.awaiting_first_report
                                and self._directional_battery.power_report_matches_checkpoint(
                                    payload, recovery.reported_at
                                )
                            ),
                        )
                        power.set_checkpoint_save_status(
                            failed=not saved,
                            registration_ready=self._directional_battery.power_registration_ready,
                        )
                        if not saved:
                            report_issue = DirectionalBatteryIssue(
                                "power_checkpoint_save_failed"
                            )
                        publish_power = publish_power and saved
                    if directional_totals and (
                        not self._site_energy_read_is_current(generation)
                        or not self._directional_energy_active()
                        or not directional_battery_source_is_fresh(directional_source)
                    ):
                        await self._directional_battery.async_restore_energy_save(
                            energy_checkpoint
                        )
                        directional_totals = {}
                        directional_energy_blocked = (
                            not self._directional_energy_active()
                        )
                        self._directional_energy_waiting = directional_energy_blocked
                except asyncio.CancelledError:
                    if power is not None:
                        power.invalidate()
                    if directional_totals:
                        await self._directional_battery.async_restore_energy_save(
                            energy_checkpoint
                        )
                    raise
                finally:
                    self._directional_battery_save_idle.set()
            if self._site_energy_read_superseded(generation):
                if power is not None:
                    power.invalidate()
                return
            # The power cursor skips already rejected timestamps. Keep the
            # reason for that cursor even if other site channels still update.
            previous_validation = self._last_directional_validation
            if power is not None and previous_validation is not None:
                report_issue = previous_validation.replay_issue(
                    directional_source, report_issue
                )
            self._last_directional_validation = _DirectionalValidation(
                directional_source, report_issue
            )
        previous_power_reading = power.interval if power is not None else None
        if power is not None:
            if publish_power:
                power.publish(dt_util.utcnow())
            else:
                power.invalidate()
        parsed = (
            None
            if malformed_source
            else self._aggregate_site_energy(
                payload,
                apply_guards=accept,
                device_totals=device_totals,
                directional_totals=directional_totals,
            )
        )
        # A completed read consumes the polling interval even if none of its
        # flows are usable. Only accepted flows advance the cache's freshness.
        self._site_energy_refresh_ts = time.monotonic()
        invalid_payload = parsed is None or not parsed[0]
        self._record_site_energy_fetch(
            "invalid_payload" if invalid_payload else "success"
        )
        if power is not None or self._directional_battery_energy_enabled:
            clock_issue = None
            if directional_source is None:
                clock_issue = DirectionalBatteryIssue("invalid_report_date")
            elif progress == "future":
                clock_issue = DirectionalBatteryIssue("future_report")
            elif progress == "regressed":
                clock_issue = DirectionalBatteryIssue("regressed_report")
            elif not directional_battery_source_is_fresh(directional_source):
                clock_issue = DirectionalBatteryIssue("stale_report")
            if clock_issue is not None:
                report_issue = energy_issue = clock_issue
            if invalid_payload or not accept:
                self._site_energy_fetch_diagnostics["directional_battery_issue"] = (
                    energy_issue
                    or report_issue
                    or DirectionalBatteryIssue("invalid_payload")
                ).as_dict()
        if invalid_payload:
            self._clear_directional_battery_flows()
            return
        assert parsed is not None
        flows, meta = parsed
        self._record_site_energy_source(source, progress)
        self._mark_service_available()
        if accept:
            previous_flows = self.site_energy
            self._directional_battery_report_date = directional_source
            if directional_energy_blocked:
                flows.update(
                    (flow, previous_flows[flow])
                    for flow in DIRECTIONAL_BATTERY_ENERGY_FIELDS
                    if flow in previous_flows
                )
            self._site_energy_cache_ts = self._site_energy_refresh_ts
            if accepted_hems_source is not None:
                self._hems_lifetime_source_timestamp = accepted_hems_source
            self.site_energy = flows
            if self._directional_battery.power_history_pending:
                meta["directional_battery_confirmation_pending"] = True
            if power is not None and power.last_revision is not None:
                meta["directional_power_last_revision"] = power.last_revision
            if report_issue:
                meta["directional_battery_issue"] = report_issue.as_dict()
            self._directional_energy_issue = energy_issue
            self._site_energy_meta = meta
            readings = power.snapshot.readings if power is not None else None
            if (
                self._publish_directional_battery_state is not None
                and directional_totals
                and any(
                    (previous_flow := previous_flows.get(flow)) is None
                    or previous_flow.value_kwh != flows[flow].value_kwh
                    for flow in DIRECTIONAL_BATTERY_ENERGY_FIELDS
                )
            ):
                # Existing entities must see the acknowledged total before
                # later coordinator reads can be interrupted by unload.
                self._publish_directional_battery_state("directional_battery_energy")
            elif (
                readings is not None
                and readings.interval != previous_power_reading
                and self._publish_directional_battery_state is not None
            ):
                self._publish_directional_battery_state("directional_battery_power")
            if readings is not None:
                assert power is not None
                self._directional_battery_save_idle.clear()
                try:
                    await async_finish_storage_operation(
                        self._directional_battery.async_save_published_power(
                            readings, power.display_baseline
                        )
                    )
                finally:
                    self._directional_battery_save_idle.set()
        else:
            self._clear_directional_battery_flows()

    def outage_lifetime_kwh(
        self, serial: str, raw: object, previous: dict[str, object]
    ) -> float | None:
        """Accept cumulative observations without confirming a meter reset."""
        return self._apply_lifetime_guard(serial, raw, previous, allow_reset=False)

    def _apply_lifetime_guard(
        self,
        sn: str,
        raw_value: object,
        prev: dict[str, object] | None,
        *,
        allow_reset: bool = True,
    ) -> float | None:
        state = self._lifetime_guard.setdefault(sn, LifetimeGuardState())
        prev_val: float | None = None
        if isinstance(prev, dict):
            raw_prev = prev.get("lifetime_kwh")
            if isinstance(raw_prev, (int, float)):
                try:
                    prev_val = round(float(raw_prev), 3)
                except Exception:
                    prev_val = None
        if state.last is None and prev_val is not None:
            state.last = prev_val

        try:
            sample = float(str(raw_value))
        except (TypeError, ValueError):
            sample = None

        if not allow_reset and (
            sample is None
            or not math.isfinite(sample)
            or sample < 0
            or isinstance(raw_value, bool)
        ):
            return None
        if sample is not None:
            if sample > 200:
                sample = sample / 1000.0
            sample = round(sample, 3)
            if sample < 0:
                sample = 0.0

        if sample is None:
            return state.last if state.last is not None else prev_val

        last = state.last
        if last is None:
            state.last = sample
            state.pending_value = None
            state.pending_ts = None
            state.pending_count = 0
            return sample

        # Replayed summary observations cannot confirm meter resets.
        if not allow_reset and sample < last:
            return None
        drop = last - sample
        if drop < 0:
            state.last = sample
            state.pending_value = None
            state.pending_ts = None
            state.pending_count = 0
            return sample

        if drop <= LIFETIME_DROP_JITTER_KWH:
            state.pending_value = None
            state.pending_ts = None
            state.pending_count = 0
            return last

        is_reset_candidate = drop >= LIFETIME_RESET_DROP_THRESHOLD_KWH and (
            sample <= LIFETIME_RESET_FLOOR_KWH
            or sample <= (last * LIFETIME_RESET_RATIO)
        )

        if is_reset_candidate:
            now = time.monotonic()
            if (
                state.pending_value is not None
                and abs(sample - state.pending_value) <= LIFETIME_CONFIRM_TOLERANCE_KWH
            ):
                state.pending_count += 1
            else:
                state.pending_value = sample
                state.pending_ts = now
                state.pending_count = 1
                # Force next poll to refresh summary to validate reset
                if self._summary_invalidator is not None:
                    self._summary_invalidator()
                self._logger.debug(
                    "Ignoring suspected lifetime reset for %s: %.3f -> %.3f",
                    sn,
                    last,
                    sample,
                )
            if state.pending_count >= LIFETIME_CONFIRM_COUNT or (
                state.pending_ts is not None
                and (now - state.pending_ts) >= LIFETIME_CONFIRM_WINDOW_S
            ):
                confirm_count = state.pending_count
                state.last = sample
                state.pending_value = None
                state.pending_ts = None
                state.pending_count = 0
                self._logger.debug(
                    "Accepting lifetime reset for %s after %d samples: %.3f -> %.3f",
                    sn,
                    confirm_count,
                    last,
                    sample,
                )
                return sample
            return last

        # Generic backward jitter – hold previous reading
        state.pending_value = None
        state.pending_ts = None
        state.pending_count = 0
        return last
