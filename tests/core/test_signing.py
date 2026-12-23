"""HMAC signing: what is covered, what is refused, and what is remembered.

A signature says this request is the one the caller made. It does not say the
request is new -- a captured signed request stays valid forever unless
something else refuses it. That is why age and nonce are checked here as part
of verification and not as an optional extra: a verifier that only checks the
HMAC accepts replays.
"""
import hashlib
import hmac

import pytest

from remote_framework.exceptions import ConfigurationError, SecurityError
from remote_framework.signing import (
    COVERED_HEADERS,
    IDENTITY_HEADER,
    KEY_ID_HEADER,
    NONCE_HEADER,
    SIGNATURE_HEADER,
    SIGNATURE_V2_HEADER,
    TIMESTAMP_HEADER,
    V2_NONCE,
    DjangoCacheNonceStore,
    NonceStore,
    RequestSigner,
    SignatureVerifier,
    canonical_request,
    new_nonce,
    request_target,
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


    @pytest.mark.parametrize('moment', ['nan', 'NaN', 'inf', '-inf', '1e400'])
    def test_a_timestamp_that_is_no_moment_in_time_is_refused(self, moment):
        # Signed by somebody who holds the key: only the check on the number
        # stands between "nan" and a signature that never expires.
        headers = as_the_first_version(timestamp=moment)

        with pytest.raises(SecurityError, match=TIMESTAMP_HEADER):
            verifier().verify('POST', PATH, headers, BODY)

    @pytest.mark.parametrize('setting', ['max_age', 'future_tolerance'])
    @pytest.mark.parametrize('seconds', [float('nan'), float('inf')])
    def test_a_limit_that_would_accept_any_age_stops_the_service_at_startup(
            self, setting, seconds):
        with pytest.raises(ConfigurationError, match=setting):
            verifier(**{setting: seconds})

    @pytest.mark.parametrize('header', [SIGNATURE_HEADER, SIGNATURE_V2_HEADER])
    def test_a_signature_that_is_not_ascii_is_refused_like_any_other(self, header):
        headers = signed() if header == SIGNATURE_V2_HEADER else as_the_first_version()
        headers[header] = 'v1=\u00e9'

        with pytest.raises(SecurityError, match='does not match'):
            verifier().verify('POST', PATH, headers, BODY)

    def test_a_vouch_that_is_not_ascii_is_not_believed(self):
        clock = FakeClock()
        user = {'X-User-Id': 'ana'}
        signer = RequestSigner(SECRET, key_id=KEY_ID, clock=clock)
        headers = {**user, **signer.headers_for('POST', PATH, BODY, user),
                   IDENTITY_HEADER: 'v1=\u00e9'}

        assert not verifier(clock).vouches_for(headers)


KEY = 'Idempotency-Key'


class TestTheHeadersItCovers:
    """A write's key and its condition say what it does, as much as its body."""

    def send(self, headers, **kwargs):
        signer = RequestSigner(SECRET, key_id=KEY_ID, clock=FakeClock())
        return {**headers, **signer.headers_for('POST', PATH, BODY, headers, **kwargs)}

    def check(self, headers):
        return verifier().verify('POST', PATH, headers, BODY)

    @pytest.mark.parametrize('name', COVERED_HEADERS)
    def test_as_it_was_sent_it_verifies(self, name):
        assert self.check(self.send({name: 'a'})) == KEY_ID

    @pytest.mark.parametrize('name', COVERED_HEADERS)
    @pytest.mark.parametrize('change', [
        lambda headers, name: {**headers, name: 'b'},
        lambda headers, name: {**headers, name: ''},
        lambda headers, name: {k: v for k, v in headers.items() if k != name},
    ], ids=['changed', 'emptied', 'removed'])
    def test_changed_on_the_way_it_is_refused(self, name, change):
        with pytest.raises(SecurityError, match='does not match'):
            self.check(change(self.send({name: 'a'}), name))

    @pytest.mark.parametrize('name', COVERED_HEADERS)
    @pytest.mark.parametrize('value', ['b', ''])
    def test_added_on_the_way_it_is_refused(self, name, value):
        with pytest.raises(SecurityError, match='does not match'):
            self.check({**self.send({}), name: value})

    def test_one_moved_into_the_other_is_refused(self):
        sent = self.send({KEY: 'a'})

        with pytest.raises(SecurityError, match='does not match'):
            self.check({**{k: v for k, v in sent.items() if k != KEY}, COVERED_HEADERS[1]: 'a'})

    def test_deleting_the_signature_that_covers_them_does_not_help(self):
        # The first version is still there and still valid, and covers no
        # header: what the nonce says is what refuses this.
        sent = {**self.send({KEY: 'a'}), KEY: 'b'}
        del sent[SIGNATURE_V2_HEADER]

        with pytest.raises(SecurityError, match=SIGNATURE_V2_HEADER):
            self.check(sent)

    def test_nor_does_making_the_nonce_say_there_was_none(self):
        sent = {**self.send({KEY: 'a'}), KEY: 'b'}
        del sent[SIGNATURE_V2_HEADER]
        sent[NONCE_HEADER] = sent[NONCE_HEADER].removeprefix(V2_NONCE)

        with pytest.raises(SecurityError, match='does not match'):
            self.check(sent)

    def test_the_case_of_the_name_and_blanks_around_the_value_do_not_count(self):
        # HTTP changes the first and drops the second.
        sent = self.send({'idempotency-key': ' a\t'})
        del sent['idempotency-key']

        assert self.check({**sent, KEY: 'a'}) == KEY_ID

    def test_a_value_in_bytes_is_signed_as_it_arrives(self):
        assert self.check({**self.send({KEY: b'caf\xe9'}), KEY: 'caf\xe9'}) == KEY_ID


class TestThePathIsSignedInOneSpelling:
    """A server hands the path over decoded; the caller had sent it encoded."""

    @pytest.mark.parametrize('sent, received', [
        ('/v1/products/DRILL%208mm/', '/v1/products/DRILL 8mm/'),
        ('/v1/products/caf%C3%A9/', '/v1/products/caf\u00e9/'),
        ('/v1/products/a%3Ab/', '/v1/products/a:b/'),
        ('/v1/products/a@b.com/', '/v1/products/a@b.com/'),
        ('/v1/products/a%3Ab@c%20d/', '/v1/products/a:b@c d/'),
        ('/v1/products/100%25/', '/v1/products/100%/'),
        ('/v1/products/%2541/', '/v1/products/%41/'),
        ('/v1/products/%3F%23/', '/v1/products/?#/'),
        ('', '/'),
    ])
    @pytest.mark.parametrize('query', ['', 'name=a%20b&x=%3F'])
    def test_it_verifies_from_the_path_the_server_decoded(self, sent, received, query):
        headers = signed(path=f'{sent}?{query}' if query else sent)

        assert verifier().verify(
            'POST', request_target(received, query), headers, BODY) == KEY_ID

    def test_part_of_the_path_does_not_pass_for_the_query_string(self):
        headers = signed(path='/v1/products/?page=1')

        with pytest.raises(SecurityError, match='does not match'):
            verifier().verify('POST', request_target('/v1/products/?page=1'), headers, BODY)

    def test_nor_does_it_for_a_caller_on_the_first_version(self):
        headers = as_the_first_version(path='/v1/products/?page=1')

        with pytest.raises(SecurityError, match='does not match'):
            verifier().verify('POST', request_target('/v1/products/?page=1'), headers, BODY)

    def test_the_query_string_is_signed_as_it_is(self):
        # "a%2Cb" is one value and "a,b" may be two: it is not respelled.
        headers = signed(path='/v1/products/?in=a%2Cb')

        with pytest.raises(SecurityError, match='does not match'):
            verifier().verify('POST', '/v1/products/?in=a,b', headers, BODY)


def as_the_first_version(path=PATH, timestamp=1_700_000_000, nonce='bm9uY2U'):
    """What a caller that has not been upgraded sends, written out: its string is
    a protocol with services already running, whatever this library does next."""
    material = '\n'.join(('remote-framework-v1', 'POST', path, str(timestamp), nonce,
                          hashlib.sha256(BODY).hexdigest()))
    digest = hmac.new(SECRET.encode(), material.encode(), hashlib.sha256).hexdigest()
    return {'X-Signature': f'v1={digest}', 'X-Signature-Timestamp': str(timestamp),
            'X-Signature-Nonce': nonce, 'X-Signature-Key-Id': KEY_ID}


class TestACallerAndAServiceOnDifferentVersions:
    """Two services are never upgraded in the same instant."""

    def test_a_caller_on_the_first_version_is_still_served(self):
        assert verifier().verify('POST', PATH, as_the_first_version(), BODY) == KEY_ID

    def test_its_idempotency_key_is_taken_though_nothing_vouches_for_it(self):
        headers = {**as_the_first_version(), KEY: 'a'}

        assert verifier().verify('POST', PATH, headers, BODY) == KEY_ID

    @pytest.mark.parametrize('sent, received', [
        ('/v1/products/DRILL%208mm/', '/v1/products/DRILL 8mm/'),
        ('/v1/products/a@b.com/', '/v1/products/a@b.com/'),
        ('/v1/products/a@b%20c/', '/v1/products/a@b c/'),
    ])
    def test_its_path_verifies_however_requests_spelled_it(self, sent, received):
        assert verifier().verify('POST', request_target(received),
                                 as_the_first_version(path=sent), BODY) == KEY_ID

    def test_a_service_on_the_first_version_takes_what_this_one_sends(self):
        # Exactly what that verifier computes, from the headers it knows.
        headers = signed()

        assert headers[SIGNATURE_HEADER] == as_the_first_version(
            timestamp=headers[TIMESTAMP_HEADER], nonce=headers[NONCE_HEADER])[SIGNATURE_HEADER]


class TestRotatingAKey:
    """A key id accepts two secrets while the callers move to the new one."""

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
