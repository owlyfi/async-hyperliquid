from copy import deepcopy
import json
from pathlib import Path
from typing import Literal, cast

from eth_account import Account
from eth_account.signers.local import LocalAccount
import pytest

import async_hyperliquid.exchange as exchange_module
from async_hyperliquid import AsyncHyperliquid
from async_hyperliquid._internal.http import _HttpTransport
from async_hyperliquid._internal.metadata import _MarketInfo
from async_hyperliquid._internal.signing import (
    _APPROVE_AGENT_SPEC,
    _USD_SEND_SPEC,
    _sign_user_action,
    sign_exchange_action,
)
from async_hyperliquid.errors import ProtocolError
from async_hyperliquid.exchange import ExchangeClient
from async_hyperliquid.info import InfoClient
from async_hyperliquid.types import (
    AgentAbstraction,
    Builder,
    CancelByCloid,
    CancelOrder,
    Cloid,
    JsonObject,
    JsonValue,
    ModifyOrderRequest,
    Network,
    OrderGrouping,
    PlaceOrderRequest,
    TriggerKind,
    UserAbstraction,
    trigger_order_type,
)
from async_hyperliquid.types.exchange import Signature
from async_hyperliquid.types.info import Position, SpotToken


ADDRESS = "0x1111111111111111111111111111111111111111"
VAULT_ADDRESS = "0x2222222222222222222222222222222222222222"
NONCE = 1_700_000_000_000
FIXTURES = Path(__file__).parents[1] / "contracts" / "fixtures"
DEFAULT_RESPONSE: JsonObject = {"status": "ok", "response": {"type": "default"}}


def order_request(
    coin: str,
    is_buy: bool,
    sz: float,
    px: float,
    *,
    is_market: bool = False,
    ro: bool = False,
    slippage: float = 0.05,
) -> PlaceOrderRequest:
    return {
        "coin": coin,
        "is_buy": is_buy,
        "sz": sz,
        "px": px,
        "is_market": is_market,
        "ro": ro,
        "slippage": slippage,
    }


def load_exchange_response(name: str) -> JsonValue:
    responses = cast(
        dict[str, JsonValue],
        json.loads((FIXTURES / "exchange-responses.json").read_text()),
    )
    return responses[name]


class RecordingTransport:
    def __init__(self, response: JsonValue) -> None:
        self.response = response
        self.requests: list[tuple[str, JsonObject]] = []

    async def post_json(self, url: str, payload: JsonObject) -> JsonValue:
        self.requests.append((url, deepcopy(payload)))
        return deepcopy(self.response)


class StubInfo:
    def __init__(self) -> None:
        self.mids = {"BTC": 100_000.0, "ETH": 2_000.0}
        self.mark_prices = {"BTC": 100_000.0, "ETH": 2_000.0}
        self.open_positions: list[Position] = []
        self.market_info_calls = 0
        self.mark_price_calls: list[str] = []
        self.mid_price_batches: list[tuple[str, ...]] = []
        self.mid_price_calls = 0
        self.position_accounts: list[str] = []

    async def _market_info(self, coin: str) -> _MarketInfo:
        markets = {
            "BTC": _MarketInfo("BTC", 0, 5, False, ""),
            "ETH": _MarketInfo("ETH", 1, 4, False, ""),
            "xyz:NVDA": _MarketInfo("xyz:NVDA", 110_002, 3, False, "xyz"),
            "@182": _MarketInfo("@182", 10_182, 2, True, ""),
        }
        return markets[coin]

    async def _market_infos(self, coins: tuple[str, ...]) -> tuple[_MarketInfo, ...]:
        self.market_info_calls += 1
        return tuple([await self._market_info(coin) for coin in coins])

    async def asset_id(self, coin: str) -> int:
        return (await self._market_info(coin)).asset

    async def mid_price(self, coin: str) -> float:
        self.mid_price_calls += 1
        return self.mids[coin]

    async def mark_price(self, coin: str) -> float:
        self.mark_price_calls.append(coin)
        return self.mark_prices[coin]

    async def _mid_prices(self, markets: tuple[_MarketInfo, ...]) -> tuple[float, ...]:
        coins = tuple(market.coin for market in markets)
        self.mid_price_batches.append(coins)
        return tuple(self.mids[coin] for coin in coins)

    async def positions(
        self, account_address: str, *, dexs: tuple[str, ...] = ("",)
    ) -> list[Position]:
        self.position_accounts.append(account_address)
        return self.open_positions

    async def spot_token_metadata(self, coin: str) -> SpotToken:
        assert coin == "USOL"
        return {
            "name": "USOL",
            "index": 42,
            "isCanonical": False,
            "szDecimals": 3,
            "weiDecimals": 5,
            "tokenId": "0x1234",
            "evmContract": None,
            "fullName": "Wrapped SOL",
        }


def build_exchange(
    transport: RecordingTransport,
    *,
    network: Network = Network.MAINNET,
    exchange_url: str | None = None,
    vault_address: str | None = None,
) -> ExchangeClient:
    return ExchangeClient(
        cast(_HttpTransport, transport),
        Account.from_key("0x" + "11" * 32),
        account_address=ADDRESS,
        vault_address=vault_address,
        network=network,
        exchange_url=exchange_url,
    )


def build_client(
    transport: RecordingTransport,
    *,
    network: Network = Network.MAINNET,
    exchange_url: str | None = None,
    vault_address: str | None = None,
) -> AsyncHyperliquid:
    client = AsyncHyperliquid(
        ADDRESS,
        "0x" + "11" * 32,
        vault_address=vault_address,
        network=network,
        exchange_url=exchange_url,
    )
    info = StubInfo()
    client._transport = cast(_HttpTransport, transport)
    client._info = cast(InfoClient, info)
    client.exchange._transport = cast(_HttpTransport, transport)
    return client


def test_exchange_client_uses_normal_dependency_construction() -> None:
    transport = RecordingTransport(DEFAULT_RESPONSE)

    client = ExchangeClient(
        cast(_HttpTransport, transport),
        Account.from_key("0x" + "11" * 32),
        account_address=ADDRESS,
        vault_address=VAULT_ADDRESS,
        network=Network.MAINNET,
    )

    assert client._transport is transport
    assert client._vault_address == VAULT_ADDRESS
    assert not hasattr(ExchangeClient, "_from_transport")


def test_exchange_client_owns_address_validation_and_normalization() -> None:
    transport = RecordingTransport(DEFAULT_RESPONSE)
    mixed_case = "0xABCDEFabcdefABCDEFabcdefABCDEFabcdefABCD"

    client = ExchangeClient(
        cast(_HttpTransport, transport),
        Account.from_key("0x" + "11" * 32),
        account_address=mixed_case,
        vault_address=mixed_case,
        network=Network.MAINNET,
    )

    assert client._account_address == mixed_case.lower()
    assert client._vault_address == mixed_case.lower()

    with pytest.raises(ValueError, match="account_address"):
        ExchangeClient(
            cast(_HttpTransport, transport),
            Account.from_key("0x" + "11" * 32),
            account_address="invalid",
            vault_address=None,
            network=Network.MAINNET,
        )
    with pytest.raises(ValueError, match="vault_address"):
        ExchangeClient(
            cast(_HttpTransport, transport),
            Account.from_key("0x" + "11" * 32),
            account_address=ADDRESS,
            vault_address="invalid",
            network=Network.MAINNET,
        )


def test_exchange_client_is_transport_bound_and_url_is_read_only() -> None:
    transport = RecordingTransport(load_exchange_response("order_resting"))
    mainnet = build_exchange(transport)
    testnet = build_exchange(transport, network=Network.TESTNET)
    custom = build_exchange(
        transport,
        network=Network.TESTNET,
        exchange_url="https://provider.example/custom/exchange",
    )

    assert mainnet.exchange_url == Network.MAINNET.exchange_url
    assert testnet.exchange_url == Network.TESTNET.exchange_url
    assert custom.exchange_url == "https://provider.example/custom/exchange"
    with pytest.raises(AttributeError):
        custom.exchange_url = "https://other.example/exchange"  # type: ignore[misc]


async def test_batch_orders_sign_and_post_once_without_mutating_commands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = RecordingTransport(load_exchange_response("order_resting"))
    client = build_client(transport)
    monkeypatch.setattr(exchange_module, "time_ns", lambda: NONCE * 1_000_000)
    sign_calls = 0

    def spy_sign(
        account: LocalAccount,
        action: JsonObject,
        vault_address: str | None,
        nonce: int,
        signature_source: Literal["a", "b"],
        expires_after: int | None = None,
    ) -> Signature:
        nonlocal sign_calls
        sign_calls += 1
        return sign_exchange_action(
            account, action, vault_address, nonce, signature_source, expires_after
        )

    monkeypatch.setattr(exchange_module, "sign_exchange_action", spy_sign)
    orders = (
        order_request("BTC", True, 0.01, 100_000),
        order_request("ETH", False, 0.2, 2_000, ro=True),
    )
    builder = Builder("0xABCDEFabcdefABCDEFabcdefABCDEFabcdefABCD", 10)

    response = await client.place_orders(
        orders, grouping=OrderGrouping.NA, builder=builder, expires_after=NONCE + 1_000
    )

    assert response == load_exchange_response("order_resting")
    assert sign_calls == 1
    assert cast(StubInfo, client._info).market_info_calls == 1
    assert len(transport.requests) == 1
    url, envelope = transport.requests[0]
    assert url == Network.MAINNET.exchange_url
    action = cast(JsonObject, envelope["action"])
    assert action["grouping"] == "na"
    assert len(cast(list[JsonValue], action["orders"])) == 2
    assert action["builder"] == {
        "b": "0xabcdefabcdefabcdefabcdefabcdefabcdefabcd",
        "f": 10,
    }
    assert envelope["expiresAfter"] == NONCE + 1_000
    assert builder.address == "0xABCDEFabcdefABCDEFabcdefABCDEFabcdefABCD"


async def test_vault_target_is_signed_and_sent_with_l1_actions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = RecordingTransport(load_exchange_response("order_resting"))
    client = build_client(transport, vault_address=VAULT_ADDRESS)
    monkeypatch.setattr(exchange_module, "time_ns", lambda: NONCE * 1_000_000)
    signed_vaults: list[str | None] = []

    def spy_sign(
        account: LocalAccount,
        action: JsonObject,
        vault_address: str | None,
        nonce: int,
        signature_source: Literal["a", "b"],
        expires_after: int | None = None,
    ) -> Signature:
        signed_vaults.append(vault_address)
        return sign_exchange_action(
            account, action, vault_address, nonce, signature_source, expires_after
        )

    monkeypatch.setattr(exchange_module, "sign_exchange_action", spy_sign)

    await client.place_limit_order(order_request("BTC", True, 0.01, 100_000))

    assert signed_vaults == [VAULT_ADDRESS]
    assert transport.requests[0][1]["vaultAddress"] == VAULT_ADDRESS


async def test_root_scoped_actions_do_not_use_vault_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = RecordingTransport(DEFAULT_RESPONSE)
    client = build_exchange(transport, vault_address=VAULT_ADDRESS)
    monkeypatch.setattr(exchange_module, "time_ns", lambda: NONCE * 1_000_000)
    signed_vaults: list[str | None] = []

    def spy_sign(
        account: LocalAccount,
        action: JsonObject,
        vault_address: str | None,
        nonce: int,
        signature_source: Literal["a", "b"],
        expires_after: int | None = None,
    ) -> Signature:
        signed_vaults.append(vault_address)
        return sign_exchange_action(
            account, action, vault_address, nonce, signature_source, expires_after
        )

    monkeypatch.setattr(exchange_module, "sign_exchange_action", spy_sign)

    await client.set_referrer_code("referrer")
    await client.create_sub_account("sub-account")
    await client.vault_transfer(VAULT_ADDRESS, 1)
    await client.reserve_request_weight(10)
    await client.use_big_blocks(True)

    assert signed_vaults == [None, None, None, None, None]
    assert all(envelope["vaultAddress"] is None for _, envelope in transport.requests)


async def test_vault_target_uses_protocol_specific_transfer_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = RecordingTransport(DEFAULT_RESPONSE)
    client = build_client(transport, vault_address=VAULT_ADDRESS)
    monkeypatch.setattr(exchange_module, "time_ns", lambda: NONCE * 1_000_000)

    await client.exchange.usd_transfer(1.15, ADDRESS)
    assert transport.requests[-1][1]["vaultAddress"] == VAULT_ADDRESS

    await client.exchange.usd_class_transfer(1.15)
    class_transfer = transport.requests[-1][1]
    assert cast(JsonObject, class_transfer["action"])["amount"] == (
        f"1.15 subaccount:{VAULT_ADDRESS}"
    )
    assert class_transfer["vaultAddress"] is None

    await client.send_asset(
        "USOL", 1.15, ADDRESS, source_dex="", destination_dex="spot"
    )
    send_asset = transport.requests[-1][1]
    assert cast(JsonObject, send_asset["action"])["fromSubAccount"] == VAULT_ADDRESS
    assert send_asset["vaultAddress"] is None


async def test_send_asset_cannot_override_constructor_target() -> None:
    transport = RecordingTransport(DEFAULT_RESPONSE)
    client = build_client(transport, vault_address=VAULT_ADDRESS)

    with pytest.raises(TypeError):
        await client.send_asset(
            "USOL",
            1.15,
            ADDRESS,
            source_dex="",
            destination_dex="spot",
            from_sub_account="",  # type: ignore[unknown-argument]
        )

    assert transport.requests == []


async def test_market_order_reads_info_then_submits_directly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = RecordingTransport(load_exchange_response("order_filled"))
    client = build_client(
        transport,
        network=Network.TESTNET,
        exchange_url="https://provider.example/exchange",
    )
    info = cast(StubInfo, client._info)
    info.mids["BTC"] = 100.0
    monkeypatch.setattr(exchange_module, "time_ns", lambda: NONCE * 1_000_000)

    await client.place_market_order(
        order_request("BTC", True, 0.1, 0, is_market=True, slippage=0.05)
    )

    _, envelope = transport.requests[0]
    action = cast(JsonObject, envelope["action"])
    encoded = cast(list[JsonObject], action["orders"])[0]
    assert encoded["p"] == "105"
    assert envelope["signature"] == sign_exchange_action(
        client.exchange._account, action, None, NONCE, Network.TESTNET.signature_source
    )


async def test_market_orders_use_one_batched_mid_price_lookup() -> None:
    client = build_client(RecordingTransport(load_exchange_response("order_filled")))
    info = cast(StubInfo, client._info)

    await client.place_orders(
        (
            order_request("BTC", True, 0.01, 0, is_market=True),
            order_request("ETH", False, 0.1, 0, is_market=True),
        )
    )

    assert info.mid_price_batches == [("BTC", "ETH")]
    assert info.mid_price_calls == 0


async def test_cancel_and_modify_commands_encode_without_alias_wrappers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = RecordingTransport(load_exchange_response("cancel_success"))
    client = build_client(transport)
    monkeypatch.setattr(exchange_module, "time_ns", lambda: NONCE * 1_000_000)

    await client.cancel_orders((CancelOrder("BTC", 12), CancelOrder("ETH", 13)))
    cancel_action = cast(JsonObject, transport.requests[-1][1]["action"])
    assert cancel_action == {
        "type": "cancel",
        "cancels": [{"a": 0, "o": 12}, {"a": 1, "o": 13}],
    }

    await client.cancel_orders_by_cloid(
        (CancelByCloid("BTC", Cloid("0x" + "12" * 16)),)
    )
    cloid_action = cast(JsonObject, transport.requests[-1][1]["action"])
    assert cloid_action["type"] == "cancelByCloid"

    transport.response = load_exchange_response("order_resting")
    modify: ModifyOrderRequest = {
        "oid": 12,
        "coin": "BTC",
        "is_buy": False,
        "sz": 0.01,
        "px": 101_000,
    }
    await client.modify_orders((modify,))
    modify_action = cast(JsonObject, transport.requests[-1][1]["action"])
    assert modify_action["type"] == "batchModify"

    transport.response = {"status": "ok", "response": {"type": "default"}}
    response = await client.modify_order(modify)
    assert response == transport.response
    modify_action = cast(JsonObject, transport.requests[-1][1]["action"])
    assert modify_action["type"] == "modify"
    assert "modifies" not in modify_action


async def test_singular_cancel_and_trigger_actions_use_their_exact_contracts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = RecordingTransport(load_exchange_response("order_resting"))
    client = build_client(transport)
    monkeypatch.setattr(exchange_module, "time_ns", lambda: NONCE * 1_000_000)
    trigger = order_request("BTC", False, 0.01, 101_000)
    trigger["order_type"] = trigger_order_type(
        is_market=False, trigger_px="101000", tpsl=TriggerKind.TAKE_PROFIT
    )

    await client.place_trigger_order(trigger)
    assert cast(JsonObject, transport.requests[-1][1]["action"])["type"] == "order"

    transport.response = load_exchange_response("cancel_success")
    await client.cancel_order(CancelOrder("BTC", 12))
    assert transport.requests[-1][1]["action"] == {
        "type": "cancel",
        "cancels": [{"a": 0, "o": 12}],
    }

    cloid = Cloid("0x" + "12" * 16)
    await client.cancel_by_cloid(CancelByCloid("BTC", cloid))
    assert transport.requests[-1][1]["action"] == {
        "type": "cancelByCloid",
        "cancels": [{"asset": 0, "cloid": cloid}],
    }


async def test_fast_cancels_append_f_flag_last_and_omit_it_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = RecordingTransport(load_exchange_response("cancel_success"))
    client = build_client(transport)
    monkeypatch.setattr(exchange_module, "time_ns", lambda: NONCE * 1_000_000)
    cloid = Cloid("0x" + "12" * 16)

    await client.cancel_order(CancelOrder("BTC", 12), fast=True)
    action = cast(JsonObject, transport.requests[-1][1]["action"])
    assert action == {"type": "cancel", "cancels": [{"a": 0, "o": 12}], "f": True}
    assert list(action) == ["type", "cancels", "f"]

    await client.cancel_orders((CancelOrder("BTC", 12),), fast=True)
    action = cast(JsonObject, transport.requests[-1][1]["action"])
    assert list(action) == ["type", "cancels", "f"]
    assert action["f"] is True

    await client.cancel_by_cloid(CancelByCloid("BTC", cloid), fast=True)
    action = cast(JsonObject, transport.requests[-1][1]["action"])
    assert action == {
        "type": "cancelByCloid",
        "cancels": [{"asset": 0, "cloid": cloid}],
        "f": True,
    }
    assert list(action) == ["type", "cancels", "f"]

    await client.cancel_orders_by_cloid((CancelByCloid("BTC", cloid),), fast=True)
    action = cast(JsonObject, transport.requests[-1][1]["action"])
    assert list(action) == ["type", "cancels", "f"]

    await client.cancel_orders((CancelOrder("BTC", 12),), fast=False)
    assert "f" not in cast(JsonObject, transport.requests[-1][1]["action"])
    await client.cancel_orders_by_cloid((CancelByCloid("BTC", cloid),), fast=False)
    assert "f" not in cast(JsonObject, transport.requests[-1][1]["action"])


async def test_public_market_batch_uses_one_mid_lookup_and_one_post() -> None:
    transport = RecordingTransport(load_exchange_response("order_filled"))
    client = build_client(transport)
    info = cast(StubInfo, client._info)

    await client.place_orders(
        (
            order_request("BTC", True, 0.01, 0, is_market=True),
            order_request("ETH", False, 0.1, 0, is_market=True),
        )
    )

    assert info.mid_price_batches == [("BTC", "ETH")]
    assert len(transport.requests) == 1


async def test_order_kind_contradictions_fail_before_metadata_lookup() -> None:
    transport = RecordingTransport(load_exchange_response("order_resting"))
    client = build_client(transport)
    info = cast(StubInfo, client._info)
    market = order_request("BTC", True, 0.01, 100_000, is_market=True)
    trigger = order_request("BTC", False, 0.01, 101_000, is_market=True)
    trigger["order_type"] = trigger_order_type(
        is_market=True, trigger_px="101000", tpsl=TriggerKind.TAKE_PROFIT
    )

    with pytest.raises(ValueError, match="is_market=False"):
        await client.place_limit_order(market)
    with pytest.raises(ValueError, match="is_market=False"):
        await client.place_trigger_order(trigger)
    assert info.market_info_calls == 0
    assert transport.requests == []


async def test_twap_methods_accept_their_exact_response_kinds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = RecordingTransport(load_exchange_response("twap_order_running"))
    client = build_client(transport)
    monkeypatch.setattr(exchange_module, "time_ns", lambda: NONCE * 1_000_000)

    placed = await client.place_twap("BTC", True, 0.01, 5)

    assert placed == load_exchange_response("twap_order_running")
    action = cast(JsonObject, transport.requests[0][1]["action"])
    assert "details" not in action
    assert cast(StubInfo, client._info).mark_price_calls == []
    transport.response = load_exchange_response("twap_cancel_success")

    cancelled = await client.cancel_twap("BTC", 77738308)

    assert cancelled == load_exchange_response("twap_cancel_success")


@pytest.mark.parametrize(
    ("trigger_px", "stop_px", "expected_details", "expected_mark_calls"),
    [
        (63_000.0, 65_000.0, {"t": {"p": "63000", "a": False}, "s": "65000"}, ["BTC"]),
        (101_000.0, None, {"t": {"p": "101000", "a": True}, "s": None}, ["BTC"]),
        (100_000.0, None, {"t": {"p": "100000", "a": False}, "s": None}, ["BTC"]),
        (None, 99_000.0, {"t": None, "s": "99000"}, []),
    ],
)
async def test_twap_advanced_prices_encode_exact_details(
    monkeypatch: pytest.MonkeyPatch,
    trigger_px: float | None,
    stop_px: float | None,
    expected_details: JsonObject,
    expected_mark_calls: list[str],
) -> None:
    transport = RecordingTransport(load_exchange_response("twap_order_running"))
    client = build_client(transport)
    monkeypatch.setattr(exchange_module, "time_ns", lambda: NONCE * 1_000_000)

    await client.place_twap(
        "BTC", True, 0.01, 5, trigger_px=trigger_px, stop_px=stop_px
    )

    action = cast(JsonObject, transport.requests[0][1]["action"])
    assert action == {
        "type": "twapOrder",
        "twap": {"a": 0, "b": True, "s": "0.01", "r": False, "m": 5, "t": False},
        "details": expected_details,
    }
    details = cast(JsonObject, action["details"])
    assert tuple(details) == ("t", "s")
    trigger = details["t"]
    if trigger is not None:
        assert tuple(cast(JsonObject, trigger)) == ("p", "a")
    assert cast(StubInfo, client._info).mark_price_calls == expected_mark_calls


@pytest.mark.parametrize(
    ("trigger_px", "stop_px"),
    [
        (float("nan"), None),
        (-1.0, None),
        (0.01, None),
        (None, float("inf")),
        (None, -1.0),
        (None, 0.01),
    ],
)
async def test_twap_invalid_advanced_price_fails_before_signing(
    trigger_px: float | None, stop_px: float | None
) -> None:
    transport = RecordingTransport(load_exchange_response("twap_order_running"))
    client = build_client(transport)

    with pytest.raises(ValueError):
        await client.place_twap(
            "BTC", True, 0.01, 5, trigger_px=trigger_px, stop_px=stop_px
        )

    assert client.exchange._last_nonce == 0
    assert cast(StubInfo, client._info).mark_price_calls == []
    assert transport.requests == []


async def test_twap_mark_price_failure_prevents_signing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = RecordingTransport(load_exchange_response("twap_order_running"))
    client = build_client(transport)

    async def fail_mark_price(_coin: str) -> float:
        raise ProtocolError("mark unavailable")

    monkeypatch.setattr(client._info, "mark_price", fail_mark_price)

    with pytest.raises(ProtocolError, match="mark unavailable"):
        await client.place_twap("BTC", True, 0.01, 5, trigger_px=100_000.0)

    assert client.exchange._last_nonce == 0
    assert transport.requests == []


@pytest.mark.parametrize("mark_px", [float("nan"), float("inf"), 0.0, -1.0])
async def test_twap_invalid_mark_price_prevents_signing(mark_px: float) -> None:
    transport = RecordingTransport(load_exchange_response("twap_order_running"))
    client = build_client(transport)
    info = cast(StubInfo, client._info)
    info.mark_prices["BTC"] = mark_px

    with pytest.raises(ProtocolError, match="mark price"):
        await client.place_twap("BTC", True, 0.01, 5, trigger_px=100_000.0)

    assert client.exchange._last_nonce == 0
    assert transport.requests == []


async def test_twap_below_market_precision_fails_before_signing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = RecordingTransport(load_exchange_response("twap_order_running"))
    client = build_client(transport)
    sign_calls = 0

    def spy_sign(
        account: LocalAccount,
        action: JsonObject,
        vault_address: str | None,
        nonce: int,
        signature_source: Literal["a", "b"],
        expires_after: int | None = None,
    ) -> Signature:
        nonlocal sign_calls
        sign_calls += 1
        return sign_exchange_action(
            account, action, vault_address, nonce, signature_source, expires_after
        )

    monkeypatch.setattr(exchange_module, "sign_exchange_action", spy_sign)

    with pytest.raises(ValueError, match="order size is below market precision"):
        await client.place_twap("BTC", True, 0.000_001, 5)

    assert client.exchange._last_nonce == 0
    assert sign_calls == 0
    assert transport.requests == []


async def test_zero_size_twap_fails_before_signing() -> None:
    transport = RecordingTransport(load_exchange_response("twap_order_running"))
    client = build_client(transport)

    with pytest.raises(ValueError, match="TWAP size must be greater than zero"):
        await client.place_twap("BTC", True, 0.0, 5)

    assert client.exchange._last_nonce == 0
    assert transport.requests == []


async def test_spot_twap_rejects_reduce_only_before_signing() -> None:
    transport = RecordingTransport(load_exchange_response("twap_order_running"))
    client = build_client(transport)

    with pytest.raises(ValueError, match="spot orders cannot be reduce-only"):
        await client.place_twap("@182", False, 0.01, 5, reduce_only=True)

    assert client.exchange._last_nonce == 0
    assert transport.requests == []


async def test_user_signed_action_uses_network_not_custom_exchange_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = RecordingTransport(DEFAULT_RESPONSE)
    client = build_exchange(
        transport,
        network=Network.TESTNET,
        exchange_url="https://provider.example/custom/exchange",
    )
    monkeypatch.setattr(exchange_module, "time_ns", lambda: NONCE * 1_000_000)
    destination = "0x2222222222222222222222222222222222222222"

    await client.usd_transfer(12.349, destination)

    url, envelope = transport.requests[0]
    action = cast(JsonObject, envelope["action"])
    unsigned: JsonObject = {
        "type": "usdSend",
        "amount": "12.34",
        "destination": destination,
        "time": NONCE,
    }
    _, expected_signature = _sign_user_action(
        client._account, unsigned, _USD_SEND_SPEC, Network.TESTNET
    )
    assert url == "https://provider.example/custom/exchange"
    assert action == {
        **unsigned,
        "signatureChainId": "0x66eee",
        "hyperliquidChain": "Testnet",
    }
    assert envelope["signature"] == expected_signature


@pytest.mark.parametrize(
    ("vault_address", "expected_user"),
    [(None, ADDRESS), (VAULT_ADDRESS, VAULT_ADDRESS)],
)
async def test_user_abstraction_uses_constructor_owned_target(
    vault_address: str | None, expected_user: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = RecordingTransport(DEFAULT_RESPONSE)
    client = build_exchange(transport, vault_address=vault_address)
    monkeypatch.setattr(exchange_module, "time_ns", lambda: NONCE * 1_000_000)

    await client.user_dex_abstraction(enabled=True)
    await client.user_set_abstraction(UserAbstraction.UNIFIED_ACCOUNT)

    for _, envelope in transport.requests:
        action = cast(JsonObject, envelope["action"])
        assert action["user"] == expected_user
        assert envelope.get("vaultAddress") == vault_address


async def test_admin_actions_keep_action_fields_flat_and_exact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = RecordingTransport(DEFAULT_RESPONSE)
    client = build_client(transport)
    monkeypatch.setattr(exchange_module, "time_ns", lambda: NONCE * 1_000_000)

    await client.exchange.schedule_cancel()
    assert transport.requests[-1][1]["action"] == {"type": "scheduleCancel"}

    await client.update_leverage("BTC", 3, is_cross=False)
    assert transport.requests[-1][1]["action"] == {
        "type": "updateLeverage",
        "asset": 0,
        "isCross": False,
        "leverage": 3,
    }

    await client.update_isolated_margin("BTC", -1.15)
    assert transport.requests[-1][1]["action"] == {
        "type": "updateIsolatedMargin",
        "asset": 0,
        "isBuy": True,
        "ntli": -1_150_000,
    }

    agent = "0x3333333333333333333333333333333333333333"
    await client.exchange.approve_agent(agent)
    envelope = transport.requests[-1][1]
    wire = cast(JsonObject, envelope["action"])
    signing_action: JsonObject = {
        "type": "approveAgent",
        "agentAddress": agent,
        "agentName": "",
        "nonce": NONCE + 3,
    }
    _, expected_signature = _sign_user_action(
        client.exchange._account, signing_action, _APPROVE_AGENT_SPEC, Network.MAINNET
    )
    assert wire == {
        "type": "approveAgent",
        "agentAddress": agent,
        "nonce": NONCE + 3,
        "signatureChainId": "0x66eee",
        "hyperliquidChain": "Mainnet",
    }
    assert envelope["signature"] == expected_signature


async def test_admin_token_and_multisig_payloads_use_wire_precision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = RecordingTransport(DEFAULT_RESPONSE)
    client = build_client(transport)
    monkeypatch.setattr(exchange_module, "time_ns", lambda: NONCE * 1_000_000)

    await client.spot_transfer(
        "USOL", 1.234_567, "0x2222222222222222222222222222222222222222"
    )
    action = cast(JsonObject, transport.requests[-1][1]["action"])
    assert action["token"] == "USOL:0x1234"
    assert action["amount"] == "1.23456"

    await client.exchange.usd_transfer(
        1.15, "0x2222222222222222222222222222222222222222"
    )
    action = cast(JsonObject, transport.requests[-1][1]["action"])
    assert action["amount"] == "1.15"

    await client.exchange.withdraw(1.15, destination=ADDRESS)
    action = cast(JsonObject, transport.requests[-1][1]["action"])
    assert action["type"] == "withdraw3"
    assert action["destination"] == ADDRESS

    await client.exchange.staking_deposit(0.01)
    assert cast(JsonObject, transport.requests[-1][1]["action"])["type"] == "cDeposit"

    await client.exchange.staking_withdraw(0.01)
    assert cast(JsonObject, transport.requests[-1][1]["action"])["type"] == "cWithdraw"

    await client.exchange.token_delegate(ADDRESS, 0.01)
    assert cast(JsonObject, transport.requests[-1][1]["action"])["type"] == (
        "tokenDelegate"
    )

    users = (
        "0xbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
        "0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    )
    await client.exchange.convert_to_multi_sig_user(users, 2)
    action = cast(JsonObject, transport.requests[-1][1]["action"])
    assert action["signers"] == (
        '{"authorizedUsers": '
        '["0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", '
        '"0xbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"], '
        '"threshold": 2}'
    )


async def test_authorization_actions_keep_the_documented_wire_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = RecordingTransport(DEFAULT_RESPONSE)
    client = build_exchange(transport)
    monkeypatch.setattr(exchange_module, "time_ns", lambda: NONCE * 1_000_000)

    await client.approve_builder_fee(ADDRESS, 0.000_01)
    await client.agent_enable_dex_abstraction()
    await client.agent_set_abstraction(AgentAbstraction.UNIFIED_ACCOUNT)

    assert [request[1]["action"] for request in transport.requests] == [
        {
            "type": "approveBuilderFee",
            "maxFeeRate": "0.001%",
            "builder": ADDRESS,
            "nonce": NONCE,
            "signatureChainId": "0x66eee",
            "hyperliquidChain": "Mainnet",
        },
        {"type": "agentEnableDexAbstraction"},
        {"type": "agentSetAbstraction", "abstraction": "u"},
    ]


async def test_agent_send_asset_reuses_the_envelope_nonce(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = RecordingTransport(DEFAULT_RESPONSE)
    client = build_client(transport, vault_address=VAULT_ADDRESS)
    monkeypatch.setattr(exchange_module, "time_ns", lambda: NONCE * 1_000_000)

    await client.agent_send_asset(
        "USOL",
        1.234_567,
        ADDRESS,
        source_dex="spot",
        destination_dex="xyz",
        expires_after=NONCE + 1_000,
    )

    envelope = transport.requests[-1][1]
    assert envelope["action"] == {
        "type": "agentSendAsset",
        "destination": ADDRESS,
        "sourceDex": "spot",
        "destinationDex": "xyz",
        "token": "USOL:0x1234",
        "amount": "1.23456",
        "fromSubAccount": VAULT_ADDRESS,
        "nonce": NONCE,
    }
    assert envelope["nonce"] == NONCE
    assert envelope["vaultAddress"] == VAULT_ADDRESS
    assert envelope["expiresAfter"] == NONCE + 1_000


async def test_send_to_evm_with_data_uses_the_documented_typed_action(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = RecordingTransport(DEFAULT_RESPONSE)
    client = build_client(transport, network=Network.TESTNET)
    monkeypatch.setattr(exchange_module, "time_ns", lambda: NONCE * 1_000_000)

    await client.send_to_evm_with_data(
        "USOL",
        1.234_567,
        ADDRESS,
        source_dex="spot",
        address_encoding="hex",
        destination_chain_id=42161,
        gas_limit=200_000,
        data="0x1234",
    )

    envelope = transport.requests[-1][1]
    assert envelope["action"] == {
        "type": "sendToEvmWithData",
        "token": "USOL:0x1234",
        "amount": "1.23456",
        "sourceDex": "spot",
        "destinationRecipient": ADDRESS,
        "addressEncoding": "hex",
        "destinationChainId": 42161,
        "gasLimit": 200_000,
        "data": "0x1234",
        "nonce": NONCE,
        "signatureChainId": "0x66eee",
        "hyperliquidChain": "Testnet",
    }
    assert envelope["nonce"] == NONCE


async def test_l1_transfer_and_outcome_actions_match_the_wire_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = RecordingTransport(DEFAULT_RESPONSE)
    client = build_exchange(transport)
    monkeypatch.setattr(exchange_module, "time_ns", lambda: NONCE * 1_000_000)

    await client.hip3_liquidator_transfer("xyz", 1_000, is_deposit=True)
    await client.split_outcome(1, 10)
    await client.merge_outcome(2)
    await client.merge_question(3, 5.25)
    await client.negate_outcome(3, 2, 1.5)

    assert [request[1]["action"] for request in transport.requests] == [
        {
            "type": "hip3LiquidatorTransfer",
            "dex": "xyz",
            "ntl": 1_000_000_000,
            "isDeposit": True,
        },
        {"type": "userOutcome", "splitOutcome": {"outcome": 1, "amount": "10"}},
        {"type": "userOutcome", "mergeOutcome": {"outcome": 2, "amount": None}},
        {"type": "userOutcome", "mergeQuestion": {"question": 3, "amount": "5.25"}},
        {
            "type": "userOutcome",
            "negateOutcome": {"question": 3, "outcome": 2, "amount": "1.5"},
        },
    ]


async def test_small_admin_actions_stay_flat_and_preserve_explicit_noop_nonce(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = RecordingTransport(DEFAULT_RESPONSE)
    client = build_exchange(transport)
    monkeypatch.setattr(exchange_module, "time_ns", lambda: NONCE * 1_000_000)

    await client.noop(NONCE - 1)
    await client.vote_risk_free_rate(0.04)
    await client.authorize_aqav2_role(42, "technical")
    await client.claim_rewards()

    assert transport.requests[0][1]["nonce"] == NONCE - 1
    assert [request[1]["action"] for request in transport.requests] == [
        {"type": "noop"},
        {"type": "validatorL1Stream", "riskFreeRate": "0.04"},
        {"type": "authorizeAqav2Role", "token": 42, "role": "technical"},
        {"type": "claimRewards"},
    ]


@pytest.mark.parametrize("amount", [999, 1_000.000_001])
async def test_hip3_liquidator_transfer_rejects_invalid_notional(amount: float) -> None:
    transport = RecordingTransport(DEFAULT_RESPONSE)
    client = build_exchange(transport)

    with pytest.raises(ValueError, match="multiple of 1000"):
        await client.hip3_liquidator_transfer("xyz", amount)

    assert transport.requests == []


# Prepared actions and caller-chosen nonces.

PREPARED_NONCE = NONCE + 123_456


class _FailingTransport:
    def __init__(self, error: Exception) -> None:
        self.error = error
        self.requests: list[tuple[str, JsonObject]] = []

    async def post_json(self, url: str, payload: JsonObject) -> JsonValue:
        self.requests.append((url, deepcopy(payload)))
        raise self.error


@pytest.mark.parametrize("vault_address", [None, VAULT_ADDRESS])
@pytest.mark.parametrize(
    "workflow",
    [
        "place_orders",
        "market_orders",
        "cancel_orders",
        "fast_cancel_orders",
        "cancel_orders_by_cloid",
        "update_leverage",
    ],
)
async def test_prepared_send_matches_the_existing_write_byte_for_byte(
    monkeypatch: pytest.MonkeyPatch, workflow: str, vault_address: str | None
) -> None:
    """prepare_* plus send_prepared(nonce=N) equals the old method at clock N."""
    monkeypatch.setattr(exchange_module, "time_ns", lambda: NONCE * 1_000_000)
    cloid = Cloid.from_int(7)
    orders = (
        order_request("BTC", True, 0.0123456, 95_123.456),
        order_request("ETH", False, 0.2, 2_000, ro=True),
    )
    markets = (
        order_request("BTC", True, 0.01, 0, is_market=True),
        order_request("ETH", False, 0.5, 0, is_market=True, slippage=0.01),
    )
    builder = Builder("0xABCDEFabcdefABCDEFabcdefABCDEFabcdefABCD", 10)
    cancels = (CancelOrder("BTC", 11), CancelOrder("ETH", 12))
    cloid_cancels = (CancelByCloid("BTC", cloid), CancelByCloid("@182", cloid))
    response = (
        load_exchange_response("order_resting")
        if workflow in {"place_orders", "market_orders"}
        else DEFAULT_RESPONSE
        if workflow == "update_leverage"
        else load_exchange_response("cancel_success")
    )

    old_transport = RecordingTransport(response)
    old = build_client(old_transport, vault_address=vault_address)
    new_transport = RecordingTransport(response)
    new = build_client(new_transport, vault_address=vault_address)

    if workflow == "place_orders":
        old_result = await old.place_orders(
            orders, builder=builder, expires_after=NONCE + 5
        )
        prepared_orders = await new.prepare_orders(orders, builder=builder)
        new_result = await new.send_prepared(
            prepared_orders, nonce=NONCE, expires_after=NONCE + 5
        )
    elif workflow == "market_orders":
        old_result = await old.place_orders(markets)
        new_result = await new.send_prepared(
            await new.prepare_orders(markets), nonce=NONCE
        )
    elif workflow == "cancel_orders":
        old_result = await old.cancel_orders(cancels)
        new_result = await new.send_prepared(
            await new.prepare_cancels(cancels), nonce=NONCE
        )
    elif workflow == "fast_cancel_orders":
        old_result = await old.cancel_orders(cancels, fast=True, expires_after=NONCE)
        new_result = await new.send_prepared(
            await new.prepare_cancels(cancels, fast=True),
            nonce=NONCE,
            expires_after=NONCE,
        )
    elif workflow == "cancel_orders_by_cloid":
        old_result = await old.cancel_orders_by_cloid(cloid_cancels, fast=True)
        new_result = await new.send_prepared(
            await new.prepare_cancels_by_cloid(cloid_cancels, fast=True), nonce=NONCE
        )
    else:
        old_result = await old.update_leverage("ETH", 7, is_cross=False)
        new_result = await new.send_prepared(
            await new.prepare_update_leverage("ETH", 7, is_cross=False), nonce=NONCE
        )

    assert len(old_transport.requests) == len(new_transport.requests) == 1
    old_url, old_payload = old_transport.requests[0]
    new_url, new_payload = new_transport.requests[0]
    assert new_url == old_url
    assert json.dumps(new_payload) == json.dumps(old_payload)
    assert new_result == old_result


@pytest.fixture
def fixed_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the exchange clock to NONCE milliseconds."""
    monkeypatch.setattr(exchange_module, "time_ns", lambda: NONCE * 1_000_000)


@pytest.mark.usefixtures("fixed_clock")
async def test_passed_nonce_is_the_one_signed_and_sent() -> None:
    """send_prepared signs and sends the caller's nonce, not the clock."""
    transport = RecordingTransport(load_exchange_response("order_resting"))
    client = build_client(transport)
    prepared = await client.prepare_orders((order_request("BTC", True, 0.01, 100_000),))

    await client.exchange.send_prepared(prepared, nonce=PREPARED_NONCE)

    _, envelope = transport.requests[0]
    assert envelope["nonce"] == PREPARED_NONCE
    expected = sign_exchange_action(
        Account.from_key("0x" + "11" * 32),
        cast(JsonObject, prepared.action),
        None,
        PREPARED_NONCE,
        "a",
        None,
    )
    assert envelope["signature"] == expected
    # Later clock-based nonces from the same client stay above it.
    assert client.exchange.next_nonce() == PREPARED_NONCE + 1
    assert client.exchange.next_nonce() == PREPARED_NONCE + 2


@pytest.mark.usefixtures("fixed_clock")
def test_next_nonce_follows_the_client_clock_and_never_repeats() -> None:
    """next_nonce is the clock, then strictly increasing within a millisecond."""
    client = build_exchange(RecordingTransport(DEFAULT_RESPONSE))

    assert [client.next_nonce() for _ in range(3)] == [NONCE, NONCE + 1, NONCE + 2]


@pytest.mark.usefixtures("fixed_clock")
async def test_send_prepared_with_cold_metadata_makes_one_request_and_no_rounding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cold client sends a prepared action as-is, in exactly one request."""
    import async_hyperliquid._internal.encoding as encoding_module
    from async_hyperliquid.exchange import PreparedAction
    from async_hyperliquid.types import PlaceOrderResponse, TimeInForce
    from async_hyperliquid.types.exchange import OrderAction

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("send_prepared must not round")

    monkeypatch.setattr(encoding_module, "_normalize_price", forbidden)
    monkeypatch.setattr(encoding_module, "_normalize_size", forbidden)
    transport = RecordingTransport(load_exchange_response("order_resting"))
    client = AsyncHyperliquid(ADDRESS, "0x" + "11" * 32)
    client._transport = cast(_HttpTransport, transport)
    client.info._transport = cast(_HttpTransport, transport)
    client.exchange._transport = cast(_HttpTransport, transport)
    action: OrderAction = {
        "type": "order",
        "orders": [
            {
                "a": 0,
                "b": True,
                "p": "95123.456789",
                "s": "0.0123456789",
                "r": False,
                "t": {"limit": {"tif": TimeInForce.GTC.value}},
            }
        ],
        "grouping": "na",
    }
    prepared = PreparedAction[PlaceOrderResponse](
        deepcopy(action), "order", Network.MAINNET, None, ADDRESS
    )
    assert client.info._metadata is None

    response = await client.send_prepared(prepared, nonce=PREPARED_NONCE)

    assert response == load_exchange_response("order_resting")
    assert len(transport.requests) == 1
    url, envelope = transport.requests[0]
    assert url == Network.MAINNET.exchange_url
    assert envelope["action"] == action
    assert client.info._metadata is None


DAY_MS = 86_400_000


@pytest.mark.usefixtures("fixed_clock")
@pytest.mark.parametrize(
    ("nonce", "error"),
    [
        (-1, ValueError),
        (1 << 64, ValueError),
        (NONCE - 2 * DAY_MS, ValueError),
        (NONCE + DAY_MS, ValueError),
        (NONCE * 1_000, ValueError),  # microseconds by mistake
        (NONCE // 1_000, ValueError),  # seconds by mistake
        (True, TypeError),
        (float(NONCE), TypeError),
    ],
)
async def test_send_prepared_rejects_invalid_nonces_before_signing(
    monkeypatch: pytest.MonkeyPatch, nonce: int, error: type[Exception]
) -> None:
    """An invalid nonce fails before signing, sends nothing, moves no state."""
    transport = RecordingTransport(DEFAULT_RESPONSE)
    client = build_client(transport)
    prepared = await client.prepare_update_leverage("BTC", 3)

    def no_signing(*args: object, **kwargs: object) -> None:
        raise AssertionError("must not sign")

    monkeypatch.setattr(exchange_module, "sign_exchange_action", no_signing)
    with pytest.raises(error):
        await client.send_prepared(prepared, nonce=nonce)

    assert transport.requests == []
    assert client.exchange._last_nonce == 0
    assert client.exchange.next_nonce() == NONCE


@pytest.mark.usefixtures("fixed_clock")
@pytest.mark.parametrize("nonce", [NONCE - 2 * DAY_MS + 1, NONCE + DAY_MS - 1, NONCE])
async def test_send_prepared_accepts_the_window_edges(nonce: int) -> None:
    """Nonces just inside (now - 2 days, now + 1 day) are sent."""
    transport = RecordingTransport(DEFAULT_RESPONSE)
    client = build_client(transport)

    await client.send_prepared(
        await client.prepare_update_leverage("BTC", 3), nonce=nonce
    )

    assert transport.requests[0][1]["nonce"] == nonce


@pytest.mark.usefixtures("fixed_clock")
async def test_a_failed_signing_does_not_advance_the_nonce(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The client's nonce sequence moves only after signing succeeded."""
    transport = RecordingTransport(DEFAULT_RESPONSE)
    client = build_client(transport)
    prepared = await client.prepare_update_leverage("BTC", 3)

    def failing_sign(*args: object, **kwargs: object) -> None:
        raise OverflowError("signing failed")

    monkeypatch.setattr(exchange_module, "sign_exchange_action", failing_sign)
    with pytest.raises(OverflowError):
        await client.send_prepared(prepared, nonce=NONCE + DAY_MS - 1)

    assert transport.requests == []
    assert client.exchange.next_nonce() == NONCE


@pytest.mark.usefixtures("fixed_clock")
@pytest.mark.parametrize(
    ("network", "vault_address", "message"),
    [(Network.TESTNET, None, "network"), (Network.MAINNET, VAULT_ADDRESS, "vault")],
)
async def test_send_prepared_refuses_a_client_it_was_not_prepared_for(
    network: Network, vault_address: str | None, message: str
) -> None:
    """A prepared action only goes out on its own network and account."""
    preparer = build_client(RecordingTransport(DEFAULT_RESPONSE))
    prepared = await preparer.prepare_update_leverage("BTC", 3)
    assert (prepared.network, prepared.vault_address) == (Network.MAINNET, None)
    transport = RecordingTransport(DEFAULT_RESPONSE)
    sender = build_client(transport, network=network, vault_address=vault_address)

    with pytest.raises(ValueError, match=message):
        await sender.send_prepared(prepared, nonce=NONCE)

    assert transport.requests == []
    assert sender.exchange.next_nonce() == NONCE


OTHER_ADDRESS = "0x4444444444444444444444444444444444444444"


def build_client_for(
    transport: RecordingTransport, account_address: str, signing_key: str
) -> AsyncHyperliquid:
    """Like ``build_client``, for another account or signing key."""
    client = AsyncHyperliquid(account_address, signing_key)
    client._transport = cast(_HttpTransport, transport)
    client._info = cast(InfoClient, StubInfo())
    client.exchange._transport = cast(_HttpTransport, transport)
    return client


@pytest.mark.usefixtures("fixed_clock")
async def test_every_prepare_method_records_the_account() -> None:
    """Each prepared action names the account of the client that built it."""
    client = build_client_for(
        RecordingTransport(DEFAULT_RESPONSE), OTHER_ADDRESS, "0x" + "11" * 32
    )
    prepared = (
        await client.prepare_orders((order_request("BTC", True, 0.01, 100_000),)),
        await client.prepare_cancels((CancelOrder("BTC", 1),)),
        await client.prepare_cancels_by_cloid(
            (CancelByCloid("BTC", Cloid("0x" + "ab" * 16)),)
        ),
        await client.prepare_update_leverage("BTC", 3),
    )

    assert {action.account_address for action in prepared} == {OTHER_ADDRESS}


@pytest.mark.usefixtures("fixed_clock")
async def test_send_prepared_refuses_another_account_before_signing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Same network, no vault, different account: refused, nothing signed."""
    preparer = build_client(RecordingTransport(DEFAULT_RESPONSE))
    prepared = await preparer.prepare_update_leverage("BTC", 3)
    transport = RecordingTransport(DEFAULT_RESPONSE)
    sender = build_client_for(transport, OTHER_ADDRESS, "0x" + "11" * 32)
    assert sender.exchange._network is preparer.exchange._network
    assert sender.exchange._vault_address is None

    def no_signing(*args: object, **kwargs: object) -> None:
        raise AssertionError("signed an action for another account")

    monkeypatch.setattr(exchange_module, "sign_exchange_action", no_signing)
    with pytest.raises(ValueError, match="different account"):
        await sender.send_prepared(prepared, nonce=NONCE + 5)

    assert transport.requests == []
    assert sender.exchange.next_nonce() == NONCE


@pytest.mark.usefixtures("fixed_clock")
async def test_send_prepared_accepts_the_same_account_with_another_key() -> None:
    """The binding is to the account, so an agent key of it may send."""
    preparer = build_client(RecordingTransport(DEFAULT_RESPONSE))
    prepared = await preparer.prepare_update_leverage("BTC", 3)
    transport = RecordingTransport(DEFAULT_RESPONSE)
    sender = build_client_for(transport, ADDRESS, "0x" + "22" * 32)

    await sender.send_prepared(prepared, nonce=NONCE)

    assert transport.requests[0][1]["nonce"] == NONCE


@pytest.mark.usefixtures("fixed_clock")
async def test_vault_prepared_action_records_and_sends_its_vault() -> None:
    """A vault client's prepared action carries and signs for that vault."""
    transport = RecordingTransport(DEFAULT_RESPONSE)
    client = build_client(transport, vault_address=VAULT_ADDRESS)
    prepared = await client.prepare_update_leverage("BTC", 3)

    await client.send_prepared(prepared, nonce=NONCE)

    assert prepared.vault_address == VAULT_ADDRESS
    assert transport.requests[0][1]["vaultAddress"] == VAULT_ADDRESS


async def test_prepare_methods_validate_before_any_lookup() -> None:
    """Empty batches and bad leverage fail like the existing methods do."""
    client = build_client(RecordingTransport(DEFAULT_RESPONSE))

    with pytest.raises(ValueError, match="orders must not be empty"):
        await client.prepare_orders(())
    with pytest.raises(ValueError, match="orders must not be empty"):
        await client.prepare_cancels(())
    with pytest.raises(ValueError, match="orders must not be empty"):
        await client.prepare_cancels_by_cloid(())
    with pytest.raises(ValueError, match="leverage must be greater than zero"):
        await client.prepare_update_leverage("BTC", 0)
    assert cast(StubInfo, client._info).market_info_calls == 0


@pytest.mark.usefixtures("fixed_clock")
async def test_send_prepared_failure_after_signing_carries_the_passed_nonce() -> None:
    """Post-signing failures are wrapped as before, with the caller's nonce."""
    from async_hyperliquid.errors import (
        HttpError,
        IndeterminateActionError,
        TransportPhase,
    )

    rejection = HttpError(429, phase=TransportPhase.REJECTED, body=b"rate limited")
    transport = _FailingTransport(rejection)
    client = build_client(cast(RecordingTransport, transport))
    prepared = await client.prepare_cancels((CancelOrder("BTC", 1),))

    with pytest.raises(IndeterminateActionError) as caught:
        await client.send_prepared(prepared, nonce=PREPARED_NONCE)

    assert len(transport.requests) == 1
    assert caught.value.nonce == PREPARED_NONCE
    assert caught.value.action_type == "cancel"
    assert caught.value.phase is TransportPhase.REJECTED
    assert (caught.value.status, caught.value.body) == (429, b"rate limited")
    assert caught.value.__context__ is rejection
    assert caught.value.__cause__ is None
    # The nonce was signed, so the client's own sequence moved past it.
    assert client.exchange.next_nonce() == PREPARED_NONCE + 1
