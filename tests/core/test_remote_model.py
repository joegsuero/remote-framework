"""RemoteModel without Django: a record of the contract that saves and acts on itself."""
import asyncio
import copy
import datetime
import pickle
import typing
import uuid
from decimal import Decimal

import pytest

from remote_framework import Field, Message, Resource, action, remote_model, service
from remote_framework.exceptions import (
    ConfigurationError,
    InvalidFilter,
    ObjectDoesNotExist,
    RemoteValidationError,
)
from remote_framework.remote_model import RemoteModel, declared_models
from remote_framework.testing import fake

UTC = datetime.timezone.utc
MOMENT = datetime.datetime(2024, 1, 1, 9, 30, tzinfo=UTC)


class Destino(Message):
    calle: str = Field(min_length=1)


@service(name='almacen', version='v2')
class Almacen:
    class Existencia(Resource, operations=['list', 'get', 'create', 'update', 'delete']):
        sku: str = Field(pk=True, read_only=False, max_length=12, filterable=['in'],
                         orderable=True)
        cantidad: int = Field(ge=0)
        etiquetas: list[str] = Field(default=[])
        reservada: int = Field(read_only=True, initial=0)

        @action(idempotent=True)
        def reservar(self, cantidad: typing.Annotated[int, Field(ge=1)]) -> 'Existencia': ...  # noqa: F821

        @action()
        def etiqueta(self) -> Destino: ...

        @action()
        def avisar(self) -> None: ...

    class Movimiento(Resource):              # list and get, nothing else
        id: int = Field(pk=True)
        alta: datetime.datetime = Field(read_only=True)
        nota: str | None


class Existencia(RemoteModel, contract=Almacen.Existencia):
    def libre(self):
        return self.cantidad - self.reservada


class Movimiento(RemoteModel, contract=Almacen.Movimiento):
    pass


SEED = {
    'Existencia': [{'sku': 'eje-8', 'cantidad': 10, 'etiquetas': ['rojo'], 'reservada': 0},
                   {'sku': 'eje-9', 'cantidad': 4, 'etiquetas': [], 'reservada': 1}],
    'Movimiento': [{'id': 1, 'alta': MOMENT, 'nota': None}],
}


def reservar(record, cantidad):
    return {'reservada': record['reservada'] + cantidad}


ACTIONS = {'Existencia': {
    'reservar': reservar,
    'etiqueta': lambda record: {'calle': f"pasillo de {record['sku']}"},
    'avisar': lambda record: None}}


def almacen_fake(seed=SEED):
    return fake(Almacen, seed=seed, actions=ACTIONS)


@pytest.fixture
def almacen():
    double = almacen_fake()
    with double:
        yield double


def writes(double):
    return [(call.method, call.path, call.body) for call in double.calls
            if call.method != 'GET']


class TestDeclaring:
    def test_the_model_is_a_record_of_the_declaration(self, almacen):
        existencia = Existencia.objects.get(pk='eje-8')

        assert isinstance(existencia, Almacen.Existencia)
        assert existencia.libre() == 10
        assert repr(existencia) == "<Existencia sku='eje-8'>"

    def test_it_is_the_package_remote_model(self):
        import remote_framework

        assert remote_framework.RemoteModel is RemoteModel

    @pytest.mark.parametrize('body', [
        {'Meta': type('Meta', (), {'managed': False})},
        {'nombre': type('CharField', (), {'contribute_to_class': lambda *a: None})()},
    ], ids=['a Meta', 'a Django field'])
    def test_a_body_written_for_the_django_model_says_where_it_went(self, body):
        # remote_framework.RemoteModel once was the Django model; code
        # written for it must fail at the class, naming the import to change.
        with pytest.raises(TypeError, match='from remote_framework.django import RemoteModel'):
            type('Producto', (RemoteModel,), dict(body))
        with pytest.raises(TypeError, match='from remote_framework.django import RemoteModel'):
            RemoteModel.__class__('Producto', (RemoteModel,), dict(body),
                                  contract=Almacen.Existencia)

    def test_contract_takes_a_resource_declared_in_a_service(self):
        class Suelta(Resource):
            id: int = Field(pk=True)

        with pytest.raises(TypeError, match='contract= takes a Resource'):
            class Mal(RemoteModel, contract=Destino):
                pass
        with pytest.raises(TypeError, match='not declared inside a @service'):
            class Sola(RemoteModel, contract=Suelta):
                pass

    def test_what_the_contract_decides_cannot_be_set_in_the_body(self):
        with pytest.raises(ConfigurationError) as raised:
            class Otra(RemoteModel, contract=Almacen.Existencia):
                cantidad = 3

                def reservar(self):
                    pass

        assert 'cantidad: a field of the contract' in str(raised.value)
        assert 'reservar: an action of the contract' in str(raised.value)

    def test_a_field_named_like_a_model_attribute_is_refused_and_the_client_stays_plain(self):
        @service(name='raro', version='v1')
        class Raro:
            class Cosa(Resource, operations=['get', 'update']):
                id: int = Field(pk=True)
                save: bool

        with pytest.raises(ConfigurationError, match='save: a field with the name of a model'):
            class Cosa(RemoteModel, contract=Raro.Cosa):
                pass

        double = fake(Raro, seed={'Cosa': [{'id': 1, 'save': True}]})
        record = double.client().Cosa.get(1)

        # Records as before: the field, not a method that would hide it.
        assert record.save is True
        assert type(record) is Raro.Cosa

    def test_a_base_without_contract_holds_shared_methods_and_has_no_records(self):
        class Comun(RemoteModel):
            def etiqueta_corta(self):
                return f'[{self.pk}]'

        class ConBase(Comun, contract=Almacen.Movimiento):
            pass

        assert ConBase(id=4).etiqueta_corta() == '[4]'
        with pytest.raises(TypeError, match='not a model of any resource'):
            Comun()

    def test_a_model_has_one_contract(self):
        with pytest.raises(TypeError, match='a model has one contract'):
            class Doble(Existencia, contract=Almacen.Movimiento):
                pass

    def test_each_model_has_its_own_does_not_exist(self, almacen):
        with pytest.raises(Existencia.DoesNotExist):
            Existencia.objects.get(pk='nada')

        assert issubclass(Existencia.DoesNotExist, ObjectDoesNotExist)
        assert not issubclass(Existencia.DoesNotExist, Movimiento.DoesNotExist)

    def test_a_record_built_in_code_takes_only_its_fields_by_name(self):
        with pytest.raises(TypeError, match='has no field color'):
            Existencia(sku='x', color='rojo')
        with pytest.raises(TypeError, match='by name'):
            Existencia('x')

    def test_unset_fields_start_at_their_default_or_initial_value(self):
        nueva = Existencia(sku='eje-10')

        assert (nueva.cantidad, nueva.etiquetas, nueva.reservada) == (None, [], 0)
        # A default list is the record's own, not the contract's.
        nueva.etiquetas.append('x')
        assert Existencia(sku='eje-11').etiquetas == []


class TestReading:
    def test_queries_answer_records_of_the_model(self, almacen):
        found = list(Existencia.objects.filter(sku__in=['eje-8', 'eje-9']).order_by('-sku'))

        assert [type(e) for e in found] == [Existencia, Existencia]
        assert [e.sku for e in found] == ['eje-9', 'eje-8']
        assert Existencia.objects.count() == 2

    def test_a_query_the_contract_does_not_allow_fails_before_the_request(self, almacen):
        with pytest.raises(InvalidFilter):
            list(Existencia.objects.filter(cantidad__gt=3))

        assert almacen.calls == []

    def test_get_by_key_is_read_from_the_item_url(self, almacen):
        Existencia.objects.get(pk='eje-9')

        assert [(c.method, c.path) for c in almacen.calls] == [('GET', '/v2/existencias/eje-9/')]

    def test_refresh_reads_again_and_drops_the_unsaved_change(self, almacen):
        existencia = Existencia.objects.get(pk='eje-8')
        existencia.cantidad = 99
        almacen.Existencia.store.update('eje-8', {'cantidad': 7})

        existencia.refresh()

        assert existencia.cantidad == 7
        assert existencia.changed_fields == ()


class TestWhatIsKeptToKnowWhatChanged:
    """Copied only if it could be changed in place: it was most of reading a list."""

    @pytest.mark.parametrize('value', [
        None, True, 3, 1.5, 'x', Decimal('1.50'), datetime.date(2026, 5, 1),
        datetime.datetime(2026, 5, 1, tzinfo=datetime.timezone.utc), uuid.uuid4()])
    def test_what_cannot_change_is_kept_as_it_is(self, value, monkeypatch):
        monkeypatch.setattr(remote_model, 'copy', None)
        assert remote_model._apart(value) is value

    @pytest.mark.parametrize('value', [['x'], [['x']], {'a': ['x']}])
    def test_what_can_is_copied_whole(self, value):
        kept = remote_model._apart(value)
        assert kept == value and kept is not value
        inner = next(iter(value.values() if isinstance(value, dict) else value))
        if not isinstance(inner, str):
            assert next(iter(kept.values() if isinstance(kept, dict) else kept)) is not inner


class TestSaving:
    def test_save_sends_only_what_changed(self, almacen):
        existencia = Existencia.objects.get(pk='eje-8')
        existencia.cantidad = 12

        existencia.save()

        assert writes(almacen) == [('PATCH', '/v2/existencias/eje-8/', {'cantidad': 12})]
        assert existencia.changed_fields == ()

    def test_a_change_made_meanwhile_by_someone_else_survives(self, almacen):
        # What PATCHing only the changes is for: a whole-record write would
        # put back the etiquetas this record read.
        existencia = Existencia.objects.get(pk='eje-8')
        almacen.Existencia.store.update('eje-8', {'etiquetas': ['azul']})
        existencia.cantidad = 12

        existencia.save()

        assert existencia.etiquetas == ['azul']

    def test_nothing_changed_sends_nothing(self, almacen):
        existencia = Existencia.objects.get(pk='eje-8')
        existencia.cantidad = 10          # the value it already had

        existencia.save()

        assert writes(almacen) == []

    def test_a_list_changed_in_place_is_a_change(self, almacen):
        existencia = Existencia.objects.get(pk='eje-8')
        existencia.etiquetas.append('frágil')

        existencia.save()

        assert writes(almacen) == [('PATCH', '/v2/existencias/eje-8/',
                                    {'etiquetas': ['rojo', 'frágil']})]

    def test_a_new_record_is_created_with_what_it_was_given(self, almacen):
        nueva = Existencia(sku='eje-10', cantidad=3)

        nueva.save()

        assert writes(almacen) == [('POST', '/v2/existencias/',
                                    {'sku': 'eje-10', 'cantidad': 3})]
        # It then holds what the service answered: the value it started at.
        assert (nueva.reservada, nueva.etiquetas) == (0, [])
        assert Existencia.objects.get(pk='eje-10').cantidad == 3

    def test_a_saved_new_record_is_then_patched(self, almacen):
        nueva = Existencia(sku='eje-10', cantidad=3)
        nueva.save()
        nueva.cantidad = 5

        nueva.save()

        assert writes(almacen)[-1] == ('PATCH', '/v2/existencias/eje-10/', {'cantidad': 5})

    def test_a_read_only_field_changed_is_refused_rather_than_dropped(self, almacen):
        existencia = Existencia.objects.get(pk='eje-8')
        existencia.cantidad = 12
        existencia.reservada = 5

        with pytest.raises(RemoteValidationError, match='reservada is set by the service'):
            existencia.save()
        assert writes(almacen) == []

    def test_a_value_the_contract_rules_out_is_not_sent(self, almacen):
        existencia = Existencia.objects.get(pk='eje-8')
        existencia.cantidad = -1

        with pytest.raises(RemoteValidationError, match='cantidad'):
            existencia.save()
        assert writes(almacen) == []

    def test_saving_where_the_contract_allows_no_update_fails_before_the_request(self, almacen):
        movimiento = Movimiento.objects.get(pk=1)
        movimiento.nota = 'revisado'

        with pytest.raises(InvalidFilter, match="does not allow 'update'"):
            movimiento.save()
        assert writes(almacen) == []

    def test_a_create_with_a_key_is_answered_once(self, almacen):
        Existencia(sku='eje-10', cantidad=3).save(idempotency_key='alta-10')
        repeated = Existencia(sku='eje-10', cantidad=3)

        repeated.save(idempotency_key='alta-10')

        assert repeated.sku == 'eje-10'
        assert Existencia.objects.count() == 3

    def test_objects_create_answers_a_saved_record(self, almacen):
        creada = Existencia.objects.create(sku='eje-12', cantidad=1)

        assert type(creada) is Existencia
        assert creada.changed_fields == ()


class TestDeleting:
    def test_delete_removes_it_from_the_service_and_keeps_it_here_as_new(self, almacen):
        existencia = Existencia.objects.get(pk='eje-9')

        existencia.delete()

        assert Existencia.objects.count() == 1
        existencia.save()                 # a create again, with its own key
        assert writes(almacen)[-1][0:2] == ('POST', '/v2/existencias/')
        assert Existencia.objects.get(pk='eje-9').cantidad == 4

    def test_a_key_the_service_assigned_is_forgotten_with_the_record(self, almacen):
        @service(name='diario', version='v1')
        class Diario:
            class Nota(Resource, operations=['get', 'create', 'delete']):
                id: int = Field(pk=True)
                texto: str

        class Nota(RemoteModel, contract=Diario.Nota):
            pass

        with fake(Diario, seed={'Nota': [{'id': 1, 'texto': 'hola'}]}):
            nota = Nota.objects.get(pk=1)
            nota.delete()

            assert (nota.id, nota.texto) == (None, 'hola')
            nota.save()                   # the service assigns it a new key
            assert nota.id == 2

    def test_what_needs_the_key_refuses_a_record_without_one(self):
        nueva = Movimiento(nota='x')

        for operation in (nueva.delete, nueva.refresh):
            with pytest.raises(ValueError, match="needs the record's key"):
                operation()


class TestActions:
    def test_an_action_that_answers_the_record_updates_this_one(self, almacen):
        existencia = Existencia.objects.get(pk='eje-8')

        answer = existencia.reservar(cantidad=2)

        assert answer is existencia
        assert (existencia.reservada, existencia.libre()) == (2, 8)
        assert existencia.changed_fields == ()

    def test_an_action_answers_its_message_or_nothing(self, almacen):
        existencia = Existencia.objects.get(pk='eje-8')

        assert existencia.etiqueta() == Destino(calle='pasillo de eje-8')
        assert existencia.avisar() is None

    def test_the_parameters_are_checked_before_the_request(self, almacen):
        existencia = Existencia.objects.get(pk='eje-8')

        with pytest.raises(RemoteValidationError):
            existencia.reservar(cantidad=0)
        with pytest.raises(InvalidFilter, match='unknown: prisa'):
            existencia.reservar(cantidad=1, prisa=True)
        assert writes(almacen) == []

    def test_it_will_not_drop_an_unsaved_change_by_adopting_the_answer(self, almacen):
        existencia = Existencia.objects.get(pk='eje-8')
        existencia.cantidad = 20

        with pytest.raises(ValueError, match='unsaved change to cantidad'):
            existencia.reservar(cantidad=1)
        assert writes(almacen) == []
        # An action that does not answer the record has nothing to drop.
        assert existencia.avisar() is None
        assert existencia.cantidad == 20

    def test_an_action_carries_the_callers_key(self, almacen):
        Existencia.objects.get(pk='eje-8').avisar(idempotency_key='aviso-1')

        assert almacen.calls[-1].headers['Idempotency-Key'] == 'aviso-1'


class TestClientRecords:
    def test_a_record_of_the_client_saves_itself(self, almacen):
        remote = almacen.client()
        existencia = remote.Existencia.get('eje-8')
        existencia.cantidad = 1

        existencia.save()

        assert writes(almacen) == [('PATCH', '/v2/existencias/eje-8/', {'cantidad': 1})]
        assert isinstance(existencia, Almacen.Existencia)
        assert existencia.reservar(cantidad=1).reservada == 1

    def test_it_equals_a_record_of_the_declaration_with_its_values_either_way(self, almacen):
        existencia = almacen.client().Existencia.get('eje-8')
        plain = Almacen.Existencia(**existencia.as_dict())

        assert existencia == plain
        assert plain == existencia
        assert existencia != Almacen.Existencia(**dict(existencia.as_dict(), cantidad=0))
        assert existencia != Existencia.objects.get(pk='eje-9')

    def test_it_crosses_a_pickle_as_a_record_of_the_declaration(self, almacen):
        existencia = almacen.client().Existencia.get('eje-8')

        back = pickle.loads(pickle.dumps(existencia))

        assert type(back) is Almacen.Existencia
        assert back == existencia

    def test_a_declared_model_crosses_a_pickle_as_itself(self, almacen):
        existencia = Existencia.objects.get(pk='eje-8')
        existencia.cantidad = 3

        back = pickle.loads(pickle.dumps(existencia))

        assert type(back) is Existencia
        assert back.changed_fields == ('cantidad',)

    def test_a_copy_keeps_its_class_and_its_own_lists(self, almacen):
        existencia = almacen.client().Existencia.get('eje-8')

        twin = copy.deepcopy(existencia)
        twin.etiquetas.append('x')

        assert type(twin) is type(existencia)
        assert existencia.etiquetas == ['rojo']
        assert type(copy.copy(existencia)) is type(existencia)

    def test_two_clients_do_not_share_a_backend(self, almacen):
        other = almacen_fake(seed={'Existencia': [
            {'sku': 'eje-8', 'cantidad': 500, 'etiquetas': [], 'reservada': 0}]})
        mine = almacen.client().Existencia.get('eje-8')
        theirs = other.client().Existencia.get('eje-8')
        theirs.cantidad = 501

        theirs.save()

        assert almacen.Existencia.store.get('eje-8')['cantidad'] == 10
        assert mine.cantidad == 10


class TestTesting:
    def test_a_fake_used_as_a_context_attaches_to_the_declared_models(self):
        double = almacen_fake()

        with double:
            assert Existencia.objects.backend is not None
            assert Existencia.objects.get(pk='eje-8').cantidad == 10
        assert Existencia.objects._backend_override is None
        assert Existencia in declared_models('almacen')

    def test_attach_points_a_model_at_the_fake(self):
        double = almacen_fake().attach(Movimiento)
        try:
            assert Movimiento.objects.get(pk=1).alta == MOMENT
        finally:
            double.detach()

    def test_set_backend_replaces_the_backend_until_undone(self):
        double = almacen_fake()
        Existencia.objects.set_backend(double.backend(versioned=False))
        try:
            assert Existencia.objects.count() == 2
        finally:
            Existencia.objects.set_backend(None)
        assert Existencia.objects._backend_override is None


class TestAwaited:
    @pytest.fixture
    def awaited(self):
        pytest.importorskip('httpcore')
        double = almacen_fake()
        Existencia.objects.set_backend(double.async_backend(versioned=False))
        yield double
        Existencia.objects.set_backend(None)

    def test_save_refresh_act_and_delete_awaited(self, awaited):
        async def scenario():
            existencia = await Existencia.objects.aget(sku__in=['eje-8'])
            existencia.cantidad = 11
            await existencia.asave()
            await existencia.areservar(cantidad=3)
            nueva = Existencia(sku='eje-20', cantidad=1)
            await nueva.asave()
            await nueva.adelete()
            awaited.Existencia.store.update('eje-8', {'cantidad': 2})
            await existencia.arefresh()
            return existencia.cantidad, existencia.reservada, await Existencia.objects.acount()

        assert asyncio.run(scenario()) == (2, 3, 2)
        assert [(c.method, c.body) for c in awaited.calls if c.method != 'GET'] == [
            ('PATCH', {'cantidad': 11}), ('POST', {'cantidad': 3}),
            ('POST', {'sku': 'eje-20', 'cantidad': 1}), ('DELETE', None)]

