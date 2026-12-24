"""How many requests each caller may make: the limits, the count and the stores.

What each door does with them is in ``tests/integration/test_rate_limits.py``.
"""
import asyncio
import logging
import os
import threading
import time
import uuid

import pytest
from django.test import override_settings

from remote_framework import Field, Resource, service
from remote_framework.asgi import asgi_app
from remote_framework.config import settings_from_env
from remote_framework.exceptions import ConfigurationError
from remote_framework.handler import MemoryStore
from remote_framework.limits import Limiter, MemoryRateLimitStore, limiter_for, read_limits
from remote_framework.serving import ContractApp, Headers, Request
from remote_framework.testing import fake
from remote_framework.wsgi import wsgi_app


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def store(clock):
    return MemoryRateLimitStore(clock=clock)


class TestTheCount:
    def test_a_burst_goes_in_and_then_the_steady_pace(self, store, clock):
        assert [store.take('a', 4, 1) for _ in range(4)] == [0, 0, 0, 0]
        assert store.take('a', 4, 1) == pytest.approx(0.25)

        clock.now += 0.25
        assert store.take('a', 4, 1) == 0
        assert store.take('a', 4, 1) == pytest.approx(0.25)

    def test_asking_while_refused_does_not_put_the_next_one_off(self, store, clock):
        for _ in range(4):
            store.take('a', 4, 1)
        for _ in range(50):
            assert store.take('a', 4, 1) > 0
        clock.now += 0.25
        assert store.take('a', 4, 1) == 0

    def test_never_twice_as_many_across_the_end_of_a_second(self, store, clock):
        clock.now = 1000.9
        assert sum(store.take('a', 100, 1) == 0 for _ in range(200)) == 100
        clock.now = 1001.1
        assert sum(store.take('a', 100, 1) == 0 for _ in range(200)) == 20

    def test_a_quiet_caller_saves_up_one_burst_and_no_more(self, store, clock):
        store.take('a', 4, 1)
        clock.now += 3600
        assert sum(store.take('a', 4, 1) == 0 for _ in range(20)) == 4

    def test_each_key_has_its_own(self, store):
        assert store.take('a', 1, 60) == 0 and store.take('a', 1, 60) == pytest.approx(60)
        assert store.take('b', 1, 60) == 0

    def test_it_forgets_whom_it_owes_nothing(self, clock):
        store = MemoryRateLimitStore(clock=clock, max_entries=3)
        for name in 'abc':
            store.take(name, 1, 1)
        clock.now += 5
        store.take('d', 1, 1)
        assert set(store._paid) == {'d'}

    def test_two_threads_never_share_one_place(self, store):
        class Slow(dict):
            def get(self, *args):
                value = super().get(*args)
                time.sleep(0.001)       # another thread runs between the read and the write
                return value
        store._paid, let_in = Slow(), []

        def ask():
            for _ in range(10):
                if store.take('a', 20, 3600) == 0:
                    let_in.append(1)
        threads = [threading.Thread(target=ask) for _ in range(8)]
        [t.start() for t in threads], [t.join() for t in threads]
        assert len(let_in) == 20


class TestTheSetting:
    def test_one_for_all_or_one_for_each(self):
        assert {k: (v.count, v.period) for k, v in read_limits('100/s').items()} == {
            '*': (100, 1)}
        assert {k: (v.count, v.period) for k, v in read_limits(
            {'*': '10 / m', 'reports': '5/h', 'jobs': '7/d'}).items()} == {
                '*': (10, 60), 'reports': (5, 3600), 'jobs': (7, 86400)}

    @pytest.mark.parametrize('wrong', ['100', '0/s', '100/w', '-1/s', 'fast', {'reports': 100},
                                       {'reports': None}, ['100/s'], 100])
    def test_what_is_not_a_limit_refuses_to_start(self, wrong):
        with pytest.raises(ConfigurationError, match='rate limit'):
            limiter_for('shop', wrong)

    def test_without_one_nobody_is_limited(self):
        assert limiter_for('shop', True) is None
        assert limiter_for('shop', False) is None
        with override_settings(REMOTE_MODEL_RATE_LIMITS='1/s'):
            assert limiter_for('shop', True).limits['*'].count == 1
            assert limiter_for('shop', False) is None

    def test_from_the_environment(self):
        assert settings_from_env({'REMOTE_MODEL_RATE_LIMITS': '100/s'}) == {
            'REMOTE_MODEL_RATE_LIMITS': '100/s'}
        assert settings_from_env({'REMOTE_MODEL_RATE_LIMITS': '{"*": "5/s"}'}) == {
            'REMOTE_MODEL_RATE_LIMITS': {'*': '5/s'}}

    def test_a_store_that_counts_nothing_refuses_to_start(self):
        with override_settings(REMOTE_MODEL_RATE_LIMIT_STORE='builtins.object'), \
                pytest.raises(ConfigurationError, match='no take'):
            limiter_for('shop', '1/s')


@service(name='shop', version='v1')
class Shop:
    class Order(Resource, operations=['list', 'get', 'create']):
        id: int = Field(pk=True)
        note: str = Field(default='')


def served(limits, **options):
    app = ContractApp(Shop, {'Order': MemoryStore(Shop.Order)}, limits=limits,
                      authenticate=lambda request: request.headers.get('who'), **options)

    def ask(who=None, path='/v1/orders/', method='GET', body=b''):
        headers = Headers([('content-type', 'application/json')]
                          + ([('who', who)] if who else []))
        return app.handle(Request(method=method, path=path, headers=headers, body=body))
    ask.app = app
    return ask


class TestWhoIsLimited:
    def test_one_that_calls_too_much_does_not_take_it_from_another(self):
        ask = served('2/h')
        assert [ask('reports').status for _ in range(3)] == [200, 200, 429]
        assert ask('gateway').status == 200

    def test_one_with_a_limit_of_its_own_and_the_rest(self):
        ask = served({'*': '1/h', 'reports': '3/h'})
        assert [ask('reports').status for _ in range(4)] == [200, 200, 200, 429]
        assert [ask('gateway').status for _ in range(2)] == [200, 429]

    def test_with_no_star_only_the_named_ones(self):
        ask = served({'reports': '1/h'})
        assert [ask('reports').status for _ in range(2)] == [200, 429]
        assert {ask('gateway').status for _ in range(5)} == {200}

    def test_those_without_a_name_share_one_and_nobody_can_take_it(self):
        ask = served('1/h')
        assert [ask().status for _ in range(2)] == [200, 429]
        assert ask('-').status == ask('None').status == 200

    def test_the_answer_says_when_and_nothing_is_done(self):
        ask = served({'*': '1/h'})
        ask('reports')
        answer = ask('reports', method='POST', body=b'not even json')
        assert answer.status == 429
        assert dict(answer.headers)['Retry-After'] == '3600'
        assert "takes 1/h from 'reports'" in answer.data['detail']

    def test_a_probe_is_never_limited(self):
        ask = served('1/h')
        assert {ask(path=path).status for path in ('/_health', '/_ready')
                for _ in range(3)} == {200}

    def test_one_that_was_not_authenticated_counts_for_nobody(self):
        from remote_framework.exceptions import SecurityError

        def refuse(request):
            if request.headers.get('who') == 'forged':
                raise SecurityError('bad signature')
            return request.headers.get('who')
        app = ContractApp(Shop, {'Order': MemoryStore(Shop.Order)}, limits='1/h',
                          authenticate=refuse)

        def ask(who):
            return app.handle(Request(method='GET', path='/v1/orders/',
                                      headers=Headers([('who', who)]), body=b'')).status
        assert [ask('forged') for _ in range(3)] == [401, 401, 401]
        assert ask('reports') == 200

    def test_a_fake_does_not_take_the_limits_of_the_service_under_test(self):
        with override_settings(REMOTE_MODEL_RATE_LIMITS='1/h'), fake(Shop) as shop:
            orders = shop.client().Order.objects
            assert [orders.all().count() for _ in range(3)] == [0, 0, 0]


class AsyncCount:
    def __init__(self):
        self.asked = []

    async def take(self, key, count, period):
        self.asked.append(key)
        return 0.0 if len(self.asked) < 2 else 3.0


class TestAStoreOfYourOwn:
    def test_an_asynchronous_one_is_awaited_and_needs_a_loop(self):
        with override_settings(REMOTE_MODEL_RATE_LIMIT_STORE=f'{__name__}.AsyncCount'):
            app = asgi_app(Shop, {'Order': MemoryStore(Shop.Order)}, anonymous=True,
                           limits='1/s')
            assert app is not None
            with pytest.raises(ConfigurationError, match='rate limit store'):
                wsgi_app(Shop, {'Order': MemoryStore(Shop.Order)}, anonymous=True, limits='1/s')
            door = ContractApp(
                Shop, {'Order': MemoryStore(Shop.Order)}, anonymous=True, limits='1/s')

        async def ask():
            return [(await door.ahandle(Request(method='GET', path='/v1/orders/',
                                                headers=Headers([]), body=b''))).status
                    for _ in range(2)]
        assert asyncio.run(ask()) == [200, 429]
        assert door.limiter.store.asked == ['shop:-', 'shop:-']


# --- Redis ------------------------------------------------------------------------

class TestRedisThatIsNotThere:
    def test_the_process_goes_on_with_its_own_count(self, caplog):
        redis = pytest.importorskip('redis')
        from remote_framework.redis import RedisRateLimitStore
        store = RedisRateLimitStore(client=redis.Redis.from_url(
            'redis://:hunter2@127.0.0.1:1/0', socket_connect_timeout=0.2))
        with caplog.at_level(logging.WARNING):
            assert [store.take('a', 2, 3600) == 0 for _ in range(4)] == [
                True, True, False, False]
        assert len(caplog.records) == 1 and 'hunter2' not in caplog.text

    def test_it_is_not_asked_again_for_a_while(self, monkeypatch):
        pytest.importorskip('redis')
        from remote_framework.redis import RedisRateLimitStore, SharedStoreUnavailable
        store, asked = RedisRateLimitStore(client=object()), []

        def down(*args):
            asked.append(args)
            raise SharedStoreUnavailable('down')
        monkeypatch.setattr(store.cache, '_call', down)
        for _ in range(5):
            store.take('a', 100, 1)
        assert len(asked) == 1
        store._away_until = 0
        store.take('a', 100, 1)
        assert len(asked) == 2


@pytest.mark.skipif('REMOTE_TEST_REDIS_URL' not in os.environ,
                    reason='REMOTE_TEST_REDIS_URL names no Redis server')
class TestRedis:
    """Only against a real server: fakeredis runs no scripts."""

    @pytest.fixture
    def stores(self):
        from remote_framework.redis import RedisRateLimitStore, redis_client
        client = redis_client(os.environ['REMOTE_TEST_REDIS_URL'])
        prefix = f'test:{uuid.uuid4().hex}:'
        yield [RedisRateLimitStore(client=client, prefix=prefix) for _ in range(4)]
        for key in client.scan_iter(f'{prefix}*'):
            client.delete(key)

    def test_every_worker_counts_together(self, stores):
        assert [store.take('a', 3, 3600) == 0 for store in stores] == [True] * 3 + [False]
        assert stores[0].take('a', 3, 3600) == pytest.approx(1200, abs=2)
        assert stores[0].take('b', 3, 3600) == 0

    def test_many_at_once_are_never_let_in_twice(self, stores):
        let_in = []

        def ask(store):
            for _ in range(50):
                if store.take('a', 60, 3600) == 0:
                    let_in.append(1)
        threads = [threading.Thread(target=ask, args=(store,)) for store in stores]
        [t.start() for t in threads], [t.join() for t in threads]
        assert len(let_in) == 60

    def test_a_large_burst_is_whole_whatever_the_rounding(self, stores):
        assert sum(stores[0].take('a', 1000, 86400) == 0 for _ in range(1100)) == 1000

    def test_what_is_paid_off_leaves_redis(self, stores):
        stores[0].take('a', 10, 1)
        assert 0 < stores[0].cache.redis.pttl(stores[0].prefix + 'a') <= 101


def test_the_limiter_names_the_service_in_its_keys():
    seen = []

    class Store:
        instant = True

        def take(self, key, count, period):
            seen.append(key)
            return 0
    from remote_framework.context import calling_as
    from remote_framework.effects import run_blocking
    limiter = Limiter('shop', read_limits('1/s'), Store())
    with calling_as('reports'):
        run_blocking(limiter.admit())
    assert seen == ['shop:=reports']
