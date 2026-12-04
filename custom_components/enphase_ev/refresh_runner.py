"""Run coordinator refresh stages while isolating optional endpoint failures."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from collections.abc import Awaitable
import logging
import time
from datetime import datetime
from datetime import timezone as _tz
from typing import TYPE_CHECKING, Callable

import aiohttp
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.util import dt as dt_util

from .api import (
    EnphaseLoginWallUnauthorized,
    InvalidPayloadError,
    OptionalEndpointUnavailable,
    enlighten_optional_read_scope,
    guarded_read_scope,
)
from .const import DOMAIN, DEFAULT_CHARGE_LEVEL_SETTING, PHASE_SWITCH_CONFIG_SETTING
from .log_redaction import redact_site_id, redact_text
from .refresh_plan import (
    DIRECTIONAL_BATTERY_WARMUP_PLAN,
    STARTUP_CURRENT_POWER_PLAN,
    STARTUP_POWER_PLAN,
    BoundRefreshCall,
    RefreshPlan,
    bind_refresh_plan,
    warmup_plan,
)
from .request_metrics import request_metrics_scope

if TYPE_CHECKING:
    from .coordinator import EnphaseCoordinator

_LOGGER = logging.getLogger(__name__)

# Optional Enphase endpoint families should not fail the whole coordinator
# refresh when their data can be marked stale and retried later.
_SKIPPABLE_REFRESH_ERRORS = (
    aiohttp.ClientError,
    asyncio.TimeoutError,
    InvalidPayloadError,
    OptionalEndpointUnavailable,
)


class _RefreshCallCancelled(Exception):
    """Signal a child refresh cancellation that should cancel sibling tasks."""


def merge_warmup_enrichment(
    baseline: dict[str, dict[str, object]],
    enriched: dict[str, dict[str, object]],
    current: dict[str, dict[str, object]],
) -> dict[str, dict[str, object]]:
    """Apply only warmup changes whose source fields have not changed meanwhile."""

    result = {serial: dict(payload) for serial, payload in current.items()}
    missing = object()
    for serial, payload in enriched.items():
        original = baseline.get(serial)
        if original is not None and serial not in current:
            # A newer authoritative inventory removed this charger.
            continue
        previous = original or {}
        target = result.setdefault(serial, {})
        for key in previous.keys() | payload.keys():
            before = previous.get(key, missing)
            after = payload.get(key, missing)
            if after == before or target.get(key, missing) != before:
                continue
            if after is missing:
                target.pop(key, None)
            else:
                target[key] = after
    return result


class RefreshRunner:
    """Execute refresh plans and startup warmup on behalf of the coordinator."""

    def __init__(self, coordinator: EnphaseCoordinator) -> None:
        self._coordinator = coordinator

    def _raise_if_retired(self) -> None:
        if not self._coordinator.runtime_active:
            raise asyncio.CancelledError

    def _warmup_site_state_available(self) -> bool:
        coordinator = self._coordinator
        vpp_runtime = getattr(coordinator, "vpp_runtime", None)
        vpp_snapshot = getattr(vpp_runtime, "snapshot", None)
        published_snapshot = getattr(coordinator, "integration_snapshot", None)
        published_vpp = getattr(published_snapshot, "vpp", None)
        if vpp_snapshot is not None and (
            (published_vpp is not None and vpp_snapshot != published_vpp)
            or (
                published_vpp is None and bool(getattr(vpp_runtime, "available", False))
            )
        ):
            return True
        system_events = getattr(coordinator, "system_events_runtime", None)
        if bool(getattr(system_events, "available", False)):
            return True
        energy = getattr(coordinator, "energy", None)
        site_energy = (
            getattr(energy, "site_energy", None)
            if energy is not None
            else getattr(coordinator, "site_energy", None)
        )
        if isinstance(site_energy, dict) and site_energy:
            return True
        if getattr(coordinator, "_current_power_consumption_w", None) is not None:
            return True
        if getattr(coordinator, "battery_aggregate_charge_pct", None) is not None:
            return True
        return any(
            getattr(coordinator, attr, None) is not None
            for attr in (
                "tariff_billing",
                "tariff_import_rate",
                "tariff_export_rate",
                "tariff_last_refresh_utc",
                "tariff_rates_last_refresh_utc",
            )
        )

    async def async_run_refresh_call(
        self,
        timing_key: str,
        log_label: str,
        callback_factory: Callable[[], Awaitable[object]],
        *,
        endpoint_family: str | None = None,
    ) -> tuple[str, float]:
        self._raise_if_retired()
        started = time.monotonic()
        try:
            with enlighten_optional_read_scope():
                await callback_factory()
        except Exception as err:
            self._raise_if_retired()
            if isinstance(err, EnphaseLoginWallUnauthorized):
                if self._coordinator._activate_auth_block_from_login_wall(err):
                    raise self._coordinator._auth_block_update_failed() from err
                raise ConfigEntryAuthFailed from err
            if isinstance(err, ConfigEntryAuthFailed):
                raise
            if isinstance(err, _SKIPPABLE_REFRESH_ERRORS):
                if endpoint_family is not None:
                    self._coordinator._note_endpoint_family_failure(
                        endpoint_family, err
                    )
                _LOGGER.debug(
                    "Skipping %s refresh for site %s: %s",
                    log_label,
                    redact_site_id(self._coordinator.site_id),
                    redact_text(err, site_ids=(self._coordinator.site_id,)),
                )
            else:
                self._coordinator.last_failure_utc = dt_util.utcnow()
                self._coordinator.last_failure_status = None
                self._coordinator.last_failure_description = (
                    redact_text(err, site_ids=(self._coordinator.site_id,))
                    or err.__class__.__name__
                )
                self._coordinator.last_failure_response = None
                self._coordinator.last_failure_source = "refresh_stage"
                self._coordinator.last_failure_endpoint = timing_key
                raise
        return timing_key, round(time.monotonic() - started, 3)

    async def _async_run_refresh_call_for_group(
        self,
        timing_key: str,
        log_label: str,
        callback_factory: Callable[[], Awaitable[object]],
        *,
        endpoint_family: str | None = None,
    ) -> tuple[str, float]:
        try:
            return await self.async_run_refresh_call(
                timing_key,
                log_label,
                callback_factory,
                endpoint_family=endpoint_family,
            )
        except asyncio.CancelledError as err:
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise
            raise _RefreshCallCancelled from err

    async def async_run_refresh_calls(
        self,
        phase_timings: dict[str, float],
        *,
        calls: tuple[BoundRefreshCall, ...],
        stage_key: str | None = None,
        defer_topology: bool = False,
    ) -> None:
        self._raise_if_retired()
        if defer_topology:
            self._coordinator._begin_topology_refresh_batch()

        group_started = time.monotonic()
        try:
            async with asyncio.TaskGroup() as task_group:
                tasks = [
                    task_group.create_task(
                        self._async_run_refresh_call_for_group(
                            timing_key,
                            log_label,
                            callback_factory,
                            endpoint_family=endpoint_family,
                        ),
                        name=f"{DOMAIN}_refresh_{timing_key}",
                    )
                    for (
                        timing_key,
                        log_label,
                        callback_factory,
                        endpoint_family,
                    ) in calls
                ]
        except* Exception as err_group:
            exceptions = tuple(
                err
                for err in err_group.exceptions
                if not isinstance(err, _RefreshCallCancelled)
            )
            if len(exceptions) == 1:
                raise exceptions[0] from None
            if not exceptions:
                raise asyncio.CancelledError from None
            if len(exceptions) != len(err_group.exceptions):
                raise err_group.derive(exceptions) from None
            raise
        finally:
            if defer_topology:
                self._coordinator._end_topology_refresh_batch()

        results = [task.result() for task in tasks]
        for timing_key, duration in results:
            phase_timings[timing_key] = duration
        if stage_key is not None:
            phase_timings[f"{stage_key}_s"] = round(time.monotonic() - group_started, 3)

    async def async_run_ordered_refresh_calls(
        self,
        phase_timings: dict[str, float],
        *,
        calls: tuple[BoundRefreshCall, ...],
        stage_key: str | None = None,
        defer_topology: bool = False,
    ) -> None:
        if defer_topology:
            self._coordinator._begin_topology_refresh_batch()

        group_started = time.monotonic()
        try:
            for timing_key, log_label, callback_factory, endpoint_family in calls:
                key, duration = await self.async_run_refresh_call(
                    timing_key,
                    log_label,
                    callback_factory,
                    endpoint_family=endpoint_family,
                )
                phase_timings[key] = duration
        finally:
            if defer_topology:
                self._coordinator._end_topology_refresh_batch()

        if stage_key is not None:
            phase_timings[f"{stage_key}_s"] = round(time.monotonic() - group_started, 3)

    async def async_run_staged_refresh_calls(
        self,
        phase_timings: dict[str, float],
        *,
        parallel_calls: tuple[BoundRefreshCall, ...] = (),
        ordered_calls: tuple[BoundRefreshCall, ...] = (),
        stage_key: str | None = None,
        defer_topology: bool = False,
        deadline_s: float | None = None,
    ) -> None:
        if not parallel_calls and not ordered_calls:
            if stage_key is not None:
                phase_timings[f"{stage_key}_s"] = 0.0
            return

        if defer_topology:
            self._coordinator._begin_topology_refresh_batch()

        async def _async_run_stage() -> None:
            if parallel_calls:
                await self.async_run_refresh_calls(
                    phase_timings,
                    calls=parallel_calls,
                )
            if ordered_calls:
                await self.async_run_ordered_refresh_calls(
                    phase_timings,
                    calls=ordered_calls,
                )

        group_started = time.monotonic()
        try:
            if deadline_s is None:
                await _async_run_stage()
            else:
                try:
                    async with asyncio.timeout(deadline_s):
                        await _async_run_stage()
                except TimeoutError:
                    timeout_key = f"{stage_key or 'stage'}_deadline_exceeded"
                    phase_timings[timeout_key] = 1.0
                    _LOGGER.debug(
                        "Stopped optional %s refresh stage for site %s after %.1f seconds",
                        stage_key or "unnamed",
                        redact_site_id(self._coordinator.site_id),
                        deadline_s,
                    )
        finally:
            if defer_topology:
                self._coordinator._end_topology_refresh_batch()

        if stage_key is not None:
            phase_timings[f"{stage_key}_s"] = round(time.monotonic() - group_started, 3)

    async def async_run_refresh_plan(
        self,
        phase_timings: dict[str, float],
        *,
        plan: RefreshPlan,
    ) -> None:
        bound_plan = bind_refresh_plan(self._coordinator, plan)
        for stage in bound_plan.stages:
            self._raise_if_retired()
            await self.async_run_staged_refresh_calls(
                phase_timings,
                stage_key=stage.stage_key,
                defer_topology=stage.defer_topology,
                parallel_calls=stage.parallel_calls,
                ordered_calls=stage.ordered_calls,
                deadline_s=stage.deadline_s,
            )

    async def async_startup_warmup_runner(self) -> None:
        with request_metrics_scope("startup_warmup") as request_metrics:
            await self._async_startup_warmup_runner_impl()
        coordinator = self._coordinator
        timings = dict(getattr(coordinator, "_warmup_phase_timings", {}) or {})
        timings.update(request_metrics.phase_timings())
        timings["cloud_calls"] = float(request_metrics.attempts)
        coordinator._warmup_phase_timings = timings

    async def async_refresh_evse_summary_for_warmup(self) -> None:
        """Publish the EVSE summary before the rest of discovery finishes."""

        coordinator = self._coordinator
        baseline = deepcopy(dict(coordinator.data or {}))
        summary = await coordinator.summary.async_fetch(force=True)
        if summary and coordinator.runtime_active:
            enriched = deepcopy(baseline)
            coordinator.apply_warmup_evse_summary(summary, enriched)
            coordinator.publish_enrichment(
                merge_warmup_enrichment(baseline, enriched, coordinator.data or {})
            )

    async def async_refresh_storm_guard_for_warmup(
        self, refresh: Callable[[], Awaitable[None]]
    ) -> None:
        """Publish a changed Storm Guard setting before other reads finish."""

        coordinator = self._coordinator
        previous = coordinator.storm_guard_state
        await refresh()
        if coordinator.storm_guard_state != previous:
            coordinator.publish_runtime_state_update("storm_guard")

    async def async_refresh_battery_discovery_for_warmup(
        self, refresh: Callable[[], Awaitable[None]]
    ) -> None:
        """Publish newly confirmed IQ Battery support during discovery."""
        coordinator = self._coordinator
        awaiting_discovery = (
            coordinator.directional_battery_power_snapshot is not None
            and not coordinator.directional_battery_power_supported()
        )
        await refresh()
        if awaiting_discovery and coordinator.directional_battery_power_supported():
            coordinator._publish_directional_battery_state("directional_battery_power")

    async def _async_startup_power_runner_impl(self) -> None:
        coordinator = self._coordinator
        timings: dict[str, float] = {}
        plan = (
            STARTUP_POWER_PLAN
            if coordinator._evse_status_refresh_enabled()
            or coordinator.directional_battery_power_snapshot is not None
            else STARTUP_CURRENT_POWER_PLAN
        )
        with request_metrics_scope("startup_power") as request_metrics:
            await self.async_run_refresh_plan(timings, plan=plan)
        if not coordinator.runtime_active:
            return
        timings.update(request_metrics.phase_timings())
        timings["cloud_calls"] = float(request_metrics.attempts)
        coordinator._startup_power_phase_timings = timings
        coordinator.mark_setup_milestone("power_ready")

    async def async_start_startup_power(self) -> None:
        """Start the absolute startup power budget before the core refresh."""

        coordinator = self._coordinator
        task = getattr(coordinator, "_startup_power_task", None)
        if task is not None:
            return
        task = coordinator.hass.async_create_background_task(
            self._async_startup_power_runner_impl(),
            name=f"{DOMAIN}_startup_power",
        )
        coordinator._startup_power_task = task
        coordinator.track_entry_background_task(task)

    async def _async_startup_warmup_runner_impl(self) -> None:
        coordinator = self._coordinator
        warmup_timings: dict[str, float] = {}
        coordinator._warmup_in_progress = True
        coordinator._warmup_last_error = None
        baseline = (
            deepcopy(dict(coordinator.data))
            if isinstance(coordinator.data, dict)
            else {}
        )
        warmup_data = deepcopy(baseline)

        def publish_stage() -> None:
            nonlocal baseline
            current = coordinator.data if isinstance(coordinator.data, dict) else {}
            merged = merge_warmup_enrichment(baseline, warmup_data, current)
            coordinator.publish_enrichment(merged)
            baseline = deepcopy(merged)
            # Bound plan callbacks retain this dictionary, so update it in place.
            warmup_data.clear()
            warmup_data.update(deepcopy(merged))

        async def finish_startup_power() -> None:
            power_task = getattr(coordinator, "_startup_power_task", None)
            if power_task is not None:
                try:
                    await power_task
                except asyncio.CancelledError:
                    raise
                except Exception as err:  # noqa: BLE001
                    coordinator._warmup_last_error = (
                        redact_text(err, site_ids=(coordinator.site_id,))
                        or err.__class__.__name__
                    )
            if not coordinator.runtime_active:
                return
            warmup_timings.update(
                dict(getattr(coordinator, "_startup_power_phase_timings", {}) or {})
            )
            if warmup_data or self._warmup_site_state_available():
                publish_stage()

        try:
            await self.async_start_startup_power()
            discover_battery_before_waiting = (
                coordinator.directional_battery_power_snapshot is not None
                and not coordinator.directional_battery_power_supported()
            )
            if not discover_battery_before_waiting:
                await finish_startup_power()
            if not coordinator.runtime_active:
                return
            plan = warmup_plan(warmup_data, owner=coordinator)
            for stage in plan.stages:
                await self.async_run_refresh_plan(
                    warmup_timings,
                    plan=RefreshPlan(stages=(stage,)),
                )
                if not coordinator.runtime_active:
                    return
                if warmup_data or self._warmup_site_state_available():
                    publish_stage()
            if discover_battery_before_waiting:
                await finish_startup_power()
            if not coordinator.runtime_active:
                return
            context_refresh_due = getattr(
                getattr(coordinator, "energy", None),
                "directional_battery_context_refresh_due",
                None,
            )
            if callable(context_refresh_due) and context_refresh_due():
                await self.async_run_refresh_plan(
                    warmup_timings, plan=DIRECTIONAL_BATTERY_WARMUP_PLAN
                )
                if coordinator.runtime_active:
                    publish_stage()
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001
            coordinator._warmup_last_error = (
                redact_text(err, site_ids=(coordinator.site_id,))
                or err.__class__.__name__
            )
            _LOGGER.debug(
                "Startup warmup failed for site %s: %s",
                redact_site_id(coordinator.site_id),
                redact_text(err, site_ids=(coordinator.site_id,)),
                exc_info=True,
            )
        finally:
            coordinator._warmup_in_progress = False
            coordinator._warmup_phase_timings = warmup_timings
            if coordinator.runtime_active:
                coordinator.mark_setup_milestone("warmup_complete")
                coordinator.discovery_snapshot.schedule_save(reuse_inventory=True)

    async def async_start_startup_warmup(self) -> None:
        coordinator = self._coordinator
        if coordinator._warmup_task is not None and not coordinator._warmup_task.done():
            return
        coordinator._warmup_task = coordinator.hass.async_create_background_task(
            self.async_startup_warmup_runner(),
            name=f"{DOMAIN}_warmup_site",
        )

    async def async_refresh_site_energy_for_warmup(self) -> None:
        coordinator = self._coordinator
        await coordinator.energy._async_refresh_site_energy()
        if not coordinator.runtime_active:
            return
        coordinator.discovery_snapshot.sync_site_energy_discovery_state()
        coordinator._sync_site_energy_issue()

    async def async_refresh_evse_timeseries_for_warmup(
        self,
        *,
        working_data: dict[str, dict[str, object]] | None = None,
    ) -> None:
        coordinator = self._coordinator
        try:
            day_local = dt_util.as_local(dt_util.now())
        except Exception:
            day_local = datetime.now(tz=_tz.utc)
        await coordinator.evse_timeseries.async_refresh(day_local=day_local)
        target = working_data
        if target is None and isinstance(coordinator.data, dict) and coordinator.data:
            target = {sn: dict(payload) for sn, payload in coordinator.data.items()}
        if target:
            coordinator.evse_timeseries.merge_charger_payloads(
                target, day_local=day_local
            )
            if working_data is None:
                coordinator.publish_enrichment(target)

    async def async_refresh_session_state_for_warmup(
        self,
        *,
        working_data: dict[str, dict[str, object]] | None = None,
    ) -> None:
        coordinator = self._coordinator
        baseline = (
            deepcopy(dict(coordinator.data or {})) if working_data is None else {}
        )
        target = working_data if working_data is not None else baseline
        if not isinstance(target, dict) or not target:
            return
        try:
            day_ref = dt_util.as_local(dt_util.now())
        except Exception:
            day_ref = datetime.now(tz=_tz.utc)
        updates = await coordinator._async_enrich_sessions(
            target.keys(),
            day_ref,
            in_background=False,
        )
        if not updates:
            return
        merged = (
            target
            if working_data is not None
            else {sn: dict(payload) for sn, payload in target.items()}
        )
        for sn, sessions in updates.items():
            payload = merged.get(sn)
            if payload is None:
                continue
            payload["energy_today_sessions"] = sessions
            payload["energy_today_sessions_kwh"] = coordinator._sum_session_energy(
                sessions
            )
        if working_data is None:
            coordinator.publish_enrichment(
                merge_warmup_enrichment(baseline, merged, coordinator.data or {})
            )
        coordinator._sync_session_history_issue()

    async def async_refresh_secondary_evse_state_for_warmup(
        self,
        *,
        working_data: dict[str, dict[str, object]] | None = None,
    ) -> None:
        coordinator = self._coordinator
        baseline = (
            deepcopy(dict(coordinator.data or {})) if working_data is None else {}
        )
        target = working_data if working_data is not None else baseline
        if not isinstance(target, dict) or not target:
            return
        serials = [sn for sn in coordinator.iter_serials() if sn]
        if not serials:
            return
        self._raise_if_retired()
        with guarded_read_scope(lambda: coordinator.runtime_active):
            charge_modes = await coordinator.evse_runtime.async_resolve_charge_modes(
                serials
            )
            self._raise_if_retired()
            green_settings = (
                await coordinator.evse_runtime.async_resolve_green_battery_settings(
                    serials
                )
            )
            self._raise_if_retired()
            auth_settings = await coordinator.evse_runtime.async_resolve_auth_settings(
                serials
            )
            self._raise_if_retired()
            charger_config = (
                await coordinator.evse_runtime.async_resolve_charger_config(
                    serials,
                    keys=(DEFAULT_CHARGE_LEVEL_SETTING, PHASE_SWITCH_CONFIG_SETTING),
                )
            )
            self._raise_if_retired()
        merged = (
            target
            if working_data is not None
            else {sn: dict(payload) for sn, payload in target.items()}
        )
        for sn in serials:
            payload = merged.get(sn)
            if payload is None:
                continue
            charge_mode_resolution = charge_modes.get(sn)
            charge_mode_value, charge_mode_source = (
                coordinator._charge_mode_resolution_parts(charge_mode_resolution)
            )
            if charge_mode_value:
                payload["charge_mode_pref"] = charge_mode_value
                if charge_mode_source is not None:
                    payload["charge_mode_pref_source"] = charge_mode_source
            if green_settings.get(sn) is not None:
                enabled, supported = green_settings[sn]
                payload["green_battery_supported"] = supported
                if supported:
                    payload["green_battery_enabled"] = enabled
            if auth_settings.get(sn) is not None:
                (
                    app_enabled,
                    rfid_enabled,
                    app_supported,
                    rfid_supported,
                ) = auth_settings[sn]
                payload["app_auth_supported"] = app_supported
                payload["rfid_auth_supported"] = rfid_supported
                payload["app_auth_enabled"] = app_enabled
                payload["rfid_auth_enabled"] = rfid_enabled
                if app_supported or rfid_supported:
                    values = [
                        value
                        for value in (app_enabled, rfid_enabled)
                        if value is not None
                    ]
                    payload["auth_required"] = any(values) if values else None
            config_values = charger_config.get(sn)
            if isinstance(config_values, dict):
                if PHASE_SWITCH_CONFIG_SETTING in config_values:
                    payload["phase_switch_config"] = config_values[
                        PHASE_SWITCH_CONFIG_SETTING
                    ]
                if DEFAULT_CHARGE_LEVEL_SETTING in config_values:
                    payload["default_charge_level_supported"] = True
                    payload["default_charge_level_supported_source"] = "charger_config"
                    payload["default_charge_level"] = config_values[
                        DEFAULT_CHARGE_LEVEL_SETTING
                    ]
                else:
                    payload["default_charge_level_supported"] = False
                    payload["default_charge_level_supported_source"] = "charger_config"
        if working_data is None:
            coordinator.publish_enrichment(
                merge_warmup_enrichment(baseline, merged, coordinator.data or {})
            )


# Backward-compatible alias for older tests and patch targets.
CoordinatorRefreshRunner = RefreshRunner
