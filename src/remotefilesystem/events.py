"""The events of a remote file: its download, its transcoding and its end (R-EVT-1)."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class EntryAdded:
    """A leaf to store was found. ``size`` is None if it is not known (a decrypted entry)."""

    path: str
    size: int | None


@dataclass(frozen=True)
class EntryCompleted:
    """The ``.zst`` of a leaf is whole."""

    path: str


@dataclass(frozen=True)
class EntryFailed:
    """An entry, an inner archive or a part set could not be stored. ``why`` names no local path."""

    path: str
    why: str


@dataclass(frozen=True)
class PartFailed:
    """A part of the remote file, by its name, is not authentic (R-TX-8c)."""

    name: str
    why: str


TranscodeEvent = EntryAdded | EntryCompleted | EntryFailed | PartFailed


@dataclass(frozen=True)
class Downloading:
    """Progress of the download, in bytes of the remote file."""

    bytes_done: int
    bytes_total: int


@dataclass(frozen=True)
class Completed:
    """The version is complete. The last event of a remote file that was built."""


@dataclass(frozen=True)
class Failed:
    """The build ended without completing the version. The last event. ``why`` names no local path."""

    why: str


Event = Downloading | EntryAdded | EntryCompleted | EntryFailed | PartFailed | Completed | Failed
