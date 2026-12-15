"""Retention (R-RET-1 to R-RET-4): what is not read for days goes, never what a lease holds."""

from __future__ import annotations

import re
import shutil
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ._events import Delete, Expire
from ._names import long_path
from ._oslock import FileLock
from ._states import Absent

if TYPE_CHECKING:
    from ._remote import RemoteCache

DAY = 86400.0
_ORPHAN = re.compile(r"v(\d+)(\.lease)?$")


@dataclass
class SweepReport:
    versions_deleted: int = 0
    leftovers_deleted: int = 0
    plain_deleted: int = 0
    orphans_deleted: int = 0
    skipped_busy: int = 0

    def __add__(self, other: SweepReport) -> SweepReport:
        return SweepReport(self.versions_deleted + other.versions_deleted,
                           self.leftovers_deleted + other.leftovers_deleted,
                           self.plain_deleted + other.plain_deleted,
                           self.orphans_deleted + other.orphans_deleted,
                           self.skipped_busy + other.skipped_busy)


def sweep_remote(remote: RemoteCache, now: float) -> SweepReport:
    """Run under the writer lock, which the caller holds."""
    settings, db = remote.settings, remote.db
    report = SweepReport()
    for info in db.versions():
        event: Delete | Expire | None
        if info.state in ("superseded", "deleting"):
            event = Delete()
        elif info.last_access < now - settings.version_days * DAY:
            event = Expire()
        else:
            event = None
        if event is not None:
            machine = remote.dispatch(info.version, event)
            if isinstance(machine.state, Absent):
                report.versions_deleted += 1
                continue
        if info.state == "complete":
            folder = remote.version_folder(info.version)
            for name in ("download", "spool"):
                if long_path(folder / name).exists():
                    shutil.rmtree(long_path(folder / name), ignore_errors=True)
                    report.leftovers_deleted += 1
    _delete_old_plain(remote, now, report)
    _delete_orphans(remote, report)
    return report


def _delete_old_plain(remote: RemoteCache, now: float, report: SweepReport) -> None:
    db = remote.db
    cutoff = now - remote.settings.plain_days * DAY
    for info in db.versions():
        old = db.plain_older_than(info.version, cutoff)
        if not old:
            continue
        lock = FileLock(remote.lease_path(info.version))
        if not lock.acquire(shared=False, timeout=0):
            continue
        try:
            for row in old:
                try:
                    long_path(remote.plain_path(info.version, row.path, make_parents=False)).unlink(missing_ok=True)
                except PermissionError:      # Windows: a consumer holds the file open; try at the next sweep
                    continue
                db.clear_plain(info.version, row.path)
                report.plain_deleted += 1
        finally:
            lock.release()


def _delete_orphans(remote: RemoteCache, report: SweepReport) -> None:
    known = {info.version for info in remote.db.versions()}
    for child in sorted(remote.folder.iterdir()):
        match = _ORPHAN.fullmatch(child.name)
        if match is None or int(match.group(1)) in known:
            continue
        version = int(match.group(1))
        lock = FileLock(remote.lease_path(version))
        if not lock.acquire(shared=False, timeout=0):
            continue
        try:
            if child.is_dir():
                shutil.rmtree(long_path(child), ignore_errors=True)
                report.orphans_deleted += 1
            elif not long_path(remote.version_folder(version)).exists():
                child.unlink(missing_ok=True)
                report.orphans_deleted += 1
        finally:
            lock.release()
