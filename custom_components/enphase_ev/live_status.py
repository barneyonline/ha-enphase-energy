"""Bounded Live Status trials and their display snapshot."""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Awaitable, Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

import aiohttp

from .api_client.errors import Unauthorized
from .api_models import (
    LIVE_STATUS_FIELDS as LIVE_STATUS_FIELDS,
    ALL_LIVE_FIELDS,
    LiveChargerPower,
    LivePowerReading,
    LivePowerSample,
    LiveStatusFrame,
    LiveStatusFrameRejection,
    LiveStatusObservation,
)
from .battery_grid_helpers import normalize_grid_mode_status_value
from .cloud_retry import live_status_retry_delay

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant, State

LIVE_STATUS_FRESHNESS_S = 5
_MAX_CAPTURE_FRAMES = 60
_DISPLAY_UPDATE_INTERVAL_S = 1
_LIVE_POWER_START_TIMEOUT_S = 25
_MQTT_SAMPLE_MAX_AGE_INTERVALS = 2
_LIVE_CHARGER_FRESHNESS_S = 25
_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class PollingComparison:
    """A settled HA state with independently sourced cloud metadata."""

    state: State
    battery_received_at: datetime | None = None
    charge_aggregation: str | None = None


@dataclass(frozen=True, slots=True)
class LiveStatusSensorListener:
    write_state: Callable[[], None]
    read_polled: Callable[[], PollingComparison | None]
    entity_id: Callable[[], str] | None


class LiveStatusRuntime:
    """Own Live Status for one loaded entry alongside normal polling."""

    def __init__(self) -> None:
        self._required_fields = ALL_LIVE_FIELDS
        self._snapshot: LiveStatusFrame | None = None
        self._sample: LiveStatusFrame | None = None
        self._sample_gateway: str | None = None
        self._sample_expiry: asyncio.TimerHandle | None = None
        self._sample_timer: asyncio.TimerHandle | None = None
        self._sample_task: asyncio.Task[None] | None = None
        self._sample_relay_ready: asyncio.Event | None = None
        self._sample_tick: Callable[[], None] | None = None
        self._sample_set_interval: Callable[[timedelta], None] | None = None
        self._listeners: dict[str, LiveStatusSensorListener] = {}
        self._session_listeners: set[Callable[[], None]] = set()
        self._mode_listeners: set[Callable[[], None]] = set()
        self._charger_listeners: dict[str, Callable[[], None]] = {}
        self._charger_samples: dict[str, LiveChargerPower] = {}
        self._charger_sample_expiries: dict[str, tuple[float, asyncio.TimerHandle]] = {}
        self._live_chargers: dict[str, LiveChargerPower] = {}
        self._charger_expiry: dict[str, asyncio.TimerHandle] = {}
        self._frames: deque[LiveStatusFrame] = deque(maxlen=_MAX_CAPTURE_FRAMES)
        self._rejections: deque[LiveStatusFrameRejection] = deque(
            maxlen=_MAX_CAPTURE_FRAMES
        )
        self._received = 0
        self._rejected = 0
        self._capture_gateway: str | None = None
        self._observed_battery_charge = False
        self._observed_grid_import = False
        self._task: asyncio.Task[None] | None = None
        self._expiry: asyncio.TimerHandle | None = None
        self._display_update: asyncio.TimerHandle | None = None
        self._pending_frame: LiveStatusFrame | None = None
        self._next_display_update = 0.0
        self._session = 0
        self._session_gateway: str | None = None
        self._status = "idle"
        self._live_power_active = False
        self._live_power_ends_at: datetime | None = None
        self._notified_source = "polling"
        self._unloading_platforms = False
        self._deferred_fallback = False

    @property
    def snapshot(self) -> LiveStatusFrame | None:
        """Return the current frame selected for the available display entities."""
        return self._snapshot or self._sample

    @property
    def source(self) -> str:
        """Identify the active display source."""
        if self._snapshot is not None:
            return "live_status"
        return "mqtt_sample" if self._sample is not None else "polling"

    @property
    def live_power_active(self) -> bool:
        """Indicate whether an on-demand Live Power session is active."""
        return self._live_power_active

    @property
    def live_power_ends_at(self) -> datetime | None:
        """Expose the current on-demand session deadline."""
        return self._live_power_ends_at

    def configure_fields(self, fields: frozenset[str]) -> None:
        """Invalidate the old frame when discovery changes the meter requirements."""
        if fields == self._required_fields:
            return
        self._required_fields = fields
        self._capture_gateway = None
        self._observed_battery_charge = False
        self._observed_grid_import = False
        self._clear_sample()
        if self._session_gateway is not None:
            assert self._task is not None
            self._task.cancel()
            self._end_session("meters_changed")
        self.notify_session()
        self.prime_sampling()

    @property
    def sensors_ready(self) -> bool:
        """Require every discovered power sensor, even when one was disabled."""
        return self._required_fields <= {
            LIVE_STATUS_FIELDS[key] for key in self._listeners
        }

    def frame_for(self, key: str) -> LiveStatusFrame | None:
        """Exclude provisional listeners after inventory rules out their meter."""
        return (
            self.snapshot if LIVE_STATUS_FIELDS[key] in self._required_fields else None
        )

    @property
    def sampling_enabled(self) -> bool:
        """Return whether the entry enabled scheduled MQTT readings."""
        return self._sample_tick is not None

    @property
    def mode_snapshot(self) -> LiveStatusFrame | None:
        """Use operational readings, excluding diagnostic-only captures."""
        # A diagnostic overlay must neither supply relay data nor relabel an
        # older scheduled reading with the overlay's live timestamp/source.
        if self._snapshot is not None and not self.live_power_active:
            return None
        return self.snapshot

    @property
    def grid_mode_snapshot(self) -> tuple[str, LiveStatusFrame] | None:
        """Return the meter frame and its usable relay mode for display."""
        if (frame := self.mode_snapshot) is not None:
            if (mode := normalize_grid_mode_status_value(frame.grid_relay)) is not None:
                return mode, frame
        return None

    @property
    def covers_grid_mode_read(self) -> bool:
        """Defer routine relay requests during Live Power or with a usable sample."""
        return self.live_power_active or self.grid_mode_snapshot is not None

    async def async_wait_for_sample(self) -> bool:
        """Wait for a usable relay or the end of the bounded shared read."""
        task = self._sample_task
        ready = self._sample_relay_ready
        if task is None or task.done() or ready is None:
            return False
        await ready.wait()
        return True

    def subscribe_modes(self, write_state: Callable[[], None]) -> Callable[[], None]:
        """Publish Battery Mode and Grid Mode alongside the power entities."""
        self._mode_listeners.add(write_state)
        return lambda: self._mode_listeners.discard(write_state)

    @property
    def charger_serials(self) -> tuple[str, ...]:
        """Return the chargers with a loaded charging power entity."""
        return tuple(self._charger_listeners)

    def subscribe_charger(
        self, serial: str, write_state: Callable[[], None]
    ) -> Callable[[], None]:
        """Publish MQTT charger readings only to their existing sensors."""
        self._charger_listeners[serial] = write_state

        def remove() -> None:
            if self._charger_listeners.get(serial) is write_state:
                self._charger_listeners.pop(serial)
                self._clear_charger_sample(serial)
                self._expire_live_charger(serial)

        return remove

    def charger_reading(
        self, serial: str, *, idle_reported_at_ts: object = None
    ) -> tuple[str, LiveChargerPower] | None:
        """Return a current charger measurement and its own display source."""
        if (reading := self._live_chargers.get(serial)) is not None:
            return "live_status", reading
        if (reading := self._charger_samples.get(serial)) is not None:
            if (
                isinstance(idle_reported_at_ts, (int, float))
                and idle_reported_at_ts > reading.received_at.timestamp()
            ):
                return None
            return "mqtt_sample", reading
        return None

    def receive_live_charger(self, reading: LiveChargerPower) -> None:
        """Keep charger freshness separate from the faster site meter updates."""
        serial = reading.serial
        if not self.live_power_active or serial not in self._charger_listeners:
            return
        if (expiry := self._charger_expiry.get(serial)) is not None:
            expiry.cancel()
        self._live_chargers[serial] = reading
        self._charger_expiry[serial] = asyncio.get_running_loop().call_later(
            _LIVE_CHARGER_FRESHNESS_S,
            self._expire_live_charger,
            serial,
        )
        self._publish_chargers((serial,))

    def _expire_live_charger(self, serial: str) -> None:
        if (expiry := self._charger_expiry.pop(serial, None)) is not None:
            expiry.cancel()
        if self._live_chargers.pop(serial, None) is not None:
            self._publish_chargers((serial,))

    def _publish_chargers(self, serials: Iterable[str]) -> None:
        for serial in serials:
            if (write := self._charger_listeners.get(serial)) is not None:
                if self._unloading_platforms:
                    self._deferred_fallback = True
                else:
                    write()

    def invalidate_grid_relay(self) -> None:
        """Prefer a completed dedicated relay read over earlier meter frames."""

        def without_relay(frame: LiveStatusFrame | None) -> LiveStatusFrame | None:
            if frame is not None and frame.grid_relay is not None:
                return replace(frame, grid_relay=None)
            return frame

        self._sample = without_relay(self._sample)
        self._snapshot = without_relay(self._snapshot)
        self._pending_frame = without_relay(self._pending_frame)
        self._publish_modes()

    @property
    def sensor_entity_ids(self) -> dict[str, str]:
        """Return the current sensor entity IDs for the dashboard card."""
        return {
            LIVE_STATUS_FIELDS[key]: listener.entity_id()
            for key, listener in self._listeners.items()
            if listener.entity_id is not None
            and LIVE_STATUS_FIELDS[key] in self._required_fields
        }

    def subscribe_session(self, write_state: Callable[[], None]) -> Callable[[], None]:
        """Notify the switch when the live session or its sensors change."""
        self._session_listeners.add(write_state)
        return lambda: self._session_listeners.discard(write_state)

    def notify_session(self) -> None:
        """Publish switch status without requesting a fresh poll."""
        self._notified_source = self.source
        for write_state in self._session_listeners:
            write_state()

    def subscribe(
        self,
        key: str,
        write_state: Callable[[], None],
        read_polled: Callable[[], PollingComparison | None],
        *,
        entity_id: Callable[[], str] | None = None,
    ) -> Callable[[], None]:
        """Listen only while the existing entity is available for publication."""
        listener = LiveStatusSensorListener(write_state, read_polled, entity_id)
        self._listeners[key] = listener
        self.notify_session()
        self.prime_sampling()

        def remove() -> None:
            if self._listeners.get(key) is not listener:
                return
            del self._listeners[key]
            self._clear_sample()
            if self._task is not None and self._status in {"capturing", "displaying"}:
                if not self._task.cancelling():
                    self._task.cancel()
                self._end_session(
                    "entity_removed", defer_fallback=self._unloading_platforms
                )
            self.notify_session()

        return remove

    @contextmanager
    def defer_removal_fallback(self) -> Iterator[None]:
        """Let Core finish platform removal before publishing to survivors."""
        self._unloading_platforms = True
        try:
            yield
        except BaseException:
            if self._deferred_fallback:
                self._publish()
                self._unloading_platforms = False
                self._publish_chargers(self._charger_listeners)
            raise
        finally:
            self._unloading_platforms = False
            self._deferred_fallback = False

    def polled_state(self, key: str) -> State | None:
        """Read the existing polled estimate while HA publishes live states."""
        comparison = self._listeners[key].read_polled()
        return comparison.state if comparison is not None else None

    def has_capture_evidence(self, serial: str) -> bool:
        """Check the two directions that still need live evidence on a pilot site."""
        return (
            serial == self._capture_gateway
            and self._observed_battery_charge
            and self._observed_grid_import
        )

    def sync_gateway(self, read_gateway: Callable[[], str | None]) -> None:
        """Discard readings from a gateway that is no longer selected."""
        if self._sample_gateway or self._session_gateway or self._capture_gateway:
            serial = read_gateway()
            if self._sample_gateway is not None and self._sample_gateway != serial:
                self._clear_sample()
            if self._session_gateway is not None and self._session_gateway != serial:
                assert self._task is not None
                if not self._task.cancelling():
                    self._task.cancel()
                self._end_session("gateway_changed")
            if self._capture_gateway is not None and self._capture_gateway != serial:
                self._capture_gateway = None
                self._observed_battery_charge = False
                self._observed_grid_import = False
        self.prime_sampling()

    def start_sampling(
        self,
        hass: HomeAssistant,
        gateway_serial: Callable[[], str | None],
        read_sample: Callable[
            [str, Callable[[LivePowerReading], None]],
            Awaitable[LiveStatusFrame | LivePowerSample | None],
        ],
        *,
        interval: timedelta | None,
    ) -> None:
        """Schedule one bounded read at the active polling interval."""
        loop = asyncio.get_running_loop()
        interval_s = interval.total_seconds() if interval is not None else 0.0
        last_tick_at = 0.0
        sampled_at = 0.0
        retry_at = 0.0

        def schedule_expiry() -> None:
            if self._sample_expiry is not None:
                self._sample_expiry.cancel()
            self._sample_expiry = loop.call_at(
                sampled_at + interval_s * _MQTT_SAMPLE_MAX_AGE_INTERVALS,
                self._clear_site_sample,
            )

        def schedule_charger_expiry(serial: str, received_at: float) -> None:
            if (expiry := self._charger_sample_expiries.get(serial)) is not None:
                expiry[1].cancel()
            self._charger_sample_expiries[serial] = (
                received_at,
                loop.call_at(
                    received_at + interval_s * _MQTT_SAMPLE_MAX_AGE_INTERVALS,
                    self._clear_charger_sample,
                    serial,
                ),
            )

        def schedule_next() -> None:
            if self._sample_timer is not None:
                self._sample_timer.cancel()
            self._sample_timer = loop.call_at(
                max(last_tick_at + interval_s, retry_at), tick
            )

        async def sample(serial: str, ready: asyncio.Event) -> None:
            nonlocal retry_at, sampled_at
            seen_chargers: set[str] = set()
            fields = self._required_fields
            published_site: LiveStatusFrame | None = None

            def current() -> bool:
                return (
                    self._sample_tick is tick
                    and self.sensors_ready
                    and fields == self._required_fields
                    and not self._unloading_platforms
                    and serial == gateway_serial()
                )

            def publish(reading: LivePowerReading) -> None:
                nonlocal sampled_at, published_site
                if not current():
                    return
                if isinstance(reading, LiveStatusFrame):
                    if published_site is not None:
                        return
                    published_site = reading
                    sampled_at = loop.time()
                    self._sample_gateway = serial
                    self._sample = reading
                    schedule_expiry()
                    self._publish()
                    if self.grid_mode_snapshot is not None:
                        ready.set()
                elif (
                    reading.serial in self._charger_listeners
                    and reading.serial not in seen_chargers
                ):
                    age = max(
                        0.0,
                        (
                            datetime.now(timezone.utc) - reading.received_at
                        ).total_seconds(),
                    )
                    if age >= interval_s * _MQTT_SAMPLE_MAX_AGE_INTERVALS:
                        return
                    seen_chargers.add(reading.serial)
                    if reading is self._charger_samples.get(reading.serial):
                        return
                    self._sample_gateway = serial
                    self._charger_samples[reading.serial] = reading
                    schedule_charger_expiry(reading.serial, loop.time() - age)
                    self._publish_chargers((reading.serial,))

            try:
                result = await read_sample(serial, publish)
            except (aiohttp.ClientError, OSError, Unauthorized, ValueError) as err:
                if (delay := live_status_retry_delay(err)) is not None:
                    retry_at = loop.time() + delay
                _LOGGER.debug("Live Power sample failed with %s", type(err).__name__)
            else:
                if isinstance(result, LivePowerSample):
                    if result.site is not None:
                        publish(result.site)
                    for reading in result.chargers:
                        publish(reading)
                elif result is not None:
                    publish(result)
                if current():
                    for missed in self._charger_samples.keys() - seen_chargers:
                        self._clear_charger_sample(missed)

        def tick() -> None:
            nonlocal last_tick_at
            self._sample_timer = None
            if (
                interval_s <= 0
                or self._unloading_platforms
                or not self.sensors_ready
                or (serial := gateway_serial()) is None
            ):
                return
            last_tick_at = loop.time()
            schedule_next()
            if (
                loop.time() < retry_at
                or (self._task is not None and not self._task.done())
                or (self._sample_task is not None and not self._sample_task.done())
            ):
                return
            ready = asyncio.Event()
            self._sample_relay_ready = ready
            self._sample_task = hass.async_create_background_task(
                sample(serial, ready), "Enphase Live Power sample", eager_start=False
            )
            self._sample_task.add_done_callback(lambda _task: ready.set())

        def set_interval(new_interval: timedelta) -> None:
            nonlocal interval_s
            interval_s = new_interval.total_seconds()
            if self._sample_timer is None:
                self.prime_sampling()
            else:
                schedule_next()
            if self._sample_expiry is not None:
                schedule_expiry()
            for serial, (received_at, _) in self._charger_sample_expiries.items():
                schedule_charger_expiry(serial, received_at)

        self._sample_tick = tick
        self._sample_set_interval = set_interval
        self.prime_sampling()

    def update_sampling_interval(self, interval: timedelta) -> None:
        """Reschedule enabled MQTT reads when the coordinator changes cadence."""
        if self._sample_set_interval is not None:
            self._sample_set_interval(interval)

    def prime_sampling(self) -> None:
        """Start the first read when sensors and the gateway have been discovered."""
        if self._sample_tick is not None and self._sample_timer is None:
            self._sample_tick()

    def _clear_sample(self) -> None:
        self._sample_gateway = None
        for serial in tuple(self._charger_samples):
            self._clear_charger_sample(serial)
        self._clear_site_sample()

    def _clear_charger_sample(self, serial: str) -> None:
        if (expiry := self._charger_sample_expiries.pop(serial, None)) is not None:
            expiry[1].cancel()
        if self._charger_samples.pop(serial, None) is not None:
            self._publish_chargers((serial,))

    def _clear_site_sample(self) -> None:
        if self._sample_expiry is not None:
            self._sample_expiry.cancel()
            self._sample_expiry = None
        if self._sample is not None:
            self._sample = None
            if self._snapshot is None:
                if self._unloading_platforms:
                    self._deferred_fallback = True
                else:
                    self._publish()

    async def async_stop_sampling(self) -> None:
        """Cancel future reads and await any in-flight read during unload."""
        self._sample_tick = None
        self._sample_set_interval = None
        if self._sample_timer is not None:
            self._sample_timer.cancel()
            self._sample_timer = None
        self._clear_sample()
        if (task := self._sample_task) is not None and not task.done():
            if not task.cancelling():
                task.cancel()
            await asyncio.wait((task,))
        self._sample_task = None
        self._sample_relay_ready = None

    def start_live_power(
        self,
        hass: HomeAssistant,
        stream: Callable[
            [
                str,
                Callable[[LiveStatusObservation], None],
                Callable[[], None],
                Callable[[float], None],
            ],
            Awaitable[None],
        ],
        serial: str,
    ) -> bool:
        """Open an on-demand Live Power session for the site's existing sensors."""
        if self.live_power_active:
            return True
        if not self.sensors_ready or (self._task is not None and not self._task.done()):
            return False
        loop = asyncio.get_running_loop()

        def set_deadline(deadline: float) -> None:
            if not self.live_power_active:
                return
            self._live_power_ends_at = datetime.now(timezone.utc) + timedelta(
                seconds=deadline - loop.time()
            )
            self.notify_session()

        async def capture(
            serial: str,
            receive: Callable[[LiveStatusObservation], None],
            stream_ended: Callable[[], None],
        ) -> None:
            await stream(serial, receive, stream_ended, set_deadline)

        self._live_power_active = True
        self._expiry = loop.call_later(
            _LIVE_POWER_START_TIMEOUT_S, self._expire_display
        )
        self.start(hass, capture, serial, display=True)
        self.notify_session()
        return True

    def start(
        self,
        hass: HomeAssistant,
        capture: Callable[
            [str, Callable[[LiveStatusObservation], None], Callable[[], None]],
            Awaitable[None],
        ],
        serial: str,
        *,
        display: bool,
    ) -> dict[str, object]:
        """Start one capture or display session if the required entities are loaded."""
        if self._task is not None and not self._task.done():
            return self.report("already_running")
        if not self.sensors_ready:
            return self.report("entities_unavailable")
        loop = asyncio.get_running_loop()
        self._session += 1
        session = self._session
        self._session_gateway = serial
        self._frames.clear()
        self._rejections.clear()
        self._received = 0
        self._rejected = 0
        self._status = "displaying" if display else "capturing"
        if not display and self._capture_gateway != serial:
            self._capture_gateway = serial
            self._observed_battery_charge = False
            self._observed_grid_import = False

        accepting_frames = True

        def receive(frame: LiveStatusObservation) -> None:
            if not accepting_frames or session != self._session:
                return
            if isinstance(frame, LiveStatusFrameRejection):
                self._rejected += 1
                self._rejections.append(frame)
                return
            self._received += 1
            self._frames.append(frame)
            if display:
                self._queue_frame(loop, frame)
            else:
                self._observed_battery_charge |= (
                    frame.battery_w is not None and frame.battery_w < 0
                )
                self._observed_grid_import |= (
                    frame.grid_w is not None and frame.grid_w > 0
                )

        def stream_ended() -> None:
            nonlocal accepting_frames
            accepting_frames = False
            if session == self._session:
                if self.live_power_active:
                    self._end_session(
                        "finished" if self._received else "no_complete_frames"
                    )
                else:
                    self._clear_snapshot()

        async def run() -> None:
            status = "stream_unavailable"
            try:
                if (sample := self._sample_task) is not None and not sample.done():
                    if not sample.cancelling():
                        sample.cancel()
                    await asyncio.wait((sample,))
                await capture(serial, receive, stream_ended)
            except asyncio.CancelledError:
                status = "interrupted"
                raise
            except (aiohttp.ClientError, OSError, Unauthorized, ValueError) as err:
                _LOGGER.debug(
                    "Live Status trial stream ended with %s", type(err).__name__
                )
            else:
                status = "finished" if self._received else "no_complete_frames"
            finally:
                if session == self._session:
                    self._end_session(status)

        self._task = hass.async_create_background_task(
            run(), "Enphase Live Status trial", eager_start=False
        )
        return self.report()

    async def async_stop(self) -> None:
        """Restore polling immediately and wait for MQTT cleanup."""
        task = self._task
        if task is None or task.done():
            return
        if self._status in {"capturing", "displaying"}:
            if not task.cancelling():
                task.cancel()
            self._end_session("stopped")
        # Several callers can wait for the same cleanup. Cancelling a waiter
        # must not interrupt the stream's own WebSocket teardown.
        await asyncio.wait((task,))
        if not task.cancelled():
            task.result()

    def report(
        self, status: str | None = None, *, include_polling: bool = False
    ) -> dict[str, object]:
        """Return the in-memory outcome and recent complete decoded frames."""
        report: dict[str, object] = {
            "status": self._status if status is None else status,
            "source": self.source,
            "complete_frames": self._received,
            "rejected_frame_count": self._rejected,
            "frame_rejections": [rejection.as_dict() for rejection in self._rejections],
            "observed_battery_charge": self._observed_battery_charge,
            "observed_grid_import": self._observed_grid_import,
            "frames": [frame.as_dict() for frame in self._frames],
        }
        if include_polling:
            polling = {}
            for key, listener in self._listeners.items():
                comparison = listener.read_polled()
                if comparison is None:
                    continue
                state = comparison.state
                polling[key] = {
                    "state": state.state,
                    "unit": state.attributes.get("unit_of_measurement"),
                    "comparison_updated_at_utc": state.last_updated.isoformat(),
                    "sampled_at_utc": state.attributes.get("sampled_at_utc"),
                    "freshness_reference_utc": state.attributes.get(
                        "freshness_reference_utc"
                    ),
                    "window_seconds": state.attributes.get("last_window_seconds"),
                    "method": state.attributes.get("method"),
                }
                if key == "battery_overall_charge":
                    polling[key].update(
                        battery_poll_received_at_utc=(
                            comparison.battery_received_at.isoformat()
                            if comparison.battery_received_at is not None
                            else None
                        ),
                        charge_aggregation=comparison.charge_aggregation,
                    )
            report["polling"] = polling
            report["polling_state_source"] = (
                "polling_cache" if self.snapshot is not None else "home_assistant"
            )
        return report

    def _end_session(self, status: str, *, defer_fallback: bool = False) -> None:
        self._session += 1
        self._session_gateway = None
        self._status = status
        live_power = self.live_power_active
        source = self.source
        self._live_power_active = False
        self._live_power_ends_at = None
        for serial in tuple(self._live_chargers):
            self._expire_live_charger(serial)
        self._clear_snapshot(defer_fallback=defer_fallback)
        if live_power and (defer_fallback or source == self.source):
            self.notify_session()

    def _expire_display(self) -> None:
        if self.live_power_active:
            if self._task is not None and not self._task.cancelling():
                self._task.cancel()
            self._end_session("stale")
        else:
            self._clear_snapshot()

    def _queue_frame(
        self, loop: asyncio.AbstractEventLoop, frame: LiveStatusFrame
    ) -> None:
        now = loop.time()
        if self._expiry is not None:
            self._expiry.cancel()
        self._expiry = loop.call_at(now + LIVE_STATUS_FRESHNESS_S, self._expire_display)
        self._pending_frame = frame
        if self._display_update is None:
            if self._snapshot is None or now >= self._next_display_update:
                self._publish_pending(loop)
            else:
                self._display_update = loop.call_at(
                    self._next_display_update, self._publish_pending, loop
                )

    def _publish_pending(self, loop: asyncio.AbstractEventLoop) -> None:
        self._display_update = None
        now = loop.time()
        assert self._expiry is not None
        if now >= self._expiry.when():
            self._expire_display()
            return
        self._snapshot = self._pending_frame
        self._pending_frame = None
        self._next_display_update = now + _DISPLAY_UPDATE_INTERVAL_S
        self._publish()

    def _clear_snapshot(self, *, defer_fallback: bool = False) -> None:
        if self._display_update is not None:
            self._display_update.cancel()
            self._display_update = None
        self._pending_frame = None
        if self._expiry is not None:
            self._expiry.cancel()
            self._expiry = None
        if self._snapshot is not None:
            self._snapshot = None
            if defer_fallback:
                self._deferred_fallback = True
            else:
                self._publish()

    def _publish(self) -> None:
        for listener in self._listeners.values():
            listener.write_state()
        self._publish_modes()
        if self.source != self._notified_source:
            self.notify_session()

    def _publish_modes(self) -> None:
        for write_state in self._mode_listeners:
            write_state()
