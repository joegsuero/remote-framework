"""
Pytest configuration and shared fixtures for remote_framework tests.
"""
import os
import django
import pytest

# Configure Django settings before anything else
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'tests.settings')
django.setup()

from remote_framework.testing import MockBackend, mock_remote_model
from remote_framework.query import RemoteQuerySet
from tests.models import FakeProduct, SAMPLE_PRODUCTS


# --- Fixtures ---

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
