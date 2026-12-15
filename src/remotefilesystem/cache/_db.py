"""The database of one remote file (R-CACHE-2, R-LOCK-3). All the SQL of the cache is here."""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from ._names import disk_path

SCHEMA = "2"

_TABLES = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS versions (
    version     INTEGER PRIMARY KEY,
    state       TEXT NOT NULL,
    why         TEXT,
    created     REAL NOT NULL,
    completed   REAL,
    last_access REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS entries (
    version      INTEGER NOT NULL,
    path         TEXT NOT NULL,
    state        TEXT NOT NULL,
    size         INTEGER,
    stored_size  INTEGER,
    why          TEXT,
    last_access  REAL NOT NULL,
    plain_access REAL,
    disk_path    TEXT NOT NULL,
    PRIMARY KEY (version, path)
);
CREATE TABLE IF NOT EXISTS failed_parts (
    version INTEGER NOT NULL, name TEXT NOT NULL, why TEXT NOT NULL,
    PRIMARY KEY (version, name)
);
"""


class DatabaseDamaged(Exception):
    """The file does not open, fails its check, or has another schema."""


@dataclass(frozen=True)
class VersionInfo:
    version: int
    state: str
    why: str | None
    created: float
    completed: float | None
    last_access: float


@dataclass(frozen=True)
class EntryRow:
    version: int
    path: str
    state: str
    size: int | None
    stored_size: int | None
    why: str | None
    last_access: float
    plain_access: float | None
    disk_path: str


@dataclass(frozen=True)
class PartRow:
    version: int
    name: str
    why: str


_VERSION = "version, state, why, created, completed, last_access"
_ENTRY = "version, path, state, size, stored_size, why, last_access, plain_access, disk_path"


def _is_busy(error: sqlite3.Error) -> bool:
    return "locked" in str(error) or "busy" in str(error)


class Database:
    """One connection, behind a lock; each call is short. Opened with ``Database.open``."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self._lock = threading.RLock()
        self._depth = 0

    @classmethod
    def open(cls, path: Path) -> Database:
        """Open or make the database. Raises ``DatabaseDamaged`` if it cannot be trusted."""
        conn = sqlite3.connect(path, timeout=10, isolation_level=None, check_same_thread=False)
        try:
            conn.execute("PRAGMA busy_timeout=10000")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            if conn.execute("PRAGMA quick_check").fetchone() != ("ok",):
                raise DatabaseDamaged("the check failed")
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not tables:
                conn.execute("BEGIN IMMEDIATE")
                for statement in _TABLES.split(";"):
                    if statement.strip():
                        conn.execute(statement)
                conn.execute("INSERT OR IGNORE INTO meta VALUES ('schema', ?)", (SCHEMA,))
                conn.execute("COMMIT")
            row = conn.execute("SELECT value FROM meta WHERE key='schema'").fetchone()
            if row is None or row[0] != SCHEMA:
                raise DatabaseDamaged("another schema")
            for table in ("versions", "entries", "failed_parts"):
                conn.execute(f"SELECT 1 FROM {table} LIMIT 1")
        except sqlite3.Error as error:
            conn.close()
            if _is_busy(error):
                raise
            raise DatabaseDamaged(str(error)) from None
        except DatabaseDamaged:
            conn.close()
            raise
        return cls(conn)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        with self._lock:
            if self._depth:                    # inside one already: it is the outer one that ends
                yield
                return
            self._conn.execute("BEGIN IMMEDIATE")
            self._depth = 1
            try:
                yield
            except BaseException:
                self._depth = 0
                self._conn.execute("ROLLBACK")
                raise
            self._depth = 0
            self._conn.execute("COMMIT")

    def _run(self, sql: str, args: tuple = ()) -> None:
        with self._lock:
            self._conn.execute(sql, args)

    def _rows(self, sql: str, args: tuple = ()) -> list[tuple]:
        with self._lock:
            return self._conn.execute(sql, args).fetchall()

    # --- versions ---------------------------------------------------------------------

    def version_row(self, version: int) -> VersionInfo | None:
        rows = self._rows(f"SELECT {_VERSION} FROM versions WHERE version=?", (version,))
        return VersionInfo(*rows[0]) if rows else None

    def versions(self) -> list[VersionInfo]:
        return [VersionInfo(*r) for r in self._rows(f"SELECT {_VERSION} FROM versions ORDER BY version")]

    def serving(self) -> int | None:
        rows = self._rows("SELECT MAX(version) FROM versions WHERE state='complete'")
        return rows[0][0]

    def older_complete(self, version: int) -> list[int]:
        return [r[0] for r in self._rows(
            "SELECT version FROM versions WHERE state='complete' AND version<? ORDER BY version",
            (version,))]

    def save_state(self, version: int, state: str, now: float, why: str | None = None,
                   completed: float | None = None) -> None:
        with self.transaction():
            if self.version_row(version) is None:
                self._run("INSERT INTO versions VALUES (?, ?, ?, ?, ?, ?)",
                          (version, state, why, now, completed, now))
            elif completed is None:
                self._run("UPDATE versions SET state=?, why=? WHERE version=?", (state, why, version))
            else:
                self._run("UPDATE versions SET state=?, why=?, completed=? WHERE version=?",
                          (state, why, completed, version))

    def delete_rows(self, version: int) -> None:
        with self.transaction():
            for table in ("versions", "entries", "failed_parts"):
                self._run(f"DELETE FROM {table} WHERE version=?", (version,))

    def touch_version(self, version: int, now: float) -> None:
        self._run("UPDATE versions SET last_access=? WHERE version=?", (now, version))

    # --- entries ----------------------------------------------------------------------

    def entry(self, version: int, path: str) -> EntryRow | None:
        rows = self._rows(f"SELECT {_ENTRY} FROM entries WHERE version=? AND path=?", (version, path))
        return EntryRow(*rows[0]) if rows else None

    def entries(self, version: int) -> list[EntryRow]:
        return [EntryRow(*r) for r in self._rows(
            f"SELECT {_ENTRY} FROM entries WHERE version=? ORDER BY path", (version,))]

    def complete_entries(self, version: int) -> list[EntryRow]:
        return [e for e in self.entries(version) if e.state == "complete"]

    def upsert_entry(self, version: int, path: str, state: str, now: float, size: int | None = None,
                     stored_size: int | None = None, why: str | None = None) -> None:
        """Insert or replace the row of an entry; the plain copy's access is kept."""
        self._run(
            "INSERT INTO entries (version, path, state, size, stored_size, why, last_access, disk_path) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(version, path) DO UPDATE SET "
            "state=excluded.state, size=excluded.size, stored_size=excluded.stored_size, "
            "why=excluded.why, last_access=excluded.last_access, disk_path=excluded.disk_path",
            (version, path, state, size, stored_size, why, now, disk_path(path)))

    def delete_entry(self, version: int, path: str) -> None:
        self._run("DELETE FROM entries WHERE version=? AND path=?", (version, path))

    def delete_entries(self, version: int, states: tuple[str, ...] | None = None) -> None:
        if states is None:
            self._run("DELETE FROM entries WHERE version=?", (version,))
        else:
            marks = ",".join("?" * len(states))
            self._run(f"DELETE FROM entries WHERE version=? AND state IN ({marks})", (version, *states))

    def touch_entry(self, version: int, path: str, now: float) -> None:
        with self.transaction():
            self._run("UPDATE entries SET last_access=? WHERE version=? AND path=?", (now, version, path))
            self.touch_version(version, now)

    def touch_plain(self, version: int, path: str, now: float) -> None:
        self._run("UPDATE entries SET plain_access=? WHERE version=? AND path=?", (now, version, path))

    def plain_older_than(self, version: int, cutoff: float) -> list[EntryRow]:
        return [EntryRow(*r) for r in self._rows(
            f"SELECT {_ENTRY} FROM entries WHERE version=? AND plain_access IS NOT NULL "
            "AND plain_access<? ORDER BY path", (version, cutoff))]

    def clear_plain(self, version: int, path: str) -> None:
        self._run("UPDATE entries SET plain_access=NULL WHERE version=? AND path=?", (version, path))

    # --- failed parts -----------------------------------------------------------------

    def failed_parts(self, version: int) -> list[PartRow]:
        return [PartRow(*r) for r in self._rows(
            "SELECT version, name, why FROM failed_parts WHERE version=? ORDER BY name", (version,))]

    def add_failed_part(self, version: int, name: str, why: str) -> None:
        self._run("INSERT OR REPLACE INTO failed_parts VALUES (?, ?, ?)", (version, name, why))

    def delete_failed_parts(self, version: int) -> None:
        self._run("DELETE FROM failed_parts WHERE version=?", (version,))
