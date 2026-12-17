"""Run coordinator refresh stages while isolating optional endpoint failures."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
import logging
import time
from datetime import date, datetime
from functools import partial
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
from .const import (
    DOMAIN,
    DEFAULT_CHARGE_LEVEL_SETTING,
    EVSE_AUTH_SETTINGS_PAYLOAD_FIELDS,
    EVSE_CHARGE_MODE_FALLBACK_SOURCES,
    EVSE_DEFAULT_LEVEL_PAYLOAD_FIELDS,
    EVSE_GREEN_BATTERY_PAYLOAD_FIELDS,
    EVSE_TIMESERIES_PAYLOAD_FIELDS,
    PHASE_SWITCH_CONFIG_SETTING,
)
from .evse_runtime import apply_evse_settings_payload
from .log_redaction import redact_site_id, redact_text
from .refresh_plan import (
    DIRECTIONAL_BATTERY_WARMUP_PLAN,
    STARTUP_CURRENT_POWER_PLAN,
    STARTUP_POWER_PLAN,
    WARMUP_EVSE_RECORDS_STAGE,
    WARMUP_EVSE_SETTINGS_TASK,
    WARMUP_EVSE_STAGE,
    WARMUP_EVSE_TIMESERIES_TASK,
    BoundRefreshCall,
    RefreshPlan,
    RefreshStage,
    RefreshTask,
    SharedRefreshCall,
    bind_refresh_plan,
    bind_refresh_stage,
    warmup_plan,
)
from .request_metrics import request_metrics_scope
from .runtime_helpers import current_local_time as _warmup_local_time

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


def _copy_charger_fields(
    data: dict[str, dict[str, object]],
) -> dict[str, dict[str, object]]:
    # Warmup replaces charger fields. The stored values remain read-only.
    return {serial: dict(payload) for serial, payload in data.items()}


def merge_warmup_enrichment(
    baseline: dict[str, dict[str, object]],
    enriched: dict[str, dict[str, object]],
    current: dict[str, dict[str, object]],
    *,
    atomic_field_groups: tuple[tuple[str, ...], ...] = (),
) -> dict[str, dict[str, object]]:
    """Apply only warmup changes whose source fields have not changed meanwhile."""

    result = _copy_charger_fields(current)
    missing = object()
    for serial, payload in enriched.items():
        original = baseline.get(serial)
        if original is not None and serial not in current:
            # A newer authoritative inventory removed this charger.
            continue
        previous = original or {}
        target = result.setdefault(serial, {})
        protected: set[str] = set()
        for fields in atomic_field_groups:
            if any(
                target.get(key, missing) != previous.get(key, missing) for key in fields
            ):
                protected.update(fields)
        for key in (previous.keys() | payload.keys()) - protected:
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
        self._warmup_chargers_ready: asyncio.Event | None = None
        self._secondary_warmup_started = False
        self._deferred_evse_warmup_timings: dict[str, float] = {}
        self._refresh_in_flight: dict[RefreshTask, asyncio.Future[bool]] = {}

    def _raise_if_retired(self) -> None:
        if not self._coordinator.runtime_active:
            raise asyncio.CancelledError

    async def async_run_refresh_call(
        self,
        timing_key: str,
        log_label: str,
        callback_factory: Callable[[], Awaitable[object]],
        *,
        endpoint_family: str | None = None,
    ) -> tuple[str, float]:
        started = time.monotonic()
        if not isinstance(callback_factory, SharedRefreshCall):
            await self._async_run_refresh_call(
                log_label, callback_factory, timing_key, endpoint_family
            )
            return timing_key, round(time.monotonic() - started, 3)

        task = callback_factory.task
        while (current := self._refresh_in_flight.get(task)) is not None:
            completed = await asyncio.shield(current)
            self._raise_if_retired()
            if completed:
                return timing_key, round(time.monotonic() - started, 3)

        current = asyncio.get_running_loop().create_future()
        self._refresh_in_flight[task] = current
        completed = False
        try:
            await self._async_run_refresh_call(
                log_label, callback_factory, timing_key, endpoint_family
            )
            completed = True
        finally:
            del self._refresh_in_flight[task]
            current.set_result(completed)
        return timing_key, round(time.monotonic() - started, 3)

    async def _async_run_refresh_call(
        self,
        log_label: str,
        callback_factory: Callable[[], Awaitable[object]],
        timing_key: str,
        endpoint_family: str | None,
    ) -> None:
        self._raise_if_retired()
        try:
            with enlighten_optional_read_scope():
                if endpoint_family in {"system_events", "system_event_history"}:
                    # Bound the pair of dashboard calls as a single optional read.
                    async with asyncio.timeout(8):
                        await callback_factory()
                else:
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
        timings = coordinator.warmup_phase_timings
        timings.update(request_metrics.phase_timings())
        timings["cloud_calls"] = float(request_metrics.attempts)
        coordinator.finish_warmup_tracking(timings)

    async def async_refresh_evse_summary_for_warmup(self) -> None:
        """Publish the EVSE summary before the rest of discovery finishes."""

        coordinator = self._coordinator
        previous_serials = set(coordinator.data or {})
        try:
            # Keep the normal read limit while using the slot reserved from
            # optional work for startup sensors backed by these readings.
            with enlighten_optional_read_scope(optional=False):
                summary = await coordinator.summary.async_fetch()
            if summary and coordinator.runtime_active:
                # Summary owns these optional fields. Derive power from the
                # charger state accepted while the summary request was in flight.
                enriched = _copy_charger_fields(coordinator.data or {})
                coordinator.apply_warmup_evse_summary(
                    summary,
                    enriched,
                    removed_serials=previous_serials - enriched.keys(),
                )
                coordinator.publish_enrichment(enriched, only_when_changed=True)
        finally:
            ready = self._warmup_chargers_ready
            if ready is not None and not coordinator.reload_core_refresh_pending:
                ready.set()

    async def async_refresh_storm_guard_for_warmup(
        self, refresh: Callable[[], Awaitable[None]]
    ) -> None:
        """Publish a changed Storm Guard setting before other reads finish."""

        coordinator = self._coordinator
        previous = (coordinator.storm_guard_state, coordinator.storm_evse_enabled)
        await refresh()
        if (coordinator.storm_guard_state, coordinator.storm_evse_enabled) != previous:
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
        coordinator.inventory_runtime.publish_pending_topology()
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
        if coordinator.startup_power_task is not None:
            return
        task = coordinator.hass.async_create_background_task(
            self._async_startup_power_runner_impl(),
            name=f"{DOMAIN}_startup_power",
        )
        coordinator.track_startup_power_task(task)

    async def _run_warmup_evse_stage(
        self, stage: RefreshStage, timings: dict[str, float]
    ) -> None:
        coordinator = self._coordinator
        plan = RefreshPlan(stages=(stage,))
        if coordinator.data:
            await self.async_run_refresh_plan(timings, plan=plan)
            return

        ready = self._warmup_chargers_ready = asyncio.Event()

        def data_published() -> None:
            if coordinator.data or (
                coordinator.cached_reload
                and not coordinator.reload_core_refresh_pending
            ):
                ready.set()

        remove_listener = coordinator.async_add_listener(data_published)
        deferred: asyncio.Task[None] | None = None
        try:
            await self.async_run_refresh_plan(timings, plan=plan)
            if (
                not ready.is_set()
                and coordinator.runtime_active
                and coordinator.reload_core_refresh_pending
            ):
                deferred = coordinator.hass.async_create_background_task(
                    self._async_resume_evse_record_warmup(ready),
                    name=f"{DOMAIN}_warmup_evse_after_status",
                )
                coordinator.track_entry_background_task(deferred)
        finally:
            self._warmup_chargers_ready = None
            if deferred is None:
                remove_listener()
            else:
                deferred.add_done_callback(lambda _: remove_listener())

    async def _async_resume_evse_record_warmup(self, ready: asyncio.Event) -> None:
        """Start a bounded acquisition when a delayed core refresh supplies rows."""
        await ready.wait()
        await self._async_run_deferred_evse_warmup()

    def start_evse_warmup_after_status_recovery(
        self, *, new_reload_serials: tuple[str, ...] = ()
    ) -> None:
        """Read site-wide energy early and enrich charger rows after publication."""
        if new_reload_serials and not self._secondary_warmup_started:
            # The initial settings pass will include the new rows.
            return
        coordinator = self._coordinator
        ready = asyncio.Event()

        def data_published() -> None:
            if not coordinator.startup_core_discovery_pending:
                ready.set()

        remove_listener = coordinator.async_add_listener(data_published)
        task = coordinator.hass.async_create_background_task(
            self._async_run_deferred_evse_warmup(
                recovered_rows=ready, new_reload_serials=new_reload_serials
            ),
            name=f"{DOMAIN}_startup_recovered_evse",
        )
        task.add_done_callback(lambda _: remove_listener())
        coordinator.track_entry_background_task(task)

    async def _async_run_deferred_evse_warmup(
        self,
        *,
        recovered_rows: asyncio.Event | None = None,
        new_reload_serials: tuple[str, ...] = (),
    ) -> None:
        timings: dict[str, float] = {}
        started = time.monotonic()

        async def after_publish(
            ready: asyncio.Event, read: Callable[[], Awaitable[object]]
        ) -> None:
            await ready.wait()
            await read()

        with request_metrics_scope("deferred_evse_warmup") as request_metrics:
            try:
                if new_reload_serials and recovered_rows is not None:
                    task = WARMUP_EVSE_SETTINGS_TASK
                    records_stage = WARMUP_EVSE_RECORDS_STAGE
                    await self.async_run_staged_refresh_calls(
                        timings,
                        stage_key=records_stage.stage_key,
                        deadline_s=records_stage.deadline_s,
                        parallel_calls=(
                            (
                                task.timing_key,
                                task.log_label,
                                partial(
                                    after_publish,
                                    recovered_rows,
                                    partial(
                                        self.async_refresh_secondary_evse_state_for_warmup,
                                        new_reload_serials,
                                    ),
                                ),
                                task.endpoint_family,
                            ),
                        ),
                    )
                elif recovered_rows is not None:
                    stage = bind_refresh_stage(self._coordinator, WARMUP_EVSE_STAGE)
                    await self.async_run_staged_refresh_calls(
                        timings,
                        stage_key=stage.stage_key,
                        deadline_s=stage.deadline_s,
                        parallel_calls=tuple(
                            (
                                key,
                                label,
                                (
                                    partial(
                                        self.async_refresh_evse_timeseries_for_warmup,
                                        status_recovery=True,
                                    )
                                    if task is WARMUP_EVSE_TIMESERIES_TASK
                                    else partial(after_publish, recovered_rows, read)
                                ),
                                family,
                            )
                            for task, (key, label, read, family) in zip(
                                WARMUP_EVSE_STAGE.parallel_tasks,
                                stage.parallel_calls,
                                strict=True,
                            )
                        ),
                    )
                else:
                    await self.async_run_refresh_plan(
                        timings, plan=RefreshPlan(stages=(WARMUP_EVSE_RECORDS_STAGE,))
                    )
            except Exception as err:  # noqa: BLE001
                self._record_warmup_error(err)
            finally:
                timings.setdefault("evse_s", round(time.monotonic() - started, 3))
                timings.update(
                    request_metrics.phase_timings(),
                    cloud_calls=float(request_metrics.attempts),
                )
                self._deferred_evse_warmup_timings = timings

    def deferred_evse_warmup_timings(self) -> dict[str, float]:
        """Expose the timing of work that could not start in the main warmup."""
        return dict(self._deferred_evse_warmup_timings)

    async def _async_startup_warmup_runner_impl(self) -> None:
        coordinator = self._coordinator
        warmup_timings: dict[str, float] = {}
        coordinator.begin_warmup_tracking()

        async def run_stage(stage: RefreshStage) -> None:
            await self.async_run_refresh_plan(
                warmup_timings, plan=RefreshPlan(stages=(stage,))
            )
            if stage.stage_key in {"state", "heatpump", "history"}:
                self._publish_warmup_site_state()

        try:
            await self.async_start_startup_power()
            if not coordinator.runtime_active:
                return
            plan = warmup_plan(coordinator)
            async with asyncio.TaskGroup() as tasks:
                power_timings = None
                if (power_task := coordinator.startup_power_task) is not None:
                    power_timings = tasks.create_task(
                        self._collect_power_timings(power_task, warmup_timings)
                    )
                evse_task = None
                for stage in plan.stages:
                    if not coordinator.runtime_active:
                        return
                    if stage.stage_key == "evse":
                        evse_task = tasks.create_task(
                            self._run_warmup_evse_stage(stage, warmup_timings),
                            name=f"{DOMAIN}_warmup_evse",
                        )
                    elif stage.stage_key != "history":
                        await run_stage(stage)
                if evse_task is not None:
                    await evse_task
                if power_timings is not None:
                    await power_timings
                if not coordinator.runtime_active:
                    return
                if coordinator.energy.directional_battery_context_refresh_due():
                    await self.async_run_refresh_plan(
                        warmup_timings, plan=DIRECTIONAL_BATTERY_WARMUP_PLAN
                    )
                    if not coordinator.runtime_active:
                        return
                coordinator.finish_startup_readiness_warmup()
                for stage in plan.stages:
                    if stage.stage_key == "history":
                        await run_stage(stage)
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001
            self._record_warmup_error(err)
        finally:
            coordinator.finish_warmup_tracking(warmup_timings)
            if coordinator.runtime_active:
                coordinator.mark_setup_milestone("warmup_complete")
                coordinator.discovery_snapshot.schedule_save(reuse_inventory=True)

    async def _collect_power_timings(
        self, task: asyncio.Task[None], timings: dict[str, float]
    ) -> None:
        try:
            await task
        except Exception as err:  # noqa: BLE001
            self._record_warmup_error(err)
        else:
            timings.update(self._coordinator.startup_power_phase_timings)

    def _record_warmup_error(self, error: BaseException) -> None:
        coordinator = self._coordinator
        while isinstance(error, BaseExceptionGroup) and len(error.exceptions) == 1:
            error = error.exceptions[0]
        message = redact_text(error, site_ids=(coordinator.site_id,))
        coordinator.record_warmup_failure(message or error.__class__.__name__)
        _LOGGER.debug(
            "Startup warmup failed for site %s: %s",
            redact_site_id(coordinator.site_id),
            message,
        )

    def _publish_warmup_site_state(self) -> None:
        coordinator = self._coordinator
        if coordinator.runtime_active and coordinator.data is not None:
            coordinator.publish_enrichment(
                dict(coordinator.data), only_when_changed=True
            )

    async def async_refresh_current_power_for_warmup(self) -> None:
        coordinator = self._coordinator
        await coordinator.current_power_runtime.async_refresh()
        if (
            coordinator.runtime_active
            and coordinator.data is not None
            and coordinator.current_power_snapshot.w is not None
        ):
            coordinator.publish_enrichment(
                dict(coordinator.data), only_when_changed=True
            )

    async def async_refresh_battery_status_for_warmup(self) -> None:
        coordinator = self._coordinator
        with enlighten_optional_read_scope(optional=False):
            refreshed = await coordinator.battery_runtime.async_refresh_battery_status()
        # A poll holding the read lock can supply the sample and fill the cache.
        if (
            refreshed or coordinator.battery_runtime.has_observed_status
        ) and coordinator.data is not None:
            coordinator.inventory_runtime.publish_pending_topology()
            coordinator.publish_enrichment(
                dict(coordinator.data), only_when_changed=True
            )

    async def async_refresh_warmup_topology(
        self, refresh: Callable[[], Awaitable[object]]
    ) -> None:
        await refresh()
        self._coordinator.inventory_runtime.publish_pending_topology()

    async def async_refresh_battery_site_settings_for_warmup(self) -> None:
        coordinator = self._coordinator
        with enlighten_optional_read_scope(optional=False):
            await self.async_refresh_battery_discovery_for_warmup(
                coordinator.battery_runtime.async_refresh_battery_site_settings
            )
        self._publish_warmup_site_state()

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
        self._publish_warmup_site_state()

    async def async_refresh_evse_timeseries_for_warmup(
        self, *, status_recovery: bool = False
    ) -> None:
        coordinator = self._coordinator
        if not status_recovery and (ready := self._warmup_chargers_ready) is not None:
            await ready.wait()
        if not coordinator.data and not status_recovery:
            return
        read_day = _warmup_local_time()
        # A read that spans local midnight can still publish lifetime energy.
        # Give the new local day's daily reading one attempt in the same stage.
        for _ in range(2):
            baseline = dict(coordinator.data or {})
            with enlighten_optional_read_scope(optional=False):
                await coordinator.evse_timeseries.async_refresh(day_local=read_day)
            if not coordinator.runtime_active:
                return
            current_day = _warmup_local_time()
            rollover = current_day.date() != read_day.date()
            target = {
                sn: dict(payload) for sn, payload in (coordinator.data or {}).items()
            }
            if rollover:
                for serial, row in target.items():
                    previous = baseline.get(serial, {})
                    for field in EVSE_TIMESERIES_PAYLOAD_FIELDS:
                        if field in previous and row.get(field) == previous[field]:
                            row.pop(field, None)
            if target:
                coordinator.evse_timeseries.merge_charger_payloads(
                    target, day_local=current_day
                )
                coordinator.publish_enrichment(target, only_when_changed=True)
            if not rollover:
                return
            read_day = current_day

    async def async_refresh_session_state_for_warmup(self) -> None:
        coordinator = self._coordinator
        baseline = _copy_charger_fields(coordinator.data or {})
        if not baseline:
            return
        day_ref = _warmup_local_time()
        by_day: dict[date, tuple[datetime, list[str]]] = {}
        for serial, current_payload in baseline.items():
            local_day = coordinator.evse_runtime.session_history_day(
                current_payload, day_ref
            )
            _, serials = by_day.setdefault(local_day.date(), (local_day, []))
            serials.append(serial)
        received = False
        for local_day, serials in by_day.values():
            self._raise_if_retired()
            updates = await coordinator.evse_runtime.async_enrich_sessions(
                serials, local_day, in_background=False
            )
            if updates:
                received = True
                coordinator.session_history.publish_updates(
                    updates, local_day, baseline=baseline
                )
        if received:
            coordinator.diagnostics.sync_session_history_issue()
        self._publish_warmup_site_state()

    async def async_refresh_secondary_evse_state_for_warmup(
        self, new_serials: tuple[str, ...] = ()
    ) -> None:
        coordinator = self._coordinator
        if (ready := self._warmup_chargers_ready) is not None:
            await ready.wait()
        if not coordinator.data:
            return
        serials = [sn for sn in new_serials or coordinator.iter_serials() if sn]
        if not serials:
            return
        if not new_serials:
            self._secondary_warmup_started = True

        def apply_charge_mode(payload: dict[str, object], reading: object) -> None:
            mode, source = coordinator.charge_mode_resolution_parts(reading)
            if mode:
                payload["charge_mode_pref"] = mode
                if source is not None:
                    payload["charge_mode_pref_source"] = source

        def use_latest_fallback(
            baseline: dict[str, object], latest: dict[str, object], *fields: str
        ) -> None:
            for field in fields:
                if field in latest:
                    baseline[field] = latest[field]
                else:
                    baseline.pop(field, None)

        def rebase_mode_fallback(
            baseline: dict[str, object], latest: dict[str, object], reading: object
        ) -> None:
            _, source = coordinator.charge_mode_resolution_parts(reading)
            if (
                source == "scheduler_endpoint"
                and latest.get("charge_mode_pref_source")
                in EVSE_CHARGE_MODE_FALLBACK_SOURCES
            ):
                use_latest_fallback(
                    baseline, latest, "charge_mode_pref", "charge_mode_pref_source"
                )

        def rebase_config_fallback(
            baseline: dict[str, object], latest: dict[str, object], _reading: object
        ) -> None:
            if not any(
                row.get("default_charge_level_supported_source") == "charger_config"
                and row.get("default_charge_level_supported") is True
                for row in (baseline, latest)
            ):
                use_latest_fallback(baseline, latest, "default_charge_level")

        evse = coordinator.evse_runtime

        async def read_and_publish[T](
            serial: str,
            read: Callable[[], Awaitable[dict[str, T]]],
            apply: Callable[[dict[str, object], T], None],
            atomic_fields: tuple[tuple[str, ...], ...],
            *,
            rebase_fallback: (
                Callable[[dict[str, object], dict[str, object], T], None] | None
            ) = None,
        ) -> None:
            self._raise_if_retired()
            previous = (coordinator.data or {}).get(serial)
            if previous is None:
                return
            baseline = dict(previous)
            reading = (await read()).get(serial)
            self._raise_if_retired()
            if reading is not None:
                current = coordinator.data or {}
                if rebase_fallback is not None:
                    rebase_fallback(baseline, current.get(serial, {}), reading)
                payload = dict(baseline)
                apply(payload, reading)
                coordinator.publish_enrichment(
                    merge_warmup_enrichment(
                        {serial: baseline},
                        {serial: payload},
                        current,
                        atomic_field_groups=atomic_fields,
                    ),
                    only_when_changed=True,
                )

        async def refresh_scheduler(serial: str) -> None:
            selected = (serial,)
            await read_and_publish(
                serial,
                partial(evse.async_resolve_charge_modes, selected),
                apply_charge_mode,
                (("charge_mode_pref", "charge_mode_pref_source"),),
                rebase_fallback=rebase_mode_fallback,
            )
            await read_and_publish(
                serial,
                partial(evse.async_resolve_green_battery_settings, selected),
                lambda payload, reading: apply_evse_settings_payload(
                    payload, green=reading
                ),
                (EVSE_GREEN_BATTERY_PAYLOAD_FIELDS,),
            )

        tasks: list[asyncio.Task[None]] = []
        try:
            with guarded_read_scope(lambda: coordinator.runtime_active):
                async with asyncio.TaskGroup() as group:
                    for serial in serials:
                        selected = (serial,)
                        tasks.extend(
                            (
                                group.create_task(refresh_scheduler(serial)),
                                group.create_task(
                                    read_and_publish(
                                        serial,
                                        partial(
                                            evse.async_resolve_auth_settings, selected
                                        ),
                                        lambda payload, reading: apply_evse_settings_payload(
                                            payload, auth=reading
                                        ),
                                        (EVSE_AUTH_SETTINGS_PAYLOAD_FIELDS,),
                                    )
                                ),
                                group.create_task(
                                    read_and_publish(
                                        serial,
                                        partial(
                                            evse.async_resolve_charger_config,
                                            selected,
                                            keys=(
                                                DEFAULT_CHARGE_LEVEL_SETTING,
                                                PHASE_SWITCH_CONFIG_SETTING,
                                            ),
                                        ),
                                        lambda payload, reading: apply_evse_settings_payload(
                                            payload, config=reading
                                        ),
                                        (
                                            (PHASE_SWITCH_CONFIG_SETTING,),
                                            EVSE_DEFAULT_LEVEL_PAYLOAD_FIELDS,
                                        ),
                                        rebase_fallback=rebase_config_fallback,
                                    )
                                ),
                            )
                        )
        except ExceptionGroup as errors:
            raise next(
                (
                    err
                    for err in errors.exceptions
                    if isinstance(
                        err, (ConfigEntryAuthFailed, EnphaseLoginWallUnauthorized)
                    )
                ),
                errors.exceptions[0],
            ) from errors
        if any(task.cancelled() for task in tasks):
            raise asyncio.CancelledError


# Backward-compatible alias for older tests and patch targets.
CoordinatorRefreshRunner = RefreshRunner
