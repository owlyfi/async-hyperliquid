"""Transport failure phases, error bodies and the wire hook."""

import logging
from typing import cast

from aiohttp import ClientConnectorError, ClientSession, ConnectionTimeoutError, web
import pytest

from async_hyperliquid import AsyncHyperliquid
from async_hyperliquid._internal.http import _HttpTransport
from async_hyperliquid.errors import (
    HttpError,
    IndeterminateActionError,
    ProtocolError,
    TransportPhase,
)
from async_hyperliquid.types import (
    CancelOrder,
    JsonObject,
    JsonValue,
    WireEvent,
    WireRequest,
    WireResponse,
)
from tests.unit.test_transport import StubResponse, StubSession, serve
from tests.unit.write_wire import (
    ADDRESS,
    SIGNING_KEY,
    FakeVenue,
    build_client,
    closed_local_url,
)
from tests.unit.write_wire import serve as serve_venue


class NoSerializeSession(StubSession):
    """A session that fails if the transport serializes a payload itself."""

    @property
    def json_serialize(self) -> object:
        """Fail: only the wire hook may serialize a payload in the transport."""
        raise AssertionError("payload serialized without a wire hook")


async def test_unset_hook_costs_no_serialization_or_body_read() -> None:
    """Without a hook the transport neither serializes nor reads the body."""
    response = StubResponse({"ok": True})  # has no read(): a read would fail
    session = NoSerializeSession(response)
    transport = _HttpTransport(session=cast(ClientSession, session))

    await transport.open()
    result = await transport.post_json("https://example.test/info", {"a": 1})
    await transport.close()

    assert transport.wire_hook is None
    assert result == {"ok": True}
    assert response.json_calls == 1


async def test_hook_receives_the_exact_bytes_sent_and_received() -> None:
    """Request events equal the bytes the server read; responses are raw."""
    received: list[bytes] = []

    async def handler(request: web.Request) -> web.Response:
        received.append(await request.read())
        return web.Response(body=b'{"ok":  true}', content_type="application/json")

    events: list[WireEvent] = []
    payload: JsonObject = {"type": "allMids", "nested": {"é": [1, 2.5, None]}}
    async with serve(handler) as server:
        url = str(server.make_url("/info"))
        async with _HttpTransport() as transport:
            transport.wire_hook = events.append
            result = await transport.post_json(url, payload)

    assert result == {"ok": True}
    assert events == [
        WireRequest(url, received[0]),
        WireResponse(url, 200, b'{"ok":  true}'),
    ]


async def test_hook_sees_error_responses_and_the_error_keeps_the_body() -> None:
    """A 4xx is reported to the hook and still raises the same HttpError."""

    async def handler(request: web.Request) -> web.Response:
        return web.Response(status=429, text="slow down")

    events: list[WireEvent] = []
    async with serve(handler) as server:
        url = str(server.make_url("/exchange"))
        async with _HttpTransport() as transport:
            transport.wire_hook = events.append
            with pytest.raises(HttpError) as caught:
                await transport.post_json(url, {"type": "noop"})

    assert events[1] == WireResponse(url, 429, b"slow down")
    assert caught.value.status == 429
    assert caught.value.phase is TransportPhase.REJECTED
    assert caught.value.body == b"slow down"
    assert str(caught.value) == "HTTP request failed with status 429"


async def test_a_raising_hook_does_not_change_the_outcome(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Hook failures are logged and dropped; the request still completes."""

    async def handler(request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    def broken(event: WireEvent) -> None:
        raise RuntimeError("hook failure")

    async with serve(handler) as server:
        async with _HttpTransport() as transport:
            transport.wire_hook = broken
            result = await transport.post_json(str(server.make_url("/info")), {})

    assert result == {"ok": True}
    assert "wire hook raised" in caplog.text


async def test_client_hook_records_signed_requests_and_is_shared_with_info() -> None:
    """The root client's hook sees Info reads and the signed Exchange post."""
    venue = FakeVenue()
    events: list[WireEvent] = []
    async with serve_venue(venue) as server:
        async with build_client(server) as client:
            client.wire_hook = events.append
            assert client.info.wire_hook is client.wire_hook
            await client.cancel_orders((CancelOrder("BTC", 1),))
            client.wire_hook = None
            await client.cancel_orders((CancelOrder("BTC", 2),))

    requests = [event for event in events if isinstance(event, WireRequest)]
    responses = [event for event in events if isinstance(event, WireResponse)]
    assert len(requests) == len(responses) == 4  # 3 metadata reads + 1 cancel
    exchange = [r for r in requests if r.url.endswith("/exchange")]
    assert [r.body.decode() for r in exchange] == [venue.requests[3].body]
    assert len(venue.requests) == 5
    assert SIGNING_KEY[2:] not in "".join(r.body.decode() for r in requests)


async def test_refused_connect_is_the_connect_phase() -> None:
    """A refused connection raises HttpError(phase=CONNECT) as before."""
    async with _HttpTransport() as transport:
        with pytest.raises(HttpError) as caught:
            await transport.post_json(closed_local_url(), {"type": "noop"})

    assert type(caught.value) is HttpError
    assert caught.value.status is None
    assert caught.value.phase is TransportPhase.CONNECT
    assert caught.value.body is None
    assert str(caught.value) == "HTTP request failed"
    assert caught.value.__cause__ is None
    assert caught.value.__suppress_context__ is True
    assert isinstance(caught.value.__context__, ClientConnectorError)


async def test_server_error_is_indeterminate_with_body() -> None:
    """A 5xx keeps its status and body and is indeterminate."""

    async def handler(request: web.Request) -> web.Response:
        return web.Response(status=503, text="unavailable")

    async with serve(handler) as server:
        async with _HttpTransport() as transport:
            with pytest.raises(HttpError) as caught:
                await transport.post_json(str(server.make_url("/x")), {})

    assert caught.value.phase is TransportPhase.INDETERMINATE
    assert (caught.value.status, caught.value.body) == (503, b"unavailable")
    assert caught.value.__context__ is None


async def test_invalid_json_keeps_status_and_raw_body() -> None:
    """An undecodable 2xx raises the same ProtocolError, now with the body."""

    async def handler(request: web.Request) -> web.Response:
        return web.Response(text="<html>")

    async with serve(handler) as server:
        async with _HttpTransport() as transport:
            with pytest.raises(ProtocolError) as caught:
                await transport.post_json(str(server.make_url("/x")), {})

    assert str(caught.value) == "response is not valid JSON"
    assert (caught.value.status, caught.value.body) == (200, b"<html>")
    assert caught.value.__cause__ is None


def test_protocol_error_keeps_its_plain_constructor() -> None:
    """Existing ProtocolError(message) calls are unchanged."""
    error = ProtocolError("exchange response must be an object")

    assert error.args == ("exchange response must be an object",)
    assert (error.status, error.body) == (None, None)


class _RaisingTransport:
    def __init__(self, error: BaseException) -> None:
        self.error = error

    async def post_json(self, url: str, payload: JsonObject) -> JsonValue:
        raise self.error


@pytest.mark.parametrize(
    ("error", "phase"),
    [
        (ConnectionTimeoutError(), TransportPhase.CONNECT),
        (TimeoutError(), TransportPhase.INDETERMINATE),
        (HttpError(), TransportPhase.INDETERMINATE),
        (HttpError(phase=TransportPhase.CONNECT), TransportPhase.CONNECT),
        (ProtocolError("bad shape"), TransportPhase.INDETERMINATE),
    ],
)
async def test_signed_actions_map_each_failure_to_a_phase(
    error: Exception, phase: TransportPhase
) -> None:
    """IndeterminateActionError.phase follows the wrapped failure."""
    client = AsyncHyperliquid(ADDRESS, SIGNING_KEY)
    client.exchange._transport = cast(_HttpTransport, _RaisingTransport(error))

    with pytest.raises(IndeterminateActionError) as caught:
        await client.exchange.noop(5)

    assert type(caught.value) is IndeterminateActionError
    assert caught.value.phase is phase
    assert caught.value.__context__ is error
    assert caught.value.__cause__ is None


def test_indeterminate_action_error_defaults_are_unchanged() -> None:
    """Constructing it the v1.3.0 way still works and means indeterminate."""
    error = IndeterminateActionError("order", 7)

    assert str(error) == "signed action outcome is indeterminate: type=order nonce=7"
    assert (error.action_type, error.nonce) == ("order", 7)
    assert error.phase is TransportPhase.INDETERMINATE
    assert (error.status, error.body) == (None, None)


def test_http_error_keeps_its_v1_3_0_constructor() -> None:
    """HttpError() and HttpError(status) render the same messages."""
    assert str(HttpError()) == "HTTP request failed"
    assert str(HttpError(418)) == "HTTP request failed with status 418"
    assert HttpError(418).phase is None


@pytest.fixture(autouse=True)
def _quiet_aiohttp(caplog: pytest.LogCaptureFixture) -> None:
    """Capture the transport logger at WARNING for hook assertions."""
    caplog.set_level(logging.WARNING, logger="async_hyperliquid._internal.http")
