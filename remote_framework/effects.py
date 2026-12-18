"""What the server does, written once, run with a thread or with an event loop.

The handler (:mod:`remote_framework.handler`) and the app
(:mod:`remote_framework.serving`) are written as generators that **ask** for
their side effects instead of performing them -- the client's request policy
already works this way (:mod:`remote_framework.pipeline`, ADR-010) -- and a
driver here performs them:

- :class:`Call` -- "call this, and give me what it returns": a store's
  ``get``, a hook, an action, the idempotency store, ``authenticate``.
- :class:`Resume` -- "move this hook's generator on": a hook written as a
  generator, plain or ``async``, wraps the write.
- :class:`Wait` -- the pause after a lost race, the wait for a repeat's answer.

:func:`run_blocking` performs them in the calling thread: what WSGI, Flask,
DRF and gRPC serve with, and what ``handler.create(...)`` is. A coroutine is
refused there, loudly: nothing could await it.

:func:`run_async` performs them on an event loop: a coroutine function is
awaited, and everything synchronous -- a Django store, a ``requests`` call in
a hook -- runs in a thread, one call at a time, so it never stops the loop.
The rules a request is served by are the same generator in both, so the
synchronous and the asynchronous server cannot drift apart. ADR-045 has the
reasoning.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import inspect
from collections.abc import Awaitable, Callable, Generator
from typing import Any, TypeVar, Union, cast

from .exceptions import ConfigurationError

_T = TypeVar('_T')


class Call:
    """Ask for ``function(*args, **kwargs)``; the answer is what it returns."""

    __slots__ = ('function', 'args', 'kwargs')

    def __init__(self, function: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
        self.function, self.args, self.kwargs = function, args, kwargs


class Resume:
    """Ask to move a hook's generator on: ``how`` is ``'next'``, ``'send'`` or ``'throw'``.

    The answer is ``(True, what it yielded)``, or ``(False, what it returned)``
    once it ended. Plain and ``async`` generators alike.
    """

    __slots__ = ('generator', 'how', 'value')

    def __init__(self, generator: Any, how: str = 'next', value: Any = None) -> None:
        self.generator, self.how, self.value = generator, how, value


class Wait:
    """Ask for a pause of ``seconds``. ``sleep`` is what a thread sleeps with."""

    __slots__ = ('seconds', 'sleep')

    def __init__(self, seconds: float, sleep: Callable[[float], Any]) -> None:
        self.seconds, self.sleep = seconds, sleep


Effect = Union[Call, Resume, Wait]

#: What an operation of the server is: a generator of effects ending in its answer.
Operation = Generator[Effect, Any, _T]


#: Set while :func:`run_async` serves: what runs inside -- on the loop or in
#: one of its threads, which copy the context -- can tell a coroutine of its
#: own would be awaited.
_ON_LOOP: contextvars.ContextVar[bool] = contextvars.ContextVar(
    'remote_framework_on_loop', default=False)


def on_loop() -> bool:
    """Whether the request being served here is served on an event loop."""
    return _ON_LOOP.get()


def is_async(function: Any) -> bool:
    """Whether calling ``function`` gives something to await or to iterate with ``async for``."""
    if inspect.iscoroutinefunction(function) or inspect.isasyncgenfunction(function):
        return True
    while isinstance(function, functools.partial):
        function = function.func
    if inspect.iscoroutinefunction(function) or inspect.isasyncgenfunction(function):
        return True
    if not callable(function) or inspect.isfunction(function) or inspect.ismethod(function):
        return False
    # An instance whose __call__ is a coroutine function: a class-based hook.
    call = type(function).__call__
    return inspect.iscoroutinefunction(call) or inspect.isasyncgenfunction(call)


def _name(function: Any) -> str:
    return getattr(function, '__qualname__', None) or type(function).__name__


def _refused(what: str) -> ConfigurationError:
    return ConfigurationError(
        f'{what} is asynchronous, and this request is served without an event loop, '
        f'so nothing could await it. Serve the contract with asgi_app() or '
        f'contract_router(), or await the handler\'s async methods (acreate, aact...); '
        f'or make it a plain function (ADR-045)')


def _step(generator: Any, how: str, value: Any) -> tuple[bool, Any]:
    """One move of a plain generator, StopIteration turned into ``(False, value)``.

    Caught here, not by the caller: a StopIteration that crosses a thread's
    future or a generator's frame becomes a RuntimeError on the way.
    """
    try:
        if how == 'throw':
            return True, generator.throw(value)
        if how == 'send':
            return True, generator.send(value)
        return True, next(generator)
    except StopIteration as stop:
        return False, stop.value


def _perform(effect: Effect) -> Any:
    if isinstance(effect, Call):
        result = effect.function(*effect.args, **effect.kwargs)
        if inspect.isawaitable(result):
            if inspect.iscoroutine(result):
                result.close()      # never awaited: no "was never awaited" warning
            raise _refused(_name(effect.function))
        return result
    if isinstance(effect, Resume):
        if inspect.isasyncgen(effect.generator):
            raise _refused(f'the hook {_name(effect.generator)}')
        return _step(effect.generator, effect.how, effect.value)
    if isinstance(effect, Wait):
        effect.sleep(effect.seconds)
        return None
    raise TypeError(f'the server asked for {effect!r}, which is no effect')


def _drive(operation: Generator[Effect, Any, _T], perform: Callable[[Effect], Any]) -> _T:
    answer: Any = None
    failure: BaseException | None = None
    while True:
        try:
            effect = operation.throw(failure) if failure is not None \
                else operation.send(answer)
        except StopIteration as stop:
            return cast('_T', stop.value)
        answer, failure = None, None
        try:
            answer = perform(effect)
        except BaseException as error:
            failure = error


def run_blocking(operation: Generator[Effect, Any, _T]) -> _T:
    """Serve ``operation`` in this thread: every effect performed as it is asked for."""
    # Not on a loop, even when called from a thread of one: a coroutine asked
    # for here could not be awaited.
    token = _ON_LOOP.set(False)
    try:
        return _drive(operation, _perform)
    finally:
        operation.close()
        _ON_LOOP.reset(token)


#: How a synchronous call reaches a thread: ``asyncio.to_thread``'s signature.
RunSync = Callable[[Callable[[], Any]], Awaitable[Any]]


async def _to_thread(call: Callable[[], _T]) -> _T:
    # asyncio.to_thread copies the context into the thread: the deadline,
    # the caller and the attempt id are there, as they are on the loop.
    return await asyncio.to_thread(call)


async def _perform_async(effect: Effect, run_sync: RunSync) -> Any:
    if isinstance(effect, Call):
        function = effect.function
        if is_async(function):
            result = function(*effect.args, **effect.kwargs)
        else:
            result = await run_sync(functools.partial(function, *effect.args,
                                                      **effect.kwargs))
        if inspect.isawaitable(result):
            result = await result
        return result
    if isinstance(effect, Resume):
        generator = effect.generator
        if not inspect.isasyncgen(generator):
            return await run_sync(functools.partial(_step, generator, effect.how,
                                                    effect.value))
        try:
            if effect.how == 'throw':
                return True, await generator.athrow(effect.value)
            if effect.how == 'send':
                return True, await generator.asend(effect.value)
            return True, await generator.__anext__()
        except StopAsyncIteration:
            return False, None
    if isinstance(effect, Wait):
        await asyncio.sleep(effect.seconds)
        return None
    raise TypeError(f'the server asked for {effect!r}, which is no effect')


async def run_async(operation: Generator[Effect, Any, _T],
                    run_sync: RunSync | None = None) -> _T:
    """Serve ``operation`` on the running loop: coroutines awaited, the rest in a thread.

    ``run_sync`` takes a function of no arguments and returns an awaitable of
    its result, as ``asyncio.to_thread`` does; asgiref's ``sync_to_async``
    with ``thread_sensitive=True`` is what a Django store wants.
    """
    run = run_sync or _to_thread
    answer: Any = None
    failure: BaseException | None = None
    token = _ON_LOOP.set(True)
    try:
        while True:
            try:
                effect = operation.throw(failure) if failure is not None \
                    else operation.send(answer)
            except StopIteration as stop:
                return cast('_T', stop.value)
            answer, failure = None, None
            try:
                answer = await _perform_async(effect, run)
            except BaseException as error:
                failure = error
    finally:
        operation.close()
        _ON_LOOP.reset(token)


__all__ = ['Call', 'Effect', 'Operation', 'Resume', 'Wait', 'is_async', 'on_loop', 'run_async',
           'run_blocking']
