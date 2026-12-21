"""Callers that pass no new argument see exactly what v1.3.0 did.

The expected values in ``tests/contracts/fixtures/v1.3.0-write-wire.json`` were
captured from the v1.3.0 source (commit 8c437c6); see the fixtures README.
"""

import json
from pathlib import Path
from typing import cast

from aiohttp import ClientConnectorError
import pytest

from async_hyperliquid.errors import (
    HttpError,
    IndeterminateActionError,
    ProtocolError,
    TransportPhase,
)
from async_hyperliquid.types import JsonObject, JsonValue
from tests.unit.write_wire import (
    FAILURES,
    SCENARIOS,
    describe_exception,
    run_failure,
    run_scenario,
)


BASELINE_PATH = (
    Path(__file__).parents[1] / "contracts" / "fixtures" / "v1.3.0-write-wire.json"
)
BASELINE = cast(JsonObject, json.loads(BASELINE_PATH.read_text()))
SUCCESS = cast(JsonObject, BASELINE["success"])
FAILED = cast(JsonObject, BASELINE["failures"])


def test_baseline_covers_every_scenario() -> None:
    """The fixture and the scenario table name the same cases."""
    assert set(SUCCESS) == set(SCENARIOS)
    assert set(FAILED) == set(FAILURES)


@pytest.mark.parametrize("name", sorted(SCENARIOS))
async def test_write_requests_are_byte_identical_to_v1_3_0(name: str) -> None:
    """Every request body, the Info reads and the result match v1.3.0."""
    assert await run_scenario(name) == SUCCESS[name]


@pytest.mark.parametrize("name", sorted(FAILURES))
async def test_write_failures_keep_v1_3_0_types_and_chain(name: str) -> None:
    """Exception type, message, cause and context chain match v1.3.0."""
    exc, requests = await run_failure(name)
    expected = cast(JsonObject, FAILED[name])

    assert describe_exception(exc) == expected["exception"]
    exchange = cast(list[JsonValue], requests["exchange"])
    assert len(exchange) == expected["exchange_requests"]


async def test_connect_refused_reports_the_connect_phase() -> None:
    """A refused connect was never written, and stays visible in the chain."""
    exc, _ = await run_failure("connect_refused/place_orders")

    assert isinstance(exc, IndeterminateActionError)
    assert exc.phase is TransportPhase.CONNECT
    assert exc.status is None and exc.body is None
    http = exc.__context__
    assert isinstance(http, HttpError)
    assert http.phase is TransportPhase.CONNECT
    assert isinstance(http.__context__, ClientConnectorError)
    assert isinstance(http.__context__.__cause__, ConnectionRefusedError)


@pytest.mark.parametrize(
    "name", ["timeout_after_write/place_orders", "timeout_after_write/cancel_orders"]
)
async def test_timeout_after_write_is_indeterminate(name: str) -> None:
    """A read timeout after the request was written stays indeterminate."""
    exc, _ = await run_failure(name)

    assert isinstance(exc, IndeterminateActionError)
    assert exc.phase is TransportPhase.INDETERMINATE
    assert exc.status is None and exc.body is None
    assert isinstance(exc.__context__, TimeoutError)


async def test_dropped_connection_is_indeterminate() -> None:
    """A connection dropped after the write is indeterminate."""
    exc, _ = await run_failure("dropped_after_write/place_orders")

    assert isinstance(exc, IndeterminateActionError)
    assert exc.phase is TransportPhase.INDETERMINATE
    assert isinstance(exc.__context__, HttpError)
    assert exc.__context__.phase is TransportPhase.INDETERMINATE


@pytest.mark.parametrize(
    "name",
    [
        "status_422_with_body/place_orders",
        "status_422_with_body/cancel_orders_by_cloid",
    ],
)
async def test_4xx_is_a_definite_rejection_with_status_and_body(name: str) -> None:
    """A 4xx carries the status and body and is marked rejected."""
    exc, _ = await run_failure(name)

    body = b"Failed to deserialize the JSON body into the target"
    assert isinstance(exc, IndeterminateActionError)
    assert (exc.phase, exc.status, exc.body) == (TransportPhase.REJECTED, 422, body)
    http = exc.__context__
    assert isinstance(http, HttpError)
    assert (http.phase, http.status, http.body) == (TransportPhase.REJECTED, 422, body)
    # The body is data, never part of the rendered message.
    assert "deserialize" not in f"{exc!r} {exc} {http!r} {http}"


async def test_5xx_is_indeterminate_with_status_and_body() -> None:
    """A 5xx may follow processing, so it stays indeterminate."""
    exc, _ = await run_failure("status_500/update_leverage")

    assert isinstance(exc, IndeterminateActionError)
    assert exc.phase is TransportPhase.INDETERMINATE
    assert (exc.status, exc.body) == (500, b"internal error")


@pytest.mark.parametrize(
    "name", ["invalid_json/place_orders", "invalid_json/modify_orders"]
)
async def test_invalid_json_is_indeterminate_with_status_and_body(name: str) -> None:
    """An unreadable 2xx reply is indeterminate and keeps the raw body."""
    exc, _ = await run_failure(name)

    assert isinstance(exc, IndeterminateActionError)
    assert (exc.phase, exc.status, exc.body) == (
        TransportPhase.INDETERMINATE,
        200,
        b"not json",
    )
    protocol = exc.__context__
    assert isinstance(protocol, ProtocolError)
    assert (protocol.status, protocol.body) == (200, b"not json")
    assert isinstance(protocol.__context__, json.JSONDecodeError)


async def test_failures_before_signing_still_raise_bare() -> None:
    """Metadata failures happen before signing and are not wrapped."""
    exc, requests = await run_failure("unknown_coin_before_signing")

    assert type(exc) is ValueError
    assert requests["exchange"] == []
