"""Runtime support for cloud Activation grid profile controls."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
import time
from dataclasses import dataclass, field, replace
from enum import Enum, auto
from typing import TYPE_CHECKING, Any, NoReturn, cast
from weakref import ReferenceType, ref

import aiohttp
from homeassistant.core import callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ServiceValidationError
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import UpdateFailed

from .api import ActivationAccessDenied, OptionalEndpointUnavailable, Unauthorized
from .api_client.common import (
    check_enlighten_read_admission,
    check_enlighten_read_current,
    guarded_read_scope,
    narrow_read_scope,
    runtime_read_scope,
)
from .api_client.errors import (
    ActivationReadDeferred,
    ActivationSessionExpired,
    ActivationSettingsRetryError,
    ActivationWriteOutcomeUnknown,
    EnlightenReadSuperseded,
    UnclassifiedForbiddenResponse,
    provider_status_received,
)
from .api_models import GridProfileApplyAcknowledgement
from .cloud_retry import retry_after_delay
from .control_updates import CONFIRMATION_WINDOW_S, tracked_control
from .const import DOMAIN
from .device_types import member_is_retired
from .runtime_health import RuntimeHealthServices, request_session_reauthentication
from .scalar_helpers import coerce_binary_bool

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .inventory_runtime import InventoryRuntime
    from .inventory_view import InventoryView

ACTIVATION_GRID_PROFILE_FAMILY = "activation_grid_profile"
ACTIVATION_GRID_PROFILE_RECORD_FAMILY = "activation_grid_profile_record"
ACTIVATION_GRID_PROFILE_CATALOG_FAMILY = "activation_grid_profile_catalog"
SUPPORT_SESSION_EXPIRED = "session_expired"
SUPPORT_UNKNOWN = "unknown"
SUPPORT_CONFIRMED = "installer_access_confirmed"
SUPPORT_DENIED = "installer_access_denied"
SUPPORT_READ_ONLY = "read_only_available"
SUPPORT_UNAVAILABLE = "activation_unavailable"
COMMONLY_USED_OPTION = "commonly_used"
ALL_PROFILES_OPTION = "all_profiles"
PROFILE_MODE_OPTIONS = (COMMONLY_USED_OPTION, ALL_PROFILES_OPTION)
PENDING_PROFILE_POLL_INTERVAL_S = 60.0
PENDING_PROFILE_POLL_WINDOW_S = 300.0
GRID_PROFILE_WRITE_DENIAL_TTL_S = 300.0
_GRID_PROFILE_ENTRY_WRITES = f"{DOMAIN}.grid_profile_entry_writes"
_ACTIVATION_READ_FAILURES = (
    aiohttp.ClientError,
    ConfigEntryAuthFailed,
    OptionalEndpointUnavailable,
    OSError,
    Unauthorized,
    UpdateFailed,
)


class _GridRefreshOutcome(Enum):
    SKIP_DISCOVERY = auto()
    REFERENCE_ONLY = auto()
    LOAD_CATALOG = auto()


class _ActivationPayloadFormatError(ValueError):
    """A discovery response does not contain the documented payload shape."""


@dataclass(frozen=True, slots=True)
class _GridProfileIntent:
    profile_id: str
    gateway_serial: str
    explicit_gateway: bool
    started_mono: float


@dataclass(slots=True)
class _GridProfileEntryWrites:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    pending: _GridProfileIntent | None = None
    submitting: bool = False
    write_retry_at: float = 0.0
    read_retries: dict[str, float] = field(default_factory=dict)
    current_runtime: ReferenceType[GridProfileRuntime] | None = None


def clear_grid_profile_entry_writes(hass: HomeAssistant, entry_id: str) -> None:
    """Drop write state only when its config entry is removed."""
    writes = hass.data.get(_GRID_PROFILE_ENTRY_WRITES, {})
    for key in tuple(writes):
        if key[0] == entry_id:
            writes.pop(key)


def _is_activation_server_error(error: Exception | None) -> bool:
    return isinstance(error, aiohttp.ClientResponseError) and 500 <= error.status < 600


@dataclass(slots=True, frozen=True)
class ActivationRegion:
    """Activation region/state reference."""

    country_code: str
    region_code: str
    region_name: str
    region_id: int | None = None

    @property
    def label(self) -> str:
        """Return a stable display label."""

        if self.region_name:
            return f"{self.region_code}, {self.country_code} - {self.region_name}"
        return f"{self.region_code}, {self.country_code}"


@dataclass(slots=True, frozen=True)
class GridProfile:
    """One cloud Activation grid profile."""

    profile_id: str
    name: str
    group: str
    country: str
    state: str
    pel_enabled: bool | None = None
    is_277v_compatible: bool | None = None
    recommended: bool = False

    @property
    def option_label(self) -> str:
        """Return label used by the staged profile select."""

        return f"{self.group}: {self.name}"


@dataclass(slots=True, frozen=True)
class GatewayGridProfileTarget:
    """Gateway metadata required by the Activation apply endpoint."""

    serial_num: str
    part_num: str | None
    ensemble_envoy: bool
    current_profile_id: str | None = None
    current_profile_name: str | None = None
    requested_profile_id: str | None = None
    requested_profile_name: str | None = None


@dataclass(slots=True, frozen=True)
class _SettingsGridProfileFallback:
    """Settings labels read under the current Activation auth context."""

    profiles: tuple[tuple[str, str], ...] = ()
    auth_revision: int | None = None


@dataclass(slots=True, frozen=True)
class _VerifiedPrimaryStatus:
    serial: str
    profile_id: str
    profile_name: str | None
    credential_revision: int | None


@dataclass(slots=True)
class GridProfileBrowseResult:
    """Structured browse/search result."""

    support_state: str
    country_code: str | None
    regions: list[dict[str, object]] = field(default_factory=list)
    profiles: list[dict[str, object]] = field(default_factory=list)
    grouped_profiles: dict[str, list[dict[str, object]]] = field(default_factory=dict)
    current_profile: dict[str, object] | None = None
    requested_profile: dict[str, object] | None = None
    staged: dict[str, object] = field(default_factory=dict)


def _clean_text(value: object) -> str | None:
    if value is None:
        return None
    try:
        text = str(value).strip()
    except Exception:  # noqa: BLE001
        return None
    return text or None


def _clean_upper(value: object) -> str | None:
    text = _clean_text(value)
    return text.upper() if text else None


def _coerce_bool(value: object) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = _clean_text(value)
    if text is None:
        return None
    if text.lower() in {"true", "1", "yes", "y"}:
        return True
    if text.lower() in {"false", "0", "no", "n"}:
        return False
    return None


def _gateway_write_claims(record: dict[str, object]) -> tuple[set[bool], set[str]]:
    ensemble = {
        ensemble_value
        for key in ("ensemble_envoy", "ensembleEnvoy", "is_ensemble")
        if (ensemble_value := coerce_binary_bool(record.get(key))) is not None
    }
    parts = {
        part_value
        for key in ("part_num", "partNum", "part_number")
        if (part_value := _clean_text(record.get(key)))
    }
    return ensemble, parts


@dataclass(frozen=True, slots=True)
class _ActivationProfileStatus:
    current_id: str | None
    current_name: str | None
    requested_id: str | None
    requested_name: str | None
    requested_present: bool
    settled: bool


def _parse_activation_profile_status(
    record: dict[str, object],
) -> _ActivationProfileStatus | None:
    """Normalize display fields and require explicit selected and cleared IDs for readback."""
    profile_sources = [
        profile
        for key in ("grid_profile", "envoyGridProfile")
        if isinstance(profile := record.get(key), dict)
    ]
    profile_sources.append(record)
    raw_selected_ids = [
        source[key]
        for source in profile_sources
        for key in ("selected_profile_id", "selectedProfileId")
        if key in source
    ]
    raw_current_ids = [value for value in raw_selected_ids if value is not None]
    raw_current_ids.extend(
        value
        for source in profile_sources
        for key in ("grid_profile_id", "gridProfileId")
        if (value := source.get(key)) is not None
    )
    current_ids = {
        profile_id for value in raw_current_ids if (profile_id := _clean_text(value))
    }
    if len(current_ids) > 1:
        return None
    current_id = next(iter(current_ids), None)
    current_name = next(
        (
            name
            for source in profile_sources
            for key in (
                "selected_grid_profile_name",
                "selectedGridProfileName",
                "grid_profile_name",
                "gridProfileName",
            )
            if (name := _clean_text(source.get(key)))
        ),
        None,
    )
    requested_name_values = [
        source[key]
        for source in profile_sources
        for key in ("requested_grid_profile_name", "requestedGridProfileName")
        if key in source
    ]
    requested_ids = [
        source[key]
        for source in profile_sources
        for key in ("requested_profile_id", "requestedProfileId")
        if key in source
    ]
    requested_present = bool(requested_ids or requested_name_values)
    requested_id = next(
        (value for raw in requested_ids if (value := _clean_text(raw))),
        None,
    )
    requested_name = next(
        (value for raw in requested_name_values if (value := _clean_text(raw))),
        None,
    )
    settled = (
        bool(raw_selected_ids)
        and bool(requested_ids)
        and all(value is None for value in requested_ids)
        and requested_name is None
        and all(
            isinstance(value, str) and value == current_id for value in raw_selected_ids
        )
    )
    return _ActivationProfileStatus(
        current_id,
        current_name,
        requested_id,
        requested_name,
        requested_present,
        settled,
    )


def _profile_id_for_compare(profile_id: str | None) -> str | None:
    text = _clean_text(profile_id)
    if text and text.lower().startswith("agf:"):
        return text[4:]
    return text


def _profile_dict(profile: GridProfile) -> dict[str, object]:
    return {
        "profile_id": profile.profile_id,
        "name": profile.name,
        "group": profile.group,
        "country": profile.country,
        "state": profile.state,
        "pel_enabled": profile.pel_enabled,
        "is_277v_compatible": profile.is_277v_compatible,
        "recommended": profile.recommended,
        "option_label": profile.option_label,
    }


def _region_dict(region: ActivationRegion) -> dict[str, object]:
    return {
        "country_code": region.country_code,
        "region_code": region.region_code,
        "region_name": region.region_name,
        "region_id": region.region_id,
        "label": region.label,
    }


def _group_matches_region(group_label: str, *, country: str, state: str) -> bool:
    """Return whether an Activation profile group belongs to the requested region."""

    parts = [part.strip().upper() for part in group_label.split(",")]
    if not parts or not parts[0]:
        return True
    if parts[0] != state:
        return False
    if len(parts) > 1 and parts[1] and parts[1] != country:
        return False
    return True


class GridProfileRuntime:
    """Own cloud Activation grid profile state for one coordinator."""

    def __init__(self, coordinator: Any) -> None:
        self.coordinator = coordinator
        self.client = coordinator.client
        self._health = RuntimeHealthServices(coordinator)
        self.support_state = SUPPORT_UNKNOWN
        self._metadata_probe_started = False
        self._activation_failure_revision = 0
        self._session_failure_revision = 0
        self.installer_access_ever_confirmed = False
        self.country_code: str | None = None
        self.site_region_code: str | None = None
        self.reference_payload: dict[str, object] | None = None
        self.regions_by_country: dict[str, list[ActivationRegion]] = {}
        self.catalog_cache: dict[
            tuple[str, str, bool], tuple[float, list[GridProfile]]
        ] = {}
        self.activation_record: dict[str, object] | None = None
        self._activation_record_failed = False
        self._activation_gateway_parts: dict[str, set[str]] = {}
        self._activation_gateway_ensembles: dict[str, set[bool]] = {}
        self._device_gateway_parts: dict[str, set[str]] = {}
        self._device_gateway_ensembles: dict[str, set[bool]] = {}
        self._ambiguous_device_gateway_serials: set[str] = set()
        self.current_profile_id: str | None = None
        self.current_profile_name: str | None = None
        self._site_profile_serial: str | None = None
        self._read_only_settings: _SettingsGridProfileFallback | None = None
        self._verified_primary_status: _VerifiedPrimaryStatus | None = None
        self._active_legacy_gateways: tuple[int | None, frozenset[str]] | None = None
        self._device_status_failed = False
        self._device_status_denied_revision: int | None = None
        self._retired_gateway_serials: set[str] = set()
        self._activation_record_retired_serials: set[str] = set()
        self.requested_profile_id: str | None = None
        self.requested_profile_name: str | None = None
        self.gateway_targets: dict[str, GatewayGridProfileTarget] = {}
        self._settings_fallback: _SettingsGridProfileFallback | None = None
        self.staged_region_code: str | None = None
        self.staged_commonly_used: bool = True
        self.staged_query: str = ""
        self.staged_profile_id: str | None = None
        self._write_denied_revision: int | None = None
        self._write_denied_until = 0.0
        self._catalog_retry_at = 0.0
        self._catalog_fetches: dict[tuple[str, str, bool], object] = {}
        self._pending_refresh_task: asyncio.Task[None] | None = None
        self._cancel_inherited_intent_expiry: Callable[[], None] | None = None
        self._pending_poll_interval_s = PENDING_PROFILE_POLL_INTERVAL_S
        self._pending_poll_window_s = PENDING_PROFILE_POLL_WINDOW_S
        self._lock = asyncio.Lock()
        self._status_readers = 0
        self._metadata_lock = asyncio.Lock()
        self._local_writes = _GridProfileEntryWrites()
        self._config_entry_writes: _GridProfileEntryWrites | None = None
        self._entry_writes()

    def _entry_writes(self) -> _GridProfileEntryWrites:
        if self._config_entry_writes is not None:
            return self._config_entry_writes
        hass = getattr(self.coordinator, "hass", None)
        entry = getattr(self.coordinator, "config_entry", None)
        entry_id = getattr(entry, "entry_id", None)
        if hass is None or entry_id is None:
            return self._local_writes
        writes: dict[tuple[str, str], _GridProfileEntryWrites] = hass.data.setdefault(
            _GRID_PROFILE_ENTRY_WRITES, {}
        )
        key = (entry_id, str(self.coordinator.site_id))
        if key not in writes:
            writes[key] = _GridProfileEntryWrites()
        entry_writes = self._config_entry_writes = writes[key]
        entry_writes.current_runtime = ref(self)
        if callable(
            share := getattr(self.client, "share_activation_retry_deadlines", None)
        ):
            share(entry_writes.read_retries)
        if (intent := entry_writes.pending) is not None:
            remaining = CONFIRMATION_WINDOW_S - (time.monotonic() - intent.started_mono)
            if remaining > 0:

                @callback  # type: ignore[untyped-decorator]
                def publish_if_pending(_now: object) -> None:
                    self._cancel_inherited_intent_expiry = None
                    if entry_writes.pending is intent and self._runtime_active():
                        self._publish_state_update()

                self._cancel_inherited_intent_expiry = async_call_later(
                    hass, remaining, publish_if_pending
                )
        return entry_writes

    @property
    def pending_profile_id(self) -> str | None:
        intent = self._entry_writes().pending
        return intent.profile_id if intent is not None else None

    @property
    def pending_gateway_serial(self) -> str | None:
        intent = self._entry_writes().pending
        return intent.gateway_serial if intent is not None else None

    @property
    def _pending_explicit_gateway(self) -> bool:
        intent = self._entry_writes().pending
        return intent is not None and intent.explicit_gateway

    @property
    def pending_started_mono(self) -> float | None:
        intent = self._entry_writes().pending
        return intent.started_mono if intent is not None else None

    def _publish_state_update(self) -> None:
        """Publish a grid-profile transition through the coordinator boundary."""

        owner_ref = self._entry_writes().current_runtime
        owner = owner_ref() if owner_ref is not None else None
        coordinator = owner.coordinator if owner is not None else self.coordinator
        coordinator.publish_runtime_state_update("grid_profile")

    @property
    def installer_access_confirmed(self) -> bool:
        return self.support_state == SUPPORT_CONFIRMED

    @property
    def metadata_refresh_ready(self) -> bool:
        """Continue a deferred initial probe and readback after reload."""
        return (
            self.support_state != SUPPORT_UNKNOWN
            or self._metadata_probe_started
            or self.pending_profile_id is not None
        )

    @property
    def write_access_available(self) -> bool:
        """Allow explicit requests while provider write permission is unknown."""

        return (
            self.support_state != SUPPORT_SESSION_EXPIRED
            and not self._write_access_denied()
        )

    def _write_access_denied(self) -> bool:
        return (
            time.monotonic() < self._write_denied_until
            and self._write_denied_revision
            == getattr(self.client, "activation_auth_revision", None)
        )

    @property
    def write_retry_active(self) -> bool:
        """Return whether Enphase has requested a delay before another write."""
        return time.monotonic() < self._entry_writes().write_retry_at

    @property
    def settings_fallback_available(self) -> bool:
        """Return whether Settings can supply the site Gateway's profile display."""

        return self._settings_fallback_name() is not None

    @property
    def verified_primary_status_available(self) -> bool:
        """Return whether matching native status can display through a metadata outage."""
        return self._current_verified_primary_status() is not None

    @property
    def current_profile_available(self) -> bool:
        """Return whether this runtime can display a current Grid Profile."""
        return bool(
            (self.installer_access_confirmed and self.current_profile_display())
            or self.settings_fallback_available
            or self.verified_primary_status_available
            or (
                self.support_state == SUPPORT_READ_ONLY
                and self.current_profile_display()
            )
        )

    def current_profile_discovery(self, *, enabled: bool) -> bool | None:
        """Return current-profile discovery, retaining identity during an outage."""
        if enabled and (
            self.current_profile_available
            or (
                self.installer_access_ever_confirmed
                and self.support_state in {SUPPORT_CONFIRMED, SUPPORT_UNAVAILABLE}
            )
        ):
            return True
        if self.support_state in {
            SUPPORT_UNKNOWN,
            SUPPORT_UNAVAILABLE,
            SUPPORT_SESSION_EXPIRED,
        }:
            return None
        return False

    def _current_verified_primary_status(self) -> _VerifiedPrimaryStatus | None:
        status = self._verified_primary_status
        if status is None or self.support_state == SUPPORT_SESSION_EXPIRED:
            return None
        primary, unresolved = self._profile_gateway_identity()
        if (
            unresolved
            or primary != status.serial
            or status.credential_revision
            != getattr(self.client, "credential_revision", None)
        ):
            return None
        return status

    @property
    def list_mode_option(self) -> str:
        return (
            COMMONLY_USED_OPTION if self.staged_commonly_used else ALL_PROFILES_OPTION
        )

    @property
    def regions(self) -> list[ActivationRegion]:
        if not self.country_code:
            return []
        return list(self.regions_by_country.get(self.country_code, ()))

    @property
    def region_options(self) -> list[str]:
        return [region.label for region in self.regions]

    @property
    def staged_region_label(self) -> str | None:
        region = self.region_for_code(self.staged_region_code)
        return region.label if region is not None else None

    @property
    def staged_profile_label(self) -> str | None:
        profile = self.profile_for_id(self.staged_profile_id)
        return profile.option_label if profile is not None else None

    @property
    def staged_profile_options(self) -> list[str]:
        return [profile.option_label for profile in self.filtered_profiles()]

    @property
    def apply_available(self) -> bool:
        if not (
            self._runtime_active()
            and self.write_access_available
            and not self.write_retry_active
            and self.staged_profile_id is not None
            and self.pending_profile_id is None
        ):
            return False
        return self.apply_gateway_serial is not None

    @property
    def apply_gateway_serial(self) -> str | None:
        """Return the single Gateway currently eligible for a guided apply."""
        target = self._target_for_serial()
        if target is None or not self._matches_write_inventory(target):
            return None
        return target.serial_num

    @property
    def status(self) -> str:
        writes = self._entry_writes()
        if (intent := writes.pending) is not None:
            if (
                not writes.submitting
                and time.monotonic() - intent.started_mono >= CONFIRMATION_WINDOW_S
            ):
                return "unconfirmed"
            return "pending"
        if self.installer_access_confirmed:
            return "available"
        return self.support_state

    def region_for_code(self, code: str | None) -> ActivationRegion | None:
        normalized = _clean_upper(code)
        if normalized is None:
            return None
        for region in self.regions:
            if region.region_code == normalized:
                return region
        return None

    def region_code_for_label(self, label: str) -> str | None:
        text = _clean_text(label)
        if not text:
            return None
        for region in self.regions:
            if region.label == text or region.region_code == text:
                return region.region_code
        return None

    def profile_for_id(self, profile_id: str | None) -> GridProfile | None:
        compare = _profile_id_for_compare(profile_id)
        if compare is None:
            return None
        keys: list[tuple[str, str, bool]] = []
        if self.country_code and self.staged_region_code:
            keys.append(
                (self.country_code, self.staged_region_code, self.staged_commonly_used)
            )
            keys.append(
                (
                    self.country_code,
                    self.staged_region_code,
                    not self.staged_commonly_used,
                )
            )
        for key in keys:
            cached = self.catalog_cache.get(key)
            if cached is None:
                continue
            for profile in cached[1]:
                if _profile_id_for_compare(profile.profile_id) == compare:
                    return profile
        for (country, _state, _mode), (
            _expires,
            profiles,
        ) in self.catalog_cache.items():
            if (country, _state, _mode) in keys:
                continue
            if self.country_code and country != self.country_code:
                continue
            for profile in profiles:
                if _profile_id_for_compare(profile.profile_id) == compare:
                    return profile
        return None

    def profile_for_id_in_region(
        self, profile_id: str | None, region_code: str | None
    ) -> GridProfile | None:
        """Return a profile only when cached for the requested site region."""

        compare = _profile_id_for_compare(profile_id)
        country = self.country_code
        state = _clean_upper(region_code)
        if compare is None or not country or not state:
            return None
        for mode in (True, False):
            cached = self.catalog_cache.get((country, state, mode))
            if cached is None:
                continue
            for profile in cached[1]:
                if _profile_id_for_compare(profile.profile_id) == compare:
                    return profile
        return None

    def current_profile_display(self) -> str | None:
        """Return the best available current grid profile display value."""

        details = self._current_profile_details()
        name = details.get("profile_name")
        if isinstance(name, str) and name:
            return name
        profile_id = details.get("profile_id")
        return profile_id if isinstance(profile_id, str) and profile_id else None

    def _current_profile_state(self) -> tuple[str | None, str | None, str]:
        """Resolve current profile presentation independently of write metadata."""

        target_count = len(self.gateway_targets)
        target = self._target_for_serial() if target_count else None
        site_profile_matches = self._site_profile_matches_inventory()
        profile_id: str | None = None
        profile_name: str | None = None
        source = "ambiguous_gateway"
        if target is not None:
            profile_id = target.current_profile_id
            profile_name = target.current_profile_name
            source = "gateway"
        elif not target_count:
            source = "activation_record"
        if (
            profile_id is None
            and profile_name is None
            and site_profile_matches
            and (not target_count or self._site_profile_serial is not None)
        ):
            profile_id = self.current_profile_id
            profile_name = self.current_profile_name
            source = "activation_record"
        settings_name = self._settings_fallback_name()
        native_status = self._current_verified_primary_status()
        if settings_name is not None:
            profile_id = None
            profile_name = settings_name
            source = "enlighten_settings"
        elif native_status is not None:
            profile_name = native_status.profile_name or (
                profile_name if profile_id == native_status.profile_id else None
            )
            profile_id = native_status.profile_id
            source = "gateway"
        elif self.support_state == SUPPORT_READ_ONLY:
            profile_id = None
            profile_name = self.current_profile_name if site_profile_matches else None
            source = "enlighten_settings"
        elif self._device_status_failed or self._settings_fallback is not None:
            return None, None, "enlighten_settings"
        return profile_id, profile_name, source

    def _current_profile_details(self) -> dict[str, object]:
        """Return resolved current grid profile details."""

        profile_id, profile_name, source = self._current_profile_state()
        profile = self.profile_for_id_in_region(profile_id, self.site_region_code)
        if profile is not None:
            profile_name = profile_name or profile.name
        return {
            "profile_id": profile_id,
            "profile_name": profile_name,
            "profile_group": profile.group if profile is not None else None,
            "profile_country": profile.country if profile is not None else None,
            "profile_region": profile.state if profile is not None else None,
            "pel_enabled": profile.pel_enabled if profile is not None else None,
            "is_277v_compatible": (
                profile.is_277v_compatible if profile is not None else None
            ),
            "recommended": profile.recommended if profile is not None else None,
            "source": source,
            "country_code": self.country_code,
            "region_code": self.site_region_code,
            "support_state": self.support_state,
            "gateway_target_count": len(self.gateway_targets),
        }

    def current_profile_attributes(self) -> dict[str, object]:
        """Return concise current grid profile sensor attributes."""

        details = self._current_profile_details()
        return {
            "profile_id": details.get("profile_id"),
            "profile_group": details.get("profile_group"),
            "pel_enabled": details.get("pel_enabled"),
            "is_277v_compatible": details.get("is_277v_compatible"),
            "recommended": details.get("recommended"),
            "source": details.get("source"),
            "country_code": details.get("country_code"),
            "region_code": details.get("region_code"),
            "support_state": details.get("support_state"),
            "gateway_target_count": details.get("gateway_target_count"),
        }

    def profile_id_for_label(self, label: str) -> str | None:
        text = _clean_text(label)
        if not text:
            return None
        for profile in self.filtered_profiles():
            if profile.option_label == text or profile.name == text:
                return profile.profile_id
        return None

    def set_region(self, region_code: str | None) -> None:
        region = self.region_for_code(region_code)
        self.staged_region_code = region.region_code if region is not None else None
        if region is not None and self._derive_region_code() is None:
            self.site_region_code = region.region_code
        self.staged_profile_id = None
        self._publish_state_update()

    def set_list_mode(self, option: str) -> None:
        self.staged_commonly_used = option != ALL_PROFILES_OPTION
        self.staged_profile_id = None
        self._publish_state_update()

    def set_search_query(self, query: str | None) -> None:
        self.staged_query = _clean_text(query) or ""
        self._publish_state_update()

    def set_staged_profile(self, profile_id: str | None) -> None:
        profile = self.profile_for_id(profile_id)
        self.staged_profile_id = profile.profile_id if profile is not None else None
        self._publish_state_update()

    def _derive_country(self) -> str | None:
        for source in (
            self.activation_record,
            getattr(self.coordinator, "battery_country_code", None),
            getattr(self.coordinator, "battery_region", None),
            getattr(self.client, "_system_dashboard_summary_payload", None),
        ):
            country = self._find_country_code(source)
            if country:
                return country
        return None

    async def _async_derive_country(self) -> str | None:
        """Return country metadata, fetching dashboard summary only as fallback."""

        country = self._derive_country()
        if country:
            return country
        fetcher = getattr(self.client, "system_dashboard_summary", None)
        if not callable(fetcher):
            return None
        try:
            payload = await fetcher(allow_reauth=False)
        except Exception:  # noqa: BLE001 - optional metadata fallback
            return None
        return self._find_country_code(payload)

    async def _async_update_region_context(self) -> None:
        if self.reference_payload is None:
            return
        with runtime_read_scope(self._runtime_active):
            self.country_code = await self._async_derive_country()
        derived_region_code = self._derive_region_code()
        if derived_region_code:
            if self.region_for_code(self.staged_region_code) is None:
                self.staged_region_code = derived_region_code
            self.site_region_code = derived_region_code
            return
        if self.region_for_code(self.staged_region_code) is None:
            self.staged_region_code = None
        if self.region_for_code(self.site_region_code) is None:
            self.site_region_code = None

    def _derive_region_code(self) -> str | None:
        for source in (
            self.activation_record,
            getattr(self.coordinator, "battery_region", None),
        ):
            region_code = self._find_region_code(source)
            if region_code:
                return region_code
        return None

    def _find_country_code(self, value: object) -> str | None:
        if isinstance(value, str):
            text = value.strip().upper()
            if len(text) == 2:
                return text
            return None
        if isinstance(value, dict):
            for key in (
                "countryCode",
                "country_code",
                "country",
                "countryCodeAlpha2",
            ):
                country = self._find_country_code(value.get(key))
                if country:
                    return country
            for key in (
                "system",
                "site",
                "address",
                "location",
                "systemAddress",
                "system_address",
            ):
                country = self._find_country_code(value.get(key))
                if country:
                    return country
        elif isinstance(value, list):
            for child in value:
                country = self._find_country_code(child)
                if country:
                    return country
        return None

    def _find_region_code(self, value: object) -> str | None:
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return None
            upper_text = text.upper()
            for region in self.regions:
                if region.region_code == upper_text:
                    return region.region_code
                if region.region_name.upper() == upper_text:
                    return region.region_code
                if region.label.upper() == upper_text:
                    return region.region_code
            return None
        if isinstance(value, dict):
            for key in (
                "regionCode",
                "region_code",
                "stateCode",
                "state_code",
                "state",
                "region",
                "province",
            ):
                resolved_region = self._find_region_code(value.get(key))
                if resolved_region:
                    return resolved_region
            for key in (
                "system",
                "site",
                "address",
                "location",
                "systemAddress",
                "system_address",
            ):
                resolved_region = self._find_region_code(value.get(key))
                if resolved_region:
                    return resolved_region
        elif isinstance(value, list):
            for child in value:
                resolved_region = self._find_region_code(child)
                if resolved_region:
                    return resolved_region
        return None

    @staticmethod
    def _walk_dicts(value: object) -> list[dict[str, object]]:
        records: list[dict[str, object]] = []
        if isinstance(value, dict):
            records.append(value)
            for child in value.values():
                records.extend(GridProfileRuntime._walk_dicts(child))
        elif isinstance(value, list):
            for child in value:
                records.extend(GridProfileRuntime._walk_dicts(child))
        return records

    @staticmethod
    def _envoy_serials_from_record(record: dict[str, object]) -> set[str]:
        """Collect explicit Gateway identities in an Activation status record."""

        serials = {
            serial
            for key in ("serial_num", "serialNum", "serial_number", "serialNumber")
            if (serial := _clean_text(record.get(key)))
        }
        serials.update(
            clean_serial
            for key in ("envoyCombiner", "envoy_combiner")
            if isinstance(combiner := record.get(key), dict)
            for value in combiner.values()
            for candidate in (value if isinstance(value, list) else [value])
            if (clean_serial := _clean_text(candidate))
        )
        return serials

    def _parse_reference(self, payload: object) -> None:
        if not isinstance(payload, dict):
            raise _ActivationPayloadFormatError(
                "Activation reference data payload was not an object"
            )
        regions_raw = payload.get("regions") or payload.get("country_regions")
        if not isinstance(regions_raw, dict):
            raise _ActivationPayloadFormatError(
                "Activation reference data missing country regions"
            )
        regions_by_country: dict[str, list[ActivationRegion]] = {}
        for country, region_items in regions_raw.items():
            country_code = _clean_upper(country)
            if country_code is None or not isinstance(region_items, list):
                continue
            regions: list[ActivationRegion] = []
            for item in region_items:
                if not isinstance(item, dict):
                    continue
                region_code = _clean_upper(item.get("regionCode"))
                item_country = _clean_upper(item.get("countryCode")) or country_code
                if not region_code:
                    continue
                region_name = _clean_text(item.get("regionName")) or region_code
                region_id = None
                region_id_text = _clean_text(item.get("id"))
                try:
                    region_id = (
                        int(region_id_text) if region_id_text is not None else None
                    )
                except Exception:  # noqa: BLE001
                    region_id = None
                regions.append(
                    ActivationRegion(
                        country_code=item_country,
                        region_code=region_code,
                        region_name=region_name,
                        region_id=region_id,
                    )
                )
            regions_by_country[country_code] = regions
        self.reference_payload = payload
        self.regions_by_country = regions_by_country

    def _parse_activation_record(self, payload: object) -> None:
        self.activation_record = payload if isinstance(payload, dict) else {}
        self._activation_gateway_parts = {}
        self._activation_gateway_ensembles = {}
        self._site_profile_serial = None
        self._read_only_settings = None
        self._activation_record_retired_serials = set()
        root = self.activation_record
        self.current_profile_id = _clean_text(
            root.get("grid_profile")
            or root.get("grid_profile_id")
            or root.get("gridProfileId")
            or root.get("current_grid_profile_id")
            or root.get("currentGridProfileId")
        )
        self.current_profile_name = _clean_text(
            root.get("grid_profile_name")
            or root.get("gridProfileName")
            or root.get("current_grid_profile_name")
            or root.get("currentGridProfileName")
        )
        self.requested_profile_id = _clean_text(
            root.get("requested_profile")
            or root.get("requested_grid_profile_id")
            or root.get("requestedGridProfileId")
        )
        self.requested_profile_name = _clean_text(
            root.get("requested_profile_name")
            or root.get("requested_grid_profile_name")
            or root.get("requestedGridProfileName")
        )
        root_ensemble = root.get("ensemble_envoy")
        root_ensemble_claims, root_part_claims = _gateway_write_claims(root)
        root_serial_claims = self._envoy_serials_from_record(root)
        if isinstance(root_ensemble, str) and coerce_binary_bool(root_ensemble) is None:
            # Older Activation records use this field for the ensemble's serial.
            if legacy_serial := _clean_text(root_ensemble):
                root_serial_claims.add(legacy_serial)
                root_ensemble_claims.add(True)
        if isinstance(serials := root.get("envoy_serial_numbers"), list):
            root_serial_claims.update(
                serial for item in serials if (serial := _clean_text(item))
            )
        root_serial = (
            next(iter(root_serial_claims)) if len(root_serial_claims) == 1 else None
        )
        self._site_profile_serial = root_serial
        if len(root_serial_claims) > 1:
            self.current_profile_id = None
            self.current_profile_name = None
            self.requested_profile_id = None
            self.requested_profile_name = None
        targets: dict[str, GatewayGridProfileTarget] = {}
        for record in self._walk_dicts(payload):
            serial_claims = (
                root_serial_claims
                if record is root
                else self._envoy_serials_from_record(record)
            )
            if member_is_retired(record):
                self._activation_record_retired_serials.update(serial_claims)
                self._retired_gateway_serials.update(serial_claims)
                for retired_serial in serial_claims:
                    targets.pop(retired_serial, None)
            if len(serial_claims) != 1:
                continue
            serial = next(iter(serial_claims))
            if serial in self._retired_gateway_serials:
                continue
            ensemble_claims, part_claims = (
                (root_ensemble_claims, root_part_claims)
                if record is root
                else _gateway_write_claims(record)
            )
            if part_claims:
                self._activation_gateway_parts.setdefault(serial, set()).update(
                    part_claims
                )
            if not ensemble_claims:
                continue
            observed_ensembles = self._activation_gateway_ensembles.setdefault(
                serial, set()
            )
            observed_ensembles.update(ensemble_claims)
            if len(observed_ensembles) > 1:
                targets.pop(serial, None)
                continue
            ensemble = next(iter(observed_ensembles))
            current_id = _clean_text(
                record.get("grid_profile_id")
                or record.get("gridProfileId")
                or record.get("current_grid_profile_id")
                or record.get("currentGridProfileId")
            )
            requested_id = _clean_text(
                record.get("requested_grid_profile_id")
                or record.get("requestedGridProfileId")
                or record.get("requested_profile_id")
            )
            targets[serial] = GatewayGridProfileTarget(
                serial_num=serial,
                part_num=None,
                ensemble_envoy=ensemble,
                current_profile_id=(
                    self.current_profile_id if record is root else current_id
                ),
                current_profile_name=(
                    self.current_profile_name
                    if record is root
                    else _clean_text(
                        record.get("grid_profile_name")
                        or record.get("gridProfileName")
                        or record.get("current_grid_profile_name")
                    )
                ),
                requested_profile_id=(
                    self.requested_profile_id if record is root else requested_id
                ),
                requested_profile_name=(
                    self.requested_profile_name
                    if record is root
                    else _clean_text(
                        record.get("requested_grid_profile_name")
                        or record.get("requestedGridProfileName")
                    )
                ),
            )
        for serial, target in targets.items():
            targets[serial] = replace(
                target, part_num=self._gateway_part_number(serial)
            )
        self.gateway_targets = targets

    def _parse_activation_devices(
        self,
        payload: object,
        *,
        control_tokens: Mapping[tuple[str, str | None], object] | None = None,
        require_verified_readback: bool = False,
        allow_pending_confirmation: bool = True,
    ) -> bool:
        """Parse Activation device-list status returned by the cloud endpoint."""

        if isinstance(payload, dict):
            device_lists = [
                devices
                for key in ("devices", "envoys")
                if isinstance(devices := payload.get(key), list)
            ]
            records = (
                [row for devices in device_lists for row in devices]
                if device_lists
                else [payload]
            )
        elif isinstance(payload, list):
            records = payload
        else:
            records = []

        observed_records = [
            (record, self._envoy_serials_from_record(record))
            for record in records
            if isinstance(record, dict)
        ]
        retired = {
            serial
            for record, serials in observed_records
            if member_is_retired(record)
            for serial in serials
        }
        status_records = [
            (record, serials)
            for record, serials in observed_records
            if not member_is_retired(record)
        ]
        status_claims = Counter(
            serial for _, serials in status_records for serial in serials
        )
        explicitly_active = {
            serial
            for record, serials in status_records
            if record.get("isRetired") is False and len(serials) == 1
            for serial in serials
            if status_claims[serial] == 1
        }
        self._retired_gateway_serials.update(retired)
        self._retired_gateway_serials.difference_update(
            explicitly_active - retired - self._activation_record_retired_serials
        )
        for retired_serial in retired:
            self.gateway_targets.pop(retired_serial, None)
        self._collect_device_write_claims(status_records)
        self._active_legacy_gateways = (
            getattr(self.client, "credential_revision", None),
            frozenset(
                serial
                for _record, serials in status_records
                if len(serials) == 1
                for serial in serials
                if status_claims[serial] == 1
                and serial not in self._retired_gateway_serials
                and serial not in self._ambiguous_device_gateway_serials
            ),
        )
        targets = {
            serial: target
            for serial, target in self.gateway_targets.items()
            if serial not in self._ambiguous_device_gateway_serials
            and len(self._gateway_ensemble_claims(serial)) <= 1
        }
        primary_serial, ambiguous_primary = self._profile_gateway_identity()
        inventory_serial, ambiguous_inventory = self._inventory_gateway_identity(
            self.pending_gateway_serial if self._pending_explicit_gateway else None
        )
        expected_serial = self.pending_gateway_serial or inventory_serial
        verified_readback = False
        verified_primary_readback = False
        pending_status: str | None = None
        for record, serials in status_records:
            status = _parse_activation_profile_status(record)
            if status is None:
                continue
            current_id, current_name = status.current_id, status.current_name
            requested_id, requested_name = status.requested_id, status.requested_name
            requested_present = status.requested_present
            observed_serial = next(iter(serials)) if len(serials) == 1 else None
            if observed_serial is not None and status_claims[observed_serial] > 1:
                observed_serial = None
            if serials and observed_serial is None:
                continue
            if observed_serial in self._retired_gateway_serials:
                continue
            if (
                observed_serial is not None
                and observed_serial == self.pending_gateway_serial
                and self.gateway_targets
                and observed_serial not in self.gateway_targets
                and observed_serial != inventory_serial
            ):
                continue
            if (
                allow_pending_confirmation
                and observed_serial is not None
                and observed_serial == self.pending_gateway_serial
                and not ambiguous_inventory
                and inventory_serial in (None, observed_serial)
                and not self._gateway_ensemble_conflicts(
                    observed_serial,
                    self._gateway_ensemble_claims(
                        observed_serial,
                        include_record=not self._activation_record_failed,
                    ),
                    self._phase_map_ensemble(observed_serial),
                )
            ):
                pending_status = current_id if status.settled else None
            primary_readback = (
                bool(current_id)
                and observed_serial is not None
                and not ambiguous_primary
                and observed_serial == primary_serial
            )
            verified_primary_readback |= primary_readback
            if (
                primary_readback
                and observed_serial is not None
                and current_id is not None
            ):
                self._verified_primary_status = _VerifiedPrimaryStatus(
                    observed_serial,
                    current_id,
                    current_name,
                    getattr(self.client, "credential_revision", None),
                )
            if require_verified_readback:
                if not current_id or not observed_serial:
                    continue
                target_readback = (
                    not ambiguous_inventory
                    and inventory_serial in (None, observed_serial)
                    and (
                        observed_serial == expected_serial
                        if expected_serial is not None
                        else observed_serial in self.gateway_targets
                    )
                )
                if not primary_readback and not target_readback:
                    continue
                verified_readback = True
            is_primary_status = not ambiguous_primary and (
                observed_serial == primary_serial
                if primary_serial is not None
                else len(status_records) == 1
            )
            if is_primary_status:
                if current_id:
                    self.current_profile_id = current_id
                    self.current_profile_name = current_name
                    self._site_profile_serial = observed_serial
                    self._read_only_settings = None
                if requested_present:
                    self.requested_profile_id = requested_id
                    self.requested_profile_name = requested_name
            if serial := observed_serial:
                ensemble_claims = self._gateway_ensemble_claims(serial)
                if len(ensemble_claims) > 1:
                    continue
                existing = targets.get(serial)
                if existing is None and serial == self.pending_gateway_serial:
                    existing = self._target_for_serial(serial)
                ensemble = next(iter(ensemble_claims), None)
                if ensemble is None and existing is not None:
                    ensemble = existing.ensemble_envoy
                if ensemble is not None:
                    existing_current_id = (
                        existing.current_profile_id if existing is not None else None
                    )
                    preserve_current_name = (
                        current_id is None or current_id == existing_current_id
                    )
                    targets[serial] = GatewayGridProfileTarget(
                        serial_num=serial,
                        part_num=self._gateway_part_number(
                            serial, existing.part_num if existing is not None else None
                        ),
                        ensemble_envoy=ensemble,
                        current_profile_id=current_id
                        or (
                            existing.current_profile_id
                            if existing is not None
                            else None
                        ),
                        current_profile_name=current_name
                        or (
                            existing.current_profile_name
                            if existing is not None and preserve_current_name
                            else None
                        ),
                        requested_profile_id=(
                            requested_id
                            if requested_present
                            else (
                                existing.requested_profile_id
                                if existing is not None
                                else None
                            )
                        ),
                        requested_profile_name=(
                            requested_name
                            if requested_present
                            else (
                                existing.requested_profile_name
                                if existing is not None
                                else None
                            )
                        ),
                    )
        if require_verified_readback and not verified_readback:
            raise OptionalEndpointUnavailable(
                "Activation gateway profile status unavailable"
            )
        if verified_primary_readback:
            self._settings_fallback = None
        self.gateway_targets = targets
        if (
            self.pending_profile_id is not None
            and pending_status == self.pending_profile_id
        ):
            if control_tokens is not None:
                self.coordinator.control_updates.observe(
                    "grid_profile",
                    None,
                    {
                        "profile_id": self.pending_profile_id,
                        "gateway_serial": self.pending_gateway_serial,
                    },
                    control_tokens,
                )
            self._clear_pending_profile()
        return verified_primary_readback

    def _collect_device_write_claims(
        self, status_records: list[tuple[dict[str, object], set[str]]]
    ) -> None:
        """Keep per-gateway topology evidence independently of profile readback."""
        ensembles: dict[str, set[bool]] = {}
        parts: dict[str, set[str]] = {}
        ambiguous_serials = {
            serial
            for _record, claims in status_records
            if len(claims) > 1
            for serial in claims
        }
        for record, serials in status_records:
            if len(serials) != 1:
                continue
            serial = next(iter(serials))
            if serial in self._retired_gateway_serials or serial in ambiguous_serials:
                continue
            self._ambiguous_device_gateway_serials.discard(serial)
            ensemble_claims, part_claims = _gateway_write_claims(record)
            if ensemble_claims:
                ensembles.setdefault(serial, set()).update(ensemble_claims)
            if part_claims:
                parts.setdefault(serial, set()).update(part_claims)
        if self._activation_record_failed:
            self._device_gateway_ensembles = ensembles
        else:
            self._device_gateway_ensembles = {
                **{
                    serial: claims
                    for serial, claims in self._device_gateway_ensembles.items()
                    if serial in self._activation_gateway_ensembles
                },
                **ensembles,
            }
        self._device_gateway_parts.update(parts)
        self._ambiguous_device_gateway_serials.update(ambiguous_serials)

    def _parse_profiles(
        self, payload: object, *, country: str, state: str, commonly_used: bool
    ) -> list[GridProfile]:
        if not isinstance(payload, dict):
            raise _ActivationPayloadFormatError(
                "Grid profile payload was not an object"
            )
        grouped = payload.get("grid_profiles")
        if not isinstance(grouped, dict):
            raise _ActivationPayloadFormatError(
                "Grid profile payload missing grid_profiles"
            )
        recommended_id = None
        recommended = payload.get("recommended_profile")
        if isinstance(recommended, dict):
            recommended_id = _clean_text(
                recommended.get("profile_id")
                or recommended.get("grid_profile_id")
                or recommended.get("gridProfileId")
                or recommended.get("id")
            )
        recommended_compare = _profile_id_for_compare(recommended_id)
        profiles: list[GridProfile] = []
        seen: set[str] = set()
        if commonly_used and isinstance(recommended, dict):
            name = _clean_text(recommended.get("name"))
            profile_id = _clean_text(
                recommended.get("profile_id")
                or recommended.get("grid_profile_id")
                or recommended.get("gridProfileId")
                or recommended.get("id")
            )
            if name and profile_id:
                profiles.append(
                    GridProfile(
                        profile_id=profile_id,
                        name=name,
                        group=f"{state}, {country}",
                        country=country,
                        state=state,
                        pel_enabled=_coerce_bool(recommended.get("pel_enabled")),
                        is_277v_compatible=_coerce_bool(
                            recommended.get("is_277v_compatible")
                        ),
                        recommended=True,
                    )
                )
                self.catalog_cache[(country, state, commonly_used)] = (
                    time.monotonic() + 3600.0,
                    profiles,
                )
                return profiles
        for group, items in grouped.items():
            group_label = _clean_text(group) or f"{state}, {country}"
            if not _group_matches_region(group_label, country=country, state=state):
                continue
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                profile_id = _clean_text(item.get("profile_id"))
                name = _clean_text(item.get("name"))
                if not profile_id or not name or profile_id in seen:
                    continue
                seen.add(profile_id)
                profiles.append(
                    GridProfile(
                        profile_id=profile_id,
                        name=name,
                        group=group_label,
                        country=country,
                        state=state,
                        pel_enabled=_coerce_bool(item.get("pel_enabled")),
                        is_277v_compatible=_coerce_bool(item.get("is_277v_compatible")),
                        recommended=(
                            recommended_compare is not None
                            and _profile_id_for_compare(profile_id)
                            == recommended_compare
                        ),
                    )
                )
        self.catalog_cache[(country, state, commonly_used)] = (
            time.monotonic() + 3600.0,
            profiles,
        )
        return profiles

    def _note_activation_failure(self, family: str, err: Exception) -> None:
        if family == ACTIVATION_GRID_PROFILE_FAMILY:
            self._activation_failure_revision += 1
        self._health.note_endpoint_family_failure(family, err)

    def _mark_session_expired(self) -> None:
        self._session_failure_revision += 1
        self._settings_fallback = None
        self.support_state = SUPPORT_SESSION_EXPIRED
        request_session_reauthentication(
            self.coordinator, is_active=self._runtime_active
        )

    def _record_activation_failure(
        self,
        err: Exception,
        *,
        retry_error: Exception | None = None,
        family: str = ACTIVATION_GRID_PROFILE_FAMILY,
    ) -> None:
        if isinstance(err, ActivationSessionExpired):
            self._mark_session_expired()
        elif self._is_access_denied(err):
            self._settings_fallback = None
            self.support_state = SUPPORT_DENIED
        else:
            self.support_state = SUPPORT_UNAVAILABLE
        self._note_activation_failure(family, retry_error or err)

    def _settings_profiles(self) -> list[tuple[str, str]]:
        getter = getattr(self.client, "activation_settings_grid_profiles", None)
        if not callable(getter):
            return []
        try:
            profiles = getter()
        except Exception:  # noqa: BLE001 - optional compatibility surface
            return []
        normalized: list[tuple[str, str]] = []
        if isinstance(profiles, list):
            for item in profiles:
                if not isinstance(item, (list, tuple)) or len(item) != 2:
                    continue
                serial = _clean_text(item[0])
                name = _clean_text(item[1])
                if serial and name:
                    normalized.append((serial, name))
        return normalized

    def _sync_settings_profiles(self) -> bool:
        """Use read-only Grid Profile labels exposed by classic Settings."""

        normalized = self._settings_profiles()
        serial, ambiguous = self._profile_gateway_identity()
        if ambiguous:
            return False
        if serial is None:
            serials = {candidate for candidate, _name in normalized}
            if len(serials) != 1:
                return False
            serial = next(iter(serials))
        if serial in self._retired_gateway_serials:
            return False
        names = {name for candidate, name in normalized if candidate == serial}
        if len(names) != 1:
            return False
        self.current_profile_id = None
        self.current_profile_name = next(iter(names))
        self._site_profile_serial = serial
        self._read_only_settings = _SettingsGridProfileFallback(
            ((serial, self.current_profile_name),),
            getattr(self.client, "activation_auth_revision", None),
        )
        return True

    def _site_profile_matches_inventory(self) -> bool:
        if self._site_profile_serial in self._retired_gateway_serials:
            return False
        if self._read_only_settings is not None and (
            self._read_only_settings.auth_revision
            != getattr(self.client, "activation_auth_revision", None)
        ):
            return False
        if self._site_profile_serial is None:
            return True
        serial, unresolved = self._profile_gateway_identity()
        return not unresolved and serial in (None, self._site_profile_serial)

    def _inventory_gateway_identity(
        self, explicit_serial: str | None = None, *, fallback_write: bool = False
    ) -> tuple[str | None, bool]:
        """Return a verified inventory serial and distinguish ambiguous inventory."""
        inventory: InventoryView | None = getattr(
            self.coordinator, "inventory_view", None
        )
        if inventory is None:
            return None, False
        if fallback_write:
            return inventory.verified_primary_fallback_gateway_identity()
        if explicit_serial is not None:
            return inventory.verified_gateway_identity(explicit_serial)
        return inventory.verified_primary_gateway_identity()

    def _runtime_active(self) -> bool:
        return bool(
            getattr(self.coordinator, "runtime_active", True)
            and getattr(self.coordinator, "grid_profile_controls_enabled", True)
        )

    def _profile_gateway_identity(self) -> tuple[str | None, bool]:
        """Prefer verified inventory, with a sole legacy target as a fallback."""
        serial, unresolved = self._inventory_gateway_identity()
        if serial in self._retired_gateway_serials:
            return None, True
        if serial is not None or unresolved:
            return serial, unresolved
        if len(self.gateway_targets) == 1:
            return next(iter(self.gateway_targets)), False
        return None, len(self.gateway_targets) > 1

    def _settings_fallback_name(self) -> str | None:
        """Match the fallback label to the site Gateway as inventory becomes ready."""

        fallback = self._settings_fallback
        if fallback is None or fallback.auth_revision != getattr(
            self.client, "activation_auth_revision", None
        ):
            return None
        serial, ambiguous_inventory = self._profile_gateway_identity()
        if ambiguous_inventory:
            return None
        names = {name for candidate, name in fallback.profiles if candidate == serial}
        return next(iter(names)) if len(names) == 1 else None

    async def async_resume_cooldown(self, status: int | None) -> None:
        """Keep scheduled retries active and reacquire only display-safe Settings."""
        self._metadata_probe_started = True
        self.support_state = SUPPORT_UNAVAILABLE
        if status is not None and 500 <= status < 600:
            await self._async_refresh_settings_fallback(None)
        self._publish_state_update()

    async def _async_refresh_settings_fallback(
        self, activation_error: Exception | None, *, settings_refreshed: bool = False
    ) -> None:
        """Acquire a display-only label during a device-status outage."""

        if isinstance(activation_error, ActivationSettingsRetryError):
            return
        fallback = self._settings_fallback = _SettingsGridProfileFallback()
        try:
            with runtime_read_scope(self._runtime_active):
                if not settings_refreshed:
                    await self._async_prepare_activation_auth(
                        force=True,
                        still_requested=lambda: self._settings_fallback is fallback,
                    )
        except EnlightenReadSuperseded:
            return
        except ActivationSessionExpired as settings_err:
            if activation_error is None:
                self._mark_session_expired()
            else:
                self._record_activation_failure(settings_err)
        except (ActivationAccessDenied, ActivationSettingsRetryError, UpdateFailed):
            pass
        except aiohttp.ClientResponseError as settings_err:
            # Settings enforces its own Retry-After. A restored failure has
            # no new Activation request to count or replace.
            if activation_error is not None and (
                retry_after_delay(settings_err) or 0.0
            ) > (retry_after_delay(activation_error) or 0.0):
                self._note_activation_failure(
                    ACTIVATION_GRID_PROFILE_FAMILY, settings_err
                )
        else:
            self._settings_fallback = _SettingsGridProfileFallback(
                tuple(self._settings_profiles()),
                getattr(self.client, "activation_auth_revision", None),
            )

    def _mark_read_only(self, *, retry_error: Exception | None = None) -> None:
        """Record expected owner access without an endpoint failure."""

        self._settings_fallback = None
        self.support_state = SUPPORT_READ_ONLY
        if retry_error is not None:
            self._note_activation_failure(ACTIVATION_GRID_PROFILE_FAMILY, retry_error)
            return
        self._health.note_endpoint_family_success(
            ACTIVATION_GRID_PROFILE_FAMILY,
            success_ttl_s=3600.0,
        )

    async def _async_prepare_activation_auth(
        self,
        *,
        force: bool = False,
        still_requested: Callable[[], bool] | None = None,
    ) -> bool:
        """Allow the client to acquire the settings-page Activation JWT."""

        prepare = getattr(self.client, "async_prepare_activation_auth", None)
        if callable(prepare):
            return bool(
                await self._async_read_activation_data(
                    lambda: prepare(force=force),
                    require_same_credentials=False,
                    still_requested=still_requested,
                )
            )
        return False

    async def _async_refresh_read_only_settings(self) -> GridProfileBrowseResult:
        """Refresh the Settings-derived profile without installer-only calls."""

        try:
            await self._async_prepare_activation_auth(force=True)
        except (ActivationSettingsRetryError, EnlightenReadSuperseded):
            return self.browse()
        except ActivationSessionExpired as err:
            self._record_activation_failure(err)
        except Exception as err:  # noqa: BLE001
            self._note_activation_failure(ACTIVATION_GRID_PROFILE_FAMILY, err)
        else:
            if self._sync_settings_profiles():
                self._mark_read_only()
            else:
                self._note_activation_failure(
                    ACTIVATION_GRID_PROFILE_FAMILY,
                    OptionalEndpointUnavailable(
                        "Grid profile was unavailable in Enlighten Settings"
                    ),
                )
        self._publish_state_update()
        return self.browse()

    @staticmethod
    def _is_access_denied(err: Exception) -> bool:
        if isinstance(err, UnclassifiedForbiddenResponse):
            return False
        if isinstance(err, aiohttp.ClientResponseError) and err.status in {
            401,
            403,
            404,
        }:
            return True
        return isinstance(err, (ActivationAccessDenied, Unauthorized))

    async def _async_read_activation_device_status(self) -> bool:
        controls = getattr(self.coordinator, "control_updates", None)
        control_tokens = controls.read_tokens() if controls is not None else None
        writes = self._entry_writes()
        intent_at_start = writes.pending
        started_after_submission = not writes.submitting
        try:
            devices = await self._async_read_activation_data(
                self.client.async_get_activation_device_list,
                can_dispatch=self._legacy_read_can_dispatch,
            )
        except (ActivationReadDeferred, EnlightenReadSuperseded):
            raise
        except Exception as err:
            self._active_legacy_gateways = None
            status_denied = self._is_access_denied(err)
            if status_denied:
                self._device_status_denied_revision = getattr(
                    self.client, "credential_revision", 0
                )
            if _is_activation_server_error(err) or status_denied:
                self._verified_primary_status = None
                self._device_gateway_ensembles.clear()
            if _is_activation_server_error(err):
                self._device_status_failed = True
            raise
        self._device_status_denied_revision = None
        verified_primary = self._parse_activation_devices(
            devices,
            control_tokens=control_tokens,
            require_verified_readback=(
                self._device_status_failed or self._settings_fallback is not None
            ),
            allow_pending_confirmation=(
                started_after_submission and writes.pending is intent_at_start
            ),
        )
        if verified_primary:
            self._device_status_failed = False
        return verified_primary

    def _legacy_read_can_dispatch(self) -> bool:
        if self._entry_writes().submitting:
            raise ActivationReadDeferred("A Grid Profile write is in progress")
        if self.write_retry_active:
            raise ActivationReadDeferred("Grid Profile reads are waiting to retry")
        return True

    async def _async_read_activation_data[ResponseT](
        self,
        fetch: Callable[[], Awaitable[ResponseT]],
        *,
        require_same_credentials: bool = True,
        can_dispatch: Callable[[], bool] | None = None,
        still_requested: Callable[[], bool] | None = None,
    ) -> ResponseT:
        credential_revision = getattr(self.client, "credential_revision", None)
        session_failure_revision = self._session_failure_revision

        def is_current() -> bool:
            return (
                self._runtime_active()
                and session_failure_revision == self._session_failure_revision
                and (still_requested is None or still_requested())
                and (
                    not require_same_credentials
                    or credential_revision
                    == getattr(self.client, "credential_revision", None)
                )
            )

        with (
            runtime_read_scope(self._runtime_active),
            guarded_read_scope(is_current, can_dispatch=can_dispatch),
        ):
            check_enlighten_read_admission()
            try:
                payload = await fetch()
            except Exception:
                check_enlighten_read_current()
                raise
            check_enlighten_read_current()
        return payload

    @asynccontextmanager
    async def _device_status_lock(self) -> AsyncIterator[None]:
        self._status_readers += 1
        try:
            async with self._lock:
                yield
        finally:
            self._status_readers -= 1

    async def async_refresh_device_status(
        self, *, force: bool = False, settings_refreshed: bool = False
    ) -> GridProfileBrowseResult:
        """Refresh only the preferred cloud current-profile status endpoint."""

        fallback_error: Exception | None = None
        async with self._device_status_lock():
            family = ACTIVATION_GRID_PROFILE_FAMILY
            failure_revision = self._activation_failure_revision
            if not self._runtime_active():
                return self.browse()
            allowed = (
                self._health.endpoint_family_can_refresh_readback(family)
                if not force and self.pending_profile_id is not None
                else self._health.endpoint_family_should_run(family, force=force)
            )
            if not allowed:
                return self.browse()
            try:
                # A pending write already used an authenticated request. Use
                # cached or stored credentials for readback without awaiting Settings.
                if self.pending_profile_id is None:
                    await self._async_prepare_control_auth()
                with narrow_read_scope(allow_reauth=not settings_refreshed):
                    await self._async_read_activation_device_status()
            except (ActivationReadDeferred, EnlightenReadSuperseded):
                return self.browse()
            except _ACTIVATION_READ_FAILURES as err:
                if settings_refreshed and self._is_access_denied(err):
                    # Let normal readback recover authentication without delaying the acknowledgement.
                    self._publish_state_update()
                    return self.browse()
                if _is_activation_server_error(err):
                    self._record_activation_failure(err)
                    fallback_error = err
                elif isinstance(err, aiohttp.ClientResponseError) and err.status == 429:
                    self._record_activation_failure(err)
                elif (
                    self._is_access_denied(err)
                    and not isinstance(err, ActivationSessionExpired)
                    and not self.installer_access_ever_confirmed
                    and self._sync_settings_profiles()
                ):
                    self._mark_read_only(
                        retry_error=err if retry_after_delay(err) else None
                    )
                elif (
                    self._is_access_denied(err)
                    or not self.installer_access_ever_confirmed
                ):
                    self._record_activation_failure(err)
                else:
                    if self._settings_fallback is None:
                        self.support_state = SUPPORT_CONFIRMED
                    self._note_activation_failure(family, err)
                self._publish_state_update()
                if fallback_error is None:
                    return self.browse()
            else:
                self.support_state = SUPPORT_CONFIRMED
                self.installer_access_ever_confirmed = True
                if failure_revision == self._activation_failure_revision:
                    self._health.note_endpoint_family_success(
                        family, success_ttl_s=300.0
                    )
                self._publish_state_update()
                return self.browse()
        await self._async_refresh_settings_fallback(
            fallback_error, settings_refreshed=settings_refreshed
        )
        self._publish_state_update()
        return self.browse()

    async def async_refresh(
        self, *, force: bool = False, load_profiles: bool = True
    ) -> GridProfileBrowseResult:
        async with self._metadata_lock:
            session_failure_revision = self._session_failure_revision
            outcome = await self._async_refresh_legacy(
                force=force, load_profiles=load_profiles
            )
            if outcome is _GridRefreshOutcome.SKIP_DISCOVERY:
                return self.browse()
            if not await self._async_refresh_reference_context(force=force):
                return self.browse()
            if (
                outcome is _GridRefreshOutcome.REFERENCE_ONLY
                or session_failure_revision != self._session_failure_revision
            ):
                self._publish_state_update()
                return self.browse()
            loaded_catalogs: set[tuple[str, str, bool]] = set()
            if load_profiles and self.staged_region_code:
                await self.async_load_profiles(force=force)
                loaded_catalogs.add(
                    (
                        cast(str, self.country_code),
                        self.staged_region_code,
                        self.staged_commonly_used,
                    )
                )
            current_profile_id, _, _ = self._current_profile_state()
            if (
                load_profiles
                and current_profile_id
                and self.country_code
                and self.site_region_code
                and self.profile_for_id_in_region(
                    current_profile_id, self.site_region_code
                )
                is None
            ):
                for mode in (True, False):
                    key = (self.country_code, self.site_region_code, mode)
                    if key not in loaded_catalogs:
                        await self.async_load_profiles(
                            region_code=self.site_region_code,
                            commonly_used=mode,
                            force=force if load_profiles else False,
                        )
                    if self.support_state == SUPPORT_SESSION_EXPIRED:
                        break
                    if (
                        self.profile_for_id_in_region(
                            current_profile_id, self.site_region_code
                        )
                        is not None
                    ):
                        break
            self._publish_state_update()
            return self.browse()

    async def _async_refresh_legacy(
        self, *, force: bool = False, load_profiles: bool = True
    ) -> _GridRefreshOutcome:
        family = ACTIVATION_GRID_PROFILE_FAMILY
        failure_revision = self._activation_failure_revision
        session_failure_revision = self._session_failure_revision
        if not self._runtime_active() or not self._health.endpoint_family_should_run(
            family, force=force
        ):
            return _GridRefreshOutcome.SKIP_DISCOVERY
        self._entry_writes()
        if (
            not force
            and self.pending_profile_id is None
            and self._device_status_denied_revision
            == getattr(self.client, "credential_revision", 0)
            and (
                self.support_state == SUPPORT_READ_ONLY
                or (
                    self.support_state == SUPPORT_DENIED
                    and not self.installer_access_ever_confirmed
                )
            )
            and (load_profiles or self.regions)
        ):
            await self._async_refresh_read_only_settings()
            return _GridRefreshOutcome.SKIP_DISCOVERY
        errors: list[Exception] = []
        self._metadata_probe_started = True
        successful_requests = 0
        settings_denial: ActivationAccessDenied | None = None
        try:
            await self._async_prepare_activation_auth(force=force)
        except EnlightenReadSuperseded:
            return _GridRefreshOutcome.SKIP_DISCOVERY
        except ActivationSessionExpired as err:
            self._record_activation_failure(err)
            self._publish_state_update()
            return _GridRefreshOutcome.SKIP_DISCOVERY
        except ActivationAccessDenied as err:
            # Settings access is independent of the authenticated API reads.
            settings_denial = err
            self._settings_fallback = None
        except ActivationSettingsRetryError:
            # The Settings transport retains its own deadline. Legacy reads
            # can use the original stored Manager token or access token.
            pass
        record_family = ACTIVATION_GRID_PROFILE_RECORD_FAMILY
        record_due = self._health.endpoint_family_should_run(record_family)
        record_error: Exception | None = None
        if force or record_due:
            try:
                record = await self._async_read_activation_data(
                    self.client.async_get_activation_record,
                    can_dispatch=self._legacy_read_can_dispatch,
                )
            except ActivationReadDeferred:
                return _GridRefreshOutcome.REFERENCE_ONLY
            except EnlightenReadSuperseded:
                return _GridRefreshOutcome.SKIP_DISCOVERY
            except _ACTIVATION_READ_FAILURES as err:
                if not self._activation_record_failed:
                    self._device_gateway_ensembles.clear()
                self._activation_record_failed = True
                record_error = err
                errors.append(err)
            else:
                self._parse_activation_record(record)
                successful_requests += 1
                self._health.note_endpoint_family_success(record_family)
                self._activation_record_failed = False
        status_error: Exception | None = None
        verified_primary_readback = False
        record_requested_wait = record_error is not None and bool(
            retry_after_delay(record_error)
        )
        if not record_requested_wait:
            try:
                async with self._device_status_lock():
                    if session_failure_revision != self._session_failure_revision:
                        return _GridRefreshOutcome.SKIP_DISCOVERY
                    verified_primary_readback = (
                        await self._async_read_activation_device_status()
                    )
                successful_requests += 1
            except ActivationReadDeferred:
                return _GridRefreshOutcome.REFERENCE_ONLY
            except EnlightenReadSuperseded:
                return _GridRefreshOutcome.SKIP_DISCOVERY
            except _ACTIVATION_READ_FAILURES as err:
                status_error = err
                errors.append(err)
        if (
            status_error is None
            and not record_requested_wait
            and isinstance(record_error, aiohttp.ClientResponseError)
            and record_error.status == 429
        ):
            self._note_activation_failure(record_family, record_error)
            errors.remove(record_error)
            record_error = None
        server_errors = [err for err in errors if _is_activation_server_error(err)]
        legacy_outage = bool(server_errors)
        denied_error = next(
            (err for err in errors if isinstance(err, ActivationSessionExpired)),
            next(
                (
                    err
                    for err in errors
                    if self._is_access_denied(err) and not legacy_outage
                ),
                None,
            ),
        )
        errors_by_retry = sorted(
            errors, key=lambda err: retry_after_delay(err) or 0.0, reverse=True
        )
        throttle = next(
            (
                err
                for err in errors_by_retry
                if isinstance(err, aiohttp.ClientResponseError) and err.status == 429
            ),
            None,
        )
        retry_error = next(
            (
                err
                for err in errors_by_retry
                if err is throttle
                or _is_activation_server_error(err)
                or retry_after_delay(err)
            ),
            None,
        )
        if denied_error is not None:
            record_only_denial = (
                denied_error is record_error
                and status_error is None
                and not record_requested_wait
                and not isinstance(denied_error, ActivationSessionExpired)
            )
            if (
                not isinstance(denied_error, ActivationSessionExpired)
                and settings_denial is None
                and not verified_primary_readback
                and not self.installer_access_ever_confirmed
                and self._sync_settings_profiles()
            ):
                if record_only_denial:
                    self._note_activation_failure(record_family, denied_error)
                self._mark_read_only(retry_error=retry_error)
                self._publish_state_update()
                return _GridRefreshOutcome.REFERENCE_ONLY
            if verified_primary_readback:
                self.installer_access_ever_confirmed = True
            self._record_activation_failure(
                denied_error,
                retry_error=retry_error,
                family=record_family if record_only_denial else family,
            )
            self._publish_state_update()
            if isinstance(denied_error, ActivationSessionExpired):
                return _GridRefreshOutcome.SKIP_DISCOVERY
            return _GridRefreshOutcome.REFERENCE_ONLY
        failure = throttle
        if failure is None:
            if _is_activation_server_error(status_error):
                failure = status_error
            elif legacy_outage:
                failure = server_errors[0]
            elif status_error is not None and self._settings_fallback is not None:
                failure = status_error
            elif errors and (
                not successful_requests or not self.installer_access_ever_confirmed
            ):
                failure = next(iter(server_errors), errors[0])
        if failure is not None:
            # A local record outage leaves status reads available. Apply
            # provider throttling to both endpoints through shared health.
            record_only = (
                failure is record_error
                and status_error is None
                and not record_requested_wait
                and (retry_error is None or not retry_after_delay(retry_error))
            )
            self._record_activation_failure(
                failure if record_only else settings_denial or failure,
                retry_error=retry_error,
                family=record_family if record_only else family,
            )
            if verified_primary_readback:
                self.installer_access_ever_confirmed = True
            if (
                not verified_primary_readback
                and settings_denial is None
                and (
                    _is_activation_server_error(status_error)
                    or _is_activation_server_error(failure)
                )
            ):
                await self._async_refresh_settings_fallback(
                    retry_error or failure, settings_refreshed=force
                )
            self._publish_state_update()
            return _GridRefreshOutcome.REFERENCE_ONLY
        if record_error is not None:
            self._note_activation_failure(record_family, record_error)
        self.support_state = SUPPORT_CONFIRMED
        self.installer_access_ever_confirmed = True
        if failure_revision == self._activation_failure_revision:
            self._health.note_endpoint_family_success(family, success_ttl_s=300.0)
        self._publish_state_update()
        return _GridRefreshOutcome.LOAD_CATALOG

    async def _async_refresh_reference_context(self, *, force: bool) -> bool:
        if force or self.reference_payload is None:
            try:
                reference = await self._async_read_activation_data(
                    self.client.async_get_activation_reference_data
                )
            except EnlightenReadSuperseded:
                return False
            except _ACTIVATION_READ_FAILURES:
                pass
            else:
                try:
                    self._parse_reference(reference)
                except _ActivationPayloadFormatError:
                    pass
        await self._async_update_region_context()
        return True

    async def async_load_profiles(
        self,
        *,
        region_code: str | None = None,
        commonly_used: bool | None = None,
        force: bool = False,
    ) -> list[GridProfile]:
        if not self._runtime_active() or self.support_state == SUPPORT_SESSION_EXPIRED:
            return []
        self._entry_writes()
        country = self.country_code
        state = _clean_upper(region_code) or self.staged_region_code
        mode = (
            self.staged_commonly_used if commonly_used is None else bool(commonly_used)
        )
        if not country or not state:
            return []
        if self.region_for_code(state) is None:
            self._raise_unavailable(
                "grid_profile_region_invalid",
                "Selected grid profile region is not available.",
            )
        key = (country, state, mode)
        cached = self.catalog_cache.get(key)
        now = time.monotonic()
        if not force and cached and cached[0] > now:
            return list(cached[1])
        if not self._catalog_can_dispatch():
            return []
        if force:
            self.catalog_cache.pop(key, None)
        request_token = object()
        self._catalog_fetches[key] = request_token

        def still_requested() -> bool:
            return self._catalog_fetches.get(key) is request_token

        def release_request() -> None:
            if still_requested():
                self._catalog_fetches.pop(key)

        try:
            await self._async_prepare_control_auth(still_requested=still_requested)
            payload = await self._async_read_activation_data(
                lambda: self.client.async_get_grid_profiles_filtered(
                    country=country,
                    state=state,
                    commonly_used=mode,
                ),
                still_requested=still_requested,
                can_dispatch=self._catalog_can_dispatch,
            )
            profiles = self._parse_profiles(
                payload, country=country, state=state, commonly_used=mode
            )
        except (ActivationReadDeferred, EnlightenReadSuperseded):
            return []
        except (*_ACTIVATION_READ_FAILURES, _ActivationPayloadFormatError) as err:
            delay = retry_after_delay(err)
            if delay is not None:
                self._catalog_retry_at = max(
                    self._catalog_retry_at, time.monotonic() + delay
                )
            if isinstance(err, ActivationSessionExpired):
                self._record_activation_failure(err)
            else:
                self._note_activation_failure(
                    ACTIVATION_GRID_PROFILE_CATALOG_FAMILY, err
                )
            self._publish_state_update()
            return []
        finally:
            release_request()
        if self._health.endpoint_family_can_refresh_readback(
            ACTIVATION_GRID_PROFILE_CATALOG_FAMILY
        ):
            self._health.note_endpoint_family_success(
                ACTIVATION_GRID_PROFILE_CATALOG_FAMILY
            )
        self._publish_state_update()
        return profiles

    def _catalog_can_dispatch(self) -> bool:
        return (
            time.monotonic() >= self._catalog_retry_at
            and self._health.endpoint_family_can_refresh_readback(
                ACTIVATION_GRID_PROFILE_CATALOG_FAMILY
            )
        )

    def filtered_regions(self, query: str | None = None) -> list[ActivationRegion]:
        query_text = (_clean_text(query) or self.staged_query).lower()
        if not query_text:
            return self.regions
        return [
            region
            for region in self.regions
            if query_text in region.region_code.lower()
            or query_text in region.region_name.lower()
            or query_text in f"{region.region_code}, {region.country_code}".lower()
        ]

    def filtered_profiles(self, query: str | None = None) -> list[GridProfile]:
        country = self.country_code
        state = self.staged_region_code
        if not country or not state:
            return []
        cached = self.catalog_cache.get((country, state, self.staged_commonly_used))
        profiles = list(cached[1]) if cached else []
        query_text = (_clean_text(query) or self.staged_query).lower()
        if not query_text:
            return profiles
        return [
            profile
            for profile in profiles
            if query_text in profile.name.lower()
            or query_text in profile.profile_id.lower()
            or query_text in profile.group.lower()
        ]

    def browse(
        self,
        *,
        region_code: str | None = None,
        query: str | None = None,
        commonly_used: bool | None = None,
    ) -> GridProfileBrowseResult:
        previous_region = self.staged_region_code
        previous_query = self.staged_query
        previous_mode = self.staged_commonly_used
        if region_code is not None:
            self.staged_region_code = _clean_upper(region_code)
        if query is not None:
            self.staged_query = _clean_text(query) or ""
        if commonly_used is not None:
            self.staged_commonly_used = bool(commonly_used)
        profiles = self.filtered_profiles()
        grouped: dict[str, list[dict[str, object]]] = {}
        for profile in profiles:
            grouped.setdefault(profile.group, []).append(_profile_dict(profile))
        target = self._target_for_serial() if self.gateway_targets else None
        current_profile_id, current_profile_name, _ = self._current_profile_state()
        result = GridProfileBrowseResult(
            support_state=self.support_state,
            country_code=self.country_code,
            regions=[_region_dict(region) for region in self.filtered_regions()],
            profiles=[_profile_dict(profile) for profile in profiles],
            grouped_profiles=grouped,
            current_profile=(
                {
                    "profile_id": current_profile_id,
                    "name": current_profile_name,
                }
                if current_profile_id or current_profile_name
                else None
            ),
            requested_profile=(
                {
                    "profile_id": target.requested_profile_id,
                    "name": target.requested_profile_name,
                }
                if target
                and (target.requested_profile_id or target.requested_profile_name)
                else None
            ),
            staged={
                "region_code": self.staged_region_code,
                "commonly_used": self.staged_commonly_used,
                "query": self.staged_query,
                "profile_id": self.staged_profile_id,
                "profile_label": self.staged_profile_label,
            },
        )
        self.staged_region_code = previous_region
        self.staged_query = previous_query
        self.staged_commonly_used = previous_mode
        return result

    def browse_dict(self, **kwargs: Any) -> dict[str, object]:
        result = self.browse(**kwargs)
        return {
            "support_state": result.support_state,
            "country_code": result.country_code,
            "regions": result.regions,
            "profiles": result.profiles,
            "grouped_profiles": result.grouped_profiles,
            "current_profile": result.current_profile,
            "requested_profile": result.requested_profile,
            "staged": result.staged,
        }

    def _gateway_part_number(
        self, serial: str, existing: str | None = None
    ) -> str | None:
        """Include an optional part only when the known sources agree."""
        parts = set(self._activation_gateway_parts.get(serial, ()))
        parts.update(self._device_gateway_parts.get(serial, ()))
        if existing is not None:
            parts.add(existing)
        return next(iter(parts)) if len(parts) == 1 else None

    def _gateway_ensemble_claims(
        self, serial: str, *, include_record: bool = True
    ) -> set[bool]:
        ensembles = set(self._device_gateway_ensembles.get(serial, ()))
        if include_record:
            ensembles.update(self._activation_gateway_ensembles.get(serial, ()))
        return ensembles

    def _phase_map_ensemble(
        self, serial: str, *, require_current: bool = False
    ) -> bool | None:
        inventory_runtime: InventoryRuntime | None = getattr(
            self.coordinator, "inventory_runtime", None
        )
        if inventory_runtime is None or (
            (require_current or self._activation_record_failed)
            and inventory_runtime.gateway_phase_map_expired
        ):
            return None
        phase_map = inventory_runtime.gateway_phase_map_for_serial(serial)
        ensemble = phase_map.get("is_ensemble") if phase_map is not None else None
        return ensemble if isinstance(ensemble, bool) else None

    def _gateway_ensemble_conflicts(
        self, serial: str, claims: set[bool], phase_ensemble: bool | None
    ) -> bool:
        return (
            serial in self._ambiguous_device_gateway_serials
            or len(claims) > 1
            or (phase_ensemble is not None and bool(claims - {phase_ensemble}))
        )

    def _target_for_serial(
        self, gateway_serial: str | None = None
    ) -> GatewayGridProfileTarget | None:
        if gateway_serial in self._retired_gateway_serials:
            return None
        if self.gateway_targets and not self._activation_record_failed:
            if gateway_serial:
                target = self.gateway_targets.get(gateway_serial)
            else:
                serial, _unresolved_inventory = self._profile_gateway_identity()
                target = (
                    self.gateway_targets.get(serial) if serial is not None else None
                )
            if target is not None:
                ensembles = self._gateway_ensemble_claims(target.serial_num)
                ensembles.add(target.ensemble_envoy)
                if not self._gateway_ensemble_conflicts(
                    target.serial_num,
                    ensembles,
                    self._phase_map_ensemble(target.serial_num),
                ):
                    part = self._gateway_part_number(target.serial_num, target.part_num)
                    return (
                        replace(target, part_num=part)
                        if part != target.part_num
                        else target
                    )
        serial, unresolved_inventory = self._inventory_gateway_identity(
            fallback_write=True
        )
        if (
            unresolved_inventory
            or not serial
            or serial in self._retired_gateway_serials
            or gateway_serial not in (None, serial)
        ):
            return None
        claims = self._gateway_ensemble_claims(
            serial, include_record=not self._activation_record_failed
        )
        ensemble = self._phase_map_ensemble(serial, require_current=True)
        conflicting_topology = self._gateway_ensemble_conflicts(
            serial, claims, ensemble
        )
        if conflicting_topology:
            return None
        if ensemble is None:
            if not claims:
                return None
            ensemble = next(iter(claims))
        part = self._gateway_part_number(serial)
        if existing := self.gateway_targets.get(serial):
            return replace(existing, part_num=part, ensemble_envoy=ensemble)
        return GatewayGridProfileTarget(serial, part, ensemble)

    def _matches_write_inventory(
        self, target: GatewayGridProfileTarget, *, explicit: bool = False
    ) -> bool:
        if (
            self._activation_record_failed
            or not self._activation_gateway_ensembles.get(target.serial_num)
        ):
            primary, unresolved = self._inventory_gateway_identity(fallback_write=True)
            if unresolved or primary != target.serial_num:
                return False
            ensembles = set(self._device_gateway_ensembles.get(target.serial_num, ()))
            phase_ensemble = self._phase_map_ensemble(
                target.serial_num, require_current=True
            )
            if phase_ensemble is not None:
                ensembles.add(phase_ensemble)
            return ensembles == {target.ensemble_envoy}
        serial, unresolved = self._inventory_gateway_identity(
            target.serial_num if explicit else None
        )
        legacy_gateways = self._active_legacy_gateways
        return not unresolved and (
            serial == target.serial_num
            or (
                serial is None
                and len(self.gateway_targets) == 1
                and legacy_gateways is not None
                and legacy_gateways[0]
                == getattr(self.client, "credential_revision", None)
                and target.serial_num in legacy_gateways[1]
            )
        )

    def _raise_unavailable(self, key: str, message: str) -> NoReturn:
        raise ServiceValidationError(
            message, translation_domain=DOMAIN, translation_key=key
        )

    def _require_apply_access(self) -> None:
        if not self._runtime_active():
            self._raise_unavailable(
                "grid_profile_unavailable", "Grid profile control is unavailable."
            )
        if self.support_state == SUPPORT_SESSION_EXPIRED:
            self._raise_unavailable(
                "grid_profile_session_expired",
                "The Enphase session has expired.",
            )
        if not self.write_access_available:
            self._raise_unavailable(
                "grid_profile_installer_required",
                "Enphase denied permission to change the Grid Profile.",
            )
        if self.write_retry_active:
            self._raise_unavailable(
                "grid_profile_apply_failed",
                "Enphase requested a delay before retrying the Grid Profile change.",
            )

    async def _async_prepare_control_auth(
        self, *, still_requested: Callable[[], bool] | None = None
    ) -> None:
        try:
            await self._async_prepare_activation_auth(still_requested=still_requested)
        except ActivationSessionExpired:
            raise
        except (ActivationAccessDenied, ActivationSettingsRetryError):
            # The authenticated endpoint decides access independently of Settings.
            return

    def _clear_pending_profile(self) -> None:
        self._entry_writes().pending = None
        self._cancel_pending_expiry()
        task = self._pending_refresh_task
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()
        self._pending_refresh_task = None

    def _set_pending_profile(
        self, profile_id: str, serial: str, *, explicit: bool
    ) -> None:
        self._entry_writes().pending = _GridProfileIntent(
            profile_id, serial, explicit, time.monotonic()
        )

    def _track_uncertain_profile_change(self, profile_id: str) -> None:
        if (controls := getattr(self.coordinator, "control_updates", None)) is not None:
            controls.record_uncertain_delivery("grid_profile")
        if self._runtime_active():
            self._start_pending_refresh(profile_id)
        self._publish_state_update()

    def cancel_pending_refresh(self) -> None:
        """Cancel background pending-profile work owned by this runtime."""

        self._cancel_pending_expiry()
        task = self._pending_refresh_task
        if task is not None and not task.done():
            task.cancel()
        self._pending_refresh_task = None

    def _cancel_pending_expiry(self) -> None:
        if (cancel := self._cancel_inherited_intent_expiry) is not None:
            self._cancel_inherited_intent_expiry = None
            cancel()

    async def _async_poll_pending_profile(self, profile_id: str) -> None:
        deadline = time.monotonic() + self._pending_poll_window_s
        try:
            while (
                self.pending_profile_id
                and self.support_state != SUPPORT_SESSION_EXPIRED
                and _profile_id_for_compare(self.pending_profile_id)
                == _profile_id_for_compare(profile_id)
                and time.monotonic() < deadline
            ):
                await asyncio.sleep(self._pending_poll_interval_s)
                if (
                    not self.pending_profile_id
                    or self.support_state == SUPPORT_SESSION_EXPIRED
                ):
                    break
                if time.monotonic() >= deadline:
                    break
                await self.async_refresh_device_status(force=False)
        finally:
            if self._pending_refresh_task is asyncio.current_task():
                self._pending_refresh_task = None

    def _start_pending_refresh(self, profile_id: str) -> None:
        self.cancel_pending_refresh()
        hass = getattr(self.coordinator, "hass", None)
        create_task = getattr(hass, "async_create_task", None)
        if not callable(create_task):
            return
        task = create_task(
            self._async_poll_pending_profile(profile_id),
            name=f"{DOMAIN}_grid_profile_pending_refresh",
        )
        self._pending_refresh_task = task

    async def async_apply_staged(self) -> dict[str, object]:
        return await self.async_apply_grid_profile(
            self.staged_profile_id,
            region_code=self.staged_region_code,
        )

    async def async_apply_grid_profile(
        self,
        profile_id: str | None,
        *,
        region_code: str | None = None,
        gateway_serial: str | None = None,
        expected_primary_serial: str | None = None,
    ) -> dict[str, object]:
        """Apply one grid profile while serializing writes for this site."""

        writes = self._entry_writes()
        async with writes.lock:
            if writes.pending is not None:
                self._raise_unavailable(
                    "control_change_pending",
                    "A Grid Profile change is awaiting confirmation.",
                )
            result = await self._async_apply_grid_profile_locked(
                profile_id,
                region_code=region_code,
                gateway_serial=gateway_serial,
                expected_primary_serial=expected_primary_serial,
            )
            intent = writes.pending
            assert intent is not None
        task = asyncio.current_task()
        assert task is not None
        if self._runtime_active() and not task.cancelling():
            self._start_pending_refresh(intent.profile_id)
            if not self._status_readers and not self.write_retry_active:
                try:
                    await self.async_refresh_device_status(
                        force=False, settings_refreshed=True
                    )
                except asyncio.CancelledError:
                    if self._runtime_active():
                        raise
        refreshed_target = self.gateway_targets.get(intent.gateway_serial)
        if writes.pending is not intent:
            result["selected_profile_id"] = result["profile_id"]
        elif refreshed_target is not None:
            result["selected_profile_id"] = refreshed_target.current_profile_id
        return result

    @tracked_control("grid_profile", arguments=("profile_id",))
    async def _async_apply_grid_profile_locked(
        self,
        profile_id: str | None,
        *,
        region_code: str | None = None,
        gateway_serial: str | None = None,
        expected_primary_serial: str | None = None,
    ) -> dict[str, object]:
        self._require_apply_access()
        strict_region = _clean_upper(region_code)
        if strict_region and self.region_for_code(strict_region) is None:
            self._raise_unavailable(
                "grid_profile_region_invalid",
                "Selected grid profile region is not available.",
            )
        profile = (
            self.profile_for_id_in_region(profile_id, strict_region)
            if strict_region
            else self.profile_for_id(profile_id)
        )
        lookup_region = (
            strict_region or self.site_region_code or self.staged_region_code
        )
        if profile is None and self.region_for_code(lookup_region) is not None:
            await self.async_load_profiles(
                region_code=lookup_region,
                commonly_used=True,
                force=True,
            )
            profile = self.profile_for_id_in_region(profile_id, lookup_region)
            if profile is None:
                await self.async_load_profiles(
                    region_code=lookup_region,
                    commonly_used=False,
                    force=True,
                )
                profile = self.profile_for_id_in_region(profile_id, lookup_region)
            self._require_apply_access()
        if profile is None:
            self._raise_unavailable(
                "grid_profile_profile_invalid",
                "Selected grid profile is not available for this site country and region.",
            )
        selected_target = self._target_for_serial(gateway_serial)
        if selected_target is None or (
            expected_primary_serial is not None
            and selected_target.serial_num != expected_primary_serial
        ):
            self._raise_unavailable(
                "grid_profile_gateway_required",
                "Changing the Grid Profile requires a verified Gateway and known system configuration.",
            )
        dispatched = False
        writes = self._entry_writes()
        auth_revision: int | None = None
        try:
            await self._async_prepare_control_auth()
        except EnlightenReadSuperseded:
            self._require_apply_access()
            self._raise_unavailable(
                "grid_profile_unavailable", "Grid profile control is unavailable."
            )
        except (
            aiohttp.ClientError,
            TimeoutError,
            OptionalEndpointUnavailable,
            UpdateFailed,
            Unauthorized,
        ) as err:
            self._raise_apply_error(err, dispatched=False, auth_revision=None)

        async with self._lock:
            self._require_apply_access()
            target = self._target_for_serial(gateway_serial)
            if target is None or target.serial_num != selected_target.serial_num:
                self._raise_unavailable(
                    "grid_profile_gateway_required",
                    "Changing the Grid Profile requires the same verified Gateway.",
                )

            def authorize_dispatch() -> None:
                nonlocal dispatched
                self._require_apply_access()
                if auth_revision != getattr(
                    self.client, "activation_auth_revision", None
                ):
                    self._raise_unavailable(
                        "grid_profile_apply_failed",
                        "Enphase credentials changed before submission.",
                    )
                catalog_profile = self.profile_for_id_in_region(
                    profile.profile_id, profile.state
                )
                if (
                    self.country_code != profile.country
                    or self.region_for_code(profile.state) is None
                    or catalog_profile is None
                    or catalog_profile.profile_id != profile.profile_id
                ):
                    self._raise_unavailable(
                        "grid_profile_profile_invalid",
                        "Selected grid profile is not available for this site country and region.",
                    )
                if self._target_for_serial(
                    gateway_serial
                ) != target or not self._matches_write_inventory(
                    target, explicit=gateway_serial is not None
                ):
                    self._raise_unavailable(
                        "grid_profile_gateway_required",
                        "Changing the Grid Profile requires the same verified Gateway.",
                    )
                dispatched = True
                writes.submitting = True
                self._set_pending_profile(
                    profile.profile_id,
                    target.serial_num,
                    explicit=gateway_serial is not None,
                )

            if not self._matches_write_inventory(
                target, explicit=gateway_serial is not None
            ):
                self._raise_unavailable(
                    "grid_profile_gateway_required",
                    "Changing the Grid Profile requires the same verified Gateway.",
                )
            runtime = getattr(self.coordinator, "control_updates", None)
            if runtime:
                runtime.set_requested(
                    "grid_profile",
                    {
                        "profile_id": profile.profile_id,
                        "gateway_serial": target.serial_num,
                    },
                )
            auth_revision = getattr(self.client, "activation_auth_revision", None)
            try:
                acknowledgement = await self.client.async_apply_grid_profile(
                    gateway_serial=target.serial_num,
                    part_num=target.part_num,
                    ensemble_envoy=target.ensemble_envoy,
                    profile_id=profile.profile_id,
                    before_write=authorize_dispatch,
                )
                if isinstance(acknowledgement, GridProfileApplyAcknowledgement):
                    self._defer_write_retry(acknowledgement.retry_after_s)
            except asyncio.CancelledError as err:
                if dispatched:
                    response = err.__cause__
                    if isinstance(response, aiohttp.ClientResponseError):
                        self._remember_write_retry(response)
                    if isinstance(response, UnclassifiedForbiddenResponse):
                        self._clear_pending_profile()
                        self._publish_state_update()
                    else:
                        self._track_uncertain_profile_change(profile.profile_id)
                raise
            except (
                aiohttp.ClientConnectionError,
                aiohttp.ClientPayloadError,
                TimeoutError,
            ) as err:
                if not dispatched:
                    self._raise_apply_error(
                        err, dispatched=False, auth_revision=auth_revision
                    )
                self._raise_uncertain_profile_change(profile.profile_id, err)
            except (
                aiohttp.ClientError,
                OptionalEndpointUnavailable,
                UpdateFailed,
                Unauthorized,
            ) as err:
                if dispatched and (
                    _is_activation_server_error(err)
                    or isinstance(err, ActivationWriteOutcomeUnknown)
                    or (
                        isinstance(err, aiohttp.ClientResponseError)
                        and not provider_status_received(err)
                    )
                ):
                    self._remember_write_retry(err)
                    self._note_activation_failure(ACTIVATION_GRID_PROFILE_FAMILY, err)
                    self._raise_uncertain_profile_change(profile.profile_id, err)
                if dispatched:
                    self._clear_pending_profile()
                self._raise_apply_error(
                    err, dispatched=dispatched, auth_revision=auth_revision
                )
            finally:
                if dispatched:
                    writes.submitting = False
            if not dispatched:
                self._raise_unavailable(
                    "grid_profile_apply_failed",
                    "The Grid Profile request completed without dispatch approval.",
                )
        return {
            "success": True,
            "profile_id": profile.profile_id,
            "profile_name": profile.name,
            "selected_profile_id": target.current_profile_id,
            "requested_profile_id": profile.profile_id,
            "cloud_apply_status": "accepted",
        }

    def _raise_uncertain_profile_change(
        self, profile_id: str, err: Exception
    ) -> NoReturn:
        self._track_uncertain_profile_change(profile_id)
        raise ServiceValidationError(
            "A Grid Profile change is awaiting confirmation.",
            translation_domain=DOMAIN,
            translation_key="control_change_pending",
        ) from err

    def _remember_write_retry(self, err: Exception) -> None:
        if delay := retry_after_delay(err):
            self._defer_write_retry(delay)

    def _defer_write_retry(self, delay: float) -> None:
        writes = self._entry_writes()
        writes.write_retry_at = max(writes.write_retry_at, time.monotonic() + delay)

    def _raise_apply_error(
        self, err: Exception, *, dispatched: bool, auth_revision: int | None
    ) -> NoReturn:
        key = "grid_profile_apply_failed"
        message = "Grid profile apply failed."
        self._remember_write_retry(err)
        if isinstance(err, ActivationSessionExpired):
            if not dispatched or auth_revision == getattr(
                self.client, "activation_auth_revision", None
            ):
                self._record_activation_failure(err)
            key = "grid_profile_session_expired"
            message = "The Enphase session has expired."
        elif (
            dispatched
            and isinstance(err, ActivationAccessDenied)
            and getattr(err.__cause__, "status", 403) == 403
        ):
            self._write_denied_revision = auth_revision
            self._write_denied_until = (
                time.monotonic() + GRID_PROFILE_WRITE_DENIAL_TTL_S
            )
            key = "grid_profile_installer_required"
            message = "Enphase denied permission to change the Grid Profile."
        else:
            self._note_activation_failure(ACTIVATION_GRID_PROFILE_FAMILY, err)
        self._publish_state_update()
        raise ServiceValidationError(
            message, translation_domain=DOMAIN, translation_key=key
        ) from err

    def diagnostics(self) -> dict[str, object]:
        profiles = self.filtered_profiles()
        return {
            "support_state": self.support_state,
            "country_code": self.country_code,
            "site_region_code": self.site_region_code,
            "region_count": len(self.regions),
            "staged_region_code": self.staged_region_code,
            "staged_commonly_used": self.staged_commonly_used,
            "profile_count": len(profiles),
            "pending_profile": bool(self.pending_profile_id),
            "write_permission_denied": self._write_access_denied(),
            "gateway_target_count": len(self.gateway_targets),
            "profiles": [
                {
                    "profile_id": "[redacted]",
                    "name": profile.name,
                    "group": profile.group,
                    "pel_enabled": profile.pel_enabled,
                }
                for profile in profiles[:20]
            ],
        }
