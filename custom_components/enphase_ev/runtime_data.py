"""Define runtime objects stored on Home Assistant config entries."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry, ConfigEntryState

from .const import DOMAIN
from .api_models import ALL_LIVE_FIELDS
from .live_status import LiveStatusRuntime
from .runtime_helpers import coerce_optional_text

if TYPE_CHECKING:  # pragma: no cover
    from homeassistant.core import HomeAssistant

    from .activity import ActivityPublisher
    from .api_models import LivePowerReading, LivePowerSample, LiveStatusFrame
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

    def configure_live_meters(
        self, *, battery: bool, consumption: bool, grid: bool
    ) -> None:
        """Align frame validation and listener readiness with the site meters."""
        fields = set(ALL_LIVE_FIELDS)
        if not battery:
            fields = {"solar_w"}
            if consumption:
                fields.add("home_w")
            if grid:
                fields.add("grid_w")
        required = frozenset(fields)
        if (client := getattr(self.coordinator, "client", None)) is not None:
            client.live_power_fields = required
        self.live_status.configure_fields(required)

    def start_live_power(self, hass: HomeAssistant) -> bool:
        """Start the entry's stream for the selected gateway."""
        coordinator = self.coordinator
        serial = coordinator.inventory_view.primary_gateway_serial()
        stream = coordinator.client.stream_live_power
        if chargers := self.live_status.charger_serials:
            stream = partial(
                stream,
                charger_serials=chargers,
                meter_requests=self._live_charger_meter_requests(chargers),
                receive_charger=self.live_status.receive_live_charger,
            )
        return serial is not None and self.live_status.start_live_power(
            hass, stream, serial
        )

    def _live_charger_meter_requests(self, serials: tuple[str, ...]) -> frozenset[str]:
        """Request MeterValues on the regional path used by the homeowner app."""
        coordinator = self.coordinator
        country = (
            coerce_optional_text(coordinator.battery_country_code)
            or coerce_optional_text(
                coordinator.inventory_state.cloud_metadata.get("country")
            )
            or ""
        ).upper()
        if coordinator.battery_is_emea is not True and country not in {
            "AU",
            "AUS",
            "AUSTRALIA",
            "NZ",
            "NZL",
            "NEW ZEALAND",
        }:
            return frozenset()
        data = coordinator.data or {}
        return frozenset(
            serial
            for serial in serials
            if (charger := data.get(serial))
            and charger.get("mqtt_plugged", charger.get("plugged")) is True
        )

    async def read_live_power_sample(
        self, gateway: str, publish: Callable[[LivePowerReading], None]
    ) -> LiveStatusFrame | LivePowerSample | None:
        """Read charger topics at the same cadence while an EV is charging."""
        coordinator = self.coordinator
        data = coordinator.data or {}
        active = tuple(
            serial
            for serial in self.live_status.charger_serials
            if (charger := data.get(serial))
            and charger.get("mqtt_charging", charger.get("actual_charging")) is True
        )
        if active:
            return await coordinator.client.read_live_power_with_chargers(
                gateway,
                active,
                meter_requests=self._live_charger_meter_requests(active),
                publish=publish,
            )
        interval = coordinator.update_interval
        return await coordinator.client.read_live_power_sample(
            gateway, interval_s=interval.total_seconds() if interval else 0.0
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
