import asyncio
from collections import Counter
import inspect
from ipaddress import IPv6Address, ip_address
from json import JSONDecodeError
import logging
import math
from time import monotonic
from types import TracebackType
from typing import Literal, Self, cast
from urllib.parse import urlsplit

from aiohttp import (
    ClientConnectorError,
    ClientError,
    ClientHttpProxyError,
    ClientResponse,
    ClientSession,
    ClientTimeout,
    InvalidURL,
    TCPConnector,
)
from yarl import URL

from ..errors import HttpError, ProtocolError, TransportPhase
from ..types import (
    JsonObject,
    JsonValue,
    WireEvent,
    WireHook,
    WireRequest,
    WireResponse,
)


_DEFAULT_TIMEOUT = ClientTimeout(total=15, connect=3, sock_read=10)
_State = Literal["new", "open", "closing", "closed"]
_logger = logging.getLogger(__name__)
# Error bodies are attached only from what is already buffered, up to this size.
_MAX_ERROR_BODY = 64 * 1024


def _validate_endpoint_url(url: str) -> str:
    try:
        parsed = urlsplit(url)
        valid = parsed.scheme in {"http", "https"} and parsed.hostname is not None
    except (TypeError, ValueError):
        valid = False
    if not valid:
        raise ValueError("endpoint URL must be an absolute HTTP(S) URL")
    return url


def _parse_proxy(value: str) -> URL | None:
    # yarl drops surrounding whitespace and control characters; refuse them.
    if " " in value or not value.isprintable():
        return None
    try:
        url = URL(value)
        # aiohttp encodes proxy credentials as Latin-1 when it connects.
        f"{url.user or ''}{url.password or ''}".encode("latin-1")
    except ValueError:
        return None
    # An unescaped "/", "?" or "#" in a password ends the authority early and
    # would send traffic to a wrong host, so nothing may follow the authority.
    valid = (
        url.scheme in {"http", "https"}
        and url.host
        and url.port
        and ":" not in (url.user or "")
        and url.path in {"", "/"}
        and not url.query_string
        and not url.fragment
    )
    return url if valid else None


def _parse_source_ip(value: str) -> str | None:
    try:
        address = ip_address(value)
    except ValueError:
        return None
    # aiohttp binds without a scope ID, so a scoped address can never work.
    if isinstance(address, IPv6Address) and address.scope_id is not None:
        return None
    return str(address)


def _parse_egress(egress: str) -> URL | str:
    """Return the proxy URL, or the source IP address as text."""
    parsed: URL | str | None = None
    if isinstance(egress, str):
        parsed = _parse_proxy(egress) if "://" in egress else _parse_source_ip(egress)
    if parsed is None:
        # Raised outside any handler and without the value: a proxy URL may
        # carry a password, and a chained parser error would repeat it.
        raise ValueError(
            "egress must be an http:// or https:// proxy URL "
            "or a local source IP address"
        )
    return parsed


def _validate_timeout(timeout: ClientTimeout) -> None:
    total = timeout.total
    if total is None or not math.isfinite(total) or total <= 0:
        raise ValueError("timeout budgets must be finite and greater than zero")
    for value in (timeout.connect, timeout.sock_connect, timeout.sock_read):
        if value is not None and (not math.isfinite(value) or value <= 0):
            raise ValueError("timeout budgets must be finite and greater than zero")


def _status_phase(status: int) -> TransportPhase:
    # A 4xx is the venue (or its edge) refusing the request outright. Anything
    # else that is not 2xx may come from a proxy after the venue processed it.
    return (
        TransportPhase.REJECTED if 400 <= status < 500 else TransportPhase.INDETERMINATE
    )


def _client_error_phase(error: ClientError, *, owns_session: bool) -> TransportPhase:
    # ClientConnectorError covers refused, DNS, TLS and proxy connects: no
    # request bytes were written. A reused keep-alive connection that fails
    # raises other ClientError types, which stay indeterminate. A borrowed
    # session may carry retrying middleware whose first attempt was written,
    # so only a session this transport created can report CONNECT.
    # ClientHttpProxyError means the proxy refused to open the tunnel for an
    # HTTPS request, which is therefore still unwritten. For a plain HTTP
    # request the proxy's answer is an ordinary response, not an exception.
    if owns_session and isinstance(
        error, ClientConnectorError | ClientHttpProxyError | InvalidURL
    ):
        return TransportPhase.CONNECT
    return TransportPhase.INDETERMINATE


def _buffered_body(response: ClientResponse) -> bytes | None:
    # Never wait for the body here: the caller must see the same failure, with
    # the same latency, as without it. Small error bodies normally arrive with
    # the headers and are already buffered.
    try:
        body = response.content.read_nowait(_MAX_ERROR_BODY)
    except Exception:  # noqa: BLE001 - the body is best-effort diagnostics
        return None
    return body or None


async def _cached_body(response: ClientResponse) -> bytes | None:
    # Called after response.json() failed, which already read the whole body;
    # read() returns that cached copy without touching the network.
    try:
        return await response.read()
    except Exception:  # noqa: BLE001 - the body is best-effort diagnostics
        return None


def _notify(hook: WireHook, event: WireEvent) -> None:
    # Exception subclasses are logged and dropped; BaseException (for example
    # CancelledError or KeyboardInterrupt) propagates unchanged.
    try:
        hook(event)
    except Exception:  # noqa: BLE001 - a recording hook must not alter outcomes
        _logger.warning("wire hook raised; event dropped", exc_info=True)


def _validate_hook(hook: WireHook | None) -> WireHook | None:
    if hook is None:
        return None
    if not callable(hook):
        raise TypeError("wire_hook must be callable or None")
    if inspect.iscoroutinefunction(hook) or inspect.iscoroutinefunction(
        getattr(hook, "__call__", None)
    ):
        raise TypeError("wire_hook must be a plain function, not an async function")
    return hook


class _HttpTransport:
    def __init__(
        self,
        *,
        session: ClientSession | None = None,
        timeout: ClientTimeout | None = None,
        egress: str | None = None,
    ) -> None:
        if session is not None and egress is not None:
            raise ValueError("session and egress cannot both be given")
        resolved_timeout = timeout or _DEFAULT_TIMEOUT
        _validate_timeout(resolved_timeout)

        self._session = session
        self._timeout = resolved_timeout
        self._egress = None if egress is None else _parse_egress(egress)
        self._owns_session = session is None
        self._state: _State = "new"
        self._wire_hook: WireHook | None = None
        # Requests under way, by session, and the closing of replaced sessions.
        self._under_way: Counter[ClientSession] = Counter()
        self._closing: set[asyncio.Task[None]] = set()

    @property
    def owns_session(self) -> bool:
        return self._owns_session

    @property
    def wire_hook(self) -> WireHook | None:
        return self._wire_hook

    @wire_hook.setter
    def wire_hook(self, hook: WireHook | None) -> None:
        self._wire_hook = _validate_hook(hook)

    def _create_session(self) -> ClientSession:
        egress = self._egress
        if egress is None:
            return ClientSession()
        if isinstance(egress, URL):
            return ClientSession(proxy=egress)
        return ClientSession(connector=TCPConnector(local_addr=(egress, 0)))

    def _proxy_has_credentials(self) -> bool:
        egress = self._egress
        return isinstance(egress, URL) and bool(egress.user or egress.password)

    async def open(self) -> None:
        if self._state in ("closing", "closed"):
            raise RuntimeError("transport is closed")
        if self._state == "open":
            return

        if self._session is None:
            self._session = self._create_session()
        elif self._session.closed:
            raise RuntimeError("borrowed session is closed")
        self._state = "open"

    async def close(self) -> None:
        if self._state == "closed":
            return

        self._state = "closing"  # a 429 makes no new session any more
        if self._owns_session and self._session is not None:
            for session in {self._session, *self._under_way}:
                await session.close()
        if self._closing:
            await asyncio.gather(*self._closing, return_exceptions=True)
        self._state = "closed"

    async def __aenter__(self) -> Self:
        await self.open()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.close()

    async def post_json(self, url: str, payload: JsonObject) -> JsonValue:
        if self._state != "open":
            raise RuntimeError("transport is not open")

        session = self._session
        if session is None or session.closed:
            raise RuntimeError("transport session is closed")

        self._under_way[session] += 1
        try:
            return await self._post(session, url, payload)
        except HttpError as error:
            # The connection goes back to the pool with the response, so the next
            # request would take the way that was just rate limited.
            if (
                error.status == 429
                and self._egress is not None
                and session is self._session
                and self._state == "open"
            ):
                self._session = self._create_session()
            raise
        finally:
            self._under_way[session] -= 1
            if not self._under_way[session]:
                del self._under_way[session]
                if session is not self._session:
                    # Not awaited: a TLS shutdown takes a round trip.
                    closing = asyncio.create_task(session.close())
                    self._closing.add(closing)
                    closing.add_done_callback(self._closing.discard)

    async def _post(
        self, session: ClientSession, url: str, payload: JsonObject
    ) -> JsonValue:
        hook = self._wire_hook
        if hook is not None:
            serialized: str | bytes = session.json_serialize(payload)
            if isinstance(serialized, str):
                serialized = serialized.encode()
            _notify(hook, WireRequest(url, serialized))

        failure: HttpError | None = None
        started = monotonic() if _logger.isEnabledFor(logging.DEBUG) else None
        try:
            async with session.post(
                url, json=payload, timeout=self._timeout, allow_redirects=False
            ) as response:
                if started is not None:
                    _logger.debug(
                        "HTTP response status=%d elapsed_ms=%.3f",
                        response.status,
                        (monotonic() - started) * 1_000,
                    )
                if not 200 <= response.status < 300:
                    # Identical with or without a hook: only already-buffered
                    # bytes, never an await on the body.
                    body = _buffered_body(response)
                    if hook is not None:
                        _notify(hook, WireResponse(url, response.status, body or b""))
                    raise HttpError(
                        response.status, phase=_status_phase(response.status), body=body
                    )

                try:
                    decoded: object = await response.json(content_type=None)
                except (JSONDecodeError, UnicodeDecodeError):
                    raw = await _cached_body(response)
                    if hook is not None:
                        _notify(hook, WireResponse(url, response.status, raw or b""))
                    raise ProtocolError(
                        "response is not valid JSON",
                        status=response.status,
                        body=None if raw is None else raw[:_MAX_ERROR_BODY] or None,
                    ) from None
                if hook is not None:
                    # json() has read and cached the whole body; no I/O here.
                    raw = await _cached_body(response)
                    _notify(hook, WireResponse(url, response.status, raw or b""))
        except TimeoutError:
            raise
        except ClientError as error:
            failure = HttpError(
                phase=_client_error_phase(error, owns_session=self._owns_session)
            )
            if not self._proxy_has_credentials():
                raise failure from None
        if failure is not None:
            # The repr of some aiohttp errors includes the proxy URL or the
            # Proxy-Authorization header. Raising outside the handler keeps
            # that error, and so the password, out of __context__.
            raise failure

        return cast(JsonValue, decoded)
