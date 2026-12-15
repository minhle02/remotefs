"""``EventLedger``: the events of a run, in step across the two passes of a random-access run."""

from __future__ import annotations

import threading
from collections.abc import Callable

from remotefilesystem.events import (
    EntryAdded,
    EntryCompleted,
    EntryFailed,
    PartFailed,
    TranscodeEvent,
)


class EventLedger:
    """Sends each event once: a path is added once and ended once, a part fails once.

    The callback is called with no lock held.
    """

    def __init__(self, on_event: Callable[[TranscodeEvent], None]) -> None:
        self._on_event = on_event
        self._lock = threading.Lock()
        self._added: dict[str, None] = {}   # in the order of arrival
        self._ended: set[str] = set()
        self._parts: set[str] = set()

    def send(self, event: TranscodeEvent) -> None:
        with self._lock:
            if not self._accept(event):
                return
        self._on_event(event)

    def _accept(self, event: TranscodeEvent) -> bool:
        match event:
            case EntryAdded(path):
                if path in self._added or path in self._ended:
                    return False
                self._added[path] = None
            case EntryCompleted(path) | EntryFailed(path):
                if path in self._ended:
                    return False
                self._ended.add(path)
            case PartFailed(name):
                if name in self._parts:
                    return False
                self._parts.add(name)
        return True

    def close_open_entries(self, why: str) -> None:
        """``EntryFailed(path, why)`` for every path added and not ended."""
        with self._lock:
            open_paths = [path for path in self._added if path not in self._ended]
            self._ended.update(open_paths)
        for path in open_paths:
            self._on_event(EntryFailed(path, why))
