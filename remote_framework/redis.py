"""Nonces and idempotency keys shared across processes, in Redis (``redis`` extra).

Behind several workers or replicas, the per-process stores stop working
quietly: a replayed request that lands on another process has never been seen
there, and a retried write that lands on another process runs again. These
stores keep both in Redis, so every process sees the same nonces and the same
answers::

    REMOTE_MODEL_REDIS_URL = EnvSecret("REDIS_URL")       # redis:// or rediss://
    REMOTE_MODEL_SIGNATURE_NONCE_STORE = "remote_framework.redis.RedisNonceStore"
    REMOTE_MODEL_IDEMPOTENCY_STORE = "remote_framework.redis.RedisIdempotencyStore"

With those three settings every door -- ``serve()``, ``contract_router``,
``wsgi_app``, ``asgi_app``, ``grpc_server`` -- and ``RemoteSignatureMiddleware``
use them, with no code change. Each store also takes ``url=`` or an existing
``client=``.

Both are the Django-cache stores over a four-call adapter, so the semantics
are the ones already tested there: ``SET NX EX`` claims a nonce or a key in
one atomic step. Values are JSON, never pickle: whoever can write to Redis
must not be able to make this process run code.

A store that cannot reach Redis **fails closed**: the request is refused with
:class:`SharedStoreUnavailable`, never served without replay protection or run
twice. The URL, which usually carries a password, never appears in an error.
"""
from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, cast

from .exceptions import ConfigurationError
from .handler import HandlerError
from .idempotency import DjangoCacheIdempotencyStore
from .signing import DjangoCacheNonceStore

if TYPE_CHECKING:
    import redis

#: Seconds to connect to Redis, and to wait for one answer. A nonce check sits
#: in front of every signed request: a Redis that hangs must not hang them all.
DEFAULT_TIMEOUT = 2.0


class SharedStoreUnavailable(HandlerError):
    """A 503: Redis did not answer, so the request is refused rather than served
    unprotected. Every door answers it as one, signature check included."""

    status = 503
    dependency = True     # Redis is down, not this service (P-19)


def redis_client(url: str | None = None, timeout: float = DEFAULT_TIMEOUT) -> redis.Redis:
    """A ``redis.Redis`` for ``url``, or for ``REMOTE_MODEL_REDIS_URL``."""
    try:
        import redis
    except ImportError as error:
        raise ConfigurationError(
            "The Redis stores need the redis package, which is not installed. Install "
            "the extra: pip install 'remote-framework[redis]'.") from error
    if url is None:
        from .config import SETTINGS
        url = SETTINGS.get_value('REMOTE_MODEL_REDIS_URL')
    if not url:
        raise ConfigurationError(
            'A Redis store has no URL: set REMOTE_MODEL_REDIS_URL (a secret reference '
            'such as EnvSecret("REDIS_URL") keeps the password out of settings), or pass '
            'url= or client=. Without it, replay protection and idempotency would have '
            'nowhere shared to live.')
    if not str(url).startswith(('redis://', 'rediss://', 'unix://')):
        # Say what the scheme should be without echoing the URL, which may hold
        # a password.
        raise ConfigurationError(
            'REMOTE_MODEL_REDIS_URL must start with redis://, rediss:// (TLS) or unix://.')
    return redis.Redis.from_url(str(url), socket_timeout=timeout,
                                socket_connect_timeout=timeout)


class RedisCache:
    """The four calls the shared stores make (``add``, ``get``, ``set``,
    ``delete``), over a ``redis.Redis``."""

    def __init__(self, client: redis.Redis) -> None:
        self.redis = client

    def _call(self, operation: str, *args: Any, **kwargs: Any) -> Any:
        import redis
        try:
            return getattr(self.redis, operation)(*args, **kwargs)
        except redis.RedisError as error:
            # The class of the error, never its text: a connection error can
            # repeat the URL it failed to reach.
            raise SharedStoreUnavailable(
                f'Redis did not answer ({type(error).__name__}), so the request is refused: '
                f'without the shared store a replay could be accepted or a write run '
                f'twice.') from None

    def add(self, key: str, value: Any, timeout: float) -> bool:
        # SET NX EX: claims the key in one atomic step, or fails if it exists.
        return bool(self._call('set', key, json.dumps(value), nx=True,
                               ex=max(1, int(timeout))))

    def get(self, key: str) -> Any:
        raw = self._call('get', key)
        return None if raw is None else json.loads(raw)

    def set(self, key: str, value: Any, timeout: float) -> None:
        self._call('set', key, json.dumps(value), ex=max(1, int(timeout)))

    def delete(self, key: str) -> None:
        self._call('delete', key)


def key_prefix(kind: str) -> str:
    """``<REMOTE_MODEL_REDIS_PREFIX>:<kind>:``, what the keys of one store start with."""
    from .config import SETTINGS
    namespace = str(SETTINGS.get_value('REMOTE_MODEL_REDIS_PREFIX', 'remote_framework')
                    or 'remote_framework').rstrip(':')
    return f'{namespace}:{kind}:'


class RedisNonceStore(DjangoCacheNonceStore):
    """Replay protection every process shares.

    Keys start with ``prefix``, by default ``<REMOTE_MODEL_REDIS_PREFIX>:nonce:``.
    """

    def __init__(self, url: str | None = None, client: redis.Redis | None = None,
                 prefix: str | None = None) -> None:
        super().__init__(prefix=prefix if prefix is not None else key_prefix('nonce'),
                         cache=RedisCache(client or redis_client(url)))

    def ready(self) -> bool:
        """Whether its Redis answers (ADR-048)."""
        return bool(cast('RedisCache', self.cache)._call('ping'))


class RedisIdempotencyStore(DjangoCacheIdempotencyStore):
    """Answers to keyed writes, which every process shares.

    Keys start with ``prefix``, by default
    ``<REMOTE_MODEL_REDIS_PREFIX>:idempotency:``.
    """

    def __init__(self, url: str | None = None, client: redis.Redis | None = None,
                 prefix: str | None = None, **kwargs: Any) -> None:
        super().__init__(prefix=prefix if prefix is not None else key_prefix('idempotency'),
                         cache=RedisCache(client or redis_client(url)), **kwargs)

    def ready(self) -> bool:
        """Whether its Redis answers (ADR-048)."""
        return bool(cast('RedisCache', self.cache)._call('ping'))


class RedisUndoJournal:
    """The undos serving hooks record (``undo_later``), where every process and
    ``remote reconcile`` see them: one Redis hash, ``<REMOTE_MODEL_REDIS_PREFIX>:undo``.

    Name it in ``REMOTE_MODEL_UNDO_JOURNAL``. A Redis that does not answer
    refuses the request before the step is taken (P-13, ADR-041).
    """

    def __init__(self, url: str | None = None, client: redis.Redis | None = None,
                 key: str | None = None) -> None:
        self.cache = RedisCache(client or redis_client(url))
        self.key = key if key is not None else key_prefix('undo').rstrip(':')

    def ready(self) -> bool:
        """Whether its Redis answers (ADR-048)."""
        return bool(self.cache._call('ping'))

    def add(self, entry_id: str, data: dict[str, Any]) -> None:
        self.cache._call('hset', self.key, entry_id, json.dumps(data))

    def update(self, entry_id: str, data: dict[str, Any]) -> None:
        # Only an entry still there: one another process just undid stays gone.
        if self.cache._call('hexists', self.key, entry_id):
            self.cache._call('hset', self.key, entry_id, json.dumps(data))

    def remove(self, entry_id: str) -> None:
        self.cache._call('hdel', self.key, entry_id)

    def pending(self) -> dict[str, dict[str, Any]]:
        raw = self.cache._call('hgetall', self.key) or {}
        return {(k.decode() if isinstance(k, bytes) else k): json.loads(v)
                for k, v in raw.items()}
