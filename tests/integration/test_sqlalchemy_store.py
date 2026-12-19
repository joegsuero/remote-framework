"""The SQLAlchemy stores on their own: what the conformance suite does not ask."""
import asyncio
import datetime
import importlib.util
from decimal import Decimal

import pytest

sa = pytest.importorskip('sqlalchemy')

# The async store's tests need an async driver and greenlet (the test extras
# have both); without them, the blocking store's tests still run.
needs_aiosqlite = pytest.mark.skipif(
    importlib.util.find_spec('aiosqlite') is None
    or importlib.util.find_spec('greenlet') is None,
    reason="needs aiosqlite and greenlet: pip install 'sqlalchemy[asyncio]' aiosqlite")

from remote_framework import Field, Resource, contract_of  # noqa: E402
from remote_framework.binding.rest import parse_list  # noqa: E402
from remote_framework.exceptions import ConfigurationError  # noqa: E402
from remote_framework.handler import InvalidInput, ResourceHandler, with_the_write  # noqa: E402
from remote_framework.sqlalchemy_store import (  # noqa: E402
    AsyncSQLAlchemyStore,
    SQLAlchemyStore,
    table_for,
)


class Nota(Resource, operations=['list', 'get', 'create', 'update']):
    id: int = Field(pk=True)
    codigo: str = Field(max_length=20, filterable=['exact'])
    texto: str = Field(max_length=200, filterable=['contains', 'startswith'])
    cuando: datetime.datetime = Field(filterable=['gte'], orderable=True)
    importe: Decimal | None = Field(filterable=['gt'])


def table(**overrides):
    metadata = sa.MetaData()
    columns = {
        'id': sa.Column('id', sa.Integer, primary_key=True, autoincrement=True),
        'codigo': sa.Column('codigo', sa.String(20), unique=True, nullable=False),
        'texto': sa.Column('texto', sa.String(200), nullable=False),
        'cuando': sa.Column('cuando', sa.DateTime, nullable=False),
        'importe': sa.Column('importe', sa.Numeric(12, 2), nullable=True),
    }
    columns.update(overrides)
    return metadata, sa.Table('notas', metadata, *[c for c in columns.values() if c is not None])


@pytest.fixture
def handler():
    engine = sa.create_engine('sqlite://')
    metadata, notas = table()
    metadata.create_all(engine)
    store = SQLAlchemyStore(Nota, notas, engine)
    handler = ResourceHandler(contract_of(Nota), store)
    for codigo, texto in (('a', '50% off'), ('b', '500 off'), ('c', 'a_b'), ('d', 'axb')):
        handler.create({'codigo': codigo, 'texto': texto,
                        'cuando': '2024-01-01T12:00:00+02:00', 'importe': '1.50'})
    return handler


def codigos(handler, **params):
    query = parse_list(contract_of(Nota), [(k, [v]) for k, v in params.items()])
    return [r['codigo'] for r in handler.list(query).records]


class TestTheAnswersAreTheOrms:
    def test_wildcards_in_a_text_lookup_are_matched_literally(self, handler):
        # Unescaped, '50%' would match '500 off' too, and 'a_b' would match 'axb'.
        assert codigos(handler, texto__contains='50%') == ['a']
        assert codigos(handler, texto__startswith='a_') == ['c']

    def test_a_datetime_with_another_offset_is_stored_as_utc_and_read_with_one(self, handler):
        record = handler.get('1')

        assert record['cuando'] == '2024-01-01T10:00:00Z'
        assert codigos(handler, cuando__gte='2024-01-01T11:00:00+01:00') == ['a', 'b', 'c', 'd']
        assert codigos(handler, cuando__gte='2024-01-01T10:00:01Z') == []

    def test_a_unique_column_refuses_a_duplicate_with_a_400(self, handler):
        with pytest.raises(InvalidInput) as caught:
            handler.create({'codigo': 'a', 'texto': 'x', 'cuando': '2024-01-01T00:00:00Z'})

        assert 'codigo' in caught.value.errors

    def test_an_update_may_keep_its_own_unique_value(self, handler):
        assert handler.update('1', {'codigo': 'a', 'texto': 'nuevo'}, partial=True)['texto'] == 'nuevo'


class TestItRefusesATableItCannotHonour:
    @pytest.mark.parametrize('overrides, expected', [
        ({'texto': None}, 'has no column texto'),
        ({'importe': sa.Column('importe', sa.String(10))}, 'the contract says Decimal'),
        ({'texto': sa.Column('texto', sa.String(200), nullable=True)}, 'admits NULL'),
        ({'codigo': sa.Column('codigo', sa.String(50), unique=True)}, 'at most 20'),
        ({'id': sa.Column('id', sa.String(10), primary_key=True)}, 'the contract says int'),
    ])
    def test_every_problem_is_named(self, overrides, expected):
        _, notas = table(**overrides)

        with pytest.raises(ConfigurationError, match=expected):
            SQLAlchemyStore(Nota, notas, sa.create_engine('sqlite://'))


@needs_aiosqlite
class TestItRefusesTheOtherKindOfEngine:
    def test_the_blocking_store_names_the_async_one_for_an_async_engine(self):
        from sqlalchemy.ext.asyncio import create_async_engine
        _, notas = table()

        with pytest.raises(ConfigurationError, match='use AsyncSQLAlchemyStore'):
            SQLAlchemyStore(Nota, notas, create_async_engine('sqlite+aiosqlite://'))

    def test_the_async_store_names_the_blocking_one_for_an_engine(self):
        _, notas = table()

        with pytest.raises(ConfigurationError, match='use SQLAlchemyStore'):
            AsyncSQLAlchemyStore(Nota, notas, sa.create_engine('sqlite://'))

    def test_the_async_store_checks_the_table_as_the_blocking_one_does(self):
        from sqlalchemy.ext.asyncio import create_async_engine
        _, notas = table(texto=None)

        with pytest.raises(ConfigurationError, match='has no column texto'):
            AsyncSQLAlchemyStore(Nota, notas, create_async_engine('sqlite+aiosqlite://'))


# --- the async store (ADR-046) ------------------------------------------------------------

def awaited(scenario):
    """``scenario(handler, store)`` on one loop, over a fresh in-memory database.

    One loop for the whole test: the engine's pool belongs to the loop that
    first used it. StaticPool, so that every checkout sees the same memory.
    """
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import StaticPool

    async def run():
        engine = create_async_engine('sqlite+aiosqlite://', poolclass=StaticPool)
        metadata, notas = table()
        try:
            async with engine.begin() as connection:
                await connection.run_sync(metadata.create_all)
            store = AsyncSQLAlchemyStore(Nota, notas, engine)
            handler = ResourceHandler(contract_of(Nota), store)
            for codigo, texto in (('a', '50% off'), ('b', '500 off'), ('c', 'a_b'),
                                  ('d', 'axb')):
                await handler.acreate({'codigo': codigo, 'texto': texto,
                                       'cuando': '2024-01-01T12:00:00+02:00',
                                       'importe': '1.50'})
            return await scenario(handler, store)
        finally:
            await engine.dispose()
    return asyncio.run(run())


async def acodigos(handler, **params):
    query = parse_list(contract_of(Nota), [(k, [v]) for k, v in params.items()])
    return [r['codigo'] for r in (await handler.alist(query)).records]


@needs_aiosqlite
class TestTheAsyncStoreAnswersAsTheBlockingOne:
    def test_it_is_served_on_the_loop_and_refused_without_one(self):
        async def scenario(handler, store):
            return handler.asynchronous
        assert awaited(scenario)

        async def blocking(handler, store):
            with pytest.raises(ConfigurationError, match='asynchronous'):
                handler.get('1')
        awaited(blocking)

    def test_wildcards_in_a_text_lookup_are_matched_literally(self):
        async def scenario(handler, store):
            return (await acodigos(handler, texto__contains='50%'),
                    await acodigos(handler, texto__startswith='a_'))

        assert awaited(scenario) == (['a'], ['c'])

    def test_a_datetime_with_another_offset_is_stored_as_utc_and_read_with_one(self):
        async def scenario(handler, store):
            return ((await handler.aget('1'))['cuando'],
                    await acodigos(handler, cuando__gte='2024-01-01T10:00:01Z'))

        assert awaited(scenario) == ('2024-01-01T10:00:00Z', [])

    def test_a_unique_column_refuses_a_duplicate_with_a_400(self):
        async def scenario(handler, store):
            with pytest.raises(InvalidInput) as caught:
                await handler.acreate({'codigo': 'a', 'texto': 'x',
                                       'cuando': '2024-01-01T00:00:00Z'})
            return caught.value.errors

        assert 'codigo' in awaited(scenario)

    def test_an_update_may_keep_its_own_unique_value(self):
        async def scenario(handler, store):
            return (await handler.aupdate('1', {'codigo': 'a', 'texto': 'nuevo'},
                                          partial=True))['texto']

        assert awaited(scenario) == 'nuevo'

    def test_a_delete_answers_whether_there_was_a_row(self):
        async def scenario(handler, store):
            return await store.delete(1), await store.delete(1), await store.get(1)

        assert awaited(scenario) == (True, False, None)


# --- with_the_write on the async store (ADR-044, ADR-046) -----------------------------------

def eventos_table(metadata):
    return sa.Table('eventos', metadata,
                    sa.Column('id', sa.Integer, primary_key=True, autoincrement=True),
                    sa.Column('nota', sa.Integer, nullable=False))


def with_outbox(scenario):
    """``scenario(handler, store, eventos)``, with an events table beside the notes."""
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import StaticPool

    async def run():
        engine = create_async_engine('sqlite+aiosqlite://', poolclass=StaticPool)
        metadata, notas = table()
        eventos = eventos_table(metadata)
        try:
            async with engine.begin() as connection:
                await connection.run_sync(metadata.create_all)
            store = AsyncSQLAlchemyStore(Nota, notas, engine)
            return await scenario(store, eventos, engine)
        finally:
            await engine.dispose()
    return asyncio.run(run())


NUEVA = {'codigo': 'z', 'texto': 'nueva', 'cuando': '2024-01-01T00:00:00Z'}


async def written(engine, eventos):
    async with engine.connect() as connection:
        return [row.nota for row in await connection.execute(sa.select(eventos))]


@needs_aiosqlite
class TestTheAsyncStoreRunsTheStepInsideTheWrite:
    def test_a_plain_step_gets_a_plain_connection_on_the_same_transaction(self):
        # A step written for SQLAlchemyStore runs here unchanged: run_sync
        # hands it a Connection, and its insert commits with the record.
        async def scenario(store, eventos, engine):
            seen = []

            def al_crear(values):
                def anotar(record, connection):
                    seen.append(type(connection).__name__)
                    connection.execute(sa.insert(eventos).values(nota=record['id']))
                with_the_write(anotar)
                return values
            handler = ResourceHandler(contract_of(Nota), store, hooks={'create': al_crear})
            created = await handler.acreate(NUEVA)
            return seen, created['id'], await written(engine, eventos)

        seen, pk, events = with_outbox(scenario)
        assert seen == ['Connection'] and events == [pk]

    def test_an_async_step_gets_the_async_connection_and_is_awaited(self):
        async def scenario(store, eventos, engine):
            async def al_crear(values):
                async def anotar(record, connection):
                    await connection.execute(sa.insert(eventos).values(nota=record['id']))
                with_the_write(anotar)
                return values
            handler = ResourceHandler(contract_of(Nota), store, hooks={'create': al_crear})
            created = await handler.acreate(NUEVA)
            return created['id'], await written(engine, eventos)

        pk, events = with_outbox(scenario)
        assert events == [pk]

    @pytest.mark.parametrize('operation', ['create', 'update', 'delete'])
    def test_a_step_that_fails_takes_the_write_with_it(self, operation):
        async def scenario(store, eventos, engine):
            await store.create(dict(NUEVA, cuando=datetime.datetime(
                2024, 1, 1, tzinfo=datetime.timezone.utc)))

            async def broken(record, connection):
                await connection.execute(sa.insert(eventos).values(nota=record['id']))
                raise RuntimeError('the outbox is full')

            def hook(*args):
                with_the_write(broken)
                return args[0] if operation != 'delete' else None
            handler = ResourceHandler(contract_of(Nota), store, hooks={operation: hook})
            with pytest.raises(RuntimeError, match='outbox is full'):
                if operation == 'create':
                    await handler.acreate(dict(NUEVA, codigo='y'))
                elif operation == 'update':
                    await handler.aupdate('1', {'texto': 'cambiada'}, partial=True)
                else:
                    await handler.adelete('1')
            listed, count = await store.list(parse_list(contract_of(Nota), []), 10, 0)
            return [(r['codigo'], r['texto']) for r in listed], await written(engine, eventos)

        assert with_outbox(scenario) == ([('z', 'nueva')], [])

    def test_a_plain_step_that_returns_a_coroutine_is_refused_and_nothing_is_written(self):
        # A lambda around an async function looks plain: it would be run on
        # the plain connection, its coroutine dropped, and the record stored
        # without the event. Refused instead, and the record goes too.
        async def scenario(store, eventos, engine):
            async def anotar(record, connection):
                pass  # pragma: no cover - never awaited

            def al_crear(values):
                with_the_write(lambda record, connection: anotar(record, connection))
                return values
            handler = ResourceHandler(contract_of(Nota), store, hooks={'create': al_crear})
            with pytest.raises(ConfigurationError, match='returned something to await'):
                await handler.acreate(NUEVA)
            return (await store.list(parse_list(contract_of(Nota), []), 10, 0))[1]

        assert with_outbox(scenario) == 0


class TestTheBlockingStoreRefusesAStepItCannotAwait:
    def test_an_async_step_is_refused_and_the_record_is_not_stored(self, handler):
        # Before ADR-046 the coroutine was dropped: the event lost, the
        # record stored, and nothing said so.
        async def anotar(record, connection):
            pass  # pragma: no cover - never awaited

        def al_crear(values):
            with_the_write(anotar)
            return values
        hooked = ResourceHandler(contract_of(Nota), handler.store, hooks={'create': al_crear})

        with pytest.raises(ConfigurationError, match='AsyncSQLAlchemyStore'):
            hooked.create({'codigo': 'z', 'texto': 'x', 'cuando': '2024-01-01T00:00:00Z'})
        assert codigos(handler) == ['a', 'b', 'c', 'd']


class TestReady:
    """What GET /_ready asks the store (ADR-048): the database, and the table."""

    def test_the_blocking_store_is_ready_with_its_table_and_not_without(self):
        engine = sa.create_engine('sqlite://')
        metadata, notas = table()
        store = SQLAlchemyStore(Nota, notas, engine)
        with pytest.raises(sa.exc.OperationalError):
            store.ready()                         # no table yet

        metadata.create_all(engine)
        assert store.ready() is True

    @needs_aiosqlite
    def test_the_async_store_is_ready_with_its_table_and_not_without(self):
        from sqlalchemy.ext.asyncio import create_async_engine
        from sqlalchemy.pool import StaticPool

        async def scenario():
            engine = create_async_engine('sqlite+aiosqlite://', poolclass=StaticPool)
            metadata, notas = table()
            store = AsyncSQLAlchemyStore(Nota, notas, engine)
            try:
                with pytest.raises(sa.exc.OperationalError):
                    await store.ready()
                async with engine.begin() as connection:
                    await connection.run_sync(metadata.create_all)
                return await store.ready()
            finally:
                await engine.dispose()

        assert asyncio.run(scenario()) is True


class TestTheTableFromTheContract:
    """``table_for`` (ADR-053): the table the store checks for, declared once."""

    def test_has_a_column_of_the_type_each_field_needs(self):
        notas = table_for(Nota, sa.MetaData())

        assert notas.name == 'notas'
        assert [c.name for c in notas.columns] == ['id', 'codigo', 'texto', 'cuando', 'importe']
        assert isinstance(notas.c.codigo.type, sa.String) and notas.c.codigo.type.length == 20
        assert isinstance(notas.c.cuando.type, sa.DateTime) and notas.c.cuando.type.timezone
        assert isinstance(notas.c.importe.type, sa.Numeric)

    def test_null_only_where_the_contract_allows_it(self):
        notas = table_for(Nota, sa.MetaData())

        assert [c.name for c in notas.columns if c.nullable] == ['importe']

    def test_the_key_the_server_assigns_autoincrements(self):
        notas = table_for(Nota, sa.MetaData())

        assert notas.c.id.primary_key and notas.c.id.autoincrement is True

    def test_a_uuid_key_the_server_assigns_gets_one(self):
        import uuid

        class Ficha(Resource, operations=['create']):
            id: uuid.UUID = Field(pk=True)
            nombre: str = Field(max_length=10)

        fichas = table_for(Ficha, sa.MetaData())
        engine = sa.create_engine('sqlite://')
        fichas.metadata.create_all(engine)
        created = SQLAlchemyStore(Ficha, fichas, engine).create({'nombre': 'a'})

        assert isinstance(created['id'], uuid.UUID)

    def test_what_a_client_filters_or_orders_by_is_indexed(self):
        notas = table_for(Nota, sa.MetaData())

        indexed = sorted(c.name for c in notas.columns if c.index)
        assert indexed == ['codigo', 'cuando', 'importe', 'texto']
        assert not any(c.index for c in table_for(Nota, sa.MetaData(), index=False).columns)

    def test_unique_and_types_say_what_the_contract_does_not(self):
        notas = table_for(Nota, sa.MetaData(), unique=['codigo'],
                          types={'importe': sa.Numeric(12, 2)})

        assert notas.c.codigo.unique and notas.c.importe.type.scale == 2

    def test_a_type_that_cannot_hold_the_field_is_refused_here(self):
        with pytest.raises(ConfigurationError, match='codigo'):
            table_for(Nota, sa.MetaData(), types={'codigo': sa.Integer()})

    def test_a_refused_table_is_not_left_in_the_metadata(self):
        metadata = sa.MetaData()
        with pytest.raises(ConfigurationError):
            table_for(Nota, metadata, types={'codigo': sa.Integer()})

        assert table_for(Nota, metadata).name == 'notas'

    def test_a_field_it_does_not_have_is_refused(self):
        with pytest.raises(ConfigurationError, match='color'):
            table_for(Nota, sa.MetaData(), unique=['color'])

    def test_text_with_no_length_is_unbounded_and_choices_bound_it(self):
        from typing import Literal

        class Aviso(Resource, operations=['list']):
            id: int = Field(pk=True)
            cuerpo: str
            nivel: Literal['info', 'aviso', 'error']

        avisos = table_for(Aviso, sa.MetaData())

        assert isinstance(avisos.c.cuerpo.type, sa.Text)
        assert avisos.c.nivel.type.length == len('error')

    def test_a_store_serves_it(self, tmp_path):
        engine = sa.create_engine('sqlite://')
        metadata = sa.MetaData()
        notas = table_for(Nota, metadata, unique=['codigo'])
        metadata.create_all(engine)
        handler = ResourceHandler(contract_of(Nota), SQLAlchemyStore(Nota, notas, engine))
        handler.create({'codigo': 'a', 'texto': 'x', 'cuando': '2024-01-01T12:00:00+02:00',
                        'importe': '1.50'})

        assert codigos(handler, cuando__gte='2024-01-01T09:00:00Z') == ['a']
