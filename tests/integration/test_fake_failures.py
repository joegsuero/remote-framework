"""``served.failing()`` and ``served.slow()``: a service that is down, in a test."""
import asyncio
import time

import pytest

from remote_framework import deadline
from remote_framework.conformance import ACTIONS, Catalog, rows
from remote_framework.exceptions import (
    RemoteConnectionError,
    RemoteRateLimited,
    RemoteServerError,
    RemoteTimeout,
    RemoteUnavailable,
    UnresolvableHost,
)
from remote_framework.testing import fake


@pytest.fixture
def served():
    with fake(Catalog, seed={'Product': rows()}, actions=ACTIONS) as served:
        yield served


@pytest.fixture(params=['sync', 'async'])
def product(request, served):
    """``product(name, ...)`` calls that method of the client's Product."""
    if request.param == 'sync':
        return lambda name, *a, **k: getattr(served.client().Product, name)(*a, **k)

    def call(name, *args, **kwargs):
        return asyncio.run(getattr(served.async_client().Product, f'a{name}')(*args, **kwargs))
    return call


@pytest.mark.parametrize('failure, raised', [
    (503, RemoteUnavailable), (502, RemoteUnavailable), (500, RemoteServerError),
    (429, RemoteRateLimited), (RemoteTimeout, RemoteTimeout),
    (RemoteConnectionError, RemoteConnectionError), (UnresolvableHost, UnresolvableHost)])
def test_the_client_raises_what_it_would_raise_in_production(served, product, failure, raised):
    with served.failing(failure):
        with pytest.raises(raised) as caught:
            product('get', 1)
    assert type(caught.value) is raised
    assert len(served.calls) == 1

    assert product('get', 1).sku == 'A-1'      # and it is back


def test_nothing_was_done_unless_the_work_was_done(served, product):
    with served.failing(RemoteTimeout), pytest.raises(RemoteTimeout):
        product('delete', 1)
    assert len(served.Product.records()) == 5

    with served.failing(RemoteTimeout, work_done=True), pytest.raises(RemoteTimeout):
        product('delete', 1)
    assert len(served.Product.records()) == 4


def test_a_status_after_the_work_is_a_proxy_that_gave_up(served, product):
    with served.failing(504, work_done=True), pytest.raises(RemoteUnavailable):
        product('delete', 1)
    assert len(served.Product.records()) == 4


def test_the_answer_lost_the_same_key_gets_it(served):
    """What an Idempotency-Key is for, seen end to end."""
    products = served.client().Product
    order = {'units': 2, 'idempotency_key': 'order-1'}
    with served.failing(RemoteTimeout, on='Product.sell', work_done=True, times=1):
        with pytest.raises(RemoteTimeout):
            products.sell(1, **order)
        products.sell(1, **order)

    assert products.get(1).stock == 8


def test_only_the_first_times(served, product):
    with served.failing(503, times=2):
        for _ in range(2):
            with pytest.raises(RemoteUnavailable):
                product('get', 1)
        assert product('get', 1).sku == 'A-1'


@pytest.mark.parametrize('on, fails', [
    ('Product', {'list', 'get', 'create', 'update', 'delete', 'sell', 'tally'}),
    ('Product.list', {'list'}), ('Product.get', {'get'}), ('Product.create', {'create'}),
    ('Product.update', {'update'}), ('Product.delete', {'delete'}),
    ('Product.sell', {'sell'}), ('Product.tally', {'tally'})])
def test_only_what_on_names(served, on, fails):
    remote = served.client().Product
    new = {key: value for key, value in rows()[0].items() if key != 'id'}
    calls = {'list': lambda: list(remote.objects.all()), 'get': lambda: remote.get(1),
             'create': lambda: remote.create(**{**new, 'sku': 'Z-9'}),
             'update': lambda: remote.update(1, name='x'),
             'sell': lambda: remote.sell(1, units=1),
             'tally': lambda: remote.tally(skus=['A-1']), 'delete': lambda: remote.delete(2)}
    failed = set()
    with served.failing(503, on=on):
        for name, call in calls.items():
            try:
                call()
            except RemoteUnavailable:
                failed.add(name)
    assert failed == fails


def test_the_inner_one_wins_and_the_outer_one_is_still_there(served, product):
    with served.failing(503):
        with served.failing(RemoteTimeout, on='Product.get', times=1):
            with pytest.raises(RemoteTimeout):
                product('get', 1)
            with pytest.raises(RemoteUnavailable):
                product('get', 1)


def test_a_test_that_fails_inside_leaves_the_service_up(served, product):
    with pytest.raises(ZeroDivisionError):
        with served.failing(503):
            raise ZeroDivisionError
    assert product('get', 1).sku == 'A-1'


def test_it_says_when_to_come_back(served, product):
    with served.failing(429, retry_after=7), pytest.raises(RemoteRateLimited) as caught:
        product('get', 1)
    assert caught.value.retry_after == 7


class TestSlow:
    def test_it_answers_late(self, served, product):
        start = time.monotonic()
        with served.slow(0.05):
            assert product('get', 1).sku == 'A-1'
        assert time.monotonic() - start >= 0.05

    def test_the_deadline_ends_the_wait_and_the_work_is_done(self, served, product):
        start = time.monotonic()
        with served.slow(30, on='Product.delete'), deadline(0.5):
            with pytest.raises(RemoteTimeout):
                product('delete', 1)
        assert time.monotonic() - start < 5
        assert len(served.Product.records()) == 4

    def test_slow_and_then_down(self, served, product):
        start = time.monotonic()
        with served.failing(503), served.slow(0.05), pytest.raises(RemoteUnavailable):
            product('get', 1)
        assert time.monotonic() - start >= 0.05


@pytest.mark.parametrize('arguments, why', [
    ({'failure': 404}, 'seed the record'), ({'failure': 401}, 'calling_as'),
    ({'failure': ValueError}, 'a status'),
    ({'failure': UnresolvableHost, 'work_done': True}, 'never sent'),
    ({'retry_after': 1, 'failure': 500}, 'goes with a 429 or a 503'),
    ({'on': 'Product.sel'}, 'Product.sell'), ({'on': 'Order'}, 'catalog has Product'),
    ({'times': 0}, 'at least 1')])
def test_a_failure_that_would_test_nothing_is_refused(served, arguments, why):
    with pytest.raises(ValueError, match=why):
        with served.failing(**arguments):
            pass


def test_a_remote_model_sees_it_too(served):
    from remote_framework import RemoteModel

    class Product(RemoteModel, contract=Catalog.Product):
        pass

    served.attach(Product)
    with served.failing(503), pytest.raises(RemoteUnavailable):
        Product.objects.get(id=1)
