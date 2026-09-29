"""The test certificate authority has to look like a real one.

`tests/certs.py` is test infrastructure, and a defect in it looks exactly like
a defect in the library: thirteen mTLS tests failed on the CI runners with
`certificate verify failed: Missing Authority Key Identifier` while passing
locally, because the CA issued certificates that did not say which key had
signed them. OpenSSL 3.5 refuses such a chain; the older OpenSSL on the
machine the suite was written on did not.

So the shape of the certificates is asserted here, where it needs no
particular OpenSSL to be caught.
"""
import pytest

pytest.importorskip('cryptography')

from cryptography import x509  # noqa: E402
from cryptography.x509.oid import ExtendedKeyUsageOID  # noqa: E402

from tests.certs import Authority, write_pem  # noqa: E402


@pytest.fixture(scope='module')
def authority():
    return Authority('test-ca')


@pytest.fixture(scope='module')
def issued(authority):
    return authority.issue('catalog', dns_names=['catalog.test'])


def extension(certificate, cls):
    return certificate.extensions.get_extension_for_class(cls).value


class TestTheAuthority:
    def test_it_is_a_certificate_authority(self, authority):
        constraints = extension(authority.certificate, x509.BasicConstraints)

        assert constraints.ca is True

    def test_it_may_sign_certificates(self, authority):
        assert extension(authority.certificate, x509.KeyUsage).key_cert_sign

    def test_it_publishes_a_subject_key_identifier(self, authority):
        # Without this there is nothing for an issued certificate to point at.
        assert extension(authority.certificate, x509.SubjectKeyIdentifier).digest


class TestAnIssuedCertificate:
    def test_it_is_not_a_certificate_authority(self, issued):
        _, certificate = issued

        assert extension(certificate, x509.BasicConstraints).ca is False

    def test_it_names_the_key_that_signed_it(self, authority, issued):
        # The extension whose absence OpenSSL 3.5 rejects outright.
        _, certificate = issued
        authority_key = extension(certificate, x509.AuthorityKeyIdentifier)

        assert authority_key.key_identifier == \
            authority.subject_key_identifier.digest

    def test_it_has_its_own_subject_key_identifier(self, issued):
        _, certificate = issued

        assert extension(certificate, x509.SubjectKeyIdentifier).digest

    def test_it_is_usable_for_both_ends_of_a_handshake(self, issued):
        # The same certificate factory issues server and client identities.
        _, certificate = issued
        usage = extension(certificate, x509.ExtendedKeyUsage)

        assert ExtendedKeyUsageOID.SERVER_AUTH in usage
        assert ExtendedKeyUsageOID.CLIENT_AUTH in usage

    def test_a_spiffe_identity_goes_in_a_uri_san(self, authority):
        identity = 'spiffe://example.test/ns/default/sa/catalog'
        _, certificate = authority.issue('catalog', spiffe_id=identity)
        names = extension(certificate, x509.SubjectAlternativeName)

        assert names.get_values_for_type(x509.UniformResourceIdentifier) == \
            [identity]
        # A real SVID often carries no DNS name at all, which is the whole
        # reason the hostname check cannot be the one that matters.
        assert names.get_values_for_type(x509.DNSName) == []


class TestWhatReachesDisk:
    def test_a_certificate_and_its_key_land_in_one_file(self, issued, tmp_path):
        key, certificate = issued

        path = write_pem(tmp_path / 'server.pem', certificate=certificate,
                         key=key)
        content = open(path, encoding='utf-8').read()

        assert 'BEGIN CERTIFICATE' in content
        assert 'PRIVATE KEY' in content

    def test_a_ca_file_carries_no_key(self, authority, tmp_path):
        path = write_pem(tmp_path / 'ca.pem',
                         certificate=authority.certificate)
        content = open(path, encoding='utf-8').read()

        assert 'BEGIN CERTIFICATE' in content
        assert 'PRIVATE KEY' not in content
