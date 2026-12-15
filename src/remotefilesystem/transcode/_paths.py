"""Entry names: ``safe_path``, and ``PathRegistry`` for names that are one file on some disks."""

from __future__ import annotations

import re
import threading

from remotefilesystem.errors import UnsafePath

_NAME_LIMIT = 200
_DRIVE = re.compile(r"^[A-Za-z]:")


def _unsafe(name: str, why: str) -> UnsafePath:
    return UnsafePath(f"unsafe entry name ({why}): {name[:_NAME_LIMIT]}")


def safe_path(name: str) -> str:
    """The entry path of an archive member name, safe to put under a folder.

    ``name`` is a phase 02 entry path (``/``, no leading ``./``). ``.`` segments
    and repeated ``/`` are dropped. Raises ``UnsafePath`` for an absolute path, a
    drive, a ``..`` segment, a NUL, or a name with nothing left.
    """
    if "\0" in name:
        raise _unsafe(name, "NUL")
    if name.startswith("/"):
        raise _unsafe(name, "absolute")
    if _DRIVE.match(name):
        raise _unsafe(name, "drive")
    segments = [segment for segment in name.split("/") if segment not in ("", ".")]
    if any(segment == ".." for segment in segments):
        raise _unsafe(name, "..")
    if not segments:
        raise _unsafe(name, "empty")
    return "/".join(segments)


class PathRegistry:
    """The first leaf with a path, case ignored, gets it."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._claimed: dict[str, str] = {}      # case-folded path -> the path as claimed

    def claim(self, path: str) -> bool:
        key = path.casefold()
        with self._lock:
            if key in self._claimed:
                return False
            self._claimed[key] = path
            return True

    def is_same_file(self, path: str) -> bool:
        """Whether the claim that holds ``path`` was made with this very spelling."""
        with self._lock:
            return self._claimed.get(path.casefold()) == path
