"""The fake a contract generates: the server's own code, in process."""
import datetime
from decimal import Decimal

import pytest
from django.db import models

from remote_framework import Field, Resource, service
from remote_framework.exceptions import RemoteAPIError
from remote_framework.models import RemoteModel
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
    # real table and the fake (ADR-026). The hook fills `alta`, so the fake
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


def test_mock_remote_model_says_it_is_leaving_and_what_replaces_it():
    from remote_framework.testing import mock_remote_model
    from tests.models import FakeProduct
    with pytest.warns(DeprecationWarning, match=r'fake\(Service\)') as warned:
        with mock_remote_model(FakeProduct, seed_data=[]):
            pass
    # Pointed at the test that called it, not at contextlib's internals.
    assert warned[0].filename == __file__
