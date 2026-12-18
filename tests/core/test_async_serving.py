"""Serving on an event loop: async stores, hooks, actions and undos (ADR-045).

The handler's rules are one generator for both drivers, so most of what is
true in a thread is shown true here only where awaiting changes something:
what is awaited, what runs in a thread, what interleaves, what a door
without a loop refuses.
"""
import asyncio
import json
import threading

import pytest

from remote_framework import (
    Field,
    Resource,
    action,
    attempt_key,
    contract_of,
    request_key,
    saga,
    service,
    with_the_write,
)
from remote_framework import handler as handling
from remote_framework.asgi import asgi_app
from remote_framework.conformance._wire import asgi_call
from remote_framework.effects import Call, _perform, on_loop
from remote_framework.exceptions import ConfigurationError
from remote_framework.handler import (
    AsyncMemoryStore,
    AsyncStore,
    Conflict,
    InvalidInput,
    MemoryStore,
    ResourceHandler,
)
from remote_framework.idempotency import MemoryIdempotencyStore
from remote_framework.serving import ContractApp, Headers, Request
from remote_framework.testing import fake
from remote_framework.wsgi import wsgi_app


@service(name='almacen', version='v1')
class Almacen:
    class Existencia(Resource, operations=['list', 'get', 'create', 'update', 'delete']):
        sku: str = Field(pk=True, read_only=False)
        cantidad: int = Field(ge=0)
        nota: str = Field(default='')

        @action()
        def reservar(self, cantidad: int) -> 'Existencia': ...  # noqa: F821 -- read by name


EXISTENCIA = contract_of(Almacen).resource('Existencia')


async def reservar(record, cantidad):
    await asyncio.sleep(0)          # another request runs here, as over a network
    if record['cantidad'] < cantidad:
        raise InvalidInput({'cantidad': ['no hay existencias']})
    return {'cantidad': record['cantidad'] - cantidad}


def plain_reservar(record, cantidad):
    if record['cantidad'] < cantidad:
        raise InvalidInput({'cantidad': ['no hay existencias']})
    return {'cantidad': record['cantidad'] - cantidad}


def rec(sku='A', cantidad=10):
    return {'sku': sku, 'cantidad': cantidad, 'nota': ''}


def store(*records):
    return AsyncMemoryStore(EXISTENCIA, records or [rec()])


def handler(the_store=None, **options):
    options.setdefault('actions', {'reservar': reservar})
    return ResourceHandler(EXISTENCIA, the_store or store(), **options)


def run(coroutine):
    return asyncio.run(coroutine)


def request(method, path, body=None, headers=()):
    raw = b'' if body is None else json.dumps(body).encode()
    pairs = list(headers) + ([('Content-Type', 'application/json')] if body is not None else [])
    return Request(method, path, '', Headers(pairs), raw, host='testserver')


@pytest.fixture(autouse=True)
def no_pause(monkeypatch):
    monkeypatch.setattr(handling, '_conflict_pause', lambda attempt: 0.0)


class TestAnAsyncStore:
    def test_every_operation_is_awaited(self):
        served = handler()

        async def main():
            created = await served.acreate({'sku': 'B', 'cantidad': 3})
            changed = await served.aupdate('B', {'cantidad': 4}, partial=True)
            got = await served.aget('B')
            page = await served.alist(handling.Query())
            await served.adelete('B')
            return created, changed, got, page.count
        created, changed, got, count = run(main())
        assert created == {'sku': 'B', 'cantidad': 3, 'nota': ''}
        assert changed['cantidad'] == 4 == got['cantidad']
        assert count == 2
        assert [r['sku'] for r in served.store.records()] == ['A']

    def test_what_it_refuses_is_refused_as_from_a_plain_store(self):
        served = handler()
        with pytest.raises(InvalidInput, match='already exists'):
            run(served.acreate({'sku': 'A', 'cantidad': 1}))
        with pytest.raises(handling.NotFound):
            run(served.aget('Z'))

    def test_thirty_reservations_of_ten_units_at_once_confirm_ten(self):
        served = handler()

        async def one():
            try:
                await served.aact('A', 'reservar', {'cantidad': 1})
                return 'ok'
            except InvalidInput:
                return 'refused'

        async def main():
            return await asyncio.gather(*(one() for _ in range(30)))
        outcomes = run(main())
        assert outcomes.count('ok') == 10 and outcomes.count('refused') == 20
        assert served.store.records()[0]['cantidad'] == 0

    def test_losing_every_race_is_a_409_as_in_a_thread(self):
        class Moving(AsyncMemoryStore):
            async def update(self, pk, values, expected=None):
                raise Conflict('it changed')
        served = handler(Moving(EXISTENCIA, [rec()]))
        served.conflict_retries = 2
        with pytest.raises(Conflict, match='3 attempts'):
            run(served.aact('A', 'reservar', {'cantidad': 1}))

    def test_a_store_may_mix_plain_and_async_methods(self):
        class Mixed(MemoryStore):
            async def get(self, pk):
                return super().get(pk)
        served = handler(Mixed(EXISTENCIA, [rec('A', 2)]))
        assert served.asynchronous == ['Mixed.get', 'the reservar action of Existencia']
        assert run(served.aact('A', 'reservar', {'cantidad': 2}))['cantidad'] == 0

    def test_the_protocol_class_names_the_async_methods(self):
        assert all(handling.is_async(getattr(AsyncStore, name))
                   for name in ('list', 'get', 'create', 'update', 'delete', 'check'))


class TestPlainPartsOnTheLoop:
    def test_a_plain_store_runs_in_threads_while_an_async_action_is_awaited(self):
        threads = set()

        class Watched(MemoryStore):
            def get(self, pk):
                threads.add(threading.get_ident())
                return super().get(pk)

        async def main():
            served = handler(Watched(EXISTENCIA, [rec('A', 2)]))
            await served.aact('A', 'reservar', {'cantidad': 1})
            return threading.get_ident()
        loop_thread = run(main())
        assert threads and loop_thread not in threads

    def test_run_sync_is_how_every_plain_call_reaches_a_thread(self):
        reached = []

        async def run_sync(call):
            reached.append(call)
            return await asyncio.to_thread(call)
        served = handler(MemoryStore(EXISTENCIA, [rec('A', 2)]))
        run(served.aact('A', 'reservar', {'cantidad': 1}, run_sync=run_sync))
        # get, update, and the check of nothing: each one call, each its own hop.
        assert len(reached) >= 2

    def test_a_plain_action_also_works_through_the_async_methods(self):
        served = handler(MemoryStore(EXISTENCIA, [rec('A', 2)]),
                         actions={'reservar': plain_reservar})
        assert served.asynchronous == []
        assert run(served.aact('A', 'reservar', {'cantidad': 2}))['cantidad'] == 0


class TestAsyncHooks:
    def test_an_async_hook_returns_the_values_to_write(self):
        async def al_crear(values):
            await asyncio.sleep(0)
            return dict(values, nota='revisado')
        served = handler(hooks={'create': al_crear})
        assert run(served.acreate({'sku': 'B', 'cantidad': 1}))['nota'] == 'revisado'

    def test_an_async_generator_hook_gets_the_record_and_compensates_a_failed_write(self):
        seen = []

        async def al_crear(values):
            seen.append('reservado')
            try:
                record = yield values
                seen.append(('escrito', record['sku']))
            except BaseException as error:
                await asyncio.sleep(0)
                seen.append(('liberado', type(error).__name__))
                raise
        served = handler(hooks={'create': al_crear})
        run(served.acreate({'sku': 'B', 'cantidad': 1}))
        with pytest.raises(InvalidInput):
            run(served.acreate({'sku': 'B', 'cantidad': 1}))   # check() refuses: no write
        assert seen == ['reservado', ('escrito', 'B')]

        class Failing(AsyncMemoryStore):
            async def create(self, values):
                raise RuntimeError('la base de datos se cayó')
        served = handler(Failing(EXISTENCIA), hooks={'create': al_crear})
        seen.clear()
        with pytest.raises(RuntimeError, match='se cayó'):
            run(served.acreate({'sku': 'C', 'cantidad': 1}))
        # The write's own failure, at the yield; not the loop closing it later.
        assert seen == ['reservado', ('liberado', 'RuntimeError')]

    def test_a_plain_generator_hook_steps_in_a_thread_with_the_attempt(self):
        seen = []

        def al_actualizar(record, changes):
            seen.append((threading.get_ident(), attempt_key('paso')))
            written = yield changes
            seen.append((threading.get_ident(), written['cantidad']))

        async def main():
            served = handler(hooks={'update': al_actualizar})
            await served.aupdate('A', {'cantidad': 5}, partial=True)
            return threading.get_ident()
        loop_thread = run(main())
        assert all(thread != loop_thread for thread, _ in seen)
        assert seen[0][1].endswith('-paso') and seen[1][1] == 5

    def test_an_operation_closed_during_its_write_asks_for_nothing_more(self):
        # What a driver does with an operation it abandons: close it. Every
        # `except BaseException` that would yield an undo has to let it go.
        def al_crear(values):
            try:
                yield values
            except BaseException:
                raise
        for hooks in ({'create': al_crear}, {}):
            served = handler(MemoryStore(EXISTENCIA), actions={'reservar': plain_reservar},
                             hooks=hooks)
            operation = served._create_once({'sku': 'B', 'cantidad': 1}, None, None)
            answer = None
            while True:
                effect = operation.send(answer)
                if isinstance(effect, Call) and effect.function == served.store.create:
                    break           # the write is asked for, and never performed
                answer = _perform(effect)
            operation.close()       # raises nothing, asks for nothing


    def test_an_async_generator_that_yields_twice_is_refused(self):
        async def al_crear(values):
            yield values
            yield values
        with pytest.raises(TypeError, match='yielded twice'):
            run(handler(hooks={'create': al_crear}).acreate({'sku': 'B', 'cantidad': 1}))

    def test_the_keys_and_the_steps_of_the_write_reach_an_async_hook(self):
        seen = []

        async def al_crear(values):
            seen.append((attempt_key('cobro'), request_key('cobro')))
            with_the_write(lambda record, connection: seen.append(('con', record['sku'])))
            if len(seen) == 1:
                raise RuntimeError('the first run fails, and lets the key go')
            return values
        served = handler(hooks={'create': al_crear},
                         idempotency=MemoryIdempotencyStore())
        with pytest.raises(RuntimeError):
            run(served.acreate({'sku': 'B', 'cantidad': 1}, idempotency_key='k1'))
        run(served.acreate({'sku': 'B', 'cantidad': 1}, idempotency_key='k1'))
        (first_attempt, first_request), (second_attempt, second_request) = seen[0], seen[1]
        assert first_request == second_request        # the same request, repeated
        assert first_attempt != second_attempt        # a new run of it
        assert seen[2] == ('con', 'B')


class TestAsyncActionsAndIdempotency:
    def test_an_async_idempotency_store_answers_a_repeat_once(self):
        class Awaited(MemoryIdempotencyStore):
            async def begin(self, key, fingerprint):
                return super().begin(key, fingerprint)

            async def finish(self, key, fingerprint, result):
                super().finish(key, fingerprint, result)

            async def abandon(self, key):
                super().abandon(key)
        served = handler(idempotency=Awaited())
        assert 'Awaited.begin' in served.asynchronous

        async def main():
            first = await served.aact('A', 'reservar', {'cantidad': 1}, idempotency_key='x')
            again = await served.aact('A', 'reservar', {'cantidad': 1}, idempotency_key='x')
            return first, again
        first, again = run(main())
        assert first == again and served.store.records()[0]['cantidad'] == 9

    def test_a_repeat_that_arrives_while_the_first_runs_waits_on_the_loop(self):
        async def slow(record, cantidad):
            await asyncio.sleep(0.05)
            return {'cantidad': record['cantidad'] - cantidad}
        served = handler(actions={'reservar': slow}, idempotency=MemoryIdempotencyStore())
        served.idempotency_wait = 2.0

        async def main():
            return await asyncio.gather(*(served.aact('A', 'reservar', {'cantidad': 1},
                                                      idempotency_key='same')
                                          for _ in range(3)))
        answers = run(main())
        assert answers[0] == answers[1] == answers[2]
        assert served.store.records()[0]['cantidad'] == 9

    def test_an_async_action_on_the_collection_is_awaited(self):
        @service(name='cotizador', version='v1')
        class Cotizador:
            class Pedido(Resource, operations=['get']):
                id: int = Field(pk=True)

                @action(on='collection')
                def limpiar(self) -> None: ...
        ran = []

        async def limpiar():
            await asyncio.sleep(0)
            ran.append(True)
        pedido = contract_of(Cotizador).resource('Pedido')
        served = ResourceHandler(pedido, MemoryStore(pedido), actions={'limpiar': limpiar})
        assert run(served.aact(None, 'limpiar', None)) is None and ran == [True]


class TestTheApp:
    def test_ahandle_serves_a_request_with_async_parts(self):
        app = ContractApp(Almacen, {'Existencia': store()}, anonymous=True,
                          actions={'Existencia': {'reservar': reservar}})
        response = run(app.ahandle(request('POST', '/v1/existencias/A/reservar/',
                                           {'cantidad': 4})))
        assert response.status == 200 and response.data['cantidad'] == 6

    def test_an_async_authenticate_is_awaited(self):
        async def authenticate(req):
            await asyncio.sleep(0)
            return 'tienda'
        app = ContractApp(Almacen, {'Existencia': store()}, authenticate=authenticate,
                          actions={'Existencia': {'reservar': reservar}})
        assert app.asynchronous[0] == 'authenticate'
        assert run(app.ahandle(request('GET', '/v1/existencias/A/'))).status == 200

    def test_handle_refuses_an_app_it_could_not_serve(self):
        app = ContractApp(Almacen, {'Existencia': store()}, anonymous=True,
                          actions={'Existencia': {'reservar': reservar}})
        with pytest.raises(ConfigurationError, match='AsyncMemoryStore.list') as caught:
            app.handle(request('GET', '/v1/existencias/'))
        assert 'asgi_app()' in str(caught.value)

    def test_the_sync_methods_refuse_an_async_part_rather_than_return_a_coroutine(self):
        served = handler(MemoryStore(EXISTENCIA, [rec('A', 2)]))
        with pytest.raises(ConfigurationError, match='reservar'):
            served.act('A', 'reservar', {'cantidad': 1})
        assert served.store.records()[0]['cantidad'] == 2

    def test_an_unexpected_failure_is_a_500_on_the_loop_too(self, caplog):
        class Broken(AsyncMemoryStore):
            async def get(self, pk):
                raise RuntimeError('secret detail')
        app = ContractApp(Almacen, {'Existencia': Broken(EXISTENCIA)}, anonymous=True,
                          actions={'Existencia': {'reservar': reservar}})
        response = run(app.ahandle(request('GET', '/v1/existencias/A/')))
        assert response.status == 500 and 'secret' not in json.dumps(response.data)


class TestTheDoors:
    def test_asgi_awaits_an_app_with_async_parts(self):
        app = asgi_app(Almacen, {'Existencia': store()}, anonymous=True,
                       actions={'Existencia': {'reservar': reservar}})
        call = asgi_call(app)
        status, _, body = run(call('POST', '/v1/existencias/A/reservar/', '',
                                   {'Content-Type': 'application/json'},
                                   json.dumps({'cantidad': 3}).encode()))
        assert status == 200 and json.loads(body)['cantidad'] == 7

    def test_asgi_serves_an_app_without_any_in_one_thread_as_before(self):
        threads = []

        class Watched(MemoryStore):
            # Served whole in one thread, the request is not on the loop:
            # served on it, each call would be, in a thread of its own.
            def get(self, pk):
                threads.append((threading.get_ident(), on_loop()))
                return super().get(pk)

            def update(self, pk, values, expected=None):
                threads.append((threading.get_ident(), on_loop()))
                return super().update(pk, values, expected)
        app = asgi_app(Almacen, {'Existencia': Watched(EXISTENCIA, [rec('A', 2)])},
                       anonymous=True, actions={'Existencia': {'reservar': plain_reservar}})
        run(asgi_call(app)('POST', '/v1/existencias/A/reservar/', '',
                           {'Content-Type': 'application/json'}, b'{"cantidad": 1}'))
        assert len(threads) == 2 and len(set(threads)) == 1 and threads[0][1] is False

    def test_wsgi_refuses_to_start_with_async_parts(self):
        with pytest.raises(ConfigurationError, match='wsgi_app()') as caught:
            wsgi_app(Almacen, {'Existencia': store()}, anonymous=True,
                     actions={'Existencia': {'reservar': reservar}})
        assert 'AsyncMemoryStore.get' in str(caught.value)
        assert 'the reservar action of Existencia' in str(caught.value)

    @pytest.mark.flask      # CI's Flask job runs it (ADR-035)
    def test_flask_refuses_to_start_with_async_parts(self):
        from remote_framework.flask import contract_blueprint
        with pytest.raises(ConfigurationError, match='contract_blueprint'):
            contract_blueprint(Almacen, {'Existencia': MemoryStore(EXISTENCIA)},
                               anonymous=True, actions={'Existencia': {'reservar': reservar}})

    def test_grpc_refuses_to_start_with_async_parts(self):
        pytest.importorskip('grpc')
        from remote_framework.grpc_server import grpc_handlers
        with pytest.raises(ConfigurationError, match='grpc_server'):
            grpc_handlers(Almacen, {'Existencia': MemoryStore(EXISTENCIA)},
                              anonymous=True, actions={'Existencia': {'reservar': reservar}})


    def test_drf_refuses_to_start_with_async_parts(self):
        from remote_framework.conformance import Catalogo
        from remote_framework.server import serve
        from tests.serverapp.models import Producto as Tabla

        async def cerrar(record, motivo=''):
            return {'estado': 'cerrado'}
        from django.core.exceptions import ImproperlyConfigured
        from django.test import override_settings
        with override_settings(USE_TZ=True), \
                pytest.raises(ImproperlyConfigured, match='no event loop'):
            serve(Catalogo, actions={'Producto': {'cerrar': cerrar, 'destino': cerrar,
                                                  'contar': cerrar}},
                  Producto=Tabla.objects.all())


class TestTheFake:
    def test_the_async_client_reaches_an_async_action(self):
        pytest.importorskip('httpcore')
        with fake(Almacen, seed={'Existencia': [rec('A', 5)]},
                  actions={'Existencia': {'reservar': reservar}}) as served:
            client = served.async_client()

            async def main():
                return await client.Existencia.aact('reservar', 'A', cantidad=2)
            run(main())
            assert served.Existencia.records()[0]['cantidad'] == 3

    def test_the_sync_client_is_refused_by_an_async_fake(self):
        from remote_framework.exceptions import RemoteConnectionError
        with fake(Almacen, actions={'Existencia': {'reservar': reservar}}) as served:
            with pytest.raises(RemoteConnectionError, match='asynchronous'):
                served.client().Existencia.objects.all().count()


@pytest.fixture
def undo_steps():
    before = dict(saga._STEPS)
    journal = saga.InMemoryUndoJournal()
    saga._JOURNALS[''] = journal
    yield journal
    saga._STEPS.clear()
    saga._STEPS.update(before)
    saga._JOURNALS.pop('', None)


class TestAsyncUndos:
    def test_an_async_undo_runs_when_the_write_fails(self, undo_steps):
        undone = []

        async def still_needed(sku):
            return True

        @saga.undo_step('liberar-async', still_needed=still_needed)
        async def liberar(sku):
            await asyncio.sleep(0)
            undone.append(sku)

        async def al_crear(values):
            await saga.aundo_later('liberar-async', sku=values['sku'])
            return values

        class Failing(AsyncMemoryStore):
            async def create(self, values):
                raise RuntimeError('caída')
        served = handler(Failing(EXISTENCIA), hooks={'create': al_crear})
        with pytest.raises(RuntimeError):
            run(served.acreate({'sku': 'B', 'cantidad': 1}))
        assert undone == ['B'] and undo_steps.pending() == {}

    def test_a_committed_write_forgets_its_async_undo(self, undo_steps):
        @saga.undo_step('liberar-ok', still_needed=lambda sku: True)
        async def liberar(sku):
            raise AssertionError('not to be run')

        def al_crear(values):
            saga.undo_later('liberar-ok', sku=values['sku'])
            return values
        run(handler(hooks={'create': al_crear}).acreate({'sku': 'B', 'cantidad': 1}))
        assert undo_steps.pending() == {}

    def test_recording_an_async_undo_without_a_loop_is_refused_before_the_step(self, undo_steps):
        @saga.undo_step('liberar-sin-bucle', still_needed=lambda sku: True)
        async def liberar(sku):
            pass
        taken = []

        def al_crear(values):
            saga.undo_later('liberar-sin-bucle', sku=values['sku'])
            taken.append('reserva')
            return values
        served = handler(MemoryStore(EXISTENCIA), actions={'reservar': plain_reservar},
                         hooks={'create': al_crear})
        with pytest.raises(ConfigurationError, match='event loop'):
            served.create({'sku': 'B', 'cantidad': 1})
        assert taken == [] and undo_steps.pending() == {}

    def test_areconcile_awaits_what_reconcile_refuses(self, undo_steps):
        undone = []

        async def still_needed(sku):
            return sku != 'confirmado'

        @saga.undo_step('liberar-tarde', still_needed=still_needed)
        async def liberar(sku):
            undone.append(sku)
        for sku in ('B', 'confirmado'):
            undo_steps.add(sku, {'step': 'liberar-tarde', 'arguments': {'sku': sku},
                                 'recorded': 0, 'tries': 0})
        with pytest.raises(ConfigurationError, match='areconcile'):
            saga.reconcile()
        assert saga.reconcile(dry_run=True).waiting == 2
        result = run(saga.areconcile())
        assert (result.undone, result.not_needed) == (1, 1) and undone == ['B']

    def test_the_command_awaits_async_undos(self, undo_steps, capsys):
        from remote_framework.cli import main

        @saga.undo_step('liberar-cli', still_needed=lambda sku: True)
        async def liberar(sku):
            pass
        undo_steps.add('e1', {'step': 'liberar-cli', 'arguments': {'sku': 'B'},
                              'recorded': 0, 'tries': 0})
        assert main(['reconcile', '--older-than', '0']) == 0
        assert 'undone: 1' in capsys.readouterr().out
