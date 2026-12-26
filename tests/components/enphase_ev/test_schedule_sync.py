from __future__ import annotations

import asyncio
from datetime import timedelta
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.components.schedule.const import (
    CONF_FROM,
    CONF_THURSDAY,
    CONF_TO,
)
from homeassistant.components.schedule.const import DOMAIN as SCHEDULE_DOMAIN
from homeassistant.components import websocket_api
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import (
    MockConfigEntry,
)

from custom_components.enphase_ev.api import (
    EnphaseLoginWallUnauthorized,
    SchedulerUnavailable,
)
from custom_components.enphase_ev import _async_update_listener, async_unload_entry
from custom_components.enphase_ev.const import (
    DOMAIN,
    OPT_SCHEDULE_SYNC_ENABLED,
    OPT_USE_15_MINUTE_POWER_AVERAGE,
)
from custom_components.enphase_ev.runtime_data import EnphaseRuntimeData
from custom_components.enphase_ev import schedule_sync as schedule_sync_mod
from custom_components.enphase_ev.schedule_sync import ScheduleSync
from tests.components.enphase_ev.random_ids import RANDOM_SERIAL, RANDOM_SITE_ID


class DummyCoordinator(SimpleNamespace):
    runtime_active = True

    def __init__(self, hass, client, entry, data):
        super().__init__()
        self.hass = hass
        self.client = client
        self.config_entry = entry
        self.data = data
        self.serials = {RANDOM_SERIAL}
        self._listener = None
        self.scheduler_last_error = None
        if not hasattr(self.client, "scheduler_bearer"):
            legacy_bearer = getattr(self.client, "_bearer", None)
            if callable(legacy_bearer):
                self.client.scheduler_bearer = legacy_bearer
            else:
                self.client.scheduler_bearer = lambda: None
        if not hasattr(self.client, "has_scheduler_bearer"):
            self.client.has_scheduler_bearer = lambda: bool(
                self.client.scheduler_bearer()
            )
        if not hasattr(self.client, "control_headers"):
            self.client.control_headers = lambda: (
                {"Authorization": f"Bearer {token}"}
                if (token := self.client.scheduler_bearer())
                else {}
            )

    def iter_serials(self):
        return [RANDOM_SERIAL]

    def evse_control_status_available_for(self, serial: str) -> bool:
        return getattr(self, "evse_status_available", True) is True and (
            getattr(self, "cached_reload", False) is not True or serial in self.serials
        )

    def async_add_listener(self, cb):
        self._listener = cb

        def _unsub():
            self._listener = None

        return _unsub

    def scheduler_backoff_active(self) -> bool:
        backoff_active = getattr(self, "_scheduler_backoff_active", None)
        if not callable(backoff_active):
            return False
        return bool(backoff_active())

    def mark_scheduler_available(self) -> None:
        mark_available = getattr(self, "_mark_scheduler_available", None)
        if callable(mark_available):
            mark_available()

    def note_scheduler_unavailable(self, err: Exception) -> None:
        note_unavailable = getattr(self, "_note_scheduler_unavailable", None)
        if callable(note_unavailable):
            note_unavailable(err)


def _slot(slot_id: str, **overrides):
    base = {
        "id": slot_id,
        "startTime": "08:00",
        "endTime": "09:00",
        "days": [1],
        "scheduleType": "CUSTOM",
        "enabled": True,
        "remindFlag": False,
        "remindTime": None,
        "chargingLevel": 32,
        "chargingLevelAmp": 32,
        "recurringKind": "Recurring",
        "chargeLevelType": "Weekly",
        "sourceType": "SYSTEM",
    }
    base.update(overrides)
    return base


@pytest.fixture
def enphase_schedule_storage_path(hass, tmp_path, monkeypatch) -> Path:
    """Keep real schedule files private to each test and worker."""
    monkeypatch.setattr(hass.config, "config_dir", str(tmp_path))
    path = Path(hass.config.path(".storage", SCHEDULE_DOMAIN))
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


async def _setup_sync(hass, entry, payload):
    entry.add_to_hass(hass)
    options = dict(entry.options or {})
    if OPT_SCHEDULE_SYNC_ENABLED not in options:
        options[OPT_SCHEDULE_SYNC_ENABLED] = True
        hass.config_entries.async_update_entry(entry, options=options)
    await async_setup_component(hass, SCHEDULE_DOMAIN, {})
    client = SimpleNamespace()
    client._bearer = lambda: "token"
    client.get_schedules = AsyncMock(return_value=payload)
    client.patch_schedule = AsyncMock()
    client.patch_schedule_states = AsyncMock()
    coord = DummyCoordinator(
        hass,
        client,
        entry,
        data={RANDOM_SERIAL: {"display_name": "Garage Charger"}},
    )
    sync = ScheduleSync(hass, coord, entry)
    await sync.async_start()
    hass.data.setdefault("enphase_ev_schedule_syncs", []).append(sync)
    return sync, client


@pytest.mark.asyncio
async def test_schedule_sync_skips_when_scheduler_unavailable(hass) -> None:
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [],
    }
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"site_id": RANDOM_SITE_ID},
        options={OPT_SCHEDULE_SYNC_ENABLED: True},
    )
    entry.add_to_hass(hass)
    await async_setup_component(hass, SCHEDULE_DOMAIN, {})
    client = SimpleNamespace()
    client._bearer = lambda: "token"
    client.get_schedules = AsyncMock(return_value=payload)
    coord = DummyCoordinator(
        hass,
        client,
        entry,
        data={RANDOM_SERIAL: {"display_name": "Garage Charger"}},
    )
    coord._scheduler_backoff_active = lambda: True  # noqa: SLF001
    coord.scheduler_last_error = "scheduler down"

    sync = ScheduleSync(hass, coord, entry)
    await sync.async_start()
    hass.data.setdefault("enphase_ev_schedule_syncs", []).append(sync)

    assert sync._last_status == "scheduler_unavailable"
    assert sync._last_error == "scheduler down"
    client.get_schedules.assert_not_awaited()


@pytest.mark.asyncio
async def test_async_set_slot_enabled_skips_when_scheduler_backoff(hass) -> None:
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [],
    }
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"site_id": RANDOM_SITE_ID},
        options={OPT_SCHEDULE_SYNC_ENABLED: True},
    )
    sync, client = await _setup_sync(hass, entry, payload)
    coord = sync._coordinator
    coord._scheduler_backoff_active = lambda: True  # noqa: SLF001
    coord.scheduler_last_error = "scheduler down"
    sync._slot_cache = {
        RANDOM_SERIAL: {
            "slot-1": {
                "id": "slot-1",
                "scheduleType": "CUSTOM",
                "enabled": True,
                "startTime": "08:00",
                "endTime": "09:00",
            }
        }
    }

    await sync.async_set_slot_enabled(RANDOM_SERIAL, "slot-1", False)

    assert sync._last_status == "scheduler_unavailable"
    assert sync._last_error == "scheduler down"
    client.patch_schedule_states.assert_not_awaited()


@pytest.mark.asyncio
async def test_async_set_slot_enabled_marks_scheduler_available(hass) -> None:
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [],
    }
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"site_id": RANDOM_SITE_ID},
        options={OPT_SCHEDULE_SYNC_ENABLED: True},
    )
    sync, client = await _setup_sync(hass, entry, payload)
    coord = sync._coordinator
    coord._mark_scheduler_available = MagicMock()  # noqa: SLF001
    sync._slot_cache = {
        RANDOM_SERIAL: {
            "slot-1": {
                "id": "slot-1",
                "scheduleType": "CUSTOM",
                "enabled": True,
                "startTime": "08:00",
                "endTime": "09:00",
            }
        }
    }
    client.patch_schedule_states = AsyncMock(return_value={"meta": {}})

    await sync.async_set_slot_enabled(RANDOM_SERIAL, "slot-1", False)

    coord._mark_scheduler_available.assert_called_once()  # noqa: SLF001


@pytest.mark.asyncio
async def test_async_set_slot_enabled_handles_scheduler_unavailable(hass) -> None:
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [],
    }
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"site_id": RANDOM_SITE_ID},
        options={OPT_SCHEDULE_SYNC_ENABLED: True},
    )
    sync, client = await _setup_sync(hass, entry, payload)
    coord = sync._coordinator
    coord._note_scheduler_unavailable = MagicMock()  # noqa: SLF001
    sync._slot_cache = {
        RANDOM_SERIAL: {
            "slot-1": {
                "id": "slot-1",
                "scheduleType": "CUSTOM",
                "enabled": True,
                "startTime": "08:00",
                "endTime": "09:00",
            }
        }
    }
    client.patch_schedule_states = AsyncMock(side_effect=SchedulerUnavailable("down"))

    await sync.async_set_slot_enabled(RANDOM_SERIAL, "slot-1", False)

    assert sync._last_status == "scheduler_unavailable"
    assert sync._last_error == "down"
    coord._note_scheduler_unavailable.assert_called_once()  # noqa: SLF001


@pytest.mark.asyncio
async def test_async_set_slot_enabled_activates_auth_block_on_login_wall(
    hass,
) -> None:
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [],
    }
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"site_id": RANDOM_SITE_ID},
        options={OPT_SCHEDULE_SYNC_ENABLED: True},
    )
    sync, client = await _setup_sync(hass, entry, payload)
    coord = sync._coordinator
    err = EnphaseLoginWallUnauthorized(
        endpoint="/service/evse_scheduler/test/states",
        request_label="PATCH scheduler states",
        status=200,
        content_type="application/json; charset=utf-8",
    )
    coord._activate_auth_block_from_login_wall = MagicMock(
        return_value=True
    )  # noqa: SLF001
    sync._slot_cache = {
        RANDOM_SERIAL: {
            "slot-1": {
                "id": "slot-1",
                "scheduleType": "CUSTOM",
                "enabled": True,
                "startTime": "08:00",
                "endTime": "09:00",
            }
        }
    }
    client.patch_schedule_states = AsyncMock(side_effect=err)

    await sync.async_set_slot_enabled(RANDOM_SERIAL, "slot-1", False)

    assert sync._last_status == "auth_blocked"
    assert "Enphase login wall returned HTML" in sync._last_error
    coord._activate_auth_block_from_login_wall.assert_called_once_with(
        err
    )  # noqa: SLF001


@pytest.mark.asyncio
async def test_patch_slot_respects_scheduler_backoff(hass) -> None:
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [],
    }
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"site_id": RANDOM_SITE_ID},
        options={OPT_SCHEDULE_SYNC_ENABLED: True},
    )
    sync, _client = await _setup_sync(hass, entry, payload)
    coord = sync._coordinator
    coord._scheduler_backoff_active = lambda: True  # noqa: SLF001
    coord.scheduler_last_error = "down"
    sync._slot_cache = {
        RANDOM_SERIAL: {
            "slot-1": {
                "id": "slot-1",
                "scheduleType": "CUSTOM",
                "startTime": "08:00",
                "endTime": "09:00",
            }
        }
    }

    await sync._patch_slot(RANDOM_SERIAL, "slot-1", {"startTime": "09:00"})

    assert sync._last_status == "scheduler_unavailable"
    assert sync._last_error == "down"


@pytest.mark.asyncio
async def test_patch_slot_handles_scheduler_unavailable(hass) -> None:
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [],
    }
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"site_id": RANDOM_SITE_ID},
        options={OPT_SCHEDULE_SYNC_ENABLED: True},
    )
    sync, client = await _setup_sync(hass, entry, payload)
    coord = sync._coordinator
    coord._note_scheduler_unavailable = MagicMock()  # noqa: SLF001
    client.patch_schedule = AsyncMock(side_effect=SchedulerUnavailable("down"))
    sync._slot_cache = {
        RANDOM_SERIAL: {
            "slot-1": {
                "id": "slot-1",
                "scheduleType": "CUSTOM",
                "startTime": "08:00",
                "endTime": "09:00",
            }
        }
    }

    await sync._patch_slot(RANDOM_SERIAL, "slot-1", {"startTime": "09:00"})

    assert sync._last_status == "scheduler_unavailable"
    assert sync._last_error == "down"
    coord._note_scheduler_unavailable.assert_called_once()  # noqa: SLF001


@pytest.mark.asyncio
async def test_patch_slot_activates_auth_block_on_login_wall(hass) -> None:
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [],
    }
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"site_id": RANDOM_SITE_ID},
        options={OPT_SCHEDULE_SYNC_ENABLED: True},
    )
    sync, client = await _setup_sync(hass, entry, payload)
    coord = sync._coordinator
    err = EnphaseLoginWallUnauthorized(
        endpoint="/service/evse_scheduler/test/slot",
        request_label="PATCH scheduler slot",
        status=200,
        content_type="application/json; charset=utf-8",
    )
    coord._activate_auth_block_from_login_wall = MagicMock(
        return_value=True
    )  # noqa: SLF001
    client.patch_schedule = AsyncMock(side_effect=err)
    sync._slot_cache = {
        RANDOM_SERIAL: {
            "slot-1": {
                "id": "slot-1",
                "scheduleType": "CUSTOM",
                "startTime": "08:00",
                "endTime": "09:00",
            }
        }
    }

    await sync._patch_slot(RANDOM_SERIAL, "slot-1", {"startTime": "09:00"})

    assert sync._last_status == "auth_blocked"
    coord._activate_auth_block_from_login_wall.assert_called_once_with(
        err
    )  # noqa: SLF001


@pytest.mark.asyncio
async def test_patch_slot_marks_scheduler_available(hass) -> None:
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [],
    }
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"site_id": RANDOM_SITE_ID},
        options={OPT_SCHEDULE_SYNC_ENABLED: True},
    )
    sync, client = await _setup_sync(hass, entry, payload)
    coord = sync._coordinator
    coord._mark_scheduler_available = MagicMock()  # noqa: SLF001
    client.patch_schedule = AsyncMock(return_value={"meta": {}})
    sync._slot_cache = {
        RANDOM_SERIAL: {
            "slot-1": {
                "id": "slot-1",
                "scheduleType": "CUSTOM",
                "startTime": "08:00",
                "endTime": "09:00",
            }
        }
    }

    await sync._patch_slot(RANDOM_SERIAL, "slot-1", {"startTime": "09:00"})

    coord._mark_scheduler_available.assert_called_once()  # noqa: SLF001


@pytest.mark.asyncio
async def test_sync_serial_handles_scheduler_unavailable(hass) -> None:
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [],
    }
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"site_id": RANDOM_SITE_ID},
        options={OPT_SCHEDULE_SYNC_ENABLED: True},
    )
    sync, client = await _setup_sync(hass, entry, payload)
    coord = sync._coordinator
    coord._note_scheduler_unavailable = MagicMock()  # noqa: SLF001
    client.get_schedules = AsyncMock(side_effect=SchedulerUnavailable("down"))

    await sync.async_refresh(serials=[RANDOM_SERIAL])

    assert sync._last_status == "scheduler_unavailable"
    assert sync._last_error == "down"
    coord._note_scheduler_unavailable.assert_called_once()  # noqa: SLF001


@pytest.mark.asyncio
async def test_sync_serial_activates_auth_block_on_login_wall(hass) -> None:
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [],
    }
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"site_id": RANDOM_SITE_ID},
        options={OPT_SCHEDULE_SYNC_ENABLED: True},
    )
    sync, client = await _setup_sync(hass, entry, payload)
    coord = sync._coordinator
    err = EnphaseLoginWallUnauthorized(
        endpoint="/service/evse_scheduler/test/schedules",
        request_label="GET scheduler schedules",
        status=200,
        content_type="application/json; charset=utf-8",
    )
    coord._activate_auth_block_from_login_wall = MagicMock(
        return_value=True
    )  # noqa: SLF001
    client.get_schedules = AsyncMock(side_effect=err)

    await sync.async_refresh(serials=[RANDOM_SERIAL])

    assert sync._last_status == "auth_blocked"
    assert "Enphase login wall returned HTML" in sync._last_error
    coord._activate_auth_block_from_login_wall.assert_called_once_with(
        err
    )  # noqa: SLF001


@pytest.mark.asyncio
async def test_async_refresh_preserves_auth_block_status_on_login_wall(hass) -> None:
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [],
    }
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"site_id": RANDOM_SITE_ID},
        options={OPT_SCHEDULE_SYNC_ENABLED: True},
    )
    sync, client = await _setup_sync(hass, entry, payload)
    coord = sync._coordinator
    err = EnphaseLoginWallUnauthorized(
        endpoint="/service/evse_scheduler/test/schedules",
        request_label="GET scheduler schedules",
        status=200,
        content_type="application/json; charset=utf-8",
    )
    coord._activate_auth_block_from_login_wall = MagicMock(
        return_value=True
    )  # noqa: SLF001
    client.get_schedules = AsyncMock(side_effect=err)

    await sync.async_refresh(reason="startup", serials=[RANDOM_SERIAL])

    assert sync._last_status == "auth_blocked"
    assert sync._last_refresh_check is not None
    coord._activate_auth_block_from_login_wall.assert_called_once_with(
        err
    )  # noqa: SLF001


async def test_mixed_scheduler_failures_revoke_each_chargers_write_authority(hass):
    from tests.components.enphase_ev.random_ids import RANDOM_SERIAL_ALT

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"site_id": RANDOM_SITE_ID},
        options={OPT_SCHEDULE_SYNC_ENABLED: True},
    )
    sync, client = await _setup_sync(hass, entry, {"slots": []})
    coord = sync._coordinator
    coord.cached_reload = True
    serials = [RANDOM_SERIAL, RANDOM_SERIAL_ALT]
    assert await sync.async_refresh(reason="startup", serials=serials) is None
    assert all(sync.control_available(serial) for serial in serials)
    auth_error = EnphaseLoginWallUnauthorized(
        endpoint="/service/evse_scheduler/test/schedules",
        request_label="GET scheduler schedules",
        status=200,
        content_type="application/json; charset=utf-8",
    )
    coord._activate_auth_block_from_login_wall = MagicMock(return_value=False)
    client.get_schedules = AsyncMock(side_effect=[auth_error, {"slots": None}])
    try:
        await sync.async_refresh(reason="interval", serials=serials)
        assert sync._last_status == "auth_failed"
        assert not any(sync.control_available(serial) for serial in serials)
        coord._activate_auth_block_from_login_wall.assert_called_once_with(auth_error)
    finally:
        await sync.async_stop()


@pytest.mark.asyncio
async def test_sync_serial_marks_scheduler_available(hass) -> None:
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [],
    }
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"site_id": RANDOM_SITE_ID},
        options={OPT_SCHEDULE_SYNC_ENABLED: True},
    )
    sync, client = await _setup_sync(hass, entry, payload)
    coord = sync._coordinator
    coord._mark_scheduler_available = MagicMock()  # noqa: SLF001
    client.get_schedules = AsyncMock(return_value=payload)

    await sync.async_refresh(serials=[RANDOM_SERIAL])

    coord._mark_scheduler_available.assert_called_once()  # noqa: SLF001


@pytest.fixture(autouse=True)
async def _cleanup_schedule_sync(hass):
    yield
    for sync in hass.data.pop("enphase_ev_schedule_syncs", []):
        await sync.async_stop()


@pytest.mark.asyncio
async def test_schedule_sync_async_start_listener_error_when_enabled(hass) -> None:
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [],
    }
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"site_id": RANDOM_SITE_ID},
        options={OPT_SCHEDULE_SYNC_ENABLED: True},
    )
    entry.add_to_hass(hass)
    await async_setup_component(hass, SCHEDULE_DOMAIN, {})
    client = SimpleNamespace()
    client._bearer = lambda: "token"
    client.get_schedules = AsyncMock(return_value=payload)
    client.patch_schedule = AsyncMock()

    class BrokenCoordinator(DummyCoordinator):
        def async_add_listener(self, _cb):
            raise RuntimeError("boom")

    coord = BrokenCoordinator(hass, client, entry, data={})
    sync = ScheduleSync(hass, coord, entry)
    await sync.async_start()
    hass.data.setdefault("enphase_ev_schedule_syncs", []).append(sync)

    assert sync._unsub_coordinator is None


@pytest.mark.asyncio
async def test_schedule_sync_serializes_overlapping_start_stop_start(
    hass, monkeypatch
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"site_id": RANDOM_SITE_ID},
        options={OPT_SCHEDULE_SYNC_ENABLED: True},
    )
    entry.add_to_hass(hass)
    unsubscribe_interval = MagicMock()
    unsubscribe_coordinator = MagicMock()
    coordinator = SimpleNamespace(
        async_add_listener=MagicMock(return_value=unsubscribe_coordinator)
    )
    sync = ScheduleSync(hass, coordinator, entry)
    first_remove_started = asyncio.Event()
    release_first_remove = asyncio.Event()
    remove_calls = 0

    async def _remove_helpers() -> None:
        nonlocal remove_calls
        remove_calls += 1
        if remove_calls == 1:
            first_remove_started.set()
            await release_first_remove.wait()

    sync._remove_all_helpers = _remove_helpers  # type: ignore[method-assign]
    sync.async_refresh = AsyncMock()  # type: ignore[method-assign]
    track_interval = MagicMock(return_value=unsubscribe_interval)
    monkeypatch.setattr(schedule_sync_mod, "async_track_time_interval", track_interval)

    first_start = asyncio.create_task(sync.async_start())
    await first_remove_started.wait()
    stop = asyncio.create_task(sync.async_stop())
    await asyncio.sleep(0)
    release_first_remove.set()
    await asyncio.gather(first_start, stop)
    await sync.async_start()

    track_interval.assert_called_once()
    coordinator.async_add_listener.assert_called_once()
    sync.async_refresh.assert_awaited_once_with(reason="startup")
    assert sync._unsub_interval is unsubscribe_interval
    assert sync._unsub_coordinator is unsubscribe_coordinator
    await sync.async_stop()


@pytest.mark.parametrize("sync_enabled", [False, True])
@pytest.mark.parametrize("stored_helper", [False, True])
@pytest.mark.parametrize("trigger", ["options", "data"])
async def test_schedule_start_does_not_wait_for_listener_unloading_entry(
    hass, config_entry, monkeypatch, sync_enabled, stored_helper, trigger
) -> None:
    """Startup must not drain HA tasks that need its lifecycle lock to unload."""
    previous_options = {OPT_SCHEDULE_SYNC_ENABLED: sync_enabled}
    hass.config_entries.async_update_entry(config_entry, options=previous_options)
    client = SimpleNamespace(
        get_schedules=AsyncMock(return_value={"slots": []}),
        scheduler_bearer=lambda: "fixture-token",
    )
    coord = DummyCoordinator(hass, client, config_entry, data={})
    coord.mark_runtime_stopped = MagicMock()
    coord.async_cleanup_runtime_state = AsyncMock()
    coord.async_close = AsyncMock()
    sync = ScheduleSync(hass, coord, config_entry)
    coord.schedule_sync = sync
    collection = await sync._ensure_storage_collection()
    assert collection is not None
    helper_id = f"{DOMAIN}:{RANDOM_SERIAL}:schedule:reload-slot"
    registry = er.async_get(hass)
    if stored_helper:
        collection.data[helper_id] = {"id": helper_id, "name": "Legacy schedule"}
        registry.async_get_or_create(
            SCHEDULE_DOMAIN,
            SCHEDULE_DOMAIN,
            helper_id,
            config_entry=config_entry,
        )
        registry.async_get_or_create(
            "switch", DOMAIN, f"{helper_id}:enabled", config_entry=config_entry
        )
    runtime = EnphaseRuntimeData(
        coordinator=coord,
        applied_data=dict(config_entry.data),
        applied_options=previous_options,
    )
    config_entry.runtime_data = runtime
    config_entry._async_set_state(hass, ConfigEntryState.LOADED, None)
    if trigger == "options":
        hass.config_entries.async_update_entry(
            config_entry,
            options={**previous_options, OPT_USE_15_MINUTE_POWER_AVERAGE: True},
        )
    else:
        # Model a setup-time data update without assuming the reporter's source.
        hass.config_entries.async_update_entry(
            config_entry, data={**config_entry.data, "site_name": "Updated site"}
        )

    startup_entered = asyncio.Event()
    reload_started = asyncio.Event()

    async def _storage_during_reload():
        startup_entered.set()
        await reload_started.wait()
        return collection

    async def _reload(entry_id):
        assert entry_id == config_entry.entry_id
        config_entry._async_set_state(hass, ConfigEntryState.UNLOAD_IN_PROGRESS, None)
        reload_started.set()
        result = await async_unload_entry(hass, config_entry)
        config_entry._async_set_state(hass, ConfigEntryState.NOT_LOADED, None)
        return result

    monkeypatch.setattr(sync, "_ensure_storage_collection", _storage_during_reload)
    reload_entry = AsyncMock(side_effect=_reload)
    monkeypatch.setattr(hass.config_entries, "async_reload", reload_entry)
    monkeypatch.setattr(
        hass.config_entries, "async_forward_entry_unload", AsyncMock(return_value=True)
    )
    tasks = [
        hass.async_create_background_task(
            sync.async_start(), "enphase_ev_schedule_sync_start", eager_start=False
        )
    ]
    try:
        await asyncio.wait_for(startup_entered.wait(), 1)
        for _ in range(2):
            tasks.append(
                hass.async_create_task(
                    _async_update_listener(hass, config_entry),
                    "config entry update listener enphase_ev",
                    eager_start=False,
                )
            )
        await asyncio.wait_for(asyncio.gather(*tasks), 1)
        reload_entry.assert_awaited_once_with(config_entry.entry_id)
        coord.mark_runtime_stopped.assert_called_once_with()
        coord.async_cleanup_runtime_state.assert_awaited_once_with()
        coord.async_close.assert_awaited_once_with()
        assert config_entry.state is ConfigEntryState.NOT_LOADED
        assert config_entry.runtime_data is None
        assert not sync._lifecycle_lock.locked()
        assert not runtime.update_listener_lock.locked()
        assert sync._unsub_interval is None
        assert sync._unsub_coordinator is None
        assert helper_id not in collection.data
        assert (
            registry.async_get_entity_id(SCHEDULE_DOMAIN, SCHEDULE_DOMAIN, helper_id)
            is None
        )
        assert (
            registry.async_get_entity_id("switch", DOMAIN, f"{helper_id}:enabled")
            is None
        )
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await sync.async_stop()
        config_entry._async_set_state(hass, ConfigEntryState.NOT_LOADED, None)


def test_schedule_sync_notify_listeners_handles_exception(hass) -> None:
    sync = ScheduleSync(hass, SimpleNamespace(), None)
    calls: list[str] = []

    def _bad() -> None:
        raise RuntimeError("boom")

    def _good() -> None:
        calls.append("ok")

    sync.async_add_listener(_bad)
    sync.async_add_listener(_good)

    sync._notify_listeners()

    assert calls == ["ok"]


@pytest.mark.asyncio
async def test_schedule_sync_post_patch_refresh_dedupes(hass, monkeypatch) -> None:
    sync = ScheduleSync(hass, SimpleNamespace(), None)
    callbacks: list[callable] = []
    created: list[bool] = []
    names: list[str | None] = []

    def _fake_call_later(_hass, _delay, action):
        callbacks.append(action)
        return lambda: None

    def _create_task(coro, *, name=None):
        created.append(True)
        names.append(name)
        coro.close()

    monkeypatch.setattr(schedule_sync_mod, "async_call_later", _fake_call_later)
    monkeypatch.setattr(hass, "async_create_task", _create_task)
    sync.async_refresh = AsyncMock()

    sync._schedule_post_patch_refresh(RANDOM_SERIAL)
    sync._schedule_post_patch_refresh(RANDOM_SERIAL)

    assert len(callbacks) == 1
    callbacks[0](None)

    assert created == [True]
    assert len(names) == 1
    assert RANDOM_SERIAL not in str(names[0])
    assert "..." in str(names[0])
    assert RANDOM_SERIAL not in sync._pending_patch_refresh
    assert sync._pending_patch_refresh_tasks == {}  # noqa: SLF001


@pytest.mark.asyncio
async def test_schedule_sync_disable_support_noop_when_already_done(hass) -> None:
    sync = ScheduleSync(hass, SimpleNamespace(), None)
    sync._disabled_cleanup_done = True
    sync._remove_all_helpers = AsyncMock()

    await sync._disable_support()

    sync._remove_all_helpers.assert_not_awaited()


@pytest.mark.asyncio
async def test_schedule_sync_refresh_caches_slots_without_helpers(hass) -> None:
    slot_id = f"{RANDOM_SITE_ID}:{RANDOM_SERIAL}:slot-1"
    off_peak_id = f"{RANDOM_SITE_ID}:{RANDOM_SERIAL}:slot-2"
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [
            _slot(slot_id),
            _slot(
                off_peak_id,
                scheduleType="OFF_PEAK",
                startTime=None,
                endTime=None,
                enabled=False,
            ),
        ],
    }
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID}, options={})
    sync, _client = await _setup_sync(hass, entry, payload)
    assert sync._slot_cache[RANDOM_SERIAL][slot_id]["startTime"] == "08:00"
    assert sync._slot_cache[RANDOM_SERIAL][off_peak_id]["scheduleType"] == "OFF_PEAK"
    diag = sync.diagnostics()
    assert diag["enabled"] is True


@pytest.mark.asyncio
async def test_schedule_sync_listener_notified_on_refresh(hass) -> None:
    slot_id = f"{RANDOM_SITE_ID}:{RANDOM_SERIAL}:slot-listener"
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [_slot(slot_id)],
    }
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID}, options={})
    sync, _client = await _setup_sync(hass, entry, payload)

    calls: list[str] = []

    def _listener() -> None:
        calls.append("ping")

    unsub = sync.async_add_listener(_listener)
    await sync.async_refresh(reason="manual")
    assert calls
    unsub()
    count = len(calls)
    await sync.async_refresh(reason="manual")
    assert len(calls) == count


@pytest.mark.asyncio
async def test_schedule_sync_refresh_fetches_serials_concurrently(hass) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"site_id": RANDOM_SITE_ID},
        options={OPT_SCHEDULE_SYNC_ENABLED: True},
    )
    client = SimpleNamespace()
    client._bearer = lambda: "token"
    release = asyncio.Event()
    both_started = asyncio.Event()
    started: list[str] = []

    async def _get_schedules(sn: str):
        started.append(sn)
        if len(started) == 2:
            both_started.set()
        await release.wait()
        return {
            "meta": {"serverTimeStamp": f"{sn}-ts"},
            "config": {},
            "slots": [_slot(f"{sn}:slot-1")],
        }

    client.get_schedules = AsyncMock(side_effect=_get_schedules)
    coord = DummyCoordinator(
        hass,
        client,
        entry,
        data={
            RANDOM_SERIAL: {"display_name": "Garage Charger"},
            "SECONDARY": {"display_name": "Driveway Charger"},
        },
    )
    coord.iter_serials = lambda: [RANDOM_SERIAL, "SECONDARY"]  # type: ignore[assignment]
    sync = ScheduleSync(hass, coord, entry)

    refresh_task = asyncio.create_task(sync.async_refresh(reason="manual"))
    await asyncio.wait_for(both_started.wait(), timeout=1)
    release.set()
    await refresh_task

    assert set(started) == {RANDOM_SERIAL, "SECONDARY"}
    assert set(sync._slot_cache) == {RANDOM_SERIAL, "SECONDARY"}
    assert sync._last_status == "ok:manual"


@pytest.mark.asyncio
async def test_schedule_sync_removes_helper_when_slot_removed(hass) -> None:
    slot_id = f"{RANDOM_SITE_ID}:{RANDOM_SERIAL}:slot-3"
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [_slot(slot_id)],
    }
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID}, options={})
    sync, client = await _setup_sync(hass, entry, payload)

    client.get_schedules = AsyncMock(
        return_value={
            "meta": {"serverTimeStamp": "2025-01-02T00:00:00.000+00:00"},
            "config": {},
            "slots": [],
        }
    )
    await sync.async_refresh(reason="test")
    assert sync._slot_cache[RANDOM_SERIAL] == {}


@pytest.mark.asyncio
async def test_schedule_sync_disabled_skips_refresh(hass) -> None:
    slot_id = f"{RANDOM_SITE_ID}:{RANDOM_SERIAL}:slot-7"
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [_slot(slot_id)],
    }
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"site_id": RANDOM_SITE_ID},
        options={OPT_SCHEDULE_SYNC_ENABLED: False},
    )
    entry.add_to_hass(hass)
    await async_setup_component(hass, SCHEDULE_DOMAIN, {})
    client = SimpleNamespace()
    client._bearer = lambda: "token"
    client.get_schedules = AsyncMock(return_value=payload)
    client.patch_schedule = AsyncMock()
    coord = DummyCoordinator(hass, client, entry, data={})
    sync = ScheduleSync(hass, coord, entry)
    await sync.async_start()
    hass.data.setdefault("enphase_ev_schedule_syncs", []).append(sync)

    client.get_schedules.assert_not_awaited()


@pytest.mark.asyncio
async def test_schedule_sync_disable_support_removes_entities(hass) -> None:
    slot_id = f"{RANDOM_SITE_ID}:{RANDOM_SERIAL}:slot-disable"
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [_slot(slot_id)],
    }
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID}, options={})
    sync, client = await _setup_sync(hass, entry, payload)

    schedule_unique_id = f"{DOMAIN}:{RANDOM_SERIAL}:schedule:{slot_id}"
    ent_reg = er.async_get(hass)
    schedule_entity = ent_reg.async_get_or_create(
        SCHEDULE_DOMAIN,
        SCHEDULE_DOMAIN,
        schedule_unique_id,
        config_entry=entry,
        suggested_object_id="enphase_schedule_disable",
    )
    assert schedule_entity is not None
    assert sync._storage_collection is not None
    sync._storage_collection.data[schedule_unique_id] = {"name": "Legacy schedule"}

    switch_unique_id = f"{DOMAIN}:{RANDOM_SERIAL}:schedule:{slot_id}:enabled"
    ent_reg.async_get_or_create(
        "switch",
        DOMAIN,
        switch_unique_id,
        suggested_object_id="enphase_schedule_enabled",
    )
    assert ent_reg.async_get_entity_id("switch", DOMAIN, switch_unique_id) is not None

    initial_calls = client.get_schedules.await_count
    hass.config_entries.async_update_entry(
        entry, options={OPT_SCHEDULE_SYNC_ENABLED: False}
    )
    await sync.async_refresh(reason="manual")

    assert (
        ent_reg.async_get_entity_id(
            SCHEDULE_DOMAIN, SCHEDULE_DOMAIN, schedule_unique_id
        )
        is None
    )
    assert ent_reg.async_get_entity_id("switch", DOMAIN, switch_unique_id) is None
    assert sync._storage_collection is not None
    assert not any(
        item_id.startswith(f"{DOMAIN}:") for item_id in sync._storage_collection.data
    )
    assert client.get_schedules.await_count == initial_calls


@pytest.mark.asyncio
async def test_schedule_sync_disable_support_removes_orphaned_switches(
    hass,
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"site_id": RANDOM_SITE_ID},
        options={OPT_SCHEDULE_SYNC_ENABLED: False},
    )
    entry.add_to_hass(hass)
    await async_setup_component(hass, SCHEDULE_DOMAIN, {})

    ent_reg = er.async_get(hass)
    off_peak_id = f"{RANDOM_SITE_ID}:{RANDOM_SERIAL}:slot-off-peak-orphan"
    switch_unique_id = f"{DOMAIN}:{RANDOM_SERIAL}:schedule:{off_peak_id}:enabled"
    ent_reg.async_get_or_create(
        "switch",
        DOMAIN,
        switch_unique_id,
        suggested_object_id="enphase_schedule_off_peak",
    )
    assert ent_reg.async_get_entity_id("switch", DOMAIN, switch_unique_id) is not None

    client = SimpleNamespace()
    client._bearer = lambda: "token"
    client.get_schedules = AsyncMock()
    coord = DummyCoordinator(hass, client, entry, data={})
    sync = ScheduleSync(hass, coord, entry)
    await sync.async_start()
    hass.data.setdefault("enphase_ev_schedule_syncs", []).append(sync)

    assert ent_reg.async_get_entity_id("switch", DOMAIN, switch_unique_id) is None


@pytest.mark.asyncio
async def test_schedule_sync_remove_all_helpers_filters_registry_entries(
    hass, monkeypatch
) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID}, options={})
    entry.add_to_hass(hass)

    class ExplodingCoordinator(SimpleNamespace):
        def __init__(self):
            super().__init__()
            self.serials = {"KNOWN"}

        def iter_serials(self):
            raise RuntimeError("boom")

    coord = ExplodingCoordinator()
    sync = ScheduleSync(hass, coord, entry)
    sync._ensure_storage_collection = AsyncMock(return_value=None)

    ent_reg = er.async_get(hass)
    ent_reg.entities["light.fake"] = SimpleNamespace(
        id="light.fake",
        entity_id="light.fake",
        unique_id="",
        platform=None,
        config_entry_id=entry.entry_id,
        domain=None,
        device_id=None,
        area_id=None,
        labels=set(),
        disabled_by=None,
    )
    ent_reg.entities["switch.other_platform"] = SimpleNamespace(
        id="switch.other_platform",
        entity_id="switch.other_platform",
        unique_id="ignored",
        platform="other",
        config_entry_id=entry.entry_id,
        domain="switch",
        device_id=None,
        area_id=None,
        labels=set(),
        disabled_by=None,
    )
    ent_reg.entities["switch.bad_unique"] = SimpleNamespace(
        id="switch.bad_unique",
        entity_id="switch.bad_unique",
        unique_id="bad",
        platform=DOMAIN,
        config_entry_id=entry.entry_id,
        domain="switch",
        device_id=None,
        area_id=None,
        labels=set(),
        disabled_by=None,
    )
    ent_reg.entities["switch.mismatch_entry"] = SimpleNamespace(
        id="switch.mismatch_entry",
        entity_id="switch.mismatch_entry",
        unique_id=f"{DOMAIN}:KNOWN:schedule:slot-1:enabled",
        platform=DOMAIN,
        config_entry_id="other",
        domain="switch",
        device_id=None,
        area_id=None,
        labels=set(),
        disabled_by=None,
    )
    ent_reg.entities["switch.parse_fail"] = SimpleNamespace(
        id="switch.parse_fail",
        entity_id="switch.parse_fail",
        unique_id=f"{DOMAIN}::schedule::enabled",
        platform=DOMAIN,
        config_entry_id=entry.entry_id,
        domain="switch",
        device_id=None,
        area_id=None,
        labels=set(),
        disabled_by=None,
    )
    ent_reg.entities["switch.unknown_serial"] = SimpleNamespace(
        id="switch.unknown_serial",
        entity_id="switch.unknown_serial",
        unique_id=f"{DOMAIN}:UNKNOWN:schedule:slot-1:enabled",
        platform=DOMAIN,
        config_entry_id=entry.entry_id,
        domain="switch",
        device_id=None,
        area_id=None,
        labels=set(),
        disabled_by=None,
    )
    ent_reg.entities["schedule.bad_unique"] = SimpleNamespace(
        id="schedule.bad_unique",
        entity_id="schedule.bad_unique",
        unique_id="legacy_schedule_helper",
        platform=SCHEDULE_DOMAIN,
        config_entry_id=entry.entry_id,
        domain=SCHEDULE_DOMAIN,
        device_id=None,
        area_id=None,
        labels=set(),
        disabled_by=None,
    )
    ent_reg.entities["schedule.mismatch_entry"] = SimpleNamespace(
        id="schedule.mismatch_entry",
        entity_id="schedule.mismatch_entry",
        unique_id=f"{DOMAIN}:KNOWN:schedule:slot-legacy",
        platform=SCHEDULE_DOMAIN,
        config_entry_id="other",
        domain=SCHEDULE_DOMAIN,
        device_id=None,
        area_id=None,
        labels=set(),
        disabled_by=None,
    )

    await sync._remove_all_helpers()


@pytest.mark.asyncio
async def test_schedule_sync_remove_helpers_uses_registry_fallback(hass) -> None:
    slot_id = f"{RANDOM_SITE_ID}:{RANDOM_SERIAL}:slot-fallback"
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [],
    }
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID}, options={})
    sync, _client = await _setup_sync(hass, entry, payload)

    ent_reg = er.async_get(hass)
    unique_id = f"{DOMAIN}:{RANDOM_SERIAL}:schedule:{slot_id}"
    ent_reg.async_get_or_create(
        SCHEDULE_DOMAIN,
        SCHEDULE_DOMAIN,
        unique_id,
        config_entry=entry,
        suggested_object_id="enphase_schedule_cleanup",
    )

    collection = sync._storage_collection
    collection.data[123] = {"name": "bad"}
    collection.data["other:slot"] = {"name": "bad"}

    await sync._remove_all_helpers()

    assert (
        ent_reg.async_get_entity_id(SCHEDULE_DOMAIN, SCHEDULE_DOMAIN, unique_id) is None
    )
    assert 123 in collection.data
    assert "other:slot" in collection.data


@pytest.mark.asyncio
async def test_schedule_sync_missing_bearer_skips_refresh(hass) -> None:
    slot_id = f"{RANDOM_SITE_ID}:{RANDOM_SERIAL}:slot-8"
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [_slot(slot_id)],
    }
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID}, options={})
    entry.add_to_hass(hass)
    await async_setup_component(hass, SCHEDULE_DOMAIN, {})
    client = SimpleNamespace()
    client._bearer = lambda: None
    client.get_schedules = AsyncMock(return_value=payload)
    client.patch_schedule = AsyncMock()
    coord = DummyCoordinator(hass, client, entry, data={})
    sync = ScheduleSync(hass, coord, entry)
    await sync.async_start()
    hass.data.setdefault("enphase_ev_schedule_syncs", []).append(sync)

    client.get_schedules.assert_not_awaited()


@pytest.mark.asyncio
async def test_schedule_sync_missing_bearer_sets_status(hass) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"site_id": RANDOM_SITE_ID},
        options={OPT_SCHEDULE_SYNC_ENABLED: True},
    )
    entry.add_to_hass(hass)
    await async_setup_component(hass, SCHEDULE_DOMAIN, {})
    client = SimpleNamespace()
    client.get_schedules = AsyncMock()
    coord = DummyCoordinator(hass, client, entry, data={})
    sync = ScheduleSync(hass, coord, entry)

    await sync.async_refresh(reason="manual")

    assert sync._last_status == "missing_bearer"
    client.get_schedules.assert_not_awaited()


@pytest.mark.asyncio
async def test_schedule_sync_bearer_exception_skips_refresh(hass) -> None:
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [],
    }
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID}, options={})
    entry.add_to_hass(hass)
    await async_setup_component(hass, SCHEDULE_DOMAIN, {})
    client = SimpleNamespace()

    def _raise():
        raise RuntimeError("boom")

    client._bearer = _raise
    client.get_schedules = AsyncMock(return_value=payload)
    client.patch_schedule = AsyncMock()
    coord = DummyCoordinator(hass, client, entry, data={})
    sync = ScheduleSync(hass, coord, entry)
    await sync.async_start()
    hass.data.setdefault("enphase_ev_schedule_syncs", []).append(sync)

    client.get_schedules.assert_not_awaited()


@pytest.mark.asyncio
async def test_schedule_sync_callbacks_trigger_refresh(hass) -> None:
    slot_id = f"{RANDOM_SITE_ID}:{RANDOM_SERIAL}:slot-9"
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [_slot(slot_id)],
    }
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID}, options={})
    sync, _client = await _setup_sync(hass, entry, payload)
    sync.async_refresh = AsyncMock()

    sync._handle_interval()
    await hass.async_block_till_done()
    assert sync.async_refresh.await_count >= 1

    sync._last_refresh_check = None
    await sync._refresh_if_stale()
    assert sync.async_refresh.await_count >= 2

    sync._last_refresh_check = dt_util.utcnow() - timedelta(minutes=10)
    sync._handle_coordinator_update()
    await hass.async_block_till_done()
    assert sync.async_refresh.await_count >= 3


@pytest.mark.asyncio
async def test_schedule_sync_fresh_coordinator_update_does_not_create_task(
    hass, monkeypatch
) -> None:
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [],
    }
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID}, options={})
    sync, _client = await _setup_sync(hass, entry, payload)
    create_task = MagicMock()
    monkeypatch.setattr(hass, "async_create_task", create_task)
    sync._last_refresh_check = dt_util.utcnow()

    sync._handle_coordinator_update()

    create_task.assert_not_called()


@pytest.mark.asyncio
async def test_schedule_sync_callbacks_fall_back_for_legacy_create_task(
    hass, monkeypatch
) -> None:
    slot_id = f"{RANDOM_SITE_ID}:{RANDOM_SERIAL}:slot-9"
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [_slot(slot_id)],
    }
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID}, options={})
    sync, _client = await _setup_sync(hass, entry, payload)
    sync.async_refresh = AsyncMock()

    tasks: list[asyncio.Task] = []
    callbacks: list[callable] = []

    def _legacy_create_task(coro, *, name=None):
        if name is not None:
            raise TypeError("legacy")
        task = asyncio.create_task(coro)
        tasks.append(task)
        return task

    def _fake_call_later(_hass, _delay, action):
        callbacks.append(action)
        return lambda: None

    monkeypatch.setattr(hass, "async_create_task", _legacy_create_task)
    monkeypatch.setattr(schedule_sync_mod, "async_call_later", _fake_call_later)
    sync._handle_interval()
    sync._last_refresh_check = dt_util.utcnow() - timedelta(minutes=10)
    sync._handle_coordinator_update()
    sync._schedule_post_patch_refresh(RANDOM_SERIAL)
    callbacks[0](None)
    await asyncio.gather(*tasks)

    assert sync.async_refresh.await_count == 3


@pytest.mark.asyncio
async def test_schedule_sync_replace_slots_updates_cache_and_meta(hass) -> None:
    slot_id = f"{RANDOM_SITE_ID}:{RANDOM_SERIAL}:slot-11c"
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [_slot(slot_id, startTime="08:00", endTime="09:00")],
    }
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID}, options={})
    sync, client = await _setup_sync(hass, entry, payload)
    sync._schedule_post_patch_refresh = MagicMock()

    client.patch_schedules = AsyncMock(
        return_value={
            "meta": {"serverTimeStamp": "2025-01-02T00:00:00.000+00:00"},
            "data": {
                "config": {"isOffPeakEligible": False},
                "slots": [_slot(slot_id, startTime="10:00", endTime="11:30")],
            },
        }
    )

    await sync.async_replace_slots(
        RANDOM_SERIAL, [_slot(slot_id, startTime="10:00", endTime="11:30")]
    )

    assert sync._meta_cache[RANDOM_SERIAL] == "2025-01-02T00:00:00.000+00:00"
    assert sync._config_cache[RANDOM_SERIAL] == {"isOffPeakEligible": False}
    assert sync._slot_cache[RANDOM_SERIAL][slot_id]["startTime"] == "10:00"
    sync._schedule_post_patch_refresh.assert_called_once_with(RANDOM_SERIAL)


@pytest.mark.asyncio
async def test_schedule_sync_upsert_delete_and_default_timestamp(hass) -> None:
    slot_id = f"{RANDOM_SITE_ID}:{RANDOM_SERIAL}:slot-11d"
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [_slot(slot_id, startTime="08:00", endTime="09:00")],
    }
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID}, options={})
    sync, client = await _setup_sync(hass, entry, payload)

    timestamp = sync._default_server_timestamp()
    assert "." in timestamp

    sync._patch_slot = AsyncMock(return_value=True)
    client.create_schedule = AsyncMock(
        return_value={
            "meta": {"serverTimeStamp": "2025-01-03T00:00:00.000+00:00"},
            "data": "new-slot",
        }
    )
    client.delete_schedule = AsyncMock(
        return_value={"meta": {"serverTimeStamp": "2025-01-04T00:00:00.000+00:00"}}
    )

    existing_slot = _slot(slot_id, startTime="09:00", endTime="10:00")
    assert await sync.async_upsert_slot(RANDOM_SERIAL, existing_slot) is True
    sync._patch_slot.assert_awaited_once_with(RANDOM_SERIAL, slot_id, existing_slot)

    new_slot = _slot("new-slot", startTime="11:00", endTime="12:00")
    assert await sync.async_upsert_slot(RANDOM_SERIAL, new_slot) is True
    client.create_schedule.assert_awaited_once()
    create_args = client.create_schedule.await_args
    assert create_args.args[0] == RANDOM_SERIAL
    assert create_args.args[1]["id"] == "new-slot"
    assert sync._slot_cache[RANDOM_SERIAL]["new-slot"]["startTime"] == "11:00"

    client.delete_schedule.reset_mock()
    await sync.async_delete_slot(RANDOM_SERIAL, "missing")
    client.delete_schedule.assert_not_awaited()

    await sync.async_delete_slot(RANDOM_SERIAL, slot_id)
    client.delete_schedule.assert_awaited_once_with(RANDOM_SERIAL, slot_id)
    assert slot_id not in sync._slot_cache[RANDOM_SERIAL]


@pytest.mark.asyncio
async def test_schedule_sync_delete_slot_skips_when_scheduler_backoff(hass) -> None:
    slot_id = f"{RANDOM_SITE_ID}:{RANDOM_SERIAL}:slot-delete-backoff"
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [_slot(slot_id)],
    }
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID}, options={})
    sync, client = await _setup_sync(hass, entry, payload)
    coord = sync._coordinator
    coord._scheduler_backoff_active = lambda: True  # noqa: SLF001
    coord.scheduler_last_error = "scheduler down"
    client.delete_schedule = AsyncMock()

    await sync.async_delete_slot(RANDOM_SERIAL, slot_id)

    assert sync._last_status == "scheduler_unavailable"
    assert sync._last_error == "scheduler down"
    client.delete_schedule.assert_not_awaited()
    assert slot_id in sync._slot_cache[RANDOM_SERIAL]


@pytest.mark.asyncio
async def test_schedule_sync_delete_slot_handles_scheduler_unavailable(hass) -> None:
    slot_id = f"{RANDOM_SITE_ID}:{RANDOM_SERIAL}:slot-delete-unavailable"
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [_slot(slot_id)],
    }
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID}, options={})
    sync, client = await _setup_sync(hass, entry, payload)
    coord = sync._coordinator
    coord._note_scheduler_unavailable = MagicMock()  # noqa: SLF001
    client.delete_schedule = AsyncMock(side_effect=SchedulerUnavailable("down"))

    await sync.async_delete_slot(RANDOM_SERIAL, slot_id)

    assert sync._last_status == "scheduler_unavailable"
    assert sync._last_error == "down"
    assert slot_id in sync._slot_cache[RANDOM_SERIAL]
    coord._note_scheduler_unavailable.assert_called_once()  # noqa: SLF001


@pytest.mark.asyncio
async def test_schedule_sync_delete_slot_ignores_generic_delete_error(hass) -> None:
    slot_id = f"{RANDOM_SITE_ID}:{RANDOM_SERIAL}:slot-delete-error"
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [_slot(slot_id)],
    }
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID}, options={})
    sync, client = await _setup_sync(hass, entry, payload)
    client.delete_schedule = AsyncMock(side_effect=RuntimeError("boom"))

    await sync.async_delete_slot(RANDOM_SERIAL, slot_id)

    assert slot_id in sync._slot_cache[RANDOM_SERIAL]


@pytest.mark.asyncio
async def test_schedule_sync_delete_slot_uses_nested_response_metadata(hass) -> None:
    slot_id = f"{RANDOM_SITE_ID}:{RANDOM_SERIAL}:slot-delete-meta"
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [_slot(slot_id)],
    }
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID}, options={})
    sync, client = await _setup_sync(hass, entry, payload)
    coord = sync._coordinator
    coord._mark_scheduler_available = MagicMock()  # noqa: SLF001
    client.delete_schedule = AsyncMock(
        return_value={
            "data": {"meta": {"serverTimeStamp": "2025-01-06T00:00:00.000+00:00"}}
        }
    )

    await sync.async_delete_slot(RANDOM_SERIAL, slot_id)

    assert sync._meta_cache[RANDOM_SERIAL] == "2025-01-06T00:00:00.000+00:00"
    assert slot_id not in sync._slot_cache[RANDOM_SERIAL]
    coord._mark_scheduler_available.assert_called_once()  # noqa: SLF001


@pytest.mark.asyncio
async def test_schedule_sync_upsert_returns_false_when_create_rejected(hass) -> None:
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [],
    }
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"site_id": RANDOM_SITE_ID},
        options={OPT_SCHEDULE_SYNC_ENABLED: True},
    )
    sync, client = await _setup_sync(hass, entry, payload)
    client.create_schedule = AsyncMock(side_effect=RuntimeError("boom"))

    assert await sync.async_upsert_slot(RANDOM_SERIAL, _slot("new-slot")) is False
    assert sync._last_status == "create_failed"
    assert sync._last_error == "boom"


@pytest.mark.asyncio
async def test_schedule_sync_create_slot_skips_when_scheduler_backoff(hass) -> None:
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [],
    }
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID}, options={})
    sync, client = await _setup_sync(hass, entry, payload)
    coord = sync._coordinator
    coord._scheduler_backoff_active = lambda: True  # noqa: SLF001
    coord.scheduler_last_error = "scheduler down"
    client.create_schedule = AsyncMock()

    assert await sync._create_slot(RANDOM_SERIAL, _slot("new-slot")) is False
    assert sync._last_status == "scheduler_unavailable"
    assert sync._last_error == "scheduler down"
    client.create_schedule.assert_not_awaited()


@pytest.mark.asyncio
async def test_schedule_sync_create_slot_handles_scheduler_unavailable(hass) -> None:
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [],
    }
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID}, options={})
    sync, client = await _setup_sync(hass, entry, payload)
    coord = sync._coordinator
    coord._note_scheduler_unavailable = MagicMock()  # noqa: SLF001
    client.create_schedule = AsyncMock(side_effect=SchedulerUnavailable("down"))

    assert await sync._create_slot(RANDOM_SERIAL, _slot("new-slot")) is False
    assert sync._last_status == "scheduler_unavailable"
    assert sync._last_error == "down"
    coord._note_scheduler_unavailable.assert_called_once()  # noqa: SLF001


@pytest.mark.asyncio
async def test_schedule_sync_create_slot_uses_nested_response_metadata(hass) -> None:
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [],
    }
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID}, options={})
    sync, client = await _setup_sync(hass, entry, payload)
    coord = sync._coordinator
    coord._mark_scheduler_available = MagicMock()  # noqa: SLF001
    client.create_schedule = AsyncMock(
        return_value={
            "data": {
                "id": "nested-slot",
                "meta": {"serverTimeStamp": "2025-01-05T00:00:00.000+00:00"},
            }
        }
    )

    assert await sync._create_slot(RANDOM_SERIAL, _slot("ignored-slot")) is True
    assert sync._meta_cache[RANDOM_SERIAL] == "2025-01-05T00:00:00.000+00:00"
    assert "nested-slot" in sync._slot_cache[RANDOM_SERIAL]
    coord._mark_scheduler_available.assert_called_once()  # noqa: SLF001


def test_schedule_sync_parse_slot_id_invalid() -> None:
    assert ScheduleSync._parse_slot_id("bad") == (None, None)
    assert ScheduleSync._parse_slot_id(f"{DOMAIN}:serial:slot") == (None, None)


@pytest.mark.asyncio
async def test_schedule_sync_set_slot_enabled_updates_cache(hass) -> None:
    slot_id = f"{RANDOM_SITE_ID}:{RANDOM_SERIAL}:slot-enable"
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [_slot(slot_id, enabled=True)],
    }
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID}, options={})
    sync, client = await _setup_sync(hass, entry, payload)
    client.patch_schedule_states = AsyncMock(
        return_value={"meta": {"serverTimeStamp": "2025-02-02T00:00:00.000+00:00"}}
    )

    await sync.async_set_slot_enabled(RANDOM_SERIAL, slot_id, False)

    call = client.patch_schedule_states.await_args
    assert call.args[0] == RANDOM_SERIAL
    assert call.kwargs["slot_states"] == {slot_id: False}
    assert sync.get_slot(RANDOM_SERIAL, slot_id)["enabled"] is False


@pytest.mark.asyncio
async def test_schedule_sync_set_slot_enabled_refreshes_without_slots(hass) -> None:
    slot_id = f"{RANDOM_SITE_ID}:{RANDOM_SERIAL}:slot-refresh"
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [_slot(slot_id, enabled=True)],
    }
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID}, options={})
    sync, client = await _setup_sync(hass, entry, payload)
    client.patch_schedule_states = AsyncMock(
        return_value={"meta": {"serverTimeStamp": "2025-02-02T00:00:00.000+00:00"}}
    )
    sync._schedule_post_patch_refresh = MagicMock()

    await sync.async_set_slot_enabled(RANDOM_SERIAL, slot_id, False)

    sync._schedule_post_patch_refresh.assert_called_once_with(RANDOM_SERIAL)


@pytest.mark.asyncio
async def test_schedule_sync_set_slot_enabled_uses_response_slots(hass) -> None:
    slot_id = f"{RANDOM_SITE_ID}:{RANDOM_SERIAL}:slot-response-1"
    slot_id_two = f"{RANDOM_SITE_ID}:{RANDOM_SERIAL}:slot-response-2"
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [_slot(slot_id, enabled=True), _slot(slot_id_two, enabled=False)],
    }
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID}, options={})
    sync, client = await _setup_sync(hass, entry, payload)
    response_slots = [
        _slot(slot_id, enabled=False),
        _slot(slot_id_two, enabled=True),
    ]
    client.patch_schedule_states = AsyncMock(
        return_value={
            "meta": {"serverTimeStamp": "2025-02-02T00:00:00.000+00:00"},
            "data": response_slots,
        }
    )
    sync._schedule_post_patch_refresh = MagicMock()

    await sync.async_set_slot_enabled(RANDOM_SERIAL, slot_id, False)

    assert sync.get_slot(RANDOM_SERIAL, slot_id)["enabled"] is False
    assert sync.get_slot(RANDOM_SERIAL, slot_id_two)["enabled"] is True
    sync._schedule_post_patch_refresh.assert_not_called()


@pytest.mark.asyncio
async def test_schedule_sync_set_slot_enabled_empty_state_map(hass) -> None:
    slot_id = f"{RANDOM_SITE_ID}:{RANDOM_SERIAL}:slot-empty-map"
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [_slot(slot_id, enabled=True)],
    }
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID}, options={})
    sync, client = await _setup_sync(hass, entry, payload)

    class EmptyItems(dict):
        def __init__(self, slot):
            super().__init__()
            self._slot = slot

        def get(self, key, default=None):
            if key == slot_id:
                return self._slot
            return super().get(key, default)

        def items(self):
            return []

    sync._slot_cache = {RANDOM_SERIAL: EmptyItems(_slot(slot_id, enabled=True))}
    client.patch_schedule_states = AsyncMock()

    await sync.async_set_slot_enabled(RANDOM_SERIAL, slot_id, False)

    client.patch_schedule_states.assert_not_awaited()


@pytest.mark.asyncio
async def test_schedule_sync_set_slot_enabled_patch_raises(hass) -> None:
    slot_id = f"{RANDOM_SITE_ID}:{RANDOM_SERIAL}:slot-raise"
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [_slot(slot_id, enabled=True)],
    }
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID}, options={})
    sync, client = await _setup_sync(hass, entry, payload)
    client.patch_schedule_states = AsyncMock(side_effect=RuntimeError("boom"))

    await sync.async_set_slot_enabled(RANDOM_SERIAL, slot_id, False)

    assert sync.get_slot(RANDOM_SERIAL, slot_id)["enabled"] is True


@pytest.mark.asyncio
async def test_schedule_sync_set_slot_enabled_updates_from_dict_response(
    hass,
) -> None:
    slot_id = f"{RANDOM_SITE_ID}:{RANDOM_SERIAL}:slot-dict-1"
    slot_id_two = f"{RANDOM_SITE_ID}:{RANDOM_SERIAL}:slot-dict-2"
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [_slot(slot_id, enabled=True), _slot(slot_id_two, enabled=False)],
    }
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID}, options={})
    sync, client = await _setup_sync(hass, entry, payload)
    response_slots = [
        _slot(slot_id, enabled=False),
        _slot(slot_id_two, enabled=True),
    ]
    client.patch_schedule_states = AsyncMock(
        return_value={
            "meta": {"serverTimeStamp": "2025-02-02T00:00:00.000+00:00"},
            "data": {"config": {"isOffPeakEligible": False}, "slots": response_slots},
        }
    )
    sync._schedule_post_patch_refresh = MagicMock()

    await sync.async_set_slot_enabled(RANDOM_SERIAL, slot_id, False)

    assert sync.get_slot(RANDOM_SERIAL, slot_id)["enabled"] is False
    assert sync.get_slot(RANDOM_SERIAL, slot_id_two)["enabled"] is True
    assert sync._config_cache[RANDOM_SERIAL]["isOffPeakEligible"] is False
    sync._schedule_post_patch_refresh.assert_not_called()


@pytest.mark.asyncio
async def test_schedule_sync_set_slot_enabled_updates_from_list_response(
    hass,
) -> None:
    slot_id = f"{RANDOM_SITE_ID}:{RANDOM_SERIAL}:slot-list-1"
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [_slot(slot_id, enabled=True)],
    }
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID}, options={})
    sync, client = await _setup_sync(hass, entry, payload)
    client.patch_schedule_states = AsyncMock(
        return_value={
            "data": [
                _slot(slot_id, enabled=False),
            ]
        }
    )
    sync._schedule_post_patch_refresh = MagicMock()

    await sync.async_set_slot_enabled(RANDOM_SERIAL, slot_id, False)

    assert sync.get_slot(RANDOM_SERIAL, slot_id)["enabled"] is False
    sync._schedule_post_patch_refresh.assert_not_called()


@pytest.mark.asyncio
async def test_schedule_sync_set_slot_enabled_disabled_noop(hass) -> None:
    slot_id = f"{RANDOM_SITE_ID}:{RANDOM_SERIAL}:slot-disabled"
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"site_id": RANDOM_SITE_ID},
        options={OPT_SCHEDULE_SYNC_ENABLED: False},
    )
    client = SimpleNamespace()
    client.patch_schedule_states = AsyncMock()
    coord = DummyCoordinator(hass, client, entry, data={})
    sync = ScheduleSync(hass, coord, entry)
    sync._slot_cache = {RANDOM_SERIAL: {slot_id: _slot(slot_id)}}

    await sync.async_set_slot_enabled(RANDOM_SERIAL, slot_id, False)

    client.patch_schedule_states.assert_not_awaited()


@pytest.mark.asyncio
async def test_schedule_sync_set_slot_enabled_allows_off_peak(hass) -> None:
    slot_id = f"{RANDOM_SITE_ID}:{RANDOM_SERIAL}:slot-off-peak"
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [
            _slot(
                slot_id,
                scheduleType="OFF_PEAK",
                startTime=None,
                endTime=None,
                enabled=False,
            )
        ],
    }
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID}, options={})
    sync, client = await _setup_sync(hass, entry, payload)
    client.patch_schedule_states = AsyncMock()

    await sync.async_set_slot_enabled(RANDOM_SERIAL, slot_id, True)
    await sync.async_set_slot_enabled(RANDOM_SERIAL, "missing", True)

    assert client.patch_schedule_states.await_count == 1
    assert client.patch_schedule_states.await_args.kwargs["slot_states"] == {
        slot_id: True
    }


@pytest.mark.asyncio
async def test_schedule_sync_set_slot_enabled_off_peak_ineligible_skips_patch(
    hass,
) -> None:
    slot_id = f"{RANDOM_SITE_ID}:{RANDOM_SERIAL}:slot-off-peak"
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {"isOffPeakEligible": False},
        "slots": [
            _slot(
                slot_id,
                scheduleType="OFF_PEAK",
                startTime=None,
                endTime=None,
                enabled=False,
            )
        ],
    }
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID}, options={})
    sync, client = await _setup_sync(hass, entry, payload)
    client.patch_schedule_states = AsyncMock()

    await sync.async_set_slot_enabled(RANDOM_SERIAL, slot_id, True)

    client.patch_schedule_states.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "other, expected", [(True, True), ("false", False), ("0", False)]
)
async def test_schedule_sync_set_slot_enabled_sends_state_map(
    hass, other, expected
) -> None:
    slot_id = f"{RANDOM_SITE_ID}:{RANDOM_SERIAL}:slot-state-1"
    slot_id_two = f"{RANDOM_SITE_ID}:{RANDOM_SERIAL}:slot-state-2"
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {"isOffPeakEligible": True},
        "slots": [
            _slot(slot_id, enabled=other),
            _slot(slot_id_two, enabled=False),
        ],
    }
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID}, options={})
    sync, client = await _setup_sync(hass, entry, payload)
    assert sync.get_slot(RANDOM_SERIAL, slot_id)["enabled"] is expected
    client.patch_schedule_states = AsyncMock()

    await sync.async_set_slot_enabled(RANDOM_SERIAL, slot_id_two, True)

    assert client.patch_schedule_states.await_args.kwargs["slot_states"] == {
        slot_id: expected,
        slot_id_two: True,
    }
    assert sync.get_slot(RANDOM_SERIAL, slot_id)["enabled"] is expected
    assert sync.get_slot(RANDOM_SERIAL, slot_id_two)["enabled"] is True


async def test_empty_schedule_refresh_keeps_existing_slots(hass):
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID}, options={})
    sync, client = await _setup_sync(hass, entry, {"slots": [_slot("existing")]})
    client.get_schedules.reset_mock()
    await sync.async_refresh(serials=[])
    client.get_schedules.assert_not_awaited()
    assert sync.get_slot(RANDOM_SERIAL, "existing") is not None


@pytest.mark.asyncio
async def test_schedule_sync_missing_storage_handler_returns_none(hass) -> None:
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [],
    }
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID}, options={})
    sync, _client = await _setup_sync(hass, entry, payload)

    handlers = hass.data.get(websocket_api.DOMAIN, {})
    handlers.pop(f"{SCHEDULE_DOMAIN}/create", None)
    sync._storage_collection = None
    assert await sync._ensure_storage_collection() is None


def test_schedule_sync_iter_slots(hass) -> None:
    sync = ScheduleSync(hass, SimpleNamespace(), None)
    sync._slot_cache = {"SN1": {"slot-1": {"id": "slot-1"}}}

    assert list(sync.iter_slots()) == [("SN1", "slot-1", {"id": "slot-1"})]


def test_schedule_sync_off_peak_eligible_defaults_true(hass) -> None:
    sync = ScheduleSync(hass, SimpleNamespace(), None)
    sync._config_cache["SN1"] = "bad"

    assert sync.is_off_peak_eligible("SN1") is True


@pytest.mark.asyncio
async def test_schedule_sync_sanitizes_schedule_storage_times(
    hass, enphase_schedule_storage_path
) -> None:
    raw = {
        "version": 1,
        "key": "schedule",
        "data": {
            "items": [
                {
                    "id": "schedule-test",
                    CONF_THURSDAY: [
                        {
                            CONF_FROM: "18:00:00.123456",
                            CONF_TO: "23:59:59.999999",
                        }
                    ],
                }
            ]
        },
    }
    enphase_schedule_storage_path.write_text(json.dumps(raw), encoding="utf-8")

    sync = ScheduleSync(hass, SimpleNamespace(), None)
    assert await sync._sanitize_schedule_storage() is True

    updated = json.loads(enphase_schedule_storage_path.read_text(encoding="utf-8"))
    entry = updated["data"]["items"][0][CONF_THURSDAY][0]
    assert entry[CONF_FROM] == "18:00:00"
    assert entry[CONF_TO] == "23:59:59"


@pytest.mark.asyncio
async def test_schedule_sync_sanitize_storage_missing_file(
    hass, enphase_schedule_storage_path
) -> None:
    assert not enphase_schedule_storage_path.exists()
    sync = ScheduleSync(hass, SimpleNamespace(), None)
    assert await sync._sanitize_schedule_storage() is False


@pytest.mark.asyncio
async def test_schedule_sync_sanitize_storage_load_error(
    hass, enphase_schedule_storage_path
) -> None:
    enphase_schedule_storage_path.mkdir(parents=True, exist_ok=True)

    sync = ScheduleSync(hass, SimpleNamespace(), None)
    assert await sync._sanitize_schedule_storage() is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "data",
    [
        pytest.param("bad", id="data-not-dict"),
        pytest.param({"items": "bad"}, id="items-not-list"),
    ],
)
async def test_schedule_sync_sanitize_storage_invalid_structure(
    hass, enphase_schedule_storage_path, data
) -> None:
    enphase_schedule_storage_path.write_text(
        json.dumps({"data": data}), encoding="utf-8"
    )

    sync = ScheduleSync(hass, SimpleNamespace(), None)
    assert await sync._sanitize_schedule_storage() is False


@pytest.mark.asyncio
async def test_schedule_sync_sanitize_storage_skips_invalid_items(
    hass, enphase_schedule_storage_path
) -> None:
    raw = {
        "data": {
            "items": [
                "bad-item",
                {
                    CONF_THURSDAY: [
                        "bad-entry",
                        {CONF_FROM: "bad.123456", CONF_TO: "bad.123456"},
                    ]
                },
            ]
        }
    }
    enphase_schedule_storage_path.write_text(json.dumps(raw), encoding="utf-8")

    sync = ScheduleSync(hass, SimpleNamespace(), None)
    assert await sync._sanitize_schedule_storage() is False


@pytest.mark.asyncio
async def test_schedule_sync_sanitize_storage_save_error(
    hass, enphase_schedule_storage_path, monkeypatch
) -> None:
    raw = {
        "data": {
            "items": [
                {CONF_THURSDAY: [{CONF_FROM: "18:00:00.123456", CONF_TO: "19:00:00"}]}
            ]
        }
    }
    enphase_schedule_storage_path.write_text(json.dumps(raw), encoding="utf-8")

    def _raise(*_args, **_kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(schedule_sync_mod.json, "dump", _raise)
    sync = ScheduleSync(hass, SimpleNamespace(), None)

    assert await sync._sanitize_schedule_storage() is False


@pytest.mark.asyncio
async def test_schedule_sync_async_stop_clears_handlers(hass) -> None:
    slot_id = f"{RANDOM_SITE_ID}:{RANDOM_SERIAL}:slot-14"
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [_slot(slot_id)],
    }
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID}, options={})
    sync, _client = await _setup_sync(hass, entry, payload)

    await sync.async_stop()
    assert sync._unsub_interval is None
    assert sync._unsub_coordinator is None


@pytest.mark.asyncio
async def test_schedule_sync_async_stop_clears_interval_and_coordinator_handlers(
    hass,
) -> None:
    sync = ScheduleSync(hass, SimpleNamespace(), None)
    called: list[str] = []
    sync._unsub_interval = lambda *_args: called.append("interval")
    sync._unsub_coordinator = lambda: called.append("coord")
    sync._pending_patch_refresh.add(RANDOM_SERIAL)
    sync._pending_patch_refresh_cancels[RANDOM_SERIAL] = lambda: called.append(
        "patch"
    )  # noqa: SLF001

    await sync.async_stop()

    assert called == ["interval", "coord", "patch"]
    assert sync._pending_patch_refresh == set()
    assert sync._pending_patch_refresh_cancels == {}  # noqa: SLF001
    assert sync._pending_patch_refresh_tasks == {}  # noqa: SLF001


@pytest.mark.asyncio
async def test_schedule_sync_stop_cancels_fired_post_patch_refresh(
    hass, monkeypatch
) -> None:
    sync = ScheduleSync(hass, SimpleNamespace(), None)
    callbacks: list[callable] = []
    started = asyncio.Event()
    cancelled = asyncio.Event()

    def _fake_call_later(_hass, _delay, action):
        callbacks.append(action)
        return lambda: None

    async def _refresh(*, reason, serials) -> None:
        assert reason == "patch"
        assert serials == [RANDOM_SERIAL]
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(schedule_sync_mod, "async_call_later", _fake_call_later)
    sync.async_refresh = _refresh

    sync._schedule_post_patch_refresh(RANDOM_SERIAL)
    callbacks[0](None)
    task = sync._pending_patch_refresh_tasks[RANDOM_SERIAL]  # noqa: SLF001
    await started.wait()

    await sync.async_stop()

    assert cancelled.is_set()
    assert task.cancelled()
    assert sync._pending_patch_refresh == set()
    assert sync._pending_patch_refresh_cancels == {}  # noqa: SLF001
    assert sync._pending_patch_refresh_tasks == {}  # noqa: SLF001


@pytest.mark.asyncio
async def test_schedule_sync_stop_cancels_all_regular_refresh_tasks(hass) -> None:
    sync = ScheduleSync(hass, SimpleNamespace(), None)
    interval_started = asyncio.Event()
    coordinator_started = asyncio.Event()

    async def _interval_refresh(*, reason, serials=None) -> None:  # noqa: ARG001
        assert reason == "interval"
        interval_started.set()
        await asyncio.Event().wait()

    async def _coordinator_refresh() -> None:
        coordinator_started.set()
        await asyncio.Event().wait()

    sync.async_refresh = _interval_refresh
    sync._refresh_if_stale = _coordinator_refresh
    sync._handle_interval()
    sync._handle_coordinator_update()
    await interval_started.wait()
    await coordinator_started.wait()
    tasks = tuple(sync._refresh_tasks)  # noqa: SLF001

    await sync.async_stop()

    assert len(tasks) == 2
    assert all(task.cancelled() for task in tasks)
    assert sync._refresh_tasks == set()  # noqa: SLF001


@pytest.mark.asyncio
async def test_schedule_sync_stop_timeout_is_bounded(hass, monkeypatch, caplog) -> None:
    sync = ScheduleSync(hass, SimpleNamespace(), None)
    task = asyncio.create_task(asyncio.sleep(60))
    sync._refresh_tasks.add(task)  # noqa: SLF001

    async def _pending(tasks, *, timeout):
        assert timeout == schedule_sync_mod.SCHEDULE_SYNC_STOP_TIMEOUT_S
        return set(), set(tasks)

    monkeypatch.setattr(schedule_sync_mod.asyncio, "wait", _pending)
    with caplog.at_level("WARNING"):
        assert not await sync.async_stop()
    assert task in sync._refresh_tasks  # noqa: SLF001
    await asyncio.gather(task, return_exceptions=True)
    assert task not in sync._refresh_tasks  # noqa: SLF001

    assert "Timed out waiting for 1 Enphase schedule task" in caplog.text


def test_schedule_sync_does_not_schedule_after_stop(hass) -> None:
    sync = ScheduleSync(hass, SimpleNamespace(), None)
    sync._stopping = True  # noqa: SLF001
    create_task = MagicMock()
    sync.hass.async_create_task = create_task

    sync._handle_interval()

    create_task.assert_not_called()


@pytest.mark.asyncio
async def test_schedule_sync_start_aborts_if_stop_wins_race(hass) -> None:
    sync = ScheduleSync(hass, SimpleNamespace(), None)
    sync._sync_enabled = lambda: True

    async def _remove_helpers() -> None:
        sync._stopping = True  # noqa: SLF001

    sync._remove_all_helpers = _remove_helpers

    await sync.async_start()

    assert sync._unsub_interval is None
    assert sync._unsub_coordinator is None


def test_schedule_sync_ignores_non_task_factory_result(hass) -> None:
    sync = ScheduleSync(hass, SimpleNamespace(), None)

    def _discard(coro, *, name=None):  # noqa: ARG001
        coro.close()
        return None

    sync.hass.async_create_task = _discard

    sync._handle_interval()

    assert sync._refresh_tasks == set()  # noqa: SLF001


@pytest.mark.asyncio
async def test_schedule_sync_refresh_skips_when_locked(hass) -> None:
    slot_id = f"{RANDOM_SITE_ID}:{RANDOM_SERIAL}:slot-15"
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [_slot(slot_id)],
    }
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID}, options={})
    sync, client = await _setup_sync(hass, entry, payload)

    async with sync._lock:
        await sync.async_refresh(reason="locked")
    assert client.get_schedules.await_count >= 1


@pytest.mark.asyncio
async def test_schedule_sync_patch_slot_missing_timestamp_still_patches(hass) -> None:
    slot_id = f"{RANDOM_SITE_ID}:{RANDOM_SERIAL}:slot-17"
    payload = {
        "meta": None,
        "config": {},
        "slots": [_slot(slot_id)],
    }
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID}, options={})
    sync, client = await _setup_sync(hass, entry, payload)

    slot_patch = _slot(slot_id, startTime="07:00", endTime="08:00")
    await sync._patch_slot(RANDOM_SERIAL, slot_id, slot_patch)

    call = client.patch_schedule.await_args
    assert call.args[0] == RANDOM_SERIAL
    assert call.args[1] == slot_id
    assert call.args[2]["id"] == slot_id


@pytest.mark.asyncio
async def test_schedule_sync_patch_slot_schedules_refresh(hass) -> None:
    slot_id = f"{RANDOM_SITE_ID}:{RANDOM_SERIAL}:slot-17b"
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [_slot(slot_id)],
    }
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID}, options={})
    sync, client = await _setup_sync(hass, entry, payload)
    client.patch_schedule = AsyncMock(return_value={"meta": {"serverTimeStamp": "ts"}})
    sync._schedule_post_patch_refresh = MagicMock()

    slot_patch = _slot(slot_id, startTime="07:00", endTime="08:00")
    await sync._patch_slot(RANDOM_SERIAL, slot_id, slot_patch)

    sync._schedule_post_patch_refresh.assert_called_once_with(RANDOM_SERIAL)


@pytest.mark.asyncio
async def test_schedule_sync_patch_slot_uses_inner_meta(hass) -> None:
    slot_id = f"{RANDOM_SITE_ID}:{RANDOM_SERIAL}:slot-17c"
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [_slot(slot_id)],
    }
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID}, options={})
    sync, client = await _setup_sync(hass, entry, payload)
    client.patch_schedule = AsyncMock(
        return_value={"data": {"meta": {"serverTimeStamp": "inner-ts"}}}
    )
    sync._schedule_post_patch_refresh = MagicMock()

    slot_patch = _slot(slot_id, startTime="07:00", endTime="08:00")
    await sync._patch_slot(RANDOM_SERIAL, slot_id, slot_patch)

    assert sync._meta_cache[RANDOM_SERIAL] == "inner-ts"


@pytest.mark.asyncio
async def test_schedule_sync_patch_slot_missing_id_skips(hass) -> None:
    slot_id = f"{RANDOM_SITE_ID}:{RANDOM_SERIAL}:slot-18"
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [_slot(slot_id)],
    }
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID}, options={})
    sync, client = await _setup_sync(hass, entry, payload)

    await sync._patch_slot(RANDOM_SERIAL, "missing", _slot("missing"))
    client.patch_schedule.assert_not_awaited()


@pytest.mark.asyncio
async def test_schedule_sync_patch_slot_runtime_error_returns(hass) -> None:
    slot_id = f"{RANDOM_SITE_ID}:{RANDOM_SERIAL}:slot-runtime-error"
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [_slot(slot_id)],
    }
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID}, options={})
    sync, client = await _setup_sync(hass, entry, payload)
    original = dict(sync._slot_cache[RANDOM_SERIAL][slot_id])
    client.patch_schedule = AsyncMock(side_effect=RuntimeError("boom"))

    await sync._patch_slot(
        RANDOM_SERIAL, slot_id, _slot(slot_id, startTime="10:00", endTime="11:00")
    )

    assert sync._slot_cache[RANDOM_SERIAL][slot_id] == original


@pytest.mark.asyncio
async def test_schedule_sync_handles_bad_response_and_slots(hass) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"site_id": RANDOM_SITE_ID},
        options={OPT_SCHEDULE_SYNC_ENABLED: True},
    )
    entry.add_to_hass(hass)
    await async_setup_component(hass, SCHEDULE_DOMAIN, {})
    client = SimpleNamespace()
    client._bearer = lambda: "token"
    client.get_schedules = AsyncMock(
        return_value={
            "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
            "config": {},
            "slots": ["bad", {"id": ""}],
        }
    )
    client.patch_schedule = AsyncMock()
    coord = DummyCoordinator(hass, client, entry, data={})
    sync = ScheduleSync(hass, coord, entry)
    await sync.async_start()
    hass.data.setdefault("enphase_ev_schedule_syncs", []).append(sync)

    assert RANDOM_SERIAL not in sync._slot_cache
    client.get_schedules = AsyncMock(return_value="bad")
    await sync.async_refresh(reason="bad")
    assert RANDOM_SERIAL not in sync._slot_cache


@pytest.mark.asyncio
async def test_schedule_sync_async_start_listener_error_sets_none(hass) -> None:
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [],
    }
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"site_id": RANDOM_SITE_ID},
        options={OPT_SCHEDULE_SYNC_ENABLED: False},
    )
    entry.add_to_hass(hass)
    client = SimpleNamespace()
    client._bearer = lambda: "token"
    client.get_schedules = AsyncMock(return_value=payload)
    client.patch_schedule = AsyncMock()

    class BrokenCoordinator(DummyCoordinator):
        def async_add_listener(self, _cb):
            raise RuntimeError("boom")

    coord = BrokenCoordinator(hass, client, entry, data={})
    sync = ScheduleSync(hass, coord, entry)
    await sync.async_start()
    hass.data.setdefault("enphase_ev_schedule_syncs", []).append(sync)

    assert sync._unsub_coordinator is None


@pytest.mark.asyncio
async def test_schedule_sync_sync_serial_and_replace_error_paths(hass) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"site_id": RANDOM_SITE_ID},
        options={OPT_SCHEDULE_SYNC_ENABLED: True},
    )
    entry.add_to_hass(hass)
    await async_setup_component(hass, SCHEDULE_DOMAIN, {})
    client = SimpleNamespace()
    client._bearer = lambda: "token"
    client.get_schedules = AsyncMock(side_effect=RuntimeError("boom"))
    client.patch_schedule = AsyncMock()
    client.patch_schedules = AsyncMock(side_effect=SchedulerUnavailable("down"))
    coord = DummyCoordinator(hass, client, entry, data={RANDOM_SERIAL: {"name": "EV"}})
    sync = ScheduleSync(hass, coord, entry)

    await sync.async_refresh(serials=[RANDOM_SERIAL])
    assert sync._last_error is not None

    client.get_schedules = AsyncMock(
        return_value={"meta": None, "config": "bad", "slots": "bad"}
    )
    await sync.async_refresh(serials=[RANDOM_SERIAL])
    assert sync._config_cache.get(RANDOM_SERIAL) is None
    assert RANDOM_SERIAL not in sync._slot_cache

    assert not await sync.async_replace_slots(RANDOM_SERIAL, [_slot("slot"), "bad"])
    client.patch_schedules.assert_not_awaited()
    client.get_schedules.return_value = {"slots": []}
    await sync.async_replace_slots(RANDOM_SERIAL, [_slot("slot"), "bad"])
    assert sync._last_status == "scheduler_unavailable"

    client.patch_schedules = AsyncMock(side_effect=RuntimeError("boom"))
    await sync.async_replace_slots(RANDOM_SERIAL, [_slot("slot")])


@pytest.mark.asyncio
async def test_schedule_sync_replace_slots_refreshes_timestamp_and_uses_list_data(
    hass,
) -> None:
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [],
    }
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"site_id": RANDOM_SITE_ID},
        options={OPT_SCHEDULE_SYNC_ENABLED: True},
    )
    sync, client = await _setup_sync(hass, entry, payload)

    sync._meta_cache.pop(RANDOM_SERIAL, None)

    client.get_schedules = AsyncMock(
        return_value={"slots": [], "meta": {"serverTimeStamp": "prep-ts"}}
    )
    client.patch_schedules = AsyncMock(
        return_value={
            "data": {
                "meta": {"serverTimeStamp": "inner-ts"},
                "config": {"isOffPeakEligible": True},
            }
        }
    )
    sync._schedule_post_patch_refresh = MagicMock()

    await sync.async_replace_slots(RANDOM_SERIAL, [_slot("slot-list")])
    assert sync._meta_cache[RANDOM_SERIAL] == "inner-ts"
    assert sync._slot_cache[RANDOM_SERIAL]["slot-list"]["id"] == "slot-list"

    client.patch_schedules = AsyncMock(return_value={"data": [_slot("slot-list-two")]})
    await sync.async_replace_slots(RANDOM_SERIAL, [_slot("slot-list-two")])
    assert sync._slot_cache[RANDOM_SERIAL]["slot-list-two"]["id"] == "slot-list-two"


@pytest.mark.asyncio
async def test_schedule_sync_replace_slots_disabled_and_backoff(hass) -> None:
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [],
    }
    disabled_entry = MockConfigEntry(
        domain=DOMAIN,
        data={"site_id": RANDOM_SITE_ID},
        options={OPT_SCHEDULE_SYNC_ENABLED: False},
    )
    sync, client = await _setup_sync(hass, disabled_entry, payload)
    client.patch_schedules = AsyncMock()

    await sync.async_replace_slots(RANDOM_SERIAL, [_slot("disabled")])
    client.patch_schedules.assert_not_awaited()

    enabled_entry = MockConfigEntry(
        domain=DOMAIN,
        data={"site_id": RANDOM_SITE_ID},
        options={OPT_SCHEDULE_SYNC_ENABLED: True},
    )
    sync, client = await _setup_sync(hass, enabled_entry, payload)
    client.patch_schedules = AsyncMock()
    sync._coordinator._scheduler_backoff_active = lambda: True  # noqa: SLF001

    await sync.async_replace_slots(RANDOM_SERIAL, [_slot("backoff")])
    client.patch_schedules.assert_not_awaited()


@pytest.mark.asyncio
async def test_schedule_sync_replace_slots_runtime_error_returns(hass) -> None:
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [_slot("existing-slot")],
    }
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"site_id": RANDOM_SITE_ID},
        options={OPT_SCHEDULE_SYNC_ENABLED: True},
    )
    sync, client = await _setup_sync(hass, entry, payload)
    original = dict(sync._slot_cache[RANDOM_SERIAL])
    client.patch_schedules = AsyncMock(side_effect=RuntimeError("boom"))

    await sync.async_replace_slots(RANDOM_SERIAL, [_slot("replacement-slot")])

    assert sync._slot_cache[RANDOM_SERIAL] == original


@pytest.mark.asyncio
async def test_schedule_sync_sync_serial_exception_sets_error(hass) -> None:
    slot_id = f"{RANDOM_SITE_ID}:{RANDOM_SERIAL}:slot-error"
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [_slot(slot_id)],
    }
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID}, options={})
    sync, client = await _setup_sync(hass, entry, payload)

    client.get_schedules = AsyncMock(side_effect=RuntimeError("boom"))
    await sync.async_refresh(serials=[RANDOM_SERIAL])

    assert sync._last_error == "boom"


def test_schedule_sync_defaults_without_config_entry(hass) -> None:
    sync = ScheduleSync(hass, SimpleNamespace(), None)

    assert sync._sync_enabled() is True


def test_schedule_sync_defaults_to_enabled_when_option_missing(hass) -> None:
    sync = ScheduleSync(hass, SimpleNamespace(), SimpleNamespace(options={}))

    assert sync._sync_enabled() is True


def test_schedule_sync_scheduler_backoff_active_requires_callable(hass) -> None:
    sync = ScheduleSync(hass, SimpleNamespace(scheduler_backoff_active=None), None)
    assert sync._scheduler_backoff_active() is False


def test_schedule_sync_scheduler_backoff_active_handles_error(hass) -> None:
    sync = ScheduleSync(
        hass,
        SimpleNamespace(
            scheduler_backoff_active=lambda: (_ for _ in ()).throw(RuntimeError("boom"))
        ),
        None,
    )
    assert sync._scheduler_backoff_active() is False


def test_schedule_sync_has_scheduler_bearer_handles_has_bearer_error(hass) -> None:
    client = SimpleNamespace(
        has_scheduler_bearer=lambda: (_ for _ in ()).throw(RuntimeError("boom"))
    )
    sync = ScheduleSync(hass, SimpleNamespace(client=client), None)
    assert sync._has_scheduler_bearer() is False


def test_schedule_sync_has_scheduler_bearer_edge_cases(hass) -> None:
    sync_no_client = ScheduleSync(hass, SimpleNamespace(), None)
    assert sync_no_client._has_scheduler_bearer() is False

    control_headers = SimpleNamespace(control_headers=lambda: {"Authorization": "ok"})
    sync_control_headers = ScheduleSync(
        hass, SimpleNamespace(client=control_headers), None
    )
    assert sync_control_headers._has_scheduler_bearer() is True

    async def _control_headers_async():
        return {"Authorization": "ok"}

    control_headers_async = SimpleNamespace(control_headers=_control_headers_async)
    sync_control_headers_async = ScheduleSync(
        hass, SimpleNamespace(client=control_headers_async), None
    )
    assert sync_control_headers_async._has_scheduler_bearer() is False

    def _control_headers_raise():
        raise RuntimeError("boom")

    control_headers_raise = SimpleNamespace(control_headers=_control_headers_raise)
    sync_control_headers_raise = ScheduleSync(
        hass, SimpleNamespace(client=control_headers_raise), None
    )
    assert sync_control_headers_raise._has_scheduler_bearer() is False

    bearer_attr_none = SimpleNamespace(scheduler_bearer=None)
    sync_bearer_attr_none = ScheduleSync(
        hass, SimpleNamespace(client=bearer_attr_none), None
    )
    assert sync_bearer_attr_none._has_scheduler_bearer() is False

    async def _bearer_async():
        return "token"

    bearer_async = SimpleNamespace(scheduler_bearer=_bearer_async)
    sync_bearer_async = ScheduleSync(hass, SimpleNamespace(client=bearer_async), None)
    assert sync_bearer_async._has_scheduler_bearer() is False

    bearer_none = SimpleNamespace(scheduler_bearer=lambda: None)
    sync_bearer_none = ScheduleSync(hass, SimpleNamespace(client=bearer_none), None)
    assert sync_bearer_none._has_scheduler_bearer() is False

    def _bearer_raise():
        raise RuntimeError("boom")

    bearer_raise = SimpleNamespace(scheduler_bearer=_bearer_raise)
    sync_bearer_raise = ScheduleSync(hass, SimpleNamespace(client=bearer_raise), None)
    assert sync_bearer_raise._has_scheduler_bearer() is False

    bearer_awaitable = SimpleNamespace(scheduler_bearer=lambda: asyncio.sleep(0))
    sync_bearer_awaitable = ScheduleSync(
        hass, SimpleNamespace(client=bearer_awaitable), None
    )
    assert sync_bearer_awaitable._has_scheduler_bearer() is False


@pytest.mark.parametrize("operation", ["update", "delete", "toggle", "replace"])
@pytest.mark.parametrize("failed", [False, True])
async def test_schedule_writes_report_result_and_preserve_cache_on_failure(
    hass, operation, failed
):
    """Cloud write failures remain visible to callers without optimistic changes."""
    slot = _slot("slot-result")
    payload = {"meta": {"serverTimeStamp": "initial"}, "slots": [slot]}
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID})
    sync, client = await _setup_sync(hass, entry, payload)
    sync._schedule_post_patch_refresh = MagicMock()
    endpoint = {
        "update": "patch_schedule",
        "delete": "delete_schedule",
        "toggle": "patch_schedule_states",
        "replace": "patch_schedules",
    }[operation]
    request = AsyncMock(
        side_effect=TimeoutError("write timed out") if failed else None,
        return_value={"meta": {"serverTimeStamp": "updated"}},
    )
    setattr(client, endpoint, request)
    if operation == "update":
        result = await sync.async_upsert_slot(
            RANDOM_SERIAL, _slot("slot-result", startTime="10:00")
        )
    elif operation == "delete":
        result = await sync.async_delete_slot(RANDOM_SERIAL, "slot-result")
    elif operation == "toggle":
        result = await sync.async_set_slot_enabled(RANDOM_SERIAL, "slot-result", False)
    else:
        result = await sync.async_replace_slots(RANDOM_SERIAL, [_slot("replacement")])
    assert result is (not failed)
    request.assert_awaited_once()
    if failed:
        assert sync._slot_cache[RANDOM_SERIAL] == {"slot-result": _slot("slot-result")}
        assert sync._meta_cache[RANDOM_SERIAL] == "initial"
        sync._schedule_post_patch_refresh.assert_not_called()
    else:
        assert sync._meta_cache[RANDOM_SERIAL] == "updated"
        if operation == "update":
            assert (
                sync._slot_cache[RANDOM_SERIAL]["slot-result"]["startTime"] == "10:00"
            )
        elif operation == "delete":
            assert sync._slot_cache[RANDOM_SERIAL] == {}
        elif operation == "toggle":
            assert sync._slot_cache[RANDOM_SERIAL]["slot-result"]["enabled"] is False
        else:
            assert set(sync._slot_cache[RANDOM_SERIAL]) == {"replacement"}


@pytest.mark.parametrize(
    "operation", ["update", "create", "delete", "toggle", "replace"]
)
@pytest.mark.parametrize("outcome", ["success", "login_wall", "unavailable", "timeout"])
async def test_inflight_schedule_write_cannot_revive_stopped_runtime(
    hass, operation, outcome
):
    """Accepted writes may finish, but an old lifecycle cannot publish or poll."""
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID})
    sync, client = await _setup_sync(
        hass,
        entry,
        {"meta": {"serverTimeStamp": "original"}, "slots": [_slot("slot-1")]},
    )
    entered = asyncio.Event()
    release = asyncio.Event()
    failure = {
        "success": None,
        "login_wall": EnphaseLoginWallUnauthorized(
            endpoint="/schedules",
            request_label="schedule write",
            status=200,
            content_type="application/json",
        ),
        "unavailable": SchedulerUnavailable("down"),
        "timeout": TimeoutError("write timed out"),
    }[outcome]

    async def write(*_args, **_kwargs):
        entered.set()
        await release.wait()
        if failure is not None:
            raise failure
        return {"meta": {"serverTimeStamp": "updated"}, "data": "new-slot"}

    endpoint = {
        "update": "patch_schedule",
        "create": "create_schedule",
        "delete": "delete_schedule",
        "toggle": "patch_schedule_states",
        "replace": "patch_schedules",
    }[operation]
    request = AsyncMock(side_effect=write)
    setattr(client, endpoint, request)
    coord = sync._coordinator
    coord._activate_auth_block_from_login_wall = MagicMock(return_value=True)
    listener = MagicMock()
    sync.async_add_listener(listener)

    async def invoke():
        if operation in {"create", "update"}:
            return await sync.async_upsert_slot(
                RANDOM_SERIAL,
                _slot(
                    "new-slot" if operation == "create" else "slot-1", startTime="10:00"
                ),
            )
        if operation == "delete":
            return await sync.async_delete_slot(RANDOM_SERIAL, "slot-1")
        if operation == "toggle":
            return await sync.async_set_slot_enabled(RANDOM_SERIAL, "slot-1", False)
        return await sync.async_replace_slots(RANDOM_SERIAL, [_slot("new-slot")])

    pending = asyncio.create_task(invoke())
    await asyncio.wait_for(entered.wait(), 1)
    await sync.async_stop()
    original_status = sync._last_status
    release.set()
    assert await pending is (outcome == "success")
    assert sync._slot_cache[RANDOM_SERIAL] == {"slot-1": _slot("slot-1")}
    assert sync._meta_cache[RANDOM_SERIAL] == "original"
    assert sync._last_status == original_status
    assert sync._pending_patch_refresh_cancels == {}
    assert sync._pending_patch_refresh_tasks == {}
    listener.assert_not_called()
    coord._activate_auth_block_from_login_wall.assert_not_called()
    request.assert_awaited_once()
    # Direct calls on the stopped runtime must not begin another cloud write.
    assert await invoke() is False
    request.assert_awaited_once()


@pytest.mark.parametrize("operation", ["create", "delete", "replace"])
async def test_all_schedule_writes_classify_login_wall_consistently(hass, operation):
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID})
    sync, client = await _setup_sync(
        hass,
        entry,
        {"meta": {"serverTimeStamp": "initial"}, "slots": [_slot("slot-1")]},
    )
    error = EnphaseLoginWallUnauthorized(
        endpoint="/schedules",
        request_label="schedule write",
        status=200,
        content_type="application/json",
    )
    sync._coordinator._activate_auth_block_from_login_wall = MagicMock(
        return_value=True
    )
    if operation == "create":
        client.create_schedule = AsyncMock(side_effect=error)
        result = await sync.async_upsert_slot(RANDOM_SERIAL, _slot("new-slot"))
    elif operation == "delete":
        client.delete_schedule = AsyncMock(side_effect=error)
        result = await sync.async_delete_slot(RANDOM_SERIAL, "slot-1")
    else:
        client.patch_schedules = AsyncMock(side_effect=error)
        result = await sync.async_replace_slots(RANDOM_SERIAL, [_slot("new-slot")])
    assert result is False
    assert sync._last_status == "auth_blocked"
    sync._coordinator._activate_auth_block_from_login_wall.assert_called_once_with(
        error
    )
    assert sync._slot_cache[RANDOM_SERIAL] == {"slot-1": _slot("slot-1")}


@pytest.mark.parametrize("replace", [False, True])
async def test_refresh_completion_after_stop_cannot_publish_or_prepare_write(
    hass, replace
):
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID})
    sync, client = await _setup_sync(hass, entry, {"slots": [_slot("slot-1")]})
    entered = asyncio.Event()
    release = asyncio.Event()

    async def fetch(*_args):
        entered.set()
        await release.wait()
        return {
            "meta": {"serverTimeStamp": "old-request"},
            "slots": [_slot("stale-slot")],
        }

    client.get_schedules = AsyncMock(side_effect=fetch)
    client.patch_schedules = AsyncMock()
    pending = asyncio.create_task(
        sync.async_replace_slots(RANDOM_SERIAL, [_slot("replacement")])
        if replace
        else sync.async_refresh(reason="manual")
    )
    await asyncio.wait_for(entered.wait(), 1)
    await sync.async_stop()
    release.set()
    await pending
    await sync.async_refresh(reason="manual_after_stop")
    assert sync._slot_cache[RANDOM_SERIAL] == {"slot-1": _slot("slot-1")}
    assert not sync._meta_cache.get(RANDOM_SERIAL)
    client.get_schedules.assert_awaited_once()
    client.patch_schedules.assert_not_awaited()


async def test_stopped_schedule_runtime_ignores_late_timer_callback(hass, monkeypatch):
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID})
    sync, client = await _setup_sync(hass, entry, {"slots": [_slot("slot-1")]})
    callbacks = []

    def timer(_hass, _delay, callback):
        callbacks.append(callback)
        return MagicMock()

    monkeypatch.setattr(schedule_sync_mod, "async_call_later", timer)
    sync._schedule_post_patch_refresh(RANDOM_SERIAL)
    await sync.async_stop()
    client.get_schedules.reset_mock()
    callbacks[0](dt_util.utcnow())
    sync._schedule_post_patch_refresh(RANDOM_SERIAL)
    await hass.async_block_till_done()
    assert len(callbacks) == 1
    assert sync._pending_patch_refresh_cancels == {}
    client.get_schedules.assert_not_awaited()


async def test_prior_lifecycle_write_cannot_overwrite_restarted_schedule_state(hass):
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID})
    sync, client = await _setup_sync(hass, entry, {"slots": [_slot("slot-1")]})
    entered = asyncio.Event()
    release = asyncio.Event()

    async def patch(*_args):
        entered.set()
        await release.wait()
        return {"meta": {"serverTimeStamp": "obsolete"}}

    client.patch_schedule = AsyncMock(side_effect=patch)
    pending = asyncio.create_task(
        sync.async_upsert_slot(RANDOM_SERIAL, _slot("slot-1", startTime="10:00"))
    )
    await asyncio.wait_for(entered.wait(), 1)
    await sync.async_stop()
    client.get_schedules = AsyncMock(
        return_value={"slots": [_slot("slot-1", startTime="12:00")]}
    )
    await sync.async_start()
    release.set()
    assert await pending is True
    assert sync._slot_cache[RANDOM_SERIAL]["slot-1"]["startTime"] == "12:00"
    assert sync._pending_patch_refresh_cancels == {}


async def test_collection_write_rejects_newly_disabled_option_before_runtime_stop(hass):
    """A live option update must block writes before the stop callback runs."""
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID})
    sync, client = await _setup_sync(hass, entry, {"slots": [_slot("slot-1")]})
    client.patch_schedules = AsyncMock()
    client.get_schedules.reset_mock()
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, OPT_SCHEDULE_SYNC_ENABLED: False}
    )

    assert sync._stopping is False
    assert (
        await sync.async_replace_slots(RANDOM_SERIAL, [_slot("replacement")]) is False
    )

    client.patch_schedules.assert_not_awaited()
    client.get_schedules.assert_not_awaited()
    assert sync._slot_cache[RANDOM_SERIAL] == {"slot-1": _slot("slot-1")}
    assert sync._pending_patch_refresh_cancels == {}
    assert sync._pending_patch_refresh_tasks == {}


@pytest.mark.parametrize(
    "operation", ["update", "create", "delete", "toggle", "replace"]
)
@pytest.mark.parametrize("targeted_read", [False, True])
async def test_old_scheduler_read_cannot_overwrite_accepted_mutation(
    hass, operation, targeted_read
):
    """Read responses started before a write cannot undo its cache or version."""
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID})
    sync, client = await _setup_sync(
        hass,
        entry,
        {"meta": {"serverTimeStamp": "initial"}, "slots": [_slot("slot-1")]},
    )
    entered = asyncio.Event()
    release = asyncio.Event()

    async def old_read(*_args):
        entered.set()
        await release.wait()
        return {"meta": {"serverTimeStamp": "obsolete"}, "slots": [_slot("slot-1")]}

    client.get_schedules = AsyncMock(side_effect=old_read)
    sync._schedule_post_patch_refresh = MagicMock()
    observe = MagicMock()
    runtime = SimpleNamespace(read_tokens=lambda: {}, observe=observe)
    sync._coordinator.control_updates = runtime
    read = asyncio.create_task(
        sync.async_refresh(serials=[RANDOM_SERIAL])
        if targeted_read
        else sync.async_refresh()
    )
    await entered.wait()
    sync._coordinator.control_updates = None
    endpoint = {
        "update": "patch_schedule",
        "create": "create_schedule",
        "delete": "delete_schedule",
        "toggle": "patch_schedule_states",
        "replace": "patch_schedules",
    }[operation]
    setattr(
        client,
        endpoint,
        AsyncMock(
            return_value={"meta": {"serverTimeStamp": "accepted"}, "data": "new-slot"}
        ),
    )
    if operation in {"create", "update"}:
        assert await sync.async_upsert_slot(
            RANDOM_SERIAL,
            _slot("new-slot" if operation == "create" else "slot-1", startTime="10:00"),
        )
    elif operation == "delete":
        assert await sync.async_delete_slot(RANDOM_SERIAL, "slot-1")
    elif operation == "toggle":
        assert await sync.async_set_slot_enabled(RANDOM_SERIAL, "slot-1", False)
    else:
        assert await sync.async_replace_slots(RANDOM_SERIAL, [_slot("new-slot")])
    expected = {
        key: dict(value) for key, value in sync._slot_cache[RANDOM_SERIAL].items()
    }
    sync._coordinator.control_updates = runtime
    release.set()
    await read
    observe.assert_not_called()
    assert sync._slot_cache[RANDOM_SERIAL] == expected
    assert sync._meta_cache[RANDOM_SERIAL] == "accepted"


async def test_scheduler_mutations_serialize_same_charger_but_not_other_chargers(hass):
    """Independent toggles merge the prior accepted state; another charger proceeds."""
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID})
    sync, client = await _setup_sync(
        hass, entry, {"slots": [_slot("slot-1"), _slot("slot-2")]}
    )
    other_serial = "other-charger"
    sync._slot_cache[other_serial] = {"other-slot": _slot("other-slot")}
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def toggle(sn, *, slot_states):
        calls.append((sn, dict(slot_states)))
        if len(calls) == 1:
            entered.set()
            await release.wait()
        return {}

    client.patch_schedule_states = AsyncMock(side_effect=toggle)
    sync._schedule_post_patch_refresh = MagicMock()
    first = asyncio.create_task(
        sync.async_set_slot_enabled(RANDOM_SERIAL, "slot-1", False)
    )
    await entered.wait()
    second = asyncio.create_task(
        sync.async_set_slot_enabled(RANDOM_SERIAL, "slot-2", False)
    )
    assert await sync.async_set_slot_enabled(other_serial, "other-slot", False)
    assert len(calls) == 2
    release.set()
    assert await first
    assert await second
    assert calls[-1] == (RANDOM_SERIAL, {"slot-1": False, "slot-2": False})


async def test_queued_scheduler_write_does_not_enter_restarted_lifecycle(hass):
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID})
    sync, client = await _setup_sync(hass, entry, {"slots": [_slot("slot-1")]})
    entered = asyncio.Event()
    release = asyncio.Event()

    async def delete(*_args):
        entered.set()
        await release.wait()
        return {}

    client.delete_schedule = AsyncMock(side_effect=delete)
    first = asyncio.create_task(sync.async_delete_slot(RANDOM_SERIAL, "slot-1"))
    await entered.wait()
    second = asyncio.create_task(sync.async_delete_slot(RANDOM_SERIAL, "slot-1"))
    await asyncio.sleep(0)
    await sync.async_stop()
    await sync.async_start()
    release.set()
    assert await first
    assert await second is False
    client.delete_schedule.assert_awaited_once()


@pytest.mark.parametrize("stop", [False, True])
async def test_post_patch_refresh_waits_for_active_scheduler_read(hass, stop):
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID})
    sync, client = await _setup_sync(hass, entry, {"slots": [_slot("slot-1")]})
    client.get_schedules.reset_mock()
    await sync._lock.acquire()
    pending = asyncio.create_task(sync.async_refresh(reason="patch"))
    await asyncio.sleep(0)
    assert not pending.done()
    if stop:
        await sync.async_stop()
    sync._lock.release()
    await pending
    assert client.get_schedules.await_count == (0 if stop else 1)


async def test_scheduler_invalid_payload_retains_cache_and_valid_empty_clears_it(hass):
    from custom_components.enphase_ev.api import InvalidPayloadError

    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID})
    sync, client = await _setup_sync(
        hass,
        entry,
        {"meta": {"serverTimeStamp": "initial"}, "slots": [_slot("slot-1")]},
    )
    sync._coordinator.cached_reload = True
    assert sync.control_available(RANDOM_SERIAL)
    client.get_schedules = AsyncMock(side_effect=InvalidPayloadError("invalid slots"))
    await sync.async_refresh()
    assert set(sync._slot_cache[RANDOM_SERIAL]) == {"slot-1"}
    assert sync._meta_cache[RANDOM_SERIAL] == "initial"
    assert not sync.control_available(RANDOM_SERIAL)
    assert not await sync.async_set_slot_enabled(RANDOM_SERIAL, "slot-1", False)
    client.patch_schedule_states.assert_not_called()
    client.get_schedules = AsyncMock(return_value={"slots": [_slot("other"), None]})
    await sync.async_refresh()
    assert set(sync._slot_cache[RANDOM_SERIAL]) == {"slot-1"}
    client.get_schedules = AsyncMock(return_value={"slots": []})
    await sync.async_refresh()
    assert sync._slot_cache[RANDOM_SERIAL] == {}
    assert sync.control_available(RANDOM_SERIAL)
    assert RANDOM_SERIAL not in sync._meta_cache


async def test_cached_reload_schedule_writes_expire_without_another_read(
    hass, monkeypatch
):
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID})
    sync, client = await _setup_sync(hass, entry, {"slots": [_slot("slot-1")]})
    sync._coordinator.cached_reload = True
    expire_callbacks = []

    def schedule(_hass, _delay, callback):
        expire_callbacks.append(callback)
        return lambda: None

    monkeypatch.setattr(
        "custom_components.enphase_ev.schedule_sync.async_call_later", schedule
    )
    await sync.async_refresh()
    observations = []
    remove = sync.async_add_listener(
        lambda: observations.append(sync.control_available(RANDOM_SERIAL))
    )
    try:
        deadline = sync._schedule_confirmed_until[RANDOM_SERIAL]
        just_before = deadline - timedelta(seconds=1)
        monkeypatch.setattr(dt_util, "utcnow", lambda: just_before)
        expire_callbacks[-1](just_before)
        assert sync.control_available(RANDOM_SERIAL)
        assert observations == []
        monkeypatch.setattr(dt_util, "utcnow", lambda: deadline)
        expire_callbacks[-1](deadline)
        assert observations == [False]
        assert not await sync.async_set_slot_enabled(RANDOM_SERIAL, "slot-1", False)
        client.patch_schedule_states.assert_not_called()
        await sync.async_refresh()
        assert observations == [False, True]
    finally:
        remove()


@pytest.mark.parametrize("operation", ["toggle", "replace"])
async def test_malformed_scheduler_write_response_keeps_acknowledged_slots(
    hass, operation
):
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID})
    sync, client = await _setup_sync(
        hass,
        entry,
        {
            "meta": {"serverTimeStamp": "initial"},
            "config": {"isOffPeakEligible": False},
            "slots": [_slot("first", enabled=True), _slot("second", enabled=True)],
        },
    )
    sync._coordinator.cached_reload = True
    sync._schedule_post_patch_refresh = MagicMock()
    malformed = {
        "meta": {"serverTimeStamp": "unconfirmed"},
        "data": {
            "config": {"isOffPeakEligible": True},
            "slots": [_slot("first", enabled=False), None],
        },
    }
    if operation == "toggle":
        client.patch_schedule_states = AsyncMock(return_value=malformed)
        assert await sync.async_set_slot_enabled(RANDOM_SERIAL, "first", False)
        assert sync.get_slot(RANDOM_SERIAL, "first")["enabled"] is False
    else:
        client.patch_schedules = AsyncMock(return_value=malformed)
        assert await sync.async_replace_slots(RANDOM_SERIAL, [_slot("first")])
    assert set(sync._slot_cache[RANDOM_SERIAL]) == {"first", "second"}
    assert sync._meta_cache[RANDOM_SERIAL] == "initial"
    assert sync._config_cache[RANDOM_SERIAL] == {"isOffPeakEligible": False}
    sync._schedule_post_patch_refresh.assert_called_once_with(RANDOM_SERIAL)


@pytest.mark.parametrize(
    ("operation", "admission"),
    [
        ("toggle", "stopped"),
        ("update", "stopped"),
        ("create", "stopped"),
        ("replace", "stopped"),
        ("delete", "stopped"),
        ("toggle", "disabled"),
        ("replace", "disabled"),
    ],
)
async def test_schedule_mutation_helpers_reject_inactive_runtime_without_io(
    hass, operation, admission
):
    """Internal mutation admission remains safe outside the public queue wrapper."""
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID})
    sync, client = await _setup_sync(
        hass,
        entry,
        {"meta": {"serverTimeStamp": "initial"}, "slots": [_slot("slot-1")]},
    )
    endpoints = {
        "toggle": "patch_schedule_states",
        "update": "patch_schedule",
        "create": "create_schedule",
        "replace": "patch_schedules",
        "delete": "delete_schedule",
    }
    request = AsyncMock()
    setattr(client, endpoints[operation], request)
    listener = MagicMock()
    sync.async_add_listener(listener)
    if admission == "stopped":
        await sync.async_stop()
    else:
        hass.config_entries.async_update_entry(
            entry, options={**entry.options, OPT_SCHEDULE_SYNC_ENABLED: False}
        )
        assert sync._stopping is False
    if operation == "toggle":
        accepted = await sync._async_set_slot_enabled(RANDOM_SERIAL, "slot-1", False)
    elif operation == "update":
        accepted = await sync._patch_slot(
            RANDOM_SERIAL, "slot-1", _slot("slot-1", startTime="10:00")
        )
    elif operation == "create":
        accepted = await sync._create_slot(RANDOM_SERIAL, _slot("new-slot"))
    elif operation == "replace":
        accepted = await sync._async_replace_slots(RANDOM_SERIAL, [_slot("new-slot")])
    else:
        accepted = await sync._async_delete_slot(RANDOM_SERIAL, "slot-1")
    assert accepted is False
    request.assert_not_awaited()
    listener.assert_not_called()
    assert sync._slot_cache[RANDOM_SERIAL] == {"slot-1": _slot("slot-1")}
    assert sync._meta_cache[RANDOM_SERIAL] == "initial"
    assert sync._pending_patch_refresh_cancels == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "slots", [None, [{"id": " "}], [{"id": True}], [{"id": "slot"}, {"id": "slot"}]]
)
async def test_cached_reload_schedule_write_waits_for_valid_slots(
    hass, config_entry, slots
):
    sync, client = await _setup_sync(hass, config_entry, {"slots": slots})
    sync._coordinator.cached_reload = True
    client.create_schedule = AsyncMock(return_value={})
    slot = {"startTime": "08:00", "endTime": "09:00", "days": [1]}

    assert not sync.control_available(RANDOM_SERIAL)
    assert not await sync.async_upsert_slot(RANDOM_SERIAL, slot)
    client.create_schedule.assert_not_called()
    client.get_schedules.return_value = {"slots": []}
    await sync.async_refresh()
    assert sync.control_available(RANDOM_SERIAL)
    assert await sync.async_upsert_slot(RANDOM_SERIAL, slot)
    client.create_schedule.assert_awaited_once()


@pytest.mark.parametrize("phase", ["lock", "prepare", "prepare_cooldown"])
async def test_schedule_write_rechecks_charger_status_after_waiting(
    hass, config_entry, phase
):
    from homeassistant.exceptions import ServiceValidationError

    sync, client = await _setup_sync(hass, config_entry, {"slots": [_slot("first")]})
    sync._coordinator.cached_reload = True
    sync._coordinator.evse_status_available = True
    client.patch_schedules = AsyncMock()
    client.patch_schedule_states = AsyncMock()
    if phase == "lock":
        lock = asyncio.Lock()
        sync._mutation_locks[RANDOM_SERIAL] = lock
        async with lock:
            pending = asyncio.create_task(
                sync.async_set_slot_enabled(RANDOM_SERIAL, "first", False)
            )
            await asyncio.sleep(0)
            assert not pending.done()
            sync._coordinator.evse_status_available = False
        command = pending
    else:

        async def prepare(sn):
            assert sn == RANDOM_SERIAL
            if phase == "prepare_cooldown":
                sync._coordinator.scheduler_backoff_active = lambda: True
            else:
                sync._coordinator.evse_status_available = False

            return {"slots": [_slot("first")]}

        client.get_schedules = AsyncMock(side_effect=prepare)
        command = sync.async_replace_slots(RANDOM_SERIAL, [_slot("first")])

    if phase == "prepare_cooldown":
        assert not await command
    else:
        with pytest.raises(ServiceValidationError):
            await command
    client.patch_schedule_states.assert_not_called()
    client.patch_schedules.assert_not_called()


@pytest.mark.asyncio
async def test_schedule_sync_schedules_read_counts_only_full_reads(hass) -> None:
    payload = {
        "meta": {"serverTimeStamp": "2025-01-01T00:00:00.000+00:00"},
        "config": {},
        "slots": [_slot("existing-slot")],
    }
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID}, options={})
    sync, client = await _setup_sync(hass, entry, payload)
    sync._read_serials.clear()  # noqa: SLF001
    sync._slot_cache.clear()  # noqa: SLF001
    coord = sync._coordinator
    coord._mark_scheduler_available = MagicMock()  # noqa: SLF001
    client.create_schedule = AsyncMock(return_value={"data": {"id": "created-slot"}})

    # A created slot lands in the cache, but it is not a complete schedule list.
    assert await sync._create_slot(RANDOM_SERIAL, _slot("new-slot")) is True
    assert "created-slot" in sync._slot_cache[RANDOM_SERIAL]  # noqa: SLF001
    assert sync.schedules_read(RANDOM_SERIAL) is False

    await sync.async_refresh(serials=[RANDOM_SERIAL])
    assert sync.schedules_read(RANDOM_SERIAL) is True

    # Turning schedule support off forgets the read along with the cache.
    await sync._disable_support()  # noqa: SLF001
    assert sync.schedules_read(RANDOM_SERIAL) is False


@pytest.fixture
def schedule_clock(monkeypatch):
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(
        schedule_sync_mod, "time", SimpleNamespace(monotonic=lambda: clock.now)
    )
    return clock


def _schedule_http_error(status, retry_after=None):
    import aiohttp

    return aiohttp.ClientResponseError(
        SimpleNamespace(real_url="https://example.com"),
        (),
        status=status,
        headers={"Retry-After": str(retry_after)} if retry_after else {},
    )


@pytest.mark.asyncio
async def test_schedule_read_cooldown_is_independent(hass, schedule_clock, caplog):
    from tests.components.enphase_ev.random_ids import RANDOM_SERIAL_ALT

    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID})
    sync, client = await _setup_sync(hass, entry, {"slots": []})
    serials = [RANDOM_SERIAL, RANDOM_SERIAL_ALT]

    def fetch(sn):
        if sn == RANDOM_SERIAL:
            raise _schedule_http_error(400)
        return {"slots": []}

    client.get_schedules = AsyncMock(side_effect=fetch)
    for count, delay in enumerate((300, 600, 1200, 1800, 1800), 1):
        await sync.async_refresh(reason="interval", serials=serials)
        (cooldown,) = sync.diagnostics()["read_cooldowns"]
        assert cooldown["failures"] == count
        assert cooldown["retry_in_s"] == delay
        assert cooldown["charger"] == "[schedule_charger_1]"
        schedule_clock.now += delay - 1
        client.get_schedules.reset_mock()
        await sync.async_refresh(reason="coordinator", serials=serials)
        client.get_schedules.assert_awaited_once_with(RANDOM_SERIAL_ALT)
        assert sync.diagnostics()["last_status"] == "read_cooldown"
        schedule_clock.now += 1
    assert caplog.text.count("Failed to fetch schedules") == 1
    client.get_schedules.side_effect = None
    client.get_schedules.return_value = {"slots": []}
    await sync.async_refresh(reason="interval")
    assert not sync.diagnostics()["read_cooldowns"]
    client.get_schedules.side_effect = fetch
    await sync.async_refresh(reason="interval")
    assert sync.diagnostics()["read_cooldowns"][0]["failures"] == 1
    assert caplog.text.count("Failed to fetch schedules") == 2


@pytest.mark.asyncio
async def test_schedule_patch_read_respects_provider_delay(hass, schedule_clock):

    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID})
    sync, client = await _setup_sync(hass, entry, {"slots": []})
    client.get_schedules = AsyncMock(
        side_effect=[
            _schedule_http_error(429, 2400),
            TimeoutError(),
            {"slots": []},
        ]
    )
    await sync.async_refresh(reason="interval")
    schedule_clock.now += 2399
    await sync.async_refresh(reason="patch")
    await sync.async_refresh(reason="manual")
    client.get_schedules.assert_awaited_once_with(RANDOM_SERIAL)
    schedule_clock.now += 1
    await sync.async_refresh(reason="interval")
    assert sync.diagnostics()["read_cooldowns"][0]["failures"] == 2
    await sync.async_refresh(reason="patch")
    assert not sync.diagnostics()["read_cooldowns"]


async def test_schedule_retry_after_survives_concurrent_write(hass):

    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID})
    sync, client = await _setup_sync(hass, entry, {"slots": [_slot("slot-1")]})
    sync._schedule_post_patch_refresh = MagicMock()
    client.patch_schedule_states.return_value = {
        "meta": {"serverTimeStamp": "accepted"}
    }

    async def read(sn):
        assert await sync.async_set_slot_enabled(sn, "slot-1", False)
        raise _schedule_http_error(429, 2400)

    client.get_schedules = AsyncMock(side_effect=read)
    await sync.async_refresh(reason="interval")
    await sync.async_refresh(reason="patch")
    await sync.async_refresh(serials=[RANDOM_SERIAL])
    client.get_schedules.assert_awaited_once_with(RANDOM_SERIAL)
    assert sync.diagnostics()["read_cooldowns"][0]["retry_in_s"] > 2300


async def test_wrapped_scheduler_deadline_survives_reload(hass, coordinator_factory):
    from custom_components.enphase_ev.reload_snapshot import ReloadSnapshot

    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID})
    sync, client = await _setup_sync(hass, entry, {"slots": []})
    error = SchedulerUnavailable("down")
    error.__cause__ = _schedule_http_error(503, 2400)
    client.get_schedules = AsyncMock(side_effect=error)
    await sync.async_refresh(reason="interval")
    assert sync.diagnostics()["last_status"] == "scheduler_unavailable"
    source = coordinator_factory()
    source.schedule_sync = sync
    snapshot = ReloadSnapshot.capture(source)
    target = coordinator_factory()
    replacement = ScheduleSync(hass, sync._coordinator, entry)
    target.schedule_sync = replacement
    snapshot.apply(target)
    await replacement.async_refresh(reason="startup")
    await replacement.async_refresh(reason="manual")
    client.get_schedules.assert_awaited_once_with(RANDOM_SERIAL)
    assert replacement.diagnostics()["read_cooldowns"][0]["retry_in_s"] > 2300
    assert replacement.diagnostics()["last_sync"] is None


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("login_wall", [False, True])
async def test_mixed_scheduler_outage_keeps_shared_guard(hass, reverse, login_wall):
    from tests.components.enphase_ev.random_ids import RANDOM_SERIAL_ALT

    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID})
    sync, client = await _setup_sync(hass, entry, {"slots": []})
    coord = sync._coordinator
    coord._note_scheduler_unavailable = MagicMock()
    coord._mark_scheduler_available = MagicMock()
    outage = SchedulerUnavailable("down")

    def fetch(sn):
        if sn == RANDOM_SERIAL:
            raise outage
        if login_wall:
            raise EnphaseLoginWallUnauthorized(
                endpoint="/schedules",
                request_label="read",
                status=200,
                content_type="text/html",
            )
        return {"slots": [_slot("healthy")]}

    client.get_schedules = AsyncMock(side_effect=fetch)
    serials = [RANDOM_SERIAL, RANDOM_SERIAL_ALT]
    await sync.async_refresh(
        reason="interval", serials=serials[::-1] if reverse else serials
    )
    coord._note_scheduler_unavailable.assert_called_once_with(outage)
    coord._mark_scheduler_available.assert_not_called()
    if login_wall:
        assert sync.diagnostics()["last_status"] == "auth_failed"
        assert RANDOM_SERIAL_ALT not in sync._slot_cache
    else:
        assert sync.diagnostics()["last_status"] == "scheduler_unavailable"
        assert "healthy" in sync._slot_cache[RANDOM_SERIAL_ALT]


@pytest.fixture
def verification_timers(monkeypatch):
    timers = []

    def later(_hass, delay, callback):
        timers.append((delay, callback))
        return MagicMock()

    monkeypatch.setattr(schedule_sync_mod, "async_call_later", later)
    return timers


async def test_schedule_verification_resumes_at_provider_deadline(
    hass, verification_timers, schedule_clock
):

    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID})
    sync, client = await _setup_sync(hass, entry, {"slots": [_slot("slot-1")]})
    timers = verification_timers
    client.get_schedules = AsyncMock(
        side_effect=[
            _schedule_http_error(429, 15),
            {"slots": [_slot("slot-1", enabled=False)]},
        ]
    )
    await sync.async_refresh(reason="interval")
    client.patch_schedules = AsyncMock()
    assert not await sync.async_replace_slots(RANDOM_SERIAL, [_slot("slot-1")])
    client.patch_schedules.assert_not_awaited()
    client.patch_schedule_states.return_value = {}
    assert await sync.async_set_slot_enabled(RANDOM_SERIAL, "slot-1", False)
    schedule_clock.now += 1
    timers.pop()[1](None)
    await hass.async_block_till_done()
    client.get_schedules.assert_awaited_once_with(RANDOM_SERIAL)
    sync._schedule_post_patch_refresh(RANDOM_SERIAL)
    ((delay, verify),) = timers
    assert delay == 14
    schedule_clock.now += delay
    verify(None)
    await hass.async_block_till_done()
    assert client.get_schedules.await_count == 2
    assert not sync.diagnostics()["read_cooldowns"]
    assert not sync._pending_patch_refresh


def _simulate_scheduler_guard(coord, schedule_clock):
    coord.scheduler_backoff_until = 0.0
    coord._scheduler_backoff_active = (
        lambda: schedule_clock.now < coord.scheduler_backoff_until
    )

    def unavailable(_err):
        coord.scheduler_backoff_until = schedule_clock.now + 60

    coord._note_scheduler_unavailable = unavailable
    coord._mark_scheduler_available = lambda: setattr(
        coord, "scheduler_backoff_until", 0.0
    )


async def test_queued_verification_waits_for_sibling_outage(
    hass, schedule_clock, verification_timers
):
    from tests.components.enphase_ev.random_ids import RANDOM_SERIAL_ALT

    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID})
    sync, client = await _setup_sync(hass, entry, {"slots": []})
    _simulate_scheduler_guard(sync._coordinator, schedule_clock)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def fetch(sn):
        if sn == RANDOM_SERIAL_ALT:
            entered.set()
            await release.wait()
            raise SchedulerUnavailable("down")
        return {"slots": []}

    client.get_schedules = AsyncMock(side_effect=fetch)
    batch = asyncio.create_task(sync.async_refresh(serials=[RANDOM_SERIAL_ALT]))
    await entered.wait()
    verification = asyncio.create_task(
        sync.async_refresh(reason="patch", serials=[RANDOM_SERIAL])
    )
    await asyncio.sleep(0)
    assert not verification.done()
    release.set()
    await asyncio.gather(batch, verification)
    await sync.async_refresh(reason="patch", serials=[RANDOM_SERIAL])
    client.get_schedules.assert_awaited_once_with(RANDOM_SERIAL_ALT)
    ((delay, verify),) = verification_timers
    assert delay == 60
    schedule_clock.now += delay
    verify(None)
    await hass.async_block_till_done()
    client.get_schedules.assert_awaited_with(RANDOM_SERIAL)
    assert not sync._pending_patch_refresh


async def test_shared_failure_during_write_preserves_guard_and_next_warning(
    hass, caplog, schedule_clock
):
    from tests.components.enphase_ev.random_ids import RANDOM_SERIAL_ALT

    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID})
    sync, client = await _setup_sync(hass, entry, {"slots": [_slot("slot-1")]})
    _simulate_scheduler_guard(sync._coordinator, schedule_clock)
    sync._schedule_post_patch_refresh = MagicMock()
    client.patch_schedule_states.return_value = {}
    outage = SchedulerUnavailable("down")

    async def read(sn):
        if sn == RANDOM_SERIAL:
            assert await sync.async_set_slot_enabled(sn, "slot-1", False)
            raise outage
        return {"slots": []}

    client.get_schedules = AsyncMock(side_effect=read)
    await sync.async_refresh(serials=[RANDOM_SERIAL, RANDOM_SERIAL_ALT])
    client.get_schedules.reset_mock()
    await sync.async_refresh(serials=[RANDOM_SERIAL_ALT])
    client.get_schedules.assert_not_awaited()
    schedule_clock.now += 60
    assert "Failed to fetch schedules" not in caplog.text
    client.get_schedules.side_effect = _schedule_http_error(400)
    await sync.async_refresh()
    await sync.async_refresh()
    assert caplog.text.count("Failed to fetch schedules") == 1


async def test_schedule_login_wall_preserves_provider_deadline(hass):
    from custom_components.enphase_ev.api_client.errors import HttpUnauthorized

    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID})
    sync, client = await _setup_sync(hass, entry, {"slots": []})
    error = EnphaseLoginWallUnauthorized(
        endpoint="/schedules",
        request_label="schedule read",
        status=200,
        content_type="text/html",
    )
    error.__cause__ = HttpUnauthorized(retry_after="2400")
    client.get_schedules = AsyncMock(side_effect=error)
    await sync.async_refresh(reason="interval")
    assert sync.diagnostics()["last_status"] == "auth_failed"
    await sync.async_refresh()
    client.get_schedules.assert_awaited_once_with(RANDOM_SERIAL)
    assert sync.diagnostics()["read_cooldowns"][0]["retry_in_s"] > 2300


@pytest.mark.parametrize("missing_bearer", [True, False])
async def test_replace_requires_successful_preparation_read(hass, missing_bearer):
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID})
    sync, client = await _setup_sync(hass, entry, {"slots": [_slot("slot-1")]})
    client.patch_schedules = AsyncMock()
    client.scheduler_bearer = lambda: None if missing_bearer else "token"
    client.get_schedules = AsyncMock(
        side_effect=EnphaseLoginWallUnauthorized(
            endpoint="/schedules",
            request_label="read",
            status=200,
            content_type="text/html",
        )
    )
    assert not await sync.async_replace_slots(RANDOM_SERIAL, [_slot("replacement")])
    client.patch_schedules.assert_not_awaited()
    assert client.get_schedules.await_count == int(not missing_bearer)


async def test_malformed_schedule_read_logs_once_until_recovery(hass, caplog):
    from .api_test_helpers import FakeResponse, FakeSession, make_client

    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID})
    sync, client = await _setup_sync(hass, entry, {"slots": []})
    api_client = make_client(
        FakeSession(
            [
                FakeResponse(status=200, json_body=ValueError("decode error")),
                FakeResponse(status=200, json_body={"data": {}}),
                FakeResponse(status=200, json_body={"data": {"slots": []}}),
                FakeResponse(status=200, json_body={"data": {}}),
            ]
        )
    )
    client.get_schedules = api_client.get_schedules
    caplog.clear()
    for expected in (1, 1, 1, 2):
        await sync.async_refresh()
        warnings = [
            record for record in caplog.records if record.levelname == "WARNING"
        ]
        assert len(warnings) == expected
        assert "Failed to fetch schedules" in warnings[-1].message


async def test_schedule_confirmations_publish_one_complete_batch(hass):
    from custom_components.enphase_ev.control_updates import ControlUpdates

    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID})
    sync, client = await _setup_sync(hass, entry, {"slots": [_slot("old")]})
    coord = sync._coordinator
    serials = [RANDOM_SERIAL, "second"]
    coord.iter_serials = lambda: serials
    coord.publish_runtime_state_update = MagicMock()
    runtime = coord.control_updates = ControlUpdates(coord)
    control = "evse_schedule_delete"
    for sn in serials:
        update = runtime.begin(control, sn, {"deleted_slot": "old"}, {})
        runtime.finish((control, sn), update)

    def snapshot():
        return [
            (sn, sync.schedules_read(sn), runtime.updates[control, sn].status)
            for sn in serials
        ]

    snapshots = []
    editor = MagicMock(side_effect=lambda: snapshots.append(snapshot()))
    direct = MagicMock()
    sync.async_add_listener(editor, also_on_coordinator=True)
    sync.async_add_listener(direct)
    coord.publish_runtime_state_update = MagicMock(side_effect=lambda _: editor())
    client.get_schedules.return_value = {"slots": []}
    await sync.async_refresh(reason="interval")
    coord.publish_runtime_state_update.assert_called_once_with("control_updates")
    direct.assert_called_once()
    assert snapshots == [[(sn, True, "confirmed") for sn in serials]]

    await sync.async_refresh(reason="interval")
    coord.publish_runtime_state_update.assert_called_once()
    assert editor.call_count == direct.call_count == 2


@pytest.mark.parametrize("cached_reload", [False, True])
async def test_schedule_batch_updates_editor_once(hass, monkeypatch, cached_reload):
    from custom_components.enphase_ev.evse_schedule_editor import (
        EvseScheduleEditorManager,
    )

    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID})
    sync, client = await _setup_sync(hass, entry, {"slots": [_slot("a"), _slot("b")]})
    coord = sync._coordinator
    coord.schedule_sync = sync
    serials = [RANDOM_SERIAL, "second", "third", "fourth"]
    coord.iter_serials = lambda: serials
    coord.cached_reload = cached_reload
    coord.evse_schedule_control_available = lambda sn: True
    editor = EvseScheduleEditorManager(coord)
    remove = sync.async_add_listener(editor.sync_from_coordinator)
    now = dt_util.utcnow()
    monkeypatch.setattr(
        schedule_sync_mod, "dt_util", SimpleNamespace(utcnow=lambda: now)
    )
    await sync.async_refresh(reason="interval")
    assert all(len(editor.schedules_by_serial[sn]) == 2 for sn in serials)
    visits = MagicMock(wraps=editor._sync_serial)
    monkeypatch.setattr(editor, "_sync_serial", visits)
    timer_events = []
    expected = []
    if cached_reload:
        expected = [
            ("schedule", 300),
            ("cancel", 300),
            ("schedule", 280),
            ("cancel", 280),
        ]

    def track_expiry(_hass, delay, callback):
        assert callback == sync._expire_schedule_authority
        timer_events.append(("schedule", delay))
        return lambda: timer_events.append(("cancel", delay))

    monkeypatch.setattr(schedule_sync_mod, "async_call_later", track_expiry)
    client.get_schedules.reset_mock()
    await sync.async_refresh(reason="interval")
    assert client.get_schedules.await_count == len(serials)
    assert visits.call_count == len(serials)
    assert timer_events == expected[:1]
    visits.reset_mock()

    async def mixed_read(sn):
        if sn == RANDOM_SERIAL:
            raise _schedule_http_error(400)
        return {"slots": []}

    client.get_schedules.side_effect = mixed_read
    now += timedelta(seconds=20)
    # Leave one healthy charger on its original (earlier) deadline.
    await sync.async_refresh(reason="interval", serials=serials[:-1])
    assert sync.diagnostics()["last_status"] == "read_cooldown"
    assert visits.call_count == len(serials)
    assert RANDOM_SERIAL not in sync._schedule_confirmed_until
    assert len(editor.schedules_by_serial[RANDOM_SERIAL]) == 2
    assert all(not editor.schedules_by_serial[sn] for sn in serials[1:-1])
    assert len(editor.schedules_by_serial[serials[-1]]) == 2
    assert timer_events == expected[:3]
    remove()
    assert await sync.async_stop()
    assert not sync._refresh_tasks
    assert not sync._pending_patch_refresh_tasks
    assert timer_events == expected


async def test_coordinator_retries_after_cooldown_between_interval_ticks(
    hass, schedule_clock
):
    from tests.components.enphase_ev.random_ids import RANDOM_SERIAL_ALT

    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID})
    sync, client = await _setup_sync(hass, entry, {"slots": []})
    coord = sync._coordinator
    coord.iter_serials = lambda: [RANDOM_SERIAL, RANDOM_SERIAL_ALT]

    async def slow_failure(sn):
        if sn == RANDOM_SERIAL:
            schedule_clock.now += 2
            raise _schedule_http_error(400)
        return {"slots": []}

    client.get_schedules = AsyncMock(side_effect=slow_failure)
    await sync.async_refresh(reason="startup")
    schedule_clock.now += 298
    client.get_schedules = AsyncMock(return_value={"slots": []})
    await sync.async_refresh(reason="interval")
    client.get_schedules.assert_awaited_once_with(RANDOM_SERIAL_ALT)
    client.get_schedules.reset_mock()
    sync._handle_coordinator_update()
    await hass.async_block_till_done()
    client.get_schedules.assert_not_called()
    schedule_clock.now += 2
    sync._handle_coordinator_update()
    await hass.async_block_till_done()
    client.get_schedules.assert_awaited_once_with(RANDOM_SERIAL)
    assert not sync.diagnostics()["read_cooldowns"]


async def test_superseded_verification_rechecks_latest_write(hass, verification_timers):
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID})
    sync, client = await _setup_sync(hass, entry, {"slots": [_slot("slot-1")]})
    client.patch_schedule_states.return_value = {}
    assert await sync.async_set_slot_enabled(RANDOM_SERIAL, "slot-1", False)

    async def read(sn):
        assert await sync.async_set_slot_enabled(sn, "slot-1", True)
        return {"slots": [_slot("slot-1", enabled=False)]}

    client.get_schedules = AsyncMock(side_effect=read)
    verification_timers.pop()[1](None)
    await hass.async_block_till_done()
    assert sync.get_slot(RANDOM_SERIAL, "slot-1")["enabled"] is True
    client.get_schedules.side_effect = None
    client.get_schedules.return_value = {"slots": [_slot("slot-1")]}
    ((_, verify),) = verification_timers
    verify(None)
    await hass.async_block_till_done()
    assert client.get_schedules.await_count == 2
    assert not sync._pending_patch_refresh


@pytest.mark.parametrize("shared", [True, False])
async def test_reload_preserves_completed_retry_while_sibling_is_pending(
    hass, coordinator_factory, shared
):
    from tests.components.enphase_ev.random_ids import RANDOM_SERIAL_ALT

    serials = [RANDOM_SERIAL, RANDOM_SERIAL_ALT]
    source = coordinator_factory(serials=serials)
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID})
    sync = source.schedule_sync = ScheduleSync(hass, source, entry)
    stalled = asyncio.Event()
    failed = asyncio.Event()

    async def fetch(sn):
        if sn == RANDOM_SERIAL:
            await stalled.wait()
            failed.set()
            if shared:
                raise SchedulerUnavailable("down")
            raise _schedule_http_error(429, 2400)
        stalled.set()
        await asyncio.Event().wait()

    source.client.get_schedules = AsyncMock(side_effect=fetch)
    sync._handle_interval()
    await asyncio.wait_for(failed.wait(), 2)
    await sync.async_stop()
    target = coordinator_factory(serials=serials)
    target.schedule_sync = ScheduleSync(hass, target, entry)
    target.restore_reload_cooldowns(source.capture_reload_cooldowns())
    target.client.get_schedules = AsyncMock(return_value={"slots": []})
    await target.schedule_sync.async_refresh(reason="startup")
    if shared:
        target.client.get_schedules.assert_not_awaited()
        assert target.scheduler_backoff_active()
    else:
        target.client.get_schedules.assert_awaited_once_with(RANDOM_SERIAL_ALT)


async def test_shared_scheduler_guard_skips_queued_chargers(hass, schedule_clock):
    from tests.components.enphase_ev.random_ids import generate_serial

    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID})
    sync, client = await _setup_sync(hass, entry, {"slots": []})
    _simulate_scheduler_guard(sync._coordinator, schedule_clock)
    serials = [generate_serial() for _ in range(4)]
    started = []
    ready = asyncio.Event()
    failed = asyncio.Event()

    async def fetch(sn):
        started.append(sn)
        if len(started) == 3:
            ready.set()
        if sn == started[0]:
            await ready.wait()
            failed.set()
            raise SchedulerUnavailable("down")
        await failed.wait()
        return {"slots": []}

    client.get_schedules = AsyncMock(side_effect=fetch)
    await asyncio.wait_for(sync.async_refresh(serials=serials), 2)
    assert len(started) == 3
    assert len(sync.diagnostics()["read_cooldowns"]) == 1
    assert sync.diagnostics()["last_status"] == "scheduler_unavailable"
    assert sync._coordinator.scheduler_backoff_active()


async def test_prior_schedule_write_cannot_clear_new_shared_guard(hass, schedule_clock):
    from tests.components.enphase_ev.random_ids import RANDOM_SERIAL_ALT

    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID})
    sync, client = await _setup_sync(hass, entry, {"slots": [_slot("slot-1")]})
    _simulate_scheduler_guard(sync._coordinator, schedule_clock)
    client.get_schedules = AsyncMock(side_effect=SchedulerUnavailable("down"))

    async def write(*args, **kwargs):
        await sync.async_refresh(serials=[RANDOM_SERIAL_ALT])
        return {"data": [_slot("slot-1", enabled=False)]}

    client.patch_schedule_states = AsyncMock(side_effect=write)
    assert await sync.async_set_slot_enabled(RANDOM_SERIAL, "slot-1", False)
    await sync.async_refresh(serials=[RANDOM_SERIAL])
    client.get_schedules.assert_awaited_once_with(RANDOM_SERIAL_ALT)
    assert sync._coordinator.scheduler_backoff_active()


async def test_shared_outage_between_batch_admission_and_first_read(
    hass, schedule_clock
):
    entry = MockConfigEntry(domain=DOMAIN, data={"site_id": RANDOM_SITE_ID})
    sync, client = await _setup_sync(hass, entry, {"slots": []})
    coord = sync._coordinator
    _simulate_scheduler_guard(coord, schedule_clock)
    before = sync.diagnostics()["last_sync"]

    def admit():
        coord.note_scheduler_unavailable(SchedulerUnavailable("down"))
        return {"Authorization": "Bearer token"}

    client.control_headers = admit
    client.get_schedules.reset_mock()
    await sync.async_refresh(reason="interval")
    client.get_schedules.assert_not_awaited()
    assert sync.diagnostics()["last_sync"] == before
    assert sync.diagnostics()["last_status"] == "scheduler_unavailable"
