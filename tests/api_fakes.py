"""Fakes for the public API tests: a fetcher over the fixture files, an event recorder, and helpers."""

from __future__ import annotations

import asyncio
import multiprocessing
import sys
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from archive_fakes import remote_of
from remotefilesystem import (
    Completed,
    DownloadSettings,
    EntryCompleted,
    Event,
    Failed,
    Handle,
    RemoteFileSpec,
    RemoteFileSystem,
    Settings,
    TranscodeSettings,
)
from remotefilesystem.errors import FetchError
from remotefilesystem.spec import Part

CHUNK = 16 * 1024
SPAWN_SLOW = 3.0 if sys.platform == "win32" else 1.0     # a spawned process starts more slowly on Windows


def api_settings(**changes: Any) -> Settings:
    """Small chunks and quick retries, so a fixture of 250 KB is many chunks."""
    download = DownloadSettings(chunk_size=CHUNK, workers=4, backoff=0.01, free_space_margin=0,
                                read_timeout=30, progress_interval=0.05)
    return Settings(download=download, transcode=TranscodeSettings(workers=2), **changes)


def file_spec(mock_data: tuple[Path, dict], name: str, version: int = 1, **changes: Any) -> RemoteFileSpec:
    """A spec over the files of a generated remote file; a part's ``ref`` is its file on disk."""
    root = mock_data[0]
    entry = remote_of(mock_data, name)
    parts = tuple(Part(str(root / p["url"].lstrip("/")), p["size"], p["url"].rsplit("/", 1)[-1])
                  for p in entry["parts"])
    return RemoteFileSpec(id=name, version=version, parts=parts, size_in_bytes=entry["size"], **changes)


class FileFetcher:
    """A ``Fetcher`` over the files of a spec (a part's ``ref`` is a path). Counts what it is asked.

    - ``calls``: each ``(spec id, part, offset, length)``; ``ranges``: the ``(part, offset)`` of each.
    - ``hold(part)``: calls for that part wait until ``release(part)``.
    - ``errors``: raised by the next calls, in order. ``delay``: seconds each call takes.
    """

    def __init__(self, delay: float = 0.0) -> None:
        self.delay = delay
        self.calls: list[tuple[str, int, int, int]] = []
        self.errors: list[FetchError] = []
        self.closed = False
        self._held: dict[int, threading.Event] = {}
        self._lock = threading.Lock()

    def hold(self, part: int) -> None:
        self._held[part] = threading.Event()

    def release(self, part: int) -> None:
        self._held[part].set()

    def release_all(self) -> None:
        for event in self._held.values():
            event.set()

    @property
    def ranges(self) -> list[tuple[int, int]]:
        with self._lock:
            return [(part, offset) for _, part, offset, _ in self.calls]

    async def fetch(self, spec: RemoteFileSpec, part: int, offset: int, length: int) -> bytes:
        with self._lock:
            self.calls.append((spec.id, part, offset, length))
        held = self._held.get(part)
        while held is not None and not held.is_set():
            await asyncio.sleep(0.005)
        if self.delay:
            await asyncio.sleep(self.delay)
        with self._lock:
            if self.errors:
                raise self.errors.pop(0)
        with open(spec.parts[part].ref, "rb") as file:
            file.seek(offset)
            return file.read(length)

    async def aclose(self) -> None:
        self.closed = True


class EventRecorder:
    """Keeps every event it is called with, from any thread, and what each call saw.

    ``probes`` are locks of the library: at each call each is taken for a moment (a lock another
    thread holds for a moment is waited for; one this thread holds is not free, ever), and
    ``free`` says whether every one was free (R-EVT-4). ``threads`` are the threads that called.
    """

    def __init__(self, probes: list[threading.Lock] | None = None, delay: float = 0.0) -> None:
        self.probes = probes or []
        self.delay = delay
        self.events: list[Event] = []
        self.times: list[float] = []
        self.threads: list[int] = []
        self.free: list[bool] = []
        self._cond = threading.Condition()

    def __call__(self, event: Event) -> None:
        free = True
        for lock in self.probes:
            if lock.acquire(timeout=1.0):
                lock.release()
            else:
                free = False
        if self.delay:
            time.sleep(self.delay)
        with self._cond:
            self.events.append(event)
            self.times.append(time.monotonic())
            self.threads.append(threading.get_ident())
            self.free.append(free)
            self._cond.notify_all()

    def of(self, kind: type) -> list[Any]:
        with self._cond:
            return [e for e in self.events if isinstance(e, kind)]

    def snapshot(self) -> list[Event]:
        with self._cond:
            return list(self.events)

    def wait_for(self, kind: type, timeout: float = 30) -> Any:
        """The first event of ``kind``, once there is one."""
        deadline = time.monotonic() + timeout
        with self._cond:
            while True:
                for event in self.events:
                    if isinstance(event, kind):
                        return event
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AssertionError(f"no {kind.__name__} within {timeout} s")
                self._cond.wait(remaining)

    def wait_for_end(self, timeout: float = 30) -> Event:
        deadline = time.monotonic() + timeout
        with self._cond:
            while True:
                for event in self.events:
                    if isinstance(event, (Completed, Failed)):
                        return event
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AssertionError("no end event")
                self._cond.wait(remaining)


def story(handle: Handle) -> list[Event]:
    """Every event of the handle, from the first to the last."""
    return list(handle.events())


def kinds(events: list[Event]) -> list[str]:
    return [type(e).__name__ for e in events]


def leaf_paths(events: list[Event], kind: type) -> list[str]:
    return [getattr(e, "path") for e in events if isinstance(e, kind)]


def assert_story_in_order(events: list[Event]) -> None:
    """R-EVT-2: per path, added before its end; one end at most; the last event ends the story."""
    from remotefilesystem import EntryAdded, EntryCompleted, EntryFailed
    added: dict[str, int] = {}
    ended: set[str] = set()
    for i, event in enumerate(events):
        if isinstance(event, EntryAdded):
            assert event.path not in added, f"{event.path} added twice"
            added[event.path] = i
        elif isinstance(event, (EntryCompleted, EntryFailed)):
            assert event.path not in ended, f"{event.path} ended twice"
            ended.add(event.path)
            if isinstance(event, EntryCompleted):
                assert event.path in added and added[event.path] < i
    assert isinstance(events[-1], (Completed, Failed))
    assert sum(isinstance(e, (Completed, Failed)) for e in events) == 1


# --- another process ----------------------------------------------------------------------

_CTX = multiprocessing.get_context("spawn")


def _open_in_child(cache_root: str, spec: RemoteFileSpec, fetcher_kind: str, delay: float,
                   key: bytes | None, ready: Any, answers: Any) -> None:
    from archive_fakes import TestGcmDecryptor
    from remotefilesystem import HttpFetcher
    fetcher: Any = HttpFetcher() if fetcher_kind == "http" else FileFetcher(delay)
    events: list[Event] = []

    def hear(event: Event) -> None:
        events.append(event)
        ready.set()

    decryptor = TestGcmDecryptor(key) if key is not None else None
    with RemoteFileSystem(cache_root, fetcher, decryptor=decryptor, settings=api_settings()) as rfs:
        with rfs.open(spec, on_event=hear) as handle:
            outcome = handle.wait(60)
            told = list(handle.events())
            leaves = {p: handle.read(p) for p in leaf_paths(told, EntryCompleted)}
            answers.put((outcome.completed, kinds(told),
                         handle.status, len(leaves)))


@dataclass
class ChildOpen:
    """A process that opens ``spec`` on a cache root, builds it, and answers what it saw."""

    process: Any
    ready: Any
    answers: Any

    def started(self, timeout: float = 30 * SPAWN_SLOW) -> None:
        """Wait until the child has had its first event: it holds the writer lock by now."""
        assert self.ready.wait(timeout)

    def result(self, timeout: float = 60 * SPAWN_SLOW) -> tuple[bool, list[str], str, int]:
        try:
            return self.answers.get(timeout=timeout)
        finally:
            self.process.join(15 * SPAWN_SLOW)
            if self.process.is_alive():
                self.process.kill()
                self.process.join(5)


def open_in_child(cache_root: Path, spec: RemoteFileSpec, *, fetcher: str = "file",
                  delay: float = 0.0, key: bytes | None = None) -> ChildOpen:
    ready, answers = _CTX.Event(), _CTX.Queue()
    process = _CTX.Process(target=_open_in_child,
                           args=(str(cache_root), spec, fetcher, delay, key, ready, answers), daemon=True)
    process.start()
    return ChildOpen(process, ready, answers)


def wait_until(condition: Callable[[], bool], timeout: float = 10, what: str = "the condition") -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"{what} did not come true within {timeout} s")
        time.sleep(0.01)


def iterate(items: Iterator[Any]) -> list[Any]:
    return list(items)


def decryptor_for(mock_data: tuple[Path, dict]) -> Any:
    from archive_fakes import TestGcmDecryptor, file_key
    return TestGcmDecryptor(file_key(mock_data))


def sha256(data: bytes) -> str:
    import hashlib
    return hashlib.sha256(data).hexdigest()


def settle_sweep(rfs: RemoteFileSystem) -> None:
    """Wait for the sweep that ``open`` started, if it still runs."""
    sweeper = rfs._sweeper
    if sweeper is not None:
        sweeper.join(10)
        assert not sweeper.is_alive()
