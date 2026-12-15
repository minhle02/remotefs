import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from remotefilesystem.di._logger import get_logger

from ._core import TaskSpec
from ._scheduler import WorkerTaskScheduler
from ._worker import Worker


class TaskPool:
    """
    Schedule coroutine function running accross a pool of worker
    """
    def __init__(self, task_count : int = 16) -> None:
        assert task_count > 0
        self._logger = get_logger()
        self._scheduler = WorkerTaskScheduler()
        self._workers = [Worker(self._scheduler) for _ in range(task_count)]
        self._worker_tasks : list[asyncio.Task] = []
        self._stopped = False
        self._start()

    def _start(self):
        for worker in self._workers:
            self._worker_tasks.append(worker.run())

    async def submit(self, fn : Callable[..., Awaitable[Any]], *args : Any, **kwargs : Any) -> asyncio.Future:
        if self._stopped:
            raise RuntimeError("TaskPool is stopped, cannot submit new tasks")
        task = TaskSpec.create(fn, *args, **kwargs)
        await self._scheduler.add_task(task)
        return task.future

    async def stop(self) -> None:
        """
        Stop accepting tasks, cancel queued and running ones, wait for workers to exit.
        Safe to call more than once.
        """
        if self._stopped:
            return
        self._stopped = True
        self._scheduler.close()
        for task in self._worker_tasks:
            task.cancel()
        await asyncio.gather(*self._worker_tasks, return_exceptions=True)

    async def __aenter__(self) -> "TaskPool":
        return self

    async def __aexit__(self, *exc_info : object) -> None:
        await self.stop()
