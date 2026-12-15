# Measure one remote file

`measure.py` opens one remote file with `RemoteFileSystem`. It prints the speed and the memory of the whole pipeline.
The targets come from [INTENT.md](../../docs/INTENT.md), section 6.1.
Run it one time on a real bug report. Paste the result into [RESULTS.md](../../docs/06_measure_harden/RESULTS.md).

## Run it on a real bug report

Give one `--part` for each part of the remote file. The script sends a HEAD request to find the size of each part.

```sh
uv run scripts/bench/measure.py \
    --part https://server/bugreport.7z.001 \
    --part https://server/bugreport.7z.002 \
    --header 'Authorization: Bearer TOKEN'
```

The script puts the parts in archive order. It uses a new, empty cache folder, and deletes the folder at the end.

| Option | Meaning |
|---|---|
| `--part URL` | One part of the remote file. Repeat it for each part. |
| `--header 'Name: value'` | A header for each request. Repeat it for each header. |
| `--cache DIR` | Keep the cache in `DIR`. The default is a temporary folder. |
| `--include GLOB` | Store only the entry paths that match. Repeat it for each pattern. |
| `--key HEX` | The key for `.enc` files. The format is `nonce, ciphertext, tag` with AES-256-GCM. For another scheme, change `GcmDecryptor` in the script. |
| `--workers N` | The number of download workers. The default is 16. |

## Run it on a fixture

A fixture is a generated bug report on a mock server on your computer. Use it to test the script.

```sh
uv run scripts/bench/measure.py --fixture bugreport-7z-split --rate 5MB --total-rate 20MB
```

| Option | Meaning |
|---|---|
| `--fixture NAME` | The name of a remote file from `scripts/mock-server/make_fixtures.py`. |
| `--rate` | The speed of each response. The default is 5MB per second. `0` means no limit. |
| `--total-rate` | The speed of all responses together. The default is 20MB per second. `0` means no limit. |
| `--log-size` | The size of each log in the fixture. The default is 1MiB. |

The fixture speed comes from the mock server, not from a real network. Do not compare it with the target of M1.

## What the script measures

The script prints one block of Markdown. The block has the date, the machine, the Python version and the size of the remote file.
It does not print a URL.

| # | Measure | How | Target |
|---|---|---|---|
| M1 | Download rate | Bytes of the remote file, divided by the time of the last `Downloading` event. | 18 MB/s or more |
| M2 | First leaf | The time of the first `EntryCompleted` event. | Recorded |
| M3 | Tail | The time from the last `Downloading` event to the `Completed` event. | 10 s or less |
| M4 | Peak memory | The growth of the peak resident memory of the process. The script reads it every 0.2 s. | 300 MiB or less |
| M5 | Store size | The size of the `.zst` files, and the size of the leaves. | Recorded |

The script reads the peak memory with `resource` on Linux and macOS. On Windows, it uses `GetProcessMemoryInfo`.
It needs no other package. All times start when the script calls `open`.

## If a target is missed

- M1: run the script again with `--workers 4` and `--workers 8`. Record the best result.
  If a smaller number of workers is within 5 % of 16 workers, lower the default.
- M3: profile the build. For a solid 7z file, a `7z` subprocess reader is the next step.
- M4: find the holder of the memory with `tracemalloc`.

The script ends with code 0 when the build completes. It ends with code 1 when the build fails.
