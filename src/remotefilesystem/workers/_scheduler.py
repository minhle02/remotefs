import asyncio
import heapq
import itertools
from collections.abc import Hashable
from typing import Any

from ._core import TaskSpec


class _Entry:
    """A task in the heap. A dead entry stays in the heap and is skipped when popped."""

    __slots__ = ("priority", "sequence", "task", "key", "alive")

    def __init__(self, priority: Any, sequence: int, task: TaskSpec, key: Hashable | None) -> None:
        self.priority = priority
        self.sequence = sequence
        self.task = task
        self.key = key
        self.alive = True

    def __lt__(self, other: "_Entry") -> bool:
        return (self.priority, self.sequence) < (other.priority, other.sequence)


class WorkerTaskScheduler:
    '''
    Receiving tasks and dispatch to workers, lowest priority first.

    Tasks of equal priority run in the order they were added. A priority is
    anything comparable, but all tasks of one scheduler must use the same kind
    (all ints, or all tuples). A task added with a key can be moved forward
    with ``reprioritize`` while it waits.
    '''

    def __init__(self) -> None:
        self._heap: list[_Entry] = []
        self._by_key: dict[Hashable, _Entry] = {}
        self._sequence = itertools.count()
        self._ready = asyncio.Condition()
        self._closed = False

    async def add_task(self, task: TaskSpec, priority: Any = 0, key: Hashable | None = None) -> None:
        """
        Add task to the queue for workers to run
        """
        if self._closed:
            raise RuntimeError("Scheduler is closed, cannot accept new tasks")
        if key is not None and key in self._by_key:
            raise ValueError(f"a task with key {key!r} is already queued")
        self._push(task, priority, key)
        async with self._ready:
            self._ready.notify()

    def reprioritize(self, key: Hashable, priority: Any) -> bool:
        """
        Move the queued task with this key to ``priority``, if that is sooner.
        Return False if no task with this key is waiting (it started, finished,
        or was never added).
        """
        entry = self._by_key.get(key)
        if entry is None or entry.task.future.done():
            return False
        if priority < entry.priority:
            entry.alive = False
            self._push(entry.task, priority, key)
        return True

    async def next_task(self) -> TaskSpec:
        """
        Dispatch task to worker, wait until one is available
        """
        async with self._ready:
            while True:
                entry = self._pop()
                if entry is not None:
                    return entry.task
                await self._ready.wait()

    def close(self) -> None:
        """
        Reject new tasks and cancel the ones still waiting in the queue
        """
        self._closed = True
        for entry in self._heap:
            if entry.alive:
                entry.task.future.cancel()
        self._heap.clear()
        self._by_key.clear()

    def _push(self, task: TaskSpec, priority: Any, key: Hashable | None) -> None:
        entry = _Entry(priority, next(self._sequence), task, key)
        heapq.heappush(self._heap, entry)
        if key is not None:
            self._by_key[key] = entry

    def _pop(self) -> _Entry | None:
        while self._heap:
            entry = heapq.heappop(self._heap)
            if not entry.alive:
                continue
            entry.alive = False
            if entry.key is not None and self._by_key.get(entry.key) is entry:
                del self._by_key[entry.key]
            if entry.task.future.done():  # cancelled by the submitter before it started
                continue
            return entry
        return None
