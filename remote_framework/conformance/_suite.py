"""The exam: one client, one contract, the same questions for every implementation.

Four classes to inherit from. :class:`StoreConformance` certifies a
:class:`~remote_framework.handler.Store`, :class:`AsyncStoreConformance` one
whose methods are coroutines; :class:`AdapterConformance` an app
of a web framework that serves a contract; :class:`Conformance` is the
battery itself, for anything else that answers the client -- another
transport, a server built some other way. Each test is a method, so a subclass
named ``Test...`` is collected by pytest with the whole battery in it, and a
method overridden in the subclass replaces that one test.

Every expected answer is written out here rather than computed by a
reference implementation: an exam that asks the reference what the answer is
passes whatever the reference gets wrong.
"""

from __future__ import annotations

import asyncio
import datetime
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import replace
from decimal import Decimal
from typing import Any, ClassVar, Literal

import pytest

from ..contract import contract_of
from ..exceptions import (
    InvalidFilter,
    RemoteAPIError,
    RemoteConflict,
    RemoteNotFound,
    RemoteValidationError,
)
from ..handler import Conflict, InvalidInput, MemoryStore, ResourceHandler, Store, Write
from ._catalog import (
    ACTIONS,
    PRODUCT,
    UTC,
    Address,
    Catalog,
    OutOfStock,
    Tally,
    destination,
    rows,
    sell,
    tally,
)
from ._wire import (
    HOST,
    AsyncInProcessTransport,
    InProcessTransport,
    asgi_call,
    blocking,
    threaded,
    wsgi_call,
)

#: The resource's collection, below the client's base URL.
COLLECTION = f'{Catalog.__remote_contract__.version}/products/'  # type: ignore[attr-defined]


def skus(records: Any) -> list[str]:
    return [record.sku for record in records]


#: Every read the client can make, and the one answer every implementation
#: gives. Each query takes a manager -- ``client.Product.objects`` -- so the
#: same table serves any client with that queryset API.
READS: dict[str, tuple[Callable[[Any], Any], Any]] = {
    'all, across pages': (lambda o: skus(o.order_by('id')),
                          ['A-1', 'A-2', 'B-1', 'B-2', 'C-1']),
    'a filter': (lambda o: skus(o.filter(sku__startswith='B').order_by('id')),
                 ['B-1', 'B-2']),
    'in': (lambda o: skus(o.filter(id__in=[1, 4, 5]).order_by('id')),
           ['A-1', 'B-2', 'C-1']),
    'a decimal comparison': (lambda o: skus(o.filter(price__lt=Decimal('0.5'))
                                            .order_by('price')), ['C-1', 'B-1']),
    'a boolean': (lambda o: skus(o.filter(active=False).order_by('id')), ['A-2', 'C-1']),
    'null': (lambda o: skus(o.filter(stock=None)), ['A-2']),
    'exclude over a null keeps it, as the ORM does': (
        lambda o: skus(o.exclude(stock__gt=5).order_by('id')), ['A-2', 'B-1', 'B-2']),
    'a date-time': (lambda o: skus(o.filter(
        created__gte=datetime.datetime(2024, 1, 4, tzinfo=UTC)).order_by('id')),
        ['B-2', 'C-1']),
    'a date-time in another zone is the same instant': (lambda o: skus(o.filter(
        created__gte=datetime.datetime(2024, 1, 4, 6,
                                    tzinfo=datetime.timezone(datetime.timedelta(hours=-4))))
        .order_by('id')), ['B-2', 'C-1']),
    'icontains': (lambda o: skus(o.filter(name__icontains='nut').order_by('id')),
                  ['A-2', 'B-2']),
    'ordering, reversed': (lambda o: skus(o.order_by('-price'))[:3], ['A-1', 'B-2', 'A-2']),
    'a slice spanning pages': (lambda o: skus(o.order_by('id')[1:4]),
                               ['A-2', 'B-1', 'B-2']),
    'count': (lambda o: o.filter(active=True).count(), 3),
    'get': (lambda o: o.get(sku='C-1').name, 'Nail'),
    'an enumeration': (lambda o: skus(o.filter(status='closed').order_by('id')),
                       ['A-1', 'B-1']),
    'an enumeration, in': (lambda o: skus(o.filter(status__in=['closed']).order_by('id')),
                           ['A-1', 'B-1']),
    'a list comes back whole': (lambda o: o.get(sku='A-1').tags, ['steel', 'm8']),
}


def _expected_records() -> list[dict[str, Any]]:
    """The rows as the generated client gives them back: a message as its class."""
    return [{**row, 'address': None if row['address'] is None else Address(**row['address'])}
            for row in rows()]


class Conformance:
    """The battery. Implement :meth:`connect`; every test then runs against it.

    Each test starts from :func:`~remote_framework.conformance.rows` and may
    change them, so :meth:`connect` serves a fresh copy each time.
    """

    def connect(self, rows: list[dict[str, Any]]) -> Any:
        """The generated client of :class:`Catalog`, reaching what is under test,
        which holds ``rows`` and serves :data:`ACTIONS`."""
        raise NotImplementedError(f'{type(self).__name__} has to say how the client '
                                  'reaches what it certifies: define connect(rows)')

    def connect_async(self, rows: list[dict[str, Any]]) -> Any:
        """The same client over the asynchronous backend, or ``None`` to skip
        the asynchronous test."""
        return None

    #: Whether what is under test pages by cursor. ``False`` for a store that
    #: leaves ``Store.pages_by_cursor`` unset: it is asked for its pages by
    #: offset, and a record deleted meanwhile does make another be skipped.
    pages_by_cursor: ClassVar[bool] = True

    #: Whether what is under test writes many records together. ``False`` for a
    #: store without ``Store.write_many``: a contract with ``batch=`` cannot be
    #: served from it, and the catalog is served to it without.
    writes_together: ClassVar[bool] = True

    @property
    def service(self) -> Any:
        """The catalog as what is under test serves it."""
        if self.writes_together:
            return Catalog
        spec = contract_of(Catalog)
        return replace(spec, resources=[replace(PRODUCT, batch=None, actions=[
            replace(act, batch=None) for act in PRODUCT.actions])])

    def disconnect(self, client: Any) -> None:
        """Releases what :meth:`connect` opened. Nothing, by default."""

    @pytest.fixture
    def remote(self) -> Iterator[Any]:
        client = self.connect(rows())
        try:
            yield client
        finally:
            self.disconnect(client)

    # --- reading --------------------------------------------------------------

    @pytest.mark.parametrize('name', sorted(READS))
    def test_it_reads_as_every_implementation_reads(self, remote: Any, name: str) -> None:
        query, expected = READS[name]

        assert query(remote.Product.objects) == expected

    def test_it_answers_whole_records_with_every_type(self, remote: Any) -> None:
        assert [p.as_dict() for p in remote.Product.objects.order_by('id')] == \
            _expected_records()
        assert remote.Product.get(1).as_dict() == _expected_records()[0]

    def test_it_searches(self, remote: Any) -> None:
        assert skus(remote.Product.objects.search('nut').order_by('id')) == ['A-2', 'B-2']

    def test_a_record_deleted_between_two_pages_makes_no_other_be_skipped(
            self, remote: Any) -> None:
        if not self.pages_by_cursor:
            pytest.skip(f'{type(self).__name__} pages by offset')
        reading = remote.Product.objects.order_by('-price').iterator()
        first = [next(reading).sku, next(reading).sku]      # one page, whole
        remote.Product.delete(1)

        assert first + skus(reading) == ['A-1', 'B-2', 'A-2', 'B-1', 'C-1']

    @pytest.mark.parametrize('ordering', ['stock', '-stock'])
    def test_pages_ordered_by_a_field_with_nulls_hold_every_record_once(
            self, remote: Any, ordering: str) -> None:
        found = [(p.stock, p.sku) for p in remote.Product.objects.order_by(ordering)]
        stocks = [stock for stock, _ in found if stock is not None]

        # Where the null goes is each database's; that it is read once is not.
        assert sorted(sku for _, sku in found) == ['A-1', 'A-2', 'B-1', 'B-2', 'C-1']
        assert stocks == sorted(stocks, reverse=ordering.startswith('-'))

    def test_an_empty_in_matches_nothing(self, remote: Any) -> None:
        assert skus(remote.Product.objects.filter(id__in=[])) == []

    def test_it_reads_a_repeated_in_member_by_member(self, remote: Any) -> None:
        # A member with a comma in it travels whole, and is one member.
        remote.Product.create(sku='G,1', name='Staple', price=Decimal('0.2'),
                               created=datetime.datetime(2024, 5, 1, tzinfo=UTC))

        assert skus(remote.Product.objects.filter(sku__in=['G,1', 'A-1']).order_by('sku')
                    ) == ['A-1', 'G,1']
        assert skus(remote.Product.objects.filter(sku__in=['G,1'])) == ['G,1']

    # --- writing --------------------------------------------------------------

    def test_it_writes_as_every_implementation_writes(self, remote: Any) -> None:
        created = remote.Product.create(sku='D-1', name='Bolt', price=Decimal('1.25'),
                                         stock=None,
                                         created=datetime.datetime(2024, 5, 1, tzinfo=UTC))
        assert created.id == 6

        assert remote.Product.update(created.id, stock=7).stock == 7
        assert remote.Product.objects.get(sku='D-1').stock == 7

        remote.Product.delete(1)
        assert skus(remote.Product.objects.order_by('id')) == [
            'A-2', 'B-1', 'B-2', 'C-1', 'D-1']
        with pytest.raises(RemoteNotFound):
            remote.Product.get(1)

    def test_an_update_leaves_the_fields_it_does_not_name(self, remote: Any) -> None:
        remote.Product.update(1, tags=['x'])
        remote.Product.update(1, name='Long screw')
        after = remote.Product.get(1)

        assert (after.name, after.tags, after.stock, after.address) == (
            'Long screw', ['x'], 10, Address(street='1 Main St', zip='28001'))
        assert remote.Product.update(1, tags=[], stock=None).as_dict()['tags'] == []
        assert remote.Product.get(1).stock is None

    def test_an_update_decided_on_what_changed_since_writes_nothing(self, remote: Any) -> None:
        read = remote.Product.get(1)
        remote.Product.update(1, stock=9)

        with pytest.raises(RemoteConflict, match='stock changed since it was read'):
            remote.Product.update(1, name='x', if_unchanged={
                'stock': read.stock, 'price': read.price})
        assert remote.Product.get(1).name == 'Screw'

        read = remote.Product.get(1)
        after = remote.Product.update(1, stock=8, if_unchanged={
            name: getattr(read, name)
            for name in ('id', 'stock', 'price', 'active', 'created', 'status')})
        assert after.stock == 8
        assert remote.Product.update(2, stock=1, if_unchanged={'stock': None}).stock == 1

    def test_an_update_of_only_what_the_server_sets_answers_the_record_as_it_is(
            self, remote: Any) -> None:
        # A read-only field is ignored in a write, so an update can have nothing
        # left to write: `UPDATE ... SET WHERE` is no SQL, and was a 500.
        for asked in ({'id': 1}, {}):
            assert remote.Product.update(1, **asked).name == 'Screw'
            assert remote.Product.update(1, **asked, if_unchanged={'stock': 10}).stock == 10
            with pytest.raises(RemoteConflict):
                remote.Product.update(1, **asked, if_unchanged={'stock': 9})
            with pytest.raises(RemoteNotFound):
                remote.Product.update(99, **asked)

    def test_it_stores_a_list_and_fills_the_defaults(self, remote: Any) -> None:
        created = remote.Product.create(sku='E-1', name='Staple', price=Decimal('0.01'),
                                         stock=1, tags=['inox', 'caja'],
                                         created=datetime.datetime(2024, 5, 2, tzinfo=UTC))
        fetched = remote.Product.objects.get(sku='E-1')

        assert fetched.tags == ['inox', 'caja']
        assert (created.status, fetched.status) == ('open', 'open')
        assert (created.active, fetched.active) == (True, True)

    def test_it_answers_a_repeated_write_once(self, remote: Any) -> None:
        # A retry under the same Idempotency-Key gets the first
        # answer, and the record is created once.
        values = {'sku': 'G-1', 'name': 'Staple', 'price': Decimal('0.20'), 'stock': 1,
                  'created': datetime.datetime(2024, 5, 2, tzinfo=UTC)}
        first = remote.Product.create(idempotency_key='created-g-1', **values)
        again = remote.Product.create(idempotency_key='created-g-1', **values)

        assert first.as_dict() == again.as_dict()
        assert skus(remote.Product.objects.filter(sku__startswith='G')) == ['G-1']

    # --- writing many ---------------------------------------------------------

    def _many(self, remote: Any) -> Any:
        if not self.writes_together:
            pytest.skip(f'{type(self).__name__} writes one record at a time')
        return remote.Product.objects

    def test_it_creates_many_in_their_order(self, remote: Any) -> None:
        # Six, and four to a request: two requests.
        created = self._many(remote).bulk_create([
            {'sku': f'H-{n}', 'name': 'Pin', 'price': Decimal(n), 'stock': None,
             'created': datetime.datetime(2024, 5, 1, tzinfo=UTC), 'tags': [str(n)]}
            for n in range(6)])

        assert [(p.id, p.sku, p.price, p.tags) for p in created] == [
            (6 + n, f'H-{n}', Decimal(n), [str(n)]) for n in range(6)]
        assert remote.Product.objects.count() == 11

    def test_it_creates_none_when_one_is_refused(self, remote: Any) -> None:
        objects = self._many(remote)
        good = {'sku': 'H-1', 'name': 'Pin', 'price': '1', 'created': '2024-05-01T00:00:00Z'}
        with pytest.raises(RemoteValidationError) as caught:
            # Past the client's own check, which would not send it.
            objects._backend.batch(objects.model, 'create', [
                good, {**good, 'stock': -1}])

        assert list(caught.value.error_dict) == ['record 1: stock']
        assert remote.Product.objects.count() == 5

    def test_it_changes_and_deletes_many(self, remote: Any) -> None:
        objects = self._many(remote)

        assert objects.filter(active=True).update(stock=7, tags=['x']) == 3
        assert [(p.stock, p.tags) for p in objects.order_by('id')] == [
            (7, ['x']), (None, []), (7, ['x']), (7, ['x']), (100, ['steel'])]
        assert objects.bulk_update([{'id': 1, 'name': 'One'}, {'id': 2, 'name': 'Two'},
                                    {'id': 99, 'name': 'Nobody'}], ['name']) == 2
        assert [p.name for p in objects.filter(id__in=[1, 2]).order_by('id')] == ['One', 'Two']
        assert objects.filter(active=True).delete() == 3
        assert skus(objects.order_by('id')) == ['A-2', 'C-1']

    def test_it_runs_an_action_on_many(self, remote: Any) -> None:
        self._many(remote)

        # The records after it, in the order they were asked for.
        assert [(p.id, p.stock) for p in remote.Product.bulk_sell(
            [{'id': 5, 'units': 1}, {'id': 1, 'units': 2}])] == [(5, 99), (1, 8)]
        with pytest.raises(OutOfStock, match='^record 1: only 3 left$') as caught:
            remote.Product.bulk_sell([{'id': 5, 'units': 1}, {'id': 4, 'units': 9}])
        assert caught.value.available == 3
        with pytest.raises(RemoteNotFound):
            remote.Product.bulk_sell([{'id': 5, 'units': 1}, {'id': 99, 'units': 1}])
        assert remote.Product.get(5).stock == 99
        # What one that answers a message says of each.
        assert remote.Product.bulk_destination([{'id': 2}, {'id': 1}]) == [
            remote.Product.destination(2), remote.Product.destination(1)]

    # --- messages -------------------------------------------------------------

    def test_it_stores_and_answers_a_message(self, remote: Any) -> None:
        # Whole, with the defaults of its own fields filled.
        created = remote.Product.create(sku='M-1', name='Staple', price=Decimal('1'),
                                         created=datetime.datetime(2024, 5, 2, tzinfo=UTC),
                                         address=Address(street='Sol 2'))

        assert created.address == Address(street='Sol 2', zip=None)
        assert remote.Product.objects.get(sku='M-1').address == Address(street='Sol 2')
        assert remote.Product.get(1).address == Address(street='1 Main St', zip='28001')
        assert remote.Product.get(2).address is None

    def test_it_judges_a_message_field_by_field(self, remote: Any) -> None:
        # Past the client's own check, as another client would send it.
        with pytest.raises(RemoteValidationError) as caught:
            remote.backend.request('POST', COLLECTION, json={
                'sku': 'M-2', 'name': 'Staple', 'price': '1',
                'created': '2024-05-02T00:00:00Z', 'address': {'street': '', 'zip': '5'}})

        problem = caught.value.error_dict['address'][0]
        assert 'street: shorter than its min_length of 1' in problem
        assert 'zip: not a match for its pattern' in problem

    # --- actions --------------------------------------------------------------

    def test_it_runs_an_action(self, remote: Any) -> None:
        after = remote.Product.close(2, reason='broken')

        assert after.status == 'closed'
        assert remote.Product.get(2).status == 'closed'

    def test_it_answers_a_refusal_of_the_implementation(self, remote: Any) -> None:
        with pytest.raises(RemoteValidationError) as caught:
            remote.Product.close(1, reason='again')

        assert caught.value.status_code == 400
        assert caught.value.error_dict == {'status': ['is already closed']}

    def test_it_answers_a_business_error_as_its_class(self, remote: Any) -> None:
        with pytest.raises(OutOfStock) as caught:
            remote.Product.sell(4, units=5)

        assert (caught.value.available, caught.value.price) == (3, Decimal('0.75'))
        assert caught.value.message == 'only 3 left'
        assert (caught.value.code, caught.value.status_code) == ('out_of_stock', 409)
        # Refused is refused: nothing was sold, and what fits still sells.
        assert remote.Product.sell(4, units=3).stock == 0

    def test_it_refuses_an_action_missing_a_parameter(self, remote: Any) -> None:
        with pytest.raises(RemoteAPIError) as caught:
            remote.backend.request('POST', f'{COLLECTION}2/close/', json={})

        assert caught.value.status_code == 400

    def test_it_answers_an_action_with_a_message(self, remote: Any) -> None:
        assert remote.Product.destination(1) == Address(street='1 Main St', zip='28001')
        assert remote.Product.destination(2) == Address(street='Store pickup')

    def test_it_runs_an_action_on_the_collection(self, remote: Any) -> None:
        # No record and no key in the path, only the parameters.
        assert remote.Product.tally(skus=['A-1', 'B-2', 'Z-9']) == Tally(lines=3)
        assert remote.backend.request('POST', f'{COLLECTION}tally/',
                                      json={'skus': ['A-1']}) == {'lines': 1}

    def test_it_judges_an_action_on_the_collection_by_its_contract(self, remote: Any) -> None:
        with pytest.raises(RemoteValidationError) as caught:     # the client, before sending
            remote.Product.tally(skus=[])
        assert 'skus' in caught.value.error_dict
        with pytest.raises(RemoteValidationError) as sent:       # and the server, sent anyway
            remote.backend.request('POST', f'{COLLECTION}tally/', json={'skus': []})
        assert sent.value.status_code == 400
        assert 'skus' in sent.value.error_dict
        # Any other method on that path is the record's, with the action's
        # name for a key: there is no record by that name.
        with pytest.raises(RemoteAPIError) as other:
            remote.backend.request('GET', f'{COLLECTION}tally/')
        assert other.value.status_code == 404

    # --- refusing -------------------------------------------------------------

    def test_it_refuses_a_lookup_the_contract_does_not_offer(self, remote: Any) -> None:
        with pytest.raises(InvalidFilter):          # the client, before the request
            list(remote.Product.objects.filter(name='Nail'))
        with pytest.raises(RemoteAPIError) as caught:   # and the server, sent anyway
            remote.backend.request('GET', COLLECTION, params={'name': 'Nail'})

        assert caught.value.status_code == 400

    def test_it_refuses_a_value_outside_the_enumeration(self, remote: Any) -> None:
        with pytest.raises(RemoteValidationError) as caught:
            list(remote.Product.objects.filter(status='lost'))

        assert caught.value.status_code == 400
        assert 'status' in caught.value.error_dict

    def test_it_refuses_a_value_outside_its_bounds(self, remote: Any) -> None:
        # The bound is the contract's, so no server needs telling.
        with pytest.raises(RemoteValidationError) as caught:
            remote.backend.request('POST', COLLECTION, json={
                'sku': 'F-1', 'name': 'Staple', 'price': '1', 'stock': -1,
                'created': '2024-05-02T00:00:00Z'})

        assert caught.value.status_code == 400
        assert 'less than its minimum of 0' in caught.value.error_dict['stock'][0]
        # A filter is a question, not a write: below the bound it matches nothing.
        assert skus(remote.Product.objects.filter(stock__gt=-5).order_by('id')) == [
            'A-1', 'B-1', 'B-2', 'C-1']

    def test_it_refuses_a_record_missing_a_required_field(self, remote: Any) -> None:
        with pytest.raises(RemoteValidationError) as caught:
            remote.backend.request('POST', COLLECTION, json={
                'sku': 'X', 'name': 'no price', 'created': '2024-05-02T00:00:00Z'})

        assert caught.value.status_code == 400
        assert 'price' in caught.value.error_dict

    def test_it_refuses_a_name_the_contract_does_not_have(self, remote: Any) -> None:
        # Ignored, the caller would take the record answered for one that holds
        # the value: a typo, or a client newer than the service.
        record = {'sku': 'F-1', 'name': 'Staple', 'price': '1',
                  'created': '2024-05-02T00:00:00Z'}
        for method, path, body, field in (
                ('POST', '', {**record, 'colour': 'red'}, 'colour'),
                ('PATCH', '4/', {'colour': None}, 'colour'),
                ('PATCH', '4/', {'address': {'street': 'Sol 1', 'floor': 3}}, 'address'),
                ('POST', '4/close/', {'reason': 'x', 'colour': 'red'}, 'colour')):
            with pytest.raises(RemoteValidationError) as caught:
                remote.backend.request(method, COLLECTION + path, json=body)
            assert caught.value.status_code == 400
            assert list(caught.value.error_dict) == [field]
        assert remote.Product.objects.count() == 5
        assert remote.Product.get(4).status == 'open'
        # One the server sets is not unknown: sent back, it is left as it was.
        remote.backend.request('PATCH', COLLECTION + '4/', json={'id': 9, 'stock': 1})
        assert remote.Product.get(4).stock == 1

    def test_it_answers_404_for_a_record_it_does_not_have(self, remote: Any) -> None:
        with pytest.raises(RemoteNotFound):
            remote.Product.get(999)
        with pytest.raises(RemoteNotFound):
            remote.Product.update(999, stock=1)
        with pytest.raises(RemoteNotFound):
            remote.Product.delete(999)

    # --- awaiting -------------------------------------------------------------

    def test_it_answers_the_asynchronous_client_alike(self) -> None:
        client = self.connect_async(rows())
        if client is None:
            pytest.skip(f'{type(self).__name__} serves no asynchronous client')

        async def scenario() -> tuple[Any, ...]:
            found = [p.sku async for p in client.Product.objects.filter(active=True)
                     .order_by('id')]
            return (found, await client.Product.objects.acount(),
                    (await client.Product.aget(5)).name,
                    (await client.Product.aclose(4, reason='x')).status,
                    (await client.Product.aupdate(4, stock=9)).stock)

        try:
            assert asyncio.run(scenario()) == (['A-1', 'B-1', 'B-2'], 5, 'Nail',
                                               'closed', 9)
        finally:
            self.disconnect(client)


def _backend(transport: Any, base_url: str, asynchronous: bool = False) -> Any:
    """The client's real backend, with only the transport replaced."""
    from ..resilience import NullCircuitBreaker
    from ..testing import _ApproveEverything
    if asynchronous:
        try:
            from ..backends.async_http import AsyncHttpBackend
        except ImportError:     # the [async] extra
            return None
        backend: Any = AsyncHttpBackend(base_url=base_url, auth_method='none', max_retries=0,
                                        circuit_breaker=NullCircuitBreaker())
        backend._url_validator = _ApproveEverything()
        backend.async_transport = AsyncInProcessTransport(transport, backend.session.headers)
        return backend
    from ..backends.http import HttpBackend
    backend = HttpBackend(base_url=base_url, auth_method='none', max_retries=0,
                          circuit_breaker=NullCircuitBreaker())
    # No socket, so no destination to approve.
    backend._url_validator = _ApproveEverything()
    backend.transport = InProcessTransport(transport, backend.session.headers)
    return backend


def _client(backend: Any) -> Any:
    from ..client import client
    return None if backend is None else client(Catalog, backend=backend)


class AdapterConformance(Conformance):
    """Certifies a web framework's app serving a contract.

    Implement :meth:`make_app`, and say what it is::

        class TestLitestar(AdapterConformance):
            interface = 'asgi'

            def make_app(self, service, stores, actions):
                return Litestar([contract_routes(service, stores, actions=actions,
                                                 anonymous=True)])

    The client reaches the app in this process, as the server named by
    :attr:`interface` would call it. The store is a
    :class:`~remote_framework.handler.MemoryStore`; override
    :meth:`make_store` to run the same exam over another.
    """

    #: How a server calls the app: ``'asgi'`` (uvicorn, hypercorn) or ``'wsgi'``
    #: (gunicorn, mod_wsgi).
    interface: ClassVar[Literal['asgi', 'wsgi']] = 'asgi'
    #: Where the server mounts the app: the ASGI ``root_path``, the WSGI
    #: ``SCRIPT_NAME``. The app sees the path below it.
    mount: ClassVar[str] = ''
    #: A prefix the app routes itself, in front of the contract's paths: a
    #: FastAPI router's ``prefix``, a Flask blueprint's ``url_prefix``.
    prefix: ClassVar[str] = ''

    def make_app(self, service: Any, stores: Mapping[str, Store],
                 actions: Mapping[str, Mapping[str, Callable[..., Any]]]) -> Any:
        """The app under test, serving ``service`` over ``stores`` (resource
        name -> store) with ``actions``, to anyone: no authentication."""
        raise NotImplementedError(f'{type(self).__name__} has to build the app it '
                                  'certifies: define make_app(service, stores, actions)')

    def make_store(self, resource: Any, rows: list[dict[str, Any]]) -> Store:
        """The store the app serves: ``rows`` in memory, unless overridden."""
        return MemoryStore(resource, rows)

    def calls(self, app: Any) -> tuple[Callable[..., Any], Callable[..., Any] | None]:
        """``(blocking call, awaitable call)`` into ``app``, by :attr:`interface`.

        Override to reach an app no ASGI or WSGI server runs; each call is
        ``(method, path, query, headers, body) -> (status, headers, body)``,
        the path whole, every prefix included. ``None`` in place of the
        awaitable one skips the asynchronous test.
        """
        if self.interface == 'asgi':
            awaitable = asgi_call(app, self.mount)
            return blocking(awaitable), awaitable
        if self.interface == 'wsgi':
            call = wsgi_call(app, self.mount)
            return call, threaded(call)
        raise ValueError(f"interface = {self.interface!r}: 'asgi' or 'wsgi'")

    def _calls(self, rows: list[dict[str, Any]]) -> tuple[Callable[..., Any],
                                                          Callable[..., Any] | None]:
        stores = {'Product': self.make_store(PRODUCT, rows)}
        return self.calls(self.make_app(self.service, stores, ACTIONS))

    @property
    def base_url(self) -> str:
        return f'http://{HOST}{self.mount}{self.prefix}'

    def connect(self, rows: list[dict[str, Any]]) -> Any:
        return _client(_backend(self._calls(rows)[0], self.base_url))

    def connect_async(self, rows: list[dict[str, Any]]) -> Any:
        awaitable = self._calls(rows)[1]
        if awaitable is None:   # calls() said the app has no asynchronous way in
            return None
        return _client(_backend(awaitable, self.base_url, asynchronous=True))

    # --- before the contract: the body's size and readiness ----------------------

    def test_a_body_over_the_limit_is_413_and_nothing_is_written(self) -> None:
        import json

        from ..openapi import collection_path
        from ..serving import max_body_size
        limit = max_body_size()
        if limit is None:
            pytest.skip('REMOTE_MODEL_MAX_BODY_SIZE is None: every size is read')
        call = self._calls(rows())[0]
        body = json.dumps({'sku': 'Z-1', 'name': 'x' * limit}).encode('utf-8')
        path = (f'{self.mount}{self.prefix}'
                f'{collection_path(contract_of(Catalog), PRODUCT)}')
        status, _, answer = call('POST', path, '',
                                 {'Content-Type': 'application/json',
                                  'Content-Length': str(len(body)), 'Host': HOST}, body)
        assert status == 413, answer
        assert str(limit) in json.loads(answer)['detail']

    def test_ready_answers_200_when_its_stores_answer(self) -> None:
        import json
        call = self._calls(rows())[0]
        status, _, answer = call('GET', f'{self.mount}{self.prefix}/_ready', '',
                                 {'Host': HOST}, b'')
        assert status == 200, answer
        assert json.loads(answer)['status'] == 'ready'


class StoreConformance(Conformance):
    """Certifies a :class:`~remote_framework.handler.Store`.

    Implement :meth:`make_store`::

        class TestPeeweeStore(StoreConformance):
            def make_store(self, resource, rows):
                store = PeeweeStore(resource, Product)
                for row in rows:
                    store.create(row)
                return store

    The battery reaches the store through the contract's own server code, in
    this process, and the tests below reach it directly: a conditional write
 and the values a store keeps in a JSON column.
    """

    def make_store(self, resource: Any, rows: list[dict[str, Any]]) -> Store:
        """A store for ``resource`` holding ``rows``. Each call, a fresh one.

        The rows bring their own keys. A database that assigns them from a
        sequence, as PostgreSQL does, has to be told to go on after the last.
        """
        raise NotImplementedError(f'{type(self).__name__} has to build the store it '
                                  'certifies: define make_store(resource, rows)')

    #: Whether the store keeps a message as a document that outlives the
    #: contract that wrote it -- a JSON column, a document database -- and so
    #: has to read one written before a field of it existed. A store whose
    #: records live only as long as the process (memory) sets it to False.
    durable_messages: ClassVar[bool] = True

    def make_concurrent_store(self, resource: Any, rows: list[dict[str, Any]]) -> Store | None:
        """A store that real threads can share, for the test of thirty
        simultaneous actions; ``None`` (the default) skips it."""
        return None

    def _call(self, rows: list[dict[str, Any]]) -> Callable[..., Any]:
        from ..serving import ContractApp, Headers, Request
        app = ContractApp(self.service, {'Product': self.make_store(PRODUCT, rows)},
                          anonymous=True, actions=ACTIONS)

        def call(method: str, path: str, query: str, headers: dict[str, str],
                 body: bytes) -> tuple[int, dict[str, str], bytes]:
            answer = app.handle(Request(method, path, query, Headers(headers.items()), body,
                                        host=HOST))
            return answer.status, dict(answer.all_headers()), answer.body
        return call

    def connect(self, rows: list[dict[str, Any]]) -> Any:
        return _client(_backend(self._call(rows), f'http://{HOST}'))

    def connect_async(self, rows: list[dict[str, Any]]) -> Any:
        return _client(_backend(threaded(self._call(rows)), f'http://{HOST}',
                                asynchronous=True))

    @pytest.fixture
    def store(self) -> Store:
        return self.make_store(PRODUCT, rows())

    # --- the conditional write -------------------------------------------------

    def test_a_conditional_write_happens_when_the_record_is_what_was_read(
            self, store: Store) -> None:
        assert store.update(4, {'stock': 2}, expected={'stock': 3, 'status': 'open'}
                            )['stock'] == 2  # type: ignore[index]

    def test_a_conditional_write_refuses_and_writes_nothing_when_the_record_changed(
            self, store: Store) -> None:
        with pytest.raises(Conflict):
            store.update(4, {'stock': 2, 'active': False}, expected={'stock': 99})
        record = store.get(4)
        assert record is not None and (record['stock'], record['active']) == (3, True)

    def test_a_conditional_write_compares_a_null_as_null(self, store: Store) -> None:
        # `stock = NULL` is never true in SQL; it has to be IS NULL.
        assert store.update(2, {'stock': 1}, expected={'stock': None}
                            )['stock'] == 1  # type: ignore[index]

    def test_a_conditional_write_to_an_unknown_key_is_none_and_not_a_conflict(
            self, store: Store) -> None:
        assert store.update(999, {'stock': 1}, expected={'stock': 3}) is None

    def test_a_write_of_nothing_still_answers_whether_the_condition_holds(
            self, store: Store) -> None:
        assert store.update(4, {}, expected={'stock': 3})['stock'] == 3  # type: ignore[index]
        with pytest.raises(Conflict):
            store.update(4, {}, expected={'stock': 99})
        assert store.update(999, {}) is None

    # --- several writes, or none -----------------------------------------------

    def test_many_writes_are_answered_in_their_order(self, store: Store) -> None:
        self._writes_together()
        answers = store.write_many([
            Write(0, 'update', 5, {'stock': 1}), Write(1, 'delete', 2),
            Write(2, 'update', 99, {'stock': 1}), Write(3, 'delete', 98),
            Write(4, 'update', 4, {'stock': 2}, expected={'stock': 3})])

        assert [answers[0]['stock'], *answers[1:4], answers[4]['stock']] == [
            1, True, None, None, 2]
        assert sorted(r['id'] for r in store.get_many([1, 2, 4, 99])) == [1, 4]

    @pytest.mark.parametrize('last', [
        Write(1, 'update', 5, {'stock': 0}, expected={'stock': 99}),
        Write(1, 'update', 99, {'stock': 0}, expected={}),
        Write(1, 'delete', 99, expected={})], ids=['changed', 'gone', 'deleted'])
    def test_none_of_many_writes_stands_when_one_does_not_hold(
            self, store: Store, last: Write) -> None:
        self._writes_together()
        with pytest.raises(Conflict, match='^record 1: '):
            store.write_many([Write(0, 'update', 4, {'stock': 0}), last])
        assert store.get(4)['stock'] == 3  # type: ignore[index]

    def _writes_together(self) -> None:
        if not self.writes_together:
            pytest.skip(f'{type(self).__name__} writes one record at a time')

    def test_a_write_during_an_action_is_kept_and_the_action_decides_again(
            self, store: Store) -> None:
        seen: list[int] = []

        def take_one_interrupted(record: dict[str, Any], reason: str = '') -> Any:
            seen.append(record['stock'])
            if len(seen) == 1:
                # Another request takes one while this one is deciding.
                store.update(4, {'stock': record['stock'] - 1})
            return _take_one(record)

        after = _handler(store, take_one_interrupted).act('4', 'close', {'reason': 'x'})

        # 3 -> the other request took one (2) -> this one, run again, took one.
        assert seen == [3, 2]
        record = store.get(4)
        assert after['stock'] == 1 and record is not None and record['stock'] == 1

    def test_an_action_interrupted_every_time_answers_conflict_and_writes_nothing(
            self, store: Store) -> None:
        calls: list[int] = []

        def always_interrupted(record: dict[str, Any], reason: str = '') -> Any:
            calls.append(1)
            store.update(4, {'name': f'change {len(calls)}'})
            return {'stock': 0}

        with pytest.raises(Conflict, match='3 attempts'):
            _handler(store, always_interrupted, retries=2).act('4', 'close', {'reason': ''})
        record = store.get(4)
        assert len(calls) == 3 and record is not None and record['stock'] == 3

    def test_an_action_decides_again_when_a_field_it_does_not_write_changed(
            self, store: Store) -> None:
        # It writes `status` but decided on `stock`: a change to `stock` in
        # between must still send it round again.
        seen: list[int] = []

        def close_if_stocked(record: dict[str, Any], reason: str = '') -> Any:
            seen.append(record['stock'])
            if len(seen) == 1:
                store.update(4, {'stock': 0})
            return {'status': 'closed' if record['stock'] else 'open'}

        _handler(store, close_if_stocked).act('4', 'close', {'reason': ''})
        record = store.get(4)
        assert seen == [3, 0] and record is not None and record['status'] == 'open'

    def test_thirty_simultaneous_actions_on_ten_units_confirm_ten(self) -> None:
        """The shop that sold its last unit thirty times, with real threads."""
        store = self.make_concurrent_store(PRODUCT, rows())
        if store is None:
            pytest.skip(f'{type(self).__name__} has no make_concurrent_store()')
        store.update(4, {'stock': 10})

        def slow_take(record: dict[str, Any], reason: str = '') -> Any:
            time.sleep(0.005)               # the latency of any real decision
            return _take_one(record)

        served = _handler(store, slow_take, retries=100)
        outcome: list[str] = []
        start = threading.Barrier(30)

        def one() -> None:
            start.wait()
            try:
                served.act('4', 'close', {'reason': ''})
                outcome.append('ok')
            except Exception as error:      # InvalidInput once it runs out
                outcome.append(type(error).__name__)

        threads = [threading.Thread(target=one) for _ in range(30)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        record = store.get(4)
        assert outcome.count('ok') == 10
        assert record is not None and record['stock'] == 0
        assert set(outcome) == {'ok', 'InvalidInput'}

    # --- a message in a JSON column --------------------------------------------

    def test_a_message_written_before_a_field_existed_reads_that_field_as_null(
            self, store: Store) -> None:
        # A column keeps the shape it was written in. A field added to the
        # message since (compatible: optional) is read as its null,
        # so that an implementation can read every declared field.
        if not self.durable_messages:
            pytest.skip(f'{type(self).__name__} keeps no message past the process')
        store.update(1, {'address': {'street': 'Vieja 3'}})
        handler = ResourceHandler(PRODUCT, store, actions={
            'close': _take_one,
            'destination': lambda record: Address(street=record['address']['street'],
                                                zip=record['address']['zip'] or '00000'),
            'sell': sell, 'tally': tally})

        assert handler.get('1')['address'] == {'street': 'Vieja 3', 'zip': None}
        assert handler.act('1', 'destination', {}) == {'street': 'Vieja 3', 'zip': '00000'}

    def test_a_message_is_left_out_of_the_expected_condition(self, store: Store) -> None:
        # JSON has no portable equality: the same object with its keys in
        # another order is another text, and the write would be a false
        # conflict. Only the scalar fields around it are compared.
        store.update(1, {'address': {'zip': '28001', 'street': '1 Main St'}})

        store.update(1, {'name': 'Other'},
                     expected={'name': 'Screw', 'address': {'street': '1 Main St',
                                                               'zip': '28001'}})
        record = store.get(1)
        assert record is not None and record['name'] == 'Other'


class AsyncStoreConformance(Conformance):
    """Certifies an asynchronous :class:`~remote_framework.handler.Store`:
    one whose methods are coroutines, as the server allows.

    Implement :meth:`make_store`, as a plain method or a coroutine::

        class TestAsyncpgStore(AsyncStoreConformance):
            async def make_store(self, resource, rows):
                store = AsyncpgStore(resource, await asyncpg.create_pool(DSN))
                for row in rows:
                    await store.create(row)
                return store

    Every test runs on one event loop of its own, in a thread, and the store
    is built on it: a driver's pool is bound to the loop that opened it. The
    battery reaches the store through :meth:`ContractApp.ahandle`, the tests
    below reach it directly -- the conditional write, awaited -- and
    thirty actions on ten units are run at once on the loop, where each await
    of the store is a point another request runs at.
    """

    durable_messages: ClassVar[bool] = True

    def make_store(self, resource: Any, rows: list[dict[str, Any]]) -> Any:
        """A store for ``resource`` holding ``rows``; a coroutine may build it."""
        raise NotImplementedError(f'{type(self).__name__} has to build the store it '
                                  'certifies: define make_store(resource, rows)')

    @pytest.fixture(autouse=True)
    def _loop(self) -> Iterator[None]:
        loop = asyncio.new_event_loop()
        thread = threading.Thread(target=loop.run_forever, daemon=True)
        thread.start()
        self._event_loop = loop
        try:
            yield
        finally:
            loop.call_soon_threadsafe(loop.stop)
            thread.join()
            loop.close()

    def run(self, awaitable: Any) -> Any:
        """``awaitable`` run on the test's loop; its result. Anything else as it is."""
        if not hasattr(awaitable, '__await__'):
            return awaitable

        async def awaited() -> Any:
            return await awaitable
        return asyncio.run_coroutine_threadsafe(awaited(), self._event_loop).result()

    def _built(self, rows: list[dict[str, Any]]) -> Any:
        return self.run(self.make_store(PRODUCT, rows))

    def _ahandle(self, rows: list[dict[str, Any]]) -> Callable[..., Any]:
        from ..serving import ContractApp, Headers, Request
        app = ContractApp(self.service, {'Product': self._built(rows)}, anonymous=True,
                          actions=ACTIONS)

        async def call(method: str, path: str, query: str, headers: dict[str, str],
                       body: bytes) -> tuple[int, dict[str, str], bytes]:
            answer = await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(
                app.ahandle(Request(method, path, query, Headers(headers.items()), body,
                                    host=HOST)), self._event_loop))
            return answer.status, dict(answer.all_headers()), answer.body
        return call

    def connect(self, rows: list[dict[str, Any]]) -> Any:
        return _client(_backend(blocking(self._ahandle(rows)), f'http://{HOST}'))

    def connect_async(self, rows: list[dict[str, Any]]) -> Any:
        return _client(_backend(self._ahandle(rows), f'http://{HOST}', asynchronous=True))

    @pytest.fixture
    def store(self) -> Any:
        return self._built(rows())

    # --- the conditional write, awaited ------------------------------------------

    def test_a_conditional_write_happens_when_the_record_is_what_was_read(
            self, store: Any) -> None:
        assert self.run(store.update(4, {'stock': 2}, expected={'stock': 3,
                                                                 'status': 'open'})
                        )['stock'] == 2

    def test_a_conditional_write_refuses_and_writes_nothing_when_the_record_changed(
            self, store: Any) -> None:
        with pytest.raises(Conflict):
            self.run(store.update(4, {'stock': 2, 'active': False}, expected={'stock': 99}))
        record = self.run(store.get(4))
        assert record is not None and (record['stock'], record['active']) == (3, True)

    def test_a_conditional_write_compares_a_null_as_null(self, store: Any) -> None:
        assert self.run(store.update(2, {'stock': 1}, expected={'stock': None})
                        )['stock'] == 1

    def test_a_conditional_write_to_an_unknown_key_is_none_and_not_a_conflict(
            self, store: Any) -> None:
        assert self.run(store.update(999, {'stock': 1}, expected={'stock': 3})) is None

    def test_a_write_of_nothing_still_answers_whether_the_condition_holds(
            self, store: Any) -> None:
        assert self.run(store.update(4, {}, expected={'stock': 3}))['stock'] == 3
        with pytest.raises(Conflict):
            self.run(store.update(4, {}, expected={'stock': 99}))
        assert self.run(store.update(999, {})) is None

    def test_many_writes_are_all_or_none(self, store: Any) -> None:
        if not self.writes_together:
            pytest.skip(f'{type(self).__name__} writes one record at a time')
        first = Write(0, 'update', 4, {'stock': 0})
        with pytest.raises(Conflict, match='^record 1: '):
            self.run(store.write_many([first, Write(1, 'delete', 99, expected={})]))
        assert self.run(store.get(4))['stock'] == 3

        answers = self.run(store.write_many([first, Write(1, 'delete', 2),
                                             Write(2, 'delete', 99)]))
        assert [answers[0]['stock'], *answers[1:]] == [0, True, None]
        assert [r['id'] for r in self.run(store.get_many([2, 4]))] == [4]

    def test_a_write_during_an_action_is_kept_and_the_action_decides_again(
            self, store: Any) -> None:
        seen: list[int] = []

        async def take_one_interrupted(record: dict[str, Any], reason: str = '') -> Any:
            seen.append(record['stock'])
            if len(seen) == 1:
                # Another request takes one while this one is awaiting.
                await _awaited(store.update(4, {'stock': record['stock'] - 1}))
            return _take_one(record)

        after = self.run(_handler(store, take_one_interrupted).aact('4', 'close',
                                                                     {'reason': 'x'}))
        record = self.run(store.get(4))
        assert seen == [3, 2]
        assert after['stock'] == 1 and record is not None and record['stock'] == 1

    def test_an_action_interrupted_every_time_answers_conflict_and_writes_nothing(
            self, store: Any) -> None:
        calls: list[int] = []

        async def always_interrupted(record: dict[str, Any], reason: str = '') -> Any:
            calls.append(1)
            await _awaited(store.update(4, {'name': f'change {len(calls)}'}))
            return {'stock': 0}

        with pytest.raises(Conflict, match='3 attempts'):
            self.run(_handler(store, always_interrupted, retries=2).aact(
                '4', 'close', {'reason': ''}))
        record = self.run(store.get(4))
        assert len(calls) == 3 and record is not None and record['stock'] == 3

    def test_thirty_simultaneous_actions_on_ten_units_confirm_ten(self, store: Any) -> None:
        """The shop that sold its last unit thirty times, on one loop."""
        self.run(store.update(4, {'stock': 10}))

        async def slow_take(record: dict[str, Any], reason: str = '') -> Any:
            await asyncio.sleep(0.005)      # the latency of any real decision
            return _take_one(record)

        served = _handler(store, slow_take, retries=100)

        async def one() -> str:
            try:
                await served.aact('4', 'close', {'reason': ''})
                return 'ok'
            except Exception as error:      # InvalidInput once it runs out
                return type(error).__name__

        async def all_at_once() -> list[str]:
            return list(await asyncio.gather(*(one() for _ in range(30))))
        outcome = self.run(all_at_once())
        record = self.run(store.get(4))
        assert outcome.count('ok') == 10
        assert record is not None and record['stock'] == 0
        assert set(outcome) == {'ok', 'InvalidInput'}

    # --- a message in a JSON column --------------------------------------------

    def test_a_message_is_left_out_of_the_expected_condition(self, store: Any) -> None:
        self.run(store.update(1, {'address': {'zip': '28001', 'street': '1 Main St'}}))
        self.run(store.update(1, {'name': 'Other'},
                              expected={'name': 'Screw',
                                        'address': {'street': '1 Main St', 'zip': '28001'}}))
        record = self.run(store.get(1))
        assert record is not None and record['name'] == 'Other'


async def _awaited(value: Any) -> Any:
    """``value``, awaited when a store method gave something to await."""
    return await value if hasattr(value, '__await__') else value


def _take_one(record: dict[str, Any], reason: str = '') -> dict[str, Any]:
    """Like a reservation: decide on the stock read, write the stock left."""
    if not record['stock']:
        raise InvalidInput({'stock': ['none left']})
    return {'stock': record['stock'] - 1}


def _handler(store: Store, implementation: Callable[..., Any],
             retries: int | None = None) -> ResourceHandler:
    built = ResourceHandler(PRODUCT, store, actions={'close': implementation,
                                                       'destination': destination,
                                                       'sell': sell, 'tally': tally})
    if retries is not None:
        built.conflict_retries = retries
        # Counted, not timed: on a slow machine the default patience ends first.
        built.conflict_patience = 60
    return built
