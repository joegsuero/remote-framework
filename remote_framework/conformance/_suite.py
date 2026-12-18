"""The exam: one client, one contract, the same questions for every implementation.

Four classes to inherit from. :class:`StoreConformance` certifies a
:class:`~remote_framework.handler.Store`, :class:`AsyncStoreConformance` one
whose methods are coroutines (ADR-045); :class:`AdapterConformance` an app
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
from decimal import Decimal
from typing import Any, ClassVar, Literal

import pytest

from ..exceptions import InvalidFilter, RemoteAPIError, RemoteNotFound, RemoteValidationError
from ..handler import Conflict, InvalidInput, MemoryStore, ResourceHandler, Store
from ._catalog import ACTIONS, PRODUCTO, UTC, Catalogo, Cuenta, Direccion, contar, destino, rows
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
COLLECTION = f'{Catalogo.__remote_contract__.version}/productos/'  # type: ignore[attr-defined]


def skus(records: Any) -> list[str]:
    return [record.sku for record in records]


#: Every read the client can make, and the one answer every implementation
#: gives. Each query takes a manager -- ``client.Producto.objects`` -- so the
#: same table serves any client with that queryset API.
READS: dict[str, tuple[Callable[[Any], Any], Any]] = {
    'all, across pages': (lambda o: skus(o.order_by('id')),
                          ['A-1', 'A-2', 'B-1', 'B-2', 'C-1']),
    'a filter': (lambda o: skus(o.filter(sku__startswith='B').order_by('id')),
                 ['B-1', 'B-2']),
    'in': (lambda o: skus(o.filter(id__in=[1, 4, 5]).order_by('id')),
           ['A-1', 'B-2', 'C-1']),
    'a decimal comparison': (lambda o: skus(o.filter(precio__lt=Decimal('0.5'))
                                            .order_by('precio')), ['C-1', 'B-1']),
    'a boolean': (lambda o: skus(o.filter(activo=False).order_by('id')), ['A-2', 'C-1']),
    'null': (lambda o: skus(o.filter(stock=None)), ['A-2']),
    'exclude over a null keeps it, as the ORM does': (
        lambda o: skus(o.exclude(stock__gt=5).order_by('id')), ['A-2', 'B-1', 'B-2']),
    'a date-time': (lambda o: skus(o.filter(
        alta__gte=datetime.datetime(2024, 1, 4, tzinfo=UTC)).order_by('id')),
        ['B-2', 'C-1']),
    'a date-time in another zone is the same instant': (lambda o: skus(o.filter(
        alta__gte=datetime.datetime(2024, 1, 4, 6,
                                    tzinfo=datetime.timezone(datetime.timedelta(hours=-4))))
        .order_by('id')), ['B-2', 'C-1']),
    'icontains': (lambda o: skus(o.filter(nombre__icontains='tuerca').order_by('id')),
                  ['A-2', 'B-2']),
    'ordering, reversed': (lambda o: skus(o.order_by('-precio'))[:3], ['A-1', 'B-2', 'A-2']),
    'a slice spanning pages': (lambda o: skus(o.order_by('id')[1:4]),
                               ['A-2', 'B-1', 'B-2']),
    'count': (lambda o: o.filter(activo=True).count(), 3),
    'get': (lambda o: o.get(sku='C-1').nombre, 'Clavo'),
    'an enumeration': (lambda o: skus(o.filter(estado='cerrado').order_by('id')),
                       ['A-1', 'B-1']),
    'an enumeration, in': (lambda o: skus(o.filter(estado__in=['cerrado']).order_by('id')),
                           ['A-1', 'B-1']),
    'a list comes back whole': (lambda o: o.get(sku='A-1').etiquetas, ['acero', 'm8']),
}


def _expected_records() -> list[dict[str, Any]]:
    """The rows as the generated client gives them back: a message as its class."""
    return [{**row, 'envio': None if row['envio'] is None else Direccion(**row['envio'])}
            for row in rows()]


class Conformance:
    """The battery. Implement :meth:`connect`; every test then runs against it.

    Each test starts from :func:`~remote_framework.conformance.rows` and may
    change them, so :meth:`connect` serves a fresh copy each time.
    """

    def connect(self, rows: list[dict[str, Any]]) -> Any:
        """The generated client of :class:`Catalogo`, reaching what is under test,
        which holds ``rows`` and serves :data:`ACTIONS`."""
        raise NotImplementedError(f'{type(self).__name__} has to say how the client '
                                  'reaches what it certifies: define connect(rows)')

    def connect_async(self, rows: list[dict[str, Any]]) -> Any:
        """The same client over the asynchronous backend, or ``None`` to skip
        the asynchronous test."""
        return None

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

        assert query(remote.Producto.objects) == expected

    def test_it_answers_whole_records_with_every_type(self, remote: Any) -> None:
        assert [p.as_dict() for p in remote.Producto.objects.order_by('id')] == \
            _expected_records()
        assert remote.Producto.get(1).as_dict() == _expected_records()[0]

    def test_it_searches(self, remote: Any) -> None:
        assert skus(remote.Producto.objects.search('tuerca').order_by('id')) == ['A-2', 'B-2']

    def test_an_empty_in_matches_nothing(self, remote: Any) -> None:
        assert skus(remote.Producto.objects.filter(id__in=[])) == []

    def test_it_reads_a_repeated_in_member_by_member(self, remote: Any) -> None:
        # H-17: a member with a comma in it travels whole, and is one member.
        remote.Producto.create(sku='G,1', nombre='Grapa', precio=Decimal('0.2'),
                               alta=datetime.datetime(2024, 5, 1, tzinfo=UTC))

        assert skus(remote.Producto.objects.filter(sku__in=['G,1', 'A-1']).order_by('sku')
                    ) == ['A-1', 'G,1']
        assert skus(remote.Producto.objects.filter(sku__in=['G,1'])) == ['G,1']

    # --- writing --------------------------------------------------------------

    def test_it_writes_as_every_implementation_writes(self, remote: Any) -> None:
        created = remote.Producto.create(sku='D-1', nombre='Perno', precio=Decimal('1.25'),
                                         stock=None,
                                         alta=datetime.datetime(2024, 5, 1, tzinfo=UTC))
        assert created.id == 6

        assert remote.Producto.update(created.id, stock=7).stock == 7
        assert remote.Producto.objects.get(sku='D-1').stock == 7

        remote.Producto.delete(1)
        assert skus(remote.Producto.objects.order_by('id')) == [
            'A-2', 'B-1', 'B-2', 'C-1', 'D-1']
        with pytest.raises(RemoteNotFound):
            remote.Producto.get(1)

    def test_an_update_leaves_the_fields_it_does_not_name(self, remote: Any) -> None:
        remote.Producto.update(1, etiquetas=['x'])
        remote.Producto.update(1, nombre='Tornillo largo')
        after = remote.Producto.get(1)

        assert (after.nombre, after.etiquetas, after.stock, after.envio) == (
            'Tornillo largo', ['x'], 10, Direccion(calle='Mayor 1', cp='28001'))
        assert remote.Producto.update(1, etiquetas=[], stock=None).as_dict()['etiquetas'] == []
        assert remote.Producto.get(1).stock is None

    def test_it_stores_a_list_and_fills_the_defaults(self, remote: Any) -> None:
        created = remote.Producto.create(sku='E-1', nombre='Grapa', precio=Decimal('0.01'),
                                         stock=1, etiquetas=['inox', 'caja'],
                                         alta=datetime.datetime(2024, 5, 2, tzinfo=UTC))
        fetched = remote.Producto.objects.get(sku='E-1')

        assert fetched.etiquetas == ['inox', 'caja']
        assert (created.estado, fetched.estado) == ('abierto', 'abierto')
        assert (created.activo, fetched.activo) == (True, True)

    def test_it_answers_a_repeated_write_once(self, remote: Any) -> None:
        # ADR-028: a retry under the same Idempotency-Key gets the first
        # answer, and the record is created once.
        values = {'sku': 'G-1', 'nombre': 'Grapa', 'precio': Decimal('0.20'), 'stock': 1,
                  'alta': datetime.datetime(2024, 5, 2, tzinfo=UTC)}
        first = remote.Producto.create(idempotency_key='alta-g-1', **values)
        again = remote.Producto.create(idempotency_key='alta-g-1', **values)

        assert first.as_dict() == again.as_dict()
        assert skus(remote.Producto.objects.filter(sku__startswith='G')) == ['G-1']

    # --- messages (ADR-030) ---------------------------------------------------

    def test_it_stores_and_answers_a_message(self, remote: Any) -> None:
        # Whole, with the defaults of its own fields filled.
        created = remote.Producto.create(sku='M-1', nombre='Grapa', precio=Decimal('1'),
                                         alta=datetime.datetime(2024, 5, 2, tzinfo=UTC),
                                         envio=Direccion(calle='Sol 2'))

        assert created.envio == Direccion(calle='Sol 2', cp=None)
        assert remote.Producto.objects.get(sku='M-1').envio == Direccion(calle='Sol 2')
        assert remote.Producto.get(1).envio == Direccion(calle='Mayor 1', cp='28001')
        assert remote.Producto.get(2).envio is None

    def test_it_judges_a_message_field_by_field(self, remote: Any) -> None:
        # Past the client's own check, as another client would send it.
        with pytest.raises(RemoteValidationError) as caught:
            remote.backend.request('POST', COLLECTION, json={
                'sku': 'M-2', 'nombre': 'Grapa', 'precio': '1',
                'alta': '2024-05-02T00:00:00Z', 'envio': {'calle': '', 'cp': '5'}})

        problem = caught.value.error_dict['envio'][0]
        assert 'calle: shorter than its min_length of 1' in problem
        assert 'cp: not a match for its pattern' in problem

    # --- actions (ADR-018) ----------------------------------------------------

    def test_it_runs_an_action(self, remote: Any) -> None:
        after = remote.Producto.cerrar(2, motivo='roto')

        assert after.estado == 'cerrado'
        assert remote.Producto.get(2).estado == 'cerrado'

    def test_it_answers_a_refusal_of_the_implementation(self, remote: Any) -> None:
        with pytest.raises(RemoteValidationError) as caught:
            remote.Producto.cerrar(1, motivo='otra vez')

        assert caught.value.status_code == 400
        assert caught.value.error_dict == {'estado': ['ya está cerrado']}

    def test_it_refuses_an_action_missing_a_parameter(self, remote: Any) -> None:
        with pytest.raises(RemoteAPIError) as caught:
            remote.backend.request('POST', f'{COLLECTION}2/cerrar/', json={})

        assert caught.value.status_code == 400

    def test_it_answers_an_action_with_a_message(self, remote: Any) -> None:
        assert remote.Producto.destino(1) == Direccion(calle='Mayor 1', cp='28001')
        assert remote.Producto.destino(2) == Direccion(calle='Recogida en tienda')

    def test_it_runs_an_action_on_the_collection(self, remote: Any) -> None:
        # ADR-043: no record and no key in the path, only the parameters.
        assert remote.Producto.contar(skus=['A-1', 'B-2', 'Z-9']) == Cuenta(lineas=3)
        assert remote.backend.request('POST', f'{COLLECTION}contar/',
                                      json={'skus': ['A-1']}) == {'lineas': 1}

    def test_it_judges_an_action_on_the_collection_by_its_contract(self, remote: Any) -> None:
        with pytest.raises(RemoteValidationError) as caught:     # the client, before sending
            remote.Producto.contar(skus=[])
        assert 'skus' in caught.value.error_dict
        with pytest.raises(RemoteValidationError) as sent:       # and the server, sent anyway
            remote.backend.request('POST', f'{COLLECTION}contar/', json={'skus': []})
        assert sent.value.status_code == 400
        assert 'skus' in sent.value.error_dict
        # Any other method on that path is the record's, with the action's
        # name for a key: there is no record by that name.
        with pytest.raises(RemoteAPIError) as other:
            remote.backend.request('GET', f'{COLLECTION}contar/')
        assert other.value.status_code == 404

    # --- refusing -------------------------------------------------------------

    def test_it_refuses_a_lookup_the_contract_does_not_offer(self, remote: Any) -> None:
        with pytest.raises(InvalidFilter):          # the client, before the request
            list(remote.Producto.objects.filter(nombre='Clavo'))
        with pytest.raises(RemoteAPIError) as caught:   # and the server, sent anyway
            remote.backend.request('GET', COLLECTION, params={'nombre': 'Clavo'})

        assert caught.value.status_code == 400

    def test_it_refuses_a_value_outside_the_enumeration(self, remote: Any) -> None:
        with pytest.raises(RemoteValidationError) as caught:
            list(remote.Producto.objects.filter(estado='perdido'))

        assert caught.value.status_code == 400
        assert 'estado' in caught.value.error_dict

    def test_it_refuses_a_value_outside_its_bounds(self, remote: Any) -> None:
        # ADR-027: the bound is the contract's, so no server needs telling.
        with pytest.raises(RemoteValidationError) as caught:
            remote.backend.request('POST', COLLECTION, json={
                'sku': 'F-1', 'nombre': 'Grapa', 'precio': '1', 'stock': -1,
                'alta': '2024-05-02T00:00:00Z'})

        assert caught.value.status_code == 400
        assert 'less than its minimum of 0' in caught.value.error_dict['stock'][0]
        # A filter is a question, not a write: below the bound it matches nothing.
        assert skus(remote.Producto.objects.filter(stock__gt=-5).order_by('id')) == [
            'A-1', 'B-1', 'B-2', 'C-1']

    def test_it_refuses_a_record_missing_a_required_field(self, remote: Any) -> None:
        with pytest.raises(RemoteValidationError) as caught:
            remote.backend.request('POST', COLLECTION, json={
                'sku': 'X', 'nombre': 'sin precio', 'alta': '2024-05-02T00:00:00Z'})

        assert caught.value.status_code == 400
        assert 'precio' in caught.value.error_dict

    def test_it_answers_404_for_a_record_it_does_not_have(self, remote: Any) -> None:
        with pytest.raises(RemoteNotFound):
            remote.Producto.get(999)
        with pytest.raises(RemoteNotFound):
            remote.Producto.update(999, stock=1)
        with pytest.raises(RemoteNotFound):
            remote.Producto.delete(999)

    # --- awaiting -------------------------------------------------------------

    def test_it_answers_the_asynchronous_client_alike(self) -> None:
        client = self.connect_async(rows())
        if client is None:
            pytest.skip(f'{type(self).__name__} serves no asynchronous client')

        async def scenario() -> tuple[Any, ...]:
            found = [p.sku async for p in client.Producto.objects.filter(activo=True)
                     .order_by('id')]
            return (found, await client.Producto.objects.acount(),
                    (await client.Producto.aget(5)).nombre,
                    (await client.Producto.acerrar(4, motivo='x')).estado,
                    (await client.Producto.aupdate(4, stock=9)).stock)

        try:
            assert asyncio.run(scenario()) == (['A-1', 'B-1', 'B-2'], 5, 'Clavo',
                                               'cerrado', 9)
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
    return None if backend is None else client(Catalogo, backend=backend)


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
        stores = {'Producto': self.make_store(PRODUCTO, rows)}
        return self.calls(self.make_app(Catalogo, stores, ACTIONS))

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

    # --- before the contract: the body's size and readiness (ADR-048) ------------

    def test_a_body_over_the_limit_is_413_and_nothing_is_written(self) -> None:
        import json

        from ..contract import contract_of
        from ..openapi import collection_path
        from ..serving import max_body_size
        limit = max_body_size()
        if limit is None:
            pytest.skip('REMOTE_MODEL_MAX_BODY_SIZE is None: every size is read')
        call = self._calls(rows())[0]
        body = json.dumps({'sku': 'Z-1', 'nombre': 'x' * limit}).encode('utf-8')
        path = (f'{self.mount}{self.prefix}'
                f'{collection_path(contract_of(Catalogo), PRODUCTO)}')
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
                store = PeeweeStore(resource, Producto)
                for row in rows:
                    store.create(row)
                return store

    The battery reaches the store through the contract's own server code, in
    this process, and the tests below reach it directly: a conditional write
    (ADR-024) and the values a store keeps in a JSON column (ADR-030).
    """

    def make_store(self, resource: Any, rows: list[dict[str, Any]]) -> Store:
        """A store for ``resource`` holding ``rows``. Each call, a fresh one."""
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
        app = ContractApp(Catalogo, {'Producto': self.make_store(PRODUCTO, rows)},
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
        return self.make_store(PRODUCTO, rows())

    # --- the conditional write (ADR-024) ---------------------------------------

    def test_a_conditional_write_happens_when_the_record_is_what_was_read(
            self, store: Store) -> None:
        assert store.update(4, {'stock': 2}, expected={'stock': 3, 'estado': 'abierto'}
                            )['stock'] == 2  # type: ignore[index]

    def test_a_conditional_write_refuses_and_writes_nothing_when_the_record_changed(
            self, store: Store) -> None:
        with pytest.raises(Conflict):
            store.update(4, {'stock': 2, 'activo': False}, expected={'stock': 99})
        record = store.get(4)
        assert record is not None and (record['stock'], record['activo']) == (3, True)

    def test_a_conditional_write_compares_a_null_as_null(self, store: Store) -> None:
        # `stock = NULL` is never true in SQL; it has to be IS NULL.
        assert store.update(2, {'stock': 1}, expected={'stock': None}
                            )['stock'] == 1  # type: ignore[index]

    def test_a_conditional_write_to_an_unknown_key_is_none_and_not_a_conflict(
            self, store: Store) -> None:
        assert store.update(999, {'stock': 1}, expected={'stock': 3}) is None

    def test_a_write_during_an_action_is_kept_and_the_action_decides_again(
            self, store: Store) -> None:
        seen: list[int] = []

        def take_one_interrupted(record: dict[str, Any], motivo: str = '') -> Any:
            seen.append(record['stock'])
            if len(seen) == 1:
                # Another request takes one while this one is deciding.
                store.update(4, {'stock': record['stock'] - 1})
            return _take_one(record)

        after = _handler(store, take_one_interrupted).act('4', 'cerrar', {'motivo': 'x'})

        # 3 -> the other request took one (2) -> this one, run again, took one.
        assert seen == [3, 2]
        record = store.get(4)
        assert after['stock'] == 1 and record is not None and record['stock'] == 1

    def test_an_action_interrupted_every_time_answers_conflict_and_writes_nothing(
            self, store: Store) -> None:
        calls: list[int] = []

        def always_interrupted(record: dict[str, Any], motivo: str = '') -> Any:
            calls.append(1)
            store.update(4, {'nombre': f'cambio {len(calls)}'})
            return {'stock': 0}

        with pytest.raises(Conflict, match='3 attempts'):
            _handler(store, always_interrupted, retries=2).act('4', 'cerrar', {'motivo': ''})
        record = store.get(4)
        assert len(calls) == 3 and record is not None and record['stock'] == 3

    def test_an_action_decides_again_when_a_field_it_does_not_write_changed(
            self, store: Store) -> None:
        # It writes `estado` but decided on `stock`: a change to `stock` in
        # between must still send it round again.
        seen: list[int] = []

        def close_if_stocked(record: dict[str, Any], motivo: str = '') -> Any:
            seen.append(record['stock'])
            if len(seen) == 1:
                store.update(4, {'stock': 0})
            return {'estado': 'cerrado' if record['stock'] else 'abierto'}

        _handler(store, close_if_stocked).act('4', 'cerrar', {'motivo': ''})
        record = store.get(4)
        assert seen == [3, 0] and record is not None and record['estado'] == 'abierto'

    def test_thirty_simultaneous_actions_on_ten_units_confirm_ten(self) -> None:
        """The shop that sold its last unit thirty times, with real threads."""
        store = self.make_concurrent_store(PRODUCTO, rows())
        if store is None:
            pytest.skip(f'{type(self).__name__} has no make_concurrent_store()')
        store.update(4, {'stock': 10})

        def slow_take(record: dict[str, Any], motivo: str = '') -> Any:
            time.sleep(0.005)               # the latency of any real decision
            return _take_one(record)

        served = _handler(store, slow_take, retries=100)
        outcome: list[str] = []
        start = threading.Barrier(30)

        def one() -> None:
            start.wait()
            try:
                served.act('4', 'cerrar', {'motivo': ''})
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

    # --- a message in a JSON column (ADR-030) ----------------------------------

    def test_a_message_written_before_a_field_existed_reads_that_field_as_null(
            self, store: Store) -> None:
        # A column keeps the shape it was written in. A field added to the
        # message since (compatible: optional, ADR-007) is read as its null,
        # so that an implementation can read every declared field.
        if not self.durable_messages:
            pytest.skip(f'{type(self).__name__} keeps no message past the process')
        store.update(1, {'envio': {'calle': 'Vieja 3'}})
        handler = ResourceHandler(PRODUCTO, store, actions={
            'cerrar': _take_one,
            'destino': lambda record: Direccion(calle=record['envio']['calle'],
                                                cp=record['envio']['cp'] or '00000'),
            'contar': contar})

        assert handler.get('1')['envio'] == {'calle': 'Vieja 3', 'cp': None}
        assert handler.act('1', 'destino', {}) == {'calle': 'Vieja 3', 'cp': '00000'}

    def test_a_message_is_left_out_of_the_expected_condition(self, store: Store) -> None:
        # JSON has no portable equality: the same object with its keys in
        # another order is another text, and the write would be a false
        # conflict. Only the scalar fields around it are compared.
        store.update(1, {'envio': {'cp': '28001', 'calle': 'Mayor 1'}})

        store.update(1, {'nombre': 'Otro'},
                     expected={'nombre': 'Tornillo', 'envio': {'calle': 'Mayor 1',
                                                               'cp': '28001'}})
        record = store.get(1)
        assert record is not None and record['nombre'] == 'Otro'


class AsyncStoreConformance(Conformance):
    """Certifies an asynchronous :class:`~remote_framework.handler.Store`:
    one whose methods are coroutines, as ADR-045 lets them be.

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
    below reach it directly -- the conditional write, awaited (ADR-024) -- and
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
        return self.run(self.make_store(PRODUCTO, rows))

    def _ahandle(self, rows: list[dict[str, Any]]) -> Callable[..., Any]:
        from ..serving import ContractApp, Headers, Request
        app = ContractApp(Catalogo, {'Producto': self._built(rows)}, anonymous=True,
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

    # --- the conditional write (ADR-024), awaited --------------------------------

    def test_a_conditional_write_happens_when_the_record_is_what_was_read(
            self, store: Any) -> None:
        assert self.run(store.update(4, {'stock': 2}, expected={'stock': 3,
                                                                 'estado': 'abierto'})
                        )['stock'] == 2

    def test_a_conditional_write_refuses_and_writes_nothing_when_the_record_changed(
            self, store: Any) -> None:
        with pytest.raises(Conflict):
            self.run(store.update(4, {'stock': 2, 'activo': False}, expected={'stock': 99}))
        record = self.run(store.get(4))
        assert record is not None and (record['stock'], record['activo']) == (3, True)

    def test_a_conditional_write_compares_a_null_as_null(self, store: Any) -> None:
        assert self.run(store.update(2, {'stock': 1}, expected={'stock': None})
                        )['stock'] == 1

    def test_a_conditional_write_to_an_unknown_key_is_none_and_not_a_conflict(
            self, store: Any) -> None:
        assert self.run(store.update(999, {'stock': 1}, expected={'stock': 3})) is None

    def test_a_write_during_an_action_is_kept_and_the_action_decides_again(
            self, store: Any) -> None:
        seen: list[int] = []

        async def take_one_interrupted(record: dict[str, Any], motivo: str = '') -> Any:
            seen.append(record['stock'])
            if len(seen) == 1:
                # Another request takes one while this one is awaiting.
                await _awaited(store.update(4, {'stock': record['stock'] - 1}))
            return _take_one(record)

        after = self.run(_handler(store, take_one_interrupted).aact('4', 'cerrar',
                                                                     {'motivo': 'x'}))
        record = self.run(store.get(4))
        assert seen == [3, 2]
        assert after['stock'] == 1 and record is not None and record['stock'] == 1

    def test_an_action_interrupted_every_time_answers_conflict_and_writes_nothing(
            self, store: Any) -> None:
        calls: list[int] = []

        async def always_interrupted(record: dict[str, Any], motivo: str = '') -> Any:
            calls.append(1)
            await _awaited(store.update(4, {'nombre': f'cambio {len(calls)}'}))
            return {'stock': 0}

        with pytest.raises(Conflict, match='3 attempts'):
            self.run(_handler(store, always_interrupted, retries=2).aact(
                '4', 'cerrar', {'motivo': ''}))
        record = self.run(store.get(4))
        assert len(calls) == 3 and record is not None and record['stock'] == 3

    def test_thirty_simultaneous_actions_on_ten_units_confirm_ten(self, store: Any) -> None:
        """The shop that sold its last unit thirty times, on one loop."""
        self.run(store.update(4, {'stock': 10}))

        async def slow_take(record: dict[str, Any], motivo: str = '') -> Any:
            await asyncio.sleep(0.005)      # the latency of any real decision
            return _take_one(record)

        served = _handler(store, slow_take, retries=100)

        async def one() -> str:
            try:
                await served.aact('4', 'cerrar', {'motivo': ''})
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

    # --- a message in a JSON column (ADR-030) ----------------------------------

    def test_a_message_is_left_out_of_the_expected_condition(self, store: Any) -> None:
        self.run(store.update(1, {'envio': {'cp': '28001', 'calle': 'Mayor 1'}}))
        self.run(store.update(1, {'nombre': 'Otro'},
                              expected={'nombre': 'Tornillo',
                                        'envio': {'calle': 'Mayor 1', 'cp': '28001'}}))
        record = self.run(store.get(1))
        assert record is not None and record['nombre'] == 'Otro'


async def _awaited(value: Any) -> Any:
    """``value``, awaited when a store method gave something to await."""
    return await value if hasattr(value, '__await__') else value


def _take_one(record: dict[str, Any], motivo: str = '') -> dict[str, Any]:
    """Like a reservation: decide on the stock read, write the stock left."""
    if not record['stock']:
        raise InvalidInput({'stock': ['none left']})
    return {'stock': record['stock'] - 1}


def _handler(store: Store, implementation: Callable[..., Any],
             retries: int | None = None) -> ResourceHandler:
    built = ResourceHandler(PRODUCTO, store, actions={'cerrar': implementation,
                                                       'destino': destino, 'contar': contar})
    if retries is not None:
        built.conflict_retries = retries
    return built
