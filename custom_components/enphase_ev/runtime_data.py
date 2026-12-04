"""Define runtime objects stored on Home Assistant config entries."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry, ConfigEntryState

from .const import DOMAIN
from .live_status import LiveStatusRuntime

if TYPE_CHECKING:  # pragma: no cover
    from homeassistant.core import HomeAssistant

    from .activity import ActivityPublisher
    from .battery_schedule_editor import BatteryScheduleEditorManager
    from .coordinator import EnphaseCoordinator
    from .evse_schedule_editor import EvseScheduleEditorManager
    from .evse_firmware import EvseFirmwareDetailsManager
    from .firmware_catalog import FirmwareCatalogManager
    from .gateway_software_update import GatewaySoftwareUpdateManager
    from .weather import EnphaseWeatherCoordinator


@dataclass(slots=True)
class EnphaseRuntimeData:
    """Runtime objects attached to a loaded config entry."""

    coordinator: EnphaseCoordinator
    live_status: LiveStatusRuntime = field(
        default_factory=LiveStatusRuntime, init=False
    )
    activity_publisher: ActivityPublisher | None = None
    firmware_catalog: FirmwareCatalogManager | None = None
    evse_firmware_details: EvseFirmwareDetailsManager | None = None
    gateway_software_update: GatewaySoftwareUpdateManager | None = None
    battery_schedule_editor: BatteryScheduleEditorManager | None = None
    evse_schedule_editor: EvseScheduleEditorManager | None = None
    weather_coordinator: EnphaseWeatherCoordinator | None = None
    weather_discovery_task: asyncio.Task[None] | None = None
    reload_suppression_count: int = 0
    internal_data_updates: list[dict[str, tuple[bool, Any]]] = field(
        default_factory=list, repr=False
    )
    applied_data: dict[str, Any] | None = None
    applied_options: dict[str, Any] | None = None
    preserve_for_reload: bool = False
    unload_task: asyncio.Task[bool] | None = field(default=None, repr=False)
    update_listener_lock: asyncio.Lock = field(
        default_factory=asyncio.Lock,
        repr=False,
    )

    def mark_internal_data_update(
        self, before: dict[str, Any], after: dict[str, Any]
    ) -> None:
        """Remember only fields changed by integration-owned persistence."""
        self.internal_data_updates.append(
            {
                key: (key in after, after.get(key))
                for key in before.keys() | after.keys()
                if (key in before, before.get(key)) != (key in after, after.get(key))
            }
        )
        self.reload_suppression_count += 1

    def unmark_internal_data_update(self) -> None:
        """Undo the last synchronous persistence attempt when it failed."""
        if self.internal_data_updates:
            self.internal_data_updates.pop()
        self.reload_suppression_count = max(0, self.reload_suppression_count - 1)

    def consume_internal_data_updates(self) -> None:
        """Advance applied data without swallowing concurrent user changes."""
        if self.applied_data is not None:
            for changes in self.internal_data_updates:
                for key, (present, value) in changes.items():
                    if present:
                        self.applied_data[key] = value
                    else:
                        self.applied_data.pop(key, None)
        self.internal_data_updates.clear()
        self.reload_suppression_count = 0

    def start_live_power(self, hass: HomeAssistant) -> bool:
        """Start the entry's stream for the selected gateway."""
        serial = self.coordinator.inventory_view.primary_gateway_serial()
        return serial is not None and self.live_status.start_live_power(
            hass, self.coordinator.client.stream_live_power, serial
        )

    def sync_live_status_gateway(self) -> None:
        """Refresh the source identity for live and scheduled readings."""
        self.live_status.sync_gateway(
            lambda: self.coordinator.inventory_view.primary_gateway_serial()
        )

    async def async_stop_weather(self) -> None:
        """Stop and release the optional weather child coordinator."""

        task = self.weather_discovery_task
        self.weather_discovery_task = None
        try:
            if isinstance(task, asyncio.Task) and not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
        finally:
            coordinator = self.weather_coordinator
            self.weather_coordinator = None
            if coordinator is not None:
                coordinator.mark_stopped()


type EnphaseConfigEntry = ConfigEntry[EnphaseRuntimeData]


def get_runtime_data(entry: EnphaseConfigEntry) -> EnphaseRuntimeData:
    """Return runtime data for a loaded config entry."""

    runtime_data = getattr(entry, "runtime_data", None)
    if isinstance(runtime_data, EnphaseRuntimeData):
        return runtime_data

    # Home Assistant only populates runtime_data while the config entry is loaded.
    raise RuntimeError(f"Missing runtime data for entry {entry.entry_id}")


def iter_coordinators(
    hass: HomeAssistant, *, site_ids: set[str] | None = None
) -> list[EnphaseCoordinator]:
    """Return coordinators from loaded config entries."""

    coordinators: list[EnphaseCoordinator] = []
    seen: set[str] = set()
    for entry in hass.config_entries.async_entries(DOMAIN):
        runtime_data = loaded_runtime_data(entry)
        if runtime_data is None:
            continue
        coord = runtime_data.coordinator
        site_id = str(getattr(coord, "site_id", ""))
        if site_ids and site_id not in site_ids:
            continue
        # Multiple entries can reference the same Enphase site during reload workflows.
        if site_id in seen:
            continue
        seen.add(site_id)
        coordinators.append(coord)
    return coordinators


def loaded_runtime_data(entry: EnphaseConfigEntry) -> EnphaseRuntimeData | None:
    """Return action-routing state only while the entry is actually loaded."""

    if entry.state is not ConfigEntryState.LOADED or entry.disabled_by is not None:
        return None
    runtime_data = getattr(entry, "runtime_data", None)
    return runtime_data if isinstance(runtime_data, EnphaseRuntimeData) else None
