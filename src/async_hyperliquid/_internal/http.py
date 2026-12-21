import inspect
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
    ClientResponse,
    ClientSession,
    ClientTimeout,
    InvalidURL,
)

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
_State = Literal["new", "open", "closed"]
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
    if owns_session and isinstance(error, ClientConnectorError | InvalidURL):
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
    ) -> None:
        resolved_timeout = timeout or _DEFAULT_TIMEOUT
        _validate_timeout(resolved_timeout)

        self._session = session
        self._timeout = resolved_timeout
        self._owns_session = session is None
        self._state: _State = "new"
        self._wire_hook: WireHook | None = None

    @property
    def owns_session(self) -> bool:
        return self._owns_session

    @property
    def wire_hook(self) -> WireHook | None:
        return self._wire_hook

    @wire_hook.setter
    def wire_hook(self, hook: WireHook | None) -> None:
        self._wire_hook = _validate_hook(hook)

    async def open(self) -> None:
        if self._state == "closed":
            raise RuntimeError("transport is closed")
        if self._state == "open":
            return

        if self._session is None:
            self._session = ClientSession()
        elif self._session.closed:
            raise RuntimeError("borrowed session is closed")
        self._state = "open"

    async def close(self) -> None:
        if self._state == "closed":
            return

        session = self._session
        if self._owns_session and session is not None:
            await session.close()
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

        hook = self._wire_hook
        if hook is not None:
            serialized: str | bytes = session.json_serialize(payload)
            if isinstance(serialized, str):
                serialized = serialized.encode()
            _notify(hook, WireRequest(url, serialized))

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
            raise HttpError(
                phase=_client_error_phase(error, owns_session=self._owns_session)
            ) from None

        return cast(JsonValue, decoded)
