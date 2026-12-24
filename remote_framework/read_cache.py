"""What a client keeps of the reads whose contract says how long they are good for.

::

    class Category(Resource, operations=['list', 'get'], cache=60):
        ...

``cache=60`` is the service saying that an answer sixty seconds old is as good as
a new one. The generated client then answers a repeated ``get`` or list from what
it read, without a request, until that time has passed.

**An answer goes only to whoever would have sent the same request.** What finds it
again is the whole request: the URL and its filters, the user and the tenant it
was made for, every header of the context, and the credential itself. Two users
never share one, and neither do two callers.

**A write through the same client drops everything it kept** when it ends, well or
badly, so what this process wrote it reads. What others write is seen
when the time passes, which is what the contract accepted.

It lives in the process and in one client. Nothing is told to HTTP caches on the
way: they know the URL and not the user.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

#: Bytes of answers one client keeps, unless its settings say otherwise.
DEFAULT_SIZE = 16 * 1024 * 1024

#: What an entry weighs besides its body.
_OVERHEAD = 512


@dataclass(frozen=True)
class Keep:
    """How a read uses the cache: for how many seconds its answer is good, and
    whether to ask again even if there is one."""

    seconds: float
    fresh: bool = False


class KeptResponse:
    """The part of a response the backends read, that can be read many times.

    The body as it came: each reading parses its own records, so changing one
    changes nobody else's.
    """

    status_code = 200
    is_redirect = False

    def __init__(self, response: Any) -> None:
        self.headers = {str(name).lower(): value for name, value in response.headers.items()}
        self.content: bytes = response.content
        self.url = str(response.url)

    @property
    def text(self) -> str:
        return self.content.decode('utf-8', 'replace')

    def json(self) -> Any:
        return json.loads(self.content)


def request_key(method: str, url: str, request: Mapping[str, Any],
                identity: Any) -> str | None:
    """What an answer is found by, or ``None`` for a request that cannot be told
    from another. A digest: the credential is in it."""
    if set(request) - {'params', 'headers', 'data'}:
        return None
    data = request.get('data') or b''
    whole = json.dumps([method, url, sorted((request.get('params') or {}).items()),
                        identity], default=repr)
    return hashlib.sha256(whole.encode() + b'\0' + bytes(data)).hexdigest()


class ReadCache:
    """Answers by request, the least recently used dropped first."""

    def __init__(self, size: int = DEFAULT_SIZE,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.size = size
        self._clock = clock
        self._kept: OrderedDict[str, tuple[float, KeptResponse]] = OrderedDict()
        self._held = 0
        self._writes = 0
        self._lock = threading.Lock()

    def begin(self) -> tuple[int, float]:
        """What :meth:`keep` needs to know of when a read started."""
        with self._lock:
            return self._writes, self._clock()

    def get(self, key: str) -> KeptResponse | None:
        with self._lock:
            entry = self._kept.get(key)
            if entry is None:
                return None
            if entry[0] <= self._clock():
                self._drop(key)
                return None
            self._kept.move_to_end(key)
            return entry[1]

    def keep(self, key: str, response: Any, seconds: float, began: tuple[int, float]) -> None:
        """Keep ``response``, unless a write came in between: it may have been read
        before it. Its age counts from when it was asked for."""
        writes, started = began
        kept = KeptResponse(response)
        with self._lock:
            if writes != self._writes or len(kept.content) + _OVERHEAD > self.size:
                return
            self._drop(key)
            self._kept[key] = started + seconds, kept
            self._held += len(kept.content) + _OVERHEAD
            while self._held > self.size:
                self._drop(next(iter(self._kept)))

    def clear(self) -> None:
        """Forget every answer, and those of the reads under way."""
        with self._lock:
            self._writes += 1
            self._kept.clear()
            self._held = 0

    def _drop(self, key: str) -> None:
        entry = self._kept.pop(key, None)
        if entry is not None:
            self._held -= len(entry[1].content) + _OVERHEAD


__all__ = ['DEFAULT_SIZE', 'Keep', 'KeptResponse', 'ReadCache', 'request_key']
