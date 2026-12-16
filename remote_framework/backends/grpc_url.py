"""Whether a URL is a gRPC one, without importing grpcio.

``client()`` decides between HTTP and gRPC from a service's URL; that decision
must not need the ``[grpc]`` extra installed when the answer is HTTP.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from urllib.parse import urlsplit, urlunsplit

if TYPE_CHECKING:
    from typing import TypeGuard

#: The gRPC schemes, and the HTTP scheme each is validated as: the security
#: profile's rules about plaintext apply to grpc:// as they do to http://.
SCHEMES = {'grpc': 'http', 'grpcs': 'https'}


def is_grpc_url(url: str | None) -> TypeGuard[str]:
    return urlsplit(url or '').scheme in SCHEMES


def http_equivalent(url: str) -> str:
    """``grpcs://host:port`` as ``https://host:port``; any other URL unchanged."""
    parts = urlsplit(url)
    if parts.scheme not in SCHEMES:
        return url
    return urlunsplit((SCHEMES[parts.scheme],) + tuple(parts[1:]))
