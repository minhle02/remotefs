# Phase 06: measure results

Each section is the output of `scripts/bench/measure.py`. See [scripts/bench/README.md](../../scripts/bench/README.md).
The targets are in [DESIGN.md](DESIGN.md) section 3.6.

## 1. Fixture run (implementer, to prove that the script works)

Command:

```sh
uv run scripts/bench/measure.py --fixture bugreport-7z-split --rate 5MB --total-rate 20MB --log-size 8MiB
```

- Date: 2026-12-15 21:48 +07
- Machine: macOS-26.5.2-arm64-arm-64bit, arm64, 10 CPUs
- Python: 3.12.5 (CPython)
- Remote file: fixture bugreport-7z-split, 3 part(s), 28.6 MiB
- Download workers: 16; mock server shaped to 5 MB/s each, 20 MB/s together
- Leaves stored: 14

| # | Measure | Result | Target | Verdict |
|---|---|---|---|---|
| M1 | Download rate | 19.6 MB/s (28.6 MiB in 1.5 s) | >= 18 MB/s on the real network | n/a (the mock server sets the speed) |
| M2 | First leaf | 1.52 s | recorded | n/a |
| M3 | Tail after the last chunk | 0.7 s | <= 10 s | pass |
| M4 | Peak memory (growth of the peak RSS) | 255 MiB | <= 300 MiB | pass |
| M5 | Store size | 19.0 MiB of .zst for 96.0 MiB of leaves | recorded | n/a |

Notes:

- The mock server sets the download speed (20 MB/s for all responses). M1 only proves that the script works.
  It says nothing about a real network.
- The fixture is a solid 7z of 96 MiB of leaves. M4 is 255 MiB, which is close to the target of 300 MiB.
  A real bug report is far bigger. Read M4 of the user run with care: if it grows with the size of the report, the
  follow-up of the design (find the holder with `tracemalloc`) is needed.
- M3 is the time from the last `Downloading` event to `Completed`. On this fixture it is short, because the
  transcoder reads while the download runs.
- On macOS, the script reads the peak resident memory with `resource`. This value only grows.
  The script starts the fixture generation in another process, so that the generation does not raise the peak.

## 2. User run (real bug report)

Command:

```sh
uv run scripts/bench/measure.py --part URL [--part URL ...] [--header 'Authorization: ...'] [--workers 16]
```

Paste the output of the script below. Do not paste a URL or a token.

- Date: TODO
- Machine: TODO
- Python: TODO
- Remote file: TODO (size and kind, no URL)
- Download workers: TODO
- Leaves stored: TODO

| # | Measure | Result | Target | Verdict |
|---|---|---|---|---|
| M1 | Download rate | TODO | >= 18 MB/s on the real network | TODO |
| M2 | First leaf | TODO | recorded | n/a |
| M3 | Tail after the last chunk | TODO | <= 10 s | TODO |
| M4 | Peak memory (growth of the peak RSS) | TODO | <= 300 MiB | TODO |
| M5 | Store size | TODO | recorded | n/a |

If M1 is missed, run the script again with `--workers 4` and `--workers 8`, and add a section for each run.
If M1 with fewer workers is within 5 % of 16 workers, lower the default of `download.workers`.
