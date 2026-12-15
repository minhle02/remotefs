# Phase 03: transcoder — design

**Status:** built: 489 tests (233 new), mypy clean; see §8 for where the build differs. Phase 03 of [INTENT.md §9](../INTENT.md#9-order-of-work).
Requirements: R-FILTER-1, R-ID-2, R-TX-2, R-TX-2a, R-TX-2b, R-TX-2c, R-TX-3,
R-TX-4, R-TX-5 (the provider per entry), R-TX-8a to R-TX-8c and R-TX-8e (the
transcoder's side). Leaves events of R-EVT-1 for leaves.

## 1. Summary

Turn the plaintext of one remote file into one `.zst` per leaf, at any depth.
The transcoder reads the outer archive with the phase 02 readers, looks at the
first bytes of every entry to tell a leaf from an inner archive, writes each
leaf it should keep through zstd into a store, and opens every inner archive
again, down to a depth limit. It finds inner part sets by name, joins them, and
fails only what it must.

Phase 04 gives the real store (SQLite, version folders, resume). This phase
writes through a small `LeafStore` interface, with a folder-only store for tests
and for phase 04 to wrap. Phase 05 turns the transcoder's events into the public
ones and runs it next to the download.

| | As-is | To-be |
|---|---|---|
| Recursion | One level, through `ArchiveReader.extract` | `Transcoder.run(plaintext)`: every level, to `max_depth` (8) |
| Leaf or archive | The caller must know | `SniffSink`: keeps the first 64 KiB of each entry, then `detect` decides: leaf, inner archive, or part of a set |
| Inner archives | Not read | Every inner archive (zip, 7z, tar.gz, tar.xz, part set) is spooled to a temp file, then read by a job on a pool of 4 threads; the spool is deleted after |
| Inner part sets | `group_part_sets` on names | Parts are spooled as they come, in any order; when their parent archive ends, they are grouped by folder, joined as one file and read. A missing part fails the set alone |
| Filter | `include` / `exclude` in the spec, unused | `PathFilter`: a leaf is stored if it matches; an archive is entered if any pattern could match below it; entries that can be neither are skipped without being read |
| Leaves | None | `ZstdLeafSink`: streamed through zstd level 9 into `store/<entry path>.zst.part`, then committed |
| Not an archive after all | Not handled | Stored as a leaf, with a warning (R-TX-2c): wrong magic, cannot be opened, or past the depth limit |
| Unsafe names | Not checked | `safe_path`: no absolute path, no `..`, no empty segment, no NUL, no drive; a duplicate (case ignored) is skipped. One bad name fails that entry |
| Encrypted entries | `DecryptingSink` exists | Every entry that `plain_name` renames is decrypted first, then sniffed under its plain name; a part of a set is grouped by it |
| Encrypted remote file, random access | `Plaintext.verify()` exists | Run next to the readers; leaves are written as they come and committed only once it passes |
| A part of the remote file not authentic | Phase 02 stops at the first; the version fails | The part is a hole: `UnreadablePiece`, whose reads raise `DecryptError`. Only what needs it fails; the rest is stored; `PartFailed` for the part (R-TX-8c). Stream path: known before the readers start. Random access: the held leaves are discarded and the run goes once more, from the chunks on disk, with the holes |
| Passwords | A provider with no arguments, per archive | `password(spec, entry_path)`, bound to each archive's path (`""` for the remote file) |
| Events | None | `EntryAdded`, `EntryCompleted`, `EntryFailed` to a callback |
| Dependencies | — | `zstandard` at run time |

### 1.1 Philosophy

- The content decides what an entry is; the name only gathers parts.
- Every inner archive is spooled: one thread per reader, nothing streamed between threads.
- One archive per job; the pool runs jobs, never parts of one.
- Nothing completes before its bytes are trusted.
- A part that is not authentic is a hole: what needs it fails, the rest is kept.
- A failure is as small as the format allows: one entry, one set, one inner archive.
- A leaf is either committed or gone: no half `.zst` under its final name.
- The transcoder knows no database: it writes through `LeafStore`.
- Every sink ends with exactly one of `close` or `abort` (as phase 02).
- Memory is bounded: blocks, never whole entries.
- No local path, no password, no key in a message or event.
- Fakes in unit tests; the fixtures and the mock server in integration tests.

## 2. High-level design

```mermaid
sequenceDiagram
    participant C as Caller (phase 05, tests)
    participant T as Transcoder
    participant P as Job pool (4 threads)
    participant R as ArchiveReader (phase 02)
    participant L as Level (visitor of one archive)
    participant S as SniffSink
    participant Z as ZstdLeafSink / LeafStore
    participant SP as SpoolSink

    C->>T: run(plaintext)
    opt plaintext.random_access
        T->>P: verify()
    end
    T->>P: job(outer file, depth 0)
    P->>R: open_archive(file, detect(head)), extract(level)
    loop each entry
        R->>L: wants(entry)?  (filter, resume, part name)
        R->>L: open(entry)
        L-->>R: SniffSink (behind a DecryptingSink if encrypted)
        R->>S: write ... (first 64 KiB kept)
        alt leaf to keep
            S->>Z: EntryAdded, write ..., close: commit, EntryCompleted
        else inner archive
            S->>SP: write ..., close
            SP->>P: job(spool, depth + 1)
        else part of a set
            S->>SP: write ..., close: held by L
        else neither
            S->>S: read past
        end
    end
    R-->>L: extract ends
    L->>L: group held parts by folder
    L->>P: job(joined set) or EntryFailed(set, "part 3 ... is missing")
    P-->>T: all jobs done
    T-->>C: returns, or raises for the remote file
```

Where an entry's bytes go, decided by its first bytes:

```mermaid
flowchart TD
    E[entry from a reader] --> W{wants? filter, resume, part name}
    W -- no --> X[skipped by the reader]
    W -- yes --> ENC{plain_name renames it?}
    ENC -- yes --> DS[DecryptingSink] --> SN
    ENC -- no --> SN[SniffSink: first 64 KiB]
    SN --> PC{name of a part? .001, .z01, .zip with .zNN beside it}
    PC -- yes --> HOLD[spool, held until the parent archive ends]
    PC -- no --> D{detect}
    D -- archive, may_enter, depth < max --> SPOOL[spool, then a job]
    D -- archive past max depth --> LEAF
    D -- archive, nothing below can match --> NULL[read past]
    D -- not an archive --> F{filter stores it?}
    F -- yes --> LEAF[ZstdLeafSink]
    F -- no --> NULL
    SPOOL -- cannot be opened --> LEAF2[the spool stored as a leaf, warning]
    HOLD --> G[group by folder at the end] --> J{set whole?}
    J -- yes --> JS[joined parts: detect, then a job, or each part a leaf if not an archive]
    J -- no --> FAIL[EntryFailed for the set]
```

## 3. Low-level design

```mermaid
classDiagram
    class Transcoder {
        +spec: RemoteFileSpec
        +run(plaintext: Plaintext, reopen) None
        +cancel() None
        -_ledger: EventLedger
        -_jobs: JobPool
        -_gate: Gate
        -_paths: PathRegistry
    }
    class TranscodeSettings {
        +level: int = 9
        +max_depth: int = 8
        +workers: int = 4
    }
    class PathFilter {
        +stores(path) bool
        +may_enter(path) bool
    }
    class LeafStore {
        <<Protocol>>
        +is_complete(path) bool
        +open_leaf(path) BinaryIO
        +commit(path, size) None
        +discard(path) None
    }
    class FolderStore {
        +root: Path
    }
    class Level {
        <<Visitor>>
        +path: str
        +depth: int
        +wants(entry) bool
        +open(entry) Sink
        +failed(entry, error) None
        +finish() None
        -_held: dict[str, list[Held]]
    }
    class SniffSink {
        <<Sink>>
        -_head: bytearray
        -_inner: Sink | None
    }
    class ZstdLeafSink {
        <<Sink>>
    }
    class SpoolSink {
        <<Sink>>
        +on_close(path, spool, size)
    }
    class NullSink {
        <<Sink>>
    }
    class JobPool {
        +submit(fn) None
        +wait() None
        +fail(error) None
        +cancelled: bool
    }
    class Gate {
        +held: bool
        +complete(path, size) None
        +open() None
        +discard_all() None
    }
    class EventLedger {
        +send(event) None
        +close_open_entries(why) None
    }
    class PathRegistry {
        +claim(path) bool
    }
    class TranscodeEvent {
        <<union>>
        EntryAdded(path, size)
        EntryCompleted(path)
        EntryFailed(path, why)
        PartFailed(name, why)
    }
    Transcoder --> TranscodeSettings
    Transcoder --> PathFilter
    Transcoder --> LeafStore
    Transcoder --> JobPool
    Transcoder --> Gate
    Transcoder --> PathRegistry
    Transcoder --> EventLedger
    Transcoder ..> Level : one per archive
    FolderStore ..|> LeafStore
    Level ..> SniffSink : open
    SniffSink --> ZstdLeafSink
    SniffSink --> SpoolSink
    SniffSink --> NullSink
    ZstdLeafSink --> LeafStore
    ZstdLeafSink --> Gate
    Level ..> TranscodeEvent
```

### 3.1 `Transcoder` (`_transcoder.py`)

```python
@dataclass(frozen=True)
class TranscodeSettings:
    level: int = 9          # zstd (R-TX-3)
    max_depth: int = 8      # R-TX-2; the remote file is depth 0
    workers: int = 4        # R-NF-2

PasswordProvider = Callable[[RemoteFileSpec, str], str | None]   # R-TX-5
EventSink = Callable[[TranscodeEvent], None]

class Transcoder:
    def __init__(self, spec: RemoteFileSpec, store: LeafStore, spool_dir: Path, *,
                 decryptor: FileDecryptor | None = None,
                 password: PasswordProvider | None = None,
                 settings: TranscodeSettings = TranscodeSettings(),
                 on_event: EventSink = lambda event: None) -> None: ...
    def run(self, plaintext: Plaintext,
            reopen: Callable[[list[int]], Plaintext] | None = None) -> None: ...
    # reopen(holes): the plaintext again, with those part indexes as holes
    # (phase 05 passes open_plaintext(..., unreadable=holes)); needed only
    # with random access
    def cancel(self) -> None: ...
```

- `run` blocks until every job has ended. It returns when the remote file is
  done, even if some entries failed (they were sent as `EntryFailed`). It
  raises for the remote file as a whole:
  - `ArchiveError` (or `NotAnArchive`, `WrongPassword`, `MissingPart`) from the
    outer archive. An outer archive that ends with an error mid-way keeps the
    leaves already committed.
  - `DecryptError` (or another `ArchiveError`) after a hole, when nothing
    could be stored: the outer archive's index is in the hole (§3.8).
  - `Cancelled` after `cancel()`.
  - Anything else a job raised (an `OSError` from the disk, a bug): the first
    one, after the other jobs have stopped.
- The outer entry: `detect(head of plaintext.file)`. An archive is read with
  `part_sizes=plaintext.part_sizes` (a spanned zip needs them) and the password
  bound to `""`. Not an archive (R-ID-2):
  - one part: one leaf, named by the part's plain name (`plain_name(part.name)`
    or `part.name`), if the filter stores it.
  - several parts: `NotAnArchive` for the remote file.
- Holes (R-TX-8c, §3.8):
  - `plaintext.failed` (the stream path: parts that failed while decrypting
    into the spool): `PartFailed` for each, then the run goes on as usual.
    The readers meet the holes as `DecryptError` and fail what needs them.
  - `plaintext.random_access`: `plaintext.verify()` runs as a job of its own,
    started before the outer job so it never waits behind archive jobs. Until
    it returns, the gate holds every leaf (§3.6). It checks every encrypted
    part and returns the indexes that failed. None: the gate opens. Some: the
    first pass is cancelled and waited for, the gate discards what it held,
    `PartFailed` for each, and the run goes once more over `reopen(failed)`,
    with the gate open (every other part has passed). One more pass at most.
- `on_event` is called from the job threads, never with a lock of the
  transcoder held. Phase 05 queues it. Per path, `EntryAdded` comes before
  `EntryCompleted` or `EntryFailed`, because they come from the same thread.
- The spool folder is the transcoder's: it makes `spool-<n>` files in it,
  numbered, never named after entries. Every spool is deleted when its job
  ends, or when its sink is aborted. `run` deletes what is left on exit.

### 3.2 `Level`: the visitor of one archive (`_level.py`)

A `Level` is made for each archive read: the remote file, an inner archive, or
a joined part set. `path` is that archive's entry path (`""` at the top),
`depth` its depth.

- `entry_path(entry)`: `safe_path(entry.path)` (§3.5), with the base name
  replaced by its plain name if `plain_name` renames it, then joined to
  `self.path` with `/`. An unsafe name: `failed(entry, UnsafePath(...))` and
  the entry is skipped.
- `wants(entry)`:
  1. Unsafe name: send `EntryFailed`, return False.
  2. The store has the leaf complete (`store.is_complete(path)`: a resume,
     R-TX-6): False.
  3. Its name is a part name (§3.4): True.
  4. `filter.stores(path) or filter.may_enter(path)`: True; else False. The
     default filter (`**`) wants everything; `include=("android/**",)` skips
     `qnx/qnx01.tar.gz` without reading it (a solid 7z still decompresses it,
     to nowhere).
- `open(entry)`: a `SniffSink(level, path, entry)`, behind a
  `DecryptingSink(sniff, decryptor.decryption(spec, encrypted path), path)`
  if `plain_name` renames the entry (R-TX-8a). With a `DecryptingSink`, the
  sniff sink sees plaintext only, and is closed only if `finish` passed
  (R-TX-8b): a leaf below an encrypted entry is committed only then.
- `failed(entry, error)`: `EntryFailed(path, error.why)`, once per path.
- `finish()`, called by the job when `extract` has returned (or raised): deals
  with the held parts (§3.4). If `extract` raised, held parts are still
  grouped: the parts that came before the error may make whole sets.

### 3.3 Sinks (`_sinks.py`)

| Sink | Writes to | `close` | `abort` |
|---|---|---|---|
| `SniffSink` | its own head buffer, until 64 KiB (`HEAD_SIZE`) or `close`; then decides (§4) and passes the head and the rest to the inner sink | decides if not yet, then closes the inner sink | aborts the inner sink, if any |
| `ZstdLeafSink` | `store.open_leaf(path)`, through a `zstandard` stream writer at `level` | ends the frame, closes the file, then `gate.complete(path, size)` | closes and `store.discard(path)`; `EntryFailed` |
| `SpoolSink` | `spool_dir/spool-<n>` | closes the file, then calls `on_close(path, spool, size)`: a job for an inner archive, or held by the level for a part | closes and deletes the spool |
| `NullSink` | nothing | — | — |

- `ZstdLeafSink` sends `EntryAdded(path, entry.size)` when made. `entry.size`
  is None for an entry that is decrypted (its plaintext size is not known).
- The `size` given to `commit` is the leaf's plaintext size, counted.
- Every sink checks `jobs.cancelled` in `write`, and raises `Cancelled`, which
  is not an `ArchiveError`: the reader aborts the sink and the job ends.
- A `ZstdLeafSink` that cannot open its file:
  - `OSError` with `ENOSPC`: `NotEnoughSpace`, which ends the run.
  - any other `OSError` (a name the disk refuses): `ArchiveError("cannot
    store <path>")`, which fails that entry. The message names the entry path,
    never the disk path.

### 3.4 Part sets inside an archive (R-TX-2a, R-TX-2b)

A part name, checked on the plain base name with the patterns of
`_partsets.py`:

| Name | A part? |
|---|---|
| `x.001`, `x.7z.002` (`\d{3,}`) | Yes |
| `x.z01` | Yes |
| `x.zip` | Yes if the level's index (`list()`) has an `x.z01` beside it; for a reader with no index (tar), every `.zip` is held, since its `.z01` may come later |
| anything else | No |

A part is spooled and held by its level, keyed by folder. In `Level.finish()`,
for each folder, `group_part_sets(held names)`:

- A whole set: the spools are joined into one seekable file
  (`PlainPartsFile` over one `PlainPiece` per spool, in set order), `detect`
  is run on it, and it becomes a job at `depth + 1`, with `part_sizes` for a
  spanned zip. Its entry path is the set's name: `logs/x.7z`, `logs/x.zip`.
  The job deletes the spools when it ends.
- A set with `missing` parts: `EntryFailed(set path, "part 3 of logs/x.7z is
  missing")`; its spools are deleted.
- `x.z01` ... with no `x.zip`: `EntryFailed("logs/x.zip", "the last part of
  logs/x.zip is missing")`.
- A single (`x.zip` alone, `x.001` alone is a set of one): handled as any other
  entry, from its spool: `detect` on its head, then a job, a leaf, or nothing.
- A joined set that is not an archive (`trace.001`, `trace.002` are rotated
  logs): each part is stored as a leaf under its own path, if the filter
  stores it, with a warning (R-TX-2c).
- A raw set read past its end is a damaged archive: the job fails with
  `ArchiveError`, sent as `EntryFailed` for the set (R-TX-2b).

### 3.5 Paths, filter, store (`_paths.py`, `_filter.py`, `_store.py`)

`safe_path(name) -> str`, on a phase 02 entry path (already `/`, no `./`):

- Rejected (`UnsafePath`, an `ArchiveError`): starts with `/`; a drive
  (`C:`); a segment `..`; a NUL; nothing left once `.` segments and
  repeated `/` are dropped.
- Links never reach here: the readers give regular files only.

`PathRegistry.claim(path)`: the first entry with a path, case ignored, gets
it; a later one (a tar with a file twice, or `Log.txt` beside `log.txt`, which
are one file on macOS and Windows) is skipped with a warning and
`EntryFailed(path, "a file of this name is already stored")`. Claimed when a
leaf sink is made, so archives (which are folders, not files) are never
claimed. A leaf `x` and an archive `x/` cannot clash: the leaf is `x.zst`.

`PathFilter(include, exclude)`, globs on entry paths:

- `*` any characters but `/`; `?` one such; `**` as a whole segment, any
  number of segments, none included. Case matters. A pattern matches the whole
  path.
- `stores(path)`: some include matches, and no exclude matches.
- `may_enter(path)`: some include could match a path below `path/`, and no
  exclude covers all of it (an exclude ending in `/**` whose head matches
  `path` or a folder above it). Checked segment by segment: the path's
  segments are consumed by the pattern's; if the path runs out first, it could
  match below.

`LeafStore` and `FolderStore(root)`:

```python
class LeafStore(Protocol):            # phase 04 gives the real one
    def is_complete(self, path: str) -> bool: ...
    def open_leaf(self, path: str) -> BinaryIO: ...      # root/<path>.zst.part, folders made
    def commit(self, path: str, size: int) -> None: ...  # .part -> .zst (os.replace)
    def discard(self, path: str) -> None: ...            # deletes .part and .zst
```

`FolderStore.is_complete` is "the `.zst` exists". Thread-safe: each path is
used by one sink at a time.

### 3.6 `Gate` (`_gate.py`, R-TX-8e)

- Not held (no random access, or verify passed): `complete(path, size)` calls
  `store.commit` and sends `EntryCompleted` at once.
- Held: `complete` keeps `(path, size)`; the `.zst.part` stays.
  - `open()` (verify passed): commits all kept, sends `EntryCompleted` for
    each, then lets every later one through.
  - `discard_all()` (verify found holes): `store.discard` for all kept;
    later ones are discarded the same way. No event: the second pass decides
    each of these leaves (§3.8).
- One lock inside; the store and the event sink are called outside it.

### 3.7 Errors and events

```python
# errors.py
class UnsafePath(ArchiveError): ...            # "unsafe entry name"; the name is in the message, cut to 200 chars
class Cancelled(RemoteFileSystemError): ...

# events.py (public; phase 05 adds Downloading, Completed, Failed)
@dataclass(frozen=True)
class EntryAdded:     path: str; size: int | None
@dataclass(frozen=True)
class EntryCompleted: path: str
@dataclass(frozen=True)
class EntryFailed:    path: str; why: str
@dataclass(frozen=True)
class PartFailed:     name: str; why: str      # a part of the remote file, by its name
TranscodeEvent = EntryAdded | EntryCompleted | EntryFailed | PartFailed
```

`EntryFailed` for a leaf follows its `EntryAdded`. For an archive, a part set,
or an entry skipped before it was a leaf, it stands alone.

| Where | Error | Result |
|---|---|---|
| The outer archive cannot be opened, or fails mid-way | `ArchiveError` and kin | `run` raises |
| An inner archive cannot be opened (`NotAnArchive`, damaged index) | `ArchiveError` at open | its spool stored as a leaf (R-TX-2c), warning |
| An inner archive: wrong or no password | `WrongPassword` | `EntryFailed(inner path)` (R-TX-5) |
| An inner archive fails mid-way | `ArchiveError` | `EntryFailed(inner path)`; leaves already committed stay |
| One entry | from `visitor.failed` | `EntryFailed(entry path)` |
| An encrypted entry not authentic | `DecryptError` | `EntryFailed(plain path)`; nothing below it was committed |
| A part of the remote file not authentic | `DecryptError` on reads of its range | `PartFailed(part)`; each leaf or inner archive that reads the hole `EntryFailed`; the rest stored (§3.8) |
| A part set missing a part | — | `EntryFailed(set path)` |
| Disk full | `NotEnoughSpace` | `run` raises |
| Anything else | | `run` raises, after the other jobs stop |

### 3.8 Holes: a part of the remote file that is not authentic (R-TX-8c)

Phase 02 changes, in `_plaintext.py`:

- `UnreadablePiece(name, size)`: a piece of `PlainPartsFile` whose `read`
  raises `DecryptError(f"{name}: not authentic")`. `PlainPartsFile` never
  crosses a piece edge in one call (phase 02 §8, row 6), so the buffered
  read-ahead of an entry before the hole never touches it: only a read that
  needs the hole's bytes fails.
- `decrypt_parts` (stream path) checks every part: a part whose `update` or
  `finish` raises is noted, and the next goes on. It returns the plain sizes
  and the failed indexes. The plaintext file is then a `PlainPartsFile`: a
  `PlainPiece` over the spool for each good part, an `UnreadablePiece` for
  each failed one (its size: the bytes `update` gave; see R-TX-8c on parts
  misplaced after it).
- `open_plaintext(..., unreadable: Collection[int] = ())`: those parts become
  `UnreadablePiece`s of their `RandomAccessDecryption.size` (the pass after a
  failed verify).
- `Plaintext.failed: list[int]`: the failed parts known when it was opened.
- `Plaintext.verify() -> list[int]`: checks every encrypted part, does not stop
  at the first, returns the failed indexes. A hook error that is not about
  authenticity (any `RemoteFileSystemError`, such as a failed download) still
  raises.

How each outer format meets a hole, through the readers as they are:

| Outer archive | What fails |
|---|---|
| zip, raw split zip | the entries whose bytes are in the hole (`visitor.failed`); if the central directory is in it, everything |
| spanned zip | the same, by part |
| 7z | the solid block that crosses the hole: py7zr stops there, so that block and every later one; what came before is stored. If the header is in it, everything |
| tar.gz, tar.xz | the entry being read and everything after; what came before is stored |
| not an archive (one part) | its one leaf |

When the outer job raises a `DecryptError` and there were holes, `run`
returns ("completed with failures") if any leaf was committed, and raises if
none was. Either way, every leaf added and not ended gets
`EntryFailed(path, "needs a part that is not authentic")` from the ledger.

`EventLedger` keeps the events of a run in step across the two passes:

- `EntryAdded` for a path already added is not sent again.
- `EntryCompleted` or `EntryFailed` for a path already ended is not sent again.
- `close_open_entries(why)` at the end of `run`: `EntryFailed(path, why)` for
  every path added and not ended (a leaf of the first pass that the second
  could not reach, or one cut off by the hole).

## 4. Pseudo code

```python
# Transcoder.run
def run(plaintext, reopen=None):
    holes = list(plaintext.failed)
    try:
        for i in holes: ledger.send(PartFailed(name(i), "not authentic"))
        if plaintext.random_access:
            gate.hold()
            verify = jobs.submit(plaintext.verify)          # -> failed indexes
        jobs.submit(outer_job, plaintext)
        if plaintext.random_access:
            failed = verify.result()
            if failed:
                jobs.cancel_and_wait()       # the first pass stops; its spools go
                gate.discard_all()
                holes = failed
                for i in holes: ledger.send(PartFailed(name(i), "not authentic"))
                jobs = JobPool(settings.workers); gate.open()
                jobs.submit(outer_job, reopen(holes))
            else:
                gate.open()
        jobs.wait()                          # every job, including ones they submit
        error = jobs.first_error
        if error is not None:
            if not (holes and isinstance(error, DecryptError) and store got a commit):
                raise error
            log.warning("completed with failures: %s", error.why)
    finally:
        ledger.close_open_entries("needs a part that is not authentic")
        delete what is left in spool_dir

def outer_job(plaintext):
    head = read_at(plaintext.file, 0, HEAD_SIZE)
    format = detect(head)
    if format is None:
        if len(spec.parts) > 1: raise NotAnArchive("the parts are not an archive")
        path = plain name of spec.parts[0]
        if filter.stores(path): copy plaintext.file into ZstdLeafSink(path)
        return
    read_archive(plaintext.file, format, path="", depth=0, part_sizes=plaintext.part_sizes)

def read_archive(file, format, path, depth, part_sizes=None):
    reader = open_archive(file, format, part_sizes=part_sizes,
                          password=lambda: password(spec, path) if password else None)
    level = Level(self, path, depth, index=reader.list())
    try:
        reader.extract(level)
    finally:
        level.finish()

def inner_job(spool, size, path, depth, format, part_sizes=None, spools=()):
    try:
        with open_joined(spools or [spool]) as file:
            try:
                reader = open_archive(file, format, ...)
            except (NotAnArchive, ArchiveError) as error if not WrongPassword/MissingPart:
                log.warning(...)
                if filter.stores(path): copy file into ZstdLeafSink(path)    # R-TX-2c
                return
            read via read_archive body
    except WrongPassword, MissingPart, ArchiveError as error:
        emit EntryFailed(path, error.why)
    finally:
        delete spools

# SniffSink: deciding, once the head is full or the entry ended
def decide(head):
    name = base name of path
    if level.is_part_name(name):
        return SpoolSink(on_close=level.hold)
    format = detect(head)
    if format is not None:
        if level.depth + 1 > settings.max_depth:
            log.warning("past the depth limit"); return leaf_or_null()
        if filter.may_enter(path):
            return SpoolSink(on_close=lambda spool, size:
                             jobs.submit(inner_job, spool, size, path, level.depth + 1, format))
        return NullSink()
    return leaf_or_null()

def leaf_or_null():
    if not filter.stores(path): return NullSink()
    if not paths.claim(path):
        emit EntryFailed(path, "a file of this name is already stored"); return NullSink()
    return ZstdLeafSink(path, entry.size)    # sends EntryAdded

# ZstdLeafSink
def __init__(path, size):
    emit EntryAdded(path, size)
    self.file = store.open_leaf(path)        # OSError -> ArchiveError or NotEnoughSpace
    self.writer = ZstdCompressor(level).stream_writer(self.file, closefd=False)
def write(data):
    if jobs.cancelled: raise Cancelled()
    self.writer.write(data); self.size += len(data)
def close():
    self.writer.close(); self.file.close()   # flush the frame
    gate.complete(path, self.size)           # commit + EntryCompleted, or held
def abort():
    close both quietly; store.discard(path)

# Level.finish: held parts
def finish():
    for folder, held in self._held.items():
        grouping = group_part_sets([h.name for h in held])
        for set in grouping.sets:
            set_path = join(folder, set.name)
            if set.missing:
                emit EntryFailed(set_path, f"part {n} of {set_path} is missing"); delete spools; continue
            spools = [held[name].spool for name in set.parts]
            head = read head of the joined spools
            format = detect(head)
            if format is None:
                for each part: store its spool as a leaf (warning)    # rotated logs
            else:
                jobs.submit(inner_job, ..., set_path, depth + 1, format,
                            part_sizes=[sizes] if spanned else None, spools=spools)
        for name in grouping.singles:
            if name ends with .zNN: emit EntryFailed(join(folder, stem + ".zip"), "the last part ... is missing")
            else: decide from the spool, as SniffSink would (head from the file)
```

## 5. Files to change

| File | Change |
|---|---|
| `pyproject.toml` | `zstandard` as a run-time dependency (`uv add zstandard`) |
| `src/remotefilesystem/errors.py` | `UnsafePath(ArchiveError)`, `Cancelled(RemoteFileSystemError)` |
| `src/remotefilesystem/events.py` (new) | `EntryAdded`, `EntryCompleted`, `EntryFailed`, `PartFailed`, `TranscodeEvent` |
| `transcode/_ledger.py` (new) | `EventLedger` (§3.8) |
| `src/remotefilesystem/archives/_plaintext.py` | `_PlainPiece` made public as `PlainPiece` (the joined spools use it); `UnreadablePiece`; `decrypt_parts` goes past a failed part and returns the failed indexes; `open_plaintext(..., unreadable=())`; `Plaintext.failed`; `verify() -> list[int]` checks every part (§3.8). Exported from `archives` |
| `tests/test_decrypt.py`, `tests/test_readers_over_download.py` | updated for `verify() -> list[int]` and `Plaintext.failed`; the holes rows of §6.2 |
| `src/remotefilesystem/transcode/__init__.py` (new) | exports `Transcoder`, `TranscodeSettings`, `LeafStore`, `FolderStore`, `PathFilter`, `safe_path`, `PasswordProvider` |
| `transcode/_transcoder.py` (new) | `Transcoder`, `TranscodeSettings`, the jobs of §4 |
| `transcode/_jobs.py` (new) | `JobPool`: a `ThreadPoolExecutor`; `submit` from any job; `wait` until no job is queued or running; first error kept, the rest cancelled; `cancelled` flag |
| `transcode/_level.py` (new) | `Level` (the visitor), part names, held parts, `finish` |
| `transcode/_sinks.py` (new) | `SniffSink`, `ZstdLeafSink`, `SpoolSink`, `NullSink` |
| `transcode/_gate.py` (new) | `Gate` |
| `transcode/_paths.py` (new) | `safe_path`, `PathRegistry` |
| `transcode/_filter.py` (new) | `PathFilter` |
| `transcode/_store.py` (new) | `LeafStore`, `FolderStore` |
| `src/remotefilesystem/__init__.py` | exports the events, `UnsafePath`, `Cancelled`, `TranscodeSettings` |
| `scripts/mock-server/make_fixtures.py` | the fixtures of §6.1, with their leaves in the manifest |
| `tests/transcode_fakes.py` (new) | `MemoryStore` (a `LeafStore` in memory, records calls), `EventLog` (thread-safe list of events, `paths(kind)`), helpers to build archives in memory (reusing `make_fixtures` helpers) |
| `tests/test_filter.py`, `test_paths.py`, `test_sinks.py`, `test_gate.py`, `test_jobs.py`, `test_ledger.py`, `test_level.py`, `test_transcoder.py`, `test_transcode_over_download.py` (new) | §6 |

## 6. Verification

### 6.1 Fixtures

Added to `make_fixtures.py`, each with its expected leaves (path and bytes) in
the manifest:

| Fixture | What it holds |
|---|---|
| `nested-deep` | a tar.gz in a zip in a 7z ... 9 levels down; the last level is stored as a leaf |
| `nested-sets` | a tar.gz with `logs/a.7z.002` before `logs/a.7z.001`; `logs/b.z01`, `b.z02`, `b.zip`; `logs/c.7z.001`, `c.7z.003` (002 missing); `logs/d.z01` with no `d.zip`; `rot/trace.001`, `trace.002` (text) |
| `fake-archives` | `notreally.zip` (text), `cut.7z` (a 7z cut in half), `empty.tar.gz` |
| `bugreport-zip-split-enc` | a non-solid zip, raw split in 3 parts, each `.enc` (GCM, as phase 02); and copies with part 2 tampered, and with part 3 (the central directory) tampered |
| `unsafe-names` | a tar with `../evil`, `/abs`, `a//b/./c`, `C:/x`, `dup.txt` twice, `Log.txt` and `log.txt` |
| `inner-password` | a zip holding `secret.7z` (password "secret") and `plain.txt` |
| `plain-log` (exists) | a remote file that is not an archive |

The existing fixtures (`bugreport-*`, including the encrypted ones of phase
02) give the end-to-end cases.

### 6.2 Tests

| Test | With | Checks |
|---|---|---|
| `test_filter` | — | `*`, `?`, `**` (none, one, many segments); `stores` with include and exclude; `may_enter`: `android/**` enters `android`, not `x.7z` at the top nor `qnx/qnx01.tar.gz`; `*.7z/**` enters `x.7z`; `**/*.log` enters everything; `exclude=("qnx/**",)` does not enter `qnx/a.tar.gz`; case matters |
| `test_paths` | — | every rejected form of §3.5, each an `UnsafePath` whose message has no more than 200 chars of the name; `a//b/./c` -> `a/b/c`; `PathRegistry`: second `dup.txt` and `Log.txt` after `log.txt` refused; thread-safe under 8 threads |
| `test_sinks` | `MemoryStore`, `EventLog` | `ZstdLeafSink`: bytes in 1 B, 7 B and 1 MiB writes decompress to the input; `EntryAdded` then `EntryCompleted`; `abort` discards, no `EntryCompleted`; a store whose `open_leaf` raises `ENOSPC` gives `NotEnoughSpace`, another `OSError` an `ArchiveError` with no disk path. `SniffSink`: an entry under 64 KiB is decided at `close`; a head split across many writes is the same as one write; each sink ends once. `SpoolSink`: `on_close` gets the size; `abort` deletes the spool. Cancel: `write` raises `Cancelled` |
| `test_gate` | `MemoryStore`, `EventLog` | not held: commit at once; held: nothing committed, then `open` commits all in order and later ones pass; `discard_all` discards all held and later ones; 8 threads completing while it opens: each leaf committed exactly once |
| `test_jobs` | — | jobs submitting jobs: `wait` returns after the last; the first error is raised and later jobs do not start; `cancelled` set on error |
| `test_level` | in-memory archives, `MemoryStore` | part names (table of §3.4, with and without an index); held parts grouped by folder; a missing part, a `.z01` with no `.zip`, a set of one; resume: a complete leaf is not wanted |
| `test_transcoder` | fixtures on disk, `FolderStore` or `MemoryStore` | each `bugreport-*` fixture: every leaf of the manifest stored, and its `.zst` decompresses to its bytes; no spool left. `nested-deep`: 8 levels opened, the 9th stored as a leaf. `nested-sets`: `a.7z` and `b.zip` read; `c.7z` and `d.zip` `EntryFailed` with the messages of §3.4; `trace.001`, `trace.002` leaves. `fake-archives`: stored as leaves with a warning (caplog); `empty.tar.gz` gives no leaf and no failure. `unsafe-names`: each bad name `EntryFailed`, the others stored, nothing written outside the store root. `inner-password`: right password reads `secret.7z`; wrong or none gives `EntryFailed("secret.7z")`, `plain.txt` stored; the provider gets `(spec, "secret.7z")`. Filter `include=("android/**",)` on `bugreport-7z-split`: only `android/` leaves, and the reader's sink never opened for `qnx/`. Events: for each leaf `EntryAdded` before `EntryCompleted`; no event names `tmp_path`. A damaged outer archive raises. `cancel()` mid-way: `Cancelled`, no `.part` and no spool left. Resume: a second run over a `FolderStore` that has some `.zst` writes only the others |
| `test_decrypt` (holes) | phase 02 fakes | `UnreadablePiece` reads raise `DecryptError` naming the part, never a path; a `BufferedReader` over `PlainPartsFile` reads every byte before a hole without touching it; `decrypt_parts` with part 2 of 3 tampered: parts 1 and 3 decrypted, `[1]` returned, sizes right; `verify()` with parts 1 and 3 tampered returns `[0, 2]`; `open_plaintext(unreadable=[1])` |
| `test_ledger` | `EventLog` | a second `EntryAdded` or end for a path is dropped; `close_open_entries` fails exactly the paths added and not ended |
| `test_transcoder` (encryption) | `TestGcmDecryptor`, `StreamOnlyDecryptor` (phase 02) | `bugreport-7z-split-enc`, random access: leaves held until verify passes, then all `EntryCompleted`. Stream-only: read from the plaintext spool. Holes, `bugreport-zip-split-enc` with part 2 tampered, on both paths: `PartFailed` for part 2; the entries with bytes in part 2 `EntryFailed`; every other leaf stored and matching; `run` returns; each path gets one `EntryAdded` and one end across the two random-access passes, and no `EntryCompleted` comes from the first pass. Part 3 tampered: `run` raises `DecryptError`, nothing stored. `bugreport-7z-split-enc` with its middle part tampered: leaves before the hole stored, the rest `EntryFailed`, `run` returns. Nested `android/modem.z0N.enc` read as `android/modem.zip`; `android/logcat003.tar.gz.enc` read as `android/logcat003.tar.gz`; `android/tampered.log.enc` `EntryFailed("android/tampered.log")`, with no `EntryCompleted` for it |
| `test_transcode_over_download` | mock server, `DownloadSession`, `open_plaintext` | `bugreport-7z-split` and `bugreport-zip-spanned` transcoded while they download: leaves match the manifest; the first `EntryCompleted` comes before the download is done (rate-limited server) |

Run `uv run pytest` three times, also with
`-W error::pytest.PytestUnraisableExceptionWarning -W error::RuntimeWarning`,
and `uv run mypy --python-executable .venv/bin/python src tests`.

No browser is needed.

## 7. Left for later phases

- SQLite, version folders, the file lock, retention, and what "complete" means
  across processes: phase 04 wraps `FolderStore` behind `LeafStore`.
- R-TX-7 (a damaged `.zst` on resume): phase 04.
- Running the transcoder next to the download, the public events, `read`,
  `stream`, `materialize`: phase 05.
- A disk-space guard while transcoding (a zip bomb can fill the disk before
  anything fails): phase 06, with the measurements.
- Streaming an inner tar.gz instead of spooling it, if phase 06 finds the
  spool too slow.
- A tar cut exactly at an entry boundary reads as whole (phase 02 §8): the
  inner job could check that the compressed stream ended; phase 06.

## 8. As built

Where the code differs from the sections above, and why.

| # | Difference | Why |
|---|---|---|
| 1 | `HoleTolerantReader` (a `BufferedReader`) in place of the plain one over `PlainPartsFile`: a read that reaches a hole returns the bytes before it; the next read raises `DecryptError` | A plain `read(n)` across a hole raised and lost the bytes before it |
| 2 | `android/**` does not enter `x.7z` at the top (§6.2 said it did) | §6.2 contradicted §3.5; the row is fixed above |
| 3 | A second entry with the same spelling (`dup.txt` twice) is skipped with a warning, no `EntryFailed`; a different case (`log.txt` after `Log.txt`) still fails | While the gate holds the first leaf, the duplicate's `EntryFailed` would take the path's one end from the ledger |
| 4 | "First `EntryCompleted` before the download is done" is checked for the spanned zip only | Timing with a solid 7z was not reliable in the test. py7zr reads 1 MiB at a time (probed on 16 MB), so memory stays bounded; how early a solid 7z completes leaves is for phase 06 to measure |
| 5 | After a hole in a 7z, entries the reader never reached get no event | Only paths added and not ended are closed by the ledger; unseen entries were never added |
| 6 | Encrypted entries are wrapped in `_GuardedSink` around `DecryptingSink`: a `DecryptError` is reported to the level and not raised to the reader | py7zr stops the whole archive on a sink error |
| 7 | A part set that cannot be opened fails as `EntryFailed(set path)`, not stored as a leaf | R-TX-2b over R-TX-2c for sets (`android/broken.7z`) |
| 8 | `x.z02` + `x.zip` with no `x.z01`: "part 1 of x.zip is missing"; the `.zip` is not stored as a leaf | Not covered by §3.4 |
| 9 | `ZstdLeafSink.abort` sends no event; the reason at the end of a run is "needs a part that is not authentic" only after holes, else "the transcoding stopped before this entry was stored" | `Level.failed` already sends the real reason |
| 10 | With holes from verify and no `reopen`, `run` raises `DecryptError`; `run` closes the plaintext `reopen` gave | — |
| 11 | `_context.py` (`Context`, `TranscodeSettings`, `Spool`, `InnerArchive`, `open_joined`) added; `NotEnoughSpace` sizes optional; `verify(cancelled=None)` | Shared state of the jobs; `ENOSPC` gives no sizes; verify stops on cancel |

Known limits, for later phases:

- On a case-insensitive disk, `FolderStore.is_complete("log.txt")` is true once
  `Log.txt.zst` exists, so `log.txt` is skipped quietly. Phase 04's store
  decides on case (its database knows the paths). Fixed in phase 04 (§8, row 12):
  a leaf already complete is claimed before it is skipped.
- After a hole, a reader that fails on a header (`zipfile`, `tarfile`) may give
  `ArchiveError` or `NotAnArchive` rather than `DecryptError`; `run` accepts
  any `ArchiveError` after a hole as "completed with failures".
- A raw set whose `.001` was lost (in a hole) leaves `x.7z.002` alone; it is
  read as an ordinary entry and may be stored as a garbage leaf.
- `cancel()` is seen on the next `wants` or sink write: a reader decompressing
  a long run of skipped entries notices late.
- Two over-download tests depend on the rate-limited mock server's timing.

