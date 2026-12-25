"""The fake a contract generates: the server's own code, in process."""
import asyncio
import concurrent.futures
import datetime
import http.server
import json
import threading
from decimal import Decimal

import pytest
from django.db import models

from remote_framework import Field, Resource, action, contract_of, service
from remote_framework.client import backend_for, client
from remote_framework.config import ServiceSettings
from remote_framework.django import RemoteModel
from remote_framework.exceptions import RealServiceCalled, RemoteAPIError, RemoteModelException
from remote_framework.testing import fake


@service(name='taller', version='v1')
class Taller:
    class Pieza(Resource, operations=['list', 'get', 'create', 'update', 'delete']):
        id: int = Field(pk=True)
        nombre: str = Field(max_length=50, filterable=['exact', 'icontains'])
        precio: Decimal = Field(default=Decimal('0'), filterable=['lt'])
        alta: datetime.datetime = Field(read_only=True)


class Pieza(RemoteModel):
    nombre = models.CharField(max_length=50)
    precio = models.DecimalField(max_digits=10, decimal_places=2)
    alta = models.DateTimeField(null=True)

    remote_service = 'taller'
    remote_endpoint = 'piezas/'

    class Meta:
        app_label = 'tests'
        managed = False


MOMENT = datetime.datetime(2024, 6, 1, tzinfo=datetime.timezone.utc)
SEED = {'Pieza': [{'id': 1, 'nombre': 'eje', 'precio': Decimal('2.50'), 'alta': MOMENT},
                  {'id': 2, 'nombre': 'tuerca', 'precio': Decimal('0.10'), 'alta': MOMENT}]}
GENERATE = {'Pieza': {'alta': lambda: MOMENT}}


@pytest.fixture
def taller():
    Pieza.objects.reset_backend()
    with fake(Taller, seed=SEED, generate=GENERATE) as instance:
        yield instance
    Pieza.objects.reset_backend()


class TestItIsTheServer:
    def test_a_model_declaring_the_service_is_attached_by_the_context(self, taller):
        assert [p.nombre for p in Pieza.objects.filter(precio__lt=1)] == ['tuerca']

    def test_it_refuses_what_the_server_refuses(self, taller):
        # nombre__startswith is not in the contract. MockBackend would have
        # answered it; production answers a 400, and so does the fake.
        with pytest.raises(RemoteAPIError) as caught:
            list(Pieza.objects.filter(nombre__startswith='e'))

        assert caught.value.status_code == 400

    def test_writes_follow_the_contract(self, taller):
        created = Pieza.objects.create(nombre='clavo')

        assert taller.Pieza.records()[-1]['precio'] == Decimal('0')   # the default
        assert created.id == 3

    def test_the_calls_are_recorded_as_they_went_on_the_wire(self, taller):
        list(Pieza.objects.filter(nombre__icontains='e'))

        call = taller.calls[-1]
        assert (call.method, call.path) == ('GET', '/v1/piezas/')
        assert 'nombre__icontains=e' in call.query

    def test_seed_adds_records_later(self, taller):
        taller.Pieza.seed([{'id': 9, 'nombre': 'perno', 'precio': Decimal(1),
                            'alta': MOMENT}])

        assert Pieza.objects.get(nombre='perno').id == 9

    def test_leaving_the_context_detaches_it(self):
        with fake(Taller, seed=SEED, generate=GENERATE):
            pass

        assert Pieza.objects._backend_override is None


class TestItIsStrict:
    def test_a_seed_for_no_resource_is_refused(self):
        with pytest.raises(ValueError, match='Piezas: no resource'):
            fake(Taller, seed={'Piezas': []})

    def test_a_seed_record_the_store_could_not_hold_is_named_when_the_fake_is_built(self):
        # Served, it would be a 500 on the first read and a line in a log.
        moment = datetime.datetime(2024, 6, 1, tzinfo=datetime.timezone.utc)
        with pytest.raises(ValueError) as caught:
            fake(Taller, generate={'Pieza': {'alta': lambda values: moment}}, seed={'Pieza': [
                {'id': 1, 'nombre': 'eje', 'precio': Decimal('1'), 'alta': moment},
                {'id': 2, 'nombre': 'x' * 60, 'alta': moment},
                {'id': 3, 'nombre': 'tuerca', 'precio': Decimal('2'), 'alta': None},
            ]})
        message = str(caught.value)
        assert 'Pieza[0]' not in message
        assert "Pieza[1]: precio missing (a create would store Decimal('0'))" in message
        assert 'Pieza[1]: nombre: longer than its max_length of 50' in message
        assert 'Pieza[2]: alta is None, and the contract says it never is' in message

    def test_a_read_only_field_nobody_fills_is_refused(self):
        from remote_framework.exceptions import ConfigurationError
        with pytest.raises(ConfigurationError, match="generate={'alta'"):
            fake(Taller)


def test_a_fake_runs_the_hooks_it_is_given():
    # A fake is the server, hooks included: the same create hook serves the
    # real table and the fake. The hook fills `alta`, so the fake
    # needs no generate= for it.
    moment = datetime.datetime(2024, 6, 1, tzinfo=datetime.timezone.utc)

    def dated_and_priced(values):
        return dict(values, alta=moment, precio=Decimal('3.00'))

    taller = fake(Taller, hooks={'Pieza': {'create': dated_and_priced}})
    created = taller.client().Pieza.create(nombre='eje', precio=Decimal('9'))
    assert (created.precio, created.alta) == (Decimal('3.00'), moment)


@service(name='despacho', version='v1')
class Despacho:
    class Envio(Resource, operations=['list', 'get'], callers=['tienda']):
        id: int = Field(pk=True)


class TestItKnowsWhoIsCalling:
    """A contract that names its callers answers its fake as it answers the service."""

    def test_the_caller_it_is_given_is_served(self):
        with fake(Despacho, seed={'Envio': [{'id': 1}]}, caller='tienda') as served:
            assert served.client().Envio.get(1).id == 1

    def test_without_a_caller_it_is_a_401_and_another_is_a_403(self):
        from remote_framework.exceptions import (
            RemoteAuthenticationError,
            RemotePermissionDenied,
        )
        with fake(Despacho, seed={'Envio': [{'id': 1}]}) as served:
            envios = served.client().Envio
            with pytest.raises(RemoteAuthenticationError):
                envios.get(1)
            with served.calling_as('otro'), pytest.raises(RemotePermissionDenied):
                envios.get(1)
            with served.calling_as('tienda'):
                assert envios.get(1).id == 1
            assert served.caller is None       # restored after the block


@service(name='price_list', version='v1')
class PriceList:
    class Price(Resource, operations=['list', 'get'], cache=60):
        id: int = Field(pk=True, filterable=['in'])
        amount: Decimal

        @action()
        def raise_it(self) -> 'PriceList.Price': ...


PRICES = {'Price': [{'id': 1, 'amount': Decimal('2')}]}


def raise_it(record):
    return {'amount': record['amount'] + 1}


class TestAClientNobodyReplaced:
    """`with fake(...)` replaces RemoteModels. A client went on calling the address in
    the settings, and a test wrote in whatever service answered there."""

    @pytest.fixture
    def real(self, settings):
        """An address where a real service answers, and what reached it."""
        reached = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                reached.append(self.path)
                body = json.dumps({'id': 1, 'amount': '9'}).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_POST = do_GET

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        settings.REMOTE_MODEL_SECURITY_PROFILE = 'dev'
        settings.REMOTE_SERVICES = {'price_list': {
            'url': f'http://127.0.0.1:{server.server_port}', 'max_retries': 0}}
        yield reached
        server.shutdown()
        server.server_close()

    @staticmethod
    def fake():
        return fake(PriceList, seed=PRICES, actions={'Price': {'raise_it': raise_it}})

    def test_it_is_refused_and_nothing_is_sent(self, real):
        prices = client(PriceList)
        with self.fake():
            for call in (lambda: prices.Price.get(1), lambda: list(prices.Price.objects.all()),
                         lambda: prices.Price.raise_it(1), prices.ping):
                with pytest.raises(RealServiceCalled, match="real 'price_list'"):
                    call()
        assert real == []

    def test_an_awaited_one_too(self, real):
        prices = client(PriceList, asynchronous=True)

        async def call():
            with pytest.raises(RealServiceCalled):
                await prices.Price.aget(1)
        with self.fake():
            asyncio.run(call())
        assert real == []

    def test_one_over_grpc_too(self, settings, tmp_path):
        pytest.importorskip('grpc')
        from remote_framework.binding.protobuf import make_lock
        lock = tmp_path / 'price_list.v1.lock.json'
        lock.write_text(json.dumps(make_lock(contract_of(PriceList))), encoding='utf-8')
        settings.REMOTE_MODEL_SECURITY_PROFILE = 'dev'
        settings.REMOTE_SERVICES = {'price_list': {
            'url': 'grpc://127.0.0.1:1', 'protobuf_lock': str(lock)}}
        with self.fake(), pytest.raises(RealServiceCalled):
            client(PriceList).Price.get(1)

    def test_what_it_had_read_of_the_real_one_is_not_answered_either(self, real):
        prices = client(PriceList)
        assert prices.Price.get(1).amount == 9          # kept for 60 seconds
        with self.fake(), pytest.raises(RealServiceCalled):
            prices.Price.get(1)

    def test_a_call_from_another_thread_is_refused(self, real):
        # The test clients of FastAPI and Starlette serve in a thread of their own.
        prices = client(PriceList)
        with self.fake(), concurrent.futures.ThreadPoolExecutor() as pool, \
                pytest.raises(RealServiceCalled):
            pool.submit(prices.Price.get, 1).result()

    def test_a_model_declared_once_the_fake_is_open_is_refused_too(self, real):
        # `with` attaches the models there are when it opens.
        from remote_framework import RemoteModel
        with self.fake():
            class Price(RemoteModel, contract=PriceList.Price):
                pass
            with pytest.raises(RealServiceCalled):
                Price.objects.get(pk=1)
        assert real == []

    def test_code_ready_for_a_service_that_is_down_does_not_take_it_for_one(self):
        assert not issubclass(RealServiceCalled, RemoteModelException)

    def test_the_real_one_answers_again_when_the_last_fake_closes(self, real):
        prices = client(PriceList)
        with self.fake():
            with self.fake():
                pass
            with pytest.raises(RealServiceCalled):
                prices.Price.get(1)
        assert prices.Price.get(1).amount == 9

    def test_what_was_told_where_to_go_goes_there(self, real, settings):
        from remote_framework.backends.http import HttpBackend
        address = settings.REMOTE_SERVICES['price_list']['url']
        given = client(PriceList, backend=HttpBackend(base_url=address, max_retries=0))
        section = client(PriceList, backend=backend_for(
            PriceList, config=ServiceSettings('price_list', {'url': address})))
        with self.fake() as served:
            assert served.client().Price.get(1).amount == 2
            assert given.Price.get(1).amount == section.Price.get(1).amount == 9

    def test_a_fake_of_another_service_refuses_nothing(self, real):
        with fake(Taller, generate=GENERATE):
            assert client(PriceList).Price.get(1).amount == 9

    def test_a_fake_that_is_not_open_refuses_nothing(self, real):
        assert self.fake().client().Price.get(1).amount == 2
        assert client(PriceList).Price.get(1).amount == 9
