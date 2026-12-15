"""What every part of one run shares: settings, store, gate, ledger, and the spool folder."""

from __future__ import annotations

import errno
import io
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from remotefilesystem.archives import FileDecryptor, Format, PlainPartsFile, PlainPiece
from remotefilesystem.cache._names import long_path
from remotefilesystem.errors import ArchiveError, NotEnoughSpace
from remotefilesystem.events import TranscodeEvent
from remotefilesystem.spec import RemoteFileSpec

from ._filter import PathFilter
from ._gate import Gate
from ._jobs import JobPool
from ._ledger import EventLedger
from ._paths import PathRegistry
from ._store import LeafStore

log = logging.getLogger("remotefilesystem.transcode")

PasswordProvider = Callable[[RemoteFileSpec, str], str | None]


@dataclass(frozen=True)
class TranscodeSettings:
    level: int = 9          # zstd (R-TX-3)
    max_depth: int = 8      # R-TX-2; the remote file is depth 0
    workers: int = 4        # R-NF-2


@dataclass
class Spool:
    """A spooled entry: the file, its size, and the entry path it came from."""

    file: Path
    size: int
    path: str


@dataclass
class InnerArchive:
    """One job: an inner archive (one spool, or the spools of a part set, in order)."""

    path: str
    depth: int
    format: Format
    spools: list[Spool]
    part_sizes: list[int] | None = None
    is_set: bool = False    # its spools are the parts of a set: if it cannot be opened, the set fails


def open_joined(spools: list[Spool]) -> tuple[BinaryIO, list[BinaryIO]]:
    """The spools as one seekable file, and the files to close."""
    handles: list[BinaryIO] = []
    try:
        for spool in spools:
            handles.append(open(spool.file, "rb"))
        if len(handles) == 1:
            return handles[0], handles
        pieces = [PlainPiece(handle, 0, spool.size) for handle, spool in zip(handles, spools)]
        return io.BufferedReader(PlainPartsFile(pieces)), handles  # type: ignore[return-value]
    except BaseException:
        for handle in handles:
            handle.close()
        raise


class Context:
    """The state of one ``run``: shared by every job, level and sink of it."""

    def __init__(self, spec: RemoteFileSpec, store: LeafStore, spool_dir: Path,
                 decryptor: FileDecryptor | None, password: PasswordProvider | None,
                 settings: TranscodeSettings, on_event: Callable[[TranscodeEvent], None],
                 start_inner: Callable[[InnerArchive], None]) -> None:
        self.spec = spec
        self.store = store
        self.spool_dir = long_path(spool_dir)
        self.decryptor = decryptor
        self.password = password
        self.settings = settings
        self.filter = PathFilter(spec.include, spec.exclude)
        self.ledger = EventLedger(on_event)
        self.gate = Gate(store, self.ledger.send)
        self.start_inner = start_inner
        self.jobs = JobPool(settings.workers)
        self.paths = PathRegistry()
        self._spool_lock = threading.Lock()
        self._spool_count = 0
        self._spools: set[Path] = set()
        self._cancel_requested = False

    def begin_pass(self) -> None:
        """A new pool and a new path registry: for the first pass, and for the second."""
        self.jobs = JobPool(self.settings.workers)
        self.paths = PathRegistry()
        if self._cancel_requested:
            self.jobs.cancel()

    def cancel(self) -> None:
        self._cancel_requested = True
        self.jobs.cancel()

    @property
    def cancel_requested(self) -> bool:
        return self._cancel_requested

    def password_for(self, path: str) -> Callable[[], str | None] | None:
        if self.password is None:
            return None
        provider = self.password
        return lambda: provider(self.spec, path)

    def new_spool(self) -> Path:
        with self._spool_lock:
            self._spool_count += 1
            path = self.spool_dir / f"spool-{self._spool_count}"
            self._spools.add(path)
        return path

    def delete_spool(self, spool: Path) -> None:
        spool.unlink(missing_ok=True)
        with self._spool_lock:
            self._spools.discard(spool)

    def delete_spools(self, spools: list[Spool]) -> None:
        for spool in spools:
            self.delete_spool(spool.file)

    def cleanup_spools(self) -> None:
        with self._spool_lock:
            left, self._spools = self._spools, set()
        for spool in left:
            spool.unlink(missing_ok=True)

    def disk_error(self, path: str, error: OSError) -> Exception:
        """A disk error as the library's: a full disk ends the run, any other fails the entry."""
        if error.errno == errno.ENOSPC:
            failure = NotEnoughSpace()
            self.jobs.fail(failure)
            return failure
        return ArchiveError(f"cannot store {path[:200]}")
