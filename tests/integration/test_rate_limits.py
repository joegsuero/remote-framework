"""The limit of each caller, at every door and as its client sees it."""
import asyncio
import itertools
import threading
import time
from urllib.parse import urlsplit

import pytest
from django.test import override_settings

from remote_framework import Field, Resource, client, service
from remote_framework.backends.http import HttpBackend
from remote_framework.conformance import Catalog, rows
from remote_framework.exceptions import RemoteRateLimited, RemoteUnavailable
from remote_framework.handler import MemoryStore
from remote_framework.resilience import NullCircuitBreaker
from remote_framework.serving import signed
from remote_framework.signing import RequestSigner
from tests.conformance.test_servers import DOORS
from tests.integration.test_related import Quiet, make_server

KEYS = {'reports': 'r' * 40, 'gateway': 'g' * 40}


@pytest.mark.parametrize('door', DOORS, ids=lambda door: door.__name__)
def test_every_door_refuses_what_is_over_it(door, db, settings):
    settings.USE_TZ = True
    settings.REMOTE_MODEL_RATE_LIMITS = '2/h'
    row = door()
    row.settings = settings
    call = row._calls(rows())[0]
    base = f'{row.base_url}/{Catalog.__remote_contract__.version}'
    path = urlsplit(f'{base}/products/').path

    assert [call('GET', path, '', {}, b'')[0] for _ in range(2)] == [200, 200]
    # Refused before its body is read, whatever it asks for.
    for method, target in (('GET', path), ('GET', path + '1/'), ('POST', path)):
        status, headers, body = call(method, target, '', {
            'Content-Type': 'application/json'}, b'{not json')
        assert status == 429 and b'takes 2/h' in body
        assert 1700 < int({k.lower(): v for k, v in headers.items()}['retry-after']) <= 1800


def test_drf_knows_the_caller_it_authenticated(db, settings):
    from types import SimpleNamespace

    from rest_framework.test import APIRequestFactory, force_authenticate

    from remote_framework.server import serve
    from tests.conformance.test_servers import Tabla
    settings.USE_TZ = True
    patterns = serve(Catalog, actions={'Product': dict.fromkeys(
        [act.name for act in Catalog.Product.__remote_contract__.actions],
        lambda *args, **kwargs: None)}, limits={'7': '1/h'}, Product=Tabla.objects.all())
    view = next(p.callback for p in patterns if p.name.endswith('collection'))

    def ask(user):
        request = APIRequestFactory().get('/')
        force_authenticate(request, SimpleNamespace(pk=user, is_authenticated=True))
        return view(request).status_code
    assert [ask(7), ask(7), ask(8), ask(8)] == [200, 429, 200, 200]


def test_two_callers_over_http(settings):
    from remote_framework.wsgi import wsgi_app
    app = wsgi_app(Orders, {'Order': MemoryStore(Orders.Order)}, authenticate=signed(KEYS),
                   limits={'*': '100/s', 'reports': '3/h'})
    server = make_server('127.0.0.1', 0, app, handler_class=Quiet)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def orders(who):
        return client(Orders, backend=HttpBackend(
            base_url=f'http://127.0.0.1:{server.server_port}', auth_method='none',
            signer=RequestSigner(KEYS[who], key_id=who),
            circuit_breaker=NullCircuitBreaker())).Order.objects
    try:
        reports, gateway = orders('reports'), orders('gateway')
        assert [reports.all().count() for _ in range(3)] == [0, 0, 0]
        with pytest.raises(RemoteRateLimited) as caught:
            reports.all().count()
        assert 1100 < caught.value.retry_after <= 1200
        assert gateway.count() == 0
    finally:
        server.shutdown()
        server.server_close()


@service(name='orders', version='v1')
class Orders:
    class Order(Resource, operations=['list', 'get', 'create']):
        id: int = Field(pk=True)
        note: str = Field(default='')


class BusyOnce:
    """An idempotency store whose first answer is that the key is in use."""

    def __init__(self):
        self.asked = itertools.count()

    def begin(self, key, fingerprint):
        return ('new' if next(self.asked) else 'running'), None

    def finish(self, key, fingerprint, result):
        pass

    def abandon(self, key):
        pass


class TestOverGrpc:
    @pytest.fixture
    def serve(self):
        pytest.importorskip('grpc')
        from remote_framework.backends.grpc_backend import GrpcBackend
        from remote_framework.binding.protobuf import make_lock
        from remote_framework.grpc_server import grpc_server
        lock, open_ = make_lock(Orders), []

        def serve(**options):
            server = grpc_server(Orders, {'Order': MemoryStore(Orders.Order)}, '127.0.0.1:0',
                                 lock=lock, **options)

            def orders(who=None):
                backend = GrpcBackend(
                    Orders, base_url=f'grpc://127.0.0.1:{server.port}', lock=lock,
                    auth_method='none', circuit_breaker=NullCircuitBreaker(),
                    signer=RequestSigner(KEYS[who], key_id=who) if who else None)
                open_.append(backend.close)
                return client(Orders, backend=backend).Order
            open_.append(lambda: server.stop(0))
            return orders
        yield serve
        for close in open_:
            close()

    def test_each_caller_and_when_to_come_back(self, serve):
        orders = serve(authenticate=signed(KEYS), limits='2/h')
        reports, gateway = orders('reports'), orders('gateway')
        assert [reports.objects.count() for _ in range(2)] == [0, 0]
        with pytest.raises(RemoteRateLimited) as caught:
            reports.create(note='x')
        assert 1700 < caught.value.retry_after <= 1800
        assert gateway.objects.count() == 0

        async def awaited():
            await reports.acreate(note='x')
        with pytest.raises(RemoteRateLimited) as caught:
            asyncio.run(awaited())
        assert 1700 < caught.value.retry_after <= 1800

    def test_whoever_calls_a_service_over_its_limit_gets_a_503_with_the_wait(self, serve):
        # buyer -> gateway -> orders, which takes no more from the gateway.
        orders = serve(authenticate=signed(KEYS), limits='1/h')('gateway')
        orders.create(note='the one it may')

        def create(values):
            orders.create(note='one too many')
        front = serve(anonymous=True, hooks={'Order': {'create': create}})()

        with pytest.raises(RemoteUnavailable) as caught:
            front.create(note='x')
        assert caught.value.status_code == 503
        assert 3500 < caught.value.retry_after <= 3600

    def test_a_key_still_in_use_is_asked_again_as_over_http(self, serve):
        # Over gRPC the refusal did not say when, so the client gave up on a write
        # that was going on.
        with override_settings(REMOTE_MODEL_IDEMPOTENCY_WAIT=0):
            orders = serve(anonymous=True, idempotency=BusyOnce())()
            before = time.monotonic()
            assert orders.create(note='x', idempotency_key='k').id == 1
            assert time.monotonic() - before >= 1
