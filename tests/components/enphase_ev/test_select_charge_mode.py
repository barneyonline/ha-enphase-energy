import asyncio
import json
import time
from datetime import UTC, datetime, timedelta
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from homeassistant.exceptions import ServiceValidationError

from custom_components.enphase_ev.api import OptionalEndpointUnavailable
from custom_components.enphase_ev.runtime_data import EnphaseRuntimeData
from tests.components.enphase_ev.random_ids import (
    RANDOM_SERIAL,
    RANDOM_SERIAL_ALT,
    RANDOM_SITE_ID,
)

from .conftest import confirm_cached_reload_chargers

from .device_info_helpers import device_info_fields


@pytest.mark.asyncio
async def test_charge_mode_select(hass, monkeypatch):
    from custom_components.enphase_ev.const import (
        CONF_COOKIE,
        CONF_EAUTH,
        CONF_SCAN_INTERVAL,
        CONF_SERIALS,
        CONF_SITE_ID,
    )
    from custom_components.enphase_ev.coordinator import EnphaseCoordinator
    from custom_components.enphase_ev.select import ChargeModeSelect

    cfg = {
        CONF_SITE_ID: RANDOM_SITE_ID,
        CONF_SERIALS: [RANDOM_SERIAL],
        CONF_EAUTH: "EAUTH",
        CONF_COOKIE: "COOKIE",
        CONF_SCAN_INTERVAL: 30,
    }
    from custom_components.enphase_ev import coordinator as coord_mod

    monkeypatch.setattr(
        coord_mod, "async_get_clientsession", lambda *args, **kwargs: object()
    )
    coord = EnphaseCoordinator(hass, cfg)

    # preload coordinator state
    coord.data = {RANDOM_SERIAL: {"charge_mode": "SCHEDULED_CHARGING"}}

    class StubClient:
        async def set_charge_mode(
            self, sn: str, mode: str, *, previous_mode: str | None = None
        ):
            return {"status": "accepted", "mode": mode}

    coord.client = StubClient()
    coord.evse_runtime.async_set_charge_mode = AsyncMock(
        wraps=coord.evse_runtime.async_set_charge_mode
    )

    # Avoid exercising Debouncer / hass loop; stub refresh
    async def _noop():
        return None

    coord.async_request_refresh = _noop  # type: ignore[attr-defined]

    sel = ChargeModeSelect(coord, RANDOM_SERIAL)
    assert "Green" in sel.options
    assert sel.current_option == "Scheduled"

    await sel.async_select_option("Manual")
    coord.evse_runtime.async_set_charge_mode.assert_awaited_once_with(
        RANDOM_SERIAL,
        "MANUAL_CHARGING",
        previous_mode="SCHEDULED_CHARGING",
    )
    # Accepted requests remain separate from confirmed mode.
    assert RANDOM_SERIAL not in coord._charge_mode_cache
    assert (
        coord.evse_runtime.snapshot.pending_charge_modes[RANDOM_SERIAL]
        == "MANUAL_CHARGING"
    )
    assert sel.available is True


@pytest.mark.asyncio
async def test_charge_mode_select_ignores_current_option(hass, monkeypatch) -> None:
    from custom_components.enphase_ev.const import (
        CONF_COOKIE,
        CONF_EAUTH,
        CONF_SCAN_INTERVAL,
        CONF_SERIALS,
        CONF_SITE_ID,
    )
    from custom_components.enphase_ev.coordinator import EnphaseCoordinator
    from custom_components.enphase_ev.select import ChargeModeSelect

    cfg = {
        CONF_SITE_ID: RANDOM_SITE_ID,
        CONF_SERIALS: [RANDOM_SERIAL],
        CONF_EAUTH: "EAUTH",
        CONF_COOKIE: "COOKIE",
        CONF_SCAN_INTERVAL: 30,
    }
    from custom_components.enphase_ev import coordinator as coord_mod

    monkeypatch.setattr(
        coord_mod, "async_get_clientsession", lambda *args, **kwargs: object()
    )
    coord = EnphaseCoordinator(hass, cfg)
    coord.data = {RANDOM_SERIAL: {"charge_mode": "MANUAL_CHARGING"}}
    coord.async_request_refresh = AsyncMock()

    class StubClient:
        set_charge_mode = AsyncMock()

    coord.client = StubClient()

    await ChargeModeSelect(coord, RANDOM_SERIAL).async_select_option("Manual")

    coord.client.set_charge_mode.assert_not_awaited()
    coord.async_request_refresh.assert_not_awaited()


@pytest.mark.asyncio
async def test_async_setup_entry_falls_back_to_generic_listener_for_selects(
    hass, config_entry, coordinator_factory, monkeypatch
) -> None:
    from custom_components.enphase_ev.select import async_setup_entry

    coord = coordinator_factory()
    config_entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    callbacks: list = []

    monkeypatch.setattr(coord, "async_add_topology_listener", None, raising=False)
    monkeypatch.setattr(
        coord,
        "async_add_listener",
        lambda callback: callbacks.append(callback) or (lambda: None),
    )

    await async_setup_entry(hass, config_entry, lambda *_args, **_kwargs: None)

    assert callbacks


@pytest.mark.asyncio
async def test_charge_mode_select_scheduled_requires_enabled_schedule(
    hass, monkeypatch
) -> None:
    from homeassistant.exceptions import HomeAssistantError

    from custom_components.enphase_ev.const import (
        CONF_COOKIE,
        CONF_EAUTH,
        CONF_SCAN_INTERVAL,
        CONF_SERIALS,
        CONF_SITE_ID,
    )
    from custom_components.enphase_ev.coordinator import EnphaseCoordinator
    from custom_components.enphase_ev.select import ChargeModeSelect

    cfg = {
        CONF_SITE_ID: RANDOM_SITE_ID,
        CONF_SERIALS: [RANDOM_SERIAL],
        CONF_EAUTH: "EAUTH",
        CONF_COOKIE: "COOKIE",
        CONF_SCAN_INTERVAL: 30,
    }
    from custom_components.enphase_ev import coordinator as coord_mod

    monkeypatch.setattr(
        coord_mod, "async_get_clientsession", lambda *args, **kwargs: object()
    )
    coord = EnphaseCoordinator(hass, cfg)
    coord.data = {RANDOM_SERIAL: {"charge_mode": "MANUAL_CHARGING"}}

    class StubClient:
        async def set_charge_mode(
            self, sn: str, mode: str, *, previous_mode: str | None = None
        ):
            err = aiohttp.ClientResponseError(
                request_info=SimpleNamespace(real_url="https://example.test"),
                history=(),
                status=400,
                message="HTTP error from Enphase endpoint (status=400)",
            )
            err.enphase_scheduler_error = {
                "code": "iqevc_sch_10031",
                "display": "No Schedules enabled for Scheduled Charging",
            }
            raise err

    coord.client = StubClient()

    coord.async_request_refresh = AsyncMock()  # type: ignore[attr-defined]

    sel = ChargeModeSelect(coord, RANDOM_SERIAL)

    with pytest.raises(
        HomeAssistantError, match="Enable at least one schedule before selecting"
    ):
        await sel.async_select_option("Scheduled")


@pytest.mark.asyncio
async def test_charge_mode_select_reraises_unknown_scheduler_error(
    hass, monkeypatch
) -> None:
    from custom_components.enphase_ev.const import (
        CONF_COOKIE,
        CONF_EAUTH,
        CONF_SCAN_INTERVAL,
        CONF_SERIALS,
        CONF_SITE_ID,
    )
    from custom_components.enphase_ev.coordinator import EnphaseCoordinator
    from custom_components.enphase_ev.select import ChargeModeSelect

    cfg = {
        CONF_SITE_ID: RANDOM_SITE_ID,
        CONF_SERIALS: [RANDOM_SERIAL],
        CONF_EAUTH: "EAUTH",
        CONF_COOKIE: "COOKIE",
        CONF_SCAN_INTERVAL: 30,
    }
    from custom_components.enphase_ev import coordinator as coord_mod

    monkeypatch.setattr(
        coord_mod, "async_get_clientsession", lambda *args, **kwargs: object()
    )
    coord = EnphaseCoordinator(hass, cfg)
    coord.data = {RANDOM_SERIAL: {"charge_mode": "MANUAL_CHARGING"}}

    error_message = json.dumps(
        {
            "error": {
                "displayMessage": "Invalid Input",
                "errorMessageCode": "some_other_code",
            }
        }
    )

    class StubClient:
        async def set_charge_mode(
            self, sn: str, mode: str, *, previous_mode: str | None = None
        ):
            raise aiohttp.ClientResponseError(
                request_info=SimpleNamespace(real_url="https://example.test"),
                history=(),
                status=400,
                message=error_message,
            )

    coord.client = StubClient()

    coord.async_request_refresh = AsyncMock()  # type: ignore[attr-defined]

    sel = ChargeModeSelect(coord, RANDOM_SERIAL)

    with pytest.raises(aiohttp.ClientResponseError):
        await sel.async_select_option("Scheduled")


def test_parse_scheduler_error_handles_invalid_payloads() -> None:
    from custom_components.enphase_ev.select import _parse_scheduler_error

    assert _parse_scheduler_error("") == (None, None)
    assert _parse_scheduler_error("not-json") == (None, None)
    assert _parse_scheduler_error(json.dumps(["bad"])) == (None, None)
    assert _parse_scheduler_error(json.dumps({"error": "bad"})) == (None, None)


def test_select_helper_fallbacks() -> None:
    from custom_components.enphase_ev import select as select_mod

    coord = SimpleNamespace(
        inventory_view=SimpleNamespace(
            has_type=lambda type_key: type_key == "envoy",
            type_bucket=lambda _key: None,
            type_device_info=lambda _key: None,
            has_type_for_entities=lambda type_key: type_key == "envoy",
        ),
        site_id="site",
        battery_has_encharge=True,
        battery_write_access_confirmed=None,
        battery_user_is_owner=True,
        battery_user_is_installer=False,
        battery_profile_selection_available=None,
        battery_controls_available=True,
    )

    assert select_mod._type_available(coord, "envoy") is True
    assert select_mod._retain_system_profile(coord) is True

    coord.battery_write_access_confirmed = False
    coord.battery_write_access_confirmed = None

    coord.battery_profile_selection_available = False
    assert select_mod._retain_system_profile(coord) is False

    coord.battery_profile_selection_available = None
    coord.battery_controls_available = False
    assert select_mod._retain_system_profile(coord) is False

    coord.battery_controls_available = True
    coord.battery_user_is_owner = False
    coord.battery_user_is_installer = False
    assert select_mod._retain_system_profile(coord) is False

    coord.inventory_view.has_type_for_entities = lambda _type_key: False
    coord.battery_user_is_owner = True
    assert select_mod._retain_system_profile(coord) is False


def test_charge_mode_preference_fallback_handles_bad_data() -> None:
    from custom_components.enphase_ev.evse_runtime import EvseRuntime

    class BadDataCoordinator:
        @property
        def data(self):
            raise RuntimeError

    runtime = EvseRuntime(BadDataCoordinator())
    assert runtime.charge_mode_preference_fallback(RANDOM_SERIAL) is None


def test_charge_mode_select_current_option_paths(coordinator_factory):
    from custom_components.enphase_ev.const import STORM_GUARD_CACHE_TTL
    from custom_components.enphase_ev.select import ChargeModeSelect

    coord = coordinator_factory()
    coord.data[RANDOM_SERIAL]["charge_mode_pref"] = "GREEN_CHARGING"
    coord.data[RANDOM_SERIAL]["charge_mode"] = "MANUAL_CHARGING"

    sel = ChargeModeSelect(coord, RANDOM_SERIAL)
    assert sel.current_option == "Green"

    coord.data[RANDOM_SERIAL]["charge_mode_pref"] = ""
    coord.data[RANDOM_SERIAL]["charge_mode"] = "experimental_mode"
    assert sel.current_option is None

    coord.set_charge_mode_cache(RANDOM_SERIAL, "SCHEDULED_CHARGING")
    coord.data[RANDOM_SERIAL]["charge_mode"] = "CUSTOM"
    assert sel.current_option == "Scheduled"

    coord.data[RANDOM_SERIAL]["charge_mode"] = ""
    coord._battery_profile_devices_last_success_mono = time.monotonic()  # noqa: SLF001
    coord._battery_profile_devices = [  # noqa: SLF001
        {"uuid": "evse-1", "chargeMode": "GREEN", "enable": True}
    ]
    coord._charge_mode_cache.clear()  # noqa: SLF001
    assert sel.current_option == "Green"

    coord._battery_profile_devices_last_success_mono = (  # noqa: SLF001
        time.monotonic() - STORM_GUARD_CACHE_TTL
    )
    coord._charge_mode_cache.clear()  # noqa: SLF001
    assert sel.current_option is None

    coord.data[RANDOM_SERIAL]["schedule_type"] = "greencharging"
    assert sel.current_option == "Green"


def test_charge_mode_select_uses_smart_label_for_smart_mode(coordinator_factory):
    from custom_components.enphase_ev.select import ChargeModeSelect

    coord = coordinator_factory()
    coord.data[RANDOM_SERIAL]["charge_mode_pref"] = "SMART_CHARGING"
    coord.data[RANDOM_SERIAL]["charge_mode"] = "SMART_CHARGING"

    sel = ChargeModeSelect(coord, RANDOM_SERIAL)

    assert "Smart" in sel.options
    assert "Green" not in sel.options
    assert sel.current_option == "Smart"


@pytest.mark.asyncio
@pytest.mark.parametrize("initial_source", ["data", "cache"])
@pytest.mark.parametrize(
    "solar_mode,label", [("SMART_CHARGING", "Smart"), ("GREEN_CHARGING", "Green")]
)
async def test_charge_mode_service_wrapper_preserves_solar_mode_after_manual(
    coordinator_factory, solar_mode, label, initial_source
):
    """A saved automation must remain valid after confirmed manual charging."""
    from custom_components.enphase_ev.select import ChargeModeSelect

    coord = coordinator_factory()
    if initial_source == "data":
        coord.data[RANDOM_SERIAL].update(
            charge_mode_pref=solar_mode, charge_mode=solar_mode
        )
    else:
        coord.set_charge_mode_cache(RANDOM_SERIAL, solar_mode)
    coord.client.set_charge_mode = AsyncMock(return_value={"status": "accepted"})
    coord.async_request_refresh = AsyncMock()
    sel = ChargeModeSelect(coord, RANDOM_SERIAL)
    assert label in sel.options

    await sel.async_handle_select_option("Manual")
    coord.data[RANDOM_SERIAL].update(
        charge_mode_pref="MANUAL_CHARGING", charge_mode="MANUAL_CHARGING"
    )
    coord.client.charge_mode = AsyncMock(return_value="MANUAL_CHARGING")
    assert (
        await coord.evse_runtime.async_get_charge_mode(RANDOM_SERIAL)
        == "MANUAL_CHARGING"
    )
    coord.client.set_charge_mode.reset_mock()

    await sel.async_handle_select_option(label)

    coord.client.set_charge_mode.assert_awaited_once_with(
        RANDOM_SERIAL, solar_mode, previous_mode="MANUAL_CHARGING"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "modes,labels",
    [
        (("SMART_CHARGING",), ["Smart"]),
        (("GREEN_CHARGING",), ["Green"]),
        (("SMART_CHARGING", "GREEN_CHARGING"), ["Smart", "Green"]),
        ((), []),
    ],
)
async def test_charge_mode_service_wrapper_uses_advertised_solar_modes(
    coordinator_factory, modes, labels
):
    """A startup in Manual retains exactly the scheduler's solar choices."""
    from custom_components.enphase_ev.select import ChargeModeSelect

    coord = coordinator_factory()
    coord.data[RANDOM_SERIAL].update(charge_mode_pref="MANUAL_CHARGING")
    coord.client.charge_mode_solar_modes = lambda _sn: modes
    coord.client.set_charge_mode = AsyncMock(return_value={"status": "accepted"})
    coord.async_request_refresh = AsyncMock()
    sel = ChargeModeSelect(coord, RANDOM_SERIAL)
    assert sel.options == ["Manual", "Scheduled", *labels]
    previous_mode = "MANUAL_CHARGING"
    for mode, label in zip(modes, labels, strict=True):
        coord.client.set_charge_mode.reset_mock()
        await sel.async_handle_select_option(label)
        coord.client.set_charge_mode.assert_awaited_once_with(
            RANDOM_SERIAL, mode, previous_mode=previous_mode
        )
        coord.client.charge_mode = AsyncMock(return_value=mode)
        assert await coord.evse_runtime.async_get_charge_mode(RANDOM_SERIAL) == mode
        previous_mode = mode
    for label in {"Smart", "Green"} - set(labels):
        coord.client.set_charge_mode.reset_mock()
        with pytest.raises(ServiceValidationError):
            await sel.async_handle_select_option(label)
        coord.client.set_charge_mode.assert_not_awaited()


@pytest.mark.asyncio
async def test_charge_mode_rejects_smart_on_green_charger(coordinator_factory):
    from custom_components.enphase_ev.select import ChargeModeSelect

    coord = coordinator_factory()
    coord.client.set_charge_mode = AsyncMock()
    sel = ChargeModeSelect(coord, RANDOM_SERIAL)
    with pytest.raises(ServiceValidationError):
        await sel.async_select_option("Smart")
    coord.client.set_charge_mode.assert_not_awaited()


@pytest.mark.asyncio
async def test_charge_mode_solar_context_is_per_charger_and_localized(
    coordinator_factory,
):
    from custom_components.enphase_ev.labels import async_prime_label_translations
    from custom_components.enphase_ev.select import ChargeModeSelect

    other = "SECOND-CHARGER"
    coord = coordinator_factory(serials=[RANDOM_SERIAL, other])
    coord.hass.config.language = "de"
    await async_prime_label_translations(coord.hass)
    coord.data[RANDOM_SERIAL].update(charge_mode_pref="SMART_CHARGING")
    coord.data[other].update(charge_mode_pref="GREEN_CHARGING")
    smart = ChargeModeSelect(coord, RANDOM_SERIAL)
    green = ChargeModeSelect(coord, other)
    assert "Smart" in smart.options
    assert "Grün" in green.options
    for sn in (RANDOM_SERIAL, other):
        coord.data[sn].update(charge_mode_pref="MANUAL_CHARGING")
        coord.set_charge_mode_cache(sn, "MANUAL_CHARGING")
    coord.client.set_charge_mode = AsyncMock(return_value={"status": "accepted"})
    coord.async_request_refresh = AsyncMock()
    await smart.async_handle_select_option("Smart")
    await green.async_handle_select_option("Grün")
    assert [call.args[1] for call in coord.client.set_charge_mode.await_args_list] == [
        "SMART_CHARGING",
        "GREEN_CHARGING",
    ]
    assert "Grün" not in smart.options
    assert "Smart" not in green.options


def test_charge_mode_updates_advertised_solar_choice(coordinator_factory):
    from custom_components.enphase_ev.select import ChargeModeSelect

    coord = coordinator_factory()
    coord.data[RANDOM_SERIAL].update(charge_mode_pref="MANUAL_CHARGING")
    sel = ChargeModeSelect(coord, RANDOM_SERIAL)
    coord.client.charge_mode_solar_modes = lambda _sn: ("SMART_CHARGING",)
    assert "Smart" in sel.options
    coord.client.charge_mode_solar_modes = lambda _sn: ("GREEN_CHARGING",)
    assert "Smart" not in sel.options
    assert sel.current_option == "Manual"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "solar_mode,label,key",
    [
        ("SMART_CHARGING", "Smart", "smartCharging"),
        ("GREEN_CHARGING", "Green", "greenCharging"),
    ],
)
async def test_partial_scheduler_response_preserves_solar_service_choice(
    coordinator_factory, solar_mode, label, key
):
    from custom_components.enphase_ev.select import ChargeModeSelect

    coord = coordinator_factory()
    coord.data[RANDOM_SERIAL]["charge_mode_pref"] = "MANUAL_CHARGING"
    manual = {"enabled": True, "chargingMode": "MANUAL_CHARGING"}
    coord.client._json = AsyncMock(
        return_value={
            "data": {
                "modes": {
                    "manualCharging": manual,
                    key: {"enabled": False, "chargingMode": solar_mode},
                }
            }
        }
    )
    assert await coord.client.charge_mode(RANDOM_SERIAL) == "MANUAL_CHARGING"
    sel = ChargeModeSelect(coord, RANDOM_SERIAL)
    assert label in sel.options

    coord.client._json = AsyncMock(
        return_value={"data": {"modes": {"manualCharging": manual}}}
    )
    assert await coord.client.charge_mode(RANDOM_SERIAL) == "MANUAL_CHARGING"
    coord.client.set_charge_mode = AsyncMock(return_value={"status": "accepted"})
    coord.async_request_refresh = AsyncMock()
    await sel.async_handle_select_option(label)
    coord.client.set_charge_mode.assert_awaited_once_with(
        RANDOM_SERIAL, solar_mode, previous_mode="MANUAL_CHARGING"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "old_mode,new_mode,new_label",
    [
        ("GREEN_CHARGING", "SMART_CHARGING", "Smart"),
        ("SMART_CHARGING", "GREEN_CHARGING", "Green"),
    ],
)
async def test_fresh_charger_solar_observation_replaces_old_scheduler_choices(
    coordinator_factory, old_mode, new_mode, new_label
):
    from custom_components.enphase_ev.select import ChargeModeSelect

    coord = coordinator_factory()
    old_key = "smartCharging" if old_mode == "SMART_CHARGING" else "greenCharging"
    coord.client._json = AsyncMock(
        return_value={
            "data": {"modes": {old_key: {"enabled": True, "chargingMode": old_mode}}}
        }
    )
    assert await coord.client.charge_mode(RANDOM_SERIAL) == old_mode
    coord.data[RANDOM_SERIAL]["charge_mode_pref"] = old_mode
    sel = ChargeModeSelect(coord, RANDOM_SERIAL)
    assert sel.current_option is not None

    coord.data[RANDOM_SERIAL]["charge_mode_pref"] = new_mode
    coord.data[RANDOM_SERIAL]["fetched_at_utc"] = (
        datetime.now(UTC) + timedelta(seconds=1)
    ).isoformat()
    assert sel.current_option == new_label
    coord.data[RANDOM_SERIAL]["charge_mode_pref"] = "MANUAL_CHARGING"
    coord.set_charge_mode_cache(RANDOM_SERIAL, "MANUAL_CHARGING")
    coord.client.set_charge_mode = AsyncMock(return_value={"status": "accepted"})
    coord.async_request_refresh = AsyncMock()
    await sel.async_handle_select_option(new_label)
    coord.client.set_charge_mode.assert_awaited_once_with(
        RANDOM_SERIAL, new_mode, previous_mode="MANUAL_CHARGING"
    )


def _record_newer_charge_mode(coord, cached_mode, verified_mode):
    coord.set_charge_mode_cache(RANDOM_SERIAL, cached_mode)
    # The verified status must be strictly newer even within one clock tick.
    coord.evse_runtime._charge_mode_scheduler_received_at[RANDOM_SERIAL] -= timedelta(
        seconds=1
    )
    sampled = datetime.now(UTC)
    coord.evse_runtime.record_charge_mode_status(
        RANDOM_SERIAL, (verified_mode,), sampled, sampled_at=sampled
    )


@pytest.mark.asyncio
async def test_explicit_green_preference_beats_battery_smart_fallback(
    coordinator_factory,
):
    from custom_components.enphase_ev.select import ChargeModeSelect

    coord = coordinator_factory()
    coord.data[RANDOM_SERIAL]["charge_mode_pref"] = "GREEN_CHARGING"
    _record_newer_charge_mode(coord, "MANUAL_CHARGING", "GREEN_CHARGING")
    coord._battery_profile_devices_last_success_mono = time.monotonic()
    coord._battery_profile_devices = [{"uuid": RANDOM_SERIAL, "chargeMode": "SMART"}]
    sel = ChargeModeSelect(coord, RANDOM_SERIAL)
    assert sel.current_option == "Green"
    assert "Smart" not in sel.options
    # The wrapper must accept Green even though the weaker profile says Smart.
    coord.client.set_charge_mode = AsyncMock()
    await sel.async_handle_select_option("Green")
    coord.client.set_charge_mode.assert_not_awaited()


@pytest.mark.asyncio
async def test_learned_green_survives_manual_with_weaker_smart_profile(
    coordinator_factory,
):
    from custom_components.enphase_ev.select import ChargeModeSelect

    coord = coordinator_factory()
    coord.data[RANDOM_SERIAL]["charge_mode_pref"] = "GREEN_CHARGING"
    coord._battery_profile_devices_last_success_mono = time.monotonic()
    coord._battery_profile_devices = [{"uuid": RANDOM_SERIAL, "chargeMode": "SMART"}]
    sel = ChargeModeSelect(coord, RANDOM_SERIAL)
    assert sel.current_option == "Green"
    coord.data[RANDOM_SERIAL]["charge_mode_pref"] = "MANUAL_CHARGING"
    coord.set_charge_mode_cache(RANDOM_SERIAL, "MANUAL_CHARGING")
    coord.client.set_charge_mode = AsyncMock(return_value={"status": "accepted"})
    coord.async_request_refresh = AsyncMock()
    await sel.async_handle_select_option("Green")
    coord.client.set_charge_mode.assert_awaited_once_with(
        RANDOM_SERIAL, "GREEN_CHARGING", previous_mode="MANUAL_CHARGING"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source",
    ["battery_profile_fallback", "schedule_type_fallback", "cache", "cache_backoff"],
)
async def test_synthesized_smart_preference_does_not_invalidate_green_choices(
    coordinator_factory, source
):
    from custom_components.enphase_ev.select import ChargeModeSelect

    coord = coordinator_factory()
    coord.client._json = AsyncMock(
        return_value={"data": {"modes": {"greenCharging": {"enabled": False}}}}
    )
    assert await coord.client.charge_mode(RANDOM_SERIAL) is None
    coord.data[RANDOM_SERIAL].update(
        charge_mode_pref="SMART_CHARGING",
        charge_mode_pref_source=source,
        charge_mode="SMART_CHARGING",
        charge_mode_source=source,
    )
    sel = ChargeModeSelect(coord, RANDOM_SERIAL)
    coord.client.set_charge_mode = AsyncMock(return_value={"status": "accepted"})
    coord.async_request_refresh = AsyncMock()
    await sel.async_handle_select_option("Green")
    assert coord.client.charge_mode_solar_modes(RANDOM_SERIAL) == ("GREEN_CHARGING",)
    coord.client.set_charge_mode.assert_awaited_once_with(
        RANDOM_SERIAL, "GREEN_CHARGING", previous_mode="SMART_CHARGING"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit_solar", [False, True])
async def test_only_unambiguous_status_replaces_cached_smart_choices(
    coordinator_factory, explicit_solar
):
    from custom_components.enphase_ev.select import ChargeModeSelect

    coord = coordinator_factory()
    coord.client._json = AsyncMock(
        return_value={"data": {"modes": {"smartCharging": {"enabled": False}}}}
    )
    await coord.client.charge_mode(RANDOM_SERIAL)
    coord.data[RANDOM_SERIAL].update(
        charge_mode_pref="SMART_CHARGING",
        charge_mode_pref_source="cache",
        charge_mode="GREEN_CHARGING",
        charge_mode_source="explicit_status",
        charge_mode_explicit_solar=explicit_solar,
        fetched_at_utc=(datetime.now(UTC) + timedelta(seconds=1)).isoformat(),
    )
    sel = ChargeModeSelect(coord, RANDOM_SERIAL)
    assert ("Green" if explicit_solar else "Smart") in sel.options
    assert ("Smart" if explicit_solar else "Green") not in sel.options


@pytest.mark.asyncio
@pytest.mark.parametrize("observation", ["older", "equal", None, "invalid", "naive", 1])
async def test_unproven_observation_cannot_replace_new_scheduler_choices(
    coordinator_factory, observation
):
    from custom_components.enphase_ev.select import ChargeModeSelect

    coord = coordinator_factory()
    coord.client._json = AsyncMock(
        return_value={"data": {"modes": {"greenCharging": {}}}}
    )
    await coord.client.charge_mode(RANDOM_SERIAL)
    acquired = coord.client._charge_mode_solar_modes_updated_at[RANDOM_SERIAL]
    if observation == "older":
        observation = (acquired - timedelta(seconds=1)).isoformat()
    elif observation == "equal":
        observation = acquired.isoformat()
    elif observation == "naive":
        observation = acquired.replace(tzinfo=None).isoformat()
    coord.data[RANDOM_SERIAL].update(
        charge_mode_pref="SMART_CHARGING",
        charge_mode_pref_source="scheduler_endpoint",
        fetched_at_utc=observation,
    )
    sel = ChargeModeSelect(coord, RANDOM_SERIAL)
    assert sel.options == ["Manual", "Scheduled", "Green"]
    assert coord.client.charge_mode_solar_modes(RANDOM_SERIAL) == ("GREEN_CHARGING",)


@pytest.mark.asyncio
async def test_fresh_charger_observation_publishes_replacement_scheduler_choice(
    coordinator_factory, monkeypatch
):
    from custom_components.enphase_ev.select import ChargeModeSelect

    coord = coordinator_factory()
    coord.client._json = AsyncMock(
        return_value={"data": {"modes": {"greenCharging": {}}}}
    )
    await coord.client.charge_mode(RANDOM_SERIAL)
    acquired = coord.client._charge_mode_solar_modes_updated_at[RANDOM_SERIAL]
    old_data = {
        RANDOM_SERIAL: {
            "charge_mode_pref": "SMART_CHARGING",
            "charge_mode_pref_source": "scheduler_endpoint",
            "fetched_at_utc": (acquired - timedelta(seconds=1)).isoformat(),
        }
    }
    new_data = {
        RANDOM_SERIAL: {
            **old_data[RANDOM_SERIAL],
            "fetched_at_utc": (acquired + timedelta(seconds=1)).isoformat(),
        }
    }
    coord.async_set_updated_data(old_data)
    select = ChargeModeSelect(coord, RANDOM_SERIAL)
    assert select.options == ["Manual", "Scheduled", "Green"]
    publications = []
    remove_listener = coord.async_add_listener(
        lambda: publications.append(select.options)
    )
    monkeypatch.setattr(
        coord, "_async_update_data_impl", AsyncMock(return_value=new_data)
    )
    try:
        await coord.async_refresh()
        assert publications == [["Manual", "Scheduled", "Smart"]]

        coord.publish_enrichment(new_data, only_when_changed=True)
        assert publications == [["Manual", "Scheduled", "Smart"]]
    finally:
        remove_listener()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "old_mode,new_mode,new_key,label",
    [
        ("SMART_CHARGING", "GREEN_CHARGING", "greenCharging", "Green"),
        ("GREEN_CHARGING", "SMART_CHARGING", "smartCharging", "Smart"),
    ],
)
async def test_manual_confirmation_publication_keeps_new_scheduler_choices(
    coordinator_factory, old_mode, new_mode, new_key, label
):
    """Readback publishes old telemetry before the poll's new data is committed."""
    from custom_components.enphase_ev.select import ChargeModeSelect

    coord = coordinator_factory()
    coord.data[RANDOM_SERIAL].update(
        charge_mode_pref=old_mode,
        charge_mode_pref_source="scheduler_endpoint",
        fetched_at_utc=(datetime.now(UTC) - timedelta(minutes=1)).isoformat(),
    )
    coord.client.set_charge_mode = AsyncMock(return_value={"status": "accepted"})
    coord.async_request_refresh = AsyncMock()
    sel = ChargeModeSelect(coord, RANDOM_SERIAL)
    publications = []
    remove_listener = coord.async_add_listener(lambda: publications.append(sel.options))
    try:
        await sel.async_handle_select_option("Manual")
        assert (
            coord.control_updates.updates[("charge_mode", RANDOM_SERIAL)].status
            == "pending"
        )
        coord.client._json = AsyncMock(
            return_value={
                "data": {
                    "modes": {
                        "manualCharging": {
                            "enabled": True,
                            "chargingMode": "MANUAL_CHARGING",
                        },
                        new_key: {"enabled": False, "chargingMode": new_mode},
                    }
                }
            }
        )
        publications.clear()
        assert (
            await coord.evse_runtime.async_get_charge_mode(RANDOM_SERIAL)
            == "MANUAL_CHARGING"
        )
        assert (
            coord.control_updates.updates[("charge_mode", RANDOM_SERIAL)].status
            == "confirmed"
        )
        assert publications == [["Manual", "Scheduled", label]]
        assert coord.client.charge_mode_solar_modes(RANDOM_SERIAL) == (new_mode,)
        coord.async_set_updated_data(
            {RANDOM_SERIAL: {"charge_mode_pref": "MANUAL_CHARGING"}}
        )
        coord.client.set_charge_mode.reset_mock()
        await sel.async_handle_select_option(label)
        coord.client.set_charge_mode.assert_awaited_once_with(
            RANDOM_SERIAL, new_mode, previous_mode="MANUAL_CHARGING"
        )
    finally:
        remove_listener()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "entries,labels",
    [
        ({"greenCharging": {}}, ["Green"]),
        ({"smartCharging": {}, "greenCharging": {}}, ["Smart", "Green"]),
        ({"smartCharging": {"isHidden": True}}, []),
    ],
)
async def test_scheduler_choice_only_change_updates_registered_select(
    hass, config_entry, coordinator_factory, entries, labels
):
    import logging

    from homeassistant.helpers.entity_component import EntityComponent

    from custom_components.enphase_ev.select import ChargeModeSelect

    coord = coordinator_factory()
    # Production charger entries suppress equal snapshots after discovery.
    coord.always_update = False
    data = {RANDOM_SERIAL: {"charge_mode_pref": "MANUAL_CHARGING"}}
    manual = {"enabled": True, "chargingMode": "MANUAL_CHARGING"}
    coord.client._json = AsyncMock(
        return_value={
            "data": {"modes": {"manualCharging": manual, "smartCharging": {}}}
        }
    )
    assert (
        await coord.evse_runtime.async_get_charge_mode(RANDOM_SERIAL)
        == "MANUAL_CHARGING"
    )
    coord.async_set_updated_data(data)

    async def poll(_context):
        coord._charge_mode_cache.clear()
        assert (
            await coord.evse_runtime.async_get_charge_mode(RANDOM_SERIAL)
            == "MANUAL_CHARGING"
        )
        return data

    coord._async_update_data_impl = poll
    sel = ChargeModeSelect(coord, RANDOM_SERIAL)
    sel.entity_id = "select.scheduler_choice_publication"
    component = EntityComponent(logging.getLogger(__name__), "select", hass)
    component._platforms["select"].config_entry = config_entry
    await component.async_add_entities([sel])
    await hass.async_block_till_done()
    publications = []
    remove_listener = coord.async_add_listener(lambda: publications.append(sel.options))
    try:
        assert hass.states.get(sel.entity_id).attributes["options"] == [
            "Manual",
            "Scheduled",
            "Smart",
        ]
        coord.client._json = AsyncMock(
            return_value={"data": {"modes": {"manualCharging": manual, **entries}}}
        )
        # An ordinary read after cache expiry keeps the enabled mode unchanged.
        await coord.async_refresh()
        await hass.async_block_till_done()
        assert hass.states.get(sel.entity_id).attributes["options"] == [
            "Manual",
            "Scheduled",
            *labels,
        ]
        assert publications == [["Manual", "Scheduled", *labels]]
        # Acquisition timestamps alone must not cause repeated publications.
        await coord.async_refresh()
        await hass.async_block_till_done()
        assert len(publications) == 1
    finally:
        remove_listener()
        await component.async_remove_entity(sel.entity_id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "initial,later,label", [("GREEN", "SMART", "Smart"), ("SMART", "GREEN", "Green")]
)
async def test_new_profile_hint_can_replace_profile_only_solar_context(
    coordinator_factory, initial, later, label
):
    from custom_components.enphase_ev.select import ChargeModeSelect

    coord = coordinator_factory()
    coord.data[RANDOM_SERIAL]["charge_mode_pref"] = "MANUAL_CHARGING"
    coord._battery_profile_devices_last_success_mono = time.monotonic()
    coord._battery_profile_devices = [{"uuid": RANDOM_SERIAL, "chargeMode": initial}]
    sel = ChargeModeSelect(coord, RANDOM_SERIAL)
    assert ("Smart" if initial == "SMART" else "Green") in sel.options
    coord._battery_profile_devices = [{"uuid": RANDOM_SERIAL, "chargeMode": later}]
    coord.client.set_charge_mode = AsyncMock(return_value={"status": "accepted"})
    coord.async_request_refresh = AsyncMock()
    await sel.async_handle_select_option(label)
    coord.client.set_charge_mode.assert_awaited_once_with(
        RANDOM_SERIAL, f"{later}_CHARGING", previous_mode="MANUAL_CHARGING"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode,label,other,other_label",
    [
        ("SMART_CHARGING", "Smart", "GREEN_CHARGING", "Green"),
        ("GREEN_CHARGING", "Green", "SMART_CHARGING", "Smart"),
    ],
)
async def test_cached_normalized_profile_hint_yields_to_genuine_charger_evidence(
    coordinator_factory, mode, label, other, other_label
):
    from custom_components.enphase_ev.select import ChargeModeSelect

    coord = coordinator_factory()
    coord.data[RANDOM_SERIAL].update(
        charge_mode_pref=mode,
        charge_mode_pref_source="battery_profile_fallback",
        charge_mode=mode,
        charge_mode_source="battery_profile_fallback",
    )
    sel = ChargeModeSelect(coord, RANDOM_SERIAL)
    assert label in sel.options
    coord.data[RANDOM_SERIAL].update(
        charge_mode_pref=other, charge_mode_pref_source="scheduler_endpoint"
    )
    assert other_label in sel.options
    coord.data[RANDOM_SERIAL].update(
        charge_mode_pref="MANUAL_CHARGING", charge_mode="MANUAL_CHARGING"
    )
    coord.set_charge_mode_cache(RANDOM_SERIAL, "MANUAL_CHARGING")
    coord._battery_profile_devices_last_success_mono = time.monotonic()
    coord._battery_profile_devices = [{"uuid": RANDOM_SERIAL, "chargeMode": mode}]
    coord.client.set_charge_mode = AsyncMock(return_value={"status": "accepted"})
    coord.async_request_refresh = AsyncMock()
    await sel.async_handle_select_option(other_label)
    coord.client.set_charge_mode.assert_awaited_once_with(
        RANDOM_SERIAL, other, previous_mode="MANUAL_CHARGING"
    )


@pytest.mark.asyncio
async def test_charge_mode_select_localizes_labels(coordinator_factory):
    from custom_components.enphase_ev.select import ChargeModeSelect
    from custom_components.enphase_ev.labels import async_prime_label_translations

    coord = coordinator_factory()
    coord.hass.config.language = "fr"
    coord.data[RANDOM_SERIAL]["charge_mode_pref"] = "SCHEDULED_CHARGING"
    await async_prime_label_translations(coord.hass)

    sel = ChargeModeSelect(coord, RANDOM_SERIAL)

    assert sel.options == ["Manuel", "Planifié", "Vert"]
    assert sel.current_option == "Planifié"


@pytest.mark.asyncio
@pytest.mark.parametrize("cached_mode", [None, "MANUAL_CHARGING"])
async def test_charge_mode_select_sets_smart_mode_for_single_evse_profile_context(
    coordinator_factory,
    cached_mode,
):
    from custom_components.enphase_ev.select import ChargeModeSelect

    coord = coordinator_factory()
    coord._battery_profile_devices_last_success_mono = time.monotonic()  # noqa: SLF001
    coord._battery_profile_devices = [  # noqa: SLF001
        {"uuid": RANDOM_SERIAL, "chargeMode": "SMART", "enable": False}
    ]
    if cached_mode is not None:
        coord.set_charge_mode_cache(RANDOM_SERIAL, cached_mode)
    coord.client.set_charge_mode = AsyncMock(return_value={"status": "accepted"})
    coord.async_request_refresh = AsyncMock()

    sel = ChargeModeSelect(coord, RANDOM_SERIAL)
    assert "Smart" in sel.options
    await sel.async_select_option("Smart")

    coord.client.set_charge_mode.assert_awaited_once_with(
        RANDOM_SERIAL, "SMART_CHARGING", previous_mode=cached_mode
    )


@pytest.mark.asyncio
async def test_charge_mode_select_maps_legacy_green_alias_to_smart_mode(
    coordinator_factory,
):
    from custom_components.enphase_ev.select import ChargeModeSelect

    coord = coordinator_factory()
    coord._battery_profile_devices_last_success_mono = time.monotonic()  # noqa: SLF001
    coord._battery_profile_devices = [  # noqa: SLF001
        {"uuid": RANDOM_SERIAL, "chargeMode": "SMART", "enable": False}
    ]
    coord.client.set_charge_mode = AsyncMock(return_value={"status": "accepted"})
    coord.async_request_refresh = AsyncMock()

    sel = ChargeModeSelect(coord, RANDOM_SERIAL)

    await sel.async_select_option("Green")

    coord.client.set_charge_mode.assert_awaited_once_with(
        RANDOM_SERIAL, "SMART_CHARGING", previous_mode=None
    )


@pytest.mark.asyncio
async def test_charge_mode_select_maps_localized_green_alias_to_smart_mode(
    coordinator_factory,
):
    from custom_components.enphase_ev.labels import async_prime_label_translations
    from custom_components.enphase_ev.select import ChargeModeSelect

    coord = coordinator_factory()
    coord.hass.config.language = "de"
    await async_prime_label_translations(coord.hass)
    coord._battery_profile_devices_last_success_mono = time.monotonic()  # noqa: SLF001
    coord._battery_profile_devices = [  # noqa: SLF001
        {"uuid": RANDOM_SERIAL, "chargeMode": "SMART", "enable": False}
    ]
    coord.client.set_charge_mode = AsyncMock(return_value={"status": "accepted"})
    coord.async_request_refresh = AsyncMock()

    sel = ChargeModeSelect(coord, RANDOM_SERIAL)

    await sel.async_select_option("Grün")

    coord.client.set_charge_mode.assert_awaited_once_with(
        RANDOM_SERIAL, "SMART_CHARGING", previous_mode=None
    )


@pytest.mark.asyncio
async def test_charge_mode_select_keeps_green_for_other_evse_on_ai_site(
    coordinator_factory,
):
    from custom_components.enphase_ev.select import ChargeModeSelect

    other_serial = "SERIAL-2"
    coord = coordinator_factory(serials=[RANDOM_SERIAL, other_serial])
    coord._battery_profile = "ai_optimisation"  # noqa: SLF001
    coord.client.set_charge_mode = AsyncMock(return_value={"status": "accepted"})
    coord.async_request_refresh = AsyncMock()

    sel = ChargeModeSelect(coord, other_serial)

    assert "Green" in sel.options
    assert "Smart" not in sel.options

    await sel.async_select_option("Green")

    coord.client.set_charge_mode.assert_awaited_once_with(
        other_serial, "GREEN_CHARGING", previous_mode=None
    )


def test_charge_mode_select_helper_branches(coordinator_factory):
    from custom_components.enphase_ev.select import (
        ChargeModeSelect,
        _english_charge_mode_label,
        _smart_charging_context,
    )

    coord = coordinator_factory()
    assert _smart_charging_context(coord) is False
    assert _english_charge_mode_label("unexpected") is None
    coord._battery_profile_charge_mode_preference = None  # noqa: SLF001
    assert _smart_charging_context(coord, RANDOM_SERIAL) is False

    class BrokenData:
        def get(self, _sn, default=None):
            raise RuntimeError("boom")

    coord.data = BrokenData()
    assert _smart_charging_context(coord, RANDOM_SERIAL) is False

    coord = coordinator_factory()

    class BadString:
        def __str__(self):
            raise ValueError("boom")

    coord.data[RANDOM_SERIAL]["charge_mode_pref"] = BadString()
    assert _smart_charging_context(coord, RANDOM_SERIAL) is False

    coord.data[RANDOM_SERIAL]["charge_mode_pref"] = "SMART_CHARGING"
    assert _smart_charging_context(coord, RANDOM_SERIAL) is True

    coord.data[RANDOM_SERIAL]["charge_mode_pref"] = None
    coord._charge_mode_cache[RANDOM_SERIAL] = (BadString(), 1.0)  # noqa: SLF001
    assert _smart_charging_context(coord, RANDOM_SERIAL) is False

    coord = coordinator_factory()
    coord._battery_profile = "ai_optimisation"  # noqa: SLF001
    assert _smart_charging_context(coord, RANDOM_SERIAL) is False
    coord._battery_profile_charge_mode_preference = lambda _sn: (  # noqa: SLF001
        _ for _ in ()
    ).throw(RuntimeError("boom"))
    assert _smart_charging_context(coord, RANDOM_SERIAL) is False
    assert ChargeModeSelect(coord, RANDOM_SERIAL).options == [
        "Manual",
        "Scheduled",
        "Green",
    ]

    coord.data[RANDOM_SERIAL]["charge_mode_pref"] = "MANUAL_CHARGING"
    sel = ChargeModeSelect(coord, RANDOM_SERIAL)
    assert sel.current_option == "Manual"

    coord._resolve_charge_mode_pref = lambda _sn: "EXPERIMENTAL"  # noqa: SLF001
    assert sel.current_option is None


@pytest.mark.asyncio
async def test_charge_mode_select_passes_previous_mode_to_client(
    coordinator_factory,
):
    from custom_components.enphase_ev.select import ChargeModeSelect

    coord = coordinator_factory()
    coord.data[RANDOM_SERIAL]["charge_mode_pref"] = "GREEN_CHARGING"
    coord.client.set_charge_mode = AsyncMock(return_value={"status": "accepted"})
    coord.async_request_refresh = AsyncMock()

    await ChargeModeSelect(coord, RANDOM_SERIAL).async_select_option("Manual")

    coord.client.set_charge_mode.assert_awaited_once_with(
        RANDOM_SERIAL, "MANUAL_CHARGING", previous_mode="GREEN_CHARGING"
    )


@pytest.mark.asyncio
async def test_charge_mode_select_rejects_unknown_option(
    coordinator_factory,
):
    from custom_components.enphase_ev.select import ChargeModeSelect

    coord = coordinator_factory()
    coord.client.set_charge_mode = AsyncMock(return_value={"status": "accepted"})
    coord.async_request_refresh = AsyncMock()
    sel = ChargeModeSelect(coord, RANDOM_SERIAL)

    with pytest.raises(
        ServiceValidationError,
        match="Selected charging mode is not available",
    ):
        await sel.async_select_option("experimental")

    coord.client.set_charge_mode.assert_not_awaited()


def test_charge_mode_select_unavailable_when_scheduler_down(coordinator_factory):
    from custom_components.enphase_ev.select import ChargeModeSelect

    coord = coordinator_factory()
    coord._scheduler_available = False  # noqa: SLF001
    sel = ChargeModeSelect(coord, RANDOM_SERIAL)
    assert sel.available is False


def test_charge_mode_select_ignores_feature_flag_for_availability(coordinator_factory):
    from custom_components.enphase_ev.select import ChargeModeSelect

    coord = coordinator_factory()
    coord.data[RANDOM_SERIAL]["charge_mode_supported"] = False
    sel = ChargeModeSelect(coord, RANDOM_SERIAL)
    assert sel.available is True


@pytest.mark.asyncio
async def test_charge_mode_select_blocks_when_scheduler_down(coordinator_factory):
    from homeassistant.exceptions import HomeAssistantError

    from custom_components.enphase_ev.select import ChargeModeSelect

    coord = coordinator_factory()
    coord._scheduler_available = False  # noqa: SLF001
    sel = ChargeModeSelect(coord, RANDOM_SERIAL)

    with pytest.raises(HomeAssistantError, match="scheduler service is down"):
        await sel.async_select_option("Manual")


@pytest.mark.asyncio
async def test_charge_mode_select_handles_scheduler_unavailable(
    coordinator_factory,
):
    from homeassistant.exceptions import HomeAssistantError

    from custom_components.enphase_ev.api import SchedulerUnavailable
    from custom_components.enphase_ev.select import ChargeModeSelect

    coord = coordinator_factory()
    coord.client.set_charge_mode = AsyncMock(side_effect=SchedulerUnavailable("down"))
    sel = ChargeModeSelect(coord, RANDOM_SERIAL)

    with pytest.raises(HomeAssistantError, match="scheduler service is down"):
        await sel.async_select_option("Manual")


@pytest.mark.asyncio
async def test_select_platform_async_setup_entry_filters_known_serials(
    hass, config_entry, coordinator_factory
):
    from custom_components.enphase_ev.select import (
        ChargeModeSelect,
        SystemProfileSelect,
        async_setup_entry,
    )

    coord = coordinator_factory(serials=["1111"])
    coord._battery_show_charge_from_grid = True  # noqa: SLF001
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    coord._battery_user_is_owner = True  # noqa: SLF001
    coord._battery_user_is_installer = False  # noqa: SLF001
    added: list[list[ChargeModeSelect]] = []
    listeners: list[object] = []

    def capture_add(entities, update_before_add=False):
        added.append(list(entities))

    def capture_listener(callback, *, context=None):
        listeners.append(callback)

        return partial(listeners.remove, callback)

    coord.async_add_topology_listener = capture_listener  # type: ignore[attr-defined]
    config_entry.runtime_data = EnphaseRuntimeData(coordinator=coord)

    await async_setup_entry(hass, config_entry, capture_add)
    flat_added = [entity for group in added for entity in group]
    assert any(isinstance(entity, SystemProfileSelect) for entity in flat_added)
    assert any(
        isinstance(entity, ChargeModeSelect) and entity._sn == "1111"
        for entity in flat_added
    )
    assert len(listeners) == 1

    added.clear()
    listeners[0]()
    assert added == []

    coord._ensure_serial_tracked("2222")
    coord.data["2222"] = {"sn": "2222", "name": "Driveway"}
    coord.inventory_runtime._set_type_device_buckets(  # noqa: SLF001
        {
            "iqevse": {
                "type_label": "EV Chargers",
                "count": 2,
                "devices": [
                    {"serial_number": "1111"},
                    {"serial_number": "2222"},
                ],
            }
        },
        ["iqevse"],
    )
    listeners[0]()

    assert len(added) == 1
    assert {entity._sn for entity in added[0]} == {"2222"}


@pytest.mark.asyncio
async def test_select_platform_skips_system_profile_without_battery(
    hass, config_entry, coordinator_factory
):
    from custom_components.enphase_ev.const import (
        OPT_BATTERY_SCHEDULES_ENABLED,
        OPT_SCHEDULE_SYNC_ENABLED,
    )
    from custom_components.enphase_ev.select import ChargeModeSelect, async_setup_entry

    coord = coordinator_factory(serials=["1111"])
    coord._battery_has_encharge = False  # noqa: SLF001
    object.__setattr__(
        config_entry,
        "options",
        {
            OPT_SCHEDULE_SYNC_ENABLED: False,
            OPT_BATTERY_SCHEDULES_ENABLED: False,
        },
    )
    added: list[list[ChargeModeSelect]] = []
    listeners: list[object] = []

    def capture_add(entities, update_before_add=False):
        added.append(list(entities))

    def capture_listener(callback, *, context=None):
        listeners.append(callback)
        return lambda: None

    coord.async_add_topology_listener = capture_listener  # type: ignore[attr-defined]
    config_entry.runtime_data = EnphaseRuntimeData(coordinator=coord)

    await async_setup_entry(hass, config_entry, capture_add)

    assert len(added) == 1
    assert all(isinstance(entity, ChargeModeSelect) for entity in added[0])
    assert len(listeners) == 1


@pytest.mark.asyncio
async def test_select_platform_retains_system_profile_while_permission_unknown(
    hass, config_entry, coordinator_factory, monkeypatch
) -> None:
    from custom_components.enphase_ev.const import (
        OPT_BATTERY_SCHEDULES_ENABLED,
        OPT_SCHEDULE_SYNC_ENABLED,
    )
    from custom_components.enphase_ev.select import (
        ChargeModeSelect,
        SystemProfileSelect,
        async_setup_entry,
    )

    coord = coordinator_factory(serials=["1111"])
    coord._battery_show_charge_from_grid = True  # noqa: SLF001
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    coord._battery_user_is_owner = None  # noqa: SLF001
    coord._battery_user_is_installer = None  # noqa: SLF001
    coord._devices_inventory_ready = True  # noqa: SLF001
    object.__setattr__(
        config_entry,
        "options",
        {
            OPT_SCHEDULE_SYNC_ENABLED: False,
            OPT_BATTERY_SCHEDULES_ENABLED: False,
        },
    )
    added: list[list[object]] = []
    topology_callbacks: list[object] = []
    update_callbacks: list[object] = []

    def capture_add(entities, update_before_add=False):
        added.append(list(entities))

    def capture_topology(callback, *, context=None):
        topology_callbacks.append(callback)
        return lambda: None

    def capture_update(callback, *, context=None):
        update_callbacks.append(callback)
        return lambda: None

    coord.async_add_topology_listener = capture_topology  # type: ignore[attr-defined]
    coord.async_add_listener = capture_update  # type: ignore[attr-defined]
    config_entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    prune_spy = MagicMock()
    monkeypatch.setattr(
        "custom_components.enphase_ev.select.prune_managed_entities", prune_spy
    )

    await async_setup_entry(hass, config_entry, capture_add)

    assert len(topology_callbacks) == 1
    assert len(update_callbacks) == 1
    flat_added = [entity for group in added for entity in group]
    system_profile = next(
        entity for entity in flat_added if isinstance(entity, SystemProfileSelect)
    )
    assert system_profile.available is True
    assert any(
        isinstance(entity, ChargeModeSelect) and entity._sn == "1111"
        for entity in flat_added
    )

    system_profile_unique_id = f"enphase_ev_site_{coord.site_id}_system_profile"
    prune_spy.reset_mock()
    coord._battery_user_is_owner = False  # noqa: SLF001
    coord._battery_user_is_installer = False  # noqa: SLF001
    update_callbacks[0]()

    active_unique_ids = prune_spy.call_args.kwargs["active_unique_ids"]
    assert system_profile_unique_id in active_unique_ids

    prune_spy.reset_mock()
    coord._battery_user_is_owner = True  # noqa: SLF001
    coord._battery_user_is_installer = False  # noqa: SLF001
    update_callbacks[0]()

    flat_added = [entity for group in added for entity in group]
    assert sum(isinstance(entity, SystemProfileSelect) for entity in flat_added) == 1
    active_unique_ids = prune_spy.call_args.kwargs["active_unique_ids"]
    assert system_profile_unique_id in active_unique_ids


@pytest.mark.asyncio
async def test_select_platform_prunes_stale_entities_when_inventory_ready(
    hass, config_entry, coordinator_factory, monkeypatch
) -> None:
    from homeassistant.helpers import entity_registry as er

    from custom_components.enphase_ev.select import async_setup_entry

    coord = coordinator_factory(serials=["1111"])
    coord._devices_inventory_ready = True  # noqa: SLF001
    added: list[list[object]] = []
    topology_callbacks: list[object] = []
    update_callbacks: list[object] = []

    def capture_add(entities, update_before_add=False):
        added.append(list(entities))

    def capture_topology(callback, *, context=None):
        topology_callbacks.append(callback)
        return lambda: None

    def capture_update(callback, *, context=None):
        update_callbacks.append(callback)
        return lambda: None

    coord.async_add_topology_listener = capture_topology  # type: ignore[attr-defined]
    coord.async_add_listener = capture_update  # type: ignore[attr-defined]
    config_entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    ent_reg = er.async_get(hass)
    stale_charge_mode = ent_reg.async_get_or_create(
        "select",
        "enphase_ev",
        "enphase_ev_1111_charge_mode_select",
        config_entry=config_entry,
    )
    stale_system_profile = ent_reg.async_get_or_create(
        "select",
        "enphase_ev",
        f"enphase_ev_site_{coord.site_id}_system_profile",
        config_entry=config_entry,
    )
    remove_spy = MagicMock(wraps=ent_reg.async_remove)
    monkeypatch.setattr(ent_reg, "async_remove", remove_spy)

    await async_setup_entry(hass, config_entry, capture_add)

    coord.data.pop("1111", None)
    coord.iter_serials = lambda: []
    coord._battery_has_encharge = False  # noqa: SLF001
    topology_callbacks[0]()
    update_callbacks[0]()

    remove_spy.assert_any_call(stale_charge_mode.entity_id)
    remove_spy.assert_any_call(stale_system_profile.entity_id)


def test_system_profile_select_options_and_current(coordinator_factory):
    from custom_components.enphase_ev.select import SystemProfileSelect

    coord = coordinator_factory()
    coord._battery_show_charge_from_grid = True  # noqa: SLF001
    coord._battery_show_savings_mode = True  # noqa: SLF001
    coord._battery_show_ai_opti_savings_mode = True  # noqa: SLF001
    coord._battery_show_full_backup = True  # noqa: SLF001
    coord._battery_profile = "self-consumption"  # noqa: SLF001

    sel = SystemProfileSelect(coord)

    assert sel.options == [
        "Self-Consumption",
        "Savings",
        "AI Optimisation",
        "Full Backup",
    ]
    assert sel.current_option == "Self-Consumption"


def test_system_profile_select_current_option_labels_ai_optimization(
    coordinator_factory,
):
    from custom_components.enphase_ev.select import SystemProfileSelect

    coord = coordinator_factory()
    coord._battery_show_charge_from_grid = True  # noqa: SLF001
    coord._battery_show_ai_optimisation_mode = True  # noqa: SLF001
    coord._battery_show_full_backup = True  # noqa: SLF001
    coord._battery_profile = "ai_optimisation"  # noqa: SLF001

    sel = SystemProfileSelect(coord)

    assert sel.current_option == "AI Optimisation"


def test_system_profile_select_options_include_ai_optimization(coordinator_factory):
    from custom_components.enphase_ev.select import SystemProfileSelect

    coord = coordinator_factory()
    coord._battery_show_charge_from_grid = True  # noqa: SLF001
    coord._battery_show_ai_optimisation_mode = True  # noqa: SLF001
    coord._battery_show_full_backup = True  # noqa: SLF001
    coord._battery_profile = "ai_optimisation"  # noqa: SLF001

    sel = SystemProfileSelect(coord)

    assert sel.options == ["Self-Consumption", "AI Optimisation", "Full Backup"]


def test_system_profile_select_includes_self_consumption_when_grid_charge_hidden(
    coordinator_factory,
):
    from custom_components.enphase_ev.select import SystemProfileSelect

    coord = coordinator_factory()
    coord._battery_show_charge_from_grid = False  # noqa: SLF001
    coord._battery_show_savings_mode = True  # noqa: SLF001
    coord._battery_show_ai_optimisation_mode = True  # noqa: SLF001
    coord._battery_show_full_backup = True  # noqa: SLF001
    coord._battery_profile = "backup_only"  # noqa: SLF001

    sel = SystemProfileSelect(coord)

    assert sel.options == [
        "Self-Consumption",
        "Savings",
        "AI Optimisation",
        "Full Backup",
    ]
    assert sel.current_option == "Full Backup"


@pytest.mark.asyncio
async def test_system_profile_select_sets_ai_optimization_profile(
    coordinator_factory,
):
    from custom_components.enphase_ev.select import SystemProfileSelect

    coord = coordinator_factory()
    coord._battery_show_charge_from_grid = True  # noqa: SLF001
    coord._battery_show_ai_optimisation_mode = True  # noqa: SLF001
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    coord.battery_runtime.async_set_system_profile = AsyncMock()

    sel = SystemProfileSelect(coord)
    await sel.async_select_option("AI Optimisation")

    coord.battery_runtime.async_set_system_profile.assert_awaited_once_with(
        "ai_optimisation"
    )


def test_system_profile_select_unavailable_and_none_current(coordinator_factory):
    from custom_components.enphase_ev.select import SystemProfileSelect

    coord = coordinator_factory()
    coord.last_update_success = False
    coord._battery_show_charge_from_grid = True  # noqa: SLF001
    coord._battery_profile = None  # noqa: SLF001
    sel = SystemProfileSelect(coord)

    assert sel.available is False
    assert sel.current_option is None


def test_system_profile_select_unavailable_for_read_only_user(coordinator_factory):
    from custom_components.enphase_ev.select import SystemProfileSelect

    coord = coordinator_factory()
    coord._battery_show_charge_from_grid = True  # noqa: SLF001
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    coord._battery_user_is_owner = False  # noqa: SLF001
    coord._battery_user_is_installer = False  # noqa: SLF001
    sel = SystemProfileSelect(coord)

    assert sel.available is False


def test_system_profile_select_unavailable_when_fallback_permission_denied() -> None:
    from custom_components.enphase_ev.select import SystemProfileSelect

    coord = SimpleNamespace(
        site_id="site",
        hass=None,
        last_update_success=True,
        battery_profile_selection_available=True,
        battery_write_access_confirmed=False,
        battery_user_is_owner=False,
        battery_user_is_installer=False,
        battery_profile_option_labels={"self-consumption": "Self-Consumption"},
        battery_profile_option_keys=["self-consumption"],
        battery_selected_profile="self-consumption",
        inventory_view=SimpleNamespace(
            has_type_for_entities=lambda type_key: type_key == "envoy"
        ),
    )

    assert SystemProfileSelect(coord).available is False


def test_system_profile_select_available_while_write_access_unknown(
    coordinator_factory,
):
    from custom_components.enphase_ev.select import SystemProfileSelect

    coord = coordinator_factory()
    coord._battery_show_charge_from_grid = True  # noqa: SLF001
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    coord._battery_user_is_owner = None  # noqa: SLF001
    coord._battery_user_is_installer = None  # noqa: SLF001
    sel = SystemProfileSelect(coord)

    assert sel.available is True


def test_system_profile_control_and_sensor_wait_for_confirmation(coordinator_factory):
    from custom_components.enphase_ev.select import SystemProfileSelect
    from custom_components.enphase_ev.sensor import EnphaseSystemProfileStatusSensor

    coord = coordinator_factory()
    coord.last_update_success = True
    coord._battery_show_charge_from_grid = True
    coord._battery_profile = "self-consumption"
    select = SystemProfileSelect(coord)
    sensor = EnphaseSystemProfileStatusSensor(coord)
    assert select.available
    coord.battery_runtime.set_battery_pending(
        profile="backup_only", reserve=100, sub_type=None, require_exact_settings=False
    )
    assert select.available
    assert sensor.native_value == "Self-Consumption"
    assert sensor.extra_state_attributes["configured_profile"] == "self-consumption"
    assert sensor.extra_state_attributes["requested_profile"] == "backup_only"
    coord.battery_runtime.parse_battery_status_payload(
        {
            "storages": [
                {"id": "123", "battery_mode": "Full Backup", "current_charge": "75%"}
            ]
        }
    )
    assert select.available
    assert sensor.native_value == "Full Backup"


@pytest.mark.parametrize("requested", [None, "unsupported"])
def test_select_uses_readback_for_unrecognised_pending_option(
    coordinator_factory, requested
):
    from custom_components.enphase_ev.select import (
        ChargeModeSelect,
        SystemProfileSelect,
    )

    coord = coordinator_factory()
    coord._battery_profile = "self-consumption"
    coord.data[RANDOM_SERIAL]["charge_mode_pref"] = "MANUAL_CHARGING"
    coord.control_updates.begin(
        "system_profile",
        None,
        {"profile_key": requested},
        {"profile_key": "self-consumption"},
    )
    coord.control_updates.begin(
        "charge_mode", RANDOM_SERIAL, {"mode": requested}, {"mode": "MANUAL_CHARGING"}
    )
    assert SystemProfileSelect(coord).current_option == "Self-Consumption"
    assert ChargeModeSelect(coord, RANDOM_SERIAL).current_option == "Manual"


async def test_charge_mode_retry_ignores_expired_scheduler_cache(coordinator_factory):
    from custom_components.enphase_ev.evse_runtime import CHARGE_MODE_CACHE_TTL
    from custom_components.enphase_ev.select import ChargeModeSelect
    from custom_components.enphase_ev.sensor import EnphaseChargeModeSensor

    coord = coordinator_factory()
    coord.data[RANDOM_SERIAL]["charge_mode_pref"] = "SCHEDULED_CHARGING"
    coord.set_charge_mode_cache(RANDOM_SERIAL, "MANUAL_CHARGING")
    coord.evse_state._charge_mode_cache[RANDOM_SERIAL] = (
        "MANUAL_CHARGING",
        time.monotonic() - CHARGE_MODE_CACHE_TTL,
    )
    coord.client.set_charge_mode = AsyncMock(
        side_effect=[ServiceValidationError("Enphase rejected the request"), {}]
    )
    coord.async_request_refresh = AsyncMock()
    entity = ChargeModeSelect(coord, RANDOM_SERIAL)
    sensor = EnphaseChargeModeSensor(coord, RANDOM_SERIAL)

    with pytest.raises(ServiceValidationError):
        await entity.async_handle_select_option("Manual")
    assert entity.current_option == "Scheduled"
    assert sensor.native_value == "SCHEDULED_CHARGING"
    await entity.async_handle_select_option("Manual")
    assert coord.client.set_charge_mode.await_count == 2
    coord.client.set_charge_mode.assert_awaited_with(
        RANDOM_SERIAL, "MANUAL_CHARGING", previous_mode="SCHEDULED_CHARGING"
    )


@pytest.mark.parametrize("cached_mode", ["MANUAL_CHARGING", "SMART_CHARGING"])
async def test_charge_mode_uses_verified_preference_before_first_request(
    coordinator_factory, cached_mode
):
    from custom_components.enphase_ev.select import ChargeModeSelect
    from custom_components.enphase_ev.sensor import EnphaseChargeModeSensor

    coord = coordinator_factory()
    coord.data[RANDOM_SERIAL]["charge_mode_pref"] = "MANUAL_CHARGING"
    _record_newer_charge_mode(coord, cached_mode, "SCHEDULED_CHARGING")
    coord.client.set_charge_mode = AsyncMock(return_value={})
    coord.async_request_refresh = AsyncMock()
    entity = ChargeModeSelect(coord, RANDOM_SERIAL)
    sensor = EnphaseChargeModeSensor(coord, RANDOM_SERIAL)

    assert entity.current_option == "Scheduled"
    assert entity.options == [
        "Manual",
        "Scheduled",
        "Smart" if cached_mode == "SMART_CHARGING" else "Green",
    ]
    await entity.async_handle_select_option("Scheduled")
    coord.client.set_charge_mode.assert_not_awaited()

    await entity.async_handle_select_option("Manual")

    assert entity.current_option == "Manual"
    assert sensor.native_value == "SCHEDULED_CHARGING"
    coord.client.set_charge_mode.assert_awaited_once_with(
        RANDOM_SERIAL, "MANUAL_CHARGING", previous_mode="SCHEDULED_CHARGING"
    )


@pytest.mark.parametrize("cached", [False, True])
async def test_charge_mode_after_rejection_uses_new_embedded_mode(
    coordinator_factory, cached
):
    from custom_components.enphase_ev.select import ChargeModeSelect
    from custom_components.enphase_ev.sensor import EnphaseChargeModeSensor

    coord = coordinator_factory()
    coord.data[RANDOM_SERIAL].update(
        charge_mode="MANUAL_CHARGING",
        charge_mode_source="explicit_status",
    )
    coord.evse_runtime.record_charge_mode_status(
        RANDOM_SERIAL, ("MANUAL_CHARGING",), datetime.now(UTC) - timedelta(minutes=1)
    )
    if cached:
        coord.set_charge_mode_cache(RANDOM_SERIAL, "MANUAL_CHARGING")
    coord.client.set_charge_mode = AsyncMock(
        side_effect=[ServiceValidationError("Enphase rejected the request"), {}]
    )
    coord.async_request_refresh = AsyncMock()
    entity = ChargeModeSelect(coord, RANDOM_SERIAL)
    sensor = EnphaseChargeModeSensor(coord, RANDOM_SERIAL)

    with pytest.raises(ServiceValidationError):
        await entity.async_handle_select_option("Scheduled")
    sampled = datetime.now(UTC) + timedelta(seconds=1)
    coord.evse_runtime.record_charge_mode_status(
        RANDOM_SERIAL, ("SCHEDULED_CHARGING",), sampled, sampled_at=sampled
    )
    coord.async_set_updated_data(
        {
            RANDOM_SERIAL: {
                **coord.data[RANDOM_SERIAL],
                "charge_mode": "SCHEDULED_CHARGING",
            }
        }
    )
    assert entity.current_option == "Scheduled"
    assert sensor.native_value == "SCHEDULED_CHARGING"
    await entity.async_handle_select_option("Manual")
    assert coord.client.set_charge_mode.await_count == 2
    coord.client.set_charge_mode.assert_awaited_with(
        RANDOM_SERIAL, "MANUAL_CHARGING", previous_mode="SCHEDULED_CHARGING"
    )
    assert coord.control_updates.attributes(RANDOM_SERIAL)["charge_mode"] == {
        "status": "pending",
        "requested": {"mode": "MANUAL_CHARGING"},
        "confirmed": {"mode": "SCHEDULED_CHARGING"},
    }


@pytest.mark.parametrize(
    ("scheduler_mode", "embedded_mode", "status"),
    [
        ("MANUAL_CHARGING", "SCHEDULED_CHARGING", "pending"),
        ("SCHEDULED_CHARGING", "MANUAL_CHARGING", "confirmed"),
    ],
)
async def test_only_scheduler_readback_confirms_charge_mode_request(
    coordinator_factory, scheduler_mode, embedded_mode, status
):
    from custom_components.enphase_ev.select import ChargeModeSelect

    coord = coordinator_factory()
    coord.client.set_charge_mode = AsyncMock(return_value={})
    coord.async_request_refresh = AsyncMock()
    runtime = coord.evse_runtime
    select = ChargeModeSelect(coord, RANDOM_SERIAL)
    await runtime.async_set_charge_mode(RANDOM_SERIAL, "SCHEDULED_CHARGING")
    started = asyncio.Event()
    release = asyncio.Event()

    async def read_mode(_serial):
        started.set()
        await release.wait()
        return scheduler_mode

    coord.client.charge_mode = AsyncMock(side_effect=read_mode)
    readback = asyncio.create_task(runtime.async_get_charge_mode(RANDOM_SERIAL))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        runtime.record_charge_mode_status(
            RANDOM_SERIAL, (embedded_mode,), datetime.now(UTC)
        )
        coord.async_set_updated_data(
            {
                RANDOM_SERIAL: {
                    **coord.data[RANDOM_SERIAL],
                    "charge_mode": embedded_mode,
                    "charge_mode_source": "explicit_status",
                }
            }
        )
        assert select.current_option == "Scheduled"
        assert coord.control_updates.attributes(RANDOM_SERIAL)["charge_mode"] == {
            "status": "pending",
            "requested": {"mode": "SCHEDULED_CHARGING"},
            "confirmed": {"mode": embedded_mode},
        }
    finally:
        release.set()
        assert await readback == scheduler_mode

    assert runtime.latest_charge_mode_readback(RANDOM_SERIAL) == scheduler_mode
    assert select.current_option == "Scheduled"
    assert (
        coord.control_updates.updates[("charge_mode", RANDOM_SERIAL)].status == status
    )


@pytest.mark.parametrize(
    ("scheduler_mode", "embedded_preference", "effective_mode", "replay"),
    [
        ("SCHEDULED_CHARGING", None, 0, None),
        ("SCHEDULED_CHARGING", "MANUAL_CHARGING", 0, None),
        ("SCHEDULED_CHARGING", "GREEN_CHARGING", 0, None),
        ("SMART_CHARGING", None, "GREEN_CHARGING", None),
        ("SCHEDULED_CHARGING", "MANUAL_CHARGING", 0, "timestamped"),
        ("SCHEDULED_CHARGING", "MANUAL_CHARGING", 0, "undated"),
        ("SCHEDULED_CHARGING", "MANUAL_CHARGING", 0, "future_timestamp"),
    ],
)
async def test_charge_mode_after_confirmation_ignores_effective_status_mode(
    coordinator_factory,
    monkeypatch,
    scheduler_mode,
    embedded_preference,
    effective_mode,
    replay,
):
    from custom_components.enphase_ev.evse_runtime import CHARGE_MODE_CACHE_TTL
    from custom_components.enphase_ev.select import ChargeModeSelect
    from custom_components.enphase_ev.sensor import EnphaseChargeModeSensor

    coord = coordinator_factory()
    coord.data[RANDOM_SERIAL]["charge_mode_pref"] = "MANUAL_CHARGING"
    coord.client.set_charge_mode = AsyncMock(return_value={})
    coord.client._json = AsyncMock(
        return_value={"data": {"modes": {"smartCharging": {"enabled": False}}}}
    )
    await coord.client.charge_mode(RANDOM_SERIAL)
    coord.client.charge_mode = AsyncMock(return_value=scheduler_mode)
    coord.async_request_refresh = AsyncMock()
    select = ChargeModeSelect(coord, RANDOM_SERIAL)
    sensor = EnphaseChargeModeSensor(coord, RANDOM_SERIAL)
    scheduler_label = "Smart" if scheduler_mode == "SMART_CHARGING" else "Scheduled"

    row = {"sn": RANDOM_SERIAL, "charging": False, "mode": effective_mode}
    if embedded_preference is not None:
        row["chargeMode"] = embedded_preference
    if replay in {"timestamped", "future_timestamp"}:
        offset = 60 if replay == "future_timestamp" else -1
        row["lst_rpt_at"] = (datetime.now(UTC) + timedelta(minutes=offset)).isoformat()
    if embedded_preference == "GREEN_CHARGING":
        coord.set_desired_charging(RANDOM_SERIAL, True)
        row["pluggedIn"] = True
        row["connectors"] = [{"connectorStatusType": "SUSPENDED_EVSE"}]
        coord.client.start_charging = AsyncMock()
    coord.client.status = AsyncMock(return_value={"evChargerData": [row]})
    monkeypatch.setattr(coord, "_async_run_post_status_refresh_pipeline", AsyncMock())
    monkeypatch.setattr(coord, "_async_run_post_session_refresh_pipeline", AsyncMock())
    monkeypatch.setattr(coord.summary, "async_fetch", AsyncMock(return_value=[]))
    for name in (
        "async_resolve_green_battery_settings",
        "async_resolve_auth_settings",
        "async_resolve_charger_config",
    ):
        monkeypatch.setattr(coord.evse_runtime, name, AsyncMock(return_value={}))

    if replay is not None:
        await coord.async_refresh()
        assert select.current_option == "Manual"
    await select.async_handle_select_option(scheduler_label)
    assert sensor.native_value == "MANUAL_CHARGING"
    await coord.evse_runtime.async_get_charge_mode(RANDOM_SERIAL)
    assert select.current_option == scheduler_label
    assert sensor.native_value == scheduler_mode

    if replay is None and embedded_preference is not None:
        row["lst_rpt_at"] = datetime.now(UTC).isoformat()
    await coord.async_refresh()

    if replay is not None:
        assert select.current_option == scheduler_label
        assert sensor.native_value == scheduler_mode
        await select.async_handle_select_option(scheduler_label)
        coord.client.set_charge_mode.assert_awaited_once()
        if replay == "undated":
            coord.client.charge_mode.assert_awaited_once()
            coord.evse_state._charge_mode_cache[RANDOM_SERIAL] = (
                scheduler_mode,
                time.monotonic() - CHARGE_MODE_CACHE_TTL,
            )
            coord.client.charge_mode.return_value = "MANUAL_CHARGING"
            await coord.async_refresh()
            assert coord.client.charge_mode.await_count == 2
            assert select.current_option == "Manual"
            assert sensor.native_value == "MANUAL_CHARGING"
            coord.client.set_charge_mode.assert_awaited_once()
        return

    assert coord.data[RANDOM_SERIAL]["charge_mode"] == (
        "MANUAL_CHARGING" if effective_mode == 0 else effective_mode
    )
    confirmed_label = {
        None: scheduler_label,
        "MANUAL_CHARGING": "Manual",
        "GREEN_CHARGING": "Green",
    }[embedded_preference]
    assert select.current_option == confirmed_label
    assert confirmed_label in select.options
    assert sensor.extra_state_attributes["amp_control_applicable"] is (
        confirmed_label not in {"Smart", "Green"}
    )
    if embedded_preference is None:
        await select.async_handle_select_option("Manual")
        coord.client.set_charge_mode.assert_awaited_with(
            RANDOM_SERIAL, "MANUAL_CHARGING", previous_mode=scheduler_mode
        )
        return
    if embedded_preference == "GREEN_CHARGING":
        assert coord.data[RANDOM_SERIAL]["plugged"] is True
        assert not coord._auto_resume_tasks
        await coord.evse_runtime.async_auto_resume(RANDOM_SERIAL)
        coord.client.start_charging.assert_not_awaited()

    observations = coord.evse_runtime._charge_mode_status_readbacks
    last_observation = observations[RANDOM_SERIAL]
    coord.client.status.side_effect = OptionalEndpointUnavailable("Status unavailable")
    await coord.async_refresh()
    assert coord.payload_using_stale
    assert observations[RANDOM_SERIAL] == last_observation
    assert select.current_option == confirmed_label

    coord.client.status.side_effect = None
    del row["chargeMode"]
    await coord.async_refresh()
    assert observations[RANDOM_SERIAL] == last_observation
    assert select.current_option == confirmed_label
    await select.async_handle_select_option("Scheduled")
    coord.client.set_charge_mode.assert_awaited_with(
        RANDOM_SERIAL, "SCHEDULED_CHARGING", previous_mode=embedded_preference
    )


async def test_charge_mode_request_preserves_confirmed_effective_sensor_value(
    coordinator_factory,
):
    from custom_components.enphase_ev.select import ChargeModeSelect
    from custom_components.enphase_ev.sensor import EnphaseChargeModeSensor

    coord = coordinator_factory()
    coord.data[RANDOM_SERIAL]["charge_mode"] = "IDLE"
    coord.client.set_charge_mode = AsyncMock(return_value={})
    coord.async_request_refresh = AsyncMock()
    select = ChargeModeSelect(coord, RANDOM_SERIAL)
    sensor = EnphaseChargeModeSensor(coord, RANDOM_SERIAL)
    assert sensor.native_value == "IDLE"

    await select.async_handle_select_option("Scheduled")

    assert select.current_option == "Scheduled"
    assert sensor.native_value == "IDLE"


async def test_failed_charge_mode_keeps_readback_through_inferred_status(
    coordinator_factory,
):
    from custom_components.enphase_ev.select import ChargeModeSelect
    from custom_components.enphase_ev.sensor import EnphaseChargeModeSensor

    coord = coordinator_factory()
    coord.data[RANDOM_SERIAL]["charge_mode"] = "MANUAL_CHARGING"
    coord.client.set_charge_mode = AsyncMock(
        side_effect=ServiceValidationError("Enphase rejected the request")
    )
    entity = ChargeModeSelect(coord, RANDOM_SERIAL)
    sensor = EnphaseChargeModeSensor(coord, RANDOM_SERIAL)

    with pytest.raises(ServiceValidationError):
        await entity.async_handle_select_option("Scheduled")
    coord.async_set_updated_data(
        {
            RANDOM_SERIAL: {
                **coord.data[RANDOM_SERIAL],
                "charge_mode": "GREEN_CHARGING",
                "charge_mode_source": "explicit_status",
            }
        }
    )

    assert entity.current_option == "Manual"
    assert sensor.native_value == "MANUAL_CHARGING"


async def test_late_scheduler_lookup_does_not_replace_matching_readback(
    coordinator_factory,
):
    coord = coordinator_factory()
    coord.client.set_charge_mode = AsyncMock(return_value={})
    coord.async_request_refresh = AsyncMock()
    runtime = coord.evse_runtime
    await runtime.async_set_charge_mode(RANDOM_SERIAL, "SCHEDULED_CHARGING")
    started = asyncio.Event()
    release = asyncio.Event()

    async def read_mode(_serial):
        if started.is_set():
            return "SCHEDULED_CHARGING"
        started.set()
        await release.wait()
        return "MANUAL_CHARGING"

    coord.client.charge_mode = AsyncMock(side_effect=read_mode)
    older = asyncio.create_task(runtime.async_get_charge_mode(RANDOM_SERIAL))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        assert (
            await runtime.async_get_charge_mode(RANDOM_SERIAL) == "SCHEDULED_CHARGING"
        )
    finally:
        release.set()
        assert await older is None

    update = coord.control_updates.updates[("charge_mode", RANDOM_SERIAL)]
    assert update.status == "confirmed"
    assert update.observed == {"mode": "SCHEDULED_CHARGING"}


@pytest.mark.parametrize("hidden", [False, True])
async def test_pending_smart_option_survives_changing_scheduler_choices(
    coordinator_factory, hidden
):
    from custom_components.enphase_ev.select import ChargeModeSelect

    coord = coordinator_factory()
    coord.data[RANDOM_SERIAL]["charge_mode_pref"] = "MANUAL_CHARGING"
    smart_choices = {
        "data": {
            "modes": {
                "smartCharging": {"enabled": True, "chargingMode": "SMART_CHARGING"}
            }
        }
    }
    coord.client._json = AsyncMock(return_value=smart_choices)
    await coord.client.charge_mode(RANDOM_SERIAL)
    coord.client.set_charge_mode = AsyncMock(return_value={})
    coord.async_request_refresh = AsyncMock()
    entity = ChargeModeSelect(coord, RANDOM_SERIAL)
    started, release = asyncio.Event(), asyncio.Event()
    green_choices = {
        "data": {
            "modes": {
                "greenCharging": {"enabled": True, "chargingMode": "GREEN_CHARGING"}
            }
        }
    }

    async def stale_choices(*_args, **_kwargs):
        started.set()
        await release.wait()
        return green_choices

    coord.client._json.side_effect = stale_choices
    stale = asyncio.create_task(coord.evse_runtime.async_get_charge_mode(RANDOM_SERIAL))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        await entity.async_handle_select_option("Smart")
        assert entity.current_option == "Smart"

        coord.client._json.side_effect = None
        coord.client._json.return_value = green_choices
        assert (
            await coord.evse_runtime.async_get_charge_mode(RANDOM_SERIAL)
            == "GREEN_CHARGING"
        )
        assert coord.client.charge_mode_solar_modes(RANDOM_SERIAL) == (
            "GREEN_CHARGING",
        )
        assert entity.current_option == "Smart"
        assert "Smart" in entity.options
        with pytest.raises(ServiceValidationError) as err:
            await entity.async_handle_select_option("Green")
        assert err.value.translation_key == "control_change_pending"
        coord.client.set_charge_mode.assert_awaited_once()

        coord.client._json.return_value = {
            "data": {
                "modes": {
                    "smartCharging": {
                        "enabled": True,
                        "chargingMode": "SMART_CHARGING",
                        "isHidden": hidden,
                    }
                }
            }
        }
        assert (
            await coord.evse_runtime.async_get_charge_mode(RANDOM_SERIAL)
            == "SMART_CHARGING"
        )
        assert entity.current_option == "Smart"
    finally:
        release.set()
        await asyncio.gather(stale, return_exceptions=True)

    assert stale.result() is None
    assert coord.client.charge_mode_solar_modes(RANDOM_SERIAL) == (
        () if hidden else ("SMART_CHARGING",)
    )
    assert (
        coord.control_updates.updates[("charge_mode", RANDOM_SERIAL)].status
        == "confirmed"
    )
    assert entity.current_option == "Smart"
    assert "Smart" in entity.options
    assert "Green" not in entity.options
    if hidden:
        with pytest.raises(ServiceValidationError) as err:
            await entity.async_handle_select_option("Smart")
        assert err.value.translation_key == "charge_mode_invalid_option"
        coord.client.set_charge_mode.assert_awaited_once()


async def test_hidden_active_green_cannot_select_smart_through_alias(
    coordinator_factory,
):
    from custom_components.enphase_ev.select import ChargeModeSelect

    coord = coordinator_factory()
    coord.client._json = AsyncMock(
        return_value={
            "data": {
                "modes": {
                    "smartCharging": {
                        "enabled": False,
                        "chargingMode": "SMART_CHARGING",
                    },
                    "greenCharging": {
                        "enabled": True,
                        "chargingMode": "GREEN_CHARGING",
                        "isHidden": True,
                    },
                }
            }
        }
    )
    coord.client.set_charge_mode = AsyncMock()
    assert (
        await coord.evse_runtime.async_get_charge_mode(RANDOM_SERIAL)
        == "GREEN_CHARGING"
    )
    entity = ChargeModeSelect(coord, RANDOM_SERIAL)

    assert entity.options == ["Manual", "Scheduled", "Smart", "Green"]
    assert entity.current_option == "Green"
    with pytest.raises(ServiceValidationError) as err:
        await entity.async_handle_select_option("Green")
    assert err.value.translation_key == "charge_mode_invalid_option"
    coord.client.set_charge_mode.assert_not_awaited()


async def test_pending_profile_option_survives_missing_capability(coordinator_factory):
    from custom_components.enphase_ev.select import SystemProfileSelect

    coord = coordinator_factory()
    coord._battery_profile = "self-consumption"
    coord._battery_show_full_backup = True
    coord._battery_user_is_owner = True
    select = SystemProfileSelect(coord)
    started, release = asyncio.Event(), asyncio.Event()

    async def submit(*_args, **_kwargs):
        started.set()
        await release.wait()
        raise ServiceValidationError("Enphase rejected the request")

    write = AsyncMock(side_effect=submit)
    coord.client.set_battery_profile = write
    task = asyncio.create_task(select.async_handle_select_option("Full Backup"))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        coord._battery_show_full_backup = None
        assert "Full Backup" not in coord.battery_profile_option_labels.values()
        assert "Full Backup" in select.options
        assert select.current_option == "Full Backup"
        with pytest.raises(ServiceValidationError) as err:
            await select.async_handle_select_option("Self-Consumption")
        assert err.value.translation_key == "control_change_pending"
        write.assert_awaited_once()
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)

    with pytest.raises(ServiceValidationError):
        task.result()
    assert select.current_option == "Self-Consumption"
    assert "Full Backup" not in select.options


@pytest.mark.parametrize(
    ("control", "new_readback"),
    [("system_profile", False), ("charge_mode", False), ("charge_mode", True)],
)
async def test_cancelled_refresh_reverts_select_but_keeps_accepted_request(
    coordinator_factory, control, new_readback
):
    from custom_components.enphase_ev.select import (
        ChargeModeSelect,
        SystemProfileSelect,
    )

    coord = coordinator_factory()
    write = AsyncMock(return_value={})
    if control == "system_profile":
        coord._battery_profile = "self-consumption"
        coord._battery_show_full_backup = True
        coord._battery_user_is_owner = True
        coord.client.set_battery_profile = write
        entity = SystemProfileSelect(coord)
        key = (control, None)
        old_label, new_label = "Self-Consumption", "Full Backup"
    else:
        coord.data[RANDOM_SERIAL]["charge_mode_pref"] = "MANUAL_CHARGING"
        coord.client.set_charge_mode = write
        entity = ChargeModeSelect(coord, RANDOM_SERIAL)
        key = (control, RANDOM_SERIAL)
        old_label, new_label = "Manual", "Scheduled"
    refresh_started = asyncio.Event()

    async def refresh():
        refresh_started.set()
        await asyncio.Future()

    coord.async_request_refresh = refresh
    task = asyncio.create_task(entity.async_handle_select_option(new_label))
    try:
        await asyncio.wait_for(refresh_started.wait(), timeout=5)
        assert entity.current_option == new_label
        if new_readback:
            coord.evse_runtime.record_charge_mode_status(
                RANDOM_SERIAL, ("GREEN_CHARGING",), datetime.now(UTC)
            )
            coord.async_set_updated_data(
                {
                    RANDOM_SERIAL: {
                        **coord.data[RANDOM_SERIAL],
                        "charge_mode": "GREEN_CHARGING",
                        "charge_mode_source": "explicit_status",
                        "charge_mode_explicit_solar": True,
                    }
                }
            )
            assert entity.current_option == new_label
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert task.cancelled()
    assert entity.current_option == ("Green" if new_readback else old_label)
    update = coord.control_updates.updates[key]
    assert update.status == "pending"
    with pytest.raises(ServiceValidationError) as err:
        await entity.async_handle_select_option(old_label)
    assert err.value.translation_key == "control_change_pending"
    write.assert_awaited_once()

    if control == "charge_mode":
        coord.client.charge_mode = AsyncMock(return_value="SCHEDULED_CHARGING")
        await coord.evse_runtime.async_get_charge_mode(RANDOM_SERIAL)
        assert update.status == "confirmed"
        assert entity.current_option == new_label


@pytest.mark.parametrize("control", ["system_profile", "charge_mode"])
@pytest.mark.parametrize("outcome", ["confirmed", "failed", "cancelled", "unconfirmed"])
async def test_registered_select_shows_pending_request(
    hass,
    coordinator_factory,
    config_entry,
    select_component,
    monkeypatch,
    control,
    outcome,
):
    import logging

    from homeassistant.helpers.entity_component import EntityComponent

    from custom_components.enphase_ev import control_updates
    from custom_components.enphase_ev.select import (
        ChargeModeSelect,
        SystemProfileSelect,
    )
    from custom_components.enphase_ev.sensor import (
        EnphaseChargeModeSensor,
        EnphaseSystemProfileStatusSensor,
    )

    coord = coordinator_factory(serials=[RANDOM_SERIAL, RANDOM_SERIAL_ALT])
    coord.async_request_refresh = AsyncMock()
    timers = []

    def schedule_expiry(_hass, _delay, expire):
        timers.append(expire)
        return lambda: None

    monkeypatch.setattr(control_updates, "async_call_later", schedule_expiry)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def submit(*args, **_kwargs):
        if args and args[0] == RANDOM_SERIAL_ALT:
            return {"message": "success"}
        entered.set()
        await release.wait()
        if outcome == "failed":
            raise ServiceValidationError("Enphase rejected the request")
        return {"message": "success"}

    write = AsyncMock(side_effect=submit)
    if control == "system_profile":
        coord._battery_profile = "self-consumption"
        coord._battery_backup_percentage = 20
        coord._battery_show_full_backup = True
        coord._battery_user_is_owner = True
        coord.client.set_battery_profile = write
        entity = SystemProfileSelect(coord)
        sensor = EnphaseSystemProfileStatusSensor(coord)
        key = (control, None)
        old_label, new_label = "Self-Consumption", "Full Backup"
        old_value, new_value = old_label, new_label
        feedback = {"profile_key": "backup_only", "profile_ready": True}
    else:
        for serial in (RANDOM_SERIAL, RANDOM_SERIAL_ALT):
            coord.data[serial]["charge_mode_pref"] = "MANUAL_CHARGING"
        coord.client.set_charge_mode = write
        entity = ChargeModeSelect(coord, RANDOM_SERIAL)
        sensor = EnphaseChargeModeSensor(coord, RANDOM_SERIAL)
        key = (control, RANDOM_SERIAL)
        old_label, new_label = "Manual", "Scheduled"
        old_value, new_value = "MANUAL_CHARGING", "SCHEDULED_CHARGING"
        feedback = {"mode": new_value}

    entity.entity_id = "select.pending_request_under_test"
    select_component._platforms["select"].config_entry = config_entry
    await select_component.async_add_entities([entity])
    sensor_component = EntityComponent(logging.getLogger(__name__), "sensor", hass)
    sensor_component._platforms["sensor"].config_entry = config_entry
    await sensor_component.async_add_entities([sensor])

    async def choose(option, select=entity):
        await hass.services.async_call(
            "select",
            "select_option",
            {"entity_id": select.entity_id, "option": option},
            blocking=True,
        )

    tracker = coord.control_updates
    old_tokens = tracker.read_tokens()
    assert hass.states.get(entity.entity_id).state == old_label
    cancel_request = True
    task = asyncio.create_task(choose(new_label))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        assert hass.states.get(entity.entity_id).state == new_label
        assert sensor.native_value == old_value
        with pytest.raises(ServiceValidationError) as err:
            await choose(old_label)
        assert err.value.translation_key == "control_change_pending"
        write.assert_awaited_once()

        if control == "system_profile":
            with pytest.raises(ServiceValidationError) as err:
                await coord.battery_runtime.async_set_battery_reserve(30)
            assert err.value.translation_key == "control_change_pending"
        elif outcome == "confirmed":
            other_select = ChargeModeSelect(coord, RANDOM_SERIAL_ALT)
            other_select.entity_id = "select.other_charger_under_test"
            await select_component.async_add_entities([other_select])
            assert hass.states.get(other_select.entity_id).state == "Manual"
            await choose("Scheduled", other_select)
            assert hass.states.get(other_select.entity_id).state == "Scheduled"
            assert [call.args[0] for call in write.await_args_list] == [
                RANDOM_SERIAL,
                RANDOM_SERIAL_ALT,
            ]
        cancel_request = outcome == "cancelled"
    finally:
        if cancel_request:
            task.cancel()
        release.set()
        await asyncio.gather(task, return_exceptions=True)

    if outcome == "failed":
        with pytest.raises(ServiceValidationError):
            await task
    elif outcome == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        await task
        tracker.observe(*key, feedback, old_tokens)
        assert tracker.updates[key].status == "pending"
        unaltered = (
            {"profile_key": "self-consumption", "profile_ready": True}
            if control == "system_profile"
            else {"mode": old_value}
        )
        tracker.observe(*key, unaltered, tracker.read_tokens())
        assert tracker.updates[key].status == "pending"
        assert hass.states.get(entity.entity_id).state == new_label
        assert sensor.native_value == old_value
        if outcome == "confirmed":
            if control == "system_profile":
                coord._battery_profile = "backup_only"
                tracker.observe(*key, feedback, tracker.read_tokens())
            else:
                coord.client.charge_mode = AsyncMock(return_value=new_value)
                assert (
                    await coord.evse_runtime.async_get_charge_mode(RANDOM_SERIAL)
                    == new_value
                )
                assert hass.states.get(entity.entity_id).state == new_label
                stale_data = {serial: dict(data) for serial, data in coord.data.items()}
                coord.data[RANDOM_SERIAL]["charge_mode_pref"] = new_value
                coord.publish_enrichment(dict(coord.data))
            assert tracker.updates[key].status == "confirmed"
            assert hass.states.get(entity.entity_id).state == new_label
            assert sensor.native_value == new_value
            if control == "charge_mode":
                # A follow-up command may arrive before the fresh scheduler
                # value is merged into the next charger snapshot.
                coord.publish_enrichment(stale_data)
                write.side_effect = ServiceValidationError("Enphase rejected the retry")
                with pytest.raises(ServiceValidationError):
                    await choose(old_label)
                write.assert_awaited_with(
                    RANDOM_SERIAL, old_value, previous_mode=new_value
                )
                assert hass.states.get(entity.entity_id).state == new_label
                write.reset_mock(side_effect=True)
                write.side_effect = submit
                await choose(old_label)
                write.assert_awaited_once_with(
                    RANDOM_SERIAL, old_value, previous_mode=new_value
                )
            return
        timers[0](None)
        assert tracker.updates[key].status == "unconfirmed"

    assert hass.states.get(entity.entity_id).state == old_label
    assert sensor.native_value == old_value
    tracker.require_write_idle(tracker.updates[key].group, key[1])


@pytest.mark.asyncio
async def test_system_profile_request_status_is_independent_of_display(
    coordinator_factory,
):
    from custom_components.enphase_ev.select import SystemProfileSelect

    coord = coordinator_factory()
    coord._battery_profile = "self-consumption"
    coord._battery_show_full_backup = True
    entity = SystemProfileSelect(coord)
    runtime = coord.control_updates
    key = ("system_profile", None)

    assert entity.extra_state_attributes["control_update_status"] == "idle"
    request = runtime.begin(
        *key, {"profile_key": "backup_only"}, {"profile_key": "self-consumption"}
    )
    assert entity.extra_state_attributes["control_update_status"] == "pending"

    runtime.finish(key, request)
    assert entity.extra_state_attributes["control_update_status"] == "pending"
    assert entity.current_option == "Full Backup"
    coord._battery_profile = "backup_only"
    runtime.observe(*key, {"profile_key": "backup_only"}, runtime.read_tokens())
    assert entity.extra_state_attributes["control_update_status"] == "confirmed"
    assert entity.current_option == "Full Backup"


@pytest.mark.asyncio
async def test_system_profile_select_sets_profile(coordinator_factory):
    from custom_components.enphase_ev.select import SystemProfileSelect

    coord = coordinator_factory()
    coord._battery_show_charge_from_grid = True  # noqa: SLF001
    coord._battery_show_savings_mode = True  # noqa: SLF001
    coord._battery_show_ai_opti_savings_mode = True  # noqa: SLF001
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    coord.battery_runtime.async_set_system_profile = AsyncMock()

    sel = SystemProfileSelect(coord)
    await sel.async_select_option("Savings")

    coord.battery_runtime.async_set_system_profile.assert_awaited_once_with(
        "cost_savings"
    )

    await sel.async_select_option("AI Optimisation")
    coord.battery_runtime.async_set_system_profile.assert_awaited_with(
        "ai_optimisation"
    )


@pytest.mark.asyncio
async def test_system_profile_select_rejects_unknown_option(coordinator_factory):
    from custom_components.enphase_ev.select import SystemProfileSelect

    coord = coordinator_factory()
    coord._battery_show_charge_from_grid = True  # noqa: SLF001
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    sel = SystemProfileSelect(coord)

    with pytest.raises(ServiceValidationError, match="not available"):
        await sel.async_select_option("Not A Mode")


@pytest.mark.asyncio
async def test_system_profile_select_surfaces_validation_error(coordinator_factory):
    from custom_components.enphase_ev.select import SystemProfileSelect

    coord = coordinator_factory()
    coord._battery_show_charge_from_grid = True  # noqa: SLF001
    coord._battery_show_savings_mode = True  # noqa: SLF001
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    coord.battery_runtime.async_set_system_profile = AsyncMock(
        side_effect=ServiceValidationError("Battery profile update was rejected.")
    )
    sel = SystemProfileSelect(coord)

    with pytest.raises(ServiceValidationError, match="rejected"):
        await sel.async_select_option("Savings")


@pytest.mark.asyncio
async def test_system_profile_select_translates_raw_http_forbidden(coordinator_factory):
    from custom_components.enphase_ev.select import SystemProfileSelect

    coord = coordinator_factory()
    coord._battery_show_charge_from_grid = True  # noqa: SLF001
    coord._battery_show_savings_mode = True  # noqa: SLF001
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    coord.battery_runtime.async_set_system_profile = AsyncMock(
        side_effect=aiohttp.ClientResponseError(
            request_info=None,
            history=(),
            status=403,
            message="Forbidden",
        )
    )
    sel = SystemProfileSelect(coord)

    with pytest.raises(ServiceValidationError, match="HTTP 403 Forbidden"):
        await sel.async_select_option("Savings")


@pytest.mark.asyncio
async def test_system_profile_select_translates_raw_http_unauthorized(
    coordinator_factory,
):
    from custom_components.enphase_ev.select import SystemProfileSelect

    coord = coordinator_factory()
    coord._battery_show_charge_from_grid = True  # noqa: SLF001
    coord._battery_show_savings_mode = True  # noqa: SLF001
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    coord.battery_runtime.async_set_system_profile = AsyncMock(
        side_effect=aiohttp.ClientResponseError(
            request_info=None,
            history=(),
            status=401,
            message="Unauthorized",
        )
    )
    sel = SystemProfileSelect(coord)

    with pytest.raises(ServiceValidationError, match="Reauthenticate"):
        await sel.async_select_option("Savings")


@pytest.mark.asyncio
async def test_system_profile_select_translates_raw_http_other_error(
    coordinator_factory,
):
    from custom_components.enphase_ev.select import SystemProfileSelect

    coord = coordinator_factory()
    coord._battery_show_charge_from_grid = True  # noqa: SLF001
    coord._battery_show_savings_mode = True  # noqa: SLF001
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    coord.battery_runtime.async_set_system_profile = AsyncMock(
        side_effect=aiohttp.ClientResponseError(
            request_info=None,
            history=(),
            status=500,
            message="Boom",
        )
    )
    sel = SystemProfileSelect(coord)

    with pytest.raises(ServiceValidationError, match="update failed"):
        await sel.async_select_option("Savings")


@pytest.mark.asyncio
async def test_system_profile_select_translates_raw_network_error(
    coordinator_factory,
):
    from custom_components.enphase_ev.select import SystemProfileSelect

    coord = coordinator_factory()
    coord._battery_show_charge_from_grid = True  # noqa: SLF001
    coord._battery_show_savings_mode = True  # noqa: SLF001
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    coord.battery_runtime.async_set_system_profile = AsyncMock(
        side_effect=aiohttp.ClientConnectionError("boom")
    )
    sel = SystemProfileSelect(coord)

    with pytest.raises(ServiceValidationError, match="network error"):
        await sel.async_select_option("Savings")


@pytest.mark.asyncio
async def test_system_profile_select_translates_timeout_error(
    coordinator_factory,
):
    from custom_components.enphase_ev.select import SystemProfileSelect

    coord = coordinator_factory()
    coord._battery_show_charge_from_grid = True  # noqa: SLF001
    coord._battery_show_savings_mode = True  # noqa: SLF001
    coord._battery_profile = "self-consumption"  # noqa: SLF001
    coord.battery_runtime.async_set_system_profile = AsyncMock(
        side_effect=asyncio.TimeoutError()
    )
    sel = SystemProfileSelect(coord)

    with pytest.raises(ServiceValidationError, match="timed out"):
        await sel.async_select_option("Savings")


def test_system_profile_select_availability_fallback_and_device_info(
    coordinator_factory,
) -> None:
    from custom_components.enphase_ev.select import SystemProfileSelect

    coord = SimpleNamespace(
        site_id="site",
        hass=None,
        last_update_success=True,
        battery_has_encharge=True,
        battery_profile_selection_available=None,
        battery_controls_available=False,
        battery_write_access_confirmed=None,
        battery_user_is_owner=True,
        battery_user_is_installer=False,
        battery_profile_option_labels={"self-consumption": "Self-Consumption"},
        battery_profile_option_keys=["self-consumption"],
        battery_selected_profile="self-consumption",
        inventory_view=SimpleNamespace(
            has_type_for_entities=lambda type_key: type_key == "envoy",
            type_device_info=lambda _type_key: None,
        ),
    )

    sel = SystemProfileSelect(coord)
    assert sel.available is False
    assert device_info_fields(sel.device_info)["identifiers"] == {
        ("enphase_ev", "type:site:envoy")
    }

    coord.battery_controls_available = True
    coord.battery_user_is_owner = False
    coord.battery_user_is_installer = False
    assert sel.available is False

    coord.inventory_view.has_type_for_entities = lambda _type_key: False
    assert sel.available is False

    expected = {"identifiers": {("enphase_ev", "provided")}}
    coord.inventory_view.has_type_for_entities = lambda type_key: type_key == "envoy"
    coord.inventory_view.type_device_info = MagicMock(return_value=expected)
    assert sel.device_info is expected


def test_system_profile_select_available_with_legacy_fallback_controls() -> None:
    from custom_components.enphase_ev.select import SystemProfileSelect

    coord = SimpleNamespace(
        inventory_view=SimpleNamespace(
            has_type=lambda type_key: type_key == "envoy",
            type_bucket=lambda _key: None,
            type_device_info=lambda _key: None,
            has_type_for_entities=lambda type_key: type_key == "envoy",
        ),
        site_id="site",
        hass=None,
        last_update_success=True,
        battery_has_encharge=True,
        battery_settings_read_failed=False,
        battery_profile_selection_available=None,
        battery_controls_available=True,
        battery_write_access_confirmed=None,
        battery_user_is_owner=True,
        battery_user_is_installer=False,
        battery_profile_option_labels={"self-consumption": "Self-Consumption"},
        battery_profile_option_keys=["self-consumption"],
        battery_selected_profile="self-consumption",
    )

    sel = SystemProfileSelect(coord)
    assert sel.available is True

    coord.battery_user_is_owner = False
    coord.battery_user_is_installer = False
    assert sel.available is False


def test_system_profile_select_unavailable_when_legacy_controls_absent() -> None:
    from custom_components.enphase_ev.select import SystemProfileSelect

    coord = SimpleNamespace(
        site_id="site",
        hass=None,
        last_update_success=True,
        battery_has_encharge=True,
        has_type=lambda type_key: type_key == "envoy",
        battery_profile_selection_available=None,
        battery_controls_available=False,
        battery_write_access_confirmed=None,
        battery_user_is_owner=True,
        battery_user_is_installer=False,
        battery_profile_option_labels={"self-consumption": "Self-Consumption"},
        battery_profile_option_keys=["self-consumption"],
        battery_selected_profile="self-consumption",
    )

    assert SystemProfileSelect(coord).available is False


@pytest.mark.asyncio
async def test_async_setup_entry_select_cleanup_waits_for_inventory_ready(
    hass, config_entry, coordinator_factory, monkeypatch
) -> None:
    from homeassistant.helpers import entity_registry as er

    from custom_components.enphase_ev.select import async_setup_entry

    coord = coordinator_factory()
    coord._devices_inventory_ready = False  # noqa: SLF001
    config_entry.runtime_data = EnphaseRuntimeData(coordinator=coord)

    ent_reg = er.async_get(hass)
    stale = ent_reg.async_get_or_create(
        "select",
        "enphase_ev",
        f"enphase_ev_{RANDOM_SERIAL}_charge_mode_select",
        config_entry=config_entry,
    )
    remove_spy = MagicMock(wraps=ent_reg.async_remove)
    monkeypatch.setattr(ent_reg, "async_remove", remove_spy)

    await async_setup_entry(hass, config_entry, lambda *_args, **_kwargs: None)

    remove_spy.assert_not_called()
    assert ent_reg.async_get(stale.entity_id) is not None


def test_charge_mode_solar_hint_survives_missing_optional_profile_helper(
    coordinator_factory, monkeypatch
):
    from custom_components.enphase_ev.select import ChargeModeSelect

    coord = coordinator_factory(
        data={RANDOM_SERIAL: {"charge_mode_pref": "MANUAL_CHARGING"}}
    )
    monkeypatch.setattr(coord, "_battery_profile_charge_mode_preference", None)
    monkeypatch.setattr(coord, "_cached_charge_mode_preference", lambda serial: None)
    entity = ChargeModeSelect(coord, RANDOM_SERIAL)
    entity._solar_mode_keys = ("GREEN_CHARGING",)
    entity._solar_mode_is_hint = True
    assert entity._solar_modes() == ("GREEN_CHARGING",)
    coord.data[RANDOM_SERIAL]["charge_mode_pref"] = "SMART_CHARGING"
    monkeypatch.setattr(
        coord.client, "charge_mode_solar_modes", lambda serial: ("GREEN_CHARGING",)
    )
    monkeypatch.setattr(
        coord.client,
        "invalidate_charge_mode_solar_modes",
        lambda *args, **kwargs: False,
    )
    assert entity.current_option is None


async def test_battery_schedule_type_ignores_unknown_label(
    hass, config_entry, coordinator_factory
):
    from custom_components.enphase_ev.select import BatteryNewScheduleTypeSelect
    from custom_components.enphase_ev.battery_schedule_editor import (
        BatteryScheduleEditorManager,
    )

    coord = coordinator_factory()
    editor = BatteryScheduleEditorManager(coord)
    config_entry.runtime_data = EnphaseRuntimeData(
        coordinator=coord, battery_schedule_editor=editor
    )
    entity = BatteryNewScheduleTypeSelect(coord, config_entry)
    entity.hass = hass
    editor.select_schedule("new_schedule")
    before = editor.edit.schedule_type
    await entity.async_select_option("unknown")
    assert editor.edit.schedule_type == before


async def test_cached_reload_expires_scheduler_capability_with_the_preference_cache(
    coordinator_factory,
):
    import time
    from custom_components.enphase_ev.evse_runtime import CHARGE_MODE_CACHE_TTL
    from custom_components.enphase_ev.select import ChargeModeSelect

    coord = coordinator_factory()
    coord.cached_reload = True
    serial = coord.iter_serials()[0]
    confirm_cached_reload_chargers(coord, serial)
    entity = ChargeModeSelect(coord, serial)
    assert not entity.available
    coord.client.charge_mode = AsyncMock(return_value="MANUAL_CHARGING")
    assert await coord.evse_runtime.async_get_charge_mode(serial) == "MANUAL_CHARGING"
    assert entity.available
    coord.evse_runtime.state._charge_mode_cache[serial] = (
        "MANUAL_CHARGING",
        time.monotonic() - CHARGE_MODE_CACHE_TTL - 1,
    )
    assert coord.evse_runtime.cached_charge_mode_preference(serial) is None
    assert not entity.available
    coord.client.set_charge_mode = AsyncMock()
    with pytest.raises(ServiceValidationError):
        await coord.evse_runtime.async_set_charge_mode(serial, "SCHEDULED_CHARGING")
    coord.client.set_charge_mode.assert_not_awaited()
    assert await coord.evse_runtime.async_get_charge_mode(serial) == "MANUAL_CHARGING"
    assert entity.available


async def test_automatic_poll_recovers_embedded_charge_mode_capability_for_each_charger(
    coordinator_factory, monkeypatch
):
    from custom_components.enphase_ev.select import ChargeModeSelect

    serials = (RANDOM_SERIAL, "another-charger")
    coord = coordinator_factory(serials=list(serials))
    coord.cached_reload = True
    coord._has_successful_refresh = True
    confirm_cached_reload_chargers(coord, *serials)
    coord.client.status = AsyncMock(
        return_value={
            "evChargerData": [
                {"sn": serial, "charging": False, "chargeMode": "MANUAL_CHARGING"}
                for serial in serials
            ],
        }
    )
    coord.client.charge_mode = AsyncMock(return_value="MANUAL_CHARGING")
    monkeypatch.setattr(coord, "_async_run_post_status_refresh_pipeline", AsyncMock())
    monkeypatch.setattr(coord, "_async_run_post_session_refresh_pipeline", AsyncMock())
    monkeypatch.setattr(coord.summary, "async_fetch", AsyncMock(return_value=[]))
    for name in (
        "async_resolve_green_battery_settings",
        "async_resolve_auth_settings",
        "async_resolve_charger_config",
    ):
        monkeypatch.setattr(coord.evse_runtime, name, AsyncMock(return_value={}))
    assert all(not ChargeModeSelect(coord, serial).available for serial in serials)

    # A sibling scheduler endpoint has already recovered global availability.
    coord.mark_scheduler_available()
    await coord.async_refresh()
    assert {call.args[0] for call in coord.client.charge_mode.await_args_list} == set(
        serials
    )
    assert all(ChargeModeSelect(coord, serial).available for serial in serials)
