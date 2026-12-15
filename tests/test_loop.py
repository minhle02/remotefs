"""The event loop thread."""

from __future__ import annotations

import asyncio

import pytest

from remotefilesystem._loop import LoopThread


async def _add(a: int, b: int) -> int:
    await asyncio.sleep(0)
    return a + b


async def _boom() -> None:
    raise ValueError("boom")


def test_call_gives_the_result_and_raises_the_error():
    with LoopThread() as loop:
        assert loop.call(_add(1, 2)) == 3
        with pytest.raises(ValueError, match="boom"):
            loop.call(_boom())


def test_call_with_a_timeout_cancels_the_coroutine():
    cancelled = []

    async def slow() -> None:
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    with LoopThread() as loop:
        with pytest.raises(TimeoutError):
            loop.call(slow(), timeout=0.05)
        loop.call(asyncio.sleep(0.05))
        assert cancelled == [True]


def test_waiting_from_the_loop_thread_is_refused():
    with LoopThread() as loop:
        async def inner() -> None:
            with pytest.raises(RuntimeError):
                loop.run(_add(1, 1))
        loop.call(inner())


def test_stop_cancels_what_runs_and_is_safe_twice():
    loop = LoopThread()
    future = loop.run(asyncio.sleep(10))
    loop.stop()
    loop.stop()
    assert future.cancelled()
    with pytest.raises(RuntimeError):
        loop.run(_add(1, 1))
