"""Mutual TLS, and the workload identity that makes it worth having.

A bearer token proves that whoever holds it once obtained it. A client
certificate proves that the process on the other end holds a private key it
never sent anywhere. On a pod network that difference is the whole security
model, which is why the `internal` profile accepts a client certificate as the
identity it demands.

Three things live here.

**`cert=` and `verify=`, exposed and checked at construction.** A path that
does not exist becomes a ``ConfigurationError`` when the backend is built,
naming the path -- not an opaque ``SSLError`` on the first request of the
night. Turning verification off is refused outside the `dev` profile, in the
same spirit as the rest of this library: the error points at a profile, never
at an off switch.

**Rotation.** A SPIFFE workload certificate is short-lived by design; SPIRE
rewrites it on disk roughly hourly. ``requests`` reads ``session.cert`` per
request, but the TLS handshake happens once per *connection*, so a pooled
connection keeps presenting the certificate it was opened with -- and when the
old one expires the calls start failing with nothing in the configuration
having changed. :class:`RotationWatcher` notices the files moved and the
backend drops the pool.

**Peer identity.** A SPIFFE ID lives in the certificate's URI SAN
(``spiffe://trust-domain/workload``), and standard TLS verification does not
look there: it matches a hostname against the DNS SANs, which a SPIFFE
certificate often does not have at all. So configuring an expected identity
replaces the hostname check rather than merely relaxing it -- the connection
is refused unless the peer presents an SVID that matches. Refusing to
verify a hostname *and* not checking the identity would be a downgrade; doing
both is not.

What is deliberately not here: the SPIFFE Workload API. Fetching an SVID over
the agent's gRPC socket needs a gRPC stack this library does not carry. The
file-based mode this module supports is what a SPIFFE Helper sidecar produces,
and it is how most deployments feed certificates to a process that is not
SPIFFE-aware.
"""

from __future__ import annotations

import contextlib
import os
import time
from collections.abc import Callable, Iterable, Mapping
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlparse

from .exceptions import ConfigurationError, SecurityError

if TYPE_CHECKING:
    import ssl

    from .security import SecurityProfile

#: URI scheme of a SPIFFE identity.
SPIFFE_SCHEME = 'spiffe'

#: Seconds between two checks of the certificate files on disk. Rotation
#: happens on the order of an hour, so this is already far more often than it
#: needs to be; the point is to bound the syscalls, not to catch the change
#: within milliseconds.
ROTATION_CHECK_INTERVAL = 5.0


def parse_spiffe_id(value: object) -> tuple[str, str] | None:
    """Return ``(trust_domain, path)`` for a SPIFFE ID, or ``None``.

    Deliberately strict: a trust domain is what authorises an identity, so
    anything that is not unambiguously ``spiffe://domain/path`` is not treated
    as an identity at all.
    """
    if not isinstance(value, str):
        return None
    parsed = urlparse(value)
    if parsed.scheme != SPIFFE_SCHEME or not parsed.netloc:
        return None
    # A SPIFFE ID carries no user info, port, query or fragment.
    if any((parsed.query, parsed.fragment, parsed.params)):
        return None
    if '@' in parsed.netloc or ':' in parsed.netloc:
        return None
    return parsed.netloc.lower(), parsed.path


def spiffe_ids_of(peercert: Mapping[str, Any] | None) -> tuple[str, ...]:
    """Every SPIFFE ID in a peer certificate's URI SANs.

    ``peercert`` is what :meth:`ssl.SSLSocket.getpeercert` returns. It is an
    empty mapping when the certificate was not verified, which is why an
    unverified connection can never satisfy an identity requirement.
    """
    return tuple(
        value
        for kind, value in (peercert or {}).get('subjectAltName', ())
        if kind == 'URI' and parse_spiffe_id(value) is not None
    )


class SpiffeVerifier:
    """Requires the peer to present an acceptable SPIFFE identity.

    ``allowed_ids`` is an exact allowlist; ``trust_domain`` accepts any
    identity issued by one authority. At least one must be given -- a verifier
    that accepts everything is worse than no verifier, because it turns the
    hostname check off and puts nothing in its place.
    """

    #: The hostname check is not weakened, it is *replaced*: this is a
    #: stricter question than "does the name match a DNS SAN".
    replaces_hostname_check = True

    def __init__(self, trust_domain: str | None = None,
                 allowed_ids: Iterable[str] | None = None) -> None:
        self.trust_domain = trust_domain.lower() if trust_domain else None
        self.allowed_ids = frozenset(allowed_ids or ())

        for identity in self.allowed_ids:
            if parse_spiffe_id(identity) is None:
                raise ConfigurationError(
                    f"'{identity}' is not a SPIFFE ID. Expected the form "
                    f"'spiffe://trust-domain/workload'."
                )
        if self.trust_domain is None and not self.allowed_ids:
            raise ConfigurationError(
                'A SPIFFE verifier needs a trust domain or an allowlist of '
                'identities. Without one it would accept any peer while '
                'having replaced the hostname check.'
            )

    def accepts(self, identity: str) -> bool:
        """Whether ``identity`` satisfies this verifier."""
        if identity in self.allowed_ids:
            return True
        if self.trust_domain is None:
            return False
        parsed = parse_spiffe_id(identity)
        return parsed is not None and parsed[0] == self.trust_domain

    def verify(self, sock: ssl.SSLSocket | ssl.SSLObject) -> None:
        """Raise :class:`SecurityError` unless the peer's SVID is acceptable."""
        presented = spiffe_ids_of(sock.getpeercert())
        if not presented:
            raise SecurityError(
                f"The peer presented no verified SPIFFE identity, and "
                f"{self._expectation()} was required. A SPIFFE ID travels in "
                f"the certificate's URI SAN; a certificate without one cannot "
                f"satisfy a workload identity requirement."
            )
        if not any(self.accepts(identity) for identity in presented):
            raise SecurityError(
                f"The peer's SPIFFE identity is not accepted: presented "
                f"{', '.join(presented)}, but {self._expectation()} was "
                f"required."
            )

    def _expectation(self) -> str:
        if self.allowed_ids and self.trust_domain:
            return (f"one of {', '.join(sorted(self.allowed_ids))} or any "
                    f"identity from '{self.trust_domain}'")
        if self.allowed_ids:
            return f"one of {', '.join(sorted(self.allowed_ids))}"
        return f"an identity from trust domain '{self.trust_domain}'"

    def __repr__(self) -> str:
        return (f'<SpiffeVerifier trust_domain={self.trust_domain!r} '
                f'allowed={len(self.allowed_ids)}>')


class TLSConfig:
    """Resolved TLS posture for one backend.

    Everything is checked here, at construction, because every one of these
    mistakes is otherwise invisible until a request fails: a path with a typo,
    a key without its certificate, an identity requirement over a connection
    nobody verifies.
    """

    __slots__ = ('client_cert', 'client_key', 'ca_bundle', 'verify',
                 'spiffe_verifier')

    client_cert: str | None
    client_key: str | None
    ca_bundle: str | None
    verify: bool
    spiffe_verifier: SpiffeVerifier | None

    def __init__(self, client_cert: str | os.PathLike[str] | None = None,
                 client_key: str | os.PathLike[str] | None = None,
                 ca_bundle: str | os.PathLike[str] | None = None,
                 verify: bool = True, spiffe_trust_domain: str | None = None,
                 spiffe_allowed_ids: Iterable[str] | None = None,
                 profile: SecurityProfile | None = None) -> None:
        self.client_cert = self._existing_path(client_cert, 'client certificate')
        self.client_key = self._existing_path(client_key, 'client private key')
        self.ca_bundle = self._existing_path(ca_bundle, 'CA bundle',
                                             allow_directory=True)
        self.verify = bool(verify)

        if self.client_key and not self.client_cert:
            raise ConfigurationError(
                'REMOTE_MODEL_TLS_CLIENT_KEY was given without '
                'REMOTE_MODEL_TLS_CLIENT_CERT. A key on its own presents no '
                'identity.'
            )

        if not self.verify:
            self._refuse_unverified(profile)

        if spiffe_trust_domain or spiffe_allowed_ids:
            if not self.verify:
                raise SecurityError(
                    'A SPIFFE identity cannot be required while TLS '
                    'verification is off. An unverified chain proves nothing '
                    'about the certificate the identity is read from, so the '
                    'check would be theatre.'
                )
            self.spiffe_verifier = SpiffeVerifier(
                trust_domain=spiffe_trust_domain,
                allowed_ids=spiffe_allowed_ids)
        else:
            self.spiffe_verifier = None

    # --- WHAT `requests` NEEDS ---

    @property
    def requests_cert(self) -> str | tuple[str, str] | None:
        """The value for ``session.cert``: ``None``, a path, or a pair."""
        if not self.client_cert:
            return None
        if self.client_key:
            return (self.client_cert, self.client_key)
        return self.client_cert

    @property
    def requests_verify(self) -> bool | str:
        """The value for ``session.verify``: ``False``, a bundle path, or ``True``."""
        if not self.verify:
            return False
        return self.ca_bundle or True

    # --- QUERIES ---

    @property
    def presents_identity(self) -> bool:
        """Whether this backend proves who it is at the transport layer.

        A client certificate is an identity the `internal` profile accepts: it
        is a private key the process holds and never sends, which is a
        stronger claim than any header this library could add.
        """
        return self.client_cert is not None

    @property
    def is_configured(self) -> bool:
        """Whether anything here differs from `requests`' defaults."""
        return bool(self.client_cert or self.ca_bundle or not self.verify
                    or self.spiffe_verifier)

    def material_paths(self) -> tuple[str, ...]:
        """The files whose contents can be rotated underneath us."""
        return tuple(path for path in (self.client_cert, self.client_key,
                                       self.ca_bundle)
                     if path and os.path.isfile(path))

    # --- INTERNALS ---

    @staticmethod
    def _existing_path(value: str | os.PathLike[str] | None, what: str,
                       allow_directory: bool = False) -> str | None:
        if value is None:
            return None
        path = os.fspath(value)
        # A CA bundle may be a directory of hashed certificates, which is what
        # `openssl rehash` produces and what `verify=` accepts.
        exists = os.path.exists(path) if allow_directory else os.path.isfile(path)
        if not exists:
            raise ConfigurationError(
                f"The {what} '{path}' does not exist. Configuring TLS against "
                f"a path that is not there fails on the first request, with an "
                f"SSL error that says nothing about the cause."
            )
        return path

    @staticmethod
    def _refuse_unverified(profile: SecurityProfile | None) -> None:
        if profile is not None and getattr(profile, 'name', None) == 'dev':
            return
        name = getattr(profile, 'name', 'public')
        raise SecurityError(
            f"REMOTE_MODEL_TLS_VERIFY=False disables certificate "
            f"verification, which makes TLS decorative: any host that can "
            f"answer is accepted. Security profile '{name}' refuses it. For "
            f"local work against a self-signed service, point "
            f"REMOTE_MODEL_TLS_CA_BUNDLE at its CA instead, or use the 'dev' "
            f"profile if you mean it."
        )

    def __repr__(self) -> str:
        return (f'<TLSConfig cert={bool(self.client_cert)} '
                f'verify={self.requests_verify!r} '
                f'spiffe={self.spiffe_verifier is not None}>')


def client_context(tls: TLSConfig) -> ssl.SSLContext:
    """The TLS posture of a :class:`TLSConfig`, as a context of the standard library."""
    import ssl
    verify = tls.requests_verify
    if verify is False:
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    elif isinstance(verify, str):
        directory = os.path.isdir(verify)
        context = ssl.create_default_context(cafile=None if directory else verify,
                                             capath=verify if directory else None)
    else:
        import certifi
        context = ssl.create_default_context(cafile=certifi.where())
    if tls.client_cert:
        context.load_cert_chain(tls.client_cert, tls.client_key)
    verifier = tls.spiffe_verifier
    if verifier is not None and verifier.replaces_hostname_check and verify is not False:
        # A workload certificate usually has no DNS SAN; whoever opens the
        # connection runs the SPIFFE check in place of the hostname match, never
        # just without it.
        context.check_hostname = False
    return context


def read_material(certificate: str | None, key: str | None,
                  ca: str | None) -> tuple[bytes | None, bytes | None, bytes | None]:
    """The three files, read whole and belonging together, or :class:`OSError`.

    For a library that takes the bytes and keeps them, as grpcio does. Rotation
    replaces the files one at a time, and a key that is not its certificate's is
    not refused there: every connection made with the pair fails, for as long as
    it is kept.
    """
    import ssl

    def read() -> tuple[bytes | None, ...]:
        contents: list[bytes | None] = []
        # A key kept inside the certificate file is how `requests` takes it too.
        for path in (certificate, (key or certificate) if certificate else None, ca):
            if path is None:
                contents.append(None)
                continue
            with open(path, 'rb') as handle:
                contents.append(handle.read())
        return tuple(contents)

    before = read()
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    with contextlib.suppress(ssl.SSLError):     # LibreSSL has no levels
        # It opens no connection: whether a key is long enough is for those that do.
        context.set_ciphers('DEFAULT:@SECLEVEL=0')
    if certificate:
        # A password of none, for an encrypted key to be an error and not a
        # question on the terminal.
        context.load_cert_chain(certificate, key, password='')
    if ca:
        context.load_verify_locations(cafile=ca)
    if read() != before:
        raise OSError('the certificate files were replaced while they were being read')
    return cast('tuple[bytes | None, bytes | None, bytes | None]', before)


class RotationWatcher:
    """Notices that certificate files on disk have been replaced.

    Short-lived certificates are the point of SPIFFE, and the failure they
    cause is quiet: ``session.cert`` still names the right paths, the files on
    disk are fresh, and yet every call keeps presenting the certificate the
    pooled connection was opened with until it expires. This is what turns
    that into a pool reset.
    """

    def __init__(self, paths: Iterable[str], interval: float = ROTATION_CHECK_INTERVAL,
                 clock: Callable[[], float] | None = None) -> None:
        self._paths = tuple(paths)
        self._interval = interval
        self._clock = clock or time.monotonic
        self._checked_at = self._clock()
        self._state = self._read()

    def _read(self) -> tuple[tuple[str, int | None, int | None], ...]:
        """A cheap identity for the current material.

        Size and modification time, not a hash of the contents: this runs on
        the request path, and a rotation that produced a byte-identical file
        would not have changed anything worth reopening a connection for.
        """
        state: list[tuple[str, int | None, int | None]] = []
        for path in self._paths:
            try:
                info = os.stat(path)
                state.append((path, info.st_mtime_ns, info.st_size))
            except OSError:
                # Mid-rotation the file can be absent for an instant. Recording
                # that as a distinct state means the next check sees a change
                # and the pool is reset once the new file lands.
                state.append((path, None, None))
        return tuple(state)

    def rotated(self) -> bool:
        """Whether the material changed since the last time this said so."""
        if not self._paths:
            return False
        now = self._clock()
        if now - self._checked_at < self._interval:
            return False
        self._checked_at = now

        state = self._read()
        if state == self._state:
            return False
        self._state = state
        return True

    def again(self) -> None:
        """Say so at the next check too: what was there could not be used yet."""
        self._state = ()
