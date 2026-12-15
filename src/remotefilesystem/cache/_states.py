"""The states of a version (§3.4): one class each. They reach the world only through their context."""

from __future__ import annotations

from abc import ABC
from typing import TYPE_CHECKING, ClassVar

from remotefilesystem.errors import InvalidTransition

from ._events import Begin, Delete, Deleted, Expire, Fail, Finish, Lease, Supersede

if TYPE_CHECKING:
    from ._context import VersionContext


class VersionState(ABC):
    """A state. A handler returns the class of the next state, or None to stay.

    ``enter`` and ``exit`` can each run twice with no harm.
    """

    name: ClassVar[str]

    def __init__(self, context: VersionContext) -> None:
        self.context = context

    def enter(self) -> None:
        pass

    def exit(self) -> None:
        pass

    def _refuse(self, event: object) -> InvalidTransition:
        return InvalidTransition(type(self).__name__, type(event).__name__)

    def handle_begin(self, event: Begin) -> type[VersionState] | None:
        raise self._refuse(event)

    def handle_finish(self, event: Finish) -> type[VersionState] | None:
        raise self._refuse(event)

    def handle_fail(self, event: Fail) -> type[VersionState] | None:
        raise self._refuse(event)

    def handle_supersede(self, event: Supersede) -> type[VersionState] | None:
        raise self._refuse(event)

    def handle_expire(self, event: Expire) -> type[VersionState] | None:
        raise self._refuse(event)

    def handle_delete(self, event: Delete) -> type[VersionState] | None:
        raise self._refuse(event)

    def handle_deleted(self, event: Deleted) -> type[VersionState] | None:
        raise self._refuse(event)

    def handle_lease(self, event: Lease) -> type[VersionState] | None:
        raise self._refuse(event)

    def _delete_if_free(self) -> type[VersionState] | None:
        return Deleting if self.context.try_take_lease_exclusive() else None


class Absent(VersionState):
    name = "absent"

    def enter(self) -> None:
        self.context.delete_rows()
        self.context.delete_lease_file()

    def handle_begin(self, event: Begin) -> type[VersionState] | None:
        return Building

    def handle_expire(self, event: Expire) -> type[VersionState] | None:
        return None

    def handle_delete(self, event: Delete) -> type[VersionState] | None:
        return None


class Building(VersionState):
    name = "building"

    def enter(self) -> None:
        self.context.save_state("building")
        self.context.make_folders()
        self.context.clean_for_resume()

    def handle_begin(self, event: Begin) -> type[VersionState] | None:
        return Building

    def handle_finish(self, event: Finish) -> type[VersionState] | None:
        return Complete

    def handle_fail(self, event: Fail) -> type[VersionState] | None:
        self.context.why = event.why
        return Failed

    def handle_expire(self, event: Expire) -> type[VersionState] | None:
        return self._delete_if_free()


class Failed(VersionState):
    name = "failed"

    def enter(self) -> None:
        self.context.save_state("failed", why=self.context.why)

    def handle_begin(self, event: Begin) -> type[VersionState] | None:
        return Building

    def handle_expire(self, event: Expire) -> type[VersionState] | None:
        return self._delete_if_free()


class Complete(VersionState):
    name = "complete"

    def enter(self) -> None:
        self.context.save_state("complete", completed=self.context.clock())
        self.context.delete_download_and_spool()
        self.context.supersede_older()

    def handle_supersede(self, event: Supersede) -> type[VersionState] | None:
        return Superseded

    def handle_expire(self, event: Expire) -> type[VersionState] | None:
        return self._delete_if_free()

    def handle_lease(self, event: Lease) -> type[VersionState] | None:
        return None


class Superseded(VersionState):
    name = "superseded"

    def enter(self) -> None:
        self.context.save_state("superseded")
        self.context.post(Delete())

    def handle_delete(self, event: Delete) -> type[VersionState] | None:
        return self._delete_if_free()

    def handle_expire(self, event: Expire) -> type[VersionState] | None:
        return self._delete_if_free()

    def handle_lease(self, event: Lease) -> type[VersionState] | None:
        return None


class Deleting(VersionState):
    name = "deleting"

    def enter(self) -> None:
        self.context.save_state("deleting")
        if self.context.delete_folder():
            self.context.post(Deleted())

    def exit(self) -> None:
        self.context.release_lease()

    def handle_deleted(self, event: Deleted) -> type[VersionState] | None:
        return Absent

    def handle_delete(self, event: Delete) -> type[VersionState] | None:
        return self._delete_if_free()

    def handle_expire(self, event: Expire) -> type[VersionState] | None:
        return self._delete_if_free()

    def handle_begin(self, event: Begin) -> type[VersionState] | None:
        if not self.context.try_take_lease_exclusive() or not self.context.delete_folder():
            raise OSError("the old folder of this version cannot be deleted yet")
        self.context.delete_rows()
        return Building


STATES: dict[str, type[VersionState]] = {
    state.name: state for state in (Absent, Building, Failed, Complete, Superseded, Deleting)
}
