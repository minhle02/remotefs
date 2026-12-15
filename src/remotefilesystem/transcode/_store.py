"""Where the leaves go: ``LeafStore``, and ``FolderStore`` for tests and for phase 04 to wrap."""

from __future__ import annotations

import os
from pathlib import Path
from typing import BinaryIO, Protocol

from remotefilesystem.cache._names import long_path


class LeafStore(Protocol):
    """One ``.zst`` per leaf. Each path is used by one sink at a time."""

    def is_complete(self, path: str) -> bool: ...

    def open_leaf(self, path: str) -> BinaryIO:
        """A file to write the leaf's ``.zst`` into; it is not complete until ``commit``."""
        ...

    def commit(self, path: str, size: int) -> None:
        """The file is whole: ``size`` is the leaf's plaintext size."""
        ...

    def discard(self, path: str) -> None:
        """Delete what there is of the leaf, whole or not."""
        ...


class FolderStore:
    """``root/<path>.zst.part`` while written, ``root/<path>.zst`` once committed."""

    def __init__(self, root: Path) -> None:
        self.root = long_path(root)

    def _target(self, path: str) -> Path:
        target = self.root / f"{path}.zst"
        if not target.resolve().is_relative_to(self.root.resolve()):
            raise ValueError("the path leaves the store")
        return target

    def is_complete(self, path: str) -> bool:
        return self._target(path).is_file()

    def open_leaf(self, path: str) -> BinaryIO:
        part = self._part(path)
        part.parent.mkdir(parents=True, exist_ok=True)
        return open(part, "wb")

    def commit(self, path: str, size: int) -> None:
        os.replace(self._part(path), self._target(path))

    def discard(self, path: str) -> None:
        self._part(path).unlink(missing_ok=True)
        self._target(path).unlink(missing_ok=True)

    def _part(self, path: str) -> Path:
        return self._target(path).with_name(self._target(path).name + ".part")
