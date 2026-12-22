"""Immutable publication state for the Enphase coordinator."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from types import MappingProxyType
from typing import TYPE_CHECKING, Mapping

from .auth_refresh_state import AuthRefreshSnapshot
from .const import (
    EVSE_AMP_SUMMARY_VALID_UNTIL,
    EVSE_POWER_VALID_UNTIL,
    EVSE_STATUS_VALID_UNTIL,
    EVSE_SUMMARY_READ_FIELDS,
)
from .ev_battery_preferences import EVBatteryPreferenceSnapshot
from .evse_state import EvseControlSnapshot
from .evse_status_health import EvseStatusObservation
from .feature_snapshot import FeatureSnapshot
from .current_power_runtime import CurrentPowerSample
from .evse_feature_flags_runtime import EvseFeatureFlagsSnapshot
from .snapshot_helpers import freeze_snapshot_value, matches_frozen_snapshot
from .summary_fallback import REPORT_UNTIL, SUMMARY_UNTIL, LATEST_REPORT
from .state_models import AIOptimisationSettings, EndpointFamilyHealth
from .vpp_runtime import VppSnapshot

if TYPE_CHECKING:
    from .heatpump_runtime import HeatpumpEntityFreshness


type ChargerPayload = Mapping[str, object]
type ChargerPayloads = Mapping[str, ChargerPayload]


_ACQUISITION_FIELDS = {
    "fetched_at_utc",
    REPORT_UNTIL,
    SUMMARY_UNTIL,
    LATEST_REPORT,
    EVSE_AMP_SUMMARY_VALID_UNTIL,
    EVSE_POWER_VALID_UNTIL,
    EVSE_STATUS_VALID_UNTIL,
    *(keys.valid_until for keys in EVSE_SUMMARY_READ_FIELDS.values()),
}


def _freeze_charger_payload(
    payload: ChargerPayload, previous: ChargerPayload | None
) -> ChargerPayload:
    """Detach changed fields and keep previously frozen values that still match."""
    frozen = {}
    for key, value in payload.items():
        if key in _ACQUISITION_FIELDS:
            continue
        if (
            previous is not None
            and key in previous
            and matches_frozen_snapshot(value, previous[key])
        ):
            frozen[key] = previous[key]
        else:
            frozen[key] = freeze_snapshot_value(value)
    if (
        previous is not None
        and len(frozen) == len(previous)
        and all(
            key in previous and value is previous[key] for key, value in frozen.items()
        )
    ):
        return previous
    return MappingProxyType(frozen)


def freeze_charger_data(
    data: Mapping[str, Mapping[str, object]],
    *,
    previous: ChargerPayloads | None = None,
) -> ChargerPayloads:
    """Detach semantic charger data, reusing unchanged portions of the last snapshot."""
    cached = previous or {}
    chargers = {
        str(serial): _freeze_charger_payload(payload, cached.get(str(serial)))
        for serial, payload in data.items()
    }
    if (
        previous is not None
        and len(chargers) == len(previous)
        and all(payload is previous.get(serial) for serial, payload in chargers.items())
    ):
        return previous
    return MappingProxyType(chargers)


def _endpoint_family_publication_flags(
    state: EndpointFamilyHealth,
) -> tuple[object, ...]:
    return (
        state.consecutive_failures,
        state.last_status,
        state.cooldown_active,
        state.support_state,
        state.degraded,
        state.partial_success,
        state.using_cached_data,
        state.cache_stale,
    )


_DEFAULT_ENDPOINT_PUBLICATION_FLAGS = _endpoint_family_publication_flags(
    EndpointFamilyHealth()
)


def freeze_endpoint_health(
    families: tuple[tuple[str, EndpointFamilyHealth], ...],
) -> tuple[tuple[str, tuple[object, ...]], ...]:
    """Capture visible health flags without distinguishing untouched family entries."""
    return tuple(
        (family, flags)
        for family, state in families
        if (flags := _endpoint_family_publication_flags(state))
        != _DEFAULT_ENDPOINT_PUBLICATION_FLAGS
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class CloudDiagnosticObservation:
    """Cloud diagnostics shown by entities during enrichment."""

    last_success_utc: datetime | None = None
    last_failure_utc: datetime | None = None
    latency_ms: int | None = None
    backoff_ends_utc: datetime | None = None
    evse_status: EvseStatusObservation = field(default_factory=EvseStatusObservation)
    endpoint_failures: tuple[tuple[str, str | None, datetime | None], ...] = ()
    failure_description: str | None = None
    failure_response: str | None = None
    failure_source: str | None = None
    failure_endpoint: str | None = None
    payload_failure_kind: str | None = None
    payload_using_stale: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class EnrichmentState:
    """Entity-visible observations kept out of routine poll equality."""

    tariff_billing_utc: datetime | None = None
    tariff_rates_utc: datetime | None = None
    system_events_utc: datetime | None = None
    heatpump: HeatpumpEntityFreshness | None = None
    cloud_diagnostics: CloudDiagnosticObservation = field(
        default_factory=CloudDiagnosticObservation
    )


@dataclass(frozen=True, slots=True)
class IntegrationSnapshot:
    """State used to decide whether coordinator listeners need an update.

    ``revision`` is observational metadata and is deliberately excluded from
    equality. Equality is based on the normalized charger payload and explicit
    runtime-manager state, so an unchanged cloud response no longer hides a
    manager-owned state transition.
    """

    chargers: ChargerPayloads
    evse_feature_flags: EvseFeatureFlagsSnapshot
    current_power: CurrentPowerSample = field(compare=False)
    vpp: VppSnapshot = field(default_factory=VppSnapshot)
    evse: EvseControlSnapshot = field(default_factory=EvseControlSnapshot)
    charge_mode_readbacks: tuple[tuple[str, str | None], ...] = ()
    evse_control_readiness: frozenset[tuple[str, str]] = frozenset()
    evse_summary_readiness: frozenset[tuple[str, str]] = frozenset()
    ev_battery_preference: EVBatteryPreferenceSnapshot = field(
        default_factory=EVBatteryPreferenceSnapshot
    )
    ai_optimisation_settings: AIOptimisationSettings = field(
        default_factory=AIOptimisationSettings
    )
    auth: AuthRefreshSnapshot = field(default_factory=AuthRefreshSnapshot)
    health: tuple[object, ...] = ()
    locked_ai_reserve_edit_range: tuple[int, int] | None = None
    battery_configuration_profile: str | None = None
    features: FeatureSnapshot = field(default_factory=FeatureSnapshot)
    runtime_revisions: tuple[tuple[str, int], ...] = ()
    # Stage publication preserves these freshness transitions independently of
    # the regular coordinator's poll equality.
    enrichment_state: EnrichmentState = field(
        default_factory=EnrichmentState, compare=False
    )
    revision: int = field(default=0, compare=False)

    def matches_enrichment(self, other: IntegrationSnapshot) -> bool:
        """Compare the fields a warmup dispatch can change for listeners."""
        return (
            self == other
            and self.current_power == other.current_power
            and self.enrichment_state == other.enrichment_state
        )


class CoordinatorData(dict[str, dict[str, object]]):
    """Dictionary-compatible coordinator data with aggregate equality.

    Entity platforms and compatibility tests still receive the historical dict
    interface while Home Assistant compares the complete integration snapshot.
    """

    __slots__ = ("snapshot",)

    def __init__(
        self,
        data: Mapping[str, Mapping[str, object]],
        snapshot: IntegrationSnapshot,
    ) -> None:
        super().__init__((str(key), dict(value)) for key, value in data.items())
        self.snapshot = snapshot

    def __eq__(self, other: object) -> bool:
        if isinstance(other, CoordinatorData):
            return self.snapshot == other.snapshot
        return super().__eq__(other)

    def __ne__(self, other: object) -> bool:
        return not self == other
