"""Tests for aggregate coordinator publication state."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from custom_components.enphase_ev.current_power_runtime import CurrentPowerSample
from custom_components.enphase_ev.evse_feature_flags_runtime import (
    EvseFeatureFlagsSnapshot,
)
from custom_components.enphase_ev.integration_snapshot import (
    CoordinatorData,
    IntegrationSnapshot,
    freeze_charger_data,
)
from custom_components.enphase_ev.snapshot_helpers import freeze_snapshot_value
from custom_components.enphase_ev.const import (
    OPT_VPP_EVENTS_ENABLED,
)
from tests.components.enphase_ev.random_ids import RANDOM_SERIAL
from custom_components.enphase_ev.vpp_runtime import VppEvent


def test_newer_charge_mode_evidence_changes_snapshot_without_clock_churn(
    coordinator_factory,
):
    coord = coordinator_factory()
    coord.set_charge_mode_cache(RANDOM_SERIAL, "MANUAL_CHARGING")
    now = datetime.now(UTC)
    row = {
        "charge_mode": "SCHEDULED_CHARGING",
        "charge_mode_source": "explicit_status",
    }
    runtime = coord.evse_runtime
    runtime.record_charge_mode_status(
        RANDOM_SERIAL, ("SCHEDULED_CHARGING",), now - timedelta(seconds=5)
    )
    old = coord._build_integration_snapshot({RANDOM_SERIAL: row})
    later_sample = now + timedelta(seconds=5)
    runtime.record_charge_mode_status(
        RANDOM_SERIAL, ("SCHEDULED_CHARGING",), later_sample, sampled_at=later_sample
    )
    new = coord._build_integration_snapshot({RANDOM_SERIAL: row})
    later_sample = now + timedelta(seconds=10)
    runtime.record_charge_mode_status(
        RANDOM_SERIAL, ("SCHEDULED_CHARGING",), later_sample, sampled_at=later_sample
    )
    runtime.record_charge_mode_status(
        RANDOM_SERIAL, ("MANUAL_CHARGING",), now + timedelta(seconds=1)
    )
    same_mode = coord._build_integration_snapshot({RANDOM_SERIAL: row})

    assert old.chargers == new.chargers
    assert old.charge_mode_readbacks == ((RANDOM_SERIAL, "MANUAL_CHARGING"),)
    assert new.charge_mode_readbacks == ((RANDOM_SERIAL, "SCHEDULED_CHARGING"),)
    assert old != new
    assert same_mode == new

    runtime.prune_serial_runtime_state(())
    assert (
        runtime.latest_charge_mode_readback(RANDOM_SERIAL, observed_only=True) is None
    )


def test_preserved_scheduler_preference_cannot_inherit_status_timestamp(
    coordinator_factory,
):
    coord = coordinator_factory()
    coord.set_charge_mode_cache(RANDOM_SERIAL, "MANUAL_CHARGING")
    row = {
        "charge_mode": "SMART_CHARGING",
        "charge_mode_source": "explicit_status",
        "charge_mode_explicit_solar": True,
        "charge_mode_pref": "SCHEDULED_CHARGING",
        "charge_mode_pref_source": "scheduler_endpoint",
    }

    sampled = datetime.now(UTC) + timedelta(seconds=1)
    coord.evse_runtime.record_charge_mode_status(
        RANDOM_SERIAL, ("SMART_CHARGING",), sampled, sampled_at=sampled
    )
    readback = coord.evse_runtime.latest_charge_mode_readback(RANDOM_SERIAL, row=row)

    assert readback == "SMART_CHARGING"


def _snapshot(
    *,
    power: float | None = None,
    runtime_revisions: tuple[tuple[str, int], ...] = (),
    revision: int = 1,
) -> IntegrationSnapshot:
    return IntegrationSnapshot(
        chargers=freeze_charger_data({"EVSE-1": {"charging": False}}),
        evse_feature_flags=EvseFeatureFlagsSnapshot(
            payload=None,
            site_feature_flags={},
            charger_feature_flags_by_serial={},
            charger_serial_count=0,
        ),
        current_power=CurrentPowerSample(w=power),
        runtime_revisions=runtime_revisions,
        revision=revision,
    )


def test_snapshot_is_read_only_and_revision_is_not_update_equality() -> None:
    first = _snapshot(revision=1)
    second = _snapshot(revision=2)

    assert first == second
    with pytest.raises(TypeError):
        first.chargers["EVSE-1"]["charging"] = True  # type: ignore[index]


def test_snapshot_recursively_freezes_nested_charger_data() -> None:
    source = {"EVSE-1": {"nested": {"values": [1, 2]}}}
    frozen = freeze_charger_data(source)
    source["EVSE-1"]["nested"] = {"values": [3]}

    nested = frozen["EVSE-1"]["nested"]
    assert nested == {"values": (1, 2)}
    with pytest.raises(TypeError):
        nested["other"] = True  # type: ignore[index,operator]

    assert freeze_snapshot_value({1, 2}) == frozenset({1, 2})


def test_charger_snapshot_reuses_unchanged_fields_and_detaches_mutation() -> None:
    sessions = [{"energy_kwh": 1.25}]
    initial = {
        "EVSE-1": {"charging": False, "sessions": sessions, "fetched_at_utc": "old"},
        "EVSE-2": {"charging": False, "legacy": 1},
    }
    first = freeze_charger_data(initial)
    initial["EVSE-1"]["fetched_at_utc"] = "new"
    assert freeze_charger_data(initial, previous=first) is first

    initial["EVSE-1"]["charging"] = True
    initial["EVSE-2"]["status"] = "idle"
    del initial["EVSE-2"]["legacy"]
    updated = freeze_charger_data(initial, previous=first)
    assert updated["EVSE-1"]["sessions"] is first["EVSE-1"]["sessions"]
    assert updated["EVSE-1"]["charging"] is True
    assert updated["EVSE-2"] == {"charging": False, "status": "idle"}

    sessions[0]["energy_kwh"] = 2.5
    del initial["EVSE-2"]
    changed = freeze_charger_data(initial, previous=updated)
    assert changed["EVSE-1"]["sessions"] == ({"energy_kwh": 2.5},)
    assert updated["EVSE-1"]["sessions"] == ({"energy_kwh": 1.25},)
    assert list(changed) == ["EVSE-1"]


def test_coordinator_data_preserves_dict_api_and_uses_aggregate_equality() -> None:
    first = CoordinatorData({"EVSE-1": {"charging": False}}, _snapshot())
    runtime_changed = CoordinatorData(
        {"EVSE-1": {"charging": False}},
        _snapshot(runtime_revisions=(("grid_profile", 1),), revision=2),
    )

    assert first == {"EVSE-1": {"charging": False}}
    assert first != runtime_changed
    assert first["EVSE-1"]["charging"] is False


def test_runtime_snapshots_drive_coordinator_publication(coordinator_factory) -> None:
    coord = coordinator_factory()
    data = {"EVSE-1": {"charging": False}}

    coord.async_set_updated_data(data)
    first = coord.integration_snapshot
    assert first is not None
    assert first.revision == 1

    coord.async_set_updated_data(data)
    unchanged = coord.integration_snapshot
    assert unchanged is not None
    assert unchanged.revision == 1

    coord.current_power_runtime.replace_snapshot(
        w=123.0,
        sample_utc=datetime.now(UTC),
    )
    coord.publish_runtime_state_update("current_power")
    changed = coord.integration_snapshot
    assert changed is not None
    assert changed.revision == 2
    assert changed.current_power.w == 123.0
    assert coord.current_power_snapshot.w == 123.0
    assert changed.runtime_revisions == (("current_power", 1),)


def test_evse_feature_flag_runtime_snapshot_is_detached(coordinator_factory) -> None:
    coord = coordinator_factory()
    runtime = coord.evse_feature_flags_runtime
    runtime.replace_payload({"data": {}})
    runtime.replace_site_feature_flags({"remote_start": True})
    runtime.replace_charger_feature_flags({"EVSE-1": {"plug_and_charge": False}})

    snapshot = coord.evse_feature_flags_snapshot
    runtime.replace_site_feature_flags({})

    assert snapshot.site_feature_flags == {"remote_start": True}
    with pytest.raises(TypeError):
        snapshot.site_feature_flags["other"] = True  # type: ignore[index]


def test_vpp_snapshot_changes_publish_without_charger_changes(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord.config_entry = SimpleNamespace(options={OPT_VPP_EVENTS_ENABLED: True})
    coord.async_set_updated_data(dict(coord.data))
    first_revision = coord.integration_snapshot.revision
    now = datetime.now(UTC)
    coord.vpp_runtime._enrollment_state = "enrolled"  # noqa: SLF001
    coord.vpp_runtime._events_last_success_mono = 1e30  # noqa: SLF001
    coord.vpp_runtime._events = (  # noqa: SLF001
        VppEvent(
            fingerprint="safe",
            start=now,
            end=now + timedelta(hours=1),
            event_type="battery_discharge",
            subtype="Discharge_To_Load_Grid",
            status="scheduled",
        ),
    )

    coord.async_set_updated_data(dict(coord.data))

    assert coord.integration_snapshot.revision == first_revision + 1
    assert coord.integration_snapshot.vpp.events == coord.vpp_runtime.events


def test_migrated_state_compatibility_before_runtime_construction(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    current_power_runtime = coord.__dict__.pop("current_power_runtime")
    feature_flags_runtime = coord.__dict__.pop("evse_feature_flags_runtime")
    try:
        coord._current_power_consumption_w = 50.0  # noqa: SLF001
        assert coord._current_power_consumption_w == 50.0  # noqa: SLF001

        coord._evse_feature_flags_cache_until = 42.0  # noqa: SLF001
        coord._evse_feature_flags_payload = {"data": {}}  # noqa: SLF001
        coord._evse_site_feature_flags = {"site": True}  # noqa: SLF001
        coord._evse_feature_flags_by_serial = {  # noqa: SLF001
            "EVSE-1": {"charger": True}
        }
        assert coord._evse_feature_flags_cache_until == 42.0  # noqa: SLF001
        assert coord._evse_feature_flags_payload == {"data": {}}  # noqa: SLF001
        assert coord._evse_site_feature_flags == {"site": True}  # noqa: SLF001
        assert coord._evse_feature_flags_by_serial == {  # noqa: SLF001
            "EVSE-1": {"charger": True}
        }
    finally:
        coord.__dict__["current_power_runtime"] = current_power_runtime
        coord.__dict__["evse_feature_flags_runtime"] = feature_flags_runtime


def test_feature_flag_snapshot_supports_legacy_coordinator_shape() -> None:
    coord = SimpleNamespace(
        _evse_feature_flags_payload={"meta": {}},
        _evse_site_feature_flags={"site": True},
        _evse_feature_flags_by_serial={"EVSE-1": {"charger": True}},
    )

    snapshot = EvseFeatureFlagsSnapshot.from_coordinator(coord)  # type: ignore[arg-type]

    assert snapshot.payload == {"meta": {}}
    assert snapshot.site_feature_flags == {"site": True}
    assert snapshot.charger_serial_count == 1
