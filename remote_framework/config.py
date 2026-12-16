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

from .exceptions import ConfigurationError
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
    #: Verify the peer's certificate. False is refused outside the 'dev'
    #: profile: unverified TLS accepts any host that can answer.
    REMOTE_MODEL_TLS_VERIFY: bool = True
    #: CA bundle (file or directory) used to verify the peer. None uses the
    #: system trust store, via certifi.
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
    #: behind several workers means a replay can land on a different one; use
    #: ``remote_framework.redis.RedisNonceStore`` there. Every door reads it.
    REMOTE_MODEL_SIGNATURE_NONCE_STORE: str = None
    #: Dotted path to the store a door's ``idempotency=True`` keeps answers in.
    #: The default is per-process, which behind several workers runs a retried
    #: write again; use ``remote_framework.redis.RedisIdempotencyStore`` there.
    REMOTE_MODEL_IDEMPOTENCY_STORE: str = None
    #: Query parameters, beyond the built-in ones (``token``, ``api_key``,
    #: ``signature``, ``sig``, ``code`` ...), whose values are masked wherever
    #: the library logs a URL or puts one in an exception.
    REMOTE_MODEL_REDACTED_QUERY_PARAMS: list = None
    #: The Redis the shared stores use: ``redis://``, ``rediss://`` (TLS) or
    #: ``unix://``. It usually carries a password, so prefer a secret reference.
    REMOTE_MODEL_REDIS_URL: str = None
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
    #: How many times a server runs an action again when the record changed
    #: between reading and writing it, before answering 409 (ADR-024).
    REMOTE_MODEL_ACTION_CONFLICT_RETRIES: int = 3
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
    #: One section per service this process calls, keyed by the service's
    #: name -- the ``name`` of its contract. Each key is one of the settings
    #: above, lower-case and without the prefix (``signing_key``), plus
    #: ``url`` and ``profile``. See :func:`service_settings`.
    REMOTE_SERVICES: dict = None
    #: How the generated client reaches a service: 'http' or 'grpc'. None
    #: means "what the URL says": grpc:// and grpcs:// are gRPC (ADR-025).
    REMOTE_MODEL_TRANSPORT: str = None
    #: The protobuf lock of the contract, a path, when it is not the file
    #: committed next to the contract's module.
    REMOTE_MODEL_PROTOBUF_LOCK: str = None

    def __init__(self, **kwargs):
        """Override the defaults. A name the library does not read is refused.

        It used to be dropped: ``RemoteSettings(REMOTE_MODEL_SIGNNG_KEY=...)``
        left requests unsigned without a word, while a misspelt key in
        ``REMOTE_SERVICES`` was already an error (HALLAZGOS H-01).
        """
        for key, value in kwargs.items():
            check_setting_name(key)
            setattr(self, key, value)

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


#: Settings the library reads with a default given where they are read, so
#: they have no class attribute above: the credentials of the auth methods,
#: and their options. Real names all the same.
READ_WITH_A_DEFAULT = frozenset({
    'REMOTE_MODEL_AUTH_CONFIG', 'REMOTE_MODEL_API_TOKEN',
    'REMOTE_MODEL_BASIC_USERNAME', 'REMOTE_MODEL_BASIC_PASSWORD',
    'REMOTE_MODEL_JWT_SECRET_KEY', 'REMOTE_MODEL_JWT_REFRESH_URL',
    'REMOTE_MODEL_OAUTH_CLIENT_ID', 'REMOTE_MODEL_OAUTH_CLIENT_SECRET',
    'REMOTE_MODEL_OAUTH_TOKEN_URL',
})


def known_settings():
    """Every setting name the library reads."""
    return {name for name in dir(RemoteSettings) if name.isupper()} | READ_WITH_A_DEFAULT


def check_setting_name(name):
    """Refuse a setting the library never reads, naming the closest one it does."""
    known = known_settings()
    if name in known:
        return
    import difflib
    close = difflib.get_close_matches(name, known, n=1)
    raise ConfigurationError(
        f'{name} is not a setting of remote_framework'
        + (f'; did you mean {close[0]}?' if close else '')
        + ' Ignored, it would leave the default in force without a word -- for '
          'REMOTE_MODEL_SIGNING_KEY, requests going out unsigned.')


AGNOSTIC_SETTINGS = RemoteSettings()


def configure(from_env=False, environ=None, **settings):
    """Configure the library in a process without Django settings.

    FastAPI, Flask, a worker, a script::

        configure(REMOTE_MODEL_SECURITY_PROFILE='internal',
                  REMOTE_SERVICES={'catalogo': {'url': ..., 'signing_key': ...}})

    ``from_env=True`` reads first every setting present in the environment
    (``environ``, by default ``os.environ``) -- see :func:`settings_from_env`
    -- and the keyword arguments win over it. Unknown names and bad
    ``REMOTE_SERVICES`` sections are refused here, at startup, rather than on
    the first request. Values are added to what is configured already.

    With Django settings configured this refuses: Django's settings are read
    first, so values given here would be shadowed by any it also defines.
    """
    if _get_django_settings() is not None:
        raise ConfigurationError(
            'Django settings are configured in this process, and they are read '
            'before anything configure() sets: put these in settings.py instead.')
    values = settings_from_env(environ) if from_env else {}
    values.update(settings)
    for name in values:
        check_setting_name(name)
    services = values.get('REMOTE_SERVICES')
    if services is not None:
        if not isinstance(services, dict):
            raise ConfigurationError(
                f'REMOTE_SERVICES must be a dict of {{service name: settings}}, '
                f'not {type(services).__name__}')
        problems = [p for name, section in services.items()
                    for p in service_section_problems(name, section)]
        if problems:
            raise ConfigurationError('; '.join(problems))
    for name, value in values.items():
        setattr(AGNOSTIC_SETTINGS, name, value)


def settings_from_env(environ=None):
    """Every setting of the library present in the environment, parsed.

    A variable has the setting's own name (``REMOTE_MODEL_TIMEOUT=5``).
    Booleans read ``true``/``false``/``1``/``0``/``yes``/``no``; numbers as
    numbers; a value starting with ``{`` or ``[`` as JSON, which is how
    ``REMOTE_SERVICES`` and lists of hosts travel. Anything else is text.
    """
    import json
    import os
    environ = os.environ if environ is None else environ
    found = {}
    for name in sorted(known_settings()):
        if name not in environ:
            continue
        text = environ[name].strip()
        # The declared type, not the default's: several default to None.
        kind = RemoteSettings.__annotations__.get(name, str)
        try:
            if text[:1] in ('{', '['):
                found[name] = json.loads(text)
            elif text.lower() in ('none', 'null'):
                found[name] = None
            elif kind is bool:
                lowered = text.lower()
                if lowered not in ('true', 'false', '1', '0', 'yes', 'no'):
                    raise ValueError(f'not a boolean: {text!r}')
                found[name] = lowered in ('true', '1', 'yes')
            elif kind is int:
                found[name] = int(text)
            elif kind is float:
                found[name] = float(text)
            else:
                found[name] = text
        except ValueError as error:
            raise ConfigurationError(f'{name} in the environment: {error}') from None
    return found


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


# --- PER-SERVICE CONFIGURATION -----------------------------------------------

#: Keys a ``REMOTE_SERVICES`` section may set. Each is the name of a setting,
#: lower-case and without ``REMOTE_MODEL_``. Settings that belong to the
#: process rather than to a destination are absent on purpose: the nonce store,
#: the keys this service verifies with, instrumentation, the backend cache,
#: inbound identity headers.
SERVICE_KEYS = frozenset({
    'url', 'profile', 'backend', 'transport', 'protobuf_lock',
    # Credentials and identity.
    'auth_method', 'auth_config', 'api_token',
    'basic_username', 'basic_password',
    'jwt_secret_key', 'jwt_refresh_url',
    'oauth_client_id', 'oauth_client_secret', 'oauth_token_url',
    'token_file', 'token_source', 'token_audience', 'token_leeway',
    'signing_key', 'signing_key_id',
    # Transport and destination.
    'timeout', 'require_https', 'allowed_hosts', 'max_redirects',
    'pin_address', 'trust_env_proxies',
    'tls_client_cert', 'tls_client_key', 'tls_verify', 'tls_ca_bundle',
    'spiffe_trust_domain', 'spiffe_allowed_ids',
    # Resilience and propagation.
    'max_retries', 'retry_backoff', 'retry_backoff_max',
    'circuit_breaker', 'circuit_failure_threshold', 'circuit_reset_timeout',
    'propagate_deadline', 'propagate_trace', 'propagate_context',
})

_ALIASES = {'url': 'REMOTE_MODEL_BASE_URL',
            'profile': 'REMOTE_MODEL_SECURITY_PROFILE'}

#: Keys that carry a credential. Inherited from the global settings by more
#: than one destination, the same secret is presented to several services --
#: which `remote doctor` reports.
CREDENTIAL_KEYS = ('signing_key', 'api_token', 'auth_config', 'basic_password',
                   'jwt_secret_key', 'oauth_client_secret', 'token_file',
                   'token_source', 'tls_client_cert')


def instance_from_setting(setting_name):
    """An instance of the class a setting names by dotted path, or ``None``.

    A path that does not import refuses to start: falling back to the
    per-process default would leave the protection weaker than configured,
    and nobody would see it until a replay or a double write.
    """
    path = SETTINGS.get_value(setting_name)
    if not path:
        return None
    import importlib

    module_path, _, name = str(path).rpartition('.')
    try:
        cls = getattr(importlib.import_module(module_path), name)
    except (ImportError, AttributeError, ValueError) as error:
        raise ConfigurationError(
            f"{setting_name} names '{path}', which could not be imported ({error}). "
            f"Falling back silently would leave the service weaker than configured."
        ) from error
    return cls()


def setting_name(key):
    """The setting a ``REMOTE_SERVICES`` key stands for."""
    return _ALIASES.get(key, 'REMOTE_MODEL_' + key.upper())


def service_section_problems(name, section):
    """What is wrong with one ``REMOTE_SERVICES`` entry, as a list of sentences."""
    if not isinstance(section, dict):
        return [f"REMOTE_SERVICES[{name!r}] must be a dict of settings, not "
                f"{type(section).__name__}"]
    unknown = sorted(key for key in section if key not in SERVICE_KEYS)
    # Not ignored: a misspelt 'signing_kye' would leave this service signing
    # with the global key, which belongs to another pair of services.
    return [f"REMOTE_SERVICES[{name!r}] has an unknown key {key!r}. An ignored "
            f"key would leave the global value in force for this service -- "
            f"for a credential, another service's. Allowed: "
            f"{', '.join(sorted(SERVICE_KEYS))}" for key in unknown]


class ServiceSettings:
    """The settings of one service: its section first, then the globals.

    Reads like :class:`LazySettings`, so a backend, an auth method or the
    doctor can take one without knowing.
    """

    def __init__(self, name, section, base=None):
        problems = service_section_problems(name, section)
        if problems:
            raise ConfigurationError('; '.join(problems))
        self.name = name
        self.base = base if base is not None else SETTINGS
        self._values = {setting_name(key): value for key, value in section.items()}

    def get_raw(self, setting_name_, default=None):
        """The setting as written, from the section or else from the globals."""
        if setting_name_ in self._values:
            return self._values[setting_name_]
        return self.base.get_raw(setting_name_, default)

    def get_value(self, setting_name_, default=None):
        """The setting, with any secret reference resolved."""
        return reveal(self.get_raw(setting_name_, default))

    def overrides(self, setting_name_):
        """Whether the section itself sets ``setting_name_``."""
        return setting_name_ in self._values

    def __getattr__(self, name):
        if name.startswith('_'):
            raise AttributeError(name)
        value = self.get_value(name, _UNSET)
        if value is _UNSET:
            raise AttributeError(f"service {self.name!r} has no setting '{name}'")
        return value

    def __repr__(self):
        # Names only: values can be secrets.
        return (f'<ServiceSettings {self.name} '
                f'sets={sorted(k.lower() for k in self._values)}>')


def service_settings(name, base=None):
    """The :class:`ServiceSettings` for ``name``, from ``REMOTE_SERVICES``.

    A name with no section is an error rather than the global settings: those
    point at another service.
    """
    base = base if base is not None else SETTINGS
    services = base.get_raw('REMOTE_SERVICES') or {}
    if not isinstance(services, dict):
        raise ConfigurationError(
            f"REMOTE_SERVICES must be a dict of {{service name: settings}}, "
            f"not {type(services).__name__}")
    if name not in services:
        known = ', '.join(sorted(services)) or 'none'
        raise ConfigurationError(
            f"No REMOTE_SERVICES entry for service {name!r} (configured: "
            f"{known}). Falling back to the global settings would send its "
            f"requests to whatever REMOTE_MODEL_BASE_URL points at, which is "
            f"another service. Add REMOTE_SERVICES[{name!r}] = {{'url': ...}}.")
    return ServiceSettings(name, services[name], base=base)
