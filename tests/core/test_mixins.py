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

from remote_framework.mixins import RemoteFrameworkMixin  # noqa: E402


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

    def exclude(self, **kwargs):
        self.excluded.update(kwargs)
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

    def test_non_exclusion_params_are_ignored_here(self):
        assert self._excludes_for({'username': 'bob', 'limit': '10'}) == {}

    @pytest.mark.parametrize('raw,expected', [
        ('true', True), ('True', True),
        ('false', False), ('FALSE', False),
        ('null', None), ('bob', 'bob'),
    ])
    def test_query_string_values_are_normalised(self, raw, expected):
        assert RemoteFrameworkMixin._normalize_value(raw) == expected
