"""``VersionContext``: everything a state may do to one version, and nothing more (§3.4, §3.6)."""

from __future__ import annotations

import logging
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from ._events import Event, Supersede
from ._names import long_path
from ._oslock import FileLock

if TYPE_CHECKING:
    from ._remote import RemoteCache

log = logging.getLogger("remotefilesystem.cache")


class VersionContext:
    """The world of one version for its states: the database, the files and the lease lock.

    Messages and logs name no path.
    """

    def __init__(self, remote: RemoteCache, version: int) -> None:
        self.version = version
        self.why: str | None = None
        self.log = log
        self._remote = remote
        self._lease: FileLock | None = None
        self._dispatch: Callable[[Event], None] | None = None

    # --- wiring -----------------------------------------------------------------------

    @property
    def folder(self) -> Path:
        return self._remote.version_folder(self.version)

    def clock(self) -> float:
        return self._remote.settings.clock()

    def attach(self, dispatch: Callable[[Event], None]) -> None:
        """The machine's ``dispatch``: ``post`` queues on it."""
        self._dispatch = dispatch

    def post(self, event: Event) -> None:
        assert self._dispatch is not None, "the context is not attached to a machine"
        self._dispatch(event)

    def saved_state(self) -> str | None:
        info = self._remote.db.version_row(self.version)
        return info.state if info else None

    # --- the database -----------------------------------------------------------------

    def save_state(self, name: str, why: str | None = None, completed: float | None = None) -> None:
        self._remote.db.save_state(self.version, name, self.clock(), why, completed)

    def delete_rows(self) -> None:
        self._remote.db.delete_rows(self.version)

    # --- the files --------------------------------------------------------------------

    def make_folders(self) -> None:
        for name in ("download", "spool", "store", "plain"):
            long_path(self.folder / name).mkdir(parents=True, exist_ok=True)

    def delete_download_and_spool(self) -> None:
        for name in ("download", "spool"):
            shutil.rmtree(long_path(self.folder / name), ignore_errors=True)

    def delete_folder(self) -> bool:
        """Delete ``v<version>/``. False if a file will not go (logged, with no path)."""
        failed: list[BaseException] = []
        shutil.rmtree(long_path(self.folder), onexc=lambda _f, _p, error: failed.append(error))
        if long_path(self.folder).exists():
            self.log.warning("a version folder could not be deleted yet: %s",
                             getattr(failed[0], "strerror", None) if failed else "not empty")
            return False
        return True

    def delete_lease_file(self) -> None:
        try:
            self._remote.lease_path(self.version).unlink()
        except OSError:
            pass

    def clean_for_resume(self) -> None:
        """What a cut-short build left: keep what the database vouches for, drop the rest."""
        db, version, folder = self._remote.db, self.version, self.folder
        shutil.rmtree(long_path(folder / "spool"), ignore_errors=True)
        long_path(folder / "spool").mkdir(parents=True, exist_ok=True)
        store = long_path(folder / "store")
        for part in store.rglob("*.zst.part"):
            part.unlink(missing_ok=True)
        db.delete_entries(version, ("writing", "failed"))
        db.delete_failed_parts(version)
        complete = db.complete_entries(version)
        for row in complete:
            leaf = store / f"{row.disk_path}.zst"
            if not leaf.is_file() or leaf.stat().st_size != row.stored_size:
                self.log.warning("a stored leaf does not match the database: all leaves are transcoded again")
                for name in ("store", "plain"):
                    shutil.rmtree(long_path(folder / name), ignore_errors=True)
                    long_path(folder / name).mkdir(parents=True, exist_ok=True)
                db.delete_entries(version)
                return
        known = {f"{row.disk_path}.zst" for row in complete}
        for found in store.rglob("*.zst"):
            if found.is_file() and found.relative_to(store).as_posix() not in known:
                found.unlink(missing_ok=True)

    # --- the lease lock ---------------------------------------------------------------

    def try_take_lease_exclusive(self) -> bool:
        """The lease lock exclusive, without waiting; held until ``release_lease``. True if already held."""
        if self._lease is not None:
            return True
        lock = FileLock(self._remote.lease_path(self.version))
        if not lock.acquire(shared=False, timeout=0):
            return False
        self._lease = lock
        return True

    def release_lease(self) -> None:
        lock, self._lease = self._lease, None
        if lock is not None:
            lock.release()

    def supersede_older(self) -> None:
        for older in self._remote.db.older_complete(self.version):
            self._remote.dispatch(older, Supersede())

