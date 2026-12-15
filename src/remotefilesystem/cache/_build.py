"""``VersionBuild``: one process builds a version; ``DbLeafStore``: its leaves, in the database."""

from __future__ import annotations

import os
import threading
from collections.abc import Callable
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, BinaryIO

from remotefilesystem.events import EntryFailed, PartFailed, TranscodeEvent

from ._db import Database
from ._events import Fail, Finish
from ._machine import StateMachine
from ._names import disk_path, long_path, safe_join
from ._oslock import FileLock

if TYPE_CHECKING:
    from ._remote import RemoteCache


class DbLeafStore:
    """The phase 03 ``LeafStore`` over ``store/<disk path>.zst`` and the ``entries`` table.

    A leaf is written whole, then recorded: the rename comes first, then the row.
    """

    def __init__(self, db: Database, version: int, store_dir: Path, clock: Callable[[], float]) -> None:
        self._db = db
        self._version = version
        self._dir = store_dir
        self._clock = clock
        self._lock = threading.Lock()
        self._complete = {row.path for row in db.complete_entries(version)}

    def _target(self, path: str) -> Path:
        return safe_join(self._dir, f"{disk_path(path)}.zst")

    def _part(self, path: str) -> Path:
        target = self._target(path)
        return target.with_name(target.name + ".part")

    def is_complete(self, path: str) -> bool:
        with self._lock:
            return path in self._complete

    def open_leaf(self, path: str) -> BinaryIO:
        part = self._part(path)
        self._db.upsert_entry(self._version, path, "writing", self._clock())
        with self._lock:
            self._complete.discard(path)
        long_path(part.parent).mkdir(parents=True, exist_ok=True)
        return open(long_path(part), "wb")

    def commit(self, path: str, size: int) -> None:
        target = self._target(path)
        os.replace(long_path(self._part(path)), long_path(target))
        self._db.upsert_entry(self._version, path, "complete", self._clock(), size=size,
                              stored_size=long_path(target).stat().st_size)
        with self._lock:
            self._complete.add(path)

    def discard(self, path: str) -> None:
        long_path(self._part(path)).unlink(missing_ok=True)
        long_path(self._target(path)).unlink(missing_ok=True)
        with self._lock:
            self._complete.discard(path)
        row = self._db.entry(self._version, path)
        if row is not None and row.state != "failed":
            self._db.delete_entry(self._version, path)


class VersionBuild:
    """A version being built, with the writer lock held until ``close``.

    Closed with neither ``finish`` nor ``fail``, the version stays ``building`` and
    the next ``begin`` resumes it.
    """

    def __init__(self, remote: RemoteCache, machine: StateMachine, lock: FileLock,
                 resumed: bool) -> None:
        self.version = machine.context.version
        self.resumed = resumed
        self._remote = remote
        self._machine = machine
        self._lock = lock
        folder = remote.version_folder(self.version)
        self.download_dir = folder / "download"
        self.spool_dir = folder / "spool"
        self.store = DbLeafStore(remote.db, self.version, folder / "store", remote.settings.clock)

    def record(self, event: TranscodeEvent) -> None:
        """Keep what the store does not know: failed entries and parts. Safe from any thread."""
        db, version = self._remote.db, self.version
        if isinstance(event, EntryFailed):
            db.upsert_entry(version, event.path, "failed", self._remote.settings.clock(), why=event.why)
        elif isinstance(event, PartFailed):
            db.add_failed_part(version, event.name, event.why)

    def finish(self) -> None:
        self._machine.dispatch(Finish())

    def fail(self, why: str) -> None:
        self._machine.dispatch(Fail(why))

    def close(self) -> None:
        self._machine.context.release_lease()
        self._remote.writer_released(self._lock)

    def __enter__(self) -> VersionBuild:
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None,
                 tb: TracebackType | None) -> None:
        self.close()
