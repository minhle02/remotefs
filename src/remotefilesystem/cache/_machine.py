"""The ``StateMachine``: runs events to completion, one state at a time (§3.4)."""

from __future__ import annotations

from collections import deque

from ._context import VersionContext
from ._events import Event
from ._states import STATES, Absent, VersionState


class StateMachine:
    """Not thread-safe: use it under the writer lock, or for one dispatch."""

    def __init__(self, context: VersionContext, state: type[VersionState]) -> None:
        self.context = context
        self.state: VersionState = state(context)
        self._queue: deque[Event] = deque()
        self._running = False
        context.attach(self.dispatch)

    @classmethod
    def load(cls, context: VersionContext) -> StateMachine:
        """The state the database has (no row: ``Absent``). ``enter`` is not run."""
        return cls(context, STATES.get(context.saved_state() or "absent", Absent))

    def dispatch(self, event: Event) -> None:
        """Handle the event, then every event posted meanwhile, in order."""
        self._queue.append(event)
        if self._running:
            return
        self._running = True
        try:
            while self._queue:
                current = self._queue.popleft()
                handler = getattr(self.state, f"handle_{current.name}")
                next_state = handler(current)
                if next_state is not None:
                    self._transition(next_state)
        finally:
            self._running = False
            self._queue.clear()

    def _transition(self, next_state: type[VersionState]) -> None:
        self.state.exit()
        self.state = next_state(self.context)
        self.state.enter()
