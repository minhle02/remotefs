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

    def __init__(self, needed: int, free: int) -> None:
        super().__init__(f"not enough disk space: {needed:,} bytes needed, {free:,} free")
        self.needed = needed
        self.free = free


class ReadTimeout(RemoteFileSystemError):
    """A read waited longer than its timeout for a chunk to arrive."""

    def __init__(self, chunk: int, timeout: float) -> None:
        super().__init__(f"chunk {chunk} did not arrive within {timeout:g} s")
        self.chunk = chunk
        self.timeout = timeout
