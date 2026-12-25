"""Who still uses what a contract is retiring.

"Nobody uses it" is the sentence somebody will remove a field by, so most of
these are about when it must not be said: a use of any kind that was missed, a
caller that reads without telling, a table that has not been watched long
enough. The rest is that noting it costs a request nothing, a store that is
down included.
"""
import copy
import dataclasses
import json
import logging
import pickle
from typing import Optional

import pytest
from django.test import override_settings

from remote_framework import Field, Message, RemoteModel, Resource, action, service
from remote_framework.cli import main
from remote_framework.context import calling_as
from remote_framework.contract import contract_of
from remote_framework.effects import run_blocking
from remote_framework.exceptions import ConfigurationError
from remote_framework.handler import MemoryStore
from remote_framework.serving import ContractApp, Headers, Request
from remote_framework.testing import fake
from remote_framework.usage import (
    _READ,
    EVERY,
    MAX_ROWS,
    OTHERS,
    READS_HEADER,
    MemoryUsageStore,
    Usage,
    deprecated_items,
    report,
    usage_for,
)

DAY = 86400.0
TABLE = MemoryUsageStore()


class Line(Message):
    sku: str
    colour: Optional[str] = Field(default=None, deprecated='it is in the sku')


@service(name='shop', version='v1')
class Shop:
    class Order(Resource, operations=['list', 'get', 'create', 'update', 'delete'], batch=10):
        id: int = Field(pk=True)
        total: int = Field(default=0, filterable=True, orderable=True)
        gross: int = Field(default=0, filterable=True, orderable=True, deprecated='use total')
        pin: Optional[str] = Field(default=None, write_only=True, deprecated='nothing')
        lines: list[Line] = Field(default=[])

        @action()
        def close(self, why: str = '', reason: str = Field(
                default='', deprecated='use why')) -> None: ...

        @action()
        def reopen(self) -> 'Shop.Order': ...

    class Note(Resource, operations=['list']):
        id: int = Field(pk=True)


@service(name='shop', version='v0', deprecated='use v1')
class Old:
    class Order(Resource):
        id: int = Field(pk=True)


ACTIONS = {'Order': {'close': lambda record, **params: None,
                     'reopen': lambda record: {'total': 1}}}


class Clock:
    def __init__(self, now=1_000_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


@pytest.fixture(autouse=True)
def nothing_read_yet():
    _READ.clear()
    yield
    _READ.clear()


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def table():
    return MemoryUsageStore()


@pytest.fixture
def ask(clock, table):
    """Send one request as somebody; the rows it left, without what is known since when."""
    app = ContractApp(Shop, {'Order': MemoryStore(Shop.Order, [
        {'id': 1, 'total': 1, 'gross': 2, 'pin': None, 'lines': []}]),
        'Note': MemoryStore(Shop.Note)},
        authenticate=lambda request: request.headers.get('who'), actions=ACTIONS,
        usage=Usage(contract_of(Shop), table, clock=clock))

    def ask(method, path, body=None, query='', reads='none', who='web'):
        clock.now += 2 * EVERY
        headers = [('who', who), ('Content-Type', 'application/json')]
        if reads is not None:
            headers.append((READS_HEADER, reads))
        before = clock.now
        answer = app.handle(Request(method, path, query, Headers(headers),
                                    b'' if body is None else json.dumps(body).encode()))
        assert answer.status < 300, answer.data
        return {row for row, last in table.read('shop.v1').items()
                if last >= before and row[1] != 'since'}
    return ask


class TestWhatTheServerSees:
    def test_a_write_that_carries_it(self, ask):
        assert ask('POST', '/v1/orders/', {'gross': 5}) == {('Order.gross', 'written', 'web')}
        assert ask('PATCH', '/v1/orders/1/', {'gross': 5}) == {('Order.gross', 'written', 'web')}
        assert ask('POST', '/v1/orders/_batch_create/', {'records': [{}, {'gross': 5}]}) \
            == {('Order.gross', 'written', 'web')}
        assert ask('POST', '/v1/orders/', {'pin': 'x'}) == {('Order.pin', 'written', 'web')}

    def test_a_write_that_does_not_is_not_one(self, ask):
        # Stored with its default, which nobody sent.
        assert ask('POST', '/v1/orders/', {'total': 5}) == set()

    def test_one_inside_a_message(self, ask):
        assert ask('POST', '/v1/orders/', {'lines': [{'sku': 'A'}, {'sku': 'B', 'colour': None}]}
                   ) == {('Line.colour', 'written', 'web')}

    def test_the_parameter_of_an_action(self, ask):
        assert ask('POST', '/v1/orders/1/close/', {'why': 'x'}) == set()
        assert ask('POST', '/v1/orders/1/close/', {'reason': 'x'}) \
            == {('Order.close(reason)', 'written', 'web')}

    def test_a_list_filtered_or_ordered_by_it(self, ask):
        assert ask('GET', '/v1/orders/', query='gross=2') == {('Order.gross', 'filtered', 'web')}
        assert ask('GET', '/v1/orders/', query='exclude__gross=2') \
            == {('Order.gross', 'filtered', 'web')}
        assert ask('GET', '/v1/orders/', query='ordering=-gross') \
            == {('Order.gross', 'ordered', 'web')}
        assert ask('GET', '/v1/orders/', query='total=2&ordering=total') == set()

    def test_an_update_conditioned_on_it(self, clock, table):
        app = ContractApp(Shop, {'Order': MemoryStore(Shop.Order, [
            {'id': 1, 'total': 1, 'gross': 2, 'pin': None, 'lines': []}]),
            'Note': MemoryStore(Shop.Note)}, anonymous=True, actions=ACTIONS,
            usage=Usage(contract_of(Shop), table, clock=clock))
        app.handlers['Order'].update('1', {'total': 3}, partial=True, if_unchanged='{"gross": 2}')
        run_blocking(app.usage.flush())

        assert ('Order.gross', 'filtered', '') in table.read('shop.v1')

    def test_any_call_to_a_version_that_is_going(self, table):
        app = ContractApp(Old, {'Order': MemoryStore(Old.Order)}, anonymous=True,
                          usage=Usage(contract_of(Old), table))
        app.handle(Request('GET', '/v0/orders/'))

        assert ('v0', 'called', '') in table.read('shop.v0')

    def test_a_caller_the_contract_refuses_uses_nothing(self, table):
        spec = contract_of(Old)
        closed = dataclasses.replace(spec, resources=[
            dataclasses.replace(spec.resources[0], callers=['web'])])
        app = ContractApp(closed, {'Order': MemoryStore(closed.resources[0])},
                          authenticate=lambda request: 'intruder', usage=Usage(closed, table))

        assert app.handle(Request('GET', '/v0/orders/')).status == 403
        assert {how for _, how, _ in table.read('shop.v0')} == {'since'}


class TestWhatOnlyTheClientKnows:
    """Every record carries every field: which one is looked at happens far away."""

    def test_it_says_what_its_code_read(self, ask):
        assert ask('GET', '/v1/orders/', reads='Order.gross') == {('Order.gross', 'read', 'web')}

    def test_a_name_that_is_not_one_of_ours_is_nothing(self, ask):
        assert ask('GET', '/v1/orders/', reads='Order.total,Order.pin,x,' + 'y' * 9000) == set()

    def test_one_that_never_says_is_noted_as_silent(self, ask):
        assert ask('GET', '/v1/orders/', reads=None) == {('Order', 'silent', 'web')}
        assert ask('POST', '/v1/orders/1/reopen/', reads=None) == {('Order', 'silent', 'web')}

    def test_but_not_where_it_gets_no_record_that_has_one(self, ask):
        assert ask('GET', '/v1/notes/', reads=None) == set()
        assert ask('POST', '/v1/orders/1/close/', {}, reads=None) == set()
        assert ask('DELETE', '/v1/orders/1/', reads=None) == set()

    def test_reading_the_field_is_told_with_the_next_request(self, orders):
        order = orders.create(total=1)
        assert orders.told() == ['none']
        assert order.gross == 0
        orders.get(1)
        orders.get(1)
        assert orders.told() == ['Order.gross', 'none']

    def test_what_the_library_does_with_a_record_is_not_reading_it(self, orders):
        order = orders.create(total=1)
        same = orders.get(1)
        order.total = 2
        assert order.changed_fields == ('total',) and order != same
        order.save()
        order.refresh()
        copy.deepcopy(order)
        pickle.dumps(order)
        assert repr(order) and order.pk == 1 and order.total == 2
        list(orders.objects.all())

        assert set(orders.told()) == {'none'}

    def test_taking_the_whole_record_out_is(self, orders):
        orders.create(total=1).as_dict()
        orders.get(1)
        assert orders.told() == ['none', 'Order.gross']

    def test_a_django_model_tells_it_too(self, served):
        from remote_framework.django import RemoteModel as DjangoModel

        class RetiringOrder(DjangoModel, contract=Shop.Order):
            class Meta:
                app_label = 'tests'
        RetiringOrder.objects.set_backend(served.client().backend)

        RetiringOrder.objects.create(total=1)
        order = RetiringOrder.objects.get(pk=1)
        order.total = 2
        order.save()
        order.reopen()
        assert set(served.told()) == {'none'}
        assert order.gross == 0 and RetiringOrder(gross=7).gross == 7
        order.delete()
        assert served.told() == ['Order.gross']

    def test_the_backend_of_each_knows_whose_reads_it_tells(self):
        # Over the settings, as in production: the fixture above hands a backend over.
        from remote_framework.client import backend_for, client
        from remote_framework.django import RemoteModel as DjangoModel

        class Configured(DjangoModel, contract=Shop.Order):
            class Meta:
                app_label = 'tests'

        class Model(RemoteModel, contract=Shop.Order):
            pass
        with override_settings(REMOTE_SERVICES={'shop': {'url': 'http://shop/api'}}):
            backends = [client(Shop).backend, backend_for(Shop, asynchronous=True),
                        Model.objects.backend, Configured.objects.get_backend()]
        assert {backend.tells_reads_of for backend in backends} == {('shop', 'v1')}

    def test_a_contract_that_retires_nothing_sends_no_header(self):
        @service(name='plain', version='v1')
        class Plain:
            class Thing(Resource):
                id: int = Field(pk=True)

        with fake(Plain) as served:
            backend = served.client().backend
            assert backend.tells_reads_of is None

    def test_a_field_nobody_can_read_is_not_told(self):
        @service(name='plain', version='v1')
        class Plain:
            class Thing(Resource, operations=['create']):
                id: int = Field(pk=True)
                secret: str = Field(write_only=True, deprecated='nothing')

        with fake(Plain) as served:
            assert served.client().backend.tells_reads_of is None


class OrderModel(RemoteModel, contract=Shop.Order):
    pass


@pytest.fixture
def served(monkeypatch):
    """A fake of the shop; ``told()`` is the header of each request since it was asked."""
    sent = []
    with fake(Shop, actions=ACTIONS) as served:
        handle = served.app.handle

        def keep(asked, *args, **kwargs):
            sent.append(asked.headers.get(READS_HEADER))
            return handle(asked, *args, **kwargs)

        def told():
            seen, sent[:] = sent[:], []
            return seen
        monkeypatch.setattr(served.app, 'handle', keep)
        served.told = told
        yield served


@pytest.fixture(params=['client', 'model'])
def orders(request, served):
    """The two ways the core reads a record, called alike."""
    if request.param == 'client':
        resource = served.client().Order
    else:
        OrderModel.objects.set_backend(served.client().backend)
        resource = OrderModel.objects._resource_client()
    resource.told = served.told
    yield resource
    OrderModel.objects.set_backend(None)


class TestItCostsARequestNothing:
    def test_a_use_is_written_once_a_minute_and_not_each_time(self, clock, table):
        usage = Usage(contract_of(Shop), table, clock=clock)
        written = []
        table.record = lambda name, seen, since: written.append(seen)
        for _ in range(5):
            usage.note('Order.gross', 'read')
            run_blocking(usage.flush())
        assert len(written) == 1
        clock.now += EVERY
        usage.note('Order.gross', 'read')
        run_blocking(usage.flush())
        assert len(written) == 2

    def test_a_store_that_is_down_is_left_alone_and_nothing_is_lost(self, clock, table, caplog):
        usage = Usage(contract_of(Shop), table, clock=clock)
        asked = []

        def down(*rows):
            asked.append(rows)
            raise OSError('redis://user:hunter2@cache is away')
        record, table.record = table.record, down
        for _ in range(3):
            usage.note('Order.gross', 'read')
            usage.note('Order.gross', 'written')
            run_blocking(usage.flush())
        assert len(asked) == 1 and 'hunter2' not in caplog.text
        table.record = record
        clock.now += EVERY + 1
        run_blocking(usage.flush())

        assert {how for _, how, _ in table.read('shop.v1')} == {'since', 'read', 'written'}

    def test_the_rows_have_an_end_and_who_is_past_it_still_counts(self, clock, table):
        usage = Usage(contract_of(Shop), table, clock=clock)
        for number in range(MAX_ROWS + 50):
            with calling_as(f'user-{number}'):
                usage.note('Order.gross', 'read')
        assert len(usage._last) == MAX_ROWS + 1
        run_blocking(usage.flush())
        with calling_as('one-more'):
            usage.note('Order.gross', 'read')
        assert not usage._pending         # its row was written this minute
        assert ('Order.gross', 'read', OTHERS) in table.read('shop.v1')

    def test_a_contract_that_retires_nothing_notes_nothing(self):
        spec = contract_of(Old)
        assert usage_for(dataclasses.replace(spec, deprecated=None)) is None

    def test_a_fake_writes_nobody_down(self):
        with override_settings(REMOTE_MODEL_USAGE_STORE=f'{__name__}.shared_table'), \
                fake(Shop, actions=ACTIONS) as served:
            assert served.app.usage is None


    def test_a_restart_does_not_start_the_watch_again(self, clock, table):
        run_blocking(Usage(contract_of(Shop), table, clock=clock).flush())
        began = clock.now
        clock.now += 86400
        run_blocking(Usage(contract_of(Shop), table, clock=clock).flush())
        assert table.read('shop.v1')['Order.gross', 'since', ''] == began


class TestWithoutAStore:
    def test_each_use_is_said_once_in_the_log(self, caplog):
        usage = Usage(contract_of(Shop))
        usage.every = 0
        with caplog.at_level(logging.INFO, 'remote_framework.usage'), calling_as('reports'):
            for _ in range(3):
                usage.note('Order.gross', 'filtered')
        assert [record.getMessage() for record in caplog.records] == [
            "shop.v1 Order.gross is filtered by 'reports', and it is deprecated: use total"]

    def test_a_store_that_cannot_be_one_is_refused(self):
        with override_settings(REMOTE_MODEL_USAGE_STORE='builtins.object'), \
                pytest.raises(ConfigurationError, match='has no plain record'):
            usage_for(contract_of(Shop))


def state(use):
    return use.item.name, use.state


class TestTheReport:
    NOW = 2_000_000_000.0

    def rows(self, table, *rows, watched=400 * DAY):
        since = {(item.name, 'since', ''): self.NOW - watched
                 for item in deprecated_items(contract_of(Shop))}
        table.record('shop.v1', {row: self.NOW - ago * DAY for *row, ago in rows
                                 for row in [tuple(row)]}, since)
        return {use.item.name: use for use in report(Shop, table, days=30, now=self.NOW)}

    def test_everything_that_is_deprecated_is_in_it(self):
        assert [item.name for item in deprecated_items(contract_of(Shop))] == [
            'Order.gross', 'Order.pin', 'Line.colour', 'Order.close(reason)']
        assert [item.name for item in deprecated_items(contract_of(Old))] == ['v0']

    def test_in_use_and_by_whom_the_latest_first(self, table):
        found = self.rows(table, ('Order.gross', 'read', 'web', 5),
                          ('Order.gross', 'written', 'reports', 1),
                          ('Order.gross', 'read', 'old-job', 31))
        gross = found['Order.gross']

        assert gross.state == 'in use'
        assert [(how, who) for how, who, _ in gross.uses] == [
            ('written', 'reports'), ('read', 'web')]

    def test_nobody_is_said_when_it_is_known(self, table):
        found = self.rows(table, ('Order.gross', 'read', 'web', 31))
        assert found['Order.gross'].state == found['Order.pin'].state == 'nobody'
        assert found['Order.close(reason)'].state == 'nobody'

    def test_not_while_a_caller_could_be_reading_it_unseen(self, table):
        found = self.rows(table, ('Order', 'silent', 'mobile', 2))
        assert found['Order.gross'].state == 'unknown'
        assert found['Order.gross'].doubts == (
            'mobile got records and does not tell what it reads',)
        # Nobody reads these, so nobody can be hiding it.
        assert found['Order.pin'].state == found['Order.close(reason)'].state == 'nobody'

    def test_not_of_a_table_that_was_not_watched_that_long(self, table):
        assert self.rows(table, watched=12 * DAY)['Order.gross'].doubts == (
            'it has been watched for 12 of the 30 days',)
        never = report(Shop, MemoryUsageStore(), now=self.NOW)
        assert {use.state for use in never} == {'unknown'}

    def test_not_of_a_field_inside_a_message(self, table):
        assert self.rows(table)['Line.colour'].state == 'unknown'


def shared_table():
    return TABLE


class TestTheCommand:
    @pytest.fixture(autouse=True)
    def settings_name_the_table(self, monkeypatch):
        monkeypatch.setenv('DJANGO_SETTINGS_MODULE', 'tests.settings')
        TABLE._rows.clear()

    def run(self, *arguments):
        with override_settings(REMOTE_MODEL_USAGE_STORE=f'{__name__}.shared_table'):
            return main(['contract', 'usage', *arguments])

    def test_it_fails_while_somebody_uses_it_and_says_who(self, capsys):
        import time
        now = time.time()
        TABLE.record('shop.v0', {('v0', 'called', 'reports'): now, ('v0', 'called', ''): now},
                     {('v0', 'since', ''): now - 90 * DAY})
        assert self.run(f'{__name__}:Old') == 1
        out = capsys.readouterr().out

        assert re_spaces(out).startswith('shop v0, the last 30 days v0 IN USE use v1')
        assert 'called reports' in re_spaces(out) and '(not identified)' in out
        assert 'Not to be removed yet: v0.' in out

    def test_and_passes_when_nobody_does(self, capsys):
        import time
        TABLE.record('shop.v0', {}, {('v0', 'since', ''): time.time() - 90 * DAY})
        assert self.run(f'{__name__}:Old', '--days', '60', '--json') == 0
        assert json.loads(capsys.readouterr().out)['deprecated'][0]['state'] == 'nobody'

    def test_with_no_table_it_says_where_to_put_one(self, capsys):
        assert main(['contract', 'usage', f'{__name__}:Old']) == 2
        assert 'REMOTE_MODEL_USAGE_STORE is not set' in capsys.readouterr().err


def re_spaces(text):
    return ' '.join(text.split())
