"""A first contract, written from the models a service already has.

What ``remote contract draft`` does. A project that adopts the library has its
tables already, and declaring them again by hand, field by field, is the part
that keeps it from trying::

    remote contract draft shop.models --name catalog -o contracts/catalog.py

The module it writes is read, edited and committed like any other. It is
written once: from then on the contract is the source, and a second draft over
it would undo what a person decided.

**It is closed wherever opening it later is compatible.** A table says what is
stored, not what another service may see or do, and nobody asked it. So a
resource is read-only, nothing can be filtered, searched or ordered by, a
value the model computes is read-only, and a column whose name says it is a
secret is left out. ``contract diff`` calls opening each of those compatible;
closing one that a client already uses is breaking, so the wrong guess in this
direction costs a line and in the other costs a version. Who may call is the
one thing it cannot close, because no model knows the callers: the module says
so at the top, since naming them later is breaking too.

**What it writes can be served from the model it came from.** Each field is
put before the judge ``serve()`` and ``SQLAlchemyStore`` start with, and one
it refuses is left out with its reason in a comment. Then the whole module is
imported, as a check, before anybody sees it.

It reads Django models, SQLAlchemy mapped classes and ``Table`` objects, and
imports neither library until it is given one of them.
"""

from __future__ import annotations

import enum
import importlib
import json
import keyword
import re
import sys
import textwrap
import types
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from .contract import (
    DEFAULT_OPERATIONS,
    NO_DEFAULT,
    PK_TYPES,
    FieldSpec,
    ServiceSpec,
    _operations,
    _resource_name_problems,
    _service_identity_problems,
    contract_of,
    default_path,
)
from .exceptions import ContractError
from .inbox import INBOX
from .outbox import OUTBOX
from .security import _is_sensitive_key

#: How many choices are written out as a ``Literal``. A list of countries
#: belongs in the model, and nobody reviews two hundred lines of one.
MAX_CHOICES = 20

#: Words that say a column is not for another service, besides the ones whose
#: values never reach a log (:func:`security._is_sensitive_key`): there, a hash
#: in an error message is noise, and here it is an answer.
_SECRET_WORDS = frozenset({'hash', 'digest', 'cvv', 'cvc', 'ssn'})

_WRITES = ('create', 'update')
_WIDTH = 88

_ANNOTATIONS: dict[type, str] = {
    bool: 'bool', int: 'int', float: 'float', str: 'str', Decimal: 'Decimal',
    date: 'datetime.date', datetime: 'datetime.datetime', UUID: 'UUID'}

#: Names a field may not take while the annotations below it use them: in a
#: class body, ``datetime: datetime.date = Field()`` reads the field.
_USED_NAMES = frozenset({'bool', 'int', 'float', 'str', 'Decimal', 'datetime', 'UUID',
                         'Optional', 'Literal'})


@dataclass
class Column:
    """One column, in the contract's terms, as the model it came from has it."""

    name: str
    #: The contract type, or ``None`` when it has none.
    type: Any = None
    nullable: bool = False
    #: Whether it could identify a record: the primary key, or a unique column.
    primary: bool = False
    unique: bool = False
    max_length: int | None = None
    choices: tuple[Any, ...] = ()
    ge: int | None = None
    #: A plain value the model stores when none is given.
    default: Any = NO_DEFAULT
    #: What fills it when nobody sends it: ``auto_now``, a function, the database.
    computed: str = ''
    #: ``(model, column name)`` a foreign key points at.
    target: tuple[Any, str] | None = None
    #: How the model names what ``target`` points at.
    target_name: str = ''
    #: What the reader of the draft should know, written above the field.
    note: str = ''
    #: Why it is not in the contract; empty when it is.
    left_out: str = ''

    @property
    def assigned(self) -> bool:
        """Whether a create that says nothing of it still stores a value."""
        return self.nullable or bool(self.computed) or self.default is not NO_DEFAULT


@dataclass
class Model:
    """A table, whichever library declared it."""

    name: str
    #: What a foreign key's ``target`` is compared with.
    source: Any
    columns: list[Column]
    path: str
    #: ``(spec of the resource, spec of the field) -> problems``: the check the
    #: door this model is served by starts with.
    judge: Callable[[Any, FieldSpec], list[str]]
    #: How the store of this resource is written, given the service's class.
    store: Callable[[str], str]


@dataclass
class Draft:
    """What :func:`draft` wrote."""

    source: str
    service: ServiceSpec
    #: ``Resource.field: reason``, for each column that is not in the contract.
    left_out: list[str] = field(default_factory=list)
    #: ``Model: reason``, for each model that could not be a resource at all.
    skipped: list[str] = field(default_factory=list)


#: The tables of events a service keeps for itself, and why no caller has to know.
_OF_EVENTS = (
    ('remote_framework.django.outbox', 'OutboxEvent', OUTBOX,
     'it is an outbox, whose events go to a queue and to no caller'),
    ('remote_framework.django.inbox', 'InboxEvent', INBOX,
     'it is an inbox, which says what events the service has handled'))


def _of_events(source: Any) -> str | None:
    """Why ``source`` is no resource, when it is an outbox or an inbox."""
    for module, model, mark, reason in _OF_EVENTS:
        if isinstance(source, type):
            # A Django model: its module is imported if anything inherits from it.
            django = sys.modules.get(module)
            if django is not None and issubclass(source, getattr(django, model)):
                return reason
        elif getattr(source, 'info', {}).get(mark):
            return reason
    return None


def draft(*targets: Any, name: str | None = None, version: str = 'v1',
          operations: Sequence[str] = DEFAULT_OPERATIONS, command: str | None = None) -> Draft:
    """Write a first contract from models.

    ``targets`` are Django models, SQLAlchemy mapped classes, ``Table`` or
    ``MetaData`` objects, modules that hold them, or their names: ``shop.models``,
    ``shop.models:Product``. ``name`` defaults to the module's. ``operations``
    are what every resource allows; ``create`` is left out of one that could not
    honour it. Django has to be set up already.

    ``LookupError`` when a target names nothing that can be drafted, and
    :class:`ContractError` when what was asked for is not a contract.
    """
    allowed, problems = _operations(list(operations))
    models = _models(targets)
    name = name or _service_name(targets, models)
    problems += _service_identity_problems(name, version)
    if problems:
        raise ContractError(f'{name} {version}', problems)
    return _Writer(models, name, version, allowed, command or _command(targets)).draft()


# --- READING THE MODELS ------------------------------------------------------------


def _models(targets: Iterable[Any]) -> list[Model]:
    found: list[Any] = []
    for target in targets:
        for source in _sources(target):
            if not any(source is other for other in found):
                found.append(source)
    if not found:
        raise LookupError('name at least one module or model to draft a contract from')
    django = [source for source in found if _is_django(source)]
    if django and len(django) != len(found):
        raise LookupError('Django models and SQLAlchemy tables in one draft: a service is '
                          'served from one of them. Draft them apart')
    models = [_django_model(source) for source in found] if django \
        else [_sqlalchemy_model(source) for source in found]
    seen: dict[str, Any] = {}
    for model in models:
        first = seen.setdefault(model.name.lower(), model)
        if first is not model:
            raise LookupError(f'two of the models are called {model.name}, and a service has '
                              f'one resource by each name. Draft them in two services, or '
                              f'one at a time and rename the resource')
    return models


def _is_django(value: Any) -> bool:
    return isinstance(value, type) and hasattr(getattr(value, '_meta', None), 'concrete_fields')


def _is_a(name: str, value: Any) -> bool:
    # Asked of the library only if something here imported it: nothing else can
    # have made one of its objects. By class, never by attribute, because
    # `sqlalchemy.func` answers for any attribute it is asked.
    sqlalchemy = sys.modules.get('sqlalchemy')
    return sqlalchemy is not None and isinstance(value, getattr(sqlalchemy, name))


def _is_table(value: Any) -> bool:
    return _is_a('Table', value)


def _is_metadata(value: Any) -> bool:
    return _is_a('MetaData', value)


def _is_mapped(value: Any) -> bool:
    return isinstance(value, type) and _is_table(getattr(value, '__table__', None))


def _sources(target: Any) -> list[Any]:
    """The models a target names, in the order they were declared."""
    if isinstance(target, str):
        module_name, _, attribute = target.partition(':')
        try:
            module = importlib.import_module(module_name)
        except ModuleNotFoundError as error:
            missing = error.name or ''
            if not (module_name == missing or module_name.startswith(missing + '.')):
                raise
            raise LookupError(f'cannot import {module_name!r}: {error}. Run the command from '
                              f'the directory the module is importable from') from None
        if attribute:
            if not hasattr(module, attribute):
                raise LookupError(f'{module_name} has no {attribute}')
            target = getattr(module, attribute)
        else:
            target = module
    if isinstance(target, types.ModuleType):
        return _in_module(target)
    if _is_django(target):
        if _is_remote(target):
            raise LookupError(f'{target.__name__} is a RemoteModel: its records are another '
                              f"service's, which has the contract already")
        if target._meta.abstract:
            raise LookupError(f'{target.__name__} is abstract, so it has no table to serve')
        return [target]
    if _is_mapped(target) or _is_table(target):
        return [target]
    if isinstance(target, type) and hasattr(target, 'registry') and _is_metadata(
            getattr(target, 'metadata', None)):      # a declarative base
        return sorted((mapper.class_ for mapper in target.registry.mappers
                       if _is_mapped(mapper.class_)), key=lambda c: (c.__module__, c.__name__))
    if _is_metadata(target):
        return list(target.sorted_tables)
    raise LookupError(f'{target!r} is not a Django model, a SQLAlchemy mapped class, a Table '
                      f'or a MetaData')


def _in_module(module: types.ModuleType) -> list[Any]:
    def here(value: Any) -> bool:
        return value.__module__ == module.__name__ \
            or value.__module__.startswith(module.__name__ + '.')

    values = list(vars(module).values())
    found = [value for value in values if _is_django(value) and here(value)
             and not value._meta.abstract and not value._meta.proxy and not _is_remote(value)]
    if not found:
        found = [value for value in values if _is_mapped(value) and here(value)]
        mapped = [value.__table__ for value in found]
        found += [value for value in values
                  if _is_table(value) and not any(value is table for table in mapped)]
    if not found:
        found = [table for value in values if _is_metadata(value)
                 for table in value.sorted_tables]
    if not found:
        raise LookupError(f'{module.__name__} declares no Django model and no SQLAlchemy '
                          f'table. Name the module that does, or one of them as '
                          f'module:Name')
    return found


def _is_remote(model: Any) -> bool:
    from .django import RemoteModel
    return issubclass(model, RemoteModel)


def _literal_default(kind: Any, value: Any) -> Any:
    """``value`` as a default of the contract, or ``NO_DEFAULT`` if it cannot be one."""
    if isinstance(value, enum.Enum):
        value = value.value
    try:
        if kind is Decimal and not isinstance(value, bool):
            # Through its text: the digits somebody wrote, not a float's.
            return Decimal(str(value))
        if kind is float and not isinstance(value, bool):
            return float(value)
    except (InvalidOperation, TypeError, ValueError):
        return NO_DEFAULT
    return value if kind in (bool, int, str) and type(value) is kind else NO_DEFAULT


def _choices(kind: Any, values: Iterable[Any]) -> tuple[tuple[Any, ...], str]:
    """``(choices, note)``: the values of an enumeration a contract can carry."""
    plain = tuple(dict.fromkeys(value.value if isinstance(value, enum.Enum) else value
                                for value in values if value is not None))
    if not plain or kind not in (str, int) or any(type(value) is not kind for value in plain):
        return (), ''
    if len(plain) > MAX_CHOICES:
        return (), f'one of {len(plain)} choices, which the model lists and this does not'
    return plain, ''


def _function_name(function: Any) -> str:
    return getattr(function, '__qualname__', None) or type(function).__name__


_ANYTHING = ('a JSON column holds anything, and a contract says what: declare it as a '
             'Message, or as a list such as list[str]')


def _secret(name: str) -> bool:
    return _is_sensitive_key(name) or bool(
        _SECRET_WORDS & {word.lower() for word in re.findall(r'[A-Z]?[a-z]+|[A-Z]+', name)})


# --- Django ---


def _django_model(model: Any) -> Model:
    try:
        from . import server
    except ImportError as error:
        raise LookupError(f"{model.__name__} is a Django model, and serving one needs the server "
                          f"extra: pip install 'remote-framework[server]' ({error})") from None

    columns = [_django_column(model, column, server.MODEL_FIELD_TYPES)
               for column in model._meta.concrete_fields]
    columns += [Column(relation.name, left_out='it is many-to-many, and a contract refers to one '
                                               'record at a time: make a resource of the table '
                                               'between the two')
                for relation in model._meta.many_to_many]
    plural = _untranslated(model._meta.original_attrs.get('verbose_name_plural'))
    return Model(
        name=model.__name__, source=model._meta.concrete_model, columns=columns,
        path=_path(model.__name__, plural),
        judge=lambda resource, spec: (server._field_problems(resource, spec, model)
                                      or server._write_problems(resource, spec, model)),
        store=lambda service: f'{model.__name__}={model.__name__}.{model._default_manager.name}')


def _untranslated(text: Any) -> str | None:
    """As the model has it, and not in the language of whoever runs the command.

    The plural becomes a path, and a path that depends on ``LANGUAGE_CODE`` is
    ``/companies/`` on one machine and ``/empresas/`` on the next.
    """
    from django.utils.translation import override
    if not text:
        return None
    with override(None):
        return str(text)


def _django_column(model: Any, column: Any, contract_types: dict[str, type]) -> Column:
    from django.conf import settings
    from django.db.models import NOT_PROVIDED

    if column.is_relation:
        target = column.target_field
        kind = target.get_internal_type()
        found = Column(column.name, type=contract_types.get(kind))
        found.target = (column.related_model._meta.concrete_model, target.name)
        found.target_name = column.related_model.__name__
    else:
        kind = column.get_internal_type()
        found = Column(column.name, type=contract_types.get(kind))
        if found.type is str and column.max_length:
            found.max_length = column.max_length
    found.nullable = column.null
    found.primary, found.unique = column.primary_key, column.unique
    if found.type is None:
        found.left_out = _ANYTHING if kind == 'JSONField' else \
            f'it is a {kind}, which has no contract type'
    elif found.type is datetime and not settings.USE_TZ:
        found.left_out = ('with USE_TZ=False Django stores no offset, and a contract sends one. '
                          'Set USE_TZ=True')
    if kind.startswith('Positive'):
        found.ge = 0
    values = [value for value, _label in column.flatchoices or ()]
    if values and column.blank and found.type is str:
        values.append('')        # what a blank one is stored as
    found.choices, found.note = _choices(found.type, values)

    if kind in ('AutoField', 'BigAutoField', 'SmallAutoField') and not column.is_relation:
        found.computed = 'the database'
    elif getattr(column, 'auto_now', False) or getattr(column, 'auto_now_add', False):
        found.computed = 'auto_now' if column.auto_now else 'auto_now_add'
    elif column.has_default():
        found.default = NO_DEFAULT if callable(column.default) else \
            _literal_default(found.type, column.default)
        if found.default is NO_DEFAULT:
            if column.default is not None:
                found.computed = f'{_function_name(column.default)}()' \
                    if callable(column.default) else 'its default'
        elif not column.editable:
            found.computed = 'its default, and editable=False'
    elif getattr(column, 'db_default', NOT_PROVIDED) is not NOT_PROVIDED:
        found.computed = 'its db_default'
    elif column.blank and not column.null and found.type is str and not column.is_relation:
        found.default = ''       # what Django stores when a form leaves it out
    if not column.editable and not found.computed:
        found.computed = 'editable=False' if found.assigned else ''
    return found


# --- SQLAlchemy ---


def _sqlalchemy_model(source: Any) -> Model:
    from . import sqlalchemy_store

    table = source.__table__ if _is_mapped(source) else source
    name = source.__name__ if _is_mapped(source) else _singular(table.name)
    reach = f'{name}.__table__' if _is_mapped(source) \
        else f'metadata.tables[{json.dumps(table.key)}]'

    def judge(resource: Any, spec: FieldSpec) -> list[str]:
        one = types.SimpleNamespace(name=resource.name, fields=[spec])
        return sqlalchemy_store._problems(one, table)       # type: ignore[arg-type]  # one field

    return Model(
        name=name, source=table, path=_path(name, table.name),
        columns=[_sqlalchemy_column(table, key, column) for key, column in table.c.items()],
        judge=judge,
        store=lambda service: f'"{name}": SQLAlchemyStore({service}.{name}, {reach}, engine)')


def _sqlalchemy_column(table: Any, key: str, column: Any) -> Column:
    import sqlalchemy as sa

    from .sqlalchemy_store import _COLUMN_TYPES

    # Float first: SQLAlchemy's is a Numeric too.
    order = [float, *(kind for kind in _COLUMN_TYPES if kind is not float)]
    kind: Any = next((known for known in order
                      if isinstance(column.type, _COLUMN_TYPES[known])), None)
    found = Column(key, type=kind, nullable=bool(column.nullable) and not column.primary_key,
                   primary=column.primary_key, unique=bool(column.unique))
    if kind is None:
        found.left_out = _ANYTHING if isinstance(column.type, sa.JSON) else \
            f'it is a {type(column.type).__name__}, which has no contract type'
    elif kind is UUID and not column.type.as_uuid:
        found.left_out = 'it is a Uuid(as_uuid=False), which reads as text'
    if isinstance(column.type, sa.Enum):
        members = column.type.enum_class
        values = [member.value for member in members] if members else column.type.enums
        found.choices, found.note = _choices(str, values)
        if members and values != column.type.enums:
            # The column takes a member or its name, and the contract sends its value.
            found.computed = f'the service: the column stores the names of {members.__name__}'
            if not found.choices and not found.note:
                found.left_out = (f'the values of {members.__name__} are not text, and the '
                                  f'column is')
    elif kind is str:
        found.max_length = column.type.length
    if kind is datetime and not column.type.timezone:
        found.note = 'the column has no time zone: what it holds is read as UTC'

    for target in column.foreign_keys:
        found.target_name = target.target_fullname
        try:
            found.target = (target.column.table, target.column.key)
        except sa.exc.InvalidRequestError:      # its table is declared elsewhere
            found.target = (None, '')
        break

    default = column.default
    if column.primary_key and kind is int and column.table.autoincrement_column is column:
        found.computed = 'the database'
    elif default is not None and default.is_scalar:
        plain = _literal_default(kind, default.arg)
        if plain is NO_DEFAULT:
            found.computed = found.computed or 'its default'
        else:
            found.default = plain
    elif default is not None:
        found.computed = f'{_function_name(default.arg)}()' if default.is_callable \
            else 'its default'
    elif column.server_default is not None:
        found.computed = 'its server_default'
    return found


# --- NAMES --------------------------------------------------------------------------


def _singular(table: str) -> str:
    """The resource a bare table is: ``order_items`` is ``OrderItem``.

    Only the endings that are safe to undo; a person renames the rest.
    """
    words = [word for word in re.split(r'[^A-Za-z0-9]+', table) if word]
    if words:
        last = words[-1]
        if last.lower().endswith('ies') and len(last) > 4:
            words[-1] = last[:-3] + 'y'
        elif last.lower().endswith('s') and not last.lower().endswith(('ss', 'us', 'is')):
            words[-1] = last[:-1]
    return ''.join(word[:1].upper() + word[1:] for word in words)


def _path(resource: str, plural: str | None) -> str:
    """Where it is served. Moving it later breaks clients, so an odd plural is said now."""
    default = default_path(resource)
    if plural:
        segment = re.sub(r'[^a-z0-9]+', '-', plural.lower()).strip('-')
        if segment.isascii() and segment.endswith('s') \
                and segment.replace('-', '') != default:
            return segment
    if re.search(r'[^aeiou]y$', resource.lower()):
        return resource.lower()[:-1] + 'ies'
    return default


def _service_name(targets: Sequence[Any], models: Sequence[Model]) -> str:
    """The first module's own name: ``shop.models`` is ``shop``."""
    first = targets[0]
    module = first.partition(':')[0] if isinstance(first, str) else (
        first.__name__ if isinstance(first, types.ModuleType)
        else getattr(first, '__module__', ''))
    parts = [part for part in module.split('.')
             if part not in ('models', 'model', 'tables', 'db', 'domain', 'schema', '__main__')]
    name = re.sub(r'[^a-z0-9_]+', '_', parts[-1].lower()) if parts else ''
    if _service_identity_problems(name, 'v1'):
        raise LookupError('no name for the service can be read from what it is drafted from. '
                          'Give it one: --name catalog')
    return name


def _command(targets: Sequence[Any]) -> str:
    return 'remote contract draft ' + ' '.join(
        target if isinstance(target, str) else getattr(target, '__name__', 'TARGET')
        for target in targets)


# --- WRITING ------------------------------------------------------------------------


class _Writer:
    def __init__(self, models: list[Model], name: str, version: str,
                 operations: tuple[str, ...], command: str) -> None:
        self.models, self.name, self.version = models, name, version
        self.operations, self.command = operations, command
        self.class_name = ''.join(part[:1].upper() + part[1:] for part in name.split('_'))
        self.left_out: list[str] = []
        self.skipped: list[str] = []
        #: The resources there will be, by the model a foreign key points at.
        self.keys: list[tuple[Any, str, Column]] = []
        self.used: set[type] = set()
        self.typing: set[str] = set()
        self.clash = False

    def draft(self) -> Draft:
        kept: list[tuple[Model, Column]] = []
        for model in self.models:
            key, why = self._key(model)
            if key is None:
                self.skipped.append(f'{model.name}: {why}')
            else:
                kept.append((model, key))
                self.keys.append((model.source, model.name, key))
        if not kept:
            raise LookupError('nothing to draft: ' + '; '.join(self.skipped))
        bodies = [self._resource(model, key) for model, key in kept]
        source = self._module([model for model, _ in kept], bodies)
        return Draft(source, self._checked(source, [model for model, _ in kept]),
                     self.left_out, self.skipped)

    def _key(self, model: Model) -> tuple[Column | None, str]:
        reason = _of_events(model.source)
        if reason:
            return None, reason
        problems = _resource_name_problems(model.name)
        if problems:
            return None, problems[0]
        usable = [column for column in model.columns
                  if column.type in PK_TYPES and not column.nullable and not column.left_out
                  and column.target is None]
        primary = [column for column in model.columns if column.primary]
        # Several columns that are the key together name a record only together.
        found = next((c for c in usable if c.primary and len(primary) == 1), None) \
            or next((c for c in usable if c.unique), None)
        if found is None:
            return None, ('no single column of it identifies a record: a resource needs one '
                          'whole number, text or UUID that is unique')
        if _secret(found.name):
            return None, (f'its key is {found.name}, whose name says it is a secret, and the '
                          f'key of a record is in every URL')
        return found, ''

    # --- a resource ---

    def _resource(self, model: Model, key: Column) -> list[str]:
        operations, why = self._allowed(model, key)
        body: list[str] = []
        if why:
            body += _comment(f'create is left out: {why}')
        for column in model.columns:
            spec, reason = self._field(model, column, key, operations)
            if spec is None:
                self.left_out.append(f'{model.name}.{column.name}: {reason}')
                body += _comment(f'{column.name} is left out: {reason}')
            else:
                body += self._line(model, column, spec, operations)
        options = []
        if operations != DEFAULT_OPERATIONS:
            options.append(f'operations=[{", ".join(json.dumps(o) for o in operations)}]')
        if model.path != default_path(model.name):
            options.append(f'path={json.dumps(model.path)}')
        head = f'    class {model.name}({", ".join(["Resource", *options])}):'
        return [head, *(f'        {line}' if line else '' for line in body)]

    def _allowed(self, model: Model, key: Column) -> tuple[tuple[str, ...], str]:
        """The operations it can honour, and why ``create`` is not one of them."""
        if 'create' not in self.operations:
            return self.operations, ''
        without = tuple(o for o in self.operations if o != 'create') or DEFAULT_OPERATIONS
        for column in model.columns:
            spec, _ = self._field(model, column, key, self.operations)
            if spec is not None:
                if not (spec.read_only and not column.assigned):
                    continue
                return without, (f'the model has to store a value in {column.name}, and no '
                                 f'client may send one')
            if self._field(model, column, key, without)[0] is not None:
                return without, f'the model could not fill {column.name}'
            if column.type is None and not column.nullable and not column.assigned \
                    or column.type is not None and not column.assigned:
                return without, (f'{column.name} takes no null, has no default and is not in '
                                 f'the contract, so every one of them would fail')
        return self.operations, ''

    def _field(self, model: Model, column: Column, key: Column,
               operations: tuple[str, ...]) -> tuple[FieldSpec | None, str]:
        """The field a column is, or why it is none."""
        if column.left_out:
            return None, column.left_out
        if keyword.iskeyword(column.name):
            return None, 'its name is a word of Python, which cannot name a field'
        if column is not key and _secret(column.name):
            return None, ('its name says it is a secret. If a client has to send it, declare '
                          'it Field(write_only=True), which no answer ever carries')
        writes = any(operation in operations for operation in _WRITES)
        options: dict[str, Any] = {}
        if column is key:
            options['pk'] = True
            # The store asks for it even of a resource nobody writes.
            options['read_only'] = bool(column.computed)
        else:
            options['nullable'] = column.nullable
            if column.computed:
                # Said even where nobody writes yet: a field that turns read-only
                # later is a breaking change, with or without a write to break.
                options['read_only'] = True
            elif writes and column.default is not NO_DEFAULT:
                options['default'] = column.default
            reference = self._reference(column)
            if reference:
                options['ref'] = reference
        if column.choices:
            options['choices'] = column.choices
        elif column.max_length:
            options['max_length'] = column.max_length
        if column.ge is not None and column.type is int and not options.get('ref'):
            options['ge'] = column.ge
        try:
            spec = FieldSpec(name=column.name, type=column.type, **options)
        except ContractError as error:
            return None, '; '.join(str(problem).removeprefix(f'{column.name}: ').removeprefix(
                f'{column.name} ') for problem in error.problems)
        problems = model.judge(types.SimpleNamespace(name=model.name, operations=operations),
                               spec)
        if problems and column.target is not None and 'ref' not in options:
            return None, (f'it refers to {column.target_name}, which is not in this draft. '
                          f'Draft the two together, or serve a column of it with sources=')
        where = f'{model.name}.{column.name}: '
        return (None if problems else spec,
                '; '.join(problem.removeprefix(where) for problem in problems))

    def _reference(self, column: Column) -> str | None:
        if column.target is None:
            return None
        source, name = column.target
        return next((resource for model, resource, key in self.keys
                     if model is source and key.name == name), None)

    def _line(self, model: Model, column: Column, spec: FieldSpec,
              operations: tuple[str, ...]) -> list[str]:
        notes = [column.note] if column.note else []
        if spec.read_only and not spec.pk:
            notes.append(f'set by {column.computed}')
        if column.target is not None and spec.ref is None:
            notes.append(f'refers to {column.target_name}, which is not in this draft')
        annotation = _ANNOTATIONS[spec.type]
        self.used.add(spec.type)
        self.clash = self.clash or spec.name in _USED_NAMES
        values = [_value(choice) for choice in spec.choices]
        if values:
            self.typing.add('Literal')
            annotation = f'Literal[{", ".join(values)}]'
        if spec.nullable:
            self.typing.add('Optional')
            annotation = f'Optional[{annotation}]'
        options = []
        if spec.pk:
            options.append('pk=True')
        if spec.ref:
            options.append(f'ref={json.dumps(spec.ref)}')
        if spec.max_length is not None:
            options.append(f'max_length={spec.max_length}')
        if spec.ge is not None:
            options.append(f'ge={spec.ge}')
        if spec.read_only is not spec.pk:
            options.append(f'read_only={spec.read_only}')
        if spec.has_default:
            options.append(f'default={_value(spec.default)}')
        declared = f'{spec.name}: {annotation}' + (
            f' = Field({", ".join(options)})' if options else '')
        lines = [line for note in notes for line in _comment(note[:1].upper() + note[1:])]
        if values and len(declared) > _WIDTH - 8:
            # One value a line, as a reader of an enumeration wants it anyway.
            before, _, after = declared.partition(', '.join(values))
            return [*lines, before, *(f'    {value},' for value in values), after]
        return [*lines, declared]

    # --- the module ---

    def _module(self, models: list[Model], bodies: list[list[str]]) -> str:
        imports = ['import datetime'] if self.used & {date, datetime} else []
        if Decimal in self.used:
            imports.append('from decimal import Decimal')
        if self.typing:
            imports.append(f'from typing import {", ".join(sorted(self.typing))}')
        if UUID in self.used:
            imports.append('from uuid import UUID')
        fields = 'Field, Resource, service'
        lines = [
            f'"""The contract of {self.name} {self.version}.', '',
            *textwrap.wrap(f'A first draft, written by `{self.command}`. Edit it: from here '
                           f'on this is the source, and no command writes it again.',
                           _WIDTH), '',
            *textwrap.wrap('It is closed wherever opening it later breaks no client. Before '
                           'another service calls it, go through each resource and decide:',
                           _WIDTH), '',
            *self._decisions(), '',
            'Serve it with:', '',
            *(f'    {line}' for line in self._serving(models)),
            '"""', '',
            # Only where a field is called as a type is: the annotations are then
            # read in the module, where the name is still the type's.
            *(['from __future__ import annotations', ''] if self.clash else []),
            *imports, *([''] if imports else []),
            f'from remote_framework import {fields}', '', '',
            f'@service(name={json.dumps(self.name)}, version={json.dumps(self.version)})',
            f'class {self.class_name}:']
        for body in bodies:
            lines += ['', *body]
        if self.skipped:
            lines.append('')
            for reason in self.skipped:
                lines += [f'    {line}' for line in _comment(f'No resource for {reason}')]
        return '\n'.join(lines) + '\n'

    def _decisions(self) -> list[str]:
        points = ['Which fields another service needs. Delete the others: a field a client '
                  'reads is hard to take back.']
        if not any(operation in self.operations for operation in _WRITES):
            points.append('What it may do. Every resource only reads; '
                          'operations=["list", "get", "create"] lets it write.')
        points += ['What it may filter, search and order by. Nothing yet: '
                   'Field(filterable=True) allows equality, and filterable=["gte", "lt"] '
                   'exactly those.',
                   'Who may call it. This is the one thing left open: every service the '
                   'door admits, until callers=["orders"] names them, and adding it once '
                   'there are clients is a breaking change.']
        return [line for point in points for line in textwrap.wrap(
            point, _WIDTH, initial_indent='- ', subsequent_indent='  ')]

    def _serving(self, models: list[Model]) -> list[str]:
        stores = [model.store(self.class_name) for model in models]
        if stores[0].startswith('"'):
            return ['asgi_app(' + self.class_name + ', {',
                    *(f'    {store},' for store in stores),
                    '}, authenticate=signed())      # or contract_router, contract_blueprint']
        one = f'serve({self.class_name}, {", ".join(stores)})'
        if len(one) + 4 <= _WIDTH:
            return [one]
        return [f'serve({self.class_name},', *(f'      {store},' for store in stores[:-1]),
                f'      {stores[-1]})']

    def _checked(self, source: str, models: list[Model]) -> ServiceSpec:
        """Import what was written, and put it before the judge whole.

        A draft that does not import, or that its own model refuses, would be
        found by somebody who has not read a line of the guide yet.
        """
        name = '_remote_contract_draft'
        module = types.ModuleType(name)
        # The contract resolves its annotations through its module.
        previous = sys.modules.get(name)
        sys.modules[name] = module
        try:
            exec(compile(source, f'<{self.name} contract>', 'exec', dont_inherit=True),
                 module.__dict__)
        finally:
            if previous is None:
                del sys.modules[name]
            else:
                sys.modules[name] = previous
        spec: Any = contract_of(getattr(module, self.class_name))
        problems = [problem for model in models for resource in [spec.resource(model.name)]
                    for declared in resource.fields for problem in model.judge(resource, declared)]
        if problems:
            raise ContractError(f'the draft of {self.name}', problems)
        return spec


def _value(value: Any) -> str:
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, Decimal):
        return f'Decimal("{value}")'
    return repr(value)


def _comment(text: str) -> list[str]:
    return textwrap.wrap(text, _WIDTH - 8, initial_indent='# ', subsequent_indent='# ',
                         break_on_hyphens=False)


__all__ = ['Draft', 'draft']
