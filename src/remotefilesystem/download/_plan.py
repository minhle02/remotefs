"""How a remote file's byte space is cut into chunks, and where each chunk lies in the parts."""

from __future__ import annotations

import bisect
from dataclasses import dataclass

from remotefilesystem.spec import RemoteFileSpec


@dataclass(frozen=True)
class Chunk:
    """Bytes ``start`` to ``end`` of the byte space, both included."""

    index: int
    start: int
    end: int

    @property
    def length(self) -> int:
        return self.end - self.start + 1


@dataclass(frozen=True)
class PartRange:
    """``length`` bytes of part ``part``, from ``offset`` inside that part."""

    part: int
    offset: int
    length: int


class ChunkPlan:
    """The chunks of one remote file, in order. The last chunk may be shorter."""

    def __init__(self, spec: RemoteFileSpec, chunk_size: int) -> None:
        if chunk_size <= 0:
            raise ValueError(f"chunk_size must be positive: {chunk_size}")
        self.spec = spec
        self.size = spec.size_in_bytes
        self.chunk_size = chunk_size
        self.chunks = [Chunk(i, start, min(start + chunk_size, self.size) - 1)
                       for i, start in enumerate(range(0, self.size, chunk_size))]
        self._sizes = [part.size for part in spec.parts]
        self._starts = [sum(self._sizes[:i]) for i in range(len(self._sizes))]
        self._width = len(str(max(self.size - 1, 0)))

    def chunk_at(self, offset: int) -> Chunk:
        """The chunk that holds byte ``offset``."""
        if not 0 <= offset < self.size:
            raise IndexError(f"offset {offset} is outside 0..{self.size - 1}")
        return self.chunks[offset // self.chunk_size]

    def ranges(self, chunk: Chunk) -> list[PartRange]:
        """Where the chunk's bytes are: one range, or more where it crosses a part's end."""
        ranges = []
        position, end = chunk.start, chunk.end + 1
        part = bisect.bisect_right(self._starts, position) - 1
        while position < end:
            part_end = self._starts[part] + self._sizes[part]
            if position >= part_end:  # an empty part, or the end of this one
                part += 1
                continue
            length = min(end, part_end) - position
            ranges.append(PartRange(part, position - self._starts[part], length))
            position += length
            part += 1
        return ranges

    def file_name(self, chunk: Chunk) -> str:
        """``chunk-<start>-<end>.data``, zero-padded so names sort in byte order."""
        return f"chunk-{chunk.start:0{self._width}d}-{chunk.end:0{self._width}d}.data"
