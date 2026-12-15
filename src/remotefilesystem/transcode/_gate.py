"""``Gate``: a leaf completes only once its bytes are trusted (R-TX-8e)."""

from __future__ import annotations

import threading
from collections.abc import Callable

from remotefilesystem.events import EntryCompleted, TranscodeEvent

from ._store import LeafStore


class Gate:
    """Commits a finished leaf at once, or keeps it until ``open``.

    Held, ``complete`` keeps ``(path, size)`` and the ``.part`` file stays.
    ``open`` commits what was kept and lets later leaves through;
    ``discard_all`` discards what was kept, and every later leaf too (no event:
    the next pass decides them). One lock inside; the store and the event
    callback are called outside it.
    """

    def __init__(self, store: LeafStore, send: Callable[[TranscodeEvent], None]) -> None:
        self._store = store
        self._send = send
        self._lock = threading.Lock()
        self._mode = "open"             # open, held or discarding
        self._kept: list[tuple[str, int]] = []
        self.committed = 0

    @property
    def held(self) -> bool:
        return self._mode == "held"

    def hold(self) -> None:
        with self._lock:
            self._mode = "held"

    def complete(self, path: str, size: int) -> None:
        with self._lock:
            mode = self._mode
            if mode == "held":
                self._kept.append((path, size))
        if mode == "open":
            self._commit(path, size)
        elif mode == "discarding":
            self._store.discard(path)

    def open(self) -> None:
        with self._lock:
            kept, self._kept = self._kept, []
            self._mode = "open"
        for path, size in kept:
            self._commit(path, size)

    def discard_all(self) -> None:
        with self._lock:
            kept, self._kept = self._kept, []
            self._mode = "discarding"
        for path, _ in kept:
            self._store.discard(path)

    def _commit(self, path: str, size: int) -> None:
        self._store.commit(path, size)
        with self._lock:
            self.committed += 1
        self._send(EntryCompleted(path))
