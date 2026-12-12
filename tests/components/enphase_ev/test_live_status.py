"""Exercise the bounded site Live Status capture and display trial."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import timedelta
import json
import logging
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, Mock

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
    LiveChargerPower,
    LivePowerSample,
    LiveStatusFrame,
    LiveStatusFrameRejection,
    LiveStatusPowerMatch,
)
from custom_components.enphase_ev.const import DOMAIN, OPT_USE_15_MINUTE_POWER_AVERAGE
from custom_components.enphase_ev.runtime_data import EnphaseRuntimeData
from custom_components.enphase_ev.sensor import (
    EnphaseBatteryModeSensor,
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


@pytest.mark.parametrize(
    ("mode", "generator", "expected_mode", "expected_generator"),
    [
        (b"\x20\x00", b"\x40\x06", "backup_only", "OPER_RELAY_GEN_OPEN"),
        (b"\x20\x01", b"\x40\x07", "self-consumption", "OPER_RELAY_GEN_CLOSED"),
        (b"\x20\x02", b"\x40\x08", "cost_savings", "OPER_RELAY_GEN_STARTUP"),
        (b"", b"\x40\x09", None, "OPER_RELAY_GEN_SYNC_READY"),
        (b"\x20" + _varint(-1), b"\x40\x0a", None, "OPER_RELAY_GEN_AC_STABLE"),
        (b"\x20\x03", b"\x40\x0b", None, "OPER_RELAY_GEN_AC_UNSTABLE"),
        (b"\x20\x01\x20\x02", b"\x40\x02", None, None),
        (_group(4, b""), _group(8, b""), None, None),
        (b"", b"", None, None),
    ],
)
def test_optional_gateway_mode_and_generator_relay(
    mode, generator, expected_mode, expected_generator
):
    frame = make_client()._decode_live_status_frame(
        _group(3, _meters() + generator) + mode
    )
    assert isinstance(frame, LiveStatusFrame)
    assert frame.grid_relay == "OPER_RELAY_CLOSED"
    assert frame.as_dict()["gateway_battery_mode"] == expected_mode
    assert frame.as_dict()["generator_relay_status"] == expected_generator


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


def _charger_payload(serial, watts):
    return json.dumps({"sn": serial, "power_W": watts}).encode()


def _mqtt_response_error(status, header):
    return aiohttp.ClientResponseError(
        Mock(),
        (),
        status=status,
        headers={"Retry-After": header} if header is not None else None,
    )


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


@pytest.mark.parametrize(
    ("payload", "watts"),
    [
        ({"sn": RANDOM_SERIAL, "power_W": 7080.29}, 7080.29),
        ({"sn": RANDOM_SERIAL, "power_W": 0}, 0.0),
        ({"sn": RANDOM_SERIAL, "power_W": 22_100}, 22_100.0),
        ({"sn": RANDOM_SERIAL, "power_W": -1}, None),
        ({"sn": RANDOM_SERIAL, "power_W": True}, None),
        ({"sn": RANDOM_SERIAL, "power_W": float("nan")}, None),
        ({"sn": RANDOM_SERIAL, "power_W": 100_000}, None),
        ({"sn": RANDOM_SERIAL, "power_W": "1500"}, None),
        ({"sn": RANDOM_SERIAL, "power_imp": {"agg": 1500}}, None),
        ({"sn": "different", "power_W": 7080.29}, None),
        ([{"sn": RANDOM_SERIAL, "power_W": 7080.29}], None),
        (b'{"power_W":3,"power_W":5}', None),
        (b"not-json", None),
    ],
)
def test_charger_power_requires_matching_json_and_explicit_watts(payload, watts):
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    sample = mqtt._decode_live_charger_power(RANDOM_SERIAL, body)
    if watts is None:
        assert sample is None
    else:
        assert sample.serial == RANDOM_SERIAL
        assert sample.watts == watts


@pytest.mark.parametrize("grant", [b"\x00", b"\x80", b"\x00\x00"])
async def test_scheduled_live_power_subscribes_to_charger_on_the_site_socket(grant):
    client = make_client()
    site_topic = "v1/live-stream/example"
    charger_topic = f"v1/evse/prod/live-stream/{RANDOM_SERIAL}"
    client.site_livestream_authorizer = AsyncMock(return_value=_authorizer())
    client.start_live_stream = AsyncMock(
        return_value={
            "data": {
                "liveStreamTopicList": [
                    f"v2/evse/prod/live-stream/{RANDOM_SERIAL}",
                    "v1/evse/prod/live-stream/not-a-site-charger",
                    "v1/evse/prod/live-stream/+",
                    15,
                    charger_topic,
                ]
            }
        }
    )
    meter_requested = asyncio.Event()

    async def trigger(*_args, **_kwargs):
        meter_requested.set()

    client.trigger_message = AsyncMock(side_effect=trigger)
    site = client._mqtt_packet(
        0x30, client._mqtt_string(site_topic) + _group(3, _meters())
    )

    def charger(watts, header=0x30):
        return client._mqtt_packet(
            header,
            client._mqtt_string(charger_topic)
            + json.dumps({"sn": RANDOM_SERIAL, "power_W": watts}).encode(),
        )

    class Socket(_WebSocket):
        async def receive(self, *, timeout):
            message = await super().receive(timeout=timeout)
            if message.type is aiohttp.WSMsgType.BINARY and message.data == charger(
                7080.29
            ):
                await asyncio.wait_for(meter_requested.wait(), 1)
            return message

    ws = Socket(
        b"\x20\x02\x00\x00",
        b"\x90\x03\x00\x01\x00",
        charger(50),
        site,
        client._mqtt_packet(
            0x30, client._mqtt_string(site_topic) + _group(3, _meters(charge=90))
        ),
        client._mqtt_packet(0x90, b"\x00\x02" + grant),
        charger(500, header=0x31),
        client._mqtt_packet(
            0x30, client._mqtt_string("v1/evse/prod/live-stream/other") + b"{}"
        ),
        client._mqtt_packet(0x30, client._mqtt_string(charger_topic) + b"{}"),
        charger(7080.29),
    )
    client._s.ws_connect = Mock(return_value=ws)
    published = Mock()

    sample = await client.read_live_power_with_chargers(
        RANDOM_SERIAL,
        (RANDOM_SERIAL,),
        meter_requests=frozenset({RANDOM_SERIAL}),
        publish=published,
    )

    assert sample.site.home_w == 700
    assert sample.site.battery_charge_pct == 75
    assert [call.args[0] for call in published.call_args_list] == [
        sample.site,
        *sample.chargers,
    ]
    client.start_live_stream.assert_awaited_once_with(allow_reauth=False)
    assert b"evse-count=1" in ws.sent[0]
    assert b"env=prod" in ws.sent[0]
    assert ws.sent[1] == client._mqtt_subscribe_packet(site_topic)
    assert ws.sent[2] == client._mqtt_packet(
        0x82, b"\x00\x02" + client._mqtt_string(charger_topic) + b"\x00"
    )
    if grant == b"\x00":
        assert [reading.watts for reading in sample.chargers] == [7080.29]
        client.trigger_message.assert_awaited_once_with(
            RANDOM_SERIAL, "MeterValues", allow_reauth=False
        )
    else:
        assert sample.chargers == ()
        client.trigger_message.assert_not_called()
    assert ws.closed


@pytest.mark.parametrize(
    "activation",
    [
        None,
        {"data": {}},
        {"data": {"liveStreamTopicList": ["unknown"]}},
        aiohttp.ClientError(),
    ],
)
async def test_failed_charger_activation_keeps_the_existing_gateway_sample(activation):
    client = make_client()
    client.site_livestream_authorizer = AsyncMock(return_value=_authorizer())
    if isinstance(activation, Exception):
        client.start_live_stream = AsyncMock(side_effect=activation)
    else:
        client.start_live_stream = AsyncMock(return_value=activation)
    topic = client._mqtt_string("v1/live-stream/example")
    ws = _WebSocket(
        b"\x20\x02\x00\x00",
        b"\x90\x03\x00\x01\x00",
        client._mqtt_packet(0x30, topic + _group(3, _meters())),
    )
    client._s.ws_connect = Mock(return_value=ws)

    sample = await client.read_live_power_with_chargers(
        RANDOM_SERIAL,
        (RANDOM_SERIAL,),
        meter_requests=frozenset(),
    )

    assert sample.site.home_w == 700
    assert sample.chargers == ()
    assert b"env=production" in ws.sent[0]
    assert len(ws.sent) == 2


async def test_charger_mqtt_handshake_error_retries_the_gateway_subscription():
    client = make_client()
    client.site_livestream_authorizer = AsyncMock(return_value=_authorizer())
    client.start_live_stream = AsyncMock(
        return_value={
            "data": {
                "liveStreamTopicList": [f"v1/evse/prod/live-stream/{RANDOM_SERIAL}"]
            }
        }
    )
    rejected = _WebSocket(b"\x20\x02\x00\x05")
    topic = client._mqtt_string("v1/live-stream/example")
    site = _WebSocket(
        b"\x20\x02\x00\x00",
        b"\x90\x03\x00\x01\x00",
        client._mqtt_packet(0x30, topic + _group(3, _meters())),
    )
    client._s.ws_connect = Mock(side_effect=[rejected, site])

    sample = await client.read_live_power_with_chargers(
        RANDOM_SERIAL, (RANDOM_SERIAL,), meter_requests=frozenset()
    )

    assert sample.site.home_w == 700
    assert sample.chargers == ()
    assert b"evse-count=1" in rejected.sent[0]
    assert b"evse-count=" not in site.sent[0]
    assert rejected.closed and site.closed


@pytest.mark.parametrize(
    ("has_site_frame", "combined_terminal", "fallback_works"),
    [
        (True, aiohttp.WSMsgType.ERROR, False),
        (False, aiohttp.WSMsgType.ERROR, True),
        (False, aiohttp.WSMsgType.CLOSE, True),
        (False, aiohttp.WSMsgType.ERROR, False),
    ],
)
async def test_combined_socket_failure_uses_a_site_frame_or_retries_site_only(
    has_site_frame,
    combined_terminal,
    fallback_works,
):
    client = make_client()
    client.site_livestream_authorizer = AsyncMock(return_value=_authorizer())
    charger_topic = f"v1/evse/prod/live-stream/{RANDOM_SERIAL}"
    client.start_live_stream = AsyncMock(
        return_value={"data": {"liveStreamTopicList": [charger_topic]}}
    )
    client.trigger_message = AsyncMock()
    topic = client._mqtt_string("v1/live-stream/example")
    frames = (
        (client._mqtt_packet(0x30, topic + _group(3, _meters())),)
        if has_site_frame
        else ()
    )
    ws = _WebSocket(
        b"\x20\x02\x00\x00",
        b"\x90\x03\x00\x01\x00",
        b"\x90\x03\x00\x02\x00",
        *frames,
        combined_terminal,
    )
    fallback = _WebSocket(
        b"\x20\x02\x00\x00",
        b"\x90\x03\x00\x01\x00",
        (
            client._mqtt_packet(0x30, topic + _group(3, _meters()))
            if fallback_works
            else aiohttp.WSMsgType.ERROR
        ),
    )
    client._s.ws_connect = Mock(side_effect=[ws, fallback])

    async def read():
        return await client.read_live_power_with_chargers(
            RANDOM_SERIAL, (RANDOM_SERIAL,), meter_requests=frozenset()
        )

    if has_site_frame or fallback_works:
        sample = await read()
        assert sample.site.home_w == 700
        assert sample.chargers == ()
    else:
        with pytest.raises(aiohttp.ClientConnectionError):
            await read()
    client.trigger_message.assert_not_awaited()
    assert client._s.ws_connect.call_count == (1 if has_site_frame else 2)
    assert ws.closed


@pytest.mark.parametrize("on_demand", [False, True])
@pytest.mark.parametrize("stalled_subscription", [False, True])
async def test_silent_combined_socket_leaves_time_for_site_only_read(
    monkeypatch,
    on_demand,
    stalled_subscription,
):
    monkeypatch.setattr(dashboard_surface, "_COMBINED_SITE_START_TIMEOUT_S", 0.02)
    client = make_client()
    client.site_livestream_authorizer = AsyncMock(return_value=_authorizer())
    charger_topic = f"v1/evse/prod/live-stream/{RANDOM_SERIAL}"
    client.start_live_stream = AsyncMock(
        return_value={"data": {"liveStreamTopicList": [charger_topic]}}
    )
    charger_packet = client._mqtt_packet(
        0x30,
        client._mqtt_string(charger_topic)
        + json.dumps({"sn": RANDOM_SERIAL, "power_W": 7080.29}).encode(),
    )

    class CombinedSocket(_WebSocket):
        async def send_bytes(self, data):
            if stalled_subscription and len(self.sent) == 2:
                await asyncio.Event().wait()
            await super().send_bytes(data)

    combined = CombinedSocket(
        b"\x20\x02\x00\x00",
        b"\x90\x03\x00\x01\x00",
        b"\x90\x03\x00\x02\x00",
        charger_packet,
        TimeoutError,
    )
    site_topic = client._mqtt_string("v1/live-stream/example")
    site = _WebSocket(
        b"\x20\x02\x00\x00",
        b"\x90\x03\x00\x01\x00",
        client._mqtt_packet(0x30, site_topic + _group(3, _meters())),
        aiohttp.WSMsgType.CLOSE,
    )
    client._s.ws_connect = Mock(side_effect=[combined, site])

    if on_demand:
        published, finished, charger = Mock(), Mock(), Mock()
        await asyncio.wait_for(
            client.stream_live_power(
                RANDOM_SERIAL,
                published,
                finished,
                Mock(),
                charger_serials=(RANDOM_SERIAL,),
                receive_charger=charger,
            ),
            2,
        )
        assert published.call_args.args[0].home_w == 700
        if stalled_subscription:
            charger.assert_not_called()
        else:
            assert charger.call_args.args[0].watts == 7080.29
        finished.assert_called_once()
    else:
        result = await asyncio.wait_for(
            client.read_live_power_with_chargers(
                RANDOM_SERIAL,
                (RANDOM_SERIAL,),
                meter_requests=frozenset(),
            ),
            2,
        )
        assert result.site.home_w == 700
        assert [reading.watts for reading in result.chargers] == (
            [] if stalled_subscription else [7080.29]
        )
    assert b"evse-count=" in combined.sent[0]
    assert b"evse-count=" not in site.sent[0]
    assert combined.closed and site.closed


async def test_short_authorizer_window_remains_available_to_the_site():
    client = make_client()
    client.site_livestream_authorizer = AsyncMock(
        return_value=_authorizer(live_stream_duration=1)
    )
    client.start_live_stream = AsyncMock()
    topic = client._mqtt_string("v1/live-stream/example")
    site = _WebSocket(
        b"\x20\x02\x00\x00",
        b"\x90\x03\x00\x01\x00",
        client._mqtt_packet(0x30, topic + _group(3, _meters())),
    )
    client._s.ws_connect = Mock(return_value=site)

    result = await client.read_live_power_with_chargers(
        RANDOM_SERIAL, (RANDOM_SERIAL,), meter_requests=frozenset()
    )

    assert result.site.home_w == 700
    assert result.chargers == ()
    client.start_live_stream.assert_not_awaited()


@pytest.mark.parametrize(("status", "header"), [(429, None), (429, "60"), (503, "60")])
async def test_combined_handshake_rate_limit_skips_a_second_socket(status, header):
    client = make_client()
    client.site_livestream_authorizer = AsyncMock(return_value=_authorizer())
    client.start_live_stream = AsyncMock(
        return_value={
            "data": {
                "liveStreamTopicList": [f"v1/evse/prod/live-stream/{RANDOM_SERIAL}"]
            }
        }
    )
    retry = _mqtt_response_error(status, header)
    client._s.ws_connect = Mock(side_effect=retry)

    with pytest.raises(aiohttp.ClientResponseError) as error:
        await client.read_live_power_with_chargers(
            RANDOM_SERIAL, (RANDOM_SERIAL,), meter_requests=frozenset()
        )

    assert error.value is retry
    client._s.ws_connect.assert_called_once()


@pytest.mark.parametrize("operation", ["activation", "meter_values"])
@pytest.mark.parametrize(("header", "delay"), [(None, 120), ("60", 60)])
async def test_charger_retry_after_does_not_back_off_gateway_frames(
    operation, header, delay, advance_enphase_loop_time
):
    client = make_client()
    client.site_livestream_authorizer = AsyncMock(return_value=_authorizer())
    charger = f"v1/evse/prod/live-stream/{RANDOM_SERIAL}"
    error = _mqtt_response_error(429, header)

    def gateway():
        topic = client._mqtt_string("v1/live-stream/example")
        return _WebSocket(
            b"\x20\x02\x00\x00",
            b"\x90\x03\x00\x01\x00",
            client._mqtt_packet(0x30, topic + _group(3, _meters())),
        )

    if operation == "activation":
        client.start_live_stream = AsyncMock(side_effect=error)
        first = gateway()
    else:
        requested = asyncio.Event()

        async def meter(*_args, **_kwargs):
            requested.set()
            raise error

        client.start_live_stream = AsyncMock(
            return_value={"data": {"liveStreamTopicList": [charger]}}
        )
        client.trigger_message = AsyncMock(side_effect=meter)

        class Socket(_WebSocket):
            async def receive(self, *, timeout):
                message = await super().receive(timeout=timeout)
                if message.type is aiohttp.WSMsgType.CLOSE:
                    await asyncio.wait_for(requested.wait(), 1)
                return message

        first = Socket(
            *gateway().messages, b"\x90\x03\x00\x02\x00", aiohttp.WSMsgType.CLOSE
        )

    second = gateway()
    recovered = _WebSocket(
        *gateway().messages,
        b"\x90\x03\x00\x02\x00",
        client._mqtt_packet(
            0x30,
            client._mqtt_string(charger) + _charger_payload(RANDOM_SERIAL, 7000),
        ),
    )
    client._s.ws_connect = Mock(side_effect=[first, second, recovered])
    for elapsed in (0, delay - 5):
        advance_enphase_loop_time(elapsed)
        sample = await client.read_live_power_with_chargers(
            RANDOM_SERIAL, (RANDOM_SERIAL,), meter_requests=frozenset({RANDOM_SERIAL})
        )
        assert sample.site.home_w == 700
        assert sample.chargers == ()
    client.start_live_stream.assert_awaited_once_with(allow_reauth=False)
    assert b"evse-count=" not in second.sent[0]

    advance_enphase_loop_time(6)
    client.start_live_stream = AsyncMock(
        return_value={"data": {"liveStreamTopicList": [charger]}}
    )
    sample = await client.read_live_power_with_chargers(
        RANDOM_SERIAL, (RANDOM_SERIAL,), meter_requests=frozenset()
    )
    assert sample.site.home_w == 700
    assert sample.chargers[0].watts == 7000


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


async def test_diagnostic_display_keeps_scheduled_modes_out_of_trial(
    hass, trial_listeners
):
    trial, _, _ = trial_listeners
    frame = replace(
        _frame(), grid_relay="OPER_RELAY_OPEN", gateway_battery_mode="cost_savings"
    )
    trial.start_sampling(
        hass,
        lambda: RANDOM_SERIAL,
        AsyncMock(return_value=frame),
        interval=timedelta(seconds=60),
    )
    seen = []
    trial.subscribe_modes(lambda: seen.append(trial.mode_snapshot))

    async def capture(_serial, receive, _ended):
        receive(replace(frame, grid_relay="OPER_RELAY_CLOSED"))
        assert trial.source == "live_status"
        assert trial.grid_mode_snapshot is None
        assert seen[-1] is None
        trial._clear_site_sample()
        assert trial.mode_snapshot is None

    try:
        await trial._sample_task
        assert seen == [frame]
        trial.start(hass, capture, RANDOM_SERIAL, display=True)
        await trial._task
        assert seen == [frame, None, None]
        assert trial.source == "polling"
    finally:
        await trial.async_stop()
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


async def test_scheduled_mqtt_refresh_and_expiry(
    hass, trial_listeners, advance_enphase_loop_time
):
    trial, writes, _ = trial_listeners
    first, second = _frame(74), _frame(75)
    events = asyncio.Queue()

    async def sample(serial, _publish):
        assert serial == RANDOM_SERIAL
        events.put_nowait(trial.source)
        return next(frames, None)

    frames = iter((first, second))
    trial.start_sampling(
        hass, lambda: RANDOM_SERIAL, sample, interval=timedelta(seconds=30)
    )
    try:
        assert await asyncio.wait_for(events.get(), 1) == "polling"
        assert trial.snapshot is first
        advance_enphase_loop_time(31)
        assert await asyncio.wait_for(events.get(), 1) == "mqtt_sample"
        assert trial.snapshot is second
        advance_enphase_loop_time(31)
        assert await asyncio.wait_for(events.get(), 1) == "mqtt_sample"
        assert trial.snapshot is second
        advance_enphase_loop_time(31)
        assert await asyncio.wait_for(events.get(), 1) == "polling"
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


async def test_charger_freshness_and_subscription_are_independent_of_site_frames(
    hass,
    trial_listeners,
    monkeypatch,
):
    trial, writes, _ = trial_listeners
    charger_write = Mock()
    unsubscribe = trial.subscribe_charger(RANDOM_SERIAL, charger_write)
    scheduled = LiveChargerPower(RANDOM_SERIAL, 7080.29, dt_util.utcnow())
    live = replace(scheduled, watts=7074.55)

    async def stream(*_args):
        await asyncio.Event().wait()

    trial.start_sampling(
        hass,
        lambda: RANDOM_SERIAL,
        AsyncMock(return_value=LivePowerSample(None, (scheduled,))),
        interval=timedelta(minutes=5),
    )
    try:
        assert await trial.async_wait_for_sample()
        assert trial.snapshot is None
        assert trial.charger_reading(RANDOM_SERIAL) == ("mqtt_sample", scheduled)
        trial.receive_live_charger(live)
        assert charger_write.call_count == 1

        monkeypatch.setattr(live_status, "_LIVE_CHARGER_FRESHNESS_S", 0.02)
        assert trial.start_live_power(hass, stream, RANDOM_SERIAL)
        trial.receive_live_charger(replace(live, serial="other-charger"))
        assert trial.charger_reading("other-charger") is None
        trial.receive_live_charger(live)
        trial.receive_live_charger(replace(live, watts=0.0))
        assert trial.charger_reading(RANDOM_SERIAL)[1].watts == 0
        await asyncio.sleep(0.04)
        assert trial.charger_reading(RANDOM_SERIAL) == ("mqtt_sample", scheduled)
        assert charger_write.call_count == 4
        writes.assert_not_called()
        trial.receive_live_charger(live)
        unsubscribe()
        assert charger_write.call_count == 5
        assert trial.charger_reading(RANDOM_SERIAL) is None
    finally:
        await trial.async_stop()
        await trial.async_stop_sampling()


async def test_scheduled_charger_sample_is_replaced_and_falls_back_on_a_missed_poll(
    hass,
    trial_listeners,
):
    trial, writes, _ = trial_listeners
    notifications = Mock()
    unobserve = trial.subscribe_charger(RANDOM_SERIAL, notifications)
    replacement = Mock()
    trial.subscribe_charger(RANDOM_SERIAL, replacement)
    unobserve()
    reading = LiveChargerPower(RANDOM_SERIAL, 7100.0, dt_util.utcnow())
    site = _frame()
    read = AsyncMock(
        side_effect=[
            LivePowerSample(site, (reading, replace(reading, serial="unregistered"))),
            LivePowerSample(site, (reading,)),
            LivePowerSample(site, (replace(reading, watts=7090.0),)),
            LivePowerSample(site, ()),
        ]
    )

    async def run_next_poll():
        trial._sample_timer.cancel()
        trial._sample_timer = None
        trial.prime_sampling()
        await trial._sample_task

    trial.start_sampling(
        hass, lambda: RANDOM_SERIAL, read, interval=timedelta(minutes=5)
    )
    try:
        await trial._sample_task
        assert trial.charger_reading(RANDOM_SERIAL)[1].watts == 7100
        _, timer = trial._charger_sample_expiries[RANDOM_SERIAL]
        trial.update_sampling_interval(timedelta(minutes=2))
        assert timer.cancelled()
        _, expiry = trial._charger_sample_expiries[RANDOM_SERIAL]
        await run_next_poll()
        assert trial._charger_sample_expiries[RANDOM_SERIAL][1] is expiry
        replacement.assert_called_once()
        await run_next_poll()
        assert trial.charger_reading(RANDOM_SERIAL)[1].watts == 7090
        _, newest_expiry = trial._charger_sample_expiries[RANDOM_SERIAL]
        assert not newest_expiry.cancelled()
        await run_next_poll()
        assert trial.charger_reading(RANDOM_SERIAL) is None
        assert newest_expiry.cancelled()
        assert trial.snapshot is site
        assert replacement.call_count == 3
        notifications.assert_not_called()
        assert writes.call_count == 20
    finally:
        await trial.async_stop_sampling()


@pytest.mark.parametrize("relay", [None, "OPER_RELAY_CLOSED"])
async def test_scheduled_updates_publish_while_other_chargers_are_pending(
    hass,
    trial_listeners,
    relay,
):
    trial, site_write, _ = trial_listeners
    first_write = Mock()
    second_write = Mock()
    second_serial = "second-charger"
    trial.subscribe_charger(RANDOM_SERIAL, first_write)
    trial.subscribe_charger(second_serial, second_write)
    first = LiveChargerPower(
        RANDOM_SERIAL, 7080.29, dt_util.utcnow() - timedelta(seconds=10)
    )
    second = LiveChargerPower(second_serial, 4600, dt_util.utcnow())
    site = replace(_frame(), grid_relay=relay)
    release = asyncio.Event()
    reported = asyncio.Event()

    async def read(_serial, publish):
        publish(site)
        publish(first)
        reported.set()
        await release.wait()
        publish(second)
        return LivePowerSample(site, (first, second))

    trial.start_sampling(
        hass, lambda: RANDOM_SERIAL, read, interval=timedelta(minutes=5)
    )
    try:
        await asyncio.wait_for(reported.wait(), 1)
        wait_for_relay = asyncio.create_task(trial.async_wait_for_sample())
        await asyncio.sleep(0)
        if relay:
            assert await asyncio.wait_for(wait_for_relay, 1)
        else:
            assert not wait_for_relay.done()
        assert not trial._sample_task.done()
        assert trial.snapshot is site
        assert trial.grid_mode_snapshot == (("on_grid", site) if relay else None)
        assert trial.charger_reading(RANDOM_SERIAL) == ("mqtt_sample", first)
        first_write.assert_called_once()
        second_write.assert_not_called()
        release.set()
        await trial._sample_task
        assert await asyncio.wait_for(wait_for_relay, 1)
        assert site_write.call_count == 5
        first_write.assert_called_once()
        second_write.assert_called_once()
        _, first_expiry = trial._charger_sample_expiries[RANDOM_SERIAL]
        _, second_expiry = trial._charger_sample_expiries[second_serial]
        assert second_expiry.when() - first_expiry.when() == pytest.approx(10, abs=1)
    finally:
        await trial.async_stop_sampling()


async def test_scheduled_charger_reading_past_its_receipt_window_is_ignored(
    hass, trial_listeners
):
    trial, writes, _ = trial_listeners
    charger_write = Mock()
    trial.subscribe_charger(RANDOM_SERIAL, charger_write)
    older = LiveChargerPower(
        RANDOM_SERIAL, 7080.29, dt_util.utcnow() - timedelta(minutes=11)
    )
    trial.start_sampling(
        hass,
        lambda: RANDOM_SERIAL,
        AsyncMock(return_value=LivePowerSample(None, (older,))),
        interval=timedelta(minutes=5),
    )
    try:
        await trial._sample_task
        assert trial.charger_reading(RANDOM_SERIAL) is None
        charger_write.assert_not_called()
        writes.assert_not_called()
    finally:
        await trial.async_stop_sampling()


async def test_failed_unload_republishes_the_charger_fallback(hass, trial_listeners):
    trial, _, _ = trial_listeners
    notified = Mock()
    trial.subscribe_charger(RANDOM_SERIAL, notified)
    reading = LiveChargerPower(RANDOM_SERIAL, 7100.0, dt_util.utcnow())
    trial.start_sampling(
        hass,
        lambda: RANDOM_SERIAL,
        AsyncMock(return_value=LivePowerSample(None, (reading,))),
        interval=timedelta(minutes=5),
    )
    try:
        assert await trial.async_wait_for_sample()
        notified.reset_mock()
        with pytest.raises(RuntimeError, match="unload failed"):
            with trial.defer_removal_fallback():
                await trial.async_stop_sampling()
                notified.assert_not_called()
                raise RuntimeError("unload failed")
        notified.assert_called_once()
        assert trial.charger_reading(RANDOM_SERIAL) is None
    finally:
        await trial.async_stop_sampling()


@pytest.mark.parametrize("seconds", [None, 30, 60, 300])
async def test_site_sample_uses_current_polling_interval(coordinator_factory, seconds):
    coord = coordinator_factory()
    runtime = EnphaseRuntimeData(coord)
    coord.client.read_live_power_sample = AsyncMock(return_value=None)
    coord.update_interval = timedelta(seconds=seconds) if seconds else None
    await runtime.read_live_power_sample("gateway", Mock())
    coord.client.read_live_power_sample.assert_awaited_once_with(
        "gateway", interval_s=seconds or 0.0
    )


@pytest.mark.parametrize(
    ("emea", "battery_country", "site_country", "request_meter"),
    [
        (False, None, None, False),
        (True, None, None, True),
        (None, None, "AU", True),
        (False, None, " nz ", True),
        (False, "US", "AU", False),
        (False, "AU", None, True),
    ],
)
async def test_entry_samples_charger_only_when_status_reports_active_charging(
    coordinator_factory,
    emea,
    battery_country,
    site_country,
    request_meter,
):
    coord = coordinator_factory()
    runtime = EnphaseRuntimeData(coord)
    coord._battery_is_emea = emea
    coord._battery_country_code = battery_country
    if site_country is not None:
        coord.inventory_state.cloud_metadata["country"] = site_country
    runtime.live_status.subscribe_charger(RANDOM_SERIAL, Mock())
    gateway = "gateway"
    site = _frame()
    coord.client.read_live_power_sample = AsyncMock(return_value=site)
    reading = LiveChargerPower(RANDOM_SERIAL, 7080.29, dt_util.utcnow())
    sample = LivePowerSample(site, (reading,))
    coord.client.read_live_power_with_chargers = AsyncMock(return_value=sample)
    coord.data = {RANDOM_SERIAL: {"plugged": True, "actual_charging": False}}
    publish = Mock()

    assert await runtime.read_live_power_sample(gateway, publish) is site
    coord.client.read_live_power_sample.assert_awaited_once_with(
        gateway, interval_s=coord.update_interval.total_seconds()
    )
    coord.client.read_live_power_with_chargers.assert_not_awaited()

    coord.data[RANDOM_SERIAL]["actual_charging"] = True
    assert await runtime.read_live_power_sample(gateway, publish) is sample
    coord.client.read_live_power_with_chargers.assert_awaited_once_with(
        gateway,
        (RANDOM_SERIAL,),
        meter_requests=frozenset({RANDOM_SERIAL}) if request_meter else frozenset(),
        publish=publish,
    )


@pytest.mark.parametrize(
    ("status", "control_flags", "scheduled", "request_meter"),
    [
        ({"charging": "false", "pluggedIn": "0"}, (False, True), False, False),
        ({"charging": "true", "pluggedIn": "0"}, (True, True), False, False),
        ({"charging": False, "pluggedIn": True}, (False, True), False, True),
        (
            {"connectors": [{"connectorStatusType": "CHARGING", "pluggedIn": "1"}]},
            (True, True),
            True,
            True,
        ),
        (
            {"connectors": [{"connectorStatusType": "CHARGING"}]},
            (True, False),
            True,
            False,
        ),
        (
            {"pluggedIn": "0", "connectors": [{"connectorStatusType": "CHARGING"}]},
            (True, True),
            True,
            False,
        ),
    ],
)
async def test_charger_mqtt_uses_explicit_status_flags(
    hass,
    coordinator_factory,
    trial_listeners,
    monkeypatch,
    status,
    control_flags,
    scheduled,
    request_meter,
):
    coord = coordinator_factory()
    serial = next(iter(coord.serials))
    coord.client._json = AsyncMock(
        return_value={"data": {"chargers": [{"sn": serial, **status}]}}
    )
    coord._minimal_setup_refresh_active = True
    coord.data = await coord._async_update_data()
    assert (coord.data[serial]["actual_charging"], coord.data[serial]["plugged"]) == (
        control_flags
    )
    coord._battery_is_emea = True

    runtime = EnphaseRuntimeData(coord)
    runtime.live_status = trial_listeners[0]
    runtime.live_status.subscribe_charger(serial, Mock())
    gateway = "gateway"
    monkeypatch.setattr(coord.inventory_view, "primary_gateway_serial", lambda: gateway)
    site = _frame()
    sample = LivePowerSample(site, ())
    coord.client.read_live_power_sample = AsyncMock(return_value=site)
    coord.client.read_live_power_with_chargers = AsyncMock(return_value=sample)
    coord.client.stream_live_power = AsyncMock()
    publish = Mock()
    meter_requests = frozenset({serial}) if request_meter else frozenset()

    if scheduled:
        assert await runtime.read_live_power_sample(gateway, publish) is sample
        coord.client.read_live_power_with_chargers.assert_awaited_once_with(
            gateway, (serial,), meter_requests=meter_requests, publish=publish
        )
        coord.client.read_live_power_sample.assert_not_awaited()
    else:
        assert await runtime.read_live_power_sample(gateway, publish) is site
        coord.client.read_live_power_sample.assert_awaited_once_with(
            gateway, interval_s=coord.update_interval.total_seconds()
        )
        coord.client.read_live_power_with_chargers.assert_not_awaited()

    assert runtime.start_live_power(hass)
    await asyncio.wait_for(runtime.live_status._task, 1)
    coord.client.stream_live_power.assert_awaited_once_with(
        gateway,
        ANY,
        ANY,
        ANY,
        charger_serials=(serial,),
        meter_requests=meter_requests,
        receive_charger=ANY,
    )


async def test_gateway_change_discards_an_in_flight_charger_sample(
    hass, trial_listeners
):
    trial, writes, _ = trial_listeners
    charger_write = Mock()
    trial.subscribe_charger(RANDOM_SERIAL, charger_write)
    started = asyncio.Event()
    release = asyncio.Event()
    gateway = "original-gateway"

    async def read(serial, _publish):
        assert serial == gateway
        started.set()
        await release.wait()
        return LivePowerSample(
            _frame(), (LiveChargerPower(RANDOM_SERIAL, 7080.29, dt_util.utcnow()),)
        )

    trial.start_sampling(hass, lambda: gateway, read, interval=timedelta(minutes=5))
    try:
        await asyncio.wait_for(started.wait(), 1)
        gateway = "replacement-gateway"
        trial.sync_gateway(lambda: gateway)
        release.set()
        assert await trial.async_wait_for_sample()
        assert trial.snapshot is None
        assert trial.charger_reading(RANDOM_SERIAL) is None
        charger_write.assert_not_called()
        writes.assert_not_called()
    finally:
        await trial.async_stop_sampling()


async def test_shared_mode_attributes_expire_without_changing_controls(
    hass, config_entry, coordinator_factory, trial_listeners
):
    trial, _, _ = trial_listeners
    coord = coordinator_factory()
    coord.config_entry = config_entry
    config_entry.runtime_data = EnphaseRuntimeData(coord)
    config_entry.runtime_data.live_status = trial
    coord._battery_grid_mode = "ImportExport"
    coord.battery_runtime.parse_grid_mode_status_payload(
        {"meters": {"gridRelay": "OPER_RELAY_CLOSED"}}
    )
    battery = EnphaseBatteryModeSensor(coord)
    grid = EnphaseGridModeSensor(coord)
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
    frame = replace(
        _frame(),
        gateway_battery_mode="cost_savings",
        generator_relay_status="OPER_RELAY_GEN_OPEN",
    )

    async def stream(_serial, receive, _ended, _deadline):
        receive(
            replace(
                frame, gateway_battery_mode="backup_only", generator_relay_status=None
            )
        )
        await asyncio.Event().wait()

    try:
        await platform.async_add_entities([battery, grid])
        trial.start_sampling(
            hass,
            lambda: RANDOM_SERIAL,
            AsyncMock(return_value=frame),
            interval=timedelta(seconds=60),
        )
        assert await trial.async_wait_for_sample()
        battery_state = hass.states.get(battery.entity_id)
        grid_state = hass.states.get(grid.entity_id)
        assert battery_state.state == "Import and Export"
        assert battery_state.attributes["gateway_battery_mode"] == "cost_savings"
        assert grid_state.state == "on_grid"
        assert grid_state.attributes["source"] == "livestream_grid_relay"
        assert grid_state.attributes["generator_relay_status"] == "OPER_RELAY_GEN_OPEN"
        timestamp = frame.received_at.isoformat()
        assert (
            battery_state.attributes["gateway_battery_mode_received_at_utc"]
            == timestamp
        )
        assert grid_state.attributes["generator_relay_received_at_utc"] == timestamp
        for entity, value_key, time_key in (
            (battery, "gateway_battery_mode", "gateway_battery_mode_received_at_utc"),
            (grid, "generator_relay_status", "generator_relay_received_at_utc"),
        ):
            assert time_key in entity._unrecorded_attributes
            assert value_key not in entity._unrecorded_attributes
        assert "live_status_received_at_utc" not in grid_state.attributes
        assert not trial.covers_grid_mode_read
        coord._battery_grid_mode = None
        assert trial.start_live_power(hass, stream, RANDOM_SERIAL)
        await hass.async_block_till_done()
        assert hass.states.get(battery.entity_id).state == "unknown"
        assert (
            hass.states.get(battery.entity_id).attributes["gateway_battery_mode"]
            == "backup_only"
        )
        assert (
            "generator_relay_status" not in hass.states.get(grid.entity_id).attributes
        )
        await trial.async_stop()
        assert (
            hass.states.get(battery.entity_id).attributes["gateway_battery_mode"]
            == "cost_savings"
        )
        await trial.async_stop_sampling()
        assert (
            "gateway_battery_mode" not in hass.states.get(battery.entity_id).attributes
        )
        assert (
            "generator_relay_status" not in hass.states.get(grid.entity_id).attributes
        )
    finally:
        await trial.async_stop()
        await trial.async_stop_sampling()
        await platform.async_reset()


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


@pytest.mark.parametrize(
    ("status", "header", "cooldown"),
    [(429, None, 120), (429, "900", 900), (503, None, 30)],
)
async def test_scheduled_mqtt_backs_off_and_recovers(
    hass, trial_listeners, advance_enphase_loop_time, status, header, cooldown
):
    trial, _, _ = trial_listeners
    error = _mqtt_response_error(status, header)
    attempted = asyncio.Event()
    frame = _frame()

    outcomes = iter((error, frame))

    async def read(_serial, _publish):
        result = next(outcomes)
        if isinstance(result, Exception):
            raise result
        attempted.set()
        return result

    sample = AsyncMock(side_effect=read)
    loop = asyncio.get_running_loop()
    started = loop.time()
    trial.start_sampling(
        hass, lambda: RANDOM_SERIAL, sample, interval=timedelta(seconds=30)
    )
    try:
        await trial._sample_task
        completed = loop.time()
        if cooldown > 30:
            # Let the already scheduled tick encounter the cooldown first.
            advance_enphase_loop_time(31)
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            trial.update_sampling_interval(timedelta(seconds=60))
        deadline = trial._sample_timer.when()
        assert started + cooldown <= deadline <= completed + cooldown
        sample.assert_awaited_once()
        assert trial.source == "polling"

        advance_enphase_loop_time(deadline - loop.time() + 1)
        await asyncio.wait_for(attempted.wait(), 1)
        await trial._sample_task
        assert sample.await_count == 2
        assert trial.snapshot is frame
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
        read.assert_awaited_once_with(RANDOM_SERIAL, ANY)
    finally:
        await trial.async_stop_sampling()


@pytest.mark.parametrize("first_frame", [False, True])
async def test_live_power_expires_and_cleans_up(
    hass, trial_listeners, advance_enphase_loop_time, first_frame
):
    trial, _, _ = trial_listeners
    sample_closed = asyncio.Event()
    sample_started = asyncio.Event()
    stream_started = asyncio.Event()

    async def sample(_serial, _publish):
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
        advance_enphase_loop_time(6 if first_frame else 26)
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

    async def sample(_serial, _publish):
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


def test_live_status_meter_requirements_allow_nonbattery_frames_only_when_discovered():
    client = make_client()
    solar = _group(1, b"\x08" + _varint(1200_000))
    meters = (
        solar
        + _group(3, b"\x08" + _varint(-200_000))
        + _group(4, b"\x08" + _varint(1000_000))
    )
    assert isinstance(
        client._decode_live_status_frame(_group(3, meters)), LiveStatusFrameRejection
    )
    client.live_power_fields = frozenset({"solar_w", "home_w", "grid_w"})
    frame = client._decode_live_status_frame(_group(3, meters))
    assert isinstance(frame, LiveStatusFrame)
    assert (frame.solar_w, frame.home_w, frame.grid_w) == (1200, 1000, -200)
    assert frame.battery_w is frame.battery_charge_pct is None
    assert isinstance(
        client._decode_live_status_frame(_group(3, solar)), LiveStatusFrameRejection
    )
    client.live_power_fields = frozenset({"solar_w"})
    frame = client._decode_live_status_frame(_group(3, solar + b"\x30\xff\x01"))
    assert isinstance(frame, LiveStatusFrame)
    assert frame.solar_w == 1200
    assert (
        frame.home_w
        is frame.grid_w
        is frame.battery_w
        is frame.battery_charge_pct
        is None
    )
    assert isinstance(
        client._decode_live_status_frame(_group(3, b"")), LiveStatusFrameRejection
    )


async def test_live_power_rechecks_requirements_after_inventory_change(hass):
    trial = live_status.LiveStatusRuntime()
    trial.subscribe(
        "battery_overall_charge",
        Mock(),
        lambda: None,
        entity_id=lambda: "sensor.charge",
    )
    trial.configure_fields(frozenset({"solar_w"}))
    assert "battery_charge_pct" not in trial.sensor_entity_ids
    trial.subscribe("current_production_power", Mock(), lambda: None)
    assert trial.sensors_ready

    async def capture(_serial, receive, _ended):
        receive(LiveStatusFrame(800, None, None, None, None, dt_util.utcnow()))

    trial.start(hass, capture, RANDOM_SERIAL, display=False)
    await trial._task
    assert not trial.has_capture_evidence(RANDOM_SERIAL)
    assert trial.report()["complete_frames"] == 1

    started = asyncio.Event()

    async def stream(_serial, receive, _ended, _deadline):
        receive(LiveStatusFrame(800, None, None, None, None, dt_util.utcnow()))
        started.set()
        await asyncio.Event().wait()

    assert trial.start_live_power(hass, stream, RANDOM_SERIAL)
    await asyncio.wait_for(started.wait(), 2)
    assert trial.snapshot.solar_w == 800
    assert trial.frame_for("battery_overall_charge") is None
    trial.configure_fields(frozenset(live_status.LIVE_STATUS_FIELDS.values()))
    assert not trial.live_power_active
    assert not trial.sensors_ready
    assert trial.snapshot is None
    await trial.async_stop()
