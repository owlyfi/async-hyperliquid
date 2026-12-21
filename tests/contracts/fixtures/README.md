# Hyperliquid wire fixtures

These files freeze the raw JSON shapes used by the 0.5.1 client before the v1
type migration. They are intentionally JSON, not model instances.

The core order, cancel, mids, open-orders, fills, rate-limit, L2-book, candle,
metadata, account-state, funding, spot and staking examples come from the
official Hyperliquid Info and Exchange endpoint documentation as captured on
2026-07-29. Less common response fields are completed from the existing 0.5.1
wire `TypedDict` contracts. Empty collections and nullable values are retained
when the endpoint legitimately permits them.

- https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint
- https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint/perpetuals
- https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint/spot
- https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/exchange-endpoint

Fixtures are contract examples, not live test credentials or replayable signed
requests.

The `extraAgents` example was added on 2026-09-14 from owly-be's
`src/owly/utils/hl_info.py:get_extra_agents` and the official Python SDK's
`Info.extra_agents` contract (`name`, `address`, and integer `validUntil`).
Its wallet address and timestamp are synthetic.

## `v1.3.0-write-wire.json`

The v1.3.0 baseline used by `tests/unit/test_write_wire_compat.py` to prove
that a caller passing none of the 1.4.0 arguments sends the same bytes and sees
the same results and exceptions. It was produced by `tests/unit/write_wire.py`,
which drives a real `AsyncHyperliquid` (real transport and signing, fixed clock
for the nonce, a throwaway test key) against a local aiohttp test server
serving synthetic metadata. No exchange endpoint and no external host is
contacted.

Success scenarios (74) call every public write coroutine that v1.3.0 has on
`AsyncHyperliquid` (25) and on `ExchangeClient` (28), several with variants
(vault, builder, expiry, market orders, TP/SL, spot, explicit nonce);
`test_baseline_covers_every_public_write_method` fails if one is missing. For
each it records every Exchange request body exactly as the server received it,
the sorted Info request bodies, and the returned value.

Failure scenarios (24) cover: refused connect (three methods), DNS failure,
TLS failure, connect timeout, read timeout after the write, connection dropped
after the write, HTTP 422, 429, 500 and 302 replies, invalid JSON, valid JSON
with the wrong structure, an Info HTTP 500 before signing, and an unknown coin
before signing. For each it records the exception type, message, `args`
(except for `OSError` and aiohttp exceptions, whose arguments embed ephemeral
ports), the `__cause__`/`__context__` chain three levels deep with
`__suppress_context__`, and how many Exchange requests were sent. DNS failure
and connect timeout use an in-process resolver; TLS failure aims an `https`
URL at the plain local server.

Invalid-input scenarios (22) pass inputs that v1.3.0 rejects before signing:
empty batches, mixed spot and perpetual orders, a one-order `normalTpsl`
group, a negative price, out-of-range slippage, a builder fee above the
maximum, unknown coins (place, cancel, cancel by cloid, leverage), the
wrong order kind for `place_limit_order`, `place_trigger_order` and
`place_market_order`, zero and negative leverage, an empty modify batch, a
negative modify oid, zero TWAP minutes, a negative `schedule_cancel` time and
a negative `noop` nonce. For each it records the exception (as above), every
Info and Exchange request sent, and the client's last nonce, so a check that
moves after a metadata read or a nonce draw is detected.

Sequence scenarios (2, without and with a vault) run thirteen writes on one
client: place, cancel, an invalid input, cancel by cloid, another invalid
input, update leverage, a market order, `noop` with an explicit nonce, place,
modify, a user-signed USD transfer, a fast cancel and `schedule_cancel`. They
record every request body in order, so the nonce each write drew is fixed,
plus the results and the client's last nonce.

`submit_action_calls` records, for each success scenario, how many times the
private `ExchangeClient._submit_action` was called. Every L1 write went through
it in v1.3.0, and tests patch it to intercept writes; the count is 1 for every
L1 write and 0 for user-signed actions.

Not covered: Info read methods (only the Info requests made by write methods
are recorded), behaviour with a caller-supplied `ClientSession`, concurrent
writes, cancellation of a write in progress, and inputs beyond the listed
scenarios.

It was captured from the v1.3.0 source, commit
`8c437c6937ab4612f447bb0859f9316bb0549d62`, on 2026-12-21 (Python 3.12, the
locked aiohttp 3.14.3). To reproduce it from that source:

```bash
base="$(mktemp -d)"
git archive 8c437c6937ab4612f447bb0859f9316bb0549d62 src | tar -x -C "$base"
PYTHONPATH="$base/src" uv run python -m tests.unit.write_wire \
  --output "$base/v1.3.0-write-wire.json"
cmp "$base/v1.3.0-write-wire.json" tests/contracts/fixtures/v1.3.0-write-wire.json
```

The command prints which `async_hyperliquid` it imported; it must be the one
under `$base/src`. Never regenerate this file from a newer source: it is the
baseline that newer sources are compared against.
