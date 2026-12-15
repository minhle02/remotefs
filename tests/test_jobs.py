"""JobPool: one job per archive; jobs submit jobs; the first error stops the rest."""

from __future__ import annotations

import threading
import time

import pytest

from remotefilesystem.errors import Cancelled
from remotefilesystem.transcode._jobs import JobPool


def test_wait_returns_after_the_last_job_including_the_ones_jobs_submit():
    pool = JobPool(4)
    done: list[int] = []
    lock = threading.Lock()

    def job(depth: int) -> None:
        time.sleep(0.01)
        with lock:
            done.append(depth)
        if depth < 5:
            pool.submit(job, depth + 1)
            pool.submit(job, depth + 1)

    pool.submit(job, 0)
    pool.wait()
    assert len(done) == 2 ** 6 - 1
    assert pool.first_error is None and not pool.cancelled
    pool.close()


def test_the_first_error_is_kept_and_later_jobs_do_not_start():
    pool = JobPool(1)
    started: list[str] = []
    skipped: list[str] = []
    release = threading.Event()

    def bad() -> None:
        release.wait(5)
        raise ValueError("first")

    def later(name: str) -> None:
        started.append(name)

    pool.submit(bad)
    pool.submit(later, "x", skipped=lambda: skipped.append("x"))     # queued behind the bad one
    pool.submit(later, "y", skipped=lambda: skipped.append("y"))
    release.set()
    pool.wait()
    assert isinstance(pool.first_error, ValueError) and str(pool.first_error) == "first"
    assert pool.cancelled
    assert started == [] and skipped == ["x", "y"]
    pool.close()


def test_a_second_error_does_not_replace_the_first():
    pool = JobPool(2)
    barrier = threading.Barrier(2)

    def bad(name: str) -> None:
        barrier.wait()
        raise ValueError(name)

    pool.submit(bad, "a")
    pool.submit(bad, "b")
    pool.wait()
    assert isinstance(pool.first_error, ValueError)
    pool.close()


def test_cancelled_is_not_an_error_and_cancel_skips_what_has_not_started():
    pool = JobPool(1)
    ran: list[int] = []

    def stops() -> None:
        pool.cancel()
        raise Cancelled()

    pool.submit(stops)
    pool.submit(ran.append, 1)
    pool.wait()
    assert pool.first_error is None and pool.cancelled and ran == []
    pool.close()


def test_errors_after_a_cancel_are_its_echo_and_are_not_kept():
    pool = JobPool(1)
    pool.cancel()
    pool.submit(lambda: None)
    pool.wait()
    assert pool.first_error is None
    pool.close()


def test_fail_from_inside_a_job_is_kept_even_when_the_job_then_raises_something_else():
    pool = JobPool(1)

    def job() -> None:
        pool.fail(OSError("disk"))
        raise RuntimeError("echo")

    pool.submit(job)
    pool.wait()
    assert isinstance(pool.first_error, OSError)
    pool.close()


def test_cancel_and_wait_returns_when_running_jobs_end():
    pool = JobPool(2)
    started = threading.Event()

    def long_job() -> None:
        started.set()
        while not pool.cancelled:
            time.sleep(0.005)
        raise Cancelled()

    pool.submit(long_job)
    assert started.wait(2)
    pool.cancel_and_wait()
    assert pool.first_error is None
    pool.close()


def test_wait_with_no_jobs_returns_at_once():
    pool = JobPool(1)
    pool.wait()
    pool.close()
    with pytest.raises(RuntimeError):
        pool.submit(lambda: None)    # a closed pool takes no more
