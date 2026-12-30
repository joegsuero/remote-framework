"""
Pytest configuration and shared fixtures for remote_framework tests.
"""
import os

# The suite forks (subprocess, multiprocessing) while gRPC servers from earlier
# tests may still have threads alive. With gRPC's fork support on, its handlers
# run in the child, and on Python 3.9 the child now and then aborts with
# "epoll_wait error: Bad file descriptor". No test relies on gRPC surviving a
# fork, so turn the handlers off before anything imports grpc.
os.environ.setdefault('GRPC_ENABLE_FORK_SUPPORT', '0')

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
from remote_framework.testing import MockBackend
from tests.databases import drop_schemas
from tests.models import SAMPLE_PRODUCTS, FakeProduct

# --- Fixtures ---

#: Environment variables that `requests` reads on every call when a session
#: trusts its environment. Left in place, they make the suite a function of the
#: machine it runs on: with HTTPS_PROXY set, the requests to the local TLS
#: servers in tests/integration go to the proxy instead, and fourteen mTLS
#: tests fail for a reason that has nothing to do with the code. A test that
#: is about proxies sets the variable itself.
_AMBIENT_NETWORK_VARIABLES = (
    'HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'NO_PROXY',
    'http_proxy', 'https_proxy', 'all_proxy', 'no_proxy',
    'REQUESTS_CA_BUNDLE', 'CURL_CA_BUNDLE', 'SSL_CERT_FILE', 'SSL_CERT_DIR',
)


@pytest.fixture(autouse=True)
def hermetic_network_environment(monkeypatch):
    """Run every test as if the machine had no proxy and no custom CA."""
    for name in _AMBIENT_NETWORK_VARIABLES:
        monkeypatch.delenv(name, raising=False)


def _invented(host):
    """A name no test means to resolve: one label (``testserver``, ``catalogo``)
    other than localhost, or under a domain reserved for tests and examples."""
    name = host.decode() if isinstance(host, bytes) else str(host)
    name = name.lower().rstrip('.')
    if not name or name == 'localhost' or name.replace('.', '').isdigit() or ':' in name:
        return False
    return '.' not in name or name.rsplit('.', 1)[-1] in _RESERVED_DOMAINS


#: RFC 2606 and RFC 6761 names, and the ones these tests invent.
_RESERVED_DOMAINS = frozenset({'test', 'example', 'invalid', 'fake', 'internal', 'local',
                               'testserver'})


@pytest.fixture(autouse=True)
def invented_names_do_not_reach_dns(monkeypatch):
    """An invented name fails to resolve at once, as it would, without asking DNS.

    The URL validator resolves every destination, and the DNS cache is
    cleared around each test, so the suite asked the machine's resolver about
    `testserver` hundreds of times. On a CI runner whose resolver stalled,
    one of those lookups hung for the whole test timeout (py3.9 job on
    7ce6d02). Real names -- localhost, the addresses of the servers the
    integration tests start -- still resolve as they always did, and a test
    about resolution patches getaddrinfo itself, over this.
    """
    import socket
    real = socket.getaddrinfo

    def getaddrinfo(host, *args, **kwargs):
        if host is not None and _invented(host):
            raise socket.gaierror(socket.EAI_NONAME, 'Name or service not known')
        return real(host, *args, **kwargs)
    monkeypatch.setattr(socket, 'getaddrinfo', getaddrinfo)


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


@pytest.fixture(autouse=True)
def dropped_schemas():
    """On PostgreSQL, the schemas a test made go with it."""
    yield
    drop_schemas()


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
    """FakeProduct's manager on the seeded MockBackend, for the test's length."""
    manager = FakeProduct.objects
    previous = manager._backend_override
    manager.set_backend(seeded_backend)
    try:
        yield seeded_backend
    finally:
        manager.set_backend(previous)
