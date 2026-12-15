"""Every state with every event (the table of §2), and what each ``enter`` and ``exit`` do."""

from __future__ import annotations

import pytest

from cache_fakes import FakeVersionContext
from remotefilesystem.cache._events import (
    Begin,
    Delete,
    Deleted,
    Expire,
    Fail,
    Finish,
    Lease,
    Supersede,
)
from remotefilesystem.cache._states import (
    Absent,
    Building,
    Complete,
    Deleting,
    Failed,
    Superseded,
    VersionState,
)
from remotefilesystem.errors import InvalidTransition

EVENTS = [Begin(), Finish(), Fail("why"), Supersede(), Expire(), Delete(), Deleted(), Lease()]
STATES = [Absent, Building, Failed, Complete, Superseded, Deleting]
X = "refused"
FREE = "free"            # Deleting if the lease is free, else None
STAY = None

# state -> the outcome for Begin, Finish, Fail, Supersede, Expire, Delete, Deleted, Lease
TABLE: dict[type[VersionState], list] = {
    Absent:     [Building, X, X, X, STAY, STAY, X, X],
    Building:   [Building, Complete, Failed, X, FREE, X, X, X],
    Failed:     [Building, X, X, X, FREE, X, X, X],
    Complete:   [X, X, X, Superseded, FREE, X, X, STAY],
    Superseded: [X, X, X, X, FREE, FREE, X, STAY],
    Deleting:   ["delete-then-build", X, X, X, FREE, FREE, Absent, X],
}

CELLS = [(state, event, TABLE[state][i]) for state in STATES for i, event in enumerate(EVENTS)]


def test_the_table_has_48_cells():
    assert len(CELLS) == 48


def _handle(state: VersionState, event):
    return getattr(state, f"handle_{event.name}")(event)


@pytest.mark.parametrize("state, event, expected", CELLS,
                         ids=[f"{s.__name__}-{type(e).__name__}" for s, e, _ in CELLS])
def test_every_cell_of_the_table(state, event, expected):
    context = FakeVersionContext()
    machine_state = state(context)
    if expected == X:
        with pytest.raises(InvalidTransition) as error:
            _handle(machine_state, event)
        assert str(error.value) == f"{state.__name__} does not accept {type(event).__name__}"
        assert context.calls == []
    elif expected == FREE:
        assert _handle(machine_state, event) is Deleting          # the lease is free
        assert context.calls == [("try_take_lease_exclusive",)]
        busy = FakeVersionContext(lease_free=False)
        assert _handle(state(busy), event) is None                # not free: nothing changes
        assert busy.calls == [("try_take_lease_exclusive",)]
    elif expected == "delete-then-build":
        assert _handle(machine_state, event) is Building
        assert context.names() == ["try_take_lease_exclusive", "delete_folder", "delete_rows"]
    else:
        assert _handle(machine_state, event) is expected
        assert context.calls == []


def test_deleting_that_begins_raises_when_the_lease_is_not_free_or_the_folder_stays():
    busy = FakeVersionContext(lease_free=False)
    with pytest.raises(OSError):
        Deleting(busy).handle_begin(Begin())
    stuck = FakeVersionContext(folder_deletes=False)
    with pytest.raises(OSError):
        Deleting(stuck).handle_begin(Begin())
    assert "delete_rows" not in stuck.names()


def test_deleting_that_already_holds_the_lease_takes_it_again_at_once():
    context = FakeVersionContext()
    state = Deleting(context)
    assert state.handle_delete(Delete()) is Deleting
    context.lease_free = False                       # held already: still yes
    assert state.handle_expire(Expire()) is Deleting


# --- enter and exit ------------------------------------------------------------------------

def test_absent_enter_deletes_the_rows_and_the_lease_file():
    context = FakeVersionContext()
    Absent(context).enter()
    assert context.calls == [("delete_rows",), ("delete_lease_file",)]


def test_building_enter_saves_first_then_makes_folders_then_cleans():
    context = FakeVersionContext()
    Building(context).enter()
    assert context.calls == [("save_state", "building", None), ("make_folders",), ("clean_for_resume",)]
    Building(context).exit()
    assert len(context.calls) == 3


def test_fail_why_reaches_failed_enter():
    context = FakeVersionContext()
    state = Building(context)
    assert state.handle_fail(Fail("disk full")) is Failed
    Failed(context).enter()
    assert context.calls == [("save_state", "failed", "disk full")]


def test_complete_enter_saves_then_deletes_chunks_then_supersedes_older():
    context = FakeVersionContext(now=42.0)
    Complete(context).enter()
    assert context.calls == [("save_state", "complete", None, 42.0), ("delete_download_and_spool",),
                             ("supersede_older",)]


def test_superseded_enter_saves_then_posts_delete():
    context = FakeVersionContext(forward=False)
    Superseded(context).enter()
    assert context.calls == [("save_state", "superseded", None), ("post", Delete())]


def test_deleting_enter_saves_deletes_the_folder_and_posts_deleted():
    context = FakeVersionContext(forward=False)
    Deleting(context).enter()
    assert context.calls == [("save_state", "deleting", None), ("delete_folder",), ("post", Deleted())]


def test_deleting_enter_with_a_folder_that_will_not_go_posts_nothing():
    context = FakeVersionContext(forward=False, folder_deletes=False)
    Deleting(context).enter()
    assert context.calls == [("save_state", "deleting", None), ("delete_folder",)]
    assert context.posted == []


def test_deleting_exit_releases_the_lease():
    context = FakeVersionContext()
    Deleting(context).exit()
    assert context.calls == [("release_lease",)]


def test_the_states_have_the_names_that_are_saved():
    assert [s.name for s in STATES] == ["absent", "building", "failed", "complete", "superseded", "deleting"]
