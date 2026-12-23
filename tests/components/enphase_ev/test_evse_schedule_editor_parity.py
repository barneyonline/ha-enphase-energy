from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, time as dt_time, timezone
from types import MappingProxyType
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.helpers.entity import EntityCategory
from homeassistant.exceptions import ServiceValidationError

from custom_components.enphase_ev.button import (
    EvseScheduleDeleteButton,
    EvseScheduleRefreshButton,
    EvseScheduleSaveButton,
)
from custom_components.enphase_ev.const import OPT_SCHEDULE_SYNC_ENABLED
from custom_components.enphase_ev.evse_schedule_editor import (
    DAY_ORDER,
    EvseScheduleEditorEntity,
    EvseScheduleEditorManager,
    NEW_SCHEDULE_OPTION,
    _slot_reported_limit,
    _normalize_days,
    _time_to_text,
    days_list_from_editor,
    editor_days_from_list,
    evse_schedule_create_label,
    evse_schedule_editor_active,
    evse_schedule_inventory,
    evse_schedule_option_label,
    evse_scheduler_enabled,
)
from custom_components.enphase_ev.runtime_data import EnphaseRuntimeData
from custom_components.enphase_ev.schedule_sync import ScheduleSync
from custom_components.enphase_ev.select import EvseScheduleSelect
from custom_components.enphase_ev.switch import EvseScheduleEditorDaySwitch
from custom_components.enphase_ev.time import (
    EvseScheduleEditEndTimeEntity,
    EvseScheduleEditStartTimeEntity,
)
from tests.components.enphase_ev.random_ids import RANDOM_SERIAL

from .conftest import confirm_cached_reload_chargers

from .device_info_helpers import device_info_fields


def _slot_cache() -> dict[str, dict[str, dict[str, object]]]:
    return {
        RANDOM_SERIAL: {
            "slot-1": {
                "id": "slot-1",
                "startTime": "08:00:00",
                "endTime": "09:30",
                "days": [1, 3, 5, 5, 9],
                "scheduleType": "CUSTOM",
                "enabled": True,
                "chargingLevelAmp": 24,
            },
            "slot-2": {
                "id": "slot-2",
                "startTime": dt_time(10, 0),
                "endTime": 690,
                "days": [2, 4],
                "scheduleType": "custom",
                "enabled": False,
                "chargingLevel": "18",
            },
            "slot-off-peak": {
                "id": "slot-off-peak",
                "startTime": None,
                "endTime": None,
                "days": [1],
                "scheduleType": "OFF_PEAK",
                "enabled": False,
            },
            "slot-bad": {
                "id": "slot-bad",
                "startTime": None,
                "endTime": "12:00",
                "days": "bad",
                "scheduleType": "CUSTOM",
            },
            "slot-empty-id": {
                "id": "",
                "startTime": "13:00",
                "endTime": "14:00",
                "days": [1],
                "scheduleType": "CUSTOM",
            },
            "slot-not-dict": "bad",
        }
    }


def _prepare_evse_schedule_coord(coord) -> dict[str, dict[str, dict[str, object]]]:
    slot_cache = _slot_cache()
    coord._devices_inventory_ready = True  # noqa: SLF001
    coord.last_success_utc = datetime.now(timezone.utc)
    coord.last_update_success = True
    coord.data = {
        RANDOM_SERIAL: {
            "display_name": "Garage Charger",
            "name": "Garage EV",
            "min_amp": "6",
            "max_amp": "40",
            "charging_level": "20",
        }
    }
    coord.iter_serials = lambda: [RANDOM_SERIAL]
    coord.pick_start_amps = lambda _sn: 28
    coord.client.get_schedules = AsyncMock()
    coord.client.patch_schedule = AsyncMock()
    coord.client.create_schedule = AsyncMock()
    coord.client.delete_schedule = AsyncMock()
    schedule_sync = SimpleNamespace(
        _slot_cache=slot_cache,
        control_available=lambda _serial: True,
        async_refresh=AsyncMock(),
        async_upsert_slot=AsyncMock(),
        async_delete_slot=AsyncMock(),
    )
    schedule_sync.get_slot = lambda sn, slot_id: schedule_sync._slot_cache.get(
        sn, {}
    ).get(slot_id)
    coord.schedule_sync = schedule_sync
    return slot_cache


def _attach_editor_runtime(config_entry, coord) -> EvseScheduleEditorManager:
    editor = EvseScheduleEditorManager(coord)
    editor.sync_from_coordinator()
    config_entry.__dict__["options"] = MappingProxyType(
        {**config_entry.options, OPT_SCHEDULE_SYNC_ENABLED: True}
    )
    config_entry.runtime_data = EnphaseRuntimeData(
        coordinator=coord,
        evse_schedule_editor=editor,
    )
    return editor


@asynccontextmanager
async def _synced_editor(hass, coord, config_entry, slots=None):
    """Use a real schedule sync and stop it even when a test fails during setup."""
    sync = coord.schedule_sync = ScheduleSync(hass, coord, config_entry)
    try:
        if slots is not None:
            sync._slot_cache = slots
        editor = _attach_editor_runtime(config_entry, coord)
        sync.async_add_listener(editor.sync_from_coordinator)
        yield sync, editor
    finally:
        await sync.async_stop()


def test_evse_schedule_inventory_normalizes_payload_and_helpers(config_entry) -> None:
    coord = SimpleNamespace(
        site_id="site-123",
        client=SimpleNamespace(
            get_schedules=AsyncMock(),
            patch_schedule=AsyncMock(),
            create_schedule=AsyncMock(),
            delete_schedule=AsyncMock(),
        ),
        schedule_sync=SimpleNamespace(_slot_cache=_slot_cache()),
        data={RANDOM_SERIAL: {"charging_level": "20"}},
        pick_start_amps=lambda _sn: 28,
    )

    records = evse_schedule_inventory(coord, RANDOM_SERIAL)

    assert _time_to_text(dt_time(2, 15)) == "02:15"
    assert _time_to_text(None, default="09:00") == "09:00"
    assert _time_to_text(75) == "01:15"
    assert _time_to_text("09:45:00") == "09:45"
    assert _time_to_text("bad") == "00:00"
    assert _normalize_days("bad") == []
    assert _normalize_days([3, "4", 4, 8, "bad"]) == [3, 4]
    assert editor_days_from_list([1, 3, 7]) == {
        "mon": True,
        "tue": False,
        "wed": True,
        "thu": False,
        "fri": False,
        "sat": False,
        "sun": True,
    }
    assert days_list_from_editor({"mon": True, "wed": True, "sun": True}) == [1, 3, 7]
    assert [day_key for day_key, _ in DAY_ORDER] == [
        "mon",
        "tue",
        "wed",
        "thu",
        "fri",
        "sat",
        "sun",
    ]

    assert [record.slot_id for record in records] == ["slot-1", "slot-2"]
    assert records[0].start_time == "08:00"
    assert records[0].end_time == "09:30"
    assert records[0].days == [1, 3, 5]
    assert records[1].start_time == "10:00"
    assert records[1].end_time == "11:30"
    assert records[1].limit == 18
    assert evse_schedule_option_label(records[0]) == "08:00-09:30 (24 A)"

    config_entry.__dict__["options"] = MappingProxyType({})
    assert evse_scheduler_enabled(config_entry) is True
    config_entry.__dict__["options"] = MappingProxyType(
        {OPT_SCHEDULE_SYNC_ENABLED: True}
    )
    assert evse_scheduler_enabled(config_entry) is True
    assert evse_scheduler_enabled(None) is False
    assert evse_schedule_editor_active(coord, config_entry) is True
    coord.client.create_schedule = None
    assert evse_schedule_editor_active(coord, config_entry) is False
    assert (
        _slot_reported_limit({"chargingLevelAmp": True, "chargingLevel": "bad"}) is None
    )


def test_evse_schedule_editor_default_limit_and_inventory_edge_paths() -> None:
    class BadData:
        def get(self, _sn):
            raise RuntimeError("boom")

    coord = SimpleNamespace(
        site_id="site-123",
        client=SimpleNamespace(),
        schedule_sync=SimpleNamespace(_slot_cache={RANDOM_SERIAL: {}}),
        data=BadData(),
        pick_start_amps=lambda _sn: (_ for _ in ()).throw(RuntimeError("boom")),
        iter_serials=lambda: [RANDOM_SERIAL],
    )
    manager = EvseScheduleEditorManager(coord)

    manager.sync_from_coordinator()
    assert manager.form_state(RANDOM_SERIAL).limit == 32
    coord.pick_start_amps = None
    manager.select_schedule(RANDOM_SERIAL, NEW_SCHEDULE_OPTION)
    assert manager.form_state(RANDOM_SERIAL).limit == 32
    assert manager.get_schedule(RANDOM_SERIAL, None) is None

    coord.schedule_sync._slot_cache = {}
    assert evse_schedule_inventory(coord, RANDOM_SERIAL) == []

    coord.schedule_sync = None
    assert evse_schedule_inventory(coord, RANDOM_SERIAL) == []

    assert evse_schedule_create_label() == "Create new schedule"


def test_evse_schedule_editor_manager_preserves_unsaved_draft() -> None:
    coord = SimpleNamespace(
        site_id="site-123",
        client=SimpleNamespace(),
        schedule_sync=SimpleNamespace(_slot_cache=_slot_cache()),
        data={RANDOM_SERIAL: {"charging_level": 20}},
        pick_start_amps=lambda _sn: 28,
        iter_serials=lambda: [RANDOM_SERIAL],
    )
    manager = EvseScheduleEditorManager(coord)
    notifications: list[str] = []
    unsub = manager.async_add_listener(lambda: notifications.append("updated"))

    manager.sync_from_coordinator()
    assert [item["slot_id"] for item in manager.as_dicts(RANDOM_SERIAL)] == [
        "slot-1",
        "slot-2",
    ]
    assert manager.current_selection(RANDOM_SERIAL) == "slot-1"
    assert manager.form_state(RANDOM_SERIAL).limit == 24

    manager.select_schedule(RANDOM_SERIAL, "slot-2")
    assert manager.form_state(RANDOM_SERIAL).selected_slot_id == "slot-2"
    assert manager.form_state(RANDOM_SERIAL).limit == 18

    manager.set_edit_time(RANDOM_SERIAL, "start_time", dt_time(7, 45))
    manager.set_edit_time(RANDOM_SERIAL, "end_time", dt_time(9, 15))
    manager.set_edit_limit(RANDOM_SERIAL, 30)
    manager.set_edit_day(RANDOM_SERIAL, "mon", False)
    assert manager.form_state(RANDOM_SERIAL).start_time == "07:45"
    assert manager.form_state(RANDOM_SERIAL).end_time == "09:15"
    assert manager.form_state(RANDOM_SERIAL).limit == 30
    assert manager.form_state(RANDOM_SERIAL).days["mon"] is False

    manager.select_schedule(RANDOM_SERIAL, NEW_SCHEDULE_OPTION)
    assert manager.is_creating(RANDOM_SERIAL) is True
    assert manager.current_selection(RANDOM_SERIAL) == NEW_SCHEDULE_OPTION
    manager.set_edit_time(RANDOM_SERIAL, "start_time", dt_time(6, 0))
    manager.set_edit_time(RANDOM_SERIAL, "end_time", dt_time(7, 0))
    manager.set_edit_limit(RANDOM_SERIAL, 16)
    manager.set_edit_day(RANDOM_SERIAL, "tue", True)
    coord.schedule_sync._slot_cache[RANDOM_SERIAL]["slot-new"] = {
        "id": "slot-new",
        "startTime": "06:00",
        "endTime": "07:00",
        "days": [2],
        "scheduleType": "CUSTOM",
        "enabled": True,
        "chargingLevelAmp": 32,
    }
    manager.sync_from_coordinator()
    assert manager.current_selection(RANDOM_SERIAL) == NEW_SCHEDULE_OPTION
    assert manager.form_state(RANDOM_SERIAL).limit == 16

    coord.schedule_sync._slot_cache[RANDOM_SERIAL]["slot-dup-a"] = {
        "id": "abc123456",
        "startTime": "12:00",
        "endTime": "13:00",
        "days": [1],
        "scheduleType": "CUSTOM",
        "enabled": True,
        "chargingLevelAmp": 10,
    }
    coord.schedule_sync._slot_cache[RANDOM_SERIAL]["slot-dup-b"] = {
        "id": "zzz123456",
        "startTime": "12:00",
        "endTime": "13:00",
        "days": [1],
        "scheduleType": "CUSTOM",
        "enabled": True,
        "chargingLevelAmp": 10,
    }
    manager.sync_from_coordinator()
    labels = manager.option_label_by_slot_id(RANDOM_SERIAL)
    assert labels["abc123456"].endswith("[123456]")
    assert labels["zzz123456"].endswith("[123456]")
    assert manager.slot_id_for_option_label(RANDOM_SERIAL, "missing") is None
    assert manager.get_schedule(RANDOM_SERIAL, "missing") is None

    unsub()
    assert notifications


@pytest.mark.parametrize("edit_during_save", [True, False])
@pytest.mark.parametrize("early_readback", [True, False])
async def test_evse_schedule_save_selects_only_acknowledged_create(
    hass, config_entry, coordinator_factory, edit_during_save, early_readback
):
    coord = coordinator_factory()
    slots = _prepare_evse_schedule_coord(coord)
    sn = RANDOM_SERIAL
    slots[sn]["slot-1"].update(startTime="00:00", endTime="05:00", days=[1])
    async with _synced_editor(hass, coord, config_entry, slots) as (sync, editor):
        editor.select_schedule(sn, NEW_SCHEDULE_OPTION)
        editor.set_edit_time(sn, "end_time", dt_time(5))
        editor.set_edit_day(sn, "mon", True)
        editor.set_edit_limit(sn, 10)
        editor.sync_from_coordinator()
        assert editor.is_creating(sn)
        editor.set_edit_time(sn, "start_time", dt_time(21))

        async def create(serial, slot):
            assert serial == sn
            assert slot["id"] not in slots[sn]
            assert slot["startTime"] == "21:00"
            assert slot["chargingLevelAmp"] == 10
            if early_readback:
                coord.client.get_schedules.return_value = {
                    "slots": [
                        slots[sn]["slot-1"],
                        dict(slot, id="server-id", enabled=False),
                    ]
                }
                await sync.async_refresh(serials=[sn])
            if edit_during_save:
                editor.set_edit_limit(sn, 12)
            return {"data": {"id": "server-id"}}

        coord.client.create_schedule.side_effect = create
        await EvseScheduleSaveButton(coord, config_entry, sn).async_press()
        coord.client.create_schedule.assert_awaited_once()
        coord.client.patch_schedule.assert_not_awaited()
        if early_readback:
            assert sync.get_slot(sn, "server-id")["enabled"] is False
        if edit_during_save:
            assert editor.is_creating(sn)
            assert editor.form_state(sn).limit == 12
        else:
            assert editor.current_selection(sn) == "server-id"


async def test_unchanged_schedule_save_does_not_pin_reverted_fields(
    coordinator_factory, config_entry
):
    coord = coordinator_factory()
    slots = _prepare_evse_schedule_coord(coord)
    sn = RANDOM_SERIAL
    editor = _attach_editor_runtime(config_entry, coord)
    editor.set_edit_limit(sn, 12)
    editor.set_edit_limit(sn, 24)
    button = EvseScheduleSaveButton(coord, config_entry, sn)
    coord.schedule_sync.async_upsert_slot.return_value = False
    with pytest.raises(ServiceValidationError):
        await button.async_press()
    assert not editor.form_state(sn).submitted
    coord.schedule_sync.async_upsert_slot.return_value = True
    await button.async_press()
    editor.sync_from_coordinator()
    slots[sn]["slot-1"]["chargingLevelAmp"] = 14
    editor.sync_from_coordinator()
    assert editor.form_state(sn).limit == 14
    slots[sn].pop("slot-1")
    editor.sync_from_coordinator()
    assert editor.current_selection(sn) == "slot-2"


async def test_late_schedule_save_preserves_edits_back_to_original_values(
    hass, coordinator_factory, config_entry, caplog
):
    coord = coordinator_factory()
    slots = _prepare_evse_schedule_coord(coord)
    sn = RANDOM_SERIAL
    async with _synced_editor(hass, coord, config_entry, slots) as (sync, editor):
        editor.set_edit_time(sn, "start_time", dt_time(7))
        editor.set_edit_day(sn, "mon", False)
        editor.set_edit_limit(sn, 10)

        async def patch(serial, slot_id, body):
            assert body["startTime"] == "07:00"
            editor.set_edit_time(sn, "start_time", dt_time(8))
            editor.set_edit_day(sn, "mon", True)
            with pytest.raises(ServiceValidationError) as err:
                await EvseScheduleSaveButton(coord, config_entry, sn).async_press()
            assert err.value.translation_key == "control_change_pending"
            return {}

        coord.client.patch_schedule.side_effect = patch
        await EvseScheduleSaveButton(coord, config_entry, sn).async_press()
        form = editor.form_state(sn)
        assert form.start_time == "08:00"
        assert form.days["mon"]
        assert form.limit == 10
        assert "changed the schedule during editing" not in caplog.text
        # A matching save acknowledged the limit, so subsequent updates apply.
        sync._slot_cache[sn]["slot-1"]["chargingLevelAmp"] = 12
        editor.sync_from_coordinator()
        assert form.limit == 12


async def test_failed_save_preserves_slot_removed_during_submission(
    coordinator_factory, config_entry, caplog
):
    coord = coordinator_factory()
    slots = _prepare_evse_schedule_coord(coord)
    sn = RANDOM_SERIAL
    editor = _attach_editor_runtime(config_entry, coord)
    editor.set_edit_limit(sn, 18)

    async def reject_after_refresh(*args, **kwargs):
        for end_time in ("10:00", "11:00"):
            slots[sn]["slot-1"]["endTime"] = end_time
            editor.sync_from_coordinator()
            assert editor.form_state(sn).end_time == end_time
        assert "changed the schedule during editing" in caplog.text
        slots[sn].pop("slot-1")
        editor.sync_from_coordinator()
        return False

    coord.schedule_sync.async_upsert_slot.side_effect = reject_after_refresh
    button = EvseScheduleSaveButton(coord, config_entry, sn)
    with pytest.raises(ServiceValidationError):
        await button.async_press()
    assert editor.current_selection(sn) == "slot-1"
    assert editor.form_state(sn).limit == 18
    assert editor.form_state(sn).end_time == "11:00"
    with pytest.raises(ServiceValidationError):
        await button.async_press()
    coord.schedule_sync.async_upsert_slot.assert_awaited_once()


async def test_missing_edited_slot_cannot_save_over_another_slot(
    coordinator_factory, config_entry, caplog
):
    coord = coordinator_factory()
    slots = _prepare_evse_schedule_coord(coord)
    sn = RANDOM_SERIAL
    editor = _attach_editor_runtime(config_entry, coord)
    editor.set_edit_limit(sn, 18)
    selected = slots[sn].pop("slot-1")
    editor.sync_from_coordinator()
    editor.sync_from_coordinator()
    assert "edited schedule disappeared" in caplog.text
    assert editor.current_selection(sn) == "slot-1"
    with pytest.raises(ServiceValidationError):
        await EvseScheduleSaveButton(coord, config_entry, sn).async_press()
    coord.schedule_sync.async_upsert_slot.assert_not_awaited()
    slots[sn]["slot-1"] = dict(selected, endTime="04:15")
    editor.sync_from_coordinator()
    assert editor.form_state(sn).end_time == "04:15"
    assert editor.form_state(sn).limit == 18
    assert editor.form_state(sn).missing_record is None


@pytest.mark.parametrize("disabled", [False, "false", "0", "off"])
async def test_evse_schedule_disabled_flag_and_draft_survive_refresh(
    hass, coordinator_factory, config_entry, disabled, caplog
):
    coord = coordinator_factory()
    _prepare_evse_schedule_coord(coord)
    sn = RANDOM_SERIAL
    async with _synced_editor(hass, coord, config_entry) as (sync, editor):
        editor.set_edit_limit(sn, 12)
        slots = _slot_cache()[sn]
        other_slot, selected_slot = slots["slot-1"], slots["slot-2"]
        selected_slot["enabled"] = disabled
        coord.client.get_schedules.return_value = {"slots": [other_slot, selected_slot]}
        await sync.async_refresh(serials=[sn])
        assert editor.is_creating(sn)
        assert editor.form_state(sn).limit == 12
        assert editor.get_schedule(sn, "slot-2").enabled is False
        editor.select_schedule(sn, "slot-2")
        editor.set_edit_time(sn, "start_time", dt_time(10, 15))
        coord.client.get_schedules.return_value = {
            "slots": [dict(other_slot, chargingLevelAmp=8), selected_slot]
        }
        await sync.async_refresh(serials=[sn])
        assert editor.form_state(sn).start_time == "10:15"
        assert "changed the schedule during editing" not in caplog.text
        coord.client.get_schedules.return_value = {
            "slots": [other_slot, dict(selected_slot, endTime="12:00")]
        }
        await sync.async_refresh(serials=[sn])
        await EvseScheduleSaveButton(coord, config_entry, sn).async_press()
        _, slot_id, body = coord.client.patch_schedule.await_args.args
        assert slot_id == "slot-2"
        assert body["enabled"] is False
        assert body["startTime"] == "10:15"
        assert body["endTime"] == "12:00"
        assert "changed the schedule during editing" in caplog.text


def test_evse_schedule_editor_manager_auto_create_and_reset_paths() -> None:
    coord = SimpleNamespace(
        site_id="site-123",
        client=SimpleNamespace(),
        schedule_sync=SimpleNamespace(_slot_cache={RANDOM_SERIAL: {}}),
        data={
            RANDOM_SERIAL: {"charging_level": True, "max_amp": "bad", "min_amp": "bad"}
        },
        pick_start_amps=lambda _sn: 28,
        iter_serials=lambda: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    manager = EvseScheduleEditorManager(coord)

    manager.sync_from_coordinator()
    assert manager.is_creating(RANDOM_SERIAL) is True
    assert manager.current_selection(RANDOM_SERIAL) == NEW_SCHEDULE_OPTION
    assert manager.form_state(RANDOM_SERIAL).limit == 28

    coord.schedule_sync._slot_cache = _slot_cache()
    manager.sync_from_coordinator()
    assert manager.current_selection(RANDOM_SERIAL) == "slot-1"

    manager.select_schedule(RANDOM_SERIAL, NEW_SCHEDULE_OPTION)
    manager._auto_create_mode[RANDOM_SERIAL] = True  # noqa: SLF001
    manager.sync_from_coordinator()
    assert manager.current_selection(RANDOM_SERIAL) == "slot-1"

    previous = manager.form_state(RANDOM_SERIAL).start_time
    manager.sync_from_coordinator()
    assert manager.form_state(RANDOM_SERIAL).start_time == previous

    manager.select_schedule(RANDOM_SERIAL, "missing")
    assert manager.form_state(RANDOM_SERIAL).selected_slot_id is None
    assert manager.form_state(RANDOM_SERIAL).limit == 28


def test_evse_schedule_editor_build_slot_payload_preserves_existing_fields() -> None:
    coord = SimpleNamespace(
        site_id="site-123",
        client=SimpleNamespace(),
        schedule_sync=SimpleNamespace(_slot_cache=_slot_cache()),
        data={RANDOM_SERIAL: {"charging_level": 20}},
        pick_start_amps=lambda _sn: 28,
        iter_serials=lambda: [RANDOM_SERIAL],
    )
    coord.schedule_sync.get_slot = lambda sn, slot_id: coord.schedule_sync._slot_cache[
        sn
    ].get(slot_id)
    manager = EvseScheduleEditorManager(coord)
    manager.sync_from_coordinator()

    manager.select_schedule(RANDOM_SERIAL, "slot-1")
    manager.set_edit_limit(RANDOM_SERIAL, 26)
    existing = manager.build_slot_payload(RANDOM_SERIAL)
    assert existing["id"] == "slot-1"
    assert existing["chargingLevelAmp"] == 26
    assert existing["remindFlag"] is False
    assert existing["sourceType"] == "SYSTEM"

    manager.select_schedule(RANDOM_SERIAL, NEW_SCHEDULE_OPTION)
    manager.set_edit_time(RANDOM_SERIAL, "start_time", dt_time(5, 0))
    manager.set_edit_time(RANDOM_SERIAL, "end_time", dt_time(6, 30))
    manager.set_edit_limit(RANDOM_SERIAL, 12)
    manager.set_edit_day(RANDOM_SERIAL, "fri", True)
    created = manager.build_slot_payload(RANDOM_SERIAL)
    assert str(created["id"]).startswith("site-123:")
    assert created["startTime"] == "05:00"
    assert created["endTime"] == "06:30"
    assert created["days"] == [5]
    assert created["enabled"] is True


@pytest.mark.asyncio
async def test_evse_schedule_editor_entity_listens_for_manager_updates(
    hass, config_entry, coordinator_factory, monkeypatch
) -> None:
    coord = coordinator_factory()
    _prepare_evse_schedule_coord(coord)
    editor = _attach_editor_runtime(config_entry, coord)

    async def _noop_async_added(self) -> None:
        return None

    async def _noop_async_removed(self) -> None:
        return None

    monkeypatch.setattr(
        "custom_components.enphase_ev.entity.CoordinatorEntity.async_added_to_hass",
        _noop_async_added,
    )
    monkeypatch.setattr(
        "custom_components.enphase_ev.entity.CoordinatorEntity.async_will_remove_from_hass",
        _noop_async_removed,
    )

    class DummyEntity(EvseScheduleEditorEntity):
        pass

    entity = DummyEntity(coord, config_entry, RANDOM_SERIAL)
    entity.hass = hass
    entity.async_write_ha_state = Mock()

    await entity.async_added_to_hass()
    editor.set_edit_limit(RANDOM_SERIAL, 22)
    entity.async_write_ha_state.assert_called_once()

    await entity.async_will_remove_from_hass()
    entity.async_write_ha_state.reset_mock()
    editor.set_edit_limit(RANDOM_SERIAL, 23)
    entity.async_write_ha_state.assert_not_called()


@pytest.mark.asyncio
async def test_evse_schedule_platform_setup_adds_editor_entities(
    hass, config_entry, coordinator_factory, monkeypatch
) -> None:
    from custom_components.enphase_ev import button, number, select, switch, time

    coord = coordinator_factory()
    _prepare_evse_schedule_coord(coord)
    callbacks: list[object] = []
    monkeypatch.setattr(
        coord,
        "async_add_listener",
        lambda callback: callbacks.append(callback) or (lambda: None),
    )
    monkeypatch.setattr(
        coord,
        "async_add_topology_listener",
        lambda callback: callbacks.append(callback) or (lambda: None),
        raising=False,
    )
    _attach_editor_runtime(config_entry, coord)

    added: list[object] = []

    def _capture(entities, update_before_add=False):
        added.extend(entities)

    await select.async_setup_entry(hass, config_entry, _capture)
    await time.async_setup_entry(hass, config_entry, _capture)
    await number.async_setup_entry(hass, config_entry, _capture)
    await switch.async_setup_entry(hass, config_entry, _capture)
    await button.async_setup_entry(hass, config_entry, _capture)

    assert any(isinstance(entity, EvseScheduleSelect) for entity in added)
    assert any(isinstance(entity, EvseScheduleEditStartTimeEntity) for entity in added)
    assert any(isinstance(entity, EvseScheduleEditEndTimeEntity) for entity in added)
    assert any(isinstance(entity, EvseScheduleEditorDaySwitch) for entity in added)
    assert any(isinstance(entity, EvseScheduleRefreshButton) for entity in added)
    assert any(isinstance(entity, EvseScheduleSaveButton) for entity in added)
    assert any(isinstance(entity, EvseScheduleDeleteButton) for entity in added)
    editor_entities = [
        entity
        for entity in added
        if isinstance(
            entity,
            (
                EvseScheduleSelect,
                EvseScheduleEditStartTimeEntity,
                EvseScheduleEditEndTimeEntity,
                EvseScheduleEditorDaySwitch,
                EvseScheduleRefreshButton,
                EvseScheduleSaveButton,
                EvseScheduleDeleteButton,
            ),
        )
    ]
    assert all(
        getattr(entity, "entity_category", None) is EntityCategory.CONFIG
        for entity in editor_entities
    )
    assert all(
        entity.entity_registry_enabled_default is True
        for entity in added
        if isinstance(entity, EvseScheduleEditorDaySwitch)
    )
    assert callbacks


@pytest.mark.asyncio
async def test_evse_schedule_platform_setup_skips_editor_when_unavailable(
    hass, config_entry, coordinator_factory, monkeypatch
) -> None:
    from custom_components.enphase_ev import button, number, select, switch, time

    coord = coordinator_factory()
    _prepare_evse_schedule_coord(coord)
    coord.client.create_schedule = None
    monkeypatch.setattr(
        coord, "async_add_listener", lambda callback: (lambda: None), raising=False
    )
    monkeypatch.setattr(
        coord,
        "async_add_topology_listener",
        lambda callback: (lambda: None),
        raising=False,
    )
    config_entry.__dict__["options"] = MappingProxyType(
        {OPT_SCHEDULE_SYNC_ENABLED: False}
    )
    config_entry.runtime_data = EnphaseRuntimeData(
        coordinator=coord,
        evse_schedule_editor=EvseScheduleEditorManager(coord),
    )

    added: list[object] = []

    def _capture(entities, update_before_add=False):
        added.extend(entities)

    await select.async_setup_entry(hass, config_entry, _capture)
    await time.async_setup_entry(hass, config_entry, _capture)
    await number.async_setup_entry(hass, config_entry, _capture)
    await switch.async_setup_entry(hass, config_entry, _capture)
    await button.async_setup_entry(hass, config_entry, _capture)

    assert not any(isinstance(entity, EvseScheduleSelect) for entity in added)
    assert not any(
        isinstance(entity, EvseScheduleEditStartTimeEntity) for entity in added
    )
    assert not any(isinstance(entity, EvseScheduleEditorDaySwitch) for entity in added)
    assert not any(isinstance(entity, EvseScheduleRefreshButton) for entity in added)


@pytest.mark.asyncio
async def test_evse_schedule_editor_entities_update_state_and_call_schedule_sync(
    hass, config_entry, coordinator_factory
) -> None:
    coord = coordinator_factory()
    _prepare_evse_schedule_coord(coord)
    coord.schedule_sync._slot_cache[RANDOM_SERIAL].pop("slot-2")
    editor = _attach_editor_runtime(config_entry, coord)
    schedule_select = EvseScheduleSelect(coord, config_entry, RANDOM_SERIAL)
    current_label = evse_schedule_option_label(
        editor.get_schedule(RANDOM_SERIAL, "slot-1")
    )
    assert schedule_select.options == [
        current_label,
        evse_schedule_create_label(),
    ]
    assert schedule_select.current_option == current_label

    await schedule_select.async_select_option(evse_schedule_create_label())
    assert editor.is_creating(RANDOM_SERIAL) is True
    assert schedule_select.current_option == evse_schedule_create_label()

    start = EvseScheduleEditStartTimeEntity(coord, config_entry, RANDOM_SERIAL)
    end = EvseScheduleEditEndTimeEntity(coord, config_entry, RANDOM_SERIAL)
    day = EvseScheduleEditorDaySwitch(coord, config_entry, RANDOM_SERIAL, "mon")
    refresh = EvseScheduleRefreshButton(coord, config_entry, RANDOM_SERIAL)
    save = EvseScheduleSaveButton(coord, config_entry, RANDOM_SERIAL)
    delete = EvseScheduleDeleteButton(coord, config_entry, RANDOM_SERIAL)

    await start.async_set_value(dt_time(6, 0))
    await end.async_set_value(dt_time(7, 0))
    await day.async_turn_on()
    assert start.native_value == dt_time(6, 0)
    assert end.native_value == dt_time(7, 0)
    assert day.is_on is True
    assert save.available is True

    await refresh.async_press()
    coord.schedule_sync.async_refresh.assert_awaited_once_with(
        reason="editor_refresh", serials=[RANDOM_SERIAL]
    )

    await save.async_press()
    coord.schedule_sync.async_upsert_slot.assert_awaited_once()
    saved_slot = coord.schedule_sync.async_upsert_slot.await_args.args[1]
    assert saved_slot["startTime"] == "06:00"
    assert saved_slot["days"] == [1]
    assert saved_slot["chargingLevelAmp"] == 20

    await schedule_select.async_select_option(current_label)
    assert delete.available is True
    await delete.async_press()
    coord.schedule_sync.async_delete_slot.assert_awaited_once_with(
        RANDOM_SERIAL, "slot-1"
    )

    editor.select_schedule(RANDOM_SERIAL, NEW_SCHEDULE_OPTION)
    editor.set_edit_day(RANDOM_SERIAL, "mon", False)
    with pytest.raises(Exception, match="Select at least one weekday"):
        await save.async_press()

    editor.set_edit_day(RANDOM_SERIAL, "mon", True)
    editor.set_edit_time(RANDOM_SERIAL, "start_time", dt_time(8, 0))
    editor.set_edit_time(RANDOM_SERIAL, "end_time", dt_time(8, 0))
    with pytest.raises(Exception, match="must be different"):
        await save.async_press()

    assert device_info_fields(schedule_select.device_info)["name"] == "Garage Charger"
    assert device_info_fields(start.device_info)["name"] == "Garage Charger"


@pytest.mark.asyncio
async def test_evse_schedule_select_always_offers_create_option(
    hass, config_entry, coordinator_factory
) -> None:
    coord = coordinator_factory()
    _prepare_evse_schedule_coord(coord)
    editor = _attach_editor_runtime(config_entry, coord)
    schedule_select = EvseScheduleSelect(coord, config_entry, RANDOM_SERIAL)

    assert schedule_select.options == [
        evse_schedule_option_label(editor.get_schedule(RANDOM_SERIAL, "slot-1")),
        evse_schedule_option_label(editor.get_schedule(RANDOM_SERIAL, "slot-2")),
        evse_schedule_create_label(),
    ]


@pytest.mark.asyncio
async def test_evse_schedule_editor_entities_handle_missing_runtime(
    hass, config_entry, coordinator_factory
) -> None:
    coord = coordinator_factory()
    _prepare_evse_schedule_coord(coord)
    config_entry.__dict__["options"] = MappingProxyType(
        {**config_entry.options, OPT_SCHEDULE_SYNC_ENABLED: True}
    )
    config_entry.runtime_data = EnphaseRuntimeData(coordinator=coord)

    schedule_select = EvseScheduleSelect(coord, config_entry, RANDOM_SERIAL)
    start = EvseScheduleEditStartTimeEntity(coord, config_entry, RANDOM_SERIAL)
    day = EvseScheduleEditorDaySwitch(coord, config_entry, RANDOM_SERIAL, "mon")
    save = EvseScheduleSaveButton(coord, config_entry, RANDOM_SERIAL)
    delete = EvseScheduleDeleteButton(coord, config_entry, RANDOM_SERIAL)

    coord.data[RANDOM_SERIAL]["min_amp"] = "bad"
    coord.data[RANDOM_SERIAL]["max_amp"] = object()

    assert schedule_select.available is False
    assert schedule_select.options == []
    assert schedule_select.current_option is None
    await schedule_select.async_select_option("ignored")

    assert start.available is False
    assert start.native_value is None
    assert day.available is False
    assert day.is_on is False
    await day.async_turn_off()
    await day.async_turn_on()
    await start.async_set_value(dt_time(8))
    await EvseScheduleEditEndTimeEntity(
        coord, config_entry, RANDOM_SERIAL
    ).async_set_value(dt_time(9))

    await save.async_press()
    await delete.async_press()

    editor = _attach_editor_runtime(config_entry, coord)
    select_with_editor = EvseScheduleSelect(coord, config_entry, RANDOM_SERIAL)
    editor.select_schedule(RANDOM_SERIAL, NEW_SCHEDULE_OPTION)
    editor.set_edit_day(RANDOM_SERIAL, "mon", True)
    editor.set_edit_time(RANDOM_SERIAL, "start_time", dt_time(6, 0))
    editor.set_edit_time(RANDOM_SERIAL, "end_time", dt_time(7, 0))
    coord.schedule_sync = None
    await EvseScheduleRefreshButton(coord, config_entry, RANDOM_SERIAL).async_press()
    save_with_editor = EvseScheduleSaveButton(coord, config_entry, RANDOM_SERIAL)
    await save_with_editor.async_press()
    delete_new = EvseScheduleDeleteButton(coord, config_entry, RANDOM_SERIAL)
    await delete_new.async_press()

    editor.select_schedule(RANDOM_SERIAL, "missing")
    assert select_with_editor.current_option is None
    day_with_editor = EvseScheduleEditorDaySwitch(
        coord, config_entry, RANDOM_SERIAL, "mon"
    )
    await day_with_editor.async_turn_off()
    editor.select_schedule(RANDOM_SERIAL, "slot-1")
    delete_with_editor = EvseScheduleDeleteButton(coord, config_entry, RANDOM_SERIAL)
    await delete_with_editor.async_press()


@pytest.mark.asyncio
async def test_evse_schedule_save_raises_when_backend_rejects_create(
    hass, config_entry, coordinator_factory
) -> None:
    coord = coordinator_factory()
    _prepare_evse_schedule_coord(coord)
    _attach_editor_runtime(config_entry, coord)

    coord.schedule_sync.async_upsert_slot = AsyncMock(return_value=False)

    save = EvseScheduleSaveButton(coord, config_entry, RANDOM_SERIAL)
    editor = config_entry.runtime_data.evse_schedule_editor
    editor.select_schedule(RANDOM_SERIAL, NEW_SCHEDULE_OPTION)
    editor.set_edit_day(RANDOM_SERIAL, "mon", True)
    editor.set_edit_time(RANDOM_SERIAL, "start_time", dt_time(6, 0))
    editor.set_edit_time(RANDOM_SERIAL, "end_time", dt_time(7, 0))

    with pytest.raises(ServiceValidationError, match="rejected the schedule change"):
        await save.async_press()


async def test_evse_schedule_delete_raises_when_backend_rejects(
    config_entry, coordinator_factory
) -> None:
    coord = coordinator_factory()
    _prepare_evse_schedule_coord(coord)
    _attach_editor_runtime(config_entry, coord)
    coord.schedule_sync.async_delete_slot = AsyncMock(return_value=False)
    editor = config_entry.runtime_data.evse_schedule_editor
    editor.select_schedule(RANDOM_SERIAL, "slot-1")
    button = EvseScheduleDeleteButton(coord, config_entry, RANDOM_SERIAL)

    with pytest.raises(ServiceValidationError, match="rejected the schedule change"):
        await button.async_press()

    coord.schedule_sync.async_delete_slot.assert_awaited_once_with(
        RANDOM_SERIAL, "slot-1"
    )
    assert editor.current_selection(RANDOM_SERIAL) == "slot-1"


@pytest.mark.parametrize("action", ["save", "delete"])
async def test_evse_schedule_buttons_surface_existing_schedule_write_failure(
    hass, config_entry, coordinator_factory, action
) -> None:
    """Exercise the real editor-to-scheduler path with a failing cloud request."""
    coord = coordinator_factory()
    slots = _prepare_evse_schedule_coord(coord)
    coord.schedule_sync = ScheduleSync(hass, coord, config_entry)
    coord.schedule_sync._slot_cache = slots
    editor = _attach_editor_runtime(config_entry, coord)
    editor.select_schedule(RANDOM_SERIAL, "slot-1")
    editor.set_edit_time(RANDOM_SERIAL, "start_time", dt_time(6, 0))
    editor.set_edit_time(RANDOM_SERIAL, "end_time", dt_time(7, 0))
    request = AsyncMock(side_effect=TimeoutError("schedule request timed out"))
    if action == "save":
        coord.client.patch_schedule = request
        button = EvseScheduleSaveButton(coord, config_entry, RANDOM_SERIAL)
    else:
        coord.client.delete_schedule = request
        button = EvseScheduleDeleteButton(coord, config_entry, RANDOM_SERIAL)

    with pytest.raises(ServiceValidationError) as exc:
        await button.async_press()

    assert exc.value.translation_key == "evse_schedule_change_rejected"
    request.assert_awaited_once()
    assert coord.schedule_sync._slot_cache == _slot_cache()
    assert editor.current_selection(RANDOM_SERIAL) == "slot-1"


async def test_cached_reload_empty_schedule_read_notifies_controls(
    config_entry, coordinator_factory
):
    coord = coordinator_factory()
    sync = coord.schedule_sync
    _prepare_evse_schedule_coord(coord)
    coord.schedule_sync = sync
    coord.cached_reload = True
    confirm_cached_reload_chargers(coord, RANDOM_SERIAL)
    coord.schedule_sync._slot_cache[RANDOM_SERIAL] = {}
    editor = _attach_editor_runtime(config_entry, coord)
    coord.schedule_sync.async_add_listener(editor.sync_from_coordinator)
    notify = Mock()
    editor.async_add_listener(notify)
    save = EvseScheduleSaveButton(coord, config_entry, RANDOM_SERIAL)

    assert not save.available
    coord.client.get_schedules = AsyncMock(return_value={"slots": []})
    try:
        await coord.schedule_sync.async_refresh(serials=[RANDOM_SERIAL])
        notify.assert_called_once_with()
        assert save.available
    finally:
        await coord.schedule_sync.async_stop()


@pytest.mark.parametrize("response", [{}, {"data": {"id": "slot-1"}}])
async def test_evse_create_cannot_select_an_unconfirmed_or_existing_slot(
    hass, config_entry, coordinator_factory, response
):
    from homeassistant.exceptions import ServiceValidationError

    coord = coordinator_factory()
    slots = _prepare_evse_schedule_coord(coord)
    sn = RANDOM_SERIAL
    slots[sn] = {"slot-1": slots[sn]["slot-1"]}
    async with _synced_editor(hass, coord, config_entry, slots) as (sync, editor):
        editor.select_schedule(sn, NEW_SCHEDULE_OPTION)
        editor.set_edit_day(sn, "mon", True)
        editor.set_edit_time(sn, "start_time", dt_time(21))
        editor.set_edit_limit(sn, 10)
        old_slots = list(slots[sn].values())
        coord.client.create_schedule.return_value = response
        button = EvseScheduleSaveButton(coord, config_entry, sn)
        if response:
            with pytest.raises(ServiceValidationError):
                await button.async_press()
        else:
            await button.async_press()
        submitted = coord.client.create_schedule.await_args.args[1]
        assert editor.is_creating(sn)
        assert list(sync._slot_cache[sn].values()) == old_slots
        coord.client.get_schedules.return_value = {"slots": old_slots}
        await sync.async_refresh(serials=[sn])
        assert editor.is_creating(sn)
        assert editor.form_state(sn).limit == 10
        coord.client.patch_schedule.assert_not_awaited()
        if not response:
            coord.client.get_schedules.return_value = {"slots": [*old_slots, submitted]}
            await sync.async_refresh(serials=[sn])
            assert editor.current_selection(sn) == submitted["id"]


async def test_evse_schedule_select_schedules_follow_scheduler_reads(
    hass, config_entry, coordinator_factory
) -> None:
    coord = coordinator_factory()
    slots = _prepare_evse_schedule_coord(coord)
    sn = RANDOM_SERIAL
    day_slot = slots[sn]["slot-1"]
    night_slot = {
        "id": "slot-night",
        "startTime": "21:00",
        "endTime": "06:00",
        "days": [1, 2, 3, 4, 5, 6, 7],
        "scheduleType": "CUSTOM",
        "enabled": False,
        "chargingLevelAmp": 16,
    }
    async with _synced_editor(hass, coord, config_entry, {}) as (sync, editor):
        schedule_select = EvseScheduleSelect(coord, config_entry, sn)
        # The attribute reaches the recorder's exclusion list, not only the class.
        assert "schedules" in (
            schedule_select._Entity__combined_unrecorded_attributes  # noqa: SLF001
        )
        assert schedule_select.extra_state_attributes == {"schedules": None}

        # An optimistic cache write, as after creating a schedule while the first
        # read failed, is not a complete schedule list.
        sync._slot_cache.setdefault(sn, {})["slot-new"] = dict(
            night_slot
        )  # noqa: SLF001
        assert schedule_select.extra_state_attributes == {"schedules": None}

        notifications: list[bool] = []
        unsub = editor.async_add_listener(lambda: notifications.append(True))
        coord.client.get_schedules.return_value = {"slots": [day_slot, night_slot]}
        await sync.async_refresh(serials=[sn])
        assert notifications
        assert schedule_select.extra_state_attributes == {
            "schedules": [
                {
                    "slot_id": "slot-1",
                    "schedule_type": "CUSTOM",
                    "start_time": "08:00",
                    "end_time": "09:30",
                    "limit": 24,
                    "days": [1, 3, 5],
                    "enabled": True,
                },
                {
                    "slot_id": "slot-night",
                    "schedule_type": "CUSTOM",
                    "start_time": "21:00",
                    "end_time": "06:00",
                    "limit": 16,
                    "days": [1, 2, 3, 4, 5, 6, 7],
                    "enabled": False,
                },
            ]
        }

        # Enabling a schedule in the Enphase app reaches the attribute on the next read.
        notifications.clear()
        coord.client.get_schedules.return_value = {
            "slots": [day_slot, dict(night_slot, enabled=True)]
        }
        await sync.async_refresh(serials=[sn])
        assert notifications
        schedules = schedule_select.extra_state_attributes["schedules"]
        assert [schedule["enabled"] for schedule in schedules] == [True, True]
        unsub()

    coord.schedule_sync = None
    assert schedule_select.extra_state_attributes == {"schedules": None}

    schedule_select._editor = None  # noqa: SLF001
    assert schedule_select.extra_state_attributes == {}


async def test_evse_schedule_select_schedules_notify_when_first_read_is_empty(
    hass, config_entry, coordinator_factory
) -> None:
    coord = coordinator_factory()
    _prepare_evse_schedule_coord(coord)
    sn = RANDOM_SERIAL
    async with _synced_editor(hass, coord, config_entry, {}) as (sync, editor):
        schedule_select = EvseScheduleSelect(coord, config_entry, sn)
        assert schedule_select.extra_state_attributes == {"schedules": None}

        notifications: list[bool] = []
        unsub = editor.async_add_listener(lambda: notifications.append(True))
        coord.client.get_schedules.return_value = {"slots": []}
        await sync.async_refresh(serials=[sn])
        assert notifications
        assert schedule_select.extra_state_attributes == {"schedules": []}
        unsub()


async def test_evse_schedule_select_schedules_omit_limit_the_slot_does_not_report(
    hass, config_entry, coordinator_factory
) -> None:
    coord = coordinator_factory()
    slots = _prepare_evse_schedule_coord(coord)
    sn = RANDOM_SERIAL
    reported = slots[sn]["slot-1"]
    unreported = {
        key: value
        for key, value in dict(reported, id="slot-2", startTime="22:00").items()
        if key not in ("chargingLevel", "chargingLevelAmp")
    }
    async with _synced_editor(hass, coord, config_entry, {}) as (sync, editor):
        schedule_select = EvseScheduleSelect(coord, config_entry, sn)
        coord.client.get_schedules.return_value = {"slots": [reported, unreported]}
        await sync.async_refresh(serials=[sn])
        schedules = schedule_select.extra_state_attributes["schedules"]
        assert [schedule["limit"] for schedule in schedules] == [24, None]
        # The editor and its option labels keep the charger default for that slot.
        unreported_record = editor.get_schedule(sn, "slot-2")
        assert unreported_record is not None
        assert unreported_record.limit == 20
