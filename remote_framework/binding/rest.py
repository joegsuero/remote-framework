"""The REST binding: where an operation goes and how its query travels.

Pure functions, so they can be tested on their own and, later, in the other
direction too -- a server reading a query string back into the same query
(task 2.3 of the plan). The rules are the ones ADR-005 writes down; the filter
encoding is in :mod:`remote_framework.querystring`, which this module uses
rather than moves, since the exporter, the server and the mixin import it.

Nothing here validates a destination. That is the transport's caller's job
(``HttpBackend``), and it has to happen on the URL that is actually sent.
"""

from urllib.parse import urljoin

from ..querystring import EXCLUDE_PREFIX, MatchesNothing, encode_filters

__all__ = ['EXCLUDE_PREFIX', 'MatchesNothing', 'collection_url', 'item_url',
           'list_params', 'page']


def collection_url(base_url, endpoint):
    """``base_url`` + ``endpoint``, joined without losing either's path.

    ``urljoin`` drops the last segment of a base without a trailing slash
    (``.../api`` + ``items/`` is ``.../items/``), so the base always gets one.
    """
    return urljoin(f"{base_url.rstrip('/')}/", endpoint.lstrip('/'))


def item_url(base_url, endpoint, pk):
    """The URL of one record, with the trailing slash DRF routes expect."""
    return urljoin(f"{collection_url(base_url, endpoint).rstrip('/')}/", f'{pk}/')


def list_params(filters=None, limit=None, offset=None, ordering=None):
    """The query string of a ``list``, as a dict.

    Raises :class:`MatchesNothing` when the filters can match no row at all
    (an empty ``__in``), so the caller can answer without a request.
    """
    params = {}
    if filters:
        params.update(encode_filters(filters))
    if limit is not None:
        params['limit'] = limit
    if offset is not None:
        params['offset'] = offset
    if ordering:
        params['ordering'] = ','.join(ordering)
    return params


def page(data):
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
