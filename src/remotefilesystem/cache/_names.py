"""Names on disk (R-CACHE-1): cleaned, and never able to leave their folder."""

from __future__ import annotations

import hashlib
import ntpath
import os
import re
import sys
from pathlib import Path

from remotefilesystem.spec import RemoteFileSpec

_MAX = 48
_BAD = re.compile(r"[^A-Za-z0-9._-]")
_DEVICES = frozenset({"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
                     | {f"COM{i}" for i in range(1, 10)} | {f"LPT{i}" for i in range(1, 10)})
_DEVICE_NAMES = frozenset({"CON", "PRN", "AUX", "NUL"}
                          | {f"COM{i}" for i in range(1, 10)} | {f"LPT{i}" for i in range(1, 10)})
_FORBIDDEN = frozenset('<>:"|?*\\')
_MAX_SEGMENT = 120
_HASHED = re.compile(r"~[0-9a-f]{8}$")
_LONG_PREFIX = "\\\\?\\"


def clean_name(text: str) -> str:
    """A name safe on every file system; ``a/b`` and ``a_b`` stay different (a hash is added)."""
    cleaned = _BAD.sub("_", text).strip(". ")
    if len(cleaned) > _MAX:
        cleaned = cleaned[:_MAX]
    if cleaned != text:
        digest = hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:8]
        cleaned = f"{cleaned or '_'}~{digest}"
    if cleaned.split(".", 1)[0].upper() in _DEVICES:
        cleaned = f"_{cleaned}"
    return cleaned or "_"


def remote_folder_name(spec: RemoteFileSpec) -> str:
    if not spec.prefix:
        return clean_name(spec.id)
    return f"{clean_name(spec.prefix)}-{clean_name(spec.id)}"


def safe_join(root: Path, relative: str) -> Path:
    """``root / relative``, refusing a path that leaves ``root``."""
    # Lexical, not ``resolve()``: on Windows ``resolve`` expands 8.3 short names only for what exists, so the
    # answer changed while another thread made the folder. The names come from ``disk_path``; no link is followed.
    target = root / relative
    if not Path(os.path.normpath(target)).is_relative_to(Path(os.path.normpath(root))):
        raise ValueError("the path leaves the folder")
    return target


def portable(segment: str) -> bool:
    """True if ``segment`` is a valid file name on every OS (§3.1 of phase 06)."""
    if len(segment) > _MAX_SEGMENT or segment.endswith((".", " ")):
        return False
    if any(c in _FORBIDDEN or ord(c) < 32 for c in segment):
        return False
    return segment.split(".", 1)[0].upper() not in _DEVICE_NAMES


def disk_segment(segment: str) -> str:
    """``segment`` if it is portable, else its cleaned name; the result always differs from every portable name."""
    if portable(segment) or segment in ("", ".", ".."):     # these three stay, so ``safe_join`` refuses them
        return segment
    cleaned = clean_name(segment)
    if not _HASHED.search(cleaned):     # a device name is only prefixed by ``clean_name``: add the hash too
        digest = hashlib.sha256(segment.encode("utf-8", "surrogatepass")).hexdigest()[:8]
        cleaned = f"{cleaned}~{digest}"
    return cleaned


def disk_path(entry_path: str) -> str:
    """The name of an entry path on disk, the same on every OS: each segment through ``disk_segment``."""
    return "/".join(disk_segment(segment) for segment in entry_path.split("/"))


def long_path(path: Path | str) -> Path:
    """On Windows, the absolute path with the long-path prefix, so 260 characters are no limit; elsewhere ``path``."""
    if sys.platform != "win32":
        return Path(path)
    text = str(path)
    if text.startswith(_LONG_PREFIX):
        return Path(text)
    text = ntpath.abspath(text).replace("/", "\\")          # ntpath: the same as os.path on Windows
    if text.startswith("\\\\"):                  # a share: \\server\share\x
        return Path(_LONG_PREFIX + "UNC\\" + text[2:])
    return Path(_LONG_PREFIX + text)
