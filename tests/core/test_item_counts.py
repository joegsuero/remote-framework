"""How many items a list may hold (HALLAZGOS_PRODUCCION P-22, ADR-043).

``min_length`` counts characters, so an order with no lines passed its
contract and was refused only by a hook. ``min_items`` and ``max_items``
count a list's items, and every place that judges a value asks the same
judge: the handler, the check of an answer, the client, the OpenAPI
document, the Pydantic model and ``contract diff``.
"""
from __future__ import annotations

import pydantic
import pytest

from remote_framework import Field, Message, Resource, contract_of, service
from remote_framework.contract import FieldSpec, count_problem
from remote_framework.contract_diff import BREAKING, COMPATIBLE, diff
from remote_framework.exceptions import ContractError, RemoteValidationError
from remote_framework.handler import InvalidInput, MemoryStore, ResourceHandler
from remote_framework.openapi import dumps, loads, to_openapi
from remote_framework.pydantic import model_of
from remote_framework.testing import fake
from remote_framework.wire import value_problem


class Linea(Message):
    producto: int
    cantidad: int = Field(ge=1)


@service(name='pedidos', version='v1')
class Pedidos:
    class Pedido(Resource, operations=['get', 'create', 'update']):
        id: int = Field(pk=True)
        lineas: list[Linea] = Field(min_items=1, max_items=3)
        etiquetas: list[str] = Field(default=[], max_items=2, max_length=5)


PEDIDO = contract_of(Pedidos).resources[0]
LINEAS = next(f for f in PEDIDO.fields if f.name == 'lineas')
ETIQUETAS = next(f for f in PEDIDO.fields if f.name == 'etiquetas')
LINE = {'producto': 1, 'cantidad': 1}


def problems(**options):
    with pytest.raises(ContractError) as caught:
        FieldSpec(name='lineas', **options)
    return caught.value.problems


class TestTheJudge:
    def test_counts_inside_the_limits_say_nothing(self):
        assert [count_problem(LINEAS, n) for n in (1, 2, 3)] == [None] * 3

    def test_too_few_and_too_many_are_named_without_the_values(self):
        assert count_problem(LINEAS, 0) == 'a list of 0 items, fewer than its min_items of 1'
        assert count_problem(LINEAS, 4) == 'a list of 4 items, more than its max_items of 3'

    def test_a_list_without_limits_takes_any_count(self):
        assert count_problem(FieldSpec(name='x', type=int, many=True), 10_000) is None


class TestTheDeclaration:
    def test_the_options_reach_the_spec(self):
        assert (LINEAS.min_items, LINEAS.max_items) == (1, 3)
        assert (ETIQUETAS.min_items, ETIQUETAS.max_items) == (None, 2)

    def test_only_a_list_has_items_to_count(self):
        assert list(problems(type=int, min_items=1)) == [
            'lineas: min_items only apply to a list; a single value has no items to count']

    @pytest.mark.parametrize('value', [-1, 1.5, True, '1'])
    def test_a_count_is_a_whole_number(self, value):
        assert 'whole number' in problems(type=int, many=True, min_items=value)[0]

    def test_min_above_max_is_refused(self):
        assert 'no list could be stored' in problems(
            type=int, many=True, min_items=3, max_items=2)[0]

    def test_a_list_that_is_always_empty_is_refused(self):
        assert 'always empty' in problems(type=int, many=True, max_items=0)[0]

    def test_a_default_that_breaks_the_count_is_refused(self):
        assert 'the default is a list of 0 items' in problems(
            type=int, many=True, min_items=1, default=())[0]

    def test_min_length_on_a_list_of_numbers_points_to_min_items(self):
        assert 'use min_items' in problems(type=int, many=True, min_length=1)[0]

    def test_min_length_on_a_list_of_messages_points_to_min_items(self):
        spec = contract_of(Linea)
        assert any('use min_items' in p for p in problems(type=spec, many=True, min_length=1))

    def test_min_length_on_a_list_of_text_still_bounds_each_text(self):
        assert value_problem(ETIQUETAS, ['abcdef']) == \
            'an element is longer than its max_length of 5'


class TestTheHandler:
    @pytest.fixture
    def handler(self):
        return ResourceHandler(PEDIDO, MemoryStore(PEDIDO))

    def test_an_order_with_no_lines_is_refused_by_its_contract(self, handler):
        with pytest.raises(InvalidInput, match='lineas: a list of 0 items, fewer than'):
            handler.create({'lineas': []})

    def test_too_many_lines_are_refused(self, handler):
        with pytest.raises(InvalidInput, match='more than its max_items of 3'):
            handler.create({'lineas': [LINE] * 4})

    def test_an_update_is_judged_the_same_way(self, handler):
        created = handler.create({'lineas': [LINE]})
        with pytest.raises(InvalidInput, match='fewer than its min_items'):
            handler.update(str(created['id']), {'lineas': []})

    def test_a_list_within_its_limits_is_stored(self, handler):
        assert len(handler.create({'lineas': [LINE] * 3})['lineas']) == 3

    def test_an_answer_that_breaks_the_count_is_caught(self):
        assert value_problem(LINEAS, []) == 'a list of 0 items, fewer than its min_items of 1'


class TestTheClient:
    @pytest.fixture
    def pedidos(self):
        return fake(Pedidos)

    def test_an_empty_order_never_leaves(self, pedidos):
        with pytest.raises(RemoteValidationError) as caught:
            pedidos.client().Pedido.create(lineas=[])

        assert list(caught.value.error_dict) == ['lineas']
        assert caught.value.status_code is None
        assert pedidos.calls == []

    def test_an_order_within_its_limits_is_sent(self, pedidos):
        created = pedidos.client().Pedido.create(lineas=[LINE])
        assert len(created.lineas) == 1


class TestTheDocuments:
    def test_openapi_says_min_and_max_items(self):
        schema = to_openapi(contract_of(Pedidos))['components']['schemas']['Pedido']
        assert schema['properties']['lineas']['minItems'] == 1
        assert schema['properties']['lineas']['maxItems'] == 3
        assert schema['properties']['etiquetas']['maxItems'] == 2
        assert 'minItems' not in schema['properties']['etiquetas']

    def test_the_counts_read_back_from_the_document(self):
        read = loads(dumps(contract_of(Pedidos)))
        fields = {f.name: f for f in read.resources[0].fields}
        assert (fields['lineas'].min_items, fields['lineas'].max_items) == (1, 3)
        assert (fields['etiquetas'].min_items, fields['etiquetas'].max_items) == (None, 2)

    def test_the_pydantic_model_counts_the_items(self):
        model = model_of(PEDIDO, 'create')
        with pytest.raises(pydantic.ValidationError):
            model(lineas=[])
        with pytest.raises(pydantic.ValidationError):
            model(lineas=[LINE] * 4)
        assert len(model(lineas=[LINE]).lineas) == 1


def _pedidos(**options):
    @service(name='pedidos', version='v1')
    class Pedidos:
        class Pedido(Resource, operations=['get', 'create']):
            id: int = Field(pk=True)
            lineas: list[int] = Field(**options)
    return contract_of(Pedidos)


class TestTheDiff:
    def verdicts(self, old, new):
        return [(c.kind, c.what) for c in diff(_pedidos(**old), _pedidos(**new)).changes]

    def test_a_new_minimum_breaks_a_writer(self):
        assert self.verdicts({}, {'min_items': 1}) == [
            (BREAKING, 'has a min_items of 1 now (was none): '
                       'a list that was valid is refused')]

    def test_a_lower_maximum_breaks_a_writer(self):
        assert self.verdicts({'max_items': 5}, {'max_items': 3})[0][0] == BREAKING

    def test_loosening_is_compatible(self):
        assert self.verdicts({'min_items': 2, 'max_items': 3}, {'min_items': 1}) == [
            (COMPATIBLE, 'has a min_items of 1 now (was 2)'),
            (COMPATIBLE, 'no longer has a max_items (was 3)')]
