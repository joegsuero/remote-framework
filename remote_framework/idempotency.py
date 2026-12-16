"""Where a server remembers the writes it already answered (task 7.1, ADR-028).

A client that retries a ``POST`` after a timeout sends the same
``Idempotency-Key`` again; it does so because it cannot know whether the
first one landed. The key is only a promise if the server keeps it: the
first request runs, its answer is kept, and every repeat gets that answer
without running again. Without this, a retried reservation reserves twice.

A store answers three questions about a scoped key, atomically:

``begin(key, fingerprint)``
    ``('new', None)`` -- nobody has it; it is now this request's, for a lease.
    ``('done', result)`` -- answered before: ``result`` is the answer.
    ``('running', None)`` -- another request holds it right now.
    ``('reused', None)`` -- it was used for a different request body.

``finish(key, fingerprint, result)``
    The answer to give every repeat, for ``ttl`` seconds.

``abandon(key)``
    The request failed: the next one with the key runs again.

**The default store is per process**, as the nonce store is: behind several
workers a repeat landing on another worker runs again. Pass
``idempotency=DjangoCacheIdempotencyStore()`` (Redis, Memcached) to every door
where that matters.
"""

from __future__ import annotations

import copy
import threading
import time
from collections.abc import Callable
from typing import Any

from .handler import HandlerError

#: How long an answer is kept for repeats: a day, as the IETF draft suggests.
DEFAULT_TTL = 24 * 3600

#: How long a key stays held by a request still running. A process that dies
#: mid-request would otherwise leave the key refused until the answer's TTL.
DEFAULT_LEASE = 60


class IdempotencyStoreFull(HandlerError):
    """A 503: the store holds as many answers as it may, and takes no new key."""

    status = 503


def store_for(option: Any) -> Any:
    """A door's ``idempotency=``: ``True`` for the store
    ``REMOTE_MODEL_IDEMPOTENCY_STORE`` names, else this process's own; ``False``
    for none; or a store."""
    if option is True:
        from .config import instance_from_setting
        return (instance_from_setting('REMOTE_MODEL_IDEMPOTENCY_STORE')
                or MemoryIdempotencyStore())
    if option is False or option is None:
        return None
    if not all(callable(getattr(option, name, None)) for name in ('begin', 'finish', 'abandon')):
        raise TypeError(f'idempotency= takes True, False or a store with begin(), finish() '
                        f'and abandon(), not {option!r}')
    return option


class MemoryIdempotencyStore:
    """Answers kept in this process, bounded and pruned."""

    def __init__(self, ttl: float = DEFAULT_TTL, lease: float = DEFAULT_LEASE,
                 max_entries: int = 100_000,
                 clock: Callable[[], float] | None = None) -> None:
        self.ttl = ttl
        self.lease = lease
        self._entries: dict[str, tuple[float, str, str, Any]] = {}
        self._lock = threading.Lock()
        self._max_entries = max_entries
        self._clock = clock or time.monotonic

    def begin(self, key: str, fingerprint: str) -> tuple[str, Any]:
        now = self._clock()
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None and entry[0] <= now:
                entry = None
            if entry is None:
                self._prune(now)
                if len(self._entries) >= self._max_entries:
                    # Forgetting the oldest answer would let its repeat run
                    # again: refusing to take more is the safe direction, and
                    # a client that gets an error retries later.
                    raise IdempotencyStoreFull(
                        f'{len(self._entries)} idempotency keys kept, the most this '
                        f'store holds. Raise max_entries, shorten ttl, or use a '
                        f'shared store (DjangoCacheIdempotencyStore)')
                self._entries[key] = (now + self.lease, fingerprint, 'running', None)
                return 'new', None
            _expires, kept, state, result = entry
            if kept != fingerprint:
                return 'reused', None
            if state == 'running':
                return 'running', None
            return 'done', copy.deepcopy(result)

    def finish(self, key: str, fingerprint: str, result: Any) -> None:
        with self._lock:
            self._entries[key] = (self._clock() + self.ttl, fingerprint, 'done',
                                  copy.deepcopy(result))

    def abandon(self, key: str) -> None:
        with self._lock:
            self._entries.pop(key, None)

    def _prune(self, now: float) -> None:
        for key in [k for k, entry in self._entries.items() if entry[0] <= now]:
            del self._entries[key]


class DjangoCacheIdempotencyStore:
    """Answers shared across processes, through Django's cache.

    ``cache.add`` claims a key in one atomic step, which is the question
    ``begin`` asks. As with :class:`~remote_framework.signing.DjangoCacheNonceStore`,
    it is only as shared as the cache: LocMemCache is per process.
    """

    def __init__(self, prefix: str = 'remote_framework:idempotency:', cache: Any = None,
                 ttl: float = DEFAULT_TTL, lease: float = DEFAULT_LEASE) -> None:
        self.prefix = prefix
        self.ttl = ttl
        self.lease = lease
        self._cache = cache

    @property
    def cache(self) -> Any:
        if self._cache is not None:
            return self._cache
        from django.core.cache import cache
        return cache

    def begin(self, key: str, fingerprint: str) -> tuple[str, Any]:
        name = self.prefix + key
        for _ in range(2):
            if self.cache.add(name, ('running', fingerprint, None), self.lease):
                return 'new', None
            entry = self.cache.get(name)
            if entry is None:
                continue        # expired between add and get: claim it again
            state, kept, result = entry
            if kept != fingerprint:
                return 'reused', None
            return ('running', None) if state == 'running' else ('done', result)
        return 'running', None

    def finish(self, key: str, fingerprint: str, result: Any) -> None:
        self.cache.set(self.prefix + key, ('done', fingerprint, result), self.ttl)

    def abandon(self, key: str) -> None:
        self.cache.delete(self.prefix + key)


__all__ = ['DEFAULT_LEASE', 'DEFAULT_TTL', 'DjangoCacheIdempotencyStore',
           'IdempotencyStoreFull', 'MemoryIdempotencyStore', 'store_for']
