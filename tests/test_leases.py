"""Leases (R-LOCK-4): a version that is read is not deleted."""

from __future__ import annotations

import pytest

from cache_fakes import FakeClock, hold_lock_in_subprocess
from remotefilesystem.cache import CacheSettings, RemoteCache
from remotefilesystem.cache._events import Delete


@pytest.fixture
def remote(tmp_path):
    cache = RemoteCache(tmp_path / "remote", CacheSettings(clock=FakeClock(), lock_timeout=0.3))
    yield cache
    cache.close()


def build_complete(remote: RemoteCache, version: int) -> None:
    with remote.begin(version) as build:
        with build.store.open_leaf("a.txt") as file:
            file.write(b"zz")
        build.store.commit("a.txt", 2)
        build.finish()


def test_a_lease_on_a_complete_version(remote):
    build_complete(remote, 1)
    with remote.lease(1) as lease:
        assert lease.version == 1


def test_a_lease_on_a_building_version_is_a_lookup_error_and_lets_go(remote):
    with remote.begin(1):
        with pytest.raises(LookupError):
            remote.lease(1)
    with pytest.raises(LookupError):
        remote.lease(7)                         # no such version
    from remotefilesystem.cache._oslock import FileLock
    free = FileLock(remote.lease_path(1))
    assert free.acquire(False, 0)               # the failed lease did not keep its lock
    free.release()


def test_a_lease_on_a_deleting_version_is_a_lookup_error(remote):
    build_complete(remote, 1)
    remote.db.save_state(1, "deleting", 1.0)
    with pytest.raises(LookupError):
        remote.lease(1)


def test_a_superseded_version_under_a_lease_from_another_process_stays(remote):
    build_complete(remote, 1)
    build_complete(remote, 2)                   # 1 is superseded, and deleted: no lease held it
    assert remote.state(1) is None
    build_complete(remote, 3)
    with hold_lock_in_subprocess(remote.lease_path(3), shared=True):
        build_complete(remote, 4)               # 3 is superseded, but held
        assert remote.state(3).state == "superseded"                      # type: ignore[union-attr]
        machine = remote.dispatch(3, Delete())
        assert machine.state.name == "superseded" and remote.version_folder(3).exists()
        assert remote.sweep().versions_deleted == 0
        assert remote.version_folder(3).exists()
    report = remote.sweep()                     # the lease is closed now
    assert report.versions_deleted == 1
    assert remote.state(3) is None and not remote.version_folder(3).exists()
    assert remote.entries(3) == [] and not remote.lease_path(3).exists()


def test_a_lease_in_this_process_holds_off_the_delete_until_it_is_closed(remote):
    build_complete(remote, 1)
    lease = remote.lease(1)
    build_complete(remote, 2)
    assert remote.state(1).state == "superseded"                          # type: ignore[union-attr]
    remote.sweep()
    assert remote.version_folder(1).exists()
    lease.close()
    lease.close()
    remote.sweep()
    assert remote.state(1) is None and not remote.version_folder(1).exists()


def test_a_lease_asked_of_a_superseded_version_is_given(remote):
    build_complete(remote, 1)
    first = remote.lease(1)
    build_complete(remote, 2)
    with remote.lease(1):
        pass
    first.close()
