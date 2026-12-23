"""``scopes=``: a request sees its own records, and the rest do not exist for it."""
import asyncio
import logging

import pytest

pytest.importorskip('grpc')

from remote_framework import Field, Resource, action, client, request_context, service  # noqa: E402
from remote_framework.backends.grpc_backend import GrpcBackend  # noqa: E402
from remote_framework.binding.protobuf import make_lock  # noqa: E402
from remote_framework.conformance import ACTIONS as CATALOG_ACTIONS  # noqa: E402
from remote_framework.conformance import PRODUCT, rows  # noqa: E402
from remote_framework.context import current_context  # noqa: E402
from remote_framework.exceptions import (  # noqa: E402
    ConfigurationError,
    ObjectDoesNotExist,
    RemoteNotFound,
    RemotePermissionDenied,
    RemoteValidationError,
)
from remote_framework.grpc_server import grpc_server  # noqa: E402
from remote_framework.handler import (  # noqa: E402
    AsyncMemoryStore,
    Conflict,
    MemoryStore,
    NotAllowed,
    NotFound,
    ResourceHandler,
)
from remote_framework.resilience import NullCircuitBreaker  # noqa: E402
from remote_framework.scopes import ANY_VALUE  # noqa: E402
from remote_framework.testing import fake  # noqa: E402
from tests.conformance.test_servers import django_store, sqlalchemy_store  # noqa: E402

GONE = (RemoteNotFound, ObjectDoesNotExist)


@service(name='orders', version='v1')
class Orders:
    class Order(Resource, operations=['list', 'get', 'create', 'update', 'delete']):
        id: int = Field(pk=True)
        customer: int
        note: str = Field(default='', filterable=['exact'])

        @action()
        def cancel(self) -> 'Orders.Order': ...

    class Receipt(Resource, operations=['list', 'get', 'create']):
        id: int = Field(pk=True)
        customer: int = Field(read_only=True)
        total: int


ORDERS = [{'id': 1, 'customer': 7, 'note': 'a'}, {'id': 2, 'customer': 8, 'note': 'a'},
          {'id': 3, 'customer': 7, 'note': 'b'}]
ACTIONS = {'Order': {'cancel': lambda record: {'note': 'cancelled'}}}


def whose():
    user = current_context().user_id
    if user == 'admin':
        return ANY_VALUE
    if user == 'team':
        return [7, 8]
    if user == 'nobody':
        return []
    return user


SCOPES = {'Order': {'customer': whose}, 'Receipt': {'customer': whose}}


@pytest.fixture(params=['http', 'grpc'])
def orders(request, settings):
    """The client; who it is, ``request_context(user_id=...)`` says."""
    settings.REMOTE_MODEL_TRUST_IDENTITY_HEADERS = True
    if request.param == 'http':
        with fake(Orders, seed={'Order': ORDERS}, actions=ACTIONS, scopes=SCOPES) as served:
            yield served.client()
        return
    lock = make_lock(Orders)
    server = grpc_server(
        Orders, {'Order': MemoryStore(Orders.Order, ORDERS),
                 'Receipt': MemoryStore(Orders.Receipt)},
        '127.0.0.1:0', anonymous=True, actions=ACTIONS, lock=lock, scopes=SCOPES)
    backend = GrpcBackend(Orders, base_url=f'grpc://127.0.0.1:{server.port}', lock=lock,
                          auth_method='none', max_retries=0,
                          circuit_breaker=NullCircuitBreaker())
    yield client(Orders, backend=backend)
    backend.close()
    server.stop(0)


def ids(found):
    return sorted(order.id for order in found)


def test_a_list_and_its_count_leave_out_the_rest(orders):
    with request_context(user_id='7'):
        assert ids(orders.Order.objects.all()) == [1, 3]
        assert orders.Order.objects.count() == 2
        assert ids(orders.Order.objects.filter(note='a')) == [1]
    with request_context(user_id='8'):
        assert ids(orders.Order.objects.all()) == [2]


@pytest.mark.parametrize('call', [
    lambda o, pk: o.get(pk), lambda o, pk: o.update(pk, note='mine'),
    lambda o, pk: o.delete(pk), lambda o, pk: o.cancel(pk)], ids=['get', 'update', 'delete', 'action'])
def test_a_record_of_somebody_else_is_one_that_does_not_exist(orders, call):
    with request_context(user_id='7'):
        with pytest.raises(GONE) as theirs:
            call(orders.Order, 2)
        with pytest.raises(GONE) as nobodys:
            call(orders.Order, 99)
        assert str(theirs.value).replace(' 2', ' 99') == str(nobodys.value)
        call(orders.Order, 1)
    with request_context(user_id='8'):
        assert orders.Order.get(2).note == 'a'


def test_a_create_is_the_callers(orders):
    with request_context(user_id='7'):
        assert orders.Order.create(note='new').customer == 7
        assert orders.Order.create(customer=7).customer == 7
        with pytest.raises(RemoteValidationError) as caught:
            orders.Order.create(customer=8)
        assert caught.value.response_data == {
            'customer': ['not a value this request may write']}
        assert orders.Receipt.create(total=3).customer == 7


def test_an_update_cannot_give_it_away(orders):
    with request_context(user_id='7'):
        with pytest.raises(RemoteValidationError):
            orders.Order.update(1, customer=8)
        assert orders.Order.get(1).customer == 7


def test_several_values_and_none(orders):
    with request_context(user_id='team'):
        assert ids(orders.Order.objects.all()) == [1, 2, 3]
        assert orders.Order.update(1, customer=8).customer == 8
        # Which of them a new one is for has to be said, and the client that
        # cannot write the field cannot say it.
        with pytest.raises(RemoteValidationError):
            orders.Order.create(note='x')
        with pytest.raises(RemotePermissionDenied):
            orders.Receipt.create(total=1)
    with request_context(user_id='nobody'):
        assert ids(orders.Order.objects.all()) == []


def test_any_value_puts_no_limit(orders):
    with request_context(user_id='admin'):
        assert ids(orders.Order.objects.all()) == [1, 2, 3]
        assert orders.Order.update(1, customer=8).customer == 8
        assert orders.Order.create(customer=9).customer == 9
        with pytest.raises(RemotePermissionDenied):
            orders.Receipt.create(total=1)


@pytest.mark.parametrize('user', [None, 'gateway'])
def test_a_request_that_does_not_say_whose_it_is_gets_nothing(orders, user):
    with request_context(user_id=user):
        for call in (lambda: orders.Order.get(1), lambda: list(orders.Order.objects.all()),
                     lambda: orders.Order.create(customer=7), lambda: orders.Order.delete(1),
                     lambda: orders.Order.update(1, note='x'), lambda: orders.Order.cancel(1)):
            with pytest.raises(RemotePermissionDenied):
                call()


def test_the_log_says_why_and_the_answer_does_not(caplog):
    order = ResourceHandler(Orders.Order.__remote_contract__,
                            MemoryStore(Orders.Order, ORDERS), actions=ACTIONS['Order'],
                            scope={'customer': lambda: 'gateway'})
    with caplog.at_level(logging.WARNING), pytest.raises(NotAllowed) as caught:
        order.get('1')
    assert 'its scope by customer did not give a value of the field: not a valid int' in caplog.text
    assert 'customer' not in str(caught.value)


def test_two_users_of_one_gateway_do_not_share_an_idempotency_key(orders):
    with request_context(user_id='7'):
        mine = orders.Order.create(note='n', idempotency_key='k')
        assert orders.Order.create(note='n', idempotency_key='k').id == mine.id
    with request_context(user_id='8'):
        other = orders.Order.create(note='n', idempotency_key='k')
    assert (other.id != mine.id, other.customer) == (True, 8)


# --- the handler, over each store ---------------------------------------------------

@pytest.fixture(params=['memory', 'sqlalchemy', 'django'])
def store(request, db, settings):
    settings.USE_TZ = True      # the rows carry their offset, and Django 4.2 defaults to False
    return {'memory': lambda: MemoryStore(PRODUCT, rows()), 'sqlalchemy':
            lambda: sqlalchemy_store(rows()), 'django': lambda: django_store(rows())
            }[request.param]()


def scoped(store, answer, **options):
    return ResourceHandler(PRODUCT, store, actions=CATALOG_ACTIONS['Product'],
                           scope={'status': lambda: answer}, **options)


def query(**parameters):
    from remote_framework.binding.rest import parse_list
    return parse_list(PRODUCT, [(name, [value]) for name, value in parameters.items()])


def test_every_store_applies_it(store):
    handler = scoped(store, 'open')
    first = handler.list(query(ordering='id', limit='2'))

    assert ([r['id'] for r in first.records], first.count) == ([2, 4], 3)
    rest = handler.list(query(ordering='id', limit='2', cursor=first.next_cursor))
    assert [r['id'] for r in rest.records] == [5]
    assert handler.list(query(status='closed')).count == 0
    assert scoped(store, ['open', 'closed']).list(query()).count == 5
    assert scoped(store, ()).list(query()).count == 0
    assert handler.update('2', {'name': 'x'}, partial=True)['name'] == 'x'
    for call in (lambda: handler.get('1'), lambda: handler.delete('1'),
                 lambda: handler.update('1', {'name': 'x'}, partial=True),
                 lambda: handler.act('1', 'sell', {'units': 1})):
        with pytest.raises(NotFound):
            call()
    assert store.get(1)['stock'] == 10


def test_a_body_that_is_wrong_does_not_tell_a_hidden_record_from_none(store):
    handler = scoped(store, 'open')
    for pk in ('1', '99'):
        # A duplicate of its own sku, and a value of the wrong type.
        with pytest.raises(NotFound):
            handler.update(pk, {'sku': 'A-1', 'price': 'x'}, partial=True)


def test_a_whole_update_that_leaves_the_field_out_keeps_it():
    handler = ResourceHandler(Orders.Order.__remote_contract__,
                              MemoryStore(Orders.Order, ORDERS), actions=ACTIONS['Order'],
                              scope={'customer': lambda: [7, 8]})
    assert handler.update('1', {'note': 'z'}) == {'id': 1, 'customer': 7, 'note': 'z'}


def test_it_is_written_only_while_it_is_still_theirs():
    class Taken(MemoryStore):
        """Somebody else gets the record between the check and the write."""
        def check(self, values, pk=None):
            if pk is not None:
                super().update(pk, {'customer': 8})
            return {}

    store = Taken(Orders.Order, ORDERS)
    handler = ResourceHandler(Orders.Order.__remote_contract__, store,
                              actions=ACTIONS['Order'], scope={'customer': lambda: 7})
    with pytest.raises(Conflict):
        handler.update('1', {'note': 'z'}, partial=True)
    assert store.get(1)['note'] == 'a'


def test_hooks_run_only_for_a_record_the_request_sees():
    ran = []

    def seen(*args):
        ran.append(args[0])
        yield args[-1] if len(args) == 2 else None

    handler = ResourceHandler(
        Orders.Order.__remote_contract__, MemoryStore(Orders.Order, ORDERS),
        actions=ACTIONS['Order'], scope={'customer': lambda: 7},
        hooks={'update': seen, 'delete': seen})
    for call in (lambda: handler.update('2', {'note': 'x'}, partial=True),
                 lambda: handler.delete('2')):
        with pytest.raises(NotFound):
            call()
    assert ran == []
    handler.update('1', {'note': 'x'}, partial=True)
    handler.delete('1')
    assert len(ran) == 2


def test_a_create_hook_gets_it_filled_and_may_decide_it():
    seen = []

    def fill(values):
        seen.append(dict(values))
        yield {**values, 'customer': values.get('customer', 70)}

    def receipts(answer):
        return ResourceHandler(Orders.Receipt.__remote_contract__,
                               MemoryStore(Orders.Receipt), hooks={'create': fill},
                               scope={'customer': lambda: answer})
    assert receipts(7).create({'total': 1})['customer'] == 7
    assert receipts(ANY_VALUE).create({'total': 1})['customer'] == 70
    assert seen == [{'total': 1, 'customer': 7}, {'total': 1}]


def test_an_async_rule_on_a_loop_and_refused_without_one():
    async def rule():
        await asyncio.sleep(0)
        return 7

    handler = ResourceHandler(Orders.Order.__remote_contract__,
                              AsyncMemoryStore(Orders.Order, ORDERS),
                              actions=ACTIONS['Order'], scope={'customer': rule})
    assert asyncio.run(handler.aget('1'))['customer'] == 7
    with pytest.raises(NotFound):
        asyncio.run(handler.aget('2'))
    from remote_framework.wsgi import wsgi_app
    with pytest.raises(ConfigurationError, match='the scope of Order by customer'):
        wsgi_app(Orders, {'Order': MemoryStore(Orders.Order),
                          'Receipt': MemoryStore(Orders.Receipt, generate={
                              'customer': lambda: 1})},
                 anonymous=True, actions=ACTIONS, scopes={'Order': {'customer': rule}})


# --- refused when the service starts ------------------------------------------------

@pytest.mark.parametrize('scopes, why', [
    ({'Order': {'custmer': whose}}, "by 'custmer': not a field"),
    ({'Ordr': {'customer': whose}}, 'scopes for Ordr: no resource'),
    ({'Order': {'customer': 7}}, 'a function with no arguments'),
    ({'Order': {'id': whose}}, 'the server assigns that key')])
def test_a_scope_that_would_limit_nothing_does_not_start(scopes, why):
    with pytest.raises(ConfigurationError, match=why):
        fake(Orders, actions=ACTIONS, scopes={'Receipt': {'customer': whose}, **scopes})


def test_a_store_that_cannot_write_on_a_condition_does_not_start():
    class Plain(MemoryStore):
        def update(self, pk, values):
            raise AssertionError

    @service(name='notes', version='v1')
    class Notes:
        class Note(Resource, operations=['get', 'update']):
            id: int = Field(pk=True)
            customer: int

    with pytest.raises(ConfigurationError, match='takes no `expected`'):
        ResourceHandler(Notes.Note.__remote_contract__, Plain(Notes.Note),
                        scope={'customer': whose})


def test_django_serves_it(db, settings, client):
    from django.test import RequestFactory
    from django.urls import resolve

    from remote_framework.server import serve
    from tests.serverapp.models import Categoria

    @service(name='tienda', version='v1')
    class Tienda:
        class Categoria(Resource, operations=['get']):
            id: int = Field(pk=True)
            nombre: str = Field(max_length=50)

    a, b = (Categoria.objects.create(nombre=name) for name in 'ab')
    with pytest.raises(Exception, match='scopes for Categria'):
        serve(Tienda, Categoria=Categoria.objects.all(), scopes={'Categria': {}})
    patterns = tuple(serve(Tienda, Categoria=Categoria.objects.all(),
                           scopes={'Categoria': {'nombre': lambda: 'a'}}))

    def status(pk):
        import types
        urls = types.ModuleType('scoped_urls')
        urls.urlpatterns = list(patterns)
        match = resolve(f'/v1/categorias/{pk}/', urlconf=urls)
        request = RequestFactory().get(f'/v1/categorias/{pk}/')
        return match.func(request, *match.args, **match.kwargs).status_code
    assert (status(a.pk), status(b.pk)) == (200, 404)


def test_an_asgi_app_serves_it():
    from remote_framework.asgi import asgi_app
    from remote_framework.conformance import asgi_call
    stores = {'Order': MemoryStore(Orders.Order, ORDERS), 'Receipt': MemoryStore(
        Orders.Receipt, generate={'customer': lambda: 1})}
    app = asgi_app(Orders, stores, anonymous=True, actions=ACTIONS,
                   scopes={'Order': {'customer': lambda: 7}})

    assert asyncio.run(asgi_call(app)('GET', '/v1/orders/1/', '', {}, b''))[0] == 200
    assert asyncio.run(asgi_call(app)('GET', '/v1/orders/2/', '', {}, b''))[0] == 404
