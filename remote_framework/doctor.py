"""Audit the configuration and say what is unsafe, before a request proves it.

The security layer -- profiles, address pinning, mTLS, SPIFFE, service
tokens, HMAC signing -- is configured through about thirty settings, and the
dangerous ones do not fail loudly. Without ``REMOTE_MODEL_SIGNING_KEY`` nothing
is signed. Without ``REMOTE_MODEL_TOKEN_AUDIENCE`` the confused-deputy check
never runs. A ``REMOTE_MODEL_SIGNING_KEYS`` with no middleware verifies nothing
at all. Each of those is a security control that is present in ``settings.py``
and absent from the running process, which is the worst combination there is:
the team believes it is protected.

So this module answers one question -- *what is configured, and what does that
actually do?* -- as a list of findings with stable codes, an exit status, and
no network traffic unless asked.

Three rules shape it:

**No secrets in the output.** A doctor report gets pasted into issues and CI
logs. Key material is described -- its length, whether it parses -- and never
printed.

**Offline by default.** ``--online`` opts into DNS. A check that fails because
CI cannot resolve a production hostname is a check the team turns off.

**A finding names its consequence.** "TLS verification is off" is a fact; "any
host on the path can read and rewrite every request" is the reason somebody
acts on it.
"""

from __future__ import annotations

import importlib
import math
import os
from collections.abc import Callable, Iterable, Iterator
from typing import TYPE_CHECKING, Any, overload
from urllib.parse import ParseResult, urlparse

from .config import (
    CREDENTIAL_KEYS,
    DJANGO_LABEL,
    SECRET_AUTH_KEYS,
    SECRET_SETTINGS,
    SETTINGS,
    ServiceSettings,
    _get_django_settings,
    service_section_problems,
    setting_name,
)
from .exceptions import ConfigurationError
from .secret import AWSSecret, VaultSecret, is_ref
from .security import (
    BLOCKED_HOSTNAMES,
    PROFILES,
    SecurityProfile,
    classify_address,
    parse_ip_literal,
    resolve_hostname,
)

if TYPE_CHECKING:
    CheckFunction = Callable[['Audit'], Iterator['Finding']]

CRITICAL = 'critical'
WARNING = 'warning'
NOTE = 'note'

#: Worst first. Sorting by this keeps what breaks production above what is
#: merely untidy.
LEVEL_ORDER = {CRITICAL: 0, WARNING: 1, NOTE: 2}

SIGNATURE_MIDDLEWARE = 'remote_framework.middleware.RemoteSignatureMiddleware'
DEADLINE_MIDDLEWARE = 'remote_framework.middleware.RemoteDeadlineMiddleware'
CONTEXT_MIDDLEWARE = 'remote_framework.middleware.RemoteContextMiddleware'

#: Shortest secret this will not complain about. 32 characters is the output
#: width of the SHA-256 the signature is built on; a shorter key is the weakest
#: part of an otherwise sound construction.
MIN_SECRET_LENGTH = 32

#: Distinguishes "use the process's Django settings" from an explicit
#: ``None`` meaning "there are none".
_UNSET = object()

#: Secrets that were obviously never replaced.
PLACEHOLDER_SECRETS = frozenset({
    'secret', 'changeme', 'change-me', 'password', 'test', 'testing',
    'key', 'signing-key', 'your-secret-here', 'todo', 'xxx',
})

class Finding:
    """One thing worth saying about the configuration.

    ``code`` is stable and greppable -- it is what a team puts in an ignore
    list -- so it does not change once released.
    """

    __slots__ = ('level', 'code', 'summary', 'detail', 'fix')

    level: str
    code: str
    summary: str
    detail: str
    fix: str

    def __init__(self, level: str, code: str, summary: str, detail: str = '',
                 fix: str = '') -> None:
        self.level = level
        self.code = code
        self.summary = summary
        self.detail = detail
        self.fix = fix

    def as_dict(self) -> dict[str, str]:
        return {'level': self.level, 'code': self.code,
                'summary': self.summary, 'detail': self.detail, 'fix': self.fix}

    def __repr__(self) -> str:
        return f'<Finding {self.level} {self.code}>'


CHECKS: list[CheckFunction] = []


def check(func: CheckFunction) -> CheckFunction:
    """Register a check. Each one is a generator yielding :class:`Finding`."""
    CHECKS.append(func)
    return func


# --- WHAT A CHECK GETS ------------------------------------------------------

class Audit:
    """The configuration, resolved once, plus the facts several checks share.

    Checks ask this object rather than ``SETTINGS`` directly, so a caller can
    audit a settings object that is not the process's own. That is what makes
    the whole thing testable without wrapping every case in
    ``override_settings``.
    """

    def __init__(self, settings: Any = None, online: bool = False, django: Any = _UNSET,
                 read_secrets: bool = True) -> None:
        self.settings = settings if settings is not None else SETTINGS
        self.online = online
        #: Read the environment variables and files secrets point at. Off in
        #: CI, where production's variables legitimately do not exist and a
        #: red doctor would only teach people to ignore it.
        self.read_secrets = read_secrets
        #: Django's own settings -- DEBUG and MIDDLEWARE -- which are a
        #: different source from the library's. Passing it explicitly is what
        #: lets a caller audit a configuration that is not the running one.
        self.django = _get_django_settings() if django is _UNSET else django

    # --- READING ---

    def value(self, name: str, default: Any = None) -> Any:
        """The setting as written: a secret reference stays a reference.

        Auditing must never be the thing that calls Vault. A check that needs
        a secret's value asks :meth:`local_secret`, which knows what is cheap
        and allowed to read.
        """
        get_raw = getattr(self.settings, 'get_raw', None)
        if get_raw is None:
            return self.settings.get_value(name, default)
        return get_raw(name, default)

    def django_value(self, name: str, default: Any = None) -> Any:
        """A plain Django setting -- ``DEBUG``, ``MIDDLEWARE``.

        Returns ``default`` when Django is not configured, which is a normal
        way to run this: auditing a settings module that has not been through
        ``django.setup()`` still checks everything that is not Django's.
        """
        if self.django is None:
            return default
        return getattr(self.django, name, default)

    # --- DERIVED ---

    @property
    def profile_name(self) -> str:
        return self.value('REMOTE_MODEL_SECURITY_PROFILE', 'public')

    @property
    def profile(self) -> SecurityProfile | None:
        """The resolved profile, or ``None`` when the name is not one."""
        return PROFILES.get(self.profile_name)

    @property
    def base_url(self) -> str:
        return self.value('REMOTE_MODEL_BASE_URL', '') or ''

    @property
    def parsed_url(self) -> ParseResult | None:
        return urlparse(self.base_url) if self.base_url else None

    @property
    def services(self) -> dict[str, Any]:
        """``REMOTE_SERVICES``, when it is a dict of sections; empty otherwise."""
        services = self.value('REMOTE_SERVICES') or {}
        return services if isinstance(services, dict) else {}

    @property
    def answers_only(self) -> bool:
        """Whether this configuration names no destination and verifies callers.

        A service that only answers (catalog, say) has signing keys for who
        may call it and nothing to call: a missing base URL is its shape, not
        a mistake.
        """
        return (not self.base_url and not self.services
                and bool(self.value('REMOTE_MODEL_SIGNING_KEYS')))

    @property
    def calls_out(self) -> bool:
        """Whether the outbound checks apply to *these* settings.

        Not when the destinations are all in ``REMOTE_SERVICES``: each is
        audited on its own section, and the globals alone describe no call.
        Not when the service only answers. A configuration with neither still
        does, so a forgotten base URL is still caught.
        """
        return bool(self.base_url) or not (self.services or self.answers_only)

    @property
    def auth_method(self) -> str:
        return self.value('REMOTE_MODEL_AUTH_METHOD', 'none') or 'none'

    @property
    def client_cert(self) -> str | None:
        return self.value('REMOTE_MODEL_TLS_CLIENT_CERT')

    @property
    def spiffe_required(self) -> bool:
        return bool(self.value('REMOTE_MODEL_SPIFFE_TRUST_DOMAIN')
                    or self.value('REMOTE_MODEL_SPIFFE_ALLOWED_IDS'))

    @property
    def token_configured(self) -> bool:
        return bool(self.value('REMOTE_MODEL_TOKEN_FILE')
                    or self.value('REMOTE_MODEL_TOKEN_SOURCE'))

    @property
    def middleware(self) -> tuple[str, ...]:
        return tuple(self.django_value('MIDDLEWARE', ()) or ())

    def has_middleware(self, dotted_path: str) -> bool:
        return dotted_path in self.middleware

    @property
    def requires_https(self) -> bool:
        """Whether HTTPS is mandatory, honouring an explicit override."""
        explicit = self.value('REMOTE_MODEL_REQUIRE_HTTPS')
        if explicit is not None:
            return bool(explicit)
        return bool(self.profile and self.profile.require_https)

    @property
    def safe_base_url(self) -> str:
        """The base URL with any password blanked out.

        This module's first rule is that its output is safe to paste into an
        issue. The summary block prints the base URL, and a URL is allowed to
        carry credentials -- so it is redacted here rather than trusted not to
        have any.
        """
        parsed = self.parsed_url
        if parsed is None or not parsed.password:
            return self.base_url
        host = parsed.hostname or ''
        if parsed.port:
            host = f'{host}:{parsed.port}'
        return parsed._replace(
            netloc=f'{parsed.username}:***@{host}').geturl()

    def origin(self, name: str) -> str | None:
        """Where the value of ``name`` came from, if the settings can say."""
        find = getattr(self.settings, 'origin', None)
        return find(name) if find is not None else None

    def sources(self) -> list[str]:
        """Every source the settings were read from, if the settings can say."""
        find = getattr(self.settings, 'sources', None)
        return list(find()) if find is not None else []

    def secret_settings(self) -> list[tuple[str, Any]]:
        """``(label, value)`` for every place a secret is configured.

        The label names the setting -- and the key, for a mapping -- so a
        finding can say where without saying what.
        """
        found: list[tuple[str, Any]] = []
        for name in SECRET_SETTINGS:
            raw = self.value(name)
            if isinstance(raw, dict):
                for key, item in raw.items():
                    # A key being rotated is a list: each secret is checked.
                    if isinstance(item, (list, tuple)):
                        found.extend((f"{name}['{key}'][{index}]", one)
                                     for index, one in enumerate(item) if one)
                    elif item:
                        found.append((f"{name}['{key}']", item))
            elif raw:
                found.append((name, raw))
        config = self.value('REMOTE_MODEL_AUTH_CONFIG') or {}
        if isinstance(config, dict):
            found.extend((f"REMOTE_MODEL_AUTH_CONFIG['{key}']", config[key])
                         for key in SECRET_AUTH_KEYS if config.get(key))
        # A Redis URL is a secret when it carries a password, and only then:
        # redis://cache:6379/0 written into settings is no leak.
        url = self.value('REMOTE_MODEL_REDIS_URL')
        if is_ref(url) or (isinstance(url, str) and _password_in(url)):
            found.append(('REMOTE_MODEL_REDIS_URL', url))
        return found

    def local_secret(self, value: Any) -> str | None:
        """A secret's value, if reading it is allowed and needs no network.

        ``None`` otherwise: a remote reference while offline, any reference
        with ``read_secrets`` off, anything that fails to read.
        """
        if not is_ref(value):
            return value if isinstance(value, str) else None
        if not self.read_secrets:
            return None
        if isinstance(value, (VaultSecret, AWSSecret)) and not self.online:
            return None
        try:
            return value.resolve()
        except ConfigurationError:
            return None

    def read_text(self, path: str | os.PathLike[str], limit: int = 64 * 1024) -> str | None:
        """Read a file, or return ``None``. Never raises, never logs content."""
        try:
            with open(path, encoding='utf-8', errors='replace') as handle:
                return handle.read(limit)
        except OSError:
            return None


# --- WHAT WAS READ -----------------------------------------------------------

@check
def nothing_was_read(audit: Audit) -> Iterator[Finding]:
    """Audit the defaults, and every finding below is about a service nobody runs."""
    if audit.django is not None or audit.sources():
        return
    yield Finding(
        WARNING, 'config.nothing-read',
        "No settings were read: this audits the library's defaults.",
        'There is no Django settings module and no source was given, so the '
        'findings below are not about the configuration your service starts '
        'with.',
        'Pass what its startup reads: --config remote.toml, --env, or --app '
        'package.module (or --settings for Django).')


# --- PROFILE AND DESTINATION ------------------------------------------------

@check
def profile_is_known(audit: Audit) -> Iterator[Finding]:
    if audit.profile is not None:
        return
    yield Finding(
        CRITICAL, 'profile.unknown',
        f"Security profile '{audit.profile_name}' does not exist.",
        'Building any backend raises SecurityError, so nothing that talks to '
        'a remote service starts at all.',
        f"Set REMOTE_MODEL_SECURITY_PROFILE to one of: "
        f"{', '.join(sorted(PROFILES))}.")


@check
def dev_profile_outside_debug(audit: Audit) -> Iterator[Finding]:
    if audit.profile_name != 'dev':
        return
    debug = audit.django_value('DEBUG')
    if debug:
        return
    yield Finding(
        CRITICAL if debug is False else WARNING, 'profile.dev-in-production',
        "The 'dev' profile is active and DEBUG is not on.",
        "'dev' allows plain HTTP, loopback, private addresses and hosts that "
        'do not resolve. It exists so nobody has to switch protections off '
        'one by one on their laptop; it is not a production posture.',
        "Use 'internal' for calls inside a private network, 'public' for the "
        'open internet.')


@check
def profile_left_at_the_default(audit: Audit) -> Iterator[Finding]:
    if audit.django is None:
        return
    if hasattr(audit.django, 'REMOTE_MODEL_SECURITY_PROFILE'):
        return
    yield Finding(
        NOTE, 'profile.unset',
        "No REMOTE_MODEL_SECURITY_PROFILE is set, so 'public' applies.",
        "'public' refuses plain HTTP and every private address. That is the "
        'safe default, and it rejects ordinary intra-cluster traffic.',
        "Declare the posture on purpose: 'internal' for a pod network or a "
        'VPC.')


@check
def base_url_is_set(audit: Audit) -> Iterator[Finding]:
    if audit.base_url or audit.services:
        # Each REMOTE_SERVICES section carries its own URL, checked on it.
        return
    if audit.answers_only:
        yield Finding(
            NOTE, 'base-url.none',
            'No destination is configured: this service only answers.',
            'It verifies who calls it and names no service to call, so the '
            'outbound checks were skipped.',
            'If it does call another service, add it to REMOTE_SERVICES.')
        return
    yield Finding(
        CRITICAL, 'base-url.missing',
        'REMOTE_MODEL_BASE_URL is empty.',
        'HttpBackend raises ConfigurationError at construction.',
        'Set it globally, or per model through the backend overrides.')


@check
def base_url_is_well_formed(audit: Audit) -> Iterator[Finding]:
    parsed = audit.parsed_url
    if parsed is None:
        return
    if not parsed.scheme or not parsed.hostname:
        yield Finding(
            CRITICAL, 'base-url.malformed',
            f"REMOTE_MODEL_BASE_URL '{audit.base_url}' is not an absolute URL.",
            'Without a scheme and a host there is nothing to validate and '
            'nothing to connect to.',
            'Give the full origin: https://catalog.internal/api/v1')
    elif parsed.scheme not in ('http', 'https', 'grpc', 'grpcs'):
        yield Finding(
            CRITICAL, 'base-url.scheme',
            f"REMOTE_MODEL_BASE_URL uses the '{parsed.scheme}' scheme.",
            'Only http, https, grpc and grpcs reach a transport this library '
            'speaks.')


@check
def base_url_requires_https(audit: Audit) -> Iterator[Finding]:
    parsed = audit.parsed_url
    if parsed is None or parsed.scheme not in ('http', 'grpc') or not audit.requires_https:
        return
    yield Finding(
        CRITICAL, 'base-url.plain-http',
        f"The base URL is plain HTTP and the '{audit.profile_name}' profile "
        f'requires HTTPS.',
        'Every request is refused before it leaves the process.',
        "Use https:// (grpcs://), or the 'internal' profile if a service mesh already "
        'encrypts this hop.')


@check
def base_url_carries_credentials(audit: Audit) -> Iterator[Finding]:
    parsed = audit.parsed_url
    if parsed is None or not (parsed.username or parsed.password):
        return
    yield Finding(
        WARNING, 'base-url.credentials',
        'The base URL carries credentials in its userinfo.',
        'A URL is the most-copied string in a system: it reaches logs, '
        'traces, error messages and exception reports, and none of them '
        'redact it.',
        'Move the credentials to REMOTE_MODEL_AUTH_METHOD and its config.')


@check
def base_url_host_is_blocked(audit: Audit) -> Iterator[Finding]:
    parsed = audit.parsed_url
    if parsed is None or not parsed.hostname:
        return
    if parsed.hostname.lower().rstrip('.') not in BLOCKED_HOSTNAMES:
        return
    yield Finding(
        CRITICAL, 'base-url.metadata-host',
        f"The base URL points at '{parsed.hostname}', a cloud metadata "
        f'service.',
        'Blocked in every profile, including dev: that endpoint hands out '
        'the instance credentials.',
        'This is almost always an SSRF payload that reached configuration.')


@check
def base_url_resolves(audit: Audit) -> Iterator[Finding]:
    """Resolve the destination and classify what comes back. Online only."""
    parsed = audit.parsed_url
    profile = audit.profile
    if not audit.online or parsed is None or not parsed.hostname or not profile:
        return

    literal = parse_ip_literal(parsed.hostname)
    try:
        addresses = resolve_hostname(parsed.hostname, use_cache=False)
    except Exception as e:  # reported as a finding, not raised
        if profile.block_unresolvable:
            yield Finding(
                CRITICAL, 'base-url.unresolvable',
                f"'{parsed.hostname}' does not resolve.",
                f'{e} A destination that cannot be checked cannot be trusted, '
                f"so the '{profile.name}' profile refuses it.",
                'Check DNS from wherever the service actually runs.')
        else:
            yield Finding(
                NOTE, 'base-url.unresolvable',
                f"'{parsed.hostname}' does not resolve.",
                "The 'dev' profile lets it through: a test double or a proxy "
                'usually serves the name.')
        return

    allowed = {'private': profile.allow_private,
               'loopback': profile.allow_loopback}
    for address in addresses:
        kind = classify_address(address)
        if kind is None:
            continue
        if allowed.get(kind):
            yield Finding(
                NOTE, 'base-url.address-class',
                f"'{parsed.hostname}' resolves to {address} ({kind}), which "
                f"the '{profile.name}' profile allows.")
            continue
        yield Finding(
            CRITICAL, 'base-url.address-refused',
            f"'{parsed.hostname}' resolves to {address}, which is {kind}.",
            f"The '{profile.name}' profile refuses it, so every request fails "
            f'with SecurityError.',
            "Use the 'internal' profile if this really is a private network."
            if kind in ('private', 'loopback')
            else 'No profile allows this address class.')

    if literal is not None:
        yield Finding(
            NOTE, 'base-url.ip-literal',
            'The base URL is an IP literal, not a name.',
            'TLS then has to match the address against an IP SAN, which most '
            'certificates do not carry, and the address cannot move without a '
            'configuration change.')


@check
def allowed_hosts_is_open(audit: Audit) -> Iterator[Finding]:
    if not audit.calls_out:
        return
    if audit.value('REMOTE_MODEL_ALLOWED_HOSTS') or audit.profile_name == 'dev':
        return
    yield Finding(
        NOTE, 'allowed-hosts.unset',
        'REMOTE_MODEL_ALLOWED_HOSTS is unset, so any host that passes the '
        'profile is a valid destination.',
        'The profile still blocks address classes, but a URL that reaches '
        'configuration -- or a redirect -- can name any public host.',
        'List the services this one is allowed to call.')


# --- IDENTITY ---------------------------------------------------------------

@check
def auth_method_exists(audit: Audit) -> Iterator[Finding]:
    from .backends.auth import RETIRED_AUTH_METHODS, get_available_auth_methods
    available = get_available_auth_methods()
    # A retired method has its own finding, which says what to use instead.
    if audit.auth_method in available or audit.auth_method in RETIRED_AUTH_METHODS:
        return
    yield Finding(
        CRITICAL, 'auth.unknown-method',
        f"REMOTE_MODEL_AUTH_METHOD is '{audit.auth_method}', which is not a "
        f'registered method.',
        'Building a backend raises AuthError.',
        f"Choose one of: {', '.join(available)}.")


@check
def session_auth_was_removed(audit: Audit) -> Iterator[Finding]:
    # Same identifier as when the method was merely broken, so a saved report
    # or a CI filter keyed on it still points at the same finding.
    if audit.auth_method != 'session':
        return
    yield Finding(
        CRITICAL, 'auth.session-unusable',
        "auth_method 'session' was removed.",
        'Building a backend raises RetiredAuthMethod. The method never worked '
        '-- it asked a Django SessionStore for HTTP headers -- and a browser '
        'session cookie is not a service identity.',
        'Use service_token with an audience, request signing, or a client '
        'certificate.')


@check
def profile_requires_an_identity(audit: Audit) -> Iterator[Finding]:
    if not audit.calls_out:
        return
    profile = audit.profile
    if profile is None or not profile.require_identity:
        return
    if audit.auth_method != 'none' or audit.client_cert:
        return
    if audit.value('REMOTE_MODEL_SIGNING_KEY'):
        return
    yield Finding(
        CRITICAL, 'identity.missing',
        f"The '{profile.name}' profile requires an identity and none is "
        f'configured.',
        'On a private network the transport is trusted to the mesh, so the '
        "caller's identity is the only thing separating a legitimate request "
        'from anything else that reached the pod network. HttpBackend refuses '
        'to build.',
        'Set REMOTE_MODEL_AUTH_METHOD, REMOTE_MODEL_SIGNING_KEY to sign '
        'requests, or REMOTE_MODEL_TLS_CLIENT_CERT for mTLS.')


@check
def requests_carry_no_identity(audit: Audit) -> Iterator[Finding]:
    if not audit.calls_out:
        return
    if audit.profile_name != 'public' or audit.auth_method != 'none':
        return
    if audit.client_cert or audit.value('REMOTE_MODEL_SIGNING_KEY'):
        return
    yield Finding(
        NOTE, 'identity.anonymous',
        'Requests carry no identity at all.',
        'Correct for a genuinely public API; a mistake for anything else.')


@check
def identity_headers_are_trusted(audit: Audit) -> Iterator[Finding]:
    trust = audit.value('REMOTE_MODEL_TRUST_IDENTITY_HEADERS')
    if not trust or isinstance(trust, (str, list, tuple, set, frozenset)):
        # Off, or believed from named callers only, for what they signed.
        return
    user_header = audit.value('REMOTE_MODEL_USER_HEADER', 'X-User-Id')
    yield Finding(
        WARNING, 'identity.trusted-headers',
        'REMOTE_MODEL_TRUST_IDENTITY_HEADERS is on.',
        f'Any client that can reach this service can send `{user_header}: 1` '
        f'and be believed. That is an impersonation primitive. It is only '
        f'safe behind a gateway or mesh guaranteed to strip the header and '
        f're-set it from an authenticated identity.',
        'Name the callers that may set them instead '
        "(`REMOTE_MODEL_TRUST_IDENTITY_HEADERS = ['gateway']`), or turn it "
        'off unless something in front always overwrites these headers.')


# --- TLS --------------------------------------------------------------------

@check
def tls_verification_is_off(audit: Audit) -> Iterator[Finding]:
    if audit.value('REMOTE_MODEL_TLS_VERIFY', True):
        return
    if audit.profile_name == 'dev':
        yield Finding(
            WARNING, 'tls.verify-off-dev',
            "TLS verification is off under the 'dev' profile.",
            'Allowed here, and only here. It must not follow this settings '
            'file into another environment.')
        return
    yield Finding(
        CRITICAL, 'tls.verify-off',
        'REMOTE_MODEL_TLS_VERIFY is False.',
        'An unverified TLS connection is encrypted to whoever answered, which '
        'is exactly no guarantee: any host on the path can terminate it, read '
        'every request and rewrite every response. TLSConfig refuses this '
        "outside 'dev', so no backend will build.",
        'Point REMOTE_MODEL_TLS_CA_BUNDLE at the CA that signed the peer, '
        'instead of switching verification off.')


@check
def tls_paths_exist(audit: Audit) -> Iterator[Finding]:
    for name, path, allow_directory in (
        ('REMOTE_MODEL_TLS_CLIENT_CERT', audit.client_cert, False),
        ('REMOTE_MODEL_TLS_CLIENT_KEY',
         audit.value('REMOTE_MODEL_TLS_CLIENT_KEY'), False),
        ('REMOTE_MODEL_TLS_CA_BUNDLE',
         audit.value('REMOTE_MODEL_TLS_CA_BUNDLE'), True),
    ):
        if not path:
            continue
        exists = os.path.exists(path) if allow_directory else os.path.isfile(path)
        if not exists:
            yield Finding(
                CRITICAL, 'tls.missing-file',
                f"{name} points at '{path}', which does not exist.",
                'TLSConfig checks paths at construction, so every backend '
                'raises ConfigurationError.',
                'Check the mount path: a projected secret appears after the '
                'container starts.')
        elif not os.access(path, os.R_OK):
            yield Finding(
                CRITICAL, 'tls.unreadable',
                f"{name} points at '{path}', which this process cannot read.",
                'Usually a file mode, or a mount that dropped the uid.')


@check
def tls_key_without_a_certificate(audit: Audit) -> Iterator[Finding]:
    if not audit.value('REMOTE_MODEL_TLS_CLIENT_KEY') or audit.client_cert:
        return
    yield Finding(
        CRITICAL, 'tls.key-without-cert',
        'A private key is configured with no client certificate.',
        'A key on its own presents no identity; TLSConfig refuses it.',
        'Set REMOTE_MODEL_TLS_CLIENT_CERT as well.')


@check
def client_certificate_carries_its_key(audit: Audit) -> Iterator[Finding]:
    """A cert with no key, and no key path, fails deep inside OpenSSL.

    The error is ``[SSL] PEM lib``, which says nothing about the cause. Worth
    one read of a file that is already on disk.
    """
    cert = audit.client_cert
    if not cert or audit.value('REMOTE_MODEL_TLS_CLIENT_KEY'):
        return
    if not os.path.isfile(cert):
        return
    content = audit.read_text(cert)
    if content is None:
        return
    if 'BEGIN CERTIFICATE' not in content:
        yield Finding(
            CRITICAL, 'tls.cert-not-pem',
            f"'{cert}' does not contain a PEM certificate.",
            'requests wants PEM. A DER file, or a symlink to something that '
            'is no longer there, fails at handshake time.')
    elif 'PRIVATE KEY' not in content:
        yield Finding(
            CRITICAL, 'tls.cert-without-key',
            f"'{cert}' holds a certificate but no private key, and no "
            f'REMOTE_MODEL_TLS_CLIENT_KEY is set.',
            'The handshake fails with an OpenSSL PEM error that names nothing '
            'useful.',
            'Point REMOTE_MODEL_TLS_CLIENT_KEY at the key file.')


@check
def spiffe_without_a_client_certificate(audit: Audit) -> Iterator[Finding]:
    if not audit.spiffe_required or audit.client_cert:
        return
    yield Finding(
        WARNING, 'spiffe.one-way',
        'A SPIFFE identity is required of the peer, but this side presents no '
        'certificate.',
        'Identity is one-way: this process checks who it is talking to, and '
        'the peer cannot check back. Workload identity is normally mutual.',
        'Set REMOTE_MODEL_TLS_CLIENT_CERT to the SVID the platform writes.')


@check
def spiffe_needs_verification(audit: Audit) -> Iterator[Finding]:
    if not audit.spiffe_required or audit.value('REMOTE_MODEL_TLS_VERIFY', True):
        return
    yield Finding(
        CRITICAL, 'spiffe.unverified',
        'A SPIFFE identity is required while TLS verification is off.',
        'The identity is read out of the peer certificate. An unverified '
        'chain proves nothing about that certificate, so the check is '
        'theatre: anyone can present a self-signed cert with any SPIFFE ID in '
        'it. TLSConfig refuses the combination.',
        'Turn verification back on, with the trust domain CA as the bundle.')


@check
def spiffe_ids_are_well_formed(audit: Audit) -> Iterator[Finding]:
    from .tls import parse_spiffe_id
    for value in audit.value('REMOTE_MODEL_SPIFFE_ALLOWED_IDS') or ():
        if parse_spiffe_id(value) is None:
            yield Finding(
                CRITICAL, 'spiffe.malformed-id',
                f"'{value}' is not a SPIFFE ID.",
                'SpiffeVerifier compares exact strings, so an ID that cannot '
                'be parsed never matches and every connection is refused.',
                'The shape is spiffe://<trust domain>/<path>.')


# --- SERVICE TOKENS ---------------------------------------------------------

@check
def token_source_is_unambiguous(audit: Audit) -> Iterator[Finding]:
    if not (audit.value('REMOTE_MODEL_TOKEN_FILE')
            and audit.value('REMOTE_MODEL_TOKEN_SOURCE')):
        return
    yield Finding(
        CRITICAL, 'token.two-sources',
        'Both REMOTE_MODEL_TOKEN_FILE and REMOTE_MODEL_TOKEN_SOURCE are set.',
        'build_source() refuses rather than guessing which one wins.',
        'Keep one.')


@check
def token_source_imports(audit: Audit) -> Iterator[Finding]:
    path = audit.value('REMOTE_MODEL_TOKEN_SOURCE')
    if not path or not isinstance(path, str):
        return
    error = _import_error(path)
    if error:
        yield Finding(
            CRITICAL, 'token.source-unimportable',
            f"REMOTE_MODEL_TOKEN_SOURCE '{path}' cannot be imported.",
            error, 'Check the dotted path.')


@check
def token_file_is_present(audit: Audit) -> Iterator[Finding]:
    path = audit.value('REMOTE_MODEL_TOKEN_FILE')
    if not path:
        return
    if not os.path.isfile(path):
        yield Finding(
            CRITICAL, 'token.file-missing',
            f"REMOTE_MODEL_TOKEN_FILE '{path}' does not exist.",
            'FileTokenSource reads it on every fetch, so the first request '
            'raises.',
            'A projected Kubernetes service account token appears under '
            '/var/run/secrets/ once the pod starts.')
    elif not os.access(path, os.R_OK):
        yield Finding(
            CRITICAL, 'token.file-unreadable',
            f"REMOTE_MODEL_TOKEN_FILE '{path}' cannot be read by this "
            f'process.')


@check
def token_on_disk_is_usable(audit: Audit) -> Iterator[Finding]:
    """Read the claims of the token that is actually there.

    Only the claims, never the token. An expired token in the file is the
    commonest cause of a service that authenticated yesterday and does not
    today, and it is visible from here without sending a single request.
    """
    import time

    from .tokens import ServiceToken

    path = audit.value('REMOTE_MODEL_TOKEN_FILE')
    if not path or not os.path.isfile(path):
        return
    raw = audit.read_text(path)
    if raw is None:
        return
    raw = raw.strip()
    if not raw:
        yield Finding(
            CRITICAL, 'token.file-empty',
            f"REMOTE_MODEL_TOKEN_FILE '{path}' is empty.")
        return

    token = ServiceToken.parse(raw)
    now = time.time()
    if token.expires_at is None:
        yield Finding(
            NOTE, 'token.no-expiry',
            'The token on disk declares no expiry.',
            'Either it is opaque rather than a JWT, or it never expires. '
            'Without an `exp`, TokenManager cannot refresh ahead of time: it '
            'only replaces the token after the callee has rejected it.')
    elif token.expired(now):
        yield Finding(
            CRITICAL, 'token.expired',
            f'The token on disk expired {_duration(now - token.expires_at)} '
            f'ago.',
            'Every request using it is rejected by the callee.',
            'Whatever writes this file has stopped. Check the projected '
            'volume or the sidecar.')
    elif token.expires_within(
            _number(audit.value('REMOTE_MODEL_TOKEN_LEEWAY', 30.0), 30.0), now):
        yield Finding(
            NOTE, 'token.expiring',
            'The token on disk is inside its refresh window.',
            'Normal: TokenManager replaces it on the next call.')

    audience = audit.value('REMOTE_MODEL_TOKEN_AUDIENCE')
    if audience and token.audience and not token.for_audience(audience):
        yield Finding(
            CRITICAL, 'token.audience-mismatch',
            f'The token on disk is minted for {list(token.audience)}, but '
            f"REMOTE_MODEL_TOKEN_AUDIENCE is '{audience}'.",
            'TokenManager refuses to send it, so every request raises '
            'SecurityError before reaching the network.',
            'One of the two is wrong -- usually the audience was copied from '
            'another service.')


@check
def token_has_an_audience(audit: Audit) -> Iterator[Finding]:
    if not audit.token_configured:
        return
    if audit.value('REMOTE_MODEL_TOKEN_AUDIENCE'):
        return
    yield Finding(
        WARNING, 'token.no-audience',
        'A service token is configured with no expected audience.',
        'The audience check is what stops a confused deputy: a token minted '
        'for the catalog service, attached to a call to billing, hands '
        'billing a working credential it can replay against catalog. Nothing '
        'looks wrong at either end. With no REMOTE_MODEL_TOKEN_AUDIENCE that '
        'check never runs.',
        "Set it to the callee's identifier, exactly as the issuer writes it "
        'into `aud`.')


@check
def audience_without_a_token(audit: Audit) -> Iterator[Finding]:
    if audit.token_configured or not audit.value('REMOTE_MODEL_TOKEN_AUDIENCE'):
        return
    yield Finding(
        NOTE, 'token.audience-unused',
        'REMOTE_MODEL_TOKEN_AUDIENCE is set but no token source is.',
        'Nothing reads it.')


@check
def service_token_auth_has_a_source(audit: Audit) -> Iterator[Finding]:
    if audit.auth_method != 'service_token' or audit.token_configured:
        return
    yield Finding(
        CRITICAL, 'token.auth-without-source',
        "REMOTE_MODEL_AUTH_METHOD is 'service_token' but neither "
        'REMOTE_MODEL_TOKEN_FILE nor REMOTE_MODEL_TOKEN_SOURCE is set.',
        'There is nowhere to fetch a token from.')


@check
def token_leeway_is_sane(audit: Audit) -> Iterator[Finding]:
    if not audit.token_configured:
        return
    raw = audit.value('REMOTE_MODEL_TOKEN_LEEWAY', 30.0)
    leeway = _number(raw, None)
    if leeway is None:
        yield Finding(
            CRITICAL, 'token.leeway-invalid',
            f'REMOTE_MODEL_TOKEN_LEEWAY is {raw!r}, which is not a number.')
    elif leeway <= 0:
        yield Finding(
            WARNING, 'token.leeway-zero',
            f'REMOTE_MODEL_TOKEN_LEEWAY is {leeway:g}.',
            'The token is only replaced once it has already expired, so every '
            'rotation opens a window of failures -- widened by any clock '
            'disagreement with the issuer.',
            'Thirty seconds is the default for a reason.')
    elif leeway > 3600:
        yield Finding(
            WARNING, 'token.leeway-huge',
            f'REMOTE_MODEL_TOKEN_LEEWAY is {_duration(leeway)}.',
            'A leeway longer than the token lives means it counts as expiring '
            'the moment it is issued, and every call tries to refresh.')


# --- REQUEST SIGNING --------------------------------------------------------

@check
def signing_key_id_without_a_key(audit: Audit) -> Iterator[Finding]:
    if audit.value('REMOTE_MODEL_SIGNING_KEY'):
        return
    if not audit.value('REMOTE_MODEL_SIGNING_KEY_ID'):
        return
    yield Finding(
        WARNING, 'signing.key-id-without-key',
        'REMOTE_MODEL_SIGNING_KEY_ID is set but REMOTE_MODEL_SIGNING_KEY is '
        'not.',
        'No signer is built and nothing is signed. The setting that is there '
        'suggests otherwise, which is how this stays unnoticed.',
        'Set the key, or remove the id.')


@check
def signing_key_is_strong(audit: Audit) -> Iterator[Finding]:
    secret = audit.local_secret(audit.value('REMOTE_MODEL_SIGNING_KEY'))
    if not secret:
        return
    if secret.strip().lower() in PLACEHOLDER_SECRETS:
        yield Finding(
            CRITICAL, 'signing.placeholder-key',
            'REMOTE_MODEL_SIGNING_KEY is a placeholder value.',
            'It was never replaced. Anyone can guess it, and a signature '
            'anyone can produce authorises anyone.')
    elif len(secret) < MIN_SECRET_LENGTH:
        yield Finding(
            WARNING, 'signing.short-key',
            f'REMOTE_MODEL_SIGNING_KEY is {len(secret)} characters.',
            f'HMAC-SHA256 is only as strong as its key. Below '
            f'{MIN_SECRET_LENGTH} characters the key becomes the weakest part '
            f'of an otherwise sound construction.',
            'Generate one: python -c "import secrets; '
            'print(secrets.token_urlsafe(32))"')


@check
def signing_without_a_key_id(audit: Audit) -> Iterator[Finding]:
    if not audit.value('REMOTE_MODEL_SIGNING_KEY'):
        return
    if audit.value('REMOTE_MODEL_SIGNING_KEY_ID'):
        return
    yield Finding(
        NOTE, 'signing.no-key-id',
        'Requests are signed without a key id.',
        'The callee then has to be configured with a single bare secret, so '
        'it cannot tell its callers apart and cannot rotate one key without '
        'stopping everyone at once.',
        "Set REMOTE_MODEL_SIGNING_KEY_ID to this service's name.")


@check
def verification_keys_without_the_middleware(audit: Audit) -> Iterator[Finding]:
    if not audit.value('REMOTE_MODEL_SIGNING_KEYS'):
        return
    if audit.django is None or audit.has_middleware(SIGNATURE_MIDDLEWARE):
        return
    yield Finding(
        CRITICAL, 'signing.middleware-missing',
        'REMOTE_MODEL_SIGNING_KEYS is configured but RemoteSignatureMiddleware '
        'is not installed.',
        'Nothing verifies anything. Unsigned requests are served exactly as '
        'before, and the keys sitting in settings make it look as though they '
        'are not.',
        f"Add '{SIGNATURE_MIDDLEWARE}' near the top of MIDDLEWARE.")


@check
def the_middleware_without_verification_keys(audit: Audit) -> Iterator[Finding]:
    if audit.django is None or not audit.has_middleware(SIGNATURE_MIDDLEWARE):
        return
    if audit.value('REMOTE_MODEL_SIGNING_KEYS'):
        return
    yield Finding(
        CRITICAL, 'signing.keys-missing',
        'RemoteSignatureMiddleware is installed with no '
        'REMOTE_MODEL_SIGNING_KEYS.',
        'It raises ConfigurationError at startup rather than serving '
        'unverified traffic, so the process will not boot.',
        'Configure the keys, or remove the middleware.')


@check
def the_middleware_is_high_in_the_stack(audit: Audit) -> Iterator[Finding]:
    """It reads ``request.body``; whatever consumed the stream first wins.

    Django's own middleware does not touch the body, so the concrete
    statement worth making is about *third-party* middleware above it.
    """
    if audit.django is None or not audit.has_middleware(SIGNATURE_MIDDLEWARE):
        return
    stack = audit.middleware
    above = [entry for entry in stack[:stack.index(SIGNATURE_MIDDLEWARE)]
             if not entry.startswith(('django.', 'remote_framework.'))]
    if not above:
        return
    yield Finding(
        WARNING, 'signing.middleware-position',
        f'RemoteSignatureMiddleware sits below {len(above)} third-party '
        f'middleware.',
        f'It verifies `request.body`. Anything above it that reads or '
        f'rewrites the stream leaves a different body to verify, or none at '
        f'all. Above it: {", ".join(above)}.',
        'Move it to the top of MIDDLEWARE.')


@check
def signature_max_age(audit: Audit) -> Iterator[Finding]:
    if not (audit.value('REMOTE_MODEL_SIGNING_KEYS')
            or audit.value('REMOTE_MODEL_SIGNING_KEY')):
        return
    raw = audit.value('REMOTE_MODEL_SIGNATURE_MAX_AGE', 300.0)
    max_age = _number(raw, None)
    if max_age is None or not math.isfinite(max_age):
        yield Finding(
            CRITICAL, 'signing.max-age-invalid',
            f'REMOTE_MODEL_SIGNATURE_MAX_AGE is {raw!r}, not a number of seconds.')
    elif max_age > 900:
        yield Finding(
            WARNING, 'signing.max-age-long',
            f'A captured signature stays replayable for {_duration(max_age)}.',
            'The nonce store is the only thing refusing a replay inside that '
            'window, and it has to hold every nonce seen for the whole of it. '
            'A longer window is a bigger store and a longer exposure.')
    elif max_age < 30:
        yield Finding(
            WARNING, 'signing.max-age-short',
            f'REMOTE_MODEL_SIGNATURE_MAX_AGE is {_duration(max_age)}.',
            'Clocks on two machines routinely differ by more than that. '
            'Legitimate requests get refused, and the failure looks exactly '
            'like a wrong key.')


@check
def nonce_store_is_per_process(audit: Audit) -> Iterator[Finding]:
    if audit.django is None or not audit.has_middleware(SIGNATURE_MIDDLEWARE):
        return
    if audit.value('REMOTE_MODEL_SIGNATURE_NONCE_STORE'):
        return
    yield Finding(
        WARNING, 'signing.nonce-store-local',
        'Replay protection uses the default in-process nonce store.',
        'Behind more than one worker, a replayed request that lands on a '
        'different process has never been seen there, and is accepted. The '
        'protection only holds for a single-process deployment.',
        "Set REMOTE_MODEL_SIGNATURE_NONCE_STORE to "
        "'remote_framework.redis.RedisNonceStore' with REMOTE_MODEL_REDIS_URL "
        "(pip install 'remote-framework[redis]'), or to "
        "'remote_framework.signing.DjangoCacheNonceStore' over a shared cache "
        '-- LocMemCache is per-process too.')


@check
def nonce_store_is_per_process_without_django(audit: Audit) -> Iterator[Finding]:
    """A note, where Django's is a warning: a service of one process is right as it is,
    and nothing outside Django says how many there are."""
    if audit.django is not None or not audit.value('REMOTE_MODEL_SIGNING_KEYS') \
            or audit.value('REMOTE_MODEL_SIGNATURE_NONCE_STORE'):
        return
    yield Finding(
        NOTE, 'signing.nonce-store-local',
        'Each process remembers the signed requests it saw, and no other.',
        'Behind several workers or replicas, a request replayed to another process '
        'has never been seen there, and is accepted.',
        "With more than one, set REMOTE_MODEL_SIGNATURE_NONCE_STORE to "
        "'remote_framework.redis.RedisNonceStore' with REMOTE_MODEL_REDIS_URL "
        "(pip install 'remote-framework[redis]').")


@check
def nonce_store_imports(audit: Audit) -> Iterator[Finding]:
    path = audit.value('REMOTE_MODEL_SIGNATURE_NONCE_STORE')
    if not path or not isinstance(path, str):
        return
    error = _import_error(path)
    if error:
        yield Finding(
            CRITICAL, 'signing.nonce-store-unimportable',
            f"REMOTE_MODEL_SIGNATURE_NONCE_STORE '{path}' cannot be imported.",
            error + ' The middleware refuses to start rather than fall back '
            'to weaker protection than was configured.')


@check
def idempotency_store_imports(audit: Audit) -> Iterator[Finding]:
    path = audit.value('REMOTE_MODEL_IDEMPOTENCY_STORE')
    if not path or not isinstance(path, str):
        return
    error = _import_error(path)
    if error:
        yield Finding(
            CRITICAL, 'idempotency.store-unimportable',
            f"REMOTE_MODEL_IDEMPOTENCY_STORE '{path}' cannot be imported.",
            error + ' Every door built with idempotency=True refuses to start '
            'rather than keep answers per process, which would run a retried '
            'write twice behind several workers.')


@check
def idempotency_fingerprint_is_keyed(audit: Audit) -> Iterator[Finding]:
    if not audit.value('REMOTE_MODEL_IDEMPOTENCY_STORE'):
        return
    secret = audit.local_secret(audit.value('REMOTE_MODEL_IDEMPOTENCY_SECRET'))
    if audit.value('REMOTE_MODEL_IDEMPOTENCY_SECRET') and not secret:
        return   # a reference not read offline: nothing to judge
    if not secret:
        yield Finding(
            NOTE, 'idempotency.unkeyed',
            'Answers are kept in a shared store, and REMOTE_MODEL_IDEMPOTENCY_SECRET '
            'is not set.',
            'What ties each Idempotency-Key to its body is a plain SHA-256 of the '
            'body, which anyone who reads the store can test guesses against. A '
            'request that carries a write-only field, such as a password, is '
            'therefore not remembered at all, and its repeat runs again.',
            'Set REMOTE_MODEL_IDEMPOTENCY_SECRET, the same on every worker, e.g. '
            'EnvSecret("IDEMPOTENCY_SECRET"): python -c "import secrets; '
            'print(secrets.token_urlsafe(32))"')
    elif secret.strip().lower() in PLACEHOLDER_SECRETS \
            or len(secret) < MIN_SECRET_LENGTH:
        yield Finding(
            WARNING, 'idempotency.weak-secret',
            'REMOTE_MODEL_IDEMPOTENCY_SECRET is a placeholder or shorter than '
            f'{MIN_SECRET_LENGTH} characters.',
            'It keys the fingerprints kept beside every answer: a guessable key '
            'leaves them as open to a dictionary attack as no key at all.',
            'Generate one: python -c "import secrets; '
            'print(secrets.token_urlsafe(32))"')


@check
def rate_limits_can_be_kept(audit: Audit) -> Iterator[Finding]:
    from .limits import read_limits
    limits, path = (audit.value('REMOTE_MODEL_RATE_LIMITS'),
                    audit.value('REMOTE_MODEL_RATE_LIMIT_STORE'))
    if not limits:
        return
    try:
        read_limits(limits)
    except ConfigurationError as error:
        yield Finding(
            CRITICAL, 'limits.unreadable',
            f'REMOTE_MODEL_RATE_LIMITS cannot be read: {error}',
            'Every door refuses to start with it, rather than serve without limits.',
            'Write each limit as a number of requests and a period: "100/s", "5000/h".')
    if not path:
        yield Finding(
            NOTE, 'limits.store-local',
            'Requests are limited by caller, and each process counts its own.',
            'Behind several workers or replicas a caller gets its limit in each of them.',
            "Set REMOTE_MODEL_RATE_LIMIT_STORE to "
            "'remote_framework.redis.RedisRateLimitStore' with REMOTE_MODEL_REDIS_URL, or "
            'divide the limit by the number of workers.')
    elif isinstance(path, str) and (problem := _import_error(path)):
        yield Finding(
            CRITICAL, 'limits.store-unimportable',
            f"REMOTE_MODEL_RATE_LIMIT_STORE '{path}' cannot be imported.",
            problem + ' Every door with limits refuses to start.')


#: The stores that need REMOTE_MODEL_REDIS_URL and the redis package.
REDIS_STORES = ('remote_framework.redis.RedisNonceStore',
                'remote_framework.redis.RedisIdempotencyStore',
                'remote_framework.redis.RedisRateLimitStore')


def _redis_stores(audit: Audit) -> list[str]:
    return [name for name in ('REMOTE_MODEL_SIGNATURE_NONCE_STORE',
                              'REMOTE_MODEL_IDEMPOTENCY_STORE',
                              'REMOTE_MODEL_RATE_LIMIT_STORE')
            if audit.value(name) in REDIS_STORES]


@check
def redis_stores_are_usable(audit: Audit) -> Iterator[Finding]:
    using = _redis_stores(audit)
    if not using:
        return
    named = ' and '.join(using)
    if not audit.value('REMOTE_MODEL_REDIS_URL'):
        yield Finding(
            CRITICAL, 'redis.no-url',
            f'{named} {_plural(len(using), "names a Redis store", "name Redis stores")}, '
            f'but REMOTE_MODEL_REDIS_URL is not set.',
            'The store cannot be built, so what uses it refuses to start.',
            'Set REMOTE_MODEL_REDIS_URL, e.g. EnvSecret("REDIS_URL"), to a '
            'redis:// or rediss:// URL.')
    try:
        importlib.import_module('redis')
    except ImportError:
        yield Finding(
            CRITICAL, 'redis.not-installed',
            f'{named} {_plural(len(using), "names a Redis store", "name Redis stores")}, '
            f'but the redis package is not installed.',
            'The store cannot be built, so what uses it refuses to start.',
            "pip install 'remote-framework[redis]'")


@check
def redis_traffic_is_encrypted(audit: Audit) -> Iterator[Finding]:
    if not _redis_stores(audit) or audit.profile_name == 'dev':
        return
    url = audit.value('REMOTE_MODEL_REDIS_URL')
    if not isinstance(url, str) or is_ref(url):
        return          # behind a reference: not read just to look at the scheme
    host = urlparse(url).hostname or ''
    if url.startswith('redis://') and host not in ('localhost', '127.0.0.1', '::1'):
        yield Finding(
            WARNING, 'redis.plaintext',
            f'REMOTE_MODEL_REDIS_URL reaches {host} without TLS.',
            'Its password and every nonce and kept answer cross the network in '
            'clear. Whoever can rewrite that traffic can mark a fresh nonce as '
            'seen, or answer a write with something it never returned.',
            'Use rediss:// if the Redis offers TLS.')


@check
def every_path_requires_a_signature(audit: Audit) -> Iterator[Finding]:
    if audit.django is None or not audit.has_middleware(SIGNATURE_MIDDLEWARE):
        return
    if audit.value('REMOTE_MODEL_SIGNATURE_REQUIRED_PREFIXES'):
        return
    yield Finding(
        NOTE, 'signing.every-path',
        'Every path requires a signature.',
        'Health checks, static files and anything a load balancer asks for '
        'answer 401, because none of them can sign.',
        'Set REMOTE_MODEL_SIGNATURE_REQUIRED_PREFIXES to the service-to-'
        "service routes, e.g. ['/api/internal/'].")


# --- SECRETS ----------------------------------------------------------------

def _plural(count: int, one: str, many: str) -> str:
    return one if count == 1 else many


@check
def secrets_written_into_settings(audit: Audit) -> Iterator[Finding]:
    if audit.profile_name == 'dev':
        return
    literal = []
    for label, value in audit.secret_settings():
        if is_ref(value):
            continue
        origin = audit.origin(label.partition('[')[0])
        # The environment is where a secret is meant to come from: a value
        # read from it is EnvSecret's case, not one written into a file.
        if origin == 'environment':
            continue
        named = origin not in (None, DJANGO_LABEL, 'configure()')
        literal.append(f'{label} (in {origin})' if named else label)
    if not literal:
        return
    yield Finding(
        WARNING, 'secret.literal',
        f"{len(literal)} {_plural(len(literal), 'secret is', 'secrets are')} "
        f"written into settings: {', '.join(literal)}.",
        'A secret in a settings file is in the repository, in every image '
        'built from it, and in the memory of everyone who ever read it -- '
        'with no expiry and no record of who looked.',
        'Point the setting at where the secret lives: EnvSecret, FileSecret, '
        'VaultSecret or AWSSecret, from remote_framework.secret. In a TOML '
        'file, write { env = "VARIABLE" } or { file = "/path" }.')


@check
def referenced_secrets_can_be_read(audit: Audit) -> Iterator[Finding]:
    """Read what is local; say what was not read, and why.

    A reference that cannot be read stops whatever needs it from being built,
    so in *this* environment the process would not start. Run where the
    service runs, that is the finding. Run in CI, ``--no-read-secrets`` is
    the honest answer.
    """
    if not audit.read_secrets:
        return
    remote = []
    for label, value in audit.secret_settings():
        if not is_ref(value):
            continue
        if isinstance(value, (VaultSecret, AWSSecret)) and not audit.online:
            remote.append(label)
            continue
        try:
            value.resolve()
        except ConfigurationError as e:
            yield Finding(
                CRITICAL, 'secret.unreadable',
                f'{label} cannot be read.',
                f'{e} Whatever needs it refuses to build, so the process does '
                f'not start in this environment.',
                'If this is CI rather than where the service runs, pass '
                '--no-read-secrets.')
    if remote:
        yield Finding(
            NOTE, 'secret.remote-unchecked',
            f"{len(remote)} {_plural(len(remote), 'secret lives', 'secrets live')} "
            f"in Vault or AWS and {_plural(len(remote), 'was', 'were')} not "
            f"read: {', '.join(remote)}.",
            'Offline, the doctor does not call a secret store.',
            'Run with --online to read them.')


@check
def vault_references_have_somewhere_to_go(audit: Audit) -> Iterator[Finding]:
    """Address and token are checked locally; nothing is sent to Vault."""
    if not audit.read_secrets:
        return
    for label, value in audit.secret_settings():
        if not isinstance(value, VaultSecret):
            continue
        if not (value.address or os.environ.get('VAULT_ADDR')):
            yield Finding(
                CRITICAL, 'secret.vault-no-address',
                f'{label} is in Vault, but there is no Vault address.',
                'The first read fails, so whatever needs it does not build.',
                'Pass address= to the reference, or set VAULT_ADDR.')
        if value.token is None and not os.environ.get('VAULT_TOKEN'):
            yield Finding(
                CRITICAL, 'secret.vault-no-token',
                f'{label} is in Vault, but there is no token to read it with.',
                'The first read fails, so whatever needs it does not build.',
                'Pass token= -- a FileSecret pointing at an agent sink works '
                '-- or set VAULT_TOKEN.')


@check
def aws_references_have_boto3(audit: Audit) -> Iterator[Finding]:
    # A fact about the install, not the environment: checked even in CI.
    labels = [label for label, value in audit.secret_settings()
              if isinstance(value, AWSSecret) and value._client is None]
    if not labels:
        return
    try:
        importlib.import_module('boto3')
    except ImportError:
        yield Finding(
            CRITICAL, 'secret.aws-missing',
            f"{', '.join(labels)} {_plural(len(labels), 'is', 'are')} in AWS "
            f'Secrets Manager, and boto3 is not installed.',
            'The first read raises, so nothing that needs these secrets '
            'builds.',
            'pip install remote-framework[aws]')


# --- DEADLINES, RETRIES, BREAKER --------------------------------------------

@check
def deadline_without_the_middleware(audit: Audit) -> Iterator[Finding]:
    if audit.value('REMOTE_MODEL_DEADLINE') is None:
        return
    if audit.django is None or audit.has_middleware(DEADLINE_MIDDLEWARE):
        return
    yield Finding(
        WARNING, 'deadline.middleware-missing',
        'REMOTE_MODEL_DEADLINE is set but RemoteDeadlineMiddleware is not '
        'installed.',
        'Only that middleware installs the budget, so inbound requests run '
        'without one and the setting does nothing.',
        f"Add '{DEADLINE_MIDDLEWARE}' to MIDDLEWARE.")


@check
def context_propagation_without_the_middleware(audit: Audit) -> Iterator[Finding]:
    if not audit.value('REMOTE_MODEL_PROPAGATE_CONTEXT', True):
        return
    if audit.django is None or audit.has_middleware(CONTEXT_MIDDLEWARE):
        return
    yield Finding(
        NOTE, 'context.middleware-missing',
        'Context propagation is on but RemoteContextMiddleware is not '
        'installed.',
        'Outbound calls still carry whatever a caller sets by hand; nothing '
        'is picked up from inbound requests automatically.')


@check
def worst_case_latency(audit: Audit) -> Iterator[Finding]:
    """The number nobody computes until an incident makes them.

    Retries multiply the timeout, and without a deadline nothing caps the
    product. A worker blocked for two minutes on one call is how a slow
    dependency becomes an outage in a service that is itself healthy.
    """
    if not audit.calls_out:
        return
    timeout = _number(audit.value('REMOTE_MODEL_TIMEOUT', 30), None)
    retries = _number(audit.value('REMOTE_MODEL_MAX_RETRIES', 3), None)
    backoff = _number(audit.value('REMOTE_MODEL_RETRY_BACKOFF', 0.5), None)
    ceiling = _number(audit.value('REMOTE_MODEL_RETRY_BACKOFF_MAX', 30.0), None)
    if timeout is None or retries is None or backoff is None or ceiling is None:
        yield Finding(
            CRITICAL, 'resilience.not-numbers',
            'One of the timeout or retry settings is not a number.',
            'REMOTE_MODEL_TIMEOUT, _MAX_RETRIES, _RETRY_BACKOFF and '
            '_RETRY_BACKOFF_MAX all have to be numeric.')
        return

    retries = max(int(retries), 0)
    attempts = retries + 1
    # Full jitter draws from [0, base * 2**n], so the worst case is the top of
    # that range, capped by the ceiling.
    waiting = sum(min(backoff * (2 ** n), ceiling) for n in range(retries))
    worst = attempts * timeout + waiting
    deadline = _number(audit.value('REMOTE_MODEL_DEADLINE'), None)

    if deadline is None:
        yield Finding(
            WARNING if worst > 60 else NOTE, 'resilience.worst-case',
            f'One operation can take up to {_duration(worst)} '
            f'({attempts} attempts of {_duration(timeout)}, plus backoff).',
            'No REMOTE_MODEL_DEADLINE caps it, so a worker stays blocked for '
            'the whole of it.',
            'Set a deadline: it clamps every socket timeout and cuts retries '
            'short once the budget is gone.')
    elif worst > deadline:
        yield Finding(
            NOTE, 'resilience.retries-clipped',
            f'The retry budget ({_duration(worst)}) is larger than the '
            f'deadline ({_duration(deadline)}).',
            'The deadline wins, which is the right way round -- but the later '
            'attempts configured here will rarely run.')


@check
def backoff_ceiling_below_its_base(audit: Audit) -> Iterator[Finding]:
    backoff = _number(audit.value('REMOTE_MODEL_RETRY_BACKOFF', 0.5), None)
    ceiling = _number(audit.value('REMOTE_MODEL_RETRY_BACKOFF_MAX', 30.0), None)
    if backoff is None or ceiling is None or ceiling >= backoff:
        return
    yield Finding(
        WARNING, 'resilience.backoff-inverted',
        f'REMOTE_MODEL_RETRY_BACKOFF_MAX ({ceiling:g}) is below '
        f'REMOTE_MODEL_RETRY_BACKOFF ({backoff:g}).',
        'The ceiling applies from the first retry, so the delay is a constant '
        'and the exponential growth never happens.')


@check
def retries_without_a_breaker(audit: Audit) -> Iterator[Finding]:
    if audit.value('REMOTE_MODEL_CIRCUIT_BREAKER', True):
        return
    retries = audit.value('REMOTE_MODEL_MAX_RETRIES', 3)
    if not retries:
        yield Finding(
            NOTE, 'resilience.no-breaker',
            'The circuit breaker is off.',
            'Every request to a service that is down pays the full timeout.')
        return
    yield Finding(
        WARNING, 'resilience.retries-without-breaker',
        f'Retries are on ({retries}) and the circuit breaker is off.',
        'While a dependency is down, every request pays the full timeout once '
        'per attempt, and the retries add load to a service that is already '
        'failing.')


# --- TRANSPORT --------------------------------------------------------------

@check
def address_pinning_is_off(audit: Audit) -> Iterator[Finding]:
    if audit.value('REMOTE_MODEL_PIN_ADDRESS', True):
        return
    yield Finding(
        WARNING, 'transport.pinning-off',
        'REMOTE_MODEL_PIN_ADDRESS is off.',
        'The destination is then resolved twice: once by the validator, again '
        'by the socket layer. A DNS answer that changes between the two -- '
        'which whoever controls the name can arrange -- means the address '
        'that was checked is not the address that is reached.',
        'Leave it on unless a custom transport adapter has to own the '
        'connection.')


@check
def a_proxy_is_configured(audit: Audit) -> Iterator[Finding]:
    if not audit.calls_out:
        return
    proxies = sorted(name for name in ('HTTPS_PROXY', 'https_proxy',
                                       'HTTP_PROXY', 'http_proxy')
                     if os.environ.get(name))
    if not proxies:
        return
    profile = audit.profile
    explicit = audit.value('REMOTE_MODEL_TRUST_ENV_PROXIES')
    trusted = (explicit if explicit is not None
               else (profile.trust_env_proxies if profile else True))
    if not trusted:
        yield Finding(
            NOTE, 'transport.proxy',
            f"A proxy is set in the environment ({', '.join(proxies)}), and "
            f"is ignored.",
            f"Security profile '{audit.profile_name}' does not send traffic "
            f"through proxies, so every request is still dialled at the "
            f"address that was checked.",
            'Nothing to do, unless these calls genuinely have to go through '
            'the proxy: then set REMOTE_MODEL_TRUST_ENV_PROXIES = True and '
            'accept that the proxy decides where they land.')
        return
    if explicit and profile is not None and not profile.trust_env_proxies:
        yield Finding(
            WARNING, 'transport.proxy',
            f"REMOTE_MODEL_TRUST_ENV_PROXIES sends traffic through the "
            f"environment's proxy ({', '.join(proxies)}) under profile "
            f"'{audit.profile_name}', which would otherwise ignore it.",
            'The proxy resolves the name itself and connects wherever it '
            'likes, so the address pin does not apply to these requests: SSRF '
            'and DNS rebinding protection are then only as good as the proxy.',
            'Unset it unless the proxy is required, and add the services to '
            'NO_PROXY if only some calls need it.')
        return
    yield Finding(
        WARNING, 'transport.proxy',
        f"A proxy is set in the environment ({', '.join(proxies)}).",
        'requests builds its own connection pools for proxied traffic, so it '
        'never reaches the pinned connection class. The address checks still '
        'run, but the proxy resolves the name itself and connects wherever it '
        'likes: SSRF protection is then only as good as the proxy.',
        'Add these destinations to NO_PROXY, or drop the proxy for '
        'service-to-service calls.')


# --- OBSERVABILITY ----------------------------------------------------------

@check
def instrumentation_imports(audit: Audit) -> Iterator[Finding]:
    path = audit.value('REMOTE_MODEL_INSTRUMENTATION')
    if not path or not isinstance(path, str):
        return
    error = _import_error(path)
    if error:
        yield Finding(
            CRITICAL, 'observability.unimportable',
            f"REMOTE_MODEL_INSTRUMENTATION '{path}' cannot be imported.", error)
        return
    if 'otel' not in path.lower():
        return
    try:
        importlib.import_module('opentelemetry.trace')
    except ImportError:
        yield Finding(
            CRITICAL, 'observability.otel-missing',
            'The OpenTelemetry adapter is configured but the package is not '
            'installed.',
            'Install the extra: pip install remote-framework[otel]')


@check
def trace_propagation_is_off(audit: Audit) -> Iterator[Finding]:
    if audit.value('REMOTE_MODEL_PROPAGATE_TRACE', True):
        return
    yield Finding(
        NOTE, 'observability.trace-off',
        '`traceparent` is not propagated.',
        'The callee starts a new trace, so one request crossing three '
        'services appears as three unrelated traces.')


# --- HELPERS ----------------------------------------------------------------

def _password_in(url: str) -> bool:
    try:
        return bool(urlparse(url).password)
    except ValueError:
        return False


def _import_error(dotted_path: str) -> str:
    """Return why ``dotted_path`` cannot be imported, or ``''``."""
    module_path, _, name = dotted_path.rpartition('.')
    if not module_path or not name:
        return f"'{dotted_path}' is not a dotted path."
    try:
        module = importlib.import_module(module_path)
    except Exception as e:  # reported as a finding, not raised
        return f'{type(e).__name__}: {e}'
    if not hasattr(module, name):
        return f"'{module_path}' has no attribute '{name}'."
    return ''


@overload
def _number(value: Any, default: float) -> float: ...


@overload
def _number(value: Any, default: None) -> float | None: ...


def _number(value: Any, default: float | None) -> float | None:
    """``float(value)``, or ``default`` when it is not a number."""
    if isinstance(value, bool) or value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _duration(seconds: float) -> str:
    """Human-sized seconds. Report numbers people can react to."""
    seconds = float(seconds)
    if seconds < 90:
        return f'{seconds:g}s'
    minutes = seconds / 60
    if minutes < 90:
        return f'{minutes:.0f}m'
    hours = minutes / 60
    if hours < 48:
        return f'{hours:.0f}h'
    return f'{hours / 24:.0f}d'


# --- SERVICES ---------------------------------------------------------------

#: Checks about REMOTE_SERVICES as a whole. They run once, on the global
#: settings, and not again inside each service's audit.
SERVICE_CHECKS: list[CheckFunction] = []


def _services(audit: Audit) -> dict[str, Any] | None:
    services = audit.value('REMOTE_SERVICES') or {}
    return services if isinstance(services, dict) else None


@check
def services_are_well_formed(audit: Audit) -> Iterator[Finding]:
    services = audit.value('REMOTE_SERVICES')
    if services is None:
        return
    if not isinstance(services, dict):
        yield Finding(
            CRITICAL, 'services.malformed',
            'REMOTE_SERVICES is not a dict of {service name: settings}.',
            'No model with remote_service can build a backend.',
            "REMOTE_SERVICES = {'catalog': {'url': 'https://...'}}")
        return
    for name, section in services.items():
        for problem in service_section_problems(name, section):
            yield Finding(
                CRITICAL, 'services.malformed', problem,
                'Building a backend for this service raises '
                'ConfigurationError, so every call to it fails.',
                'Fix the key, or remove it.')


SERVICE_CHECKS.append(services_are_well_formed)


@check
def a_credential_is_shared_between_services(audit: Audit) -> Iterator[Finding]:
    services = _services(audit)
    if not services:
        return
    sections = {name: section for name, section in services.items()
                if not service_section_problems(name, section)}
    for key in CREDENTIAL_KEYS:
        name = setting_name(key)
        if not audit.value(name):
            continue
        inheriting = sorted(service for service, section in sections.items()
                            if key not in section)
        # The global settings are a destination too when a base URL is set.
        destinations = len(inheriting) + (1 if audit.base_url else 0)
        if destinations < 2:
            continue
        yield Finding(
            WARNING, 'services.shared-credential',
            f"{name} is inherited by {destinations} destinations "
            f"({', '.join(inheriting + (['the global base URL'] if audit.base_url else []))}).",
            'Each of them receives the same credential and can present it to '
            'the others: a signing key or token belongs to exactly one pair '
            'of services.',
            f"Give each service its own '{key}' in REMOTE_SERVICES.")


SERVICE_CHECKS.append(a_credential_is_shared_between_services)


def _service_findings(audit: Audit, global_findings: Iterable[Finding], online: bool,
                      checks: Iterable[CheckFunction] | None, django: Any,
                      read_secrets: bool) -> list[Finding]:
    """Run the audit again for each service, on its effective settings.

    Only what differs from the global audit is kept, under the service's
    name: a finding that every service shares with the globals is already in
    the report once, and printing it once per service would bury the rest.
    """
    services = _services(audit)
    if not services:
        return []
    seen = {(finding.code, finding.summary) for finding in global_findings}
    selected = [func for func in (CHECKS if checks is None else checks)
                if func not in SERVICE_CHECKS]
    # The same finding for several services is said once, naming them all:
    # four copies of one proxy note bury the one finding that differs.
    grouped: dict[tuple[str, str, str, str, str], list[str]] = {}
    for name, section in services.items():
        if service_section_problems(name, section):
            continue  # already reported by services_are_well_formed
        view = ServiceSettings(name, section, base=audit.settings)
        service_audit = Audit(settings=view, online=online, django=django,
                              read_secrets=read_secrets)
        for finding in _run_checks(service_audit, selected):
            if (finding.code, finding.summary) in seen:
                continue
            key = (finding.level, finding.code, finding.summary, finding.detail,
                   finding.fix)
            grouped.setdefault(key, []).append(name)
    return [Finding(level, code, f"[{', '.join(names)}] {summary}", detail, fix)
            for (level, code, summary, detail, fix), names in grouped.items()]


# --- RUNNING ----------------------------------------------------------------

class Report:
    """The findings, plus enough context to read them."""

    __slots__ = ('findings', 'checked', 'summary')

    findings: list[Finding]
    checked: int
    summary: dict[str, Any]

    def __init__(self, findings: list[Finding], checked: int,
                 summary: dict[str, Any]) -> None:
        self.findings = findings
        self.checked = checked
        self.summary = summary

    def count(self, level: str) -> int:
        return sum(1 for finding in self.findings if finding.level == level)

    @property
    def critical(self) -> int:
        return self.count(CRITICAL)

    @property
    def warnings(self) -> int:
        return self.count(WARNING)

    @property
    def notes(self) -> int:
        return self.count(NOTE)

    def codes(self) -> list[str]:
        return [finding.code for finding in self.findings]

    def failed(self, strict: bool = False) -> bool:
        """Whether this run should fail a build.

        Warnings do not fail by default. A doctor that goes red on day one for
        the in-process nonce store is a doctor nobody runs on day two;
        ``--strict`` is there for teams that have cleared them.
        """
        if strict:
            return bool(self.critical or self.warnings)
        return bool(self.critical)

    def as_dict(self) -> dict[str, Any]:
        return {
            'summary': self.summary,
            'checks': self.checked,
            'counts': {CRITICAL: self.critical, WARNING: self.warnings,
                       NOTE: self.notes},
            'findings': [finding.as_dict() for finding in self.findings],
        }


def _run_checks(audit: Audit, selected: Iterable[CheckFunction]) -> list[Finding]:
    findings: list[Finding] = []
    for func in selected:
        try:
            findings.extend(func(audit) or ())
        except Exception as e:  # reported as a finding, not raised
            findings.append(Finding(
                WARNING, 'doctor.check-failed',
                f"The check '{func.__name__}' could not run.",
                f'{type(e).__name__}: {e}',
                'This is a bug in the doctor, not necessarily in the '
                'configuration.'))
    return findings


def describe(audit: Audit) -> dict[str, Any]:
    """The configuration in one block, so a finding can be read in context."""
    from . import __version__

    tls: list[str] = []
    if audit.client_cert:
        tls.append('client cert')
    if audit.value('REMOTE_MODEL_TLS_CA_BUNDLE'):
        tls.append('custom CA')
    if not audit.value('REMOTE_MODEL_TLS_VERIFY', True):
        tls.append('UNVERIFIED')
    if audit.spiffe_required:
        tls.append('SPIFFE ' + (audit.value('REMOTE_MODEL_SPIFFE_TRUST_DOMAIN')
                                or 'by id'))

    signs = bool(audit.value('REMOTE_MODEL_SIGNING_KEY'))
    verifies = bool(audit.value('REMOTE_MODEL_SIGNING_KEYS'))
    return {
        'version': __version__,
        'profile': audit.profile_name,
        'base_url': audit.safe_base_url or '(unset)',
        'auth': audit.auth_method,
        'tls': ', '.join(tls) or 'defaults',
        'token': ('file' if audit.value('REMOTE_MODEL_TOKEN_FILE')
                  else 'source' if audit.value('REMOTE_MODEL_TOKEN_SOURCE')
                  else 'none'),
        'signing': ('signs and verifies' if signs and verifies
                    else 'signs outbound' if signs
                    else 'verifies inbound' if verifies
                    else 'none'),
        'secrets': _describe_secrets(audit),
        'django': 'configured' if audit.django is not None else 'not configured',
        'sources': audit.sources(),
        'online': audit.online,
    }


def _describe_secrets(audit: Audit) -> str:
    configured = audit.secret_settings()
    if not configured:
        return 'none'
    refs = [value for _, value in configured if is_ref(value)]
    parts: list[str] = []
    if refs:
        kinds = sorted({type(ref).__name__.replace('Secret', '').lower()
                        for ref in refs})
        parts.append(f"{len(refs)} referenced ({', '.join(kinds)})")
    if len(configured) > len(refs):
        parts.append(f'{len(configured) - len(refs)} literal')
    return ', '.join(parts)


def run(settings: Any = None, online: bool = False,
        checks: Iterable[CheckFunction] | None = None, django: Any = _UNSET,
        read_secrets: bool = True) -> Report:
    """Run every check and return a :class:`Report`.

    ``settings`` and ``django`` are two different sources -- the library's
    settings and Django's own -- and default to the running process's. A check
    that raises becomes a finding instead of taking the run down with it: a
    doctor that crashes on the first surprise tells you less than one that
    finishes.
    """
    audit = Audit(settings=settings, online=online, django=django,
                  read_secrets=read_secrets)
    selected = CHECKS if checks is None else list(checks)
    findings = _run_checks(audit, selected)
    findings += _service_findings(audit, findings, online, checks, django,
                                  read_secrets)
    findings.sort(key=lambda finding: (LEVEL_ORDER[finding.level], finding.code))
    return Report(findings, len(selected), describe(audit))
