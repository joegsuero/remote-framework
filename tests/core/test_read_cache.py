"""``cache=`` in a contract: how long what a client read is good for, and for whom."""
import asyncio
import threading

import pytest
from django.test import override_settings

from remote_framework import (
    Field,
    Message,
    RemoteModel,
    Resource,
    action,
    client,
    contract_of,
    current_context,
    request_context,
    service,
)
from remote_framework.backends.http import HttpBackend
from remote_framework.contract import ContractError, ResourceSpec
from remote_framework.exceptions import RemoteConflict, RemoteServerError, RemoteTimeout
from remote_framework.openapi import from_openapi, to_openapi
from remote_framework.read_cache import ReadCache, request_key
from remote_framework.testing import fake

OPERATIONS = ['list', 'get', 'create', 'update', 'delete']


class Size(Message):
    wide: int


@service(name='catalog', version='v1')
class Catalog:
    class Product(Resource, operations=OPERATIONS, cache=60, page_size=2, batch=5):
        id: int = Field(pk=True, filterable=['exact', 'in'], orderable=True)
        name: str = Field(filterable=True)
        tags: list[str] = Field(default=[])
        size: Size | None = Field(default=None)

        @action()
        def rename(self, to: str) -> 'Catalog.Product': ...

    class Price(Resource, operations=OPERATIONS):
        id: int = Field(pk=True)
        amount: int


PRODUCTS = [{'id': n, 'name': f'p{n}', 'tags': ['a'], 'size': {'wide': n}} for n in (1, 2, 3)]


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    start = ReadCache.__init__
    monkeypatch.setattr(ReadCache, '__init__',
                        lambda self, size=2 ** 24: start(self, size, clock))
    return clock


@pytest.fixture
def served(clock):
    with fake(Catalog, seed={'Product': PRODUCTS, 'Price': [{'id': 1, 'amount': 5}]},
              actions={'Product': {'rename': lambda record, to: {'name': to}}}) as catalog:
        yield catalog


@pytest.fixture
def catalog(served):
    return served.client()


@pytest.fixture
def behind(served):
    """Another client of the service: what somebody else does."""
    return served.client()


class TestAReadThatIsStillGood:
    def test_a_record_and_a_list_are_asked_once(self, served, catalog):
        for _ in range(3):
            assert catalog.Product.get(1).name == 'p1'
            assert [p.name for p in catalog.Product.objects.order_by('id')] == ['p1', 'p2', 'p3']
            assert catalog.Product.objects.filter(name='p2').count() == 1
        assert len(served.calls) == 1 + 2 + 1       # the list is two pages

    def test_until_its_time_passes(self, served, catalog, behind, clock):
        assert catalog.Product.get(1).name == 'p1'
        behind.Product.update(1, name='new')
        clock.now += 59.9
        assert catalog.Product.get(1).name == 'p1'
        clock.now += 0.2
        assert catalog.Product.get(1).name == 'new'

    def test_its_age_counts_from_when_it_was_asked(self, served, catalog, clock, monkeypatch):
        handle = served.app.handle

        def slow(request):
            answer = handle(request)
            clock.now += 50
            return answer
        monkeypatch.setattr(served.app, 'handle', slow)
        catalog.Product.get(1)
        clock.now += 11
        catalog.Product.get(1)
        assert len(served.calls) == 2

    def test_another_question_is_asked(self, served, catalog):
        products = catalog.Product.objects
        assert [p.id for p in products.filter(id__in=[1, 2])] == [1, 2]
        assert [p.id for p in products.filter(id__in=[1, 3])] == [1, 3]
        assert [p.id for p in products.order_by('-id')[:1]] == [3]
        assert [p.id for p in products.order_by('id')[:1]] == [1]
        assert catalog.Product.get(2).id == 2 and catalog.Product.get(3).id == 3

    def test_changing_what_was_read_changes_nobody_elses(self, catalog):
        first = catalog.Product.get(1)
        first.name, first.size.wide = 'mine', 99
        first.tags.append('mine')
        again = catalog.Product.get(1)
        assert (again.name, again.tags, again.size.wide) == ('p1', ['a'], 1)
        catalog.Product.objects.order_by('id').json()[0]['tags'].append('mine')
        assert catalog.Product.objects.order_by('id').json()[0]['tags'] == ['a']

    def test_a_resource_without_it_is_always_asked(self, served, catalog):
        catalog.Price.get(1), catalog.Price.get(1)
        assert len(served.calls) == 2

    def test_an_error_is_never_kept(self, served, catalog, behind):
        with pytest.raises(Exception, match='404'):
            catalog.Product.get(4)
        behind.Product.create(name='p4')
        assert catalog.Product.get(4).name == 'p4'
        with served.failing(500), pytest.raises(RemoteServerError):
            catalog.Product.get(3)
        assert catalog.Product.get(3).name == 'p3'

    def test_a_service_that_is_down_is_not_missed(self, served, catalog):
        catalog.Product.get(1)
        with served.failing(503):
            assert catalog.Product.get(1).name == 'p1'

    def test_a_page_at_a_time_is_neither_kept_nor_answered_from_it(self, served, catalog):
        list(catalog.Product.objects.order_by('id'))
        asked = len(served.calls)
        assert len(list(catalog.Product.objects.order_by('id').iterator())) == 3
        assert len(list(catalog.Product.objects.order_by('id').iterator())) == 3
        assert len(served.calls) == asked + 4

    def test_awaited(self, served):
        products = served.async_client().Product

        async def read():
            for _ in range(2):
                assert (await products.aget(1)).name == 'p1'
                assert [p.id async for p in products.objects.order_by('id')] == [1, 2, 3]
            assert len(served.calls) == 3
            await products.aupdate(1, name='new')
            assert (await products.aget(1)).name == 'new'
            assert len(served.calls) == 5
            assert await products.objects.fresh().acount() == 3
            assert await products.objects.fresh().acount() == 3
            assert len(served.calls) == 7
            record = await products.aget(1)
            await record.arefresh()
            assert len(served.calls) == 8
        asyncio.run(read())


class TestWhoseItIs:
    def test_each_user_has_their_own(self, clock):
        @service(name='shop', version='v1')
        class Shop:
            class Order(Resource, operations=['list', 'get'], cache=60):
                id: int = Field(pk=True)
                customer: int

        with fake(Shop, seed={'Order': [{'id': 1, 'customer': 7}, {'id': 2, 'customer': 8}]},
                  scopes={'Order': {
                      'customer': lambda: int(current_context().user_id)}}) as shop:
            orders = shop.client().Order.objects
            for _ in range(2):
                for user, mine in (('7', [1]), ('8', [2])):
                    with request_context(user_id=user):
                        assert [o.id for o in orders.all()] == mine
            assert len(shop.calls) == 2

    @pytest.mark.parametrize('context', [
        {'user_id': '8'}, {'tenant': 'acme'}, {'headers': {'X-Plan': 'free'}}])
    def test_whatever_the_context_says_is_part_of_the_question(self, served, catalog, context):
        with request_context(user_id='7', tenant='globex', headers={'X-Plan': 'paid'}):
            catalog.Product.get(1)
            with request_context(**context):
                catalog.Product.get(1)
                catalog.Product.get(1)
        assert len(served.calls) == 2

    def test_a_user_that_is_not_sent_on_still_counts(self, served, catalog):
        with override_settings(REMOTE_MODEL_PROPAGATE_CONTEXT=False):
            for user in ('7', '8'):
                with request_context(user_id=user):
                    catalog.Product.get(1)
        assert len(served.calls) == 2

    def test_the_correlation_id_does_not(self, served, catalog):
        for name in ('a', 'b'):
            with request_context(correlation_id=name):
                catalog.Product.get(1)
        assert len(served.calls) == 1

    def test_the_credential_does(self, served, catalog):
        auth = catalog.backend.auth
        for token in ('one', 'one', 'two'):
            auth.authenticate_request = lambda request, token=token: request.setdefault(
                'headers', {}).update(Authorization=token)
            catalog.Product.get(1)
        assert len(served.calls) == 2

    def test_a_session_that_signs_in_by_itself_keeps_nothing(self, served, catalog):
        catalog.backend.session.auth = lambda request: request
        catalog.Product.get(1), catalog.Product.get(1)
        assert len(served.calls) == 2

    def test_a_cookie_does(self, served, catalog):
        catalog.Product.get(1)
        catalog.backend.session.cookies.set('session', 'other')
        catalog.Product.get(1)
        assert len(served.calls) == 2

    def test_no_credential_can_be_read_from_what_finds_it(self):
        key = request_key('GET', 'http://x/', {}, ['7', 'Bearer secret'])
        assert len(key) == 64 and 'secret' not in key

    def test_a_request_with_something_unknown_is_not_kept(self):
        assert request_key('GET', 'http://x/', {'proxies': {}}, []) is None


class TestAWrite:
    @pytest.mark.parametrize('write', [
        lambda c: c.Product.create(name='x'),
        lambda c: c.Product.update(1, name='x'),
        lambda c: c.Product.delete(2),
        lambda c: c.Product.rename(1, to='x'),
        lambda c: c.Product.objects.bulk_create([{'name': 'x'}]),
        lambda c: c.Price.update(1, amount=9),      # it may change the others too
    ])
    def test_of_this_client_is_seen_by_it(self, served, catalog, behind, write):
        catalog.Product.get(1)
        behind.Product.update(1, name='behind')
        assert catalog.Product.get(1).name == 'p1'
        write(catalog)
        assert catalog.Product.get(1).name in ('behind', 'x')

    def test_that_seems_to_fail_counts_too(self, served, catalog):
        catalog.Product.get(1)
        with served.failing(RemoteTimeout, work_done=True), pytest.raises(RemoteTimeout):
            catalog.Product.update(1, name='x')
        assert catalog.Product.get(1).name == 'x'

    def test_while_a_read_is_under_way(self, served, catalog, monkeypatch):
        handle, writing = served.app.handle, []

        def crossed(request):
            answer = handle(request)
            if request.method == 'GET' and not writing:
                writing.append(1)
                catalog.Product.update(1, name='x')     # lands after the read was answered
            return answer
        monkeypatch.setattr(served.app, 'handle', crossed)
        assert catalog.Product.get(1).name == 'p1'
        assert catalog.Product.get(1).name == 'x'

    def test_by_query_goes_to_what_is_there_now(self, catalog, behind):
        products = catalog.Product.objects
        assert [p.id for p in products.filter(name='p1')] == [1]
        behind.Product.create(name='p1')
        assert products.filter(name='p1').update(name='x') == 2

    def test_on_a_condition_that_was_kept_too_long_is_a_conflict_and_then_right(
            self, catalog, behind):
        record = catalog.Product.get(1)
        behind.Product.update(1, name='behind')
        record = catalog.Product.get(1)
        record.name = 'mine'
        with pytest.raises(RemoteConflict):
            record.save(if_unchanged=True)
        assert catalog.Product.get(1).name == 'behind'


class TestAskingAnyway:
    def test_fresh_asks_and_what_it_reads_is_kept(self, served, catalog, behind):
        catalog.Product.get(1)
        behind.Product.update(1, name='new')
        asked = len(served.calls)
        assert catalog.Product.objects.fresh().get(pk=1).name == 'new'
        assert catalog.Product.get(1).name == 'new'
        assert len(served.calls) == asked + 1
        assert catalog.Product.objects.fresh().filter(name='new').count() == 1

    def test_refresh_means_it(self, catalog, behind):
        record = catalog.Product.get(1)
        behind.Product.update(1, name='new')
        record.refresh()
        assert record.name == 'new'

    def test_a_backend_that_does_not_know_the_word(self):
        class Old:
            def get(self, model, pk):
                return pk

        assert client(Catalog, backend=Old()).Price.objects.fresh().get(pk=3) == 3

    def test_a_size_of_zero_keeps_nothing(self, served):
        with override_settings(REMOTE_MODEL_READ_CACHE_SIZE=0):
            products = served.client().Product
        products.get(1), products.get(1)
        assert len(served.calls) == 2

    def test_a_service_can_have_its_own_size(self):
        from remote_framework.config import service_settings
        with override_settings(REMOTE_SERVICES={'catalog': {
                'url': 'https://catalog.test', 'read_cache_size': 1000}}):
            assert HttpBackend(config=service_settings('catalog')).read_cache.size == 1000


class Answer:
    headers, url = {}, 'http://x/'

    def __init__(self, size):
        self.content = b'x' * size


class TestTheRoomItTakes:
    def test_the_least_used_goes_first(self):
        cache = ReadCache(size=3 * (100 + 512))
        for name in 'abc':
            cache.keep(name, Answer(100), 60, cache.begin())
        cache.get('a')
        cache.keep('d', Answer(100), 60, cache.begin())
        assert [name for name in 'abcd' if cache.get(name)] == ['a', 'c', 'd']

    def test_one_that_does_not_fit_leaves_the_rest(self):
        cache = ReadCache(size=2000)
        cache.keep('a', Answer(100), 60, cache.begin())
        cache.keep('b', Answer(5000), 60, cache.begin())
        assert cache.get('a') and not cache.get('b')

    def test_one_kept_again_counts_once(self):
        cache = ReadCache(size=5000)
        for _ in range(50):
            cache.keep('a', Answer(100), 60, cache.begin())
        assert cache._held == 612

    def test_what_it_holds_is_what_it_says(self):
        cache = ReadCache(size=5000)

        def use(n):
            for i in range(300):
                cache.keep(f'{(i * n) % 13}', Answer(i % 700), 60, cache.begin())
                cache.get(f'{i % 13}')
                if i % 97 == 0:
                    cache.clear()
        threads = [threading.Thread(target=use, args=(n,)) for n in range(1, 6)]
        [t.start() for t in threads], [t.join() for t in threads]
        assert cache._held == sum(len(kept.content) + 512 for _, kept in cache._kept.values())
        assert cache._held <= 5000


class TestTheContract:
    @pytest.mark.parametrize('wrong', [0, -1, 1.5, True, '60', 86401])
    def test_what_is_not_a_time_is_refused(self, wrong):
        with pytest.raises(ContractError, match='cache='):
            class Thing(Resource, cache=wrong):
                id: int = Field(pk=True)

    def test_where_nothing_is_read_it_says_nothing(self):
        with pytest.raises(ContractError, match="only applies to 'list' and 'get'"):
            ResourceSpec(name='X', fields=contract_of(Catalog).resource('Price').fields,
                         operations=['create'], cache=5)

    def test_a_client_of_the_document_knows_it_too(self, served):
        read = from_openapi(to_openapi(contract_of(Catalog)))
        assert read == contract_of(Catalog)
        products = client(read, backend=served.backend(versioned=False)).Product
        products.get(1), products.get(1)
        assert len(served.calls) == 1

    def test_no_http_cache_is_told(self, served, catalog):
        from remote_framework.serving import Headers, Request
        answer = served.app.handle(Request(method='GET', path='/v1/products/1/',
                                           headers=Headers([]), body=b''))
        assert 'cache-control' not in {name.lower() for name, _ in answer.all_headers()}


def test_a_remote_model_has_it_too(served):
    class Product(RemoteModel, contract=Catalog.Product):
        pass

    served.attach(Product)
    Product.objects.get(pk=1), Product.objects.get(pk=1)
    assert len(served.calls) == 1
    Product.objects.fresh().get(pk=1)
    assert len(served.calls) == 2


def test_a_hit_and_a_miss_are_counted(served, catalog, monkeypatch):
    from remote_framework import pipeline
    seen = []
    monkeypatch.setattr(pipeline, 'count', lambda name, attributes: seen.append(
        (name, attributes['outcome'])))
    catalog.Product.get(1), catalog.Product.get(1)
    assert seen == [('remote_framework.client.cache', 'miss'),
                    ('remote_framework.client.cache', 'hit')]
