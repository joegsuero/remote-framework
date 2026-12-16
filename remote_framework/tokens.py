"""Short-lived service tokens: reading them, refreshing them, refusing them.

A long-lived secret in ``settings.py`` is a credential with no expiry and no
audience: whoever reads it once can use it anywhere, forever. A service token
is the opposite — minted for one caller, one audience and a few minutes — and
this module handles the three things that turn that into a real improvement
rather than a rotation chore.

**The audience is checked before the token is sent.** A token minted for the
catalog service, attached to a request to the billing service, hands billing a
credential it can replay against catalog. Nothing about that looks wrong at
either end: billing sees a valid token, catalog sees a valid token, and the
confused deputy in the middle is the client. The check is cheap and entirely
client-side — the expected audience is configured per backend, and a token
whose ``aud`` does not contain it is not sent at all.

**Refresh happens before expiry, not after.** Refreshing when the token has
already expired guarantees a window of failures on every rotation, widened by
whatever clock skew exists between here and the issuer.

**One refresh at a time.** Without that, every thread that notices the stale
token calls the issuer at once. With rotating refresh tokens, that stampede
can invalidate the credential for all of them. But a thread that still holds a
*usable* token must not queue behind the refresh either, so the two cases are
separated: an expired token blocks, an expiring one does not.

Reading claims here is **not verification**. It is base64 and JSON, applied to
a token this process already holds and is about to present as its own. The
issuer's signature is the callee's business to check, and it has the key to do
it; this side has neither the key nor a reason to.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import os
import threading
import time
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, Any

from .exceptions import ConfigurationError, SecurityError

if TYPE_CHECKING:
    from typing import Protocol

    class TokenSource(Protocol):
        """Anything with a ``fetch()`` that returns the current token."""

        def fetch(self) -> ServiceToken: ...

logger = logging.getLogger('remote_framework.tokens')

#: Seconds before expiry at which a token counts as needing replacement.
#: Covers the request that is about to be sent, the clock skew between here
#: and the issuer, and the round trip to fetch a new one.
DEFAULT_LEEWAY = 30.0


def _decode_segment(segment: str) -> bytes:
    """Decode one base64url JWT segment into bytes."""
    padding = '=' * (-len(segment) % 4)
    return base64.urlsafe_b64decode(segment + padding)


def claims_of(raw: object) -> dict[str, Any] | None:
    """The claims a JWT carries, or ``None`` if ``raw`` is not one.

    No signature is checked and none can be: this reads the token this process
    is about to send as its own credential. An opaque token is not an error —
    it simply says nothing about itself, and its lifetime has to come from
    whoever issued it.
    """
    if not isinstance(raw, str):
        return None
    parts = raw.split('.')
    if len(parts) != 3:
        return None
    try:
        payload = json.loads(_decode_segment(parts[1]))
    except (ValueError, binascii.Error, UnicodeDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _audience_values(claims: dict[str, Any]) -> tuple[str, ...]:
    """``aud`` as a tuple. The claim is a string or a list, per RFC 7519."""
    audience = claims.get('aud')
    if audience is None:
        return ()
    if isinstance(audience, str):
        return (audience,)
    if isinstance(audience, (list, tuple)):
        return tuple(value for value in audience if isinstance(value, str))
    return ()


class ServiceToken:
    """A bearer token and whatever it says about itself."""

    __slots__ = ('value', 'expires_at', 'not_before', 'audience', 'issuer',
                 'subject')

    value: str
    expires_at: float | None
    not_before: float | None
    audience: tuple[str, ...]
    issuer: str | None
    subject: str | None

    def __init__(self, value: str, expires_at: float | None = None,
                 not_before: float | None = None, audience: Iterable[str] = (),
                 issuer: str | None = None, subject: str | None = None) -> None:
        if not value:
            raise ConfigurationError('A service token cannot be empty.')
        self.value = value
        self.expires_at = expires_at
        self.not_before = not_before
        self.audience = tuple(audience)
        self.issuer = issuer
        self.subject = subject

    @classmethod
    def parse(cls, raw: str, expires_at: float | None = None) -> ServiceToken:
        """Build a token, reading a JWT's claims when it is one.

        An explicit ``expires_at`` wins: an issuer that answered with
        ``expires_in`` knows better than a claim this side cannot verify, and
        an opaque token has no claims at all.
        """
        raw = raw.strip() if isinstance(raw, str) else raw
        claims = claims_of(raw) or {}
        return cls(
            value=raw,
            expires_at=expires_at if expires_at is not None
            else claims.get('exp'),
            not_before=claims.get('nbf'),
            audience=_audience_values(claims),
            issuer=claims.get('iss'),
            subject=claims.get('sub'),
        )

    # --- LIFETIME ---

    def expired(self, now: float | None = None) -> bool:
        """Whether the token is past its expiry. Unknown expiry means no."""
        if self.expires_at is None:
            return False
        return (now if now is not None else time.time()) >= self.expires_at

    def expires_within(self, leeway: float, now: float | None = None) -> bool:
        """Whether the token is gone, or will be within ``leeway`` seconds."""
        if self.expires_at is None:
            return False
        return (now if now is not None else time.time()) + leeway >= self.expires_at

    def not_yet_valid(self, now: float | None = None,
                      leeway: float = DEFAULT_LEEWAY) -> bool:
        """Whether ``nbf`` puts this token in the future.

        The leeway is deliberate and one-directional: a token issued a moment
        ago on a machine whose clock runs slightly ahead is normal, and
        refusing it would be a self-inflicted outage.
        """
        if self.not_before is None:
            return False
        return (now if now is not None else time.time()) + leeway < self.not_before

    # --- AUDIENCE ---

    def for_audience(self, audience: str) -> bool:
        """Whether this token was minted for ``audience``."""
        return audience in self.audience

    def __repr__(self) -> str:
        # The value never appears here. A repr ends up in logs and in tracebacks.
        return (f'<ServiceToken audience={self.audience!r} '
                f'expires_at={self.expires_at!r}>')


# --- WHERE TOKENS COME FROM -------------------------------------------------

class CallableTokenSource:
    """Whatever ``fetch`` returns, adapted to a :class:`ServiceToken`.

    The escape hatch: any flow this library does not implement — an OAuth2
    client-credentials exchange, a cloud metadata call, a vault read — is a
    function that returns a string.
    """

    def __init__(self, fetch: Callable[[], str | tuple[str, float | None] | ServiceToken],
                 name: str = 'callable') -> None:
        if not callable(fetch):
            raise ConfigurationError(
                'A token source must be callable, or a path to a token file.')
        self._fetch = fetch
        self.name = name

    def fetch(self) -> ServiceToken:
        result = self._fetch()
        if isinstance(result, ServiceToken):
            return result
        if isinstance(result, tuple) and len(result) == 2:
            return ServiceToken.parse(result[0], expires_at=result[1])
        if isinstance(result, str):
            return ServiceToken.parse(result)
        raise ConfigurationError(
            f'The token source returned {type(result).__name__}; expected a '
            f'string, a (token, expires_at) pair, or a ServiceToken.')


class FileTokenSource:
    """A token read from disk, every time it is asked for.

    This is the shape a projected Kubernetes service account token arrives in,
    and the shape a SPIFFE helper writes: a file the platform rewrites before
    the current contents expire. Reading it on every refresh rather than
    caching the file contents is the entire point — a cached read would keep
    the expired token forever.
    """

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = os.fspath(path)
        if not os.path.isfile(self.path):
            raise ConfigurationError(
                f"The token file '{self.path}' does not exist. A token source "
                f"that cannot be read fails on the first request, with an "
                f"authentication error that says nothing about the cause."
            )
        self.name = self.path

    def fetch(self) -> ServiceToken:
        with open(self.path, encoding='utf-8') as handle:
            return ServiceToken.parse(handle.read())


def build_source(
        source: TokenSource | Callable[[], str | tuple[str, float | None] | ServiceToken]
        | None = None,
        token_file: str | os.PathLike[str] | None = None) -> TokenSource | None:
    """Resolve the configured token source, or ``None`` when there is none."""
    if source is not None and token_file is not None:
        raise ConfigurationError(
            'Give a token source or a token file, not both.')
    if token_file is not None:
        return FileTokenSource(token_file)
    if source is None:
        return None
    if hasattr(source, 'fetch'):
        return source
    return CallableTokenSource(source)


# --- KEEPING ONE ------------------------------------------------------------

class TokenManager:
    """Holds the current token, and replaces it exactly once at a time."""

    def __init__(self, source: TokenSource | None, audience: str | None = None,
                 leeway: float = DEFAULT_LEEWAY,
                 clock: Callable[[], float] | None = None) -> None:
        self.source = source
        self.audience = audience
        self.leeway = leeway
        self._clock = clock or time.time
        self._lock = threading.Lock()
        self._token: ServiceToken | None = None

    def current(self) -> ServiceToken:
        """The token to send now, fetching or replacing it as needed."""
        token = self._token

        if token is not None and not token.expires_within(
                self.leeway, self._clock()):
            return self._checked(token)

        if token is not None and not token.expired(self._clock()):
            # Expiring, not expired. One thread renews; the others carry on
            # with what they have. Queueing them behind a network call to save
            # a token that still works trades a real outage for a theoretical
            # one.
            if not self._lock.acquire(blocking=False):
                return self._checked(token)
            try:
                return self._checked(self._renew(fallback=token))
            finally:
                self._lock.release()

        # Expired, or there was never one. Here waiting is right: there is
        # nothing to send otherwise, and a hundred threads calling the issuer
        # at once is how a rotating credential gets invalidated for all of
        # them.
        with self._lock:
            token = self._token
            if token is not None and not token.expires_within(
                    self.leeway, self._clock()):
                return self._checked(token)
            return self._checked(self._renew(fallback=None))

    def invalidate(self) -> None:
        """Forget the current token. The next request fetches a new one.

        For a 401: the callee has told us the credential is no good, which is
        more authoritative than any expiry claim it carried.
        """
        with self._lock:
            self._token = None

    # --- INTERNALS ---

    def _renew(self, fallback: ServiceToken | None) -> ServiceToken:
        if self.source is None:
            raise ConfigurationError(
                'No token source is configured, so there is no token to send.')
        try:
            token = self.source.fetch()
        except Exception as e:
            if fallback is not None:
                # The old one still works. A refresh that failed while the
                # credential is valid is a warning, not an outage.
                logger.warning(
                    'Could not refresh the service token from %s (%s); '
                    'continuing with the current one until it expires.',
                    getattr(self.source, 'name', self.source), e)
                return fallback
            raise
        self._token = token
        return token

    def _checked(self, token: ServiceToken) -> ServiceToken:
        """Refuse to send a token that is not for this destination."""
        if token.not_yet_valid(self._clock(), self.leeway):
            raise SecurityError(
                'The service token is not valid yet (nbf is in the future). '
                'This is usually a clock disagreeing with the issuer.')

        if self.audience is None:
            return token

        if not token.audience:
            raise SecurityError(
                f"The service token carries no audience, and "
                f"'{self.audience}' was required. A token with no audience "
                f"can be replayed against any service that accepts it, so it "
                f"is not sent."
            )
        if not token.for_audience(self.audience):
            raise SecurityError(
                f"The service token was minted for "
                f"{', '.join(token.audience)}, not for '{self.audience}'. "
                f"Sending it here would hand this service a credential it "
                f"could replay against the one it was meant for."
            )
        return token
