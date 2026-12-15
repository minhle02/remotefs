"""Gate: a leaf completes only once its bytes are trusted (R-TX-8e)."""

from __future__ import annotations

import threading

from remotefilesystem.events import EntryCompleted
from remotefilesystem.transcode._gate import Gate
from transcode_fakes import EventLog, MemoryStore


def make() -> tuple[Gate, MemoryStore, EventLog]:
    store, log = MemoryStore(), EventLog()
    return Gate(store, log), store, log


def prepare(store: MemoryStore, *paths: str) -> None:
    for path in paths:
        store.written[path] = b"zst"


def test_not_held_it_commits_at_once_and_says_so():
    gate, store, log = make()
    prepare(store, "a", "b")
    gate.complete("a", 10)
    assert store.calls == [("commit", "a")] and log.events == [EntryCompleted("a")]
    gate.complete("b", 5)
    assert store.sizes == {"a": 10, "b": 5} and gate.committed == 2


def test_held_nothing_is_committed_until_open_and_then_all_in_order():
    gate, store, log = make()
    gate.hold()
    assert gate.held
    prepare(store, "a", "b", "c")
    for path in "abc":
        gate.complete(path, 1)
    assert store.calls == [] and log.events == [] and set(store.written) == {"a", "b", "c"}
    gate.open()
    assert not gate.held
    assert store.calls == [("commit", "a"), ("commit", "b"), ("commit", "c")]
    assert log.events == [EntryCompleted(p) for p in "abc"]
    prepare(store, "d")
    gate.complete("d", 1)       # later ones pass at once
    assert store.calls[-1] == ("commit", "d") and log.events[-1] == EntryCompleted("d")


def test_discard_all_discards_what_was_held_and_everything_after_without_an_event():
    gate, store, log = make()
    gate.hold()
    prepare(store, "a", "b")
    gate.complete("a", 1)
    gate.complete("b", 1)
    gate.discard_all()
    assert store.calls == [("discard", "a"), ("discard", "b")] and store.written == {}
    prepare(store, "c")
    gate.complete("c", 1)
    assert store.calls[-1] == ("discard", "c") and "c" not in store.written
    assert log.events == [] and gate.committed == 0
    gate.open()                  # the second pass: leaves commit again
    prepare(store, "a")
    gate.complete("a", 1)
    assert store.committed("a") == 1 and log.events == [EntryCompleted("a")]


def test_eight_threads_completing_while_it_opens_commit_each_leaf_once():
    for _ in range(20):
        gate, store, log = make()
        gate.hold()
        names = [f"t{t}/f{i}" for t in range(8) for i in range(25)]
        prepare(store, *names)
        barrier = threading.Barrier(9)

        def complete(mine: list[str]) -> None:
            barrier.wait()
            for path in mine:
                gate.complete(path, 1)

        threads = [threading.Thread(target=complete, args=(names[t * 25:(t + 1) * 25],))
                   for t in range(8)]
        for thread in threads:
            thread.start()
        barrier.wait()
        gate.open()
        for thread in threads:
            thread.join()
        assert sorted(store.committed(p) for p in names) == [1] * len(names)
        assert sorted(e.path for e in log.of(EntryCompleted)) == sorted(names)
        assert gate.committed == len(names)
