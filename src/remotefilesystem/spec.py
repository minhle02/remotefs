"""The caller's description of a remote file (INTENT §4)."""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import unquote, urlparse


@dataclass(frozen=True)
class Part:
    """One part of a remote file: what the fetcher needs to find it, its size and its name.

    ``name`` is the part's file name, which file-level decryption uses. Left
    out, it is the last segment of the URL path of ``ref`` (unquoted), or
    ``ref`` itself if that is empty.
    """

    ref: str
    size: int
    name: str | None = None

    def __post_init__(self) -> None:
        if not self.ref:
            raise ValueError("a part needs a ref")
        if self.size < 0:
            raise ValueError(f"a part's size cannot be negative: {self.size}")
        if self.name is None:
            object.__setattr__(self, "name", unquote(urlparse(self.ref).path.rsplit("/", 1)[-1])
                               or self.ref)
        elif not self.name:
            raise ValueError("a part's name cannot be empty")


@dataclass(frozen=True)
class RemoteFileSpec:
    """A remote file: one archive (all its parts, in archive order) or one plain file.

    All parts together are one byte space: part 2 starts at the byte after the
    last of part 1.
    """

    id: str
    version: int
    parts: tuple[Part, ...]
    size_in_bytes: int
    prefix: str = ""
    include: tuple[str, ...] = ("**",)
    exclude: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        # Lists are accepted and kept as tuples, so the spec stays hashable.
        for name in ("parts", "include", "exclude"):
            object.__setattr__(self, name, tuple(getattr(self, name)))
        if not self.id:
            raise ValueError("a spec needs an id")
        if not self.parts:
            raise ValueError("a spec needs at least one part")
        total = sum(part.size for part in self.parts)
        if total != self.size_in_bytes:
            raise ValueError(f"size_in_bytes is {self.size_in_bytes:,}, "
                             f"but the parts add up to {total:,}")
