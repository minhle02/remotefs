"""Fetching the chunks of a remote file with a pool of workers (R-DL-2, R-DL-5, R-DL-7)."""

from __future__ import annotations

import asyncio
import json
import os
import random
import shutil
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from remotefilesystem.di import get_logger
from remotefilesystem.errors import DownloadFailed, FetchError, NotEnoughSpace, RemoteChanged
from remotefilesystem.spec import RemoteFileSpec
from remotefilesystem.workers import TaskPool

from ._fetcher import Fetcher
from ._plan import Chunk
from ._store import ChunkStore

MiB = 2**20
VALIDATORS_NAME = "validators.json"
CHANGED = "the remote file changed; give a new version"

ProgressCallback = Callable[[int, int], None]
DiskUsage = Callable[[Path], Any]  # returns an object with ``.free``, as shutil.disk_usage

# Lower runs sooner: a chunk a reader waits for, then the first and last chunk
# (where zip and 7z keep their index), then the rest in order.
WANTED = (0, 0)


def _index_priority(index: int) -> tuple[int, int]:
    return (1, index)


def _order_priority(index: int) -> tuple[int, int]:
    return (2, index)


@dataclass(frozen=True)
class DownloadSettings:
    chunk_size: int = 4 * MiB
    workers: int = 16
    retries: int = 5                 # tries after the first, for transient errors
    backoff: float = 0.5             # seconds before the first retry; doubles each time
    backoff_max: float = 10.0
    free_space_margin: int = 64 * MiB
    progress_interval: float = 0.25  # seconds between progress calls, at most
    read_timeout: float | None = None  # how long a read waits for a chunk; None: no limit


class Downloader:
    """Downloads every missing chunk of a remote file into its ``ChunkStore``.

    Runs in one event loop. ``want(index)`` from a reader moves that chunk to
    the front of the queue and waits until it is on disk.
    """

    def __init__(self, spec: RemoteFileSpec, store: ChunkStore, fetcher: Fetcher,
                 settings: DownloadSettings = DownloadSettings(),
                 on_progress: ProgressCallback | None = None,
                 disk_usage: DiskUsage = shutil.disk_usage,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
        self._spec = spec
        self._store = store
        self._plan = store.plan
        self._fetcher = fetcher
        self._settings = settings
        self._on_progress = on_progress
        self._disk_usage = disk_usage
        self._sleep = sleep
        self._logger = get_logger(__name__)
        self._futures: dict[int, asyncio.Future[None]] = {}
        self._wanted: set[int] = set()
        self._pool: TaskPool | None = None
        self._started = False
        self._failure: DownloadFailed | NotEnoughSpace | None = None
        self._changed = False
        self._validators: dict[int, str] = {}
        self._bytes_done = 0
        self._last_report = float("-inf")

    @property
    def bytes_done(self) -> int:
        return self._bytes_done

    async def run(self) -> None:
        """Fetch every chunk not on disk yet. Raises ``DownloadFailed`` or ``NotEnoughSpace``."""
        if self._started:
            raise RuntimeError("a Downloader runs once")
        self._started = True
        if self._failure is not None:  # closed before it ran
            raise self._failure
        self._track_validators()
        try:
            await self._run()
        finally:
            self._untrack_validators()
            if self._changed:
                await asyncio.to_thread(self._delete_download)

    async def _run(self) -> None:
        done = await asyncio.to_thread(self._store.scan)
        missing: list[Chunk] = []
        for chunk in self._plan.chunks:
            if chunk.index in done:
                self._resolve(chunk.index)
                self._bytes_done += chunk.length
            else:
                missing.append(chunk)

        needed = sum(c.length for c in missing) + self._settings.free_space_margin
        free = self._disk_usage(self._store.folder).free
        if missing and free < needed:
            self._fail(NotEnoughSpace(needed, free))
        if self._failure is not None:
            raise self._failure
        if not missing:
            self._report(force=True)
            return

        self._pool = TaskPool(min(self._settings.workers, len(missing)))
        last = len(self._plan.chunks) - 1
        try:
            for chunk in missing:
                if chunk.index in self._wanted:
                    priority = WANTED
                elif chunk.index in (0, last):
                    priority = _index_priority(chunk.index)
                else:
                    priority = _order_priority(chunk.index)
                await self._pool.submit_keyed(chunk.index, priority, self._fetch_chunk, chunk)
            await asyncio.gather(*(self._future(c.index) for c in missing))
        finally:
            await self._pool.stop()
        self._report(force=True)

    @property
    def failure(self) -> DownloadFailed | NotEnoughSpace | None:
        """The error that ended the download, if one did."""
        return self._failure

    async def want(self, index: int) -> None:
        """Wait until chunk ``index`` is on disk, fetching it next if it is still queued."""
        future = self._future(index)
        if not future.done():
            self._wanted.add(index)
            if self._pool is not None:
                self._pool.reprioritize(index, WANTED)
        await asyncio.shield(future)

    async def close(self) -> None:
        """Stop fetching. Readers still waiting get ``DownloadFailed``."""
        self._fail(DownloadFailed(None, "the download was closed"))
        if self._pool is not None:
            await self._pool.stop()

    async def _fetch_chunk(self, chunk: Chunk) -> None:
        try:
            data = await self._fetch_with_retries(chunk)
            await asyncio.to_thread(self._store.write, chunk, data)
        except asyncio.CancelledError:
            raise
        except DownloadFailed as error:
            self._fail(error)
            return
        except Exception as error:  # e.g. the disk is full
            why = error.strerror if isinstance(error, OSError) and error.strerror else type(error).__name__
            self._fail(DownloadFailed(chunk.index, why))
            return
        self._bytes_done += chunk.length
        self._resolve(chunk.index)
        self._report()

    async def _fetch_with_retries(self, chunk: Chunk) -> bytes:
        retries = self._settings.retries
        for attempt in range(retries + 1):
            try:
                pieces = [await self._fetcher.fetch(self._spec, r.part, r.offset, r.length)
                          for r in self._plan.ranges(chunk)]
                data = b"".join(pieces)
                if len(data) != chunk.length:
                    raise FetchError(f"got {len(data)} of {chunk.length} bytes", transient=True)
                return data
            except RemoteChanged as error:
                self._changed = True
                raise DownloadFailed(chunk.index, CHANGED) from error
            except FetchError as error:
                if not error.transient or attempt == retries:
                    raise DownloadFailed(chunk.index, str(error)) from error
                delay = min(self._settings.backoff_max, self._settings.backoff * 2**attempt)
                delay *= random.uniform(0.5, 1.0)
                self._logger.debug("chunk %d: %s; retry %d in %.2f s",
                                   chunk.index, error, attempt + 1, delay)
                await self._sleep(delay)
        raise AssertionError("unreachable")

    # --- the validators of the parts (R-DL-3, phase 06 §3.4) -------------------------------

    @property
    def _validators_path(self) -> Path:
        return self._store.folder / VALIDATORS_NAME

    def _track_validators(self) -> None:
        """Give the fetcher the validators of an earlier run, and keep the new ones on disk.
        A fetcher without ``use_validators`` is left alone."""
        use = getattr(self._fetcher, "use_validators", None)
        if use is None:
            return
        try:
            data = json.loads(self._validators_path.read_text("utf-8"))
            self._validators = {int(part): str(value) for part, value in data.items()}
        except (OSError, ValueError, AttributeError):
            self._validators = {}
        use(self._spec, dict(self._validators), self._on_validator)

    def _untrack_validators(self) -> None:
        drop = getattr(self._fetcher, "drop_validators", None)
        if drop is not None:
            drop(self._spec)

    def _on_validator(self, part: int, validator: str) -> None:
        self._validators[part] = validator
        text = json.dumps({str(p): v for p, v in sorted(self._validators.items())})
        temporary = self._validators_path.with_name(VALIDATORS_NAME + ".part")
        try:
            temporary.write_text(text, "utf-8")
            os.replace(temporary, self._validators_path)      # whole, then renamed
        except OSError as error:
            self._logger.debug("the validators were not saved: %s", error.strerror)

    def _delete_download(self) -> None:
        """The remote file changed: the chunks are of the old file, so none stays."""
        self._store.discard()
        self._validators_path.unlink(missing_ok=True)
        self._validators_path.with_name(VALIDATORS_NAME + ".part").unlink(missing_ok=True)

    def _future(self, index: int) -> asyncio.Future[None]:
        future = self._futures.get(index)
        if future is None:
            future = asyncio.get_running_loop().create_future()
            if self._failure is not None:
                future.set_exception(self._failure)
                future.exception()  # mark it retrieved; whoever awaits it still gets it
            self._futures[index] = future
        return future

    def _resolve(self, index: int) -> None:
        future = self._future(index)
        if not future.done():
            future.set_result(None)

    def _fail(self, error: DownloadFailed | NotEnoughSpace) -> None:
        """Fail every chunk not done yet. Only the first failure counts."""
        if self._failure is not None:
            return
        self._failure = error
        self._logger.warning("%s", error)
        for future in self._futures.values():
            if not future.done():
                future.set_exception(error)
                future.exception()  # mark it retrieved; whoever awaits it still gets it

    def _report(self, force: bool = False) -> None:
        if self._on_progress is None:
            return
        now = time.monotonic()
        if not force and now - self._last_report < self._settings.progress_interval:
            return
        self._last_report = now
        try:
            self._on_progress(self._bytes_done, self._plan.size)
        except Exception:
            self._logger.exception("the progress callback raised")
