"""The same contract, the same rows, two stores: the same answers.

The seed of the conformance suite of the plan (task 2.4). The handler is the
same code over both stores, so what is compared here is storage: the ORM over
a real table on one side, :class:`MemoryStore` -- what the generated fakes
will run on -- on the other. A query on which they disagree is a fake that
lies about production.
"""
import datetime
import uuid
from decimal import Decimal
from typing import Optional

import pytest

from remote_framework import Field, Resource, contract_of
from remote_framework.binding.rest import parse_list
from remote_framework.handler import InvalidInput, MemoryStore, ResourceHandler
from remote_framework.server import DjangoStore
from tests.serverapp.models import Producto as ProductoModel

UTC = datetime.timezone.utc


class Producto(Resource, operations=['list', 'get', 'create', 'update', 'delete'],
               page_size=3, max_page_size=10):
    id: int = Field(pk=True, filterable=['in', 'gt'])
    sku: str = Field(max_length=20, filterable=['exact', 'in', 'startswith'],
                     orderable=True)
    nombre: str = Field(max_length=100, filterable=['icontains', 'contains',
                                                    'endswith'],
                        searchable=True, orderable=True)
    precio: Decimal = Field(filterable=['lt', 'lte', 'gt', 'gte'], orderable=True)
    stock: Optional[int] = Field(filterable=['gt', 'isnull', 'exact'])
    activo: bool = Field(default=True, filterable=True)
    ratio: float = Field(default=0.0)
    alta: datetime.datetime = Field(filterable=['gte', 'lt'], orderable=True)
    caduca: Optional[datetime.date] = Field(filterable=['isnull'])
    lote: Optional[uuid.UUID] = Field(filterable=['exact'])


RESOURCE = contract_of(Producto)


def rows():
    def at(day):
        return datetime.datetime(2024, 1, 1, 10, tzinfo=UTC) + datetime.timedelta(days=day)
    return [
        {'id': 1, 'sku': 'A-1', 'nombre': 'Tornillo', 'precio': Decimal('9.99'),
         'stock': 10, 'activo': True, 'ratio': 0.5, 'alta': at(0),
         'caduca': None, 'lote': None},
        {'id': 2, 'sku': 'A-2', 'nombre': 'Tuerca', 'precio': Decimal('12345.1234567891'),
         'stock': None, 'activo': False, 'ratio': 1.0, 'alta': at(1),
         'caduca': datetime.date(2025, 1, 1), 'lote': uuid.UUID(int=5)},
        {'id': 3, 'sku': 'B-1', 'nombre': 'Arandela grande', 'precio': Decimal('0.5'),
         'stock': 0, 'activo': True, 'ratio': 2.0, 'alta': at(2),
         'caduca': None, 'lote': None},
        {'id': 4, 'sku': 'B-2', 'nombre': 'Tuerca ciega', 'precio': Decimal('0.75'),
         'stock': 3, 'activo': True, 'ratio': 0.0, 'alta': at(3),
         'caduca': None, 'lote': uuid.UUID(int=9)},
    ]


@pytest.fixture
def handlers(db, settings):
    settings.USE_TZ = True
    for row in rows():
        ProductoModel.objects.create(**row)
    return {
        'django': ResourceHandler(RESOURCE, DjangoStore(RESOURCE, ProductoModel.objects.all())),
        'memory': ResourceHandler(RESOURCE, MemoryStore(RESOURCE, rows())),
    }


QUERIES = [
    {},
    {'limit': '10'},
    {'limit': '2', 'offset': '1'},
    {'limit': '0'},
    {'id__in': '1,3,4'},
    {'id__gt': '2'},
    {'sku': 'A-2'},
    {'sku__in': 'A-1,B-2'},
    {'sku__startswith': 'B'},
    {'nombre__icontains': 'TUERCA'},
    {'nombre__contains': 'ciega'},
    {'nombre__endswith': 'grande'},
    {'precio__lt': '1'},
    {'precio__gte': '9.99'},
    {'precio__lte': '0.75', 'precio__gt': '0.5'},
    {'stock__gt': '2'},
    {'stock__isnull': 'true'},
    {'stock': '0'},
    {'exclude__stock__gt': '2'},
    {'exclude__stock': '0'},
    {'activo': 'false'},
    {'exclude__activo': 'false', 'limit': '10'},
    {'alta__gte': '2024-01-02T10:00:00Z'},
    {'alta__lt': '2024-01-03T10:00:00+00:00'},
    {'caduca__isnull': 'false'},
    {'lote': str(uuid.UUID(int=9))},
    {'search': 'tuerca'},
    {'search': 'tuerca ciega'},
    {'ordering': '-precio', 'limit': '10'},
    {'ordering': 'nombre', 'limit': '10'},
    {'ordering': '-alta,sku', 'limit': '2', 'offset': '1'},
]


def comparable(records):
    """Records with each decimal read as a number.

    The ORM answers a decimal at the scale of its column ('9.9900000000') and
    the memory store at the scale it was given ('9.99'). The contract fixes the
    value and not the scale, so both are right; comparing the text would only
    pin the column definition.
    """
    return [{**record, 'precio': Decimal(record['precio'])} for record in records]


@pytest.mark.parametrize('params', QUERIES, ids=lambda p: '&'.join(f'{k}={v}' for k, v in p.items()) or 'all')
def test_every_query_has_one_answer(handlers, params):
    answers = {}
    for name, handler in handlers.items():
        page = handler.list(parse_list(RESOURCE, [(k, [v]) for k, v in params.items()]))
        answers[name] = (comparable(page.records), page.count, page.has_next)

    assert answers['memory'] == answers['django']


def test_writes_leave_both_stores_alike(handlers):
    answers = {}
    for name, handler in handlers.items():
        created = handler.create({'sku': 'C-1', 'nombre': 'Clavo', 'precio': '1.10',
                                  'alta': '2024-03-01T00:00:00Z', 'stock': 4})
        handler.update(str(created['id']), {'stock': 5}, partial=True)
        handler.delete('1')
        listed = comparable(handler.list(parse_list(RESOURCE, [('limit', ['10'])])).records)
        try:
            handler.create({'sku': 'A-2', 'nombre': 'Repetido', 'precio': '1',
                            'alta': '2024-03-01T00:00:00Z'})
        except InvalidInput as refused:
            refusal = sorted(refused.errors)
        else:
            refusal = None
        answers[name] = (listed, refusal)

    # The ORM refuses the duplicate sku through the model's unique=True; the
    # memory store knows only the contract, which says nothing of uniqueness
    # beyond the key. That difference is the contract's to close, not the
    # store's, and is pinned here so that nobody mistakes it for parity.
    assert answers['memory'][0] == answers['django'][0]
    assert answers['django'][1] == ['sku'] and answers['memory'][1] is None


class Medida(Resource, operations=['list', 'get', 'create']):
    """A list of decimals, over the same JSON column: it only survives JSON in
    its wire form."""
    id: int = Field(pk=True)
    sku: str = Field(max_length=20)
    nombre: str = Field(max_length=100)
    precio: Decimal
    alta: datetime.datetime
    etiquetas: list[Decimal] = Field(default=[])


def test_a_list_of_decimals_survives_both_stores(db, settings):
    settings.USE_TZ = True
    resource = contract_of(Medida)
    body = {'sku': 'M-1', 'nombre': 'Medida', 'precio': '1', 'alta': '2024-01-01T00:00:00Z',
            'etiquetas': ['1.10', '2.20']}
    answers = []
    for store in (DjangoStore(resource, ProductoModel.objects.all()), MemoryStore(resource)):
        handler = ResourceHandler(resource, store)
        created = handler.create(body)
        answers.append(handler.get(str(created['id']))['etiquetas'])

    assert answers == [['1.10', '2.20'], ['1.10', '2.20']]
