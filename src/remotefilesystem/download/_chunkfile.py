"""The chunks of a remote file as one seekable, blocking file (R-DL-6)."""

from __future__ import annotations

import io
import os
from collections.abc import Callable

from ._store import ChunkStore


class ChunkFile(io.RawIOBase):
    """Reads the byte space of a remote file from its chunks.

    A read of a chunk that is not on disk calls ``wait_for(index)``, which
    blocks until it is there, or raises. A read gives at most the rest of one
    chunk; wrap it in ``io.BufferedReader`` for reads of any size. One
    ``ChunkFile`` is for one thread.
    """

    def __init__(self, store: ChunkStore, wait_for: Callable[[int], None]) -> None:
        super().__init__()
        self._store = store
        self._plan = store.plan
        self._wait_for = wait_for
        self._position = 0

    @property
    def size(self) -> int:
        return self._plan.size

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def readinto(self, buffer: bytearray | memoryview) -> int:  # type: ignore[override]
        if self.closed:
            raise ValueError("read of a closed file")
        if self._position >= self._plan.size or len(buffer) == 0:
            return 0
        chunk = self._plan.chunk_at(self._position)
        if not self._store.has(chunk.index):
            self._wait_for(chunk.index)
        count = min(len(buffer), chunk.end + 1 - self._position)
        try:
            data = self._store.read(chunk, self._position - chunk.start, count)
        except KeyError:
            # The chunks were deleted after the check above (the download failed,
            # e.g. the remote file changed): wait_for raises the download's own error.
            self._wait_for(chunk.index)
            data = self._store.read(chunk, self._position - chunk.start, count)
        memoryview(buffer).cast("B")[:len(data)] = data
        self._position += len(data)
        return len(data)

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        if self.closed:
            raise ValueError("seek of a closed file")
        if whence == os.SEEK_SET:
            position = offset
        elif whence == os.SEEK_CUR:
            position = self._position + offset
        elif whence == os.SEEK_END:
            position = self._plan.size + offset
        else:
            raise ValueError(f"whence must be 0, 1 or 2, not {whence}")
        if position < 0:
            raise ValueError(f"negative seek position {position}")
        self._position = position
        return position

    def tell(self) -> int:
        return self._position
