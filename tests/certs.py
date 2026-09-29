"""Throwaway certificate authorities, for tests that speak real TLS.

Generated in-process rather than checked in: a committed PEM expires one day
and takes the suite down with it, on a morning nobody changed anything. It
also keeps the private keys in this file honest — they exist for the length of
one test session and never touch the repository.

Importing this module needs ``cryptography``; the tests that use it skip when
it is absent, the same way the OpenTelemetry adapter tests do.
"""

import datetime

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

#: Long enough that nobody has to think about it, short enough to be obviously
#: a test artefact.
VALIDITY = datetime.timedelta(days=3650)


def _now():
    return datetime.datetime.now(datetime.timezone.utc)


def _name(common_name):
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


class Authority:
    """A self-signed CA that can issue leaf certificates."""

    def __init__(self, common_name='test-ca'):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.name = _name(common_name)
        now = _now()
        self.certificate = (
            x509.CertificateBuilder()
            .subject_name(self.name)
            .issuer_name(self.name)
            .public_key(self.key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + VALIDITY)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None),
                           critical=True)
            .add_extension(x509.KeyUsage(
                digital_signature=True, content_commitment=False,
                key_encipherment=False, data_encipherment=False,
                key_agreement=False, key_cert_sign=True, crl_sign=True,
                encipher_only=False, decipher_only=False), critical=True)
            # A key identifier is not decoration. OpenSSL 3.5 refuses a chain
            # whose leaf does not say which key signed it
            # (`X509_V_ERR_MISSING_AUTHORITY_KEY_IDENTIFIER`), so a CA without
            # a subject key identifier cannot issue anything that verifies
            # there. It cost thirteen mTLS tests on the runners while passing
            # locally against an older OpenSSL.
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(
                    self.key.public_key()), critical=False)
            .sign(self.key, hashes.SHA256())
        )

    @property
    def subject_key_identifier(self):
        return self.certificate.extensions.get_extension_for_class(
            x509.SubjectKeyIdentifier).value

    def issue(self, common_name, dns_names=(), spiffe_id=None):
        """Issue a leaf certificate. Returns ``(key, certificate)``.

        ``spiffe_id`` goes into a URI SAN, which is where a SPIFFE identity
        lives — and a real SVID often has *no* DNS SAN at all, which is
        exactly why the hostname check cannot be the one that matters.
        """
        key = ec.generate_private_key(ec.SECP256R1())
        alt_names = [x509.DNSName(name) for name in dns_names]
        if spiffe_id:
            alt_names.append(x509.UniformResourceIdentifier(spiffe_id))

        now = _now()
        builder = (
            x509.CertificateBuilder()
            .subject_name(_name(common_name))
            .issuer_name(self.name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + VALIDITY)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None),
                           critical=True)
            .add_extension(x509.KeyUsage(
                digital_signature=True, content_commitment=False,
                key_encipherment=False, data_encipherment=False,
                key_agreement=False, key_cert_sign=False, crl_sign=False,
                encipher_only=False, decipher_only=False), critical=True)
            .add_extension(x509.ExtendedKeyUsage([
                ExtendedKeyUsageOID.SERVER_AUTH,
                ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(key.public_key()),
                critical=False)
            # Points at the CA's subject key identifier: this is the extension
            # whose absence OpenSSL 3.5 rejects outright.
            .add_extension(
                x509.AuthorityKeyIdentifier
                .from_issuer_subject_key_identifier(
                    self.subject_key_identifier),
                critical=False)
        )
        if alt_names:
            builder = builder.add_extension(
                x509.SubjectAlternativeName(alt_names), critical=False)
        return key, builder.sign(self.key, hashes.SHA256())


def write_pem(path, certificate=None, key=None):
    """Write certificate and/or key to ``path`` in PEM order."""
    chunks = []
    if certificate is not None:
        chunks.append(certificate.public_bytes(serialization.Encoding.PEM))
    if key is not None:
        chunks.append(key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption()))
    path.write_bytes(b''.join(chunks))
    return str(path)
