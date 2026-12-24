"""How many requests each caller may make, so that one cannot take the service
from the others.

::

    REMOTE_MODEL_RATE_LIMITS = "100/s"                                   # each caller
    REMOTE_MODEL_RATE_LIMITS = {"*": "100/s", "reports": "300/m"}        # and one of its own

A caller is the identity a door verified -- the key that signed, the service of
a token, the user DRF authenticated -- and never a header or an address. Those
that nobody identified share one limit. What goes over it is answered 429 with
``Retry-After``, before the body is looked at or the database asked, and the
client raises it as :class:`~remote_framework.exceptions.RemoteRateLimited`.

``100/s`` lets a hundred requests in at once and then one every ten
milliseconds: a burst is served, and a caller is never let in twice as much by
falling on both sides of a second.

**The count is per process and door by default.** With
``REMOTE_MODEL_RATE_LIMIT_STORE`` naming
:class:`remote_framework.redis.RedisRateLimitStore`, every worker counts together.
"""

from __future__ import annotations

import dataclasses
import re
import threading
import time
from collections.abc import Callable, Mapping
from typing import Any

from .context import current_caller
from .effects import Call, Operation, is_async
from .exceptions import ConfigurationError
from .handler import HandlerError

#: Seconds in each period a limit may name.
PERIODS = {'s': 1, 'm': 60, 'h': 3600, 'd': 86400}

#: Every caller without a limit of its own.
ANYONE = '*'

_LIMIT = re.compile(r'\s*(\d+)\s*/\s*([smhd])\s*')


#: The part of one request's share forgiven to rounding.
SLACK = 0.01


class RateLimited(HandlerError):
    """A 429: the caller made more requests than this service takes from it."""

    status = 429

    def __init__(self, message: str, retry_after: float) -> None:
        super().__init__(message)
        self.retry_after = retry_after


@dataclasses.dataclass(frozen=True)
class Limit:
    """``count`` requests every ``period`` seconds."""

    count: int
    period: int
    text: str

    @classmethod
    def read(cls, text: object, whose: str) -> Limit:
        match = _LIMIT.fullmatch(text) if isinstance(text, str) else None
        if match is None or int(match.group(1)) < 1:
            raise ConfigurationError(
                f'the rate limit of {whose} is {text!r}: it is a number of requests, at '
                f'least 1, and a period of s, m, h or d, such as "100/s" or "5000/h"')
        return cls(int(match.group(1)), PERIODS[match.group(2)],
                   f'{int(match.group(1))}/{match.group(2)}')


class MemoryRateLimitStore:
    """The count of this process.

    One moment is kept for each caller: when what it has already used would be
    paid off at its steady pace. That is all the algorithm needs (GCRA, a token
    bucket without the tokens), so nothing has to be added up or cleaned at the
    end of a period.
    """

    #: Answers without waiting for anything, so it is asked on the event loop.
    instant = True

    def __init__(self, clock: Callable[[], float] | None = None,
                 max_entries: int = 10_000) -> None:
        self._clock = clock or time.monotonic
        self._paid: dict[str, float] = {}
        self._lock = threading.Lock()
        self._max_entries = max_entries

    def take(self, key: str, count: int, period: float) -> float:
        """Count one request of ``key``: 0 if it may go in, else the seconds
        after which the next one may, and it was not counted."""
        now = self._clock()
        with self._lock:
            paid = max(self._paid.get(key, now), now)
            wait = paid - now - (period - period / count)
            if wait > SLACK * period / count:
                return wait
            if key not in self._paid and len(self._paid) >= self._max_entries:
                # What is paid off already is what an unknown caller starts with.
                self._paid = {k: at for k, at in self._paid.items() if at > now}
            self._paid[key] = paid + period / count
            return 0.0


class Limiter:
    """The limits of one served contract."""

    def __init__(self, service: str, limits: Mapping[str, Limit], store: Any) -> None:
        self.service, self.limits, self.store = service, dict(limits), store

    @property
    def asynchronous(self) -> bool:
        return is_async(self.store.take)

    def admit(self) -> Operation[None]:
        """Count this request for the current caller, or refuse it."""
        caller = current_caller()
        name = caller if caller is not None and caller in self.limits else ANYONE
        limit = self.limits.get(name)
        if limit is None:
            return
        # Whoever has no name has a key no caller can have.
        key = f'{self.service}:{"-" if caller is None else "=" + caller}'
        if getattr(self.store, 'instant', False):
            wait = self.store.take(key, limit.count, limit.period)
        else:
            wait = yield Call(self.store.take, key, limit.count, limit.period)
        if wait > 0:
            from .observability import REFUSED_METRIC, count
            count(REFUSED_METRIC, {'reason': 'rate'})
            who = 'callers without an identity, together,' if caller is None else repr(caller)
            raise RateLimited(f'{self.service} takes {limit.text} from {who} and this is '
                              f'more. Try again in {wait:.2g} s.', retry_after=wait)


def read_limits(option: Any) -> dict[str, Limit]:
    """The limit of each caller, from the setting's two forms."""
    if isinstance(option, str):
        option = {ANYONE: option}
    if not isinstance(option, Mapping):
        raise ConfigurationError(
            f'rate limits are a text such as "100/s", or a limit for each caller, '
            f'{{"*": "100/s", "reports": "300/m"}}, not {option!r}')
    return {str(name): Limit.read(text, 'any other caller' if name == ANYONE else repr(name))
            for name, text in option.items()}


def limiter_for(service: str, option: Any) -> Limiter | None:
    """A door's ``limits=``: ``True`` for what ``REMOTE_MODEL_RATE_LIMITS`` says,
    ``False`` for none, or the limits themselves, written as in the setting."""
    from .config import SETTINGS, instance_from_setting
    if option is True:
        option = SETTINGS.get_value('REMOTE_MODEL_RATE_LIMITS')
    if option is None or option is False or option == '' or option == {}:
        return None
    limits = read_limits(option)
    store = instance_from_setting('REMOTE_MODEL_RATE_LIMIT_STORE') or MemoryRateLimitStore()
    if not callable(getattr(store, 'take', None)):
        raise ConfigurationError(f'REMOTE_MODEL_RATE_LIMIT_STORE names {type(store).__name__}, '
                                 f'which has no take(key, count, period)')
    return Limiter(service, limits, store)


__all__ = ['Limit', 'Limiter', 'MemoryRateLimitStore', 'RateLimited', 'limiter_for',
           'read_limits']
