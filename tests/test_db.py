"""The database of a remote file: schema, WAL, and a damaged file (R-CACHE-2, R-LOCK-3)."""

from __future__ import annotations

import sqlite3
import threading
from contextlib import closing

import pytest

from cache_fakes import FakeClock, hold_lock_in_subprocess
from remotefilesystem.cache import CacheSettings, RemoteCache
from remotefilesystem.cache._db import Database, DatabaseDamaged  # noqa
from remotefilesystem.cache._remote import DB_NAME


def test_the_schema_is_made_and_wal_is_on(tmp_path):
    db = Database.open(tmp_path / DB_NAME)
    conn = sqlite3.connect(tmp_path / DB_NAME)
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"meta", "versions", "entries", "failed_parts"} <= tables
    assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)
    assert conn.execute("SELECT value FROM meta WHERE key='schema'").fetchone() == ("2",)
    conn.close()
    db.close()


def test_a_second_connection_reads_while_the_first_writes(tmp_path):
    db = Database.open(tmp_path / DB_NAME)
    other = Database.open(tmp_path / DB_NAME)
    db.save_state(1, "complete", 10.0, completed=10.0)
    with db.transaction():
        db.save_state(2, "building", 11.0)
        assert [v.version for v in other.versions()] == [1]       # the open transaction is not seen
    assert [v.version for v in other.versions()] == [1, 2]
    assert other.serving() == 1
    db.close()
    other.close()


def test_rows_come_back_as_dataclasses(tmp_path):
    db = Database.open(tmp_path / DB_NAME)
    db.save_state(3, "failed", 1.0, why="no")
    info = db.version_row(3)
    assert info is not None and (info.state, info.why, info.created, info.last_access) == ("failed", "no", 1.0, 1.0)
    db.upsert_entry(3, "a/b.txt", "complete", 2.0, size=5, stored_size=9)
    db.touch_plain(3, "a/b.txt", 3.0)
    db.upsert_entry(3, "a/b.txt", "complete", 4.0, size=6, stored_size=9)     # the plain access stays
    row = db.entry(3, "a/b.txt")
    assert row is not None and (row.size, row.plain_access, row.last_access) == (6, 3.0, 4.0)
    db.add_failed_part(3, "p1", "bad")
    assert [(p.name, p.why) for p in db.failed_parts(3)] == [("p1", "bad")]
    db.delete_rows(3)
    assert db.version_row(3) is None and db.entries(3) == [] and db.failed_parts(3) == []
    db.close()


def test_threads_may_share_the_connection(tmp_path):
    db = Database.open(tmp_path / DB_NAME)

    def work(n: int) -> None:
        for i in range(20):
            db.upsert_entry(1, f"{n}/{i}", "complete", 1.0)

    threads = [threading.Thread(target=work, args=(n,)) for n in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(db.entries(1)) == 80
    db.close()


def _good_file(path):
    Database.open(path).close()


def _garbage(path):
    path.write_bytes(b"this is not a database" * 100)


def _truncated(path):
    _good_file(path)
    with closing(sqlite3.connect(path)) as conn, conn:        # ``with conn`` commits, it does not close
        for i in range(200):
            conn.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (f"k{i}", "x" * 200))
    for suffix in ("-wal", "-shm"):
        path.with_name(path.name + suffix).unlink(missing_ok=True)
    path.write_bytes(path.read_bytes()[:150])


def _wrong_schema(path):
    _good_file(path)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("UPDATE meta SET value='99' WHERE key='schema'")


@pytest.mark.parametrize("damage", [_garbage, _truncated, _wrong_schema])
def test_a_damaged_file_is_found(tmp_path, damage):
    damage(tmp_path / DB_NAME)
    with pytest.raises(DatabaseDamaged):
        Database.open(tmp_path / DB_NAME)


@pytest.mark.parametrize("damage", [_garbage, _truncated, _wrong_schema])
def test_a_damaged_database_is_made_again_empty_and_the_versions_deleted(tmp_path, damage):
    folder = tmp_path / "remote"
    folder.mkdir()
    damage(folder / DB_NAME)
    (folder / "v1" / "store").mkdir(parents=True)
    (folder / "v1" / "store" / "a.zst").write_bytes(b"x")
    remote = RemoteCache(folder, CacheSettings(clock=FakeClock()))
    assert remote.serving() is None and remote.state(1) is None
    assert not (folder / "v1").exists()
    remote.close()


def test_a_version_held_by_a_lease_stays_when_the_database_is_made_again(tmp_path):
    folder = tmp_path / "remote"
    (folder / "v1").mkdir(parents=True)
    (folder / "v2").mkdir()
    _garbage(folder / DB_NAME)
    with hold_lock_in_subprocess(folder / "v1.lease", shared=True):
        remote = RemoteCache(folder, CacheSettings(clock=FakeClock()))
        assert remote.serving() is None
        assert (folder / "v1").exists() and not (folder / "v2").exists()
        assert remote.state(1) is None                 # an orphan now, for a later sweep
    report = remote.sweep()
    assert report.orphans_deleted >= 1 and not (folder / "v1").exists()
    remote.close()
