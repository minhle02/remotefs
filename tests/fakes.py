"""Fakes for unit tests: a fetcher over bytes in memory."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable, Mapping

from remotefilesystem.errors import FetchError
from remotefilesystem.spec import Part, RemoteFileSpec


def make_spec(parts: list[bytes], id: str = "test") -> RemoteFileSpec:
    """A spec whose part refs are ``part0``, ``part1``, ..."""
    return RemoteFileSpec(id=id, version=1,
                          parts=tuple(Part(f"part{i}", len(p)) for i, p in enumerate(parts)),
                          size_in_bytes=sum(len(p) for p in parts))


def make_bytes(size: int, seed: int = 0) -> bytes:
    """Bytes that differ at every position, so a misplaced range shows."""
    return bytes((i * 7 + seed + i // 251) % 256 for i in range(size))


class FakeFetcher:
    """Gives ranges of bytes in memory, and fails or stalls on request.

    - ``calls``: each ``(part, offset, length)`` asked for, in order.
    - ``errors``: raised by the next calls, in order, whatever they ask for.
    - ``errors_at[(part, offset)]``: raised by the next calls for that range.
    - ``short``: ranges ``(part, offset)`` that come one byte short, once.
    - ``hold(part, offset)``: calls for that range wait until ``release``.
    - ``delay``: seconds each call takes.

    Works from any event loop and any thread.
    """

    def __init__(self, parts: list[bytes], delay: float = 0.0) -> None:
        self.parts = parts
        self.delay = delay
        self.calls: list[tuple[int, int, int]] = []
        self.errors: list[FetchError] = []
        self.errors_at: dict[tuple[int, int], list[FetchError]] = {}
        self.short: set[tuple[int, int]] = set()
        self._held: dict[tuple[int, int], threading.Event] = {}
        self._lock = threading.Lock()

    def hold(self, part: int, offset: int) -> None:
        self._held[(part, offset)] = threading.Event()

    def release(self, part: int, offset: int) -> None:
        self._held[(part, offset)].set()

    def release_all(self) -> None:
        for event in self._held.values():
            event.set()

    async def fetch(self, spec: RemoteFileSpec, part: int, offset: int, length: int) -> bytes:
        key = (part, offset)
        with self._lock:
            self.calls.append((part, offset, length))
        held = self._held.get(key)
        while held is not None and not held.is_set():
            await asyncio.sleep(0.005)
        if self.delay:
            await asyncio.sleep(self.delay)
        with self._lock:
            if self.errors:
                raise self.errors.pop(0)
            if self.errors_at.get(key):
                raise self.errors_at[key].pop(0)
            short = key in self.short
            self.short.discard(key)
        data = self.parts[part][offset:offset + length]
        return data[:-1] if short else data

    def offsets(self) -> list[int]:
        """The offsets asked for, in order (for a remote file of one part)."""
        with self._lock:
            return [offset for _, offset, _ in self.calls]


def transient(message: str = "flaky") -> FetchError:
    return FetchError(message, transient=True)


def permanent(message: str = "gone") -> FetchError:
    return FetchError(message, transient=False)


class ValidatingFetcher(FakeFetcher):
    """A ``FakeFetcher`` that keeps validators as ``HttpFetcher`` does, for the downloader's tests.

    - ``started_with``: what ``use_validators`` gave; ``known``: the validators now (part to text).
    - The first successful fetch of a part makes the validator ``v<part>`` and tells the listener.
    - ``dropped``: how many times ``drop_validators`` was called.
    """

    def __init__(self, parts: list[bytes], delay: float = 0.0) -> None:
        super().__init__(parts, delay)
        self.started_with: dict[int, str] | None = None
        self.known: dict[int, str] = {}
        self.dropped = 0
        self._listener: Callable[[int, str], None] | None = None

    def use_validators(self, spec: RemoteFileSpec, known: Mapping[int, str],
                       on_validator: Callable[[int, str], None]) -> None:
        self.started_with = dict(known)
        self.known = dict(known)
        self._listener = on_validator

    def drop_validators(self, spec: RemoteFileSpec) -> None:
        self.dropped += 1
        self._listener = None

    async def fetch(self, spec: RemoteFileSpec, part: int, offset: int, length: int) -> bytes:
        data = await super().fetch(spec, part, offset, length)
        if part not in self.known:
            self.known[part] = f"v{part}"
            if self._listener is not None:
                self._listener(part, self.known[part])
        return data
