"""``JobPool``: one job per archive, on a few threads, and jobs may submit jobs."""

from __future__ import annotations

import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from remotefilesystem.errors import Cancelled


class JobPool:
    """Runs jobs on ``workers`` threads. A job may submit more jobs.

    The first error of a job (``Cancelled`` does not count) is kept, and the
    pool is cancelled: jobs not yet started are skipped, and running ones are
    expected to look at ``cancelled`` (the sinks do) and raise ``Cancelled``.
    """

    def __init__(self, workers: int) -> None:
        self._executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="transcode")
        self._condition = threading.Condition()
        self._pending = 0
        self._error: BaseException | None = None
        self._cancelled = False

    @property
    def cancelled(self) -> bool:
        return self._cancelled

    @property
    def first_error(self) -> BaseException | None:
        return self._error

    def submit(self, job: Callable[..., None], *args: Any,
               skipped: Callable[[], None] | None = None) -> None:
        """Run ``job(*args)`` on the pool. ``skipped()`` runs instead if the pool is cancelled first."""
        with self._condition:
            self._pending += 1
        self._executor.submit(self._run, job, args, skipped)

    def _run(self, job: Callable[..., None], args: tuple[Any, ...],
             skipped: Callable[[], None] | None) -> None:
        try:
            if self._cancelled:
                if skipped is not None:
                    skipped()
            else:
                job(*args)
        except Cancelled:
            pass
        except BaseException as error:
            if not self._cancelled:   # after a cancel, errors are only its echo
                self.fail(error)
        finally:
            with self._condition:
                self._pending -= 1
                self._condition.notify_all()

    def fail(self, error: BaseException) -> None:
        """Keep the first error and cancel the rest."""
        with self._condition:
            if self._error is None:
                self._error = error
            self._cancelled = True

    def cancel(self) -> None:
        self._cancelled = True

    def wait(self) -> None:
        """Return when no job is queued or running (jobs submitted by jobs included)."""
        with self._condition:
            self._condition.wait_for(lambda: self._pending == 0)

    def cancel_and_wait(self) -> None:
        self.cancel()
        self.wait()

    def close(self) -> None:
        self._executor.shutdown(wait=True)
