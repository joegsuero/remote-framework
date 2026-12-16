"""The ``requests`` transport: the only code that knows ``requests`` and ``urllib3``.

It performs the :class:`~remote_framework.pipeline.Send` effects the request
policy asks for (ADR-010). Everything that depends on how ``requests`` and
``urllib3`` work lives here: the session, dialling the address the validator
approved (:mod:`remote_framework.transport`), checking the peer's SPIFFE
identity on the handshake, passing the trust store per request so the
environment cannot replace it, refusing an explicit proxy where the profile
forbids proxies, and dropping the pool when the certificate on disk rotates.

Network failures leave as :class:`~remote_framework.pipeline.TransportError`
and :class:`~remote_framework.pipeline.TransportTimeout`, so the policy can
retry them without knowing which library raised them.
"""

from __future__ import annotations

import logging
import os
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from requests.exceptions import ConnectionError, RequestException, Timeout

from ..exceptions import ConfigurationError
from ..pipeline import TransportError, TransportTimeout
from ..transport import peer_must_be, pinned_to

if TYPE_CHECKING:
    from typing import Protocol

    from ..pipeline import Send
    from ..tls import RotationWatcher, TLSConfig

    class Transport(Protocol):
        """What a backend sends its policy's :class:`Send` effects through."""

        rotation: RotationWatcher | None

        def send(self, effect: Send) -> Any: ...

        def close(self) -> None: ...

logger = logging.getLogger('remote_framework.http')

#: What ``requests`` raises for a request that did not get an answer.
REQUESTS_CONNECTION_EXCEPTIONS = (Timeout, ConnectionError, RequestException)


class RequestsTransport:
    """Sends requests through one ``requests`` session.

    ``trust_env_proxies`` and ``profile_name`` come from the security profile;
    ``rotation`` is a :class:`~remote_framework.tls.RotationWatcher` or
    ``None``.
    """

    def __init__(self, session: Any, tls: TLSConfig, trust_env_proxies: bool = True,
                 profile_name: str = 'public',
                 rotation: RotationWatcher | None = None) -> None:
        self.session = session
        self.tls = tls
        self.trust_env_proxies = trust_env_proxies
        self.profile_name = profile_name
        self.rotation = rotation

    def send(self, effect: Send) -> Any:
        """Perform one :class:`~remote_framework.pipeline.Send`.

        Dialled at the addresses the policy approved for the host, with the
        peer's SPIFFE identity checked on the handshake, and the pool dropped
        first if the certificate on disk has been replaced. A network failure
        comes out as :class:`TransportError` or :class:`TransportTimeout`,
        which is all the policy knows about networks.
        """
        self._drop_pool_if_rotated()
        kwargs = dict(effect.kwargs)
        kwargs.setdefault('verify', self._trust_store())
        self._refuse_unpinnable_proxy(kwargs.get('proxies'))
        try:
            with pinned_to(urlparse(effect.url).hostname, effect.approved), \
                    peer_must_be(self.tls.spiffe_verifier):
                return self.session.request(effect.method, effect.url,
                                            timeout=effect.timeout, **kwargs)
        except Timeout as e:
            raise TransportTimeout(e) from e
        except REQUESTS_CONNECTION_EXCEPTIONS as e:
            raise TransportError(e) from e

    def close(self) -> None:
        """Close the pooled connections."""
        self.session.close()

    def _refuse_unpinnable_proxy(self, proxies: dict[str, str] | None) -> None:
        """Fail rather than send pinned-only traffic through an explicit proxy.

        Turning off ``trust_env`` keeps the environment's proxy out, but a
        proxy passed on purpose -- ``objects.raw(..., proxies=...)``, or set on
        a session a custom auth method supplies -- would still be used, and
        would carry the same bypass the profile exists to prevent.
        """
        if self.trust_env_proxies:
            return
        explicit = {**(getattr(self.session, 'proxies', None) or {}),
                    **(proxies or {})}
        if any(explicit.values()):
            raise ConfigurationError(
                f"A proxy is configured for this request "
                f"({', '.join(sorted(k for k, v in explicit.items() if v))}), "
                f"but security profile '{self.profile_name}' does not "
                f"send traffic through proxies: the proxy resolves the name "
                f"itself and connects wherever it likes, so the address this "
                f"process validated would not be the one reached. Remove the "
                f"proxy, or set REMOTE_MODEL_TRUST_ENV_PROXIES = True to accept "
                f"that.")

    def _trust_store(self) -> bool | str:
        """What to verify the peer against, decided here and not by the environment.

        Left to `requests`, a ``REQUESTS_CA_BUNDLE`` in the environment replaces
        ``session.verify`` on every request -- including a private CA set with
        ``REMOTE_MODEL_TLS_CA_BUNDLE``. The configured trust store was silently
        not the one used: a server the private CA never vouched for was
        accepted on the word of whatever the environment bundle trusts. Passing
        a path per request is what stops `requests` from looking.

        Only with no bundle configured does the environment still count, read
        the way `requests` reads it: there it stands in for the system trust
        store, which is how a corporate CA is usually installed.
        """
        verify = self.tls.requests_verify
        if verify is True:
            return (os.environ.get('REQUESTS_CA_BUNDLE')
                    or os.environ.get('CURL_CA_BUNDLE') or True)
        return verify

    def _drop_pool_if_rotated(self) -> None:
        """Reopen connections when the certificate on disk has been replaced.

        A short-lived workload certificate is the point of SPIFFE, and the
        failure it causes without this is quiet: `requests` reads
        ``session.cert`` on every request, but the handshake happened once, so
        a pooled connection goes on presenting the certificate it was opened
        with until that one expires and every call starts failing -- with the
        files on disk perfectly fresh and nothing in the configuration
        changed.
        """
        if self.rotation is None or not self.rotation.rotated():
            return
        logger.info(
            "TLS material rotated; dropping pooled connections so the new "
            "certificate is presented.")
        self.session.close()
