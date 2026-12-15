# Remote File System

`remotefilesystem` is a Python library. It keeps a local registry of remote archives.
It downloads an archive one time and flattens it. This includes archives nested inside it.
It stores each file in one zstandard file. After that, it gives back any single file quickly.

```
bugreport.7z (.001, .002)                 store/
    android/logcat001.tar.gz       →          android/logcat001.tar.gz/logcat.txt.zst
    android/logcat002.tar.gz                  android/logcat002.tar.gz/logcat.txt.zst
    qnx/qnx01.tar.gz                          qnx/qnx01.tar.gz/...zst
```

## Contents

1. [Features](#features)
2. [Scope](#scope)
3. [Installation](#installation)
4. [Terms](#terms)
5. [Quick start](#quick-start)
6. [Fetchers](#fetchers)
7. [Make a RemoteFileSpec](#make-a-remotefilespec)
8. [Open a remote file and get events](#open-a-remote-file-and-get-events)
9. [Read a leaf](#read-a-leaf)
10. [Archive passwords](#archive-passwords)
11. [File-level decryption](#file-level-decryption)
12. [Settings](#settings)
13. [Errors](#errors)
14. [Threads and processes](#threads-and-processes)
15. [The cache on disk, retention and closing](#the-cache-on-disk-retention-and-closing)
16. [Use in an IntegratedViewer adapter](#use-in-an-integratedviewer-adapter)
17. [Examples](#examples)
18. [Design](#design)
19. [Development](#development)

## Features

- The library downloads with HTTP Range requests, in chunk files of 4 MiB, in parallel. A download can resume.
  The parts of a multipart archive are one byte space.
- Transcoding starts while the download runs. A read of a missing chunk fetches that chunk next.
- The library reads zip, 7z (solid or not), tar.gz and tar.xz, at any depth.
  Each format can be whole or in parts: a spanned zip (`.z01` ... `.zip`) or a raw split (`.7z.001`, ...).
  Nested part sets also work.
- Each leaf is one `.zst` file. The files are small, and the library decompresses one file alone.
- Include and exclude patterns select entry paths.
- The library makes plain copies on request, for consumers that read files.
- The library deletes a version that nobody accessed for 3 days.
- The library supports versions, locks between processes, and progress events.

The requirements are in [docs/INTENT.md](docs/INTENT.md).

## Scope

**In scope:**
- Download through a fetcher that the caller gives.
- Extraction and transcoding.
- The cache and its retention.
- Give a file back as bytes, a stream or a plain file.

**Out of scope:**
- A list of the files on the remote server.
- Authentication on the remote server. This is the work of the fetcher of the caller.
- Adapters to consumers, such as the IntegratedViewer `VirtualFileSystem`. These adapters are in the project of the consumer.

## Installation

The library needs Python 3.12 or later. All dependencies have binary wheels, and none needs a system library.
The library runs on Windows, macOS and Linux. The tests run on all three systems (see [Development](#development)).

1. Add the library to your project. Use one of these ways.

   - Install the wheel of a release. Replace `<version>` with the version, for example `0.1.0`:

     ```sh
     uv add "remotefilesystem @ https://github.com/minhle02/remotefs/releases/download/v<version>/remotefilesystem-<version>-py3-none-any.whl"
     ```

   - Install from a tag of the git repository:

     ```sh
     uv add "remotefilesystem @ git+https://github.com/minhle02/remotefs@v0.1.0"
     ```

   - Install from a checkout on your disk. Use this to work on the library at the same time:

     ```sh
     uv add /path/to/RemoteFileSystem
     ```

2. Import the names from the top-level package:

   ```python
   from remotefilesystem import RemoteFileSystem, RemoteFileSpec, Part, HttpFetcher
   ```

To work on the library itself, see [Development](#development).

## Terms

| Term | Meaning |
|---|---|
| Remote file | One item that the caller lists. It is one archive (all parts together) or one plain file. |
| Part | One piece of a remote file, for example `bugreport.7z.001`. All parts together are one byte space. |
| Spec | A `RemoteFileSpec`. It is the description of a remote file by the caller. |
| Version | An integer in the spec. A higher number is newer. For example, use the "updated at" time in seconds. |
| Entry path | The path from the root archive through nested archives, with `/` between the names: `android/logcat001.tar.gz/logcat.txt`. |
| Leaf | An entry that the library does not extract further. The library stores it as one `.zst` file. |
| Plain copy | A leaf that the library decompressed to a normal file on disk. |

A file that is not an archive is a remote file with one leaf. Its entry path is its file name.

## Quick start

```python
import hashlib
import httpx
from remotefilesystem import HttpFetcher, Part, RemoteFileSpec, RemoteFileSystem

url = "https://files.example.com/logs.zip"
size = int(httpx.head(url).headers["Content-Length"])
spec = RemoteFileSpec(
    id=hashlib.sha256(url.encode()).hexdigest(),
    version=1,
    parts=(Part(url, size),),
    size_in_bytes=size,
)

with RemoteFileSystem("~/.cache/rfs", HttpFetcher()) as rfs:
    with rfs.open(spec) as handle:
        outcome = handle.wait()                  # wait until the build ends
        if outcome.completed:
            data = handle.read("app/a.log")      # the bytes of one leaf
```

The server must support HTTP Range requests and answer with `206`.

## Fetchers

A fetcher gives one byte range of one part. The library calls it from its own event loop.
The fetcher tries one time. The library retries a transient failure with backoff.

### HttpFetcher

`HttpFetcher` reads a part with HTTP Range requests. The `ref` of a part is its URL.
The `headers` option is a function `(spec, part_index) -> mapping`. It gives extra headers for each request.

Basic auth:

```python
import base64

token = base64.b64encode(b"user:password").decode()
fetcher = HttpFetcher(headers=lambda spec, part: {"Authorization": f"Basic {token}"})
```

Bearer auth:

```python
fetcher = HttpFetcher(headers=lambda spec, part: {"Authorization": f"Bearer {get_token()}"})
```

The function runs for each request. A token that expires can change between two calls.
The options `timeout` (seconds, default 60) and `max_connections` (default 16) are also available.
`HttpFetcher` follows redirects. It never puts the query of a URL in an error message.

`HttpFetcher` detects a change of the remote file during a download.
It keeps the `ETag` of each part (the `Last-Modified` date, if the `ETag` is weak) and sends it in `If-Range` in the next requests for that part.
The library also saves these values in the download folder, so a resume checks them too.
When the file changes, the server sends the whole new file, or the size is not the same. The fetcher then raises `RemoteChanged`.
A server that gives neither value gets no `If-Range` header.

### A custom fetcher

A custom fetcher is any object with an `async fetch` method. The method must give exactly `length` bytes.
When the fetch fails, raise `FetchError`. Set `transient=True` when a retry can work.

```python
from remotefilesystem import FetchError, RemoteFileSpec

class MyFetcher:
    async def fetch(self, spec: RemoteFileSpec, part: int, offset: int, length: int) -> bytes:
        ref = spec.parts[part].ref              # a URL, a key, or any text that you need
        data = await my_client.get_range(ref, offset, length)   # your own async code
        if data is None:
            raise FetchError("the object does not exist", transient=False)
        return data

    async def aclose(self) -> None:             # optional
        await my_client.close()
```

If the fetcher has an `aclose` method, `rfs.close()` calls it.

A custom fetcher can detect that the remote file changed. In that case, raise `RemoteChanged(part)`.
The library then fails the version and deletes its chunks. The fetcher does not need any other method for this.

## Make a RemoteFileSpec

```python
from remotefilesystem import Part, RemoteFileSpec

spec = RemoteFileSpec(
    id="3f9a...",                       # a stable hash that is unique to the remote file
    version=1734172800,
    parts=(Part("https://host/bugreport.7z.001", 2_000_000_000),
           Part("https://host/bugreport.7z.002", 345_678_901)),
    size_in_bytes=2_345_678_901,        # must be the sum of the part sizes
    include=("android/**",),            # optional
    exclude=("**/*.tmp",),              # optional
)
```

| Field | Rule |
|---|---|
| `id` | Make it a hash of a stable key. Use the URL of the file, or of all parts. Do not include a signature or an expiry time. |
| `version` | A higher number is newer. Use the "updated at" time, or a counter. |
| `parts` | A tuple of `Part(ref, size, name=None)`, in archive order. |
| `size_in_bytes` | The sum of the sizes of the parts. The spec raises `ValueError` when it is different. |
| `prefix` | An optional prefix for the cache folder name. |
| `include`, `exclude` | Glob patterns on entry paths. The default stores everything. |

`Part.ref` is what the fetcher needs to find the part. `Part.size` is the length in bytes.
`Part.name` is the file name. The default is the last segment of the URL path. The library uses the name for file-level decryption.

### Split archives and order_parts

The parts must be in archive order. For a raw split, the order is `.001`, `.002`, and so on.
For a spanned zip, the order is `.z01`, `.z02`, and so on, and `.zip` is last. A normal sort puts `.zip` first.
Use `order_parts` to get the correct order:

```python
from remotefilesystem import Part, RemoteFileSpec, order_parts

sizes = {"x.zip": 900, "x.z01": 5000, "x.z02": 5000}      # name -> size, from your server
names = order_parts(list(sizes))                          # ['x.z01', 'x.z02', 'x.zip']
parts = tuple(Part(f"https://host/dir/{n}", sizes[n]) for n in names)
spec = RemoteFileSpec(id="...", version=1, parts=parts, size_in_bytes=sum(sizes.values()))
```

`order_parts` raises `ValueError` when the names are not exactly one complete set.

### Include and exclude filters

The library stores only the leaves that match `include` and do not match `exclude`.
It reads past the other leaves and does not write them.
The library enters a nested archive only when a pattern can match below it.

```python
include=("android/**", "qnx/*.txt")
exclude=("**/debug/**",)
```

## Open a remote file and get events

`rfs.open(spec)` gives a `Handle`. The call returns at once. It does one of these:
- If the version is complete in the cache, it gives a complete handle.
- If a build of this spec runs in this process, it joins that build.
- Otherwise, it starts a build.

A second `open` of the same spec is safe. It joins the build that runs.

### The iterator

`handle.events()` gives an iterator. It gives the whole story from the start, then the live events, until the last event.

```python
for event in handle.events():
    print(event)
```

### The callback

Use the `on_event` argument for a callback:

```python
handle = rfs.open(spec, on_event=lambda event: print(event))
```

The library calls the callback on a thread of its own. It never holds a lock of the library during a call.
Make sure the callback is thread-safe. Do not block in the callback for a long time.
When the callback raises an error, the library logs it and goes on.
Do not call `handle.close()` from the callback and wait for it. A callback that blocks for more than 5 seconds makes `close` log a warning.

### The order of events

| Event | Meaning |
|---|---|
| `Downloading(bytes_done, bytes_total)` | The progress of the download. A few times a second at most. |
| `EntryAdded(path, size)` | The library found a leaf to store. `size` is `None` when it is not known. |
| `EntryCompleted(path)` | The `.zst` file of the leaf is whole. |
| `EntryFailed(path, why)` | The library cannot store an entry, an inner archive or a part set. |
| `PartFailed(name, why)` | A part of the remote file is not authentic. |
| `Completed()` | The version is complete. This is the last event. |
| `Failed(why)` | The build ended and the version is not complete. This is the last event. |

Rules:
- For each leaf, `EntryAdded` comes before `EntryCompleted` or `EntryFailed`. A failure can come with no `EntryAdded`, for example for a nested encrypted entry.
- `Completed` or `Failed` is always the last event.
- `why` never contains a path on the local disk.
- For a complete version in the cache, the story has `EntryAdded` and `EntryCompleted` for each leaf, then any failures, then `Completed`.
  It has no `Downloading` event.
- `Completed` can come with `EntryFailed` events before it. The remote file then completes with failures.

### Wait and status

- `handle.wait(timeout=None)` waits for the end of the build. It gives `Outcome(completed, why)`. It raises `TimeoutError` when the time ends.
- `handle.status` is one of `queued`, `waiting`, `building`, `complete`, `failed`, `cancelled`.
- `handle.close()` releases the lease of the handle and ends its iterators and callback. The build goes on.
  A handle is also a context manager.

## Read a leaf

All read methods use the entry path.
When the leaf is not stored yet, the method waits for it. The optional `timeout` is in seconds.

| Method | Result |
|---|---|
| `handle.read(path, timeout=None)` | The whole leaf as `bytes`. |
| `handle.stream(path, timeout=None)` | A buffered file, `LeafStream`. It supports forward seeks only. Close it when done. |
| `handle.materialize(path, timeout=None)` | A context manager that gives the `Path` of a plain copy. |
| `handle.identity(path)` | A string `"<id>@<version>/<path>"`. It changes when the version changes. |

```python
data = handle.read("android/logcat001.tar.gz/logcat.txt", timeout=60)

with handle.stream(path) as f:
    first = f.read(1024)

with handle.materialize(path) as plain:     # plain is a pathlib.Path
    parse(plain)                            # the file is safe while the block lasts

key = handle.identity(path)
```

A stream or a `materialize` block holds a lease on the version. The library does not delete the version while the lease lasts.
A `LeafStream` stays valid after `handle.close()`. A plain copy is made one time and then reused.

Timeout and path errors:
- `LeafTimeout` (also a `TimeoutError`): the leaf was not stored within `timeout`.
- `EntryNotFound`: the path is not in this version. The build completed.
- `EntryUnavailable`: the leaf failed, or the build ended before the library stored it. `why` has the reason.
- `LeafDamaged`: the stored file does not decompress. Open the remote file again after you delete the cache folder.

## Archive passwords

Give a `password` function to `RemoteFileSystem`. It gets the spec and the entry path of the encrypted archive or entry.
It gives the password, or `None`.

```python
def password(spec, entry_path: str) -> str | None:
    return "secret" if entry_path.endswith("secure.zip") else None

rfs = RemoteFileSystem(root, fetcher, password=password)
```

A wrong or missing password fails that entry, and what is below it, with `EntryFailed`.
The rest of the remote file goes on, where the format allows it.

## File-level decryption

A file can be encrypted by itself with a scheme that only you know. This is not the password of an archive.
Examples are `bugreport.7z.001.enc` (a part of the remote file) and `inner/log.txt.enc` (an entry at any depth).
The library knows no cipher. Give a `FileDecryptor` to `RemoteFileSystem`:

```python
rfs = RemoteFileSystem(root, fetcher, decryptor=MyDecryptor(key))
```

The library decrypts a file before it does anything else with it.
It uses the plain name for part sets and for the entry path. For example, `x.z01.enc`, `x.z02.enc` and `x.zip.enc` are one spanned zip.

### The classes to write

`FileDecryptor`, `Decryption` and `RandomAccessDecryption` are abstract classes. Subclass them.

| Class and method | What you write |
|---|---|
| `FileDecryptor.plain_name(name)` | Give the name without the encryption suffix, or `None` when the file is not encrypted. |
| `FileDecryptor.decryption(spec, path)` | Give a new `Decryption` for one file. The library can call it from many threads. |
| `Decryption.update(data)` | Take ciphertext of any size, in order. Give plaintext. You can hold bytes back, for example a tag. |
| `Decryption.finish()` | Give the rest of the plaintext. Raise an error when the file is not authentic. |
| `FileDecryptor.random_access(spec, path, ciphertext)` | Optional. Give a `RandomAccessDecryption`, or `None` (the default) for stream only. |
| `RandomAccessDecryption.size` | The size of the plaintext. |
| `RandomAccessDecryption.read(offset, length)` | Give exactly `length` bytes of plaintext. Use `self.read_cipher(offset, length)` to get ciphertext. |

The `ciphertext` argument is a `Ciphertext` object. Import it from `remotefilesystem` if you need it for a type hint.

### Example: AES-GCM

This scheme stores a file as a 12-byte nonce, the ciphertext, and a 16-byte tag.
The code needs `pycryptodomex`.

```python
from Cryptodome.Cipher import AES
from remotefilesystem import Decryption, FileDecryptor, RandomAccessDecryption

NONCE, TAG = 12, 16

class GcmStream(Decryption):
    def __init__(self, key):
        self._key, self._buffer, self._cipher = key, b"", None

    def update(self, data: bytes) -> bytes:
        self._buffer += data
        if self._cipher is None:
            if len(self._buffer) < NONCE:
                return b""
            self._cipher = AES.new(self._key, AES.MODE_GCM, nonce=self._buffer[:NONCE])
            self._buffer = self._buffer[NONCE:]
        ready = self._buffer[:-TAG]                  # hold back the possible tag
        self._buffer = self._buffer[len(ready):]
        return self._cipher.decrypt(ready) if ready else b""

    def finish(self) -> bytes:
        if self._cipher is None or len(self._buffer) != TAG:
            raise ValueError("cut short")
        self._cipher.verify(self._buffer)            # raises when the tag is wrong
        return b""

class GcmRange(RandomAccessDecryption):
    def __init__(self, ciphertext, key):
        super().__init__(ciphertext)
        self._key = key

    @property
    def size(self) -> int:
        return self.ciphertext.size - NONCE - TAG

    def read(self, offset: int, length: int) -> bytes:
        nonce = self.read_cipher(0, NONCE)
        block = offset // 16
        raw = self.read_cipher(NONCE + block * 16, offset + length - block * 16)
        ctr = AES.new(self._key, AES.MODE_CTR, nonce=nonce, initial_value=2 + block)
        return ctr.decrypt(raw)[offset - block * 16:]   # AES-CTR from counter 2 + offset // 16

class GcmDecryptor(FileDecryptor):
    def __init__(self, key):
        self._key = key

    def plain_name(self, name):
        return name[:-4] if name.endswith(".enc") else None

    def decryption(self, spec, path):
        return GcmStream(self._key)

    def random_access(self, spec, path, ciphertext):
        return GcmRange(ciphertext, self._key)       # or return None for stream only
```

A full, working version is in [example/encrypted-files-with-basic-auth](example/encrypted-files-with-basic-auth).

### Stream and random access

- With stream only, the library decrypts the encrypted parts in order, as the chunks arrive.
  It writes one plaintext file. The readers read it when all of it is there.
- With random access, the readers read the plaintext directly from the chunks, while the download runs.
  `update` and `finish` also run over each part, in order, to check it.
  The leaves complete only when every part has passed `finish`.
- The library uses random access only for the parts of the remote file. An entry inside an archive always comes as a stream.
- The plaintext from `RandomAccessDecryption.read` is not verified. Do not use it as trusted data.

### A file or a part that is not authentic

The library trusts decrypted bytes only after `finish` succeeds. Nothing from an encrypted file completes before that.

- A failed entry (a file inside an archive): the library sends `EntryFailed` for that entry and for everything below it.
  The rest of the archive goes on.
- A failed part of the remote file: the library sends `PartFailed` for the part.
  It never uses the bytes of that part. Each leaf that needs a byte of the part gets `EntryFailed`.
  The remote file then completes with failures, and `Completed` is still the last event.
- The index of a zip or a 7z is in its last part. If that part fails, the library cannot read the archive. The build ends with `Failed`.
- A hook that raises any other error becomes a `DecryptError`. The message has the path and the type of the error, never its text.

## Settings

Give a `Settings` object to `RemoteFileSystem(settings=...)`. All values have defaults.

```python
from remotefilesystem import (CacheSettings, DownloadSettings, Settings, TranscodeSettings)

settings = Settings(
    download=DownloadSettings(workers=8, chunk_size=8 * 1024 * 1024),
    transcode=TranscodeSettings(level=9, max_depth=8, workers=4),
    cache=CacheSettings(plain_days=3, version_days=3, lock_timeout=1800),
    max_builds=2,
    older_spec="serve_newer",
)
```

| Setting | Default | Meaning |
|---|---|---|
| `download.chunk_size` | 4 MiB | The size of one chunk file. |
| `download.workers` | 16 | The number of parallel fetches. |
| `download.retries` | 5 | The number of tries after the first, for a transient error. |
| `download.backoff`, `backoff_max` | 0.5 s, 10 s | The wait before the first retry (it doubles), and its limit. |
| `download.free_space_margin` | 64 MiB | Free space that the check keeps as a reserve. |
| `download.progress_interval` | 0.25 s | The shortest time between two progress events. |
| `download.read_timeout` | `None` | How long a read waits for a chunk. `None` means no limit. |
| `transcode.level` | 9 | The zstd level. |
| `transcode.max_depth` | 8 | The depth of nested archives. An archive past the limit is stored as a leaf. |
| `transcode.workers` | 4 | The threads that read archives. |
| `cache.plain_days` | 3 | The days after which an unread plain copy is deleted. |
| `cache.version_days` | 3 | The days after which an unread version is deleted. |
| `cache.lock_timeout` | 1800 | The seconds to wait for the writer lock. After that, `Busy`. |
| `cache.touch_interval` | 60 | The seconds before the library writes the same last-access time again. |
| `max_builds` | 2 | The number of remote files that build at the same time. The others wait. |
| `older_spec` | `"serve_newer"` | What `open` does with a spec that is older than the cache. |
| `sweep_interval` | 3600 | The seconds between two retention sweeps that `open` starts. |

`max_builds` must be at least 1. All downloads share one event loop.

`older_spec` decides what happens when the cache has a complete version that is newer than the spec:
- `"serve_newer"`: the newer version serves the handle. The library logs this. `handle.version` shows the version in use.
- `"error"`: `open` raises `StaleSpec`.

## Errors

All errors that the library raises on purpose have the base class `RemoteFileSystemError`.
No message contains a path on the local disk.

| Error | Meaning | What to do |
|---|---|---|
| `FetchError` | One fetch failed. `transient` tells if a retry can work. | In a fetcher, raise it. The library retries a transient error. |
| `RemoteChanged` | A fetch found that the remote file changed during the download. It is a `FetchError` that is never transient. | The version fails with `why` = "the remote file changed; give a new version". Open a spec with a new `version`. |
| `DownloadFailed` | A chunk failed after all retries, or the download was closed. | Check the server and the network. Open the spec again. The download resumes. |
| `NotEnoughSpace` | The disk does not have room for the download. | Free disk space or change the cache root. |
| `ReadTimeout` | A read waited too long for a chunk (`download.read_timeout`). | Increase the timeout, or check the network. |
| `ArchiveError` | An archive or an entry cannot be read. This is the base of the next five errors. | Read `why`. |
| `NotAnArchive` | The bytes are cut short or the index is damaged. | Check the source file. |
| `WrongPassword` | An archive needs a password and has none, or the password is wrong. | Give a correct `password` function. |
| `MissingPart` | A spanned zip has fewer parts than its end record says. | Add the missing part to the spec. |
| `DecryptError` | A decryption failed: wrong key, not authentic, cut short, or the hook raised. | Check the key and the file. |
| `UnsafePath` | An entry name that can leave the store (absolute, `..`, and so on). | Do not use that archive. |
| `Cancelled` | The caller cancelled the work. | Open the spec again if you still need it. |
| `Busy` | Another process builds this remote file. The wait passed `lock_timeout`. | Try again later. |
| `StaleSpec` | The spec is older than a complete cached version, and `older_spec="error"`. | Make a new spec with the current version. |
| `EntryNotFound` | The leaf is not in this version. | Check the entry path. |
| `EntryUnavailable` | The leaf failed or was not stored before the build ended. | Read `why`. Do not retry the same leaf. |
| `LeafTimeout` | A read waited longer than its `timeout` for the leaf. | Wait longer, or check `handle.status`. |
| `LeafDamaged` | The stored `.zst` file is bad. | Delete the cache folder of the remote file and open again. |
| `Closed` | The `RemoteFileSystem` or the handle is closed. | Open a new one. |

The errors from `ArchiveError` down to `UnsafePath` usually show in events (`EntryFailed`, `PartFailed`, `Failed`) as text in `why`, not as exceptions.

## Threads and processes

- One `RemoteFileSystem` is safe to use from many threads.
- The build runs on threads of the instance. All downloads share one event loop thread.
- The `on_event` callback runs on a thread of its own. Do not touch GUI objects from it.
- A `LeafStream` is a normal buffered file. Use one stream in one thread.
- Many processes can use the same cache root. One process at a time builds a remote file. This uses an OS file lock.
  The OS releases the lock when the process dies.
- A process that waits for the lock more than `cache.lock_timeout` gets `Busy`.
- Other processes can read a version that is complete. A reader does not wait for the writer.
- Two opens of the same spec (in this process or another) join the build that runs. Nothing downloads twice.

## The cache on disk, retention and closing

```
<cache_root>/<prefix>-<id>/
    .rfs-cache.sqlite3            # versions, entries, progress, last access
    .rfs-cache.lock               # the writer lock
    v<version>.lease              # leases on that version
    v<version>/
        download/                 # chunk files, until the transcode is complete
        store/<disk path>.zst     # one file per leaf
        plain/<disk path>         # plain copies, only those that you asked for
        spool/                    # inner archives that the library reads now
```

Rules:
- A new version builds in its own folder. The old version serves until the new one is complete.
- A plain copy that nobody accessed for `plain_days` is deleted.
- A version that nobody accessed for `version_days` is deleted, with its plain copies.
- The library never deletes what a lease holds. An open stream or a `materialize` block holds a lease.
- The disk path is the entry path, with one change on each segment that Windows refuses.
  Such a segment gets a clean name and a hash. Examples are `aux.log`, `a:b.txt`, `x.` and names over 120 characters.
  The rule is the same on all systems, so you can move a cache between machines.
  The database keeps the exact entry path. Events and the API use the exact entry path.
- On Windows, the library uses long paths (`\\?\`) for its own files. `materialize` gives a normal path, without the prefix.
  A program that opens a plain path over 260 characters can fail on Windows. Keep the cache root short.
- On Windows, a program can hold a plain copy open. `materialize` then uses that copy if it is complete.
  If it is not complete, `materialize` raises `EntryUnavailable`.
- A cache of an earlier version of the library (database schema 1) is deleted and built again.
- There is no size limit. The check of free space before a download is the only guard.

Retention runs when you call `open` (on the first open of a process, then once an hour at most) and when you call `rfs.sweep()`.
It never runs in the middle of a read. `rfs.sweep()` runs on the calling thread and gives a `SweepReport`.

Closing:
1. Close each `LeafStream` and each handle when you finish with it.
2. Close the `RemoteFileSystem`. The best way is a `with` block.

`rfs.close()` cancels the builds. Each build can resume the next time. It closes the handles, closes the fetcher (if it has `aclose`)
and stops the threads. It is safe to call it two times. After `close`, `open` raises `Closed`.

## Use in an IntegratedViewer adapter

The library knows nothing about IntegratedViewer. This table shows how an adapter can use the events with a `VirtualFileSystem`.

| Event or call here | IntegratedViewer `VirtualFileSystem` |
|---|---|
| `EntryAdded(path, size)` | `add(name, disk_path, identity)`, pending. Use `handle.identity(path)` for the identity. |
| `EntryCompleted(path)`, then in `on_open`: `handle.materialize(path)` | `complete(name)` when the plain copy is at `disk_path`. |
| `EntryFailed(path, why)` | `fail(name, why)` |
| A version is deleted | `remove(name)` |

IntegratedViewer keeps its own parse cache. The library makes a deleted plain copy again only when IntegratedViewer must parse the file again.

## Examples

Each example is a small client with its own `pyproject.toml`. The examples contain no server code.
The server must support HTTP Range requests (`206` responses).

- [example/simple-http-server](example/simple-http-server): a zip, a 7z, a text file and a binary file over plain HTTP.
- [example/encrypted-files-with-basic-auth](example/encrypted-files-with-basic-auth): `.enc` files in AES-GCM, a nested encrypted entry, and Basic auth.
- [example/encrypted-nested-files-in-multipart-zip-with-basic-auth](example/encrypted-nested-files-in-multipart-zip-with-basic-auth): a raw split 7z and a spanned zip, each one remote file with many parts. Each holds a nested encrypted `.tar.gz` file. The server needs Basic auth.

## Design

All code is Python. The heavy work runs in C inside the libraries (zlib, liblzma, libzstd, SQLite), outside the GIL.

| Part | What it does | Built on |
|---|---|---|
| `Fetcher` | The code of the caller. It gives one byte range of one part. | The caller (for example `httpx`) |
| `Downloader` | It downloads 4 MiB chunks of the whole byte space with a pool of workers. A chunk that a reader waits for comes first, then the last and the first chunk, then the rest in order. | threads |
| `ChunkFile` | The chunks as one seekable file. A read of a missing chunk waits for it. | stdlib `io` |
| `ArchiveReader` | One reader for each format. It walks the entries and opens each one as a stream. | `zipfile`, `pyzipper`, `tarfile`, `py7zr` |
| `Transcoder` | It walks archives recursively, applies the filter, and streams each leaf into a `.zst` file. | `zstandard` |
| `Store` | Folders, SQLite metadata, leases and retention. | `sqlite3` |
| `RemoteFileSystem` | `open`, events, reading, locks and versions. | |

## Development

1. Install the dependencies:

   ```sh
   uv sync
   ```

2. Run the tests:

   ```sh
   uv run pytest
   ```

Every dependency must have binary wheels for Windows, macOS and Linux. Do not add a dependency that needs a system library.
`uv run scripts/check_wheels.py` checks this for Windows x86-64, macOS arm64 and x86-64, and Linux x86-64 and arm64.

Each push runs GitHub Actions (`.github/workflows/ci.yml`).
One job runs the tests and `mypy` on Ubuntu and Windows with Python 3.12 and 3.13, and on macOS with Python 3.13. It also runs `uv sync` in each example folder.
Hosted macOS runners are scarce. Thus there is one macOS job, and it stops after 30 minutes.
Another job runs `scripts/check_wheels.py`.

### Make a release

A tag that starts with `v` makes a GitHub Release. There is no upload to PyPI.

1. Change `version` in `pyproject.toml`. Commit the change.
2. Make the tag. The tag is `v` and the version, for example `v0.1.0`:

   ```sh
   git tag v0.1.0
   git push origin v0.1.0
   ```

3. Wait for the workflow `.github/workflows/release.yml`. It does these steps:
   - It builds the wheel and the sdist one time.
   - It runs `scripts/check_dist.py`. The tag must agree with `version`.
   - It installs the wheel on Ubuntu and Windows with Python 3.12 and 3.13, and on macOS with Python 3.13. It runs the tests on the installed wheel.
   - It makes the release with both files. It marks a version with `a`, `b`, `rc` or `dev` as a pre-release.

If one job fails, the workflow makes no release. To run the workflow again on a tag that exists, use `workflow_dispatch` and give the tag.
To check the files on your computer, run `uv build` and then `uv run scripts/check_dist.py dist --tag v<version>`.

To measure the speed and the memory on a real bug report, see [scripts/bench/README.md](scripts/bench/README.md).
The design of each phase is in `docs/<NN>_<name>/DESIGN.md`.
