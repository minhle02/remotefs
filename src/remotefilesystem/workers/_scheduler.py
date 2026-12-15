import asyncio

from ._core import TaskSpec


class WorkerTaskScheduler:
    '''
    Receiving tasks and dispatch to workers
    '''

    def __init__(self) -> None:
        self._queue : asyncio.Queue[TaskSpec] = asyncio.Queue()
        self._closed = False

    async def add_task(self, task : TaskSpec) -> None:
        """
        Add task to the queue for workers to run
        """
        if self._closed:
            raise RuntimeError("Scheduler is closed, cannot accept new tasks")
        await self._queue.put(task)

    async def next_task(self) -> TaskSpec:
        """
        Dispatch task to worker, wait until one is available
        """
        return await self._queue.get()

    def close(self) -> None:
        """
        Reject new tasks and cancel the ones still waiting in the queue
        """
        self._closed = True
        while not self._queue.empty():
            self._queue.get_nowait().future.cancel()
