from enum import StrEnum


class TransportPhase(StrEnum):
    """How far a failed request got, as far as the client can tell.

    ``CONNECT``: the request was never written; no connection was established
    (refused, DNS or TLS failure, invalid URL, a proxy that cannot be reached
    or refuses the tunnel for an HTTPS request, and, on signed actions, a
    connect timeout). Reported only when the client created its own HTTP
    session: with a caller-supplied session, retrying middleware could have
    written an earlier attempt, so the same failures are ``INDETERMINATE``.
    ``REJECTED``: the venue or something in front of it (a load balancer, CDN
    or proxy) answered with an HTTP 4xx status. That the request was not processed
    is an inference from the status, not a guarantee from the venue.
    ``INDETERMINATE``: the request may have been written and processed, but no
    trusted reply arrived (read timeout, dropped connection, 5xx or 3xx status,
    unreadable or malformed reply).

    A timeout is raised by the transport as the native ``TimeoutError``, which
    carries no phase; on an Info call a connect timeout therefore surfaces as
    ``TimeoutError``. Only ``IndeterminateActionError`` maps a timeout after
    signing to a phase.
    """

    CONNECT = "connect"
    REJECTED = "rejected"
    INDETERMINATE = "indeterminate"


class HyperliquidError(Exception):
    """Base exception for failures reported by async-hyperliquid."""


class HttpError(HyperliquidError):
    """An HTTP request failure or non-success response.

    ``status`` is the HTTP status when a response arrived. ``phase`` tells a
    request that was never written apart from a 4xx answer and an
    indeterminate failure (see ``TransportPhase``); it is ``None`` only when
    the error was constructed outside the transport. ``body`` holds at most
    64 KiB of the response body that was already received when the error was
    raised, or ``None``; the client never waits for more of it, and it never
    appears in the message.
    """

    def __init__(
        self,
        status: int | None = None,
        *,
        phase: TransportPhase | None = None,
        body: bytes | None = None,
    ) -> None:
        self.status = status
        self.phase = phase
        self.body = body
        message = (
            "HTTP request failed"
            if status is None
            else f"HTTP request failed with status {status}"
        )
        super().__init__(message)


class ProtocolError(HyperliquidError):
    """A response that does not match the Hyperliquid JSON protocol.

    When the reply could not be decoded as JSON, ``status`` and ``body`` hold
    the HTTP status and raw body bytes; otherwise both are ``None``. Neither
    appears in the message.
    """

    status: int | None = None
    body: bytes | None = None

    def __init__(
        self, *args: object, status: int | None = None, body: bytes | None = None
    ) -> None:
        super().__init__(*args)
        self.status = status
        self.body = body


class IndeterminateActionError(HyperliquidError):
    """A signed action may have reached the exchange without a trusted reply.

    Raised for every transport or protocol failure after signing; the original
    failure stays in ``__context__``. ``phase`` refines the outcome (see
    ``TransportPhase``): ``CONNECT`` means the request was never written,
    ``REJECTED`` means an HTTP 4xx answer (inferred, not guaranteed, to mean
    unprocessed), and ``INDETERMINATE`` means it may have been processed.
    ``status`` and ``body`` carry the HTTP status and response body bytes
    when a response arrived.
    """

    def __init__(
        self,
        action_type: str,
        nonce: int,
        *,
        phase: TransportPhase = TransportPhase.INDETERMINATE,
        status: int | None = None,
        body: bytes | None = None,
    ) -> None:
        self.action_type = action_type
        self.nonce = nonce
        self.phase = phase
        self.status = status
        self.body = body
        super().__init__(
            f"signed action outcome is indeterminate: type={action_type} nonce={nonce}"
        )
