"""The blocking face of a download, for reader threads."""

from __future__ import annotations

import concurrent.futures
import io
import shutil
from pathlib import Path

from remotefilesystem._loop import LoopThread
from remotefilesystem.errors import ReadTimeout
from remotefilesystem.spec import RemoteFileSpec

from ._chunkfile import ChunkFile
from ._downloader import DiskUsage, Downloader, DownloadSettings, MiB, ProgressCallback
from ._fetcher import Fetcher
from ._plan import ChunkPlan
from ._store import ChunkStore


class DownloadSession:
    """Downloads a remote file into ``folder`` and gives readers its bytes as a file.

    The download runs on a ``LoopThread``: the given one, or one of the
    session's own, which ``close`` stops (and closes the fetcher on, if it has
    ``aclose``). Readers may ``open`` the file and read before the download
    ends; a read of a missing chunk waits for it.
    """

    def __init__(self, spec: RemoteFileSpec, folder: Path, fetcher: Fetcher,
                 settings: DownloadSettings = DownloadSettings(),
                 loop: LoopThread | None = None,
                 on_progress: ProgressCallback | None = None,
                 disk_usage: DiskUsage = shutil.disk_usage) -> None:
        self.spec = spec
        self.settings = settings
        self.plan = ChunkPlan(spec, settings.chunk_size)
        self.store = ChunkStore(folder, self.plan)
        self._fetcher = fetcher
        self._own_loop = loop is None
        self._loop = loop or LoopThread()
        self._downloader = Downloader(spec, self.store, fetcher, settings, on_progress,
                                      disk_usage=disk_usage)
        self._future: concurrent.futures.Future[None] | None = None
        self._closed = False

    def start(self) -> DownloadSession:
        """Start downloading in the background."""
        if self._future is not None:
            raise RuntimeError("the session is already started")
        self._future = self._loop.run(self._downloader.run())
        return self

    def open(self) -> io.BufferedReader:
        """A new file over the byte space, for one reader thread."""
        if self._future is None:
            raise RuntimeError("start the session before opening it")
        return io.BufferedReader(ChunkFile(self.store, self._wait_for), buffer_size=MiB)

    @property
    def done(self) -> bool:
        """True once the download ended, whether it succeeded or not."""
        return self._future is not None and self._future.done()

    @property
    def bytes_done(self) -> int:
        return self._downloader.bytes_done

    def wait(self, timeout: float | None = None) -> None:
        """Wait until every chunk is on disk. Raises what stopped the download."""
        if self._future is None:
            raise RuntimeError("start the session before waiting on it")
        self._future.result(timeout)

    def close(self) -> None:
        """Stop the download, if it still runs. Chunks on disk stay. Safe twice."""
        if self._closed:
            return
        self._closed = True
        if self._future is not None and not self._future.done():
            self._loop.call(self._downloader.close())
            concurrent.futures.wait([self._future])
        self.store.close()
        if self._own_loop:
            aclose = getattr(self._fetcher, "aclose", None)
            if aclose is not None:
                self._loop.call(aclose())
            self._loop.stop()

    def _wait_for(self, index: int) -> None:
        timeout = self.settings.read_timeout
        try:
            self._loop.call(self._downloader.want(index), timeout)
        except TimeoutError:
            raise ReadTimeout(index, timeout or 0) from None
        failure = self._downloader.failure
        if failure is not None and not self.store.has(index):
            raise failure               # the chunk was there, then deleted by the failure

    def __enter__(self) -> DownloadSession:
        return self.start()

    def __exit__(self, *_: object) -> None:
        self.close()
