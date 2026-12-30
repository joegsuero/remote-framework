"""The database the tests of the stores use: SQLite, or the PostgreSQL that
``REMOTE_TEST_POSTGRES_URL`` names, as one job of CI does.

::

    REMOTE_TEST_POSTGRES_URL=postgresql://user:password@localhost:5432/remote pytest

The same tests on both, and not a few written for PostgreSQL: what differs is
what nobody thought of asking. SQLite stores a number wider than its column,
goes on after a statement that failed and closes no connection it is told to.
A test that touches no table (a statement compiled, a store refused at
startup) keeps its ``sqlite://`` and does not come through here.

It imports nothing of Django or of the package: ``tests/settings.py`` reads it.
"""
from __future__ import annotations

import os
import uuid
from typing import Any
from urllib.parse import unquote, urlsplit

POSTGRES_URL = os.environ.get('REMOTE_TEST_POSTGRES_URL', '')


def django_database() -> dict[str, Any]:
    """``DATABASES['default']``. pytest-django makes ``test_<name>`` beside it."""
    if not POSTGRES_URL:
        return {'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'}
    url = urlsplit(POSTGRES_URL)
    return {'ENGINE': 'django.db.backends.postgresql', 'NAME': url.path.lstrip('/'),
            'USER': unquote(url.username or ''), 'PASSWORD': unquote(url.password or ''),
            'HOST': url.hostname or '', 'PORT': str(url.port or '')}


#: The PostgreSQL schemas this test has made, one for each database it asked for.
_schemas: dict[str, str] = {}


def _postgres(path: Any) -> tuple[str, dict[str, Any]]:
    """A URL and its options, in a schema of its own: the same one for the same ``path``."""
    import sqlalchemy as sa
    from sqlalchemy.pool import NullPool

    url = f"postgresql+psycopg://{POSTGRES_URL.split('://', 1)[1]}"
    name = str(path) if path is not None else uuid.uuid4().hex
    if name not in _schemas:
        _schemas[name] = f'test_{uuid.uuid4().hex[:16]}'
        maker = sa.create_engine(url, poolclass=NullPool)
        with maker.begin() as connection:
            connection.execute(sa.schema.CreateSchema(_schemas[name]))
    # No pool: nothing is left open when a test forgets its engine, and a
    # connection never outlives the event loop that opened it.
    return url, {'poolclass': NullPool,
                 'connect_args': {'options': f'-csearch_path={_schemas[name]}'}}


def drop_schemas() -> None:
    """What ``conftest.py`` runs after each test."""
    if not _schemas:
        return
    import sqlalchemy as sa
    from sqlalchemy.pool import NullPool

    engine = sa.create_engine(f"postgresql+psycopg://{POSTGRES_URL.split('://', 1)[1]}",
                              poolclass=NullPool)
    with engine.begin() as connection:
        while _schemas:
            connection.execute(sa.schema.DropSchema(_schemas.popitem()[1], cascade=True))


def engine_on(path: Any = None) -> Any:
    """An engine on an empty database: the file ``path``, or in memory without one.

    In memory it is one connection that every thread shares; threads that write
    at once need a file.
    """
    import sqlalchemy as sa
    from sqlalchemy.pool import StaticPool

    if POSTGRES_URL:
        url, options = _postgres(path)
        return sa.create_engine(url, **options)
    if path is None:
        return sa.create_engine('sqlite://', poolclass=StaticPool,
                                connect_args={'check_same_thread': False})
    return sa.create_engine(f'sqlite:///{path}',
                            connect_args={'check_same_thread': False, 'timeout': 30})


def async_engine_on(path: Any = None, pooled: bool = True) -> Any:
    """:func:`engine_on`, asynchronous. The same ``path`` is the same database."""
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool, StaticPool

    if POSTGRES_URL:
        url, options = _postgres(path)
        return create_async_engine(url, **options)
    if path is None:
        return create_async_engine('sqlite+aiosqlite://', poolclass=StaticPool)
    options = {} if pooled else {'poolclass': NullPool}
    return create_async_engine(f'sqlite+aiosqlite:///{path}', connect_args={'timeout': 30},
                               **options)


def _next_key(table: str, column: str) -> str:
    return (f"SELECT setval(pg_get_serial_sequence('{table}', '{column}'), "
            f"(SELECT max({column}) FROM {table}))")


def after_given_keys(connection: Any, table: Any) -> None:
    """Let the database assign the keys after the ones the rows were given.

    PostgreSQL's sequence does not see a key an INSERT names, and assigns 1 to
    the next row; SQLite takes the largest it holds, plus one.
    """
    if connection.dialect.name == 'postgresql':
        connection.exec_driver_sql(_next_key(table.name, table.primary_key.columns[0].name))


def seed_model(model: Any, rows: Any) -> None:
    """``model``'s table with ``rows``, each with the key it gives."""
    from django.db import connection

    for row in rows:
        model.objects.create(**row)
    if rows and connection.vendor == 'postgresql':
        with connection.cursor() as cursor:
            cursor.execute(_next_key(model._meta.db_table, model._meta.pk.column))
