"""A lease keeps a version from being deleted while it is read (R-LOCK-4)."""

from __future__ import annotations

from types import TracebackType

from ._oslock import FileLock


class Lease:
    """A shared lock on ``v<version>.lease``, held until ``close``; a crash lets it go."""

    def __init__(self, version: int, lock: FileLock) -> None:
        self.version = version
        self._lock = lock

    def close(self) -> None:
        self._lock.release()

    def __enter__(self) -> Lease:
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None,
                 tb: TracebackType | None) -> None:
        self.close()
