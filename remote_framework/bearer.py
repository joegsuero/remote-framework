"""Verify the bearer token an identity provider issued, at the edge (ADR-051).

Between services, the framework's HMAC signature already says who is calling.
At the edge -- the gateway an app or a browser calls -- the caller is a user
with a token from an identity provider (Keycloak, Auth0, Cognito, Entra), and
every service that faced one wrote the same thirty lines: split the header,
pick the key, check ``exp``, ``iss`` and ``aud``, and forget one of them.
:func:`bearer` is those lines, as an ``authenticate`` any door takes.

What it insists on, because each is a way a token check is usually wrong:

- **The algorithms are the service's, never the token's.** A token says which
  algorithm signed it, and a verifier that believes it accepts ``none``, or an
  HMAC made with the provider's *public* key. The list is fixed when the
  verifier is built, and an HMAC algorithm cannot be listed beside a key set.
- **``exp``, ``iss`` and ``aud`` are required, not checked when present.** A
  token without an audience is good for every service that trusts the same
  provider, which is the confused deputy :mod:`remote_framework.tokens` guards
  against on the calling side.
- **Keys rotate without a restart, and a stranger cannot make it fetch.** The
  key set is cached; a token signed with a key id the cache does not have
  fetches it again, but not more than once per ``min_refresh`` seconds, so a
  flood of made-up key ids is a flood of 401s, not of requests to the
  provider.
- **The provider being down is not the caller's fault.** No key set and no
  way to fetch one is a 503 that says the dependency failed, not a 401 that
  tells a good client to throw its token away.

The identity it returns is the token's subject (``sub``, or the claim named in
``subject=``): a string, so a contract's ``callers=`` and the request's
``user_id`` see it as they see a key id. It is a :class:`Principal`, which
carries the token's claims, for a hook that needs a role or a tenant:
``current_caller().claims``.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import urllib.request
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any

from .exceptions import ConfigurationError, SecurityError
from .handler import HandlerError
from .secret import SecretRef, reveal

logger = logging.getLogger('remote_framework.bearer')

#: What a token may be signed with when the keys come from a key set.
DEFAULT_ALGORITHMS = ('RS256', 'ES256')

#: Seconds of clock skew allowed on ``exp``, ``nbf`` and ``iat``.
DEFAULT_LEEWAY = 30.0

#: How long a fetched key set is used before it is fetched again.
DEFAULT_CACHE_TTL = 300.0

#: The least time between two fetches, however many unknown key ids arrive.
DEFAULT_MIN_REFRESH = 30.0

#: Seconds to wait for the identity provider's key set.
DEFAULT_FETCH_TIMEOUT = 5.0

#: Claims a token is refused without.
REQUIRED_CLAIMS = ('exp', 'iss', 'aud')

_HMAC = frozenset({'HS256', 'HS384', 'HS512'})


class Principal(str):
    """The caller a bearer token named: its subject, with the token's claims."""

    claims: Mapping[str, Any]

    def __new__(cls, subject: str, claims: Mapping[str, Any]) -> Principal:
        principal = super().__new__(cls, subject)
        principal.claims = claims
        return principal


class BearerRefused(SecurityError):
    """A missing, malformed, expired or wrongly signed token: a 401.

    ``challenge`` is the ``WWW-Authenticate`` value the door answers with
    (RFC 6750), so a client can tell a token problem from any other 401.
    """

    def __init__(self, message: str, error: str = 'invalid_token') -> None:
        super().__init__(message)
        self.challenge = f'Bearer error="{error}"'


class KeysUnavailable(HandlerError):
    """No key set to verify with, and the identity provider did not give one."""

    status = 503
    dependency = True


def _fetch_json(url: str, timeout: float) -> bytes:
    request = urllib.request.Request(url, headers={'Accept': 'application/json'})
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
        return bytes(response.read())


class KeySet:
    """An identity provider's public keys (its JWKS), fetched and cached.

    ``fetch`` returns the key set's bytes for a URL; by default, an HTTPS GET
    with ``timeout``. ``clock`` is :func:`time.monotonic` outside tests.
    """

    def __init__(self, url: str, *, cache_ttl: float = DEFAULT_CACHE_TTL,
                 min_refresh: float = DEFAULT_MIN_REFRESH,
                 timeout: float = DEFAULT_FETCH_TIMEOUT,
                 fetch: Callable[[str, float], bytes] | None = None,
                 clock: Callable[[], float] | None = None) -> None:
        if not url.startswith('https://'):
            # The keys decide whose tokens are believed: fetched in the clear,
            # whoever sits on the path picks them.
            raise ConfigurationError(f'The key set URL must be HTTPS, not {url!r}.')
        self.url = url
        self.cache_ttl = cache_ttl
        self.min_refresh = min_refresh
        self.timeout = timeout
        self._fetch = fetch or _fetch_json
        self._clock = clock or time.monotonic
        self._keys: dict[str | None, Any] = {}
        self._fetched_at: float | None = None
        self._tried_at: float | None = None
        self._lock = threading.Lock()

    def key(self, kid: str | None) -> Any:
        """The key ``kid`` names, fetching the set again when it is stale or
        does not have it -- at most once per ``min_refresh`` seconds."""
        with self._lock:
            now = self._clock()
            stale = self._fetched_at is None or now - self._fetched_at >= self.cache_ttl
            if stale or kid not in self._keys:
                self._refresh(now)
            if kid in self._keys:
                return self._keys[kid]
            if kid is None and len(self._keys) == 1:
                # A provider with one key often leaves `kid` off the token.
                return next(iter(self._keys.values()))
        raise BearerRefused(f'The token is signed with a key this service does not '
                            f'know ({kid!r}).')

    def _refresh(self, now: float) -> None:
        if self._tried_at is not None and now - self._tried_at < self.min_refresh:
            if not self._keys:
                raise KeysUnavailable(
                    'The identity provider\'s keys could not be fetched; trying again '
                    'shortly.')
            return
        self._tried_at = now
        try:
            document = json.loads(self._fetch(self.url, self.timeout))
            keys = _parse_key_set(document)
        except Exception as error:
            if self._keys:
                # The keys in hand were good a moment ago; a provider that is
                # briefly down does not log everybody out.
                logger.warning('Could not refresh the key set from %s: %s', self.url, error)
                return
            error_type = type(error).__name__
            raise KeysUnavailable(f'The identity provider\'s keys could not be fetched '
                                  f'({error_type}).') from error
        self._keys = keys
        self._fetched_at = now


def _parse_key_set(document: object) -> dict[str | None, Any]:
    from jwt import PyJWK
    from jwt.exceptions import PyJWKError
    if not isinstance(document, dict) or not isinstance(document.get('keys'), list):
        raise ValueError('not a JWKS document')
    keys: dict[str | None, Any] = {}
    for entry in document['keys']:
        if not isinstance(entry, dict) or entry.get('use', 'sig') != 'sig':
            continue
        try:
            keys[entry.get('kid')] = PyJWK(entry)
        except PyJWKError:
            # A key type this installation cannot use (an OKP key without the
            # right cryptography): skipped, not a reason to trust none.
            continue
    if not keys:
        raise ValueError('the key set has no signing key this service can use')
    return keys


class BearerVerifier:
    """Checks a bearer token's signature, expiry, issuer and audience."""

    def __init__(self, *, issuer: str, audience: str | Sequence[str],
                 jwks_url: str | None = None, secret: str | bytes | SecretRef | None = None,
                 algorithms: Iterable[str] | None = None,
                 leeway: float = DEFAULT_LEEWAY, subject: str = 'sub',
                 key_set: KeySet | None = None, **key_set_options: Any) -> None:
        try:
            import jwt  # noqa: F401
        except ImportError as error:        # pragma: no cover - the extra is missing
            raise ConfigurationError(
                'Verifying bearer tokens needs PyJWT: pip install '
                '"remote-framework[jwt]".') from error
        sources = sum(source is not None for source in (jwks_url, secret, key_set))
        if sources != 1:
            raise ConfigurationError('A bearer verifier takes exactly one of jwks_url=, '
                                     'key_set= or secret=.')
        if not issuer or not audience:
            raise ConfigurationError('A bearer verifier needs issuer= and audience=: a '
                                     'token is refused without both.')
        if secret is not None:
            # Read once now, so an unreadable secret stops the service at
            # startup rather than refusing every user at 3am.
            if not reveal(secret):
                raise ConfigurationError('secret= is empty.')
            chosen = tuple(algorithms or ('HS256',))
            if set(chosen) - _HMAC:
                raise ConfigurationError('secret= verifies HMAC tokens only (HS256, HS384, '
                                         f'HS512), not {sorted(set(chosen) - _HMAC)}.')
        else:
            chosen = tuple(algorithms or DEFAULT_ALGORITHMS)
            if set(chosen) & _HMAC:
                # With a public key set, an HMAC algorithm would accept a token
                # signed with the provider's public key as the secret.
                raise ConfigurationError('A key set verifies asymmetric tokens only; '
                                         f'{sorted(set(chosen) & _HMAC)} needs secret=.')
        if 'none' in {name.lower() for name in chosen}:
            raise ConfigurationError('"none" is not an algorithm a token may use.')
        self.issuer = issuer
        self.audience = audience
        self.algorithms = chosen
        self.leeway = leeway
        self.subject = subject
        self._secret = secret
        self.key_set = key_set or (KeySet(jwks_url, **key_set_options)
                                   if jwks_url is not None else None)

    def verify(self, authorization: str | None) -> Principal:
        """The caller the ``Authorization`` header's token names, or :class:`BearerRefused`."""
        import jwt
        if not authorization:
            raise BearerRefused('No bearer token.', 'invalid_request')
        scheme, _, token = authorization.partition(' ')
        token = token.strip()
        if scheme.lower() != 'bearer' or not token:
            raise BearerRefused('The Authorization header is not "Bearer <token>".',
                                'invalid_request')
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as error:
            raise BearerRefused(f'The token is not a JWT: {error}') from error
        if header.get('alg') not in self.algorithms:
            raise BearerRefused(f'The token is signed with {header.get("alg")!r}, which this '
                                f'service does not accept.')
        if self.key_set is not None:
            key: Any = self.key_set.key(header.get('kid')).key
        else:
            key = reveal(self._secret)     # per request: a rotated secret is read
        try:
            claims = jwt.decode(token, key, algorithms=list(self.algorithms),
                                audience=self.audience, issuer=self.issuer,
                                leeway=self.leeway,
                                options={'require': [*REQUIRED_CLAIMS, self.subject]})
        except jwt.PyJWTError as error:
            raise BearerRefused(f'The token was refused: {error}') from error
        subject = claims.get(self.subject)
        if not isinstance(subject, str) or not subject:
            raise BearerRefused(f'The token\'s {self.subject!r} is not a name.')
        return Principal(subject, claims)


def bearer(*, issuer: str, audience: str | Sequence[str], jwks_url: str | None = None,
           secret: str | bytes | SecretRef | None = None,
           algorithms: Iterable[str] | None = None, leeway: float = DEFAULT_LEEWAY,
           subject: str = 'sub', **key_set_options: Any) -> Callable[[Any], Principal]:
    """An ``authenticate`` that requires a valid bearer token from ``issuer``.

    ``asgi_app(Gateway, stores, authenticate=bearer(issuer=..., audience=...,
    jwks_url='https://idp.example/.well-known/jwks.json'))``. With ``secret=``
    instead of ``jwks_url=``, HS256 tokens signed with a shared secret. The
    caller is a :class:`Principal`: the token's subject, with its claims.
    """
    verifier = BearerVerifier(issuer=issuer, audience=audience, jwks_url=jwks_url,
                              secret=secret, algorithms=algorithms, leeway=leeway,
                              subject=subject, **key_set_options)

    def authenticate(request: Any) -> Principal:
        return verifier.verify(request.headers.get('authorization'))
    authenticate.verifier = verifier        # type: ignore[attr-defined]
    return authenticate
