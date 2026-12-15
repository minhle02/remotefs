"""What every reader shares: entries, sinks, visitors and the push loop."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Protocol

from remotefilesystem.errors import ArchiveError

from ._formats import Format

BLOCK_SIZE = 1024 * 1024
log = logging.getLogger("remotefilesystem.archives")

PasswordProvider = Callable[[], str | None]


@dataclass(frozen=True)
class Entry:
    """One regular file of an archive. ``path`` uses ``/`` and has no leading ``./``."""

    path: str
    size: int | None
    encrypted: bool = False


def clean_path(name: str) -> str:
    """The entry path of an archive member name: ``\\`` to ``/``, no leading ``./``."""
    path = name.replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return path


class Sink(Protocol):
    """Where the bytes of one entry go. Ends with exactly one of ``close`` or ``abort``."""

    def write(self, data: bytes) -> None: ...

    def close(self) -> None: ...

    def abort(self) -> None: ...


class Visitor(Protocol):
    """The caller's side of ``ArchiveReader.extract``."""

    def wants(self, entry: Entry) -> bool: ...

    def open(self, entry: Entry) -> Sink: ...

    def failed(self, entry: Entry, error: ArchiveError) -> None: ...


class ArchiveReader(Protocol):
    format: Format

    def list(self) -> list[Entry] | None:
        """The entries from the archive's index, or None if it has none (tar)."""
        ...

    def extract(self, visitor: Visitor) -> None:
        """Push each file's bytes into the visitor's sinks, in archive order.

        Raises ``ArchiveError`` when the archive cannot go on.
        """
        ...


class PasswordOnce:
    """Asks the provider at most once, and keeps its answer (even None)."""

    def __init__(self, provider: PasswordProvider | None) -> None:
        self._provider = provider
        self._asked = False
        self._value: str | None = None

    def __call__(self) -> str | None:
        if not self._asked:
            self._asked = True
            self._value = self._provider() if self._provider is not None else None
        return self._value


def extract_into(visitor: Visitor, entry: Entry, read_blocks: Callable[[], Iterable[bytes]]) -> None:
    """Give one entry to the visitor, if it wants it.

    An ``ArchiveError`` in the entry (from the blocks, or from the sink, such as a
    ``DecryptError``) aborts the sink and goes to ``visitor.failed``; the caller
    reads on. Anything else aborts the sink and goes on up.
    """
    if not visitor.wants(entry):
        return
    sink = visitor.open(entry)
    try:
        for block in read_blocks():
            sink.write(block)
        sink.close()
    except ArchiveError as error:
        sink.abort()
        visitor.failed(entry, error)
    except BaseException:
        sink.abort()
        raise
