# Async Hyperliquid

[![CI](https://github.com/owlyfi/async-hyperliquid/actions/workflows/ci.yml/badge.svg)](https://github.com/owlyfi/async-hyperliquid/actions/workflows/ci.yml)
[![Documentation Status](https://readthedocs.org/projects/async-hyperliquid/badge/?version=latest)](https://async-hyperliquid.readthedocs.io/en/latest/)
[![PyPI](https://img.shields.io/pypi/v/async-hyperliquid.svg?v=1.4.0)](https://pypi.org/project/async-hyperliquid/)

`async-hyperliquid` is a typed, asynchronous Python client for the Hyperliquid
REST API. It provides credential-free market and account queries through
`InfoClient`, plus authenticated order workflows through `AsyncHyperliquid`.
The client uses `aiohttp`, keeps protocol-shaped responses as `TypedDict`, and
supports explicit mainnet and testnet routing.

## Installation

```bash
pip install async-hyperliquid
```

### Python 3.14

`coincurve`, the fast secp256k1 backend, has no Python 3.14 wheel on PyPI yet,
so it is not installed there. Signing still works and produces the same
signatures, but it falls back to pure Python: a few milliseconds per action
instead of a fraction of one, and it blocks the event loop meanwhile. Check
which backend is in use:

```bash
python -c "from eth_keys import keys; print(type(keys.backend).__name__)"
```

`CoinCurveECCBackend` is the fast one, `NativeECCBackend` the fallback. An
application that signs on Python 3.14 should add a `coincurve` build for 3.14
to its own dependencies; it is picked up automatically.

## Read market data

```python
import asyncio

from async_hyperliquid import InfoClient
from async_hyperliquid.types import Network


async def main() -> None:
    async with InfoClient(network=Network.MAINNET) as client:
        print(await client.mid_price("BTC"))


asyncio.run(main())
```

## Place a testnet order

Use a dedicated API-wallet key and start on testnet. This submits a signed
market order.

```python
import asyncio
import os

from async_hyperliquid import AsyncHyperliquid
from async_hyperliquid.types import Network


async def main() -> None:
    async with AsyncHyperliquid(
        os.environ["HL_ACCOUNT_ADDRESS"],
        os.environ["HL_SIGNING_KEY"],
        network=Network.TESTNET,
    ) as client:
        result = await client.place_order("BTC", True, 0.001, 0, is_market=True)
        if result["status"] == "err":
            raise RuntimeError(result["response"])
        status = result["response"]["data"]["statuses"][0]
        if isinstance(status, dict) and "error" in status:
            raise RuntimeError(status["error"])
        print(status)


asyncio.run(main())
```

Learn more in the [Read the Docs documentation](https://async-hyperliquid.readthedocs.io/en/latest/),
[API reference](https://async-hyperliquid.readthedocs.io/en/latest/reference/index.html),
[migration guide](https://async-hyperliquid.readthedocs.io/en/latest/migration-0.5-to-1.0.html),
[changelog](CHANGELOG.md), and [license](LICENSE).

## Benchmarks

The overall signing benchmark values below are from a parity-gated `1.0.0rc1`
local CPU reference run. They are not network latency or exchange throughput.
See the detailed [benchmarks/README.md](benchmarks/README.md) manual for the
full methodology, parity gate, and per-operation results.

<!-- signing-benchmark:overall:start -->
| Library | Geometric-mean throughput | Relative to SDK |
|---|---:|---:|
| async-hyperliquid | 24,641 ops/s | 1.460x |
| Official SDK | 16,874 ops/s | 1.000x |
| CCXT | 803 ops/s | 0.0476x |

The geometric mean gives each of the five operations equal weight, preventing
the faster `action_hash` workload from dominating the score.
<!-- signing-benchmark:overall:end -->
