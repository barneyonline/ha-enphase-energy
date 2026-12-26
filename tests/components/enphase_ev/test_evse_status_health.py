"""Charger outages must not gate fresh sibling telemetry or confirm stale writes."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, Mock

import aiohttp
import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import ConfigEntryAuthFailed, ServiceValidationError
from homeassistant.helpers.update_coordinator import UpdateFailed
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL

from custom_components.enphase_ev import cloud_retry, evse_status_health as health_mod
from custom_components.enphase_ev.const import (
    ISSUE_CLOUD_ERRORS,
    ISSUE_EVSE_STATUS_UNAVAILABLE,
    ISSUE_NETWORK_UNREACHABLE,
    OPT_DEGRADED_SERVICE_REPAIR_ISSUES,
)
from custom_components.enphase_ev.api import InvalidPayloadError
from custom_components.enphase_ev.diagnostics import async_get_config_entry_diagnostics
from custom_components.enphase_ev.entity import EnphaseBaseEntity
from custom_components.enphase_ev.evse_status_health import (
    EvseStatusHandoff,
    EvseStatusHealth,
    EvseStatusIncident,
    async_load_status_history,
)
from custom_components.enphase_ev.sensor import (
    EnphaseBatteryOverallChargeSensor,
    EnphaseCurrentPowerConsumptionSensor,
    EnphaseSiteBackoffEndsSensor,
)
from tests.components.enphase_ev.random_ids import RANDOM_SERIAL

NOW = datetime(2026, 10, 2, 10, 0, tzinfo=timezone.utc)
REQUEST_ID = "dde1a765-fcc2-458c-9b29-7da2c6cffc54"


def status_handoff(until: float, failures: int = 1) -> EvseStatusHandoff:
    """Build an active charger outage for reload and publication tests."""
    incident = EvseStatusIncident(until, failures, health_mod.dt_util.utcnow())
    return EvseStatusHandoff(incident, None, ())


def server_error(status=500, headers=None):
    url = URL(
        "https://enlighten.enphaseenergy.com/service/evse_controller/private-site/ev_chargers/status"
    )
    info = aiohttp.RequestInfo(url, "GET", CIMultiDictProxy(CIMultiDict()), url)
    err = aiohttp.ClientResponseError(
        info, (), status=status, message="secret-cookie password", headers=headers
    )
    err.enphase_error_status = "INTERNAL_SERVER_ERROR"
    return err


@pytest.fixture
def status_clock(monkeypatch):
    timers = []
    clock = SimpleNamespace(now=NOW, mono=100.0)
    monkeypatch.setattr(health_mod.dt_util, "utcnow", lambda: clock.now)
    monkeypatch.setattr(health_mod.time, "monotonic", lambda: clock.mono)
    monkeypatch.setattr(cloud_retry.random, "uniform", min)

    def advance(seconds):
        clock.now += timedelta(seconds=seconds)
        clock.mono += seconds

    clock.advance = advance

    def schedule(_hass, delay, callback):
        cancel = Mock()
        timers.append((delay, callback, cancel))
        return cancel

    monkeypatch.setattr(health_mod, "async_call_later", schedule)
    return clock, timers


@pytest.mark.asyncio
@pytest.mark.parametrize("cold", [False, True])
async def test_status_500_keeps_sibling_readings_and_retries_independently(
    coordinator_factory, config_entry, status_clock, cold
):
    clock, timers = status_clock
    coord = coordinator_factory(data={} if cold else None)
    coord.config_entry = config_entry
    coord._has_successful_refresh = not cold
    coord._selected_type_keys = {"iqevse", "envoy", "encharge"}
    coord.client.status = AsyncMock(side_effect=server_error())
    coord.client.summary_v2 = AsyncMock(return_value=[])
    coord.client.battery_status = AsyncMock(
        return_value={"current_charge": "35%", "storages": []}
    )
    coord.client.latest_power = AsyncMock(
        return_value={"value": 2484, "time": clock.now.timestamp(), "units": "W"}
    )
    coord.energy._async_refresh_site_energy = AsyncMock()
    coord.energy.site_energy = {
        "solar_production": {
            "value_kwh": 1,
            "fields_used": ["production"],
            "last_report_date": clock.now - timedelta(minutes=5),
        }
    }
    production = EnphaseCurrentPowerConsumptionSensor(coord)
    assert production.native_value is None
    pending = coord.control_updates.begin(
        "charging", RANDOM_SERIAL, {"enabled": True}, {"enabled": False}
    )
    coord.control_updates.finish(("charging", RANDOM_SERIAL), pending)
    try:
        if cold:
            config_entry._async_set_state(
                coord.hass, ConfigEntryState.SETUP_IN_PROGRESS, None
            )
            await coord.async_bootstrap_first_refresh()
            await coord.refresh_runner.async_startup_warmup_runner()
        else:
            await coord.async_refresh()
        assert coord.last_update_success
        assert not coord.evse_status_available
        assert EnphaseBatteryOverallChargeSensor(coord).available
        assert EnphaseBatteryOverallChargeSensor(coord).native_value == 35
        coord.energy.site_energy["solar_production"].update(
            value_kwh=1.207, last_report_date=clock.now
        )
        assert production.available
        assert production.native_value == 2484
        assert not EnphaseBaseEntity(coord, RANDOM_SERIAL).available
        assert RANDOM_SERIAL in coord.serials
        assert pending.status == "pending"
        assert coord._backoff_until is None
        assert coord.backoff_ends_utc is None
        retry_sensor = EnphaseSiteBackoffEndsSensor(coord)
        assert retry_sensor.native_value == NOW + timedelta(seconds=60)
        assert retry_sensor.extra_state_attributes["endpoint"] == "charger_status"
        assert retry_sensor.extra_state_attributes["http_status"] == 500
        # Cooldown skips only status; force siblings due without bypassing it.
        coord.battery_state._battery_status_cache_until = None
        coord.current_power_runtime._cache_until_mono = None
        coord._endpoint_family_health.clear()
        await coord.async_refresh()
        coord.client.status.assert_awaited_once()
        assert coord.client.battery_status.await_count == 2
        assert coord.client.latest_power.await_count == 2
        assert pending.status == "pending"
        # Recovery follows the timer, without reload or reauthentication.
        coord.client.status.side_effect = None
        coord.client.status.return_value = {
            "evChargerData": [{"sn": RANDOM_SERIAL, "charging": False}],
            "ts": None,
        }
        coord._start_backoff_refresh = Mock()
        clock.now += timedelta(seconds=60)
        clock.mono += 60
        timers[0][1](clock.now)
        coord._start_backoff_refresh.assert_called_once()
        await coord.async_refresh()
        assert coord.evse_status_available
        assert EnphaseBaseEntity(coord, RANDOM_SERIAL).available
        assert retry_sensor.native_value is None
        assert retry_sensor.extra_state_attributes == {}
        assert (
            coord.evse_status_health.diagnostics()["failures"][0]["http_status"] == 500
        )
    finally:
        await coord.async_cleanup_runtime_state()


@pytest.mark.asyncio
async def test_status_history_survives_restart_and_setup_retry(
    coordinator_factory, config_entry, hass, status_clock
):
    clock, _ = status_clock
    coord = coordinator_factory()
    coord.config_entry = config_entry
    health = coord.evse_status_health
    await health.async_success()
    await health.async_failure(
        server_error(
            headers={
                "X-Request-ID": REQUEST_ID,
                "Cookie": "private-cookie",
                "Authorization": "Bearer private-token",
            }
        )
    )
    restored = EvseStatusHealth(coord)
    await restored.async_restore()
    assert not restored.available
    assert restored.cooldown_active
    assert restored.last_success_utc == NOW.isoformat()
    diag = await async_get_config_entry_diagnostics(hass, config_entry)
    saved = diag["charger_status"]
    assert set(saved) == {"last_success_utc", "next_retry_utc", "failures"}
    assert saved["next_retry_utc"] == (NOW + timedelta(seconds=60)).isoformat()
    assert saved["failures"][0]["request_id"] == REQUEST_ID
    assert saved["failures"][0]["error_code"] == "INTERNAL_SERVER_ERROR"
    assert "private-cookie" not in str(saved)
    assert "private-token" not in str(saved)
    assert "secret-cookie" not in str(saved)
    assert "private-site" not in str(saved)
    saved["failures"][0]["http_status"] = 599
    assert health.diagnostics()["failures"][0]["http_status"] == 500
    clock.now += timedelta(seconds=61)
    expired = EvseStatusHealth(coord)
    await expired.async_restore()
    assert not expired.available
    assert not expired.cooldown_active
    await restored.async_success()
    recovered = EvseStatusHealth(coord)
    await recovered.async_restore()
    assert recovered.available
    assert not recovered.cooldown_active
    assert recovered.diagnostics()["failures"]
    health.stop()
    restored.stop()
    expired.stop()
    recovered.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failures, headers, expected",
    [(1, None, 120), (5, None, 480), (5, {"Retry-After": "900"}, 900)],
)
async def test_restart_keeps_status_retry_stage(
    coordinator_factory, status_clock, failures, headers, expected
):
    clock, timers = status_clock
    coord = coordinator_factory()
    health = coord.evse_status_health
    coord._start_backoff_refresh = Mock()

    for _ in range(failures - 1):
        await health.async_failure(server_error(503))
        clock.advance(timers[-1][0])
    await health.async_failure(server_error(503))
    remaining = timers[-1][0] - 10
    clock.advance(10)
    health.stop()
    restored = EvseStatusHealth(coord)
    await restored.async_restore()
    assert restored.cooldown_active
    assert timers[-1][0] == remaining
    coord._start_backoff_refresh.assert_not_called()
    clock.advance(remaining)
    timers[-1][1](clock.now)
    coord._start_backoff_refresh.assert_called_once()
    assert not restored.cooldown_active
    await restored.async_failure(server_error(503, headers))
    assert timers[-1][0] == expected
    assert restored.capture_handoff().incident.failures == failures + 1
    await restored.async_success()
    await restored.async_failure(server_error(503))
    assert timers[-1][0] == 60
    restored.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("failures, expected", [(1, 120), (9, 480)])
@pytest.mark.parametrize("expiry", ["pending", "before_capture", "after_capture"])
async def test_newer_status_handoff_takes_precedence(
    coordinator_factory, status_clock, failures, expected, expiry, caplog
):
    clock, timers = status_clock
    coord = coordinator_factory()
    health = EvseStatusHealth(coord)
    for _ in range(6):
        await health.async_failure(server_error())
    health.stop()
    # Simulate an outdated storage record after failed saves.
    source = coord.evse_status_health
    source._async_save = AsyncMock()
    clock.advance(30)
    for _ in range(failures):
        await source.async_failure(server_error())
    elapsed = 10 if expiry == "pending" else timers[-1][0]
    if expiry == "before_capture":
        coord._start_backoff_refresh = Mock()
        clock.advance(elapsed)
        timers[-1][1](clock.now)
    handoff = coord.capture_reload_cooldowns().charger_status
    assert handoff.incident.failures == failures
    source.stop()
    if expiry != "before_capture":
        clock.advance(elapsed)
    restored = EvseStatusHealth(coord)
    restored.restore_handoff(handoff)
    await restored.async_restore()
    assert restored.cooldown_active == (expiry == "pending")
    assert restored.capture_handoff().incident.failures == failures
    assert len(restored.diagnostics()["failures"]) == failures
    assert not restored.available
    await restored.async_failure(server_error())
    assert timers[-1][0] == expected
    restored.stop()
    restarted = EvseStatusHealth(coord)
    await restarted.async_restore()
    assert restarted.capture_handoff().incident.failures == failures + 1
    caplog.set_level("INFO", logger=health_mod.__name__)
    await restarted.async_success()
    message = (
        f"recovered after {int(elapsed)} seconds (failed requests: {failures + 1})"
    )
    assert message in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("cached", [True, False])
async def test_reenable_charger_polling_preserves_provider_deadline(
    coordinator_factory, status_clock, cached
):
    clock, timers = status_clock
    source = coordinator_factory()
    await source.evse_status_health.async_failure(
        server_error(503, {"Retry-After": "900"})
    )
    disabled = coordinator_factory(serials=[])
    disabled.site_only = True
    if cached:
        disabled.restore_reload_cooldowns(source.capture_reload_cooldowns())
    source.evse_status_health.stop()
    await disabled.evse_status_health.async_restore()
    assert disabled.evse_status_available
    assert not disabled.evse_status_health.cooldown_active
    assert len(timers) == 1
    clock.advance(90)
    enabled = coordinator_factory()
    enabled.restore_reload_cooldowns(disabled.capture_reload_cooldowns())
    health = enabled.evse_status_health
    await health.async_restore()
    assert health.cooldown_active
    assert timers[-1][0] == 810
    clock.advance(810)
    await health.async_failure(server_error())
    assert timers[-1][0] == 120
    health.stop()


@pytest.mark.asyncio
async def test_reload_keeps_recovery_when_storage_write_failed(
    coordinator_factory, status_clock, monkeypatch, caplog
):
    clock, timers = status_clock
    coord = coordinator_factory()
    health = coord.evse_status_health
    await health.async_failure(server_error())
    clock.advance(60)
    with monkeypatch.context() as patch:
        patch.setattr(health_mod.Store, "async_save", AsyncMock(side_effect=OSError))
        await health.async_success()
    assert "Unable to save charger-status incident history" in caplog.messages

    restored = coordinator_factory()
    restored.restore_reload_cooldowns(coord.capture_reload_cooldowns())
    target = restored.evse_status_health
    await target.async_restore()
    assert target.available
    assert target.last_success_utc == clock.now.isoformat()
    assert target.diagnostics()["failures"] == health.diagnostics()["failures"]
    await target.async_failure(server_error())
    assert timers[-1][0] == 60
    target.stop()


@pytest.mark.asyncio
async def test_status_outage_logs_once_across_restart_and_staged_recovery(
    coordinator_factory, status_clock, caplog
):
    clock, _ = status_clock
    coord = coordinator_factory()
    health = coord.evse_status_health
    caplog.set_level("DEBUG", logger=health_mod.__name__)
    await health.async_success()
    await health.async_failure(server_error(headers={"X-Request-ID": REQUEST_ID}))
    for _ in range(16):
        clock.now += timedelta(minutes=10)
        await health.async_failure(server_error())
    health.stop()
    restored = EvseStatusHealth(coord)
    await restored.async_restore()
    clock.now += timedelta(minutes=10)
    await restored.async_failure(server_error(503, {"Retry-After": "900"}))
    clock.now += timedelta(seconds=900)
    await restored.async_success(publish=False)
    assert not restored.available
    assert "recovered after 11100 seconds" in caplog.text
    restarted = EvseStatusHealth(coord)
    await restarted.async_restore()
    assert restarted.available
    await restarted.async_success()
    restored.publish_success()
    await restored.async_success()
    await restored.async_failure(server_error())
    restored.stop()

    logs = [
        (r.levelname, r.message)
        for r in caplog.records
        if r.name == health_mod.__name__
    ]
    assert [level for level, _ in logs] == [
        "WARNING",
        *(["DEBUG"] * 17),
        "INFO",
        "WARNING",
    ]
    first_warning, *retries, recovery, _ = [message for _, message in logs]
    assert "HTTP 500" in first_warning
    assert (NOW + timedelta(seconds=60)).isoformat() in first_warning
    assert "HTTP 503" in retries[-1]
    assert clock.now.isoformat() in retries[-1]
    assert "failed requests: 18" in recovery
    for secret in ("private-site", "secret-cookie", "password", REQUEST_ID):
        assert secret not in caplog.text


@pytest.mark.asyncio
async def test_status_recovery_from_legacy_history(
    coordinator_factory, status_clock, monkeypatch, caplog
):
    saved = {
        "next_retry_utc": NOW.isoformat(),
        "failures": [{"failed_at": NOW.isoformat(), "http_status": 500}],
    }
    monkeypatch.setattr(health_mod.Store, "async_load", AsyncMock(return_value=saved))
    health = coordinator_factory().evse_status_health
    caplog.set_level("INFO", logger=health_mod.__name__)
    await health.async_restore()
    await health.async_success()
    assert "EV charger status recovered" in caplog.messages


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sample", "initial_delays"),
    [(min, [60, 120, 240, 480]), (max, [75, 150, 300, 600])],
)
async def test_status_retries_are_bounded_and_respect_retry_after(
    coordinator_factory, status_clock, monkeypatch, sample, initial_delays
):
    clock, timers = status_clock
    health = coordinator_factory().evse_status_health
    monkeypatch.setattr(cloud_retry.random, "uniform", sample)
    for delay in initial_delays:
        await health.async_failure(server_error())
        assert timers[-1][0] == delay
    for bound, delay in [(min, 480), (max, 600)] * 8:
        monkeypatch.setattr(cloud_retry.random, "uniform", bound)
        await health.async_failure(server_error())
        assert timers[-1][0] == delay
    assert len(health.diagnostics()["failures"]) == 16
    await health.async_failure(server_error(headers={"Retry-After": "1800"}))
    assert timers[-1][0] == 1800
    assert (
        health.diagnostics()["next_retry_utc"]
        == (NOW + timedelta(seconds=1800)).isoformat()
    )
    health.coordinator._start_backoff_refresh = Mock()
    health.coordinator._runtime_stopped = True
    timers[-1][1](clock.now)
    health.coordinator._start_backoff_refresh.assert_not_called()
    assert health.diagnostics()["next_retry_utc"] is None
    health.stop()


@pytest.mark.asyncio
async def test_status_repair_updates_retry_and_clears_on_recovery(
    coordinator_factory, config_entry, mock_issue_registry, status_clock
):
    coord = coordinator_factory()
    coord.config_entry = config_entry
    coord.hass.config_entries.async_update_entry(
        config_entry, options={OPT_DEGRADED_SERVICE_REPAIR_ISSUES: True}
    )
    await coord.evse_status_health.async_failure(server_error())
    coord.diagnostics.report_evse_status_issue()
    first = mock_issue_registry.created[-1]
    assert first[2]["translation_key"] == ISSUE_EVSE_STATUS_UNAVAILABLE
    await coord.evse_status_health.async_failure(server_error(503))
    coord.diagnostics.report_evse_status_issue()
    second = mock_issue_registry.created[-1]
    assert second[2]["translation_placeholders"]["status"] == "503"
    assert (
        first[2]["translation_placeholders"]["next_retry"]
        != second[2]["translation_placeholders"]["next_retry"]
    )
    await coord.evse_status_health.async_success()
    coord.diagnostics.clear_evse_status_issue()
    assert not coord._evse_status_issue_reported
    assert "charger_status" not in coord.collect_site_metrics()["degraded_services"]


@pytest.mark.asyncio
@pytest.mark.parametrize("site_only", [False, True])
async def test_disabled_status_polling_retains_history_without_restoring_outage(
    coordinator_factory, config_entry, mock_issue_registry, status_clock, site_only
):
    coord = coordinator_factory()
    coord.config_entry = config_entry
    coord.hass.config_entries.async_update_entry(
        config_entry, options={OPT_DEGRADED_SERVICE_REPAIR_ISSUES: True}
    )
    await coord.evse_status_health.async_failure(server_error())
    coord.diagnostics.report_evse_status_issue()
    assert coord._evse_status_issue_reported
    coord.evse_status_health.stop()

    restored = coordinator_factory(serials=[])
    restored.config_entry = config_entry
    restored.site_only = site_only
    restored._selected_type_keys = {"envoy", "encharge"}
    restored.client.status = AsyncMock()
    restored.energy._async_refresh_site_energy = AsyncMock()
    restored.refresh_runner.async_run_refresh_plan = AsyncMock()
    try:
        await restored.evse_status_health.async_restore()
        assert restored.evse_status_available
        assert not restored.evse_status_health.cooldown_active
        assert (
            restored.evse_status_health.diagnostics()["failures"][0]["http_status"]
            == 500
        )
        assert any(
            ISSUE_EVSE_STATUS_UNAVAILABLE in issue_id
            for _, issue_id in mock_issue_registry.deleted
        )
        await restored.async_refresh()
        restored.client.status.assert_not_awaited()
        assert (
            "charger_status" not in restored.collect_site_metrics()["degraded_services"]
        )
        assert EnphaseSiteBackoffEndsSensor(restored).native_value is None
    finally:
        await coord.async_cleanup_runtime_state()
        await restored.async_cleanup_runtime_state()


@pytest.mark.asyncio
async def test_shared_backoff_does_not_report_previous_status_outage_as_its_cause(
    coordinator_factory, status_clock
):
    clock, _ = status_clock
    coord = coordinator_factory()
    coord._minimal_setup_refresh_active = True
    coord.client.status = AsyncMock(side_effect=server_error())
    coord.energy._async_refresh_site_energy = AsyncMock()
    try:
        await coord.async_refresh()
        sensor = EnphaseSiteBackoffEndsSensor(coord)
        assert sensor.extra_state_attributes["endpoint"] == "charger_status"
        clock.now += timedelta(seconds=60)
        clock.mono += 60
        coord.client.status.side_effect = server_error(429, {"Retry-After": "1800"})
        await coord.async_refresh()
        assert not coord.last_update_success
        assert sensor.native_value == clock.now + timedelta(seconds=1800)
        assert sensor.extra_state_attributes == {}
        assert (
            coord.evse_status_health.diagnostics()["failures"][0]["http_status"] == 500
        )
        assert coord.last_failure_status == 429
        assert not coord.evse_status_available
    finally:
        await coord.async_cleanup_runtime_state()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [server_error(429), ConfigEntryAuthFailed("expired")])
async def test_auth_and_rate_limits_still_block_shared_refresh(
    coordinator_factory, error
):
    coord = coordinator_factory()
    coord.client.status = AsyncMock(side_effect=error)
    with pytest.raises((UpdateFailed, ConfigEntryAuthFailed)):
        await coord._async_update_data()
    assert coord.evse_status_health.diagnostics()["failures"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "prior_failures"),
    [
        (aiohttp.ClientError("network unavailable"), 2),
        (InvalidPayloadError("bad JSON"), 1),
    ],
)
async def test_status_server_response_breaks_other_failure_streaks(
    coordinator_factory,
    config_entry,
    mock_issue_registry,
    status_clock,
    error,
    prior_failures,
):
    clock, _ = status_clock
    coord = coordinator_factory()
    coord.config_entry = config_entry
    coord.hass.config_entries.async_update_entry(
        config_entry, options={OPT_DEGRADED_SERVICE_REPAIR_ISSUES: True}
    )
    coord._has_successful_refresh = True
    coord._minimal_setup_refresh_active = True
    # A running entry can have cached normalized state after its raw payload expires.
    coord._status_payload_cache = None
    coord.energy._async_refresh_site_energy = AsyncMock()
    coord.refresh_runner.async_run_refresh_plan = AsyncMock()
    coord.client.status = AsyncMock(side_effect=error)
    try:
        for _ in range(prior_failures):
            with pytest.raises(UpdateFailed):
                await coord._async_update_data()
            delay = coord._backoff_until - clock.mono + 1
            clock.mono += delay
            clock.now += timedelta(seconds=delay)
            coord._clear_backoff_timer()
            coord._backoff_until = None

        coord.client.status.side_effect = server_error()
        await coord._async_update_data()
        coord.evse_status_health.stop()
        coord.client.status.side_effect = error
        with pytest.raises(UpdateFailed):
            await coord._async_update_data()

        assert coord._backoff_until - clock.mono == coord._slow_interval_floor()
        assert not any(
            payload["translation_key"]
            in {ISSUE_NETWORK_UNREACHABLE, ISSUE_CLOUD_ERRORS}
            for _, _, payload in mock_issue_registry.created
        )
        assert not coord.evse_status_available
    finally:
        await coord.async_cleanup_runtime_state()


@pytest.mark.asyncio
async def test_charger_writes_blocked_but_explicit_stop_allowed(
    coordinator_factory, status_clock
):
    from custom_components.enphase_ev.evse_runtime import ChargeModeStartPreferences

    coord = coordinator_factory()
    coord.client.start_charging = AsyncMock()
    coord.client.stop_charging = AsyncMock(return_value={"status": "ok"})
    coord.client.set_charge_mode = AsyncMock()
    coord.async_start_streaming = AsyncMock()
    coord.async_request_refresh = AsyncMock()
    coord._charge_mode_start_preferences = lambda _sn: ChargeModeStartPreferences(
        enforce_mode="SCHEDULED_CHARGING"
    )
    await coord.evse_status_health.async_failure(server_error())
    try:
        with pytest.raises(ServiceValidationError) as raised:
            await coord.async_start_charging(RANDOM_SERIAL, allow_unplugged=True)
        assert raised.value.translation_key == "charger_status_unavailable"
        coord.client.start_charging.assert_not_awaited()
        assert await coord.async_stop_charging(RANDOM_SERIAL) == {"status": "ok"}
        coord.client.stop_charging.assert_awaited_once_with(
            RANDOM_SERIAL, on_dispatch=ANY
        )
        coord.client.set_charge_mode.assert_not_awaited()
        assert coord.control_updates.pending("charging", RANDOM_SERIAL)
    finally:
        await coord.async_cleanup_runtime_state()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "saved",
    [
        None,
        [],
        {},
        {"failures": "bad"},
        {
            "next_retry_utc": "invalid",
            "failures": [
                None,
                {},
                {"failed_at": "invalid", "http_status": 500},
                {"failed_at": NOW.isoformat(), "http_status": 200},
            ],
        },
    ],
)
async def test_status_history_rejects_invalid_storage(hass, monkeypatch, saved):
    monkeypatch.setattr(health_mod.Store, "async_load", AsyncMock(return_value=saved))
    result = await async_load_status_history(hass, "entry")
    assert not result.get("failures")


@pytest.mark.asyncio
async def test_status_history_storage_failure_is_nonfatal(
    coordinator_factory, hass, monkeypatch, status_clock
):
    monkeypatch.setattr(
        health_mod.Store, "async_load", AsyncMock(side_effect=OSError("unavailable"))
    )
    assert await async_load_status_history(hass, "entry") == {}
    health = coordinator_factory().evse_status_health
    await health.async_restore()
    monkeypatch.setattr(
        health_mod.Store, "async_save", AsyncMock(side_effect=OSError("full"))
    )
    error = server_error()
    error.enphase_error_status = "SECRET_PASSWORD"
    await health.async_failure(error)
    assert health.diagnostics()["failures"][0]["error_code"] is None
    assert health.diagnostics()["failures"][0]["request_id"] is None
    health.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [{"production": [500], "interval_minutes": 60}, {}])
async def test_only_fresh_sibling_acquisitions_extend_reachability(
    coordinator_factory, status_clock, payload
):
    from custom_components.enphase_ev.binary_sensor import (
        SiteCloudReachableBinarySensor,
    )
    from custom_components.enphase_ev.cloud_errors import cloud_error_code

    clock, _ = status_clock
    coord = coordinator_factory()
    coord._minimal_setup_refresh_active = True
    coord.update_interval = timedelta(seconds=15)
    coord.client.status = AsyncMock(side_effect=server_error())
    coord.client.lifetime_energy = AsyncMock(return_value=payload)
    coord.client.hems_consumption_lifetime = AsyncMock(return_value=None)
    coord.refresh_runner.async_run_refresh_plan = AsyncMock()
    old_success = NOW - timedelta(hours=1)
    coord.last_success_utc = old_success
    try:
        await coord.async_refresh()
        assert cloud_error_code(coord) == "service_unavailable"
        assert coord.last_success_utc == (NOW if payload else old_success)
        assert SiteCloudReachableBinarySensor(coord).is_on == bool(payload)
        if payload:
            assert coord.energy.site_energy["solar_production"].value_kwh == 0.5
        # Cached energy must not imply another successful cloud acquisition.
        clock.now += timedelta(seconds=31)
        clock.mono += 31
        await coord.async_refresh()
        assert coord.last_success_utc == (NOW if payload else old_success)
        assert not SiteCloudReachableBinarySensor(coord).is_on
        if payload:
            coord.client.lifetime_energy.assert_awaited_once()
    finally:
        await coord.async_cleanup_runtime_state()


@pytest.mark.asyncio
async def test_retired_status_runtime_cannot_start_new_work(
    coordinator_factory, status_clock
):
    coord = coordinator_factory()
    health = coord.evse_status_health
    await health.async_failure(server_error())
    await coord.async_cleanup_runtime_state()
    with pytest.raises(asyncio.CancelledError):
        await health.async_failure(server_error())
    with pytest.raises(asyncio.CancelledError):
        await health.async_success()
    fresh = EvseStatusHealth(coord)
    await fresh.async_restore()
    assert fresh.available
    assert fresh.diagnostics()["failures"] == []
    assert not fresh.cooldown_active


def test_diagnostics_tolerate_unavailable_battery_capabilities(
    coordinator_factory, monkeypatch
):
    from custom_components.enphase_ev.coordinator import EnphaseCoordinator

    def unavailable(_self):
        raise RuntimeError("battery capability temporarily unavailable")

    monkeypatch.setattr(
        EnphaseCoordinator, "battery_reserve_editable", property(unavailable)
    )
    metrics = coordinator_factory().collect_site_metrics()
    assert metrics["battery_reserve_editable"] is False


@pytest.mark.asyncio
async def test_degraded_startup_publishes_battery_without_gateway_power(
    coordinator_factory, config_entry, status_clock
):
    coord = coordinator_factory(data={})
    coord.config_entry = config_entry
    coord._selected_type_keys = {"iqevse", "encharge"}
    coord.client.status = AsyncMock(side_effect=server_error())
    coord.client.summary_v2 = AsyncMock(return_value=[])
    coord.client.latest_power = AsyncMock(
        side_effect=aiohttp.ClientError("power endpoint down")
    )
    coord.client.lifetime_energy = AsyncMock(return_value={})
    coord.client.battery_status = AsyncMock(
        return_value={"current_charge": "35%", "storages": []}
    )
    config_entry._async_set_state(coord.hass, ConfigEntryState.SETUP_IN_PROGRESS, None)
    try:
        await coord.async_bootstrap_first_refresh()
        initial = coord.integration_snapshot
        listener = Mock()
        unsub = coord.async_add_listener(listener)
        try:
            await coord.refresh_runner.async_startup_warmup_runner()
            assert coord.integration_snapshot != initial
            assert listener.call_count > 0
            assert EnphaseBatteryOverallChargeSensor(coord).available
            assert EnphaseBatteryOverallChargeSensor(coord).native_value == 35
            assert not EnphaseCurrentPowerConsumptionSensor(coord).available
            assert not coord.evse_status_available
        finally:
            unsub()
    finally:
        await coord.async_cleanup_runtime_state()


@pytest.mark.asyncio
async def test_unload_during_history_save_prevents_late_refresh_and_repairs(
    coordinator_factory, status_clock, monkeypatch, mock_issue_registry
):
    coord = coordinator_factory()
    coord.client.status = AsyncMock(side_effect=server_error())
    coord.energy._async_refresh_site_energy = AsyncMock()

    async def save(_data):
        await coord.async_cleanup_runtime_state()

    monkeypatch.setattr(health_mod.Store, "async_save", AsyncMock(side_effect=save))
    mock_issue_registry.created.clear()
    with pytest.raises(asyncio.CancelledError):
        await coord._async_update_data()
    coord.energy._async_refresh_site_energy.assert_not_awaited()
    assert not mock_issue_registry.created
    assert not coord.evse_status_health.cooldown_active


@pytest.mark.asyncio
@pytest.mark.parametrize("pause_at", ["followup", "history"])
async def test_recovery_keeps_cached_charger_unavailable_until_fresh_data_is_ready(
    coordinator_factory, status_clock, monkeypatch, pause_at
):
    coord = coordinator_factory(
        data={RANDOM_SERIAL: {"sn": RANDOM_SERIAL, "plugged": True, "faulted": False}}
    )
    coord._has_successful_refresh = True
    coord.client.status = AsyncMock(
        return_value={
            "evChargerData": [
                {"sn": RANDOM_SERIAL, "pluggedIn": False, "faulted": True}
            ],
            "ts": None,
        }
    )
    coord.client.summary_v2 = AsyncMock(return_value=[])
    coord.client.start_charging = AsyncMock()
    coord._async_resolve_post_status_evse_enrichments = AsyncMock(
        return_value=({}, {}, {}, {})
    )
    coord._async_run_post_status_refresh_pipeline = AsyncMock()
    coord._async_run_post_session_refresh_pipeline = AsyncMock()
    await coord.evse_status_health.async_failure(server_error())
    coord.evse_status_health.stop()
    charger = EnphaseBaseEntity(coord, RANDOM_SERIAL)
    charger.async_write_ha_state = Mock()
    unsub = coord.async_add_listener(charger._handle_coordinator_update)
    paused = asyncio.Event()
    release = asyncio.Event()

    async def pause(*_args, **_kwargs):
        paused.set()
        await release.wait()

    if pause_at == "followup":
        coord._async_run_post_status_refresh_pipeline.side_effect = pause
    else:
        monkeypatch.setattr(
            health_mod.Store, "async_save", AsyncMock(side_effect=pause)
        )
    refresh = asyncio.create_task(coord.async_refresh())
    try:
        await paused.wait()
        # An unrelated runtime publication must not revive the cached charger.
        coord.publish_runtime_state_update("power")
        assert charger.data["plugged"] is True
        assert not charger.available
        assert not coord.evse_status_available
        with pytest.raises(ServiceValidationError):
            await coord.async_start_charging(RANDOM_SERIAL, allow_unplugged=True)
        coord.client.start_charging.assert_not_awaited()
        release.set()
        await refresh
        assert coord.last_update_success
        assert coord.evse_status_available
        assert charger.available
        assert charger.data["plugged"] is False
        assert charger.data["faulted"] is True
    finally:
        release.set()
        await refresh
        unsub()
        await coord.async_cleanup_runtime_state()


def _simulate_status_outage(coord):
    coord._has_successful_refresh = True
    coord.client.status = AsyncMock(side_effect=server_error())
    coord.energy._async_refresh_site_energy = AsyncMock()


@pytest.mark.asyncio
async def test_summary_during_status_outage(coordinator_factory, status_clock):
    from custom_components.enphase_ev.binary_sensor import (
        ChargingBinarySensor,
        ConnectedBinarySensor,
        GatewayConnectedBinarySensor,
        PluggedInBinarySensor,
    )
    from custom_components.enphase_ev.sensor import (
        EnphaseStatusSensor,
        EnphaseLifetimeEnergySensor,
        EnphaseElectricalPhaseSensor,
        EnphaseLastReportedSensor,
    )

    clock, _ = status_clock
    sn = RANDOM_SERIAL
    coord = coordinator_factory(
        data={
            sn: {
                "charging": True,
                "faulted": True,
                "lifetime_kwh": 690.0,
                "dlb_active": True,
            }
        }
    )
    _simulate_status_outage(coord)
    report = NOW - timedelta(hours=5)
    item = dict(
        serialNumber=sn,
        lastReportedAt=report.isoformat(),
        status="NORMAL",
        phaseMode=1,
        lifeTimeConsumption=691982.13,
        isConnected=True,
        isLocallyConnected=True,
        activeConnection="wifi",
        gatewayConnectivityDetails=[{"gwConnStatus": 0}],
    )
    coord.client.summary_v2 = AsyncMock(return_value=[item])
    try:
        await coord.async_refresh()
        assert coord.last_update_success
        coord.client.summary_v2.assert_awaited_once()
        last = EnphaseLastReportedSensor(coord, sn)
        assert last.available and last.native_value == report
        assert last.extra_state_attributes["is_connected"] is None
        lifetime = EnphaseLifetimeEnergySensor(coord, sn)
        assert lifetime.available and lifetime.native_value == 691.98
        assert lifetime.extra_state_attributes["sampled_at_utc"] == report.isoformat()
        lifetime._last_value = 1500.0
        assert lifetime.native_value == 1500.0
        assert lifetime.extra_state_attributes["last_reset_at"] is None
        assert lifetime.extra_state_attributes["sampled_at_utc"] is None
        assert GatewayConnectedBinarySensor(coord, sn).is_on is None
        for sensor in (
            EnphaseStatusSensor,
            EnphaseElectricalPhaseSensor,
            ConnectedBinarySensor,
            ChargingBinarySensor,
            PluggedInBinarySensor,
        ):
            assert not sensor(coord, sn).available
        assert not coord.evse_control_status_available_for(sn)
        await coord.async_refresh()
        coord.client.summary_v2.assert_awaited_once()
        coord.client.status.assert_awaited_once()
        coord.summary.invalidate()
        item = {
            **item,
            "lastReportedAt": (NOW - timedelta(minutes=9)).isoformat(),
            "lifeTimeConsumption": 0,
            "phaseMode": " 3 ",
            "status": " NORMAL ",
            "commissioningStatus": 1,
            "dlbEnabled": 1,
            "reportingInterval": 300,
        }
        coord.client.summary_v2.return_value = [item]
        await coord.async_refresh()
        await coord.refresh_runner.async_refresh_evse_summary_for_warmup()
        assert coord.summary.fresh_rows()
        assert coord.energy._lifetime_guard[sn].pending_count == 0
        assert (
            EnphaseLastReportedSensor(coord, sn).extra_state_attributes[
                "reporting_interval"
            ]
            == 300
        )
        health = EnphaseStatusSensor(coord, sn)
        assert health.extra_state_attributes["commissioned"] is True
        assert health.available and health.native_value == "Normal"
        assert coord.evse_summary_read_available(sn, "status")
        assert health.extra_state_attributes["charger_problem"] is None
        phase = EnphaseElectricalPhaseSensor(coord, sn)
        assert phase.available and phase.native_value == "Three Phase"
        assert phase.extra_state_attributes["dlb_enabled"] is True
        assert phase.extra_state_attributes["dlb_active"] is None
        assert ConnectedBinarySensor(coord, sn).available
        assert ConnectedBinarySensor(coord, sn).is_on
        assert GatewayConnectedBinarySensor(coord, sn).is_on is True
        assert not ChargingBinarySensor(coord, sn).available
        assert not coord.evse_control_status_available_for(sn)
        clock.now += timedelta(seconds=61)
        clock.mono += 61
        assert not health.available
        assert not coord.evse_summary_read_available(sn, "status")
        assert GatewayConnectedBinarySensor(coord, sn).is_on is None
        coord.summary.invalidate()
        coord.client.summary_v2.side_effect = RuntimeError("summary down")
        await coord.async_refresh()
        assert coord.last_update_success
        assert not EnphaseLastReportedSensor(coord, sn).available
        coord.client.status.side_effect = None
        coord.client.status.return_value = {
            "evChargerData": [{"sn": sn, "charging": False}]
        }
        clock.now += timedelta(minutes=15)
        clock.mono += 900
        await coord.async_refresh()
        assert coord.evse_status_available
        assert ChargingBinarySensor(coord, sn).available
    finally:
        await coord.async_cleanup_runtime_state()


@pytest.mark.asyncio
async def test_outage_summary_requires_unique_report_and_matching_flags(
    coordinator_factory, status_clock
):
    from custom_components.enphase_ev.summary_fallback import (
        apply_outage_summary,
        outage_readings,
    )

    clock, _ = status_clock
    sn = RANDOM_SERIAL
    coord = coordinator_factory(data={})
    row = {
        "serialNumber": sn,
        "lastReportedAt": NOW.isoformat(),
        "isConnected": False,
        "status": "NORMAL",
        "lifeTimeConsumption": "nan",
    }
    coord.client.summary_v2 = AsyncMock()
    data = {}

    async def observe(*items):
        coord.client.summary_v2.return_value = list(items)
        await coord.summary.async_fetch(force=True)
        apply_outage_summary(coord, data)
        return outage_readings(data.get(sn, {}))

    try:
        assert not await observe(row, row)
        padded = dict(row, serialNumber=f" {sn} ")
        assert not await observe(row, padded)
        assert not await observe(
            None, dict(row, isRetired=True), dict(row, serialNumber="other")
        )
        assert not await observe(dict(row, lastReportedAt=None))
        assert not await observe(
            dict(row, lastReportedAt=(NOW + timedelta(seconds=1)).isoformat())
        )
        assert not data
        for epoch in (NOW.timestamp(), int(NOW.timestamp() * 1000)):
            fields = await observe(dict(row, lastReportedAt=epoch))
            assert fields["last_reported_at"] == NOW.isoformat()
            assert fields["status"] == "NORMAL"
        fields = await observe(padded)
        assert fields["status"] == "NORMAL"
        assert "connected" not in fields
        assert "lifetime_kwh" not in fields
        assert "phase_mode" not in fields
        assert "status" not in await observe(dict(row, status=" "))
        assert (await observe(dict(row, status="OFFLINE")))["connected"] is False
        clock.now += timedelta(minutes=10)
        assert not outage_readings(data[sn])
        coord.begin_cached_reload(None)
        assert not await observe()
        coord.data = data
        await coord.evse_status_health.async_failure(server_error())
        from custom_components.enphase_ev.sensor import EnphaseStatusSensor

        assert not EnphaseStatusSensor(coord, sn).available
    finally:
        await coord.async_cleanup_runtime_state()


@pytest.mark.asyncio
async def test_summary_expiry_cancelled_on_unload_during_outage(
    coordinator_factory, status_clock
):
    coord = coordinator_factory()
    _simulate_status_outage(coord)
    coord.client.summary_v2 = AsyncMock(
        return_value=[
            {"serialNumber": RANDOM_SERIAL, "lastReportedAt": NOW.isoformat()}
        ]
    )
    try:
        await coord.async_refresh()
        assert coord.evse_runtime._cancel_charger_read_expiry is not None
    finally:
        await coord.async_cleanup_runtime_state()
    assert coord.evse_runtime._cancel_charger_read_expiry is None


@pytest.mark.asyncio
async def test_outage_rejects_older_charger_reports(coordinator_factory, status_clock):
    from custom_components.enphase_ev.const import EVSE_LAST_REPORT_FALLBACK
    from custom_components.enphase_ev.summary_fallback import (
        apply_outage_summary,
        outage_readings,
    )

    sn = RANDOM_SERIAL
    coord = coordinator_factory()
    coord.client.summary_v2 = AsyncMock()
    row = {"last_reported_at": NOW.isoformat()}

    async def read(minutes):
        coord.client.summary_v2.return_value = (
            []
            if minutes is None
            else [
                {
                    "serialNumber": sn,
                    "lastReportedAt": (NOW - timedelta(minutes=minutes)).isoformat(),
                    "phaseMode": 1,
                }
            ]
        )
        await coord.summary.async_fetch(force=True)
        apply_outage_summary(coord, {sn: row})
        return outage_readings(row)

    try:
        assert not await read(4)
        row[EVSE_LAST_REPORT_FALLBACK] = True
        assert (await read(4))["phase_mode"] == 1
        assert (await read(1))["last_reported_at"] == (
            NOW - timedelta(minutes=1)
        ).isoformat()
        assert not await read(None)
        assert not await read(2)
        assert (await read(0))["last_reported_at"] == NOW.isoformat()
    finally:
        await coord.async_cleanup_runtime_state()


@pytest.mark.asyncio
async def test_idle_recovery_refreshes_expired_active_summary(
    coordinator_factory, status_clock
):
    clock, _ = status_clock
    coord = coordinator_factory()
    coord.client.summary_v2 = AsyncMock(
        side_effect=[[{"status": "old"}], [{"status": "new"}]]
    )
    try:
        summary = coord.summary
        summary.prepare_refresh(want_fast=True, target_interval=60)
        await summary.async_fetch()
        clock.mono += 30
        clock.now += timedelta(seconds=30)
        assert not summary.prepare_refresh(want_fast=False, target_interval=None)
        assert await summary.async_fetch() == [{"status": "old"}]
        clock.mono += 120
        clock.now += timedelta(seconds=120)
        assert summary.prepare_refresh(want_fast=False, target_interval=None)
        assert await summary.async_fetch() == [{"status": "new"}]
    finally:
        await coord.async_cleanup_runtime_state()


@pytest.mark.asyncio
async def test_recovery_does_not_replay_outage_meter(coordinator_factory, status_clock):
    from custom_components.enphase_ev.sensor import EnphaseLifetimeEnergySensor

    clock, _ = status_clock
    sn = RANDOM_SERIAL
    coord = coordinator_factory()
    coord._has_successful_refresh = True
    coord.energy._async_refresh_site_energy = AsyncMock()
    coord.client.status = AsyncMock(
        side_effect=[server_error(), {"evChargerData": [{"sn": sn, "charging": False}]}]
    )
    coord.client.summary_v2 = AsyncMock(
        side_effect=[
            [
                {
                    "serialNumber": sn,
                    "lastReportedAt": NOW.isoformat(),
                    "lifeTimeConsumption": 692000,
                }
            ],
            RuntimeError("summary down"),
        ]
    )
    try:
        await coord.async_refresh()
        meter = EnphaseLifetimeEnergySensor(coord, sn)
        meter._last_value = 1500.0
        assert meter.native_value == 1500.0
        clock.now += timedelta(seconds=61)
        clock.mono += 61
        await coord.async_refresh()
        assert coord.evse_status_available
        assert coord.client.summary_v2.await_count == 2
        assert not coord.summary.fresh_rows()
        assert coord.data[sn].get("lifetime_kwh") is None
        meter._data = coord.data[sn]
        assert meter.native_value == 1500.0
        assert meter.extra_state_attributes["sampled_at_utc"] is None
    finally:
        await coord.async_cleanup_runtime_state()


def test_outage_clock_changes_do_not_change_snapshot():
    from custom_components.enphase_ev.integration_snapshot import freeze_charger_data
    from custom_components.enphase_ev.summary_fallback import (
        SUMMARY_UNTIL,
        REPORT_UNTIL,
        READINGS,
    )

    row = {READINGS: {"status": "NORMAL"}, SUMMARY_UNTIL: NOW, REPORT_UNTIL: NOW}
    first = freeze_charger_data({RANDOM_SERIAL: row})
    row[SUMMARY_UNTIL] = row[REPORT_UNTIL] = NOW + timedelta(minutes=1)
    assert freeze_charger_data({RANDOM_SERIAL: row}, previous=first) is first


@pytest.mark.asyncio
async def test_report_expiry_dispatches_before_summary_expiry(
    coordinator_factory, status_clock, monkeypatch
):
    from custom_components.enphase_ev import evse_runtime
    from custom_components.enphase_ev.sensor import (
        EnphaseStatusSensor,
        EnphaseLastReportedSensor,
    )

    clock, _ = status_clock
    sn = RANDOM_SERIAL
    schedule = Mock(return_value=Mock())
    monkeypatch.setattr(evse_runtime, "async_call_later", schedule)
    coord = coordinator_factory()
    _simulate_status_outage(coord)
    coord.client.summary_v2 = AsyncMock(
        return_value=[
            {
                "serialNumber": sn,
                "lastReportedAt": (NOW - timedelta(minutes=9)).isoformat(),
                "status": "NORMAL",
            }
        ]
    )
    try:
        await coord.async_refresh()
        listener = Mock()
        unsubscribe = coord.async_add_listener(listener)
        try:
            assert EnphaseStatusSensor(coord, sn).available
            for seconds in (60, 540):
                _, delay, expire = schedule.call_args.args
                assert delay == seconds
                clock.now += timedelta(seconds=seconds)
                clock.mono += seconds
                expire(clock.now)
                listener.assert_called_once()
                listener.reset_mock()
                assert not EnphaseStatusSensor(coord, sn).available
                assert EnphaseLastReportedSensor(coord, sn).available is (seconds == 60)
        finally:
            unsubscribe()
    finally:
        await coord.async_cleanup_runtime_state()


@pytest.mark.asyncio
@pytest.mark.parametrize("reusable", [True, False])
async def test_status_timeout_during_recovery_respects_transport_backoff(
    coordinator_factory, status_clock, reusable
):
    from custom_components.enphase_ev.sensor import EnphaseStatusSensor

    clock, _ = status_clock
    sn = RANDOM_SERIAL
    coord = coordinator_factory(data={sn: {"lifetime_kwh": 1500.0}})
    _simulate_status_outage(coord)
    coord.client.summary_v2 = AsyncMock(
        return_value=[
            {
                "serialNumber": sn,
                "status": "NORMAL",
                "lastReportedAt": NOW.isoformat(),
                "lifeTimeConsumption": 692000,
            }
        ]
    )
    try:
        await coord.async_refresh()
        if reusable:
            coord._status_payload_cache = {
                "evChargerData": [{"sn": sn, "charging": True}]
            }
            coord._mark_payload_endpoint_success(
                "status", success_mono=clock.mono, success_utc=clock.now
            )
        clock.now += timedelta(seconds=61)
        clock.mono += 61
        coord.client.status.side_effect = asyncio.TimeoutError()
        await coord.async_refresh()
        assert coord.client.status.await_count == 2
        assert coord.last_update_success is reusable
        assert (coord._backoff_until is None) is reusable
        coord.client.summary_v2.assert_awaited_once()
        assert not coord.evse_status_available
        assert EnphaseStatusSensor(coord, sn).available
        assert coord.energy._lifetime_guard[sn].pending_count == 0
        assert not coord.evse_control_status_available_for(sn)
    finally:
        await coord.async_cleanup_runtime_state()


@pytest.mark.asyncio
@pytest.mark.parametrize("age", [0, 590, 18000, None])
async def test_failed_summary_preserves_reload_deadline(
    coordinator_factory, status_clock, monkeypatch, age
):
    from custom_components.enphase_ev.sensor import (
        EnphaseElectricalPhaseSensor,
        EnphaseStatusSensor,
    )

    clock, _ = status_clock
    sn = RANDOM_SERIAL
    coord = coordinator_factory()
    coord.begin_cached_reload(None)
    expiry = NOW + timedelta(seconds=30)
    monkeypatch.setattr(coord.summary, "read_deadline", lambda: expiry)
    rows = {sn: {}}
    coord.apply_warmup_evse_summary(
        [
            {
                "serialNumber": sn,
                "status": "NORMAL",
                "phaseMode": 1,
                "lastReportedAt": (
                    (NOW - timedelta(seconds=age)).isoformat()
                    if age is not None
                    else None
                ),
            }
        ],
        rows,
    )
    coord.publish_enrichment(rows)
    _simulate_status_outage(coord)
    coord.client.summary_v2 = AsyncMock(side_effect=RuntimeError("summary offline"))
    try:
        await coord.async_refresh()
        assert not coord.evse_status_available
        for sensor in (EnphaseStatusSensor, EnphaseElectricalPhaseSensor):
            assert sensor(coord, sn).available is (age in (0, 590))
        assert not coord.evse_control_status_available_for(sn)
        clock.now = NOW + timedelta(seconds=10) if age == 590 else expiry
        assert not EnphaseStatusSensor(coord, sn).available
        assert not EnphaseElectricalPhaseSensor(coord, sn).available
    finally:
        await coord.async_cleanup_runtime_state()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "incomplete",
    [{}, {"evChargerData": [{"sn": RANDOM_SERIAL}, {"sn": RANDOM_SERIAL}]}],
)
async def test_recovery_waits_for_authoritative_status(
    coordinator_factory, status_clock, incomplete
):
    from custom_components.enphase_ev.sensor import EnphaseStatusSensor

    clock, _ = status_clock
    sn = RANDOM_SERIAL
    coord = coordinator_factory()
    _simulate_status_outage(coord)
    coord.client.status.side_effect = [
        server_error(503),
        incomplete,
        {"evChargerData": [{"sn": sn, "charging": False}]},
    ]
    coord.client.summary_v2 = AsyncMock(
        return_value=[
            {"serialNumber": sn, "status": "NORMAL", "lastReportedAt": NOW.isoformat()}
        ]
    )
    try:
        await coord.async_refresh()
        clock.now += timedelta(seconds=61)
        clock.mono += 61
        await coord.async_refresh()
        assert coord.last_update_success
        assert not coord.evse_status_available
        assert not coord.evse_control_status_available_for(sn)
        assert EnphaseStatusSensor(coord, sn).available
        coord.client.summary_v2.assert_awaited_once()
        await coord.async_refresh()
        assert coord.evse_control_status_available_for(sn)
        assert coord.client.summary_v2.await_count == 2
    finally:
        await coord.async_cleanup_runtime_state()


@pytest.mark.asyncio
async def test_outage_total_survives_recovery_until_new_meter_sample(
    coordinator_factory, status_clock
):
    from custom_components.enphase_ev.sensor import EnphaseLifetimeEnergySensor
    from custom_components.enphase_ev.summary_fallback import CARRIED_METER

    clock, _ = status_clock
    sn = RANDOM_SERIAL
    coord = coordinator_factory(data={sn: {"lifetime_kwh": 4.0}})
    _simulate_status_outage(coord)
    item = {
        "serialNumber": sn,
        "lastReportedAt": NOW.isoformat(),
        "lifeTimeConsumption": 6000,
    }
    coord.client.summary_v2 = AsyncMock(return_value=[item])
    try:
        await coord.async_refresh()
        meter = EnphaseLifetimeEnergySensor(coord, sn)
        assert meter.native_value == 6.0
        clock.mono += 61
        clock.now += timedelta(seconds=61)
        coord.client.status.side_effect = None
        coord.client.status.return_value = {
            "evChargerData": [{"sn": sn, "charging": False}]
        }
        coord.client.summary_v2.return_value = [{"serialNumber": sn}]
        await coord.async_refresh()
        assert coord.evse_status_available
        assert coord.data[sn][CARRIED_METER] == 6
        meter._data = coord.data[sn]
        assert meter.native_value == 6.0
        assert meter.extra_state_attributes["last_reset_at"] is None
        assert meter.extra_state_attributes["sampled_at_utc"] is None
        coord.summary.invalidate()
        coord.client.summary_v2.return_value = [
            dict(item, lastReportedAt=clock.now.isoformat(), lifeTimeConsumption=7000)
        ]
        await coord.async_refresh()
        assert CARRIED_METER not in coord.data[sn]
        assert EnphaseLifetimeEnergySensor(coord, sn).native_value == 7.0
    finally:
        await coord.async_cleanup_runtime_state()
