"""MQTT websocket framing and decoding for signed Enphase live telemetry.

The facade supplies the injected session and site identity; this surface never
creates or closes an HTTP session.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any, AsyncIterator, Awaitable, Callable, Iterable, cast
from urllib.parse import urlencode

import aiohttp

from ..const import BASE_URL

_LIVE_STATUS_GRID_RELAY_ENUM = {
    0: "OPER_RELAY_UNKNOWN",
    1: "OPER_RELAY_OPEN",
    2: "OPER_RELAY_CLOSED",
    3: "OPER_RELAY_OFFGRID_AC_GRID_PRESENT",
    4: "OPER_RELAY_OFFGRID_READY_FOR_RESYNC_CMD",
    5: "OPER_RELAY_WAITING_TO_INITIALIZE_ON_GRID",
}


def _unique_mqtt_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """Reject ambiguous JSON objects on the command response stream."""
    payload = dict(pairs)
    if len(payload) != len(pairs):
        raise ValueError("Duplicate MQTT response field")
    return payload


class MqttStreamSurface:
    """Cohesive live-stream transport inherited by the compatibility facade."""

    _site: str
    _s: aiohttp.ClientSession

    @staticmethod
    def _coerce_text(value: object) -> str | None:
        if value is None:
            return None
        text = str(value).strip()
        return text or None

    def _site_livestream_mqtt_username(
        self, authorizer: dict[str, object]
    ) -> str | None:
        authorizer_name = self._coerce_text(authorizer.get("aws_authorizer"))
        token_key = self._coerce_text(authorizer.get("aws_token_key"))
        token_value = self._coerce_text(authorizer.get("aws_token_value"))
        digest = self._coerce_text(authorizer.get("aws_digest"))
        if (
            authorizer_name is None
            or token_key is None
            or token_value is None
            or digest is None
        ):
            return None
        return "?" + urlencode(
            {
                "x-amz-customauthorizer-name": authorizer_name,
                token_key: token_value,
                "site-id": str(self._site),
                "x-amz-customauthorizer-signature": digest,
                "env": "production",
            }
        )

    async def _read_mqtt_websocket_payload(
        self,
        endpoint: str,
        topic: str,
        username: str,
        *,
        timeout_s: float,
    ) -> bytes:
        deadline = asyncio.get_running_loop().time() + timeout_s
        client_id = f"ha-enphase-ev-{uuid.uuid4().hex[:20]}"
        async with self._mqtt_subscription(
            endpoint,
            topic,
            username,
            client_id=client_id,
            origin=BASE_URL,
            deadline=deadline,
        ) as (ws, buffer):
            packet_type, payload = await self._wait_for_mqtt_packet(
                ws, {0x30}, deadline=deadline, buffer=buffer
            )
            return self._mqtt_publish_payload(packet_type, payload)

    @asynccontextmanager
    async def _mqtt_subscription(
        self,
        endpoint: str,
        topic: str,
        username: str,
        *,
        client_id: str,
        origin: str,
        deadline: float,
        close_timeout: float | None = None,
    ) -> AsyncIterator[tuple[aiohttp.ClientWebSocketResponse, bytearray]]:
        buffer = bytearray()
        ws_connect = cast(Callable[..., Any], self._s.ws_connect)
        async with AsyncExitStack() as connection:
            async with asyncio.timeout_at(deadline):
                ws = await connection.enter_async_context(
                    ws_connect(
                        f"wss://{endpoint}/mqtt",
                        protocols=("mqtt",),
                        headers={"Origin": origin},
                        timeout=(
                            self._mqtt_remaining_timeout(deadline)
                            if close_timeout is None
                            else aiohttp.ClientWSTimeout(ws_close=close_timeout)
                        ),
                    )
                )
                await ws.send_bytes(self._mqtt_connect_packet(client_id, username))
                packet_type, connack_payload = await self._wait_for_mqtt_packet(
                    ws, {0x20}, deadline=deadline, buffer=buffer
                )
                self._validate_mqtt_connack(connack_payload, packet_type=packet_type)
                await ws.send_bytes(self._mqtt_subscribe_packet(topic))
                packet_type, suback_payload = await self._wait_for_mqtt_packet(
                    ws, {0x90}, deadline=deadline, buffer=buffer
                )
                self._validate_mqtt_suback(suback_payload, packet_type=packet_type)
            yield ws, buffer

    async def _await_mqtt_write_result(
        self,
        endpoint: str,
        topic: str,
        username: str,
        *,
        after_subscribe: Callable[[], Awaitable[None]],
        match: Callable[[dict[str, object]], bool],
        timeout_s: float,
        origin: str,
    ) -> dict[str, object] | None:
        loop = asyncio.get_running_loop()
        client_id = f"ha-enphase-ev-bp-{uuid.uuid4().hex[:16]}"
        async with self._mqtt_subscription(
            endpoint,
            topic,
            username,
            client_id=client_id,
            origin=origin,
            deadline=loop.time() + 10,
            close_timeout=0,
        ) as (ws, buffer):
            # Anything bundled with SUBACK arrived before the write.
            for _packet in self._mqtt_packets(buffer):
                pass
            deadline = loop.time() + timeout_s
            write = asyncio.ensure_future(after_subscribe())
            receive = asyncio.create_task(
                self._consume_mqtt_write_result(
                    ws,
                    topic=topic,
                    match=match,
                    deadline=deadline,
                    keepalive_s=15,
                    buffer=buffer,
                )
            )
            try:
                done, _ = await asyncio.wait(
                    (write, receive), return_when=asyncio.FIRST_COMPLETED
                )
                if write in done:
                    write.result()
                if receive in done:
                    try:
                        result = receive.result()
                    except (aiohttp.ClientError, OSError):
                        # A socket loss must not interrupt a write still being sent.
                        await write
                        raise
                    if result is not None:
                        return result
                await write
                return await receive
            finally:
                for task in (write, receive):
                    task.cancel()
                await asyncio.gather(write, receive, return_exceptions=True)

    async def _consume_mqtt_write_result(
        self,
        ws: aiohttp.ClientWebSocketResponse,
        *,
        topic: str,
        match: Callable[[dict[str, object]], bool],
        deadline: float,
        keepalive_s: float,
        buffer: bytearray,
    ) -> dict[str, object] | None:
        topic_field = self._mqtt_string(topic)
        incomplete_before_write = bool(buffer)
        loop = asyncio.get_running_loop()
        next_ping = loop.time() + keepalive_s
        while True:
            now = loop.time()
            if now >= deadline:
                return None
            if now >= next_ping:
                await ws.send_bytes(self._mqtt_pingreq_packet())
                next_ping = loop.time() + keepalive_s
            for packet_type, payload in self._mqtt_packets(buffer):
                if incomplete_before_write:
                    incomplete_before_write = False
                    continue
                if packet_type & 0xF0 != 0x30:
                    continue
                if packet_type & 0x0E:
                    raise aiohttp.ClientConnectionError(
                        "MQTT response subscription requires QoS 0 without DUP"
                    )
                if packet_type & 1 or not payload.startswith(topic_field):
                    continue
                try:
                    decoded = json.loads(
                        self._mqtt_publish_payload(packet_type, payload).decode(),
                        object_pairs_hook=_unique_mqtt_object,
                    )
                except (ValueError, RecursionError):
                    continue
                if isinstance(decoded, dict) and match(decoded):
                    return decoded
            try:
                msg = await ws.receive(timeout=min(deadline, next_ping) - now)
            except asyncio.TimeoutError:
                next_ping = loop.time()
                continue
            if msg.type == aiohttp.WSMsgType.BINARY:
                buffer.extend(msg.data)
            elif msg.type in (
                aiohttp.WSMsgType.CLOSED,
                aiohttp.WSMsgType.CLOSE,
                aiohttp.WSMsgType.ERROR,
            ):
                raise aiohttp.ClientConnectionError("MQTT WebSocket closed")

    @staticmethod
    def _mqtt_pingreq_packet() -> bytes:
        return b"\xc0\x00"

    @staticmethod
    def _mqtt_remaining_timeout(deadline: float) -> float:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise asyncio.TimeoutError
        return remaining

    @staticmethod
    def _mqtt_string(value: str) -> bytes:
        data = value.encode()
        return len(data).to_bytes(2, "big") + data

    @staticmethod
    def _mqtt_remaining_length(length: int) -> bytes:
        encoded = bytearray()
        while True:
            digit = length % 128
            length //= 128
            if length > 0:
                digit |= 0x80
            encoded.append(digit)
            if length == 0:
                return bytes(encoded)

    @classmethod
    def _mqtt_packet(cls, packet_type: int, payload: bytes) -> bytes:
        return bytes([packet_type]) + cls._mqtt_remaining_length(len(payload)) + payload

    @classmethod
    def _mqtt_connect_packet(cls, client_id: str, username: str) -> bytes:
        variable_header = (
            cls._mqtt_string("MQTT")
            + b"\x04"  # MQTT 3.1.1
            + b"\x82"  # username + clean session
            + (30).to_bytes(2, "big")
        )
        payload = cls._mqtt_string(client_id) + cls._mqtt_string(username)
        return cls._mqtt_packet(0x10, variable_header + payload)

    @classmethod
    def _mqtt_subscribe_packet(cls, topic: str) -> bytes:
        payload = (1).to_bytes(2, "big") + cls._mqtt_string(topic) + b"\x00"
        return cls._mqtt_packet(0x82, payload)

    @staticmethod
    def _validate_mqtt_connack(payload: bytes, *, packet_type: int = 0x20) -> None:
        if len(payload) < 2:
            raise aiohttp.ClientConnectionError("MQTT CONNACK payload was incomplete")
        return_code = payload[1]
        if return_code:
            raise aiohttp.ClientConnectionError(
                f"MQTT CONNECT was rejected with return code {return_code}"
            )
        if packet_type != 0x20 or payload != b"\x00\x00":
            raise aiohttp.ClientConnectionError(
                "Invalid MQTT CONNACK for clean session"
            )

    @staticmethod
    def _validate_mqtt_suback(payload: bytes, *, packet_type: int = 0x90) -> None:
        if len(payload) < 3:
            raise aiohttp.ClientConnectionError("MQTT SUBACK payload was incomplete")
        if payload == b"\x00\x01\x80":
            raise aiohttp.ClientConnectionError("MQTT subscription was rejected")
        if packet_type != 0x90 or payload != b"\x00\x01\x00":
            raise aiohttp.ClientConnectionError(
                "Invalid MQTT SUBACK for QoS 0 subscription"
            )

    @classmethod
    def _mqtt_packets(cls, data: bytes | bytearray) -> Iterable[tuple[int, bytes]]:
        """Consume complete packets, retaining partial data across WebSocket messages."""
        buffer = data if isinstance(data, bytearray) else bytearray(data)
        while len(buffer) >= 2:
            packet_type = buffer[0]
            remaining = 0
            for offset, digit in enumerate(buffer[1:5], start=1):
                remaining |= (digit & 0x7F) << (7 * (offset - 1))
                if not digit & 0x80:
                    break
            else:
                if len(buffer) >= 5:
                    raise aiohttp.ClientConnectionError("Invalid MQTT remaining length")
                return
            start = offset + 1
            end = start + remaining
            if end > len(buffer):
                return
            payload = bytes(buffer[start:end])
            del buffer[:end]
            yield packet_type, payload

    @classmethod
    async def _wait_for_mqtt_packet(
        cls,
        ws: aiohttp.ClientWebSocketResponse,
        packet_prefixes: set[int],
        *,
        deadline: float,
        buffer: bytearray | None = None,
    ) -> tuple[int, bytes]:
        if buffer is None:
            buffer = bytearray()
        while True:
            for packet_type, payload in cls._mqtt_packets(buffer):
                if packet_type & 0xF0 in packet_prefixes:
                    return packet_type, payload
            msg = await ws.receive(timeout=cls._mqtt_remaining_timeout(deadline))
            if msg.type == aiohttp.WSMsgType.BINARY:
                buffer.extend(msg.data)
            elif msg.type in (
                aiohttp.WSMsgType.CLOSED,
                aiohttp.WSMsgType.CLOSE,
                aiohttp.WSMsgType.ERROR,
            ):
                raise aiohttp.ClientConnectionError("MQTT WebSocket closed")

    @staticmethod
    def _mqtt_publish_payload(packet_type: int, payload: bytes) -> bytes:
        if len(payload) < 2:
            return b""
        topic_len = int.from_bytes(payload[:2], "big")
        offset = 2 + topic_len
        qos = (packet_type & 0x06) >> 1
        if qos:
            offset += 2
        return payload[offset:]

    @staticmethod
    def _decode_json_mqtt_payload(payload: bytes) -> object | None:
        text = payload.decode("utf-8", "ignore").strip(" \t\r\n\0")
        if not text:
            return None
        try:
            return cast(object, json.loads(text))
        except ValueError:
            start = text.find("{")
            end = text.rfind("}")
            if start == -1 or end <= start:
                return None
            try:
                return cast(object, json.loads(text[start : end + 1]))
            except ValueError:
                return None

    @classmethod
    def _decode_site_livestream_payload(
        cls, payload: bytes
    ) -> dict[str, object] | None:
        decoded = cls._decode_json_mqtt_payload(payload)
        if isinstance(decoded, dict):
            return decoded
        grid_relay = cls._decode_live_status_grid_relay(payload)
        if grid_relay is None:
            return None
        return {"meters": {"gridRelay": grid_relay}}

    @staticmethod
    def _protobuf_varint(data: bytes, offset: int) -> tuple[int, int] | None:
        value = 0
        for shift in range(0, 70, 7):
            if offset >= len(data):
                return None
            byte = data[offset]
            offset += 1
            value |= (byte & 0x7F) << shift
            if not byte & 0x80:
                return value, offset
        return None

    @classmethod
    def _protobuf_field(
        cls,
        data: bytes,
        field_number: int,
        wire_type: int,
    ) -> int | bytes | None:
        offset = 0
        field_value: int | bytes
        while offset < len(data):
            key_result = cls._protobuf_varint(data, offset)
            if key_result is None:
                return None
            key, offset = key_result
            current_field = key >> 3
            current_wire = key & 0x07
            if current_field == 0:
                return None

            if current_wire == 0:
                value_result = cls._protobuf_varint(data, offset)
                if value_result is None:
                    return None
                field_value, offset = value_result
            elif current_wire == 1:
                end = offset + 8
                if end > len(data):
                    return None
                field_value = data[offset:end]
                offset = end
            elif current_wire == 2:
                length_result = cls._protobuf_varint(data, offset)
                if length_result is None:
                    return None
                length, offset = length_result
                end = offset + length
                if end > len(data):
                    return None
                field_value = data[offset:end]
                offset = end
            elif current_wire == 5:
                end = offset + 4
                if end > len(data):
                    return None
                field_value = data[offset:end]
                offset = end
            else:
                return None

            if current_field == field_number and current_wire == wire_type:
                return field_value
        return None

    @classmethod
    def _decode_live_status_grid_relay(cls, payload: bytes) -> str | None:
        # DataMsg.meters is field 3; MeterSummaryData.grid_relay is field 5.
        meters = cls._protobuf_field(payload, 3, 2)
        if not isinstance(meters, bytes):
            return None
        grid_relay = cls._protobuf_field(meters, 5, 0)
        if not isinstance(grid_relay, int):
            return None
        return _LIVE_STATUS_GRID_RELAY_ENUM.get(grid_relay)
