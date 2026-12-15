import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from remotefilesystem.di._logger import get_logger

@dataclass
class TaskSpec:
    fn : Callable[..., Awaitable[Any]]
    args : tuple[Any, ...] = field(default_factory=tuple)
    kwargs : dict[Any, Any] = field(default_factory=dict)
    future : asyncio.Future = field(default_factory=lambda: asyncio.get_event_loop().create_future())

    @classmethod
    def create(cls, fn : Callable[..., Awaitable[Any]], *args : Any, **kwargs : dict[Any, Any]) -> "TaskSpec":
        return cls(fn=fn, args=args, kwargs=kwargs)

    async def run(self) -> None:
        """
        Run the job and resolve its future. A CancelledError is propagated after the
        future is cancelled, the caller (the worker) decides whether it must stop.
        """
        if self.future.done():  # cancelled by the submitter before it started
            return
        try:
            result = await self.fn(*self.args, **self.kwargs)
            if not self.future.done():
                self.future.set_result(result)
        except asyncio.CancelledError:
            self.future.cancel()
            raise
        except Exception as exc:
            if not self.future.done():
                self.future.set_exception(exc)
