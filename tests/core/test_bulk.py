"""``bulk_create`` and ``in_bulk`` over a contract.

Both came from the queryset written for hand-made Django models. Over a
contract the first sent the insides of the objects and the second a filter
named ``remote_id``, which no contract has.
"""
import asyncio
import dataclasses
import datetime
from decimal import Decimal

import pytest

from remote_framework import Field, RemoteModel, Resource, contract_of, service
from remote_framework.conformance import ACTIONS, PRODUCT, Catalog, rows
from remote_framework.exceptions import InvalidFilter, RemoteValidationError
from remote_framework.testing import fake

UTC = datetime.timezone.utc


def values(sku, **more):
    return {'sku': sku, 'name': 'Staple', 'price': Decimal('0.2'),
            'created': datetime.datetime(2024, 5, 1, tzinfo=UTC), **more}


@pytest.fixture
def catalog():
    with fake(Catalog, seed={'Product': rows()}, actions=ACTIONS) as served:
        yield served


@pytest.fixture
def objects(catalog):
    return catalog.client().Product.objects


class Product(RemoteModel, contract=Catalog.Product):
    pass


class TestBulkCreate:
    def test_dicts_become_records_in_their_order(self, objects):
        created = objects.bulk_create([values('X-1'), values('X-2', stock=3)])

        assert [(p.id, p.sku, p.stock) for p in created] == [(6, 'X-1', None), (7, 'X-2', 3)]
        assert objects.count() == 7

    def test_a_generator_is_read_once(self, objects):
        assert len(objects.bulk_create(values(f'X-{n}') for n in range(3))) == 3
        assert objects.bulk_create([]) == []

    def test_a_record_read_from_the_service_is_created_again(self, catalog, objects):
        copy, = objects.bulk_create([objects.get(pk=1)])

        assert copy.id == 6     # the key is the service's to give
        assert 'id' not in catalog.calls[-1].body
        assert {**copy.as_dict(), 'id': 1} == objects.get(pk=1).as_dict()

    def test_models_not_yet_saved(self, catalog):
        with catalog.attach():
            created = Product.objects.bulk_create([Product(**values('X-1')),
                                                   Product(**values('X-2', active=False))])
        assert [(p.sku, p.active) for p in created] == [('X-1', True), ('X-2', False)]

    def test_all_are_checked_before_any_is_sent(self, catalog, objects):
        with pytest.raises(RemoteValidationError) as caught:
            objects.bulk_create([values('X-1'), values('X-2', stock=-1), values('X-3', colour=1)])

        assert caught.value.status_code is None
        assert caught.value.error_dict == {
            'record 1: stock': ['less than its minimum of 0 (ge)'],
            'record 2: colour': ['not a field of Product']}
        assert catalog.calls == []

    def test_what_is_neither_values_nor_a_record_is_refused(self, objects):
        with pytest.raises(TypeError, match='int is neither'):
            objects.bulk_create([7])

    def test_with_a_key_it_can_be_repeated_whole(self):
        # One record to a request, and so one to a key: test_batch.py has many.
        alone = dataclasses.replace(PRODUCT, batch=None, actions=())
        with fake(dataclasses.replace(contract_of(Catalog), resources=[alone])) as served:
            objects = served.client().Product.objects
            first = objects.bulk_create([values('X-1')], idempotency_key='import-7')
            # The one that failed half way is sent again with those that were left.
            again = objects.bulk_create([values('X-1'), values('X-2')],
                                        idempotency_key='import-7')

            assert again[0].as_dict() == first[0].as_dict()
            assert objects.count() == 2
            with pytest.raises(RemoteValidationError, match='different request'):
                objects.bulk_create([values('other')], idempotency_key='import-7')

    def test_a_write_only_field_is_missing_and_not_null(self):
        # What a record holds for it is not its value: sent as null, a nullable
        # one would be created empty without a word.
        @service(name='accounts', version='v1')
        class Accounts:
            class User(Resource, operations=['list', 'create']):
                id: int = Field(pk=True)
                answer: str = Field(write_only=True)

        with fake(Accounts) as served:
            users = served.client().User.objects
            user, = users.bulk_create([{'answer': 'blue'}])
            with pytest.raises(RemoteValidationError) as caught:
                users.bulk_create([user])

        assert caught.value.error_dict['answer'][0].startswith('required')

    def test_a_resource_without_create_refuses_it(self):
        @service(name='log', version='v1')
        class Log:
            class Entry(Resource, operations=['list']):
                id: int = Field(pk=True)

        with fake(Log) as served, pytest.raises(InvalidFilter, match="does not allow 'create'"):
            served.client().Entry.objects.bulk_create([{}])


class TestInBulk:
    def test_the_records_by_key_without_those_there_are_not(self, objects):
        found = objects.in_bulk([1, 4, 99])

        assert {key: p.sku for key, p in found.items()} == {1: 'A-1', 4: 'B-2'}

    def test_by_another_field(self, objects):
        assert {k: p.id for k, p in objects.in_bulk(['A-1', 'C-1'], 'sku').items()} == {
            'A-1': 1, 'C-1': 5}

    def test_every_record_and_none(self, catalog, objects):
        assert sorted(objects.filter(active=True).in_bulk()) == [1, 3, 4]
        asked = len(catalog.calls)
        assert objects.in_bulk([]) == {}
        assert len(catalog.calls) == asked

    def test_many_keys_travel_in_several_requests(self, catalog, objects):
        assert sorted(objects.in_bulk([1, *range(1000, 1150), 1, 5])) == [1, 5]

        sent = [call.query.count('id__in') for call in catalog.calls]
        assert max(sent) <= 100 and len(sent) >= 2

    def test_a_field_the_contract_does_not_filter_by_is_said(self, objects):
        with pytest.raises(InvalidFilter, match='price__in: not a filter of Product'):
            objects.in_bulk([1], 'price')

    def test_a_slice_is_refused(self, objects):
        with pytest.raises(TypeError, match='of a slice'):
            objects.all()[:2].in_bulk([1])


def test_both_awaited(catalog):
    async def scenario():
        objects = catalog.async_client().Product.objects
        created = await objects.abulk_create([values('X-1'), values('X-2')],
                                             idempotency_key='import-7')
        return [p.id for p in created], sorted(await objects.ain_bulk([1, 7, 99]))

    assert asyncio.run(scenario()) == ([6, 7], [1, 7])
