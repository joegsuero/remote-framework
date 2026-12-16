"""The pin itself: what it holds, who it applies to, and when it lets go.

The socket-level proof that a pinned connection really does dial the pinned
address lives in ``tests/integration/backend/test_address_pinning.py``, against
a real listening server. This file covers the bookkeeping around it, which is
where a pin quietly stops applying and nobody notices.
"""
import ipaddress

import pytest
import requests
import urllib3.poolmanager
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool

from remote_framework.transport import (
    PinnedHTTPAdapter,
    _PinnedHTTPConnectionPool,
    _PinnedHTTPSConnectionPool,
    current_pin,
    install,
    pinned_to,
)


class TestThePin:
    def test_nothing_is_pinned_by_default(self):
        assert current_pin('api.example.com') == ()

    def test_the_addresses_are_visible_inside_the_block(self):
        with pinned_to('api.example.com', ['93.184.216.34']):
            assert current_pin('api.example.com') == ('93.184.216.34',)

    def test_addresses_arrive_as_strings(self):
        # `approve()` hands back `ipaddress` objects; the socket layer wants
        # text, and the conversion belongs here rather than at every call site.
        addresses = [ipaddress.ip_address('10.0.0.5')]

        with pinned_to('svc.internal', addresses):
            assert current_pin('svc.internal') == ('10.0.0.5',)

    def test_it_is_released_afterwards(self):
        with pinned_to('api.example.com', ['93.184.216.34']):
            pass

        assert current_pin('api.example.com') == ()

    def test_it_is_released_after_an_exception(self):
        with pytest.raises(ValueError), \
                pinned_to('api.example.com', ['93.184.216.34']):
            raise ValueError('boom')

        assert current_pin('api.example.com') == ()

    def test_the_block_yields_what_was_pinned(self):
        with pinned_to('api.example.com', ['93.184.216.34']) as pinned:
            assert pinned == ('93.184.216.34',)

    def test_nesting_restores_the_outer_pin(self):
        with pinned_to('outer.example.com', ['1.1.1.1']):
            with pinned_to('inner.example.com', ['2.2.2.2']):
                assert current_pin('inner.example.com') == ('2.2.2.2',)
            assert current_pin('outer.example.com') == ('1.1.1.1',)


class TestThePinAppliesToOneHost:
    """A pin approved for one destination must not steer another one."""

    def test_another_host_is_not_pinned(self):
        with pinned_to('api.example.com', ['93.184.216.34']):
            assert current_pin('metadata.google.internal') == ()

    def test_the_hostname_matches_case_insensitively(self):
        with pinned_to('API.Example.COM', ['93.184.216.34']):
            assert current_pin('api.example.com') == ('93.184.216.34',)

    def test_a_trailing_dot_is_the_same_host(self):
        # `api.example.com.` is the fully-qualified spelling of the same name,
        # and urllib3 strips the dot before it reaches `host`.
        with pinned_to('api.example.com.', ['93.184.216.34']):
            assert current_pin('api.example.com') == ('93.184.216.34',)


class TestNothingToPin:
    """An empty pin is a normal outcome, not a failure."""

    def test_no_addresses_means_no_pin(self):
        with pinned_to('api.example.com', []) as pinned:
            assert pinned == ()
            assert current_pin('api.example.com') == ()

    def test_no_hostname_means_no_pin(self):
        with pinned_to(None, ['93.184.216.34']) as pinned:
            assert pinned == ()

    def test_current_pin_without_a_hostname_is_empty(self):
        with pinned_to('api.example.com', ['93.184.216.34']):
            assert current_pin(None) == ()


class TestTheAdapter:
    def test_it_installs_pinning_pools(self):
        adapter = PinnedHTTPAdapter()

        classes = adapter.poolmanager.pool_classes_by_scheme
        assert classes['http'] is _PinnedHTTPConnectionPool
        assert classes['https'] is _PinnedHTTPSConnectionPool

    def test_urllib3s_own_mapping_is_left_alone(self):
        # Patching the module-level mapping would change how every other
        # library in the process makes connections. That is not this library's
        # decision to make.
        PinnedHTTPAdapter()

        assert urllib3.poolmanager.pool_classes_by_scheme == {
            'http': HTTPConnectionPool, 'https': HTTPSConnectionPool}

    def test_install_mounts_both_schemes(self):
        session = requests.Session()

        assert install(session) is True
        assert isinstance(session.get_adapter('http://x/'), PinnedHTTPAdapter)
        assert isinstance(session.get_adapter('https://x/'), PinnedHTTPAdapter)

    def test_something_that_is_not_a_session_is_left_alone(self):
        # A custom auth method's `get_session()` may hand back something that
        # is not a `requests` session. Hardening must not be what makes a
        # backend refuse to build.
        assert install(object()) is False
