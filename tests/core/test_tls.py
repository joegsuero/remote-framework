"""The TLS posture: what is refused at construction, and what a peer must prove.

Nothing here opens a socket. The real handshakes live in
``tests/integration/backend/test_mtls.py``; this file covers the decisions made
before one, which is where a misconfiguration turns into an opaque `SSLError`
hours later instead of an error that names the problem.
"""
import pytest

from remote_framework.backends.exceptions import ConfigurationError
from remote_framework.exceptions import SecurityError
from remote_framework.security import PROFILES
from remote_framework.tls import (
    RotationWatcher,
    SpiffeVerifier,
    TLSConfig,
    parse_spiffe_id,
    spiffe_ids_of,
)

SPIFFE_ID = 'spiffe://example.test/ns/default/sa/catalog'


@pytest.fixture
def material(tmp_path):
    """A directory holding files that stand in for certificate material."""
    cert = tmp_path / 'client.pem'
    cert.write_text('-- not really a certificate --')
    key = tmp_path / 'client.key'
    key.write_text('-- not really a key --')
    ca = tmp_path / 'ca.pem'
    ca.write_text('-- not really a CA --')
    return {'cert': str(cert), 'key': str(key), 'ca': str(ca),
            'dir': str(tmp_path)}


class TestParsingASpiffeId:
    def test_a_well_formed_id_yields_domain_and_path(self):
        assert parse_spiffe_id(SPIFFE_ID) == (
            'example.test', '/ns/default/sa/catalog')

    def test_the_trust_domain_is_case_folded(self):
        # DNS names are case-insensitive and a trust domain looks like one.
        # Two spellings of the same authority must not be two authorities.
        assert parse_spiffe_id('spiffe://Example.TEST/x')[0] == 'example.test'

    @pytest.mark.parametrize('value', [
        'https://example.test/x',            # not a SPIFFE ID at all
        'spiffe:///no-trust-domain',         # the domain is what authorises
        'spiffe://example.test:443/x',       # a SPIFFE ID carries no port
        'spiffe://user@example.test/x',      # nor user info
        'spiffe://example.test/x?a=b',       # nor a query
        'spiffe://example.test/x#frag',      # nor a fragment
        '',
        None,
        42,
    ])
    def test_anything_ambiguous_is_not_an_identity(self, value):
        # Strict on purpose: a trust domain is what authorises an identity, so
        # a string that could be read two ways is not read at all.
        assert parse_spiffe_id(value) is None


class TestReadingIdsFromACertificate:
    def test_it_finds_the_uri_san(self):
        peercert = {'subjectAltName': (('URI', SPIFFE_ID),)}

        assert spiffe_ids_of(peercert) == (SPIFFE_ID,)

    def test_dns_names_are_not_identities(self):
        peercert = {'subjectAltName': (('DNS', 'catalog.internal'),)}

        assert spiffe_ids_of(peercert) == ()

    def test_a_non_spiffe_uri_is_ignored(self):
        peercert = {'subjectAltName': (('URI', 'https://example.test/'),)}

        assert spiffe_ids_of(peercert) == ()

    def test_an_unverified_peer_has_no_identity(self):
        # `getpeercert()` returns an empty mapping when the certificate was
        # not verified. An identity read from an unverified chain is not one.
        assert spiffe_ids_of({}) == ()
        assert spiffe_ids_of(None) == ()


class TestTheSpiffeVerifier:
    def test_an_exact_id_is_accepted(self):
        verifier = SpiffeVerifier(allowed_ids=[SPIFFE_ID])

        assert verifier.accepts(SPIFFE_ID)

    def test_any_id_from_the_trust_domain_is_accepted(self):
        verifier = SpiffeVerifier(trust_domain='example.test')

        assert verifier.accepts('spiffe://example.test/ns/other/sa/billing')

    def test_another_trust_domain_is_refused(self):
        verifier = SpiffeVerifier(trust_domain='example.test')

        assert not verifier.accepts('spiffe://evil.test/ns/default/sa/catalog')

    def test_an_allowlist_does_not_admit_its_neighbours(self):
        verifier = SpiffeVerifier(allowed_ids=[SPIFFE_ID])

        assert not verifier.accepts('spiffe://example.test/ns/default/sa/other')

    def test_it_refuses_to_exist_without_a_requirement(self):
        # A verifier that accepts everything is worse than none, because it
        # has already replaced the hostname check by the time it says yes.
        with pytest.raises(ConfigurationError, match='trust domain or an allowlist'):
            SpiffeVerifier()

    def test_a_malformed_allowlist_entry_is_refused(self):
        with pytest.raises(ConfigurationError, match='is not a SPIFFE ID'):
            SpiffeVerifier(allowed_ids=['catalog.internal'])

    def test_it_says_it_replaces_the_hostname_check(self):
        assert SpiffeVerifier(trust_domain='example.test').replaces_hostname_check


class _FakeSocket:
    def __init__(self, peercert):
        self._peercert = peercert

    def getpeercert(self):
        return self._peercert


class TestWhatTheVerifierRefuses:
    def test_a_matching_peer_passes(self):
        verifier = SpiffeVerifier(trust_domain='example.test')

        verifier.verify(_FakeSocket({'subjectAltName': (('URI', SPIFFE_ID),)}))

    def test_a_peer_without_an_svid_is_refused(self):
        verifier = SpiffeVerifier(trust_domain='example.test')

        with pytest.raises(SecurityError, match='no verified SPIFFE identity'):
            verifier.verify(
                _FakeSocket({'subjectAltName': (('DNS', 'catalog'),)}))

    def test_the_wrong_identity_names_both_sides(self):
        # The message has to say what arrived and what was wanted, or the
        # first person to see it in production learns nothing from it.
        verifier = SpiffeVerifier(allowed_ids=[SPIFFE_ID])
        intruder = 'spiffe://example.test/ns/default/sa/intruder'

        with pytest.raises(SecurityError) as caught:
            verifier.verify(
                _FakeSocket({'subjectAltName': (('URI', intruder),)}))

        assert intruder in str(caught.value)
        assert SPIFFE_ID in str(caught.value)

    def test_one_acceptable_id_among_several_is_enough(self):
        verifier = SpiffeVerifier(allowed_ids=[SPIFFE_ID])

        verifier.verify(_FakeSocket({'subjectAltName': (
            ('URI', 'spiffe://other.test/x'), ('URI', SPIFFE_ID))}))


class TestTheConfigurationIsCheckedEarly:
    def test_a_missing_certificate_names_the_path(self, tmp_path):
        missing = str(tmp_path / 'nope.pem')

        with pytest.raises(ConfigurationError, match='nope.pem'):
            TLSConfig(client_cert=missing)

    def test_a_key_without_a_certificate_is_refused(self, material):
        with pytest.raises(ConfigurationError, match='presents no identity'):
            TLSConfig(client_key=material['key'])

    def test_a_ca_bundle_may_be_a_directory(self, material):
        # `openssl rehash` produces a directory of certificates, and `verify=`
        # accepts one.
        config = TLSConfig(ca_bundle=material['dir'])

        assert config.requests_verify == material['dir']

    def test_a_certificate_and_key_travel_as_a_pair(self, material):
        config = TLSConfig(client_cert=material['cert'],
                           client_key=material['key'])

        assert config.requests_cert == (material['cert'], material['key'])

    def test_a_combined_file_travels_alone(self, material):
        config = TLSConfig(client_cert=material['cert'])

        assert config.requests_cert == material['cert']

    def test_the_default_is_ordinary_verification(self):
        config = TLSConfig()

        assert config.requests_cert is None
        assert config.requests_verify is True
        assert config.is_configured is False


class TestTurningVerificationOff:
    def test_it_is_refused_outside_dev(self, material):
        with pytest.raises(SecurityError, match='makes TLS decorative'):
            TLSConfig(verify=False, profile=PROFILES['internal'])

    def test_the_message_offers_a_ca_bundle_instead(self):
        with pytest.raises(SecurityError, match='REMOTE_MODEL_TLS_CA_BUNDLE'):
            TLSConfig(verify=False, profile=PROFILES['public'])

    def test_dev_may_mean_it(self):
        config = TLSConfig(verify=False, profile=PROFILES['dev'])

        assert config.requests_verify is False

    def test_an_identity_over_an_unverified_chain_is_refused(self):
        # The identity is read from a certificate. If nothing checked the
        # chain, the certificate proves nothing and the check is theatre.
        with pytest.raises(SecurityError, match='theatre'):
            TLSConfig(verify=False, profile=PROFILES['dev'],
                      spiffe_trust_domain='example.test')


class TestWhatCountsAsAnIdentity:
    def test_a_client_certificate_is_one(self, material):
        assert TLSConfig(client_cert=material['cert']).presents_identity

    def test_a_ca_bundle_is_not(self, material):
        # Trusting the other side says nothing about who this side is.
        assert not TLSConfig(ca_bundle=material['ca']).presents_identity


class TestRotation:
    def test_nothing_to_watch_never_rotates(self):
        assert RotationWatcher(()).rotated() is False

    def test_unchanged_material_does_not_rotate(self, material):
        clock = iter([0, 100, 200]).__next__
        watcher = RotationWatcher([material['cert']], interval=1, clock=clock)

        assert watcher.rotated() is False

    def test_a_rewritten_file_rotates_once(self, material, tmp_path):
        clock = iter([0, 100, 200, 300]).__next__
        watcher = RotationWatcher([material['cert']], interval=1, clock=clock)
        # A new size is enough; mtime granularity is not something to bet on.
        (tmp_path / 'client.pem').write_text('-- a fresher certificate --')

        assert watcher.rotated() is True
        assert watcher.rotated() is False

    def test_checks_are_throttled(self, material, tmp_path):
        # This runs on the request path. Rotation happens hourly; stat-ing
        # three files per request to catch it a second sooner is not a trade
        # worth making.
        clock = iter([0, 0.1, 0.2]).__next__
        watcher = RotationWatcher([material['cert']], interval=5, clock=clock)
        (tmp_path / 'client.pem').write_text('-- a fresher certificate --')

        assert watcher.rotated() is False

    def test_a_file_that_vanishes_mid_rotation_is_a_change(self, material,
                                                           tmp_path):
        clock = iter([0, 100, 200]).__next__
        watcher = RotationWatcher([material['cert']], interval=1, clock=clock)
        (tmp_path / 'client.pem').unlink()

        # Recording the absence as its own state is what makes the *next*
        # check see the new file land and reset the pool then.
        assert watcher.rotated() is True
