"""Tests for the battery reserve MQTT write-confirmation path (#1025).

These cover the MQTT write-confirmation primitive in ``api_client/mqtt.py``
and the ``battery_surface`` orchestration that drives the lean ``/profile``
write, confirming the result from the ``profile_change_response`` stream and
degrading cleanly to the readback poll on every failure mode.
"""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from custom_components.enphase_ev import api
from custom_components.enphase_ev.api_client import battery_surface as api_battery
from custom_components.enphase_ev.api_client.errors import (
    HttpUnauthorized,
    InvalidPayloadError,
)


class _RequestMock(AsyncMock):
    """Resolve callable/awaitable header policies like the real transport."""

    async def _execute_mock_call(self, *args, **kwargs):
        headers = kwargs.get("headers")
        if callable(headers):
            headers = headers()
            if inspect.isawaitable(headers):
                headers = await headers
            kwargs["headers"] = headers
        return await super()._execute_mock_call(*args, **kwargs)


class _DefaultSession:
    """Session stub that safely absorbs unexpected request calls."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict]] = []
        self.cookie_jar = SimpleNamespace(filter_cookies=lambda _url: {})

    def request(self, method: str, url: str, **kwargs):
        self.calls.append((method, url, kwargs))
        raise AssertionError("unexpected direct session request")


def _make_client() -> api.EnphaseEVClient:
    return api.EnphaseEVClient(_DefaultSession(), "SITE", "EAUTH", "COOKIE")


def _make_token(payload: dict) -> str:
    payload_b64 = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode()
    return f"header.{payload_b64.rstrip('=')}.sig"


def _make_cre(status: int, message: str = "error") -> aiohttp.ClientResponseError:
    req_info = SimpleNamespace(real_url="https://example.test/path")
    return aiohttp.ClientResponseError(
        request_info=req_info, history=(), status=status, message=message
    )


def _publish_frame(topic: str, payload: dict) -> bytes:
    return api.EnphaseEVClient._mqtt_packet(  # noqa: SLF001
        0x30,
        api.EnphaseEVClient._mqtt_string(topic)  # noqa: SLF001
        + json.dumps(payload).encode(),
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
    ws = _ScriptedWebSocket(
        [
            ("recv", b"\x20\x02\x00\x00"),  # CONNACK ok
            ("recv", b"\x90\x03\x00\x01\x00"),  # SUBACK granted
            ("recv", _publish_frame("t", {"messageType": "battery"})),  # unrelated
            ("timeout",),  # keepalive tick -> PINGREQ
            ("recv", b"\xd0\x00"),  # PINGRESP ignored
            ("recv", _publish_frame("t", match_payload)),  # result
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
        "v1/server/response-stream/abc",
        "?username",
        after_subscribe=_after_subscribe,
        match=_match,
        timeout_s=30,
        origin=origin,
        keepalive_s=0.01,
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
        match=lambda _payload: True,
        deadline=deadline,
        keepalive_s=5,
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
            match=lambda _payload: True,
            deadline=deadline,
            keepalive_s=5,
        )


# ---------------------------------------------------------------------------
# battery_surface helpers and orchestration
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (23, 23),
        (23.0, 23),
        (True, None),
        (False, None),
        ("23", None),
        (None, None),
    ],
)
def test_coerce_optional_int(value, expected) -> None:
    assert api_battery._coerce_optional_int(value) == expected  # noqa: SLF001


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
async def test_set_battery_reserve_via_profile_sends_minimal_body() -> None:
    client = _make_client()
    client._acquire_xsrf_token = AsyncMock(return_value="fresh-xsrf")  # noqa: SLF001
    client._json = _RequestMock(return_value={"message": "success"})  # noqa: SLF001

    await client.set_battery_reserve_via_profile(
        profile="self-consumption",
        battery_backup_percentage=20,
    )

    args, kwargs = client._json.await_args
    assert args[0] == "PUT"
    assert args[1].endswith("/batteryConfig/api/v1/profile/SITE")
    assert kwargs["json"] == {
        "profile": "self-consumption",
        "batteryBackupPercentage": 20,
    }


@pytest.mark.asyncio
async def test_set_battery_reserve_via_profile_includes_subtype() -> None:
    client = _make_client()
    client._acquire_xsrf_token = AsyncMock(return_value="fresh-xsrf")  # noqa: SLF001
    client._json = _RequestMock(return_value={"message": "success"})  # noqa: SLF001

    await client.set_battery_reserve_via_profile(
        profile="cost_savings",
        battery_backup_percentage=21,
        operation_mode_sub_type="prioritize-energy",
    )

    assert client._json.await_args.kwargs["json"] == {  # noqa: SLF001
        "profile": "cost_savings",
        "batteryBackupPercentage": 21,
        "operationModeSubType": "prioritize-energy",
    }


@pytest.mark.parametrize(("status", "confirmed"), [(1, True), (0, False)])
@pytest.mark.asyncio
async def test_set_battery_reserve_confirmed_maps_stream_status(
    status, confirmed
) -> None:
    client = _make_client()
    client.battery_mqtt_signed_url = AsyncMock(return_value=_signed_payload())
    put = AsyncMock(return_value={"message": "success"})
    client.set_battery_reserve_via_profile = put

    async def _fake_await(
        endpoint, topic, username, *, after_subscribe, match, timeout_s, origin
    ):
        assert endpoint == "iot.example.test"
        assert topic == "v1/server/response-stream/abc"
        assert username and username.startswith("?")
        assert origin == "https://battery-profile-ui.enphaseenergy.com"
        await after_subscribe()
        payload = {
            "messageType": "profile_change_response",
            "status": status,
            "batteryBackupPercentage": 23,
        }
        assert match(payload) is True
        return payload

    client._await_mqtt_write_result = AsyncMock(side_effect=_fake_await)  # noqa: SLF001

    result = await client.set_battery_reserve_confirmed(
        profile="self-consumption",
        battery_backup_percentage=23,
    )

    assert result.source == "mqtt"
    assert result.confirmed is confirmed
    assert result.status == status
    assert result.applied_reserve == 23
    put.assert_awaited_once()


@pytest.mark.asyncio
async def test_set_battery_reserve_confirmed_match_rejects_other_reserve() -> None:
    client = _make_client()
    client.battery_mqtt_signed_url = AsyncMock(return_value=_signed_payload())
    client.set_battery_reserve_via_profile = AsyncMock(return_value={})
    captured: dict = {}

    async def _fake_await(*_a, after_subscribe, match, **_k):
        await after_subscribe()
        captured["match_other"] = match(
            {
                "messageType": "profile_change_response",
                "batteryBackupPercentage": 99,
            }
        )
        captured["match_non_profile"] = match({"messageType": "battery"})
        return None

    client._await_mqtt_write_result = AsyncMock(side_effect=_fake_await)  # noqa: SLF001

    await client.set_battery_reserve_confirmed(
        profile="self-consumption",
        battery_backup_percentage=23,
    )

    assert captured == {"match_other": False, "match_non_profile": False}


@pytest.mark.asyncio
async def test_set_battery_reserve_confirmed_timeout_returns_timeout_source() -> None:
    client = _make_client()
    client.battery_mqtt_signed_url = AsyncMock(return_value=_signed_payload())
    put = AsyncMock(return_value={"message": "success"})
    client.set_battery_reserve_via_profile = put

    async def _fake_await(*_a, after_subscribe, **_k):
        await after_subscribe()
        return None

    client._await_mqtt_write_result = AsyncMock(side_effect=_fake_await)  # noqa: SLF001

    result = await client.set_battery_reserve_confirmed(
        profile="self-consumption",
        battery_backup_percentage=23,
    )

    assert result.source == "timeout"
    assert result.confirmed is False
    put.assert_awaited_once()


@pytest.mark.parametrize("signed", [None, {"topic": "v1/server/x"}])
@pytest.mark.asyncio
async def test_set_battery_reserve_confirmed_falls_back_without_stream(signed) -> None:
    client = _make_client()
    if signed is None:
        client.battery_mqtt_signed_url = AsyncMock(side_effect=_make_cre(500))
    else:
        client.battery_mqtt_signed_url = AsyncMock(return_value=signed)
    put = AsyncMock(return_value={"message": "success"})
    client.set_battery_reserve_via_profile = put
    client._await_mqtt_write_result = AsyncMock()  # noqa: SLF001

    result = await client.set_battery_reserve_confirmed(
        profile="self-consumption",
        battery_backup_percentage=23,
    )

    assert result.source == "stream_unavailable"
    assert result.confirmed is False
    put.assert_awaited_once()
    client._await_mqtt_write_result.assert_not_called()  # noqa: SLF001


@pytest.mark.asyncio
async def test_set_battery_reserve_confirmed_falls_back_on_unauthorized_signed_url() -> (
    None
):
    client = _make_client()
    client.battery_mqtt_signed_url = AsyncMock(side_effect=HttpUnauthorized())
    put = AsyncMock(return_value={"message": "success"})
    client.set_battery_reserve_via_profile = put
    client._await_mqtt_write_result = AsyncMock()  # noqa: SLF001

    result = await client.set_battery_reserve_confirmed(
        profile="self-consumption",
        battery_backup_percentage=23,
    )

    assert result.source == "stream_unavailable"
    put.assert_awaited_once()
    client._await_mqtt_write_result.assert_not_called()  # noqa: SLF001


@pytest.mark.asyncio
async def test_signed_url_error_redacts_identifiers_in_debug_log(caplog) -> None:
    client = _make_client()
    leaky = _make_cre(500, "Internal Server Error")
    leaky.request_info = SimpleNamespace(
        real_url=(
            "https://enlighten.enphaseenergy.com/service/batteryConfig/api/v1/"
            "mqttSignedUrl/SITE?userId=secret-user-9988776"
        )
    )
    client.battery_mqtt_signed_url = AsyncMock(side_effect=leaky)
    client.set_battery_reserve_via_profile = AsyncMock(
        return_value={"message": "success"}
    )
    client._await_mqtt_write_result = AsyncMock()  # noqa: SLF001

    with caplog.at_level(logging.DEBUG):
        result = await client.set_battery_reserve_confirmed(
            profile="self-consumption",
            battery_backup_percentage=23,
        )

    assert result.source == "stream_unavailable"
    signed_logs = " ".join(
        record.getMessage()
        for record in caplog.records
        if "signed URL unavailable" in record.getMessage()
    )
    assert signed_logs
    assert "HTTP 500" in signed_logs
    assert "secret-user-9988776" not in signed_logs
    assert "userId" not in signed_logs
    assert "mqttSignedUrl/SITE" not in signed_logs


@pytest.mark.asyncio
async def test_set_battery_reserve_confirmed_socket_drop_after_put_no_retry() -> None:
    client = _make_client()
    client.battery_mqtt_signed_url = AsyncMock(return_value=_signed_payload())
    put = AsyncMock(return_value={"message": "success"})
    client.set_battery_reserve_via_profile = put

    async def _fake_await(*_a, after_subscribe, **_k):
        await after_subscribe()
        raise aiohttp.ClientConnectionError("socket dropped")

    client._await_mqtt_write_result = AsyncMock(side_effect=_fake_await)  # noqa: SLF001

    result = await client.set_battery_reserve_confirmed(
        profile="self-consumption",
        battery_backup_percentage=23,
    )

    assert result.source == "stream_unavailable"
    put.assert_awaited_once()


@pytest.mark.asyncio
async def test_set_battery_reserve_confirmed_socket_drop_before_put_retries() -> None:
    client = _make_client()
    client.battery_mqtt_signed_url = AsyncMock(return_value=_signed_payload())
    put = AsyncMock(return_value={"message": "success"})
    client.set_battery_reserve_via_profile = put

    async def _fake_await(*_a, after_subscribe, **_k):
        raise aiohttp.ClientConnectionError("handshake failed")

    client._await_mqtt_write_result = AsyncMock(side_effect=_fake_await)  # noqa: SLF001

    result = await client.set_battery_reserve_confirmed(
        profile="self-consumption",
        battery_backup_percentage=23,
    )

    assert result.source == "stream_unavailable"
    put.assert_awaited_once()


@pytest.mark.asyncio
async def test_set_battery_reserve_confirmed_put_decode_error_no_retry() -> None:
    client = _make_client()
    client.battery_mqtt_signed_url = AsyncMock(return_value=_signed_payload())
    put = AsyncMock(side_effect=InvalidPayloadError("malformed accepted body"))
    client.set_battery_reserve_via_profile = put

    async def _fake_await(*_a, after_subscribe, **_k):
        await after_subscribe()
        return None

    client._await_mqtt_write_result = AsyncMock(side_effect=_fake_await)  # noqa: SLF001

    result = await client.set_battery_reserve_confirmed(
        profile="self-consumption",
        battery_backup_percentage=23,
    )

    assert result.source == "stream_unavailable"
    put.assert_awaited_once()


@pytest.mark.asyncio
async def test_set_battery_reserve_confirmed_put_http_error_propagates() -> None:
    client = _make_client()
    client.battery_mqtt_signed_url = AsyncMock(return_value=_signed_payload())
    client.set_battery_reserve_via_profile = AsyncMock(side_effect=_make_cre(403))

    async def _fake_await(*_a, after_subscribe, **_k):
        await after_subscribe()
        return None

    client._await_mqtt_write_result = AsyncMock(side_effect=_fake_await)  # noqa: SLF001

    with pytest.raises(aiohttp.ClientResponseError) as err:
        await client.set_battery_reserve_confirmed(
            profile="self-consumption",
            battery_backup_percentage=23,
        )
    assert err.value.status == 403
