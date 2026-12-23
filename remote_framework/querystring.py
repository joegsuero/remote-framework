"""How a filter travels in a query string, so that both ends read it the same.

The ORM call and the server's filter backend each had their own idea of what a
filter looks like on the wire, and where they disagreed the result was wrong
rows rather than an error. Against the library's own server as
it then was (a DRF mixin over ``dj-url-filter``, since removed):

- ``.filter(id__in=[1, 2])`` went out as ``id__in=1&id__in=2``. The server
  reads each repeated key as a filter of its own and kept the last, so the
  answer held only the rows matching 2.
- ``.filter(id__in=[])`` went out as nothing at all, since an empty list
  leaves no parameter behind, and the answer was every row.
- ``.filter(last_login=None)`` went out as ``last_login=null``, which the
  server compares with the text ``null`` or drops as invalid. The ORM means
  ``IS NULL``.
- A value with a comma in it was split in two by the server.

The rules below are the ones the server applies: sequences travel
comma-separated, ``None`` travels as ``isnull``, and what cannot be encoded is
refused rather than sent.

A server generated from a contract reads one thing more: an ``in``
parameter sent more than once carries one member per occurrence, unsplit. So
for it, and only for it, a member with a comma travels as repeated
parameters; dj-url-filter would keep the last one and answer with the wrong
rows, so a hand-written ``RemoteModel`` still refuses it.
"""

from __future__ import annotations

import enum
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from .exceptions import InvalidFilter

#: What separates the values of a sequence lookup. It is dj-url-filter's, and
#: the server's exclusion path splits on it too.
SEQUENCE_SEPARATOR = ','

#: Lookups whose value is a sequence.
SEQUENCE_LOOKUPS = frozenset({'in', 'range'})

#: Lookups that turn ``None`` into ``IS NULL``, as the Django ORM does.
NULL_LOOKUPS = frozenset({'exact', 'iexact'})

#: Django's own lookups: a key ending in one of these ends in a lookup, not in
#: a field. Transforms (``date``, ``year``...) are deliberately absent.
LOOKUP_NAMES = frozenset({
    'exact', 'iexact', 'contains', 'icontains', 'in', 'gt', 'gte', 'lt', 'lte',
    'startswith', 'istartswith', 'endswith', 'iendswith', 'range', 'isnull',
    'regex', 'iregex',
})

EXCLUDE_PREFIX = 'exclude__'


class MatchesNothing(Exception):
    """A filter no row can satisfy, such as ``id__in=[]``.

    The ORM answers it with an empty result and no query. Sending it is not an
    option: an empty sequence leaves no parameter, and the server would answer
    with every row instead.
    """


def encode_filters(filters: Mapping[str, Any], repeat: bool = False) -> dict[str, Any]:
    """Return ``filters`` as the query parameters the server reads correctly.

    ``repeat=True`` for a server that reads a repeated ``in`` member by member
    (one generated from a contract): a member with a comma is then sent, with
    the others, as a list -- one parameter each -- instead of refused.

    Raises :class:`MatchesNothing` when the answer is empty without asking,
    and :class:`~remote_framework.exceptions.InvalidFilter` for a filter that
    cannot be sent as written.
    """
    encoded: dict[str, Any] = {}
    for key, value in filters.items():
        excluded = key.startswith(EXCLUDE_PREFIX)
        path = key[len(EXCLUDE_PREFIX):] if excluded else key
        parts = path.split('__')
        # A single part is a field, even one called `range`: a lookup always
        # follows the field it applies to.
        lookup = parts[-1] if len(parts) > 1 and parts[-1] in LOOKUP_NAMES else None

        if value is None:
            key, value = _encode_null(key, parts, lookup)
        elif isinstance(value, (list, tuple, set, frozenset)):
            value = _encode_sequence(key, lookup, value, repeat)
            if value is None:
                if excluded:
                    # Excluding the members of an empty set excludes nothing.
                    continue
                raise MatchesNothing(key)
        else:
            value = _encode_scalar(value)
        encoded[key] = value
    return encoded


def plain(value: Any) -> Any:
    """``value``, or what a member of an ``Enum`` stands for: what a record holds.

    The text of the member is ``Channel.WEB``, which no server knows.
    """
    return value.value if isinstance(value, enum.Enum) else value


def _encode_scalar(value: Any) -> Any:
    value = plain(value)
    if value is True:
        return 'true'
    if value is False:
        return 'false'
    return value


def _encode_null(key: str, parts: Sequence[str], lookup: str | None) -> tuple[str, str]:
    if lookup is None:
        return f'{key}__isnull', 'true'
    if lookup in NULL_LOOKUPS:
        return f"{key[:-len(lookup)]}isnull", 'true'
    field = '__'.join(parts[:-1])
    raise InvalidFilter(
        f"{key}=None cannot be sent: only equality can be asked of None, as "
        f"in the Django ORM, and the server would compare with the text "
        f"'null' instead. Use {field}__isnull=True")


def _encode_sequence(key: str, lookup: str | None, values: Iterable[Any],
                     repeat: bool = False) -> str | list[str] | None:
    """The comma-joined sequence, or ``None`` when an ``in`` has no members.

    With ``repeat``, an ``in`` with a member that holds a comma is a list of
    its members, each its own parameter. One member is sent twice: once alone
    would be read as a comma-separated sequence, and a member twice changes
    nothing in an ``in``.
    """
    # The ORM drops None from `in`: NULL is never equal to anything.
    members = [v for v in values if not (lookup == 'in' and v is None)]
    if lookup == 'in' and not members:
        return None

    texts = [str(_encode_scalar(member)) for member in members]
    if repeat and lookup == 'in' and any(SEQUENCE_SEPARATOR in text for text in texts):
        return texts if len(texts) > 1 else texts * 2
    for text in texts:
        if SEQUENCE_SEPARATOR in text:
            raise InvalidFilter(
                f"{key} cannot be sent: {text!r} contains "
                f"{SEQUENCE_SEPARATOR!r}, which separates the values on the "
                f"wire, so the server would read it as "
                f"{text.count(SEQUENCE_SEPARATOR) + 1} values")
    return SEQUENCE_SEPARATOR.join(texts)
