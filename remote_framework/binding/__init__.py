"""How a contract operation is written in each protocol.

One module per protocol, each a set of pure functions: no network, no session,
no state. Today there is :mod:`remote_framework.binding.rest`; the gRPC
binding of the plan's stage 6 goes beside it.
"""

from __future__ import annotations
