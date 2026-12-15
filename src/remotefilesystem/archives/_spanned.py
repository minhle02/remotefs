"""A spanned zip as one zip (R-TX-1b).

The parts of a spanned zip count their offsets from their own start, and a
central directory entry says which part its file is in. ``zipfile`` knows
neither. ``SpannedZipView`` is the joined bytes with the central directory
(and the end records) rewritten in memory to absolute offsets in one part: the
data bytes are read through, never copied.
"""

from __future__ import annotations

import bisect
import io
import itertools
import os
import struct
from dataclasses import dataclass
from typing import BinaryIO

from remotefilesystem.errors import MissingPart, NotAnArchive

_EOCD = b"PK\x05\x06"
_EOCD64 = b"PK\x06\x06"
_LOCATOR64 = b"PK\x06\x07"
_CENTRAL = b"PK\x01\x02"
_EOCD_STRUCT = struct.Struct("<4sHHHHIIH")          # 22 bytes
_EOCD64_STRUCT = struct.Struct("<4sQHHIIQQQQ")      # 56 bytes
_LOCATOR64_STRUCT = struct.Struct("<4sIQI")         # 20 bytes
_CENTRAL_STRUCT = struct.Struct("<4s6H3I5H2I")      # 46 bytes
_MAX_COMMENT = 0xFFFF
_U16, _U32 = 0xFFFF, 0xFFFFFFFF


@dataclass
class _EndRecords:
    this_disk: int
    cd_disk: int
    cd_size: int
    cd_offset: int
    entries: int


def _read_at(file: BinaryIO, position: int, length: int) -> bytes:
    file.seek(position)
    data = file.read(length)
    if len(data) != length:
        raise NotAnArchive("the zip is cut short")
    return data


def _find_end_records(file: BinaryIO, size: int, starts: list[int]) -> _EndRecords:
    window = min(size, _EOCD_STRUCT.size + _MAX_COMMENT)
    tail = _read_at(file, size - window, window)
    at = len(tail)
    while True:
        at = tail.rfind(_EOCD, 0, at)
        if at < 0:
            # The end record is in the last part, so a spanned zip without it lacks that part.
            raise MissingPart("the end record of the spanned zip is not there: "
                              "its last part is missing")
        if at + _EOCD_STRUCT.size <= len(tail):
            _, this_disk, cd_disk, _, entries, cd_size, cd_offset, comment_len = \
                _EOCD_STRUCT.unpack_from(tail, at)
            if at + _EOCD_STRUCT.size + comment_len == len(tail):
                break
    end = _EndRecords(this_disk, cd_disk, cd_size, cd_offset, entries)

    locator_at = at - _LOCATOR64_STRUCT.size
    if locator_at >= 0 and tail[locator_at:locator_at + 4] == _LOCATOR64:
        _, disk64, offset64, _ = _LOCATOR64_STRUCT.unpack_from(tail, locator_at)
        if disk64 >= len(starts):
            raise MissingPart("a part of the spanned zip is missing")
        record = _read_at(file, starts[disk64] + offset64, _EOCD64_STRUCT.size)
        sig, _, _, _, this_disk, cd_disk, _, entries, cd_size, cd_offset = \
            _EOCD64_STRUCT.unpack(record)
        if sig != _EOCD64:
            raise NotAnArchive("the zip64 end record is damaged")
        end = _EndRecords(this_disk, cd_disk, cd_size, cd_offset, entries)
    return end


def _split_extra(extra: bytes) -> list[tuple[int, bytes]]:
    fields, position = [], 0
    while position + 4 <= len(extra):
        tag, length = struct.unpack_from("<HH", extra, position)
        fields.append((tag, extra[position + 4:position + 4 + length]))
        position += 4 + length
    return fields


def _rewrite_central_directory(raw: bytes, starts: list[int]) -> tuple[bytes, int]:
    """The central directory with each entry's disk and offset made absolute. Returns it and its count."""
    out: list[bytes] = []
    position, count = 0, 0
    while position < len(raw):
        if raw[position:position + 4] != _CENTRAL or position + 46 > len(raw):
            raise NotAnArchive("the central directory of the zip is damaged")
        fields = list(_CENTRAL_STRUCT.unpack_from(raw, position))
        (_, _, _, _, _, _, _, _, csize, usize, name_len, extra_len, comment_len,
         disk, _, _, offset) = fields
        body_at = position + 46
        name = raw[body_at:body_at + name_len]
        extra = raw[body_at + name_len:body_at + name_len + extra_len]
        comment = raw[body_at + name_len + extra_len:body_at + name_len + extra_len + comment_len]
        position = body_at + name_len + extra_len + comment_len

        others: list[tuple[int, bytes]] = []
        zip64 = b""
        for tag, data in _split_extra(extra):
            if tag == 1:
                zip64 = data
            else:
                others.append((tag, data))
        # The ZIP64 extra holds, in this order, each field whose 4-byte value is all ones.
        cursor = 0

        def take(sentinel: bool, width: int) -> int | None:
            nonlocal cursor
            if not sentinel:
                return None
            value = int.from_bytes(zip64[cursor:cursor + width], "little")
            cursor += width
            return value

        real_usize = take(usize == _U32, 8)
        real_csize = take(csize == _U32, 8)
        real_offset = take(offset == _U32, 8)
        real_disk = take(disk == _U16, 4)
        if real_offset is not None:
            offset = real_offset
        if real_disk is not None:
            disk = real_disk
        if disk >= len(starts):
            raise MissingPart("a part of the spanned zip is missing")
        absolute = starts[disk] + offset

        new_zip64 = b""
        if real_usize is not None:
            new_zip64 += struct.pack("<Q", real_usize)
        if real_csize is not None:
            new_zip64 += struct.pack("<Q", real_csize)
        if absolute >= _U32:
            new_zip64 += struct.pack("<Q", absolute)
        new_extra = b"".join(struct.pack("<HH", tag, len(data)) + data for tag, data in others)
        if new_zip64:
            new_extra += struct.pack("<HH", 1, len(new_zip64)) + new_zip64
        fields[10], fields[11], fields[12] = len(name), len(new_extra), len(comment)
        fields[13] = 0
        fields[16] = min(absolute, _U32)
        out.append(_CENTRAL_STRUCT.pack(*fields) + name + new_extra + comment)
        count += 1
    return b"".join(out), count


def _end_records(count: int, cd_start: int, cd_size: int) -> bytes:
    """The end records of a one-disk zip, with the ZIP64 ones if a number does not fit."""
    needs64 = count >= _U16 or cd_start >= _U32 or cd_size >= _U32
    records = b""
    if needs64:
        record_at = cd_start + cd_size
        records += _EOCD64_STRUCT.pack(_EOCD64, 44, 45, 45, 0, 0, count, count, cd_size, cd_start)
        records += _LOCATOR64_STRUCT.pack(_LOCATOR64, 0, record_at, 1)
        return records + _EOCD_STRUCT.pack(_EOCD, 0, 0, _U16, _U16, _U32, _U32, 0)
    return _EOCD_STRUCT.pack(_EOCD, 0, 0, count, count, cd_size, cd_start, 0)


class SpannedZipView(io.RawIOBase):
    """The joined parts of a spanned zip as one zip, readable by ``zipfile`` (ZIP64 too).

    ``file`` is the joined bytes (the byte space of the remote file, or the
    plaintext of it); ``part_sizes`` the size of each part, in order. Raises
    ``MissingPart`` if the zip says it has more parts than were given, and
    ``NotAnArchive`` if the end records or the central directory are damaged.
    """

    def __init__(self, file: BinaryIO, part_sizes: list[int]) -> None:
        super().__init__()
        self._file = file
        self.part_sizes = list(part_sizes)
        starts = [0, *itertools.accumulate(self.part_sizes)]
        size = starts.pop()
        if size == 0:
            raise NotAnArchive("the zip is empty")
        end = _find_end_records(file, size, starts)
        if end.this_disk + 1 != len(starts):
            raise MissingPart(f"the spanned zip has {end.this_disk + 1} parts, "
                              f"but {len(starts)} were given")
        if end.cd_disk >= len(starts):
            raise MissingPart("a part of the spanned zip is missing")
        cd_start = starts[end.cd_disk] + end.cd_offset
        if cd_start + end.cd_size > size:
            raise NotAnArchive("the central directory of the zip is cut short")
        central, count = _rewrite_central_directory(
            _read_at(file, cd_start, end.cd_size), starts)
        self._body_size = cd_start
        self._tail = central + _end_records(count, cd_start, len(central))
        self._size = cd_start + len(self._tail)
        self._position = 0
        self._starts = starts

    def part_of(self, offset: int) -> int:
        """The index of the part that holds byte ``offset`` of the joined bytes."""
        return bisect.bisect_right(self._starts, offset) - 1

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def readinto(self, buffer: bytearray | memoryview) -> int:  # type: ignore[override]
        if self.closed:
            raise ValueError("read of a closed file")
        view = memoryview(buffer).cast("B")
        filled = 0
        while filled < len(view) and self._position < self._size:
            if self._position < self._body_size:
                want = min(len(view) - filled, self._body_size - self._position)
                self._file.seek(self._position)
                data = self._file.read(want)
                if not data:
                    break
            else:
                start = self._position - self._body_size
                data = self._tail[start:start + len(view) - filled]
            view[filled:filled + len(data)] = data
            filled += len(data)
            self._position += len(data)
        return filled

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        if self.closed:
            raise ValueError("seek of a closed file")
        if whence == os.SEEK_SET:
            position = offset
        elif whence == os.SEEK_CUR:
            position = self._position + offset
        elif whence == os.SEEK_END:
            position = self._size + offset
        else:
            raise ValueError(f"whence must be 0, 1 or 2, not {whence}")
        if position < 0:
            raise ValueError(f"negative seek position {position}")
        self._position = position
        return position

    def tell(self) -> int:
        return self._position
