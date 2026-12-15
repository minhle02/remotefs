"""A lock the OS holds for the process: a crashed process holds nothing (R-LOCK-1)."""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import IO

_POLL = 0.05


class FileLock:
    """A shared or exclusive lock on a file, on its own open file.

    Two ``FileLock`` on one path conflict even in one process, as two processes would.
    """

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._file: IO[bytes] | None = None

    @property
    def held(self) -> bool:
        return self._file is not None

    def acquire(self, shared: bool, timeout: float) -> bool:
        """Take the lock, trying every 50 ms for ``timeout`` seconds (0: one try). False if not had."""
        if self._file is not None:
            raise RuntimeError("the lock is already held")
        file = open(self.path, "a+b")
        deadline = time.monotonic() + timeout
        try:
            while True:
                if _try_lock(file, shared):
                    self._file = file
                    return True
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(_POLL, remaining))
        except BaseException:
            file.close()
            raise
        file.close()
        return False

    def release(self) -> None:
        """Let the lock go. Harmless if not held."""
        file, self._file = self._file, None
        if file is None:
            return
        try:
            _unlock(file)
        finally:
            file.close()

    def remove(self) -> None:
        """Let the lock go and delete its file. Harmless if not held.

        Windows cannot delete a file this process has open, so there the file goes after the lock is let go
        (a process that took the lock in between keeps the file: the delete fails and is left to a later sweep).
        Elsewhere the file goes first, while the lock is still held.
        """
        file, self._file = self._file, None
        if file is None:
            return
        try:
            if sys.platform != "win32":
                self.path.unlink(missing_ok=True)
            _unlock(file)
        finally:
            file.close()
        if sys.platform == "win32":
            try:
                self.path.unlink(missing_ok=True)
            except OSError:
                pass


def unlink_retry(path: Path, wait: float = 1.0) -> None:
    """Delete ``path`` (missing is fine). On Windows a file may stay open a moment after its owner closed it
    (a virus scanner, a closing sqlite connection): try again for ``wait`` seconds, then raise."""
    deadline = time.monotonic() + wait
    while True:
        try:
            path.unlink(missing_ok=True)
            return
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.02)


if sys.platform == "win32":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    _LOCKFILE_FAIL_IMMEDIATELY = 0x1
    _LOCKFILE_EXCLUSIVE_LOCK = 0x2
    _ERROR_LOCK_VIOLATION = 33

    class _Overlapped(ctypes.Structure):
        _fields_ = [("Internal", ctypes.c_void_p), ("InternalHigh", ctypes.c_void_p),
                    ("Offset", wintypes.DWORD), ("OffsetHigh", wintypes.DWORD),
                    ("hEvent", wintypes.HANDLE)]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.LockFileEx.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                                     wintypes.DWORD, ctypes.POINTER(_Overlapped)]
    _kernel32.LockFileEx.restype = wintypes.BOOL
    _kernel32.UnlockFileEx.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
                                       wintypes.DWORD, ctypes.POINTER(_Overlapped)]
    _kernel32.UnlockFileEx.restype = wintypes.BOOL

    def _try_lock(file: IO[bytes], shared: bool) -> bool:
        handle = msvcrt.get_osfhandle(file.fileno())
        flags = _LOCKFILE_FAIL_IMMEDIATELY | (0 if shared else _LOCKFILE_EXCLUSIVE_LOCK)
        if _kernel32.LockFileEx(handle, flags, 0, 1, 0, ctypes.byref(_Overlapped())):
            return True
        if ctypes.get_last_error() == _ERROR_LOCK_VIOLATION:
            return False
        raise ctypes.WinError(ctypes.get_last_error())

    def _unlock(file: IO[bytes]) -> None:
        handle = msvcrt.get_osfhandle(file.fileno())
        _kernel32.UnlockFileEx(handle, 0, 1, 0, ctypes.byref(_Overlapped()))
else:
    import fcntl

    def _try_lock(file: IO[bytes], shared: bool) -> bool:
        try:
            fcntl.flock(file.fileno(), (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True

    def _unlock(file: IO[bytes]) -> None:
        fcntl.flock(file.fileno(), fcntl.LOCK_UN)
