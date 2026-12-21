"""Callers that pass no new argument see exactly what v1.3.0 did.

The expected values in ``tests/contracts/fixtures/v1.3.0-write-wire.json`` were
captured from the v1.3.0 source (commit 8c437c6); see the fixtures README.
"""

import json
from pathlib import Path
from typing import cast

from aiohttp import (
    ClientConnectorDNSError,
    ClientConnectorError,
    ClientConnectorSSLError,
    ConnectionTimeoutError,
)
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
    INVALID_INPUTS,
    SCENARIOS,
    SEQUENCES,
    count_submit_action_calls,
    describe_exception,
    run_failure,
    run_invalid_input,
    run_scenario,
    run_sequence,
)


BASELINE_PATH = (
    Path(__file__).parents[1] / "contracts" / "fixtures" / "v1.3.0-write-wire.json"
)
BASELINE = cast(JsonObject, json.loads(BASELINE_PATH.read_text()))
SUCCESS = cast(JsonObject, BASELINE["success"])
FAILED = cast(JsonObject, BASELINE["failures"])
INVALID = cast(JsonObject, BASELINE["invalid_inputs"])
SEQUENCED = cast(JsonObject, BASELINE["sequences"])
SUBMIT_ACTION_CALLS = cast(JsonObject, BASELINE["submit_action_calls"])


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


@pytest.mark.parametrize(
    ("name", "context_type"),
    [
        ("dns_failure/place_orders", ClientConnectorDNSError),
        ("tls_failure/cancel_orders", ClientConnectorSSLError),
    ],
)
async def test_dns_and_tls_failures_report_the_connect_phase(
    name: str, context_type: type[Exception]
) -> None:
    """DNS and TLS failures happen before any byte is written."""
    exc, _ = await run_failure(name)

    assert isinstance(exc, IndeterminateActionError)
    assert exc.phase is TransportPhase.CONNECT
    http = exc.__context__
    assert isinstance(http, HttpError)
    assert http.phase is TransportPhase.CONNECT
    assert isinstance(http.__context__, context_type)


async def test_connect_timeout_reports_the_connect_phase() -> None:
    """aiohttp's connect timeout stays a bare TimeoutError under the wrapper."""
    exc, requests = await run_failure("connect_timeout/place_orders")

    assert isinstance(exc, IndeterminateActionError)
    assert exc.phase is TransportPhase.CONNECT
    assert isinstance(exc.__context__, ConnectionTimeoutError)
    assert requests["exchange"] == []


@pytest.mark.parametrize("name", ["status_429/place_orders", "status_429/withdraw"])
async def test_429_is_rejected_with_status_and_body(name: str) -> None:
    """A 429 carries status and body and is marked rejected."""
    exc, _ = await run_failure(name)

    assert isinstance(exc, IndeterminateActionError)
    assert (exc.phase, exc.status, exc.body) == (
        TransportPhase.REJECTED,
        429,
        b"rate limited",
    )


async def test_3xx_is_indeterminate_and_not_followed() -> None:
    """A redirect is reported, not followed, and stays indeterminate."""
    exc, requests = await run_failure("status_302/cancel_orders")

    assert isinstance(exc, IndeterminateActionError)
    assert (exc.phase, exc.status) == (TransportPhase.INDETERMINATE, 302)
    assert len(cast(list[JsonValue], requests["exchange"])) == 1


@pytest.mark.parametrize(
    "name",
    [
        "wrong_structure/place_orders",
        "wrong_structure/schedule_cancel",
        "wrong_structure/place_twap",
    ],
)
async def test_wrong_structure_is_an_indeterminate_protocol_error(name: str) -> None:
    """Valid JSON of the wrong shape stays ProtocolError under the wrapper."""
    exc, _ = await run_failure(name)

    assert isinstance(exc, IndeterminateActionError)
    assert exc.phase is TransportPhase.INDETERMINATE
    assert (exc.status, exc.body) == (None, None)
    assert type(exc.__context__) is ProtocolError


@pytest.mark.parametrize(
    "name",
    [
        "info_status_500_before_signing/place_orders",
        "info_status_500_before_signing/close_all_positions",
    ],
)
async def test_info_http_error_before_signing_is_raised_bare(name: str) -> None:
    """An Info failure before signing is a bare HttpError, now with details."""
    exc, requests = await run_failure(name)

    assert type(exc) is HttpError
    assert (exc.status, exc.phase, exc.body) == (
        500,
        TransportPhase.INDETERMINATE,
        b"info unavailable",
    )
    assert requests["exchange"] == []


# Methods added after v1.3.0 have no v1.3.0 baseline.
NEW_IN_1_4 = {
    "prepare_orders",
    "prepare_cancels",
    "prepare_cancels_by_cloid",
    "prepare_update_leverage",
    "send_prepared",
}


def test_baseline_covers_every_public_write_method() -> None:
    """Each public write coroutine of both clients has a baseline scenario."""
    from inspect import getmembers, iscoroutinefunction

    from async_hyperliquid import AsyncHyperliquid
    from async_hyperliquid.exchange import ExchangeClient

    def public(owner: type[object]) -> set[str]:
        return {
            name
            for name, _ in getmembers(owner, iscoroutinefunction)
            if not name.startswith("_") and name not in {"open", "close"}
        } - NEW_IN_1_4

    root = {name.split("/")[0] for name in SCENARIOS if "." not in name.split("/")[0]}
    exchange = {
        name.split("/")[0].removeprefix("exchange.")
        for name in SCENARIOS
        if name.startswith("exchange.")
    }
    assert public(AsyncHyperliquid) <= root
    assert public(ExchangeClient) <= exchange


def test_baseline_covers_invalid_inputs_sequences_and_call_counts() -> None:
    """The fixture and the tables name the same added cases."""
    assert set(INVALID) == set(INVALID_INPUTS)
    assert set(SEQUENCED) == set(SEQUENCES)
    assert set(SUBMIT_ACTION_CALLS) == set(SCENARIOS)


@pytest.mark.parametrize("name", sorted(INVALID_INPUTS))
async def test_invalid_inputs_fail_before_signing_as_in_v1_3_0(name: str) -> None:
    """Same exception, same Info reads, no nonce drawn beyond v1.3.0, no post."""
    assert await run_invalid_input(name) == INVALID[name]


@pytest.mark.parametrize("name", sorted(SEQUENCES))
async def test_sequential_writes_draw_the_v1_3_0_nonces(name: str) -> None:
    """Writes on one client carry the same nonces, bodies and results."""
    assert await run_sequence(name) == SEQUENCED[name]


@pytest.mark.parametrize("name", sorted(SCENARIOS))
async def test_submit_action_is_called_as_often_as_in_v1_3_0(name: str) -> None:
    """Patching ``_submit_action`` intercepts the same writes as on v1.3.0."""
    assert await count_submit_action_calls(name) == SUBMIT_ACTION_CALLS[name]


@pytest.mark.parametrize(
    "name",
    [
        "place_orders/limit_batch",
        "place_order/market_positional",
        "close_position",
        "cancel_orders",
        "cancel_order",
        "cancel_orders_by_cloid",
        "cancel_by_cloid",
        "update_leverage/cross",
    ],
)
async def test_order_cancel_and_leverage_pass_submit_action_once(name: str) -> None:
    """The writes refactored onto the shared builders still use the funnel."""
    assert await count_submit_action_calls(name) == 1
