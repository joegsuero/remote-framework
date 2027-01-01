"""The events a service writes with its records, and the relay that sends them."""
import asyncio
import datetime
import logging
import os
import signal
import sys
import textwrap
import threading
from decimal import Decimal

import pytest

sa = pytest.importorskip('sqlalchemy')

from remote_framework import (  # noqa: E402
    DomainEvent,
    Field,
    Resource,
    contract_of,
    request_context,
    service,
)
from remote_framework.cli import main  # noqa: E402
from remote_framework.concurrency import restore  # noqa: E402
from remote_framework.context import current_context  # noqa: E402
from remote_framework.exceptions import ConfigurationError  # noqa: E402
from remote_framework.handler import MemoryStore, ResourceHandler  # noqa: E402
from remote_framework.outbox import (  # noqa: E402
    Event,
    Outbox,
    Passed,
    SQLAlchemyOutbox,
    outbox_table,
)
from remote_framework.sqlalchemy_store import (  # noqa: E402
    AsyncSQLAlchemyStore,
    SQLAlchemyStore,
    table_for,
)
from tests.databases import POSTGRES_URL, async_engine_on, engine_on  # noqa: E402

ALL = ['list', 'get', 'create', 'update', 'delete']


@service(name='orders', version='v1')
class Orders:
    class Order(Resource, operations=ALL):
        id: int = Field(pk=True)
        ref: str = Field(max_length=20)
        total: Decimal = Field(default=Decimal(0))

    class OrderPlaced(DomainEvent):
        ref: str
        order: int = Field(ref='Order', default=0)
        total: Decimal = Field(ge=0, default=Decimal(0))


class Queue:
    """What ``send`` reaches: a list, and what it cannot take."""

    def __init__(self):
        self.events, self.refused, self.down = [], set(), False

    def send(self, event):
        if self.down or event.data.get('ref') in self.refused:
            raise OSError('redis://user:hunter2@queue is away')
        self.events.append(event)

    @property
    def refs(self):
        return [event.data.get('ref') for event in self.events]


@pytest.fixture
def queue():
    return Queue()


@pytest.fixture(params=['sqlalchemy', 'django', 'django-naive'])
def outbox(request, queue):
    """An outbox of each kind, with ``.due_now()`` to stop waiting for a retry."""
    if request.param != 'sqlalchemy':
        request.getfixturevalue('db')
        # Without USE_TZ Django keeps local times, here four hours behind.
        changed = request.getfixturevalue('settings')
        changed.USE_TZ, changed.TIME_ZONE = request.param == 'django', 'America/Santo_Domingo'
        from remote_framework.django.outbox import DjangoOutbox
        from tests.serverapp.models import Evento
        made = DjangoOutbox(Evento, queue.send)
        made.due_now = lambda: Evento.objects.update(due=datetime.datetime(
            2000, 1, 1, tzinfo=datetime.timezone.utc if changed.USE_TZ else None))
        made.rows = lambda: list(Evento.objects.order_by('pk'))
        made.put = lambda ref: made.write(Event.now('placed', {'ref': ref}))
        made.put_event = made.write
        return made
    engine = engine_on()
    table = outbox_table(sa.MetaData())
    table.metadata.create_all(engine)
    made = SQLAlchemyOutbox(table, lambda: engine, queue.send)

    def run(statement):
        with engine.begin() as connection:
            return connection.execute(statement)
    made.due_now = lambda: run(table.update().values(due=datetime.datetime(2000, 1, 1)))
    made.rows = lambda: run(table.select().order_by(table.c.id)).all()

    def put(event):
        with engine.begin() as connection:
            made.write(event, connection)
    made.put = lambda ref: put(Event.now('placed', {'ref': ref}))
    made.put_event = put
    return made


class TestTheRelay:
    def test_sends_the_oldest_first_and_leaves_nothing(self, outbox, queue):
        for ref in 'abc':
            outbox.put(ref)
        assert outbox.waiting() == 3

        assert outbox.relay(batch=2) == Passed(sent=2)
        assert outbox.relay(batch=2) == Passed(sent=1)
        assert queue.refs == ['a', 'b', 'c'] and outbox.waiting() == 0
        first = queue.events[0]
        assert first.type == 'placed' and first.created.utcoffset() == datetime.timedelta(0)
        age = datetime.datetime.now(datetime.timezone.utc) - first.created
        assert datetime.timedelta(0) <= age < datetime.timedelta(minutes=1)

    def test_one_that_fails_is_put_off_and_those_sent_before_are_not_sent_again(
            self, outbox, queue, caplog):
        queue.refused.add('b')
        for ref in 'abc':
            outbox.put(ref)

        assert outbox.relay() == Passed(sent=1, failed=1)
        assert outbox.relay() == Passed(sent=1)            # past the one that fails
        assert outbox.relay() == Passed()                  # which is not due yet
        assert queue.refs == ['a', 'c']
        [left] = outbox.rows()
        assert left.data == {'ref': 'b'} and left.attempts == 1
        assert 'OSError' in caplog.text and 'hunter2' not in caplog.text

        queue.refused.clear()
        outbox.due_now()
        assert outbox.relay() == Passed(sent=1)
        assert queue.refs == ['a', 'c', 'b'] and queue.events[2].id == left.event_id

    def test_a_queue_that_is_down_is_asked_once_a_pass(self, outbox, queue, monkeypatch):
        asked = []
        monkeypatch.setattr(outbox, 'send', lambda event: asked.append(event) or 1 / 0)
        for ref in 'abc':
            outbox.put(ref)
        assert outbox.relay() == Passed(failed=1)
        assert len(asked) == 1 and outbox.waiting() == 3

    def test_an_event_is_never_given_up_and_waits_an_hour_at_most(self, outbox, queue):
        queue.down = True
        outbox.put('a')
        waits = []
        for _ in range(15):
            outbox.due_now()
            before = datetime.datetime.now(datetime.timezone.utc)
            assert outbox.relay() == Passed(failed=1)
            due = outbox.rows()[0].due
            if due.tzinfo is None:       # Django's local time, or the UTC of SQLite
                due = due.replace(tzinfo=datetime.timezone(datetime.timedelta(
                    hours=-4 if hasattr(outbox, 'model') else 0)))
            waits.append(round((due - before).total_seconds()))
        assert waits[:4] == [2, 4, 8, 16] and waits[-1] == 3600
        assert outbox.waiting() == 1

    def test_told_to_stop_it_ends_after_the_event_it_is_sending(self, outbox, queue, monkeypatch):
        stop = threading.Event()
        monkeypatch.setattr(outbox, 'send', lambda event: queue.send(event) or stop.set())
        outbox.put('a')
        outbox.put('b')
        assert outbox.relay(stop=stop) == Passed(sent=1)
        assert outbox.waiting() == 1

    def test_send_runs_in_the_context_of_the_request(self, outbox, monkeypatch):
        with request_context(user_id='7', tenant='acme', correlation_id='abc'):
            outbox.put('a')
        seen = []
        monkeypatch.setattr(outbox, 'send', lambda event: seen.append(
            (current_context().user_id, current_context().tenant)))
        outbox.relay()
        assert seen == [('7', 'acme')] and current_context().user_id is None

    def test_one_of_the_contract_leaves_the_table_as_it_was_written(self, outbox, queue):
        # The table has no column for where it comes from, which is a migration saved.
        with request_context(user_id='7'):
            event = Event.now(Orders.OrderPlaced(ref='a', total=Decimal('9.50')))
        outbox.put_event(event)
        outbox.put('b')
        assert outbox.relay() == Passed(sent=2)
        sent, free = queue.events
        assert sent == event and sent.source == '/orders' and sent.context == {'user_id': '7'}
        assert sent.read(Orders) == Orders.OrderPlaced(ref='a', total=Decimal('9.50'))
        assert free.source is None and 'specversion' not in free.to_json()


class FakeOutbox(Outbox):
    """Passes that are said beforehand."""

    def __init__(self, passes, stop):
        super().__init__(lambda event: None)
        self.passes, self.stop = list(passes), stop

    def relay(self, batch=100, stop=None):
        each = self.passes.pop(0)
        if not self.passes:
            self.stop.really_set()
        if isinstance(each, Exception):
            raise each
        return each

    write = _taken = waiting = None


class Stop(threading.Event):
    """A stop that says how long it was waited for, and waits nothing."""

    def __init__(self):
        super().__init__()
        self.waited = []

    def wait(self, timeout=None):
        self.waited.append(timeout)
        return self.is_set()

    def really_set(self):
        self.set()


class TestTheLoop:
    def waits(self, *passes, every=1.0):
        stop = Stop()
        FakeOutbox(passes, stop).run(stop, every=every, batch=10)
        return stop.waited

    def test_a_full_batch_is_followed_by_the_next_at_once(self):
        assert self.waits(Passed(10), Passed(10), Passed(3), Passed()) == [1, 1]

    def test_it_waits_longer_while_nothing_can_be_sent(self):
        failed = Passed(failed=1)
        assert self.waits(*[failed] * 7) == [2, 4, 8, 16, 30, 30, 30]
        assert self.waits(failed, failed, Passed(1, 1), Passed()) == [2, 4, 1, 1]

    def test_a_database_that_does_not_answer_does_not_end_it(self, caplog):
        assert self.waits(OSError('postgres://u:hunter2@db'), Passed()) == [2, 1]
        assert 'could not be read (OSError)' in caplog.text and 'hunter2' not in caplog.text


# --- with the write -----------------------------------------------------------------


@pytest.fixture
def orders(tmp_path, queue):
    engine = engine_on(tmp_path / 'orders.db')
    metadata = sa.MetaData()
    outbox = SQLAlchemyOutbox(outbox_table(metadata), engine, queue.send)
    table = table_for(Orders.Order, metadata)
    metadata.create_all(engine)

    def place(values):
        outbox.add('order-placed', lambda order: {
            'order': order['id'], 'ref': order['ref'], 'total': order['total']})
        if values['ref'] == 'refused-later':
            outbox.add('broken', lambda order: {'order': object()})
        return values
    return outbox, table, engine, {'create': place}


class TestWithTheWrite:
    def test_the_event_is_stored_with_the_record(self, orders, queue):
        outbox, table, engine, hooks = orders
        handler = ResourceHandler(contract_of(Orders).resource('Order'),
                                  SQLAlchemyStore(Orders.Order, table, engine), hooks=hooks)
        with request_context(user_id='7', correlation_id='abc'):
            made = handler.create({'ref': 'A-1', 'total': '9.50'})
        outbox.relay()

        [event] = queue.events
        assert event.type == 'order-placed'
        assert event.data == {'order': made['id'], 'ref': 'A-1', 'total': made['total']}
        # On the other side of the queue, for the worker's own calls.
        received = Event.from_json(event.to_json())
        assert received == event
        with restore(received.context):
            assert (current_context().user_id, current_context().correlation_id) == ('7', 'abc')

    def test_one_of_the_contract_is_checked_with_the_record(self, orders, queue):
        outbox, table, engine, _ = orders

        def place(values):
            outbox.add(lambda order: Orders.OrderPlaced(
                ref=order['ref'], order=order['id'], total=order['total']))
            return values
        store = SQLAlchemyStore(Orders.Order, table, engine)
        handler = ResourceHandler(contract_of(Orders).resource('Order'), store,
                                  hooks={'create': place})
        made = handler.create({'ref': 'A-1', 'total': '9.50'})
        with pytest.raises(ValueError, match='total less than its minimum'):
            handler.create({'ref': 'A-2', 'total': '-1'})
        outbox.relay()

        [event] = queue.events
        assert event.read(Orders) == Orders.OrderPlaced(
            ref='A-1', order=made['id'], total=Decimal('9.50'))
        with engine.connect() as connection:     # neither the second record nor its event
            assert connection.execute(sa.select(sa.func.count()).select_from(table)).scalar() == 1

    def test_and_not_when_the_record_is_not(self, orders):
        outbox, table, engine, hooks = orders
        store = SQLAlchemyStore(Orders.Order, table, engine)
        handler = ResourceHandler(contract_of(Orders).resource('Order'), store, hooks=hooks)
        with pytest.raises(TypeError):
            handler.create({'ref': 'refused-later'})
        assert outbox.waiting() == 0
        with engine.connect() as connection:
            assert connection.execute(sa.select(sa.func.count()).select_from(table)).scalar() == 0

    def test_on_the_async_store(self, orders, queue, tmp_path):
        pytest.importorskip('aiosqlite')
        outbox, table, _, hooks = orders

        async def write():
            engine = async_engine_on(tmp_path / 'orders.db')
            handler = ResourceHandler(contract_of(Orders).resource('Order'),
                                      AsyncSQLAlchemyStore(Orders.Order, table, engine),
                                      hooks=hooks)
            with request_context(user_id='7'):
                await handler.acreate({'ref': 'A-1'})
            await engine.dispose()
        asyncio.run(write())
        outbox.relay()
        assert queue.refs == ['A-1'] and queue.events[0].context['user_id'] == '7'

    def test_on_a_django_store(self, queue, transactional_db, settings):
        from remote_framework.django.outbox import DjangoOutbox
        from remote_framework.server import DjangoStore
        from tests.serverapp.models import Categoria, Evento
        settings.USE_TZ = True
        outbox = DjangoOutbox(Evento, queue.send)

        @service(name='tienda', version='v1')
        class Tienda:
            class Categoria(Resource, operations=ALL):
                id: int = Field(pk=True)
                nombre: str = Field(max_length=50)
        resource = contract_of(Tienda).resource('Categoria')

        def hook(values):
            outbox.add('category-made', lambda made: {'id': made['id'],
                                                      'x': 1 / (made['nombre'] != 'bad')})
            return values
        handler = ResourceHandler(resource, DjangoStore(resource, Categoria.objects.all()),
                                  hooks={'create': hook})
        made = handler.create({'nombre': 'tools'})
        with pytest.raises(ZeroDivisionError):
            handler.create({'nombre': 'bad'})

        # Inside a transaction of its own: the rows stay locked while they are sent.
        from django.db import connection
        assert not connection.in_atomic_block
        inside = []
        outbox.send = lambda event: queue.send(event) or inside.append(connection.in_atomic_block)
        assert outbox.relay() == Passed(sent=1) and inside == [True]
        assert queue.events[0].data['id'] == made['id'] and Categoria.objects.count() == 1
        # In the database of the write, whatever the router says.
        used = []
        settings.DATABASE_ROUTERS = [type('Elsewhere', (), {
            'db_for_write': lambda self, model, **hints: used.append(model) or 'default'})()]
        handler.create({'nombre': 'saws'})
        assert Evento not in used and outbox.waiting() == 1

    def test_in_memory_a_test_can_look_at_them(self, orders, queue):
        outbox, _, _, hooks = orders
        handler = ResourceHandler(contract_of(Orders).resource('Order'),
                                  MemoryStore(Orders.Order), hooks=hooks)
        handler.create({'ref': 'A-1'})
        assert [(event.type, event.data['ref']) for event in outbox.in_memory] == [
            ('order-placed', 'A-1')]
        assert outbox.waiting() == 0 and queue.events == []

    def test_outside_a_write_and_without_a_type_it_is_refused(self, orders):
        outbox, *_ = orders
        with pytest.raises(RuntimeError, match=r'outbox\.write\(Event\.now'):
            outbox.add('order-placed', {})
        with pytest.raises(ValueError, match='1 to 100 characters'):
            outbox.add('x' * 101, {})
        with pytest.raises(TypeError, match='takes its data too'):
            outbox.add('order-placed')
        for wrong, got in ((Orders.OrderPlaced, 'the class OrderPlaced'), (None, 'a NoneType'),
                           ({'ref': 'hunter2'}, 'a dict')):
            with pytest.raises(TypeError, match=f'function of the record .* It got {got}$'):
                outbox.add(wrong)

    def test_a_function_that_gives_no_event_writes_nothing(self, orders):
        outbox, table, engine, _ = orders

        def place(values):
            outbox.add(lambda order: {'ref': order['ref']})
            return values
        handler = ResourceHandler(contract_of(Orders).resource('Order'),
                                  SQLAlchemyStore(Orders.Order, table, engine),
                                  hooks={'create': place})
        with pytest.raises(TypeError, match='returned a dict'):
            handler.create({'ref': 'A-1'})
        assert outbox.waiting() == 0

    def test_an_async_send_is_refused(self):
        async def send(event): ...
        with pytest.raises(ConfigurationError, match='async function'):
            SQLAlchemyOutbox(None, None, send)


# --- the command ----------------------------------------------------------------------


@pytest.fixture
def project(tmp_path, monkeypatch):
    (tmp_path / 'shop_events.py').write_text(textwrap.dedent(f'''
        import sqlalchemy as sa
        from remote_framework.outbox import Event, SQLAlchemyOutbox, outbox_table
        from tests.databases import engine_on

        engine = engine_on({str(tmp_path / 'shop.db')!r})
        table = outbox_table(sa.MetaData())
        table.metadata.create_all(engine)
        sent, broken = [], set()

        def send(event):
            if event.data['ref'] in broken:
                raise OSError
            sent.append(event.data['ref'])

        outbox = SQLAlchemyOutbox(table, engine, send)

        def put(*refs):
            with engine.begin() as connection:
                for ref in refs:
                    outbox.write(Event.now('placed', {{'ref': ref}}), connection)
        '''))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, 'path', [str(tmp_path), *sys.path])
    import shop_events
    yield shop_events
    del sys.modules['shop_events']


class TestTheCommand:
    def test_once_sends_what_is_waiting(self, project, capsys):
        project.put('a', 'b', 'c')
        assert main(['relay', 'shop_events:outbox', '--once', '--batch', '2']) == 0
        assert capsys.readouterr().out == 'sent: 3, failed: 0, waiting: 0\n'
        assert project.sent == ['a', 'b', 'c']

    def test_and_exits_1_when_one_was_not(self, project, capsys):
        project.put('a', 'b')
        project.broken.add('b')
        assert main(['relay', 'shop_events:outbox', '--once']) == 1
        assert capsys.readouterr().out == 'sent: 1, failed: 1, waiting: 1\n'

    def test_it_keeps_going_until_it_is_told_to_stop(self, project, caplog):
        before = signal.getsignal(signal.SIGTERM)
        send = project.outbox.send

        def last(event):
            send(event)
            if event.data['ref'] == 'b':
                os.kill(os.getpid(), signal.SIGTERM)
        project.outbox.send = last
        project.put('a')
        later = threading.Timer(0.2, project.put, ['b'])
        later.start()
        with caplog.at_level(logging.INFO, 'remote_framework.outbox'):
            assert main(['relay', 'shop_events:outbox', '--every', '0.02']) == 0
        assert project.sent == ['a', 'b'] and caplog.text.count('events sent: 1') == 2
        assert signal.getsignal(signal.SIGTERM) is before

    @pytest.mark.parametrize('words, said', [
        (['shop_events:engine'], 'shop_events:engine is not an outbox'),
        (['shop_events:nothing'], 'shop_events has no nothing'),
        (['shop_events:outbox', '--every', '0'], 'greater than zero')])
    def test_what_is_not_one_is_said(self, project, capsys, words, said):
        assert main(['relay', *words]) == 2
        assert said in capsys.readouterr().err


# --- several at once -------------------------------------------------------------------


@pytest.mark.skipif(not POSTGRES_URL, reason='REMOTE_TEST_POSTGRES_URL names no PostgreSQL')
@pytest.mark.parametrize('kind', ['sqlalchemy', 'django'])
def test_two_relays_take_turns_on_postgresql(kind, transactional_db, settings):
    # Row locks: SQLite has none, and there it is one relay.
    settings.USE_TZ = True
    sent, both, mine = [], threading.Barrier(2, timeout=10), threading.local()

    def send(event):
        # Each holds its batch while the other has one. On the first of each relay
        # and not on the events 0 and 10: two that take rows at the same moment
        # share them out in any way, and one of them can get both.
        if not hasattr(mine, 'began'):
            mine.began = True
            both.wait()
        sent.append(event.data['n'])
    events = [Event.now('placed', {'n': n}) for n in range(20)]
    if kind == 'django':
        from remote_framework.django.outbox import DjangoOutbox
        from tests.serverapp.models import Evento
        outbox = DjangoOutbox(Evento, send)
        for event in events:
            outbox.write(event)
    else:
        engine = engine_on()
        table = outbox_table(sa.MetaData())
        table.metadata.create_all(engine)
        outbox = SQLAlchemyOutbox(table, engine, send)
        with engine.begin() as connection:
            for event in events:
                outbox.write(event, connection)

    def relay():
        from django.db import connections
        try:
            outbox.relay(10)
        finally:
            connections.close_all()
    relays = [threading.Thread(target=relay) for _ in range(2)]
    for each in relays:
        each.start()
    for each in relays:
        each.join()
    assert sorted(sent) == list(range(20)) and outbox.waiting() == 0
