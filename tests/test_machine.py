"""The ``StateMachine``: the order of exit and enter, posted events, errors."""

from __future__ import annotations

import pytest

from cache_fakes import FakeVersionContext
from remotefilesystem.cache._events import Begin, Delete, Event, Expire, Finish, Lease
from remotefilesystem.cache._machine import StateMachine
from remotefilesystem.cache._states import Absent, Building, Complete, Deleting, Superseded, VersionState
from remotefilesystem.errors import InvalidTransition

LOG: list[str] = []


class Second(VersionState):
    name = "second"

    def enter(self) -> None:
        LOG.append("enter Second")
        self.context.post(Expire())       # posted from inside enter
        LOG.append("Second.enter done")

    def exit(self) -> None:
        LOG.append("exit Second")

    def handle_expire(self, event: Expire) -> type[VersionState] | None:
        LOG.append("Second handles Expire")
        return None

    def handle_begin(self, event: Begin) -> type[VersionState] | None:
        LOG.append("Second handles Begin")
        return Second

    def handle_lease(self, event: Lease) -> type[VersionState] | None:
        LOG.append("Second handles Lease")
        return None


class First(VersionState):
    name = "first"

    def enter(self) -> None:
        LOG.append("enter First")

    def exit(self) -> None:
        LOG.append("exit First")

    def handle_begin(self, event: Begin) -> type[VersionState] | None:
        LOG.append("First handles Begin")
        return Second

    def handle_lease(self, event: Lease) -> type[VersionState] | None:
        LOG.append("First handles Lease")
        return None

    def handle_finish(self, event: Finish) -> type[VersionState] | None:
        self.context.post(Lease())
        self.context.post(Expire())       # First refuses Expire: after the Lease
        return None


@pytest.fixture(autouse=True)
def _clear():
    LOG.clear()


def test_exit_of_the_old_state_comes_before_enter_of_the_new_one():
    machine = StateMachine(FakeVersionContext(), First)
    machine.dispatch(Begin())
    assert LOG[:3] == ["First handles Begin", "exit First", "enter Second"]
    assert isinstance(machine.state, Second)


def test_events_posted_from_enter_run_after_it_before_dispatch_returns():
    machine = StateMachine(FakeVersionContext(), First)
    machine.dispatch(Begin())
    assert LOG == ["First handles Begin", "exit First", "enter Second", "Second.enter done",
                   "Second handles Expire"]


def test_a_self_transition_runs_exit_and_enter():
    machine = StateMachine(FakeVersionContext(), Second)
    machine.dispatch(Begin())
    assert LOG[:3] == ["Second handles Begin", "exit Second", "enter Second"]


def test_a_handler_returning_none_runs_neither():
    machine = StateMachine(FakeVersionContext(), First)
    machine.dispatch(Lease())
    assert LOG == ["First handles Lease"] and isinstance(machine.state, First)


def test_posted_events_run_in_order_and_an_error_drops_what_came_after():
    machine = StateMachine(FakeVersionContext(), First)
    with pytest.raises(InvalidTransition):
        machine.dispatch(Finish())
    assert LOG == ["First handles Lease"]
    LOG.clear()
    machine.dispatch(Lease())                  # nothing left over from the failed run
    assert LOG == ["First handles Lease"]


def test_a_machine_is_usable_again_after_an_error():
    machine = StateMachine(FakeVersionContext(), First)
    with pytest.raises(InvalidTransition):
        machine.dispatch(Expire())
    machine.dispatch(Begin())
    assert isinstance(machine.state, Second)


def test_load_makes_the_saved_state_without_running_enter():
    context = FakeVersionContext(saved="complete")
    machine = StateMachine.load(context)
    assert isinstance(machine.state, Complete) and context.calls == []
    assert isinstance(StateMachine.load(FakeVersionContext(saved=None)).state, Absent)
    assert isinstance(StateMachine.load(FakeVersionContext(saved="building")).state, Building)


def test_superseded_to_deleting_to_absent_from_one_delete():
    context = FakeVersionContext(saved="superseded")
    machine = StateMachine.load(context)
    machine.dispatch(Delete())
    assert isinstance(machine.state, Absent)
    assert context.names() == ["try_take_lease_exclusive", "save_state", "delete_folder", "post",
                               "release_lease", "delete_rows", "delete_lease_file"]


def test_complete_to_superseded_deletes_in_the_same_dispatch():
    from remotefilesystem.cache._events import Supersede
    context = FakeVersionContext(saved="complete")
    machine = StateMachine.load(context)
    machine.dispatch(Supersede())
    assert isinstance(machine.state, Absent)
    assert ("save_state", "superseded", None) in context.calls
    assert isinstance(Superseded(context), VersionState) and isinstance(Deleting(context), VersionState)


def test_a_busy_lease_leaves_it_superseded():
    context = FakeVersionContext(saved="superseded", lease_free=False)
    machine = StateMachine.load(context)
    machine.dispatch(Delete())
    assert isinstance(machine.state, Superseded)


def test_the_event_type_is_checked_by_its_name():
    class Odd(Event):
        name = "odd"

    machine = StateMachine(FakeVersionContext(), First)
    with pytest.raises(AttributeError):
        machine.dispatch(Odd())
