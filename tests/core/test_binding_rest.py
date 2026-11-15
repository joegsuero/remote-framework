"""The REST binding on its own: no network, no backend, no session."""
import pytest

from remote_framework.binding import rest


class TestURLs:
    @pytest.mark.parametrize('base', ['https://c.test/api', 'https://c.test/api/'])
    def test_the_base_path_survives_with_or_without_a_slash(self, base):
        # urljoin drops the last segment of a base without a trailing slash.
        assert rest.collection_url(base, 'items/') == 'https://c.test/api/items/'

    def test_a_leading_slash_on_the_endpoint_does_not_reset_the_path(self):
        assert rest.collection_url('https://c.test/api', '/items/') == \
            'https://c.test/api/items/'

    def test_an_item_url_ends_in_a_slash(self):
        assert rest.item_url('https://c.test/api', 'items', 7) == \
            'https://c.test/api/items/7/'


class TestListParams:
    def test_pagination_and_ordering_travel_beside_the_filters(self):
        assert rest.list_params({'price__lt': 10}, limit=5, offset=10,
                                ordering=['-price', 'name']) == {
            'price__lt': 10, 'limit': 5, 'offset': 10, 'ordering': '-price,name'}

    def test_nothing_asked_is_nothing_sent(self):
        assert rest.list_params() == {}

    def test_an_empty_in_matches_nothing_without_a_request(self):
        with pytest.raises(rest.MatchesNothing):
            rest.list_params({'id__in': []})

    def test_limit_zero_is_sent_and_not_dropped(self):
        # count() relies on limit=0 reaching the server.
        assert rest.list_params(limit=0) == {'limit': 0}


class TestPage:
    def test_the_binding_envelope(self):
        assert rest.page({'count': 9, 'next': None, 'results': [1, 2]}) == ([1, 2], 9)

    @pytest.mark.parametrize('key', ['data', 'items'])
    def test_other_envelopes(self, key):
        assert rest.page({key: [1]}) == ([1], 1)

    def test_a_bare_list(self):
        assert rest.page([1, 2, 3]) == ([1, 2, 3], 3)

    def test_anything_else_is_an_empty_page(self):
        assert rest.page('nonsense') == ([], 0)
