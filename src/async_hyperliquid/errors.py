from enum import StrEnum


class TransportPhase(StrEnum):
    """How far a failed request got, as far as the client can tell.

    ``CONNECT``: the request was never written; no connection was established
    (refused, DNS or TLS failure, connect timeout, invalid URL).
    ``REJECTED``: the venue answered with a definite refusal (an HTTP 4xx
    status); the request was not processed.
    ``INDETERMINATE``: the request may have been written and processed, but no
    trusted reply arrived (read timeout, dropped connection, 5xx or 3xx status,
    unreadable or malformed reply).
    """

    CONNECT = "connect"
    REJECTED = "rejected"
    INDETERMINATE = "indeterminate"


class HyperliquidError(Exception):
    """Base exception for failures reported by async-hyperliquid."""


class HttpError(HyperliquidError):
    """An HTTP request failure or non-success response.

    ``status`` is the HTTP status when a response arrived. ``phase`` tells a
    refused connection apart from a venue rejection and an indeterminate
    failure; it is ``None`` only when the error was constructed outside the
    transport. ``body`` holds the response body bytes that were already
    received when the error was raised, or ``None``; it never appears in the
    message.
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
    failure stays in ``__context__``. ``phase`` refines the outcome:
    ``TransportPhase.CONNECT`` means the request was never written,
    ``TransportPhase.REJECTED`` means the venue refused it with an HTTP 4xx,
    and ``TransportPhase.INDETERMINATE`` means it may have been processed.
    ``status`` and ``body`` carry the HTTP status and response body bytes when
    a response arrived.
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
