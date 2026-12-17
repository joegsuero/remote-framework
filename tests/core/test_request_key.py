"""What a hook knows of the request it serves (P-06, ADR-044).

The create hook of a production order service knew neither the id the
store would give the order nor the request's ``Idempotency-Key``, and the
app made up a reference column to tie a charge to its order. Now
``request_key()`` names the request, the same on its repeats, and a
generator hook gets the record as stored back from its ``yield``.
"""
import pytest

import remote_framework
from remote_framework import Field, Resource, action, contract_of
from remote_framework.handler import (
    MemoryStore,
    ResourceHandler,
    attempt_key,
    request_key,
)
from remote_framework.idempotency import MemoryIdempotencyStore


class Pedido(Resource, operations=['get', 'create', 'update', 'delete']):
    id: int = Field(pk=True)
    cliente: str
    referencia: str = Field(default='')
    estado: str = Field(default='nuevo')

    @action()
    def confirmar(self) -> 'Pedido': ...  # noqa: F821 -- read by name


PEDIDO = contract_of(Pedido)


def served(hooks=None, actions=None, idempotency=True):
    return ResourceHandler(PEDIDO, MemoryStore(PEDIDO, []), hooks=hooks or {},
                           actions=actions or {'confirmar': lambda record: {}},
                           idempotency=MemoryIdempotencyStore() if idempotency else None)


def keyed():
    seen = []

    def al_crear(values):
        seen.append((request_key(), request_key('cobro'), attempt_key('cobro')))
        return values
    return seen, served({'create': al_crear})


class TestRequestKey:
    def test_a_repeat_with_the_same_key_and_caller_gets_the_same_one(self):
        seen, handler = keyed()
        # The hook fails the first time; the repeat runs it again.
        handler.hooks['create'] = failing_once(handler.hooks['create'])
        with pytest.raises(RuntimeError):
            handler.create({'cliente': 'ana'}, idempotency_key='k-1', caller='tienda')
        handler.create({'cliente': 'ana'}, idempotency_key='k-1', caller='tienda')

        (first, first_step, first_attempt), (again, again_step, again_attempt) = seen
        assert first == again and first_step == again_step == f'{first}-cobro'
        assert first_attempt != again_attempt, 'attempt_key is still new on every run'

    def test_another_key_or_caller_gets_another_one(self):
        seen, handler = keyed()
        handler.create({'cliente': 'ana'}, idempotency_key='k-1', caller='tienda')
        handler.create({'cliente': 'ana'}, idempotency_key='k-2', caller='tienda')
        handler.create({'cliente': 'ana'}, idempotency_key='k-1', caller='caja')

        assert len({request for request, _, _ in seen}) == 3

    def test_the_clients_key_never_appears_in_it(self):
        seen, handler = keyed()
        handler.create({'cliente': 'ana'}, idempotency_key='secreto-del-cliente',
                       caller='tienda')
        assert 'secreto' not in seen[0][0]

    def test_without_a_key_it_is_the_attempts_own(self):
        seen, handler = keyed()
        handler.create({'cliente': 'ana'})
        handler.create({'cliente': 'ana'})

        (first, _, attempt), (again, _, _) = seen
        assert first != again and attempt == f'{first}-cobro'

    def test_a_key_with_no_store_to_keep_it_still_names_the_request(self):
        seen = []

        def al_crear(values):
            seen.append(request_key())
            return values
        handler = served({'create': al_crear}, idempotency=False)
        handler.create({'cliente': 'ana'}, idempotency_key='k-1', caller='tienda')
        handler.create({'cliente': 'ana'}, idempotency_key='k-1', caller='tienda')

        assert seen[0] == seen[1]

    def test_an_action_gets_it_too(self):
        seen = []

        def confirmar(record):
            seen.append(request_key())
            return {'estado': 'confirmado'}
        handler = served(actions={'confirmar': confirmar})
        created = handler.create({'cliente': 'ana'})
        handler.act(str(created['id']), 'confirmar', {}, idempotency_key='k-9', caller='tienda')
        handler.act(str(created['id']), 'confirmar', {}, idempotency_key='k-9', caller='tienda')

        # The repeat is answered from the stored answer: the action ran once.
        assert len(seen) == 1

    def test_outside_a_write_it_says_where_it_belongs(self):
        with pytest.raises(RuntimeError, match='from a hook or an action'):
            request_key()

    def test_it_is_public(self):
        assert remote_framework.request_key is request_key
        assert remote_framework.with_the_write is remote_framework.handler.with_the_write


def failing_once(hook):
    calls = []

    def wrapped(values):
        result = hook(values)
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError('the payment service timed out')
        return result
    return wrapped


class TestTheHookGetsTheRecordAsStored:
    def test_record_equals_yield_values_gives_the_id_the_store_gave(self):
        stored = []

        def al_crear(values):
            record = yield values
            stored.append(record)
        handler = served({'create': al_crear})

        answer = handler.create({'cliente': 'ana'})

        assert stored == [{'id': answer['id'], 'cliente': 'ana', 'referencia': '',
                           'estado': 'nuevo'}]

    def test_an_update_hook_gets_the_record_after_the_write(self):
        stored = []

        def al_cambiar(record, values):
            written = yield values
            stored.append(written['estado'])
        handler = served({'update': al_cambiar})
        created = handler.create({'cliente': 'ana'})

        handler.update(str(created['id']), {'estado': 'pagado'}, partial=True)

        assert stored == ['pagado']

    def test_a_hook_that_ignores_it_works_as_before(self):
        after = []

        def al_crear(values):
            yield values
            after.append(True)
        served({'create': al_crear}).create({'cliente': 'ana'})
        assert after == [True]
