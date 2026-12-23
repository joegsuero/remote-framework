"""The encoding of filters into a query string, rule by rule.

Each rule exists because the server read the old encoding differently from
what the ORM call meant; ``tests/integration/end_to_end/
test_server_round_trip.py`` proves the rules against the real server. These
pin the rules themselves, so a regression names the rule it broke.
"""
import enum

import pytest

from remote_framework.exceptions import InvalidFilter
from remote_framework.querystring import MatchesNothing, encode_filters


class TestARepeatedIn:
    """A member with a comma, for a server generated from a contract."""

    def test_it_travels_as_one_parameter_per_member(self):
        assert encode_filters({'sku__in': ['A,1', 'B']}, repeat=True) == {
            'sku__in': ['A,1', 'B']}

    def test_a_lone_member_is_sent_twice_so_it_is_not_split(self):
        # Once alone it would be read as a comma-separated sequence.
        assert encode_filters({'sku__in': ['A,1']}, repeat=True) == {
            'sku__in': ['A,1', 'A,1']}

    def test_without_a_comma_it_travels_as_it_always_did(self):
        assert encode_filters({'sku__in': ['A', 'B']}, repeat=True) == {'sku__in': 'A,B'}

    def test_a_hand_written_model_still_refuses_it(self):
        # dj-url-filter keeps the last repeated key: wrong rows, silently.
        with pytest.raises(InvalidFilter, match='separates the values'):
            encode_filters({'sku__in': ['A,1', 'B']})

    def test_a_range_is_never_repeated(self):
        with pytest.raises(InvalidFilter):
            encode_filters({'sku__range': ('A,1', 'B')}, repeat=True)


class TestSequences:
    @pytest.mark.parametrize('values', [['ana', 'bea'], ('ana', 'bea')])
    def test_a_sequence_travels_comma_separated(self, values):
        # Repeated keys (id__in=1&id__in=2) are read as two filters by the
        # server, and the last one wins.
        assert encode_filters({'username__in': values}) == {
            'username__in': 'ana,bea'}

    def test_a_set_travels_with_every_member(self):
        encoded = encode_filters({'id__in': {1, 2, 3}})['id__in']

        assert sorted(encoded.split(',')) == ['1', '2', '3']

    def test_members_are_encoded_like_single_values(self):
        assert encode_filters({'is_staff__in': [True, False]}) == {
            'is_staff__in': 'true,false'}

    def test_a_member_of_an_enum_travels_as_its_value(self):
        class Channel(enum.Enum):
            WEB = 'web'
            STORE = 'store'

        assert encode_filters({'channel': Channel.WEB,
                               'channel__in': [Channel.WEB, Channel.STORE]}) == {
            'channel': 'web', 'channel__in': 'web,store'}

    def test_a_range_travels_the_same_way(self):
        assert encode_filters({'id__range': (1, 5)}) == {'id__range': '1,5'}

    def test_an_empty_in_matches_nothing_without_asking(self):
        # An empty list leaves no parameter behind, which asks for every row.
        with pytest.raises(MatchesNothing):
            encode_filters({'id__in': []})

    def test_an_in_holding_only_none_matches_nothing(self):
        # As in the ORM: NULL is never equal to anything.
        with pytest.raises(MatchesNothing):
            encode_filters({'id__in': [None]})

    def test_none_members_are_dropped_as_the_orm_drops_them(self):
        assert encode_filters({'id__in': [1, None, 2]}) == {'id__in': '1,2'}

    def test_excluding_an_empty_in_excludes_nothing(self):
        assert encode_filters({'exclude__id__in': [], 'is_staff': True}) == {
            'is_staff': 'true'}

    def test_a_member_containing_the_separator_is_refused(self):
        with pytest.raises(InvalidFilter) as caught:
            encode_filters({'username__in': ['smith, john', 'ana']})

        assert 'the server would read it as 2 values' in str(caught.value)


class TestNone:
    @pytest.mark.parametrize('key, expected', [
        ('last_login', 'last_login__isnull'),
        ('last_login__exact', 'last_login__isnull'),
        ('last_login__iexact', 'last_login__isnull'),
        ('exclude__last_login', 'exclude__last_login__isnull'),
        ('exclude__last_login__exact', 'exclude__last_login__isnull'),
        # A field that happens to share a lookup's name is still a field.
        ('range', 'range__isnull'),
    ])
    def test_equality_with_none_travels_as_isnull(self, key, expected):
        # `last_login=null` is compared with the text 'null', or dropped as
        # invalid; the ORM means IS NULL.
        assert encode_filters({key: None}) == {expected: 'true'}

    @pytest.mark.parametrize('key', ['date_joined__gt', 'username__contains',
                                     'exclude__id__lte'])
    def test_none_with_any_other_lookup_is_refused(self, key):
        with pytest.raises(InvalidFilter) as caught:
            encode_filters({key: None})

        assert '__isnull=True' in str(caught.value)

    def test_the_refusal_is_a_value_error_like_the_orms(self):
        with pytest.raises(ValueError):
            encode_filters({'id__gt': None})


class TestScalars:
    def test_booleans_travel_as_the_words_the_server_reads(self):
        assert encode_filters({'is_staff': True, 'exclude__is_active': False}) == {
            'is_staff': 'true', 'exclude__is_active': 'false'}

    def test_other_values_are_left_for_the_transport_to_format(self):
        assert encode_filters({'id__gt': 3, 'username': 'ana'}) == {
            'id__gt': 3, 'username': 'ana'}
