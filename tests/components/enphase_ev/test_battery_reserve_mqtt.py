"""Tests for the battery reserve MQTT write-confirmation path (#1025).

These cover the MQTT write-confirmation primitive in ``api_client/mqtt.py``
and the ``battery_surface`` orchestration that drives the lean ``/profile``
write, confirming the result from the ``profile_change_response`` stream and
degrading cleanly to the readback poll on every failure mode.
"""

from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import aiohttp
import pytest
from homeassistant.exceptions import ConfigEntryAuthFailed

from custom_components.enphase_ev import api
from custom_components.enphase_ev.api_client import battery_surface as api_battery
from custom_components.enphase_ev.api_client.common import (
    BatteryReserveWriteOutcome,
    guarded_write_trace,
)
from custom_components.enphase_ev.api_client.errors import (
    InvalidPayloadError,
)


from .api_test_helpers import (
    DefaultSession as _DefaultSession,
    FakeResponse,
    FakeSession,
    RequestMock as _RequestMock,
    make_client as _make_client,
    make_cre as _make_cre,
    make_token as _make_token,
)


def _publish_frame(topic: str, payload: object, *, flags: int = 0) -> bytes:
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    packet_id = b"\x00\x01" if flags & 0x06 else b""
    return api.EnphaseEVClient._mqtt_packet(  # noqa: SLF001
        0x30 | flags,
        api.EnphaseEVClient._mqtt_string(topic) + packet_id + body,  # noqa: SLF001
    )


class _ScriptedWebSocket:
    """A websocket whose ``receive`` replays a scripted frame sequence.

    Each step is ``("recv", bytes)`` for a BINARY frame, ``("timeout",)`` to
    raise ``asyncio.TimeoutError`` (a keepalive tick), or ``("closed",)`` to
    deliver a CLOSED frame.
    """

    def __init__(self, frames: list[tuple]) -> None:
        self._frames = list(frames)
        self.sent: list[bytes] = []
        self.sent_when_put: int | None = None

    async def __aenter__(self) -> "_ScriptedWebSocket":
        return self

    async def __aexit__(self, *_exc) -> None:
        return None

    async def send_bytes(self, data: bytes) -> None:
        self.sent.append(data)

    async def receive(self, *, timeout: float):
        if not self._frames:
            raise asyncio.TimeoutError
        step = self._frames.pop(0)
        if step[0] == "timeout":
            raise asyncio.TimeoutError
        if step[0] == "closed":
            return SimpleNamespace(type=aiohttp.WSMsgType.CLOSED, data=None)
        if step[0] == "delay":
            await asyncio.sleep(step[1])
        if step[0] in {"text", "delay"}:
            return SimpleNamespace(type=aiohttp.WSMsgType.TEXT, data="ignored")
        return SimpleNamespace(type=aiohttp.WSMsgType.BINARY, data=step[1])


def _signed_payload() -> dict:
    return {
        "topic": "v1/server/response-stream/abc",
        "aws_iot_endpoint": "iot.example.test",
        "aws_authorizer": "authz",
        "aws_token_key": "token",
        "aws_token_value": "val",
        "aws_digest": "digest",
        "stream_duration": 900,
    }


# ---------------------------------------------------------------------------
# MQTT write-confirmation primitive
# ---------------------------------------------------------------------------


def test_mqtt_pingreq_packet_is_canonical() -> None:
    assert api.EnphaseEVClient._mqtt_pingreq_packet() == b"\xc0\x00"  # noqa: SLF001


@pytest.mark.asyncio
async def test_await_mqtt_write_result_subscribes_before_write_and_matches() -> None:
    client = _make_client()
    match_payload = {
        "messageType": "profile_change_response",
        "status": 1,
        "batteryBackupPercentage": 23,
    }
    publish = _publish_frame("t", match_payload)
    ws = _ScriptedWebSocket(
        [
            ("recv", b"\x20"),  # CONNACK spans WebSocket messages.
            ("recv", b"\x02\x00\x00"),
            ("recv", b"\x90\x03\x00"),
            ("recv", b"\x01\x00" + publish + publish[:5]),
            ("recv", publish[5:]),
            ("recv", _publish_frame("other", match_payload)),
            ("recv", _publish_frame("t", match_payload, flags=1)),
            ("recv", _publish_frame("t", {"messageType": "battery"})),
            ("recv", _publish_frame("t", [])),
            (
                "recv",
                _publish_frame(
                    "t",
                    b'{"status":0,' + json.dumps(match_payload).encode()[1:],
                ),
            ),
            (
                "recv",
                _publish_frame("t", b"garbage " + json.dumps(match_payload).encode()),
            ),
            ("recv", _publish_frame("t", b"\xff" + json.dumps(match_payload).encode())),
            ("text", "irrelevant"),
            ("timeout",),
            ("recv", b"\xd0\x00"),
            ("recv", publish[:5]),
            ("recv", publish[5:]),
        ]
    )
    client._s.ws_connect = MagicMock(return_value=ws)  # noqa: SLF001

    order: list[str] = []

    async def _after_subscribe() -> None:
        ws.sent_when_put = len(ws.sent)
        order.append("put")

    def _match(payload: dict) -> bool:
        return payload.get("messageType") == "profile_change_response"

    origin = "https://battery-profile-ui.enphaseenergy.com"
    result = await client._await_mqtt_write_result(  # noqa: SLF001
        "iot.example.test",
        "t",
        "?username",
        after_subscribe=_after_subscribe,
        match=_match,
        timeout_s=30,
        origin=origin,
    )

    assert result == match_payload
    assert ws.sent_when_put == 2  # CONNECT + SUBSCRIBE sent before the write
    assert order == ["put"]
    assert b"\xc0\x00" in ws.sent
    args, kwargs = client._s.ws_connect.call_args  # noqa: SLF001
    assert args == ("wss://iot.example.test/mqtt",)
    assert kwargs["headers"] == {"Origin": origin}


@pytest.mark.asyncio
async def test_consume_mqtt_write_result_returns_none_after_deadline() -> None:
    client = _make_client()
    ws = _ScriptedWebSocket([])
    deadline = asyncio.get_running_loop().time() - 1

    result = await client._consume_mqtt_write_result(  # noqa: SLF001
        ws,
        topic="t",
        match=lambda _payload: True,
        deadline=deadline,
        keepalive_s=5,
        buffer=bytearray(),
    )

    assert result is None
    assert ws.sent == []


@pytest.mark.asyncio
async def test_consume_mqtt_write_result_raises_on_closed_socket() -> None:
    client = _make_client()
    ws = _ScriptedWebSocket([("closed",)])
    deadline = asyncio.get_running_loop().time() + 5

    with pytest.raises(aiohttp.ClientConnectionError, match="WebSocket closed"):
        await client._consume_mqtt_write_result(  # noqa: SLF001
            ws,
            topic="t",
            match=lambda _payload: True,
            deadline=deadline,
            keepalive_s=5,
            buffer=bytearray(),
        )


# ---------------------------------------------------------------------------
# battery_surface helpers and orchestration
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_battery_mqtt_signed_url_requests_expected_endpoint() -> None:
    token = _make_token({"user_id": "100"})
    client = _make_client()
    client.update_credentials(eauth=token, cookie="session=1")
    client._json = _RequestMock(return_value={"topic": "v1/server/x"})  # noqa: SLF001

    out = await client.battery_mqtt_signed_url()

    assert out == {"topic": "v1/server/x"}
    args, kwargs = client._json.await_args
    assert args == (
        "GET",
        "https://enlighten.enphaseenergy.com/service/batteryConfig/api/v1/"
        "mqttSignedUrl/SITE",
    )
    assert kwargs["params"] == {"userId": "100"}


@pytest.mark.asyncio
@pytest.mark.parametrize("subtype", [None, "", "prioritize-energy"])
async def test_profile_stream_signal_requires_fresh_successful_profile_value(subtype):
    client = _make_client()
    ticket = _signed_payload()
    client.battery_mqtt_signed_url = AsyncMock(return_value=ticket)
    ready = Mock()
    dispatch = api_battery.BatteryProfileWriteDispatch(150)
    current_dispatch = None
    report = {
        "type": "profile",
        "messageType": "profile_change_response",
        "requestType": "mqtt",
        "profile": "ai_optimisation",
        "operationModeSubType": "prioritize-energy",
        "batteryBackupPercentage": 20,
        "status": 1,
        "ts": 200,
    }

    async def await_response(
        endpoint, topic, username, *, after_subscribe, match, timeout_s, origin
    ):
        nonlocal current_dispatch
        assert endpoint == ticket["aws_iot_endpoint"]
        assert topic == ticket["topic"]
        assert username.startswith("?")
        assert timeout_s == 30
        assert origin == "https://battery-profile-ui.enphaseenergy.com"
        assert not match(report)
        await after_subscribe()
        assert not match(report)
        current_dispatch = dispatch
        assert not match({**report, "type": "battery"})
        assert not match({**report, "status": 0})
        assert not match({**report, "ts": 100})
        assert not match({**report, "batteryBackupPercentage": 21})
        assert match({**report, "operationModeSubType": None}) is (
            subtype != "prioritize-energy"
        )
        assert match({**report, "operationModeSubType": ""}) is (
            subtype != "prioritize-energy"
        )
        assert match(report) is (subtype != "")
        current_dispatch = api_battery.BatteryProfileWriteDispatch(190)
        return {**report, "operationModeSubType": subtype}

    client._await_mqtt_write_result = AsyncMock(side_effect=await_response)

    assert (
        await client.wait_for_battery_profile_readback_signal(
            profile="ai_optimisation",
            reserve=20,
            subtype=subtype,
            current_dispatch=lambda: current_dispatch,
            on_subscribed=ready,
        )
        is dispatch
    )
    ready.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["unavailable", "expired", "disconnect"])
async def test_profile_stream_unavailable_returns_no_signal(scenario):
    client = _make_client()
    client.battery_mqtt_signed_url = AsyncMock(
        return_value={} if scenario == "unavailable" else _signed_payload()
    )
    client._await_mqtt_write_result = AsyncMock(
        side_effect=(
            aiohttp.ClientConnectionError() if scenario == "disconnect" else None
        ),
        return_value=None,
    )

    assert not await client.wait_for_battery_profile_readback_signal(
        profile="ai_optimisation",
        reserve=20,
        subtype=None,
        current_dispatch=lambda: api_battery.BatteryProfileWriteDispatch(150),
        on_subscribed=Mock(),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "received_headers",
    [
        None,
        {"Authorization": "private"},
        {"Retry-After": "120", "X-Private": "private"},
    ],
)
async def test_profile_mqtt_handshake_keeps_only_safe_backoff_metadata(
    received_headers,
):
    client = _make_client()
    client.battery_mqtt_signed_url = AsyncMock(return_value=_signed_payload())
    request_info = SimpleNamespace(real_url="wss://private-broker.example/mqtt")
    client._await_mqtt_write_result = AsyncMock(
        side_effect=aiohttp.WSServerHandshakeError(
            request_info,
            (),
            status=429,
            headers=received_headers,
        )
    )

    with pytest.raises(aiohttp.ClientResponseError) as failure:
        await client.wait_for_battery_profile_readback_signal(
            profile="ai_optimisation",
            reserve=20,
            subtype=None,
            current_dispatch=lambda: api_battery.BatteryProfileWriteDispatch(150),
            on_subscribed=Mock(),
        )

    assert failure.value.status == 429
    assert dict(failure.value.headers) == (
        {"Retry-After": "120"}
        if received_headers and "Retry-After" in received_headers
        else {}
    )
    assert "private" not in str(failure.value)
    assert failure.value.__cause__ is None


@pytest.mark.parametrize(
    ("status", "outcome"),
    [
        (1, BatteryReserveWriteOutcome.ACKNOWLEDGED),
        (0, BatteryReserveWriteOutcome.REJECTED),
    ],
)
@pytest.mark.asyncio
async def test_reserve_mqtt_matches_fresh_frames_and_dispatches_lean_put(
    monkeypatch, status, outcome
):
    client = _make_client()
    ticket = _signed_payload()
    client.battery_mqtt_signed_url = AsyncMock(return_value=ticket)
    client.update_credentials(eauth=_make_token({"user_id": "100"}), cookie="session=1")
    client._acquire_xsrf_token = AsyncMock(return_value="fresh-xsrf")  # noqa: SLF001
    client._json = _RequestMock(return_value={"message": "success"})  # noqa: SLF001
    monkeypatch.setattr(api_battery.time, "time_ns", lambda: 2_000_000)
    valid = {
        "messageType": "profile_change_response",
        "type": "profile",
        "requestType": "mqtt",
        "profile": "self-consumption",
        "batteryBackupPercentage": 23,
        "status": status,
        "ts": 2,
    }

    async def await_response(
        endpoint, topic, username, *, after_subscribe, match, timeout_s, origin
    ):
        assert endpoint == ticket["aws_iot_endpoint"]
        assert topic == ticket["topic"]
        assert username.startswith("?")
        assert timeout_s == ticket["stream_duration"]
        assert origin == "https://battery-profile-ui.enphaseenergy.com"
        assert not match(valid)
        await after_subscribe()
        for field, value in [
            ("messageType", "battery"),
            ("type", "battery"),
            ("requestType", "other"),
            ("profile", "cost_savings"),
            ("batteryBackupPercentage", 99),
            ("batteryBackupPercentage", 23.5),
            ("status", True),
            ("status", 1.5),
            ("status", 2),
            ("status", None),
            ("ts", None),
            ("ts", 1),
            ("ts", 99_999_999),
        ]:
            assert not match({**valid, field: value}), (field, value)
        assert match(valid)
        return valid

    client._await_mqtt_write_result = AsyncMock(
        side_effect=await_response
    )  # noqa: SLF001
    validation = Mock()
    result = await client.set_battery_reserve_confirmed(
        profile="self-consumption",
        battery_backup_percentage=23,
        validate_payload=validation,
    )

    assert result is outcome
    client._json.assert_awaited_once()  # noqa: SLF001
    assert client._json.await_args.kwargs["json"] == {  # noqa: SLF001
        "profile": "self-consumption",
        "batteryBackupPercentage": 23,
    }
    assert client._json.await_args.kwargs["params"] == {"userId": "100"}  # noqa: SLF001
    assert validation.call_count == 2


@pytest.mark.parametrize(
    "ticket",
    [
        None,
        {},
        {**_signed_payload(), "topic": "v1/server/live-stream/abc"},
        {**_signed_payload(), "topic": "v1/server/response-stream/+"},
        {**_signed_payload(), "topic": "v1/server/response-stream/#"},
        {**_signed_payload(), "aws_digest": None},
        {**_signed_payload(), "stream_duration": 0},
        {**_signed_payload(), "stream_duration": True},
        {**_signed_payload(), "stream_duration": 10**400},
        {**_signed_payload(), "topic": "v1/server/response-stream/" + "x" * 65536},
        {**_signed_payload(), "topic": "v1/server/response-stream/x\0y"},
        {**_signed_payload(), "aws_token_value": "x" * 65536},
        {**_signed_payload(), "aws_token_value": "\ud800"},
    ],
)
@pytest.mark.asyncio
async def test_reserve_missing_or_invalid_ticket_uses_readback(ticket):
    client = _make_client()
    client.battery_mqtt_signed_url = AsyncMock(return_value=ticket)
    client.set_battery_profile = AsyncMock(return_value={})
    client._await_mqtt_write_result = AsyncMock()  # noqa: SLF001
    result = await client.set_battery_reserve_confirmed(
        profile="self-consumption",
        battery_backup_percentage=23,
        validate_payload=Mock(),
    )
    assert result is BatteryReserveWriteOutcome.NEEDS_READBACK
    client.set_battery_profile.assert_awaited_once()
    client._await_mqtt_write_result.assert_not_called()  # noqa: SLF001


@pytest.mark.asyncio
async def test_reserve_unauthorized_ticket_uses_readback():
    session = FakeSession([FakeResponse(status=401, json_body={})])
    client = _make_client(session)
    reauth = AsyncMock(side_effect=ConfigEntryAuthFailed("ticket rejected"))
    client.set_reauth_callback(reauth)
    client.set_battery_profile = AsyncMock(return_value={})
    result = await client.set_battery_reserve_confirmed(
        profile="self-consumption",
        battery_backup_percentage=23,
        validate_payload=Mock(),
    )
    assert result is BatteryReserveWriteOutcome.NEEDS_READBACK
    client.set_battery_profile.assert_awaited_once()
    reauth.assert_not_awaited()
    assert len(session.calls) == 1


@pytest.mark.asyncio
async def test_signed_url_compatibility_retry_does_not_log_identifiers(caplog):
    site = "9876543210"
    user_id = "user-9876543210"
    client = api.EnphaseEVClient(
        _DefaultSession(), site, _make_token({"user_id": user_id}), "COOKIE"
    )
    client._json = _RequestMock(  # noqa: SLF001
        side_effect=[
            _make_cre(403),
            _make_cre(
                500, f"https://example.test/mqttSignedUrl/{site}?userId={user_id}"
            ),
        ]
    )
    client.set_battery_profile = AsyncMock(return_value={})
    with caplog.at_level(logging.DEBUG):
        result = await client.set_battery_reserve_confirmed(
            profile="self-consumption",
            battery_backup_percentage=23,
            validate_payload=Mock(),
        )
    assert result is BatteryReserveWriteOutcome.NEEDS_READBACK
    assert client._json.await_count == 2  # noqa: SLF001
    assert "Retrying BatteryConfig request" in caplog.text
    assert "mqttSignedUrl/[site]" in caplog.text
    assert site not in caplog.text
    assert user_id not in caplog.text


@pytest.mark.parametrize(
    "phase",
    ["handshake", "stream", "timeout", "http_timeout", "http_disconnect", "decode"],
)
@pytest.mark.asyncio
async def test_reserve_transport_fallback_never_repeats_put(phase):
    client = _make_client()
    client.battery_mqtt_signed_url = AsyncMock(return_value=_signed_payload())
    transport_errors = {
        "http_timeout": TimeoutError,
        "http_disconnect": aiohttp.ClientConnectionError,
        "decode": InvalidPayloadError("malformed PUT response"),
    }

    async def send_put(*, on_reserve_dispatch, **_kwargs):
        on_reserve_dispatch()
        if error := transport_errors.get(phase):
            raise error
        return {}

    put = AsyncMock(side_effect=send_put)
    client.set_battery_profile = put

    async def await_response(*_args, after_subscribe, **_kwargs):
        if phase == "handshake":
            raise TimeoutError
        await after_subscribe()
        if phase == "stream":
            raise aiohttp.ClientConnectionError("socket dropped")
        return None

    client._await_mqtt_write_result = AsyncMock(
        side_effect=await_response
    )  # noqa: SLF001
    result = await client.set_battery_reserve_confirmed(
        profile="self-consumption",
        battery_backup_percentage=23,
        validate_payload=Mock(),
    )
    assert result is BatteryReserveWriteOutcome.NEEDS_READBACK
    put.assert_awaited_once()


@pytest.mark.asyncio
async def test_reserve_put_http_error_propagates():
    client = _make_client()
    client.battery_mqtt_signed_url = AsyncMock(return_value=_signed_payload())
    client.set_battery_profile = AsyncMock(side_effect=_make_cre(403))

    async def await_response(*_args, after_subscribe, **_kwargs):
        await after_subscribe()
        return None

    client._await_mqtt_write_result = AsyncMock(
        side_effect=await_response
    )  # noqa: SLF001
    with pytest.raises(aiohttp.ClientResponseError) as err:
        await client.set_battery_reserve_confirmed(
            profile="self-consumption",
            battery_backup_percentage=23,
            validate_payload=Mock(),
        )
    assert err.value.status == 403
    client.set_battery_profile.assert_awaited_once()


@pytest.mark.asyncio
async def test_disconnected_http_response_does_not_trigger_aiohttp_replay(
    monkeypatch, loopback_sockets
):
    from aiohttp import web

    received = []

    async def accept_then_disconnect(request):
        received.append(await request.json())
        request.transport.close()
        return web.Response()

    app = web.Application()
    app.router.add_put(
        "/service/batteryConfig/api/v1/profile/123", accept_then_disconnect
    )
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # noqa: SLF001
    monkeypatch.setattr(api_battery, "BASE_URL", f"http://127.0.0.1:{port}")
    try:
        async with aiohttp.ClientSession(
            trace_configs=[guarded_write_trace()]
        ) as session:
            client = api.EnphaseEVClient(session, "123", None, None)
            client.battery_mqtt_signed_url = AsyncMock(return_value={})
            client._acquire_xsrf_token = AsyncMock(return_value="xsrf")  # noqa: SLF001

            result = await client.set_battery_reserve_confirmed(
                profile="self-consumption",
                battery_backup_percentage=23,
                validate_payload=Mock(),
            )
    finally:
        await runner.cleanup()

    assert result is BatteryReserveWriteOutcome.NEEDS_READBACK
    assert received == [{"profile": "self-consumption", "batteryBackupPercentage": 23}]


@pytest.mark.asyncio
async def test_matching_stream_response_does_not_wait_for_http_response():
    client = _make_client()
    result = {"status": 1}
    ws = _ScriptedWebSocket(
        [
            ("recv", b"\x20\x02\x00\x00"),
            ("recv", b"\x90\x03\x00\x01\x00"),
            ("recv", _publish_frame("t", result)),
        ]
    )
    client._s.ws_connect = MagicMock(return_value=ws)  # noqa: SLF001
    put_started = asyncio.Event()
    put_stopped = asyncio.Event()

    async def stalled_http():
        put_started.set()
        try:
            await asyncio.Future()
        finally:
            put_stopped.set()

    matched = await asyncio.wait_for(
        client._await_mqtt_write_result(  # noqa: SLF001
            "iot.example.test",
            "t",
            "?username",
            after_subscribe=stalled_http,
            match=lambda payload: put_started.is_set() and payload == result,
            timeout_s=900,
            origin="https://battery-profile-ui.enphaseenergy.com",
        ),
        timeout=5,
    )

    assert matched == result
    assert put_stopped.is_set()


@pytest.mark.asyncio
async def test_invalid_content_type_ticket_does_not_log_auth_values(caplog):
    signature = "signed-payload-n8f7h38"
    topic = "unexpected-family/private-topic"
    ticket = {**_signed_payload(), "aws_digest": signature, "topic": topic}
    response = FakeResponse(
        status=200,
        json_body=aiohttp.ContentTypeError(None, (), message="Wrong content type"),
        text_body=json.dumps(ticket),
    )
    client = api.EnphaseEVClient(FakeSession([response]), "123456789", None, None)
    client.set_battery_profile = AsyncMock(return_value={})
    with caplog.at_level(logging.DEBUG):
        result = await client.set_battery_reserve_confirmed(
            profile="self-consumption",
            battery_backup_percentage=23,
            validate_payload=Mock(),
        )
    assert result is BatteryReserveWriteOutcome.NEEDS_READBACK
    assert signature not in caplog.text
    assert "private-topic" not in caplog.text
    assert ticket["aws_iot_endpoint"] not in caplog.text
    assert "invalid" in caplog.text.lower()


@pytest.mark.asyncio
async def test_profile_compatibility_retry_redacts_site(caplog):
    site = "2345678910"
    client = api.EnphaseEVClient(
        _DefaultSession(), site, _make_token({"user_id": "100"}), "COOKIE"
    )
    client._acquire_xsrf_token = AsyncMock(return_value="xsrf")  # noqa: SLF001
    client._json = _RequestMock(side_effect=[_make_cre(403), {}])  # noqa: SLF001
    with caplog.at_level(logging.DEBUG):
        await client.set_battery_profile(
            profile="self-consumption", battery_backup_percentage=23
        )
    assert "profile/[site]" in caplog.text
    assert site not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [502, 504])
async def test_inconclusive_gateway_response_keeps_listening(status, monkeypatch):
    monkeypatch.setattr(api_battery.time, "time_ns", lambda: 2_000_000)
    client = _make_client()
    client.battery_mqtt_signed_url = AsyncMock(return_value=_signed_payload())
    client._acquire_xsrf_token = AsyncMock(return_value="xsrf")  # noqa: SLF001
    client._json = _RequestMock(side_effect=_make_cre(status))  # noqa: SLF001

    async def await_response(*_args, after_subscribe, match, **_kwargs):
        await after_subscribe()
        payload = {
            "messageType": "profile_change_response",
            "type": "profile",
            "requestType": "mqtt",
            "profile": "self-consumption",
            "batteryBackupPercentage": 23,
            "status": 1,
            "ts": 3,
        }
        assert match(payload)
        return payload

    client._await_mqtt_write_result = AsyncMock(
        side_effect=await_response
    )  # noqa: SLF001
    submitted = Mock()
    result = await client.set_battery_reserve_confirmed(
        profile="self-consumption",
        battery_backup_percentage=23,
        validate_payload=Mock(),
        on_submitted=submitted,
    )
    submitted.assert_called_once()
    assert result is BatteryReserveWriteOutcome.ACKNOWLEDGED
    client._json.assert_awaited_once()  # noqa: SLF001


@pytest.mark.asyncio
async def test_xsrf_bootstrap_fallback_never_logs_the_site_id(caplog):
    site = "3456789102"
    session = FakeSession([FakeResponse(status=403, json_body={}) for _ in range(3)])
    client = api.EnphaseEVClient(session, site, None, None)

    with caplog.at_level(logging.DEBUG):
        assert await client._acquire_xsrf_token() is None  # noqa: SLF001

    assert len(session.calls) == 3
    assert "siteSettings/[site]" in caplog.text
    assert "/battery/sites/[site]/schedules/isValid" in caplog.text
    assert site not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("socket_closed", [False, True])
async def test_response_wait_end_preserves_a_put_still_in_progress(socket_closed):
    client = _make_client()
    ws = _ScriptedWebSocket(
        [("recv", b"\x20\x02\x00\x00"), ("recv", b"\x90\x03\x00\x01\x00")]
    )
    client._s.ws_connect = MagicMock(return_value=ws)  # noqa: SLF001
    put_started = asyncio.Event()
    put_finished = asyncio.Event()
    stream_finished = asyncio.Event()

    async def send_put():
        put_started.set()
        await put_finished.wait()

    async def read_stream(*_args, **_kwargs):
        await put_started.wait()
        stream_finished.set()
        if socket_closed:
            raise aiohttp.ClientConnectionError("MQTT WebSocket closed")
        return None

    client._consume_mqtt_write_result = AsyncMock(
        side_effect=read_stream
    )  # noqa: SLF001
    command = asyncio.create_task(
        client._await_mqtt_write_result(  # noqa: SLF001
            "iot.example.test",
            "t",
            "?username",
            after_subscribe=send_put,
            match=lambda _payload: True,
            timeout_s=900,
            origin="https://battery-profile-ui.enphaseenergy.com",
        )
    )
    await asyncio.wait_for(stream_finished.wait(), timeout=5)
    assert not command.done()
    put_finished.set()
    if socket_closed:
        with pytest.raises(aiohttp.ClientConnectionError, match="WebSocket closed"):
            await command
    else:
        assert await command is None


def test_mqtt_rejects_an_overlong_remaining_length():
    with pytest.raises(
        aiohttp.ClientConnectionError, match="Invalid MQTT remaining length"
    ):
        list(api.EnphaseEVClient._mqtt_packets(b"\x30\x80\x80\x80\x80"))  # noqa: SLF001


@pytest.mark.asyncio
async def test_reserve_put_403_does_not_retry_a_compatibility_variant():
    client = _make_client()
    client.update_credentials(eauth=_make_token({"user_id": "100"}), cookie="session=1")
    client.battery_mqtt_signed_url = AsyncMock(return_value={})
    client._acquire_xsrf_token = AsyncMock(return_value="xsrf")  # noqa: SLF001
    client._json = _RequestMock(side_effect=_make_cre(403))  # noqa: SLF001
    dispatched = Mock()

    with pytest.raises(aiohttp.ClientResponseError, match="403"):
        await client.set_battery_reserve_confirmed(
            profile="self-consumption",
            battery_backup_percentage=23,
            validate_payload=Mock(),
            on_dispatched=dispatched,
        )

    dispatched.assert_called_once()
    client._json.assert_awaited_once()  # noqa: SLF001


@pytest.mark.asyncio
async def test_mqtt_continues_waiting_after_http_returns():
    client = _make_client()
    ws = _ScriptedWebSocket(
        [
            ("recv", b"\x20\x02\x00\x00"),
            ("recv", b"\x90\x03\x00\x01\x00"),
        ]
    )
    client._s.ws_connect = MagicMock(return_value=ws)  # noqa: SLF001
    put_done = asyncio.Event()
    release_read = asyncio.Event()

    async def write():
        put_done.set()

    async def read(*_args, **_kwargs):
        await release_read.wait()
        return {"status": 1}

    client._consume_mqtt_write_result = AsyncMock(side_effect=read)  # noqa: SLF001
    command = asyncio.create_task(
        client._await_mqtt_write_result(  # noqa: SLF001
            "iot.example.test",
            "t",
            "?username",
            after_subscribe=write,
            match=lambda _payload: True,
            timeout_s=900,
            origin="https://battery-profile-ui.enphaseenergy.com",
        )
    )
    await asyncio.wait_for(put_done.wait(), timeout=5)
    await asyncio.sleep(0)
    assert not command.done()
    release_read.set()
    assert await command == {"status": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("flags", [2, 6, 8])
async def test_response_subscription_rejects_invalid_qos_flags(flags):
    client = _make_client()
    ws = _ScriptedWebSocket([("recv", _publish_frame("t", {"status": 1}, flags=flags))])

    with pytest.raises(aiohttp.ClientConnectionError, match="QoS 0 without DUP"):
        await client._consume_mqtt_write_result(  # noqa: SLF001
            ws,
            topic="t",
            match=lambda _payload: True,
            deadline=asyncio.get_running_loop().time() + 5,
            keepalive_s=5,
            buffer=bytearray(),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("connack", "suback"),
    [
        (b"\x21\x02\x00\x00", b"\x90\x03\x00\x01\x00"),
        (b"\x20\x02\x01\x00", b"\x90\x03\x00\x01\x00"),
        (b"\x20\x02\x00\x00", b"\x91\x03\x00\x01\x00"),
        (b"\x20\x02\x00\x00", b"\x90\x03\x00\x02\x00"),
        (b"\x20\x02\x00\x00", b"\x90\x03\x00\x01\x01"),
        (b"\x20\x02\x00\x00", b"\x90\x04\x00\x01\x00\x00"),
    ],
)
async def test_malformed_subscription_ack_uses_single_put_and_readback(connack, suback):
    client = _make_client()
    client.battery_mqtt_signed_url = AsyncMock(return_value=_signed_payload())
    client._s.ws_connect = MagicMock(  # noqa: SLF001
        return_value=_ScriptedWebSocket([("recv", connack), ("recv", suback)])
    )
    client.set_battery_profile = AsyncMock(return_value={})

    result = await client.set_battery_reserve_confirmed(
        profile="self-consumption",
        battery_backup_percentage=23,
        validate_payload=Mock(),
    )

    assert result is BatteryReserveWriteOutcome.NEEDS_READBACK
    client.set_battery_profile.assert_awaited_once()


@pytest.mark.asyncio
async def test_response_stream_sends_keepalive_during_incoming_traffic():
    client = _make_client()
    reply = {"status": 1}
    ws = _ScriptedWebSocket([("delay", 0.02), ("recv", _publish_frame("t", reply))])

    result = await client._consume_mqtt_write_result(  # noqa: SLF001
        ws,
        topic="t",
        match=lambda _payload: True,
        deadline=asyncio.get_running_loop().time() + 5,
        keepalive_s=0.005,
        buffer=bytearray(),
    )

    assert result == reply
    assert b"\xc0\x00" in ws.sent


@pytest.mark.asyncio
@pytest.mark.parametrize("write_kind", ["reserve", "profile"])
async def test_guarded_write_rechecks_while_connection_is_queued(
    monkeypatch, loopback_sockets, write_kind
):
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    blocked, queued, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    dispatched, submitted, received = Mock(), Mock(), Mock()
    current = True

    def validate(_payload):
        if not current:
            raise asyncio.CancelledError

    async def hold(_request):
        blocked.set()
        await release.wait()
        return web.Response()

    async def put(request):
        received(await request.json())
        return web.json_response({})

    async def mark_queued(*_args):
        queued.set()

    app = web.Application()
    app.router.add_get("/hold", hold)
    app.router.add_put("/service/batteryConfig/api/v1/profile/123", put)
    trace = aiohttp.TraceConfig()
    trace.on_connection_queued_start.append(mark_queued)

    async with (
        TestServer(app) as server,
        aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=1)) as shared,
        aiohttp.ClientSession(
            connector=shared.connector,
            connector_owner=False,
            cookie_jar=shared.cookie_jar,
            trace_configs=[trace, guarded_write_trace()],
        ) as guarded,
    ):
        monkeypatch.setattr(
            api_battery, "BASE_URL", str(server.make_url("/")).rstrip("/")
        )
        client = api.EnphaseEVClient(
            shared, "123", None, None, guarded_read_session=guarded
        )
        client.battery_mqtt_signed_url = AsyncMock(return_value={})
        client._acquire_xsrf_token = AsyncMock(return_value="xsrf")  # noqa: SLF001

        async def use_connection():
            async with shared.get(server.make_url("/hold")):
                pass

        blocker = asyncio.create_task(use_connection())
        try:
            await asyncio.wait_for(blocked.wait(), timeout=5)
            if write_kind == "reserve":
                request = client.set_battery_reserve_confirmed(
                    profile="self-consumption",
                    battery_backup_percentage=25,
                    validate_payload=Mock(),
                    on_dispatched=dispatched,
                    on_submitted=submitted,
                )
            else:
                request = client.set_battery_profile(
                    profile="self-consumption",
                    battery_backup_percentage=25,
                    validate_payload=validate,
                    on_profile_dispatch=dispatched,
                )
            command = asyncio.create_task(request)
            await asyncio.wait_for(queued.wait(), timeout=5)
            if write_kind == "reserve":
                command.cancel()
            else:
                current = False
                release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(command, timeout=5)
        finally:
            release.set()
            await blocker

    dispatched.assert_not_called()
    submitted.assert_not_called()
    received.assert_not_called()


@pytest.mark.asyncio
async def test_definitive_http_rejection_takes_precedence_over_buffered_mqtt():
    client = _make_client()
    ws = _ScriptedWebSocket(
        [
            ("recv", b"\x20\x02\x00\x00"),
            ("recv", b"\x90\x03\x00\x01\x00"),
            ("recv", _publish_frame("t", {"status": 1})),
        ]
    )
    client._s.ws_connect = MagicMock(return_value=ws)  # noqa: SLF001

    async def reject():
        raise _make_cre(403)

    with pytest.raises(aiohttp.ClientResponseError, match="403"):
        await client._await_mqtt_write_result(  # noqa: SLF001
            "iot.example.test",
            "t",
            "?username",
            after_subscribe=reject,
            match=lambda _payload: True,
            timeout_s=900,
            origin="https://battery-profile-ui.enphaseenergy.com",
        )


@pytest.mark.asyncio
async def test_reserve_cannot_send_with_a_session_missing_the_authorization_trace():
    async with aiohttp.ClientSession() as session:
        client = api.EnphaseEVClient(session, "123", None, None)
        client.battery_mqtt_signed_url = AsyncMock(return_value={})
        client._acquire_xsrf_token = AsyncMock(return_value="xsrf")  # noqa: SLF001

        with pytest.raises(
            RuntimeError, match="Guarded write requires the request trace"
        ):
            await client.set_battery_reserve_confirmed(
                profile="self-consumption",
                battery_backup_percentage=23,
                validate_payload=Mock(),
            )


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [403, 502])
async def test_reserve_rejection_does_not_wait_for_the_http_error_body(
    monkeypatch, loopback_sockets, status
):
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    release_body = asyncio.Event()
    put_count = 0

    async def reject(request):
        nonlocal put_count
        put_count += 1
        response = web.StreamResponse(status=status)
        await response.prepare(request)
        await release_body.wait()
        return response

    app = web.Application()
    app.router.add_put("/service/batteryConfig/api/v1/profile/123", reject)

    async with (
        TestServer(app) as server,
        aiohttp.ClientSession(trace_configs=[guarded_write_trace()]) as session,
    ):
        monkeypatch.setattr(
            api_battery, "BASE_URL", str(server.make_url("/")).rstrip("/")
        )
        client = api.EnphaseEVClient(session, "123", None, None)
        client.battery_mqtt_signed_url = AsyncMock(return_value={})
        client._acquire_xsrf_token = AsyncMock(return_value="xsrf")  # noqa: SLF001
        pending = client.set_battery_reserve_confirmed(
            profile="self-consumption",
            battery_backup_percentage=25,
            validate_payload=Mock(),
        )
        try:
            if status == 403:
                with pytest.raises(aiohttp.ClientResponseError, match="403"):
                    await asyncio.wait_for(pending, timeout=5)
            else:
                release_body.set()
                outcome = await asyncio.wait_for(pending, timeout=5)
                assert outcome is BatteryReserveWriteOutcome.NEEDS_READBACK
        finally:
            release_body.set()

    assert put_count == 1


@pytest.mark.asyncio
async def test_facade_can_supply_a_dispatch_observer_without_a_payload_validator():
    client = _make_client()
    client._acquire_xsrf_token = AsyncMock(return_value="xsrf")  # noqa: SLF001
    client._json = _RequestMock(return_value={})  # noqa: SLF001
    mark_dispatch = Mock()

    await client.set_battery_profile(
        profile="self-consumption",
        battery_backup_percentage=25,
        on_reserve_dispatch=mark_dispatch,
    )

    mark_dispatch.assert_called_once()
