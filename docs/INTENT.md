# Remote File System: intent and requirements

**Status:** draft. Open decisions are in §8.

## 1. Purpose

A generic registry of remote archives. It downloads an archive once, flattens
it (including archives inside archives, solid or not) into one zstd file per
leaf, and from then on gives any single file back quickly, without knowing in
advance which files a user will want.

Why it transcodes instead of keeping the archive: a typical input is

```
bugreport.7z (.001, .002)      # possibly solid
    android/logcat001.tar.gz   # tar.gz: can only be read from the start
    android/logcat002.tar.gz
    qnx/qnx01.tar.gz
```

Reading one log from it would mean decompressing the 7z block up to the inner
tar.gz, then that tar.gz up to the log, every time. After transcoding, any leaf
is one `.zst` file, decompressed alone.

The first consumer is the `VirtualFileSystem` of IntegratedViewer (IV), through
an adapter that IV's project writes. This library knows nothing of IV. Which
folders a team cares about (such as `android/`) is the caller's configuration,
not this library's.

## 2. Scope

| In | Out |
|---|---|
| Downloading through a fetcher the caller gives | Listing the remote server, URLs, authentication |
| Extracting zip, 7z, tar.gz, tar.xz, multipart, nested | Other formats (rar, ...) in the first version |
| Transcoding leaves to `.zst`; metadata in SQLite | An adapter to IV or any other consumer |
| Giving a leaf back as bytes, a stream, or a plain file | A CLI or service of its own |
| Retention, versions, locks between processes, progress | |

## 3. Terms

| Term | Meaning |
|---|---|
| Remote file | What the caller lists as one file: one archive (all parts together), or one plain file |
| Spec | `RemoteFileSpec`, the caller's description of a remote file (§4) |
| Entry path | Path from the root archive through nested archives, `/` between parts: `android/logcat001.tar.gz/logcat.txt` |
| Part set | The parts of one multipart archive, read as one archive: a spanned zip (`x.z01`, `x.z02`, ..., `x.zip`) or a raw split (`x.7z.001`, `x.7z.002`, ...) |
| Leaf | An entry that is not an archive to extract further. Stored as one `.zst` |
| Plain copy | A leaf decompressed to a normal file on disk, for a consumer that reads files (IV) |

## 4. The spec

```python
@dataclass(frozen=True)
class RemoteFileSpec:
    id: str                       # stable, unique to the remote file
    version: int                  # higher is newer, e.g. "updated at" in seconds
    parts: tuple[Part, ...]       # in order; see R-DL-1
    size_in_bytes: int            # all parts together: sum of the parts' sizes
    prefix: str = ""              # optional folder prefix
    include: tuple[str, ...] = ("**",)  # glob patterns on entry paths
    exclude: tuple[str, ...] = ()
```

- **R-ID-1** `id` is a hash of a stable key the caller makes: the URL of the
  file, or of all parts of a multipart archive, without what changes between
  requests (signature and expiry of a signed URL).
- **R-ID-1a** `Part(ref: str, size: int, name: str | None = None)`: `ref` is
  what the fetcher needs to find the part (a URL, a key), `size` its length in
  bytes, `name` its file name (default: the last segment of `ref`'s path),
  which R-TX-8 uses.
- **R-ID-1b** `parts` is in the order of the archive: `.001`, `.002`, ... for a
  raw split; `.z01`, `.z02`, ..., then `.zip` last for a spanned zip. A helper
  `order_parts(names)` gives that order, since `.zip` sorts first by name.
- **R-ID-2** A plain file that is not an archive is a remote file with one leaf.
- **R-FILTER-1** Only leaves matching `include` and not `exclude` are stored.
  The others are read past and never written. The default stores everything.
  A nested archive is entered if any pattern could match below it.

## 5. Functional requirements

### 5.1 Download

All parts of a remote file are one byte space: part 2 starts at the byte after
the last of part 1. A multipart archive is downloaded and read as one file.

- **R-DL-1** The caller gives a `Fetcher`, whose
  `async fetch(spec, part, offset, length) -> bytes` gives that range of one
  part, with `offset` inside that part. Auth and headers are in it. It tries
  once and raises `FetchError(transient=...)`; the library retries (R-DL-7).
  `HttpFetcher` is the fetcher over HTTP Range requests.
- **R-DL-2** Before fetching, the byte space is cut into chunks of 4 MiB
  (configurable), and the free disk space is checked against `size_in_bytes`.
  Not enough space: the open fails before any fetch.
- **R-DL-3** Each chunk is one file, `download/chunk-<start>-<end>.data`, with
  `start` and `end` the first and last byte in the byte space, zero-padded to
  the same width so names sort in order. A chunk that crosses the end of a
  part is fetched as two ranges and written as one file.
- **R-DL-4** A chunk is written as `.part`, then renamed. A chunk file that
  exists is complete: it is the record of progress, and a resume fetches only
  the chunks that are not there.
- **R-DL-5** 16 workers (configurable) fetch chunks in this order:
  1. a chunk a reader is waiting for (R-DL-6), first
  2. the last chunk, and the first: where zip and 7z keep their index
  3. the rest, from the start up
- **R-DL-6** Transcoding starts as soon as the first chunks are there. It reads
  the chunks as one seekable file; a read of a chunk not yet there moves that
  chunk to the front of the queue and waits for it. No format needs its own
  download order: the reader's waits give it.
- **R-DL-7** A chunk that fails after retries with backoff fails the version,
  with an error that names no local path.
- **R-DL-8** The chunks stay until transcoding of the version is complete, so a
  resumed transcode reads them again instead of fetching them, then are deleted.

### 5.2 Transcode

- **R-TX-1** Formats, at the top and at any depth: zip (ZIP64), 7z (solid or
  not), tar.gz, tar.xz, each whole or as a part set.
- **R-TX-1a** A raw split is the archive cut into pieces: its parts, joined, are
  the archive as it was (§5.1).
- **R-TX-1b** A spanned zip stores each entry's position as a part number and an
  offset inside that part. Its reader adds the start of that part in the joined
  byte space to each offset: `part_start[disk] + offset`. The central
  directory's own offset is translated the same way.
- **R-TX-2** Nested archives are extracted to any depth up to a limit (default
  8); an archive past the limit is stored as a leaf. Every inner archive (zip,
  7z, tar.gz, tar.xz, any part set) is spooled to a temp file, read by a job of
  the pool (R-NF-2), and deleted when done. Spooling tar too keeps one thread
  per reader, and nothing below an encrypted entry is read before its
  `finish` (R-TX-8b).
- **R-TX-2a** Inside an archive, the parts of an inner part set are found by
  name among the entries of the same folder, and read as one archive once all
  of them are spooled. The parts may come in any order in the outer archive.
  Its entry path is the set's name without the part suffix: `logs/x.7z` for
  `logs/x.7z.001`, `.002`; `logs/x.zip` for `logs/x.z01`, ..., `logs/x.zip`.
- **R-TX-2b** A part set with a part missing fails as one entry
  (`EntryFailed(path, "part 3 of logs/x.7z is missing")`); the rest of the
  archive goes on. A spanned zip knows how many parts it has; a raw split is
  taken to end at the first number missing, and a read past its end fails the
  same way.
- **R-TX-2c** An entry that looks like an archive by its name but is not one
  (wrong magic bytes, cannot be opened) is stored as a leaf as it is, with a
  warning in the log.
- **R-TX-3** Each stored leaf is one `.zst` file, zstd level 9 (configurable).
- **R-TX-4** Entry paths are checked: no absolute paths, no `..`, no links out
  of the cache folder.
- **R-TX-5** Archive-level encryption: passwords for zip and 7z come from a
  provider the caller gives:
  `password(spec, entry_path) -> str | None`. A wrong or missing password fails
  that entry (and what is below it), not the whole remote file, where the
  format allows it.
- **R-TX-6** Resume: a leaf whose `.zst` is complete is not written again. The
  archive may be decompressed again from the start to reach the leaves not done.
- **R-TX-7** If resuming fails (damaged database or `.zst`), the version's
  `.zst` files are deleted and transcoding starts again from the chunks.
- **R-TX-8** File-level encryption: any file may be encrypted on its own, with
  a scheme only the caller knows (`logcat01.z01.enc`). That includes a part of
  the remote file and an entry at any depth. The caller gives a
  `FileDecryptor`; the library knows no cipher.
  - `plain_name(name) -> str | None` says whether a file is encrypted, and
    gives its name once decrypted (`logcat01.z01`).
  - `decryption(spec, path) -> Decryption` starts decrypting one file.
    `Decryption.update(bytes) -> bytes` takes ciphertext of any size and gives
    plaintext, and may hold bytes back (such as a trailing tag).
    `Decryption.finish() -> bytes` gives the rest, and raises if the file is
    not authentic. Every scheme gives this.
  - Optional: `random_access(spec, path, ciphertext) ->
    RandomAccessDecryption | None`, for a scheme that can decrypt any range
    (AES-GCM can, being counter mode underneath). The default gives None:
    stream only. Its `size` is the plaintext size, and
    `read(offset, length) -> bytes` gives plaintext that is not verified.
    `ciphertext` is the library's: its `size`, and `read(offset, length)` of
    the downloaded ciphertext, which waits for chunks not yet there. The base
    class gives it to the hook as `read_cipher(offset, length)`.
  - `FileDecryptor`, `Decryption` and `RandomAccessDecryption` are abstract
    base classes the caller subclasses.
- **R-TX-8a** A file is decrypted before anything else is done with it: before
  its format is detected, and before part sets are grouped. Grouping uses
  plain names, so `x.z01.enc`, `x.z02.enc` and `x.zip.enc` are one spanned
  zip. Its entry path uses its plain name.
- **R-TX-8b** Decrypted bytes are trusted only once `finish` has succeeded.
  Nothing taken from an encrypted file completes before that: not a leaf, and
  not a leaf below it. Without random access, an encrypted archive is opened
  only then. With random access (R-TX-8e), it may be read before, but what is
  read from it waits for `finish`.
- **R-TX-8c** A failed decryption fails that file and all below it
  (`EntryFailed`); the rest goes on. A part of the remote file that fails is
  a hole: its bytes are never used, its range reads as an error, and only what
  needs a byte of it fails (each such leaf `EntryFailed`, the part
  `PartFailed`). The remote file then completes with failures. If what fails
  is the archive's index (the last part of a zip or 7z), nothing can be read
  and the version fails.
  - The plaintext size of a failed part is the bytes `update` gave. That is
    exact for a scheme that holds back only a tag (AES-GCM). If `finish`
    would have given more, the parts after it are misplaced, and what is read
    from them fails its archive checks: it fails, it is never stored wrong.
- **R-TX-8d** Without random access, the encrypted parts of the remote file
  are decrypted, in order, as their chunks arrive, into one plaintext file
  that the readers read once all of it is there. Every part is checked, a
  failed one does not stop the others; failed parts are holes (R-TX-8c). The chunks stay as they were
  downloaded. The plaintext file is deleted with the chunks (R-DL-8).
- **R-TX-8e** With random access for every encrypted part, the readers read
  the plaintext straight from the chunks, while they download, and no
  plaintext file is made. Alongside, `update` and `finish` run over each
  encrypted part, in order, to check it. The leaves are written as they come,
  and complete once every part has passed `finish`. If any fails, they are
  deleted, and the remote file is transcoded once more from the chunks on
  disk (nothing is downloaded again), with the failed parts as holes
  (R-TX-8c). Random access is used only for the parts of
  the remote file: an entry inside an archive comes as a stream.

### 5.3 The cache on disk

```
<cache_root>/<prefix>-<id>/
    .rfs-cache.sqlite3            # versions, entries, progress, last access
    .rfs-cache.lock               # the writer lock (R-LOCK-1)
    v<version>.lease              # leases on that version (R-LOCK-4)
    v<version>/
        download/chunk-<start>-<end>.data  # until transcoded (R-DL-8)
        store/<entry path>.zst    # one per leaf
        plain/<entry path>        # plain copies, only those asked for
        spool/spool-<n>           # inner archives being read; deleted after
```

- **R-CACHE-1** `prefix` and `id` are cleaned to be safe as folder names on every
  OS.
- **R-CACHE-2** The database records, for each version: its state, and for
  each entry its path, size, state, and last access; and the entries and parts
  that failed, with their reason. It is the truth about state: a file on disk
  that it does not record as complete is not used.
- **R-CACHE-3** A new version is built in its own folder. The old one keeps
  serving until the new one is complete, then is deleted once no lease holds it.

### 5.4 Retention

- **R-RET-1** A plain copy is deleted when it has not been accessed for 3 days
  (configurable).
- **R-RET-2** A version's `.zst` store, with its plain copies, is deleted when
  the version has not been accessed for 3 days (configurable). There is no size
  quota in the first version; the free-space check of R-DL-2 stands in for it.
- **R-RET-3** Nothing held by a lease (R-API-4) is deleted.
- **R-RET-4** Retention runs on `open` and on an explicit `sweep()`, never in the
  middle of a read.

### 5.5 Opening a remote file

| State in the cache | What happens |
|---|---|
| Nothing, or an older version | Take the lock; download and transcode at once (R-DL-6). Events as it goes |
| This version, complete | Return at once. Every stored leaf is sent as an event, already complete |
| This version, half done | Take the lock; resume the download or the transcode |
| A newer version than the spec | The newer version serves, or `StaleSpec` with `older_spec="error"` (§8.1) |

- **R-OPEN-1** Opening is idempotent: a second open of the same spec, in this
  process or another, joins the one running.

### 5.6 Locks between processes

- **R-LOCK-1** One process at a time downloads or transcodes a remote file.
  Others may read what is complete.
- **R-LOCK-2** The lock is an OS file lock (`flock` on POSIX, `LockFileEx` on
  Windows), which the OS lets go of when its process dies. A waiting process
  gives up after 30 minutes (configurable) with a "busy" error.
- **R-LOCK-3** SQLite runs in WAL mode, so readers do not wait for the writer.
- **R-LOCK-4** A lease (R-API-4) is a shared OS file lock on the version's
  lease file; deleting a version takes it exclusive, without waiting, and
  skips the version if it cannot.

### 5.7 Events

- **R-EVT-1** While a remote file is opened, the caller gets, in order:
  - `Downloading(bytes_done, bytes_total)`, at most a few times a second
  - `EntryAdded(path, size)` when a leaf to store is found
  - `EntryCompleted(path)` when its `.zst` is whole
  - `EntryFailed(path, why)`
  - `PartFailed(name, why)` for a part of the remote file that is not
    authentic (R-TX-8c)
  - `Completed` or `Failed(why)` for the remote file
- **R-EVT-2** For each entry, `EntryAdded` comes before `EntryCompleted` or
  `EntryFailed`.
- **R-EVT-3** No `why` names a path on the local disk.
- **R-EVT-4** Events come as an iterator and as a callback. A callback never
  runs while a lock of the library is held.

### 5.8 Reading a leaf

- **R-API-1** `read(path) -> bytes` and `stream(path)` decompress a stored leaf.
- **R-API-2** `materialize(path)` is a context manager that gives the path of a
  plain copy, making it if it is not there.
- **R-API-3** On a leaf not yet complete, each of these waits for it (optional
  timeout).
- **R-API-4** An open stream or a `materialize` holds a lease on the version.
- **R-API-5** `identity(path)` is unique to this version of the leaf:
  `"<id>@<version>/<path>"`.
- **R-API-6** Each read updates the leaf's and the version's last access.

## 6. Non-functional requirements

- **R-NF-1** Pure Python 3.12+. Every dependency ships binary wheels for
  Windows, macOS (arm64, x86-64) and Linux (x86-64, arm64), and needs no
  system library.
- **R-NF-2** Transcoding uses a thread pool (4 threads, configurable). zlib,
  lzma and zstd work outside the GIL.
- **R-NF-3** One `RemoteFileSystem` is safe to use from many threads.
- **R-NF-4** Memory is bounded whatever the size of an archive or a leaf: leaves
  are streamed into zstd, never read whole.
- **R-NF-5** Logs go to `logging`, logger `remotefilesystem`.
- **R-NF-6** The fetcher and each archive reader are interfaces, so one can be
  replaced (for example by a `7z` subprocess) without changing the public API.

### 6.1 Throughput (to measure)

One worker fetches about 5 MB/s, and 16 together about 20 MB/s: the network is
the limit of one link, not of one connection.

| Stage | Expected | Note |
|---|---|---|
| Download, 16 workers | ~20 MB/s | A 2 GB bug report in about 100 s |
| zstd level 9, 4 threads | well above 20 MB/s | Not the bottleneck |
| A solid 7z (LZMA2) | one thread | May be close to 20 MB/s; measure on a real bug report |
| Transcoding behind the download | ends shortly after the last chunk | Since it reads while downloading (R-DL-6) |

If 20 MB/s is reached with fewer workers, the default goes down: more
connections to the same server then only add load.

## 7. Use by IntegratedViewer (for reference, not built here)

| Here | IV `VirtualFileSystem` |
|---|---|
| `EntryAdded` | `add(name, disk_path, identity)`, pending |
| `EntryCompleted`, then on `on_open`: `materialize` | `complete(name)` once the plain copy is at `disk_path` |
| `EntryFailed` | `fail(name, why)` |
| A version deleted | `remove(name)` |

IV keeps its own parsed cache, so a plain copy deleted after 3 days is only
made again if IV needs to parse the file again.

## 8. Open decisions

1. **A spec older than the cache:** decided in phase 05: the newest complete
   version serves (logged); `Settings.older_spec = "error"` raises `StaleSpec`
   instead.
2. **Later optimizations, not in the first version:**
   - For a non-solid 7z or a zip with a filter, fetch only the byte ranges of
     the matching entries.
   - A priority for a leaf a user waits for.

## 9. Order of work

Each phase has its design in `docs/<NN>_<name>/DESIGN.md` ([AGENT.md](AGENT.md)).

| Phase | What | Requirements | State |
|---|---|---|---|
| 00 | Mock server and fixtures; the worker pool | test support | Done |
| [01](01_download/DESIGN.md) | Download: the spec, chunks on disk, fetching by priority, the chunks as one seekable file | R-ID-1a, R-DL-* | Done |
| [02](02_archive_readers/DESIGN.md) | Archive readers: telling formats apart, zip (with spanned), 7z, tar.gz, tar.xz, part-set names, passwords | R-ID-1b, R-TX-1*, R-TX-5, R-TX-8* | Done |
| [03](03_transcoder/DESIGN.md) | Transcoder: recursion, filter, nested part sets, spooling, `.zst`, failed and fake archives, safe paths | R-FILTER-1, R-TX-2* to R-TX-4, R-TX-8c | Done |
| [04](04_store/DESIGN.md) | Store: SQLite, version folders, file lock, leases, retention, resuming a transcode | R-CACHE-*, R-LOCK-*, R-RET-*, R-TX-6, R-TX-7 | Done |
| [05](05_public_api/DESIGN.md) | Public API: `RemoteFileSystem`, the handle, events, `read`, `stream`, `materialize`, `identity` | R-OPEN-*, R-EVT-*, R-API-* | Done |
| [06](06_measure_harden/DESIGN.md) | Measure and harden: big fixtures, the throughput of §6.1, Windows | R-NF-*, §6.1 | Done |
| [07](07_release/DESIGN.md) | Release: one wheel, tested on every platform, on a GitHub Release | R-NF-1 | Built, first tag next |
