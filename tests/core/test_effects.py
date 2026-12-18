"""The two drivers of the server's effects: in a thread, and on an event loop (ADR-045)."""
import asyncio
import contextvars
import functools
import threading

import pytest

from remote_framework.effects import Call, Resume, Wait, is_async, on_loop, run_async, run_blocking
from remote_framework.exceptions import ConfigurationError

ON_THE_LOOP = contextvars.ContextVar('on_the_loop', default='unset')


def plain(x):
    return x + 1


async def awaited(x):
    await asyncio.sleep(0)
    return x * 10


def asks(*effects):
    """An operation that asks for each effect in turn and answers what it got."""
    got = []
    for effect in effects:
        got.append((yield effect))
    return got


class TestTellingWhatIsAsync:
    def test_a_coroutine_function_and_an_async_generator_function_are(self):
        async def gen():
            yield 1
        assert is_async(awaited) and is_async(gen)

    def test_a_plain_function_a_method_and_a_lambda_are_not(self):
        class Store:
            def get(self, pk):
                return pk
        assert not any(is_async(f) for f in (plain, Store().get, lambda: 1, None))

    def test_a_partial_of_a_coroutine_function_is(self):
        assert is_async(functools.partial(awaited, 1))

    def test_an_object_whose_call_is_a_coroutine_is(self):
        class Hook:
            async def __call__(self, values):
                return values
        assert is_async(Hook())
        assert not is_async(type('Plain', (), {'__call__': lambda self: 1})())


class TestInAThread:
    def test_each_effect_is_performed_and_its_answer_sent_back(self):
        assert run_blocking(asks(Call(plain, 1), Call(plain, x=4))) == [2, 5]

    def test_a_failure_is_raised_inside_the_operation_where_it_asked(self):
        def operation():
            try:
                yield Call(int, 'not a number')
            except ValueError:
                return 'handled'
        assert run_blocking(operation()) == 'handled'

    def test_a_coroutine_is_refused_and_closed_not_left_unawaited(self, recwarn):
        with pytest.raises(ConfigurationError, match='asgi_app'):
            run_blocking(asks(Call(awaited, 1)))
        assert not [w for w in recwarn if 'never awaited' in str(w.message)]

    def test_an_async_generator_is_refused(self):
        async def hook():
            yield 1
        with pytest.raises(ConfigurationError, match='hook'):
            run_blocking(asks(Resume(hook())))

    def test_a_generator_is_moved_on_and_its_end_answered_with_its_value(self):
        def hook():
            got = yield 'values'
            assert got == 'written'
            return 'done'
        produced = hook()
        assert run_blocking(asks(Resume(produced), Resume(produced, 'send', 'written'))) \
            == [(True, 'values'), (False, 'done')]

    def test_a_wait_sleeps_with_the_function_it_carries(self):
        slept = []
        run_blocking(asks(Wait(0.5, slept.append)))
        assert slept == [0.5]

    def test_it_is_not_on_a_loop_even_inside_one(self):
        async def main():
            return run_blocking(asks(Call(on_loop)))
        assert asyncio.run(main()) == [False]

    def test_anything_else_is_no_effect(self):
        with pytest.raises(TypeError, match='no effect'):
            run_blocking(asks('send this'))


class TestOnALoop:
    def test_a_coroutine_function_is_awaited_on_the_loop(self):
        loop_thread = []

        async def where():
            loop_thread.append(threading.get_ident())
            return threading.get_ident()

        async def main():
            got = await run_async(asks(Call(where), Call(awaited, 2)))
            return got, threading.get_ident()
        (thread, tenfold), main_thread = asyncio.run(main())
        assert thread == main_thread and tenfold == 20

    def test_a_plain_function_runs_in_another_thread_with_the_context(self):
        def where():
            return threading.get_ident(), ON_THE_LOOP.get(), on_loop()

        async def main():
            ON_THE_LOOP.set('carried')
            got = await run_async(asks(Call(where)))
            return got[0], threading.get_ident()
        (thread, value, flagged), loop_thread = asyncio.run(main())
        assert thread != loop_thread and value == 'carried' and flagged

    def test_run_sync_is_what_reaches_the_thread(self):
        used = []

        async def run_sync(call):
            used.append(call)
            return call()

        async def main():
            return await run_async(asks(Call(plain, 1)), run_sync=run_sync)
        assert asyncio.run(main()) == [2] and len(used) == 1

    def test_a_plain_function_returning_an_awaitable_has_it_awaited(self):
        def gives():
            return awaited(3)

        async def main():
            return await run_async(asks(Call(gives)))
        assert asyncio.run(main()) == [30]

    def test_an_async_generator_is_moved_on_and_its_end_answered(self):
        async def hook():
            got = yield 'values'
            assert got == 'written'
        produced = hook()

        async def main():
            return await run_async(asks(Resume(produced), Resume(produced, 'send', 'written')))
        assert asyncio.run(main()) == [(True, 'values'), (False, None)]

    def test_a_failure_thrown_into_an_async_generator_comes_back_the_same(self):
        boom = RuntimeError('write failed')

        async def hook():
            yield 'values'

        def operation():
            produced = hook()
            yield Resume(produced)
            try:
                yield Resume(produced, 'throw', boom)
            except RuntimeError as raised:
                return raised is boom

        async def main():
            return await run_async(operation())
        assert asyncio.run(main()) is True

    def test_a_plain_generator_is_moved_on_in_a_thread(self):
        def hook():
            yield threading.get_ident()

        async def main():
            got = await run_async(asks(Resume(hook())))
            return got[0], threading.get_ident()
        (going, thread), loop_thread = asyncio.run(main())
        assert going and thread != loop_thread

    def test_a_wait_awaits_and_does_not_block_the_loop(self):
        slept = []

        async def main():
            await run_async(asks(Wait(0.01, slept.append)))
        asyncio.run(main())
        assert slept == []      # asyncio.sleep, not the thread's sleep

    def test_the_mark_of_the_loop_is_gone_once_it_returns(self):
        async def main():
            await run_async(asks(Call(plain, 1)))
            return on_loop()
        assert asyncio.run(main()) is False
