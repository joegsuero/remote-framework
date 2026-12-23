"""``if_unchanged=``: an update says what it was decided on, and a write that
landed in between makes it a conflict instead of being erased.

That every server and store does it is in the conformance suite; here, the
rest: the clients, the header, hooks, retries and scopes.
"""
import asyncio
import json

import pytest

from remote_framework import Field, RemoteModel, Resource, service
from remote_framework.conformance import ACTIONS, PRODUCT, Address, Catalog, rows
from remote_framework.exceptions import (
    ConfigurationError,
    RemoteConflict,
    RemoteTimeout,
    RemoteValidationError,
)
from remote_framework.handler import Conflict, InvalidInput, MemoryStore, NotFound, ResourceHandler
from remote_framework.pipeline import RequestPolicy
from remote_framework.testing import fake
from remote_framework.wire import UNCHANGED_HEADER


@pytest.fixture
def served():
    with fake(Catalog, seed={'Product': rows()}, actions=ACTIONS) as served:
        yield served


def test_two_that_take_one_unit_at_once_do_not_both_succeed(served):
    products = served.client().Product
    mine, theirs = products.get(1), products.get(1)

    products.update(1, stock=theirs.stock - 1, if_unchanged={'stock': theirs.stock})
    with pytest.raises(RemoteConflict):
        products.update(1, stock=mine.stock - 1, if_unchanged={'stock': mine.stock})
    assert products.get(1).stock == 9


class TestARecord:
    def test_it_knows_what_it_read(self, served):
        products = served.client().Product
        mine, theirs = products.get(1), products.get(1)
        theirs.stock -= 1
        theirs.save(if_unchanged=True)
        mine.stock -= 1

        with pytest.raises(RemoteConflict, match='stock changed'):
            mine.save(if_unchanged=True)
        assert mine.stock == 9 and mine.changed_fields == ('stock',)     # nothing was lost
        mine.refresh()
        mine.stock -= 1
        mine.save(if_unchanged=True)
        assert products.get(1).stock == 8

    def test_only_the_fields_named(self, served):
        products = served.client().Product
        mine = products.get(1)
        products.update(1, name='other')

        mine.stock = 5
        mine.save(if_unchanged=['stock'])
        assert products.get(1).stock == 5
        # The answer of a save is what was read now.
        mine.stock = 4
        mine.save(if_unchanged='stock')
        products.update(1, stock=0)
        mine.stock = 3
        with pytest.raises(RemoteConflict):
            mine.save(if_unchanged='stock')
        mine.save()
        assert products.get(1).stock == 3

    def test_the_whole_record_leaves_out_what_no_store_compares(self, served):
        products = served.client().Product
        mine = products.get(1)
        mine.stock = 5
        mine.save(if_unchanged=True)

        sent = json.loads(served.calls[-1].headers[UNCHANGED_HEADER])
        assert sent == {'sku': 'A-1', 'name': 'Screw', 'price': '9.99', 'stock': 10,
                        'active': True, 'created': '2024-01-01T10:00:00Z',
                        'status': 'closed'}

    def test_a_new_record_was_never_read(self, served):
        class Product(RemoteModel, contract=Catalog.Product):
            pass

        served.attach(Product)
        with pytest.raises(ValueError, match='is new'):
            Product(sku='x').save(if_unchanged=True)

    def test_awaited(self, served):
        async def scenario():
            products = served.async_client().Product
            mine = await products.aget(1)
            await products.aupdate(1, stock=9, if_unchanged={'stock': 10})
            mine.stock = 8
            with pytest.raises(RemoteConflict):
                await mine.asave(if_unchanged=True)
            with pytest.raises(RemoteConflict):
                await products.aupdate(1, stock=9, if_unchanged={'stock': 10})
        asyncio.run(scenario())


@pytest.mark.parametrize('condition, error, why', [
    ({}, ValueError, 'names no field'), ({'stok': 1}, RemoteValidationError, 'not a field'),
    ({'tags': []}, RemoteValidationError, 'no store compares'),
    ({'address': Address(street='x')}, RemoteValidationError, 'no store compares'),
    ({'name': 'x' * 5000}, ValueError, 'travels in a header')])
def test_the_client_refuses_a_condition_it_cannot_send(served, condition, error, why):
    with pytest.raises(error, match=why):
        served.client().Product.update(1, stock=1, if_unchanged=condition)
    assert served.calls == []


def handler(store=None, **options):
    return ResourceHandler(PRODUCT, store or MemoryStore(PRODUCT, rows()),
                           actions=ACTIONS['Product'], **options)


@pytest.mark.parametrize('header', ['', 'x', '[]', '{}', '7', '{"stok": 1}', '{"tags": []}',
                                    '{"stock": "x"}'])
def test_the_service_refuses_a_header_it_cannot_read(header):
    with pytest.raises(InvalidInput) as caught:
        handler().update('1', {'stock': 1}, partial=True, if_unchanged=header)
    assert list(caught.value.errors) == [UNCHANGED_HEADER]


def test_a_write_between_the_check_and_the_write_is_seen():
    class Busy(MemoryStore):
        """Somebody else writes just before each of the first ``left`` updates."""
        left = 1
        change = {'stock': 3}

        def update(self, pk, values, expected=None):
            if self.left:
                self.left -= 1
                super().update(pk, self.change)
            return super().update(pk, values, expected)

    store = Busy(PRODUCT, rows())
    with pytest.raises(Conflict, match='stock changed since it was read'):
        handler(store).update('1', {'stock': 9}, partial=True, if_unchanged='{"stock": 10}')
    assert store.get(1)['stock'] == 3


def test_a_hook_does_not_run_on_a_record_that_changed_and_the_conflict_is_the_callers():
    ran = []

    def hook(record, changes):
        ran.append(record['stock'])
        yield changes

    store = MemoryStore(PRODUCT, rows())
    served = handler(store, hooks={'update': hook})
    with pytest.raises(Conflict, match='stock changed since it was read'):
        served.update('1', {'stock': 9}, partial=True, if_unchanged='{"stock": 11}')
    assert ran == []
    served.update('1', {'stock': 9}, partial=True, if_unchanged='{"stock": 10}')
    assert ran == [10] and store.get(1)['stock'] == 9


def test_a_record_of_somebody_else_is_still_a_404():
    with pytest.raises(NotFound):
        handler(scope={'status': lambda: 'open'}).update(
            '1', {'stock': 1}, partial=True, if_unchanged='{"stock": 10}')


@pytest.mark.parametrize('method, path', [
    ('GET', '/v1/products/'), ('GET', '/v1/products/1/'), ('DELETE', '/v1/products/1/'),
    ('POST', '/v1/products/1/sell/')])
def test_what_is_not_an_update_refuses_it(served, method, path):
    from remote_framework.serving import Headers, Request
    answer = served.app.handle(Request(method, path, '', Headers([
        (UNCHANGED_HEADER, '{"stock": 10}'), ('Content-Type', 'application/json')]), b'{"units": 1}'))
    assert answer.status == 400 and UNCHANGED_HEADER in answer.data
    assert served.Product.records()[0]['stock'] == 10


def test_it_is_not_sent_twice():
    """The repeat of one whose answer was lost would find its own write."""
    assert RequestPolicy.is_retryable('PUT', {})
    assert not RequestPolicy.is_retryable('PUT', {UNCHANGED_HEADER: '{}'})
    assert not RequestPolicy.is_retryable('PATCH', {UNCHANGED_HEADER.lower(): '{}'})


def test_after_a_lost_answer_the_caller_can_tell(served):
    products = served.client().Product
    with served.failing(RemoteTimeout, work_done=True), pytest.raises(RemoteTimeout):
        products.update(1, stock=9, if_unchanged={'stock': 10})
    assert products.get(1).stock == 9


def test_a_store_that_cannot_write_on_a_condition_serves_no_update():
    class Plain(MemoryStore):
        def update(self, pk, values):
            raise AssertionError

    @service(name='notes', version='v1')
    class Notes:
        class Note(Resource, operations=['get', 'update']):
            id: int = Field(pk=True)
            text: str

    with pytest.raises(ConfigurationError, match='if_unchanged='):
        ResourceHandler(Notes.Note.__remote_contract__, Plain(Notes.Note))


def test_a_django_model_sends_it_with_the_fields_it_updates(served):
    from remote_framework.django import RemoteModel as DjangoRemoteModel

    class Producto(DjangoRemoteModel, contract=Catalog.Product):
        class Meta:
            app_label = 'tests'

    served.attach(Producto)
    product = Producto.objects.get(id=1)
    product.stock = 9
    product.save(update_fields=['stock'], if_unchanged={'stock': 10})
    product.stock = 8
    with pytest.raises(RemoteConflict):
        product.save(update_fields=['stock'], if_unchanged={'stock': 10})
    with pytest.raises(Exception, match='goes with update_fields='):
        product.save(if_unchanged={'stock': 10})
    with pytest.raises(Exception, match='already has'):
        Producto(sku='x').save(if_unchanged={'stock': 10})
    assert served.Product.records()[0]['stock'] == 9
