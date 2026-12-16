"""Tests for the server-side DRF mixin.

Two regressions are pinned here:

- ``ordering_fields`` and ``search_fields`` were properties that read the
  attribute they were named after, so every access recursed forever.
- Field exposure was automatic, which published ``User.password`` as a
  filterable and orderable field.
"""
import pytest
from django.contrib.auth.models import User
from django.core.exceptions import ImproperlyConfigured

viewsets = pytest.importorskip(
    'rest_framework.viewsets',
    reason='server extra not installed (pip install -e ".[server]")',
)

from rest_framework.request import Request  # noqa: E402
from rest_framework.test import APIRequestFactory  # noqa: E402

from remote_framework.mixins import (  # noqa: E402
    RemoteFrameworkMixin,
    RemoteLimitOffsetPagination,
)


class Undeclared(RemoteFrameworkMixin, viewsets.ModelViewSet):
    queryset = User.objects.all()


class Whitelisted(RemoteFrameworkMixin, viewsets.ModelViewSet):
    queryset = User.objects.all()
    remote_fields = ['username', 'email', 'is_active']


class NarrowedOrdering(RemoteFrameworkMixin, viewsets.ModelViewSet):
    queryset = User.objects.all()
    remote_fields = ['username', 'email', 'is_active']
    remote_ordering_fields = ['username']


class OptedIntoEverything(RemoteFrameworkMixin, viewsets.ModelViewSet):
    queryset = User.objects.all()
    remote_expose_all_fields = True


class UsesDrfAttributes(RemoteFrameworkMixin, viewsets.ModelViewSet):
    queryset = User.objects.all()
    filterset_fields = ['username']
    ordering_fields = ['date_joined']
    search_fields = ['email']


FIELD_ATTRIBUTES = ['filter_fields', 'filterset_fields',
                    'ordering_fields', 'search_fields']


class TestNoInfiniteRecursion:
    @pytest.mark.parametrize('attribute', FIELD_ATTRIBUTES)
    def test_declared_fields_are_returned_not_recursed(self, attribute):
        # The recursion bug only spared classes that declared the attribute;
        # these are the classes that did NOT, i.e. the ones it broke.
        assert getattr(Whitelisted(), attribute) is not None

    @pytest.mark.parametrize('attribute', FIELD_ATTRIBUTES)
    def test_undeclared_fields_raise_a_config_error_not_a_recursion_error(
            self, attribute):
        with pytest.raises(ImproperlyConfigured):
            getattr(Undeclared(), attribute)


class TestWhitelist:
    def test_remote_fields_drives_every_capability(self):
        view = Whitelisted()

        assert view.filter_fields == ['username', 'email', 'is_active']
        assert view.search_fields == ['username', 'email', 'is_active']
        assert view.ordering_fields == ['username', 'email', 'is_active']

    def test_a_capability_can_be_narrowed_on_its_own(self):
        view = NarrowedOrdering()

        assert view.ordering_fields == ['username']
        assert view.filter_fields == ['username', 'email', 'is_active']

    def test_missing_whitelist_names_the_way_out(self):
        with pytest.raises(ImproperlyConfigured, match='remote_fields'):
            assert Undeclared().filter_fields

    def test_drf_native_attributes_still_win(self):
        view = UsesDrfAttributes()

        assert view.filter_fields == ['username']
        assert view.ordering_fields == ['date_joined']
        assert view.search_fields == ['email']


class TestSensitiveFieldsAreNeverAutoExposed:
    def test_password_is_excluded_even_when_opted_into_everything(self):
        exposed = OptedIntoEverything().filter_fields

        assert 'password' not in exposed
        assert 'username' in exposed

    def test_identity_plumbing_is_excluded(self):
        exposed = OptedIntoEverything().filter_fields

        assert 'id' not in exposed
        assert 'pk' not in exposed

    @pytest.mark.parametrize('field_name', [
        'password', 'api_key', 'secret_key', 'reset_token',
        'password_hash', 'hmac_signature', 'otp_code',
    ])
    def test_sensitive_names_are_recognised(self, field_name):
        from remote_framework.mixins import _is_sensitive

        assert _is_sensitive(field_name) is True

    @pytest.mark.parametrize('field_name', ['username', 'email', 'price', 'stock'])
    def test_ordinary_names_are_not_flagged(self, field_name):
        from remote_framework.mixins import _is_sensitive

        assert _is_sensitive(field_name) is False


class _PassthroughBase:
    """Stands in for DRF's filter chain: returns the queryset untouched.

    Keeps these tests on the exclusion pass alone, without wiring up
    SearchFilter and OrderingFilter.
    """

    def filter_queryset(self, queryset):
        return queryset


class _ExclusionView(RemoteFrameworkMixin, _PassthroughBase):
    remote_fields = ['username', 'email', 'is_active']


class _RecordingQuerySet:
    def __init__(self):
        self.excluded = {}
        self.calls = []

    def exclude(self, **kwargs):
        self.excluded.update(kwargs)
        self.calls.append(kwargs)
        return self


class TestExclusionFiltering:
    """``exclude__`` params must honour the same whitelist as inclusions."""

    class _FakeRequest:
        def __init__(self, params):
            self.query_params = params

    def _excludes_for(self, params):
        view = _ExclusionView()
        view.request = self._FakeRequest(params)
        queryset = _RecordingQuerySet()
        view.filter_queryset(queryset)
        return queryset.excluded

    def test_whitelisted_exclusion_is_applied(self):
        assert self._excludes_for({'exclude__username': 'bob'}) == {
            'username': 'bob'}

    def test_lookups_on_whitelisted_fields_are_kept(self):
        assert self._excludes_for({'exclude__email__icontains': 'spam'}) == {
            'email__icontains': 'spam'}

    def test_exclusion_on_a_non_whitelisted_field_is_dropped(self):
        assert self._excludes_for(
            {'exclude__password__startswith': 'pbkdf2'}) == {}

    @pytest.mark.parametrize('param, raw, expected', [
        ('exclude__username__in', 'ana,bea', ['ana', 'bea']),
        ('exclude__username__range', 'a,m', ['a', 'm']),
        ('exclude__is_active__in', 'true,false', [True, False]),
    ])
    def test_a_sequence_is_split_as_the_inclusion_path_splits_it(
            self, param, raw, expected):
        # Passed through whole, exclude(username__in='ana,bea') iterates the
        # string character by character and excludes nothing.
        lookup = param[len('exclude__'):]

        assert self._excludes_for({param: raw}) == {lookup: expected}

    def test_each_exclusion_is_applied_on_its_own(self):
        # One exclude(**both) leaves out only the records matching both at
        # once; chained .exclude() on the client means leaving out each.
        view = _ExclusionView()
        view.request = self._FakeRequest({'exclude__username': 'bob',
                                          'exclude__is_active': 'false'})
        queryset = _RecordingQuerySet()

        view.filter_queryset(queryset)

        assert queryset.calls == [{'username': 'bob'}, {'is_active': False}]

    def test_non_exclusion_params_are_ignored_here(self):
        assert self._excludes_for({'username': 'bob', 'limit': '10'}) == {}

    @pytest.mark.parametrize('raw,expected', [
        ('true', True), ('True', True),
        ('false', False), ('FALSE', False),
        ('null', None), ('bob', 'bob'),
    ])
    def test_query_string_values_are_normalised(self, raw, expected):
        assert RemoteFrameworkMixin._normalize_value(raw) == expected


class TestPagination:
    """``limit=0`` is what ``count()`` sends, and has to cost a count."""

    ROWS = list(range(1, 6))

    def paginate(self, query):
        paginator = RemoteLimitOffsetPagination()
        request = Request(APIRequestFactory().get(f'/items/?{query}'))
        page = paginator.paginate_queryset(self.ROWS, request)
        if page is None:
            return None, None
        return page, paginator.get_paginated_response(page).data

    def test_the_mixin_uses_it(self):
        assert RemoteFrameworkMixin.pagination_class is RemoteLimitOffsetPagination

    @pytest.mark.parametrize('query', ['limit=0', 'limit=00', 'limit=0&offset=2'])
    def test_a_zero_limit_answers_the_count_and_no_rows(self, query):
        # DRF on its own reads limit=0 as "no limit" and sends every row.
        page, body = self.paginate(query)

        assert page == []
        assert body == {'count': 5, 'next': None, 'previous': None,
                        'results': []}

    def test_any_other_limit_pages_as_before(self):
        page, body = self.paginate('limit=2&offset=1')

        assert page == [2, 3]
        assert 'offset=3' in body['next'] and body['previous'] is not None

    def test_no_limit_still_answers_every_row(self):
        # Paging by default would truncate silently: the client does not
        # follow `next` yet.
        assert self.paginate('') == (None, None)

