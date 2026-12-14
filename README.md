# Remote File System

A Python library that keeps a local registry of remote archives. It downloads
an archive once, flattens it, including archives nested inside it, into one
zstandard file per leaf, and from then on hands back any single file quickly.

```
bugreport.7z (.001, .002)                 store/
    android/logcat001.tar.gz       →          android/logcat001.tar.gz/logcat.txt.zst
    android/logcat002.tar.gz                  android/logcat002.tar.gz/logcat.txt.zst
    qnx/qnx01.tar.gz                          qnx/qnx01.tar.gz/...zst
```

- Download over HTTP Range requests in 4 MiB chunk files, in parallel, resumable;
  multipart archives are one byte space
- Transcoding starts while downloading: a read of a missing chunk fetches it next
- zip, 7z (solid or not), tar.gz, tar.xz, at any depth; each whole or in parts:
  spanned zip (`.z01` … `.zip`) or raw splits (`.7z.001`, …), also when nested
- One `.zst` per leaf: small on disk, any file decompressed alone
- Optional include/exclude patterns on entry paths
- Plain copies on demand for consumers that read files
- Retention: a version not accessed for 3 days is deleted
- Versions, retention, locks between processes, progress events

Requirements: [docs/INTENT.md](docs/INTENT.md).

## Scope

**In:** downloading through a fetcher the caller gives, extracting, transcoding,
the cache and its retention, and handing a file back.

**Out:** listing and authenticating against the remote server (the caller's
fetcher), and adapters to consumers such as the IntegratedViewer
`VirtualFileSystem`, which live in the consumer's project.

## Usage (target API, not built yet)

```python
from remotefilesystem import Part, RemoteFileSpec, RemoteFileSystem

class MyFetcher:
    def fetch(self, spec, part: int, offset: int, length: int) -> bytes: ...

rfs = RemoteFileSystem(cache_root="~/.cache/rfs", fetcher=MyFetcher())

spec = RemoteFileSpec(
    id="3f9a...", version=1734172800,
    parts=(Part("https://host/bugreport.7z.001", 2_000_000_000),
           Part("https://host/bugreport.7z.002", 345_678_901)),
    size_in_bytes=2_345_678_901,
    include=("android/**",),          # optional; default is everything
)

handle = rfs.open(spec)               # download and transcode, resume, or return at once
for event in handle.events():         # Downloading, EntryAdded, EntryCompleted, EntryFailed, ...
    ...

path = "android/logcat001.tar.gz/logcat.txt"
data = handle.read(path)              # bytes
with handle.materialize(path) as p:   # a plain file on disk, kept while held
    ...
```

## Design

All Python. The heavy work runs in C inside the libraries (zlib, liblzma,
libzstd, SQLite), outside the GIL.

| Part | What it does | Built on |
|---|---|---|
| `Fetcher` | The caller's code: one byte range of one part | caller (e.g. `httpx`) |
| `Downloader` | 4 MiB chunks of the whole byte space by a pool of workers, as `download/chunk-<start>-<end>.data`; a waiting reader's chunk first, then the last and first, then in order | threads |
| `ChunkFile` | The chunks as one seekable file; a read of a missing chunk waits for it | stdlib `io` |
| `ArchiveReader` | One per format: walk the entries, open each as a stream | `zipfile`, `pyzipper`, `tarfile`, `py7zr` |
| `Transcoder` | Walks archives recursively, applies the filter, streams leaves into `.zst` | `zstandard` |
| `Store` | Folders, SQLite metadata, leases, retention | `sqlite3` |
| `RemoteFileSystem` | `open`, events, reading, locks, versions | |

## Development

```sh
uv sync
uv run pytest
```

Python 3.12+. Every dependency must ship binary wheels for Windows, macOS and
Linux; nothing that needs a system library.
