"""``serve(sources=...)``: a field served from another column, or another table.

What is asked, in order of what a mistake would cost: that no write is lost or
goes to somebody else's record, that a list costs the same queries whatever it
holds, that a query means what it means over any other store, and that what
cannot be honoured refuses to start.
"""
import types
import uuid
from decimal import Decimal

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import include, path

from remote_framework import Field, Resource, action, contract_of, service
from remote_framework.binding.rest import Condition, Query, parse_list
from remote_framework.exceptions import ConfigurationError
from remote_framework.handler import Conflict, MemoryStore, ResourceHandler
from remote_framework.server import DjangoStore, serve
from tests.serverapp.models import Item, Maker, Sheet, Stock

STOCKS = '/api/v1/stocks/'
EVERYTHING = ['list', 'get', 'create', 'update', 'delete']
TEXT = ['exact', 'in', 'icontains', 'startswith']
SOURCES = {
    'place': 'shelf',
    'item_sku': 'item__sku',
    'item_labels': 'item__labels',
    'spare_sku': 'spare__sku',
    'spare_price': 'spare__price',
    'maker': 'item__maker',
    'maker_name': 'item__maker__name',
}


@service(name='inventory', version='v1')
class Inventory:
    class Maker(Resource, operations=['list']):
        id: int = Field(pk=True)

    class Item(Resource, operations=['list']):
        id: int = Field(pk=True)

    class Stock(Resource, operations=EVERYTHING, batch=50, max_page_size=100):
        id: int = Field(pk=True, filterable=['in'])
        item: int = Field(ref='Item', filterable=True)
        spare: int | None = Field(ref='Item')
        place: str = Field(max_length=10, filterable=TEXT, orderable=True, searchable=True)
        quantity: int = Field(default=0)
        item_sku: str = Field(read_only=True, max_length=20, filterable=TEXT, orderable=True,
                              searchable=True)
        item_labels: list[str] = Field(read_only=True)
        spare_sku: str | None = Field(read_only=True, max_length=20, filterable=[*TEXT, 'isnull'],
                                      orderable=True, searchable=True)
        spare_price: Decimal | None = Field(read_only=True, filterable=['gt', 'isnull'],
                                            orderable=True)
        maker: int | None = Field(ref='Maker', read_only=True, filterable=['exact', 'isnull'],
                                  orderable=True)
        maker_name: str | None = Field(read_only=True, max_length=30, filterable=[*TEXT, 'isnull'],
                                       orderable=True)

        @action(batch=50)
        def take(self, quantity: int) -> 'Inventory.Stock': ...


STOCK = contract_of(Inventory).resource('Stock')


def asked(parameters, resource=STOCK):
    return parse_list(resource, parameters.items())


def take(record, quantity):
    return {'quantity': record['quantity'] - quantity}


@pytest.fixture
def items(db):
    acme = Maker.objects.create(name='Acme')
    bolt = Maker.objects.create(name='Bolt')
    return [Item.objects.create(sku='A-1', maker=bolt, owner='ana', labels=['new'],
                                price=Decimal('5')),
            Item.objects.create(sku='B-1', maker=acme, owner='bob'),
            Item.objects.create(sku='C-1', owner='ana', price=Decimal('1.50'))]


def fill(items, count=9):
    a, b, c = items
    for number in range(count):
        Stock.objects.create(item=items[number % 3], spare=[None, c, a, b][number % 4],
                             shelf=f's{number}', quantity=10)


@pytest.fixture
def store(items):
    fill(items)
    return DjangoStore(STOCK, Stock.objects, sources=SOURCES)


@pytest.fixture
def client(settings, items, client):
    settings.USE_TZ = True

    def mount(contract=Inventory, **options):
        options = {'Maker': Maker.objects, 'Item': Item.objects, 'Stock': Stock.objects,
                   'sources': {'Stock': SOURCES}, 'actions': {'Stock': {'take': take}}, **options}
        urls = types.ModuleType('sources_urls')
        urls.urlpatterns = [path('api/', include(serve(contract, **{
            name: value for name, value in options.items() if value is not None})))]
        settings.ROOT_URLCONF = urls
        return client
    return mount


def send(client, method, url, body):
    return getattr(client, method)(url, body, content_type='application/json')


def queries(run):
    with CaptureQueriesContext(connection) as seen:
        run()
    return len(seen)


class TestWhatIsRead:
    def test_each_value_from_where_it_is(self, client, items):
        a, _, c = items
        stock = Stock.objects.create(item=a, spare=c, shelf='s1', quantity=4)

        assert client().get(f'{STOCKS}{stock.pk}/').json() == {
            'id': stock.pk, 'item': a.pk, 'spare': c.pk, 'place': 's1', 'quantity': 4,
            'item_sku': 'A-1', 'item_labels': ['new'], 'spare_sku': 'C-1',
            'spare_price': '1.50', 'maker': a.maker_id, 'maker_name': 'Bolt'}

    def test_a_relation_that_leads_nowhere_is_null(self, client, items):
        stock = Stock.objects.create(item=items[2], shelf='s1')

        found = client().get(f'{STOCKS}{stock.pk}/').json()

        assert [found[name] for name in ('spare_sku', 'spare_price', 'maker', 'maker_name')] == [
            None] * 4

    def test_a_record_the_other_tables_manager_hides_is_still_read(self, client, items):
        # The row refers to it: the shelf does not stop having it.
        Stock.objects.create(item=items[0], shelf='s1')
        Item.objects.update(hidden=True)

        assert client().get(STOCKS).json()['results'][0]['item_sku'] == 'A-1'

    @pytest.mark.parametrize('count', [3, 60])
    def test_a_list_costs_the_same_queries_whatever_it_holds(self, client, items, count):
        fill(items, count)
        served = client()

        # The page and its count.
        assert queries(lambda: served.get(f'{STOCKS}?limit=100')) == 2

    def test_a_record_is_one_query(self, client, items):
        fill(items, 1)
        served = client()

        pk = Stock.objects.get().pk

        assert queries(lambda: served.get(f'{STOCKS}{pk}/')) == 1

    def test_a_key_the_record_already_holds_is_not_joined(self, items):
        @service(name='inventory', version='v1')
        class Keys:
            class Stock(Resource):
                id: int = Field(pk=True)
                item_id: int = Field(read_only=True, filterable=True)
                maker_id: int | None = Field(read_only=True)
        fill(items, 1)
        store = DjangoStore(Keys.Stock, Stock.objects,
                            sources={'item_id': 'item__id', 'maker_id': 'item__maker__id'})

        with CaptureQueriesContext(connection) as seen:
            record = store.get(Stock.objects.get().pk)

        assert record['item_id'] == items[0].pk
        assert record['maker_id'] == items[0].maker_id
        assert seen[-1]['sql'].count('JOIN') == 1        # item, and not maker

    def test_the_far_end_of_a_one_to_one(self, items):
        @service(name='inventory', version='v1')
        class Sheets:
            class Item(Resource, operations=EVERYTHING):
                id: int = Field(pk=True)
                sku: str = Field(max_length=20)
                text: str | None = Field(read_only=True, max_length=50, filterable=['isnull'],
                                         orderable=True)
        Sheet.objects.create(item=items[0], text='long')
        store = DjangoStore(Sheets.Item, Item.objects, sources={'text': 'sheet__text'})
        spec = contract_of(Sheets).resource('Item')

        found = {}
        assert queries(lambda: found.update(
            (record['sku'], record['text'])
            for record in store.list(asked({}, spec), 10, 0)[0])) == 2
        assert found == {'A-1': 'long', 'B-1': None, 'C-1': None}
        assert store.create({'sku': 'D-1'})['text'] is None
        assert store.update(items[0].pk, {'sku': 'A-2'}, expected={'text': 'long'})['sku'] == 'A-2'


#: Every way a query can look at a field of another table.
QUERIES = [
    {'item_sku': ['A-1']}, {'item_sku__in': ['A-1,C-1']}, {'item_sku__icontains': ['b']},
    {'spare_sku': ['C-1']}, {'spare_sku__isnull': ['true']}, {'spare_sku__isnull': ['false']},
    {'spare_sku__startswith': ['A']}, {'spare_price__gt': ['2']}, {'spare_price__isnull': ['true']},
    {'maker__isnull': ['true']}, {'maker_name': ['Acme']}, {'maker_name__icontains': ['o']},
    {'maker_name__isnull': ['true'], 'spare_sku__isnull': ['false']},
    {'place__in': ['s1,s2']}, {'search': ['a-1']}, {'search': ['s1']}, {'search': ['a-1 c-1']},
]
ORDERINGS = ['item_sku', '-item_sku', 'spare_sku', '-spare_sku', 'spare_price', '-spare_price',
             'maker', '-maker', 'maker_name,-spare_sku', '-maker_name,spare_price', 'place']


class TestAQueryMeansWhatItMeansAnywhere:
    """The same answers as memory, which knows nothing of tables."""

    @staticmethod
    def both(store, query):
        memory = MemoryStore(STOCK, store.list(asked({}), 100, 0)[0])
        return ([record['id'] for record in one.list(query, 100, 0)[0]]
                for one in (store, memory))

    @pytest.mark.parametrize('params', QUERIES, ids=str)
    def test_filters_and_search(self, store, params):
        query = asked(params)
        ours, theirs = self.both(store, query)
        assert ours == theirs
        assert store.list(query, 100, 0)[1] == len(theirs)

    @pytest.mark.parametrize(('field', 'lookup', 'value'), [
        ('spare_sku', 'exact', 'C-1'), ('spare_sku', 'in', ('A-1', 'C-1')),
        ('spare_price', 'gt', Decimal('2')), ('maker_name', 'exact', 'Acme'),
        ('maker_name', 'isnull', True)])
    def test_an_exclusion_keeps_what_has_no_value(self, store, field, lookup, value):
        ours, theirs = self.both(store, Query(
            conditions=(Condition(field, lookup, True, value),), ordering=('id',)))
        assert ours == theirs

    @pytest.mark.parametrize('ordering', ORDERINGS)
    def test_pages_by_cursor_neither_skip_nor_repeat(self, store, ordering):
        handler = ResourceHandler(STOCK, store, actions={'take': take})
        whole = [record['id'] for record in store.list(
            asked({'ordering': [ordering]}), 100, 0)[0]]
        assert len(whole) == 9

        read, cursor = [], None
        while True:
            params = {'ordering': [ordering], 'limit': ['2'],
                      **({'cursor': [cursor]} if cursor else {})}
            body = handler.list(asked(params)).body(lambda place: 'next')
            read += [record['id'] for record in body['results']]
            cursor = body['next_cursor']
            if cursor is None:
                break
        assert read == whole

    def test_ordering_by_a_key_of_another_table_is_by_the_key(self, store):
        # Not by the related model's own ordering, as for a reference of its own.
        keys = [record['maker'] for record in store.list(
            asked({'ordering': ['maker'], 'maker__isnull': ['false']}), 100, 0)[0]]
        assert keys == sorted(keys)


class TestWhatIsWritten:
    def test_a_create_answers_with_the_other_record_and_never_changes_it(self, client, items):
        a, _, c = items
        answer = send(client(), 'post', STOCKS, {
            'item': a.pk, 'spare': c.pk, 'place': 's1', 'item_sku': 'HACKED'})

        assert answer.status_code == 201, answer.content
        assert (answer.json()['item_sku'], answer.json()['spare_sku']) == ('A-1', 'C-1')
        assert Stock.objects.get().shelf == 's1'
        assert not Item.objects.filter(sku='HACKED').exists()

    def test_an_update_that_refers_to_another_record_answers_with_that_one(self, client, items):
        stock = Stock.objects.create(item=items[0], spare=items[0], shelf='s1')

        answer = send(client(), 'patch', f'{STOCKS}{stock.pk}/',
                      {'item': items[1].pk, 'spare': None, 'place': 's2'}).json()

        assert (answer['item_sku'], answer['maker_name'], answer['spare_sku'], answer['place']
                ) == ('B-1', 'Acme', None, 's2')

    def test_what_is_refused_is_said_with_the_contracts_name(self, client, items):
        served = client()
        body = {'item': items[0].pk, 'place': 's1'}
        assert send(served, 'post', STOCKS, body).status_code == 201

        again = send(served, 'post', STOCKS, {**body, 'quantity': 'many'})

        # Both at once: the store is asked before the write, by its own names.
        assert again.status_code == 400
        assert set(again.json()) == {'place', 'quantity'}

    def test_a_batch_reads_the_other_records_once(self, client, items):
        served = client()

        def create(count, prefix):
            answer = send(served, 'post', f'{STOCKS}_batch_create/', {'records': [
                {'item': items[n % 3].pk, 'spare': items[0].pk, 'place': f'{prefix}{n}'}
                for n in range(count)]})
            assert answer.status_code == 201, answer.content
            assert [r['item_sku'] for r in answer.json()['records']] == [
                items[n % 3].sku for n in range(count)]

        def reads(count, prefix):
            with CaptureQueriesContext(connection) as seen:
                create(count, prefix)
            return len([q for q in seen if '"serverapp_item"."sku"' in q['sql']
                        or '"serverapp_maker"."name"' in q['sql']])
        # item, its maker, spare: one each.
        assert reads(3, 'a') == reads(30, 'b') == 3

    def test_an_action_runs_on_what_it_was_shown(self, client, items):
        stock = Stock.objects.create(item=items[0], spare=None, shelf='s1', quantity=10)
        served = client()

        one = send(served, 'post', f'{STOCKS}{stock.pk}/take/', {'quantity': 3})

        assert (one.status_code, one.json()['quantity'], one.json()['item_sku']) == (200, 7, 'A-1')

    def test_an_action_may_give_back_the_whole_record(self, client, items):
        stock = Stock.objects.create(item=items[0], shelf='s1', quantity=10)
        served = client(actions={'Stock': {
            'take': lambda record, quantity: {**record, 'quantity': 1}}})

        assert send(served, 'post', f'{STOCKS}{stock.pk}/take/', {'quantity': 3}
                    ).json()['quantity'] == 1

    def test_one_that_stores_another_records_value_is_told_so(self, store):
        with pytest.raises(ConfigurationError, match=r'item_sku is read from Item\.sku'):
            store.update(Stock.objects.first().pk, {'item_sku': 'X'}, expected={'item_sku': 'A-1'})
        with pytest.raises(ConfigurationError, match='leave it out'):
            store.create({'item_sku': 'X'})


class TestAConditionalWrite:
    """``update(expected=...)``, which is what an action and ``if_unchanged=`` stand on."""

    def test_it_holds_while_the_other_record_does(self, store):
        stock = Stock.objects.get(shelf='s1')
        record = store.get(stock.pk)
        expected = {name: record[name] for name in record if name not in ('id', 'item_labels')}

        assert store.update(stock.pk, {'quantity': 1}, expected=expected)['quantity'] == 1
        assert store.update(stock.pk, {'quantity': 2}, expected={
            **expected, 'quantity': 1})['quantity'] == 2

    def test_a_change_of_the_other_record_is_a_conflict(self, store, items):
        stock = Stock.objects.get(shelf='s1')
        Item.objects.filter(pk=stock.item_id).update(sku='Z-9')

        with pytest.raises(Conflict):
            store.update(stock.pk, {'quantity': 1}, expected={'item_sku': 'B-1'})
        assert Stock.objects.get(pk=stock.pk).quantity == 10

    @pytest.mark.parametrize(('column', 'field', 'value'), [
        ('item', 'item_sku', 'B-1'), ('spare', 'spare_sku', 'C-1')])
    def test_referring_to_another_one_between_the_two_is_a_conflict(self, store, items,
                                                                    monkeypatch, column, field,
                                                                    value):
        # Between the comparison and the UPDATE, another request moves the row.
        stock = Stock.objects.get(shelf='s1')
        read = store._one

        def moved(pk):
            instance = read(pk)
            Stock.objects.filter(pk=pk).update(**{column: items[0]})
            return instance
        monkeypatch.setattr(store, '_one', moved)

        with pytest.raises(Conflict):
            store.update(stock.pk, {'quantity': 1}, expected={field: value})
        assert Stock.objects.get(pk=stock.pk).quantity == 10

    def test_the_condition_is_in_the_update_itself(self, store):
        # With a join, Django writes WHERE id IN (SELECT ...), which PostgreSQL
        # does not ask again after waiting for the write that got there first.
        stock = Stock.objects.get(shelf='s1')

        with CaptureQueriesContext(connection) as seen:
            store.update(stock.pk, {'quantity': 1}, expected={
                'quantity': 10, 'item_sku': 'B-1', 'maker_name': 'Acme'})

        (update,) = [q['sql'] for q in seen if q['sql'].startswith('UPDATE')]
        assert 'SELECT' not in update
        assert '"item_id" =' in update and '"quantity" = 10' in update

    def test_it_costs_one_query_more(self, store):
        pk = Stock.objects.get(shelf='s1').pk

        def cost(**expected):
            return queries(lambda: store.update(pk, {'quantity': 10}, expected=expected))
        assert cost(quantity=10, item_sku='B-1', maker_name='Acme') == cost(quantity=10) + 1

    def test_a_record_that_is_gone_is_none(self, store):
        assert store.update(0, {'quantity': 1}, expected={'item_sku': 'B-1'}) is None


def lines(**options):
    @service(name='inventory', version='v1')
    class Lines:
        class Stock(Resource, operations=options.get('operations', ['list', 'get'])):
            id: int = Field(pk=True)
            item: int = Field(ref='Item', read_only=options.get('read_only', False))
            quantity: int = Field(default=0)
            owner: str = Field(read_only=True, max_length=20)

        class Item(Resource, operations=['list']):
            id: int = Field(pk=True)
    return Lines


class TestWhoseItIs:
    """``scopes=`` by a field of another record."""

    @pytest.fixture
    def as_ana(self, client, items):
        fill(items, 3)

        def mount(contract):
            return client(contract, Maker=None, sources={'Stock': {'owner': 'item__owner'}},
                          actions=None, scopes={'Stock': {'owner': lambda: 'ana'}})
        return mount

    def test_somebody_elses_does_not_exist(self, as_ana):
        served = as_ana(lines(operations=['list', 'get', 'delete', 'update'], read_only=True))
        theirs, mine = (Stock.objects.get(item__owner='bob'),
                        Stock.objects.filter(item__owner='ana').first())

        assert {row['owner'] for row in served.get(STOCKS).json()['results']} == {'ana'}
        assert served.get(f'{STOCKS}{theirs.pk}/').status_code == 404
        assert send(served, 'patch', f'{STOCKS}{theirs.pk}/', {'quantity': 0}).status_code == 404
        assert served.delete(f'{STOCKS}{theirs.pk}/').status_code == 404
        assert send(served, 'patch', f'{STOCKS}{mine.pk}/', {'quantity': 0}).status_code == 200

    @pytest.mark.parametrize(('operations', 'named'), [
        (['list', 'create'], 'a create'), (['list', 'update'], 'an update of item')])
    def test_a_write_that_could_refer_to_somebody_elses_refuses_to_start(self, as_ana,
                                                                         operations, named):
        with pytest.raises(ImproperlyConfigured, match=named):
            as_ana(lines(operations=operations))


def one(annotation, field=None, operations=('list', 'get'), name='value'):
    """A contract of one resource with the field under test."""
    body = {'__annotations__': {'id': int, name: annotation}, 'id': Field(pk=True)}
    if field is not None:
        body[name] = field
    resource = types.new_class('Stock', (Resource,), {'operations': list(operations)},
                               lambda space: space.update(body))
    return service(name='inventory', version='v1')(
        type('Inventory', (), {'Stock': resource}))


WRITES = ('list', 'get', 'create')


class TestItRefusesToStart:
    @pytest.mark.parametrize(('contract', 'source', 'problem'), [
        (one(str), 'item__nothing', 'Item has no field nothing'),
        (one(str), 'nothing__sku', 'Stock has no field nothing'),
        (one(str), 'shelf__sku', 'Stock.shelf is not a relation'),
        (one(str), 'item__labels__0', 'Item.labels is not a relation'),
        (one(int), 'item__stock__quantity', 'leads to many records'),
        (one(int), 'item__maker', 'only a ForeignKey serving a Field'),
        (one(int), 'item__sheet', 'only a ForeignKey serving a Field'),
        (one(int), 'item__sku', 'Item.sku is a CharField'),
        (one(str), 'spare__sku', r'may be empty.*Optional\[str\]'),
        (one(str), 'item__maker__name', 'may be empty'),
        (one(str), 'item__sheet__text', 'may be empty'),
        (one(Decimal), 'item__price', 'the column admits NULL'),
        (one(str, Field(max_length=5)), 'item__sku', 'the column holds up to 20'),
        (one(str, operations=WRITES), 'item__sku', r'Declare it Field\(read_only=True\)'),
        (one(str, Field(read_only=True, initial='x'), operations=WRITES), 'item__sku',
         'nowhere to store it'),
        (one(str), 7, 'the name of a model field'),
    ])
    def test_a_source_it_cannot_honour(self, contract, source, problem):
        with pytest.raises(ImproperlyConfigured, match=problem):
            serve(contract, Stock=Stock.objects, sources={'Stock': {'value': source}})
        with pytest.raises(ConfigurationError, match=problem):
            DjangoStore(contract.Stock, Stock.objects, sources={'value': source})

    def test_a_key_of_another_record(self):
        @service(name='inventory', version='v1')
        class Keyed:
            class Stock(Resource):
                sku: str = Field(pk=True)
        with pytest.raises(ImproperlyConfigured, match='several records could share it'):
            serve(Keyed, Stock=Stock.objects, sources={'Stock': {'sku': 'item__sku'}})

    def test_a_name_the_contract_does_not_have(self):
        with pytest.raises(ImproperlyConfigured) as refused:
            serve(one(str), Stock=Stock.objects,
                  sources={'Stock': {'value': 'shelf', 'valeu': 'shelf'}, 'Stok': {}})
        assert 'Stock.valeu: the contract has no such field' in str(refused.value)
        assert 'sources for Stok' in str(refused.value)

    @pytest.mark.parametrize('operations', [['create'], ['update'], ['list', 'get']])
    def test_two_fields_that_would_write_one_column(self, items, operations):
        @service(name='inventory', version='v1')
        class Twice:
            class Stock(Resource, operations=operations):
                id: int = Field(pk=True)
                shelf: str = Field(max_length=10)
                place: str = Field(max_length=10)
        fill(items, 1)

        def store():
            return DjangoStore(Twice.Stock, Stock.objects, sources={'place': 'shelf'})
        if operations == ['list', 'get']:       # nothing to lose
            assert store().get(Stock.objects.get().pk)['place'] == 's0'
        else:
            with pytest.raises(ConfigurationError, match='Stock.shelf already stores Stock.shelf'):
                store()


def test_a_public_key_with_another_name(items):
    # A table with a number of its own and the UUID that others know it by.
    @service(name='inventory', version='v1')
    class Public:
        class Item(Resource, operations=EVERYTHING):
            id: uuid.UUID = Field(pk=True)
            sku: str = Field(max_length=20)

        class Stock(Resource, operations=['list', 'get']):
            id: int = Field(pk=True)
            item: uuid.UUID = Field(ref='Item', filterable=True)
    a = items[0]
    fill(items, 3)
    store = DjangoStore(Public.Item, Item.objects, sources={'id': 'uuid'})
    stocks = DjangoStore(Public.Stock, Stock.objects, sources={'item': 'item__uuid'})

    assert store.get(a.uuid) == {'id': a.uuid, 'sku': 'A-1'}
    assert store.update(a.uuid, {'sku': 'A-2'}, expected={'sku': 'A-1'})['sku'] == 'A-2'
    assert store.create({'sku': 'N-1'})['id'] == Item.objects.get(sku='N-1').uuid
    assert store.delete(a.uuid)
    found, count = stocks.list(asked({'item': [str(items[1].uuid)]},
                                     contract_of(Public).resource('Stock')), 10, 0)
    assert (count, found[0]['item']) == (1, items[1].uuid)
