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
use them, with no code change. ``REMOTE_MODEL_RATE_LIMIT_STORE =
"remote_framework.redis.RedisRateLimitStore"`` counts each caller's requests
there too. Each store also takes ``url=`` or an existing
``client=``.

Both are the Django-cache stores over a four-call adapter, so the semantics
are the ones already tested there: ``SET NX EX`` claims a nonce or a key in
one atomic step. Values are JSON, never pickle: whoever can write to Redis
must not be able to make this process run code.

A store that cannot reach Redis **fails closed**: the request is refused with
:class:`SharedStoreUnavailable`, never served without replay protection or run
twice. The exceptions are the rate limits, which go on per process, since refusing
everybody is what a limit is there to prevent, and who uses what is deprecated,
which waits. The URL, which usually carries a password, never appears in an error.
"""
from __future__ import annotations

import json
import logging
import time
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, cast

from .exceptions import ConfigurationError
from .handler import HandlerError
from .idempotency import DjangoCacheIdempotencyStore
from .limits import SLACK, MemoryRateLimitStore
from .signing import DjangoCacheNonceStore

if TYPE_CHECKING:
    import redis

logger = logging.getLogger(__name__)

#: Seconds to connect to Redis, and to wait for one answer. A nonce check sits
#: in front of every signed request: a Redis that hangs must not hang them all.
DEFAULT_TIMEOUT = 2.0


class SharedStoreUnavailable(HandlerError):
    """A 503: Redis did not answer, so the request is refused rather than served
    unprotected. Every door answers it as one, signature check included."""

    status = 503
    dependency = True     # Redis is down, not this service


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
        """Whether its Redis answers."""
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
        """Whether its Redis answers."""
        return bool(cast('RedisCache', self.cache)._call('ping'))


class RedisRateLimitStore:
    """The requests of each caller, counted by every process together.

    Keys start with ``prefix``, by default ``<REMOTE_MODEL_REDIS_PREFIX>:limit:``.
    One script reads and writes the count, by the clock of Redis, so two workers
    never let in the same request twice and their own clocks do not matter.

    **A Redis that does not answer limits nobody out.** Each process goes on with
    its own count, says so in the log, and asks Redis again in a few seconds.
    """

    #: As :class:`~remote_framework.limits.MemoryRateLimitStore`, in Redis.
    SCRIPT = f"""
local time = redis.call('TIME')
local now = time[1] + time[2] / 1000000
local count, period = tonumber(ARGV[1]), tonumber(ARGV[2])
local paid = math.max(tonumber(redis.call('GET', KEYS[1]) or now), now)
local wait = paid - now - (period - period / count)
if wait > {SLACK} * period / count then return tostring(wait) end
paid = paid + period / count
redis.call('SET', KEYS[1], string.format('%.6f', paid), 'PX', math.ceil((paid - now) * 1000))
return '0'
"""

    #: Seconds before asking again a Redis that did not answer.
    PAUSE = 5.0

    def __init__(self, url: str | None = None, client: redis.Redis | None = None,
                 prefix: str | None = None) -> None:
        self.prefix = prefix if prefix is not None else key_prefix('limit')
        self.cache = RedisCache(client or redis_client(url))
        self.alone = MemoryRateLimitStore()
        self._away_until = 0.0

    def take(self, key: str, count: int, period: float) -> float:
        if time.monotonic() >= self._away_until:
            try:
                return float(self.cache._call('eval', self.SCRIPT, 1, self.prefix + key,
                                              count, period))
            except SharedStoreUnavailable:
                self._away_until = time.monotonic() + self.PAUSE
                logger.warning('Redis did not answer: this process limits its callers by '
                               'its own count for the next %d s', self.PAUSE)
        return self.alone.take(key, count, period)


class RedisUsageStore:
    """Who uses what the contracts are retiring, in one table for every process:
    one Redis hash for each service and version, ``<REMOTE_MODEL_REDIS_PREFIX>:usage:<name>``.

    Name it in ``REMOTE_MODEL_USAGE_STORE``, in the service and wherever
    ``remote contract usage`` runs. A Redis that does not answer refuses
    nothing: what was noted waits in the process (:mod:`remote_framework.usage`).
    """

    #: Seconds after the last note before a table goes: long after anybody would
    #: ask, and not for ever once the service is gone.
    KEPT = 400 * 86400

    def __init__(self, url: str | None = None, client: redis.Redis | None = None,
                 prefix: str | None = None) -> None:
        self.prefix = prefix if prefix is not None else key_prefix('usage')
        self.cache = RedisCache(client or redis_client(url))

    def record(self, service: str, seen: Mapping[tuple[str, str, str], float],
               since: Mapping[tuple[str, str, str], float]) -> None:
        key = self.prefix + service
        if seen:
            self.cache._call('hset', key, mapping={
                json.dumps(row): when for row, when in seen.items()})
        for row, when in since.items():
            self.cache._call('hsetnx', key, json.dumps(row), when)
        self.cache._call('expire', key, self.KEPT)

    def read(self, service: str) -> dict[tuple[str, str, str], float]:
        raw = self.cache._call('hgetall', self.prefix + service) or {}
        return {tuple(json.loads(row)): float(when) for row, when in raw.items()}


class RedisUndoJournal:
    """The undos serving hooks record (``undo_later``), where every process and
    ``remote reconcile`` see them: one Redis hash, ``<REMOTE_MODEL_REDIS_PREFIX>:undo``.

    Name it in ``REMOTE_MODEL_UNDO_JOURNAL``. A Redis that does not answer
    refuses the request before the step is taken.
    """

    def __init__(self, url: str | None = None, client: redis.Redis | None = None,
                 key: str | None = None) -> None:
        self.cache = RedisCache(client or redis_client(url))
        self.key = key if key is not None else key_prefix('undo').rstrip(':')

    def ready(self) -> bool:
        """Whether its Redis answers."""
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
