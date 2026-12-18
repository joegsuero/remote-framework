"""Credentials in a URL never reach a log record or an exception.

The library keeps its own credentials in headers. A service that takes a
token in the query string, or a redirect to a presigned URL, puts one in the
URL -- and the URL is in every debug line, every retry warning and every
connection error, which are the texts people paste into issues.
"""
import logging

import pytest
import requests
import responses
from django.test import override_settings

from remote_framework.exceptions import (
    RemoteAPIError,
    RemoteConnectionError,
    RemoteNotFound,
    SecurityError,
)
from remote_framework.logging import MASK, RedactingFilter, is_credential, redact

SECRET = 'tok-3f9a1c'
BASE = 'http://catalogo.test/api/v1'


class TestWhatIsACredential:
    @pytest.mark.parametrize('name', [
        'token', 'access_token', 'refresh-token', 'id_token', 'api_key', 'apiKey', 'API-KEY',
        'client_secret', 'password', 'db_passwd', 'signature', 'X-Amz-Signature',
        'X-Amz-Credential', 'X-Amz-Security-Token', 'sig', 'key', 'code', 'jwt', 'auth',
        'sessionid', 'private_key', 'Authorization'])
    def test_names_that_say_so_are(self, name):
        assert is_credential(name)

    @pytest.mark.parametrize('name', ['page', 'limit', 'monkey', 'nombre__icontains',
                                      'ordering', 'keyword', 'zipcode', 'author'])
    def test_names_that_do_not_are_not(self, name):
        # "key" and "code" match only whole: a filter on monkeys or zip codes
        # is left readable, or the logs stop being useful.
        assert not is_credential(name)

    def test_a_setting_adds_names(self):
        with override_settings(REMOTE_MODEL_REDACTED_QUERY_PARAMS=['tenant-pin']):
            assert is_credential('tenant_pin')
        assert not is_credential('tenant_pin')


class TestRedact:
    def test_a_credential_in_the_query_is_masked_and_the_rest_kept(self):
        url = f'{BASE}/productos/?nombre=eje&access_token={SECRET}&limit=20'

        assert redact(url) == f'{BASE}/productos/?nombre=eje&access_token={MASK}&limit=20'

    def test_a_presigned_url_loses_its_signature(self):
        url = ('https://bucket.s3.amazonaws.com/f.pdf?X-Amz-Credential=AKIA%2F2026'
               f'&X-Amz-Signature={SECRET}&X-Amz-Expires=300')

        shown = redact(url)
        assert SECRET not in shown and 'AKIA' not in shown and 'X-Amz-Expires=300' in shown

    def test_the_password_in_a_url_is_masked_and_the_user_kept(self):
        assert redact(f'redis://svc:{SECRET}@cache:6379/0') == f'redis://svc:{MASK}@cache:6379/0'

    def test_a_url_inside_a_sentence_is_redacted_where_it_stands(self):
        text = f"Network error on GET {BASE}/x/?token={SECRET}: connection refused"

        assert redact(text) == f"Network error on GET {BASE}/x/?token={MASK}: connection refused"

    def test_a_url_in_quotes_stops_at_the_quote(self):
        text = f"Blocked redirect to '{BASE}/x?sig={SECRET}' from somewhere"

        assert redact(text) == f"Blocked redirect to '{BASE}/x?sig={MASK}' from somewhere"

    @pytest.mark.parametrize('text, shown', [
        (f'?token={SECRET}.', f'?token={MASK}.'),
        (f'(see ?token={SECRET})', f'(see ?token={MASK})'),
        (f'?token=a:{SECRET}&page=1', f'?token={MASK}&page=1'),
        (f'?token=a.{SECRET}', f'?token={MASK}'),
    ])
    def test_the_value_ends_where_the_url_does(self, text, shown):
        # Punctuation that ends a sentence is not part of the token; the same
        # character inside the value is, or half a JWT would be logged.
        assert redact(text) == shown

    @pytest.mark.parametrize('prose', [
        'Pass token= to the reference, or set VAULT_TOKEN.',
        "auth_method='token' needs REMOTE_MODEL_API_TOKEN",
        'idempotency=True and signed(nonce_store=...)',
        'key=value pairs, separated by commas',
        'the service answered code=E42 and asked for page=2',
    ])
    def test_prose_is_never_touched(self, prose):
        # Only a parameter after ?, & or ; is a query parameter: an error
        # message explaining a setting has to read the same after.
        assert redact(prose) == prose

    def test_anything_that_is_not_text_is_returned_as_it_is(self):
        value = {'token': SECRET}
        assert redact(value) is value and redact(None) is None


class TestExceptions:
    def test_a_connection_error_carries_no_credential(self):
        error = RemoteConnectionError(f'Network error on GET {BASE}/x/?token={SECRET}')

        assert SECRET not in str(error) and SECRET not in repr(error)

    def test_an_answered_error_keeps_no_credential_in_its_message(self):
        error = RemoteNotFound(f'Error in RAW GET {BASE}/x/?api_key={SECRET}: 404',
                               status_code=404)

        assert SECRET not in error.message and SECRET not in str(error)
        assert isinstance(error, RemoteAPIError) and error.status_code == 404

    def test_a_blocked_redirect_does_not_repeat_its_signature(self):
        from remote_framework.security import URLValidator
        validator = URLValidator(allowed_hosts=['catalogo.test'], require_https=False,
                                 resolve_dns=False)

        with pytest.raises(SecurityError) as caught:
            validator.approve_redirect(f'http://elsewhere.test/f?X-Amz-Signature={SECRET}',
                                       from_url=f'{BASE}/x/')
        assert SECRET not in str(caught.value)


class TestTheBackend:
    """The real backend, over ``responses``: every text it produces."""

    @pytest.fixture
    def backend(self):
        from remote_framework.backends.http import HttpBackend
        return HttpBackend(base_url=BASE, max_retries=1, auth_method='none',
                           retry_backoff=0)

    @responses.activate
    def test_the_debug_log_of_a_request_has_no_credential(self, backend, caplog):
        responses.add(responses.GET, f'{BASE}/x/', json={'ok': True})

        with caplog.at_level(logging.DEBUG, logger='remote_framework'):
            backend.request('GET', f'{BASE}/x/?token={SECRET}&page=2')

        assert 'page=2' in caplog.text and SECRET not in caplog.text

    @responses.activate
    def test_a_redirect_to_a_presigned_url_is_logged_without_its_signature(
            self, backend, caplog):
        target = f'{BASE}/files/f.pdf?X-Amz-Signature={SECRET}&X-Amz-Expires=300'
        responses.add(responses.GET, f'{BASE}/x/', status=302, headers={'Location': target})
        responses.add(responses.GET, f'{BASE}/files/f.pdf', json={'ok': True})

        with caplog.at_level(logging.DEBUG, logger='remote_framework'):
            backend.request('GET', f'{BASE}/x/')

        assert 'Redirect 1' in caplog.text and 'X-Amz-Expires=300' in caplog.text
        assert SECRET not in caplog.text

    @responses.activate
    def test_a_network_failure_logs_and_raises_without_it(self, backend, caplog):
        responses.add(responses.GET, f'{BASE}/x/', body=requests.ConnectionError(
            f'Max retries exceeded with url: /api/v1/x/?token={SECRET}'))

        with caplog.at_level(logging.DEBUG, logger='remote_framework'):
            with pytest.raises(RemoteConnectionError) as caught:
                backend.request('GET', f'{BASE}/x/?token={SECRET}')

        assert 'Network error' in caplog.text and SECRET not in caplog.text
        assert SECRET not in str(caught.value)

    @responses.activate
    def test_an_error_answer_names_the_request_without_it(self, backend):
        responses.add(responses.GET, f'{BASE}/x/', status=404, json={'detail': 'no'})

        with pytest.raises(RemoteNotFound) as caught:
            backend.request('GET', f'{BASE}/x/?api_key={SECRET}')
        assert SECRET not in str(caught.value) and 'api_key=' in str(caught.value)

    @responses.activate
    def test_a_deprecated_service_is_named_by_host_never_by_userinfo(self, caplog):
        import remote_framework.backends.http as http

        class Answer:
            headers = {'deprecation': 'true'}
            url = f'https://svc:{SECRET}@legacy.test:8443/api/v1/x/'

        http._DEPRECATIONS_SEEN.discard('legacy.test:8443')
        with pytest.warns(DeprecationWarning, match='legacy.test:8443') as warned:
            http._warn_if_deprecated(Answer)
        assert SECRET not in caplog.text and SECRET not in str(warned[0].message)


class TestTheFilter:
    def test_it_redacts_the_message_and_its_arguments(self):
        record = logging.LogRecord('app', logging.INFO, __file__, 1,
                                   'calling %s with %s', (f'{BASE}/?token={SECRET}', 3), None)

        assert RedactingFilter().filter(record) is True
        assert SECRET not in record.getMessage() and record.args[1] == 3

    def test_it_redacts_mapping_arguments(self):
        record = logging.LogRecord('app', logging.INFO, __file__, 1, 'to %(url)s',
                                   None, None)
        record.args = {'url': f'{BASE}/?sig={SECRET}'}

        RedactingFilter().filter(record)
        assert SECRET not in record.getMessage()


# --- which request a line belongs to (ADR-049) -------------------------------------

def _record(message='hecho', **extra):
    record = logging.LogRecord('pedidos', logging.INFO, __file__, 1, message, None, None)
    for name, value in extra.items():
        setattr(record, name, value)
    return record


class TestContextFilter:
    def test_outside_a_request_every_field_is_none(self):
        from remote_framework.logging import CONTEXT_FIELDS, ContextFilter
        record = _record()

        assert ContextFilter().filter(record) is True
        assert {name: getattr(record, name) for name in CONTEXT_FIELDS} == dict.fromkeys(
            CONTEXT_FIELDS)

    def test_inside_a_request_it_names_the_request_the_trace_and_the_caller(self):
        from remote_framework.context import calling_as, request_context
        from remote_framework.logging import ContextFilter
        from remote_framework.observability import TraceContext, reset_trace, set_trace
        trace = TraceContext.start()
        token = set_trace(trace)
        try:
            with request_context(correlation_id='c-1', user_id='u-7'), \
                    calling_as('tienda'):
                record = _record()
                ContextFilter().filter(record)
        finally:
            reset_trace(token)

        assert (record.correlation_id, record.user_id, record.caller) == ('c-1', 'u-7',
                                                                           'tienda')
        assert (record.trace_id, record.span_id) == (trace.trace_id, trace.span_id)

    def test_a_field_the_record_already_has_is_kept(self):
        from remote_framework.logging import ContextFilter
        record = _record(correlation_id='set-by-the-app')

        ContextFilter().filter(record)

        assert record.correlation_id == 'set-by-the-app'


class TestJsonFormatter:
    def test_one_object_per_line_with_the_fields_that_are_set(self):
        import json

        from remote_framework.logging import JsonFormatter
        record = _record('pedido %s', correlation_id='c-1', trace_id=None,
                         data={'pedido': 7})
        record.args = (7,)

        line = json.loads(JsonFormatter(service='pedidos').format(record))

        assert line['message'] == 'pedido 7'
        assert (line['level'], line['logger'], line['service']) == ('INFO', 'pedidos',
                                                                    'pedidos')
        assert (line['correlation_id'], line['pedido']) == ('c-1', 7)
        assert 'trace_id' not in line
        assert line['ts'].endswith('Z')

    def test_an_exception_goes_with_its_traceback(self):
        import json
        import sys

        from remote_framework.logging import JsonFormatter
        try:
            raise ValueError('sin stock')
        except ValueError:
            record = _record()
            record.exc_info = sys.exc_info()

        assert 'ValueError: sin stock' in json.loads(JsonFormatter().format(record))[
            'exception']
