"""The REST binding: where an operation goes and how its query travels.

Pure functions, so they can be tested on their own and, later, in the other
direction too -- a server reading a query string back into the same query
(task 2.3 of the plan). The rules are the ones ADR-005 writes down; the filter
encoding is in :mod:`remote_framework.querystring`, which this module uses
rather than moves, since the exporter, the server and the client import it.

Nothing here validates a destination. That is the transport's caller's job
(``HttpBackend``), and it has to happen on the URL that is actually sent.
"""

from __future__ import annotations

import datetime
import decimal
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import urljoin

from ..contract import _TYPE_NAMES
from ..openapi import filter_parameters
from ..querystring import (
    EXCLUDE_PREFIX,
    SEQUENCE_SEPARATOR,
    MatchesNothing,
    encode_filters,
)

if TYPE_CHECKING:
    from ..contract import FieldSpec, ResourceSpec

__all__ = ['EXCLUDE_PREFIX', 'MatchesNothing', 'collection_url', 'item_url',
           'list_params', 'page', 'Condition', 'Query', 'QueryRefused',
           'parse_list', 'parse_value', 'HEALTH_PATH', 'READY_PATH']

#: Where every door answers a liveness probe, under its mount point and outside
#: any version (``GET /api/_health``), and where ``ping()`` asks. Not
#: authenticated: an orchestrator's probe cannot sign.
HEALTH_PATH = '/_health'

#: Where every HTTP door answers a readiness probe (ADR-048): 200 when the
#: service's own stores and the shared stores it uses answer, 503 otherwise.
#: Never another service: one service down would take every caller of it out
#: of its load balancer too. Not authenticated, as the liveness route.
READY_PATH = '/_ready'


def collection_url(base_url: str, endpoint: str) -> str:
    """``base_url`` + ``endpoint``, joined without losing either's path.

    ``urljoin`` drops the last segment of a base without a trailing slash
    (``.../api`` + ``items/`` is ``.../items/``), so the base always gets one.
    """
    return urljoin(f"{base_url.rstrip('/')}/", endpoint.lstrip('/'))


def item_url(base_url: str, endpoint: str, pk: object) -> str:
    """The URL of one record, with the trailing slash DRF routes expect."""
    return urljoin(f"{collection_url(base_url, endpoint).rstrip('/')}/", f'{pk}/')


def list_params(filters: Mapping[str, Any] | None = None, limit: int | None = None,
                offset: int | None = None, ordering: Iterable[str] | None = None,
                repeat: bool = False) -> dict[str, Any]:
    """The query string of a ``list``, as a dict; a list value is a repeated
    parameter (``repeat``: see :func:`~remote_framework.querystring.encode_filters`).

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
    if ordering:
        params['ordering'] = ','.join(ordering)
    return params


def page(data: Any) -> tuple[list[Any], int]:
    """``(items, total)`` from a list response, whatever envelope it came in.

    The binding answers ``{count, next, previous, results}``; ``data`` and
    ``items`` envelopes and a bare list are accepted from servers that are not
    this library's, and anything else is an empty page.
    """
    if isinstance(data, dict):
        for key in ('results', 'data', 'items'):
            if key in data:
                return data[key], data.get('count', len(data[key]))
    elif isinstance(data, list):
        return data, len(data)
    return [], 0


# --- THE OTHER DIRECTION: A SERVER READING A LIST REQUEST ---------------------
#
# What follows is the inverse of ``list_params``, for a server serving a
# contract. Both directions live in this module so that one test can send a
# query through both and demand it back unchanged (``tests/core/
# test_binding_rest.py``): the five silent-loss bugs ADR-005 recounts were all
# places where the two sides read the wire differently.

#: Query parameters that are not filters: pagination, and DRF's format switch.
NOT_FILTERS = frozenset({'limit', 'offset', 'format'})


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
    """

    conditions: tuple[Condition, ...] = ()
    search: tuple[str, ...] = ()
    ordering: tuple[str, ...] = ()
    limit: int | None = None
    offset: int = 0
    searched_fields: tuple[str, ...] = field(default=())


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
    offset = 0
    for name, values in parameters:
        if len(values) > 1:
            if name in declared and declared[name][1] == 'in':
                # One member per occurrence, unsplit: how a member with a
                # comma in it travels (H-17).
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
    if errors:
        raise QueryRefused(errors)

    ordering = list(ordering or ())
    if resource.pk.name not in {name.lstrip('-') for name in ordering}:
        ordering.append(resource.pk.name)
    return Query(conditions=tuple(conditions), search=search,
                 ordering=tuple(ordering), limit=limit, offset=offset,
                 searched_fields=tuple(f.name for f in resource.fields
                                       if f.searchable))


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
    if spec.choices and parsed not in spec.choices:
        raise ValueError(f"not one of {', '.join(map(str, spec.choices))}")
    return parsed
