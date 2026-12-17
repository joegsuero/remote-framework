"""The two contracts of the example, shared by both services and by their callers.

Each service imports the other's contract to call it, and its own to serve it.
Nothing else crosses between them: no shared models, no hand-written client.
"""

from __future__ import annotations

from .catalog import Catalog
from .orders import Orders

__all__ = ['Catalog', 'Orders']
