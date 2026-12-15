# Phase 04: store — design

**Status:** built: 644 tests (155 new, 48 of them the state × event table), mypy clean; see §8 for where the build differs. Phase 04 of [INTENT.md §9](../INTENT.md#9-order-of-work).
Requirements: R-CACHE-1 to R-CACHE-3, R-LOCK-1 to R-LOCK-4, R-RET-1 to
R-RET-4, R-TX-6, R-TX-7, R-DL-8 (deleting the chunks), and the storage side of
R-API-4 (leases) and R-API-6 (last access).

## 1. Summary

Give each remote file a home on disk that survives crashes, other processes
and time. A folder per remote file holds a SQLite database and one folder per
version. The database knows each version's state and each leaf's state, size
and last access. A file lock lets one process build a version while others
read the complete one; a lease file keeps a version from being deleted while it
is read. Retention deletes what has not been read for 3 days. A version that
was cut short resumes: the chunks already downloaded and the leaves already
committed are kept, and if what is on disk does not match the database, the
leaves are thrown away and the version transcoded again from the chunks.

The life of a version is an explicit state machine: one class per state, each
with `enter`, `exit` and a `handle_<event>` per event it accepts, driven by one
`StateMachine`, and given everything it does through a `VersionContext`.

Phase 05 opens remote files, runs the download and the transcoder, joins
builds in the same process, reads leaves and makes plain copies, using what
this phase gives. Nothing here downloads, transcodes or decompresses.

| | As-is | To-be |
|---|---|---|
| Where things go | The caller passes folders to `DownloadSession` and `Transcoder` | `CacheRoot(root).remote(spec)`: `<root>/<prefix>-<id>/`, cleaned names; `v<version>/download`, `store`, `plain`, `spool` |
| Leaf state | `FolderStore`: a `.zst` exists or not | `DbLeafStore`: the database says complete, with the plaintext and stored sizes; the file follows it |
| Case of paths | `FolderStore` mixes `Log.txt` and `log.txt` on macOS (phase 03 §8) | The database is the truth, by exact path |
| Version lifecycle | One folder | State classes `Absent`, `Building`, `Failed`, `Complete`, `Superseded`, `Deleting`, driven by a `StateMachine` with events `Begin`, `Finish`, `Fail`, `Supersede`, `Expire`, `Delete`, `Deleted`, `Lease`. The state is saved in the database; an event a state does not accept is an error |
| Failed entries and parts | Events only | Recorded with their reason, so an open of a complete version can send them again |
| Many processes | Nothing | A writer lock per remote file (`flock` / `LockFileEx`), 30 minutes to wait, then `Busy`; SQLite in WAL mode |
| Reading safely | Nothing | `lease(version)`: a shared lock on `v<version>.lease`; deleting needs it exclusive |
| Retention | None | `sweep()`: `Expire` to versions not accessed for 3 days, `Delete` to superseded ones; plain copies not accessed for 3 days; orphan folders. Never what a lease holds |
| Resume | Phase 01 scans chunks; phase 03 skips complete leaves | `Building.enter` cleans `.part` files and spools, checks each complete leaf's file against the database, and drops the leaves (R-TX-7) if one does not match |
| Damaged database | — | Rebuilt empty; every version folder not held by a lease is deleted, the rest go at a later sweep |
| Chunks | Kept | Deleted with the spool when the version completes (R-DL-8) |
| Database access | — | Standard `sqlite3` behind one `Database` class of typed methods returning dataclasses; no ORM |

### 1.1 Philosophy

- The database is the truth about state; the files follow it.
- Each version state is a class; a state changes only through the `StateMachine`.
- A state reaches the world only through its `VersionContext`.
- Every `enter` and `exit` can run twice and do no harm.
- A file is written whole, then recorded: rename first, then the row.
- The OS holds the locks: a crashed process holds nothing.
- One writer per remote file; readers never wait for it.
- Delete only what no lease holds; when in doubt, keep it for the next sweep.
- Resume what can be trusted; drop what cannot, never guess.
- SQL in one place, plain `sqlite3`; no ORM.
- Time comes from a clock that tests can set.
- Names on disk are cleaned; paths in the database are exact.
- No local path in a message, event or error.
- Fakes in unit tests (a fake context, a clock, other processes as subprocesses); real files in the rest.

## 2. High-level design

```mermaid
sequenceDiagram
    participant C as Caller (phase 05)
    participant RC as RemoteCache
    participant L as Writer lock
    participant M as StateMachine (one version)
    participant S as current state
    participant X as VersionContext
    participant T as Transcoder (phase 03)

    C->>RC: remote(spec) via CacheRoot, then serving()
    alt this version complete
        C->>RC: lease(version)
        RC->>M: dispatch(Lease) (Complete and Superseded accept)
        RC-->>C: Lease (shared lock), entries() to report
    else not there, or half done
        C->>RC: begin(version)
        RC->>L: lock (waits up to 30 min, else Busy)
        RC->>M: load from the database, dispatch(Begin)
        M->>S: handle_begin, then exit, save, enter Building
        S->>X: make folders, clean for resume (R-TX-7)
        RC-->>C: VersionBuild: folders, store, record
        C->>T: run(..., store = build.store, on_event = build.record + forward)
        T->>X: leaves through DbLeafStore
        alt run ends
            C->>M: dispatch(Finish) via build.finish()
            M->>S: enter Complete: chunks and spool deleted, Supersede to older versions
        else run fails
            C->>M: dispatch(Fail(why)) via build.fail()
        end
        C->>L: build.close(): lock released
    end
    C->>RC: sweep(): Expire and Delete to old versions
```

The states and the events they accept. Any other event in a state raises
`InvalidTransition`.

```mermaid
stateDiagram-v2
    [*] --> Absent
    Absent --> Building: Begin
    Building --> Building: Begin (resume after a crash)
    Building --> Complete: Finish
    Building --> Failed: Fail
    Building --> Deleting: Expire (lease free)
    Failed --> Building: Begin (try again)
    Failed --> Deleting: Expire (lease free)
    Complete --> Superseded: Supersede
    Complete --> Deleting: Expire (lease free)
    Superseded --> Deleting: Delete or Expire (lease free)
    Deleting --> Deleting: Delete (try again)
    Deleting --> Absent: Deleted
    Absent --> [*]
```

| State \ Event | `Begin` | `Finish` | `Fail` | `Supersede` | `Expire` | `Delete` | `Deleted` | `Lease` |
|---|---|---|---|---|---|---|---|---|
| `Absent` | → `Building` | ✗ | ✗ | ✗ | stay | stay | ✗ | ✗ |
| `Building` | → `Building` | → `Complete` | → `Failed` | ✗ | → `Deleting` if the lease is free | ✗ | ✗ | ✗ |
| `Failed` | → `Building` | ✗ | ✗ | ✗ | → `Deleting` if free | ✗ | ✗ | ✗ |
| `Complete` | ✗ | ✗ | ✗ | → `Superseded` | → `Deleting` if free | ✗ | ✗ | stay (accepted) |
| `Superseded` | ✗ | ✗ | ✗ | ✗ | → `Deleting` if free | → `Deleting` if free | ✗ | stay (accepted) |
| `Deleting` | finish deleting, then `Building` | ✗ | ✗ | ✗ | → `Deleting` (retry) | → `Deleting` (retry) | → `Absent` | ✗ |

"If free" means the exclusive lease lock was taken without waiting; it is then
held by `Deleting` until it exits. If it is not free, the handler returns no
state: nothing changes, and a later sweep tries again.

## 3. Low-level design

```mermaid
classDiagram
    class CacheRoot {
        +root: Path
        +settings: CacheSettings
        +remote(spec) RemoteCache
        +sweep() SweepReport
    }
    class RemoteCache {
        +folder: Path
        +serving() int | None
        +state(version) VersionInfo | None
        +entries(version) list[EntryRow]
        +failed_parts(version) list[PartRow]
        +begin(version) VersionBuild
        +lease(version) Lease
        +touch(version, path) None
        +touch_plain(version, path) None
        +plain_path(version, path) Path
        +leaf_path(version, path) Path
        +machine(version) StateMachine
        +sweep() SweepReport
    }
    class StateMachine {
        +state: VersionState
        +load(context) StateMachine
        +dispatch(event) None
        -_queue: deque[Event]
        -_transition(next) None
    }
    class VersionState {
        <<abstract>>
        +name: str
        +context: VersionContext
        +enter() None
        +exit() None
        +handle_begin(event) type | None
        +handle_finish(event) type | None
        +handle_fail(event) type | None
        +handle_supersede(event) type | None
        +handle_expire(event) type | None
        +handle_delete(event) type | None
        +handle_deleted(event) type | None
        +handle_lease(event) type | None
    }
    class Absent
    class Building
    class Failed
    class Complete
    class Superseded
    class Deleting
    class VersionContext {
        +version: int
        +folder: Path
        +clock() float
        +post(event) None
        +save_state(name, why) None
        +delete_rows() None
        +make_folders() None
        +clean_for_resume() None
        +delete_download_and_spool() None
        +delete_folder() bool
        +try_take_lease_exclusive() bool
        +release_lease() None
        +supersede_older() None
        +log: Logger
    }
    class Database {
        -_conn: sqlite3.Connection
        -_lock: threading.Lock
        +typed methods per query
        +transaction() ContextManager
    }
    class VersionBuild {
        +version: int
        +download_dir: Path
        +spool_dir: Path
        +store: DbLeafStore
        +resumed: bool
        +record(event) None
        +finish() None
        +fail(why) None
        +close() None
    }
    class DbLeafStore {
        <<LeafStore>>
    }
    class FileLock {
        +acquire(shared, timeout) bool
        +release() None
    }
    class Lease {
        +version: int
        +close() None
    }
    CacheRoot ..> RemoteCache : one per remote file
    RemoteCache --> Database
    RemoteCache ..> StateMachine : one per version, made on demand
    StateMachine --> VersionState : current
    VersionState <|-- Absent
    VersionState <|-- Building
    VersionState <|-- Failed
    VersionState <|-- Complete
    VersionState <|-- Superseded
    VersionState <|-- Deleting
    VersionState --> VersionContext : given to its constructor
    VersionContext --> Database
    VersionContext --> FileLock : lease lock
    RemoteCache ..> VersionBuild : begin
    VersionBuild --> StateMachine
    VersionBuild --> DbLeafStore
    VersionBuild --> FileLock : writer lock
    RemoteCache ..> Lease : lease
    Lease --> FileLock : shared
```

### 3.1 Layout (R-CACHE-1)

```
<root>/
    <prefix>-<id>/                    # remote_folder_name(spec)
        .rfs-cache.sqlite3            # (+ -wal, -shm)
        .rfs-cache.lock               # the writer lock (R-LOCK-1)
        v<version>.lease              # leases on v<version> (R-LOCK-4)
        v<version>/
            download/chunk-*.data     # phase 01; deleted on Complete
            spool/                    # phase 03 spools, and the plaintext spool of R-TX-8d; deleted on Complete
            store/<entry path>.zst    # (and .zst.part while written)
            plain/<entry path>        # plain copies (phase 05 writes them)
```

- `clean_name(text)`: keeps `A-Z a-z 0-9 . _ -`, turns anything else into
  `_`, strips leading and trailing `.` and spaces, and cuts to 48 characters.
  If that changed the text, it adds `~` and the first 8 hex digits of the
  SHA-256 of the original, so `a/b` and `a_b` do not meet. A Windows device
  name (`CON`, `NUL`, `COM1`, ...), case ignored, gets a `_` in front. An
  empty name becomes `_`.
- `remote_folder_name(spec)`: `f"{clean_name(prefix)}-{clean_name(id)}"`, or
  `clean_name(id)` when `prefix` is empty.
- The lease files sit beside the version folders, not in them: a version
  folder can then be deleted while its lease file is locked, which Windows
  would refuse for a file inside it.

### 3.2 Database (`_db.py`, R-CACHE-2, R-LOCK-3)

```sql
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);   -- schema = 1
CREATE TABLE versions (
    version     INTEGER PRIMARY KEY,
    state       TEXT NOT NULL,          -- building | failed | complete | superseded | deleting (Absent: no row)
    why         TEXT,                   -- for failed
    created     REAL NOT NULL,
    completed   REAL,
    last_access REAL NOT NULL
);
CREATE TABLE entries (
    version      INTEGER NOT NULL,
    path         TEXT NOT NULL,          -- exact, as phase 03 gives it
    state        TEXT NOT NULL,          -- writing | complete | failed
    size         INTEGER,                -- plaintext bytes
    stored_size  INTEGER,                -- bytes of the .zst
    why          TEXT,                   -- for failed
    last_access  REAL NOT NULL,
    plain_access REAL,                   -- NULL: no plain copy
    PRIMARY KEY (version, path)
);
CREATE TABLE failed_parts (
    version INTEGER NOT NULL, name TEXT NOT NULL, why TEXT NOT NULL,
    PRIMARY KEY (version, name)
);
```

- Standard `sqlite3`, no ORM. `Database` has one small method per query
  (`version_row`, `save_state`, `complete_entries`, `upsert_entry`, ...), each
  returning dataclasses (`VersionInfo`, `EntryRow`, `PartRow`). All SQL lives
  in `_db.py`.
- Opened with `journal_mode=WAL`, `synchronous=NORMAL`, `busy_timeout` 10 s.
  One connection per `RemoteCache` in a process (`check_same_thread=False`),
  behind a `threading.Lock`; each call is short.
- A database that does not open, fails `PRAGMA quick_check`, or has another
  `schema`: it is damaged. Under the writer lock, it is deleted (with `-wal`
  and `-shm`) and made again empty; every `v<n>/` folder whose lease can be
  taken exclusive is deleted; the others become orphans for a later sweep. A
  warning is logged, naming no path.

### 3.3 `RemoteCache` (`_remote.py`)

- `serving() -> int | None`: the newest version in state `complete`.
- `state(version) -> VersionInfo | None`; `entries(version) -> list[EntryRow]`
  in path order; `failed_parts(version)`. Phase 05 sends them as events on an
  open of a complete version (INTENT §5.5).
- `leaf_path(version, path)`, `plain_path(version, path)`: the files; phase 05
  reads and writes them. `plain_path` makes the parent folders.
- `touch(version, path)`: `last_access` of the entry and of the version, to
  `clock()`. Skipped if this process wrote one for the same row less than
  `touch_interval` (60 s) ago. `touch_plain(version, path)` sets
  `plain_access` the same way.
- `machine(version) -> StateMachine`: loaded from the version's row (no row:
  `Absent`). Made fresh for each use; never kept across calls, so it never
  holds a stale state.
- `close()`: closes the database.

### 3.4 The state machine (`_machine.py`, `_states.py`, `_context.py`)

Events (`_events.py`, frozen dataclasses, each with a `name` used for its
handler):

| Event | Sent by | Field |
|---|---|---|
| `Begin` | `RemoteCache.begin` | — |
| `Finish` | `VersionBuild.finish` | — |
| `Fail` | `VersionBuild.fail` | `why: str` |
| `Supersede` | `Complete.enter`, to each older complete version | — |
| `Expire` | `sweep`, to a version not accessed for `version_days` | — |
| `Delete` | `Superseded.enter` (posted), `sweep` | — |
| `Deleted` | `Deleting.enter` (posted), once the folder and rows are gone | — |
| `Lease` | `RemoteCache.lease` | — |

`Finish` is named so, not `Complete`, so the event and the state never share a
name.

`VersionState` (abstract):

```python
class VersionState(ABC):
    name: ClassVar[str]                 # saved in versions.state; Absent has no row

    def __init__(self, context: VersionContext) -> None:
        self.context = context

    def enter(self) -> None: ...        # default: nothing
    def exit(self) -> None: ...         # default: nothing

    # one per event; the default refuses it
    def handle_begin(self, event: Begin) -> type[VersionState] | None:
        raise InvalidTransition(self.name, event.name)
    # ... handle_finish, handle_fail, handle_supersede, handle_expire,
    #     handle_delete, handle_deleted, handle_lease: the same
```

A handler returns the class of the next state, or None to stay. It decides
only; what is done on the way in or out is in `enter` and `exit`. A handler
that needs data from its event (`Fail.why`) keeps it on the context
(`context.why`) for the next state's `enter`.

The states:

| State | `enter` | `exit` | Handlers that accept |
|---|---|---|---|
| `Absent` | `context.delete_rows()`; unlink the lease file (ignore a failure) | — | `begin` → `Building`; `expire`, `delete` → None |
| `Building` | `save_state("building")`; `make_folders()`; `clean_for_resume()` (R-TX-6, R-TX-7: §3.6) | — | `begin` → `Building`; `finish` → `Complete`; `fail` → `Failed`; `expire` → `Deleting` if `try_take_lease_exclusive()`, else None |
| `Failed` | `save_state("failed", why)` | — | `begin` → `Building`; `expire` as `Building` |
| `Complete` | `save_state("complete", completed=clock())`; `delete_download_and_spool()` (R-DL-8); `supersede_older()` | — | `supersede` → `Superseded`; `expire` as `Building`; `lease` → None |
| `Superseded` | `save_state("superseded")`; `post(Delete())` | — | `delete`, `expire` → `Deleting` if `try_take_lease_exclusive()`, else None; `lease` → None |
| `Deleting` | `save_state("deleting")`; if `delete_folder()`: `post(Deleted())`, else log and stay | `release_lease()` | `deleted` → `Absent`; `delete`, `expire` → `Deleting` if the lease is held or can be taken, else None; `begin`: delete now, then `Building` (raises `OSError` if the folder will not go) |

`StateMachine`:

```python
class StateMachine:
    def __init__(self, context: VersionContext, state: type[VersionState]) -> None: ...

    @classmethod
    def load(cls, context) -> StateMachine:
        """The state the database has (no row: Absent). enter() is not run."""

    def dispatch(self, event: Event) -> None:
        """Run to completion: handle the event, then every event posted meanwhile, in order."""
        self._queue.append(event)
        if self._running: return              # posted from inside: runs after the current one
        self._running = True
        try:
            while self._queue:
                event = self._queue.popleft()
                handler = getattr(self.state, f"handle_{event.name}")
                next_state = handler(event)
                if next_state is not None:
                    self._transition(next_state)
        finally:
            self._running = False
            self._queue.clear()               # an error drops what was posted after it

    def _transition(self, next_state: type[VersionState]) -> None:
        self.state.exit()
        self.state = next_state(self.context)
        self.state.enter()                    # saves the state first thing
```

- A self-transition (`Building` → `Building`, `Deleting` → `Deleting`) runs
  `exit` and `enter` again. That is how resume and a retried delete happen.
- Each `enter` saves its state first. A crash part-way through an `enter`
  leaves the new state saved with its work half done; since every `enter` can
  run twice, the next event that re-enters it finishes the work (`Begin` for
  `Building`, `Delete` or `Expire` for `Deleting`). `Complete` cannot be
  re-entered: a crash between its save and its deletes leaves the chunks, the
  spool or a superseded version behind, and `sweep` deletes them (orphan
  `download/` and `spool/` of a complete version; `Delete` to superseded).
- The machine is not thread-safe: it is used under the writer lock (builds,
  sweeps) or for one `Lease` dispatch, never shared between threads.

`VersionContext` (`_context.py`) is everything a state may do, for one
version, and nothing more:

| Method | Does |
|---|---|
| `version`, `folder`, `clock()`, `log`, `why` | the version, its folder (for messages: never logged as a path), the clock, the logger, the reason carried from `Fail` |
| `post(event)` | queue an event on the machine, run after the current one |
| `save_state(name, why=None, completed=None)` | the version's row: insert if none (`created = last_access = clock()`), else update |
| `delete_rows()` | the version's rows in `versions`, `entries`, `failed_parts` |
| `make_folders()` | `download/`, `spool/`, `store/`, `plain/` |
| `clean_for_resume()` | §3.6 |
| `delete_download_and_spool()` | both folders, if there |
| `delete_folder() -> bool` | `v<version>/`; False (and logged) if a file will not go |
| `try_take_lease_exclusive() -> bool` | the lease lock exclusive, without waiting; held until `release_lease()`; True at once if already held |
| `release_lease()` | if held |
| `supersede_older()` | for each older `complete` version: `remote.machine(v).dispatch(Supersede())` |

### 3.5 `begin`, `VersionBuild`, leases (`_build.py`, `_lease.py`, R-LOCK-1, R-LOCK-2, R-LOCK-4)

`RemoteCache.begin(version) -> VersionBuild`:

1. Take the writer lock on `.rfs-cache.lock`, exclusive, waiting up to
   `lock_timeout`; else `Busy("<folder name> is being built by another
   process")`. The wait polls every 0.25 s with a non-blocking try. The lock
   is held for the life of the `VersionBuild`.
2. Check the database (§3.2), under the lock.
3. `machine = machine(version)`; `resumed = machine.state is not Absent`;
   `machine.dispatch(Begin())`. `InvalidTransition` (the version is complete
   or superseded) goes up: phase 05 never asks it.
4. Return `VersionBuild(machine, lock, resumed)`.

`VersionBuild`:

- `download_dir`, `spool_dir`, `store` (a `DbLeafStore`), `resumed`.
- `record(event)`: `EntryFailed` → entry row `failed` with `why`;
  `PartFailed` → a `failed_parts` row. `EntryAdded`, `EntryCompleted`: nothing
  (the store has done it). Safe from any thread (it writes the database only,
  never the machine).
- `finish()`: `machine.dispatch(Finish())`. `fail(why)`:
  `machine.dispatch(Fail(why))`. Both from the thread that called `begin`.
- `close()`: releases the writer lock. Closed without `finish` or `fail`, the
  version stays `building`, and the next `Begin` resumes it. A context manager.

`RemoteCache.lease(version) -> Lease`: open `v<version>.lease`, take it
shared (it waits only while a `Deleting` holds it exclusive, which is short),
then `machine(version).dispatch(Lease())`. `InvalidTransition`: release, and
raise `LookupError(version)` (phase 05 asks `serving()` again). No writer lock
is needed: `Lease` changes no state. A lease is held until `close()`; a crash
lets it go.

`FileLock(path)` (`_oslock.py`): `acquire(shared, timeout) -> bool`,
`release()`. POSIX: `fcntl.flock` (`LOCK_SH` / `LOCK_EX`, `LOCK_NB`) on its own
open file; Windows: `LockFileEx` / `UnlockFileEx` through `ctypes` on byte 0,
`LOCKFILE_FAIL_IMMEDIATELY`, shared or exclusive. Each `FileLock` opens its own
file, so two locks in one process conflict as two processes would. Phase 05
keeps two builds of one remote file in one process from meeting here (R-OPEN-1).

### 3.6 `DbLeafStore` and resume (`_build.py`, `_context.py`, R-TX-6, R-TX-7)

`DbLeafStore`, the phase 03 `LeafStore`:

- `is_complete(path)`: in the set of `complete` paths, loaded when the build
  starts and kept up to date by `commit` and `discard` (no query per entry).
- `open_leaf(path)`: entry row `writing` (insert or replace, `last_access =
  clock()`); opens `store/<path>.zst.part`, making the folders.
- `commit(path, size)`: `os.replace` `.part` to `.zst`, then the row:
  `complete`, `size`, `stored_size` (from the file), `why = NULL`. The rename
  comes first: a crash between them leaves a `.zst` with no row, which resume
  deletes.
- `discard(path)`: deletes `.part` and `.zst`, then the row, unless it is
  `failed` (its reason stays).

`VersionContext.clean_for_resume()`, run by every `Building.enter` (on a fresh
version it finds nothing to do):

- delete `spool/` contents and every `*.zst.part` under `store/`;
- delete entry rows that are `writing` or `failed`, and the version's
  `failed_parts`: the transcode runs again and says them again;
- for each `complete` row, the `.zst` must exist with `stored_size` bytes. If
  any does not (R-TX-7): delete `store/` and every entry row, log a warning,
  and go on as a fresh transcode (the chunks are kept);
- delete every `.zst` under `store/` that has no `complete` row.

### 3.7 Retention (`_retention.py`, R-RET-1 to R-RET-4)

`RemoteCache.sweep(now=clock())`, run under the writer lock taken without
waiting (busy: skip this remote file, `skipped_busy += 1`):

1. Versions, through their machines:
   - `superseded` or `deleting`: `Delete()`;
   - `last_access < now - version_days`: `Expire()` (each state decides:
     `Absent` ignores it; the others go to `Deleting` if no lease holds them).
   A version deleted counts in `versions_deleted` (its state is `Absent`
   after the dispatch).
2. Leftovers of a `Complete` whose `enter` was cut short: its `download/` and
   `spool/` deleted.
3. Plain copies: for each entry with `plain_access < now - plain_days`, of a
   version whose lease can be taken exclusive: delete `plain/<path>`, set
   `plain_access = NULL`; the lease is released after the version's copies.
4. Orphans: a `v<n>/` folder or a `v<n>.lease` with no row, whose lease can be
   taken exclusive: deleted.

`CacheRoot.sweep()`: each folder under `root` that has a `.rfs-cache.sqlite3`,
in turn. Phase 05 calls it on open (at most once an hour in a process) and
when asked (R-RET-4). The folder of a remote file and its database stay when
it has no version left: deleting them could race another process opening it.

### 3.8 Errors

```python
class Busy(RemoteFileSystemError):              # the writer lock was not had within lock_timeout
class InvalidTransition(RemoteFileSystemError): # an event the current state does not accept
    def __init__(self, state: str, event: str): ...  # "Complete does not accept Begin"
```

`InvalidTransition` and `LookupError` from `lease` are programming errors of
phase 05, not part of the public API.

## 4. Pseudo code

```python
# RemoteCache.begin
def begin(version):
    lock = FileLock(folder / ".rfs-cache.lock")
    if not lock.acquire(shared=False, timeout=settings.lock_timeout):
        raise Busy(f"{folder.name} is being built by another process")
    try:
        ensure_database_sound()                       # rebuild if damaged (§3.2)
        machine = self.machine(version)
        resumed = not isinstance(machine.state, Absent)
        machine.dispatch(Begin())                     # Building.enter: folders, resume
        return VersionBuild(self, machine, lock, resumed)
    except BaseException:
        lock.release(); raise

# A few states
class Building(VersionState):
    name = "building"
    def enter(self):
        self.context.save_state("building")
        self.context.make_folders()
        self.context.clean_for_resume()
    def handle_begin(self, event):  return Building
    def handle_finish(self, event): return Complete
    def handle_fail(self, event):
        self.context.why = event.why
        return Failed
    def handle_expire(self, event):
        return Deleting if self.context.try_take_lease_exclusive() else None

class Complete(VersionState):
    name = "complete"
    def enter(self):
        self.context.save_state("complete", completed=self.context.clock())
        self.context.delete_download_and_spool()
        self.context.supersede_older()
    def handle_supersede(self, event): return Superseded
    def handle_expire(self, event):
        return Deleting if self.context.try_take_lease_exclusive() else None
    def handle_lease(self, event): return None

class Superseded(VersionState):
    name = "superseded"
    def enter(self):
        self.context.save_state("superseded")
        self.context.post(Delete())
    def handle_delete(self, event):
        return Deleting if self.context.try_take_lease_exclusive() else None
    handle_expire = handle_delete
    def handle_lease(self, event): return None

class Deleting(VersionState):
    name = "deleting"
    def enter(self):
        self.context.save_state("deleting")
        if self.context.delete_folder():
            self.context.post(Deleted())
    def exit(self):
        self.context.release_lease()
    def handle_deleted(self, event): return Absent
    def handle_delete(self, event):
        return Deleting if self.context.try_take_lease_exclusive() else None
    handle_expire = handle_delete
    def handle_begin(self, event):
        if not self.context.try_take_lease_exclusive() or not self.context.delete_folder():
            raise OSError("the old folder of this version cannot be deleted yet")
        self.context.delete_rows()
        return Building

class Absent(VersionState):
    name = "absent"
    def enter(self):
        self.context.delete_rows()
        unlink the lease file, ignoring a failure
    def handle_begin(self, event): return Building
    def handle_expire(self, event): return None
    handle_delete = handle_expire

# RemoteCache.sweep
def sweep(now):
    lock = FileLock(folder / ".rfs-cache.lock")
    if not lock.acquire(shared=False, timeout=0): return SweepReport(skipped_busy=1)
    try:
        for info in db.versions():
            machine = self.machine(info.version)
            if info.state in ("superseded", "deleting"):
                machine.dispatch(Delete())
            elif info.last_access < now - settings.version_days * DAY:
                machine.dispatch(Expire())
            if isinstance(machine.state, Absent): report.versions_deleted += 1
            elif info.state == "complete": delete leftover download/ and spool/
        delete old plain copies (§3.7, 3)
        delete orphans (§3.7, 4)
    finally:
        lock.release()
```

## 5. Files to change

| File | Change |
|---|---|
| `src/remotefilesystem/errors.py` | `Busy`, `InvalidTransition` |
| `src/remotefilesystem/cache/__init__.py` (new) | exports `CacheRoot`, `CacheSettings`, `RemoteCache`, `VersionBuild`, `DbLeafStore`, `Lease`, `SweepReport`, `VersionInfo`, `EntryRow`, `PartRow`, `clean_name`, `remote_folder_name` |
| `cache/_names.py` (new) | `clean_name`, `remote_folder_name` (§3.1) |
| `cache/_oslock.py` (new) | `FileLock`: POSIX `fcntl.flock`, Windows `LockFileEx` via `ctypes` |
| `cache/_db.py` (new) | `Database`: schema, pragmas, damage check, one typed method per query, row dataclasses |
| `cache/_settings.py` (new) | `CacheSettings(plain_days=3, version_days=3, lock_timeout=1800, touch_interval=60, clock=time.time)` |
| `cache/_events.py` (new) | `Event` and `Begin`, `Finish`, `Fail`, `Supersede`, `Expire`, `Delete`, `Deleted`, `Lease` |
| `cache/_states.py` (new) | `VersionState` and the six states (§3.4) |
| `cache/_machine.py` (new) | `StateMachine` |
| `cache/_context.py` (new) | `VersionContext` (§3.4, §3.6) |
| `cache/_remote.py` (new) | `CacheRoot`, `RemoteCache` (§3.3), `begin`, `lease`, `machine` |
| `cache/_build.py` (new) | `VersionBuild`, `DbLeafStore` |
| `cache/_lease.py` (new) | `Lease` |
| `cache/_retention.py` (new) | `sweep`, `SweepReport` |
| `src/remotefilesystem/__init__.py` | exports `Busy`, `CacheSettings` |
| `tests/cache_fakes.py` (new) | `FakeClock` (settable, `advance(days)`); `FakeVersionContext`: records every call in order, `lease_free` and `folder_deletes` settable, `post` into a list; `hold_lock_in_subprocess(path, shared)` (spawn), and one that dies holding it |
| `tests/test_names.py`, `test_oslock.py`, `test_db.py`, `test_states.py`, `test_machine.py`, `test_build.py`, `test_leases.py`, `test_retention.py`, `test_cache_over_transcode.py` (new) | §6 |

## 6. Verification

| Test | With | Checks |
|---|---|---|
| `test_names` | — | kept as is: `abc-1.2_x`; cleaned with a hash: `a/b`, `a b`, `é`, `..`, `x.`; `a/b` and `a_b` differ; 200 characters cut to 48 + `~` + 8; `CON`, `nul`, `com1` get `_`; empty gives `_`; `remote_folder_name` with and without prefix |
| `test_oslock` | subprocesses | exclusive blocks exclusive and shared, in another process and in this one; shared with shared; `timeout=0` returns False at once; a timeout of 0.5 s returns False after about 0.5 s; a process that dies holding the lock lets it go; `release` twice is harmless |
| `test_db` | temp folder | schema made; WAL on; a second connection reads while the first writes; a garbage file, a wrong `schema`, a truncated file: each damaged and rebuilt empty; under the rebuild, a version folder held by a lease (subprocess) stays and becomes an orphan |
| `test_states` | `FakeVersionContext` | every cell of the table of §2: each state with each event, the next state or None or `InvalidTransition` (the 48 cells, parametrised); "if free" with `lease_free` True and False; each state's `enter` and `exit` make the calls of §3.4 in order; `Fail.why` reaches `Failed.enter`; `Deleting.enter` with a folder that will not go posts nothing |
| `test_machine` | `FakeVersionContext`, small test states | `exit` of the old state before `enter` of the new; a self-transition runs both; a handler returning None runs neither; events posted from `enter` run after it, in order, before `dispatch` returns; an `InvalidTransition` stops the run and drops what was posted after; `load` makes the saved state without running `enter`; `Superseded` → `Deleting` → `Absent` from one `Delete` |
| `test_build` | real `VersionContext`, `FakeClock` | `begin` of a new version: folders and a `building` row; a second `begin` from another process waits, then `Busy` after `lock_timeout` (short in the test); after `close`, it gets in. `DbLeafStore`: `open_leaf`, `commit`: a `complete` row with both sizes; `discard` removes the files and the row, keeps a `failed` reason; `is_complete` follows. Resume: `.zst.part` files, spools, `writing` and `failed` rows gone; complete leaves kept; a `.zst` with no row deleted; a `.zst` of the wrong size or missing (R-TX-7): `store/` emptied, every entry row gone, chunks kept. `record`: rows for `EntryFailed`, `PartFailed`. `finish()`: older complete version superseded and deleted, `download/` and `spool/` gone; a superseded version under a lease stays `superseded`. `fail(why)`, then `begin`: `building`, `resumed`. `begin` on a complete version: `InvalidTransition` |
| `test_leases` | subprocesses | a lease on a complete version; on a `building` one: `LookupError`; `Delete` to a superseded version under a lease from another process: stays; after the lease closes and a sweep: `Absent`, folder, rows and lease file gone; a lease asked while `deleting`: `LookupError` |
| `test_retention` | `FakeClock`, subprocesses | 3 days and 1 s after the last access, a version is deleted; 2 days, kept; `touch` within `touch_interval` writes nothing, after it moves `last_access`; a plain copy older than 3 days deleted, `plain_access` cleared, the leaf kept; a leased version and its plain copies kept; a version stuck `deleting` finished; a complete version with leftover `download/` cleaned; orphans deleted; a remote file whose writer lock another process holds is skipped (`skipped_busy`); `CacheRoot.sweep` visits every remote folder |
| `test_cache_over_transcode` | mock server, `DownloadSession`, `open_plaintext`, `Transcoder` | `bugreport-7z-split` built through a `VersionBuild`: every leaf `complete` with the manifest's size and a matching `.zst`, chunks gone after `finish()`. Resume: cancel the transcoder half way, `close()` without `finish`; a new `begin` resumes: complete leaves not written again (file times unchanged), the others are, nothing downloaded again (`/_stats`). R-TX-7: truncate one `.zst` before the resume: every leaf written again, still no download. A newer version built beside a leased old one: the old one serves until the new one finishes, then is deleted when the lease closes and a sweep runs. `bugreport-7z-split-enc` with a tampered part: `failed_parts` and the failed entries recorded |

Run `uv run pytest` three times, also with
`-W error::pytest.PytestUnraisableExceptionWarning -W error::RuntimeWarning`,
and `uv run mypy --python-executable .venv/bin/python src tests`.

The Windows half of `FileLock` is written now and tested in phase 06, on
Windows. No browser is needed.

## 7. Left for later phases

- Opening a remote file (the table of INTENT §5.5), joining a build already
  running in this process (R-OPEN-1), sending the recorded entries as events,
  reading, plain copies, calling `sweep` on open: phase 05.
- A spec older than the newest complete version (INTENT §8.1): phase 05
  decides, with `serving()` and `state()` from here.
- Entries keep plain row states (`writing`, `complete`, `failed`): their only
  moves are made by `DbLeafStore` and `record`, with nothing to do on the way
  in or out. If phase 05 adds plain-copy states, they become a machine too.
- A size quota (R-RET-2 says none in the first version).
- Windows: the `LockFileEx` half of `FileLock`, entry paths the Windows file
  system refuses, deleting files another process holds open: phase 06.
- Checking a `.zst` beyond its size (its frame checksum is checked when it is
  read, in phase 05).

## 8. As built

Where the code differs from the sections above, and why.

| # | Difference | Why |
|---|---|---|
| 1 | `VersionContext` is a concrete class; `FakeVersionContext` subclasses it and overrides every method | mypy then takes the fake as a context |
| 2 | `VersionContext` also has `saved_state()` (for `StateMachine.load`), `attach(dispatch)` (wires `post` to the machine) and `delete_lease_file()` (for `Absent.enter`) | The machine needs them; the fake records them too |
| 3 | `InvalidTransition` names the class: "Complete does not accept Begin" | `VersionState.name` is the lower-case database value |
| 4 | An R-TX-7 mismatch also empties `plain/` | Its copies would have no rows left, so retention could never delete them |
| 5 | `Database.transaction()` may nest | `save_state` and `touch_entry` run inside other transactions |
| 6 | `RemoteCache.dispatch(version, event)`: a fresh machine, the event, then the lease lock always released; used by retention and `supersede_older`. Also `version_folder`, `lease_path`, `writer_released`; `plain_path(make_parents=True)` | A `Deleting` whose folder will not go would otherwise keep a file open |
| 7 | `begin` closes and reopens the database after taking the writer lock | Damage is checked, and a rebuild done, under the lock |
| 8 | `lease()` waits up to `lock_timeout` for the shared lock, then `Busy` | The design did not say |
| 9 | "database is locked" is not damage: it is raised again. Any other `sqlite3.Error` on open is | A busy database is not a broken one |
| 10 | The orphan sweep also deletes a lone `v<n>.lease` when `v<n>/` is gone | Leftover of a delete cut short |
| 11 | The resume and R-TX-7 integration tests use `bugreport-zip-spanned`; the tampered test `bugreport-zip-split-enc` with part 2 tampered; downloads are counted with `mock_server.stats` | A 7z gives its leaves in one burst, so a cancel half way is not reliable |
| 12 | Phase 03 fix: a leaf already complete in the store is claimed in the `PathRegistry` before it is skipped (`Level.wants`, `Transcoder._outer_leaf`) | On a resume, `log.txt` after a stored `Log.txt` would otherwise overwrite `Log.txt.zst` on a case-insensitive disk |

Known limits:

- A process that has the database open keeps reading the old file if another
  process rebuilds a damaged one; it sees the new one when it opens it again.
  A reader that finds the database damaged while another process builds gets
  `Busy`.
- Orphan cleanup may unlink a lease file another process has just opened; that
  lease then fails with `LookupError`, which phase 05 handles as "ask
  `serving()` again".
- A spawned test process costs about 0.3 s to import the package; the lock
  tests are kept few for that.

