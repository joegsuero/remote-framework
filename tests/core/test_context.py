"""The per-request context: what it carries and how scopes compose."""
import dataclasses

import pytest

from remote_framework.config import RemoteSettings
from remote_framework.context import (
    CORRELATION_HEADER,
    EMPTY_CONTEXT,
    TENANT_HEADER,
    USER_HEADER,
    RequestContext,
    calling_as,
    context_headers,
    current_caller,
    current_context,
    request_context,
    reset_context,
    set_context,
)


@pytest.fixture
def settings():
    return RemoteSettings()


class TestTheDefault:
    def test_there_is_always_a_context(self):
        # Never None: callers should not have to guard every read.
        assert current_context() is EMPTY_CONTEXT

    def test_the_empty_context_carries_nothing(self):
        context = current_context()

        assert context.tenant is None
        assert context.user_id is None
        assert context.is_empty


class TestImmutability:
    def test_fields_cannot_be_reassigned(self):
        context = RequestContext(tenant='acme')

        with pytest.raises(dataclasses.FrozenInstanceError):
            context.tenant = 'other'

    def test_the_mappings_are_frozen_too(self):
        # Otherwise "immutable" is only true of the fields, and a caller can
        # still mutate the context every other request is reading.
        context = RequestContext(headers={'X-A': '1'})

        with pytest.raises(TypeError):
            context.headers['X-B'] = '2'

    def test_the_mapping_passed_in_is_copied(self):
        source = {'X-A': '1'}
        context = RequestContext(headers=source)
        source['X-B'] = '2'

        assert dict(context.headers) == {'X-A': '1'}


class TestScopesCompose:
    def test_the_block_runs_under_the_context(self):
        with request_context(tenant='acme'):
            assert current_context().tenant == 'acme'

    def test_it_is_gone_afterwards(self):
        with request_context(tenant='acme'):
            pass

        assert current_context().tenant is None

    def test_it_is_gone_after_an_exception(self):
        with pytest.raises(ValueError), request_context(tenant='acme'):
            raise ValueError('boom')

        assert current_context().tenant is None

    def test_an_inner_scope_inherits_what_it_does_not_set(self):
        # Adding a correlation id must not drop the tenant.
        with request_context(tenant='acme'):
            with request_context(correlation_id='abc'):
                assert current_context().tenant == 'acme'
                assert current_context().correlation_id == 'abc'

    def test_an_inner_scope_overrides_what_it_does_set(self):
        with request_context(tenant='acme'):
            with request_context(tenant='other'):
                assert current_context().tenant == 'other'

            assert current_context().tenant == 'acme'

    def test_headers_merge_key_by_key(self):
        with request_context(headers={'X-A': '1'}):
            with request_context(headers={'X-B': '2'}):
                assert dict(current_context().headers) == {'X-A': '1',
                                                           'X-B': '2'}

    def test_backend_overrides_merge_key_by_key(self):
        with request_context(backend={'base_url': 'https://a/'}):
            with request_context(backend={'timeout': 5}):
                assert dict(current_context().backend) == {
                    'base_url': 'https://a/', 'timeout': 5}


class TestSetContextReplaces:
    def test_it_forgets_what_came_before(self):
        # For a worker picking a job off a queue: nothing about the request
        # that enqueued it should still be in force.
        with request_context(tenant='acme', user_id='7'):
            token = set_context(RequestContext(tenant='other'))
            try:
                assert current_context().tenant == 'other'
                assert current_context().user_id is None
            finally:
                reset_context(token)

    def test_none_means_the_empty_context(self):
        token = set_context(None)
        try:
            assert current_context() is EMPTY_CONTEXT
        finally:
            reset_context(token)


class TestTheBackendKey:
    def test_a_context_without_overrides_has_a_constant_key(self):
        # This is what keeps the single cached backend of before.
        assert RequestContext().backend_key() == ''
        assert RequestContext(tenant='acme').backend_key() == ''

    def test_identity_alone_does_not_change_the_key(self):
        # A tenant that only rides along as a header does not need its own
        # connection pool.
        assert (RequestContext(tenant='a').backend_key()
                == RequestContext(tenant='b').backend_key())

    def test_different_overrides_give_different_keys(self):
        first = RequestContext(backend={'base_url': 'https://a/'})
        second = RequestContext(backend={'base_url': 'https://b/'})

        assert first.backend_key() != second.backend_key()

    def test_the_same_overrides_give_the_same_key(self):
        first = RequestContext(backend={'base_url': 'https://a/', 'timeout': 5})
        second = RequestContext(backend={'timeout': 5, 'base_url': 'https://a/'})

        assert first.backend_key() == second.backend_key()

    def test_the_key_does_not_contain_the_credentials(self):
        # It ends up in a cache that may be logged or introspected.
        secret = 'super-secret-token'
        key = RequestContext(backend={'auth_config': {'token': secret}}).backend_key()

        assert secret not in key

    def test_an_unserialisable_override_still_produces_a_key(self):
        key = RequestContext(backend={'session': object()}).backend_key()

        assert key


class TestOutboundHeaders:
    def test_an_empty_context_sends_nothing(self, settings):
        assert context_headers(settings, EMPTY_CONTEXT) == {}

    def test_identity_and_correlation_travel(self, settings):
        context = RequestContext(tenant='acme', user_id='7',
                                 correlation_id='abc')

        assert context_headers(settings, context) == {
            TENANT_HEADER: 'acme',
            USER_HEADER: '7',
            CORRELATION_HEADER: 'abc',
        }

    def test_unset_fields_send_no_header(self, settings):
        context = RequestContext(tenant='acme')

        assert context_headers(settings, context) == {TENANT_HEADER: 'acme'}

    def test_values_are_stringified(self, settings):
        context = RequestContext(user_id=7)

        assert context_headers(settings, context) == {USER_HEADER: '7'}

    def test_explicit_headers_are_included(self, settings):
        context = RequestContext(headers={'X-Region': 'eu'})

        assert context_headers(settings, context) == {'X-Region': 'eu'}

    def test_an_explicit_header_outranks_the_convenience_field(self, settings):
        # The caller named it, so they meant it.
        context = RequestContext(tenant='acme',
                                 headers={TENANT_HEADER: 'override'})

        assert context_headers(settings, context)[TENANT_HEADER] == 'override'

    def test_the_header_names_are_configurable(self):
        settings = RemoteSettings(REMOTE_MODEL_TENANT_HEADER='X-Org')
        context = RequestContext(tenant='acme')

        assert context_headers(settings, context) == {'X-Org': 'acme'}

    def test_propagation_can_be_switched_off(self):
        settings = RemoteSettings(REMOTE_MODEL_PROPAGATE_CONTEXT=False)
        context = RequestContext(tenant='acme', headers={'X-Region': 'eu'})

        assert context_headers(settings, context) == {}

    def test_it_reads_the_current_context_by_default(self, settings):
        with request_context(tenant='acme'):
            assert context_headers(settings) == {TENANT_HEADER: 'acme'}


class TestTheCaller:
    """Who called this service: verified by its door, and never sent on."""

    def test_nobody_until_a_door_says(self):
        assert current_caller() is None

    def test_a_scope_sets_it_and_restores_what_was_there(self):
        with calling_as('tienda'):
            with calling_as('backoffice'):
                assert current_caller() == 'backoffice'
            assert current_caller() == 'tienda'
        assert current_caller() is None

    @pytest.mark.parametrize('identity', [True, 7, {'sub': 'x'}, ''])
    def test_only_a_string_is_an_identity(self, identity):
        # An authenticate that answered True said "let it in", not who it
        # is: a resource that names its callers must not guess one.
        with calling_as(identity):
            assert current_caller() is None

    def test_it_never_travels_to_the_next_service(self, settings):
        # The next service's caller is this one, as its own door verifies;
        # sending ours would let any service act as the first one did.
        with calling_as('tienda'), request_context(user_id='7'):
            headers = context_headers(settings)

        assert 'tienda' not in headers.values()
