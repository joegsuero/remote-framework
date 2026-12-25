"""What the doctor finds, and what it refuses to print.

Two things are being checked here. The first is obvious: given a
configuration, does the right finding come out. The second matters more --
this tool exists to be run in CI and pasted into issues, so a report that
leaked a signing key or a bearer token would be worse than no tool at all.
That is `TestNothingLeaks`, and it is the reason the rest can be trusted.
"""
import json
import sys
import time
from types import SimpleNamespace

import pytest
import responses

from remote_framework import doctor
from remote_framework.cli import render
from remote_framework.config import RemoteSettings
from remote_framework.secret import AWSSecret, EnvSecret, VaultSecret

SIGNATURE_MIDDLEWARE = doctor.SIGNATURE_MIDDLEWARE
DEADLINE_MIDDLEWARE = doctor.DEADLINE_MIDDLEWARE
CONTEXT_MIDDLEWARE = doctor.CONTEXT_MIDDLEWARE

#: Long enough not to trip the key-length check, so a test about something
#: else stays about that something else.
STRONG_KEY = 'k' * 40


def django(**settings):
    """A stand-in for Django's settings object.

    Only ``getattr`` and ``hasattr`` are ever asked of it, and passing one
    explicitly is what keeps these tests from depending on the settings the
    test suite itself runs under.
    """
    settings.setdefault('DEBUG', False)
    settings.setdefault('MIDDLEWARE', [])
    return SimpleNamespace(**settings)


class Settings(RemoteSettings):
    """RemoteSettings that also keeps names it does not declare.

    ``RemoteSettings(**values)`` drops unknown keys, and several settings the
    doctor reads -- REMOTE_MODEL_AUTH_CONFIG, REMOTE_MODEL_API_TOKEN -- are
    read with a default rather than declared.
    """

    def __init__(self, **values):
        super().__init__()
        self.__dict__.update(values)


def report(django_settings=None, online=False, read_secrets=True, **values):
    values.setdefault('REMOTE_MODEL_BASE_URL', 'https://catalog.test/api/v1')
    return doctor.run(settings=Settings(**values), online=online,
                      read_secrets=read_secrets,
                      django=django_settings if django_settings is not None
                      else django())


def codes(*args, **kwargs):
    return report(*args, **kwargs).codes()


def find(code, *args, **kwargs):
    """The finding with ``code``, or ``None``."""
    for finding in report(*args, **kwargs).findings:
        if finding.code == code:
            return finding
    return None


# --- THE PART THAT MATTERS MOST ---------------------------------------------

class TestNothingLeaks:
    """A report is pasted into issues and CI logs. It carries no secrets."""

    def test_the_signing_key_is_never_printed(self):
        secret = 'a-real-looking-signing-key-nobody-should-see'
        text = render(report(
            django(MIDDLEWARE=[SIGNATURE_MIDDLEWARE]),
            REMOTE_MODEL_SIGNING_KEY=secret,
            REMOTE_MODEL_SIGNING_KEYS={'orders': secret}))

        assert secret not in text

    def test_the_token_on_disk_is_never_printed(self, tmp_path):
        path = tmp_path / 'token'
        path.write_text(_jwt(exp=time.time() + 600), encoding='utf-8')

        text = render(report(REMOTE_MODEL_TOKEN_FILE=str(path)))

        assert path.read_text(encoding='utf-8') not in text

    def test_a_password_in_the_base_url_is_masked(self):
        text = render(report(
            REMOTE_MODEL_BASE_URL='https://svc:hunter2@catalog.test/api'))

        assert 'hunter2' not in text
        assert 'svc:***@catalog.test' in text

    def test_a_url_without_a_password_is_shown_as_it_is(self):
        url = 'https://catalog.test/api/v1'

        assert report(REMOTE_MODEL_BASE_URL=url).summary['base_url'] == url

    def test_the_key_length_is_reported_but_not_the_key(self):
        finding = find('signing.short-key', REMOTE_MODEL_SIGNING_KEY='short')

        assert '5 characters' in finding.summary
        assert 'short' not in finding.summary.replace('is 5 characters', '')


# --- PROFILE AND DESTINATION ------------------------------------------------

class TestTheProfile:
    def test_an_unknown_profile_is_critical(self):
        finding = find('profile.unknown',
                       REMOTE_MODEL_SECURITY_PROFILE='paranoid')

        assert finding.level == doctor.CRITICAL

    def test_dev_outside_debug_is_critical(self):
        finding = find('profile.dev-in-production', django(DEBUG=False),
                       REMOTE_MODEL_SECURITY_PROFILE='dev',
                       REMOTE_MODEL_BASE_URL='http://localhost:8000/api')

        assert finding.level == doctor.CRITICAL

    def test_dev_with_debug_on_is_fine(self):
        assert 'profile.dev-in-production' not in codes(
            django(DEBUG=True),
            REMOTE_MODEL_SECURITY_PROFILE='dev',
            REMOTE_MODEL_BASE_URL='http://localhost:8000/api')

    def test_dev_with_no_django_at_all_is_only_a_warning(self):
        # Nothing says whether this is production, so it cannot be asserted.
        finding = find('profile.dev-in-production', SimpleNamespace(),
                       REMOTE_MODEL_SECURITY_PROFILE='dev')

        assert finding.level == doctor.WARNING

    def test_leaving_the_profile_unset_is_worth_saying(self):
        assert 'profile.unset' in codes(django())

    def test_setting_it_explicitly_says_nothing(self):
        assert 'profile.unset' not in codes(
            django(REMOTE_MODEL_SECURITY_PROFILE='internal'),
            REMOTE_MODEL_SECURITY_PROFILE='internal',
            REMOTE_MODEL_AUTH_METHOD='token')


class TestTheBaseUrl:
    def test_an_empty_base_url_is_critical(self):
        assert find('base-url.missing', REMOTE_MODEL_BASE_URL='').level \
            == doctor.CRITICAL

    def test_a_relative_url_is_not_a_destination(self):
        assert 'base-url.malformed' in codes(REMOTE_MODEL_BASE_URL='/api/v1')

    def test_an_unsupported_scheme_is_refused(self):
        assert 'base-url.scheme' in codes(
            REMOTE_MODEL_BASE_URL='ftp://catalog.test/api')

    def test_plain_http_under_public_is_critical(self):
        finding = find('base-url.plain-http',
                       REMOTE_MODEL_BASE_URL='http://catalog.test/api')

        assert finding.level == doctor.CRITICAL

    def test_plain_http_under_internal_is_expected(self):
        assert 'base-url.plain-http' not in codes(
            REMOTE_MODEL_SECURITY_PROFILE='internal',
            REMOTE_MODEL_AUTH_METHOD='token',
            REMOTE_MODEL_BASE_URL='http://catalog.internal/api')

    def test_an_explicit_require_https_beats_the_profile(self):
        assert 'base-url.plain-http' in codes(
            REMOTE_MODEL_SECURITY_PROFILE='internal',
            REMOTE_MODEL_REQUIRE_HTTPS=True,
            REMOTE_MODEL_AUTH_METHOD='token',
            REMOTE_MODEL_BASE_URL='http://catalog.internal/api')

    def test_credentials_in_the_url_are_flagged(self):
        assert 'base-url.credentials' in codes(
            REMOTE_MODEL_BASE_URL='https://u:p@catalog.test/api')

    def test_a_metadata_host_is_critical_in_every_profile(self):
        finding = find(
            'base-url.metadata-host',
            django(DEBUG=True),
            REMOTE_MODEL_SECURITY_PROFILE='dev',
            REMOTE_MODEL_BASE_URL='http://metadata.google.internal/')

        assert finding.level == doctor.CRITICAL


class TestResolvingTheDestination:
    """DNS is opt-in: a check CI cannot pass is a check CI turns off."""

    def test_nothing_resolves_when_offline(self):
        assert 'base-url.address-refused' not in codes(
            REMOTE_MODEL_BASE_URL='https://localhost/api')

    def test_a_loopback_destination_under_public_is_refused(self):
        finding = find('base-url.address-refused', online=True,
                       REMOTE_MODEL_BASE_URL='https://127.0.0.1/api')

        assert finding.level == doctor.CRITICAL
        assert 'loopback' in finding.summary

    def test_the_same_address_under_dev_is_only_noted(self):
        finding = find('base-url.address-class', django(DEBUG=True),
                       online=True,
                       REMOTE_MODEL_SECURITY_PROFILE='dev',
                       REMOTE_MODEL_BASE_URL='http://127.0.0.1/api')

        assert finding.level == doctor.NOTE

    def test_a_name_that_does_not_resolve_is_critical_under_public(self):
        # RFC 2606 guarantees .invalid never resolves.
        finding = find('base-url.unresolvable', online=True,
                       REMOTE_MODEL_BASE_URL='https://nowhere.invalid/api')

        assert finding.level == doctor.CRITICAL

    def test_dev_tolerates_a_name_that_does_not_resolve(self):
        finding = find('base-url.unresolvable', django(DEBUG=True),
                       online=True,
                       REMOTE_MODEL_SECURITY_PROFILE='dev',
                       REMOTE_MODEL_BASE_URL='http://nowhere.invalid/api')

        assert finding.level == doctor.NOTE

    def test_an_ip_literal_is_worth_mentioning(self):
        assert 'base-url.ip-literal' in codes(
            online=True, REMOTE_MODEL_BASE_URL='https://93.184.216.34/api')


# --- IDENTITY ---------------------------------------------------------------

class TestIdentity:
    def test_an_unknown_auth_method_is_critical(self):
        assert find('auth.unknown-method',
                    REMOTE_MODEL_AUTH_METHOD='magic').level == doctor.CRITICAL

    def test_session_auth_is_reported_as_removed_and_not_as_unknown(self):
        # Same identifier it had while it was broken, so a saved report still
        # matches. And only that finding: "not a registered method" would send
        # the reader looking for a typo.
        finding = find('auth.session-unusable',
                       REMOTE_MODEL_AUTH_METHOD='session')

        assert finding.level == doctor.CRITICAL
        assert 'removed' in finding.summary
        assert 'auth.unknown-method' not in codes(
            REMOTE_MODEL_AUTH_METHOD='session')

    def test_internal_without_an_identity_is_critical(self):
        finding = find('identity.missing',
                       REMOTE_MODEL_SECURITY_PROFILE='internal',
                       REMOTE_MODEL_BASE_URL='http://catalog.internal/api')

        assert finding.level == doctor.CRITICAL

    def test_a_client_certificate_is_an_identity(self, tmp_path):
        cert = _write_cert(tmp_path)

        assert 'identity.missing' not in codes(
            REMOTE_MODEL_SECURITY_PROFILE='internal',
            REMOTE_MODEL_TLS_CLIENT_CERT=str(cert),
            REMOTE_MODEL_BASE_URL='http://catalog.internal/api')

    def test_a_signing_key_is_an_identity(self):
        assert 'identity.missing' not in codes(
            REMOTE_MODEL_SECURITY_PROFILE='internal',
            REMOTE_MODEL_SIGNING_KEY='k' * 32,
            REMOTE_MODEL_SIGNING_KEY_ID='orders',
            REMOTE_MODEL_BASE_URL='http://catalog.internal/api')

    def test_an_auth_method_is_an_identity(self):
        assert 'identity.missing' not in codes(
            REMOTE_MODEL_SECURITY_PROFILE='internal',
            REMOTE_MODEL_AUTH_METHOD='token',
            REMOTE_MODEL_BASE_URL='http://catalog.internal/api')

    def test_trusting_identity_headers_is_a_warning(self):
        finding = find('identity.trusted-headers',
                       REMOTE_MODEL_TRUST_IDENTITY_HEADERS=True)

        assert finding.level == doctor.WARNING
        assert 'X-User-Id' in finding.detail


# --- TLS --------------------------------------------------------------------

class TestTls:
    def test_verification_off_is_critical(self):
        assert find('tls.verify-off',
                    REMOTE_MODEL_TLS_VERIFY=False).level == doctor.CRITICAL

    def test_verification_off_under_dev_is_a_warning(self):
        finding = find('tls.verify-off-dev', django(DEBUG=True),
                       REMOTE_MODEL_SECURITY_PROFILE='dev',
                       REMOTE_MODEL_TLS_VERIFY=False)

        assert finding.level == doctor.WARNING

    def test_a_missing_certificate_file_is_critical(self):
        finding = find('tls.missing-file',
                       REMOTE_MODEL_TLS_CLIENT_CERT='/no/such/cert.pem')

        assert finding.level == doctor.CRITICAL
        assert 'cert.pem' in finding.summary

    def test_a_key_without_a_certificate_is_refused(self, tmp_path):
        key = tmp_path / 'key.pem'
        key.write_text('-----BEGIN PRIVATE KEY-----\n', encoding='utf-8')

        assert 'tls.key-without-cert' in codes(
            REMOTE_MODEL_TLS_CLIENT_KEY=str(key))

    def test_a_certificate_with_its_key_inside_is_fine(self, tmp_path):
        cert = _write_cert(tmp_path, with_key=True)

        assert 'tls.cert-without-key' not in codes(
            REMOTE_MODEL_TLS_CLIENT_CERT=str(cert))

    def test_a_certificate_without_a_key_anywhere_is_critical(self, tmp_path):
        # The handshake would fail with an OpenSSL PEM error naming nothing.
        cert = _write_cert(tmp_path, with_key=False)

        assert find('tls.cert-without-key',
                    REMOTE_MODEL_TLS_CLIENT_CERT=str(cert)).level \
            == doctor.CRITICAL

    def test_a_file_that_is_not_pem_is_caught(self, tmp_path):
        cert = tmp_path / 'cert.der'
        cert.write_text('not pem at all', encoding='utf-8')

        assert 'tls.cert-not-pem' in codes(
            REMOTE_MODEL_TLS_CLIENT_CERT=str(cert))

    def test_a_separate_key_path_is_not_second_guessed(self, tmp_path):
        cert = _write_cert(tmp_path, with_key=False)
        key = tmp_path / 'key.pem'
        key.write_text('-----BEGIN PRIVATE KEY-----\n', encoding='utf-8')

        assert 'tls.cert-without-key' not in codes(
            REMOTE_MODEL_TLS_CLIENT_CERT=str(cert),
            REMOTE_MODEL_TLS_CLIENT_KEY=str(key))


class TestSpiffe:
    def test_requiring_an_identity_over_an_unverified_chain_is_theatre(self):
        finding = find('spiffe.unverified',
                       REMOTE_MODEL_SPIFFE_TRUST_DOMAIN='example.org',
                       REMOTE_MODEL_TLS_VERIFY=False)

        assert finding.level == doctor.CRITICAL

    def test_checking_the_peer_without_presenting_anything_is_one_way(self):
        finding = find('spiffe.one-way',
                       REMOTE_MODEL_SPIFFE_TRUST_DOMAIN='example.org')

        assert finding.level == doctor.WARNING

    def test_mutual_identity_says_nothing(self, tmp_path):
        cert = _write_cert(tmp_path)

        assert 'spiffe.one-way' not in codes(
            REMOTE_MODEL_SPIFFE_TRUST_DOMAIN='example.org',
            REMOTE_MODEL_TLS_CLIENT_CERT=str(cert))

    def test_an_id_that_cannot_be_parsed_never_matches(self):
        finding = find('spiffe.malformed-id',
                       REMOTE_MODEL_SPIFFE_ALLOWED_IDS=['https://example.org/a'])

        assert finding.level == doctor.CRITICAL

    def test_a_real_id_passes(self, tmp_path):
        cert = _write_cert(tmp_path)

        assert 'spiffe.malformed-id' not in codes(
            REMOTE_MODEL_TLS_CLIENT_CERT=str(cert),
            REMOTE_MODEL_SPIFFE_ALLOWED_IDS=['spiffe://example.org/ns/a/sa/b'])


# --- SERVICE TOKENS ---------------------------------------------------------

def _jwt(**claims):
    """A JWT-shaped string. The signature is not checked by anything here."""
    import base64

    def segment(payload):
        raw = json.dumps(payload).encode()
        return base64.urlsafe_b64encode(raw).rstrip(b'=').decode()

    return f"{segment({'alg': 'RS256'})}.{segment(claims)}.c2ln"


def _write_cert(tmp_path, with_key=True, name='cert.pem'):
    body = '-----BEGIN CERTIFICATE-----\nMII\n-----END CERTIFICATE-----\n'
    if with_key:
        body += '-----BEGIN PRIVATE KEY-----\nMII\n-----END PRIVATE KEY-----\n'
    path = tmp_path / name
    path.write_text(body, encoding='utf-8')
    return path


class TestTokens:
    def test_two_sources_is_refused(self, tmp_path):
        path = tmp_path / 'token'
        path.write_text('opaque', encoding='utf-8')

        assert 'token.two-sources' in codes(
            REMOTE_MODEL_TOKEN_FILE=str(path),
            REMOTE_MODEL_TOKEN_SOURCE='pkg.callable')

    def test_a_source_that_does_not_import_is_critical(self):
        finding = find('token.source-unimportable',
                       REMOTE_MODEL_TOKEN_SOURCE='nowhere.at.all')

        assert finding.level == doctor.CRITICAL

    def test_a_source_that_does_import_is_accepted(self):
        assert 'token.source-unimportable' not in codes(
            REMOTE_MODEL_TOKEN_SOURCE='remote_framework.tokens.build_source')

    def test_a_missing_token_file_is_critical(self):
        assert find('token.file-missing',
                    REMOTE_MODEL_TOKEN_FILE='/no/such/token').level \
            == doctor.CRITICAL

    def test_an_empty_token_file_is_critical(self, tmp_path):
        path = tmp_path / 'token'
        path.write_text('   \n', encoding='utf-8')

        assert 'token.file-empty' in codes(REMOTE_MODEL_TOKEN_FILE=str(path))

    def test_an_expired_token_on_disk_is_critical(self, tmp_path):
        # The commonest cause of "it authenticated yesterday", and visible
        # from here without sending a single request.
        path = tmp_path / 'token'
        path.write_text(_jwt(exp=time.time() - 7200), encoding='utf-8')

        finding = find('token.expired', REMOTE_MODEL_TOKEN_FILE=str(path))

        assert finding.level == doctor.CRITICAL
        assert '2h ago' in finding.summary

    def test_a_live_token_says_nothing(self, tmp_path):
        path = tmp_path / 'token'
        path.write_text(_jwt(exp=time.time() + 3600, aud='catalog'),
                        encoding='utf-8')

        found = codes(REMOTE_MODEL_TOKEN_FILE=str(path),
                      REMOTE_MODEL_TOKEN_AUDIENCE='catalog')

        assert 'token.expired' not in found
        assert 'token.audience-mismatch' not in found

    def test_a_token_for_another_service_is_critical(self, tmp_path):
        path = tmp_path / 'token'
        path.write_text(_jwt(exp=time.time() + 3600, aud='billing'),
                        encoding='utf-8')

        finding = find('token.audience-mismatch',
                       REMOTE_MODEL_TOKEN_FILE=str(path),
                       REMOTE_MODEL_TOKEN_AUDIENCE='catalog')

        assert finding.level == doctor.CRITICAL
        assert 'billing' in finding.summary

    def test_an_opaque_token_has_no_claims_to_check(self, tmp_path):
        path = tmp_path / 'token'
        path.write_text('an-opaque-token', encoding='utf-8')

        assert 'token.no-expiry' in codes(REMOTE_MODEL_TOKEN_FILE=str(path))

    def test_a_token_without_an_audience_setting_is_a_warning(self, tmp_path):
        # The confused-deputy check is what this setting buys, and without it
        # the check silently never runs.
        path = tmp_path / 'token'
        path.write_text('opaque', encoding='utf-8')

        finding = find('token.no-audience', REMOTE_MODEL_TOKEN_FILE=str(path))

        assert finding.level == doctor.WARNING

    def test_an_audience_with_no_token_is_only_noise(self):
        assert 'token.audience-unused' in codes(
            REMOTE_MODEL_TOKEN_AUDIENCE='catalog')

    def test_service_token_auth_needs_somewhere_to_get_one(self):
        assert find('token.auth-without-source',
                    REMOTE_MODEL_AUTH_METHOD='service_token').level \
            == doctor.CRITICAL

    @pytest.mark.parametrize('leeway, code', [
        (0, 'token.leeway-zero'),
        (-1, 'token.leeway-zero'),
        (7200, 'token.leeway-huge'),
        ('soon', 'token.leeway-invalid'),
    ])
    def test_an_unusable_leeway_is_reported(self, tmp_path, leeway, code):
        path = tmp_path / 'token'
        path.write_text('opaque', encoding='utf-8')

        assert code in codes(REMOTE_MODEL_TOKEN_FILE=str(path),
                             REMOTE_MODEL_TOKEN_LEEWAY=leeway)


# --- SIGNING ----------------------------------------------------------------

class TestSigning:
    def test_a_key_id_without_a_key_signs_nothing(self):
        finding = find('signing.key-id-without-key',
                       REMOTE_MODEL_SIGNING_KEY_ID='orders')

        assert finding.level == doctor.WARNING

    def test_a_placeholder_key_is_critical(self):
        assert find('signing.placeholder-key',
                    REMOTE_MODEL_SIGNING_KEY='changeme').level \
            == doctor.CRITICAL

    def test_a_short_key_is_a_warning(self):
        assert find('signing.short-key',
                    REMOTE_MODEL_SIGNING_KEY='0123456789').level \
            == doctor.WARNING

    def test_a_long_key_says_nothing(self):
        found = codes(REMOTE_MODEL_SIGNING_KEY=STRONG_KEY)

        assert 'signing.short-key' not in found
        assert 'signing.placeholder-key' not in found

    def test_keys_without_the_middleware_verify_nothing(self):
        # The worst shape there is: the settings say the service is protected
        # and no code runs.
        finding = find('signing.middleware-missing', django(MIDDLEWARE=[]),
                       REMOTE_MODEL_SIGNING_KEYS={'orders': STRONG_KEY})

        assert finding.level == doctor.CRITICAL

    def test_the_middleware_without_keys_will_not_boot(self):
        finding = find('signing.keys-missing',
                       django(MIDDLEWARE=[SIGNATURE_MIDDLEWARE]))

        assert finding.level == doctor.CRITICAL

    def test_third_party_middleware_above_it_is_a_warning(self):
        finding = find(
            'signing.middleware-position',
            django(MIDDLEWARE=['acme.Bodies', SIGNATURE_MIDDLEWARE]),
            REMOTE_MODEL_SIGNING_KEYS={'orders': STRONG_KEY})

        assert finding.level == doctor.WARNING
        assert 'acme.Bodies' in finding.detail

    def test_django_middleware_above_it_is_fine(self):
        # Django's own middleware does not read the body.
        assert 'signing.middleware-position' not in codes(
            django(MIDDLEWARE=['django.middleware.common.CommonMiddleware',
                               SIGNATURE_MIDDLEWARE]),
            REMOTE_MODEL_SIGNING_KEYS={'orders': STRONG_KEY})

    @pytest.mark.parametrize('max_age, code', [
        (3600, 'signing.max-age-long'),
        (5, 'signing.max-age-short'),
        ('soon', 'signing.max-age-invalid'),
        (float('nan'), 'signing.max-age-invalid'),
    ])
    def test_an_unusable_replay_window_is_reported(self, max_age, code):
        assert code in codes(REMOTE_MODEL_SIGNING_KEY=STRONG_KEY,
                             REMOTE_MODEL_SIGNATURE_MAX_AGE=max_age)

    def test_the_default_replay_window_says_nothing(self):
        assert not [code for code in codes(REMOTE_MODEL_SIGNING_KEY=STRONG_KEY)
                    if code.startswith('signing.max-age')]

    def test_the_in_process_nonce_store_is_a_warning(self):
        finding = find('signing.nonce-store-local',
                       django(MIDDLEWARE=[SIGNATURE_MIDDLEWARE]),
                       REMOTE_MODEL_SIGNING_KEYS={'orders': STRONG_KEY})

        assert finding.level == doctor.WARNING

    def test_without_django_the_in_process_nonce_store_is_a_note(self):
        # A FastAPI or Flask service has no Django middleware for the warning
        # to look for, and heard nothing of its workers not sharing nonces.
        def level(**values):
            found = doctor.run(settings=Settings(**values), django=None).findings
            return [f.level for f in found if f.code == 'signing.nonce-store-local']
        keys = {'orders': STRONG_KEY}

        assert level(REMOTE_MODEL_SIGNING_KEYS=keys) == [doctor.NOTE]
        assert level(REMOTE_MODEL_SIGNING_KEYS=keys,
                     REMOTE_MODEL_SIGNATURE_NONCE_STORE=REDIS_NONCES) == []
        assert level() == []

    def test_a_shared_store_clears_it(self):
        assert 'signing.nonce-store-local' not in codes(
            django(MIDDLEWARE=[SIGNATURE_MIDDLEWARE]),
            REMOTE_MODEL_SIGNING_KEYS={'orders': STRONG_KEY},
            REMOTE_MODEL_SIGNATURE_NONCE_STORE=(
                'remote_framework.signing.DjangoCacheNonceStore'))

    def test_a_nonce_store_that_does_not_import_is_critical(self):
        finding = find('signing.nonce-store-unimportable',
                       REMOTE_MODEL_SIGNATURE_NONCE_STORE='nowhere.Store')

        assert finding.level == doctor.CRITICAL

    def test_a_class_that_is_not_there_is_caught_too(self):
        assert 'signing.nonce-store-unimportable' in codes(
            REMOTE_MODEL_SIGNATURE_NONCE_STORE='remote_framework.signing.Nope')

    def test_signing_every_path_breaks_health_checks(self):
        assert 'signing.every-path' in codes(
            django(MIDDLEWARE=[SIGNATURE_MIDDLEWARE]),
            REMOTE_MODEL_SIGNING_KEYS={'orders': STRONG_KEY})


# --- SHARED STORES ----------------------------------------------------------

REDIS_NONCES = 'remote_framework.redis.RedisNonceStore'
REDIS_ANSWERS = 'remote_framework.redis.RedisIdempotencyStore'


class TestSharedStores:
    def test_the_warning_points_at_the_redis_store(self):
        finding = find('signing.nonce-store-local',
                       django(MIDDLEWARE=[SIGNATURE_MIDDLEWARE]),
                       REMOTE_MODEL_SIGNING_KEYS={'orders': STRONG_KEY})

        assert REDIS_NONCES in finding.fix

    def test_a_redis_store_clears_the_per_process_warning(self):
        assert 'signing.nonce-store-local' not in codes(
            django(MIDDLEWARE=[SIGNATURE_MIDDLEWARE]),
            REMOTE_MODEL_SIGNING_KEYS={'orders': STRONG_KEY},
            REMOTE_MODEL_SIGNATURE_NONCE_STORE=REDIS_NONCES,
            REMOTE_MODEL_REDIS_URL='rediss://cache:6380/0')

    @pytest.mark.parametrize('setting', ['REMOTE_MODEL_SIGNATURE_NONCE_STORE',
                                         'REMOTE_MODEL_IDEMPOTENCY_STORE'])
    def test_a_redis_store_without_a_url_is_critical(self, setting):
        store = REDIS_NONCES if 'NONCE' in setting else REDIS_ANSWERS
        finding = find('redis.no-url', **{setting: store})

        assert finding.level == doctor.CRITICAL and setting in finding.summary

    def test_a_redis_store_without_the_package_is_critical(self, monkeypatch):
        import sys
        monkeypatch.setitem(sys.modules, 'redis', None)
        finding = find('redis.not-installed', REMOTE_MODEL_IDEMPOTENCY_STORE=REDIS_ANSWERS,
                       REMOTE_MODEL_REDIS_URL='rediss://cache:6380/0')

        assert finding.level == doctor.CRITICAL and 'remote-framework[redis]' in finding.fix

    def test_an_idempotency_store_that_does_not_import_is_critical(self):
        finding = find('idempotency.store-unimportable',
                       REMOTE_MODEL_IDEMPOTENCY_STORE='nowhere.Store')

        assert finding.level == doctor.CRITICAL

    def test_a_remote_redis_in_clear_is_a_warning(self):
        finding = find('redis.plaintext', REMOTE_MODEL_SIGNATURE_NONCE_STORE=REDIS_NONCES,
                       REMOTE_MODEL_REDIS_URL='redis://cache.internal:6379/0')

        assert finding.level == doctor.WARNING

    @pytest.mark.parametrize('url', ['rediss://cache.internal:6380/0',
                                     'redis://localhost:6379/0'])
    def test_tls_or_a_local_redis_says_nothing(self, url):
        assert 'redis.plaintext' not in codes(
            REMOTE_MODEL_SIGNATURE_NONCE_STORE=REDIS_NONCES, REMOTE_MODEL_REDIS_URL=url)

    def test_a_password_written_into_the_url_is_a_literal_secret(self):
        finding = find('secret.literal',
                       REMOTE_MODEL_REDIS_URL='rediss://:pw-in-settings@cache:6380/0')

        assert 'REMOTE_MODEL_REDIS_URL' in finding.summary

    def test_a_url_without_a_password_is_not_a_secret(self):
        finding = find('secret.literal', REMOTE_MODEL_REDIS_URL='rediss://cache:6380/0')

        assert finding is None or 'REMOTE_MODEL_REDIS_URL' not in finding.summary

    def test_the_password_in_the_url_never_reaches_the_report(self):
        text = render(report(REMOTE_MODEL_SIGNATURE_NONCE_STORE=REDIS_NONCES,
                             REMOTE_MODEL_REDIS_URL='redis://:pw-never-shown@cache:6379/0'))

        assert 'pw-never-shown' not in text


# --- SECRETS ----------------------------------------------------------------

class TestSecrets:
    def test_a_literal_key_is_named_but_not_printed(self):
        text = render(report(REMOTE_MODEL_SIGNING_KEY=STRONG_KEY))
        finding = find('secret.literal', REMOTE_MODEL_SIGNING_KEY=STRONG_KEY)

        assert finding.level == doctor.WARNING
        assert 'REMOTE_MODEL_SIGNING_KEY' in finding.summary
        assert STRONG_KEY not in text

    def test_every_key_of_a_mapping_is_named(self):
        finding = find('secret.literal',
                       REMOTE_MODEL_SIGNING_KEYS={'billing': 'a', 'orders': 'b'})

        assert "['billing']" in finding.summary
        assert "['orders']" in finding.summary
        assert '2 secrets are' in finding.summary

    def test_each_secret_of_a_rotating_key_is_named(self):
        finding = find('secret.literal',
                       REMOTE_MODEL_SIGNING_KEYS={'orders': [STRONG_KEY, 'old']})

        assert "['orders'][0]" in finding.summary
        assert "['orders'][1]" in finding.summary
        assert '2 secrets are' in finding.summary

    def test_a_rotating_key_of_references_is_not_a_literal(self, monkeypatch):
        monkeypatch.setenv('NEW_KEY', STRONG_KEY)
        monkeypatch.setenv('OLD_KEY', STRONG_KEY)
        result = report(REMOTE_MODEL_SIGNING_KEYS={
            'orders': [EnvSecret('NEW_KEY'), EnvSecret('OLD_KEY')]})

        assert 'secret.literal' not in result.codes()
        assert result.summary['secrets'] == '2 referenced (env)'

    def test_credentials_in_the_auth_config_count(self):
        finding = find('secret.literal', REMOTE_MODEL_AUTH_METHOD='token',
                       REMOTE_MODEL_AUTH_CONFIG={'token': 'abc',
                                                 'token_name': 'Bearer'})

        assert "REMOTE_MODEL_AUTH_CONFIG['token']" in finding.summary
        # An option is not a credential.
        assert 'token_name' not in finding.summary

    def test_dev_is_allowed_its_literals(self):
        assert 'secret.literal' not in codes(
            django(DEBUG=True), REMOTE_MODEL_SECURITY_PROFILE='dev',
            REMOTE_MODEL_SIGNING_KEY=STRONG_KEY)

    def test_a_secret_read_from_the_environment_is_not_written_anywhere(self):
        settings = Settings(REMOTE_MODEL_BASE_URL='https://catalog.test/api/v1',
                            REMOTE_MODEL_SIGNING_KEY=STRONG_KEY)
        settings._origins['REMOTE_MODEL_SIGNING_KEY'] = 'environment'

        assert 'secret.literal' not in doctor.run(settings=settings, django=django()).codes()

    def test_a_literal_secret_in_a_file_names_the_file(self):
        settings = Settings(REMOTE_MODEL_BASE_URL='https://catalog.test/api/v1',
                            REMOTE_MODEL_SIGNING_KEYS={'billing': STRONG_KEY},
                            REMOTE_SERVICES={'catalogo': {'url': 'https://c.test/api',
                                                          'signing_key': STRONG_KEY}})
        settings._origins.update({'REMOTE_MODEL_SIGNING_KEYS': 'remote.toml',
                                  'REMOTE_SERVICES': 'conf/services.toml'})
        result = doctor.run(settings=settings, django=django())
        literal = [f for f in result.findings if f.code == 'secret.literal']

        assert "REMOTE_MODEL_SIGNING_KEYS['billing'] (in remote.toml)" in literal[0].summary
        # The section's key came with REMOTE_SERVICES, from the other file.
        assert any('(in conf/services.toml)' in f.summary for f in literal)
        assert '{ env = "VARIABLE" }' in literal[0].fix

    def test_the_summary_lists_the_sources_read(self):
        settings = Settings(REMOTE_MODEL_BASE_URL='https://catalog.test/api/v1')
        settings._origins.update({'REMOTE_MODEL_BASE_URL': 'remote.toml',
                                  'REMOTE_MODEL_TIMEOUT': 'environment'})

        assert doctor.run(settings=settings, django=None).summary['sources'] == [
            'remote.toml', 'environment']

    def test_a_reference_is_not_a_literal(self, monkeypatch):
        monkeypatch.setenv('ORDERS_SIGNING_KEY', STRONG_KEY)
        result = report(REMOTE_MODEL_SIGNING_KEY=EnvSecret('ORDERS_SIGNING_KEY'))

        assert 'secret.literal' not in result.codes()
        assert 'secret.unreadable' not in result.codes()
        assert result.summary['secrets'] == '1 referenced (env)'

    def test_a_reference_that_cannot_be_read_is_critical(self, monkeypatch):
        monkeypatch.delenv('ORDERS_SIGNING_KEY', raising=False)

        finding = find('secret.unreadable',
                       REMOTE_MODEL_SIGNING_KEY=EnvSecret('ORDERS_SIGNING_KEY'))

        assert finding.level == doctor.CRITICAL
        assert 'ORDERS_SIGNING_KEY' in finding.detail

    def test_ci_can_say_the_secrets_are_not_here(self, monkeypatch):
        # Production's variables do not exist in CI. Going red there would
        # teach people to ignore the doctor.
        monkeypatch.delenv('ORDERS_SIGNING_KEY', raising=False)

        assert 'secret.unreadable' not in codes(
            read_secrets=False,
            REMOTE_MODEL_SIGNING_KEY=EnvSecret('ORDERS_SIGNING_KEY'))

    @responses.activate
    def test_vault_is_not_called_offline(self):
        finding = find('secret.remote-unchecked',
                       REMOTE_MODEL_SIGNING_KEY=VaultSecret(
                           'orders', key='k', address='https://vault.test',
                           token='t'))

        assert finding.level == doctor.NOTE
        assert len(responses.calls) == 0

    def test_a_vault_reference_with_nowhere_to_go(self, monkeypatch):
        monkeypatch.delenv('VAULT_ADDR', raising=False)
        monkeypatch.delenv('VAULT_TOKEN', raising=False)

        found = codes(REMOTE_MODEL_SIGNING_KEY=VaultSecret('orders', key='k'))

        assert 'secret.vault-no-address' in found
        assert 'secret.vault-no-token' in found

    def test_the_vault_environment_is_enough(self, monkeypatch):
        monkeypatch.setenv('VAULT_ADDR', 'https://vault.test')
        monkeypatch.setenv('VAULT_TOKEN', 't')

        found = codes(REMOTE_MODEL_SIGNING_KEY=VaultSecret('orders', key='k'))

        assert 'secret.vault-no-address' not in found
        assert 'secret.vault-no-token' not in found

    def test_an_aws_reference_without_boto3(self, monkeypatch):
        # About the install, not the environment: reported even in CI.
        monkeypatch.setitem(sys.modules, 'boto3', None)

        finding = find('secret.aws-missing', read_secrets=False,
                       REMOTE_MODEL_SIGNING_KEY=AWSSecret('prod/orders'))

        assert finding.level == doctor.CRITICAL
        assert '[aws]' in finding.fix

    def test_a_short_key_behind_a_reference_is_still_short(self, monkeypatch):
        monkeypatch.setenv('ORDERS_SIGNING_KEY', 'short')

        assert 'signing.short-key' in codes(
            REMOTE_MODEL_SIGNING_KEY=EnvSecret('ORDERS_SIGNING_KEY'))

    def test_a_key_it_may_not_read_is_not_judged(self, monkeypatch):
        monkeypatch.setenv('ORDERS_SIGNING_KEY', 'short')

        assert 'signing.short-key' not in codes(
            read_secrets=False,
            REMOTE_MODEL_SIGNING_KEY=EnvSecret('ORDERS_SIGNING_KEY'))

    def test_the_summary_counts_both_kinds(self, monkeypatch):
        monkeypatch.setenv('ORDERS_SIGNING_KEY', STRONG_KEY)

        summary = report(
            REMOTE_MODEL_SIGNING_KEY=EnvSecret('ORDERS_SIGNING_KEY'),
            REMOTE_MODEL_SIGNING_KEYS={'billing': STRONG_KEY}).summary

        assert summary['secrets'] == '1 referenced (env), 1 literal'


# --- RESILIENCE -------------------------------------------------------------

class TestResilience:
    def test_the_worst_case_is_computed(self):
        finding = find('resilience.worst-case',
                       REMOTE_MODEL_TIMEOUT=30, REMOTE_MODEL_MAX_RETRIES=3,
                       REMOTE_MODEL_RETRY_BACKOFF=0.5)

        # 4 attempts x 30s, plus 0.5 + 1 + 2 of backoff.
        assert '2m' in finding.summary
        assert finding.level == doctor.WARNING

    def test_a_short_worst_case_is_only_a_note(self):
        finding = find('resilience.worst-case',
                       REMOTE_MODEL_TIMEOUT=5, REMOTE_MODEL_MAX_RETRIES=1)

        assert finding.level == doctor.NOTE

    def test_a_deadline_replaces_the_warning(self):
        found = codes(django(MIDDLEWARE=[DEADLINE_MIDDLEWARE]),
                      REMOTE_MODEL_TIMEOUT=30, REMOTE_MODEL_MAX_RETRIES=3,
                      REMOTE_MODEL_DEADLINE=10)

        assert 'resilience.worst-case' not in found
        assert 'resilience.retries-clipped' in found

    def test_a_deadline_without_its_middleware_does_nothing(self):
        finding = find('deadline.middleware-missing',
                       REMOTE_MODEL_DEADLINE=5)

        assert finding.level == doctor.WARNING

    def test_an_inverted_backoff_never_grows(self):
        assert 'resilience.backoff-inverted' in codes(
            REMOTE_MODEL_RETRY_BACKOFF=5, REMOTE_MODEL_RETRY_BACKOFF_MAX=1)

    def test_retries_without_a_breaker_amplify_an_outage(self):
        finding = find('resilience.retries-without-breaker',
                       REMOTE_MODEL_CIRCUIT_BREAKER=False,
                       REMOTE_MODEL_MAX_RETRIES=3)

        assert finding.level == doctor.WARNING

    def test_no_breaker_and_no_retries_is_only_a_note(self):
        finding = find('resilience.no-breaker',
                       REMOTE_MODEL_CIRCUIT_BREAKER=False,
                       REMOTE_MODEL_MAX_RETRIES=0)

        assert finding.level == doctor.NOTE

    def test_a_setting_that_is_not_a_number_is_caught(self):
        assert 'resilience.not-numbers' in codes(
            REMOTE_MODEL_TIMEOUT='thirty')


# --- TRANSPORT AND OBSERVABILITY --------------------------------------------

class TestTransport:
    def test_pinning_off_reopens_the_rebinding_window(self):
        finding = find('transport.pinning-off',
                       REMOTE_MODEL_PIN_ADDRESS=False)

        assert finding.level == doctor.WARNING

    def test_a_proxy_defeats_pinning(self, monkeypatch):
        monkeypatch.setenv('HTTPS_PROXY', 'http://proxy.internal:3128')

        finding = find('transport.proxy')

        assert finding.level == doctor.WARNING
        assert 'HTTPS_PROXY' in finding.summary

    def test_a_proxy_is_only_a_note_where_the_profile_ignores_it(
            self, monkeypatch):
        monkeypatch.setenv('HTTPS_PROXY', 'http://proxy.internal:3128')

        finding = find('transport.proxy',
                       REMOTE_MODEL_SECURITY_PROFILE='internal',
                       REMOTE_MODEL_AUTH_METHOD='token')

        assert finding.level == doctor.NOTE
        assert 'ignored' in finding.summary

    def test_turning_it_back_on_under_internal_is_a_warning_naming_the_setting(
            self, monkeypatch):
        monkeypatch.setenv('HTTPS_PROXY', 'http://proxy.internal:3128')

        finding = find('transport.proxy',
                       REMOTE_MODEL_SECURITY_PROFILE='internal',
                       REMOTE_MODEL_AUTH_METHOD='token',
                       REMOTE_MODEL_TRUST_ENV_PROXIES=True)

        assert finding.level == doctor.WARNING
        assert 'REMOTE_MODEL_TRUST_ENV_PROXIES' in finding.summary

    def test_no_proxy_says_nothing(self, monkeypatch):
        for name in ('HTTPS_PROXY', 'https_proxy', 'HTTP_PROXY', 'http_proxy'):
            monkeypatch.delenv(name, raising=False)

        assert 'transport.proxy' not in codes()


class TestObservability:
    def test_instrumentation_that_does_not_import_is_critical(self):
        assert find('observability.unimportable',
                    REMOTE_MODEL_INSTRUMENTATION='nowhere.Sink').level \
            == doctor.CRITICAL

    def test_instrumentation_that_does_import_is_accepted(self):
        assert 'observability.unimportable' not in codes(
            REMOTE_MODEL_INSTRUMENTATION=(
                'remote_framework.observability.Instrumentation'))

    def test_trace_propagation_off_is_worth_a_note(self):
        assert 'observability.trace-off' in codes(
            REMOTE_MODEL_PROPAGATE_TRACE=False)


# --- THE ENGINE -------------------------------------------------------------

class TestTheRunItself:
    def test_a_well_configured_service_is_clean(self, tmp_path, monkeypatch):
        """The doctor has to be satisfiable, or nobody will try.

        A tool that reports something no matter what is configured teaches
        people to ignore it. This is the configuration it approves of.
        """
        cert = _write_cert(tmp_path)
        monkeypatch.setenv('ORDERS_SIGNING_KEY', STRONG_KEY)
        monkeypatch.setenv('BILLING_SIGNING_KEY', STRONG_KEY)
        result = report(
            django(DEBUG=False,
                   REMOTE_MODEL_SECURITY_PROFILE='internal',
                   MIDDLEWARE=[SIGNATURE_MIDDLEWARE, DEADLINE_MIDDLEWARE,
                               CONTEXT_MIDDLEWARE]),
            REMOTE_MODEL_SECURITY_PROFILE='internal',
            REMOTE_MODEL_BASE_URL='https://catalog.internal/api/v1',
            REMOTE_MODEL_ALLOWED_HOSTS=['catalog.internal'],
            REMOTE_MODEL_TLS_CLIENT_CERT=str(cert),
            REMOTE_MODEL_SPIFFE_TRUST_DOMAIN='example.org',
            REMOTE_MODEL_SIGNING_KEY=EnvSecret('ORDERS_SIGNING_KEY'),
            REMOTE_MODEL_SIGNING_KEY_ID='orders',
            REMOTE_MODEL_SIGNING_KEYS={
                'billing': EnvSecret('BILLING_SIGNING_KEY')},
            REMOTE_MODEL_SIGNATURE_REQUIRED_PREFIXES=['/api/internal/'],
            REMOTE_MODEL_SIGNATURE_NONCE_STORE=(
                'remote_framework.signing.DjangoCacheNonceStore'),
            REMOTE_MODEL_DEADLINE=5.0,
        )

        assert result.critical == 0, result.codes()
        assert result.warnings == 0, result.codes()
        assert not result.failed(strict=True)

    def test_a_check_that_raises_does_not_take_the_run_down(self):
        def exploding(audit):
            raise RuntimeError('nope')
            yield  # pragma: no cover - never reached

        result = doctor.run(settings=RemoteSettings(), django=django(),
                            checks=[exploding])

        assert result.codes() == ['doctor.check-failed']
        assert 'RuntimeError: nope' in result.findings[0].detail

    def test_findings_come_out_worst_first(self):
        result = report(REMOTE_MODEL_BASE_URL='',
                        REMOTE_MODEL_PIN_ADDRESS=False)
        levels = [doctor.LEVEL_ORDER[f.level] for f in result.findings]

        assert levels == sorted(levels)

    def test_only_critical_findings_fail_a_build_by_default(self):
        result = report(REMOTE_MODEL_PIN_ADDRESS=False)

        assert result.warnings
        assert not result.failed()
        assert result.failed(strict=True)

    def test_every_check_declares_a_real_level_and_a_code(self):
        result = report(REMOTE_MODEL_BASE_URL='')

        for finding in result.findings:
            assert finding.level in doctor.LEVEL_ORDER
            assert finding.code == finding.code.lower()
            assert '.' in finding.code
            assert finding.summary

    def test_the_report_serialises(self):
        payload = report(REMOTE_MODEL_BASE_URL='').as_dict()

        assert json.dumps(payload)
        assert payload['counts']['critical'] == 1
        assert payload['checks'] == len(doctor.CHECKS)


# --- SERVICES ---------------------------------------------------------------

class TestServices:
    def test_an_unknown_key_in_a_section_is_critical(self):
        finding = find('services.malformed', REMOTE_SERVICES={
            'catalogo': {'url': 'https://catalogo.test/api', 'signing_kye': 'x'}})

        assert finding.level == doctor.CRITICAL
        assert 'signing_kye' in finding.summary

    def test_a_section_that_is_not_a_dict_is_critical(self):
        assert find('services.malformed', REMOTE_SERVICES={
            'catalogo': 'https://catalogo.test/api'}).level == doctor.CRITICAL

    def test_each_service_is_audited_on_its_own_settings(self):
        # The global posture is fine; catalogo turns TLS verification off,
        # and the finding says which service did.
        result = report(REMOTE_SERVICES={
            'catalogo': {'url': 'https://catalogo.test/api', 'tls_verify': False}})
        summaries = [f.summary for f in result.findings if f.code == 'tls.verify-off']

        assert summaries and all(s.startswith('[catalogo] ') for s in summaries)

    def test_what_a_service_shares_with_the_globals_is_reported_once(self, monkeypatch):
        monkeypatch.setenv('HTTPS_PROXY', 'http://proxy.internal:3128')
        result = report(REMOTE_SERVICES={
            'catalogo': {'url': 'https://catalogo.test/api'},
            'facturacion': {'url': 'https://facturacion.test/api'}})

        assert result.codes().count('transport.proxy') == 1

    def test_a_signing_key_inherited_by_two_destinations_is_a_warning(self):
        finding = find('services.shared-credential',
                       REMOTE_MODEL_SIGNING_KEY='one-key-for-everyone',
                       REMOTE_SERVICES={
                           'catalogo': {'url': 'https://catalogo.test/api'},
                           'facturacion': {'url': 'https://facturacion.test/api',
                                           'signing_key': 'its-own'}})

        assert finding.level == doctor.WARNING
        # catalogo and the global base URL; facturacion has its own.
        assert 'catalogo' in finding.summary
        assert 'facturacion' not in finding.summary
        assert 'one-key-for-everyone' not in finding.summary + finding.detail

    def test_one_service_per_credential_says_nothing(self):
        assert 'services.shared-credential' not in codes(
            REMOTE_MODEL_BASE_URL='',
            REMOTE_MODEL_SIGNING_KEY='k',
            REMOTE_SERVICES={'catalogo': {'url': 'https://catalogo.test/api'}})


def test_identity_headers_from_named_callers_are_not_a_warning():
    # A list believes only those callers, for what they signed:
    # not the impersonation primitive that `True` is.
    assert find('identity.trusted-headers',
                REMOTE_MODEL_TRUST_IDENTITY_HEADERS=['pasarela']) is None
    assert 'callers' in find('identity.trusted-headers',
                             REMOTE_MODEL_TRUST_IDENTITY_HEADERS=True).fix


class TestAServiceConfiguredByItsSections:
    """Every destination in REMOTE_SERVICES, none global.

    The doctor gave CRITICAL `base-url.missing` and `identity.missing` for the
    globals of seven correct services, so it could not be a deploy gate.
    """

    SECTIONS = {
        'cuentas': {'url': 'http://cuentas:8000/api', 'signing_key': 'k' * 32,
                    'signing_key_id': 'pedidos'},
        'inventario': {'url': 'grpc://inventario-grpc:9000', 'signing_key': 'i' * 32,
                       'signing_key_id': 'pedidos'},
    }

    def audit(self, **values):
        return report(REMOTE_MODEL_BASE_URL='', REMOTE_MODEL_SECURITY_PROFILE='internal',
                      REMOTE_MODEL_DEADLINE=8, REMOTE_SERVICES=self.SECTIONS, **values)

    def test_a_correct_one_has_no_critical(self):
        result = self.audit()

        assert result.critical == 0, [f.summary for f in result.findings]
        assert not result.failed()

    def test_grpc_is_a_scheme(self):
        assert 'base-url.scheme' not in self.audit().codes()

    def test_grpc_in_the_clear_under_a_profile_that_wants_tls_is_critical(self):
        finding = find('base-url.plain-http',
                       REMOTE_MODEL_BASE_URL='grpc://inventario.test:9000')

        assert finding.level == doctor.CRITICAL

    def test_a_section_without_an_identity_is_still_critical(self):
        sections = {**self.SECTIONS, 'pagos': {'url': 'http://pagos:8000/api'}}
        finding = find('identity.missing', REMOTE_MODEL_BASE_URL='',
                       REMOTE_MODEL_SECURITY_PROFILE='internal', REMOTE_SERVICES=sections)

        assert finding.level == doctor.CRITICAL
        assert finding.summary.startswith('[pagos] ')

    def test_the_same_finding_for_several_services_is_said_once(self):
        result = self.audit()
        clipped = [f.summary for f in result.findings
                   if f.code == 'resilience.retries-clipped']

        assert len(clipped) <= 1
        assert all(s.startswith('[cuentas, inventario] ') for s in clipped)


class TestAServiceThatOnlyAnswers:
    def test_it_is_a_note_and_the_outbound_checks_are_skipped(self):
        result = report(django(MIDDLEWARE=['remote_framework.middleware.RemoteSignatureMiddleware']),
                        REMOTE_MODEL_BASE_URL='', REMOTE_MODEL_SECURITY_PROFILE='internal',
                        REMOTE_MODEL_DEADLINE=8, REMOTE_MODEL_SIGNING_KEYS={'pedidos': 'k' * 32})

        assert result.critical == 0, [(f.code, f.summary) for f in result.findings]
        assert 'base-url.none' in result.codes()
        assert not {'identity.missing', 'resilience.retries-clipped',
                    'allowed-hosts.unset'} & set(result.codes())

    def test_with_nothing_at_all_a_missing_url_is_still_critical(self):
        assert find('base-url.missing', REMOTE_MODEL_BASE_URL='').level == doctor.CRITICAL


def test_auditing_nothing_says_so():
    # No Django and no source: the report is about the library's defaults,
    # not about the service, and has to say it.
    result = doctor.run(settings=Settings(), django=None)

    assert find_in(result, 'config.nothing-read').level == doctor.WARNING
    assert 'config.nothing-read' not in codes()


def find_in(result, code):
    return next(f for f in result.findings if f.code == code)


class TestTheIdempotencyFingerprint:
    """What ties a key to its body is keyed, or says it is not."""

    STORE = 'remote_framework.idempotency.MemoryIdempotencyStore'

    def test_answers_kept_without_a_secret_are_a_note(self):
        finding = find('idempotency.unkeyed', REMOTE_MODEL_IDEMPOTENCY_STORE=self.STORE)

        assert finding.level == doctor.NOTE
        assert 'REMOTE_MODEL_IDEMPOTENCY_SECRET' in finding.fix

    def test_a_strong_secret_says_nothing(self):
        found = codes(REMOTE_MODEL_IDEMPOTENCY_STORE=self.STORE,
                      REMOTE_MODEL_IDEMPOTENCY_SECRET='k' * 40)

        assert 'idempotency.unkeyed' not in found and 'idempotency.weak-secret' not in found

    @pytest.mark.parametrize('secret', ['changeme', 'corto'])
    def test_a_weak_secret_is_a_warning(self, secret):
        finding = find('idempotency.weak-secret', REMOTE_MODEL_IDEMPOTENCY_STORE=self.STORE,
                       REMOTE_MODEL_IDEMPOTENCY_SECRET=secret)

        assert finding.level == doctor.WARNING
        assert secret not in finding.summary + finding.detail

    def test_a_reference_not_read_is_not_judged(self):
        found = codes(REMOTE_MODEL_IDEMPOTENCY_STORE=self.STORE,
                      REMOTE_MODEL_IDEMPOTENCY_SECRET=EnvSecret('NOT_SET_ANYWHERE_X'),
                      read_secrets=False)

        assert 'idempotency.unkeyed' not in found and 'idempotency.weak-secret' not in found

    def test_no_store_no_finding(self):
        assert 'idempotency.unkeyed' not in codes()

    def test_it_is_a_secret_setting(self):
        from remote_framework.config import SECRET_SETTINGS
        assert 'REMOTE_MODEL_IDEMPOTENCY_SECRET' in SECRET_SETTINGS


class TestTheRateLimits:
    REDIS = 'remote_framework.redis.RedisRateLimitStore'

    def test_counting_per_process_is_a_note(self):
        assert find('limits.store-local', REMOTE_MODEL_RATE_LIMITS='100/s').level == doctor.NOTE
        assert 'limits.store-local' not in codes()

    def test_a_shared_store_says_nothing(self):
        assert not {code for code in codes(
            REMOTE_MODEL_RATE_LIMITS={'*': '5/m'}, REMOTE_MODEL_RATE_LIMIT_STORE=self.REDIS,
            REMOTE_MODEL_REDIS_URL='rediss://cache/0') if code.startswith('limits.')}

    def test_what_refuses_to_start_is_critical(self):
        assert find('limits.unreadable', REMOTE_MODEL_RATE_LIMITS='fast'
                    ).level == doctor.CRITICAL
        assert find('limits.store-unimportable', REMOTE_MODEL_RATE_LIMITS='1/s',
                    REMOTE_MODEL_RATE_LIMIT_STORE='nowhere.Store').level == doctor.CRITICAL
        assert find('redis.no-url', REMOTE_MODEL_RATE_LIMITS='1/s',
                    REMOTE_MODEL_RATE_LIMIT_STORE=self.REDIS).level == doctor.CRITICAL
