"""Errors of the library. No message names a path on the local disk (R-EVT-3)."""

from __future__ import annotations


class RemoteFileSystemError(Exception):
    """The base of every error the library raises on purpose."""


class FetchError(RemoteFileSystemError):
    """One fetch did not give its bytes.

    ``transient`` says whether trying again may work: a dropped connection or
    a 503 is transient, a 404 is not.
    """

    def __init__(self, message: str, *, transient: bool) -> None:
        super().__init__(message)
        self.transient = transient


class RemoteChanged(FetchError):
    """The remote file changed while it was downloaded: a full answer to a ranged request, or another size.

    Never transient: the bytes already fetched belong to the old file.
    """

    def __init__(self, part: int) -> None:
        super().__init__("the remote file changed", transient=False)
        self.part = part


class DownloadFailed(RemoteFileSystemError):
    """The download stopped: a chunk failed for good, or it was closed.

    ``chunk`` is the index of the chunk that failed, or None if the download
    was closed or failed before any chunk.
    """

    def __init__(self, chunk: int | None, why: str) -> None:
        where = f"chunk {chunk}: " if chunk is not None else ""
        super().__init__(f"download failed: {where}{why}")
        self.chunk = chunk
        self.why = why


class NotEnoughSpace(RemoteFileSystemError):
    """The disk does not have room for the rest of the download."""

    def __init__(self, needed: int | None = None, free: int | None = None) -> None:
        if needed is None or free is None:
            super().__init__("not enough disk space")
        else:
            super().__init__(f"not enough disk space: {needed:,} bytes needed, {free:,} free")
        self.needed = needed
        self.free = free


class ReadTimeout(RemoteFileSystemError):
    """A read waited longer than its timeout for a chunk to arrive."""

    def __init__(self, chunk: int, timeout: float) -> None:
        super().__init__(f"chunk {chunk} did not arrive within {timeout:g} s")
        self.chunk = chunk
        self.timeout = timeout


class ArchiveError(RemoteFileSystemError):
    """An archive, or one entry of it, cannot be read.

    ``why`` never holds a local path, a password or a key.
    """

    def __init__(self, why: str) -> None:
        super().__init__(why)
        self.why = why


class NotAnArchive(ArchiveError):
    """The bytes cannot be opened as the format that was said: cut short, or a damaged index."""


class WrongPassword(ArchiveError):
    """An archive needs a password and has none, or the one given is wrong."""


class MissingPart(ArchiveError):
    """A spanned zip has fewer parts than its end record says."""


class DecryptError(ArchiveError):
    """The caller's decryption failed: wrong key, not authentic, cut short, or the hook raised."""


class UnsafePath(ArchiveError):
    """An entry name that could leave the store: absolute, ``..``, a drive, a NUL, or empty."""


class Cancelled(RemoteFileSystemError):
    """The work was cancelled by the caller."""


class Busy(RemoteFileSystemError):
    """The writer lock of a remote file was not had within ``lock_timeout``: another process builds it."""


class InvalidTransition(RemoteFileSystemError):
    """An event the current state of a version does not accept (a programming error)."""

    def __init__(self, state: str, event: str) -> None:
        super().__init__(f"{state} does not accept {event}")
        self.state = state
        self.event = event


class StaleSpec(RemoteFileSystemError):
    """The spec is older than a complete version of the cache, and ``older_spec`` is ``"error"``."""

    def __init__(self, requested: int, serving: int) -> None:
        super().__init__(f"version {requested} is older than the cached version {serving}")
        self.requested = requested
        self.serving = serving


class EntryNotFound(RemoteFileSystemError):
    """There is no such leaf in this version of the remote file."""

    def __init__(self, path: str, id: str = "") -> None:
        super().__init__(f"no entry {path!r} in {id}" if id else f"no entry {path!r}")
        self.path = path


class EntryUnavailable(RemoteFileSystemError):
    """The leaf failed, or the build ended before it was stored. ``why`` names no local path."""

    def __init__(self, path: str, why: str, id: str = "") -> None:
        super().__init__(f"entry {path!r}{' in ' + id if id else ''} is unavailable: {why}")
        self.path = path
        self.why = why


class LeafTimeout(RemoteFileSystemError, TimeoutError):
    """A read waited longer than its timeout for a leaf to be stored."""

    def __init__(self, path: str, timeout: float) -> None:
        super().__init__(f"entry {path!r} was not stored within {timeout:g} s")
        self.path = path
        self.timeout = timeout


class LeafDamaged(RemoteFileSystemError):
    """The stored bytes of a leaf do not decompress (a checksum, or a cut-short frame)."""

    def __init__(self, path: str) -> None:
        super().__init__(f"the stored copy of {path!r} is damaged")
        self.path = path


class Closed(RemoteFileSystemError):
    """The ``RemoteFileSystem``, or the handle, was closed."""
