"""``@action(batch=)``: an action run on many records in one request, or on none.

What a batch of any kind promises is in ``test_batch.py``; here is what an
action adds: one implementation, written for one record, a key no record has
that refuses the whole batch, and an answer for each.
"""
import asyncio
import dataclasses

import pytest

from remote_framework import (
    DomainError,
    Field,
    Message,
    Resource,
    action,
    attempt_key,
    contract_of,
    request_context,
    request_key,
    service,
    with_the_write,
)
from remote_framework.context import calling_as, current_context
from remote_framework.exceptions import (
    ConfigurationError,
    ContractError,
    InvalidFilter,
    RemoteNotFound,
    RemoteUnavailable,
    RemoteValidationError,
)
from remote_framework.handler import (
    AsyncMemoryStore,
    BusinessError,
    InvalidInput,
    MemoryStore,
    NotAllowed,
    NotAuthenticated,
    NotFound,
    ResourceHandler,
    Store,
)
from remote_framework.idempotency import MemoryIdempotencyStore
from remote_framework.testing import fake


class OutOfStock(DomainError, status=409):
    left: int


class Quote(Message):
    total: int


@service(name='inventory', version='v1')
class Inventory:
    class Stock(Resource, operations=['list', 'get']):
        sku: str = Field(pk=True, read_only=False)
        owner: int
        available: int

        @action(batch=3, errors=[OutOfStock], idempotent=True)
        def reserve(self, quantity: int = Field(ge=1), pin: str | None = Field(
                default=None, write_only=True)) -> 'Inventory.Stock': ...

        @action(batch=3)
        def quote(self, quantity: int) -> Quote: ...

        @action(batch=3)
        def touch(self) -> None: ...

        @action()
        def alone(self, quantity: int) -> 'Inventory.Stock': ...

        @action()
        def silent(self) -> None: ...

        @action(on='collection')
        def recount(self) -> None: ...


STOCK = contract_of(Inventory.Stock)
ROWS = [{'sku': sku, 'owner': owner, 'available': n}
        for sku, owner, n in (('a', 7, 10), ('b', 7, 20), ('c', 8, 30))]


def reserve(record, quantity, pin=None):
    if quantity > record['available']:
        raise OutOfStock(f"only {record['available']} left", left=record['available'])
    return {'available': record['available'] - quantity}


ACTIONS = {'reserve': reserve, 'alone': reserve,
           'quote': lambda record, quantity: Quote(total=record['available'] * quantity),
           'touch': lambda record: None, 'silent': lambda record: {'available': 0},
           'recount': lambda: None}


def handler(store=None, actions=None, **options):
    return ResourceHandler(STOCK, store or MemoryStore(STOCK, ROWS),
                           actions={**ACTIONS, **(actions or {})}, **options)


def body(**quantities):
    return {'records': [{'sku': sku, 'quantity': n} for sku, n in quantities.items()]}


def left(served):
    return [record['available'] for record in served.store.records()]


class TestTheContract:
    @pytest.mark.parametrize('batch', [1, 0, 1001, True, '9'])
    def test_a_size_that_is_no_size_is_refused(self, batch):
        with pytest.raises(ContractError, match='from 2 to 1000'):
            class Bad(Resource, operations=['get']):
                id: int = Field(pk=True)

                @action(batch=batch)
                def close(self) -> None: ...

    def test_one_on_the_collection_takes_none(self):
        with pytest.raises(ContractError, match='this one runs on none'):
            class Bad(Resource, operations=['get']):
                id: int = Field(pk=True)

                @action(on='collection', batch=5)
                def close(self) -> None: ...

    def test_a_parameter_with_the_name_of_the_key_is_refused(self):
        with pytest.raises(ContractError, match="has a parameter with that name"):
            class Bad(Resource, operations=['get']):
                number: int = Field(pk=True)

                @action(batch=5)
                def move(self, number: int) -> None: ...

    def test_an_action_with_the_name_the_client_uses_is_refused(self):
        with pytest.raises(ContractError, match="calls 'close' on many records by"):
            class Bad(Resource, operations=['get']):
                id: int = Field(pk=True)

                @action(batch=5)
                def close(self) -> None: ...

                @action()
                def bulk_close(self) -> None: ...


class TestAllOrNone:
    def test_each_record_after_it_in_the_order_asked(self):
        served = handler()
        answer = served.batch('reserve', body(b=5, a=1))
        assert [(r['sku'], r['available']) for r in answer['records']] == [('b', 15), ('a', 9)]
        assert left(served) == [9, 15, 30]

    def test_one_that_refuses_leaves_the_others_as_they_were(self):
        served = handler()
        with pytest.raises(BusinessError, match='^record 1: only 20 left$'):
            served.batch('reserve', body(a=1, b=99))
        assert left(served) == [10, 20, 30]

    def test_a_key_no_record_has_is_a_404_that_says_which(self):
        served = handler()
        with pytest.raises(NotFound, match='^record 1: '):
            served.batch('reserve', body(a=1, zz=1))
        assert left(served) == [10, 20, 30]

    def test_every_record_is_judged_before_the_action_runs(self):
        ran = []
        served = handler(actions={'reserve': lambda *a, **k: ran.append(a)})
        with pytest.raises(InvalidInput) as caught:
            served.batch('reserve', {'records': [
                {'sku': 'a', 'quantity': 0}, {'quantity': 1},
                {'sku': 'b', 'quantity': 1, 'colour': 1}]})
        assert sorted(caught.value.errors) == [
            'record 0: quantity', 'record 1: sku', 'record 2: colour']
        with pytest.raises(InvalidInput, match='record 0'):
            served.batch('reserve', {'records': [7]})
        assert ran == []

    def test_the_same_record_twice_is_refused(self):
        with pytest.raises(InvalidInput) as caught:
            handler().batch('reserve', {'records': [{'sku': 'a', 'quantity': 6}] * 2})
        assert caught.value.errors == {
            'record 1: sku': ['also the key of record 0: name each once']}

    def test_a_body_that_is_no_batch_is_refused(self):
        for bad in ([], {}, {'records': []}, {'keys': ['a']}, {**body(a=1), 'force': True}):
            with pytest.raises(InvalidInput):
                handler().batch('reserve', bad)
        with pytest.raises(InvalidInput, match='this one holds 4'):
            handler().batch('reserve', body(a=1, b=1, c=1, d=1))

    def test_what_it_answers_is_what_the_action_does(self):
        served = handler()
        assert served.batch('quote', body(b=2, a=3)) == {
            'answers': [{'total': 40}, {'total': 30}]}
        assert served.batch('touch', {'records': [{'sku': 'a'}]}) is None
        assert left(served) == [10, 20, 30]

    def test_changes_beside_a_message_are_stored(self):
        served = handler(actions={
            'quote': lambda record, quantity: ({'available': 1}, Quote(total=quantity))})
        assert served.batch('quote', body(a=3)) == {'answers': [{'total': 3}]}
        assert left(served) == [1, 20, 30]

    def test_an_action_that_edits_the_record_it_is_given_changes_nothing_by_it(self):
        def meddling(record, quantity, pin=None):
            record['available'] = 0
        served = handler(actions={'reserve': meddling})
        assert served.batch('reserve', body(a=1))['records'][0]['available'] == 10
        assert left(served) == [10, 20, 30]


class TestWhoMayRunIt:
    def test_the_callers_of_the_action_are_those_of_its_batch(self):
        guarded = dataclasses.replace(STOCK, actions=[
            dataclasses.replace(act, callers=('orders',)) if act.name == 'reserve' else act
            for act in STOCK.actions])
        served = ResourceHandler(guarded, MemoryStore(guarded, ROWS), actions=ACTIONS)
        with pytest.raises(NotAuthenticated):
            served.batch('reserve', body(a=1))
        with calling_as('gateway'), pytest.raises(NotAllowed):
            served.batch('reserve', body(a=1))
        with calling_as('orders'):
            assert served.batch('reserve', body(a=1))

    def test_a_record_of_somebody_else_is_one_that_does_not_exist(self, settings):
        settings.REMOTE_MODEL_TRUST_IDENTITY_HEADERS = True
        with fake(Inventory, seed={'Stock': ROWS}, actions={'Stock': ACTIONS},
                  scopes={'Stock': {'owner': lambda: current_context().user_id}}) as served, \
                request_context(user_id='7'):
            stock = served.client().Stock
            with pytest.raises(RemoteNotFound) as theirs:
                stock.bulk_reserve([{'sku': 'a', 'quantity': 1}, {'sku': 'c', 'quantity': 1}])
            with pytest.raises(RemoteNotFound) as nobodys:
                stock.bulk_reserve([{'sku': 'a', 'quantity': 1}, {'sku': 'z', 'quantity': 1}])
            assert str(theirs.value) == str(nobodys.value)
            assert [r['available'] for r in served.Stock.store.records()] == [10, 20, 30]


class TestTheImplementation:
    def test_each_record_has_keys_of_its_own_and_a_repeat_has_the_same(self):
        keys = []

        def noting(record, quantity, pin=None):
            keys.append((attempt_key('x'), request_key()))
        served = handler(actions={'reserve': noting})
        served.batch('reserve', body(a=1, b=1), 'k')
        served.batch('reserve', body(a=1, b=1), 'k')
        assert len({attempt for attempt, _ in keys}) == 4
        assert keys[0][1] != keys[1][1]
        assert [request for _, request in keys[:2]] == [request for _, request in keys[2:]]

    def test_a_batch_that_lost_a_race_decides_again_on_every_record(self):
        class Racing(MemoryStore):
            lost = False

            def write_many(self, writes):
                if not self.lost:
                    self.lost = True
                    self.update('b', {'available': 5})
                return super().write_many(writes)
        served = handler(Racing(STOCK, ROWS))
        served.batch('reserve', body(a=1, b=5))
        assert left(served) == [9, 0, 30]
        served = handler(Racing(STOCK, ROWS))
        with pytest.raises(BusinessError, match='only 5 left'):
            served.batch('reserve', body(a=1, b=6))
        assert left(served) == [10, 5, 30]

    def test_a_step_with_the_write_that_fails_takes_the_whole_batch_back(self):
        def stepping(record, quantity, pin=None):
            def step(stored, connection):
                if stored['sku'] == 'b':
                    raise NotAllowed('the ledger is closed')
            with_the_write(step)
            return reserve(record, quantity)
        served = handler(actions={'reserve': stepping})
        with pytest.raises(NotAllowed, match='the ledger is closed'):
            served.batch('reserve', body(a=1, b=1))
        assert left(served) == [10, 20, 30]

    def test_an_answer_that_is_no_changes_is_said(self):
        with pytest.raises(TypeError, match='the reserve action returned str'):
            handler(actions={'reserve': lambda *a, **k: 'ok'}).batch('reserve', body(a=1))

    def test_an_async_one_and_its_store_serve_it_on_a_loop(self):
        async def slowly(record, quantity, pin=None):
            await asyncio.sleep(0)
            return reserve(record, quantity)
        served = handler(AsyncMemoryStore(STOCK, ROWS), {'reserve': slowly})
        assert 'AsyncMemoryStore.write_many' in served.asynchronous
        answer = asyncio.run(served.abatch('reserve', body(a=1, b=1)))
        assert [r['available'] for r in answer['records']] == [9, 19]

    def test_a_dependency_that_is_down_is_said_as_from_one_record(self):
        def calling(record, quantity, pin=None):
            raise RemoteUnavailable('payments is down')
        with fake(Inventory, seed={'Stock': ROWS},
                  actions={'Stock': {**ACTIONS, 'reserve': calling}}) as served:
            with pytest.raises(RemoteUnavailable) as caught:
                served.client().Stock.bulk_reserve([{'sku': 'a', 'quantity': 1}])
            with pytest.raises(RemoteUnavailable) as single:
                served.client().Stock.reserve('a', quantity=1)
        assert caught.value.status_code == single.value.status_code


class TestTheWrites:
    def test_they_reach_the_store_by_key_and_come_back_as_asked(self):
        order = []

        class Watching(MemoryStore):
            def write_many(self, writes):
                order.append([write.pk for write in writes])
                return super().write_many(writes)
        served = handler(Watching(STOCK, ROWS))
        answer = served.batch('reserve', body(c=1, a=1, b=1))
        # Two batches over the same rows in opposite orders would otherwise each
        # hold the one the other waits for.
        assert order == [['a', 'b', 'c']]
        assert [r['sku'] for r in answer['records']] == ['c', 'a', 'b']

    def test_only_the_records_that_change_are_written(self):
        order = []

        class Watching(MemoryStore):
            def write_many(self, writes):
                order.append([write.pk for write in writes])
                return super().write_many(writes)
        some = {'reserve': lambda record, quantity, pin=None: (
            {'available': 0} if record['sku'] == 'b' else None)}
        answer = handler(Watching(STOCK, ROWS), some).batch('reserve', body(a=1, b=1))
        assert order == [['b']]
        assert [r['available'] for r in answer['records']] == [10, 0]

    def test_a_store_that_writes_one_at_a_time_cannot_serve_it(self):
        class Alone(Store):
            def update(self, pk, values, expected=None): ...

        with pytest.raises(ConfigurationError, match='reserve, quote, touch'):
            handler(Alone())


class TestARepeat:
    def test_the_batch_is_answered_once(self):
        served = handler(idempotency=MemoryIdempotencyStore())
        first = served.batch('reserve', body(a=1, b=1), 'k')
        assert served.batch('reserve', body(a=1, b=1), 'k') == first
        assert left(served) == [9, 19, 30]

    def test_one_that_answers_nothing_is_too(self):
        runs = []
        served = handler(idempotency=MemoryIdempotencyStore(),
                         actions={'touch': lambda record: runs.append(record['sku'])})
        for _ in range(2):
            assert served.batch('touch', {'records': [{'sku': 'a'}]}, 'k') is None
        assert runs == ['a']


class TestTheClient:
    @pytest.fixture
    def served(self):
        with fake(Inventory, seed={'Stock': ROWS}, actions={'Stock': ACTIONS}) as served:
            yield served

    def paths(self, served):
        return [call.path.rsplit('/v1/', 1)[1] for call in served.calls]

    def many(self, *skus):
        return [{'sku': sku, 'quantity': 1} for sku in skus]

    def test_every_way_to_call_it_is_the_same(self, served):
        stock = served.client().Stock
        for call in (stock.bulk_reserve, lambda items: stock.bulk_act('reserve', items),
                     lambda items: stock.objects.bulk_act('reserve', items)):
            assert [r.sku for r in call(self.many('b', 'a'))] == ['b', 'a']
        assert self.paths(served) == ['stocks/_batch_reserve/'] * 3
        assert left(served.Stock) == [7, 17, 30]

    def test_it_sends_as_many_together_as_the_contract_takes(self, served):
        stock = served.client().Stock
        assert len(stock.bulk_reserve(self.many('a', 'b', 'c'), batch_size=2)) == 3
        assert [len(call.body['records']) for call in served.calls] == [2, 1]
        assert stock.bulk_reserve([]) == []

    def test_an_idempotent_one_goes_under_a_key_of_its_own(self, served):
        stock = served.client().Stock
        stock.bulk_reserve(self.many('a'))
        stock.bulk_reserve(self.many('a', 'b', 'c'), batch_size=2, idempotency_key='o-1')
        stock.bulk_quote(self.many('a'))
        keys = [{k.lower(): v for k, v in call.headers.items()}.get('idempotency-key')
                for call in served.calls]
        assert keys[0] and keys[1] != keys[2] and keys[1].startswith('o-1')
        assert keys[3] is None

    def test_what_comes_back(self, served):
        stock = served.client().Stock
        assert [quote.total for quote in stock.bulk_quote(self.many('b', 'a'))] == [20, 10]
        assert stock.bulk_touch([{'sku': 'a'}]) is None
        assert stock.bulk_silent([{'sku': 'a'}]) is None

    def test_the_error_it_lists_arrives_with_its_details(self, served):
        with pytest.raises(OutOfStock, match='^record 1: only 20 left$') as caught:
            served.client().Stock.bulk_reserve([*self.many('a'), {'sku': 'b', 'quantity': 99}])
        assert caught.value.left == 20

    def test_what_is_wrong_with_any_is_said_before_the_first_request(self, served):
        stock = served.client().Stock
        with pytest.raises(InvalidFilter, match='^record 1: .*its sku says which'):
            stock.bulk_reserve([*self.many('a'), {'quantity': 1}])
        with pytest.raises(InvalidFilter, match='^record 0: .*colour'):
            stock.bulk_reserve([{'sku': 'a', 'quantity': 1, 'colour': 1}])
        with pytest.raises(RemoteValidationError) as caught:
            stock.bulk_reserve([*self.many('a'), {'sku': 'b', 'quantity': 0}])
        assert list(caught.value.error_dict) == ['record 1: quantity']
        with pytest.raises(TypeError, match='runs on the collection'):
            stock.bulk_act('recount', [{}])
        with pytest.raises(InvalidFilter):
            stock.bulk_act('nothing', [{}])
        with pytest.raises(AttributeError):
            stock.bulk_recount([])
        with pytest.raises(ValueError, match='at least one'):
            stock.bulk_reserve(self.many('a'), batch_size=0)
        assert served.calls == []

    def test_without_batch_each_record_is_a_request(self, served):
        stock = served.client().Stock
        answers = stock.bulk_alone(self.many('b', 'a'), idempotency_key='k')
        assert [(r.sku, r.available) for r in answers] == [('b', 19), ('a', 9)]
        assert self.paths(served) == ['stocks/b/alone/', 'stocks/a/alone/']
        keys = [{k.lower(): v for k, v in call.headers.items()}['idempotency-key']
                for call in served.calls]
        assert len(set(keys)) == 2 and all(key.startswith('k') for key in keys)

    def test_awaited(self, served):
        async def scenario():
            stock = served.async_client().Stock
            return (await stock.abulk_reserve(self.many('b', 'a')),
                    await stock.objects.abulk_act('alone', self.many('c')),
                    await stock.abulk_touch([{'sku': 'a'}]))
        together, apart, nothing = asyncio.run(scenario())
        assert [r.available for r in together] == [19, 9]
        assert [r.available for r in apart] == [29]
        assert nothing is None


class TestTheDocument:
    def test_it_reads_back_as_the_same_contract_and_is_valid(self):
        validator = pytest.importorskip('openapi_spec_validator')
        from remote_framework.openapi import from_openapi, to_openapi
        spec = contract_of(Inventory)
        document = to_openapi(spec)
        validator.validate(document)
        assert from_openapi(document) == spec
        assert set(document['paths']['/v1/stocks/_batch_touch/']['post']['responses']) >= {'204'}
