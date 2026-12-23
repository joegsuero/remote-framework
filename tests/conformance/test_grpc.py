"""gRPC, a row of the conformance suite: the same answers as HTTP.

The client is the generated one, the same code on both sides. The reference
is the contract's fake, reached over the real HTTP backend; against it, the
same contract and rows served by the gRPC door over memory and over a
SQLAlchemy table, reached by the gRPC backend. The test is
exactly this: changing the transport changes no result.

The queries are the public suite's (``remote_framework.conformance``),
written for the generated client; every one has to come back identical, value for value.
"""
import datetime
from decimal import Decimal

import pytest

pytest.importorskip('grpc')

from remote_framework.backends.grpc_backend import GrpcBackend  # noqa: E402
from remote_framework.binding.protobuf import make_lock  # noqa: E402
from remote_framework.client import client  # noqa: E402
from remote_framework.conformance import (  # noqa: E402
    ACTIONS,
    PRODUCT,
    Address,
    Catalog,
    OutOfStock,
    rows,
)
from remote_framework.conformance._catalog import UTC  # noqa: E402
from remote_framework.exceptions import (  # noqa: E402
    InvalidFilter,
    RemoteNotFound,
    RemoteValidationError,
)
from remote_framework.grpc_server import grpc_server  # noqa: E402
from remote_framework.handler import MemoryStore  # noqa: E402
from remote_framework.resilience import NullCircuitBreaker  # noqa: E402
from remote_framework.testing import fake  # noqa: E402
from tests.conformance.test_servers import sqlalchemy_store  # noqa: E402

LOCK = make_lock(Catalog)


def over_grpc(store):
    server = grpc_server(Catalog, {'Product': store}, '127.0.0.1:0', anonymous=True,
                         actions=ACTIONS, lock=LOCK)
    backend = GrpcBackend(Catalog, base_url=f'grpc://127.0.0.1:{server.port}', lock=LOCK,
                          auth_method='none', max_retries=0,
                          circuit_breaker=NullCircuitBreaker())
    return client(Catalog, backend=backend), server


ROWS = {'grpc+memory': lambda: MemoryStore(PRODUCT, rows()),
        'grpc+sqlalchemy': sqlalchemy_store}


@pytest.fixture(params=sorted(ROWS))
def pair(request):
    """``(reference over HTTP, the same over gRPC)``, each on its own rows."""
    with fake(Catalog, seed={'Product': rows()}, actions=ACTIONS) as reference:
        remote, server = over_grpc(ROWS[request.param]())
        yield reference.client(), remote
        remote.backend.close()
        server.stop(0)


def skus(queryset):
    return [item.sku for item in queryset]


READS = {
    'all, across pages': lambda c: skus(c.Product.objects.order_by('id')),
    'a filter': lambda c: skus(c.Product.objects.filter(sku__startswith='B').order_by('id')),
    'in': lambda c: skus(c.Product.objects.filter(id__in=[1, 4, 5]).order_by('id')),
    'in, empty, answered without a request': lambda c: skus(
        c.Product.objects.filter(id__in=[])),
    'a decimal comparison': lambda c: skus(
        c.Product.objects.filter(price__lt=Decimal('0.5')).order_by('price')),
    'a boolean': lambda c: skus(c.Product.objects.filter(active=False).order_by('id')),
    'null': lambda c: skus(c.Product.objects.filter(stock=None)),
    'exclude over a null keeps it': lambda c: skus(
        c.Product.objects.exclude(stock__gt=5).order_by('id')),
    'a date-time': lambda c: skus(c.Product.objects.filter(
        created__gte=datetime.datetime(2024, 1, 4, tzinfo=UTC)).order_by('id')),
    'search': lambda c: skus(c.Product.objects.search('nut').order_by('id')),
    'icontains': lambda c: skus(
        c.Product.objects.filter(name__icontains='nut').order_by('id')),
    'ordering, reversed': lambda c: skus(c.Product.objects.order_by('-price'))[:3],
    'a slice spanning pages': lambda c: skus(c.Product.objects.order_by('id')[1:4]),
    'count': lambda c: c.Product.objects.filter(active=True).count(),
    'an enumeration, in': lambda c: skus(
        c.Product.objects.filter(status__in=['closed']).order_by('id')),
    'whole records, every type': lambda c: [p.as_dict() for p in
                                            c.Product.objects.order_by('id')],
    'get': lambda c: c.Product.get(1).as_dict(),
}


@pytest.mark.parametrize('name', sorted(READS))
def test_grpc_reads_what_http_reads(pair, name):
    http, grpc_ = pair
    assert READS[name](grpc_) == READS[name](http)


def test_grpc_writes_what_http_writes(pair):
    results = []
    for c in pair:
        created = c.Product.create(sku='D-1', name='Bolt', price=Decimal('1.25'),
                                    stock=None, created=datetime.datetime(2024, 5, 1, tzinfo=UTC),
                                    tags=[])
        changed = c.Product.update(created.id, stock=7, tags=['x'])
        # The mask at work: a PATCH naming one field leaves the others -- a
        # list proto3 cannot tell from an empty one, a nullable field it
        # cannot tell from a null -- exactly as they were.
        renamed = c.Product.update(created.id, name='Bolt largo')
        emptied = c.Product.update(created.id, tags=[], stock=None)
        c.Product.delete(1)
        results.append((created.as_dict(), changed.as_dict(), renamed.as_dict(),
                        emptied.as_dict(), skus(c.Product.objects.order_by('id'))))
    assert results[0][2]['stock'] == 7 and results[0][2]['tags'] == ['x']
    assert results[0] == results[1]


def test_a_message_travels_the_same_on_both(pair):
    # A nested protobuf message on one side, a JSON object on the
    # other, the same Address instance out of both.
    answers = []
    for c in pair:
        created = c.Product.create(sku='M-1', name='Staple', price=Decimal('0.2'),
                                    created=datetime.datetime(2024, 5, 1, tzinfo=UTC),
                                    address=Address(street='Sol 2'))
        answers.append((created.address, c.Product.get(created.id).address,
                        c.Product.get(1).address, c.Product.get(2).address))
    assert answers[0] == answers[1]
    assert answers[0][:3] == (Address(street='Sol 2'), Address(street='Sol 2'),
                              Address(street='1 Main St', zip='28001'))
    assert answers[0][3] is None


def test_an_action_answers_a_message_the_same_on_both(pair):
    answers = [(c.Product.destination(1), c.Product.destination(2)) for c in pair]
    assert answers[0] == answers[1] == (Address(street='1 Main St', zip='28001'),
                                        Address(street='Store pickup'))


def test_an_action_on_the_collection_runs_the_same_on_both(pair):
    # No record, no key in the request, the same answer from both doors.
    from remote_framework.conformance import Tally
    answers = []
    for c in pair:
        with pytest.raises(RemoteValidationError) as caught:   # fewer than min_items
            c.Product.tally(skus=[])
        answers.append((c.Product.tally(skus=['A-1', 'X']),
                        'skus' in caught.value.error_dict))
    assert answers[0] == answers[1] == (Tally(lines=2), True)


def test_a_member_with_a_comma_is_one_member_on_both(pair):
    # A repeated field over gRPC, repeated parameters over HTTP.
    found = []
    for c in pair:
        c.Product.create(sku='G,1', name='Staple', price=Decimal('0.2'), stock=None,
                          created=datetime.datetime(2024, 5, 1, tzinfo=UTC), tags=[])
        found.append((skus(c.Product.objects.filter(sku__in=['G,1', 'A-1']).order_by('sku')),
                      skus(c.Product.objects.filter(sku__in=['G,1']))))
    assert found[0] == found[1] == (['A-1', 'G,1'], ['G,1'])


def test_a_lone_member_from_any_grpc_client_is_not_split():
    # Our client repeats a lone member; another gRPC client sends it once,
    # and the door must still not read 'G,1' as two members.
    from remote_framework.binding.protobuf import binding
    from remote_framework.grpc_server import _query
    b = binding(Catalog, LOCK)
    message = b.message('ListProductRequest')(sku__in=['G,1'])
    assert dict(_query(PRODUCT, message, b))['sku__in'] == ['G,1', 'G,1']


def test_grpc_refuses_what_http_refuses(pair):
    for c in pair:
        with pytest.raises(InvalidFilter):           # before the request, both
            list(c.Product.objects.filter(name='Nail'))
        with pytest.raises(RemoteValidationError) as caught:   # by the server
            list(c.Product.objects.filter(status='lost'))
        assert 'status' in caught.value.error_dict
        with pytest.raises(RemoteValidationError) as caught:
            c.Product.create(sku='X', name='no price',
                              created=datetime.datetime(2024, 5, 1, tzinfo=UTC))
        assert 'price' in caught.value.error_dict
        with pytest.raises(RemoteNotFound):
            c.Product.get(999)
        # A bound: refused before the request by the client, and
        # by the server when something past the client sends it anyway.
        bounded = {'sku': 'X', 'name': 'negativo', 'price': Decimal('1'), 'stock': -1,
                   'created': datetime.datetime(2024, 5, 1, tzinfo=UTC)}
        with pytest.raises(RemoteValidationError) as caught:
            c.Product.create(**bounded)
        assert caught.value.status_code is None
        with pytest.raises(RemoteValidationError) as caught:
            c.Product._backend.create(c.Product._model, bounded)
        assert 'less than its minimum of 0' in caught.value.error_dict['stock'][0]


def test_grpc_pages_by_cursor_as_http_does(pair):
    # The record the first page ended before is gone when the second is asked
    # for: by offset, the third record would be skipped.
    for c in pair:
        reading = c.Product.objects.order_by('id').iterator()
        first = [next(reading).sku, next(reading).sku]
        c.Product.delete(1)
        assert first + skus(reading) == ['A-1', 'A-2', 'B-1', 'B-2', 'C-1']
        assert c.Product.objects.count() == 4
        assert len(c.Product.objects.order_by('-stock')) == 4


def test_grpc_awaits_a_page_at_a_time(pair):
    import asyncio
    _, grpc_ = pair

    async def scenario():
        reading = grpc_.Product.objects.order_by('id').aiterator(chunk_size=1)
        first = (await anext(reading)).sku
        await grpc_.Product.adelete(1)
        return [first] + [p.sku async for p in reading]

    assert asyncio.run(scenario()) == ['A-1', 'A-2', 'B-1', 'B-2', 'C-1']


def test_a_grpc_service_that_pages_by_offset_is_read_whole():
    class ByOffset(MemoryStore):
        pages_by_cursor = False

    remote, server = over_grpc(ByOffset(PRODUCT, rows()))
    try:
        assert len(remote.Product.objects.all()) == 5
        assert remote.Product.objects.count() == 5
        # A total of nothing is 0, and not the "no count" of a page past a cursor.
        assert remote.Product.objects.filter(sku='none').count() == 0
    finally:
        remote.backend.close()
        server.stop(0)


def test_a_total_of_nothing_that_protobuf_left_out_is_still_nothing(pair):
    # A server in another language may leave a 0 unset; past a cursor, unset
    # is "not counted".
    from remote_framework.binding.rest import Paging
    backend = pair[1].Product._backend
    empty = backend.protobuf.message('ProductPage')()
    paging = Paging(limit=0)
    backend._page_answer(PRODUCT, paging, empty)

    assert (paging.total, paging.done) == (0, True)


def test_grpc_runs_an_action_as_http_does(pair):
    answers = []
    for c in pair:
        after = c.Product.close(2, reason='broken')
        with pytest.raises(RemoteValidationError) as caught:     # it refuses
            c.Product.close(2, reason='again')
        answers.append((after.status, caught.value.error_dict))
    assert answers[0] == answers[1] == ('closed', {'status': ['is already closed']})


def test_grpc_answers_a_business_error_as_http_does(pair):
    # One gRPC code covers several statuses, so the status, the code and the
    # values travel in the trailing metadata; the caller cannot tell the door.
    import asyncio
    _, grpc_ = pair
    answers = []
    for c in pair:
        with pytest.raises(OutOfStock) as caught:
            c.Product.sell(4, units=5)
        answers.append((caught.value.message, caught.value.as_dict(), caught.value.code,
                        caught.value.status_code))
    assert answers[0] == answers[1] == (
        'only 3 left', {'available': 3, 'price': Decimal('0.75')}, 'out_of_stock', 409)
    with pytest.raises(OutOfStock):
        asyncio.run(grpc_.Product.asell(4, units=5))


def test_a_grpc_client_of_another_kind_is_told_not_to_retry_a_business_error():
    # ABORTED, which a 409 is otherwise, tells a gRPC client to try again.
    import grpc

    from remote_framework.grpc_server import _business_code
    assert {status: _business_code(status) for status in (402, 403, 404, 409, 410, 422)} == {
        402: grpc.StatusCode.FAILED_PRECONDITION, 403: grpc.StatusCode.PERMISSION_DENIED,
        404: grpc.StatusCode.NOT_FOUND, 409: grpc.StatusCode.FAILED_PRECONDITION,
        410: grpc.StatusCode.NOT_FOUND, 422: grpc.StatusCode.FAILED_PRECONDITION}


@pytest.mark.parametrize('sent', [None, 'not json', '[]', '{"code": "x"}',
                                  '{"status": 200, "code": "x"}', '{"status": "409"}'])
def test_metadata_that_is_no_business_error_is_read_as_none(sent):
    from remote_framework.backends.grpc_backend import _business_answer
    assert _business_answer(sent, 'why') is None


def test_grpc_awaits_what_http_awaits(pair):
    import asyncio
    pytest.importorskip('httpcore')
    _, grpc_ = pair

    async def scenario():
        found = [p.sku async for p in grpc_.Product.objects.filter(active=True)
                 .order_by('id')]
        return (found, await grpc_.Product.objects.acount(),
                (await grpc_.Product.aget(5)).name,
                (await grpc_.Product.aclose(4, reason='x')).status,
                (await grpc_.Product.aupdate(4, stock=9)).stock,
                (await grpc_.aping())['status'])

    assert asyncio.run(scenario()) == (['A-1', 'B-1', 'B-2'], 5, 'Nail', 'closed', 9, 'ok')


# --- a RemoteModel declared from the contract -----------------------------------

from remote_framework.django import RemoteModel  # noqa: E402


class Declarado(RemoteModel, contract=Catalog.Product):
    """Its transport is its service's: gRPC when REMOTE_SERVICES says so."""

    class Meta:
        app_label = 'tests'


@pytest.fixture(params=sorted(ROWS))
def declared_over_grpc(request, settings):
    store = ROWS[request.param]()
    server = grpc_server(Catalog, {'Product': store}, '127.0.0.1:0', anonymous=True,
                         actions=ACTIONS, lock=LOCK)
    settings.REMOTE_SERVICES = {'catalog': {
        'url': f'grpc://127.0.0.1:{server.port}', 'protobuf_lock': LOCK,
        'auth_method': 'none', 'max_retries': 0}}
    Declarado.objects.reset_backend()
    yield
    Declarado.objects.reset_backend()
    server.stop(0)


def test_a_django_model_creates_and_finds_in_bulk_over_grpc(declared_over_grpc):
    created = Declarado.objects.bulk_create([
        Declarado(sku=sku, name='Staple', price=Decimal('0.2'),
                  created=datetime.datetime(2024, 5, 1, tzinfo=UTC)) for sku in ('M-1', 'M-2')])

    assert [(p.id, p.sku) for p in created] == [(6, 'M-1'), (7, 'M-2')]
    assert {key: p.sku for key, p in Declarado.objects.in_bulk([1, 7, 99]).items()} == {
        1: 'A-1', 7: 'M-2'}


def read_and_act():
    one = Declarado.objects.get(pk=1)
    created = Declarado.objects.create(
        sku='M-1', name='Staple', price=Decimal('0.2'),
        created=datetime.datetime(2024, 5, 1, tzinfo=UTC), address=Address(street='Sol 2'))
    closed = Declarado.objects.get(pk=2)
    closed.close(reason='broken')
    return (one.sku, one.price, one.address, one.destination(),
            [r.sku for r in Declarado.objects.filter(sku__in=['B-2', 'A-1']).order_by('sku')],
            created.address, closed.status, Declarado.objects.get(pk=2).status)


def test_a_model_from_the_contract_answers_the_same_over_grpc(declared_over_grpc):
    from remote_framework.backends.grpc_backend import GrpcBackend as Chosen
    assert type(Declarado.objects.get_backend()) is Chosen
    over_grpc_answers = read_and_act()
    with fake(Catalog, seed={'Product': rows()}, actions=ACTIONS):   # attaches it
        over_http_answers = read_and_act()

    assert over_grpc_answers == over_http_answers
    assert over_grpc_answers[:2] == ('A-1', Decimal('9.99'))
    assert over_grpc_answers[4:] == (['A-1', 'B-2'], {'street': 'Sol 2', 'zip': None},
                                     'closed', 'closed')


def test_an_update_on_a_condition_holds_over_grpc_as_over_http(pair):
    from remote_framework.exceptions import RemoteConflict, RemoteValidationError
    from remote_framework.wire import UNCHANGED_HEADER
    said = []
    for remote in pair:
        assert remote.Product.update(1, stock=9, if_unchanged={'stock': 10}).stock == 9
        with pytest.raises(RemoteConflict) as caught:
            remote.Product.update(1, stock=9, if_unchanged={'stock': 10})
        said.append(caught.value.message.split(' - ')[-1])
        assert remote.Product.get(1).stock == 9
    assert 'stock changed since it was read' in said[0] and 'stock changed' in said[1]

    # What is not an update refuses it, over the wire too.
    grpc_backend = pair[1].backend
    message = grpc_backend.protobuf.to_message('DeleteProductRequest', {'pk': 1})
    with pytest.raises(RemoteValidationError, match=UNCHANGED_HEADER):
        grpc_backend._call(PRODUCT, 'delete', message, 'DELETE', if_unchanged='{"stock": 9}')


def test_it_holds_for_the_asynchronous_client(pair):
    import asyncio

    from remote_framework import client
    from remote_framework.exceptions import RemoteConflict

    async def scenario():
        remote = client(Catalog, backend=pair[1].backend)
        await remote.Product.aupdate(1, stock=9, if_unchanged={'stock': 10})
        with pytest.raises(RemoteConflict):
            await remote.Product.aupdate(1, stock=9, if_unchanged={'stock': 10})
    asyncio.run(scenario())
