"""The rules every framework applies to an inbound request, tested once.

Django's middlewares, the ASGI and WSGI ones and the contract doors are thin
adapters over these; their own tests check that each adapter reaches them.
"""
import pytest
from django.test import override_settings

from remote_framework import inbound
from remote_framework.context import current_context, request_context
from remote_framework.exceptions import ConfigurationError
from remote_framework.handler import HandlerError
from remote_framework.serving import Headers
from remote_framework.signing import RequestSigner

KEYS = {'pedidos': 's3cret'}


def headers(**pairs):
    return Headers((name.replace('_', '-'), value) for name, value in pairs.items())


class TestTheDeadline:
    def test_with_no_header_and_no_ceiling_there_is_none(self):
        assert inbound.deadline_for(headers()) is None

    def test_the_callers_budget_is_adopted(self):
        budget = inbound.deadline_for(headers(X_Request_Deadline_Ms='2000'))

        assert budget.remaining() == pytest.approx(2.0, abs=0.1)

    @override_settings(REMOTE_MODEL_DEADLINE=10.0)
    def test_a_caller_cannot_inflate_the_local_ceiling(self):
        # On an untrusted edge the header is a client-supplied number.
        budget = inbound.deadline_for(headers(X_Request_Deadline_Ms='900000'))

        assert budget.remaining() == pytest.approx(10.0, abs=0.1)

    @override_settings(REMOTE_MODEL_DEADLINE=10.0)
    def test_a_tighter_caller_wins_over_the_ceiling(self):
        budget = inbound.deadline_for(headers(X_Request_Deadline_Ms='2000'))

        assert budget.remaining() == pytest.approx(2.0, abs=0.1)

    def test_junk_is_ignored_rather_than_refused(self):
        assert inbound.deadline_for(headers(X_Request_Deadline_Ms='soon')) is None

    @override_settings(REMOTE_MODEL_DEADLINE=10.0)
    def test_a_budget_that_is_not_a_number_does_not_lift_the_ceiling(self):
        # "nan" is less than nothing and more than nothing: taken as a number,
        # it won over the ceiling and never ran out.
        budget = inbound.deadline_for(headers(X_Request_Deadline_Ms='nan'))

        assert budget.remaining() == pytest.approx(10.0, abs=0.1)

    @override_settings(REMOTE_MODEL_DEADLINE_HEADER='X-Budget-Ms')
    def test_the_header_name_is_configurable(self):
        budget = inbound.deadline_for(headers(X_Budget_Ms='1500'))

        assert budget.remaining() == pytest.approx(1.5, abs=0.1)


class TestTheRequestContext:
    def test_the_correlation_id_is_adopted(self):
        assert inbound.context_for(headers(X_Correlation_Id='abc')).correlation_id == 'abc'

    def test_a_missing_correlation_id_is_generated(self):
        assert len(inbound.context_for(headers()).correlation_id) == 32

    def test_a_missing_correlation_id_keeps_the_one_already_in_force(self):
        # A context middleware in front of a door generated it for this very
        # request and echoes it: a second one would tag the handler's logs
        # with an id the caller is never told.
        with request_context(correlation_id='from-the-middleware'):
            assert inbound.context_for(headers()).correlation_id == 'from-the-middleware'
            assert inbound.context_for(headers(X_Correlation_Id='abc')).correlation_id == 'abc'

    def test_identity_headers_are_not_believed_by_default(self):
        # X-User-Id: 1 is an impersonation primitive for any service that
        # takes it at face value.
        context = inbound.context_for(headers(X_User_Id='1', X_Tenant_Id='acme'))

        assert context.user_id is None and context.tenant is None

    @override_settings(REMOTE_MODEL_TRUST_IDENTITY_HEADERS=True)
    def test_identity_headers_are_believed_when_a_gateway_vouches_for_them(self):
        context = inbound.context_for(headers(X_User_Id='1', X_Tenant_Id='acme'))

        assert context.user_id == '1' and context.tenant == 'acme'

    @override_settings(REMOTE_MODEL_TRUST_IDENTITY_HEADERS=True)
    def test_what_this_process_authenticated_wins_over_a_header(self):
        context = inbound.context_for(headers(X_User_Id='1'), user_id='pedidos')

        assert context.user_id == 'pedidos'

    def test_it_merges_over_the_context_in_force(self):
        with request_context(tenant='acme'):
            context = inbound.context_for(headers())

        assert context.tenant == 'acme'

    def test_serving_installs_it_and_puts_back_what_was_there(self):
        context = inbound.context_for(headers(X_Correlation_Id='abc'))
        with inbound.serving(context, headers()):
            assert current_context().correlation_id == 'abc'

        assert current_context().correlation_id is None


class Unreachable:
    """A shared nonce store that cannot answer, as Redis does when it is down."""

    def add_if_new(self, nonce, ttl):
        class Down(HandlerError):
            status = 503
        raise Down('The replay store did not answer.')


class TestTheSignatureGate:
    def signed(self, path='/api/x/', body=b'{}', secret='s3cret'):
        return Headers(RequestSigner(secret, key_id='pedidos').headers_for('POST', path, body).items())

    def test_with_no_keys_it_refuses_to_start_and_names_who_installed_it(self):
        # A signature check that silently does not run is worse than none.
        with pytest.raises(ConfigurationError, match='SomeMiddleware is installed'):
            inbound.SignatureGate('SomeMiddleware')

    @override_settings(REMOTE_MODEL_SIGNING_KEYS=KEYS)
    def test_every_path_is_covered_unless_prefixes_say_otherwise(self):
        assert inbound.SignatureGate().applies_to('/anything/')

    @override_settings(REMOTE_MODEL_SIGNING_KEYS=KEYS,
                       REMOTE_MODEL_SIGNATURE_REQUIRED_PREFIXES=['/api/'])
    def test_prefixes_narrow_it(self):
        gate = inbound.SignatureGate()

        assert gate.applies_to('/api/x/') and not gate.applies_to('/health')

    @override_settings(REMOTE_MODEL_SIGNING_KEYS=KEYS)
    def test_a_good_signature_gives_the_key_id(self):
        gate = inbound.SignatureGate()

        assert gate.check('POST', '/api/x/', '/api/x/', self.signed(), b'{}') == \
            ('pedidos', None)

    @override_settings(REMOTE_MODEL_SIGNING_KEYS=KEYS)
    def test_a_replay_is_a_401(self):
        gate = inbound.SignatureGate()
        sent = self.signed()
        gate.check('POST', '/api/x/', '/api/x/', sent, b'{}')

        signed_by, (status, body, _) = gate.check('POST', '/api/x/', '/api/x/', sent, b'{}')
        assert signed_by is None and status == 401 and 'already been seen' in body['detail']

    @override_settings(REMOTE_MODEL_SIGNING_KEYS=KEYS)
    def test_a_body_other_than_the_signed_one_is_a_401(self):
        gate = inbound.SignatureGate()

        _, (status, _, _) = gate.check('POST', '/api/x/', '/api/x/', self.signed(), b'{"a":1}')
        assert status == 401

    @override_settings(REMOTE_MODEL_SIGNING_KEYS=KEYS)
    def test_a_nonce_store_that_cannot_answer_refuses_with_its_status(self):
        # Not a 500, and not a request served without the replay check.
        gate = inbound.SignatureGate()
        gate.verifier.nonce_store = Unreachable()

        _, (status, body, _) = gate.check('POST', '/api/x/', '/api/x/', self.signed(), b'{}')
        assert status == 503 and 'did not answer' in body['detail']

    @override_settings(REMOTE_MODEL_SIGNING_KEYS=KEYS)
    def test_its_redis_failing_is_marked_as_a_dependency(self):
        # The caller's breaker must not count Redis being down against
        # a service that is up.
        from remote_framework.redis import SharedStoreUnavailable

        class Down:
            def add_if_new(self, nonce, ttl):
                raise SharedStoreUnavailable('The replay store did not answer.')

        gate = inbound.SignatureGate()
        gate.verifier.nonce_store = Down()
        _, (status, _, headers) = gate.check('POST', '/api/x/', '/api/x/', self.signed(), b'{}')
        assert status == 503 and headers == [('X-Remote-Dependency', 'failed')]


class TestAnsweringForAnotherService:
    def test_an_error_that_is_not_another_services_has_no_answer(self):
        assert inbound.remote_error_answer(ValueError('ours')) is None

    def test_the_most_specific_kind_answers(self):
        # RemoteUnavailable is a RemoteAPIError too: first match would make
        # an outage a 502, the caller of this service's fault.
        from remote_framework.exceptions import RemoteUnavailable
        assert inbound.remote_error_answer(RemoteUnavailable('down', 503))[0] == 503

    @pytest.mark.parametrize('wait, header', [(None, None), (0.2, '1'), (6.1, '7')])
    @pytest.mark.parametrize('error', ['RemoteRateLimited', 'RemoteUnavailable', 'CircuitOpen'])
    def test_a_wait_the_other_service_asked_for_is_passed_on(self, error, wait, header):
        from remote_framework import exceptions, resilience
        kind = getattr(exceptions, error, None) or getattr(resilience, error)

        status, body, headers = inbound.remote_error_answer(kind('no', retry_after=wait))

        assert status == 503
        assert dict(headers).get('Retry-After') == header
        assert dict(headers)['X-Remote-Dependency'] == 'failed'
        assert 'depends on' in body['detail']
