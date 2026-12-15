"""``Handle`` and ``LeafStream``: a view of one remote file version, and the reads of its leaves (R-API-1 to R-API-6)."""

from __future__ import annotations

import io
import itertools
import logging
import os
import threading
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from types import TracebackType
from typing import BinaryIO

import zstandard

from ._build import Build, Outcome, Status
from ._bus import CallbackDispatcher, EventBus, Subscription
from ._leaves import LeafIndex
from .cache import Lease, RemoteCache, long_path
from .errors import Closed, EntryUnavailable, LeafDamaged
from .events import Event
from .spec import RemoteFileSpec

log = logging.getLogger("remotefilesystem")

_BLOCK = 1024 * 1024
_counter = itertools.count(1)


class _ZstdRaw(io.RawIOBase):
    """The plaintext of a ``.zst`` leaf as a raw file. Seeks forward only, by reading on."""

    def __init__(self, file: BinaryIO, path: str, size: int | None) -> None:
        super().__init__()
        self._file = file
        self._reader = zstandard.ZstdDecompressor().stream_reader(file)
        self._path = path
        self._size = size
        self._position = 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._position

    def readinto(self, buffer: bytearray | memoryview) -> int:  # type: ignore[override]
        view = memoryview(buffer).cast("B")
        try:
            data = self._reader.read(len(view))
        except zstandard.ZstdError:
            raise LeafDamaged(self._path) from None
        if not data:
            if self._size is not None and self._position != self._size:
                raise LeafDamaged(self._path)      # the frame ends before the leaf does
            return 0
        view[:len(data)] = data
        self._position += len(data)
        return len(data)

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        if whence == os.SEEK_SET:
            target = offset
        elif whence == os.SEEK_CUR:
            target = self._position + offset
        else:
            raise io.UnsupportedOperation("a leaf stream seeks from the start or the current position only")
        if target < self._position:
            raise io.UnsupportedOperation("a leaf stream only seeks forward")
        while self._position < target:
            if not self.read(min(_BLOCK, target - self._position)):
                break
        return self._position

    def close(self) -> None:
        if not self.closed:
            try:
                self._reader.close()
            finally:
                self._file.close()
        super().close()


class LeafStream(io.BufferedReader):
    """The plaintext of one leaf as a buffered, forward-only file. Holds a lease until ``close``.

    A damaged leaf raises ``LeafDamaged`` from the read that meets the damage.
    """

    def __init__(self, raw: _ZstdRaw, lease: Lease | None) -> None:
        super().__init__(raw, buffer_size=64 * 1024)
        self._lease = lease

    def close(self) -> None:
        try:
            super().close()
        finally:
            lease, self._lease = self._lease, None
            if lease is not None:
                lease.close()


class Handle:
    """A view of one version of a remote file: its events, and its leaves as bytes, a stream or a plain file.

    Closing a handle never stops the build. It releases the handle's lease, ends its event
    iterators and its callback; a ``LeafStream`` already given goes on.
    """

    def __init__(self, remote: RemoteCache, spec: RemoteFileSpec, version: int, bus: EventBus,
                 leaves: LeafIndex, build: Build | None, lease: Lease | None,
                 plain_lock: Callable[[str, int, str], AbstractContextManager[object]],
                 on_close: Callable[[Handle], None] = lambda handle: None) -> None:
        self._remote = remote
        self.spec = spec
        self.version = version
        self._bus = bus
        self._leaves = leaves
        self._build = build
        self._lease = lease
        self._plain_lock = plain_lock
        self._on_close = on_close
        self._lock = threading.Lock()
        self._closed = False
        self._subscriptions: set[Subscription] = set()
        self._dispatcher: CallbackDispatcher | None = None
        if build is not None:
            build.when_complete(self._take_lease)

    # --- what it is --------------------------------------------------------------------

    @property
    def status(self) -> Status:
        return self._build.status if self._build is not None else "complete"

    def wait(self, timeout: float | None = None) -> Outcome:
        """Wait until the build has ended. ``TimeoutError`` if it has not within ``timeout`` seconds."""
        self._check()
        return self._build.wait(timeout) if self._build is not None else Outcome(True)

    def identity(self, path: str) -> str:
        """A name for a leaf that changes when its version does (R-API-5)."""
        return f"{self.spec.id}@{self.version}/{path}"

    # --- events ------------------------------------------------------------------------

    def events(self) -> Iterator[Event]:
        """The whole story from the start, then the live events, until the last one."""
        subscription = self._subscribe()
        return self._iterate(subscription)

    def _subscribe(self) -> Subscription:
        with self._lock:
            if self._closed:
                raise Closed("the handle is closed")
            subscription = self._bus.subscribe()
            self._subscriptions.add(subscription)
            return subscription

    def _iterate(self, subscription: Subscription) -> Iterator[Event]:
        try:
            while (event := subscription.get()) is not None:
                yield event
        finally:
            subscription.close()
            with self._lock:
                self._subscriptions.discard(subscription)

    def start_dispatcher(self, callback: Callable[[Event], None]) -> None:
        """Call ``callback`` with every event, on a thread of its own."""
        subscription = self._subscribe()
        dispatcher = CallbackDispatcher(subscription, callback)
        with self._lock:
            self._dispatcher = dispatcher
        dispatcher.start()

    # --- leases ------------------------------------------------------------------------

    def _take_lease(self) -> None:
        """The build is complete: hold the version until ``close``."""
        try:
            lease = self._remote.lease(self.version)
        except LookupError:
            log.warning("the version of a handle was deleted as it completed")
            return
        with self._lock:
            if not self._closed and self._lease is None:
                self._lease = lease
                return
        lease.close()

    def _read_lease(self) -> Lease | None:
        """A lease for one read, if the version is complete; while it builds, this process's writer lock is enough."""
        try:
            return self._remote.lease(self.version)
        except LookupError:
            return None

    def _check(self) -> None:
        with self._lock:
            if self._closed:
                raise Closed("the handle is closed")

    # --- reading -----------------------------------------------------------------------

    def read(self, path: str, timeout: float | None = None) -> bytes:
        """The bytes of a leaf, once it is stored."""
        with self.stream(path, timeout) as stream:
            return stream.read()

    def stream(self, path: str, timeout: float | None = None) -> LeafStream:
        """The leaf as a file; it outlives the handle. Waits for the leaf up to ``timeout`` seconds."""
        self._check()
        self._leaves.wait(path, timeout)
        lease = self._read_lease()
        try:
            self._remote.touch(self.version, path)
            row = self._remote.db.entry(self.version, path)
            leaf = self._remote.leaf_path(self.version, path)
            try:
                if (row is not None and row.stored_size is not None
                        and long_path(leaf).stat().st_size != row.stored_size):
                    raise LeafDamaged(path)
                file = open(long_path(leaf), "rb")
            except FileNotFoundError:
                raise LeafDamaged(path) from None
            return LeafStream(_ZstdRaw(file, path, row.size if row is not None else None), lease)
        except BaseException:
            if lease is not None:
                lease.close()
            raise

    @contextmanager
    def materialize(self, path: str, timeout: float | None = None) -> Iterator[Path]:
        """The leaf as a plain file on disk, kept while the ``with`` lasts. Made once, then reused."""
        self._check()
        self._leaves.wait(path, timeout)
        lease = self._read_lease()
        try:
            remote, version = self._remote, self.version
            target = remote.plain_path(version, path)
            with self._plain_lock(remote.folder.name, version, path):
                if not (remote.has_plain(version, path) and long_path(target).is_file()):
                    self._make_plain(path, target)
                remote.touch_plain(version, path)
                remote.touch(version, path)
            yield target
        finally:
            if lease is not None:
                lease.close()

    def _make_plain(self, path: str, target: Path) -> None:
        part = long_path(target.with_name(f"{target.name}.part-{os.getpid()}-{next(_counter)}"))
        row = self._remote.db.entry(self.version, path)
        try:
            with open(long_path(self._remote.leaf_path(self.version, path)), "rb") as source, \
                    open(part, "wb") as out:
                try:
                    _, written = zstandard.ZstdDecompressor().copy_stream(source, out)
                except zstandard.ZstdError:
                    raise LeafDamaged(path) from None
            if row is not None and row.size is not None and written != row.size:
                raise LeafDamaged(path)
            self._replace(part, target, path, None if row is None else row.size)
        except FileNotFoundError:
            part.unlink(missing_ok=True)
            raise LeafDamaged(path) from None
        except BaseException:
            part.unlink(missing_ok=True)
            raise

    def _replace(self, part: Path, target: Path, path: str, size: int | None) -> None:
        """Put the new copy in place. On Windows a copy that a consumer holds open cannot be replaced:
        a complete copy that the database records is used as it is."""
        try:
            os.replace(part, long_path(target))
        except PermissionError:
            part.unlink(missing_ok=True)
            try:
                complete = (self._remote.has_plain(self.version, path) and size is not None
                            and long_path(target).stat().st_size == size)
            except OSError:
                complete = False
            if not complete:
                raise EntryUnavailable(path, "the plain copy is in use") from None

    # --- closing -----------------------------------------------------------------------

    def close(self) -> None:
        """Release the lease and end the event iterators and the callback. Safe twice."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            subscriptions = list(self._subscriptions)
            dispatcher, self._dispatcher = self._dispatcher, None
            lease, self._lease = self._lease, None
        for subscription in subscriptions:
            subscription.close()
        if dispatcher is not None:
            dispatcher.stop()
        if lease is not None:
            lease.close()
        self._on_close(self)

    def __enter__(self) -> Handle:
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None,
                 tb: TracebackType | None) -> None:
        self.close()
