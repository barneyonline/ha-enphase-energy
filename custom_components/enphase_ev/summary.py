"""Helpers for working with Enphase charger summary responses."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Collection, Iterable, Iterator, Mapping
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from homeassistant.util import dt as dt_util
from homeassistant.util.dt import parse_datetime

from .api import InvalidPayloadError
from .cloud_retry import ReadCooldown, retry_after_delay
from .const import (
    EVSE_AMP_BOUND_FIELDS,
    EVSE_AMP_SUMMARY_VALID_UNTIL,
    EVSE_LAST_REPORT_FALLBACK,
    EVSE_SUMMARY_READ_FIELDS,
)
from .scalar_helpers import coerce_evse_bool, coerce_evse_int
from .evse_gateway_connectivity import GatewayConnectivity, gateway_connectivity
from .log_redaction import redact_text

_LOGGER = logging.getLogger(__name__)

SUMMARY_IDLE_TTL = 600.0
SUMMARY_ACTIVE_MIN_TTL = 5.0
SUMMARY_FAILURE_BACKOFF_S = 60.0
SUMMARY_FAILURE_MAX_BACKOFF_S = 900.0


def charger_sample_datetime(value: object) -> datetime | None:
    """Normalize charger sample timestamps to UTC."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        try:
            return value.astimezone(timezone.utc)
        except OverflowError:
            return None
    if isinstance(value, (int, float)):
        try:
            numeric = float(value)
        except Exception:
            return None
        if numeric > 10**12:
            numeric = numeric / 1000.0
        if numeric <= 0:
            return None
        try:
            return datetime.fromtimestamp(numeric, tz=timezone.utc)
        except Exception:
            return None
    if isinstance(value, str):
        text = value.strip().removesuffix("[UTC]")
        if not text:
            return None
        if text.isdigit():
            try:
                numeric = int(text)
            except ValueError:
                return None
            return charger_sample_datetime(numeric)
        try:
            parsed = parse_datetime(text)
        except ValueError:
            return None
        return charger_sample_datetime(parsed)
    return None


def read_deadline_active(until: object) -> bool:
    """Return whether the original publication deadline is still current."""
    return isinstance(until, datetime) and until > dt_util.utcnow()


def summary_charger_rows(
    summary: Iterable[dict[str, Any]],
    *,
    allowed: Collection[str] | None,
    removed: Collection[str] = (),
) -> Iterator[tuple[str, dict[str, Any]]]:
    """Yield readings that can enrich the current charger roster."""
    for item in summary:
        serial = str(item.get("serialNumber") or "").strip()
        if serial and serial not in removed and (allowed is None or serial in allowed):
            yield serial, item


def evse_charging_level_observed(
    level: object, source: object, *, cached_reload: bool
) -> bool:
    return level is not None and (not cached_reload or source == "status_payload")


def _evse_amp_evidence(data: dict[str, object], *, cached_reload: bool) -> bool:
    return evse_charging_level_observed(
        data.get("charging_level"),
        data.get("charging_level_source"),
        cached_reload=cached_reload,
    ) or any(data.get(key) is not None for key in EVSE_AMP_BOUND_FIELDS)


def evse_amp_evidence_ready(row: Mapping[str, object]) -> bool:
    if row.get("charging_amps_supported") is not True:
        return False
    if EVSE_AMP_SUMMARY_VALID_UNTIL in row:
        return read_deadline_active(row[EVSE_AMP_SUMMARY_VALID_UNTIL])
    return True


def apply_summary_amp_bounds(
    payload: dict[str, object],
    previous: Mapping[str, object],
    bound_values: Mapping[str, object],
    maximum: object,
    *,
    cached_reload: bool,
    valid_until: datetime | None,
    include_unset: bool = False,
) -> None:
    """Share amp normalization and retain only the authority of its source."""
    bounds = {
        "min_amp": coerce_evse_int(bound_values.get("min")),
        "max_amp": coerce_evse_int(bound_values.get("max")),
        "amp_granularity": coerce_evse_int(bound_values.get("granularity")),
        "max_current": coerce_evse_int(maximum),
    }
    reported_bounds = any(value is not None for value in bounds.values())
    previous_deadline = previous.get(EVSE_AMP_SUMMARY_VALID_UNTIL)
    reuse = not cached_reload or read_deadline_active(previous_deadline)
    retained_bounds = False
    for field, value in bounds.items():
        if value is None and reuse:
            value = coerce_evse_int(previous.get(field))
            retained_bounds |= value is not None
        if value is not None or include_unset:
            payload[field] = value
        elif cached_reload:
            payload.pop(field, None)
    if cached_reload:
        deadlines = []
        if reported_bounds and isinstance(valid_until, datetime):
            deadlines.append(valid_until)
        if retained_bounds and isinstance(previous_deadline, datetime):
            deadlines.append(previous_deadline)
        if deadlines:
            payload[EVSE_AMP_SUMMARY_VALID_UNTIL] = min(deadlines)
        elif not evse_charging_level_observed(
            payload.get("charging_level"),
            payload.get("charging_level_source"),
            cached_reload=cached_reload,
        ):
            return
        else:
            payload.pop(EVSE_AMP_SUMMARY_VALID_UNTIL, None)
    if _evse_amp_evidence(payload, cached_reload=cached_reload):
        payload["charging_amps_supported"] = True
        payload["charging_amps_supported_source"] = "runtime"


def live_summary_value(charger: Mapping[str, object], field: str) -> object:
    """Return the published value only when it matches the live sample."""
    live_key = EVSE_SUMMARY_READ_FIELDS[field].live_value
    value = charger.get(field)
    if isinstance(value, str):
        value = value.strip()
    return value if value not in (None, "") and value == charger.get(live_key) else None


def summary_read_available(charger: Mapping[str, object], field: str) -> bool | None:
    """Return Summary freshness, or None when the row has no Summary source."""
    keys = EVSE_SUMMARY_READ_FIELDS[field]
    for deadline_key in (keys.restored_until, keys.valid_until):
        if deadline_key in charger:
            return read_deadline_active(charger[deadline_key])
    return None


def restore_summary_readings(payload: dict[str, object]) -> None:
    """Mark restored values without renewing their original deadlines."""
    for field, keys in EVSE_SUMMARY_READ_FIELDS.items():
        if keys.also_read_from_core and keys.valid_until not in payload:
            continue
        if field in payload:
            payload.setdefault(keys.restored_until, payload.get(keys.valid_until))


def _mark_summary_last_reported(
    payload: dict[str, object],
    raw: object,
    *,
    cached_reload: bool,
    using_stale: bool,
    valid_until: datetime | None,
) -> None:
    """Keep the most recent report and the deadline belonging to its source."""
    field = "last_reported_at"
    keys = EVSE_SUMMARY_READ_FIELDS[field]
    sample = charger_sample_datetime(raw)
    if sample is None:
        return
    current = charger_sample_datetime(payload.get(field))
    if (
        not payload.get(EVSE_LAST_REPORT_FALLBACK)
        and current is not None
        and (
            sample < current
            or (
                sample == current
                and keys.valid_until not in payload
                and keys.restored_until not in payload
            )
        )
    ):
        return
    if _apply_summary_value(
        payload,
        field,
        sample.isoformat(),
        cached_reload=cached_reload,
        using_stale=using_stale,
        valid_until=valid_until,
    ):
        payload.pop(EVSE_LAST_REPORT_FALLBACK, None)


def apply_summary_read_fields(
    payload: dict[str, object],
    item: Mapping[str, object],
    *,
    cached_reload: bool,
    using_stale: bool,
    valid_until: datetime | None,
    preserve_missing: bool = False,
) -> None:
    """Apply normalized Summary fields with their publication provenance."""
    for source, field in (("status", "status"), ("phaseMode", "phase_mode")):
        value = item.get(source)
        if value is not None or not preserve_missing:
            _apply_summary_value(
                payload,
                field,
                value,
                cached_reload=cached_reload,
                using_stale=using_stale,
                valid_until=valid_until,
            )
    if (commissioning := item.get("commissioningStatus")) is not None:
        _apply_summary_value(
            payload,
            "commissioned",
            bool(commissioning),
            cached_reload=cached_reload,
            using_stale=using_stale,
            valid_until=valid_until,
        )
    if (dlb := item.get("dlbEnabled")) is not None:
        _apply_summary_value(
            payload,
            "dlb_enabled",
            coerce_evse_bool(dlb),
            cached_reload=cached_reload,
            using_stale=using_stale,
            valid_until=valid_until,
        )
    _mark_summary_last_reported(
        payload,
        item.get("lastReportedAt"),
        cached_reload=cached_reload,
        using_stale=using_stale,
        valid_until=valid_until,
    )


def normalized_summary_value(value: object) -> object:
    """Strip surrounding whitespace while preserving numeric and boolean types."""
    return value.strip() if isinstance(value, str) else value


def _apply_summary_value(
    payload: dict[str, object],
    field: str,
    value: object,
    *,
    cached_reload: bool,
    using_stale: bool,
    valid_until: datetime | None,
) -> bool:
    normalized = normalized_summary_value(value)
    if cached_reload and (
        normalized in (None, "") or not read_deadline_active(valid_until)
    ):
        return False
    payload[field] = value
    if normalized not in (None, ""):
        keys = EVSE_SUMMARY_READ_FIELDS[field]
        payload.pop(keys.restored_until, None)
        if not using_stale:
            payload[keys.live_value] = normalized
            payload[keys.valid_until] = valid_until
        else:
            payload.pop(keys.live_value, None)
            if cached_reload:
                payload[keys.restored_until] = valid_until
                payload.pop(keys.valid_until, None)
            elif field in {"last_reported_at", "commissioned", "dlb_enabled"}:
                payload[keys.valid_until] = valid_until
    return True


def preserve_summary_readings(
    data: dict[str, dict[str, object]],
    previous: Mapping[str, Mapping[str, object]],
) -> None:
    """Keep accepted Summary fields until replaced or their source expires."""
    for serial, payload in data.items():
        latest = previous.get(serial, {})
        for field, keys in EVSE_SUMMARY_READ_FIELDS.items():
            if read_deadline_active(payload.get(keys.valid_until)) and (
                live_summary_value(payload, field) is not None
            ):
                continue
            if field == "last_reported_at" and not payload.get(
                EVSE_LAST_REPORT_FALLBACK
            ):
                core_report = charger_sample_datetime(payload.get(field))
                last_report = charger_sample_datetime(latest.get(field))
                if (
                    core_report is not None
                    and (last_report is None or core_report >= last_report)
                    and keys.valid_until not in payload
                ):
                    continue
            valid_until = latest.get(keys.valid_until)
            if (
                read_deadline_active(valid_until)
                and (value := live_summary_value(latest, field)) is not None
            ):
                payload[keys.live_value] = value
                payload[keys.valid_until] = valid_until
                payload.pop(keys.restored_until, None)
            elif read_deadline_active(until := latest.get(keys.restored_until)):
                payload[keys.restored_until] = until
                payload.pop(keys.live_value, None)
                payload.pop(keys.valid_until, None)
            else:
                continue
            payload[field] = latest[field]
            if field == "last_reported_at":
                payload.pop(EVSE_LAST_REPORT_FALLBACK, None)


class SummaryStore:
    """Cache and manage summary_v2 responses."""

    def __init__(
        self,
        client_getter: Callable[[], Any],
        *,
        site_id_getter: Callable[[], object] | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self._client_getter = client_getter
        self._site_id_getter = site_id_getter
        self._logger = logger or _LOGGER
        self._cache: tuple[float, list[dict[str, Any]], float] | None = None
        self._read_valid_until: datetime | None = None
        self._ttl: float = SUMMARY_IDLE_TTL
        self._lock = asyncio.Lock()
        self._completion_revision = 0
        self._completion_generation = -1
        self._invalidation_revision = 0
        self._stopped = False
        self._state: dict[str, object] = {
            "available": True,
            "using_stale": False,
            "failures": 0,
            "last_success_utc": None,
            "last_success_mono": None,
            "last_failure_utc": None,
            "last_error": None,
            "backoff_until": None,
            "backoff_ends_utc": None,
            "last_payload_signature": None,
        }

    def _site_ids(self, client: Any | None = None) -> tuple[object, ...]:
        site_ids: list[object] = []
        if self._site_id_getter is not None:
            try:
                site_ids.append(self._site_id_getter())
            except Exception:  # noqa: BLE001
                pass
        if client is not None:
            site_ids.append(getattr(client, "_site", None))
        return tuple(site_id for site_id in site_ids if site_id)

    def _redact_error(self, err: object, client: Any | None = None) -> str:
        return str(redact_text(err, site_ids=self._site_ids(client)))

    @property
    def ttl(self) -> float:
        """Return the current cache TTL in seconds."""
        return self._ttl

    @property
    def publication_health(self) -> tuple[bool, bool, bool]:
        """Capture source availability without acquisition clocks or retry noise."""
        return (
            bool(self._state["available"]),
            bool(self._state["using_stale"]),
            self._get_cache() is not None,
        )

    def invalidate(self) -> None:
        """Drop the cached payload."""
        self._invalidation_revision += 1
        self._cache = None
        self._read_valid_until = None

    def stop(self) -> None:
        """Retire queued readers and invalidate the current acquisition."""
        self._stopped = True
        self.invalidate()

    @property
    def observed_at(self) -> datetime | None:
        """Return when the current Summary response was accepted."""
        observed = self._state["last_success_utc"]
        return observed if isinstance(observed, datetime) else None

    def read_deadline(self) -> datetime | None:
        """Return the accepted summary cache's original freshness deadline."""
        return self._read_valid_until

    def fresh_rows(self) -> list[dict[str, Any]]:
        """Return accepted Summary rows for local publication without a request."""
        cache = self._get_cache()
        if (
            cache is None
            or self._read_valid_until is None
            or self._read_valid_until <= dt_util.utcnow()
        ):
            return []
        return cache[1]

    def capture_cooldown(self) -> ReadCooldown | None:
        return ReadCooldown.active(
            self._state["backoff_until"], int(str(self._state["failures"]))
        )

    def restore_cooldown(self, cooldown: ReadCooldown) -> None:
        """Restore the provider cooldown without restoring the response cache."""
        self._state.update(
            available=False,
            failures=cooldown.failures,
            backoff_until=cooldown.until,
            backoff_ends_utc=cooldown.utc_deadline,
        )

    def _backoff_active(self) -> bool:
        backoff_until = self._state.get("backoff_until")
        return bool(backoff_until and time.monotonic() < float(str(backoff_until)))

    def _failure_backoff_delay(self, err: Exception, failures: int) -> float:
        retry_delay = retry_after_delay(err) or 0.0
        multiplier = 2 ** min(max(failures - 1, 0), 3)
        base_delay = max(self._ttl, SUMMARY_FAILURE_BACKOFF_S)
        return float(
            max(
                retry_delay,
                min(SUMMARY_FAILURE_MAX_BACKOFF_S, base_delay * multiplier),
            )
        )

    def _get_cache(
        self,
    ) -> tuple[float, list[dict[str, Any]], float] | None:
        cache = self._cache
        if not cache:
            return None
        if isinstance(cache, tuple) and len(cache) == 3:
            ts, data, ttl = cache
            return ts, data, float(ttl)
        if isinstance(cache, tuple) and len(cache) == 2:
            ts, data = cache
            return ts, data, SUMMARY_IDLE_TTL
        return None

    def prepare_refresh(
        self, *, want_fast: bool, target_interval: float | None
    ) -> bool:
        """Update the cache TTL target and return if a refresh is required."""
        summary_ttl = SUMMARY_IDLE_TTL
        if want_fast and target_interval:
            summary_ttl = max(
                SUMMARY_ACTIVE_MIN_TTL,
                min(target_interval, SUMMARY_IDLE_TTL),
            )
        cache_info = self._get_cache()
        force = False
        if cache_info is None:
            force = True
        else:
            cache_ts, cache_data, cache_ttl = cache_info
            age = time.monotonic() - cache_ts
            # A slower poll cadence cannot extend a previously accepted sample.
            if cache_ttl > summary_ttl or age >= cache_ttl:
                force = True
            elif cache_ttl != summary_ttl and self._read_valid_until is None:
                self._cache = (cache_ts, cache_data, summary_ttl)
        self._ttl = summary_ttl
        return force

    async def async_fetch(self, *, force: bool = False) -> list[dict[str, Any]]:
        """Return the cached summary, optionally forcing a refresh."""
        if self._stopped:
            return []
        completion = self._completion_revision
        cache = self._get_cache()
        if not force and cache:
            cache_ts, cache_data, cache_ttl = cache
            if time.monotonic() - cache_ts < cache_ttl:
                return cache_data

        async with self._lock:
            if self._stopped:
                return []
            cached = self._get_cache()
            if (
                completion != self._completion_revision
                and self._completion_generation == self._invalidation_revision
            ):
                return cached[1] if cached else []
            if not force and cached:
                cache_ts, cache_data, cache_ttl = cached
                if time.monotonic() - cache_ts < cache_ttl:
                    return cache_data
            if self._backoff_active():
                self._state["using_stale"] = bool(cached)
                return cached[1] if cached else []
            client = self._client_getter()
            if client is None:
                self._logger.debug("Summary v2 fetch skipped; client unavailable")
                return cached[1] if cached else []
            revision = self._invalidation_revision
            try:
                summary = await client.summary_v2()
            except Exception as err:  # noqa: BLE001
                if revision != self._invalidation_revision:
                    current = self._get_cache()
                    return current[1] if current else []
                self._completion_revision += 1
                self._completion_generation = revision
                failures = int(str(self._state.get("failures", 0) or 0)) + 1
                delay = self._failure_backoff_delay(err, failures)
                self._state["available"] = False
                self._state["last_failure_utc"] = dt_util.utcnow()
                self._state["last_error"] = self._redact_error(err, client)
                self._state["failures"] = failures
                self._state["backoff_until"] = time.monotonic() + delay
                try:
                    self._state["backoff_ends_utc"] = dt_util.utcnow() + timedelta(
                        seconds=delay
                    )
                except Exception:
                    self._state["backoff_ends_utc"] = None
                self._state["last_payload_signature"] = (
                    err.signature_dict()
                    if isinstance(err, InvalidPayloadError)
                    else None
                )
                if cached:
                    self._state["using_stale"] = True
                    self._logger.debug(
                        "Summary v2 fetch failed; reusing cache: %s",
                        self._redact_error(err, client),
                    )
                    return cached[1]
                self._state["using_stale"] = False
                self._logger.debug(
                    "Summary v2 fetch failed: %s",
                    self._redact_error(err, client),
                )
                return []

            if revision != self._invalidation_revision:
                current = self._get_cache()
                return current[1] if current else []
            self._completion_revision += 1
            self._completion_generation = revision
            summary_list = self._as_list(summary)
            observed_at: datetime = dt_util.utcnow()
            self._cache = (time.monotonic(), summary_list, self._ttl)
            self._read_valid_until = observed_at + timedelta(seconds=self._ttl)
            self._state["available"] = True
            self._state["using_stale"] = False
            self._state["failures"] = 0
            self._state["last_error"] = None
            self._state["last_failure_utc"] = None
            self._state["backoff_until"] = None
            self._state["backoff_ends_utc"] = None
            self._state["last_payload_signature"] = None
            self._state["last_success_utc"] = observed_at
            self._state["last_success_mono"] = time.monotonic()
            return summary_list

    def _as_list(self, summary: Any) -> list[dict[str, Any]]:
        """Normalize the raw summary payload into a list."""
        if not summary:
            return []
        if isinstance(summary, list):
            return summary
        if isinstance(summary, dict):
            interim = summary.get("data")
            return interim if isinstance(interim, list) else []
        if isinstance(summary, (tuple, set)):
            return list(summary)
        return []

    def diagnostics(self) -> dict[str, object]:
        """Return payload-health diagnostics for summary_v2."""

        last_success_age = None
        last_success_mono = self._state.get("last_success_mono")
        if isinstance(last_success_mono, (int, float)):
            age = time.monotonic() - float(last_success_mono)
            if age >= 0:
                last_success_age = round(age, 3)
        last_failure_utc = self._state.get("last_failure_utc")
        last_success_utc = self._state.get("last_success_utc")
        backoff_ends_utc = self._state.get("backoff_ends_utc")
        return {
            "available": bool(self._state.get("available", True)),
            "using_stale": bool(self._state.get("using_stale", False)),
            "failures": int(str(self._state.get("failures", 0) or 0)),
            "last_error": self._state.get("last_error"),
            "backoff_active": self._backoff_active(),
            "backoff_until": self._state.get("backoff_until"),
            "backoff_ends_utc": (
                backoff_ends_utc.isoformat()
                if isinstance(backoff_ends_utc, datetime)
                else None
            ),
            "last_failure_utc": (
                last_failure_utc.isoformat()
                if isinstance(last_failure_utc, datetime)
                else None
            ),
            "last_success_utc": (
                last_success_utc.isoformat()
                if isinstance(last_success_utc, datetime)
                else None
            ),
            "last_success_age_s": last_success_age,
            "last_payload_signature": self._state.get("last_payload_signature"),
        }

    def _unique_charger_rows(
        self, rows: list[dict[str, Any]], allowed: Collection[str]
    ) -> Iterator[tuple[str, dict[str, Any]]]:
        """Match serials exactly once, including after whitespace normalization."""
        if not self._state["available"] or self._state["using_stale"]:
            return
        unique: dict[str, dict[str, Any] | None] = {}
        for serial, item in summary_charger_rows(
            (row for row in rows if isinstance(row, dict)), allowed=allowed
        ):
            unique[serial] = None if serial in unique else item
        for serial, record in unique.items():
            if record is not None:
                yield serial, record

    def fresh_charger_observations(
        self, allowed: Collection[str]
    ) -> Iterator[tuple[str, dict[str, Any], GatewayConnectivity]]:
        """Pair each tracked Summary row with its own gateway evidence."""
        received = self.observed_at
        if received is None:
            return
        for serial, record in self._unique_charger_rows(self.fresh_rows(), allowed):
            if not record.get("isRetired"):
                yield serial, record, gateway_connectivity(record, received)

    def gateway_connectivity(self, serial: str) -> GatewayConnectivity | None:
        """Interpret one cached charger observation without fetching or retaining IDs."""
        cache = self._get_cache()
        if cache is None:
            return None
        match = next(self._unique_charger_rows(cache[1], (serial,)), None)
        if match is None:
            return None
        return gateway_connectivity(match[1], self._state["last_success_utc"])

    def gateway_publication_state(
        self, serials: Iterable[str]
    ) -> tuple[tuple[str, tuple[object, ...] | None], ...]:
        """Capture gateway evidence and its receipt from the last successful read."""
        return tuple(
            (
                serial,
                (
                    (
                        observation.connected,
                        observation.gateway_count,
                        observation.connected_count,
                        observation.last_connection,
                        observation.reported_at,
                        observation.received_at,
                    )
                    if (observation := self.gateway_connectivity(serial)) is not None
                    else None
                ),
            )
            for serial in sorted(serials)
        )
