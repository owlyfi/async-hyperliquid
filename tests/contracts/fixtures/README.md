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

The v1.3.0 baseline for every public write method, used by
`tests/unit/test_write_wire_compat.py` to prove that a caller passing none of
the 1.4.0 arguments sends the same bytes and sees the same results and
exceptions. It was produced by `tests/unit/write_wire.py`, which drives a real
`AsyncHyperliquid` (real transport and signing, fixed clock for the nonce, a
throwaway test key) against a local aiohttp test server serving synthetic
metadata. No exchange endpoint is contacted.

For each success scenario it records each Exchange request body exactly as the
server received it, the sorted Info request bodies and the returned value. For
each failure scenario (refused connect, read timeout after the write, dropped
connection, 422 and 500 with a body, invalid JSON, and an unknown coin before
signing) it records the exception type, message, `__cause__`/`__context__` chain
and `__suppress_context__`, and how many Exchange requests were sent.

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
