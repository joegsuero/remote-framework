"""Secret references: where they read from, what they cache, what they never say.

The ordering of the classes is the ordering of what matters. A reference that
leaked its value into a log line would make everything else here pointless,
so that comes first. Then the failure behaviour, because a secret store that
goes down must not take every service reading from it down too. Then each
source.
"""
import json
import logging
import pickle
import sys

import pytest
import responses
from responses import matchers

from remote_framework.config import RemoteSettings
from remote_framework.exceptions import ConfigurationError
from remote_framework.secret import (
    RETRY_AFTER_FAILURE,
    AWSSecret,
    EnvSecret,
    FileSecret,
    SecretRef,
    VaultSecret,
    is_ref,
    references_in,
    reveal,
)

SECRET = 'the-actual-secret-value-nobody-may-see'
VAULT = 'https://vault.test:8200'


class FakeClock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


class Flaky(SecretRef):
    """A source that answers from a script, for the failure paths."""

    ttl = 60.0

    def __init__(self, *answers, **kwargs):
        super().__init__(**kwargs)
        self.answers = list(answers)
        self.calls = 0

    def fetch(self):
        self.calls += 1
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def describe(self):
        return 'a scripted source'


# --- THE PART THAT MATTERS MOST ---------------------------------------------

class TestNothingLeaks:
    @pytest.fixture
    def resolved_refs(self, monkeypatch, tmp_path):
        monkeypatch.setenv('SIGNING_KEY', SECRET)
        path = tmp_path / 'key'
        path.write_text(SECRET, encoding='utf-8')
        refs = [EnvSecret('SIGNING_KEY'), FileSecret(path),
                AWSSecret('orders', client=_FakeAWS(SECRET))]
        for ref in refs:
            assert ref.resolve() == SECRET
        return refs

    def test_repr_names_the_source_and_never_the_value(self, resolved_refs):
        for ref in resolved_refs:
            assert SECRET not in repr(ref)

    def test_an_fstring_that_reaches_a_reference_gets_no_value(
            self, resolved_refs):
        for ref in resolved_refs:
            assert SECRET not in f'{ref}'

    def test_a_reference_cannot_be_pickled(self, resolved_refs):
        # A pickle would carry the cached value to wherever it is sent.
        for ref in resolved_refs:
            with pytest.raises(TypeError, match='cannot be pickled'):
                pickle.dumps(ref)

    @responses.activate
    def test_a_vault_error_never_quotes_the_response(self):
        responses.add(responses.GET, f'{VAULT}/v1/secret/data/orders',
                      status=500, body=f'internal error near {SECRET}')
        ref = VaultSecret('orders', key='k', address=VAULT, token='t')

        with pytest.raises(ConfigurationError) as caught:
            ref.resolve()

        assert SECRET not in str(caught.value)
        assert '500' in str(caught.value)

    def test_the_failure_message_names_the_reference(self):
        with pytest.raises(ConfigurationError,
                           match="environment variable 'NOT_SET_ANYWHERE'"):
            EnvSecret('NOT_SET_ANYWHERE').resolve()


# --- CACHING AND FAILURE ----------------------------------------------------

class TestCaching:
    def test_a_value_is_reused_within_its_ttl(self):
        clock = FakeClock()
        ref = Flaky('one', 'two', clock=clock)

        assert ref.resolve() == 'one'
        clock.now += 59

        assert ref.resolve() == 'one'
        assert ref.calls == 1

    def test_it_is_read_again_once_the_ttl_is_gone(self):
        clock = FakeClock()
        ref = Flaky('one', 'two', clock=clock)
        ref.resolve()
        clock.now += 61

        assert ref.resolve() == 'two'

    def test_invalidate_forces_a_read(self):
        ref = Flaky('one', 'two', clock=FakeClock())
        ref.resolve()

        ref.invalidate()

        assert ref.resolve() == 'two'

    def test_a_first_read_that_fails_is_a_configuration_error(self):
        # It happens while a backend or the middleware is being built, which
        # is where a misconfiguration can still be read as one.
        ref = Flaky(LookupError('the store is down'), clock=FakeClock())

        with pytest.raises(ConfigurationError, match='the store is down'):
            ref.resolve()

    def test_an_empty_value_is_not_a_secret(self):
        with pytest.raises(ConfigurationError, match='empty'):
            Flaky('', clock=FakeClock()).resolve()


class TestAStoreThatGoesDown:
    """An outage of the secret store must not become an outage of the service."""

    def test_the_last_good_value_keeps_being_served(self, caplog):
        clock = FakeClock()
        ref = Flaky('good', LookupError('down'), clock=clock)
        ref.resolve()
        clock.now += 61

        with caplog.at_level(logging.WARNING, logger='remote_framework.secret'):
            assert ref.resolve() == 'good'

        assert 'still using the value read earlier' in caplog.text
        assert 'a scripted source' in caplog.text

    def test_it_backs_off_instead_of_asking_on_every_request(self):
        clock = FakeClock()
        ref = Flaky('good', LookupError('down'), 'fresh', clock=clock)
        ref.resolve()
        clock.now += 61
        ref.resolve()                      # fails, serves 'good'

        clock.now += RETRY_AFTER_FAILURE - 1
        assert ref.resolve() == 'good'
        assert ref.calls == 2

        clock.now += 2
        assert ref.resolve() == 'fresh'

    def test_even_a_read_every_time_source_backs_off(self, monkeypatch):
        # ttl=0 means "read every time" while the source works. After a
        # failure it must not mean "hammer the dead source on every call".
        clock = FakeClock()
        ref = Flaky('good', LookupError('down'), 'x', ttl=0, clock=clock)
        ref.resolve()
        ref.resolve()                      # fails

        assert ref.resolve() == 'good'
        assert ref.calls == 2


class TestSingleFlight:
    def test_a_holder_of_a_usable_value_does_not_wait_for_a_refresh(self):
        # Queueing a request behind a network call to replace a secret that
        # still works trades a theoretical outage for a real one.
        clock = FakeClock()
        ref = Flaky('old', 'new', clock=clock)
        ref.resolve()
        clock.now += 61

        ref._lock.acquire()                # another thread is refreshing
        try:
            assert ref.resolve() == 'old'
        finally:
            ref._lock.release()
        assert ref.calls == 1


# --- THE SOURCES ------------------------------------------------------------

class TestEnvSecret:
    def test_it_reads_the_variable(self, monkeypatch):
        monkeypatch.setenv('CATALOG_TOKEN', 'abc')

        assert EnvSecret('CATALOG_TOKEN').resolve() == 'abc'

    def test_it_reads_it_every_time(self, monkeypatch):
        ref = EnvSecret('CATALOG_TOKEN')
        monkeypatch.setenv('CATALOG_TOKEN', 'abc')
        ref.resolve()
        monkeypatch.setenv('CATALOG_TOKEN', 'def')

        assert ref.resolve() == 'def'

    def test_an_unset_variable_says_so(self, monkeypatch):
        monkeypatch.delenv('CATALOG_TOKEN', raising=False)

        with pytest.raises(ConfigurationError, match='not set'):
            EnvSecret('CATALOG_TOKEN').resolve()

    def test_a_name_is_required(self):
        with pytest.raises(ConfigurationError):
            EnvSecret('')


class TestFileSecret:
    def test_a_trailing_newline_is_not_part_of_the_secret(self, tmp_path):
        # `echo secret > file` leaves one, and a key with a newline on the end
        # is a different key that fails to verify for no visible reason.
        path = tmp_path / 'key'
        path.write_bytes(b'abc\r\n')

        assert FileSecret(path).resolve() == 'abc'

    def test_other_whitespace_is_kept(self, tmp_path):
        path = tmp_path / 'key'
        path.write_text(' a b ', encoding='utf-8')

        assert FileSecret(path).resolve() == ' a b '

    def test_a_rewritten_file_is_picked_up_after_the_ttl(self, tmp_path):
        clock = FakeClock()
        path = tmp_path / 'key'
        path.write_text('first', encoding='utf-8')
        ref = FileSecret(path, clock=clock)
        ref.resolve()
        path.write_text('second', encoding='utf-8')

        assert ref.resolve() == 'first'
        clock.now += ref.ttl + 1
        assert ref.resolve() == 'second'

    def test_a_missing_file_names_the_path(self, tmp_path):
        with pytest.raises(ConfigurationError, match='nope'):
            FileSecret(tmp_path / 'nope').resolve()


class TestVaultSecret:
    URL = f'{VAULT}/v1/secret/data/orders/signing'

    def ref(self, **kwargs):
        kwargs.setdefault('address', VAULT)
        kwargs.setdefault('token', 'vault-token')
        return VaultSecret('orders/signing', key='current', **kwargs)

    @responses.activate
    def test_it_reads_a_kv2_secret_with_the_token(self):
        responses.add(
            responses.GET, self.URL,
            json={'data': {'data': {'current': SECRET}}},
            match=[matchers.header_matcher({'X-Vault-Token': 'vault-token'})])

        assert self.ref().resolve() == SECRET

    @responses.activate
    def test_kv1_has_no_data_segment(self):
        responses.add(responses.GET, f'{VAULT}/v1/kv/orders/signing',
                      json={'data': {'current': SECRET}})

        assert self.ref(mount='kv', kv_version=1).resolve() == SECRET

    @responses.activate
    def test_a_namespace_travels_as_a_header(self):
        responses.add(
            responses.GET, self.URL,
            json={'data': {'data': {'current': SECRET}}},
            match=[matchers.header_matcher({'X-Vault-Namespace': 'team-a'})])

        assert self.ref(namespace='team-a').resolve() == SECRET

    @responses.activate
    def test_address_and_token_default_to_the_vault_environment(
            self, monkeypatch):
        monkeypatch.setenv('VAULT_ADDR', VAULT)
        monkeypatch.setenv('VAULT_TOKEN', 'from-env')
        responses.add(
            responses.GET, self.URL,
            json={'data': {'data': {'current': SECRET}}},
            match=[matchers.header_matcher({'X-Vault-Token': 'from-env'})])

        assert VaultSecret('orders/signing', key='current').resolve() == SECRET

    @responses.activate
    def test_the_token_may_itself_be_a_reference(self, tmp_path):
        # How a Vault Agent sink is read.
        sink = tmp_path / '.vault-token'
        sink.write_text('from-agent\n', encoding='utf-8')
        responses.add(
            responses.GET, self.URL,
            json={'data': {'data': {'current': SECRET}}},
            match=[matchers.header_matcher({'X-Vault-Token': 'from-agent'})])

        assert self.ref(token=FileSecret(sink)).resolve() == SECRET

    def test_no_address_is_a_clear_error(self, monkeypatch):
        monkeypatch.delenv('VAULT_ADDR', raising=False)

        with pytest.raises(ConfigurationError, match='VAULT_ADDR'):
            VaultSecret('orders', key='k', token='t').resolve()

    def test_no_token_is_a_clear_error(self, monkeypatch):
        monkeypatch.delenv('VAULT_TOKEN', raising=False)

        with pytest.raises(ConfigurationError, match='VAULT_TOKEN'):
            VaultSecret('orders', key='k', address=VAULT).resolve()

    @pytest.mark.parametrize('status, message', [
        (403, 'refused the token'),
        (404, 'no secret at that path'),
        (503, 'answered 503'),
    ])
    @responses.activate
    def test_each_refusal_says_what_happened(self, status, message):
        responses.add(responses.GET, self.URL, status=status, json={})

        with pytest.raises(ConfigurationError, match=message):
            self.ref().resolve()

    @responses.activate
    def test_a_missing_key_is_named(self):
        responses.add(responses.GET, self.URL,
                      json={'data': {'data': {'previous': 'x'}}})

        with pytest.raises(ConfigurationError, match="no key 'current'"):
            self.ref().resolve()

    @responses.activate
    def test_an_unreachable_vault_is_reported_without_the_token(self):
        from requests.exceptions import ConnectionError as RequestsConnError
        responses.add(responses.GET, self.URL,
                      body=RequestsConnError('refused'))

        with pytest.raises(ConfigurationError) as caught:
            self.ref(token='a-vault-token-value').resolve()

        assert 'did not answer' in str(caught.value)
        assert 'a-vault-token-value' not in str(caught.value)

    def test_kv_version_is_checked(self):
        with pytest.raises(ConfigurationError, match='kv_version'):
            VaultSecret('orders', key='k', kv_version=3)


class _FakeAWS:
    """Stands in for a boto3 Secrets Manager client."""

    def __init__(self, secret_string=None, error=None, binary=False):
        self.secret_string = secret_string
        self.error = error
        self.binary = binary
        self.asked_for = None

    def get_secret_value(self, SecretId):
        self.asked_for = SecretId
        if self.error:
            raise self.error
        if self.binary:
            return {'SecretBinary': b'\x00'}
        return {'SecretString': self.secret_string}


class _ClientError(Exception):
    def __init__(self, code):
        super().__init__(f'An error occurred ({code})')
        self.response = {'Error': {'Code': code}}


class TestAWSSecret:
    def test_a_plain_string_secret(self):
        client = _FakeAWS(SECRET)

        assert AWSSecret('prod/orders', client=client).resolve() == SECRET
        assert client.asked_for == 'prod/orders'

    def test_one_field_of_a_json_secret(self):
        client = _FakeAWS(json.dumps({'signing': SECRET, 'other': 'x'}))

        assert AWSSecret('prod/orders', key='signing',
                         client=client).resolve() == SECRET

    def test_a_missing_field_is_named(self):
        client = _FakeAWS(json.dumps({'other': 'x'}))

        with pytest.raises(ConfigurationError, match="no key 'signing'"):
            AWSSecret('prod/orders', key='signing', client=client).resolve()

    def test_a_key_on_a_secret_that_is_not_json(self):
        with pytest.raises(ConfigurationError, match='not JSON'):
            AWSSecret('prod/orders', key='signing',
                      client=_FakeAWS('plain')).resolve()

    def test_a_binary_secret_is_refused(self):
        with pytest.raises(ConfigurationError, match='binary'):
            AWSSecret('prod/orders', client=_FakeAWS(binary=True)).resolve()

    def test_an_aws_refusal_reports_its_code(self):
        client = _FakeAWS(error=_ClientError('AccessDeniedException'))

        with pytest.raises(ConfigurationError, match='AccessDeniedException'):
            AWSSecret('prod/orders', client=client).resolve()

    def test_without_boto3_it_says_how_to_get_it(self, monkeypatch):
        # Imported only when first read, so a settings module that mentions
        # AWS still imports -- and `remote doctor` can say what is missing.
        monkeypatch.setitem(sys.modules, 'boto3', None)

        with pytest.raises(ConfigurationError,
                           match=r'remote-framework\[aws\]'):
            AWSSecret('prod/orders').resolve()


# --- THE REST OF THE LIBRARY ------------------------------------------------

class TestReveal:
    def test_a_plain_value_passes_through(self):
        assert reveal('literal') == 'literal'
        assert reveal(None) is None

    def test_a_mapping_is_resolved_one_level_down(self, monkeypatch):
        monkeypatch.setenv('BILLING_KEY', 'b')

        assert reveal({'billing': EnvSecret('BILLING_KEY'), 'orders': 'o'}) \
            == {'billing': 'b', 'orders': 'o'}

    def test_a_list_in_the_mapping_is_resolved_item_by_item(self, monkeypatch):
        # A signing key being rotated is a list of secrets (P-20).
        monkeypatch.setenv('OLD_KEY', 'old')

        assert reveal({'orders': ['new', EnvSecret('OLD_KEY')], 'billing': 'b'}) \
            == {'orders': ['new', 'old'], 'billing': 'b'}
        assert references_in({'orders': ('new', EnvSecret('OLD_KEY'))}) != []

    def test_a_mapping_without_references_is_not_copied(self):
        mapping = {'a': 'b'}

        assert reveal(mapping) is mapping

    def test_references_are_found_where_reveal_looks(self):
        ref = EnvSecret('X')

        assert references_in(ref) == [ref]
        assert references_in({'a': ref, 'b': 'c'}) == [ref]
        assert references_in('literal') == []
        assert is_ref(ref) and not is_ref('literal')


class TestSettings:
    def test_get_value_resolves_a_reference(self, monkeypatch):
        monkeypatch.setenv('ORDERS_KEY', 'k')
        settings = RemoteSettings(REMOTE_MODEL_SIGNING_KEY=EnvSecret('ORDERS_KEY'))

        assert settings.get_value('REMOTE_MODEL_SIGNING_KEY') == 'k'

    def test_get_raw_leaves_it_alone(self):
        # What `remote doctor` reads, so auditing never triggers a fetch.
        ref = EnvSecret('ORDERS_KEY')
        settings = RemoteSettings(REMOTE_MODEL_SIGNING_KEY=ref)

        assert settings.get_raw('REMOTE_MODEL_SIGNING_KEY') is ref

    def test_the_django_backed_settings_do_the_same(self, monkeypatch, settings):
        from remote_framework.config import SETTINGS
        monkeypatch.setenv('ORDERS_KEY', 'k')
        ref = EnvSecret('ORDERS_KEY')
        settings.REMOTE_MODEL_SIGNING_KEY = ref

        assert SETTINGS.get_value('REMOTE_MODEL_SIGNING_KEY') == 'k'
        assert SETTINGS.REMOTE_MODEL_SIGNING_KEY == 'k'
        assert SETTINGS.get_raw('REMOTE_MODEL_SIGNING_KEY') is ref
