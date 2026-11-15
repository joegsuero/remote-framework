"""Configuration layer.

The core of the library must not require Django. This module exposes a single
``SETTINGS`` object that resolves values in this order:

1. Django's ``settings`` module, when Django is installed *and* configured.
2. The agnostic defaults declared on :class:`RemoteSettings`.
3. The ``default`` passed to :meth:`get_value`.

Resolution happens on every access, not at import time, so importing
``remote_framework`` before ``django.setup()`` -- or changing settings inside a
test with ``override_settings`` -- behaves as a caller would expect.
"""

import typing as t

from .secret import reveal

_UNSET = object()


class RemoteSettings:
    """Basic configuration container. Defines setting names and agnostic defaults."""

    REMOTE_MODEL_TIMEOUT: int = 30
    REMOTE_MODEL_MAX_RETRIES: int = 3
    REMOTE_MODEL_BASE_URL: str = ''
    REMOTE_MODEL_BACKEND: str = 'http'
    REMOTE_MODEL_AUTH_METHOD: str = 'none'
    #: Named security posture: 'public', 'internal' or 'dev'.
    #: See remote_framework.security.PROFILES.
    REMOTE_MODEL_SECURITY_PROFILE: str = 'public'
    #: None means "whatever the security profile says". Setting it explicitly
    #: overrides the profile.
    REMOTE_MODEL_REQUIRE_HTTPS: bool = None
    REMOTE_MODEL_ALLOWED_HOSTS: list = None  # None = all hosts allowed
    #: Send traffic through a proxy named in the environment. None means
    #: "whatever the security profile says": no under 'internal', where a
    #: proxied connection would bypass the address pin, yes elsewhere. Setting
    #: it explicitly overrides the profile.
    REMOTE_MODEL_TRUST_ENV_PROXIES: bool = None
    #: Maximum redirects to follow. Each hop is revalidated.
    REMOTE_MODEL_MAX_REDIRECTS: int = 5
    #: Connect to the address the validator approved instead of resolving the
    #: hostname a second time. Closes the DNS rebinding window. Turn it off
    #: only if a custom transport adapter needs to own the connection.
    REMOTE_MODEL_PIN_ADDRESS: bool = True
    #: Path to the client certificate presented for mTLS. May hold the private
    #: key too, which is how a SPIFFE helper usually writes it.
    REMOTE_MODEL_TLS_CLIENT_CERT: str = None
    #: Path to the private key, when it lives in its own file.
    REMOTE_MODEL_TLS_CLIENT_KEY: str = None
    #: CA bundle (file or directory) used to verify the peer. None uses the
    #: system trust store, via certifi.
    REMOTE_MODEL_TLS_VERIFY: bool = True
    REMOTE_MODEL_TLS_CA_BUNDLE: str = None
    #: Require the peer's certificate to carry a SPIFFE ID from this trust
    #: domain. Replaces the hostname check with an identity check.
    REMOTE_MODEL_SPIFFE_TRUST_DOMAIN: str = None
    #: Exact SPIFFE IDs the peer may present. Combines with the trust domain.
    REMOTE_MODEL_SPIFFE_ALLOWED_IDS: list = None
    #: File the platform rewrites with a short-lived service token. This is
    #: the shape of a projected Kubernetes service account token.
    REMOTE_MODEL_TOKEN_FILE: str = None
    #: Dotted path to a callable returning a token, for any flow this library
    #: does not implement itself.
    REMOTE_MODEL_TOKEN_SOURCE: str = None
    #: Audience the token must carry. A token minted for another service is
    #: not sent: the callee could replay it against the one it was meant for.
    REMOTE_MODEL_TOKEN_AUDIENCE: str = None
    #: Seconds before expiry at which a token is replaced.
    REMOTE_MODEL_TOKEN_LEEWAY: float = 30.0
    #: Shared secret used to sign outbound requests. A signing key authorises
    #: whoever holds it, so one key belongs to exactly one pair of services.
    REMOTE_MODEL_SIGNING_KEY: str = None
    #: Key id sent alongside the signature, so the callee can rotate keys and
    #: tell its callers apart.
    REMOTE_MODEL_SIGNING_KEY_ID: str = None
    #: Answering side: {key id: secret}. Required by RemoteSignatureMiddleware.
    REMOTE_MODEL_SIGNING_KEYS: dict = None
    #: How old an inbound signature may be, in seconds.
    REMOTE_MODEL_SIGNATURE_MAX_AGE: float = 300.0
    #: Path prefixes that require a signature. Default: every path.
    REMOTE_MODEL_SIGNATURE_REQUIRED_PREFIXES: list = None
    #: Dotted path to a nonce store class. The default is per-process, which
    #: behind several workers means a replay can land on a different one.
    REMOTE_MODEL_SIGNATURE_NONCE_STORE: str = None
    #: Base of the exponential backoff between retries, in seconds. The actual
    #: delay is drawn uniformly from [0, base * 2**attempt] -- full jitter.
    REMOTE_MODEL_RETRY_BACKOFF: float = 0.5
    #: Ceiling for that base, in seconds.
    REMOTE_MODEL_RETRY_BACKOFF_MAX: float = 30.0
    #: Dotted path to an Instrumentation subclass or factory. None keeps the
    #: default: trace context is propagated, spans and metrics are dropped.
    REMOTE_MODEL_INSTRUMENTATION: str = None
    #: Send `traceparent` so the callee joins the same trace.
    REMOTE_MODEL_PROPAGATE_TRACE: bool = True
    #: Send the request context (tenant, user, correlation id) to the callee.
    REMOTE_MODEL_PROPAGATE_CONTEXT: bool = True
    REMOTE_MODEL_TENANT_HEADER: str = 'X-Tenant-Id'
    REMOTE_MODEL_USER_HEADER: str = 'X-User-Id'
    REMOTE_MODEL_CORRELATION_HEADER: str = 'X-Correlation-Id'
    #: Believe an inbound identity header. Off by default: `X-User-Id: 1` is an
    #: impersonation primitive for any service that trusts it unverified. Only
    #: turn this on behind a gateway or mesh that strips and re-sets it.
    REMOTE_MODEL_TRUST_IDENTITY_HEADERS: bool = False
    #: Differently-configured backends one model keeps alive at once. Each owns
    #: a connection pool, so this bounds a real resource.
    REMOTE_MODEL_BACKEND_CACHE_SIZE: int = 32
    #: Budget in seconds for a whole inbound request, installed by
    #: ``RemoteDeadlineMiddleware``. None = no deadline unless the caller sets
    #: one. Doubles as the ceiling for an inbound deadline header: an upstream
    #: service can shrink this service's budget, never inflate it.
    REMOTE_MODEL_DEADLINE: float = None
    #: Header carrying the remaining budget, in integer milliseconds.
    REMOTE_MODEL_DEADLINE_HEADER: str = 'X-Request-Deadline-Ms'
    #: Send the remaining budget to the callee. Turn it off for services that
    #: reject unknown headers.
    REMOTE_MODEL_PROPAGATE_DEADLINE: bool = True
    #: Stop calling a service that keeps failing, instead of paying the full
    #: timeout on every request while it is down.
    REMOTE_MODEL_CIRCUIT_BREAKER: bool = True
    #: Consecutive failed requests to one service before the circuit opens.
    REMOTE_MODEL_CIRCUIT_FAILURE_THRESHOLD: int = 5
    #: Seconds an open circuit waits before allowing one trial request.
    REMOTE_MODEL_CIRCUIT_RESET_TIMEOUT: float = 30.0

    def __init__(self, **kwargs):
        """Allows overriding default values upon instantiation."""
        for key, value in kwargs.items():
            if hasattr(self, key):
                setattr(self, key, value)
            # else: silently ignore unknown keys

    def get_value(self, setting_name: str, default: t.Any = None) -> t.Any:
        """Safe method to retrieve a configuration value.

        A secret reference (see :mod:`remote_framework.secret`) comes back
        resolved, so every existing reader accepts one without knowing.
        """
        return reveal(self.get_raw(setting_name, default))

    def get_raw(self, setting_name: str, default: t.Any = None) -> t.Any:
        """The value as written: a secret reference stays a reference.

        For the readers that must not trigger a fetch -- ``remote doctor``
        auditing offline -- and for those that keep the reference so a rotated
        secret reaches them without a rebuild.
        """
        if hasattr(self, setting_name):
            return getattr(self, setting_name)
        return default


AGNOSTIC_SETTINGS = RemoteSettings()


def _get_django_settings():
    """Return Django's configured settings object, or ``None`` when unavailable."""
    try:
        from django.conf import settings as django_settings
    except (OSError, ImportError, RuntimeError):
        # Django is not installed or not importable in this environment.
        return None

    try:
        if not django_settings.configured:
            return None
    except (OSError, ImportError, RuntimeError):
        return None

    return django_settings


class LazySettings:
    """Settings proxy that resolves against Django on every access.

    Behaves like :class:`RemoteSettings` for reads, so anything that only calls
    ``get_value()`` or reads an upper-case attribute can accept either object.
    """

    def get_value(self, setting_name: str, default: t.Any = None) -> t.Any:
        """The setting, with any secret reference resolved."""
        return reveal(self.get_raw(setting_name, default))

    def get_raw(self, setting_name: str, default: t.Any = None) -> t.Any:
        """The setting as written. See :meth:`RemoteSettings.get_raw`."""
        django_settings = _get_django_settings()
        if django_settings is not None:
            value = getattr(django_settings, setting_name, _UNSET)
            if value is not _UNSET:
                return value
        return AGNOSTIC_SETTINGS.get_raw(setting_name, default)

    def __getattr__(self, name: str) -> t.Any:
        if name.startswith('_'):
            raise AttributeError(name)
        value = self.get_value(name, _UNSET)
        if value is _UNSET:
            raise AttributeError(
                f"'{type(self).__name__}' has no setting '{name}'")
        return value

    def __repr__(self):
        source = 'django' if _get_django_settings() is not None else 'agnostic'
        return f'<LazySettings source={source}>'


def _load_django_settings() -> RemoteSettings:
    """Snapshot the current configuration into a plain :class:`RemoteSettings`.

    Kept for callers that need a frozen copy; the library itself uses the live
    ``SETTINGS`` proxy.
    """
    django_settings = _get_django_settings()
    if django_settings is None:
        return AGNOSTIC_SETTINGS

    snapshot = RemoteSettings()
    for name in dir(AGNOSTIC_SETTINGS):
        if name.isupper():
            default_value = getattr(AGNOSTIC_SETTINGS, name)
            setattr(snapshot, name, getattr(
                django_settings, name, default_value))
    return snapshot


# The global configuration object used throughout the library
SETTINGS = LazySettings()
