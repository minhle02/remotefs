"""The sinks of the transcoder: sniff, leaf, spool, nothing."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import BinaryIO, Protocol

import zstandard

from remotefilesystem.archives import HEAD_SIZE, Sink
from remotefilesystem.errors import ArchiveError, Cancelled
from remotefilesystem.events import EntryAdded, EntryFailed

from ._context import Context

log = logging.getLogger("remotefilesystem.transcode")


class _Chooser(Protocol):
    def sink_for(self, path: str, size: int | None, head: bytes) -> Sink: ...


class NullSink:
    """Reads the entry past: nothing is kept."""

    def __init__(self, ctx: Context) -> None:
        self._ctx = ctx

    def write(self, data: bytes) -> None:
        if self._ctx.jobs.cancelled:
            raise Cancelled()

    def close(self) -> None:
        pass

    def abort(self) -> None:
        pass


class ZstdLeafSink:
    """A leaf, streamed through zstd into the store, and committed through the gate on ``close``."""

    def __init__(self, ctx: Context, path: str, size: int | None) -> None:
        self._ctx = ctx
        self._path = path
        self._size = 0
        self._ended = False
        ctx.ledger.send(EntryAdded(path, size))
        try:
            self._file: BinaryIO = ctx.store.open_leaf(path)
        except OSError as error:
            ctx.store.discard(path)
            raise ctx.disk_error(path, error) from None
        self._writer = zstandard.ZstdCompressor(
            level=ctx.settings.level, write_checksum=True).stream_writer(self._file, closefd=False)

    def write(self, data: bytes) -> None:
        if self._ctx.jobs.cancelled:
            raise Cancelled()
        try:
            self._writer.write(data)
        except OSError as error:
            raise self._ctx.disk_error(self._path, error) from None
        self._size += len(data)

    def close(self) -> None:
        if self._ended:
            return
        self._ended = True
        try:
            self._writer.close()
            self._file.close()
        except OSError as error:
            self._quietly_discard()
            raise self._ctx.disk_error(self._path, error) from None
        self._ctx.gate.complete(self._path, self._size)

    def abort(self) -> None:
        if self._ended:
            return
        self._ended = True
        self._quietly_discard()

    def _quietly_discard(self) -> None:
        try:
            self._writer.close()
        except Exception:
            pass
        try:
            self._file.close()
        except Exception:
            pass
        self._ctx.store.discard(self._path)


class SpoolSink:
    """An entry written to a spool file; ``on_close(spool, size)`` takes it from there."""

    def __init__(self, ctx: Context, on_close: Callable[..., None], path: str) -> None:
        self._ctx = ctx
        self._on_close = on_close
        self._path = path
        self._spool = ctx.new_spool()
        self._size = 0
        self._ended = False
        try:
            self._file: BinaryIO = open(self._spool, "wb")
        except OSError as error:
            ctx.delete_spool(self._spool)
            raise ctx.disk_error(path, error) from None

    def write(self, data: bytes) -> None:
        if self._ctx.jobs.cancelled:
            raise Cancelled()
        try:
            self._file.write(data)
        except OSError as error:
            raise self._ctx.disk_error(self._path, error) from None
        self._size += len(data)

    def close(self) -> None:
        if self._ended:
            return
        self._ended = True
        try:
            self._file.close()
        except OSError as error:
            self._ctx.delete_spool(self._spool)
            raise self._ctx.disk_error(self._path, error) from None
        self._on_close(self._spool, self._size)

    def abort(self) -> None:
        if self._ended:
            return
        self._ended = True
        try:
            self._file.close()
        except OSError:
            pass
        self._ctx.delete_spool(self._spool)


class SniffSink:
    """Keeps the first 64 KiB of an entry, then lets the level choose where it goes."""

    def __init__(self, ctx: Context, chooser: _Chooser, path: str, size: int | None) -> None:
        self._ctx = ctx
        self._chooser = chooser
        self._path = path
        self._size = size
        self._head = bytearray()
        self._inner: Sink | None = None
        self._ended = False

    def write(self, data: bytes) -> None:
        if self._ctx.jobs.cancelled:
            raise Cancelled()
        if self._inner is not None:
            self._inner.write(data)
            return
        self._head += data
        if len(self._head) >= HEAD_SIZE:
            self._decide()

    def close(self) -> None:
        if self._ended:
            return
        self._ended = True
        if self._inner is None:
            self._decide()
        assert self._inner is not None
        self._inner.close()

    def abort(self) -> None:
        if self._ended:
            return
        self._ended = True
        if self._inner is not None:
            self._inner.abort()

    def _decide(self) -> None:
        head = bytes(self._head)
        self._head.clear()
        self._inner = self._chooser.sink_for(self._path, self._size, head)
        if head:
            self._inner.write(head)


def leaf_sink(ctx: Context, path: str, size: int | None) -> Sink:
    """A sink for a leaf: nothing if the filter does not store it or the path is taken."""
    if not ctx.filter.stores(path):
        return NullSink(ctx)
    if not ctx.paths.claim(path):
        log.warning("%s: a file of this name is already stored, skipped", path)
        if not ctx.paths.is_same_file(path):
            # Another spelling is another path with its own end. The same spelling is the
            # same leaf: its one end is the first entry's, and must not be taken by this one.
            ctx.ledger.send(EntryFailed(path, "a file of this name is already stored"))
        return NullSink(ctx)
    return ZstdLeafSink(ctx, path, size)


def store_file_as_leaf(ctx: Context, path: str, file: BinaryIO, size: int | None) -> None:
    """Copy a seekable file, from its start, into a leaf."""
    sink = leaf_sink(ctx, path, size)
    file.seek(0)
    try:
        while block := file.read(1024 * 1024):
            sink.write(block)
        sink.close()
    except ArchiveError as error:
        sink.abort()
        ctx.ledger.send(EntryFailed(path, error.why))
    except BaseException:
        sink.abort()
        raise
