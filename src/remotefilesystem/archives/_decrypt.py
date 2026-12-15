"""File-level decryption (R-TX-8): the caller's hook, and the adapters that apply it as a stream.

The library knows no cipher. A hook that raises goes up as ``DecryptError``
with the entry path and the type of the error, never its text, which may hold
key material.
"""

from __future__ import annotations

import io
from abc import ABC, abstractmethod
from collections.abc import Callable
from typing import BinaryIO, TypeVar

from remotefilesystem.errors import DecryptError, RemoteFileSystemError
from remotefilesystem.spec import RemoteFileSpec

from ._model import BLOCK_SIZE, Sink

T = TypeVar("T")


class Ciphertext:
    """The downloaded bytes of one encrypted part, for a ``RandomAccessDecryption``.

    ``source`` is a seekable file over the whole remote file, which waits for
    chunks not yet there; this part is ``size`` bytes from ``start``. It reads
    through ``source``, so only from the thread that owns it.
    """

    def __init__(self, source: BinaryIO, start: int, size: int) -> None:
        self._source = source
        self._start = start
        self.size = size

    def read(self, offset: int, length: int) -> bytes:
        """Exactly ``length`` bytes from ``offset``; ``ValueError`` if that is outside ``size``."""
        if offset < 0 or length < 0 or offset + length > self.size:
            raise ValueError(f"read of {length} bytes at {offset} is outside 0..{self.size}")
        self._source.seek(self._start + offset)
        data = _read_exactly(self._source, length)
        if len(data) != length:
            raise EOFError("the part is shorter than its size")
        return data


def _read_exactly(file: BinaryIO, length: int) -> bytes:
    pieces: list[bytes] = []
    remaining = length
    while remaining > 0:
        piece = file.read(remaining)
        if not piece:
            break
        pieces.append(piece)
        remaining -= len(piece)
    return b"".join(pieces)


class Decryption(ABC):
    """The decryption of one file, as a stream. One thread at a time.

    ``update`` gets the file's ciphertext once, in order, with no gap, no
    overlap and no seek; it may give back less or more plaintext than it got.
    ``finish`` comes once, after the last ``update``, and raises if the file is
    not authentic. Work that is given up drops the object without ``finish``.
    """

    @abstractmethod
    def update(self, data: bytes) -> bytes: ...

    @abstractmethod
    def finish(self) -> bytes: ...


class RandomAccessDecryption(ABC):
    """The plaintext of one encrypted part, readable at any offset (R-TX-8e).

    One thread at a time: the one that reads the archive. What ``read`` gives is
    not verified; the stream ``Decryption`` of the same file checks it.
    """

    def __init__(self, ciphertext: Ciphertext) -> None:
        self.ciphertext = ciphertext

    def read_cipher(self, offset: int, length: int) -> bytes:
        """Ciphertext of this part. Waits for chunks not yet downloaded."""
        return self.ciphertext.read(offset, length)

    @property
    @abstractmethod
    def size(self) -> int:
        """The size of the plaintext."""

    @abstractmethod
    def read(self, offset: int, length: int) -> bytes:
        """Exactly ``length`` bytes of plaintext from ``offset``, inside ``size``."""


class FileDecryptor(ABC):
    """The caller's scheme. One for the library, shared by every file and thread."""

    @abstractmethod
    def plain_name(self, name: str) -> str | None:
        """The name of the file once decrypted, or None if it is not encrypted."""

    @abstractmethod
    def decryption(self, spec: RemoteFileSpec, path: str) -> Decryption:
        """Start decrypting one file. May be called from several threads at once."""

    def random_access(self, spec: RemoteFileSpec, path: str,
                      ciphertext: Ciphertext) -> RandomAccessDecryption | None:
        """Random access to one encrypted part, or None (the default): stream only."""
        return None


def guarded(path: str, what: str, call: Callable[[], T]) -> T:
    """Run a call into the caller's hook; whatever it raises becomes ``DecryptError``.

    The library's own errors (a failed download, say) pass as they are.
    """
    try:
        return call()
    except RemoteFileSystemError:
        raise
    except Exception as error:
        raise DecryptError(f"{path}: {what} ({type(error).__name__})") from None


class DecryptingSink:
    """A ``Sink`` that decrypts what is written to it into another sink.

    ``close`` writes the rest and closes ``sink`` only if the file is
    authentic. If the hook raises, ``sink`` is aborted and ``DecryptError``
    is raised; ``abort`` then does nothing more, so ``sink`` ends once.
    """

    def __init__(self, sink: Sink, decryption: Decryption, path: str = "") -> None:
        self._sink = sink
        self._decryption = decryption
        self._path = path
        self._ended = False

    def write(self, data: bytes) -> None:
        try:
            plain = guarded(self._path, "decryption failed", lambda: self._decryption.update(data))
        except Exception:
            self.abort()
            raise
        if plain:
            self._sink.write(plain)

    def close(self) -> None:
        try:
            rest = guarded(self._path, "not authentic", self._decryption.finish)
        except Exception:
            self.abort()
            raise
        if rest:
            self._sink.write(rest)
        self._ended = True
        self._sink.close()

    def abort(self) -> None:
        if not self._ended:
            self._ended = True
            self._sink.abort()


class DecryptingReader(io.RawIOBase):
    """The plaintext of ``source`` as a readable, not seekable file.

    ``source`` is read in order; ``finish`` is called at its end, and raises
    ``DecryptError`` from there if the file is not authentic.
    """

    def __init__(self, source: BinaryIO | io.RawIOBase, decryption: Decryption,
                 path: str = "") -> None:
        super().__init__()
        self._source = source
        self._decryption = decryption
        self._path = path
        self._pending = b""
        self._finished = False

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: bytearray | memoryview) -> int:  # type: ignore[override]
        view = memoryview(buffer).cast("B")
        while not self._pending and not self._finished and len(view) > 0:
            block = self._source.read(BLOCK_SIZE)
            if block:
                self._pending = guarded(self._path, "decryption failed",
                                        lambda: self._decryption.update(block))
            else:
                self._finished = True
                self._pending = guarded(self._path, "not authentic", self._decryption.finish)
        count = min(len(view), len(self._pending))
        view[:count] = self._pending[:count]
        self._pending = self._pending[count:]
        return count
