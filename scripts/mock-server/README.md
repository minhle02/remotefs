# Mock server

Remote files for the tests, and an HTTP server that serves them the way the
real one does: with Range requests, at a limited speed, and with faults.

## Generate the remote files

```sh
uv run scripts/mock-server/make_fixtures.py                    # into scripts/mock-server/data/
uv run scripts/mock-server/make_fixtures.py --log-size 64MiB   # big, for timing
```

| Remote file | Parts |
|---|---|
| `bugreport-7z-split` | `bugreport.7z.001` … `.003`: raw split, solid LZMA2 |
| `bugreport-zip-spanned` | `bugreport.z01`, `.z02`, `.zip`: offsets count from each part |
| `bugreport-tar-gz`, `bugreport-tar-xz` | One file |
| `bugreport-7z-encrypted` | One file, AES with encrypted headers, password `secret` |
| `bugreport-zip-aes` | One file, WinZip AES-256, password `secret` |
| `bugreport-7z-split-enc` | `bugreport.7z.001.enc` … `.003.enc`: the split 7z with each part encrypted on its own (AES-256-GCM, `nonce \| ciphertext \| tag`, key in `manifest.json`) |
| `bugreport-broken-tar-gz` | Holds `android/broken.7z.001` without parts 2 and 3 |
| `plain-log` | `app.log`, not an archive |
| `nested-deep` | A 7z holding a zip, tar.gz, 7z ... 9 archives deep: the 9th is stored as a leaf |
| `nested-sets` | A tar.gz of inner part sets: out of order, a spanned zip, a missing part (fails), a `.z01` with no `.zip` (fails), a zip alone, rotated text logs |
| `fake-archives` | A zip of `notreally.zip` (text), `cut.7z` (a 7z cut in half), `empty.tar.gz` |
| `bugreport-zip-split-enc` | A zip, raw split in 3, each part encrypted on its own (as `bugreport-7z-split-enc`) |
| `bugreport-zip-split-enc-part2-tampered`, `-part3-tampered` | The same with one ciphertext byte of part 2, or of part 3 (the central directory), flipped; `tampered_part` in the manifest |
| `bugreport-7z-split-enc-part2-tampered` | `bugreport-7z-split-enc` with part 2 tampered |
| `unsafe-names` | A tar with `../evil`, `/abs`, `C:/x`, `a//b/./c`, `dup.txt` twice, `Log.txt` and `log.txt` |
| `inner-password` | A zip holding `secret.7z` (password `secret`, in `inner_password`) and `plain.txt` |

Every bug report holds the same tree:

```
README.txt
android/logcat001.tar.gz        logcat.txt, events.txt
android/logcat002.tar.gz        logcat.txt, anr/traces.zip → traces.txt, tombstone_00.txt
android/radio.7z.001 … .003     a raw split 7z → radio.log
android/kernel.z01, .z02, .zip  a spanned zip → dmesg.txt, last_kmsg.txt
android/notes.zip               text, only named like a zip
qnx/qnx01.tar.xz                slog2.txt
android/modem.z01.enc, .z02.enc, .zip.enc   an encrypted spanned zip → modem.log, modem_crash.txt
android/logcat003.tar.gz.enc    an encrypted tar.gz → logcat.txt
android/tampered.log.enc        one ciphertext byte flipped: must fail
```

(`bugreport-broken-tar-gz` holds the tree without the three encrypted entries.)

`manifest.json` lists for each remote file its parts (URL, size, SHA-256),
the files of the outer archive (`members`: size, SHA-256; and `plaintext_parts` for
encrypted parts), the file key (`file_key`, hex), and what a correct transcoder stores: each leaf's entry path, size and SHA-256,
and the entries that must fail.

## Serve them

```sh
uv run scripts/mock-server/mock_server.py                      # http://127.0.0.1:8765
uv run scripts/mock-server/mock_server.py --fail-rate 0.05 --drop-rate 0.05 --seed 1
```

| Option | Default | |
|---|---|---|
| `--rate` | 5 | MB/s for each response, 0 for no limit |
| `--total-rate` | 20 | MB/s for all responses together, 0 for no limit |
| `--latency` | 0 | Seconds before each response |
| `--fail-rate` | 0 | Chance of a 503 |
| `--drop-rate` | 0 | Chance of closing the connection partway through a body |
| `--token` | none | Require `Authorization: Bearer <token>` |
| `--seed` | none | The same faults from run to run |

Files: `GET` and `HEAD`, with `Range` (`a-b`, `a-`, `-n`; 416 out of
bounds), `ETag`, `Last-Modified` and `If-Range`. The query string is ignored,
as a signed URL's would be.

Validators: `etag` in the settings is `"strong"` (the default), `"weak"` or `"none"`; `last_modified: false`
leaves out `Last-Modified`. A request with an `If-Range` that does not match gets the whole file (200). A weak
`ETag` never matches.

Control: `GET /_stats` (each request: range, `if_range`, status, bytes sent, dropped),
`POST /_stats/reset`, `GET` and `PUT /_settings` (a JSON object of the fields
above, in bytes/s and seconds). `/_docs` shows them all.

## In pytest

`tests/conftest.py` gives:

- `mock_data`: `(folder, manifest)`, generated once per session
- `mock_server`: the server on a free port, with no speed limit and no faults.
  A test may change `mock_server.settings` (`drop_rate`, `rate`, ...); it is
  put back after the test. `mock_server.stats.snapshot()` shows what was
  served, e.g. that a resume fetched no chunk twice.
- `mock_server.replace_file("folder/file", data)` changes a served file, with a new `ETag` and `Last-Modified`:
  a remote file that changes under the library. Copy a fixture file first; `mock_data` is shared by the session.
