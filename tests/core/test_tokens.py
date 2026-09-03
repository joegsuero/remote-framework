"""Service tokens: what is read from them, and what is refused.

The three things that make a short-lived token better than a long-lived secret
rather than just more work: it is checked against an audience before it is
sent, it is replaced before it expires rather than after, and exactly one
thread replaces it.
"""
import base64
import json
import threading
import time

import pytest

from remote_framework.exceptions import ConfigurationError, SecurityError
from remote_framework.tokens import (
    CallableTokenSource,
    FileTokenSource,
    ServiceToken,
    TokenManager,
    build_source,
    claims_of,
)

AUDIENCE = 'catalog'


def jwt_like(**claims):
    """A JWT-shaped string. The signature is decorative — nothing checks it."""
    def segment(payload):
        raw = json.dumps(payload).encode()
        return base64.urlsafe_b64encode(raw).rstrip(b'=').decode()

    return f"{segment({'alg': 'HS256'})}.{segment(claims)}.not-a-signature"


class FakeClock:
    def __init__(self, now=1_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


class CountingSource:
    """Hands out a fresh token and counts how often it was asked."""

    name = 'counting'

    def __init__(self, clock=None, lifetime=300, audience=AUDIENCE, delay=0):
        self.calls = 0
        self._clock = clock or time.time
        self._lifetime = lifetime
        self._audience = audience
        self._delay = delay

    def fetch(self):
        self.calls += 1
        if self._delay:
            time.sleep(self._delay)
        return ServiceToken.parse(jwt_like(
            aud=self._audience, exp=self._clock() + self._lifetime,
            sub=f'token-{self.calls}'))


class TestReadingClaims:
    def test_a_jwt_yields_its_payload(self):
        assert claims_of(jwt_like(aud=AUDIENCE, exp=42))['aud'] == AUDIENCE

    @pytest.mark.parametrize('value', [
        'an-opaque-token',            # not a JWT, and that is allowed
        'only.two',
        'a.b.c.d',
        'x.!!!not-base64!!!.y',
        None,
        1234,
    ])
    def test_anything_else_simply_says_nothing(self, value):
        # An opaque token is not an error. It just carries no claims, so its
        # lifetime has to come from whoever issued it.
        assert claims_of(value) is None

    def test_a_payload_that_is_not_an_object_says_nothing(self):
        encoded = base64.urlsafe_b64encode(b'"just a string"').rstrip(b'=').decode()

        assert claims_of(f'a.{encoded}.c') is None


class TestWhatATokenKnowsAboutItself:
    def test_it_reads_the_claims_it_needs(self):
        token = ServiceToken.parse(jwt_like(
            aud=AUDIENCE, exp=99, nbf=10, iss='spire', sub='orders'))

        assert token.audience == (AUDIENCE,)
        assert token.expires_at == 99
        assert token.not_before == 10
        assert token.issuer == 'spire'
        assert token.subject == 'orders'

    def test_a_list_audience_is_read_whole(self):
        token = ServiceToken.parse(jwt_like(aud=[AUDIENCE, 'billing']))

        assert token.audience == (AUDIENCE, 'billing')

    def test_an_explicit_expiry_wins_over_the_claim(self):
        # An issuer that answered with `expires_in` knows better than a claim
        # this side cannot verify.
        token = ServiceToken.parse(jwt_like(exp=1), expires_at=5000)

        assert token.expires_at == 5000

    def test_an_opaque_token_is_usable_and_says_nothing(self):
        token = ServiceToken.parse('opaque-token', expires_at=5000)

        assert token.value == 'opaque-token'
        assert token.audience == ()
        assert token.expires_at == 5000

    def test_surrounding_whitespace_is_stripped(self):
        # A token file written by a platform ends with a newline more often
        # than not, and a header with a trailing newline is not a header.
        assert ServiceToken.parse('  abc\n').value == 'abc'

    def test_an_empty_token_is_refused(self):
        with pytest.raises(ConfigurationError):
            ServiceToken('')

    def test_the_repr_does_not_leak_the_token(self):
        # A repr ends up in logs and in tracebacks, and this one holds a
        # credential.
        token = ServiceToken.parse(jwt_like(aud=AUDIENCE), expires_at=1)

        assert 'not-a-signature' not in repr(token)


class TestLifetime:
    def test_an_unknown_expiry_never_expires(self):
        assert ServiceToken('opaque').expired(now=10 ** 12) is False

    def test_expiry_is_read_against_the_clock(self):
        token = ServiceToken('x', expires_at=100)

        assert token.expired(now=99) is False
        assert token.expired(now=100) is True

    def test_leeway_makes_it_stale_early(self):
        # Refreshing after expiry guarantees a window of failures on every
        # rotation. Refreshing before it does not.
        token = ServiceToken('x', expires_at=100)

        assert token.expires_within(30, now=69) is False
        assert token.expires_within(30, now=71) is True

    def test_a_token_from_the_future_is_not_yet_valid(self):
        token = ServiceToken('x', not_before=1000)

        assert token.not_yet_valid(now=900, leeway=30) is True

    def test_a_small_clock_disagreement_is_tolerated(self):
        # A token minted a moment ago by a machine whose clock runs slightly
        # ahead is normal. Refusing it would be a self-inflicted outage.
        token = ServiceToken('x', not_before=1000)

        assert token.not_yet_valid(now=990, leeway=30) is False


class TestSources:
    def test_a_callable_returning_a_string(self):
        source = CallableTokenSource(lambda: jwt_like(aud=AUDIENCE))

        assert source.fetch().audience == (AUDIENCE,)

    def test_a_callable_returning_a_pair(self):
        source = CallableTokenSource(lambda: ('opaque', 4242))

        assert source.fetch().expires_at == 4242

    def test_a_callable_returning_a_token(self):
        expected = ServiceToken('x', expires_at=1)
        source = CallableTokenSource(lambda: expected)

        assert source.fetch() is expected

    def test_a_callable_returning_nonsense_says_what_it_wanted(self):
        source = CallableTokenSource(lambda: {'access_token': 'x'})

        with pytest.raises(ConfigurationError, match='expected a'):
            source.fetch()

    def test_a_file_is_read_every_time(self, tmp_path):
        # The whole point: the platform rewrites the file before the current
        # contents expire, so a cached read would keep the expired token.
        path = tmp_path / 'token'
        path.write_text(jwt_like(aud=AUDIENCE, sub='first'))
        source = FileTokenSource(path)
        assert source.fetch().subject == 'first'

        path.write_text(jwt_like(aud=AUDIENCE, sub='second'))

        assert source.fetch().subject == 'second'

    def test_a_missing_file_names_the_path(self, tmp_path):
        missing = tmp_path / 'nope'

        with pytest.raises(ConfigurationError, match='nope'):
            FileTokenSource(missing)

    def test_a_source_and_a_file_together_are_refused(self, tmp_path):
        path = tmp_path / 'token'
        path.write_text('x')

        with pytest.raises(ConfigurationError, match='not both'):
            build_source(source=lambda: 'x', token_file=path)

    def test_neither_is_no_source(self):
        assert build_source() is None


class TestKeepingOne:
    def test_it_fetches_once_and_reuses(self):
        clock = FakeClock()
        source = CountingSource(clock)
        manager = TokenManager(source, audience=AUDIENCE, clock=clock)

        manager.current()
        manager.current()

        assert source.calls == 1

    def test_it_replaces_the_token_before_it_expires(self):
        clock = FakeClock()
        source = CountingSource(clock, lifetime=100)
        manager = TokenManager(source, audience=AUDIENCE, leeway=30,
                               clock=clock)
        manager.current()

        clock.now += 75          # 25 seconds left, inside the leeway

        assert manager.current().subject == 'token-2'

    def test_invalidate_forces_a_new_one(self):
        clock = FakeClock()
        source = CountingSource(clock)
        manager = TokenManager(source, audience=AUDIENCE, clock=clock)
        manager.current()

        manager.invalidate()

        assert manager.current().subject == 'token-2'

    def test_no_source_says_so(self):
        with pytest.raises(ConfigurationError, match='No token source'):
            TokenManager(None).current()


class TestTheAudienceIsCheckedBeforeSending:
    def test_a_matching_audience_passes(self):
        manager = TokenManager(CountingSource(audience=AUDIENCE),
                               audience=AUDIENCE)

        assert manager.current().for_audience(AUDIENCE)

    def test_a_token_for_another_service_is_not_sent(self):
        # The confused deputy: hand billing a catalog token and billing can
        # replay it against catalog. Both ends see something valid.
        manager = TokenManager(CountingSource(audience='billing'),
                               audience=AUDIENCE)

        with pytest.raises(SecurityError, match='minted for billing'):
            manager.current()

    def test_a_token_with_no_audience_is_not_sent_either(self):
        manager = TokenManager(
            CallableTokenSource(lambda: jwt_like(exp=time.time() + 300)),
            audience=AUDIENCE)

        with pytest.raises(SecurityError, match='no audience'):
            manager.current()

    def test_without_a_configured_audience_nothing_is_checked(self):
        # Not every deployment issues audience-scoped tokens, and refusing to
        # work with the ones that do not would just get the check turned off.
        manager = TokenManager(CountingSource(audience=None))

        assert manager.current().value

    def test_a_token_from_the_future_is_refused(self):
        clock = FakeClock()
        manager = TokenManager(
            CallableTokenSource(
                lambda: jwt_like(aud=AUDIENCE, nbf=clock.now + 600)),
            audience=AUDIENCE, clock=clock)

        with pytest.raises(SecurityError, match='not valid yet'):
            manager.current()


class TestOneRefreshAtATime:
    def test_many_threads_produce_one_fetch(self):
        # Without this, every thread that notices the stale token calls the
        # issuer at once. With a rotating credential, that stampede can
        # invalidate it for all of them.
        source = CountingSource(delay=0.05)
        manager = TokenManager(source, audience=AUDIENCE)
        results = []
        barrier = threading.Barrier(8)

        def race():
            barrier.wait()
            results.append(manager.current().subject)

        threads = [threading.Thread(target=race) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)

        assert source.calls == 1
        assert set(results) == {'token-1'}

    def test_a_usable_token_is_not_held_up_by_the_refresh(self):
        # Expiring is not expired. Queueing a request behind a network call to
        # replace a credential that still works trades a real outage for a
        # theoretical one.
        clock = FakeClock()
        source = CountingSource(clock, lifetime=100)
        manager = TokenManager(source, audience=AUDIENCE, leeway=30,
                               clock=clock)
        first = manager.current()
        clock.now += 75                      # inside the leeway, still valid

        manager._lock.acquire()              # someone else is already renewing
        try:
            assert manager.current() is first
        finally:
            manager._lock.release()

        assert source.calls == 1

    def test_a_failed_refresh_keeps_a_token_that_still_works(self):
        clock = FakeClock()
        calls = []

        def flaky():
            calls.append(1)
            if len(calls) > 1:
                raise RuntimeError('the issuer is down')
            return jwt_like(aud=AUDIENCE, exp=clock.now + 100, sub='first')

        manager = TokenManager(CallableTokenSource(flaky), audience=AUDIENCE,
                               leeway=30, clock=clock)
        manager.current()
        clock.now += 75

        assert manager.current().subject == 'first'

    def test_a_failed_refresh_with_nothing_to_fall_back_on_raises(self):
        def broken():
            raise RuntimeError('the issuer is down')

        manager = TokenManager(CallableTokenSource(broken), audience=AUDIENCE)

        with pytest.raises(RuntimeError, match='issuer is down'):
            manager.current()
