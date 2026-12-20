"""How a contract operation is written in each protocol.

One module per protocol, each a set of pure functions: no network, no session,
no state. There are :mod:`remote_framework.binding.rest` and
:mod:`remote_framework.binding.protobuf`.
"""

from __future__ import annotations
