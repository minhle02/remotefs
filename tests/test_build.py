"""Building a version: ``begin``, the leaf store, resume, ``finish`` and ``fail`` (R-LOCK-1, R-TX-6, R-TX-7)."""

from __future__ import annotations

from pathlib import Path

import pytest

from cache_fakes import FakeClock, begin_in_subprocess
from remotefilesystem.cache import CacheSettings, RemoteCache, VersionBuild
from remotefilesystem.errors import Busy, InvalidTransition
from remotefilesystem.events import EntryAdded, EntryCompleted, EntryFailed, PartFailed


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def remote(tmp_path: Path, clock: FakeClock):
    cache = RemoteCache(tmp_path / "remote", CacheSettings(clock=clock, lock_timeout=0.3))
    yield cache
    cache.close()


def write_leaf(build: VersionBuild, path: str, data: bytes = b"zstd-bytes", size: int = 100) -> None:
    with build.store.open_leaf(path) as file:
        file.write(data)
    build.store.commit(path, size)


def chunks(build: VersionBuild) -> Path:
    path = build.download_dir / "chunk-0.data"
    path.write_bytes(b"c")
    return path


def test_begin_of_a_new_version_makes_folders_and_a_building_row(remote):
    with remote.begin(1) as build:
        folder = remote.version_folder(1)
        assert all((folder / name).is_dir() for name in ("download", "spool", "store", "plain"))
        info = remote.state(1)
        assert info is not None and info.state == "building"
        assert not build.resumed and build.download_dir == folder / "download"
        assert build.spool_dir == folder / "spool"


def test_a_second_begin_from_another_process_waits_then_is_busy_and_gets_in_after_close(remote):
    build = remote.begin(1)
    answer, seconds, message = begin_in_subprocess(remote.folder, 2, timeout=0.5)
    assert answer == "busy" and 0.4 <= seconds < 5
    assert "is being built by another process" in message and str(remote.folder.parent) not in message
    build.close()
    answer, _, resumed = begin_in_subprocess(remote.folder, 2, timeout=5)
    assert (answer, resumed) == ("began", False)


def test_a_second_begin_in_this_process_is_busy_too(remote, tmp_path):
    other = RemoteCache(remote.folder, CacheSettings(lock_timeout=0.1))
    with remote.begin(1):
        with pytest.raises(Busy):
            other.begin(2)
    other.close()


def test_the_leaf_store_commits_with_both_sizes(remote, clock):
    with remote.begin(1) as build:
        store = build.store
        assert not store.is_complete("a/b.txt")
        with store.open_leaf("a/b.txt") as file:
            file.write(b"12345")
        row = remote.entries(1)[0]
        assert (row.path, row.state) == ("a/b.txt", "writing")
        assert (remote.version_folder(1) / "store/a/b.txt.zst.part").exists()
        store.commit("a/b.txt", 77)
        row = remote.entries(1)[0]
        assert (row.state, row.size, row.stored_size, row.why) == ("complete", 77, 5, None)
        assert store.is_complete("a/b.txt")
        assert remote.leaf_path(1, "a/b.txt").read_bytes() == b"12345"
        assert not remote.leaf_path(1, "a/b.txt").with_name("b.txt.zst.part").exists()


def test_discard_removes_the_files_and_the_row_but_keeps_a_failed_reason(remote):
    with remote.begin(1) as build:
        store = build.store
        write_leaf(build, "x")
        store.discard("x")
        assert remote.entries(1) == [] and not remote.leaf_path(1, "x").exists()
        assert not store.is_complete("x")
        with store.open_leaf("y") as file:
            file.write(b"half")
        store.discard("y")
        build.record(EntryFailed("y", "bad entry"))
        store.discard("y")
        [row] = remote.entries(1)
        assert (row.path, row.state, row.why) == ("y", "failed", "bad entry")


def test_a_path_that_leaves_the_store_is_refused(remote):
    with remote.begin(1) as build:
        with pytest.raises(ValueError):
            build.store.open_leaf("../../escape")


def test_record_keeps_failed_entries_and_parts_and_ignores_the_others(remote):
    with remote.begin(1) as build:
        build.record(EntryAdded("a", 1))
        build.record(EntryCompleted("a"))
        build.record(EntryFailed("b", "needs a part"))
        build.record(PartFailed("part.002", "not authentic"))
        assert [(e.path, e.state, e.why) for e in remote.entries(1)] == [("b", "failed", "needs a part")]
        assert [(p.name, p.why) for p in remote.failed_parts(1)] == [("part.002", "not authentic")]


def test_resume_cleans_what_was_half_done_and_keeps_complete_leaves(remote):
    with remote.begin(1) as build:
        write_leaf(build, "keep/1.txt")
        write_leaf(build, "keep/2.txt")
        with build.store.open_leaf("writing.txt") as file:
            file.write(b"half")
        build.record(EntryFailed("bad.txt", "no"))
        build.record(PartFailed("p", "no"))
        (build.spool_dir / "spool-1").write_bytes(b"spool")
        chunk = chunks(build)
        stray = remote.leaf_path(1, "stray.txt")
        stray.write_bytes(b"no row")
    with remote.begin(1) as build:
        assert build.resumed
        assert sorted(e.path for e in remote.entries(1)) == ["keep/1.txt", "keep/2.txt"]
        assert remote.failed_parts(1) == []
        assert not list(build.spool_dir.iterdir())
        assert not list((remote.version_folder(1) / "store").rglob("*.part"))
        assert not stray.exists()
        assert remote.leaf_path(1, "keep/1.txt").exists() and chunk.exists()
        assert build.store.is_complete("keep/1.txt") and not build.store.is_complete("writing.txt")


@pytest.mark.parametrize("damage", ["truncate", "missing"])
def test_a_leaf_that_does_not_match_drops_every_leaf_and_keeps_the_chunks(remote, damage):
    with remote.begin(1) as build:
        write_leaf(build, "one", b"1111")
        write_leaf(build, "two", b"2222")
        chunk = chunks(build)
        (remote.version_folder(1) / "plain/one").write_bytes(b"p")
    leaf = remote.leaf_path(1, "one")
    if damage == "truncate":
        leaf.write_bytes(b"11")
    else:
        leaf.unlink()
    with remote.begin(1) as build:
        assert remote.entries(1) == []
        assert not list((remote.version_folder(1) / "store").rglob("*")) and chunk.exists()
        assert not build.store.is_complete("two")


def test_finish_supersedes_and_deletes_the_older_version_and_the_chunks(remote):
    with remote.begin(1) as build:
        write_leaf(build, "a")
        build.finish()
    assert remote.state(1).state == "complete" and remote.serving() == 1       # type: ignore[union-attr]
    with remote.begin(2) as build:
        write_leaf(build, "a")
        chunks(build)
        (build.spool_dir / "s").write_bytes(b"s")
        build.finish()
        folder = remote.version_folder(2)
        assert not (folder / "download").exists() and not (folder / "spool").exists()
    assert remote.state(1) is None and not remote.version_folder(1).exists()
    assert remote.entries(1) == [] and not remote.lease_path(1).exists()
    assert remote.serving() == 2 and remote.leaf_path(2, "a").exists()


def test_an_older_version_under_a_lease_stays_superseded(remote):
    with remote.begin(1) as build:
        write_leaf(build, "a")
        build.finish()
    lease = remote.lease(1)
    with remote.begin(2) as build:
        build.finish()
    assert remote.state(1).state == "superseded"                              # type: ignore[union-attr]
    assert remote.version_folder(1).exists() and remote.serving() == 2
    lease.close()


def test_fail_then_begin_resumes(remote):
    with remote.begin(1) as build:
        write_leaf(build, "a")
        build.fail("the download failed")
    info = remote.state(1)
    assert info is not None and (info.state, info.why) == ("failed", "the download failed")
    with remote.begin(1) as build:
        assert build.resumed and remote.state(1).state == "building"          # type: ignore[union-attr]
        assert build.store.is_complete("a")


def test_close_without_finish_leaves_it_building_and_the_next_begin_resumes(remote):
    build = remote.begin(1)
    build.close()
    build.close()
    assert remote.state(1).state == "building"                                # type: ignore[union-attr]
    with remote.begin(1) as again:
        assert again.resumed


def test_begin_on_a_complete_version_is_an_invalid_transition_and_lets_go_of_the_lock(remote):
    with remote.begin(1) as build:
        build.finish()
    with pytest.raises(InvalidTransition):
        remote.begin(1)
    with remote.begin(2):                      # the writer lock was released
        pass


def test_begin_after_the_old_one_was_stuck_deleting_finishes_the_delete(remote):
    with remote.begin(1) as build:
        write_leaf(build, "a")
        build.fail("x")
    remote.db.save_state(1, "deleting", 1.0)
    with remote.begin(1) as build:
        assert build.resumed and remote.entries(1) == []
        assert remote.state(1).state == "building"                            # type: ignore[union-attr]


def test_touch_is_throttled_by_the_interval(remote, clock):
    with remote.begin(1) as build:
        write_leaf(build, "a")
        build.finish()
    start = remote.entries(1)[0].last_access
    clock.advance(seconds=10)
    remote.touch(1, "a")
    assert remote.entries(1)[0].last_access == start + 10
    clock.advance(seconds=30)
    remote.touch(1, "a")
    assert remote.entries(1)[0].last_access == start + 10          # within 60 s: nothing written
    clock.advance(seconds=31)
    remote.touch(1, "a")
    assert remote.entries(1)[0].last_access == start + 71
    assert remote.state(1).last_access == start + 71               # type: ignore[union-attr]


def test_plain_path_makes_the_parents_and_refuses_an_escape(remote):
    with remote.begin(1):
        target = remote.plain_path(1, "d/e/f.txt")
        assert target.parent.is_dir()
        with pytest.raises(ValueError):
            remote.plain_path(1, "../../x")
