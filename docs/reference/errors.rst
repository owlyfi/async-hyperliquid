Errors
======

.. automodule:: async_hyperliquid.errors
   :members:
   :undoc-members:

``HttpError`` can occur on unsigned Info calls. For signed calls, ambiguous
timeout, HTTP, and protocol failures are converted to
``IndeterminateActionError`` so applications do not mistake them for confirmed
rejections. See :doc:`../howto/lifecycle-reconciliation`.

``HttpError``, ``ProtocolError``, and ``IndeterminateActionError`` also carry
``status`` and ``body`` when a response arrived, and ``HttpError`` and
``IndeterminateActionError`` carry a ``TransportPhase`` that tells a request
that was never written apart from an HTTP 4xx answer and an indeterminate
outcome. ``CONNECT`` is reported only for a client-owned session, and
``REJECTED`` is an inference from the status, not a venue guarantee.
