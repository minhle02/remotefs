"""``LeafIndex``: which leaves of a build are stored, so a reader can wait for one (R-API-3)."""

from __future__ import annotations

import threading
import time
from typing import Literal

from ._bus import EventBus
from .errors import EntryNotFound, EntryUnavailable, LeafTimeout
from .events import Completed, EntryAdded, EntryCompleted, EntryFailed, Event, Failed

LeafState = Literal["added", "complete", "failed"]


class LeafIndex:
    """The state of each path, from the events of a bus. Safe from any thread."""

    def __init__(self, remote_id: str = "") -> None:
        self._id = remote_id
        self._cond = threading.Condition()
        self._state: dict[str, tuple[LeafState, str]] = {}
        self._ended = False
        self._why: str | None = None

    @classmethod
    def from_bus(cls, bus: EventBus, remote_id: str = "") -> LeafIndex:
        """An index fed by ``bus``: the history first, then every event."""
        index = cls(remote_id)
        bus.listen(index.on_event)
        return index

    def on_event(self, event: Event) -> None:
        with self._cond:
            match event:
                case EntryAdded(path):
                    if path not in self._state:
                        self._state[path] = ("added", "")
                case EntryCompleted(path):
                    self._state[path] = ("complete", "")
                case EntryFailed(path, why):
                    self._state[path] = ("failed", why)
                case Completed():
                    self._finish(None)
                case Failed(why):
                    self._finish(why)
                case _:
                    return
            self._cond.notify_all()

    def finished(self, why: str | None) -> None:
        """The build ended (with ``why`` if it did not complete): wake every waiter."""
        with self._cond:
            self._finish(why)
            self._cond.notify_all()

    def _finish(self, why: str | None) -> None:
        if not self._ended:
            self._ended = True
            self._why = why

    def wait(self, path: str, timeout: float | None = None) -> LeafState:
        """Return once ``path`` is complete.

        ``EntryUnavailable`` if it failed or the build ended before it was stored,
        ``EntryNotFound`` if the build ended and never saw it, ``LeafTimeout`` after ``timeout`` seconds.
        """
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._cond:
            while True:
                known = self._state.get(path)
                if known is not None and known[0] == "complete":
                    return "complete"
                if known is not None and known[0] == "failed":
                    raise EntryUnavailable(path, known[1], self._id)
                if self._ended:
                    if known is None and self._why is None:
                        raise EntryNotFound(path, self._id)
                    raise EntryUnavailable(path, self._why or "the build ended before it was stored",
                                           self._id)
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    raise LeafTimeout(path, timeout or 0)
                self._cond.wait(remaining)
