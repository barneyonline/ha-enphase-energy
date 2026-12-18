"""Site-owned battery-to-EV preferences with serialized, verified updates."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from http import HTTPStatus
import time
from typing import TYPE_CHECKING

from aiohttp import ClientResponseError
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from .const import DOMAIN
from .api_client.common import (
    check_evse_write_authority,
    evse_paired_write_scope,
    evse_write_readback_scope,
)
from .api_client.errors import EnlightenReadSuperseded

EV_BATTERY_PREFERENCE_CONTROL = "ev_battery_preference"

if TYPE_CHECKING:
    from .battery_runtime import BatteryRuntime


@dataclass(frozen=True)
class EVBatteryPreference:
    enabled: bool
    limit: int
    minimum: int


@dataclass(frozen=True, slots=True)
class EVBatteryPreferenceSnapshot:
    seen: bool = False
    supported: bool | None = None
    value: EVBatteryPreference | None = None


def _ev_preference_fields(data: object) -> dict[str, object] | None:
    devices = data.get("devices") if isinstance(data, dict) else None
    evse = devices.get("iqEvse") if isinstance(devices, dict) else None
    return evse if isinstance(evse, dict) else None


def _parse_ev_preference(
    fields: dict[str, object] | None,
) -> EVBatteryPreference | None:
    if fields is None:
        return None
    enabled = fields.get("useBatteryForEVSE")
    limit = fields.get("batteryLimit")
    minimum = fields.get("minBatteryLimit")
    if type(enabled) is not bool or type(limit) is not int or type(minimum) is not int:
        return None
    if not 0 <= minimum <= 100 or not 0 <= limit <= 100:
        return None
    if limit < minimum and (enabled or limit != 0):
        return None
    return EVBatteryPreference(enabled, limit, minimum)


class EVBatteryPreferences:
    """Keep site ownership once discovered, including during failed reads."""

    def __init__(self, runtime: BatteryRuntime) -> None:
        self.runtime = runtime
        self.value: EVBatteryPreference | None = None
        self.seen = False
        self._site_supported: bool | None = None
        self._settings_supported: bool | None = None
        self.generation = 0
        self._lock = asyncio.Lock()

    def observe(self, payload: object) -> None:
        self._observe_settings_data(self.runtime.battery_settings_data(payload))

    def _observe_settings_data(self, data: dict[str, object] | None) -> None:
        fields = _ev_preference_fields(data)
        self.value = _parse_ev_preference(fields)
        tracker = getattr(self.runtime.coordinator, "control_updates", None)
        if self.value is not None and tracker is not None:
            # A late settings read can change the confirmed value after a failed write.
            tracker.record_confirmed_values(
                (EV_BATTERY_PREFERENCE_CONTROL, None), {"enabled": self.value.enabled}
            )
        if data is None:
            return
        flag = data.get("isUseBatteryForEVSESupported")
        if type(flag) is bool:
            self._settings_supported = flag
        elif self.value is not None and self._settings_supported is None:
            self._settings_supported = True
        if flag is True or (fields is not None and "useBatteryForEVSE" in fields):
            self._mark_seen()

    @property
    def supported(self) -> bool | None:
        if self._site_supported is False or self._settings_supported is False:
            return False
        return self._site_supported or self._settings_supported

    @property
    def snapshot(self) -> EVBatteryPreferenceSnapshot:
        return EVBatteryPreferenceSnapshot(self.seen, self.supported, self.value)

    def observe_site_capabilities(self, data: dict[str, object]) -> None:
        flag = data.get("isUseBatteryForEVSESupported")
        if type(flag) is bool:
            self._site_supported = flag
            if flag:
                self._mark_seen()

    def _mark_seen(self) -> None:
        if self.seen:
            return
        self.seen = True
        snapshot = getattr(self.runtime.coordinator, "discovery_snapshot", None)
        if snapshot is not None:
            snapshot.schedule_save()

    @property
    def displayed_enabled(self) -> bool:
        if self.runtime.ai_optimisation_active:
            return self.available
        return self.value is not None and self.value.enabled

    @property
    def displayed_limit(self) -> int | None:
        if self.runtime.ai_optimisation_active:
            # AI manages EV discharge down to the battery reserve.
            return self.runtime.ai_optimisation_settings.reserve
        if self.value is not None and self.value.limit >= self.value.minimum:
            return self.value.limit
        # Zero below the allowed range denotes a disabled preference.
        return None

    @property
    def displayed_minimum(self) -> int:
        if self.runtime.ai_optimisation_active or self.value is None:
            return 0
        return self.value.minimum

    @property
    def available(self) -> bool:
        if self.supported is False:
            return False
        if self.runtime.ai_optimisation_active:
            return self.supported is True
        coord = self.runtime.coordinator
        return bool(
            self.value is not None
            and coord.battery_write_access_confirmed
            and coord.battery_system_task is not True
        )

    @property
    def update_in_progress(self) -> bool:
        """Report an in-flight Settings read or preference write."""
        return self._lock.locked()

    def require_write_capability(self) -> None:
        """Confirm the charger can still use the site battery preference."""
        self.runtime.assert_ai_managed_settings_writable()
        if not self.available:
            raise ServiceValidationError(
                "Battery-to-EV preferences are unavailable.",
                translation_domain=DOMAIN,
                translation_key="battery_settings_updates_unavailable",
            )

    def _observe_manual_write_settings(
        self, payload: object, read_generation: int, started: float
    ) -> EVBatteryPreference | None:
        """Apply fresh settings and check that the manual preference can be written."""
        if read_generation != self.runtime.profile_read_generation:
            return None
        self.runtime._apply_battery_permission_payload(
            payload, settings_read_started=started
        )
        data = self.runtime.battery_settings_data(payload)
        self._observe_settings_data(data)
        if (
            data is not None
            and self.runtime.normalize_battery_profile_key(data.get("profile"))
            == "ai_optimisation"
        ):
            self.runtime.apply_battery_settings_readback(
                payload, requested_mono=started
            )
            return None
        if self.runtime.ai_optimisation_blocks_writes or not self.available:
            return None
        return self.value

    @asynccontextmanager
    async def _write_scope(self, enabled: bool | None) -> AsyncIterator[None]:
        """Serialize paired settings and publish switch intent only for toggles."""
        async with self._lock:
            self.runtime.assert_ai_managed_settings_writable()
            coord = self.runtime.coordinator
            tracker = getattr(coord, "control_updates", None)
            if enabled is None or tracker is None or not coord.runtime_active:
                yield
                return
            key = (EV_BATTERY_PREFERENCE_CONTROL, None)
            update = tracker.begin(
                *key,
                {"enabled": enabled},
                {"enabled": self.value.enabled if self.value else None},
            )
            verified = False
            try:
                yield
                verified = coord.runtime_active
            finally:
                if tracker.is_submitting(key, update):
                    tracker.finish(
                        key, update, failed=not verified, acknowledged=verified
                    )

    async def async_update(
        self, *, enabled: bool | None = None, limit: float | None = None
    ) -> None:
        """Read companions inside the lock and expose only authoritative state."""
        async with self._write_scope(enabled):
            coord = self.runtime.coordinator
            try:
                with evse_write_readback_scope(require_capability=False):
                    await self.runtime.async_ensure_battery_write_access_confirmed()
            except EnlightenReadSuperseded as err:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="charger_status_unavailable",
                ) from err
            self.generation += 1
            try:
                read_generation = self.runtime.profile_read_generation
                started = time.monotonic()
                with evse_write_readback_scope(require_capability=False):
                    payload = await coord.client.battery_settings_details()
                self.runtime.storm_guard_stuck_profile.note_settings(payload, started)
                current = self._observe_manual_write_settings(
                    payload, read_generation, started
                )
                if current is None:
                    raise ServiceValidationError(
                        "Battery-to-EV preferences are unavailable.",
                        translation_domain=DOMAIN,
                        translation_key="battery_settings_updates_unavailable",
                    )
                target_enabled = current.enabled if enabled is None else enabled
                target_limit = current.limit if limit is None else limit
                # The captured disabled sentinel is not an enabled threshold.
                if enabled is True and limit is None and current.limit == 0:
                    target_limit = current.minimum
                if (
                    isinstance(target_limit, bool)
                    or not float(target_limit).is_integer()
                    or not 0 <= target_limit <= 100
                    or (
                        target_limit < current.minimum
                        and (target_enabled or limit is not None)
                    )
                ):
                    raise ServiceValidationError(
                        f"EV battery threshold must be a whole percentage between {current.minimum} and 100.",
                        translation_domain=DOMAIN,
                        translation_key="ev_battery_limit_range",
                        translation_placeholders={
                            "minimum": str(current.minimum),
                            "maximum": "100",
                        },
                    )
                expected = EVBatteryPreference(
                    target_enabled, int(target_limit), current.minimum
                )
                check_evse_write_authority()

                def require_companion() -> None:
                    latest = self.value
                    if latest is None or (
                        (enabled is None and latest.enabled != current.enabled)
                        or (limit is None and latest.limit != current.limit)
                    ):
                        raise ServiceValidationError(
                            translation_domain=DOMAIN,
                            translation_key="ev_battery_update_unconfirmed",
                        )

                try:
                    with evse_paired_write_scope(require_companion):
                        response = await coord.client.set_ev_battery_preference(
                            enabled=expected.enabled, limit=expected.limit
                        )
                except ClientResponseError as err:
                    if err.status != HTTPStatus.BAD_REQUEST:
                        raise
                    self.value = None
                    raise ServiceValidationError(
                        translation_domain=DOMAIN,
                        translation_key="ev_battery_update_unconfirmed",
                    ) from err
                data = response.get("data")
                if (
                    response.get("type") != "iqevse-battery-preference"
                    or not isinstance(data, dict)
                    or data.get("message") != "success"
                ):
                    raise HomeAssistantError(
                        "Enphase did not acknowledge the battery-to-EV update.",
                        translation_domain=DOMAIN,
                        translation_key="ev_battery_update_unconfirmed",
                    )
                if getattr(coord, "runtime_active", True) is False:
                    return
                started = time.monotonic()
                try:
                    with evse_write_readback_scope():
                        readback = await coord.client.battery_settings_details()
                except EnlightenReadSuperseded:
                    if getattr(coord, "runtime_active", True) is False:
                        return
                    raise
                confirmed = self._observe_manual_write_settings(
                    readback, read_generation, started
                )
                if confirmed is None or (confirmed.enabled, confirmed.limit) != (
                    expected.enabled,
                    expected.limit,
                ):
                    raise HomeAssistantError(
                        "Battery-to-EV update was not confirmed by fresh settings. Refresh before retrying.",
                        translation_domain=DOMAIN,
                        translation_key="ev_battery_update_unconfirmed",
                    )
            except ServiceValidationError:
                raise
            except EnlightenReadSuperseded as err:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="charger_status_unavailable",
                ) from err
            except (Exception, asyncio.CancelledError):
                # A failure can follow an accepted write. Do not report cached success.
                self.value = None
                raise
            finally:
                self.generation += 1
                coord.publish_runtime_state_update("ev_battery_preferences")


def preferences_for(coord: object) -> EVBatteryPreferences | None:
    """Compatibility accessor for coordinators without this optional capability."""
    runtime = getattr(coord, "battery_runtime", None)
    preferences = getattr(runtime, "ev_preferences", None)
    return preferences if isinstance(preferences, EVBatteryPreferences) else None
