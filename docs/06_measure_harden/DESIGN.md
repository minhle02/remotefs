# Phase 06: measure and harden — design

**Status:** built. CI passes on Windows and Ubuntu (Python 3.12 and 3.13); on macOS, 779 tests pass locally (4 Windows-only skipped). mypy is clean on darwin and win32; wheels checked. See §8. Phase 06 of [INTENT.md §9](../INTENT.md#9-order-of-work).
Requirements: R-NF-1 (platforms and wheels), INTENT §6.1 (measured once, on a
real bug report), and two limits left by earlier phases: Windows (phase 04 §7)
and a remote file that changes (phase 01 §7). The rest of the earlier limits
are in §7, as a backlog.

## 1. Summary

Three things:

1. **Windows, tested by GitHub Actions.** Make the store work on Windows: names
   Windows refuses, paths over 260 characters, files open in another process,
   and the `LockFileEx` half of `FileLock`, which has never run. A CI workflow
   runs the suite on Linux, macOS and Windows on every push. A wheel check
   proves R-NF-1 for every platform.
2. **One real measurement.** A small script opens one remote file, real or a
   fixture behind the mock server, and reports the timings and the memory of
   INTENT §6.1. The user runs it on a real bug report.
3. **A remote file that changes.** Later range requests carry the part's first
   `ETag` or `Last-Modified` in `If-Range`; a full answer instead of a range
   means the file changed, and the version fails instead of mixing old and new
   bytes.

| | As-is | To-be |
|---|---|---|
| Platforms | Tested on macOS only | CI on `ubuntu-latest`, `macos-latest`, `windows-latest`, Python 3.12 and 3.13, on every push |
| Wheels (R-NF-1) | Not checked | `scripts/check_wheels.py`: every dependency has a wheel for Windows x86-64, macOS arm64 and x86-64, Linux x86-64 and arm64 |
| Windows names | `aux.log`, `a:b.txt`, `x.` fail with `OSError` per entry | A portable disk name for each segment that is not; the database keeps the exact path (schema 2) |
| Windows long paths | Fail past 260 characters | `\\?\` paths for every file the store touches |
| Windows open files | Replacing a plain copy that IV holds open fails | A complete plain copy that is open elsewhere is used as it is |
| Windows file lock | Written, never run | Run by `test_oslock` on the Windows runner |
| Throughput of INTENT §6.1 | Guessed | `scripts/bench/measure.py`: download time, first leaf, end of transcode after the last chunk, peak memory; run by the user on a real bug report; results in `RESULTS.md` |
| Remote file changed | Old and new bytes can mix, above all on a resume days later | `If-Range` with the first validator, also kept on disk; a `200` means changed: `RemoteChanged`, the version fails, its chunks are deleted |

### 1.1 Philosophy

- One rule for names on every OS; the database keeps the truth.
- Test on the platform, not on a guess of it: CI runs the real Windows.
- Measure the pipeline as the user runs it, once, on real data.
- Decide what a number means before taking it.
- A changed remote file is a new version, never a mix.
- Every fix comes with the test that failed without it.
- No new run-time dependency.

## 2. High-level design

```mermaid
flowchart LR
    P[git push] --> GA[GitHub Actions]
    GA --> L[ubuntu-latest]
    GA --> M[macos-latest]
    GA --> W[windows-latest]
    L --> T[uv sync, pytest, mypy, examples uv sync]
    M --> T
    W --> T
    L --> WH[check_wheels.py: five platforms]
```

```mermaid
sequenceDiagram
    participant DL as Downloader
    participant HF as HttpFetcher
    participant S as Server

    DL->>HF: fetch(part, first range)
    HF->>S: GET, Range
    S-->>HF: 206, ETag or Last-Modified
    HF->>DL: bytes, and the validator (kept in validators.json)
    DL->>HF: fetch(part, a later range), maybe after a resume
    HF->>S: GET, Range, If-Range: validator
    alt unchanged
        S-->>HF: 206
        HF-->>DL: bytes
    else changed
        S-->>HF: 200 (the whole new file)
        HF-->>DL: RemoteChanged
        DL->>DL: version fails, chunks and validators.json deleted
    end
```

## 3. Low-level design

### 3.1 Disk names (`cache/_names.py`, `cache/_db.py`, `cache/_build.py`, `cache/_context.py`, `cache/_remote.py`)

The same rule on every OS, so a cache moves between machines:

- `portable(segment) -> bool`: False when the segment has any of
  `< > : " | ? * \` or a control character; ends with `.` or a space; is a
  Windows device name (`CON`, `PRN`, `AUX`, `NUL`, `COM1`–`COM9`,
  `LPT1`–`LPT9`), with or without an extension, case ignored; or is longer
  than 120 characters.
- `disk_segment(segment)`: the segment if portable, else `clean_name(segment)`
  (phase 04 §3.1: cleaned, then `~` and 8 hex digits of its SHA-256).
- `disk_path(entry_path)`: `disk_segment` of each segment, joined with `/`.
- `entries.disk_path` (new column). The schema becomes 2; phase 04 treats a
  schema-1 database as damaged and rebuilds it (no user has a cache yet).
- `DbLeafStore`, `leaf_path`, `plain_path`, resume and retention use
  `store/<disk_path>.zst` and `plain/<disk_path>`. Events and the API keep the
  exact entry path.
- Two entry paths with one disk path (case aside, which phase 03 already
  refuses): the hash makes it unlikely; if it happens, the second fails as
  phase 03's duplicate rule does.

### 3.2 Long paths (`cache/_names.py`)

- `long_path(path) -> Path`: on Windows, `\\?\` + the absolute path, with `\`;
  elsewhere `path` as it is.
- Every `open`, `os.replace`, `unlink`, `rmtree`, `mkdir`, `scandir` and
  `stat` of the version folder (download, spool, store, plain) goes through
  it, in `cache/`, `download/_store.py`, `transcode/_store.py` (the
  `FolderStore` used by tests) and the transcoder's spools.
- What the API returns (`materialize`) is the normal path, without `\\?\`:
  IV opens it. A plain path over 260 characters is then the consumer's
  limit; the README says so.

### 3.3 Open files on Windows (`_handle.py`)

- `materialize`, when `os.replace` to `plain/<path>` raises
  `PermissionError` (IV has the old copy open): if the database records the
  copy (`plain_access` set) and its size is the leaf's size, use it, and
  delete the new `.part`; else `EntryUnavailable(path, "the plain copy is in
  use")`.
- Deleting a version with a file open: phase 04 already keeps it `deleting`
  and retries at the next sweep. A test now runs this on Windows.

### 3.4 Remote file changed (`download/_fetcher.py`, `download/_downloader.py`, `errors.py`)

- `HttpFetcher` keeps, for each `(spec.id, part index)`, the validator of its
  first `206`: the `ETag` if it is strong (no `W/`), else `Last-Modified`.
  Later requests for that part send `If-Range: <validator>`.
- `HttpFetcher(on_validator=...)` tells the downloader each new validator;
  the downloader writes them to `download/validators.json` (written whole,
  then renamed) and gives them back to the fetcher at start, so a resume days
  later sends them too. A custom `Fetcher` without this keeps working: the
  downloader checks with `hasattr`.
- `RemoteChanged(part)`, a `FetchError` that is not transient, when:
  - a request with `If-Range` gets `200`;
  - the total in `Content-Range` is not the part's size.
- `Downloader`: on `RemoteChanged`, `DownloadFailed(chunk, "the remote file
  changed; give a new version")`, and the chunks and `validators.json` are
  deleted. The build fails (phase 05); the next open of a new version starts
  clean.
- A server with neither validator: no `If-Range`, as today (logged once, at
  debug).

### 3.5 CI and wheels (`.github/workflows/ci.yml`, `scripts/check_wheels.py`)

- Triggers: `push`, `pull_request`, `workflow_dispatch`.
- Matrix: `ubuntu-latest`, `macos-latest`, `windows-latest` × Python 3.12,
  3.13; `fail-fast: false`.
- Steps: checkout; `astral-sh/setup-uv`; `uv sync --python ${{ matrix.python }}`;
  `uv run pytest -q`; `uv run mypy src tests`; for each example folder, `uv
  sync` (it builds; it does not run, as there is no server).
- One more job on `ubuntu-latest`: `uv run scripts/check_wheels.py`. For each
  target (`x86_64-pc-windows-msvc`, `aarch64-apple-darwin`,
  `x86_64-apple-darwin`, `x86_64-unknown-linux-gnu`,
  `aarch64-unknown-linux-gnu`): `uv pip compile pyproject.toml
  --python-platform <target> --python-version 3.12 --only-binary :all:`. A
  failure names the dependency and the target.
- Tests that cannot run on a platform are skipped with a reason, never
  removed: for example a POSIX-only permission test on Windows.
- The pytest timeout of the cross-process tests is raised on Windows, where a
  spawned process starts more slowly.

### 3.6 One real measurement (`scripts/bench/measure.py`)

```
uv run scripts/bench/measure.py --part URL [--part URL ...] [--header 'Authorization: ...']
                                [--cache DIR] [--include GLOB ...] [--key HEX]
uv run scripts/bench/measure.py --fixture bugreport-7z-split --rate 5MB --total-rate 20MB
```

- With `--part`: HEAD for each size, `order_parts`, one spec, a fresh cache
  folder; with `--fixture`: the mock server, rate-shaped as INTENT §6.1.
- It opens the remote file with `RemoteFileSystem` and records, from the
  events and a sampler thread:

| # | Measure | Target | If missed |
|---|---|---|---|
| M1 | Download rate: `bytes_total` / time of the last `Downloading` | ≥ 18 MB/s on the real network | Run again with `workers` 4 and 8; record the best; lower the default if it is within 5 % |
| M2 | First leaf: time to the first `EntryCompleted` | Recorded | — |
| M3 | Tail: time from the last chunk to `Completed` | ≤ 10 s | A follow-up: profile the build; for a solid 7z, a `7z` subprocess reader (R-NF-6) |
| M4 | Peak memory: RSS sampled every 0.2 s (`resource` on POSIX, `psutil`-free: `GetProcessMemoryInfo` via `ctypes` on Windows), minus the start | ≤ 300 MiB | A follow-up: find the holder with `tracemalloc` |
| M5 | Store size: the `.zst` total and the leaf total | Recorded | — |

- The output is one Markdown block, which the user pastes into
  `docs/06_measure_harden/RESULTS.md`: date, machine, Python, the remote file
  (its size and kind, no URL), M1 to M5, pass or fail.
- The implementer runs it once with `--fixture` to prove it works and to fill
  the first section of `RESULTS.md`. The user runs it on a real bug report.

## 4. Pseudo code

```python
# disk names
def portable(segment):
    if len(segment) > 120 or segment.endswith((".", " ")): return False
    if any(c in '<>:"|?*\\' or ord(c) < 32 for c in segment): return False
    return segment.split(".")[0].upper() not in DEVICE_NAMES

def disk_path(entry_path):
    return "/".join(s if portable(s) else clean_name(s) for s in entry_path.split("/"))

def long_path(path):
    if sys.platform != "win32": return path
    text = str(Path(path).absolute()).replace("/", "\\")
    return Path(text if text.startswith("\\\\?\\") else "\\\\?\\" + text)

# HttpFetcher.fetch with validators
async def fetch(spec, part, offset, length):
    key = (spec.id, part)
    headers = {"Range": f"bytes={offset}-{offset + length - 1}"}
    if (validator := self._validators.get(key)):
        headers["If-Range"] = validator
    response = await client.get(url, headers=headers)
    if response.status_code == 200 and "If-Range" in headers:
        raise RemoteChanged(part)
    check 206; the total of Content-Range must equal the part's size, else RemoteChanged(part)
    if key not in self._validators and (v := strong_etag(response) or response.headers.get("Last-Modified")):
        self._validators[key] = v
        if self._on_validator: self._on_validator(part, v)
    return response.content

# Handle.materialize, the replace step
try:
    os.replace(long_path(part), long_path(target))
except PermissionError:
    long_path(part).unlink(missing_ok=True)
    if remote.has_plain(version, path) and target.stat().st_size == leaf_size:
        pass                                    # the open copy is complete: use it
    else:
        raise EntryUnavailable(path, "the plain copy is in use") from None
```

## 5. Files to change

| File | Change |
|---|---|
| `src/remotefilesystem/cache/_names.py` | `portable`, `disk_segment`, `disk_path`, `long_path` |
| `src/remotefilesystem/cache/_db.py` | schema 2: `entries.disk_path` |
| `src/remotefilesystem/cache/_build.py`, `_context.py`, `_remote.py`, `_retention.py` | disk paths and `long_path` |
| `src/remotefilesystem/download/_store.py`, `transcode/_store.py`, `transcode/_context.py` | `long_path` for chunks, `FolderStore` and spools |
| `src/remotefilesystem/_handle.py` | `materialize` with an open target |
| `src/remotefilesystem/errors.py` | `RemoteChanged(FetchError)` |
| `src/remotefilesystem/download/_fetcher.py` | validators, `If-Range`, `on_validator` |
| `src/remotefilesystem/download/_downloader.py` | `validators.json`; `RemoteChanged` fails the version and deletes the chunks |
| `scripts/mock-server/mock_server.py` | a way for a test to replace a file under the server (`/_settings` or a method of `MockServer`); `ETag` and `Last-Modified` if not there yet |
| `.github/workflows/ci.yml` (new) | §3.5 |
| `scripts/check_wheels.py` (new) | §3.5 |
| `scripts/bench/measure.py` (new), `scripts/bench/README.md` (new, ASD-STE100) | §3.6 |
| `docs/06_measure_harden/RESULTS.md` (new) | the fixture run; a section for the user's real run |
| `README.md` | the CI badge line, the platforms, `RemoteChanged` in the error table, the 260-character note for plain paths (ASD-STE100) |
| `tests/…` | §6 |

## 6. Verification

| Test | With | Checks |
|---|---|---|
| `test_names` (more) | — | each non-portable form of §3.1 cleaned (`a:b.txt`, `x.`, `x `, `aux.log`, `Com1`, a tab, 121 characters); a portable segment unchanged; `disk_path` stable; `long_path` prefixes on Windows only (`sys.platform` patched for the logic; real on the Windows runner) |
| `test_build` (more) | real files | leaves named `aux.log`, `a:b.txt`, `x.` and a 300-character path are stored and read back by their exact entry paths; resume and retention find them; a schema-1 database is rebuilt |
| `test_handle` (more) | fake `os.replace` | a `PermissionError` on replace: the recorded, complete copy is used and no `.part` is left; not recorded: `EntryUnavailable`. On the Windows runner, the same with the file really open |
| `test_retention` (more) | Windows runner | a version with a leaf open in this process stays `deleting`, and goes at the sweep after the file closes |
| `test_oslock` | Windows runner | the whole file, unchanged, on `LockFileEx` |
| `test_fetcher` (more) | mock server | the first `206` keeps a strong `ETag`; later requests carry `If-Range`; a weak `ETag` falls back to `Last-Modified`; with neither, no `If-Range`; the file replaced under the server half way: `RemoteChanged`; a `Content-Range` total that changed: `RemoteChanged` |
| `test_downloader` (more) | `FakeFetcher` | `RemoteChanged` fails the version and deletes the chunks and `validators.json`; a resume gives the stored validators back to the fetcher; a fetcher without `on_validator` still works |
| `test_rfs` (more) | mock server | the file changes between two opens of one version (a resume): `Failed` naming the change, nothing from the new file stored |
| `test_measure_smoke` | mock server | `measure.py --fixture bugreport-zip-spanned` ends and prints M1 to M5 |
| CI | GitHub Actions | green on the three OSes and both Pythons; `check_wheels.py` green |

Run `uv run pytest` three times, also with
`-W error::pytest.PytestUnraisableExceptionWarning -W error::RuntimeWarning`,
and `uv run mypy --python-executable .venv/bin/python src tests`, on macOS.

What the user does:

- Create a GitHub repository and push `main`; the workflow then runs on
  Windows. Read its result, or send it to the assistant.
- Run `measure.py --part ...` on a real bug report, and paste the result
  into `RESULTS.md`.

No browser is needed.

## 7. Backlog (not in this phase)

From the full phase 06 plan and the earlier phases' limits:

- A disk-space guard while transcoding, and `max_leaf_size` against zip
  bombs. Today a full disk fails the build, which can be resumed.
- A full benchmark harness (download per worker count, zstd levels, py7zr
  alone, read cost), if M1 to M4 call for it.
- A `7z` subprocess reader (R-NF-6), if M3 is missed on a solid 7z.
- Streaming inner tars without a spool.
- A tar cut exactly between two members reads as whole.
- A lone `x.7z.002` can be stored as a meaningless leaf.
- `cancel()` is seen at the next entry, not inside a long skip.
- Each `read` takes a lease (a file lock); `materialize` keeps one lock per
  path for ever.
- Two over-server tests depend on the mock server's timing.
- Fetching only the byte ranges a filter needs, and a priority for a leaf a
  reader waits for (INTENT §8.2); a size quota (R-RET-2); re-transcoding a
  leaf found damaged on read.

## 8. As built

| # | Difference | Why |
|---|---|---|
| 1 | Validators go through `fetcher.use_validators(spec, known, on_validator)` and `drop_validators(spec)`, keyed by `(spec.id, spec.version, part)`; the downloader checks for them with `getattr` | One fetcher serves many specs; a constructor callback cannot know its downloader, and a new version must not inherit an old validator |
| 2 | `disk_segment` adds a hash also when `clean_name` only prefixes `_` (`aux.log`); `""`, `.`, `..` pass through so `safe_join` still refuses them | `aux.log` and `_aux.log` would meet |
| 3 | `ChunkStore.discard()`: deletes everything and refuses later writes; `validators.json` is written through `validators.json.part` | A write in flight could land after the delete |
| 4 | No CI badge in the README; a CI paragraph instead | — |
| 5 | `check_wheels.py` checks Python 3.12 and 3.13 | The CI matrix |
| 6 | The sweep keeps a plain copy it cannot delete (`PermissionError`) and goes on | On Windows an open copy crashed the whole sweep |
| 7 | `measure.py` makes fixtures in a subprocess; M4 is the growth of the peak RSS since just before `open`; M1 is n/a on a fixture; `--workers`, `--log-size` added | Fixture making would hide the growth |
| 8 | `long_path` is applied in the constructors of `ChunkStore`, `FolderStore` and the transcode context; `VersionBuild.download_dir` / `spool_dir` and `materialize` give normal paths | One place per owner |

First fixture run (`RESULTS.md`): M1 19.6 MB/s (the mock server's limit), M3
0.7 s, M4 255 MiB for 96 MiB of leaves in a solid 7z: close to the 300 MiB
target, and it seems to grow with the solid block. The real run decides
whether the follow-up of M4 (find the holder, or a `7z` subprocess) comes next.

Fixes from the Windows CI runs (`3587c59`, `f41b163`):

| # | Difference | Why |
|---|---|---|
| 9 | `FileLock.remove()`: POSIX unlinks then releases; Windows releases then unlinks. `unlink_retry()` for files that a reader closes soon | Windows cannot delete a locked or open file (WinError 32) |
| 10 | `_remote._rebuild` closes the retired version's handles before it deletes the files | Same |
| 11 | `ChunkStore.delete_all` closes the read handles under one lock and skips a `.part` it cannot delete; `write()` closes the handle before `os.replace`; `read()` raises `KeyError` after a discard | Same |
| 12 | `safe_join` checks lexically (`normpath` and `is_relative_to`), and does not follow links; `FolderStore` uses it | `resolve()` gave 8.3 short names on the runner, so good paths failed the check |
| 13 | `MockServer.hold(path, first, last)` stops a range until the test lets it go; the timing tests use it in place of sleeps | The Windows runner is slow, and the fixed times failed |
| 14 | A reader that finds its chunk deleted after the `has()` check asks the session again; the session raises the download's own error (`Downloader.failure`) | Race on Windows 3.12: a changed remote file gave `internal error` in place of `RemoteChanged` |

