"""``CacheRoot`` and ``RemoteCache``: the home of each remote file on disk (R-CACHE-1 to R-CACHE-3)."""

from __future__ import annotations

import logging
import re
import shutil
import threading
from pathlib import Path

from remotefilesystem.errors import Busy, InvalidTransition
from remotefilesystem.spec import RemoteFileSpec

from ._build import VersionBuild
from ._context import VersionContext
from ._db import Database, DatabaseDamaged, EntryRow, PartRow, VersionInfo
from ._events import Begin, Event, Lease as LeaseEvent
from ._lease import Lease
from ._machine import StateMachine
from ._names import disk_path, long_path, remote_folder_name, safe_join
from ._oslock import FileLock, unlink_retry
from ._retention import SweepReport, sweep_remote
from ._settings import CacheSettings
from ._states import Absent

log = logging.getLogger("remotefilesystem.cache")

DB_NAME = ".rfs-cache.sqlite3"
LOCK_NAME = ".rfs-cache.lock"
_VERSION_FOLDER = re.compile(r"v\d+")


class RemoteCache:
    """The folder of one remote file: its database, its versions, their leases."""

    def __init__(self, folder: Path, settings: CacheSettings = CacheSettings()) -> None:
        self.folder = Path(folder)
        self.settings = settings
        self._db: Database | None = None
        self._retired: list[Database] = []
        self._db_lock = threading.RLock()
        self._writer_held = False
        self._touched: dict[tuple[str, int, str], float] = {}
        self._touch_lock = threading.Lock()

    # --- the files --------------------------------------------------------------------

    def version_folder(self, version: int) -> Path:
        return self.folder / f"v{version}"

    def lease_path(self, version: int) -> Path:
        return self.folder / f"v{version}.lease"

    def leaf_path(self, version: int, path: str) -> Path:
        return safe_join(self.version_folder(version) / "store", f"{disk_path(path)}.zst")

    def plain_path(self, version: int, path: str, make_parents: bool = True) -> Path:
        target = safe_join(self.version_folder(version) / "plain", disk_path(path))
        if make_parents:
            long_path(target.parent).mkdir(parents=True, exist_ok=True)
        return target

    # --- the database -----------------------------------------------------------------

    @property
    def db(self) -> Database:
        with self._db_lock:
            if self._db is None:
                self.folder.mkdir(parents=True, exist_ok=True)
                try:
                    self._db = Database.open(self.folder / DB_NAME)
                except DatabaseDamaged:
                    self._db = self._rebuild()
            return self._db

    def _rebuild(self) -> Database:
        """The database is damaged: make it again, empty, under the writer lock (§3.2)."""
        lock: FileLock | None = None
        if not self._writer_held:
            lock = FileLock(self.folder / LOCK_NAME)
            if not lock.acquire(shared=False, timeout=0):
                raise Busy(f"{self.folder.name} is damaged and being repaired by another process")
        try:
            log.warning("the database of a remote file is damaged and is made again")
            self._close_retired()              # Windows deletes no file this process still has open
            for suffix in ("", "-wal", "-shm"):
                unlink_retry(self.folder / f"{DB_NAME}{suffix}")
            database = Database.open(self.folder / DB_NAME)
            for child in self.folder.iterdir():
                if child.is_dir() and _VERSION_FOLDER.fullmatch(child.name):
                    version = int(child.name[1:])
                    held = FileLock(self.lease_path(version))
                    if held.acquire(shared=False, timeout=0):
                        try:
                            shutil.rmtree(long_path(child), ignore_errors=True)
                            held.remove()
                        finally:
                            held.release()
            return database
        finally:
            if lock is not None:
                lock.release()

    def _close_retired(self) -> None:
        """Close the databases a thread may still hold: the file is damaged, so they are not to be trusted."""
        with self._db_lock:
            retired, self._retired = self._retired, []
            for database in retired:
                database.close()

    def _reopen(self) -> None:
        """Open the database again. A thread that holds the old one keeps a working connection:
        it is closed with ``close``, not here."""
        with self._db_lock:
            if self._db is not None:
                self._retired.append(self._db)
                self._db = None
            self.db

    def close(self) -> None:
        with self._db_lock:
            for database in [*self._retired, *([self._db] if self._db is not None else [])]:
                database.close()
            self._retired = []
            self._db = None

    # --- what there is ----------------------------------------------------------------

    def serving(self) -> int | None:
        """The newest complete version."""
        return self.db.serving()

    def state(self, version: int) -> VersionInfo | None:
        return self.db.version_row(version)

    def entries(self, version: int) -> list[EntryRow]:
        return self.db.entries(version)

    def failed_parts(self, version: int) -> list[PartRow]:
        return self.db.failed_parts(version)

    def has_plain(self, version: int, path: str) -> bool:
        """True if the database says a plain copy of the leaf was made (``plain_access`` is set)."""
        row = self.db.entry(version, path)
        return row is not None and row.plain_access is not None

    def touch(self, version: int, path: str) -> None:
        """Note a read of a leaf: its last access and the version's (R-API-6)."""
        now = self.settings.clock()
        if self._recent("leaf", version, path, now):
            return
        self.db.touch_entry(version, path, now)

    def touch_plain(self, version: int, path: str) -> None:
        now = self.settings.clock()
        if self._recent("plain", version, path, now):
            return
        self.db.touch_plain(version, path, now)

    def _recent(self, kind: str, version: int, path: str, now: float) -> bool:
        key = (kind, version, path)
        with self._touch_lock:
            last = self._touched.get(key)
            if last is not None and now - last < self.settings.touch_interval:
                return True
            self._touched[key] = now
            return False

    # --- the machine ------------------------------------------------------------------

    def machine(self, version: int) -> StateMachine:
        """A machine in the state the database has. Made for each use; never kept."""
        return StateMachine.load(VersionContext(self, version))

    def dispatch(self, version: int, event: Event) -> StateMachine:
        """Send one event to a fresh machine of ``version``; the lease lock it took is let go."""
        machine = self.machine(version)
        try:
            machine.dispatch(event)
        finally:
            machine.context.release_lease()
        return machine

    # --- building and reading ---------------------------------------------------------

    def begin(self, version: int, timeout: float | None = None) -> VersionBuild:
        """Take the writer lock and start, or resume, building ``version``.

        Waits ``timeout`` seconds for the lock (``lock_timeout`` if None), then ``Busy``.
        """
        lock = FileLock(self.folder / LOCK_NAME)
        self.folder.mkdir(parents=True, exist_ok=True)
        wait = self.settings.lock_timeout if timeout is None else timeout
        if not lock.acquire(shared=False, timeout=wait):
            raise Busy(f"{self.folder.name} is being built by another process")
        self._writer_held = True
        machine: StateMachine | None = None
        try:
            self._reopen()                     # open again: it may be damaged
            machine = self.machine(version)
            resumed = not isinstance(machine.state, Absent)
            machine.dispatch(Begin())
            return VersionBuild(self, machine, lock, resumed)
        except BaseException:
            if machine is not None:
                machine.context.release_lease()
            self.writer_released(lock)
            raise

    def writer_released(self, lock: FileLock) -> None:
        self._writer_held = False
        lock.release()

    def lease(self, version: int) -> Lease:
        """Hold ``version`` against deletion. ``LookupError`` if it is not complete or superseded."""
        lock = FileLock(self.lease_path(version))
        self.folder.mkdir(parents=True, exist_ok=True)
        if not lock.acquire(shared=True, timeout=self.settings.lock_timeout):
            raise Busy(f"{self.folder.name} v{version} is being deleted")
        try:
            self.machine(version).dispatch(LeaseEvent())
        except InvalidTransition:
            lock.release()
            raise LookupError(version) from None
        except BaseException:
            lock.release()
            raise
        return Lease(version, lock)

    # --- retention --------------------------------------------------------------------

    def sweep(self, now: float | None = None) -> SweepReport:
        lock = FileLock(self.folder / LOCK_NAME)
        self.folder.mkdir(parents=True, exist_ok=True)
        if not lock.acquire(shared=False, timeout=0):
            return SweepReport(skipped_busy=1)
        self._writer_held = True
        try:
            return sweep_remote(self, self.settings.clock() if now is None else now)
        finally:
            self.writer_released(lock)


class CacheRoot:
    """The folder of all remote files; one ``RemoteCache`` per remote file in this process."""

    def __init__(self, root: Path, settings: CacheSettings = CacheSettings()) -> None:
        self.root = Path(root)
        self.settings = settings
        self._remotes: dict[str, RemoteCache] = {}
        self._lock = threading.Lock()

    def remote(self, spec: RemoteFileSpec) -> RemoteCache:
        return self._remote_named(remote_folder_name(spec))

    def _remote_named(self, name: str) -> RemoteCache:
        with self._lock:
            if name not in self._remotes:
                self._remotes[name] = RemoteCache(self.root / name, self.settings)
            return self._remotes[name]

    def sweep(self) -> SweepReport:
        """Sweep each remote file that has a database, in turn."""
        report = SweepReport()
        if not self.root.is_dir():
            return report
        for child in sorted(self.root.iterdir()):
            if child.is_dir() and (child / DB_NAME).is_file():
                report = report + self._remote_named(child.name).sweep()
        return report

    def close(self) -> None:
        with self._lock:
            for remote in self._remotes.values():
                remote.close()
