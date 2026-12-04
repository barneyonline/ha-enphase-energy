"""Exercise the bounded site Live Status capture and display trial."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import timedelta
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiohttp
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import State
from homeassistant.core_config import DATA_CUSTOMIZE
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import restore_state
from homeassistant.helpers.entity_platform import EntityPlatform
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util
import pytest

from custom_components.enphase_ev import live_status
from custom_components.enphase_ev.api_client import dashboard_surface
from custom_components.enphase_ev.api_client import mqtt
from custom_components.enphase_ev.api_models import (
    LiveStatusFrame,
    LiveStatusFrameRejection,
    LiveStatusPowerMatch,
)
from custom_components.enphase_ev.const import DOMAIN, OPT_USE_15_MINUTE_POWER_AVERAGE
from custom_components.enphase_ev.runtime_data import EnphaseRuntimeData
from custom_components.enphase_ev.sensor import (
    EnphaseBatteryOverallChargeSensor,
    EnphaseGridModeSensor,
)
from custom_components.enphase_ev.sensor_site_energy import (
    EnphaseBatteryPowerSensor,
    EnphaseCurrentPowerConsumptionSensor,
    EnphaseGridPowerSensor,
    EnphaseSiteConsumptionPowerSensor,
)
from custom_components.enphase_ev.services import async_setup_services

from .api_test_helpers import make_client
from .random_ids import RANDOM_SERIAL


def _varint(value: int) -> bytes:
    value %= 1 << 64
    result = bytearray()
    while value >= 128:
        result.append((value & 0x7F) | 0x80)
        value >>= 7
    return bytes(result) + bytes([value])


def _group(number: int, payload: bytes) -> bytes:
    return bytes([number << 3 | 2]) + _varint(len(payload)) + payload


def _meters(solar=1500_000, home=700_000, grid=-300_000, battery=-500_000, charge=75):
    return (
        b"".join(
            _group(index, b"\x08" + _varint(value) + b"\x10\x00")
            for index, value in enumerate((solar, battery, grid, home), start=1)
        )
        + b"\x28\x02\x30"
        + _varint(charge)
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (_meters(), (1500, 700, -300, -500, 75)),
        (_meters(0, 895_200, 785_200, 110_000, 0), (0, 895.2, 785.2, 110, 0)),
        (_meters(0, 0, 0, 0, 100), (0, 0, 0, 0, 100)),
    ],
)
def test_complete_frame(raw, expected):
    frame = make_client()._decode_live_status_frame(_group(3, raw))
    assert (
        frame.solar_w,
        frame.home_w,
        frame.grid_w,
        frame.battery_w,
        frame.battery_charge_pct,
    ) == expected
    assert frame.received_at.utcoffset() == timedelta(0)
    assert frame.grid_relay == "OPER_RELAY_CLOSED"
    assert frame.as_dict()["grid_relay"] == "OPER_RELAY_CLOSED"


@pytest.mark.parametrize("relay", [b"", b"\x28\x19"])
def test_complete_frame_without_recognized_grid_relay(relay):
    raw = _meters().replace(b"\x28\x02\x30", relay + b"\x30")
    frame = make_client()._decode_live_status_frame(_group(3, raw))
    assert isinstance(frame, LiveStatusFrame)
    assert frame.grid_relay is None
    assert frame.battery_charge_pct == 75


def test_complete_frame_with_implicit_proto3_zeros():
    payload = _group(
        3,
        _group(1, b"")
        + _group(2, b"\x08" + _varint(-500_000))
        + _group(3, b"\x10" + _varint(1000))
        + _group(4, b"\x08" + _varint(300_000)),
    )
    frame = make_client()._decode_live_status_frame(payload)
    assert isinstance(frame, LiveStatusFrame)
    assert (frame.solar_w, frame.battery_w, frame.grid_w, frame.home_w) == (
        0,
        -500,
        0,
        300,
    )
    assert frame.battery_charge_pct == 0


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        (b"\x08\x01\x10\x0c\x18\x02\x20\x01", LiveStatusPowerMatch(True, 2, 12)),
        (b"\x10\x0c\x20\x01", LiveStatusPowerMatch(False, 0, 12)),
        (b"\x20\x01", LiveStatusPowerMatch(False, 0, 0)),
        (b"", None),
        (b"\x20\x00", None),
        (b"\x08\x02\x20\x01", None),
        (b"\x10\x02\x18\x03\x20\x01", None),
        (b"\x10" + _varint(2**32) + b"\x20\x01", None),
        (b"\x08\x80", None),
    ],
)
def test_power_match_is_optional_in_complete_frames(message, expected):
    frame = make_client()._decode_live_status_frame(
        _group(3, _meters()) + _group(9, message)
    )
    assert isinstance(frame, LiveStatusFrame)
    assert frame.power_match == expected
    assert frame.as_dict()["power_match"] == (expected.as_dict() if expected else None)
    assert frame.grid_relay == "OPER_RELAY_CLOSED"


@pytest.mark.parametrize(
    "payload",
    [
        _group(3, _meters()) + b"\x80",
        _group(3, _meters()) * 2,
        _group(3, b"\x08\x01" + _meters()),
        _group(3, _meters(charge=101)),
        _group(3, _meters(solar=-1)),
        _group(3, _meters(home=-1)),
        _group(3, _meters(grid=(1 << 63) - 1)),
        _group(3, _meters(battery=-(1 << 63))),
        _group(3, _meters(grid=1_000_000_000)),
        _group(3, _group(1, b"\x08" + b"\x80" * 9 + b"\x02") + _meters()[8:]),
        _group(3, _meters()) + b"\x20" + b"\x80" * 9 + b"\x02",
        _group(3, _meters()) + _varint((1 << 29) << 3) + b"\x00",
    ],
)
def test_invalid_frames(payload):
    rejection = make_client()._decode_live_status_frame(payload)
    assert isinstance(rejection, LiveStatusFrameRejection)
    assert rejection.as_dict()["reason"] == "invalid_frame"


@pytest.mark.parametrize(
    ("payload", "paths"),
    [
        (b"", ("meters",)),
        (
            _group(3, _group(1, b"\x10\x00")),
            ("meters.2", "meters.3", "meters.4"),
        ),
    ],
)
def test_capture_reports_omitted_fields(payload, paths):
    rejection = make_client()._decode_live_status_frame(payload)
    assert isinstance(rejection, LiveStatusFrameRejection)
    assert rejection.missing_fields == paths
    assert rejection.as_dict()["reason"] == "missing_fields"


def _authorizer(**kwargs):
    return {
        "aws_authorizer": "authorizer",
        "aws_token_key": "token_key",
        "aws_token_value": "token_value",
        "aws_digest": "digest",
        "aws_iot_endpoint": "mqtt.example.test",
        "live_stream_topic": "v1/live-stream/example",
        **kwargs,
    }


class _WebSocket:
    def __init__(self, *messages):
        self.messages = iter(messages)
        self.sent = []
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        self.closed = True

    async def send_bytes(self, data):
        self.sent.append(data)

    async def receive(self, *, timeout):
        message = next(self.messages)
        if message is TimeoutError:
            await asyncio.sleep(timeout)
            raise TimeoutError
        if message is asyncio.Event:
            await asyncio.Event().wait()
        if isinstance(message, bytes):
            return SimpleNamespace(type=aiohttp.WSMsgType.BINARY, data=message)
        return SimpleNamespace(type=message)


@pytest.mark.parametrize(
    "authorizer",
    [
        None,
        _authorizer(aws_iot_endpoint=None),
        _authorizer(live_stream_topic="v1/live-stream/+"),
        _authorizer(live_stream_topic="v1/live-vitals/example"),
        pytest.param(
            _authorizer(live_stream_topic="v1/live-stream/" + "é" * 32768),
            id="oversized-encoded-topic",
        ),
        pytest.param(
            _authorizer(aws_token_value="é" * 11000), id="oversized-encoded-username"
        ),
        pytest.param(
            _authorizer(aws_authorizer="\ud800"), id="invalid-unicode-username"
        ),
    ],
)
async def test_invalid_live_status_authorizer_does_not_subscribe(authorizer):
    client = make_client()
    client.site_livestream_authorizer = AsyncMock(return_value=authorizer)
    client._s.ws_connect = Mock()
    receive = Mock()
    stream_ended = Mock()
    await client.capture_live_status(RANDOM_SERIAL, receive, stream_ended)
    client.site_livestream_authorizer.assert_awaited_once_with(
        RANDOM_SERIAL, allow_reauth=False
    )
    client._s.ws_connect.assert_not_called()
    receive.assert_not_called()
    stream_ended.assert_not_called()


@pytest.mark.parametrize(
    "terminal", [aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING]
)
async def test_signed_subscription_filters_packets_and_keeps_alive(
    monkeypatch, terminal
):
    monkeypatch.setattr(mqtt, "_LIVE_STATUS_KEEPALIVE_S", 0.001)
    client = make_client()
    topic = client._mqtt_string("v1/live-stream/example")
    payload = _group(3, _meters())
    first = client._mqtt_packet(0x30, topic + payload)
    ws = _WebSocket(
        b"\x20\x02\x00\x00",
        b"\x90\x03\x00\x01\x00" + first[:6],
        TimeoutError,
        aiohttp.WSMsgType.TEXT,
        first[6:] + client._mqtt_packet(0x31, topic + payload),
        client._mqtt_packet(
            0x30, client._mqtt_string("v1/live-stream/elsewhere") + payload
        ),
        client._mqtt_packet(0x30, topic + b"\x80"),
        client._mqtt_packet(0x30, topic + _group(3, _meters(charge=0))),
        terminal,
    )
    client.site_livestream_authorizer = AsyncMock(
        return_value=_authorizer(live_stream_duration=900)
    )
    client._s.ws_connect = Mock(return_value=ws)
    frames = []

    def stream_ended():
        assert not ws.closed
        assert [
            item.battery_charge_pct
            for item in frames
            if isinstance(item, LiveStatusFrame)
        ] == [75, 0]

    await client.capture_live_status(RANDOM_SERIAL, frames.append, stream_ended)
    assert len(frames) == 3
    assert isinstance(frames[1], LiveStatusFrameRejection)
    assert frames[1].as_dict()["reason"] == "invalid_frame"
    assert ws.sent[1] == client._mqtt_subscribe_packet("v1/live-stream/example")
    assert b"\xc0\x00" in ws.sent
    assert ws.closed
    assert client._s.ws_connect.call_args.kwargs["max_msg_size"] == 64 * 1024


async def test_mqtt_sample_closes_after_first_complete_frame():
    client = make_client()
    client.site_livestream_authorizer = AsyncMock(return_value=_authorizer())
    topic = client._mqtt_string("v1/live-stream/example")
    ws = _WebSocket(
        b"\x20\x02\x00\x00",
        b"\x90\x03\x00\x01\x00",
        client._mqtt_packet(0x30, topic + b"\x80")
        + client._mqtt_packet(0x30, topic + _group(3, _meters(charge=73)))
        + client._mqtt_packet(0x30, topic + _group(3, _meters(charge=74))),
        asyncio.Event,
    )
    client._s.ws_connect = Mock(return_value=ws)

    sample = await asyncio.wait_for(client.read_live_power_sample(RANDOM_SERIAL), 1)

    assert sample.battery_charge_pct == 73
    assert ws.closed
    assert next(ws.messages) is asyncio.Event


@pytest.mark.parametrize(("provider", "expected"), [(None, 60), (90, 90), (1200, 900)])
async def test_live_power_advertises_effective_deadline(provider, expected):
    client = make_client()
    client.site_livestream_authorizer = AsyncMock(
        return_value=_authorizer(live_stream_duration=provider)
    )
    client._read_live_status_frames = AsyncMock()
    deadline = Mock()
    start = asyncio.get_running_loop().time()

    await client.stream_live_power(RANDOM_SERIAL, Mock(), Mock(), deadline)

    deadline.assert_called_once()
    assert deadline.call_args.args[0] - start == pytest.approx(expected, abs=0.1)


@pytest.mark.parametrize("during_handshake", [True, False])
async def test_live_status_rejects_oversized_packets(during_handshake):
    client = make_client()
    client.site_livestream_authorizer = AsyncMock(return_value=_authorizer())
    handshake = (
        () if during_handshake else (b"\x20\x02\x00\x00", b"\x90\x03\x00\x01\x00")
    )
    ws = _WebSocket(*handshake, b"\xff" * (64 * 1024 + 1))
    client._s.ws_connect = Mock(return_value=ws)
    with pytest.raises(aiohttp.ClientConnectionError, match="packet too large"):
        await client.capture_live_status(RANDOM_SERIAL, Mock(), Mock())
    assert ws.closed


@pytest.mark.parametrize("duration", [0.01, True])
async def test_live_status_stops_at_server_or_local_deadline(monkeypatch, duration):
    monkeypatch.setattr(dashboard_surface, "_LIVE_STATUS_MAX_SESSION_S", 0.02)
    client = make_client()
    client.site_livestream_authorizer = AsyncMock(
        return_value=_authorizer(live_stream_duration=duration)
    )
    ws = _WebSocket(b"\x20\x02\x00\x00", b"\x90\x03\x00\x01\x00", asyncio.Event)
    client._s.ws_connect = Mock(return_value=ws)
    await client.capture_live_status(RANDOM_SERIAL, Mock(), Mock())
    assert ws.closed


async def test_live_status_reports_transport_timeout():
    client = make_client()
    client.site_livestream_authorizer = AsyncMock(side_effect=TimeoutError)
    with pytest.raises(TimeoutError):
        await client.capture_live_status(RANDOM_SERIAL, Mock(), Mock())


async def test_live_status_distinguishes_websocket_error_from_close():
    client = make_client()
    client.site_livestream_authorizer = AsyncMock(return_value=_authorizer())
    ws = _WebSocket(
        b"\x20\x02\x00\x00", b"\x90\x03\x00\x01\x00", aiohttp.WSMsgType.ERROR
    )
    client._s.ws_connect = Mock(return_value=ws)
    stream_ended = Mock()
    with pytest.raises(
        aiohttp.ClientConnectionError, match="Live Status MQTT WebSocket error"
    ):
        await client.capture_live_status(RANDOM_SERIAL, Mock(), stream_ended)
    stream_ended.assert_called_once_with()
    assert ws.closed


async def test_grid_readback_preempts_trial_and_blocks_another_capture():
    client = make_client()
    client.site_livestream_authorizer = AsyncMock(
        return_value=_authorizer(live_debug_topic="v1/live-debug/example")
    )
    trial_started = asyncio.Event()
    trial_closing = asyncio.Event()
    release_trial = asyncio.Event()
    readback_started = asyncio.Event()
    release_readback = asyncio.Event()

    async def read_trial(*_args, **kwargs):
        trial_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            kwargs["stream_ended"]()
            trial_closing.set()
            await release_trial.wait()

    async def read_once(_endpoint, topic, *_args, **_kwargs):
        if topic == "v1/live-debug/example":
            return b'{"debug":true}'
        assert release_trial.is_set()
        readback_started.set()
        await release_readback.wait()
        return b'{"meters":{"gridRelay":"OPER_RELAY_CLOSED"}}'

    client._read_live_status_frames = AsyncMock(side_effect=read_trial)
    client._read_mqtt_websocket_payload = AsyncMock(side_effect=read_once)
    ended = Mock()
    trial = asyncio.create_task(
        client.capture_live_status(RANDOM_SERIAL, Mock(), ended)
    )
    await trial_started.wait()
    await client.capture_live_status(RANDOM_SERIAL, Mock(), Mock())
    assert client.site_livestream_authorizer.await_count == 1
    assert await client.site_livestream_payload(RANDOM_SERIAL, live_debug=True) == {
        "debug": True
    }
    assert not trial.cancelling()
    assert not trial_closing.is_set()
    client._read_mqtt_websocket_payload.reset_mock()
    readback = asyncio.create_task(client.site_livestream_payload(RANDOM_SERIAL))
    await trial_closing.wait()
    cancelled_readback = asyncio.create_task(
        client.site_livestream_payload(RANDOM_SERIAL)
    )
    await asyncio.sleep(0)
    cancelled_readback.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled_readback
    assert trial.cancelling() == 1
    second_readback = asyncio.create_task(client.site_livestream_payload(RANDOM_SERIAL))
    await asyncio.sleep(0)
    ended.assert_called_once_with()
    client._read_mqtt_websocket_payload.assert_not_awaited()
    release_trial.set()
    await readback_started.wait()
    with pytest.raises(asyncio.CancelledError):
        await trial
    await client.capture_live_status(RANDOM_SERIAL, Mock(), Mock())
    client._read_live_status_frames.assert_awaited_once()
    release_readback.set()
    expected = {"meters": {"gridRelay": "OPER_RELAY_CLOSED"}}
    assert await readback == await second_readback == expected


def _frame(charge=75):
    return LiveStatusFrame(1000, 1400, 500, -100, charge, dt_util.utcnow())


@pytest.fixture
def trial_listeners():
    trial = live_status.LiveStatusRuntime()
    writes = Mock()
    readers = {
        key: trial.subscribe(
            key,
            writes,
            lambda: live_status.PollingComparison(State("sensor.polled", "0")),
        )
        for key in live_status.LIVE_STATUS_FIELDS
    }
    return trial, writes, readers


def test_trial_requires_all_five_existing_entities(hass, trial_listeners):
    trial, writes, readers = trial_listeners
    readers["grid_power"]()
    capture = AsyncMock()
    assert trial.start(hass, capture, RANDOM_SERIAL, display=False)["status"] == (
        "entities_unavailable"
    )
    capture.assert_not_called()
    writes.assert_not_called()


def test_status_skips_missing_polling_state(trial_listeners):
    trial, writes, _ = trial_listeners
    trial.subscribe("grid_power", writes, lambda: None)
    assert "grid_power" not in trial.report(include_polling=True)["polling"]


@pytest.mark.parametrize(
    ("relay", "mode"),
    [
        (None, None),
        ("OPER_RELAY_UNKNOWN", None),
        ("OPER_RELAY_OFFGRID_READY_FOR_RESYNC_CMD", "off_grid"),
    ],
)
async def test_grid_relay_coverage_waits_for_a_shared_sample(
    hass, trial_listeners, relay, mode
):
    trial, _, _ = trial_listeners
    frame = replace(_frame(), grid_relay=relay)
    assert not trial.covers_grid_mode_read
    trial.start_sampling(
        hass,
        lambda: RANDOM_SERIAL,
        AsyncMock(return_value=frame),
        interval=timedelta(seconds=60),
    )
    try:
        assert not trial.covers_grid_mode_read
        assert await trial.async_wait_for_sample()
        assert not await trial.async_wait_for_sample()
        assert trial.snapshot is frame
        assert trial.covers_grid_mode_read is (mode is not None)
        assert trial.grid_mode_snapshot == ((mode, frame) if mode is not None else None)
    finally:
        await trial.async_stop_sampling()


async def test_grid_readback_replaces_only_an_older_shared_relay(hass, trial_listeners):
    trial, _, _ = trial_listeners
    sample = replace(_frame(), grid_relay="OPER_RELAY_OPEN")
    trial.start_sampling(
        hass,
        lambda: RANDOM_SERIAL,
        AsyncMock(return_value=sample),
        interval=timedelta(seconds=60),
    )
    stream_ready = asyncio.Queue()

    async def stream(_serial, receive, _ended, _deadline):
        stream_ready.put_nowait(receive)
        await asyncio.Event().wait()

    try:
        await trial._sample_task
        assert trial.start_live_power(hass, stream, RANDOM_SERIAL)
        receive = await stream_ready.get()
        receive(replace(sample, grid_relay="OPER_RELAY_CLOSED"))
        receive(replace(sample, grid_relay="OPER_RELAY_OPEN"))
        assert trial.grid_mode_snapshot[0] == "on_grid"
        assert trial._pending_frame is not None

        trial.invalidate_grid_relay()

        assert trial.grid_mode_snapshot is None
        assert trial.snapshot.battery_w == sample.battery_w
        assert trial._pending_frame.grid_relay is None
        assert trial.covers_grid_mode_read
        await trial.async_stop()
        assert trial.grid_mode_snapshot is None
        assert trial.snapshot.battery_w == sample.battery_w
        assert trial.start_live_power(hass, stream, RANDOM_SERIAL)
        assert trial.covers_grid_mode_read
    finally:
        await trial.async_stop()
        await trial.async_stop_sampling()


async def test_scheduled_mqtt_refresh_and_expiry(hass, trial_listeners):
    trial, writes, _ = trial_listeners
    interval = 0.02
    first, second = _frame(74), _frame(75)
    events = asyncio.Queue()

    async def sample(serial):
        assert serial == RANDOM_SERIAL
        events.put_nowait(trial.source)
        return next(frames, None)

    frames = iter((first, second))
    trial.start_sampling(
        hass, lambda: RANDOM_SERIAL, sample, interval=timedelta(seconds=interval)
    )
    try:
        assert await asyncio.wait_for(events.get(), 1) == "polling"
        assert trial.snapshot is first
        assert await asyncio.wait_for(events.get(), 1) == "mqtt_sample"
        assert trial.snapshot is second
        assert await asyncio.wait_for(events.get(), 1) == "mqtt_sample"
        assert trial.snapshot is second
        await asyncio.sleep(5 * interval)
        assert trial.snapshot is None
        assert trial.source == "polling"
        assert writes.call_count == 15
    finally:
        await trial.async_stop_sampling()


async def test_failed_platform_unload_restores_polling_after_mqtt_sample(
    hass, trial_listeners
):
    trial, writes, remove = trial_listeners
    trial.start_sampling(
        hass,
        lambda: RANDOM_SERIAL,
        AsyncMock(return_value=_frame()),
        interval=timedelta(minutes=5),
    )
    try:
        assert await trial.async_wait_for_sample()
        assert trial.source == "mqtt_sample"
        writes.reset_mock()

        with pytest.raises(RuntimeError, match="Platform unload failed"):
            with trial.defer_removal_fallback():
                remove["grid_power"]()
                writes.assert_not_called()
                raise RuntimeError("Platform unload failed")

        assert trial.source == "polling"
        assert writes.call_count == 4
    finally:
        await trial.async_stop_sampling()


async def test_grid_mode_uses_dedicated_reading_without_live_status_runtime(
    hass, config_entry, coordinator_factory
):
    coord = coordinator_factory()
    coord.config_entry = config_entry
    coord.battery_runtime.parse_grid_mode_status_payload(
        {"meters": {"gridRelay": "OPER_RELAY_CLOSED"}}
    )
    sensor = EnphaseGridModeSensor(coord)
    platform = EntityPlatform(
        hass=hass,
        logger=logging.getLogger(__name__),
        domain="sensor",
        platform_name=DOMAIN,
        platform=None,
        scan_interval=timedelta(seconds=30),
        entity_namespace=None,
    )
    platform.config_entry = config_entry
    try:
        await platform.async_add_entities([sensor])
        state = hass.states.get(sensor.entity_id)
        assert state.state == "on_grid"
        assert state.attributes["source"] == "livestream_grid_relay"
    finally:
        await platform.async_reset()


async def test_gateway_change_invalidates_sample_live_stream_and_capture(
    hass, trial_listeners
):
    trial, _, _ = trial_listeners
    started = asyncio.Event()
    frame = _frame()

    async def capture(_serial, receive, _ended):
        receive(frame)

    async def stream(_serial, receive, _ended, _set_deadline):
        receive(frame)
        started.set()
        await asyncio.Event().wait()

    trial.start(hass, capture, RANDOM_SERIAL, display=False)
    await trial._task
    assert trial.has_capture_evidence(RANDOM_SERIAL)
    trial.start_sampling(
        hass,
        lambda: RANDOM_SERIAL,
        AsyncMock(return_value=frame),
        interval=timedelta(seconds=60),
    )
    try:
        await trial._sample_task
        assert trial.start_live_power(hass, stream, RANDOM_SERIAL)
        await asyncio.wait_for(started.wait(), 1)
        trial.sync_gateway(lambda: RANDOM_SERIAL)
        assert trial.source == "live_status"
        trial.sync_gateway(lambda: None)
        assert trial.source == "polling"
        assert trial.report()["status"] == "gateway_changed"
        assert not trial.live_power_active
        assert not trial.has_capture_evidence(RANDOM_SERIAL)
    finally:
        await trial.async_stop()
        await trial.async_stop_sampling()


async def test_diagnostic_display_notifies_switch_on_source_changes(
    hass, trial_listeners
):
    trial, _, _ = trial_listeners
    changes = []
    unsubscribe = trial.subscribe_session(lambda: changes.append(trial.source))

    async def capture(_serial, receive, ended):
        receive(_frame())
        assert changes == ["live_status"]
        ended()

    trial.start(hass, capture, RANDOM_SERIAL, display=True)
    try:
        await trial._task
        assert changes == ["live_status", "polling"]
    finally:
        unsubscribe()


@pytest.mark.parametrize("retry_after", [False, True])
async def test_scheduled_mqtt_respects_retry_after(hass, trial_listeners, retry_after):
    trial, _, _ = trial_listeners
    error = aiohttp.ClientResponseError(
        request_info=Mock(),
        history=(),
        status=429,
        headers={"Retry-After": "1"} if retry_after else None,
    )
    sample = AsyncMock(side_effect=error)
    trial.start_sampling(
        hass, lambda: RANDOM_SERIAL, sample, interval=timedelta(seconds=0.02)
    )
    try:
        await asyncio.wait_for(trial._sample_task, 1)
        trial.update_sampling_interval(timedelta(seconds=0.025))
        await asyncio.sleep(0.05)
        if retry_after:
            sample.assert_awaited_once()
            assert trial._sample_timer.when() > asyncio.get_running_loop().time() + 0.5
        else:
            assert sample.await_count > 1
        assert trial.source == "polling"
    finally:
        await trial.async_stop_sampling()


async def test_mqtt_reschedules_when_poll_cadence_changes(hass, trial_listeners):
    trial, _, _ = trial_listeners
    read = AsyncMock(return_value=_frame())
    trial.update_sampling_interval(timedelta(seconds=60))
    trial.start_sampling(hass, lambda: RANDOM_SERIAL, read, interval=None)
    try:
        assert trial._sample_timer is None
        read.assert_not_awaited()

        trial.update_sampling_interval(timedelta(seconds=60))
        await asyncio.wait_for(trial._sample_task, 1)
        due = trial._sample_timer
        expiry = trial._sample_expiry

        trial.update_sampling_interval(timedelta(seconds=30))
        fast_due = trial._sample_timer
        fast_expiry = trial._sample_expiry
        assert due.cancelled()
        assert expiry.cancelled()
        assert fast_due.when() == pytest.approx(due.when() - 30)
        assert fast_expiry.when() == pytest.approx(expiry.when() - 60)

        trial.update_sampling_interval(timedelta(seconds=90))
        assert fast_due.cancelled()
        assert fast_expiry.cancelled()
        assert trial._sample_timer.when() == pytest.approx(due.when() + 30)
        assert trial._sample_expiry.when() == pytest.approx(expiry.when() + 60)
        read.assert_awaited_once_with(RANDOM_SERIAL)
    finally:
        await trial.async_stop_sampling()


@pytest.mark.parametrize("first_frame", [False, True])
async def test_live_power_expires_and_cleans_up(
    hass, trial_listeners, monkeypatch, first_frame
):
    trial, _, _ = trial_listeners
    monkeypatch.setattr(live_status, "_LIVE_POWER_START_TIMEOUT_S", 0.02)
    monkeypatch.setattr(live_status, "LIVE_STATUS_FRESHNESS_S", 0.02)
    sample_closed = asyncio.Event()
    sample_started = asyncio.Event()
    stream_started = asyncio.Event()

    async def sample(_serial):
        sample_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            sample_closed.set()

    async def stream(_serial, receive, _ended, set_deadline):
        assert sample_closed.is_set()
        set_deadline(asyncio.get_running_loop().time() + 60)
        if first_frame:
            receive(_frame())
        stream_started.set()
        await asyncio.Event().wait()

    trial.start_sampling(
        hass, lambda: RANDOM_SERIAL, sample, interval=timedelta(seconds=60)
    )
    try:
        await asyncio.wait_for(sample_started.wait(), 1)
        assert trial.start_live_power(hass, stream, RANDOM_SERIAL)
        await asyncio.wait_for(stream_started.wait(), 1)
        assert trial.live_power_active
        assert trial.live_power_ends_at
        assert trial.source == ("live_status" if first_frame else "polling")
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(trial._task, 1)
        assert not trial.live_power_active
        assert trial.live_power_ends_at is None
        assert trial.source == "polling"
    finally:
        await trial.async_stop_sampling()
        await trial.async_stop()


@pytest.mark.parametrize(
    "finish_by", ["stop", "entity_removal", "gateway_change", "freshness_timeout"]
)
async def test_live_power_cleanup_already_started(hass, trial_listeners, finish_by):
    trial, _, readers = trial_listeners
    started = asyncio.Queue()
    closing = asyncio.Event()
    release = asyncio.Event()
    stream = AsyncMock()
    reader = readers["grid_power"]
    reader()
    assert not trial.start_live_power(hass, stream, RANDOM_SERIAL)
    trial.subscribe("grid_power", Mock(), lambda: None)

    async def read(_serial, receive, _ended, set_deadline):
        receive(_frame())
        started.put_nowait(set_deadline)
        try:
            await asyncio.Event().wait()
        finally:
            closing.set()
            await release.wait()

    assert trial.start_live_power(hass, read, RANDOM_SERIAL)
    set_deadline = await asyncio.wait_for(started.get(), 1)
    assert trial.start_live_power(hass, stream, RANDOM_SERIAL)
    stream.assert_not_awaited()
    trial._task.cancel()
    await asyncio.wait_for(closing.wait(), 1)
    waiter = None
    try:
        if finish_by == "stop":
            waiter = asyncio.create_task(trial.async_stop())
            await asyncio.sleep(0)
        elif finish_by == "entity_removal":
            removed = trial.subscribe("grid_power", Mock(), lambda: None)
            removed()
        elif finish_by == "gateway_change":
            trial.sync_gateway(lambda: None)
        else:
            trial._expire_display()
        assert trial._task.cancelling() == 1
        set_deadline(asyncio.get_running_loop().time() + 60)
        assert trial.live_power_ends_at is None
        assert trial.source == "polling"
    finally:
        release.set()
        await trial.async_stop()
        if waiter is not None:
            await waiter


@pytest.mark.parametrize("finish_by", ["stop", "preempted_stop", "live_power"])
async def test_pending_sample_teardown_runs_once(hass, trial_listeners, finish_by):
    trial, _, _ = trial_listeners
    started = asyncio.Event()
    closing = asyncio.Event()
    release = asyncio.Event()

    async def sample(_serial):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            closing.set()
            await release.wait()

    trial.start_sampling(
        hass, lambda: RANDOM_SERIAL, sample, interval=timedelta(seconds=60)
    )
    await asyncio.wait_for(started.wait(), 1)
    task = trial._sample_task
    if finish_by != "stop":
        task.cancel()
        await asyncio.wait_for(closing.wait(), 1)
    stream = AsyncMock()
    waiter = None
    try:
        if finish_by == "live_power":
            assert trial.start_live_power(hass, stream, RANDOM_SERIAL)
        else:
            waiter = asyncio.create_task(trial.async_stop_sampling())
        await asyncio.wait_for(closing.wait(), 1)
        await asyncio.sleep(0)
        assert task.cancelling() == 1
        stream.assert_not_awaited()
    finally:
        release.set()
        if waiter is not None:
            await waiter
        else:
            await trial._task
            stream.assert_awaited_once()
        await trial.async_stop_sampling()


async def test_sample_expires_during_live_power(hass, trial_listeners):
    trial, _, _ = trial_listeners
    trial.start_sampling(
        hass,
        lambda: RANDOM_SERIAL,
        AsyncMock(return_value=_frame()),
        interval=timedelta(seconds=0.05),
    )
    await asyncio.wait_for(trial._sample_task, 1)
    ready = asyncio.Event()

    async def stream(_serial, receive, _ended, _set_deadline):
        receive(_frame(77))
        ready.set()
        await asyncio.Event().wait()

    try:
        assert trial.start_live_power(hass, stream, RANDOM_SERIAL)
        await asyncio.wait_for(ready.wait(), 1)
        await asyncio.sleep(0.12)
        assert trial.snapshot.battery_charge_pct == 77
        await trial.async_stop()
        assert trial.source == "polling"
    finally:
        await trial.async_stop_sampling()
        await trial.async_stop()


async def test_cancelled_stop_waiter_does_not_interrupt_trial_cleanup(
    hass, trial_listeners
):
    trial, _, readers = trial_listeners
    started = asyncio.Event()
    closing = asyncio.Event()
    finish = asyncio.Event()

    async def capture(_serial, receive, _stream_ended):
        receive(_frame())
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            closing.set()
            await finish.wait()

    trial.start(hass, capture, RANDOM_SERIAL, display=True)
    await started.wait()
    first_stop = asyncio.create_task(trial.async_stop())
    await closing.wait()
    assert trial.snapshot is None
    readers["grid_power"]()
    first_stop.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first_stop
    assert trial._task.cancelling() == 1
    assert not trial._task.done()
    finish.set()
    await trial.async_stop()
    assert trial._task.cancelled()


@pytest.mark.parametrize(
    "end",
    [
        "finish",
        "disconnect",
        "no_frames",
        "reject",
        "stop",
        "removed",
        "unload_failed",
        "interrupted",
        "expire",
    ],
)
async def test_trial_lifecycle(hass, trial_listeners, monkeypatch, caplog, end):
    trial, writes, readers = trial_listeners
    finish = asyncio.Event()
    receive_ready = asyncio.Future()
    frame = _frame()
    if end == "expire":
        monkeypatch.setattr(live_status, "LIVE_STATUS_FRESHNESS_S", 0.01)

    caplog.set_level(logging.DEBUG, logger=live_status.__name__)

    async def capture(_serial, receive, stream_ended):
        receive_ready.set_result(receive)
        if end == "reject":
            raise live_status.Unauthorized("rejected")
        if end != "no_frames":
            receive(frame)
            receive(_frame(80))
        if end == "disconnect":
            stream_ended()
            assert trial.snapshot is None
            # Socket cleanup may still be in progress after the display falls back.
            receive(_frame(99))
            assert trial.snapshot is None
        if end not in {"finish", "disconnect", "no_frames"}:
            try:
                await finish.wait()
            except asyncio.CancelledError:
                if end != "stop":
                    raise
                # A transport that finishes during cancellation cannot revive the trial.
                receive(_frame(99))
                stream_ended()

    display = end != "finish"
    assert trial.start(hass, capture, RANDOM_SERIAL, display=display)["status"] == (
        "displaying" if display else "capturing"
    )
    assert (
        trial.start(hass, capture, RANDOM_SERIAL, display=display)["status"]
        == "already_running"
    )
    receive = await receive_ready
    if end in {"stop", "removed", "unload_failed", "interrupted", "expire"}:
        assert trial.snapshot is frame
        assert writes.call_count == 5
    if end == "stop":
        await trial.async_stop()
    elif end == "removed":
        readers["grid_power"]()
        readers["grid_power"]()
        await trial.async_stop()
        assert (
            trial.start(hass, capture, RANDOM_SERIAL, display=True)["status"]
            == "entities_unavailable"
        )
    elif end == "unload_failed":
        with pytest.raises(RuntimeError, match="platform unload failed"):
            with trial.defer_removal_fallback():
                readers["grid_power"]()
                assert writes.call_count == 5
                raise RuntimeError("platform unload failed")
        assert writes.call_count == 9
        await trial.async_stop()
    elif end == "interrupted":
        trial._task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await trial._task
    elif end == "expire":
        expiry = trial._expiry
        rejection = LiveStatusFrameRejection(dt_util.utcnow(), ("meters.1.1",))
        receive(rejection)
        assert trial._expiry is expiry
        assert trial.report()["rejected_frame_count"] == 1
        assert trial.report()["frame_rejections"] == [rejection.as_dict()]
        await asyncio.sleep(0.02)
        assert trial.snapshot is None
        monkeypatch.setattr(live_status, "_DISPLAY_UPDATE_INTERVAL_S", 0)
        receive(frame)
        assert trial.snapshot is frame
        newest = _frame(81)
        receive(newest)
        assert trial.snapshot is newest
        finish.set()
    if end not in {"removed", "unload_failed", "interrupted", "stop"}:
        await trial._task
    statuses = {
        "finish": "finished",
        "disconnect": "finished",
        "no_frames": "no_complete_frames",
        "reject": "stream_unavailable",
        "stop": "stopped",
        "removed": "entity_removed",
        "unload_failed": "entity_removed",
        "interrupted": "interrupted",
        "expire": "finished",
    }
    assert trial.snapshot is None
    report = trial.report()
    assert report["status"] == statuses[end]
    assert report["source"] == "polling"
    if end == "stop":
        assert [frame["battery_charge_pct"] for frame in report["frames"]] == [75, 80]
    if end == "reject":
        assert "Live Status trial stream ended with Unauthorized" in caplog.text
    if end == "disconnect":
        assert writes.call_count == 10
        assert [frame["battery_charge_pct"] for frame in report["frames"]] == [75, 80]
    receive(frame)
    assert trial.report() == report
    await trial.async_stop()


@pytest.mark.parametrize("delayed", [False, True])
def test_coalesced_frame_renews_freshness_and_respects_deadline(
    trial_listeners, delayed
):
    trial, writes, _ = trial_listeners
    loop = Mock()
    loop.time.return_value = 0
    loop.call_at.side_effect = lambda deadline, *_args: Mock(when=lambda: deadline)
    first, second, latest = _frame(74), _frame(75), _frame(76)
    trial._queue_frame(loop, first)
    first_expiry = trial._expiry
    loop.time.return_value = 0.5
    trial._queue_frame(loop, second)
    publish = loop.call_at.call_args.args
    scheduled_update = trial._display_update
    loop.time.return_value = 0.9
    trial._queue_frame(loop, latest)
    assert trial._display_update is scheduled_update
    assert trial._expiry.when() == pytest.approx(5.9)
    assert trial.snapshot is first
    first_expiry.cancel.assert_called_once()
    loop.time.return_value = 6 if delayed else publish[0]
    publish[1](*publish[2:])
    assert trial.snapshot is (None if delayed else latest)
    assert writes.call_count == 10


@pytest.mark.parametrize(
    ("smoothed", "removal"),
    [(False, "individual"), (True, "bulk"), (False, "partial_failure")],
)
async def test_trial_action_publishes_one_frame_without_seeding_polling(
    hass, config_entry, coordinator_factory, monkeypatch, smoothed, removal
):
    coord = coordinator_factory()
    config_entry._async_set_state(hass, ConfigEntryState.LOADED, None)
    hass.config_entries.async_update_entry(
        config_entry, options={OPT_USE_15_MINUTE_POWER_AVERAGE: smoothed}
    )
    config_entry.runtime_data = EnphaseRuntimeData(coord)
    coord.config_entry = config_entry
    coord._battery_aggregate_charge_pct = 52.7
    charge_poll = dt_util.utcnow()
    coord.battery_state._battery_summary_sample_utc = charge_poll
    coord.battery_state._battery_aggregate_status_details = {
        "aggregate_charge_source": "computed"
    }
    gateway = Mock(return_value=RANDOM_SERIAL)
    monkeypatch.setattr(coord.inventory_view, "primary_gateway_serial", gateway)
    entities = [
        EnphaseCurrentPowerConsumptionSensor(coord),
        EnphaseGridPowerSensor(coord),
        EnphaseBatteryPowerSensor(coord),
        EnphaseSiteConsumptionPowerSensor(coord),
        EnphaseBatteryOverallChargeSensor(coord),
    ]
    readings = [600, -200, 50]
    sample_at = dt_util.utcnow().isoformat()
    for index, entity in enumerate(entities[:3]):
        monkeypatch.setattr(entity, "_polled_available", lambda: True)
        monkeypatch.setattr(
            entity, "_polled_native_value", lambda index=index: readings[index]
        )
        monkeypatch.setattr(
            entity,
            "_polled_attributes",
            lambda: {
                "sampled_at_utc": sample_at,
                "last_window_seconds": 200,
            },
        )
    platform = EntityPlatform(
        hass=hass,
        logger=logging.getLogger(__name__),
        domain="sensor",
        platform_name=DOMAIN,
        platform=None,
        scan_interval=timedelta(seconds=30),
        entity_namespace=None,
    )
    platform.config_entry = config_entry
    await platform.async_add_entities(entities)
    monkeypatch.setitem(
        hass.data,
        DATA_CUSTOMIZE,
        {
            entities[0].entity_id: {"method": "customized"},
            entities[4].entity_id: {
                "battery_poll_received_at_utc": "user supplied",
                "charge_aggregation": "user supplied",
            },
        },
    )
    er.async_get(hass).async_update_entity_options(
        entities[0].entity_id, "sensor", {"unit_of_measurement": "kW"}
    )
    async_setup_services(hass)

    async def action(mode=None, entry_id=config_entry.entry_id, *, confirm=False):
        data = {"config_entry_id": entry_id}
        if mode is not None:
            data["mode"] = mode
        if confirm:
            data["confirm_display"] = True
        return await hass.services.async_call(
            DOMAIN, "live_status_trial", data, blocking=True, return_response=True
        )

    def measured_value(state):
        scale = 1000 if state.attributes.get("unit_of_measurement") == "kW" else 1
        return float(state.state) * scale

    def displayed_values():
        return [
            measured_value(hass.states.get(entity.entity_id)) for entity in entities
        ]

    def stored_power_values():
        stored = {
            entry.state.entity_id: entry.state
            for entry in restore_state.async_get(hass).async_get_stored_states()
        }
        power_states = [stored[entity.entity_id] for entity in entities[:4]]
        assert all("source" not in state.attributes for state in power_states)
        return [measured_value(state) for state in power_states]

    receive_queue = asyncio.Queue()

    async def capture(serial, receive, _stream_ended):
        assert serial == RANDOM_SERIAL
        receive_queue.put_nowait(receive)
        await asyncio.Event().wait()

    monkeypatch.setattr(coord.client, "capture_live_status", capture)
    await hass.async_block_till_done()
    assert displayed_values() == [600, -200, 50, 450, 52]
    with pytest.raises(ServiceValidationError) as err:
        await action("status", "missing")
    assert err.value.translation_key == "live_status_site_unavailable"
    gateway.return_value = None
    assert (await action())["status"] == "gateway_unavailable"
    gateway.return_value = RANDOM_SERIAL
    assert (await action("display", confirm=True))["status"] == "capture_required"
    assert (await action())["status"] == "capturing"
    receive = await receive_queue.get()
    receive(replace(_frame(), battery_w=100))
    assert displayed_values() == [600, -200, 50, 450, 52]
    with monkeypatch.context() as patch:
        poll_value = Mock(return_value=650)
        patch.setattr(entities[0], "_polled_native_value", poll_value)
        report = await action("status")
        assert report["polling_state_source"] == "home_assistant"
        assert report["polling"]["current_production_power"]["state"] == "0.6"
        assert report["polling"]["current_production_power"]["unit"] == "kW"
        assert report["polling"]["current_production_power"]["method"] == "customized"
        charge = report["polling"]["battery_overall_charge"]
        assert charge["battery_poll_received_at_utc"] == charge_poll.isoformat()
        assert charge["charge_aggregation"] == "computed"
        poll_value.assert_not_called()
    await action("stop")
    assert (await action("display", confirm=True))["status"] == "capture_required"
    assert (await action())["status"] == "capturing"
    receive = await receive_queue.get()
    receive(replace(_frame(), grid_w=0))
    await action("stop")
    gateway.return_value = f"{RANDOM_SERIAL}-different"
    assert (await action("display", confirm=True))["status"] == "capture_required"
    gateway.return_value = RANDOM_SERIAL

    assert (await action("display"))["status"] == "confirmation_required"
    assert (await action("display", confirm=True))["status"] == "displaying"
    receive = await receive_queue.get()
    frame = _frame()
    receive(frame)
    await hass.async_block_till_done()
    assert displayed_values() == [1000, 500, -100, 1400, 75]
    assert stored_power_values() == [600, -200, 50, 450]
    registry = er.async_get(hass)
    grid = entities[1]
    old_grid_id = grid.entity_id
    new_grid_id = "sensor.renamed_trial_grid_power"
    before_rename = (await action("status"))["polling"]["grid_power"]
    registry.async_update_entity(old_grid_id, new_entity_id=new_grid_id)
    await hass.async_block_till_done()
    assert grid.entity_id == new_grid_id
    assert hass.states.get(old_grid_id) is None
    assert displayed_values() == [1000, 500, -100, 1400, 75]
    assert stored_power_values() == [600, -200, 50, 450]
    assert (await action("status"))["polling"]["grid_power"] == before_rename

    for unit, expected in (("W", "600"), ("kW", "0.6")):
        registry.async_update_entity_options(
            entities[0].entity_id, "sensor", {"unit_of_measurement": unit}
        )
        await hass.async_block_till_done()
        reading = (await action("status"))["polling"]["current_production_power"]
        assert (reading["unit"], reading["state"]) == (unit, expected)
        assert reading["method"] == "customized"
    for entity in entities:
        attrs = hass.states.get(entity.entity_id).attributes
        assert "live_status_received_at_utc" in entity._unrecorded_attributes
        assert attrs["source"] == "live_status"
        assert attrs["live_status_received_at_utc"] == frame.received_at.isoformat()
        assert "sampled_at_utc" not in attrs

    readings[0] = 700
    coord.async_update_listeners()
    await hass.async_block_till_done()
    assert displayed_values() == [1000, 500, -100, 1400, 75]
    assert stored_power_values() == [700, -200, 50, 550]
    with monkeypatch.context() as patch:
        poll_value = Mock(return_value=800)
        patch.setattr(entities[0], "_polled_native_value", poll_value)
        report = await action("status")
        assert report["polling_state_source"] == "polling_cache"
        assert report["polling"]["current_production_power"]["state"] == "0.7"
        assert report["polling"]["current_production_power"]["unit"] == "kW"
        poll_value.assert_not_called()
    assert report["polling"]["site_consumption_power"]["state"] == "550"
    assert report["polling"]["grid_power"]["sampled_at_utc"] == sample_at
    assert report["polling"]["battery_overall_charge"][
        "comparison_updated_at_utc"
    ].endswith("+00:00")
    assert (
        hass.states.get(entities[4].entity_id).attributes["charge_aggregation"]
        == "user supplied"
    )
    coord._battery_aggregate_charge_pct = 80
    mismatched = (await action("status"))["polling"]["battery_overall_charge"]
    assert mismatched["state"] == "52"
    assert mismatched["battery_poll_received_at_utc"] is None
    assert mismatched["charge_aggregation"] is None
    coord._battery_aggregate_charge_pct = 52.7
    assert report["frames"] == [frame.as_dict()]
    with monkeypatch.context() as patch:
        poll_value = Mock(wraps=grid._polled_native_value)
        patch.setattr(grid, "_polled_native_value", poll_value)
        patch.setattr(grid, "_polled_available", lambda: False)
        coord.async_update_listeners()
        await hass.async_block_till_done()
        poll_value.assert_not_called()
        assert (await action("status"))["polling"]["grid_power"][
            "sampled_at_utc"
        ] is None
        assert (await action("stop"))["source"] == "polling"
        assert hass.states.get(grid.entity_id).state == "unavailable"
    coord.async_update_listeners()
    await hass.async_block_till_done()
    assert displayed_values() == [700, -200, 50, 550, 52]
    assert all(
        "source" not in hass.states.get(entity.entity_id).attributes
        for entity in entities
    )
    readings[1] = None
    monkeypatch.setattr(entities[2], "_polled_available", lambda: False)
    coord.async_update_listeners()
    await hass.async_block_till_done()
    report = await action("status")
    assert report["polling"]["grid_power"]["state"] == "unknown"
    assert report["polling"]["battery_power"]["state"] == "unavailable"
    readings[1] = -200
    monkeypatch.setattr(entities[2], "_polled_available", lambda: True)
    coord.async_update_listeners()
    await hass.async_block_till_done()
    assert (await action("display", confirm=True))["status"] == "displaying"
    receive = await receive_queue.get()
    monkeypatch.setattr(live_status, "_DISPLAY_UPDATE_INTERVAL_S", 0)
    receive(_frame())
    assert displayed_values() == [1000, 500, -100, 1400, 75]
    next_frame = LiveStatusFrame(2000, 1750, -500, 250, 81, dt_util.utcnow())
    receive(next_frame)
    assert displayed_values() == [2000, -500, 250, 1750, 81]
    assert all(
        hass.states.get(entity.entity_id).attributes["live_status_received_at_utc"]
        == next_frame.received_at.isoformat()
        for entity in entities
    )
    removal_states = {entity.entity_id: [] for entity in entities}
    unsubscribe = async_track_state_change_event(
        hass,
        list(removal_states),
        lambda event: removal_states[event.data["entity_id"]].append(
            event.data["new_state"]
        ),
    )
    trial = config_entry.runtime_data.live_status
    if removal == "bulk":
        with trial.defer_removal_fallback():
            await platform.async_reset()
        removed = entities
    elif removal == "partial_failure":
        battery = entities[2]
        with (
            pytest.raises(RuntimeError, match="Platform unload failed"),
            trial.defer_removal_fallback(),
        ):
            await platform.async_remove_entity(battery.entity_id)
            replacement = EnphaseBatteryPowerSensor(coord)
            monkeypatch.setattr(replacement, "_polled_available", lambda: True)
            monkeypatch.setattr(
                replacement, "_polled_native_value", lambda: readings[2]
            )
            await platform.async_add_entities([replacement])
            assert replacement.entity_id == battery.entity_id
            raise RuntimeError("Platform unload failed")
        assert displayed_values() == [700, -200, 50, 550, 52]
        assert all(
            "live_status_received_at_utc"
            not in hass.states.get(entity.entity_id).attributes
            for entity in entities
        )
        removed = []
    else:
        await platform.async_remove_entity(entities[0].entity_id)
        removed = entities[:1]
    await hass.async_block_till_done()
    unsubscribe()
    for entity in removed:
        assert [state.state for state in removal_states[entity.entity_id]] == [
            "unavailable"
        ]
    await platform.async_reset()
    assert stored_power_values() == [700, -200, 50, 550]
    config_entry._async_set_state(hass, ConfigEntryState.NOT_LOADED, None)


async def test_legacy_polling_restore_accepts_custom_source_attribute(
    coordinator_factory,
):
    sensor = EnphaseGridPowerSensor(coordinator_factory())
    timestamp = dt_util.utcnow().timestamp()
    sensor.async_get_last_state = AsyncMock(
        return_value=State(
            "sensor.grid_power",
            "3700",
            {
                "source": "live_status",
                "unit_of_measurement": "W",
                "method": "lifetime_energy_window",
                "last_flow_kwh": {"grid_import": 5.0},
                "last_sample_ts": timestamp,
                "last_energy_ts": timestamp,
            },
        )
    )
    sensor.async_get_last_extra_data = AsyncMock(return_value=None)

    await sensor._async_restore_power()

    assert sensor._last_flow_kwh == {"grid_import": 5.0}
    assert sensor._last_sample_ts == timestamp
