Lifecycle, errors, and reconciliation
=====================================

Session ownership
-----------------

Use an async context manager whenever practical:

.. code-block:: python

   async with InfoClient() as info:
       mids = await info.all_mids()

``open()`` lazily opens internally managed resources. ``close()`` is idempotent.
An internally created ``aiohttp.ClientSession`` is owned and closed by the
client. A supplied session is borrowed and remains the caller's responsibility.
A closed transport cannot be reopened; create a new client instead.

Failure classes
---------------

``HyperliquidError`` is the package base exception. ``HttpError`` represents a
request failure or non-success HTTP status and exposes ``status`` when one is
available. ``ProtocolError`` means a response did not match the expected JSON
shape.

``ValueError`` is used for rejected local inputs such as unknown coins, empty
batches, invalid slippage, negative IDs, malformed endpoints, or invalid
``Cloid`` values. Exchange-level rejections are returned as typed
``{"status": "err", "response": ...}`` values and must be checked explicitly.

Signed actions are not retried
------------------------------

The SDK never automatically retries a signed action. If a timeout, HTTP error,
or malformed response occurs after submission may have happened,
``IndeterminateActionError`` carries the signed ``action_type`` and ``nonce``.
It does not prove that the Exchange rejected the action.

Its ``phase`` attribute narrows the outcome without changing the exception type.
``TransportPhase.CONNECT`` means no connection was made and the request was never
written; it is reported only when the client created its own HTTP session,
because retrying middleware on a caller-supplied session could have written an
earlier attempt. ``TransportPhase.REJECTED`` means the venue or something in
front of it answered with an HTTP 4xx status; that the request was not
processed is an inference from the status, not a guarantee.
``TransportPhase.INDETERMINATE`` means the request may have been processed.
``status`` and ``body`` hold the HTTP status and at most 64 KiB of the response
body already received when a response arrived. The original failure stays in
``__context__``. Timeouts reach Info callers as the native ``TimeoutError``
without a phase; only ``IndeterminateActionError`` maps a timeout to a phase.

With a proxy ``egress``, ``CONNECT`` also covers a proxy that cannot be reached,
refuses the ``CONNECT`` tunnel for an HTTPS request, or fails the TLS handshake
inside it: the signed request was not written in any of these cases. A tunnel
that is dropped without an answer is reported as ``INDETERMINATE``. Once the proxy
has received the request itself, a failure is never ``CONNECT``. When the proxy
URL has credentials, ``HttpError`` does not keep the original failure in
``__context__``, because that error can contain the password.

Reconcile before replacement
----------------------------

After an indeterminate result:

1. Stop automatic replacement for that intent.
2. Record the action type, nonce, intended execution address, and client order
   ID without logging the private key or signature.
3. Query an independently trusted Info endpoint.
4. For orders, inspect ``order_status()``, ``open_orders()``, ``user_fills()``,
   or ``historical_orders()`` using the execution address.
5. For transfers or administrative actions, inspect the corresponding balance,
   ledger, role, vault, staking, or abstraction state.
6. Submit a replacement only after application policy determines the original
   did not take effect.

Nonce ownership
---------------

Nonce monotonicity is local to one ``ExchangeClient``. Keep one live Exchange
owner per API-wallet private key. If processes share a key, the application must
serialize submissions and coordinate nonces across processes; the SDK is not a
distributed nonce service.

To record an attempt before it is signed, split the write in two.
``prepare_orders()``, ``prepare_cancels()``, ``prepare_cancels_by_cloid()``, and
``prepare_update_leverage()`` resolve assets, round, and may read metadata or mid
prices; they return a ``PreparedAction`` without signing or sending it.
``send_prepared(prepared, nonce=..., expires_after=...)`` then signs the action
with your nonce and makes exactly one HTTP request, with no metadata read and no
rounding. The nonce must be an ``int`` holding a millisecond value inside the
venue window (now minus 2 days to now plus 1 day), and the sending client must
be on the network, vault or sub-account, and account the action was prepared
for; otherwise ``ValueError`` is raised before signing, or ``TypeError`` when
the nonce is not an ``int``. Use ``exchange.next_nonce()`` to take a
nonce from the client's own sequence; after a successful signing, the client's
later nonces stay above the one you passed. Resending a prepared action with the
same nonce is a safe retry; with a new nonce it is a new action.

Cancellation itself can also become indeterminate. Use a ``Cloid`` where
possible, verify final order state, and do not infer cancellation merely from a
local exception.

Recording requests
------------------

Set ``wire_hook`` on ``AsyncHyperliquid`` or ``InfoClient`` to a plain
function to receive a ``WireRequest`` with each serialized request body and a
``WireResponse`` with each status and response body, for example to record test
cassettes. It is ``None`` by default and costs nothing while unset. A hook never
changes the outcome or timing of a failure: for a non-2xx status it receives the
same at most 64 KiB already buffered that ``HttpError.body`` carries. An
``Exception`` raised by the hook is logged and dropped, a ``BaseException`` such
as ``CancelledError`` propagates, and async functions are rejected with
``TypeError``. Signed request bodies contain signatures, never the private key;
store recordings as carefully as any other signed request.
