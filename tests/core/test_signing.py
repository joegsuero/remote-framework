"""HMAC signing: what is covered, what is refused, and what is remembered.

A signature says this request is the one the caller made. It does not say the
request is new -- a captured signed request stays valid forever unless
something else refuses it. That is why age and nonce are checked here as part
of verification and not as an optional extra: a verifier that only checks the
HMAC accepts replays.
"""
import pytest

from remote_framework.exceptions import ConfigurationError, SecurityError
from remote_framework.signing import (
    KEY_ID_HEADER,
    NONCE_HEADER,
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    DjangoCacheNonceStore,
    NonceStore,
    RequestSigner,
    SignatureVerifier,
    canonical_request,
    new_nonce,
    sign,
)

SECRET = 'a-shared-secret'
KEY_ID = 'orders'
PATH = '/api/internal/products/?page=2'
BODY = b'{"name": "widget"}'


class FakeClock:
    def __init__(self, now=1_700_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


def signed(clock=None, secret=SECRET, key_id=KEY_ID, method='POST', path=PATH,
           body=BODY):
    """Headers a caller would send for one request."""
    signer = RequestSigner(secret, key_id=key_id, clock=clock or FakeClock())
    return signer.headers_for(method, path, body)


def verifier(clock=None, **kwargs):
    kwargs.setdefault('keys', {KEY_ID: SECRET})
    return SignatureVerifier(clock=clock or FakeClock(), **kwargs)


class TestWhatIsCovered:
    def test_every_component_changes_the_string(self):
        base = canonical_request('POST', PATH, 1, 'n', BODY)

        assert canonical_request('PUT', PATH, 1, 'n', BODY) != base
        assert canonical_request('POST', '/other', 1, 'n', BODY) != base
        assert canonical_request('POST', PATH, 2, 'n', BODY) != base
        assert canonical_request('POST', PATH, 1, 'other', BODY) != base
        assert canonical_request('POST', PATH, 1, 'n', b'{}') != base

    def test_the_method_is_normalised(self):
        assert (canonical_request('post', PATH, 1, 'n', BODY)
                == canonical_request('POST', PATH, 1, 'n', BODY))

    def test_text_and_bytes_bodies_agree(self):
        # `requests` hands over either, depending on how the body was given.
        assert (canonical_request('POST', PATH, 1, 'n', '{"a": 1}')
                == canonical_request('POST', PATH, 1, 'n', b'{"a": 1}'))

    def test_no_body_is_still_signed(self):
        assert canonical_request('GET', PATH, 1, 'n', None)

    def test_a_streamed_body_cannot_be_signed(self):
        # Signing needs the bytes that will be sent, and a generator does not
        # have them yet. Saying so beats signing something else.
        with pytest.raises(ConfigurationError, match='streamed'):
            canonical_request('POST', PATH, 1, 'n', iter([b'chunk']))


class TestTheSignatureItself:
    def test_it_is_deterministic(self):
        assert (sign(SECRET, 'POST', PATH, 1, 'n', BODY)
                == sign(SECRET, 'POST', PATH, 1, 'n', BODY))

    def test_another_secret_produces_another_signature(self):
        assert (sign('other', 'POST', PATH, 1, 'n', BODY)
                != sign(SECRET, 'POST', PATH, 1, 'n', BODY))

    def test_nonces_do_not_repeat(self):
        assert len({new_nonce() for _ in range(500)}) == 500


class TestTheCallingSide:
    def test_it_sends_the_three_required_headers(self):
        headers = signed()

        assert headers[SIGNATURE_HEADER].startswith('v1=')
        assert headers[TIMESTAMP_HEADER]
        assert headers[NONCE_HEADER]

    def test_the_key_id_travels_when_there_is_one(self):
        assert signed()[KEY_ID_HEADER] == KEY_ID

    def test_it_is_left_out_when_there_is_not(self):
        assert KEY_ID_HEADER not in signed(key_id=None)

    def test_two_requests_get_two_nonces(self):
        assert signed()[NONCE_HEADER] != signed()[NONCE_HEADER]

    def test_signing_needs_a_secret(self):
        with pytest.raises(ConfigurationError, match='REMOTE_MODEL_SIGNING_KEY'):
            RequestSigner('')


class TestVerification:
    def test_a_good_signature_names_its_key(self):
        clock = FakeClock()

        assert verifier(clock).verify(
            'POST', PATH, signed(clock), BODY) == KEY_ID

    def test_a_changed_body_is_refused(self):
        clock = FakeClock()
        headers = signed(clock)

        with pytest.raises(SecurityError, match='does not match'):
            verifier(clock).verify('POST', PATH, headers, b'{"name": "other"}')

    def test_a_changed_path_is_refused(self):
        clock = FakeClock()
        headers = signed(clock)

        with pytest.raises(SecurityError, match='does not match'):
            verifier(clock).verify('POST', '/api/internal/admin/', headers, BODY)

    def test_a_changed_method_is_refused(self):
        clock = FakeClock()
        headers = signed(clock)

        with pytest.raises(SecurityError, match='does not match'):
            verifier(clock).verify('DELETE', PATH, headers, BODY)

    def test_another_secret_is_refused(self):
        clock = FakeClock()
        headers = signed(clock, secret='the-wrong-one')

        with pytest.raises(SecurityError, match='does not match'):
            verifier(clock).verify('POST', PATH, headers, BODY)

    @pytest.mark.parametrize('missing', [
        SIGNATURE_HEADER, TIMESTAMP_HEADER, NONCE_HEADER])
    def test_a_missing_header_is_not_a_signed_request(self, missing):
        clock = FakeClock()
        headers = signed(clock)
        del headers[missing]

        with pytest.raises(SecurityError, match='not signed'):
            verifier(clock).verify('POST', PATH, headers, BODY)

    def test_an_unknown_key_id_is_refused(self):
        clock = FakeClock()
        headers = signed(clock, key_id='someone-else')

        with pytest.raises(SecurityError, match='No signing key'):
            verifier(clock).verify('POST', PATH, headers, BODY)

    def test_a_bare_secret_is_accepted_as_the_only_key(self):
        clock = FakeClock()
        headers = signed(clock, key_id=None)

        assert SignatureVerifier(SECRET, clock=clock).verify(
            'POST', PATH, headers, BODY) is None

    def test_a_verifier_with_no_keys_is_refused(self):
        with pytest.raises(ConfigurationError, match='at least one key'):
            SignatureVerifier({})

    def test_a_nonsense_timestamp_is_refused(self):
        clock = FakeClock()
        headers = signed(clock)
        headers[TIMESTAMP_HEADER] = 'yesterday'

        with pytest.raises(SecurityError, match='not a number'):
            verifier(clock).verify('POST', PATH, headers, BODY)


class TestRotatingAKey:
    """P-20: a key id accepts two secrets while the callers move to the new one."""

    OLD = 'the-old-secret'
    NEW = 'the-new-secret'

    def test_either_secret_of_a_rotating_key_is_accepted(self):
        clock = FakeClock()
        rotating = verifier(clock, keys={KEY_ID: [self.NEW, self.OLD]})

        assert rotating.verify('POST', PATH, signed(clock, secret=self.OLD), BODY) == KEY_ID
        assert rotating.verify('POST', PATH, signed(clock, secret=self.NEW), BODY) == KEY_ID

    def test_a_tuple_works_like_a_list(self):
        clock = FakeClock()

        assert verifier(clock, keys={KEY_ID: (self.NEW, self.OLD)}).verify(
            'POST', PATH, signed(clock, secret=self.OLD), BODY) == KEY_ID

    def test_a_secret_that_is_not_on_the_list_is_still_refused(self):
        clock = FakeClock()
        rotating = verifier(clock, keys={KEY_ID: [self.NEW, self.OLD]})

        with pytest.raises(SecurityError, match='does not match'):
            rotating.verify('POST', PATH, signed(clock, secret='someone-else'), BODY)

    def test_the_secrets_of_one_key_id_do_not_sign_for_another(self):
        clock = FakeClock()
        rotating = verifier(clock, keys={KEY_ID: [self.NEW], 'billing': [self.OLD]})

        with pytest.raises(SecurityError, match='does not match'):
            rotating.verify('POST', PATH, signed(clock, secret=self.OLD), BODY)

    def test_every_secret_is_compared_even_after_a_match(self, monkeypatch):
        # How long the check takes must not say which secret signed it.
        from remote_framework import signing
        compared = []
        real = signing.hmac.compare_digest

        def counting(a, b):
            compared.append(a)
            return real(a, b)

        monkeypatch.setattr(signing.hmac, 'compare_digest', counting)
        clock = FakeClock()
        verifier(clock, keys={KEY_ID: [self.NEW, self.OLD]}).verify(
            'POST', PATH, signed(clock, secret=self.NEW), BODY)

        assert len(compared) == 2

    def test_the_identity_headers_are_vouched_for_by_either_secret(self):
        clock = FakeClock()
        rotating = verifier(clock, keys={KEY_ID: [self.NEW, self.OLD]})
        user = {'X-User-Id': '42'}
        for secret in (self.OLD, self.NEW):
            signer = RequestSigner(secret, key_id=KEY_ID, clock=clock)
            headers = {**user, **signer.headers_for('POST', PATH, BODY, user)}

            assert rotating.vouches_for(headers)

    def test_identity_headers_vouched_for_by_another_secret_are_not_believed(self):
        clock = FakeClock()
        user = {'X-User-Id': '42'}
        signer = RequestSigner('someone-else', key_id=KEY_ID, clock=clock)
        headers = {**user, **signer.headers_for('POST', PATH, BODY, user)}

        assert not verifier(clock, keys={KEY_ID: [self.NEW, self.OLD]}).vouches_for(headers)

    def test_an_empty_list_stops_the_service_at_startup(self):
        with pytest.raises(ConfigurationError, match='empty list'):
            verifier(keys={KEY_ID: []})

    def test_one_empty_secret_in_the_list_stops_the_service_at_startup(self):
        with pytest.raises(ConfigurationError, match='is empty'):
            verifier(keys={KEY_ID: [self.NEW, '']})

    def test_something_that_is_not_a_secret_is_named(self):
        with pytest.raises(ConfigurationError, match='is a int'):
            verifier(keys={KEY_ID: [self.NEW, 42]})

    def test_a_reference_in_the_list_is_read_per_request(self, monkeypatch):
        from remote_framework.secret import EnvSecret
        monkeypatch.setenv('OLD_ORDERS_KEY', self.OLD)
        clock = FakeClock()
        rotating = verifier(clock, keys={KEY_ID: [self.NEW, EnvSecret('OLD_ORDERS_KEY')]})
        monkeypatch.setenv('OLD_ORDERS_KEY', 'rotated-again')

        assert rotating.verify(
            'POST', PATH, signed(clock, secret='rotated-again'), BODY) == KEY_ID


class TestAge:
    def test_a_stale_signature_is_refused(self):
        # An old signature is still a *valid* signature, which is exactly why
        # age has to be checked separately from the HMAC.
        clock = FakeClock()
        headers = signed(clock)
        clock.now += 3600

        with pytest.raises(SecurityError, match='old'):
            verifier(clock).verify('POST', PATH, headers, BODY)

    def test_a_signature_from_the_future_is_refused(self):
        clock = FakeClock()
        headers = signed(clock)
        clock.now -= 3600

        with pytest.raises(SecurityError, match='in the future'):
            verifier(clock).verify('POST', PATH, headers, BODY)

    def test_a_small_clock_disagreement_is_tolerated(self):
        # Clocks drift in both directions, and refusing a request because the
        # caller's is two seconds fast is an outage nobody can diagnose.
        clock = FakeClock()
        headers = signed(clock)
        clock.now -= 5

        assert verifier(clock).verify('POST', PATH, headers, BODY) == KEY_ID


class TestReplay:
    def test_the_same_request_twice_is_refused(self):
        clock = FakeClock()
        headers = signed(clock)
        check = verifier(clock)
        check.verify('POST', PATH, headers, BODY)

        with pytest.raises(SecurityError, match='already been seen'):
            check.verify('POST', PATH, headers, BODY)

    def test_a_failed_signature_does_not_burn_the_nonce(self):
        # Recording the nonce before the signature verifies would let anyone
        # fill the store with unsigned garbage -- and, worse, let them refuse
        # a legitimate request by guessing its nonce first.
        clock = FakeClock()
        headers = signed(clock)
        check = verifier(clock)
        with pytest.raises(SecurityError):
            check.verify('POST', PATH, headers, b'tampered')

        assert check.verify('POST', PATH, headers, BODY) == KEY_ID

    def test_a_different_request_with_a_fresh_nonce_passes(self):
        clock = FakeClock()
        check = verifier(clock)
        check.verify('POST', PATH, signed(clock), BODY)

        assert check.verify('POST', PATH, signed(clock), BODY) == KEY_ID


class TestTheNonceStore:
    def test_a_nonce_is_new_once(self):
        store = NonceStore()

        assert store.add_if_new('n', 60) is True
        assert store.add_if_new('n', 60) is False

    def test_it_forgets_after_the_ttl(self):
        clock = FakeClock(0)
        store = NonceStore(clock=clock)
        store.add_if_new('n', 60)

        clock.now = 61

        assert store.add_if_new('n', 60) is True

    def test_a_full_store_refuses_rather_than_forgetting(self):
        # Accepting past the bound would mean dropping nonces and letting
        # replays through exactly when the process is busiest.
        store = NonceStore(max_entries=2)
        store.add_if_new('a', 60)
        store.add_if_new('b', 60)

        with pytest.raises(SecurityError, match='full'):
            store.add_if_new('c', 60)

    def test_pruning_makes_room_for_live_entries(self):
        clock = FakeClock(0)
        store = NonceStore(max_entries=4, clock=clock)
        store.add_if_new('a', 10)
        store.add_if_new('b', 10)
        clock.now = 20

        for name in ('c', 'd', 'e'):
            assert store.add_if_new(name, 10) is True


class _FakeCache:
    def __init__(self):
        self.entries = {}

    def add(self, key, value, timeout):
        if key in self.entries:
            return False
        self.entries[key] = (value, timeout)
        return True


class TestTheSharedStore:
    def test_it_uses_add_which_is_atomic(self):
        # `cache.add` fails when the key exists, in one operation. That is
        # exactly the question, and asking it in two steps would race.
        cache = _FakeCache()
        store = DjangoCacheNonceStore(cache=cache)

        assert store.add_if_new('n', 60) is True
        assert store.add_if_new('n', 60) is False

    def test_the_ttl_outlives_the_signature(self):
        cache = _FakeCache()
        DjangoCacheNonceStore(cache=cache).add_if_new('n', 60)

        assert cache.entries['remote_framework:nonce:n'][1] > 60
