"""EventLedger: the events of a run stay in step across the two passes."""

from __future__ import annotations

import threading

from remotefilesystem.events import EntryAdded, EntryCompleted, EntryFailed, PartFailed
from remotefilesystem.transcode._ledger import EventLedger
from transcode_fakes import EventLog


def make() -> tuple[EventLedger, EventLog]:
    log = EventLog()
    return EventLedger(log), log


def test_a_second_added_for_a_path_is_dropped():
    ledger, log = make()
    ledger.send(EntryAdded("a", 1))
    ledger.send(EntryAdded("a", 2))
    ledger.send(EntryAdded("b", None))
    assert log.events == [EntryAdded("a", 1), EntryAdded("b", None)]


def test_a_second_end_for_a_path_is_dropped_whichever_it_is():
    ledger, log = make()
    ledger.send(EntryAdded("a", 1))
    ledger.send(EntryCompleted("a"))
    ledger.send(EntryCompleted("a"))
    ledger.send(EntryFailed("a", "late"))
    ledger.send(EntryFailed("b", "no add before"))
    ledger.send(EntryFailed("b", "again"))
    ledger.send(EntryAdded("b", 1))     # a path that has ended is not added
    assert log.events == [EntryAdded("a", 1), EntryCompleted("a"), EntryFailed("b", "no add before")]


def test_the_second_pass_picks_up_where_the_first_stopped():
    ledger, log = make()
    ledger.send(EntryAdded("a", 1))       # first pass: held, never completed
    ledger.send(EntryAdded("a", 1))       # second pass
    ledger.send(EntryCompleted("a"))
    assert log.events == [EntryAdded("a", 1), EntryCompleted("a")]


def test_a_part_fails_once():
    ledger, log = make()
    ledger.send(PartFailed("p.002", "not authentic"))
    ledger.send(PartFailed("p.002", "not authentic"))
    ledger.send(PartFailed("p.003", "not authentic"))
    assert log.parts_failed == ["p.002", "p.003"]


def test_close_open_entries_fails_exactly_the_paths_added_and_not_ended():
    ledger, log = make()
    for path in "abcd":
        ledger.send(EntryAdded(path, None))
    ledger.send(EntryCompleted("a"))
    ledger.send(EntryFailed("b", "why"))
    ledger.send(EntryFailed("e", "never added"))
    ledger.close_open_entries("cut off")
    assert log.events[-2:] == [EntryFailed("c", "cut off"), EntryFailed("d", "cut off")]
    ledger.close_open_entries("again")
    assert len(log.events) == 9     # nothing more
    log.assert_ordered()


def test_the_callback_is_called_with_no_lock_held():
    log = EventLog()
    holder: dict[str, EventLedger] = {}
    seen: list[str] = []

    def callback(event) -> None:
        # Sending from the callback would deadlock if the ledger held its lock.
        worker = threading.Thread(target=lambda: holder["ledger"].send(EntryAdded("inner", None)))
        worker.start()
        worker.join(2)
        assert not worker.is_alive()
        seen.append(type(event).__name__)

    holder["ledger"] = EventLedger(callback)
    holder["ledger"].send(EntryAdded("outer", None))
    assert seen == ["EntryAdded", "EntryAdded"]
    del log


def test_it_is_exact_under_eight_threads():
    ledger, log = make()
    barrier = threading.Barrier(8)

    def work() -> None:
        barrier.wait()
        for i in range(100):
            ledger.send(EntryAdded(f"p{i}", None))
            ledger.send(EntryCompleted(f"p{i}"))

    threads = [threading.Thread(target=work) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(log.events) == 200
    log.assert_ordered()
