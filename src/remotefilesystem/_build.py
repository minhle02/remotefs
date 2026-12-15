"""``Build``: the download, the plaintext, the transcoder and the store of one remote file version, on a thread."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from ._bus import EventBus
from ._leaves import LeafIndex
from ._loop import LoopThread
from ._settings import Settings
from .archives import FileDecryptor, Plaintext, open_plaintext
from .cache import RemoteCache, VersionBuild, long_path
from .download import DownloadSession, Fetcher
from .errors import Busy, Cancelled, InvalidTransition, RemoteFileSystemError
from .events import (
    Completed,
    Downloading,
    EntryAdded,
    EntryCompleted,
    Failed,
    TranscodeEvent,
)
from .spec import RemoteFileSpec
from .transcode import PasswordProvider, Transcoder

log = logging.getLogger("remotefilesystem")

Status = Literal["queued", "waiting", "building", "complete", "failed", "cancelled"]
BuildKey = tuple[str, int]
CLOSED = "closed"
_WRITER_POLL = 0.2      # seconds: how long one try for the writer lock lasts, so a cancel is seen


@dataclass(frozen=True)
class Outcome:
    """How a build ended: ``completed``, or ``why`` it did not."""

    completed: bool
    why: str | None = None


def why_of(error: BaseException) -> str:
    """The reason of an error for an event: never a local path."""
    why = getattr(error, "why", None)
    if isinstance(error, RemoteFileSystemError):
        return str(why) if why else str(error)
    return "internal error"


class Build:
    """Builds one version of one remote file. Runs on a thread of the caller's pool.

    ``status`` moves ``queued``, ``waiting`` (for the writer lock), ``building``,
    then ``complete``, ``failed`` or ``cancelled``. News goes out on ``bus``;
    ``leaves`` follows it. A cancelled build stays ``building`` in the store: it resumes.
    """

    def __init__(self, remote: RemoteCache, spec: RemoteFileSpec, key: BuildKey, fetcher: Fetcher,
                 loop: LoopThread, settings: Settings, *,
                 decryptor: FileDecryptor | None = None, password: PasswordProvider | None = None,
                 on_done: Callable[[Build], None] = lambda build: None) -> None:
        self.remote = remote
        self.spec = spec
        self.key = key
        self.bus = EventBus()
        self.leaves = LeafIndex.from_bus(self.bus, spec.id)
        self._fetcher = fetcher
        self._loop = loop
        self._settings = settings
        self._decryptor = decryptor
        self._password = password
        self._on_done = on_done
        self._lock = threading.Lock()
        self._status: Status = "queued"
        self._cancelled = False
        self._session: DownloadSession | None = None
        self._session_started = False
        self._transcoder: Transcoder | None = None
        self._hooks: list[Callable[[], None]] = []
        self._finishing = False
        self._outcome: Outcome | None = None
        self._done = threading.Event()

    @property
    def status(self) -> Status:
        with self._lock:
            return self._status

    def _set(self, status: Status) -> None:
        with self._lock:
            self._status = status

    # --- for the handles ---------------------------------------------------------------

    def when_complete(self, hook: Callable[[], None]) -> None:
        """Call ``hook`` once the version is complete and before ``Completed`` is published.

        At once, on this thread, if that is past. Never called if the build does not complete.
        """
        with self._lock:
            if not self._finishing:
                self._hooks.append(hook)
                return
        hook()

    def wait(self, timeout: float | None = None) -> Outcome:
        """The outcome, once the build has ended. ``TimeoutError`` if it has not within ``timeout``."""
        if not self._done.wait(timeout):
            raise TimeoutError("the build has not ended")
        assert self._outcome is not None
        return self._outcome

    def cancel(self) -> None:
        """Stop the build, which stays resumable. A build not yet started ends as soon as it is."""
        with self._lock:
            self._cancelled = True
            session = self._session if self._session_started else None
            transcoder = self._transcoder
        if transcoder is not None:
            transcoder.cancel()
        if session is not None:
            session.close()

    # --- the thread --------------------------------------------------------------------

    def run(self) -> None:
        try:
            status, why = self._build()
        except Exception:                   # a bug: say so, and end the story
            log.exception("a build failed with an unexpected error")
            status, why = "failed", "internal error"
        self._conclude(status, why)

    def _is_cancelled(self) -> bool:
        with self._lock:
            return self._cancelled

    def _build(self) -> tuple[Status, str | None]:
        if self._is_cancelled():
            return "cancelled", CLOSED
        self._set("waiting")
        try:
            vb = self._begin()
        except InvalidTransition:
            return self._after_other_process()
        except Cancelled:
            return "cancelled", CLOSED
        except RemoteFileSystemError as error:
            return "failed", why_of(error)
        try:
            with vb:
                return self._run_with(vb)
        except Cancelled:
            return "cancelled", CLOSED

    def _begin(self) -> VersionBuild:
        """The writer lock, tried in short turns so that a cancel is seen; ``Busy`` after ``lock_timeout``."""
        deadline = time.monotonic() + self._settings.cache.lock_timeout
        while True:
            if self._is_cancelled():
                raise Cancelled()
            try:
                return self.remote.begin(self.spec.version, timeout=_WRITER_POLL)
            except Busy:
                if time.monotonic() >= deadline:
                    raise

    def _after_other_process(self) -> tuple[Status, str | None]:
        """``begin`` refused: another process may have completed the version while this one waited."""
        info = self.remote.state(self.spec.version)
        if info is None or info.state != "complete":
            return "failed", "the version is no longer being built"
        rows = self.remote.entries(self.spec.version)
        for event in EventBus.replayed(rows, self.remote.failed_parts(self.spec.version)).history()[:-1]:
            self.bus.publish(event)         # the story of a complete version, without its end
        return "complete", None

    def _run_with(self, vb: VersionBuild) -> tuple[Status, str | None]:
        self._set("building")
        for row in self.remote.entries(vb.version):      # what an earlier run left: it is told again
            if row.state == "complete":
                self.bus.publish(EntryAdded(row.path, row.size))
                self.bus.publish(EntryCompleted(row.path))
        session = DownloadSession(
            self.spec, vb.download_dir, self._fetcher, self._settings.download, loop=self._loop,
            on_progress=lambda done, total: self.bus.publish(Downloading(done, total)))
        plaintext: Plaintext | None = None
        try:
            transcoder = Transcoder(self.spec, vb.store, vb.spool_dir, decryptor=self._decryptor,
                                    password=self._password, settings=self._settings.transcode,
                                    on_event=lambda event: self._on_transcode_event(vb, event))
            with self._lock:
                self._session, self._transcoder = session, transcoder
                cancelled = self._cancelled
            if cancelled:
                raise Cancelled()
            session.start()
            with self._lock:                # a cancel before this point leaves the closing to us
                self._session_started = True
                cancelled = self._cancelled
            if cancelled:
                raise Cancelled()
            spool = long_path(vb.spool_dir / "plaintext")
            plaintext = open_plaintext(session.open, self.spec, self._decryptor, spool)

            def reopen(holes: list[int]) -> Plaintext:
                return open_plaintext(session.open, self.spec, self._decryptor, spool, holes)

            transcoder.run(plaintext, reopen)
            session.wait()          # every chunk is there: the transcoder may end before the download
            if self._is_cancelled():
                raise Cancelled()
        except Cancelled:
            raise
        except RemoteFileSystemError as error:
            if self._is_cancelled():        # closing the download made the readers fail
                raise Cancelled() from None
            vb.fail(why_of(error))
            return "failed", why_of(error)
        except BaseException as error:
            if self._is_cancelled():
                raise Cancelled() from None
            vb.fail(type(error).__name__)
            log.exception("a build raised an unexpected error")
            return "failed", "internal error"
        finally:
            if plaintext is not None:
                plaintext.close()
            session.close()
        vb.finish()
        self._complete_handles()
        return "complete", None

    def _on_transcode_event(self, vb: VersionBuild, event: TranscodeEvent) -> None:
        vb.record(event)            # the row first,
        self.bus.publish(event)     # then the news

    def _complete_handles(self) -> None:
        """Let the handles take their leases: the version is complete, the event not yet sent."""
        with self._lock:
            self._finishing = True
            hooks, self._hooks = self._hooks, []
        for hook in hooks:
            try:
                hook()
            except Exception:
                log.exception("a handle could not take its lease")

    def _conclude(self, status: Status, why: str | None) -> None:
        """The build is over and the writer lock is let go: tell the bus, then wake the waiters."""
        if status == "complete":
            self._complete_handles()            # a no-op if it was done
        with self._lock:
            self._status = status
        self.bus.publish(Completed() if status == "complete" else Failed(why or "failed"))
        self.leaves.finished(None if status == "complete" else why or "failed")
        self.bus.close()
        self._outcome = Outcome(status == "complete", None if status == "complete" else why)
        try:
            self._on_done(self)
        finally:
            self._done.set()
