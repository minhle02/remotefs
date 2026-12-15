"""The event bus, its subscriptions and the callback dispatcher (R-EVT-1, R-EVT-2, R-EVT-4)."""

from __future__ import annotations

import logging
import threading

import pytest

from api_fakes import EventRecorder
from remotefilesystem._bus import CallbackDispatcher, EventBus
from remotefilesystem.cache import EntryRow, PartRow
from remotefilesystem.events import (
    Completed,
    Downloading,
    EntryAdded,
    EntryCompleted,
    EntryFailed,
    Failed,
    PartFailed,
)


def drain(subscription) -> list:
    events = []
    while (event := subscription.get(5)) is not None:
        events.append(event)
    return events


def test_a_late_subscriber_gets_the_history_and_then_the_live_events_in_order():
    bus = EventBus()
    bus.publish(EntryAdded("a", 1))
    bus.publish(EntryCompleted("a"))
    late = bus.subscribe()
    bus.publish(EntryAdded("b", 2))
    bus.publish(Completed())
    bus.close()
    assert drain(late) == [EntryAdded("a", 1), EntryCompleted("a"), EntryAdded("b", 2), Completed()]


def test_two_subscribers_see_the_same_events():
    bus = EventBus()
    first = bus.subscribe()
    bus.publish(EntryAdded("a", 1))
    second = bus.subscribe()
    bus.publish(EntryCompleted("a"))
    bus.publish(Completed())
    bus.close()
    assert drain(first) == drain(second) == [EntryAdded("a", 1), EntryCompleted("a"), Completed()]


def test_progress_is_coalesced_in_the_history_but_every_live_one_is_delivered():
    bus = EventBus()
    live = bus.subscribe()
    for done in (10, 20, 30):
        bus.publish(Downloading(done, 100))
    bus.publish(EntryAdded("a", 1))
    bus.publish(Downloading(40, 100))
    late = bus.subscribe()
    bus.publish(Completed())
    bus.close()
    assert drain(live) == [Downloading(10, 100), Downloading(20, 100), Downloading(30, 100),
                           EntryAdded("a", 1), Downloading(40, 100), Completed()]
    assert drain(late) == [EntryAdded("a", 1), Downloading(40, 100), Completed()]


def test_after_close_a_new_subscriber_gets_the_history_and_the_end():
    bus = EventBus()
    bus.publish(Failed("closed"))
    bus.close()
    bus.publish(EntryAdded("late", 1))               # nothing comes after the end
    subscription = bus.subscribe()
    assert subscription.get(1) == Failed("closed")
    assert subscription.get(1) is None and subscription.get(1) is None
    assert bus.closed


def test_get_times_out_while_the_bus_is_open_and_close_wakes_a_waiting_get():
    bus = EventBus()
    subscription = bus.subscribe()
    with pytest.raises(TimeoutError):
        subscription.get(0.05)
    result: list = []
    thread = threading.Thread(target=lambda: result.append(subscription.get()))
    thread.start()
    subscription.close()
    thread.join(5)
    assert result == [None] and not thread.is_alive()


def test_a_closed_subscription_no_longer_receives_from_the_bus():
    bus = EventBus()
    subscription = bus.subscribe()
    subscription.close()
    bus.publish(EntryAdded("a", 1))
    assert subscription.get(1) is None


def test_replayed_history_comes_from_the_rows():
    def row(path, state, size=None, why=None):
        return EntryRow(1, path, state, size, size, why, 0.0, None, path)

    bus = EventBus.replayed([row("a", "complete", 5), row("b", "failed", why="bad"), row("c", "complete", 7)],
                            [PartRow(1, "p.002", "not authentic")])
    assert drain(bus.subscribe()) == [
        EntryAdded("a", 5), EntryCompleted("a"), EntryAdded("c", 7), EntryCompleted("c"),
        EntryFailed("b", "bad"), PartFailed("p.002", "not authentic"), Completed()]


def test_the_dispatcher_calls_on_a_thread_of_its_own_in_order_with_no_lock_held():
    bus = EventBus()
    recorder = EventRecorder(probes=[bus._lock])
    dispatcher = CallbackDispatcher(bus.subscribe(), recorder)
    dispatcher.start()
    events = [EntryAdded(f"p{i}", i) for i in range(50)]
    for event in events:
        bus.publish(event)
    bus.publish(Completed())
    bus.close()
    dispatcher.stop()
    assert recorder.snapshot() == [*events, Completed()]
    assert set(recorder.threads) and threading.get_ident() not in recorder.threads
    assert len(set(recorder.threads)) == 1
    assert all(recorder.free)


def test_a_callback_that_raises_is_logged_and_the_next_event_comes(caplog):
    bus = EventBus()
    seen: list = []

    def callback(event):
        seen.append(event)
        if isinstance(event, EntryAdded):
            raise RuntimeError("the callback is broken")

    dispatcher = CallbackDispatcher(bus.subscribe(), callback)
    dispatcher.start()
    with caplog.at_level(logging.WARNING, logger="remotefilesystem"):
        bus.publish(EntryAdded("a", 1))
        bus.publish(EntryCompleted("a"))
        bus.publish(Completed())
        bus.close()
        dispatcher.stop()
    assert seen == [EntryAdded("a", 1), EntryCompleted("a"), Completed()]
    assert any("RuntimeError" in record.getMessage() for record in caplog.records)


def test_the_dispatcher_stops_at_the_end_and_on_stop_and_the_thread_is_gone():
    bus = EventBus()
    dispatcher = CallbackDispatcher(bus.subscribe(), lambda event: None)
    dispatcher.start()
    bus.publish(Completed())
    bus.close()
    dispatcher._thread.join(5)
    assert not dispatcher._thread.is_alive()

    open_bus = EventBus()
    waiting = CallbackDispatcher(open_bus.subscribe(), lambda event: None)
    waiting.start()
    waiting.stop()
    assert not waiting._thread.is_alive()


def test_stop_from_inside_the_callback_does_not_wait_for_itself():
    bus = EventBus()
    holder: list[CallbackDispatcher] = []
    done = threading.Event()

    def callback(event):
        holder[0].stop()
        done.set()

    dispatcher = CallbackDispatcher(bus.subscribe(), callback)
    holder.append(dispatcher)
    dispatcher.start()
    bus.publish(EntryAdded("a", 1))
    assert done.wait(5)
    dispatcher._thread.join(5)
    assert not dispatcher._thread.is_alive()
