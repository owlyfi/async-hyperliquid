Installation
============

async-hyperliquid requires Python |minimum-python| or newer. This value is
derived from the package's ``Requires-Python`` constraint, |requires-python|,
when the documentation builds.

Install the latest release from PyPI:

.. code-block:: console

   python -m pip install async-hyperliquid

With uv:

.. code-block:: console

   uv add async-hyperliquid

Confirm that the intended interpreter sees the package:

.. code-block:: console

   python -c "import async_hyperliquid; print(async_hyperliquid.__all__)"

No credentials are needed for Info requests. Signed Exchange actions require
an Ethereum account signing key and its corresponding main account or approved
API-wallet relationship.

Python 3.14
-----------

``coincurve``, the fast secp256k1 backend, has no Python 3.14 wheel on PyPI
yet, so it is not installed there. Signing still works and produces the same
signatures, but it falls back to pure Python: a few milliseconds per action
instead of a fraction of one, and it blocks the event loop meanwhile. Check
which backend is in use:

.. code-block:: console

   python -c "from eth_keys import keys; print(type(keys.backend).__name__)"

``CoinCurveECCBackend`` is the fast one, ``NativeECCBackend`` the fallback. An
application that signs on Python 3.14 should add a ``coincurve`` build for 3.14
to its own dependencies; it is picked up automatically.
