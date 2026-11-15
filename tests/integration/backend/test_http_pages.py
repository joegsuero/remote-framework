"""The client follows the server's pages, and never the URL the server names.

Every answer of the binding is a page. Taking the first one for the whole
answer truncates without an error, which is what the client did until it
learned to page; following the ``next`` URL as given would let a compromised
service make this one fetch from wherever it likes.
"""
import ipaddress
import json
from urllib.parse import parse_qs, urlparse

import pytest
import responses

from remote_framework.backends.http import HttpBackend
from tests.models import FakeProduct

BASE = 'https://catalog.test/api/v1'
LIST = f'{BASE}/products/'


@pytest.fixture(autouse=True)
def public_dns(monkeypatch):
    monkeypatch.setattr(
        'remote_framework.security.resolve_hostname',
        lambda hostname, use_cache=True: [ipaddress.ip_address('93.184.216.34')])


def backend():
    return HttpBackend(base_url=BASE, max_retries=0)


def rows(start, stop):
    return [{'id': n, 'name': f'p{n}'} for n in range(start, stop)]


def serve_pages(total, size, ignore_offset=False, next_url=None):
    """A server holding ``total`` rows, answering pages of at most ``size``."""
    def answer(request):
        query = parse_qs(urlparse(request.url).query)
        offset = 0 if ignore_offset else int(query.get('offset', ['0'])[0])
        limit = min(int(query.get('limit', [size])[0]), size)
        page = rows(offset, min(offset + limit, total))
        more = offset + len(page) < total
        body = {'count': total, 'results': page,
                'next': (next_url or f'{LIST}?offset={offset + len(page)}')
                if more else None}
        return 200, {'Content-Type': 'application/json'}, json.dumps(body)
    responses.add_callback(responses.GET, LIST, callback=answer)


def sent(index):
    return {k: v[0] for k, v in
            parse_qs(urlparse(responses.calls[index].request.url).query).items()}


class TestTheAnswerIsWhole:
    @responses.activate
    def test_every_page_is_fetched(self):
        serve_pages(total=120, size=50)

        result = backend().list(FakeProduct)

        assert [r['id'] for r in result['results']] == list(range(120))
        assert result['count'] == 120
        assert len(responses.calls) == 3

    @responses.activate
    def test_a_limit_spans_pages_and_stops_where_asked(self):
        serve_pages(total=500, size=50)

        result = backend().list(FakeProduct, limit=120, offset=10)

        assert [r['id'] for r in result['results']] == list(range(10, 130))
        assert [(sent(i)['limit'], sent(i)['offset']) for i in range(3)] == [
            ('120', '10'), ('70', '60'), ('20', '110')]

    @responses.activate
    def test_count_still_asks_for_nothing_but_the_number(self):
        serve_pages(total=500, size=50)

        assert backend().list(FakeProduct, limit=0)['count'] == 500
        assert len(responses.calls) == 1

    @responses.activate
    def test_a_server_that_does_not_page_is_one_request(self):
        responses.add(responses.GET, LIST, json=rows(0, 3))

        assert len(backend().list(FakeProduct)['results']) == 3
        assert len(responses.calls) == 1


class TestTheServerIsNotTrusted:
    @responses.activate
    def test_next_is_a_signal_and_never_a_url(self):
        # A next link to an internal host is not followed: the second request
        # goes to the same URL as the first, with a larger offset.
        serve_pages(total=80, size=50, next_url='http://169.254.169.254/latest/')

        result = backend().list(FakeProduct)

        assert len(result['results']) == 80
        assert {urlparse(c.request.url).netloc for c in responses.calls} == {
            'catalog.test'}

    @responses.activate
    def test_a_server_that_ignores_the_offset_cannot_loop_forever(self):
        serve_pages(total=120, size=50, ignore_offset=True)

        backend().list(FakeProduct)

        # The count ends it, after enough pages to have seen 120 rows.
        assert len(responses.calls) == 3

    @responses.activate
    def test_more_promised_and_nothing_sent_ends_it(self):
        responses.add(responses.GET, LIST, json={
            'count': 999, 'next': f'{LIST}?offset=0', 'results': []})

        assert backend().list(FakeProduct)['results'] == []
        assert len(responses.calls) == 1
