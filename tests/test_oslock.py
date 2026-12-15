"""The OS lock, against other processes and this one (R-LOCK-1)."""

from __future__ import annotations

import sys
import time

import pytest

from cache_fakes import hold_lock_in_subprocess, lock_held_by_a_process_that_dies
from remotefilesystem.cache._oslock import FileLock


@pytest.fixture
def path(tmp_path):
    return tmp_path / "the.lock"


@pytest.mark.parametrize("held_shared, wants_shared, gets_it", [
    (False, False, False), (False, True, False), (True, False, False), (True, True, True)])
def test_locks_against_another_process(path, held_shared, wants_shared, gets_it):
    with hold_lock_in_subprocess(path, shared=held_shared):
        lock = FileLock(path)
        assert lock.acquire(wants_shared, timeout=0) is gets_it
        lock.release()
    again = FileLock(path)
    assert again.acquire(False, timeout=0)       # the other process let go
    again.release()


@pytest.mark.parametrize("first_shared, second_shared, gets_it", [
    (False, False, False), (False, True, False), (True, False, False), (True, True, True)])
def test_two_locks_in_one_process_conflict_as_two_processes_would(path, first_shared, second_shared, gets_it):
    first, second = FileLock(path), FileLock(path)
    assert first.acquire(first_shared, 0)
    try:
        assert second.acquire(second_shared, 0) is gets_it
    finally:
        second.release()
        first.release()


def test_timeout_zero_returns_at_once(path):
    first = FileLock(path)
    assert first.acquire(False, 0)
    started = time.monotonic()
    assert not FileLock(path).acquire(False, 0)
    assert time.monotonic() - started < 0.2
    first.release()


def test_a_timeout_returns_false_after_about_that_long(path):
    first = FileLock(path)
    assert first.acquire(False, 0)
    started = time.monotonic()
    assert not FileLock(path).acquire(False, 0.5)
    assert 0.45 <= time.monotonic() - started < 1.5
    first.release()


def test_a_wait_ends_when_the_holder_lets_go(path):
    with hold_lock_in_subprocess(path, shared=False) as held:
        import threading
        threading.Timer(0.3, held.release).start()
        lock = FileLock(path)
        assert lock.acquire(False, 10)
        lock.release()


def test_a_process_that_dies_holding_the_lock_lets_it_go(path):
    held = lock_held_by_a_process_that_dies(path)
    assert not held.process.is_alive()
    lock = FileLock(path)
    assert lock.acquire(False, 0)
    lock.release()


def test_release_twice_is_harmless_and_the_lock_can_be_taken_again(path):
    lock = FileLock(path)
    assert lock.acquire(False, 0)
    lock.release()
    lock.release()
    assert not lock.held and lock.acquire(True, 0)
    lock.release()


def test_taking_a_held_lock_again_is_an_error(path):
    lock = FileLock(path)
    assert lock.acquire(False, 0)
    with pytest.raises(RuntimeError):
        lock.acquire(False, 0)
    lock.release()


def test_the_lock_of_this_platform_is_the_one_under_test():
    from remotefilesystem.cache import _oslock
    if sys.platform == "win32":
        assert hasattr(_oslock, "_kernel32"), "LockFileEx is the lock on Windows"
    else:
        assert hasattr(_oslock, "fcntl"), "flock is the lock elsewhere"


def test_remove_lets_the_lock_go_and_deletes_the_file(path):
    lock = FileLock(path)
    assert lock.acquire(False, timeout=0) and path.exists()
    lock.remove()
    assert not lock.held and not path.exists()
    lock.remove()                                          # harmless when not held
    other = FileLock(path)
    assert other.acquire(False, timeout=0)                 # the lock is free again
    other.release()
