"""``Transcoder``: the plaintext of one remote file into one ``.zst`` per leaf (phase 03)."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import BinaryIO

from remotefilesystem.archives import HEAD_SIZE, FileDecryptor, Format, Plaintext, detect, open_archive
from remotefilesystem.cache._names import long_path
from remotefilesystem.errors import (
    ArchiveError,
    Cancelled,
    DecryptError,
    MissingPart,
    NotAnArchive,
    WrongPassword,
)
from remotefilesystem.events import EntryFailed, PartFailed, TranscodeEvent
from remotefilesystem.spec import RemoteFileSpec

from ._context import Context, InnerArchive, PasswordProvider, TranscodeSettings, open_joined
from ._level import Level
from ._paths import safe_path
from ._sinks import store_file_as_leaf
from ._store import LeafStore

log = logging.getLogger("remotefilesystem.transcode")

EventSink = Callable[[TranscodeEvent], None]

_HOLE = "needs a part that is not authentic"
_STOPPED = "the transcoding stopped before this entry was stored"


class Transcoder:
    """Reads the plaintext of one remote file, every level of it, and stores each leaf.

    ``run`` blocks until every job has ended. It returns when the remote file
    is done, even if some entries failed (``EntryFailed``). It raises for the
    remote file as a whole: its outer archive (``ArchiveError`` and kin), a
    part that is not authentic when nothing could be stored, ``Cancelled``
    after ``cancel()``, or anything else a job raised (the first one).

    ``on_event`` is called from the job threads, with no lock of the transcoder
    held. Per path, ``EntryAdded`` comes before ``EntryCompleted`` or ``EntryFailed``.
    ``spool_dir`` is the transcoder's: it makes ``spool-<n>`` files in it, and
    deletes them.
    """

    def __init__(self, spec: RemoteFileSpec, store: LeafStore, spool_dir: Path, *,
                 decryptor: FileDecryptor | None = None,
                 password: PasswordProvider | None = None,
                 settings: TranscodeSettings = TranscodeSettings(),
                 on_event: EventSink = lambda event: None) -> None:
        self.spec = spec
        self._store = store
        self._spool_dir = long_path(spool_dir)
        self._decryptor = decryptor
        self._password = password
        self._settings = settings
        self._on_event = on_event
        self._lock = threading.Lock()
        self._cancel_requested = False
        self._ctx: Context | None = None

    def cancel(self) -> None:
        """Stop the run: its sinks are aborted, its spools deleted, and ``run`` raises ``Cancelled``."""
        with self._lock:
            self._cancel_requested = True
            ctx = self._ctx
        if ctx is not None:
            ctx.cancel()

    # --- the run ---------------------------------------------------------------------

    def run(self, plaintext: Plaintext,
            reopen: Callable[[list[int]], Plaintext] | None = None) -> None:
        """Transcode ``plaintext``.

        With random access, ``reopen(holes)`` must give the plaintext again with
        those part indexes as holes (``open_plaintext(..., unreadable=holes)``); it
        is called when ``verify`` finds parts that are not authentic. The plaintext
        it gives is closed by ``run``; the one passed in is the caller's.
        """
        self._spool_dir.mkdir(parents=True, exist_ok=True)
        ctx = Context(self.spec, self._store, self._spool_dir, self._decryptor, self._password,
                      self._settings, self._on_event, lambda job: self._start_inner(ctx, job))
        with self._lock:
            self._ctx = ctx
            if self._cancel_requested:
                ctx.cancel()
        holes = list(plaintext.failed)
        verifier: ThreadPoolExecutor | None = None
        second: Plaintext | None = None
        try:
            ctx.begin_pass()
            self._part_failed(ctx, holes)
            future = None
            if plaintext.random_access:
                ctx.gate.hold()
                verifier = ThreadPoolExecutor(max_workers=1, thread_name_prefix="transcode-verify")
                future = verifier.submit(plaintext.verify, lambda: ctx.cancel_requested)
            ctx.jobs.submit(self._outer_job, ctx, plaintext)
            if future is not None:
                failed = future.result()
                if failed:
                    ctx.jobs.cancel_and_wait()
                    ctx.jobs.close()
                    ctx.gate.discard_all()
                    ctx.cleanup_spools()
                    holes = failed
                    self._part_failed(ctx, holes)
                    if reopen is None:
                        raise DecryptError("a part of the remote file is not authentic")
                    second = reopen(failed)
                    ctx.begin_pass()
                    ctx.gate.open()
                    ctx.jobs.submit(self._outer_job, ctx, second)
                else:
                    ctx.gate.open()
            ctx.jobs.wait()
            self._conclude(ctx, holes)
        finally:
            ctx.jobs.cancel_and_wait()
            ctx.jobs.close()
            if verifier is not None:
                verifier.shutdown(wait=True)
            if ctx.gate.held:
                ctx.gate.discard_all()
            ctx.cleanup_spools()
            ctx.ledger.close_open_entries(_HOLE if holes else _STOPPED)
            if second is not None:
                second.close()
            with self._lock:
                self._ctx = None

    def _part_failed(self, ctx: Context, holes: list[int]) -> None:
        for i in holes:
            part = self.spec.parts[i]
            ctx.ledger.send(PartFailed(part.name or part.ref, "not authentic"))

    def _conclude(self, ctx: Context, holes: list[int]) -> None:
        error = ctx.jobs.first_error
        if error is None:
            if ctx.cancel_requested:
                raise Cancelled()
            return
        if holes and isinstance(error, ArchiveError) and ctx.gate.committed > 0:
            log.warning("completed with failures: %s", error.why)
            return
        raise error

    # --- jobs --------------------------------------------------------------------------

    def _start_inner(self, ctx: Context, job: InnerArchive) -> None:
        ctx.jobs.submit(self._inner_job, ctx, job, skipped=lambda: ctx.delete_spools(job.spools))

    def _outer_job(self, ctx: Context, plaintext: Plaintext) -> None:
        file = plaintext.file
        file.seek(0)
        head = file.read(HEAD_SIZE)
        format = detect(head)
        if format is None:
            self._outer_leaf(ctx, plaintext)
            return
        self._read(ctx, file, format, "", 0, plaintext.part_sizes)

    def _outer_leaf(self, ctx: Context, plaintext: Plaintext) -> None:
        """R-ID-2: a remote file that is not an archive is one leaf, if it has one part."""
        if len(self.spec.parts) > 1:
            raise NotAnArchive("the parts are not an archive")
        name = self.spec.parts[0].name or self.spec.parts[0].ref
        plain = self._decryptor.plain_name(name) if self._decryptor is not None else None
        path = safe_path(plain or name)
        if ctx.store.is_complete(path):
            ctx.paths.claim(path)
            return
        store_file_as_leaf(ctx, path, plaintext.file, plaintext.part_sizes[0])  # type: ignore[arg-type]

    def _read(self, ctx: Context, file: BinaryIO, format: Format, path: str, depth: int,
              part_sizes: list[int] | None) -> None:
        reader = open_archive(file, format, part_sizes=part_sizes,
                              password=ctx.password_for(path))
        level = Level(ctx, path, depth, reader.list())
        try:
            reader.extract(level)
        finally:
            level.finish()

    def _inner_job(self, ctx: Context, job: InnerArchive) -> None:
        handles: list[BinaryIO] = []
        try:
            file, handles = open_joined(job.spools)
            try:
                try:
                    reader = open_archive(file, job.format, part_sizes=job.part_sizes,
                                          password=ctx.password_for(job.path))
                except (WrongPassword, MissingPart):
                    raise
                except ArchiveError:
                    if job.is_set:      # R-TX-2b: a damaged or cut-short set fails as a set
                        raise
                    # R-TX-2c: it looked like an archive, and it is not
                    log.warning("%s: cannot be opened as an archive, stored as a file", job.path)
                    for spool in job.spools:
                        with open(spool.file, "rb") as spooled:
                            store_file_as_leaf(ctx, spool.path, spooled, spool.size)
                    return
                level = Level(ctx, job.path, job.depth, reader.list())
                try:
                    reader.extract(level)
                finally:
                    level.finish()
            finally:
                for handle in handles:
                    handle.close()
        except ArchiveError as error:
            if ctx.jobs.cancelled:
                raise Cancelled() from None
            ctx.ledger.send(EntryFailed(job.path, error.why))
        finally:
            ctx.delete_spools(job.spools)

