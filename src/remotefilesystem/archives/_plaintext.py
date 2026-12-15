"""The plaintext of a remote file whose parts are encrypted on their own (R-TX-8d, R-TX-8e)."""

from __future__ import annotations

import bisect
import io
import itertools
import os
from collections.abc import Callable, Collection, Sequence
from pathlib import Path
from typing import BinaryIO, Protocol

from remotefilesystem.errors import Cancelled, DecryptError
from remotefilesystem.spec import RemoteFileSpec

from ._decrypt import (
    BLOCK_SIZE,
    Ciphertext,
    DecryptingReader,
    FileDecryptor,
    RandomAccessDecryption,
    guarded,
)

_MAX_READ = 64 * 1024  # a read of the plaintext asks the download for no more than this


class _Piece(Protocol):
    """One part of the plaintext, readable at any offset."""

    size: int

    def read(self, offset: int, length: int) -> bytes: ...


class RangePiece(io.RawIOBase):
    """``size`` bytes of ``source`` from ``start``, as a file of its own (a view, no copy).

    Every read seeks ``source`` first, so the source may be shared with other
    users on the same thread. ``read(offset, length)`` is the random access of
    ``_Piece``; ``read(n)`` and ``readinto`` are the sequential read of a file.
    """

    def __init__(self, source: BinaryIO, start: int, size: int) -> None:
        super().__init__()
        self._source = source
        self._start = start
        self.size = size
        self._position = 0

    def readable(self) -> bool:
        return True

    def pread(self, offset: int, length: int) -> bytes:
        length = max(0, min(length, self.size - offset))
        if length == 0:
            return b""
        self._source.seek(self._start + offset)
        pieces: list[bytes] = []
        while length > 0:
            piece = self._source.read(length)
            if not piece:
                break
            pieces.append(piece)
            length -= len(piece)
        return b"".join(pieces)

    def readinto(self, buffer: bytearray | memoryview) -> int:  # type: ignore[override]
        view = memoryview(buffer).cast("B")
        data = self.pread(self._position, len(view))
        view[:len(data)] = data
        self._position += len(data)
        return len(data)


class PlainPiece:
    """A plain part of the remote file, or a spooled file, as a piece."""

    def __init__(self, source: BinaryIO, start: int, size: int) -> None:
        self._range = RangePiece(source, start, size)
        self.size = size

    def read(self, offset: int, length: int) -> bytes:
        return self._range.pread(offset, length)


class UnreadablePiece:
    """A part that is not authentic: a hole. Its range is there, but every read of it fails.

    ``PlainPartsFile`` never crosses the edge of a piece in one call, so a
    buffered read-ahead of what comes before the hole never touches it.
    """

    def __init__(self, name: str, size: int) -> None:
        self._name = name
        self.size = size

    def read(self, offset: int, length: int) -> bytes:
        raise DecryptError(f"{self._name}: not authentic")


class _EncryptedPiece:
    """An encrypted part, read through its hook. A hook that raises is a ``DecryptError``."""

    def __init__(self, decryption: RandomAccessDecryption, path: str) -> None:
        self._decryption = decryption
        self._path = path
        self.size = guarded(path, "random access failed", lambda: decryption.size)

    def read(self, offset: int, length: int) -> bytes:
        length = max(0, min(length, self.size - offset))
        if length == 0:
            return b""
        data = guarded(self._path, "random access failed",
                       lambda: self._decryption.read(offset, length))
        if len(data) != length:
            raise DecryptError(f"{self._path}: random access gave the wrong length")
        return data


class PlainPartsFile(io.RawIOBase):
    """The plaintext of every part, joined: a seekable file."""

    def __init__(self, pieces: Sequence[_Piece]) -> None:
        super().__init__()
        self._pieces = pieces
        self._starts = [0, *itertools.accumulate(piece.size for piece in pieces)]
        self.size = self._starts.pop()
        self._position = 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def readinto(self, buffer: bytearray | memoryview) -> int:  # type: ignore[override]
        """Reads from one piece at most, and at most 64 KiB, so a read waits for few chunks.

        Wrap it in ``io.BufferedReader`` for reads that cross the edge of a piece.
        """
        if self.closed:
            raise ValueError("read of a closed file")
        view = memoryview(buffer).cast("B")
        if self._position >= self.size or len(view) == 0:
            return 0
        index = bisect.bisect_right(self._starts, self._position) - 1
        piece = self._pieces[index]
        offset = self._position - self._starts[index]
        data = piece.read(offset, min(len(view), piece.size - offset, _MAX_READ))
        view[:len(data)] = data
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
            position = self.size + offset
        else:
            raise ValueError(f"whence must be 0, 1 or 2, not {whence}")
        if position < 0:
            raise ValueError(f"negative seek position {position}")
        self._position = position
        return position

    def tell(self) -> int:
        return self._position


class HoleTolerantReader(io.BufferedReader):
    """A buffered read of a ``PlainPartsFile`` that gives what comes before a hole.

    A plain ``BufferedReader.read(n)`` that meets a hole after some bytes
    raises and the bytes are lost. Here the bytes are returned (a short read,
    which every reader accepts) and the next read raises ``DecryptError``. So a
    reader that asks for a large block (``py7zr`` asks for megabytes) still
    gets everything before the hole, and what it decodes from it.
    """

    def read(self, size: int | None = -1) -> bytes:
        if size is None or size < 0:
            return super().read()
        chunks: list[bytes] = []
        remaining = size
        while remaining > 0:
            try:
                block = self.read1(remaining)
            except DecryptError:
                if chunks:
                    break
                raise
            if not block:
                break
            chunks.append(block)
            remaining -= len(block)
        return b"".join(chunks)


class Plaintext:
    """The plaintext of a remote file, for the readers.

    ``file`` is seekable. ``part_sizes`` are the plaintext sizes of the parts
    (a spanned zip needs them). ``failed`` are the indexes of the parts known
    not to be authentic when it was opened: their range is a hole, and a read
    that needs a byte of it raises ``DecryptError``.

    With ``random_access``, ``file`` may be read while the download runs, what
    it gives is not yet verified, and ``verify()`` must be run (on a thread of
    its own): it returns when every encrypted part has been checked, with the
    indexes of those that are not authentic (it does not stop at the first).
    Without it, ``file`` holds verified bytes only and ``verify()`` returns
    ``[]`` at once. ``close()`` closes the files; deleting the spool is the
    caller's.
    """

    def __init__(self, file: BinaryIO, part_sizes: list[int], random_access: bool,
                 verify: Callable[[Callable[[], bool] | None], list[int]] | None = None,
                 closers: list[Callable[[], None]] | None = None,
                 failed: list[int] | None = None) -> None:
        self.file = file
        self.part_sizes = part_sizes
        self.random_access = random_access
        self.failed = failed or []
        self._verify = verify
        self._closers = closers or []

    def verify(self, cancelled: Callable[[], bool] | None = None) -> list[int]:
        """Check every encrypted part; the indexes of those not authentic, in order.

        A hook error that is not about authenticity (a failed download) raises.
        ``cancelled`` is asked between blocks: when it says True, ``Cancelled`` is raised.
        """
        return self._verify(cancelled) if self._verify is not None else []

    def close(self) -> None:
        self.file.close()
        for close in self._closers:
            close()
        self._closers = []


def _part_names(spec: RemoteFileSpec) -> list[str]:
    return [part.name or part.ref for part in spec.parts]


def _starts(spec: RemoteFileSpec) -> list[int]:
    return [0, *itertools.accumulate(part.size for part in spec.parts)][:-1]


def _encrypted(spec: RemoteFileSpec, decryptor: FileDecryptor | None) -> list[int]:
    if decryptor is None:
        return []
    return [i for i, name in enumerate(_part_names(spec)) if decryptor.plain_name(name) is not None]


def copy_in_blocks(source: io.RawIOBase | BinaryIO, target: BinaryIO) -> int:
    """Copy ``source`` to ``target`` in 1 MiB blocks; returns the bytes copied."""
    total = 0
    while block := source.read(BLOCK_SIZE):
        target.write(block)
        total += len(block)
    return total


def decrypt_parts(source: BinaryIO, spec: RemoteFileSpec, decryptor: FileDecryptor | None,
                  spool: Path) -> tuple[list[int], list[int]]:
    """Write the plaintext of every part, in order, to ``spool``.

    Returns the plain sizes and the indexes of the parts that are not authentic.
    An encrypted part passes through a ``DecryptingReader``; if it raises
    ``DecryptError`` the part is noted (its size is the bytes ``update`` gave),
    and the next one goes on. A plain part is copied as it is.
    """
    sizes: list[int] = []
    failed: list[int] = []
    with open(spool, "wb") as out:
        for i, (name, start, part) in enumerate(zip(_part_names(spec), _starts(spec), spec.parts)):
            piece: io.RawIOBase = RangePiece(source, start, part.size)
            if decryptor is not None and decryptor.plain_name(name) is not None:
                try:
                    decryption = guarded(name, "decryption failed",
                                         lambda name=name: decryptor.decryption(spec, name))  # type: ignore[misc]
                except DecryptError:
                    sizes.append(0)
                    failed.append(i)
                    continue
                piece = DecryptingReader(piece, decryption, name)
            total = 0
            try:
                while block := piece.read(BLOCK_SIZE):
                    out.write(block)
                    total += len(block)
            except DecryptError:
                failed.append(i)
            sizes.append(total)
    return sizes, failed


def verify_parts(source: BinaryIO, spec: RemoteFileSpec, decryptor: FileDecryptor,
                 encrypted: list[int], cancelled: Callable[[], bool] | None = None) -> list[int]:
    """Run ``update`` and ``finish`` over each encrypted part, in order; the plaintext is dropped.

    Returns the indexes of the parts that are not authentic.
    """
    names, starts = _part_names(spec), _starts(spec)
    failed: list[int] = []
    for i in encrypted:
        try:
            decryption = guarded(names[i], "decryption failed",
                                 lambda i=i: decryptor.decryption(spec, names[i]))  # type: ignore[misc]
            reader = DecryptingReader(RangePiece(source, starts[i], spec.parts[i].size),
                                      decryption, names[i])
            while reader.read(BLOCK_SIZE):
                if cancelled is not None and cancelled():
                    raise Cancelled()
        except DecryptError:
            failed.append(i)
    return failed


def open_plaintext(open_source: Callable[[], BinaryIO], spec: RemoteFileSpec,
                   decryptor: FileDecryptor | None, spool: Path,
                   unreadable: Collection[int] = ()) -> Plaintext:
    """The plaintext of the remote file, for the readers.

    ``open_source()`` gives a new file over the downloaded bytes (the session's
    ``open``); each thread that reads gets its own. With no encrypted part, the
    plaintext is the source itself. With random access for every encrypted part,
    it is read at random, from the download (``Plaintext.verify`` checks it);
    the parts in ``unreadable`` (the ones a first ``verify`` found not authentic)
    are holes, and ``verify`` skips them.
    Otherwise it is decrypted in order into ``spool``, which this returns only once
    it is all there and checked. A part that is not authentic is a hole there
    too, and is in ``Plaintext.failed``.
    """
    encrypted = _encrypted(spec, decryptor)
    if not encrypted or decryptor is None:
        source = open_source()
        return Plaintext(source, [part.size for part in spec.parts], random_access=False)

    names, starts = _part_names(spec), _starts(spec)
    holes = sorted(set(unreadable) & set(encrypted))
    source = open_source()
    try:
        pieces: list[_Piece] = []
        for i, part in enumerate(spec.parts):
            if i not in encrypted:
                pieces.append(PlainPiece(source, starts[i], part.size))
                continue
            ciphertext = Ciphertext(source, starts[i], part.size)
            access = guarded(names[i], "random access failed",
                             lambda i=i, c=ciphertext: decryptor.random_access(spec, names[i], c))  # type: ignore[misc]
            if access is None:
                break
            if i in holes:
                pieces.append(UnreadablePiece(names[i], guarded(
                    names[i], "random access failed", lambda access=access: access.size)))  # type: ignore[misc]
            else:
                pieces.append(_EncryptedPiece(access, names[i]))
        else:
            to_check = [i for i in encrypted if i not in holes]

            def verify(cancelled: Callable[[], bool] | None) -> list[int]:
                checking = open_source()
                try:
                    return verify_parts(checking, spec, decryptor, to_check, cancelled)
                finally:
                    checking.close()

            file = HoleTolerantReader(PlainPartsFile(pieces), buffer_size=BLOCK_SIZE)
            return Plaintext(file, [piece.size for piece in pieces], random_access=True,
                             verify=verify, closers=[source.close], failed=holes)
        # Stream: decrypt in order into the spool, once all the bytes are there.
        sizes, failed = decrypt_parts(source, spec, decryptor, spool)
        source.close()
    except BaseException:
        source.close()
        raise
    spooled = open(spool, "rb")
    if not failed:
        return Plaintext(spooled, sizes, random_access=False)
    spool_pieces: list[_Piece] = []
    position = 0
    for i, size in enumerate(sizes):
        spool_pieces.append(UnreadablePiece(names[i], size) if i in failed
                            else PlainPiece(spooled, position, size))
        position += size
    file = HoleTolerantReader(PlainPartsFile(spool_pieces), buffer_size=BLOCK_SIZE)
    return Plaintext(file, sizes, random_access=False, closers=[spooled.close], failed=failed)
