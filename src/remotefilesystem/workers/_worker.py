import asyncio
import uuid

import httpx

from remotefilesystem.di import get_logger

from ._scheduler import WorkerTaskScheduler


class Worker:
    def __init__(self, scheduler : WorkerTaskScheduler) -> None:
        self._logger = get_logger(__name__)
        self._scheduler = scheduler
        self._worker_id = str(uuid.uuid4())

    async def _handle(self) -> None:
        current = asyncio.current_task()
        try:
            while True:
                task = await self._scheduler.next_task()
                try:
                    await task.run()
                except asyncio.CancelledError:
                    # Cancelled from outside (pool stop): leave. Otherwise the job
                    # cancelled itself, its future is already cancelled, keep serving.
                    if current is not None and current.cancelling():
                        raise
        except asyncio.CancelledError:
            self._logger.debug(f"Worker {self._worker_id} is cancelled")
            raise

    def run(self) -> asyncio.Task:
        return asyncio.create_task(self._handle())
