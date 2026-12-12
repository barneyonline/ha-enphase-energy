"""Shared Enphase API request and response test doubles."""

from __future__ import annotations

import base64
import inspect
import json
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
from yarl import URL

from custom_components.enphase_ev import api


class EnphaseChargingClient:
    """Record the authorised start and stop requests of a charger entity."""

    def __init__(self, *, start_status="ok"):
        self.start_status = start_status
        self.start_calls = []
        self.stop_calls = []

    async def start_charging(
        self,
        serial,
        amps,
        connector_id=1,
        *,
        include_level,
        strict_preference,
        on_dispatch,
    ):
        on_dispatch(include_level is not False)
        self.start_calls.append((serial, amps, connector_id))
        return {"status": self.start_status}

    async def stop_charging(self, serial, *, on_dispatch):
        on_dispatch()
        self.stop_calls.append(serial)
        return {"status": "ok"}

    async def start_live_stream(self):
        return {"status": "accepted", "duration_s": 900}


class RequestMock(AsyncMock):
    """Capture resolved request policies like the real transport boundary."""

    async def _execute_mock_call(self, *args, **kwargs):
        headers = kwargs.get("headers")
        if callable(headers):
            headers = headers()
            if inspect.isawaitable(headers):
                headers = await headers
            kwargs["headers"] = headers
        if (on_dispatch := kwargs.get("on_dispatch")) is not None:
            on_dispatch()
        return await super()._execute_mock_call(*args, **kwargs)


def make_cre(status: int, message: str = "error") -> aiohttp.ClientResponseError:
    req_info = SimpleNamespace(real_url="https://example.test/path")
    return aiohttp.ClientResponseError(
        request_info=req_info, history=(), status=status, message=message
    )


class ResponseContent:
    """Serve test response bytes through the stream reader interface."""

    def __init__(self, text: str) -> None:
        body = text.encode()
        self._body = BytesIO(body)
        self._size = len(body)

    async def read(self, size: int) -> bytes:
        return self._body.read(size)

    def at_eof(self) -> bool:
        return self._body.tell() == self._size


class FakeResponse:
    def __init__(self, *, status: int, json_body: object, text_body: str = "") -> None:
        self.status = status
        self._json_body = json_body
        self._text_body = text_body
        self.content = ResponseContent(text_body if isinstance(text_body, str) else "")
        self.request_info = SimpleNamespace(real_url="https://example.test/path")
        self.url = URL("https://example.test/path")
        self.history: tuple = ()
        self.reason = "reason"
        self.headers: dict[str, str] = {}
        self.cookies: dict[str, object] = {}

    async def __aenter__(self) -> "FakeResponse":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False

    async def json(self):
        if isinstance(self._json_body, Exception):
            raise self._json_body
        return self._json_body

    async def text(self) -> str:
        if isinstance(self._text_body, Exception):
            raise self._text_body
        return self._text_body


class FakeSession:
    """Session that returns pre-seeded responses."""

    def __init__(self, responses: list[FakeResponse]):
        self._responses = list(responses)
        self.calls: list[tuple[str, str, dict]] = []
        self.cookie_jar = aiohttp.CookieJar()

    def request(self, method: str, url: str, **kwargs):
        if (before_write := kwargs.get("trace_request_ctx")) is not None:
            before_write()
        if not self._responses:
            raise AssertionError("No response prepared")
        resp = self._responses.pop(0)
        self.calls.append((method, url, kwargs))
        return resp


class DefaultSession:
    """Session stub that safely absorbs unexpected request calls."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict]] = []
        self.cookie_jar = SimpleNamespace(filter_cookies=lambda _url: {})

    def request(self, method: str, url: str, **kwargs):
        self.calls.append((method, url, kwargs))
        return FakeResponse(status=200, json_body={}, text_body="")


def make_client(
    session: FakeSession | MagicMock | None = None,
) -> api.EnphaseEVClient:
    session = session or DefaultSession()
    return api.EnphaseEVClient(session, "SITE", "EAUTH", "COOKIE")


def make_token(payload: dict) -> str:
    payload_b64 = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode()
    payload_b64 = payload_b64.rstrip("=")
    return f"header.{payload_b64}.sig"


def login_wall_response() -> FakeResponse:
    return FakeResponse(
        status=200,
        json_body=ValueError("invalid-json"),
        text_body="<html><form action='/login/login'><input type='password'></form></html>",
    )
