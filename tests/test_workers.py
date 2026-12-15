import asyncio
import math
import random
import sys

import pytest

from remotefilesystem.workers import TaskPool


async def test_worker_pool_spawn_workers():
    pool = TaskPool()

    worker_ids = list(dict.fromkeys([worker._worker_id for worker in pool._workers]))
    assert len(pool._worker_tasks) == len(pool._workers)
    assert len(pool._workers) == len(worker_ids)

@pytest.fixture
async def simple_task_inputs() -> list[tuple[int, float]]:
    """
    Return: tuple of value, sleep time
    """
    return [
        (random.randint(5, 10), random.uniform(0.1, 0.2)) for _ in range(20)
    ]

async def test_worker_pool_run_concurrent_coroutine_functions(simple_task_inputs):
    pool = TaskPool()
    results : list[asyncio.Future] = []

    async def _simple_handler(addition_val : list[int], value : int, sleep_time : float) -> None:
        assert len(addition_val) == 1
        await asyncio.sleep(sleep_time)
        addition_val[0] += value

    start_time = asyncio.get_event_loop().time()
    addition_val : list[int] = [0]
    for input in simple_task_inputs:
        results.append(await pool.submit(_simple_handler, addition_val, value=input[0], sleep_time=input[1]))
    await asyncio.gather(*results)
    end_time = asyncio.get_event_loop().time()

    assert addition_val[0] == sum([i[0] for i in simple_task_inputs])

    max_time_allow = max([i[1] for i in simple_task_inputs]) * math.ceil(len(simple_task_inputs) / float(len(pool._workers))) + 0.1
    assert end_time - start_time <= max_time_allow


# --- cancellation and shutdown -------------------------------------------------

async def _never_finishes() -> None:
    await asyncio.sleep(10)

async def _raises_cancelled() -> None:
    raise asyncio.CancelledError

async def _returns_one() -> int:
    return 1

async def _wait_done(future: asyncio.Future, timeout: float = 1.0) -> None:
    """Fail the test instead of hanging when a future is never resolved."""
    done, _ = await asyncio.wait([future], timeout=timeout)
    assert done, "future was never resolved"

@pytest.fixture
async def pool():
    pool = TaskPool(task_count=1)
    yield pool
    await pool.stop()

async def test_job_raising_cancelled_error_cancels_its_future(pool):
    future = await pool.submit(_raises_cancelled)
    await _wait_done(future)
    assert future.cancelled()

async def test_worker_survives_job_raising_cancelled_error(pool):
    await _wait_done(await pool.submit(_raises_cancelled))
    next_future = await pool.submit(_returns_one)
    await _wait_done(next_future)
    assert next_future.result() == 1

async def test_job_exception_reaches_future(pool):
    async def fail() -> None:
        raise ValueError("boom")
    future = await pool.submit(fail)
    await _wait_done(future)
    with pytest.raises(ValueError, match="boom"):
        future.result()

async def test_stop_cancels_running_job(pool):
    future = await pool.submit(_never_finishes)
    await asyncio.sleep(0.05)  # let the worker pick it up
    await pool.stop()
    await _wait_done(future)
    assert future.cancelled()

async def test_stop_cancels_queued_jobs(pool):
    running = await pool.submit(_never_finishes)
    queued = await pool.submit(_never_finishes)
    await asyncio.sleep(0.05)
    await pool.stop()
    await _wait_done(running)
    await _wait_done(queued)
    assert queued.cancelled()

async def test_submit_after_stop_raises(pool):
    await pool.stop()
    with pytest.raises(RuntimeError):
        await pool.submit(_returns_one)

async def test_stop_right_after_creation_does_not_raise():
    pool = TaskPool(task_count=2)
    await pool.stop()

async def test_stop_is_idempotent(pool):
    await pool.stop()
    await pool.stop()

async def test_pool_works_as_async_context_manager():
    async with TaskPool(task_count=1) as pool:
        future = await pool.submit(_returns_one)
        assert await future == 1
    with pytest.raises(RuntimeError):
        await pool.submit(_returns_one)
