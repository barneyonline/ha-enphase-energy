"""Verify charger subscriptions on the shared Live Status socket."""

import asyncio
import json
from unittest.mock import AsyncMock, Mock, call

import aiohttp
import pytest

from custom_components.enphase_ev.api_client import dashboard_surface, mqtt

from .api_test_helpers import make_client
from .random_ids import RANDOM_SERIAL, generate_serial
from .test_live_status import _authorizer, _group, _meters, _WebSocket


def _lease(topics, duration=900):
    return {"data": {"liveStreamTopicList": topics, "liveStreamDuration": duration}}


async def test_reuse_charger_topics_for_current_serials_until_expiry_or_stop():
    client = make_client()
    other = generate_serial()
    first_topic, other_topic = (
        f"v1/evse/prod/live-stream/{serial}" for serial in (RANDOM_SERIAL, other)
    )
    client.start_live_stream = AsyncMock(
        side_effect=[
            _lease([first_topic, other_topic, f"v2/evse/prod/live-stream/{other}"]),
            _lease([other_topic]),
            _lease([first_topic]),
        ]
    )
    client._json = AsyncMock(return_value={"status": "ok"})

    async def subscribe(serial):
        return await dashboard_surface._live_charger_subscription(
            client, (serial,), frozenset(), Mock()
        )

    assert (await subscribe(RANDOM_SERIAL)).topics == {first_topic: RANDOM_SERIAL}
    assert (await subscribe(other)).topics == {other_topic: other}
    client.start_live_stream.assert_awaited_once_with(allow_reauth=False)

    sessions = client._live_status_sessions
    _, leased_topics = sessions.charger_topic_lease
    sessions.charger_topic_lease = (asyncio.get_running_loop().time(), leased_topics)
    assert (await subscribe(other)).topics == {other_topic: other}
    assert client.start_live_stream.await_count == 2

    assert await client.stop_live_stream() == {"status": "ok"}
    assert client._json.await_args.args[1].endswith("/stop_live_stream")
    assert (await subscribe(RANDOM_SERIAL)).topics == {first_topic: RANDOM_SERIAL}
    assert client.start_live_stream.await_count == 3


@pytest.mark.parametrize("duration", [None, True, 0, 901, float("inf")])
async def test_charger_topics_without_bounded_duration_are_not_reused(duration):
    client = make_client()
    topic = f"v1/evse/prod/live-stream/{RANDOM_SERIAL}"
    client.start_live_stream = AsyncMock(return_value=_lease([topic], duration))
    for _ in range(2):
        subscription = await dashboard_surface._live_charger_subscription(
            client, (RANDOM_SERIAL,), frozenset(), Mock()
        )
        assert subscription.topics == {topic: RANDOM_SERIAL}
    assert client.start_live_stream.await_count == 2


async def test_stop_discards_an_activation_response_already_in_flight():
    client = make_client()
    started = asyncio.Event()
    finish = asyncio.Event()

    async def activate(**_kwargs):
        started.set()
        await finish.wait()
        return _lease([f"v1/evse/prod/live-stream/{RANDOM_SERIAL}"])

    client.start_live_stream = AsyncMock(side_effect=activate)
    client._json = AsyncMock(return_value={"status": "ok"})
    subscription = asyncio.create_task(
        dashboard_surface._live_charger_subscription(
            client, (RANDOM_SERIAL,), frozenset(), Mock()
        )
    )
    await asyncio.wait_for(started.wait(), 1)
    await client.stop_live_stream()
    finish.set()
    assert await subscription is None
    assert client._live_status_sessions.charger_topic_lease == (0, {})


async def test_on_demand_session_refreshes_a_lease_that_ends_first():
    client = make_client()
    topic = f"v1/evse/prod/live-stream/{RANDOM_SERIAL}"
    client.start_live_stream = AsyncMock(
        side_effect=[_lease([topic], 30), _lease([topic])]
    )
    requested_until = asyncio.get_running_loop().time() + 60

    for should_cover_session in (False, True, True):
        subscription = await dashboard_surface._live_charger_subscription(
            client,
            (RANDOM_SERIAL,),
            frozenset(),
            Mock(),
            requested_until=requested_until if should_cover_session else None,
        )
        assert subscription.topics == {topic: RANDOM_SERIAL}
    assert client.start_live_stream.await_count == 2


@pytest.mark.parametrize(
    ("error", "continues", "deferred"),
    [
        (aiohttp.ClientResponseError(None, (), status=404), True, False),
        (aiohttp.ClientResponseError(None, (), status=429), False, True),
        (
            aiohttp.ClientResponseError(
                None, (), status=429, headers={"Retry-After": "60"}
            ),
            False,
            True,
        ),
        (OSError(), False, False),
    ],
)
async def test_meter_request_isolates_charger_errors_and_honors_shared_retry(
    error, continues, deferred
):
    client = make_client()
    serials = tuple(sorted((RANDOM_SERIAL, generate_serial())))
    client.start_live_stream = AsyncMock(
        return_value=_lease([f"v1/evse/prod/live-stream/{sn}" for sn in serials])
    )
    client.trigger_message = AsyncMock(side_effect=[error, {}])
    subscription = await dashboard_surface._live_charger_subscription(
        client, serials, frozenset(serials), Mock()
    )
    await subscription.request_readings(set(serials))

    expected = serials if continues else serials[:1]
    assert client.trigger_message.await_args_list == [
        call(sn, "MeterValues", allow_reauth=False) for sn in expected
    ]
    second = await dashboard_surface._live_charger_subscription(
        client, serials, frozenset(serials), Mock()
    )
    assert (second is None) is deferred
    client.start_live_stream.assert_awaited_once_with(allow_reauth=False)


async def test_charger_batches_match_out_of_order_acknowledgements(monkeypatch):
    client = make_client()
    serials = tuple(generate_serial() for _ in range(9))
    topics = [f"v1/evse/prod/live-stream/{serial}" for serial in serials]
    client.site_livestream_authorizer = AsyncMock(return_value=_authorizer())
    client.start_live_stream = AsyncMock(
        return_value={"data": {"liveStreamTopicList": topics}}
    )
    meter_requested = asyncio.Event()

    async def trigger(*_args, **_kwargs):
        meter_requested.set()

    client.trigger_message = AsyncMock(side_effect=trigger)

    def publish(index, watts):
        return client._mqtt_packet(
            0x30,
            client._mqtt_string(topics[index])
            + json.dumps({"sn": serials[index], "power_W": watts}).encode(),
        )

    first_batch_reading = publish(0, 7000)

    class Socket(_WebSocket):
        async def receive(self, *, timeout):
            message = await super().receive(timeout=timeout)
            if (
                message.type == aiohttp.WSMsgType.BINARY
                and message.data == first_batch_reading
            ):
                await asyncio.wait_for(meter_requested.wait(), 1)
            return message

    ws = Socket(
        b"\x20\x02\x00\x00",
        b"\x90\x03\x00\x01\x00",
        client._mqtt_packet(0x30, client._mqtt_string("v1/live-stream/example") + b""),
        client._mqtt_packet(
            0x30, client._mqtt_string("v1/live-stream/example") + _group(3, _meters())
        ),
        client._mqtt_packet(0x90, b"\x00\x04\x00"),
        publish(1, 50),
        client._mqtt_packet(0x90, b"\x00\x03\x00"),
        publish(8, 7100),
        publish(8, 7110),
        client._mqtt_packet(
            0x30, client._mqtt_string("v1/live-stream/example") + _group(3, _meters())
        ),
        client._mqtt_packet(0x90, b"\x00\x02\x00" + b"\x80" * 7),
        publish(1, 60),
        first_batch_reading,
    )
    client._s.ws_connect = Mock(return_value=ws)
    site_decoder = Mock(wraps=client._decode_live_status_frame)
    client._decode_live_status_frame = site_decoder
    charger_decoder = Mock(wraps=mqtt._decode_live_charger_power)
    monkeypatch.setattr(mqtt, "_decode_live_charger_power", charger_decoder)

    sample = await client.read_live_power_with_chargers(
        RANDOM_SERIAL, serials, meter_requests=frozenset(serials)
    )

    assert sample.site.home_w == 700
    assert site_decoder.call_count == 2
    assert [args.args[0] for args in charger_decoder.call_args_list] == [
        serials[8],
        serials[0],
    ]
    assert {reading.serial: reading.watts for reading in sample.chargers} == {
        serials[0]: 7000,
        serials[8]: 7100,
    }
    client.trigger_message.assert_awaited_once_with(
        serials[0], "MeterValues", allow_reauth=False
    )
    assert ws.sent[2:] == [
        client._mqtt_packet(
            0x82,
            b"\x00\x02"
            + b"".join(client._mqtt_string(topic) + b"\x00" for topic in topics[:8]),
        ),
        client._mqtt_packet(
            0x82, b"\x00\x03" + client._mqtt_string(topics[8]) + b"\x00"
        ),
    ]
    assert ws.closed


@pytest.mark.parametrize("header", [None, "60"])
async def test_site_only_fallback_rate_limit_survives_a_charger_reading(header):
    client = make_client()
    topic = f"v1/evse/prod/live-stream/{RANDOM_SERIAL}"
    client.site_livestream_authorizer = AsyncMock(return_value=_authorizer())
    client.start_live_stream = AsyncMock(return_value=_lease([topic]))
    combined = _WebSocket(
        b"\x20\x02\x00\x00",
        b"\x90\x03\x00\x01\x00",
        b"\x90\x03\x00\x02\x00",
        client._mqtt_packet(
            0x30,
            client._mqtt_string(topic)
            + json.dumps({"sn": RANDOM_SERIAL, "power_W": 7080.29}).encode(),
        ),
        aiohttp.WSMsgType.CLOSE,
    )
    retry = aiohttp.ClientResponseError(
        None,
        (),
        status=429,
        headers={"Retry-After": header} if header is not None else None,
    )
    client._s.ws_connect = Mock(side_effect=[combined, retry])
    publish = Mock()

    with pytest.raises(aiohttp.ClientResponseError) as raised:
        await client.read_live_power_with_chargers(
            RANDOM_SERIAL, (RANDOM_SERIAL,), meter_requests=frozenset(), publish=publish
        )

    assert raised.value is retry
    publish.assert_called_once()
    assert publish.call_args.args[0].watts == 7080.29
    assert combined.closed
    assert client._s.ws_connect.call_count == 2


@pytest.mark.parametrize("header", [None, "900"])
async def test_charger_rate_limit_leaves_site_samples_available(header):
    client = make_client()
    client.site_livestream_authorizer = AsyncMock(return_value=_authorizer())
    client.start_live_stream = AsyncMock(
        side_effect=aiohttp.ClientResponseError(
            None,
            (),
            status=429,
            headers={"Retry-After": header} if header is not None else None,
        )
    )
    topic = client._mqtt_string("v1/live-stream/example")
    site_packet = client._mqtt_packet(0x30, topic + _group(3, _meters()))
    client._s.ws_connect = Mock(
        side_effect=lambda *_args, **_kw: _WebSocket(
            b"\x20\x02\x00\x00", b"\x90\x03\x00\x01\x00", site_packet
        )
    )
    for _ in range(2):
        sample = await client.read_live_power_with_chargers(
            RANDOM_SERIAL, (RANDOM_SERIAL,), meter_requests=frozenset()
        )
        assert sample.site.home_w == 700
        assert not sample.chargers
    client.start_live_stream.assert_awaited_once()
    assert client._s.ws_connect.call_count == 2


@pytest.mark.parametrize(
    "resume", ["expiry", "gateway", "chargers", "no_active_charger"]
)
async def test_combined_sampling_failures_prefer_site_only_temporarily(
    monkeypatch, resume
):
    loop = asyncio.get_running_loop()
    clock = loop.time
    elapsed = 0
    monkeypatch.setattr(loop, "time", lambda: clock() + elapsed)
    client = make_client()
    other_charger = generate_serial()
    topics = {
        serial: f"v1/evse/prod/live-stream/{serial}"
        for serial in (RANDOM_SERIAL, other_charger)
    }
    client.site_livestream_authorizer = AsyncMock(return_value=_authorizer())
    client.start_live_stream = AsyncMock(return_value=_lease(list(topics.values())))
    frame = client._decode_live_status_frame(_group(3, _meters()))
    combined_attempts = []
    site_attempts = []
    active = (RANDOM_SERIAL,)
    gateway = generate_serial()

    async def read_frames(
        _endpoint, _topic, _username, *, receive, chargers=None, **_kw
    ):
        if chargers is None:
            site_attempts.append(gateway)
        else:
            combined_attempts.append(tuple(chargers.topics.values()))
            if len(combined_attempts) <= 2:
                return
            (serial,) = active
            reading = mqtt._decode_live_charger_power(
                serial, json.dumps({"sn": serial, "power_W": 7000}).encode()
            )
            chargers.receive(reading)
        receive(frame)

    client._read_live_status_frames = read_frames

    async def sample():
        nonlocal elapsed
        elapsed += 60
        result = await client.read_live_power_with_chargers(
            gateway, active, meter_requests=frozenset()
        )
        assert result.site.home_w == 700
        return result

    for _ in range(5):
        assert not (await sample()).chargers
    assert combined_attempts == [(RANDOM_SERIAL,)] * 2
    assert len(site_attempts) == 5

    if resume == "expiry":
        elapsed += dashboard_surface._COMBINED_SAMPLE_RETRY_S
    elif resume == "gateway":
        gateway = generate_serial()
    elif resume == "chargers":
        active = (other_charger,)
    else:
        active = ()
        assert not (await sample()).chargers
        active = (RANDOM_SERIAL,)

    assert (await sample()).chargers[0].serial == active[0]
    assert combined_attempts[-1] == active
    assert len(combined_attempts) == 3


@pytest.mark.parametrize("working_route", ["neither", "charger"])
async def test_combined_cooldown_requires_a_successful_site_only_fallback(
    working_route,
):
    client = make_client()
    serial = RANDOM_SERIAL
    client.site_livestream_authorizer = AsyncMock(return_value=_authorizer())
    client.start_live_stream = AsyncMock(
        return_value=_lease([f"v1/evse/prod/live-stream/{serial}"])
    )
    reading = mqtt._decode_live_charger_power(
        serial, json.dumps({"sn": serial, "power_W": 7000}).encode()
    )
    frame = client._decode_live_status_frame(_group(3, _meters()))
    combined_attempts = 0

    async def read_frames(
        _endpoint, _topic, _username, *, receive, chargers=None, **_kw
    ):
        nonlocal combined_attempts
        if chargers is not None:
            combined_attempts += 1
            if working_route == "charger":
                chargers.receive(reading)
        elif working_route == "charger":
            receive(frame)
        else:
            receive(client._decode_live_status_frame(b""))

    client._read_live_status_frames = read_frames

    for _ in range(3):
        sample = await client.read_live_power_with_chargers(
            serial, (serial,), meter_requests=frozenset()
        )
        if working_route == "charger":
            assert sample.site is frame and sample.chargers == (reading,)
        else:
            assert sample.site is None and not sample.chargers
    assert combined_attempts == 3
