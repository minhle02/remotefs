# Phase 01: download — design

**Status:** built: 118 tests, mypy clean. Phase 01 of [INTENT.md §9](../INTENT.md#9-order-of-work).
Requirements: R-ID-1a, R-DL-1 to R-DL-8.

## 1. Summary

Download a remote file, with all its parts as one byte space, into 4 MiB chunk
files, with 16 workers, resumable. Give the chunks to a reader on another
thread as one seekable file, which can be read while the download runs. A
read of a chunk not yet there moves that chunk to the front of the queue.

The archive readers (phase 02) and the transcoder (phase 03) read only through
this file. They never know about chunks, parts or HTTP.

| | As-is | To-be |
|---|---|---|
| The spec | Described in INTENT §4 only | `Part`, `RemoteFileSpec` in `spec.py`, checked when made |
| Fetching | An `httpx.AsyncClient` from `di`, cached: a config dict raises `TypeError`, and a client is reused across event loops | `Fetcher` protocol (async); `HttpFetcher` owns one client for its loop |
| Order of work in the pool | First in, first out | By priority; a queued task can be moved forward by its key |
| Progress on disk | None | `download/chunk-<start>-<end>.data`; a file that is there and has the right size is done |
| Retries | None | Transient errors retried with backoff; permanent ones fail the download at once |
| Reading | None | `ChunkFile`: a blocking, seekable file over the chunks, for reader threads |
| Threads | Only async code | One event loop thread runs the download; readers block on their own threads |
| Logging | The package logger prints to stdout at DEBUG | `NullHandler`; the program that uses the library sets up logging |

### 1.1 Philosophy

- One byte space for all parts; part boundaries are visible only to the fetcher.
- Files on disk are the only record of download progress.
- Write to a temporary name, then rename.
- Async inside, blocking outside: the event loop runs on one thread of its own.
- One HTTP client per event loop, shared by all workers.
- The library retries; the fetcher only reports what went wrong and whether it is transient.
- Bounded memory: at most one chunk in memory for each worker.
- No local path in an error message.
- A library does not configure logging.
- Fakes in unit tests; the mock server in integration tests.

## 2. High-level design

```mermaid
sequenceDiagram
    participant R as Reader thread (phase 02/03, tests)
    participant S as DownloadSession
    participant L as LoopThread
    participant D as Downloader
    participant P as TaskPool
    participant F as Fetcher
    participant C as ChunkStore

    R->>S: start(spec, folder, fetcher)
    S->>L: run(downloader.run())
    D->>C: scan(): chunks already there
    D->>P: submit each missing chunk: last and first ahead, then in order
    loop 16 workers
        P->>F: fetch(spec, part, offset, length), one or two ranges
        F-->>P: bytes
        P->>C: write .part, rename
        P-->>D: chunk done: resolve its future, progress
    end
    R->>S: open() gives a ChunkFile
    R->>S: read(offset, n) on the ChunkFile
    alt chunk on disk
        S->>C: read
    else not yet
        S->>L: want(index)
        L->>D: want(index)
        D->>P: reprioritize(index, WANTED)
        D-->>R: chunk done, then read
    end
    R->>S: wait() until all chunks are there, or raise
```

## 3. Low-level design

```mermaid
classDiagram
    class Part { <<frozen>> +ref: str +size: int }
    class RemoteFileSpec {
        <<frozen>>
        +id: str +version: int +parts: tuple~Part~ +size_in_bytes: int
        +prefix: str +include: tuple~str~ +exclude: tuple~str~
    }
    class Chunk { <<frozen>> +index +start +end +length }
    class ChunkPlan {
        +ChunkPlan(spec, chunk_size)
        +chunks: list~Chunk~
        +chunk_at(offset) Chunk
        +ranges(chunk) list~PartRange~
        +file_name(chunk) str
    }
    class Fetcher { <<protocol>> +fetch(spec, part, offset, length) bytes }
    class HttpFetcher {
        +HttpFetcher(headers=None, timeout=60, max_connections=16)
        +fetch(...) bytes
        +aclose()
    }
    class FetchError { +transient: bool }
    class ChunkStore {
        +ChunkStore(folder, plan)
        +scan() set~int~
        +has(index) bool
        +write(chunk, data)
        +read(chunk, offset, n) bytes
        +delete_all()
    }
    class Downloader {
        +Downloader(spec, store, fetcher, settings, on_progress)
        +run()
        +want(index)
        +close()
    }
    class DownloadSettings { +chunk_size=4MiB +workers=16 +retries=5 +backoff=0.5..10s +free_space_margin=64MiB }
    class LoopThread { +run(coro) concurrent.Future +call(coro) result +stop() }
    class ChunkFile { <<io.RawIOBase>> +readinto(b) +seek(pos, whence) +tell() }
    class DownloadSession {
        +DownloadSession(spec, folder, fetcher, settings, loop, on_progress)
        +start()
        +open() BufferedReader
        +wait(timeout)
        +close()
    }
    class TaskPool { +submit(fn, ...) +submit_keyed(key, priority, fn, ...) +reprioritize(key, priority) bool +stop() }

    RemoteFileSpec --> Part
    ChunkPlan --> RemoteFileSpec
    ChunkPlan --> Chunk
    HttpFetcher ..|> Fetcher
    HttpFetcher ..> FetchError
    Downloader --> ChunkStore
    Downloader --> Fetcher
    Downloader --> TaskPool
    ChunkStore --> ChunkPlan
    ChunkFile --> ChunkStore
    DownloadSession --> Downloader
    DownloadSession --> LoopThread
    DownloadSession ..> ChunkFile
```

- **`ChunkPlan`** cuts `[0, size_in_bytes)` into chunks of `chunk_size`; the last
  one may be shorter. `ranges(chunk)` maps a chunk onto the parts: one
  `PartRange(part, offset, length)`, or more where it crosses a part's end.
  `file_name` is `chunk-<start>-<end>.data`, zero-padded to the digits of
  `size_in_bytes - 1`, with `end` inclusive.
- **`Fetcher.fetch`** is a coroutine. It gives exactly `length` bytes or raises
  `FetchError`.
- **`HttpFetcher`** maps the part to `spec.parts[part].ref` and sends
  `Range: bytes=<offset>-<offset+length-1>`. Its client is made on first use,
  in the loop that uses it. The results map to errors as follows:
  - Transport errors, a dropped body, 408, 429 and 5xx are transient.
  - Other 4xx are not transient.
  - A 200 where a 206 was asked for (the server ignores ranges), or the wrong
    `Content-Range` or length, is transient.
  - `headers(spec, part)` adds the caller's auth headers.
- **`ChunkStore`** writes `<name>.part` and then calls `os.replace`, which is
  atomic on POSIX and Windows. `scan()` deletes `.part` files, and any chunk
  whose size is wrong (a crash after the rename, before the data reached the
  disk), and gives the indices that are left. `read` keeps a few file handles
  open, least recently used first out.
- **`TaskPool` / scheduler**: the queue is a heap of
  `(priority, sequence, task)`, so equal priorities stay first in, first out,
  and the existing `submit` keeps its behaviour with priority 0.
  - `submit_keyed` records a key.
  - `reprioritize(key, p)` pushes the task again with `p` and marks the old
    entry dead, if `p` is sooner. It gives False if the task has already
    started or is done.
  - `next_task` skips dead entries and tasks whose future is done.
- **`Downloader`**:
  - **Priorities:** `WANTED = (0,)`, `INDEX = (1, i)` for the last and the
    first chunk, `ORDER = (2, i)` for the rest.
  - It keeps one `asyncio.Future` for each chunk.
  - **Failure:** the first chunk that fails for good stops the pool, sets
    `DownloadFailed` on every future that is not done, and `run()` raises it.
  - **Progress:** `on_progress(bytes_done, bytes_total)` at most every 250 ms,
    and once at the end. It is called on the loop thread with no lock held.
- **`LoopThread`**: one daemon thread with its own event loop. `run` is
  `asyncio.run_coroutine_threadsafe`, and `call` waits for its result. Phase
  05 shares one loop between all sessions.
- **`ChunkFile`**: `readinto` reads from the chunk at the current position up
  to that chunk's end. A missing chunk blocks on `wait_for(index)` (the
  session's `want`), with the session's timeout. `open()` wraps it in an
  `io.BufferedReader`, whose `read(n)` loops until it has `n` bytes or reaches
  the end, which is what `zipfile`, `tarfile` and `py7zr` expect. One
  `ChunkFile` belongs to one reader thread; several may read at once.
- **Free space**: before the first fetch, the free space of the folder must be
  at least `remaining_bytes + free_space_margin`. Otherwise `NotEnoughSpace` is
  raised and nothing is fetched. `disk_usage` is a parameter, so a test can
  pass a fake.

### 3.1 Errors (`errors.py`)

| Error | When |
|---|---|
| `RemoteFileSystemError` | The base of all the errors below |
| `FetchError(transient)` | One fetch did not give its bytes |
| `DownloadFailed(chunk, why)` | A chunk failed for good, or after its last retry, or the download was closed (`chunk` None). Its text has the chunk index and the fetcher's reason: `HttpFetcher` gives the URL without its query (which may hold a signature) and the byte range. No local path: an `OSError` gives only its `strerror` |
| `NotEnoughSpace(needed, free)` | Before the first fetch |
| `ReadTimeout` | A `ChunkFile` read waited longer than the timeout |

## 4. Pseudo code

```python
# Downloader (on the loop thread)
async def run():
    done = store.scan()
    check_free_space(remaining = sum(c.length for c in plan.chunks if c.index not in done))
    for c in plan.chunks:
        futures[c.index] = loop.create_future()
        if c.index in done: futures[c.index].set_result(None); continue
        priority = INDEX(c.index) if c.index in (0, last) else ORDER(c.index)
        await pool.submit_keyed(c.index, priority, fetch_chunk, c)
    try:
        await asyncio.gather(*futures.values())
    finally:
        await pool.stop()

async def fetch_chunk(c):
    for attempt in range(settings.retries + 1):
        try:
            data = b"".join([await fetcher.fetch(spec, r.part, r.offset, r.length)
                             for r in plan.ranges(c)])
            if len(data) != c.length: raise FetchError("short body", transient=True)
            await asyncio.to_thread(store.write, c, data)
            futures[c.index].set_result(None); report_progress(c.length)
            return
        except FetchError as e:
            if not e.transient or attempt == settings.retries:
                fail(DownloadFailed(c, e)); return
            await asyncio.sleep(min(settings.backoff_max, settings.backoff * 2**attempt) * jitter())

async def want(index):
    if not futures[index].done():
        pool.reprioritize(index, WANTED)
    await asyncio.shield(futures[index])     # raises DownloadFailed if it failed

def fail(error):
    for f in futures.values(): f.done() or f.set_exception(error)
    pool.stop() in a task                     # cancels the fetches still running

# ChunkFile (on a reader thread)
def readinto(buffer):
    if position >= size: return 0
    c = plan.chunk_at(position)
    if not store.has(c.index):
        wait_for(c.index)                     # loop.call(downloader.want(c.index), timeout)
    data = store.read(c, position - c.start, min(len(buffer), c.end + 1 - position))
    buffer[:len(data)] = data; position += len(data)
    return len(data)

# DownloadSession (the blocking face)
def start():  future = loop.run(downloader.run())
def open():   return io.BufferedReader(ChunkFile(plan, store, wait_for), buffer_size=1 MiB)
def wait(timeout=None): future.result(timeout)          # raises DownloadFailed, NotEnoughSpace
def close():  loop.call(downloader.close()); fetcher.aclose()  # .part files are left; scan() removes them
```

## 5. Files to change

| File | Change |
|---|---|
| `src/remotefilesystem/spec.py` | New: `Part`, `RemoteFileSpec`. Checks that there is at least one part, that sizes are ≥ 0, and that `size_in_bytes == sum(part sizes)` |
| `src/remotefilesystem/errors.py` | New: the errors of §3.1 |
| `src/remotefilesystem/_loop.py` | New: `LoopThread` |
| `src/remotefilesystem/download/__init__.py` | New: exports `ChunkPlan`, `ChunkStore`, `Fetcher`, `HttpFetcher`, `Downloader`, `DownloadSettings`, `DownloadSession` |
| `src/remotefilesystem/download/_plan.py` | New: `Chunk`, `PartRange`, `ChunkPlan` |
| `src/remotefilesystem/download/_store.py` | New: `ChunkStore` |
| `src/remotefilesystem/download/_fetcher.py` | New: `Fetcher` protocol, `HttpFetcher` |
| `src/remotefilesystem/download/_downloader.py` | New: `DownloadSettings`, `Downloader` |
| `src/remotefilesystem/download/_chunkfile.py` | New: `ChunkFile` |
| `src/remotefilesystem/download/_session.py` | New: `DownloadSession` |
| `src/remotefilesystem/workers/_scheduler.py` | The queue becomes a heap with priorities and keys; `reprioritize`. `add_task(task, priority=0, key=None)` |
| `src/remotefilesystem/workers/_taskpool.py` | `submit_keyed`, `reprioritize`. `submit` unchanged |
| `src/remotefilesystem/di/_httpx.py` | `@cache` removed: a client belongs to one event loop, and a config dict cannot be a cache key. Or the file is deleted, if `HttpFetcher` is its only user |
| `src/remotefilesystem/di/_logger.py` | The package logger gets a `NullHandler`, with no level and no stdout handler |
| `src/remotefilesystem/__init__.py` | Exports `Part`, `RemoteFileSpec`, the errors. `main` removed, and `[project.scripts]` with it (no CLI, INTENT §2) |
| `pyproject.toml` | `[project.scripts]` removed |
| `docs/INTENT.md` | R-DL-1: `fetch` is a coroutine |
| `tests/fakes.py` | New: `FakeFetcher`: bytes in memory; can fail the next n calls (transient or not), give a short body, or wait on an event; records each call |
| `tests/test_plan.py` | New |
| `tests/test_store.py` | New |
| `tests/test_workers.py` | Cases for priorities and `reprioritize` |
| `tests/test_fetcher.py` | New: `HttpFetcher` against the mock server |
| `tests/test_downloader.py` | New |
| `tests/test_chunkfile.py` | New |
| `tests/test_session.py` | New: integration with the mock server and real archive readers |

## 6. Verification

| Test | With | What it checks |
|---|---|---|
| `test_plan` | none | Chunks cover the byte space exactly. The last chunk is shorter. `chunk_at` at each edge. `ranges` of a chunk across one, two and three parts (a part smaller than a chunk). `file_name` padding and sort order. A spec with no parts, or with a size that does not add up, is refused |
| `test_store` | temp folder | Write, then `has` and `read`. `scan` keeps good chunks and deletes `.part` files and chunks of the wrong size. A crash between write and rename leaves no chunk |
| `test_workers` | none | Lower priorities run first. Equal ones run first in, first out. `reprioritize` moves a queued task ahead, and gives False for a running or done one. A dead entry never runs twice. The existing cases still pass |
| `test_fetcher` | mock server | 206 bytes. 404 is a permanent `FetchError`; 503 and a dropped body are transient. Bearer headers are sent. The query string of a signed URL is kept. One client serves 16 fetches at once |
| `test_downloader` | `FakeFetcher`, temp folder | All chunks are written and match the bytes. The last and first are fetched before the others. A `want` moves a chunk ahead of the queue. Transient failures are retried, then succeed. A permanent failure, or the last retry, raises `DownloadFailed` and stops the other workers. A resume fetches only the missing chunks. `NotEnoughSpace` comes before any fetch (fake `disk_usage`). Progress is throttled and ends at `bytes_total` |
| `test_chunkfile` | `FakeFetcher` | `read`, `seek` (all three `whence`s), `tell` and the end of the file. A read across chunk and part boundaries. A read of a missing chunk blocks, then returns once it arrives. `ReadTimeout`. A failed download raises `DownloadFailed` in the reader |
| `test_session` | mock server, fixtures | `bugreport-7z-split` (3 parts, small chunks) downloads; the joined chunks match the parts' SHA-256. `py7zr` and `tarfile` list and read the archive through `open()` while the download runs, and the mock's stats show chunks fetched out of order. With `drop_rate=0.3` and `fail_rate=0.2` (seeded) it still completes. A second session on the same folder fetches nothing. A session closed halfway, then started again, fetches only what is missing |

No browser is needed.

## 7. Left for later phases

- Validating a part's `ETag` across fetches, to notice a remote file that
  changed during a download.
- Deleting the chunks after transcoding (R-DL-8): the store calls `delete_all`
  in phase 04.
- The lock between processes on the folder (R-LOCK-*): phase 04. Until then
  one session per folder.
