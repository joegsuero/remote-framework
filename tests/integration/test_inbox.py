"""An event the queue brings twice is applied once, and one that failed is applied later."""
import asyncio
import datetime
import subprocess
import sys
import textwrap
import threading

import pytest

sa = pytest.importorskip('sqlalchemy')

from remote_framework import DomainEvent, Field, Resource, service  # noqa: E402
from remote_framework.exceptions import ConfigurationError  # noqa: E402
from remote_framework.inbox import SQLAlchemyInbox, inbox_table  # noqa: E402
from remote_framework.outbox import (  # noqa: E402
    Event,
    SQLAlchemyOutbox,
    outbox_table,
)
from tests.databases import POSTGRES_URL, engine_on  # noqa: E402

WEEK = datetime.timedelta(days=7)


@service(name='orders', version='v1')
class Orders:
    class Order(Resource):
        id: int = Field(pk=True)

    class OrderPlaced(DomainEvent):
        order: int = Field(ref='Order')


def placed(order=7):
    return Event.now(Orders.OrderPlaced(order=order))


class Billing:
    """A service that writes one invoice for each event: ``.bill`` is its handler, and
    ``.orders()`` what it has written."""

    def __init__(self, inbox, bill, orders, rows, age):
        self.inbox, self.bill, self.orders, self.rows, self.age = inbox, bill, orders, rows, age

    def once(self, event, name='bill-order'):
        return self.inbox.once(name, event, self.bill)


def on_sqlalchemy(path=None):
    engine, metadata = engine_on(path), sa.MetaData()
    # No unique column: what keeps an invoice from being written twice is the inbox.
    invoices = sa.Table('invoices', metadata, sa.Column('id', sa.Integer, primary_key=True),
                        sa.Column('order', sa.Integer, nullable=False))
    table = inbox_table(metadata)
    metadata.create_all(engine)

    def run(statement):
        with engine.begin() as connection:
            result = connection.execute(statement)
            return result.all() if result.returns_rows else result
    return Billing(
        SQLAlchemyInbox(table, lambda: engine),
        lambda event, connection: connection.execute(
            invoices.insert().values(order=event.read(Orders).order)),
        lambda: [row.order for row in run(sa.select(invoices).order_by(invoices.c.id))],
        lambda: run(sa.select(table)),
        lambda by: run(table.update().values(
            handled=datetime.datetime.now(datetime.timezone.utc) - by)))


def on_django():
    from django.utils import timezone

    from remote_framework.django.inbox import DjangoInbox
    from tests.serverapp.models import Categoria, Recibido

    def bill(event, connection):
        assert connection.in_atomic_block
        Categoria.objects.create(nombre=str(event.read(Orders).order))
    return Billing(
        DjangoInbox(Recibido), bill,
        lambda: [int(each.nombre) for each in Categoria.objects.order_by('pk')],
        lambda: list(Recibido.objects.all()),
        lambda by: Recibido.objects.update(handled=timezone.now() - by))


@pytest.fixture(params=['sqlalchemy', *(pytest.param(kind, marks=pytest.mark.django_db)
                                        for kind in ('django', 'django-naive'))])
def billing(request):
    if request.param == 'sqlalchemy':
        return on_sqlalchemy()
    settings = request.getfixturevalue('settings')
    settings.USE_TZ, settings.TIME_ZONE = request.param == 'django', 'America/Santo_Domingo'
    return on_django()


class TestOnce:
    def test_the_second_time_nothing_runs(self, billing):
        event = placed()
        assert billing.once(event) is True
        assert billing.once(Event.from_json(event.to_json())) is False
        assert billing.once(placed(8)) is True
        assert billing.orders() == [7, 8]
        [first, _] = sorted(billing.rows(), key=lambda row: row.event_id != event.id)
        assert (first.name, first.event_id) == ('bill-order', event.id)

    def test_one_that_failed_is_handled_when_it_comes_again(self, billing):
        event, bill = placed(), billing.bill

        def fail(event, connection):
            bill(event, connection)
            raise OSError('the disk is full')
        billing.bill = fail
        for _ in range(2):
            with pytest.raises(OSError, match='disk'):
                billing.once(event)
        assert billing.orders() == [] and billing.rows() == []

        billing.bill = bill
        assert billing.once(event) is True and billing.orders() == [7]

    def test_two_things_done_with_one_event_are_told_apart(self, billing):
        event = placed()
        assert billing.once(event, 'bill-order') and billing.once(event, 'count-order')
        assert billing.orders() == [7, 7]
        assert not billing.once(event, 'bill-order') and not billing.once(event, 'count-order')

    def test_an_id_is_of_whoever_gave_it(self, billing):
        mine = Event('1', 'orders.v1.OrderPlaced', placed().created, {'order': 1}, {}, '/orders')
        theirs = Event('1', 'orders.v1.OrderPlaced', mine.created, {'order': 2}, {}, '/shop')
        nobodys = Event('1', 'orders.v1.OrderPlaced', mine.created, {'order': 3})
        assert [billing.once(each) for each in (mine, theirs, nobodys, mine)] == [
            True, True, True, False]
        assert billing.orders() == [1, 2, 3]

    def test_ids_of_any_length_that_differ_at_the_end_or_in_case(self, billing):
        made = [Event(id, 'orders.v1.OrderPlaced', placed().created, {'order': number})
                for number, id in enumerate(['x' * 500 + 'a', 'x' * 500 + 'b', 'AbC', 'aBc'])]
        assert all(billing.once(each) for each in made)
        assert billing.orders() == [0, 1, 2, 3]

    def test_what_is_old_is_forgotten(self, billing):
        old, recent = placed(1), placed(2)
        billing.once(old)
        billing.age(WEEK + datetime.timedelta(hours=1))
        billing.once(recent)
        assert billing.inbox.forget(older_than=WEEK) == 1
        assert [row.event_id for row in billing.rows()] == [recent.id]
        assert billing.once(recent) is False
        assert billing.once(old) is True           # as the guide warns
        assert billing.inbox.forget(older_than=WEEK) == 0

    def test_what_would_go_wrong_in_silence_is_refused(self, billing):
        async def bill(event, connection): ...
        with pytest.raises(ConfigurationError, match='asyncio.to_thread'):
            billing.inbox.once('bill-order', placed(), bill)
        for name in ('', 'x' * 101, None):
            with pytest.raises(ValueError, match='1 to 100 characters'):
                billing.once(placed(), name)
        assert billing.rows() == []

    def test_a_handler_that_undid_its_transaction_is_not_taken_for_done(self, billing):
        if hasattr(billing.inbox, 'model'):
            from django.db import transaction

            def undo(event, connection):
                transaction.set_rollback(True)
        else:
            def undo(event, connection):
                connection.exec_driver_sql('ROLLBACK')
                connection.exec_driver_sql('BEGIN')
        billing.bill = undo
        with pytest.raises(Exception, match='undone|current transaction|until the end'):
            billing.once(placed())

    @pytest.mark.skipif(not POSTGRES_URL, reason='SQLite goes on after a statement that failed')
    def test_nor_is_one_that_caught_an_error_of_the_database(self, billing):
        """PostgreSQL undoes that transaction at its commit, and reports no error."""
        bill = billing.bill

        def careless(event, connection):
            bill(event, connection)
            try:
                if hasattr(billing.inbox, 'model'):
                    connection.cursor().execute('SELECT 1/0')
                else:
                    connection.exec_driver_sql('SELECT 1/0')
            except Exception:
                pass
        billing.bill = careless
        with pytest.raises(Exception, match='transaction'):
            billing.once(placed())


class TestTwoWorkers:
    def race(self, billing, *bills, event=None):
        """Each handler in a thread of its own, the second once the first is inside."""
        event, answers, inside = event or placed(), [None] * len(bills), threading.Event()

        def work(index):
            def bill(event, connection):
                inside.set()
                bills[index](event, connection)
            try:
                answers[index] = billing.inbox.once('bill-order', event, bill)
            except Exception as error:
                answers[index] = error
            finally:
                if hasattr(billing.inbox, 'model'):
                    from django.db import connections
                    connections.close_all()
        threads = [threading.Thread(target=work, args=(index,)) for index in range(len(bills))]
        threads[0].start()
        assert inside.wait(10)
        for thread in threads[1:]:
            thread.start()
        for thread in threads:
            thread.join(20)
        return answers

    @pytest.fixture(params=['sqlalchemy', pytest.param(
        'django', marks=pytest.mark.django_db(transaction=True))])
    def billing(self, request, tmp_path):
        if request.param == 'sqlalchemy':
            return on_sqlalchemy(tmp_path / 'billing.db')
        if not POSTGRES_URL:
            pytest.skip("Django's SQLite in memory is one connection for every thread")
        return on_django()

    def slowly(self, billing, fail=False):
        def bill(event, connection):
            billing.bill(event, connection)
            threading.Event().wait(0.3)
            if fail:
                raise OSError('died here')
        return bill

    def test_with_the_same_event_one_waits_and_finds_it_done(self, billing):
        assert self.race(billing, self.slowly(billing), billing.bill) == [True, False]
        assert billing.orders() == [7]

    def test_and_does_it_when_the_first_fails(self, billing):
        first, second = self.race(billing, self.slowly(billing, fail=True), billing.bill)
        assert isinstance(first, OSError) and second is True
        assert billing.orders() == [7]


@pytest.mark.skipif(not POSTGRES_URL, reason='SQLite in memory has no connection to lose')
@pytest.mark.django_db(transaction=True)
def test_a_worker_goes_on_after_the_database_restarts():
    """A consumer serves no request, so nobody else gives up its dead connection."""
    from django.db import connection
    billing = on_django()
    assert billing.once(placed())
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_backend_pid()')
        [pid] = cursor.fetchone()
    with engine_on().connect() as other:
        other.exec_driver_sql(f'SELECT pg_terminate_backend({pid})')
    assert billing.once(placed(8)) and billing.orders() == [7, 8]


class TestTheWholeWay:
    def test_a_relay_that_dies_sends_it_twice_and_it_is_applied_once(self, tmp_path):
        """From the record of one service to the record of another, with both deaths."""
        engine, metadata, queue = engine_on(tmp_path / 'orders.db'), sa.MetaData(), []
        outbox = SQLAlchemyOutbox(outbox_table(metadata), engine,
                                  lambda event: queue.append(event.to_json()))
        metadata.create_all(engine)
        with engine.begin() as connection:
            outbox.write(placed(), connection)

        class Died(BaseException):
            pass

        def and_die(event):
            queue.append(event.to_json())
            raise Died
        send, outbox.send = outbox.send, and_die
        with pytest.raises(Died):
            outbox.relay()                 # sent, and not deleted
        outbox.send = send
        outbox.relay()
        assert len(queue) == 2 and outbox.waiting() == 0

        billing = on_sqlalchemy(tmp_path / 'billing.db')
        assert [billing.once(Event.from_json(raw)) for raw in queue] == [True, False]
        assert billing.orders() == [7]

    def test_a_handler_can_send_events_of_its_own_with_what_it_writes(self, tmp_path):
        billing = on_sqlalchemy(tmp_path / 'billing.db')
        engine = billing.inbox.engine
        outbox = SQLAlchemyOutbox(outbox_table(sa.MetaData()), engine, lambda event: None)
        outbox.table.metadata.create_all(engine)

        def bill(event, connection):
            outbox.write(Event.now('invoice-made', {}), connection)
            if fail:
                raise OSError
        event, fail = placed(), True
        with pytest.raises(OSError):
            billing.inbox.once('bill-order', event, bill)
        assert outbox.waiting() == 0
        fail = False
        assert [billing.inbox.once('bill-order', event, bill) for _ in range(2)] == [True, False]
        assert outbox.waiting() == 1

    def test_from_a_consumer_on_an_event_loop(self, tmp_path):
        billing = on_sqlalchemy(tmp_path / 'billing.db')
        event = placed()

        async def consume():
            return [await asyncio.to_thread(billing.once, event) for _ in range(2)]
        assert asyncio.run(consume()) == [True, False]

    @pytest.mark.skipif(bool(POSTGRES_URL), reason='the process makes its own database')
    def test_a_process_killed_in_the_middle_leaves_nothing_done(self, tmp_path):
        code = textwrap.dedent(f'''
            import os, sys
            import sqlalchemy as sa
            from tests.integration.test_inbox import Event, on_sqlalchemy
            billing = on_sqlalchemy({str(tmp_path / 'billing.db')!r})
            event = Event.from_json(sys.stdin.read())
            bill = billing.bill
            def killed(event, connection):
                bill(event, connection)
                os._exit(9)
            if sys.argv[1] == 'killed':
                billing.bill = killed
            print(billing.once(event), billing.orders())
            ''')

        def run(how):
            return subprocess.run([sys.executable, '-c', code, how], input=event.to_json(),
                                  capture_output=True, text=True)
        event = placed()
        assert run('killed').returncode == 9
        assert run('well').stdout == 'True [7]\n'
        assert run('again').stdout == 'False [7]\n'
