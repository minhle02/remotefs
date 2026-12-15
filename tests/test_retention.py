"""Retention (R-RET-1 to R-RET-4): sweeps with a clock that tests set."""

from __future__ import annotations

import sys

import pytest

from cache_fakes import FakeClock, hold_lock_in_subprocess
from remotefilesystem.cache import CacheRoot, CacheSettings, RemoteCache, long_path
from remotefilesystem.spec import Part, RemoteFileSpec


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def remote(tmp_path, clock):
    cache = RemoteCache(tmp_path / "remote", CacheSettings(clock=clock, lock_timeout=0.3))
    yield cache
    cache.close()


def build_complete(remote: RemoteCache, version: int, *paths: str) -> None:
    with remote.begin(version) as build:
        for path in paths or ("a.txt",):
            with build.store.open_leaf(path) as file:
                file.write(b"zz")
            build.store.commit(path, 2)
        build.finish()


def test_a_version_is_deleted_three_days_and_a_second_after_its_last_access(remote, clock):
    build_complete(remote, 1)
    clock.advance(days=3, seconds=1)
    report = remote.sweep()
    assert report.versions_deleted == 1
    assert remote.state(1) is None and not remote.version_folder(1).exists()
    assert remote.serving() is None


def test_a_version_is_kept_after_two_days(remote, clock):
    build_complete(remote, 1)
    clock.advance(days=2)
    assert remote.sweep().versions_deleted == 0
    assert remote.state(1) is not None and remote.version_folder(1).exists()


def test_a_read_keeps_the_version(remote, clock):
    build_complete(remote, 1)
    clock.advance(days=2)
    remote.touch(1, "a.txt")
    clock.advance(days=2)
    assert remote.sweep().versions_deleted == 0
    clock.advance(days=1.1)
    assert remote.sweep().versions_deleted == 1


def test_an_unfinished_and_a_failed_version_expire_too(remote, clock):
    with remote.begin(1) as build:
        build.fail("x")
    with remote.begin(2):
        pass
    clock.advance(days=4)
    assert remote.sweep().versions_deleted == 2
    assert remote.db.versions() == []


def test_touch_within_the_interval_writes_nothing_and_after_it_moves_last_access(remote, clock):
    build_complete(remote, 1)
    start = remote.entries(1)[0].last_access
    clock.advance(seconds=100)
    remote.touch(1, "a.txt")
    assert remote.entries(1)[0].last_access == start + 100
    clock.advance(seconds=59)
    remote.touch(1, "a.txt")
    assert remote.entries(1)[0].last_access == start + 100
    clock.advance(seconds=2)
    remote.touch(1, "a.txt")
    assert remote.entries(1)[0].last_access == start + 161


def make_plain(remote: RemoteCache, version: int, path: str) -> None:
    remote.plain_path(version, path).write_bytes(b"plain")
    remote.touch_plain(version, path)


def test_a_plain_copy_older_than_three_days_is_deleted_and_the_leaf_kept(remote, clock):
    build_complete(remote, 1, "old.txt", "new.txt")
    make_plain(remote, 1, "old.txt")
    clock.advance(days=2)
    make_plain(remote, 1, "new.txt")
    remote.touch(1, "old.txt")                     # the version and leaves are read as well
    remote.touch(1, "new.txt")
    clock.advance(days=1.5)
    remote.touch(1, "old.txt")
    report = remote.sweep()
    assert report.plain_deleted == 1 and report.versions_deleted == 0
    assert not remote.plain_path(1, "old.txt").exists() and remote.plain_path(1, "new.txt").exists()
    assert remote.leaf_path(1, "old.txt").exists()
    rows = {e.path: e for e in remote.entries(1)}
    assert rows["old.txt"].plain_access is None and rows["new.txt"].plain_access is not None


def test_a_leased_version_and_its_plain_copies_are_kept(remote, clock):
    build_complete(remote, 1)
    make_plain(remote, 1, "a.txt")
    clock.advance(days=10)
    with hold_lock_in_subprocess(remote.lease_path(1), shared=True):
        report = remote.sweep()
        assert report.versions_deleted == 0 and report.plain_deleted == 0
        assert remote.plain_path(1, "a.txt").exists() and remote.state(1) is not None
    assert remote.sweep().versions_deleted == 1


def test_a_version_stuck_deleting_is_finished(remote):
    build_complete(remote, 1)
    remote.db.save_state(1, "deleting", 1.0)
    assert remote.sweep().versions_deleted == 1
    assert remote.state(1) is None and not remote.version_folder(1).exists()


def test_a_complete_version_with_leftover_chunks_is_cleaned(remote):
    build_complete(remote, 1)
    folder = remote.version_folder(1)
    (folder / "download").mkdir()
    (folder / "download" / "chunk-0.data").write_bytes(b"c")
    (folder / "spool").mkdir()
    report = remote.sweep()
    assert report.leftovers_deleted == 2
    assert not (folder / "download").exists() and not (folder / "spool").exists()
    assert remote.leaf_path(1, "a.txt").exists()


def test_orphans_are_deleted(remote):
    build_complete(remote, 1)
    (remote.folder / "v9" / "store").mkdir(parents=True)
    remote.lease_path(9).write_bytes(b"")
    remote.lease_path(8).write_bytes(b"")
    report = remote.sweep()
    assert report.orphans_deleted == 3
    assert not (remote.folder / "v9").exists() and not remote.lease_path(9).exists()
    assert not remote.lease_path(8).exists() and remote.version_folder(1).exists()


def test_an_orphan_under_a_lease_is_kept(remote):
    build_complete(remote, 1)
    (remote.folder / "v9").mkdir()
    with hold_lock_in_subprocess(remote.lease_path(9), shared=True):
        assert remote.sweep().orphans_deleted == 0
        assert (remote.folder / "v9").exists()


def test_a_remote_file_whose_writer_lock_another_process_holds_is_skipped(remote, clock):
    build_complete(remote, 1)
    clock.advance(days=5)
    with hold_lock_in_subprocess(remote.folder / ".rfs-cache.lock", shared=False):
        report = remote.sweep()
        assert report.skipped_busy == 1 and report.versions_deleted == 0
    assert remote.sweep().versions_deleted == 1


def test_the_root_sweeps_every_remote_folder(tmp_path, clock):
    root = CacheRoot(tmp_path / "cache", CacheSettings(clock=clock))
    specs = [RemoteFileSpec(id=name, version=1, parts=(Part("r", 1),), size_in_bytes=1)
             for name in ("one", "two")]
    for spec in specs:
        build_complete(root.remote(spec), 1)
    (tmp_path / "cache" / "not-a-remote").mkdir()
    assert root.remote(specs[0]) is root.remote(specs[0])
    clock.advance(days=4)
    report = root.sweep()
    assert report.versions_deleted == 2
    fresh = CacheRoot(tmp_path / "cache", CacheSettings(clock=clock))     # a new process: it finds them by their database
    assert fresh.sweep().versions_deleted == 0
    root.close()
    fresh.close()


@pytest.mark.skipif(sys.platform != "win32", reason="only Windows keeps a file that is open from being deleted")
def test_windows_a_version_with_a_leaf_open_stays_deleting_and_goes_after_it_closes(remote, clock):
    build_complete(remote, 1)
    clock.advance(days=4)
    with open(long_path(remote.leaf_path(1, "a.txt")), "rb"):
        assert remote.sweep().versions_deleted == 0
        info = remote.state(1)
        assert info is not None and info.state == "deleting"
    assert remote.sweep().versions_deleted == 1
    assert remote.state(1) is None and not remote.version_folder(1).exists()


@pytest.mark.skipif(sys.platform != "win32", reason="only Windows keeps a file that is open from being deleted")
def test_windows_a_plain_copy_that_is_open_is_kept_until_the_next_sweep(remote, clock):
    build_complete(remote, 1)
    plain = remote.plain_path(1, "a.txt")
    plain.write_bytes(b"p")
    remote.touch_plain(1, "a.txt")
    clock.advance(days=3, seconds=1)
    with open(plain, "rb"):
        remote.touch(1, "a.txt")                    # the version stays; the plain copy is old
        assert remote.sweep().plain_deleted == 0
        assert remote.has_plain(1, "a.txt")
    assert remote.sweep().plain_deleted == 1 and not plain.exists()


def test_a_plain_copy_that_cannot_be_deleted_is_kept_and_the_sweep_goes_on(remote, clock, monkeypatch):
    build_complete(remote, 1, "a.txt", "b.txt")
    for name in ("a.txt", "b.txt"):
        remote.plain_path(1, name).write_bytes(b"p")
        remote.touch_plain(1, name)
    clock.advance(days=3, seconds=1)
    remote.touch(1, "a.txt")
    real_unlink = type(remote.plain_path(1, "a.txt")).unlink

    def unlink(self, missing_ok=False):
        if self.name == "a.txt":
            raise PermissionError(13, "in use")      # what Windows says for an open file
        return real_unlink(self, missing_ok=missing_ok)

    with monkeypatch.context() as patch:
        patch.setattr(type(remote.plain_path(1, "a.txt")), "unlink", unlink)
        report = remote.sweep()
    assert report.plain_deleted == 1 and remote.has_plain(1, "a.txt") and not remote.has_plain(1, "b.txt")
