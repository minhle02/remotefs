"""The events of a version's life (§3.4). Each has the ``name`` of its handler."""

from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar


class Event:
    name: ClassVar[str]


@dataclass(frozen=True)
class Begin(Event):
    name: ClassVar[str] = "begin"


@dataclass(frozen=True)
class Finish(Event):
    name: ClassVar[str] = "finish"


@dataclass(frozen=True)
class Fail(Event):
    name: ClassVar[str] = "fail"
    why: str = ""


@dataclass(frozen=True)
class Supersede(Event):
    name: ClassVar[str] = "supersede"


@dataclass(frozen=True)
class Expire(Event):
    name: ClassVar[str] = "expire"


@dataclass(frozen=True)
class Delete(Event):
    name: ClassVar[str] = "delete"


@dataclass(frozen=True)
class Deleted(Event):
    name: ClassVar[str] = "deleted"


@dataclass(frozen=True)
class Lease(Event):
    name: ClassVar[str] = "lease"
