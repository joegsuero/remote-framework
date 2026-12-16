"""The SQLAlchemy store on its own: what the conformance suite does not ask."""
import datetime
from decimal import Decimal
from typing import Optional

import pytest

sa = pytest.importorskip('sqlalchemy')

from remote_framework import Field, Resource, contract_of  # noqa: E402
from remote_framework.binding.rest import parse_list  # noqa: E402
from remote_framework.exceptions import ConfigurationError  # noqa: E402
from remote_framework.handler import InvalidInput, ResourceHandler  # noqa: E402
from remote_framework.sqlalchemy_store import SQLAlchemyStore  # noqa: E402


class Nota(Resource, operations=['list', 'get', 'create', 'update']):
    id: int = Field(pk=True)
    codigo: str = Field(max_length=20, filterable=['exact'])
    texto: str = Field(max_length=200, filterable=['contains', 'startswith'])
    cuando: datetime.datetime = Field(filterable=['gte'], orderable=True)
    importe: Optional[Decimal] = Field(filterable=['gt'])


def table(**overrides):
    metadata = sa.MetaData()
    columns = {
        'id': sa.Column('id', sa.Integer, primary_key=True, autoincrement=True),
        'codigo': sa.Column('codigo', sa.String(20), unique=True, nullable=False),
        'texto': sa.Column('texto', sa.String(200), nullable=False),
        'cuando': sa.Column('cuando', sa.DateTime, nullable=False),
        'importe': sa.Column('importe', sa.Numeric(12, 2), nullable=True),
    }
    columns.update(overrides)
    return metadata, sa.Table('notas', metadata, *[c for c in columns.values() if c is not None])


@pytest.fixture
def handler():
    engine = sa.create_engine('sqlite://')
    metadata, notas = table()
    metadata.create_all(engine)
    store = SQLAlchemyStore(Nota, notas, engine)
    handler = ResourceHandler(contract_of(Nota), store)
    for codigo, texto in (('a', '50% off'), ('b', '500 off'), ('c', 'a_b'), ('d', 'axb')):
        handler.create({'codigo': codigo, 'texto': texto,
                        'cuando': '2024-01-01T12:00:00+02:00', 'importe': '1.50'})
    return handler


def codigos(handler, **params):
    query = parse_list(contract_of(Nota), [(k, [v]) for k, v in params.items()])
    return [r['codigo'] for r in handler.list(query).records]


class TestTheAnswersAreTheOrms:
    def test_wildcards_in_a_text_lookup_are_matched_literally(self, handler):
        # Unescaped, '50%' would match '500 off' too, and 'a_b' would match 'axb'.
        assert codigos(handler, texto__contains='50%') == ['a']
        assert codigos(handler, texto__startswith='a_') == ['c']

    def test_a_datetime_with_another_offset_is_stored_as_utc_and_read_with_one(self, handler):
        record = handler.get('1')

        assert record['cuando'] == '2024-01-01T10:00:00Z'
        assert codigos(handler, cuando__gte='2024-01-01T11:00:00+01:00') == ['a', 'b', 'c', 'd']
        assert codigos(handler, cuando__gte='2024-01-01T10:00:01Z') == []

    def test_a_unique_column_refuses_a_duplicate_with_a_400(self, handler):
        with pytest.raises(InvalidInput) as caught:
            handler.create({'codigo': 'a', 'texto': 'x', 'cuando': '2024-01-01T00:00:00Z'})

        assert 'codigo' in caught.value.errors

    def test_an_update_may_keep_its_own_unique_value(self, handler):
        assert handler.update('1', {'codigo': 'a', 'texto': 'nuevo'}, partial=True)['texto'] == 'nuevo'


class TestItRefusesATableItCannotHonour:
    @pytest.mark.parametrize('overrides, expected', [
        ({'texto': None}, 'has no column texto'),
        ({'importe': sa.Column('importe', sa.String(10))}, 'the contract says Decimal'),
        ({'texto': sa.Column('texto', sa.String(200), nullable=True)}, 'admits NULL'),
        ({'codigo': sa.Column('codigo', sa.String(50), unique=True)}, 'at most 20'),
        ({'id': sa.Column('id', sa.String(10), primary_key=True)}, 'the contract says int'),
    ])
    def test_every_problem_is_named(self, overrides, expected):
        _, notas = table(**overrides)

        with pytest.raises(ConfigurationError, match=expected):
            SQLAlchemyStore(Nota, notas, sa.create_engine('sqlite://'))
