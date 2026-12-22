"""How the client reads a list the server cuts into pages.

One record at a time without holding the rest (``iterator``), the cursor of
each page sent back as it came, and a server that sends none -- one of
another make, or a store that pages by offset -- read as before.
"""
import asyncio
from urllib.parse import parse_qsl

import pytest

from remote_framework.binding.rest import Paging
from remote_framework.conformance import ACTIONS, PRODUCT, Catalog, rows
from remote_framework.exceptions import AsyncOnly, RemoteAPIError
from remote_framework.handler import MemoryStore
from remote_framework.testing import MockBackend, fake
from tests.models import FakeProduct

SKUS = ['A-1', 'A-2', 'B-1', 'B-2', 'C-1']


@pytest.fixture
def catalog():
    with fake(Catalog, seed={'Product': rows()}, actions=ACTIONS) as service:
        yield service


@pytest.fixture
def objects(catalog):
    return catalog.client().Product.objects


def queries(service):
    """The pagination of each list request ``service`` answered."""
    return [{name: value for name, value in parse_qsl(call.query)
             if name in ('limit', 'offset', 'cursor')} for call in service.calls]


class TestIterator:
    def test_a_page_is_asked_for_when_it_is_reached(self, catalog, objects):
        reading = objects.order_by('id').iterator()
        assert catalog.calls == []

        assert [next(reading).sku, next(reading).sku] == ['A-1', 'A-2']
        assert len(catalog.calls) == 1
        assert next(reading).sku == 'B-1'
        assert len(catalog.calls) == 2
        assert [p.sku for p in reading] == ['B-2', 'C-1']
        assert len(catalog.calls) == 3

    def test_nothing_is_kept_so_a_second_reading_asks_again(self, catalog, objects):
        queryset = objects.order_by('id')

        assert [p.sku for p in queryset.iterator()] == SKUS
        assert [p.sku for p in queryset.iterator()] == SKUS
        assert len(catalog.calls) == 6

    def test_a_queryset_already_read_is_not_asked_for_again(self, catalog, objects):
        queryset = objects.order_by('id')
        assert len(queryset) == 5
        asked = len(catalog.calls)

        assert [p.sku for p in queryset.iterator()] == SKUS
        assert len(catalog.calls) == asked

    def test_the_chunk_is_how_many_to_ask_for(self, catalog, objects):
        assert [p.sku for p in objects.order_by('id').iterator(chunk_size=3)] == SKUS
        assert [q['limit'] for q in queries(catalog)] == ['3', '3']

    def test_the_chunk_never_asks_past_the_limit(self, catalog, objects):
        assert [p.sku for p in objects.order_by('id')[1:4].iterator(chunk_size=2)] == \
            ['A-2', 'B-1', 'B-2']
        assert [q['limit'] for q in queries(catalog)] == ['2', '1']

    @pytest.mark.parametrize('size', [0, -1])
    def test_a_chunk_of_nothing_is_refused_at_once(self, objects, size):
        with pytest.raises(ValueError, match='at least one record'):
            objects.iterator(chunk_size=size)

    def test_it_gives_what_the_queryset_gives(self, objects):
        assert list(objects.order_by('id').values_list('sku', flat=True).iterator()) == SKUS
        assert list(objects.order_by('id').values('id').iterator())[0] == {'id': 1}

    def test_an_empty_in_asks_for_nothing(self, catalog, objects):
        assert list(objects.filter(id__in=[]).iterator()) == []
        assert catalog.calls == []

    def test_a_backend_of_ones_own_without_pages_is_one_page(self):
        backend = MockBackend()
        for name in ('nut', 'nail'):
            backend.create(FakeProduct, {'name': name})

        page, = backend.pages(FakeProduct)
        assert [record['name'] for record in page] == ['nut', 'nail']


class TestTheCursorIsSentBack:
    def test_the_first_page_by_offset_and_the_rest_by_cursor(self, catalog, objects):
        assert len(objects.order_by('id')[1:]) == 4

        first, second = queries(catalog)
        assert first == {'offset': '1'}
        assert set(second) == {'cursor'}

    def test_the_count_is_the_one_of_the_first_page(self, catalog, objects):
        queryset = objects.all()

        assert len(queryset) == 5 and queryset.count() == 5
        assert len(catalog.calls) == 3

    def test_a_store_that_pages_by_offset_is_read_by_offset(self):
        class ByOffset(MemoryStore):
            pages_by_cursor = False

        with fake(Catalog, actions=ACTIONS) as service:
            service.app.handlers['Product'].store = ByOffset(PRODUCT, rows())
            found = service.client().Product.objects.order_by('id')

            assert [p.sku for p in found] == SKUS
            assert queries(service) == [{}, {'offset': '2'}, {'offset': '4'}]

    def test_the_same_cursor_twice_is_an_error_and_not_a_loop(self):
        paging = Paging()
        paging.take([1], 9, True, 'abc')

        with pytest.raises(RemoteAPIError, match='the same page twice'):
            paging.take([1], None, True, 'abc')

    def test_a_server_that_stops_sending_cursors_is_followed_by_offset(self):
        # A text too long for a URL is where one page's place cannot be told.
        paging = Paging(offset=3)
        paging.take([1, 2], 9, True, 'abc')

        assert paging.ask() == {'limit': None, 'offset': None, 'cursor': 'abc'}
        paging.take([3, 4], None, True, None)

        assert paging.ask() == {'limit': None, 'offset': 7, 'cursor': None}
        assert not paging.done

    def test_more_than_was_asked_for_is_cut(self):
        paging = Paging(limit=3)

        assert paging.take([1, 2], 9, True, 'a') == [1, 2]
        assert paging.take([3, 4], None, True, 'b') == [3]
        assert paging.done


class TestAwaited:
    def test_aiterator_reads_a_page_at_a_time(self, catalog):
        async def scenario():
            objects = catalog.async_client().Product.objects.order_by('id')
            reading = objects.aiterator(chunk_size=3)
            first = [(await anext(reading)).sku for _ in range(3)]
            asked = len(catalog.calls)
            return first, asked, [p.sku async for p in reading], len(catalog.calls)

        assert asyncio.run(scenario()) == (SKUS[:3], 1, SKUS[3:], 2)

    def test_aiterator_over_a_queryset_already_read_asks_for_nothing(self, catalog):
        async def scenario():
            queryset = catalog.async_client().Product.objects.order_by('id')
            whole = [p.sku async for p in queryset]
            asked = len(catalog.calls)
            assert [p.sku async for p in queryset.aiterator()] == whole
            return len(catalog.calls) - asked

        assert asyncio.run(scenario()) == 0

    def test_iterator_over_an_asynchronous_backend_says_what_to_use(self, catalog):
        with pytest.raises(AsyncOnly, match='async for'):
            catalog.async_client().Product.objects.iterator()


class TestASliceOfASlice:
    """``[a:b]`` counts from the start of what it cuts, and never past its end."""

    @pytest.mark.parametrize('cut, expected', [
        (lambda o: o[1:4][1:3], SKUS[1:4][1:3]),
        (lambda o: o[1:4][1:], SKUS[1:4][1:]),
        (lambda o: o[1:3][0:5], SKUS[1:3][0:5]),
        (lambda o: o[1:3][2:5], []),
        (lambda o: o[1:3][4:5], []),
        (lambda o: o.offset(2)[0:2], SKUS[2:4]),
        (lambda o: o.limit(2)[1:], SKUS[1:2]),
    ])
    def test_it_is_the_slice_of_the_list(self, objects, cut, expected):
        assert [p.sku for p in cut(objects.order_by('id'))] == expected

