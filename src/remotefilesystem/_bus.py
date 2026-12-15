"""The news of one build: ``EventBus`` keeps it, ``Subscription`` and ``CallbackDispatcher`` deliver it (R-EVT-*)."""

from __future__ import annotations

import logging
import queue
import threading
from collections.abc import Callable, Iterable

from .cache import EntryRow, PartRow
from .events import (
    Completed,
    Downloading,
    EntryAdded,
    EntryCompleted,
    EntryFailed,
    Event,
    PartFailed,
)

log = logging.getLogger("remotefilesystem")

_END = object()


class Subscription:
    """The events of a bus, in the order they were published, from the first.

    ``get`` gives the next one, or None once the bus has ended or the
    subscription is closed. The queue is unbounded: a build sends a few events per leaf.
    """

    def __init__(self, bus: EventBus | None = None) -> None:
        self._bus = bus
        self._queue: queue.SimpleQueue[object] = queue.SimpleQueue()
        self._ended = False

    def _put(self, event: Event) -> None:
        self._queue.put(event)

    def _end(self) -> None:
        self._queue.put(_END)

    def get(self, timeout: float | None = None) -> Event | None:
        """The next event; None at the end. ``TimeoutError`` if none came within ``timeout`` seconds."""
        if self._ended:
            return None
        try:
            item = self._queue.get(timeout=timeout)
        except queue.Empty:
            raise TimeoutError("no event yet") from None
        if item is _END:
            self._ended = True
            self._queue.put(_END)       # a second reader, or a later call, sees the end too
            return None
        return item  # type: ignore[return-value]

    def close(self) -> None:
        """Stop receiving; a ``get`` that waits returns None. Safe twice, from any thread."""
        bus, self._bus = self._bus, None
        if bus is not None:
            bus._unsubscribe(self)
        self._end()


class EventBus:
    """Keeps the history of a build and gives it to every subscriber, then the live events.

    ``publish`` never calls user code: it appends and queues, under one lock.
    A ``Downloading`` replaces the one before it in the history, so the history
    holds only the newest progress; each subscriber that is live still gets every one.
    ``Completed`` or ``Failed`` is the last event; ``close`` ends the bus.
    """

    def __init__(self, history: Iterable[Event] = ()) -> None:
        self._lock = threading.Lock()
        self._history: list[Event] = []
        self._progress: Downloading | None = None
        self._subscriptions: list[Subscription] = []
        self._listeners: list[Callable[[Event], None]] = []
        self._closed = False
        for event in history:
            self._append(event)

    @classmethod
    def replayed(cls, entries: Iterable[EntryRow], failed_parts: Iterable[PartRow]) -> EventBus:
        """A closed bus with the story of a complete version, from its database rows (§3.3)."""
        rows = list(entries)
        history: list[Event] = []
        for row in rows:
            if row.state == "complete":
                history.append(EntryAdded(row.path, row.size))
                history.append(EntryCompleted(row.path))
        for row in rows:
            if row.state == "failed":
                history.append(EntryFailed(row.path, row.why or "failed"))
        for part in failed_parts:
            history.append(PartFailed(part.name, part.why))
        history.append(Completed())
        bus = cls(history)
        bus.close()
        return bus

    def _append(self, event: Event) -> None:
        if isinstance(event, Downloading):
            if self._progress is not None:
                for i in range(len(self._history) - 1, -1, -1):
                    if self._history[i] is self._progress:
                        del self._history[i]
                        break
            self._progress = event
        self._history.append(event)

    def publish(self, event: Event) -> None:
        with self._lock:
            if self._closed:
                return
            self._append(event)
            for listener in self._listeners:
                listener(event)
            for subscription in self._subscriptions:
                subscription._put(event)

    def listen(self, listener: Callable[[Event], None]) -> None:
        """Call ``listener`` with every event, the history first. It runs under the bus lock: it must be quick."""
        with self._lock:
            for event in self._history:
                listener(event)
            if not self._closed:
                self._listeners.append(listener)

    def subscribe(self) -> Subscription:
        with self._lock:
            subscription = Subscription(self)
            for event in self._history:
                subscription._put(event)
            if self._closed:
                subscription._bus = None
                subscription._end()
            else:
                self._subscriptions.append(subscription)
            return subscription

    def _unsubscribe(self, subscription: Subscription) -> None:
        with self._lock:
            if subscription in self._subscriptions:
                self._subscriptions.remove(subscription)

    def close(self) -> None:
        """The build has ended: subscribers get what is left and then the end. Safe twice."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            subscriptions, self._subscriptions = self._subscriptions, []
            self._listeners = []
            for subscription in subscriptions:
                subscription._bus = None
                subscription._end()

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    def history(self) -> list[Event]:
        with self._lock:
            return list(self._history)


class CallbackDispatcher:
    """Calls ``callback`` with each event of a subscription, in order, on a thread of its own.

    No lock of the library is held during a call. A callback that raises is
    logged and the next event goes on. The thread ends after the last event, or at ``stop``.
    """

    def __init__(self, subscription: Subscription, callback: Callable[[Event], None],
                 name: str = "remotefilesystem-events") -> None:
        self._subscription = subscription
        self._callback = callback
        self._thread = threading.Thread(target=self._main, name=name, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def _main(self) -> None:
        while (event := self._subscription.get()) is not None:
            try:
                self._callback(event)
            except Exception as error:
                log.warning("an event callback raised %s", type(error).__name__)
                log.debug("the callback's traceback", exc_info=True)

    def stop(self, timeout: float = 5.0) -> None:
        """Stop after the call in progress, if any. Called from the callback itself, it does not wait."""
        self._subscription.close()
        if threading.current_thread() is not self._thread and self._thread.is_alive():
            self._thread.join(timeout)
            if self._thread.is_alive():
                log.warning("an event callback did not return in %g s", timeout)
