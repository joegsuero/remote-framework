"""Nonces and idempotency keys every worker shares, in Redis.

The stores are the Django-cache ones over a four-call adapter, so most of
what matters here is the adapter: atomic claims, JSON rather than pickle,
expiry, and what happens when Redis is not there -- a refusal, never a
request served without the protection. A second store instance over the
same server stands in for a second worker.

``fakeredis`` runs everywhere; ``TestAgainstARealServer`` runs too when
``REMOTE_TEST_REDIS_URL`` names a Redis, as it does in CI.
"""
import json
import os
import sys
import uuid
from decimal import Decimal

import pytest
from django.test import override_settings

fakeredis = pytest.importorskip('fakeredis')
redis = pytest.importorskip('redis')

from remote_framework import Field, Resource, action, contract_of, service  # noqa: E402
from remote_framework.config import instance_from_setting  # noqa: E402
from remote_framework.exceptions import ConfigurationError  # noqa: E402
from remote_framework.handler import MemoryStore, ResourceHandler  # noqa: E402
from remote_framework.idempotency import MemoryIdempotencyStore, store_for  # noqa: E402
from remote_framework.redis import (  # noqa: E402
    RedisCache,
    RedisIdempotencyStore,
    RedisNonceStore,
    SharedStoreUnavailable,
    redis_client,
)
from remote_framework.secret import EnvSecret  # noqa: E402
from remote_framework.serving import ContractApp, Headers, Request, signed  # noqa: E402
from remote_framework.signing import RequestSigner, SignatureVerifier  # noqa: E402

PASSWORD = 'hunter2-not-for-logs'
#: Nothing listens on port 1: connecting fails at once, as a Redis that is down does.
DOWN = f'redis://:{PASSWORD}@127.0.0.1:1/0'


@pytest.fixture
def server():
    return fakeredis.FakeServer()


def connected(server):
    return fakeredis.FakeRedis(server=server)


def unreachable():
    return redis.Redis.from_url(DOWN, socket_connect_timeout=0.2, socket_timeout=0.2)


@service(name='almacen', version='v1')
class Almacen:
    class Existencia(Resource, operations=['list', 'get', 'create']):
        sku: str = Field(pk=True, read_only=False)
        cantidad: int = Field(ge=0)
        reservada: int = Field(read_only=True, initial=0)
        precio: Decimal = Field(default=Decimal('0'))

        @action()
        def reservar(self, cantidad: int) -> 'Existencia': ...  # noqa: F821 -- read by name


EXISTENCIA = contract_of(Almacen).resource('Existencia')


def reservar(record, cantidad):
    return {'reservada': record['reservada'] + cantidad}


ACTIONS = {'Existencia': {'reservar': reservar}}


def handler(idempotency):
    return ResourceHandler(
        EXISTENCIA,
        MemoryStore(EXISTENCIA, [{'sku': 'A', 'cantidad': 10, 'reservada': 0,
                                  'precio': Decimal('2.50')}]),
        actions={'reservar': reservar}, idempotency=idempotency)


class TestTheNonceStore:
    def test_a_nonce_is_new_once(self, server):
        nonces = RedisNonceStore(client=connected(server))

        assert nonces.add_if_new('n1', 60) is True
        assert nonces.add_if_new('n1', 60) is False
        assert nonces.add_if_new('n2', 60) is True

    def test_another_worker_sees_the_nonce_one_worker_took(self, server):
        # The whole point: behind several workers, a replay that lands on the
        # other one is still a replay.
        first, second = (RedisNonceStore(client=connected(server)) for _ in range(2))

        assert first.add_if_new('n1', 60) is True
        assert second.add_if_new('n1', 60) is False

    def test_a_nonce_is_kept_as_long_as_a_signature_could_be_valid(self, server):
        client = connected(server)
        RedisNonceStore(client=client).add_if_new('n1', 300)

        # The Django-cache store adds a second, so a nonce outlives the window.
        assert 300 < client.ttl('remote_framework:nonce:n1') <= 301

    def test_a_replay_is_refused_by_a_verifier_on_another_worker(self, server):
        signer = RequestSigner('k' * 32, key_id='tienda')
        headers = signer.headers_for('POST', '/v1/x/', b'{}')
        workers = [SignatureVerifier({'tienda': 'k' * 32},
                                     nonce_store=RedisNonceStore(client=connected(server)))
                   for _ in range(2)]

        assert workers[0].verify('POST', '/v1/x/', headers, b'{}') == 'tienda'
        with pytest.raises(Exception, match='replay|already'):
            workers[1].verify('POST', '/v1/x/', headers, b'{}')


class TestTheIdempotencyStore:
    def test_it_answers_as_the_memory_store_does(self, server):
        kept = RedisIdempotencyStore(client=connected(server))

        assert kept.begin('a', 'f') == ('new', None)
        assert kept.begin('a', 'f') == ('running', None)
        assert kept.begin('a', 'g') == ('reused', None)
        kept.finish('a', 'f', {'reservada': 1, 'precio': '2.50'})
        assert kept.begin('a', 'f') == ('done', {'reservada': 1, 'precio': '2.50'})
        kept.abandon('a')
        assert kept.begin('a', 'f') == ('new', None)

    def test_a_write_retried_on_another_worker_runs_once(self, server):
        workers = [handler(RedisIdempotencyStore(client=connected(server)))
                   for _ in range(2)]
        # Two workers over one database: the same MemoryStore behind both.
        workers[1].store = workers[0].store

        first = workers[0].act('A', 'reservar', {'cantidad': 3}, idempotency_key='k')
        again = workers[1].act('A', 'reservar', {'cantidad': 3}, idempotency_key='k')

        assert first == again
        assert workers[0].get('A')['reservada'] == 3

    def test_the_answer_comes_back_as_the_wire_value_it_was(self, server):
        # What a handler keeps is already its wire form: a decimal is a
        # string there, so JSON loses nothing.
        served = handler(RedisIdempotencyStore(client=connected(server)))
        first = served.act('A', 'reservar', {'cantidad': 1}, idempotency_key='k')

        assert served.act('A', 'reservar', {'cantidad': 1}, idempotency_key='k') == first
        assert first['precio'] == '2.50'

    def test_a_key_is_held_for_the_lease_and_an_answer_for_the_ttl(self, server):
        client = connected(server)
        kept = RedisIdempotencyStore(client=client, ttl=3600, lease=30)

        kept.begin('a', 'f')
        assert 0 < client.ttl('remote_framework:idempotency:a') <= 30
        kept.finish('a', 'f', None)
        assert 30 < client.ttl('remote_framework:idempotency:a') <= 3600


class TestWhatGoesIntoRedis:
    def test_values_are_json_never_pickle(self, server):
        # Whoever can write to Redis must not be able to make a worker run
        # code: unpickling what it finds there would let them.
        client = connected(server)
        RedisIdempotencyStore(client=client).finish('a', 'f', {'x': 1})

        raw = client.get('remote_framework:idempotency:a')
        assert json.loads(raw) == ['done', 'f', {'x': 1}]

    def test_a_pickle_planted_in_redis_is_not_loaded(self, server):
        import pickle
        client = connected(server)
        client.set('remote_framework:idempotency:a', pickle.dumps(('done', 'f', 'x')))

        with pytest.raises(ValueError):
            RedisIdempotencyStore(client=client).begin('a', 'f')

    def test_the_prefix_keeps_two_services_apart(self, server):
        client = connected(server)
        one = RedisNonceStore(client=client, prefix='pedidos:nonce:')
        other = RedisNonceStore(client=client, prefix='almacen:nonce:')

        assert one.add_if_new('n', 60) and other.add_if_new('n', 60)

    def test_the_setting_keeps_two_environments_apart(self, server):
        # P-21: staging and production on one Redis, with stores built from
        # settings, which pass no prefix.
        client = connected(server)
        with override_settings(REMOTE_MODEL_REDIS_PREFIX='staging'):
            staging = RedisNonceStore(client=client)
            RedisIdempotencyStore(client=client).finish('a', 'f', {'x': 1})
        with override_settings(REMOTE_MODEL_REDIS_PREFIX='produccion:'):
            production = RedisNonceStore(client=client)
            assert RedisIdempotencyStore(client=client).begin('a', 'f')[0] == 'new'

        assert staging.add_if_new('n', 60) and production.add_if_new('n', 60)
        assert sorted(key.decode() for key in client.keys()) == [
            'produccion:idempotency:a', 'produccion:nonce:n', 'staging:idempotency:a',
            'staging:nonce:n']

    def test_the_default_prefix_is_unchanged(self, server):
        client = connected(server)
        RedisNonceStore(client=client).add_if_new('n', 60)
        assert client.keys() == [b'remote_framework:nonce:n']


class TestWhenRedisIsDown:
    def test_a_nonce_check_is_refused_not_skipped(self):
        with pytest.raises(SharedStoreUnavailable) as caught:
            RedisNonceStore(client=unreachable()).add_if_new('n', 60)

        assert caught.value.status == 503

    def test_a_keyed_write_is_refused_and_does_not_run(self):
        served = handler(RedisIdempotencyStore(client=unreachable()))

        with pytest.raises(SharedStoreUnavailable):
            served.act('A', 'reservar', {'cantidad': 1}, idempotency_key='k')
        assert served.get('A')['reservada'] == 0

    def test_the_password_in_the_url_never_reaches_the_error(self):
        with pytest.raises(SharedStoreUnavailable) as caught:
            RedisNonceStore(client=unreachable()).add_if_new('n', 60)

        error = caught.value
        assert PASSWORD not in str(error) and PASSWORD not in repr(error)
        # Nor through the chain a traceback would print.
        assert error.__cause__ is None and error.__suppress_context__

    def test_a_signed_door_answers_503_with_the_reason(self, caplog):
        door = ContractApp(Almacen, {'Existencia': MemoryStore(EXISTENCIA)}, actions=ACTIONS,
                           authenticate=signed({'tienda': 'k' * 32},
                                               nonce_store=RedisNonceStore(client=unreachable())))
        headers = RequestSigner('k' * 32, key_id='tienda').headers_for(
            'GET', '/v1/existencias/', b'')
        response = door.handle(Request('GET', '/v1/existencias/', '',
                                       Headers(list(headers.items())), b'', host='testserver'))

        assert response.status == 503
        assert 'Redis did not answer' in json.loads(response.body)['detail']
        assert ('X-Remote-Dependency', 'failed') in list(response.headers)   # P-19
        assert PASSWORD not in caplog.text


class TestBuildingTheClient:
    def test_the_url_comes_from_settings_and_may_be_a_secret(self, monkeypatch):
        monkeypatch.setenv('TEST_REDIS_URL', 'redis://:pw@cache.internal:6380/2')
        with override_settings(REMOTE_MODEL_REDIS_URL=EnvSecret('TEST_REDIS_URL')):
            client = redis_client()

        options = client.connection_pool.connection_kwargs
        assert (options['host'], options['port'], options['db']) == ('cache.internal', 6380, 2)
        assert options['password'] == 'pw'

    def test_it_never_waits_forever_for_redis(self):
        options = redis_client('redis://cache:6379/0').connection_pool.connection_kwargs

        assert options['socket_timeout'] == options['socket_connect_timeout'] == 2.0

    def test_without_a_url_it_refuses_and_says_which_setting(self):
        with override_settings(REMOTE_MODEL_REDIS_URL=None):
            with pytest.raises(ConfigurationError, match='REMOTE_MODEL_REDIS_URL'):
                RedisNonceStore()

    def test_a_url_that_is_not_redis_is_refused_without_repeating_it(self):
        with pytest.raises(ConfigurationError) as caught:
            redis_client(f'http://user:{PASSWORD}@cache:6379')

        assert 'rediss://' in str(caught.value) and PASSWORD not in str(caught.value)

    def test_without_the_package_it_names_the_extra(self, monkeypatch):
        monkeypatch.setitem(sys.modules, 'redis', None)
        with pytest.raises(ConfigurationError, match=r"remote-framework\[redis\]"):
            redis_client('redis://cache:6379/0')


class Counting:
    """A store a setting can name: counts how many were built."""

    built = 0

    def __init__(self):
        type(self).built += 1

    def add_if_new(self, nonce, ttl):
        return True

    def begin(self, key, fingerprint):
        return 'new', None

    def finish(self, key, fingerprint, result):
        pass

    def abandon(self, key):
        pass


@pytest.fixture(autouse=False)
def counting(monkeypatch):
    # Under its own name: pytest imports this file as whatever its rootdir
    # makes of it, and a dotted path to that would build a second Counting.
    import types
    module = types.ModuleType('counting_stores')
    module.Counting = Counting
    monkeypatch.setitem(sys.modules, 'counting_stores', module)
    Counting.built = 0
    return 'counting_stores.Counting'


@pytest.mark.usefixtures('counting')
class TestEveryDoorReadsTheSettings:
    def test_a_doors_signature_check_uses_the_configured_nonce_store(self):
        with override_settings(
                REMOTE_MODEL_SIGNATURE_NONCE_STORE='counting_stores.Counting'):
            signed({'tienda': 'k' * 32})

        assert Counting.built == 1

    def test_a_nonce_store_passed_in_wins_over_the_setting(self):
        with override_settings(
                REMOTE_MODEL_SIGNATURE_NONCE_STORE='counting_stores.Counting'):
            signed({'tienda': 'k' * 32}, nonce_store=Counting.__new__(Counting))

        assert Counting.built == 0

    def test_idempotency_true_uses_the_configured_store(self):
        with override_settings(
                REMOTE_MODEL_IDEMPOTENCY_STORE='counting_stores.Counting'):
            assert isinstance(store_for(True), Counting)
        assert isinstance(store_for(True), MemoryIdempotencyStore)

    def test_a_door_built_with_idempotency_uses_it(self):
        with override_settings(
                REMOTE_MODEL_IDEMPOTENCY_STORE='counting_stores.Counting'):
            door = ContractApp(Almacen, {'Existencia': MemoryStore(EXISTENCIA)},
                               actions=ACTIONS, anonymous=True, idempotency=True)

        assert isinstance(door.handlers['Existencia'].idempotency, Counting)

    @pytest.mark.parametrize('setting', ['REMOTE_MODEL_SIGNATURE_NONCE_STORE',
                                         'REMOTE_MODEL_IDEMPOTENCY_STORE'])
    def test_a_store_that_does_not_import_refuses_to_start(self, setting):
        # Falling back to the per-process store would look exactly like
        # working, until the first replay or double write behind two workers.
        with override_settings(**{setting: 'nowhere.Store'}):
            with pytest.raises(ConfigurationError, match=f'{setting}.*weaker'):
                instance_from_setting(setting)

    def test_the_redis_stores_build_from_settings_alone(self, monkeypatch, server):
        monkeypatch.setattr(redis.Redis, 'from_url',
                            classmethod(lambda cls, url, **kw: connected(server)))
        with override_settings(
                REMOTE_MODEL_REDIS_URL='redis://cache:6379/0',
                REMOTE_MODEL_SIGNATURE_NONCE_STORE='remote_framework.redis.RedisNonceStore',
                REMOTE_MODEL_IDEMPOTENCY_STORE='remote_framework.redis.RedisIdempotencyStore'):
            nonces = instance_from_setting('REMOTE_MODEL_SIGNATURE_NONCE_STORE')
            kept = store_for(True)

        assert nonces.add_if_new('n', 60) and not nonces.add_if_new('n', 60)
        assert kept.begin('a', 'f') == ('new', None)


@pytest.mark.skipif(not os.environ.get('REMOTE_TEST_REDIS_URL'),
                    reason='REMOTE_TEST_REDIS_URL names no Redis')
class TestAgainstARealServer:
    """The same guarantees against a real server: fakeredis is a model of it."""

    @pytest.fixture
    def prefix(self):
        prefix = f'test:{uuid.uuid4().hex}:'
        yield prefix
        client = redis_client(os.environ['REMOTE_TEST_REDIS_URL'])
        for key in client.scan_iter(f'{prefix}*'):
            client.delete(key)

    def test_two_workers_share_nonces(self, prefix):
        url = os.environ['REMOTE_TEST_REDIS_URL']
        first, second = (RedisNonceStore(url=url, prefix=prefix) for _ in range(2))

        assert first.add_if_new('n', 60) is True
        assert second.add_if_new('n', 60) is False

    def test_a_retried_write_runs_once_across_workers(self, prefix):
        url = os.environ['REMOTE_TEST_REDIS_URL']
        workers = [handler(RedisIdempotencyStore(url=url, prefix=prefix)) for _ in range(2)]
        workers[1].store = workers[0].store

        first = workers[0].act('A', 'reservar', {'cantidad': 2}, idempotency_key='k')
        assert workers[1].act('A', 'reservar', {'cantidad': 2}, idempotency_key='k') == first
        assert workers[0].get('A')['reservada'] == 2

    def test_only_one_of_many_concurrent_claims_wins(self, prefix):
        import threading
        url = os.environ['REMOTE_TEST_REDIS_URL']
        stores = [RedisNonceStore(url=url, prefix=prefix) for _ in range(8)]
        won, start = [], threading.Barrier(len(stores))

        def claim(store):
            start.wait()
            won.append(store.add_if_new('contested', 60))
        threads = [threading.Thread(target=claim, args=(s,)) for s in stores]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert won.count(True) == 1


def test_the_adapter_is_four_calls():
    # The Django-cache stores need add, get, set and delete, and nothing else:
    # anything more here would be a second implementation to keep in step.
    assert {name for name in vars(RedisCache) if not name.startswith('_')} == {
        'add', 'get', 'set', 'delete'}


class TestReady:
    """What GET /_ready asks a shared store (ADR-048)."""

    def test_each_store_is_ready_while_its_redis_answers(self, server):
        from remote_framework.redis import RedisUndoJournal
        for store in (RedisNonceStore(client=connected(server)),
                      RedisIdempotencyStore(client=connected(server)),
                      RedisUndoJournal(client=connected(server))):
            assert store.ready() is True

    def test_a_redis_that_does_not_answer_raises_without_its_address(self):
        with pytest.raises(SharedStoreUnavailable) as caught:
            RedisIdempotencyStore(client=unreachable()).ready()

        assert PASSWORD not in str(caught.value)
