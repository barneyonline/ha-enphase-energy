"""MQTT websocket framing and decoding for signed Enphase live telemetry.

The facade supplies the injected session and site identity; this surface never
creates or closes an HTTP session.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from itertools import batched
from typing import (
    Any,
    AsyncIterator,
    Awaitable,
    Callable,
    Coroutine,
    Iterable,
    cast,
)
from urllib.parse import urlencode

import aiohttp

from ..api_models import (
    ALL_LIVE_FIELDS,
    LiveChargerPower,
    LiveStatusFrame,
    LiveStatusFrameRejection,
    LiveStatusObservation,
    LiveStatusPowerMatch,
)
from ..const import BASE_URL
from ..power_validation import EXTREME_SITE_POWER_W

_LIVE_STATUS_GRID_RELAY_ENUM = {
    0: "OPER_RELAY_UNKNOWN",
    1: "OPER_RELAY_OPEN",
    2: "OPER_RELAY_CLOSED",
    3: "OPER_RELAY_OFFGRID_AC_GRID_PRESENT",
    4: "OPER_RELAY_OFFGRID_READY_FOR_RESYNC_CMD",
    5: "OPER_RELAY_WAITING_TO_INITIALIZE_ON_GRID",
}
_GATEWAY_BATTERY_MODES = {
    0: "backup_only",
    1: "self-consumption",
    2: "cost_savings",
}
_GENERATOR_RELAY_STATES = {
    6: "OPER_RELAY_GEN_OPEN",
    7: "OPER_RELAY_GEN_CLOSED",
    8: "OPER_RELAY_GEN_STARTUP",
    9: "OPER_RELAY_GEN_SYNC_READY",
    10: "OPER_RELAY_GEN_AC_STABLE",
    11: "OPER_RELAY_GEN_AC_UNSTABLE",
}
_LIVE_STATUS_MAX_PACKET = 64 * 1024
_LIVE_STATUS_KEEPALIVE_S = 15
# AWS IoT Core limits each SUBSCRIBE packet to eight topic filters.
_MQTT_MAX_SUBSCRIPTIONS = 8
# Leave measurement headroom above the IQ EV Charger 2's 22.1 kW rating.
_MAX_LIVE_CHARGER_POWER_W = 25_000
_MQTT_TERMINAL_MESSAGES = {
    aiohttp.WSMsgType.CLOSED,
    aiohttp.WSMsgType.CLOSE,
    aiohttp.WSMsgType.ERROR,
}


def _unique_mqtt_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """Reject ambiguous JSON objects from MQTT."""
    payload = dict(pairs)
    if len(payload) != len(pairs):
        raise ValueError("Duplicate MQTT response field")
    return payload


@dataclass(frozen=True, slots=True)
class ChargerMqttSubscription:
    """Optional EVSE publications carried on the Live Status socket."""

    topics: dict[str, str]
    receive: Callable[[LiveChargerPower], None]
    request_readings: Callable[[set[str]], Coroutine[Any, Any, None]] | None
    set_window_needed: Callable[[bool], None] | None = None


def _decode_live_charger_power(serial: str, body: bytes) -> LiveChargerPower | None:
    try:
        data = json.loads(body, object_pairs_hook=_unique_mqtt_object)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or str(data.get("sn")) != serial:
        return None
    watts = data.get("power_W")
    if (
        not isinstance(watts, (int, float))
        or isinstance(watts, bool)
        or not 0 <= watts <= _MAX_LIVE_CHARGER_POWER_W
    ):
        return None
    return LiveChargerPower(serial, float(watts), datetime.now(timezone.utc))


async def _stop_live_meter_request(task: asyncio.Task[None]) -> None:
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


@dataclass(slots=True)
class _ChargerMqttRead:
    """Track acknowledgements, readings and request cleanup for one socket."""

    subscription: ChargerMqttSubscription
    pending: dict[int, dict[bytes, str]]
    cleanup: AsyncExitStack
    accepted: dict[bytes, str] = field(default_factory=dict)
    outstanding: set[str] = field(default_factory=set)

    def acknowledge(self, payload: bytes) -> None:
        topics = self.pending.pop(int.from_bytes(payload[:2], "big"), None)
        if topics is not None and len(payload) == 2 + len(topics):
            granted = {
                topic: serial
                for (topic, serial), grant in zip(
                    topics.items(), payload[2:], strict=True
                )
                if grant == 0
            }
            self.outstanding.update(set(granted.values()) - set(self.accepted.values()))
            self.accepted.update(granted)
        set_window_needed = self.subscription.set_window_needed
        if set_window_needed is not None and (self.accepted or not self.pending):
            set_window_needed(bool(self.accepted))
        request_readings = self.subscription.request_readings
        if not self.pending and self.outstanding and request_readings is not None:
            task = asyncio.create_task(request_readings(self.outstanding.copy()))
            self.cleanup.push_async_callback(_stop_live_meter_request, task)

    def receive(self, payload: bytes, *, first_frame_only: bool) -> None:
        topic = payload[: 2 + int.from_bytes(payload[:2], "big")]
        if (serial := self.accepted.get(topic)) is not None and (
            not first_frame_only or serial in self.outstanding
        ):
            reading = _decode_live_charger_power(serial, payload[len(topic) :])
            if reading is not None:
                self.outstanding.discard(serial)
                self.subscription.receive(reading)


class MqttStreamSurface:
    """Cohesive live-stream transport inherited by the compatibility facade."""

    _site: str
    _s: aiohttp.ClientSession
    live_power_fields: frozenset[str] = ALL_LIVE_FIELDS

    @staticmethod
    def _coerce_text(value: object) -> str | None:
        if value is None:
            return None
        text = str(value).strip()
        return text or None

    def _site_livestream_mqtt_username(
        self, authorizer: dict[str, object], *, charger_count: int = 0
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
        parameters = {
            "x-amz-customauthorizer-name": authorizer_name,
            token_key: token_value,
            "site-id": str(self._site),
            "x-amz-customauthorizer-signature": digest,
            "env": "production",
        }
        if charger_count:
            parameters.update({"env": "prod", "evse-count": str(charger_count)})
        return "?" + urlencode(parameters)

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

    async def _read_live_status_frames(
        self,
        endpoint: str,
        topic: str,
        username: str,
        *,
        connect_deadline: float,
        receive: Callable[[LiveStatusObservation], None],
        stream_ended: Callable[[], None],
        first_frame_only: bool = False,
        chargers: ChargerMqttSubscription | None = None,
        first_site_deadline: float | None = None,
        skip_site: Callable[[], bool] | None = None,
    ) -> None:
        """Read the live subscription until it closes or the caller cancels."""
        async with self._mqtt_subscription(
            endpoint,
            topic,
            username,
            client_id=f"ha-enphase-ev-live-{uuid.uuid4().hex[:16]}",
            origin=BASE_URL,
            deadline=connect_deadline,
            close_timeout=1,
            max_packet_size=_LIVE_STATUS_MAX_PACKET,
        ) as (ws, buffer):
            try:
                await self._consume_live_status(
                    ws,
                    buffer,
                    topic,
                    receive,
                    first_frame_only=first_frame_only,
                    chargers=chargers,
                    skip_site=skip_site,
                    first_site_deadline=first_site_deadline,
                )
            finally:
                stream_ended()

    async def _consume_live_status(
        self,
        ws: aiohttp.ClientWebSocketResponse,
        buffer: bytearray,
        topic: str,
        receive: Callable[[LiveStatusObservation], None],
        *,
        first_frame_only: bool,
        chargers: ChargerMqttSubscription | None,
        first_site_deadline: float | None,
        skip_site: Callable[[], bool] | None = None,
    ) -> None:
        topic_field = self._mqtt_string(topic)
        if chargers is None:
            await self._consume_live_readings(
                ws,
                buffer,
                topic_field,
                receive,
                first_frame_only=first_frame_only,
                skip_site=skip_site,
            )
            return
        topics = (
            (self._mqtt_string(topic), serial)
            for topic, serial in chargers.topics.items()
        )
        subscriptions = {
            packet_id: dict(batch)
            for packet_id, batch in enumerate(
                batched(topics, _MQTT_MAX_SUBSCRIPTIONS), 2
            )
        }
        async with asyncio.timeout_at(first_site_deadline):
            for packet_id, fields in subscriptions.items():
                body = packet_id.to_bytes(2, "big") + b"".join(
                    topic_bytes + b"\x00" for topic_bytes in fields
                )
                await ws.send_bytes(self._mqtt_packet(0x82, body))
        async with AsyncExitStack() as cleanup:
            await self._consume_live_readings(
                ws,
                buffer,
                topic_field,
                receive,
                first_frame_only=first_frame_only,
                charger_read=_ChargerMqttRead(chargers, subscriptions, cleanup),
                first_site_deadline=first_site_deadline,
            )

    async def _consume_live_readings(
        self,
        ws: aiohttp.ClientWebSocketResponse,
        buffer: bytearray,
        topic_field: bytes,
        receive: Callable[[LiveStatusObservation], None],
        *,
        first_frame_only: bool,
        charger_read: _ChargerMqttRead | None = None,
        first_site_deadline: float | None = None,
        skip_site: Callable[[], bool] | None = None,
    ) -> None:
        received_site = False
        loop = asyncio.get_running_loop()
        next_ping = loop.time() + _LIVE_STATUS_KEEPALIVE_S
        while True:
            if first_site_deadline is not None and loop.time() >= first_site_deadline:
                raise TimeoutError(
                    "Combined Live Status did not receive a complete site frame"
                )
            if loop.time() >= next_ping:
                await ws.send_bytes(self._mqtt_pingreq_packet())
                next_ping = loop.time() + _LIVE_STATUS_KEEPALIVE_S
            for header, payload in self._mqtt_packets(buffer):
                # Only fresh, unretained QoS 0 publishes on the subscribed topic.
                if header == 0x90 and charger_read is not None and charger_read.pending:
                    charger_read.acknowledge(payload)
                elif header == 0x30 and payload.startswith(topic_field):
                    if skip_site is not None and skip_site():
                        continue
                    if not (first_frame_only and received_site):
                        frame = self._decode_live_status_frame(
                            payload[len(topic_field) :]
                        )
                        receive(frame)
                        received_site |= isinstance(frame, LiveStatusFrame)
                        if received_site:
                            first_site_deadline = None
                elif (
                    header == 0x30
                    and charger_read is not None
                    and charger_read.accepted
                ):
                    charger_read.receive(payload, first_frame_only=first_frame_only)
                if (
                    first_frame_only
                    and received_site
                    and (
                        charger_read is None
                        or not (charger_read.pending or charger_read.outstanding)
                    )
                ):
                    return
            try:
                message_type = await self._receive_mqtt_message(
                    ws,
                    buffer,
                    self._mqtt_remaining_timeout(
                        min(next_ping, first_site_deadline)
                        if first_site_deadline is not None
                        else next_ping
                    ),
                    max_packet_size=_LIVE_STATUS_MAX_PACKET,
                )
            except TimeoutError:
                continue
            if message_type == aiohttp.WSMsgType.ERROR:
                raise aiohttp.ClientConnectionError("Live Status MQTT WebSocket error")
            if (
                message_type in _MQTT_TERMINAL_MESSAGES
                or message_type == aiohttp.WSMsgType.CLOSING
            ):
                return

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
        max_packet_size: int | None = None,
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
                        **(
                            {"max_msg_size": max_packet_size} if max_packet_size else {}
                        ),
                        timeout=(
                            self._mqtt_remaining_timeout(deadline)
                            if close_timeout is None
                            else aiohttp.ClientWSTimeout(ws_close=close_timeout)
                        ),
                    )
                )
                await ws.send_bytes(self._mqtt_connect_packet(client_id, username))
                packet_type, connack_payload = await self._wait_for_mqtt_packet(
                    ws,
                    {0x20},
                    deadline=deadline,
                    buffer=buffer,
                    max_packet_size=max_packet_size,
                )
                self._validate_mqtt_connack(connack_payload, packet_type=packet_type)
                await ws.send_bytes(self._mqtt_subscribe_packet(topic))
                packet_type, suback_payload = await self._wait_for_mqtt_packet(
                    ws,
                    {0x90},
                    deadline=deadline,
                    buffer=buffer,
                    max_packet_size=max_packet_size,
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
                message_type = await self._receive_mqtt_message(
                    ws, buffer, min(deadline, next_ping) - now
                )
            except asyncio.TimeoutError:
                next_ping = loop.time()
                continue
            if message_type in _MQTT_TERMINAL_MESSAGES:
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
        max_packet_size: int | None = None,
    ) -> tuple[int, bytes]:
        if buffer is None:
            buffer = bytearray()
        while True:
            for packet_type, payload in cls._mqtt_packets(buffer):
                if packet_type & 0xF0 in packet_prefixes:
                    return packet_type, payload
            message_type = await cls._receive_mqtt_message(
                ws,
                buffer,
                cls._mqtt_remaining_timeout(deadline),
                max_packet_size=max_packet_size,
            )
            if message_type in _MQTT_TERMINAL_MESSAGES:
                raise aiohttp.ClientConnectionError("MQTT WebSocket closed")

    @staticmethod
    async def _receive_mqtt_message(
        ws: aiohttp.ClientWebSocketResponse,
        buffer: bytearray,
        timeout: float,
        *,
        max_packet_size: int | None = None,
    ) -> aiohttp.WSMsgType:
        msg = await ws.receive(timeout=timeout)
        if msg.type == aiohttp.WSMsgType.BINARY:
            buffer.extend(msg.data)
            if max_packet_size is not None and len(buffer) > max_packet_size:
                raise aiohttp.ClientConnectionError("MQTT packet too large")
        return msg.type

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
        try:
            return next(
                (
                    value
                    for number, wire, value in cls._protobuf_fields(data)
                    if (number, wire) == (field_number, wire_type)
                ),
                None,
            )
        except ValueError:
            return None

    @classmethod
    def _protobuf_fields(cls, data: bytes) -> Iterable[tuple[int, int, int | bytes]]:
        offset = 0
        field_value: int | bytes
        while offset < len(data):
            key_result = cls._protobuf_varint(data, offset)
            if key_result is None:
                raise ValueError("Invalid protobuf key")
            key, offset = key_result
            current_field = key >> 3
            current_wire = key & 0x07
            if current_field == 0:
                raise ValueError("Invalid protobuf field number")

            if current_wire == 0:
                value_result = cls._protobuf_varint(data, offset)
                if value_result is None:
                    raise ValueError("Invalid protobuf value")
                field_value, offset = value_result
            elif current_wire == 1:
                end = offset + 8
                if end > len(data):
                    raise ValueError("Incomplete protobuf fixed64")
                field_value = data[offset:end]
                offset = end
            elif current_wire == 2:
                length_result = cls._protobuf_varint(data, offset)
                if length_result is None:
                    raise ValueError("Invalid protobuf length")
                length, offset = length_result
                end = offset + length
                if end > len(data):
                    raise ValueError("Incomplete protobuf bytes")
                field_value = data[offset:end]
                offset = end
            elif current_wire == 5:
                end = offset + 4
                if end > len(data):
                    raise ValueError("Incomplete protobuf fixed32")
                field_value = data[offset:end]
                offset = end
            else:
                raise ValueError("Unsupported protobuf wire type")

            yield current_field, current_wire, field_value

    @classmethod
    def _live_status_fields(
        cls, data: bytes, wanted: dict[int, int]
    ) -> dict[int, int | bytes]:
        values: dict[int, int | bytes] = {}
        for number, wire, value in cls._protobuf_fields(data):
            if number >= 1 << 29 or (isinstance(value, int) and value >= 1 << 64):
                raise ValueError("Oversized Live Status protobuf field or value")
            if number not in wanted:
                continue
            if number in values or wire != wanted[number]:
                raise ValueError("Unexpected Live Status field")
            values[number] = value
        return values

    def _decode_live_status_frame(self, payload: bytes) -> LiveStatusObservation:
        """Decode one frame or return safe evidence of its rejected structure."""
        received_at = datetime.now(timezone.utc)
        try:
            meters = cast(
                bytes | None, self._live_status_fields(payload, {3: 2}).get(3)
            )
            if meters is None:
                return LiveStatusFrameRejection(received_at, ("meters",))
            groups = {1: "solar_w", 2: "battery_w", 3: "grid_w", 4: "home_w"}
            wanted = {
                group: 2
                for group, field in groups.items()
                if field in self.live_power_fields
            }
            wanted[5] = 0
            if "battery_w" in self.live_power_fields:
                wanted[6] = 0
            fields = self._live_status_fields(meters, wanted)
            relay = _LIVE_STATUS_GRID_RELAY_ENUM.get(cast(int, fields.get(5, -1)))
            # Enphase declares both SoC and aggregate watts as implicit-presence
            # proto3 scalars. A present meter can omit its zero watts value.
            charge = cast(int, fields.get(6, 0))
            if charge > 100:
                return LiveStatusFrameRejection(received_at)
            missing = []
            powers: dict[str, float] = {}
            for group, field in groups.items():
                if field not in self.live_power_fields:
                    continue
                group_bytes = cast(bytes | None, fields.get(group))
                if group_bytes is None:
                    missing.append(f"meters.{group}")
                    continue
                raw = cast(int, self._live_status_fields(group_bytes, {1: 0}).get(1, 0))
                signed = raw - (1 << 64) if raw >= 1 << 63 else raw
                watts = signed / 1000
                if abs(watts) >= EXTREME_SITE_POWER_W or (
                    group in {1, 4} and watts < 0
                ):
                    return LiveStatusFrameRejection(received_at)
                powers[field] = watts
            if missing:
                return LiveStatusFrameRejection(received_at, tuple(missing))
        except ValueError:
            return LiveStatusFrameRejection(received_at)
        return LiveStatusFrame(
            powers["solar_w"],
            powers.get("home_w"),
            powers.get("grid_w"),
            powers.get("battery_w"),
            charge if "battery_w" in powers else None,
            received_at,
            relay,
            self._decode_live_status_power_match(payload),
            gateway_battery_mode=self._optional_live_enum(
                payload, 4, _GATEWAY_BATTERY_MODES
            ),
            generator_relay_status=self._optional_live_enum(
                meters, 8, _GENERATOR_RELAY_STATES
            ),
        )

    @classmethod
    def _optional_live_enum(
        cls, message: bytes, field_number: int, states: dict[int, str]
    ) -> str | None:
        # Missing mode is ambiguous on older gateways. Only explicit zero
        # establishes Full Backup. Ignore conflicting or mistyped optional data.
        try:
            fields = cls._live_status_fields(message, {field_number: 0})
        except ValueError:
            return None
        return states.get(cast(int, fields.get(field_number, -1)))

    @classmethod
    def _decode_live_status_power_match(
        cls, payload: bytes
    ) -> LiveStatusPowerMatch | None:
        # DataMsg.power_match_status is optional independently of the meter fields.
        data = cls._protobuf_field(payload, 9, 2)
        if not isinstance(data, bytes):
            return None
        try:
            fields = cls._live_status_fields(data, {1: 0, 2: 0, 3: 0, 4: 0})
        except ValueError:
            return None
        enabled = cast(int, fields.get(1, 0))
        total = cast(int, fields.get(2, 0))
        active = cast(int, fields.get(3, 0))
        if (
            fields.get(4) != 1
            or enabled not in (0, 1)
            or not 0 <= active <= total < 2**32
        ):
            return None
        return LiveStatusPowerMatch(bool(enabled), active, total)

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
