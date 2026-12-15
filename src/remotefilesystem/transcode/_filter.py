"""``PathFilter``: globs on entry paths (R-FILTER-1)."""

from __future__ import annotations

import re
from collections.abc import Iterable
from functools import lru_cache

_ANY = "**"


@lru_cache(maxsize=1024)
def _segment(pattern: str) -> re.Pattern[str]:
    """``*`` any characters but ``/``, ``?`` one; everything else as it is."""
    parts = [".*" if c == "*" else "." if c == "?" else re.escape(c) for c in pattern]
    return re.compile("".join(parts), re.DOTALL)


def _matches(pattern: tuple[str, ...], path: tuple[str, ...]) -> bool:
    """The whole path, segment by segment; ``**`` as a segment is any number, none included."""
    if not pattern:
        return not path
    head = pattern[0]
    if head == _ANY:
        return any(_matches(pattern[1:], path[i:]) for i in range(len(path) + 1))
    return bool(path) and _segment(head).fullmatch(path[0]) is not None \
        and _matches(pattern[1:], path[1:])


def _could_match_below(pattern: tuple[str, ...], path: tuple[str, ...]) -> bool:
    """Whether some path ``path/<more>`` (at least one more segment) matches ``pattern``."""
    if not path:
        return bool(pattern)
    if not pattern:
        return False
    head = pattern[0]
    if head == _ANY:
        return _could_match_below(pattern[1:], path) or _could_match_below(pattern, path[1:])
    return _segment(head).fullmatch(path[0]) is not None \
        and _could_match_below(pattern[1:], path[1:])


def _split(pattern: str) -> tuple[str, ...]:
    return tuple(segment for segment in pattern.split("/") if segment)


class PathFilter:
    """Which leaves are stored, and which archives are worth entering.

    A pattern matches the whole entry path; case matters.
    """

    def __init__(self, include: Iterable[str] = ("**",), exclude: Iterable[str] = ()) -> None:
        self._include = [_split(pattern) for pattern in include]
        self._exclude = [_split(pattern) for pattern in exclude]

    def stores(self, path: str) -> bool:
        """Some include matches ``path``, and no exclude does."""
        segments = _split(path)
        return (any(_matches(pattern, segments) for pattern in self._include)
                and not any(_matches(pattern, segments) for pattern in self._exclude))

    def may_enter(self, path: str) -> bool:
        """Some include could match a path below ``path/``, and no exclude covers all of it."""
        segments = _split(path)
        if not any(_could_match_below(pattern, segments) for pattern in self._include):
            return False
        return not any(self._covers(pattern, segments) for pattern in self._exclude)

    @staticmethod
    def _covers(pattern: tuple[str, ...], path: tuple[str, ...]) -> bool:
        """An exclude ending in ``/**`` whose head matches ``path`` or a folder above it."""
        if not pattern or pattern[-1] != _ANY:
            return False
        head = pattern[:-1]
        return any(_matches(head, path[:k]) for k in range(len(path) + 1))
