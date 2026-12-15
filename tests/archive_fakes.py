"""Fakes for the archive tests: a recording visitor, and a real file-level decryptor."""

from __future__ import annotations

import io
import threading
from collections.abc import Callable
from typing import Any

from Cryptodome.Cipher import AES

from remotefilesystem.archives import (
    Ciphertext,
    Decryption,
    Entry,
    FileDecryptor,
    RandomAccessDecryption,
)
from remotefilesystem.errors import ArchiveError
from remotefilesystem.spec import RemoteFileSpec

NONCE = 12
TAG = 16


class MemorySink:
    """A sink into memory that says what happened to it."""

    def __init__(self, visitor: RecordingVisitor, entry: Entry) -> None:
        self.visitor = visitor
        self.entry = entry
        self.buffer = io.BytesIO()

    def write(self, data: bytes) -> None:
        self.visitor.note("write", self.entry)
        self.buffer.write(data)

    def close(self) -> None:
        self.visitor.note("close", self.entry)
        self.visitor.closed.append((self.entry.path, self.buffer.getvalue()))

    def abort(self) -> None:
        self.visitor.note("abort", self.entry)
        self.visitor.aborted.append(self.entry.path)


class RecordingVisitor:
    """Wants the entries a predicate says; keeps every call, and the thread of each.

    - ``events``: ``(call, path)`` in order, ``call`` being wants, open, write, close, abort, failed.
    - ``closed``: ``(path, bytes)`` of each sink closed, in order. ``files``: the same as a dict.
    - ``failures``: ``(path, error)``.
    """

    def __init__(self, wanted: Callable[[Entry], bool] = lambda entry: True) -> None:
        self._wanted = wanted
        self.events: list[tuple[str, str]] = []
        self.closed: list[tuple[str, bytes]] = []
        self.aborted: list[str] = []
        self.failures: list[tuple[str, ArchiveError]] = []
        self.threads: set[int] = set()
        self._opened: list[MemorySink] = []

    def note(self, call: str, entry: Entry) -> None:
        self.threads.add(threading.get_ident())
        self.events.append((call, entry.path))

    @property
    def files(self) -> dict[str, bytes]:
        return dict(self.closed)

    @property
    def paths(self) -> list[str]:
        return [path for path, _ in self.closed]

    def wants(self, entry: Entry) -> bool:
        self.note("wants", entry)
        return self._wanted(entry)

    def open(self, entry: Entry) -> MemorySink:
        self.note("open", entry)
        sink = MemorySink(self, entry)
        self._opened.append(sink)
        return sink

    def failed(self, entry: Entry, error: ArchiveError) -> None:
        self.note("failed", entry)
        self.failures.append((entry.path, error))

    def assert_balanced(self) -> None:
        """Every opened sink ended with exactly one of close or abort."""
        closes = [p for c, p in self.events if c == "close"]
        aborts = [p for c, p in self.events if c == "abort"]
        opens = [p for c, p in self.events if c == "open"]
        assert sorted(closes + aborts) == sorted(opens), (opens, closes, aborts)


# --- A real file-level decryption, in the test format --------------------------------

class GcmDecryption(Decryption):
    """Stream decryption of ``nonce (12) | AES-256-GCM ciphertext | tag (16)``."""

    def __init__(self, key: bytes, owner: TestGcmDecryptor) -> None:
        self._key = key
        self._owner = owner
        self._buffer = b""
        self._cipher: Any = None

    def update(self, data: bytes) -> bytes:
        self._owner.note("update")
        self._buffer += data
        if self._cipher is None:
            if len(self._buffer) < NONCE:
                return b""
            self._cipher = AES.new(self._key, AES.MODE_GCM, nonce=self._buffer[:NONCE])
            self._buffer = self._buffer[NONCE:]
        ready = self._buffer[:-TAG]
        self._buffer = self._buffer[len(ready):]
        return bytes(self._cipher.decrypt(ready)) if ready else b""

    def finish(self) -> bytes:
        self._owner.note("finish")
        if self._cipher is None or len(self._buffer) != TAG:
            raise ValueError("cut short")
        self._cipher.verify(self._buffer)
        return b""


class GcmRandomAccess(RandomAccessDecryption):
    """Plaintext at any offset: AES-CTR from counter ``2 + block``, as GCM does."""

    def __init__(self, ciphertext: Ciphertext, key: bytes, owner: TestGcmDecryptor) -> None:
        super().__init__(ciphertext)
        self._key = key
        self._owner = owner
        owner.note("random_access")
        self._nonce: bytes | None = None  # read at the first read: opening waits for no chunk

    @property
    def size(self) -> int:
        return self.ciphertext.size - NONCE - TAG

    def read(self, offset: int, length: int) -> bytes:
        self._owner.note("read")
        if offset < 0 or length < 0 or offset + length > self.size:
            raise ValueError("outside the plaintext")
        if self._nonce is None:
            self._nonce = self.read_cipher(0, NONCE)
        block = offset // 16
        raw = self.read_cipher(NONCE + block * 16, offset + length - block * 16)
        cipher = AES.new(self._key, AES.MODE_CTR, nonce=self._nonce, initial_value=2 + block)
        return bytes(cipher.decrypt(raw))[offset - block * 16:]


class TestGcmDecryptor(FileDecryptor):
    """The test format's hook: ``.enc`` files, with random access.

    ``calls`` lists ``(what, thread id)`` for update, finish, random_access and read.
    """
    __test__ = False

    def __init__(self, key: bytes, suffix: str = ".enc") -> None:
        self.key = key
        self.suffix = suffix
        self.calls: list[tuple[str, int]] = []
        self.decryptions: list[str] = []
        self._lock = threading.Lock()

    def note(self, what: str) -> None:
        with self._lock:
            self.calls.append((what, threading.get_ident()))

    def threads_of(self, what: str) -> set[int]:
        return {thread for call, thread in self.calls if call == what}

    def plain_name(self, name: str) -> str | None:
        return name[:-len(self.suffix)] if name.endswith(self.suffix) else None

    def decryption(self, spec: RemoteFileSpec, path: str) -> Decryption:
        with self._lock:
            self.decryptions.append(path)
        return GcmDecryption(self.key, self)

    def random_access(self, spec: RemoteFileSpec, path: str,
                      ciphertext: Ciphertext) -> RandomAccessDecryption | None:
        return GcmRandomAccess(ciphertext, self.key, self)


class StreamOnlyDecryptor(TestGcmDecryptor):
    """The same, with the default ``random_access``: stream only."""
    __test__ = False

    def random_access(self, spec: RemoteFileSpec, path: str,
                      ciphertext: Ciphertext) -> RandomAccessDecryption | None:
        return None


class SparseFile(io.RawIOBase):
    """A huge file of zeros with some bytes written at some positions: for offsets above 4 GiB."""

    def __init__(self, size: int, patches: dict[int, bytes]) -> None:
        super().__init__()
        self.size = size
        self.patches = patches
        self._position = 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def seek(self, offset: int, whence: int = 0) -> int:
        self._position = {0: offset, 1: self._position + offset, 2: self.size + offset}[whence]
        return self._position

    def tell(self) -> int:
        return self._position

    def readinto(self, buffer: Any) -> int:
        view = memoryview(buffer).cast("B")
        count = max(0, min(len(view), self.size - self._position))
        view[:count] = bytes(count)
        for start, data in self.patches.items():
            lo, hi = max(start, self._position), min(start + len(data), self._position + count)
            if lo < hi:
                view[lo - self._position:hi - self._position] = data[lo - start:hi - start]
        self._position += count
        return count


# --- The generated remote files --------------------------------------------------------

def remote_of(mock_data: tuple[Any, dict], name: str) -> dict:
    return next(r for r in mock_data[1]["remote_files"] if r["name"] == name)


def remote_parts(mock_data: tuple[Any, dict], name: str) -> list[bytes]:
    root = mock_data[0]
    return [(root / part["url"].lstrip("/")).read_bytes() for part in remote_of(mock_data, name)["parts"]]


def file_key(mock_data: tuple[Any, dict]) -> bytes:
    return bytes.fromhex(mock_data[1]["file_key"])


def assert_matches(files: dict[str, bytes], expected: dict[str, dict], only: set[str] | None = None) -> None:
    """``files`` hold exactly the manifest's entries (or those in ``only``), byte for byte."""
    import hashlib
    names = set(expected) if only is None else only
    assert set(files) == names
    for path in names:
        assert len(files[path]) == expected[path]["size"], path
        assert hashlib.sha256(files[path]).hexdigest() == expected[path]["sha256"], path
