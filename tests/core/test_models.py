"""Tests for RemoteModel."""
import pytest


class TestRemoteModelInit:
    """Tests for RemoteModel initialization."""

    def test_init_with_kwargs(self):
        from tests.models import FakeProduct
        product = FakeProduct(id=1, name='Widget', price=9.99, stock=10, category='tools')
        assert product.name == 'Widget'
        assert product.remote_id == 1

    def test_init_sets_remote_id_from_pk_field(self):
        from tests.models import FakeProduct
        product = FakeProduct(id=42, name='Test')
        assert product.remote_id == 42

    def test_json_returns_raw_data(self):
        from tests.models import FakeProduct
        data = {'id': 1, 'name': 'Widget', 'price': 9.99, 'stock': 5, 'category': 'misc'}
        product = FakeProduct(**data)
        raw = product.json()
        assert raw['name'] == 'Widget'
        assert raw['price'] == 9.99


class TestRemoteModelSave:
    """Tests for save() (create and update paths)."""

    def test_save_new_instance(self, mock_product_model):
        from tests.models import FakeProduct
        product = FakeProduct(name='NewItem', price=5.00, stock=1, category='test')
        product.save()
        # After save, the product should have a remote_id
        assert product.remote_id is not None

    def test_save_existing_instance_updates(self, mock_product_model):
        from tests.models import FakeProduct
        product = FakeProduct.objects.get(id=1)
        product.name = 'UpdatedWidget'
        product.save()

        updated = FakeProduct.objects.get(id=1)
        assert updated.name == 'UpdatedWidget'

    def test_save_force_insert_and_update_raises(self, mock_product_model):
        from tests.models import FakeProduct
        product = FakeProduct(id=1, name='Test')
        with pytest.raises(ValueError):
            product.save(force_insert=True, force_update=True)


class TestRemoteModelDelete:
    """Tests for delete()."""

    def test_delete_instance(self, mock_product_model):
        from tests.models import FakeProduct
        product = FakeProduct.objects.get(id=1)
        product.delete()
        assert product.remote_id is None

    def test_delete_without_pk_raises(self, mock_product_model):
        from tests.models import FakeProduct
        product = FakeProduct(name='NoPK')
        product.remote_id = None
        with pytest.raises(ValueError):
            product.delete()


def old_style_backend():
    """A backend written against BaseBackend before it declared get_instance=."""
    from remote_framework.backends.base import BaseBackend

    class OldStyle(BaseBackend):
        def __init__(self):
            super().__init__(config=None, timeout=1, max_retries=0)
            self.deleted = []

        def delete(self, model, remote_id):
            self.deleted.append(remote_id)

        def list(self, model, filters=None, limit=None, offset=None, ordering=None):
            raise NotImplementedError

        def get(self, model, remote_id):
            raise NotImplementedError

        def create(self, model, data):
            raise NotImplementedError

        def update(self, model, remote_id, data):
            raise NotImplementedError

    return OldStyle()


class TestDeletingThroughAHandWrittenBackend:
    """Django's RemoteModel.delete() and a backend of the user's own (ADR-034)."""

    @pytest.fixture
    def backend(self):
        from tests.models import FakeProduct
        backend = old_style_backend()
        FakeProduct.objects.set_backend(backend)
        yield backend
        FakeProduct.objects.set_backend(None)

    def test_a_plain_delete_does_not_pass_get_instance(self, backend):
        from tests.models import FakeProduct
        product = FakeProduct(id=3, name='Widget')
        product.delete()
        assert backend.deleted == [3]
        assert product.remote_id is None

    def test_asking_for_the_instance_still_passes_it(self, mock_product_model):
        from tests.models import FakeProduct
        product = FakeProduct.objects.get(id=1)
        returned = product.delete(get_instance=True)
        assert returned.name == product.name


class TestRemoteModelSerializable:
    """Tests for _get_serializable_data()."""

    def test_returns_all_non_pk_fields(self):
        from tests.models import FakeProduct
        product = FakeProduct(id=1, name='Widget', price=9.99, stock=5, category='tools')
        data = product._get_serializable_data()
        assert 'name' in data
        assert 'price' in data
        # remote_id (pk) should not be in serializable data
        assert 'remote_id' not in data

    def test_returns_specific_update_fields(self):
        from tests.models import FakeProduct
        product = FakeProduct(id=1, name='Widget', price=9.99, stock=5, category='tools')
        data = product._get_serializable_data(update_fields=['name', 'price'])
        assert 'name' in data
        assert 'price' in data
        assert 'stock' not in data


# --- declared from a contract (ADR-031) -------------------------------------------

import datetime  # noqa: E402
import typing  # noqa: E402
from decimal import Decimal  # noqa: E402

from django.db import models  # noqa: E402
from django.test.utils import isolate_apps  # noqa: E402

from remote_framework import Field, Message, Resource, action, service  # noqa: E402
from remote_framework.django import RemoteModel  # noqa: E402
from remote_framework.exceptions import (  # noqa: E402
    ConfigurationError,
    InvalidFilter,
    RemoteValidationError,
)
from remote_framework.testing import fake  # noqa: E402

UTC = datetime.timezone.utc


class Destino(Message):
    calle: str = Field(min_length=1)
    cp: typing.Optional[str] = Field(default=None, pattern=r'^[0-9]{5}$')


@service(name='almacen', version='v2')
class Almacen:
    class Existencia(Resource, operations=['list', 'get', 'create', 'update', 'delete']):
        sku: str = Field(pk=True, read_only=False, max_length=12,
                         filterable=['exact', 'in'], orderable=True)
        cantidad: int = Field(ge=0, filterable=['gt'])
        precio: Decimal = Field(gt=Decimal('0'))
        alta: typing.Optional[datetime.datetime]
        etiquetas: list[str] = Field(default=[])
        destino: typing.Optional[Destino] = Field(default=None)
        reservada: int = Field(read_only=True, initial=0)

        @action(idempotent=True)
        def reservar(self, cantidad: typing.Annotated[int, Field(ge=1)]) -> 'Existencia': ...  # noqa: F821

        @action()
        def etiqueta(self) -> Destino: ...

        @action()
        def avisar(self) -> None: ...

    class Movimiento(Resource):          # list and get, nothing else
        id: int = Field(pk=True)
        sku: str


class Existencia(RemoteModel, contract=Almacen.Existencia):
    class Meta:
        app_label = 'tests'
        verbose_name_plural = 'existencias'


class Movimiento(RemoteModel, contract=Almacen.Movimiento):
    class Meta:
        app_label = 'tests'


RAN = []


def reservar(record, cantidad):
    RAN.append(cantidad)
    if record['cantidad'] - record['reservada'] < cantidad:
        from remote_framework.handler import InvalidInput
        raise InvalidInput({'cantidad': ['no hay tantas']})
    return {'reservada': record['reservada'] + cantidad}


def etiqueta(record):
    return record['destino'] or Destino(calle='Recogida')


ACCIONES = {'Existencia': {'reservar': reservar, 'etiqueta': etiqueta,
                           'avisar': lambda record: None}}


def filas():
    return {'Existencia': [
        {'sku': 'A-1', 'cantidad': 10, 'precio': Decimal('9.50'),
         'alta': datetime.datetime(2024, 1, 2, 3, tzinfo=UTC), 'etiquetas': ['m8'],
         'destino': {'calle': 'Mayor 1', 'cp': '28001'}, 'reservada': 0},
        {'sku': 'B-1', 'cantidad': 2, 'precio': Decimal('1'), 'alta': None,
         'etiquetas': [], 'destino': None, 'reservada': 0}],
        'Movimiento': [{'id': 1, 'sku': 'A-1'}]}


@pytest.fixture
def almacen():
    RAN.clear()
    with fake(Almacen, seed=filas(), actions=ACCIONES) as served:
        yield served


class TestDeclaredFromAContract:
    def test_the_key_the_endpoint_and_the_service_come_from_the_contract(self):
        assert Existencia.pk_field == 'sku'
        assert Existencia.remote_service == 'almacen'
        assert Existencia.remote_endpoint == 'v2/existencias/'
        assert not Existencia._meta.managed
        assert Existencia.check() == []

    def test_over_grpc_it_finds_the_lock_next_to_the_contracts_module(self, settings):
        # The committed lock is looked for beside the module that declares the
        # @service class; handed only the spec, the backend could not know
        # where, and every model without lock= in its settings failed.
        import os
        settings.REMOTE_SERVICES = {'almacen': {'url': 'grpc://127.0.0.1:1'}}
        Existencia.objects.reset_backend()
        try:
            with pytest.raises(Exception) as caught:
                Existencia.objects.get_backend()
        finally:
            Existencia.objects.reset_backend()
        expected = os.path.join(os.path.dirname(__file__), 'almacen.v2.lock.json')
        assert f'has no protobuf lock ({expected})' in str(caught.value)

    def test_the_fields_are_the_contracts_and_no_others(self):
        names = [f.name for f in Existencia._meta.fields]
        # No `id`: RemoteModel's default key field is not this contract's key.
        assert names == ['remote_id', 'sku', 'cantidad', 'precio', 'alta', 'etiquetas',
                         'destino', 'reservada']

    def test_the_fake_attaches_it_by_its_service(self, almacen):
        assert Existencia.objects.get(pk='A-1').cantidad == 10

    def test_a_record_arrives_in_the_contracts_types(self, almacen):
        record = Existencia.objects.get(sku='A-1')
        assert record.precio == Decimal('9.50')
        assert record.alta == datetime.datetime(2024, 1, 2, 3, tzinfo=UTC)
        # A message is what a JSONField holds: its wire form.
        assert record.destino == {'calle': 'Mayor 1', 'cp': '28001'}
        assert record.remote_id == 'A-1'

    def test_a_missing_key_is_the_models_does_not_exist(self, almacen):
        # The admin and get_object_or_404 catch Model.DoesNotExist, and nothing else.
        with pytest.raises(Existencia.DoesNotExist):
            Existencia.objects.get(pk='Z-9')

    def test_a_query_the_contract_does_not_declare_is_refused_before_the_request(self, almacen):
        with pytest.raises(InvalidFilter, match='precio__lt: not a filter of Existencia'):
            list(Existencia.objects.filter(precio__lt=1))
        with pytest.raises(InvalidFilter, match='cannot be ordered by cantidad'):
            list(Existencia.objects.order_by('cantidad'))


class TestWritingThroughTheContract:
    def test_create_sends_only_what_a_write_may_carry(self, almacen):
        # reservada is read-only: sent, it would be refused or ignored; the
        # service starts it at its initial value.
        created = Existencia.objects.create(sku='N-1', cantidad=3, precio=Decimal('2'),
                                            destino=Destino(calle='Sol 2'))
        row = Existencia(sku='N-2', cantidad=1, precio=Decimal('1'), reservada=99)
        row.save(force_insert=True)

        assert created.destino == {'calle': 'Sol 2', 'cp': None}
        assert Existencia.objects.get(pk='N-2').reservada == 0

    def test_a_write_carries_no_read_only_field_and_an_update_no_key(self):
        # A server generated from the contract ignores a read-only field it is
        # sent; another one may not, and a changed key is not an update.
        record = Existencia(sku='A-1', cantidad=1, precio=Decimal('1'), reservada=5)
        assert set(record._get_serializable_data()) == {
            'sku', 'cantidad', 'precio', 'alta', 'etiquetas', 'destino'}
        assert set(record._get_serializable_data(creating=False)) == {
            'cantidad', 'precio', 'alta', 'etiquetas', 'destino'}

    def test_full_clean_asks_the_service_nothing(self):
        # Django's uniqueness check would query remote_id, a filter no
        # contract declares; with no backend attached it could not even try.
        Existencia(sku='A-1', cantidad=1, precio=Decimal('1')).full_clean()

    def test_an_update_sends_the_writable_fields_without_the_key(self, almacen):
        record = Existencia.objects.get(pk='A-1')
        record.cantidad, record.reservada = 4, 50
        record.save()

        fetched = Existencia.objects.get(pk='A-1')
        assert (fetched.cantidad, fetched.reservada) == (4, 0)

    @pytest.mark.parametrize('values, expected', [
        ({'cantidad': -1}, 'cantidad (less than its minimum of 0 (ge))'),
        ({'destino': {'calle': ''}}, 'destino (calle: shorter than its min_length of 1)'),
    ])
    def test_a_value_the_contract_rules_out_is_not_sent(self, almacen, values, expected):
        record = Existencia.objects.get(pk='A-1')
        for name, value in values.items():
            setattr(record, name, value)
        with pytest.raises(RemoteValidationError) as caught:
            record.save()
        assert expected in str(caught.value)
        assert caught.value.status_code is None        # no request was made
        assert Existencia.objects.get(pk='A-1').cantidad == 10

    def test_an_operation_the_contract_does_not_allow_is_refused(self, almacen):
        movimiento = Movimiento.objects.get(pk=1)
        with pytest.raises(InvalidFilter, match="Movimiento does not allow 'update'"):
            movimiento.save()
        with pytest.raises(InvalidFilter, match="does not allow 'delete'"):
            movimiento.delete()
        with pytest.raises(InvalidFilter, match="does not allow 'create'"):
            Movimiento.objects.create(sku='x')


class TestAForm:
    def form(self, **data):
        from django import forms

        class ExistenciaForm(forms.ModelForm):
            class Meta:
                model = Existencia
                fields = '__all__'
        return ExistenciaForm(data=data)

    def test_it_shows_the_writable_fields_of_the_contract(self):
        assert list(self.form().fields) == ['sku', 'cantidad', 'precio', 'alta',
                                            'etiquetas', 'destino']

    def test_it_names_what_the_contract_rules_out_field_by_field(self):
        form = self.form(sku='F-1', cantidad='-2', precio='0', etiquetas='[]',
                         destino='{"calle": "", "cp": "1"}')
        assert not form.is_valid()
        assert form.errors == {
            'cantidad': ['less than its minimum of 0 (ge)'],
            'precio': ['not greater than 0 (gt)'],
            'destino': ['calle: shorter than its min_length of 1; '
                        'cp: not a match for its pattern ^[0-9]{5}$']}

    def test_a_valid_form_saves_through_the_service(self, almacen):
        form = self.form(sku='F-2', cantidad='5', precio='1.25', etiquetas='["x"]',
                         destino='{"calle": "Luna 3"}')
        assert form.is_valid(), form.errors
        form.instance.save(force_insert=True)
        assert Existencia.objects.get(pk='F-2').destino == {'calle': 'Luna 3', 'cp': None}


class TestActionsAreMethods:
    def test_a_record_answer_updates_the_instance(self, almacen):
        record = Existencia.objects.get(pk='A-1')
        assert record.reservar(cantidad=3) is record
        assert record.reservada == 3
        assert Existencia.objects.get(pk='A-1').reservada == 3

    def test_a_message_answer_is_the_message_and_none_is_none(self, almacen):
        assert Existencia.objects.get(pk='B-1').etiqueta() == Destino(calle='Recogida')
        assert Existencia.objects.get(pk='B-1').avisar() is None

    def test_the_parameters_are_judged_before_the_request(self, almacen):
        record = Existencia.objects.get(pk='A-1')
        with pytest.raises(InvalidFilter, match=r'reservar\(\) takes cantidad; missing'):
            record.reservar()
        with pytest.raises(RemoteValidationError, match='less than its minimum of 1'):
            record.reservar(cantidad=0)
        assert RAN == []

    def test_a_key_makes_a_repeat_run_once(self, almacen):
        record = Existencia.objects.get(pk='A-1')
        record.reservar(cantidad=2, idempotency_key='pedido-7')
        record.reservar(cantidad=2, idempotency_key='pedido-7')
        assert RAN == [2] and Existencia.objects.get(pk='A-1').reservada == 2

    def test_an_unsaved_record_has_nothing_to_act_on(self):
        with pytest.raises(ValueError, match='save\\(\\) it first'):
            Existencia(cantidad=1).reservar(cantidad=1)


class TestTheClassIsTheContracts:
    def declare(self, contract, **body):
        body.setdefault('Meta', type('Meta', (), {'app_label': 'tests'}))
        body['__module__'] = __name__
        return type(RemoteModel)('Declarado', (RemoteModel,), body, contract=contract)

    @isolate_apps('tests')
    def test_every_thing_the_body_could_contradict_is_named_at_once(self):
        with pytest.raises(ConfigurationError) as caught:
            self.declare(Almacen.Existencia, cantidad=models.IntegerField(),
                         pk_field='sku', remote_endpoint='x/', remote_service='y',
                         Meta=type('Meta', (), {'app_label': 'tests', 'managed': True}))
        message = str(caught.value)
        for expected in ('cantidad: a field declared in the class', 'pk_field: comes from',
                         'remote_endpoint: comes from', 'remote_service: comes from',
                         'Meta.managed = True'):
            assert expected in message

    @isolate_apps('tests')
    def test_methods_and_configuration_are_the_bodys(self):
        model = self.declare(Almacen.Movimiento, remote_timeout=3,
                             describe=lambda self: f'{self.id}: {self.sku}')
        assert model.remote_timeout == 3 and model(id=1, sku='A').describe() == '1: A'

    @isolate_apps('tests')
    def test_a_field_or_action_that_would_hide_the_model_is_refused(self):
        @service(name='raro', version='v1')
        class Raro:
            class Cosa(Resource):
                id: int = Field(pk=True)
                json: str

                @action()
                def clean(self) -> None: ...

        with pytest.raises(ConfigurationError) as caught:
            self.declare(Raro.Cosa)
        assert "Cosa.json: a RemoteModel already has 'json'" in str(caught.value)
        assert "Cosa.clean(): the action would hide 'clean'" in str(caught.value)

    @pytest.mark.parametrize('contract, expected', [
        (Almacen, 'takes a Resource of a service'),
        (Resource, 'takes a Resource of a service'),
    ])
    def test_contract_is_a_resource(self, contract, expected):
        with pytest.raises(TypeError, match=expected):
            self.declare(contract)

    def test_a_resource_outside_a_service_is_refused(self):
        class Suelta(Resource):
            id: int = Field(pk=True)
        with pytest.raises(TypeError, match='not declared inside a @service class'):
            self.declare(Suelta)


class TestWrittenByHand:
    @isolate_apps('tests')
    def test_a_primary_key_gets_the_advice_not_e026(self):
        class Escrita(RemoteModel):
            sku = models.CharField(max_length=10, primary_key=True)

            class Meta:
                app_label = 'tests'
                managed = False

        errors = Escrita.check()
        assert [error.id for error in errors] == ['remote_framework.E001']
        assert "pk_field = 'sku'" in errors[0].hint

    @isolate_apps('tests')
    def test_it_is_refused_a_grpc_section_with_the_reason(self, settings):
        settings.REMOTE_SERVICES = {'almacen_grpc': {'url': 'grpc://127.0.0.1:1'}}

        class PorGrpc(RemoteModel):
            sku = models.CharField(max_length=10)
            remote_service = 'almacen_grpc'

            class Meta:
                app_label = 'tests'
                managed = False

        with pytest.raises(Exception, match='written by hand, which speaks HTTP'):
            PorGrpc.objects.get_backend()


class TestTheOldAddress:
    def test_importing_the_module_alone_does_not_warn(self):
        # Django imports an app's models module on setup; that is not a use
        # of the old name.
        import importlib
        import warnings

        import remote_framework.models as old

        with warnings.catch_warnings():
            warnings.simplefilter('error')
            importlib.reload(old)

    def test_the_old_name_is_the_django_model_and_says_where_it_went(self):
        with pytest.warns(DeprecationWarning,
                          match='from remote_framework.django import RemoteModel') as caught:
            from remote_framework.models import RemoteModel as Old

        assert Old is RemoteModel
        assert caught[0].filename == __file__

    def test_a_name_it_never_had_is_still_an_attribute_error(self):
        import remote_framework.models as old

        with pytest.raises(AttributeError):
            getattr(old, "NoSuchThing")  # noqa: B009
