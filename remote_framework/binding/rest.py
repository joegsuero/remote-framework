"""The REST binding: where an operation goes and how its query travels.

Pure functions, so they can be tested on their own and, later, in the other
direction too -- a server reading a query string back into the same query.
The filter encoding is in :mod:`remote_framework.querystring`, which this
module uses rather than moves, since the exporter, the server and the client import it.

Nothing here validates a destination. That is the transport's caller's job
(``HttpBackend``), and it has to happen on the URL that is actually sent.
"""

from __future__ import annotations

import base64
import datetime
import decimal
import json
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urljoin

from ..contract import _TYPE_NAMES
from ..exceptions import RemoteAPIError, RemoteNotFound
from ..openapi import filter_parameters
from ..querystring import (
    EXCLUDE_PREFIX,
    SEQUENCE_SEPARATOR,
    MatchesNothing,
    encode_filters,
    plain,
)

if TYPE_CHECKING:
    from ..contract import FieldSpec, ResourceSpec

__all__ = ['EXCLUDE_PREFIX', 'MatchesNothing', 'collection_url', 'item_url',
           'list_params', 'page', 'Condition', 'Query', 'QueryRefused',
           'parse_list', 'parse_value', 'Paging', 'cursor_after', 'HEALTH_PATH',
           'READY_PATH']

#: Where every door answers a liveness probe, under its mount point and outside
#: any version (``GET /api/_health``), and where ``ping()`` asks. Not
#: authenticated: an orchestrator's probe cannot sign.
HEALTH_PATH = '/_health'

#: Where every HTTP door answers a readiness probe: 200 when the
#: service's own stores and the shared stores it uses answer, 503 otherwise.
#: Never another service: one service down would take every caller of it out
#: of its load balancer too. Not authenticated, as the liveness route.
READY_PATH = '/_ready'


#: What stays as it is in a key: every character a path segment may hold
#: (RFC 3986). ``requests`` leaves them so too, and a service that signs the
#: way it did before ``X-Signature-V2`` verifies them only so.
_KEY_SAFE = "!$&'()*+,:;=@"


def collection_url(base_url: str, endpoint: str) -> str:
    """``base_url`` + ``endpoint``, joined without losing either's path.

    ``urljoin`` drops the last segment of a base without a trailing slash
    (``.../api`` + ``items/`` is ``.../items/``), so the base always gets one.
    """
    return urljoin(f"{base_url.rstrip('/')}/", endpoint.lstrip('/'))


def item_url(base_url: str, endpoint: str, pk: object) -> str:
    """The URL of one record, with the trailing slash DRF routes expect.

    The key is one segment of the path, whatever is in it: encoded and added,
    never joined. ``urljoin`` reads it as a reference, so a key with a ``..``
    or a scheme in it was a request about another record, or to another host.

    Raises :class:`RemoteNotFound` for a key that no URL can say, since no
    record can be there: a path has no empty segment, and ``.`` and ``..`` are
    taken out of it on the way even when they are encoded.
    """
    key = plain(pk)
    text = str(key)
    if key is None or text in ('', '.', '..'):
        raise RemoteNotFound(
            f'No record can be asked for by the key {key!r}: it is not one a URL can '
            f'hold. Nothing was sent.', status_code=404)
    return f"{collection_url(base_url, endpoint).rstrip('/')}/{quote(text, safe=_KEY_SAFE)}/"


def list_params(filters: Mapping[str, Any] | None = None, limit: int | None = None,
                offset: int | None = None, ordering: Iterable[str] | None = None,
                repeat: bool = False, cursor: str | None = None) -> dict[str, Any]:
    """The query string of a ``list``, as a dict; a list value is a repeated
    parameter (``repeat``: see :func:`~remote_framework.querystring.encode_filters`).
    ``cursor`` is a page's ``next_cursor``, sent back as it came.

    Raises :class:`MatchesNothing` when the filters can match no row at all
    (an empty ``__in``), so the caller can answer without a request.
    """
    params: dict[str, Any] = {}
    if filters:
        params.update(encode_filters(filters, repeat=repeat))
    if limit is not None:
        params['limit'] = limit
    if offset is not None:
        params['offset'] = offset
    if cursor is not None:
        params['cursor'] = cursor
    if ordering:
        params['ordering'] = ','.join(ordering)
    return params


def page(data: Any) -> tuple[list[Any], int]:
    """``(items, total)`` from a list response, whatever envelope it came in.

    The binding answers ``{count, next, previous, results}``; ``data`` and
    ``items`` envelopes and a bare list are accepted from servers that are not
    this library's, and anything else is an empty page. The total is ``None``
    in a page asked for by its cursor, which carries no count.
    """
    if isinstance(data, dict):
        for key in ('results', 'data', 'items'):
            if key in data:
                return data[key], data.get('count', len(data[key]))
    elif isinstance(data, list):
        return data, len(data)
    return [], 0


class Paging:
    """Where a client is in a list it reads page by page.

    One request at a time: :meth:`ask` is what to ask for, :meth:`take` reads
    the answer and says in :attr:`done` whether there is another page. The
    HTTP and gRPC backends, blocking and awaited, all follow this one.

    The next page is asked for by the ``next_cursor`` of the last, which says
    after which record it starts; by offset from a server that sends none.
    """

    def __init__(self, limit: int | None = None, offset: int | None = None,
                 size: int | None = None) -> None:
        self.limit, self.start, self.size = limit, offset, size
        self.cursor: str | None = None
        #: Records read so far, and how many the server said there are.
        self.taken = 0
        self.total: int | None = None
        self.done = False

    def ask(self) -> dict[str, Any]:
        """``limit``, ``offset`` and ``cursor`` of the next request."""
        left = None if self.limit is None else self.limit - self.taken
        limits = [n for n in (left, self.size) if n is not None]
        return {'limit': min(limits) if limits else None,
                'offset': self.offset if self.cursor is None else None,
                'cursor': self.cursor}

    @property
    def offset(self) -> int | None:
        """How many records come before the next page; ``None`` when nobody said."""
        return (self.start or 0) + self.taken if self.taken else self.start

    def take(self, records: Sequence[Any], total: int | None, more: bool,
             cursor: str | None) -> Sequence[Any]:
        """The records of an answer, cut to the limit."""
        if self.total is None:
            self.total = total
        if self.limit is not None:
            # A server may answer more than it was asked for.
            records = records[:self.limit - self.taken]
        self.taken += len(records)
        if (not more or not records     # a server that says "more" and sends none
                or (self.limit is not None and self.taken >= self.limit)):
            self.done = True
        elif cursor is not None:
            if cursor == self.cursor:
                raise RemoteAPIError(
                    'The service answered the same page twice: its next_cursor is the '
                    'cursor it was asked for. Stopped rather than read it forever')
            self.cursor = cursor
        else:
            self.cursor = None
            # A server that ignored the offset would answer the same page
            # forever and say there is more; the count is what ends that.
            self.done = self.total is not None and (self.offset or 0) >= self.total
        return records


# --- THE OTHER DIRECTION: A SERVER READING A LIST REQUEST ---------------------
#
# What follows is the inverse of ``list_params``, for a server serving a
# contract. Both directions live in this module so that one test can send a
# query through both and demand it back unchanged (``tests/core/
# test_binding_rest.py``): silent data loss has always come from
# places where the two sides read the wire differently.

#: Query parameters that are not filters: pagination, and DRF's format switch.
NOT_FILTERS = frozenset({'limit', 'offset', 'cursor', 'format'})

#: The longest cursor a server writes, in characters: it travels in a URL, which
#: proxies cut at 8 KB, next to the filters. Past it, a text field that is
#: ordered by holds a page of text, and the next page is asked for by offset.
MAX_CURSOR = 2048


class QueryRefused(ValueError):
    """A list request the contract does not allow; ``errors`` maps parameter -> messages."""

    def __init__(self, errors: dict[str, list[str]]) -> None:
        super().__init__('; '.join(f'{k}: {" ".join(v)}' for k, v in errors.items()))
        self.errors = errors


@dataclass(frozen=True)
class Condition:
    """One filter: ``field`` ``lookup`` ``value``, or its negation."""

    field: str
    lookup: str
    negated: bool
    value: Any


@dataclass(frozen=True)
class Query:
    """A ``list`` request, read and checked against the contract.

    ``limit`` and ``offset`` are as the client sent them (``None`` when it did
    not); the handler applies the contract's page sizes. ``ordering`` always
    ends with the primary key, so that pages never shuffle rows between them.

    ``after`` is where a page asked for by its cursor starts: the values, in
    the order of ``ordering``, of the last record of the page before. A store
    that pages by cursor answers the records past it; ``offset`` is then how
    many were read before, for the links of the answer alone.
    """

    conditions: tuple[Condition, ...] = ()
    search: tuple[str, ...] = ()
    ordering: tuple[str, ...] = ()
    limit: int | None = None
    offset: int = 0
    searched_fields: tuple[str, ...] = field(default=())
    after: tuple[Any, ...] | None = None


def parse_list(resource: ResourceSpec,
               parameters: Iterable[tuple[str, Sequence[str]]]) -> Query:
    """Read a list request: ``parameters`` is ``[(name, [values...]), ...]``.

    Anything the contract does not declare is refused, never ignored: a
    filter nobody applied looks exactly like an empty result. Raises
    :class:`QueryRefused` with every problem at once.
    """
    # The exporter's own list of parameters: the server accepts exactly what
    # the document declares.
    declared = filter_parameters(resource)
    errors: dict[str, list[str]] = {}
    conditions: list[Condition] = []
    search: tuple[str, ...] = ()
    ordering: list[str] | None = None
    limit: int | None = None
    offset: int | None = None
    cursor: str | None = None
    for name, values in parameters:
        if len(values) > 1:
            if name in declared and declared[name][1] == 'in':
                # One member per occurrence, unsplit: how a member with a
                # comma in it travels.
                spec, lookup, negated = declared[name]
                try:
                    # A member sent twice is one member: how a lone one is sent.
                    members = tuple(dict.fromkeys(_value(spec, v) for v in values))
                    conditions.append(Condition(spec.name, lookup, negated, members))
                except ValueError as error:
                    errors[name] = [str(error)]
                continue
            errors[name] = ['sent more than once. A parameter carries one value; '
                            'a sequence goes comma-separated in one parameter, or '
                            'repeated only for an __in']
            continue
        value = values[0]
        try:
            if name == 'limit':
                limit = _whole_number(value)
            elif name == 'offset':
                offset = _whole_number(value)
            elif name == 'cursor':
                cursor = value
            elif name in NOT_FILTERS:
                continue
            elif name == 'ordering':
                ordering = _ordering(resource, value)
            elif name == 'search':
                search = _search_terms(resource, value)
            elif name in declared:
                spec, lookup, negated = declared[name]
                conditions.append(Condition(spec.name, lookup, negated,
                                            _parse(spec, lookup, value)))
            else:
                errors[name] = [_unknown(resource, declared)]
        except ValueError as error:
            errors[name] = [str(error)]
    if cursor is not None and offset is not None:
        errors['offset'] = ['sent with a cursor, which already says where the page starts']
    if errors:
        raise QueryRefused(errors)

    ordering = list(ordering or ())
    if resource.pk.name not in {name.lstrip('-') for name in ordering}:
        ordering.append(resource.pk.name)
    after: tuple[Any, ...] | None = None
    if cursor is not None:
        try:
            offset, after = _read_cursor(resource, ordering, cursor)
        except ValueError as error:
            raise QueryRefused({'cursor': [str(error)]}) from error
    return Query(conditions=tuple(conditions), search=search,
                 ordering=tuple(ordering), limit=limit, offset=offset or 0, after=after,
                 searched_fields=tuple(f.name for f in resource.fields
                                       if f.searchable))


def cursor_after(resource: ResourceSpec, ordering: Sequence[str],
                 record: Mapping[str, Any], position: int) -> str | None:
    """The cursor of the page that starts after ``record`` (in its wire form).

    What it says is where that record stands in the ordering, not which row it
    is: the record may be deleted and the next page still starts after its
    place. ``position`` is how many records were read by then. Not signed: it
    holds values the reader was just sent, and naming others only asks for
    another place in a list it may read anyway.

    ``None`` when the place cannot be told that way, and the next page is
    asked for by offset: ordered by a float, which a database may not find
    equal to the value it answered, or by a text too long for a URL.
    """
    if any(resource.field(name.lstrip('-')).type is float for name in ordering):
        return None
    place = [[name, _cursor_text(record[name.lstrip('-')])] for name in ordering]
    text = json.dumps([position, place], separators=(',', ':'), ensure_ascii=False)
    cursor = base64.urlsafe_b64encode(text.encode('utf-8')).decode('ascii').rstrip('=')
    return cursor if len(cursor) <= MAX_CURSOR else None


def _cursor_text(value: Any) -> str | None:
    if value is None:
        return None
    return str(value).lower() if isinstance(value, bool) else str(value)


def _read_cursor(resource: ResourceSpec, ordering: Sequence[str],
                 cursor: str) -> tuple[int, tuple[Any, ...]]:
    """``(position, values)`` of a cursor written for this ``ordering``."""
    try:
        padded = cursor.encode('ascii') + b'=' * (-len(cursor) % 4)
        position, place = json.loads(base64.b64decode(padded, altchars=b'-_', validate=True))
        names = [name for name, _ in place]
        texts = [text for _, text in place]
        if type(position) is not int or position < 0 or not all(
                text is None or isinstance(text, str) for text in texts):
            raise ValueError
    except (ValueError, TypeError, RecursionError):
        raise ValueError('not a cursor of this service: send the next_cursor of a page '
                         'as it came, or none to start from the first') from None
    if names != list(ordering):
        raise ValueError(f"written for the ordering {','.join(map(str, names))}, and this "
                         f"request asks for {','.join(ordering)}: a page has to be asked "
                         f"for with the ordering of the one before")
    return position, tuple(
        None if text is None else _parsed(resource.field(name.lstrip('-')), text)
        for name, text in zip(ordering, texts, strict=True))


def parse_value(spec: FieldSpec, text: str) -> Any:
    """A value of ``spec``'s type from its text in a URL, or ``ValueError``."""
    return _value(spec, text)


def _whole_number(text: str) -> int:
    if not text.isdigit():
        raise ValueError('has to be a whole number, 0 or more')
    return int(text)


def _unknown(resource: ResourceSpec, parameters: Iterable[str]) -> str:
    offered = sorted(parameters)
    if any(spec.orderable for spec in resource.fields):
        offered.append('ordering')
    if any(spec.searchable for spec in resource.fields):
        offered.append('search')
    if not offered:
        return (f'not a parameter of {resource.name}, which takes no filters. '
                f'It was refused rather than ignored, so that a filter nobody '
                f'applied is not mistaken for an empty result')
    return (f"not a parameter of {resource.name}, which takes "
            f"{', '.join(offered)}. It was refused rather than ignored, so that "
            f"a filter nobody applied is not mistaken for an empty result")


def _ordering(resource: ResourceSpec, value: str) -> list[str]:
    orderable = [spec.name for spec in resource.fields if spec.orderable]
    names = [part.strip() for part in value.split(',') if part.strip()]
    refused = [name for name in names if name.lstrip('-') not in orderable
               or name.startswith('--')]
    if refused:
        allowed = ', '.join(orderable) if orderable else 'nothing'
        raise ValueError(f"cannot order {resource.name} by {', '.join(refused)}; "
                         f"it can be ordered by {allowed}, each with an "
                         f"optional - to reverse it")
    return names


def _search_terms(resource: ResourceSpec, value: str) -> tuple[str, ...]:
    if not any(spec.searchable for spec in resource.fields):
        raise ValueError(f'{resource.name} is not searchable')
    # As DRF's SearchFilter: every word has to appear in some searched field.
    return tuple(value.split())


def _parse(spec: FieldSpec, lookup: str, text: str) -> Any:
    if lookup == 'isnull':
        return _boolean(text)
    if lookup == 'in':
        return tuple(_value(spec, part) for part in text.split(SEQUENCE_SEPARATOR))
    return _value(spec, text)


def _boolean(text: str) -> bool:
    lowered = text.lower()
    if lowered not in ('true', 'false'):
        raise ValueError('not a boolean: send true or false')
    return lowered == 'true'


def _datetime(text: str) -> datetime.datetime:
    # `fromisoformat` reads a trailing Z only from Python 3.11.
    if text.endswith(('Z', 'z')):
        text = text[:-1] + '+00:00'
    return datetime.datetime.fromisoformat(text)


def _date(text: str) -> datetime.date:
    return datetime.date.fromisoformat(text)


_PARSERS: dict[type, Callable[[str], Any]] = {
    bool: _boolean,
    int: int,
    float: float,
    decimal.Decimal: decimal.Decimal,
    str: str,
    datetime.date: _date,
    datetime.datetime: _datetime,
    uuid.UUID: uuid.UUID,
}


def _value(spec: FieldSpec, text: str) -> Any:
    parsed = _parsed(spec, text)
    if spec.choices and parsed not in spec.choices:
        raise ValueError(f"not one of {', '.join(map(str, spec.choices))}")
    return parsed


def _parsed(spec: FieldSpec, text: str) -> Any:
    try:
        parsed = _PARSERS[spec.type](text)
    except (ValueError, ArithmeticError, TypeError):
        parsed = None
    # NaN and infinities parse, and then fail in the database instead.
    if isinstance(parsed, (float, decimal.Decimal)) and not (
            parsed == parsed and abs(parsed) != float('inf')):
        parsed = None
    if parsed is None:
        raise ValueError(f'not a valid {_TYPE_NAMES[spec.type]}')
    return parsed


# --- AN UPDATE ON A CONDITION -------------------------------------------------

def comparable(resource: ResourceSpec, names: Iterable[str]) -> dict[str, list[str]]:
    """Why each of ``names`` cannot be a condition; empty when all of them can."""
    problems: dict[str, list[str]] = {}
    for name in names:
        spec = next((spec for spec in resource.fields if spec.name == name), None)
        if spec is None:
            problems[name] = [f'not a field of {resource.name}']
        elif spec.write_only:
            problems[name] = ['write-only: nobody can have read it']
        elif spec.stored_as_json:
            problems[name] = ['a list or a message, which no store compares as it writes']
    return problems
