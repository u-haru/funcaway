"""Steps through async generators from code that is not async."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
import os
import threading
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
from concurrent.futures import Future
from typing import Any


async def _task(agen: AsyncGenerator, todo: asyncio.Queue) -> None:
    """Runs all steps, because task groups and timeouts around a `yield` must end in the task they began in."""
    failed: BaseException | None = None
    while True:
        try:
            step, out = await todo.get()
        except asyncio.CancelledError as e:  # by a task group or timeout that is open in the generator
            try:
                await agen.athrow(e)
                failed = RuntimeError("generator didn't stop after it was cancelled")
            except StopAsyncIteration:
                pass
            except BaseException as error:
                failed = error  # for whoever asks for the next step
            continue
        if step is None:
            return
        try:
            if failed:
                error, failed = failed, None
                raise error
            out.set_result(await step())
        except BaseException as error:
            out.set_exception(error)


def steps(agen: AsyncGenerator) -> Generator:
    """The same as a plain generator.

    It gets an event loop in a thread of its own, so that what it started goes on while it waits at a `yield`, and
    so that it can be used from any thread, even one that runs another event loop.
    """
    loop, todo, pid = asyncio.new_event_loop(), asyncio.Queue(), os.getpid()
    waiting: Future = Future()
    context = contextvars.copy_context()

    def run():
        error = None
        try:
            with asyncio.Runner(loop_factory=lambda: loop) as runner:
                runner.run(_task(agen, todo), context=context)
        except BaseException as e:  # sys.exit() in some task
            error = e
        if not waiting.done():
            waiting.set_exception(RuntimeError(f"the event loop ended: {error!r}"))

    def do(step: Callable[[], Awaitable]) -> Any:
        nonlocal waiting
        out = waiting = Future()
        loop.call_soon_threadsafe(todo.put_nowait, (step, out))  # an error if the loop has ended
        return out.result()

    threading.Thread(target=run, daemon=True).start()
    step: Callable[[], Awaitable] = agen.__anext__
    try:
        while True:
            try:
                value = do(step)
            except StopAsyncIteration:
                return
            try:
                yield value
                step = agen.__anext__
            except GeneratorExit:
                if os.getpid() == pid:
                    do(agen.aclose)
                raise
            except BaseException as e:
                if os.getpid() != pid:
                    raise
                step = functools.partial(agen.athrow, e)
            if os.getpid() != pid:  # a forked child has no such thread, and leaves its parent's alone
                return
    finally:
        if os.getpid() == pid:
            with contextlib.suppress(RuntimeError):  # it has ended already
                loop.call_soon_threadsafe(todo.put_nowait, (None, None))
