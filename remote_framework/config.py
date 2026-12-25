"""Configuration layer.

The core of the library must not require Django. This module exposes a single
``SETTINGS`` object that resolves values in this order:

1. Django's ``settings`` module, when Django is installed *and* configured.
2. What :func:`configure` set, from its sources: a TOML file, the
   environment, Flask's ``app.config``, keyword arguments.
3. The agnostic defaults declared on :class:`RemoteSettings`.
4. The ``default`` passed to :meth:`get_value`.

Resolution happens on every access, not at import time, so importing
``remote_framework`` before ``django.setup()`` -- or changing settings inside a
test with ``override_settings`` -- behaves as a caller would expect.
"""

# No `from __future__ import annotations` here, unlike every other module:
# the annotations of RemoteSettings are read at runtime, to parse a setting out
# of the environment (_declared_type), which reads both `X | None` and
# t.Optional[X].
import types
import typing as t
from collections.abc import Callable, Mapping

from .exceptions import ConfigurationError
from .secret import EnvSecret, FileSecret, reveal

if t.TYPE_CHECKING:
    import os

_UNSET = object()


class RemoteSettings:
    """Basic configuration container. Defines setting names and agnostic defaults."""

    REMOTE_MODEL_TIMEOUT: float = 30
    REMOTE_MODEL_MAX_RETRIES: int = 3
    REMOTE_MODEL_BASE_URL: str = ''
    REMOTE_MODEL_BACKEND: str = 'http'
    REMOTE_MODEL_AUTH_METHOD: str = 'none'
    #: Named security posture: 'public', 'internal' or 'dev'.
    #: See remote_framework.security.PROFILES.
    REMOTE_MODEL_SECURITY_PROFILE: str = 'public'
    #: None means "whatever the security profile says". Setting it explicitly
    #: overrides the profile.
    REMOTE_MODEL_REQUIRE_HTTPS: bool | None = None
    REMOTE_MODEL_ALLOWED_HOSTS: list | None = None  # None = all hosts allowed
    #: Send traffic through a proxy named in the environment. None means
    #: "whatever the security profile says": no under 'internal', where a
    #: proxied connection would bypass the address pin, yes elsewhere. Setting
    #: it explicitly overrides the profile.
    REMOTE_MODEL_TRUST_ENV_PROXIES: bool | None = None
    #: Maximum redirects to follow. Each hop is revalidated.
    REMOTE_MODEL_MAX_REDIRECTS: int = 5
    #: Connect to the address the validator approved instead of resolving the
    #: hostname a second time. Closes the DNS rebinding window. Turn it off
    #: only if a custom transport adapter needs to own the connection.
    REMOTE_MODEL_PIN_ADDRESS: bool = True
    #: Path to the client certificate presented for mTLS. May hold the private
    #: key too, which is how a SPIFFE helper usually writes it.
    REMOTE_MODEL_TLS_CLIENT_CERT: str | None = None
    #: Path to the private key, when it lives in its own file.
    REMOTE_MODEL_TLS_CLIENT_KEY: str | None = None
    #: Verify the peer's certificate. False is refused outside the 'dev'
    #: profile: unverified TLS accepts any host that can answer.
    REMOTE_MODEL_TLS_VERIFY: bool = True
    #: CA bundle (file or directory) used to verify the peer. None uses the
    #: system trust store, via certifi.
    REMOTE_MODEL_TLS_CA_BUNDLE: str | None = None
    #: Require the peer's certificate to carry a SPIFFE ID from this trust
    #: domain. Replaces the hostname check with an identity check.
    REMOTE_MODEL_SPIFFE_TRUST_DOMAIN: str | None = None
    #: Exact SPIFFE IDs the peer may present. Combines with the trust domain.
    REMOTE_MODEL_SPIFFE_ALLOWED_IDS: list | None = None
    #: File the platform rewrites with a short-lived service token. This is
    #: the shape of a projected Kubernetes service account token.
    REMOTE_MODEL_TOKEN_FILE: str | None = None
    #: Dotted path to a callable returning a token, for any flow this library
    #: does not implement itself.
    REMOTE_MODEL_TOKEN_SOURCE: str | None = None
    #: Audience the token must carry. A token minted for another service is
    #: not sent: the callee could replay it against the one it was meant for.
    REMOTE_MODEL_TOKEN_AUDIENCE: str | None = None
    #: Seconds before expiry at which a token is replaced.
    REMOTE_MODEL_TOKEN_LEEWAY: float = 30.0
    #: Shared secret used to sign outbound requests. A signing key authorises
    #: whoever holds it, so one key belongs to exactly one pair of services.
    REMOTE_MODEL_SIGNING_KEY: str | None = None
    #: Key id sent alongside the signature, so the callee can rotate keys and
    #: tell its callers apart.
    REMOTE_MODEL_SIGNING_KEY_ID: str | None = None
    #: Answering side: {key id: secret, or a list of secrets while a key rotates}. Required by RemoteSignatureMiddleware.
    REMOTE_MODEL_SIGNING_KEYS: dict | None = None
    #: How old an inbound signature may be, in seconds.
    REMOTE_MODEL_SIGNATURE_MAX_AGE: float = 300.0
    #: Path prefixes that require a signature. Default: every path.
    REMOTE_MODEL_SIGNATURE_REQUIRED_PREFIXES: list | None = None
    #: Dotted path to a nonce store class. The default is per-process, which
    #: behind several workers means a replay can land on a different one; use
    #: ``remote_framework.redis.RedisNonceStore`` there. Every door reads it.
    REMOTE_MODEL_SIGNATURE_NONCE_STORE: str | None = None
    #: Dotted path to the store a door's ``idempotency=True`` keeps answers in.
    #: The default is per-process, which behind several workers runs a retried
    #: write again; use ``remote_framework.redis.RedisIdempotencyStore`` there.
    REMOTE_MODEL_IDEMPOTENCY_STORE: str | None = None
    #: How many requests each caller may make of a contract this process serves:
    #: ``"100/s"`` for each one, or ``{"*": "100/s", "reports": "300/m"}`` with
    #: limits of their own for some. Over it, the answer is a 429 with
    #: ``Retry-After``. None limits nobody.
    REMOTE_MODEL_RATE_LIMITS: dict | str | None = None
    #: Dotted path to where the requests of each caller are counted. The default
    #: is per-process, so behind four workers a caller gets up to four times its
    #: limit; use ``remote_framework.redis.RedisRateLimitStore`` to count together.
    REMOTE_MODEL_RATE_LIMIT_STORE: str | None = None
    #: Dotted path to where a server keeps which callers still use what its
    #: contract is retiring, for ``remote contract usage``. None says it once in
    #: each process's log; ``remote_framework.redis.RedisUsageStore`` keeps one
    #: table for all of them.
    REMOTE_MODEL_USAGE_STORE: str | None = None
    #: Seconds a repeat of a write waits for the request still running under
    #: its ``Idempotency-Key``, never past its own deadline, before answering
    #: 409 with ``Retry-After``. 0 answers at once.
    REMOTE_MODEL_IDEMPOTENCY_WAIT: float = 10.0
    #: Key of the fingerprint that ties an ``Idempotency-Key`` to its body:
    #: an HMAC with it, where without it the fingerprint is a plain SHA-256
    #: of the body, which a dictionary attack against the store reverses for a
    #: short value. A body that carries a write-only field (a
    #: password) is not remembered at all without it. Every worker of the
    #: service shares one; a secret reference is the usual way to give it.
    REMOTE_MODEL_IDEMPOTENCY_SECRET: str | None = None
    #: Seconds the code that undoes a failed write gets, from the moment it
    #: starts, whatever was left of the request's deadline: a serving hook's
    #: code after its ``yield`` when the write fails, and any block under
    #: ``compensating()``. Bounded, so an undo against a dead service ends.
    REMOTE_MODEL_COMPENSATION_GRACE: float = 5.0
    #: Dotted path to where the undos a hook records with ``undo_later`` wait.
    #: None keeps them in this process, which survives an
    #: undo that failed but not a process that died; name
    #: ``remote_framework.redis.RedisUndoJournal`` to survive both.
    REMOTE_MODEL_UNDO_JOURNAL: str | None = None
    #: The largest request body an HTTP door reads, in bytes. A
    #: bigger one is answered 413 before the rest is read: unbounded, one
    #: request could fill the memory of the process. None reads any size.
    REMOTE_MODEL_MAX_BODY_SIZE: int | None = 1048576
    #: Seconds a recorded undo waits before ``remote reconcile`` runs it: a
    #: younger one may belong to a write still running in another process.
    REMOTE_MODEL_UNDO_AFTER: float = 300.0
    #: Query parameters, beyond the built-in ones (``token``, ``api_key``,
    #: ``signature``, ``sig``, ``code`` ...), whose values are masked wherever
    #: the library logs a URL or puts one in an exception.
    REMOTE_MODEL_REDACTED_QUERY_PARAMS: list | None = None
    #: The Redis the shared stores use: ``redis://``, ``rediss://`` (TLS) or
    #: ``unix://``. It usually carries a password, so prefer a secret reference.
    REMOTE_MODEL_REDIS_URL: str | None = None
    #: What every key the Redis stores write starts with, so two environments
    #: or two systems can share one Redis without reading each other's nonces
    #: and answers.
    REMOTE_MODEL_REDIS_PREFIX: str = 'remote_framework'
    #: Base of the exponential backoff between retries, in seconds. The actual
    #: delay is drawn uniformly from [0, base * 2**attempt] -- full jitter.
    REMOTE_MODEL_RETRY_BACKOFF: float = 0.5
    #: Ceiling for that base, in seconds.
    REMOTE_MODEL_RETRY_BACKOFF_MAX: float = 30.0
    #: Dotted path to an Instrumentation subclass or factory. None keeps the
    #: default: trace context is propagated, spans and metrics are dropped.
    REMOTE_MODEL_INSTRUMENTATION: str | None = None
    #: Send `traceparent` so the callee joins the same trace.
    REMOTE_MODEL_PROPAGATE_TRACE: bool = True
    #: Send the request context (tenant, user, correlation id) to the callee.
    REMOTE_MODEL_PROPAGATE_CONTEXT: bool = True
    REMOTE_MODEL_TENANT_HEADER: str = 'X-Tenant-Id'
    REMOTE_MODEL_USER_HEADER: str = 'X-User-Id'
    REMOTE_MODEL_CORRELATION_HEADER: str = 'X-Correlation-Id'
    #: Believe an inbound identity header. Off by default: `X-User-Id: 1` is an
    #: impersonation primitive for any service that trusts it unverified.
    #: `True` believes anyone who reaches the service: only behind a gateway or
    #: mesh that strips and re-sets it. A list of callers (`['gateway']`)
    #: believes only those, for requests they signed with the identity
    #: headers inside.
    REMOTE_MODEL_TRUST_IDENTITY_HEADERS: bool | list = False
    #: Differently-configured backends one model keeps alive at once. Each owns
    #: a connection pool, so this bounds a real resource.
    REMOTE_MODEL_BACKEND_CACHE_SIZE: int = 32
    #: Budget in seconds for a whole inbound request, installed by
    #: ``RemoteDeadlineMiddleware``. None = no deadline unless the caller sets
    #: one. Doubles as the ceiling for an inbound deadline header: an upstream
    #: service can shrink this service's budget, never inflate it.
    REMOTE_MODEL_DEADLINE: float | None = None
    #: How many times a server runs an action again when the record changed
    #: between reading and writing it, before answering 409. Each
    #: run waits a random, growing moment first.
    REMOTE_MODEL_ACTION_CONFLICT_RETRIES: int = 20
    #: Seconds a server keeps running again an action that keeps losing races
    #: for one record, before answering 409; never past the request's
    #: deadline.
    REMOTE_MODEL_ACTION_CONFLICT_PATIENCE: float = 2.0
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
    REMOTE_SERVICES: dict | None = None
    #: Bytes of answers each client keeps of the reads whose contract has
    #: ``cache=``. 0 keeps none, and every read is a request.
    REMOTE_MODEL_READ_CACHE_SIZE: int = 16777216
    #: How the generated client reaches a service: 'http' or 'grpc'. None
    #: means "what the URL says": grpc:// and grpcs:// are gRPC.
    REMOTE_MODEL_TRANSPORT: str | None = None
    #: The protobuf lock of the contract, a path, when it is not the file
    #: committed next to the contract's module.
    REMOTE_MODEL_PROTOBUF_LOCK: str | None = None

    def __init__(self, **kwargs: t.Any) -> None:
        """Override the defaults. A name the library does not read is refused.

        It used to be dropped: ``RemoteSettings(REMOTE_MODEL_SIGNNG_KEY=...)``
        left requests unsigned without a word, while a misspelt key in
        ``REMOTE_SERVICES`` was already an error.
        """
        #: {setting name: label of the source that set it}, filled by
        #: configure(). Lower-case, so it is never taken for a setting.
        self._origins: dict[str, str] = {}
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

    def origin(self, setting_name: str) -> str | None:
        """The label of the source that set ``setting_name``, or ``None``."""
        return self._origins.get(setting_name)

    def sources(self) -> list[str]:
        """The label of every source a value came from, in the order read."""
        return list(dict.fromkeys(label for origin in self._origins.values()
                                  for label in origin.split(MERGED)))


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


def known_settings() -> set[str]:
    """Every setting name the library reads."""
    return {name for name in dir(RemoteSettings) if name.isupper()} | READ_WITH_A_DEFAULT


def check_setting_name(name: str) -> None:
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


def configure(*sources: "Source", from_env: bool = False,
              environ: Mapping[str, str] | None = None, **settings: t.Any) -> None:
    """Configure the library in a process without Django settings.

    FastAPI, Flask, a worker, a script::

        configure(FileSource('remote.toml'), from_env=True)
        configure(REMOTE_MODEL_SECURITY_PROFILE='internal',
                  REMOTE_SERVICES={'catalog': {'url': ..., 'signing_key': ...}})

    Each positional argument is a :class:`Source`, read once, here. Later
    ones win over earlier ones; ``from_env=True`` reads the environment
    (``environ``, by default ``os.environ``) after them, and the keyword
    arguments win over everything -- the usual order of a file, the
    environment and the code. A setting is replaced whole: a
    ``REMOTE_SERVICES`` from the environment, as JSON, replaces the file's.
    One key of one destination is changed instead with
    ``REMOTE_SERVICES__<NAME>__<KEY>`` (``REMOTE_SERVICES__CATALOGO__URL``),
    which keeps the rest of that destination and the other destinations.

    Every source is read, and every name and ``REMOTE_SERVICES`` section
    checked, before anything is set: a misspelt name in the environment
    refuses to start rather than leaving half a configuration in force. Values
    are added to what is configured already, and each remembers which source
    set it, which is what ``remote doctor`` reports.

    With Django settings configured this refuses: Django's settings are read
    first, so values given here would be shadowed by any it also defines.
    """
    if _get_django_settings() is not None:
        raise ConfigurationError(
            'Django settings are configured in this process, and they are read '
            'before anything configure() sets: put these in settings.py instead.')
    for source in sources:
        if not callable(getattr(source, 'read', None)):
            raise TypeError(
                f'configure() takes sources as positional arguments -- '
                f'FileSource, EnvironmentSource, or an object with read() -- '
                f'and settings as keyword arguments; got '
                f'{type(source).__name__}.')
    chain = list(sources)
    if from_env:
        chain.append(EnvironmentSource(environ))
    if settings:
        chain.append(_Arguments(settings))

    values, origins = read_sources(
        chain, base_services=getattr(AGNOSTIC_SETTINGS, 'REMOTE_SERVICES', None),
        base_origin=AGNOSTIC_SETTINGS.origin('REMOTE_SERVICES'))
    for name, value in values.items():
        setattr(AGNOSTIC_SETTINGS, name, value)
    AGNOSTIC_SETTINGS._origins.update(origins)


#: Joins the labels of the sources that shaped one setting, in an origin.
MERGED = ' + '


def read_sources(chain: t.Iterable[t.Any], base_services: t.Any = None,
                 base_origin: str | None = None
                 ) -> tuple[dict[str, t.Any], dict[str, str]]:
    """Read and check ``chain`` in order: ``({name: value}, {name: source label})``.

    Later sources win, a setting at a time, except :class:`ServiceOverrides`,
    which change keys of destinations already in ``REMOTE_SERVICES`` -- the
    ones read so far, or else ``base_services``. Nothing is set: every name
    and every section is checked first, so a mistake refuses to start
    rather than leaving half a configuration in force.
    """
    values: dict[str, t.Any] = {}
    origins: dict[str, str] = {}
    for source in chain:
        label = source_label(source)
        found = source.read()
        if not isinstance(found, dict):
            raise ConfigurationError(
                f'{label}: read() returned {type(found).__name__}, not a dict '
                f'of {{setting name: value}}.')
        for name in found:
            try:
                check_setting_name(name)
            except ConfigurationError as error:
                raise ConfigurationError(_from(label, error)) from None
        found = dict(found)
        overrides = found.get('REMOTE_SERVICES')
        before_origin = origins.get('REMOTE_SERVICES', base_origin)
        if isinstance(overrides, ServiceOverrides):
            try:
                found['REMOTE_SERVICES'] = overrides.apply_to(
                    values.get('REMOTE_SERVICES', base_services))
            except ConfigurationError as error:
                raise ConfigurationError(_from(label, error)) from None
        values.update(found)
        origins.update(dict.fromkeys(found, label))
        if isinstance(overrides, ServiceOverrides) and before_origin:
            origins['REMOTE_SERVICES'] = f'{before_origin}{MERGED}{label}'

    services = values.get('REMOTE_SERVICES')
    if services is not None:
        label = origins['REMOTE_SERVICES']
        if not isinstance(services, dict):
            raise ConfigurationError(_from(label, (
                f'REMOTE_SERVICES must be a dict of {{service name: settings}}, '
                f'not {type(services).__name__}')))
        problems = [p for name, section in services.items()
                    for p in service_section_problems(name, section)]
        if problems:
            raise ConfigurationError(_from(label, '; '.join(problems)))
    return values, origins


#: What a variable that changes one key of one destination starts with:
#: ``REMOTE_SERVICES__CATALOGO__URL``.
SERVICE_OVERRIDE_PREFIX = 'REMOTE_SERVICES__'


class ServiceOverrides(dict[str, dict[str, t.Any]]):
    """``{destination as the variable names it: {key: value}}``, to merge, not replace.

    A source returns one as its ``REMOTE_SERVICES`` to change keys of
    destinations that are already there. The destination is matched without
    regard to case, and with ``_`` for ``-``: ``REMOTE_SERVICES__ORDER_API__URL``
    changes ``order-api``.
    """

    def apply_to(self, services: t.Any) -> dict[str, t.Any]:
        """A copy of ``services`` with these keys changed."""
        if services is not None and not isinstance(services, dict):
            raise ConfigurationError(
                f'REMOTE_SERVICES must be a dict of {{service name: settings}}, '
                f'not {type(services).__name__}')
        merged: dict[str, t.Any] = {
            name: dict(section) if isinstance(section, dict) else section
            for name, section in (services or {}).items()}
        for written, keys in self.items():
            matches = [name for name in merged if _env_form(name) == written]
            if len(matches) != 1:
                known = ', '.join(sorted(merged)) or 'none'
                how = 'matches more than one' if matches else 'matches none'
                raise ConfigurationError(
                    f'{SERVICE_OVERRIDE_PREFIX}{written}__... changes a destination '
                    f'already in REMOTE_SERVICES, and {written!r} {how} of them '
                    f'(known: {known}). A new destination is declared whole: in the '
                    f'file, or as REMOTE_SERVICES in JSON.')
            section = merged[matches[0]]
            if isinstance(section, dict):     # otherwise the section check says so
                section.update(keys)
        return merged


def _env_form(name: str) -> str:
    return name.upper().replace('-', '_')


def service_overrides_from_env(environ: Mapping[str, str] | None = None
                               ) -> ServiceOverrides:
    """Every ``REMOTE_SERVICES__<NAME>__<KEY>`` in the environment, parsed.

    ``<KEY>`` is a key of a ``REMOTE_SERVICES`` section (``URL``,
    ``SIGNING_KEY``, ``TIMEOUT``), read with the type of the setting it
    stands for, as :func:`settings_from_env` reads that setting. A key no
    section takes refuses to start: a misspelt ``SIGNING_KYE`` would leave
    the destination signing with the old key.
    """
    import os
    environ = os.environ if environ is None else environ
    found = ServiceOverrides()
    for variable in sorted(environ):
        if not variable.startswith(SERVICE_OVERRIDE_PREFIX):
            continue
        destination, separator, key = variable[len(SERVICE_OVERRIDE_PREFIX):].partition('__')
        key = key.lower()
        if not destination or not separator or key not in SERVICE_KEYS:
            raise ConfigurationError(
                f'{variable} in the environment: a destination\'s key is changed with '
                f'{SERVICE_OVERRIDE_PREFIX}<NAME>__<KEY>, and <KEY> is one of '
                f'{", ".join(sorted(k.upper() for k in SERVICE_KEYS))}.')
        found.setdefault(destination.upper(), {})[key] = _parse_env(
            variable, setting_name(key), environ[variable])
    return found


def _from(label: str, error: str | Exception) -> str:
    """An error, prefixed with the source it came from unless that is the call itself."""
    return str(error) if label == _Arguments.label else f'{label}: {error}'


def settings_from_env(environ: Mapping[str, str] | None = None) -> dict[str, t.Any]:
    """Every setting of the library present in the environment, parsed.

    A variable has the setting's own name (``REMOTE_MODEL_TIMEOUT=5``).
    Booleans read ``true``/``false``/``1``/``0``/``yes``/``no``; numbers as
    numbers; a value starting with ``{`` or ``[`` as JSON, which is how
    ``REMOTE_SERVICES`` and lists of hosts travel. Anything else is text.
    """
    import os
    environ = os.environ if environ is None else environ
    found: dict[str, t.Any] = {}
    for name in sorted(known_settings()):
        if name in environ:
            found[name] = _parse_env(name, name, environ[name])
    return found


def _parse_env(variable: str, name: str, raw: str) -> t.Any:
    """The text of ``variable``, read with the declared type of setting ``name``."""
    import json
    text = raw.strip()
    # The declared type, not the default's: several default to None.
    kind = _declared_type(name)
    try:
        if text[:1] in ('{', '['):
            return json.loads(text)
        if text.lower() in ('none', 'null'):
            return None
        if kind is bool:
            lowered = text.lower()
            if lowered not in ('true', 'false', '1', '0', 'yes', 'no'):
                raise ValueError(f'not a boolean: {text!r}')
            return lowered in ('true', '1', 'yes')
        if kind is int:
            return int(text)
        if kind is float:
            return float(text)
        return text
    except ValueError as error:
        raise ConfigurationError(f'{variable} in the environment: {error}') from None


def _declared_type(name: str) -> t.Any:
    """The type ``name`` is declared with on RemoteSettings, ``Optional`` taken off.

    ``REMOTE_MODEL_REQUIRE_HTTPS: bool | None`` is a boolean to read out
    of the environment: compared with ``bool`` as written, ``"false"`` would
    be read as the text ``"false"``, which is true.
    """
    kind: t.Any = RemoteSettings.__annotations__.get(name, str)
    origin: t.Any = t.get_origin(kind)
    # `X | None` is a types.UnionType, t.Optional[X] a typing.Union: the two
    # spellings of one optional setting, read alike.
    if origin is t.Union or origin is types.UnionType:
        others = [argument for argument in t.get_args(kind) if argument is not type(None)]
        if len(others) == 1:
            return others[0]
        if bool in others:
            # `true` is a boolean, and a list arrives as JSON: read as text,
            # `false` would be a caller named "false".
            return bool
    return kind


# --- WHERE SETTINGS COME FROM -------------------------------------------------

class Source:
    """A place settings are read from: a file, the environment, a mapping.

    :func:`configure` calls :meth:`read` once, at startup, and checks what it
    returns before setting anything. A value is not looked up again on every
    request: a setting that changes under a running process is a process
    whose behaviour nobody can reproduce. Secrets are the exception, and they
    already have their own mechanism (:mod:`remote_framework.secret`).

    Subclass it for a store of your own -- Consul, a parameter service --
    and return ``{setting name: value}`` from :meth:`read`, with the names the
    library reads (``REMOTE_MODEL_TIMEOUT``, ``REMOTE_SERVICES``). Any object
    with a ``read()`` and a ``label`` will do.
    """

    #: Names the source in ``remote doctor`` and in errors. Never a value.
    label = 'source'

    def read(self) -> dict[str, t.Any]:
        """``{setting name: value}``. Called once, by :func:`configure`."""
        raise NotImplementedError

    def __repr__(self) -> str:
        return f'<{type(self).__name__} {self.label}>'


def source_label(source: t.Any) -> str:
    """What a source is called in a report or an error."""
    return getattr(source, 'label', None) or type(source).__name__


class _Arguments(Source):
    """The keyword arguments of a :func:`configure` call."""

    label = 'configure()'

    def __init__(self, values: Mapping[str, t.Any]) -> None:
        self.values = dict(values)

    def read(self) -> dict[str, t.Any]:
        return dict(self.values)


class EnvironmentSource(Source):
    """Every setting present in the environment, under its own name.

    Parsed as :func:`settings_from_env` describes, and with each
    ``REMOTE_SERVICES__<NAME>__<KEY>`` changing one key of a destination
    already configured (:func:`service_overrides_from_env`). A misspelt
    setting name cannot be caught -- the environment holds everything else
    too -- so ``remote doctor --env`` is how to see what was read.
    """

    label = 'environment'

    def __init__(self, environ: Mapping[str, str] | None = None) -> None:
        self.environ = environ

    def read(self) -> dict[str, t.Any]:
        found = settings_from_env(self.environ)
        overrides = service_overrides_from_env(self.environ)
        if overrides:
            # A whole REMOTE_SERVICES in the same environment is the base the
            # per-destination variables change; otherwise what was read before.
            found['REMOTE_SERVICES'] = (overrides.apply_to(found['REMOTE_SERVICES'])
                                        if 'REMOTE_SERVICES' in found else overrides)
        return found


class MappingSource(Source):
    """The library's settings out of a mapping that holds others too.

    Flask's ``app.config`` is the case: every ``REMOTE_MODEL_*`` key and
    ``REMOTE_SERVICES`` are taken, everything else is the application's.
    """

    def __init__(self, mapping: Mapping[str, t.Any], label: str = 'mapping') -> None:
        self.mapping = mapping
        self.label = label

    def read(self) -> dict[str, t.Any]:
        return {name: value for name, value in self.mapping.items()
                if name == 'REMOTE_SERVICES' or name.startswith('REMOTE_MODEL_')}


class FileSource(Source):
    """Settings from a TOML file: ``remote.toml``, or ``pyproject.toml``.

    Keys are the settings' own names, at the top of the file -- or under
    ``[tool.remote_framework]`` when the file is a ``pyproject.toml``::

        REMOTE_MODEL_SECURITY_PROFILE = "internal"

        [REMOTE_SERVICES.catalog]
        url = "https://catalog.internal/api"
        signing_key = { env = "CATALOGO_SIGNING_KEY" }

    A file is committed, so a secret in it is in the repository. Where the
    library expects one -- a signing key, a token, a password, a Redis URL --
    ``{ env = "NAME" }`` and ``{ file = "/path" }`` are written as references
    (:class:`~remote_framework.secret.EnvSecret`, ``FileSecret``) and read the
    way any reference is. Vault and AWS references are built in Python, with
    :func:`configure`.

    Reading TOML needs Python 3.11, or ``tomli`` before it
    (``pip install "remote-framework[toml]"``).
    """

    def __init__(self, path: t.Union[str, "os.PathLike[str]"]) -> None:
        import os
        self.path = os.fspath(path)
        self.label = self.path

    def read(self) -> dict[str, t.Any]:
        import os
        toml = _toml_reader(self.path)
        try:
            with open(self.path, 'rb') as handle:
                data = toml.load(handle)
        except FileNotFoundError:
            raise ConfigurationError(
                f'{self.path}: no such file (working directory {os.getcwd()}). '
                f'Starting on the defaults instead would run with whatever '
                f'security profile and services the defaults say.') from None
        except OSError as error:
            raise ConfigurationError(f'{self.path}: could not be read ({error}).') from None
        except ValueError as error:  # tomllib.TOMLDecodeError
            raise ConfigurationError(f'{self.path} is not valid TOML: {error}') from None
        if os.path.basename(self.path) == 'pyproject.toml':
            tool = data.get('tool')
            data = tool.get('remote_framework') if isinstance(tool, dict) else None
            if not isinstance(data, dict):
                raise ConfigurationError(
                    f'{self.path} has no [tool.remote_framework] table: in a '
                    f'pyproject.toml the settings go under it, so that they '
                    f'cannot be confused with another tool\'s.')
        return {name: _references(name, value, f'{self.label}: {name}')
                for name, value in data.items()}


def _toml_reader(path: str) -> t.Any:
    try:
        # mypy targets 3.10, which has no tomllib; 3.11 and later do.
        import tomllib  # type: ignore[import-not-found, unused-ignore]
    except ImportError:  # Python < 3.11
        try:
            import tomli as tomllib  # type: ignore[no-redef, unused-ignore]  # same API
        except ImportError:
            raise ConfigurationError(
                f'Reading {path} needs Python 3.11 or later, or the tomli '
                f'package: pip install "remote-framework[toml]".') from None
    return tomllib


#: Settings that hold key material: a value, or for REMOTE_MODEL_SIGNING_KEYS
#: a mapping of them. ``remote doctor`` audits these; a TOML file may write
#: them as references.
SECRET_SETTINGS = (
    'REMOTE_MODEL_SIGNING_KEY',
    'REMOTE_MODEL_SIGNING_KEYS',
    'REMOTE_MODEL_API_TOKEN',
    'REMOTE_MODEL_BASIC_PASSWORD',
    'REMOTE_MODEL_JWT_SECRET_KEY',
    'REMOTE_MODEL_OAUTH_CLIENT_SECRET',
    'REMOTE_MODEL_IDEMPOTENCY_SECRET',
)

#: Keys of REMOTE_MODEL_AUTH_CONFIG that are credentials, not options.
SECRET_AUTH_KEYS = ('token', 'password', 'secret_key', 'client_secret',
                    'access_token', 'refresh_token')

_REFERENCE_KINDS = {'env': EnvSecret, 'file': FileSecret}


def _references(name: str, value: t.Any, where: str) -> t.Any:
    """``value`` with every ``{env = ...}``/``{file = ...}`` where a secret goes made a reference.

    Only there. ``{env = "X"}`` anywhere else is left as the table it is, so a
    key id or a service that happens to be called ``env`` is never read as a
    pointer to a variable.
    """
    if name == 'REMOTE_MODEL_SIGNING_KEYS' and isinstance(value, dict):
        # A key being rotated is a list of secrets, each its own reference.
        return {key: ([_secret(one, f"{where}['{key}'][{index}]")
                       for index, one in enumerate(item)]
                      if isinstance(item, list) else _secret(item, f"{where}['{key}']"))
                for key, item in value.items()}
    if name in SECRET_SETTINGS or name == 'REMOTE_MODEL_REDIS_URL':
        return _secret(value, where)
    if name == 'REMOTE_MODEL_AUTH_CONFIG' and isinstance(value, dict):
        return {key: _secret(item, f"{where}['{key}']") if key in SECRET_AUTH_KEYS else item
                for key, item in value.items()}
    if name == 'REMOTE_SERVICES' and isinstance(value, dict):
        return {service: ({key: _references(setting_name(key), item,
                                            f'{where}.{service}.{key}')
                           for key, item in section.items()}
                          if isinstance(section, dict) else section)
                for service, section in value.items()}
    return value


def _secret(value: t.Any, where: str) -> t.Any:
    if not isinstance(value, dict):
        return value
    if len(value) == 1:
        (kind, target), = value.items()
        if kind in _REFERENCE_KINDS and isinstance(target, str) and target:
            return _REFERENCE_KINDS[kind](target)
    # Keys only: a mistyped reference may well hold the secret itself.
    raise ConfigurationError(
        f'{where}: a secret is written as {{ env = "VARIABLE" }} or '
        f'{{ file = "/path" }}, or as a plain string; this is a table with the '
        f'keys {sorted(value)}. Vault and AWS references are built in Python, '
        f'with configure().')


def _get_django_settings() -> t.Any:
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


#: How :meth:`LazySettings.origin` names a value read from Django's settings.
DJANGO_LABEL = 'Django settings'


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

    def origin(self, setting_name: str) -> str | None:
        """Where the value in force came from, for ``remote doctor``.

        ``'Django settings'``, the label of the source :func:`configure` read
        it from (a file's path, ``'environment'``, ``'configure()'``), or
        ``None`` when it is the library's default.
        """
        django_settings = _get_django_settings()
        if django_settings is not None:
            if getattr(django_settings, setting_name, _UNSET) is not _UNSET:
                return DJANGO_LABEL
        return AGNOSTIC_SETTINGS.origin(setting_name)

    def sources(self) -> list[str]:
        """The label of every source a value in force came from, in the order read."""
        found = [DJANGO_LABEL] if _get_django_settings() is not None else []
        return found + AGNOSTIC_SETTINGS.sources()

    def __getattr__(self, name: str) -> t.Any:
        if name.startswith('_'):
            raise AttributeError(name)
        value = self.get_value(name, _UNSET)
        if value is _UNSET:
            raise AttributeError(
                f"'{type(self).__name__}' has no setting '{name}'")
        return value

    def __repr__(self) -> str:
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


class SettingsLike(t.Protocol):
    """What reads settings: RemoteSettings, the live SETTINGS, ServiceSettings.

    They share no base class; a backend, an auth method or the doctor takes
    any of them.
    """

    def get_raw(self, setting_name: str, default: t.Any = None) -> t.Any: ...

    def get_value(self, setting_name: str, default: t.Any = None) -> t.Any: ...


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
    'max_retries', 'retry_backoff', 'retry_backoff_max', 'read_cache_size',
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


def instance_from_setting(setting_name: str) -> t.Any:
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


def setting_name(key: str) -> str:
    """The setting a ``REMOTE_SERVICES`` key stands for."""
    return _ALIASES.get(key, 'REMOTE_MODEL_' + key.upper())


def service_section_problems(name: str, section: t.Any) -> list[str]:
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

    def __init__(self, name: str, section: Mapping[str, t.Any],
                 base: t.Optional["SettingsLike"] = None) -> None:
        problems = service_section_problems(name, section)
        if problems:
            raise ConfigurationError('; '.join(problems))
        self.name = name
        self.base: SettingsLike = base if base is not None else SETTINGS
        self.section = section
        self._values = {setting_name(key): value for key, value in section.items()}

    def get_raw(self, setting_name_: str, default: t.Any = None) -> t.Any:
        """The setting as written, from the section or else from the globals."""
        if setting_name_ in self._values:
            return self._values[setting_name_]
        return self.base.get_raw(setting_name_, default)

    def get_value(self, setting_name_: str, default: t.Any = None) -> t.Any:
        """The setting, with any secret reference resolved."""
        return reveal(self.get_raw(setting_name_, default))

    def overrides(self, setting_name_: str) -> bool:
        """Whether the section itself sets ``setting_name_``."""
        return setting_name_ in self._values

    def origin(self, setting_name_: str) -> str | None:
        """Where the value came from: wherever REMOTE_SERVICES did, for the section's."""
        find: Callable[[str], str | None] | None = getattr(self.base, 'origin', None)
        if find is None:
            return None
        return find('REMOTE_SERVICES' if setting_name_ in self._values else setting_name_)

    def __getattr__(self, name: str) -> t.Any:
        if name.startswith('_'):
            raise AttributeError(name)
        value = self.get_value(name, _UNSET)
        if value is _UNSET:
            raise AttributeError(f"service {self.name!r} has no setting '{name}'")
        return value

    def __repr__(self) -> str:
        # Names only: values can be secrets.
        return (f'<ServiceSettings {self.name} '
                f'sets={sorted(k.lower() for k in self._values)}>')


def service_settings(name: str, base: t.Optional["SettingsLike"] = None) -> ServiceSettings:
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
