# Benchmarks

## Live Exchange benchmark

This benchmark submits real BTC perpetual orders to Hyperliquid testnet. The
publishable suite measures concurrent `async-hyperliquid` cancellation by
order ID (OID) and client order ID (CLOID). It never targets mainnet, but it
requires a funded testnet subaccount and should be treated as a live trading
program. The `providers` and `all` commands remain available only for
diagnostics; their reports are unpublishable.

Each logical round fetches one mid-price snapshot and places 20 unique ALO
orders in one batch: ten buys at `mid * 0.90` and ten sells at `mid * 1.10`,
each approximately 11 USDC after exchange size rounding. All 20 responses must
be `resting`. The runner splits them into balanced ten-order OID and CLOID
groups, creates 20 independent single-order cancellation tasks (ten per
method), and releases them simultaneously through a shared async start gate.
Each method receives five buys and five sells; pair assignment and task launch
slots swap every logical round for fairness.

A fill, rejection, malformed response, rate-limit response, unsuccessful
cancellation, or cleanup failure invalidates the whole run. Measured failures
are never retried or dropped.

### Safety prerequisites

Install the locked opt-in dependencies:

```bash
uv sync --frozen --group benchmark
```

Create `.env.local` in the repository root with testnet-only credentials:

```dotenv
IS_MAINNET=false
HL_ADDR=0x_master_account
HL_AK=0x_api_wallet
HL_SK=0x_api_wallet_private_key
HL_SUB=0x_execution_subaccount
```

`HL_SK` must derive `HL_AK`; the API wallet and subaccount must both belong to
`HL_ADDR`. The runner validates those roles before submitting an order. Do not
run another process with the same API-wallet key: Exchange nonces are local to
one client owner and concurrent submissions can make the run invalid. Verify
that the testnet subaccount has adequate available margin and no unrelated
open orders before starting.

The runner loads `.env.local` without overriding environment variables already
set by the shell. Credentials, addresses, OIDs, CLOIDs, signatures, request
bodies, and response bodies are excluded from every persisted artifact.

### Reproducible commands

Use a fresh output directory for every run. The default, publishable shape is
three untallied warmups followed by 30 measured rounds with 250 ms reserved per
REST weight:

```bash
uv run --frozen --group benchmark python benchmarks/live_exchange.py cancel-id \
  --output-dir /tmp/hl-live-default
```

The provider commands are retained for diagnostics, but their reports cannot
be published:

```bash
uv run --frozen --group benchmark python benchmarks/live_exchange.py cancel-id \
  --output-dir /tmp/hl-live-cancel-id

uv run --frozen --group benchmark python benchmarks/live_exchange.py providers \
  --output-dir /tmp/hl-live-providers
```

`--rounds`, `--warmups`, and `--interval-ms` may be changed for smoke runs;
`--interval-ms` cannot be lower than 250. Only a complete `cancel-id` report
with the exact defaults, clean revision, locked library versions, successful
cleanup, and exactly 300 samples for each method can update committed results.

### Rate-limit budget

Hyperliquid documents a 1,200 REST-weight/minute IP limit. One round reserves
weight 2 for the mid snapshot, weight 1 for the one 20-order placement batch,
and weight 20 once before the concurrent cancellation burst: 23 weight total.
The global pacer reserves at least 250 ms for every unit of request weight,
limiting the controlled workload to 240 weight/minute, or 20% of the documented
IP allowance. The default 33-round run reserves 759 weight. Its reserved
next-start horizon is about 189.75 seconds; in a zero-network model the final
burst can launch at about 184.75 seconds, and completion then includes the
final request latency.
It places about 660 testnet orders including warmups. Metadata and role
validation happen before timing and use the remaining headroom; avoid any other
traffic from the same public IP while collecting a report. See the
[official rate-limit documentation](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/rate-limits-and-user-limits).

Address-based cumulative limits still apply. The benchmark does not claim
exchange capacity and cannot isolate other traffic sharing the IP, API wallet,
or execution account.

### Timing and fairness

Each request sample starts after the shared gate opens, immediately before its
public single-order cancel method, and ends after encoding, signing, HTTP
transport, response parsing, and strict success validation. Imports, client
construction, metadata, role checks, mid lookup, pacing sleep, recovery,
serialization, and chart generation are outside the interval. The default run
records 600 request samples: 300 OID and 300 CLOID. Reporting also derives 30
per-round maxima per method, one maximum across that method's ten requests per
round. Request distributions report median, MAD, p95, minimum, and maximum;
round-max distributions report median and p95.

### Cleanup, artifacts, and publication

Each successful placement is tracked by CLOID until its cancellation has an
explicit success response. All launched tasks are awaited, even after a
failure. Failed, timed-out, malformed, or indeterminate requests invalidate
the round and report; recovery then sends a targeted CLOID batch cancellation
for the remaining orders. Any recovery or client-close failure sets
`cleanup_ok=false`; inspect the testnet subaccount manually before another run
whenever the command exits nonzero.

Schema-v2 reports always include `failure_context`. It is `null` for a valid
report. For an invalid runtime report it is an exact, allowlisted object with:

- `phase` and `operation`: known enums identifying the safe lifecycle stage and
  operation, never provider or exception text;
- `logical_round`: a nonnegative round index or `null`, and `measured_round`: a
  nonnegative measured index or `null` during warmup or outside a suite;
- `launch_slot`: `null` or the first failed concurrent slot from 0 through 19;
- `category`: one of `rate_limited`, `timeout`, `protocol`,
  `unsuccessful_response`, `indeterminate_action`, `placement`, `recovery`,
  `client_close`, `preflight`, or `internal`;
- `failed_count` and `successful_count`: bounded operation counts from 0 through
  20 (with at least one failure in an invalid context); and
- `recovery_attempted`, `recovery_count`, and nullable `recovery_ok`: whether a
  targeted recovery ran, how many orders it covered, and its outcome.

The classifier examines only bounded exception groups, known exception classes,
and typed integer HTTP status attributes. Exception messages, tracebacks,
credentials, addresses, OIDs, CLOIDs, nonces, signatures, bodies, and responses
are never copied into the report. If a transport status is no longer available,
the action is `indeterminate_action`; the report does not guess that it was a
rate limit. For `rate_limited`, do not immediately rerun: first allow the limit
window to recover and check competing traffic. If `cleanup_ok=false` or
`recovery_ok=false`, stop and perform manual inspection of the testnet
subaccount before any rerun.

A valid selected-suite run writes sanitized `report.json`, `samples.csv`, and
the applicable PNG/SVG figures. An invalid run writes
`report.invalid.json`, preserves already collected safe samples, and does not
publish figures or CSV as a successful result. Exit status zero means all
selected suites, cleanup, report, CSV, and figures completed.

After inspecting a valid default-shape `cancel-id` run, publish it explicitly:

```bash
uv run --frozen --group benchmark python benchmarks/live_exchange.py publish \
  --report /tmp/hl-live-default/report.json
```

Publication recomputes and validates the exact sample shape and summaries,
requires clean completion, cleanup, revision, and pinned versions, copies the
sanitized report, 600-sample CSV, and cancel-id PNG/SVG into
`benchmarks/results/<UTC timestamp>/`, then updates the marker blocks below
and in the repository README. Provider diagnostic reports are ineligible.

<!-- live-exchange-benchmark:detail:start -->
## Published live Exchange benchmark

Validated testnet run completed `2026-08-05T19:26:21Z`. The runner used
three warmup rounds, 30 measured rounds, and a maximum controlled rate of
240 weight/minute. Initialization, market metadata, mid lookup, pacing, and
cleanup are excluded from measured latency. Each measured round uses
concurrency=20 (10 OID + 10 CLOID) single-order cancellation requests.

| Environment | Value |
|---|---|
| network | testnet |
| python | 3.12.13 |
| platform | Darwin-arm64 |
| async-hyperliquid | 1.0.0rc1 |
| sdk | 0.24.0 |
| ccxt | 4.5.71 |

### OID versus CLOID cancellation

All 300 individual request latencies per identifier are shown below.

| Identifier | Median (ms) | MAD (ms) | p95 (ms) | Min (ms) | Max (ms) |
|---|---:|---:|---:|---:|---:|
| OID | 916.78 | 41.04 | 1003.99 | 804.46 | 1131.90 |
| CLOID | 913.98 | 40.56 | 1001.03 | 802.30 | 1036.00 |

### Per-round method maxima

Each value is the slowest of that method's ten requests in one measured round.

| Identifier | Rounds | Median (ms) | p95 (ms) |
|---|---:|---:|---:|
| OID | 30 | 948.75 | 1131.51 |
| CLOID | 30 | 945.31 | 1026.93 |

![OID and CLOID latency](results/20260805T192621Z/cancel-id-latency.svg)
Artifacts: [sanitized JSON](results/20260805T192621Z/report.json), [sample CSV](results/20260805T192621Z/samples.csv).

These measurements describe one testnet run, not exchange capacity. Shared-IP traffic, geography, testnet load, dependency versions, and network conditions can change results.
<!-- live-exchange-benchmark:detail:end -->

## Fast-cancel benchmark

`benchmarks/fast_cancel.py` compares single-order `cancel_order()` latency with
`fast=False` and `fast=True` on testnet. It uses the same `.env.local`
credentials and safety checks as the live Exchange benchmark (testnet only,
`HL_SK` must derive `HL_AK`, roles validated before any order).

Each round places `--orders` resting BTC ALO buys at `mid * 0.9` (about 12 USDC
each) in one batch, then cancels them sequentially, alternating the two methods;
the method that goes first swaps every round. Only the cancel request is timed,
pacing sleeps excluded. Any non-success cancel aborts the run, and remaining
orders are cancelled on exit.

```bash
uv run --frozen --group benchmark python benchmarks/fast_cancel.py \
  --rounds 30 --warmups 3 --orders 10
```

The output is a plain-text table of n, mean, p50, p90, p99, min and max in ms.
Hyperliquid currently documents no effect for `fast` other than rejecting
trigger orders, so the two methods are expected to match today; the benchmark
is a baseline for the future mempool-priority upgrade. It is diagnostic only
and does not produce publishable artifacts.

## Signing benchmark

This benchmark compares Hyperliquid signing and order-payload construction in
three real Python implementations:

- the current `async-hyperliquid` checkout;
- `hyperliquid-python-sdk==0.24.0`;
- `ccxt==4.5.71`.

It is a local CPU benchmark. It does not measure imports, client startup,
metadata loading, HTTP latency, or exchange throughput. Do not use its results
to predict end-to-end order latency.

## Safety and parity gate

The runner uses a committed public test key and a fixed testnet nonce. It does
not read `.env.local`, use production credentials, or make network requests.
CCXT receives an in-memory market description, so it does not fetch markets.
The benchmark dependency group pins `coincurve==21.0.0` on Python 3.13 and
older; it has no Python 3.14 wheel, so run the benchmark on the pinned Python
3.12. Before constructing the CCXT probes, the runner directly exercises CCXT's
CoinCurve secp256k1 signer; an unavailable or unusable backend fails the run
instead of silently benchmarking CCXT's cryptography fallback.

Before timing a provider, the runner requires its action hash, one-order
signature, ten-order signature, and payload action/signature to match the
committed vectors. A mismatch stops the run instead of publishing incomparable
timings. Exact full-envelope parity between async-hyperliquid and the official
SDK is covered separately by `tests/oracle/test_signing.py`.

## Locked environment

The repository pins Python 3.12 in `.python-version` and locks all benchmark
dependencies in `uv.lock`. From the repository root, create or refresh the
environment without changing the lockfile:

```bash
uv sync --frozen --group benchmark
```

The first sync may download packages. The benchmark itself runs offline after
the environment exists. Keep `uv.lock` unchanged when comparing results across
commits.

For a meaningful comparison, use the same machine and power mode, connect AC
power, close CPU-intensive programs, and let the machine reach a stable
temperature. Record the environment alongside the JSON result. On macOS:

```bash
uname -a
sysctl -n machdep.cpu.brand_string
uv run --frozen python --version
git rev-parse HEAD
```

On Linux, replace the `sysctl` command with `lscpu`.

## Reproducible run

Run the benchmark from the repository root and save the machine-readable
report outside the worktree:

```bash
uv run --frozen --group benchmark python benchmarks/signing.py \
  --rounds 7 \
  --warmups 1 \
  --iterations 5000 \
  --output /tmp/async-hyperliquid-signing-benchmark.json
```

Omit `--output` to print the report. Exit status zero means all parity gates
and measurements completed; any provider failure makes the command fail.

### CLI options

| Option | Default | Meaning |
|---|---:|---|
| `--rounds` | `7` | Measured child-process samples per provider. Provider order rotates each round. |
| `--warmups` | `1` | Untallied full provider runs before measured rounds. |
| `--iterations` | `5000` | Baseline inner-loop count. See the operation table for scaling. |
| `--output` | stdout | Optional path for the final JSON report. |

`--provider` is an internal child-process option and is not part of the manual
benchmark interface.

## Measured operations

| JSON key | Work measured | Inner iterations for baseline `N` |
|---|---|---:|
| `action_hash` | MessagePack action encoding and action hash | `N` |
| `sign_l1_single` | L1 signature for one encoded order | `max(100, N / 10)` |
| `sign_l1_batch_10` | L1 signature for ten encoded orders | `max(100, N / 10)` |
| `build_payload_single` | Native order encoding, action construction, and signing | `max(100, N / 10)` |
| `build_payload_batch_10` | Native encoding of ten orders, one action, and one signature | `max(100, N / 20)` |

The divisions use integer floor division. Each operation also performs an
untimed in-process warmup of `max(10, inner_iterations / 100)` calls. The
runner then collects garbage, disables the garbage collector for the timed
loop, and restores it afterward.

Each provider runs in its own child process. Imports, provider initialization,
parity validation, subprocess startup, and JSON serialization occur outside
the timed loops. Rotating provider order reduces systematic thermal and
scheduler bias.

## Reading the report

For every operation and provider, the JSON contains:

- `median_ns`: median of the per-round nanoseconds-per-operation samples;
- `mad_ns`: median absolute deviation, used as a noise indicator;
- `p95_ns`: nearest-rank 95th percentile across rounds;
- `ops_per_second`: `1_000_000_000 / median_ns`.

Use `median_ns` for the primary comparison. A large MAD or a p95 far above the
median means the machine was noisy; stabilize it and repeat the whole command.
For a performance claim, collect at least three complete reports on the same
machine and compare all three, not only the best run. Results from different
machines, Python patch releases, dependency locks, power modes, or thermal
states are not directly comparable.

## Local reference results

These results were collected on 2026-08-04 from the current 1.0.0rc1 worktree.
They are a reference for this machine, not a universal performance claim.

| Environment | Value |
|---|---|
| Machine | MacBook Air (Mac17,3), Apple M5, 10 cores, 24 GB memory |
| OS | macOS 26.5.2, arm64 |
| Python | CPython 3.12.13 |
| async-hyperliquid | 1.0.0rc1 |
| Official SDK | hyperliquid-python-sdk 0.24.0 |
| CCXT | 4.5.71 |
| Signing backend | CoinCurve 21.0.0; CCXT direct backend preflight enabled |
| Base revision | `7b9f6de1d0c95d5489fbc4123c5829020c54a97d` plus the documented RC1 worktree changes |
| Run shape | 3 independent reports; each has 1 warmup and 7 measured rounds with `--iterations 5000` |

For each cell below, the displayed median, MAD, and p95 are the median of that
field across the three complete reports. Throughput is derived from the
displayed aggregate median. `vs SDK` is the official SDK aggregate median
divided by the provider aggregate median, so higher is better.

| Operation | Library | Median (us) | MAD (us) | p95 (us) | Throughput (ops/s) | vs SDK |
|---|---|---:|---:|---:|---:|---:|
| `action_hash` | async-hyperliquid | 2.93 | 0.08 | 3.14 | 341,705 | 1.015x |
| `action_hash` | Official SDK | 2.97 | 0.09 | 3.24 | 336,592 | 1.000x |
| `action_hash` | CCXT | 176.83 | 2.58 | 189.03 | 5,655 | 0.0168x |
| `sign_l1_single` | async-hyperliquid | 73.72 | 2.75 | 78.30 | 13,564 | 1.642x |
| `sign_l1_single` | Official SDK | 121.04 | 1.41 | 133.34 | 8,262 | 1.000x |
| `sign_l1_single` | CCXT | 1,748.71 | 10.75 | 1,892.10 | 572 | 0.0692x |
| `sign_l1_batch_10` | async-hyperliquid | 77.31 | 3.31 | 83.71 | 12,935 | 1.602x |
| `sign_l1_batch_10` | Official SDK | 123.87 | 2.31 | 135.43 | 8,073 | 1.000x |
| `sign_l1_batch_10` | CCXT | 2,288.07 | 64.63 | 2,425.93 | 437 | 0.0541x |
| `build_payload_single` | async-hyperliquid | 74.25 | 2.19 | 82.19 | 13,467 | 1.662x |
| `build_payload_single` | Official SDK | 123.38 | 0.92 | 135.27 | 8,105 | 1.000x |
| `build_payload_single` | CCXT | 1,751.98 | 53.14 | 1,877.09 | 571 | 0.0704x |
| `build_payload_batch_10` | async-hyperliquid | 88.87 | 1.37 | 97.80 | 11,252 | 1.497x |
| `build_payload_batch_10` | Official SDK | 133.00 | 2.69 | 145.23 | 7,519 | 1.000x |
| `build_payload_batch_10` | CCXT | 2,409.28 | 57.05 | 2,567.24 | 415 | 0.0552x |

### Overall comparison

The overall score gives each of the five operations equal weight. It is the
geometric mean of their aggregate throughputs:

<!-- signing-benchmark:overall:start -->
| Library | Geometric-mean throughput | Relative to SDK |
|---|---:|---:|
| async-hyperliquid | 24,641 ops/s | 1.460x |
| Official SDK | 16,874 ops/s | 1.000x |
| CCXT | 803 ops/s | 0.0476x |

The geometric mean gives each of the five operations equal weight, preventing
the faster `action_hash` workload from dominating the score.
<!-- signing-benchmark:overall:end -->

The same five workloads, versions, and weighting must be used for comparisons.

## Correctness verification

The benchmark's fixed public vector protects timing comparability. The
repository oracle additionally verifies exact official-SDK request envelopes,
including locally configured master/API-wallet and subaccount combinations
when `.env.local` is available:

```bash
uv run --frozen pytest -q tests/oracle/test_signing.py
```

This test constructs payloads locally and does not submit Exchange requests.
Missing local credentials skip only the credential-specific cases.

## Updating the benchmark

Treat implementation versions, committed vectors, payload construction, and
the benchmark as one contract:

1. update the opt-in dependency group and `uv.lock` together;
2. update or add parity tests before accepting a new vector;
3. run the oracle and a low-iteration smoke benchmark;
4. run the full command above and retain the raw JSON with the environment and
   commit identifier;
5. reject all timing data if a parity gate fails.

## Client hot-path benchmark

`benchmarks/hotpath.py` compares two built wheels with alternating AB/BA rounds.
It covers order preparation and signing without metadata or HTTP latency:

```bash
uv run python benchmarks/hotpath.py \
  --baseline-wheel /path/to/base.whl \
  --candidate-wheel dist/async_hyperliquid-1.0.0rc1-py3-none-any.whl \
  --baseline-api v1
```

Both wheels run in isolated extraction directories. The probe inspects the
private encoding signature once before timing so pre- and post-market-context
RC1 wheels remain comparable without putting reflection inside the hot loop.

Benchmarks belong in `benchmarks/`; production client code belongs in
`src/async_hyperliquid/`.
