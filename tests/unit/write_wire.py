"""Byte-level request and exception baselines for the public write methods.

Every scenario drives a real ``AsyncHyperliquid`` (real ``_HttpTransport``,
real signing) against a local aiohttp test server that serves synthetic
metadata and records each request body exactly as it arrived. The clock behind
the nonce is fixed, so a scenario produces the same bytes on every run.

``tests/contracts/fixtures/v1.3.0-write-wire.json`` holds what v1.3.0
produced. Regenerate it only from the v1.3.0 source, as described in
``tests/contracts/fixtures/README.md``::

    uv run python -m tests.unit.write_wire --output <path>

No scenario contacts an exchange: the only peer is the local test server, plus
one closed local port for the refused-connect case.
"""

import argparse
import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
import json
from pathlib import Path
import socket
import sys
from typing import cast

from aiohttp import ClientTimeout, web
from aiohttp.test_utils import TestServer

import async_hyperliquid
import async_hyperliquid.exchange as exchange_module
from async_hyperliquid import AsyncHyperliquid
from async_hyperliquid.types import (
    Builder,
    CancelByCloid,
    CancelOrder,
    Cloid,
    JsonObject,
    JsonValue,
    ModifyOrderRequest,
    OrderGrouping,
    PlaceOrderRequest,
    TimeInForce,
    TriggerKind,
    limit_order_type,
    trigger_order_type,
)


ADDRESS = "0x1111111111111111111111111111111111111111"
VAULT_ADDRESS = "0x2222222222222222222222222222222222222222"
# A throwaway test key; it controls no funds on any network.
SIGNING_KEY = "0x" + "11" * 32
FIXED_TIME_NS = 1_700_000_000_000 * 1_000_000
CLOID_A = Cloid("0x" + "ab" * 16)
CLOID_B = Cloid("0x" + "cd" * 16)
BUILDER = Builder("0x3333333333333333333333333333333333333333", 10)

PERP_DEXS: JsonValue = [None]
ALL_PERP_METAS: JsonValue = [
    {
        "universe": [
            {"name": "BTC", "szDecimals": 5, "maxLeverage": 50},
            {"name": "ETH", "szDecimals": 4, "maxLeverage": 25},
        ],
        "marginTables": [],
    }
]
SPOT_META: JsonValue = {
    "tokens": [
        {
            "name": "USDC",
            "index": 0,
            "isCanonical": True,
            "szDecimals": 8,
            "weiDecimals": 8,
            "tokenId": "0x" + "00" * 16,
            "evmContract": None,
            "fullName": None,
        },
        {
            "name": "PURR",
            "index": 1,
            "isCanonical": True,
            "szDecimals": 0,
            "weiDecimals": 5,
            "tokenId": "0x" + "01" * 16,
            "evmContract": None,
            "fullName": None,
        },
    ],
    "universe": [
        {"name": "PURR/USDC", "index": 0, "tokens": [1, 0], "isCanonical": True}
    ],
}
ALL_MIDS: JsonValue = {"BTC": "100000.5", "ETH": "2000.25", "PURR/USDC": "0.123456"}
INFO_RESPONSES: dict[str, JsonValue] = {
    "perpDexs": PERP_DEXS,
    "allPerpMetas": ALL_PERP_METAS,
    "spotMeta": SPOT_META,
    "allMids": ALL_MIDS,
}


@dataclass(frozen=True, slots=True)
class RecordedRequest:
    """One request body exactly as the local server received it."""

    path: str
    content_type: str
    body: str


@dataclass(slots=True)
class FakeVenue:
    """Local stand-in for the Info and Exchange endpoints."""

    exchange_mode: str = "ok"
    requests: list[RecordedRequest] = field(default_factory=list)

    async def handle(self, request: web.Request) -> web.StreamResponse:
        """Record the request and answer it according to ``exchange_mode``."""
        raw = await request.read()
        self.requests.append(
            RecordedRequest(
                request.path, request.headers.get("Content-Type", ""), raw.decode()
            )
        )
        payload = cast(JsonObject, json.loads(raw))
        if request.path == "/info":
            return web.json_response(INFO_RESPONSES[cast(str, payload["type"])])
        return await self._exchange_reply(request, payload)

    async def _exchange_reply(
        self, request: web.Request, payload: JsonObject
    ) -> web.StreamResponse:
        mode = self.exchange_mode
        if mode == "reject_422":
            return web.Response(
                status=422, text="Failed to deserialize the JSON body into the target"
            )
        if mode == "server_500":
            return web.Response(status=500, text="internal error")
        if mode == "invalid_json":
            return web.Response(status=200, text="not json")
        if mode == "sleep":
            await asyncio.sleep(5)
        if mode == "drop":
            transport = request.transport
            assert transport is not None
            transport.close()
            await asyncio.sleep(1)
        return web.json_response(exchange_ok(cast(JsonObject, payload["action"])))


def exchange_ok(action: JsonObject) -> JsonValue:
    """Return a successful acknowledgement shaped for ``action``."""
    kind = action["type"]
    if kind in {"order", "batchModify"}:
        count = len(cast(list[JsonValue], action.get("orders", action.get("modifies"))))
        statuses: list[JsonValue] = [
            {"resting": {"oid": 100 + i}} for i in range(count)
        ]
        return {
            "status": "ok",
            "response": {"type": "order", "data": {"statuses": statuses}},
        }
    if kind in {"cancel", "cancelByCloid"}:
        count = len(cast(list[JsonValue], action["cancels"]))
        return {
            "status": "ok",
            "response": {"type": "cancel", "data": {"statuses": ["success"] * count}},
        }
    return {"status": "ok", "response": {"type": "default"}}


@asynccontextmanager
async def serve(venue: FakeVenue) -> AsyncIterator[TestServer]:
    """Run ``venue`` on a local test server."""
    app = web.Application()
    app.router.add_post("/{path:.*}", venue.handle)
    server = TestServer(app, host="127.0.0.1")
    await server.start_server()
    try:
        yield server
    finally:
        await server.close()


def closed_local_url() -> str:
    """Return an exchange URL on a local port that refuses connections."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    return f"http://127.0.0.1:{port}/exchange"


def fix_clock() -> Callable[[], None]:
    """Pin the nonce clock; return a function that restores it."""
    original = exchange_module.time_ns
    setattr(exchange_module, "time_ns", lambda: FIXED_TIME_NS)  # noqa: B010

    def restore() -> None:
        setattr(exchange_module, "time_ns", original)  # noqa: B010

    return restore


def limit(
    coin: str,
    is_buy: bool,
    sz: float,
    px: float,
    *,
    tif: TimeInForce = TimeInForce.GTC,
    ro: bool = False,
    cloid: Cloid | None = None,
) -> PlaceOrderRequest:
    """Build a limit order request."""
    order: PlaceOrderRequest = {
        "coin": coin,
        "is_buy": is_buy,
        "sz": sz,
        "px": px,
        "is_market": False,
        "ro": ro,
        "order_type": limit_order_type(tif),
    }
    if cloid is not None:
        order["cloid"] = cloid
    return order


def market(
    coin: str, is_buy: bool, sz: float, *, slippage: float | None = None
) -> PlaceOrderRequest:
    """Build a market order request."""
    order: PlaceOrderRequest = {
        "coin": coin,
        "is_buy": is_buy,
        "sz": sz,
        "px": 0.0,
        "is_market": True,
    }
    if slippage is not None:
        order["slippage"] = slippage
    return order


def take_profit(coin: str, is_buy: bool, sz: float, px: float) -> PlaceOrderRequest:
    """Build a reduce-only take-profit trigger order request."""
    return {
        "coin": coin,
        "is_buy": is_buy,
        "sz": sz,
        "px": px,
        "is_market": False,
        "ro": True,
        "order_type": trigger_order_type(
            is_market=True, trigger_px=str(px), tpsl=TriggerKind.TAKE_PROFIT
        ),
    }


def modify(oid: int | Cloid, coin: str, sz: float, px: float) -> ModifyOrderRequest:
    """Build a modify request for a resting GTC limit order."""
    return {
        "oid": oid,
        "coin": coin,
        "is_buy": True,
        "sz": sz,
        "px": px,
        "ro": False,
        "order_type": limit_order_type(TimeInForce.GTC),
    }


Call = Callable[[AsyncHyperliquid], Awaitable[object]]


@dataclass(frozen=True, slots=True)
class Scenario:
    """One public write call and the client it runs on."""

    call: Call
    vault: bool = False


SCENARIOS: dict[str, Scenario] = {
    "place_orders/limit_batch": Scenario(
        lambda c: c.place_orders(
            (
                limit("BTC", True, 0.0123456, 95_123.456, cloid=CLOID_A),
                limit("ETH", False, 1.23456, 2_100.987654, ro=True),
            )
        )
    ),
    "place_orders/alo_and_ioc": Scenario(
        lambda c: c.place_orders(
            (
                limit("BTC", True, 0.01, 95_000, tif=TimeInForce.ALO),
                limit("ETH", True, 0.5, 1_999.5, tif=TimeInForce.IOC),
            )
        )
    ),
    "place_orders/market_mixed": Scenario(
        lambda c: c.place_orders(
            (
                market("BTC", True, 0.02),
                market("ETH", False, 0.3, slippage=0.01),
                limit("ETH", True, 0.1, 1_900),
            )
        )
    ),
    "place_orders/normal_tpsl": Scenario(
        lambda c: c.place_orders(
            (
                limit("BTC", True, 0.01, 99_000, cloid=CLOID_B),
                take_profit("BTC", False, 0.01, 110_000),
            ),
            grouping=OrderGrouping.NORMAL_TPSL,
        )
    ),
    "place_orders/builder_and_expiry": Scenario(
        lambda c: c.place_orders(
            (limit("ETH", True, 0.25, 2_000.5),),
            builder=BUILDER,
            expires_after=1_700_000_060_000,
        )
    ),
    "place_orders/spot": Scenario(
        lambda c: c.place_orders((limit("PURR/USDC", True, 1_234.6, 0.1234567),))
    ),
    "place_orders/spot_market": Scenario(
        lambda c: c.place_orders((market("PURR/USDC", False, 100),))
    ),
    "place_orders/vault": Scenario(
        lambda c: c.place_orders((limit("BTC", False, 0.5, 101_000.5),)), vault=True
    ),
    "place_order/market_positional": Scenario(
        lambda c: c.place_order("ETH", True, 0.2, 0.0)
    ),
    "place_order/limit_keywords": Scenario(
        lambda c: c.place_order(
            "BTC",
            False,
            0.001,
            120_000,
            False,
            ro=True,
            order_type=limit_order_type(TimeInForce.ALO),
            cloid=CLOID_A,
            expires_after=1_700_000_030_000,
        )
    ),
    "place_limit_order": Scenario(
        lambda c: c.place_limit_order(limit("ETH", True, 0.5, 1_950.12))
    ),
    "place_trigger_order": Scenario(
        lambda c: c.place_trigger_order(
            take_profit("ETH", False, 0.5, 2_500), builder=BUILDER
        )
    ),
    "place_market_order": Scenario(
        lambda c: c.place_market_order(market("BTC", False, 0.003, slippage=0.02))
    ),
    "cancel_orders": Scenario(
        lambda c: c.cancel_orders(
            (CancelOrder("BTC", 123456789), CancelOrder("PURR/USDC", 42))
        )
    ),
    "cancel_orders/fast_expiry": Scenario(
        lambda c: c.cancel_orders(
            (CancelOrder("ETH", 7),), fast=True, expires_after=1_700_000_010_000
        )
    ),
    "cancel_orders/vault": Scenario(
        lambda c: c.cancel_orders((CancelOrder("ETH", 8),)), vault=True
    ),
    "cancel_order": Scenario(lambda c: c.cancel_order(CancelOrder("BTC", 1))),
    "cancel_orders_by_cloid": Scenario(
        lambda c: c.cancel_orders_by_cloid(
            (CancelByCloid("BTC", CLOID_A), CancelByCloid("ETH", CLOID_B))
        )
    ),
    "cancel_orders_by_cloid/fast": Scenario(
        lambda c: c.cancel_orders_by_cloid((CancelByCloid("BTC", CLOID_A),), fast=True)
    ),
    "cancel_by_cloid": Scenario(
        lambda c: c.cancel_by_cloid(
            CancelByCloid("PURR/USDC", CLOID_B), expires_after=1_700_000_005_000
        )
    ),
    "modify_order": Scenario(
        lambda c: c.modify_order(modify(555, "BTC", 0.02, 96_000.5))
    ),
    "modify_orders": Scenario(
        lambda c: c.modify_orders(
            (
                modify(556, "BTC", 0.02, 96_000.5),
                modify(CLOID_A, "ETH", 0.75, 2_001.25),
            ),
            expires_after=1_700_000_020_000,
        )
    ),
    "update_leverage/cross": Scenario(lambda c: c.update_leverage("BTC", 20)),
    "update_leverage/isolated_expiry": Scenario(
        lambda c: c.update_leverage(
            "ETH", 5, is_cross=False, expires_after=1_700_000_040_000
        )
    ),
    "update_leverage/vault": Scenario(
        lambda c: c.update_leverage("ETH", 3), vault=True
    ),
}

# Failure scenarios: (exchange mode, call). "refused" points the exchange URL
# at a closed local port; the others are served by the fake venue.
FAILURES: dict[str, tuple[str, Call]] = {
    "unknown_coin_before_signing": (
        "ok",
        lambda c: c.place_orders((limit("NOPE", True, 1, 1),)),
    ),
    "connect_refused/place_orders": (
        "refused",
        lambda c: c.place_orders((limit("BTC", True, 0.01, 95_000),)),
    ),
    "connect_refused/update_leverage": (
        "refused",
        lambda c: c.update_leverage("BTC", 3),
    ),
    "timeout_after_write/place_orders": (
        "sleep",
        lambda c: c.place_orders((limit("BTC", True, 0.01, 95_000),)),
    ),
    "timeout_after_write/cancel_orders": (
        "sleep",
        lambda c: c.cancel_orders((CancelOrder("BTC", 1),)),
    ),
    "dropped_after_write/place_orders": (
        "drop",
        lambda c: c.place_orders((limit("BTC", True, 0.01, 95_000),)),
    ),
    "status_422_with_body/place_orders": (
        "reject_422",
        lambda c: c.place_orders((limit("BTC", True, 0.01, 95_000),)),
    ),
    "status_422_with_body/cancel_orders_by_cloid": (
        "reject_422",
        lambda c: c.cancel_orders_by_cloid((CancelByCloid("BTC", CLOID_A),)),
    ),
    "status_500/update_leverage": ("server_500", lambda c: c.update_leverage("BTC", 3)),
    "invalid_json/place_orders": (
        "invalid_json",
        lambda c: c.place_orders((limit("BTC", True, 0.01, 95_000),)),
    ),
    "invalid_json/modify_orders": (
        "invalid_json",
        lambda c: c.modify_orders((modify(1, "BTC", 0.01, 95_000),)),
    ),
}

# Short enough to keep the suite fast, long enough for local metadata reads.
FAILURE_TIMEOUT = ClientTimeout(total=3, connect=1, sock_read=0.5)


def build_client(
    server: TestServer,
    *,
    vault: bool = False,
    exchange_url: str | None = None,
    timeout: ClientTimeout | None = None,
) -> AsyncHyperliquid:
    """Build a real client whose Info and Exchange URLs point at ``server``."""
    return AsyncHyperliquid(
        ADDRESS,
        SIGNING_KEY,
        vault_address=VAULT_ADDRESS if vault else None,
        info_url=str(server.make_url("/info")),
        exchange_url=exchange_url or str(server.make_url("/exchange")),
        timeout=timeout,
    )


def _qualname(value: object) -> str:
    kind = type(value)
    return f"{kind.__module__}.{kind.__qualname__}"


def describe_exception(exc: BaseException | None, depth: int = 3) -> JsonValue:
    """Describe an exception's type, message and cause/context chain."""
    if exc is None:
        return None
    described: JsonObject = {
        "type": _qualname(exc),
        "suppress_context": exc.__suppress_context__,
    }
    if isinstance(exc, async_hyperliquid.HyperliquidError):
        described["message"] = str(exc)
    if depth > 0:
        described["cause"] = describe_exception(exc.__cause__, depth - 1)
        described["context"] = describe_exception(exc.__context__, depth - 1)
    return described


def request_record(requests: list[RecordedRequest]) -> JsonObject:
    """Split recorded requests into ordered Exchange and sorted Info bodies."""
    exchange: list[JsonValue] = [
        {"content_type": r.content_type, "body": r.body}
        for r in requests
        if r.path == "/exchange"
    ]
    # Metadata loads run concurrently, so only their multiset is stable.
    info: list[JsonValue] = [
        body for body in sorted(r.body for r in requests if r.path == "/info")
    ]
    return {"exchange": exchange, "info": info}


async def run_scenario(name: str) -> JsonObject:
    """Run one success scenario and return its requests and result."""
    scenario = SCENARIOS[name]
    venue = FakeVenue()
    restore = fix_clock()
    try:
        async with serve(venue) as server:
            async with build_client(server, vault=scenario.vault) as client:
                result = await scenario.call(client)
    finally:
        restore()
    record = request_record(venue.requests)
    record["result"] = cast(JsonValue, result)
    return record


async def run_failure(name: str) -> tuple[BaseException, JsonObject]:
    """Run one failure scenario; return the exception and the requests sent."""
    mode, call = FAILURES[name]
    venue = FakeVenue(exchange_mode=mode)
    restore = fix_clock()
    try:
        async with serve(venue) as server:
            exchange_url = closed_local_url() if mode == "refused" else None
            async with build_client(
                server, exchange_url=exchange_url, timeout=FAILURE_TIMEOUT
            ) as client:
                try:
                    await call(client)
                except Exception as exc:  # noqa: BLE001 - the subject under test
                    return exc, request_record(venue.requests)
    finally:
        restore()
    raise AssertionError(f"failure scenario {name} did not raise")


async def capture() -> JsonObject:
    """Run every scenario and return the baseline document."""
    success: JsonObject = {}
    for name in SCENARIOS:
        success[name] = await run_scenario(name)
    failures: JsonObject = {}
    for name in FAILURES:
        exc, requests = await run_failure(name)
        failures[name] = {
            "exception": describe_exception(exc),
            "exchange_requests": len(cast(list[JsonValue], requests["exchange"])),
        }
    return {"success": success, "failures": failures}


def main() -> None:
    """Write the baseline document for the importable async_hyperliquid."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    document = asyncio.run(capture())
    args.output.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n")
    print(f"captured with {async_hyperliquid.__file__}", file=sys.stderr)


if __name__ == "__main__":
    main()
