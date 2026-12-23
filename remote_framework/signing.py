"""HMAC request signing, and the replay protection that makes it worth doing.

A token says who is calling. A signature says that *this* request is the one
they made: nothing between here and there rewrote the body, changed the method
or moved it to a different path. On a network where TLS terminates at an
ingress and the last hop is plain HTTP, that is a different guarantee from the
one mTLS gives, and the two compose.

A signature alone is not enough, because a signature is replayable: anyone who
captures a valid signed request can send it again, unchanged, and it will
verify. So every signature carries a timestamp and a nonce, and the verifier
refuses anything old or anything it has already seen. Signing without both is
the mistake this module exists to not make.

**The signed material.** Method, path, query string, timestamp, nonce, a hash
of the body, and the headers that change what a write does
(:data:`COVERED_HEADERS`: the ``Idempotency-Key`` it runs once under, and the
values it is conditional on) -- joined with newlines under a version marker,
so the scheme can change without ambiguity about which one produced a given
signature. Signing happens on the *prepared* request, because that is the only
place where the query string and the body are what will actually be sent.

**The path is signed in one spelling.** ``/caf%C3%A9/`` on the wire is
``/café/`` by the time a WSGI or an ASGI server hands it over, so each side
signs the path percent-encoded afresh from its decoded form: what the service
routes on, however it was written on the way.

**Two versions travel together.** ``X-Signature`` is the first one, which
covers no header and which every deployed verifier checks. ``X-Signature-V2``
covers all of the above. A verifier that does not know it ignores it; one that
does must not be talked out of it by somebody who deletes the header, so the
nonce of a request that carries one says so (:data:`V2_NONCE`), and the nonce
is inside both signatures. A request whose nonce does not say so comes from a
caller not yet upgraded, and is held to the first version, as before.

**The host is not signed.** A caller sees a URL, a server sees a ``Host``
header, and every proxy in between is entitled to rewrite it, so signing it
would produce failures nobody can debug. The consequence is worth stating: a
signing key authorises requests to whoever holds it, so a key belongs to
exactly one pair of services. Sharing one key across three services lets any
of them replay the others' traffic.

**Who the request is for.** The identity headers (``X-User-Id``,
``X-Tenant-Id``) are not in the signed material above: which headers they are
is a setting, and a service whose settings do not name the caller's would
refuse every request instead of not believing the user. A signer that sends
them adds ``X-Signature-Identity`` instead: an HMAC of those
values, with the same key, bound to the request's nonce. A verifier that
does not know the header ignores it; one that does believes the identity
headers only when it matches.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import math
import os
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import quote, unquote_to_bytes

from .exceptions import ConfigurationError, SecurityError
from .secret import SecretRef, is_ref, reveal
from .wire import UNCHANGED_HEADER

#: One secret as settings hold it: the value, or a reference to it.
Secret = str | bytes | SecretRef

if TYPE_CHECKING:
    from typing import Protocol

    from requests import PreparedRequest

    class NonceStoreLike(Protocol):
        def add_if_new(self, nonce: str, ttl: float) -> bool: ...

    class HeaderGetter(Protocol):
        """Anything with ``get(name)``: a dict, or a case-insensitive lookup."""

        def get(self, name: str, /) -> str | None: ...

logger = logging.getLogger('remote_framework.signing')

#: Version marker for the canonical string. Bump it if the material changes.
SCHEME = 'remote-framework-v1'
#: The version that also covers :data:`COVERED_HEADERS`.
SCHEME_V2 = 'remote-framework-v2'

SIGNATURE_HEADER = 'X-Signature'
#: The signature under :data:`SCHEME_V2`, beside the first one.
SIGNATURE_V2_HEADER = 'X-Signature-V2'
TIMESTAMP_HEADER = 'X-Signature-Timestamp'
NONCE_HEADER = 'X-Signature-Nonce'
KEY_ID_HEADER = 'X-Signature-Key-Id'
#: Vouches for the identity headers a signed request carries.
IDENTITY_HEADER = 'X-Signature-Identity'

#: How the nonce of a request that carries :data:`SIGNATURE_V2_HEADER` starts.
#: Inside both signatures, so nobody on the way can delete the second one and
#: have the request pass on the first, which does not cover the headers.
V2_NONCE = 'v2.'

#: The headers a request's meaning depends on, in the order they are signed.
#: Changed on the way, the first makes a retried write run twice, and the
#: second makes a conditional update erase what somebody else wrote.
COVERED_HEADERS = ('Idempotency-Key', UNCHANGED_HEADER)

#: Version marker for what :data:`IDENTITY_HEADER` covers.
IDENTITY_SCHEME = 'remote-framework-identity-v1'

#: The identity headers a signer vouches for unless told otherwise.
DEFAULT_IDENTITY_HEADERS = ('X-User-Id', 'X-Tenant-Id')

#: How old a signature may be. Long enough for a slow request and a clock that
#: disagrees by a few seconds; short enough that a captured request stops
#: being useful quickly.
DEFAULT_MAX_AGE = 300.0

#: How far into the future a timestamp may be. Clocks drift in both
#: directions, and refusing a request because the caller's clock is two
#: seconds fast is an outage nobody can diagnose.
DEFAULT_FUTURE_TOLERANCE = 60.0


def _body_bytes(body: object) -> bytes:
    """The request body as bytes, for hashing."""
    if body is None:
        return b''
    if isinstance(body, bytes):
        return body
    if isinstance(body, str):
        return body.encode('utf-8')
    raise ConfigurationError(
        f'Cannot sign a request whose body is {type(body).__name__}. '
        f'Signing needs the bytes that will be sent, so a streamed or '
        f'file-like body cannot be signed.'
    )


def canonical_request(method: str, path: str, timestamp: int | str, nonce: str,
                      body: bytes | str | None) -> bytes:
    """The exact bytes a signature covers.

    Every component is fixed-shape or hashed, so no two different requests can
    produce the same string: a newline cannot appear in a method, a URL path,
    a timestamp, a nonce, or a hex digest.
    """
    digest = hashlib.sha256(_body_bytes(body)).hexdigest()
    return '\n'.join((
        SCHEME,
        method.upper(),
        path,
        str(timestamp),
        nonce,
        digest,
    )).encode('utf-8')


def request_target(path: str, query: str = '') -> str:
    """The path a server decoded, and its raw query string, as one URL again.

    What a door gives :meth:`SignatureVerifier.verify`. Put together as they
    are, a ``?`` that was ``%3F`` in the path would read as the start of the
    query string.
    """
    encoded = quote(path.encode('utf-8', 'surrogatepass'), safe='/')
    return f'{encoded}?{query}' if query else encoded


def _decoded(target: str) -> tuple[bytes, str]:
    """``(path, query)`` of a request target: the path decoded, the query as it is."""
    path, _, query = target.partition('?')
    return unquote_to_bytes(path.encode('utf-8', 'surrogatepass')) or b'/', query


def _header_line(headers: HeaderGetter | None, name: str) -> str:
    """One covered header, as signed: a header that is absent is not an empty one.

    Without the blanks around it, which HTTP drops on the way. A header value
    cannot hold a newline, so no two sets of headers produce the same lines.
    """
    value: str | bytes | None = None if headers is None else _lookup(headers, name)
    if value is None:
        return ''
    if isinstance(value, bytes):        # requests takes either
        value = value.decode('latin-1')
    return '=' + value.strip(' \t')


def canonical_request_v2(method: str, target: str, timestamp: int | str, nonce: str,
                         body: bytes | str | None,
                         headers: HeaderGetter | None = None) -> bytes:
    """The exact bytes :data:`SIGNATURE_V2_HEADER` covers.

    ``target`` is the path and query string as in the request line. A fixed
    number of lines, none of which can hold a newline.
    """
    path, query = _decoded(target)
    return '\n'.join((
        SCHEME_V2,
        method.upper(),
        quote(path, safe='/'),
        query,
        str(timestamp),
        nonce,
        hashlib.sha256(_body_bytes(body)).hexdigest(),
        *(_header_line(headers, name) for name in COVERED_HEADERS),
    )).encode('utf-8', 'surrogatepass')


def _secret_bytes(secret: str | bytes) -> bytes:
    return secret.encode('utf-8') if isinstance(secret, str) else secret


def sign(secret: str | bytes, method: str, path: str, timestamp: int | str,
         nonce: str, body: bytes | str | None) -> str:
    """The hex signature for one request."""
    return hmac.new(
        _secret_bytes(secret),
        canonical_request(method, path, timestamp, nonce, body),
        hashlib.sha256,
    ).hexdigest()


def sign_v2(secret: str | bytes, method: str, target: str, timestamp: int | str,
            nonce: str, body: bytes | str | None,
            headers: HeaderGetter | None = None) -> str:
    """The hex HMAC of :func:`canonical_request_v2`."""
    return hmac.new(
        _secret_bytes(secret),
        canonical_request_v2(method, target, timestamp, nonce, body, headers),
        hashlib.sha256,
    ).hexdigest()


def canonical_identity(nonce: str, values: tuple[str | None, ...]) -> bytes:
    """What :data:`IDENTITY_HEADER` covers: the request's nonce and each value.

    Positional, not by header name: a service that renames ``X-User-Id``
    still vouches for its user in the first place. An absent header and an
    empty one are the same value, as the server reads them. A header value
    cannot hold a newline, so no two lists produce the same string.
    """
    return '\n'.join((IDENTITY_SCHEME, nonce, *(value or '' for value in values))
                      ).encode('utf-8')


def sign_identity(secret: str | bytes, nonce: str, values: tuple[str | None, ...]) -> str:
    """The hex HMAC of :func:`canonical_identity`."""
    return hmac.new(_secret_bytes(secret), canonical_identity(nonce, values),
                    hashlib.sha256).hexdigest()


def _lookup(headers: HeaderGetter, name: str) -> str | None:
    """``headers[name]``, whatever its case: a plain dict here, a case-insensitive
    lookup there (which has no ``items`` to search, and needs none)."""
    value = headers.get(name)
    if value is not None:
        return value
    items = getattr(headers, 'items', None)
    if items is None:
        return None
    lowered = name.lower()
    for key, found in items():
        if str(key).lower() == lowered:
            return cast(str, found)
    return None


def new_nonce() -> str:
    """A value that will not repeat. 128 bits, url-safe."""
    return base64.urlsafe_b64encode(os.urandom(16)).rstrip(b'=').decode()


# --- THE CALLING SIDE -------------------------------------------------------

class RequestSigner:
    """Signs outbound requests. A ``requests`` auth hook.

    It is installed on ``session.auth`` rather than added as a header by the
    auth method, because the query string and the body are only final once
    ``requests`` has prepared the request -- ``params={...}`` does not appear
    in the URL this library builds, and signing a path without them would sign
    something other than what is sent.
    """

    def __init__(self, secret: str | bytes | SecretRef, key_id: str | None = None,
                 clock: Callable[[], float] | None = None,
                 identity_headers: tuple[str, ...] = DEFAULT_IDENTITY_HEADERS) -> None:
        # Resolved once here so a missing or unreadable secret fails while the
        # backend is being built. The reference itself is what is kept: it is
        # resolved again per request, through its cache, so a rotated key is
        # picked up without rebuilding anything.
        if not secret or not reveal(secret):
            raise ConfigurationError(
                'Request signing needs a shared secret. Set '
                'REMOTE_MODEL_SIGNING_KEY, or leave signing off.')
        self._secret = secret
        self.key_id = key_id
        self._clock = clock or time.time
        #: The headers :data:`IDENTITY_HEADER` vouches for, user first.
        self.identity_headers = tuple(identity_headers)

    @property
    def secret(self) -> str | bytes:
        return reveal(self._secret)

    def __repr__(self) -> str:
        source = self._secret if is_ref(self._secret) else 'a literal secret'
        return f'<RequestSigner key_id={self.key_id!r} from {source}>'

    def headers_for(self, method: str, path: str, body: bytes | str | None,
                    headers: HeaderGetter | None = None) -> dict[str, str]:
        """The signature headers for one request.

        ``headers`` are the ones the request already carries. Those of
        :data:`COVERED_HEADERS` are inside the signature, present or absent: a
        request sent with an ``Idempotency-Key`` that was not given here is
        refused, as one added on the way would be. When any of
        :attr:`identity_headers` is among them, :data:`IDENTITY_HEADER`
        vouches for them, so a service that believes this caller about its
        user can tell the value is the one this caller sent.
        """
        timestamp = int(self._clock())
        nonce = V2_NONCE + new_nonce()
        secret = self.secret
        signed = {
            SIGNATURE_HEADER: f'v1={sign(secret, method, path, timestamp, nonce, body)}',
            SIGNATURE_V2_HEADER:
                f'v2={sign_v2(secret, method, path, timestamp, nonce, body, headers)}',
            TIMESTAMP_HEADER: str(timestamp),
            NONCE_HEADER: nonce,
        }
        if self.key_id:
            signed[KEY_ID_HEADER] = self.key_id
        if headers:
            values = tuple(_lookup(headers, name) for name in self.identity_headers)
            if any(values):
                signed[IDENTITY_HEADER] = f'v1={sign_identity(secret, nonce, values)}'
        return signed

    def __call__(self, request: PreparedRequest) -> PreparedRequest:
        # A prepared request always has a method, and its body is bytes or text.
        request.headers.update(self.headers_for(
            cast(str, request.method), request.path_url,
            cast('bytes | str | None', request.body),
            cast('HeaderGetter', request.headers)))
        return request


# --- REMEMBERING WHAT HAS BEEN SEEN -----------------------------------------

class NonceStore:
    """In-memory record of nonces already accepted.

    Bounded and pruned, so a long-running process does not grow one entry per
    request forever.

    **It is per process.** Behind several workers, a replay that lands on a
    different worker than the original is not seen as one, which turns the
    replay window from "never" into "within ``max_age``, once per worker".
    Use :class:`DjangoCacheNonceStore` where that matters -- it is one line of
    configuration and the check becomes shared.
    """

    def __init__(self, max_entries: int = 100_000,
                 clock: Callable[[], float] | None = None) -> None:
        self._seen: dict[str, float] = {}
        self._lock = threading.Lock()
        self._max_entries = max_entries
        self._clock = clock or time.monotonic

    def add_if_new(self, nonce: str, ttl: float) -> bool:
        """Record ``nonce``. ``False`` means it had been seen already."""
        now = self._clock()
        with self._lock:
            self._prune(now)
            if self._seen.get(nonce, 0) > now:
                return False
            if len(self._seen) >= self._max_entries:
                # Refusing is the safe direction: accepting past the bound
                # would mean forgetting nonces and letting replays through
                # exactly when the process is busiest.
                raise SecurityError(
                    'The replay-protection store is full. Lower '
                    'REMOTE_MODEL_SIGNATURE_MAX_AGE or use a shared store.')
            self._seen[nonce] = now + ttl
            return True

    def _prune(self, now: float) -> None:
        if len(self._seen) < self._max_entries // 2:
            return
        self._seen = {nonce: expires for nonce, expires in self._seen.items()
                      if expires > now}


class DjangoCacheNonceStore:
    """Replay protection shared across processes, via Django's cache.

    ``cache.add`` is a single atomic operation that fails when the key is
    already there, which is exactly the question being asked. It is only as
    good as the backend behind it: LocMemCache is per process and buys
    nothing, while Redis or Memcached makes the check genuinely shared.
    """

    def __init__(self, prefix: str = 'remote_framework:nonce:', cache: Any = None) -> None:
        self.prefix = prefix
        self._cache = cache

    @property
    def cache(self) -> Any:
        if self._cache is not None:
            return self._cache
        from django.core.cache import cache
        return cache

    def add_if_new(self, nonce: str, ttl: float) -> bool:
        return bool(self.cache.add(f'{self.prefix}{nonce}', 1, int(ttl) + 1))


# --- THE ANSWERING SIDE -----------------------------------------------------

class SignatureVerifier:
    """Checks an inbound signature, its age, and whether it is a repeat.

    A key id maps to one secret, or to a list of them while a key is being
    rotated: ``{'shop': [new, old]}``. A signature made with any of them is
    accepted, so the callers can move to the new secret one machine at a time
    and the old one is dropped once none of them uses it.
    """

    keys: Mapping[str | None, Secret | Sequence[Secret]]

    def __init__(self,
                 keys: Mapping[str | None, Secret | Sequence[Secret]] | Secret,
                 max_age: float = DEFAULT_MAX_AGE,
                 future_tolerance: float = DEFAULT_FUTURE_TOLERANCE,
                 nonce_store: NonceStoreLike | None = None,
                 clock: Callable[[], float] | None = None) -> None:
        if isinstance(keys, (str, bytes, SecretRef)):
            keys = {None: keys}
        if not keys:
            raise ConfigurationError(
                'A signature verifier needs at least one key. Set '
                'REMOTE_MODEL_SIGNING_KEYS to a mapping of key id to secret.')
        # Every key is read once now, so an unreadable one stops the service
        # at startup instead of refusing that caller's traffic at 3am. The
        # references are kept and resolved per request, for rotation.
        for key_id, secrets in keys.items():
            candidates = _candidates(secrets)
            if not candidates:
                raise ConfigurationError(
                    f'The signing keys for {key_id!r} are an empty list.')
            for secret in candidates:
                if not isinstance(secret, (str, bytes, SecretRef)):
                    raise ConfigurationError(
                        f'A signing key for {key_id!r} is a '
                        f'{type(secret).__name__}: a key is a string, bytes '
                        f'or a secret reference, or a list of those while it '
                        f'is rotated.')
                if not reveal(secret):
                    raise ConfigurationError(
                        f'The signing key for {key_id!r} is empty.')
        for name, seconds in (('max_age', max_age), ('future_tolerance', future_tolerance)):
            if not math.isfinite(seconds):
                # No age is over "nan" or infinity, so nothing would ever be stale.
                raise ConfigurationError(
                    f'{name}={seconds!r} would accept a signature of any age, for ever. '
                    f'Give it in seconds; for max_age, REMOTE_MODEL_SIGNATURE_MAX_AGE.')
        self.keys = keys
        self.max_age = max_age
        self.future_tolerance = future_tolerance
        self.nonce_store = nonce_store if nonce_store is not None else NonceStore()
        self._clock = clock or time.time

    def verify(self, method: str, path: str, headers: Mapping[str, str],
               body: bytes | str | None) -> str | None:
        """Raise :class:`SecurityError` unless the request is signed and fresh.

        ``path`` is the path and query string as in the request line, still
        percent-encoded; from a server that hands the path over decoded,
        :func:`request_target` puts them back together.

        Returns the key id that signed it, so the caller can be identified by
        the key it holds.
        """
        signature = headers.get(SIGNATURE_HEADER)
        timestamp = headers.get(TIMESTAMP_HEADER)
        nonce = headers.get(NONCE_HEADER)
        if not (signature and timestamp and nonce):
            raise SecurityError(
                'The request is not signed: '
                f'{SIGNATURE_HEADER}, {TIMESTAMP_HEADER} and {NONCE_HEADER} '
                'are all required.')
        covers_headers = nonce.startswith(V2_NONCE)
        if covers_headers:
            signature = headers.get(SIGNATURE_V2_HEADER)
            if not signature:
                raise SecurityError(
                    f'The request lost its {SIGNATURE_V2_HEADER} on the way: its '
                    f'nonce says it was sent with one. Something between the caller '
                    f'and this service drops headers it does not know.')

        key_id = headers.get(KEY_ID_HEADER)
        secrets = self._secrets_for(key_id)
        age = self._age_of(timestamp)

        expected = (
            (f'v2={sign_v2(secret, method, path, timestamp, nonce, body, headers)}'
             for secret in secrets)
            if covers_headers else
            (f'v1={sign(secret, method, spelling, timestamp, nonce, body)}'
             for secret in secrets for spelling in _spellings(path)))
        if not _any_matches(signature, expected):
            # Constant time, and the message says nothing about how close it
            # was: a verifier that leaks that is an oracle.
            raise SecurityError('The request signature does not match.')

        # The nonce is recorded only after the signature checks out. Doing it
        # first would let anyone fill the store with unsigned garbage.
        ttl = self.max_age + self.future_tolerance
        if not self.nonce_store.add_if_new(nonce, ttl):
            raise SecurityError(
                'This request has already been seen. A valid signature stays '
                'valid, so replaying one is refused by the nonce, not by the '
                'signature.')

        logger.debug('Verified a signed request from key %r, %.1fs old',
                     key_id, age)
        return key_id

    def vouches_for(self, headers: HeaderGetter,
                    names: tuple[str, ...] = DEFAULT_IDENTITY_HEADERS) -> bool:
        """Whether :data:`IDENTITY_HEADER` matches the identity headers ``names``.

        For a request :meth:`verify` already accepted: same key, same nonce.
        ``False`` when the header is missing or does not match, never an
        exception: what it decides is whether the identity headers are
        believed, and a request that is otherwise genuine is still served,
        as its signer.
        """
        vouch = _lookup(headers, IDENTITY_HEADER)
        nonce = _lookup(headers, NONCE_HEADER)
        if not (vouch and nonce):
            return False
        try:
            secrets = self._secrets_for(_lookup(headers, KEY_ID_HEADER))
        except SecurityError:
            return False
        values = tuple(_lookup(headers, name) for name in names)
        if _any_matches(vouch, (f'v1={sign_identity(secret, nonce, values)}'
                                for secret in secrets)):
            return True
        logger.warning('The identity headers do not match %s: not believed.',
                       IDENTITY_HEADER)
        return False

    # --- INTERNALS ---

    def _secrets_for(self, key_id: str | None) -> list[str | bytes]:
        try:
            configured = self.keys[key_id]
        except KeyError:
            raise SecurityError(
                f"No signing key is configured for key id {key_id!r}."
            ) from None
        return [reveal(secret) for secret in _candidates(configured)]

    def _age_of(self, timestamp: str) -> float:
        try:
            signed_at = float(timestamp)
        except (TypeError, ValueError):
            raise SecurityError(
                f'{TIMESTAMP_HEADER} is not a number.') from None

        if not math.isfinite(signed_at):
            # float() reads "nan" as a number, and no comparison with it is
            # true: it would be neither too old nor too new, for ever.
            raise SecurityError(f'{TIMESTAMP_HEADER} is not a moment in time.')

        age = self._clock() - signed_at
        if age > self.max_age:
            raise SecurityError(
                f'The signature is {age:.0f}s old and the limit is '
                f'{self.max_age:.0f}s. An old signature is still a valid '
                f'signature, which is why age is checked separately.')
        if -age > self.future_tolerance:
            raise SecurityError(
                f'The signature is dated {-age:.0f}s in the future, beyond '
                f'the {self.future_tolerance:.0f}s tolerated for clock drift.')
        return age


def _candidates(secrets: Secret | Sequence[Secret]) -> list[Any]:
    """The secrets a key id accepts: one, or each of a rotation list."""
    if isinstance(secrets, (list, tuple)):
        return list(secrets)
    return [secrets]


def _spellings(target: str) -> list[str]:
    """The ways a first-version caller may have written, and signed, ``target``.

    That version signs the path as the caller spelled it, which a server that
    decodes it cannot see. A caller in this library sends what ``requests``
    makes of the URL: every character that may stand in a path left as it is,
    unless the caller had encoded it. Both spellings decode to the same path,
    so neither lets a signature serve for another one.
    """
    path, query = _decoded(target)
    rest = f'?{query}' if query else ''
    return list(dict.fromkeys((target, quote(path, safe='/') + rest,
                               quote(path, safe="/!$&'()*+,:;=@[]") + rest)))


def _any_matches(given: str, expected: Iterable[str]) -> bool:
    """Whether ``given`` is one of ``expected``, comparing against every one.

    Each comparison is constant time and none is skipped after a match, so
    how long the check takes does not say which secret signed. In bytes:
    ``compare_digest`` raises on text that is not ASCII, and ``given`` is
    whatever the caller wrote in a header.
    """
    presented = given.encode('utf-8', 'surrogatepass')
    matched = False
    for candidate in expected:
        matched = hmac.compare_digest(candidate.encode('utf-8'), presented) or matched
    return matched
