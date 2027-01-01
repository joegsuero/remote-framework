"""The contract: a service declared once, from which everything else derives.

Today the contract between two services is implicit. Filters travel as query
parameters, and they only mean something if the server is DRF with
``dj-url-filter``; nothing states which fields exist, which of them may be
filtered or with which lookups, and nothing can tell a compatible change from
a breaking one. This module is where the contract becomes an artefact::

    @service(name='catalog', version='v1')
    class Catalog:

        class Product(Resource, operations=['list', 'get', 'create']):
            id: int = Field(pk=True)
            name: str = Field(max_length=100, filterable=True, searchable=True)
            price: Decimal = Field(filterable=['lt', 'gt'], orderable=True)
            stock: Optional[int] = Field(ge=0, filterable=['gt', 'isnull'])
            # `cost` is not declared, so it is not in the contract: nobody
            # can read it, filter on it or order by it.

    contract_of(Catalog)            # -> ServiceSpec

There are two layers. ``Resource`` and ``Field`` are the syntax a person
writes. ``ServiceSpec``, ``ResourceSpec`` and ``FieldSpec`` are the contract
itself: frozen, comparable, and constructible with no class behind them,
because an imported OpenAPI document and a contract diff both need contracts
that no Python declaration produced. Every spec validates itself on
construction, so a contract obeys the same rules whatever it came from.

Everything is checked when the declaration is imported, and every problem in
one declaration is reported at once. Everything else is derived from it: the
servers (``server.serve``, ``asgi``, ``wsgi``, ``fastapi``, ``grpc_server``),
the typed client (``client.client``), the fake (``testing.fake``), the OpenAPI
document and the protobuf messages, and ``contract diff``. None of them adds
a rule of its own: a bound, a length or a choice is judged here
(:func:`constraint_problem`), so they cannot disagree about it.

This module imports nothing from Django, on purpose. The contract is the first
piece of the framework-free core.
"""

from __future__ import annotations

import dataclasses
import datetime
import decimal
import enum
import functools
import inspect
import math
import re
import sys
import types
import typing
import uuid
from collections.abc import Callable, Container, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar, NoReturn, TypeVar, cast, overload

from .exceptions import ContractError, RemoteAPIError

if TYPE_CHECKING:
    from typing_extensions import dataclass_transform
elif sys.version_info >= (3, 11):
    from typing import dataclass_transform
else:
    def dataclass_transform(**options: Any) -> Callable[[type], type]:
        # Only a type checker reads it, and 3.10's typing does not have it.
        return lambda cls: cls

if TYPE_CHECKING:
    #: Who may call each operation, as a :class:`ResourceSpec` keeps it.
    _CallerTable = tuple[tuple[str, tuple[str, ...]], ...]
    #: The errors of each operation, as a :class:`ResourceSpec` keeps them.
    _ErrorTable = tuple[tuple[str, tuple['ErrorSpec', ...]], ...]
    #: A bound of a number field, as :class:`FieldSpec` keeps it.
    _Bound = int | float | decimal.Decimal

_F = TypeVar('_F', bound=Callable[..., Any])
_T = TypeVar('_T', bound=type)
_R = TypeVar('_R', bound='Resource')
_M = TypeVar('_M', bound='Message')
_E = TypeVar('_E', bound='DomainError')
_V = TypeVar('_V', bound='DomainEvent')

# --- THE VOCABULARY ---------------------------------------------------------

#: The types a field may carry. Closed on purpose: each one has a single JSON
#: form, an OpenAPI type and a protobuf equivalent, so a contract that uses it
#: can always be served, faked and exported. A type outside this list would be
#: found to be unexportable only on the day somebody tried to export it.
SCALAR_TYPES = (bool, int, float, decimal.Decimal, str,
                datetime.date, datetime.datetime, uuid.UUID)

#: What a primary key may be. It has to identify one record exactly, inside a
#: URL: a float cannot do that reliably, and a date or a boolean is not an
#: identity.
PK_TYPES = (int, str, uuid.UUID)

_TYPE_NAMES: dict[type, str] = {
    bool: 'bool', int: 'int', float: 'float', decimal.Decimal: 'Decimal',
    str: 'str', datetime.date: 'date', datetime.datetime: 'datetime',
    uuid.UUID: 'UUID',
}

#: Every lookup a contract may allow, in the order specs keep them. The list is
#: what the in-memory fake can honour: a lookup the server serves and the fake
#: cannot reproduce gives tests that pass against behaviour production lacks.
LOOKUPS = ('exact', 'in', 'gt', 'gte', 'lt', 'lte',
           'contains', 'icontains', 'startswith', 'endswith', 'isnull')

#: What ``filterable=True`` means. Equality only: a range or a text lookup is
#: a way to learn a value one question at a time -- ``startswith`` on a hash is
#: an oracle for the hash -- so each one has to be asked for by name.
EQUALITY_LOOKUPS = ('exact', 'in')

_RANGE_LOOKUPS = ('gt', 'gte', 'lt', 'lte')
_TEXT_LOOKUPS = ('contains', 'icontains', 'startswith', 'endswith')

#: The lookups each type admits; ``isnull`` is added for a nullable field and
#: only for one. Text has no range lookups: they are rare, and they compare by
#: collation, which the database decides and a fake cannot reproduce. Ordering
#: by text has the same problem and is allowed anyway, because refusing it
#: would refuse the most common ordering there is.
LOOKUPS_BY_TYPE: dict[type, tuple[str, ...]] = {
    bool: EQUALITY_LOOKUPS,
    int: EQUALITY_LOOKUPS + _RANGE_LOOKUPS,
    float: EQUALITY_LOOKUPS + _RANGE_LOOKUPS,
    decimal.Decimal: EQUALITY_LOOKUPS + _RANGE_LOOKUPS,
    str: EQUALITY_LOOKUPS + _TEXT_LOOKUPS,
    datetime.date: EQUALITY_LOOKUPS + _RANGE_LOOKUPS,
    datetime.datetime: EQUALITY_LOOKUPS + _RANGE_LOOKUPS,
    uuid.UUID: EQUALITY_LOOKUPS,
}

#: What a client may do to a resource. ``update`` covers both a full and a
#: partial update, since ``save(update_fields=...)`` sends a PATCH.
OPERATIONS = ('list', 'get', 'create', 'update', 'delete')

#: Reading is the default and writing is opt-in: the whitelist the fields
#: follow, applied to verbs. A default of "everything" would give each resource
#: served from a contract a ``delete`` that nobody asked for.
DEFAULT_OPERATIONS = ('list', 'get')

#: The operations a resource with ``batch=`` runs on many records in one request.
BATCHED = ('create', 'update', 'delete')

#: How many records a page of ``list`` holds when the client asks for no
#: ``limit``, and the most it holds when it asks for more. Every answer is a
#: page, and a page without a ceiling is a way to make a server
#: read a whole table into memory with one request.
DEFAULT_PAGE_SIZE = 100
DEFAULT_MAX_PAGE_SIZE = 1000

#: Field names a contract cannot use, and why. The first seven share the query
#: string with the filters (see ``rest.list_params``) or name a
#: parameter DRF reads from it, so a field under one of them could never be
#: filtered on unambiguously. The last two are already taken by the query API.
RESERVED_FIELD_NAMES = {
    'limit': 'pagination travels under it, in the same query string as the '
             'filters',
    'offset': 'pagination travels under it, in the same query string as the '
              'filters',
    'cursor': 'where a page starts travels under it, in the same query string as '
              'the filters',
    'ordering': 'the requested ordering travels under it',
    'search': "DRF's SearchFilter reads the search term from it",
    'format': 'DRF reads it to choose the response format',
    'exclude': 'exclude__<lookup> is how a negated filter travels',
    'pk': 'the query layer reads it as an alias for the primary key',
    'objects': 'the client attaches its manager under that name',
    'idempotency_key': "the generated client takes it as the write's Idempotency-Key",
    'if_unchanged': 'the generated client takes it as the condition of an update',
}

#: An ASCII identifier. Python accepts ``año`` as a name; protobuf, most code
#: generators and plenty of HTTP tooling do not, and a contract has to survive
#: all of them.
_IDENTIFIER = re.compile(r'[A-Za-z][A-Za-z0-9_]*')
#: A service name becomes a URL segment and a protobuf package, which admits
#: no hyphen and, by convention, no capital letters.
_SERVICE_NAME = re.compile(r'[a-z][a-z0-9_]*')
#: The major version alone, without leading zeros so that ``v1`` and ``v01``
#: cannot be two versions of one service.
_VERSION = re.compile(r'v(0|[1-9][0-9]*)')

_UNION_TYPES = (typing.Union,) + (
    (types.UnionType,) if hasattr(types, 'UnionType') else ())

#: Attributes a resource may carry besides its fields. Methods have an obvious
#: meaning on a record type; anything else in the class body does not, yet.
_METHOD_TYPES = (types.FunctionType, property, staticmethod, classmethod)

_UNSET = object()


class _NoDefault:
    """The absence of a default: a create that omits the field is refused.

    A singleton rather than ``None``, because ``None`` is a legitimate default
    for an ``Optional`` field.
    """

    _instance: _NoDefault | None = None

    def __new__(cls) -> _NoDefault:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return 'NO_DEFAULT'

    def __reduce__(self) -> tuple[type[_NoDefault], tuple[()]]:
        return (_NoDefault, ())


#: The value of ``FieldSpec.default`` when the field has none.
NO_DEFAULT = _NoDefault()


def _type_name(value: object) -> str:
    if isinstance(value, type) and value in _TYPE_NAMES:
        return _TYPE_NAMES[value]
    if isinstance(value, MessageSpec):
        return value.name
    # A generic alias such as list[int] pretends to be a class on 3.10,
    # and would print as plain "list".
    if typing.get_origin(value) is None and isinstance(value, type):
        return value.__qualname__
    return repr(value)


def _is_collection(value: object) -> bool:
    return isinstance(value, (list, tuple, set, frozenset))


def _canonical(values: Container[object], order: Iterable[str]) -> tuple[str, ...]:
    """``values`` as a tuple in ``order``, so equal sets make equal specs."""
    return tuple(item for item in order if item in values)


# --- VALIDATION SHARED BY THE SPECS AND THE CLASS SYNTAX ----------------------


def _field_name_problems(name: object) -> list[str]:
    if not isinstance(name, str) or not _IDENTIFIER.fullmatch(name):
        if isinstance(name, str) and name.startswith('_'):
            return [f"{name!r}: a name beginning with an underscore is "
                    f"private in Python and cannot be part of a contract"]
        return [f"{name!r} is not an ASCII identifier, which protobuf, code "
                f"generators and plenty of HTTP tooling require. "
                f"Transliterate it (año -> anio)"]

    problems: list[str] = []
    if '__' in name:
        problems.append(
            f"{name}: '__' separates a field from its lookup (price__lt), so "
            f"a name containing it could never be filtered on unambiguously")
    if name.endswith('_'):
        problems.append(
            f"{name}: a trailing underscore runs into the lookup separator "
            f"({name}__lt reads as {name[:-1]} with the lookup '_lt')")
    if name in RESERVED_FIELD_NAMES:
        problems.append(f"{name} is reserved: {RESERVED_FIELD_NAMES[name]}. "
                        f"Rename the field")
    return problems


def _resource_name_problems(name: object) -> list[str]:
    if isinstance(name, str) and _IDENTIFIER.fullmatch(name):
        return []
    return [f"resource name {name!r} is not an ASCII identifier starting with "
            f"a letter: it becomes a protobuf message and part of a URL"]


def _operations(operations: Any) -> tuple[tuple[str, ...], list[str]]:
    """Return ``(canonical operations, problems)``."""
    if not _is_collection(operations):
        return (), [f"operations takes a list such as ['list', 'get'], not "
                    f"{operations!r}"]

    problems = [f"{operation!r} is not an operation. A resource can allow "
                f"{', '.join(OPERATIONS)}"
                for operation in operations if operation not in OPERATIONS]
    if not operations:
        problems.append(
            "operations is empty: a resource nobody may read or write has "
            "nothing to serve. Leave it out for the default, "
            f"{list(DEFAULT_OPERATIONS)}")
    return _canonical(operations, OPERATIONS), problems


def _names_problems(where: str, names: Any) -> list[str]:
    """Problems with a list of caller identities, or ``[]``."""
    if not _is_collection(names) or isinstance(names, (str, bytes)):
        return [f"{where}: callers takes a list of identities, such as ['shop'], "
                f"not {names!r}"]
    if not names:
        return [f"{where}: callers is empty, so nobody could call it. Leave the "
                f"operation out of operations= instead, or name who may call it"]
    return [f"{where}: {name!r} is not an identity: callers names them as the door "
            f"authenticates them, a non-empty string such as a signing key id or a "
            f"SPIFFE ID" for name in names if not (isinstance(name, str) and name.strip())]


def _callers(callers: Any,
             operations: Sequence[str]) -> tuple[_CallerTable | None, list[str]]:
    """``(canonical callers, problems)`` for a resource.

    Canonical is ``None`` -- whoever the door admits -- or a tuple of
    ``(operation, names)`` in the order of :data:`OPERATIONS`, ``names`` sorted
    so that equal declarations make equal specs. An operation it does not name
    is open. A list stands for every operation.
    """
    if callers is None:
        return None, []
    if not isinstance(callers, dict):
        if _is_collection(callers) and callers and all(_is_collection(item) and len(item) == 2
                                                       for item in callers):
            callers = dict(callers)
        else:
            problems = _names_problems('the resource', callers)
            if problems:
                return None, problems
            callers = dict.fromkeys(operations, callers)
    problems = [f"callers names {key!r}, which is not one of its operations "
                f"({', '.join(operations)})" for key in callers if key not in operations]
    for operation, names in callers.items():
        problems += _names_problems(operation, names)
    if problems:
        return None, problems
    return tuple((operation, tuple(sorted(set(callers[operation]))))
                 for operation in OPERATIONS if operation in callers), []


def _pk_count_problems(count: int) -> list[str]:
    if count == 1:
        return []
    if count == 0:
        return ["it has no primary key: nothing could fetch, update or delete "
                "one of its records. Mark the identifying field with "
                "Field(pk=True)"]
    return [f"it declares {count} primary keys; a record is addressed by "
            f"exactly one"]


def _unlisted_capability_problems(fields: Iterable[FieldSpec],
                                  operations: Container[str]) -> list[str]:
    """Filtering, searching and ordering on a resource that cannot be listed.

    They only ever apply to ``list``, so without it they are promises nothing
    can keep -- and an exported document, which only describes them as
    parameters of ``list``, could not carry them either.
    """
    if 'list' in operations:
        return []
    problems: list[str] = []
    for field in fields:
        capabilities = [name for name, on in (('filterable', field.lookups),
                                              ('searchable', field.searchable),
                                              ('orderable', field.orderable))
                        if on]
        if capabilities:
            problems.append(
                f"{field.name} is {' and '.join(capabilities)}, but the "
                f"resource does not allow 'list', the only operation those "
                f"apply to. Add 'list' to its operations, or drop the option")
    return problems


#: The options that bound a number. Their order is the order messages use.
BOUNDS = ('ge', 'gt', 'le', 'lt')

#: Every option that narrows what a field's value may be, beyond its type.
CONSTRAINTS = BOUNDS + ('min_length', 'max_length', 'pattern')

#: How many items a list may hold: a field option apart from CONSTRAINTS,
#: which bound each item. A list of messages takes them too.
ITEM_COUNTS = ('min_items', 'max_items')

#: The types a bound applies to.
NUMBER_TYPES = (int, float, decimal.Decimal)


def _is_bound_of(field_type: Any, bound: object) -> bool:
    """Whether ``bound`` can bound a ``field_type``, exactly."""
    if isinstance(bound, bool):
        return False
    if field_type is int:
        return isinstance(bound, int)
    if field_type is float:
        return isinstance(bound, (int, float)) and math.isfinite(bound)
    return (isinstance(bound, int)
            or isinstance(bound, decimal.Decimal) and bound.is_finite())


def constraint_problem(field: FieldSpec, value: Any) -> str | None:
    """Why ``value`` -- one non-null value of the field's type -- breaks its
    constraints, or ``None``.

    The one place a bound, a length or a pattern is judged, so the handler,
    the check of an answer, the client and a default agree to the character.
    The message names the constraint and never the value: it ends up in logs.
    """
    if field.type is str:
        if field.max_length is not None and len(value) > field.max_length:
            return f'longer than its max_length of {field.max_length}'
        if field.min_length is not None and len(value) < field.min_length:
            return f'shorter than its min_length of {field.min_length}'
        if field.pattern is not None and re.search(field.pattern, value) is None:
            return f'not a match for its pattern {field.pattern}'
        return None
    if field.type not in NUMBER_TYPES:
        return None
    # `not value >= bound` rather than `value < bound`: a NaN compares false
    # with everything, so it fails each bound instead of passing them all.
    if field.ge is not None and not value >= field.ge:
        return f'less than its minimum of {field.ge} (ge)'
    if field.gt is not None and not value > field.gt:
        return f'not greater than {field.gt} (gt)'
    if field.le is not None and not value <= field.le:
        return f'more than its maximum of {field.le} (le)'
    if field.lt is not None and not value < field.lt:
        return f'not less than {field.lt} (lt)'
    return None


def count_problem(field: FieldSpec, count: int) -> str | None:
    """Why a list of ``count`` items breaks the field's ``min_items`` or
    ``max_items``, or ``None``.

    Like :func:`constraint_problem`, the one judge: the handler, the check
    of an answer and the client ask it the same question.
    """
    if field.min_items is not None and count < field.min_items:
        return (f'a list of {count} {_items(count)}, fewer than its min_items '
                f'of {field.min_items}')
    if field.max_items is not None and count > field.max_items:
        return (f'a list of {count} {_items(count)}, more than its max_items '
                f'of {field.max_items}')
    return None


def _items(count: int) -> str:
    return 'item' if count == 1 else 'items'


def _is_value_of(field_type: Any, value: object) -> bool:
    """Whether ``value`` is exactly a ``field_type``, as a default must be.

    Strict on purpose. ``True`` is an ``int`` to Python and a different JSON
    value; a ``datetime`` is a ``date`` to Python and a different wire form; a
    float default for a ``Decimal`` would carry the float's rounding into
    every record that omits the field.
    """
    if isinstance(value, bool) or field_type is bool:
        return isinstance(value, bool) and field_type is bool
    if field_type is float:
        return isinstance(value, (int, float))
    if field_type is datetime.date:
        return (isinstance(value, datetime.date)
                and not isinstance(value, datetime.datetime))
    return isinstance(value, field_type)


def _unwritten_default_problems(fields: Iterable[FieldSpec],
                                operations: Container[str]) -> list[str]:
    """A default on a resource that accepts no write.

    A default applies when a create or a replace omits the field. Without
    either it never applies, and an exported document -- which writes defaults
    in the bodies of those writes -- could not carry it either.
    """
    if 'create' in operations or 'update' in operations:
        return []
    return [f"{field.name} has a default, but the resource allows neither "
            f"'create' nor 'update', the only operations a default applies "
            f"to. Allow one of them, or drop the default"
            for field in fields if field.has_default]


_PATH = re.compile(r'[a-z0-9]+([-_][a-z0-9]+)*')


def default_path(resource_name: str) -> str:
    """The segment of the URL of a resource that does not declare its own."""
    return f'{resource_name}'.lower() + 's'


def _path_problems(path: Any) -> list[str]:
    if isinstance(path, str) and _PATH.fullmatch(path):
        return []
    return [f"path={path!r}: one segment of a URL, in lower-case letters, digits, - and _, "
            f"such as 'categories'. The version and the slashes are added to it"]


def _page_problems(page_size: Any, max_page_size: Any,
                   operations: Container[str]) -> list[str]:
    problems: list[str] = []
    for option, value in (('page_size', page_size),
                          ('max_page_size', max_page_size)):
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            problems.append(f"{option} must be a positive integer, not {value!r}")
    if problems:
        return problems
    if page_size > max_page_size:
        problems.append(
            f"page_size ({page_size}) is larger than max_page_size "
            f"({max_page_size}): the default page would be cut down to the "
            f"ceiling on every request")
    if 'list' not in operations and (page_size, max_page_size) != (
            DEFAULT_PAGE_SIZE, DEFAULT_MAX_PAGE_SIZE):
        problems.append(
            "page sizes only apply to 'list', which the resource does not "
            "allow, and an exported document could not carry them. Add "
            "'list' to its operations, or drop them")
    return problems


#: The most records ``batch=`` may allow. A batch is one transaction, and one
#: that holds thousands of rows locked makes everybody else wait for it.
MAX_BATCH = 1000


def _batch_size_problems(batch: Any) -> list[str]:
    if batch is None:
        return []
    if isinstance(batch, bool) or not isinstance(batch, int) or not 2 <= batch <= MAX_BATCH:
        return [f"batch={batch!r}: how many records one request may write, from 2 to "
                f"{MAX_BATCH}. A longer list is sent in several"]
    return []


def _batch_problems(batch: Any, operations: Container[str]) -> list[str]:
    wrong = _batch_size_problems(batch)
    if wrong or batch is None:
        return wrong
    if not any(operation in operations for operation in BATCHED):
        return ["batch only applies to 'create', 'update' and 'delete', and the resource "
                "allows none of them. Add one to its operations, or drop it"]
    return []


#: The longest ``cache=`` may say an answer is good for: a day.
MAX_CACHE = 86400


def _cache_problems(cache: Any, operations: Container[str]) -> list[str]:
    if cache is None:
        return []
    if isinstance(cache, bool) or not isinstance(cache, int) or not 1 <= cache <= MAX_CACHE:
        return [f"cache={cache!r}: for how many seconds what a client read is as good as "
                f"asking again, from 1 to {MAX_CACHE}. To keep nothing, leave it out"]
    if 'list' not in operations and 'get' not in operations:
        return ["cache only applies to 'list' and 'get', and the resource allows neither. "
                "Add one to its operations, or drop it"]
    return []


def _action_problems(actions: Sequence[ActionSpec], field_names: Iterable[str],
                     keys: Iterable[str]) -> list[str]:
    names = [a.name for a in actions]
    problems = [f"action {n!r} is declared more than once"
                for n in sorted({n for n in names if names.count(n) > 1})]
    # An action lives at .../{pk}/<name>/; under one of these names it would
    # be mistaken for something else by a reader of the URL, or of the client.
    taken = set(OPERATIONS) | set(field_names) | {'objects'}
    problems += [f"action {n!r} shares its name with a field or an operation"
                 for n in names if n in taken]
    for act in actions:
        if act.batch is None:
            continue
        problems += [f"action {act.name!r} takes a batch, whose records carry their key as "
                     f"{key!r}, and it has a parameter with that name. Rename the parameter"
                     for key in keys if key in {p.name for p in act.params}]
        problems += [f"action {n!r} is what the client calls {act.name!r} on many records by. "
                     f"Rename it" for n in names if n == f'bulk_{act.name}']
    return problems


def _deprecation_problems(name: str, message: object) -> list[str]:
    if message is None:
        return []
    if not (isinstance(message, str) and message.strip()):
        return [f"{name}: deprecated takes the reason and what to use instead, "
                f"as text: deprecated='use price_neto'"]
    return []


def _flag_problems(name: str, **flags: object) -> list[str]:
    return [f"{name}: {option} must be True or False, not {value!r}"
            for option, value in flags.items() if not isinstance(value, bool)]


# --- THE CONTRACT -----------------------------------------------------------


@dataclass(frozen=True)
class FieldSpec:
    """One field of a resource, as the contract states it.

    ``type`` is one of :data:`SCALAR_TYPES`, or a :class:`MessageSpec` for a
    structure without identity; ``nullable`` says whether the value
    may be null. ``lookups`` is always a tuple in the order of :data:`LOOKUPS`,
    whatever order it was given in, so two specs allowing the same lookups
    compare and print the same.

    The collections of every spec are annotated ``Sequence``: a spec is built
    from lists as well as tuples, and keeps a tuple either way.
    """

    name: str
    # A scalar type or a MessageSpec. Any rather than that union: readers tell
    # the two apart through `message`, which a type checker cannot narrow by.
    type: Any
    nullable: bool = False
    pk: bool = False
    #: The filter lookups a client may use. Exclusion is governed by the same
    #: list: otherwise ``exclude`` would reopen what the list closes.
    lookups: Sequence[str] = ()
    searchable: bool = False
    orderable: bool = False
    max_length: int | None = None
    #: Set by the server: never in a write's body. ``None`` means "what the
    #: field's role implies" -- read-only for the primary key, whose identity
    #: the server assigns unless the contract says otherwise.
    read_only: bool | None = None
    #: Taken on a write, never answered: a password, a token. No answer, no
    #: kept idempotent answer and no filter ever carries it back, and an
    #: idempotency fingerprint of a body that holds one is keyed with the
    #: service's secret or not kept at all.
    write_only: bool = False
    #: What a create that omits the field stores, or :data:`NO_DEFAULT`.
    default: Any = NO_DEFAULT
    #: The only values the field may hold, when it is an enumeration
    #: (``Literal['a', 'b']`` or an ``Enum``). Empty for any other field.
    choices: Sequence[Any] = ()
    #: A list of values of ``type`` rather than one (``list[int]``).
    many: bool = False
    #: The resource whose key this field holds, or ``None``: ``'Category'``
    #: in this service, whose key type the service checks, or
    #: ``'catalog.Product'`` in another one, which nothing here can check
    #: and the schema documents.
    ref: str | None = None
    #: Why the field is on its way out, and what to use instead; ``None`` when
    #: it is not. Removing a field that was never deprecated fails
    #: ``contract diff`` even across a major version.
    deprecated: str | None = None
    #: Bounds of a number (int, float, Decimal): ``ge`` and ``le`` include the
    #: bound, ``gt`` and ``lt`` exclude it. ``None`` where there is none. A
    #: list's bounds bound each element.
    ge: _Bound | None = None
    gt: _Bound | None = None
    le: _Bound | None = None
    lt: _Bound | None = None
    #: The fewest characters a text may hold.
    min_length: int | None = None
    #: A regular expression the text has to contain a match of -- searched,
    #: as JSON Schema's ``pattern`` is: ``^...$`` to mean the whole text.
    pattern: str | None = None
    #: What every create stores in a read-only field, or :data:`NO_DEFAULT`.
    #: A default is what a client may leave out; this is what no client
    #: sends, and the server starts the field at.
    initial: Any = NO_DEFAULT
    #: The fewest and the most items a list may hold; ``None`` for no limit.
    #: Only on a list, of values or of messages.
    min_items: int | None = None
    max_items: int | None = None

    def __post_init__(self) -> None:
        if self.read_only is None:
            object.__setattr__(self, 'read_only', self.pk is True)
        # Tuples, so that two specs saying the same compare and hash the same.
        if _is_collection(self.choices):
            object.__setattr__(self, 'choices', tuple(self.choices))
        for option in ('default', 'initial'):
            if self.many is True and isinstance(getattr(self, option), (list, tuple)):
                object.__setattr__(self, option, tuple(getattr(self, option)))
        problems = self._problems()
        if problems:
            raise ContractError(f'field {self.name!r}', problems)
        object.__setattr__(self, 'lookups',
                           _canonical(self.lookups, LOOKUPS))

    @property
    def has_default(self) -> bool:
        return self.default is not NO_DEFAULT

    # Asked for every value of every record that is served or read, so each is
    # worked out once: a spec never changes.
    @functools.cached_property
    def message(self) -> MessageSpec | None:
        """The :class:`MessageSpec` the field holds, or ``None`` for a scalar."""
        return self.type if isinstance(self.type, MessageSpec) else None

    @functools.cached_property
    def stored_as_json(self) -> bool:
        """Whether a database keeps it in a JSON column, in its wire form:
        a list, or a message."""
        return self.many is True or self.message is not None

    @property
    def ref_service(self) -> str | None:
        """The other service a reference points into, or ``None``."""
        if isinstance(self.ref, str) and '.' in self.ref:
            return self.ref.split('.', 1)[0]
        return None

    @property
    def has_initial(self) -> bool:
        return self.initial is not NO_DEFAULT

    @functools.cached_property
    def constrained(self) -> bool:
        """Whether a value of the field can break a constraint besides its type."""
        return any(getattr(self, option) is not None for option in CONSTRAINTS)

    @property
    def required(self) -> bool:
        """Whether a create has to carry this field.

        Writable, never null and without a default. Derived, not declared: a
        separate ``required=`` would be a fourth source that could contradict
        the other three.
        """
        return not self.read_only and not self.nullable and not self.has_default

    def _problems(self) -> list[str]:
        name = self.name
        problems = _field_name_problems(name)
        problems += _flag_problems(name, nullable=self.nullable, pk=self.pk,
                                   searchable=self.searchable,
                                   orderable=self.orderable,
                                   read_only=self.read_only, many=self.many,
                                   write_only=self.write_only)
        problems += self._write_only_problems()
        problems += self._count_problems()

        if isinstance(self.type, MessageSpec):
            return problems + self._message_problems()
        if self.type not in SCALAR_TYPES:
            problems.append(_unsupported_type(name, self.type))
            # Every rule below depends on the type.
            return problems
        type_name = _type_name(self.type)

        if self.pk is True:
            if self.type not in PK_TYPES:
                problems.append(
                    f"{name}: a primary key must be int, str or UUID, not "
                    f"{type_name}: it has to identify one record exactly, in "
                    f"a URL")
            if self.nullable is True:
                problems.append(
                    f"{name}: a primary key cannot be Optional: a record "
                    f"without an identity cannot be fetched, updated or "
                    f"deleted")

        problems += self._lookup_problems(type_name)

        problems += self._choice_problems(type_name)
        problems += self._many_problems()
        problems += self._ref_problems(type_name)
        problems += _deprecation_problems(name, self.deprecated)
        if self.deprecated is not None and self.pk is True:
            problems.append(f"{name}: a primary key cannot be deprecated: every "
                            f"record is addressed by it until the resource goes")

        if self.searchable is True and self.type is not str:
            problems.append(
                f"{name}: only text can be searchable, since search is a "
                f"case-insensitive substring match. For {type_name}, list "
                f"the lookups in filterable")

        constraint_problems = self._constraint_problems(type_name)
        problems += constraint_problems
        if not constraint_problems:
            # Each needs constraints that make sense to check a value against.
            problems += self._choice_constraint_problems()
            problems += self._default_problems(type_name)
            problems += self._initial_problems(type_name)
        return problems

    def _write_only_problems(self) -> list[str]:
        """What a field nobody reads back cannot also be."""
        if self.write_only is not True:
            return []
        name = self.name
        problems: list[str] = []
        if self.pk is True:
            problems.append(f"{name}: a primary key is how a record is named back to "
                            f"its client, so it cannot be write-only")
        if self.read_only is True:
            problems.append(f"{name}: read-only and write-only at once is a field no "
                            f"write carries and no answer shows")
        if (_is_collection(self.lookups) and self.lookups) or self.searchable is True \
                or self.orderable is True:
            problems.append(f"{name}: a write-only field can be neither filtered, "
                            f"searched nor ordered by: each answer would tell its "
                            f"value apart, one guess at a time")
        return problems

    def _message_problems(self) -> list[str]:
        """What a field holding a message cannot be."""
        name, message = self.name, self.type.name
        problems: list[str] = []
        if self.pk is True:
            problems.append(f"{name}: a primary key is one scalar value, not a {message}")
        if not _is_collection(self.lookups) or self.lookups or self.searchable is True \
                or self.orderable is True:
            problems.append(
                f"{name}: a {message} can be neither filtered, searched nor ordered by: "
                f"it is stored as one JSON value, whose parts no portable SQL reaches")
        if self.choices:
            problems.append(f"{name}: choices go on the fields of {message}")
        given = [option for option in CONSTRAINTS if getattr(self, option) is not None]
        if given:
            problems.append(f"{name}: {', '.join(given)} constrain a value of {message}'s "
                            f"own fields; declare them there"
                            + ("; for how many items the list holds, use min_items "
                               "and max_items" if self.many is True else ""))
        if self.ref is not None:
            problems.append(f"{name}: a reference holds a key, and a {message} is a "
                            f"structure; declare ref= on the field of it that holds one")
        if self.has_initial:
            problems.append(f"{name}: a {message} has no initial value; the server "
                            f"stores what it computes")
        problems += _deprecation_problems(name, self.deprecated)
        if self.has_default and self.read_only is True:
            problems.append(f"{name}: it is read-only, so no write carries it and a "
                            f"default would never apply")
        elif self.has_default:
            empty: tuple[()] | None = () if self.many is True else None
            if self.default != empty or (empty is None and self.nullable is not True):
                problems.append(
                    f"{name}: the default of a {message} field is "
                    + ("an empty list" if self.many is True else
                       "None, on an Optional one")
                    + ": a structure's defaults live on its own fields")
        return problems

    def _constraint_problems(self, type_name: str) -> list[str]:
        name = self.name
        problems: list[str] = []
        for option in ('max_length', 'min_length'):
            value = getattr(self, option)
            if value is None:
                continue
            if self.type is not str:
                items = option.replace('length', 'items')
                problems.append(f"{name}: {option} only applies to str, "
                                f"not {type_name}"
                                + (f"; for how many items the list holds, use "
                                   f"{items}" if self.many is True else ""))
            elif isinstance(value, bool) or not isinstance(value, int) or value < 1:
                problems.append(f"{name}: {option} must be a positive "
                                f"integer, not {value!r}")
        if not problems and self.min_length is not None and self.max_length is not None \
                and self.min_length > self.max_length:
            problems.append(f"{name}: min_length ({self.min_length}) is more than "
                            f"max_length ({self.max_length}): no text could be stored")
        if self.pattern is not None:
            if self.type is not str:
                problems.append(f"{name}: pattern only applies to str, not {type_name}")
            elif not isinstance(self.pattern, str):
                problems.append(f"{name}: pattern is a regular expression, as text")
            else:
                try:
                    re.compile(self.pattern)
                except re.error as error:
                    problems.append(f"{name}: pattern is not a regular expression "
                                    f"({error})")
        return problems + self._bound_problems(type_name)

    def _bound_problems(self, type_name: str) -> list[str]:
        name = self.name
        given = [option for option in BOUNDS if getattr(self, option) is not None]
        if not given:
            return []
        if self.type not in NUMBER_TYPES:
            return [f"{name}: {', '.join(given)} bound a number (int, float, "
                    f"Decimal), not {type_name}"]
        problems: list[str] = []
        for option in given:
            bound = getattr(self, option)
            if not _is_bound_of(self.type, bound):
                problems.append(
                    f"{name}: {option} has to be a finite "
                    f"{'int or Decimal' if self.type is decimal.Decimal else type_name}"
                    f", not {bound!r}"
                    + (": a float bound would be compared through its binary "
                       "expansion" if isinstance(bound, float) else ''))
        if problems:
            return problems
        if self.ge is not None and self.gt is not None:
            problems.append(f"{name}: ge and gt both say where it starts; keep one")
        if self.le is not None and self.lt is not None:
            problems.append(f"{name}: le and lt both say where it ends; keep one")
        lower = self.ge if self.ge is not None else self.gt
        upper = self.le if self.le is not None else self.lt
        if not problems and lower is not None and upper is not None and (
                lower > upper
                or lower == upper and (self.gt is not None or self.lt is not None)):
            problems.append(f"{name}: no number is within its bounds, so no value "
                            f"could ever be stored")
        return problems

    def _choice_constraint_problems(self) -> list[str]:
        # Constraints on an enumeration are for the client that reads the
        # schema; a choice they rule out could be listed and never written.
        if not self.choices or not _is_collection(self.choices):
            return []
        for choice in self.choices:
            if _is_value_of(self.type, choice) and constraint_problem(self, choice):
                return [f"{self.name}: the choice {choice!r} is "
                        f"{constraint_problem(self, choice)}, so it could never be stored"]
        return []

    def _initial_problems(self, type_name: str) -> list[str]:
        name = self.name
        if not self.has_initial:
            return []
        if self.read_only is not True or self.pk is True:
            return [f"{name}: initial is what the server stores in a read-only "
                    f"field no client sends. For a writable one, default= is what "
                    f"a create that omits it stores"]
        if self.has_default:
            return [f"{name}: a field has a default or an initial value, not both"]
        value = self.initial
        if value is None:
            return [] if self.nullable is True else [
                f"{name}: initial=None on a field that is never null"]
        if self.many is True:
            if not isinstance(value, tuple):
                return [f"{name}: the initial value of a list is a list of "
                        f"{type_name}, not a {type(value).__name__}"]
            for item in value:
                problems = self._one_value_problems('initial value', item, type_name)
                if problems:
                    return problems
            return []
        return self._one_value_problems('initial value', value, type_name)

    def _choice_problems(self, type_name: str) -> list[str]:
        name, choices = self.name, self.choices
        if not _is_collection(choices):
            return [f"{name}: choices must be a list of values, not {choices!r}"]
        if not choices:
            return []
        problems: list[str] = []
        if self.type not in (str, int):
            problems.append(f"{name}: an enumeration holds text or integers, not "
                            f"{type_name}: those are the values every JSON "
                            f"parser, OpenAPI tool and protobuf enum agree on")
            return problems
        wrong = [value for value in choices if not _is_value_of(self.type, value)]
        if wrong:
            problems.append(f"{name}: every choice has to be a {type_name}")
        if len(set(choices)) != len(choices):
            problems.append(f"{name}: a choice is listed more than once")
        if self.searchable is True:
            problems.append(f"{name}: an enumeration is filtered by equality, "
                            f"never searched")
        return problems

    def _ref_problems(self, type_name: str) -> list[str]:
        name, ref = self.name, self.ref
        if ref is None:
            return []
        if not isinstance(ref, str):
            return [f"{name}: ref names a resource, as text: ref='Category', or "
                    f"ref='catalog.Product' for one of another service"]
        service_name, _, resource_name = ref.rpartition('.')
        problems = _resource_name_problems(resource_name)
        if '.' in ref and not _SERVICE_NAME.fullmatch(service_name):
            problems.append(f"ref {ref!r}: before the dot goes the other service's "
                            f"name, lowercase as in @service(name=...): 'catalog.Product'")
        if problems:
            return [f"{name}: {problem}" for problem in problems]
        if self.pk is True:
            problems.append(f"{name}: a primary key is the record's own identity, "
                            f"not a reference to another one")
        if self.type not in PK_TYPES:
            problems.append(f"{name}: a reference holds a key, which is int, str or "
                            f"UUID, not {type_name}")
        if self.choices:
            problems.append(f"{name}: a reference takes any key its resource has, "
                            f"not a fixed list of values")
        return problems

    def _count_problems(self) -> list[str]:
        """``min_items`` and ``max_items``: only on a list, and coherent."""
        name = self.name
        given = [option for option in ITEM_COUNTS if getattr(self, option) is not None]
        if not given:
            return []
        if self.many is not True:
            return [f"{name}: {' and '.join(given)} only apply to a list; a single "
                    f"value has no items to count"]
        problems: list[str] = []
        for option in given:
            value = getattr(self, option)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                problems.append(f"{name}: {option} must be a whole number of items, "
                                f"0 or more, not {value!r}")
        if problems:
            return problems
        if self.max_items == 0:
            problems.append(f"{name}: max_items of 0 leaves a list that is always "
                            f"empty; drop the field instead")
        if self.min_items is not None and self.max_items is not None \
                and self.min_items > self.max_items:
            problems.append(f"{name}: min_items ({self.min_items}) is more than "
                            f"max_items ({self.max_items}): no list could be stored")
        if problems:
            return problems
        for what, value in (('default', self.default), ('initial value', self.initial)):
            if value is NO_DEFAULT or not isinstance(value, tuple):
                continue
            problem = count_problem(self, len(value))
            if problem:
                problems.append(f"{name}: the {what} is {problem}, so it could "
                                f"never be stored")
        return problems

    def _many_problems(self) -> list[str]:
        if self.many is not True:
            return []
        name = self.name
        problems: list[str] = []
        if self.pk is True:
            problems.append(f"{name}: a primary key is one value, not a list")
        if _is_collection(self.lookups) and self.lookups:
            problems.append(
                f"{name}: a list cannot be filtered: what 'contains' means for "
                f"a list differs from one database to the next, so the fake "
                f"and the server would disagree")
        if self.searchable is True or self.orderable is True:
            problems.append(f"{name}: a list can be neither searched nor "
                            f"ordered by")
        return problems

    def _default_problems(self, type_name: str) -> list[str]:
        name = self.name
        if not self.has_default:
            return []
        if self.read_only is True:
            return [f"{name}: it is read-only, so no write carries it and a "
                    f"default would never apply. The server sets it; drop the "
                    f"default, or make the field writable"]
        if self.pk is True:
            return [f"{name}: a primary key cannot have a default: every "
                    f"record would get the same identity"]
        value = self.default
        if value is None:
            if self.nullable is True:
                return []
            return [f"{name}: default=None on a field that is never null. "
                    f"Declare it Optional[{type_name}], or give a {type_name}"]
        if self.many is True:
            if not isinstance(value, tuple):
                return [f"{name}: the default of a list is a list of "
                        f"{type_name}, not a {type(value).__name__}"]
            for item in value:
                problems = self._one_value_problems('default', item, type_name)
                if problems:
                    return problems
            return []
        return self._one_value_problems('default', value, type_name)

    def _one_value_problems(self, what: str, value: Any, type_name: str) -> list[str]:
        name = self.name
        if self.choices and value not in self.choices:
            return [f"{name}: the {what} {value!r} is not one of its choices"]
        if not _is_value_of(self.type, value):
            return [f"{name}: the {what} has to be a {type_name}, not a "
                    f"{type(value).__name__}: it is stored as it is, and sent "
                    f"back in the field's wire form"]
        if (self.type is datetime.datetime and value.utcoffset() is None):
            return [f"{name}: a datetime {what} needs a time zone. The wire "
                    f"form of a datetime carries its offset (RFC 3339), and a "
                    f"naive one has none to send"]
        problem = constraint_problem(self, value)
        if problem:
            return [f"{name}: the {what} is {problem}, so it could never be stored"]
        return []

    def _lookup_problems(self, type_name: str) -> list[str]:
        name = self.name
        if not _is_collection(self.lookups):
            return [f"{name}: lookups must be a list of lookup names, not "
                    f"{self.lookups!r}"]

        # An enumeration is compared for equality and nothing else: text
        # lookups on it would be a way to ask about values it cannot hold.
        allowed = EQUALITY_LOOKUPS if self.choices else LOOKUPS_BY_TYPE[self.type]
        if self.nullable is True:
            allowed += ('isnull',)

        problems: list[str] = []
        for lookup in self.lookups:
            if lookup not in LOOKUPS:
                problems.append(
                    f"{name}: {lookup!r} is not a lookup a contract can "
                    f"allow. The ones it can: {', '.join(LOOKUPS)}")
            elif lookup == 'isnull' and self.nullable is not True:
                problems.append(
                    f"{name}: 'isnull' on a field that is never null would "
                    f"always give the same answer. Declare it "
                    f"Optional[{type_name}] if it can be null, or drop the "
                    f"lookup")
            elif lookup not in allowed:
                problems.append(
                    f"{name}: {lookup!r} does not apply to {type_name}, "
                    f"which admits {', '.join(allowed)}")
        return problems


@dataclass(frozen=True)
class MessageSpec:
    """A structure without identity, held by a field, a parameter or an
    action's answer: the lines of an order, an address, a quote.

    Its fields are written whole with the record or the call that carries
    them: none is a key, none is read-only, none is filtered on. A message may
    hold other messages, and lists of them.
    """

    name: str
    fields: Sequence[FieldSpec]

    def __post_init__(self) -> None:
        fields = tuple(self.fields) if _is_collection(self.fields) else None
        problems = list(_resource_name_problems(self.name))
        if fields is None or not all(isinstance(f, FieldSpec) for f in fields):
            problems.append('fields must be a list of FieldSpec')
        else:
            if not fields:
                problems.append('it has no fields, so it would always travel empty')
            problems += _message_field_problems(fields)
        if problems:
            raise ContractError(f'message {self.name!r}', problems)
        object.__setattr__(self, 'fields', fields)

    def field(self, name: str) -> FieldSpec:
        for candidate in self.fields:
            if candidate.name == name:
                return candidate
        raise KeyError(f"{self.name} has no field {name!r}; it has "
                       f"{', '.join(f.name for f in self.fields)}")

    def messages(self) -> list[MessageSpec]:
        """Every message this one holds, at any depth, itself last."""
        found: dict[str, MessageSpec] = {}
        for field in self.fields:
            if field.message is not None:
                for inner in field.message.messages():
                    found.setdefault(inner.name, inner)
        found.setdefault(self.name, self)
        return list(found.values())


def _messages_in(fields: Iterable[FieldSpec]) -> list[MessageSpec]:
    found: dict[str, MessageSpec] = {}
    for field in fields:
        if field.message is not None:
            for inner in field.message.messages():
                found.setdefault(inner.name, inner)
    return list(found.values())


def _message_field_problems(fields: Sequence[FieldSpec]) -> list[str]:
    problems: list[str] = []
    for field in fields:
        if field.pk:
            problems.append(f"{field.name}: a message has no identity, so no key; "
                            f"a structure with one is a resource")
        if field.read_only:
            problems.append(f"{field.name}: a message is written whole; make the "
                            f"field that holds it read-only instead")
        if field.lookups or field.searchable or field.orderable:
            problems.append(f"{field.name}: nothing inside a message is filtered, "
                            f"searched or ordered by")
        if field.has_initial:
            problems.append(f"{field.name}: initial= is for a read-only field of a "
                            f"resource")
        if field.write_only:
            problems.append(f"{field.name}: a message is answered whole; make the "
                            f"field that holds it write-only instead")
    names = [f.name for f in fields]
    problems += [f"field {n!r} is declared more than once"
                 for n in sorted({n for n in names if names.count(n) > 1})]
    return problems


#: The statuses a declared error may answer with. What the framework answers
#: itself is left out -- 400 and 401, 429, every 5xx -- so that a status a client
#: or a proxy acts on (refresh the token, wait, retry) never means a business rule.
ERROR_STATUSES = (402, 403, 404, 409, 410, 422, 423, 451)

#: How an error is told apart on the wire.
_ERROR_CODE = re.compile(r'[a-z][a-z0-9_]*')


@dataclass(frozen=True)
class ErrorSpec:
    """A business error an operation may answer with: a code that never changes,
    an HTTP status, and the values that go with it.

    ``description`` is prose for whoever reads the contract, and
    ``declaration`` the :class:`DomainError` class it came from, which is what
    the client raises: neither is part of what two contracts are compared by.
    """

    name: str
    code: str
    status: int = 409
    fields: Sequence[FieldSpec] = ()
    description: str = dataclasses.field(default='', compare=False)
    declaration: Any = dataclasses.field(default=None, compare=False, repr=False)

    def __post_init__(self) -> None:
        fields = tuple(self.fields) if _is_collection(self.fields) else None
        problems: list[str] = []
        if not (isinstance(self.name, str) and _IDENTIFIER.fullmatch(self.name)):
            problems.append(f'error name {self.name!r} is not an ASCII identifier starting '
                            f'with a letter: it becomes a schema of the OpenAPI document')
        if not (isinstance(self.code, str) and _ERROR_CODE.fullmatch(self.code)):
            problems.append(f"code {self.code!r}: clients in any language compare it, so it "
                            f"is lowercase letters, digits and underscores: 'out_of_stock'")
        if isinstance(self.status, bool) or self.status not in ERROR_STATUSES:
            problems.append(f"status {self.status!r}: a declared error answers one of "
                            f"{', '.join(map(str, ERROR_STATUSES))}. 400, 401, 429 and 5xx "
                            f"are the framework's own answers, which clients act on by "
                            f"themselves")
        if fields is None or not all(isinstance(f, FieldSpec) for f in fields):
            problems.append('fields must be a list of FieldSpec')
        else:
            problems += [problem.replace('a message', 'an error')
                         for problem in _message_field_problems(fields)]
            problems += [f"{f.name}: every error already has an attribute called that; "
                         f"rename the field" for f in fields if f.name in _ERROR_ATTRIBUTES]
        if problems:
            raise ContractError(f'error {self.name!r}', problems)
        object.__setattr__(self, 'fields', fields)

    def messages(self) -> list[MessageSpec]:
        """Every message its fields hold, at any depth."""
        return _messages_in(self.fields)


#: The longest type of an event, which is what the column of an outbox holds.
MAX_EVENT_TYPE = 100

#: What an event is told apart by, in any language and through any queue: visible
#: ASCII, which CloudEvents and every header take as it is.
_EVENT_TYPE = re.compile(rf'[!-~]{{1,{MAX_EVENT_TYPE}}}')


def default_event_type(service: str, version: str, name: str) -> str:
    """The type of an event that does not declare its own: ``orders.v1.OrderPlaced``.

    With the version, so that who reads those of ``v1`` is not sent those of ``v2``.
    """
    return f'{service}.{version}.{name}'


@dataclass(frozen=True)
class EventSpec:
    """Something a service announces: a type that never changes, and what it says.

    ``type`` is ``''`` until a service holds the event and gives it its own.
    ``description`` and ``declaration`` are as an :class:`ErrorSpec`'s: not part of
    what two contracts are compared by.
    """

    name: str
    type: str = ''
    fields: Sequence[FieldSpec] = ()
    #: Why it is on its way out, and what to read instead; ``None`` when it is not.
    deprecated: str | None = None
    description: str = dataclasses.field(default='', compare=False)
    declaration: Any = dataclasses.field(default=None, compare=False, repr=False)

    def __post_init__(self) -> None:
        fields = tuple(self.fields) if _is_collection(self.fields) else None
        problems: list[str] = []
        if not (isinstance(self.name, str) and _IDENTIFIER.fullmatch(self.name)):
            problems.append(f'event name {self.name!r} is not an ASCII identifier starting '
                            f'with a letter: it becomes a schema of the OpenAPI document')
        if self.type != '' and not (isinstance(self.type, str)
                                    and _EVENT_TYPE.fullmatch(self.type)):
            problems.append(f"type {self.type!r}: consumers in any language compare it, so it "
                            f"is 1 to {MAX_EVENT_TYPE} visible ASCII characters with no space: "
                            f"'com.example.orders.placed'")
        problems += _deprecation_problems('the event', self.deprecated)
        if fields is None or not all(isinstance(f, FieldSpec) for f in fields):
            problems.append('fields must be a list of FieldSpec')
        else:
            problems += [problem.replace('a message', 'an event')
                         for problem in _message_field_problems(fields)]
            problems += [f"{f.name}: every event already has an attribute called that; "
                         f"rename the field" for f in fields if f.name in _EVENT_ATTRIBUTES]
        if problems:
            raise ContractError(f'event {self.name!r}', problems)
        object.__setattr__(self, 'fields', fields)

    def messages(self) -> list[MessageSpec]:
        """Every message its fields hold, at any depth."""
        return _messages_in(self.fields)


def _errors(where: str, errors: Any) -> tuple[tuple[ErrorSpec, ...], list[str]]:
    """``(canonical errors, problems)`` for the errors of one operation: specs or
    :class:`DomainError` classes, kept sorted so equal declarations compare equal."""
    if not _is_collection(errors):
        return (), [f"{where}: errors takes a list of DomainError classes, such as "
                    f"[OutOfStock], not {errors!r}"]
    specs: list[ErrorSpec] = []
    problems: list[str] = []
    for error in errors:
        if isinstance(error, ErrorSpec):
            specs.append(error)
        elif _is_error_class(error):
            specs.append(error.__remote_contract__)
        else:
            problems.append(f"{where}: {_type_name(error)} is not a business error. Declare "
                            f"it: class OutOfStock(DomainError, status=409)")
    codes = [spec.code for spec in specs]
    problems += [f"{where}: the code {code!r} is listed more than once, and a client could "
                 f"not tell which error it got"
                 for code in sorted({c for c in codes if codes.count(c) > 1})]
    return tuple(sorted(specs, key=lambda spec: spec.code)), problems


#: The operations that can answer with a declared error, besides the actions:
#: the ones the service's own code runs in, through a hook.
ERROR_OPERATIONS = ('create', 'update', 'delete')


def _operation_errors(errors: Any, operations: Sequence[str],
                      ) -> tuple[_ErrorTable | None, list[str]]:
    """``(canonical errors, problems)`` for a resource: ``None``, or pairs of
    ``(operation, errors)`` in the order of :data:`OPERATIONS`."""
    if errors is None:
        return None, []
    if not isinstance(errors, dict):
        if _is_collection(errors) and all(_is_collection(item) and len(item) == 2
                                          for item in errors):
            errors = dict(errors)
        else:
            return None, ["errors says which operation answers each one: "
                          "errors={'create': [AccountBlocked]}. An action lists its own, "
                          "@action(errors=[...])"]
    problems: list[str] = []
    table: dict[str, tuple[ErrorSpec, ...]] = {}
    for operation, listed in errors.items():
        if operation not in ERROR_OPERATIONS:
            problems.append(f"errors names {operation!r}: only {', '.join(ERROR_OPERATIONS)} "
                            f"run code of the service, in a hook, that could raise one. An "
                            f"action lists its own, @action(errors=[...])")
        elif operation not in operations:
            problems.append(f"errors names {operation!r}, which is not one of its operations "
                            f"({', '.join(operations)})")
        else:
            table[operation], listed_problems = _errors(operation, listed)
            problems += listed_problems
    if problems:
        return None, problems
    return tuple((operation, table[operation]) for operation in ERROR_OPERATIONS
                 if table.get(operation)) or None, []


@dataclass(frozen=True)
class ActionSpec:
    """An operation that is not CRUD: on one record, ``POST .../{pk}/<name>/``,
    or on the collection, ``POST .../<name>/`` (``on='collection'``).

    ``params`` are the body, as fields (``read_only`` and ``pk`` never apply).
    ``returns`` is ``'record'`` -- the record, as it stands after the action --,
    ``'nothing'``, or a :class:`MessageSpec` the action answers with. ``idempotent`` says repeating it is safe, which is what
    lets the client retry it after a network failure.
    """

    name: str
    params: Sequence[FieldSpec] = ()
    returns: str | MessageSpec = 'record'
    idempotent: bool = False
    #: The identities that may call it, or ``None`` for whoever the door admits.
    callers: Sequence[str] | None = None
    #: ``'record'``: it runs on one record, named by its key. ``'collection'``:
    #: on none, as a verb of the resource as a whole -- a quote for a cart, a
    #: check against the catalogue.
    on: str = 'record'
    #: The business errors it may answer with (:class:`ErrorSpec`).
    errors: Sequence[ErrorSpec] = ()
    #: The most records one request may run it on, all of them or none, or
    #: ``None``: one request per record.
    batch: int | None = None

    def __post_init__(self) -> None:
        params = tuple(self.params) if _is_collection(self.params) else None
        problems: list[str] = []
        if self.on not in ACTION_TARGETS:
            problems.append(f"on is 'record' or 'collection', not {self.on!r}")
        elif self.on == 'collection' and self.returns == 'record':
            problems.append('an action on the collection has no record to answer '
                            'with: it returns a Message, or None')
        problems += _batch_size_problems(self.batch)
        if self.batch is not None and self.on == 'collection':
            problems.append('batch= runs an action on many records at once, and this one '
                            'runs on none')
        if self.callers is not None:
            caller_problems = _names_problems(self.name, self.callers)
            problems += caller_problems
            if not caller_problems:
                object.__setattr__(self, 'callers', tuple(sorted(set(self.callers))))
        if not (isinstance(self.name, str) and _IDENTIFIER.fullmatch(self.name)):
            problems.append(f'{self.name!r}: an action name becomes a URL segment '
                            f'and a protobuf rpc, so it is an ASCII identifier')
        if params is None or not all(isinstance(p, FieldSpec) for p in params):
            problems.append('params must be a list of FieldSpec')
        else:
            problems += [f'{p.name}: a parameter is neither a key nor read-only'
                         for p in params if p.pk or p.read_only]
            problems += [f'{p.name}: a parameter is not filtered, searched or ordered'
                         for p in params if p.lookups or p.searchable or p.orderable]
            names = [p.name for p in params]
            problems += [f'parameter {n!r} is declared more than once'
                         for n in sorted({n for n in names if names.count(n) > 1})]
        if not (isinstance(self.returns, MessageSpec) or self.returns in ('record', 'nothing')):
            problems.append(f"returns is 'record', 'nothing' or a message, not "
                            f"{self.returns!r}")
        problems += _flag_problems(self.name, idempotent=self.idempotent)
        errors, error_problems = _errors(str(self.name), self.errors)
        problems += error_problems
        if problems:
            raise ContractError(f'action {self.name!r}', problems)
        object.__setattr__(self, 'errors', errors)
        object.__setattr__(self, 'params', params)

    def param(self, name: str) -> FieldSpec:
        return next(p for p in self.params if p.name == name)

    @property
    def message(self) -> MessageSpec | None:
        """The :class:`MessageSpec` it answers with, or ``None``."""
        return self.returns if isinstance(self.returns, MessageSpec) else None

    @property
    def on_collection(self) -> bool:
        """Whether it runs on the collection, with no record and no key."""
        return self.on == 'collection'


#: What an action runs on.
ACTION_TARGETS = ('record', 'collection')


def action(_function: object = None, *, idempotent: bool = False,
           callers: Sequence[str] | None = None, on: str = 'record',
           errors: Sequence[type[DomainError]] = (),
           batch: int | None = None) -> Callable[[_F], _F]:
    """Mark a method of a resource as an action of the contract::

        class Order(Resource, operations=['list', 'get']):
            id: int = Field(pk=True)

            @action(idempotent=True)
            def cancel(self, reason: str) -> 'Order': ...

    Its annotated parameters are the body; it returns the resource (the record
    after the action) or ``None``. The body is never run by the contract: a
    server is given each action's implementation when it is built.

    ``callers`` names the identities that may call it (``['backoffice']``),
    over the resource's own ``callers=`` -- see :class:`Resource`.

    ``on='collection'`` declares a verb of the resource as a whole, with no
    record and no key: ``POST /v1/orders/quote/``. Its implementation is
    called with the parameters alone, and it answers a Message or nothing::

        @action(on='collection')
        def quote(self, lines: list[Line]) -> Quote: ...

    ``errors`` lists the business errors it may answer with, each a
    :class:`DomainError`: the implementation raises one, and the client
    catches the same class::

        @action(errors=[OutOfStock])
        def reserve(self, quantity: int) -> 'Product': ...

    ``batch=50`` lets one request run it on up to that many records, on all of
    them or on none. The implementation stays the one for a single record::

        inventory.Stock.bulk_reserve([{'sku': 'TRN-1', 'quantity': 2},
                                      {'sku': 'BUL-8', 'quantity': 1}])
    """
    if _function is not None:
        raise TypeError('@action takes its options as keywords: @action() or '
                        '@action(idempotent=True)')

    def mark(function: _F) -> _F:
        # A record the generated client answers is an instance of the
        # resource, so it has this method. Kept as written, calling it on a
        # record ran the `...` body: it returned None and sent nothing, and a
        # write was lost without a word. Its signature stays the declared
        # one (functools.wraps), which is all the contract reads.
        @functools.wraps(function)
        def declared_only(self: Any, *args: Any, **kwargs: Any) -> NoReturn:
            owner = type(self).__name__
            raise TypeError(
                f'{owner}.{function.__name__}() is an action of the contract: it is '
                f'declared here and run by the server, and calling it on a record sends '
                f'nothing. Call it through the client, '
                f'client.{owner}.{function.__name__}(<pk>, ...), or on an instance of a '
                f'RemoteModel(contract=...).')
        # A function attribute, read back by _actions_from_class.
        declared_only.__remote_action__ = {  # type: ignore[attr-defined]
            'idempotent': idempotent, 'callers': callers, 'on': on, 'errors': errors,
            'batch': batch}
        return cast(_F, declared_only)
    return mark


@dataclass(frozen=True)
class ResourceSpec:
    """A record type in a service, and what a client may do with it.

    ``fields`` keeps declaration order; ``operations`` is a tuple in the order
    of :data:`OPERATIONS`.
    """

    name: str
    fields: Sequence[FieldSpec]
    operations: Sequence[str] = DEFAULT_OPERATIONS
    #: Records in a page of ``list`` when no ``limit`` is asked for.
    page_size: int = DEFAULT_PAGE_SIZE
    #: The most records one page holds, whatever ``limit`` asks for.
    max_page_size: int = DEFAULT_MAX_PAGE_SIZE
    #: Operations on one record that are not CRUD (:class:`ActionSpec`).
    actions: Sequence[ActionSpec] = ()
    # Any: given as a mapping, a list of identities or a list of pairs, and
    # kept as the pairs.
    #: Who may call each operation: ``None``, or ``(operation, identities)``
    #: pairs. An operation not named is open to whoever the door admits.
    callers: Any = None
    #: The business errors of ``create``, ``update`` and ``delete``: given as a
    #: mapping, kept as ``(operation, errors)`` pairs, ``None`` when none has any.
    errors: Any = None
    #: Its segment of the URL, after the version. Given as ``None``, the name
    #: lower-cased with an ``s``: a rule, not English.
    path: str = None  # type: ignore[assignment]  # __post_init__ fills it in
    #: The most records one request may create, update or delete together, or
    #: ``None``: one request per record.
    batch: int | None = None
    #: For how many seconds a client may answer a read from what it read before,
    #: or ``None``: every read is asked.
    cache: int | None = None

    def __post_init__(self) -> None:
        if self.path is None:
            object.__setattr__(self, 'path', default_path(self.name))
        actions = tuple(self.actions) if _is_collection(self.actions) else None
        if actions is None or not all(isinstance(a, ActionSpec) for a in actions):
            raise ContractError(f'resource {self.name!r}',
                                ['actions must be a list of ActionSpec'])
        object.__setattr__(self, 'actions', actions)
        fields = tuple(self.fields) if _is_collection(self.fields) else None
        operations, problems = _operations(self.operations)
        problems = _resource_name_problems(self.name) + problems
        if self.path != default_path(self.name):    # else the name's problem
            problems += _path_problems(self.path)
        problems += _page_problems(self.page_size, self.max_page_size, operations)
        problems += _batch_problems(self.batch, operations)
        problems += _cache_problems(self.cache, operations)
        callers, caller_problems = _callers(self.callers, operations)
        problems += caller_problems
        errors, error_problems = _operation_errors(self.errors, operations)
        problems += error_problems

        if fields is None or not all(isinstance(f, FieldSpec) for f in fields):
            problems.append('fields must be a list of FieldSpec')
        else:
            problems += _pk_count_problems(sum(f.pk for f in fields))
            problems += _unlisted_capability_problems(fields, operations)
            problems += _unwritten_default_problems(fields, operations)
            names = [f.name for f in fields]
            problems += [f"field {name!r} is declared more than once"
                         for name in sorted({n for n in names
                                             if names.count(n) > 1})]
            problems += _action_problems(actions, names, [f.name for f in fields if f.pk])

        if problems:
            raise ContractError(f'resource {self.name!r}', problems)
        object.__setattr__(self, 'fields', fields)
        object.__setattr__(self, 'operations', operations)
        object.__setattr__(self, 'callers', callers)
        object.__setattr__(self, 'errors', errors)

    def errors_for(self, operation: str | ActionSpec) -> tuple[ErrorSpec, ...]:
        """The business errors ``operation`` may answer with: a CRUD operation's
        name, or an :class:`ActionSpec`."""
        if isinstance(operation, ActionSpec):
            return tuple(operation.errors)
        for name, errors in self.errors or ():
            if name == operation:
                return cast('tuple[ErrorSpec, ...]', errors)
        return ()

    def callers_for(self, operation: str | ActionSpec) -> frozenset[str] | None:
        """The identities that may call ``operation`` -- a CRUD operation's name,
        or an :class:`ActionSpec` -- as a frozenset, or ``None`` for anyone the
        door admits."""
        if isinstance(operation, ActionSpec):
            return None if operation.callers is None else frozenset(operation.callers)
        for name, identities in self.callers or ():
            if name == operation:
                return frozenset(identities)
        return None

    @property
    def pk(self) -> FieldSpec:
        """The field that identifies a record."""
        return next(f for f in self.fields if f.pk)

    def action(self, name: str) -> ActionSpec:
        for candidate in self.actions:
            if candidate.name == name:
                return candidate
        raise KeyError(f'{self.name} has no action {name!r}')

    def batch_of(self, name: str) -> str | ActionSpec:
        """What a batch called ``name`` runs on each record: the CRUD operation, by
        its name, or the action."""
        return name if name in BATCHED else self.action(name)

    def field(self, name: str) -> FieldSpec:
        for candidate in self.fields:
            if candidate.name == name:
                return candidate
        raise KeyError(
            f"{self.name} has no field {name!r}; it has "
            f"{', '.join(f.name for f in self.fields)}")


@dataclass(frozen=True)
class ServiceSpec:
    """A named, versioned service, the resources it serves and the events it sends."""

    name: str
    version: str
    resources: Sequence[ResourceSpec]
    #: Why this version is on its way out and what replaces it, or ``None``.
    #: Served, it answers with the ``Deprecation`` header.
    deprecated: str | None = None
    #: The date (``YYYY-MM-DD``) after which this version may stop answering,
    #: sent as the ``Sunset`` header (RFC 8594). Only with ``deprecated``.
    sunset: str | None = None
    #: What it announces, through an outbox, to whoever reads its queue. Each has its
    #: type here, its own or :func:`default_event_type`.
    events: Sequence[EventSpec] = ()

    def __post_init__(self) -> None:
        resources = (tuple(self.resources) if _is_collection(self.resources)
                     else self.resources)
        events = _typed_events(self.name, self.version, self.events)
        problems = (_service_identity_problems(self.name, self.version)
                    + _service_resource_problems(resources, self.name, events)
                    + _deprecation_problems('the service', self.deprecated)
                    + _sunset_problems(self.deprecated, self.sunset))
        if problems:
            raise ContractError(f'service {self.name!r}', problems)
        object.__setattr__(self, 'resources', resources)
        object.__setattr__(self, 'events', events)

    def resource(self, name: str) -> ResourceSpec:
        for candidate in self.resources:
            if candidate.name == name:
                return candidate
        raise KeyError(
            f"service {self.name} {self.version} has no resource {name!r}; it "
            f"has {', '.join(r.name for r in self.resources)}")

    def event(self, name: str) -> EventSpec:
        for candidate in self.events:
            if candidate.name == name:
                return candidate
        raise KeyError(f"service {self.name} {self.version} has no event {name!r}")

    @property
    def messages(self) -> tuple[MessageSpec, ...]:
        """Every message the service uses, by name, inner ones first.

        Derived from the resources and the events, so it cannot list one nobody
        uses, nor miss one somebody does.
        """
        return _messages_of(self.resources, events=self.events)

    @property
    def errors(self) -> tuple[ErrorSpec, ...]:
        """Every business error its operations may answer with, by code."""
        found = {error.name: error for _where, error in _error_uses(self.resources)}
        return tuple(sorted(found.values(), key=lambda error: error.code))

    def message(self, name: str) -> MessageSpec:
        for candidate in self.messages:
            if candidate.name == name:
                return candidate
        raise KeyError(f"service {self.name} {self.version} uses no message {name!r}")


def _error_uses(resources: Iterable[ResourceSpec]) -> Iterator[tuple[str, ErrorSpec]]:
    """``(where, error)`` for every error each operation lists."""
    for resource in resources:
        for operation, errors in resource.errors or ():
            for error in errors:
                yield f'{resource.name} {operation}', error
        for act in resource.actions:
            for error in act.errors:
                yield f'{resource.name}.{act.name}()', error


def _typed_events(service: str, version: str, events: Any) -> Any:
    """``events`` with the type each travels under; as they came when they are not events,
    which :func:`_service_resource_problems` says."""
    if not (_is_collection(events) and all(isinstance(e, EventSpec) for e in events)):
        return events
    # With no name to make a type of, its own stands for it: the service is refused.
    nameless = bool(_service_identity_problems(service, version))
    typed = []
    for event in events:
        given = event.type or (event.name if nameless
                               else default_event_type(service, version, event.name))
        # One too long keeps none, and is a problem of the service's.
        typed.append(dataclasses.replace(event, type=given) if len(given) <= MAX_EVENT_TYPE
                     and given != event.type else event)
    return tuple(typed)


def _holders(resources: Iterable[ResourceSpec], errors: bool = True,
             events: Iterable[EventSpec] = ()) -> Iterator[tuple[str, MessageSpec | None]]:
    """``(where, FieldSpec or MessageSpec)``: every field, parameter and answer
    of the resources that can hold a message, and every field of the events; and
    every field of their errors, unless ``errors`` is false."""
    resources = list(resources)
    for event in events:
        for field in event.fields:
            yield f'{event.name}.{field.name}', field.message
    if errors:
        for where, error in _error_uses(resources):
            for field in error.fields:
                yield f'{where} {error.name}.{field.name}', field.message
    for resource in resources:
        for field in resource.fields:
            yield f'{resource.name}.{field.name}', field.message
        for act in resource.actions:
            for param in act.params:
                yield f'{resource.name}.{act.name}() {param.name}', param.message
            yield f'{resource.name}.{act.name}()', act.message


def _messages_of(resources: Iterable[ResourceSpec], errors: bool = True,
                 events: Iterable[EventSpec] = ()) -> tuple[MessageSpec, ...]:
    found: dict[str, MessageSpec] = {}
    for _where, message in _holders(resources, errors, events):
        if message is not None:
            for inner in message.messages():
                found.setdefault(inner.name, inner)
    return tuple(found.values())


def _sunset_problems(deprecated: object, sunset: Any) -> list[str]:
    if sunset is None:
        return []
    problems: list[str] = []
    if deprecated is None:
        problems.append("sunset is the end of a deprecated version: give "
                        "deprecated= the reason and what replaces it too")
    try:
        datetime.date.fromisoformat(sunset)
    except (TypeError, ValueError):
        problems.append(f"sunset is a date, YYYY-MM-DD, not {sunset!r}")
    return problems


def _service_identity_problems(name: object, version: object) -> list[str]:
    problems: list[str] = []
    if name is None:
        problems.append("the service has no name: "
                        "@service(name='catalog', version='v1')")
    elif not (isinstance(name, str) and _SERVICE_NAME.fullmatch(name)):
        problems.append(
            f"service name {name!r}: it becomes a URL segment and a protobuf "
            f"package, so it has to be lowercase ASCII letters, digits and "
            f"underscores, starting with a letter (catalog, order_history)")

    if version is None:
        problems.append("the service has no version: "
                        "@service(name='catalog', version='v1')")
    elif not (isinstance(version, str) and _VERSION.fullmatch(version)):
        problems.append(
            f"version {version!r}: a version is the major number alone -- v1, "
            f"v2 -- because it becomes /v1/ in a URL and catalog.v1 as a "
            f"protobuf package. A compatible change keeps the version; a "
            f"breaking one takes the next")
    return problems


def _referring_fields(resources: Sequence[ResourceSpec],
                      events: Sequence[EventSpec] = ()) -> Iterator[tuple[str, FieldSpec]]:
    """``(where, field)`` for every field that may hold a reference: the
    resources' and the events' own, and those of every message they use, at any depth."""
    for resource in resources:
        for field in resource.fields:
            yield f'{resource.name}.{field.name}', field
    for event in events:
        for field in event.fields:
            yield f'{event.name}.{field.name}', field
    for message in _messages_of(resources, events=events):
        for field in message.fields:
            yield f'{message.name}.{field.name}', field


def _reference_problems(resources: Sequence[ResourceSpec],
                        service_name: str | None = None,
                        events: Sequence[EventSpec] = ()) -> list[str]:
    """Every ``ref`` names a resource of the service, by a key of its type."""
    by_name = {resource.name: resource for resource in resources}
    problems: list[str] = []
    for where, field in _referring_fields(resources, events):
        if field.ref is not None and field.ref_service == service_name:
            problems.append(
                f"{where}: {field.ref} is in this service; "
                f"write ref={field.ref.split('.', 1)[1]!r}, so one resource is "
                f"never named two ways")
            continue
        if field.ref is None or field.ref_service is not None:
            continue    # another service's: nothing here to check it against
        target = by_name.get(field.ref)
        if target is None:
            problems.append(
                f"{where} refers to {field.ref}, which this service does not "
                f"declare. A resource of another service is named with its "
                f"service: ref='catalog.{field.ref}'")
        elif target.pk.type is not field.type:
            problems.append(
                f"{where} holds a {_TYPE_NAMES[field.type]}, and "
                f"{target.name}.{target.pk.name} is a "
                f"{_TYPE_NAMES[target.pk.type]}: a reference holds the key "
                f"of what it refers to")
    return problems


def _service_resource_problems(resources: object, service_name: str | None = None,
                               events: Any = ()) -> list[str]:
    if not (isinstance(events, tuple) and all(isinstance(e, EventSpec) for e in events)):
        return ['events must be a list of EventSpec']
    if not (isinstance(resources, tuple)
            and all(isinstance(r, ResourceSpec) for r in resources)):
        return ['resources must be a list of ResourceSpec']
    if not resources:
        return ["it declares no resources, so it has nothing to serve"]

    problems = _reference_problems(resources, service_name, events)
    problems += _message_name_problems(resources, events)
    problems += _error_name_problems(resources, events)
    problems += _event_name_problems(resources, events)
    served: dict[str, str] = {}
    for resource in resources:
        first = served.setdefault(resource.path, resource.name)
        if first.lower() != resource.name.lower():
            problems.append(f"{first} and {resource.name} are both served at "
                            f"{resource.path}/: give one of them a path= of its own")
    seen: dict[str, str] = {}
    for resource in resources:
        key = resource.name.lower()
        if key not in seen:
            seen[key] = resource.name
        elif seen[key] == resource.name:
            problems.append(f"resource {resource.name} is declared more "
                            f"than once")
        else:
            problems.append(
                f"{seen[key]} and {resource.name} differ only in case: a URL "
                f"derived from one would serve the other")
    return problems


def _message_name_problems(resources: Sequence[ResourceSpec],
                           events: Sequence[EventSpec] = ()) -> list[str]:
    """One name, one structure: two messages called the same, or a message
    called as a resource, would be one schema and one protobuf message for
    two different things."""
    problems: list[str] = []
    taken: dict[str, tuple[str, str, MessageSpec | None]] = {
        resource.name.lower(): ('resource', resource.name, None) for resource in resources}
    for where, holder in _holders(resources, events=events):
        if holder is None:
            continue
        for message in holder.messages():
            kind, name, spec = taken.setdefault(message.name.lower(),
                                                ('message', message.name, message))
            if kind == 'resource':
                problem = (f"{where}: the message {message.name} is named as the "
                           f"resource {name}; a schema and a protobuf message would "
                           f"be both. Rename the message")
            elif spec is not message:
                if spec == message:
                    continue
                problem = (f"{where}: two different messages are called "
                           f"{message.name}" if name == message.name else
                           f"{where}: the messages {name} and {message.name} differ only "
                           f"in case")
                problem += "; each name is one structure"
            else:
                continue
            if problem not in problems:
                problems.append(problem)
    return problems


def _error_name_problems(resources: Sequence[ResourceSpec],
                         events: Sequence[EventSpec] = ()) -> list[str]:
    """One code and one name, one error: a client tells errors apart by the code,
    and the OpenAPI document by the name, which a resource or a message may have."""
    taken = {resource.name.lower(): f'the resource {resource.name}' for resource in resources}
    taken.update({message.name.lower(): f'the message {message.name}'
                  for message in _messages_of(resources, events=events)})
    problems: list[str] = []
    by_code: dict[str, ErrorSpec] = {}
    by_name: dict[str, ErrorSpec] = {}
    for where, error in _error_uses(resources):
        problem = None
        other = taken.get(error.name.lower())
        first = by_code.setdefault(error.code, error)
        namesake = by_name.setdefault(error.name.lower(), error)
        if other is not None:
            problem = f"{where}: the error {error.name} is named as {other}. Rename the error"
        elif first != error or first.declaration is not error.declaration:
            problem = (f"{where}: two different errors have the code {error.code!r}, "
                       f"{first.name} and {error.name}; a client could not tell which one it "
                       f"got")
        elif namesake != error:
            problem = (f"{where}: two different errors are called {error.name}"
                       if namesake.name == error.name else
                       f"{where}: the errors {namesake.name} and {error.name} differ only in "
                       f"case")
        if problem is not None and problem not in problems:
            problems.append(problem)
    return problems


def _event_name_problems(resources: Sequence[ResourceSpec],
                         events: Sequence[EventSpec]) -> list[str]:
    """One type and one name, one event: a consumer tells them apart by the type, and the
    OpenAPI document by the name, which a resource, a message or an error may have."""
    taken = {resource.name.lower(): f'the resource {resource.name}' for resource in resources}
    taken.update({message.name.lower(): f'the message {message.name}'
                  for message in _messages_of(resources, events=events)})
    taken.update({error.name.lower(): f'the error {error.name}'
                  for _where, error in _error_uses(resources)})
    types: dict[str, str] = {}
    problems: list[str] = []
    for event in events:
        other = taken.setdefault(event.name.lower(), f'the event {event.name}')
        if other != f'the event {event.name}' or event.name in types.values():
            problems.append(f"the event {event.name} is named as {other}. Rename the event")
        if not event.type:
            problems.append(f"the event {event.name} would have a type of more than "
                            f"{MAX_EVENT_TYPE} characters. Give it a shorter one: "
                            f"class {event.name}(DomainEvent, type='...')")
        elif event.type in types:
            problems.append(f"{types[event.type]} and {event.name} have the type "
                            f"{event.type!r}: a consumer could not tell which one it got")
        types.setdefault(event.type, event.name)
    return problems


def _unsupported_type(name: str, value: object) -> str:
    if isinstance(value, FieldOptions):
        return (f"{name}: the annotation resolved to the field itself, which "
                f"happens when a field shares its name with its type "
                f"(date: date = Field()). Refer to the type some other way, "
                f"such as through its module: import datetime; "
                f"date: datetime.date")
    if isinstance(value, type) and issubclass(value, Resource):
        return (f"{name}: {value.__name__} is a resource, which has an identity of its "
                f"own; a field holds its key: {name}: int = Field(ref="
                f"{value.__name__!r}). A structure without identity is a Message")
    supported = ', '.join(_TYPE_NAMES[t] for t in SCALAR_TYPES)
    return (f"{name}: {_type_name(value)} is not a type a contract can carry. "
            f"Each field needs one JSON form, an OpenAPI type and a protobuf "
            f"type, which {supported} have, alone, as Optional[...] or as "
            f"list[...]; so do enumerations (Literal, Enum) and structures "
            f"declared as a Message subclass. A free-form dict has none")


# --- THE SYNTAX -------------------------------------------------------------


class FieldOptions:
    """The options of one attribute of a :class:`Resource`, as :func:`Field` declares them.

    Only the options: the type comes from the annotation, so that one place
    says what a field holds, and nullability is ``Optional[...]`` in that same
    annotation for the same reason::

        price: Decimal = Field(filterable=['lt', 'gt'], orderable=True)

    ``filterable=True`` allows ``exact`` and ``in``; any other lookup has to be
    named. Everything is keyword-only, so a misspelt option is a ``TypeError``
    on the line that has it rather than a capability quietly left off.

    ``write_only=True`` is the opposite of ``read_only``: a write carries it,
    and no answer ever does -- a password a create takes, hashed by its hook::

        clave: str = Field(write_only=True, min_length=12)

    ``min_items`` and ``max_items`` count the items of a list, which
    ``min_length`` and ``max_length`` do not: on a ``list[str]`` those bound
    each text. An order with no lines is refused by its contract::

        lines: list[Line] = Field(min_items=1)
    """

    __slots__ = ('pk', 'filterable', 'searchable', 'orderable', 'max_length',
                 'read_only', 'default', 'ref', 'deprecated', 'ge', 'gt', 'le',
                 'lt', 'min_length', 'pattern', 'initial', 'write_only',
                 'min_items', 'max_items')

    _DEFAULTS = {'pk': False, 'filterable': False, 'searchable': False,
                 'orderable': False, 'max_length': None, 'read_only': None,
                 'default': NO_DEFAULT, 'ref': None, 'deprecated': None,
                 'ge': None, 'gt': None, 'le': None, 'lt': None,
                 'min_length': None, 'pattern': None, 'initial': NO_DEFAULT,
                 'write_only': False, 'min_items': None, 'max_items': None}

    def __init__(self, *, pk: bool = False, filterable: bool | Sequence[str] = False,
                 searchable: bool = False, orderable: bool = False,
                 max_length: int | None = None, read_only: bool | None = None,
                 default: Any = NO_DEFAULT, ref: str | None = None,
                 deprecated: str | None = None, ge: _Bound | None = None,
                 gt: _Bound | None = None, le: _Bound | None = None,
                 lt: _Bound | None = None, min_length: int | None = None,
                 pattern: str | None = None, initial: Any = NO_DEFAULT,
                 write_only: bool = False, min_items: int | None = None,
                 max_items: int | None = None) -> None:
        # Stored as written and validated with the type, which is not known
        # until the resource that holds this field is complete.
        self.pk = pk
        self.filterable = filterable
        self.searchable = searchable
        self.orderable = orderable
        self.max_length = max_length
        self.read_only = read_only
        self.default = default
        self.ref = ref
        self.deprecated = deprecated
        self.ge, self.gt, self.le, self.lt = ge, gt, le, lt
        self.min_length = min_length
        self.pattern = pattern
        self.initial = initial
        self.write_only = write_only
        self.min_items = min_items
        self.max_items = max_items

    def _given(self) -> set[str]:
        """The options this declaration sets, away from their defaults."""
        return {option for option, default in self._DEFAULTS.items()
                if getattr(self, option) is not default and getattr(self, option) != default}

    def __repr__(self) -> str:
        options = ', '.join(f'{option}={getattr(self, option)!r}'
                            for option, default in self._DEFAULTS.items()
                            if getattr(self, option) != default)
        return f'Field({options})'


if TYPE_CHECKING:
    # What a type checker sees: a function that answers whatever the
    # annotation says, as ``dataclasses.field()`` does, so that
    # ``price: Decimal = Field(ge=0)`` is a Decimal to mypy and not a
    # FieldOptions assigned to one. At runtime ``Field`` is the class.
    def Field(*, pk: bool = False, filterable: bool | Sequence[str] = False,
              searchable: bool = False, orderable: bool = False,
              max_length: int | None = None, read_only: bool | None = None,
              default: Any = NO_DEFAULT, ref: str | None = None,
              deprecated: str | None = None, ge: _Bound | None = None,
              gt: _Bound | None = None, le: _Bound | None = None,
              lt: _Bound | None = None, min_length: int | None = None,
              pattern: str | None = None, initial: Any = NO_DEFAULT,
              write_only: bool = False, min_items: int | None = None,
              max_items: int | None = None) -> Any: ...
else:
    Field = FieldOptions


@dataclass_transform(kw_only_default=True, field_specifiers=(Field,))
class Resource:
    """A record type in a contract, and what a client may do with it.

    Declared inside the class decorated with :func:`service`::

        class Product(Resource, operations=['list', 'get', 'create']):
            id: int = Field(pk=True)
            name: str = Field(max_length=100, filterable=True)

    Every annotated attribute is a field, and ``Field(...)`` gives it options.
    ``operations`` defaults to ``['list', 'get']``: writing is opt-in.
    ``errors`` names the business errors a write may answer with,
    ``errors={'create': [AccountBlocked]}``: see :class:`DomainError`.
    ``batch=500`` lets one request write up to that many records, all of them
    or none.
    ``cache=60`` says that what a client read is good for that many seconds.

    A resource is a declaration, not a record, and it has no instances yet.
    """

    # Declared for the type checker only: a class-level annotation here would
    # reach every resource's own annotations through typing.get_type_hints.
    if TYPE_CHECKING:
        __remote_contract__: ClassVar[ResourceSpec]
        __remote_service__: ClassVar[type]

    def __init_subclass__(cls, *, operations: Sequence[str] = DEFAULT_OPERATIONS,
                          page_size: int = DEFAULT_PAGE_SIZE,
                          max_page_size: int = DEFAULT_MAX_PAGE_SIZE,
                          callers: Sequence[str] | Mapping[str, Sequence[str]] | None = None,
                          errors: Mapping[str, Sequence[type[DomainError]]] | None = None,
                          path: str | None = None, batch: int | None = None,
                          cache: int | None = None) -> None:
        super().__init_subclass__()
        cls.__remote_contract__ = _resource_from_class(
            cls, operations, page_size, max_page_size, callers, errors, path, batch,
            cache)

    # An instance of a resource is a record of it: what the generated client
    # (remote_framework.client) answers, typed by the very annotations the
    # contract was declared with. A record is whole -- every declared field,
    # as every answer of the binding carries them all -- and takes its values
    # by name, already in their Python types.

    def __new__(cls: type[_R], *args: Any, **values: Any) -> _R:
        if cls is Resource:
            raise TypeError('Resource is the base of a declaration; declare a '
                            'subclass and build records of that')
        return super().__new__(cls)

    def __init__(self, *args: Any, **values: Any) -> None:
        if args:
            raise TypeError(f'{type(self).__name__} takes its fields by name')
        names = [field.name for field in contract_of(type(self)).fields]
        unknown = sorted(set(values) - set(names))
        missing = [name for name in names if name not in values]
        if unknown or missing:
            raise TypeError(
                f"a {type(self).__name__} record has exactly the fields "
                f"{', '.join(names)}"
                + (f"; unknown: {', '.join(unknown)}" if unknown else '')
                + (f"; missing: {', '.join(missing)}" if missing else ''))
        for name in names:
            object.__setattr__(self, name, values[name])

    def as_dict(self) -> dict[str, Any]:
        """The record's values, by field name."""
        return {field.name: getattr(self, field.name)
                for field in contract_of(type(self)).fields}

    def __eq__(self, other: object) -> bool:
        return type(other) is type(self) and other.as_dict() == self.as_dict()

    __hash__ = None   # type: ignore[assignment]  # mutable, like a model instance

    def __repr__(self) -> str:
        # The key only: a record can hold anything, and reprs end up in logs.
        pk = contract_of(type(self)).pk.name
        return f'<{type(self).__name__} {pk}={getattr(self, pk, None)!r}>'


@dataclass_transform(kw_only_default=True, field_specifiers=(Field,))
class Message:
    """A structure without identity, declared once and used by name::

        class Line(Message):
            product: int = Field(ref='catalog.Product')
            quantity: int = Field(ge=1)

        class Order(Resource, operations=['list', 'get', 'create']):
            id: int = Field(pk=True)
            lines: list[Line]

    Declared at module level, not inside the service: a class body does not
    see the names of the class around it. A field, an action parameter and an
    action's answer can hold one, ``Optional[...]`` or ``list[...]``. Its
    fields take every option a resource field does except the ones that need
    an identity or a column: ``pk``, ``read_only``, ``initial``, filters.

    An instance is a value of it: what the generated client answers, and what
    it may send. Fields with a default may be left out.
    """

    #: How the JSON encoder (``remote_framework.codec``) knows one without
    #: importing the contract.
    __remote_message__ = True

    if TYPE_CHECKING:
        __remote_contract__: ClassVar[MessageSpec]

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        cls.__remote_contract__ = _message_from_class(cls)
        _MESSAGE_CLASSES.setdefault(cls.__remote_contract__, cls)

    def __new__(cls: type[_M], *args: Any, **values: Any) -> _M:
        if cls is Message:
            raise TypeError('Message is the base of a declaration; declare a '
                            'subclass and build values of that')
        return super().__new__(cls)

    def __init__(self, *args: Any, **values: Any) -> None:
        if args:
            raise TypeError(f'{type(self).__name__} takes its fields by name')
        fields = contract_of(type(self)).fields
        names = [field.name for field in fields]
        unknown = sorted(set(values) - set(names))
        missing = [f.name for f in fields
                   if f.name not in values and not f.has_default and not f.nullable]
        if unknown or missing:
            raise TypeError(
                f"a {type(self).__name__} has the fields {', '.join(names)}"
                + (f"; unknown: {', '.join(unknown)}" if unknown else '')
                + (f"; missing: {', '.join(missing)}" if missing else ''))
        for field in fields:
            value = values.get(field.name, field.default if field.has_default else None)
            # A list default is a tuple in the spec; a value gets its own list.
            object.__setattr__(self, field.name,
                               list(value) if field.many and isinstance(value, tuple)
                               else value)

    def as_dict(self) -> dict[str, Any]:
        """Its values by field name; a message inside, as a dict too."""
        return {field.name: _plain(getattr(self, field.name))
                for field in contract_of(type(self)).fields}

    def __eq__(self, other: object) -> bool:
        return type(other) is type(self) and other.as_dict() == self.as_dict()

    __hash__ = None   # type: ignore[assignment]  # mutable, like a record

    def __repr__(self) -> str:
        # The name only: a value can hold anything, and reprs end up in logs.
        return f'<{type(self).__name__}>'


#: The class declared for each message, so that the client answers with
#: instances of it. Keyed by the spec: two declarations saying the same are
#: interchangeable, and the first one is used.
_MESSAGE_CLASSES: dict[MessageSpec, type[Message]] = {}


def message_class(spec: MessageSpec) -> type[Message] | None:
    """The :class:`Message` subclass declared for ``spec``, or ``None`` (a
    message read from an OpenAPI document has no class)."""
    return _MESSAGE_CLASSES.get(spec)


def _plain(value: Any) -> Any:
    if isinstance(value, Message):
        return value.as_dict()
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


def _is_message_class(value: object) -> bool:
    return (isinstance(value, type) and issubclass(value, Message) and value is not Message
            and isinstance(value.__dict__.get('__remote_contract__'), MessageSpec))


def _message_from_class(cls: type[Message]) -> MessageSpec:
    fields, problems = _structure_fields(cls, Message, 'message')
    if problems:
        raise ContractError(cls.__qualname__, problems)
    try:
        return MessageSpec(name=cls.__name__, fields=tuple(fields))
    except ContractError as error:
        raise ContractError(cls.__qualname__, list(error.problems))


def _structure_fields(cls: type, base: type, what: str) -> tuple[list[FieldSpec], list[str]]:
    """``(fields, problems)`` of a class that declares fields and no identity:
    a message, or an error."""
    article = 'an' if what[0] in 'aeiou' else 'a'
    problems: list[str] = []
    if cls.__bases__ != (base,):
        bases = ', '.join(parent.__qualname__ for parent in cls.__bases__)
        problems.append(f"it inherits from {bases}; {article} {what} derives from "
                        f"{base.__name__} alone, and declares its fields in full")
    annotations = _own_annotations(cls)
    for attr, value in cls.__dict__.items():
        if attr.startswith('_') or attr in annotations:
            continue
        if getattr(value, '__remote_action__', None) is not None:
            problems.append(f"{attr}: an action acts on a record; {article} {what} has none")
        elif isinstance(value, _METHOD_TYPES):
            continue
        else:
            problem = _stray_attribute_problem(attr, value)
            if problem:
                problems.append(problem.replace('A resource', f'{article.capitalize()} {what}')
                                .replace('a resource', f'{article} {what}'))
    fields: list[FieldSpec] = []
    for name, annotation in annotations.items():
        declared = cls.__dict__.get(name, _UNSET)
        if declared is _UNSET:
            declared = Field()
        elif not isinstance(declared, FieldOptions):
            problems.append(f"{name} has a plain value ({type(declared).__name__}). A "
                            f"default goes in Field(default=...)")
            continue
        spec, field_problems = _field_from_declaration(cls, name, annotation, declared)
        problems += field_problems
        if spec is not None:
            fields.append(spec)
    return fields, problems


# --- BUSINESS ERRORS --------------------------------------------------------


def _positional(*, default: str, kw_only: bool) -> Any:
    """Read by type checkers alone: the message is the one positional argument."""
    return default


@dataclass_transform(kw_only_default=True, field_specifiers=(Field, _positional))
class _DeclaredError:
    """What gives a type checker the constructor of every :class:`DomainError`."""


class DomainError(_DeclaredError, RemoteAPIError):
    """A business rule said no, as a class both sides share::

        class OutOfStock(DomainError, status=409):
            '''There are not enough units left.'''
            available: int = Field(ge=0)

        class Product(Resource, operations=['list', 'get']):
            id: int = Field(pk=True)

            @action(errors=[OutOfStock])
            def reserve(self, quantity: int) -> 'Product': ...

    The service raises it, ``raise OutOfStock('only 3 left', available=3)``, and
    the caller catches that same class, with its values in their types::

        try:
            catalog.Product.reserve(7, quantity=5)
        except OutOfStock as error:
            offer(error.available)

    Declared at module level, like a :class:`Message`, and listed by each
    operation that may answer it: an action's ``errors=``, or the resource's
    ``errors={'create': [...]}`` for what a hook raises. ``code`` is what
    travels, ``out_of_stock`` for this one unless ``code=`` says otherwise;
    renaming the class changes it, so a class renamed once clients depend on
    it keeps its old ``code=``. ``status`` is one of :data:`ERROR_STATUSES`.
    Without a message, the first line of the docstring is it.

    It is a :class:`~remote_framework.RemoteAPIError`, so code that catches
    those still catches it. ``status_code`` is ``None`` on one raised here, and
    the answer's status on one another service sent.
    """

    if TYPE_CHECKING:
        __remote_contract__: ClassVar[ErrorSpec]
        message: str = _positional(default='', kw_only=False)

    def __init_subclass__(cls, *, status: int = 409, code: str | None = None,
                          _spec: ErrorSpec | None = None, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        cls.__remote_contract__ = (_error_from_class(cls, status, code) if _spec is None
                                   else _spec)

    def __new__(cls: type[_E], *args: Any, **values: Any) -> _E:
        if cls is DomainError:
            raise TypeError('DomainError is the base of a declaration; declare a subclass '
                            'and raise that')
        return super().__new__(cls)

    def __init__(self, message: str = '', **values: Any) -> None:
        spec = type(self).__remote_contract__
        names = [field.name for field in spec.fields]
        unknown = sorted(set(values) - set(names))
        missing = [f.name for f in spec.fields
                   if f.name not in values and not f.has_default and not f.nullable]
        if unknown or missing:
            raise TypeError(
                f"{type(self).__name__} takes a message and "
                + (f"the fields {', '.join(names)}" if names else 'no fields')
                + (f"; unknown: {', '.join(unknown)}" if unknown else '')
                + (f"; missing: {', '.join(missing)}" if missing else ''))
        for field in spec.fields:
            value = values.get(field.name, field.default if field.has_default else None)
            setattr(self, field.name, list(value) if field.many and isinstance(value, tuple)
                    else value)
        super().__init__(message or _default_message(spec))
        self.code = spec.code

    def as_dict(self) -> dict[str, Any]:
        """The values that go with it, by field name; a message inside, as a dict too."""
        return {field.name: _plain(getattr(self, field.name))
                for field in type(self).__remote_contract__.fields}

    def __reduce__(self) -> tuple[Any, ...]:
        # An exception rebuilds itself from its args, which hold the message alone.
        # A class read from a document is in no module: its contract travels instead.
        spec = type(self).__remote_contract__
        return _rebuilt_error, (type(self) if spec.declaration is not None else spec,
                                self.message, {field.name: getattr(self, field.name)
                                               for field in spec.fields}), dict(self.__dict__)


def _rebuilt_error(kind: type[DomainError] | ErrorSpec, message: str,
                   values: dict[str, Any]) -> DomainError:
    return (error_class(kind) if isinstance(kind, ErrorSpec) else kind)(message, **values)


#: What an error already is, so that no field of one can hide it.
_ERROR_ATTRIBUTES = frozenset(dir(DomainError)) | {
    'args', 'code', 'data', 'detail', 'message', 'response_data', 'status', 'status_code'}


def _default_message(spec: ErrorSpec) -> str:
    first = spec.description.strip().split('\n', 1)[0].strip()
    return first or spec.code.replace('_', ' ')


def _is_error_class(value: object) -> bool:
    return (isinstance(value, type) and issubclass(value, DomainError)
            and value is not DomainError)


def _error_from_class(cls: type[DomainError], status: int, code: str | None) -> ErrorSpec:
    fields, problems = _structure_fields(cls, DomainError, 'error')
    if problems:
        raise ContractError(cls.__qualname__, problems)
    if code is None:
        # OutOfStock -> out_of_stock, VATNumberMissing -> vat_number_missing
        code = re.sub(r'(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])', '_',
                      cls.__name__).lower()
    try:
        return ErrorSpec(name=cls.__name__, code=code, status=status, fields=tuple(fields),
                         description=inspect.cleandoc(cls.__dict__.get('__doc__') or ''),
                         declaration=cls)
    except ContractError as error:
        raise ContractError(cls.__qualname__, list(error.problems))


_ERROR_CLASSES: dict[ErrorSpec, type[DomainError]] = {}


def error_class(spec: ErrorSpec) -> type[DomainError]:
    """The :class:`DomainError` an error is raised as: its declaration, or, for one
    read from an OpenAPI document, a class with its name and fields."""
    if spec.declaration is not None:
        return cast('type[DomainError]', spec.declaration)
    if spec not in _ERROR_CLASSES:
        _ERROR_CLASSES[spec] = types.new_class(
            spec.name, (DomainError,), {'_spec': spec},
            lambda body: body.update(__module__=__name__))
    return _ERROR_CLASSES[spec]


# --- EVENTS -----------------------------------------------------------------


@dataclass_transform(kw_only_default=True, field_specifiers=(Field,))
class DomainEvent:
    """Something that happened in a service, as a class both sides share::

        @service(name='orders', version='v1')
        class Orders:
            class Order(Resource, operations=['list', 'get', 'create']):
                id: int = Field(pk=True)
                total: Decimal

            class OrderPlaced(DomainEvent):
                '''An order was accepted.'''
                order: int = Field(ref='Order')
                total: Decimal

    Declared inside the service, as a resource is. The service writes it with the
    record, in the outbox it has, and a consumer reads it back with the same class::

        outbox.add(lambda order: Orders.OrderPlaced(order=order['id'], total=order['total']))

        placed = Event.from_json(raw).read(Orders)

    See :mod:`remote_framework.outbox`. ``type`` is what travels and what a consumer
    looks for, ``orders.v1.OrderPlaced`` for this one unless ``type=`` says otherwise.
    ``deprecated`` says why it is going and what to read instead.

    Fields take the options of a :class:`Message`'s. A default is what sending it may
    leave out, and what an event written before the field existed is read with.
    """

    if TYPE_CHECKING:
        __remote_contract__: ClassVar[EventSpec]
        __remote_service__: ClassVar[type]

    def __init_subclass__(cls, *, type: str = '', deprecated: str | None = None,
                          _spec: EventSpec | None = None, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        cls.__remote_contract__ = (_event_from_class(cls, type, deprecated) if _spec is None
                                   else _spec)

    def __new__(cls: type[_V], *args: Any, **values: Any) -> _V:
        if cls is DomainEvent:
            raise TypeError('DomainEvent is the base of a declaration; declare a subclass '
                            'and send that')
        return super().__new__(cls)

    def __init__(self, *args: Any, **values: Any) -> None:
        if args:
            raise TypeError(f'{type(self).__name__} takes its fields by name')
        fields = type(self).__remote_contract__.fields
        names = [field.name for field in fields]
        unknown = sorted(set(values) - set(names))
        missing = [f.name for f in fields
                   if f.name not in values and not f.has_default and not f.nullable]
        if unknown or missing:
            raise TypeError(
                f"{type(self).__name__} has "
                + (f"the fields {', '.join(names)}" if names else 'no fields')
                + (f"; unknown: {', '.join(unknown)}" if unknown else '')
                + (f"; missing: {', '.join(missing)}" if missing else ''))
        for field in fields:
            value = values.get(field.name, field.default if field.has_default else None)
            object.__setattr__(self, field.name,
                               list(value) if field.many and isinstance(value, tuple)
                               else value)

    def as_dict(self) -> dict[str, Any]:
        """What it says, by field name; a message inside, as a dict too."""
        return {field.name: _plain(getattr(self, field.name))
                for field in type(self).__remote_contract__.fields}

    def __eq__(self, other: object) -> bool:
        return type(other) is type(self) and other.as_dict() == self.as_dict()

    __hash__ = None   # type: ignore[assignment]  # mutable, like a record

    def __repr__(self) -> str:
        # The name only: an event can hold anything, and reprs end up in logs.
        return f'<{type(self).__name__}>'


#: What an event already is, so that no field of one can hide it.
_EVENT_ATTRIBUTES = frozenset(dir(DomainEvent))


def _is_event_class(value: object) -> bool:
    return isinstance(value, type) and issubclass(value, DomainEvent) and value is not DomainEvent


def _event_from_class(cls: type[DomainEvent], type: str, deprecated: str | None) -> EventSpec:
    fields, problems = _structure_fields(cls, DomainEvent, 'event')
    if problems:
        raise ContractError(cls.__qualname__, problems)
    try:
        return EventSpec(name=cls.__name__, type=type, fields=tuple(fields),
                         deprecated=deprecated,
                         description=inspect.cleandoc(cls.__dict__.get('__doc__') or ''),
                         declaration=cls)
    except ContractError as error:
        raise ContractError(cls.__qualname__, list(error.problems))


_EVENT_CLASSES: dict[EventSpec, type[DomainEvent]] = {}


def event_class(spec: EventSpec) -> type[DomainEvent]:
    """The :class:`DomainEvent` an event is read as: its declaration, or, for one read
    from an OpenAPI document, a class with its name and fields."""
    if spec.declaration is not None:
        return cast('type[DomainEvent]', spec.declaration)
    if spec not in _EVENT_CLASSES:
        _EVENT_CLASSES[spec] = types.new_class(
            spec.name, (DomainEvent,), {'_spec': spec},
            lambda body: body.update(__module__=__name__))
    return _EVENT_CLASSES[spec]


def _own_annotations(cls: type) -> dict[str, Any]:
    # From the class itself, not a base class's: inspect.get_annotations
    # reads only what the class declares, and on 3.14 evaluates them lazily.
    return dict(inspect.get_annotations(cls))


def _resolve(cls: type, name: str, annotation: object) -> Any:
    """Evaluate one annotation the way ``typing.get_type_hints`` would.

    One at a time, through a class holding nothing else, so that one
    annotation that cannot be evaluated is reported against its own field
    rather than hiding every other problem in the class. The probe shares the
    resource's module, which is where the names in the annotation live.
    """
    probe = type(cls.__name__, (), {'__annotations__': {name: annotation},
                                    '__module__': cls.__module__})
    return typing.get_type_hints(probe, include_extras=True)[name]


def _enumeration(name: str, annotation: Any) -> tuple[Any, tuple[Any, ...], str | None]:
    """``(type, choices, problem)`` for ``Literal[...]`` or an ``Enum``;
    ``(annotation, (), None)`` for anything else.

    An ``Enum`` is reduced to its values: the contract carries what travels on
    the wire, and a document read back has no class to rebuild.
    """
    if typing.get_origin(annotation) is typing.Literal:
        values = typing.get_args(annotation)
    elif isinstance(annotation, type) and issubclass(annotation, enum.Enum):
        values = tuple(member.value for member in annotation)
    else:
        return annotation, (), None
    kinds = {type(value) for value in values}
    if kinds == {str}:
        return str, values, None
    if kinds == {int}:
        return int, values, None
    return None, (), (f"{name}: an enumeration holds only text or only "
                      f"integers, not {', '.join(sorted(k.__name__ for k in kinds))}")


def _split_optional(annotation: Any) -> tuple[Any, bool]:
    """Return ``(type, nullable)``; ``type`` is ``None`` for any other union."""
    if typing.get_origin(annotation) not in _UNION_TYPES:
        return annotation, False
    members = typing.get_args(annotation)
    others = [member for member in members if member is not type(None)]
    if len(members) == 2 and len(others) == 1:
        return others[0], True
    return None, False


def _annotated(name: str, annotation: Any, declared: FieldOptions) -> tuple[Any, FieldOptions, str | None]:
    """``(type, declaration, problem)`` once ``Annotated[T, Field(...)]`` is unwrapped.

    The two declarations are merged when they set different options. One
    option set in both would leave a reader to guess which one the contract
    took, so that is refused.
    """
    if typing.get_origin(annotation) is not typing.Annotated:
        return annotation, declared, None
    inner, *extras = typing.get_args(annotation)
    fields = [extra for extra in extras if isinstance(extra, FieldOptions)]
    if len(fields) != 1 or len(extras) != 1:
        # Other metadata -- annotated_types.Ge(1), a pydantic Field -- would
        # be read by nothing here, and a bound the reader sees in it would
        # not be enforced. Better refused than silently decorative.
        return inner, declared, (
            f"{name}: Annotated carries one Field(...) and nothing else here: "
            f"other metadata would be ignored, and a constraint written in it "
            f"would not be enforced. Write Annotated[{_type_name(inner)}, Field(ge=1)]")
    written = fields[0]
    both = sorted(written._given() & declared._given())
    if both:
        return inner, declared, (f"{name}: {', '.join(both)} set both in Annotated[...] "
                                 f"and after the '=': say it once")
    merged = Field()
    for option in FieldOptions._DEFAULTS:
        source = written if option in written._given() else declared
        setattr(merged, option, getattr(source, option))
    return inner, merged, None


def _field_from_declaration(cls: type, name: str, annotation: object,
                            declared: FieldOptions) -> tuple[FieldSpec | None, list[str]]:
    """Return ``(FieldSpec or None, problems)`` for one annotated attribute."""
    problem: str | None
    try:
        resolved = _resolve(cls, name, annotation)
    except Exception as error:
        problem = (f"{name}: its annotation {annotation!r} could not be "
                   f"evaluated ({type(error).__name__}: {error})")
        # Without a type nothing else about the field can be checked, but its
        # name can.
        return None, _field_name_problems(name) + [problem]

    # Annotated[int, Field(ge=1)] -- outside Optional or inside it -- is the
    # form a parameter needs, whose default slot holds the default itself.
    resolved, declared, problem = _annotated(name, resolved, declared)
    field_type, nullable = _split_optional(resolved)
    if field_type is not None and problem is None:
        field_type, declared, problem = _annotated(name, field_type, declared)
    if problem:
        return None, _field_name_problems(name) + [problem]
    if field_type is None:
        return None, _field_name_problems(name) + [
            f"{name}: {_type_name(resolved)} has no single wire form. The "
            f"only union a contract takes is Optional[X]"]

    problems: list[str] = []
    many = typing.get_origin(field_type) is list
    if many:
        arguments = typing.get_args(field_type)
        if len(arguments) != 1:
            return None, _field_name_problems(name) + [
                f"{name}: a list says what it holds: list[int], list[str]"]
        field_type = arguments[0]
    if _is_message_class(field_type):
        field_type = field_type.__remote_contract__
    field_type, choices, problem = _enumeration(name, field_type)
    if problem:
        return None, _field_name_problems(name) + [problem]

    filterable = declared.filterable
    lookups: tuple[str, ...]
    if filterable is True:
        lookups = EQUALITY_LOOKUPS
    elif filterable is False:
        lookups = ()
    elif _is_collection(filterable):
        lookups = tuple(filterable)
    else:
        problem = (f"{name}: filterable takes True, False or a list of lookups "
                   f"such as ['lt', 'gt'], not {filterable!r}")
        if isinstance(filterable, str):
            problem += f". Did you mean [{filterable!r}]?"
        problems.append(problem)
        # Checked as not filterable, so the field's other problems are still
        # reported alongside this one.
        lookups = ()

    try:
        spec = FieldSpec(name=name, type=field_type, nullable=nullable,
                         pk=declared.pk, lookups=lookups,
                         searchable=declared.searchable,
                         orderable=declared.orderable,
                         max_length=declared.max_length,
                         read_only=declared.read_only,
                         default=declared.default, choices=choices, many=many,
                         ref=declared.ref, deprecated=declared.deprecated,
                         ge=declared.ge, gt=declared.gt, le=declared.le,
                         lt=declared.lt, min_length=declared.min_length,
                         pattern=declared.pattern, initial=declared.initial,
                         write_only=declared.write_only,
                         min_items=declared.min_items,
                         max_items=declared.max_items)
    except ContractError as error:
        return None, cast('list[str]', list(error.problems)) + problems
    if problems:
        return None, problems
    return spec, []


def _stray_attribute_problem(attr: str, value: object) -> str | None:
    """Why a non-field attribute has no place in a resource, or ``None``.

    Values are never echoed: a constant that does not belong in a contract
    may well be a key that does not belong in an error message either.
    """
    if isinstance(value, _METHOD_TYPES):
        return None   # methods, and actions among them, belong in a resource
    if isinstance(value, FieldOptions):
        return (f"{attr} = Field(...) has no annotation, so it has no type. "
                f"Write {attr}: <type> = Field(...)")
    if attr == 'operations':
        return ("operations is set in the class body, where it would be a "
                "field. It goes in the class header: "
                "class X(Resource, operations=['list', 'get'])")
    if isinstance(value, type):
        return (f"{attr}: a resource takes no nested classes. A Django-style "
                f"`class Meta` means nothing here, and would be ignored; "
                f"operations go in the class header, "
                f"class X(Resource, operations=[...])")
    return (f"{attr} = <{type(value).__name__}> has no annotation. A resource "
            f"holds fields and methods only: annotate it if it is a field, or "
            f"move it out of the class")


def _resource_from_class(cls: type[Resource], operations: Sequence[str],
                         page_size: int = DEFAULT_PAGE_SIZE,
                         max_page_size: int = DEFAULT_MAX_PAGE_SIZE,
                         callers: Any = None, errors: Any = None,
                         path: str | None = None, batch: int | None = None,
                         cache: int | None = None) -> ResourceSpec:
    problems: list[str] = []
    if cls.__bases__ != (Resource,):
        bases = ', '.join(base.__qualname__ for base in cls.__bases__)
        problems.append(
            f"it inherits from {bases}; a resource derives from Resource alone. "
            f"Inherited fields would tie one contract to another class, so "
            f"declare each resource's fields in full")
    problems += _resource_name_problems(cls.__name__)

    annotations = _own_annotations(cls)
    for attr, value in cls.__dict__.items():
        # Underscored attributes are Python's or the author's private ones.
        if attr.startswith('_') or attr in annotations:
            continue
        problem = _stray_attribute_problem(attr, value)
        if problem:
            problems.append(problem)

    fields: list[FieldSpec] = []
    declared_pks = 0
    for name, annotation in annotations.items():
        declared = cls.__dict__.get(name, _UNSET)
        if declared is _UNSET:
            declared = Field()
        elif not isinstance(declared, FieldOptions):
            problems.append(
                f"{name} has a plain value ({type(declared).__name__}). A "
                f"default goes in Field(default=...), so that a contract "
                f"never takes a stray class attribute for one: write "
                f"{name}: <type> = Field(default=...)")
            continue

        # Counted from the declaration, not from the specs that were built:
        # a primary key with a bad option is still the primary key, and
        # reporting it as missing as well would send the reader looking for
        # the wrong problem.
        declared_pks += declared.pk is True
        spec, field_problems = _field_from_declaration(
            cls, name, annotation, declared)
        problems += field_problems
        if spec is not None:
            fields.append(spec)

    canonical_operations, operation_problems = _operations(operations)
    problems += operation_problems
    problems += _pk_count_problems(declared_pks)
    if not operation_problems:
        problems += _unlisted_capability_problems(fields, canonical_operations)
        problems += _unwritten_default_problems(fields, canonical_operations)
        problems += _page_problems(page_size, max_page_size, canonical_operations)
        problems += _batch_problems(batch, canonical_operations)
        problems += _cache_problems(cache, canonical_operations)

    if problems:
        raise ContractError(cls.__qualname__, problems)
    actions, action_problems = _actions_from_class(cls)
    if action_problems:
        raise ContractError(cls.__qualname__, action_problems)
    callers, actions, caller_problems = _declared_callers(callers, canonical_operations,
                                                          actions)
    if caller_problems:
        raise ContractError(cls.__qualname__, caller_problems)
    try:
        return ResourceSpec(name=cls.__name__, fields=tuple(fields),
                            operations=canonical_operations, page_size=page_size,
                            max_page_size=max_page_size, actions=actions,
                            callers=callers, errors=errors,
                            path=default_path(cls.__name__) if path is None else path,
                            batch=batch, cache=cache)
    except ContractError as error:
        raise ContractError(cls.__qualname__, list(error.problems))


def _declared_callers(callers: Any, operations: Sequence[str], actions: tuple[ActionSpec, ...],
                      ) -> tuple[Any, tuple[ActionSpec, ...], list[str]]:
    """``(resource callers, actions, problems)`` as a resource class declares them.

    Stricter than :class:`ResourceSpec`, which also reads documents written
    elsewhere: a mapping has to name every operation, and its ``'actions'``
    key -- or each action's own ``callers=`` -- every action. An operation
    left out of a restriction would be open, and nothing would say so.
    """
    if callers is None:
        return None, actions, []
    if isinstance(callers, dict):
        default = callers.get('actions')
        declared = {key: value for key, value in callers.items() if key != 'actions'}
        problems = [f"callers names who may call some operations, not {name}: name it "
                    f"too, so that nothing is open by omission"
                    for name in operations if name not in declared]
        unnamed = [a.name for a in actions if a.callers is None]
        if unnamed and default is None:
            problems += [f"callers names who may call each operation, not the action "
                         f"{name}: give it @action(callers=[...]), or callers= an "
                         f"'actions' key" for name in unnamed]
    else:
        declared, default, problems = callers, callers, []
    if default is not None:
        problems += _names_problems('actions', default)
    if problems:
        return None, actions, problems
    actions = tuple(dataclasses.replace(a, callers=default) if a.callers is None else a
                    for a in actions)
    return declared, actions, []


def _actions_from_class(cls: type[Resource]) -> tuple[tuple[ActionSpec, ...], list[str]]:
    """``(actions, problems)``: every ``@action`` method of the resource."""
    actions: list[ActionSpec] = []
    problems: list[str] = []
    for attr, value in cls.__dict__.items():
        marked = getattr(value, '__remote_action__', None)
        if marked is None:
            continue
        signature = inspect.signature(value)
        parameters = list(signature.parameters.values())[1:]     # self
        params: list[FieldSpec] = []
        for parameter in parameters:
            if parameter.kind not in (parameter.POSITIONAL_OR_KEYWORD,
                                      parameter.KEYWORD_ONLY):
                problems.append(f'{attr}: *args and **kwargs have no wire form')
                continue
            if parameter.annotation is parameter.empty:
                problems.append(f'{attr}: {parameter.name} has no annotation, '
                                f'so it has no type')
                continue
            # `quantity: int = Field(ge=1, default=1)` declares as a field
            # does; `quantity: Annotated[int, Field(ge=1)] = 1` as a function does.
            if isinstance(parameter.default, FieldOptions):
                declared = parameter.default
            else:
                declared = (Field() if parameter.default is parameter.empty
                            else Field(default=parameter.default))
            probe = type(cls.__name__, (), {'__module__': cls.__module__})
            spec, field_problems = _field_from_declaration(
                probe, parameter.name, parameter.annotation, declared)
            problems += [f'{attr}: {p}' for p in field_problems]
            if spec is not None:
                params.append(spec)
        returns = _action_returns(cls, attr, value, signature)
        if returns is None:
            problems.append(f'{attr}: an action returns the resource ({cls.__name__}), '
                            f'a Message, or None')
            continue
        try:
            actions.append(ActionSpec(name=attr, params=tuple(params), returns=returns,
                                      idempotent=marked['idempotent'],
                                      callers=marked.get('callers'),
                                      on=marked.get('on', 'record'),
                                      errors=marked.get('errors', ()),
                                      batch=marked.get('batch')))
        except ContractError as error:
            problems += [f'{attr}: {p}' for p in error.problems]
    return tuple(actions), problems


def _action_returns(cls: type[Resource], attr: str, function: object,
                    signature: inspect.Signature) -> str | MessageSpec | None:
    annotation = signature.return_annotation
    if annotation in (signature.empty, None, 'None', type(None)):
        return 'nothing'
    # The resource by its own name, by the name a type checker can resolve
    # from the module ('Catalog.Product': a resource is declared inside its
    # service), or as typing's Self.
    qualified = cls.__qualname__.rsplit('<locals>.', 1)[-1]
    if annotation is cls or annotation in (cls.__name__, qualified, 'Self') \
            or getattr(annotation, '_name', None) == 'Self':
        return 'record'
    if isinstance(annotation, str):
        # A forward reference to a message: looked up where the resource is
        # declared, as typing would.
        annotation = vars(sys.modules.get(cls.__module__, types)).get(annotation)
    if _is_message_class(annotation):
        return annotation.__remote_contract__
    return None


def service(_cls: object = None, *, name: str | None = None, version: str | None = None,
            deprecated: str | None = None, sunset: str | None = None) -> Callable[[_T], _T]:
    """Declare a service: a name, a major version, the resources it serves and the
    events it sends.

    ::

        @service(name='catalog', version='v1')
        class Catalog:
            class Product(Resource):
                ...

    Returns the class unchanged, so ``Catalog.Product`` is still there; the
    contract is what :func:`contract_of` returns. The class holds resources and
    events (:class:`DomainEvent`) and nothing else, and each belongs to one service only.
    """
    if _cls is not None:
        raise TypeError(
            "@service takes its name and version as keywords: "
            "@service(name='catalog', version='v1')")

    def decorate(cls: _T) -> _T:
        _declare_service(cls, name, version, deprecated, sunset)
        return cls

    return decorate


def _declare_service(cls: Any, name: Any, version: Any, deprecated: Any = None,
                     sunset: Any = None) -> None:
    if not isinstance(cls, type):
        raise TypeError(f"@service decorates a class, not a "
                        f"{type(cls).__name__}")
    if issubclass(cls, Resource):
        raise ContractError(f'@service {cls.__qualname__}', [
            "a resource cannot also be a service: put the resource inside "
            "the class the decorator is on"])

    problems: list[str] = []
    if '__remote_contract__' in cls.__dict__:
        problems.append("it is already a service; decorate it once")
    if cls.__bases__ != (object,):
        bases = ', '.join(base.__qualname__ for base in cls.__bases__)
        problems.append(
            f"it inherits from {bases}. A service would silently leave out "
            f"every resource it inherited, so it declares its own in full; a "
            f"new version is a new declaration")

    resources: list[ResourceSpec] = []
    classes: list[type[Resource]] = []
    events: list[type[DomainEvent]] = []
    refused = 0
    for attr, value in cls.__dict__.items():
        if attr.startswith('_'):
            continue
        if _is_event_class(value):
            owner = value.__dict__.get('__remote_service__')
            if attr != value.__name__:
                problems.append(
                    f"{attr} holds the event {value.__name__}, and its name is part of what "
                    f"consumers look for. Call the attribute {value.__name__}")
            elif owner is not None and owner is not cls:
                problems.append(
                    f"{attr} already belongs to {owner.__qualname__}. An event is sent by "
                    f"one service; declare it again in this one")
            else:
                events.append(value)
            continue
        if not (isinstance(value, type) and issubclass(value, Resource)
                and value is not Resource):
            kind = ('a method' if isinstance(value, _METHOD_TYPES)
                    else f'<{type(value).__name__}>')
            problems.append(
                f"{attr} is not a resource ({kind}). A service holds "
                f"resources and events, and nothing else, for now: move it out "
                f"of the class")
            continue
        owner = value.__dict__.get('__remote_service__')
        if attr != value.__name__:
            refused += 1
            problems.append(
                f"{attr} holds the resource {value.__name__}. A resource is "
                f"served under its own name, so an alias would rename it on "
                f"the wire without saying so. Call the attribute "
                f"{value.__name__}")
        elif owner is not None and owner is not cls:
            refused += 1
            problems.append(
                f"{attr} already belongs to {owner.__qualname__}. A resource "
                f"is served by one service; declare it again in this one")
        else:
            resources.append(value.__dict__['__remote_contract__'])
            classes.append(value)

    problems += _service_identity_problems(name, version)
    problems += _deprecation_problems('the service', deprecated)
    problems += _sunset_problems(deprecated, sunset)
    # A service whose every resource was refused above is not also a service
    # "with no resources": that would send the reader after a second problem
    # that is only the first one again.
    specs = _typed_events(name, version, [event.__remote_contract__ for event in events])
    if resources or not refused:
        problems += _service_resource_problems(tuple(resources), name, specs)

    if problems:
        raise ContractError(f'@service {cls.__qualname__}', problems)

    spec = ServiceSpec(name=name, version=version, resources=tuple(resources),
                       deprecated=deprecated, sunset=sunset, events=specs)
    # Nothing is bound until everything has passed: a declaration that failed
    # must not leave its resources claimed by a service that does not exist.
    for resource_class in classes:
        resource_class.__remote_service__ = cls
    for event in events:
        # With its type, which it has from the service.
        event.__remote_contract__ = spec.event(event.__name__)
        event.__remote_service__ = cls
    # Any plain class can be a service, so nothing declares the attribute.
    cls.__remote_contract__ = spec  # type: ignore[attr-defined]


@overload
def contract_of(declaration: type[Resource]) -> ResourceSpec: ...
@overload
def contract_of(declaration: type[Message]) -> MessageSpec: ...
@overload
def contract_of(declaration: type[DomainEvent]) -> EventSpec: ...
@overload
def contract_of(declaration: object) -> Any: ...
def contract_of(declaration: object) -> ServiceSpec | ResourceSpec | MessageSpec | EventSpec:
    """The contract a declaration produced.

    A :class:`ServiceSpec` for a class decorated with :func:`service`, and a
    :class:`ResourceSpec` for a :class:`Resource`. Read from the class itself:
    subclassing a service does not make the subclass one.
    """
    spec = None
    if isinstance(declaration, type):
        spec = declaration.__dict__.get('__remote_contract__')
    if spec is None:
        raise TypeError(
            f"{declaration!r} is not a contract. Decorate the class with "
            f"@service(name=..., version=...), or pass a Resource")
    return spec
