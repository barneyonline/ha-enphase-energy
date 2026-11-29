"""Manage EVSE runtime state, polling, and charger control side effects."""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from dataclasses import dataclass
from datetime import datetime
from datetime import timedelta
from datetime import timezone as _tz
from collections.abc import Awaitable, Iterable, Mapping
from typing import TYPE_CHECKING, TypeVar, cast

import aiohttp

from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util

from .api import (
    AuthSettingsUnavailable,
    ChargerConfigUnavailable,
    SchedulerUnavailable,
    runtime_read_scope,
)
from .ev_battery_preferences import preferences_for
from .control_updates import control_readback, tracked_control
from .const import (
    AUTH_APP_SETTING,
    AUTH_RFID_SETTING,
    DEFAULT_CHARGE_LEVEL_SETTING,
    DEFAULT_FAST_POLL_INTERVAL,
    DEFAULT_SLOW_POLL_INTERVAL,
    DOMAIN,
    FAST_TOGGLE_POLL_HOLD_S as FAST_TOGGLE_POLL_HOLD_S,
    GREEN_BATTERY_SETTING,
    MIN_FAST_POLL_INTERVAL,
    OPT_FAST_POLL_INTERVAL,
    OPT_FAST_WHILE_STREAMING,
    OPT_SLOW_POLL_INTERVAL,
    STORM_GUARD_CACHE_TTL,
)
from .evse_state import EVSEState, EvseControlSnapshot
from .log_redaction import redact_identifier, redact_text
from .request_metrics import request_metrics_scope
from .runtime_helpers import coerce_int, normalize_poll_intervals
from .session_history import MIN_SESSION_HISTORY_CACHE_TTL

if TYPE_CHECKING:
    from .coordinator import EnphaseCoordinator


_LOGGER = logging.getLogger(__name__)

# Enphase scheduler/config endpoints are relatively slow and may rate-limit bursts.
GREEN_BATTERY_CACHE_TTL = 300.0
AUTH_SETTINGS_CACHE_TTL = 300.0
CHARGE_MODE_CACHE_TTL = 300.0
CHARGE_MODE_CONFIRMATION_FAST_S = 600.0
CHARGER_CONFIG_CACHE_TTL = 3600.0
CHARGER_CONFIG_FAILURE_BACKOFF_S = 900.0
EVSE_TOGGLE_PENDING_HOLD_S = 15.0
EVSE_LOOKUP_CONCURRENCY = 5
CHARGE_MODE_PREFERENCE_MAP: dict[str, str] = {
    "MANUAL": "MANUAL_CHARGING",
    "MANUAL_CHARGING": "MANUAL_CHARGING",
    "SCHEDULED": "SCHEDULED_CHARGING",
    "SCHEDULED_CHARGING": "SCHEDULED_CHARGING",
    "GREEN": "GREEN_CHARGING",
    "GREEN_CHARGING": "GREEN_CHARGING",
    "SMART": "SMART_CHARGING",
    "SMART_CHARGING": "SMART_CHARGING",
}
EFFECTIVE_CHARGE_MODE_INTEGER_MAP: dict[int, str] = {
    0: "MANUAL_CHARGING",
    1: "GREEN_CHARGING",
}
EFFECTIVE_CHARGE_MODE_VALUES: frozenset[str] = frozenset(
    {
        *CHARGE_MODE_PREFERENCE_MAP.values(),
        "IDLE",
        "IMMEDIATE",
    }
)
SUSPENDED_EVSE_STATUS = "SUSPENDED_EVSE"
AMP_RESTART_DELAY_S = 30.0
STREAMING_DEFAULT_DURATION_S = 900.0
EVSE_INACTIVE_POWER_STATUSES: frozenset[str] = frozenset(
    {"SUSPENDED", "SUSPENDED_EV", SUSPENDED_EVSE_STATUS}
)
EVSE_ACTIVE_POWER_STATUSES: frozenset[str] = frozenset({"CHARGING", "FINISHING"})
_MISSING_CHARGER_CONFIG_VALUE = object()
_LookupValueT = TypeVar("_LookupValueT")


@dataclass(slots=True)
class ChargeModeStartPreferences:
    mode: str | None = None
    include_level: bool | None = None
    strict: bool = False
    enforce_mode: str | None = None


@dataclass(slots=True)
class ChargeModeResolution:
    mode: str | None = None
    source: str | None = None


@dataclass(slots=True)
class _AmpRestartIntent:
    """Own a restart before Home Assistant eagerly executes its task."""

    owner: object | None = None


def evse_power_is_actively_charging(
    connector_status: object,
    charging: object,
    *,
    suspended_by_evse: object = False,
) -> bool:
    """Infer whether EVSE power should be treated as actively charging."""

    def _coerce_bool_like(value: object) -> bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return value != 0
        if isinstance(value, str):
            normalized = value.strip().lower()
            return normalized in {"true", "1", "yes", "y", "on"}
        return bool(value)

    if suspended_by_evse:
        return False

    status_norm = ""
    if isinstance(connector_status, str):
        status_norm = connector_status.strip().upper()

    if status_norm in EVSE_INACTIVE_POWER_STATUSES:
        return False
    if status_norm in EVSE_ACTIVE_POWER_STATUSES:
        return True
    return _coerce_bool_like(charging)


class EvseRuntime:
    def __init__(self, coordinator: EnphaseCoordinator) -> None:
        self.coordinator = coordinator
        self.state = EVSEState()
        self._lookup_semaphore = asyncio.Semaphore(EVSE_LOOKUP_CONCURRENCY)
        self._amp_restart_intents: dict[str, _AmpRestartIntent] = {}
        self._charging_command_tokens: dict[str, object] = {}
        self._charging_command_locks: dict[str, asyncio.Lock] = {}
        self._charge_mode_submitting: set[str] = set()

    @property
    def snapshot(self) -> EvseControlSnapshot:
        """Return detached user-visible command and capability state."""

        return self.state.snapshot()

    def _instance_override(self, name: str) -> object | None:
        return cast(object | None, self.coordinator.__dict__.get(name))

    async def _run_lookup_tasks(
        self,
        pending: Mapping[str, Awaitable[_LookupValueT]],
    ) -> dict[str, _LookupValueT | BaseException]:
        """Execute per-serial lookups with a shared concurrency limit."""

        if not pending:
            return {}

        async def _run(awaitable: Awaitable[_LookupValueT]) -> _LookupValueT:
            async with self._lookup_semaphore:
                return await awaitable

        wrapped = {
            sn: asyncio.create_task(
                _run(awaitable),
                name=f"{DOMAIN}_evse_lookup_{redact_identifier(sn)}",
            )
            for sn, awaitable in pending.items()
        }
        try:
            responses = await asyncio.gather(*wrapped.values(), return_exceptions=True)
        finally:
            # A queued coroutine may never enter the semaphore before cancellation.
            # Closing completed coroutines is harmless; closing the unused ones
            # releases their frames and prevents unawaited-coroutine warnings.
            for awaitable in pending.values():
                if inspect.iscoroutine(awaitable):
                    awaitable.close()
        return dict(zip(wrapped.keys(), responses, strict=False))

    def schedule_session_enrichment(
        self,
        serials: Iterable[str],
        day_local: datetime,
        *,
        max_cache_age: float | None = None,
    ) -> None:
        manager = getattr(self.coordinator, "session_history", None)
        if manager is not None:
            if max_cache_age is None:
                manager.schedule_enrichment(serials, day_local)
                return
            manager.schedule_enrichment_with_options(
                serials,
                day_local=day_local,
                max_cache_age=max_cache_age,
            )

    async def async_enrich_sessions(
        self,
        serials: Iterable[str],
        day_local: datetime,
        *,
        in_background: bool,
        max_cache_age: float | None = None,
    ) -> dict[str, list[dict[str, object]]]:
        manager = getattr(self.coordinator, "session_history", None)
        if manager is not None:
            if max_cache_age is None:
                return cast(
                    dict[str, list[dict[str, object]]],
                    await manager.async_enrich(
                        serials,
                        day_local,
                        in_background=in_background,
                    ),
                )
            return cast(
                dict[str, list[dict[str, object]]],
                await manager.async_enrich(
                    serials,
                    day_local,
                    in_background=in_background,
                    max_cache_age=max_cache_age,
                ),
            )
        return {}

    @staticmethod
    def _unique_serials(serials: Iterable[str]) -> list[str]:
        return [sn for sn in dict.fromkeys(serials) if sn]

    def sum_session_energy(self, sessions: list[dict[str, object]]) -> float:
        manager = getattr(self.coordinator, "session_history", None)
        if manager is not None:
            return float(manager.sum_energy(sessions))
        total = 0.0
        for entry in sessions or []:
            val = entry.get("energy_kwh")
            if isinstance(val, (int, float)):
                try:
                    total += float(val)
                except Exception:  # noqa: BLE001
                    continue
        return round(total, 2)

    @staticmethod
    def session_history_day(
        payload: dict[str, object],
        day_local_default: datetime,
    ) -> datetime:
        if payload.get("charging"):
            return day_local_default
        for key in ("session_end", "session_start"):
            ts_raw = payload.get(key)
            if ts_raw is None:
                continue
            try:
                ts_val = float(str(ts_raw))
            except Exception:
                ts_val = None
            if ts_val is None:
                continue
            try:
                dt_val = datetime.fromtimestamp(ts_val, tz=_tz.utc)
            except Exception:
                continue
            try:
                return cast(datetime, dt_util.as_local(dt_val))
            except Exception:
                return dt_val
        return day_local_default

    async def async_fetch_sessions_today(
        self,
        sn: str,
        *,
        day_local: datetime | None = None,
        max_cache_age: float | None = None,
    ) -> list[dict[str, object]]:
        if not sn:
            return []
        day_ref = day_local or dt_util.now()
        try:
            local_dt = dt_util.as_local(day_ref)
        except Exception:
            if day_ref.tzinfo is None:
                day_ref = day_ref.replace(tzinfo=_tz.utc)
            local_dt = dt_util.as_local(day_ref)
        day_key = local_dt.strftime("%Y-%m-%d")
        cache_key = (str(sn), day_key)
        tracked_serials = set(self.coordinator.iter_serials())
        tracked_serials.add(str(sn))
        self.prune_session_history_cache_shim(
            active_serials=tracked_serials,
            keep_day_keys={day_key},
        )
        cached = self.coordinator._session_history_cache_shim.get(cache_key)
        ttl = (
            self.coordinator._session_history_cache_ttl or MIN_SESSION_HISTORY_CACHE_TTL
        )
        if max_cache_age is not None:
            try:
                ttl = max(MIN_SESSION_HISTORY_CACHE_TTL, min(ttl, float(max_cache_age)))
            except (TypeError, ValueError):
                pass
        if cached:
            cached_ts, cached_sessions = cached
            if time.monotonic() - cached_ts < ttl:
                return cast(list[dict[str, object]], cached_sessions)
        manager = getattr(self.coordinator, "session_history", None)
        if manager is not None:
            if max_cache_age is None:
                sessions = await manager._async_fetch_sessions_today(
                    sn,
                    day_local=local_dt,
                )
            else:
                sessions = await manager._async_fetch_sessions_today(
                    sn,
                    day_local=local_dt,
                    max_cache_age=max_cache_age,
                )
        else:
            sessions = []
        self.set_session_history_cache_shim_entry(str(sn), day_key, sessions)
        return cast(list[dict[str, object]], sessions)

    @staticmethod
    def normalize_serials(serials: Iterable[str] | None) -> set[str]:
        normalized: set[str] = set()
        if serials is None:
            return normalized
        for serial in serials:
            if serial is None:
                continue
            try:
                sn = str(serial).strip()
            except Exception:  # noqa: BLE001
                continue
            if sn:
                normalized.add(sn)
        return normalized

    def retained_session_history_days(
        self, keep_day_keys: Iterable[str] | None = None
    ) -> set[str]:
        retained = {
            str(day_key).strip()
            for day_key in keep_day_keys or ()
            if day_key is not None and str(day_key).strip()
        }
        try:
            now_local = dt_util.as_local(dt_util.now())
        except Exception:
            now_local = datetime.now(tz=_tz.utc)
        day_retention = max(
            1, int(getattr(self.coordinator, "_session_history_day_retention", 1))
        )
        for day_offset in range(day_retention):
            retained.add((now_local - timedelta(days=day_offset)).strftime("%Y-%m-%d"))
        return retained

    def prune_session_history_cache_shim(
        self,
        *,
        active_serials: Iterable[str] | None,
        keep_day_keys: Iterable[str] | None = None,
    ) -> None:
        coord = self.coordinator
        if not isinstance(getattr(coord, "_session_history_cache_shim", None), dict):
            coord._session_history_cache_shim = {}
            return
        active_set = (
            None if active_serials is None else self.normalize_serials(active_serials)
        )
        retained_days = self.retained_session_history_days(keep_day_keys)
        coord._session_history_cache_shim = {
            (sn, day_key): entry
            for (sn, day_key), entry in coord._session_history_cache_shim.items()
            if day_key in retained_days and (active_set is None or sn in active_set)
        }

    def set_session_history_cache_shim_entry(
        self,
        serial: str,
        day_key: str,
        sessions: list[dict[str, object]],
    ) -> None:
        self.coordinator._session_history_cache_shim[(serial, day_key)] = (
            time.monotonic(),
            sessions,
        )
        keep_serials = self.normalize_serials(self.coordinator.iter_serials())
        keep_serials.add(serial)
        self.prune_session_history_cache_shim(
            active_serials=keep_serials,
            keep_day_keys={day_key},
        )

    def prune_serial_runtime_state(self, active_serials: Iterable[str]) -> set[str]:
        coord = self.coordinator
        keep_serials = self.normalize_serials(active_serials)
        if not bool(getattr(coord, "_devices_inventory_ready", False)):
            keep_serials.update(
                self.normalize_serials(getattr(coord, "_configured_serials", ()))
            )
        if isinstance(getattr(coord, "serials", None), set):
            coord.serials.intersection_update(keep_serials)
        else:
            coord.serials = set(keep_serials)
        serial_order = getattr(coord, "_serial_order", None)
        if isinstance(serial_order, list):
            coord._serial_order = [sn for sn in serial_order if sn in keep_serials]
        else:
            coord._serial_order = [sn for sn in keep_serials]
        self.state.prune(keep_serials)
        runtime = getattr(self.coordinator, "control_updates", None)
        if runtime:
            runtime.prune(keep_serials)
        for sn in tuple(self._charging_command_tokens):
            if sn not in keep_serials:
                self._charging_command_tokens.pop(sn)
        for sn in tuple(getattr(coord, "_amp_restart_tasks", {})):
            if sn not in keep_serials:
                self._amp_restart_intents.pop(sn, None)
                self._cancel_pending_amp_restart(sn)
        for attr_name in (
            "last_set_amps",
            "_operating_v",
            "_start_without_level_fallback",
            "_evse_feature_flags_by_serial",
            "_streaming_targets",
        ):
            cache = getattr(coord, attr_name, None)
            if not isinstance(cache, dict):
                continue
            for key in list(cache):
                key_sn = str(key).strip()
                if key_sn not in keep_serials:
                    cache.pop(key, None)
        auto_resume_tasks = getattr(coord, "_auto_resume_tasks", {})
        if isinstance(auto_resume_tasks, dict):
            for key in list(auto_resume_tasks):
                if str(key).strip() in keep_serials:
                    continue
                task = auto_resume_tasks[key]
                if task is None or task.done():
                    auto_resume_tasks.pop(key, None)
                    continue
                task.cancel()
        return keep_serials

    def prune_runtime_caches(
        self,
        *,
        active_serials: Iterable[str],
        keep_day_keys: Iterable[str] | None = None,
    ) -> None:
        keep_serials = self.prune_serial_runtime_state(active_serials)
        self.prune_session_history_cache_shim(
            active_serials=keep_serials,
            keep_day_keys=keep_day_keys,
        )
        manager = getattr(self.coordinator, "session_history", None)
        if manager is not None and hasattr(manager, "prune"):
            manager.prune(active_serials=keep_serials, keep_day_keys=keep_day_keys)
        prune_timeseries = getattr(
            getattr(self.coordinator, "evse_timeseries", None), "prune", None
        )
        if callable(prune_timeseries):
            prune_timeseries(active_serials=keep_serials)

    def sync_desired_charging(self, data: dict[str, dict[str, object]]) -> None:
        if not data:
            return
        coord = self.coordinator
        now = time.monotonic()
        for sn, info in data.items():
            sn_str = str(sn)
            charging = bool(info.get("charging"))
            desired = self.state._desired_charging.get(sn_str)
            if desired is None:
                self.state._desired_charging[sn_str] = charging
                desired = charging
            if charging:
                self.state._auto_resume_attempts.pop(sn_str, None)
                continue
            if not desired or not info.get("plugged"):
                continue
            status_raw = info.get("connector_status")
            status_norm = ""
            if isinstance(status_raw, str):
                status_norm = status_raw.strip().upper()
            if status_norm != SUSPENDED_EVSE_STATUS:
                continue
            mode_raw = info.get("charge_mode_pref") or info.get("charge_mode")
            mode = ""
            if mode_raw is not None:
                try:
                    mode = str(mode_raw).strip().upper()
                except Exception:
                    mode = ""
            if mode in {"GREEN_CHARGING", "SMART_CHARGING"}:
                _LOGGER.debug(
                    "Skipping auto-resume for charger %s because mode is %s",
                    redact_identifier(sn_str),
                    mode,
                )
                continue
            last_attempt = self.state._auto_resume_attempts.get(sn_str)
            # A suspended EVSE can report unchanged state for more than one poll.
            if last_attempt is not None and (now - last_attempt) < 120:
                continue
            self.state._auto_resume_attempts[sn_str] = now
            _LOGGER.debug(
                "Scheduling auto-resume for charger %s after connector reported %s",
                redact_identifier(sn_str),
                status_norm or "unknown",
            )
            snapshot = dict(info)
            auto_resume_tasks = getattr(coord, "_auto_resume_tasks", None)
            if not isinstance(auto_resume_tasks, dict):
                auto_resume_tasks = {}
                coord._auto_resume_tasks = auto_resume_tasks
            existing_task = auto_resume_tasks.get(sn_str)
            if existing_task is not None and not existing_task.done():
                continue
            task_name = f"enphase_ev_auto_resume_{redact_identifier(sn_str)}"
            try:
                task = coord.hass.async_create_task(
                    self.async_auto_resume(sn_str, snapshot), name=task_name
                )
            except TypeError:
                task = coord.hass.async_create_task(
                    self.async_auto_resume(sn_str, snapshot)
                )
            if not isinstance(task, asyncio.Future):
                continue
            auto_resume_tasks[sn_str] = task

            def _clear(completed: asyncio.Future[None], serial: str = sn_str) -> None:
                if auto_resume_tasks.get(serial) is completed:
                    auto_resume_tasks.pop(serial, None)

            task.add_done_callback(_clear)

    async def async_auto_resume(
        self, sn: str, snapshot: dict[str, object] | None = None
    ) -> None:
        sn_str = str(sn)
        token = self.charging_command_token(sn_str)
        with request_metrics_scope("write_followup"):
            async with self._charging_command_lock(sn_str):
                if (
                    not self._charging_command_is_current(sn_str, token)
                    or self.get_desired_charging(sn_str) is False
                ):
                    return
                await self._async_auto_resume_impl(sn_str, snapshot)

    async def _async_auto_resume_impl(
        self, sn: str, snapshot: dict[str, object] | None = None
    ) -> None:
        coord = self.coordinator
        sn_str = str(sn)
        token = self.charging_command_token(sn_str)
        try:
            current = (coord.data or {}).get(sn_str, {})
        except Exception:  # noqa: BLE001
            current = {}
        plugged_snapshot = (
            snapshot.get("plugged") if isinstance(snapshot, dict) else None
        )
        plugged = (
            plugged_snapshot if plugged_snapshot is not None else current.get("plugged")
        )
        if not plugged:
            _LOGGER.debug(
                "Auto-resume aborted for charger %s because it is not plugged in",
                redact_identifier(sn_str),
            )
            return
        amps = coord.pick_start_amps(sn_str)
        prefs = coord._charge_mode_start_preferences(sn_str)
        try:
            result = await self.async_issue_start_charging(
                sn_str,
                amps,
                prefs,
                requested_amps=None,
                expected_token=token,
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug(
                "Auto-resume start_charging failed for charger %s: %s",
                redact_identifier(sn_str),
                redact_text(err, site_ids=(coord.site_id,), identifiers=(sn_str,)),
            )
            return
        if not self._charging_command_is_current(sn_str, token):
            return
        coord.set_last_set_amps(sn_str, amps)
        if isinstance(result, dict) and result.get("status") == "not_ready":
            _LOGGER.debug(
                "Auto-resume start_charging for charger %s returned not_ready; will retry later",
                redact_identifier(sn_str),
            )
            return
        if prefs.enforce_mode:
            await coord._ensure_charge_mode(sn_str, prefs.enforce_mode)
        if not self._charging_command_is_current(sn_str, token):
            return
        _LOGGER.info(
            "Auto-resume start_charging issued for charger %s after suspension",
            redact_identifier(sn_str),
        )
        coord.set_charging_expectation(sn_str, True, hold_for=120)
        coord.kick_fast(120)
        await coord.async_request_refresh()

    def determine_polling_state(
        self, data: dict[str, dict[str, object]]
    ) -> dict[str, object]:
        coord = self.coordinator
        charging_now = any(v.get("charging") for v in data.values()) if data else False
        want_fast = charging_now or (
            getattr(
                getattr(coord, "battery_runtime", None), "profile_readback_fast", False
            )
            is True
        )
        runtime = getattr(coord, "control_updates", None)
        if runtime and any(
            update.status == "pending" for update in runtime.updates.values()
        ):
            want_fast = True
        now_mono = time.monotonic()
        if any(
            now_mono - requested_at < CHARGE_MODE_CONFIRMATION_FAST_S
            for _mode, requested_at in self.state._charge_mode_pending.values()
        ):
            want_fast = True
        if coord._fast_until and now_mono < coord._fast_until:
            want_fast = True
        fast_stream_enabled = True
        if coord.config_entry is not None:
            try:
                fast_stream_enabled = bool(
                    coord.config_entry.options.get(OPT_FAST_WHILE_STREAMING, True)
                )
            except Exception:
                fast_stream_enabled = True
        if self.streaming_active() and fast_stream_enabled:
            want_fast = True
        fast_opt = None
        if coord.config_entry is not None:
            fast_opt = coord.config_entry.options.get(OPT_FAST_POLL_INTERVAL)
        fast_configured = fast_opt is not None
        try:
            int(fast_opt) if fast_opt is not None else DEFAULT_FAST_POLL_INTERVAL
        except Exception:
            fast_configured = False
        slow_default = getattr(
            coord,
            "_configured_slow_poll_interval",
            DEFAULT_SLOW_POLL_INTERVAL,
        )
        slow_opt = None
        if coord.config_entry is not None:
            slow_opt = coord.config_entry.options.get(OPT_SLOW_POLL_INTERVAL)
        fast = max(
            MIN_FAST_POLL_INTERVAL,
            coerce_int(fast_opt, default=DEFAULT_FAST_POLL_INTERVAL),
        )
        slow_default_value = coerce_int(
            slow_default,
            default=DEFAULT_SLOW_POLL_INTERVAL,
        )
        if slow_opt is not None:
            _fast, slow = normalize_poll_intervals(
                fast,
                slow_opt,
                fast_default=fast,
                slow_default=slow_default_value,
            )
        elif fast_opt is not None:
            slow = max(slow_default_value, fast)
        else:
            slow = max(1, slow_default_value)
        target = fast if want_fast else slow
        return {
            "charging_now": charging_now,
            "want_fast": want_fast,
            "fast": fast,
            "slow": slow,
            "target": target,
            "fast_configured": fast_configured,
        }

    async def async_resolve_charge_modes(
        self, serials: Iterable[str]
    ) -> dict[str, ChargeModeResolution]:
        results = self.resolve_cached_charge_modes(serials)
        pending: dict[str, Awaitable[str | None]] = {}
        for sn in self.charge_mode_lookup_candidates(serials):
            pending[sn] = self.async_get_charge_mode(sn)
        if pending:
            coord = self.coordinator
            for sn, response in (await self._run_lookup_tasks(pending)).items():
                if isinstance(response, BaseException):
                    _LOGGER.debug(
                        "Charge mode lookup failed for %s: %s",
                        redact_identifier(sn),
                        redact_text(
                            response,
                            site_ids=(coord.site_id,),
                            identifiers=(sn,),
                        ),
                    )
                    results[sn] = ChargeModeResolution(source="lookup_failed")
                    continue
                if response:
                    results[sn] = ChargeModeResolution(response, "scheduler_endpoint")
        return results

    @tracked_control(
        "charging",
        arguments=(),
        serial_argument="sn",
        supersede=True,
        fixed_enabled=True,
    )
    async def async_start_charging(
        self,
        sn: str,
        *,
        requested_amps: int | float | str | None = None,
        connector_id: int | None = 1,
        hold_seconds: float = 90.0,
        allow_unplugged: bool = False,
        fallback_amps: int | float | str | None = None,
    ) -> object:
        coord = self.coordinator
        sn_str = str(sn)
        superseded_command = self._begin_charging_command(sn_str)
        token = self.charging_command_token(sn_str)
        async with self._charging_command_lock(sn_str):
            if not self._charging_command_is_current(sn_str, token):
                return {"status": "superseded"}
            if not allow_unplugged:
                coord.require_plugged(sn_str)
            try:
                data = (coord.data or {}).get(sn_str, {})
            except Exception:
                data = {}
            if (
                requested_amps is None
                and not superseded_command
                and not self._is_amp_restart_owner(sn_str)
                and self.get_desired_charging(sn_str) is not False
                and evse_power_is_actively_charging(
                    data.get("connector_status"),
                    data.get("charging"),
                    suspended_by_evse=data.get("suspended_by_evse", False),
                )
            ):
                coord.set_desired_charging(sn_str, True)
                coord.set_charging_expectation(sn_str, True, hold_for=hold_seconds)
                return {"status": "already_charging"}
            if data.get("auth_required") is True:
                display = data.get("display_name") or data.get("name") or sn_str
                _LOGGER.warning(
                    "Start charging requested for %s but session authentication is required; charging will begin after app/RFID auth completes.",
                    redact_identifier(display),
                )
            fallback = int(fallback_amps) if fallback_amps is not None else 32
            amps = coord.pick_start_amps(sn_str, requested_amps, fallback=fallback)
            prefs = coord._charge_mode_start_preferences(sn_str)
            result = await self.async_issue_start_charging(
                sn_str,
                amps,
                prefs,
                connector_id=connector_id,
                requested_amps=requested_amps,
                expected_token=token,
            )
            if not self._charging_command_is_current(sn_str, token):
                return {"status": "superseded"}
            runtime = getattr(coord, "control_updates", None)
            if runtime:
                runtime.invalidate_observations("charging", sn_str)
            coord.set_last_set_amps(sn_str, amps)
            if isinstance(result, dict) and result.get("status") == "not_ready":
                coord.set_desired_charging(sn_str, False)
                return result
            await coord.async_start_streaming(
                manual=False, serial=sn_str, expected_state=True
            )
            if not self._charging_command_is_current(sn_str, token):
                return {"status": "superseded"}
            coord.set_desired_charging(sn_str, True)
            coord.set_charging_expectation(sn_str, True, hold_for=hold_seconds)
            coord.kick_fast(int(hold_seconds))
            if prefs.enforce_mode:
                await coord._ensure_charge_mode(sn_str, prefs.enforce_mode)
            if not self._charging_command_is_current(sn_str, token):
                return {"status": "superseded"}
            await coord.async_request_refresh()
            return result

    async def async_issue_start_charging(
        self,
        sn: str,
        amps: int,
        prefs: ChargeModeStartPreferences,
        *,
        connector_id: int | None = 1,
        requested_amps: int | float | str | None = None,
        expected_token: object | None = None,
    ) -> object:
        coord = self.coordinator
        sn_str = str(sn)
        connector = connector_id if connector_id is not None else 1
        fallback_cache = getattr(coord, "_start_without_level_fallback", None)
        degraded = bool(
            requested_amps is None
            and prefs.include_level is True
            and not prefs.strict
            and isinstance(fallback_cache, dict)
            and fallback_cache.get(sn_str)
        )
        include_level = False if degraded else prefs.include_level
        # Keep explicit setpoint requests strict so service/action calls do not
        # silently fall back to a no-level start and misreport the applied amps.
        strict_preference = prefs.strict or (
            requested_amps is not None and prefs.include_level is True
        )
        if degraded:
            strict_preference = True
        try:
            result = await coord.client.start_charging(
                sn_str,
                amps,
                connector,
                include_level=include_level,
                strict_preference=strict_preference,
            )
        except aiohttp.ClientResponseError as err:
            if expected_token is not None and not self._charging_command_is_current(
                sn_str, expected_token
            ):
                return {"status": "superseded"}
            if (
                requested_amps is None
                and include_level is True
                and not strict_preference
                and err.status == 500
                and (
                    getattr(err, "enphase_invalid_charge_level", False)
                    or "invalid charge level" in str(err.message or "").lower()
                )
            ):
                # Some chargers reject starts with a charge level when no explicit
                # setpoint was requested, but accept the same command without it.
                result = await coord.client.start_charging(
                    sn_str,
                    amps,
                    connector,
                    include_level=False,
                    strict_preference=True,
                )
                if not isinstance(fallback_cache, dict):
                    fallback_cache = {}
                    coord._start_without_level_fallback = fallback_cache
                fallback_cache[sn_str] = True
                return result
            if 400 <= err.status < 500:
                raise ServiceValidationError(
                    f"Start charging was rejected by Enphase (HTTP {err.status}).",
                    translation_domain=DOMAIN,
                    translation_key="start_charging_rejected",
                    translation_placeholders={"status": str(err.status)},
                ) from err
            raise
        if include_level is True and prefs.include_level is True:
            if isinstance(fallback_cache, dict):
                fallback_cache.pop(sn_str, None)
        return result

    @tracked_control(
        "charging",
        arguments=(),
        serial_argument="sn",
        supersede=True,
        fixed_enabled=False,
    )
    async def async_stop_charging(
        self,
        sn: str,
        *,
        hold_seconds: float = 90.0,
        fast_seconds: int = 60,
        allow_unplugged: bool = True,
    ) -> object:
        coord = self.coordinator
        sn_str = str(sn)
        self._begin_charging_command(sn_str)
        token = self.charging_command_token(sn_str)
        async with self._charging_command_lock(sn_str):
            if not self._charging_command_is_current(sn_str, token):
                return {"status": "superseded"}
            prefs = coord._charge_mode_start_preferences(sn_str)
            if not allow_unplugged:
                coord.require_plugged(sn_str)
            result = await coord.client.stop_charging(sn_str)
            if not self._charging_command_is_current(sn_str, token):
                return {"status": "superseded"}
            runtime = getattr(coord, "control_updates", None)
            if runtime:
                runtime.invalidate_observations("charging", sn_str)
            await coord.async_start_streaming(
                manual=False, serial=sn_str, expected_state=False
            )
            if not self._charging_command_is_current(sn_str, token):
                return {"status": "superseded"}
            coord.set_desired_charging(sn_str, False)
            coord.set_charging_expectation(sn_str, False, hold_for=hold_seconds)
            coord.kick_fast(fast_seconds)
            if prefs.enforce_mode == "SCHEDULED_CHARGING":
                await coord._ensure_charge_mode(sn_str, prefs.enforce_mode)
            if not self._charging_command_is_current(sn_str, token):
                return {"status": "superseded"}
            await coord.async_request_refresh()
            return result

    def invalidate_amp_restart_intents(self) -> None:
        """Invalidate delayed commands before lifecycle task cancellation."""
        self._amp_restart_intents.clear()
        self._charging_command_tokens.clear()

    def charging_command_token(self, sn: str) -> object:
        """Identify the latest explicit command for one charger."""
        return self._charging_command_tokens.setdefault(str(sn), object())

    def _charging_command_lock(self, sn: str) -> asyncio.Lock:
        """Serialize cloud commands, retaining locks while older calls may wait."""
        return self._charging_command_locks.setdefault(sn, asyncio.Lock())

    def _charging_command_active(self, sn: str) -> bool:
        lock = self._charging_command_locks.get(sn)
        return lock is not None and lock.locked()

    def _charging_command_is_current(self, sn: str, token: object) -> bool:
        return self._charging_command_tokens.get(sn) is token

    def _is_amp_restart_owner(self, sn: str) -> bool:
        intent = self._amp_restart_intents.get(sn)
        return intent is not None and intent.owner is asyncio.current_task()

    def _begin_charging_command(self, sn: str) -> bool:
        """Record explicit intent without counting a restart's own commands."""
        if self._is_amp_restart_owner(sn):
            return False
        self._charging_command_tokens[sn] = object()
        superseded_restart = self._cancel_pending_amp_restart(sn)
        return superseded_restart or self._charging_command_active(sn)

    def _cancel_pending_amp_restart(self, sn: str) -> bool:
        """Let a newer explicit command supersede a queued amp restart."""
        task = getattr(self.coordinator, "_amp_restart_tasks", {}).get(sn)
        # The restart's own stop/start commands belong to the same intent.
        if task is None or task is asyncio.current_task():
            return False
        self.coordinator._amp_restart_tasks.pop(sn, None)
        self._amp_restart_intents.pop(sn, None)
        if not task.done() and not self._charging_command_active(sn):
            task.cancel()
        return True

    def schedule_amp_restart(
        self,
        sn: str,
        delay: float = AMP_RESTART_DELAY_S,
        *,
        expected_token: object | None = None,
    ) -> None:
        coord = self.coordinator
        sn_str = str(sn)
        if (
            expected_token is not None
            and self.charging_command_token(sn_str) is not expected_token
        ):
            return
        existing = coord._amp_restart_tasks.pop(sn_str, None)
        if (
            existing
            and not existing.done()
            and not self._charging_command_active(sn_str)
        ):
            existing.cancel()
        # HA may start tasks eagerly, before async_create_task returns.
        # Publish intent before creating the task so its first await can see it.
        self._amp_restart_intents[sn_str] = _AmpRestartIntent()
        restart = self._instance_override("_async_restart_after_amp_change")
        if not callable(restart):
            restart = self.async_restart_after_amp_change
        try:
            task = coord.hass.async_create_task(
                restart(sn_str, delay),
                name=f"enphase_ev_amp_restart_{redact_identifier(sn_str)}",
            )
        except TypeError:
            task = coord.hass.async_create_task(restart(sn_str, delay))
        coord._amp_restart_tasks[sn_str] = task
        coord.track_entry_background_task(task)

        def _cleanup(_: object) -> None:
            stored = coord._amp_restart_tasks.get(sn_str)
            if stored is task:
                coord._amp_restart_tasks.pop(sn_str, None)
                self._amp_restart_intents.pop(sn_str, None)

        task.add_done_callback(_cleanup)

    async def async_restart_after_amp_change(self, sn: str, delay: float) -> None:
        coord = self.coordinator
        sn_str = str(sn)
        intent = self._amp_restart_intents.get(sn_str)
        if intent is not None:
            intent.owner = asyncio.current_task()
        try:
            delay_s = max(0.0, float(delay))
        except Exception:  # noqa: BLE001
            delay_s = AMP_RESTART_DELAY_S
        fast_seconds = max(60, int(delay_s) if delay_s else 60)
        stop_hold = max(90.0, delay_s)
        # The Enphase app applies amp changes by restarting the active session.
        try:
            await coord.async_stop_charging(
                sn_str,
                hold_seconds=stop_hold,
                fast_seconds=fast_seconds,
                allow_unplugged=True,
            )
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug(
                "Amp restart stop failed for charger %s: %s",
                redact_identifier(sn_str),
                redact_text(err, site_ids=(coord.site_id,), identifiers=(sn_str,)),
            )
            return
        if intent is not None and self._amp_restart_intents.get(sn_str) is not intent:
            return
        if delay_s:
            try:
                await asyncio.sleep(delay_s)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                return
        # Recheck ownership even if a dependency suppressed task cancellation.
        if intent is not None and self._amp_restart_intents.get(sn_str) is not intent:
            return
        try:
            await coord.async_start_charging(sn_str)
        except asyncio.CancelledError:
            raise
        except ServiceValidationError as err:
            reason = "validation error"
            key = getattr(err, "translation_key", "") or ""
            if "charger_not_plugged" in key:
                reason = "not plugged in"
            elif "auth_required" in key:
                reason = "authentication required"
            _LOGGER.debug(
                "Amp restart aborted for charger %s because %s",
                redact_identifier(sn_str),
                reason,
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug(
                "Amp restart start_charging failed for charger %s: %s",
                redact_identifier(sn_str),
                redact_text(err, site_ids=(coord.site_id,), identifiers=(sn_str,)),
            )

    def kick_fast(self, seconds: int = 60) -> None:
        try:
            sec = int(seconds)
        except Exception:
            sec = 60
        self.coordinator._fast_until = time.monotonic() + max(1, sec)

    def streaming_active(self) -> bool:
        coord = self.coordinator
        if not coord._streaming:
            return False
        if coord._streaming_until is None:
            return True
        now = time.monotonic()
        if now >= coord._streaming_until:
            self.clear_streaming_state()
            return False
        return True

    def clear_streaming_state(self) -> None:
        coord = self.coordinator
        coord._streaming = False
        coord._streaming_until = None
        coord._streaming_manual = False
        coord._streaming_targets.clear()

    @staticmethod
    def streaming_response_ok(response: object) -> bool:
        if not isinstance(response, dict):
            return True
        status = response.get("status")
        if status is None:
            return True
        status_norm = str(status).strip().lower()
        return status_norm in ("accepted", "ok", "success")

    @staticmethod
    def streaming_duration_s(response: object) -> float:
        duration = STREAMING_DEFAULT_DURATION_S
        if isinstance(response, dict):
            raw = response.get("duration_s")
            if raw is not None:
                try:
                    duration = float(raw)
                except Exception:
                    duration = STREAMING_DEFAULT_DURATION_S
        return max(1.0, duration)

    async def async_start_streaming(
        self,
        *,
        manual: bool = False,
        serial: str | None = None,
        expected_state: bool | None = None,
    ) -> None:
        coord = self.coordinator
        was_active = self.streaming_active()
        if not manual and coord._streaming_manual:
            return
        response = None
        start_ok = False
        try:
            response = await coord.client.start_live_stream()
        except Exception as err:  # noqa: BLE001
            if not was_active:
                _LOGGER.debug(
                    "Live stream start failed: %s",
                    redact_text(err, site_ids=(coord.site_id,)),
                )
                return
        else:
            start_ok = self.streaming_response_ok(response)
            if not start_ok and not was_active:
                _LOGGER.debug(
                    "Live stream start rejected: %s",
                    redact_text(response, site_ids=(coord.site_id,)),
                )
                return
        if start_ok:
            duration = self.streaming_duration_s(response)
            coord._streaming = True
            coord._streaming_until = time.monotonic() + duration
        if manual:
            coord._streaming_manual = True
            coord._streaming_targets.clear()
        elif (self.streaming_active() or was_active) and serial is not None:
            if expected_state is not None:
                coord._streaming_targets[str(serial)] = bool(expected_state)

    async def async_stop_streaming(self, *, manual: bool = False) -> None:
        coord = self.coordinator
        active = self.streaming_active()
        if not manual and coord._streaming_manual:
            return
        if not manual and not active:
            return
        try:
            await coord.client.stop_live_stream()
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug(
                "Live stream stop failed: %s",
                redact_text(err, site_ids=(coord.site_id,)),
            )
        self.clear_streaming_state()

    def schedule_stream_stop(self, *, force: bool = False) -> None:
        coord = self.coordinator
        existing = coord._streaming_stop_task
        if existing and not existing.done():
            return

        async def _runner() -> None:
            if force:
                try:
                    await coord.client.stop_live_stream()
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug(
                        "Live stream stop failed: %s",
                        redact_text(err, site_ids=(coord.site_id,)),
                    )
                self.clear_streaming_state()
            else:
                await coord.async_stop_streaming()

        try:
            task = coord.hass.async_create_task(
                _runner(), name="enphase_ev_stop_stream"
            )
        except TypeError:
            task = coord.hass.async_create_task(_runner())
        coord._streaming_stop_task = task

        def _cleanup(task: asyncio.Task[None]) -> None:
            if coord._streaming_stop_task is task:
                coord._streaming_stop_task = None

        task.add_done_callback(_cleanup)

    def record_actual_charging(self, sn: str, charging: bool | None) -> None:
        coord = self.coordinator
        sn_str = str(sn)
        if charging is None:
            self.state._last_actual_charging.pop(sn_str, None)
            return
        previous = self.state._last_actual_charging.get(sn_str)
        if previous is not None and previous != charging:
            coord.kick_fast(FAST_TOGGLE_POLL_HOLD_S)
        self.state._last_actual_charging[sn_str] = charging
        if not coord._streaming_manual and self.streaming_active():
            expected = coord._streaming_targets.get(sn_str)
            if expected is not None and charging == expected:
                coord._streaming_targets.pop(sn_str, None)
                if not coord._streaming_targets:
                    coord._streaming = False
                    coord._streaming_until = None
                    coord._schedule_stream_stop(force=True)

    def set_charging_expectation(
        self,
        sn: str,
        should_charge: bool,
        hold_for: float = 90.0,
    ) -> None:
        sn_str = str(sn)
        try:
            hold = float(hold_for)
        except Exception:
            hold = 90.0
        if hold <= 0:
            self.state._pending_charging.pop(sn_str, None)
            return
        expires = time.monotonic() + hold
        self.state._pending_charging[sn_str] = (bool(should_charge), expires)

    def slow_interval_floor(self) -> int:
        coord = self.coordinator
        fast_floor = DEFAULT_FAST_POLL_INTERVAL
        slow_floor = DEFAULT_SLOW_POLL_INTERVAL
        if coord.config_entry is not None:
            fast_floor, slow_floor = normalize_poll_intervals(
                coord.config_entry.options.get(
                    OPT_FAST_POLL_INTERVAL,
                    DEFAULT_FAST_POLL_INTERVAL,
                ),
                coord.config_entry.options.get(
                    OPT_SLOW_POLL_INTERVAL,
                    DEFAULT_SLOW_POLL_INTERVAL,
                ),
            )
        if coord.update_interval:
            try:
                slow_floor = max(slow_floor, int(coord.update_interval.total_seconds()))
            except Exception:
                pass
        # Home Assistant's coordinator interval remains the lower bound for slow mode.
        _, slow_floor = normalize_poll_intervals(fast_floor, slow_floor)
        return int(slow_floor)

    def set_last_set_amps(self, sn: str, amps: int) -> None:
        safe = self.apply_amp_limits(str(sn), amps)
        self.coordinator.last_set_amps[str(sn)] = safe

    def require_plugged(self, sn: str) -> None:
        coord = self.coordinator
        try:
            data = (coord.data or {}).get(str(sn), {})
        except Exception:
            data = {}
        if data.get("plugged") is True:
            return
        display = data.get("display_name") or data.get("name") or sn
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="charger_not_plugged",
            translation_placeholders={"name": str(display)},
        )

    def ensure_serial_tracked(self, serial: str) -> bool:
        coord = self.coordinator
        if not hasattr(coord, "serials") or coord.serials is None:
            coord.serials = set()
        if not hasattr(coord, "_serial_order") or coord._serial_order is None:
            coord._serial_order = []
        if serial is None:
            return False
        try:
            sn = str(serial).strip()
        except Exception:
            return False
        if not sn:
            return False
        if sn not in coord.serials:
            coord.serials.add(sn)
            if sn not in coord._serial_order:
                coord._serial_order.append(sn)
            _LOGGER.info(
                "Discovered Enphase charger serial=%s during update",
                redact_identifier(sn),
            )
            return True
        if sn not in coord._serial_order:
            coord._serial_order.append(sn)
        return False

    def get_desired_charging(self, sn: str) -> bool | None:
        desired = self.state._desired_charging.get(str(sn))
        return desired if isinstance(desired, bool) else None

    def set_desired_charging(self, sn: str, desired: bool | None) -> None:
        sn_str = str(sn)
        if desired is None:
            self.state._desired_charging.pop(sn_str, None)
            return
        self.state._desired_charging[sn_str] = bool(desired)

    @staticmethod
    def coerce_amp(value: object) -> int | None:
        if value is None:
            return None
        try:
            if isinstance(value, str):
                stripped = value.strip()
                if not stripped:
                    return None
                return int(float(stripped))
            if isinstance(value, (int, float)):
                return int(float(value))
        except Exception:
            return None
        return None

    def amp_limits(self, sn: str) -> tuple[int | None, int | None]:
        try:
            data = (self.coordinator.data or {}).get(str(sn))
        except Exception:
            data = None
        data = data or {}
        min_amp = self.coerce_amp(data.get("min_amp"))
        max_amp = self.coerce_amp(data.get("max_amp"))
        if min_amp is not None and max_amp is not None and max_amp < min_amp:
            max_amp = min_amp
        return min_amp, max_amp

    def apply_amp_limits(self, sn: str, amps: int | float | str | None) -> int:
        value = self.coerce_amp(amps)
        if value is None:
            value = 32
        min_amp, max_amp = self.amp_limits(sn)
        if max_amp is not None and value > max_amp:
            value = max_amp
        if min_amp is not None and value < min_amp:
            value = min_amp
        return value

    def pick_start_amps(
        self,
        sn: str,
        requested: int | float | str | None = None,
        fallback: int = 32,
    ) -> int:
        sn_str = str(sn)
        candidates: list[int | float | str | None] = []
        if requested is not None:
            candidates.append(requested)
        candidates.append(self.coordinator.last_set_amps.get(sn_str))
        try:
            data = (self.coordinator.data or {}).get(sn_str)
        except Exception:
            data = None
        data = data or {}
        for key in ("charging_level", "session_charge_level"):
            if key in data:
                raw_candidate = data.get(key)
                if isinstance(raw_candidate, (int, float, str)):
                    candidates.append(raw_candidate)
        candidates.append(fallback)
        for candidate in candidates:
            coerced = self.coerce_amp(candidate)
            if coerced is not None:
                return self.apply_amp_limits(sn_str, coerced)
        return self.apply_amp_limits(sn_str, fallback)

    def control_pending(self, control: str, sn: str) -> bool:
        runtime = getattr(self.coordinator, "control_updates", None)
        return bool(
            runtime
            and (update := runtime.updates.get((control, sn)))
            and update.status == "pending"
        )

    def charge_mode_confirmation_active(self, sn: str) -> bool:
        pending = self.state._charge_mode_pending.get(sn)
        return bool(
            pending and time.monotonic() - pending[1] < CHARGE_MODE_CONFIRMATION_FAST_S
        )

    @control_readback("evse:charge_mode")
    async def async_get_charge_mode(self, sn: str) -> str | None:
        pending = self.state._charge_mode_pending.get(sn)
        cached = self.cached_charge_mode_preference(sn)
        if sn in self._charge_mode_submitting or (
            cached is not None and not self.charge_mode_confirmation_active(sn)
        ):
            return cached
        now = time.monotonic()
        try:
            mode = self.normalize_charge_mode_preference(
                await self.coordinator.client.charge_mode(sn)
            )
        except SchedulerUnavailable as err:
            self.coordinator.note_scheduler_unavailable(err)
            return None
        except Exception:
            mode = None
        # A lookup started before a write cannot confirm or overwrite that write.
        if self.state._charge_mode_pending.get(sn) is not pending:
            return None
        if mode:
            self.coordinator.mark_scheduler_available()
            self.state._charge_mode_cache[sn] = (mode, now)
            if pending is not None and mode == pending[0]:
                self.state._charge_mode_pending.pop(sn)
        return mode

    @control_readback("evse:green_battery")
    async def async_get_green_battery_setting(
        self, sn: str
    ) -> tuple[bool | None, bool] | None:
        now = time.monotonic()
        cached = self.state._green_battery_cache.get(sn)
        if (
            cached
            and (now - cached[2] < GREEN_BATTERY_CACHE_TTL)
            and not self.control_pending("green_battery", sn)
        ):
            return cached[0], cached[1]
        try:
            settings = await self.coordinator.client.green_charging_settings(sn)
        except SchedulerUnavailable as err:
            self.coordinator.note_scheduler_unavailable(err)
            return None
        except Exception:
            return None
        self.coordinator.mark_scheduler_available()
        enabled: bool | None = None
        supported = False

        def _as_bool(value: object) -> bool | None:
            if value is None:
                return None
            if isinstance(value, bool):
                return value
            if isinstance(value, (int, float)):
                return value != 0
            if isinstance(value, str):
                normalized = value.strip().lower()
                if normalized in ("true", "1", "yes", "y"):
                    return True
                if normalized in ("false", "0", "no", "n"):
                    return False
            return None

        if isinstance(settings, list):
            for item in settings:
                if not isinstance(item, dict):
                    continue
                if item.get("chargerSettingName") != GREEN_BATTERY_SETTING:
                    continue
                supported = True
                enabled = _as_bool(item.get("enabled"))
                break
        self.state._green_battery_cache[sn] = (enabled, supported, now)
        return enabled, supported

    @control_readback("evse:app_authentication")
    async def async_get_auth_settings(
        self, sn: str
    ) -> tuple[bool | None, bool | None, bool, bool] | None:
        coord = self.coordinator
        now = time.monotonic()
        cached = self.state._auth_settings_cache.get(sn)
        if (
            cached
            and (now - cached[4] < AUTH_SETTINGS_CACHE_TTL)
            and not self.control_pending("app_authentication", sn)
        ):
            return cached[0], cached[1], cached[2], cached[3]
        if coord._auth_settings_backoff_active():
            # Unsupported auth endpoints are treated as transient so older
            # installs keep working.
            if cached:
                return cached[0], cached[1], cached[2], cached[3]
            return None
        try:
            settings = await coord.client.charger_auth_settings(sn)
        except AuthSettingsUnavailable as err:
            coord.note_auth_settings_unavailable(err)
            return None
        except Exception:
            return None
        app_enabled: bool | None = None
        rfid_enabled: bool | None = None
        app_supported = False
        rfid_supported = False

        def _coerce(value: object) -> bool | None:
            if value is None:
                return None
            if isinstance(value, bool):
                return value
            if isinstance(value, (int, float)):
                return value != 0
            if isinstance(value, str):
                normalized = value.strip().lower()
                if normalized in (
                    "true",
                    "1",
                    "yes",
                    "y",
                    "enabled",
                    "enable",
                    "on",
                ):
                    return True
                if normalized in (
                    "false",
                    "0",
                    "no",
                    "n",
                    "disabled",
                    "disable",
                    "off",
                    "",
                ):
                    return False
            return None

        if isinstance(settings, list):
            for item in settings:
                if not isinstance(item, dict):
                    continue
                key: object = item.get("key")
                raw = item.get("value")
                if raw is None:
                    raw = item.get("reqValue")
                if raw is None and ("value" in item or "reqValue" in item):
                    raw = False
                if key == AUTH_APP_SETTING:
                    app_supported = True
                    app_enabled = _coerce(raw)
                elif key == AUTH_RFID_SETTING:
                    rfid_supported = True
                    rfid_enabled = _coerce(raw)
        if not app_supported and not rfid_supported:
            return None
        coord.mark_auth_settings_available()
        self.state._auth_settings_cache[sn] = (
            app_enabled,
            rfid_enabled,
            app_supported,
            rfid_supported,
            now,
        )
        return app_enabled, rfid_enabled, app_supported, rfid_supported

    @control_readback("evse:default_charge_level")
    async def async_get_charger_config(
        self,
        sn: str,
        *,
        keys: Iterable[str],
    ) -> dict[str, object] | None:
        coord = self.coordinator
        now = time.monotonic()
        requested: list[str] = []
        seen: set[str] = set()
        for key in keys:
            try:
                key_text = str(key).strip()
            except Exception:
                continue
            if not key_text or key_text in seen:
                continue
            seen.add(key_text)
            requested.append(key_text)
        if not requested:
            return {}

        cached = self.state._charger_config_cache.get(sn)
        cached_values: dict[str, object] = {}
        cache_fresh = False
        if (
            cached
            and (now - cached[1] < CHARGER_CONFIG_CACHE_TTL)
            and not self.control_pending("default_charge_level", sn)
        ):
            cache_fresh = True
            cached_values = dict(cached[0])
            if all(key in cached_values for key in requested):
                return {
                    key: cached_values[key]
                    for key in requested
                    if cached_values[key] is not _MISSING_CHARGER_CONFIG_VALUE
                }
        elif cached:
            cached_values = dict(cached[0])

        backoff_until = self.state._charger_config_backoff_until.get(sn)
        if backoff_until is not None and backoff_until > now:
            if cache_fresh:
                return {
                    key: cached_values[key]
                    for key in requested
                    if (
                        key in cached_values
                        and cached_values[key] is not _MISSING_CHARGER_CONFIG_VALUE
                    )
                }
            return None

        try:
            with runtime_read_scope(lambda: coord.runtime_active):
                settings = await coord.client.charger_config(sn, requested)
        except Exception:
            self.state._charger_config_backoff_until[sn] = (
                time.monotonic() + CHARGER_CONFIG_FAILURE_BACKOFF_S
            )
            if cache_fresh:
                return {
                    key: cached_values[key]
                    for key in requested
                    if (
                        key in cached_values
                        and cached_values[key] is not _MISSING_CHARGER_CONFIG_VALUE
                    )
                }
            return None

        if not isinstance(settings, list):
            self.state._charger_config_backoff_until[sn] = (
                time.monotonic() + CHARGER_CONFIG_FAILURE_BACKOFF_S
            )
            return None
        merged = dict(cached_values)
        returned_keys: set[str] = set()
        for item in settings:
            if not isinstance(item, dict):
                continue
            raw_key: object = item.get("key")
            try:
                key_text = str(raw_key).strip()
            except Exception:
                continue
            if key_text not in seen:
                continue
            returned_keys.add(key_text)
            if "value" in item:
                merged[key_text] = item.get("value")
            elif "reqValue" in item:
                merged[key_text] = item.get("reqValue")
            else:
                merged[key_text] = _MISSING_CHARGER_CONFIG_VALUE
        for key in requested:
            if key not in returned_keys:
                merged[key] = _MISSING_CHARGER_CONFIG_VALUE

        self.state._charger_config_cache[sn] = (merged, now)
        self.state._charger_config_backoff_until.pop(sn, None)
        return {
            key: merged[key]
            for key in requested
            if (key in merged and merged[key] is not _MISSING_CHARGER_CONFIG_VALUE)
        }

    def set_charge_mode_cache(self, sn: str, mode: str) -> None:
        normalized = self.normalize_charge_mode_preference(mode)
        if normalized is None:
            return
        self.state._charge_mode_cache[str(sn)] = (normalized, time.monotonic())

    def set_green_battery_cache(
        self, sn: str, enabled: bool, supported: bool = True
    ) -> None:
        self.state._green_battery_cache[str(sn)] = (
            bool(enabled),
            bool(supported),
            time.monotonic(),
        )

    def set_app_auth_cache(self, sn: str, enabled: bool) -> None:
        sn_str = str(sn)
        now = time.monotonic()
        cached = self.state._auth_settings_cache.get(sn_str)
        if cached:
            _, rfid_enabled, _app_supported, rfid_supported, _ts = cached
            self.state._auth_settings_cache[sn_str] = (
                bool(enabled),
                rfid_enabled,
                True,
                rfid_supported,
                now,
            )
            return
        self.state._auth_settings_cache[sn_str] = (
            bool(enabled),
            None,
            True,
            False,
            now,
        )

    @staticmethod
    def _coerce_charge_level(value: object) -> int | None:
        if value in (None, ""):
            return None
        try:
            return int(float(str(value).strip()))
        except Exception:  # noqa: BLE001
            return None

    def _set_evse_toggle_pending(self, attr_name: str, sn: str, enabled: bool) -> None:
        pending = getattr(self.coordinator, attr_name, None)
        if not isinstance(pending, dict):
            pending = {}
            setattr(self.coordinator, attr_name, pending)
        pending[str(sn)] = (
            bool(enabled),
            time.monotonic() + EVSE_TOGGLE_PENDING_HOLD_S,
        )

    @tracked_control("charge_mode", arguments=("mode",), serial_argument="sn")
    async def async_set_charge_mode(
        self,
        sn: str,
        mode: str,
        *,
        previous_mode: str | None = None,
    ) -> None:
        sn_str = str(sn)
        self.state._charge_mode_pending[sn_str] = (mode, time.monotonic())
        self._charge_mode_submitting.add(sn_str)
        self.coordinator.publish_runtime_state_update("charge_mode")
        accepted = False
        try:
            await self.coordinator.client.set_charge_mode(
                sn_str,
                mode,
                previous_mode=previous_mode,
            )
            accepted = True
        except SchedulerUnavailable as err:
            self.coordinator.note_scheduler_unavailable(err)
            raise
        finally:
            self._charge_mode_submitting.discard(sn_str)
            # Failed/cancelled submissions have no accepted request to confirm.
            if not accepted:
                self.state._charge_mode_pending.pop(sn_str, None)
                self.coordinator.publish_runtime_state_update("charge_mode")
        self.coordinator.mark_scheduler_available()
        await self.coordinator.async_request_refresh()

    async def async_set_green_battery_setting(self, sn: str, *, enabled: bool) -> None:
        preferences = preferences_for(self.coordinator)
        if preferences is not None:
            if preferences.seen:
                await preferences.async_update(enabled=enabled)
                return
            self.coordinator.assert_ai_managed_battery_settings_writable()
        await self._async_set_legacy_green_battery_setting(sn, enabled=enabled)

    @tracked_control("green_battery", arguments=("enabled",), serial_argument="sn")
    async def _async_set_legacy_green_battery_setting(
        self, sn: str, *, enabled: bool
    ) -> None:
        sn_str = str(sn)
        try:
            await self.coordinator.client.set_green_battery_setting(
                sn_str, enabled=enabled
            )
        except SchedulerUnavailable as err:
            self.coordinator.note_scheduler_unavailable(err)
            raise
        self.coordinator.mark_scheduler_available()
        self._set_evse_toggle_pending("_green_battery_pending", sn_str, enabled)
        await self.coordinator.async_request_refresh()

    @tracked_control("app_authentication", arguments=("enabled",), serial_argument="sn")
    async def async_set_app_authentication(self, sn: str, *, enabled: bool) -> None:
        sn_str = str(sn)
        try:
            await self.coordinator.client.set_app_authentication(
                sn_str, enabled=enabled
            )
        except AuthSettingsUnavailable as err:
            self.coordinator.note_auth_settings_unavailable(err)
            raise
        self.coordinator.mark_auth_settings_available()
        self._set_evse_toggle_pending("_app_auth_pending", sn_str, enabled)
        await self.coordinator.async_request_refresh()

    @tracked_control("default_charge_level", arguments=("amps",), serial_argument="sn")
    async def async_set_default_charge_level(self, sn: str, amps: int) -> None:
        sn_str = str(sn)
        try:
            response = await self.coordinator.client.set_default_charge_level(
                sn_str,
                int(amps),
            )
        except ChargerConfigUnavailable as err:
            raise ServiceValidationError(
                "Default charge level settings are unavailable while the Enphase "
                "service is down.",
                translation_domain=DOMAIN,
                translation_key="default_charge_level_unavailable",
            ) from err

        accepted_amps = int(amps)
        data = response.get("data") if isinstance(response, dict) else None
        if isinstance(data, list):
            for item in data:
                if not isinstance(item, dict):
                    continue
                if item.get("key") != DEFAULT_CHARGE_LEVEL_SETTING:
                    continue
                raw_value = item.get("value")
                if raw_value is None:
                    raw_value = item.get("reqValue")
                coerced = self._coerce_charge_level(raw_value)
                if coerced is not None:
                    accepted_amps = coerced
                break
        runtime = getattr(self.coordinator, "control_updates", None)
        if runtime:
            runtime.set_requested(
                "default_charge_level", {"amps": accepted_amps}, sn_str
            )
        await self.coordinator.async_request_refresh()

    async def async_resolve_green_battery_settings(
        self, serials: Iterable[str]
    ) -> dict[str, tuple[bool | None, bool]]:
        results = self.resolve_cached_green_battery_settings(serials)
        pending: dict[str, Awaitable[tuple[bool | None, bool] | None]] = {}
        for sn in self.green_battery_lookup_candidates(serials):
            pending[sn] = self.async_get_green_battery_setting(sn)
        if pending:
            coord = self.coordinator
            for sn, response in (await self._run_lookup_tasks(pending)).items():
                if isinstance(response, BaseException):
                    _LOGGER.debug(
                        "Green battery setting lookup failed for %s: %s",
                        redact_identifier(sn),
                        redact_text(
                            response,
                            site_ids=(coord.site_id,),
                            identifiers=(sn,),
                        ),
                    )
                    cached = self.state._green_battery_cache.get(sn)
                    if cached:
                        results[sn] = (cached[0], cached[1])
                    continue
                if response is None:
                    cached = self.state._green_battery_cache.get(sn)
                    if cached:
                        results[sn] = (cached[0], cached[1])
                    continue
                results[sn] = response
        return results

    async def async_resolve_auth_settings(
        self, serials: Iterable[str]
    ) -> dict[str, tuple[bool | None, bool | None, bool, bool]]:
        results = self.resolve_cached_auth_settings(serials)
        pending: dict[
            str,
            Awaitable[tuple[bool | None, bool | None, bool, bool] | None],
        ] = {}
        for sn in self.auth_settings_lookup_candidates(serials):
            pending[sn] = self.async_get_auth_settings(sn)
        if pending:
            coord = self.coordinator
            for sn, response in (await self._run_lookup_tasks(pending)).items():
                if isinstance(response, BaseException):
                    _LOGGER.debug(
                        "Auth settings lookup failed for %s: %s",
                        redact_identifier(sn),
                        redact_text(
                            response,
                            site_ids=(coord.site_id,),
                            identifiers=(sn,),
                        ),
                    )
                    cached = self.state._auth_settings_cache.get(sn)
                    if cached:
                        results[sn] = cached[0], cached[1], cached[2], cached[3]
                    continue
                if response is None:
                    cached = self.state._auth_settings_cache.get(sn)
                    if cached:
                        results[sn] = cached[0], cached[1], cached[2], cached[3]
                    continue
                results[sn] = response
        return results

    async def async_resolve_charger_config(
        self,
        serials: Iterable[str],
        *,
        keys: Iterable[str],
    ) -> dict[str, dict[str, object]]:
        coord = self.coordinator
        requested: list[str] = []
        seen: set[str] = set()
        for key in keys:
            try:
                key_text = str(key).strip()
            except Exception:
                continue
            if not key_text or key_text in seen:
                continue
            seen.add(key_text)
            requested.append(key_text)
        if not requested:
            return {}

        results = self.resolve_cached_charger_config(serials, keys=requested)
        pending: dict[str, Awaitable[dict[str, object] | None]] = {}
        for sn in self.charger_config_lookup_candidates(serials, keys=requested):
            pending[sn] = self.async_get_charger_config(sn, keys=requested)
        if pending:
            for sn, response in (await self._run_lookup_tasks(pending)).items():
                if isinstance(response, BaseException):
                    _LOGGER.debug(
                        "Charger config lookup failed for %s: %s",
                        redact_identifier(sn),
                        redact_text(
                            response,
                            site_ids=(coord.site_id,),
                            identifiers=(sn,),
                        ),
                    )
                    cached = self.state._charger_config_cache.get(sn)
                    if cached:
                        cached_values = dict(cached[0])
                        filtered = {
                            key: cached_values[key]
                            for key in requested
                            if (
                                key in cached_values
                                and cached_values[key]
                                is not _MISSING_CHARGER_CONFIG_VALUE
                            )
                        }
                        if filtered:
                            results[sn] = filtered
                    continue
                if response is not None:
                    results[sn] = response
        return results

    def resolve_cached_charge_modes(
        self,
        serials: Iterable[str],
        *,
        now: float | None = None,
    ) -> dict[str, ChargeModeResolution]:
        if now is None:
            now = time.monotonic()
        source = (
            "cache_backoff" if self.coordinator._scheduler_backoff_active() else "cache"
        )
        results: dict[str, ChargeModeResolution] = {}
        for sn in self._unique_serials(serials):
            cached = self.cached_charge_mode_preference(sn, now=now)
            if cached is not None:
                results[sn] = ChargeModeResolution(cached, source)
        return results

    def charge_mode_lookup_candidates(
        self,
        serials: Iterable[str],
        *,
        now: float | None = None,
    ) -> list[str]:
        if self.coordinator._scheduler_backoff_active():
            return []
        if now is None:
            now = time.monotonic()
        return [
            sn
            for sn in self._unique_serials(serials)
            if self.charge_mode_confirmation_active(sn)
            or self.cached_charge_mode_preference(sn, now=now) is None
        ]

    def resolve_cached_green_battery_settings(
        self,
        serials: Iterable[str],
        *,
        now: float | None = None,
    ) -> dict[str, tuple[bool | None, bool]]:
        if now is None:
            now = time.monotonic()
        results: dict[str, tuple[bool | None, bool]] = {}
        for sn in self._unique_serials(serials):
            cached = self.state._green_battery_cache.get(sn)
            if cached and (now - cached[2] < GREEN_BATTERY_CACHE_TTL):
                results[sn] = (cached[0], cached[1])
        return results

    def green_battery_lookup_candidates(
        self,
        serials: Iterable[str],
        *,
        now: float | None = None,
    ) -> list[str]:
        if self.coordinator._scheduler_backoff_active():
            return []
        if now is None:
            now = time.monotonic()
        return [
            sn
            for sn in self._unique_serials(serials)
            if self.control_pending("green_battery", sn)
            or sn not in self.resolve_cached_green_battery_settings((sn,), now=now)
        ]

    def resolve_cached_auth_settings(
        self,
        serials: Iterable[str],
        *,
        now: float | None = None,
    ) -> dict[str, tuple[bool | None, bool | None, bool, bool]]:
        if now is None:
            now = time.monotonic()
        results: dict[str, tuple[bool | None, bool | None, bool, bool]] = {}
        for sn in self._unique_serials(serials):
            cached = self.state._auth_settings_cache.get(sn)
            if cached and (now - cached[4] < AUTH_SETTINGS_CACHE_TTL):
                results[sn] = cached[0], cached[1], cached[2], cached[3]
        return results

    def auth_settings_lookup_candidates(
        self,
        serials: Iterable[str],
        *,
        now: float | None = None,
    ) -> list[str]:
        if self.coordinator._auth_settings_backoff_active():
            return []
        if now is None:
            now = time.monotonic()
        return [
            sn
            for sn in self._unique_serials(serials)
            if self.control_pending("app_authentication", sn)
            or sn not in self.resolve_cached_auth_settings((sn,), now=now)
        ]

    def resolve_cached_charger_config(
        self,
        serials: Iterable[str],
        *,
        keys: Iterable[str],
        now: float | None = None,
    ) -> dict[str, dict[str, object]]:
        if now is None:
            now = time.monotonic()
        requested = tuple(keys)
        results: dict[str, dict[str, object]] = {}
        for sn in self._unique_serials(serials):
            cached = self.state._charger_config_cache.get(sn)
            if not cached or now - cached[1] >= CHARGER_CONFIG_CACHE_TTL:
                continue
            cached_values = dict(cached[0])
            if all(key in cached_values for key in requested):
                results[sn] = {
                    key: cached_values[key]
                    for key in requested
                    if cached_values[key] is not _MISSING_CHARGER_CONFIG_VALUE
                }
        return results

    def charger_config_lookup_candidates(
        self,
        serials: Iterable[str],
        *,
        keys: Iterable[str],
        now: float | None = None,
    ) -> list[str]:
        if now is None:
            now = time.monotonic()
        requested = tuple(keys)
        cached_results = self.resolve_cached_charger_config(
            serials,
            keys=requested,
            now=now,
        )
        candidates: list[str] = []
        for sn in self._unique_serials(serials):
            if sn in cached_results and not self.control_pending(
                "default_charge_level", sn
            ):
                continue
            backoff_until = self.state._charger_config_backoff_until.get(sn)
            if backoff_until is not None and backoff_until > now:
                continue
            candidates.append(sn)
        return candidates

    def resolve_charge_mode_pref(self, sn: str) -> str | None:
        sn_str = str(sn)
        try:
            data = (self.coordinator.data or {}).get(sn_str)
        except Exception:
            data = None
        data = data or {}
        raw_mode_pref = data.get("charge_mode_pref")
        raw_mode = data.get("charge_mode")
        candidates: list[str | None] = [
            str(raw_mode_pref) if raw_mode_pref is not None else None,
            str(raw_mode) if raw_mode is not None else None,
            self.schedule_type_charge_mode_preference(data.get("schedule_type")),
        ]
        cached = self.cached_charge_mode_preference(sn_str)
        if cached is not None:
            candidates.append(cached)
        battery_profile = self.battery_profile_charge_mode_preference(sn_str)
        if battery_profile is not None:
            candidates.append(battery_profile)
        for raw in candidates:
            value = self.normalize_charge_mode_preference(raw)
            if value is not None:
                return value
        return None

    def battery_profile_charge_mode_preference(self, sn: str) -> str | None:
        coord = self.coordinator
        sn_str = str(sn)
        configured_serials = self.normalize_serials(
            getattr(coord, "_configured_serials", ())
        )
        if configured_serials:
            if len(configured_serials) != 1 or sn_str not in configured_serials:
                return None
        else:
            serials = self.normalize_serials(getattr(coord, "serials", ()))
            if len(serials) != 1 or sn_str not in serials:
                return None
        last_success = getattr(
            coord, "_battery_profile_devices_last_success_mono", None
        )
        if last_success is None:
            return None
        try:
            age = time.monotonic() - float(last_success)
            if age < 0 or age >= STORM_GUARD_CACHE_TTL:
                return None
        except Exception:
            return None
        try:
            devices = getattr(coord, "_battery_profile_devices", None)
        except Exception:
            return None
        if not isinstance(devices, list) or len(devices) != 1:
            return None
        device = devices[0]
        if not isinstance(device, dict):
            return None
        return self.normalize_charge_mode_preference(device.get("chargeMode"))

    def cached_charge_mode_preference(
        self,
        sn: str,
        *,
        now: float | None = None,
    ) -> str | None:
        cache_entry = self.state._charge_mode_cache.get(str(sn))
        if not cache_entry:
            return None
        if now is None:
            now = time.monotonic()
        if now - cache_entry[1] >= CHARGE_MODE_CACHE_TTL:
            return None
        return self.normalize_charge_mode_preference(cache_entry[0])

    @staticmethod
    def schedule_type_charge_mode_preference(schedule_type: object) -> str | None:
        if schedule_type is None:
            return None
        try:
            normalized = str(schedule_type).strip().upper()
        except Exception:
            return None
        if not normalized:
            return None
        compact = normalized.replace("_", "").replace("-", "").replace(" ", "")
        if compact == "GREENCHARGING":
            return "GREEN_CHARGING"
        return None

    @staticmethod
    def normalize_charge_mode_preference(value: object) -> str | None:
        if value is None:
            return None
        try:
            normalized = str(value).strip().upper()
        except Exception:
            return None
        if not normalized:
            return None
        return CHARGE_MODE_PREFERENCE_MAP.get(normalized)

    def normalize_effective_charge_mode(self, value: object) -> str | None:
        if isinstance(value, int) and not isinstance(value, bool):
            return EFFECTIVE_CHARGE_MODE_INTEGER_MAP.get(value)
        preferred = self.normalize_charge_mode_preference(value)
        if preferred is not None:
            return preferred
        if value is None:
            return None
        try:
            normalized = str(value).strip().upper()
        except Exception:
            return None
        if not normalized:
            return None
        if normalized.isdecimal():
            return EFFECTIVE_CHARGE_MODE_INTEGER_MAP.get(int(normalized))
        if normalized in EFFECTIVE_CHARGE_MODE_VALUES:
            return normalized
        return None

    def charge_mode_start_preferences(self, sn: str) -> ChargeModeStartPreferences:
        mode = self.resolve_charge_mode_pref(sn)
        include_level: bool | None = None
        strict = False
        enforce_mode: str | None = None
        if mode == "MANUAL_CHARGING":
            include_level = True
        elif mode == "SCHEDULED_CHARGING":
            include_level = True
            enforce_mode = "SCHEDULED_CHARGING"
        elif mode in {"GREEN_CHARGING", "SMART_CHARGING"}:
            include_level = False
            strict = True
        return ChargeModeStartPreferences(
            mode=mode,
            include_level=include_level,
            strict=strict,
            enforce_mode=enforce_mode,
        )

    async def async_ensure_charge_mode(self, sn: str, target_mode: str) -> None:
        sn_str = str(sn)
        try:
            await self.async_set_charge_mode(sn_str, target_mode)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug(
                "Failed to enforce %s charge mode for charger %s: %s",
                target_mode,
                redact_identifier(sn_str),
                redact_text(
                    err,
                    site_ids=(self.coordinator.site_id,),
                    identifiers=(sn_str,),
                ),
            )
            return
