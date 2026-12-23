"""The conformance suite, public: certify your own store or framework adapter.

The same exam every store, server and fake of this package passes.
A store that answers one query differently from the others, or an
adapter that routes one request differently, is an implementation that lies
about the contract; this is how to find out before your users do::

    from remote_framework.conformance import StoreConformance

    class TestMyStore(StoreConformance):
        def make_store(self, resource, rows):
            store = MyStore(resource)
            for row in rows:
                store.create(row)
            return store

pytest collects the class and runs the whole battery against it. Needs
pytest, which the package does not install: this is a test kit.
"""

from __future__ import annotations

try:
    import pytest  # noqa: F401 -- the kit is made of pytest fixtures and marks
except ImportError as error:   # pragma: no cover - exercised without pytest
    raise ImportError(
        'remote_framework.conformance is a test kit and needs pytest: '
        'pip install pytest') from error

from ._catalog import (
    ACTIONS,
    PRODUCT,
    Address,
    Catalog,
    OutOfStock,
    Tally,
    close,
    destination,
    rows,
    sell,
    tally,
)
from ._suite import READS, AdapterConformance, AsyncStoreConformance, Conformance, StoreConformance
from ._wire import asgi_call, wsgi_call

__all__ = [
    'ACTIONS',
    'PRODUCT',
    'READS',
    'AdapterConformance',
    'AsyncStoreConformance',
    'Catalog',
    'Conformance',
    'Tally',
    'Address',
    'OutOfStock',
    'StoreConformance',
    'asgi_call',
    'close',
    'sell',
    'tally',
    'destination',
    'rows',
    'wsgi_call',
]
