"""``with_related()``: the records a list refers to, read at once from the
service that has them."""
import asyncio
import copy
import uuid

import pytest

from remote_framework import (
    Field,
    Message,
    RemoteModel,
    Resource,
    action,
    client,
    contract_of,
    request_context,
    service,
)
from remote_framework.exceptions import InvalidFilter, RemoteServerError
from remote_framework.openapi import from_openapi, to_openapi
from remote_framework.testing import fake

OPERATIONS = ['list', 'get', 'create', 'update', 'delete']


@service(name='catalog', version='v1')
class Catalog:
    class Category(Resource, operations=['list', 'get']):
        id: int = Field(pk=True, filterable=['exact', 'in'])
        name: str

    class Product(Resource, operations=['list', 'get']):
        id: int = Field(pk=True, filterable=['exact', 'in'])
        name: str = Field(filterable=True)
        category: int | None = Field(ref='Category')

    class Hidden(Resource, operations=['list', 'get']):
        id: int = Field(pk=True)

    class Code(Resource, operations=['list', 'get']):
        id: uuid.UUID = Field(pk=True, filterable=['in'])


class Line(Message):
    product: int = Field(ref='catalog.Product')
    quantity: int


class Gift(Message):
    product: int | None = Field(ref='catalog.Product')


@service(name='shop', version='v1')
class Shop:
    class Order(Resource, operations=OPERATIONS, page_size=3, batch=10):
        id: int = Field(pk=True, filterable=['exact', 'in'], orderable=True)
        product: int | None = Field(ref='catalog.Product', filterable=True)
        spare: int | None = Field(ref='catalog.Product', default=None)
        code: int | None = Field(ref='catalog.Code', default=None)
        hidden: int | None = Field(ref='catalog.Hidden', default=None)
        parent: int | None = Field(ref='Order', default=None)
        lines: list[Line] = Field(default=[])
        gift: Gift | None = Field(default=None)
        also: list[int] = Field(ref='catalog.Product', default=[])
        note: str | None

        @action()
        def swap(self) -> 'Shop.Order': ...


def order(id, product, **more):
    return {'id': id, 'product': product, 'spare': None, 'code': None, 'hidden': None,
            'parent': None, 'lines': [], 'gift': None, 'also': [], 'note': None, **more}


ORDERS = [order(1, 7), order(2, 8, spare=7), order(3, 7, parent=1), order(4, None),
          order(5, 99), order(6, 9, gift={'product': 8}, also=[7, 99],
                              lines=[{'product': 8, 'quantity': 1},
                                     {'product': 99, 'quantity': 2}]),
          order(7, 8, gift={'product': None})]


@pytest.fixture
def catalog():
    with fake(Catalog, seed={
            'Category': [{'id': 1, 'name': 'Tools'}],
            'Product': [{'id': 7, 'name': 'Drill', 'category': 1},
                        {'id': 8, 'name': 'Saw', 'category': None},
                        {'id': 9, 'name': 'Nut', 'category': 1}]}) as served:
        yield served


@pytest.fixture
def shop():
    def swap(record):
        return {**record, 'product': 9}
    with fake(Shop, seed={'Order': ORDERS}, actions={'Order': {'swap': swap}}) as served:
        yield served


@pytest.fixture
def products(catalog):
    return catalog.client().Product


@pytest.fixture
def orders(shop):
    return shop.client().Order.objects.order_by('id')


def names(records, path='product'):
    return [found and found.name for found in (r.related[path] for r in records)]


ALL = ['Drill', 'Saw', 'Drill', None, None, 'Nut', 'Saw']


class TestWhatComesBeside:
    def test_every_record_has_its_own_with_one_request_for_all(self, orders, products, catalog):
        assert names(orders.with_related(product=products)) == ALL
        assert len(catalog.calls) == 1

    def test_two_calls_add_up_and_the_last_one_counts(self, orders, products):
        one = orders.with_related(product=products).with_related(spare=products)
        assert set(one.first().related) == {'product', 'spare'}
        other = one.with_related(product=products.objects.filter(name='Saw'))
        assert names(other) == [None, 'Saw', None, None, None, None, 'Saw']

    def test_the_key_stays_the_key(self, orders, products):
        first = orders.with_related(product=products).first()
        assert first.product == 7
        assert first.related['product'].name == 'Drill'
        assert isinstance(first.related['product'], Catalog.Product)

    def test_two_fields_of_one_resource_are_one_request(self, orders, products, catalog):
        found = list(orders.with_related(product=products, spare=products))
        assert names(found, 'spare') == [None, 'Drill', None, None, None, None, None]
        assert len(catalog.calls) == 1

    def test_one_of_its_own_service(self, orders, shop):
        found = list(orders.with_related(parent=shop.client().Order))
        assert [o.related['parent'] and o.related['parent'].id for o in found] == \
            [None, None, 1, None, None, None, None]

    def test_inside_a_message_and_inside_a_list(self, orders, products, catalog):
        sixth = list(orders.with_related(gift__product=products, lines__product=products,
                                         also=products))[5]
        assert sixth.related['gift__product'].name == 'Saw'
        assert {k: p.name for k, p in sixth.related['lines__product'].items()} == {8: 'Saw'}
        assert {k: p.name for k, p in sixth.related['also'].items()} == {7: 'Drill'}
        assert len(catalog.calls) == 1

    def test_a_message_that_is_null_or_holds_a_null(self, orders, products):
        found = list(orders.with_related(gift__product=products))
        assert found[0].related == {'gift__product': None}
        assert found[6].related == {'gift__product': None}

    def test_nothing_to_ask_is_no_request(self, orders, products, catalog):
        assert names(orders.filter(id=4).with_related(product=products)) == [None]
        assert list(orders.filter(id=50).with_related(product=products)) == []
        assert catalog.calls == []

    def test_what_was_loaded_may_load_its_own(self, orders, catalog, shop):
        c = catalog.client()
        found = list(orders.with_related(
            product=c.Product.objects.with_related(category=c.Category)))
        assert found[0].related['product'].related['category'].name == 'Tools'
        assert found[1].related['product'].related['category'] is None
        assert len(catalog.calls) == 2

    def test_a_queryset_leaves_out_what_its_filter_does(self, orders, products):
        assert names(orders.with_related(product=products.objects.filter(name='Saw'))) == \
            [None, 'Saw', None, None, None, None, 'Saw']

    def test_many_keys_are_asked_a_hundred_at_a_time(self, shop):
        with fake(Catalog, seed={'Product': [{'id': n, 'name': f'p{n}', 'category': None}
                                             for n in range(1000, 1250)]}) as catalog:
            for n in range(1000, 1250):
                shop.Order.seed([order(n, n)])
            found = list(shop.client().Order.objects.filter(
                id__in=list(range(1000, 1250))).with_related(product=catalog.client().Product))
            assert all(o.related['product'].name == f'p{o.id}' for o in found)
            assert len(found) == 250 and len(catalog.calls) == 3


class TestEveryWayOfReading:
    def test_twice_asks_once(self, orders, products, catalog):
        queryset = orders.with_related(product=products)
        assert names(queryset) == names(queryset) == ALL
        assert len(queryset) == 7
        assert len(catalog.calls) == 1

    def test_one_record_after_reading_them_all_is_read_whole(self, orders, products, shop):
        beside = orders.filter(id__in=[1, 4]).with_related(product=products)
        assert names(beside) == ['Drill', None]
        shop.client().Order.update(4, product=9)       # a key nobody had then
        assert beside[1].related['product'].name == 'Nut'

    def test_a_page_at_a_time(self, orders, products, catalog):
        assert names(orders.with_related(product=products).iterator(chunk_size=3)) == ALL
        assert len(catalog.calls) == 3      # one for each page, and the last has a key too

    def test_one_record(self, orders, products, shop):
        beside = orders.with_related(product=products)
        assert beside.first().related['product'].name == 'Drill'
        assert beside[1].related['product'].name == 'Saw'
        assert beside.last().related['product'].name == 'Saw'
        assert beside.get(pk=6).related['product'].name == 'Nut'
        assert beside.get(id__in=[6]).related['product'].name == 'Nut'
        assert names(beside[1:3]) == ['Saw', 'Drill']
        assert beside.in_bulk([1])[1].related['product'].name == 'Drill'

    def test_awaited(self, shop, catalog):
        products = catalog.async_client().Product

        async def read():
            beside = shop.async_client().Order.objects.order_by('id').with_related(
                product=products)
            assert names([o async for o in beside]) == ALL
            assert names([o async for o in beside]) == ALL
            assert len(catalog.calls) == 1
            assert names([o async for o in beside.all().aiterator(chunk_size=3)]) == ALL
            assert (await beside.all().afirst()).related['product'].name == 'Drill'
            assert (await beside.aget(id__in=[6])).related['product'].name == 'Nut'
            assert await beside.filter(id=50).afirst() is None
        asyncio.run(read())

    def test_the_count_and_the_writes_ask_nothing_more(self, orders, products, catalog):
        beside = orders.with_related(product=products)
        assert beside.count() == 7 and beside.exists()
        assert beside.filter(id=1).update(note='x') == 1
        assert beside.filter(id=1).delete() == 1
        assert catalog.calls == []

    def test_a_queryset_is_not_changed_by_it(self, orders, products, catalog):
        orders.with_related(product=products)
        assert not hasattr(orders.first(), 'related')

    @pytest.mark.parametrize('form', [lambda q: q.values('id'), lambda q: q.raw(),
                                      lambda q: q.values_list('id', flat=True)])
    def test_where_there_is_no_record_to_leave_it_in(self, orders, products, form):
        with pytest.raises(InvalidFilter, match='give none'):
            list(form(orders.with_related(product=products)))


class TestARecordWithIt:
    def test_it_saves_and_compares_as_without(self, orders, products, shop):
        with_it, without = orders.with_related(product=products).first(), orders.first()
        assert with_it == without and with_it.as_dict() == without.as_dict()
        assert with_it.changed_fields == ()
        with_it.note = 'ring'
        with_it.save()
        assert shop.calls[-1].body == {'note': 'ring'}
        assert with_it.related['product'].name == 'Drill'

    def test_what_it_no_longer_refers_to_is_gone(self, orders, products):
        record = orders.with_related(product=products, spare=products).get(pk=2)
        record.product = 7
        record.save()
        assert 'product' not in record.related          # it was the saw
        assert record.related['spare'].name == 'Drill'

    def test_an_action_that_changes_the_key_too(self, orders, products):
        record = orders.with_related(product=products).first()
        record.swap()
        assert record.product == 9 and record.related == {}

    def test_a_copy_has_it(self, orders, products):
        record = copy.deepcopy(orders.with_related(product=products).first())
        assert record.related['product'].name == 'Drill'


class TestWhoSeesWhat:
    def test_the_other_service_decides_for_this_user(self, orders):
        @service(name='catalog', version='v1')
        class Owned:
            class Product(Resource, operations=['list', 'get']):
                id: int = Field(pk=True, filterable=['in'])
                owner: int

        from remote_framework import current_context
        with fake(Owned, seed={'Product': [{'id': 7, 'owner': 1}, {'id': 8, 'owner': 2}]},
                  scopes={'Product': {
                      'owner': lambda: int(current_context().user_id)}}) as catalog:
            beside = orders.with_related(product=catalog.client().Product)
            for user, seen in (('1', [7, None]), ('2', [None, 8])):
                with request_context(user_id=user):
                    found = [o.related['product'] for o in beside.filter(id__in=[1, 2])]
                    assert [p and p.id for p in found] == seen

    def test_a_failure_there_is_the_failure_of_the_query(self, orders, products, catalog):
        with catalog.failing(500), pytest.raises(RemoteServerError):
            list(orders.with_related(product=products))


class TestWhatIsRefused:
    @pytest.mark.parametrize('path, target, message', [
        ('nothing', 'Product', 'nothing is not a field of Order'),
        ('lines__nothing', 'Product', 'lines__nothing is not a field'),
        ('product__name', 'Product', 'product__name is not a field'),
        ('note', 'Product', 'holds no key'),
        ('lines', 'Product', 'holds no key'),
        ('product', 'Category', 'refers to catalog.Product, not to catalog.Category'),
        ('hidden', 'Hidden', r"filterable=\['exact', 'in'\]"),
        ('code', 'Code', 'code is int and the key of catalog.Code is UUID'),
    ])
    def test_before_any_request(self, orders, catalog, shop, path, target, message):
        with pytest.raises(InvalidFilter, match=message):
            orders.with_related(**{path: getattr(catalog.client(), target)})
        assert catalog.calls == shop.calls == []

    def test_a_resource_of_another_service_with_the_same_name(self, orders):
        @service(name='archive', version='v1')
        class Archive:
            class Product(Resource, operations=['list']):
                id: int = Field(pk=True, filterable=['in'])

        with fake(Archive) as archive, \
                pytest.raises(InvalidFilter, match='not to archive.Product'):
            orders.with_related(product=archive.client().Product)

    def test_a_slice_and_a_queryset_of_no_records(self, orders, products):
        with pytest.raises(InvalidFilter, match='slice'):
            orders.with_related(product=products.objects[:3])
        with pytest.raises(InvalidFilter, match='queryset of records'):
            orders.with_related(product=products.objects.values('id'))

    def test_something_else(self, orders):
        with pytest.raises(TypeError, match='such as catalog.Product'):
            orders.with_related(product=Catalog.Product)

    def test_a_resource_with_a_related_of_its_own(self, products):
        @service(name='shop', version='v1')
        class Taken:
            class Order(Resource, operations=OPERATIONS):
                id: int = Field(pk=True)
                product: int = Field(ref='catalog.Product')
                related: list[int] = Field(default=[])

        with fake(Taken, seed={'Order': [{'id': 1, 'product': 7, 'related': [2]}]}) as served:
            records = served.client().Order
            with pytest.raises(TypeError, match="has a 'related' of its own"):
                records.objects.with_related(product=products)
            record = records.get(1)
            record.related = [3]
            record.save()                 # and its own is left as it is
            assert record.related == [3]


class TestOtherModels:
    def test_a_remote_model_on_either_side(self, shop, catalog):
        class Order(RemoteModel, contract=Shop.Order):
            pass

        class Product(RemoteModel, contract=Catalog.Product):
            def shout(self):
                return self.name.upper()

        shop.attach(Order), catalog.attach(Product)
        found = Order.objects.order_by('id').with_related(product=Product).first()
        assert type(found) is Order and found.related['product'].shout() == 'DRILL'
        assert Order.objects.with_related(product=Product.objects).get(
            pk=1).related['product'].shout() == 'DRILL'

    def test_a_model_with_a_related_of_its_own(self, shop, products):
        class Order(RemoteModel, contract=Shop.Order):
            def related(self):
                return 'mine'

        shop.attach(Order)
        with pytest.raises(TypeError, match='of its own'):
            Order.objects.with_related(product=products)

    def test_contracts_read_from_openapi(self, shop, catalog):
        read = client(from_openapi(to_openapi(contract_of(Shop))), backend=shop.backend(versioned=False))
        other = client(from_openapi(to_openapi(contract_of(Catalog))),
                       backend=catalog.backend(versioned=False))
        found = list(read.Order.objects.order_by('id').with_related(
            product=other.Product, lines__product=other.Product))
        assert names(found) == ALL
        assert found[5].related['lines__product'][8].name == 'Saw'


class TestDjangoModels:
    def test_a_django_model_on_either_side(self, shop, catalog):
        from remote_framework.django import RemoteModel as DjangoModel

        class RelatedOrder(DjangoModel, contract=Shop.Order):
            class Meta:
                app_label = 'tests'
                managed = False

        class RelatedProduct(DjangoModel, contract=Catalog.Product):
            class Meta:
                app_label = 'tests'
                managed = False

        shop.attach(RelatedOrder), catalog.attach(RelatedProduct)
        found = list(RelatedOrder.objects.order_by('id').with_related(
            product=RelatedProduct, lines__product=RelatedProduct))
        assert names(found) == ALL
        assert type(found[0].related['product']) is RelatedProduct
        assert found[5].related['lines__product'][8].name == 'Saw'
        assert len(catalog.calls) == 1
