"""Coordinate Enphase battery controls, schedules, caches, and diagnostics."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field as dataclass_field, replace
from datetime import datetime, time as dt_time, timedelta
from datetime import timezone as _tz
from functools import partial
from http import HTTPStatus
from itertools import count
from typing import TYPE_CHECKING, cast
from zoneinfo import ZoneInfo

import aiohttp
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util

from .api_client.battery_surface import (
    BatteryProfileWriteDispatch,
    extract_battery_control_visibility,
    extract_battery_settings_reserve_context,
    normalize_battery_profile_key,
)
from .api_client.common import BatteryReserveWriteOutcome, guarded_read_scope
from .api_client.errors import (
    EnlightenReadSuperseded,
    OptionalEndpointUnavailable,
    Unauthorized,
)
from .battery_profile_mismatch import BatteryProfileMismatch
from .battery_schedule_editor import (
    BatteryScheduleRecord,
    battery_schedule_overlap_message,
    battery_schedule_overlap_placeholders,
    battery_schedule_overlap_record,
    battery_schedule_timezone,
)
from .battery_grid_helpers import (
    grid_relay_candidates,
    normalize_grid_mode_status_value,
)
from .battery_runtime_dry_contact import (
    copy_dry_contact_settings_entry,
    dry_contact_identity_candidates,
    dry_contact_identity_map,
    dry_contact_match_conflicts,
    dry_contact_member_dedupe_key,
    dry_contact_member_is_dry_contact,
    dry_contact_settings_looks_like_entry,
    match_dry_contact_settings,
    normalize_dry_contact_schedule_windows,
    parse_dry_contact_settings_payload,
)
from .ev_battery_preferences import EVBatteryPreferences
from .api_client.common import (
    check_enlighten_read_current,
    check_evse_write_authority,
    evse_paired_write_scope,
    evse_write_readback_scope,
    runtime_read_scope,
)
from .control_values import schedule_details
from .control_updates import (
    ControlUpdate,
    control_readback,
    current_control_value,
    tracked_control,
)
from .const import (
    BATTERY_BACKUP_HISTORY_CACHE_TTL,
    BATTERY_BACKUP_HISTORY_FAILURE_CACHE_TTL,
    BATTERY_MIN_SOC_FALLBACK,
    BATTERY_PROFILE_DEFAULT_RESERVE,
    BATTERY_PROFILE_PENDING_TIMEOUT_S,
    BATTERY_PROFILE_WRITE_DEBOUNCE_S,
    BATTERY_SETTINGS_CACHE_TTL,
    GRID_OUTAGE_FALLBACK_TTL,
    BATTERY_SETTINGS_WRITE_DEBOUNCE_S,
    BATTERY_SITE_SETTINGS_CACHE_TTL,
    DRY_CONTACT_SETTINGS_CACHE_TTL,
    DRY_CONTACT_SETTINGS_FAILURE_CACHE_TTL,
    DRY_CONTACT_SETTINGS_STALE_AFTER_S,
    DOMAIN,
    DEFAULT_FAST_POLL_INTERVAL,
    DEFAULT_SLOW_POLL_INTERVAL,
    OPT_FAST_POLL_INTERVAL,
    OPT_SLOW_POLL_INTERVAL,
    FAST_TOGGLE_POLL_HOLD_S,
    GRID_CONTROL_CHECK_CACHE_TTL,
    GRID_CONTROL_CHECK_STALE_AFTER_S,
    GRID_MODE_STATUS_CACHE_TTL,
    GRID_MODE_STATUS_STALE_AFTER_S,
    GRID_OUTAGE_CONTEXT_CACHE_TTL,
    GRID_OUTAGE_CONTEXT_STALE_AFTER_S,
    SAVINGS_OPERATION_MODE_SUBTYPE,
    STORM_ALERT_CACHE_TTL,
    STORM_ALERT_INACTIVE_STATUSES,
    STORM_GUARD_CACHE_TTL,
    STORM_GUARD_PENDING_HOLD_S,
)
from .runtime_helpers import normalize_poll_intervals
from .sensor_battery_helpers import battery_snapshot_last_reported
from .device_types import member_is_retired, sanitize_member
from .inventory_payload_helpers import compact_discovery_record
from .labels import battery_profile_label as translated_battery_profile_label
from .log_redaction import redact_identifier, redact_site_id, redact_text
from .parsing_helpers import (
    coerce_optional_bool,
    coerce_optional_float,
    coerce_optional_text,
)
from .runtime_helpers import coerce_int, coerce_optional_int
from .service_validation import raise_translated_service_validation
from .runtime_health import RuntimeHealthServices
from .scalar_helpers import coerce_binary_bool, coerce_device_serial
from .state_models import (
    AIOptimisationSettings,
    BatteryControlCapability,
    BatteryState,
    BatteryStorageDiscoverySnapshot,
    AIGridControl,
)
from .storm_guard_stuck_profile import StormGuardStuckProfile

if TYPE_CHECKING:  # pragma: no cover
    from .live_status import LiveStatusRuntime
    from .coordinator import EnphaseCoordinator

_LOGGER = logging.getLogger(__name__)


_PROFILE_SOURCES = frozenset({"storm_guard", "battery_settings"})
_EDIT_FRESHNESS_S = 60.0
_PROFILE_RECOVERY_RESERVE_RESTORE_DELAY_S = 75.0
_SYSTEM_PROFILE_MQTT_SETUP_TIMEOUT_S = 4.0
_SYSTEM_PROFILE_FIRST_READ_TIMEOUT_S = 30.0
_BATTERY_SETTINGS_FIELDS = frozenset(
    {
        "profile",
        "batteryBackupPercentage",
        "previousBatteryBackupPercentage",
        "batteryBackupPercentageMax",
        "batteryBackupPercentageMin",
        "systemTask",
        "batteryGridMode",
        "chargeBeginTime",
        "chargeEndTime",
        "chargeFromGrid",
        "chargeFromGridScheduleEnabled",
        "devices",
        "cfgControl",
        "dtgControl",
        "rbdControl",
        "powerMatchControl",
        "powerMatchEnabled",
        "requestedConfig",
        "requestedConfigMqtt",
        "envoySupportsVls",
        "hideChargeFromGrid",
        "isBatteryChangePending",
        "operationModeSubType",
        "stormGuardState",
        "veryLowSoc",
        "veryLowSocMax",
        "veryLowSocMin",
        "acceptedItcDisclaimer",
    }
)
_INCOMPLETE_BATTERY_PROFILES = {None, "unknown", "unavailable", "n/a"}
_LIVE_BATTERY_MODE_PROFILE_ALIASES = {
    "self-consumption": "self-consumption",
    "self - consumption": "self-consumption",
    "self consumption": "self-consumption",
    "self_consumption": "self-consumption",
    "full backup": "backup_only",
    "full-backup": "backup_only",
    "backup": "backup_only",
    "backup only": "backup_only",
    "backup_only": "backup_only",
    "savings": "cost_savings",
    "savings mode": "cost_savings",
    "cost savings": "cost_savings",
    "cost_savings": "cost_savings",
    "ai optimisation": "ai_optimisation",
    "ai optimization": "ai_optimisation",
    "ai_optimisation": "ai_optimisation",
    "ai_optimization": "ai_optimisation",
}


@dataclass(slots=True)
class _RepairProfileStage:
    read: tuple[float, int, object] | None = None


@dataclass(frozen=True, slots=True)
class _SystemProfileBaseline:
    configured: str | None
    live: str | None
    devices: dict[str, str]
    reports: dict[str, int]


@dataclass(slots=True)
class _SystemProfileReadback:
    update: ControlUpdate
    baseline: _SystemProfileBaseline
    generation: int | None = None
    first_read: asyncio.Future[bool] = dataclass_field(
        default_factory=lambda: asyncio.get_running_loop().create_future()
    )
    dispatch: BatteryProfileWriteDispatch | None = None
    configured_profile_seen: bool = False

    @property
    def dispatched_at_ms(self) -> int | None:
        return self.dispatch.started_at_ms if self.dispatch is not None else None


@dataclass(frozen=True, slots=True)
class _ConfirmedSystemProfile:
    profile: str
    baseline: _SystemProfileBaseline
    dispatched_at_ms: int | None
    live_caught_up: bool


@dataclass(frozen=True, slots=True)
class _ReserveDispatchTime:
    utc: datetime
    monotonic: float


@dataclass(frozen=True, slots=True)
class _ReserveProfileObservation:
    reserve: int
    subtype: str | None
    observed_mono: float


@dataclass(slots=True)
class _PendingReserveReadback:
    expected_subtype: str | None
    observed_subtype: str | None
    require_explicit_subtype: bool = False
    mqtt_outcome: BatteryReserveWriteOutcome | None = None
    last_profile_read: _ReserveProfileObservation | None = None


@dataclass(slots=True)
class _ReserveProfileReadback:
    profile: str
    minimum: int | None = None
    maximum: int | None = None
    observed_subtype: str | None = None
    subtype_observed_mono: float | None = None
    reserve_write_confirmed: bool = False


@dataclass(frozen=True, slots=True)
class _SettingsReserveLimits:
    minimum: int | None = None
    maximum: int | None = None
    soc_floor: int | None = None

    def with_defaults(self, site: _SettingsReserveLimits) -> _SettingsReserveLimits:
        return _SettingsReserveLimits(
            site.minimum if self.minimum is None else self.minimum,
            site.maximum if self.maximum is None else self.maximum,
            site.soc_floor if self.soc_floor is None else self.soc_floor,
        )

    def bounds(self) -> tuple[int, int]:
        floor = BATTERY_MIN_SOC_FALLBACK if self.soc_floor is None else self.soc_floor
        return (
            floor if self.minimum is None else self.minimum,
            100 if self.maximum is None else self.maximum,
        )


class BatteryRuntime:
    """Battery profile selection and pending-state helpers."""

    def __init__(
        self, coordinator: EnphaseCoordinator, *, state: BatteryState | None = None
    ) -> None:
        self.coordinator = coordinator
        self.health = RuntimeHealthServices(coordinator)
        self._state = state
        self._grid_mode_read_deferred = False
        self.ev_preferences = EVBatteryPreferences(self)
        self._ai_optimisation_settings = AIOptimisationSettings()
        self._last_complete_live_ai_mono = 0.0
        self._settings_profile_seen_mono = 0.0
        self._unconfirmed_settings_profile: tuple[str, float] | None = None
        self.profile_mismatch = BatteryProfileMismatch(self)
        self.storm_guard_stuck_profile = StormGuardStuckProfile(self)
        self._pending_reserve_readback: _PendingReserveReadback | None = None
        self._reserve_confirmation: asyncio.Task[BatteryReserveWriteOutcome] | None = (
            None
        )
        self._reserve_acknowledgement_supersedes_backend_pending = False
        self._reserve_profile_readback: _ReserveProfileReadback | None = None
        self._reserve_profile_lock: bool | None = None
        self._reserve_profile_rbd_locked = False
        self._reserve_profile_subtype: str | None = None
        self._reserve_profile_configured_read_mono = -math.inf
        self._reserve_profile_bounds: tuple[int | None, int | None] = (None, None)
        self._reserve_profile_control_visibility: dict[
            str, tuple[float, bool | None]
        ] = {}
        self._reserve_settings_read_mono = -math.inf
        self._reserve_capability_read_mono = -math.inf
        self._reserve_site_is_emea: bool | None = None
        self._reserve_site_control_visibility: dict[str, tuple[float, bool | None]] = {}
        self._reserve_system_task: bool | None = None
        self._reserve_system_task_read_mono = -math.inf
        self._battery_role_read_mono: dict[str, float] = {}
        self._last_reserve_write_mono: float | None = None
        self._site_settings_reserve_limits = _SettingsReserveLimits()
        self._profile_settings_reserve_limits: (
            tuple[str, _SettingsReserveLimits] | None
        ) = None
        self._settings_reserve_subtype: tuple[str, str] | None = None
        self.settings_profile_readback_allowed = True
        self.reserve_companion_profile_at_submission: str | None = None
        self._settings_read_sequence = 0
        self._latest_settings_profile_response = 0
        # Some denied reads (e.g. HTTP 403) do not trigger endpoint cooldown.
        self.settings_read_failed = False
        self.schedules_read_failed = False
        self._reserve_reads_due: set[str] = set()
        self._settings_refresh_lock = asyncio.Lock()
        self._outage_refresh_lock = asyncio.Lock()
        self._schedules_refresh_lock = asyncio.Lock()
        self._site_settings_read_sequence = count(1)
        self._site_settings_refresh_lock = asyncio.Lock()
        self._backup_history_refresh_lock = asyncio.Lock()
        self._storage_discovery = BatteryStorageDiscoverySnapshot()
        self._latest_site_settings_read = 0
        self._reserve_write_in_flight = False
        self._settings_reads_in_flight = 0
        self._profile_read_locks = {
            "storm_guard": asyncio.Lock(),
            "battery_status": asyncio.Lock(),
        }
        self._system_profile_readback: _SystemProfileReadback | None = None
        self._system_profile_display_override: _ConfirmedSystemProfile | None = None
        self.live_system_profile_is_explicit = False
        self._latest_explicit_live_system_profile: str | None = None
        self._latest_device_profile_modes: dict[str, str] = {}
        self._latest_system_profile_reports: dict[str, tuple[int, str | None]] = {}
        self._system_profile_storage_ids: dict[str, str] = {}
        self._system_profile_members: set[str] = set()
        self._system_profile_min_members = 0
        self._system_profile_members_verified = False
        self._repair_profile_stage: _RepairProfileStage | None = None
        self._repair_profile_started = float("-inf")
        self._settings_system_task_started = float("-inf")
        self._settings_system_task: bool | None = None
        self.storm_alert_opt_in_targets: set[str] = set()
        self.storm_alert_reads = 0

    @property
    def battery_state(self) -> BatteryState:
        """Return runtime-owned state, with the legacy constructor adapter."""

        if self._state is not None:
            return self._state
        return cast(
            BatteryState,
            getattr(self.coordinator, "battery_state", self.coordinator),
        )

    @property
    def ai_optimisation_active(self) -> bool:
        return self.coordinator.battery_displayed_profile == "ai_optimisation"

    @property
    def ai_optimisation_blocks_writes(self) -> bool:
        coord = self.coordinator
        return (
            self._ai_optimisation_settings.retained_live_profile
            or self.ai_optimisation_active
            or self._ai_optimisation_settings.settings_profile == "ai_optimisation"
            or "ai_optimisation"
            in (
                coord.battery_profile,
                coord.battery_live_profile,
                coord.battery_pending_profile,
            )
        )

    @property
    def profile_read_generation(self) -> int:
        return getattr(self.battery_state, "_battery_profile_read_generation", 0)

    @property
    def ai_optimisation_settings(self) -> AIOptimisationSettings:
        return self._ai_optimisation_settings

    @property
    def live_profile_for_display(self) -> str | None:
        return self.coordinator.battery_live_profile or (
            "ai_optimisation"
            if self._ai_optimisation_settings.retained_live_profile
            else None
        )

    def ai_managed_grid_control_state(self, family: AIGridControl) -> bool | None:
        """Return the displayed toggle state of an AI-managed grid control."""
        if (
            not self.ai_optimisation_active
            or self.coordinator.battery_has_encharge is False
        ):
            return None
        settings = self._ai_optimisation_settings
        return {
            "cfg": settings.cfg,
            "cfg_schedule": settings.cfg_schedule,
            "dtg": settings.dtg,
            "rbd": settings.rbd,
        }[family]

    def _observe_ai_optimisation_settings(
        self,
        data: dict[str, object],
        profile: str | None,
        reserve: int | None,
        *,
        complete: bool,
    ) -> None:
        if profile != "ai_optimisation":
            return

        previous = self._ai_optimisation_settings
        cfg_control = self._parse_battery_control_capability(data.get("cfgControl"))
        cfg_schedule = (
            previous.cfg_schedule if not complete and "cfgControl" not in data else None
        )
        if (
            cfg_control is not None
            and cfg_control.show is True
            and cfg_control.force_schedule_supported is True
        ):
            cfg_schedule = cfg_control.force_schedule_opted
            if cfg_schedule is None:
                cfg_schedule = self._coerce_optional_bool(
                    data.get("chargeFromGridScheduleEnabled")
                )

        def displayed_toggle(
            key: str, control: BatteryControlCapability | None, fallback: bool | None
        ) -> bool | None:
            if not complete and key not in data:
                return fallback
            return (
                control.enabled
                if control is not None and control.show is True
                else None
            )

        self._ai_optimisation_settings = AIOptimisationSettings(
            reserve=(
                reserve
                if reserve is not None and 0 <= reserve <= 100
                else previous.reserve
            ),
            cfg=displayed_toggle("cfgControl", cfg_control, previous.cfg),
            cfg_schedule=cfg_schedule,
            dtg=displayed_toggle(
                "dtgControl",
                self._parse_battery_control_capability(data.get("dtgControl")),
                previous.dtg,
            ),
            rbd=displayed_toggle(
                "rbdControl",
                self._parse_battery_control_capability(data.get("rbdControl")),
                previous.rbd,
            ),
            settings_profile=previous.settings_profile,
            retained_live_profile=previous.retained_live_profile,
        )

    def _clear_ai_settings_after_profile_exit(
        self, previous_profile: str | None, profile: str | None
    ) -> None:
        coord = self.coordinator
        if (
            previous_profile == "ai_optimisation"
            and profile is not None
            and "ai_optimisation"
            not in (coord.battery_profile, self.live_profile_for_display)
        ):
            self._ai_optimisation_settings = AIOptimisationSettings(
                settings_profile=self._ai_optimisation_settings.settings_profile
            )

    def _release_retained_ai_profile(self) -> None:
        settings = self._ai_optimisation_settings
        profile_seen = (
            getattr(
                self.battery_state, "_battery_profile_authoritative_seen_mono", None
            )
            or 0.0
        )
        oldest_confirmation = min(profile_seen, self._settings_profile_seen_mono)
        if (
            settings.retained_live_profile
            and settings.settings_profile not in {None, "ai_optimisation"}
            and self.coordinator.battery_profile == settings.settings_profile
            and oldest_confirmation > self._last_complete_live_ai_mono
            and time.monotonic() - oldest_confirmation
            <= self._battery_profile_refresh_cache_ttl_seconds(
                BATTERY_SETTINGS_CACHE_TTL
            )
        ):
            self._ai_optimisation_settings = replace(
                settings, retained_live_profile=False
            )
            if not self.ai_optimisation_blocks_writes:
                self._ai_optimisation_settings = AIOptimisationSettings(
                    settings_profile=settings.settings_profile
                )

    def _record_settings_profile(self, profile: str, observed_mono: float) -> None:
        self._settings_profile_seen_mono = observed_mono
        self._unconfirmed_settings_profile = None
        self._ai_optimisation_settings = replace(
            self._ai_optimisation_settings, settings_profile=profile
        )

    def _corroborate_settings_profile(self, profile: str) -> None:
        candidate = self._unconfirmed_settings_profile
        if candidate is not None and candidate[0] == profile:
            self._record_settings_profile(profile, candidate[1])

    def _normalize_battery_sub_type(self, value: object) -> str | None:
        coord = self.coordinator
        func = getattr(coord, "normalize_battery_sub_type", None)
        if callable(func):
            return cast(str | None, func(value))
        func = getattr(coord, "_normalize_battery_sub_type", None)
        if callable(func):
            return cast(str | None, func(value))
        return None

    def _sync_battery_profile_pending_issue(self) -> None:
        coord = self.coordinator
        func = getattr(coord, "sync_battery_profile_pending_issue", None)
        if callable(func):
            func()
            return
        func = getattr(coord, "_sync_battery_profile_pending_issue", None)
        if callable(func):
            func()

    def _coerce_int(self, value: object, *, default: int = 0) -> int:
        return coerce_int(value, default=default)

    def _coerce_optional_bool(self, value: object) -> bool | None:
        return coerce_optional_bool(value)

    def _coerce_optional_text(self, value: object) -> str | None:
        return coerce_optional_text(value)

    def _coerce_optional_int(self, value: object) -> int | None:
        return coerce_optional_int(value)

    def battery_reserve_readback(
        self, data: dict[str, object], *, from_profile: bool
    ) -> int | None:
        """Return usable reserve feedback for the configured profile."""
        reserve = coerce_optional_int(data.get("batteryBackupPercentage"))
        if self._reserve_write_in_flight or reserve is None or not 0 <= reserve <= 100:
            return None
        raw_profile = data.get("profile")
        profile = self._configured_profile_key(raw_profile)
        if raw_profile is not None and profile is None:
            return None
        pending = self._pending_reserve_readback
        if not from_profile and (
            pending is not None
            or self._pending_requires_authoritative_confirmation()
            or self._settings_profile_is_stale_after_authoritative_read(profile)
        ):
            return None
        if pending is None:
            configured_profile = profile
            if configured_profile is None:
                latest_profile = self._reserve_profile_readback
                cached_profile = self.battery_state._battery_profile
                if from_profile or (
                    latest_profile is not None
                    and latest_profile.profile == cached_profile
                ):
                    configured_profile = cached_profile
            if configured_profile == "backup_only":
                return 100
            limits = self._reserve_readback_for_profile(
                (configured_profile or "") if from_profile else ""
            )
            readback_limits = self._profile_reserve_limits(data, limits)
            settings_limits = self._settings_limits_for_profile(
                configured_profile or self.battery_state._battery_profile
            )
            if (
                from_profile
                and readback_limits == (None, None)
                and not limits.reserve_write_confirmed
                and settings_limits == _SettingsReserveLimits()
            ):
                return self.normalize_battery_reserve_for_profile(
                    configured_profile or "self-consumption", reserve
                )
            minimum, maximum = self._effective_reserve_readback_limits(
                readback_limits, settings_limits
            )
            return reserve if minimum <= reserve <= maximum else None
        if profile is None or profile != self.battery_state._battery_pending_profile:
            return None
        if profile == "backup_only":
            return reserve if reserve == 100 else None
        if profile in {"cost_savings", "ai_optimisation"}:
            raw_subtype = data.get("operationModeSubType")
            subtype = (
                pending.observed_subtype
                if raw_subtype is None and not pending.require_explicit_subtype
                else self._reserve_observed_subtype(raw_subtype)
            )
            if not self._pending_subtype_matches(subtype):
                return None
        if pending.require_explicit_subtype:
            profile_min, profile_max = self._reserve_profile_bounds
            settings_min, settings_max = self._locked_ai_reserve_settings_bounds()
            lower = self._reserve_readback_bound(
                data.get("batteryBackupPercentageMin"), profile_min
            )
            upper = self._reserve_readback_bound(
                data.get("batteryBackupPercentageMax"), profile_max
            )
            minimum = settings_min if lower is None else lower
            maximum = settings_max if upper is None else upper
            return reserve if minimum <= reserve <= maximum else None
        limits = self._reserve_readback_for_profile(profile)
        min_reserve, max_reserve = self._effective_reserve_readback_limits(
            self._profile_reserve_limits(data, limits),
            self._settings_limits_for_profile(profile),
        )
        return reserve if min_reserve <= reserve <= max_reserve else None

    def profile_transition_reserve(
        self, data: dict[str, object], profile: str | None
    ) -> int | None:
        """Normalize reserve on a legacy profile or subtype change."""
        reserve = self._coerce_optional_int(data.get("batteryBackupPercentage"))
        if reserve is None:
            return None
        return self.normalize_battery_reserve_for_profile(
            profile or self.battery_state._battery_profile or "self-consumption",
            reserve,
        )

    def _reserve_readback_for_profile(self, profile: str) -> _ReserveProfileReadback:
        cached = self._reserve_profile_readback
        if cached is not None and cached.profile == profile:
            return cached
        return _ReserveProfileReadback(profile)

    def _discard_reserve_readback_for_other_profiles(self, profile: str) -> None:
        readback = self._reserve_profile_readback
        if readback is not None and readback.profile != profile:
            self._reserve_profile_readback = None
        settings_subtype = self._settings_reserve_subtype
        if settings_subtype is not None and settings_subtype[0] != profile:
            self._settings_reserve_subtype = None
        settings_limits = self._profile_settings_reserve_limits
        if settings_limits is not None and settings_limits[0] != profile:
            self._profile_settings_reserve_limits = None

    def _note_profile_reserve_readback(
        self, data: dict[str, object], profile: str | None
    ) -> None:
        if profile is not None:
            self._discard_reserve_readback_for_other_profiles(profile)
        subtype = self._reserve_observed_subtype(data.get("operationModeSubType"))
        if profile is None or self._reserve_write_in_flight:
            if subtype is not None and (
                profile is not None or data.get("profile") is None
            ):
                self._discard_conflicting_reserve_subtypes(subtype)
            return
        pending = self._pending_reserve_readback
        if (
            pending is not None
            and profile != self.battery_state._battery_pending_profile
        ):
            pending.observed_subtype = None
            return
        limits = self._reserve_readback_for_profile(profile)
        readback_limits = self._profile_reserve_limits(data, limits)
        minimum, maximum = self._effective_reserve_readback_limits(
            readback_limits, self._settings_limits_for_profile(profile)
        )
        if minimum <= maximum:
            limits.minimum, limits.maximum = readback_limits
        if subtype is not None:
            self._discard_conflicting_settings_subtype(subtype)
            limits.observed_subtype = subtype
            limits.subtype_observed_mono = time.monotonic()
            if pending is not None:
                pending.observed_subtype = subtype
        self._reserve_profile_readback = limits

    def _discard_conflicting_reserve_subtypes(self, subtype: str | None) -> None:
        """Discard subtype evidence contradicted by a Profile response."""
        readback = self._reserve_profile_readback
        if readback is not None and readback.observed_subtype != subtype:
            readback.observed_subtype = None
            readback.subtype_observed_mono = None
        self._discard_conflicting_settings_subtype(subtype)
        pending = self._pending_reserve_readback
        if pending is not None and pending.observed_subtype != subtype:
            pending.observed_subtype = None

    def _discard_conflicting_settings_subtype(self, subtype: str | None) -> None:
        settings_subtype = self._settings_reserve_subtype
        if settings_subtype is not None and settings_subtype[1] != subtype:
            self._settings_reserve_subtype = None

    def _profile_reserve_limits(
        self, data: dict[str, object], cached: _ReserveProfileReadback
    ) -> tuple[int | None, int | None]:
        return (
            self._reserve_readback_bound(
                data.get("batteryBackupPercentageMin"), cached.minimum
            ),
            self._reserve_readback_bound(
                data.get("batteryBackupPercentageMax"), cached.maximum
            ),
        )

    def _effective_reserve_readback_limits(
        self, limits: tuple[int | None, int | None], settings: _SettingsReserveLimits
    ) -> tuple[int, int]:
        lower, upper = limits
        minimum, maximum = settings.bounds()
        return (
            minimum if lower is None else lower,
            maximum if upper is None else upper,
        )

    def _reserve_observed_subtype(self, value: object) -> str | None:
        if not isinstance(value, str):
            return None
        # An explicit empty value is distinct from missing subtype evidence.
        return "" if value == "" else self._normalize_battery_sub_type(value)

    def _scoped_settings_limits(self, profile: str) -> _SettingsReserveLimits | None:
        scoped = self._profile_settings_reserve_limits
        if scoped is not None and scoped[0] == profile:
            return scoped[1]
        return None

    def _settings_limits_for_profile(
        self, profile: str | None
    ) -> _SettingsReserveLimits:
        site = self._site_settings_reserve_limits
        if profile is not None:
            scoped = self._scoped_settings_limits(profile)
            if scoped is not None:
                limits = scoped.with_defaults(site)
                minimum, maximum = limits.bounds()
                if minimum <= maximum:
                    return limits
        return site

    def _note_settings_reserve_limits(
        self,
        profile: str | None,
        reserve_min: int | None,
        reserve_max: int | None,
        soc_floor: int | None,
    ) -> None:
        site = self._site_settings_reserve_limits
        previous = site if profile is None else self._scoped_settings_limits(profile)
        if previous is None:
            previous = _SettingsReserveLimits()
        limits = _SettingsReserveLimits(
            self._reserve_readback_bound(reserve_min, previous.minimum),
            self._reserve_readback_bound(reserve_max, previous.maximum),
            self._reserve_readback_bound(soc_floor, previous.soc_floor),
        )
        effective = limits if profile is None else limits.with_defaults(site)
        minimum, maximum = effective.bounds()
        if minimum > maximum:
            return
        if profile is None:
            self._site_settings_reserve_limits = limits
        else:
            self._profile_settings_reserve_limits = (profile, limits)

    def _configured_reserve_subtype(self, profile: str) -> str | None:
        readback = self._reserve_profile_readback
        if (
            readback is not None
            and readback.profile == profile
            and readback.observed_subtype is not None
        ):
            return readback.observed_subtype
        state = self.battery_state
        if state._battery_profile != profile:
            return None
        settings_subtype = self._settings_reserve_subtype
        if settings_subtype is not None and settings_subtype[0] == profile:
            return settings_subtype[1]
        return None

    def _profile_reserve_subtype_is_fresh(self, profile: str) -> bool:
        observed = self._reserve_readback_for_profile(profile).subtype_observed_mono
        return observed is not None and (
            time.monotonic() - observed
            <= self._battery_profile_refresh_cache_ttl_seconds(
                BATTERY_SETTINGS_CACHE_TTL
            )
        )

    @staticmethod
    def _reserve_readback_bound(value: object, cached: int | None) -> int | None:
        bound = coerce_optional_int(value)
        if bound is not None and 0 <= bound <= 100:
            return bound
        return cached

    def _coerce_optional_float(self, value: object) -> float | None:
        return coerce_optional_float(value)

    def _coerce_optional_kwh(self, value: object) -> float | None:
        func = getattr(self.coordinator, "_coerce_optional_kwh", None)
        if callable(func):
            return cast(float | None, func(value))
        return None

    def _parse_percent_value(self, value: object) -> float | None:
        func = getattr(self.coordinator, "_parse_percent_value", None)
        if callable(func):
            return cast(float | None, func(value))
        return None

    def _normalize_battery_status_text(self, value: object) -> str | None:
        func = getattr(self.coordinator, "_normalize_battery_status_text", None)
        if callable(func):
            return cast(str | None, func(value))
        return None

    def _battery_status_severity_value(self, status: str | None) -> int:
        func = getattr(self.coordinator, "_battery_status_severity_value", None)
        if callable(func):
            return cast(int, func(status))
        return 0

    def _battery_storage_key(
        self,
        payload: dict[str, object],
        *,
        ambiguous_ids: frozenset[int] = frozenset(),
    ) -> str | None:
        key = self.storage_key_from_status(payload)
        if key is None:
            return None
        known = self.battery_state._battery_storage_data
        reported_serial = coerce_device_serial(payload.get("serial_number"))
        if reported_serial is not None:
            if key in known:
                return key
            known_serial_keys = [
                previous_key
                for previous_key, record in known.items()
                if coerce_device_serial(record.get("serial_number")) == reported_serial
            ]
            if known_serial_keys:
                return known_serial_keys[0] if len(known_serial_keys) == 1 else None
        battery_id = self._numeric_storage_id(payload.get("id"))
        if battery_id is None:
            return key
        fallback_key = f"id_{battery_id}"
        if battery_id in ambiguous_ids:
            fallback = known.get(fallback_key)
            if reported_serial is None or (
                fallback is not None
                and coerce_device_serial(fallback.get("serial_number")) is None
            ):
                return None
            return key
        known_keys = [
            serial
            for serial, record in known.items()
            if coerce_optional_int(record.get("battery_id")) == battery_id
        ]
        if len(known_keys) == 1 and (
            reported_serial is None
            or (
                known_keys[0] == fallback_key
                and coerce_device_serial(known[fallback_key].get("serial_number"))
                is None
            )
        ):
            return known_keys[0]
        return None if reported_serial is None and known_keys else key

    @staticmethod
    def storage_key_from_status(payload: dict[str, object]) -> str | None:
        """Read the storage serial or the endpoint's numeric ID fallback."""
        raw_serial = payload.get("serial_number")
        if raw_serial is not None and type(raw_serial) not in (str, int):
            return None
        serial = coerce_device_serial(raw_serial)
        if serial:
            return serial
        storage_id = BatteryRuntime._numeric_storage_id(payload.get("id"))
        if storage_id is not None:
            return f"id_{storage_id}"
        return None

    @staticmethod
    def _numeric_storage_id(value: object) -> int | None:
        return coerce_optional_int(BatteryRuntime.normalize_battery_id(value))

    @staticmethod
    def normalize_battery_id(value: object) -> str | None:
        """Normalize the numeric battery identifier carried by status rows."""
        if value is None:
            return None
        if isinstance(value, bool):
            return None
        if isinstance(value, int):
            return str(value)
        if isinstance(value, float):
            if not value.is_integer():
                return None
            return str(int(value))
        if not isinstance(value, str):
            return None
        try:
            cleaned = value.strip().replace(",", "")
        except Exception:  # noqa: BLE001
            return None
        if not cleaned:
            return None
        if cleaned[0] in ("+", "-"):
            sign = cleaned[0]
            digits = cleaned[1:]
        else:
            sign = ""
            digits = cleaned
        if not digits.isdigit():
            return None
        return f"{sign}{digits}"

    def _refresh_cached_topology(self) -> None:
        func = getattr(self.coordinator, "_refresh_cached_topology", None)
        if callable(func):
            func()

    def _normalize_battery_grid_mode(self, value: object) -> str | None:
        func = getattr(self.coordinator, "_normalize_battery_grid_mode", None)
        if callable(func):
            return cast(str | None, func(value))
        return None

    def _normalize_minutes_of_day(self, value: object) -> int | None:
        func = getattr(self.coordinator, "_normalize_minutes_of_day", None)
        if callable(func):
            return cast(int | None, func(value))
        return None

    def _copy_dry_contact_settings_entry(
        self, entry: dict[str, object]
    ) -> dict[str, object]:
        return copy_dry_contact_settings_entry(entry)

    def _dry_contact_settings_looks_like_entry(self, entry: object) -> bool:
        return dry_contact_settings_looks_like_entry(entry)

    def _normalize_dry_contact_schedule_windows(
        self, windows: object
    ) -> list[dict[str, object]]:
        return normalize_dry_contact_schedule_windows(
            windows, self._coerce_optional_text
        )

    def _dry_contact_identity_candidates(
        self,
        value: dict[str, object],
    ) -> list[tuple[str, str]]:
        return dry_contact_identity_candidates(value, self._coerce_optional_text)

    def _dry_contact_identity_map(self, value: dict[str, object]) -> dict[str, str]:
        return dry_contact_identity_map(value, self._coerce_optional_text)

    @staticmethod
    def _dry_contact_member_dedupe_key(
        identities: dict[str, str], index: int
    ) -> tuple[tuple[str, str], ...]:
        return dry_contact_member_dedupe_key(identities, index)

    @staticmethod
    def _dry_contact_match_conflicts(
        member_identities: dict[str, str],
        entry_identities: dict[str, str],
    ) -> bool:
        return dry_contact_match_conflicts(member_identities, entry_identities)

    def _dry_contact_member_is_dry_contact(self, member: object) -> bool:
        return dry_contact_member_is_dry_contact(member, self._coerce_optional_text)

    def _dry_contact_members_for_settings(self) -> list[dict[str, object]]:
        members: list[dict[str, object]] = []
        seen_keys: set[tuple[tuple[str, str], ...]] = set()

        def _append_member(raw_member: object) -> None:
            if not isinstance(raw_member, dict):
                return
            if member_is_retired(raw_member):
                return
            sanitized = sanitize_member(raw_member)
            if not sanitized:
                return
            sanitized_payload = cast(dict[str, object], sanitized)
            identities = self._dry_contact_identity_map(sanitized_payload)
            dedupe_key = self._dry_contact_member_dedupe_key(identities, len(members))
            if dedupe_key in seen_keys:
                return
            seen_keys.add(dedupe_key)
            members.append(sanitized_payload)

        envoy_bucket = self.coordinator.inventory_view.type_bucket("envoy")
        if envoy_bucket is None:
            envoy_bucket = {}
        envoy_members = (
            envoy_bucket.get("devices") if isinstance(envoy_bucket, dict) else None
        )
        if isinstance(envoy_members, list):
            for member in envoy_members:
                if self._dry_contact_member_is_dry_contact(member):
                    _append_member(member)

        dry_bucket = self.coordinator.inventory_view.type_bucket("dry_contact")
        if dry_bucket is None:
            dry_bucket = {}
        dry_members = (
            dry_bucket.get("devices") if isinstance(dry_bucket, dict) else None
        )
        if isinstance(dry_members, list):
            for member in dry_members:
                _append_member(member)

        return members

    def _match_dry_contact_settings(
        self,
        members: list[dict[str, object]],
        *,
        settings_entries: list[dict[str, object]],
    ) -> tuple[list[dict[str, object] | None], list[dict[str, object]]]:
        return match_dry_contact_settings(
            members,
            settings_entries=settings_entries,
            coerce_text=self._coerce_optional_text,
        )

    def _current_schedule_window_from_coordinator(
        self,
    ) -> tuple[int | None, int | None]:
        coord = self.coordinator
        func = getattr(coord, "current_charge_from_grid_schedule_window", None)
        if callable(func):
            return cast(tuple[int | None, int | None], func())
        func = getattr(coord, "_current_charge_from_grid_schedule_window", None)
        if callable(func):
            return cast(tuple[int | None, int | None], func())
        return self.current_charge_from_grid_schedule_window()

    normalize_battery_profile_key = staticmethod(normalize_battery_profile_key)

    def _configured_profile_key(self, value: object) -> str | None:
        return (
            self.normalize_battery_profile_key(value)
            if isinstance(value, str)
            else None
        )

    def battery_profile_readback_key(
        self, value: object, *, settings: bool = False
    ) -> str | None:
        profile = self._configured_profile_key(value)
        if settings:
            return self._corroborated_readback_profile(profile)
        return None if profile in _INCOMPLETE_BATTERY_PROFILES else profile

    def battery_profile_feedback_key(
        self, value: object, *, settings: bool
    ) -> str | None:
        profile = self.battery_profile_readback_key(value, settings=settings)
        if settings:
            if self._settings_profile_is_stale_after_authoritative_read(profile):
                # A legacy manual transition can supply companion fields before
                # Profile confirms the target. AI-managed settings stay isolated.
                if (
                    profile != self.coordinator.battery_pending_profile
                    or self.ai_optimisation_blocks_writes
                ):
                    return None
        elif self._read_profile_is_stale_after_write(profile):
            return None
        return profile

    def normalize_live_battery_mode_profile(self, value: object) -> str | None:
        if value is None:
            return None
        try:
            normalized = str(value).strip().lower()
        except Exception:  # noqa: BLE001
            return None
        if not normalized or normalized in _INCOMPLETE_BATTERY_PROFILES:
            return None
        profile = _LIVE_BATTERY_MODE_PROFILE_ALIASES.get(normalized)
        if profile == "cost_savings":
            # Enphase can report both Cost Savings and AI Optimization as the
            # same live savings mode, so preserve the selected profile when known.
            state = self.battery_state
            pending = (
                None
                if self._system_profile_readback is not None
                else getattr(state, "_battery_pending_profile", None)
            )
            for candidate in (pending, getattr(state, "_battery_profile", None)):
                if candidate in {"cost_savings", "ai_optimisation"}:
                    return cast(str, candidate)
        return profile or self.normalize_battery_profile_key(normalized)

    @staticmethod
    def battery_profile_label(
        profile: str | None, hass: object | None = None
    ) -> str | None:
        return translated_battery_profile_label(profile, hass=hass)

    @staticmethod
    def _normalize_pending_sub_type(
        coordinator: EnphaseCoordinator, profile: str, sub_type: str | None
    ) -> str | None:
        if profile not in {"cost_savings", "ai_optimisation"}:
            return None
        func = getattr(coordinator, "normalize_battery_sub_type", None)
        if callable(func):
            return cast(str | None, func(sub_type))
        func = getattr(coordinator, "_normalize_battery_sub_type", None)
        if callable(func):
            return cast(str | None, func(sub_type))
        return None

    def clear_battery_pending(
        self, *, clear_optimistic: bool = True, clear_backend_pending: bool = True
    ) -> None:
        state = self.battery_state
        self._cancel_reserve_confirmation()
        self._reserve_acknowledgement_supersedes_backend_pending = False
        self._pending_reserve_readback = None
        state._battery_pending_profile = None
        state._battery_pending_reserve = None
        state._battery_pending_sub_type = None
        state._battery_pending_requested_at = None
        state._battery_pending_requested_mono = None
        state._battery_pending_require_exact_settings = True
        state._battery_pending_authoritative_confirmation_required = False
        if clear_backend_pending:
            state._battery_backend_profile_update_pending = None
        state._battery_backend_not_pending_observed_at = None
        if clear_optimistic:
            self.clear_battery_optimistic_profile()
        self._sync_battery_profile_pending_issue()

    @property
    def pending_reserve_mqtt_outcome(self) -> BatteryReserveWriteOutcome | None:
        """Return the response-stream outcome for the current reserve request."""
        pending = self._pending_reserve_readback
        return pending.mqtt_outcome if pending else None

    @property
    def reserve_mqtt_confirmation_pending(self) -> bool:
        """Whether the current reserve write is waiting for its MQTT response."""
        return (
            self.pending_reserve_mqtt_outcome
            is BatteryReserveWriteOutcome.AWAITING_RESPONSE
        )

    @property
    def reserve_request_rejected(self) -> bool:
        """Return whether Enphase explicitly rejected the pending reserve request."""
        return self.pending_reserve_mqtt_outcome is BatteryReserveWriteOutcome.REJECTED

    @property
    def reserve_acknowledgement_supersedes_backend_pending(self) -> bool:
        """Whether the last backend pending sample predates acknowledgement."""
        return self._reserve_acknowledgement_supersedes_backend_pending

    def _cancel_reserve_confirmation(self) -> None:
        if self._reserve_confirmation is not None:
            self._reserve_confirmation.cancel()
            self._reserve_confirmation = None

    def clear_battery_optimistic_profile(self) -> None:
        state = self.battery_state
        state._battery_optimistic_profile = None
        state._battery_optimistic_reserve = None
        state._battery_optimistic_sub_type = None
        state._battery_optimistic_until_mono = None

    def set_battery_optimistic_profile(
        self, profile: str, reserve: int | None, sub_type: str | None
    ) -> None:
        state = self.battery_state
        normalized_profile = self.normalize_battery_profile_key(profile)
        if not normalized_profile:
            self.clear_battery_optimistic_profile()
            return
        state._battery_optimistic_profile = normalized_profile
        state._battery_optimistic_reserve = reserve
        state._battery_optimistic_sub_type = self._normalize_pending_sub_type(
            self.coordinator,
            normalized_profile,
            sub_type,
        )
        state._battery_optimistic_until_mono = (
            time.monotonic() + BATTERY_PROFILE_PENDING_TIMEOUT_S
        )

    def optimistic_battery_profile(self) -> str | None:
        state = self.battery_state
        profile = getattr(state, "_battery_optimistic_profile", None)
        until = getattr(state, "_battery_optimistic_until_mono", None)
        if profile is None or until is None:
            return None
        try:
            expired = time.monotonic() >= float(until)
        except Exception:  # noqa: BLE001
            expired = True
        if expired:
            self.clear_battery_optimistic_profile()
            return None
        return cast(str, profile)

    def optimistic_battery_reserve(self) -> int | None:
        if self.optimistic_battery_profile() is None:
            return None
        return self._coerce_optional_int(
            getattr(self.battery_state, "_battery_optimistic_reserve", None)
        )

    def optimistic_battery_sub_type(self) -> str | None:
        if self.optimistic_battery_profile() is None:
            return None
        return self._normalize_battery_sub_type(
            getattr(self.battery_state, "_battery_optimistic_sub_type", None)
        )

    def _read_profile_is_stale_after_write(self, profile: str | None) -> bool:
        optimistic_profile = self.optimistic_battery_profile()
        return (
            optimistic_profile is not None
            and profile is not None
            and profile != optimistic_profile
        )

    def _note_authoritative_profile_read(self, profile: str | None) -> None:
        state = self.battery_state
        if profile is not None:
            state._battery_profile_authoritative_seen = True
            state._battery_profile_authoritative_seen_mono = time.monotonic()
            displayed = self._system_profile_display_override
            if displayed is not None and displayed.profile != profile:
                self._system_profile_display_override = None
            readback = self._system_profile_readback
            if (
                readback is not None
                and not readback.configured_profile_seen
                and readback.update.requested.get("profile_key") == profile
            ):
                readback.configured_profile_seen = True
                live = self.coordinator.battery_live_profile
                if self._system_profile_display_override is None and (
                    not self.live_system_profile_is_explicit
                    or live
                    in (profile, readback.baseline.live, readback.baseline.configured)
                ):
                    self._remember_confirmed_system_profile(
                        readback,
                        profile,
                        live_caught_up=live == profile
                        and self.live_system_profile_is_explicit,
                    )
        optimistic_profile = self.optimistic_battery_profile()
        if (
            optimistic_profile is not None
            and profile == optimistic_profile
            and getattr(state, "_battery_pending_profile", None) is None
        ):
            self.clear_battery_optimistic_profile()

    def _profile_authoritative_read_is_fresh(
        self, *, observed_mono: float | None = None
    ) -> bool:
        last_seen = observed_mono
        if last_seen is None:
            last_seen = getattr(
                self.battery_state, "_battery_profile_authoritative_seen_mono", None
            )
        if last_seen is None:
            return False
        try:
            age = time.monotonic() - float(last_seen)
        except Exception:  # noqa: BLE001
            return False
        return age <= self._battery_profile_refresh_cache_ttl_seconds(
            BATTERY_SETTINGS_CACHE_TTL
        )

    def _settings_profile_is_stale_after_authoritative_read(
        self, profile: str | None
    ) -> bool:
        if profile is None:
            return False
        state = self.battery_state
        return (
            bool(getattr(state, "_battery_profile_authoritative_seen", False))
            and self._profile_authoritative_read_is_fresh()
            and getattr(state, "_battery_profile", None) is not None
            and profile != getattr(state, "_battery_profile", None)
        )

    def _pending_requires_authoritative_confirmation(self) -> bool:
        return bool(
            getattr(
                self.battery_state,
                "_battery_pending_authoritative_confirmation_required",
                False,
            )
        )

    def _pending_authoritative_confirmation_received(
        self, *, profile_reserve: int | None = None
    ) -> bool:
        if not self._pending_requires_authoritative_confirmation():
            return True
        state = self.battery_state
        if self._pending_reserve_readback is not None and (
            self.reserve_mqtt_confirmation_pending
            or profile_reserve != state._battery_pending_reserve
        ):
            return False
        pending_profile = getattr(state, "_battery_pending_profile", None)
        pending_requested_at = getattr(state, "_battery_pending_requested_at", None)
        live_sample_utc = getattr(state, "_battery_live_profile_sample_utc", None)
        if (
            pending_profile
            and (
                self._system_profile_readback is None
                or self.live_system_profile_is_explicit
            )
            and getattr(state, "_battery_live_profile", None) == pending_profile
            and isinstance(pending_requested_at, datetime)
            and isinstance(live_sample_utc, datetime)
            and pending_requested_at.tzinfo is not None
            and live_sample_utc.tzinfo is not None
            and live_sample_utc >= pending_requested_at
        ):
            return True
        if getattr(state, "_battery_profile", None) != pending_profile:
            return False
        pending_requested_mono = getattr(state, "_battery_pending_requested_mono", None)
        authoritative_seen_mono = getattr(
            state, "_battery_profile_authoritative_seen_mono", None
        )
        if pending_requested_mono is None or authoritative_seen_mono is None:
            return False
        try:
            return float(authoritative_seen_mono) >= float(pending_requested_mono)
        except Exception:  # noqa: BLE001
            return False

    def confirm_battery_pending(self) -> None:
        state = self.battery_state
        pending_profile = getattr(state, "_battery_pending_profile", None)
        if pending_profile and (
            getattr(state, "_battery_profile", None) == pending_profile
            or getattr(state, "_battery_live_profile", None) == pending_profile
        ):
            pending_reserve = getattr(state, "_battery_pending_reserve", None)
            reserve_readback = self._pending_reserve_readback
            pending_sub_type = self._normalize_battery_sub_type(
                getattr(state, "_battery_pending_sub_type", None)
            )
            if reserve_readback is not None:
                pending_sub_type = reserve_readback.observed_subtype or None
            self._discard_reserve_readback_for_other_profiles(pending_profile)
            if (
                reserve_readback is None
                and state._battery_pending_require_exact_settings
                and pending_profile in {"cost_savings", "ai_optimisation"}
            ):
                self._discard_conflicting_reserve_subtypes(pending_sub_type or "")
            state._battery_profile = pending_profile
            if (
                self._system_profile_readback is not None
                and self.live_system_profile_is_explicit
                and state._battery_live_profile == pending_profile
            ):
                self._remember_confirmed_system_profile(
                    self._system_profile_readback, pending_profile, live_caught_up=True
                )
            if pending_reserve is not None:
                if reserve_readback is not None:
                    limits = self._reserve_readback_for_profile(pending_profile)
                    limits.reserve_write_confirmed = True
                    self._reserve_profile_readback = limits
                    normalized_reserve = pending_reserve
                else:
                    normalized_reserve = self.normalize_battery_reserve_for_profile(
                        pending_profile, pending_reserve
                    )
                state._battery_backup_percentage = normalized_reserve
                self.remember_battery_reserve(pending_profile, normalized_reserve)
            if pending_profile in {"cost_savings", "ai_optimisation"}:
                state._battery_operation_mode_sub_type = pending_sub_type
            else:
                state._battery_operation_mode_sub_type = None
        # Matching configured readback resolves local intent, but Enphase can
        # still report that its gateway update is pending. Keep that observation
        # until another read supplies a new flag.
        self.clear_battery_pending(clear_backend_pending=False)

    def clear_battery_settings_write_pending(self) -> None:
        self.battery_state._battery_settings_last_write_mono = None

    @staticmethod
    def _schedule_toggle_target_attr(schedule_type: str) -> str:
        return f"_battery_{str(schedule_type).lower()}_toggle_target_enabled"

    def _set_schedule_family_toggle_target(
        self, schedule_type: str, enabled: bool | None
    ) -> None:
        attr_name = self._schedule_toggle_target_attr(schedule_type)
        state = self.battery_state
        setattr(state, attr_name, enabled)
        if state is not self.coordinator:
            setattr(self.coordinator, attr_name, enabled)

    def _clear_schedule_family_toggle_target(self, schedule_type: str) -> None:
        self._set_schedule_family_toggle_target(schedule_type, None)

    def set_battery_pending(
        self,
        *,
        profile: str,
        reserve: int,
        sub_type: str | None,
        require_exact_settings: bool = True,
        require_reserve_readback: bool = False,
        reserve_observed_subtype: str | None = None,
        require_explicit_reserve_subtype: bool = False,
        mqtt_outcome: BatteryReserveWriteOutcome | None = None,
        dispatched_at: _ReserveDispatchTime | None = None,
    ) -> None:
        coord = self.coordinator
        state = self.battery_state
        self._cancel_reserve_confirmation()
        self._reserve_acknowledgement_supersedes_backend_pending = False
        self._invalidate_battery_profile_reads()
        self._pending_reserve_readback = (
            _PendingReserveReadback(
                sub_type,
                reserve_observed_subtype,
                require_explicit_reserve_subtype,
                mqtt_outcome,
            )
            if require_reserve_readback
            else None
        )
        state._battery_pending_profile = profile
        state._battery_pending_reserve = reserve
        state._battery_pending_sub_type = self._normalize_pending_sub_type(
            coord, profile, sub_type
        )
        started = dispatched_at or _ReserveDispatchTime(
            dt_util.utcnow(), time.monotonic()
        )
        state._battery_pending_requested_at = started.utc
        state._battery_pending_requested_mono = started.monotonic
        state._battery_pending_require_exact_settings = bool(require_exact_settings)
        state._battery_pending_authoritative_confirmation_required = True
        state._battery_backend_profile_update_pending = None
        state._battery_backend_not_pending_observed_at = None
        if mqtt_outcome is None:
            self.set_battery_optimistic_profile(profile, reserve, sub_type)
        else:
            self.clear_battery_optimistic_profile()
        self._sync_battery_profile_pending_issue()
        coord.publish_runtime_state_update("system_profile")

    def _invalidate_battery_profile_reads(self) -> None:
        # Reads started before this accepted write cannot replace newer readback.
        self._system_profile_readback = None
        state = self.battery_state
        state._battery_profile_read_generation = (
            getattr(state, "_battery_profile_read_generation", 0) + 1
        )
        self.profile_mismatch.invalidate()

    @property
    def profile_readback_fast(self) -> bool:
        """Use the configured fast interval only within the confirmation window."""
        age = getattr(self.coordinator, "battery_pending_age_seconds", None)
        return bool(
            getattr(self.battery_state, "_battery_pending_profile", None)
            and (age is None or age < BATTERY_PROFILE_PENDING_TIMEOUT_S)
        )

    def _backend_not_pending_clear_grace_seconds(self) -> int:
        polling_interval = self._coerce_optional_int(
            getattr(self.battery_state, "_battery_polling_interval_s", None)
        )
        if polling_interval is None or polling_interval <= 0:
            return FAST_TOGGLE_POLL_HOLD_S
        return max(int(polling_interval), FAST_TOGGLE_POLL_HOLD_S)

    def _battery_profile_refresh_cache_ttl_seconds(self, default_ttl: float) -> float:
        if getattr(self.battery_state, "_battery_pending_profile", None):
            entry = getattr(self.coordinator, "config_entry", None)
            options = entry.options if entry is not None else {}
            fast, slow = normalize_poll_intervals(
                options.get(OPT_FAST_POLL_INTERVAL, DEFAULT_FAST_POLL_INTERVAL),
                options.get(
                    OPT_SLOW_POLL_INTERVAL,
                    getattr(
                        self.coordinator,
                        "_configured_slow_poll_interval",
                        DEFAULT_SLOW_POLL_INTERVAL,
                    ),
                ),
            )
            return float(fast if self.profile_readback_fast else slow)
        current_interval = None
        update_interval = getattr(self.coordinator, "update_interval", None)
        total_seconds = getattr(update_interval, "total_seconds", None)
        if callable(total_seconds):
            try:
                current_interval = float(total_seconds())
            except Exception:
                current_interval = None
        if current_interval is None or current_interval <= 0:
            slow_interval = self._coerce_optional_int(
                getattr(self.coordinator, "_configured_slow_poll_interval", None)
            )
            if slow_interval is not None and slow_interval > 0:
                current_interval = float(slow_interval)
        polling_interval = self._coerce_optional_int(
            getattr(self.battery_state, "_battery_polling_interval_s", None)
        )
        if polling_interval is not None and polling_interval > 0:
            if current_interval is None or current_interval <= 0:
                current_interval = float(polling_interval)
            else:
                current_interval = max(current_interval, float(polling_interval))
        if current_interval is None or current_interval <= 0:
            return float(default_ttl)
        return min(float(default_ttl), current_interval)

    def _battery_status_cached(self, now: float, *, force: bool) -> bool:
        until = self.battery_state._battery_status_cache_until
        return bool(
            not force
            and until
            and now < until
            and not self.coordinator.control_updates.needs_readback("battery_status")
        )

    def battery_status_refresh_due(self, *, force: bool = False) -> bool:
        coord = self.coordinator
        now = time.monotonic()
        if self._battery_status_cached(now, force=force):
            return False
        fetcher = getattr(coord.client, "battery_status", None)
        if not callable(fetcher):
            return False
        return self.health.endpoint_family_should_run("battery_status", force=force)

    def battery_backup_history_refresh_due(self, *, force: bool = False) -> bool:
        coord = self.coordinator
        state = self.battery_state
        now = time.monotonic()
        if not force and state._battery_backup_history_cache_until:
            if now < state._battery_backup_history_cache_until:
                return False
        fetcher = getattr(coord.client, "battery_backup_history", None)
        if not callable(fetcher):
            return False
        return self.health.endpoint_family_should_run(
            "battery_backup_history", force=force
        )

    def profile_source_due(self, family: str) -> bool:
        """Keep confirmation reads eligible across asynchronous reserve acknowledgements."""
        return family in _PROFILE_SOURCES and (
            family in self._reserve_reads_due
            or self.profile_readback_fast
            or self.control_readback_fast(family)
        )

    def locked_settings_due(self) -> bool:
        """Settings may have completed before Profile revealed the AI lock."""
        seen = self.coordinator.endpoint_family_last_success_mono("battery_settings")
        return (
            seen is not None
            and self._locked_ai_profile
            and time.monotonic() - seen
            >= self._battery_profile_refresh_cache_ttl_seconds(
                BATTERY_SETTINGS_CACHE_TTL
            )
        )

    def _profile_source_cached(
        self, family: str, until: float | None, now: float, *, force: bool
    ) -> bool:
        """Check identical deadlines at planning time and after lock acquisition."""
        return bool(
            not force
            and until
            and now < until
            and not self.profile_source_due(family)
            and not (family == "battery_settings" and self.locked_settings_due())
        )

    def control_readback_fast(self, group: str) -> bool:
        runtime = getattr(self.coordinator, "control_updates", None)
        return bool(
            runtime
            and any(
                update.status == "pending" and update.group == group
                for (_control, serial), update in runtime.updates.items()
                if serial is None
            )
        )

    def invalidate_settings_control_observations(self) -> None:
        """Require confirmation reads started after the accepted settings write."""
        runtime = getattr(self.coordinator, "control_updates", None)
        if runtime:
            for (control, serial), update in runtime.updates.items():
                if (
                    serial is None
                    and update.group == "battery_settings"
                    and update.submitting
                ):
                    runtime.invalidate_observations(control)

    def battery_settings_refresh_due(self, *, force: bool = False) -> bool:
        coord = self.coordinator
        state = self.battery_state
        now = time.monotonic()
        if self._profile_source_cached(
            "battery_settings", state._battery_settings_cache_until, now, force=force
        ):
            return False
        fetcher = getattr(coord.client, "battery_settings_details", None)
        if not callable(fetcher):
            return False
        return self.health.endpoint_family_should_run("battery_settings", force=force)

    def battery_schedules_refresh_due(self, *, force: bool = False) -> bool:
        coord = self.coordinator
        fetcher = getattr(coord.client, "battery_schedules", None)
        if not callable(fetcher):
            return False
        return self.health.endpoint_family_should_run("battery_schedules", force=force)

    def battery_site_settings_refresh_due(self, *, force: bool = False) -> bool:
        coord = self.coordinator
        state = self.battery_state
        now = time.monotonic()
        if not force and state._battery_site_settings_cache_until:
            if now < state._battery_site_settings_cache_until:
                return False
        fetcher = getattr(coord.client, "battery_site_settings", None)
        if not callable(fetcher):
            return False
        return self.health.endpoint_family_should_run(
            "battery_site_settings", force=force
        )

    def grid_control_check_refresh_due(self, *, force: bool = False) -> bool:
        coord = self.coordinator
        if not force:
            return False
        state = self.battery_state
        state_present = any(
            getattr(state, attr, None) is not None
            for attr in (
                "_grid_control_supported",
                "_grid_control_disable",
                "_grid_control_active_download",
                "_grid_control_sunlight_backup_system_check",
                "_grid_control_grid_outage_check",
                "_grid_control_user_initiated_toggle",
            )
        )
        fetcher = getattr(coord.client, "grid_control_check", None)
        if not callable(fetcher):
            return state_present
        family = "grid_control_check"
        if self.health.endpoint_family_should_run(family, force=force):
            return True
        return (
            state_present
            and coord._endpoint_family_state(family).cooldown_active
            and not coord._endpoint_family_can_use_stale(family)
        )

    def _grid_mode_live_status(self) -> LiveStatusRuntime | None:
        runtime: LiveStatusRuntime | None = getattr(
            self.coordinator, "live_status_runtime", None
        )
        if runtime is not None and (
            runtime.sampling_enabled or runtime.live_power_active
        ):
            return runtime
        return None

    def _grid_mode_status_cached(self, now: float, *, force: bool) -> bool:
        if force or self.control_readback_fast("grid_mode"):
            return False
        live_status = self._grid_mode_live_status()
        if live_status is not None:
            if live_status.covers_grid_mode_read:
                self._grid_mode_read_deferred = True
                # MQTT covers the relay value, but only the dedicated endpoint
                # can clear its own failure. Keep its normal retry deadline.
                return not self.coordinator.endpoint_family_has_failures(
                    "grid_mode_status"
                )
        return now < (self.battery_state._grid_mode_status_cache_until or 0.0)

    @property
    def grid_mode_requires_fresh_readback(self) -> bool:
        """Require a dedicated reading for decisions during or after MQTT deferral."""
        if self._grid_mode_read_deferred:
            return True
        live_status = self._grid_mode_live_status()
        return live_status is not None and live_status.covers_grid_mode_read

    def grid_mode_status_refresh_due(self, *, force: bool = False) -> bool:
        coord = self.coordinator
        state = self.battery_state
        now = time.monotonic()
        if self._grid_mode_status_cached(now, force=force):
            return False
        state_present = any(
            getattr(state, attr, None) is not None
            for attr in (
                "_grid_mode_status_supported",
                "_grid_mode_status",
                "_grid_mode_status_raw",
            )
        )
        fetcher = getattr(coord.client, "site_livestream_payload", None)
        if not callable(fetcher):
            return state_present
        family = "grid_mode_status"
        if self.health.endpoint_family_should_run(family, force=force):
            return True
        return (
            state_present
            and coord._endpoint_family_state(family).cooldown_active
            and not coord._endpoint_family_can_use_stale(family)
        )

    def grid_outage_context_refresh_due(self, *, force: bool = False) -> bool:
        coord = self.coordinator
        state = self.battery_state
        now = time.monotonic()
        if not force and state._grid_outage_context_cache_until:
            if now < state._grid_outage_context_cache_until:
                return False
        state_present = any(
            getattr(state, attr, None) is not None
            for attr in (
                "_grid_outage_context_supported",
                "_grid_outage_is_grid_outage",
                "_grid_outage_show_grid_connect",
                "_grid_outage_has_battery",
                "_grid_outage_is_sunlight_backup",
            )
        )
        fetcher = getattr(coord.client, "off_grid_due_to_grid_outage", None)
        if not callable(fetcher):
            return state_present
        family = "grid_outage_context"
        if self.health.endpoint_family_should_run(family, force=force):
            return True
        return (
            state_present
            and coord._endpoint_family_state(family).cooldown_active
            and not coord._endpoint_family_can_use_stale(family)
        )

    def dry_contact_settings_refresh_due(self, *, force: bool = False) -> bool:
        coord = self.coordinator
        state = self.battery_state
        now = time.monotonic()
        if not force and state._dry_contact_settings_cache_until:
            if now < state._dry_contact_settings_cache_until:
                return False
        state_present = (
            getattr(state, "_dry_contact_settings_supported", None) is not None
        )
        fetcher = getattr(coord.client, "dry_contacts_settings", None)
        if not callable(fetcher):
            return state_present
        family = "dry_contact_settings"
        if self.health.endpoint_family_should_run(family, force=force):
            return True
        return (
            state_present
            and coord._endpoint_family_state(family).cooldown_active
            and not coord._endpoint_family_can_use_stale(family)
        )

    def storm_guard_refresh_due(self, *, force: bool = False) -> bool:
        coord = self.coordinator
        state = self.battery_state
        now = time.monotonic()
        if self._profile_source_cached(
            "storm_guard", state._storm_guard_cache_until, now, force=force
        ):
            return False
        fetcher = getattr(coord.client, "storm_guard_profile", None)
        if not callable(fetcher):
            return False
        return self.health.endpoint_family_should_run("storm_guard", force=force)

    def storm_alert_refresh_due(self, *, force: bool = False) -> bool:
        coord = self.coordinator
        state = self.battery_state
        now = time.monotonic()
        if not force and state._storm_alert_cache_until:
            if now < state._storm_alert_cache_until:
                return False
        fetcher = getattr(coord.client, "storm_guard_alert", None)
        if not callable(fetcher):
            return False
        return self.health.endpoint_family_should_run("storm_alert", force=force)

    def _battery_control_state_settling(self) -> bool:
        coord = self.coordinator
        state = self.battery_state
        if coord.battery_settings_write_pending:
            return True
        if coord.battery_cfg_schedule_pending:
            return True
        if coord.battery_dtg_schedule_pending:
            return True
        if coord.battery_rbd_schedule_pending:
            return True
        return getattr(state, "_battery_cfg_pending_expires_mono", None) is not None

    def _battery_control_refresh_success_ttl_seconds(self, default_ttl: float) -> float:
        if self._reserve_write_in_flight or self.control_readback_fast(
            "battery_settings"
        ):
            return 0.0
        if self._battery_control_state_settling():
            return 0.0
        return self._idle_profile_ttl(default_ttl)

    @property
    def _locked_ai_profile(self) -> bool:
        return (
            self._reserve_profile_lock is True
            and self.battery_state._battery_profile == "ai_optimisation"
        )

    def _idle_profile_ttl(self, default_ttl: float) -> float:
        if self.profile_readback_fast or self._locked_ai_profile:
            # Locked AI reserve controls require recent settings and profile evidence.
            return self._battery_profile_refresh_cache_ttl_seconds(default_ttl)
        return default_ttl

    def sync_backend_battery_profile_pending(
        self, value: object, *, profile_reserve: int | None = None
    ) -> None:
        state = self.battery_state
        backend_pending = self._coerce_optional_bool(value)
        if backend_pending is not None:
            state._battery_backend_profile_update_pending = backend_pending
            if self._reserve_acknowledgement_supersedes_backend_pending:
                self._reserve_acknowledgement_supersedes_backend_pending = False
                self.coordinator.publish_runtime_state_update("battery_reserve")
        if backend_pending is None:
            return
        if backend_pending:
            state._battery_backend_not_pending_observed_at = None
            return
        if getattr(state, "_battery_pending_profile", None) is None:
            state._battery_backend_not_pending_observed_at = None
            return
        if (
            self.effective_profile_matches_pending()
            and self._pending_authoritative_confirmation_received(
                profile_reserve=profile_reserve
            )
        ):
            self.confirm_battery_pending()
            return
        now = dt_util.utcnow()
        first_observed = getattr(
            state, "_battery_backend_not_pending_observed_at", None
        )
        if first_observed is None:
            state._battery_backend_not_pending_observed_at = now
            return
        pending_age = self.coordinator.battery_pending_age_seconds
        if pending_age is None:
            return
        if pending_age >= self._backend_not_pending_clear_grace_seconds():
            # A locally accepted write still needs a matching profile read before
            # it is treated as successful; otherwise the pending timeout can
            # surface the unconfirmed change.
            if self._pending_requires_authoritative_confirmation():
                return
            self.clear_battery_pending()

    def effective_profile_matches_pending(self) -> bool:
        state = self.battery_state
        pending_profile = getattr(state, "_battery_pending_profile", None)
        if not pending_profile:
            return False
        configured_profile = getattr(state, "_battery_profile", None)
        live_profile = getattr(state, "_battery_live_profile", None)
        if pending_profile not in (configured_profile, live_profile):
            return False
        if not getattr(state, "_battery_pending_require_exact_settings", True):
            return True
        pending_reserve = getattr(state, "_battery_pending_reserve", None)
        if (
            pending_reserve is not None
            and getattr(state, "_battery_backup_percentage", None) != pending_reserve
        ):
            return False
        if pending_profile not in {"cost_savings", "ai_optimisation"}:
            return True
        if self._pending_reserve_readback is not None:
            return self._pending_subtype_matches(
                self._pending_reserve_readback.observed_subtype
            )
        return self._pending_subtype_matches(
            self._normalize_battery_sub_type(
                getattr(state, "_battery_operation_mode_sub_type", None)
            )
        )

    def _pending_subtype_matches(self, effective_subtype: str | None) -> bool:
        reserve_readback = self._pending_reserve_readback
        if reserve_readback is not None:
            return effective_subtype is not None and (
                reserve_readback.expected_subtype is None
                or reserve_readback.expected_subtype == effective_subtype
            )
        pending_subtype = self._normalize_battery_sub_type(
            getattr(self.battery_state, "_battery_pending_sub_type", None)
        )
        if pending_subtype == SAVINGS_OPERATION_MODE_SUBTYPE:
            return bool(effective_subtype == SAVINGS_OPERATION_MODE_SUBTYPE)
        if pending_subtype is None:
            return bool(effective_subtype != SAVINGS_OPERATION_MODE_SUBTYPE)
        return pending_subtype == effective_subtype

    def remember_battery_reserve(
        self, profile: str | None, reserve: int | None
    ) -> None:
        if not profile or reserve is None:
            return
        normalized = self.normalize_battery_profile_key(profile)
        if not normalized or normalized not in BATTERY_PROFILE_DEFAULT_RESERVE:
            return
        self.battery_state._battery_profile_reserve_memory[normalized] = int(reserve)

    def remember_previous_battery_reserves(self, value: object) -> None:
        if not isinstance(value, dict):
            return
        for profile, reserve in value.items():
            normalized = self.normalize_battery_profile_key(profile)
            parsed_reserve = self._coerce_optional_int(reserve)
            if normalized is None or parsed_reserve is None:
                continue
            self.remember_battery_reserve(normalized, parsed_reserve)

    def target_reserve_for_profile(self, profile: str) -> int:
        remembered = self.battery_state._battery_profile_reserve_memory.get(profile)
        if remembered is not None:
            return self.normalize_battery_reserve_for_profile(profile, remembered)
        default = BATTERY_PROFILE_DEFAULT_RESERVE.get(profile, 20)
        return self.normalize_battery_reserve_for_profile(profile, default)

    def current_savings_sub_type(self) -> str | None:
        selected_subtype = current_control_value(
            self.coordinator,
            "system_profile",
            "operation_mode_sub_type",
            self.coordinator.battery_selected_operation_mode_sub_type,
        )
        if selected_subtype == SAVINGS_OPERATION_MODE_SUBTYPE:
            return SAVINGS_OPERATION_MODE_SUBTYPE
        return None

    def target_operation_mode_sub_type(self, profile: str) -> str | None:
        normalized_profile = self.normalize_battery_profile_key(profile)
        if normalized_profile not in {"cost_savings", "ai_optimisation"}:
            return None
        if normalized_profile == "ai_optimisation":
            return SAVINGS_OPERATION_MODE_SUBTYPE
        return self.current_savings_sub_type()

    @staticmethod
    def _expected_reserve_subtype(profile: str, observed: str | None) -> str | None:
        return observed if profile in {"cost_savings", "ai_optimisation"} else None

    def locked_ai_reserve_edit_range(self) -> tuple[int, int] | None:
        """Return the allowed reserve range when the locked exception applies."""
        state = self.battery_state
        now = time.monotonic()
        ttl = self._battery_profile_refresh_cache_ttl_seconds(
            BATTERY_SETTINGS_CACHE_TTL
        )
        if not (
            state._battery_reserve_explicitly_exposed
            and state._battery_profile == "ai_optimisation"
            and now - self._reserve_profile_configured_read_mono <= ttl
            and now - self._reserve_capability_read_mono
            <= BATTERY_SITE_SETTINGS_CACHE_TTL
            and self._reserve_system_task is False
            and now - self._reserve_system_task_read_mono <= ttl
            and self._reserve_profile_lock is True
            and self._reserve_profile_subtype is not None
            and now - self._reserve_settings_read_mono <= ttl
            and self._reserve_settings_context_matches()
            and self._locked_ai_reserve_write_access() is not False
        ):
            return None
        minimum, maximum = self._locked_ai_reserve_bounds()
        return (minimum, maximum) if minimum <= maximum else None

    def ai_reserve_schedule_locked(self) -> bool:
        """Keep the reserve interlock when either source reports a lock."""
        state = self.battery_state
        if self._reserve_profile_rbd_locked:
            return True
        client = self.coordinator.client
        settings = getattr(client, "battery_settings_reserve_context", {})
        control = settings.get("rbdControl")
        settings_locked = isinstance(control, dict) and control.get("locked") is True
        if (
            settings_locked
            and (
                self._configured_profile_key(settings.get("profile"))
                == "ai_optimisation"
            )
            and min(
                client.battery_settings_reserve_field_mono.get("profile", -math.inf),
                client.battery_settings_reserve_field_mono.get("rbdControl", -math.inf),
            )
            >= self._reserve_profile_configured_read_mono
        ):
            return True
        return state._battery_profile == "ai_optimisation" and (
            settings_locked
            or getattr(state._battery_rbd_control, "locked", None) is True
        )

    def _reserve_settings_context_matches(self) -> bool:
        last_write = self.battery_state._battery_settings_last_write_mono
        if (
            last_write is not None
            and last_write != self._last_reserve_write_mono
            and last_write > self._reserve_settings_read_mono
        ):
            return False
        client = self.coordinator.client
        if not client.battery_settings_reserve_context_is_usable:
            return False
        settings = client.battery_settings_reserve_context
        if "rbdControl" in settings:
            control = settings["rbdControl"]
            if not isinstance(control, dict) or control.get("locked") is not True:
                return False
        if (
            "systemTask" in settings
            and settings["systemTask"] is not False
            and client.battery_settings_reserve_field_mono["systemTask"]
            >= self._reserve_system_task_read_mono
        ):
            return False
        current_settings_scope_since = min(
            client.battery_settings_reserve_context_read_mono,
            self._reserve_profile_configured_read_mono,
        )
        if (
            "profile" in settings
            and client.battery_settings_reserve_field_mono["profile"]
            >= current_settings_scope_since
            and self._configured_profile_key(settings["profile"]) != "ai_optimisation"
        ):
            return False
        if (
            "operationModeSubType" in settings
            and client.battery_settings_reserve_field_mono["operationModeSubType"]
            >= current_settings_scope_since
        ):
            subtype = self._reserve_observed_subtype(settings["operationModeSubType"])
            if subtype is None or subtype != self._reserve_profile_subtype:
                return False
        settings_visibility_since = (
            current_settings_scope_since
            if client.battery_settings_reserve_profile not in (None, "ai_optimisation")
            else -math.inf
        )
        return self._locked_ai_reserve_allowed_in_region(
            settings, settings_visibility_since
        )

    def _locked_ai_reserve_allowed_in_region(
        self, settings: Mapping[str, object], settings_visibility_since: float
    ) -> bool:
        if (
            self.battery_state._battery_is_emea is not True
            and self._reserve_site_is_emea is not True
        ):
            return True
        client = self.coordinator.client
        visibility: dict[str, tuple[float, bool | None]] = {
            "cfgControl.show": (-math.inf, None),
            "rbdControl.show": (-math.inf, None),
        }
        visibility.update(self._reserve_site_control_visibility)
        for field in visibility.keys() & settings.keys():
            started = client.battery_settings_reserve_field_mono[field]
            if started >= max(settings_visibility_since, visibility[field][0]):
                visibility[field] = (started, cast(bool | None, settings[field]))
        if not self._reserve_controls_visible(visibility):
            return False
        # Profile can add a current restriction to Site and Settings evidence.
        for field, observed in self._reserve_profile_control_visibility.items():
            if observed[0] >= visibility[field][0]:
                visibility[field] = observed
        return self._reserve_controls_visible(visibility)

    @staticmethod
    def _reserve_controls_visible(
        visibility: Mapping[str, tuple[float, bool | None]],
    ) -> bool:
        cfg_show = visibility["cfgControl.show"][1]
        return cfg_show is not False and (
            cfg_show is True or visibility["rbdControl.show"][1] is not False
        )

    def _validate_ai_reserve_payload(
        self,
        payload: Mapping[str, object],
        *,
        started_locked: bool,
        expected_subtype: str | None,
    ) -> None:
        if not started_locked and not self.ai_reserve_schedule_locked():
            return
        coord = self.coordinator
        reserve = payload.get("batteryBackupPercentage")
        bounds = self.locked_ai_reserve_edit_range()
        if not (
            started_locked
            and bounds is not None
            and coord.battery_reserve_editable
            and coord.battery_write_access_confirmed
            and self._locked_ai_reserve_write_access() is True
            and self._reserve_profile_subtype == expected_subtype
            and payload.keys() == {"batteryBackupPercentage"}
            and type(reserve) is int
            and bounds[0] <= reserve <= bounds[1]
        ):
            self._raise_validation(
                "battery_reserve_unavailable",
                message="Battery reserve is unavailable.",
            )

    def _locked_ai_reserve_bounds(self) -> tuple[int, int]:
        minimum, maximum = self._locked_ai_reserve_settings_bounds()
        profile_min, profile_max = self._reserve_profile_bounds
        if profile_min is not None:
            minimum = max(minimum, profile_min)
        if profile_max is not None:
            maximum = min(maximum, profile_max)
        return minimum, maximum

    def _locked_ai_reserve_settings_bounds(self) -> tuple[int, int]:
        client = self.coordinator.client
        settings = client.battery_settings_site_reserve_bounds.copy()
        if client.battery_settings_reserve_profile == "ai_optimisation":
            context = client.battery_settings_reserve_context
            read_times = client.battery_settings_reserve_field_mono
            for field in (
                "batteryBackupPercentageMin",
                "batteryBackupPercentageMax",
                "veryLowSocMin",
            ):
                if field in context and read_times[field] >= read_times.get(
                    f"site:{field}", -math.inf
                ):
                    settings[field] = context[field]
        # The client orders Settings observations from polling and EV preference
        # readback together, including updates to bounds for the same profile.
        return _SettingsReserveLimits(
            minimum=self._reserve_readback_bound(
                settings.get("batteryBackupPercentageMin"), None
            ),
            maximum=self._reserve_readback_bound(
                settings.get("batteryBackupPercentageMax"), None
            ),
            soc_floor=self._reserve_readback_bound(settings.get("veryLowSocMin"), None),
        ).bounds()

    def _locked_ai_reserve_write_access(self) -> bool | None:
        coord = self.coordinator
        settings_roles = coord.client.battery_settings_role_evidence
        all_denied = True
        for field, current in (
            ("isOwner", coord.battery_user_is_owner),
            ("isInstaller", coord.battery_user_is_installer),
        ):
            observed = settings_roles.get(field)
            if observed is not None and observed[0] >= self._battery_role_read_mono.get(
                field, -math.inf
            ):
                current = observed[1]
            if current is True:
                return True
            all_denied &= current is False
        return False if all_denied else None

    def normalize_battery_reserve_for_profile(
        self, profile: str, reserve: int, *, for_reserve_edit: bool = False
    ) -> int:
        if profile == "backup_only":
            return 100
        if (
            for_reserve_edit
            and self.battery_state._battery_profile == "ai_optimisation"
            and self.ai_reserve_schedule_locked()
        ):
            # The protected write validates the original request against current
            # Profile and Settings limits immediately before dispatch.
            return int(reserve)
        min_reserve = self.battery_reserve_min_bound()
        max_reserve = self.battery_reserve_max_bound()
        bounded = max(min_reserve, min(max_reserve, int(reserve)))
        return bounded

    def battery_min_soc_floor(self) -> int:
        value = self._coerce_optional_int(
            getattr(self.battery_state, "_battery_very_low_soc_min", None)
        )
        if value is None:
            return BATTERY_MIN_SOC_FALLBACK
        return max(0, min(100, int(value)))

    def battery_reserve_min_bound(self) -> int:
        value = self._coerce_optional_int(
            getattr(self.battery_state, "_battery_backup_percentage_min", None)
        )
        if value is None:
            return self.battery_min_soc_floor()
        return max(0, min(100, int(value)))

    def battery_reserve_max_bound(self) -> int:
        value = self._coerce_optional_int(
            getattr(self.battery_state, "_battery_backup_percentage_max", None)
        )
        if value is None:
            return 100
        return max(0, min(100, int(value)))

    def _parse_battery_control_capability(
        self,
        raw_control: object,
        *,
        fallback: BatteryControlCapability | None = None,
    ) -> BatteryControlCapability | None:
        if not isinstance(raw_control, dict):
            return None

        def _field(raw_key: str, field_name: str) -> bool | None:
            if raw_key in raw_control:
                return self._coerce_optional_bool(raw_control.get(raw_key))
            if fallback is None:
                return None
            fallback_value = getattr(fallback, field_name)
            return fallback_value if isinstance(fallback_value, bool) else None

        return BatteryControlCapability(
            show=_field("show", "show"),
            enabled=_field("enabled", "enabled"),
            locked=_field("locked", "locked"),
            show_day_schedule=_field("showDaySchedule", "show_day_schedule"),
            schedule_supported=_field("scheduleSupported", "schedule_supported"),
            force_schedule_supported=_field(
                "forceScheduleSupported", "force_schedule_supported"
            ),
            force_schedule_opted=_field("forceScheduleOpted", "force_schedule_opted"),
        )

    def _apply_battery_control_state(
        self,
        attr_name: str,
        raw_control: object,
        *,
        preserve_missing: bool = False,
    ) -> BatteryControlCapability | None:
        state = self.battery_state
        previous = getattr(state, attr_name, None)
        fallback = (
            previous
            if preserve_missing and isinstance(previous, BatteryControlCapability)
            else None
        )
        control = self._parse_battery_control_capability(
            raw_control,
            fallback=fallback,
        )
        setattr(state, attr_name, control)
        if attr_name == "_battery_cfg_control":
            if control is None:
                state._battery_cfg_control_show = None
                state._battery_cfg_control_enabled = None
                state._battery_cfg_control_schedule_supported = None
                state._battery_cfg_control_force_schedule_supported = None
            else:
                state._battery_cfg_control_show = control.show
                state._battery_cfg_control_enabled = control.enabled
                state._battery_cfg_control_schedule_supported = (
                    control.schedule_supported
                )
                state._battery_cfg_control_force_schedule_supported = (
                    control.force_schedule_supported
                )
        return control

    def _apply_battery_capability_blocks(
        self,
        data: dict[str, object],
        *,
        clear_missing_controls: bool = False,
        settings_read_started: float | None = None,
        profile_read_started: float | None = None,
        apply_system_task: bool = True,
    ) -> None:
        state = self.battery_state
        for schedule_type in ("dtg", "rbd"):
            raw_control = data.get(f"{schedule_type}Control")
            if isinstance(raw_control, dict):
                start = self._normalize_minutes_of_day(raw_control.get("startTime"))
                end = self._normalize_minutes_of_day(raw_control.get("endTime"))
                setattr(
                    state,
                    self._battery_schedule_control_start_attr(schedule_type),
                    start,
                )
                setattr(
                    state,
                    self._battery_schedule_control_end_attr(schedule_type),
                    end,
                )
            elif clear_missing_controls:
                setattr(
                    state,
                    self._battery_schedule_control_start_attr(schedule_type),
                    None,
                )
                setattr(
                    state,
                    self._battery_schedule_control_end_attr(schedule_type),
                    None,
                )
        if "dtgControl" in data or clear_missing_controls:
            self._apply_battery_control_state(
                "_battery_dtg_control", data.get("dtgControl")
            )
        if "cfgControl" in data or clear_missing_controls:
            self._apply_battery_control_state(
                "_battery_cfg_control", data.get("cfgControl")
            )
        if "rbdControl" in data or clear_missing_controls:
            self._apply_battery_control_state(
                "_battery_rbd_control",
                self._rbd_control_for_battery_read(data, settings_read_started),
            )
        if "powerMatchControl" in data or clear_missing_controls:
            self._apply_battery_control_state(
                "_battery_power_match_control",
                data.get("powerMatchControl"),
                preserve_missing=not clear_missing_controls,
            )
        task_read_started = (
            profile_read_started
            if profile_read_started is not None
            else settings_read_started
        )
        task_read_is_current = (
            task_read_started is None
            or task_read_started >= self._reserve_system_task_read_mono
        )
        if apply_system_task and "systemTask" in data and task_read_started is not None:
            self._observe_reserve_system_task(data["systemTask"], task_read_started)
        if (
            apply_system_task
            and "systemTask" in data
            and (task_read_is_current or not self.ai_reserve_schedule_locked())
            and (
                settings_read_started is None
                or settings_read_started
                >= max(self._repair_profile_started, self._settings_system_task_started)
            )
        ):
            system_task = self._coerce_optional_bool(data.get("systemTask"))
            state._battery_system_task = system_task
            if settings_read_started is not None:
                self._settings_system_task_started = settings_read_started
                self._settings_system_task = system_task

    def _observe_reserve_system_task(self, value: object, started: float) -> None:
        if started >= self._reserve_system_task_read_mono:
            self._reserve_system_task_read_mono = started
            self._reserve_system_task = value if isinstance(value, bool) else None

    def _rbd_control_for_battery_read(
        self, data: Mapping[str, object], started: float | None
    ) -> object:
        raw_control = data.get("rbdControl")
        if started is None or self._reserve_profile_lock is not True:
            return raw_control
        client = self.coordinator.client
        settings_control = client.battery_settings_reserve_context.get("rbdControl")
        if (
            isinstance(settings_control, dict)
            and settings_control.get("locked") is True
            and client.battery_settings_reserve_field_mono["rbdControl"] >= started
        ):
            # A newer direct Settings GET can finish before this periodic read.
            control = raw_control if isinstance(raw_control, dict) else {}
            return {**control, "locked": True}
        return raw_control

    def _apply_battery_user_details(
        self, user_details: object, *, read_started: float | None
    ) -> None:
        if not isinstance(user_details, dict):
            return
        started = time.monotonic() if read_started is None else read_started
        for key, attr in (
            ("isOwner", "_battery_user_is_owner"),
            ("isInstaller", "_battery_user_is_installer"),
        ):
            value = self._coerce_optional_bool(user_details.get(key))
            if value is not None and started >= self._battery_role_read_mono.get(
                key, -math.inf
            ):
                self._battery_role_read_mono[key] = started
                setattr(self.battery_state, attr, value)

    def _apply_battery_permission_payload(
        self,
        payload: object,
        *,
        settings_read_started: float | None = None,
        from_site_settings: bool = False,
    ) -> None:
        data = self.battery_settings_data(payload)
        if data is None:
            if from_site_settings:
                self.battery_state._battery_reserve_explicitly_exposed = False
            return
        if from_site_settings:
            self.ev_preferences.observe_site_capabilities(data)
        self._apply_battery_capability_blocks(
            data, settings_read_started=settings_read_started
        )
        if from_site_settings:
            state = self.battery_state
            self._note_reserve_site_region(data, settings_read_started)
            if isinstance(
                admits_reserve := data.get("showBatteryBackupPercentage"), bool
            ):
                self._apply_battery_reserve_capability(
                    admits_reserve, read_started=settings_read_started
                )
            else:
                state._battery_reserve_explicitly_exposed = False
            if (
                has_encharge := self._coerce_optional_bool(data.get("hasEncharge"))
            ) is not None:
                state._battery_has_encharge = has_encharge
            if (is_emea := self._coerce_optional_bool(data.get("isEmea"))) is not None:
                state._battery_is_emea = is_emea
        self._apply_battery_user_details(
            data.get("userDetails"), read_started=settings_read_started
        )

    def _apply_battery_reserve_capability(
        self, value: object, *, read_started: float | None
    ) -> None:
        state = self.battery_state
        state._battery_show_battery_backup_percentage = self._coerce_optional_bool(
            value
        )
        state._battery_reserve_explicitly_exposed = value is True
        self._reserve_capability_read_mono = (
            time.monotonic() if read_started is None else read_started
        )

    def _note_reserve_site_region(
        self, data: Mapping[str, object], read_started: float | None
    ) -> None:
        region = self._coerce_optional_bool(data.get("isEmea"))
        if region is not None:
            self._reserve_site_is_emea = region
        started = time.monotonic() if read_started is None else read_started
        for key, show in extract_battery_control_visibility(data).items():
            self._reserve_site_control_visibility[key] = (started, show)

    def _accept_battery_site_settings_read(self, sequence: int) -> bool:
        """Apply site capability and role evidence in request order."""
        if sequence < self._latest_site_settings_read:
            return False
        self._latest_site_settings_read = sequence
        return True

    def _assert_battery_system_not_busy(
        self,
        unavailable_message: str = "Battery updates are unavailable.",
        *,
        unavailable_key: str = "battery_updates_unavailable",
    ) -> None:
        if (
            self.coordinator.battery_settings_read_failed
            or self.coordinator.battery_system_task is True
        ):
            self._raise_validation(
                unavailable_key,
                message=unavailable_message,
            )

    def _assert_battery_profile_feature_writable(
        self,
        unavailable_message: str,
        *,
        unavailable_key: str = "battery_profile_unavailable",
    ) -> None:
        coord = self.coordinator
        self._assert_battery_system_not_busy(
            unavailable_message,
            unavailable_key=unavailable_key,
        )
        owner = coord.battery_user_is_owner
        installer = coord.battery_user_is_installer
        if owner is False and installer is False:
            self._raise_validation(
                "battery_profile_update_not_permitted",
                message="Battery profile updates are not permitted for this account.",
            )

    def _assert_battery_settings_feature_writable(
        self,
        unavailable_message: str,
        *,
        unavailable_key: str = "battery_settings_unavailable",
    ) -> None:
        coord = self.coordinator
        self._assert_battery_system_not_busy(
            unavailable_message,
            unavailable_key=unavailable_key,
        )
        owner = coord.battery_user_is_owner
        installer = coord.battery_user_is_installer
        if owner is False and installer is False:
            self._raise_validation(
                "battery_settings_update_not_permitted",
                message="Battery settings updates are not permitted for this account.",
            )

    def assert_battery_profile_write_allowed(self) -> None:
        coord = self.coordinator
        state = self.battery_state
        lock = getattr(state, "_battery_profile_write_lock", None)
        if lock is not None and lock.locked():
            self._raise_validation(
                "battery_profile_update_in_progress",
                message="Another battery profile update is already in progress.",
            )
        owner = coord.battery_user_is_owner
        installer = coord.battery_user_is_installer
        if owner is False and installer is False:
            self._raise_validation(
                "battery_profile_update_not_permitted",
                message="Battery profile updates are not permitted for this account.",
            )
        self._assert_battery_system_not_busy(
            "Battery profile updates are unavailable.",
            unavailable_key="battery_profile_updates_unavailable",
        )

        now = time.monotonic()
        last = getattr(state, "_battery_profile_last_write_mono", None)
        if (
            last is not None
            and now >= last
            and (now - last) < BATTERY_PROFILE_WRITE_DEBOUNCE_S
        ):
            self._raise_validation(
                "battery_profile_update_debounced",
                message=(
                    "Battery profile update requested too quickly. Please wait and "
                    "try again."
                ),
            )

    async def async_ensure_battery_write_access_confirmed(
        self,
        *,
        denied_message: str = "Battery updates are not permitted for this account.",
        denied_key: str = "battery_updates_not_permitted",
    ) -> None:
        coord = self.coordinator
        state = self.battery_state
        if coord.battery_write_access_confirmed:
            return
        owner = coord.battery_user_is_owner
        installer = coord.battery_user_is_installer
        if owner is False and installer is False:
            self._raise_validation(denied_key, message=denied_message)
        fetcher = getattr(coord.client, "battery_site_settings", None)
        if callable(fetcher):
            started = time.monotonic()
            sequence = next(self._site_settings_read_sequence)
            try:
                payload = await fetcher()
            except EnlightenReadSuperseded:
                raise
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug(
                    "Battery write-access refresh failed: %s",
                    redact_text(err, site_ids=(coord.site_id,)),
                )
            else:
                if self._accept_battery_site_settings_read(sequence):
                    # The raw permission payload can contain site identifiers.
                    redacted_payload = coord.redact_battery_payload(payload)
                    if isinstance(redacted_payload, dict):
                        state._battery_site_settings_payload = redacted_payload
                    else:
                        state._battery_site_settings_payload = {
                            "value": redacted_payload
                        }
                    self._apply_battery_permission_payload(
                        payload, settings_read_started=started, from_site_settings=True
                    )
        if coord.battery_write_access_confirmed:
            return
        owner = coord.battery_user_is_owner
        installer = coord.battery_user_is_installer
        if owner is False and installer is False:
            self._raise_validation(denied_key, message=denied_message)
        self._raise_validation(
            "battery_write_access_unconfirmed",
            message="Battery write access could not be confirmed. Refresh and try again.",
        )

    async def async_assert_battery_profile_write_allowed(self) -> None:
        self.assert_battery_profile_write_allowed()
        await self.async_ensure_battery_write_access_confirmed()
        self.assert_battery_profile_write_allowed()

    def assert_battery_settings_write_allowed(self) -> None:
        coord = self.coordinator
        state = self.battery_state
        lock = getattr(state, "_battery_settings_write_lock", None)
        if lock is not None and lock.locked():
            self._raise_validation(
                "battery_settings_update_in_progress",
                message="Another battery settings update is already in progress.",
            )
        owner = coord.battery_user_is_owner
        installer = coord.battery_user_is_installer
        if owner is False and installer is False:
            self._raise_validation(
                "battery_settings_update_not_permitted",
                message="Battery settings updates are not permitted for this account.",
            )
        self._assert_battery_system_not_busy(
            "Battery settings updates are unavailable.",
            unavailable_key="battery_settings_updates_unavailable",
        )
        now = time.monotonic()
        last = getattr(state, "_battery_settings_last_write_mono", None)
        if (
            last is not None
            and now >= last
            and (now - last) < BATTERY_SETTINGS_WRITE_DEBOUNCE_S
        ):
            self._raise_validation(
                "battery_settings_update_debounced",
                message=(
                    "Battery settings update requested too quickly. Please wait and "
                    "try again."
                ),
            )

    async def async_assert_battery_settings_write_allowed(self) -> None:
        self.assert_battery_settings_write_allowed()
        await self.async_ensure_battery_write_access_confirmed()
        self.assert_battery_settings_write_allowed()

    def current_charge_from_grid_schedule_window(self) -> tuple[int, int]:
        state = self.battery_state
        normalize = getattr(self.coordinator, "normalize_minutes_of_day", None)
        if not callable(normalize):
            normalize = getattr(self.coordinator, "_normalize_minutes_of_day", None)
        if not callable(normalize):

            def normalize(value: object) -> int | None:
                if value is None:
                    return None
                try:
                    minutes = int(str(value).strip())
                except Exception:
                    return None
                if minutes < 0 or minutes >= 24 * 60:
                    return None
                return minutes

        begin = normalize(getattr(state, "_battery_charge_begin_time", None))
        end = normalize(getattr(state, "_battery_charge_end_time", None))
        # Settings may omit hours that are present in the schedule inventory.
        schedule_id = getattr(state, "_battery_cfg_schedule_id", None)
        if (begin is None or end is None) and schedule_id:
            family = (state._battery_schedules_payload or {}).get("cfg")
            if isinstance(family, dict):
                for row in schedule_details(family) or []:
                    if str(row["scheduleId"]) != str(schedule_id):
                        continue
                    if begin is None:
                        begin = self._normalize_schedule_minutes(row.get("startTime"))
                    if end is None:
                        end = self._normalize_schedule_minutes(row.get("endTime"))
                    break
        if begin is None:
            begin = 120
        if end is None:
            end = 300
        return begin, end

    def clear_cfg_settings_pending(self) -> None:
        state = self.battery_state
        state._battery_cfg_pending_charge_from_grid = None
        state._battery_cfg_pending_schedule_enabled = None
        state._battery_cfg_pending_begin_time = None
        state._battery_cfg_pending_end_time = None
        state._battery_cfg_pending_expires_mono = None

    def set_cfg_settings_pending_from_payload(self, payload: dict[str, object]) -> None:
        if not isinstance(payload, dict):
            return
        state = self.battery_state
        pending = False
        if "chargeFromGrid" in payload:
            state._battery_cfg_pending_charge_from_grid = self._coerce_optional_bool(
                payload.get("chargeFromGrid")
            )
            pending = True
        if "chargeFromGridScheduleEnabled" in payload:
            state._battery_cfg_pending_schedule_enabled = self._coerce_optional_bool(
                payload.get("chargeFromGridScheduleEnabled")
            )
            pending = True
        if "chargeBeginTime" in payload:
            state._battery_cfg_pending_begin_time = self._normalize_minutes_of_day(
                payload.get("chargeBeginTime")
            )
            pending = True
        if "chargeEndTime" in payload:
            state._battery_cfg_pending_end_time = self._normalize_minutes_of_day(
                payload.get("chargeEndTime")
            )
            pending = True
        if pending:
            state._battery_cfg_pending_expires_mono = (
                time.monotonic() + FAST_TOGGLE_POLL_HOLD_S
            )
        else:
            self.clear_cfg_settings_pending()

    def sync_cfg_settings_pending(self) -> None:
        state = self.battery_state
        expires_at = getattr(state, "_battery_cfg_pending_expires_mono", None)
        if expires_at is None:
            return
        if time.monotonic() >= float(expires_at):
            self.clear_cfg_settings_pending()
            return

        pending_pairs = (
            ("_battery_cfg_pending_charge_from_grid", "_battery_charge_from_grid"),
            (
                "_battery_cfg_pending_schedule_enabled",
                "_battery_charge_from_grid_schedule_enabled",
            ),
            ("_battery_cfg_pending_begin_time", "_battery_charge_begin_time"),
            ("_battery_cfg_pending_end_time", "_battery_charge_end_time"),
        )
        all_match = True
        for pending_attr, state_attr in pending_pairs:
            pending_value = getattr(state, pending_attr, None)
            if pending_value is None:
                continue
            if getattr(state, state_attr, None) != pending_value:
                setattr(state, state_attr, pending_value)
                all_match = False
        if all_match:
            self.clear_cfg_settings_pending()

    @staticmethod
    def _battery_schedule_label(schedule_type: str) -> str:
        labels = {
            "cfg": "Charge from grid",
            "dtg": "Discharge to grid",
            "rbd": "Restrict battery discharge",
        }
        return labels.get(str(schedule_type).lower(), "Battery schedule")

    @staticmethod
    def _battery_schedule_start_attr(schedule_type: str) -> str:
        if str(schedule_type).lower() == "cfg":
            return "_battery_charge_begin_time"
        return f"_battery_{str(schedule_type).lower()}_begin_time"

    @staticmethod
    def _battery_schedule_end_attr(schedule_type: str) -> str:
        if str(schedule_type).lower() == "cfg":
            return "_battery_charge_end_time"
        return f"_battery_{str(schedule_type).lower()}_end_time"

    @staticmethod
    def _battery_schedule_control_start_attr(schedule_type: str) -> str:
        return f"_battery_{str(schedule_type).lower()}_control_begin_time"

    @staticmethod
    def _battery_schedule_control_end_attr(schedule_type: str) -> str:
        return f"_battery_{str(schedule_type).lower()}_control_end_time"

    @staticmethod
    def _battery_schedule_id_attr(schedule_type: str) -> str:
        return f"_battery_{str(schedule_type).lower()}_schedule_id"

    @staticmethod
    def _battery_schedule_days_attr(schedule_type: str) -> str:
        return f"_battery_{str(schedule_type).lower()}_schedule_days"

    @staticmethod
    def _battery_schedule_timezone_attr(schedule_type: str) -> str:
        return f"_battery_{str(schedule_type).lower()}_schedule_timezone"

    @staticmethod
    def _battery_schedule_limit_attr(schedule_type: str) -> str:
        return f"_battery_{str(schedule_type).lower()}_schedule_limit"

    @staticmethod
    def _battery_schedule_status_attr(schedule_type: str) -> str:
        return f"_battery_{str(schedule_type).lower()}_schedule_status"

    @staticmethod
    def _battery_schedule_enabled_attr(schedule_type: str) -> str:
        return f"_battery_{str(schedule_type).lower()}_schedule_enabled"

    def _normalize_schedule_minutes(self, value: object) -> int | None:
        normalize = getattr(self.coordinator, "normalize_minutes_of_day", None)
        if not callable(normalize):
            normalize = getattr(self.coordinator, "_normalize_minutes_of_day", None)
        if callable(normalize):
            normalized = normalize(value)
            if normalized is not None:
                return cast(int, normalized)
        if isinstance(value, str):
            text = value.strip()
            if ":" in text:
                hour_text, minute_text, *_rest = text.split(":")
                try:
                    hours = int(hour_text)
                    minutes = int(minute_text)
                except ValueError:
                    return None
                if 0 <= hours < 24 and 0 <= minutes < 60:
                    return hours * 60 + minutes
                return None
        if value is None:
            return None
        try:
            minutes = int(str(value).strip())
        except Exception:
            return None
        if minutes < 0 or minutes >= 24 * 60:
            return None
        return minutes

    def current_battery_schedule_window(
        self, schedule_type: str
    ) -> tuple[int | None, int | None]:
        state = self.battery_state
        begin = self._normalize_schedule_minutes(
            getattr(state, self._battery_schedule_start_attr(schedule_type), None)
        )
        end = self._normalize_schedule_minutes(
            getattr(state, self._battery_schedule_end_attr(schedule_type), None)
        )
        return begin, end

    def current_battery_schedule_or_control_window(
        self, schedule_type: str
    ) -> tuple[int | None, int | None]:
        begin, end = self.current_battery_schedule_window(schedule_type)
        if begin is not None and end is not None:
            return begin, end
        state = self.battery_state
        control_begin = self._normalize_schedule_minutes(
            getattr(
                state, self._battery_schedule_control_start_attr(schedule_type), None
            )
        )
        control_end = self._normalize_schedule_minutes(
            getattr(state, self._battery_schedule_control_end_attr(schedule_type), None)
        )
        return (
            begin if begin is not None else control_begin,
            end if end is not None else control_end,
        )

    def battery_itc_disclaimer_value(self) -> str:
        current = getattr(self.battery_state, "_battery_accepted_itc_disclaimer", None)
        if current:
            return cast(str, current)
        return cast(str, dt_util.utcnow().isoformat())

    async def _async_validate_cfg_schedule_commit(self) -> None:
        """Best-effort mirror of the current CFG validation step."""

        validator = getattr(self.coordinator.client, "validate_battery_schedule", None)
        if not callable(validator):
            return
        try:
            result = await validator("cfg")
        except aiohttp.ClientResponseError as err:
            if err.status not in {
                HTTPStatus.NOT_FOUND,
                HTTPStatus.METHOD_NOT_ALLOWED,
            }:
                _LOGGER.debug(
                    "Ignoring CFG schedule validation failure on site %s: %s",
                    redact_site_id(self.coordinator.site_id),
                    redact_text(err, site_ids=(self.coordinator.site_id,)),
                )
            return
        except Exception as err:  # noqa: BLE001 - validation preflight is optional
            _LOGGER.debug(
                "Ignoring CFG schedule validation exception on site %s: %s",
                redact_site_id(self.coordinator.site_id),
                redact_text(err, site_ids=(self.coordinator.site_id,)),
            )
            return
        if not isinstance(result, dict):
            return
        valid = self._coerce_optional_bool(result.get("valid"))
        if valid is None and "isValid" in result:
            valid = self._coerce_optional_bool(result.get("isValid"))
        if valid is not False:
            return
        message = self._coerce_optional_text(result.get("message"))
        if message:
            self._raise_validation(
                "battery_schedule_validation_rejected_detail",
                placeholders={"message": message},
                message=message,
            )
        self._raise_validation(
            "battery_schedule_validation_rejected",
            message="Battery schedule validation was rejected by Enphase.",
        )

    async def _async_accept_charge_from_grid_disclaimer(self) -> None:
        """Acknowledge the ITC disclaimer before enabling charge from grid."""

        accepter = getattr(
            self.coordinator.client, "accept_battery_settings_disclaimer", None
        )
        if not callable(accepter):
            return
        try:
            await accepter("itc")
        except aiohttp.ClientResponseError as err:
            if err.status in {
                HTTPStatus.NOT_FOUND,
                HTTPStatus.METHOD_NOT_ALLOWED,
            }:
                _LOGGER.debug(
                    "Ignoring missing battery disclaimer endpoint on site %s",
                    redact_site_id(self.coordinator.site_id),
                )
                return
            raise

    def _cfg_schedule_commit_payload(
        self,
        *,
        charge_from_grid_enabled: bool | None = None,
        schedule_enabled: bool | None = None,
    ) -> dict[str, object]:
        """Return the lean CFG commit payload used for schedule commits."""

        coord = self.coordinator
        if schedule_enabled is True:
            charge_from_grid_enabled = True
        if charge_from_grid_enabled is None:
            charge_from_grid_enabled = getattr(
                coord, "battery_charge_from_grid_enabled", None
            )
        if charge_from_grid_enabled is None:
            charge_from_grid_enabled = getattr(
                self.battery_state, "_battery_charge_from_grid", None
            )
        enabled = bool(charge_from_grid_enabled)
        payload: dict[str, object] = {"chargeFromGrid": enabled}
        if enabled:
            payload["acceptedItcDisclaimer"] = self.battery_itc_disclaimer_value()
        return payload

    async def _async_commit_cfg_schedule_write(
        self,
        *,
        charge_from_grid_enabled: bool | None = None,
        schedule_enabled: bool | None = None,
    ) -> None:
        """Commit a pending CFG schedule change after validation."""

        coord = self.coordinator
        payload = self._cfg_schedule_commit_payload(
            charge_from_grid_enabled=charge_from_grid_enabled,
            schedule_enabled=schedule_enabled,
        )
        await self._async_validate_cfg_schedule_commit()
        self._assert_schedule_writable_for_profile("cfg")
        try:
            await coord.client.set_battery_settings(payload, schedule_type="cfg")
        except aiohttp.ClientResponseError as err:
            if err.status != HTTPStatus.FORBIDDEN:
                self.raise_schedule_update_validation_error(err)
                raise
            self._assert_schedule_writable_for_profile("cfg")
            try:
                await coord.client.set_battery_settings_compat(
                    payload,
                    schedule_type="cfg",
                    include_source=False,
                    merged_payload=True,
                    strip_devices=True,
                )
            except aiohttp.ClientResponseError as compat_err:
                self.raise_schedule_update_validation_error(compat_err)
                raise
        self.invalidate_settings_control_observations()

    async def async_commit_cfg_schedule_write(
        self,
        *,
        charge_from_grid_enabled: bool | None = None,
        schedule_enabled: bool | None = None,
    ) -> None:
        """Commit a pending CFG schedule change after validation."""

        await self._async_commit_cfg_schedule_write(
            charge_from_grid_enabled=charge_from_grid_enabled,
            schedule_enabled=schedule_enabled,
        )

    def _schedule_overlap_record(
        self,
        *,
        start_time: object,
        end_time: object,
        days: list[int],
        exclude_schedule_id: str | None = None,
    ) -> BatteryScheduleRecord | None:
        return battery_schedule_overlap_record(
            self.coordinator,
            start_time=start_time,
            end_time=end_time,
            days=days,
            exclude_schedule_id=exclude_schedule_id,
        )

    def _raise_schedule_overlap_validation_error(
        self,
        *,
        start_time: object,
        end_time: object,
        days: list[int],
        exclude_schedule_id: str | None = None,
    ) -> None:
        overlapping = self._schedule_overlap_record(
            start_time=start_time,
            end_time=end_time,
            days=days,
            exclude_schedule_id=exclude_schedule_id,
        )
        if overlapping is not None:
            translation_placeholders = dict[str, object](
                battery_schedule_overlap_placeholders(
                    overlapping,
                    hass=getattr(self.coordinator, "hass", None),
                )
            )
            raise_translated_service_validation(
                translation_domain=DOMAIN,
                translation_key="battery_schedule_overlap",
                translation_placeholders=translation_placeholders,
                message=battery_schedule_overlap_message(
                    overlapping,
                    hass=getattr(self.coordinator, "hass", None),
                ),
            )

    def _raise_validation(
        self,
        key: str,
        *,
        placeholders: dict[str, object] | None = None,
        message: str | None = None,
    ) -> None:
        raise_translated_service_validation(
            translation_domain=DOMAIN,
            translation_key=key,
            translation_placeholders=placeholders,
            message=message,
        )

    def _schedule_label_placeholders(self, schedule_type: str) -> dict[str, object]:
        schedule_label = self._battery_schedule_label(schedule_type)
        return {
            "schedule_label": schedule_label,
            "schedule_label_lower": schedule_label.lower(),
        }

    @staticmethod
    def _is_already_processed_profile_cancel_error(
        err: aiohttp.ClientResponseError,
    ) -> bool:
        if err.status != HTTPStatus.CONFLICT:
            return False
        error_status = getattr(err, "enphase_error_status", None)
        if (
            isinstance(error_status, str)
            and error_status.strip().upper() == "ALREADY_PROCESSED"
        ):
            return True
        raw_message = getattr(err, "message", None)
        if not isinstance(raw_message, str) or not raw_message.strip():
            return False
        try:
            parsed = json.loads(raw_message)
        except ValueError:
            return "ALREADY_PROCESSED" in raw_message.upper()
        error_block = parsed.get("error")
        if not isinstance(error_block, dict):
            return False
        status_value = error_block.get("status")
        return (
            isinstance(status_value, str)
            and status_value.strip().upper() == "ALREADY_PROCESSED"
        )

    def raise_schedule_update_validation_error(
        self, err: aiohttp.ClientResponseError
    ) -> None:
        if err.status == HTTPStatus.FORBIDDEN:
            self._raise_validation(
                "schedule_update_forbidden",
                message="Schedule update was rejected by Enphase (HTTP 403 Forbidden).",
            )
        if err.status == HTTPStatus.UNAUTHORIZED:
            self._raise_validation(
                "schedule_update_unauthorized",
                message=(
                    "Schedule update could not be authenticated. Reauthenticate and "
                    "try again."
                ),
            )
        if err.status == HTTPStatus.CONFLICT:
            backend_status: str | None = None
            backend_message: str | None = None
            raw_message = getattr(err, "message", None)
            if isinstance(raw_message, str) and raw_message.strip():
                try:
                    parsed = json.loads(raw_message)
                except ValueError:
                    backend_message = raw_message.strip()
                else:
                    error_block = parsed.get("error")
                    if isinstance(error_block, dict):
                        status_value = error_block.get("status")
                        if isinstance(status_value, str) and status_value.strip():
                            backend_status = status_value.strip().upper()
                        message_value = error_block.get("message")
                        if isinstance(message_value, str) and message_value.strip():
                            backend_message = message_value.strip()

            if backend_status == "CONFLICTING_SCHEDULE_DTG":
                self._raise_validation(
                    "schedule_conflict_dtg",
                    message=(
                        "Schedule conflicts with the existing discharge-to-grid "
                        "schedule. Adjust or disable that schedule first."
                    ),
                )
            if backend_status == "CONFLICTING_SCHEDULE_RBD":
                self._raise_validation(
                    "schedule_conflict_rbd",
                    message=(
                        "Schedule conflicts with the existing "
                        "restrict-battery-discharge schedule. Adjust or disable that "
                        "schedule first."
                    ),
                )
            if backend_status == "CONFLICTING_SCHEDULE_CFG":
                self._raise_validation(
                    "schedule_conflict_cfg",
                    message=(
                        "Schedule conflicts with the existing charge-from-grid "
                        "schedule. Adjust or disable that schedule first."
                    ),
                )
            if backend_message:
                if not backend_message.endswith("."):
                    backend_message = f"{backend_message}."
                self._raise_validation(
                    "schedule_update_conflict_detail",
                    placeholders={"message": backend_message},
                    message=(
                        "Schedule update conflicts with an existing battery "
                        f"schedule: {backend_message}"
                    ),
                )
            self._raise_validation(
                "schedule_update_conflict",
                message="Schedule update conflicts with an existing battery schedule.",
            )

    @tracked_control(
        "battery_schedule_update",
        arguments=(
            "schedule_id",
            "schedule_type",
            "start_time",
            "end_time",
            "limit",
            "days",
            "timezone",
            "is_enabled",
            "is_deleted",
        ),
        group="battery_settings",
    )
    async def async_update_battery_schedule(
        self,
        schedule_id: str,
        *,
        schedule_type: str = "CFG",
        start_time: str,
        end_time: str,
        limit: int | None,
        days: list[int],
        timezone: str,
        is_enabled: bool | None = None,
        is_deleted: bool | None = None,
        apply_settings: bool = True,
        settings_override: tuple[str, str, bool | None] | None = None,
    ) -> None:
        normalized_schedule_type = str(schedule_type).lower()
        self._assert_schedule_writable_for_profile(normalized_schedule_type)
        self._raise_schedule_overlap_validation_error(
            start_time=start_time,
            end_time=end_time,
            days=days,
            exclude_schedule_id=str(schedule_id),
        )
        try:
            await self.coordinator.client.update_battery_schedule(
                schedule_id,
                schedule_type=schedule_type,
                start_time=start_time,
                end_time=end_time,
                limit=limit,
                days=days,
                timezone=timezone,
                is_enabled=is_enabled,
                is_deleted=is_deleted,
            )
        except aiohttp.ClientResponseError as err:
            self.raise_schedule_update_validation_error(err)
            raise
        if (
            apply_settings
            and normalized_schedule_type in {"cfg", "dtg", "rbd"}
            and not is_deleted
        ):
            # Service edits may target an inactive entry. Preserve the selected
            # family's window while keeping its settings commit in this command.
            settings_start, settings_end, settings_enabled = settings_override or (
                start_time,
                end_time,
                is_enabled,
            )
            if normalized_schedule_type == "cfg":
                await self.async_commit_cfg_schedule_write(
                    schedule_enabled=settings_enabled
                )
            else:
                await self.async_apply_schedule_family_settings(
                    normalized_schedule_type,
                    start_time=settings_start,
                    end_time=settings_end,
                    enabled=settings_enabled,
                )

    @tracked_control(
        "battery_schedule_create",
        arguments=(
            "schedule_type",
            "start_time",
            "end_time",
            "limit",
            "days",
            "timezone",
            "is_enabled",
        ),
        group="battery_settings",
    )
    async def async_create_battery_schedule(
        self,
        *,
        schedule_type: str,
        start_time: str,
        end_time: str,
        limit: int | None,
        days: list[int],
        timezone: str,
        is_enabled: bool | None = None,
    ) -> None:
        normalized_schedule_type = str(schedule_type).lower()
        self._assert_schedule_writable_for_profile(normalized_schedule_type)
        self._raise_schedule_overlap_validation_error(
            start_time=start_time,
            end_time=end_time,
            days=days,
        )
        try:
            await self.coordinator.client.create_battery_schedule(
                schedule_type=schedule_type,
                start_time=start_time,
                end_time=end_time,
                limit=limit,
                days=days,
                timezone=timezone,
                is_enabled=is_enabled,
            )
        except aiohttp.ClientResponseError as err:
            self.raise_schedule_update_validation_error(err)
            raise
        if normalized_schedule_type in {"cfg", "dtg", "rbd"}:
            if normalized_schedule_type == "cfg":
                await self.async_commit_cfg_schedule_write(schedule_enabled=is_enabled)
            else:
                await self.async_apply_schedule_family_settings(
                    normalized_schedule_type,
                    start_time=start_time,
                    end_time=end_time,
                    enabled=is_enabled,
                )

    @tracked_control(
        "battery_schedule_delete",
        arguments=("schedule_id", "schedule_type"),
        group="battery_settings",
    )
    async def async_delete_battery_schedule(
        self,
        schedule_id: str,
        *,
        schedule_type: str = "cfg",
        start_time: object | None = None,
        end_time: object | None = None,
        enabled: bool | None = None,
    ) -> None:
        normalized_schedule_type = str(schedule_type).lower()
        self._assert_schedule_writable_for_profile(normalized_schedule_type)
        try:
            await self.coordinator.client.delete_battery_schedule(
                schedule_id,
                schedule_type=normalized_schedule_type,
            )
        except aiohttp.ClientResponseError as err:
            self.raise_schedule_update_validation_error(err)
            raise
        if normalized_schedule_type in {"cfg", "dtg", "rbd"}:
            await self.async_apply_schedule_family_settings(
                normalized_schedule_type,
                start_time=start_time,
                end_time=end_time,
                enabled=enabled,
            )

    @tracked_control(
        "battery_schedule_delete", arguments=("schedules",), group="battery_settings"
    )
    async def async_delete_battery_schedule_batch(
        self,
        schedules: list[tuple[str, str]],
        remaining_schedules: dict[str, BatteryScheduleRecord | None],
    ) -> None:
        """Delete and commit all selected schedules as one guarded command."""
        for schedule_id, schedule_type in schedules:
            self._assert_schedule_writable_for_profile(schedule_type.lower())
            try:
                await self.coordinator.client.delete_battery_schedule(
                    schedule_id, schedule_type=schedule_type
                )
            except aiohttp.ClientResponseError as err:
                self.raise_schedule_update_validation_error(err)
                raise
        for schedule_type, remaining in remaining_schedules.items():
            await self.async_apply_schedule_family_settings(
                schedule_type,
                start_time=remaining.start_time if remaining is not None else None,
                end_time=remaining.end_time if remaining is not None else None,
                enabled=remaining.enabled if remaining is not None else False,
            )

    def _schedule_family_effective_enabled(
        self, schedule_type: str, enabled: bool | None
    ) -> bool:
        if enabled is not None:
            return bool(enabled)

        coord = self.coordinator
        effective = getattr(coord, "_battery_schedule_effective_enabled", None)
        if callable(effective):
            resolved = effective(schedule_type)
            if resolved is not None:
                return bool(resolved)

        state = self.battery_state
        normalized_schedule_type = str(schedule_type).lower()
        if normalized_schedule_type == "cfg":
            resolved = getattr(coord, "battery_charge_from_grid_schedule_enabled", None)
            if resolved is None:
                resolved = getattr(
                    state, "_battery_charge_from_grid_schedule_enabled", None
                )
            if resolved is None:
                resolved = getattr(
                    coord, "battery_cfg_control_force_schedule_opted", None
                )
        else:
            resolved = getattr(
                state,
                self._battery_schedule_enabled_attr(normalized_schedule_type),
                None,
            )
            if resolved is None:
                control = getattr(
                    coord, f"battery_{normalized_schedule_type}_control", None
                )
                if isinstance(control, dict):
                    resolved = self._coerce_optional_bool(control.get("enabled"))
        return bool(resolved) if resolved is not None else False

    def _schedule_family_settings_payload(
        self,
        schedule_type: str,
        *,
        start_minutes: int | None,
        end_minutes: int | None,
        enabled: bool,
    ) -> dict[str, object] | None:
        normalized_schedule_type = str(schedule_type).lower()
        coord = self.coordinator
        if normalized_schedule_type == "cfg":
            include_window = start_minutes is not None and end_minutes is not None
            if enabled and not include_window:
                return None
            if include_window and start_minutes == end_minutes:
                self._raise_validation(
                    "charge_from_grid_schedule_times_different",
                    message=(
                        "Charge-from-grid schedule start and end times must be "
                        "different."
                    ),
                )
            charge_from_grid_enabled = getattr(
                coord, "battery_charge_from_grid_enabled", None
            )
            if charge_from_grid_enabled is None:
                charge_from_grid_enabled = getattr(
                    self.battery_state, "_battery_charge_from_grid", None
                )
            payload: dict[str, object] = {
                "chargeFromGrid": (True if enabled else bool(charge_from_grid_enabled)),
                "chargeFromGridScheduleEnabled": bool(enabled),
                "acceptedItcDisclaimer": self.battery_itc_disclaimer_value(),
            }
            if include_window:
                payload["chargeBeginTime"] = start_minutes
                payload["chargeEndTime"] = end_minutes
            cfg_control = coord.battery_cfg_control
            if isinstance(cfg_control, dict):
                cfg_payload: dict[str, object] = {}
                field_map = {
                    "show": "show",
                    "enabled": "enabled",
                    "locked": "locked",
                    "show_day_schedule": "showDaySchedule",
                    "schedule_supported": "scheduleSupported",
                    "force_schedule_supported": "forceScheduleSupported",
                }
                for source_key, target_key in field_map.items():
                    value = cfg_control.get(source_key)
                    if value is not None:
                        cfg_payload[target_key] = value
                cfg_payload["forceScheduleOpted"] = bool(enabled)
                payload["cfgControl"] = cfg_payload
            return payload

        if normalized_schedule_type not in {"dtg", "rbd"}:
            return None
        return {
            f"{normalized_schedule_type}Control": self._schedule_family_control_payload(
                normalized_schedule_type,
                enabled=enabled,
                current_start=start_minutes,
                current_end=end_minutes,
            )
        }

    async def async_apply_schedule_family_settings(
        self,
        schedule_type: str,
        *,
        start_time: object | None = None,
        end_time: object | None = None,
        enabled: bool | None = None,
    ) -> None:
        normalized_schedule_type = str(schedule_type).lower()
        if normalized_schedule_type not in {"cfg", "dtg", "rbd"}:
            return

        coord = self.coordinator
        start_minutes = self._normalize_schedule_minutes(start_time)
        end_minutes = self._normalize_schedule_minutes(end_time)
        effective_enabled = self._schedule_family_effective_enabled(
            normalized_schedule_type, enabled
        )
        omit_missing_cfg_disable_window = (
            normalized_schedule_type == "cfg"
            and effective_enabled is False
            and start_time is None
            and end_time is None
        )
        if (
            start_minutes is None or end_minutes is None
        ) and not omit_missing_cfg_disable_window:
            current_start, current_end = self._current_battery_schedule_window_for_type(
                normalized_schedule_type
            )
            if start_minutes is None:
                start_minutes = current_start
            if end_minutes is None:
                end_minutes = current_end

        payload = self._schedule_family_settings_payload(
            normalized_schedule_type,
            start_minutes=start_minutes,
            end_minutes=end_minutes,
            enabled=effective_enabled,
        )
        if payload is None:
            return

        self._assert_schedule_writable_for_profile(normalized_schedule_type)
        try:
            await coord.client.set_battery_settings(
                payload,
                schedule_type=normalized_schedule_type,
            )
        except aiohttp.ClientResponseError as err:
            if err.status != HTTPStatus.FORBIDDEN:
                self.raise_schedule_update_validation_error(err)
                raise
            self._assert_schedule_writable_for_profile(normalized_schedule_type)
            await coord.client.set_battery_settings_compat(
                payload,
                schedule_type=normalized_schedule_type,
                include_source=False,
                merged_payload=True,
                strip_devices=True,
            )
        self.invalidate_settings_control_observations()

    @asynccontextmanager
    async def _system_profile_mqtt_readback(
        self,
        *,
        profile: str,
        reserve: int,
        subtype: str | None,
        readback: _SystemProfileReadback,
    ) -> AsyncIterator[None]:
        """Listen before the PUT and wait for the first successful Profile read."""
        coord = self.coordinator
        controls = coord.control_updates
        key = ("system_profile", None)
        ready = asyncio.Event()
        update = readback.update
        ticket_family = "mqtt_signed_url"

        def subscribed() -> None:
            self.health.note_endpoint_family_success(ticket_family)
            ready.set()

        def still_pending() -> bool:
            return (
                coord.runtime_active
                and self.profile_read_generation == readback.generation
                and controls.updates.get(key) is update
                and update.status == "pending"
                and self.battery_state._battery_pending_profile == profile
            )

        def can_read() -> bool:
            return coord.endpoint_family_can_refresh_readback("storm_guard")

        async def follow_up(force: bool) -> bool:
            if not still_pending() or not can_read():
                return False
            with guarded_read_scope(
                still_pending, can_dispatch=can_read, allow_reauth=False
            ):
                return await self._async_read_storm_guard_profile(force, repair=False)

        async def read_when_signaled() -> None:
            try:
                with guarded_read_scope(
                    lambda: coord.runtime_active
                    and controls.is_submitting(key, update),
                    can_dispatch=lambda: coord.endpoint_family_can_refresh_readback(
                        ticket_family
                    ),
                    allow_reauth=False,
                ):
                    matched_dispatch = (
                        await coord.client.wait_for_battery_profile_readback_signal(
                            profile=profile,
                            reserve=reserve,
                            subtype=subtype,
                            current_dispatch=lambda: readback.dispatch,
                            on_subscribed=subscribed,
                        )
                    )
                    if not ready.is_set():
                        raise OptionalEndpointUnavailable(
                            "BatteryConfig MQTT subscription unavailable"
                        )
            except EnlightenReadSuperseded:
                return
            except (
                aiohttp.ClientError,
                OSError,
                OptionalEndpointUnavailable,
                Unauthorized,
            ) as err:
                self.health.note_endpoint_family_failure(ticket_family, err)
                return
            finally:
                ready.set()
            if matched_dispatch is None:
                return
            try:
                async with asyncio.timeout(_SYSTEM_PROFILE_FIRST_READ_TIMEOUT_S):
                    first_read_was_stale = await readback.first_read
            except TimeoutError:
                return
            if (
                first_read_was_stale
                and matched_dispatch is readback.dispatch
                and await self._async_read_profile_source(
                    "storm_guard", follow_up, force=True, repair=False
                )
            ):
                coord.publish_runtime_state_update("system_profile")

        task = asyncio.create_task(read_when_signaled())
        coord.track_entry_background_task(task)
        task.add_done_callback(lambda _task: ready.set())
        try:
            try:
                async with asyncio.timeout(_SYSTEM_PROFILE_MQTT_SETUP_TIMEOUT_S):
                    await ready.wait()
            except TimeoutError as err:
                self.health.note_endpoint_family_failure(ticket_family, err)
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            yield
        finally:
            if readback.generation is None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def async_apply_battery_profile(
        self,
        *,
        profile: str,
        reserve: int,
        sub_type: str | None = None,
        require_exact_pending_match: bool = True,
        expected_mismatch: str | None = None,
        track_system_profile_request: bool = False,
    ) -> None:
        coord = self.coordinator
        state = self.battery_state
        normalized_profile = self.normalize_battery_profile_key(profile)
        if not normalized_profile:
            self._raise_validation(
                "battery_profile_unavailable",
                message="Battery profile is unavailable.",
            )
        assert normalized_profile is not None
        await self.async_assert_battery_profile_write_allowed()
        normalized_reserve = self.normalize_battery_reserve_for_profile(
            normalized_profile, reserve
        )
        normalized_sub_type = (
            coord.normalize_battery_sub_type(sub_type)
            if normalized_profile in {"cost_savings", "ai_optimisation"}
            else None
        )
        if (
            normalized_profile == "ai_optimisation"
            and normalized_sub_type != SAVINGS_OPERATION_MODE_SUBTYPE
        ):
            normalized_sub_type = SAVINGS_OPERATION_MODE_SUBTYPE
        write_subtype = (
            ""
            if normalized_profile == "cost_savings" and normalized_sub_type is None
            else normalized_sub_type
        )
        readback: _SystemProfileReadback | None = None
        async with AsyncExitStack() as observer:
            async with state._battery_profile_write_lock:
                if expected_mismatch is not None:
                    self.profile_mismatch.require_current(expected_mismatch)
                    if (
                        reserve != normalized_reserve
                        or self.target_reserve_for_profile(normalized_profile)
                        != reserve
                        or self.target_operation_mode_sub_type(normalized_profile)
                        != sub_type
                    ):
                        self._raise_validation(
                            "control_change_pending",
                            message="Battery profile settings changed.",
                        )
                    controls = getattr(coord, "control_updates", None)
                    if coord.storm_alert_active is not False or (
                        controls is not None
                        and (
                            controls.pending("storm_alert_opt_in")
                            or controls.pending("storm_alert_opt_out")
                        )
                    ):
                        self._raise_validation(
                            "control_change_pending",
                            message="Storm Alert state changed.",
                        )
                controls = coord.control_updates
                key = ("system_profile", None)
                update = (
                    controls.updates.get(key)
                    if track_system_profile_request and controls is not None
                    else None
                )
                write_profile: Callable[..., Awaitable[object]] = (
                    coord.client.set_battery_profile
                )
                if update is not None:
                    request = readback = _SystemProfileReadback(
                        update, self._system_profile_baseline()
                    )

                    def require_current_request() -> None:
                        if not coord.runtime_active:
                            raise asyncio.CancelledError
                        if not controls.is_submitting(key, update):
                            self._raise_validation(
                                "control_change_pending",
                                message="The System Profile request is no longer current.",
                            )

                    def validate_profile_write(_body: Mapping[str, object]) -> None:
                        require_current_request()
                        self._assert_system_profile_selection_writable(
                            normalized_profile
                        )
                        if not coord.battery_write_access_confirmed:
                            self._raise_validation(
                                "battery_write_access_unconfirmed",
                                message="Battery write access could not be confirmed. Refresh and try again.",
                            )

                    def note_dispatch() -> None:
                        request.baseline = self._system_profile_baseline()
                        request.dispatch = BatteryProfileWriteDispatch(
                            time.time_ns() // 1_000_000
                        )
                        state._battery_profile_last_write_mono = time.monotonic()

                    if (
                        state._battery_profile != normalized_profile
                        and state._battery_supports_mqtt is True
                        and coord.endpoint_family_can_refresh_readback(
                            "mqtt_signed_url"
                        )
                    ):
                        await observer.enter_async_context(
                            self._system_profile_mqtt_readback(
                                profile=normalized_profile,
                                reserve=normalized_reserve,
                                subtype=write_subtype,
                                readback=request,
                            )
                        )
                    validate_profile_write({})
                    write_profile = partial(
                        write_profile,
                        validate_payload=validate_profile_write,
                        on_profile_dispatch=note_dispatch,
                    )
                else:
                    state._battery_profile_last_write_mono = time.monotonic()
                try:
                    await write_profile(
                        profile=normalized_profile,
                        battery_backup_percentage=normalized_reserve,
                        operation_mode_sub_type=write_subtype,
                        devices=None,
                    )
                except aiohttp.ClientResponseError as err:
                    if err.status == HTTPStatus.FORBIDDEN:
                        owner = coord.battery_user_is_owner
                        installer = coord.battery_user_is_installer
                        if owner is False and installer is False:
                            self._raise_validation(
                                "battery_profile_update_not_permitted",
                                message=(
                                    "Battery profile updates are not permitted for this "
                                    "account."
                                ),
                            )
                        self._raise_validation(
                            "battery_profile_update_forbidden",
                            message=(
                                "Battery profile update was rejected by Enphase "
                                "(HTTP 403 Forbidden)."
                            ),
                        )
                    if err.status == HTTPStatus.UNAUTHORIZED:
                        self._raise_validation(
                            "battery_profile_update_unauthorized",
                            message=(
                                "Battery profile update could not be authenticated. "
                                "Reauthenticate and try again."
                            ),
                        )
                    raise
                if readback is not None:
                    if not coord.runtime_active or not controls.is_submitting(
                        key, readback.update
                    ):
                        return
                    controls.invalidate_observations(key[0])
                    self.live_system_profile_is_explicit = False
            self.remember_battery_reserve(normalized_profile, normalized_reserve)
            self.set_battery_pending(
                profile=normalized_profile,
                reserve=normalized_reserve,
                sub_type=normalized_sub_type,
                require_exact_settings=require_exact_pending_match,
            )
            state._storm_guard_cache_until = None
            state._battery_settings_cache_until = None
            coord.kick_fast(FAST_TOGGLE_POLL_HOLD_S)
            if readback is not None:
                readback.generation = self.profile_read_generation
                self._system_profile_readback = readback
                controls.finish(key, readback.update)
            await coord.async_request_refresh()

    async def async_apply_battery_reserve_only(
        self,
        *,
        profile: str,
        reserve: int,
        require_exact_pending_match: bool = True,
        update: ControlUpdate | None = None,
    ) -> None:
        coord = self.coordinator
        state = self.battery_state
        controls = coord.control_updates
        control_key = ("battery_reserve", None)
        normalized_profile = self.normalize_battery_profile_key(profile)
        if not normalized_profile:
            self._raise_validation(
                "battery_profile_unavailable",
                message="Battery profile is unavailable.",
            )
        assert normalized_profile is not None
        normalized_reserve = self.normalize_battery_reserve_for_profile(
            normalized_profile, reserve, for_reserve_edit=require_exact_pending_match
        )
        payload = {"batteryBackupPercentage": normalized_reserve}
        started_locked = self.ai_reserve_schedule_locked()
        protected = started_locked and require_exact_pending_match
        written_profile: tuple[object, object] | None = None
        dispatched_at: _ReserveDispatchTime | None = None

        def note_dispatch() -> None:
            nonlocal dispatched_at
            dispatched_at = _ReserveDispatchTime(dt_util.utcnow(), time.monotonic())
            state._battery_profile_last_write_mono = dispatched_at.monotonic
            state._battery_settings_last_write_mono = dispatched_at.monotonic
            self._last_reserve_write_mono = dispatched_at.monotonic

        def record_written_profile(profile: object, subtype: object) -> None:
            nonlocal written_profile
            written_profile = (profile, subtype)

        await self.async_assert_battery_profile_write_allowed()
        self.assert_battery_settings_write_allowed()
        async with AsyncExitStack() as stream:
            async with state._battery_profile_write_lock:
                async with state._battery_settings_write_lock:
                    # Snapshot the configured profile at dispatch. Live
                    # telemetry can still be on a different mode.
                    pending_profile = (
                        state._battery_profile if require_exact_pending_match else None
                    ) or normalized_profile
                    observed_subtype_at_dispatch = None
                    if require_exact_pending_match:
                        observed_subtype_at_dispatch = (
                            self._reserve_profile_subtype
                            if protected
                            else self._configured_reserve_subtype(pending_profile)
                        )
                        normalized_sub_type = self._expected_reserve_subtype(
                            pending_profile, observed_subtype_at_dispatch
                        )
                    else:
                        normalized_sub_type = self.target_operation_mode_sub_type(
                            pending_profile
                        )
                    write_settings = coord.client.set_battery_settings_compat
                    if require_exact_pending_match:
                        validate_payload = partial(
                            self._validate_ai_reserve_payload,
                            started_locked=started_locked,
                            expected_subtype=self._reserve_profile_subtype,
                        )
                        validate_payload(payload)
                        write_settings = partial(
                            write_settings, validate_payload=validate_payload
                        )
                    if protected:
                        write_settings = partial(
                            write_settings, partial_payload_only=True
                        )
                    use_mqtt_confirmation = (
                        require_exact_pending_match
                        and not protected
                        and state._battery_supports_mqtt is True
                        and controls is not None
                    )
                    if not use_mqtt_confirmation:
                        written_at = time.monotonic()
                        state._battery_profile_last_write_mono = written_at
                        state._battery_settings_last_write_mono = written_at
                        self._last_reserve_write_mono = written_at
                    self._reserve_write_in_flight = require_exact_pending_match
                    confirmation: (
                        tuple[
                            asyncio.Task[BatteryReserveWriteOutcome],
                            asyncio.CancelledError | None,
                        ]
                        | None
                    ) = None
                    try:
                        if use_mqtt_confirmation:

                            def validate_mqtt_payload(
                                body: Mapping[str, object],
                            ) -> None:
                                if update is not None and not controls.is_submitting(
                                    control_key, update
                                ):
                                    self._raise_validation(
                                        "battery_reserve_unavailable",
                                        message="Battery reserve is unavailable.",
                                    )
                                self._assert_battery_profile_feature_writable(
                                    "Battery reserve is unavailable.",
                                    unavailable_key="battery_reserve_unavailable",
                                )
                                if (
                                    state._battery_supports_mqtt is not True
                                    or not coord.battery_write_access_confirmed
                                    or not coord.battery_reserve_editable
                                    or state._battery_profile != pending_profile
                                    or self.normalize_battery_reserve_for_profile(
                                        pending_profile,
                                        normalized_reserve,
                                        for_reserve_edit=True,
                                    )
                                    != normalized_reserve
                                ):
                                    self._raise_validation(
                                        "battery_reserve_unavailable",
                                        message="Battery reserve is unavailable.",
                                    )
                                validate_payload(body)

                            confirmation = await stream.enter_async_context(
                                self._mqtt_reserve_confirmation(
                                    profile=pending_profile,
                                    reserve=normalized_reserve,
                                    validate_payload=validate_mqtt_payload,
                                    on_dispatched=note_dispatch,
                                )
                            )
                        else:
                            await write_settings(
                                payload,
                                merged_payload=not protected,
                                strip_devices=True,
                                on_accepted_profile=(
                                    record_written_profile
                                    if require_exact_pending_match
                                    else None
                                ),
                            )
                    except asyncio.CancelledError:
                        if (
                            dispatched_at is not None
                            and coord.runtime_active
                            and (
                                update is None
                                or controls.is_submitting(control_key, update)
                            )
                        ):
                            controls.invalidate_observations("battery_reserve")
                            self.set_battery_pending(
                                profile=pending_profile,
                                reserve=normalized_reserve,
                                sub_type=normalized_sub_type,
                                require_reserve_readback=True,
                                reserve_observed_subtype=observed_subtype_at_dispatch,
                                mqtt_outcome=BatteryReserveWriteOutcome.NEEDS_READBACK,
                                dispatched_at=dispatched_at,
                            )
                            if update is not None:
                                controls.finish(control_key, update)
                            self._kick_reserve_readback()
                        raise
                    except (aiohttp.ClientResponseError, Unauthorized) as err:
                        status = (
                            err.status
                            if isinstance(err, aiohttp.ClientResponseError)
                            else HTTPStatus.UNAUTHORIZED
                        )
                        if status == HTTPStatus.FORBIDDEN:
                            owner = coord.battery_user_is_owner
                            installer = coord.battery_user_is_installer
                            if owner is False and installer is False:
                                self._raise_validation(
                                    "battery_profile_update_not_permitted",
                                    message=(
                                        "Battery profile updates are not permitted for this "
                                        "account."
                                    ),
                                )
                            self._raise_validation(
                                "battery_profile_update_forbidden",
                                message=(
                                    "Battery profile update was rejected by Enphase "
                                    "(HTTP 403 Forbidden)."
                                ),
                            )
                        if status == HTTPStatus.UNAUTHORIZED:
                            self._raise_validation(
                                "battery_profile_update_unauthorized",
                                message=(
                                    "Battery profile update could not be authenticated. "
                                    "Reauthenticate and try again."
                                ),
                            )
                        raise
                    finally:
                        self._reserve_write_in_flight = False
            if confirmation is not None:
                task, caller_cancellation = confirmation
                await self._complete_mqtt_reserve_write(
                    task,
                    profile=pending_profile,
                    reserve=normalized_reserve,
                    readback=_PendingReserveReadback(
                        normalized_sub_type, observed_subtype_at_dispatch
                    ),
                    update=update,
                    dispatched_at=dispatched_at,
                    caller_cancellation=caller_cancellation,
                )
                return
        if (
            not protected
            and observed_subtype_at_dispatch is not None
            and observed_subtype_at_dispatch
            != self._configured_reserve_subtype(pending_profile)
        ):
            observed_subtype_at_dispatch = None
            normalized_sub_type = self._expected_reserve_subtype(pending_profile, None)
        if written_profile is not None:
            sent_profile, sent_subtype = written_profile
            accepted_profile = self._configured_profile_key(sent_profile)
            if accepted_profile is not None:
                if accepted_profile != pending_profile:
                    observed_subtype_at_dispatch = None
                    normalized_sub_type = self._expected_reserve_subtype(
                        accepted_profile, None
                    )
                pending_profile = accepted_profile
            if pending_profile in {"cost_savings", "ai_optimisation"} and isinstance(
                sent_subtype, str
            ):
                accepted_subtype = self._reserve_observed_subtype(sent_subtype)
                if accepted_subtype is not None:
                    normalized_sub_type = accepted_subtype
        if controls is not None:
            controls.invalidate_observations("battery_reserve")
        self.parse_battery_settings_payload(
            payload,
            clear_missing_schedule_times=False,
            clear_missing_reserve_bounds=False,
        )
        self.remember_battery_reserve(pending_profile, normalized_reserve)
        self.set_battery_pending(
            profile=pending_profile,
            reserve=normalized_reserve,
            sub_type=normalized_sub_type,
            require_exact_settings=require_exact_pending_match,
            require_reserve_readback=require_exact_pending_match,
            reserve_observed_subtype=(
                None if protected else observed_subtype_at_dispatch
            ),
            require_explicit_reserve_subtype=protected,
        )
        self._kick_reserve_readback()
        await coord.async_request_refresh()

    @asynccontextmanager
    async def _mqtt_reserve_confirmation(
        self,
        *,
        profile: str,
        reserve: int,
        validate_payload: Callable[[Mapping[str, object]], None],
        on_dispatched: Callable[[], None],
    ) -> AsyncIterator[
        tuple[asyncio.Task[BatteryReserveWriteOutcome], asyncio.CancelledError | None]
    ]:
        submitted = asyncio.Event()

        task = asyncio.create_task(
            self.coordinator.client.set_battery_reserve_confirmed(
                profile=profile,
                battery_backup_percentage=reserve,
                validate_payload=validate_payload,
                on_submitted=submitted.set,
                on_dispatched=on_dispatched,
            )
        )
        # Even a task cancelled before its first step must wake the submitter.
        task.add_done_callback(lambda _task: submitted.set())
        self.coordinator.track_entry_background_task(task)
        try:
            caller_cancellation: asyncio.CancelledError | None = None
            try:
                await submitted.wait()
            except asyncio.CancelledError as err:
                if self._completed_reserve_outcome(task) is None:
                    raise
                caller_cancellation = err
            if task.done():
                task.result()
            yield task, caller_cancellation
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    @staticmethod
    def _completed_reserve_outcome(
        task: asyncio.Task[BatteryReserveWriteOutcome],
    ) -> BatteryReserveWriteOutcome | None:
        if task.done() and not task.cancelled() and task.exception() is None:
            return task.result()
        return None

    async def _complete_mqtt_reserve_write(
        self,
        confirmation: asyncio.Task[BatteryReserveWriteOutcome],
        *,
        profile: str,
        reserve: int,
        readback: _PendingReserveReadback,
        update: ControlUpdate | None,
        dispatched_at: _ReserveDispatchTime | None,
        caller_cancellation: asyncio.CancelledError | None,
    ) -> None:
        coord = self.coordinator
        controls = coord.control_updates
        key = ("battery_reserve", None)
        if update is not None and not controls.is_submitting(key, update):
            if caller_cancellation is not None:
                raise caller_cancellation
            return

        def set_pending(outcome: BatteryReserveWriteOutcome) -> None:
            self.set_battery_pending(
                profile=profile,
                reserve=reserve,
                sub_type=readback.expected_subtype,
                require_reserve_readback=True,
                reserve_observed_subtype=readback.observed_subtype,
                mqtt_outcome=outcome,
                dispatched_at=dispatched_at,
            )

        controls.invalidate_observations("battery_reserve")
        pending: _PendingReserveReadback | None = None
        if not confirmation.done():
            set_pending(BatteryReserveWriteOutcome.AWAITING_RESPONSE)
            pending = self._pending_reserve_readback
            self._reserve_confirmation = confirmation
            self._kick_reserve_readback()
        try:
            # Preserve the local recovery window when the broker ticket outlives it.
            started = dispatched_at.monotonic if dispatched_at else time.monotonic()
            remaining = BATTERY_PROFILE_PENDING_TIMEOUT_S - (time.monotonic() - started)
            async with asyncio.timeout(max(0, remaining)):
                outcome = await confirmation
        except TimeoutError:
            outcome = BatteryReserveWriteOutcome.NEEDS_READBACK
        except asyncio.CancelledError as err:
            current = asyncio.current_task()
            if current is None or not current.cancelling():
                return
            caller_cancellation = err
            outcome = self._completed_reserve_outcome(confirmation) or (
                BatteryReserveWriteOutcome.NEEDS_READBACK
            )
        finally:
            if pending is not None and self._reserve_confirmation is confirmation:
                self._reserve_confirmation = None
                # Cancellation can win even after the stream task has returned.
                pending.mqtt_outcome = BatteryReserveWriteOutcome.NEEDS_READBACK

        if (pending is not None and self._pending_reserve_readback is not pending) or (
            update is not None and not controls.is_submitting(key, update)
        ):
            if caller_cancellation is not None:
                raise caller_cancellation
            return
        if outcome is BatteryReserveWriteOutcome.ACKNOWLEDGED:
            if pending is None:
                self._invalidate_battery_profile_reads()
            self.clear_battery_pending(clear_backend_pending=False)
            self._reserve_acknowledgement_supersedes_backend_pending = (
                self.battery_state._battery_backend_profile_update_pending is True
            )
            if update is not None:
                controls.finish(key, update, acknowledged=True)
            else:
                coord.publish_runtime_state_update("system_profile")
        else:
            if pending is None:
                set_pending(outcome)
            else:
                pending.mqtt_outcome = outcome
                last_read = pending.last_profile_read
                if (
                    outcome is BatteryReserveWriteOutcome.NEEDS_READBACK
                    and last_read is not None
                    and self._profile_authoritative_read_is_fresh(
                        observed_mono=last_read.observed_mono
                    )
                    and self.effective_profile_matches_pending()
                    and self._pending_authoritative_confirmation_received(
                        profile_reserve=last_read.reserve
                    )
                ):
                    self.confirm_battery_pending()
                    if update is not None:
                        controls.observe(
                            *key,
                            {
                                "reserve": last_read.reserve,
                                "profile_ready": True,
                            },
                            controls.read_tokens(),
                        )
                        controls.finish(key, update)
                else:
                    self._sync_battery_profile_pending_issue()
            if outcome is BatteryReserveWriteOutcome.REJECTED and update is not None:
                controls.finish(key, update, failed=True)
        self._kick_reserve_readback()
        if caller_cancellation is not None:
            if update is not None:
                controls.finish(key, update)
            raise caller_cancellation
        await coord.async_request_refresh()

    def _kick_reserve_readback(self) -> None:
        self._reserve_reads_due.update(_PROFILE_SOURCES)
        state = self.battery_state
        state._storm_guard_cache_until = None
        state._battery_settings_cache_until = None
        self.coordinator.kick_fast(FAST_TOGGLE_POLL_HOLD_S)

    def assert_ai_managed_settings_writable(self) -> None:
        if (
            self.coordinator.battery_settings_read_failed
            or self.ai_optimisation_blocks_writes
        ):
            raise ServiceValidationError(
                "Battery settings updates are unavailable.",
                translation_domain=DOMAIN,
                translation_key="battery_settings_updates_unavailable",
            )

    def _assert_schedule_readback(self) -> None:
        if self.coordinator.battery_schedule_read_failed:
            self._raise_validation(
                "battery_settings_updates_unavailable",
                message="Battery settings updates are unavailable.",
            )

    async def _async_prepare_edit_source(
        self, family: str, lock: asyncio.Lock, read: Callable[[], Awaitable[object]]
    ) -> None:
        """Share a concurrent refresh and check cooldowns after acquiring its lock."""
        last_success = self.coordinator.endpoint_family_last_success_mono
        previous = last_success(family)
        if previous is None or time.monotonic() - previous < _EDIT_FRESHNESS_S:
            return
        async with lock:
            if last_success(family) != previous:
                return
            if self.health.endpoint_family_can_refresh_readback(family):
                await read()
            if last_success(family) == previous:
                self._raise_validation(
                    "battery_settings_updates_unavailable",
                    message="Battery settings updates are unavailable.",
                )

    async def async_prepare_schedule_edit(self) -> None:
        """Revalidate the snapshot used for partial edits and conflict checks."""
        await self._async_prepare_edit_source(
            "battery_settings",
            self._settings_refresh_lock,
            lambda: self._async_read_battery_settings(force=True),
        )
        await self._async_prepare_edit_source(
            "battery_schedules",
            self._schedules_refresh_lock,
            lambda: self._async_read_battery_schedules(force=True),
        )

    async def _async_assert_schedule_feature_writable(
        self, label: str | None = None
    ) -> None:
        await self.async_prepare_schedule_edit()
        self._assert_schedule_readback()
        self._assert_battery_settings_feature_writable(
            f"{label or 'Charge from grid'} schedule is unavailable.",
            unavailable_key=(
                "schedule_unavailable"
                if label
                else "charge_from_grid_schedule_unavailable"
            ),
        )

    def _assert_schedule_writable_for_profile(self, schedule_type: str) -> None:
        self._assert_schedule_readback()
        if schedule_type in {"cfg", "dtg", "rbd"}:
            self.assert_ai_managed_settings_writable()

    async def async_apply_battery_settings(
        self,
        payload: dict[str, object],
        *,
        grid_switch: bool = False,
        request_refresh: bool = True,
    ) -> None:
        coord = self.coordinator
        state = self.battery_state
        if not isinstance(payload, dict) or not payload:
            self._raise_validation(
                "battery_settings_payload_unavailable",
                message="Battery settings payload is unavailable.",
            )
        await self.async_assert_battery_settings_write_allowed()
        async with state._battery_settings_write_lock:
            if grid_switch:
                self.assert_ai_managed_settings_writable()
            state._battery_settings_last_write_mono = time.monotonic()
            try:
                await coord.client.set_battery_settings(payload)
            except aiohttp.ClientResponseError as err:
                if err.status == HTTPStatus.FORBIDDEN:
                    self._raise_validation(
                        "battery_settings_update_forbidden",
                        message=(
                            "Battery settings update was rejected by Enphase "
                            "(HTTP 403 Forbidden)."
                        ),
                    )
                if err.status == HTTPStatus.UNAUTHORIZED:
                    self._raise_validation(
                        "battery_settings_update_unauthorized",
                        message=(
                            "Battery settings update could not be authenticated. "
                            "Reauthenticate and try again."
                        ),
                    )
                raise
        self.invalidate_settings_control_observations()
        self.parse_battery_settings_payload(
            payload,
            clear_missing_schedule_times=False,
            clear_missing_reserve_bounds=False,
        )
        self.set_cfg_settings_pending_from_payload(payload)
        state._battery_settings_cache_until = None
        coord.kick_fast(FAST_TOGGLE_POLL_HOLD_S)
        if request_refresh:
            await coord.async_request_refresh()

    async def async_apply_battery_settings_compat(
        self,
        payload: dict[str, object],
        *,
        schedule_type: str = "cfg",
        include_source: bool = True,
        merged_payload: bool = False,
        strip_devices: bool = False,
        partial_payload_only: bool = False,
        grid_switch: bool = False,
    ) -> None:
        coord = self.coordinator
        state = self.battery_state
        if not isinstance(payload, dict) or not payload:
            self._raise_validation(
                "battery_settings_payload_unavailable",
                message="Battery settings payload is unavailable.",
            )
        await self.async_assert_battery_settings_write_allowed()
        async with state._battery_settings_write_lock:
            if grid_switch:
                self.assert_ai_managed_settings_writable()
            state._battery_settings_last_write_mono = time.monotonic()
            try:
                if partial_payload_only:
                    await coord.client.set_battery_settings_compat(
                        payload,
                        schedule_type=schedule_type,
                        include_source=include_source,
                        merged_payload=merged_payload,
                        strip_devices=strip_devices,
                        partial_payload_only=True,
                    )
                else:
                    await coord.client.set_battery_settings_compat(
                        payload,
                        schedule_type=schedule_type,
                        include_source=include_source,
                        merged_payload=merged_payload,
                        strip_devices=strip_devices,
                    )
            except aiohttp.ClientResponseError as err:
                if err.status == HTTPStatus.FORBIDDEN:
                    self._raise_validation(
                        "battery_settings_update_forbidden",
                        message=(
                            "Battery settings update was rejected by Enphase "
                            "(HTTP 403 Forbidden)."
                        ),
                    )
                if err.status == HTTPStatus.UNAUTHORIZED:
                    self._raise_validation(
                        "battery_settings_update_unauthorized",
                        message=(
                            "Battery settings update could not be authenticated. "
                            "Reauthenticate and try again."
                        ),
                    )
                raise
        self.invalidate_settings_control_observations()
        self.parse_battery_settings_payload(
            payload,
            clear_missing_schedule_times=False,
            clear_missing_reserve_bounds=False,
        )
        self.set_cfg_settings_pending_from_payload(payload)
        state._battery_settings_cache_until = None
        coord.kick_fast(FAST_TOGGLE_POLL_HOLD_S)

    def _profile_recovery_reserve_nudge(self, profile: str, reserve: int) -> int | None:
        normalized_profile = self.normalize_battery_profile_key(profile)
        if normalized_profile == "backup_only":
            return None
        normalized_reserve = self.normalize_battery_reserve_for_profile(
            normalized_profile or profile, reserve
        )
        min_reserve = self.battery_reserve_min_bound()
        max_reserve = self.battery_reserve_max_bound()
        if normalized_reserve < max_reserve:
            return min(max_reserve, normalized_reserve + 5)
        if normalized_reserve > min_reserve:
            return max(min_reserve, normalized_reserve - 5)
        return None

    def _schedule_profile_recovery_reserve_restore(
        self, profile: str, reserve: int
    ) -> None:
        state = self.battery_state
        task = getattr(state, "_battery_profile_recovery_restore_task", None)
        if task is not None and not task.done():
            task.cancel()

        async def _restore() -> None:
            try:
                await asyncio.sleep(_PROFILE_RECOVERY_RESERVE_RESTORE_DELAY_S)
                await self.async_apply_battery_reserve_only(
                    profile=profile,
                    reserve=reserve,
                    require_exact_pending_match=False,
                )
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug(
                    "Failed to restore battery reserve after profile recovery for site %s: %s",
                    redact_site_id(self.coordinator.site_id),
                    redact_text(str(err)),
                )
            finally:
                current = getattr(
                    self.battery_state, "_battery_profile_recovery_restore_task", None
                )
                if current is asyncio.current_task():
                    self.battery_state._battery_profile_recovery_restore_task = None

        hass = getattr(self.coordinator, "hass", None)
        creator = getattr(hass, "async_create_task", None)
        if callable(creator):
            state._battery_profile_recovery_restore_task = creator(_restore())
        else:
            state._battery_profile_recovery_restore_task = asyncio.create_task(
                _restore()
            )

    async def async_recover_split_battery_profile(
        self, *, profile: str, reserve: int
    ) -> bool:
        state = self.battery_state
        normalized_profile = self.normalize_battery_profile_key(profile)
        if not normalized_profile:
            return False
        live_profile = getattr(state, "_battery_live_profile", None)
        if live_profile is None or live_profile == normalized_profile:
            return False
        if getattr(state, "_battery_profile", None) != normalized_profile:
            return False
        nudge_reserve = self._profile_recovery_reserve_nudge(
            normalized_profile, reserve
        )
        if nudge_reserve is None:
            return False
        _LOGGER.debug(
            "Recovering split battery profile for site %s (configured=%s live=%s target=%s)",
            redact_site_id(self.coordinator.site_id),
            getattr(state, "_battery_profile", None),
            live_profile,
            normalized_profile,
        )
        await self.async_apply_battery_reserve_only(
            profile=normalized_profile,
            reserve=nudge_reserve,
            require_exact_pending_match=False,
        )
        self._schedule_profile_recovery_reserve_restore(
            normalized_profile,
            self.normalize_battery_reserve_for_profile(normalized_profile, reserve),
        )
        return True

    def parse_battery_backup_history_payload(
        self, payload: object
    ) -> list[dict[str, object]] | None:
        coord = self.coordinator
        if not isinstance(payload, dict):
            return None
        histories = payload.get("histories")
        if not isinstance(histories, list):
            return None
        total_records = self._coerce_int(payload.get("total_records"), default=-1)
        total_backup = self._coerce_int(payload.get("total_backup"), default=-1)
        events: list[dict[str, object]] = []
        for item in histories:
            if not isinstance(item, dict):
                continue
            duration_raw = item.get("duration")
            try:
                duration = int(cast(str | bytes | bytearray, duration_raw))
            except (TypeError, ValueError):
                continue
            if duration <= 0:
                continue
            start_raw = item.get("start_time")
            if start_raw is None:
                continue
            try:
                start_text = str(start_raw).strip()
            except Exception:  # noqa: BLE001
                continue
            if not start_text:
                continue
            start = dt_util.parse_datetime(start_text)
            if start is None:
                continue
            if start.tzinfo is None:
                start = start.replace(tzinfo=self.backup_history_tzinfo())
            end = start + timedelta(seconds=duration)
            events.append(
                {
                    "start": start,
                    "end": end,
                    "duration_seconds": duration,
                }
            )
        events.sort(key=lambda item: cast(datetime, item["start"]))
        if total_records >= 0 and total_records != len(events):
            _LOGGER.debug(
                "Battery backup history total_records mismatch for site %s (payload=%s parsed=%s)",
                redact_site_id(coord.site_id),
                total_records,
                len(events),
            )
        if total_backup >= 0:
            parsed_total_backup = sum(
                cast(int, item["duration_seconds"]) for item in events
            )
            if total_backup != parsed_total_backup:
                _LOGGER.debug(
                    "Battery backup history total_backup mismatch for site %s (payload=%s parsed=%s)",
                    redact_site_id(coord.site_id),
                    total_backup,
                    parsed_total_backup,
                )
        return events

    def _clear_locked_reserve_profile_evidence(self) -> None:
        self._reserve_profile_lock = None
        self._reserve_profile_rbd_locked = False
        self._reserve_profile_subtype = None
        self._reserve_profile_bounds = (None, None)
        self._reserve_profile_control_visibility.clear()

    def _note_reserve_write_profile(
        self,
        data: Mapping[str, object],
        profile: str | None,
        read_started: float | None,
    ) -> None:
        control = data.get("rbdControl")
        locked = control.get("locked") if isinstance(control, dict) else None
        subtype = self._reserve_observed_subtype(data.get("operationModeSubType"))
        started = time.monotonic() if read_started is None else read_started
        if profile in BATTERY_PROFILE_DEFAULT_RESERVE:
            self._reserve_profile_configured_read_mono = started
        ai_profile_context = profile == "ai_optimisation" or (
            "profile" not in data
            and self.battery_state._battery_profile == "ai_optimisation"
        )
        if ai_profile_context:
            for field, value in extract_battery_control_visibility(data).items():
                self._reserve_profile_control_visibility[field] = (started, value)
        minimum, maximum = self._reserve_profile_bounds
        if profile == "ai_optimisation":
            self._reserve_profile_bounds = (
                self._reserve_readback_bound(
                    data.get("batteryBackupPercentageMin"), minimum
                ),
                self._reserve_readback_bound(
                    data.get("batteryBackupPercentageMax"), maximum
                ),
            )
            self._reserve_profile_lock = locked if isinstance(locked, bool) else None
            if self._reserve_profile_lock is not None:
                self._reserve_profile_rbd_locked = self._reserve_profile_lock
            self._reserve_profile_subtype = subtype
        elif "profile" in data:
            if profile in BATTERY_PROFILE_DEFAULT_RESERVE:
                self._clear_locked_reserve_profile_evidence()
            else:
                self._reserve_profile_lock = None
                self._reserve_profile_subtype = None
        else:
            # A partial response can contradict existing evidence but does not
            # establish a different subtype or grant the lock exception.
            if ai_profile_context:
                lower = self._reserve_readback_bound(
                    data.get("batteryBackupPercentageMin"), None
                )
                upper = self._reserve_readback_bound(
                    data.get("batteryBackupPercentageMax"), None
                )
                if lower is not None:
                    minimum = max(minimum if minimum is not None else 0, lower)
                if upper is not None:
                    maximum = min(maximum if maximum is not None else 100, upper)
                self._reserve_profile_bounds = minimum, maximum
            if "rbdControl" in data and locked is not self._reserve_profile_lock:
                self._reserve_profile_lock = None
            if (
                "operationModeSubType" in data
                and subtype != self._reserve_profile_subtype
            ):
                self._reserve_profile_subtype = None

    def parse_battery_profile_payload(
        self,
        payload: object,
        *,
        apply_system_task: bool = True,
        profile_read_started: float | None = None,
    ) -> None:
        state = self.battery_state
        if not isinstance(payload, dict):
            return
        data = payload.get("data")
        if not isinstance(data, dict):
            data = payload

        raw_profile = data.get("profile")
        profile = self.battery_profile_readback_key(raw_profile)
        rejected_profile = raw_profile is not None and profile is None
        if (
            self._pending_reserve_readback is None
            and self._pending_requires_authoritative_confirmation()
        ):
            reserve = self.profile_transition_reserve(data, profile)
        else:
            reserve = self.battery_reserve_readback(data, from_profile=True)
        reported_subtype = self._reserve_observed_subtype(
            data.get("operationModeSubType")
        )
        subtype = reported_subtype or None
        polling_interval = self._coerce_optional_int(data.get("pollingInterval"))
        supports_mqtt = self._coerce_optional_bool(data.get("supportsMqtt"))
        evse_storm_enabled = self._coerce_optional_bool(data.get("evseStormEnabled"))
        storm_state = self.normalize_storm_guard_state(data.get("stormGuardState"))
        self.remember_previous_battery_reserves(
            data.get("previousBatteryBackupPercentage")
        )
        self._apply_battery_capability_blocks(
            data,
            apply_system_task=apply_system_task,
            profile_read_started=profile_read_started,
        )
        devices: list[dict[str, object]] = []
        profile_evse_device: dict[str, object] | None = None
        profile_devices_authoritative = False
        raw_devices = data.get("devices")
        if isinstance(raw_devices, dict):
            iq_evse = raw_devices.get("iqEvse")
            if isinstance(iq_evse, list):
                profile_devices_authoritative = True
                for item in iq_evse:
                    if not isinstance(item, dict):
                        continue
                    uuid = item.get("uuid")
                    if uuid is None:
                        continue
                    try:
                        uuid_text = str(uuid)
                    except Exception:
                        continue
                    devices.append(
                        {
                            "uuid": uuid_text,
                            "chargeMode": item.get("chargeMode"),
                            "enable": self._coerce_optional_bool(item.get("enable")),
                        }
                    )
                    if profile_evse_device is None:
                        profile_evse_device = {
                            "uuid": uuid_text,
                            "device_name": item.get("deviceName"),
                            "profile": self.normalize_battery_profile_key(
                                item.get("profile")
                            )
                            or item.get("profile"),
                            "profile_config": item.get("profileConfig"),
                            "enable": self._coerce_optional_bool(item.get("enable")),
                            "status": self._coerce_optional_int(item.get("status")),
                            "charge_mode": item.get("chargeMode"),
                            "charge_mode_status": item.get("chargeModeStatus"),
                            "updated_at": self._coerce_optional_int(
                                item.get("updatedAt")
                            ),
                        }

        self.profile_mismatch.note_configured(profile)
        stale_profile_read = (
            rejected_profile or self._read_profile_is_stale_after_write(profile)
        )
        if stale_profile_read:
            if self._pending_reserve_readback is not None:
                self._discard_conflicting_reserve_subtypes(None)
        else:
            if profile is not None:
                previous_profile = state._battery_profile
                state._battery_profile = profile
                self._note_authoritative_profile_read(profile)
                self._corroborate_settings_profile(profile)
                self._release_retained_ai_profile()
                self._clear_ai_settings_after_profile_exit(previous_profile, profile)
            self._note_reserve_write_profile(data, profile, profile_read_started)
            self._note_profile_reserve_readback(data, profile)
        if reserve is not None and not stale_profile_read:
            state._battery_backup_percentage = reserve
            self.remember_battery_reserve(profile or state._battery_profile, reserve)
        if not stale_profile_read and not self._reserve_write_in_flight:
            ai_reserve = (
                self._coerce_optional_int(data.get("batteryBackupPercentage"))
                if self._pending_reserve_readback is None
                else reserve
            )
            self._observe_ai_optimisation_settings(
                data, profile, ai_reserve, complete=False
            )
        if subtype is not None and not stale_profile_read:
            state._battery_operation_mode_sub_type = subtype
        elif not stale_profile_read and (
            data.get("operationModeSubType") == ""
            or (profile or state._battery_profile)
            not in {"cost_savings", "ai_optimisation"}
        ):
            state._battery_operation_mode_sub_type = None
        if supports_mqtt is not None:
            state._battery_supports_mqtt = supports_mqtt
        if polling_interval is not None and polling_interval > 0:
            state._battery_polling_interval_s = polling_interval
        if storm_state is not None:
            state._storm_guard_state = storm_state
        self.sync_storm_guard_pending(storm_state)
        if evse_storm_enabled is not None:
            state._storm_evse_enabled = evse_storm_enabled
        if profile_devices_authoritative:
            state._battery_profile_devices = devices
            state._battery_profile_devices_last_success_mono = time.monotonic()
        elif profile is not None:
            state._battery_profile_devices = []
            state._battery_profile_devices_last_success_mono = time.monotonic()
        if profile_evse_device is not None:
            state._battery_profile_evse_device = profile_evse_device
        pending = self._pending_reserve_readback
        if pending is not None and self.reserve_mqtt_confirmation_pending:
            # A partial response can corroborate prior evidence without refreshing it.
            expected_profile = state._battery_pending_profile
            previous = pending.last_profile_read
            if (
                not stale_profile_read
                and profile == expected_profile
                and reserve is not None
            ):
                pending.last_profile_read = _ReserveProfileObservation(
                    reserve, reported_subtype, time.monotonic()
                )
            elif (
                ("profile" in data and profile != expected_profile)
                or (
                    previous is not None
                    and reported_subtype is not None
                    and reported_subtype != previous.subtype
                )
                or (
                    "batteryBackupPercentage" in data
                    and (
                        previous is None
                        or self._coerce_optional_int(data["batteryBackupPercentage"])
                        != previous.reserve
                    )
                )
            ):
                pending.last_profile_read = None
        # A partial Profile response can leave the optimistic reserve in the cache.
        self.sync_backend_battery_profile_pending(
            data.get("isBatteryChangePending"), profile_reserve=reserve
        )

        if (
            self.effective_profile_matches_pending()
            and self._pending_authoritative_confirmation_received(
                profile_reserve=reserve
            )
        ):
            self.confirm_battery_pending()

    @property
    def storage_discovery(self) -> BatteryStorageDiscoverySnapshot:
        return self._storage_discovery

    def restore_storage_identities(self, serials: frozenset[str]) -> None:
        """Allow known storage entities to return before the first live read."""
        self._storage_discovery = replace(
            self._storage_discovery, restored_serials=serials
        )

    @property
    def has_observed_status(self) -> bool:
        """Whether a battery status response supplied state to this runtime."""
        return self.battery_state._battery_summary_sample_utc is not None

    @property
    def observed_aggregate_charge(self) -> float | None:
        """Return an SOC backed by a status response from this runtime."""
        if not self.has_observed_status:
            return None
        return self.battery_state._battery_aggregate_charge_pct

    def parse_battery_status_payload(self, payload: object) -> None:
        state = self.battery_state
        if not isinstance(payload, dict):
            self._storage_discovery = BatteryStorageDiscoverySnapshot(
                restored_serials=self._storage_discovery.restored_serials
            )
            state._battery_storage_data = {}
            state._battery_storage_order = []
            state._battery_aggregate_charge_pct = None
            state._battery_aggregate_status = None
            state._battery_aggregate_status_details = {}
            state._battery_summary_sample_utc = None
            self._clear_unobserved_live_profile()
            self.profile_mismatch.note_live(None)
            self._refresh_cached_topology()
            return

        storages = payload.get("storages")
        storage_items = storages if isinstance(storages, list) else []
        id_counts = Counter(
            battery_id
            for item in storage_items
            if isinstance(item, dict)
            and (battery_id := self._numeric_storage_id(item.get("id"))) is not None
        )
        ambiguous_ids = frozenset(
            battery_id
            for battery_id, appearances in id_counts.items()
            if appearances > 1
        )
        snapshots: dict[str, dict[str, object]] = {}
        order: list[str] = []
        roster_keys: set[str] = set()
        status_map: dict[str, str] = {}
        raw_status_map: dict[str, str | None] = {}
        status_text_map: dict[str, str | None] = {}
        total_available_energy = 0.0
        total_capacity = 0.0
        contributing_count = 0
        missing_energy_capacity_keys: list[str] = []
        excluded_count = 0
        worst_key: str | None = None
        worst_status: str | None = None
        worst_severity = self._battery_status_severity_value("normal")
        live_profiles: list[tuple[str, str]] = []
        dated_profile_devices: set[str] = set()
        explicit_live_profiles = True
        valid_exclusion_flags = True
        current_live_reports = True
        reported_profile_devices: set[str] = set()
        current_profile_devices: set[str] = set()
        included_profile_devices: set[str] = set()
        excluded_profile_devices: set[str] = set()
        complete_live_profiles = True
        known_report_times = (
            self._latest_system_profile_reports[device][0]
            for device in self._system_profile_members
            if device in self._latest_system_profile_reports
        )
        oldest_known_report = min(known_report_times, default=0)

        for item in storage_items:
            if not isinstance(item, dict):
                complete_live_profiles = False
                continue
            raw_payload: dict[str, object] = {}
            for raw_key, raw_value in item.items():
                raw_payload[str(raw_key)] = raw_value

            key = self._battery_storage_key(raw_payload, ambiguous_ids=ambiguous_ids)
            if key:
                roster_keys.add(key)
            raw_id = raw_payload.get("id")
            profile_device = self.storage_key_from_status(raw_payload) or (
                raw_id.strip() if isinstance(raw_id, str) else ""
            )
            raw_mode = raw_payload.get("battery_mode")
            live_label = (
                self._coerce_optional_text(raw_mode)
                if isinstance(raw_mode, str)
                else None
            )
            live_profile = self._corroborated_readback_profile(
                self.normalize_live_battery_mode_profile(live_label)
            )
            # A generic Savings label can describe either configured mode.
            explicit = (
                live_label is not None
                and _LIVE_BATTERY_MODE_PROFILE_ALIASES.get(live_label.lower())
                != "cost_savings"
            )
            if profile_device:
                reported_profile_devices.add(profile_device)
                report_device = self._system_profile_report_device_key(
                    profile_device, raw_id
                )
                reported_at = battery_snapshot_last_reported(raw_payload)
                reported = None
                if reported_at is not None:
                    dated_profile_devices.add(report_device)
                    reported = int(reported_at.timestamp() * 1000)
                prior_report = self._latest_system_profile_reports.get(report_device)
                older_than_fleet = (
                    reported is not None and reported < oldest_known_report
                )
                repeated_report = prior_report is not None and (
                    reported is None or reported <= prior_report[0]
                )
                old_nonmember = (
                    older_than_fleet or repeated_report
                ) and self._system_profile_report_aliases(report_device).isdisjoint(
                    self._system_profile_members
                )
                current = (
                    not old_nonmember
                    and self._observe_system_profile_device_report(
                        report_device, reported, live_profile if explicit else None
                    )
                )
                current_live_reports = current_live_reports and current
                if current:
                    current_profile_devices.add(report_device)
                if current and explicit and live_profile is not None:
                    for identity in self._system_profile_report_aliases(report_device):
                        self._latest_device_profile_modes[identity] = live_profile
            exclusion = coerce_binary_bool(raw_payload.get("excluded"))
            if "excluded" in raw_payload and exclusion is None:
                valid_exclusion_flags = False
            excluded = exclusion is True
            if profile_device and live_profile is not None and live_label is not None:
                live_profiles.append((live_profile, live_label))
                explicit_live_profiles = explicit_live_profiles and explicit
                devices = (
                    excluded_profile_devices if excluded else included_profile_devices
                )
                devices.add(profile_device)
            else:
                complete_live_profiles = False

            if excluded:
                excluded_count += 1

            if not key or excluded:
                continue

            charge_pct = self._parse_percent_value(raw_payload.get("current_charge"))
            available_energy = self._coerce_optional_kwh(
                raw_payload.get("available_energy")
            )
            max_capacity = self._coerce_optional_kwh(raw_payload.get("max_capacity"))
            status_raw = self._coerce_optional_text(raw_payload.get("status"))
            status_text = self._coerce_optional_text(raw_payload.get("statusText"))
            normalized_status_raw = self._normalize_battery_status_text(status_raw)
            normalized_status_text = self._normalize_battery_status_text(status_text)
            normalized_status = normalized_status_raw
            if normalized_status in (
                None,
                "unknown",
            ) and normalized_status_text not in (
                None,
                "unknown",
            ):
                normalized_status = normalized_status_text
            if normalized_status is None:
                normalized_status = "unknown"
            severity = self._battery_status_severity_value(normalized_status)

            snapshot = dict(raw_payload)
            previous = state._battery_storage_data.get(key, {})
            normalized_battery_id = self.normalize_battery_id(raw_payload.get("id"))
            if normalized_battery_id is None:
                normalized_battery_id = self.normalize_battery_id(
                    previous.get("battery_id")
                )
            if normalized_battery_id is not None:
                snapshot["id"] = normalized_battery_id
                snapshot["battery_id"] = normalized_battery_id
            serial = coerce_device_serial(raw_payload.get("serial_number"))
            if serial is None:
                serial = coerce_device_serial(previous.get("serial_number"))
            if serial is not None:
                snapshot["serial_number"] = serial
            snapshot["identity"] = key
            snapshot["current_charge_pct"] = charge_pct
            snapshot["available_energy_kwh"] = available_energy
            snapshot["max_capacity_kwh"] = max_capacity
            snapshot["status_normalized"] = normalized_status
            snapshot["status_text"] = status_text
            snapshots[key] = snapshot
            order.append(key)

            status_map[key] = normalized_status
            raw_status_map[key] = status_raw
            status_text_map[key] = status_text

            if (
                max_capacity is not None
                and max_capacity > 0
                and available_energy is not None
            ):
                total_capacity += max_capacity
                total_available_energy += available_energy
                contributing_count += 1
            else:
                missing_energy_capacity_keys.append(key)

            if severity > worst_severity:
                worst_severity = severity
                worst_status = normalized_status
                worst_key = key
            elif worst_status is None:
                worst_status = normalized_status
                worst_key = key

        aggregate_charge = None
        site_current_charge = self._parse_percent_value(payload.get("current_charge"))
        aggregate_charge_source = "unknown"
        included_count = len(snapshots)
        site_included_count = self._coerce_optional_int(payload.get("included_count"))
        site_excluded_count = self._coerce_optional_int(payload.get("excluded_count"))
        complete_rows = (
            isinstance(storages, list)
            and valid_exclusion_flags
            and len(roster_keys) == len(storage_items)
            and (
                "included_count" not in payload or site_included_count == included_count
            )
            and (
                "excluded_count" not in payload or site_excluded_count == excluded_count
            )
        )
        # An explicit count corroborates membership before registry cleanup.
        roster_authoritative = (
            complete_rows
            and site_included_count is not None
            and site_excluded_count is not None
        )
        observed_serials = frozenset(snapshots)
        confirmed_serials: frozenset[str] | None = observed_serials
        if not roster_authoritative:
            observed_serials |= self._storage_discovery.observed_serials
            confirmed_serials = self._storage_discovery.confirmed_serials
        self._storage_discovery = BatteryStorageDiscoverySnapshot(
            observed_serials=observed_serials,
            restored_serials=(
                frozenset()
                if roster_authoritative
                else self._storage_discovery.restored_serials
            ),
            roster_authoritative=roster_authoritative,
            confirmed_serials=confirmed_serials,
        )
        can_compute_weighted = (
            complete_rows
            and (
                roster_authoritative
                or state._battery_storage_data.keys() <= roster_keys
            )
            and included_count > 0
            and contributing_count == included_count
            and total_capacity > 0
        )
        if can_compute_weighted:
            aggregate_charge = round((total_available_energy / total_capacity) * 100, 1)
            aggregate_charge_source = "computed"
        elif site_current_charge is not None:
            aggregate_charge = site_current_charge
            aggregate_charge_source = "site_current_charge"

        aggregate_status = worst_status or ("normal" if snapshots else "unknown")

        if not roster_authoritative:
            # Retain omitted device identities without extending old readings.
            snapshots = {
                serial: compact_discovery_record(record)
                for serial, record in state._battery_storage_data.items()
                if serial not in snapshots
            } | snapshots
            order = [*state._battery_storage_order, *order]
        state._battery_storage_data = snapshots
        state._battery_storage_order = list(dict.fromkeys(order))
        state._battery_aggregate_charge_pct = aggregate_charge
        state._battery_aggregate_status = aggregate_status
        sample_utc = dt_util.utcnow()
        state._battery_summary_sample_utc = sample_utc
        reported_profile_devices = {
            self._system_profile_storage_ids.get(identity, identity)
            for identity in reported_profile_devices
        }
        dated_profile_devices = {
            self._system_profile_storage_ids.get(identity, identity)
            for identity in dated_profile_devices
        }
        known_members = {
            self._system_profile_storage_ids.get(identity, identity)
            for identity in self._system_profile_members
        }
        reported_counts_agree = (
            bool(reported_profile_devices)
            and valid_exclusion_flags
            and site_included_count is not None
            and site_excluded_count is not None
            and excluded_count == site_excluded_count
            and len(storage_items)
            == len(reported_profile_devices)
            == site_included_count + site_excluded_count
        )
        latest_omitted_report = max(
            (
                self._latest_system_profile_reports.get(device, (0, None))[0]
                for device in known_members - reported_profile_devices
            ),
            default=0,
        )
        counts_confirm_members = (
            reported_counts_agree
            and current_live_reports
            and (
                known_members <= reported_profile_devices
                or (
                    dated_profile_devices == reported_profile_devices
                    and all(
                        self._latest_system_profile_reports[device][0]
                        > latest_omitted_report
                        for device in dated_profile_devices
                    )
                )
            )
        )
        if counts_confirm_members:
            self._system_profile_members = reported_profile_devices
            self._system_profile_min_members = len(reported_profile_devices)
            self._system_profile_members_verified = True
        elif reported_counts_agree:
            self._system_profile_members = known_members
        else:
            self._system_profile_members = known_members | {
                self._system_profile_storage_ids.get(identity, identity)
                for identity in current_profile_devices
            }
            if self._system_profile_members != known_members:
                self._system_profile_members_verified = False
            if current_live_reports:
                self._system_profile_min_members = max(
                    self._system_profile_min_members,
                    max(0, site_included_count or 0) + max(0, site_excluded_count or 0),
                )
        included_profile_devices = {
            self._system_profile_storage_ids.get(identity, identity)
            for identity in included_profile_devices
        }
        excluded_profile_devices = {
            self._system_profile_storage_ids.get(identity, identity)
            for identity in excluded_profile_devices
        }
        profile_confirmed = (
            complete_live_profiles
            and valid_exclusion_flags
            and included_profile_devices.isdisjoint(excluded_profile_devices)
            and len(included_profile_devices) + len(excluded_profile_devices)
            == len(live_profiles)
            and (
                "included_count" not in payload
                or len(included_profile_devices) == site_included_count
            )
            and (
                "excluded_count" not in payload
                or len(excluded_profile_devices) == site_excluded_count
            )
            and len({p for p, _label in live_profiles}) == 1
        )
        tracked = self._system_profile_readback or self._system_profile_display_override
        self.live_system_profile_is_explicit = (
            profile_confirmed
            and explicit_live_profiles
            and current_live_reports
            and (
                counts_confirm_members
                or (
                    known_members <= reported_profile_devices
                    and len(reported_profile_devices)
                    >= self._system_profile_min_members
                    and (tracked is None or self._system_profile_members_verified)
                )
            )
        )
        previous_live_profile = self.live_profile_for_display
        if live_profiles and (
            profile_confirmed
            or (
                not self.ai_optimisation_active
                and "ai_optimisation"
                not in (previous_live_profile, live_profiles[0][0])
            )
        ):
            live_profile, live_label = live_profiles[0]
            if live_profile == "ai_optimisation":
                self._last_complete_live_ai_mono = time.monotonic()
            self._ai_optimisation_settings = replace(
                self._ai_optimisation_settings, retained_live_profile=False
            )
            state._battery_live_profile = live_profile
            state._battery_live_profile_label = live_label
            state._battery_live_profile_sample_utc = sample_utc
            displayed = self._system_profile_display_override
            if self.live_system_profile_is_explicit:
                self._latest_explicit_live_system_profile = live_profile
                if displayed is not None and live_profile == displayed.profile:
                    if not displayed.live_caught_up:
                        self._system_profile_display_override = replace(
                            displayed, live_caught_up=True
                        )
                elif displayed is not None and (
                    live_profile
                    not in (displayed.baseline.configured, displayed.baseline.live)
                    or (
                        displayed.live_caught_up
                        and len(dated_profile_devices) == len(live_profiles)
                    )
                ):
                    self._system_profile_display_override = None
            if profile_confirmed:
                self._corroborate_settings_profile(live_profile)
            self._clear_ai_settings_after_profile_exit(
                previous_live_profile, live_profile
            )
        else:
            self._clear_unobserved_live_profile()
        self.profile_mismatch.note_live(
            state._battery_live_profile if profile_confirmed else None,
            authoritative_absence=roster_authoritative and not storage_items,
        )
        state._battery_aggregate_status_details = {
            "status": aggregate_status,
            "worst_storage_key": worst_key,
            "worst_status": worst_status,
            "per_battery_status": status_map,
            "per_battery_status_raw": raw_status_map,
            "per_battery_status_text": status_text_map,
            "included_count": included_count,
            "contributing_count": contributing_count,
            "aggregate_charge_source": aggregate_charge_source,
            "missing_energy_capacity_keys": list(
                dict.fromkeys(missing_energy_capacity_keys)
            ),
            "excluded_count": excluded_count,
            "available_energy_kwh": round(total_available_energy, 2),
            "max_capacity_kwh": round(total_capacity, 2),
            "site_current_charge_pct": site_current_charge,
            "site_available_energy_kwh": self._coerce_optional_kwh(
                payload.get("available_energy")
            ),
            "site_max_capacity_kwh": self._coerce_optional_kwh(
                payload.get("max_capacity")
            ),
            "site_available_power_kw": self._coerce_optional_float(
                payload.get("available_power")
            ),
            "site_max_power_kw": self._coerce_optional_float(payload.get("max_power")),
            "site_total_micros": self._coerce_optional_int(payload.get("total_micros")),
            "site_active_micros": self._coerce_optional_int(
                payload.get("active_micros")
            ),
            "site_inactive_micros": self._coerce_optional_int(
                payload.get("inactive_micros")
            ),
            "site_included_count": site_included_count,
            "site_excluded_count": site_excluded_count,
        }
        self._refresh_cached_topology()
        if (
            self.effective_profile_matches_pending()
            and self._pending_authoritative_confirmation_received()
        ):
            self.confirm_battery_pending()

    def _clear_unobserved_live_profile(self) -> None:
        """Do not treat an incomplete status response as leaving AI Optimisation."""
        state = self.battery_state
        if state._battery_live_profile == "ai_optimisation":
            self._ai_optimisation_settings = replace(
                self._ai_optimisation_settings, retained_live_profile=True
            )
        state._battery_live_profile = None
        state._battery_live_profile_label = None
        state._battery_live_profile_sample_utc = None
        self.live_system_profile_is_explicit = False
        self._release_retained_ai_profile()

    def _system_profile_report_device_key(
        self, identity: str, raw_storage_id: object
    ) -> str:
        """Keep one report history when Battery Status omits a known identifier."""
        storage_id = self._coerce_optional_int(raw_storage_id)
        if storage_id is None:
            return self._system_profile_storage_ids.get(identity, identity)
        canonical = f"id_{storage_id}"
        if identity != canonical:
            self._system_profile_storage_ids[identity] = canonical
            reports = self._latest_system_profile_reports
            serial_report = reports.pop(identity, None)
            if serial_report is not None:
                previous = reports.get(canonical)
                if previous is None or serial_report[0] > previous[0]:
                    reports[canonical] = serial_report
                elif (
                    serial_report[0] == previous[0] and serial_report[1] != previous[1]
                ):
                    reports[canonical] = (previous[0], "")
        return canonical

    def _observe_system_profile_device_report(
        self, device: str, reported: int | None, profile: str | None
    ) -> bool:
        """Record ordered device evidence even when batteries disagree on the mode."""
        readback = self._system_profile_readback
        displayed = self._system_profile_display_override
        evidence = (readback, displayed)
        dispatched_at = max(
            (item.dispatched_at_ms or 0 for item in evidence if item is not None),
            default=0,
        )
        previous_time, previous_profile = self._latest_system_profile_reports.get(
            device, (0, None)
        )
        identities = self._system_profile_report_aliases(device)
        for item in evidence:
            if item is None:
                continue
            baseline = item.baseline
            if reported is None:
                earlier_modes = {
                    baseline.devices.get(identity) for identity in identities
                } - {None}
                if (
                    profile is None
                    or profile in earlier_modes
                    or (not earlier_modes and previous_time == 0)
                ):
                    return False
            elif any(
                reported <= baseline.reports.get(identity, 0) for identity in identities
            ):
                return False
        if reported is None:
            return previous_time == 0 or (
                profile == previous_profile and previous_time >= dispatched_at
            )
        if reported < previous_time or (
            reported > int(dt_util.utcnow().timestamp() * 1000) + 60_000
        ):
            return False
        if (
            reported == previous_time
            and previous_profile is not None
            and profile is not None
            and profile != previous_profile
        ):
            self._latest_system_profile_reports[device] = (reported, "")
            return False
        if reported > previous_time or profile is not None:
            self._latest_system_profile_reports[device] = (reported, profile)

        return reported >= dispatched_at

    def _system_profile_report_aliases(self, device: str) -> set[str]:
        return {device} | {
            alias
            for alias, canonical in self._system_profile_storage_ids.items()
            if canonical == device
        }

    def parse_battery_site_settings_payload(
        self, payload: object, *, settings_read_started: float | None = None
    ) -> None:
        state = self.battery_state
        if not isinstance(payload, dict):
            state._battery_reserve_explicitly_exposed = False
            return
        data = payload.get("data")
        if not isinstance(data, dict):
            data = payload

        self.ev_preferences.observe_site_capabilities(data)

        def _as_text(value: object) -> str | None:
            if value is None:
                return None
            try:
                text = str(value).strip()
            except Exception:
                return None
            return text or None

        state._battery_show_production = self._coerce_optional_bool(
            data.get("showProduction")
        )
        state._battery_show_consumption = self._coerce_optional_bool(
            data.get("showConsumption")
        )
        state._battery_show_charge_from_grid = self._coerce_optional_bool(
            data.get("showChargeFromGrid")
        )
        state._battery_show_savings_mode = self._coerce_optional_bool(
            data.get("showSavingsMode")
        )
        ai_opti_savings_mode = self._coerce_optional_bool(
            data.get("showAiOptiSavingsMode")
        )
        state._battery_show_ai_optimisation_mode = ai_opti_savings_mode
        state._battery_show_ai_opti_savings_mode = ai_opti_savings_mode
        state._battery_is_emea = self._coerce_optional_bool(data.get("isEmea"))
        self._note_reserve_site_region(data, settings_read_started)
        state._battery_show_storm_guard = self._coerce_optional_bool(
            data.get("showStormGuard")
        )
        state._battery_show_full_backup = self._coerce_optional_bool(
            data.get("showFullBackup")
        )
        self._apply_battery_reserve_capability(
            data.get("showBatteryBackupPercentage"), read_started=settings_read_started
        )
        state._battery_is_charging_modes_enabled = self._coerce_optional_bool(
            data.get("isChargingModesEnabled")
        )
        state._battery_has_encharge = self._coerce_optional_bool(
            data.get("hasEncharge")
        )
        state._battery_has_acb = self._coerce_optional_bool(data.get("hasAcb"))
        state._battery_has_enpower = self._coerce_optional_bool(data.get("hasEnpower"))
        state._battery_limit_support = self._coerce_optional_bool(
            data.get("batteryLimitSupport")
        )
        state._battery_country_code = _as_text(data.get("countryCode"))
        state._battery_region = _as_text(data.get("region"))
        state._battery_locale = _as_text(data.get("locale"))
        state._battery_timezone = _as_text(data.get("timezone"))
        grid_mode = self._normalize_battery_grid_mode(data.get("batteryGridMode"))
        if grid_mode is not None:
            state._battery_grid_mode = grid_mode
        raw_feature_details = data.get("featureDetails")
        feature_details: dict[str, object] = {}
        if isinstance(raw_feature_details, dict):
            for key, value in raw_feature_details.items():
                key_text = _as_text(key)
                if not key_text:
                    continue
                normalized_bool = self._coerce_optional_bool(value)
                if normalized_bool is not None:
                    feature_details[key_text] = normalized_bool
                    continue
                if isinstance(value, (str, int, float)):
                    feature_details[key_text] = value
        state._battery_feature_details = feature_details
        self._apply_battery_capability_blocks(
            data, settings_read_started=settings_read_started
        )
        self._apply_battery_user_details(
            data.get("userDetails"), read_started=settings_read_started
        )
        site_status = data.get("siteStatus")
        if isinstance(site_status, dict):
            state._battery_site_status_code = _as_text(site_status.get("code"))
            state._battery_site_status_text = _as_text(site_status.get("text"))
            state._battery_site_status_severity = _as_text(site_status.get("severity"))

    @staticmethod
    def _readback_error(payload: object) -> bool:
        return isinstance(payload, dict) and (
            bool(payload.get("error")) or payload.get("success") is False
        )

    @staticmethod
    def battery_settings_data(payload: object) -> dict[str, object] | None:
        if not isinstance(payload, dict):
            return None
        data = payload.get("data")
        return data if isinstance(data, dict) else payload

    def _corroborated_readback_profile(self, profile: str | None) -> str | None:
        if profile in _INCOMPLETE_BATTERY_PROFILES:
            return None
        coord = self.coordinator
        if (
            profile not in BATTERY_PROFILE_DEFAULT_RESERVE
            and profile
            not in (
                coord.battery_profile,
                coord.battery_live_profile,
                self._ai_optimisation_settings.settings_profile,
            )
            and self.ai_optimisation_blocks_writes
        ):
            return None
        return profile

    def apply_battery_settings_readback(
        self,
        payload: object,
        *,
        requested_mono: float | None = None,
        settings_read_is_latest: bool = True,
    ) -> None:
        """Apply a fresh settings read and retain its explicit profile evidence."""
        pending_profile = self._pending_requires_authoritative_confirmation()
        self.parse_battery_settings_payload(
            payload,
            clear_missing_schedule_times=True,
            clear_missing_controls=True,
            settings_read_started=requested_mono,
            settings_read_is_latest=settings_read_is_latest,
        )
        data = self.battery_settings_data(payload)
        seen_mono = time.monotonic() if requested_mono is None else requested_mono
        if (
            data is None
            or not settings_read_is_latest
            or seen_mono < self._settings_profile_seen_mono
        ):
            return
        reported_profile = self._configured_profile_key(data.get("profile"))
        profile = self._corroborated_readback_profile(reported_profile)
        if profile is None:
            if (
                reported_profile is not None
                and reported_profile not in _INCOMPLETE_BATTERY_PROFILES
            ):
                self._unconfirmed_settings_profile = (
                    reported_profile,
                    seen_mono,
                )
            return

        self._record_settings_profile(profile, seen_mono)
        if profile == "ai_optimisation":
            if not pending_profile:
                self._observe_ai_optimisation_settings(
                    data,
                    profile,
                    self._coerce_optional_int(data.get("batteryBackupPercentage")),
                    complete=True,
                )
        else:
            self._release_retained_ai_profile()
            if not self.ai_optimisation_blocks_writes:
                self._ai_optimisation_settings = AIOptimisationSettings(
                    settings_profile=profile
                )

    def parse_battery_settings_payload(
        self,
        payload: object,
        *,
        clear_missing_schedule_times: bool = True,
        clear_missing_reserve_bounds: bool = True,
        clear_missing_controls: bool = False,
        settings_read_started: float | None = None,
        settings_read_is_latest: bool = True,
    ) -> None:
        data = self.battery_settings_data(payload)
        if data is None:
            return
        state = self.battery_state

        grid_mode = self._normalize_battery_grid_mode(data.get("batteryGridMode"))
        if grid_mode is not None:
            state._battery_grid_mode = grid_mode
        hide_cfg = self._coerce_optional_bool(data.get("hideChargeFromGrid"))
        if hide_cfg is not None:
            state._battery_hide_charge_from_grid = hide_cfg
        supports_vls = self._coerce_optional_bool(data.get("envoySupportsVls"))
        if supports_vls is not None:
            state._battery_envoy_supports_vls = supports_vls
        charge_from_grid = self._coerce_optional_bool(data.get("chargeFromGrid"))
        if charge_from_grid is not None:
            state._battery_charge_from_grid = charge_from_grid
        schedule_enabled = self._coerce_optional_bool(
            data.get("chargeFromGridScheduleEnabled")
        )
        if schedule_enabled is not None:
            state._battery_charge_from_grid_schedule_enabled = schedule_enabled
        begin = self._normalize_minutes_of_day(data.get("chargeBeginTime"))
        if begin is not None:
            state._battery_charge_begin_time = begin
        elif clear_missing_schedule_times:
            state._battery_charge_begin_time = None
        end = self._normalize_minutes_of_day(data.get("chargeEndTime"))
        if end is not None:
            state._battery_charge_end_time = end
        elif clear_missing_schedule_times:
            state._battery_charge_end_time = None
        accepted = data.get("acceptedItcDisclaimer")
        if accepted is not None:
            if accepted is True:
                pass
            else:
                try:
                    state._battery_accepted_itc_disclaimer = str(accepted)
                except Exception:
                    state._battery_accepted_itc_disclaimer = None
        very_low_soc = self._coerce_optional_int(data.get("veryLowSoc"))
        if very_low_soc is not None:
            state._battery_very_low_soc = very_low_soc
        very_low_soc_min = self._coerce_optional_int(data.get("veryLowSocMin"))
        if very_low_soc_min is not None:
            state._battery_very_low_soc_min = very_low_soc_min
        very_low_soc_max = self._coerce_optional_int(data.get("veryLowSocMax"))
        if very_low_soc_max is not None:
            state._battery_very_low_soc_max = very_low_soc_max
        self.remember_previous_battery_reserves(
            data.get("previousBatteryBackupPercentage")
        )
        raw_profile = data.get("profile")
        settings_profile = self.battery_profile_readback_key(raw_profile, settings=True)
        unrelated_settings_profile = (
            self._settings_profile_is_stale_after_authoritative_read(settings_profile)
        )
        profile_readback_allowed = (
            settings_read_started is None or self.settings_profile_readback_allowed
        )
        stale_profile_read = (
            self._pending_requires_authoritative_confirmation()
            or (raw_profile is not None and settings_profile is None)
            or unrelated_settings_profile
            or not profile_readback_allowed
        )
        if (
            settings_profile is not None
            and not stale_profile_read
            and (
                not getattr(state, "_battery_profile_authoritative_seen", False)
                or not self._profile_authoritative_read_is_fresh()
            )
        ):
            self._discard_reserve_readback_for_other_profiles(settings_profile)
            state._battery_profile = settings_profile
            if (
                settings_profile in BATTERY_PROFILE_DEFAULT_RESERVE
                and settings_profile != "ai_optimisation"
            ):
                self._clear_locked_reserve_profile_evidence()
        settings_reserve_min = self._coerce_optional_int(
            data.get("batteryBackupPercentageMin")
        )
        if settings_reserve_min is not None:
            state._battery_backup_percentage_min = max(
                0, min(100, int(settings_reserve_min))
            )
        elif clear_missing_reserve_bounds:
            state._battery_backup_percentage_min = None
        settings_reserve_max = self._coerce_optional_int(
            data.get("batteryBackupPercentageMax")
        )
        reserve_pending = self._pending_reserve_readback is not None
        settings_bounds_match = (
            settings_profile in (None, state._battery_pending_profile)
            if reserve_pending
            else not unrelated_settings_profile
        )
        if (
            settings_read_started is not None
            and settings_read_is_latest
            and not self._reserve_write_in_flight
            and (profile_readback_allowed or reserve_pending)
            and (raw_profile is None or settings_profile is not None)
            and settings_bounds_match
        ):
            self._note_settings_reserve_limits(
                settings_profile,
                settings_reserve_min,
                settings_reserve_max,
                very_low_soc_min,
            )
            if not stale_profile_read:
                subtype = self._reserve_observed_subtype(
                    data.get("operationModeSubType")
                )
                if subtype is not None:
                    if settings_profile is not None:
                        if not self._profile_reserve_subtype_is_fresh(settings_profile):
                            self._discard_conflicting_reserve_subtypes(subtype)
                        self._settings_reserve_subtype = (settings_profile, subtype)
                    else:
                        self._discard_conflicting_settings_subtype(subtype)
        if settings_reserve_max is not None:
            state._battery_backup_percentage_max = max(
                0, min(100, int(settings_reserve_max))
            )
        elif clear_missing_reserve_bounds:
            state._battery_backup_percentage_max = None
        settings_reserve = self.battery_reserve_readback(data, from_profile=False)
        if settings_reserve is not None and not stale_profile_read:
            configured_profile = settings_profile or state._battery_profile
            if configured_profile == "backup_only":
                settings_reserve = 100
            elif settings_read_started is None:
                settings_reserve = self.normalize_battery_reserve_for_profile(
                    configured_profile or "self-consumption", settings_reserve
                )
            state._battery_backup_percentage = settings_reserve
            self.remember_battery_reserve(
                settings_profile or state._battery_profile, settings_reserve
            )
        settings_subtype = (
            self._reserve_observed_subtype(data.get("operationModeSubType")) or None
        )
        if settings_subtype is not None and not stale_profile_read:
            state._battery_operation_mode_sub_type = settings_subtype
        elif not stale_profile_read and (
            data.get("operationModeSubType") == ""
            or (settings_profile or state._battery_profile)
            not in {"cost_savings", "ai_optimisation"}
        ):
            state._battery_operation_mode_sub_type = None
        storm_state = self.normalize_storm_guard_state(data.get("stormGuardState"))
        if storm_state is not None:
            state._storm_guard_state = storm_state
        self.sync_storm_guard_pending(storm_state)
        self._apply_battery_capability_blocks(
            data,
            clear_missing_controls=clear_missing_controls,
            settings_read_started=settings_read_started,
        )
        dtg_control = data.get("dtgControl")
        dtg_enabled = self._coerce_optional_bool(
            dtg_control.get("enabled") if isinstance(dtg_control, dict) else None
        )
        if dtg_enabled is not None:
            state._battery_dtg_schedule_enabled = dtg_enabled
        elif clear_missing_controls and "dtgControl" not in data:
            state._battery_dtg_schedule_enabled = None
        rbd_control = data.get("rbdControl")
        rbd_enabled = self._coerce_optional_bool(
            rbd_control.get("enabled") if isinstance(rbd_control, dict) else None
        )
        if rbd_enabled is not None:
            state._battery_rbd_schedule_enabled = rbd_enabled
        elif clear_missing_controls and "rbdControl" not in data:
            state._battery_rbd_schedule_enabled = None
        raw_devices = data.get("devices")
        if isinstance(raw_devices, dict):
            iq_evse = raw_devices.get("iqEvse")
            if isinstance(iq_evse, dict):
                use_battery = self._coerce_optional_bool(
                    iq_evse.get("useBatteryFrSelfConsumption")
                )
                if use_battery is not None:
                    state._battery_use_battery_for_self_consumption = use_battery
        self.sync_backend_battery_profile_pending(data.get("isBatteryChangePending"))

        if (
            self.effective_profile_matches_pending()
            and self._pending_authoritative_confirmation_received()
        ):
            self.confirm_battery_pending()

    def parse_battery_schedules_payload(self, payload: object) -> None:
        state = self.battery_state
        coord = self.coordinator

        def _control_enabled(schedule_type: str) -> bool | None:
            normalized = str(schedule_type).lower()
            attr_name = {
                "cfg": "battery_charge_from_grid_schedule_enabled",
                "dtg": "battery_dtg_control_enabled",
                "rbd": "battery_rbd_control_enabled",
            }.get(normalized, "")
            value = getattr(coord, attr_name, None)
            return value if isinstance(value, bool) else None

        def _reset_family(schedule_type: str) -> None:
            setattr(state, self._battery_schedule_limit_attr(schedule_type), None)
            setattr(state, self._battery_schedule_id_attr(schedule_type), None)
            setattr(state, self._battery_schedule_days_attr(schedule_type), None)
            setattr(state, self._battery_schedule_timezone_attr(schedule_type), None)
            setattr(state, self._battery_schedule_status_attr(schedule_type), None)
            setattr(state, self._battery_schedule_enabled_attr(schedule_type), None)
            if str(schedule_type).lower() != "cfg":
                setattr(state, self._battery_schedule_start_attr(schedule_type), None)
                setattr(state, self._battery_schedule_end_attr(schedule_type), None)

        def _apply_family(schedule_type: str, family_payload: object) -> None:
            _reset_family(schedule_type)
            if not isinstance(family_payload, dict):
                return
            family_status = family_payload.get("scheduleStatus")
            if isinstance(family_status, str) and family_status.strip():
                setattr(
                    state,
                    self._battery_schedule_status_attr(schedule_type),
                    family_status.strip().lower(),
                )

            details = family_payload.get("details")
            if not isinstance(details, list) or not details:
                return
            preferred_enabled = _control_enabled(schedule_type)
            chosen = None
            for entry in details:
                if not isinstance(entry, dict):
                    continue
                if chosen is None:
                    chosen = entry
                entry_enabled = self._coerce_optional_bool(entry.get("isEnabled"))
                if preferred_enabled is not None:
                    if entry_enabled is preferred_enabled:
                        chosen = entry
                        break
                    continue
                if entry.get("isEnabled") is True:
                    chosen = entry
                    break
            if chosen is None:
                return

            start_str = chosen.get("startTime")
            if isinstance(start_str, str) and ":" in start_str:
                try:
                    parts = start_str.split(":")
                    setattr(
                        state,
                        self._battery_schedule_start_attr(schedule_type),
                        int(parts[0]) * 60 + int(parts[1]),
                    )
                except (ValueError, IndexError):
                    pass
            end_str = chosen.get("endTime")
            if isinstance(end_str, str) and ":" in end_str:
                try:
                    parts = end_str.split(":")
                    setattr(
                        state,
                        self._battery_schedule_end_attr(schedule_type),
                        int(parts[0]) * 60 + int(parts[1]),
                    )
                except (ValueError, IndexError):
                    pass

            schedule_id = chosen.get("scheduleId")
            if schedule_id is not None:
                setattr(
                    state,
                    self._battery_schedule_id_attr(schedule_type),
                    str(schedule_id),
                )
            days = chosen.get("days")
            if isinstance(days, list):
                setattr(
                    state,
                    self._battery_schedule_days_attr(schedule_type),
                    [int(d) for d in days],
                )
            tz = battery_schedule_timezone(family_payload, payload, record=chosen)
            setattr(state, self._battery_schedule_timezone_attr(schedule_type), tz)
            limit = chosen.get("limit")
            if isinstance(limit, (int, float)):
                setattr(
                    state,
                    self._battery_schedule_limit_attr(schedule_type),
                    int(limit),
                )
            enabled = self._coerce_optional_bool(chosen.get("isEnabled"))
            if enabled is not None and _control_enabled(schedule_type) is None:
                setattr(
                    state,
                    self._battery_schedule_enabled_attr(schedule_type),
                    enabled,
                )
            entry_status = chosen.get("scheduleStatus")
            status = entry_status or family_status
            if isinstance(status, str) and status.strip():
                setattr(
                    state,
                    self._battery_schedule_status_attr(schedule_type),
                    status.strip().lower(),
                )

        for schedule_type in ("cfg", "dtg", "rbd"):
            family_payload = (
                payload.get(schedule_type) if isinstance(payload, dict) else None
            )
            _apply_family(schedule_type, family_payload)

    def parse_dry_contact_settings_payload(self, payload: object) -> None:
        state = self.battery_state
        result = parse_dry_contact_settings_payload(
            payload,
            members=(
                self._dry_contact_members_for_settings()
                if isinstance(payload, dict)
                else []
            ),
            coerce_bool=self._coerce_optional_bool,
            coerce_int=self._coerce_optional_int,
            coerce_text=self._coerce_optional_text,
        )
        state._dry_contact_settings_entries = result.entries
        state._dry_contact_unmatched_settings = result.unmatched
        state._dry_contact_settings_supported = result.supported

    def dry_contact_settings_matches(
        self,
        members: list[dict[str, object]] | tuple[dict[str, object], ...] | object,
    ) -> tuple[list[dict[str, object] | None], list[dict[str, object]]]:
        matches, unmatched = self._match_dry_contact_settings(
            (
                [dict(member) for member in members if isinstance(member, dict)]
                if isinstance(members, (list, tuple))
                else []
            ),
            settings_entries=[
                entry
                for entry in getattr(
                    self.battery_state, "_dry_contact_settings_entries", []
                )
                if isinstance(entry, dict)
            ],
        )
        return (
            [
                (
                    self._copy_dry_contact_settings_entry(entry)
                    if isinstance(entry, dict)
                    else None
                )
                for entry in matches
            ],
            [
                self._copy_dry_contact_settings_entry(entry)
                for entry in unmatched
                if isinstance(entry, dict)
            ],
        )

    def parse_grid_control_check_payload(self, payload: object) -> None:
        state = self.battery_state
        keys = (
            "disableGridControl",
            "activeDownload",
            "sunlightBackupSystemCheck",
            "gridOutageCheck",
            "userInitiatedGridToggle",
        )
        if not isinstance(payload, dict):
            state._grid_control_supported = False
            state._grid_control_disable = None
            state._grid_control_active_download = None
            state._grid_control_sunlight_backup_system_check = None
            state._grid_control_grid_outage_check = None
            state._grid_control_user_initiated_toggle = None
            return
        data = payload.get("data")
        if isinstance(data, dict):
            payload = data
        if not any(key in payload for key in keys):
            state._grid_control_supported = False
            state._grid_control_disable = None
            state._grid_control_active_download = None
            state._grid_control_sunlight_backup_system_check = None
            state._grid_control_grid_outage_check = None
            state._grid_control_user_initiated_toggle = None
            return
        state._grid_control_supported = True
        state._grid_control_disable = self._coerce_optional_bool(
            payload.get("disableGridControl")
        )
        state._grid_control_active_download = self._coerce_optional_bool(
            payload.get("activeDownload")
        )
        state._grid_control_sunlight_backup_system_check = self._coerce_optional_bool(
            payload.get("sunlightBackupSystemCheck")
        )
        state._grid_control_grid_outage_check = self._coerce_optional_bool(
            payload.get("gridOutageCheck")
        )
        state._grid_control_user_initiated_toggle = self._coerce_optional_bool(
            payload.get("userInitiatedGridToggle")
        )

    def _normalize_grid_mode_status_value(self, value: object) -> str | None:
        return normalize_grid_mode_status_value(self._coerce_optional_text(value))

    def _grid_relay_candidates(self, payload: object) -> list[object]:
        return grid_relay_candidates(payload)

    def parse_grid_mode_status_payload(self, payload: object) -> bool:
        state = self.battery_state
        if not isinstance(payload, dict):
            state._grid_mode_status_supported = False
            state._grid_mode_status = None
            state._grid_mode_status_raw = None
            return False

        for value in self._grid_relay_candidates(payload):
            raw = self._coerce_optional_text(value)
            mode = self._normalize_grid_mode_status_value(raw)
            if mode is None:
                continue
            state._grid_mode_status_supported = True
            state._grid_mode_status = mode
            state._grid_mode_status_raw = raw
            return True

        state._grid_mode_status_supported = False
        state._grid_mode_status = None
        state._grid_mode_status_raw = None
        return False

    def parse_grid_outage_context_payload(self, payload: object) -> None:
        state = self.battery_state
        keys = (
            "is_grid_outage",
            "show_grid_connect",
            "has_battery",
            "is_sunlight_backup",
        )
        if not isinstance(payload, dict):
            state._grid_outage_context_supported = False
            state._grid_outage_is_grid_outage = None
            state._grid_outage_show_grid_connect = None
            state._grid_outage_has_battery = None
            state._grid_outage_is_sunlight_backup = None
            return
        data = payload.get("data")
        if isinstance(data, dict):
            payload = data
        if not any(key in payload for key in keys):
            state._grid_outage_context_supported = False
            state._grid_outage_is_grid_outage = None
            state._grid_outage_show_grid_connect = None
            state._grid_outage_has_battery = None
            state._grid_outage_is_sunlight_backup = None
            return
        state._grid_outage_context_supported = True
        state._grid_outage_is_grid_outage = self._coerce_optional_bool(
            payload.get("is_grid_outage")
        )
        state._grid_outage_show_grid_connect = self._coerce_optional_bool(
            payload.get("show_grid_connect")
        )
        state._grid_outage_has_battery = self._coerce_optional_bool(
            payload.get("has_battery")
        )
        state._grid_outage_is_sunlight_backup = self._coerce_optional_bool(
            payload.get("is_sunlight_backup")
        )

    def backup_history_tzinfo(self) -> _tz | ZoneInfo:
        tz_name = getattr(self.battery_state, "_battery_timezone", None)
        if isinstance(tz_name, str) and tz_name.strip():
            try:
                return ZoneInfo(tz_name.strip())
            except Exception:  # noqa: BLE001
                pass
        default_tz = getattr(dt_util, "DEFAULT_TIME_ZONE", None)
        if default_tz is not None:
            return cast(_tz | ZoneInfo, default_tz)
        return _tz.utc

    async def async_refresh_battery_status(
        self, *, force: bool = False, repair: bool = False
    ) -> bool:
        return await self._async_read_profile_source(
            "battery_status",
            self._async_read_battery_status,
            force=force,
            repair=repair,
        )

    async def _async_read_profile_source(
        self,
        family: str,
        fetch: Callable[[bool], Awaitable[bool]],
        *,
        force: bool,
        repair: bool,
    ) -> bool:
        """Keep each source's read, state update, and endpoint health in order."""
        lock = self._profile_read_locks[family]
        if repair and lock.locked():
            return False
        async with lock:
            check_enlighten_read_current()
            if not repair:
                return await fetch(force)
            coord = self.coordinator
            if not coord.endpoint_family_can_refresh_readback(family):
                return False
            # Backoff can start while the request waits for transport capacity.
            # Keep the repair to a read even if it encounters expired credentials.
            with guarded_read_scope(
                lambda: coord.runtime_active,
                can_dispatch=lambda: coord.endpoint_family_can_refresh_readback(family),
                allow_reauth=False,
            ):
                return await fetch(True)

    @control_readback("battery_status")
    async def _async_read_battery_status(self, force: bool) -> bool:
        coord = self.coordinator
        state = self.battery_state
        now = time.monotonic()
        family = "battery_status"
        if self._battery_status_cached(now, force=force):
            return False
        if not self.health.endpoint_family_should_run(family, force=force):
            return False
        fetcher = getattr(coord.client, "battery_status", None)
        if not callable(fetcher):
            return False
        read_generation = self.profile_read_generation
        try:
            payload = await fetcher()
        except EnlightenReadSuperseded:
            return False
        except Exception as err:  # noqa: BLE001
            self.storm_guard_stuck_profile.note_live(None, now)
            self.health.note_endpoint_family_failure(family, err)
            state._battery_status_cache_until = coord._endpoint_family_next_retry_mono(
                family
            )
            return False
        if read_generation != self.profile_read_generation:
            return False
        redacted_payload = coord.redact_battery_payload(payload)
        if isinstance(redacted_payload, dict):
            state._battery_status_payload = redacted_payload
        else:
            state._battery_status_payload = {"value": redacted_payload}
        self.parse_battery_status_payload(payload)
        self.storm_guard_stuck_profile.note_live(payload, now)
        self.health.note_endpoint_family_success(family)
        state._battery_status_cache_until = coord._endpoint_family_next_retry_mono(
            family
        )
        return True

    async def async_refresh_battery_backup_history(
        self, *, force: bool = False
    ) -> None:
        async with self._backup_history_refresh_lock:
            if self.coordinator.runtime_active:
                await self._async_read_battery_backup_history(force=force)

    async def _async_read_battery_backup_history(self, *, force: bool) -> None:
        coord = self.coordinator
        state = self.battery_state
        now = time.monotonic()
        family = "battery_backup_history"
        if not force and state._battery_backup_history_cache_until:
            if now < state._battery_backup_history_cache_until:
                return
        if not self.health.endpoint_family_should_run(family, force=force):
            return
        fetcher = getattr(coord.client, "battery_backup_history", None)
        if not callable(fetcher):
            return
        try:
            payload = await fetcher()
        except Exception as err:  # noqa: BLE001
            self.health.note_endpoint_family_failure(family, err)
            state._battery_backup_history_cache_until = (
                now + BATTERY_BACKUP_HISTORY_FAILURE_CACHE_TTL
            )
            return
        parsed = self.parse_battery_backup_history_payload(payload)
        if parsed is None:
            self.health.note_endpoint_family_failure(
                family,
                ValueError(
                    f"Battery backup history payload was invalid for site {coord.site_id}"
                ),
            )
            state._battery_backup_history_cache_until = (
                now + BATTERY_BACKUP_HISTORY_FAILURE_CACHE_TTL
            )
            return
        redacted_payload = coord.redact_battery_payload(payload)
        if isinstance(redacted_payload, dict):
            state._battery_backup_history_payload = redacted_payload
        else:
            state._battery_backup_history_payload = {"value": redacted_payload}
        state._battery_backup_history_events = parsed
        state._battery_backup_history_cache_until = (
            now + BATTERY_BACKUP_HISTORY_CACHE_TTL
        )
        self.health.note_endpoint_family_success(family)

    @property
    def settings_read_in_flight(self) -> bool:
        """Report whether Settings may still return pending-work evidence."""
        return self._settings_reads_in_flight > 0

    async def async_refresh_battery_settings(self, *, force: bool = False) -> bool:
        if force:
            return await self._async_read_battery_settings(force=True)
        async with self._settings_refresh_lock:
            if not self.coordinator.runtime_active:
                return False
            return await self._async_read_battery_settings(force=False)

    @control_readback("battery_settings")
    async def _async_read_battery_settings(self, *, force: bool) -> bool:
        coord = self.coordinator
        state = self.battery_state
        now = time.monotonic()
        family = "battery_settings"
        if self._profile_source_cached(
            "battery_settings", state._battery_settings_cache_until, now, force=force
        ):
            return True
        if not self.health.endpoint_family_should_run(family, force=force):
            return False
        fetcher = getattr(coord.client, "battery_settings_details", None)
        if not callable(fetcher):
            return False
        self._reserve_reads_due.discard(family)
        ev_generation = self.ev_preferences.generation
        read_generation = self.profile_read_generation
        profile_readback_allowed = self._pending_reserve_readback is None
        self._settings_read_sequence += 1
        request_sequence = self._settings_read_sequence
        self._settings_reads_in_flight += 1
        try:
            payload = await fetcher()
            data = payload.get("data", payload) if isinstance(payload, dict) else None
            if (
                self._readback_error(payload)
                or self._readback_error(data)
                or not isinstance(data, dict)
                or not any(
                    data.get(field) is not None for field in _BATTERY_SETTINGS_FIELDS
                )
            ):
                raise ValueError("Invalid battery settings readback")
        except Exception as err:  # noqa: BLE001
            if (
                not coord.runtime_active
                or request_sequence < self._latest_settings_profile_response
            ):
                return False
            if (
                ev_generation == self.ev_preferences.generation
                and ev_generation % 2 == 0
            ):
                self.ev_preferences.value = None
            self.settings_read_failed = True
            # An older in-flight GET cannot clear a newer failed read.
            self._latest_settings_profile_response = request_sequence
            state._battery_settings_cache_until = None
            self.health.note_endpoint_family_failure(family, err)
            return False
        finally:
            self._settings_reads_in_flight -= 1
        if not coord.runtime_active or read_generation != self.profile_read_generation:
            return False
        # Observe work queued on Settings even when its shared state is older.
        self.storm_guard_stuck_profile.note_settings(payload, now)
        if now < self._repair_profile_started:
            # Settings and Profile share guard-facing state. A Settings GET
            # already in flight cannot override a newer successful Repair read.
            return False
        # A delayed Settings response cannot restore an older locked reserve base.
        settings_read_is_latest = (
            request_sequence > self._latest_settings_profile_response
        )
        if not settings_read_is_latest:
            return (
                not self.settings_read_failed and not self.ai_reserve_schedule_locked()
            )
        if ev_generation == self.ev_preferences.generation and ev_generation % 2 == 0:
            self.ev_preferences.observe(payload)
        state._battery_settings_payload = cast(
            dict[str, object], coord.redact_battery_payload(payload)
        )
        self._latest_settings_profile_response = request_sequence
        self._reserve_settings_read_mono = (
            now
            if any(
                value is not None
                for value in extract_battery_settings_reserve_context(payload).values()
            )
            else -math.inf
        )
        self.settings_profile_readback_allowed = (
            profile_readback_allowed and not self._reserve_write_in_flight
        )
        self.apply_battery_settings_readback(payload, requested_mono=now)
        self.sync_cfg_settings_pending()
        success_ttl = self._battery_control_refresh_success_ttl_seconds(
            BATTERY_SETTINGS_CACHE_TTL
        )
        self.settings_read_failed = False
        state._battery_settings_cache_until = now + success_ttl
        self.health.note_endpoint_family_success(family, success_ttl_s=success_ttl)
        return True

    async def async_refresh_battery_schedules(self, *, force: bool = False) -> None:
        async with self._schedules_refresh_lock:
            if self.coordinator.runtime_active:
                await self._async_read_battery_schedules(force=force)

    @control_readback("battery_schedules")
    async def _async_read_battery_schedules(self, *, force: bool) -> None:
        coord = self.coordinator
        state = self.battery_state
        family = "battery_schedules"
        if not self.health.endpoint_family_should_run(family, force=force):
            return
        fetcher = getattr(coord.client, "battery_schedules", None)
        if not callable(fetcher):
            return
        try:
            with runtime_read_scope(lambda: coord.runtime_active):
                payload = await fetcher()
        except Exception as err:  # noqa: BLE001
            self.schedules_read_failed = True
            self.health.note_endpoint_family_failure(family, err)
            return
        families = [
            payload[key]
            for key in ("cfg", "dtg", "rbd")
            if isinstance(payload, dict) and key in payload
        ]
        if (
            not families
            or self._readback_error(payload)
            or any(
                not isinstance(family, dict) or schedule_details(family) is None
                for family in families
            )
        ):
            self.schedules_read_failed = True
            self.health.note_endpoint_family_failure(
                family, ValueError("Invalid battery schedules readback")
            )
            return
        redacted = coord.redact_battery_payload(payload)
        if isinstance(redacted, dict):
            state._battery_schedules_payload = redacted
        else:
            state._battery_schedules_payload = {"value": redacted}
        self.parse_battery_schedules_payload(payload)
        self.schedules_read_failed = False
        self.health.note_endpoint_family_success(
            family,
            success_ttl_s=0.0 if self._battery_control_state_settling() else None,
        )

    async def async_refresh_battery_site_settings(self, *, force: bool = False) -> None:
        async with self._site_settings_refresh_lock:
            if self.coordinator.runtime_active:
                await self._async_read_battery_site_settings(force=force)

    async def _async_read_battery_site_settings(self, *, force: bool) -> None:
        coord = self.coordinator
        state = self.battery_state
        now = time.monotonic()
        family = "battery_site_settings"
        if not force and state._battery_site_settings_cache_until:
            if now < state._battery_site_settings_cache_until:
                return
        if not self.health.endpoint_family_should_run(family, force=force):
            return
        fetcher = getattr(coord.client, "battery_site_settings", None)
        if not callable(fetcher):
            return
        sequence = next(self._site_settings_read_sequence)
        try:
            payload = await fetcher()
        except Exception as err:  # noqa: BLE001
            self.health.note_endpoint_family_failure(family, err)
            return
        if isinstance(payload, dict):
            nested = payload.get("data")
            data = nested if isinstance(nested, dict) else payload
            timezone = coerce_optional_text(data.get("timezone"))
            if timezone and await dt_util.async_get_time_zone(timezone) is None:
                data = {**data, "timezone": None}
                payload = (
                    {**payload, "data": data} if isinstance(nested, dict) else data
                )
        if not coord.runtime_active or not self._accept_battery_site_settings_read(
            sequence
        ):
            return
        redacted_payload = coord.redact_battery_payload(payload)
        if isinstance(redacted_payload, dict):
            state._battery_site_settings_payload = redacted_payload
        else:
            state._battery_site_settings_payload = {"value": redacted_payload}
        self.parse_battery_site_settings_payload(payload, settings_read_started=now)
        state._battery_site_settings_cache_until = now + BATTERY_SITE_SETTINGS_CACHE_TTL
        self.health.note_endpoint_family_success(family)

    async def async_refresh_grid_control_check(self, *, force: bool = False) -> bool:
        """Refresh grid-control eligibility and report whether fresh data was loaded."""

        coord = self.coordinator
        if not force:
            return False
        state = self.battery_state
        now = time.monotonic()
        family = "grid_control_check"
        if not self.health.endpoint_family_should_run(family, force=force):
            if state._grid_control_supported is not None and (
                coord._endpoint_family_state(family).cooldown_active
                and not coord._endpoint_family_can_use_stale(family)
            ):
                state._grid_control_supported = None
                state._grid_control_disable = None
                state._grid_control_active_download = None
                state._grid_control_sunlight_backup_system_check = None
                state._grid_control_grid_outage_check = None
                state._grid_control_user_initiated_toggle = None
            return False
        fetcher = getattr(coord.client, "grid_control_check", None)
        if not callable(fetcher):
            state._grid_control_supported = None
            state._grid_control_disable = None
            state._grid_control_active_download = None
            state._grid_control_sunlight_backup_system_check = None
            state._grid_control_grid_outage_check = None
            state._grid_control_user_initiated_toggle = None
            return False
        try:
            payload = await fetcher()
        except Exception as err:  # noqa: BLE001
            self.health.note_endpoint_family_failure(family, err)
            state._grid_control_check_failures = max(
                state._grid_control_check_failures + 1,
                coord._endpoint_family_state(family).consecutive_failures,
            )
            last_success = getattr(state, "_grid_control_check_last_success_mono", None)
            if (
                not isinstance(last_success, (int, float))
                or (now - float(last_success)) >= GRID_CONTROL_CHECK_STALE_AFTER_S
            ):
                state._grid_control_supported = None
                state._grid_control_disable = None
                state._grid_control_active_download = None
                state._grid_control_sunlight_backup_system_check = None
                state._grid_control_grid_outage_check = None
                state._grid_control_user_initiated_toggle = None
            state._grid_control_check_cache_until = now + 15.0
            return False
        redacted_payload = coord.redact_battery_payload(payload)
        if isinstance(redacted_payload, dict):
            state._grid_control_check_payload = redacted_payload
        else:
            state._grid_control_check_payload = {"value": redacted_payload}
        self.parse_grid_control_check_payload(payload)
        state._grid_control_check_failures = 0
        state._grid_control_check_last_success_mono = now
        state._grid_control_check_cache_until = now + GRID_CONTROL_CHECK_CACHE_TTL
        self.health.note_endpoint_family_success(family)
        return True

    @control_readback("grid_mode_status")
    async def async_refresh_grid_mode_status(self, *, force: bool = False) -> bool:
        """Return whether this call acquired and applied a fresh dedicated relay."""
        coord = self.coordinator
        state = self.battery_state
        now = time.monotonic()
        family = "grid_mode_status"
        if self._grid_mode_status_cached(now, force=force):
            return False
        if (
            not force
            and (live_status := self._grid_mode_live_status()) is not None
            and not self.control_readback_fast("grid_mode")
            and await live_status.async_wait_for_sample()
        ):
            now = time.monotonic()
            if self._grid_mode_status_cached(now, force=force):
                return False
        if not self.health.endpoint_family_should_run(family, force=force):
            if state._grid_mode_status_supported is not None and (
                coord._endpoint_family_state(family).cooldown_active
                and not coord._endpoint_family_can_use_stale(family)
            ):
                state._grid_mode_status_supported = None
                state._grid_mode_status = None
                state._grid_mode_status_raw = None
            return False
        envoy_serial = self.grid_envoy_serial()
        fetcher = getattr(coord.client, "site_livestream_payload", None)
        if envoy_serial is None or not callable(fetcher):
            state._grid_mode_status_supported = None
            state._grid_mode_status = None
            state._grid_mode_status_raw = None
            return False
        try:
            payload = await fetcher(envoy_serial)
        except Exception as err:  # noqa: BLE001
            self.health.note_endpoint_family_failure(family, err)
            state._grid_mode_status_failures = max(
                state._grid_mode_status_failures + 1,
                coord._endpoint_family_state(family).consecutive_failures,
            )
            last_success = getattr(state, "_grid_mode_status_last_success_mono", None)
            if (
                not isinstance(last_success, (int, float))
                or (now - float(last_success)) >= GRID_MODE_STATUS_STALE_AFTER_S
            ):
                state._grid_mode_status_supported = None
                state._grid_mode_status = None
                state._grid_mode_status_raw = None
            state._grid_mode_status_cache_until = now + 15.0
            return False
        redacted_payload = coord.redact_battery_payload(payload)
        if isinstance(redacted_payload, dict):
            state._grid_mode_status_payload = redacted_payload
        else:
            state._grid_mode_status_payload = {"value": redacted_payload}
        previous_status_supported = state._grid_mode_status_supported
        previous_status = state._grid_mode_status
        previous_status_raw = state._grid_mode_status_raw
        previous_last_success = state._grid_mode_status_last_success_mono
        if not self.parse_grid_mode_status_payload(payload):
            self.health.note_endpoint_family_failure(
                family,
                ValueError("Live grid relay payload did not include meters.gridRelay"),
            )
            state._grid_mode_status_failures = max(
                state._grid_mode_status_failures + 1,
                coord._endpoint_family_state(family).consecutive_failures,
            )
            if (
                isinstance(previous_last_success, (int, float))
                and (now - float(previous_last_success))
                < GRID_MODE_STATUS_STALE_AFTER_S
            ):
                state._grid_mode_status_supported = previous_status_supported
                state._grid_mode_status = previous_status
                state._grid_mode_status_raw = previous_status_raw
            state._grid_mode_status_cache_until = now + 15.0
            return False
        state._grid_mode_status_failures = 0
        state._grid_mode_status_last_success_mono = now
        state._grid_mode_status_cache_until = now + GRID_MODE_STATUS_CACHE_TTL
        self.health.note_endpoint_family_success(family)
        self._grid_mode_read_deferred = False
        if (live_status := self._grid_mode_live_status()) is not None:
            live_status.invalidate_grid_relay()
        return True

    async def async_refresh_grid_outage_context(self, *, force: bool = False) -> None:
        # Recheck the cache under the lock so warmup and polling share one read.
        async with self._outage_refresh_lock:
            if self.coordinator.runtime_active:
                await self._read_grid_outage_context(force=force)

    async def _read_grid_outage_context(self, *, force: bool) -> None:
        coord = self.coordinator
        state = self.battery_state
        now = time.monotonic()
        family = "grid_outage_context"
        if not force and state._grid_outage_context_cache_until:
            if now < state._grid_outage_context_cache_until:
                return
        if not self.health.endpoint_family_should_run(family, force=force):
            if state._grid_outage_context_supported is not None and (
                coord._endpoint_family_state(family).cooldown_active
                and not coord._endpoint_family_can_use_stale(family)
            ):
                state._grid_outage_context_supported = None
                state._grid_outage_is_grid_outage = None
                state._grid_outage_show_grid_connect = None
                state._grid_outage_has_battery = None
                state._grid_outage_is_sunlight_backup = None
            return
        fetcher = getattr(coord.client, "off_grid_due_to_grid_outage", None)
        if not callable(fetcher):
            state._grid_outage_context_supported = None
            state._grid_outage_is_grid_outage = None
            state._grid_outage_show_grid_connect = None
            state._grid_outage_has_battery = None
            state._grid_outage_is_sunlight_backup = None
            return
        try:
            payload = await fetcher()
        except Exception as err:  # noqa: BLE001
            self.health.note_endpoint_family_failure(family, err)
            state._grid_outage_context_failures = max(
                state._grid_outage_context_failures + 1,
                coord._endpoint_family_state(family).consecutive_failures,
            )
            last_success = getattr(
                state, "_grid_outage_context_last_success_mono", None
            )
            if (
                not isinstance(last_success, (int, float))
                or (now - float(last_success)) >= GRID_OUTAGE_CONTEXT_STALE_AFTER_S
            ):
                state._grid_outage_context_supported = None
                state._grid_outage_is_grid_outage = None
                state._grid_outage_show_grid_connect = None
                state._grid_outage_has_battery = None
                state._grid_outage_is_sunlight_backup = None
            state._grid_outage_context_cache_until = now + 15.0
            return
        redacted_payload = coord.redact_battery_payload(payload)
        if isinstance(redacted_payload, dict):
            state._grid_outage_context_payload = redacted_payload
        else:
            state._grid_outage_context_payload = {"value": redacted_payload}
        self.parse_grid_outage_context_payload(payload)
        state._grid_outage_context_failures = 0
        state._grid_outage_context_last_success_mono = now
        ttl = GRID_OUTAGE_FALLBACK_TTL
        relay_seen = state._grid_mode_status_last_success_mono
        if coord.grid_mode_status in {"on_grid", "off_grid"} and relay_seen is not None:
            remaining = relay_seen + GRID_MODE_STATUS_STALE_AFTER_S - now
            ttl = max(ttl, min(GRID_OUTAGE_CONTEXT_CACHE_TTL, remaining))
        state._grid_outage_context_cache_until = now + ttl
        self.health.note_endpoint_family_success(family, success_ttl_s=ttl)

    async def async_refresh_dry_contact_settings(self, *, force: bool = False) -> None:
        coord = self.coordinator
        state = self.battery_state
        now = time.monotonic()
        family = "dry_contact_settings"
        if not force and state._dry_contact_settings_cache_until:
            if now < state._dry_contact_settings_cache_until:
                return
        if not self.health.endpoint_family_should_run(family, force=force):
            if state._dry_contact_settings_supported is not None and (
                coord._endpoint_family_state(family).cooldown_active
                and not coord._endpoint_family_can_use_stale(family)
            ):
                state._dry_contact_settings_supported = None
            return
        fetcher = getattr(coord.client, "dry_contacts_settings", None)
        if not callable(fetcher):
            state._dry_contact_settings_supported = None
            return
        try:
            payload = await fetcher()
        except Exception as err:  # noqa: BLE001
            self.health.note_endpoint_family_failure(family, err)
            state._dry_contact_settings_failures = max(
                state._dry_contact_settings_failures + 1,
                coord._endpoint_family_state(family).consecutive_failures,
            )
            last_success = getattr(
                state, "_dry_contact_settings_last_success_mono", None
            )
            if (
                not isinstance(last_success, (int, float))
                or (now - float(last_success)) >= DRY_CONTACT_SETTINGS_STALE_AFTER_S
            ):
                state._dry_contact_settings_supported = None
            state._dry_contact_settings_cache_until = (
                now + DRY_CONTACT_SETTINGS_FAILURE_CACHE_TTL
            )
            return
        redacted_payload = coord.redact_battery_payload(payload)
        if isinstance(redacted_payload, dict):
            state._dry_contact_settings_payload = redacted_payload
        else:
            state._dry_contact_settings_payload = {"value": redacted_payload}
        self.parse_dry_contact_settings_payload(payload)
        state._dry_contact_settings_failures = 0
        state._dry_contact_settings_last_success_mono = now
        state._dry_contact_settings_cache_until = now + DRY_CONTACT_SETTINGS_CACHE_TTL
        self.health.note_endpoint_family_success(family)

    @staticmethod
    def normalize_storm_guard_state(value: object) -> str | None:
        if value is None:
            return None
        if isinstance(value, bool):
            return "enabled" if value else "disabled"
        if isinstance(value, (int, float)):
            return "enabled" if value != 0 else "disabled"
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized in ("enabled", "disabled"):
                return normalized
            if normalized in ("true", "1", "yes", "y", "on", "active"):
                return "enabled"
            if normalized in ("false", "0", "no", "n", "off"):
                return "disabled"
        return None

    def clear_storm_guard_pending(self) -> None:
        state = self.battery_state
        state._storm_guard_pending_state = None
        state._storm_guard_pending_expires_mono = None

    def set_storm_guard_pending(self, target_state: str) -> None:
        state = self.battery_state
        normalized = self.normalize_storm_guard_state(target_state)
        if normalized is None:
            self.clear_storm_guard_pending()
            return
        state._storm_guard_pending_state = normalized
        state._storm_guard_pending_expires_mono = (
            time.monotonic() + STORM_GUARD_PENDING_HOLD_S
        )

    def sync_storm_guard_pending(self, effective_state: str | None = None) -> None:
        state = self.battery_state
        pending_state = getattr(state, "_storm_guard_pending_state", None)
        if pending_state is None:
            return
        if effective_state is None:
            effective_state = self.normalize_storm_guard_state(
                getattr(state, "_storm_guard_state", None)
            )
        else:
            effective_state = self.normalize_storm_guard_state(effective_state)
        if effective_state == pending_state:
            self.clear_storm_guard_pending()
            return
        expires_at = getattr(state, "_storm_guard_pending_expires_mono", None)
        if expires_at is None:
            self.clear_storm_guard_pending()
            return
        if time.monotonic() >= float(expires_at):
            self.clear_storm_guard_pending()

    def parse_storm_guard_profile(
        self, payload: object
    ) -> tuple[str | None, bool | None]:
        if not isinstance(payload, dict):
            return None, None
        data = payload.get("data")
        if not isinstance(data, dict):
            data = payload
        state = self.normalize_storm_guard_state(data.get("stormGuardState"))
        evse = self._coerce_optional_bool(data.get("evseStormEnabled"))
        return state, evse

    def storm_alert_status_is_inactive(self, status: str | None) -> bool:
        if status is None:
            return False
        return status in STORM_ALERT_INACTIVE_STATUSES

    def storm_alert_is_active(self, alert: dict[str, object]) -> bool:
        coord = self.coordinator
        explicit_active = coord.coerce_optional_bool(alert.get("active"))
        if explicit_active is not None:
            return explicit_active
        status = coord.coerce_optional_text(alert.get("status"))
        if status:
            normalized_status = status.strip().lower().replace("_", "-")
            return not self.storm_alert_status_is_inactive(normalized_status)
        return True

    def parse_storm_alert(self, payload: object) -> bool | None:
        coord = self.coordinator
        state = self.battery_state
        if not isinstance(payload, dict):
            return None
        state._storm_alert_critical_override = coord.coerce_optional_bool(
            payload.get("criticalAlertsOverride")
        )
        alerts = payload.get("stormAlerts")
        normalized_alerts: list[dict[str, object]] = []
        derived_alert_active: bool | None = None
        if isinstance(alerts, list):
            derived_alert_active = False
            for alert in alerts:
                alert_active = False
                if isinstance(alert, dict):
                    normalized: dict[str, object] = {}
                    for key in (
                        "id",
                        "name",
                        "source",
                        "status",
                        "active",
                        "critical",
                        "type",
                        "severity",
                        "message",
                        "startTime",
                        "endTime",
                        "region",
                    ):
                        if key in alert and alert.get(key) is not None:
                            normalized[key] = alert.get(key)
                    if not normalized:
                        for key, value in alert.items():
                            if isinstance(value, (str, int, float, bool)):
                                normalized[str(key)] = value
                    if normalized:
                        normalized_alerts.append(normalized)
                    else:
                        normalized_alerts.append({"active": True})
                    alert_active = self.storm_alert_is_active(alert)
                elif alert is not None:
                    try:
                        normalized_alerts.append({"value": str(alert)})
                    except Exception:  # noqa: BLE001
                        normalized_alerts.append({"active": True})
                    alert_active = True
                if alert_active:
                    derived_alert_active = True
        state._storm_alerts = normalized_alerts
        critical_active = coord.coerce_optional_bool(payload.get("criticalAlertActive"))
        if derived_alert_active is None:
            return critical_active
        if critical_active is None:
            return derived_alert_active
        return critical_active or derived_alert_active

    async def async_refresh_storm_guard_profile(
        self, *, force: bool = False, repair: bool = False
    ) -> bool:
        async def read_profile(force: bool) -> bool:
            readback = self._system_profile_readback
            refreshed = await self._async_read_storm_guard_profile(force, repair=repair)
            if (
                refreshed
                and not repair
                and readback is not None
                and not readback.first_read.done()
            ):
                payload = self.battery_settings_data(
                    self.battery_state._battery_profile_payload
                )
                profile = self.battery_profile_readback_key(
                    (payload or {}).get("profile")
                )
                readback.first_read.set_result(
                    profile is not None
                    and profile == readback.baseline.configured
                    and profile != readback.update.requested.get("profile_key")
                )
            return refreshed

        return await self._async_read_profile_source(
            "storm_guard",
            read_profile,
            force=force,
            repair=repair,
        )

    @property
    def system_profile_waits_for_profile_readback(self) -> bool:
        """Require configured Profile feedback for an accepted mode write."""
        readback = self._system_profile_readback
        if readback is None:
            return False
        controls = self.coordinator.control_updates
        key = ("system_profile", None)
        return (
            controls.updates.get(key) is readback.update
            and controls.held_by.get(key, readback.update) is readback.update
            and readback.update.status in {"pending", "unconfirmed"}
        )

    @property
    def confirmed_system_profile(self) -> str | None:
        """Return the recently confirmed configured mode while live data catches up."""
        displayed = self._system_profile_display_override
        if (
            displayed is not None
            and displayed.profile == self.battery_state._battery_profile
        ):
            return displayed.profile
        return None

    def _remember_confirmed_system_profile(
        self, readback: _SystemProfileReadback, profile: str, *, live_caught_up: bool
    ) -> None:
        self._system_profile_display_override = _ConfirmedSystemProfile(
            profile,
            readback.baseline,
            readback.dispatched_at_ms,
            live_caught_up,
        )

    def _system_profile_baseline(self) -> _SystemProfileBaseline:
        configured = self.battery_state._battery_profile
        return _SystemProfileBaseline(
            configured,
            self._latest_explicit_live_system_profile or configured,
            self._latest_device_profile_modes.copy(),
            {
                device: report[0]
                for device, report in self._latest_system_profile_reports.items()
            },
        )

    @asynccontextmanager
    async def repair_profile_context(self) -> AsyncIterator[None]:
        """Keep the candidate write context local to the current paired read."""
        self._repair_profile_stage = _RepairProfileStage()
        try:
            yield
        finally:
            self._repair_profile_stage = None

    def settings_allow_idle_profile(self, started: float) -> bool:
        """Check whether Settings supplied a newer conflicting task flag."""
        return not self.settings_read_failed and (
            started >= self._settings_system_task_started
            or self._settings_system_task is False
        )

    def confirm_repair_profile_idle(self) -> bool:
        """Apply the verified Profile write context and idle state together."""
        stage = self._repair_profile_stage
        assert stage is not None and stage.read is not None
        started, generation, payload = stage.read
        if (
            generation != self.battery_state._battery_profile_read_generation
            or started < self._settings_system_task_started
        ):
            return False
        self.coordinator.client.remember_battery_profile_write_context(payload)
        self.battery_state._battery_system_task = False
        self._observe_reserve_system_task(False, started)
        self._repair_profile_started = started
        return True

    @control_readback("storm_guard")
    async def _async_read_storm_guard_profile(
        self, force: bool, *, repair: bool
    ) -> bool:
        coord = self.coordinator
        state = self.battery_state
        now = time.monotonic()
        family = "storm_guard"
        if self._profile_source_cached(
            "storm_guard", state._storm_guard_cache_until, now, force=force
        ):
            return False
        if not self.health.endpoint_family_should_run(family, force=force):
            return False
        try:
            locale = getattr(coord.hass.config, "language", None)
        except Exception:  # noqa: BLE001
            locale = None
        fetcher = getattr(coord.client, "storm_guard_profile", None)
        if not callable(fetcher):
            return False
        self._reserve_reads_due.discard(family)
        read_generation = getattr(state, "_battery_profile_read_generation", 0)
        try:
            if repair:
                payload = await fetcher(locale=locale, remember_write_context=False)
            else:
                payload = await fetcher(locale=locale)
        except EnlightenReadSuperseded:
            return False
        except Exception as err:  # noqa: BLE001
            self.storm_guard_stuck_profile.note_profile(None, now)
            self.health.note_endpoint_family_failure(family, err)
            return False
        if read_generation != getattr(state, "_battery_profile_read_generation", 0):
            return False
        if repair and now < self._settings_system_task_started:
            # A newer Settings read has already supplied guard-facing state.
            return False
        redacted_payload = coord.redact_battery_payload(payload)
        if isinstance(redacted_payload, dict):
            state._battery_profile_payload = redacted_payload
        else:
            state._battery_profile_payload = {"value": redacted_payload}
        system_task = self.storm_guard_stuck_profile.note_profile(payload, now)
        if repair and system_task is None:
            # An inconclusive manual read cannot replace the write guard.
            return False
        # Busy evidence can apply immediately. Idle evidence needs agreement
        # with the live status before a Repair can release the write guard.
        self.parse_battery_profile_payload(
            payload,
            apply_system_task=not repair or system_task is True,
            profile_read_started=now,
        )
        storm_state, evse = self.parse_storm_guard_profile(payload)
        if storm_state is not None:
            state._storm_guard_state = storm_state
        self.sync_storm_guard_pending(storm_state)
        if evse is not None:
            state._storm_evse_enabled = evse
        # A reserve sample received during a PUT was held back. If the PUT
        # fails, the next normal poll can collect usable feedback.
        success_ttl = (
            0.0
            if self._reserve_write_in_flight
            else self._idle_profile_ttl(STORM_GUARD_CACHE_TTL)
        )
        state._storm_guard_cache_until = now + success_ttl
        self.health.note_endpoint_family_success(family, success_ttl_s=success_ttl)
        if repair:
            if system_task is True:
                self._repair_profile_started = now
            elif self._repair_profile_stage is not None:
                self._repair_profile_stage.read = (now, read_generation, payload)
        return True

    async def async_refresh_storm_alert(
        self,
        *,
        force: bool = False,
        raise_on_error: bool = False,
    ) -> None:
        coord = self.coordinator
        state = self.battery_state
        now = time.monotonic()
        family = "storm_alert"
        if not force and state._storm_alert_cache_until:
            if now < state._storm_alert_cache_until:
                return
        if not self.health.endpoint_family_should_run(family, force=force):
            return
        fetcher = getattr(coord.client, "storm_guard_alert", None)
        if not callable(fetcher):
            return
        runtime = getattr(coord, "control_updates", None)
        tokens = runtime.read_tokens() if runtime else {}
        try:
            payload = await fetcher()
        except Exception as err:  # noqa: BLE001
            self.storm_guard_stuck_profile.note_alert(None, now)
            self.health.note_endpoint_family_failure(family, err)
            if raise_on_error:
                raise
            return
        self.storm_guard_stuck_profile.note_alert(payload, now)
        active = self.parse_storm_alert(payload)
        if (
            active is not None
            and isinstance(payload, dict)
            and isinstance(payload.get("stormAlerts"), list)
        ):
            self.storm_alert_reads += 1
        if active is not None:
            state._storm_alert_active = active
            if runtime:
                runtime.observe(
                    "storm_alert_opt_out", None, {"active_alerts": active}, tokens
                )
        if (
            runtime
            and isinstance(payload, dict)
            and isinstance(payload.get("stormAlerts"), list)
        ):
            runtime.observe(
                "storm_alert_opt_in",
                None,
                {"opted_in_alerts": self.storm_alert_opt_in_confirmed_count()},
                tokens,
            )
        state._storm_alert_cache_until = now + STORM_ALERT_CACHE_TTL
        self.health.note_endpoint_family_success(family)

    @tracked_control("battery_reserve", arguments=("reserve",), group="battery_profile")
    async def async_set_battery_reserve(self, reserve: int) -> None:
        coord = self.coordinator
        profile = self.confirmed_system_profile or current_control_value(
            coord, "system_profile", "profile_key", coord.battery_selected_profile
        )
        if not profile:
            self._raise_validation(
                "battery_profile_unavailable",
                message="Battery profile is unavailable.",
            )
        assert profile is not None
        if profile == "backup_only":
            self._raise_validation(
                "full_backup_reserve_fixed",
                message="Full Backup reserve is fixed at 100%.",
            )
        self._assert_battery_profile_feature_writable(
            "Battery reserve is unavailable.",
            unavailable_key="battery_reserve_unavailable",
        )
        if not coord.battery_reserve_editable:
            self._raise_validation(
                "battery_reserve_unavailable",
                message="Battery reserve is unavailable.",
            )
        normalized = self.normalize_battery_reserve_for_profile(
            profile, reserve, for_reserve_edit=True
        )
        runtime = getattr(coord, "control_updates", None)
        if runtime:
            runtime.set_requested(
                "battery_reserve", {"reserve": normalized, "profile_ready": True}
            )
            # Seed the reserve-owned companion with the accepted configured
            # mode, even if the preceding legacy hold saw a partial read.
            self.reserve_companion_profile_at_submission = (
                self.battery_state._battery_profile
            )
        await self.async_apply_battery_reserve_only(
            profile=profile,
            reserve=normalized,
            update=(
                runtime.updates.get(("battery_reserve", None))
                if runtime and coord.runtime_active
                else None
            ),
        )

    @tracked_control(
        "savings_use_battery_after_peak",
        arguments=("enabled",),
        group="battery_profile",
    )
    async def async_set_savings_use_battery_after_peak(self, enabled: bool) -> None:
        coord = self.coordinator
        profile = self.confirmed_system_profile or current_control_value(
            coord, "system_profile", "profile_key", coord.battery_selected_profile
        )
        if profile != "cost_savings":
            self._raise_validation(
                "savings_profile_required",
                message="Savings profile must be active.",
            )
        self._assert_battery_profile_feature_writable(
            "Savings profile settings are unavailable.",
            unavailable_key="savings_profile_settings_unavailable",
        )
        if not coord.savings_use_battery_switch_available:
            self._raise_validation(
                "savings_profile_settings_unavailable",
                message="Savings profile settings are unavailable.",
            )
        # A subtype write also sends the reserve. Read the displayed value
        # after revalidation so newer Settings feedback wins over cached Profile.
        await self._async_prepare_edit_source(
            "storm_guard",
            self._profile_read_locks["storm_guard"],
            lambda: self._async_read_storm_guard_profile(True, repair=False),
        )
        reserve = current_control_value(
            coord,
            "battery_reserve",
            "reserve",
            coord.battery_selected_backup_percentage,
        )
        if reserve is None:
            reserve = self.target_reserve_for_profile("cost_savings")
        if coord.endpoint_family_last_success_mono("storm_guard") is not None:
            data = (
                self.battery_settings_data(self.battery_state._battery_profile_payload)
                or {}
            )
            raw = data.get("batteryBackupPercentage")
            reported = self.battery_reserve_readback(data, from_profile=True)
            if (
                self._configured_profile_key(data.get("profile")) != profile
                or (
                    raw is not None
                    and (reported is None or reported != coerce_optional_int(raw))
                )
                or self.normalize_battery_reserve_for_profile("cost_savings", reserve)
                != reserve
            ):
                self._raise_validation(
                    "savings_profile_settings_unavailable",
                    message="Savings profile settings are unavailable.",
                )
        sub_type = SAVINGS_OPERATION_MODE_SUBTYPE if enabled else None
        await self.async_apply_battery_profile(
            profile="cost_savings",
            reserve=reserve,
            sub_type=sub_type,
        )

    def _assert_system_profile_selection_writable(self, profile: str) -> None:
        if profile not in self.coordinator.battery_profile_option_keys:
            self._raise_validation(
                "battery_profile_unsupported",
                message="Selected battery profile is not supported.",
            )
        self._assert_battery_profile_feature_writable(
            "Battery profile is unavailable.",
            unavailable_key="battery_profile_unavailable",
        )

    @tracked_control(
        "system_profile", arguments=("profile_key",), group="battery_profile"
    )
    async def async_set_system_profile(self, profile_key: str) -> None:
        profile = self.normalize_battery_profile_key(profile_key)
        if not profile:
            self._raise_validation(
                "battery_profile_unavailable",
                message="Battery profile is unavailable.",
            )
        assert profile is not None
        self._assert_system_profile_selection_writable(profile)
        reserve = self.target_reserve_for_profile(profile)
        sub_type = self.target_operation_mode_sub_type(profile)
        if await self.async_recover_split_battery_profile(
            profile=profile, reserve=reserve
        ):
            return
        await self.async_apply_battery_profile(
            profile=profile,
            reserve=reserve,
            sub_type=sub_type,
            require_exact_pending_match=False,
            track_system_profile_request=True,
        )

    @tracked_control(
        "system_profile", arguments=("profile_key",), group="battery_profile"
    )
    async def async_retry_mismatched_profile(
        self, *, profile_key: str, reserve: int, sub_type: str | None, identity: str
    ) -> None:
        self.profile_mismatch.require_current(identity)
        if self.coordinator.storm_alert_active is not False:
            self._raise_validation(
                "control_change_pending",
                message="Check Storm Alerts before retrying the profile.",
            )
        if profile_key not in self.coordinator.battery_profile_option_keys:
            self._raise_validation(
                "battery_profile_unsupported",
                message="Selected battery profile is not supported.",
            )
        self._assert_battery_profile_feature_writable(
            "Battery profile is unavailable.",
            unavailable_key="battery_profile_unavailable",
        )
        await self.async_apply_battery_profile(
            profile=profile_key,
            reserve=reserve,
            sub_type=sub_type,
            require_exact_pending_match=False,
            expected_mismatch=identity,
        )

    async def async_cancel_pending_profile_change(
        self, *, expected_requested_at: datetime | None = None
    ) -> None:
        coord = self.coordinator
        state = self.battery_state
        if not coord.battery_profile_pending:
            self.clear_battery_pending()
            self.clear_battery_optimistic_profile()
            runtime = getattr(coord, "control_updates", None)
            if runtime:
                runtime.cancel_group("battery_profile")
            return
        await self.async_assert_battery_profile_write_allowed()
        async with state._battery_profile_write_lock:
            if expected_requested_at is not None and (
                not coord.runtime_active
                or state._battery_pending_requested_at != expected_requested_at
            ):
                self._raise_validation(
                    "control_change_pending",
                    message="The pending battery profile request changed. Reopen the repair.",
                )
            state._battery_profile_last_write_mono = time.monotonic()
            try:
                await coord.client.cancel_battery_profile_update()
            except aiohttp.ClientResponseError as err:
                if not self._is_already_processed_profile_cancel_error(err):
                    raise
                _LOGGER.debug(
                    "Ignoring already-processed battery profile cancel on site %s",
                    redact_site_id(coord.site_id),
                )
        self.clear_battery_pending()
        self.clear_battery_optimistic_profile()
        runtime = getattr(coord, "control_updates", None)
        if runtime:
            runtime.cancel_group("battery_profile")
        state._storm_guard_cache_until = None
        coord.kick_fast(FAST_TOGGLE_POLL_HOLD_S)
        await coord.async_request_refresh()

    @tracked_control(
        "charge_from_grid", arguments=("enabled",), group="battery_settings"
    )
    async def async_set_charge_from_grid(self, enabled: bool) -> None:
        coord = self.coordinator
        self._assert_battery_settings_feature_writable(
            "Charge from grid setting is unavailable.",
            unavailable_key="charge_from_grid_unavailable",
        )
        if (
            self.ai_optimisation_blocks_writes
            or not coord.charge_from_grid_control_available
        ):
            self._raise_validation(
                "charge_from_grid_unavailable",
                message="Charge from grid setting is unavailable.",
            )
        payload: dict[str, object] = {"chargeFromGrid": bool(enabled)}
        if enabled:
            await self.async_assert_battery_settings_write_allowed()
            self.assert_ai_managed_settings_writable()
            await self._async_accept_charge_from_grid_disclaimer()
            payload["acceptedItcDisclaimer"] = True
        await self._async_validate_cfg_schedule_commit()
        await self.async_apply_battery_settings(
            payload, grid_switch=True, request_refresh=False
        )

        for attempt in range(4):
            await self.async_refresh_battery_settings(force=True)
            if coord.battery_charge_from_grid_enabled is enabled:
                self.clear_battery_settings_write_pending()
                return
            if attempt < 3:
                await asyncio.sleep(0.75)

        self._raise_validation(
            "charge_from_grid_toggle_not_applied",
            message="Charge from grid toggle was not applied by Enphase.",
        )

    @tracked_control("power_match", arguments=("enabled",), group="battery_settings")
    async def async_set_power_match(self, enabled: bool) -> None:
        coord = self.coordinator
        state = self.battery_state
        refreshed = await self.async_refresh_battery_settings(force=True)
        if not refreshed:
            self._raise_validation(
                "power_match_unavailable",
                message="PowerMatch setting is unavailable.",
            )
        self._assert_battery_settings_feature_writable(
            "PowerMatch setting is unavailable.",
            unavailable_key="power_match_unavailable",
        )
        if not coord.power_match_control_available:
            self._raise_validation(
                "power_match_unavailable",
                message="PowerMatch setting is unavailable.",
            )
        await self.async_assert_battery_settings_write_allowed()
        target = bool(enabled)
        if coord.battery_power_match_enabled is target:
            coord.publish_runtime_state_update("power_match")
            return
        previous_control = state._battery_power_match_control

        payload: dict[str, object] = {"powerMatch": target}
        await self.async_apply_battery_settings_compat(
            payload,
            strip_devices=True,
            partial_payload_only=True,
        )

        confirmed, authoritative_refresh_observed = (
            await self._async_confirm_power_match(target)
        )
        if confirmed:
            self.clear_battery_settings_write_pending()
            coord.publish_runtime_state_update("power_match")
            return

        if not authoritative_refresh_observed:
            state._battery_power_match_control = previous_control
        self.clear_battery_settings_write_pending()
        coord.publish_runtime_state_update("power_match")
        self._raise_validation(
            "power_match_toggle_not_applied",
            message="PowerMatch toggle was not applied by Enphase.",
        )

    async def _async_confirm_power_match(self, target: bool) -> tuple[bool, bool]:
        """Confirm a PowerMatch write and report whether any read succeeded."""

        coord = self.coordinator
        authoritative_refresh_observed = False
        for attempt in range(4):
            refreshed = await self.async_refresh_battery_settings(force=True)
            authoritative_refresh_observed |= refreshed
            if (
                refreshed
                and coord.power_match_control_available
                and coord.battery_power_match_enabled is target
            ):
                return True, True
            if attempt < 3:
                await asyncio.sleep(0.75)
        return False, authoritative_refresh_observed

    @tracked_control("cfg_schedule", arguments=("enabled",), group="battery_settings")
    async def async_set_charge_from_grid_schedule_enabled(self, enabled: bool) -> None:
        coord = self.coordinator
        await self._async_assert_schedule_feature_writable()
        if (
            self.ai_optimisation_blocks_writes
            or not coord.charge_from_grid_force_schedule_supported
        ):
            self._raise_validation(
                "charge_from_grid_schedule_unavailable",
                message="Charge from grid schedule is unavailable.",
            )
        start, end = self.current_charge_from_grid_schedule_window()
        if start == end:
            self._raise_validation(
                "charge_from_grid_schedule_times_different",
                message=(
                    "Charge-from-grid schedule start and end times must be different."
                ),
            )
        charge_from_grid_enabled = coord.battery_charge_from_grid_enabled is True
        payload: dict[str, object] = {
            "chargeFromGrid": True if enabled else charge_from_grid_enabled,
            "chargeFromGridScheduleEnabled": bool(enabled),
            "chargeBeginTime": start,
            "chargeEndTime": end,
            "acceptedItcDisclaimer": self.battery_itc_disclaimer_value(),
        }
        cfg_control = coord.battery_cfg_control
        if isinstance(cfg_control, dict):
            cfg_payload: dict[str, object] = {}
            field_map = {
                "show": "show",
                "enabled": "enabled",
                "locked": "locked",
                "show_day_schedule": "showDaySchedule",
                "schedule_supported": "scheduleSupported",
                "force_schedule_supported": "forceScheduleSupported",
            }
            for source_key, target_key in field_map.items():
                value = cfg_control.get(source_key)
                if value is not None:
                    cfg_payload[target_key] = value
            cfg_payload["forceScheduleOpted"] = bool(enabled)
            payload["cfgControl"] = cfg_payload

        async def _verify() -> bool:
            for attempt in range(4):
                await self.async_refresh_battery_settings(force=True)
                if coord.battery_charge_from_grid_schedule_enabled is enabled and (
                    not enabled or coord.battery_charge_from_grid_enabled is True
                ):
                    self.clear_battery_settings_write_pending()
                    # Only the schedules response confirms Envoy synchronization.
                    if coord.control_updates is not None:
                        await self.async_refresh_battery_schedules()
                    return True
                if attempt < 3:
                    await asyncio.sleep(0.75)
            return False

        await self.async_apply_battery_settings(
            payload, grid_switch=True, request_refresh=False
        )
        if await _verify():
            return

        await self.async_apply_battery_settings_compat(
            payload,
            schedule_type="cfg",
            include_source=False,
            merged_payload=True,
            strip_devices=True,
            grid_switch=True,
        )
        if await _verify():
            return

        self._raise_validation(
            "charge_from_grid_schedule_toggle_not_applied",
            message="Charge-from-grid schedule toggle was not applied by Enphase.",
        )

    @tracked_control(
        "cfg_schedule", arguments=("start", "end"), group="battery_settings"
    )
    async def async_set_charge_from_grid_schedule_time(
        self,
        *,
        start: dt_time | None = None,
        end: dt_time | None = None,
    ) -> None:
        coord = self.coordinator
        state = self.battery_state
        await self._async_assert_schedule_feature_writable()
        self.assert_ai_managed_settings_writable()
        if not coord.charge_from_grid_schedule_supported:
            self._raise_validation(
                "charge_from_grid_schedule_unavailable",
                message="Charge from grid schedule is unavailable.",
            )
        if coord.battery_charge_from_grid_enabled is not True:
            self._raise_validation(
                "charge_from_grid_required",
                message="Charge from grid must be enabled first.",
            )
        if coord.battery_cfg_schedule_pending:
            self._raise_validation(
                "schedule_change_pending",
                message="A schedule change is pending Envoy sync. Please wait.",
            )
        current_start, current_end = self.current_charge_from_grid_schedule_window()
        next_start = (
            coord.time_to_minutes_of_day(start) if start is not None else current_start
        )
        next_end = coord.time_to_minutes_of_day(end) if end is not None else current_end
        if next_start is None or next_end is None:
            self._raise_validation(
                "charge_from_grid_schedule_time_invalid",
                message="Charge-from-grid schedule time is invalid.",
            )
        assert next_start is not None and next_end is not None
        if next_start == next_end:
            self._raise_validation(
                "charge_from_grid_schedule_times_different",
                message=(
                    "Charge-from-grid schedule start and end times must be different."
                ),
            )

        schedule_id = getattr(coord, "_battery_cfg_schedule_id", None)
        if schedule_id and hasattr(coord.client, "update_battery_schedule"):
            await self.async_assert_battery_settings_write_allowed()
            async with state._battery_settings_write_lock:
                state._battery_settings_last_write_mono = time.monotonic()
                start_hhmm = f"{next_start // 60:02d}:{next_start % 60:02d}"
                end_hhmm = f"{next_end // 60:02d}:{next_end % 60:02d}"
                limit = getattr(coord, "_battery_cfg_schedule_limit", None)
                if limit is None:
                    limit = 100
                days = getattr(coord, "_battery_cfg_schedule_days", None) or [
                    1,
                    2,
                    3,
                    4,
                    5,
                    6,
                    7,
                ]
                tz = self._schedule_family_timezone("cfg")
                await self.async_update_battery_schedule(
                    schedule_id,
                    start_time=start_hhmm,
                    end_time=end_hhmm,
                    limit=limit,
                    days=days,
                    timezone=tz,
                )
            state._battery_charge_begin_time = next_start
            state._battery_charge_end_time = next_end
            state._battery_settings_cache_until = None
            coord.kick_fast(FAST_TOGGLE_POLL_HOLD_S)
            await coord.async_request_refresh()
            return

        if (
            hasattr(coord.client, "create_battery_schedule")
            and getattr(coord, "_battery_schedules_payload", None) is not None
        ):
            await self.async_assert_battery_settings_write_allowed()
            async with state._battery_settings_write_lock:
                state._battery_settings_last_write_mono = time.monotonic()
                start_hhmm = f"{next_start // 60:02d}:{next_start % 60:02d}"
                end_hhmm = f"{next_end // 60:02d}:{next_end % 60:02d}"
                days = [1, 2, 3, 4, 5, 6, 7]
                tz = self._schedule_family_timezone("cfg")
                _LOGGER.info(
                    "Creating new CFG schedule: %s-%s limit=100 tz=%s",
                    start_hhmm,
                    end_hhmm,
                    tz,
                )
                self._raise_schedule_overlap_validation_error(
                    start_time=start_hhmm,
                    end_time=end_hhmm,
                    days=days,
                )
                await self.async_create_battery_schedule(
                    schedule_type="CFG",
                    start_time=start_hhmm,
                    end_time=end_hhmm,
                    limit=100,
                    days=days,
                    timezone=tz,
                    is_enabled=bool(
                        getattr(
                            coord, "_battery_charge_from_grid_schedule_enabled", None
                        )
                    ),
                )
            state._battery_charge_begin_time = next_start
            state._battery_charge_end_time = next_end
            state._battery_cfg_schedule_id = None
            state._battery_settings_cache_until = None
            coord.kick_fast(FAST_TOGGLE_POLL_HOLD_S)
            await coord.async_request_refresh()
            return

        payload: dict[str, object] = {
            "chargeFromGrid": True,
            "chargeFromGridScheduleEnabled": bool(
                getattr(coord, "_battery_charge_from_grid_schedule_enabled", None)
            ),
            "chargeBeginTime": next_start,
            "chargeEndTime": next_end,
            "acceptedItcDisclaimer": self.battery_itc_disclaimer_value(),
        }
        await self.async_apply_battery_settings(payload, grid_switch=True)

    @tracked_control("cfg_schedule", arguments=("limit",), group="battery_settings")
    async def async_set_cfg_schedule_limit(self, limit: int) -> None:
        coord = self.coordinator
        state = self.battery_state
        await self._async_assert_schedule_feature_writable()
        if coord.battery_cfg_control_force_schedule_supported is False:
            self._raise_validation(
                "charge_from_grid_schedule_unavailable",
                message="Charge from grid schedule is unavailable.",
            )
        if not hasattr(coord.client, "update_battery_schedule"):
            self._raise_validation(
                "schedule_api_unavailable",
                message="Schedule API not available on this client version.",
            )
        if coord.battery_cfg_schedule_pending:
            self._raise_validation(
                "schedule_change_pending",
                message="A schedule change is pending Envoy sync. Please wait.",
            )
        if (
            getattr(coord, "_battery_cfg_schedule_id", None) is None
            or getattr(coord, "_battery_cfg_schedule_limit", None) is None
            or getattr(coord, "_battery_charge_begin_time", None) is None
            or getattr(coord, "_battery_charge_end_time", None) is None
        ):
            self._raise_validation(
                "charge_from_grid_schedule_missing",
                message="No existing charge-from-grid schedule is available.",
            )
        await self.async_assert_battery_settings_write_allowed()
        async with state._battery_settings_write_lock:
            state._battery_settings_last_write_mono = time.monotonic()
            current_start, current_end = self.current_charge_from_grid_schedule_window()
            assert current_start is not None and current_end is not None
            start_hhmm = f"{current_start // 60:02d}:{current_start % 60:02d}"
            end_hhmm = f"{current_end // 60:02d}:{current_end % 60:02d}"
            days = getattr(coord, "_battery_cfg_schedule_days", None) or [
                1,
                2,
                3,
                4,
                5,
                6,
                7,
            ]
            tz = self._schedule_family_timezone("cfg")
            schedule_id = cast(str, getattr(coord, "_battery_cfg_schedule_id", None))
            await self.async_update_battery_schedule(
                schedule_id,
                start_time=start_hhmm,
                end_time=end_hhmm,
                limit=limit,
                days=days,
                timezone=tz,
            )
        state._battery_cfg_schedule_limit = limit
        state._battery_settings_cache_until = None
        coord.kick_fast(FAST_TOGGLE_POLL_HOLD_S)
        await coord.async_request_refresh()

    def _schedule_supported_property_name(self, schedule_type: str) -> str:
        names = {
            "cfg": "charge_from_grid_schedule_supported",
            "dtg": "discharge_to_grid_schedule_supported",
            "rbd": "restrict_battery_discharge_schedule_supported",
        }
        return names[str(schedule_type).lower()]

    def _schedule_pending_property_name(self, schedule_type: str) -> str:
        names = {
            "cfg": "battery_cfg_schedule_pending",
            "dtg": "battery_dtg_schedule_pending",
            "rbd": "battery_rbd_schedule_pending",
        }
        return names[str(schedule_type).lower()]

    def _schedule_control_enabled_value(self, schedule_type: str) -> bool | None:
        normalized = str(schedule_type).lower()
        coord = self.coordinator
        if normalized == "dtg":
            return coord.battery_dtg_control_enabled
        if normalized == "rbd":
            return coord.battery_rbd_control_enabled
        return cast(
            bool | None,
            getattr(coord, self._battery_schedule_enabled_attr(schedule_type), None),
        )

    def _schedule_family_toggle_validation_details(
        self,
        schedule_type: str,
        *,
        enabled: bool,
        schedule_id: object | None,
        current_start: int | None,
        current_end: int | None,
    ) -> tuple[str, dict[str, object], str]:
        normalized = str(schedule_type).lower()
        coord = self.coordinator
        placeholders = self._schedule_label_placeholders(schedule_type)

        if normalized == "rbd" and enabled:
            if schedule_id is None or current_start is None or current_end is None:
                return (
                    "schedule_toggle_create_before_enable",
                    {"schedule_label": "restrict battery discharge schedule"},
                    "Create a restrict battery discharge schedule in the IQ Battery "
                    "scheduler before enabling it.",
                )
            if coord.battery_rbd_control is None:
                return (
                    "schedule_not_exposed",
                    {"schedule_label": "Restrict battery discharge"},
                    "Restrict battery discharge is not currently exposed by Enphase "
                    "for this site. Wait for the schedule sync to complete, then "
                    "refresh and try again.",
                )

        if normalized == "dtg" and enabled and coord.battery_dtg_control is None:
            return (
                "schedule_not_exposed",
                {"schedule_label": "Discharge to grid"},
                "Discharge to grid is not currently exposed by Enphase for this "
                "site. Wait for the schedule sync to complete, then refresh and "
                "try again.",
            )

        return (
            "schedule_toggle_not_applied",
            placeholders,
            (f"{placeholders['schedule_label']} toggle was not applied by " "Enphase."),
        )

    def _schedule_family_toggle_validation_error(
        self,
        schedule_type: str,
        *,
        enabled: bool,
        schedule_id: object | None,
        current_start: int | None,
        current_end: int | None,
    ) -> str:
        """Backward-compatible message helper used by tests."""

        _key, _placeholders, message = self._schedule_family_toggle_validation_details(
            schedule_type,
            enabled=enabled,
            schedule_id=schedule_id,
            current_start=current_start,
            current_end=current_end,
        )
        return message

    def _schedule_family_toggle_effective_state(
        self, schedule_type: str
    ) -> bool | None:
        normalized = str(schedule_type).lower()
        state = self.battery_state
        schedule_enabled = getattr(
            state,
            self._battery_schedule_enabled_attr(schedule_type),
            None,
        )
        schedule_id = getattr(
            state, self._battery_schedule_id_attr(schedule_type), None
        )
        effective_enabled = self._schedule_control_enabled_value(schedule_type)
        if effective_enabled is False or schedule_enabled is False:
            return False
        if effective_enabled is not None:
            return effective_enabled
        toggle_target = getattr(
            state,
            self._schedule_toggle_target_attr(schedule_type),
            None,
        )
        if normalized in {"dtg", "rbd"} and toggle_target is not None:
            return cast(bool, toggle_target)

        if normalized in {"dtg", "rbd"} and schedule_id is not None:
            if schedule_enabled is not None:
                return cast(bool, schedule_enabled)

        if schedule_enabled is not None:
            return cast(bool, schedule_enabled)

        if schedule_id is not None:
            return None

        schedule_status = getattr(
            state, self._battery_schedule_status_attr(schedule_type), None
        )
        if (
            normalized in {"dtg", "rbd"}
            and isinstance(schedule_status, str)
            and schedule_status.strip()
        ):
            return False

        return None

    async def _async_verify_schedule_family_toggle_applied(
        self,
        schedule_type: str,
        *,
        enabled: bool,
    ) -> None:
        normalized = str(schedule_type).lower()
        state = self.battery_state
        attempts = 4 if normalized in {"dtg", "rbd"} else 1
        effective_enabled: bool | None = None

        for attempt in range(attempts):
            await self.async_refresh_battery_settings(force=True)
            if normalized in {"dtg", "rbd"}:
                await self.async_refresh_battery_schedules(force=True)

            effective_enabled = self._schedule_family_toggle_effective_state(
                schedule_type
            )
            control_enabled = self._schedule_control_enabled_value(schedule_type)
            schedule_enabled = getattr(
                state, self._battery_schedule_enabled_attr(schedule_type), None
            )
            if enabled:
                if schedule_enabled is True or control_enabled is True:
                    return
            elif schedule_enabled is False or control_enabled is False:
                return

            if attempt + 1 < attempts:
                await asyncio.sleep(0.75)

        state = self.battery_state
        if normalized in {"dtg", "rbd"}:
            _LOGGER.debug(
                "Schedule family toggle verification mismatch for %s on site %s "
                "(requested=%s effective=%s schedule_enabled=%s control=%s "
                "schedule_id=%s schedule_status=%s)",
                normalized,
                redact_site_id(self.coordinator.site_id),
                enabled,
                effective_enabled,
                getattr(
                    state, self._battery_schedule_enabled_attr(schedule_type), None
                ),
                (
                    self.coordinator.battery_dtg_control
                    if normalized == "dtg"
                    else self.coordinator.battery_rbd_control
                ),
                getattr(state, self._battery_schedule_id_attr(schedule_type), None),
                getattr(state, self._battery_schedule_status_attr(schedule_type), None),
            )

        key, placeholders, message = self._schedule_family_toggle_validation_details(
            schedule_type,
            enabled=enabled,
            schedule_id=getattr(
                self.battery_state,
                self._battery_schedule_id_attr(schedule_type),
                None,
            ),
            current_start=getattr(
                self.battery_state,
                self._battery_schedule_start_attr(schedule_type),
                None,
            ),
            current_end=getattr(
                self.battery_state,
                self._battery_schedule_end_attr(schedule_type),
                None,
            ),
        )
        self._raise_validation(key, placeholders=placeholders, message=message)

    def _schedule_family_control_payload(
        self,
        schedule_type: str,
        *,
        enabled: bool,
        current_start: int | None,
        current_end: int | None,
    ) -> dict[str, object]:
        normalized = str(schedule_type).lower()
        coord = self.coordinator

        payload: dict[str, object] = {"enabled": bool(enabled)}
        control: dict[str, object] | None = None
        if normalized == "dtg":
            raw = coord.battery_dtg_control
            if isinstance(raw, dict):
                control = dict(raw)
        elif normalized == "rbd":
            raw = coord.battery_rbd_control
            if isinstance(raw, dict):
                control = dict(raw)

        if isinstance(control, dict):
            field_map = {
                "show": "show",
                "locked": "locked",
                "show_day_schedule": "showDaySchedule",
                "schedule_supported": "scheduleSupported",
                "force_schedule_supported": "forceScheduleSupported",
                "force_schedule_opted": "forceScheduleOpted",
            }
            for source_key, target_key in field_map.items():
                value = control.get(source_key)
                if value is not None:
                    payload[target_key] = value

        if (
            normalized in {"dtg", "rbd"}
            and current_start is not None
            and current_end is not None
        ):
            if current_start == current_end:
                placeholders = self._schedule_label_placeholders(schedule_type)
                self._raise_validation(
                    "schedule_family_times_different",
                    placeholders=placeholders,
                    message=(
                        f"{placeholders['schedule_label']} start and end times must "
                        "be different."
                    ),
                )
            payload["scheduleSupported"] = True
            payload["startTime"] = current_start
            payload["endTime"] = current_end

        if normalized == "dtg" and enabled:
            if current_start is None or current_end is None:
                self._raise_validation(
                    "discharge_to_grid_schedule_time_invalid",
                    message="Discharge to grid schedule time is invalid.",
                )

        return payload

    def _current_battery_schedule_window_for_type(
        self, schedule_type: str
    ) -> tuple[int | None, int | None]:
        if str(schedule_type).lower() == "cfg":
            start, end = self.current_charge_from_grid_schedule_window()
            return start, end
        return self.current_battery_schedule_or_control_window(schedule_type)

    def _schedule_create_supported(self) -> bool:
        coord = self.coordinator
        return bool(
            hasattr(coord.client, "create_battery_schedule")
            and getattr(coord, "_battery_schedules_payload", None) is not None
        )

    def _schedule_default_limit_for_create(self, schedule_type: str) -> int | None:
        normalized = str(schedule_type).lower()
        if normalized == "cfg":
            return 100
        if normalized == "dtg":
            shutdown_floor = self.coordinator.battery_shutdown_level
            return max(5, int(shutdown_floor)) if shutdown_floor is not None else 5
        return None

    def _schedule_default_window_for_create(
        self, schedule_type: str
    ) -> tuple[int, int] | None:
        normalized = str(schedule_type).lower()
        if normalized == "rbd":
            return (60, 960)
        return None

    def _schedule_family_days(self, schedule_type: str) -> list[int]:
        state = self.battery_state
        days = getattr(state, self._battery_schedule_days_attr(schedule_type), None)
        return list(days) if isinstance(days, list) and days else [1, 2, 3, 4, 5, 6, 7]

    def _schedule_family_timezone(self, schedule_type: str) -> str:
        state = self.battery_state
        timezone = getattr(
            state, self._battery_schedule_timezone_attr(schedule_type), None
        )
        if isinstance(timezone, str) and timezone.strip():
            return timezone.strip()
        return self.schedule_creation_timezone(schedule_type)

    def schedule_creation_timezone(self, schedule_type: str) -> str:
        """Use family or report metadata even before the first row exists."""
        payload = self.battery_state._battery_schedules_payload or {}
        family = payload.get(schedule_type.lower())
        return (
            battery_schedule_timezone(family, payload) or self.coordinator.site_timezone
        )

    async def _async_create_or_update_schedule_family(
        self,
        schedule_type: str,
        *,
        start_minutes: int,
        end_minutes: int,
        limit: int | None,
        is_enabled: bool | None,
    ) -> None:
        coord = self.coordinator
        state = self.battery_state
        schedule_id = getattr(
            state, self._battery_schedule_id_attr(schedule_type), None
        )
        days = self._schedule_family_days(schedule_type)
        timezone = self._schedule_family_timezone(schedule_type)
        start_time = f"{start_minutes // 60:02d}:{start_minutes % 60:02d}"
        end_time = f"{end_minutes // 60:02d}:{end_minutes % 60:02d}"
        if schedule_id is not None and hasattr(coord.client, "update_battery_schedule"):
            await self.async_update_battery_schedule(
                schedule_id,
                schedule_type=str(schedule_type).upper(),
                start_time=start_time,
                end_time=end_time,
                limit=limit,
                days=days,
                timezone=timezone,
            )
            return
        if not self._schedule_create_supported():
            placeholders = self._schedule_label_placeholders(schedule_type)
            self._raise_validation(
                "schedule_missing",
                placeholders=placeholders,
                message=(
                    f"No existing {placeholders['schedule_label_lower']} schedule is "
                    "available."
                ),
            )
        create_limit = limit
        if create_limit is None:
            create_limit = self._schedule_default_limit_for_create(schedule_type)
        self._raise_schedule_overlap_validation_error(
            start_time=start_time,
            end_time=end_time,
            days=days,
        )
        await self.async_create_battery_schedule(
            schedule_type=str(schedule_type).upper(),
            start_time=start_time,
            end_time=end_time,
            limit=create_limit,
            days=days,
            timezone=timezone,
            is_enabled=is_enabled,
        )

    async def _async_set_schedule_family_enabled(
        self, schedule_type: str, enabled: bool
    ) -> None:
        coord = self.coordinator
        state = self.battery_state
        label = self._battery_schedule_label(schedule_type)
        normalized_schedule_type = str(schedule_type).lower()
        await self._async_assert_schedule_feature_writable(label)
        if self.ai_optimisation_blocks_writes or not getattr(
            coord, self._schedule_supported_property_name(schedule_type)
        ):
            self._raise_validation(
                "schedule_unavailable",
                placeholders=self._schedule_label_placeholders(schedule_type),
                message=f"{label} schedule is unavailable.",
            )
        await self.async_assert_battery_settings_write_allowed()
        if normalized_schedule_type == "cfg":
            if getattr(coord, self._schedule_pending_property_name(schedule_type)):
                self._raise_validation(
                    "schedule_change_pending",
                    message="A schedule change is pending Envoy sync. Please wait.",
                )
            current_start, current_end = self._current_battery_schedule_window_for_type(
                schedule_type,
            )
            if current_start == current_end:
                self._raise_validation(
                    "schedule_family_times_different",
                    placeholders=self._schedule_label_placeholders(schedule_type),
                    message=f"{label} schedule start and end times must be different.",
                )
            await self.async_set_charge_from_grid_schedule_enabled(enabled)
            return
        schedule_id = getattr(
            state, self._battery_schedule_id_attr(schedule_type), None
        )
        self._set_schedule_family_toggle_target(schedule_type, enabled)
        try:
            current_start, current_end = self._current_battery_schedule_window_for_type(
                schedule_type,
            )
            if normalized_schedule_type == "rbd" and enabled:
                if schedule_id is None or current_start is None or current_end is None:
                    self._raise_validation(
                        "schedule_toggle_create_before_enable",
                        placeholders={
                            "schedule_label": "restrict battery discharge schedule"
                        },
                        message=(
                            "Create a restrict battery discharge schedule in the IQ "
                            "Battery scheduler before enabling it."
                        ),
                    )
                if coord.battery_rbd_control is None:
                    self._raise_validation(
                        "schedule_not_exposed",
                        placeholders={"schedule_label": "Restrict battery discharge"},
                        message=(
                            "Restrict battery discharge is not currently exposed by "
                            "Enphase for this site. Wait for the schedule sync to "
                            "complete, then refresh and try again."
                        ),
                    )
            control_key = f"{normalized_schedule_type}Control"
            control_payload = self._schedule_family_control_payload(
                schedule_type,
                enabled=enabled,
                current_start=current_start,
                current_end=current_end,
            )
            payload: dict[str, object] = {control_key: control_payload}
            primary_write_rejected = False
            async with state._battery_settings_write_lock:
                self.assert_ai_managed_settings_writable()
                state._battery_settings_last_write_mono = time.monotonic()
                try:
                    await coord.client.set_battery_settings(
                        payload,
                        schedule_type=normalized_schedule_type,
                    )
                    self.invalidate_settings_control_observations()
                except aiohttp.ClientResponseError as err:
                    if (
                        normalized_schedule_type in {"dtg", "rbd"}
                        and err.status == HTTPStatus.FORBIDDEN
                    ):
                        primary_write_rejected = True
                    else:
                        self.raise_schedule_update_validation_error(err)
                        raise
            state._battery_settings_cache_until = None
            coord.kick_fast(FAST_TOGGLE_POLL_HOLD_S)
            try:
                if primary_write_rejected:
                    self._raise_validation(
                        "schedule_primary_write_rejected",
                        message="primary write rejected",
                    )
                await self._async_verify_schedule_family_toggle_applied(
                    schedule_type,
                    enabled=enabled,
                )
            except ServiceValidationError:
                self.clear_battery_settings_write_pending()
                await self.async_apply_battery_settings_compat(
                    payload,
                    schedule_type=normalized_schedule_type,
                    include_source=False,
                    merged_payload=True,
                    strip_devices=True,
                    grid_switch=True,
                )
                await self._async_verify_schedule_family_toggle_applied(
                    schedule_type,
                    enabled=enabled,
                )
            self.clear_battery_settings_write_pending()
            setattr(state, self._battery_schedule_enabled_attr(schedule_type), enabled)
        finally:
            self._clear_schedule_family_toggle_target(schedule_type)
        if schedule_id is not None:
            setattr(
                state, self._battery_schedule_start_attr(schedule_type), current_start
            )
            setattr(state, self._battery_schedule_end_attr(schedule_type), current_end)

    async def _async_set_schedule_family_time(
        self,
        schedule_type: str,
        *,
        start: dt_time | None = None,
        end: dt_time | None = None,
    ) -> None:
        coord = self.coordinator
        state = self.battery_state
        label = self._battery_schedule_label(schedule_type)
        await self._async_assert_schedule_feature_writable(label)
        if not getattr(coord, self._schedule_supported_property_name(schedule_type)):
            self._raise_validation(
                "schedule_unavailable",
                placeholders=self._schedule_label_placeholders(schedule_type),
                message=f"{label} schedule is unavailable.",
            )
        if getattr(coord, self._schedule_pending_property_name(schedule_type)):
            self._raise_validation(
                "schedule_change_pending",
                message="A schedule change is pending Envoy sync. Please wait.",
            )

        current_start, current_end = self._current_battery_schedule_window_for_type(
            schedule_type
        )
        next_start = (
            coord.time_to_minutes_of_day(start) if start is not None else current_start
        )
        next_end = coord.time_to_minutes_of_day(end) if end is not None else current_end
        if next_start is None or next_end is None:
            default_window = self._schedule_default_window_for_create(schedule_type)
            if default_window is None:
                self._raise_validation(
                    "schedule_time_invalid",
                    placeholders=self._schedule_label_placeholders(schedule_type),
                    message=f"{label} schedule time is invalid.",
                )
            assert default_window is not None
            default_start, default_end = default_window
            if next_start is None:
                next_start = default_start
            if next_end is None:
                next_end = default_end
        if next_start == next_end:
            self._raise_validation(
                "schedule_family_times_different",
                placeholders=self._schedule_label_placeholders(schedule_type),
                message=f"{label} schedule start and end times must be different.",
            )
        current_limit = getattr(
            state, self._battery_schedule_limit_attr(schedule_type), None
        )
        next_limit = (
            int(current_limit)
            if current_limit is not None
            else self._schedule_default_limit_for_create(schedule_type)
        )
        current_enabled = getattr(
            state, self._battery_schedule_enabled_attr(schedule_type), None
        )
        await self.async_assert_battery_settings_write_allowed()
        async with state._battery_settings_write_lock:
            state._battery_settings_last_write_mono = time.monotonic()
            await self._async_create_or_update_schedule_family(
                schedule_type,
                start_minutes=next_start,
                end_minutes=next_end,
                limit=next_limit,
                is_enabled=False if current_enabled is False else None,
            )
        setattr(state, self._battery_schedule_start_attr(schedule_type), next_start)
        setattr(state, self._battery_schedule_end_attr(schedule_type), next_end)
        state._battery_settings_cache_until = None
        coord.kick_fast(FAST_TOGGLE_POLL_HOLD_S)
        await coord.async_request_refresh()

    async def _async_set_schedule_family_limit(
        self, schedule_type: str, limit: int
    ) -> None:
        coord = self.coordinator
        state = self.battery_state
        label = self._battery_schedule_label(schedule_type)
        await self._async_assert_schedule_feature_writable(label)
        if not getattr(coord, self._schedule_supported_property_name(schedule_type)):
            self._raise_validation(
                "schedule_unavailable",
                placeholders=self._schedule_label_placeholders(schedule_type),
                message=f"{label} schedule is unavailable.",
            )
        if getattr(coord, self._schedule_pending_property_name(schedule_type)):
            self._raise_validation(
                "schedule_change_pending",
                message="A schedule change is pending Envoy sync. Please wait.",
            )
        current_start, current_end = self._current_battery_schedule_window_for_type(
            schedule_type
        )
        if current_start is None or current_end is None:
            self._raise_validation(
                "current_schedule_time_invalid",
                placeholders=self._schedule_label_placeholders(schedule_type),
                message=f"Current {label.lower()} schedule time is invalid.",
            )
        assert current_start is not None and current_end is not None
        if not 5 <= int(limit) <= 100:
            self._raise_validation(
                "schedule_limit_range",
                placeholders={
                    **self._schedule_label_placeholders(schedule_type),
                    "minimum": "5",
                    "maximum": "100",
                },
                message=f"{label} schedule limit must be between 5 and 100.",
            )
        shutdown_floor = coord.battery_shutdown_level
        if shutdown_floor is not None and int(limit) < shutdown_floor:
            self._raise_validation(
                "schedule_limit_minimum",
                placeholders={
                    **self._schedule_label_placeholders(schedule_type),
                    "minimum": str(shutdown_floor),
                },
                message=f"{label} schedule limit must be at least {shutdown_floor}%.",
            )
        current_enabled = getattr(
            state, self._battery_schedule_enabled_attr(schedule_type), None
        )
        await self.async_assert_battery_settings_write_allowed()
        async with state._battery_settings_write_lock:
            state._battery_settings_last_write_mono = time.monotonic()
            await self._async_create_or_update_schedule_family(
                schedule_type,
                start_minutes=current_start,
                end_minutes=current_end,
                limit=int(limit),
                is_enabled=False if current_enabled is False else None,
            )
        setattr(state, self._battery_schedule_limit_attr(schedule_type), int(limit))
        setattr(state, self._battery_schedule_start_attr(schedule_type), current_start)
        setattr(state, self._battery_schedule_end_attr(schedule_type), current_end)
        state._battery_settings_cache_until = None
        coord.kick_fast(FAST_TOGGLE_POLL_HOLD_S)
        await coord.async_request_refresh()

    @tracked_control("dtg_schedule", arguments=("enabled",), group="battery_settings")
    async def async_set_discharge_to_grid_schedule_enabled(self, enabled: bool) -> None:
        await self._async_set_schedule_family_enabled("dtg", enabled)

    @tracked_control(
        "dtg_schedule", arguments=("start", "end"), group="battery_settings"
    )
    async def async_set_discharge_to_grid_schedule_time(
        self,
        *,
        start: dt_time | None = None,
        end: dt_time | None = None,
    ) -> None:
        await self._async_set_schedule_family_time("dtg", start=start, end=end)

    @tracked_control("dtg_schedule", arguments=("limit",), group="battery_settings")
    async def async_set_discharge_to_grid_schedule_limit(self, limit: int) -> None:
        await self._async_set_schedule_family_limit("dtg", limit)

    @tracked_control("rbd_schedule", arguments=("enabled",), group="battery_settings")
    async def async_set_restrict_battery_discharge_schedule_enabled(
        self, enabled: bool
    ) -> None:
        await self._async_set_schedule_family_enabled("rbd", enabled)

    @tracked_control(
        "rbd_schedule", arguments=("start", "end"), group="battery_settings"
    )
    async def async_set_restrict_battery_discharge_schedule_time(
        self,
        *,
        start: dt_time | None = None,
        end: dt_time | None = None,
    ) -> None:
        await self._async_set_schedule_family_time("rbd", start=start, end=end)

    @tracked_control("rbd_schedule", arguments=("limit",), group="battery_settings")
    async def async_set_restrict_battery_discharge_schedule_limit(
        self, limit: int
    ) -> None:
        await self._async_set_schedule_family_limit("rbd", limit)

    @tracked_control(
        "cfg_schedule", arguments=("start", "end", "limit"), group="battery_settings"
    )
    async def async_update_cfg_schedule(
        self,
        *,
        start: dt_time | None = None,
        end: dt_time | None = None,
        limit: int | None = None,
    ) -> None:
        coord = self.coordinator
        state = self.battery_state
        await self._async_assert_schedule_feature_writable()
        if not hasattr(coord.client, "update_battery_schedule"):
            self._raise_validation(
                "schedule_api_unavailable",
                message="Schedule API not available on this client version.",
            )
        if coord.battery_cfg_schedule_pending:
            self._raise_validation(
                "schedule_change_pending",
                message="A schedule change is pending Envoy sync. Please wait.",
            )
        schedule_id = getattr(state, "_battery_cfg_schedule_id", None)
        if schedule_id is None:
            self._raise_validation(
                "charge_from_grid_schedule_missing",
                message="No existing charge-from-grid schedule is available.",
            )
        assert schedule_id is not None
        current_start, current_end = self._current_schedule_window_from_coordinator()
        if current_start is None or current_end is None:
            self._raise_validation(
                "current_schedule_times_unavailable",
                message="Current schedule times are not available.",
            )
        assert current_start is not None and current_end is not None
        next_start = (
            coord.time_to_minutes_of_day(start) if start is not None else current_start
        )
        next_end = coord.time_to_minutes_of_day(end) if end is not None else current_end
        next_limit = (
            limit
            if limit is not None
            else getattr(state, "_battery_cfg_schedule_limit", None) or 100
        )
        if next_start is None or next_end is None:
            self._raise_validation(
                "charge_from_grid_schedule_time_invalid",
                message="Charge-from-grid schedule time is invalid.",
            )
        assert next_start is not None and next_end is not None
        if next_start == next_end:
            self._raise_validation(
                "charge_from_grid_schedule_times_different",
                message=(
                    "Charge-from-grid schedule start and end times must be different."
                ),
            )
        if not 5 <= next_limit <= 100:
            self._raise_validation(
                "charge_from_grid_schedule_limit_range",
                placeholders={"minimum": "5", "maximum": "100"},
                message="Charge-from-grid schedule limit must be between 5 and 100.",
            )
        shutdown_floor = coord.battery_shutdown_level
        if shutdown_floor is not None and next_limit < shutdown_floor:
            self._raise_validation(
                "charge_from_grid_schedule_limit_minimum",
                placeholders={"minimum": str(shutdown_floor)},
                message=(
                    "Charge-from-grid schedule limit must be at least "
                    f"{shutdown_floor}%."
                ),
            )
        await self.async_assert_battery_settings_write_allowed()
        async with state._battery_settings_write_lock:
            state._battery_settings_last_write_mono = time.monotonic()
            start_hhmm = f"{next_start // 60:02d}:{next_start % 60:02d}"
            end_hhmm = f"{next_end // 60:02d}:{next_end % 60:02d}"
            days = getattr(state, "_battery_cfg_schedule_days", None) or [
                1,
                2,
                3,
                4,
                5,
                6,
                7,
            ]
            tz = self._schedule_family_timezone("cfg")
            await self.async_update_battery_schedule(
                schedule_id,
                start_time=start_hhmm,
                end_time=end_hhmm,
                limit=next_limit,
                days=days,
                timezone=tz,
            )
        state._battery_charge_begin_time = next_start
        state._battery_charge_end_time = next_end
        state._battery_cfg_schedule_limit = next_limit
        state._battery_settings_cache_until = None
        coord.kick_fast(FAST_TOGGLE_POLL_HOLD_S)
        await coord.async_request_refresh()

    def raise_grid_validation(
        self,
        key: str,
        *,
        placeholders: dict[str, object] | None = None,
        message: str | None = None,
    ) -> None:
        coord = self.coordinator
        func = getattr(coord, "raise_grid_validation", None)
        if callable(func):
            func(
                key,
                placeholders=placeholders,
                message=message,
            )
            return
        func = getattr(coord, "_raise_grid_validation", None)
        if callable(func):
            func(
                key,
                placeholders=placeholders,
                message=message,
            )
            return
        raise_translated_service_validation(
            translation_domain=DOMAIN,
            translation_key=key,
            translation_placeholders=placeholders,
            message=message,
        )

    def grid_envoy_serial(self) -> str | None:
        preferred = self.coordinator.inventory_view.primary_gateway_serial()
        if preferred:
            return preferred
        bucket = self.coordinator.inventory_view.type_bucket("envoy")
        if not isinstance(bucket, dict):
            return None
        devices = bucket.get("devices")
        if not isinstance(devices, list):
            return None
        for device in devices:
            if not isinstance(device, dict):
                continue
            serial = self.coordinator.coerce_optional_text(device.get("serial_number"))
            if serial:
                return serial
        return None

    async def async_assert_grid_toggle_allowed(self) -> None:
        coord = self.coordinator
        if not await self.async_refresh_grid_control_check(force=True):
            self.raise_grid_validation("grid_control_unavailable")
        if coord.grid_control_supported is not True:
            self.raise_grid_validation("grid_control_unavailable")
        if coord.grid_toggle_allowed is True:
            return
        self.raise_grid_validation("grid_control_blocked")

    async def async_request_grid_toggle_otp(self) -> None:
        coord = self.coordinator
        await self.async_assert_grid_toggle_allowed()
        requester = getattr(coord.client, "request_grid_toggle_otp", None)
        if not callable(requester):
            self.raise_grid_validation("grid_control_unavailable")
        assert callable(requester)
        try:
            await requester()
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning(
                "Grid toggle OTP request failed for site %s: %s",
                redact_site_id(coord.site_id),
                redact_text(err, site_ids=(coord.site_id,)),
            )
            self.raise_grid_validation("grid_control_unavailable")

    @tracked_control("grid_mode", arguments=("mode",))
    async def async_set_grid_mode(self, mode: str, otp: str) -> None:
        coord = self.coordinator
        try:
            normalized_mode = str(mode).strip().lower()
        except Exception:
            normalized_mode = ""
        if normalized_mode not in {"on_grid", "off_grid"}:
            self.raise_grid_validation("grid_mode_invalid")

        otp_text = str(otp).strip() if otp is not None else ""
        if not otp_text:
            self.raise_grid_validation("grid_otp_required")
        if len(otp_text) != 4 or not otp_text.isdigit():
            self.raise_grid_validation("grid_otp_invalid_format")

        await self.async_assert_grid_toggle_allowed()

        validator = getattr(coord.client, "validate_grid_toggle_otp", None)
        if not callable(validator):
            self.raise_grid_validation("grid_control_unavailable")
        assert callable(validator)
        try:
            valid = await validator(otp_text)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning(
                "Grid toggle OTP validation call failed for site %s: %s",
                redact_site_id(coord.site_id),
                redact_text(err, site_ids=(coord.site_id,)),
            )
            self.raise_grid_validation("grid_control_unavailable")
        if valid is not True:
            self.raise_grid_validation("grid_otp_invalid")

        envoy_serial = self.grid_envoy_serial()
        if envoy_serial is None:
            self.raise_grid_validation("grid_envoy_serial_missing")
        assert envoy_serial is not None

        grid_state = 2 if normalized_mode == "on_grid" else 1
        setter = getattr(coord.client, "set_grid_state", None)
        if not callable(setter):
            self.raise_grid_validation("grid_control_unavailable")
        assert callable(setter)
        try:
            await setter(envoy_serial, grid_state)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning(
                "Grid mode set request failed for site %s: %s",
                redact_site_id(coord.site_id),
                redact_text(
                    err,
                    site_ids=(coord.site_id,),
                    identifiers=(envoy_serial,),
                ),
            )
            self.raise_grid_validation("grid_control_unavailable")

        old_state = (
            "OPER_RELAY_OFFGRID_READY_FOR_RESYNC_CMD"
            if normalized_mode == "on_grid"
            else "OPER_RELAY_CLOSED"
        )
        new_state = (
            "OPER_RELAY_CLOSED"
            if normalized_mode == "on_grid"
            else "OPER_RELAY_OFFGRID_AC_GRID_PRESENT"
        )
        logger = getattr(coord.client, "log_grid_change", None)
        if callable(logger):
            try:
                await logger(envoy_serial, old_state, new_state)
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning(
                    "Grid toggle audit log failed for site %s: %s",
                    redact_site_id(coord.site_id),
                    redact_text(
                        err,
                        site_ids=(coord.site_id,),
                        identifiers=(envoy_serial,),
                    ),
                )

        coord.kick_fast(FAST_TOGGLE_POLL_HOLD_S)
        await coord.async_request_refresh()
        await self.async_refresh_grid_control_check(force=True)

    async def async_set_grid_connection(
        self, enabled: bool, *, otp: str | None = None
    ) -> None:
        if not otp:
            self.raise_grid_validation("grid_otp_required")
        assert otp is not None
        mode = "on_grid" if bool(enabled) else "off_grid"
        await self.async_set_grid_mode(mode, otp)

    @tracked_control(
        "battery_shutdown_level", arguments=("level",), group="battery_settings"
    )
    async def async_set_battery_shutdown_level(self, level: int) -> None:
        coord = self.coordinator
        self._assert_battery_settings_feature_writable(
            "Battery shutdown level is unavailable.",
            unavailable_key="battery_shutdown_level_unavailable",
        )
        if not coord.battery_shutdown_level_available:
            self._raise_validation(
                "battery_shutdown_level_unavailable",
                message="Battery shutdown level is unavailable.",
            )
        try:
            normalized = int(level)
        except Exception:  # noqa: BLE001
            self._raise_validation(
                "battery_shutdown_level_invalid",
                message="Battery shutdown level is invalid.",
            )
        min_level = coord.battery_shutdown_level_min
        max_level = coord.battery_shutdown_level_max
        if normalized < min_level or normalized > max_level:
            self._raise_validation(
                "battery_shutdown_level_range",
                placeholders={
                    "minimum": str(min_level),
                    "maximum": str(max_level),
                },
                message=(
                    f"Battery shutdown level must be between {min_level} and "
                    f"{max_level}."
                ),
            )
        await self.async_apply_battery_settings({"veryLowSoc": normalized})

    def storm_alert_can_opt_in(self, alert: dict[str, object]) -> bool:
        status = coerce_optional_text(alert.get("status"))
        end = coerce_optional_float(alert.get("endTime"))
        return bool(
            status
            and status.lower().replace("_", "-") == "opted-out"
            and end is not None
            and math.isfinite(end)
            and end > dt_util.utcnow().timestamp() * 1000
        )

    def storm_alert_opt_in_confirmed_count(self) -> int:
        return len(
            {
                alert.get("id")
                for alert in self.coordinator.storm_alerts
                if isinstance(alert.get("id"), str)
                and alert.get("id") in self.storm_alert_opt_in_targets
                and coerce_optional_text(alert.get("status")) == "active"
            }
        )

    @tracked_control("storm_alert_opt_in", arguments=(), group="storm_alert")
    async def async_opt_in_all_storm_alerts(self) -> None:
        coord = self.coordinator
        if not coord.runtime_active:
            return
        self.storm_alert_opt_in_targets.clear()
        runtime = getattr(coord, "control_updates", None)
        if runtime:
            runtime.set_requested("storm_alert_opt_in", {"opted_in_alerts": 0})
        reads = self.storm_alert_reads
        await coord.async_refresh_storm_alert(force=True, raise_on_error=True)
        if not coord.runtime_active:
            return
        if self.storm_alert_reads == reads:
            self._raise_validation(
                "storm_guard_settings_unavailable",
                message="Storm Alert state is unavailable.",
            )
        if self.battery_state._battery_profile_write_lock.locked():
            self._raise_validation(
                "battery_profile_update_in_progress",
                message="Another battery profile update is already in progress.",
            )
        actionable: dict[str, dict[str, object]] = {}
        for alert in coord.storm_alerts:
            alert_id = coerce_optional_text(alert.get("id"))
            if alert_id and self.storm_alert_can_opt_in(alert):
                actionable[alert_id] = alert
        if not actionable:
            return
        self.storm_alert_opt_in_targets = set(actionable)
        runtime = getattr(coord, "control_updates", None)
        if runtime:
            runtime.set_requested(
                "storm_alert_opt_in", {"opted_in_alerts": len(actionable)}
            )
        failures = 0
        for alert_id, alert in actionable.items():
            if not coord.runtime_active:
                return
            if not self.storm_alert_can_opt_in(alert):
                self.storm_alert_opt_in_targets.discard(alert_id)
                if runtime:
                    runtime.set_requested(
                        "storm_alert_opt_in",
                        {"opted_in_alerts": len(self.storm_alert_opt_in_targets)},
                    )
                continue
            name = coerce_optional_text(alert.get("name")) or "Storm Alert"
            try:
                await coord.client.opt_in_storm_alert(alert_id=alert_id, name=name)
            except (aiohttp.ClientError, ServiceValidationError, TimeoutError):
                failures += 1
            if runtime:
                runtime.invalidate_observations("storm_alert_opt_in")
        if coord.runtime_active:
            self.battery_state._storm_alert_cache_until = None
            await coord.async_refresh_storm_alert(force=True, raise_on_error=True)
            if not coord.runtime_active:
                return
            coord.kick_fast(FAST_TOGGLE_POLL_HOLD_S)
            await coord.async_request_refresh()
        if failures:
            self._raise_validation(
                "storm_alert_opt_in_failed",
                placeholders={"count": str(failures)},
                message=f"Storm Alert opt-in failed for {failures} alert(s).",
            )

    @tracked_control("storm_alert_opt_out", arguments=(), group="storm_alert")
    async def async_opt_out_all_storm_alerts(self) -> None:
        coord = self.coordinator
        await coord.async_refresh_storm_alert(force=True)

        actionable: list[tuple[str, str]] = []
        seen_ids: set[str] = set()
        for alert in coord.storm_alerts:
            if not isinstance(alert, dict):
                continue
            alert_id = coord.coerce_optional_text(alert.get("id"))
            if not alert_id or alert_id in seen_ids:
                continue
            if not self.storm_alert_is_active(alert):
                continue
            name = (
                coord.coerce_optional_text(alert.get("name")) or "Storm Alert"
            )  # noqa: SLF001
            actionable.append((alert_id, name))
            seen_ids.add(alert_id)

        if not actionable:
            return

        opt_out = getattr(coord.client, "opt_out_storm_alert", None)
        if not callable(opt_out):
            self._raise_validation(
                "storm_alert_opt_out_unavailable",
                message="Storm Alert opt-out is unavailable.",
            )
        assert callable(opt_out)

        failures: list[tuple[str, Exception]] = []
        for alert_id, name in actionable:
            try:
                await opt_out(alert_id=alert_id, name=name)
            except Exception as err:  # noqa: BLE001
                failures.append((alert_id, err))
                _LOGGER.warning(
                    "Storm Alert opt-out failed for site %s alert %s: %s",
                    redact_site_id(coord.site_id),
                    redact_identifier(alert_id),
                    redact_text(
                        err,
                        site_ids=(coord.site_id,),
                        identifiers=(alert_id,),
                    ),
                )

        refresh_err: Exception | None = None
        self.battery_state._storm_alert_cache_until = None
        try:
            await coord.async_refresh_storm_alert(force=True, raise_on_error=True)
            coord.kick_fast(FAST_TOGGLE_POLL_HOLD_S)
            await coord.async_request_refresh()
        except Exception as err:  # noqa: BLE001
            refresh_err = err
            _LOGGER.warning(
                "Storm Alert opt-out refresh failed for site %s: %s",
                redact_site_id(coord.site_id),
                redact_text(err, site_ids=(coord.site_id,)),
            )

        if failures:
            self._raise_validation(
                "storm_alert_opt_out_failed",
                placeholders={"count": str(len(failures))},
                message=f"Storm Alert opt-out failed for {len(failures)} alert(s).",
            )
        if refresh_err is not None:
            raise refresh_err

    @tracked_control("storm_guard", arguments=("enabled",), group="storm_guard")
    async def async_set_storm_guard_enabled(self, enabled: bool) -> None:
        coord = self.coordinator
        await self.async_ensure_battery_write_access_confirmed(
            denied_message="Storm Guard updates are not permitted for this account.",
            denied_key="storm_guard_update_not_permitted",
        )
        await coord.async_refresh_storm_guard_profile(force=True)
        if getattr(coord, "_storm_evse_enabled", None) is None:
            self._raise_validation(
                "storm_guard_settings_unavailable",
                message="Storm Guard settings are unavailable.",
            )
        target_state = "enabled" if enabled else "disabled"
        self.set_storm_guard_pending(target_state)
        try:
            await coord.client.set_storm_guard(
                enabled=bool(enabled),
                evse_enabled=bool(getattr(coord, "_storm_evse_enabled", None)),
            )
        except aiohttp.ClientResponseError as err:
            self.clear_storm_guard_pending()
            if err.status == HTTPStatus.FORBIDDEN:
                owner = coord.battery_user_is_owner
                installer = coord.battery_user_is_installer
                if owner is False and installer is False:
                    self._raise_validation(
                        "storm_guard_update_not_permitted",
                        message=(
                            "Storm Guard updates are not permitted for this account."
                        ),
                    )
                self._raise_validation(
                    "storm_guard_update_forbidden",
                    message=(
                        "Storm Guard update was rejected by Enphase "
                        "(HTTP 403 Forbidden)."
                    ),
                )
            if err.status == HTTPStatus.UNAUTHORIZED:
                self._raise_validation(
                    "storm_guard_update_unauthorized",
                    message=(
                        "Storm Guard update could not be authenticated. "
                        "Reauthenticate and try again."
                    ),
                )
            raise
        except Exception:
            self.clear_storm_guard_pending()
            raise
        self.battery_state._storm_guard_cache_until = None
        self.sync_storm_guard_pending(getattr(coord, "_storm_guard_state", None))

    def require_storm_evse_control(self) -> None:
        """Require confirmed permissions and both Storm Guard settings."""
        coord = self.coordinator
        if not coord.battery_write_access_confirmed:
            self._raise_validation(
                "storm_guard_update_not_permitted",
                message="Storm Guard updates are not permitted for this account.",
            )
        if coord.storm_guard_state is None or coord.storm_evse_enabled is None:
            self._raise_validation(
                "storm_guard_settings_unavailable",
                message="Storm Guard settings are unavailable.",
            )

    @tracked_control("storm_evse", arguments=("enabled",), group="storm_guard")
    async def async_set_storm_evse_enabled(self, enabled: bool) -> None:
        coord = self.coordinator
        try:
            with evse_write_readback_scope(require_capability=False):
                await self.async_ensure_battery_write_access_confirmed(
                    denied_message="Storm Guard updates are not permitted for this account.",
                    denied_key="storm_guard_update_not_permitted",
                )
                await coord.async_refresh_storm_guard_profile(force=True)
        except EnlightenReadSuperseded as err:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="charger_status_unavailable"
            ) from err
        check_evse_write_authority()
        if getattr(coord, "_storm_guard_state", None) is None:
            self._raise_validation(
                "storm_guard_settings_unavailable",
                message="Storm Guard settings are unavailable.",
            )
        storm_state = coord.storm_guard_state

        def require_main_storm_state() -> None:
            if coord.storm_guard_state != storm_state:
                self._raise_validation(
                    "storm_guard_settings_unavailable",
                    message="Storm Guard settings are unavailable.",
                )

        try:
            with evse_paired_write_scope(require_main_storm_state):
                await coord.client.set_storm_guard(
                    enabled=storm_state == "enabled", evse_enabled=bool(enabled)
                )
        except aiohttp.ClientResponseError as err:
            if err.status == HTTPStatus.FORBIDDEN:
                owner = coord.battery_user_is_owner
                installer = coord.battery_user_is_installer
                if owner is False and installer is False:
                    self._raise_validation(
                        "storm_guard_update_not_permitted",
                        message=(
                            "Storm Guard updates are not permitted for this account."
                        ),
                    )
                self._raise_validation(
                    "storm_guard_update_forbidden",
                    message=(
                        "Storm Guard update was rejected by Enphase "
                        "(HTTP 403 Forbidden)."
                    ),
                )
            if err.status == HTTPStatus.UNAUTHORIZED:
                self._raise_validation(
                    "storm_guard_update_unauthorized",
                    message=(
                        "Storm Guard update could not be authenticated. "
                        "Reauthenticate and try again."
                    ),
                )
            raise
        self.battery_state._storm_evse_enabled = bool(enabled)
        self.battery_state._storm_guard_cache_until = None
