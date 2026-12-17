"""Pydantic models generated from the contract: what each purpose accepts and refuses."""
import datetime
import typing
from decimal import Decimal

import pytest

pydantic = pytest.importorskip('pydantic')

from remote_framework import Field, Message, Resource, service  # noqa: E402
from remote_framework.pydantic import model_of  # noqa: E402
from remote_framework.remote_model import RemoteModel  # noqa: E402
from remote_framework.testing import fake  # noqa: E402

UTC = datetime.timezone.utc


class Direccion(Message):
    calle: str = Field(min_length=1)
    postal: str = Field(pattern=r'[0-9]{5}')


@service(name='tienda', version='v1')
class Tienda:
    class Pedido(Resource, operations=['list', 'get', 'create', 'update']):
        id: int = Field(pk=True)
        cliente: str = Field(max_length=20)
        total: Decimal = Field(ge=0)
        unidades: int = Field(gt=0, default=1)
        estado: typing.Literal['abierto', 'enviado'] = Field(default='abierto')
        notas: typing.Optional[str]
        etiquetas: list[str] = Field(default=[])
        envio: Direccion
        alta: datetime.datetime = Field(read_only=True)


class Pedido(RemoteModel, contract=Tienda.Pedido):
    pass


RECORD = {'id': 1, 'cliente': 'Ana', 'total': Decimal('10.50'), 'unidades': 2,
          'estado': 'abierto', 'notas': None, 'etiquetas': ['urgente'],
          'envio': {'calle': 'Obispo 5', 'postal': '10100'},
          'alta': datetime.datetime(2024, 3, 1, tzinfo=UTC)}

ENVIO = {'calle': 'Obispo 5', 'postal': '10100'}


def pedidos():
    return fake(Tienda, seed={'Pedido': [RECORD]},
                generate={'Pedido': {'alta': lambda: datetime.datetime.now(UTC)}})


class TestRead:
    def test_a_record_of_the_client_validates_as_it_is(self):
        double = pedidos()
        record = double.client().Pedido.get(1)

        out = model_of(Tienda.Pedido).model_validate(record)

        assert out.model_dump() == RECORD

    def test_every_field_is_required_as_every_answer_carries_them_all(self):
        with pytest.raises(pydantic.ValidationError) as raised:
            model_of(Tienda.Pedido)(id=1)

        missing = {error['loc'][0] for error in raised.value.errors()}
        assert missing == set(RECORD) - {'id'}

    def test_the_model_of_a_remote_model_is_the_model_of_its_contract(self):
        assert model_of(Pedido) is model_of(Tienda.Pedido)
        assert model_of(Tienda.Pedido).__name__ == 'Pedido'


class TestCreate:
    def test_only_writable_fields_and_the_required_ones_without_default(self):
        Crear = model_of(Tienda.Pedido, purpose='create')

        nuevo = Crear(cliente='Ana', total='3', envio=ENVIO, notas=None)

        assert Crear.__name__ == 'PedidoCreate'
        assert set(Crear.model_fields) == set(RECORD) - {'id', 'alta'}
        assert (nuevo.unidades, nuevo.estado, nuevo.etiquetas) == (1, 'abierto', [])
        with pytest.raises(pydantic.ValidationError, match='cliente'):
            Crear(total='3', envio=ENVIO)

    def test_a_default_list_is_each_models_own(self):
        Crear = model_of(Tienda.Pedido, purpose='create')
        first = Crear(cliente='Ana', total='3', envio=ENVIO)
        first.etiquetas.append('x')

        assert Crear(cliente='Ana', total='3', envio=ENVIO).etiquetas == []

    def test_a_field_the_service_sets_is_refused_rather_than_dropped(self):
        with pytest.raises(pydantic.ValidationError, match='alta'):
            model_of(Tienda.Pedido, purpose='create')(
                cliente='Ana', total='3', envio=ENVIO, alta=RECORD['alta'])

    @pytest.mark.parametrize('field, value', [
        ('cliente', 'x' * 21),                   # max_length
        ('total', '-1'),                         # ge
        ('unidades', 0),                         # gt
        ('estado', 'perdido'),                   # choices
        ('envio', {'calle': 'Obispo', 'postal': '1010'}),     # pattern, nested
        ('envio', {'calle': '', 'postal': '10100'}),          # min_length, nested
        ('cliente', None),                       # not nullable
    ])
    def test_what_the_contract_rules_out_is_refused(self, field, value):
        values = {'cliente': 'Ana', 'total': '3', 'envio': ENVIO, field: value}

        with pytest.raises(pydantic.ValidationError):
            model_of(Tienda.Pedido, purpose='create')(**values)

    def test_a_pattern_is_searched_in_the_value_as_the_contract_does(self):
        # Not anchored, as in JSON Schema: what the service accepts, the model
        # accepts. A contract that means the whole value writes ^...$.
        envio = {'calle': 'Obispo', 'postal': 'cp 10100'}
        values = {'cliente': 'Ana', 'total': Decimal('3'), 'envio': envio}

        model_of(Tienda.Pedido, purpose='create')(**values)
        created = pedidos().client().Pedido.create(**values)

        assert created.envio.postal == 'cp 10100'


class TestUpdate:
    def test_every_field_is_optional_and_only_what_was_given_is_sent(self):
        Cambio = model_of(Tienda.Pedido, purpose='update')

        cambio = Cambio(total='4.25')

        assert Cambio.__name__ == 'PedidoUpdate'
        assert cambio.model_dump(exclude_unset=True) == {'total': Decimal('4.25')}

    def test_a_given_value_is_still_checked(self):
        with pytest.raises(pydantic.ValidationError):
            model_of(Tienda.Pedido, purpose='update')(unidades=0)


class TestMessages:
    def test_a_message_has_one_model_whatever_the_purpose(self):
        assert model_of(Direccion) is model_of(Direccion, purpose='update')
        assert model_of(Direccion)(**ENVIO).postal == '10100'


class TestArguments:
    def test_the_same_arguments_answer_the_same_class(self):
        assert model_of(Tienda.Pedido, 'create') is model_of(Tienda.Pedido, purpose='create')

    def test_an_unknown_purpose_names_the_known_ones(self):
        with pytest.raises(ValueError, match='read, create, update'):
            model_of(Tienda.Pedido, purpose='delete')

    def test_anything_else_is_refused(self):
        with pytest.raises(TypeError, match='not a Resource, a Message or a RemoteModel'):
            model_of(dict)


@pytest.mark.fastapi
class TestFastAPI:
    def test_a_response_model_documents_and_checks_what_a_route_answers(self):
        fastapi = pytest.importorskip('fastapi')
        from fastapi.testclient import TestClient

        double = pedidos()
        app = fastapi.FastAPI()

        @app.get('/pedidos/{pk}', response_model=model_of(Tienda.Pedido))
        def pedido(pk: int):
            return double.client().Pedido.get(pk)

        answer = TestClient(app).get('/pedidos/1')

        assert answer.status_code == 200
        assert answer.json()['envio'] == ENVIO
        assert 'Pedido' in app.openapi()['components']['schemas']
