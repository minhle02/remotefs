"""The events of the transcoder (R-EVT-1). Phase 05 adds the ones of the download."""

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
