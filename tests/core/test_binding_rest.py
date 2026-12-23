"""The REST binding on its own: no network, no backend, no session."""
import pytest

from remote_framework.binding import rest
from remote_framework.exceptions import RemoteNotFound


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

    @pytest.mark.parametrize('pk, segment', [
        ('DRILL 8mm', 'DRILL%208mm'), ('caf\u00e9', 'caf%C3%A9'), ('a/b', 'a%2Fb'),
        ('a?b', 'a%3Fb'), ('a#b', 'a%23b'), ('100%', '100%25'), ('a%2Fb', 'a%252Fb'),
        ('x/../a', 'x%2F..%2Fa'), ('/a', '%2Fa'), ('https://d.test/a', 'https:%2F%2Fd.test%2Fa'),
        ('...', '...'), ('a\tb', 'a%09b'),
    ])
    def test_a_key_is_one_segment_of_the_path_whatever_is_in_it(self, pk, segment):
        assert rest.item_url('https://c.test/api', 'items', pk) == \
            f'https://c.test/api/items/{segment}/'

    def test_what_a_path_may_hold_is_left_as_it_is(self):
        # A service that checks only the first signature verifies them so.
        pk = "a:b@c.d+e,f;g=h&i!j$k'l(m)n*o~p-q_r"

        assert rest.item_url('https://c.test/api', 'items', pk) == \
            f'https://c.test/api/items/{pk}/'

    @pytest.mark.parametrize('pk', ['', '.', '..', None])
    def test_a_key_no_url_can_hold_is_a_record_that_is_not_there(self, pk):
        with pytest.raises(RemoteNotFound, match='Nothing was sent') as caught:
            rest.item_url('https://c.test/api', 'items', pk)

        assert caught.value.status_code == 404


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


class TestTheServerReadsWhatTheClientWrote:
    """Both directions of the binding, against each other.

    Silent data loss has always come from places where the two sides read
    the wire differently. Here a query goes out through the
    client's encoder, through a real query string, and back in through the
    server's reader, for filters drawn at random from random contracts.
    """

    @classmethod
    def draw_value(cls, rng, spec):
        if spec.choices:
            return rng.choice(spec.choices)
        return cls.draw_scalar(rng, spec.type)

    @staticmethod
    def draw_scalar(rng, field_type):
        import datetime
        import decimal
        import uuid
        samples = {
            bool: [True, False], int: [0, -7, 123456789], float: [1.5, -0.25],
            decimal.Decimal: [decimal.Decimal('19.99'),
                              decimal.Decimal('1234567890.1234567891')],
            str: ['plain', 'año', 'with space', '50%', 'a&b=c', 'a,b'],
            datetime.date: [datetime.date(2024, 2, 29)],
            datetime.datetime: [datetime.datetime(2024, 1, 1, 9, 30, 15,
                                                  tzinfo=datetime.timezone.utc)],
            uuid.UUID: [uuid.UUID(int=7)],
        }
        return rng.choice(samples[field_type])

    def test_every_drawn_filter_comes_back_as_it_was_sent(self):
        import random
        from urllib.parse import parse_qsl, urlencode

        from tests.contracts import random_service

        rng = random.Random(20261115)
        checked = commas = 0
        for attempt in range(200):
            for resource in random_service(rng).resources:
                if 'list' not in resource.operations:
                    continue
                filters, expected = {}, []
                for spec in resource.fields:
                    for lookup in spec.lookups:
                        if lookup == 'isnull' or rng.random() < 0.5:
                            continue
                        negated = rng.random() < 0.3
                        if lookup == 'in':
                            # A member with a comma travels repeated.
                            value = [self.draw_value(rng, spec)
                                     for _ in range(rng.choice([1, 2]))]
                            comma = any(',' in str(v) for v in value)
                            # Repeated members are read as a set of them.
                            wanted = tuple(dict.fromkeys(value)) if comma else tuple(value)
                            commas += comma
                        else:
                            value = wanted = self.draw_value(rng, spec)
                        name = spec.name if lookup == 'exact' else f'{spec.name}__{lookup}'
                        filters[('exclude__' if negated else '') + name] = value
                        expected.append(rest.Condition(spec.name, lookup, negated, wanted))
                params = rest.list_params(filters, repeat=True)
                # As requests sends it: every value through str(), a list as
                # a repeated parameter; and as a server groups it.
                query_string = urlencode([
                    (k, str(item)) for k, v in params.items()
                    for item in (v if isinstance(v, list) else [v])])
                received = {}
                for k, v in parse_qsl(query_string, keep_blank_values=True):
                    received.setdefault(k, []).append(v)
                received = list(received.items())

                query = rest.parse_list(resource, received)

                assert sorted(query.conditions, key=repr) == sorted(expected, key=repr), (
                    attempt, filters)
                checked += len(expected)
        assert checked > 300   # the property was actually exercised
        assert commas > 2      # and so was a member with a comma
