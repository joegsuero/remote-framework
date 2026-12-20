"""Security policy for outbound requests.

Two ideas carry this module.

**Profiles instead of loose booleans.** ``REQUIRE_HTTPS = True`` plus a blanket
block on private ranges rejects exactly the traffic this library exists to
serve: intra-cluster calls run over ``10.x`` and are usually plain HTTP behind a
mesh that already encrypts. A developer who hits that on their first deploy
turns both switches off globally and ends up with less protection than if
neither had existed. So the choice is declared once, by name -- ``public``,
``internal`` or ``dev`` -- and the framework enforces the rest.

**Addresses are checked after resolution, not as text.** Matching a regex
against the hostname string missed ``127.0.0.1``, ``localhost``, every IPv6
address, all four obfuscated notations of an IPv4 address, and any DNS name
pointing at a private host -- ``metadata.google.internal`` included.

And the resolution is checked *once*: :meth:`URLValidator.approve` hands the
approved addresses back so the connection can be made to them, rather than
letting the socket layer look the name up a second time and get a different
answer. See :mod:`remote_framework.transport`.
"""

from __future__ import annotations

import ipaddress
import re
import socket
import time
from collections.abc import Collection, Mapping
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlparse

from .exceptions import SecurityError, UnresolvableHost

if TYPE_CHECKING:
    IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address

#: How long a resolved hostname stays cached, in seconds. Short on purpose:
#: this cache exists to avoid resolving the same host on every request, not to
#: pin an address.
DNS_CACHE_TTL = 30

#: Hostnames that are never a legitimate destination, in any profile. These
#: resolve to link-local metadata services that hand out cloud credentials.
BLOCKED_HOSTNAMES = frozenset({
    'metadata.google.internal',
    'metadata.goog',
    'metadata',
    'instance-data',
})


class SecurityProfile:
    """A named security posture.

    Link-local, reserved, multicast and unspecified addresses are refused by
    every profile: no profile has a legitimate reason to reach a cloud metadata
    service or a broadcast address.
    """

    __slots__ = ('name', 'require_https', 'allow_private', 'allow_loopback',
                 'require_identity', 'block_unresolvable', 'trust_env_proxies',
                 'description')

    name: str
    require_https: bool
    allow_private: bool
    allow_loopback: bool
    require_identity: bool
    block_unresolvable: bool
    trust_env_proxies: bool
    description: str

    def __init__(self, name: str, require_https: bool, allow_private: bool,
                 allow_loopback: bool, require_identity: bool, description: str,
                 block_unresolvable: bool = True,
                 trust_env_proxies: bool = True) -> None:
        self.name = name
        self.require_https = require_https
        self.allow_private = allow_private
        self.allow_loopback = allow_loopback
        self.require_identity = require_identity
        #: Refuse a host that does not resolve. A destination that cannot be
        #: checked cannot be trusted -- but in development the name is often
        #: served by a test double or a proxy, so `dev` lets it through.
        self.block_unresolvable = block_unresolvable
        #: Send traffic through a proxy named in the environment
        #: (``HTTPS_PROXY``...). A proxied connection never reaches the pinned
        #: connection class: the proxy resolves the name itself and connects
        #: wherever it likes, so the address that was checked is not the one
        #: reached. Over the internet an egress proxy is normal and expected;
        #: between pods it is usually an accident of the base image.
        self.trust_env_proxies = trust_env_proxies
        self.description = description

    def __repr__(self) -> str:
        return f'<SecurityProfile {self.name}>'


PROFILES = {
    'public': SecurityProfile(
        name='public',
        require_https=True,
        allow_private=False,
        allow_loopback=False,
        require_identity=False,
        description='Calling a service over the public internet.',
    ),
    'internal': SecurityProfile(
        name='internal',
        require_https=False,
        allow_private=True,
        allow_loopback=False,
        require_identity=True,
        trust_env_proxies=False,
        description=(
            'Calling a service on a private network -- a Kubernetes pod '
            'network, a VPC -- where transport encryption is the mesh\'s job. '
            'Plain HTTP and private addresses are allowed; carrying an '
            'identity is not optional.'
        ),
    ),
    'dev': SecurityProfile(
        name='dev',
        require_https=False,
        allow_private=True,
        allow_loopback=True,
        require_identity=False,
        block_unresolvable=False,
        description='Local development. Permissive. Never use in production.',
    ),
}

DEFAULT_PROFILE = 'public'


def get_profile(name: str | SecurityProfile) -> SecurityProfile:
    """Return the :class:`SecurityProfile` called ``name``."""
    if isinstance(name, SecurityProfile):
        return name
    if name not in PROFILES:
        raise SecurityError(
            f"Unknown security profile '{name}'. "
            f"Choose one of: {', '.join(sorted(PROFILES))}."
        )
    return PROFILES[name]


# --- ADDRESS PARSING -------------------------------------------------------

#: A bare IPv4 in one of the notations ``inet_aton`` accepts: dotted quad,
#: dotted triple/pair, a single integer, and each part in decimal, octal (``0``
#: prefix) or hex (``0x`` prefix). ``http://2130706433/`` is ``127.0.0.1``.
_IPV4_LIKE = re.compile(r'^(?:0[xX][0-9a-fA-F]+|[0-9]+)(?:\.(?:0[xX][0-9a-fA-F]+|[0-9]+)){0,3}$')


def parse_ip_literal(hostname: str) -> IPAddress | None:
    """Return ``hostname`` as an IP address, or ``None`` if it is a name.

    Handles every notation an IPv4 address can be written in, not just the
    dotted quad: ``2130706433``, ``0x7f000001``, ``0177.0.0.1`` and ``127.1``
    are all ``127.0.0.1``, and all four used to sail past validation.
    """
    try:
        return ipaddress.ip_address(hostname)
    except ValueError:
        pass

    # An IPv6 literal arrives from urlparse without its brackets, but may keep
    # a zone id.
    if ':' in hostname:
        try:
            return ipaddress.ip_address(hostname.split('%', 1)[0])
        except ValueError:
            return None

    if _IPV4_LIKE.match(hostname):
        try:
            return ipaddress.ip_address(socket.inet_aton(hostname))
        except (OSError, ValueError):
            return None

    return None


_dns_cache: dict[str, tuple[float, list[IPAddress]]] = {}


def resolve_hostname(hostname: str, use_cache: bool = True) -> list[IPAddress]:
    """Return every IP address ``hostname`` resolves to.

    Raises :class:`~remote_framework.exceptions.UnresolvableHost` when the name
    does not resolve. Nothing is sent to a destination that cannot be checked,
    but a name that does not resolve is almost always a service that is down,
    not an attack, and is reported as the connection failure it is.
    """
    literal = parse_ip_literal(hostname)
    if literal is not None:
        return [literal]

    now = time.monotonic()
    if use_cache:
        cached = _dns_cache.get(hostname)
        if cached is not None and cached[0] > now:
            return cached[1]

    try:
        infos = socket.getaddrinfo(hostname, None, proto=socket.IPPROTO_TCP)
    except socket.gaierror as e:
        raise UnresolvableHost(
            f"Could not resolve host '{hostname}': {e}. Nothing was sent: the "
            f"service is probably down, or its name is wrong."
        ) from e

    addresses: list[IPAddress] = []
    seen: set[str] = set()
    for info in infos:
        # The stubs allow sockaddr shapes of other families; an IPv4 or IPv6
        # sockaddr, all a TCP lookup returns, starts with the host string.
        raw = cast(str, info[4][0]).split('%', 1)[0]
        if raw in seen:
            continue
        seen.add(raw)
        try:
            addresses.append(ipaddress.ip_address(raw))
        except ValueError:  # pragma: no cover - getaddrinfo returns valid IPs
            continue

    if use_cache:
        _dns_cache[hostname] = (now + DNS_CACHE_TTL, addresses)
    return addresses


def clear_dns_cache() -> None:
    """Drop the resolution cache. Intended for tests."""
    _dns_cache.clear()


def classify_address(address: IPAddress) -> str | None:
    """Return why ``address`` is unsafe, or ``None`` when it is a public address.

    The returned key is one of ``'loopback'``, ``'link_local'``, ``'private'``,
    ``'reserved'``, ``'multicast'`` or ``'unspecified'``; profiles decide which
    of those they tolerate.
    """
    if address.is_unspecified:
        return 'unspecified'
    if address.is_loopback:
        return 'loopback'
    # Checked before `is_private`, which is true for link-local too. This is
    # the cloud metadata range (169.254.169.254) and is never allowed.
    if address.is_link_local:
        return 'link_local'
    if address.is_multicast:
        return 'multicast'
    if address.is_reserved:
        return 'reserved'
    if address.is_private:
        return 'private'
    return None


class URLValidator:
    """Validates URLs against a security profile.

    ``require_https`` and ``allowed_hosts`` still work and still win over the
    profile, so existing configuration keeps its meaning.
    """

    #: Categories no profile may allow.
    ALWAYS_BLOCKED = frozenset(
        {'link_local', 'multicast', 'reserved', 'unspecified'})

    def __init__(self, require_https: bool | None = None,
                 allowed_hosts: Collection[str] | None = None,
                 profile: str | SecurityProfile = DEFAULT_PROFILE,
                 resolve_dns: bool = True) -> None:
        self.profile = get_profile(profile)
        # An explicit setting overrides the profile's default.
        self.require_https = (
            self.profile.require_https if require_https is None
            else require_https
        )
        self.allowed_hosts = allowed_hosts  # None means every host
        self.resolve_dns = resolve_dns

    def validate(self, url: str) -> bool:
        """Validate ``url``. Raises :class:`SecurityError` on any violation."""
        self.approve(url)
        return True

    def precheck(self, url: str) -> None:
        """:meth:`validate`, except that a name that does not resolve passes.

        For a backend checking a URL as it builds it, before the request goes
        through the retry policy. Everything that is a decision -- the scheme,
        the allowed hosts, a blocked name, a forbidden address -- still raises
        here. A name that does not resolve is left to the send, which checks
        the URL again and treats it as the connection failure it is: retried,
        counted for the breaker. Raising it from here skipped both.
        """
        try:
            self.approve(url)
        except UnresolvableHost:
            pass

    def approve(self, url: str) -> tuple[IPAddress, ...]:
        """Validate ``url`` and return the addresses it was approved for.

        The same checks as :meth:`validate`, except that the resolution result
        comes back instead of being thrown away. That is the whole point: a
        caller that connects to *these* addresses is not exposed to a second
        lookup returning something else. See
        :mod:`remote_framework.transport`.

        Returns an empty tuple when there is nothing to pin -- an unresolvable
        name under the `dev` profile, or a validator built with
        ``resolve_dns=False``.
        """
        parsed = urlparse(url)

        if not parsed.scheme or not parsed.netloc:
            raise SecurityError(
                f"Invalid URL format: '{url}'. Must include scheme and host."
            )

        if self.require_https and parsed.scheme != 'https':
            raise SecurityError(
                f"HTTPS is required but URL uses '{parsed.scheme}'. "
                f"Security profile '{self.profile.name}' requires HTTPS. "
                f"For traffic inside a private network where a mesh handles "
                f"encryption, set REMOTE_MODEL_SECURITY_PROFILE='internal'."
            )

        hostname = parsed.hostname
        if not hostname:
            raise SecurityError(f"URL has no host: '{url}'.")

        if self.allowed_hosts is not None and hostname not in self.allowed_hosts:
            raise SecurityError(
                f"Host '{hostname}' is not in the allowed hosts list. "
                f"Add it to REMOTE_MODEL_ALLOWED_HOSTS to allow connections."
            )

        return tuple(self._check_destination(hostname))

    def validate_redirect(self, url: str, from_url: str | None = None) -> bool:
        """Validate a redirect target with the same policy as the original URL.

        ``requests`` follows redirects on its own by default, and nothing
        revalidated the destination: a 302 to ``http://169.254.169.254/`` used
        to sail through every check above.
        """
        self.approve_redirect(url, from_url)
        return True

    def approve_redirect(self, url: str,
                         from_url: str | None = None) -> tuple[IPAddress, ...]:
        """:meth:`approve` for a redirect hop, with the hop named in the error."""
        try:
            return self.approve(url)
        except SecurityError as e:
            origin = f" (redirected from {from_url})" if from_url else ""
            raise SecurityError(f"Blocked redirect to '{url}'{origin}: {e}") from e

    # --- INTERNALS ---

    def _check_destination(self, hostname: str) -> list[IPAddress]:
        """Check every address ``hostname`` resolves to. Returns them."""
        lowered = hostname.lower().rstrip('.')
        if lowered in BLOCKED_HOSTNAMES:
            raise SecurityError(
                f"Requests to '{hostname}' are blocked: it is a cloud metadata "
                f"endpoint, a standard target for SSRF attacks."
            )

        if not self.resolve_dns:
            address = parse_ip_literal(hostname)
            addresses = [address] if address is not None else []
        else:
            try:
                addresses = resolve_hostname(hostname)
            except UnresolvableHost:
                if self.profile.block_unresolvable:
                    raise
                # `dev` only: the name is probably served by a test double or
                # a proxy. The request will fail on its own if it is not.
                addresses = []

        for address in addresses:
            category = classify_address(address)
            if category is None:
                continue
            if category in self.ALWAYS_BLOCKED:
                raise SecurityError(self._blocked_message(
                    hostname, address, category))
            if category == 'loopback' and not self.profile.allow_loopback:
                raise SecurityError(self._blocked_message(
                    hostname, address, category))
            if category == 'private' and not self.profile.allow_private:
                raise SecurityError(self._blocked_message(
                    hostname, address, category))

        # Every address cleared the profile, so any of them is a legitimate
        # destination. They are returned in resolution order so a caller can
        # fail over to the second when the first refuses the connection.
        return addresses

    def _blocked_message(self, hostname: str, address: IPAddress, category: str) -> str:
        shown = (f"'{hostname}'" if str(address) == hostname
                 else f"'{hostname}' (resolves to {address})")
        message = (
            f"Requests to {category.replace('_', '-')} addresses are blocked: "
            f"{shown}. This prevents SSRF attacks."
        )
        if category == 'link_local':
            return message + (
                " Link-local addresses host cloud metadata services and are "
                "refused by every security profile."
            )
        if category in ('private', 'loopback'):
            suggestion = 'internal' if category == 'private' else 'dev'
            return message + (
                f" Security profile '{self.profile.name}' does not allow them. "
                f"If this is deliberate, set "
                f"REMOTE_MODEL_SECURITY_PROFILE='{suggestion}' rather than "
                f"disabling validation globally."
            )
        return message


# --- CREDENTIAL HANDLING ---------------------------------------------------

SENSITIVE_HEADER_KEYS = frozenset({
    'authorization', 'cookie', 'set-cookie',
    'x-api-key', 'x-csrf-token', 'x-auth-token', 'proxy-authorization',
})


def sanitize_headers(headers: Mapping[str, Any] | None) -> dict[str, Any]:
    """Return a copy of ``headers`` with sensitive values masked, for logging."""
    if not headers:
        return {}

    return {
        key: (mask_credential(value) if key.lower() in SENSITIVE_HEADER_KEYS
              else value)
        for key, value in headers.items()
    }


#: Key fragments whose *values* are masked when an error body is kept for
#: logging. Matching on the key, not the value, keeps validation messages
#: readable: "Must be a positive number." is not a secret, but whatever sits
#: under "token" is. These match anywhere in the key, separators ignored, so
#: ``client_secret``, ``accessToken`` and ``api-key`` are all caught.
SENSITIVE_KEY_FRAGMENTS = (
    'password', 'passwd', 'secret', 'token', 'apikey', 'privatekey',
    'authorization', 'credential', 'signature', 'accesskey', 'refresh',
)

#: Short names that only count as a whole word of the key. As fragments they
#: hid ordinary fields: ``pin`` is inside ``shipping`` and ``opinion``, ``otp``
#: inside ``hotpot``, ``salt`` inside ``basalt``, and a validation message
#: under any of them came back as ``***``.
SENSITIVE_KEY_WORDS = frozenset({'pin', 'otp', 'totp', 'hotp', 'salt'})

_KEY_WORD = re.compile(r'[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+')

#: Depth beyond which a nested error body is replaced by a placeholder rather
#: than walked. Error payloads are not arbitrary data structures.
MAX_REDACTION_DEPTH = 6


def _is_sensitive_key(key: object) -> bool:
    text = str(key)
    joined = re.sub(r'[^a-z0-9]', '', text.lower())
    if any(fragment in joined for fragment in SENSITIVE_KEY_FRAGMENTS):
        return True
    # Words split on separators and on camelCase: user_pin, userPin, PIN.
    return any(word.lower() in SENSITIVE_KEY_WORDS for word in _KEY_WORD.findall(text))


def redact_structure(data: Any, _depth: int = 0) -> Any:
    """Return ``data`` with values under sensitive-looking keys masked.

    Error bodies end up in logs and in Sentry. Truncating them bounds the
    volume; this bounds the damage. Redaction is driven by the *key*, so a
    per-field validation message survives intact while the value under
    ``"token"`` does not.
    """
    if _depth > MAX_REDACTION_DEPTH:
        return '...'

    if isinstance(data, dict):
        return {
            key: ('***' if _is_sensitive_key(key)
                  else redact_structure(value, _depth + 1))
            for key, value in data.items()
        }

    if isinstance(data, (list, tuple)):
        return [redact_structure(item, _depth + 1) for item in data]

    return data


def mask_credential(value: object) -> str:
    """Mask a credential string for safe logging.

    Examples:
        'Bearer eyJ0eXAi...abc123' -> 'Bearer eyJ0***123'
        'Token abc123def456' -> 'Token abc***456'
        'Basic dXNlcjpwYXNz' -> 'Basic dXN***YXNz'
    """
    if not value or not isinstance(value, str):
        return '***'

    parts = value.split(' ', 1)
    if len(parts) == 2:
        scheme, credential = parts
        return f"{scheme} {_mask_string(credential)}"

    return _mask_string(value)


def _mask_string(s: str) -> str:
    """Mask the middle of a string, preserving the first and last 3 chars."""
    if len(s) <= 6:
        return '***'
    return f"{s[:3]}***{s[-3:]}"
