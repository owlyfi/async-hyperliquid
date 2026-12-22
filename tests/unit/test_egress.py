"""The ``egress`` option: proxy or source address of the client's own session."""

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from inspect import Parameter, signature
import logging
from pathlib import Path
import socket
import ssl
import traceback

from aiohttp import (
    ClientConnectorCertificateError,
    ClientHttpProxyError,
    ClientProxyConnectionError,
    ClientSession,
    ClientTimeout,
    connector as aiohttp_connector,
    web,
)
from aiohttp.test_utils import TestServer
import pytest
from yarl import URL

from async_hyperliquid import AsyncHyperliquid, InfoClient
from async_hyperliquid._internal import http as http_module
from async_hyperliquid._internal.http import _HttpTransport
from async_hyperliquid.errors import HttpError, IndeterminateActionError, TransportPhase
from async_hyperliquid.types import CancelOrder
from tests.unit.test_transport import serve
from tests.unit.test_transport_phases import _read_request
from tests.unit.write_wire import ADDRESS, SIGNING_KEY, FakeVenue, closed_local_url


PASSWORD = "s3cret-pw"
# "user:s3cret-pw" in base64, as it appears in a Proxy-Authorization header.
BASIC = "dXNlcjpzM2NyZXQtcHc="
TIMEOUT = ClientTimeout(total=3, connect=1, sock_read=0.5)


# A local forward proxy.


@dataclass
class Proxy:
    """A forward proxy that records each request head it receives.

    ``answer`` replaces the reply to a request (or to CONNECT): bytes are sent
    as they are, ``b""`` drops the connection and ``None`` forwards normally.
    """

    answer: bytes | None = None
    stall: bool = False
    tls: ssl.SSLContext | None = None
    port: int = 0
    heads: list[bytes] = field(default_factory=list)

    def url(self, credentials: str = "") -> str:
        """Return the proxy URL, optionally with ``user:password``."""
        scheme = "https" if self.tls else "http"
        return f"{scheme}://{credentials and credentials + '@'}127.0.0.1:{self.port}"

    @property
    def methods(self) -> list[str]:
        """Return the method of each request the proxy read."""
        return [head.split(b" ", 1)[0].decode() for head in self.heads]

    async def handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """Serve one client connection."""
        request = await _read_request(reader)
        self.heads.append(request.split(b"\r\n\r\n", 1)[0])
        if self.stall:
            await asyncio.sleep(30)
        if self.answer is not None:
            writer.write(self.answer)
            await writer.drain()
            return
        method, target, _ = request.split(b"\r\n", 1)[0].decode().split(" ")
        tunnel = method == "CONNECT"
        url = URL(f"//{target}" if tunnel else target)
        up_reader, up_writer = await asyncio.open_connection(url.host, url.port)
        try:
            if tunnel:
                writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            else:
                up_writer.write(request)
            await asyncio.wait(
                [
                    asyncio.create_task(_pipe(reader, up_writer)),
                    asyncio.create_task(_pipe(up_reader, writer)),
                ],
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            up_writer.close()


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except ConnectionError:
        pass


@asynccontextmanager
async def running(proxy: Proxy) -> AsyncIterator[Proxy]:
    """Serve ``proxy`` on a local port."""
    tasks: set[asyncio.Task[None]] = set()

    async def handle(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            await proxy.handle(reader, writer)
        except asyncio.IncompleteReadError:
            pass
        finally:
            writer.close()

    def connected(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.create_task(handle(reader, writer))
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    server = await asyncio.start_server(connected, "127.0.0.1", 0, ssl=proxy.tls)
    proxy.port = server.sockets[0].getsockname()[1]
    try:
        yield proxy
    finally:
        for task in tasks:
            task.cancel()
        server.close()
        await server.wait_closed()


@asynccontextmanager
async def serve_app(
    venue: FakeVenue, *, tls: ssl.SSLContext | None = None
) -> AsyncIterator[str]:
    """Serve ``venue`` over HTTP or HTTPS; yield its base URL."""
    app = web.Application()
    app.router.add_post("/{path:.*}", venue.handle)
    server = TestServer(app, host="127.0.0.1")
    await server.start_server(ssl=tls)
    try:
        yield f"{'https' if tls else 'http'}://127.0.0.1:{server.port}"
    finally:
        await server.close()


def client_for(base_url: str, egress: str) -> AsyncHyperliquid:
    """Build a real client for ``base_url`` that uses ``egress``."""
    return AsyncHyperliquid(
        ADDRESS,
        SIGNING_KEY,
        info_url=f"{base_url}/info",
        exchange_url=f"{base_url}/exchange",
        timeout=TIMEOUT,
        egress=egress,
    )


async def failed_write(base_url: str, egress: str) -> IndeterminateActionError:
    """Send one signed action that must fail; return its error."""
    async with client_for(base_url, egress) as client:
        with pytest.raises(IndeterminateActionError) as caught:
            await client.exchange.noop(5)
    return caught.value


def transport_error(error: IndeterminateActionError) -> HttpError:
    """Return the transport failure behind ``error``."""
    assert isinstance(error.__context__, HttpError)
    return error.__context__


@pytest.fixture(name="tls")
def _tls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ssl.SSLContext:
    """Return a server context for 127.0.0.1 that aiohttp clients trust."""
    server_context, client_context = make_tls_contexts(tmp_path)
    monkeypatch.setattr(aiohttp_connector, "_SSL_CONTEXT_VERIFIED", client_context)
    return server_context


def make_tls_contexts(directory: Path) -> tuple[ssl.SSLContext, ssl.SSLContext]:
    """Create a throwaway certificate for 127.0.0.1 and both TLS contexts."""
    pytest.importorskip("cryptography")
    from datetime import UTC, datetime, timedelta
    from ipaddress import ip_address

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "local test")])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ip_address("127.0.0.1"))]),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    pem = directory / "local.pem"
    pem.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        + certificate.public_bytes(serialization.Encoding.PEM)
    )
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(pem)
    client_context = ssl.create_default_context(cafile=str(pem))
    return server_context, client_context


# Argument handling.


@pytest.mark.parametrize("client", [AsyncHyperliquid, InfoClient])
def test_egress_is_an_optional_keyword(client: type) -> None:
    """Both session-creating clients take the same keyword-only argument."""
    parameter = signature(client).parameters["egress"]

    assert parameter.kind is Parameter.KEYWORD_ONLY
    assert parameter.default is None


@pytest.mark.parametrize(
    "value",
    [
        "http://127.0.0.1:8080",
        "HTTP://proxy.test:8080/",
        "https://proxy.test",
        "http://[::1]:8080",
        f"http://user:{PASSWORD}@proxy.test:8080",
        "http://user:p%40ss%2F%23%3F@proxy.test:8080",
        "127.0.0.1",
        "::1",
        "2001:db8::1",
    ],
)
def test_valid_egress_values_are_accepted(value: str) -> None:
    """Accepted values create no session before open()."""
    assert InfoClient(egress=value)._transport._session is None
    assert AsyncHyperliquid(ADDRESS, SIGNING_KEY, egress=value)


@pytest.mark.parametrize(
    "value",
    [
        "",
        " ",
        "localhost",
        "proxy.test:8080",
        "127.0.0.1:8080",
        "127.0.0.1/32",
        " 127.0.0.1",
        "[::1]",
        "fe80::1%lo0",
        "256.0.0.1",
        f"user:{PASSWORD}@proxy.test:8080",
        f"http:user:{PASSWORD}@proxy.test:8080",
        f"://user:{PASSWORD}@proxy.test:8080",
        f"socks5://user:{PASSWORD}@proxy.test:1080",
        f"http://user:{PASSWORD}@",
        f"http://user:{PASSWORD}@:8080",
        f"http://user:{PASSWORD}@proxy.test:port",
        f"http://user:{PASSWORD}@proxy.test:0",
        f"http://user:{PASSWORD}@proxy.test:65536",
        f"http://user:{PASSWORD}@[::1",
        f"http://user:{PASSWORD}@proxy.test:8080/path",
        f"http://user:{PASSWORD}@proxy.test:8080?a=b",
        f"http://user:{PASSWORD}@proxy.test:8080#part",
        f"http://user:{PASSWORD}@proxy test:8080",
        f"http://user:{PASSWORD}@proxy.test:8080\n",
        f"http://us%3Aer:{PASSWORD}@proxy.test:8080",
        f"http://user:{PASSWORD}\u5bc6@proxy.test:8080",
        # An unescaped "/", "?" or "#" here makes "user" the host, port 12.
        "http://user:12/rest@proxy.test:8080",
        "http://user:12?rest@proxy.test:8080",
        "http://user:12#rest@proxy.test:8080",
        123,
        b"127.0.0.1",
    ],
)
def test_invalid_egress_is_a_value_error_without_the_value(value: str) -> None:
    """The error is fixed text with no chained error that could repeat it."""
    makers: tuple[Callable[[], object], ...] = (
        lambda: InfoClient(egress=value),
        lambda: AsyncHyperliquid(ADDRESS, SIGNING_KEY, egress=value),
    )
    for make in makers:
        with pytest.raises(ValueError) as caught:
            make()
        assert type(caught.value) is ValueError
        assert caught.value.args == (
            "egress must be an http:// or https:// proxy URL "
            "or a local source IP address",
        )
        assert caught.value.__context__ is None
        assert caught.value.__cause__ is None


async def test_session_and_egress_are_mutually_exclusive() -> None:
    """A caller's session already has its own route."""
    async with ClientSession() as session:
        with pytest.raises(ValueError, match="session and egress"):
            InfoClient(session=session, egress="127.0.0.1")
        with pytest.raises(ValueError, match="session and egress"):
            AsyncHyperliquid(ADDRESS, SIGNING_KEY, session=session, egress="127.0.0.1")


async def test_no_egress_still_creates_a_plain_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without egress the session is created with no arguments, as before."""
    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    class RecordingSession(ClientSession):
        def __init__(self, *args: object, **kwargs: object) -> None:
            calls.append((args, kwargs))
            super().__init__()

    monkeypatch.setattr(http_module, "ClientSession", RecordingSession)
    async with InfoClient(), InfoClient(egress=None):
        pass

    assert calls == [((), {}), ((), {})]


# Proxy.


async def test_every_request_goes_through_the_proxy() -> None:
    """Info reads and the signed write use the proxy, one request each."""
    venue = FakeVenue()
    async with running(Proxy()) as proxy, serve_app(venue) as base_url:
        async with client_for(base_url, proxy.url(f"user:{PASSWORD}")) as client:
            result = await client.cancel_orders((CancelOrder("BTC", 1),))
            await client.info.all_mids()

    assert result["status"] == "ok"
    paths = [request.path for request in venue.requests]
    assert paths.count("/exchange") == 1
    # Keep-alive requests after the first on a connection are piped through,
    # so the proxy is seen by its absolute-form request line.
    assert proxy.heads
    for head in proxy.heads:
        assert head.startswith(f"POST {base_url}/".encode())
        assert f"Proxy-Authorization: Basic {BASIC}".encode() in head


@pytest.mark.parametrize("proxy_tls", [False, True])
async def test_https_requests_use_a_connect_tunnel(
    tls: ssl.SSLContext, proxy_tls: bool
) -> None:
    """The proxy sees CONNECT only; the venue gets the write exactly once."""
    venue = FakeVenue()
    proxy = Proxy(tls=tls if proxy_tls else None)
    async with running(proxy), serve_app(venue, tls=tls) as base_url:
        async with client_for(base_url, proxy.url(f"user:{PASSWORD}")) as client:
            assert (await client.exchange.noop(5))["status"] == "ok"

    assert proxy.methods == ["CONNECT"]
    assert f"Proxy-Authorization: Basic {BASIC}".encode() in proxy.heads[0]
    assert [request.path for request in venue.requests] == ["/exchange"]
    assert PASSWORD not in venue.requests[0].body


async def test_an_https_proxy_url_is_reached_over_tls(tls: ssl.SSLContext) -> None:
    """An https:// proxy gets the request inside TLS."""
    venue = FakeVenue()  # stands in for the proxy: it answers any POST
    async with serve_app(venue, tls=tls) as proxy_url:
        async with client_for("http://venue.invalid", proxy_url) as client:
            assert (await client.exchange.noop(5))["status"] == "ok"

    assert [request.path for request in venue.requests] == ["/exchange"]


@pytest.mark.parametrize("scheme", ["http", "https"])
async def test_a_refused_proxy_connection_is_the_connect_phase(scheme: str) -> None:
    """Nothing was written when the proxy itself cannot be reached."""
    proxy_url = closed_local_url().removesuffix("/exchange")
    error = await failed_write(f"{scheme}://venue.invalid", proxy_url)

    assert (error.phase, error.status, error.body) == (
        TransportPhase.CONNECT,
        None,
        None,
    )
    cause = transport_error(error).__context__
    assert isinstance(cause, ClientProxyConnectionError)


@pytest.mark.parametrize("status", [b"407 Auth", b"403 No", b"502 Bad", b"302 Found"])
async def test_a_refused_tunnel_is_the_connect_phase(status: bytes) -> None:
    """The proxy declined CONNECT, so the signed request was never written."""
    answer = b"HTTP/1.1 " + status + b"\r\nLocation: /x\r\nContent-Length: 0\r\n\r\n"
    async with running(Proxy(answer=answer)) as proxy:
        error = await failed_write("https://venue.invalid", proxy.url())

    assert (error.phase, error.status) == (TransportPhase.CONNECT, None)
    assert isinstance(transport_error(error).__context__, ClientHttpProxyError)
    assert proxy.methods == ["CONNECT"]


async def test_a_tls_failure_inside_the_tunnel_is_the_connect_phase(
    tmp_path: Path,
) -> None:
    """The venue's certificate is rejected before the request is written."""
    untrusted, _ = make_tls_contexts(tmp_path)
    venue = FakeVenue()
    async with running(Proxy()) as proxy, serve_app(venue, tls=untrusted) as base_url:
        error = await failed_write(base_url, proxy.url())

    assert error.phase is TransportPhase.CONNECT
    cause = transport_error(error).__context__
    assert isinstance(cause, ClientConnectorCertificateError)
    assert venue.requests == []


async def test_a_proxy_that_never_opens_the_tunnel_is_a_connect_timeout() -> None:
    """The connect budget covers the tunnel, before the request is written."""
    async with running(Proxy(stall=True)) as proxy:
        error = await failed_write("https://venue.invalid", proxy.url())

    assert error.phase is TransportPhase.CONNECT
    assert isinstance(error.__context__, TimeoutError)
    assert proxy.methods == ["CONNECT"]


async def test_a_tunnel_dropped_without_an_answer_stays_indeterminate() -> None:
    """aiohttp reports it like a drop after the write, so it is not CONNECT."""
    async with running(Proxy(answer=b"")) as proxy:
        error = await failed_write("https://venue.invalid", proxy.url())

    assert error.phase is TransportPhase.INDETERMINATE


@pytest.mark.parametrize(
    ("answer", "status", "phase"),
    [
        (b"", None, TransportPhase.INDETERMINATE),
        (b"garbage\r\n\r\n", None, TransportPhase.INDETERMINATE),
        (b"HTTP/1.1 502 Bad", 502, TransportPhase.INDETERMINATE),
        (b"HTTP/1.1 504 Slow", 504, TransportPhase.INDETERMINATE),
        (b"HTTP/1.1 307 Moved", 307, TransportPhase.INDETERMINATE),
        (b"HTTP/1.1 407 Auth", 407, TransportPhase.REJECTED),
    ],
)
async def test_a_failure_after_the_proxy_read_the_request_is_never_connect(
    answer: bytes, status: int | None, phase: TransportPhase
) -> None:
    """The proxy may have forwarded it; it is sent once and never repeated."""
    if status is not None:
        answer += b"\r\nLocation: /other\r\nContent-Length: 0\r\n\r\n"
    async with running(Proxy(answer=answer)) as proxy:
        error = await failed_write("http://venue.invalid", proxy.url())

    assert (error.phase, error.status) == (phase, status)
    assert proxy.methods == ["POST"]


async def test_a_read_timeout_after_the_proxy_read_the_request() -> None:
    """A silent proxy leaves the outcome open."""
    async with running(Proxy(stall=True)) as proxy:
        error = await failed_write("http://venue.invalid", proxy.url())

    assert error.phase is TransportPhase.INDETERMINATE
    assert isinstance(error.__context__, TimeoutError)
    assert proxy.methods == ["POST"]


async def test_a_drop_after_the_tunnelled_request_is_indeterminate(
    tls: ssl.SSLContext,
) -> None:
    """The venue read the write inside the tunnel, then hung up."""
    received: list[bytes] = []

    async def drop(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        received.append(await _read_request(reader))
        writer.close()

    server = await asyncio.start_server(drop, "127.0.0.1", 0, ssl=tls)
    port = server.sockets[0].getsockname()[1]
    async with server, running(Proxy()) as proxy:
        error = await failed_write(f"https://127.0.0.1:{port}", proxy.url())

    assert error.phase is TransportPhase.INDETERMINATE
    assert len(received) == 1
    assert proxy.methods == ["CONNECT"]


@pytest.mark.parametrize("scheme", ["http", "https"])
@pytest.mark.parametrize("failure", ["refused", "status", "garbage", "tls"])
async def test_proxy_credentials_never_reach_an_error_or_a_log(
    scheme: str, failure: str, caplog: pytest.LogCaptureFixture
) -> None:
    """No message, repr or traceback in the chain has the password."""
    caplog.set_level(logging.DEBUG)
    credentials = f"user:{PASSWORD}"
    answers = {
        "status": b"HTTP/1.1 407 Auth\r\nContent-Length: 0\r\n\r\n",
        "garbage": b"garbage\r\n\r\n",
        "tls": b"HTTP/1.1 200 OK\r\n\r\nnot a TLS server hello",
    }
    async with running(Proxy(answer=answers.get(failure))) as proxy:
        egress = proxy.url(credentials)
        if failure == "refused":
            egress = closed_local_url().replace("//", f"//{credentials}@")
            egress = egress.removesuffix("/exchange")
        async with client_for(f"{scheme}://127.0.0.1:9", egress) as client:
            with pytest.raises(Exception) as caught:
                await client.exchange.noop(5)

    text = caplog.text
    error: BaseException | None = caught.value
    while error is not None:
        # Unlike the interpreter, follow contexts that ``from None`` suppressed.
        text += f"{error} {error!r} {error.args!r} {vars(error)!r}"
        text += "".join(traceback.format_exception(error))
        error = error.__cause__ or error.__context__
    assert "IndeterminateActionError" in text
    assert PASSWORD not in text
    assert BASIC not in text


# Source address.


def _can_bind(address: str) -> bool:
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_STREAM) as probe:
            probe.bind((address, 0))
    except OSError:
        return False
    return True


@pytest.mark.parametrize(
    "address",
    [
        pytest.param(
            address,
            marks=pytest.mark.skipif(
                not _can_bind(address), reason=f"{address} is not assigned here"
            ),
        )
        for address in ("127.0.0.1", "127.0.0.2", "::1")
    ],
)
async def test_requests_come_from_the_source_address(address: str) -> None:
    """The server sees the chosen address as its peer on each connection."""
    peers: list[str | None] = []

    async def handler(request: web.Request) -> web.Response:
        peers.append(request.remote)
        response = web.json_response({"ok": True})
        response.force_close()
        return response

    app = web.Application()
    app.router.add_post("/{path:.*}", handler)
    server = TestServer(app, host="::1" if ":" in address else "127.0.0.1")
    await server.start_server()
    host = "[::1]" if ":" in address else "127.0.0.1"
    try:
        async with _HttpTransport(egress=address) as transport:
            for _ in range(2):
                await transport.post_json(f"http://{host}:{server.port}/info", {})
    finally:
        await server.close()

    assert peers == [address, address]


@pytest.mark.parametrize("address", ["192.0.2.1", "2001:db8::1"])
async def test_an_unusable_source_address_is_the_connect_phase(address: str) -> None:
    """An unassigned address, or one of the other family, never connects."""
    seen: list[str] = []

    async def handler(request: web.Request) -> web.Response:
        seen.append(request.path)
        return web.json_response({"ok": True})

    async with serve(handler) as server:
        base_url = f"http://127.0.0.1:{server.port}"
        error = await failed_write(base_url, address)

    assert error.phase is TransportPhase.CONNECT
    assert seen == []


async def test_the_client_closes_the_session_it_created() -> None:
    """A session with an egress is owned and closed like the default one."""
    for egress in ("127.0.0.1", "http://127.0.0.1:1"):
        client = InfoClient(egress=egress)
        async with client:
            session = client._transport._session
            assert client._transport.owns_session
            assert session is not None and not session.closed
        assert session.closed
