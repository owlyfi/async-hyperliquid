"""Transport failure phases, error bodies and the wire hook."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
import logging
from time import monotonic
from typing import cast

from aiohttp import (
    ClientConnectorDNSError,
    ClientConnectorError,
    ClientConnectorSSLError,
    ClientSession,
    ClientTimeout,
    ConnectionTimeoutError,
    web,
)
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
    DNS_FAIL_HOST,
    SIGNING_KEY,
    SLOW_CONNECT_HOST,
    FakeVenue,
    build_client,
    closed_local_url,
    use_fault_resolver,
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
    def __init__(self, error: BaseException, *, owns_session: bool = True) -> None:
        self.error = error
        self.owns_session = owns_session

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


async def test_connect_timeout_on_a_borrowed_session_is_indeterminate() -> None:
    """With a caller's session, a retrying middleware could have written."""
    client = AsyncHyperliquid(ADDRESS, SIGNING_KEY)
    error = ConnectionTimeoutError()
    client.exchange._transport = cast(
        _HttpTransport, _RaisingTransport(error, owns_session=False)
    )

    with pytest.raises(IndeterminateActionError) as caught:
        await client.exchange.noop(5)

    assert caught.value.phase is TransportPhase.INDETERMINATE
    assert caught.value.__context__ is error


# Real transport against local sockets.

RawHandler = Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]


async def _read_request(reader: asyncio.StreamReader) -> bytes:
    head = await reader.readuntil(b"\r\n\r\n")
    length = 0
    for line in head.split(b"\r\n"):
        if line.lower().startswith(b"content-length:"):
            length = int(line.split(b":", 1)[1])
    return head + await reader.readexactly(length)


@asynccontextmanager
async def raw_server(handler: RawHandler) -> AsyncIterator[str]:
    """Serve ``handler`` on a local port; yield its exchange URL."""
    tasks: set[asyncio.Task[None]] = set()

    async def track(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        tasks.add(cast("asyncio.Task[None]", task))
        try:
            await handler(reader, writer)
        finally:
            writer.close()

    server = await asyncio.start_server(track, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}/exchange"
    finally:
        for task in tasks:
            task.cancel()
        server.close()
        await server.wait_closed()


HEADERS_429 = (
    b"HTTP/1.1 429 Too Many Requests\r\n"
    b"Content-Type: text/plain\r\nContent-Length: 100\r\n\r\nshort"
)


async def _slow_body(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    await _read_request(reader)
    writer.write(HEADERS_429)
    await writer.drain()
    await asyncio.sleep(3)
    writer.write(b"x" * 95)


async def _truncated_body(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    await _read_request(reader)
    writer.write(HEADERS_429)
    await writer.drain()
    await asyncio.sleep(1)
    writer.close()


async def _post_outcome(
    url: str, hook: Callable[[WireEvent], None] | None
) -> tuple[type[BaseException], int | None, TransportPhase | None, bytes | None, float]:
    timeout = ClientTimeout(total=5, sock_read=2)
    async with _HttpTransport(timeout=timeout) as transport:
        transport.wire_hook = hook
        started = monotonic()
        try:
            await transport.post_json(url, {"type": "noop"})
        except HttpError as error:
            return (
                type(error),
                error.status,
                error.phase,
                error.body,
                monotonic() - started,
            )
    raise AssertionError("expected HttpError")


@pytest.mark.parametrize("handler", [_slow_body, _truncated_body])
async def test_a_hook_does_not_change_a_non_2xx_outcome_or_its_timing(
    handler: RawHandler,
) -> None:
    """Slow or truncated 429 bodies fail the same way, as fast, with a hook."""
    events: list[WireEvent] = []
    async with raw_server(handler) as url:
        without = await _post_outcome(url, None)
        with_hook = await _post_outcome(url, events.append)

    expected = (HttpError, 429, TransportPhase.REJECTED, b"short")
    assert without[:4] == expected
    assert with_hook[:4] == expected
    assert without[4] < 0.5 and with_hook[4] < 0.5
    assert events[1] == WireResponse(url, 429, b"short")


async def test_error_body_and_hook_body_are_capped_at_64_kib() -> None:
    """A large error body is attached only up to 64 KiB."""

    async def big(request: web.Request) -> web.Response:
        return web.Response(status=400, body=b"e" * (200 * 1024))

    events: list[WireEvent] = []
    async with serve(big) as server:
        async with _HttpTransport() as transport:
            transport.wire_hook = events.append
            with pytest.raises(HttpError) as caught:
                await transport.post_json(str(server.make_url("/x")), {})

    assert caught.value.body is not None
    assert 0 < len(caught.value.body) <= 64 * 1024
    response = events[1]
    assert isinstance(response, WireResponse)
    assert response.body == caught.value.body


def test_async_hooks_are_rejected() -> None:
    """An async hook would silently record nothing, so it is refused."""

    async def async_hook(event: WireEvent) -> None:
        return None

    class AsyncCallable:
        async def __call__(self, event: WireEvent) -> None:
            return None

    transport = _HttpTransport()
    for hook in (async_hook, AsyncCallable()):
        with pytest.raises(TypeError, match="async"):
            transport.wire_hook = hook  # type: ignore[assignment]
    with pytest.raises(TypeError, match="callable"):
        transport.wire_hook = 42  # type: ignore[assignment]
    assert transport.wire_hook is None


async def test_a_hook_raising_base_exception_propagates() -> None:
    """Only Exception subclasses are swallowed; BaseException propagates."""

    class Stop(BaseException):
        pass

    def stopping(event: WireEvent) -> None:
        raise Stop

    async def handler(request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    async with serve(handler) as server:
        async with _HttpTransport() as transport:
            transport.wire_hook = stopping
            with pytest.raises(Stop):
                await transport.post_json(str(server.make_url("/info")), {})


@asynccontextmanager
async def owned_fault_transport() -> AsyncIterator[_HttpTransport]:
    """A transport that creates its own session with the fault resolver."""
    restore = use_fault_resolver()
    try:
        transport = _HttpTransport(timeout=ClientTimeout(total=3, connect=0.3))
        async with transport:
            assert transport.owns_session
            yield transport
    finally:
        restore()


async def test_real_connect_timeout_is_a_bare_timeout_error() -> None:
    """A stalled connect raises aiohttp's ConnectionTimeoutError unchanged."""
    async with owned_fault_transport() as transport:
        with pytest.raises(ConnectionTimeoutError):
            await transport.post_json(f"http://{SLOW_CONNECT_HOST}/x", {})


async def test_real_dns_failure_is_the_connect_phase() -> None:
    """A failed lookup is CONNECT on an owned session."""
    async with owned_fault_transport() as transport:
        with pytest.raises(HttpError) as caught:
            await transport.post_json(f"http://{DNS_FAIL_HOST}/x", {})

    assert caught.value.phase is TransportPhase.CONNECT
    assert isinstance(caught.value.__context__, ClientConnectorDNSError)


async def test_real_tls_failure_is_the_connect_phase() -> None:
    """A failed TLS handshake is CONNECT and reaches no handler."""
    seen: list[str] = []

    async def handler(request: web.Request) -> web.Response:
        seen.append(request.path)
        return web.json_response({})

    async with serve(handler) as server:
        url = str(server.make_url("/x")).replace("http:", "https:")
        async with _HttpTransport() as transport:
            with pytest.raises(HttpError) as caught:
                await transport.post_json(url, {})

    assert caught.value.phase is TransportPhase.CONNECT
    assert isinstance(caught.value.__context__, ClientConnectorSSLError)
    assert seen == []


async def test_real_redirect_is_indeterminate_and_not_followed() -> None:
    """A 3xx is reported with its status; the payload is not re-sent."""
    seen: list[str] = []

    async def handler(request: web.Request) -> web.Response:
        seen.append(request.path)
        return web.Response(status=307, headers={"Location": "/other"})

    async with serve(handler) as server:
        async with _HttpTransport() as transport:
            with pytest.raises(HttpError) as caught:
                await transport.post_json(str(server.make_url("/x")), {})

    assert (caught.value.status, caught.value.phase) == (
        307,
        TransportPhase.INDETERMINATE,
    )
    assert seen == ["/x"]


async def test_real_dropped_keep_alive_after_write_is_indeterminate() -> None:
    """A reused connection dropped after the request was read is not CONNECT."""
    seen: list[bytes] = []

    async def handler(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        seen.append(await _read_request(reader))
        body = b'{"ok": true}'
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
            b"Content-Length: %d\r\n\r\n%s" % (len(body), body)
        )
        await writer.drain()
        seen.append(await _read_request(reader))
        # Drop the reused connection without answering the second request.

    async with raw_server(handler) as url:
        async with _HttpTransport() as transport:
            assert await transport.post_json(url, {"n": 1}) == {"ok": True}
            with pytest.raises(HttpError) as caught:
                await transport.post_json(url, {"n": 2})

    assert len(seen) == 2 and seen[1].endswith(b'{"n": 2}')
    assert caught.value.phase is TransportPhase.INDETERMINATE
    assert caught.value.status is None


async def test_refused_connect_on_a_borrowed_session_is_indeterminate() -> None:
    """With a caller-supplied session, a refused connect is not CONNECT."""
    async with ClientSession() as session:
        async with _HttpTransport(session=session) as transport:
            assert not transport.owns_session
            with pytest.raises(HttpError) as caught:
                await transport.post_json(closed_local_url(), {})

    assert caught.value.phase is TransportPhase.INDETERMINATE
    assert isinstance(caught.value.__context__, ClientConnectorError)
