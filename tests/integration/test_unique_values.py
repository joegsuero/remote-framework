"""A value another record took between the question and the write.

A store asks whether a value is taken before it writes, so two requests at once
both hear that it is free, and the database refuses the second. Over SQLAlchemy
that was a 500. What another request does in between is done here on purpose, at
the one moment it matters, instead of hoping that two threads meet there; one
test does use two threads.
"""
import asyncio
import datetime
import threading
import types
from decimal import Decimal

import pytest

sa = pytest.importorskip('sqlalchemy')

from remote_framework import Field, Resource, action, contract_of, service  # noqa: E402
from remote_framework.handler import (  # noqa: E402
    InvalidInput,
    ResourceHandler,
    Write,
    with_the_write,
)
from remote_framework.server import DjangoStore  # noqa: E402
from remote_framework.sqlalchemy_store import (  # noqa: E402
    AsyncSQLAlchemyStore,
    SQLAlchemyStore,
)
from tests.databases import (  # noqa: E402
    POSTGRES_URL,
    after_given_keys,
    async_engine_on,
    engine_on,
)
from tests.serverapp import models  # noqa: E402

only_postgresql = pytest.mark.skipif(not POSTGRES_URL, reason='SQLite has none of it')


@service(name='hall', version='v1')
class Hall:
    class Seat(Resource, operations=['list', 'get', 'create', 'update', 'delete'], batch=10):
        id: int = Field(pk=True)
        code: str = Field(max_length=20)
        room: str = Field(max_length=20)
        number: int | None
        price: int = Field(default=1)

        @action()
        def rename(self, code: str) -> 'Hall.Seat': ...

    class Room(Resource, operations=['create']):
        name: str = Field(pk=True, read_only=False, max_length=20)


SEAT, ROOM = (contract_of(Hall).resource(name) for name in ('Seat', 'Room'))
RENAME = {'rename': lambda record, code: {'code': code}}
TAKEN = {'code': ['a record with this code already exists']}
TAKEN_TOGETHER = {'non_field_errors': ['a record with this room and number already exists']}


def seat(code, room='a', number=None, **more):
    return {'code': code, 'room': room, 'number': number, 'price': 1, **more}


def tables(*rules):
    metadata = sa.MetaData()
    return types.SimpleNamespace(
        metadata=metadata,
        seats=sa.Table('seats', metadata,
                       sa.Column('id', sa.Integer, primary_key=True),
                       sa.Column('code', sa.String(20), nullable=False),
                       sa.Column('room', sa.String(20), nullable=False),
                       sa.Column('number', sa.Integer),
                       sa.Column('price', sa.Integer, nullable=False), *rules),
        rooms=sa.Table('rooms', metadata, sa.Column('name', sa.String(20), primary_key=True)),
        events=sa.Table('events', metadata, sa.Column('id', sa.Integer, primary_key=True),
                        sa.Column('seat', sa.Integer, nullable=False)))


class Shop:
    """A store of each kind over one database, called alike, and somebody else's
    writes to it."""

    def __init__(self, kind, path, rules):
        self.kind, self.path = kind, path
        self.tables = tables(*rules)
        self.engine = engine_on(path)
        self.tables.metadata.create_all(self.engine)
        with self.engine.begin() as connection:
            connection.execute(sa.insert(self.tables.seats), [
                {'id': 1, **seat('one', 'a', 1)}, {'id': 2, **seat('two', 'a', 2)}])
            after_given_keys(connection, self.tables.seats)
        self.loop = asyncio.new_event_loop() if kind == 'async' else None
        self.used = async_engine_on(path, pooled=False) if self.loop else self.engine
        self.meanwhile = []

    def store(self, resource=SEAT, table=None, **options):
        table = self.tables.seats if table is None else table
        shop, base = self, AsyncSQLAlchemyStore if self.loop else SQLAlchemyStore

        # The moment between the question and the write, alone or in a batch.
        class Interrupted(base):
            if shop.loop:
                async def _taken(self, *args):
                    return shop._answered(await super()._taken(*args))
            else:
                def _taken(self, *args):
                    return shop._answered(super()._taken(*args))
        return Interrupted(resource, table, self.used.execution_options(**options))

    def _answered(self, refused):
        while self.meanwhile:
            self.meanwhile.pop()()
        return refused

    def handler(self, resource=SEAT, table=None, **options):
        return ResourceHandler(resource, self.store(resource, table),
                               actions=RENAME if resource is SEAT else None, **options)

    def call(self, owner, name, *args, **kwargs):
        if self.loop is None:
            return getattr(owner, name)(*args, **kwargs)
        name = f'a{name}' if isinstance(owner, ResourceHandler) else name
        return self.loop.run_until_complete(getattr(owner, name)(*args, **kwargs))

    def somebody_else(self, statement):
        """Runs ``statement`` once the next question is answered."""
        def run():
            with self.engine.begin() as connection:
                connection.execute(statement)
        self.meanwhile.append(run)

    def somebody_takes(self, **values):
        self.somebody_else(sa.insert(self.tables.seats).values(values))

    def rows(self, table=None):
        table = self.tables.seats if table is None else table
        with self.engine.connect() as connection:
            return [tuple(row)[1:4] for row in connection.execute(
                sa.select(table).order_by(table.c.id))]

    def close(self):
        if self.loop is not None:
            self.loop.run_until_complete(self.used.dispose())
            self.loop.close()
        self.engine.dispose()


@pytest.fixture(params=['blocking', 'async'])
def opened(request, tmp_path):
    if request.param == 'async':
        pytest.importorskip('aiosqlite')
    made = []

    def shop(*rules):
        made.append(Shop(request.param, tmp_path / 'hall.db', rules))
        return made[-1]
    yield shop
    for each in made:
        each.close()


@pytest.fixture
def shop(opened):
    return opened(sa.UniqueConstraint('code'), sa.UniqueConstraint('room', 'number'),
                  sa.CheckConstraint('price >= 0'))


ONE, TWO = ('one', 'a', 1), ('two', 'a', 2)


def refused(shop, owner, name, *args, **kwargs):
    with pytest.raises(InvalidInput) as caught:
        shop.call(owner, name, *args, **kwargs)
    return caught.value.errors


class TestTakenBetweenTheQuestionAndTheWrite:
    def test_a_create_is_a_400_that_names_the_field(self, shop):
        shop.somebody_takes(**seat('new', 'z'))

        assert refused(shop, shop.handler(), 'create', seat('new')) == TAKEN
        assert shop.rows() == [ONE, TWO, ('new', 'z', None)]

    def test_so_is_an_update_and_the_record_stays_as_it_was(self, shop):
        shop.somebody_takes(**seat('new', 'z'))

        assert refused(shop, shop.handler(), 'update', '1', {'code': 'new', 'price': 9},
                       partial=True) == TAKEN
        assert shop.call(shop.handler(), 'get', '1')['price'] == 1

    def test_so_is_a_key_the_client_chooses(self, shop):
        rooms = shop.tables.rooms
        shop.somebody_else(sa.insert(rooms).values(name='a'))

        assert refused(shop, shop.handler(ROOM, rooms), 'create', {'name': 'a'}) \
            == {'name': ['a record with this name already exists']}

    @pytest.mark.parametrize('operation, args', [
        ('create', [seat('new', 'a', 3)]), ('update', ['1', {'number': 3}])])
    def test_values_that_are_unique_together_belong_to_no_field(self, shop, operation, args):
        shop.somebody_takes(**seat('other', 'a', 3))
        partial = {'partial': True} if operation == 'update' else {}

        assert refused(shop, shop.handler(), operation, *args, **partial) == TAKEN_TOGETHER
        assert shop.rows() == [ONE, TWO, ('other', 'a', 3)]

    def test_what_an_action_writes_is_refused_as_over_django(self, shop):
        # Nobody asks before an action's write: this needs no race.
        assert refused(shop, shop.handler(), 'act', '1', 'rename', {'code': 'two'}) == TAKEN
        assert shop.rows() == [ONE, TWO]

    def test_a_batch_writes_nothing_and_names_the_record(self, shop):
        shop.somebody_takes(**seat('new', 'z'))
        writes = [Write(4, 'create', values=seat('new')), Write(5, 'create', values=seat('b'))]

        assert refused(shop, shop.store(), 'write_many', writes) \
            == {'record 4: code': TAKEN['code']}
        assert shop.rows() == [ONE, TWO, ('new', 'z', None)]

    def test_the_event_goes_with_the_record_and_the_next_write_works(self, shop):
        def noted(values):
            with_the_write(lambda record, connection: connection.execute(
                sa.insert(shop.tables.events).values(seat=record['id'])) and None)
            return values
        handler = shop.handler(hooks={'create': noted})
        shop.somebody_takes(**seat('new', 'z'))
        refused(shop, handler, 'create', seat('new'))
        made = shop.call(handler, 'create', seat('newer'))

        with shop.engine.connect() as connection:
            assert connection.execute(sa.select(shop.tables.events.c.seat)).scalars().all() \
                == [made['id']]

    def test_a_hook_that_compensates_hears_the_same_refusal(self, shop):
        heard = []

        def compensated(values):
            try:
                yield values
            except InvalidInput as error:
                heard.append(error.errors)
                raise
        shop.somebody_takes(**seat('new', 'z'))
        refused(shop, shop.handler(hooks={'create': compensated}), 'create', seat('new'))
        assert heard == [TAKEN]

    @only_postgresql
    def test_where_a_transaction_does_not_see_who_won(self, shop):
        # The question inside the batch fixed what its transaction sees.
        shop.somebody_takes(**seat('new', 'z'))
        store = shop.store(isolation_level='REPEATABLE READ')

        assert refused(shop, store, 'write_many', [Write(0, 'create', values=seat('new'))]) \
            == {'record 0: code': TAKEN['code']}


def test_over_django_the_answer_has_the_same_shape(db, settings):
    settings.USE_TZ = True

    class Producto(Resource, operations=['create']):
        id: int = Field(pk=True)
        sku: str = Field(max_length=20)
        precio: Decimal
        alta: datetime.datetime

    class Interrupted(DjangoStore):
        def check(self, values, pk=None):
            answer = super().check(values, pk)
            models.Producto.objects.create(**values)
            return answer

    handler = ResourceHandler(contract_of(Producto),
                              Interrupted(Producto, models.Producto.objects))
    with pytest.raises(InvalidInput) as caught:
        handler.create({'sku': 'new', 'precio': '1', 'alta': '2024-01-01T00:00:00Z'})
    assert list(caught.value.errors) == ['sku']


@pytest.mark.parametrize('operation', ['create', 'update'])
def test_two_threads_that_ask_at_once_are_one_write_and_one_400(tmp_path, operation):
    shop = Shop('blocking', tmp_path / 'hall.db', [sa.UniqueConstraint('code')])
    both, answers = threading.Barrier(2, timeout=20), []

    class Together(SQLAlchemyStore):
        def check(self, *args):
            answer = super().check(*args)
            both.wait()
            return answer
    handler = ResourceHandler(SEAT, Together(SEAT, shop.tables.seats, shop.engine),
                              actions=RENAME)

    def request(key):
        try:
            answers.append((handler.create(seat('new')) if operation == 'create' else
                            handler.update(key, {'code': 'new'}, partial=True))['code'])
        except Exception as error:
            answers.append(error)
    threads = [threading.Thread(target=request, args=(key,)) for key in '12']
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    shop.close()

    [lost] = [answer for answer in answers if answer != 'new']
    assert len(answers) == 2 and isinstance(lost, InvalidInput) and lost.errors == TAKEN


class TestWhatIsNotAboutAUniqueValue:
    @pytest.mark.parametrize('operation, args', [
        ('create', [seat('new', price=-1)]), ('update', ['1', {'price': -1, 'code': 'x'}])])
    def test_another_rule_of_the_table_is_still_the_databases_error(self, shop, operation, args):
        partial = {'partial': True} if operation == 'update' else {}
        with pytest.raises(sa.exc.IntegrityError):
            shop.call(shop.handler(), operation, *args, **partial)
        assert shop.rows() == [ONE, TWO]

    @pytest.mark.parametrize('first', [
        Write(0, 'update', pk=1, values={'code': 'moved', 'number': 7}), Write(0, 'delete', pk=1)])
    def test_a_value_the_batch_had_freed_is_not_blamed(self, shop, first):
        # Rolled back, record 1 holds 'one' and its place again; what the
        # second write broke is the rule about the price.
        writes = [first, Write(1, 'create', values=seat('one', 'a', 1, price=-1))]
        with pytest.raises(sa.exc.IntegrityError):
            shop.call(shop.store(), 'write_many', writes)
        assert shop.rows() == [ONE, TWO]

    def test_nor_is_what_a_step_wrote_somewhere_else(self, shop):
        def broken(values):
            with_the_write(lambda record, connection: connection.execute(
                sa.insert(shop.tables.events).values(seat=None)) and None)
            return values
        with pytest.raises(sa.exc.IntegrityError):
            shop.call(shop.handler(hooks={'create': broken}), 'create', seat('new'))
        assert shop.rows() == [ONE, TWO]


class TestTheRulesOfTheTable:
    def test_several_columns_are_asked_together_before_the_write(self, shop):
        handler = shop.handler()
        for operation, args, errors in (
                ('create', [seat('new', 'a', 2)], TAKEN_TOGETHER),
                ('create', [seat('two', 'a', 2)], {**TAKEN, **TAKEN_TOGETHER}),
                ('update', ['1', {'number': 2}], TAKEN_TOGETHER)):
            partial = {'partial': True} if operation == 'update' else {}
            assert refused(shop, handler, operation, *args, **partial) == errors

    def test_and_what_does_not_clash_is_written(self, shop):
        handler = shop.handler()
        # Its own values, the same number in another room, and nulls, which are
        # equal to no other.
        shop.call(handler, 'update', '1', {'room': 'a', 'number': 1}, partial=True)
        for values in (seat('b2', 'b', 2), seat('null', 'a'), seat('again', 'a')):
            shop.call(handler, 'create', values)
        shop.call(handler, 'update', '3', {'number': None}, partial=True)
        assert len(shop.rows()) == 5

    def test_a_field_at_fault_already_is_not_asked_with_the_others(self, shop):
        # The number the record has is taken in that room, and is not the one sent.
        handler = shop.handler()
        shop.call(handler, 'create', seat('new', 'b', 1))
        errors = refused(shop, handler, 'update', '1',
                         {'number': 2 ** 70, 'room': 'b'}, partial=True)
        assert list(errors) == ['number']

    def test_a_table_read_from_the_database_has_them_too(self, shop):
        # Reflected, a column does not say `unique`: only its constraint does.
        read = sa.Table('seats', sa.MetaData(), autoload_with=shop.engine)
        assert not read.c.code.unique
        assert refused(shop, shop.handler(table=read), 'create', seat('two', 'a', 2)) \
            == {**TAKEN, **TAKEN_TOGETHER}

    def test_a_unique_index_is_one_of_them(self, opened):
        shop = opened(sa.Index('codes', 'code', unique=True))
        assert refused(shop, shop.handler(), 'create', seat('two')) == TAKEN
        shop.somebody_takes(**seat('new', 'z'))
        assert refused(shop, shop.handler(), 'create', seat('new')) == TAKEN

    def test_an_index_of_some_rows_refuses_only_what_the_database_does(self, opened):
        some = sa.text('price > 5')
        shop = opened(sa.Index('dear', 'code', unique=True, sqlite_where=some,
                               postgresql_where=some))
        handler = shop.handler()
        assert shop.call(handler, 'create', seat('one'))['code'] == 'one'
        shop.call(handler, 'create', seat('dear', price=6))
        with pytest.raises(sa.exc.IntegrityError):
            shop.call(handler, 'create', seat('dear', price=6))

    @only_postgresql
    def test_a_rule_kept_at_the_commit_lets_a_batch_swap_two_values(self, opened):
        shop = opened(sa.UniqueConstraint('code', deferrable=True, initially='DEFERRED'))
        shop.call(shop.store(), 'write_many', [
            Write(0, 'update', pk=1, values={'code': 'two'}),
            Write(1, 'update', pk=2, values={'code': 'one'})])
        assert [row[0] for row in shop.rows()] == ['two', 'one']
