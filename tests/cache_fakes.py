"""Fakes for the store tests: a clock, a context that records, and locks held by other processes."""

from __future__ import annotations

import multiprocessing
import os
import sys
import time
from collections.abc import Callable
from multiprocessing.synchronize import Event as MpEvent
from pathlib import Path
from typing import Any

from remotefilesystem.cache._context import VersionContext
from remotefilesystem.cache._events import Event
from remotefilesystem.cache._oslock import FileLock

DAY = 86400.0
# A spawned process starts more slowly on Windows (it imports the library again): wait longer for it.
SPAWN_SLOW = 3.0 if sys.platform == "win32" else 1.0


class FakeClock:
    """A clock that tests set: ``advance(days=...)``."""

    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, days: float = 0, seconds: float = 0) -> None:
        self.now += days * DAY + seconds


class FakeVersionContext(VersionContext):
    """A ``VersionContext`` that does nothing but write down what it was asked, in order.

    - ``calls``: ``(method, *args)`` for each call; ``posted``: events given to ``post``.
    - ``lease_free``: what ``try_take_lease_exclusive`` gives (True once held).
    - ``folder_deletes``: what ``delete_folder`` gives.
    - ``saved``: the state name ``saved_state`` gives.
    - ``forward``: if True, ``post`` also reaches the machine this is attached to.
    """

    def __init__(self, version: int = 1, *, lease_free: bool = True, folder_deletes: bool = True,
                 saved: str | None = None, forward: bool = True, now: float = 5.0) -> None:
        self.version = version
        self.why = None
        self.lease_free = lease_free
        self.folder_deletes = folder_deletes
        self.saved = saved
        self.forward = forward
        self.now = now
        self.calls: list[tuple] = []
        self.posted: list[Event] = []
        self.holding = False
        self._dispatch: Callable[[Event], None] | None = None
        import logging
        self.log = logging.getLogger("fake-context")

    @property
    def folder(self) -> Path:
        raise AssertionError("a state must not touch the folder")

    def names(self) -> list[str]:
        return [call[0] for call in self.calls]

    def clock(self) -> float:
        return self.now

    def post(self, event: Event) -> None:
        self.calls.append(("post", event))
        self.posted.append(event)
        if self.forward and self._dispatch is not None:
            self._dispatch(event)

    def saved_state(self) -> str | None:
        return self.saved

    def save_state(self, name: str, why: str | None = None, completed: float | None = None) -> None:
        self.calls.append(("save_state", name, why) if completed is None
                          else ("save_state", name, why, completed))

    def delete_rows(self) -> None:
        self.calls.append(("delete_rows",))

    def delete_lease_file(self) -> None:
        self.calls.append(("delete_lease_file",))

    def make_folders(self) -> None:
        self.calls.append(("make_folders",))

    def clean_for_resume(self) -> None:
        self.calls.append(("clean_for_resume",))

    def delete_download_and_spool(self) -> None:
        self.calls.append(("delete_download_and_spool",))

    def delete_folder(self) -> bool:
        self.calls.append(("delete_folder",))
        return self.folder_deletes

    def try_take_lease_exclusive(self) -> bool:
        self.calls.append(("try_take_lease_exclusive",))
        if self.holding:
            return True
        self.holding = self.lease_free
        return self.lease_free

    def release_lease(self) -> None:
        self.calls.append(("release_lease",))
        self.holding = False

    def supersede_older(self) -> None:
        self.calls.append(("supersede_older",))


# --- locks held by other processes ---------------------------------------------------------

_CTX = multiprocessing.get_context("spawn")


def _hold(path: str, shared: bool, ready: MpEvent, stop: MpEvent, die: bool) -> None:
    lock = FileLock(Path(path))
    if not lock.acquire(shared, 10):
        return
    ready.set()
    if die:
        os._exit(0)                      # the lock goes with the process
    stop.wait(30)


class HeldLock:
    """A lock held by another process, until ``release`` (or the end of a ``with``)."""

    def __init__(self, path: Path, shared: bool, die: bool = False) -> None:
        self._ready, self._stop = _CTX.Event(), _CTX.Event()
        self.process = _CTX.Process(target=_hold, args=(str(path), shared, self._ready, self._stop, die),
                                    daemon=True)
        self.process.start()
        if not self._ready.wait(20 * SPAWN_SLOW):
            self.release()
            raise RuntimeError("the other process did not get the lock")

    def release(self) -> None:
        self._stop.set()
        self.process.join(10 * SPAWN_SLOW)
        if self.process.is_alive():
            self.process.kill()
            self.process.join(5)

    def __enter__(self) -> HeldLock:
        return self

    def __exit__(self, *_: object) -> None:
        self.release()


def hold_lock_in_subprocess(path: Path, shared: bool) -> HeldLock:
    return HeldLock(path, shared)


def lock_held_by_a_process_that_dies(path: Path, shared: bool = False) -> HeldLock:
    """A process takes the lock and exits at once; returns once it has exited."""
    held = HeldLock(path, shared, die=True)
    held.process.join(10 * SPAWN_SLOW)
    return held


def _begin(folder: str, version: int, timeout: float, answers: Any) -> None:
    from remotefilesystem.cache import CacheSettings, RemoteCache
    from remotefilesystem.errors import Busy
    started = time.monotonic()
    remote = RemoteCache(Path(folder), CacheSettings(lock_timeout=timeout))
    try:
        build = remote.begin(version)
    except Busy as error:
        answers.put(("busy", time.monotonic() - started, str(error)))
        return
    answers.put(("began", time.monotonic() - started, build.resumed))
    build.close()
    remote.close()


def begin_in_subprocess(folder: Path, version: int, timeout: float) -> tuple[str, float, Any]:
    """``RemoteCache.begin`` in another process: ``("busy", seconds, message)`` or ``("began", seconds, resumed)``."""
    answers = _CTX.Queue()
    process = _CTX.Process(target=_begin, args=(str(folder), version, timeout, answers), daemon=True)
    process.start()
    try:
        return answers.get(timeout=30 * SPAWN_SLOW)
    finally:
        process.join(10 * SPAWN_SLOW)
        if process.is_alive():
            process.kill()
