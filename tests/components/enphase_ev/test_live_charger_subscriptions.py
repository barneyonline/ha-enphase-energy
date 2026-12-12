"""Verify charger subscriptions on the shared Live Status socket."""

import asyncio
from unittest.mock import AsyncMock, Mock, call

import aiohttp
import pytest

from custom_components.enphase_ev.api_client import dashboard_surface, mqtt

from .api_test_helpers import make_client
from .random_ids import RANDOM_SERIAL, generate_serial
from .test_live_status import (
    _authorizer,
    _charger_payload,
    _group,
    _meters,
    _mqtt_response_error,
    _WebSocket,
)


def _charger_reading(serial):
    return mqtt._decode_live_charger_power(serial, _charger_payload(serial, 7000))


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
            + _charger_payload(serials[index], watts),
        )

    first_batch_reading = publish(0, 7000)
    site_packet = client._mqtt_packet(
        0x30, client._mqtt_string("v1/live-stream/example") + _group(3, _meters())
    )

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
        site_packet,
        client._mqtt_packet(0x90, b"\x00\x04\x00"),
        publish(1, 50),
        client._mqtt_packet(0x90, b"\x00\x03\x00"),
        publish(8, 7100),
        publish(8, 7110),
        site_packet,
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


@pytest.mark.parametrize(
    ("header", "publish_early"), [(None, True), ("60", True), (None, False)]
)
async def test_site_only_fallback_rate_limit_survives_a_charger_reading(
    header, publish_early
):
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
            client._mqtt_string(topic) + _charger_payload(RANDOM_SERIAL, 7080.29),
        ),
        aiohttp.WSMsgType.CLOSE,
    )
    retry = _mqtt_response_error(429, header)
    client._s.ws_connect = Mock(side_effect=[combined, retry])
    publish = Mock() if publish_early else None
    read = client.read_live_power_with_chargers(
        RANDOM_SERIAL, (RANDOM_SERIAL,), meter_requests=frozenset(), publish=publish
    )
    if publish is None:
        sample = await read
        assert sample.site is None
        (reading,) = sample.chargers
    else:
        with pytest.raises(aiohttp.ClientResponseError) as raised:
            await read
        assert raised.value is retry
        publish.assert_called_once()
        reading = publish.call_args.args[0]
    assert reading.watts == 7080.29
    assert combined.closed
    assert client._s.ws_connect.call_count == 2


def _combined_sample_client(*serials):
    client = make_client()
    topics = [f"v1/evse/prod/live-stream/{serial}" for serial in serials]
    client.site_livestream_authorizer = AsyncMock(return_value=_authorizer())
    client.start_live_stream = AsyncMock(return_value=_lease(topics))
    return client, client._decode_live_status_frame(_group(3, _meters()))


@pytest.mark.parametrize(
    "resume", ["expiry", "gateway", "chargers", "no_active_charger"]
)
async def test_combined_sampling_failures_prefer_site_only_temporarily(
    advance_enphase_loop_time, resume
):
    other_charger = generate_serial()
    client, frame = _combined_sample_client(RANDOM_SERIAL, other_charger)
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
            reading = _charger_reading(serial)
            chargers.receive(reading)
        receive(frame)

    client._read_live_status_frames = read_frames

    async def sample(seconds=60):
        advance_enphase_loop_time(seconds)
        result = await client.read_live_power_with_chargers(
            gateway, active, meter_requests=frozenset()
        )
        assert result.site.home_w == 700
        return result

    for _ in range(5):
        assert not (await sample()).chargers
    assert combined_attempts == [(RANDOM_SERIAL,)] * 2
    assert len(site_attempts) == 5

    next_tick = 60
    if resume == "expiry":
        # Three minutes have elapsed since the second failed combined attempt.
        assert not (await sample(115)).chargers
        assert len(combined_attempts) == 2
        next_tick = 6
    elif resume == "gateway":
        gateway = generate_serial()
    elif resume == "chargers":
        active = (other_charger,)
    else:
        active = ()
        assert not (await sample()).chargers
        active = (RANDOM_SERIAL,)

    assert (await sample(next_tick)).chargers[0].serial == active[0]
    assert combined_attempts[-1] == active
    assert len(combined_attempts) == 3


@pytest.mark.parametrize("working_route", ["neither", "charger"])
async def test_combined_cooldown_requires_a_successful_site_only_fallback(
    working_route,
):
    serial = RANDOM_SERIAL
    client, frame = _combined_sample_client(serial)
    if working_route == "charger":
        fallback = expected_site = frame
        expected_chargers = (_charger_reading(serial),)
    else:
        fallback = client._decode_live_status_frame(b"")
        expected_site = None
        expected_chargers = ()
    combined_attempts = 0

    async def read_frames(
        _endpoint, _topic, _username, *, receive, chargers=None, **_kw
    ):
        nonlocal combined_attempts
        if chargers is not None:
            combined_attempts += 1
            for reading in expected_chargers:
                chargers.receive(reading)
        else:
            receive(fallback)

    client._read_live_status_frames = read_frames

    for _ in range(3):
        sample = await client.read_live_power_with_chargers(
            serial, (serial,), meter_requests=frozenset()
        )
        assert sample.site is expected_site
        assert sample.chargers == expected_chargers
    assert combined_attempts == 3
