"""Names on disk (R-CACHE-1): cleaned, and never able to leave their folder."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from remotefilesystem.spec import RemoteFileSpec

_MAX = 48
_BAD = re.compile(r"[^A-Za-z0-9._-]")
_DEVICES = frozenset({"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
                     | {f"COM{i}" for i in range(1, 10)} | {f"LPT{i}" for i in range(1, 10)})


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
    target = root / relative
    if not target.resolve().is_relative_to(root.resolve()):
        raise ValueError("the path leaves the folder")
    return target
