"""``Level``: the visitor of one archive, and the part sets found inside it (R-TX-2a, R-TX-2b)."""

from __future__ import annotations

import logging
import posixpath
import re
import threading
from dataclasses import dataclass
from pathlib import Path

from remotefilesystem.archives import (
    HEAD_SIZE,
    DecryptingSink,
    Entry,
    Format,
    Sink,
    detect,
    group_part_sets,
)
from remotefilesystem.archives._decrypt import guarded
from remotefilesystem.archives._partsets import _RAW, _SPAN, _ZIP
from remotefilesystem.errors import ArchiveError, Cancelled, DecryptError, UnsafePath
from remotefilesystem.events import EntryFailed

from ._context import Context, InnerArchive, Spool, open_joined
from ._paths import safe_path
from ._sinks import NullSink, SniffSink, SpoolSink, leaf_sink, store_file_as_leaf

log = logging.getLogger("remotefilesystem.transcode")

_ARCHIVE_NAME = re.compile(r"\.(zip|7z|tar|tgz|txz|gz|xz|z\d{2,}|\d{3,})$", re.IGNORECASE)


@dataclass
class _Held:
    name: str       # the plain base name
    spool: Spool


def _folder(path: str) -> str:
    return posixpath.dirname(path)


def _join(folder: str, name: str) -> str:
    return f"{folder}/{name}" if folder else name


class _GuardedSink:
    """A ``DecryptingSink`` whose failure is the entry's alone.

    ``DecryptingSink`` raises ``DecryptError`` and a reader may stop at it (7z
    does). Here the failure is reported to the level, and the reader goes on to
    the next entry as if this one had ended; the sink has been aborted.
    """

    def __init__(self, sink: DecryptingSink, level: Level, entry: Entry) -> None:
        self._sink = sink
        self._level = level
        self._entry = entry
        self._dead = False

    def write(self, data: bytes) -> None:
        if self._dead:
            return
        try:
            self._sink.write(data)
        except DecryptError as error:
            self._fail(error)

    def close(self) -> None:
        if self._dead:
            return
        try:
            self._sink.close()
        except DecryptError as error:
            self._fail(error)

    def abort(self) -> None:
        self._dead = True
        self._sink.abort()

    def _fail(self, error: DecryptError) -> None:
        self._dead = True
        self._level.failed(self._entry, error)


class Level:
    """Receives the entries of one archive: the remote file, an inner archive, or a joined part set.

    ``path`` is the archive's entry path (``""`` at the top), ``depth`` its depth.
    ``index`` is ``reader.list()``: it tells whether an ``x.zip`` has an ``x.z01`` beside it.
    """

    def __init__(self, ctx: Context, path: str, depth: int, index: list[Entry] | None) -> None:
        self.ctx = ctx
        self.path = path
        self.depth = depth
        self._lock = threading.Lock()
        self._held: dict[str, dict[str, _Held]] = {}
        self._span_stems: set[tuple[str, str]] | None = None
        if index is not None:
            self._span_stems = set()
            for entry in index:
                try:
                    full = self.entry_path(entry)
                except UnsafePath:
                    continue
                match = _SPAN.match(posixpath.basename(full))
                if match:
                    self._span_stems.add((_folder(full), match["stem"].lower()))

    # --- names --------------------------------------------------------------------

    def _renamed(self, entry: Entry) -> str | None:
        """The plain base name of an entry the decryptor renames, else None."""
        decryptor = self.ctx.decryptor
        if decryptor is None:
            return None
        return decryptor.plain_name(posixpath.basename(entry.path))

    def entry_path(self, entry: Entry) -> str:
        """The entry's path from the top: safe, in its plain name, below this archive's path."""
        path = safe_path(entry.path)
        plain = self._renamed(entry)
        if plain is not None:
            path = _join(_folder(path), plain)
        return _join(self.path, path)

    def _shown(self, entry: Entry) -> str:
        try:
            return self.entry_path(entry)
        except UnsafePath:
            return _join(self.path, entry.path)[:200]

    def is_part_name(self, path: str) -> bool:
        name = posixpath.basename(path)
        if _SPAN.match(name) or _RAW.match(name):
            return True
        match = _ZIP.match(name)
        if match is None:
            return False
        if self._span_stems is None:    # no index (tar): its .z01 may come later
            return True
        return (_folder(path), match["stem"].lower()) in self._span_stems

    # --- the visitor ----------------------------------------------------------------

    def wants(self, entry: Entry) -> bool:
        if self.ctx.jobs.cancelled:
            raise Cancelled()
        try:
            path = self.entry_path(entry)
        except UnsafePath as error:
            log.warning("skipping an unsafe entry name")
            self.failed(entry, error)
            return False
        if self.ctx.store.is_complete(path):
            self.ctx.paths.claim(path)      # a later spelling in another case must not overwrite it
            return False
        if self.is_part_name(path):
            return True
        return self.ctx.filter.stores(path) or self.ctx.filter.may_enter(path)

    def open(self, entry: Entry) -> Sink:
        path = self.entry_path(entry)
        encrypted = self._renamed(entry) is not None
        sniff = SniffSink(self.ctx, self, path, None if encrypted else entry.size)
        if not encrypted:
            return sniff
        assert self.ctx.decryptor is not None
        decryptor = self.ctx.decryptor
        try:
            decryption = guarded(path, "decryption failed", lambda: decryptor.decryption(
                self.ctx.spec, _join(self.path, entry.path)))
        except DecryptError as error:
            self.failed(entry, error)
            return NullSink(self.ctx)
        return _GuardedSink(DecryptingSink(sniff, decryption, path), self, entry)

    def failed(self, entry: Entry, error: ArchiveError) -> None:
        self.ctx.ledger.send(EntryFailed(self._shown(entry), error.why))

    # --- where an entry goes ----------------------------------------------------------

    def sink_for(self, path: str, size: int | None, head: bytes) -> Sink:
        """The sink for an entry whose first bytes are ``head``."""
        if self.is_part_name(path):
            return SpoolSink(self.ctx, lambda spool, n: self._hold(path, spool, n), path)
        kind, format = self._classify(path, head)
        match kind:
            case "archive":
                assert format is not None
                return SpoolSink(self.ctx, lambda spool, n: self.ctx.start_inner(
                    InnerArchive(path, self.depth + 1, format, [Spool(spool, n, path)])), path)
            case "leaf":
                return leaf_sink(self.ctx, path, size)
            case _:
                return NullSink(self.ctx)

    def _classify(self, path: str, head: bytes) -> tuple[str, Format | None]:
        """``("archive", format)``, ``("leaf", None)`` or ``("skip", None)``."""
        format = detect(head)
        if format is None:
            if _ARCHIVE_NAME.search(path):
                log.warning("%s: not an archive after all, stored as a file", path)
            return "leaf", None
        if self.depth + 1 > self.ctx.settings.max_depth:
            log.warning("%s: past the depth limit, stored as a file", path)
            return "leaf", None
        if self.ctx.filter.may_enter(path):
            return "archive", format
        return "skip", None

    # --- part sets ----------------------------------------------------------------------

    def _hold(self, path: str, spool: Path, size: int) -> None:
        name = posixpath.basename(path)
        with self._lock:
            folder = self._held.setdefault(_folder(path), {})
            replaced = folder.get(name)
            folder[name] = _Held(name, Spool(spool, size, path))
        if replaced is not None:    # the same name twice in one folder: the last one counts
            self.ctx.delete_spools([replaced.spool])

    def finish(self) -> None:
        """The archive has ended (or failed): group the held parts, and start or fail each set."""
        with self._lock:
            held, self._held = self._held, {}
        try:
            for folder, items in held.items():
                if self.ctx.jobs.cancelled:
                    break
                self._finish_folder(folder, items)
        finally:    # what was not handled (a cancel, an error) is not kept
            for items in held.values():
                self.ctx.delete_spools([item.spool for item in items.values()])

    def _finish_folder(self, folder: str, items: dict[str, _Held]) -> None:
        """Handle each held part; a part taken out of ``items`` is the job's (or deleted here)."""
        grouping = group_part_sets(list(items))
        for part_set in grouping.sets:
            set_path = _join(folder, part_set.name)
            spools = [items.pop(name).spool for name in part_set.parts]
            if part_set.missing:
                numbers = [int(re.search(r"\d+$", name)[0]) for name in part_set.missing]  # type: ignore[index]
                what = (f"part {numbers[0]} of {set_path} is missing" if len(numbers) == 1 else
                        f"parts {', '.join(map(str, numbers))} of {set_path} are missing")
                self.ctx.ledger.send(EntryFailed(set_path, what))
                self.ctx.delete_spools(spools)
                continue
            self._start_set(set_path, spools, is_set=True)
        self._finish_singles(folder, items, grouping.singles)

    def _finish_singles(self, folder: str, items: dict[str, _Held], singles: list[str]) -> None:
        """``x.z01`` ... with no whole set fail as ``x.zip``; any other single is an entry on its own."""
        zips = {m["stem"].lower(): name for name in singles if (m := _ZIP.match(name))}
        failed: dict[str, list[str]] = {}
        for name in singles:
            if match := _SPAN.match(name):
                failed.setdefault(match["stem"], []).append(name)
        for stem, names in failed.items():
            path = _join(folder, f"{stem}.zip")
            last = zips.pop(stem.lower(), None)
            what = (f"part 1 of {path} is missing" if last is not None
                    else f"the last part of {path} is missing")
            self.ctx.ledger.send(EntryFailed(path, what))
            self.ctx.delete_spools([items.pop(name).spool for name in names])
            if last is not None:
                self.ctx.delete_spools([items.pop(last).spool])
        for name in singles:
            if name in items:
                item = items.pop(name)
                self._start_set(item.spool.path, [item.spool])

    def _start_set(self, path: str, spools: list[Spool], is_set: bool = False) -> None:
        """A whole set, or one entry that was held only for its name: an archive job, or leaves."""
        file, handles = open_joined(spools)
        try:
            head = file.read(HEAD_SIZE)
        finally:
            for handle in handles:
                handle.close()
        kind, format = self._classify(path, head)
        if kind == "archive":
            assert format is not None
            part_sizes = [spool.size for spool in spools] if format is Format.SPANNED_ZIP else None
            self.ctx.start_inner(InnerArchive(path, self.depth + 1, format, spools, part_sizes, is_set))
            return
        try:
            if kind == "leaf":
                if len(spools) > 1:
                    log.warning("%s: the parts are not an archive, stored as files", path)
                for spool in spools:
                    with open(spool.file, "rb") as file:
                        store_file_as_leaf(self.ctx, spool.path, file, spool.size)
        finally:
            self.ctx.delete_spools(spools)
