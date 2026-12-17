"""Site-level lifetime energy sensors and parsing."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from functools import partial
import logging
from sys import float_info
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.const import UnitOfEnergy, UnitOfPower
from homeassistant.exceptions import HomeAssistantError

from custom_components.enphase_ev import energy as energy_mod
from custom_components.enphase_ev import sensor as sensor_mod
from custom_components.enphase_ev.api import SiteEnergyUnavailable
from custom_components.enphase_ev.api_parsers import (
    normalize_lifetime_energy_payload,
)
from custom_components.enphase_ev.const import DIRECTIONAL_BATTERY_ENERGY_FIELDS
from custom_components.enphase_ev.coordinator import EnphaseCoordinator
from custom_components.enphase_ev.directional_battery_energy import (
    DirectionalBatteryEnergy,
    _BatteryHistory,
    directional_battery_store,
)
from custom_components.enphase_ev.energy import (
    EnergyManager,
    LifetimeGuardState,
    SiteEnergyFlow,
)
from custom_components.enphase_ev.power_validation import site_power_sample_is_plausible
from custom_components.enphase_ev.sensor import (
    EnphaseBatteryPowerSensor,
    EnphaseGridPowerSensor,
    EnphaseSiteConsumptionPowerSensor,
    EnphaseSiteEnergySensor,
    _SiteConsumptionPowerRestoreData,
    _SiteEnergyRestoreData,
    _SiteLifetimePowerRestoreData,
    _lifetime_energy_delta,
)

from .device_info_helpers import device_info_fields


def _directional_battery_totals(manager, payload, source, *, for_power=False):
    energy, power = manager._directional_battery_observations(
        payload, source, energy=not for_power, power=for_power
    )
    return power.totals if for_power else energy.totals


def _assemble_directional_site_energy(manager, payload, *, for_power=False):
    source = manager._parse_site_energy_timestamp(
        payload.get("last_report_date"), require_time=True
    )
    return manager._aggregate_site_energy(
        payload,
        directional_totals=_directional_battery_totals(
            manager, payload, source, for_power=for_power
        ),
    )


@pytest.fixture
def directional_battery_payload() -> dict[str, object]:
    """Model common historical gaps, measured zeros and a partial current day."""
    return {
        "start_date": "2023-11-12",
        "last_report_date": 1_700_000_001,
        "update_pending": False,
        "charge": [None, 3510, 522],
        "discharge": [None, 1301, 902],
        "grid_battery": [None, 2750, 202],
        "solar_battery": [None, 750, 320],
        "battery_home": [None, 1300, 900],
        "battery_grid": [None, 0, 0],
    }


def test_site_energy_directional_battery_totals(
    coordinator_factory, directional_battery_payload
) -> None:
    manager = coordinator_factory().energy
    parsed = _assemble_directional_site_energy(manager, directional_battery_payload)
    assert parsed is not None
    flows, _ = parsed
    expected = {
        "battery_energy_from_grid": 2.952,
        "battery_energy_from_solar": 1.070,
        "battery_energy_to_home": 2.2,
        "battery_energy_to_grid": 0.0,
    }
    for flow, field in DIRECTIONAL_BATTERY_ENERGY_FIELDS.items():
        assert flows[flow].value_kwh == pytest.approx(expected[flow])
        assert flows[flow].fields_used == [field]
        assert flows[flow].bucket_count == 2
        assert flows[flow].source_unit == "Wh"
        assert flows[flow].interval_minutes == 1440
    assert flows["battery_charge"].value_kwh == 4.032
    assert flows["battery_charge"].interval_minutes == 5.0
    assert flows["battery_discharge"].value_kwh == 2.203


@pytest.mark.parametrize("has_aggregates", [False, True])
@pytest.mark.parametrize("has_activity", [False, True])
def test_directional_battery_zero_history_requires_observations(
    coordinator_factory, has_aggregates, has_activity
) -> None:
    payload = {
        "start_date": "2023-11-14",
        "last_report_date": 1_700_000_001,
        **dict.fromkeys(DIRECTIONAL_BATTERY_ENERGY_FIELDS.values(), [0]),
    }
    discharge = 375 if has_activity else 0
    payload["battery_home"] = [discharge]
    if has_aggregates:
        payload.update(charge=[0], discharge=[discharge])
    parsed = _assemble_directional_site_energy(coordinator_factory().energy, payload)
    assert parsed is not None
    flows, _ = parsed
    directions = flows.keys() & DIRECTIONAL_BATTERY_ENERGY_FIELDS.keys()
    assert len(directions) == (4 if has_aggregates and has_activity else 0)
    assert all(
        flows[key].value_kwh == (0.375 if key == "battery_energy_to_home" else 0.0)
        for key in directions
    )


@pytest.mark.parametrize("leading_total", [None, 0])
def test_directional_battery_allows_leading_zero_and_null_history(
    coordinator_factory, leading_total
) -> None:
    payload = {
        "start_date": "2023-11-12",
        "last_report_date": 1_700_000_001,
        "grid_battery": [0, None, 441],
        "solar_battery": [0, None, 0],
        "battery_home": [0, None, 221],
        "battery_grid": [0, None, 0],
        "charge": [leading_total, None, 443],
        "discharge": [leading_total, None, 221],
    }
    parsed = _assemble_directional_site_energy(coordinator_factory().energy, payload)
    assert parsed is not None
    assert parsed[0].keys() >= DIRECTIONAL_BATTERY_ENERGY_FIELDS.keys()


def test_directional_battery_ignores_leading_zero_as_support_for_inactive_pair(
    coordinator_factory,
) -> None:
    payload = {
        "start_date": "2023-11-13",
        "last_report_date": 1_700_000_001,
        "grid_battery": [0, 0],
        "solar_battery": [0, 0],
        "battery_home": [0, 221],
        "battery_grid": [0, 0],
        "charge": [0, None],
        "discharge": [0, 221],
    }
    flows, _ = _assemble_directional_site_energy(coordinator_factory().energy, payload)
    assert not flows.keys() & DIRECTIONAL_BATTERY_ENERGY_FIELDS.keys()
    payload["charge"] = [0, 1]
    flows, _ = _assemble_directional_site_energy(coordinator_factory().energy, payload)
    assert not flows.keys() & DIRECTIONAL_BATTERY_ENERGY_FIELDS.keys()
    payload["charge"] = [0, 0]
    flows, _ = _assemble_directional_site_energy(coordinator_factory().energy, payload)
    assert flows.keys() >= DIRECTIONAL_BATTERY_ENERGY_FIELDS.keys()


def test_directional_battery_accepts_empty_aggregate_padding(
    coordinator_factory, directional_battery_payload
) -> None:
    payload = {
        **directional_battery_payload,
        "interval_minutes": 1440,
        "charge": [None, 3510, 522, None],
        "discharge": [None, 1301, 902, None],
    }
    flows, _ = _assemble_directional_site_energy(coordinator_factory().energy, payload)
    assert flows["battery_energy_from_grid"].value_kwh == 2.952


@pytest.mark.parametrize("initial_charge", [0, 1])
def test_directional_battery_rounding_tolerance_cannot_hide_lifetime_energy(
    coordinator_factory, directional_battery_payload, initial_charge
) -> None:
    payload = {
        **directional_battery_payload,
        "charge": [initial_charge, 1, 1],
        "grid_battery": [initial_charge, 0, 0],
        "solar_battery": [0, 0, 0],
        "discharge": [1000, 1000, 1000],
        "battery_home": [1000, 1000, 1000],
        "battery_grid": [0, 0, 0],
    }
    manager = coordinator_factory().energy
    flows, _ = _assemble_directional_site_energy(manager, payload)
    assert not flows.keys() & DIRECTIONAL_BATTERY_ENERGY_FIELDS.keys()
    payload["charge"] = [initial_charge, 0, 0]
    flows, _ = _assemble_directional_site_energy(manager, payload)
    assert flows["battery_energy_from_grid"].value_kwh == initial_charge / 1000


def test_directional_battery_boolean_does_not_become_measured_zero(
    coordinator_factory, directional_battery_payload
) -> None:
    payload = normalize_lifetime_energy_payload(
        {**directional_battery_payload, "battery_grid": [None, 0, False]}
    )
    parsed = _assemble_directional_site_energy(coordinator_factory().energy, payload)
    assert parsed is not None
    assert not parsed[0].keys() & DIRECTIONAL_BATTERY_ENERGY_FIELDS.keys()


@pytest.mark.parametrize("interval", [None, 0, -15, "invalid"])
def test_directional_battery_explicit_invalid_interval_keeps_aggregates(
    coordinator_factory, directional_battery_payload, interval
) -> None:
    payload = normalize_lifetime_energy_payload(
        {**directional_battery_payload, "interval_minutes": interval}
    )
    flows, _ = _assemble_directional_site_energy(coordinator_factory().energy, payload)
    assert not flows.keys() & DIRECTIONAL_BATTERY_ENERGY_FIELDS.keys()
    assert flows["battery_charge"].value_kwh == 4.032
    assert flows["battery_charge"].interval_minutes == 5.0


@pytest.mark.parametrize(
    "overrides",
    [
        {"grid_battery": [None, None, 202]},
        {"charge": [1000, 3510, 522]},
        {
            "charge": [3510, None, 522],
            "discharge": [1301, None, 902],
            "grid_battery": [2750, None, 202],
            "solar_battery": [750, None, 320],
            "battery_home": [1300, None, 900],
            "battery_grid": [0, None, 0],
        },
    ],
)
def test_directional_energy_starts_with_today_despite_closed_gap(
    coordinator_factory, directional_battery_payload, overrides
):
    flows, _ = _assemble_directional_site_energy(
        coordinator_factory().energy, {**directional_battery_payload, **overrides}
    )
    assert [flows[key].value_kwh for key in DIRECTIONAL_BATTERY_ENERGY_FIELDS] == [
        0.202,
        0.32,
        0.9,
        0.0,
    ]


@pytest.mark.parametrize(
    "overrides",
    [
        {"solar_battery": None},
        {"battery_grid": []},
        {"solar_battery": [750, 320]},
        {"grid_battery": [None, 2750, None]},
        {"grid_battery": [None, 2750, -1]},
        {"charge": []},
        {"charge": [None, 3510, None]},
        {"charge": [None, 3510, 0]},
        {"charge": [None, 0, 0]},
        {"discharge": [None, 1301, None]},
        {
            "charge": [None, 3510, None],
            "grid_battery": [None, 2750, 0],
            "solar_battery": [None, 750, 0],
        },
        {"charge": [None, 3510, 522, 100]},
        {"discharge": [None, 1301, 902, 0]},
        {"grid_battery": [None, 2750, 40_000]},
        {"grid_battery": [None, 2750, 1], "solar_battery": [None, 750, 1]},
        {"grid_battery": [None, 2750, 40_000], "solar_battery": [None, 750, 0]},
        {
            "charge": [None, 3510, 50],
            "grid_battery": [None, 2750, 1],
            "solar_battery": [None, 750, 0],
        },
        {"battery_home": [None, 0, 0]},
        {"grid_battery": [None, 2750, 0], "solar_battery": [None, 750, 0]},
        {"grid_battery": [None, 2750, 1], "solar_battery": [None, 750, 0]},
        {"last_report_date": None},
        {"start_date": None},
        {"start_date": "2023-02-30"},
        {"update_pending": True},
        {"interval_minutes": 15},
        {"interval": 5},
    ],
)
def test_site_energy_holds_back_incomplete_directional_battery_set(
    coordinator_factory, directional_battery_payload, overrides
) -> None:
    parsed = _assemble_directional_site_energy(
        coordinator_factory().energy, {**directional_battery_payload, **overrides}
    )
    assert parsed is not None
    flows, _ = parsed
    assert not flows.keys() & DIRECTIONAL_BATTERY_ENERGY_FIELDS.keys()
    assert {"battery_charge", "battery_discharge"} <= flows.keys()


@pytest.mark.parametrize("variant", ["shifted-origin", "shorter", "lost-leading-data"])
def test_directional_battery_requires_previously_accepted_coverage(
    coordinator_factory, directional_battery_payload, variant
) -> None:
    manager = coordinator_factory().energy
    source = datetime(2023, 11, 14, 7, tzinfo=timezone.utc).timestamp()
    payload = {
        **directional_battery_payload,
        "production": [1],
        "last_report_date": source,
    }
    keys = DIRECTIONAL_BATTERY_ENERGY_FIELDS.keys()
    manager.site_energy, _ = _assemble_directional_site_energy(manager, payload)
    assert manager.site_energy.keys() >= keys
    if variant == "shifted-origin":
        incomplete = {**payload, "start_date": "2023-11-13"}
    elif variant == "shorter":
        incomplete = {
            key: (
                value[:-1] if isinstance(value, list) and key != "production" else value
            )
            for key, value in payload.items()
        }
    else:
        incomplete = {
            key: (
                [None, None, value[-1]]
                if isinstance(value, list) and len(value) == 3
                else value
            )
            for key, value in payload.items()
        }
    for timestamp in (source + 300, source + 600):
        incomplete["last_report_date"] = timestamp
        manager.site_energy, _ = _assemble_directional_site_energy(manager, incomplete)
        if variant == "lost-leading-data":
            assert manager.site_energy["battery_energy_from_grid"].value_kwh == 2.952
        else:
            assert not manager.site_energy.keys() & keys
    payload["last_report_date"] = source + 900
    manager.site_energy, _ = _assemble_directional_site_energy(manager, payload)
    assert manager.site_energy.keys() >= keys
    assert manager.site_energy["battery_energy_from_grid"].value_kwh == 2.952


@pytest.mark.parametrize("for_power", [False, True])
@pytest.mark.parametrize("corrected", [False, True])
def test_directional_battery_reconciles_across_bucket_rollover(
    coordinator_factory, directional_battery_payload, corrected, for_power
) -> None:
    manager = coordinator_factory().energy
    payload = directional_battery_payload
    keys = DIRECTIONAL_BATTERY_ENERGY_FIELDS.keys()
    manager.site_energy, _ = _assemble_directional_site_energy(
        manager, payload, for_power=for_power
    )
    assert manager.site_energy.keys() >= keys
    latest_grid, latest_solar = (102, 420) if corrected else (202, 320)
    next_payload = {
        **payload,
        "last_report_date": 1_700_086_401,
        "grid_battery": [None, 2750, latest_grid, 500],
        "solar_battery": [None, 750, latest_solar, 50],
        "charge": [None, 3510, 522, 550],
        "battery_home": [None, 1300, 900, 0],
        "battery_grid": [None, 0, 0, 100],
        "discharge": [None, 1301, 902, 100],
    }
    flows, _ = _assemble_directional_site_energy(
        manager, next_payload, for_power=for_power
    )
    assert flows["battery_energy_from_grid"].value_kwh == (
        3.352 if corrected else 3.452
    )
    assert flows["battery_energy_to_grid"].value_kwh == 0.1
    if corrected and for_power:
        # Later valid updates in the new day also qualify for power.
        next_payload.update(
            last_report_date=1_700_086_701,
            grid_battery=[None, 2750, latest_grid, 550],
            charge=[None, 3510, 522, 600],
        )
        current = manager._parse_site_energy_timestamp(
            next_payload["last_report_date"], require_time=True
        )
        assert _directional_battery_totals(
            manager, next_payload, current, for_power=True
        )


def test_directional_battery_holds_published_total_through_successive_corrections(
    coordinator_factory, directional_battery_payload
) -> None:
    manager = coordinator_factory().energy
    payload = directional_battery_payload
    keys = DIRECTIONAL_BATTERY_ENERGY_FIELDS.keys()
    assert _assemble_directional_site_energy(manager, payload)[0].keys() >= keys

    # Moving energy between days at the same report timestamp is still a revision.
    revised = {
        **payload,
        "grid_battery": [None, 2751, 201],
        "charge": [None, 3511, 521],
    }
    assert not _assemble_directional_site_energy(manager, revised)[0].keys() & keys

    for timestamp, grid_wh, expected in (
        (1_700_000_301, 190, 2.952),
        (1_700_000_601, 10, 2.952),
        (1_700_000_901, 203, 2.953),
    ):
        revised = {
            **payload,
            "last_report_date": timestamp,
            "grid_battery": [None, 2750, grid_wh],
            "charge": [None, 3510, grid_wh + 320],
        }
        flows, _ = _assemble_directional_site_energy(manager, revised)
        assert flows.keys() >= keys
        assert flows["battery_energy_from_grid"].value_kwh == expected


@pytest.mark.parametrize(("padding", "charge"), [(None, None), (0, None), (0, 1)])
def test_directional_battery_rolls_over_without_the_previous_report_day(
    coordinator_factory, padding, charge
):
    manager = coordinator_factory().energy
    counters = {
        "grid_battery": 250,
        "solar_battery": 0,
        "battery_home": 0,
        "battery_grid": 0,
        "charge": 250,
        "discharge": 0,
    }
    payload = {
        "start_date": "2023-11-14",
        "last_report_date": 1_700_000_001,
        **{field: [total] for field, total in counters.items()},
    }
    keys = DIRECTIONAL_BATTERY_ENERGY_FIELDS.keys()
    assert _assemble_directional_site_energy(manager, payload)[0].keys() >= keys

    skipped = {
        **payload,
        "last_report_date": 1_700_086_401,
        **{field: [padding, total] for field, total in counters.items()},
    }
    skipped["charge"][0] = charge
    flows, _ = _assemble_directional_site_energy(manager, skipped)
    assert flows["battery_energy_from_grid"].value_kwh == 0.5


def test_held_directional_battery_total_does_not_change_site_export(
    coordinator_factory, directional_battery_payload
):
    manager = coordinator_factory().energy
    payload = {
        **directional_battery_payload,
        "solar_grid": [None, 0, 1000],
        "battery_grid": [None, 0, 2],
    }
    manager.site_energy, _ = _assemble_directional_site_energy(manager, payload)
    assert manager.site_energy["grid_export"].value_kwh == 1.002
    flows, _ = _assemble_directional_site_energy(
        manager,
        {
            **payload,
            "last_report_date": 1_700_000_301,
            "solar_grid": [None, 0, 2000],
            "battery_grid": [None, 0, 0],
            "discharge": [None, 1301, 900],
        },
    )
    assert flows["battery_energy_to_grid"].value_kwh == 0.002
    assert flows["grid_export"].value_kwh == 2.0
    assert flows["grid_export"].legacy_offset_kwh == 0


@pytest.mark.parametrize("legacy_history", [False, True])
async def test_directional_battery_keeps_known_coverage_after_reload(
    coordinator_factory, legacy_history
):
    manager = coordinator_factory().energy
    store = AsyncMock()
    store.async_load.return_value = None
    start = datetime(2023, 11, 12, tzinfo=timezone.utc).date()
    source = datetime.fromtimestamp(1_700_000_001, timezone.utc)

    def report(grid):
        idle = [None if wh is None else 0 for wh in grid]
        return {
            "grid_battery": grid,
            "charge": grid,
            **dict.fromkeys(
                ("solar_battery", "battery_grid", "battery_home", "discharge"), idle
            ),
        }

    battery = DirectionalBatteryEnergy(
        manager._coerce_lifetime_bucket, store, enabled=True
    )
    await battery.async_load()
    assert battery.totals(report([None, 1000, 100]), start, source)
    assert await battery.async_save()
    saved = store.async_save.await_args.args[0]
    if legacy_history:
        saved.pop("first_covered_bucket")
        saved.pop("closed_signature")
        saved.pop("recorder_pair_offsets")
    store.async_load.return_value = saved

    battery = DirectionalBatteryEnergy(
        manager._coerce_lifetime_bucket, store, enabled=True
    )
    await battery.async_load()
    assert battery.totals(report([1000, 0, 100]), start, source)
    next_source = source + timedelta(minutes=5)
    if legacy_history:
        # Learn the covered suffix from an advancing report with the same
        # closed total as the legacy record, even with a leading gap.
        assert battery.totals(report([None, 1000, 100]), start, next_source)
        next_source += timedelta(minutes=5)
    assert battery.totals(report([None, None, 1200]), start, next_source)[
        "grid_battery"
    ] == (2200, 1)
    missing_aggregate = {**report([None, 0, 1200]), "charge": [None, None, 1200]}
    assert battery.totals(missing_aggregate, start, next_source)["grid_battery"] == (
        2200,
        2,
    )
    assert battery.totals(report([None, 0, 1200]), start, next_source)[
        "grid_battery"
    ] == (2200, 2)


async def test_directional_battery_rejects_truncated_legacy_closed_history(
    coordinator_factory,
) -> None:
    store = AsyncMock()
    start = datetime(2023, 11, 11, tzinfo=timezone.utc).date()
    source = datetime.fromtimestamp(1_700_000_001, timezone.utc)

    def report(grid):
        idle = [None if wh is None else 0 for wh in grid]
        return {
            "grid_battery": grid,
            "charge": grid,
            **dict.fromkeys(
                ("solar_battery", "battery_grid", "battery_home", "discharge"), idle
            ),
        }

    store.async_load.return_value = None
    coerce = coordinator_factory().energy._coerce_lifetime_bucket
    battery = DirectionalBatteryEnergy(coerce, store, enabled=True)
    await battery.async_load()
    assert battery.totals(report([1000, 2000, 0, 100]), start, source)
    assert await battery.async_save()
    store.async_load.return_value = {
        key: value
        for key, value in store.async_save.await_args.args[0].items()
        if key
        not in {"first_covered_bucket", "closed_signature", "recorder_pair_offsets"}
    }
    battery = DirectionalBatteryEnergy(coerce, store, enabled=True)
    await battery.async_load()
    next_source = source + timedelta(minutes=5)
    assert not battery.totals(report([None, None, 0, 3101]), start, next_source)
    assert not battery.totals(report([None, None, None, 3101]), start, next_source)
    assert not battery.totals(
        report([None, None, None, None, 50]), start, next_source + timedelta(days=1)
    )
    complete = {**report([0, 0, 0, 100]), "charge": [None, 0, 0, 100]}
    assert battery.totals(complete, start, next_source)["grid_battery"] == (3100, 4)


def test_directional_power_rejects_redistribution_between_closed_buckets(
    coordinator_factory, directional_battery_payload
):
    manager = coordinator_factory().energy
    payload = {
        **directional_battery_payload,
        "grid_battery": [100, 200, 300],
        "solar_battery": [0, 0, 0],
        "charge": [100, 200, 300],
        "battery_home": [0, 0, 0],
        "battery_grid": [0, 0, 0],
        "discharge": [0, 0, 0],
    }
    source = manager._parse_site_energy_timestamp(
        payload["last_report_date"], require_time=True
    )
    assert source is not None
    assert _directional_battery_totals(manager, payload, source, for_power=True)
    assert _directional_battery_totals(manager, payload, source)

    changed = {**payload, "grid_battery": [110, 190, 350], "charge": [110, 190, 350]}
    later = source + timedelta(minutes=5)
    assert not _directional_battery_totals(manager, changed, later, for_power=True)
    assert not _directional_battery_totals(manager, changed, later, for_power=True)
    assert _directional_battery_totals(
        manager, changed, later + timedelta(minutes=5), for_power=True
    )
    assert _directional_battery_totals(manager, changed, later)


@pytest.mark.parametrize("closed_bucket", [False, True])
def test_directional_power_rejects_closed_or_same_clock_revision(
    coordinator_factory, directional_battery_payload, closed_bucket
):
    manager = coordinator_factory().energy
    source = manager._parse_site_energy_timestamp(
        directional_battery_payload["last_report_date"], require_time=True
    )
    assert source is not None
    assert _directional_battery_totals(
        manager, directional_battery_payload, source, for_power=True
    )
    if closed_bucket:
        revision = {
            "grid_battery": [None, 2650, 202],
            "solar_battery": [None, 850, 320],
        }
        source += timedelta(minutes=5)
    else:
        revision = {
            "grid_battery": [None, 2750, 102],
            "solar_battery": [None, 750, 420],
        }
    assert not _directional_battery_totals(
        manager, {**directional_battery_payload, **revision}, source, for_power=True
    )
    assert _directional_battery_totals(
        manager,
        directional_battery_payload,
        source + timedelta(minutes=5),
        for_power=True,
    )


@pytest.mark.parametrize(
    "raw_response",
    [
        [],
        None,
        {"last_report_date": 1_700_000_301},
        {"last_report_date": "bad"},
        {"last_report_date": 1_699_999_700, "production": [1000]},
        {"last_report_date": "2099-11-20", "production": [1000]},
        TimeoutError(),
        SiteEnergyUnavailable("unknown site lifetime"),
    ],
)
async def test_directional_battery_invalid_payload_invalidates_cached_directions(
    coordinator_factory, directional_battery_payload, raw_response, monkeypatch
) -> None:
    reported_at = datetime.fromtimestamp(1_700_000_001, timezone.utc)
    monkeypatch.setattr(energy_mod.dt_util, "utcnow", lambda: reported_at)
    manager = coordinator_factory(
        client=SimpleNamespace(
            lifetime_energy=AsyncMock(
                side_effect=[
                    directional_battery_payload,
                    (
                        raw_response
                        if isinstance(raw_response, BaseException)
                        else normalize_lifetime_energy_payload(raw_response)
                    ),
                ]
            )
        )
    ).energy
    await manager._async_refresh_site_energy(force=True)
    keys = DIRECTIONAL_BATTERY_ENERGY_FIELDS.keys()
    assert manager.site_energy.keys() >= keys
    charge = manager.site_energy["battery_charge"]
    await manager._async_refresh_site_energy(force=True)
    assert not manager.site_energy.keys() & keys
    assert manager.site_energy["battery_charge"] is charge


async def test_directional_battery_requires_fresh_source_progress(
    coordinator_factory, directional_battery_payload, monkeypatch
) -> None:
    now = datetime.fromtimestamp(1_700_000_001, timezone.utc)
    monkeypatch.setattr(energy_mod.dt_util, "utcnow", lambda: now)
    payload = directional_battery_payload
    manager = coordinator_factory(
        client=SimpleNamespace(lifetime_energy=AsyncMock(return_value=payload))
    ).energy
    keys = DIRECTIONAL_BATTERY_ENERGY_FIELDS.keys()
    original_report = payload["last_report_date"]
    payload["last_report_date"] = (now - timedelta(minutes=31)).timestamp()
    await manager._async_refresh_site_energy(force=True)
    assert not manager.site_energy.keys() & keys
    assert manager.site_energy["battery_charge"].value_kwh == 4.032

    payload["last_report_date"] = original_report
    await manager._async_refresh_site_energy(force=True)
    assert keys <= manager.site_energy.keys()
    payload.update(grid_battery=[None, 2750, 205], charge=[None, 3510, 525])
    await manager._async_refresh_site_energy(force=True)
    assert not manager.site_energy.keys() & keys
    assert manager.site_energy["battery_charge"].value_kwh == 4.035

    now += timedelta(minutes=5)
    payload["last_report_date"] = now.timestamp()
    await manager._async_refresh_site_energy(force=True)
    assert manager.site_energy["battery_energy_from_grid"].value_kwh == 2.955
    now += timedelta(minutes=31)
    await manager._async_refresh_site_energy(force=True)
    assert not manager.site_energy.keys() & keys


async def test_directional_battery_requires_time_in_report_cursor(
    coordinator_factory, directional_battery_payload, monkeypatch
) -> None:
    now = datetime(2023, 11, 14, 0, 5, tzinfo=timezone.utc)
    monkeypatch.setattr(energy_mod.dt_util, "utcnow", lambda: now)
    payload = directional_battery_payload
    payload["last_report_date"] = now.date().isoformat()
    client = SimpleNamespace(lifetime_energy=AsyncMock(return_value=payload))
    manager = coordinator_factory(client=client).energy
    keys = DIRECTIONAL_BATTERY_ENERGY_FIELDS.keys()
    await manager._async_refresh_site_energy(force=True)
    assert not manager.site_energy.keys() & keys
    assert manager.site_energy["battery_charge"].value_kwh == 4.032

    payload["last_report_date"] = now.isoformat()
    await manager._async_refresh_site_energy(force=True)
    assert keys <= manager.site_energy.keys()


@pytest.mark.parametrize(
    ("has_all_directions", "retry_invalid"),
    [(False, False), (True, False), (True, True)],
)
async def test_directional_battery_retries_when_site_context_arrives(
    directional_battery_payload, monkeypatch, has_all_directions, retry_invalid
) -> None:
    now = datetime.fromtimestamp(1_700_000_001, timezone.utc)
    monkeypatch.setattr(energy_mod.dt_util, "utcnow", lambda: now)
    zone = None
    payload = directional_battery_payload
    if not has_all_directions:
        del payload["battery_grid"]
    client = SimpleNamespace(lifetime_energy=AsyncMock(return_value=payload))
    manager = EnergyManager(
        client_provider=lambda: client,
        site_id="site",
        logger=logging.getLogger(__name__),
        directional_site_timezone=lambda: zone,
    )
    keys = DIRECTIONAL_BATTERY_ENERGY_FIELDS.keys()
    await manager._async_refresh_site_energy()
    assert not manager.site_energy.keys() & keys
    assert not manager.site_energy_refresh_due()
    zone = "UTC"
    assert manager.site_energy_refresh_due() is has_all_directions
    if retry_invalid:
        client.lifetime_energy.return_value = {"last_report_date": "malformed"}
    await manager._async_refresh_site_energy()
    if has_all_directions:
        assert client.lifetime_energy.await_count == 2
        assert (keys <= manager.site_energy.keys()) is not retry_invalid
    else:
        client.lifetime_energy.assert_awaited_once()
    assert not manager.site_energy_refresh_due()
    await manager._async_refresh_site_energy()
    assert client.lifetime_energy.await_count == (2 if has_all_directions else 1)


@pytest.mark.parametrize("context_retry", [False, True])
async def test_directional_battery_stale_context_load_cannot_publish(
    directional_battery_payload, monkeypatch, context_retry
) -> None:
    now = datetime.fromtimestamp(1_700_000_001, timezone.utc)
    monkeypatch.setattr(energy_mod.dt_util, "utcnow", lambda: now)
    zone_requested = asyncio.Event()
    release_zone = asyncio.Event()

    async def resolve_zone(name):
        assert name == "UTC"
        zone_requested.set()
        await release_zone.wait()
        return timezone.utc

    monkeypatch.setattr(energy_mod.dt_util, "async_get_time_zone", resolve_zone)
    zone = None

    async def fetch():
        nonlocal zone
        if not context_retry:
            zone = "UTC"
        return directional_battery_payload

    client = SimpleNamespace(lifetime_energy=AsyncMock(side_effect=fetch))
    store = SimpleNamespace(
        async_load=AsyncMock(return_value=None), async_save=AsyncMock()
    )
    manager = EnergyManager(
        client_provider=lambda: client,
        site_id="site",
        logger=logging.getLogger(__name__),
        directional_battery_store=store,
        directional_site_timezone=lambda: zone,
    )
    if context_retry:
        await manager._async_refresh_site_energy()
        zone = "UTC"
        assert manager.directional_battery_context_refresh_due()

    previous_flows = manager.site_energy.copy()
    refresh = asyncio.create_task(manager._async_refresh_site_energy())
    try:
        await asyncio.wait_for(zone_requested.wait(), timeout=5)
        manager._invalidate_site_energy_cache()
    finally:
        release_zone.set()
        await refresh

    client.lifetime_energy.assert_awaited_once()
    store.async_save.assert_not_awaited()
    assert manager.site_energy == previous_flows

    await manager._async_refresh_site_energy()
    assert client.lifetime_energy.await_count == 2
    store.async_save.assert_awaited_once()
    assert DIRECTIONAL_BATTERY_ENERGY_FIELDS.keys() <= manager.site_energy.keys()


@pytest.mark.parametrize("variant", ["truncated", "relabeled", "subdaily"])
def test_directional_battery_history_must_span_report_days(
    coordinator_factory, directional_battery_payload, variant
) -> None:
    payload = directional_battery_payload
    if variant == "relabeled":
        payload["last_report_date"] = 1_700_259_201
    else:
        payload = {
            key: (
                (value[:-1] if variant == "truncated" else value * 96)
                if isinstance(value, list)
                else value
            )
            for key, value in payload.items()
        }
    flows, _ = _assemble_directional_site_energy(coordinator_factory().energy, payload)
    assert not flows.keys() & DIRECTIONAL_BATTERY_ENERGY_FIELDS.keys()


async def test_directional_battery_checks_daily_coverage_in_known_site_timezone(
    coordinator_factory, directional_battery_payload
) -> None:
    manager = coordinator_factory().energy
    zone = "Australia/Melbourne"
    battery = DirectionalBatteryEnergy(
        manager._coerce_lifetime_bucket, None, enabled=True, site_timezone=lambda: zone
    )
    await battery.async_load()
    # 22:13 UTC on November 14 is already November 15 in Melbourne.
    reported_at = datetime.fromtimestamp(1_700_000_001, timezone.utc)
    start = datetime(2023, 11, 12, tzinfo=timezone.utc).date()
    assert not battery.totals(directional_battery_payload, start, reported_at)
    start += timedelta(days=1)
    assert battery.totals(directional_battery_payload, start, reported_at)
    assert not battery.totals(
        directional_battery_payload,
        start,
        reported_at - timedelta(minutes=1),
    )
    assert not battery.totals(
        directional_battery_payload, start, reported_at + timedelta(days=1)
    )
    zone = ""
    await battery.async_load()
    assert not battery.totals(directional_battery_payload, start, reported_at)
    zone = "Australia/Sydney"
    await battery.async_load()
    assert not battery.totals(directional_battery_payload, start, reported_at)
    zone = "Australia/Melbourne"
    await battery.async_load()
    assert battery.totals(directional_battery_payload, start, reported_at)


async def test_directional_battery_unrepresentable_site_day_keeps_aggregate_energy() -> (
    None
):
    values = {
        "start_date": "0001-01-01",
        "last_report_date": "0001-01-01T00:00:00Z",
        "charge": [100],
        "discharge": [0],
        "grid_battery": [100],
        "solar_battery": [0],
        "battery_home": [0],
        "battery_grid": [0],
    }
    manager = EnergyManager(
        client_provider=lambda: SimpleNamespace(
            lifetime_energy=AsyncMock(return_value=values)
        ),
        site_id="site",
        logger=logging.getLogger(__name__),
        directional_site_timezone=lambda: "America/New_York",
    )
    await manager._directional_battery.async_load()
    flows, _ = _assemble_directional_site_energy(manager, values)
    assert not flows.keys() & DIRECTIONAL_BATTERY_ENERGY_FIELDS.keys()
    assert flows["battery_charge"].value_kwh == 0.1


@pytest.mark.parametrize(
    ("direct_wh", "directional_wh"),
    [(1e308, 1e308), (9.05e307, 8.9e307)],
    ids=["directional-overflow", "corroborating-overflow"],
)
def test_directional_battery_rejects_overflowing_total(
    coordinator_factory, direct_wh, directional_wh
) -> None:
    manager = coordinator_factory().energy
    battery = DirectionalBatteryEnergy(
        manager._coerce_lifetime_bucket, None, enabled=True
    )
    reported_at = datetime(2023, 11, 14, 10, tzinfo=timezone.utc)
    values = {
        "charge": [direct_wh, direct_wh],
        "discharge": [0, 0],
        "grid_battery": [directional_wh, directional_wh],
        "solar_battery": [0, 0],
        "battery_home": [0, 0],
        "battery_grid": [0, 0],
    }
    assert not battery.totals(
        values, reported_at.date() - timedelta(days=1), reported_at
    )


@pytest.mark.parametrize(
    ("grid_wh", "legacy"), [(1e308, False), (float(2**52 - 15), True)]
)
async def test_directional_battery_keeps_large_finite_total(
    coordinator_factory, hass, grid_wh, legacy
) -> None:
    manager = coordinator_factory().energy
    store = directional_battery_store(hass, "directional-large-total")
    battery = DirectionalBatteryEnergy(
        manager._coerce_lifetime_bucket, store, enabled=True
    )
    reported_at = datetime(2023, 11, 14, 10, tzinfo=timezone.utc)
    if legacy:
        closed = dict.fromkeys(DIRECTIONAL_BATTERY_ENERGY_FIELDS.values(), 0.0)
        await store.async_save(
            {
                "start": reported_at.date().isoformat(),
                "timezone": "UTC",
                "reported_at": reported_at.isoformat(),
                "size": 1,
                "closed": closed,
                "totals": {**closed, "grid_battery": grid_wh},
            }
        )
    await battery.async_load()
    values = {
        "charge": [grid_wh],
        "discharge": [0],
        "grid_battery": [grid_wh],
        "solar_battery": [0],
        "battery_home": [0],
        "battery_grid": [0],
    }
    assert battery.totals(values, reported_at.date(), reported_at)["grid_battery"] == (
        grid_wh,
        1,
    )
    assert await battery.async_save()
    restored = DirectionalBatteryEnergy(
        manager._coerce_lifetime_bucket,
        directional_battery_store(hass, "directional-large-total"),
        enabled=True,
    )
    await restored.async_load()
    assert restored.totals(
        values, reported_at.date(), reported_at + timedelta(minutes=5)
    )["grid_battery"] == (grid_wh, 1)


@pytest.mark.parametrize("advance_grid", [False, True])
def test_directional_battery_caps_energy_at_large_representable_kwh_states(
    coordinator_factory, advance_grid
) -> None:
    battery = DirectionalBatteryEnergy(
        coordinator_factory().energy._coerce_lifetime_bucket, None, enabled=True
    )
    reported_at = datetime(2023, 11, 14, 10, tzinfo=timezone.utc)
    start = reported_at.date()
    grid = 2**54

    def report(grid_wh, solar_wh):
        return {
            "charge": [float(grid_wh + solar_wh)],
            "grid_battery": [grid_wh],
            "solar_battery": [solar_wh],
            **dict.fromkeys(("battery_home", "battery_grid", "discharge"), [0]),
        }

    original = battery.totals(report(grid, 100), start, reported_at)
    if not advance_grid:
        result = battery.totals(
            report(grid, 102), start, reported_at + timedelta(minutes=5)
        )
        assert result["solar_battery"] == (101, 1)
        return
    assert (
        battery.totals(report(grid + 4, 99), start, reported_at + timedelta(minutes=5))
        == original
    )
    recovered = battery.totals(
        report(grid + 12, 99), start, reported_at + timedelta(minutes=10)
    )
    initial_state = Fraction(round(original["grid_battery"][0] / 1000, 3))
    new_state = Fraction(round(recovered["grid_battery"][0] / 1000, 3))
    assert 0 < (new_state - initial_state) * 1000 <= 11


def test_directional_battery_caps_reattribution_at_large_kwh_floats(
    coordinator_factory,
) -> None:
    battery = DirectionalBatteryEnergy(
        coordinator_factory().energy._coerce_lifetime_bucket, None, enabled=True
    )
    reported_at = datetime(2023, 11, 14, 10, tzinfo=timezone.utc)
    start = reported_at.date()
    grid = 4503599627370306
    original = {
        "charge": [grid + 1],
        "grid_battery": [grid],
        "solar_battery": [1],
        **dict.fromkeys(("battery_home", "battery_grid", "discharge"), [0]),
    }
    baseline = battery.totals(original, start, reported_at)
    reported = battery.totals(
        {
            **original,
            "charge": [grid + 9],
            "grid_battery": [grid + 9],
            "solar_battery": [0],
        },
        start,
        reported_at + timedelta(minutes=5),
    )
    baseline_state = Fraction(round(baseline["grid_battery"][0] / 1000, 3))
    new_state = Fraction(round(reported["grid_battery"][0] / 1000, 3))
    assert 0 < (new_state - baseline_state) * 1000 <= 8
    assert reported["solar_battery"] == (1, 1)


@pytest.mark.parametrize(
    ("direction_wh", "direct_wh"),
    [(float_info.max / 2, float_info.max), (9e307, 1.79e308)],
)
async def test_directional_battery_reloads_large_finite_published_directions(
    coordinator_factory, hass, direction_wh, direct_wh
) -> None:
    coerce = coordinator_factory().energy._coerce_lifetime_bucket
    site = "directional-large-pair"
    battery = DirectionalBatteryEnergy(
        coerce, directional_battery_store(hass, site), enabled=True
    )
    await battery.async_load()
    reported_at = datetime(2023, 11, 14, 10, tzinfo=timezone.utc)
    start = reported_at.date()
    initial = {
        "charge": [1.7087972093433742e308],
        "grid_battery": [1.977462448348547e306],
        "solar_battery": [1.6890225848598887e308],
        **dict.fromkeys(("battery_home", "battery_grid", "discharge"), [0]),
    }
    assert battery.totals(initial, start, reported_at)
    corrected = {
        **initial,
        "charge": [direct_wh],
        "grid_battery": [direction_wh],
        "solar_battery": [direction_wh],
    }
    current = reported_at + timedelta(minutes=5)
    published = battery.totals(corrected, start, current)
    assert published["solar_battery"] == (1.6890225848598887e308, 1)
    assert await battery.async_save()
    restored = DirectionalBatteryEnergy(
        coerce, directional_battery_store(hass, site), enabled=True
    )
    await restored.async_load()
    assert restored.totals(corrected, start, current) == published


def test_directional_battery_sums_large_source_pairs_independently_of_grouping(
    coordinator_factory,
) -> None:
    battery = DirectionalBatteryEnergy(
        coordinator_factory().energy._coerce_lifetime_bucket, None, enabled=True
    )
    reported_at = datetime(2023, 11, 14, 10, tzinfo=timezone.utc)
    start = reported_at.date() - timedelta(days=2)
    values = {
        "charge": [1e30, 400, 400],
        "grid_battery": [1e30, 400, 400],
        "solar_battery": [0, 0, 0],
        **dict.fromkeys(("battery_home", "battery_grid", "discharge"), [0, 0, 0]),
    }
    published = battery.totals(values, start, reported_at)
    assert published["solar_battery"] == (0, 3)
    corrected = {
        **values,
        "charge": [1e30, 800, 0],
        "grid_battery": [1e30, 0, 0],
        "solar_battery": [0, 800, 0],
    }
    assert (
        battery.totals(corrected, start, reported_at + timedelta(minutes=5))
        == published
    )


async def test_directional_battery_retains_legacy_rounding_across_reload(
    coordinator_factory,
) -> None:
    store = AsyncMock()
    start = datetime(2023, 11, 14, tzinfo=timezone.utc)
    initial = start + timedelta(hours=10)
    legacy = {
        "start": start.date().isoformat(),
        "timezone": "UTC",
        "reported_at": initial.isoformat(),
        "size": 1,
        "closed": dict.fromkeys(DIRECTIONAL_BATTERY_ENERGY_FIELDS.values(), 0),
        "totals": {
            "grid_battery": 4.5,
            "solar_battery": 10.2,
            "battery_home": 0,
            "battery_grid": 0,
        },
    }
    decoded = _BatteryHistory.from_dict(legacy)
    assert decoded is not None
    assert decoded.as_dict() == legacy
    store.async_load.return_value = legacy
    coerce = coordinator_factory().energy._coerce_lifetime_bucket
    battery = DirectionalBatteryEnergy(coerce, store, enabled=True)
    await battery.async_load()
    partial = {
        "charge": [8],
        "discharge": [0],
        "grid_battery": [4],
        "solar_battery": [4],
        "battery_home": [0],
        "battery_grid": [0],
    }
    corrected_at = initial + timedelta(minutes=5)
    assert battery.totals(partial, start.date(), corrected_at)["grid_battery"] == (4, 1)
    assert await battery.async_save()
    store.async_load.return_value = store.async_save.await_args.args[0]

    battery = DirectionalBatteryEnergy(coerce, store, enabled=True)
    await battery.async_load()
    recovered = {
        **partial,
        "charge": [16.7],
        "grid_battery": [6.7],
        "solar_battery": [10],
    }
    published = battery.totals(
        recovered, start.date(), corrected_at + timedelta(minutes=5)
    )
    assert published["grid_battery"] == (6, 1)
    assert published["solar_battery"] == (10, 1)


async def test_directional_battery_does_not_round_legacy_reattribution_up(
    coordinator_factory,
) -> None:
    store = AsyncMock()
    reported_at = datetime(2023, 11, 14, 10, tzinfo=timezone.utc)
    start = reported_at.date() - timedelta(days=1)
    store.async_load.return_value = {
        "start": start.isoformat(),
        "timezone": "UTC",
        "reported_at": reported_at.isoformat(),
        "size": 2,
        "closed": {
            "grid_battery": 0.1,
            "solar_battery": 0,
            "battery_home": 0,
            "battery_grid": 0,
        },
        "totals": {
            "grid_battery": 0.1 + 4.1,
            "solar_battery": 1.3,
            "battery_home": 0,
            "battery_grid": 0,
        },
    }
    battery = DirectionalBatteryEnergy(
        coordinator_factory().energy._coerce_lifetime_bucket, store, enabled=True
    )
    await battery.async_load()
    corrected = {
        "charge": [0.1, 5.4],
        "grid_battery": [0, 0],
        "solar_battery": [0.1, 5.4],
        **dict.fromkeys(("battery_home", "battery_grid", "discharge"), [0, 0]),
    }
    result = battery.totals(corrected, start, reported_at + timedelta(minutes=5))
    assert result["grid_battery"] == (4, 2)
    assert result["solar_battery"] == (1, 2)


@pytest.mark.parametrize(
    ("charge", "original_grid", "original_solar", "corrected_grid", "corrected_solar"),
    [
        ([0.3, 2.2], [0, 0.3], [0.3, 1.9], [0, 0.5], [0.3, 1.7]),
        ([0.4, 7.1], [0, 0], [0.4, 7.1], [0, 2.2], [0.4, 4.9]),
    ],
)
def test_directional_battery_reattribution_keeps_same_half_wh_budget(
    coordinator_factory,
    charge,
    original_grid,
    original_solar,
    corrected_grid,
    corrected_solar,
) -> None:
    battery = DirectionalBatteryEnergy(
        coordinator_factory().energy._coerce_lifetime_bucket, None, enabled=True
    )
    reported_at = datetime(2023, 11, 14, 10, tzinfo=timezone.utc)
    start = reported_at.date() - timedelta(days=1)
    original = {
        "charge": charge,
        "grid_battery": original_grid,
        "solar_battery": original_solar,
        **dict.fromkeys(("battery_home", "battery_grid", "discharge"), [0, 0]),
    }
    published = battery.totals(original, start, reported_at)
    assert published["solar_battery"][0] > 0
    assert (
        battery.totals(
            {
                **original,
                "grid_battery": corrected_grid,
                "solar_battery": corrected_solar,
            },
            start,
            reported_at + timedelta(minutes=5),
        )
        == published
    )


@pytest.mark.parametrize(
    "invalid_entry",
    [
        {"start": "2023-02-30"},
        {"timezone": ""},
        {"reported_at": "invalid"},
        {"reported_at": "2023-11-14T22:13:21"},
        {"reported_at": None},
        {"size": True},
        {"size": 0},
        {"size": 100},
        {"first_covered_bucket": True},
        {"first_covered_bucket": -1},
        {"first_covered_bucket": 3},
        {"closed_signature": False},
        {"closed_signature": "short"},
        {"recorder_pair_offsets": "charge"},
        {"recorder_pair_offsets": {"charge": 0}},
        {"recorder_pair_offsets": {"charge": True, "discharge": 0}},
        {"recorder_pair_offsets": {"charge": "", "discharge": "0"}},
        {"recorder_pair_offsets": {"charge": "nan", "discharge": "0"}},
        {"timezone": "Invalid/Timezone"},
        {"untrusted_power_pairs": "charge"},
        {"untrusted_power_pairs": ["unknown"]},
        {
            "start": "0001-01-01",
            "reported_at": "0001-01-01T00:00:00+00:00",
            "timezone": "America/New_York",
        },
        {"closed": []},
        {"totals": []},
        {"closed": {"grid_battery": True}},
        {"closed": dict.fromkeys(DIRECTIONAL_BATTERY_ENERGY_FIELDS.values(), 10_000)},
        {"totals": dict.fromkeys(DIRECTIONAL_BATTERY_ENERGY_FIELDS.values(), 0)},
        {"totals": dict.fromkeys(DIRECTIONAL_BATTERY_ENERGY_FIELDS.values(), 10**400)},
        {
            "totals": dict.fromkeys(
                DIRECTIONAL_BATTERY_ENERGY_FIELDS.values(), 10**308
            ),
            "recorder_pair_offsets": None,
        },
        {"totals": [], "raw_totals": {}},
        {"totals": {"grid_battery": "2952"}, "raw_totals": {"grid_battery": 2952}},
        {"totals": {"grid_battery": True}, "raw_totals": {"grid_battery": 2952}},
        {
            "recorder_pair_offsets": None,
            "raw_totals": {
                "grid_battery": 2953,
                "solar_battery": 1070,
                "battery_home": 2200,
                "battery_grid": 0,
            },
        },
        {
            "raw_totals": {
                "grid_battery": 2749,
                "solar_battery": 1070,
                "battery_home": 2200,
                "battery_grid": 0,
            }
        },
        [],
    ],
)
async def test_directional_battery_storage_refuses_invalid_history(
    coordinator_factory, directional_battery_payload, invalid_entry, caplog
) -> None:
    manager = coordinator_factory().energy
    store = AsyncMock()
    store.async_load.return_value = None
    battery = DirectionalBatteryEnergy(
        manager._coerce_lifetime_bucket, store, enabled=True
    )
    start = datetime(2023, 11, 12, tzinfo=timezone.utc).date()
    reported_at = datetime.fromtimestamp(1_700_000_001, timezone.utc)
    await battery.async_load()
    assert battery.totals(directional_battery_payload, start, reported_at)
    assert await battery.async_save()
    valid = store.async_save.await_args.args[0]
    store.async_load.return_value = (
        {**valid, **invalid_entry} if isinstance(invalid_entry, dict) else invalid_entry
    )
    restored = DirectionalBatteryEnergy(
        manager._coerce_lifetime_bucket, store, enabled=True
    )
    await restored.async_load()
    await restored.async_load()
    assert caplog.messages.count("Invalid directional battery energy history") == 1
    assert not restored.totals(directional_battery_payload, start, reported_at)


async def test_directional_energy_and_power_share_daily_bucket_validation(
    directional_battery_payload, monkeypatch
) -> None:
    now = datetime.fromtimestamp(1_700_000_001, timezone.utc)
    monkeypatch.setattr(energy_mod.dt_util, "utcnow", lambda: now)
    client = SimpleNamespace(
        lifetime_energy=AsyncMock(return_value=directional_battery_payload)
    )
    manager = EnergyManager(
        client_provider=lambda: client,
        site_id="site",
        logger=logging.getLogger(__name__),
        directional_battery_power_enabled=True,
    )
    bucket_coercions = Mock(wraps=manager._coerce_lifetime_bucket)
    monkeypatch.setattr(
        manager._directional_battery, "_coerce_bucket", bucket_coercions
    )

    await manager._async_refresh_site_energy(force=True)
    assert manager.site_energy["battery_energy_from_grid"].value_kwh == 2.952
    # The report interval is validated once before scanning the buckets.
    assert bucket_coercions.call_count == 1 + 3 * 6 + 4

    now += timedelta(minutes=5)
    directional_battery_payload.update(
        last_report_date=now.timestamp(),
        grid_battery=[None, 2750, 252],
        charge=[None, 3510, 572],
    )
    bucket_coercions.reset_mock()
    await manager._async_refresh_site_energy(force=True)

    assert bucket_coercions.call_count == 1 + 3 * 6 + 4
    assert manager.site_energy["battery_energy_from_grid"].value_kwh == 3.002
    assert manager.directional_battery_power.interval.watts["grid_battery"] == 600


@pytest.mark.parametrize("energy_enabled", [False, True])
def test_shared_directional_report_preserves_power_boolean_rejection(
    coordinator_factory, directional_battery_payload, energy_enabled
) -> None:
    manager = coordinator_factory().energy
    # The power policy rejects raw booleans even when the energy validator is
    # supplied one directly, before API normalization.
    directional_battery_payload["battery_grid"] = [None, 0, False]
    source = datetime.fromtimestamp(1_700_000_001, timezone.utc)
    energy, power = manager._directional_battery_observations(
        directional_battery_payload, source, energy=energy_enabled, power=True
    )
    assert bool(energy.totals) is energy_enabled
    assert not power.totals
    assert power.closed_revision is None


@pytest.mark.parametrize("fault", ["invalid", "load_failure", "write_failure"])
async def test_directional_battery_power_storage_failure_preserves_energy(
    directional_battery_payload, monkeypatch, caplog, fault
) -> None:
    now = datetime.fromtimestamp(1_700_000_001, timezone.utc)
    monkeypatch.setattr(energy_mod.dt_util, "utcnow", lambda: now)
    client = SimpleNamespace(
        lifetime_energy=AsyncMock(return_value=directional_battery_payload)
    )
    energy_store = AsyncMock()
    energy_store.async_load.return_value = None
    power_store = AsyncMock()
    power_store.async_load.return_value = (
        {"pairs": None} if fault == "invalid" else None
    )
    if fault == "load_failure":
        power_store.async_load.side_effect = OSError
    elif fault == "write_failure":
        power_store.async_save.side_effect = OSError
    manager = EnergyManager(
        client_provider=lambda: client,
        site_id="site",
        logger=logging.getLogger(__name__),
        directional_battery_power_enabled=True,
        directional_battery_store=energy_store,
        directional_battery_power_store=power_store,
    )

    async def refresh(grid_wh):
        nonlocal now
        now += timedelta(minutes=5)
        directional_battery_payload.update(
            last_report_date=now.timestamp(),
            grid_battery=[None, 2750, grid_wh],
            charge=[None, 3510, grid_wh + 320],
        )
        await manager._async_refresh_site_energy(force=True)
        assert (
            manager.site_energy["battery_energy_from_grid"].value_kwh
            == (2750 + grid_wh) / 1000
        )

    await refresh(202)
    await refresh(252)
    if fault != "invalid":
        assert manager.directional_battery_power.interval is None
        power_store.async_load.side_effect = None
        power_store.async_save.side_effect = None
        await refresh(302)
        await refresh(352)
    assert manager.directional_battery_power.interval.watts["grid_battery"] == 600
    assert "power" not in energy_store.async_save.await_args.args[0]
    if fault == "load_failure":
        assert (
            caplog.messages.count("Unable to load directional battery power checkpoint")
            == 1
        )


@pytest.mark.parametrize(
    "opening",
    [
        "missing",
        "missing_reload",
        "missing_then_unreadable",
        "unreadable",
        "older",
        "superseded",
        "equal",
        "equal_without_reload",
        "same_clock",
        "same_clock_first_energy",
        "same_clock_redistribution",
        "older_first_energy",
        "future_history",
        "late_site_timezone",
        "initial_invalid",
        "late_observed_outlier",
        "late_observed_outlier_delayed",
        "late_observed_outlier_reload",
        "outlier_save_failure",
        "outlier_immediate_reload",
        "outlier_repeated_with_power_off",
        "outlier_advanced_with_power_off",
        "power_off_closed_revision",
        "first_power_after_closed_revision",
        "malformed_outlier",
        "unreadable_power_spike",
        "unreadable_power_spike_repeated",
    ],
)
async def test_directional_power_respects_a_late_cumulative_history(
    directional_battery_payload, monkeypatch, opening
) -> None:
    now = datetime.fromtimestamp(1_700_000_001, timezone.utc)
    monkeypatch.setattr(energy_mod.dt_util, "utcnow", lambda: now)
    client = SimpleNamespace(
        lifetime_energy=AsyncMock(return_value=directional_battery_payload)
    )
    energy_store, power_store = AsyncMock(), AsyncMock()
    energy_store.async_load.return_value = power_store.async_load.return_value = None
    closed_grid_wh = 2750

    def new_manager(*, energy=True, power=True, existing=False, timezone_provider=None):
        return EnergyManager(
            client_provider=lambda: client,
            site_id="site",
            logger=logging.getLogger(__name__),
            directional_battery_enabled=energy,
            directional_battery_power_enabled=power,
            directional_battery_store=energy_store,
            directional_battery_power_store=power_store if power else None,
            has_directional_battery_entities=lambda: existing,
            directional_site_timezone=timezone_provider,
        )

    async def refresh(grid_wh, *, valid=True, minutes=5, lag=0, solar_wh=320):
        nonlocal now
        now += timedelta(minutes=minutes)
        directional_battery_payload.update(
            last_report_date=(now - timedelta(minutes=lag)).timestamp(),
            grid_battery=[None, closed_grid_wh, grid_wh],
            solar_battery=[None, 750, solar_wh],
            charge=[None, closed_grid_wh + 760, grid_wh + solar_wh],
            battery_grid=[None, 0, 0 if valid else False],
        )
        await manager._async_refresh_site_energy(force=True)

    first_energy_history = opening in (
        "same_clock_first_energy",
        "same_clock_redistribution",
        "older_first_energy",
    )
    manager = new_manager(energy=not first_energy_history)
    if opening == "initial_invalid":
        await refresh(850, valid=False)
        await refresh(650)
        await refresh(700)
        assert manager.directional_battery_power.interval is None
        await refresh(850)
        assert manager.directional_battery_power.interval is None
        await refresh(900)
        assert manager.directional_battery_power.interval.watts["grid_battery"] == 600
        return
    solar_wh = 320
    if opening == "superseded":
        # Power validates a re-attribution while the cumulative floor holds.
        await refresh(850)
        solar_wh = 670
        await refresh(500, solar_wh=solar_wh)
        await refresh(550, solar_wh=solar_wh)
    else:
        await refresh(500)
        await refresh(550)
    assert manager.directional_battery_power.interval.watts["grid_battery"] == 600
    if not first_energy_history:
        energy_store.async_load.return_value = energy_store.async_save.await_args.args[
            0
        ]
    power_store.async_load.return_value = power_store.async_save.await_args.args[0]
    if opening in ("power_off_closed_revision", "first_power_after_closed_revision"):
        manager = new_manager(power=False, existing=True)
        closed_grid_wh = 2650
        await refresh(650)
        cumulative = energy_store.async_save.await_args.args[0]
        assert cumulative["untrusted_power_pairs"] == ["charge", "discharge"]
        energy_store.async_load.return_value = cumulative
        if opening == "first_power_after_closed_revision":
            power_store.async_load.return_value = None
        else:
            closed_grid_wh = 2750
        manager = new_manager()
        await refresh(600)
        assert manager.directional_battery_power.interval is None
        await refresh(620)
        assert manager.directional_battery_power.interval.watts["grid_battery"] == 240
        return
    if opening == "late_site_timezone":
        manager = new_manager(energy=False, existing=True)
        await refresh(850)
        power_store.async_load.return_value = power_store.async_save.await_args.args[0]
        cumulative = energy_store.async_load.return_value
        energy_store.async_load.side_effect = [None, cumulative]
        zone = None
        manager = new_manager(
            energy=False, existing=True, timezone_provider=lambda: zone
        )
        await refresh(600)
        assert manager.directional_battery_power.interval is None
        zone = "UTC"
        await refresh(650)
        await refresh(700)
        assert manager.directional_battery_power.interval is None
        await refresh(850)
        assert manager.directional_battery_power.interval is None
        await refresh(900)
        assert manager.directional_battery_power.interval.watts["grid_battery"] == 600
        return
    if opening == "malformed_outlier" or opening.startswith("unreadable_power_spike"):
        unreadable = opening.startswith("unreadable_power_spike")
        if unreadable:
            checkpoint = power_store.async_load.return_value
            power_store.async_load.side_effect = [OSError, checkpoint]
            manager = new_manager()
        await refresh(
            50550 if opening == "unreadable_power_spike" else 10550, valid=False
        )
        assert manager.directional_battery_power.interval is None
        assert energy_store.async_save.await_args.args[0].get(
            "untrusted_power_pairs"
        ) == (None if unreadable else ["charge"])
        if opening == "unreadable_power_spike_repeated":
            await refresh(10550)
            assert manager.directional_battery_power.interval is None
            assert (
                power_store.async_save.await_args.args[0]["pairs"]["charge"][
                    "max_elapsed_seconds"
                ]
                == 300
            )
        await refresh(600)
        assert manager.directional_battery_power.interval is None
        await refresh(650)
        assert manager.directional_battery_power.interval.watts["grid_battery"] == 600
        return
    if opening in (
        "outlier_save_failure",
        "outlier_immediate_reload",
        "outlier_repeated_with_power_off",
        "outlier_advanced_with_power_off",
    ):
        power_store.async_save.side_effect = OSError
        await refresh(10550)
        assert manager.directional_battery_power.interval is None
        cumulative = energy_store.async_save.await_args.args[0]
        assert cumulative["untrusted_power_pairs"] == ["charge"]
        power_store.async_save.side_effect = None
        if opening != "outlier_save_failure":
            energy_store.async_load.return_value = cumulative
            if opening in (
                "outlier_repeated_with_power_off",
                "outlier_advanced_with_power_off",
            ):
                manager = new_manager(power=False, existing=True)
                await refresh(
                    10600 if opening == "outlier_advanced_with_power_off" else 10550
                )
                cumulative = energy_store.async_save.await_args.args[0]
                assert cumulative["untrusted_power_pairs"] == ["charge"]
                energy_store.async_load.return_value = cumulative
            manager = new_manager()
        await refresh(600)
        assert manager.directional_battery_power.interval is None
        await refresh(650)
        assert manager.directional_battery_power.interval.watts["grid_battery"] == 600
        energy_store.async_load.return_value = energy_store.async_save.await_args.args[
            0
        ]
        power_store.async_load.return_value = power_store.async_save.await_args.args[0]
        manager = new_manager()
        await refresh(700)
        assert manager.directional_battery_power.interval.watts["grid_battery"] == 600
        await refresh(750)
        assert manager.directional_battery_power.interval.watts["grid_battery"] == 600
        return

    unchanged_input_clock = opening.startswith("same_clock")
    late_outlier = opening.startswith("late_observed_outlier")
    if first_energy_history:
        manager = new_manager(power=False)
        earlier_clock = opening == "older_first_energy"
        if opening == "same_clock_redistribution":
            closed_grid_wh = 2450
        await refresh(
            850, minutes=1 if earlier_clock else 0, lag=3 if earlier_clock else 0
        )
    elif opening in ("equal", "equal_without_reload", "same_clock"):
        await refresh(
            850,
            valid=unchanged_input_clock,
            minutes=0 if unchanged_input_clock else 5,
        )
        power_store.async_load.return_value = power_store.async_save.await_args.args[0]
    elif opening not in ("superseded", "future_history"):
        manager = new_manager(power=False, existing=True)
        grid = 10550 if late_outlier else 600 if opening == "older" else 850
        await refresh(grid)
    cumulative = energy_store.async_save.await_args.args[0]
    if opening == "same_clock":
        assert cumulative["totals"]["grid_battery"] == 3300
    if opening == "future_history":
        energy_store.async_load.return_value = {
            **cumulative,
            "reported_at": (now + timedelta(days=1)).isoformat(),
        }
    elif opening == "equal" or unchanged_input_clock or first_energy_history:
        energy_store.async_load.return_value = cumulative
    elif opening == "missing_then_unreadable":
        energy_store.async_load.side_effect = [None, OSError, cumulative]
    elif opening in ("late_observed_outlier_delayed", "late_observed_outlier_reload"):
        energy_store.async_load.side_effect = [None, None, cumulative]
    else:
        energy_store.async_load.side_effect = [
            OSError if opening == "unreadable" else None,
            cumulative,
        ]
    if opening != "equal_without_reload":
        manager = new_manager(energy=False, existing=True)
    if late_outlier:
        await refresh(10550, minutes=0)
        assert manager.directional_battery_power.interval is None
        await refresh(600)
        assert manager.directional_battery_power.interval is None
        if opening == "late_observed_outlier_reload":
            power_store.async_load.return_value = (
                power_store.async_save.await_args.args[0]
            )
            manager = new_manager(energy=False, existing=True)
            await refresh(650)
            assert manager.directional_battery_power.interval is None
            await refresh(700)
            assert (
                manager.directional_battery_power.interval.watts["grid_battery"] == 600
            )
            return
        await refresh(650)
        assert manager.directional_battery_power.interval.watts["grid_battery"] == 600
        return
    initial_writes = power_store.async_save.await_count
    await refresh(650, solar_wh=solar_wh)
    assert manager.directional_battery_power.interval is None
    if opening == "unreadable":
        assert power_store.async_save.await_count == initial_writes
    if opening == "missing_reload":
        power_store.async_load.return_value = power_store.async_save.await_args.args[0]
        manager = new_manager(energy=False, existing=True)
    await refresh(700, solar_wh=solar_wh)
    if opening in ("older", "superseded", "same_clock", "future_history"):
        assert manager.directional_battery_power.interval.watts["grid_battery"] == 600
        return
    assert manager.directional_battery_power.interval is None
    if opening == "missing_then_unreadable":
        await refresh(750)
        assert manager.directional_battery_power.interval is None
    await refresh(850)
    assert manager.directional_battery_power.interval is None
    await refresh(900)
    assert manager.directional_battery_power.interval.watts["grid_battery"] == 600


@pytest.mark.parametrize("opening", ["accepted", "revised", "late", "reload"])
async def test_directional_power_retains_its_closed_prefix_after_rollover(
    monkeypatch, opening
) -> None:
    now = datetime(2023, 11, 14, 23, 45, tzinfo=timezone.utc)
    monkeypatch.setattr(energy_mod.dt_util, "utcnow", lambda: now)
    client = SimpleNamespace(lifetime_energy=AsyncMock())
    energy_store, power_store = AsyncMock(), AsyncMock()
    energy_store.async_load.return_value = power_store.async_load.return_value = None

    def new_manager(*, energy=True, power=True):
        return EnergyManager(
            client_provider=lambda: client,
            site_id="site",
            logger=logging.getLogger(__name__),
            directional_battery_enabled=energy,
            directional_battery_power_enabled=power,
            directional_battery_store=energy_store,
            directional_battery_power_store=power_store if power else None,
            has_directional_battery_entities=lambda: True,
        )

    async def refresh(minutes, grid, *, valid=True):
        nonlocal now
        now += timedelta(minutes=minutes)
        zeros = [0] * len(grid)
        client.lifetime_energy.return_value = {
            "start_date": "2023-11-13",
            "last_report_date": now.timestamp(),
            "grid_battery": grid,
            "solar_battery": zeros if valid else [*zeros[:-1], None],
            "charge": grid,
            "battery_home": zeros,
            "battery_grid": zeros,
            "discharge": zeros,
        }
        await manager._async_refresh_site_energy(force=True)

    # First setup has never registered energy entities, so seed its history.
    manager = new_manager()
    manager._directional_battery._has_previous_entities = None
    await refresh(0, [475, 1000])
    await refresh(5, [475, 1050])
    assert manager.directional_battery_power.interval.watts["grid_battery"] == 600
    energy_store.async_load.return_value = energy_store.async_save.await_args.args[0]
    power_store.async_load.return_value = power_store.async_save.await_args.args[0]
    saved_signature = power_store.async_load.return_value["closed_signature"]
    assert saved_signature

    manager = new_manager(power=False)
    await refresh(10, [475, 1100, 850])
    cumulative = energy_store.async_save.await_args.args[0]
    withhold_initial_history = opening in ("late", "reload")
    if withhold_initial_history:
        energy_store.async_load.side_effect = [None, cumulative]
    else:
        energy_store.async_load.return_value = cumulative
    manager = new_manager(energy=False)
    await refresh(5, [475, 1100, 850], valid=False)
    recovery = power_store.async_save.await_args.args[0]
    assert recovery["size"] == (2 if withhold_initial_history else 3)
    assert recovery["closed_signature_size"] == 2
    assert recovery["closed_signature"] == saved_signature
    if opening == "reload":
        power_store.async_load.return_value = recovery
        manager = new_manager(energy=False)
        await refresh(0, [475, 1100, 850], valid=False)
    if withhold_initial_history:
        await refresh(5, [475, 1100, 650])
        assert manager.directional_battery_power.interval is None
        await refresh(5, [475, 1100, 700])
        assert manager.directional_battery_power.interval is None
    closed = 450 if opening == "revised" else 475
    await refresh(5, [closed, 1100, 850])
    assert manager.directional_battery_power.interval is None
    await refresh(5, [closed, 1100, 900])
    if opening == "revised":
        assert manager.directional_battery_power.interval is None
        await refresh(5, [closed, 1100, 950])
    assert manager.directional_battery_power.interval.watts["grid_battery"] == 600


@pytest.mark.parametrize("dropout_kind", ["coordinated", "staggered", "outlier"])
async def test_directional_power_recovery_preserves_the_direct_counter_floor(
    monkeypatch, dropout_kind
) -> None:
    now = datetime(2026, 9, 5, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(energy_mod.dt_util, "utcnow", lambda: now)
    client = SimpleNamespace(lifetime_energy=AsyncMock())
    energy_store, power_store = AsyncMock(), AsyncMock()
    energy_store.async_load.return_value = power_store.async_load.return_value = None

    def new_manager(*, energy=False, power=True):
        return EnergyManager(
            client_provider=lambda: client,
            site_id="site",
            logger=logging.getLogger(__name__),
            directional_battery_enabled=energy,
            directional_battery_power_enabled=power,
            directional_battery_store=energy_store,
            directional_battery_power_store=power_store if power else None,
        )

    async def refresh(grid, solar, charge, *, minutes=5):
        nonlocal now
        now += timedelta(minutes=minutes)
        client.lifetime_energy.return_value = {
            "start_date": "2026-09-05",
            "last_report_date": now.timestamp(),
            "grid_battery": [grid],
            "solar_battery": [solar],
            "charge": [charge],
            "battery_home": [0],
            "battery_grid": [0],
            "discharge": [0],
        }
        await manager._async_refresh_site_energy(force=True)

    if dropout_kind == "outlier":
        initial = (100, 20000, 20100)
        dropout = (99, 20000, 20100)
        cumulative = (150, 20000, 20150)
        still_low = (10150, 1, 10151)
        directional_recovery = (10150, 20000, 30150)
        full_recovery = (200, 20000, 20200)
        valid = (250, 20000, 20250)
    elif dropout_kind == "staggered":
        initial = (2000, 3000, 5000)
        dropout = (1800, 3000, 5000)
        cumulative = (1800, 3200, 5000)
        still_low = (1800, 3200, 4800)
        directional_recovery = (2000, 3200, 4980)
        full_recovery = (2000, 3200, 5200)
        valid = (2050, 3200, 5250)
    else:
        initial = (1000, 1000, 2000)
        dropout = (900, 900, 1800)
        cumulative = (1001, 900, 1901)
        still_low = (1001, 1000, 1910)
        directional_recovery = (1051, 1000, 1960)
        full_recovery = (1051, 1000, 2051)
        valid = (1101, 1000, 2101)
    manager = new_manager()
    await refresh(*initial)
    await refresh(*initial)
    previous = manager.directional_battery_power.snapshot
    assert previous.interval.watts["grid_battery"] == 0
    await refresh(*dropout)
    assert manager.directional_battery_power.snapshot == previous
    power_store.async_load.return_value = power_store.async_save.await_args.args[0]

    manager = new_manager(energy=True, power=False)
    await refresh(*cumulative)
    energy_store.async_load.return_value = energy_store.async_save.await_args.args[0]
    manager = new_manager()
    await refresh(*still_low)
    assert manager.directional_battery_power.interval is None
    saved = power_store.async_save.await_args.args[0]
    assert saved["pairs"]["charge"]["aggregate_floor_wh"] == initial[2]
    if dropout_kind == "outlier":
        assert saved["pairs"]["charge"]["max_elapsed_seconds"] == 300
    power_store.async_load.return_value = saved

    manager = new_manager()
    await refresh(*directional_recovery, minutes=15 if dropout_kind == "outlier" else 5)
    assert manager.directional_battery_power.interval is None
    await refresh(*full_recovery)
    assert manager.directional_battery_power.interval is None
    await refresh(*valid)
    assert manager.directional_battery_power.interval.watts["grid_battery"] == 600


@pytest.mark.parametrize("previous_day_checkpoint", [False, True])
async def test_directional_power_restores_the_trusted_pair_after_write_failure(
    monkeypatch, previous_day_checkpoint
) -> None:
    now = datetime(2026, 9, 5, 12, tzinfo=timezone.utc)
    if previous_day_checkpoint:
        now = now.replace(hour=23, minute=40)
    monkeypatch.setattr(energy_mod.dt_util, "utcnow", lambda: now)
    client = SimpleNamespace(lifetime_energy=AsyncMock())
    energy_store, power_store = AsyncMock(), AsyncMock()
    energy_store.async_load.return_value = power_store.async_load.return_value = None

    def new_manager():
        return EnergyManager(
            client_provider=lambda: client,
            site_id="site",
            logger=logging.getLogger(__name__),
            directional_battery_power_enabled=True,
            directional_battery_store=energy_store,
            directional_battery_power_store=power_store,
        )

    async def refresh(grid, home, *, minutes=5, valid=True):
        nonlocal now
        now += timedelta(minutes=minutes)
        closed = now.day == 6 and previous_day_checkpoint
        charge = [550, grid] if closed else [grid]
        discharge = [900, home] if closed else [home]
        zeros = [0] * len(charge)
        client.lifetime_energy.return_value = {
            "start_date": (
                "2026-09-05" if previous_day_checkpoint else now.date().isoformat()
            ),
            "last_report_date": now.timestamp(),
            "grid_battery": charge,
            "solar_battery": zeros,
            "charge": charge,
            "battery_home": discharge,
            "battery_grid": zeros if valid else [*zeros[:-1], False],
            "discharge": discharge,
        }
        await manager._async_refresh_site_energy(force=True)

    manager = new_manager()
    if previous_day_checkpoint:
        await refresh(500, 850)
        await refresh(550, 900)
        assert manager.directional_battery_power.interval.watts["grid_battery"] == 600
        power_store.async_load.return_value = power_store.async_save.await_args.args[0]
    power_store.async_save.side_effect = OSError
    await refresh(500, 850, minutes=10 if previous_day_checkpoint else 5)
    await refresh(10550, 900)
    assert manager.directional_battery_power.interval is None
    cumulative = energy_store.async_save.await_args.args[0]
    assert cumulative["untrusted_power_pairs"] == ["charge"]
    energy_store.async_load.return_value = cumulative

    power_store.async_save.side_effect = None
    manager = new_manager()
    writes = power_store.async_save.await_count
    await refresh(10550, 900, minutes=0, valid=False)
    assert power_store.async_save.await_count == writes
    await refresh(600, 700)
    await refresh(650, 750)
    assert manager.directional_battery_power.interval is None
    await refresh(700, 900)
    assert manager.directional_battery_power.interval is None
    await refresh(750, 950)
    assert manager.directional_battery_power.interval.watts["battery_home"] == 600


async def test_directional_battery_storage_does_not_publish_on_save_failure(
    coordinator_factory, directional_battery_payload
) -> None:
    manager = coordinator_factory().energy
    store = AsyncMock()
    store.async_load.side_effect = [HomeAssistantError, None]
    store.async_save.side_effect = [HomeAssistantError, None]
    battery = DirectionalBatteryEnergy(
        manager._coerce_lifetime_bucket, store, enabled=True
    )
    start = datetime(2023, 11, 12, tzinfo=timezone.utc).date()
    reported_at = datetime.fromtimestamp(1_700_000_001, timezone.utc)
    await battery.async_load()
    assert not battery.totals(directional_battery_payload, start, reported_at)
    await battery.async_load()
    assert battery.totals(directional_battery_payload, start, reported_at)
    assert not await battery.async_save()
    assert battery.totals(directional_battery_payload, start, reported_at)
    assert await battery.async_save()
    assert await battery.async_save()
    assert store.async_save.await_count == 2

    legacy_checkpoint = {"observed_at": reported_at.isoformat()}
    store.async_load.side_effect = None
    store.async_save.side_effect = None
    store.async_load.return_value = {
        **store.async_save.await_args.args[0],
        "power": legacy_checkpoint,
    }
    battery = DirectionalBatteryEnergy(
        manager._coerce_lifetime_bucket, store, enabled=True
    )
    await battery.async_load()
    assert battery.totals(
        directional_battery_payload, start, reported_at + timedelta(minutes=5)
    )
    assert await battery.async_save()
    assert store.async_save.await_args.args[0]["power"] == legacy_checkpoint


async def test_directional_battery_refresh_preserves_aggregates_on_write_failure(
    directional_battery_payload, monkeypatch
) -> None:
    reported_at = datetime.fromtimestamp(1_700_000_001, timezone.utc)
    monkeypatch.setattr(energy_mod.dt_util, "utcnow", lambda: reported_at)
    store = AsyncMock()
    store.async_load.return_value = None
    store.async_save.side_effect = OSError
    client = SimpleNamespace(
        lifetime_energy=AsyncMock(return_value=directional_battery_payload)
    )
    manager = EnergyManager(
        client_provider=lambda: client,
        site_id="site",
        logger=logging.getLogger(__name__),
        directional_battery_store=store,
    )
    await manager._async_refresh_site_energy(force=True)
    directions = DIRECTIONAL_BATTERY_ENERGY_FIELDS.keys()
    assert not manager.site_energy.keys() & directions
    assert manager.site_energy["battery_charge"].value_kwh == 4.032
    store.async_save.side_effect = None
    await manager._async_refresh_site_energy(force=True)
    assert directions <= manager.site_energy.keys()


@pytest.mark.parametrize(
    "outcome", ["superseded", "cancelled", "transient_failure", "restore_failure"]
)
async def test_directional_battery_discards_an_interrupted_initial_save(
    directional_battery_payload, monkeypatch, caplog, outcome
) -> None:
    reported_at = datetime.fromtimestamp(1_700_000_001, timezone.utc)
    monkeypatch.setattr(energy_mod.dt_util, "utcnow", lambda: reported_at)
    store = AsyncMock()
    store.async_load.return_value = None
    client = SimpleNamespace(
        lifetime_energy=AsyncMock(return_value=directional_battery_payload)
    )
    manager = EnergyManager(
        client_provider=lambda: client,
        site_id="site",
        logger=logging.getLogger(__name__),
        directional_battery_store=store,
        directional_battery_power_enabled=True,
    )

    power = manager.directional_battery_power
    assert power is not None
    invalidate = Mock(wraps=power.invalidate)
    monkeypatch.setattr(power, "invalidate", invalidate)

    async def save(record):
        store.async_load.return_value = record
        if outcome == "cancelled":
            raise asyncio.CancelledError
        manager._invalidate_site_energy_cache()

    restoring, finish_restore = asyncio.Event(), asyncio.Event()

    async def remove():
        if outcome == "cancelled":
            restoring.set()
            await finish_restore.wait()
        if outcome == "transient_failure" and store.async_remove.await_count == 1:
            raise OSError
        if outcome == "restore_failure":
            raise OSError
        store.async_load.return_value = None

    store.async_save.side_effect = save
    store.async_remove.side_effect = remove
    if outcome == "cancelled":
        refresh = asyncio.create_task(manager._async_refresh_site_energy(force=True))
        try:
            await asyncio.wait_for(restoring.wait(), 1)
            invalidate.assert_called_once_with()
            refresh.cancel()
            await asyncio.sleep(0)
            assert not refresh.done()
        finally:
            finish_restore.set()
        with pytest.raises(asyncio.CancelledError):
            await refresh
    else:
        await manager._async_refresh_site_energy(force=True)

    await asyncio.wait_for(manager.async_wait_for_directional_battery_save(), 1)
    retries = outcome in {"transient_failure", "restore_failure"}
    assert store.async_remove.await_count == (2 if retries else 1)
    assert not manager.site_energy.keys() & DIRECTIONAL_BATTERY_ENERGY_FIELDS.keys()
    if outcome == "restore_failure":
        assert "Unable to restore unpublished directional battery energy history" in (
            caplog.messages
        )
        store.async_save.side_effect = None
        directional_battery_payload.update(
            grid_battery=[None, 2750, 102], charge=[None, 3510, 422]
        )
        await manager._async_refresh_site_energy(force=True)
        assert manager.site_energy["battery_energy_from_grid"].value_kwh == 2.852
    else:
        assert await store.async_load() is None


async def test_directional_battery_does_not_keep_report_that_expires_during_save(
    directional_battery_payload,
    monkeypatch,
) -> None:
    now = datetime.fromtimestamp(1_700_000_001, timezone.utc)
    monkeypatch.setattr(energy_mod.dt_util, "utcnow", lambda: now)
    store = AsyncMock()
    store.async_load.return_value = None
    client = SimpleNamespace(
        lifetime_energy=AsyncMock(return_value=directional_battery_payload)
    )
    manager = EnergyManager(
        client_provider=lambda: client,
        site_id="site",
        logger=logging.getLogger(__name__),
        directional_battery_store=store,
    )
    await manager._async_refresh_site_energy(force=True)
    before = store.async_save.await_args.args[0]

    async def move_clock_during_save(record):
        nonlocal now
        if record["totals"]["grid_battery"] == 3250:
            now += timedelta(seconds=2)

    store.async_save.side_effect = move_clock_during_save
    source = now + timedelta(minutes=5)
    now = source + timedelta(minutes=29, seconds=59)
    directional_battery_payload.update(
        last_report_date=source.timestamp(),
        grid_battery=[None, 2750, 500],
        charge=[None, 3510, 820],
    )
    await manager._async_refresh_site_energy(force=True)
    assert not manager.site_energy.keys() & DIRECTIONAL_BATTERY_ENERGY_FIELDS.keys()
    assert store.async_save.await_args.args[0] == before

    directional_battery_payload.update(
        last_report_date=now.timestamp(),
        grid_battery=[None, 2750, 300],
        charge=[None, 3510, 620],
    )
    await manager._async_refresh_site_energy(force=True)
    assert manager.site_energy["battery_energy_from_grid"].value_kwh == 3.05


async def test_directional_power_only_cancel_does_not_restore_energy_history(
    directional_battery_payload, monkeypatch
) -> None:
    reported_at = datetime.fromtimestamp(1_700_000_001, timezone.utc)
    monkeypatch.setattr(energy_mod.dt_util, "utcnow", lambda: reported_at)
    client = SimpleNamespace(
        lifetime_energy=AsyncMock(return_value=directional_battery_payload)
    )
    manager = EnergyManager(
        client_provider=lambda: client,
        site_id="site",
        logger=logging.getLogger(__name__),
        directional_battery_enabled=False,
        directional_battery_power_enabled=True,
    )
    save = AsyncMock(side_effect=asyncio.CancelledError)
    restore = AsyncMock()
    monkeypatch.setattr(manager._directional_battery, "async_save_power", save)
    monkeypatch.setattr(
        manager._directional_battery, "async_restore_energy_save", restore
    )
    with pytest.raises(asyncio.CancelledError):
        await manager._async_refresh_site_energy(force=True)
    save.assert_awaited_once()
    restore.assert_not_awaited()
    await asyncio.wait_for(manager.async_wait_for_directional_battery_save(), 1)


def test_site_energy_aggregation_with_fallbacks(coordinator_factory) -> None:
    coord = coordinator_factory()
    payload = {
        "production": [1000, None, 2000, -5],
        "consumption": [1500, 500],
        "solar_home": [400, 100],
        "solar_grid": [600, None],
        "generator_grid": [25],
        "grid_battery": [50],
        "battery_grid": [100],
        "charge": None,
        "solar_battery": [100],
        "discharge": [],
        "battery_home": [150],
        "start_date": "2023-08-10",
        "last_report_date": 1_700_000_001,
        "update_pending": False,
        "interval_minutes": 60,
    }
    flows, meta = coord.energy._aggregate_site_energy(payload)  # noqa: SLF001
    assert flows is not None
    assert set(flows) == {
        "solar_production",
        "consumption",
        "grid_import",
        "grid_export",
        "battery_charge",
        "battery_discharge",
    }
    assert flows["solar_production"].value_kwh == pytest.approx(3.0)
    assert flows["consumption"].value_kwh == pytest.approx(2.0)
    assert flows["consumption"].latest_bucket_wh == pytest.approx(500.0)
    assert flows["consumption"].previous_bucket_wh == pytest.approx(1500.0)
    assert flows["consumption"].raw_bucket_count == 2
    assert flows["grid_import"].fields_used == [
        "consumption",
        "solar_home",
        "battery_home",
        "grid_battery",
    ]
    assert flows["grid_import"].value_kwh == pytest.approx(1.4)
    assert flows["grid_export"].fields_used == [
        "solar_grid",
        "battery_grid",
        "generator_grid",
    ]
    assert flows["grid_export"].value_kwh == pytest.approx(0.725)
    assert flows["battery_charge"].bucket_count == 1
    assert flows["battery_charge"].value_kwh == pytest.approx(0.15)
    assert flows["battery_discharge"].value_kwh == pytest.approx(0.25)
    assert meta["start_date"] == "2023-08-10"
    assert isinstance(meta["last_report_date"], datetime)
    assert meta["update_pending"] is False
    assert meta["interval_minutes"] == pytest.approx(60.0)


def test_site_energy_refresh_due_respects_backoff(
    coordinator_factory, monkeypatch
) -> None:
    coord = coordinator_factory()
    manager = coord.energy
    manager._service_backoff_until = 150.0  # noqa: SLF001
    monkeypatch.setattr(energy_mod.time, "monotonic", lambda: 100.0)

    assert manager.site_energy_refresh_due() is False


def test_site_energy_grid_export_includes_battery_discharge_to_grid(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    payload = {
        "solar_grid": [0, 0],
        "battery_grid": [8000, 8180],
        "interval_minutes": 60,
    }

    flows, _meta = coord.energy._aggregate_site_energy(payload)  # noqa: SLF001

    assert flows["grid_export"].value_kwh == pytest.approx(16.18)
    assert flows["grid_export"].fields_used == ["solar_grid", "battery_grid"]
    assert flows["grid_export"].legacy_offset_kwh == pytest.approx(16.18)


def test_site_energy_grid_export_preserves_zero_channels(coordinator_factory) -> None:
    coord = coordinator_factory()
    payload = {
        "solar_grid": [0, 0],
        "battery_grid": [0, 0],
        "interval_minutes": 60,
    }

    flows, _meta = coord.energy._aggregate_site_energy(payload)  # noqa: SLF001

    assert flows["grid_export"].value_kwh == 0.0
    assert flows["grid_export"].bucket_count == 2
    assert flows["grid_export"].fields_used == ["solar_grid", "battery_grid"]
    assert flows["grid_export"].legacy_offset_kwh == 0.0


def test_site_energy_refresh_due_skips_when_cache_is_fresh(
    coordinator_factory, monkeypatch
) -> None:
    coord = coordinator_factory()
    manager = coord.energy
    manager._site_energy_refresh_ts = 95.0  # noqa: SLF001
    manager._site_energy_cache_ttl = 10.0  # noqa: SLF001
    manager._service_backoff_until = None  # noqa: SLF001
    coord.client.lifetime_energy = AsyncMock(return_value={})
    monkeypatch.setattr(energy_mod.time, "monotonic", lambda: 100.0)

    assert manager.site_energy_refresh_due() is False


def test_site_energy_aggregation_includes_additional_device_channels(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    payload = {
        "evse": [1200, 800],
        "heatpump": [500, 250],
        "water_heater": [300, None, 200],
        "start_date": "2024-01-01",
        "last_report_date": 1_700_000_000,
        "interval_minutes": 60,
    }

    flows, _meta = coord.energy._aggregate_site_energy(payload)  # noqa: SLF001

    assert flows["evse_charging"].value_kwh == pytest.approx(2.0)
    assert flows["evse_charging"].fields_used == ["evse"]
    assert flows["heat_pump"].value_kwh == pytest.approx(0.75)
    assert flows["heat_pump"].fields_used == ["heatpump"]
    assert flows["water_heater"].value_kwh == pytest.approx(0.5)
    assert flows["water_heater"].fields_used == ["water_heater"]


def test_site_energy_aggregation_skips_zero_only_primary_device_channels(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    payload = {
        "evse": [0, 0],
        "heatpump": [0],
        "water_heater": [0, 0, 0],
        "start_date": "2024-01-01",
        "interval_minutes": 60,
    }

    flows, _meta = coord.energy._aggregate_site_energy(payload)  # noqa: SLF001

    assert "evse_charging" not in flows
    assert "heat_pump" not in flows
    assert "water_heater" not in flows


@pytest.mark.asyncio
async def test_site_energy_aggregates_primary_and_hems_buckets_once(
    coordinator_factory,
):
    class CountedBuckets(list):
        scans = 0

        def __iter__(self):
            self.scans += 1
            return super().__iter__()

    manager = coordinator_factory().energy
    primary = {
        "consumption": CountedBuckets([400, 500]),
        "solar_home": CountedBuckets([150, 200]),
        "charge": CountedBuckets([50, 60]),
        "solar_battery": CountedBuckets([10, 15]),
        "evse": CountedBuckets([0, 10]),
        "heatpump": CountedBuckets([0, "0"]),
        "water_heater": CountedBuckets([]),
        "start_date": "2024-01-01",
    }
    hems = {
        "evse": CountedBuckets([999.0]),
        "heatpump": CountedBuckets([20.0]),
        "water_heater": CountedBuckets([None, "bad", -1]),
        "start_date": "2023-11-14",
        "last_report_date": 1_700_000_000,
        "update_pending": True,
        "interval_minutes": 30,
    }

    async def fetch_hems():
        return hems

    client = SimpleNamespace(
        lifetime_energy=AsyncMock(return_value=primary),
        hems_consumption_lifetime=AsyncMock(side_effect=fetch_hems),
    )
    manager._client_provider = lambda: client

    await manager._async_refresh_site_energy()

    client.hems_consumption_lifetime.assert_awaited_once_with()
    assert all(
        values.scans == 1
        for values in primary.values()
        if isinstance(values, CountedBuckets)
    )
    assert hems["evse"].scans == 0
    assert hems["heatpump"].scans == 1
    assert hems["water_heater"].scans == 1
    flows = manager.site_energy
    assert flows["consumption"].value_kwh == pytest.approx(0.9)
    assert flows["consumption"].latest_bucket_wh == 500
    assert flows["consumption"].previous_bucket_wh == 400
    assert flows["battery_charge"].value_kwh == pytest.approx(0.11)
    assert manager.site_energy_meta["last_report_date"] is None
    assert flows["evse_charging"].value_kwh == pytest.approx(0.01)
    assert flows["evse_charging"].last_report_date is None
    assert flows["evse_charging"].start_date == "2024-01-01"
    assert flows["evse_charging"].update_pending is None
    assert flows["heat_pump"].value_kwh == pytest.approx(0.02)
    assert flows["heat_pump"].start_date == "2023-11-14"
    assert flows["heat_pump"].update_pending is True
    assert flows["heat_pump"].interval_minutes == 30
    assert flows["heat_pump"].last_report_date == datetime.fromtimestamp(
        1_700_000_000, tz=timezone.utc
    )
    assert "water_heater" not in flows


def test_aggregate_site_energy_supports_zero_device_channels_from_hems_fallback(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    payload = {
        "evse": [0],
        "heatpump": [0],
        "water_heater": [0],
        "interval_minutes": 60,
        "_hems_device_channels": {"evse", "heatpump", "water_heater"},
    }

    flows, meta = coord.energy._aggregate_site_energy(payload)  # noqa: SLF001

    assert flows["evse_charging"].value_kwh == pytest.approx(0.0)
    assert flows["heat_pump"].value_kwh == pytest.approx(0.0)
    assert flows["water_heater"].value_kwh == pytest.approx(0.0)
    assert meta["bucket_lengths"]["water_heater"] == 1
    assert meta["raw_bucket_lengths"]["water_heater"] == 1


def test_apply_lifetime_guard_holds_small_backward_jitter(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord.energy._lifetime_guard["sn"] = LifetimeGuardState(last=5.0)

    assert coord.energy._apply_lifetime_guard("sn", 4.99, None) == pytest.approx(5.0)


def test_site_energy_cache_age_and_invalidate(coordinator_factory, monkeypatch) -> None:
    coord = coordinator_factory()
    coord.energy._site_energy_cache_ts = 90.0
    monkeypatch.setattr(
        "custom_components.enphase_ev.energy.time.monotonic", lambda: 100.0
    )
    assert coord.energy._site_energy_cache_age() == pytest.approx(10.0)  # noqa: SLF001
    coord.energy._invalidate_site_energy_cache()  # noqa: SLF001
    assert coord.energy._site_energy_cache_ts is None


def test_parse_site_energy_timestamp_variants(coordinator_factory, monkeypatch) -> None:
    coord = coordinator_factory()
    # Milliseconds epoch
    ts = coord.energy._parse_site_energy_timestamp(1_700_000_000_000)  # noqa: SLF001
    assert isinstance(ts, datetime)
    # ISO date fallback
    parsed_date = coord.energy._parse_site_energy_timestamp(
        "2024-05-01"
    )  # noqa: SLF001
    assert isinstance(parsed_date, datetime)
    # Digit string recursion
    ts_digit = coord.energy._parse_site_energy_timestamp(
        "1700000000000"
    )  # noqa: SLF001
    assert isinstance(ts_digit, datetime)
    # ISO datetime parsing
    parsed_dt = coord.energy._parse_site_energy_timestamp(
        "2024-01-01T00:00:00"
    )  # noqa: SLF001
    assert parsed_dt.tzinfo is not None
    # Invalid string
    assert (
        coord.energy._parse_site_energy_timestamp("not-a-date") is None
    )  # noqa: SLF001


def test_coerce_energy_value_exceptions(coordinator_factory) -> None:
    coord = coordinator_factory()

    class Boom:
        def __float__(self):
            raise ValueError("fail")

    assert coord.energy._coerce_energy_value(Boom()) is None  # noqa: SLF001
    assert coord.energy._coerce_energy_value("bad-number") is None  # noqa: SLF001
    assert coord.energy._aggregate_site_energy(None) is None  # noqa: SLF001

    class BoomFloat(float):
        def __float__(self):
            raise ValueError("boom")

    assert coord.energy._coerce_energy_value(BoomFloat(1.0)) is None  # noqa: SLF001
    assert coord.energy._coerce_energy_value("   ") is None  # noqa: SLF001
    assert coord.energy._parse_site_energy_timestamp(["bad"]) is None  # noqa: SLF001


def test_parse_site_energy_timestamp_error_branches(
    monkeypatch, coordinator_factory
) -> None:
    coord = coordinator_factory()

    class BadInt(int):
        def __new__(cls, value=1):
            return super().__new__(cls, value)

        def __int__(self):
            raise ValueError("no-int")

    assert coord.energy._parse_site_energy_timestamp(BadInt()) is None  # noqa: SLF001
    assert coord.energy._parse_site_energy_timestamp("   ") is None  # noqa: SLF001

    with monkeypatch.context() as m:
        m.setattr(
            "custom_components.enphase_ev.energy.dt_util.parse_datetime",
            lambda _v: (_ for _ in ()).throw(ValueError("dt boom")),
        )
        m.setattr(
            "custom_components.enphase_ev.energy.dt_util.parse_date",
            lambda _v: (_ for _ in ()).throw(ValueError("date boom")),
        )
        assert (
            coord.energy._parse_site_energy_timestamp("2024/01/01") is None
        )  # noqa: SLF001

    with monkeypatch.context() as m:
        m.setattr(
            "custom_components.enphase_ev.energy.dt_util.parse_datetime",
            lambda _v: None,
        )
        from datetime import date

        m.setattr(
            "custom_components.enphase_ev.energy.dt_util.parse_date",
            lambda _v: date(2024, 1, 2),
        )
        parsed = coord.energy._parse_site_energy_timestamp("2024/01/02")  # noqa: SLF001
        assert parsed.date().isoformat() == "2024-01-02"


def test_site_energy_sampled_at_utc_requires_parseable_timestamp(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord.energy.site_energy = {
        "consumption": SiteEnergyFlow(
            value_kwh=1.25,
            start_date="2024-01-01",
            last_report_date="soon",
            bucket_count=1,
            fields_used=["consumption"],
            source_unit="Wh",
            update_pending=False,
        )
    }

    sensor = EnphaseSiteEnergySensor(
        coord, "consumption", "site_consumption", "Consumption"
    )
    attrs = sensor.extra_state_attributes

    assert "last_report_date" not in attrs
    assert "sampled_at_utc" not in attrs


def test_diff_energy_fields_when_neg_exceeds(coordinator_factory) -> None:
    coord = coordinator_factory()
    totals = {"consumption": (100.0, 1), "solar_home": (200.0, 1)}
    total, count, fields = coord.energy._diff_energy_fields(
        totals.__getitem__, "consumption", "solar_home"
    )  # noqa: SLF001
    assert total == 0.0 and count == 0 and fields == []


def test_diff_energy_fields_allows_zero_subtrahend(coordinator_factory) -> None:
    coord = coordinator_factory()
    totals = {"consumption": (100.0, 1), "solar_home": (0.0, 1)}
    total, count, fields = coord.energy._diff_energy_fields(
        totals.__getitem__, "consumption", "solar_home"
    )  # noqa: SLF001
    assert total == pytest.approx(100.0)
    assert count == 1
    assert fields == ["consumption", "solar_home"]


def test_diff_energy_fields_returns_positive_delta(coordinator_factory) -> None:
    coord = coordinator_factory()
    totals = {"consumption": (350.0, 2), "solar_home": (150.0, 2)}
    total, count, fields = coord.energy._diff_energy_fields(
        totals.__getitem__, "consumption", "solar_home"
    )  # noqa: SLF001
    assert total == pytest.approx(200.0)
    assert count == 2
    assert fields == ["consumption", "solar_home"]


def test_diff_energy_fields_multi_returns_empty_when_no_subtrahends_match(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    totals = {
        "consumption": (200.0, 1),
        "solar_home": (0.0, 0),
        "battery_home": (0.0, 0),
    }
    total, count, fields = coord.energy._diff_energy_fields_multi(
        totals.__getitem__, "consumption", ("solar_home", "battery_home")
    )  # noqa: SLF001
    assert total == 0.0
    assert count == 0
    assert fields == []


def test_site_energy_guard_drop_without_reset(coordinator_factory) -> None:
    coord = coordinator_factory()
    # Seed last value
    coord.energy._apply_site_energy_guard("solar_production", 5.0, None)  # noqa: SLF001
    filtered, reset_at = coord.energy._apply_site_energy_guard(
        "solar_production", 4.6, 5.0
    )  # noqa: SLF001
    assert filtered == pytest.approx(5.0)
    assert reset_at is None
    filtered_inc, _ = coord.energy._apply_site_energy_guard(
        "solar_production", 5.5, 5.0
    )  # noqa: SLF001
    assert filtered_inc == pytest.approx(5.5)


def test_site_energy_guard_filtered_none_skips_store(monkeypatch, coordinator_factory):
    coord = coordinator_factory()
    monkeypatch.setattr(
        coord.energy, "_apply_site_energy_guard", lambda *_args, **_kwargs: (None, None)
    )
    flows, meta = coord.energy._aggregate_site_energy(
        {"production": [1000]}
    )  # noqa: SLF001
    assert flows == {}
    assert meta["interval_minutes"] == pytest.approx(5.0)


def test_site_energy_guard_handles_invalid_sample(coordinator_factory):
    coord = coordinator_factory()
    coord.energy._apply_site_energy_guard("solar_production", 2.0, None)  # noqa: SLF001
    filtered, reset = coord.energy._apply_site_energy_guard(
        "solar_production", "bad", 2.0
    )  # noqa: SLF001
    assert filtered == pytest.approx(2.0)
    assert reset is None


def test_site_energy_guard_sets_prev_when_missing(coordinator_factory):
    coord = coordinator_factory()
    filtered, reset = coord.energy._apply_site_energy_guard(
        "grid_import", None, 1.5
    )  # noqa: SLF001
    assert filtered == pytest.approx(1.5)
    assert reset is None


def test_site_energy_default_interval_applied(coordinator_factory) -> None:
    coord = coordinator_factory()
    payload = {"production": [600]}
    flows, meta = coord.energy._aggregate_site_energy(payload)  # noqa: SLF001
    assert flows is not None
    assert flows["solar_production"].value_kwh == pytest.approx(0.6)
    assert flows["solar_production"].interval_minutes == pytest.approx(5.0)
    assert meta["interval_minutes"] == pytest.approx(5.0)


def _consumption_flow(
    *,
    latest_bucket_wh: object,
    reported_at: datetime,
    bucket_count: int = 2,
    previous_bucket_wh: object = 900.0,
    start_date: str | None = "2024-01-01",
    interval_minutes: float = 5.0,
    update_pending: bool | None = False,
) -> SiteEnergyFlow:
    return SiteEnergyFlow(
        value_kwh=2.0,
        bucket_count=bucket_count,
        fields_used=["consumption"],
        start_date=start_date,
        last_report_date=reported_at,
        update_pending=update_pending,
        interval_minutes=interval_minutes,
        latest_bucket_wh=latest_bucket_wh,  # type: ignore[arg-type]
        previous_bucket_wh=previous_bucket_wh,  # type: ignore[arg-type]
        raw_bucket_count=bucket_count,
    )


def test_site_consumption_power_uses_active_bucket_delta(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    sensor = EnphaseSiteConsumptionPowerSensor(coord)
    base_ts = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=1)
    coord.energy.site_energy = {
        "consumption": _consumption_flow(
            latest_bucket_wh=1000.0,
            reported_at=base_ts,
        )
    }

    assert sensor.native_value is None
    assert sensor.extra_state_attributes["method"] == "seeded"

    coord.energy.site_energy["consumption"] = _consumption_flow(
        latest_bucket_wh=1100.0,
        reported_at=base_ts + timedelta(minutes=5),
    )

    assert sensor.native_value == 1200
    assert sensor.translation_key == "site_consumption_power"
    assert sensor.unique_id.endswith("_site_consumption_power")
    assert sensor.extra_state_attributes == {
        "sampled_at_utc": (base_ts + timedelta(minutes=5)).isoformat(),
        "last_window_seconds": 300.0,
        "method": "consumption_bucket_delta",
    }

    coord.energy.site_energy["consumption"] = _consumption_flow(
        latest_bucket_wh=1100.0,
        reported_at=base_ts + timedelta(minutes=10),
    )
    assert sensor.native_value == 0


def test_site_consumption_power_ignores_historical_bucket_corrections(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    sensor = EnphaseSiteConsumptionPowerSensor(coord)
    base_ts = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=1)
    first, _ = coord.energy._aggregate_site_energy(
        {
            "consumption": [1000.0, 2000.0],
            "last_report_date": base_ts.timestamp(),
            "interval_minutes": 5,
        }
    )
    coord.energy.site_energy = first
    assert sensor.native_value is None

    corrected, _ = coord.energy._aggregate_site_energy(
        {
            "consumption": [9000.0, 2100.0],
            "production": [999999.0],
            "charge": [888888.0],
            "last_report_date": (base_ts + timedelta(minutes=5)).timestamp(),
            "interval_minutes": 5,
        }
    )
    coord.energy.site_energy = corrected

    assert sensor.native_value == 1200


def test_site_consumption_power_retains_baseline_after_zero_lifetime_dropout(
    coordinator_factory,
    monkeypatch,
) -> None:
    coord = coordinator_factory()
    sensor = EnphaseSiteConsumptionPowerSensor(coord)
    base_ts = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=5)

    first, _ = coord.energy._aggregate_site_energy(  # noqa: SLF001
        {
            "consumption": [1000.0, 2000.0],
            "last_report_date": base_ts.timestamp(),
            "interval_minutes": 5,
        }
    )
    coord.energy.site_energy = first
    assert sensor.native_value is None

    second, _ = coord.energy._aggregate_site_energy(  # noqa: SLF001
        {
            "consumption": [1000.0, 2100.0],
            "last_report_date": (base_ts + timedelta(minutes=5)).timestamp(),
            "interval_minutes": 5,
        }
    )
    coord.energy.site_energy = second
    assert sensor.native_value == 1200

    dropout, _ = coord.energy._aggregate_site_energy(  # noqa: SLF001
        {
            "consumption": [0.0, 0.0],
            "last_report_date": (base_ts + timedelta(minutes=10)).timestamp(),
            "interval_minutes": 5,
        }
    )
    monkeypatch.setattr(
        sensor_mod.dt_util, "utcnow", lambda: base_ts + timedelta(minutes=10)
    )
    coord.energy.site_energy = dropout
    assert dropout["consumption"].value_kwh == pytest.approx(3.1)
    assert sensor.native_value == 1200
    assert sensor.available is True
    assert sensor.extra_state_attributes["method"] == "invalid_bucket"

    recovered, _ = coord.energy._aggregate_site_energy(  # noqa: SLF001
        {
            "consumption": [1000.0, 2200.0],
            "last_report_date": (base_ts + timedelta(minutes=15)).timestamp(),
            "interval_minutes": 5,
        }
    )
    monkeypatch.setattr(
        sensor_mod.dt_util, "utcnow", lambda: base_ts + timedelta(minutes=15)
    )
    coord.energy.site_energy = recovered
    assert recovered["consumption"].last_reset_at is None
    assert sensor.native_value == 600
    assert sensor.extra_state_attributes["method"] == "consumption_bucket_delta"

    next_sample, _ = coord.energy._aggregate_site_energy(  # noqa: SLF001
        {
            "consumption": [1000.0, 2300.0],
            "last_report_date": (base_ts + timedelta(minutes=20)).timestamp(),
            "interval_minutes": 5,
        }
    )
    monkeypatch.setattr(
        sensor_mod.dt_util, "utcnow", lambda: base_ts + timedelta(minutes=20)
    )
    coord.energy.site_energy = next_sample
    assert sensor.native_value == 1200


def test_site_consumption_power_handles_bucket_rollover(coordinator_factory) -> None:
    coord = coordinator_factory()
    sensor = EnphaseSiteConsumptionPowerSensor(coord)
    base_ts = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=1)
    coord.energy.site_energy = {
        "consumption": _consumption_flow(
            latest_bucket_wh=1000.0,
            previous_bucket_wh=800.0,
            bucket_count=2,
            reported_at=base_ts,
        )
    }
    assert sensor.native_value is None

    coord.energy.site_energy["consumption"] = _consumption_flow(
        latest_bucket_wh=50.0,
        previous_bucket_wh=1100.0,
        bucket_count=3,
        reported_at=base_ts + timedelta(minutes=5),
    )

    assert sensor.native_value == 1800
    assert sensor.extra_state_attributes["method"] == "consumption_bucket_rollover"


def test_site_consumption_power_reseeds_decreasing_rollover_bucket(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    sensor = EnphaseSiteConsumptionPowerSensor(coord)
    base_ts = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=1)
    coord.energy.site_energy = {
        "consumption": _consumption_flow(
            latest_bucket_wh=1000.0,
            previous_bucket_wh=800.0,
            bucket_count=2,
            reported_at=base_ts,
        )
    }
    assert sensor.native_value is None

    coord.energy.site_energy["consumption"] = _consumption_flow(
        latest_bucket_wh=200.0,
        previous_bucket_wh=900.0,
        bucket_count=3,
        reported_at=base_ts + timedelta(minutes=5),
    )

    assert sensor.native_value is None
    assert sensor.extra_state_attributes["method"] == "bucket_discontinuity"


@pytest.mark.parametrize(
    ("next_flow", "expected_method"),
    [
        ({"latest_bucket_wh": 900.0}, "bucket_discontinuity"),
        ({"latest_bucket_wh": None}, "invalid_bucket"),
        ({"latest_bucket_wh": float("nan")}, "invalid_bucket"),
        ({"latest_bucket_wh": 1100.0, "bucket_count": 4}, "bucket_discontinuity"),
        (
            {"latest_bucket_wh": 1100.0, "start_date": "2024-01-02"},
            "bucket_discontinuity",
        ),
        (
            {"latest_bucket_wh": 1100.0, "interval_minutes": 10.0},
            "interval_discontinuity",
        ),
    ],
)
def test_site_consumption_power_reseeds_untrustworthy_samples(
    coordinator_factory,
    next_flow,
    expected_method,
) -> None:
    coord = coordinator_factory()
    sensor = EnphaseSiteConsumptionPowerSensor(coord)
    base_ts = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=1)
    coord.energy.site_energy = {
        "consumption": _consumption_flow(
            latest_bucket_wh=1000.0,
            reported_at=base_ts,
        )
    }
    assert sensor.native_value is None

    coord.energy.site_energy["consumption"] = _consumption_flow(
        reported_at=base_ts + timedelta(minutes=5),
        **next_flow,
    )

    assert sensor.native_value is None
    assert sensor.extra_state_attributes["method"] == expected_method


def test_site_consumption_power_ignores_pending_and_repeated_samples(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    sensor = EnphaseSiteConsumptionPowerSensor(coord)
    base_ts = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=1)
    coord.energy.site_energy = {
        "consumption": _consumption_flow(
            latest_bucket_wh=1000.0,
            reported_at=base_ts,
        )
    }
    assert sensor.native_value is None
    coord.energy.site_energy["consumption"] = _consumption_flow(
        latest_bucket_wh=1100.0,
        reported_at=base_ts + timedelta(minutes=5),
    )
    assert sensor.native_value == 1200

    coord.energy.site_energy["consumption"] = _consumption_flow(
        latest_bucket_wh=9000.0,
        reported_at=base_ts + timedelta(minutes=10),
        update_pending=True,
    )
    assert sensor.native_value == 1200

    coord.energy.site_energy["consumption"] = _consumption_flow(
        latest_bucket_wh=1100.0,
        reported_at=base_ts + timedelta(minutes=5),
    )
    assert sensor.native_value == 1200


def test_site_consumption_power_ignores_out_of_order_source_sample(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    sensor = EnphaseSiteConsumptionPowerSensor(coord)
    base_ts = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=1)
    coord.energy.site_energy = {
        "consumption": _consumption_flow(
            latest_bucket_wh=1000.0,
            reported_at=base_ts,
        )
    }
    assert sensor.native_value is None
    coord.energy.site_energy["consumption"] = _consumption_flow(
        latest_bucket_wh=1100.0,
        reported_at=base_ts + timedelta(minutes=5),
    )
    assert sensor.native_value == 1200

    coord.energy.site_energy["consumption"] = _consumption_flow(
        latest_bucket_wh=1050.0,
        reported_at=base_ts + timedelta(minutes=2),
    )
    assert sensor.native_value == 1200
    assert (
        sensor.extra_state_attributes["sampled_at_utc"]
        == (base_ts + timedelta(minutes=5)).isoformat()
    )

    coord.energy.site_energy["consumption"] = _consumption_flow(
        latest_bucket_wh=1200.0,
        reported_at=base_ts + timedelta(minutes=10),
    )
    assert sensor.native_value == 1200


def test_site_consumption_power_interval_floor_and_long_gap(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    sensor = EnphaseSiteConsumptionPowerSensor(coord)
    base_ts = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=1)
    coord.energy.site_energy = {
        "consumption": _consumption_flow(
            latest_bucket_wh=1000.0,
            interval_minutes=10,
            reported_at=base_ts,
        )
    }
    assert sensor.native_value is None
    coord.energy.site_energy["consumption"] = _consumption_flow(
        latest_bucket_wh=1100.0,
        interval_minutes=10,
        reported_at=base_ts + timedelta(minutes=5),
    )
    assert sensor.native_value == 600

    coord.energy.site_energy["consumption"] = _consumption_flow(
        latest_bucket_wh=1500.0,
        interval_minutes=10,
        reported_at=base_ts + timedelta(minutes=40),
    )
    assert sensor.native_value == 600
    assert sensor.available is False
    assert sensor.extra_state_attributes["method"] == "interval_discontinuity"


def test_site_consumption_power_delayed_sample_remains_available(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    sensor = EnphaseSiteConsumptionPowerSensor(coord)
    base_ts = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=25)
    coord.energy.site_energy = {
        "consumption": _consumption_flow(
            latest_bucket_wh=1000.0,
            reported_at=base_ts,
        )
    }
    assert sensor.native_value is None
    coord.energy.site_energy["consumption"] = _consumption_flow(
        latest_bucket_wh=1100.0,
        reported_at=base_ts + timedelta(minutes=5),
    )
    assert sensor.native_value == 1200
    assert sensor.available is True


def test_site_consumption_power_rejects_future_sample_and_recovers(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    sensor = EnphaseSiteConsumptionPowerSensor(coord)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    coord.energy.site_energy = {
        "consumption": _consumption_flow(
            latest_bucket_wh=1000.0,
            reported_at=now + timedelta(minutes=2),
        )
    }
    assert sensor.native_value is None
    assert sensor._last_energy_ts is None

    coord.energy.site_energy["consumption"] = _consumption_flow(
        latest_bucket_wh=1000.0,
        reported_at=now - timedelta(minutes=5),
    )
    assert sensor.native_value is None

    coord.energy.site_energy["consumption"] = _consumption_flow(
        latest_bucket_wh=1100.0,
        reported_at=now,
    )
    assert sensor.native_value == 1200
    assert sensor.available is True


def test_site_consumption_power_restore_data_round_trip() -> None:
    restored = _SiteConsumptionPowerRestoreData.from_dict(
        _SiteConsumptionPowerRestoreData(
            latest_bucket_wh=1100.0,
            raw_bucket_count=2,
            start_date="2024-01-01",
            energy_ts=1_700_000_000.0,
            interval_minutes=5.0,
            last_power_w=1200,
            last_window_seconds=300.0,
            method="consumption_bucket_delta",
        ).as_dict()
    )

    assert restored.last_power_w == 1200
    assert restored.latest_bucket_wh == pytest.approx(1100.0)
    assert _SiteConsumptionPowerRestoreData.from_dict(None).last_power_w is None
    invalid = _SiteConsumptionPowerRestoreData.from_dict(
        {
            "latest_bucket_wh": "bad",
            "raw_bucket_count": "bad",
            "energy_ts": float("inf"),
        }
    )
    assert invalid.latest_bucket_wh is None
    assert invalid.raw_bucket_count is None
    assert invalid.energy_ts is None


@pytest.mark.asyncio
async def test_site_consumption_power_validates_and_uses_restored_baseline(
    hass,
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    base_ts = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=5)
    coord.energy.site_energy = {
        "consumption": _consumption_flow(
            latest_bucket_wh=1100.0,
            reported_at=base_ts,
        )
    }
    sensor = EnphaseSiteConsumptionPowerSensor(coord)
    sensor.hass = hass
    sensor.entity_id = "sensor.enphase_sensor"
    sensor.async_get_last_extra_data = AsyncMock(
        return_value=_SiteConsumptionPowerRestoreData(
            latest_bucket_wh=1100.0,
            raw_bucket_count=2,
            start_date="2024-01-01",
            energy_ts=base_ts.timestamp(),
            interval_minutes=5.0,
            last_power_w=1200,
            last_window_seconds=300.0,
            method="consumption_bucket_delta",
        )
    )

    await sensor.async_added_to_hass()

    assert sensor.available is True
    assert sensor.native_value == 1200
    stored = sensor.extra_restore_state_data
    assert stored.as_dict()["last_power_w"] == 1200

    coord.energy.site_energy["consumption"] = _consumption_flow(
        latest_bucket_wh=1200.0,
        reported_at=base_ts + timedelta(minutes=5),
    )
    assert sensor.native_value == 1200
    await sensor.async_will_remove_from_hass()


@pytest.mark.asyncio
async def test_site_consumption_power_rejects_invalid_or_mismatched_restore(
    hass,
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    base_ts = datetime.now(timezone.utc).replace(microsecond=0)
    coord.energy.site_energy = {
        "consumption": _consumption_flow(
            latest_bucket_wh=1200.0,
            reported_at=base_ts,
        )
    }
    invalid = EnphaseSiteConsumptionPowerSensor(coord)
    invalid.hass = hass
    invalid.entity_id = "sensor.enphase_invalid"
    invalid.async_get_last_extra_data = AsyncMock(
        return_value=_SiteConsumptionPowerRestoreData(
            None, None, None, None, None, None, None, None
        )
    )
    await invalid.async_added_to_hass()
    assert invalid.native_value is None

    mismatched = EnphaseSiteConsumptionPowerSensor(coord)
    mismatched.hass = hass
    mismatched.entity_id = "sensor.enphase_mismatched"
    mismatched.async_get_last_extra_data = AsyncMock(
        return_value=_SiteConsumptionPowerRestoreData(
            latest_bucket_wh=1100.0,
            raw_bucket_count=2,
            start_date="2024-01-01",
            energy_ts=base_ts.timestamp(),
            interval_minutes=5.0,
            last_power_w=1200,
            last_window_seconds=300.0,
            method="consumption_bucket_delta",
        )
    )
    await mismatched.async_added_to_hass()
    assert mismatched.available is False
    assert mismatched.extra_state_attributes["method"] == "restore_mismatch"

    coord.energy.site_energy["consumption"] = _consumption_flow(
        latest_bucket_wh=1200.0,
        reported_at=base_ts,
        interval_minutes=10.0,
    )
    interval_mismatch = EnphaseSiteConsumptionPowerSensor(coord)
    interval_mismatch.hass = hass
    interval_mismatch.entity_id = "sensor.enphase_interval_mismatch"
    interval_mismatch.async_get_last_extra_data = AsyncMock(
        return_value=_SiteConsumptionPowerRestoreData(
            latest_bucket_wh=1200.0,
            raw_bucket_count=2,
            start_date="2024-01-01",
            energy_ts=base_ts.timestamp(),
            interval_minutes=5.0,
            last_power_w=1200,
            last_window_seconds=300.0,
            method="consumption_bucket_delta",
        )
    )
    await interval_mismatch.async_added_to_hass()
    assert interval_mismatch.available is False
    assert interval_mismatch.extra_state_attributes["method"] == "restore_mismatch"

    future_restore = EnphaseSiteConsumptionPowerSensor(coord)
    future_restore.hass = hass
    future_restore.entity_id = "sensor.enphase_future_restore"
    future_restore.async_get_last_extra_data = AsyncMock(
        return_value=_SiteConsumptionPowerRestoreData(
            latest_bucket_wh=1200.0,
            raw_bucket_count=2,
            start_date="2024-01-01",
            energy_ts=(base_ts + timedelta(hours=1)).timestamp(),
            interval_minutes=10.0,
            last_power_w=1200,
            last_window_seconds=600.0,
            method="consumption_bucket_delta",
        )
    )
    await future_restore.async_added_to_hass()
    assert future_restore.native_value is None
    assert future_restore._last_energy_ts == base_ts.timestamp()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("changes", "elapsed_seconds", "reason"),
    [
        ({"start_date": "2024-01-02"}, 300, "bucket_discontinuity"),
        ({"bucket_count": 4}, 300, "bucket_discontinuity"),
        ({"interval_minutes": 10}, 300, "interval_discontinuity"),
        ({}, 1801, "interval_discontinuity"),
    ],
)
async def test_consumption_newer_incompatible_sample_discards_unvalidated_restore(
    hass, coordinator_factory, monkeypatch, changes, elapsed_seconds, reason
):
    coord = coordinator_factory()
    coord.update_interval = None
    restored_at = datetime.now(timezone.utc) - timedelta(seconds=elapsed_seconds)
    now = [restored_at + timedelta(seconds=elapsed_seconds)]
    monkeypatch.setattr(sensor_mod.dt_util, "utcnow", lambda: now[0])
    coord.energy.site_energy = {
        "consumption": _consumption_flow(
            latest_bucket_wh=1150, reported_at=now[0], **changes
        )
    }
    sensor = EnphaseSiteConsumptionPowerSensor(coord)
    sensor.hass = hass
    sensor.entity_id = "sensor.enphase_sensor"
    sensor.async_get_last_extra_data = AsyncMock(
        return_value=_SiteConsumptionPowerRestoreData(
            latest_bucket_wh=1100,
            raw_bucket_count=2,
            start_date="2024-01-01",
            energy_ts=restored_at.timestamp(),
            interval_minutes=5,
            last_power_w=1200,
            last_window_seconds=300,
            method="consumption_bucket_delta",
            power_sample_ts=restored_at.timestamp(),
        )
    )
    await sensor.async_added_to_hass()
    try:
        assert not sensor.available
        assert sensor.native_value is None
        assert sensor.extra_state_attributes["sampled_at_utc"] is None
        assert sensor.extra_restore_state_data.as_dict()["last_power_w"] is None
        assert sensor._cancel_freshness_expiry is None
        diagnostics = coord.energy.consumption_power_diagnostics
        assert diagnostics["using_cached"] is False
        assert diagnostics["last_rejection"]["reason"] == reason

        # The next comparable sample recovers from the newly seeded baseline.
        interval_minutes = changes.get("interval_minutes", 5)
        now[0] += timedelta(minutes=interval_minutes)
        coord.energy.site_energy["consumption"] = _consumption_flow(
            latest_bucket_wh=1250, reported_at=now[0], **changes
        )
        sensor.async_write_ha_state = Mock()
        coord.async_update_listeners()
        await hass.async_block_till_done()
        assert sensor.available
        assert sensor.native_value == round(100 * 60 / interval_minutes)
        assert sensor.extra_state_attributes["sampled_at_utc"] == now[0].isoformat()
        assert sensor._cancel_freshness_expiry is not None
    finally:
        await sensor.async_will_remove_from_hass()


def test_site_consumption_power_guard_paths(coordinator_factory, monkeypatch) -> None:
    coord = coordinator_factory()
    sensor = EnphaseSiteConsumptionPowerSensor(coord)

    assert sensor.available is False
    assert sensor._coerce_positive_int("bad") is None
    coord.energy.site_energy = None  # type: ignore[assignment]
    assert sensor._flow_data() == {}
    coord.energy.site_energy = {"consumption": {"latest_bucket_wh": 1.0}}
    assert sensor._flow_data() == {"latest_bucket_wh": 1.0}

    base_ts = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=5)
    coord.energy.site_energy = {
        "consumption": _consumption_flow(
            latest_bucket_wh=1000.0,
            reported_at=base_ts,
            interval_minutes=0,
        )
    }
    assert sensor.native_value is None
    assert sensor._last_interval_minutes == 5.0

    coord.energy.site_energy["consumption"] = _consumption_flow(
        latest_bucket_wh=1100.0,
        reported_at=base_ts + timedelta(minutes=5),
        interval_minutes=0,
    )
    assert sensor.native_value == 1200
    monkeypatch.setattr(
        sensor_mod.dt_util,
        "utcnow",
        lambda: (base_ts + timedelta(minutes=6)).replace(tzinfo=None),
    )
    assert not sensor._timestamp_is_too_far_in_future(base_ts.timestamp())

    monkeypatch.setattr(
        sensor_mod.dt_util, "utcnow", lambda: base_ts + timedelta(minutes=6)
    )
    coord.last_success_utc = None
    coord.last_update_success = False
    assert sensor.available is False

    missing_timestamp = EnphaseSiteConsumptionPowerSensor(coordinator_factory())
    missing_timestamp._coord.energy.site_energy = {
        "consumption": _consumption_flow(
            latest_bucket_wh=1000.0,
            reported_at=base_ts,
        )
    }
    missing_timestamp._coord.energy.site_energy["consumption"].last_report_date = None
    assert missing_timestamp.native_value is None


@pytest.mark.parametrize(
    ("payload", "expected"),
    [(None, 5.0), ({"interval": 10}, 10.0), ({"interval_minutes": 0}, 5.0)],
)
def test_site_energy_interval_minutes(coordinator_factory, payload, expected) -> None:
    manager = coordinator_factory().energy

    assert manager._site_energy_interval_minutes(payload) == expected


def test_latest_energy_buckets_rejects_invalid_tail_values(coordinator_factory) -> None:
    manager = coordinator_factory().energy

    assert manager._latest_energy_buckets(None) == (None, None, 0)
    assert manager._latest_energy_buckets([100.0, -1.0]) == (None, 100.0, 2)
    assert manager._latest_energy_buckets([float("nan")]) == (None, None, 1)


@pytest.mark.asyncio
async def test_async_refresh_site_energy_parsed_none(monkeypatch, coordinator_factory):
    coord = coordinator_factory()
    coord.client.lifetime_energy = AsyncMock(return_value={"bad": "payload"})
    monkeypatch.setattr(
        coord.energy, "_aggregate_site_energy", lambda payload, **kwargs: None
    )
    await coord.energy._async_refresh_site_energy()  # noqa: SLF001
    assert coord.energy.site_energy == {}
    assert (
        coord.energy.site_energy_fetch_diagnostics["last_outcome"] == "invalid_payload"
    )
    assert coord.energy.site_energy_fetch_diagnostics["failure_count"] == 1


@pytest.mark.asyncio
async def test_async_refresh_site_energy_marks_service_unavailable(coordinator_factory):
    coord = coordinator_factory()
    coord.client.lifetime_energy = AsyncMock(side_effect=SiteEnergyUnavailable("down"))
    await coord.energy._async_refresh_site_energy(force=True)  # noqa: SLF001
    assert coord.energy.service_available is False
    assert coord.energy.service_backoff_active is True


@pytest.mark.asyncio
async def test_async_refresh_site_energy_handles_generic_fetch_failure(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord.client.lifetime_energy = AsyncMock(side_effect=RuntimeError("boom"))

    await coord.energy._async_refresh_site_energy(force=True)  # noqa: SLF001

    assert coord.energy.site_energy == {}
    assert coord.energy.service_available is False
    assert coord.energy.service_backoff_active is True


def test_site_energy_mark_service_available_resets_state(coordinator_factory) -> None:
    coord = coordinator_factory()
    energy = coord.energy
    energy._service_available = False
    energy._service_failures = 2
    energy._service_last_error = "down"
    energy._service_backoff_until = time.monotonic() + 60
    energy._mark_service_available()  # noqa: SLF001
    assert energy.service_available is True
    assert energy.service_failures == 0
    assert energy.service_last_error is None


def test_site_energy_note_service_unavailable_default_and_backoff_error(
    coordinator_factory, monkeypatch
) -> None:
    coord = coordinator_factory()
    energy = coord.energy

    calls = {"count": 0}

    def fake_utcnow():
        calls["count"] += 1
        if calls["count"] == 1:
            return datetime(2025, 1, 1, tzinfo=timezone.utc)
        raise RuntimeError("boom")

    monkeypatch.setattr(
        "custom_components.enphase_ev.energy.dt_util.utcnow", fake_utcnow
    )

    energy._note_service_unavailable(None)  # noqa: SLF001

    assert energy.service_last_error == "Site energy unavailable"
    assert energy.service_backoff_ends_utc is None


@pytest.mark.asyncio
async def test_async_refresh_site_energy_returns_on_backoff(coordinator_factory):
    coord = coordinator_factory()
    coord.client.lifetime_energy = AsyncMock(return_value={"data": {}})
    coord.energy._service_backoff_until = time.monotonic() + 60  # noqa: SLF001

    await coord.energy._async_refresh_site_energy(force=True)  # noqa: SLF001

    coord.client.lifetime_energy.assert_not_awaited()


def test_collect_site_metrics_includes_site_energy_meta(coordinator_factory) -> None:
    coord = coordinator_factory()
    coord.energy._site_energy_meta = {
        "start_date": "2024-01-01",
        "last_report_date": datetime(2024, 1, 2, tzinfo=timezone.utc),
        "update_pending": True,
    }
    coord.energy._site_energy_cache_ts = None
    metrics = coord.collect_site_metrics()
    assert "site_energy" in metrics
    assert metrics["site_energy"]["start_date"] == "2024-01-01"


@pytest.mark.asyncio
async def test_success_clears_reauth_issue(
    hass, monkeypatch, mock_issue_registry, coordinator_factory
):
    coord = coordinator_factory()
    coord.client.status = AsyncMock(return_value={"evChargerData": []})
    coord._fake_unauth = 1

    def _get(self):
        return getattr(self, "_fake_unauth", 0)

    def _set(self, val):
        if val == 0 and getattr(self, "_fake_unauth", 0) > 0:
            return
        self._fake_unauth = val

    monkeypatch.setattr(
        coord.__class__, "_unauth_errors", property(_get, _set), raising=False
    )
    await coord._async_update_data()
    assert ("enphase_ev", "reauth_required") in mock_issue_registry.deleted
    assert (
        len([d for d in mock_issue_registry.deleted if d[1] == "reauth_required"]) >= 2
    )


@pytest.mark.asyncio
async def test_summary_ip_address_empty_string(monkeypatch, coordinator_factory):
    coord = coordinator_factory()
    coord.client.status = AsyncMock(
        return_value={
            "evChargerData": [
                {
                    "sn": "SN1",
                    "name": "Test",
                    "networkConfig": {"ipaddr": ""},
                    "connectors": [{}],
                    "session_d": {},
                }
            ]
        }
    )
    coord._configured_serials = {"SN1"}
    coord.serials = {"SN1"}
    coord._serial_order = ["SN1"]
    coord.data = {"SN1": {}}
    coord._amp_restart_tasks = {}
    await coord._async_update_data()
    assert coord.data["SN1"].get("ip_address") is None


@pytest.mark.asyncio
async def test_summary_ip_address_empty_string_list(monkeypatch, coordinator_factory):
    coord = coordinator_factory()

    class FlakyStr(str):
        def __new__(cls, value=""):
            obj = super().__new__(cls, value)
            obj._count = 0
            return obj

        def __bool__(self):
            self._count += 1
            if self._count < 3:
                return True
            return False

    coord.client.status = AsyncMock(
        return_value={
            "evChargerData": [
                {
                    "sn": "SN1",
                    "name": "Test",
                    "connectors": [{}],
                    "session_d": {},
                }
            ]
        }
    )
    coord.summary.async_fetch = AsyncMock(
        return_value=[
            {
                "serialNumber": "SN1",
                "networkConfig": [{"ipaddr": (flaky := FlakyStr(""))}],
                "connectors": [{}],
            }
        ]
    )
    coord._configured_serials = {"SN1"}
    coord.serials = {"SN1"}
    coord._serial_order = ["SN1"]
    coord.data = {"SN1": {}}
    coord._amp_restart_tasks = {}
    await coord._async_update_data()
    assert coord.data["SN1"].get("ip_address") is None
    assert flaky._count >= 3


def test_slow_interval_floor_handles_bad_update_interval(
    monkeypatch, coordinator_factory
):
    coord = coordinator_factory()

    class BadInterval:
        def total_seconds(self):
            raise ValueError("bad")

    monkeypatch.setattr(
        coord.__class__, "update_interval", property(lambda self: BadInterval())
    )
    assert coord._slow_interval_floor() >= 1


def test_site_energy_import_diff_fallback(coordinator_factory) -> None:
    coord = coordinator_factory()
    payload = {
        "consumption": [500, 500],
        "solar_home": [100, None],
        "start_date": "2024-02-01",
        "interval_minutes": 60,
    }
    flows, _meta = coord.energy._aggregate_site_energy(payload)  # noqa: SLF001
    assert flows is not None
    assert flows["grid_import"].fields_used == ["consumption", "solar_home"]
    assert flows["grid_import"].value_kwh == pytest.approx(0.9)
    assert flows["grid_import"].bucket_count == 1


def test_site_energy_import_diff_with_battery_home(coordinator_factory) -> None:
    coord = coordinator_factory()
    payload = {
        "consumption": [1000, 500],
        "solar_home": [500, 100],
        "battery_home": [400, 300],
        "interval_minutes": 60,
    }
    flows, _meta = coord.energy._aggregate_site_energy(payload)  # noqa: SLF001
    assert flows is not None
    # Derived grid_home: (1500-600-700)=200 Wh
    assert flows["grid_import"].value_kwh == pytest.approx(0.2)
    assert flows["grid_import"].fields_used == [
        "consumption",
        "solar_home",
        "battery_home",
    ]


def test_site_energy_import_diff_skips_when_battery_overlaps(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    payload = {
        "consumption": [500],
        "solar_home": [200],
        "battery_home": [400],
        "interval_minutes": 60,
    }
    flows, _meta = coord.energy._aggregate_site_energy(payload)  # noqa: SLF001
    assert "grid_import" not in flows


def test_site_energy_import_fallbacks_to_grid_home(coordinator_factory) -> None:
    coord = coordinator_factory()
    payload = {
        "consumption": [500],
        "grid_home": [500],
        "interval_minutes": 60,
    }
    flows, _meta = coord.energy._aggregate_site_energy(payload)  # noqa: SLF001
    assert flows["grid_import"].value_kwh == pytest.approx(0.5)
    assert flows["grid_import"].fields_used == ["grid_home"]


def test_site_energy_import_adds_grid_battery_to_derived_home_import(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    payload = {
        "consumption": [1000],
        "solar_home": [400],
        "battery_home": [300],
        "grid_battery": [150],
        "interval_minutes": 60,
    }
    flows, _meta = coord.energy._aggregate_site_energy(payload)  # noqa: SLF001
    assert flows is not None
    assert flows["grid_import"].value_kwh == pytest.approx(0.45)
    assert flows["grid_import"].fields_used == [
        "consumption",
        "solar_home",
        "battery_home",
        "grid_battery",
    ]


def test_site_energy_import_direct_channel_takes_precedence(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    payload = {
        "import": [500],
        "grid_home": [999],
        "grid_battery": [999],
        "consumption": [999],
        "solar_home": [0],
        "battery_home": [0],
        "interval_minutes": 60,
    }
    flows, _meta = coord.energy._aggregate_site_energy(payload)  # noqa: SLF001
    assert flows is not None
    assert flows["grid_import"].value_kwh == pytest.approx(0.5)
    assert flows["grid_import"].fields_used == ["import"]


def test_site_energy_sparse_positive_import_channel_falls_back_to_component_totals(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    payload = {
        "import": [500, None, None],
        "grid_home": [600, 700, 800],
        "grid_battery": [50, 60, 70],
        "interval_minutes": 60,
    }
    flows, _meta = coord.energy._aggregate_site_energy(payload)  # noqa: SLF001
    assert flows is not None
    assert flows["grid_import"].value_kwh == pytest.approx(2.28)
    assert flows["grid_import"].bucket_count == 3
    assert flows["grid_import"].fields_used == ["grid_home", "grid_battery"]


def test_site_energy_sparse_zero_import_channel_falls_back_to_component_totals(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    payload = {
        "import": [0, None],
        "consumption": [999],
        "solar_home": [0],
        "battery_home": [0],
        "grid_home": [999],
        "grid_battery": [999],
        "interval_minutes": 60,
    }
    flows, _meta = coord.energy._aggregate_site_energy(payload)  # noqa: SLF001
    assert flows is not None
    assert flows["grid_import"].value_kwh == pytest.approx(1.998)
    assert flows["grid_import"].fields_used == ["grid_home", "grid_battery"]


def test_site_energy_zero_import_channel_keeps_zero_when_fallback_is_empty(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    payload = {
        "import": [0],
        "consumption": [0],
        "solar_home": [0],
        "battery_home": [0],
        "interval_minutes": 60,
    }
    flows, _meta = coord.energy._aggregate_site_energy(payload)  # noqa: SLF001
    assert flows is not None
    assert flows["grid_import"].value_kwh == pytest.approx(0.0)
    assert flows["grid_import"].fields_used == ["import"]


def test_site_energy_zero_grid_home_channel_falls_back_to_derived_home_import(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    payload = {
        "grid_home": [0, None],
        "consumption": [500],
        "solar_home": [100],
        "battery_home": [100],
        "interval_minutes": 60,
    }
    flows, _meta = coord.energy._aggregate_site_energy(payload)  # noqa: SLF001
    assert flows is not None
    assert flows["grid_import"].value_kwh == pytest.approx(0.3)
    assert flows["grid_import"].fields_used == [
        "consumption",
        "solar_home",
        "battery_home",
    ]


def test_site_energy_honors_interval_minutes(coordinator_factory) -> None:
    coord = coordinator_factory()
    payload = {
        "production": [1200, 600, None],
        "interval_minutes": 15,
    }
    flows, meta = coord.energy._aggregate_site_energy(payload)  # noqa: SLF001
    assert flows is not None
    assert flows["solar_production"].value_kwh == pytest.approx(1.8)
    assert flows["solar_production"].bucket_count == 2
    assert flows["solar_production"].interval_minutes == pytest.approx(15.0)
    assert meta["interval_minutes"] == pytest.approx(15.0)
    assert flows["solar_production"].source_unit == "Wh"


def test_site_energy_guard_confirms_reset(coordinator_factory) -> None:
    coord = coordinator_factory()
    base_payload = {
        "production": [1000],
        "start_date": "2024-01-01",
        "interval_minutes": 60,
    }
    flows, _ = coord.energy._aggregate_site_energy(base_payload)  # noqa: SLF001
    coord.energy.site_energy = flows

    drop_payload = {
        "production": [100],
        "start_date": "2024-01-01",
        "interval_minutes": 60,
    }
    flows_drop, _ = coord.energy._aggregate_site_energy(drop_payload)  # noqa: SLF001
    coord.energy.site_energy = flows_drop
    assert flows_drop["solar_production"].value_kwh == pytest.approx(1.0)
    assert coord.energy._site_energy_force_refresh is True  # noqa: SLF001

    flows_reset, _ = coord.energy._aggregate_site_energy(drop_payload)  # noqa: SLF001
    assert flows_reset["solar_production"].value_kwh == pytest.approx(0.1)
    assert flows_reset["solar_production"].last_reset_at is not None


def test_site_energy_zero_consumption_holds_positive_lifetime_baseline(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    healthy = {
        "consumption": [4000.0, 3_500_000.0],
        "start_date": "2023-08-10",
        "last_report_date": 1_700_000_001,
        "update_pending": False,
        "interval_minutes": 5,
    }
    flows, _ = coord.energy._aggregate_site_energy(healthy)  # noqa: SLF001
    coord.energy.site_energy = flows

    for report_date in (1_700_000_301, 1_700_000_601, 1_700_000_901):
        coord.energy._site_energy_force_refresh = False  # noqa: SLF001
        held, _ = coord.energy._aggregate_site_energy(  # noqa: SLF001
            {
                **healthy,
                "consumption": [0.0, 0.0],
                "last_report_date": report_date,
            }
        )
        coord.energy.site_energy = held

        consumption = held["consumption"]
        assert consumption.value_kwh == pytest.approx(3504.0)
        assert consumption.last_reset_at is None
        assert consumption.bucket_count == 2
        assert consumption.latest_bucket_wh == 0
        assert consumption.previous_bucket_wh == 0
        assert consumption.raw_bucket_count == 2
        assert consumption.power_sample_error == "zero_lifetime_dropout"
        assert coord.energy._site_energy_force_refresh is False  # noqa: SLF001

    recovered, _ = coord.energy._aggregate_site_energy(  # noqa: SLF001
        {
            **healthy,
            "consumption": [4100.0, 3_500_100.0],
            "last_report_date": 1_700_001_201,
        }
    )
    assert recovered["consumption"].value_kwh == pytest.approx(3504.2)
    assert recovered["consumption"].last_reset_at is None


def test_site_energy_zero_consumption_uses_guard_baseline_without_previous_flow(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    healthy, _ = coord.energy._aggregate_site_energy(  # noqa: SLF001
        {"consumption": [4000.0, 3_500_000.0], "interval_minutes": 5}
    )
    assert healthy["consumption"].value_kwh == pytest.approx(3504.0)
    coord.energy.site_energy = {}

    held, _ = coord.energy._aggregate_site_energy(  # noqa: SLF001
        {"consumption": [0.0, 0.0], "interval_minutes": 5}
    )

    assert held["consumption"].value_kwh == pytest.approx(3504.0)
    assert held["consumption"].last_reset_at is None
    assert held["consumption"].raw_bucket_count == 2
    assert held["consumption"].power_sample_error == "zero_lifetime_dropout"


def test_site_energy_initial_zero_consumption_keeps_bucket_metadata(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()

    flows, _ = coord.energy._aggregate_site_energy(  # noqa: SLF001
        {"consumption": [0.0, 0.0], "interval_minutes": 5}
    )

    consumption = flows["consumption"]
    assert consumption.value_kwh == 0.0
    assert consumption.latest_bucket_wh == 0.0
    assert consumption.previous_bucket_wh == 0.0
    assert consumption.raw_bucket_count == 2


def test_site_energy_consumption_guard_confirms_nonzero_reset(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    base, _ = coord.energy._aggregate_site_energy(  # noqa: SLF001
        {"consumption": [1000.0], "interval_minutes": 60}
    )
    coord.energy.site_energy = base

    first, _ = coord.energy._aggregate_site_energy(  # noqa: SLF001
        {"consumption": [100.0], "interval_minutes": 60}
    )
    coord.energy.site_energy = first
    assert first["consumption"].value_kwh == pytest.approx(1.0)
    assert coord.energy._site_energy_force_refresh is True  # noqa: SLF001

    confirmed, _ = coord.energy._aggregate_site_energy(  # noqa: SLF001
        {"consumption": [100.0], "interval_minutes": 60}
    )
    assert confirmed["consumption"].value_kwh == pytest.approx(0.1)
    assert confirmed["consumption"].last_reset_at is not None


@pytest.mark.asyncio
async def test_site_energy_cache_respects_ttl(monkeypatch, coordinator_factory):
    coord = coordinator_factory()
    monotonic_val = 1000.0

    async def _payload():
        return {"production": [500], "interval_minutes": 60}

    coord.client.lifetime_energy = AsyncMock(side_effect=_payload)
    monkeypatch.setattr(
        "custom_components.enphase_ev.energy.time.monotonic",
        lambda: monotonic_val,
    )

    await coord.energy._async_refresh_site_energy()  # noqa: SLF001
    assert coord.client.lifetime_energy.call_count == 1

    monotonic_val += 100
    await coord.energy._async_refresh_site_energy()  # noqa: SLF001
    assert coord.client.lifetime_energy.call_count == 1

    coord.energy._site_energy_force_refresh = True  # noqa: SLF001
    await coord.energy._async_refresh_site_energy()  # noqa: SLF001
    assert coord.client.lifetime_energy.call_count == 2

    monotonic_val += coord.energy._site_energy_cache_ttl + 1  # noqa: SLF001
    await coord.energy._async_refresh_site_energy()  # noqa: SLF001
    assert coord.client.lifetime_energy.call_count == 3


@pytest.mark.asyncio
async def test_site_energy_sensor_attributes(hass, coordinator_factory):
    coord = coordinator_factory()
    coord.energy.site_energy = {
        "solar_production": SiteEnergyFlow(
            value_kwh=1.234,
            bucket_count=3,
            fields_used=["production"],
            start_date="2024-01-01",
            last_report_date=datetime(2024, 1, 2, tzinfo=timezone.utc),
            update_pending=False,
            source_unit="Wh",
            last_reset_at="2024-01-03T00:00:00+00:00",
            interval_minutes=60,
        ),
        "evse_charging": SiteEnergyFlow(
            value_kwh=0.456,
            bucket_count=3,
            fields_used=["evse"],
            start_date="2024-01-01",
            last_report_date=datetime(2024, 1, 2, tzinfo=timezone.utc),
            update_pending=False,
            source_unit="Wh",
            last_reset_at=None,
            interval_minutes=60,
        ),
    }
    sensor = EnphaseSiteEnergySensor(
        coord,
        "solar_production",
        "site_solar_production",
        "Solar Production",
    )
    sensor.hass = hass
    sensor.entity_id = "sensor.enphase_sensor"
    await sensor.async_added_to_hass()
    assert sensor.available is True
    assert sensor.native_value == pytest.approx(1.23)
    attrs = sensor.extra_state_attributes
    assert attrs["last_reset_at"] == "2024-01-03T00:00:00+00:00"
    assert attrs["sampled_at_utc"].startswith("2024-01-02")
    assert "evse_charging_kwh" not in attrs
    assert sensor.entity_registry_enabled_default is True


def test_site_grid_power_sensor_from_lifetime_import_energy(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    sensor = EnphaseGridPowerSensor(coord)
    base_ts = datetime(2024, 1, 2, tzinfo=timezone.utc)
    coord.energy.site_energy = {
        "grid_import": SiteEnergyFlow(
            value_kwh=1.0,
            bucket_count=1,
            fields_used=["import"],
            start_date="2024-01-01",
            last_report_date=base_ts,
            update_pending=False,
            source_unit="Wh",
            last_reset_at=None,
            interval_minutes=5,
        )
    }

    assert sensor.native_value is None
    assert sensor.extra_state_attributes["method"] == "seeded"

    coord.energy.site_energy["grid_import"] = SiteEnergyFlow(
        value_kwh=1.5,
        bucket_count=1,
        fields_used=["import"],
        start_date="2024-01-01",
        last_report_date=base_ts + timedelta(minutes=5),
        update_pending=False,
        source_unit="Wh",
        last_reset_at=None,
        interval_minutes=5,
    )

    assert sensor.native_value == 6000
    assert sensor.native_value == 6000
    assert sensor.extra_state_attributes["method"] == "lifetime_energy_window"

    coord.energy.site_energy["grid_import"] = SiteEnergyFlow(
        value_kwh=1.5,
        bucket_count=1,
        fields_used=["import"],
        start_date="2024-01-01",
        last_report_date=base_ts + timedelta(minutes=10),
        update_pending=False,
        source_unit="Wh",
        last_reset_at=None,
        interval_minutes=5,
    )

    assert sensor.native_value == 0
    assert sensor.extra_state_attributes["method"] == "no_change"


def test_site_grid_power_sensor_seeds_then_uses_signed_lifetime_delta(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    sensor = EnphaseGridPowerSensor(coord)
    base_ts = datetime(2024, 1, 2, tzinfo=timezone.utc)
    coord.energy.site_energy = {
        "grid_import": SiteEnergyFlow(
            value_kwh=24.0,
            bucket_count=8,
            fields_used=["import"],
            start_date="2024-01-01",
            last_report_date=base_ts,
            update_pending=False,
            source_unit="Wh",
            last_reset_at=None,
            interval_minutes=15,
        ),
        "grid_export": SiteEnergyFlow(
            value_kwh=8.0,
            bucket_count=8,
            fields_used=["solar_grid"],
            start_date="2024-01-01",
            last_report_date=base_ts,
            update_pending=False,
            source_unit="Wh",
            last_reset_at=None,
            interval_minutes=15,
        ),
    }

    assert sensor.native_value is None
    assert sensor.extra_state_attributes["method"] == "seeded"

    coord.energy.site_energy["grid_import"] = SiteEnergyFlow(
        value_kwh=24.75,
        bucket_count=8,
        fields_used=["import"],
        start_date="2024-01-01",
        last_report_date=base_ts + timedelta(minutes=15),
        update_pending=False,
        source_unit="Wh",
        last_reset_at=None,
        interval_minutes=15,
    )
    coord.energy.site_energy["grid_export"] = SiteEnergyFlow(
        value_kwh=8.25,
        bucket_count=8,
        fields_used=["solar_grid"],
        start_date="2024-01-01",
        last_report_date=base_ts + timedelta(minutes=15),
        update_pending=False,
        source_unit="Wh",
        last_reset_at=None,
        interval_minutes=15,
    )

    assert sensor.native_value == 2000
    assert sensor.extra_state_attributes["method"] == "lifetime_energy_window"
    assert sensor.extra_state_attributes["last_window_seconds"] == pytest.approx(900.0)


def test_site_battery_power_sensor_uses_signed_lifetime_deltas(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    sensor = EnphaseBatteryPowerSensor(coord)
    base_ts = datetime(2024, 1, 2, tzinfo=timezone.utc)
    coord.energy.site_energy = {
        "battery_discharge": SiteEnergyFlow(
            value_kwh=5.0,
            bucket_count=8,
            fields_used=["discharge"],
            start_date="2024-01-01",
            last_report_date=base_ts,
            update_pending=False,
            source_unit="Wh",
            last_reset_at=None,
            interval_minutes=5,
        ),
        "battery_charge": SiteEnergyFlow(
            value_kwh=2.0,
            bucket_count=8,
            fields_used=["charge"],
            start_date="2024-01-01",
            last_report_date=base_ts,
            update_pending=False,
            source_unit="Wh",
            last_reset_at=None,
            interval_minutes=5,
        ),
    }

    assert sensor.native_value is None

    coord.energy.site_energy["battery_discharge"] = SiteEnergyFlow(
        value_kwh=5.5,
        bucket_count=8,
        fields_used=["discharge"],
        start_date="2024-01-01",
        last_report_date=base_ts + timedelta(minutes=5),
        update_pending=False,
        source_unit="Wh",
        last_reset_at=None,
        interval_minutes=5,
    )
    coord.energy.site_energy["battery_charge"] = SiteEnergyFlow(
        value_kwh=2.1,
        bucket_count=8,
        fields_used=["charge"],
        start_date="2024-01-01",
        last_report_date=base_ts + timedelta(minutes=5),
        update_pending=False,
        source_unit="Wh",
        last_reset_at=None,
        interval_minutes=5,
    )

    assert sensor.native_value == 4800
    assert sensor.extra_state_attributes["method"] == "lifetime_energy_window"


def test_site_grid_power_sensor_zero_floor_on_seed(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    sensor = EnphaseGridPowerSensor(coord)
    base_ts = datetime(2024, 1, 2, tzinfo=timezone.utc)
    coord.energy.site_energy = {
        "grid_import": SiteEnergyFlow(
            value_kwh=24.0,
            bucket_count=8,
            fields_used=["import"],
            start_date="2024-01-01",
            last_report_date=base_ts,
            update_pending=False,
            source_unit="Wh",
            last_reset_at=None,
            interval_minutes=15,
        )
    }

    assert sensor.native_value is None
    assert sensor.extra_state_attributes["method"] == "seeded"


def test_site_grid_power_sensor_reseeds_when_runtime_baseline_missing(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    sensor = EnphaseGridPowerSensor(coord)
    sensor._live_flow_sample_count = 1
    base_ts = datetime(2024, 1, 2, tzinfo=timezone.utc)
    coord.energy.site_energy = {
        "grid_import": SiteEnergyFlow(
            value_kwh=24.0,
            bucket_count=8,
            fields_used=["import"],
            start_date="2024-01-01",
            last_report_date=base_ts,
            update_pending=False,
            source_unit="Wh",
            last_reset_at=None,
            interval_minutes=15,
        )
    }

    assert sensor.native_value is None
    assert sensor.extra_state_attributes["method"] == "seeded"
    assert sensor.extra_state_attributes["last_flow_kwh"] == {"grid_import": 24.0}


def test_site_battery_power_sensor_uses_signed_charge_and_discharge_deltas(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    sensor = EnphaseBatteryPowerSensor(coord)
    base_ts = datetime(2024, 1, 2, tzinfo=timezone.utc)
    coord.energy.site_energy = {
        "battery_discharge": SiteEnergyFlow(
            value_kwh=2.0,
            bucket_count=1,
            fields_used=["discharge"],
            start_date="2024-01-01",
            last_report_date=base_ts,
            update_pending=False,
            source_unit="Wh",
            last_reset_at=None,
            interval_minutes=5,
        ),
        "battery_charge": SiteEnergyFlow(
            value_kwh=1.0,
            bucket_count=1,
            fields_used=["charge"],
            start_date="2024-01-01",
            last_report_date=base_ts,
            update_pending=False,
            source_unit="Wh",
            last_reset_at=None,
            interval_minutes=5,
        ),
    }

    assert sensor.native_value is None

    coord.energy.site_energy["battery_discharge"] = SiteEnergyFlow(
        value_kwh=2.2,
        bucket_count=1,
        fields_used=["discharge"],
        start_date="2024-01-01",
        last_report_date=base_ts + timedelta(minutes=5),
        update_pending=False,
        source_unit="Wh",
        last_reset_at=None,
        interval_minutes=5,
    )
    assert sensor.native_value == 2400

    coord.energy.site_energy["battery_charge"] = SiteEnergyFlow(
        value_kwh=1.15,
        bucket_count=1,
        fields_used=["charge"],
        start_date="2024-01-01",
        last_report_date=base_ts + timedelta(minutes=10),
        update_pending=False,
        source_unit="Wh",
        last_reset_at=None,
        interval_minutes=5,
    )
    coord.energy.site_energy["battery_discharge"] = SiteEnergyFlow(
        value_kwh=2.2,
        bucket_count=1,
        fields_used=["discharge"],
        start_date="2024-01-01",
        last_report_date=base_ts + timedelta(minutes=10),
        update_pending=False,
        source_unit="Wh",
        last_reset_at=None,
        interval_minutes=5,
    )

    assert sensor.native_value == -1800
    assert sensor.extra_state_attributes["source_flows"] == [
        "battery_discharge",
        "battery_charge",
    ]


def test_site_grid_power_sensor_from_lifetime_export_energy(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    sensor = EnphaseGridPowerSensor(coord)
    base_ts = datetime(2024, 1, 2, tzinfo=timezone.utc)
    coord.energy.site_energy = {
        "grid_export": SiteEnergyFlow(
            value_kwh=0.25,
            bucket_count=1,
            fields_used=["solar_grid"],
            start_date="2024-01-01",
            last_report_date=base_ts,
            update_pending=False,
            source_unit="Wh",
            last_reset_at=None,
            interval_minutes=5,
        )
    }

    assert sensor.native_value is None
    coord.energy.site_energy["grid_export"] = SiteEnergyFlow(
        value_kwh=0.55,
        bucket_count=1,
        fields_used=["solar_grid"],
        start_date="2024-01-01",
        last_report_date=base_ts + timedelta(minutes=5),
        update_pending=False,
        source_unit="Wh",
        last_reset_at=None,
        interval_minutes=5,
    )

    assert sensor.native_value == -3600
    assert sensor.translation_key == "site_grid_power"


def test_site_grid_power_sensor_uses_interval_floor_for_tiny_timestamp_gap(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    sensor = EnphaseGridPowerSensor(coord)
    base_ts = datetime(2024, 1, 2, tzinfo=timezone.utc)
    coord.energy.site_energy = {
        "grid_export": SiteEnergyFlow(
            value_kwh=1.0,
            bucket_count=1,
            fields_used=["solar_grid"],
            start_date="2024-01-01",
            last_report_date=base_ts,
            update_pending=False,
            source_unit="Wh",
            last_reset_at=None,
            interval_minutes=5,
        )
    }

    assert sensor.native_value is None

    coord.energy.site_energy["grid_export"] = SiteEnergyFlow(
        value_kwh=1.2,
        bucket_count=1,
        fields_used=["solar_grid"],
        start_date="2024-01-01",
        last_report_date=base_ts + timedelta(seconds=5),
        update_pending=False,
        source_unit="Wh",
        last_reset_at=None,
        interval_minutes=5,
    )

    assert sensor.native_value == -2400
    assert sensor.extra_state_attributes["last_window_seconds"] == pytest.approx(300.0)


def test_site_grid_power_sensor_stays_available_at_zero_when_channel_known(
    coordinator_factory,
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        sensor_mod.dt_util,
        "utcnow",
        lambda: datetime(2024, 1, 2, 0, 10, tzinfo=timezone.utc),
    )
    coord = coordinator_factory()
    coord.energy.site_energy = {}
    coord.energy._site_energy_meta = {  # noqa: SLF001
        "bucket_lengths": {"battery_grid": 12},
        "last_report_date": datetime(2024, 1, 2, tzinfo=timezone.utc),
    }
    sensor = EnphaseGridPowerSensor(coord)

    assert sensor.available is True
    assert sensor.native_value == 0
    assert sensor.extra_state_attributes["method"] == "seeded"


def test_site_battery_power_sensor_stays_available_at_zero_when_channel_known(
    coordinator_factory,
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        sensor_mod.dt_util,
        "utcnow",
        lambda: datetime(2024, 1, 2, 0, 10, tzinfo=timezone.utc),
    )
    coord = coordinator_factory()
    coord.energy.site_energy = {}
    coord.energy._site_energy_meta = {  # noqa: SLF001
        "bucket_lengths": {"charge": 12, "discharge": 12},
        "last_report_date": datetime(2024, 1, 2, tzinfo=timezone.utc),
    }
    sensor = EnphaseBatteryPowerSensor(coord)

    assert sensor.available is True
    assert sensor.native_value == 0
    assert device_info_fields(sensor.device_info)["identifiers"] == {
        ("enphase_ev", f"type:{coord.site_id}:cloud")
    }
    assert sensor.extra_state_attributes["source_flows"] == [
        "battery_discharge",
        "battery_charge",
    ]


def test_site_lifetime_power_sensor_waits_for_first_real_lifetime_sample(
    coordinator_factory,
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        sensor_mod.dt_util,
        "utcnow",
        lambda: datetime(2024, 1, 2, 0, 10, tzinfo=timezone.utc),
    )
    coord = coordinator_factory()
    coord.energy.site_energy = {}
    base_ts = datetime(2024, 1, 2, tzinfo=timezone.utc)
    coord.energy._site_energy_meta = {  # noqa: SLF001
        "bucket_lengths": {"import": 12},
        "last_report_date": base_ts,
    }
    sensor = EnphaseGridPowerSensor(coord)

    assert sensor.available is True
    assert sensor.native_value == 0
    assert sensor.extra_state_attributes["method"] == "seeded"
    assert sensor.extra_state_attributes["last_flow_kwh"] == {}

    coord.energy.site_energy["grid_import"] = SiteEnergyFlow(
        value_kwh=1.5,
        bucket_count=1,
        fields_used=["import"],
        start_date="2024-01-01",
        last_report_date=base_ts + timedelta(minutes=5),
        update_pending=False,
        source_unit="Wh",
        last_reset_at=None,
        interval_minutes=5,
    )

    assert sensor.available is True
    assert sensor.native_value is None
    assert sensor.native_value is None
    assert sensor.extra_state_attributes["method"] == "seeded"
    assert sensor.extra_state_attributes["last_flow_kwh"] == {"grid_import": 1.5}

    coord.energy.site_energy["grid_import"] = SiteEnergyFlow(
        value_kwh=1.7,
        bucket_count=1,
        fields_used=["import"],
        start_date="2024-01-01",
        last_report_date=base_ts + timedelta(minutes=10),
        update_pending=False,
        source_unit="Wh",
        last_reset_at=None,
        interval_minutes=5,
    )

    assert sensor.native_value == 2400
    assert sensor.extra_state_attributes["method"] == "lifetime_energy_window"


def test_site_lifetime_power_sensor_available_with_current_flow(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord.energy.site_energy = {"grid_import": {"value_kwh": 1.0}}
    sensor = EnphaseGridPowerSensor(coord)
    assert sensor.available is True
    assert "last_flow_kwh" in sensor._unrecorded_attributes  # noqa: SLF001
    assert "source_flows" in sensor._unrecorded_attributes  # noqa: SLF001
    export_sensor = EnphaseGridPowerSensor(coord)
    coord.energy.site_energy = {"grid_export": {"value_kwh": 1.0}}
    assert export_sensor.available is True


@pytest.mark.asyncio
async def test_site_lifetime_power_sensor_restores_and_handles_resets(
    hass, coordinator_factory
) -> None:
    coord = coordinator_factory()
    sensor = EnphaseBatteryPowerSensor(coord)
    sensor.hass = hass

    class LastState:
        state = "1500"
        attributes = {
            "last_flow_kwh": {
                "battery_discharge": 2.5,
                "battery_charge": 1.25,
            },
            "last_energy_ts": 1_700_000_000.0,
            "last_sample_ts": 1_700_000_000.0,
            "last_window_seconds": 300.0,
            "last_reset_at": 1_699_999_700.0,
            "method": "lifetime_energy_window",
            "last_report_date": "2023-11-14T22:13:20+00:00",
        }

    sensor.async_get_last_state = AsyncMock(return_value=LastState())
    sensor.async_get_last_extra_data = AsyncMock(return_value=None)
    await sensor.async_added_to_hass()
    assert sensor.available is False

    coord.energy.site_energy = {
        "battery_discharge": SiteEnergyFlow(
            value_kwh=2.7,
            bucket_count=1,
            fields_used=["discharge"],
            start_date="2024-01-01",
            last_report_date=datetime.fromtimestamp(1_700_000_300, tz=timezone.utc),
            update_pending=False,
            source_unit="Wh",
            last_reset_at=None,
            interval_minutes=5,
        ),
        "battery_charge": SiteEnergyFlow(
            value_kwh=1.25,
            bucket_count=1,
            fields_used=["charge"],
            start_date="2024-01-01",
            last_report_date=datetime.fromtimestamp(1_700_000_300, tz=timezone.utc),
            update_pending=False,
            source_unit="Wh",
            last_reset_at=None,
            interval_minutes=5,
        ),
    }
    assert sensor.native_value is None
    assert sensor.extra_state_attributes["method"] == "seeded"

    coord.energy.site_energy["battery_discharge"] = SiteEnergyFlow(
        value_kwh=2.9,
        bucket_count=1,
        fields_used=["discharge"],
        start_date="2024-01-01",
        last_report_date=datetime.fromtimestamp(1_700_000_600, tz=timezone.utc),
        update_pending=False,
        source_unit="Wh",
        last_reset_at=None,
        interval_minutes=5,
    )
    assert sensor.native_value == 2400

    coord.energy.site_energy["battery_discharge"] = SiteEnergyFlow(
        value_kwh=1.0,
        bucket_count=1,
        fields_used=["discharge"],
        start_date="2024-01-01",
        last_report_date=datetime.fromtimestamp(1_700_000_900, tz=timezone.utc),
        update_pending=False,
        source_unit="Wh",
        last_reset_at=None,
        interval_minutes=5,
    )
    assert sensor.native_value == 0
    attrs = sensor.extra_state_attributes
    assert attrs["method"] == "lifetime_reset"
    assert attrs["last_reset_at"] == pytest.approx(1_700_000_600.0)


@pytest.mark.asyncio
async def test_site_lifetime_power_sensor_clears_stale_restore_when_zero_channel_known(
    hass, coordinator_factory, monkeypatch
) -> None:
    monkeypatch.setattr(
        sensor_mod.dt_util,
        "utcnow",
        lambda: datetime(2024, 1, 2, 0, 10, tzinfo=timezone.utc),
    )
    coord = coordinator_factory()
    coord.energy.site_energy = {}
    coord.energy._site_energy_meta = {  # noqa: SLF001
        "bucket_lengths": {"solar_grid": 12},
        "last_report_date": datetime(2024, 1, 2, tzinfo=timezone.utc),
    }
    sensor = EnphaseGridPowerSensor(coord)
    # This parser test uses a manually attached entity and a historical clock;
    # platform timer behavior is covered by test_site_power_freshness.
    monkeypatch.setattr(sensor, "_schedule_freshness_expiry", lambda: None)
    sensor.hass = hass
    sensor.entity_id = "sensor.enphase_sensor"

    class LastState:
        state = "900"
        attributes = {
            "last_flow_kwh": {"grid_export": 0.25},
            "last_energy_ts": datetime(
                2024, 1, 1, 23, 55, tzinfo=timezone.utc
            ).timestamp(),
            "last_sample_ts": datetime(
                2024, 1, 1, 23, 55, tzinfo=timezone.utc
            ).timestamp(),
            "last_power_w": 900,
        }

    sensor.async_get_last_state = AsyncMock(return_value=LastState())
    await sensor.async_added_to_hass()

    assert sensor.available is True
    assert sensor.native_value == 0
    assert sensor.extra_state_attributes["method"] == "no_live_data"

    coord.energy.site_energy = {
        "grid_export": SiteEnergyFlow(
            value_kwh=0.2,
            bucket_count=1,
            fields_used=["solar_grid"],
            start_date="2024-01-02",
            last_report_date=datetime(2024, 1, 2, 0, 5, tzinfo=timezone.utc),
            update_pending=False,
            source_unit="Wh",
            last_reset_at=None,
            interval_minutes=5,
        )
    }
    assert sensor.available is True
    assert sensor.native_value is None
    assert sensor.extra_state_attributes["method"] == "seeded"

    coord.energy.site_energy["grid_export"] = SiteEnergyFlow(
        value_kwh=0.4,
        bucket_count=1,
        fields_used=["solar_grid"],
        start_date="2024-01-02",
        last_report_date=datetime(2024, 1, 2, 0, 10, tzinfo=timezone.utc),
        update_pending=False,
        source_unit="Wh",
        last_reset_at=None,
        interval_minutes=5,
    )
    assert sensor.native_value == -2400
    assert sensor.extra_state_attributes["method"] == "lifetime_energy_window"


@pytest.mark.asyncio
async def test_site_lifetime_power_sensor_ignores_restored_non_live_history_on_startup(
    hass, coordinator_factory, monkeypatch
) -> None:
    monkeypatch.setattr(
        sensor_mod.dt_util,
        "utcnow",
        lambda: datetime(2024, 1, 2, 0, 10, tzinfo=timezone.utc),
    )
    coord = coordinator_factory()
    sensor = EnphaseGridPowerSensor(coord)
    sensor.hass = hass
    base_ts = datetime(2024, 1, 2, tzinfo=timezone.utc)

    class LastState:
        state = "0"
        attributes = {
            "last_flow_kwh": {
                "grid_import": 0.0,
                "grid_export": 0.0,
            },
            "last_energy_ts": base_ts.timestamp(),
            "last_sample_ts": base_ts.timestamp(),
            "last_power_w": 0,
            "method": "no_live_data",
            "last_report_date": base_ts.isoformat(),
        }

    class LastExtra:
        def as_dict(self):
            return {
                "previous_live_flow_kwh": {
                    "grid_import": 1800.0,
                    "grid_export": 19000.0,
                },
                "previous_live_energy_ts": (base_ts - timedelta(minutes=5)).timestamp(),
                "previous_live_sample_ts": (base_ts - timedelta(minutes=5)).timestamp(),
                "last_live_interval_minutes": 5.0,
                "last_live_flow_sources": {
                    "grid_import": ["import"],
                    "grid_export": ["solar_grid"],
                },
                "previous_live_flow_sources": {
                    "grid_import": ["import"],
                    "grid_export": ["solar_grid"],
                },
            }

    sensor.async_get_last_state = AsyncMock(return_value=LastState())
    sensor.async_get_last_extra_data = AsyncMock(return_value=LastExtra())
    await sensor.async_added_to_hass()

    coord.energy.site_energy = {
        "grid_import": SiteEnergyFlow(
            value_kwh=1809.87,
            bucket_count=1,
            fields_used=["import"],
            start_date="2024-01-02",
            last_report_date=base_ts + timedelta(minutes=5),
            update_pending=False,
            source_unit="Wh",
            last_reset_at=None,
            interval_minutes=5,
        ),
        "grid_export": SiteEnergyFlow(
            value_kwh=19079.62,
            bucket_count=1,
            fields_used=["solar_grid"],
            start_date="2024-01-02",
            last_report_date=base_ts + timedelta(minutes=5),
            update_pending=False,
            source_unit="Wh",
            last_reset_at=None,
            interval_minutes=5,
        ),
    }

    assert sensor.available is True
    assert sensor.native_value is None
    assert sensor.extra_state_attributes["method"] == "seeded"
    assert sensor.extra_state_attributes["last_flow_kwh"] == {
        "grid_import": 1809.87,
        "grid_export": 19079.62,
    }

    coord.energy.site_energy["grid_import"] = SiteEnergyFlow(
        value_kwh=1810.07,
        bucket_count=1,
        fields_used=["import"],
        start_date="2024-01-02",
        last_report_date=base_ts + timedelta(minutes=10),
        update_pending=False,
        source_unit="Wh",
        last_reset_at=None,
        interval_minutes=5,
    )
    coord.energy.site_energy["grid_export"] = SiteEnergyFlow(
        value_kwh=19079.82,
        bucket_count=1,
        fields_used=["solar_grid"],
        start_date="2024-01-02",
        last_report_date=base_ts + timedelta(minutes=10),
        update_pending=False,
        source_unit="Wh",
        last_reset_at=None,
        interval_minutes=5,
    )

    assert sensor.native_value == 0
    assert sensor.extra_state_attributes["method"] == "no_change"


@pytest.mark.asyncio
async def test_site_lifetime_power_sensor_ignores_legacy_zeroed_history_on_startup(
    hass, coordinator_factory, monkeypatch
) -> None:
    monkeypatch.setattr(
        sensor_mod.dt_util,
        "utcnow",
        lambda: datetime(2024, 1, 2, 0, 10, tzinfo=timezone.utc),
    )
    coord = coordinator_factory()
    sensor = EnphaseGridPowerSensor(coord)
    sensor.hass = hass
    base_ts = datetime(2024, 1, 2, tzinfo=timezone.utc)

    class LastState:
        state = "0"
        attributes = {
            "last_flow_kwh": {
                "grid_import": 0.0,
                "grid_export": 0.0,
            },
            "last_energy_ts": base_ts.timestamp(),
            "last_sample_ts": base_ts.timestamp(),
            "last_power_w": 0,
            "last_report_date": base_ts.isoformat(),
        }

    class LastExtra:
        def as_dict(self):
            return {
                "previous_live_flow_kwh": {
                    "grid_import": 1800.0,
                    "grid_export": 19000.0,
                },
                "previous_live_energy_ts": (base_ts - timedelta(minutes=5)).timestamp(),
                "previous_live_sample_ts": (base_ts - timedelta(minutes=5)).timestamp(),
                "last_live_interval_minutes": 5.0,
                "last_live_flow_sources": {
                    "grid_import": ["import"],
                    "grid_export": ["solar_grid"],
                },
                "previous_live_flow_sources": {
                    "grid_import": ["import"],
                    "grid_export": ["solar_grid"],
                },
            }

    sensor.async_get_last_state = AsyncMock(return_value=LastState())
    sensor.async_get_last_extra_data = AsyncMock(return_value=LastExtra())
    await sensor.async_added_to_hass()

    coord.energy.site_energy = {
        "grid_import": SiteEnergyFlow(
            value_kwh=1809.87,
            bucket_count=1,
            fields_used=["import"],
            start_date="2024-01-02",
            last_report_date=base_ts + timedelta(minutes=5),
            update_pending=False,
            source_unit="Wh",
            last_reset_at=None,
            interval_minutes=5,
        ),
        "grid_export": SiteEnergyFlow(
            value_kwh=19079.62,
            bucket_count=1,
            fields_used=["solar_grid"],
            start_date="2024-01-02",
            last_report_date=base_ts + timedelta(minutes=5),
            update_pending=False,
            source_unit="Wh",
            last_reset_at=None,
            interval_minutes=5,
        ),
    }

    assert sensor.available is True
    assert sensor.native_value is None
    assert sensor.extra_state_attributes["method"] == "seeded"
    assert sensor.extra_state_attributes["last_flow_kwh"] == {
        "grid_import": 1809.87,
        "grid_export": 19079.62,
    }


@pytest.mark.asyncio
async def test_site_lifetime_power_sensor_restores_two_live_samples_for_same_bucket(
    hass, coordinator_factory, monkeypatch
) -> None:
    monkeypatch.setattr(
        sensor_mod.dt_util,
        "utcnow",
        lambda: datetime(2024, 1, 2, 0, 10, tzinfo=timezone.utc),
    )
    coord = coordinator_factory()
    sensor = EnphaseGridPowerSensor(coord)
    sensor.hass = hass
    monkeypatch.setattr(sensor, "_schedule_freshness_expiry", lambda: None)
    base_ts = datetime(2024, 1, 2, tzinfo=timezone.utc)

    class LastState:
        state = "6000"
        attributes = {
            "last_flow_kwh": {"grid_import": 1.5},
            "last_energy_ts": (base_ts + timedelta(minutes=5)).timestamp(),
            "last_sample_ts": (base_ts + timedelta(minutes=5)).timestamp(),
            "last_power_w": 6000,
            "last_window_seconds": 300.0,
            "last_report_date": (base_ts + timedelta(minutes=5)).isoformat(),
        }

    class LastExtra:
        def as_dict(self):
            return {
                "previous_live_flow_kwh": {"grid_import": 1.0},
                "previous_live_energy_ts": base_ts.timestamp(),
                "previous_live_sample_ts": base_ts.timestamp(),
                "last_live_interval_minutes": 5.0,
                "last_live_flow_sources": {"grid_import": ["import"]},
                "previous_live_flow_sources": {"grid_import": ["import"]},
            }

    sensor.async_get_last_state = AsyncMock(return_value=LastState())
    sensor.async_get_last_extra_data = AsyncMock(return_value=LastExtra())
    await sensor.async_added_to_hass()

    coord.energy.site_energy = {
        "grid_import": SiteEnergyFlow(
            value_kwh=1.5,
            bucket_count=1,
            fields_used=["import"],
            start_date="2024-01-01",
            last_report_date=base_ts + timedelta(minutes=5),
            update_pending=False,
            source_unit="Wh",
            last_reset_at=None,
            interval_minutes=5,
        )
    }

    assert sensor.available is True
    assert sensor.native_value == 6000
    assert sensor.extra_state_attributes["method"] == "restored_lifetime_energy_window"


@pytest.mark.asyncio
async def test_site_lifetime_power_sensor_restore_uses_interval_floor_for_tiny_gap(
    hass, coordinator_factory, monkeypatch
) -> None:
    monkeypatch.setattr(
        sensor_mod.dt_util,
        "utcnow",
        lambda: datetime(2024, 1, 2, 0, 10, tzinfo=timezone.utc),
    )
    coord = coordinator_factory()
    sensor = EnphaseGridPowerSensor(coord)
    sensor.hass = hass
    monkeypatch.setattr(sensor, "_schedule_freshness_expiry", lambda: None)
    base_ts = datetime(2024, 1, 2, tzinfo=timezone.utc)

    class LastState:
        state = "-144000000"
        attributes = {
            "last_flow_kwh": {"grid_export": 1.2},
            "last_energy_ts": (base_ts + timedelta(seconds=5)).timestamp(),
            "last_sample_ts": (base_ts + timedelta(seconds=5)).timestamp(),
            "last_power_w": -144000000,
            "last_window_seconds": 5.0,
            "last_report_date": (base_ts + timedelta(seconds=5)).isoformat(),
        }

    class LastExtra:
        def as_dict(self):
            return {
                "previous_live_flow_kwh": {"grid_export": 1.0},
                "previous_live_energy_ts": base_ts.timestamp(),
                "previous_live_sample_ts": base_ts.timestamp(),
                "last_live_interval_minutes": 5.0,
                "last_live_flow_sources": {"grid_export": ["solar_grid"]},
                "previous_live_flow_sources": {"grid_export": ["solar_grid"]},
            }

    sensor.async_get_last_state = AsyncMock(return_value=LastState())
    sensor.async_get_last_extra_data = AsyncMock(return_value=LastExtra())
    await sensor.async_added_to_hass()

    coord.energy.site_energy = {
        "grid_export": SiteEnergyFlow(
            value_kwh=1.2,
            bucket_count=1,
            fields_used=["solar_grid"],
            start_date="2024-01-01",
            last_report_date=base_ts + timedelta(seconds=5),
            update_pending=False,
            source_unit="Wh",
            last_reset_at=None,
            interval_minutes=5,
        )
    }

    assert sensor.available is True
    assert sensor.native_value == -2400
    assert sensor.extra_state_attributes["method"] == "restored_lifetime_energy_window"
    assert sensor.extra_state_attributes["last_window_seconds"] == pytest.approx(300.0)


@pytest.mark.asyncio
async def test_site_lifetime_power_sensor_does_not_reuse_same_bucket_restore_without_extra_history(
    hass, coordinator_factory, monkeypatch
) -> None:
    monkeypatch.setattr(
        sensor_mod.dt_util,
        "utcnow",
        lambda: datetime(2024, 1, 2, 0, 10, tzinfo=timezone.utc),
    )
    coord = coordinator_factory()
    sensor = EnphaseGridPowerSensor(coord)
    sensor.hass = hass
    base_ts = datetime(2024, 1, 2, tzinfo=timezone.utc)

    class LastState:
        state = "6000"
        attributes = {
            "last_flow_kwh": {"grid_import": 1.5},
            "last_energy_ts": (base_ts + timedelta(minutes=5)).timestamp(),
            "last_sample_ts": (base_ts + timedelta(minutes=5)).timestamp(),
            "last_power_w": 6000,
            "last_window_seconds": 300.0,
            "last_report_date": (base_ts + timedelta(minutes=5)).isoformat(),
        }

    sensor.async_get_last_state = AsyncMock(return_value=LastState())
    sensor.async_get_last_extra_data = AsyncMock(return_value=None)
    await sensor.async_added_to_hass()

    coord.energy.site_energy = {
        "grid_import": SiteEnergyFlow(
            value_kwh=1.5,
            bucket_count=1,
            fields_used=["import"],
            start_date="2024-01-01",
            last_report_date=base_ts + timedelta(minutes=5),
            update_pending=False,
            source_unit="Wh",
            last_reset_at=None,
            interval_minutes=5,
        )
    }

    assert sensor.available is True
    assert sensor.native_value is None
    assert sensor.extra_state_attributes["method"] == "seeded"


@pytest.mark.asyncio
async def test_site_lifetime_power_sensor_ignores_same_bucket_restore_with_tiny_window_without_extra_history(
    hass, coordinator_factory, monkeypatch
) -> None:
    monkeypatch.setattr(
        sensor_mod.dt_util,
        "utcnow",
        lambda: datetime(2024, 1, 2, 0, 10, tzinfo=timezone.utc),
    )
    coord = coordinator_factory()
    sensor = EnphaseGridPowerSensor(coord)
    sensor.hass = hass
    base_ts = datetime(2024, 1, 2, tzinfo=timezone.utc)

    class LastState:
        state = "-144000000"
        attributes = {
            "last_flow_kwh": {"grid_export": 1.2},
            "last_energy_ts": (base_ts + timedelta(seconds=5)).timestamp(),
            "last_sample_ts": (base_ts + timedelta(seconds=5)).timestamp(),
            "last_power_w": -144000000,
            "last_window_seconds": 5.0,
            "last_report_date": (base_ts + timedelta(seconds=5)).isoformat(),
        }

    sensor.async_get_last_state = AsyncMock(return_value=LastState())
    sensor.async_get_last_extra_data = AsyncMock(return_value=None)
    await sensor.async_added_to_hass()

    coord.energy.site_energy = {
        "grid_export": SiteEnergyFlow(
            value_kwh=1.2,
            bucket_count=1,
            fields_used=["solar_grid"],
            start_date="2024-01-01",
            last_report_date=base_ts + timedelta(seconds=5),
            update_pending=False,
            source_unit="Wh",
            last_reset_at=None,
            interval_minutes=5,
        )
    }

    assert sensor.available is True
    assert sensor.native_value is None
    assert sensor.extra_state_attributes["method"] == "seeded"


@pytest.mark.asyncio
async def test_site_lifetime_power_sensor_ignores_zeroed_previous_restore_history(
    hass, coordinator_factory, monkeypatch
) -> None:
    monkeypatch.setattr(
        sensor_mod.dt_util,
        "utcnow",
        lambda: datetime(2024, 1, 2, 0, 10, tzinfo=timezone.utc),
    )
    coord = coordinator_factory()
    sensor = EnphaseGridPowerSensor(coord)
    sensor.hass = hass
    base_ts = datetime(2024, 1, 2, tzinfo=timezone.utc)

    class LastState:
        state = "-207236928"
        attributes = {
            "last_flow_kwh": {
                "grid_import": 1809.87,
                "grid_export": 19079.614,
            },
            "last_energy_ts": (base_ts + timedelta(minutes=5)).timestamp(),
            "last_sample_ts": (base_ts + timedelta(minutes=5)).timestamp(),
            "last_power_w": -207236928,
            "last_window_seconds": 300.0,
            "last_report_date": (base_ts + timedelta(minutes=5)).isoformat(),
        }

    class LastExtra:
        def as_dict(self):
            return {
                "previous_live_flow_kwh": {
                    "grid_import": 0.0,
                    "grid_export": 0.0,
                },
                "previous_live_energy_ts": base_ts.timestamp(),
                "previous_live_sample_ts": base_ts.timestamp(),
                "last_live_interval_minutes": 5.0,
                "last_live_flow_sources": {
                    "grid_import": ["import"],
                    "grid_export": ["solar_grid"],
                },
                "previous_live_flow_sources": {
                    "grid_import": ["import"],
                    "grid_export": ["solar_grid"],
                },
            }

    sensor.async_get_last_state = AsyncMock(return_value=LastState())
    sensor.async_get_last_extra_data = AsyncMock(return_value=LastExtra())
    await sensor.async_added_to_hass()

    assert sensor._restored_power_w is None

    coord.energy.site_energy = {
        "grid_import": SiteEnergyFlow(
            value_kwh=1809.87,
            bucket_count=1,
            fields_used=["import"],
            start_date="2024-01-02",
            last_report_date=base_ts + timedelta(minutes=5),
            update_pending=False,
            source_unit="Wh",
            last_reset_at=None,
            interval_minutes=5,
        ),
        "grid_export": SiteEnergyFlow(
            value_kwh=19079.614,
            bucket_count=1,
            fields_used=["solar_grid"],
            start_date="2024-01-02",
            last_report_date=base_ts + timedelta(minutes=5),
            update_pending=False,
            source_unit="Wh",
            last_reset_at=None,
            interval_minutes=5,
        ),
    }

    assert sensor.available is True
    assert sensor.native_value is None
    assert sensor.extra_state_attributes["method"] == "seeded"


@pytest.mark.asyncio
async def test_site_lifetime_power_sensor_discards_restored_power_when_extra_history_is_invalid(
    hass, coordinator_factory, monkeypatch
) -> None:
    monkeypatch.setattr(
        sensor_mod.dt_util,
        "utcnow",
        lambda: datetime(2024, 1, 2, 0, 10, tzinfo=timezone.utc),
    )
    coord = coordinator_factory()
    sensor = EnphaseGridPowerSensor(coord)
    sensor.hass = hass
    base_ts = datetime(2024, 1, 2, tzinfo=timezone.utc)

    class LastState:
        state = "6000"
        attributes = {
            "last_flow_kwh": {"grid_import": 1.5},
            "last_energy_ts": (base_ts + timedelta(minutes=5)).timestamp(),
            "last_sample_ts": (base_ts + timedelta(minutes=5)).timestamp(),
            "last_power_w": 6000,
            "last_window_seconds": 300.0,
            "last_report_date": (base_ts + timedelta(minutes=5)).isoformat(),
        }

    class LastExtra:
        def as_dict(self):
            return {
                "previous_live_flow_kwh": {"grid_import": 1.0},
                "previous_live_energy_ts": (base_ts + timedelta(minutes=5)).timestamp(),
                "previous_live_sample_ts": (base_ts + timedelta(minutes=5)).timestamp(),
                "last_live_interval_minutes": 5.0,
            }

    sensor.async_get_last_state = AsyncMock(return_value=LastState())
    sensor.async_get_last_extra_data = AsyncMock(return_value=LastExtra())
    await sensor.async_added_to_hass()

    assert sensor._restored_power_w is None

    coord.energy.site_energy = {
        "grid_import": SiteEnergyFlow(
            value_kwh=1.5,
            bucket_count=1,
            fields_used=["import"],
            start_date="2024-01-02",
            last_report_date=base_ts + timedelta(minutes=5),
            update_pending=False,
            source_unit="Wh",
            last_reset_at=None,
            interval_minutes=5,
        )
    }

    assert sensor.available is True
    assert sensor.native_value is None


def test_site_grid_power_sensor_ignores_implausible_outlier_but_advances_baseline(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    sensor = EnphaseGridPowerSensor(coord)
    base_ts = datetime(2024, 1, 2, tzinfo=timezone.utc)

    coord.energy.site_energy = {
        "grid_export": SiteEnergyFlow(
            value_kwh=1.0,
            bucket_count=1,
            fields_used=["solar_grid"],
            start_date="2024-01-01",
            last_report_date=base_ts,
            update_pending=False,
            source_unit="Wh",
            last_reset_at=None,
            interval_minutes=5,
        )
    }
    assert sensor.native_value is None

    coord.energy.site_energy["grid_export"] = SiteEnergyFlow(
        value_kwh=1.2,
        bucket_count=1,
        fields_used=["solar_grid"],
        start_date="2024-01-01",
        last_report_date=base_ts + timedelta(minutes=5),
        update_pending=False,
        source_unit="Wh",
        last_reset_at=None,
        interval_minutes=5,
    )
    assert sensor.native_value == -2400

    coord.energy.site_energy["grid_export"] = SiteEnergyFlow(
        value_kwh=11.2,
        bucket_count=1,
        fields_used=["solar_grid"],
        start_date="2024-01-01",
        last_report_date=base_ts + timedelta(minutes=10),
        update_pending=False,
        source_unit="Wh",
        last_reset_at=None,
        interval_minutes=5,
    )
    assert sensor.native_value == -2400
    assert sensor.extra_state_attributes["method"] == "outlier_ignored"
    assert sensor.extra_state_attributes["last_flow_kwh"] == {"grid_export": 11.2}

    coord.energy.site_energy["grid_export"] = SiteEnergyFlow(
        value_kwh=11.4,
        bucket_count=1,
        fields_used=["solar_grid"],
        start_date="2024-01-01",
        last_report_date=base_ts + timedelta(minutes=15),
        update_pending=False,
        source_unit="Wh",
        last_reset_at=None,
        interval_minutes=5,
    )
    assert sensor.native_value == -2400
    assert sensor.extra_state_attributes["method"] == "lifetime_energy_window"


def test_site_grid_power_sensor_recovers_after_sustained_high_power_post_reset(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    sensor = EnphaseGridPowerSensor(coord)
    base_ts = datetime(2024, 1, 2, tzinfo=timezone.utc)

    coord.energy.site_energy = {
        "grid_import": SiteEnergyFlow(
            value_kwh=0.0,
            bucket_count=1,
            fields_used=["import"],
            start_date="2024-01-01",
            last_report_date=base_ts,
            update_pending=False,
            source_unit="Wh",
            last_reset_at=None,
            interval_minutes=5,
        )
    }
    assert sensor.native_value is None

    latest_value = None
    for step in range(1, 8):
        coord.energy.site_energy["grid_import"] = SiteEnergyFlow(
            value_kwh=step * 10.0,
            bucket_count=1,
            fields_used=["import"],
            start_date="2024-01-01",
            last_report_date=base_ts + timedelta(minutes=step * 5),
            update_pending=False,
            source_unit="Wh",
            last_reset_at=None,
            interval_minutes=5,
        )
        latest_value = sensor.native_value

    assert latest_value == 120000
    assert sensor.extra_state_attributes["method"] == "lifetime_energy_window"
    assert sensor.extra_state_attributes["last_flow_kwh"] == {"grid_import": 70.0}


@pytest.mark.asyncio
async def test_site_lifetime_power_sensor_discards_restored_outlier_live_history(
    hass, coordinator_factory
) -> None:
    coord = coordinator_factory()
    sensor = EnphaseGridPowerSensor(coord)
    sensor.hass = hass
    base_ts = datetime(2024, 1, 2, tzinfo=timezone.utc)

    class LastState:
        state = "-120000"
        attributes = {
            "last_flow_kwh": {"grid_export": 11.0},
            "last_energy_ts": (base_ts + timedelta(minutes=5)).timestamp(),
            "last_sample_ts": (base_ts + timedelta(minutes=5)).timestamp(),
            "last_power_w": -120000,
            "last_window_seconds": 300.0,
            "last_report_date": (base_ts + timedelta(minutes=5)).isoformat(),
        }

    class LastExtra:
        def as_dict(self):
            return {
                "previous_live_flow_kwh": {"grid_export": 1.0},
                "previous_live_energy_ts": base_ts.timestamp(),
                "previous_live_sample_ts": base_ts.timestamp(),
                "last_live_interval_minutes": 5.0,
                "last_live_flow_sources": {"grid_export": ["solar_grid"]},
                "previous_live_flow_sources": {"grid_export": ["solar_grid"]},
            }

    sensor.async_get_last_state = AsyncMock(return_value=LastState())
    sensor.async_get_last_extra_data = AsyncMock(return_value=LastExtra())
    await sensor.async_added_to_hass()

    assert sensor._restored_power_w is None
    assert sensor._live_flow_sample_count == 0
    assert sensor._last_sample_ts is None
    assert sensor._last_flow_kwh == {}

    coord.energy.site_energy = {
        "grid_export": SiteEnergyFlow(
            value_kwh=11.0,
            bucket_count=1,
            fields_used=["solar_grid"],
            start_date="2024-01-01",
            last_report_date=base_ts + timedelta(minutes=5),
            update_pending=False,
            source_unit="Wh",
            last_reset_at=None,
            interval_minutes=5,
        )
    }

    assert sensor.native_value is None
    assert sensor.extra_state_attributes["method"] == "seeded"
    assert sensor.extra_state_attributes["last_flow_kwh"] == {"grid_export": 11.0}


@pytest.mark.asyncio
async def test_site_lifetime_power_sensor_discards_restored_extreme_power(
    hass, coordinator_factory
) -> None:
    coord = coordinator_factory()
    sensor = EnphaseGridPowerSensor(coord)
    sensor.hass = hass
    base_ts = datetime(2024, 1, 2, tzinfo=timezone.utc)

    class LastState:
        state = "1200000"
        attributes = {
            "last_flow_kwh": {"grid_import": 1100.0},
            "last_energy_ts": (base_ts + timedelta(minutes=5)).timestamp(),
            "last_sample_ts": (base_ts + timedelta(minutes=5)).timestamp(),
            "last_power_w": 1_200_000,
            "last_window_seconds": 300.0,
        }

    class LastExtra:
        def as_dict(self):
            return {
                "previous_live_flow_kwh": {"grid_import": 1000.0},
                "previous_live_energy_ts": base_ts.timestamp(),
                "previous_live_sample_ts": base_ts.timestamp(),
                "last_live_interval_minutes": 5.0,
                "last_live_flow_sources": {"grid_import": ["import"]},
                "previous_live_flow_sources": {"grid_import": ["import"]},
            }

    sensor.async_get_last_state = AsyncMock(return_value=LastState())
    sensor.async_get_last_extra_data = AsyncMock(return_value=LastExtra())

    await sensor.async_added_to_hass()

    assert sensor._restored_power_w is None
    assert sensor._last_flow_kwh == {}
    assert sensor._last_sample_ts is None


@pytest.mark.asyncio
async def test_site_lifetime_power_sensor_discards_restored_source_change(
    hass, coordinator_factory
) -> None:
    coord = coordinator_factory()
    sensor = EnphaseGridPowerSensor(coord)
    sensor.hass = hass
    base_ts = datetime(2024, 1, 2, tzinfo=timezone.utc)

    class LastState:
        state = "2400"
        attributes = {
            "last_flow_kwh": {"grid_import": 17_912.128},
            "last_energy_ts": (base_ts + timedelta(minutes=5)).timestamp(),
            "last_sample_ts": (base_ts + timedelta(minutes=5)).timestamp(),
            "last_power_w": 2400,
            "last_window_seconds": 300.0,
        }

    class LastExtra:
        def as_dict(self):
            return {
                "previous_live_flow_kwh": {"grid_import": 17_000.2},
                "previous_live_energy_ts": base_ts.timestamp(),
                "previous_live_sample_ts": base_ts.timestamp(),
                "last_live_interval_minutes": 5.0,
                "last_live_flow_sources": {
                    "grid_import": ["grid_home", "grid_battery"]
                },
                "previous_live_flow_sources": {"grid_import": ["import"]},
            }

    sensor.async_get_last_state = AsyncMock(return_value=LastState())
    sensor.async_get_last_extra_data = AsyncMock(return_value=LastExtra())

    await sensor.async_added_to_hass()

    assert sensor._restored_power_w is None
    assert sensor._last_flow_kwh == {}
    assert sensor._previous_live_flow_kwh == {}


def test_site_grid_power_sensor_accepts_large_plausible_site_delta(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    sensor = EnphaseGridPowerSensor(coord)
    base_ts = datetime(2024, 1, 2, tzinfo=timezone.utc)

    coord.energy.site_energy = {
        "grid_import": SiteEnergyFlow(
            value_kwh=1000.0,
            bucket_count=1,
            fields_used=["import"],
            start_date="2024-01-01",
            last_report_date=base_ts,
            update_pending=False,
            source_unit="Wh",
            last_reset_at=None,
            interval_minutes=5,
        )
    }
    assert sensor.native_value is None

    coord.energy.site_energy["grid_import"] = SiteEnergyFlow(
        value_kwh=1010.0,
        bucket_count=1,
        fields_used=["import"],
        start_date="2024-01-01",
        last_report_date=base_ts + timedelta(minutes=5),
        update_pending=False,
        source_unit="Wh",
        last_reset_at=None,
        interval_minutes=5,
    )

    assert sensor.native_value == 120000
    assert sensor.extra_state_attributes["method"] == "lifetime_energy_window"


def test_site_grid_power_quarantines_reported_multi_megawatt_spike(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    sensor = EnphaseGridPowerSensor(coord)
    base_ts = datetime(2024, 1, 2, tzinfo=timezone.utc)

    def _export(value_kwh: float, minutes: int) -> SiteEnergyFlow:
        return SiteEnergyFlow(
            value_kwh=value_kwh,
            bucket_count=1433,
            fields_used=["solar_grid"],
            start_date="2022-08-10",
            last_report_date=base_ts + timedelta(minutes=minutes),
            update_pending=False,
            source_unit="Wh",
            last_reset_at=None,
            interval_minutes=5,
        )

    coord.energy.site_energy = {"grid_export": _export(19_455.0, 0)}
    assert sensor.native_value is None

    coord.energy.site_energy["grid_export"] = _export(19_455.2, 5)
    assert sensor.native_value == -2400

    coord.energy.site_energy["grid_export"] = _export(20_455.2, 10)
    assert sensor.native_value == -2400
    assert sensor.extra_state_attributes["method"] == "extreme_pending"

    coord.energy.site_energy["grid_export"] = _export(20_455.4, 15)
    assert sensor.native_value == -2400
    assert sensor.extra_state_attributes["method"] == "lifetime_energy_window"


def test_site_grid_power_confirms_sustained_extreme_site_power(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    sensor = EnphaseGridPowerSensor(coord)
    base_ts = datetime(2024, 1, 2, tzinfo=timezone.utc)

    def _import(value_kwh: float, minutes: int) -> SiteEnergyFlow:
        return SiteEnergyFlow(
            value_kwh=value_kwh,
            bucket_count=1,
            fields_used=["import"],
            start_date="2024-01-01",
            last_report_date=base_ts + timedelta(minutes=minutes),
            update_pending=False,
            source_unit="Wh",
            last_reset_at=None,
            interval_minutes=5,
        )

    coord.energy.site_energy = {"grid_import": _import(1000.0, 0)}
    assert sensor.native_value is None

    coord.energy.site_energy["grid_import"] = _import(1100.0, 5)
    assert sensor.native_value is None
    assert sensor.extra_state_attributes["method"] == "extreme_pending"

    coord.energy.site_energy["grid_import"] = _import(1200.0, 10)
    assert sensor.native_value == 1_200_000
    assert sensor.extra_state_attributes["method"] == "extreme_confirmed"


def test_site_grid_power_does_not_confirm_extreme_without_source_timestamp(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    sensor = EnphaseGridPowerSensor(coord)
    base_ts = datetime(2024, 1, 2, tzinfo=timezone.utc)

    def _import(value_kwh: float) -> SiteEnergyFlow:
        return SiteEnergyFlow(
            value_kwh=value_kwh,
            bucket_count=1,
            fields_used=["import"],
            start_date="2024-01-01",
            last_report_date=None,
            update_pending=False,
            source_unit="Wh",
            last_reset_at=None,
            interval_minutes=5,
        )

    coord.last_success_utc = base_ts
    coord.energy.site_energy = {"grid_import": _import(1000.0)}
    assert sensor.native_value is None

    coord.last_success_utc = base_ts + timedelta(minutes=5)
    coord.energy.site_energy["grid_import"] = _import(1100.0)
    assert sensor.native_value is None
    assert sensor.extra_state_attributes["method"] == "extreme_pending"

    coord.last_success_utc = base_ts + timedelta(minutes=10)
    coord.energy.site_energy["grid_import"] = _import(1200.0)
    assert sensor.native_value == 0
    assert sensor.extra_state_attributes["method"] == "extreme_pending"
    assert sensor._extreme_power_validator.pending_count == 1  # noqa: SLF001


def test_site_grid_power_reseeds_when_cumulative_source_changes(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    sensor = EnphaseGridPowerSensor(coord)
    base_ts = datetime(2024, 1, 2, tzinfo=timezone.utc)

    def _import(
        value_kwh: float, minutes: int, fields_used: list[str]
    ) -> SiteEnergyFlow:
        return SiteEnergyFlow(
            value_kwh=value_kwh,
            bucket_count=1433,
            fields_used=fields_used,
            start_date="2022-08-10",
            last_report_date=base_ts + timedelta(minutes=minutes),
            update_pending=False,
            source_unit="Wh",
            last_reset_at=None,
            interval_minutes=5,
        )

    coord.energy.site_energy = {"grid_import": _import(17_000.0, 0, ["import"])}
    assert sensor.native_value is None

    coord.energy.site_energy["grid_import"] = _import(17_000.2, 5, ["import"])
    assert sensor.native_value == 2400

    coord.energy.site_energy["grid_import"] = _import(
        17_912.128, 10, ["grid_battery", "grid_home"]
    )
    assert sensor.native_value == 2400
    assert sensor.extra_state_attributes["method"] == "source_changed_reseed"

    coord.energy.site_energy["grid_import"] = _import(
        17_912.328, 15, ["grid_home", "grid_battery"]
    )
    assert sensor.native_value == 2400
    assert sensor.extra_state_attributes["method"] == "lifetime_energy_window"


def test_site_lifetime_power_plausibility_helper_handles_bad_scale_values() -> None:
    class BadFloat:
        def __float__(self):
            raise ValueError("boom")

    assert site_power_sample_is_plausible(120000, 10.0, (BadFloat(),)) is True


def test_site_lifetime_power_normalizes_dict_flow_source_signatures(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    sensor = EnphaseGridPowerSensor(coord)

    class BadString:
        def __str__(self) -> str:
            raise ValueError("boom")

    assert sensor._current_flow_sources(  # noqa: SLF001
        {"grid_import": {"fields_used": ["import", "import", BadString()]}},
        {"grid_import": 1.0},
    ) == {"grid_import": ("import",)}


@pytest.mark.asyncio
async def test_site_lifetime_power_sensor_uses_restored_live_history_on_first_fresh_sample(
    hass, coordinator_factory
) -> None:
    coord = coordinator_factory()
    sensor = EnphaseGridPowerSensor(coord)
    sensor.hass = hass
    base_ts = datetime(2024, 1, 2, tzinfo=timezone.utc)

    class LastState:
        state = "6000"
        attributes = {
            "last_flow_kwh": {"grid_import": 1.5},
            "last_energy_ts": (base_ts + timedelta(minutes=5)).timestamp(),
            "last_sample_ts": (base_ts + timedelta(minutes=5)).timestamp(),
            "last_power_w": 6000,
            "last_window_seconds": 300.0,
            "last_report_date": (base_ts + timedelta(minutes=5)).isoformat(),
        }

    class LastExtra:
        def as_dict(self):
            return {
                "previous_live_flow_kwh": {"grid_import": 1.0},
                "previous_live_energy_ts": base_ts.timestamp(),
                "previous_live_sample_ts": base_ts.timestamp(),
                "last_live_flow_sources": {"grid_import": ["import"]},
                "previous_live_flow_sources": {"grid_import": ["import"]},
            }

    sensor.async_get_last_state = AsyncMock(return_value=LastState())
    sensor.async_get_last_extra_data = AsyncMock(return_value=LastExtra())
    await sensor.async_added_to_hass()

    coord.energy.site_energy = {
        "grid_import": SiteEnergyFlow(
            value_kwh=1.75,
            bucket_count=1,
            fields_used=["import"],
            start_date="2024-01-01",
            last_report_date=base_ts + timedelta(minutes=10),
            update_pending=False,
            source_unit="Wh",
            last_reset_at=None,
            interval_minutes=5,
        )
    }

    assert sensor.native_value == 3000
    assert sensor.extra_state_attributes["method"] == "lifetime_energy_window"


def test_site_grid_power_sensor_rebases_missing_flow_to_zero_before_first_interval(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    sensor = EnphaseGridPowerSensor(coord)
    previous_ts = datetime(2024, 1, 1, 23, 55, tzinfo=timezone.utc)
    zero_ts = datetime(2024, 1, 2, 0, 0, tzinfo=timezone.utc)
    first_positive_ts = datetime(2024, 1, 2, 0, 5, tzinfo=timezone.utc)

    sensor._last_flow_kwh = {"grid_export": 1.2}
    sensor._last_energy_ts = previous_ts.timestamp()
    sensor._last_sample_ts = previous_ts.timestamp()
    sensor._last_power_w = 900
    sensor._live_flow_sample_count = 1

    coord.energy.site_energy = {}
    coord.energy._site_energy_meta = {"last_report_date": zero_ts}  # noqa: SLF001
    assert sensor.native_value == 0
    assert sensor._last_flow_kwh == {"grid_export": 0.0}
    assert sensor.extra_state_attributes["method"] == "no_live_data"

    coord.energy.site_energy = {
        "grid_export": SiteEnergyFlow(
            value_kwh=0.2,
            bucket_count=1,
            fields_used=["solar_grid"],
            start_date="2024-01-02",
            last_report_date=first_positive_ts,
            update_pending=False,
            source_unit="Wh",
            last_reset_at=None,
            interval_minutes=5,
        )
    }
    assert sensor.native_value is None
    assert sensor.extra_state_attributes["method"] == "seeded"


def test_site_battery_power_sensor_ignores_missing_component_flow_in_delta(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    sensor = EnphaseBatteryPowerSensor(coord)
    base_ts = datetime(2024, 1, 2, tzinfo=timezone.utc)

    sensor._last_flow_kwh = {"battery_discharge": 1.0}
    sensor._last_energy_ts = base_ts.timestamp()
    sensor._last_sample_ts = base_ts.timestamp()
    sensor._live_flow_sample_count = 1

    coord.energy.site_energy = {
        "battery_discharge": SiteEnergyFlow(
            value_kwh=1.2,
            bucket_count=1,
            fields_used=["discharge"],
            start_date="2024-01-02",
            last_report_date=base_ts + timedelta(minutes=5),
            update_pending=False,
            source_unit="Wh",
            last_reset_at=None,
            interval_minutes=5,
        )
    }

    assert sensor.native_value == 2400
    assert sensor.extra_state_attributes["method"] == "lifetime_energy_window"


@pytest.mark.asyncio
async def test_site_lifetime_power_sensor_restore_edge_cases(
    hass, coordinator_factory
) -> None:
    coord = coordinator_factory()
    sensor = EnphaseGridPowerSensor(coord)
    sensor.hass = hass
    sensor.entity_id = "sensor.enphase_sensor"

    class Boom:
        def __float__(self):
            raise ValueError("boom")

    class BadState:
        state = "invalid"
        attributes = {
            "last_flow_kwh": {"grid_import": Boom()},
            "last_energy_ts": Boom(),
            "last_sample_ts": Boom(),
            "last_power_w": Boom(),
            "last_window_seconds": Boom(),
            "last_reset_at": Boom(),
            "method": "",
            "last_report_date": " ",
        }

    sensor.async_get_last_state = AsyncMock(return_value=BadState())
    await sensor.async_added_to_hass()
    assert sensor._last_flow_kwh == {}
    assert sensor._last_energy_ts is None
    assert sensor._last_sample_ts is None
    assert sensor._restored_power_w is None
    assert sensor._last_window_s is None
    assert sensor._last_reset_at is None
    assert sensor.native_value is None

    coord.last_update_success = False
    coord.last_success_utc = None
    assert sensor.available is False

    sensor2 = EnphaseGridPowerSensor(coord)
    sensor2.hass = hass
    sensor2.entity_id = "sensor.enphase_sensor2"

    class AttrState:
        state = "bad"
        attributes = {"last_power_w": "321"}

    sensor2.async_get_last_state = AsyncMock(return_value=AttrState())
    await sensor2.async_added_to_hass()
    assert sensor2._last_power_w == 0
    assert sensor2._restored_power_w is None
    assert sensor2.native_value is None


def test_site_lifetime_power_sensor_helper_edge_cases(
    coordinator_factory, monkeypatch
) -> None:
    coord = coordinator_factory()
    sensor = EnphaseGridPowerSensor(coord)

    assert _lifetime_energy_delta(
        current_kwh=1.0,
        previous_kwh=None,
        reset_drop_kwh=sensor._RESET_DROP_KWH,
    ) == (None, False)
    assert sensor._coerce_flow_value({"value_kwh": "bad"}) is None
    assert sensor._coerce_flow_value({"value_kwh": -1}) is None
    assert sensor._parse_sample_timestamp(None) is None
    assert sensor._parse_sample_timestamp(0) is None
    assert sensor._parse_sample_timestamp(1_700_000_000_000) == 1_700_000_000
    assert sensor._parse_sample_timestamp(datetime(2024, 1, 1, 0, 0, 0)) is not None
    assert (
        sensor._parse_sample_timestamp("2024-01-01T00:00:00")
        == datetime(2024, 1, 1, tzinfo=timezone.utc).timestamp()
    )
    assert sensor._parse_sample_timestamp("") is None
    assert sensor._parse_sample_timestamp("1700000000000") == 1_700_000_000
    assert sensor._parse_sample_timestamp([]) is None

    with monkeypatch.context() as m:
        m.setattr(
            "custom_components.enphase_ev.sensor.dt_util.parse_datetime",
            lambda _v: None,
        )
        m.setattr(
            "custom_components.enphase_ev.sensor.dt_util.parse_date",
            lambda _v: datetime(2024, 1, 3, tzinfo=timezone.utc).date(),
        )
        assert (
            sensor._parse_sample_timestamp("2024/01/03")
            == datetime(2024, 1, 3, tzinfo=timezone.utc).timestamp()
        )

    with monkeypatch.context() as m:
        m.setattr(
            "custom_components.enphase_ev.sensor.dt_util.parse_datetime",
            lambda _v: None,
        )
        m.setattr(
            "custom_components.enphase_ev.sensor.dt_util.parse_date",
            lambda _v: (_ for _ in ()).throw(ValueError("bad date")),
        )
        assert sensor._parse_sample_timestamp("not-a-date") is None

    coord.energy = None  # type: ignore[assignment]
    coord.site_energy_meta = "bad"  # type: ignore[assignment]
    assert sensor._site_energy_meta() == {}
    coord.site_energy_meta = {"last_report_date": 1_700_000_100}  # type: ignore[assignment]
    ts, iso = sensor._sample_timestamp({})
    assert ts == 1_700_000_100
    assert iso is not None

    coord.site_energy_meta = {}  # type: ignore[assignment]
    coord.last_success_utc = datetime.fromtimestamp(1_700_000_200, tz=timezone.utc)
    ts, _ = sensor._sample_timestamp({})
    assert ts == 1_700_000_200

    coord.energy = None  # type: ignore[assignment]
    coord.discovery_snapshot.site_energy_channel_known = (  # type: ignore[assignment]
        lambda flow_key: flow_key == "grid_export"
    )
    export_sensor = EnphaseGridPowerSensor(coord)
    assert export_sensor._flow_supported("grid_export") is True
    assert export_sensor._current_flow_values() == (
        {"grid_export": 0.0},
        {"grid_export"},
    )
    coord.energy = SimpleNamespace(site_energy={"grid_export": {"value_kwh": 1.0}})
    assert export_sensor._flow_supported("grid_export") is True

    coord.energy = None  # type: ignore[assignment]

    def _raise_known(_flow_key: str) -> bool:
        raise RuntimeError("boom")

    coord.discovery_snapshot.site_energy_channel_known = _raise_known  # type: ignore[assignment]
    coord.site_energy_meta = {"bucket_lengths": {"solar_grid": "yes"}}  # type: ignore[assignment]
    assert export_sensor._flow_supported("grid_export") is True
    coord.site_energy_meta = {"bucket_lengths": {"solar_grid": 0}}  # type: ignore[assignment]
    assert export_sensor._flow_supported("grid_export") is False

    with monkeypatch.context() as m:
        m.setattr(
            "custom_components.enphase_ev.sensor.dt_util.utcnow",
            lambda: datetime(2024, 1, 4, 0, 0, 0),
        )
        coord.last_success_utc = None
        ts, iso = sensor._sample_timestamp({})
        assert ts == datetime(2024, 1, 4, tzinfo=timezone.utc).timestamp()
        assert iso is not None

    flows = {
        "grid_import": {
            "value_kwh": 1.0,
            "last_report_date": "2024-01-05T00:00:00+00:00",
        }
    }
    ts, _ = sensor._sample_timestamp(flows)
    assert ts == datetime(2024, 1, 5, tzinfo=timezone.utc).timestamp()
    assert sensor._minimum_window_seconds(flows, {"grid_import": 1.0}) is None

    flows["grid_import"]["interval_minutes"] = 5
    assert sensor._minimum_window_seconds(flows, {"grid_import": 1.0}) == pytest.approx(
        300.0
    )

    coord.site_energy_meta = {"interval_minutes": 15}  # type: ignore[assignment]
    assert sensor._minimum_window_seconds({}, {}) == pytest.approx(900.0)

    battery_sensor = EnphaseBatteryPowerSensor(coordinator_factory())
    battery_sensor._last_flow_kwh = {"battery_discharge": 1.0}
    battery_sensor._last_energy_ts = datetime(
        2024, 1, 6, tzinfo=timezone.utc
    ).timestamp()
    battery_sensor._live_flow_sample_count = 1
    battery_sensor._DEFAULT_WINDOW_S = 0
    battery_sensor._coord.energy.site_energy = {
        "battery_charge": SiteEnergyFlow(
            value_kwh=0.5,
            bucket_count=1,
            fields_used=["charge"],
            start_date="2024-01-01",
            last_report_date=datetime(2024, 1, 6, tzinfo=timezone.utc),
            update_pending=False,
            source_unit="Wh",
            last_reset_at=None,
            interval_minutes=5,
        )
    }
    assert battery_sensor.native_value is None


def test_site_lifetime_power_restore_data_helper_edges() -> None:
    restore_data = _SiteLifetimePowerRestoreData.from_dict(None)
    assert restore_data.previous_live_flow_kwh == {}
    assert restore_data.previous_live_energy_ts is None
    assert restore_data.previous_live_sample_ts is None
    assert restore_data.last_live_interval_minutes is None

    parsed = _SiteLifetimePowerRestoreData.from_dict(
        {
            "previous_live_flow_kwh": {
                "grid_import": "1.5",
                123: "2.0",
                "grid_export": object(),
                "bad_negative": -1,
            },
            "previous_live_energy_ts": object(),
            "previous_live_sample_ts": "1700000000",
            "last_live_interval_minutes": "5",
            "last_live_flow_sources": {
                "grid_import": ["grid_home", "grid_battery", "grid_home"],
                123: ["ignored"],
            },
            "previous_live_flow_sources": {"grid_import": ["import"]},
        }
    )
    assert parsed.previous_live_flow_kwh == {"grid_import": 1.5}
    assert parsed.previous_live_energy_ts is None
    assert parsed.previous_live_sample_ts == pytest.approx(1_700_000_000.0)
    assert parsed.last_live_interval_minutes == pytest.approx(5.0)
    assert parsed.last_live_flow_sources == {
        "grid_import": ("grid_battery", "grid_home")
    }
    assert parsed.previous_live_flow_sources == {"grid_import": ("import",)}
    assert parsed.as_dict() == {
        "previous_live_flow_kwh": {"grid_import": 1.5},
        "previous_live_energy_ts": None,
        "previous_live_sample_ts": pytest.approx(1_700_000_000.0),
        "last_live_interval_minutes": pytest.approx(5.0),
        "last_live_flow_sources": {"grid_import": ["grid_battery", "grid_home"]},
        "previous_live_flow_sources": {"grid_import": ["import"]},
    }


@pytest.mark.asyncio
async def test_site_lifetime_power_sensor_restored_history_handles_no_change_and_reset(
    hass, coordinator_factory
) -> None:
    coord = coordinator_factory()
    sensor = EnphaseGridPowerSensor(coord)
    sensor.hass = hass
    base_ts = datetime(2024, 1, 2, tzinfo=timezone.utc)

    class NoChangeState:
        state = "0"
        attributes = {
            "last_flow_kwh": {"grid_import": 1.5},
            "last_energy_ts": (base_ts + timedelta(minutes=5)).timestamp(),
            "last_sample_ts": (base_ts + timedelta(minutes=5)).timestamp(),
        }

    class NoChangeExtra:
        def as_dict(self):
            return {
                "previous_live_flow_kwh": {"grid_import": 1.5},
                "previous_live_energy_ts": base_ts.timestamp(),
                "previous_live_sample_ts": base_ts.timestamp(),
                "last_live_flow_sources": {"grid_import": ["import"]},
                "previous_live_flow_sources": {"grid_import": ["import"]},
            }

    sensor.async_get_last_state = AsyncMock(return_value=NoChangeState())
    sensor.async_get_last_extra_data = AsyncMock(return_value=NoChangeExtra())
    await sensor.async_added_to_hass()

    assert sensor._last_method == "restored_no_change"
    assert sensor._last_power_w == 0
    extra = sensor.extra_restore_state_data
    assert extra is not None
    assert extra.as_dict()["previous_live_flow_kwh"] == {"grid_import": 1.5}

    reset_sensor = EnphaseGridPowerSensor(coord)
    reset_sensor.hass = hass

    class ResetState:
        state = "0"
        attributes = {
            "last_flow_kwh": {"grid_import": 1.0},
            "last_energy_ts": (base_ts + timedelta(minutes=10)).timestamp(),
            "last_sample_ts": (base_ts + timedelta(minutes=10)).timestamp(),
        }

    class ResetExtra:
        def as_dict(self):
            return {
                "previous_live_flow_kwh": {"grid_import": 2.0},
                "previous_live_energy_ts": (base_ts + timedelta(minutes=5)).timestamp(),
                "previous_live_sample_ts": (base_ts + timedelta(minutes=5)).timestamp(),
                "last_live_flow_sources": {"grid_import": ["import"]},
                "previous_live_flow_sources": {"grid_import": ["import"]},
            }

    reset_sensor.async_get_last_state = AsyncMock(return_value=ResetState())
    reset_sensor.async_get_last_extra_data = AsyncMock(return_value=ResetExtra())
    await reset_sensor.async_added_to_hass()

    assert reset_sensor._last_method == "restored_lifetime_reset"
    assert reset_sensor._last_power_w == 0
    assert reset_sensor._last_reset_at == pytest.approx(
        (base_ts + timedelta(minutes=10)).timestamp()
    )

    zeroed_reset_sensor = EnphaseGridPowerSensor(coord)
    zeroed_reset_sensor.hass = hass

    class ZeroedResetState:
        state = "0"
        attributes = {
            "last_flow_kwh": {"grid_import": 0.0},
            "last_energy_ts": (base_ts + timedelta(minutes=10)).timestamp(),
            "last_sample_ts": (base_ts + timedelta(minutes=10)).timestamp(),
            "method": "lifetime_reset",
        }

    class ZeroedResetExtra:
        def as_dict(self):
            return {
                "previous_live_flow_kwh": {"grid_import": 2.0},
                "previous_live_energy_ts": (base_ts + timedelta(minutes=5)).timestamp(),
                "previous_live_sample_ts": (base_ts + timedelta(minutes=5)).timestamp(),
                "last_live_flow_sources": {"grid_import": ["import"]},
                "previous_live_flow_sources": {"grid_import": ["import"]},
            }

    zeroed_reset_sensor.async_get_last_state = AsyncMock(
        return_value=ZeroedResetState()
    )
    zeroed_reset_sensor.async_get_last_extra_data = AsyncMock(
        return_value=ZeroedResetExtra()
    )
    await zeroed_reset_sensor.async_added_to_hass()

    assert zeroed_reset_sensor._previous_live_flow_kwh == {}
    assert zeroed_reset_sensor._previous_live_energy_ts is None
    assert zeroed_reset_sensor._previous_live_sample_ts is None


@pytest.mark.asyncio
async def test_site_energy_sensor_restoration(monkeypatch, hass, coordinator_factory):
    coord = coordinator_factory()
    sensor = EnphaseSiteEnergySensor(
        coord, "grid_import", "site_grid_import", "Grid Import"
    )
    sensor.hass = hass
    sensor.entity_id = "sensor.enphase_sensor"

    class LastData:
        native_value = "2.5"

    sensor.async_get_last_sensor_data = AsyncMock(return_value=LastData())

    class LastState:
        attributes = {"last_reset_at": "2024-02-01T00:00:00+00:00"}

    sensor.async_get_last_state = AsyncMock(return_value=LastState())
    await sensor.async_added_to_hass()
    assert sensor.native_value == pytest.approx(2.5)
    assert sensor.available is True
    assert sensor.extra_state_attributes["last_reset_at"].startswith("2024-02-01")

    # flow data as dict should be returned verbatim
    coord.energy.site_energy = {"grid_import": {"value_kwh": "bad"}}
    assert sensor._flow_data() == {"value_kwh": "bad"}
    assert sensor._current_value() is None
    sensor._restored_value = 1.0
    coord.energy.site_energy = {}
    attrs = sensor.extra_state_attributes
    assert "last_report_date" not in attrs
    assert "sampled_at_utc" not in attrs
    assert sensor.native_value == 1.0

    coord.energy.site_energy = {
        "grid_import": {"value_kwh": 3.0, "last_report_date": "soon"}
    }
    assert "last_report_date" not in sensor.extra_state_attributes
    assert "sampled_at_utc" not in sensor.extra_state_attributes

    sensor2 = EnphaseSiteEnergySensor(
        coord, "grid_export", "site_grid_export", "Grid Export"
    )
    sensor2.hass = hass
    sensor2.entity_id = "sensor.enphase_sensor2"
    sensor2.async_get_last_sensor_data = AsyncMock(return_value=None)
    sensor2.async_get_last_state = AsyncMock(side_effect=RuntimeError("boom"))
    sensor2.async_get_last_extra_data = AsyncMock(return_value=None)
    await sensor2.async_added_to_hass()
    assert sensor2.native_value is None
    assert "composition_offset_kwh" not in sensor2.extra_state_attributes
    assert sensor2.extra_restore_state_data is not None
    assert (
        sensor2.extra_restore_state_data.as_dict()["composition_migration_checked"]
        is False
    )

    class BadLastData:
        @property
        def native_value(self):
            raise ValueError("boom")

    sensor3 = EnphaseSiteEnergySensor(
        coord, "battery_charge", "site_battery_charge", "Battery Charge"
    )
    sensor3.hass = hass
    sensor3.entity_id = "sensor.enphase_sensor3"
    sensor3.async_get_last_sensor_data = AsyncMock(return_value=BadLastData())
    sensor3.async_get_last_state = AsyncMock(return_value=None)
    sensor3.async_get_last_extra_data = AsyncMock(return_value=None)
    await sensor3.async_added_to_hass()
    sensor3._restored_value = 1.5
    assert sensor3.available is True

    class BadFlow(SiteEnergyFlow):
        def __getattribute__(self, name):
            if name == "__dict__":
                raise RuntimeError("no dict")
            return super().__getattribute__(name)

    coord.energy.site_energy = {
        "battery_charge": BadFlow(None, 0, [], None, None, None)
    }
    assert sensor3._flow_data() == {
        "value_kwh": None,
        "bucket_count": 0,
        "fields_used": [],
        "start_date": None,
        "last_report_date": None,
        "update_pending": None,
        "source_unit": UnitOfPower.WATT,
        "last_reset_at": None,
        "interval_minutes": None,
        "legacy_offset_kwh": 0.0,
    }

    class BadStr:
        def __str__(self):
            raise ValueError("bad str")

    coord.energy.site_energy = {
        "battery_charge": {"value_kwh": 1.0, "last_report_date": BadStr()}
    }
    attrs = sensor3.extra_state_attributes
    assert "last_report_date" not in attrs


@pytest.mark.asyncio
async def test_grid_export_sensor_preserves_statistics_across_composition_migration(
    hass, coordinator_factory
) -> None:
    coord = coordinator_factory()
    coord.energy.site_energy = {
        "grid_export": SiteEnergyFlow(
            value_kwh=26.105,
            bucket_count=2,
            fields_used=["solar_grid", "battery_grid"],
            start_date="2023-08-10",
            last_report_date=datetime(2026, 8, 2, tzinfo=timezone.utc),
            update_pending=False,
            source_unit="Wh",
            interval_minutes=60,
            legacy_offset_kwh=16.18,
        )
    }
    sensor = EnphaseSiteEnergySensor(
        coord, "grid_export", "site_grid_export", "Grid Export"
    )
    sensor.hass = hass

    class LastData:
        native_value = 9.9

    class LastState:
        attributes = {}

    sensor.async_get_last_sensor_data = AsyncMock(return_value=LastData())
    sensor.async_get_last_state = AsyncMock(return_value=LastState())
    sensor.async_get_last_extra_data = AsyncMock(return_value=None)
    await sensor.async_added_to_hass()

    assert sensor.native_value == pytest.approx(9.93)
    restore_data = sensor.extra_restore_state_data
    assert restore_data is not None
    assert restore_data.as_dict()["composition_offset_kwh"] == pytest.approx(16.18)

    coord.energy.site_energy["grid_export"] = SiteEnergyFlow(
        value_kwh=26.28,
        bucket_count=2,
        fields_used=["solar_grid", "battery_grid"],
        start_date="2023-08-10",
        last_report_date=datetime(2026, 8, 2, 1, tzinfo=timezone.utc),
        update_pending=False,
        source_unit="Wh",
        interval_minutes=60,
        legacy_offset_kwh=16.255,
    )

    assert sensor.native_value == pytest.approx(10.1)
    restore_data = sensor.extra_restore_state_data
    assert restore_data is not None
    assert restore_data.as_dict()["composition_offset_kwh"] == pytest.approx(16.18)

    coord.energy.site_energy["grid_export"] = SiteEnergyFlow(
        value_kwh=1.0,
        bucket_count=2,
        fields_used=["solar_grid", "battery_grid"],
        start_date="2026-08-03",
        last_report_date=datetime(2026, 8, 3, tzinfo=timezone.utc),
        update_pending=False,
        source_unit="Wh",
        last_reset_at="2026-08-03T00:00:00+00:00",
        interval_minutes=60,
        legacy_offset_kwh=0.7,
    )

    assert sensor.native_value == pytest.approx(1.0)
    restore_data = sensor.extra_restore_state_data
    assert restore_data is not None
    assert restore_data.as_dict()["composition_offset_kwh"] == 0.0


@pytest.mark.parametrize(
    ("previous", "current", "reset_at", "expected"),
    [
        (19753.49, 19753.48, None, 19753.49),
        (19753.49, 19700.0, None, 19753.49),
        (19753.49, 19753.48, "old-reset", 19753.49),
        (19753.49, 19753.48, "new-reset", 19753.48),
        (19753.49, 0.0, None, 0.0),
        (19753.49, 9000.0, None, 9000.0),
        (10.0, 4.0, None, 4.0),
        (1.0, 0.8, None, 1.0),
        (19753.49, 19753.49, None, 19753.49),
        (19753.49, 19753.50, None, 19753.50),
    ],
)
async def test_site_energy_restored_baseline_allows_resets(
    hass, coordinator_factory, previous, current, reset_at, expected
):
    """Keep corrections flat without hiding a source reset after downtime."""
    coord = coordinator_factory()
    sensor = EnphaseSiteEnergySensor(
        coord, "grid_export", "site_grid_export", "Grid Export"
    )
    sensor.hass = hass
    sensor.async_get_last_sensor_data = AsyncMock(
        return_value=SimpleNamespace(native_value=previous)
    )
    sensor.async_get_last_state = AsyncMock(
        return_value=SimpleNamespace(attributes={"last_reset_at": "old-reset"})
    )
    sensor.async_get_last_extra_data = AsyncMock(return_value=None)
    await sensor.async_added_to_hass()
    coord.energy.site_energy = {
        "grid_export": {"value_kwh": current, "last_reset_at": reset_at}
    }
    assert sensor.native_value == expected
    assert sensor.extra_restore_state_data.native_value == expected
    assert sensor.extra_state_attributes["last_reset_at"] == (reset_at or "old-reset")


@pytest.mark.asyncio
async def test_grid_export_sensor_restores_composition_offset(
    hass, coordinator_factory
) -> None:
    coord = coordinator_factory()
    coord.energy.site_energy = {
        "grid_export": SiteEnergyFlow(
            value_kwh=26.28,
            bucket_count=2,
            fields_used=["solar_grid", "battery_grid"],
            start_date="2023-08-10",
            last_report_date=datetime(2026, 8, 2, 1, tzinfo=timezone.utc),
            update_pending=False,
            source_unit="Wh",
            interval_minutes=60,
            legacy_offset_kwh=16.255,
        )
    }
    sensor = EnphaseSiteEnergySensor(
        coord, "grid_export", "site_grid_export", "Grid Export"
    )
    sensor.hass = hass

    class LastData:
        native_value = 10.1

    class LastState:
        attributes = {}

    class LastExtra:
        def as_dict(self):
            return {
                "composition_offset_kwh": "16.18",
                "composition_offset_reset_at": None,
                "composition_source_start_date": "2023-08-10",
                "composition_migration_checked": True,
            }

    sensor.async_get_last_sensor_data = AsyncMock(return_value=LastData())
    sensor.async_get_last_state = AsyncMock(return_value=LastState())
    sensor.async_get_last_extra_data = AsyncMock(return_value=LastExtra())
    await sensor.async_added_to_hass()

    assert sensor.native_value == pytest.approx(10.1)
    restore_data = sensor.extra_restore_state_data
    assert restore_data is not None
    assert restore_data.as_dict()["composition_offset_kwh"] == pytest.approx(16.18)


@pytest.mark.parametrize("attributes_first", [False, True])
@pytest.mark.parametrize(
    ("start_date", "raw_value", "expected", "expected_offset", "next_raw"),
    [
        ("2026-10-02", 80.0, 80.0, 0.0, 80.01),
        ("2023-08-10", 80.0, 80.0, 0.0, 80.01),
        ("2023-08-10", 950.0, 100.0, 900.0, 1000.01),
    ],
    ids=["new-source-date-reset", "same-source-date-reset", "cloud-correction"],
)
async def test_grid_export_offline_reset_uses_raw_composition_baseline(
    hass,
    coordinator_factory,
    attributes_first,
    start_date,
    raw_value,
    expected,
    expected_offset,
    next_raw,
):
    """Clearing a legacy offset must not hide a genuine lifetime reset."""
    coord = coordinator_factory()
    sensor = EnphaseSiteEnergySensor(
        coord, "grid_export", "site_grid_export", "Grid Export"
    )
    sensor.hass = hass
    sensor.async_get_last_sensor_data = AsyncMock(
        return_value=SimpleNamespace(native_value=100.0)
    )
    sensor.async_get_last_state = AsyncMock(return_value=None)
    sensor.async_get_last_extra_data = AsyncMock(
        return_value=SimpleNamespace(
            as_dict=lambda: {
                "composition_offset_kwh": 900.0,
                "composition_source_start_date": "2023-08-10",
                "composition_migration_checked": True,
            }
        )
    )
    await sensor.async_added_to_hass()
    coord.energy.site_energy = {
        "grid_export": {"value_kwh": raw_value, "start_date": start_date}
    }
    if attributes_first:
        assert sensor.extra_state_attributes == {}
    assert sensor.native_value == expected
    assert sensor.native_value == expected
    assert (
        sensor.extra_restore_state_data.as_dict()["composition_offset_kwh"]
        == expected_offset
    )
    coord.energy.site_energy["grid_export"]["value_kwh"] = next_raw
    assert sensor.native_value == pytest.approx(expected + 0.01)
    coord.energy.site_energy = {}
    assert sensor.native_value == pytest.approx(expected + 0.01)


@pytest.mark.parametrize("invalid", [float("nan"), float("inf"), float("-inf")])
async def test_site_energy_nonfinite_restore_is_ignored(
    hass, coordinator_factory, invalid
):
    """Only a finite restored counter can establish the retained baseline."""
    coord = coordinator_factory()
    sensor = EnphaseSiteEnergySensor(
        coord, "grid_export", "site_grid_export", "Grid Export"
    )
    sensor.hass = hass
    sensor.async_get_last_sensor_data = AsyncMock(
        return_value=SimpleNamespace(native_value=invalid)
    )
    sensor.async_get_last_state = AsyncMock(return_value=None)
    sensor.async_get_last_extra_data = AsyncMock(return_value=None)
    await sensor.async_added_to_hass()
    assert sensor.native_value is None
    assert sensor.available is False
    coord.energy.site_energy = {"grid_export": {"value_kwh": 100.0}}
    assert sensor.native_value == 100.0


@pytest.mark.parametrize("invalid", [float("nan"), float("inf")])
@pytest.mark.parametrize("attributes_first", [False, True])
async def test_grid_export_invalid_flow_preserves_offset_across_restart(
    hass, coordinator_factory, invalid, attributes_first
):
    """Rejected flow metadata must not discard a valid raw restore baseline."""
    coord = coordinator_factory()
    sensor = EnphaseSiteEnergySensor(
        coord, "grid_export", "site_grid_export", "Grid Export"
    )
    sensor.hass = hass
    sensor.async_get_last_sensor_data = AsyncMock(
        return_value=SimpleNamespace(native_value=100.0)
    )
    sensor.async_get_last_state = AsyncMock(return_value=None)
    sensor.async_get_last_extra_data = AsyncMock(
        return_value=SimpleNamespace(
            as_dict=lambda: {
                "composition_offset_kwh": 50.0,
                "composition_source_start_date": "2023-08-10",
                "composition_migration_checked": True,
            }
        )
    )
    await sensor.async_added_to_hass()
    coord.energy.site_energy, _ = coord.energy._aggregate_site_energy(
        {"solar_grid": [invalid], "start_date": "2026-10-02"}
    )
    if attributes_first:
        assert sensor.extra_state_attributes == {}
    assert sensor.native_value == 100.0
    attrs = sensor.extra_state_attributes
    saved = sensor.extra_restore_state_data.as_dict()
    assert saved["native_value"] == 100.0
    assert saved["composition_offset_kwh"] == 50.0
    assert saved["composition_source_start_date"] == "2023-08-10"

    restarted_coord = coordinator_factory()
    restarted = EnphaseSiteEnergySensor(
        restarted_coord, "grid_export", "site_grid_export", "Grid Export"
    )
    restarted.hass = hass
    restarted.async_get_last_sensor_data = AsyncMock(
        return_value=SimpleNamespace(native_value=saved["native_value"])
    )
    restarted.async_get_last_state = AsyncMock(
        return_value=SimpleNamespace(attributes=attrs)
    )
    restarted.async_get_last_extra_data = AsyncMock(
        return_value=SimpleNamespace(as_dict=lambda: saved)
    )
    await restarted.async_added_to_hass()
    restarted_coord.energy.site_energy, _ = (
        restarted_coord.energy._aggregate_site_energy(
            {"solar_grid": [60_000], "start_date": "2026-10-02"}
        )
    )
    assert restarted.native_value == 60.0
    assert restarted.extra_restore_state_data.as_dict()["composition_offset_kwh"] == 0.0
    restarted_coord.energy.site_energy, _ = (
        restarted_coord.energy._aggregate_site_energy(
            {"solar_grid": [60_010], "start_date": "2026-10-02"}
        )
    )
    assert restarted.native_value == 60.01


@pytest.mark.parametrize("invalid", [float("nan"), float("inf"), float("-inf")])
async def test_site_energy_nonfinite_sample_preserves_valid_baseline(
    hass, coordinator_factory, invalid
):
    """Malformed cloud samples must not poison retained or restored totals."""
    coord = coordinator_factory()
    sensor = EnphaseSiteEnergySensor(
        coord, "grid_export", "site_grid_export", "Grid Export"
    )
    sensor.hass = hass
    sensor.async_get_last_sensor_data = AsyncMock(
        return_value=SimpleNamespace(native_value=100.0)
    )
    sensor.async_get_last_state = AsyncMock(return_value=None)
    sensor.async_get_last_extra_data = AsyncMock(return_value=None)
    await sensor.async_added_to_hass()
    coord.energy.site_energy, _ = coord.energy._aggregate_site_energy(
        {"solar_grid": [invalid]}
    )
    assert sensor.native_value == 100.0
    assert sensor.extra_restore_state_data.native_value == 100.0
    coord.energy.site_energy = {}
    assert sensor.native_value == 100.0
    coord.energy.site_energy = {"grid_export": {"value_kwh": 100.01}}
    assert sensor.native_value == 100.01


@pytest.mark.asyncio
async def test_grid_export_sensor_does_not_offset_migrated_composite_history(
    hass, coordinator_factory
) -> None:
    coord = coordinator_factory()
    coord.energy.site_energy = {
        "grid_export": SiteEnergyFlow(
            value_kwh=26.105,
            bucket_count=2,
            fields_used=["solar_grid", "battery_grid"],
            start_date="2023-08-10",
            last_report_date=datetime(2026, 8, 2, tzinfo=timezone.utc),
            update_pending=False,
            source_unit="Wh",
            interval_minutes=60,
            legacy_offset_kwh=16.18,
        )
    }
    sensor = EnphaseSiteEnergySensor(
        coord, "grid_export", "site_grid_export", "Grid Export"
    )
    sensor.hass = hass

    class LastData:
        native_value = 26.0

    class LastState:
        attributes = {}

    sensor.async_get_last_sensor_data = AsyncMock(return_value=LastData())
    sensor.async_get_last_state = AsyncMock(return_value=LastState())
    sensor.async_get_last_extra_data = AsyncMock(return_value=None)
    await sensor.async_added_to_hass()

    assert sensor.native_value == pytest.approx(26.11)
    restore_data = sensor.extra_restore_state_data
    assert restore_data is not None
    assert restore_data.as_dict()["composition_offset_kwh"] == 0.0


@pytest.mark.asyncio
async def test_grid_export_sensor_clears_offset_after_offline_lifetime_reset(
    hass, coordinator_factory
) -> None:
    coord = coordinator_factory()
    coord.energy.site_energy = {
        "grid_export": SiteEnergyFlow(
            value_kwh=1.0,
            bucket_count=2,
            fields_used=["solar_grid", "battery_grid"],
            start_date="2026-08-03",
            last_report_date=datetime(2026, 8, 3, tzinfo=timezone.utc),
            update_pending=False,
            source_unit="Wh",
            interval_minutes=60,
            legacy_offset_kwh=0.7,
        )
    }
    sensor = EnphaseSiteEnergySensor(
        coord, "grid_export", "site_grid_export", "Grid Export"
    )
    sensor.hass = hass

    class LastData:
        native_value = 10.1

    class LastState:
        attributes = {}

    class LastExtra:
        def as_dict(self):
            return {
                "composition_offset_kwh": 16.18,
                "composition_offset_reset_at": None,
                "composition_source_start_date": "2023-08-10",
                "composition_migration_checked": True,
            }

    sensor.async_get_last_sensor_data = AsyncMock(return_value=LastData())
    sensor.async_get_last_state = AsyncMock(return_value=LastState())
    sensor.async_get_last_extra_data = AsyncMock(return_value=LastExtra())
    await sensor.async_added_to_hass()

    assert sensor.native_value == pytest.approx(1.0)
    restore_data = sensor.extra_restore_state_data
    assert restore_data is not None
    assert restore_data.as_dict() == {
        "native_value": 1.0,
        "native_unit_of_measurement": UnitOfEnergy.KILO_WATT_HOUR,
        "composition_offset_kwh": 0.0,
        "composition_offset_reset_at": None,
        "composition_source_start_date": "2026-08-03",
        "composition_migration_checked": True,
    }


@pytest.mark.asyncio
async def test_new_grid_export_sensor_uses_full_composite_total(
    hass, coordinator_factory
) -> None:
    coord = coordinator_factory()
    coord.energy.site_energy = {
        "grid_export": SiteEnergyFlow(
            value_kwh=26.105,
            bucket_count=2,
            fields_used=["solar_grid", "battery_grid"],
            start_date="2023-08-10",
            last_report_date=datetime(2026, 8, 2, tzinfo=timezone.utc),
            update_pending=False,
            source_unit="Wh",
            interval_minutes=60,
            legacy_offset_kwh=16.18,
        )
    }
    sensor = EnphaseSiteEnergySensor(
        coord, "grid_export", "site_grid_export", "Grid Export"
    )
    sensor.hass = hass
    sensor.async_get_last_sensor_data = AsyncMock(return_value=None)
    sensor.async_get_last_state = AsyncMock(return_value=None)
    sensor.async_get_last_extra_data = AsyncMock(return_value=None)

    await sensor.async_added_to_hass()

    assert sensor.native_value == pytest.approx(26.11)
    restore_data = sensor.extra_restore_state_data
    assert restore_data is not None
    assert restore_data.as_dict() == {
        "native_value": 26.11,
        "native_unit_of_measurement": UnitOfEnergy.KILO_WATT_HOUR,
        "composition_offset_kwh": 0.0,
        "composition_offset_reset_at": None,
        "composition_source_start_date": "2023-08-10",
        "composition_migration_checked": True,
    }
    assert "composition_offset_kwh" not in sensor.extra_state_attributes
    assert sensor._coerce_nonnegative_float("bad") is None  # noqa: SLF001
    assert sensor._coerce_nonnegative_float(-1) is None  # noqa: SLF001
    assert sensor._coerce_nonnegative_float(float("inf")) is None  # noqa: SLF001


@pytest.mark.asyncio
async def test_grid_export_zero_channels_finalize_migration_before_first_export(
    hass, coordinator_factory
) -> None:
    coord = coordinator_factory()
    zero_flows, _meta = coord.energy._aggregate_site_energy(  # noqa: SLF001
        {"solar_grid": [0, 0], "battery_grid": [0, 0]}
    )
    coord.energy.site_energy = zero_flows
    sensor = EnphaseSiteEnergySensor(
        coord, "grid_export", "site_grid_export", "Grid Export"
    )
    sensor.hass = hass

    class LastData:
        native_value = 5.0

    class LastState:
        attributes = {}

    sensor.async_get_last_sensor_data = AsyncMock(return_value=LastData())
    sensor.async_get_last_state = AsyncMock(return_value=LastState())
    sensor.async_get_last_extra_data = AsyncMock(return_value=None)
    await sensor.async_added_to_hass()

    assert sensor.native_value == 0.0
    restore_data = sensor.extra_restore_state_data
    assert restore_data is not None
    assert restore_data.as_dict()["composition_migration_checked"] is True

    export_flows, _meta = coord.energy._aggregate_site_energy(  # noqa: SLF001
        {"solar_grid": [0, 0], "battery_grid": [8000, 8180]}
    )
    coord.energy.site_energy = export_flows

    assert sensor.native_value == pytest.approx(16.18)


@pytest.mark.asyncio
async def test_site_energy_sensor_restore_data_round_trip(
    hass, coordinator_factory
) -> None:
    coord = coordinator_factory()
    source = EnphaseSiteEnergySensor(
        coord, "grid_export", "site_grid_export", "Grid Export"
    )
    source.hass = hass
    source._restored_value = 10.1  # noqa: SLF001
    source._composition_offset_kwh = 16.18  # noqa: SLF001
    source._composition_source_start_date = "2023-08-10"  # noqa: SLF001
    source._composition_migration_checked = True  # noqa: SLF001

    stored = source.extra_restore_state_data
    assert stored is not None
    assert stored.as_dict() == {
        "native_value": 10.1,
        "native_unit_of_measurement": UnitOfEnergy.KILO_WATT_HOUR,
        "composition_offset_kwh": 16.18,
        "composition_offset_reset_at": None,
        "composition_source_start_date": "2023-08-10",
        "composition_migration_checked": True,
    }

    restored = EnphaseSiteEnergySensor(
        coord, "grid_export", "site_grid_export", "Grid Export"
    )
    restored.hass = hass
    restored.async_get_last_extra_data = AsyncMock(return_value=stored)
    restored.async_get_last_state = AsyncMock(return_value=None)

    await restored.async_added_to_hass()

    assert restored.native_value == pytest.approx(10.1)
    assert restored._composition_offset_kwh == pytest.approx(16.18)  # noqa: SLF001
    assert restored.async_get_last_extra_data.await_count == 2

    non_export = EnphaseSiteEnergySensor(
        coord, "grid_import", "site_grid_import", "Grid Import"
    )
    non_export._restored_value = 2.5  # noqa: SLF001
    non_export_stored = non_export.extra_restore_state_data
    assert non_export_stored is not None
    assert non_export_stored.as_dict() == {
        "native_value": 2.5,
        "native_unit_of_measurement": UnitOfEnergy.KILO_WATT_HOUR,
    }


def test_site_energy_restore_data_handles_invalid_payloads() -> None:
    assert _SiteEnergyRestoreData.from_dict(None).as_dict() == {
        "native_value": None,
        "native_unit_of_measurement": None,
        "composition_offset_kwh": 0.0,
        "composition_offset_reset_at": None,
        "composition_source_start_date": None,
        "composition_migration_checked": False,
    }
    assert _SiteEnergyRestoreData.from_dict(
        {
            "composition_offset_kwh": "bad",
            "composition_offset_reset_at": 123,
            "composition_source_start_date": 456,
            "composition_migration_checked": "true",
        }
    ).as_dict() == {
        "native_value": None,
        "native_unit_of_measurement": None,
        "composition_offset_kwh": 0.0,
        "composition_offset_reset_at": None,
        "composition_source_start_date": None,
        "composition_migration_checked": False,
    }
    assert (
        _SiteEnergyRestoreData.from_dict(
            {
                "composition_offset_kwh": -1,
                "composition_offset_reset_at": "2026-08-03T00:00:00+00:00",
                "composition_migration_checked": True,
            }
        ).composition_offset_kwh
        == 0.0
    )
    assert (
        _SiteEnergyRestoreData.from_dict(
            {"composition_offset_kwh": float("nan")}
        ).composition_offset_kwh
        == 0.0
    )


@pytest.mark.asyncio
async def test_site_lifetime_power_sensor_async_added_to_hass_without_restore_state(
    hass, coordinator_factory
):
    coord = coordinator_factory()
    sensor = EnphaseGridPowerSensor(coord)
    sensor.hass = hass
    sensor.entity_id = "sensor.enphase_sensor"
    sensor.async_get_last_state = AsyncMock(return_value=None)

    await sensor.async_added_to_hass()

    assert sensor._last_flow_kwh == {}
    assert sensor._restored_power_w is None


@pytest.mark.asyncio
async def test_site_energy_sensor_available_follows_super(hass, coordinator_factory):
    coord = coordinator_factory()
    coord.last_update_success = False
    coord.last_success_utc = None
    coord.energy.site_energy = {}
    sensor = EnphaseSiteEnergySensor(
        coord, "grid_import", "site_grid_import", "Grid Import"
    )
    sensor.hass = hass
    sensor._restored_value = None
    assert sensor.available is False


def test_site_energy_sensor_device_info_targets_cloud(coordinator_factory) -> None:
    coord = coordinator_factory()
    sensor = EnphaseSiteEnergySensor(
        coord, "grid_import", "site_grid_import", "Grid Import"
    )
    info = device_info_fields(sensor.device_info)
    assert info["identifiers"] == {("enphase_ev", f"type:{coord.site_id}:cloud")}


def test_site_energy_sensor_device_info_uses_coordinator_cloud_info(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    provided = {"identifiers": {("enphase_ev", "type:site-provided:cloud")}}
    coord.inventory_view.type_device_info = lambda key: (
        provided if key == "cloud" else None
    )  # type: ignore[assignment]
    sensor = EnphaseSiteEnergySensor(
        coord, "grid_import", "site_grid_import", "Grid Import"
    )
    assert sensor.device_info is provided


def test_site_energy_sensor_available_not_gated_by_envoy(coordinator_factory) -> None:
    coord = coordinator_factory()
    coord.inventory_view.has_type_for_entities = lambda _type_key: False
    coord.last_update_success = True
    coord.last_success_utc = None
    coord.energy.site_energy = {"grid_import": {"value_kwh": 1.0}}
    sensor = EnphaseSiteEnergySensor(
        coord, "grid_import", "site_grid_import", "Grid Import"
    )
    assert sensor.available is True


def test_site_grid_power_exposes_sampled_at_utc(coordinator_factory):
    coord = coordinator_factory()
    base_ts = datetime(2024, 1, 2, tzinfo=timezone.utc)
    sensor = EnphaseGridPowerSensor(coord)
    coord.energy.site_energy = {
        "grid_import": SiteEnergyFlow(
            value_kwh=1.0,
            bucket_count=1,
            fields_used=["grid_import"],
            start_date="2024-01-02",
            last_report_date=base_ts,
            interval_minutes=5,
            update_pending=False,
        ),
        "grid_export": SiteEnergyFlow(
            value_kwh=0.0,
            bucket_count=1,
            fields_used=["grid_export"],
            start_date="2024-01-02",
            last_report_date=base_ts,
            interval_minutes=5,
            update_pending=False,
        ),
    }

    sensor.native_value

    assert sensor.extra_state_attributes["sampled_at_utc"] == base_ts.isoformat()


@pytest.mark.asyncio
async def test_site_energy_sensor_evse_attribute_edge_cases(hass, coordinator_factory):
    coord = coordinator_factory()
    coord.energy.site_energy = {
        "grid_import": SiteEnergyFlow(
            value_kwh=1.0,
            bucket_count=1,
            fields_used=["grid_home"],
            start_date="2024-01-01",
            last_report_date=datetime(2024, 1, 2, tzinfo=timezone.utc),
            update_pending=False,
            source_unit="Wh",
            last_reset_at=None,
            interval_minutes=60,
        ),
        "evse_charging": {"value_kwh": "bad"},
    }

    sensor = EnphaseSiteEnergySensor(
        coord, "grid_import", "site_grid_import", "Grid Import"
    )
    sensor.hass = hass
    attrs = sensor.extra_state_attributes
    assert "evse_charging_kwh" not in attrs

    class BadEnergy:
        @property
        def site_energy(self):
            raise RuntimeError("boom")

    sensor._flow_data = lambda: {}  # type: ignore[method-assign]
    coord.energy = BadEnergy()  # type: ignore[assignment]
    attrs = sensor.extra_state_attributes
    assert "evse_charging_kwh" not in attrs


@pytest.mark.asyncio
async def test_site_energy_direct_arrays(monkeypatch, coordinator_factory):
    coord = coordinator_factory()
    coord.client.lifetime_energy = AsyncMock(
        return_value={
            "consumption": [200],
            "solar_home": [50],
            "solar_grid": [75],
            "charge": [25],
            "discharge": [10],
            "evse": [12],
            "start_date": "2024-01-01",
            "last_report_date": 1_700_000_000,
            "interval_minutes": 60,
        }
    )
    await coord.energy._async_refresh_site_energy()  # noqa: SLF001
    assert set(coord.energy.site_energy) == {
        "consumption",
        "grid_import",
        "grid_export",
        "battery_charge",
        "battery_discharge",
        "evse_charging",
    }


@pytest.mark.asyncio
async def test_site_energy_refresh_merges_missing_channels_from_hems(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord.client._hems_site_supported = True  # noqa: SLF001
    coord.client.lifetime_energy = AsyncMock(
        return_value={
            "production": [1000],
            "evse": [],
            "heatpump": [],
            "water_heater": [],
            "start_date": "2024-01-01",
            "interval_minutes": 60,
        }
    )
    coord.client.hems_consumption_lifetime = AsyncMock(
        return_value={
            "evse": [125],
            "heatpump": [250],
            "water_heater": [375],
            "last_report_date": 1_700_000_000,
            "interval_minutes": 60,
        }
    )

    await coord.energy._async_refresh_site_energy()  # noqa: SLF001

    assert coord.client.hems_consumption_lifetime.await_count == 1
    assert coord.energy.site_energy["evse_charging"].value_kwh == pytest.approx(0.125)
    assert coord.energy.site_energy["heat_pump"].value_kwh == pytest.approx(0.25)
    assert coord.energy.site_energy["water_heater"].value_kwh == pytest.approx(0.375)


@pytest.mark.asyncio
async def test_site_energy_refresh_skips_hems_when_site_known_unsupported(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord.client._hems_site_supported = False  # noqa: SLF001
    coord.client.lifetime_energy = AsyncMock(
        return_value={
            "production": [1000],
            "evse": [],
            "heatpump": [],
            "water_heater": [],
            "start_date": "2024-01-01",
            "interval_minutes": 60,
        }
    )
    coord.client.hems_consumption_lifetime = AsyncMock(
        return_value={
            "evse": [125],
            "heatpump": [250],
            "water_heater": [375],
        }
    )

    await coord.energy._async_refresh_site_energy()  # noqa: SLF001

    coord.client.hems_consumption_lifetime.assert_not_awaited()
    assert coord.energy._hems_lifetime_supported is False  # noqa: SLF001
    assert "evse_charging" not in coord.energy.site_energy
    assert "heat_pump" not in coord.energy.site_energy
    assert "water_heater" not in coord.energy.site_energy


@pytest.mark.asyncio
async def test_site_energy_refresh_merges_channels_with_only_invalid_primary_values(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord.client.lifetime_energy = AsyncMock(
        return_value={
            "production": [1000],
            "evse": [None, "bad"],
            "heatpump": [None],
            "water_heater": ["bad"],
            "start_date": "2024-01-01",
            "interval_minutes": 60,
        }
    )
    coord.client.hems_consumption_lifetime = AsyncMock(
        return_value={
            "evse": [100],
            "heatpump": [200],
            "water_heater": [300],
            "interval_minutes": 60,
        }
    )

    await coord.energy._async_refresh_site_energy()  # noqa: SLF001

    assert coord.client.hems_consumption_lifetime.await_count == 1
    assert coord.energy.site_energy["evse_charging"].value_kwh == pytest.approx(0.1)
    assert coord.energy.site_energy["heat_pump"].value_kwh == pytest.approx(0.2)
    assert coord.energy.site_energy["water_heater"].value_kwh == pytest.approx(0.3)


@pytest.mark.asyncio
async def test_site_energy_refresh_skips_hems_when_channels_present(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord.client.lifetime_energy = AsyncMock(
        return_value={
            "production": [1000],
            "evse": [100],
            "heatpump": [200],
            "water_heater": [300],
            "start_date": "2024-01-01",
            "interval_minutes": 60,
        }
    )
    coord.client.hems_consumption_lifetime = AsyncMock(
        return_value={
            "evse": [100],
            "heatpump": [200],
            "water_heater": [300],
        }
    )

    await coord.energy._async_refresh_site_energy()  # noqa: SLF001

    coord.client.hems_consumption_lifetime.assert_not_awaited()
    assert coord.energy.site_energy["evse_charging"].value_kwh == pytest.approx(0.1)
    assert coord.energy.site_energy["heat_pump"].value_kwh == pytest.approx(0.2)
    assert coord.energy.site_energy["water_heater"].value_kwh == pytest.approx(0.3)


@pytest.mark.asyncio
async def test_site_energy_refresh_uses_hems_when_device_channels_only_zero(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord.client.lifetime_energy = AsyncMock(
        return_value={
            "production": [1000],
            "evse": [0],
            "heatpump": [0],
            "water_heater": [0],
            "start_date": "2024-01-01",
            "interval_minutes": 60,
        }
    )
    coord.client.hems_consumption_lifetime = AsyncMock(
        return_value={
            "evse": [100],
            "heatpump": [200],
            "water_heater": [300],
            "interval_minutes": 60,
        }
    )

    await coord.energy._async_refresh_site_energy()  # noqa: SLF001

    assert coord.client.hems_consumption_lifetime.await_count == 1
    assert coord.energy.site_energy["evse_charging"].value_kwh == pytest.approx(0.1)
    assert coord.energy.site_energy["heat_pump"].value_kwh == pytest.approx(0.2)
    assert coord.energy.site_energy["water_heater"].value_kwh == pytest.approx(0.3)


@pytest.mark.asyncio
async def test_site_energy_refresh_uses_zero_from_hems_when_primary_channel_missing(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord.client.lifetime_energy = AsyncMock(
        return_value={
            "production": [1000],
            "evse": [],
            "heatpump": [],
            "water_heater": [],
            "start_date": "2024-01-01",
            "interval_minutes": 60,
        }
    )
    coord.client.hems_consumption_lifetime = AsyncMock(
        return_value={
            "evse": [0],
            "heatpump": [0],
            "water_heater": [0],
            "interval_minutes": 60,
        }
    )

    await coord.energy._async_refresh_site_energy()  # noqa: SLF001

    assert coord.client.hems_consumption_lifetime.await_count == 1
    assert coord.energy.site_energy["evse_charging"].value_kwh == pytest.approx(0.0)
    assert coord.energy.site_energy["heat_pump"].value_kwh == pytest.approx(0.0)
    assert coord.energy.site_energy["water_heater"].value_kwh == pytest.approx(0.0)
    assert coord.energy.site_energy_meta["bucket_lengths"]["water_heater"] == 1


@pytest.mark.asyncio
async def test_site_energy_refresh_hems_failure_does_not_break_primary(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord.client.lifetime_energy = AsyncMock(
        return_value={
            "production": [1000],
            "evse": [200],
            "heatpump": [],
            "water_heater": [],
            "start_date": "2024-01-01",
            "interval_minutes": 60,
        }
    )
    coord.client.hems_consumption_lifetime = AsyncMock(
        side_effect=RuntimeError("hems unavailable")
    )

    await coord.energy._async_refresh_site_energy()  # noqa: SLF001

    assert coord.client.hems_consumption_lifetime.await_count == 1
    assert coord.energy.site_energy["evse_charging"].value_kwh == pytest.approx(0.2)
    assert "heat_pump" not in coord.energy.site_energy
    assert "water_heater" not in coord.energy.site_energy


@pytest.mark.asyncio
async def test_site_energy_refresh_hems_unavailable_is_cached_as_unsupported(
    monkeypatch, coordinator_factory
) -> None:
    coord = coordinator_factory()
    monotonic_value = 10_000.0

    monkeypatch.setattr(
        "custom_components.enphase_ev.energy.time.monotonic",
        lambda: monotonic_value,
    )
    coord.client.lifetime_energy = AsyncMock(
        return_value={
            "production": [1000],
            "evse": [],
            "heatpump": [],
            "water_heater": [],
            "interval_minutes": 60,
        }
    )
    coord.client.hems_consumption_lifetime = AsyncMock(return_value=None)

    await coord.energy._async_refresh_site_energy(force=True)  # noqa: SLF001
    assert coord.client.hems_consumption_lifetime.await_count == 1
    assert coord.energy._hems_lifetime_supported is False  # noqa: SLF001

    monotonic_value += 60.0
    await coord.energy._async_refresh_site_energy(force=True)  # noqa: SLF001
    assert coord.client.hems_consumption_lifetime.await_count == 1

    monotonic_value += 24 * 60 * 60
    await coord.energy._async_refresh_site_energy(force=True)  # noqa: SLF001
    assert coord.client.hems_consumption_lifetime.await_count == 1


@pytest.mark.asyncio
async def test_site_energy_refresh_hems_failure_uses_backoff(
    monkeypatch, coordinator_factory
) -> None:
    from custom_components.enphase_ev import energy as energy_mod

    coord = coordinator_factory()
    monotonic_value = 20_000.0

    monkeypatch.setattr(
        "custom_components.enphase_ev.energy.time.monotonic",
        lambda: monotonic_value,
    )
    coord.client.lifetime_energy = AsyncMock(
        return_value={
            "production": [1000],
            "evse": [],
            "heatpump": [],
            "water_heater": [],
            "interval_minutes": 60,
        }
    )
    coord.client.hems_consumption_lifetime = AsyncMock(
        side_effect=RuntimeError("hems unavailable")
    )

    await coord.energy._async_refresh_site_energy(force=True)  # noqa: SLF001
    assert coord.client.hems_consumption_lifetime.await_count == 1
    assert coord.energy._hems_lifetime_supported is None  # noqa: SLF001

    monotonic_value += 60.0
    await coord.energy._async_refresh_site_energy(force=True)  # noqa: SLF001
    assert coord.client.hems_consumption_lifetime.await_count == 1

    monotonic_value += energy_mod.HEMS_LIFETIME_FAILURE_BACKOFF_S + 1.0
    await coord.energy._async_refresh_site_energy(force=True)  # noqa: SLF001
    assert coord.client.hems_consumption_lifetime.await_count == 2


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"latest_bucket_wh": 900.0}, "bucket_decreased"),
        ({"latest_bucket_wh": None}, "invalid_bucket"),
        ({"latest_bucket_wh": -5.0}, "invalid_bucket"),
        ({"latest_bucket_wh": float("nan")}, "invalid_bucket"),
        ({"raw_bucket_count": 0}, "invalid_bucket"),
        ({"update_pending": True}, "update_pending"),
        ({"last_report_date": None}, "invalid_timestamp"),
        ({"last_report_date": float("inf")}, "invalid_timestamp"),
        ({"raw_bucket_count": 3, "previous_bucket_wh": 900.0}, "bucket_discontinuity"),
    ],
)
def test_consumption_retains_valid_baseline_and_records_rejection(
    coordinator_factory, monkeypatch, changes, reason
):
    coord = coordinator_factory()
    sensor = EnphaseSiteConsumptionPowerSensor(coord)
    accepted_at = datetime.now(timezone.utc)
    now = [accepted_at]
    monkeypatch.setattr(sensor_mod.dt_util, "utcnow", lambda: now[0])
    coord.energy.site_energy = {
        "consumption": _consumption_flow(
            latest_bucket_wh=1000, reported_at=accepted_at - timedelta(minutes=5)
        )
    }
    assert sensor.native_value is None
    coord.energy.site_energy["consumption"] = _consumption_flow(
        latest_bucket_wh=1100, reported_at=accepted_at
    )
    assert sensor.native_value == 1200
    assert sensor.available

    now[0] += timedelta(minutes=5)
    bad = {
        "latest_bucket_wh": 1200,
        "previous_bucket_wh": 900,
        "raw_bucket_count": 2,
        "start_date": "2024-01-01",
        "last_report_date": now[0],
        "interval_minutes": 5,
        **changes,
    }
    coord.energy.site_energy["consumption"] = bad
    assert sensor.available
    assert sensor.native_value == 1200
    assert sensor.extra_state_attributes["sampled_at_utc"] == accepted_at.isoformat()
    rejection = dict(coord.energy.consumption_power_diagnostics["last_rejection"])
    assert rejection["reason"] == reason
    assert rejection["baseline_bucket_wh"] == 1100
    assert rejection["baseline_timestamp"] == accepted_at.timestamp()
    assert coord.energy.consumption_power_diagnostics["using_cached"]
    if changes.get("latest_bucket_wh") == -5:
        assert rejection["latest_bucket_wh"] == -5

    # Re-reading an unchanged bad payload preserves the reading and rejection.
    now[0] = accepted_at + timedelta(seconds=899)
    assert sensor.available
    assert coord.energy.consumption_power_diagnostics["last_rejection"] == rejection
    now[0] += timedelta(seconds=1)
    assert sensor.available
    assert coord.energy.consumption_power_diagnostics["retention_seconds"] == 1800

    # Recover against the last valid baseline, never against the bad bucket.
    coord.energy.site_energy["consumption"] = _consumption_flow(
        latest_bucket_wh=1300, reported_at=accepted_at + timedelta(minutes=10)
    )
    assert sensor.available
    assert sensor.native_value == 1200
    assert not coord.energy.consumption_power_diagnostics["using_cached"]
    assert coord.energy.consumption_power_diagnostics["last_rejection"] == rejection


@pytest.mark.parametrize(
    "reason", ["missing_consumption", "future_timestamp", "out_of_order_timestamp"]
)
def test_consumption_rejects_missing_or_skewed_samples(
    coordinator_factory, monkeypatch, reason
):
    coord = coordinator_factory()
    sensor = EnphaseSiteConsumptionPowerSensor(coord)
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(sensor_mod.dt_util, "utcnow", lambda: now)
    coord.energy.site_energy = {
        "consumption": _consumption_flow(
            latest_bucket_wh=1000, reported_at=now - timedelta(minutes=5)
        )
    }
    assert sensor.native_value is None
    coord.energy.site_energy["consumption"] = _consumption_flow(
        latest_bucket_wh=1100, reported_at=now
    )
    assert sensor.native_value == 1200
    if reason == "missing_consumption":
        coord.energy.site_energy = {}
    else:
        offset = 120 if reason == "future_timestamp" else -60
        coord.energy.site_energy["consumption"] = _consumption_flow(
            latest_bucket_wh=1200, reported_at=now + timedelta(seconds=offset)
        )
    assert sensor.available
    assert sensor.native_value == 1200
    assert (
        coord.energy.consumption_power_diagnostics["last_rejection"]["reason"] == reason
    )


@pytest.mark.asyncio
async def test_consumption_reseeding_and_restore_do_not_refresh_retained_power(
    hass, coordinator_factory, monkeypatch
):
    coord = coordinator_factory()
    sensor = EnphaseSiteConsumptionPowerSensor(coord)
    accepted_at = datetime.now(timezone.utc)
    now = [accepted_at]
    monkeypatch.setattr(sensor_mod.dt_util, "utcnow", lambda: now[0])
    coord.energy.site_energy = {
        "consumption": _consumption_flow(
            latest_bucket_wh=1000, reported_at=accepted_at - timedelta(minutes=5)
        )
    }
    assert sensor.native_value is None
    coord.energy.site_energy["consumption"] = _consumption_flow(
        latest_bucket_wh=1100, reported_at=accepted_at
    )
    assert sensor.native_value == 1200

    for seconds, start_date in [
        (300, "2024-01-02"),
        (600, "2024-01-03"),
        (899, "2024-01-04"),
    ]:
        now[0] = accepted_at + timedelta(seconds=seconds)
        coord.energy.site_energy["consumption"] = _consumption_flow(
            latest_bucket_wh=50, start_date=start_date, reported_at=now[0]
        )
        assert sensor.available
        assert sensor.native_value == 1200
        assert (
            sensor.extra_state_attributes["sampled_at_utc"] == accepted_at.isoformat()
        )
    stored = sensor.extra_restore_state_data
    assert stored.as_dict()["power_sample_ts"] == accepted_at.timestamp()
    assert stored.as_dict()["energy_ts"] == now[0].timestamp()

    restored = EnphaseSiteConsumptionPowerSensor(coord)
    restored.hass = hass
    restored.async_get_last_extra_data = AsyncMock(return_value=stored)
    await restored.async_added_to_hass()
    assert restored.available
    assert restored.native_value == 1200
    assert restored._cancel_freshness_expiry is not None
    now[0] += timedelta(seconds=1)
    assert restored.available
    assert sensor.available
    await restored.async_will_remove_from_hass()


@pytest.mark.asyncio
async def test_consumption_retains_value_without_polling_and_updates_from_source(
    hass, config_entry, coordinator_factory, monkeypatch
):
    import logging
    from homeassistant.helpers.entity_component import EntityComponent
    from pytest_homeassistant.common import async_fire_time_changed

    coord = coordinator_factory()
    coord.update_interval = None
    sensor = EnphaseSiteConsumptionPowerSensor(coord)
    sensor.hass = hass
    sensor.entity_id = "sensor.enphase_consumption_retention"
    sensor.async_get_last_extra_data = AsyncMock(return_value=None)
    accepted_at = datetime.now(timezone.utc).replace(microsecond=0)
    now = [accepted_at - timedelta(minutes=5)]
    monkeypatch.setattr(sensor_mod.dt_util, "utcnow", lambda: now[0])
    client = SimpleNamespace(lifetime_energy=AsyncMock())
    coord.energy._client_provider = lambda: client
    component = EntityComponent(logging.getLogger(__name__), "sensor", hass)
    component._platforms["sensor"].config_entry = config_entry
    await component.async_add_entities([sensor])

    async def refresh(buckets):
        client.lifetime_energy.return_value = {
            "consumption": buckets,
            "last_report_date": now[0].timestamp(),
            "interval_minutes": 5,
        }
        await coord.energy._async_refresh_site_energy(force=True)
        coord.async_update_listeners()
        await hass.async_block_till_done()

    await refresh([1000, 2000])
    now[0] = accepted_at
    await refresh([1000, 2100])
    assert hass.states.get(sensor.entity_id).state == "1200"
    now[0] += timedelta(minutes=5)
    await refresh([0, 0])
    assert hass.states.get(sensor.entity_id).state == "1200"
    assert coord.energy.site_energy["consumption"].value_kwh == 3.1
    assert (
        coord.energy.consumption_power_diagnostics["last_rejection"]["reason"]
        == "zero_lifetime_dropout"
    )
    assert (
        coord.energy.consumption_power_diagnostics["last_rejection"]["latest_bucket_wh"]
        == 0
    )
    now[0] = accepted_at + timedelta(minutes=15)
    async_fire_time_changed(hass, now[0])
    await hass.async_block_till_done()
    assert hass.states.get(sensor.entity_id).state == "1200"
    now[0] = accepted_at + timedelta(seconds=1197)
    await refresh([1000, 2294])
    assert hass.states.get(sensor.entity_id).state == "583"
    assert hass.states.get(sensor.entity_id).attributes["last_window_seconds"] == 1197
    now[0] += timedelta(minutes=15)
    async_fire_time_changed(hass, now[0])
    await hass.async_block_till_done()
    assert hass.states.get(sensor.entity_id).state == "583"
    # Retained readings expire from their accepted sample even without polling.
    coord.last_update_success = False
    coord.last_success_utc = accepted_at
    now[0] += timedelta(days=1)
    async_fire_time_changed(hass, now[0])
    coord.async_update_listeners()
    await hass.async_block_till_done()
    assert hass.states.get(sensor.entity_id).state == "unavailable"
    assert sensor._cancel_freshness_expiry is None

    # A long source gap seeds a baseline; the next comparable update recalculates.
    coord.last_update_success = True
    await refresh([1000, 3000])
    assert hass.states.get(sensor.entity_id).state == "unavailable"
    now[0] += timedelta(minutes=5)
    await refresh([1000, 3200])
    assert hass.states.get(sensor.entity_id).state == "2400"
    assert (
        hass.states.get(sensor.entity_id).attributes["sampled_at_utc"]
        == now[0].isoformat()
    )
    await component.async_remove_entity(sensor.entity_id)


@pytest.mark.parametrize("gap_seconds", [901, 1197, 1500, 1800])
@pytest.mark.parametrize("rollover", [False, True])
def test_consumption_recovers_on_first_fresh_sample_after_long_gap(
    coordinator_factory, monkeypatch, gap_seconds, rollover
):
    coord = coordinator_factory()
    sensor = EnphaseSiteConsumptionPowerSensor(coord)
    accepted_at = datetime.now(timezone.utc)
    now = [accepted_at]
    monkeypatch.setattr(sensor_mod.dt_util, "utcnow", lambda: now[0])
    coord.energy.site_energy["consumption"] = _consumption_flow(
        latest_bucket_wh=18382, reported_at=accepted_at - timedelta(minutes=5)
    )
    assert sensor.native_value is None
    coord.energy.site_energy["consumption"] = _consumption_flow(
        latest_bucket_wh=18482, reported_at=accepted_at
    )
    assert sensor.native_value == 1200
    now[0] += timedelta(minutes=15)
    assert sensor.available

    # Reproduce the observed 194 Wh increase across the 19m57s source gap,
    # including a valid daily-bucket rollover and the recovery-window boundary.
    source_at = accepted_at + timedelta(seconds=gap_seconds)
    now[0] = source_at + timedelta(minutes=5)
    coord.energy.site_energy["consumption"] = _consumption_flow(
        latest_bucket_wh=94 if rollover else 18676,
        previous_bucket_wh=18582 if rollover else 32786,
        bucket_count=3 if rollover else 2,
        reported_at=source_at,
    )
    assert sensor.available
    assert sensor.native_value == round(194 * 3600 / gap_seconds)
    assert sensor.extra_state_attributes["last_window_seconds"] == gap_seconds
    assert sensor.extra_state_attributes["sampled_at_utc"] == source_at.isoformat()
    diag = coord.energy.consumption_power_diagnostics
    assert diag["last_window_seconds"] == gap_seconds
    assert diag["max_window_seconds"] == 1800
    assert not diag["using_cached"]

    # Repeated payloads remain available beyond the former expiry boundary.
    now[0] = source_at + timedelta(seconds=899)
    assert sensor.available
    now[0] += timedelta(seconds=1)
    assert sensor.available


@pytest.mark.parametrize(
    ("changes", "gap", "reason"),
    [
        ({}, 1801, "interval_discontinuity"),
        ({"latest_bucket_wh": 18000}, 1197, "bucket_decreased"),
        (
            {"bucket_count": 3, "previous_bucket_wh": 18000},
            1197,
            "bucket_discontinuity",
        ),
        ({"bucket_count": 4}, 1197, "bucket_discontinuity"),
        ({"start_date": "2024-02-01"}, 1197, "bucket_discontinuity"),
        ({"interval_minutes": 10}, 1197, "interval_discontinuity"),
        ({"update_pending": True}, 1197, "update_pending"),
    ],
)
def test_consumption_long_gap_preserves_sample_guards(
    coordinator_factory, monkeypatch, changes, gap, reason
):
    coord = coordinator_factory()
    sensor = EnphaseSiteConsumptionPowerSensor(coord)
    base = datetime.now(timezone.utc)
    now = [base]
    monkeypatch.setattr(sensor_mod.dt_util, "utcnow", lambda: now[0])
    coord.energy.site_energy["consumption"] = _consumption_flow(
        latest_bucket_wh=18482, reported_at=base
    )
    assert sensor.native_value is None
    now[0] += timedelta(seconds=gap)
    values = {"latest_bucket_wh": 18676, "reported_at": now[0], **changes}
    coord.energy.site_energy["consumption"] = _consumption_flow(**values)
    assert not sensor.available
    assert sensor.native_value is None
    assert (
        coord.energy.consumption_power_diagnostics["last_rejection"]["reason"] == reason
    )


@pytest.mark.asyncio
async def test_site_energy_fetch_diagnostics_distinguish_failures_and_source_progress(
    coordinator_factory, monkeypatch
):
    coord = coordinator_factory()
    energy = coord.energy
    base = datetime.now(timezone.utc)
    now = [base]
    monotonic_base = time.monotonic()
    monkeypatch.setattr(
        energy_mod,
        "time",
        SimpleNamespace(
            monotonic=lambda: monotonic_base + (now[0] - base).total_seconds()
        ),
    )
    monkeypatch.setattr(energy_mod.dt_util, "utcnow", lambda: now[0])
    client = SimpleNamespace(lifetime_energy=AsyncMock())
    energy._client_provider = lambda: client
    assert energy.site_energy_fetch_diagnostics == {}

    async def refresh(source):
        now[0] += timedelta(minutes=5)
        client.lifetime_energy.return_value = {
            "consumption": [1000, 2000],
            "last_report_date": source.timestamp() if source else None,
            "interval_minutes": 5,
        }
        await energy._async_refresh_site_energy(force=True)
        return energy.site_energy_fetch_diagnostics

    diag = await refresh(base)
    assert diag["attempt_count"] == 1
    assert diag["failure_count"] == 0
    assert diag["last_outcome"] == "success"
    assert diag["source_progress"] == "initial"
    assert diag["source_delta_seconds"] is None
    first_advance = diag["last_source_advance_utc"]
    diag["last_outcome"] = "caller mutation"
    assert energy.site_energy_fetch_diagnostics["last_outcome"] == "success"
    # A TTL-skipped call is not counted as a network attempt.
    await energy._async_refresh_site_energy()
    assert energy.site_energy_fetch_diagnostics["attempt_count"] == 1

    for count in (1, 2):
        diag = await refresh(base)
        assert diag["source_progress"] == "unchanged"
        assert diag["consecutive_unchanged_responses"] == count
        assert diag["source_delta_seconds"] == 0
        assert diag["last_source_advance_utc"] == first_advance
    diag = await refresh(base - timedelta(minutes=5))
    assert diag["source_progress"] == "regressed"
    assert diag["source_delta_seconds"] == -300
    assert diag["consecutive_unchanged_responses"] == 0
    # Regressed responses cannot move the watermark backwards.
    diag = await refresh(base)
    assert diag["source_progress"] == "unchanged"
    diag = await refresh(None)
    assert diag["source_progress"] == "missing"
    assert diag["source_timestamp"] is None
    diag = await refresh(base + timedelta(seconds=1197))
    assert diag["source_progress"] == "advanced"
    assert diag["source_delta_seconds"] == 1197
    assert diag["last_source_advance_utc"] == now[0].isoformat()
    assert diag["last_success_utc"] == now[0].isoformat()
    assert diag["last_attempt_utc"] == diag["last_completed_utc"]

    client.lifetime_energy.side_effect = RuntimeError("secret credentials and payload")
    await energy._async_refresh_site_energy(force=True)
    diag = energy.site_energy_fetch_diagnostics
    assert diag["last_outcome"] == "request_error"
    assert diag["failure_count"] == 1
    assert "secret" not in str(diag)
    assert diag["source_progress"] == "advanced"
    failed_at = diag["last_failure_utc"]
    assert failed_at == now[0].isoformat()
    client.lifetime_energy.side_effect = None
    diag = await refresh(base + timedelta(seconds=1497))
    assert diag["last_outcome"] == "success"
    assert diag["failure_count"] == 1
    assert diag["last_failure_utc"] == failed_at
    assert diag["last_failure_outcome"] == "request_error"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "outcome", "failures"),
    [
        (SiteEnergyUnavailable("private details"), "service_unavailable", 1),
        (asyncio.CancelledError(), "cancelled", 0),
    ],
)
async def test_site_energy_fetch_diagnostics_errors(
    coordinator_factory, error, outcome, failures
):
    coord = coordinator_factory()
    energy = coord.energy
    coord.client.lifetime_energy = AsyncMock(side_effect=error)
    if isinstance(error, asyncio.CancelledError):
        with pytest.raises(asyncio.CancelledError):
            await energy._async_refresh_site_energy(force=True)
    else:
        await energy._async_refresh_site_energy(force=True)
        await energy._async_refresh_site_energy(force=True)  # backoff skips attempts
    diag = energy.site_energy_fetch_diagnostics
    assert diag["attempt_count"] == 1
    assert diag["last_outcome"] == outcome
    assert diag["failure_count"] == failures
    assert "private details" not in str(diag)


@pytest.mark.asyncio
async def test_site_energy_fetch_cancelled_during_optional_enrichment(
    coordinator_factory,
):
    coord = coordinator_factory()
    client = SimpleNamespace(
        lifetime_energy=AsyncMock(return_value={"consumption": [1000, 2000]}),
        hems_consumption_lifetime=AsyncMock(side_effect=asyncio.CancelledError()),
    )
    coord.energy._client_provider = lambda: client
    with pytest.raises(asyncio.CancelledError):
        await coord.energy._async_refresh_site_energy(force=True)
    diag = coord.energy.site_energy_fetch_diagnostics
    assert diag["last_outcome"] == "cancelled"
    assert diag["failure_count"] == 0


def test_consumption_long_window_publishes_delayed_endpoint(
    coordinator_factory, monkeypatch
):
    coord = coordinator_factory()
    sensor = EnphaseSiteConsumptionPowerSensor(coord)
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(sensor_mod.dt_util, "utcnow", lambda: now)
    coord.energy.site_energy["consumption"] = _consumption_flow(
        latest_bucket_wh=1000, reported_at=now - timedelta(minutes=35)
    )
    assert sensor.native_value is None
    coord.energy.site_energy["consumption"] = _consumption_flow(
        latest_bucket_wh=1200, reported_at=now - timedelta(minutes=15)
    )
    assert sensor.available
    assert coord.energy.consumption_power_diagnostics["retention_seconds"] == 1800


@pytest.mark.asyncio
async def test_consumption_restored_baseline_recovers_with_fresh_long_window(
    hass, coordinator_factory, monkeypatch
):
    coord = coordinator_factory()
    coord.update_interval = None
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(sensor_mod.dt_util, "utcnow", lambda: now)
    baseline = now - timedelta(seconds=1197)
    coord.energy.site_energy["consumption"] = _consumption_flow(
        latest_bucket_wh=18676, reported_at=now
    )
    sensor = EnphaseSiteConsumptionPowerSensor(coord)
    sensor.hass = hass
    sensor.entity_id = "sensor.enphase_sensor"
    sensor.async_get_last_extra_data = AsyncMock(
        return_value=_SiteConsumptionPowerRestoreData(
            latest_bucket_wh=18482,
            raw_bucket_count=2,
            start_date="2024-01-01",
            energy_ts=baseline.timestamp(),
            interval_minutes=5,
            last_power_w=840,
            last_window_seconds=300,
            method="consumption_bucket_delta",
            power_sample_ts=baseline.timestamp(),
        )
    )
    await sensor.async_added_to_hass()
    try:
        assert sensor.available
        assert sensor.native_value == 583
        assert sensor.extra_state_attributes["sampled_at_utc"] == now.isoformat()
        assert sensor.extra_restore_state_data.as_dict()["last_window_seconds"] == 1197
        assert not coord.energy.consumption_power_diagnostics[
            "restored_pending_validation"
        ]
    finally:
        await sensor.async_will_remove_from_hass()


def test_consumption_interval_floor_cannot_exceed_maximum_window(coordinator_factory):
    coord = coordinator_factory()
    sensor = EnphaseSiteConsumptionPowerSensor(coord)
    now = datetime.now(timezone.utc)
    coord.energy.site_energy["consumption"] = _consumption_flow(
        latest_bucket_wh=1000,
        reported_at=now - timedelta(minutes=5),
        interval_minutes=60,
    )
    assert sensor.native_value is None
    coord.energy.site_energy["consumption"] = _consumption_flow(
        latest_bucket_wh=1200, reported_at=now, interval_minutes=60
    )
    assert not sensor.available
    assert sensor.native_value is None
    assert (
        coord.energy.consumption_power_diagnostics["last_rejection"]["reason"]
        == "interval_discontinuity"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "clock_kind", ["absent", "valid", "malformed", "future", "regressed"]
)
@pytest.mark.parametrize("hems_enabled", [False, True])
async def test_site_energy_empty_payload_is_throttled_and_preserves_cache(
    coordinator_factory, monkeypatch, clock_kind, hems_enabled
):
    from custom_components.enphase_ev.api_parsers import (
        normalize_lifetime_energy_payload,
    )

    manager = coordinator_factory().energy
    now = datetime(2026, 9, 5, 1, tzinfo=timezone.utc).timestamp()
    mono = 1000.0
    monkeypatch.setattr(energy_mod, "time", SimpleNamespace(monotonic=lambda: mono))
    monkeypatch.setattr(
        energy_mod.dt_util, "utcnow", lambda: datetime.fromtimestamp(now, timezone.utc)
    )
    client = SimpleNamespace(
        lifetime_energy=AsyncMock(
            return_value={"consumption": [1000, 2000], "last_report_date": now}
        )
    )
    manager._client_provider = lambda: client
    await manager._async_refresh_site_energy()
    accepted = manager.site_energy
    success = manager.site_energy_fetch_diagnostics["last_success_utc"]

    mono += 300
    now += 300
    raw = {"consumption": ["invalid", None]}
    if clock_kind != "absent":
        raw["last_report_date"] = {
            "valid": now,
            "malformed": "invalid",
            "future": now + 3600,
            "regressed": now - 301,
        }[clock_kind]
    client.lifetime_energy.return_value = normalize_lifetime_energy_payload(raw)
    if hems_enabled:
        client.hems_site_supported = True
        client.hems_consumption_lifetime = AsyncMock(
            return_value={"heatpump": [], "last_report_date": now}
        )

    assert manager.site_energy_refresh_due()
    await manager._async_refresh_site_energy()
    failure = manager.site_energy_fetch_diagnostics
    assert failure["last_outcome"] == "invalid_payload"
    assert failure["failure_count"] == 1
    assert (
        failure["last_failure_utc"]
        == datetime.fromtimestamp(now, timezone.utc).isoformat()
    )
    assert failure["last_success_utc"] == success
    assert manager.site_energy is accepted

    for _ in range(9):
        mono += 30
        now += 30
        assert not manager.site_energy_refresh_due()
        await manager._async_refresh_site_energy()

    assert manager.site_energy_cache_age == 570
    assert client.lifetime_energy.await_count == 2
    if hems_enabled:
        assert client.hems_consumption_lifetime.await_count == (
            1 if clock_kind in {"absent", "valid"} else 0
        )

    mono += 30
    now += 30
    client.lifetime_energy.return_value = {
        "consumption": [1000, 2000, 3000],
        "last_report_date": now,
    }
    assert manager.site_energy_refresh_due()
    await manager._async_refresh_site_energy()
    assert client.lifetime_energy.await_count == 3
    assert manager.site_energy["consumption"].value_kwh == 6
    assert manager.site_energy_cache_age == 0


@pytest.mark.asyncio
async def test_site_energy_can_force_read_after_empty_payload(coordinator_factory):
    manager = coordinator_factory().energy
    client = SimpleNamespace(
        lifetime_energy=AsyncMock(side_effect=[None, {"consumption": [1000]}])
    )
    manager._client_provider = lambda: client
    await manager._async_refresh_site_energy()
    assert not manager.site_energy_refresh_due()
    await manager._async_refresh_site_energy(force=True)
    assert client.lifetime_energy.await_count == 2
    assert manager.site_energy["consumption"].value_kwh == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("seed_baseline", [False, True])
async def test_site_energy_future_source_does_not_poison_progress(
    coordinator_factory, monkeypatch, seed_baseline
):
    coord = coordinator_factory()
    energy = coord.energy
    now = [datetime.now(timezone.utc).replace(microsecond=0)]
    monkeypatch.setattr(energy_mod.dt_util, "utcnow", lambda: now[0])
    client = SimpleNamespace(lifetime_energy=AsyncMock())
    energy._client_provider = lambda: client

    async def refresh(source):
        client.lifetime_energy.return_value = {
            "consumption": [1000, 2000],
            "last_report_date": source.timestamp(),
        }
        await energy._async_refresh_site_energy(force=True)
        return energy.site_energy_fetch_diagnostics

    if seed_baseline:
        await refresh(now[0])
    advanced_at = energy.site_energy_fetch_diagnostics.get("last_source_advance_utc")
    diag = await refresh(now[0] + timedelta(hours=1))
    assert diag["source_progress"] == "future"
    assert diag.get("last_source_advance_utc") == advanced_at
    now[0] += timedelta(minutes=5)
    diag = await refresh(now[0])
    assert diag["source_progress"] == ("advanced" if seed_baseline else "initial")
    assert diag["source_delta_seconds"] == (300 if seed_baseline else None)
    assert diag["last_source_advance_utc"] == now[0].isoformat()
    # Keep the same small skew tolerance as the power sensor.
    diag = await refresh(now[0] + timedelta(seconds=60))
    assert diag["source_progress"] == "advanced"
    diag = await refresh(now[0] + timedelta(seconds=61))
    assert diag["source_progress"] == "future"


@pytest.mark.parametrize(
    "missing_flows", [("grid_import", "grid_export"), ("grid_export",)]
)
@pytest.mark.asyncio
@pytest.mark.parametrize("restored", [False, True])
async def test_grid_power_reseeds_after_lifetime_data_disappears(
    hass, coordinator_factory, monkeypatch, missing_flows, restored
) -> None:
    """Reload placeholders must not turn cumulative totals into instantaneous watts."""
    coord = coordinator_factory()
    sensor = EnphaseGridPowerSensor(coord)
    base_ts = datetime(2026, 9, 28, 11, 0, tzinfo=timezone.utc)

    def sample(minutes, import_kwh, export_kwh):
        coord.energy._site_energy_meta = {  # noqa: SLF001
            "last_report_date": base_ts + timedelta(minutes=minutes),
            "bucket_lengths": {"import": 1511, "solar_grid": 1511},
        }
        coord.energy.site_energy = {
            flow: SiteEnergyFlow(
                value_kwh=value,
                bucket_count=1511,
                fields_used=[source],
                start_date="2022-08-10",
                last_report_date=base_ts + timedelta(minutes=minutes),
                update_pending=False,
                source_unit="Wh",
                last_reset_at=None,
                interval_minutes=5,
            )
            for flow, value, source in (
                ("grid_import", import_kwh, "import"),
                ("grid_export", export_kwh, "solar_grid"),
            )
        }

    sample(0, 19814.67, 19864.17)
    assert sensor.native_value is None
    sample(5, 19814.77, 19864.17)
    assert sensor.native_value == 1200
    if restored:
        previous_state = SimpleNamespace(
            state="1200", attributes=sensor.extra_state_attributes
        )
        previous_extra = sensor.extra_restore_state_data
        sensor = EnphaseGridPowerSensor(coord)
        sensor.hass = hass
        monkeypatch.setattr(sensor, "_schedule_freshness_expiry", lambda: None)
        sensor.async_get_last_state = AsyncMock(return_value=previous_state)
        sensor.async_get_last_extra_data = AsyncMock(return_value=previous_extra)
        await sensor.async_added_to_hass()
        assert sensor.native_value == 1200
    sample(10, 19814.77, 19864.17)
    for flow in missing_flows:
        del coord.energy.site_energy[flow]
    sensor.native_value
    sample(15, 19814.776, 19864.176)
    assert sensor.native_value in (None, 1200)
    assert sensor.native_value != -592800
    sample(20, 19814.876, 19864.176)
    assert sensor.native_value == 1200


def test_grid_power_does_not_difference_newly_discovered_flow(
    coordinator_factory,
) -> None:
    """A newly discovered lifetime channel needs its own initial baseline."""
    coord = coordinator_factory()
    sensor = EnphaseGridPowerSensor(coord)
    coord.energy.site_energy = {
        "grid_import": {"value_kwh": 100, "last_report_date": 1_700_000_000}
    }
    assert sensor.native_value is None
    coord.energy.site_energy = {
        "grid_import": {"value_kwh": 100.1, "last_report_date": 1_700_000_300},
        "grid_export": {"value_kwh": 20000, "last_report_date": 1_700_000_300},
    }
    assert sensor.native_value == 1200


@pytest.mark.asyncio
@pytest.mark.parametrize("restore_after_recovery", [False, True])
async def test_grid_power_restore_does_not_reconstruct_reseeded_partial_history(
    hass, coordinator_factory, monkeypatch, restore_after_recovery
) -> None:
    """A source transition is not a valid interval even with matching field names."""
    coord = coordinator_factory()
    sensor = EnphaseGridPowerSensor(coord)

    def sample(timestamp, export):
        coord.energy.site_energy = {
            "grid_import": {
                "value_kwh": 19814.776,
                "fields_used": ["import"],
                "last_report_date": timestamp,
            },
            "grid_export": {
                "value_kwh": export,
                "fields_used": ["solar_grid"],
                "last_report_date": timestamp,
            },
        }

    sample(1_700_000_000, 49.3)
    assert sensor.native_value is None
    sample(1_700_000_300, 49.4)
    assert sensor.native_value == -1200
    sample(1_700_000_600, None)
    assert sensor.native_value == -1200
    if restore_after_recovery:
        sample(1_700_000_900, 49.4)
        assert sensor.native_value == -1200
    previous_state = SimpleNamespace(
        state="-1200", attributes=sensor.extra_state_attributes
    )
    previous_extra = sensor.extra_restore_state_data
    sensor = EnphaseGridPowerSensor(coord)
    sensor.hass = hass
    monkeypatch.setattr(sensor, "_schedule_freshness_expiry", lambda: None)
    sensor.async_get_last_state = AsyncMock(return_value=previous_state)
    sensor.async_get_last_extra_data = AsyncMock(return_value=previous_extra)
    await sensor.async_added_to_hass()
    assert sensor.native_value is None
    sample(1_700_001_200, 49.4)
    assert sensor.native_value is None
    sample(1_700_001_500, 49.5)
    assert sensor.native_value == -1200


@pytest.mark.parametrize("clock_error", ["future", "regressed"])
async def test_bad_lifetime_clock_cannot_poison_production_power(
    coordinator_factory, monkeypatch, clock_error
):
    from custom_components.enphase_ev.sensor_site_energy import (
        EnphaseCurrentPowerConsumptionSensor,
    )

    coord = coordinator_factory()
    energy = coord.energy
    now = [datetime.now(timezone.utc).replace(microsecond=0)]
    monkeypatch.setattr(energy_mod.dt_util, "utcnow", lambda: now[0])
    client = SimpleNamespace(lifetime_energy=AsyncMock())
    energy._client_provider = lambda: client
    sensor = EnphaseCurrentPowerConsumptionSensor(coord)

    async def refresh(source, production_wh):
        client.lifetime_energy.return_value = {
            "production": [production_wh],
            "last_report_date": source.timestamp(),
            "interval_minutes": 5,
        }
        await energy._async_refresh_site_energy(force=True)

    coord.last_success_utc = now[0]
    await refresh(now[0], 100_000)
    assert sensor.native_value is None
    baseline = energy.site_energy
    offset = timedelta(hours=1) if clock_error == "future" else timedelta(minutes=-1)
    await refresh(now[0] + offset, 110_000)
    assert energy.site_energy_fetch_diagnostics["source_progress"] == clock_error
    assert energy.site_energy is baseline
    assert sensor.native_value is None
    now[0] += timedelta(minutes=5)
    coord.last_success_utc = now[0]
    await refresh(now[0], 101_000)
    assert sensor.native_value == 12_000


@pytest.mark.parametrize(
    "clock_error", ["future", "regressed", "malformed", "unicode_digit", "utc_overflow"]
)
@pytest.mark.parametrize("primary_has_clock", [False, True])
async def test_bad_hems_clock_does_not_replace_primary_source(
    coordinator_factory, monkeypatch, clock_error, primary_has_clock
):
    coord = coordinator_factory()
    now = datetime.now(timezone.utc).replace(microsecond=0)
    monkeypatch.setattr(energy_mod.dt_util, "utcnow", lambda: now)
    primary_clock = now - timedelta(minutes=5)
    hems_clock = now - timedelta(minutes=10)
    primary = AsyncMock(
        return_value={
            "production": [1000],
            "last_report_date": primary_clock.timestamp(),
        }
    )
    hems = AsyncMock(
        return_value={"heatpump": [1000], "last_report_date": hems_clock.timestamp()}
    )
    coord.energy._client_provider = lambda: SimpleNamespace(
        lifetime_energy=primary, hems_consumption_lifetime=hems
    )
    await coord.energy._async_refresh_site_energy(force=True)
    assert coord.energy.site_energy["heat_pump"].value_kwh == 1

    new_primary_clock = now.timestamp() if primary_has_clock else None
    bad_hems_clock = {
        "future": (now + timedelta(hours=1)).timestamp(),
        "regressed": (hems_clock - timedelta(minutes=5)).timestamp(),
        "malformed": "not a timestamp",
        "unicode_digit": "²",
        "utc_overflow": "9999-12-31T23:59:59-01:00",
    }[clock_error]
    primary.return_value = {"production": [2000], "last_report_date": new_primary_clock}
    hems.return_value = {
        "heatpump": [5000],
        "last_report_date": bad_hems_clock,
    }
    await coord.energy._async_refresh_site_energy(force=True)
    assert coord.energy.site_energy["solar_production"].value_kwh == 2
    assert coord.energy.site_energy["solar_production"].last_report_date == (
        now if primary_has_clock else None
    )
    assert "heat_pump" not in coord.energy.site_energy
    assert coord.energy.site_energy_fetch_diagnostics["source_progress"] == (
        "advanced" if primary_has_clock else "missing"
    )

    hems.return_value = {"heatpump": [2000], "last_report_date": hems_clock.timestamp()}
    await coord.energy._async_refresh_site_energy(force=True)
    assert coord.energy.site_energy["heat_pump"].value_kwh == 2
    assert coord.energy.site_energy["heat_pump"].last_report_date == hems_clock
    assert coord.energy.site_energy["solar_production"].last_report_date == (
        now if primary_has_clock else None
    )


@pytest.mark.parametrize("has_cache", [False, True])
@pytest.mark.parametrize("has_usable_primary", [False, True])
async def test_rejected_clock_preserves_accepted_cache_age(
    coordinator_factory, monkeypatch, has_cache, has_usable_primary
):
    coord = coordinator_factory()
    energy = coord.energy
    now = datetime.now(timezone.utc)
    mono = [1000.0]
    monkeypatch.setattr(energy_mod.dt_util, "utcnow", lambda: now)
    monkeypatch.setattr(energy_mod, "time", SimpleNamespace(monotonic=lambda: mono[0]))
    fetch = AsyncMock(
        return_value={"production": [1000], "last_report_date": now.timestamp()}
    )
    hems = AsyncMock(return_value={"heatpump": [1000]})
    energy._client_provider = lambda: SimpleNamespace(
        lifetime_energy=fetch, hems_consumption_lifetime=hems
    )
    if has_cache:
        await energy._async_refresh_site_energy()
    mono[0] += 400
    fetch.return_value = {
        "production": [2000] if has_usable_primary else [],
        "last_report_date": (now + timedelta(hours=1)).timestamp(),
    }
    await energy._async_refresh_site_energy()
    assert energy.site_energy_cache_age == (400 if has_cache else None)
    diagnostics = energy.site_energy_fetch_diagnostics
    if has_usable_primary:
        assert diagnostics["source_progress"] == "future"
    else:
        assert diagnostics["last_outcome"] == "invalid_payload"
    assert hems.await_count == int(has_cache)
    assert not energy.site_energy_refresh_due()
    await energy._async_refresh_site_energy()
    assert fetch.await_count == (2 if has_cache else 1)
    energy._invalidate_site_energy_cache()
    assert energy.site_energy_cache_age is None
    assert energy.site_energy_refresh_due()


@pytest.mark.parametrize("unusable_buckets", [[], ["inf"], [float("nan"), -1]])
async def test_unusable_hems_buckets_do_not_advance_source_clock(
    coordinator_factory, monkeypatch, unusable_buckets
):
    coord = coordinator_factory()
    now = datetime.now(timezone.utc).replace(microsecond=0)
    monkeypatch.setattr(energy_mod.dt_util, "utcnow", lambda: now)
    earlier = now - timedelta(minutes=5)
    primary = AsyncMock(
        return_value={"production": [1000], "last_report_date": now.timestamp()}
    )
    hems = AsyncMock(
        return_value={"heatpump": unusable_buckets, "last_report_date": now.timestamp()}
    )
    coord.energy._client_provider = lambda: SimpleNamespace(
        lifetime_energy=primary, hems_consumption_lifetime=hems
    )

    await coord.energy._async_refresh_site_energy(force=True)
    assert coord.energy.site_energy["solar_production"].value_kwh == 1
    assert "heat_pump" not in coord.energy.site_energy

    hems.return_value = {"heatpump": [2000], "last_report_date": earlier.timestamp()}
    await coord.energy._async_refresh_site_energy(force=True)
    assert coord.energy.site_energy["heat_pump"].value_kwh == 2
    assert coord.energy.site_energy["heat_pump"].last_report_date == earlier


@pytest.mark.parametrize(
    "malformed_clock", ["²", "9999-12-31T23:59:59-01:00", "not a timestamp", True]
)
async def test_malformed_primary_clock_preserves_cache_and_recovers(
    coordinator_factory, monkeypatch, malformed_clock
):
    from custom_components.enphase_ev.api_parsers import (
        normalize_lifetime_energy_payload,
    )
    from custom_components.enphase_ev.sensor_site_energy import (
        EnphaseCurrentPowerConsumptionSensor,
    )

    coord = coordinator_factory()
    energy = coord.energy
    sensor = EnphaseCurrentPowerConsumptionSensor(coord)
    now = [datetime.now(timezone.utc).replace(microsecond=0)]
    mono = [1000.0]
    monkeypatch.setattr(energy_mod.dt_util, "utcnow", lambda: now[0])
    monkeypatch.setattr(energy_mod, "time", SimpleNamespace(monotonic=lambda: mono[0]))
    primary = AsyncMock()
    hems = AsyncMock(return_value={"heatpump": [1000]})
    energy._client_provider = lambda: SimpleNamespace(
        lifetime_energy=primary, hems_consumption_lifetime=hems
    )

    async def refresh(source, production_wh):
        primary.return_value = normalize_lifetime_energy_payload(
            {
                "production": [production_wh],
                "last_report_date": source,
                "interval_minutes": 5,
            }
        )
        coord.last_success_utc = now[0]
        await energy._async_refresh_site_energy(force=True)

    await refresh(now[0].timestamp(), 100_000)
    assert sensor.native_value is None
    accepted_flows = energy.site_energy
    accepted_meta = energy.site_energy_meta
    accepted_diagnostics = energy.site_energy_fetch_diagnostics

    now[0] += timedelta(seconds=300)
    mono[0] += 300
    await refresh(malformed_clock, 110_000)
    assert energy.site_energy is accepted_flows
    assert energy.site_energy_meta == accepted_meta
    assert energy.site_energy_cache_age == 300
    assert hems.await_count == 1
    assert not energy.site_energy_refresh_due()
    await energy._async_refresh_site_energy()
    assert primary.await_count == 2
    diagnostics = energy.site_energy_fetch_diagnostics
    assert diagnostics["last_outcome"] == "invalid_payload"
    assert diagnostics["failure_count"] == 1
    assert diagnostics["last_success_utc"] == accepted_diagnostics["last_success_utc"]
    assert diagnostics["source_timestamp"] == accepted_diagnostics["source_timestamp"]

    await refresh(now[0].timestamp(), 101_000)
    assert energy.site_energy["solar_production"].value_kwh == 101
    assert energy.site_energy_cache_age == 0
    assert sensor.native_value == 12_000
    assert energy.site_energy_fetch_diagnostics["source_progress"] == "advanced"


@pytest.mark.parametrize("metadata", [{}, {"last_report_date": None}])
async def test_absent_primary_clock_can_publish_totals(coordinator_factory, metadata):
    coord = coordinator_factory()
    coord.client.lifetime_energy = AsyncMock(
        return_value={"production": [101_000], **metadata}
    )
    coord.client.hems_consumption_lifetime = AsyncMock(return_value=None)

    await coord.energy._async_refresh_site_energy(force=True)

    assert coord.energy.site_energy["solar_production"].value_kwh == 101
    assert coord.energy.site_energy_meta["last_report_date"] is None
    assert coord.energy.site_energy_fetch_diagnostics["source_progress"] == "missing"


def _prepare_energy_sensor(hass, coord, stored, key):
    sensor = EnphaseSiteEnergySensor(coord, key, key, key)
    sensor.hass = hass
    sensor.async_get_last_extra_data = AsyncMock(return_value=stored)
    sensor.async_get_last_state = AsyncMock(return_value=None)
    return sensor


async def _restore_energy_sensor(hass, coord, stored, key):
    sensor = _prepare_energy_sensor(hass, coord, stored, key)
    await sensor.async_added_to_hass()
    return sensor


@pytest.mark.parametrize(
    ("key", "fields"),
    [
        ("consumption", ["consumption"]),
        ("solar_production", ["production"]),
        ("grid_import", ["grid_home", "grid_battery"]),
        ("grid_export", ["solar_grid", "battery_grid"]),
        ("battery_charge", ["charge"]),
        ("battery_discharge", ["discharge"]),
    ],
)
async def test_site_energy_history_revision(hass, coordinator_factory, key, fields):
    """Count today's growth through a closed-day drop, reload and recovery."""
    coord = coordinator_factory()
    sensor = EnphaseSiteEnergySensor(coord, key, key, key)

    def report(minute, closed, today):
        return _site_daily_report(
            coord,
            sensor,
            minute,
            day=12,
            start_date="2026-12-11",
            **{field: [closed / len(fields), today / len(fields)] for field in fields},
        )

    assert report(0, 37725409, 31961) == 37757.37
    assert report(5, 37711367, 31961) == 37757.37
    assert report(10, 37711367, 32011) == 37757.42
    assert sensor.native_value == 37757.42
    stored = sensor.extra_restore_state_data
    sensor = await _restore_energy_sensor(hass, coord, stored, key)
    assert report(15, 37711367, 32014) == 37757.42
    assert report(20, 37711367, 32021) == 37757.43
    assert report(25, 37725409, 32021) == 37757.43
    assert report(30, 37725409, 32071) == 37757.48
    assert report(35, 37725409, 30000) == 37757.48
    assert report(40, 37725409, 31000) == 37757.48
    assert report(45, 37725409, 32071) == 37757.48


def test_site_energy_correction_boundaries(coordinator_factory):
    """Do not count recovered data, duplicate reports or fractional rounding."""
    coord = coordinator_factory()
    sensor = EnphaseSiteEnergySensor(coord, "consumption", "consumption", "Consumption")
    assert (
        _consumption_report(
            coord,
            sensor,
            0,
            [90000, 10000],
            last_report_date="2026-12-11T08:55:00+00:00",
        )
        == 100
    )

    report = partial(_consumption_report, coord, sensor)

    assert report(0, [80000, 10000], day=11) == 100
    assert report(0, [80000, 10200], day=11) == 100
    assert report(5, [80000, 10006], day=11) == 100.01
    assert report(10, [80000, 10012], day=11) == 100.01
    assert report(15, [80000, 10013], day=11, update_pending=True) == 100.01
    assert report(20, [80000, None], day=11) == 100.01
    assert report(0, [80000, 10020, 30], day=12) == 100.05
    assert report(5, [90000, 10020, 30], day=12) == 100.05
    assert report(0, [80000, 10020, 30, 30, 20], day=14) == 100.05
    assert report(5, [80000, 10020, 30, 30, 120], day=14) == 100.15
    assert (
        report(10, [80000, 10020, 30, 30, 120], day=14, start_date="2026-12-08")
        == 100.15
    )
    assert report(0, [80000, 10020, 30, 30, None, 200], day=15) == 100.15
    # The restored prior day allows comparison to the last complete report.
    assert report(5, [80000, 10020, 30, 30, 120, 250], day=15) == 100.4


def test_daily_checkpoint_rejects_invalid_restore():
    from custom_components.enphase_ev.site_energy_continuity import DailyCheckpoint

    assert DailyCheckpoint.restore({}, 1) is None
    assert (
        DailyCheckpoint.restore(
            dict(
                start_date="2026-12-10",
                fields=["consumption"],
                days=2,
                timestamp=100.0,
                raw_wh=500,
                peak_today_wh=100,
                credited_today_wh=100,
                published_wh=2000,
            ),
            1,
        )
        is None
    )


async def test_site_energy_revision_refresh_and_reset(coordinator_factory, monkeypatch):
    """A poll must still expose new solar energy below the manager's guard."""
    coord = coordinator_factory()
    sensor = EnphaseSiteEnergySensor(
        coord, "solar_production", "solar_production", "Production"
    )
    coord.client.hems_consumption_lifetime = AsyncMock(return_value=None)

    async def refresh(minute, production):
        monkeypatch.setattr(
            energy_mod.dt_util,
            "utcnow",
            lambda: datetime(2026, 12, 12, 9, minute, tzinfo=timezone.utc),
        )
        coord.client.lifetime_energy = AsyncMock(
            return_value=_site_daily_payload(
                minute, 12, start_date="2026-12-11", production=production
            )
        )
        await coord.energy._async_refresh_site_energy(force=True)
        return _process_daily_value(sensor)

    assert await refresh(0, [100000, 1000]) == 101
    assert await refresh(5, [80000, 1000]) == 101
    assert await refresh(10, [80000, 1250]) == 101.25
    assert coord.energy.site_energy["solar_production"].value_kwh == 101
    assert await refresh(15, [80000, 250]) == 101.25
    assert await refresh(20, [80000, 1250]) == 101.25
    assert await refresh(25, [80000, 1500]) == 101.5
    assert await refresh(30, [0, 1000]) == 101.5
    assert await refresh(35, [0, 1000]) == 1
    assert await refresh(40, [0, 1250]) == 1.25


def _site_daily_payload(minute, day, **extra):
    return {
        "start_date": "2026-12-10",
        "last_report_date": f"2026-12-{day}T09:{minute:02}:00+00:00",
        **extra,
    }


def _site_daily_report(coord, sensor, minute, day, **extra):
    payload = _site_daily_payload(minute, day, **extra)
    coord.energy.site_energy, _ = coord.energy._aggregate_site_energy(payload)
    return _process_daily_value(sensor)


def _process_daily_value(sensor):
    sensor._process_daily_report()
    return sensor.native_value


def _consumption_report(coord, sensor, minute, values, day=11, **extra):
    return _site_daily_report(coord, sensor, minute, day, consumption=values, **extra)


@pytest.fixture
async def enphase_consumption_at_100_kwh(hass, coordinator_factory):
    coord = coordinator_factory()
    sensor = await _restore_energy_sensor(hass, coord, None, "consumption")
    assert _consumption_report(coord, sensor, 0, [90000, 10000]) == 100
    return partial(_consumption_report, coord, sensor), sensor


@pytest.mark.parametrize(
    "metadata",
    [
        {"update_pending": True},
        {"interval_minutes": 15},
        {"last_report_date": "2026-12-11T09:00:00+00:00"},
    ],
)
def test_daily_credit_does_not_repeat_unverified_growth(
    enphase_consumption_at_100_kwh, metadata
):
    report, sensor = enphase_consumption_at_100_kwh
    coord = sensor._coord
    assert report(5, [90000, 11000], **metadata) == 101
    assert sensor.native_value == 101
    assert coord.energy.continuity_diagnostics("consumption") == {
        "published_kwh": 101,
        "source_wh": 101000,
        "gap_wh": 0,
        "reserved_wh": 1000,
        "remaining_credit_wh": None,
        "status": "awaiting_daily_report",
    }
    # An old report cannot re-establish evidence after an unverified increase.
    assert report(0, [90000, 10000]) == 101
    replay = coord.energy.continuity_diagnostics("consumption")
    assert replay["status"] == "awaiting_daily_report"
    assert replay["remaining_credit_wh"] is None
    assert report(10, [80000, 10000]) == 101
    assert report(15, [80000, 11000]) == 101
    assert report(20, [80000, 11200]) == 101.2


def test_daily_credit_crosses_prior_total(enphase_consumption_at_100_kwh):
    report, _ = enphase_consumption_at_100_kwh
    assert report(5, [89900, 10000]) == 100
    assert report(10, [89900, 10200]) == 100.2
    assert report(15, [90000, 10200]) == 100.2


@pytest.fixture
def enphase_corrected_consumption(enphase_consumption_at_100_kwh):
    report, sensor = enphase_consumption_at_100_kwh
    assert report(5, [41000, 10000]) == 100
    assert report(10, [41000, 11000]) == 101
    return report, sensor


@pytest.fixture
def restore_enphase_consumption(hass, coordinator_factory):
    async def restore(sensor):
        coord = coordinator_factory()
        restored = await _restore_energy_sensor(
            hass, coord, sensor.extra_restore_state_data, "consumption"
        )
        return partial(_consumption_report, coord, restored)

    return restore


async def test_daily_credit_uses_raw_reset_baseline(
    restore_enphase_consumption, enphase_corrected_consumption
):
    _, sensor = enphase_corrected_consumption
    report = await restore_enphase_consumption(sensor)
    assert report(15, [39500, 11000]) == 101
    assert report(20, [39500, 11100]) == 101.1


def test_unverified_credit_spans_midnight(enphase_consumption_at_100_kwh):
    report, _ = enphase_consumption_at_100_kwh
    assert report(5, [80000, 10000]) == 100
    assert report(0, [90000, 10000, 1000], day=12, update_pending=True) == 101
    assert report(5, [90000, 10000, 1100], day=12) == 101.1


async def test_pending_reset_keeps_last_confirmed_baseline(
    restore_enphase_consumption, enphase_consumption_at_100_kwh
):
    report, sensor = enphase_consumption_at_100_kwh
    assert report(5, [0, 1000]) == 100
    report = await restore_enphase_consumption(sensor)
    assert report(10, [0, 1000]) == 1


def test_usage_during_closed_day_revision(enphase_consumption_at_100_kwh):
    report, _ = enphase_consumption_at_100_kwh
    assert report(5, [80000, 10200]) == 100
    assert report(10, [80000, 10300]) == 100.1
    assert report(15, [90000, 10300]) == 100.3


def test_reallocated_days_do_not_raise_total(enphase_consumption_at_100_kwh):
    report, _ = enphase_consumption_at_100_kwh
    assert report(5, [89000, 11000]) == 100
    assert report(10, [90000, 10000]) == 100
    assert report(15, [90000, 10100]) == 100.1


def test_legacy_restore_does_not_recount_today(coordinator_factory):
    coord = coordinator_factory()
    sensor = EnphaseSiteEnergySensor(coord, "consumption", "consumption", "Consumption")
    sensor._restored_value = 100
    assert _consumption_report(coord, sensor, 0, [90000, 9000]) == 100
    assert _consumption_report(coord, sensor, 5, [90000, 9500]) == 100
    assert _consumption_report(coord, sensor, 10, [90000, 10000]) == 100
    assert _consumption_report(coord, sensor, 15, [90000, 10100]) == 100.1


async def test_unverified_increase_retains_reset_reference(
    enphase_consumption_at_100_kwh, restore_enphase_consumption
):
    report, sensor = enphase_consumption_at_100_kwh
    assert report(5, [210000, 10000], interval_minutes=15) == 220
    report = await restore_enphase_consumption(sensor)
    assert report(10, [80000, 10000]) == 90


def test_redistribution_over_midnight(enphase_consumption_at_100_kwh):
    report, _ = enphase_consumption_at_100_kwh
    assert report(0, [90000, 9800, 200], day=12) == 100
    assert report(5, [90000, 9800, 300], day=12) == 100.1


@pytest.mark.parametrize(
    ("closed_wh", "second_buckets_wh", "expected_second_kwh", "third_buckets_wh"),
    [
        (89000, [89800, 10200], 100, [89800, 10300]),
        (80000, [80000, 10200], 100, [80000, 10300]),
        (89000, [89000, 10300], 100.1, [90000, 10100]),
    ],
    ids=["history-recovery-only", "unchanged-report", "temporary-redistribution"],
)
def test_ambiguous_daily_increase(
    enphase_consumption_at_100_kwh,
    closed_wh,
    second_buckets_wh,
    expected_second_kwh,
    third_buckets_wh,
):
    report, _ = enphase_consumption_at_100_kwh
    assert report(5, [closed_wh, 10200]) == 100
    assert report(10, second_buckets_wh) == expected_second_kwh
    assert report(15, third_buckets_wh) == 100.1


def test_midnight_correction_credits_only_subsequent_growth(
    enphase_consumption_at_100_kwh,
):
    report, _ = enphase_consumption_at_100_kwh
    assert report(0, [80000, 10200, 50], day=12) == 100
    assert report(5, [80000, 10200, 150], day=12) == 100.1
    assert report(10, [90000, 10200, 150], day=12) == 100.35


@pytest.mark.parametrize(
    ("day", "history", "partial_history", "recovered"),
    [
        (13, [90000, 10000, 0], [90000, 10000, 0], [90000, 10000, 0]),
        (12, [90000, 10000], [90000, None], [90000, 10000]),
        (12, [90000, 10000], [89000, 11000], [89000, 11000]),
    ],
    ids=["multi-day-gap", "missing-yesterday", "closed-day-redistribution"],
)
def test_reserved_energy_survives_gap(
    enphase_consumption_at_100_kwh, day, history, partial_history, recovered
):
    report, _ = enphase_consumption_at_100_kwh
    assert report(0, [*history, 1000], day=day, update_pending=True) == 101
    assert report(5, [*partial_history, 0], day=day) == 101
    assert report(10, [*recovered, 1000], day=day) == 101
    assert report(15, [*recovered, 1100], day=day) == 101.1


@pytest.mark.parametrize(("restart", "expected"), [(False, 49.5), (True, 101)])
async def test_site_energy_existing_reset_thresholds(
    restore_enphase_consumption, enphase_corrected_consumption, restart, expected
):
    """Manager confirmation and offline reset inference retain distinct references."""
    report, sensor = enphase_corrected_consumption
    if restart:
        report = await restore_enphase_consumption(sensor)
    # 49.5 is below half the manager's accepted 100 but above half the
    # 52 raw reading saved on disk. Neither path should use the adjusted 101.
    assert report(15, [38500, 11000]) == 101
    assert report(20, [38500, 11000]) == expected


def test_midnight_does_not_recount_partial_recovery(enphase_consumption_at_100_kwh):
    report, _ = enphase_consumption_at_100_kwh
    assert report(5, [90000, 9000]) == 100
    assert report(0, [90000, 9800, 200], day=12) == 100
    assert report(5, [90000, 10000, 0], day=12) == 100
    assert report(10, [90000, 10000, 100], day=12) == 100.1


def test_partial_recovery_after_midnight(enphase_consumption_at_100_kwh):
    report, _ = enphase_consumption_at_100_kwh
    assert report(5, [90000, 9000]) == 100
    assert report(0, [90000, 9000, 0], day=12) == 100
    assert report(5, [90000, 9800, 200], day=12) == 100
    assert report(0, [90000, 9800, 200, 100], day=13) == 100.1


def test_unconfirmed_reservation_crosses_midnight(enphase_consumption_at_100_kwh):
    report, _ = enphase_consumption_at_100_kwh
    assert report(5, [90000, 11000], update_pending=True) == 101
    assert report(10, [90000, 10000]) == 101
    assert report(0, [90000, 10000, 1000], day=12) == 101
    assert report(5, [90000, 10000, 1200], day=12) == 101.2


def test_missing_day_does_not_erase_peak(enphase_consumption_at_100_kwh):
    report, _ = enphase_consumption_at_100_kwh
    assert report(0, [90000, None, 0], day=12) == 100
    assert report(5, [90000, 9800, 200], day=12) == 100
    assert report(10, [90000, 9800, 300], day=12) == 100.1


@dataclass
class _SolarRestore:
    coord: EnphaseCoordinator
    sensor: EnphaseSiteEnergySensor
    start: datetime


@dataclass
class _SolarHistory(_SolarRestore):
    query: Mock
    states: list[SimpleNamespace]


@pytest.fixture
def enphase_solar_restore(hass, coordinator_factory, monkeypatch):
    """Site upgrading from a legacy total with no saved daily counters."""
    from homeassistant.util import dt as dt_util

    coord = coordinator_factory()
    sensor = _prepare_energy_sensor(hass, coord, None, "solar_production")
    sensor.entity_id = "sensor.enphase_solar"
    sensor.async_get_last_sensor_data = AsyncMock(
        return_value=SimpleNamespace(native_value=38016.38)
    )
    start = datetime(2026, 12, 13, tzinfo=timezone(timedelta(hours=11)))
    monkeypatch.setattr(dt_util, "start_of_local_day", lambda: start)
    return _SolarRestore(coord, sensor, start)


@pytest.fixture
def enphase_legacy_solar(hass, enphase_solar_restore, monkeypatch):
    """Provide a controllable Recorder closing state."""
    from homeassistant.components import recorder
    from homeassistant.components.recorder import history

    site = enphase_solar_restore
    start = site.start
    sensor = site.sensor
    prior = SimpleNamespace(
        last_updated=start - timedelta(minutes=4),
        state="38016.38",
        attributes={"unit_of_measurement": "kWh"},
    )
    query = Mock(return_value={sensor.entity_id: [prior]})
    monkeypatch.setattr(history, "get_significant_states", query)
    read = AsyncMock(side_effect=lambda job: job())
    monkeypatch.setattr(
        recorder,
        "get_instance",
        lambda hass: SimpleNamespace(async_add_executor_job=read),
    )
    monkeypatch.setattr(
        hass.config, "components", hass.config.components | {"recorder"}
    )
    return _SolarHistory(
        site.coord, sensor, start, query, query.return_value[sensor.entity_id]
    )


def _solar_report(site, minute, today, day=13):
    return _site_daily_report(
        site.coord,
        site.sensor,
        minute,
        day,
        start_date=f"2026-12-{day-1}",
        production=[37999956, today],
    )


async def _assert_solar_hold(site, day=13):
    await site.sensor.async_added_to_hass()
    assert _solar_report(site, 0, 5504, day=day) == 38016.38
    assert _solar_report(site, 5, 5654, day=day) == 38016.38


@pytest.mark.parametrize("reset", [False, True])
async def test_enphase_upgrade_recorder_history(
    recorder_mock, hass, enphase_solar_restore, reset
):
    """Exercise the carried state and attribute-only rows in HA's actual database."""
    from pytest_homeassistant.components.recorder.common import (
        async_wait_recording_done,
    )

    site = enphase_solar_restore
    attrs = {"unit_of_measurement": "kWh"}
    hass.states.async_set(
        site.sensor.entity_id,
        "38016.38",
        attrs,
        timestamp=(site.start - timedelta(minutes=10)).timestamp(),
    )
    if reset:
        hass.states.async_set(
            site.sensor.entity_id,
            "38016.38",
            {**attrs, "last_reset_at": "2026-12-12"},
            timestamp=(site.start - timedelta(minutes=3)).timestamp(),
        )
    await async_wait_recording_done(hass)
    await site.sensor.async_added_to_hass()
    assert _solar_report(site, 0, 5504) == 38016.38
    assert _solar_report(site, 5, 5654) == (38016.38 if reset else 38016.53)


async def test_no_closing_state_keeps_hold(enphase_legacy_solar):
    site = enphase_legacy_solar
    site.states[0].last_updated = site.start
    await _assert_solar_hold(site)


async def test_same_day_conflict_before_matching_restart(enphase_legacy_solar):
    site = enphase_legacy_solar
    for minute, value in [(10, "38017.38"), (20, "38016.38")]:
        site.states.append(
            SimpleNamespace(
                last_updated=site.start + timedelta(minutes=minute),
                state=value,
                attributes={"unit_of_measurement": "kWh"},
            )
        )
    await _assert_solar_hold(site)


async def test_daily_report_replay_and_composition_change(hass, coordinator_factory):
    coord = coordinator_factory()
    sensor = await _restore_energy_sensor(hass, coord, None, "grid_import")
    for field in ("import", "import", "grid_home"):
        assert (
            _site_daily_report(coord, sensor, 0, 11, **{field: [90000, 10000]}) == 100
        )
        assert (
            coord.energy.continuity_diagnostics("grid_import")["status"] == "tracking"
        )


async def test_enphase_legacy_solar_correction_at_upgrade(hass, enphase_legacy_solar):
    """Only advance beyond verified previous-day totals, never backfill."""
    site = enphase_legacy_solar
    await site.sensor.async_added_to_hass()
    assert _solar_report(site, 0, 5504) == 38016.38
    assert _solar_report(site, 5, 5654) == 38016.53
    assert site.sensor.native_value == 38016.53
    assert site.coord.energy.continuity_diagnostics("solar_production") == {
        "published_kwh": 38016.53,
        "source_wh": 38005610,
        "reserved_wh": 0,
        "gap_wh": 10920,
        "remaining_credit_wh": 0,
        "status": "tracking",
    }
    entity_id = site.sensor.entity_id
    site.sensor = await _restore_energy_sensor(
        hass, site.coord, site.sensor.extra_restore_state_data, "solar_production"
    )
    assert _solar_report(site, 10, 5754) == 38016.63
    midnight = site.start.astimezone(timezone.utc)
    site.query.assert_called_once_with(
        hass,
        midnight - timedelta(minutes=5),
        None,
        [entity_id],
        significant_changes_only=False,
    )


@pytest.mark.parametrize(
    "state,unit,reset,minutes_before",
    [
        ("38015.38", "kWh", None, 3),
        ("38016.38", "Wh", None, 3),
        ("38016.38", "kWh", "2026-12-12", 3),
        ("38017.38", "kWh", None, 0),
        ("38017.38", "kWh", None, -120),
        ("unavailable", "kWh", None, 3),
    ],
)
async def test_legacy_closing_state_must_match(
    enphase_legacy_solar, state, unit, reset, minutes_before
):
    site = enphase_legacy_solar
    site.states.append(
        SimpleNamespace(
            last_updated=site.start - timedelta(minutes=minutes_before),
            state=state,
            attributes={"unit_of_measurement": unit, "last_reset_at": reset},
        )
    )
    await _assert_solar_hold(site)
    status = site.coord.energy.continuity_diagnostics("solar_production")
    assert status["status"] == "holding"
    assert status["remaining_credit_wh"] == 10770


@pytest.mark.parametrize("error", [None, RuntimeError("Recorder unavailable")])
async def test_missing_recorder_history_keeps_hold(enphase_legacy_solar, error):
    site = enphase_legacy_solar
    site.query.return_value = {}
    site.query.side_effect = error
    await _assert_solar_hold(site)


async def test_intervening_increase_invalidates_midnight_floor(enphase_legacy_solar):
    site = enphase_legacy_solar
    await site.sensor.async_added_to_hass()
    assert (
        _site_daily_report(
            site.coord,
            site.sensor,
            0,
            13,
            start_date="2026-12-12",
            production=[38010000, 7380],
            update_pending=True,
        )
        == 38017.38
    )
    assert _solar_report(site, 5, 5504) == 38017.38
    assert _solar_report(site, 10, 5654) == 38017.38


async def test_enphase_recorder_unavailable_at_restore(
    enphase_legacy_solar, monkeypatch
):
    from homeassistant.components import recorder

    monkeypatch.setattr(
        recorder, "get_instance", Mock(side_effect=KeyError("recorder"))
    )
    await _assert_solar_hold(enphase_legacy_solar)


async def test_legacy_history_only_applies_on_matching_day(enphase_legacy_solar):
    site = enphase_legacy_solar
    await _assert_solar_hold(site, day=12)


async def test_enphase_daily_updates_are_independent_of_property_reads(
    enphase_legacy_solar, monkeypatch
):
    site = enphase_legacy_solar
    monkeypatch.setattr(site.sensor, "async_write_ha_state", Mock())
    site.sensor._handle_coordinator_update()
    site.sensor.async_write_ha_state.assert_not_called()
    await site.sensor.async_added_to_hass()
    for minute, today, before, after in [
        (0, 5504, 38016.38, 38016.38),
        (5, 5654, 38016.38, 38016.53),
    ]:
        site.coord.energy.site_energy, _ = site.coord.energy._aggregate_site_energy(
            _site_daily_payload(
                minute, 13, start_date="2026-12-12", production=[37999956, today]
            )
        )
        assert site.sensor.native_value == before
        assert (
            site.coord.energy.continuity_diagnostics("solar_production")["status"]
            == "awaiting_daily_report"
        )
        site.sensor._handle_coordinator_update()
        assert site.sensor.native_value == after
        assert (
            site.coord.energy.continuity_diagnostics("solar_production")["status"]
            == "tracking"
        )


async def test_enphase_daily_reset_keeps_processing_pending_reports(
    hass, coordinator_factory
):
    coord = coordinator_factory()
    sensor = await _restore_energy_sensor(hass, coord, None, "consumption")
    assert _consumption_report(coord, sensor, 0, [90000, 10000]) == 100
    for value in (1000, 1100):
        coord.energy.site_energy = {
            "consumption": {
                "value_kwh": value / 1000,
                "last_reset_at": "2026-12-11T09:05:00Z",
            }
        }
        sensor._process_daily_report()
        assert sensor.native_value == value / 1000


async def test_enphase_continuity_before_first_publication(hass, coordinator_factory):
    coord = coordinator_factory()
    await _restore_energy_sensor(hass, coord, None, "consumption")
    coord.energy.site_energy, _ = coord.energy._aggregate_site_energy(
        _site_daily_payload(0, 11, consumption=[90000, 10000])
    )
    assert coord.energy.continuity_diagnostics("consumption") is None


async def test_continuity_does_not_change_publication(hass, coordinator_factory):
    coord = coordinator_factory()
    key = "consumption"
    coord.energy.site_energy, _ = coord.energy._aggregate_site_energy(
        _site_daily_payload(0, 11, consumption=[90000, 10000])
    )
    first = coord._build_integration_snapshot({})
    sensor = await _restore_energy_sensor(hass, coord, None, key)
    assert sensor.native_value == 100
    assert coord.energy.continuity_diagnostics(key)["status"] == "tracking"
    assert (
        coord._build_integration_snapshot({}).features.site_energy
        is first.features.site_energy
    )
    coord.energy.site_energy = {}
    assert coord.energy.continuity_diagnostics(key) is None
    coord.energy.site_energy, _ = coord.energy._aggregate_site_energy(
        _site_daily_payload(0, 11, consumption=[90000, 10000])
    )
    remove = coord.energy.register_continuity_reader(key, Mock(return_value=None))
    remove_replacement = coord.energy.register_continuity_reader(
        key, Mock(return_value={"published_kwh": 100})
    )
    remove()
    assert coord.energy.continuity_diagnostics(key) == {"published_kwh": 100}
    remove_replacement()
    assert coord.energy.continuity_diagnostics(key) is None


@pytest.mark.parametrize("checkpoint", [True, False])
async def test_pending_report_shows_current_gap(hass, coordinator_factory, checkpoint):
    coord = coordinator_factory()
    sensor = await _restore_energy_sensor(hass, coord, None, "consumption")
    if checkpoint:
        assert _consumption_report(coord, sensor, 0, [90000, 10000]) == 100
    else:
        sensor._restored_value = 100
    assert (
        _consumption_report(coord, sensor, 5, [80000, 10000], update_pending=True)
        == 100
    )
    assert coord.energy.continuity_diagnostics("consumption") == {
        "published_kwh": 100,
        "source_wh": 90000,
        "gap_wh": 10000,
        "reserved_wh": 0 if checkpoint else None,
        "remaining_credit_wh": None,
        "status": "awaiting_daily_report",
    }


async def test_grid_export_gap_includes_source_below_migration_offset(
    hass, coordinator_factory
):
    """A 20 to 15 kWh revision remains 5 kWh even with a 16 kWh offset."""
    coord = coordinator_factory()
    sensor = await _restore_energy_sensor(hass, coord, None, "grid_export")
    sensor._restored_value = 4.0
    for minute, previous_battery in [(0, 16000), (5, 11000)]:
        assert (
            _site_daily_report(
                coord,
                sensor,
                minute,
                11,
                solar_grid=[3000, 1000],
                battery_grid=[previous_battery, 0],
            )
            == 4.0
        )
    status = coord.energy.continuity_diagnostics("grid_export")
    assert status["source_wh"] == 15000
    assert status["gap_wh"] == 5000


async def test_directional_gap_holds_verified_group_across_restart(
    coordinator_factory, directional_battery_payload, monkeypatch, caplog
):
    from custom_components.enphase_ev.sensor_site_energy import (
        EnphaseDirectionalBatteryEnergySensor,
    )

    now = datetime.fromtimestamp(1_700_000_001, timezone.utc)
    monkeypatch.setattr(energy_mod.dt_util, "utcnow", lambda: now)
    client = SimpleNamespace(
        lifetime_energy=AsyncMock(return_value=directional_battery_payload)
    )
    store = AsyncMock()
    store.async_load.return_value = None

    power_store = AsyncMock()
    power_store.async_load.side_effect = OSError()

    def sensors(*, power=False):
        coord = coordinator_factory(serials=[], client=client)
        coord.last_update_success = True
        coord.energy = EnergyManager(
            client_provider=lambda: client,
            site_id="site",
            logger=logging.getLogger(__name__),
            directional_battery_store=store,
            directional_battery_power_enabled=power,
            directional_battery_power_store=power_store if power else None,
        )
        return coord.energy, [
            EnphaseDirectionalBatteryEnergySensor(coord, key)
            for key in DIRECTIONAL_BATTERY_ENERGY_FIELDS
        ]

    manager, group = sensors()
    assert all(s.available and s.native_value is None for s in group)
    await manager._async_refresh_site_energy(force=True)
    values = [s.native_value for s in group]
    assert values == [2.952, 1.07, 2.2, 0.0]
    verified = now.isoformat()
    assert all(s.extra_state_attributes["last_verified_utc"] == verified for s in group)
    store.async_load.return_value = store.async_save.call_args.args[0]
    restored_manager, restored_group = sensors()
    cooling_manager, cooling_group = sensors()
    cooling_manager.restore_site_energy_cooldown(
        energy_mod.ReadCooldown(time.monotonic() + 60, 1)
    )
    await cooling_manager._async_refresh_site_energy(force=True)
    assert [s.native_value for s in cooling_group] == values
    assert cooling_group[0].extra_state_attributes["directional_battery_issue"] == {
        "reason": "service_backoff"
    }
    client.lifetime_energy.return_value = {"consumption": [123]}
    await restored_manager._async_refresh_site_energy(force=True)
    assert "consumption" in restored_manager.site_energy
    assert restored_manager.directional_battery_energy_issue == {
        "reason": "invalid_report_date"
    }
    client.lifetime_energy.return_value = dict(
        directional_battery_payload,
        last_report_date=(now - timedelta(hours=1)).timestamp(),
    )
    await restored_manager._async_refresh_site_energy(force=True)
    assert restored_manager.directional_battery_energy_issue == {
        "reason": "stale_report"
    }
    client.lifetime_energy.return_value = {"last_report_date": "invalid"}
    await restored_manager._async_refresh_site_energy(force=True)
    assert restored_manager.directional_battery_energy_issue == {
        "reason": "invalid_report_date"
    }
    restored_group[0]._restored_value = values[0]
    restored_group[0]._verified_at = (now - timedelta(minutes=5)).isoformat()
    assert [s.native_value for s in restored_group] == values
    for sensor in restored_group:
        assert sensor.extra_state_attributes["using_stale"]
        assert sensor.extra_state_attributes["last_verified_utc"] == verified

    now += timedelta(minutes=5)
    client.lifetime_energy.return_value = dict(
        directional_battery_payload,
        last_report_date=now.timestamp(),
        grid_battery=[None, None, 202],
    )
    newer = (now + timedelta(minutes=1)).isoformat()
    restored_group[0]._verified_at = newer
    assert restored_group[0].extra_state_attributes["last_verified_utc"] == newer
    restored_group[1]._restored_value = 10
    assert restored_group[1].native_value == 10
    await restored_manager._async_refresh_site_energy(force=True)
    assert restored_group[1].native_value == 10
    held = restored_group[1].extra_state_attributes
    assert held["using_stale"]
    assert held["last_verified_utc"] == verified
    for restart in (False, True):
        if restart:
            manager, group = sensors(power=True)
        await manager._async_refresh_site_energy(force=True)
        if restart:
            assert (
                manager.site_energy_meta["directional_battery_issue"]["reason"]
                == "power_checkpoint_unavailable"
            )
            assert "Unable to load directional battery power checkpoint" in caplog.text
        assert all(s.available for s in group)
        assert [s.native_value for s in group] == values
        for sensor in group:
            attrs = sensor.extra_state_attributes
            assert "using_stale" not in attrs
            assert attrs["last_verified_utc"] == now.isoformat()
        assert manager.directional_battery_energy_issue == {
            "reason": "missing_directional_data",
            "field": "grid_battery",
            "day": "2023-11-13",
        }
        if not restart:
            client.lifetime_energy.side_effect = TimeoutError()
            await manager._async_refresh_site_energy(force=True)
            client.lifetime_energy.side_effect = None
            assert group[0].extra_state_attributes["directional_battery_issue"] == {
                "reason": "request_error"
            }
    now += timedelta(minutes=5)
    client.lifetime_energy.return_value = dict(
        directional_battery_payload,
        last_report_date=now.timestamp(),
        grid_battery=[None, 2750, 302],
        charge=[None, 3510, 622],
    )
    await manager._async_refresh_site_energy(force=True)
    assert [s.native_value for s in group] == [3.052, *values[1:]]
    for sensor in group:
        attrs = sensor.extra_state_attributes
        assert "using_stale" not in attrs and "directional_battery_issue" not in attrs
        assert attrs["last_verified_utc"] == now.isoformat()


async def test_energy_registration_retries_failed_marker(caplog):
    store = AsyncMock()
    store.async_load.return_value = None
    store.async_save.side_effect = [OSError(), None]
    battery = DirectionalBatteryEnergy(float, store, enabled=True)
    await battery.async_load(prepare_energy_registration=True)
    assert not battery.energy_registration_ready
    await battery.async_load(prepare_energy_registration=True)
    assert battery.energy_registration_ready
    store.async_save.assert_awaited_with({"awaiting_first_total": True})
    assert (
        caplog.messages.count("Unable to prepare directional battery energy history")
        == 1
    )


async def test_disabled_directional_history_skips_load():
    store = AsyncMock()
    battery = DirectionalBatteryEnergy(float, store, enabled=False)
    assert await battery.async_load() is None
    store.async_load.assert_not_awaited()


async def test_daily_tracking_survives_backfill_restart_and_midnight(
    coordinator_factory, directional_battery_payload
):
    store = AsyncMock()
    store.async_load.return_value = None
    start = datetime(2023, 11, 12, tzinfo=timezone.utc).date()
    source = datetime.fromtimestamp(1_700_000_001, timezone.utc)
    coerce = coordinator_factory().energy._coerce_lifetime_bucket
    battery = DirectionalBatteryEnergy(coerce, store, enabled=True)
    await battery.async_load()
    payload = dict(directional_battery_payload, grid_battery=[None, None, 202])
    assert battery.totals(payload, start, source)["grid_battery"] == (202, 1)
    assert await battery.async_save()
    store.async_load.return_value = store.async_save.await_args.args[0]
    battery = DirectionalBatteryEnergy(coerce, store, enabled=True)
    await battery.async_load()
    today = dict(
        grid_battery=222,
        solar_battery=340,
        battery_home=920,
        battery_grid=20,
        charge=562,
        discharge=940,
    )
    repaired = {
        key: [*directional_battery_payload[key][:2], wh] for key, wh in today.items()
    }
    source += timedelta(minutes=5)
    totals = battery.totals(repaired, start, source)
    assert {k: v[0] for k, v in totals.items()} == {
        k: today[k] for k in DIRECTIONAL_BATTERY_ENERGY_FIELDS.values()
    }
    tomorrow = {}
    for key, values in repaired.items():
        delta = 20 if key in ("charge", "discharge") else 10
        tomorrow[key] = [*values[:2], values[-1] + delta, delta]
    totals = battery.totals(tomorrow, start, source + timedelta(days=1))
    assert {k: v[0] for k, v in totals.items()} == {
        k: today[k] + 20 for k in DIRECTIONAL_BATTERY_ENERGY_FIELDS.values()
    }


def test_daily_tracking_rejects_overflow(coordinator_factory):
    battery = coordinator_factory().energy._directional_battery
    source = datetime.fromtimestamp(1_700_000_001, timezone.utc)
    start = source.date()
    today = {
        key: [1e308 if key in ("charge", "grid_battery") else 0]
        for key in (*DIRECTIONAL_BATTERY_ENERGY_FIELDS.values(), "charge", "discharge")
    }
    assert battery.totals(today, start, source)
    tomorrow = {key: [None, *values] for key, values in today.items()}
    assert not battery.totals(tomorrow, start, source + timedelta(days=1))


def test_daily_tracking_keeps_pair_budget_after_rollover(coordinator_factory):
    battery = coordinator_factory().energy._directional_battery
    source = datetime(2023, 11, 14, 10, tzinfo=timezone.utc)
    start = source.date() - timedelta(days=1)
    payload = {
        "grid_battery": [None, 1.6],
        "charge": [50, 1.6],
        **dict.fromkeys(
            ("solar_battery", "battery_home", "battery_grid", "discharge"), [0, 0]
        ),
    }
    assert battery.totals(payload, start, source)["grid_battery"][0] == 2
    tomorrow = {key: [*values, 0] for key, values in payload.items()}
    tomorrow["grid_battery"][-1] = 1.7
    tomorrow["solar_battery"][-1] = 1.2
    tomorrow["charge"][-1] = 2.9
    source += timedelta(days=1)
    published = battery.totals(tomorrow, start, source)
    assert published["grid_battery"][0] == 3
    assert published["solar_battery"][0] == 1
    tomorrow["grid_battery"][-1] = 2.7
    tomorrow["solar_battery"][-1] = 0.2
    assert battery.totals(tomorrow, start, source + timedelta(minutes=5)) == published
