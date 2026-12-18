"""Replay constructed daily lifetime reports at source precision."""

import asyncio
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.helpers.storage import Store

from custom_components.enphase_ev import coordinator as coord_mod
from custom_components.enphase_ev import energy as energy_mod
from custom_components.enphase_ev.directional_battery_energy import (
    DirectionalBatteryEnergy,
    DirectionalBatteryPairReference,
    DirectionalBatteryPowerReadings,
    DirectionalBatteryRecovery,
    directional_battery_store,
)
from custom_components.enphase_ev.directional_battery_power import (
    DIRECTIONAL_BATTERY_POWER_FIELDS,
    DirectionalBatteryPower,
)
from custom_components.enphase_ev.energy import EnergyManager
from custom_components.enphase_ev.sensor_site_energy import (
    EnphaseDirectionalBatteryPowerSensor,
)

_START = datetime(2026, 9, 5, 12, tzinfo=UTC)
_SOURCE = (_START.date(), "UTC")
_FIELDS = tuple(DIRECTIONAL_BATTERY_POWER_FIELDS.values())


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("reported_at", None),
        ("reported_at", (_START + timedelta(seconds=1)).isoformat()),
        ("reported_at", (_START - timedelta(minutes=30)).isoformat()),
        ("interval", None),
        ("window_seconds", True),
        ("window_seconds", 1),
        ("window_seconds", float("inf")),
        ("watts", None),
        ("watts", {"grid_battery": 600}),
        ("watts", dict.fromkeys(_FIELDS, True)),
        ("watts", dict.fromkeys(_FIELDS, -1)),
        ("watts", dict.fromkeys(_FIELDS, 10**400)),
    ],
)
def test_power_restore_requires_a_fresh_complete_group(monkeypatch, field, value):
    monkeypatch.setattr(energy_mod.dt_util, "utcnow", lambda: _START)
    reading = {"window_seconds": 300, "watts": dict.fromkeys(_FIELDS, 600)}
    saved = {"reported_at": _START.isoformat(), "interval": reading, "average": reading}
    assert DirectionalBatteryPowerReadings.from_dict(saved, _START) is not None
    if field in saved:
        saved[field] = value
    else:
        saved["average"] = {**reading, field: value}
    assert DirectionalBatteryPowerReadings.from_dict(saved, _START) is None


@pytest.mark.parametrize("offset", [60, 61])
def test_power_restore_accepts_confirmed_extremes_within_source_skew(
    monkeypatch, offset
):
    monkeypatch.setattr(energy_mod.dt_util, "utcnow", lambda: _START)
    reported_at = _START + timedelta(seconds=offset)
    reading = {"window_seconds": 300, "watts": dict.fromkeys(_FIELDS, 1_200_000)}
    saved = {
        "reported_at": reported_at.isoformat(),
        "interval": reading,
        "average": reading,
    }
    restored = DirectionalBatteryPowerReadings.from_dict(saved, reported_at)
    if offset == 60:
        assert restored is not None
        assert restored.as_dict() == saved
    else:
        assert restored is None


@pytest.fixture
def replay():
    manager = EnergyManager.__new__(EnergyManager)
    default_power = DirectionalBatteryPower(300)

    def report(
        seconds,
        grid=1000,
        solar=2000,
        home=3000,
        export=4000,
        *,
        charge=None,
        discharge=None,
        delay=0,
        rollover=False,
        overrides=None,
        startup=None,
        power=default_power,
        restart_baseline=None,
    ):
        """Supply the raw partial bucket and exact lifetime direction sums."""
        values = (grid, solar, home, export)
        payload = {field: [value] for field, value in zip(_FIELDS, values, strict=True)}
        payload.update(
            charge=[grid + solar if charge is None else charge],
            discharge=[home + export if discharge is None else discharge],
        )
        closed_wh = 5000 if rollover else 0
        if rollover:
            payload = {
                field: [closed_wh if field in _FIELDS else 2 * closed_wh, *buckets]
                for field, buckets in payload.items()
            }
        if overrides:
            payload.update(overrides)
        timestamp = _START + timedelta(seconds=seconds)
        power.observe(
            payload,
            timestamp,
            timestamp + timedelta(seconds=delay),
            {
                field: (closed_wh + value, 2 if rollover else 1)
                for field, value in zip(_FIELDS, values, strict=True)
            },
            manager._coerce_lifetime_bucket,
            source=_SOURCE,
            startup=startup,
            restart_baseline=restart_baseline,
        )
        power.publish(timestamp + timedelta(seconds=delay))
        return power

    return report


@pytest.mark.parametrize("recovery_missing", [True, False])
def test_restored_reading_bridges_missing_raw_checkpoint_inputs(
    replay, recovery_missing
):
    replay(0)
    previous = replay(300, grid=1050)
    saved = previous.recovery_checkpoint(_START + timedelta(seconds=300))
    readings = previous.snapshot.readings
    baseline = previous.display_baseline
    assert saved is not None and readings is not None and baseline is not None
    charge = saved.pairs["charge"]
    partial = replace(
        charge, wh={key: value for key, value in charge.wh.items() if key != "charge"}
    )
    saved = replace(saved, pairs={**saved.pairs, "charge": partial})
    power = DirectionalBatteryPower(300)
    power.restore_readings(readings)

    replay(
        600,
        grid=1100,
        startup=None if recovery_missing else saved,
        power=power,
        restart_baseline=baseline,
    )
    assert power.interval is None
    assert power.snapshot.restored_readings == readings
    replay(900, grid=1150, power=power)
    assert power.interval.watts["grid_battery"] == 600
    assert power.snapshot.restored_readings is None


def test_source_window_baseline_fractional_wh_and_confirmed_zero(replay):
    power = replay(0, overrides={"charge": [3000, None]})
    assert power.interval is power.average is None
    assert replay(180, grid=1000.2).interval is None
    power = replay(300, grid=1050, solar=2000.4, home=3010, export=4000.1)
    assert power.interval.watts == dict(zip(_FIELDS, (600, 5, 120, 1), strict=True))
    assert power.interval.window_seconds == 300
    assert power.average == power.interval
    assert replay(300, grid=1050, solar=2000.4, home=3010, export=4000.1).interval == (
        power.interval
    )
    power = replay(600, grid=1050, solar=2000.4, home=3010, export=4000.1)
    assert power.interval.watts == dict.fromkeys(_FIELDS, 0)
    assert power.average.watts["grid_battery"] == 300


def test_subwatt_movement_rounds_to_zero_in_both_modes(replay):
    replay(0)
    power = replay(300, grid=1000.02)
    assert power.interval.watts["grid_battery"] == 0
    assert power.average.watts["grid_battery"] == 0


@pytest.mark.parametrize(
    ("delta_wh", "seconds", "expected"), [(1, 480, 8), (0.125, 300, 2)]
)
def test_single_window_smoothing_rounds_from_raw_watt_hours(
    replay, delta_wh, seconds, expected
):
    replay(0)
    power = replay(seconds, grid=1000 + delta_wh)
    assert power.interval.watts["grid_battery"] == expected
    assert power.average == power.interval


def test_published_power_readings_are_read_only(replay):
    replay(0)
    power = replay(300, grid=1050)
    with pytest.raises(FrozenInstanceError):
        power.snapshot.qualified = False
    for reading in (power.interval, power.average):
        with pytest.raises(TypeError):
            reading.watts["grid_battery"] = 0
    recovery = power.recovery_checkpoint(_START + timedelta(minutes=5))
    with pytest.raises(TypeError):
        recovery.pairs["charge"].wh["grid_battery"] = 0


def test_entity_starts_without_value_or_source_attributes(coordinator_factory):
    entity = EnphaseDirectionalBatteryPowerSensor(
        coordinator_factory(), "battery_power_from_grid"
    )
    assert not entity.available
    assert entity.native_value is None
    assert entity.extra_state_attributes == {}


async def test_replacement_runtime_waits_for_retired_checkpoint_write(
    hass, monkeypatch, replay
):
    first_store = directional_battery_store(hass, "checkpoint-test", for_power=True)
    next_store = directional_battery_store(hass, "checkpoint-test", for_power=True)
    first, replacement = (
        DirectionalBatteryEnergy(float, None, enabled=True, power_store=store)
        for store in (first_store, next_store)
    )
    write_started = asyncio.Event()
    release_write = asyncio.Event()
    replacement_reading = asyncio.Event()
    write = Store._async_write_data
    load = next_store.async_load

    async def hold_marker(target, data):
        if target is first_store:
            write_started.set()
            await release_write.wait()
        await write(target, data)

    async def observe_replacement_read():
        replacement_reading.set()
        return await load()

    monkeypatch.setattr(Store, "_async_write_data", hold_marker)
    monkeypatch.setattr(next_store, "async_load", observe_replacement_read)
    first_task = asyncio.create_task(first.async_load(prepare_power_registration=True))
    await asyncio.wait_for(write_started.wait(), timeout=5)
    first_task.cancel()
    replacement_task = asyncio.create_task(
        replacement.async_load(prepare_power_registration=True)
    )
    try:
        await asyncio.sleep(0)
        assert not replacement_reading.is_set()
    finally:
        release_write.set()
        with pytest.raises(asyncio.CancelledError):
            await first_task
        await replacement_task

    assert replacement.power_registration_ready
    replay(0)
    power = replay(300, grid=1050)
    checkpoint = power.recovery_checkpoint(_START + timedelta(minutes=5))
    assert await replacement.async_save_power(checkpoint)
    record = await next_store.async_load()
    assert record["pairs"]["charge"]["wh"]["grid_battery"] == 1050


async def test_superseded_power_checkpoint_load_skips_cloud_request(
    coordinator_factory, monkeypatch
):
    monkeypatch.setattr(coord_mod, "DEFAULT_DIRECTIONAL_BATTERY_POWER_ENABLED", True)
    read = AsyncMock()
    manager = coordinator_factory(client=SimpleNamespace(lifetime_energy=read)).energy

    async def load_superseded_checkpoint(**_kwargs):
        manager._invalidate_site_energy_cache()

    monkeypatch.setattr(
        manager._directional_battery, "async_load", load_superseded_checkpoint
    )
    await manager._async_refresh_site_energy(force=True)

    read.assert_not_awaited()
    assert manager.site_energy_fetch_diagnostics["last_outcome"] == "superseded"


def test_replay_recorded_partial_day_window(replay):
    # The sanitized reports' current-day buckets, 303 source seconds apart.
    replay(0, grid=199, solar=320, home=3375, export=0, discharge=3376)
    power = replay(303, grid=202, solar=320, home=3375, export=0, discharge=3376)
    assert power.interval.window_seconds == 303
    assert power.interval.watts == dict(zip(_FIELDS, (36, 0, 0, 0), strict=True))
    assert power.average == power.interval


async def test_power_reseeds_after_revision_without_rebasing_lifetime_energy(
    coordinator_factory, monkeypatch
):
    monkeypatch.setattr(coord_mod, "DEFAULT_DIRECTIONAL_BATTERY_POWER_ENABLED", True)
    now = _START
    monkeypatch.setattr(energy_mod.dt_util, "utcnow", lambda: now)
    read = AsyncMock()
    manager = coordinator_factory(client=SimpleNamespace(lifetime_energy=read)).energy
    power = manager.directional_battery_power

    async def refresh(seconds, grid_in, home, grid_out, discharge):
        nonlocal now
        now = _START + timedelta(seconds=seconds)
        read.return_value = {
            "start_date": _START.date().isoformat(),
            "last_report_date": now.timestamp(),
            "grid_battery": [grid_in],
            "solar_battery": [100],
            "battery_home": [home],
            "battery_grid": [grid_out],
            "charge": [grid_in + 100],
            "discharge": [discharge],
        }
        await manager._async_refresh_site_energy(force=True)

    await refresh(0, 1000, 100, 0, 101)
    await refresh(300, 1005, 110, 2, 112)
    assert power.interval.watts["battery_grid"] == 24
    previous = power.snapshot
    assert manager.site_energy["battery_energy_to_grid"].value_kwh == 0.002

    await refresh(607, 1008, 142, 0, 143)
    assert power.snapshot == previous
    assert manager.site_energy["battery_energy_to_grid"].value_kwh == 0.002
    await refresh(895, 1009, 178, 0, 179)
    assert power.snapshot == previous

    await refresh(1255, 1010, 217, 1, 218)
    assert manager.site_energy["battery_energy_to_grid"].value_kwh == 0.002
    assert power.interval is not None
    assert power.interval.window_seconds == 648
    assert power.interval.watts == dict(zip(_FIELDS, (11, 0, 417, 6), strict=True))
    assert power.average == power.interval


async def test_verified_all_zero_correction_keeps_previous_power(
    coordinator_factory, monkeypatch
):
    monkeypatch.setattr(coord_mod, "DEFAULT_DIRECTIONAL_BATTERY_POWER_ENABLED", True)
    now = _START
    monkeypatch.setattr(energy_mod.dt_util, "utcnow", lambda: now)
    read = AsyncMock()
    manager = coordinator_factory(client=SimpleNamespace(lifetime_energy=read)).energy
    power = manager.directional_battery_power

    for grid in (100, 150, 0):
        read.return_value = {
            "start_date": now.date().isoformat(),
            "last_report_date": now.timestamp(),
            "grid_battery": [grid],
            "charge": [grid],
            **dict.fromkeys(
                ("solar_battery", "battery_home", "battery_grid", "discharge"), [0]
            ),
        }
        await manager._async_refresh_site_energy(force=True)
        now += timedelta(minutes=5)
    assert power.interval.watts["grid_battery"] == 600
    assert power.interval.reported_at == _START + timedelta(minutes=5)


async def test_unconfirmed_reallocation_cannot_raise_the_power_floor(
    coordinator_factory, monkeypatch
):
    monkeypatch.setattr(coord_mod, "DEFAULT_DIRECTIONAL_BATTERY_POWER_ENABLED", True)
    now = _START
    monkeypatch.setattr(energy_mod.dt_util, "utcnow", lambda: now)
    read = AsyncMock()
    manager = coordinator_factory(client=SimpleNamespace(lifetime_energy=read)).energy
    power = manager.directional_battery_power
    for seconds, grid, solar, export, expected_solar, expected_power in (
        (0, 1000, 0, 0, 0.0, None),
        (300, 1000, 0, 0, 0.0, 0),
        (600, 990, 10, False, 0.0, None),
        (900, 990, 20, 0, 0.01, None),
        (1200, 990, 30, 0, 0.02, 120),
    ):
        now = _START + timedelta(seconds=seconds)
        read.return_value = {
            "start_date": _START.date().isoformat(),
            "last_report_date": now.timestamp(),
            "grid_battery": [grid],
            "solar_battery": [solar],
            "battery_home": [0],
            "battery_grid": [export],
            "charge": [grid + solar],
            "discharge": [0],
        }
        await manager._async_refresh_site_energy(force=True)
        assert manager.site_energy["battery_energy_from_grid"].value_kwh == 1.0
        assert (
            manager.site_energy["battery_energy_from_solar"].value_kwh == expected_solar
        )
        if expected_power is None:
            assert power.interval is None
        else:
            assert power.interval.watts["solar_battery"] == expected_power


@pytest.mark.parametrize(
    "outcome", ["power_failure", "power_superseded", "energy_superseded"]
)
async def test_interrupted_lifetime_save_breaks_the_power_window(
    coordinator_factory, monkeypatch, outcome
):
    monkeypatch.setattr(coord_mod, "DEFAULT_DIRECTIONAL_BATTERY_POWER_ENABLED", True)
    now = _START
    monkeypatch.setattr(energy_mod.dt_util, "utcnow", lambda: now)
    read = AsyncMock()
    manager = coordinator_factory(client=SimpleNamespace(lifetime_energy=read)).energy

    async def save_history(*_checkpoint, **_options):
        if now == _START + timedelta(minutes=15):
            if outcome.endswith("_superseded"):
                manager._invalidate_site_energy_cache()
                return True
            return False
        return True

    monkeypatch.setattr(
        manager._directional_battery,
        "async_save" if outcome == "energy_superseded" else "async_save_power",
        save_history,
    )
    power = manager.directional_battery_power

    async def refresh(grid):
        nonlocal now
        now += timedelta(minutes=5)
        read.return_value = {
            "start_date": now.date().isoformat(),
            "last_report_date": now.timestamp(),
            "grid_battery": [grid],
            "solar_battery": [0],
            "battery_home": [0],
            "battery_grid": [0],
            "charge": [grid],
            "discharge": [0],
        }
        await manager._async_refresh_site_energy(force=True)

    await refresh(1000)
    await refresh(1050)
    assert power.interval.watts["grid_battery"] == 600

    await refresh(1100)
    assert power.interval is power.average is None

    await refresh(1150)
    assert power.interval is power.average is None
    await refresh(1200)
    assert power.interval.watts["grid_battery"] == 600
    assert power.average == power.interval


@pytest.mark.parametrize(
    ("save_result", "power_enabled"),
    [("success", True), ("failure", True), ("cancel", True), ("cancel", False)],
)
async def test_power_publication_waits_for_storage_ack(
    coordinator_factory, monkeypatch, save_result, power_enabled
):
    monkeypatch.setattr(
        coord_mod, "DEFAULT_DIRECTIONAL_BATTERY_POWER_ENABLED", power_enabled
    )
    now = _START
    monkeypatch.setattr(energy_mod.dt_util, "utcnow", lambda: now)
    read = AsyncMock()
    manager = coordinator_factory(client=SimpleNamespace(lifetime_energy=read)).energy
    power = manager.directional_battery_power
    saving = asyncio.Event()
    finish_save = asyncio.Event()
    storage_recovered = False

    async def save_history(*_checkpoint, **_options):
        if now == _START:
            return True
        saving.set()
        await finish_save.wait()
        return save_result != "failure" or storage_recovered

    monkeypatch.setattr(
        manager._directional_battery,
        "async_save_power" if power_enabled else "async_save",
        save_history,
    )

    def payload(grid):
        return {
            "start_date": now.date().isoformat(),
            "last_report_date": now.timestamp(),
            "grid_battery": [grid],
            "solar_battery": [0],
            "battery_home": [0],
            "battery_grid": [0],
            "charge": [grid],
            "discharge": [0],
        }

    read.return_value = payload(1000)
    await manager._async_refresh_site_energy(force=True)
    now += timedelta(minutes=5)
    read.return_value = payload(1050)
    refresh = asyncio.create_task(manager._async_refresh_site_energy(force=True))
    await asyncio.wait_for(saving.wait(), timeout=5)
    if power_enabled:
        assert power.interval is power.average is None
        assert not power.qualified
    else:
        assert power is None
    if save_result == "cancel":
        refresh.cancel()
        with pytest.raises(asyncio.CancelledError):
            await refresh
    else:
        finish_save.set()
        await refresh
    if not power_enabled:
        return
    if save_result == "success":
        assert power.interval.watts["grid_battery"] == 600
        assert power.qualified
    else:
        assert power.interval is power.average is None
        assert not power.qualified
    if save_result == "failure":
        assert power.snapshot.checkpoint_blocked
        saving.clear()
        finish_save.clear()
        storage_recovered = True
        now += timedelta(minutes=5)
        read.return_value = payload(1100)
        refresh = asyncio.create_task(manager._async_refresh_site_energy(force=True))
        try:
            await asyncio.wait_for(saving.wait(), timeout=5)
            assert power.snapshot.checkpoint_blocked
        finally:
            finish_save.set()
            await refresh
        assert not power.snapshot.checkpoint_blocked


def test_smoothing_uses_elapsed_time_and_interpolates_left_edge(replay):
    replay(0)
    replay(300, grid=1050)
    power = replay(1200, grid=1080)
    assert power.interval.watts["grid_battery"] == 120
    assert power.average.window_seconds == 900
    assert power.average.watts["grid_battery"] == 120
    power = replay(1500, grid=1110)
    # Last 900 s contains 20 Wh of the prior 900 s and all 30 Wh of the last 300 s.
    assert power.interval.watts["grid_battery"] == 360
    assert power.average.watts["grid_battery"] == 200


@pytest.mark.parametrize(
    "bad_report",
    [
        {"grid": 1100, "charge": 3050},  # Clock advances before the direct tally.
        {"home": 3050, "discharge": 7000},  # Direct counter is unchanged.
        {"discharge": 7001},  # No confirmed zero while the direct counter moves.
        {"overrides": {"charge": None}},
        {"overrides": {"charge": []}},
        {"overrides": {"charge": [True]}},
        {"overrides": {"charge": [None]}},
    ],
)
def test_bad_window_invalidates_all_directions_and_recovery_reseeds(replay, bad_report):
    replay(0)
    assert replay(300).interval is not None
    power = replay(600, **bad_report)
    assert power.interval is power.average is None
    assert replay(900, grid=1150).interval is None
    assert replay(1200, grid=1200).interval.watts["grid_battery"] == 600


def test_revision_does_not_hide_inconsistent_delta_in_the_other_pair(replay):
    replay(0)
    assert replay(300, grid=1050).interval.watts["grid_battery"] == 600
    power = replay(600, grid=1048, solar=2002, home=3050, discharge=7000)
    assert power.interval is power.average is None


def test_revision_does_not_hide_unconfirmed_extreme_in_other_pair(replay):
    replay(0, home=1_000_000)
    assert replay(300, grid=1050, home=1_000_000).interval.watts["grid_battery"] == 600
    power = replay(600, grid=0, home=1_100_000)
    assert power.interval is power.average is None


@pytest.mark.parametrize("reallocated", [False, True])
def test_same_pair_revision_distinguishes_reallocation_from_spike(replay, reallocated):
    solar = 10_000 if reallocated else 2_000
    replay(0, solar=solar)
    previous = replay(300, grid=1050, solar=solar).snapshot
    assert previous.interval.watts["grid_battery"] == 600
    power = replay(600, grid=11_050, solar=0 if reallocated else 1999)
    if reallocated:
        assert power.snapshot == previous
    else:
        assert power.interval is power.average is None


@pytest.mark.parametrize("recovering", [False, True])
def test_revision_does_not_hide_same_pair_direct_counter_spike(replay, recovering):
    solar = 1_000_000
    replay(0, solar=solar)
    previous = replay(300, grid=1050, solar=solar).snapshot
    assert previous.interval.watts["grid_battery"] == 600
    seconds = 600
    if recovering:
        assert replay(seconds, grid=0, solar=solar).snapshot == previous
        seconds += 300
    power = replay(seconds, grid=1049, solar=solar, charge=1_041_050)
    assert power.interval is power.average is None


def test_reallocation_does_not_hide_an_unmatched_direct_change(replay):
    replay(0, grid=3_000_000, solar=0)
    assert replay(300, grid=3_000_050, solar=0).interval.watts["grid_battery"] == 600
    power = replay(600, grid=50, solar=3_000_000, charge=3_100_050)
    assert power.interval is power.average is None


@pytest.mark.parametrize(
    ("solar", "charge"), [(2050, 3049), (2002, 3049), (2001, 3051)]
)
def test_revision_requires_agreement_on_positive_counter_advances(
    replay, solar, charge
):
    replay(0)
    assert replay(300, grid=1050).interval.watts["grid_battery"] == 600
    power = replay(600, grid=1049, solar=solar, charge=charge)
    assert power.interval is power.average is None


def test_short_reports_check_the_full_window_during_revision_recovery(replay):
    replay(0)
    previous = replay(300, grid=1050).snapshot
    assert previous.interval.watts["grid_battery"] == 600
    assert replay(600, grid=0).snapshot == previous
    assert replay(750, grid=0, home=3025, discharge=7000).snapshot == previous
    assert replay(900, grid=0, home=3050, discharge=7000).interval is None


def test_advancing_direct_counter_revision_seeds_new_window(replay):
    replay(0)
    previous = replay(300).snapshot
    assert previous.interval is not None
    power = replay(600, charge=2999)
    assert power.snapshot == previous
    assert replay(600, charge=2999).snapshot == previous
    power = replay(900, grid=1050)
    assert power.interval.watts["grid_battery"] == 600
    assert power.average == power.interval


@pytest.mark.parametrize("solar", [0, 2000])
@pytest.mark.parametrize("lowered_grid", [0, 50])
def test_pair_counter_drop_keeps_last_reading_until_fresh_window(
    replay, solar, lowered_grid
):
    replay(0, solar=solar)
    previous = replay(300, grid=1050, solar=solar).snapshot
    assert previous.interval.watts["grid_battery"] == 600

    for seconds, grid in ((600, lowered_grid), (900, lowered_grid), (1200, 750)):
        power = replay(seconds, grid=grid, solar=solar)
        assert power.snapshot == previous

    power = replay(1500, grid=1050, solar=solar)
    assert power.snapshot == previous
    power = replay(1800, grid=1100, solar=solar)
    assert power.interval.watts["grid_battery"] == 600
    assert power.average == power.interval


def test_pair_counter_drop_clears_at_site_day_rollover(replay):
    replay(0)
    assert replay(300, grid=50).interval is None
    assert replay(600, grid=10, rollover=True).interval is None
    assert replay(900, grid=60, rollover=True).interval.watts["grid_battery"] == 600


def test_return_to_trusted_floor_keeps_old_watts_during_reseed(replay):
    replay(0, grid=10_000)
    previous = replay(300, grid=10_050).snapshot
    assert previous.interval.watts["grid_battery"] == 600
    assert replay(600, grid=0).snapshot == previous
    assert replay(900, grid=10_050).snapshot == previous
    power = replay(1200, grid=10_075)
    assert power.interval.watts["grid_battery"] == 300
    assert power.interval.reported_at == _START + timedelta(seconds=1200)


def test_reallocation_at_trusted_floor_keeps_old_watts(replay):
    replay(0, grid=10_000)
    previous = replay(300, grid=10_050).snapshot
    assert previous.interval.watts["grid_battery"] == 600
    assert replay(600, grid=0).snapshot == previous
    assert replay(900, grid=50, solar=12_000).snapshot == previous


def test_return_to_saved_direct_counter_floor_keeps_old_watts(replay):
    replay(0)
    previous = replay(300, grid=1050).snapshot
    assert previous.interval.watts["grid_battery"] == 600
    power = replay(600, grid=0)
    assert power.snapshot == previous
    recovery = power.recovery_checkpoint(_START + timedelta(seconds=600))
    power._recovery_references["charge"] = replace(
        recovery.pairs["charge"],
        wh={"grid_battery": 1050, "solar_battery": 2000},
        aggregate_floor_wh=3050,
    )
    assert replay(900, grid=1050, charge=3050).snapshot == previous


def test_direct_counter_lag_after_floor_recovery_clears_old_watts(replay):
    replay(0)
    previous = replay(300, grid=1050).snapshot
    assert previous.interval.watts["grid_battery"] == 600
    assert replay(600, grid=0).snapshot == previous
    power = replay(900, grid=1050, solar=2050, charge=3050)
    assert power.interval is power.average is None


@pytest.mark.parametrize("first_new_day_wh", [10, 200_000])
async def test_confirming_closed_revision_at_rollover_checks_new_day(
    coordinator_factory, monkeypatch, first_new_day_wh
):
    monkeypatch.setattr(coord_mod, "DEFAULT_DIRECTIONAL_BATTERY_POWER_ENABLED", True)
    first = _START.replace(hour=23, minute=50)
    now = first
    monkeypatch.setattr(energy_mod.dt_util, "utcnow", lambda: now)
    read = AsyncMock()
    manager = coordinator_factory(client=SimpleNamespace(lifetime_energy=read)).energy
    energy_store, power_store = AsyncMock(), AsyncMock()
    energy_store.async_load.return_value = power_store.async_load.return_value = None
    manager._directional_battery._store = energy_store
    manager._directional_battery._power_store = power_store
    manager._directional_battery._loaded = (
        manager._directional_battery._power_loaded
    ) = False
    power = manager.directional_battery_power

    async def refresh(minutes, grid):
        nonlocal now
        now = first + timedelta(minutes=minutes)
        quiet = [0] * len(grid)
        read.return_value = {
            "start_date": (first.date() - timedelta(days=1)).isoformat(),
            "last_report_date": now.timestamp(),
            "grid_battery": grid,
            "charge": grid,
            **dict.fromkeys(
                ("solar_battery", "battery_home", "battery_grid", "discharge"), quiet
            ),
        }
        await manager._async_refresh_site_energy(force=True)

    await refresh(0, [500, 1000])
    await refresh(5, [500, 1050])
    previous = power.snapshot
    assert previous.interval.watts["grid_battery"] == 600
    await refresh(10, [450, 1050, first_new_day_wh])
    if first_new_day_wh == 200_000:
        assert power.interval is power.average is None
        return
    assert power.snapshot == previous
    await refresh(15, [450, 1050, 35])
    assert power.snapshot == previous
    await refresh(20, [450, 1050, 60])
    assert power.interval.watts["grid_battery"] == 300
    assert power.interval.reported_at == now


def test_repeated_counter_revisions_do_not_extend_power_freshness(replay):
    replay(0)
    previous = replay(300, grid=1050).snapshot
    assert previous.interval.watts["grid_battery"] == 600
    assert replay(600, grid=1048).snapshot == previous
    assert replay(2099, grid=1046).snapshot == previous
    assert replay(2100, grid=1044).interval is None
    assert replay(2400, grid=1042).average is None


def test_pair_recovery_waits_for_both_directions(replay):
    replay(0, grid=1050)
    previous = replay(300, grid=1050).snapshot
    assert previous.interval is not None
    for seconds, grid, solar in (
        (600, 0, 2000),
        (900, 800, 1800),
        (1200, 1100, 1950),
        (1500, 1100, 2000),
    ):
        power = replay(seconds, grid=grid, solar=solar)
        assert power.snapshot == previous
    power = replay(1800, grid=1100, solar=2050)
    assert power.interval.watts["solar_battery"] == 600
    assert power.average == power.interval


def test_two_counter_pair_dropouts_recover_independently(replay):
    replay(0)
    previous = replay(300).snapshot
    assert previous.interval is not None
    for seconds, grid, home in (
        (600, 0, 0),
        (900, 1000, 0),
        (1200, 1500, 500),
        (1500, 1000, 3000),
        (1800, 1500, 3000),
    ):
        power = replay(seconds, grid=grid, home=home)
        assert power.snapshot == previous
    power = replay(2100, grid=1550, home=3000)
    assert power.interval.watts["grid_battery"] == 600
    assert power.average == power.interval


def test_staggered_directional_and_direct_reductions_are_held(replay):
    replay(0, grid=2000, solar=3000)
    previous = replay(300, grid=2000, solar=3000).snapshot
    assert previous.interval is not None
    for seconds, grid, charge in (
        (600, 1800, 5000),
        (900, 1800, 4800),
        (1200, 2000, 5000),
    ):
        power = replay(seconds, grid=grid, solar=3000, charge=charge)
        assert power.snapshot == previous
    assert replay(1500, grid=2050, solar=3000).interval.watts["grid_battery"] == 600


@pytest.mark.parametrize("linger", [False, True])
@pytest.mark.parametrize("outlier", [11050, 111050])
def test_rejected_outlier_cannot_pin_the_dropout_guard(replay, linger, outlier):
    replay(0)
    assert replay(300, grid=1050).interval.watts["grid_battery"] == 600
    assert replay(600, grid=outlier).interval is None
    seconds = 900
    previous = None
    if linger:
        previous = replay(seconds, grid=outlier + 50).interval
        assert previous.watts["grid_battery"] == 600
        seconds += 300
    assert replay(seconds, grid=1100).interval == previous
    assert replay(seconds + 300, grid=1150).interval.watts["grid_battery"] == 600


def test_implausible_recovery_preserves_restart_watermark(replay):
    startup_wh = {
        "charge": 3050,
        "grid_battery": 1050,
        "solar_battery": 2000,
    }
    saved_at = _START - timedelta(minutes=5)
    startup = DirectionalBatteryRecovery(
        _SOURCE,
        saved_at,
        1,
        {"charge": DirectionalBatteryPairReference(saved_at, startup_wh)},
    )
    assert replay(0, grid=0, startup=startup).interval is None
    power = replay(300, grid=111050)
    assert power.interval is None
    checkpoint = power.recovery_checkpoint(_START + timedelta(seconds=300))
    assert checkpoint.pairs["charge"].wh["grid_battery"] == 1050
    assert replay(600, grid=850).interval is None
    assert replay(900, grid=900).interval is None
    assert replay(1200, grid=1050).interval is None
    assert replay(1500, grid=1100).interval.watts["grid_battery"] == 600


def test_implausible_startup_report_does_not_poison_recovery_reference(replay):
    saved_at = _START - timedelta(minutes=5)
    startup = DirectionalBatteryRecovery(
        _SOURCE,
        saved_at,
        1,
        {
            "charge": DirectionalBatteryPairReference(
                saved_at, {"charge": 3050, "grid_battery": 1050, "solar_battery": 2000}
            )
        },
    )
    power = replay(0, grid=111050, startup=startup)
    assert power.interval is None
    assert power.recovery_checkpoint(_START).pairs["charge"].wh["grid_battery"] == 1050
    assert replay(300, grid=1100).interval is None
    assert replay(600, grid=1150).interval.watts["grid_battery"] == 600


@pytest.mark.parametrize("grid", [1050, 1100])
def test_legacy_report_at_saved_clock_waits_for_advancing_source(replay, grid):
    startup = DirectionalBatteryRecovery(
        _SOURCE,
        _START,
        1,
        {
            "charge": DirectionalBatteryPairReference(
                _START, {"grid_battery": 1050, "solar_battery": 2000}
            )
        },
    )
    assert replay(0, grid=grid, startup=startup).interval is None
    assert replay(300, grid=1150).interval is None
    assert replay(600, grid=1200).interval.watts["grid_battery"] == 600


def test_rejected_outlier_in_other_pair_cannot_pin_the_dropout_guard(replay):
    replay(0)
    previous = replay(300).snapshot
    assert previous.interval is not None
    assert replay(600, grid=0).snapshot == previous
    assert replay(900, grid=750, home=200000).interval is None
    assert replay(1200).interval is None
    assert replay(1500, grid=1050).interval.watts["grid_battery"] == 600


def test_lagging_direct_counter_cannot_age_a_rejected_directional_jump(replay):
    replay(0, grid=1050, solar=250000)
    assert replay(300, grid=11050, solar=250000, charge=251050).interval is None
    assert replay(600, grid=11050, solar=250000).interval is None
    assert replay(900, grid=1100, solar=250000).interval is None
    assert replay(1200, grid=1150, solar=250000).interval.watts["grid_battery"] == 600


@pytest.mark.parametrize("grid", [1049, 1050])
def test_leading_direct_counter_cannot_age_a_rejected_directional_jump(replay, grid):
    replay(0, grid=1050, solar=250000)
    assert replay(300, grid=grid, solar=250000, charge=261050).interval is None
    assert replay(600, grid=11050, solar=250000).interval is None
    assert replay(900, grid=1100, solar=250000).interval is None
    assert replay(1200, grid=1150, solar=250000).interval.watts["grid_battery"] == 600


@pytest.mark.parametrize("earlier_spike", [False, True])
def test_routing_revision_cannot_approve_a_spike_in_its_pair(replay, earlier_spike):
    replay(0, grid=1050)
    revision_at = 300
    if earlier_spike:
        assert replay(revision_at, grid=11050).interval is None
        revision_at += 300
    assert replay(revision_at, grid=11050, solar=1999).interval is None
    power = replay(revision_at + 300, grid=11100, solar=1999)
    previous = power.snapshot
    assert previous.interval.watts["grid_battery"] == 600
    assert replay(revision_at + 600, grid=1100, solar=1999).snapshot == previous
    power = replay(revision_at + 900, grid=1150, solar=1999)
    assert power.interval.watts["grid_battery"] == 600


def test_recovery_guard_tracks_trusted_subminimum_reports(replay):
    replay(0)
    previous = replay(300, grid=1050).snapshot
    assert previous.interval.watts["grid_battery"] == 600
    assert replay(450, grid=1150).snapshot == previous
    assert replay(600, grid=1100).snapshot == previous
    assert replay(900, grid=1150).snapshot == previous
    assert replay(1200, grid=1200).interval.watts["grid_battery"] == 600


def test_recovery_uses_at_least_the_minimum_power_window(replay):
    replay(0, grid=1050)
    assert replay(1, grid=1350).interval is None
    previous = replay(300, grid=1350).snapshot
    assert previous.interval.watts["grid_battery"] == 3600
    assert replay(600, grid=1075).snapshot == previous
    assert replay(900, grid=1350).snapshot == previous
    assert replay(1200, grid=1400).interval.watts["grid_battery"] == 600


def test_staggered_discharge_drop_during_charge_recovery(replay):
    replay(0, grid=1050)
    previous = replay(300, grid=1050).snapshot
    assert previous.interval is not None
    for seconds, grid, home, discharge in (
        (600, 0, 2900, 7000),
        (900, 0, 2900, 6900),
        (1200, 1050, 2900, 6900),
        (1500, 1050, 3000, 7000),
    ):
        assert (
            replay(seconds, grid=grid, home=home, discharge=discharge).snapshot
            == previous
        )
    assert replay(1800, grid=1050, home=3050).interval.watts["battery_home"] == 600


def test_dropout_recovery_compares_paired_and_direct_deltas(replay):
    replay(0, grid=1050)
    assert replay(300, grid=0).interval is None
    assert replay(600, grid=1200, charge=3300).interval is None
    assert replay(900, grid=1050).interval is None
    assert replay(1200, grid=1100).interval.watts["grid_battery"] == 600


@pytest.mark.parametrize(
    "history_kind",
    [
        "legacy",
        "corrupt_checkpoint",
        "invalid_signature_size",
        "invalid_signature_count",
        "invalid_observations",
        "too_many_observations",
        "invalid_observation_signature",
        "invalid_cumulative_signature",
        "invalid_pair",
        "invalid_aggregate_floor",
        "future_pair_clock",
        "numeric_clock",
        "bad_clock",
        "future_clock",
        "naive_clock",
        "power",
        "embedded_checkpoint",
        "closed_revision",
        "revision_during_reload",
        "routing_revision",
        "known_hold",
        "hold_clock",
        "outlier_clock",
        "invalid_report",
        "invalid_before_reload",
        "invalid_after_reload",
        "invalid_after_legacy_reload",
        "invalid_origin_after_reload",
        "missing_start_across_reloads",
        "blank_start_across_reloads",
        "unpadded_start_across_reloads",
        "legacy_at_saved_clock",
        "origin_shift",
        "regressed_origin",
        "conflicting_start_cursor",
        "invalid_boolean_origin",
    ],
)
async def test_reload_during_dropout_uses_saved_same_day_counters(
    coordinator_factory, monkeypatch, history_kind
):
    monkeypatch.setattr(coord_mod, "DEFAULT_DIRECTIONAL_BATTERY_POWER_ENABLED", True)
    now = _START
    monkeypatch.setattr(energy_mod.dt_util, "utcnow", lambda: now)
    read = AsyncMock()
    saved = {}
    embedded_checkpoint = None

    async def load_history():
        return saved or None

    async def save_history(history):
        nonlocal saved
        if "power" in history:
            assert history["power"] == embedded_checkpoint
        saved = history

    saved_power = None

    async def load_power():
        return saved_power

    async def save_power(checkpoint):
        nonlocal saved_power
        saved_power = checkpoint

    def new_manager():
        manager = coordinator_factory(
            client=SimpleNamespace(lifetime_energy=read)
        ).energy
        manager._directional_battery._store = SimpleNamespace(
            async_load=load_history, async_save=save_history
        )
        manager._directional_battery._loaded = False
        manager._directional_battery._power_store = SimpleNamespace(
            async_load=load_power, async_save=save_power
        )
        manager._directional_battery._power_loaded = False
        return manager

    manager = new_manager()
    closed_grid = 500

    async def refresh(
        seconds,
        grid,
        *,
        solar=2000,
        charge=None,
        receipt_seconds=None,
        source_start="known",
        grid_export=0,
    ):
        nonlocal now
        reported_at = _START + timedelta(seconds=seconds)
        now = (
            reported_at
            if receipt_seconds is None
            else _START + timedelta(seconds=receipt_seconds)
        )
        start_day = _START.date() - timedelta(days=1)
        payload = {
            "start_date": {
                "known": start_day.isoformat(),
                "other": (_START.date() - timedelta(days=2)).isoformat(),
                "shifted": _START.date().isoformat(),
                "missing": None,
                "blank": "",
                "unpadded": f"{start_day.year}-{start_day.month}-{start_day.day}",
            }[source_start],
            "last_report_date": reported_at.timestamp(),
            "grid_battery": [closed_grid, grid],
            "solar_battery": [0, solar],
            "battery_home": [0, 0],
            "battery_grid": [0, grid_export],
            "charge": [closed_grid, grid + solar if charge is None else charge],
            "discharge": [0, 0],
        }
        if source_start == "shifted" and reported_at.date() == _START.date():
            payload = {
                key: value[-1:] if isinstance(value, list) else value
                for key, value in payload.items()
            }
        read.return_value = payload
        await manager._async_refresh_site_energy(force=True)
        return manager.directional_battery_power.interval

    assert await refresh(0, 1000) is None
    previous = await refresh(300, 1050)
    assert previous.watts["grid_battery"] == 600
    if history_kind in ("closed_revision", "regressed_origin"):
        closed_grid = 450
        assert await refresh(600, 1100) == previous
        assert await refresh(900, 1250) == previous
        assert (await refresh(1200, 1300)).watts["grid_battery"] == 600
        assert manager.site_energy["battery_energy_from_grid"].value_kwh == 1.75
        assert saved["totals"]["grid_battery"] == 1750
    elif history_kind in (
        "legacy",
        "invalid_after_legacy_reload",
        "legacy_at_saved_clock",
    ):
        saved_power = None
    elif history_kind == "embedded_checkpoint":
        embedded_checkpoint = saved_power
        del embedded_checkpoint["closed_signature_size"]
        del embedded_checkpoint["observed_signatures"]
        del embedded_checkpoint["cumulative_signature"]
        saved["power"] = embedded_checkpoint
        saved_power = None
    elif history_kind == "corrupt_checkpoint":
        del saved_power["pairs"]["charge"]["wh"]["grid_battery"]
    elif history_kind == "invalid_signature_size":
        saved_power["closed_signature_size"] = "2"
    elif history_kind == "invalid_signature_count":
        saved_power["closed_signature_size"] = saved_power["size"] + 1
    elif history_kind == "invalid_observations":
        saved_power["observed_signatures"] = "invalid"
    elif history_kind == "too_many_observations":
        saved_power["observed_signatures"] *= 301
    elif history_kind == "invalid_observation_signature":
        saved_power["observed_signatures"] = ["invalid"]
    elif history_kind == "invalid_cumulative_signature":
        saved_power["cumulative_signature"] = "invalid"
    elif history_kind == "invalid_pair":
        saved_power["pairs"]["charge"] = []
    elif history_kind == "invalid_aggregate_floor":
        saved_power["pairs"]["charge"].update(held=True, aggregate_floor_wh=-1)
    elif history_kind == "future_pair_clock":
        saved_power["pairs"]["charge"]["reported_at"] = (
            _START + timedelta(minutes=10)
        ).isoformat()
    elif history_kind == "numeric_clock":
        saved_power["reported_at"] = 1e300
    elif history_kind == "bad_clock":
        saved_power["reported_at"] = "1e300"
    elif history_kind == "future_clock":
        saved_power["reported_at"] = "9999-12-31T08:00:00+00:00"
    elif history_kind == "naive_clock":
        saved_power["reported_at"] = "2026-09-05T12:05:00"
    elif history_kind in ("known_hold", "hold_clock", "origin_shift"):
        assert await refresh(600, 0) == previous
        assert await refresh(900, 0) == previous
        assert await refresh(1200, 0) == previous
    elif history_kind == "outlier_clock":
        assert await refresh(600, 11050) is None
        assert (await refresh(900, 11100)).watts["grid_battery"] == 600

    if history_kind in (
        "invalid_report",
        "invalid_before_reload",
        "invalid_after_reload",
        "invalid_after_legacy_reload",
        "invalid_origin_after_reload",
        "missing_start_across_reloads",
        "blank_start_across_reloads",
        "unpadded_start_across_reloads",
    ):
        if history_kind not in ("invalid_report", "invalid_before_reload"):
            manager = new_manager()
        assert (
            await refresh(
                600,
                1050,
                charge=13050,
                source_start={
                    "invalid_origin_after_reload": "other",
                    "missing_start_across_reloads": "missing",
                    "blank_start_across_reloads": "blank",
                    "unpadded_start_across_reloads": "unpadded",
                }.get(history_kind, "known"),
            )
            is None
        )
        if history_kind in (
            "missing_start_across_reloads",
            "blank_start_across_reloads",
            "unpadded_start_across_reloads",
        ):
            manager = new_manager()
        else:
            assert await refresh(600, 1050) is None
        if history_kind == "invalid_after_legacy_reload":
            assert saved_power["closed_signature"] is None
        if history_kind in ("invalid_before_reload", "invalid_after_legacy_reload"):
            manager = new_manager()
        assert await refresh(900, 11050) is None
        assert await refresh(1200, 1100) is None
        assert (await refresh(1500, 1150)).watts["grid_battery"] == 600
        return

    manager = new_manager()
    if history_kind == "invalid_boolean_origin":
        assert (
            await refresh(1200, 1050, source_start="shifted", grid_export=False) is None
        )
        manager = new_manager()
        assert (
            await refresh(900, 1050, receipt_seconds=1201, source_start="shifted")
            is None
        )
        assert (
            await refresh(1200, 1100, receipt_seconds=1202, source_start="shifted")
            is None
        )
        assert await refresh(1500, 1150, source_start="shifted") is None
        assert (await refresh(1800, 1200, source_start="shifted")).watts[
            "grid_battery"
        ] == 600
        return
    if history_kind == "conflicting_start_cursor":
        assert await refresh(1200, 1050, source_start="other") is None
        manager = new_manager()
        assert await refresh(900, 1050, receipt_seconds=1201) is None
        assert await refresh(1200, 1100, receipt_seconds=1202) is None
        assert await refresh(1500, 1150) is None
        assert (await refresh(1800, 1200)).watts["grid_battery"] == 600
        return
    if history_kind == "origin_shift":
        assert await refresh(86400, 10, source_start="missing") is None
        assert await refresh(86700, 10, source_start="shifted") is None
        assert saved_power["start"] == _START.date().isoformat()
        assert (await refresh(87000, 60, source_start="shifted")).watts[
            "grid_battery"
        ] == 600
        return
    if history_kind == "regressed_origin":
        assert (
            await refresh(900, 10, receipt_seconds=1201, source_start="shifted") is None
        )
        assert (
            await refresh(1100, 60, receipt_seconds=1202, source_start="shifted")
            is None
        )
        assert await refresh(1500, 100, source_start="shifted") is None
        assert (await refresh(1800, 150, source_start="shifted")).watts[
            "grid_battery"
        ] == 600
        return
    if history_kind == "legacy_at_saved_clock":
        assert await refresh(300, 1075) is None
        assert await refresh(600, 1100) is None
        assert (await refresh(900, 1150)).watts["grid_battery"] == 600
        return
    if history_kind == "outlier_clock":
        assert await refresh(1200, 11150) is None
        assert await refresh(1500, 1100) is None
        assert (await refresh(1800, 1150)).watts["grid_battery"] == 600
        return
    if history_kind == "hold_clock":
        assert await refresh(1500, 0) is None
        assert await refresh(1800, 11050) is None
        assert (await refresh(2100, 11100)).watts["grid_battery"] == 600
        return
    if history_kind == "known_hold":
        assert await refresh(1500, 950, solar=2100) is None
        assert await refresh(1800, 950, solar=2150) is None
        assert await refresh(2100, 1050, solar=2150) is None
        assert (await refresh(2400, 1100, solar=2150)).watts["grid_battery"] == 600
        return
    if history_kind == "routing_revision":
        assert await refresh(600, 950, solar=2100) is None
        assert (await refresh(900, 950, solar=2150)).watts["solar_battery"] == 600
        return
    latest_clock = 1200 if history_kind == "closed_revision" else 300
    assert await refresh(150, 1000, receipt_seconds=latest_clock + 1) is None
    if history_kind in ("power", "embedded_checkpoint", "legacy"):
        grid = 1050 if history_kind == "legacy" else 1000
        assert await refresh(300, grid, receipt_seconds=latest_clock + 2) is None
    if history_kind == "revision_during_reload":
        closed_grid = 450
        assert await refresh(600, 1100) is None
        assert await refresh(900, 1150) is None
        assert (await refresh(1200, 1200)).watts["grid_battery"] == 600
        return
    if history_kind == "closed_revision":
        # This clock is newer than the cumulative baseline and older than the
        # last power checkpoint. It must not lower the restart guard.
        assert await refresh(1050, 850, receipt_seconds=latest_clock + 2) is None
        assert saved_power["pairs"]["charge"]["wh"]["grid_battery"] == 1300
    recovery = 1300 if history_kind == "closed_revision" else 1050
    for seconds, grid in (
        (1500, 0),
        (1800, 750),
        (2100, 1000),
        (2400, recovery),
    ):
        assert await refresh(seconds, grid) is None
    assert (await refresh(2700, recovery + 50)).watts["grid_battery"] == 600
    if history_kind == "embedded_checkpoint":
        assert "power" not in saved
        assert saved_power["observed_signatures"]


@pytest.mark.parametrize(
    "source",
    [
        "changed",
        "regressed",
        "unconfirmed_peak",
        "malformed_peak",
        "balanced_peak",
        "same_clock_conflict",
        "same_clock_closed_change",
        "missing_closed_coverage",
        "closed_revision_with_outlier",
        "legacy_balanced_peak",
        "legacy_power_off_peak",
        "legacy_unreadable_peak",
    ],
)
async def test_closed_day_revision_waits_for_confirmation_then_seeds_power(
    coordinator_factory, monkeypatch, source
):
    monkeypatch.setattr(coord_mod, "DEFAULT_DIRECTIONAL_BATTERY_POWER_ENABLED", True)
    now = _START
    monkeypatch.setattr(energy_mod.dt_util, "utcnow", lambda: now)
    read = AsyncMock()
    legacy = source.startswith("legacy_")
    balanced = legacy or source in ("balanced_peak", "same_clock_closed_change")
    energy_store, power_store = AsyncMock(), AsyncMock()
    energy_store.async_load.return_value = power_store.async_load.return_value = None

    def new_manager(*, with_power=True):
        manager = coordinator_factory(
            client=SimpleNamespace(lifetime_energy=read)
        ).energy
        if legacy:
            manager._directional_battery._store = energy_store
            manager._directional_battery._loaded = False
            if with_power:
                manager._directional_battery._power_store = power_store
                manager._directional_battery._power_loaded = False
            else:
                manager.directional_battery_power = None
        return manager

    manager = new_manager()
    power = manager.directional_battery_power

    async def refresh(
        seconds,
        closed_grid,
        active_grid,
        *,
        receipt_seconds=None,
        valid_for_power=True,
        partial_charge_adjustment=0.0,
        omit_closed=False,
    ):
        nonlocal now
        reported_at = _START + timedelta(seconds=seconds)
        now = (
            reported_at
            if receipt_seconds is None
            else _START + timedelta(seconds=receipt_seconds)
        )
        closed = [closed_grid, 500 - closed_grid] if balanced else [closed_grid]
        historical_solar = [100] + [0] * (len(closed) - 1)
        historical_idle = [0] * len(closed)
        read.return_value = {
            "start_date": (_START.date() - timedelta(days=len(closed))).isoformat(),
            "last_report_date": reported_at.timestamp(),
            "grid_battery": [*closed, active_grid],
            "solar_battery": [*historical_solar, 200],
            "battery_home": [*historical_idle, 0],
            "battery_grid": [*historical_idle, 0 if valid_for_power else False],
            "charge": [
                *(
                    grid + solar
                    for grid, solar in zip(closed, historical_solar, strict=True)
                ),
                active_grid + 200 + partial_charge_adjustment,
            ],
            "discharge": [*historical_idle, 0],
        }
        if omit_closed:
            for field in (*_FIELDS, "charge", "discharge"):
                read.return_value[field][:-1] = [None] * len(closed)
        await manager._async_refresh_site_energy(force=True)

    await refresh(0, 500, 1000)
    await refresh(300, 500, 1050)
    assert power.interval.watts["grid_battery"] == 600
    previous = power.snapshot
    if source == "same_clock_closed_change":
        await refresh(300, 400, 1050)
        assert power.interval is power.average is None
        await refresh(600, 400, 1100)
        await refresh(900, 400, 1150)
        assert power.interval is power.average is None
        await refresh(1200, 400, 1200)
        assert power.interval.watts["grid_battery"] == 600
        return
    if source == "closed_revision_with_outlier":
        await refresh(600, 450, 200000)
        assert power.interval is power.average is None
        return
    if legacy:
        history = energy_store.async_save.await_args.args[0]
        history.pop("closed_signature")
        history.pop("first_covered_bucket")
        energy_store.async_load.return_value = history
        power_store.async_load.return_value = power_store.async_save.await_args.args[0]
        if source == "legacy_unreadable_peak":
            power_store.async_load.side_effect = [
                OSError,
                power_store.async_load.return_value,
            ]
        manager = new_manager(with_power=source != "legacy_power_off_peak")
        power = manager.directional_battery_power
    if balanced or source in ("unconfirmed_peak", "malformed_peak"):
        await refresh(600, 400, 1150, valid_for_power=source == "unconfirmed_peak")
        if source == "unconfirmed_peak":
            assert power.snapshot == previous
        else:
            assert power is None or power.interval is power.average is None
        assert manager.site_energy["battery_energy_from_grid"].value_kwh == (
            1.65 if balanced else 1.55
        )
        assert (
            manager._directional_battery.cumulative_power_floor().untrusted_pairs
            == {
                "charge",
                "discharge",
            }
        )
        if source == "legacy_power_off_peak":
            energy_store.async_load.return_value = (
                energy_store.async_save.await_args.args[0]
            )
            manager = new_manager()
            power = manager.directional_battery_power
        confirmed_grid = 400 if source == "unconfirmed_peak" else 500
        await refresh(900, confirmed_grid, 1100)
        if source == "unconfirmed_peak":
            assert power.snapshot == previous
        else:
            assert power.interval is power.average is None
        await refresh(1200, confirmed_grid, 1120)
        assert power.interval.watts["grid_battery"] == 240
        return
    if source == "regressed":
        now = _START + timedelta(minutes=20)
        read.return_value = {"last_report_date": now.timestamp()}
        await manager._async_refresh_site_energy(force=True)
        assert power.interval is power.average is None
        await refresh(900, 400, 1100, receipt_seconds=1201)
        for seconds, grid in ((1500, 1150), (1800, 1200)):
            await refresh(seconds, 400, grid)
            assert power.interval is power.average is None
        await refresh(2100, 400, 1250)
        assert power.interval.watts["grid_battery"] == 600
        return
    if source in ("same_clock_conflict", "missing_closed_coverage"):
        await refresh(600, 450, 1100)
        assert power.snapshot == previous
        if source == "same_clock_conflict":
            await refresh(600, 450, 1100, partial_charge_adjustment=0.1)
        else:
            await refresh(900, 450, 1100, omit_closed=True)
            assert power.interval is power.average is None
            assert manager.site_energy_meta["directional_battery_issue"] == {
                "reason": "lost_coverage",
                "day": "2026-09-04",
            }
            assert manager.site_energy_meta["directional_battery_confirmation_pending"]
            await refresh(1200, 450, 1150, omit_closed=True)
            assert (
                "directional_battery_confirmation_pending"
                not in manager.site_energy_meta
            )
            assert power.interval is None
            await refresh(1500, 450, 1200, omit_closed=True)
            assert power.interval.watts["grid_battery"] == 600
            assert manager.site_energy["battery_energy_from_grid"].value_kwh == 1.65
            await refresh(1800, 450, 1250)
            assert manager.site_energy["battery_energy_from_grid"].value_kwh == 1.7
            return
        assert power.interval is power.average is None
        return
    for seconds, closed in ((600, 450), (600, 450), (900, 400), (1200, 400)):
        await refresh(seconds, closed, 1100)
        assert power.snapshot == previous
        assert manager.site_energy["battery_energy_from_grid"].value_kwh == 1.55

    await refresh(1500, 400, 1150)
    assert power.interval.watts["grid_battery"] == 600
    assert power.average == power.interval
    assert manager.site_energy["battery_energy_from_grid"].value_kwh == 1.55


@pytest.mark.parametrize("bad_time", [150, 300])
def test_regressed_report_or_same_timestamp_correction(replay, bad_time):
    replay(0)
    replay(300, grid=1050)
    assert replay(bad_time, grid=1100).interval is None
    assert replay(300, grid=1050).interval is None
    assert replay(600, grid=1100).interval is None
    assert replay(900, grid=1150).interval.watts["grid_battery"] == 600


def test_partial_day_rollover_and_delayed_reports_reseed(replay):
    replay(0)
    assert replay(300, grid=1050).interval is not None
    assert replay(600, grid=2, rollover=True).interval is None
    assert replay(900, grid=12, rollover=True).interval.watts["grid_battery"] == 120
    assert replay(1200, grid=50, rollover=True, delay=1500).interval is None
    assert replay(3000, grid=100, rollover=True).interval is None
    assert replay(3300, grid=150, rollover=True).interval.watts["grid_battery"] == 600


def test_batch_at_same_cursor_cannot_publish_and_coherent_batch_uses_elapsed_time(
    replay,
):
    replay(0)
    assert replay(0, grid=1100).interval is None
    assert replay(300, grid=1100).interval is None
    power = replay(1200, grid=1250, home=3090)
    assert power.interval.watts == dict(zip(_FIELDS, (600, 0, 360, 0), strict=True))
    assert power.interval.window_seconds == 900


def test_outliers_and_extreme_confirmation_are_group_wide(replay):
    replay(0)
    # A 10 kWh jump over five minutes is 120 kW and dominates the history.
    power = replay(300, grid=11000)
    assert power.interval is power.average is None
    assert replay(600, grid=11050).interval.watts["grid_battery"] == 600
    power = replay(900, grid=111050)
    assert power.interval is power.average is None
    assert replay(900, grid=111050).interval is None
    power = replay(1200, grid=211050)
    assert power.interval.watts["grid_battery"] == 1200000
    assert power.average == power.interval
    assert replay(1500, grid=211100).average.watts["grid_battery"] == 600


def test_finite_counter_can_still_overflow_conversion(replay):
    replay(0)
    power = replay(300, grid=1e308)
    assert power.interval is power.average is None


def test_invalid_report_cannot_supply_a_new_recovery_checkpoint(replay):
    power = replay(0, overrides={"charge": [True]})
    assert power.recovery_checkpoint(_START) is None
    assert replay(0).interval is None
    assert replay(300, grid=1050).interval is None
    assert replay(600, grid=1100).interval.watts["grid_battery"] == 600


def test_late_startup_reference_uses_already_observed_rejection(replay):
    assert replay(300, overrides={"charge": [True]}).interval is None
    startup = DirectionalBatteryRecovery(
        _SOURCE,
        _START,
        1,
        {
            "charge": DirectionalBatteryPairReference(
                _START, {"charge": 3050, "grid_battery": 1050, "solar_battery": 2000}
            )
        },
    )
    assert replay(600, grid=11050, startup=startup).interval is None
    assert replay(900, grid=1100).interval is None
    assert replay(1200, grid=1150).interval.watts["grid_battery"] == 600


async def _replay_duplicate_then_advance(refresh, power):
    """A repeated cloud cursor must preserve the baseline for the next window."""
    await refresh(0)
    await refresh(0)
    assert power.interval is None
    await refresh(5)


def _battery_report_replay(
    coordinator_factory, monkeypatch, *, energy_enabled=True, power_enabled=True
):
    monkeypatch.setattr(
        coord_mod, "DEFAULT_DIRECTIONAL_BATTERY_POWER_ENABLED", power_enabled
    )
    monkeypatch.setattr(
        coord_mod, "DEFAULT_DIRECTIONAL_BATTERY_ENERGY_ENABLED", energy_enabled
    )
    now = _START
    monkeypatch.setattr(energy_mod.dt_util, "utcnow", lambda: now)
    read = AsyncMock()
    manager = coordinator_factory(client=SimpleNamespace(lifetime_energy=read)).energy

    async def send(minutes, payload):
        nonlocal now
        now = _START + timedelta(minutes=minutes)
        days = len(payload.get("grid_battery", []))
        read.return_value = {
            "battery_home": [0] * days,
            "battery_grid": [0] * days,
            "discharge": [0] * days,
            "start_date": "2026-09-03",
            "last_report_date": now.timestamp(),
            **payload,
        }
        await manager._async_refresh_site_energy(force=True)

    return manager, send


@pytest.mark.parametrize(
    ("bad_field", "bad_value", "reason"),
    [
        ("grid_battery", None, "missing_directional_data"),
        ("grid_battery", False, "missing_directional_data"),
        ("charge", None, "missing_aggregate"),
        ("charge", 800, "pair_mismatch"),
        ("discharge", 1, "pair_mismatch"),
    ],
)
async def test_power_and_energy_recover_from_bad_closed_day(
    coordinator_factory, monkeypatch, bad_field, bad_value, reason
):
    manager, send = _battery_report_replay(coordinator_factory, monkeypatch)
    power = manager.directional_battery_power

    async def refresh(minutes, *, repaired=False, mismatch_today=False):
        grid = 1000 + minutes * 10
        payload = {
            "grid_battery": [500, 500, grid],
            "solar_battery": [100, 100, 100],
            "charge": [600, 600, grid + (500 if mismatch_today else 100)],
        }
        if not repaired:
            payload.setdefault(bad_field, [0, 0, 0])[1] = bad_value
        await send(minutes, payload)

    await _replay_duplicate_then_advance(refresh, power)
    assert power.interval.watts["grid_battery"] == 600
    assert manager.site_energy["battery_energy_from_grid"].value_kwh == 1.05
    issue = manager.site_energy_meta["directional_battery_issue"]
    assert issue["reason"] == reason
    assert issue["day"] == "2026-09-04"

    await refresh(10, mismatch_today=True)
    assert power.interval is power.average is None
    assert manager.site_energy_meta["directional_battery_issue"] == {
        "reason": "pair_mismatch",
        "field": "charge",
        "day": "2026-09-05",
    }
    await refresh(15)
    assert power.interval is None
    await refresh(20)
    assert power.interval.watts["grid_battery"] == 600
    await refresh(25, repaired=True)
    assert manager.site_energy_meta["directional_battery_issue"] == {
        "reason": "awaiting_history_confirmation"
    }
    assert manager.site_energy["battery_energy_from_grid"].value_kwh == 1.25
    await refresh(30, repaired=True)
    assert "directional_battery_issue" not in manager.site_energy_meta
    await refresh(35, repaired=True)
    assert power.interval.watts["grid_battery"] == 600


@pytest.mark.parametrize("energy_enabled", [False, True])
async def test_verified_idle_power_and_window_diagnostics_with_damaged_history(
    coordinator_factory, monkeypatch, energy_enabled
):
    manager, send = _battery_report_replay(
        coordinator_factory, monkeypatch, energy_enabled=energy_enabled
    )
    power = manager.directional_battery_power

    async def refresh(minutes, grid=0, charge=0):
        payload = {
            "grid_battery": [500, False, grid],
            "solar_battery": [0, 0, 0],
            "charge": [500, 200, charge],
        }
        await send(minutes, payload)

    await _replay_duplicate_then_advance(refresh, power)
    assert power.interval.watts == dict.fromkeys(_FIELDS, 0)
    assert manager.site_energy_meta["directional_battery_issue"] == {
        "reason": "missing_directional_data",
        "field": "grid_battery",
        "day": "2026-09-04",
    }
    await refresh(10, 1000, 1000)
    for _ in range(2):
        await refresh(15, 1100, 1050)
        assert power.interval is None
        assert manager.site_energy_meta["directional_battery_issue"] == {
            "reason": "window_mismatch",
            "day": "2026-09-05",
            "field": "charge",
        }
    await refresh(20, None, 1100)
    assert manager.site_energy_meta["directional_battery_issue"] == {
        "reason": "missing_directional_data",
        "field": "grid_battery",
        "day": "2026-09-05",
    }
    await refresh(25, False, 0)
    assert manager.site_energy_meta["directional_battery_issue"] == {
        "reason": "boolean_counter",
        "field": "grid_battery",
        "day": "2026-09-05",
    }
    await refresh(30, 1200, 1200)
    await refresh(30, 1250, 1250)
    assert manager.site_energy_meta["directional_battery_issue"] == {
        "reason": "same_clock_revision"
    }

    await refresh(35, 1300, 1300)
    await refresh(35, 1300, 1301)
    assert manager.site_energy_meta["directional_battery_issue"] == {
        "reason": "same_clock_revision"
    }
    await refresh(40, 100, 100)
    await refresh(45, 150, 150)
    assert manager.site_energy_meta["directional_battery_issue"] == {
        "reason": "awaiting_counter_recovery",
        "field": "charge",
        "day": "2026-09-05",
    }
    await refresh(50, True, 1)
    assert "battery_energy_from_grid" not in manager.site_energy
    assert (
        manager.site_energy_meta["directional_battery_issue"]["reason"]
        == "boolean_counter"
    )


async def test_power_recovers_from_overflowing_closed_totals(
    coordinator_factory, monkeypatch
):
    manager, send = _battery_report_replay(coordinator_factory, monkeypatch)
    payload = {
        "grid_battery": [1e308, 1e308, 1000],
        "solar_battery": [0, 0, 0],
        "charge": [1e308, 1e308, 1000],
        "consumption": [500, 500, 500],
    }
    await _send_charge_window(send, payload)
    assert manager.directional_battery_power.interval.watts["grid_battery"] == 600
    assert "battery_energy_from_grid" not in manager.site_energy
    assert (
        manager.site_energy_meta["directional_battery_issue"]["reason"]
        == "nonfinite_totals"
    )


def _aligned_charge_report():
    return {
        "grid_battery": [500, 500, 1000],
        "solar_battery": [0, 0, 0],
        "charge": [500, 500, 1000],
    }


async def test_directional_report_source_diagnostics(coordinator_factory, monkeypatch):
    manager, send = _battery_report_replay(coordinator_factory, monkeypatch)
    payload = _aligned_charge_report()
    await send(0, {**payload, "last_report_date": "2026-09-05"})
    assert (
        manager.site_energy_meta["directional_battery_issue"]["reason"]
        == "invalid_report_date"
    )
    await send(5, payload)
    payload = {field: values[-2:] for field, values in payload.items()}
    payload["start_date"] = "2026-09-04"
    await send(10, payload)
    assert (
        manager.site_energy_meta["directional_battery_issue"]["reason"]
        == "source_changed"
    )


def test_disabled_battery_validation_does_not_report_missing_data():
    validator = DirectionalBatteryEnergy(float, None, enabled=False)
    energy, power = validator.observe_report(
        {}, _START.date(), _START, energy=True, power=True
    )
    assert not energy.totals and not power.totals
    assert energy.issue is power.issue is None


async def test_disabled_directional_refresh_ignores_non_daily_metadata(
    coordinator_factory, monkeypatch
):
    manager, send = _battery_report_replay(
        coordinator_factory, monkeypatch, energy_enabled=False, power_enabled=False
    )
    await send(0, {"interval_minutes": 5, "production": [100]})
    assert "directional_battery_issue" not in manager.site_energy_meta
    await send(5, {"update_pending": True})
    assert "directional_battery_issue" not in manager.site_energy_fetch_diagnostics


async def test_directional_rejections_keep_last_accepted_metadata(
    coordinator_factory, monkeypatch
):
    manager, send = _battery_report_replay(coordinator_factory, monkeypatch)
    payload = _aligned_charge_report()
    await send(0, payload)
    payload["grid_battery"] = payload["charge"] = [490, 510, 1000]
    await send(0, payload)
    assert (
        manager.site_energy_meta["directional_battery_issue"]["reason"]
        == "same_clock_revision"
    )
    assert manager.site_energy["battery_energy_from_grid"].value_kwh == 2.0
    accepted = manager.site_energy_meta
    for rejection, reason in [
        ({"update_pending": True}, "update_pending"),
        ({"last_report_date": "bad"}, "invalid_report_date"),
        (
            {"last_report_date": (_START - timedelta(minutes=5)).timestamp()},
            "regressed_report",
        ),
        (
            {"last_report_date": (_START + timedelta(hours=1)).timestamp()},
            "future_report",
        ),
    ]:
        await send(5, rejection)
        assert manager.site_energy_meta == accepted
        assert (
            manager.site_energy_fetch_diagnostics["directional_battery_issue"]["reason"]
            == reason
        )
    await send(10, payload)
    assert "directional_battery_issue" not in manager.site_energy_fetch_diagnostics


async def test_power_only_repeated_rejection_retains_reason(
    coordinator_factory, monkeypatch
):
    manager, send = _battery_report_replay(
        coordinator_factory, monkeypatch, energy_enabled=False
    )
    payload = _aligned_charge_report()
    payload["consumption"] = [10, 20, 30]
    payload["grid_battery"][-1] = None
    for _ in range(2):
        await send(0, payload)
        assert manager.site_energy_meta["directional_battery_issue"] == {
            "reason": "missing_directional_data",
            "field": "grid_battery",
            "day": "2026-09-05",
        }
    await send(5, _aligned_charge_report())
    assert "directional_battery_issue" not in manager.site_energy_meta


async def _send_charge_window(send, payload):
    await send(0, payload)
    payload["grid_battery"][-1] = payload["charge"][-1] = 1050
    await send(5, payload)


class _BatteryStore:
    def __init__(self, data):
        self.data = data

    async def async_load(self):
        return self.data

    async def async_save(self, data):
        self.data = data


def _stored_battery_replay(
    coordinator_factory, monkeypatch, history=None, checkpoint=None
):
    manager, send = _battery_report_replay(coordinator_factory, monkeypatch)
    validator = manager._directional_battery
    energy_store = _BatteryStore(history)
    power_store = _BatteryStore(checkpoint)
    validator._store = energy_store
    validator._loaded = False
    validator._power_store = power_store
    validator._power_loaded = False
    return manager, send, energy_store, power_store


@pytest.mark.parametrize(
    ("store", "minutes", "grid", "scope", "reason"),
    [
        ("power", 5, [500, 500, 1050], "2026-09-03", "checkpoint_replay"),
        ("power", 5, [500, 500, 1100], "2026-09-03", "same_clock_revision"),
        ("power", 4, [500, 500, 1000], "2026-09-03", "regressed_report"),
        ("energy", 5, [500, 500, 1050], "2026-09-03", "awaiting_new_report"),
        ("without_baseline", 5, [500, 500, 1050], "2026-09-03", "awaiting_new_report"),
        ("energy", 5, [1050], "2026-09-05", "source_changed"),
        ("power", 5, [1050], "2026-09-05", "source_changed"),
        ("energy", 5, [500, None, 1050], "2026-09-03", "missing_directional_data"),
    ],
)
async def test_checkpoint_rejection_reason(
    coordinator_factory, monkeypatch, store, minutes, grid, scope, reason
):
    _, send, energy_store, power_store = _stored_battery_replay(
        coordinator_factory, monkeypatch
    )
    await _send_charge_window(send, _aligned_charge_report())
    history = energy_store.data if store == "energy" else None
    checkpoint = power_store.data if store != "energy" else None
    if store == "without_baseline":
        checkpoint.pop("baseline")
        checkpoint.pop("readings")
    manager, send, _, _ = _stored_battery_replay(
        coordinator_factory, monkeypatch, history, checkpoint
    )
    for _ in range(2):
        await send(
            6,
            {
                "last_report_date": (_START + timedelta(minutes=minutes)).timestamp(),
                "grid_battery": grid,
                "solar_battery": [0] * len(grid),
                "charge": grid,
                "start_date": scope,
            },
        )
        assert manager.directional_battery_power.interval is None
        assert manager.site_energy_meta["directional_battery_issue"]["reason"] == reason


async def test_idle_power_reloads_after_only_active_day_becomes_inconsistent(
    coordinator_factory, monkeypatch
):
    manager, send, _, power_store = _stored_battery_replay(
        coordinator_factory, monkeypatch
    )
    payload = {
        "grid_battery": [0, 500, 0],
        "charge": [0, 500, 0],
        "solar_battery": [0, 0, 0],
    }
    await send(0, payload)
    await send(5, payload)
    payload["charge"][1] = 200
    for minute in (10, 15, 20):
        await send(minute, payload)
    assert manager.directional_battery_power.interval.watts == dict.fromkeys(_FIELDS, 0)
    checkpoint = power_store.data
    manager, send, _, _ = _stored_battery_replay(
        coordinator_factory, monkeypatch, checkpoint=checkpoint
    )
    await send(20, payload)
    assert (
        manager.site_energy_meta["directional_battery_issue"]["reason"]
        == "checkpoint_replay"
    )
    await send(25, payload)
    await send(30, payload)
    assert manager.directional_battery_power.interval.watts == dict.fromkeys(_FIELDS, 0)
    assert "battery_energy_from_grid" not in manager.site_energy


async def test_missing_energy_history_does_not_hide_power_or_its_own_diagnostic(
    coordinator_factory, monkeypatch
):
    manager, send, _, _ = _stored_battery_replay(coordinator_factory, monkeypatch)
    manager._directional_battery._has_previous_entities = lambda: True
    await _send_charge_window(send, _aligned_charge_report())
    assert manager.directional_battery_power.interval.watts["grid_battery"] == 600
    assert "battery_energy_from_grid" not in manager.site_energy
    assert manager.site_energy_meta["directional_battery_issue"] == {
        "reason": "energy_history_unavailable"
    }


async def test_routing_corrections_with_historical_gap(
    coordinator_factory, monkeypatch
):
    """Keep real solar advances visible through repeated charge reallocations."""
    manager, send = _battery_report_replay(coordinator_factory, monkeypatch)
    power = manager.directional_battery_power
    for step in range(9):
        await send(
            step * 5,
            {
                "grid_battery": [500, None, 100 - step],
                "solar_battery": [0, 0, 51 * step],
                "charge": [500, 200, 100 + 50 * step],
            },
        )
        if step:
            assert power.interval.reported_at == _START + timedelta(minutes=step * 5)
            assert power.interval.watts == dict(
                zip(_FIELDS, (0, 600, 0, 0), strict=True)
            )
            assert power.average.watts == power.interval.watts
    assert power.average.window_seconds == 900
    assert manager.site_energy_meta["directional_battery_issue"]["day"] == "2026-09-04"
    assert manager.site_energy_meta["directional_power_last_revision"] == {
        "reported_at_utc": (_START + timedelta(minutes=40)).isoformat(),
        "decreases_wh": {"grid_battery": 1},
        "action": "net_reallocation",
    }


def test_reallocation_does_not_inflate_next_average(replay):
    replay(0)
    replay(300, grid=1050)
    power = replay(600, grid=1100, home=3002, export=3998)
    assert power.interval.watts == dict(zip(_FIELDS, (600, 0, 0, 0), strict=True))
    power = replay(900, grid=1150, home=3002, export=4008)
    assert power.average.watts == dict(zip(_FIELDS, (600, 0, 0, 40), strict=True))
    assert power.average.window_seconds == 900


def test_short_reallocation_accumulates_to_complete_window(replay):
    replay(0)
    assert replay(150, grid=999, solar=2026).interval is None
    power = replay(300, grid=999, solar=2051)
    assert power.interval.watts["solar_battery"] == 600
    assert power.interval.watts["grid_battery"] == 0


@pytest.mark.parametrize("charge", [3050, 3051])
def test_intermediate_revision_requires_direct_agreement(replay, charge):
    replay(0)
    replay(150, grid=1020)
    power = replay(300, grid=1019, solar=2031, charge=charge)
    if charge == 3050:
        assert power.interval.watts["solar_battery"] == 372
    else:
        assert power.interval is None
        assert power.last_revision["action"] == "reset_window"


def test_falling_direct_total_cannot_be_offset_by_another_pair(replay):
    replay(0)
    power = replay(300, charge=2999, home=3010)
    assert power.interval is None
    assert power.last_revision["decreases_wh"] == {"charge": 1}
    assert power.last_revision["action"] == "reset_window"


@pytest.mark.parametrize("correction_at_end", [True, False])
def test_corrected_pair_requires_exact_full_window(replay, correction_at_end):
    replay(0)
    if correction_at_end:
        replay(150, grid=1020, charge=3021)
    else:
        replay(150, grid=999, solar=2011)
    power = replay(300, grid=1019, solar=2031, charge=3051)
    assert power.interval is None
    assert power.last_revision["action"] == "reset_window"


def test_restart_before_first_window_reports_decreased_counters(replay):
    saved = replay(0).recovery_checkpoint(_START)
    power = replay(300, grid=900, startup=saved, power=DirectionalBatteryPower(300))
    assert power.interval is None
    assert power.last_revision == {
        "reported_at_utc": (_START + timedelta(minutes=5)).isoformat(),
        "action": "reset_window",
        "decreases_wh": {"charge": 100, "grid_battery": 100},
    }


def test_partial_reallocation_does_not_restore_unverified_window(replay):
    replay(0)
    assert replay(300, grid=1050).display_baseline is not None
    partial = replay(450, grid=1049, solar=2021)
    assert partial.display_baseline is None
    assert partial.interval.reported_at == _START + timedelta(seconds=300)
    assert replay(600, grid=1049, solar=2051).display_baseline is not None


def _resume_power(power, seconds, restart):
    if not restart:
        return power, None
    saved = power.recovery_checkpoint(_START + timedelta(seconds=seconds))
    return DirectionalBatteryPower(300), saved


@pytest.mark.parametrize("restart", [False, True])
def test_short_transfer_protects_against_false_recovery(replay, restart):
    replay(0)
    power = replay(150, grid=999, solar=2026)
    power, saved = _resume_power(power, 150, restart)
    replay(300, grid=999, solar=2021, power=power, startup=saved)
    assert replay(600, grid=999, solar=2026, power=power).interval is None
    assert (
        replay(900, grid=999, solar=2031, power=power).interval.watts["solar_battery"]
        == 60
    )


def test_unmatched_rounding_revision_requires_new_verified_interval(replay):
    replay(0)
    assert replay(300, grid=999, charge=3000).interval is None
    power = replay(600, grid=999, charge=3000)
    assert power.interval.watts == dict.fromkeys(_FIELDS, 0)
    assert power.interval.reported_at == _START + timedelta(seconds=600)


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("delay", [0, 150, 300, 600])
def test_direct_recovery_transfer_is_not_new_energy(replay, restart, delay):
    replay(0)
    power = replay(300, charge=2900)
    if delay:
        power = replay(300 + delay, charge=2900)
    power, saved = _resume_power(power, 300 + delay, restart)
    previous = power.interval
    replay(
        600 + delay,
        grid=999,
        solar=2101,
        charge=3000,
        power=power,
        startup=saved,
    )
    assert power.interval == previous
    assert (
        replay(
            900 + delay, grid=999, solar=2151, charge=3050, power=power
        ).interval.watts["solar_battery"]
        == 600
    )


def test_idle_meter_correction_does_not_block_other_direction(replay):
    replay(0)
    replay(300, charge=2999)
    for step in range(1, 8):
        power = replay(
            300 + step * 300, charge=2999, home=3000 + step * 51, export=4000 - step
        )
        assert power.interval.watts["battery_home"] == 600
        assert power.average.watts["battery_home"] == 600
