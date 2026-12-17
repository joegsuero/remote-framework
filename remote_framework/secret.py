"""Secrets that are fetched, not written into ``settings.py``.

Everything Phase 2 built -- signed requests, verified signatures, auth
credentials -- rests on some piece of key material, and until now that
material came from ``settings.py``. A secret in a settings file is in the
repository, in every image built from it, and in the memory of everyone who
ever read it, with no expiry and no record of who looked. So a setting that
holds a secret can now hold a *reference* to one instead::

    from remote_framework.secret import EnvSecret, FileSecret, VaultSecret

    REMOTE_MODEL_SIGNING_KEY = VaultSecret('orders/signing', key='current')
    REMOTE_MODEL_SIGNING_KEYS = {
        'billing': FileSecret('/var/run/secrets/billing-signing-key'),
    }
    REMOTE_MODEL_AUTH_CONFIG = {'token': EnvSecret('CATALOG_API_TOKEN')}

**References are objects, not strings.** ``'env:CATALOG_TOKEN'`` would be
shorter, and it would also mean a password that happens to start with
``env:`` gets looked up instead of used. A reference has to be *written* as
one, so it can never be mistaken for a value, or a value for it.

**A reference never contains the secret.** Its ``repr`` and ``str`` name the
source -- an environment variable, a path, a Vault path -- which is what a
log line or a traceback needs and all it gets. The resolved value is a plain
string, because that is what an HTTP header takes, and nothing here stores it
anywhere but the reference's own cache.

**Resolution fails at build time, and a refresh never takes a service down.**
The first read happens while a backend or the signature middleware is being
built, so a missing variable or an unreachable Vault is a
:class:`ConfigurationError` at startup, naming the reference. After that, a
value is reused for ``ttl`` seconds and then re-read. If the re-read fails, the
last good value keeps being served and the failure is logged: a secret store
outage must not become an outage of every service that reads from it.

**Rotation reaches every credential without a rebuild.** The signer, the
verifier and the auth methods (``token``, ``basic``, ``jwt``, ``oauth2``, see
``backends.auth.base.Credential``) hold the reference and resolve it per
request -- through the cache, so it costs a dictionary lookup -- which is
what lets a rotated key, token or password take effect within one ``ttl``.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, NoReturn

from .exceptions import ConfigurationError

if TYPE_CHECKING:
    from typing import TypeGuard

logger = logging.getLogger('remote_framework.secret')

#: How long a value read from a remote store is reused. Long enough that a
#: busy service does not turn into a load test against Vault; short enough
#: that a rotation lands within a few minutes.
DEFAULT_REMOTE_TTL = 300.0

#: A mounted file is cheap to re-read, and Kubernetes rewrites mounted secrets
#: in place. Matches how often TLS material is checked for rotation.
DEFAULT_FILE_TTL = 5.0

#: After a failed refresh, how long to keep serving the old value before
#: trying again. Retrying on every request would put the latency of a dead
#: secret store on every request.
RETRY_AFTER_FAILURE = 30.0

#: Seconds allowed for one call to a remote secret store.
DEFAULT_TIMEOUT = 5.0


class SecretRef:
    """A pointer to a secret. Never the secret.

    Subclasses implement :meth:`fetch` and :meth:`describe`. Everything about
    caching, single-flight refresh and failure handling lives here, once.
    """

    #: Seconds a resolved value is reused. ``0`` reads the source every time.
    ttl = 0.0

    def __init__(self, ttl: float | None = None,
                 clock: Callable[[], float] | None = None) -> None:
        if ttl is not None:
            self.ttl = float(ttl)
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._value: str | None = None
        self._expires_at: float | None = None

    # --- WHAT SUBCLASSES PROVIDE ---

    def fetch(self) -> str:
        """Read the secret from its source. Raise if it cannot be read."""
        raise NotImplementedError

    def describe(self) -> str:
        """Where the secret lives, for messages. Never the value."""
        raise NotImplementedError

    # --- RESOLVING ---

    def resolve(self) -> str:
        """The secret's current value.

        A thread that holds a usable value never waits for a refresh another
        thread is already doing: queueing a request behind a network call to
        replace a secret that still works trades a theoretical outage for a
        real one. A thread with nothing to send does wait.
        """
        value = self._value
        if value is not None and self._fresh():
            return value
        if value is not None:
            if not self._lock.acquire(blocking=False):
                return value
            try:
                return self._refresh(fallback=value)
            finally:
                self._lock.release()
        with self._lock:
            if self._value is not None and self._fresh():
                return self._value
            return self._refresh(fallback=None)

    def invalidate(self) -> None:
        """Forget the cached value, so the next resolve reads the source."""
        with self._lock:
            self._expires_at = None

    # --- INTERNALS ---

    def _fresh(self) -> bool:
        return self._expires_at is not None and self._clock() < self._expires_at

    def _refresh(self, fallback: str | None) -> str:
        try:
            value = self.fetch()
            if not value:
                raise LookupError('it is empty')
        except Exception as e:
            reason = str(e) or type(e).__name__
            if fallback is None:
                raise ConfigurationError(
                    f'Could not read the secret from {self.describe()}: '
                    f'{reason}.') from e
            # A reference read on every call (ttl 0) still backs off after a
            # failure, or the dead source would be asked again immediately.
            retry_in = min(self.ttl, RETRY_AFTER_FAILURE) or RETRY_AFTER_FAILURE
            logger.warning(
                'Could not refresh the secret from %s (%s); still using the '
                'value read earlier, and retrying in %.0fs.',
                self.describe(), reason, retry_in)
            self._expires_at = self._clock() + retry_in
            return fallback

        self._value = value
        self._expires_at = self._clock() + self.ttl
        return value

    def __repr__(self) -> str:
        return f'<{type(self).__name__} {self.describe()}>'

    # An f-string or a log line that reaches a reference by mistake gets its
    # description. The cached value is on this object, and neither of these
    # is allowed to go near it.
    __str__ = __repr__

    def __reduce__(self) -> NoReturn:
        # Pickling would copy the cached value into wherever the pickle goes.
        raise TypeError(f'{type(self).__name__} cannot be pickled.')


class EnvSecret(SecretRef):
    """A secret in an environment variable.

    Read every time by default: the environment is a dictionary lookup away,
    and tests change it with ``monkeypatch.setenv``.
    """

    def __init__(self, name: str, ttl: float | None = None,
                 clock: Callable[[], float] | None = None) -> None:
        super().__init__(ttl=ttl, clock=clock)
        if not name:
            raise ConfigurationError('EnvSecret needs a variable name.')
        self.name = name

    def fetch(self) -> str:
        if self.name not in os.environ:
            raise LookupError('the variable is not set')
        return os.environ[self.name]

    def describe(self) -> str:
        return f"environment variable '{self.name}'"


class FileSecret(SecretRef):
    """A secret in a file -- a mounted Kubernetes secret, an agent's sink.

    Trailing newlines are dropped: ``echo secret > file`` leaves one, and a
    signing key with a newline on the end is a different key that fails to
    verify for no visible reason. Any other whitespace is kept, because it may
    be part of the secret.
    """

    ttl = DEFAULT_FILE_TTL

    def __init__(self, path: str | os.PathLike[str], ttl: float | None = None,
                 clock: Callable[[], float] | None = None) -> None:
        super().__init__(ttl=ttl, clock=clock)
        if not path:
            raise ConfigurationError('FileSecret needs a path.')
        self.path = os.fspath(path)

    def fetch(self) -> str:
        with open(self.path, encoding='utf-8') as handle:
            return handle.read().rstrip('\r\n')

    def describe(self) -> str:
        return f"file '{self.path}'"


class VaultSecret(SecretRef):
    """A key in a HashiCorp Vault KV secret.

    Speaks Vault's HTTP API with ``requests``, which is already a dependency,
    rather than pulling in a client library for one GET. The address and the
    token default to ``VAULT_ADDR`` and ``VAULT_TOKEN``, which is what the
    Vault CLI and the Vault Agent use. ``token`` may itself be a reference --
    ``FileSecret('/vault/.token')`` is how an agent sink is read.

    This call does not go through the library's destination checks: the Vault
    address is infrastructure the operator configured, not a URL a request
    could have influenced.
    """

    ttl = DEFAULT_REMOTE_TTL

    def __init__(self, path: str, key: str, mount: str = 'secret',
                 address: str | None = None, token: str | SecretRef | None = None,
                 namespace: str | None = None, kv_version: int = 2,
                 verify: bool | str = True, timeout: float = DEFAULT_TIMEOUT,
                 ttl: float | None = None,
                 clock: Callable[[], float] | None = None) -> None:
        super().__init__(ttl=ttl, clock=clock)
        if not path or not key:
            raise ConfigurationError('VaultSecret needs a path and a key.')
        if kv_version not in (1, 2):
            raise ConfigurationError(
                f'kv_version must be 1 or 2, not {kv_version!r}.')
        self.path = path.strip('/')
        self.key = key
        self.mount = mount.strip('/')
        self.address = address
        self.token = token
        self.namespace = namespace
        self.kv_version = kv_version
        self.verify = verify
        self.timeout = timeout

    def url(self, address: str) -> str:
        middle = 'data/' if self.kv_version == 2 else ''
        return f"{address.rstrip('/')}/v1/{self.mount}/{middle}{self.path}"

    def fetch(self) -> str:
        import requests

        address = self.address or os.environ.get('VAULT_ADDR')
        if not address:
            raise LookupError('no Vault address: pass address= or set VAULT_ADDR')
        token = reveal(self.token) if self.token is not None \
            else os.environ.get('VAULT_TOKEN')
        if not token:
            raise LookupError('no Vault token: pass token= or set VAULT_TOKEN')

        headers = {'X-Vault-Token': token}
        if self.namespace:
            headers['X-Vault-Namespace'] = self.namespace
        verify = self.verify
        if verify is True and os.environ.get('VAULT_CACERT'):
            verify = os.environ['VAULT_CACERT']

        try:
            response = requests.get(self.url(address), headers=headers,
                                    timeout=self.timeout, verify=verify)
        except requests.RequestException as e:
            # The exception names the URL, which is fine. It never carries
            # the token, which travelled in a header.
            raise LookupError(f'Vault did not answer ({type(e).__name__})') from e

        # The response body is never quoted: on success it *is* the secret,
        # and on failure there is nothing in it worth the risk.
        if response.status_code == 403:
            raise LookupError('Vault refused the token (403)')
        if response.status_code == 404:
            raise LookupError('there is no secret at that path (404)')
        if response.status_code != 200:
            raise LookupError(f'Vault answered {response.status_code}')

        try:
            data = response.json()['data']
            if self.kv_version == 2:
                data = data['data']
        except (ValueError, KeyError, TypeError):
            raise LookupError('the response is not a KV secret') from None
        if self.key not in data:
            raise LookupError(f"the secret has no key '{self.key}'")
        return data[self.key]

    def describe(self) -> str:
        return f"Vault secret '{self.mount}/{self.path}#{self.key}'"


class AWSSecret(SecretRef):
    """A secret in AWS Secrets Manager.

    Needs ``boto3`` -- ``pip install remote-framework[aws]`` -- which is
    imported only when the secret is first read, so a settings module that
    mentions AWS still imports on a machine without it and ``remote doctor``
    can say what is missing. Credentials and region come from boto3's usual
    chain: the instance role, the environment, ``~/.aws``.

    With ``key``, the secret string is parsed as JSON and that field is
    returned, which is how Secrets Manager stores several values in one secret.
    """

    ttl = DEFAULT_REMOTE_TTL

    def __init__(self, secret_id: str, key: str | None = None,
                 region: str | None = None, client: Any = None,
                 ttl: float | None = None,
                 clock: Callable[[], float] | None = None) -> None:
        super().__init__(ttl=ttl, clock=clock)
        if not secret_id:
            raise ConfigurationError('AWSSecret needs a secret id.')
        self.secret_id = secret_id
        self.key = key
        self.region = region
        self._client = client

    def client(self) -> Any:
        if self._client is None:
            try:
                import boto3
            except ImportError:
                raise LookupError(
                    'boto3 is not installed. Install it with: '
                    'pip install remote-framework[aws]') from None
            self._client = boto3.client('secretsmanager',
                                        region_name=self.region)
        return self._client

    def fetch(self) -> str:
        try:
            response = self.client().get_secret_value(SecretId=self.secret_id)
        except LookupError:
            raise
        except Exception as e:
            # botocore's messages name the secret and the error code, never
            # the value. The code is what an operator needs.
            code = getattr(e, 'response', {}).get('Error', {}).get('Code')
            raise LookupError(
                f'Secrets Manager refused ({code or type(e).__name__})') from e

        value = response.get('SecretString')
        if value is None:
            raise LookupError('it is a binary secret, and only strings are read')
        if self.key is None:
            return value
        try:
            fields = json.loads(value)
        except ValueError:
            raise LookupError(
                f"key='{self.key}' was given but the secret is not JSON") from None
        if not isinstance(fields, dict) or self.key not in fields:
            raise LookupError(f"the secret has no key '{self.key}'")
        return fields[self.key]

    def describe(self) -> str:
        suffix = f'#{self.key}' if self.key else ''
        return f"AWS secret '{self.secret_id}{suffix}'"


# --- WHERE THE REST OF THE LIBRARY MEETS IT ---------------------------------

def is_ref(value: object) -> TypeGuard[SecretRef]:
    """Whether ``value`` is a reference rather than a value."""
    return isinstance(value, SecretRef)


def reveal(value: Any) -> Any:
    """Resolve ``value`` if it is a reference; return anything else unchanged.

    A mapping has its values resolved one level down, because that is the
    shape of the settings that hold several secrets --
    ``REMOTE_MODEL_SIGNING_KEYS`` and ``REMOTE_MODEL_AUTH_CONFIG``. A list in
    that mapping has its items resolved too: a signing key being rotated is
    a list of secrets. A mapping with no references in it is returned as it
    is, not copied.
    """
    if isinstance(value, SecretRef):
        return value.resolve()
    if isinstance(value, dict) and any(_holds_ref(v) for v in value.values()):
        return {k: _reveal_item(v) for k, v in value.items()}
    return value


def _holds_ref(value: object) -> bool:
    return isinstance(value, SecretRef) or (
        isinstance(value, (list, tuple))
        and any(isinstance(item, SecretRef) for item in value))


def _reveal_item(value: Any) -> Any:
    if isinstance(value, (list, tuple)):
        return type(value)(reveal(item) for item in value)
    return reveal(value)


def references_in(value: object) -> list[SecretRef]:
    """Every reference in ``value``, looking one mapping level down.

    A list in the mapping is looked into as well, as :func:`reveal` does.
    """
    if isinstance(value, SecretRef):
        return [value]
    if isinstance(value, dict):
        found: list[SecretRef] = []
        for item in value.values():
            if isinstance(item, (list, tuple)):
                found.extend(i for i in item if isinstance(i, SecretRef))
            elif isinstance(item, SecretRef):
                found.append(item)
        return found
    return []
