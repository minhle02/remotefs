# Phase 05: public API — design

**Status:** built: 707 tests (63 new), mypy clean; see §8 for where the build differs. Phase 05 of [INTENT.md §9](../INTENT.md#9-order-of-work).
Requirements: R-OPEN-1, R-EVT-1 to R-EVT-4, R-API-1 to R-API-6, R-NF-3, R-RET-4
(sweep on open), the table of INTENT §5.5, and INTENT §8.1 (decided here).

## 1. Summary

Put the four phases behind one object. `RemoteFileSystem(cache_root, fetcher)`
opens a remote file and gives a `Handle`: its events, as an iterator or a
callback, and its leaves, as bytes, a stream, or a plain file on disk. Behind
it, a `Build` runs the download, the plaintext, the transcoder and the store's
`VersionBuild` on a thread of its own, and publishes what happens to an
`EventBus` that every handle of that remote file listens to.

| | As-is | To-be |
|---|---|---|
| Entry point | Four packages to wire by hand | `RemoteFileSystem(cache_root, fetcher, decryptor=, password=, settings=)` |
| Opening | `RemoteCache.begin` / `lease` by hand | `rfs.open(spec, on_event=None) -> Handle`, following INTENT §5.5: complete at once, or join the build running in this process, or start one (which waits for another process's build) |
| A spec older than the cache (INTENT §8.1) | Open decision | `Settings.older_spec`: `"serve_newer"` (default: the newest complete version serves, logged) or `"error"` (`StaleSpec`) |
| Events | Phase 03 events to a callback, from job threads | `EventBus` per build: history kept and replayed to each new subscriber; `handle.events()` (iterator) and `on_event` (callback on a thread of its own, no lock held). `Downloading`, `Completed`, `Failed` added |
| A complete version | Rows in the database | Replayed as events from the rows, then `Completed` |
| Reading | Files under `store/` | `read(path)`, `stream(path)`, `materialize(path)`; each waits for the leaf (optional timeout), takes a lease, and touches the last access |
| Plain copies | `plain_path` | `materialize`: decompressed to a unique `.part`, renamed, recorded; reused while there |
| Identity | — | `identity(path) = "<id>@<version>/<path>"` |
| Damage | Not seen | zstd frames written with a checksum (phase 03); a damaged leaf read raises `LeafDamaged` |
| Many remote files at once | — | At most `max_builds` (2) builds run; the others wait their turn. One event loop for every download |
| Retention | `sweep()` by hand | On open, at most once an hour, on a thread; and `rfs.sweep()` |
| Shutting down | — | `rfs.close()`: builds cancelled (each stays resumable), handles closed, loop stopped |

### 1.1 Philosophy

- One `RemoteFileSystem`, safe from any thread; one build per remote file version in a process.
- A handle is a view: closing it never stops the build.
- The bus is the only way news of a build leaves it.
- A late subscriber sees the same story as an early one.
- Callbacks run on a thread of their own, never under a lock of the library.
- A reader waits for a leaf; it never sees half of one.
- Every read holds a lease for as long as it can touch the files.
- Policy in settings, not in code paths.
- No local path in an event, an error, or a log message above debug.
- Fakes in unit tests (a fetcher over the fixture files, a clock); the mock server end to end.

## 2. High-level design

```mermaid
sequenceDiagram
    participant U as Caller (IV adapter)
    participant F as RemoteFileSystem
    participant H as Handle
    participant B as Build (own thread)
    participant BUS as EventBus
    participant C as RemoteCache (phase 04)
    participant D as Download, plaintext, Transcoder (phases 01-03)

    U->>F: open(spec, on_event)
    F->>C: serving(), state(version)
    alt this version complete
        F->>C: lease(version)
        F->>BUS: replay rows as events, then Completed
        F-->>U: Handle (complete)
    else a build of it runs in this process
        F->>BUS: subscribe (history, then live)
        F-->>U: Handle (joined)
    else
        F->>B: start, when a build slot is free
        F-->>U: Handle (queued)
        B->>C: begin(version) (waits for another process, else Busy)
        B->>D: DownloadSession, open_plaintext, Transcoder.run
        D-->>BUS: Downloading, EntryAdded, EntryCompleted, EntryFailed, PartFailed
        B->>C: finish() or fail(why), close()
        B->>BUS: Completed or Failed(why)
    end
    U->>H: events() or the callback
    U->>H: read(path) / stream(path) / materialize(path)
    H->>H: wait for the leaf (LeafIndex)
    H->>C: lease(version), touch
    H-->>U: bytes / stream / plain file path
```

```mermaid
flowchart LR
    subgraph build [Build thread]
        DL[DownloadSession] -->|progress| P[Downloading]
        TR[Transcoder] -->|events| R[VersionBuild.record]
        R --> E[events]
    end
    P --> BUS[EventBus: history + subscribers]
    E --> BUS
    BUS --> LI[LeafIndex: state per path]
    BUS --> S1[Subscription: events iterator]
    BUS --> S2[Subscription: callback dispatcher thread]
    LI --> RD[read, stream, materialize wait here]
```

## 3. Low-level design

```mermaid
classDiagram
    class RemoteFileSystem {
        +open(spec, on_event) Handle
        +sweep() SweepReport
        +close() None
        -_root: CacheRoot
        -_loop: LoopThread
        -_builds: dict[BuildKey, Build]
        -_slots: ThreadPoolExecutor
        -_lock: threading.Lock
    }
    class Settings {
        +download: DownloadSettings
        +transcode: TranscodeSettings
        +cache: CacheSettings
        +max_builds: int = 2
        +older_spec: str = "serve_newer"
        +sweep_interval: float = 3600
    }
    class Build {
        +key: BuildKey
        +bus: EventBus
        +leaves: LeafIndex
        +status: Status
        +start() None
        +cancel() None
        +wait(timeout) Outcome
    }
    class EventBus {
        +publish(event) None
        +subscribe() Subscription
        +close() None
        -_history: list[Event]
        -_last_progress: Downloading | None
    }
    class Subscription {
        +get(timeout) Event | None
        +close() None
    }
    class CallbackDispatcher {
        +start() None
        +stop() None
    }
    class LeafIndex {
        +on_event(event) None
        +wait(path, timeout) LeafState
        +finished(outcome) None
    }
    class Handle {
        +spec: RemoteFileSpec
        +version: int
        +status: Status
        +events() Iterator[Event]
        +wait(timeout) Outcome
        +read(path, timeout) bytes
        +stream(path, timeout) LeafStream
        +materialize(path, timeout) ContextManager[Path]
        +identity(path) str
        +close() None
    }
    class LeafStream {
        <<io.RawIOBase>>
        +readinto(b) int
        +close() None
    }
    RemoteFileSystem --> Settings
    RemoteFileSystem ..> Build : one per running build
    RemoteFileSystem ..> Handle : open
    Build --> EventBus
    Build --> LeafIndex
    EventBus ..> Subscription
    Handle --> Subscription : events()
    Handle --> CallbackDispatcher : on_event
    CallbackDispatcher --> Subscription
    Handle --> LeafIndex
    Handle ..> LeafStream : stream
```

### 3.1 `RemoteFileSystem` (`_rfs.py`)

```python
class RemoteFileSystem:
    def __init__(self, cache_root: str | Path, fetcher: Fetcher, *,
                 decryptor: FileDecryptor | None = None,
                 password: PasswordProvider | None = None,
                 settings: Settings = Settings()) -> None: ...
    def open(self, spec: RemoteFileSpec, *,
             on_event: Callable[[Event], None] | None = None) -> Handle: ...
    def sweep(self) -> SweepReport: ...
    def close(self) -> None: ...                 # also a context manager
```

- One `LoopThread` for every `DownloadSession` (phase 01 takes it as `loop`).
- `_builds`: `BuildKey = (remote folder name, version)` → `Build`, under
  `_lock`. A build is removed when it ends.
- `_slots`: a `ThreadPoolExecutor(max_builds)`; a build waits in it as
  `queued` until a slot is free.
- `open(spec)`, under `_lock` for the decision only (nothing slow under it):
  1. `remote = root.remote(spec)`; `serving = remote.serving()`.
  2. `serving == spec.version`: a complete handle (§3.5).
  3. `serving is not None and serving > spec.version`: `older_spec ==
     "serve_newer"`: a complete handle on `serving`, with an info log;
     `"error"`: `StaleSpec(spec.version, serving)`.
  4. A `Build` for `(remote, spec.version)` in `_builds`: a handle on it
     (`R-OPEN-1`).
  5. Else: a new `Build`, put in `_builds`, submitted to `_slots`; a handle on it.
  Then, outside the lock: maybe sweep (§3.7).
- `close()`: refuses new opens (`Closed`); cancels every build and waits for
  it; closes every handle; stops the loop; closes the caches. Idempotent.

### 3.2 `Build` (`_build.py`)

Runs on a slot thread. `status` moves `queued` → `waiting` (for the writer
lock) → `building` → `complete` | `failed` | `cancelled`.

```python
def run():
    status = "waiting"
    try:
        build = remote.begin(version)          # may wait up to lock_timeout, then Busy
    except InvalidTransition:                  # another process completed it meanwhile
        replay_complete(); return
    with build:
        status = "building"
        session = DownloadSession(spec, build.download_dir, fetcher, settings.download,
                                  loop=loop, on_progress=lambda done, total: bus.publish(Downloading(done, total)))
        try:
            session.start()
            plaintext = open_plaintext(session.open, spec, decryptor, build.spool_dir / "plaintext")
            transcoder = Transcoder(spec, build.store, build.spool_dir, decryptor=..., password=...,
                                    settings=settings.transcode, on_event=on_transcode_event)
            transcoder.run(plaintext, reopen=lambda holes: open_plaintext(..., unreadable=holes))
            session.wait()                     # every chunk there (the transcoder may finish first)
            build.finish()
            lease = remote.lease(version)      # handed to the handles before Completed
            bus.publish(Completed())
        except Cancelled:
            status = "cancelled"               # stays building: resumable
        except RemoteFileSystemError as error:
            build.fail(error.why); bus.publish(Failed(error.why))
        except BaseException as error:         # a bug: logged with its traceback
            build.fail(type(error).__name__); bus.publish(Failed("internal error")); raise
        finally:
            plaintext.close(); session.close(); bus.close()

def on_transcode_event(event):
    build.record(event)                        # the row first,
    bus.publish(event)                         # then the news
```

- `cancel()`: sets a flag, `transcoder.cancel()`, `session.close()`; a
  queued build is dropped from `_slots` and publishes `Failed("closed")`.
- `wait(timeout) -> Outcome(completed: bool, why: str | None)`.
- `Busy` (another process held the lock for 30 minutes) is a `Failed`.
- The lease taken at the end is shared by the handles of this build (§3.5).

### 3.3 Events (`events.py`, `_bus.py`, R-EVT-1 to R-EVT-4)

Added to `events.py`:

```python
@dataclass(frozen=True)
class Downloading: bytes_done: int; bytes_total: int
@dataclass(frozen=True)
class Completed: pass
@dataclass(frozen=True)
class Failed: why: str
Event = Downloading | EntryAdded | EntryCompleted | EntryFailed | PartFailed | Completed | Failed
```

`EventBus`:

- `publish(event)`: appends to the history and puts it into every
  subscription, under one lock, and returns: it never calls a callback. A
  `Downloading` replaces the last one in the history instead of piling up:
  the history keeps only the newest progress.
- `subscribe() -> Subscription`: a queue filled with the history, then live
  events, in the order they were published. After `close()` (the build has
  ended), a subscription gets the history and then its end.
- `Subscription.get(timeout) -> Event | None`: None at the end. Unbounded
  queue: a build's events are a few per leaf.
- `Completed` or `Failed` is the last event of a bus.

`Handle.events() -> Iterator[Event]`: a new subscription; yields until the
end; closed when the iterator is closed or the handle is. Each call gives the
whole story from the start.

`on_event` (given to `open`): a `CallbackDispatcher`, a thread of its own per
handle, that takes from its subscription and calls the callback with no lock
of the library held. A callback that raises is logged and the next event goes
on. The dispatcher ends after the last event or when the handle closes.

A complete version has no build: `open` makes a closed bus with this history,
from the database: `EntryAdded(path, size)` then `EntryCompleted(path)` for
each complete row; `EntryFailed(path, why)` for each failed row (with no
`EntryAdded`: the database does not know whether it was a leaf);
`PartFailed(name, why)` for each failed part; then `Completed()`.

### 3.4 `LeafIndex` (`_leaves.py`, R-API-3)

Fed by the bus (it is subscriber zero of every bus). For each path: `added`,
`complete`, `failed(why)`. `wait(path, timeout) -> LeafState`:

- `complete`: returns at once.
- `failed`: `EntryUnavailable(path, why)`.
- not known, or `added`: waits, on a condition, until the path is complete or
  failed, or the bus ends. At the end, a path not complete:
  `EntryNotFound(path)` if never added, else `EntryUnavailable(path, why of
  the build)`.
- `timeout` passes: `LeafTimeout(path, timeout)`.

### 3.5 `Handle` (`_handle.py`, R-API-1 to R-API-6)

- `spec`, `version` (the version served: may be newer than `spec.version`
  with `serve_newer`), `status`, `wait(timeout)`, `events()`, `close()`
  (also a context manager).
- The handle's lease: a complete handle takes one at `open`; a handle on a
  build gets the build's at `Completed`. It is held until `close()`, so the
  version cannot be deleted under the handle.
- `read(path, timeout=None) -> bytes`: `stream(path)` read to the end.
- `stream(path, timeout=None) -> LeafStream`: waits for the leaf, takes a
  lease of its own (if the version is complete; while it builds, the writer
  lock of this process keeps it safe), opens `store/<path>.zst`, and gives a
  buffered, forward-only file of the plaintext (`zstandard` stream reader).
  `seek` forward only; `close()` releases the lease. Outlives the handle.
- `materialize(path, timeout=None)`: a context manager giving the path of
  `plain/<path>`:
  1. wait for the leaf; take a lease (held until the `with` ends);
  2. if the database has `plain_access` and the file is there: `touch_plain`;
  3. else decompress to `plain/<path>.part-<pid>-<n>`, `os.replace` it to
     `plain/<path>`, `touch_plain`. Two in this process for one path: one
     writes, the other waits for it (a lock per path); two processes: both
     write their own `.part` and the last rename wins (same bytes).
- `identity(path)`: `f"{spec.id}@{version}/{path}"` (R-API-5).
- Every read: `remote.touch(version, path)` (throttled in phase 04, R-API-6).
- A zstd error while reading (checksum, truncated frame): `LeafDamaged(path)`;
  the plain copy being written is deleted.
- After `close()`: every method but `identity` raises `Closed`.

### 3.6 Settings and errors (`_settings.py`, `errors.py`)

```python
@dataclass(frozen=True)
class Settings:
    download: DownloadSettings = DownloadSettings()
    transcode: TranscodeSettings = TranscodeSettings()
    cache: CacheSettings = CacheSettings()
    max_builds: int = 2
    older_spec: Literal["serve_newer", "error"] = "serve_newer"
    sweep_interval: float = 3600            # seconds between sweeps on open

class StaleSpec(RemoteFileSystemError): ...          # older_spec == "error"
class EntryNotFound(RemoteFileSystemError): ...      # no such leaf in this version
class EntryUnavailable(RemoteFileSystemError): ...   # the leaf failed, or the build did before it
class LeafTimeout(RemoteFileSystemError, TimeoutError): ...
class LeafDamaged(RemoteFileSystemError): ...
class Closed(RemoteFileSystemError): ...
```

Messages name the entry path and the remote file's `id`, never a disk path.

### 3.7 Sweep on open (R-RET-4)

`open` starts `root.sweep()` on a daemon thread when the last one in this
process started more than `sweep_interval` ago (one at a time). `rfs.sweep()`
runs one now, on the calling thread. A sweep never deletes what a lease
holds, so it can run beside reads.

## 4. Pseudo code

```python
# RemoteFileSystem.open
def open(spec, on_event=None):
    with self._lock:
        if self._closed: raise Closed()
        remote = self._remote(spec)                 # cached RemoteCache per folder
        serving = remote.serving()
        if serving is not None and serving >= spec.version:
            if serving > spec.version and settings.older_spec == "error":
                raise StaleSpec(spec.version, serving)
            source = ("complete", serving)
        else:
            key = (remote.folder.name, spec.version)
            build = self._builds.get(key)
            if build is None:
                build = Build(self, remote, spec, key)
                self._builds[key] = build
                self._slots.submit(build.run)
            source = ("build", build)
    if source[0] == "complete":
        handle = Handle.complete(self, remote, spec, version=source[1])   # lease, replayed bus
    else:
        handle = Handle.on_build(self, remote, spec, source[1])
    if on_event: handle.start_dispatcher(on_event)
    self._maybe_sweep()
    return handle

# Handle.complete
def complete(rfs, remote, spec, version):
    try:
        lease = remote.lease(version)
    except LookupError:                    # deleted between serving() and lease(): ask again
        return rfs.open(spec)
    bus = EventBus.replayed(remote.entries(version), remote.failed_parts(version))
    return Handle(rfs, remote, spec, version, bus, LeafIndex.from_bus(bus), lease)

# Handle.materialize
@contextmanager
def materialize(path, timeout=None):
    self.leaves.wait(path, timeout)
    with self._remote.lease(self.version) as lease:
        target = remote.plain_path(version, path)
        with self._plain_lock(path):
            if not (remote.has_plain(version, path) and target.is_file()):
                part = target.with_name(f"{target.name}.part-{os.getpid()}-{next(counter)}")
                try:
                    decompress(remote.leaf_path(version, path), part)
                    os.replace(part, target)
                except zstandard.ZstdError:
                    part.unlink(missing_ok=True); raise LeafDamaged(path) from None
            remote.touch_plain(version, path); remote.touch(version, path)
        yield target
```

## 5. Files to change

| File | Change |
|---|---|
| `src/remotefilesystem/events.py` | `Downloading`, `Completed`, `Failed`, `Event` |
| `src/remotefilesystem/errors.py` | `StaleSpec`, `EntryNotFound`, `EntryUnavailable`, `LeafTimeout`, `LeafDamaged`, `Closed` |
| `src/remotefilesystem/_settings.py` (new) | `Settings` |
| `src/remotefilesystem/_rfs.py` (new) | `RemoteFileSystem` |
| `src/remotefilesystem/_build.py` (new) | `Build`, `Status`, `Outcome` |
| `src/remotefilesystem/_bus.py` (new) | `EventBus`, `Subscription`, `CallbackDispatcher`, `EventBus.replayed` |
| `src/remotefilesystem/_leaves.py` (new) | `LeafIndex`, `LeafState` |
| `src/remotefilesystem/_handle.py` (new) | `Handle`, `LeafStream` |
| `src/remotefilesystem/__init__.py` | exports `RemoteFileSystem`, `Handle`, `Settings`, every event, every public error, `Part`, `RemoteFileSpec`, `HttpFetcher`, `Fetcher`, `FileDecryptor`, `Decryption`, `RandomAccessDecryption`, `order_parts` |
| `src/remotefilesystem/transcode/_sinks.py` | `ZstdCompressor(level=..., write_checksum=True)` |
| `src/remotefilesystem/cache/_remote.py` | `has_plain(version, path)` (the `plain_access` is set), if phase 04 has no such query |
| `README.md` | the usage section matches the API (async `fetch`, `on_event`, `serve_newer`) |
| `docs/INTENT.md` | §8.1 decided: `older_spec` |
| `tests/api_fakes.py` (new) | `FileFetcher`: a `Fetcher` over fixture files on disk, counting calls, with `hold`/`release` per part; `EventRecorder` (thread-safe, with the thread of each call and whether a probe lock was free) |
| `tests/test_bus.py`, `test_leaves.py`, `test_open.py`, `test_handle.py`, `test_rfs.py`, `test_api_over_server.py` (new) | §6 |

## 6. Verification

| Test | With | Checks |
|---|---|---|
| `test_bus` | — | history then live, in order, for a subscriber who comes late; two subscribers see the same; `Downloading` coalesced in the history (only the newest kept) but each live one delivered; after `close`, a new subscriber gets the history and the end; `Completed` / `Failed` last. `CallbackDispatcher`: calls on its own thread, in order; while a callback runs, the bus lock and the rfs lock are free (probed); a raising callback is logged and the next event comes; stops at the end |
| `test_leaves` | a bus | complete: at once; failed: `EntryUnavailable` with the why; waits and wakes on `EntryCompleted`; never added and the bus ends: `EntryNotFound`; added and the build fails: `EntryUnavailable`; timeout: `LeafTimeout`, which is a `TimeoutError` |
| `test_open` | `FileFetcher`, fixtures, tmp cache | each row of INTENT §5.5: nothing (build, events, `Completed`); complete (no fetch, events replayed from rows with failed entries and parts, `Completed`); half done (resumes: fetches only the missing chunks); older version cached (new build; the old one serves other handles till the new completes); newer cached with `serve_newer` (handle on the newer, `version` says so) and with `error` (`StaleSpec`). R-OPEN-1: 8 threads open one spec at once: one build, every handle the same events, each chunk fetched once. Another process holds the writer lock (subprocess): status `waiting`, then `building` when it lets go. Another process completed it while we waited: replayed, no fetch. `max_builds=1`: a second remote file `queued` until the first ends |
| `test_handle` | `FileFetcher`, fixtures | `read` of every leaf of `bugreport-7z-split` equals the manifest; `read` called before the leaf is done waits and returns it; `stream` in 1 B and 64 KiB reads; forward `seek`; a stream outlives `handle.close()`; `materialize`: the file equals the leaf, a second call reuses it (no decompress: mtime unchanged), `plain_access` set; 8 threads materialize one path: one file, no `.part` left; a leased version (open stream or `materialize`) survives a sweep after 3 days (`FakeClock`), and is deleted by one after `close`; `identity`; `touch` moves `last_access`; a truncated `.zst`: `LeafDamaged`, no plain copy left; a failed entry: `EntryUnavailable`; a path not in the archive: `EntryNotFound` once the build ends; after `close`: `Closed` |
| `test_rfs` | `FileFetcher` | `close()` during a build: `Failed("closed")` to handles, the version `building`, and a new `RemoteFileSystem` resumes it to the end; `open` after `close`: `Closed`; sweep on open runs at most once per `sweep_interval` (`FakeClock`); every event's `why` and every error message has no `tmp_path` in it (R-EVT-3); encrypted (`bugreport-7z-split-enc` with `TestGcmDecryptor`) and with a tampered part: `PartFailed`, `Completed`, the other leaves readable |
| `test_api_over_server` | mock server, `HttpFetcher` | `bugreport-7z-split` and `bugreport-zip-spanned` end to end: event order per path (R-EVT-2), `Downloading` at most every `progress_interval`, a leaf read while the rest downloads (rate-limited server); a second `RemoteFileSystem` on the same cache root in a subprocess opening the same spec after the first completed: replayed, no request to the server (`/_stats`) |

Run `uv run pytest` three times, also with
`-W error::pytest.PytestUnraisableExceptionWarning -W error::RuntimeWarning`,
and `uv run mypy --python-executable .venv/bin/python src tests`.

No browser is needed.

## 7. Left for later phases

- Measuring the throughput of INTENT §6.1, big fixtures, Windows: phase 06.
- Fetching only the byte ranges of the entries a filter wants (INTENT §8.2).
- A priority for a leaf a reader waits for (INTENT §8.2): today a read of a
  leaf not yet done waits for the transcoder to reach it in archive order.
- Cancelling a build when its last handle closes: builds run to the end.
- Random access in `stream` (seek back): IV uses `materialize`.
- Re-transcoding a leaf found damaged on read: today it is `LeafDamaged`.

## 8. As built

Where the code differs from the sections above, and why.

| # | Difference | Why |
|---|---|---|
| 1 | A path never added, after a build that failed or was cancelled: `EntryUnavailable(why of the build)`, not `EntryNotFound` | After a failed build, absence is not known; `EntryNotFound` only after a build that completed |
| 2 | Each handle takes a lease of its own, through `Build.when_complete(hook)`, run after `finish` and before `Completed` | A shared lease would be let go by the first handle to close |
| 3 | `Subscription.get(timeout)` raises `TimeoutError` on timeout, None only at the end; so does `Handle.wait(timeout)` while the build runs | The design left the timeout case open |
| 4 | `LeafIndex.finished(why: str \| None)` instead of an `Outcome` | Avoids a circular import |
| 5 | A resumed build first publishes `EntryAdded` and `EntryCompleted` for the rows already complete | The transcoder skips them without events: a reader would wait for them for ever |
| 6 | `Completed` / `Failed` are published after the writer lock is let go; a cancelled build publishes `Failed("closed")` | When `wait()` returns, a sweep or another process can work at once |
| 7 | The session and the plaintext are closed before `build.finish()` | `finish` deletes the download folder |
| 8 | An unexpected exception in a build is logged (`log.exception`) and becomes `Failed("internal error")`, not raised again | It would be lost in the executor |
| 9 | `stream` checks the `.zst` size against `stored_size` at open, and the bytes read against `size` at the end | zstd does not see a frame cut short at a block edge |
| 10 | `LeafStream` is a `BufferedReader` over a raw zstd reader; a seek back inside the buffer works, beyond it does not | — |
| 11 | Sweep on open runs on the first open of a process; the interval uses `settings.cache.clock` | No earlier sweep to count from |
| 12 | `rfs.close()` also closes the fetcher (`aclose()`, if it has one) on the shared loop | — |
| 13 | Phase 04: `RemoteCache.has_plain`; `begin(version, timeout=None)`, polled by the build in 0.2 s turns so a `waiting` build can be cancelled; `begin` opens a new `Database` instead of closing the one other threads use | `close()` would otherwise wait 30 minutes; R-NF-3 (8 threads opening at once) |
| 14 | Phase 01: `LoopThread.stop()` also shuts the loop's default executor down | Its `to_thread` workers stayed alive |
| 15 | The R-EVT-4 probe waits up to 1 s for each library lock from inside the callback, instead of a non-blocking try | Other threads hold the locks briefly; a lock held by the callback's own thread never comes free, so it is still caught |

Known limits, for phase 06:

- Each `read` or `stream` takes a lease (a file lock) and touches the database:
  measure it.
- `RemoteFileSystem` keeps one lock per materialized path and never prunes
  them.
- A callback that blocks for more than 5 s makes `handle.close()` log a
  warning and return; its daemon thread stays until the callback returns.
- Two over-server tests depend on the rate-limited mock server's timing.

