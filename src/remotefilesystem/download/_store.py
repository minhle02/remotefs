"""Chunk files on disk: the downloaded bytes, and the record of what is done (R-DL-3, R-DL-4)."""

from __future__ import annotations

import os
import re
import threading
from collections import OrderedDict
from pathlib import Path
from typing import BinaryIO

from remotefilesystem.cache._names import long_path

from ._plan import Chunk, ChunkPlan

_CHUNK_NAME = re.compile(r"chunk-\d+-\d+\.data")
_PART_SUFFIX = ".part"


class ChunkStore:
    """The chunk files of one remote file in one folder.

    A chunk is written as ``<name>.part`` and renamed when complete, so a chunk
    file that is there, with the chunk's length, is done. Safe to use from
    several threads.
    """

    def __init__(self, folder: Path, plan: ChunkPlan, max_open: int = 8) -> None:
        self.folder = long_path(folder)
        self.plan = plan
        self.folder.mkdir(parents=True, exist_ok=True)
        self._max_open = max_open
        self._lock = threading.Lock()
        self._done: set[int] = set()
        self._discarded = False
        self._handles: OrderedDict[int, BinaryIO] = OrderedDict()

    def path(self, chunk: Chunk) -> Path:
        return self.folder / self.plan.file_name(chunk)

    def scan(self) -> set[int]:
        """Find the chunks already done, and delete what a crash or another plan left.

        Deleted: ``.part`` files, chunks of the wrong length, and chunk files
        that are not in this plan (made with another chunk size).
        """
        expected = {self.plan.file_name(c): c for c in self.plan.chunks}
        done = set()
        for entry in os.scandir(self.folder):
            if not entry.is_file():
                continue
            if entry.name.endswith(_PART_SUFFIX):
                os.unlink(entry.path)
                continue
            chunk = expected.get(entry.name)
            if chunk is None:
                if _CHUNK_NAME.fullmatch(entry.name):
                    os.unlink(entry.path)
                continue
            if entry.stat().st_size != chunk.length:
                os.unlink(entry.path)
                continue
            done.add(chunk.index)
        with self._lock:
            self._done = done
        return set(done)

    def has(self, index: int) -> bool:
        with self._lock:
            return index in self._done

    def write(self, chunk: Chunk, data: bytes) -> None:
        """Write a whole chunk: to a temporary name first, then renamed."""
        if len(data) != chunk.length:
            raise ValueError(f"chunk {chunk.index} is {chunk.length} bytes, got {len(data)}")
        path = self.path(chunk)
        temporary = path.with_name(path.name + _PART_SUFFIX)
        with open(temporary, "wb") as file:
            file.write(data)
        with self._lock:
            if self._discarded:             # a write that was in flight when ``discard`` ran
                temporary.unlink(missing_ok=True)
                return
            handle = self._handles.pop(chunk.index, None)
            if handle is not None:          # Windows replaces no file that is open
                handle.close()
            os.replace(temporary, path)
            self._done.add(chunk.index)

    def read(self, chunk: Chunk, offset: int, size: int) -> bytes:
        """Up to ``size`` bytes of a done chunk, from ``offset`` inside it."""
        with self._lock:
            if chunk.index not in self._done or self._discarded:
                raise KeyError(f"chunk {chunk.index} is not downloaded")
            handle = self._handles.pop(chunk.index, None)
            if handle is None:
                handle = open(self.path(chunk), "rb")
                while len(self._handles) >= self._max_open:
                    self._handles.popitem(last=False)[1].close()
            self._handles[chunk.index] = handle  # most recently used last
            handle.seek(offset)
            return handle.read(size)

    def delete_all(self) -> None:
        """Delete every chunk file and ``.part`` file of this folder.

        The read handles close first, in the same step (Windows deletes no open file). A ``.part`` file
        that a write in flight still has open stays: that write deletes it when it ends (see ``write``).
        """
        with self._lock:
            self._close_handles()
            self._done.clear()
            for entry in os.scandir(self.folder):
                if not entry.is_file():
                    continue
                if entry.name.endswith(_PART_SUFFIX):
                    try:
                        os.unlink(entry.path)
                    except PermissionError:
                        pass
                elif _CHUNK_NAME.fullmatch(entry.name):
                    os.unlink(entry.path)

    def discard(self) -> None:
        """Delete every chunk and accept no more: for a remote file that changed."""
        with self._lock:
            self._discarded = True
        self.delete_all()

    def close(self) -> None:
        """Close the open file handles. The store can still be used after."""
        with self._lock:
            self._close_handles()

    def _close_handles(self) -> None:
        for handle in self._handles.values():
            handle.close()
        self._handles.clear()
