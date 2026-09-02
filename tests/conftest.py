"""
Pytest configuration and shared fixtures for remote_framework tests.
"""
import os

import django
import pytest

# Configure Django settings before anything else
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'tests.settings')
django.setup()

from remote_framework.context import reset_context, set_context
from remote_framework.deadlines import reset_deadline, set_deadline
from remote_framework.observability import (
    reset_instrumentation,
    reset_trace,
    set_trace,
)
from remote_framework.query import RemoteQuerySet
from remote_framework.resilience import reset_shared_breaker
from remote_framework.security import clear_dns_cache
from remote_framework.testing import MockBackend, mock_remote_model
from tests.models import SAMPLE_PRODUCTS, FakeProduct

# --- Fixtures ---


@pytest.fixture(autouse=True)
def isolated_process_state():
    """Reset the process-wide caches around every test.

    The circuit breaker and the DNS cache are deliberately shared across
    backends within a process, which is right in production and poison in a
    test suite: one test's failures would trip the circuit for the next. The
    deadline and the request context are per-context rather than per-process,
    but a test that sets one without unwinding it would leak the same way. The
    instrumentation sink is resolved once and memoised, so a test that installs
    a spy would keep it for the rest of the session.
    """
    reset_shared_breaker()
    clear_dns_cache()
    reset_instrumentation()
    deadline_token = set_deadline(None)
    context_token = set_context(None)
    trace_token = set_trace(None)
    yield
    reset_trace(trace_token)
    reset_context(context_token)
    reset_deadline(deadline_token)
    reset_instrumentation()
    reset_shared_breaker()
    clear_dns_cache()


@pytest.fixture
def mock_backend():
    """Provide a fresh MockBackend instance."""
    return MockBackend()


@pytest.fixture
def seeded_backend():
    """Provide a MockBackend pre-seeded with sample products."""
    backend = MockBackend()
    backend.seed('FakeProduct', SAMPLE_PRODUCTS)
    return backend


@pytest.fixture
def queryset(seeded_backend):
    """Provide a RemoteQuerySet backed by the seeded MockBackend."""
    return RemoteQuerySet(FakeProduct, backend=seeded_backend)


@pytest.fixture
def mock_product_model(seeded_backend):
    """Context manager fixture that mocks FakeProduct with seeded data."""
    with mock_remote_model(FakeProduct, seed_data=SAMPLE_PRODUCTS) as backend:
        yield backend
