"""``LeafIndex``: a reader waits for a leaf (R-API-3)."""

from __future__ import annotations

import threading

import pytest

from remotefilesystem._bus import EventBus
from remotefilesystem._leaves import LeafIndex
from remotefilesystem.errors import EntryNotFound, EntryUnavailable, LeafTimeout
from remotefilesystem.events import Completed, EntryAdded, EntryCompleted, EntryFailed, Failed


def test_a_complete_leaf_is_returned_at_once():
    bus = EventBus()
    index = LeafIndex.from_bus(bus)
    bus.publish(EntryAdded("a", 1))
    bus.publish(EntryCompleted("a"))
    assert index.wait("a", 0) == "complete"


def test_the_history_of_the_bus_feeds_the_index():
    bus = EventBus([EntryAdded("a", 1), EntryCompleted("a")])
    assert LeafIndex.from_bus(bus).wait("a", 0) == "complete"


def test_a_failed_leaf_raises_unavailable_with_the_why():
    bus = EventBus()
    index = LeafIndex.from_bus(bus, "the-id")
    bus.publish(EntryFailed("a", "not authentic"))
    with pytest.raises(EntryUnavailable) as caught:
        index.wait("a", 0)
    assert caught.value.why == "not authentic" and "the-id" in str(caught.value) and "'a'" in str(caught.value)


def test_a_reader_waits_and_wakes_on_the_event():
    bus = EventBus()
    index = LeafIndex.from_bus(bus)
    bus.publish(EntryAdded("a", 1))
    result: list = []
    thread = threading.Thread(target=lambda: result.append(index.wait("a", 10)))
    thread.start()
    thread.join(0.1)
    assert thread.is_alive()
    bus.publish(EntryCompleted("a"))
    thread.join(5)
    assert result == ["complete"]


def test_a_path_never_added_is_not_found_when_the_bus_ends():
    bus = EventBus()
    index = LeafIndex.from_bus(bus, "the-id")
    errors: list = []

    def wait() -> None:
        try:
            index.wait("nope", 10)
        except EntryNotFound as error:
            errors.append(error)

    thread = threading.Thread(target=wait)
    thread.start()
    bus.publish(Completed())
    thread.join(5)
    assert len(errors) == 1 and "nope" in str(errors[0])


def test_a_path_added_when_the_build_fails_is_unavailable_with_the_builds_why():
    bus = EventBus()
    index = LeafIndex.from_bus(bus)
    bus.publish(EntryAdded("a", 1))
    bus.publish(Failed("closed"))
    with pytest.raises(EntryUnavailable) as caught:
        index.wait("a", 5)
    assert caught.value.why == "closed"


def test_a_path_never_added_when_the_build_fails_is_unavailable_not_missing():
    bus = EventBus()
    index = LeafIndex.from_bus(bus)
    bus.publish(Failed("download failed"))
    with pytest.raises(EntryUnavailable):
        index.wait("a", 5)


def test_the_end_is_also_told_by_finished():
    index = LeafIndex()
    index.finished(None)
    with pytest.raises(EntryNotFound):
        index.wait("a", 5)


def test_a_timeout_raises_leaf_timeout_which_is_a_timeout_error():
    bus = EventBus()
    index = LeafIndex.from_bus(bus)
    bus.publish(EntryAdded("a", 1))
    with pytest.raises(LeafTimeout) as caught:
        index.wait("a", 0.05)
    assert isinstance(caught.value, TimeoutError) and caught.value.timeout == 0.05
