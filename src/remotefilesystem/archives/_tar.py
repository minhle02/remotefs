"""Tar, plain or gzip- or xz-compressed, read as a stream."""

from __future__ import annotations

import lzma
import tarfile
import zlib
from collections.abc import Iterator
from typing import BinaryIO

from remotefilesystem.errors import ArchiveError, NotAnArchive

from ._formats import Format
from ._model import BLOCK_SIZE, Entry, Visitor, clean_path, extract_into, log

_MODES = {Format.TAR: "r|", Format.TAR_GZ: "r|gz", Format.TAR_XZ: "r|xz"}
_STREAM_ERRORS = (tarfile.TarError, EOFError, zlib.error, lzma.LZMAError)


class TarReader:
    """Reads a tar once, in order. It has no index, so ``list`` gives None.

    A damaged stream aborts the entry being read, then raises ``ArchiveError``;
    the entries before it stay closed.
    """

    def __init__(self, file: BinaryIO, format: Format = Format.TAR) -> None:
        if format not in _MODES:
            raise ValueError(f"not a tar format: {format}")
        self.format = format
        self._file = file

    def list(self) -> None:
        return None

    def extract(self, visitor: Visitor) -> None:
        self._file.seek(0)
        try:
            archive = tarfile.open(fileobj=self._file, mode=_MODES[self.format])  # type: ignore[call-overload]
        except _STREAM_ERRORS as error:
            raise NotAnArchive(f"not a readable tar ({type(error).__name__})") from None
        try:
            with archive:
                for member in archive:
                    if not member.isreg():
                        if not member.isdir():
                            log.warning("skipping %s: not a regular file", member.name)
                        continue
                    entry = Entry(clean_path(member.name), member.size)
                    extract_into(visitor, entry, lambda member=member: _blocks(archive, member))  # type: ignore[misc]
        except _STREAM_ERRORS as error:
            raise ArchiveError(f"the tar is damaged or cut short ({type(error).__name__})") from None


def _blocks(archive: tarfile.TarFile, member: tarfile.TarInfo) -> Iterator[bytes]:
    stream = archive.extractfile(member)
    if stream is None:
        return
    while block := stream.read(BLOCK_SIZE):
        yield block
