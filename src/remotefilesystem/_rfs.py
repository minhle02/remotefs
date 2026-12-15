"""``RemoteFileSystem``: the front door (R-OPEN-1, R-NF-3, R-RET-4)."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import TracebackType

from ._build import Build, BuildKey
from ._bus import EventBus
from ._handle import Handle
from ._leaves import LeafIndex
from ._loop import LoopThread
from ._settings import Settings
from .archives import FileDecryptor
from .cache import CacheRoot, RemoteCache, SweepReport
from .download import Fetcher
from .errors import Closed, StaleSpec
from .events import Event
from .spec import RemoteFileSpec
from .transcode import PasswordProvider

log = logging.getLogger("remotefilesystem")


class RemoteFileSystem:
    """A local registry of remote archives. Safe to use from many threads (R-NF-3).

    ``open(spec)`` gives a ``Handle``: at once if the version is complete, joined to the
    build running in this process, or after starting one. At most ``settings.max_builds``
    builds run at once, on threads of the instance; every download shares one event loop.
    ``close`` cancels the builds (each stays resumable), closes the handles and stops the threads.
    """

    def __init__(self, cache_root: str | Path, fetcher: Fetcher, *,
                 decryptor: FileDecryptor | None = None,
                 password: PasswordProvider | None = None,
                 settings: Settings = Settings()) -> None:
        self._settings = settings
        self._fetcher = fetcher
        self._decryptor = decryptor
        self._password = password
        self._root = CacheRoot(Path(cache_root).expanduser(), settings.cache)
        self._lock = threading.Lock()
        self._closed = False
        self._builds: dict[BuildKey, Build] = {}
        self._handles: set[Handle] = set()
        self._plain_locks: dict[tuple[str, int, str], threading.Lock] = {}
        self._last_sweep: float | None = None
        self._sweeper: threading.Thread | None = None
        self._loop = LoopThread()
        self._slots = ThreadPoolExecutor(settings.max_builds, thread_name_prefix="remotefilesystem-build")

    # --- opening -----------------------------------------------------------------------

    def open(self, spec: RemoteFileSpec, *, on_event: Callable[[Event], None] | None = None) -> Handle:
        """A handle on ``spec``. ``on_event`` is called with each event, from a thread of its own."""
        while True:
            with self._lock:
                if self._closed:
                    raise Closed("the RemoteFileSystem is closed")
                remote = self._root.remote(spec)
                serving = remote.serving()
                build: Build | None = None
                if serving is not None and serving >= spec.version:
                    if serving > spec.version:
                        if self._settings.older_spec == "error":
                            raise StaleSpec(spec.version, serving)
                        log.info("%s: version %d is served for the older spec %d", spec.id, serving,
                                 spec.version)
                else:
                    serving = None
                    key = (remote.folder.name, spec.version)
                    build = self._builds.get(key)
                    if build is None:
                        build = Build(remote, spec, key, self._fetcher, self._loop, self._settings,
                                      decryptor=self._decryptor, password=self._password,
                                      on_done=self._build_done)
                        self._builds[key] = build
                        self._slots.submit(build.run)
            if build is not None:
                handle = self._on_build(remote, spec, build)
            else:
                assert serving is not None
                found = self._complete(remote, spec, serving)
                if found is None:           # deleted between serving() and lease(): ask again
                    continue
                handle = found
            break
        if on_event is not None:
            handle.start_dispatcher(on_event)
        self._maybe_sweep()
        return handle

    def _complete(self, remote: RemoteCache, spec: RemoteFileSpec, version: int) -> Handle | None:
        try:
            lease = remote.lease(version)
        except LookupError:
            return None
        bus = EventBus.replayed(remote.entries(version), remote.failed_parts(version))
        return self._register(Handle(remote, spec, version, bus, LeafIndex.from_bus(bus, spec.id), None,
                                     lease, self._plain_lock, self._forget))

    def _on_build(self, remote: RemoteCache, spec: RemoteFileSpec, build: Build) -> Handle:
        return self._register(Handle(remote, spec, spec.version, build.bus, build.leaves, build, None,
                                     self._plain_lock, self._forget))

    def _register(self, handle: Handle) -> Handle:
        with self._lock:
            if not self._closed:
                self._handles.add(handle)
                return handle
        handle.close()
        raise Closed("the RemoteFileSystem is closed")

    def _forget(self, handle: Handle) -> None:
        with self._lock:
            self._handles.discard(handle)

    def _build_done(self, build: Build) -> None:
        with self._lock:
            if self._builds.get(build.key) is build:
                del self._builds[build.key]

    def _plain_lock(self, remote: str, version: int, path: str) -> threading.Lock:
        """One lock for a plain copy, shared by every handle of this process."""
        with self._lock:
            return self._plain_locks.setdefault((remote, version, path), threading.Lock())

    # --- retention ---------------------------------------------------------------------

    def sweep(self) -> SweepReport:
        """Run the retention sweep now, on this thread."""
        with self._lock:
            if self._closed:
                raise Closed("the RemoteFileSystem is closed")
        return self._root.sweep()

    def _maybe_sweep(self) -> None:
        """Start a sweep on a thread of its own if the last one began more than ``sweep_interval`` ago."""
        now = self._settings.cache.clock()
        with self._lock:
            if self._closed or (self._sweeper is not None and self._sweeper.is_alive()):
                return
            if self._last_sweep is not None and now - self._last_sweep < self._settings.sweep_interval:
                return
            self._last_sweep = now
            self._sweeper = threading.Thread(target=self._sweep_quietly, name="remotefilesystem-sweep",
                                             daemon=True)
            self._sweeper.start()

    def _sweep_quietly(self) -> None:
        try:
            self._root.sweep()
        except Exception:
            log.exception("the retention sweep failed")

    # --- closing -----------------------------------------------------------------------

    def close(self) -> None:
        """Cancel every build (each stays resumable), close the handles, stop the threads. Safe twice."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            builds = list(self._builds.values())
            sweeper = self._sweeper
        for build in builds:
            build.cancel()
        self._slots.shutdown(wait=True)
        if sweeper is not None:
            sweeper.join()
        with self._lock:
            handles = list(self._handles)
        for handle in handles:
            handle.close()
        aclose = getattr(self._fetcher, "aclose", None)
        if aclose is not None:
            try:
                self._loop.call(aclose(), 10)
            except Exception:
                log.warning("the fetcher did not close cleanly")
        self._loop.stop()
        self._root.close()

    def __enter__(self) -> RemoteFileSystem:
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None,
                 tb: TracebackType | None) -> None:
        self.close()
