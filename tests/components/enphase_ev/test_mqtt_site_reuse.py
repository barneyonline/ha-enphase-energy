"""Verify scheduled site polling with a bounded signed MQTT subscription."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiohttp
import pytest

from custom_components.enphase_ev.api_client import dashboard_surface

from .api_test_helpers import make_client
from .random_ids import RANDOM_SERIAL, generate_serial
from .test_live_status import (
    _WebSocket,
    _authorizer,
    _group,
    _meters,
    _mqtt_response_error,
)


class _SiteSocket(_WebSocket):
    """Handshake once, then allow site messages to arrive between polls."""

    def __init__(self, client):
        super().__init__()
        self.client = client
        self.incoming = asyncio.Queue()
        self.incoming.put_nowait(b"\x20\x02\x00\x00")
        self.incoming.put_nowait(b"\x90\x03\x00\x01\x00")

    def publish(self, charge):
        topic = self.client._mqtt_string("v1/live-stream/example")
        self.incoming.put_nowait(
            self.client._mqtt_packet(0x30, topic + _group(3, _meters(charge=charge)))
        )

    async def __aexit__(self, *_args):
        # Model the asynchronous websocket close handshake.
        await asyncio.sleep(0)
        await super().__aexit__(*_args)

    async def receive(self, *, timeout):
        data = await self.incoming.get()
        if data is None:
            return SimpleNamespace(type=aiohttp.WSMsgType.CLOSE)
        return SimpleNamespace(type=aiohttp.WSMsgType.BINARY, data=data)


def _client(duration=900):
    client = make_client()
    client.site_livestream_authorizer = AsyncMock(
        return_value=_authorizer(live_stream_duration=duration)
    )
    socket = _SiteSocket(client)
    client._s.ws_connect = Mock(return_value=socket)
    return client, socket


async def test_site_reuses_socket_without_decoding_between_polls():
    client, ws = _client()
    client._decode_live_status_frame = Mock(wraps=client._decode_live_status_frame)
    ws.publish(101)  # Malformed charge must not complete the pending poll.
    ws.publish(72)
    first = await client.read_live_power_sample(RANDOM_SERIAL, interval_s=30)
    assert first.battery_charge_pct == 72
    ws.publish(73)
    await asyncio.sleep(0)
    assert client._decode_live_status_frame.call_count == 2
    assert not ws.closed
    ws.publish(74)
    second = await client.read_live_power_sample(RANDOM_SERIAL, interval_s=60)
    assert second.battery_charge_pct == 74
    assert client._decode_live_status_frame.call_count == 3
    client._s.ws_connect.assert_called_once()
    client.site_livestream_authorizer.assert_awaited_once()
    await client.async_close()
    assert ws.closed


@pytest.mark.parametrize("duration", [None, 30, 31, 45, 1, True])
async def test_site_still_disconnects_if_next_tick_wont_fit(duration):
    client, ws = _client(duration)
    ws.publish(72)
    assert await client.read_live_power_sample(RANDOM_SERIAL, interval_s=30)
    assert ws.closed
    await client.async_close()


@pytest.mark.parametrize("change", ["expiry", "gateway", "closed"])
async def test_site_resubscribes(change, advance_enphase_loop_time):
    client, ws = _client(3600)
    ws.publish(72)
    assert await client.read_live_power_sample(RANDOM_SERIAL, interval_s=30)
    gateway = RANDOM_SERIAL
    if change == "expiry":
        advance_enphase_loop_time(901)
    elif change == "gateway":
        gateway = generate_serial()
    else:
        ws.incoming.put_nowait(None)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
    replacement = _SiteSocket(client)
    replacement.publish(73)
    client._s.ws_connect.return_value = replacement
    second = await client.read_live_power_sample(gateway, interval_s=30)
    assert second.battery_charge_pct == 73
    assert ws.closed
    assert client.site_livestream_authorizer.await_count == 2
    await client.async_close()


async def test_site_rate_limit_propagates_without_second_authorizer():
    client, ws = _client()
    client.site_livestream_authorizer.side_effect = _mqtt_response_error(429, "120")
    with pytest.raises(aiohttp.ClientResponseError) as err:
        await client.read_live_power_sample(RANDOM_SERIAL, interval_s=30)
    assert err.value.status == 429
    client.site_livestream_authorizer.assert_awaited_once()
    client._s.ws_connect.assert_not_called()
    await client.async_close()


async def test_site_timeout_cleans_up_subscription(monkeypatch):
    client, ws = _client()
    ws.publish(72)
    assert await client.read_live_power_sample(RANDOM_SERIAL, interval_s=30)
    monkeypatch.setattr(dashboard_surface, "_LIVE_POWER_SAMPLE_TIMEOUT_S", 0.01)
    with pytest.raises(TimeoutError):
        await client.read_live_power_sample(RANDOM_SERIAL, interval_s=30)
    assert ws.closed
    await client.async_close()


@pytest.mark.parametrize("preempt", ["grid", "live", "charger"])
async def test_site_lease_yields_to_other_consumers(preempt):
    client, ws = _client()
    ws.publish(72)
    assert await client.read_live_power_sample(RANDOM_SERIAL, interval_s=30)
    pending = asyncio.create_task(
        client.read_live_power_sample(RANDOM_SERIAL, interval_s=30)
    )
    await asyncio.sleep(0)
    if preempt == "grid":
        client._read_mqtt_websocket_payload = AsyncMock(return_value=b'{"ok":true}')
        assert await client.site_livestream_payload(RANDOM_SERIAL) == {"ok": True}
    else:
        client._read_live_status_frames = AsyncMock()
        if preempt == "live":
            await client.stream_live_power(RANDOM_SERIAL, Mock(), Mock(), Mock())
        else:
            client.start_live_stream = AsyncMock(return_value=None)
            await client.read_live_power_with_chargers(
                RANDOM_SERIAL, (generate_serial(),), meter_requests=frozenset()
            )
        client._read_live_status_frames.assert_awaited_once()
    assert ws.closed
    assert await pending is None
    await client.async_close()


async def test_unused_site_subscription_expires_after_missed_tick(
    advance_enphase_loop_time,
):
    client, ws = _client()
    ws.publish(72)
    assert await client.read_live_power_sample(RANDOM_SERIAL, interval_s=30)
    task = client._live_status_sessions.site_stream.task
    advance_enphase_loop_time(46)
    await asyncio.wait_for(asyncio.shield(task), 2)
    assert ws.closed
    await client.async_close()


async def test_last_sample_closes_socket_when_cadence_outgrows_lease():
    client, ws = _client(60)
    ws.publish(72)
    assert await client.read_live_power_sample(RANDOM_SERIAL, interval_s=30)
    assert not ws.closed
    ws.publish(73)
    second = await client.read_live_power_sample(RANDOM_SERIAL, interval_s=60)
    assert second.battery_charge_pct == 73
    assert ws.closed
    client._s.ws_connect.assert_called_once()
    await client.async_close()


async def test_site_subscription_clears_combined_route_evidence():
    client, ws = _client()
    sessions = client._live_status_sessions
    chargers = (generate_serial(),)
    route = sessions.scheduled_route(RANDOM_SERIAL, chargers)
    route.record_fallback(1)
    route.record_fallback(2)
    ws.publish(72)
    assert await client.read_live_power_sample(RANDOM_SERIAL, interval_s=30)
    assert sessions.scheduled_route(RANDOM_SERIAL, chargers).retry_at == 0
    await client.async_close()


async def test_simultaneous_site_reads_share_one_pending_sample():
    client, ws = _client()
    ws.publish(72)
    first, second = await asyncio.gather(
        client.read_live_power_sample(RANDOM_SERIAL, interval_s=30),
        client.read_live_power_sample(RANDOM_SERIAL, interval_s=30),
    )
    assert first is second
    assert first.battery_charge_pct == 72
    client.site_livestream_authorizer.assert_awaited_once()
    await client.async_close()


async def test_cancel_site_poll_before_authorization():
    client, ws = _client()
    started = asyncio.Event()

    async def authorize(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()

    client.site_livestream_authorizer.side_effect = authorize
    pending = asyncio.create_task(
        client.read_live_power_sample(RANDOM_SERIAL, interval_s=30)
    )
    await started.wait()
    await client.async_close()
    assert await pending is None
    client._s.ws_connect.assert_not_called()


async def test_transport_timeout_releases_site_poll():
    client, ws = _client()
    client.site_livestream_authorizer.side_effect = TimeoutError
    with pytest.raises(TimeoutError):
        await client.read_live_power_sample(RANDOM_SERIAL, interval_s=30)
    ws.publish(71)
    client.site_livestream_authorizer.side_effect = None
    sample = await client.read_live_power_sample(RANDOM_SERIAL, interval_s=30)
    assert sample.battery_charge_pct == 71
    await client.async_close()


async def test_late_site_poll_renews_before_lease_can_cut_off_read(
    advance_enphase_loop_time,
):
    client, ws = _client(61)
    ws.publish(72)
    assert await client.read_live_power_sample(RANDOM_SERIAL, interval_s=30)
    advance_enphase_loop_time(30)
    ws.publish(73)
    assert await client.read_live_power_sample(RANDOM_SERIAL, interval_s=30)
    assert ws.closed
    replacement = _SiteSocket(client)
    client._s.ws_connect.return_value = replacement
    advance_enphase_loop_time(30)
    replacement.publish(74)
    sample = await client.read_live_power_sample(RANDOM_SERIAL, interval_s=30)
    assert sample.battery_charge_pct == 74
    assert client.site_livestream_authorizer.await_count == 2
    await client.async_close()


async def test_delayed_tick_renews_lease_even_before_idle_timeout(
    advance_enphase_loop_time,
):
    client, ws = _client(50)
    ws.publish(72)
    assert await client.read_live_power_sample(RANDOM_SERIAL, interval_s=30)
    assert not ws.closed
    replacement = _SiteSocket(client)
    client._s.ws_connect.return_value = replacement
    advance_enphase_loop_time(38)
    replacement.publish(74)
    sample = await client.read_live_power_sample(RANDOM_SERIAL, interval_s=30)
    assert sample.battery_charge_pct == 74
    assert ws.closed
    await client.async_close()
