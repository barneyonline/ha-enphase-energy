"""Immutable publication state for the Enphase coordinator."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Mapping, cast

from .auth_refresh_state import AuthRefreshSnapshot
from .const import (
    EVSE_AMP_SUMMARY_VALID_UNTIL,
    EVSE_POWER_VALID_UNTIL,
    EVSE_STATUS_VALID_UNTIL,
    EVSE_SUMMARY_READ_FIELDS,
)
from .ev_battery_preferences import EVBatteryPreferenceSnapshot
from .evse_state import EvseControlSnapshot
from .feature_snapshot import FeatureSnapshot
from .current_power_runtime import CurrentPowerSample
from .evse_feature_flags_runtime import EvseFeatureFlagsSnapshot
from .snapshot_helpers import freeze_snapshot_mapping
from .state_models import AIOptimisationSettings
from .vpp_runtime import VppSnapshot

type ChargerPayload = Mapping[str, object]
type ChargerPayloads = Mapping[str, ChargerPayload]


_ACQUISITION_FIELDS = {
    "fetched_at_utc",
    EVSE_AMP_SUMMARY_VALID_UNTIL,
    EVSE_POWER_VALID_UNTIL,
    EVSE_STATUS_VALID_UNTIL,
    *(keys.valid_until for keys in EVSE_SUMMARY_READ_FIELDS.values()),
}


def freeze_charger_data(
    data: Mapping[str, Mapping[str, object]],
) -> ChargerPayloads:
    """Freeze semantic charger data once, excluding acquisition-only metadata."""

    return cast(
        ChargerPayloads,
        freeze_snapshot_mapping(
            {
                str(serial): {
                    key: value
                    for key, value in payload.items()
                    if key not in _ACQUISITION_FIELDS
                }
                for serial, payload in data.items()
            }
        ),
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
    enrichment_freshness: tuple[datetime | None, ...] = field(default=(), compare=False)
    revision: int = field(default=0, compare=False)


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
