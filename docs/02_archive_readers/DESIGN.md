# Phase 02: archive readers — design

**Status:** built: 256 tests (138 new), mypy clean; see §8 for where the build differs. Phase 02 of [INTENT.md §9](../INTENT.md#9-order-of-work).
Requirements: R-ID-1a (`Part.name`), R-ID-1b, R-TX-1, R-TX-1a, R-TX-1b,
R-TX-2b (missing parts), R-TX-2c (by magic bytes), R-TX-5, R-TX-8 to R-TX-8e.

## 1. Summary

Read one level of an archive: tell its format from its first bytes, then give
each file inside it to the caller as a stream of bytes, in the archive's order.
The formats are zip (whole, raw split, or spanned), 7z (whole or raw split,
solid or not, encrypted or not), tar.gz and tar.xz.

Encryption comes at two levels:
- **Archive-level:** a zip or 7z password, which the readers handle.
- **File-level:** any one file, encrypted on its own by the caller's scheme
  (`logcat01.z01.enc`). This phase gives the hook for it and the adapters
  that apply it as a stream: to an entry's bytes as they are pushed, and to
  the downloaded parts of the remote file.

Recursion, filters, `.zst` and spooling are phase 03. That phase calls these
readers on the outer archive (through the `ChunkFile` of phase 01) and again on
each inner archive. This phase also gives the names that make part sets:
`order_parts` for the caller's top-level parts, and `group_part_sets` for the
entries of an archive.

| | As-is | To-be |
|---|---|---|
| Format | Not known | `detect(head)` from the first 64 KiB: magic bytes, and for gzip and xz the tar header inside them. The name plays no part |
| One interface | None | `ArchiveReader.extract(visitor)`: the reader pushes each file's bytes into a sink the visitor gives, in archive order, for every format |
| Listing | None | `list()` from the index for zip and 7z; None for tar, which has no index |
| Raw split | Phase 01 joins the parts into one byte space | Read as one archive, nothing more to do (R-TX-1a) |
| Spanned zip | Offsets count from each part; `zipfile` misreads them | `SpannedZipView`: the joined bytes with the central directory rewritten in memory to absolute offsets. Plain `zipfile` reads it, ZIP64 included, with no private attributes |
| Part names | Not known | `order_parts(names)`; `group_part_sets(names)` with the parts missing in the numbering |
| File-level encryption | None | `FileDecryptor` hook: `plain_name(name)`; `decryption(spec, path)` with `update` / `finish`; optionally `random_access(...)` with `size` and `read(offset, length)`. `DecryptingSink` for an entry. `open_plaintext` for the remote file's parts: read at random while downloading when the hook allows it, else decrypted in order into a plaintext file. Part sets grouped on plain names |
| Archive passwords | None | A provider, asked at most once for each archive. zip: ZipCrypto by `zipfile`, AES by `pyzipper`. 7z: AES by `py7zr`. A wrong one is `WrongPassword` |
| Errors | None | `NotAnArchive`, `WrongPassword`, `MissingPart`, `ArchiveError`: for the archive, or for one entry through `visitor.failed`. `DecryptError` for a file that does not decrypt |
| Dependencies | `py7zr` for tests only | `py7zr` and `pyzipper` at run time |

### 1.1 Philosophy

- The content decides the format, never the name.
- One push interface for every format: the reader drives, the visitor decides.
- Archive order: no seeking back, no second pass.
- One thread: a reader calls its visitor and sinks on the thread that called `extract`.
- Every sink that was opened ends with exactly one of `close` or `abort`.
- A failure is as small as the format allows: one entry if possible, otherwise the archive.
- Standard library first; a dependency only for what it cannot do.
- Rewrite metadata, never data.
- The library knows no cipher: file decryption is the caller's, as a stream.
- Decrypt first: format and part sets are decided on plaintext and plain names.
- Decrypted bytes are trusted only once their decryption has finished: read early if need be, never complete early.
- Random access is an option of the hook; the stream is the contract every scheme meets.
- No local path, no password, no key in a message.
- Fakes in unit tests; the fixtures and the mock server in integration tests.

## 2. High-level design

```mermaid
sequenceDiagram
    participant C as Caller (phase 03, tests)
    participant D as detect
    participant O as open_archive
    participant R as ArchiveReader (Zip / SevenZip / Tar)
    participant V as Visitor (caller's)
    participant S as Sink (caller's)

    C->>D: detect(first 64 KiB)
    D-->>C: Format, or None: not an archive
    C->>O: open_archive(file, format, part_sizes, password)
    O-->>C: reader (raises NotAnArchive, MissingPart, WrongPassword)
    opt zip and 7z
        C->>R: list()
        R-->>C: entries, from the index
    end
    C->>R: extract(visitor)
    loop each file, in archive order
        R->>V: wants(entry)
        alt wanted
            R->>V: open(entry)
            V-->>R: sink
            R->>S: write(bytes) ... 
            alt bytes whole and checked
                R->>S: close()
            else error in this entry
                R->>S: abort()
                R->>V: failed(entry, error)
            end
        end
    end
    R-->>C: returns, or raises ArchiveError for the archive
```

Phase 03 gives a sink that keeps the first bytes, calls `detect` on them, and
then either writes a leaf to `.zst` or feeds an inner reader. That is why the
readers push, and why `detect` works on a head of bytes rather than a file.

File-level decryption sits in front of all of it, at both levels:

```mermaid
flowchart LR
    subgraph top [Parts of the remote file: open_plaintext]
        CF[ChunkFile: downloaded bytes] --> Q{random_access for every encrypted part?}
        Q -- yes --> RA[PlainPartsFile: RandomAccessDecryption.read, at random]
        RA --> DET1[detect, open_archive: read now]
        CF -- a ChunkFile of its own, in order --> VER[verify: Decryption.update / finish]
        VER -. passed or DecryptError .-> DONE[Plaintext.verified]
        Q -- no --> DP[decrypt_parts: update / finish, in order]
        DP --> PF[plaintext file + plain part sizes]
        PF --> DET2[detect, open_archive: once all of it is there]
    end
    subgraph nested [An entry inside an archive]
        R[ArchiveReader] -- write --> DS[DecryptingSink]
        DS -- update --> S[caller's sink: spool or .zst]
        DS -- finish ok: close / fails: abort --> S
    end
```

A part or an entry whose `plain_name` is None passes through as it is.

## 3. Low-level design

```mermaid
classDiagram
    class Format { <<enum>> ZIP SPANNED_ZIP SEVEN_ZIP TAR TAR_GZ TAR_XZ }
    class Entry {
        <<frozen>>
        +path: str
        +size: int|None
        +encrypted: bool
    }
    class Sink { <<protocol>> +write(data) +close() +abort() }
    class Visitor { <<protocol>> +wants(entry) bool +open(entry) Sink +failed(entry, error) }
    class ArchiveReader { <<protocol>> +format: Format +list() list~Entry~|None +extract(visitor) }
    class ZipReader { +ZipReader(file, password) }
    class SpannedZipView { <<io.RawIOBase>> +SpannedZipView(file, part_sizes) }
    class SevenZipReader { +SevenZipReader(file, password) }
    class TarReader { +TarReader(file, compression) }
    class PartSet { <<frozen>> +name: str +kind: raw|spanned +parts: list~str~ +missing: list~str~ }
    class Grouping { <<frozen>> +sets: list~PartSet~ +singles: list~str~ }
    class FileDecryptor { <<abstract>> +plain_name(name) str|None +decryption(spec, path) Decryption +random_access(spec, path, ciphertext) RandomAccessDecryption|None }
    class Decryption { <<abstract>> +update(data) bytes +finish() bytes }
    class Ciphertext { +size: int +read(offset, length) bytes }
    class DecryptingSink { +DecryptingSink(sink, decryption) }
    class DecryptingReader { <<io.RawIOBase>> +DecryptingReader(source, decryption) }
    class RandomAccessDecryption { <<abstract>> +ciphertext: Ciphertext +read_cipher(offset, length) bytes +size: int +read(offset, length) bytes }
    class PlainPartsFile { <<io.RawIOBase>> +PlainPartsFile(pieces) }
    class Plaintext { +file: BinaryIO +part_sizes: list~int~ +random_access: bool +verify() +close() }
    class DecryptError
    class ArchiveError { +why }
    class NotAnArchive
    class WrongPassword
    class MissingPart

    ZipReader ..|> ArchiveReader
    SevenZipReader ..|> ArchiveReader
    TarReader ..|> ArchiveReader
    ZipReader --> SpannedZipView : for SPANNED_ZIP
    ArchiveReader ..> Visitor
    Visitor ..> Sink
    ArchiveReader ..> Entry
    NotAnArchive --|> ArchiveError
    WrongPassword --|> ArchiveError
    MissingPart --|> ArchiveError
    DecryptError --|> ArchiveError
    Grouping --> PartSet
    FileDecryptor ..> Decryption
    DecryptingSink ..|> Sink
    DecryptingSink --> Decryption
    DecryptingReader --> Decryption
    FileDecryptor ..> RandomAccessDecryption
    RandomAccessDecryption --> Ciphertext
    Plaintext --> PlainPartsFile : random access
    PlainPartsFile --> RandomAccessDecryption
```

Functions: `detect(head) -> Format | None`, `HEAD_SIZE = 64 KiB`,
`open_archive(file, format, *, part_sizes=None, password=None) -> ArchiveReader`,
`order_parts(names, plain_name=None) -> list[str]`,
`group_part_sets(names, plain_name=None) -> Grouping`,
`open_plaintext(open_source, spec, decryptor, spool) -> Plaintext`.

### 3.1 `detect(head)`

| First bytes | Format |
|---|---|
| `37 7A BC AF 27 1C` | `SEVEN_ZIP` |
| `PK\x07\x08` (split signature) | `SPANNED_ZIP` |
| `PK\x03\x04`, or `PK\x05\x06` (an empty zip) | `ZIP` |
| `1F 8B` and, once decompressed, a tar header | `TAR_GZ` |
| `FD 37 7A 58 5A 00` and, once decompressed, a tar header | `TAR_XZ` |
| `ustar` at byte 257 | `TAR` |
| Anything else, including a plain `.gz` or `.xz` that holds no tar | None |

A tar header is `ustar` at byte 257, or, for an old v7 tar, a first block of
512 bytes whose checksum adds up. The head is decompressed with
`zlib.decompressobj(31)` / `lzma.LZMADecompressor`, as far as the head goes. A
head too short to hold 512 decompressed bytes gives None, unless the stream
ends there; an empty tar is still a tar.

`TAR` (uncompressed) is not in INTENT R-TX-1. It costs one row here, so it is
read as well.

### 3.2 Entries and order

- `path`: the name in the archive, with `\` turned to `/` and leading `./`
  removed. Phase 03 checks it is safe (R-TX-4); a reader never writes to disk.
- Only regular files are visited. Directories are skipped. Links, devices and
  FIFOs in a tar are skipped, with a warning in the log.
- The order of `extract`:
  - zip: by local header offset, so a `ChunkFile` reads forward.
  - 7z: the order `py7zr` decodes, which is the archive's.
  - tar: the stream.
- A name that appears twice is visited twice; phase 03 keeps the last.
- An empty file is opened and closed with no write.

### 3.3 Readers

- **`ZipReader`**:
  - Opens `zipfile.ZipFile`. If any entry uses AES (compression method 99), it
    opens `pyzipper.AESZipFile` instead, which reads plain and ZipCrypto entries
    too.
  - For `SPANNED_ZIP`, the file it opens is a `SpannedZipView`.
  - It reads each entry in 1 MiB blocks. `zipfile` checks the CRC at the end of
    each entry.
  - `RuntimeError("Bad password …")`, or a CRC error on an encrypted entry
    (ZipCrypto's check byte passes a wrong password 1 time in 256), is
    `WrongPassword` for that entry. Any other `BadZipFile` in an entry is an
    `ArchiveError` for that entry. Both go to `visitor.failed`, and the next
    entry is read.
- **`SpannedZipView`** (R-TX-1b):
  1. Read the end record at the end of the joined bytes, and the ZIP64 locator
     and end record if present.
  2. Its "number of this disk" + 1 must equal the number of parts, else
     `MissingPart`.
  3. Find the central directory at `part_start[disk] + offset`, and read it
     (it is small: about 100 bytes an entry).
  4. Rewrite each record: the disk-number field becomes 0, and the offset
     becomes `part_start[disk] + offset`, in the record or its ZIP64 extra
     field. Where an offset needs 64 bits and the record has no ZIP64 offset,
     one is added to its extra field.
  5. Write new end records, with ZIP64 ones if any count, size or offset needs
     them.

  The view is the joined bytes up to the start of the central directory,
  followed by the new central directory and end records. Data bytes are read
  through, never copied. The 4-byte split signature stays: `zipfile` treats it
  as data before the archive.
- **`SevenZipReader`**:
  - Opens `py7zr.SevenZipFile(file, password=...)` on the file object. With a
    file object, `py7zr` reads on one thread (checked with `py7zr` 1.1.4).
  - Extracts with a `WriterFactory`. Its `create(name)` asks
    `visitor.wants(entry)`, and gives either a `Py7zIO` that writes into
    `visitor.open(entry)`, or a `NullIO`.
  - A 7z cannot go on after an error inside a solid block, so every error is
    an `ArchiveError` for the archive. Sinks still open are aborted.
  - With a password, any error while opening or decoding is `WrongPassword`
    ("wrong password, or the archive is damaged"). A wrong password on an
    encrypted header raises a `TypeError` inside `py7zr`, and on encrypted
    content an `LZMAError`. Without a password, `PasswordRequired` is
    `WrongPassword`.
- **`TarReader`**:
  - Opens `tarfile.open(fileobj=file, mode="r|gz" | "r|xz" | "r|")`, which
    reads the stream once, in order.
  - `extractfile(member)` is copied in 1 MiB blocks.
  - A damaged stream raises inside the current entry: that sink is aborted,
    then `ArchiveError` for the archive. The entries already closed stay
    closed.
- **Passwords**: `password` is a callable with no arguments. It is called once,
  the first time an encrypted entry or header is met, and its result is kept.
  None means "no password". Phase 05 binds it to
  `password(spec, entry_path)` (R-TX-5).

### 3.4 Part sets (`_partsets.py`)

Names are compared without regard to case. The names given back are the
original names.

| Kind | Parts | Set name | Order |
|---|---|---|---|
| raw | `<base>.<NNN>`, 3 or more digits, from `001` | `<base>` (`x.7z`, `x.tar.gz`, `x.zip`) | by number |
| spanned | `<stem>.z<NN>` and `<stem>.zip` | `<stem>.zip` | `.z01`, `.z02`, …, then `.zip` |

- **Plain names**: both functions take an optional `plain_name`, the
  decryptor's. A name it renames is grouped by its plain name, so
  `x.z01.enc`, `x.z02.enc` and `x.zip.enc` make the spanned set `x.zip`
  (R-TX-8a). A set may mix encrypted and plain parts. `PartSet.parts` keeps
  the original names, in order; `PartSet.name` is plain.
- **`group_part_sets(names)`** takes the names in one folder. It gives the sets,
  and the names that are in none.
  - A raw set needs its `.001`.
  - A spanned set needs its `.zip` and its `.z01`. A `.zip` alone is a single
    file.
  - `missing` lists the numbers absent below the highest one seen. Nothing can
    show a missing last part; the reader finds that out:
    - a spanned zip from its end record (`MissingPart`);
    - a raw split from the archive being cut short (`NotAnArchive` or
      `ArchiveError`).
- **`order_parts(names)`**: the caller's names for one top-level remote file, in
  archive order (R-ID-1b). `ValueError` unless they make exactly one set with
  nothing missing.
- Phase 03 rule, given here so the names stay one module's job: when a set's
  joined bytes are not an archive, each of its parts is a leaf under its own
  name.

### 3.5 File-level decryption (`_decrypt.py`, R-TX-8)

```python
class Ciphertext:                                # made by the library, one per encrypted part
    size: int
    def read(self, offset: int, length: int) -> bytes: ...   # waits for chunks not yet there

class FileDecryptor(ABC):                        # one for the library, shared by every file
    @abstractmethod
    def plain_name(self, name: str) -> str | None: ...       # None: not encrypted
    @abstractmethod
    def decryption(self, spec: RemoteFileSpec, path: str) -> Decryption: ...
    def random_access(self, spec: RemoteFileSpec, path: str,
                      ciphertext: Ciphertext) -> RandomAccessDecryption | None:
        return None                              # optional; the default is stream only

class Decryption(ABC):                           # one per file
    @abstractmethod
    def update(self, data: bytes) -> bytes: ...  # any size in, any size out
    @abstractmethod
    def finish(self) -> bytes: ...               # the rest; raises if not authentic

class RandomAccessDecryption(ABC):               # one per encrypted part
    def __init__(self, ciphertext: Ciphertext) -> None:
        self.ciphertext = ciphertext
    def read_cipher(self, offset: int, length: int) -> bytes:
        return self.ciphertext.read(offset, length)
    @property
    @abstractmethod
    def size(self) -> int: ...                   # the plaintext size
    @abstractmethod
    def read(self, offset: int, length: int) -> bytes: ...   # plaintext, not verified
```

- **Abstract base classes**, not protocols: a hook that misses a method fails
  when it is made, not in the middle of a download, and `random_access` has
  a default. The caller subclasses them.
- **Where the ciphertext lives.** `FileDecryptor` is shared by every file and
  thread, so it holds no file. Each `RandomAccessDecryption` gets the
  `Ciphertext` of its one part, and reads it with `read_cipher`.

- **The contract is a stream, pushed in pieces.** It fits the push readers
  (each entry's bytes arrive as writes) and the downloaded parts (read in
  order). It is also what incremental cipher APIs give: AES-GCM in
  `pycryptodomex` or `cryptography`. The caller keeps its own framing: a
  nonce in front, a tag at the end, keys per file. `path` is the entry path
  of the file (the part's `name` for a part of the remote file), so the
  caller can choose a key by it.
- **What the library promises a `Decryption`:**
  - `update` gets the file's ciphertext once, in order, from its first byte
    to its last, with no gap, no overlap and no seek.
  - Its calls come from one thread at a time.
  - `finish` comes once, after the last `update`. Work that is given up drops
    the `Decryption` without calling `finish`.
  - `decryption()` may be called from several threads at once, one call for
    each file: different files may be decrypted at the same time.
- **Random access, when the scheme allows it** (R-TX-8e). AES-GCM is counter
  mode underneath: block `i` of a file with a 12-byte nonce decrypts with
  AES-CTR from counter `2 + i`, without the bytes before it. Only the tag
  needs the whole file.
  - The hook reads what it needs through `read_cipher` (a nonce, a header
    with a length) and gives `size`, the plaintext size. Only the scheme
    knows the framing: `ciphertext.size - 28` for nonce, ciphertext, tag.
  - `read(offset, length)` gives exactly `length` bytes of plaintext from
    `offset`, inside `size`. It reads the ciphertext it needs through
    `read_cipher`, which waits for chunks not yet downloaded.
  - **What the library promises it:** `random_access` and every `read` of
    one object come from one thread at a time, the thread that reads the
    archive. `read_cipher` may be called only from inside those calls, since
    its `Ciphertext` reads through that thread's file.
  - What `read` gives is not verified. It is checked, alongside, by the
    stream `decryption` of the same file, and the leaves wait for that
    (R-TX-8b).
  - Random access is for the parts of the remote file only. An entry inside
    an archive arrives as pushed bytes, where there is nothing to seek.
- **`DecryptingSink(sink, decryption)`**: `write(data)` writes
  `update(data)` to `sink`. `close()` writes `finish()`, then closes `sink`.
  If `update` or `finish` raises, the sink is aborted and `DecryptError` is
  raised. `abort()` aborts `sink`, unless a failure already did, so `sink`
  still ends exactly once. The reader that pushes into it sends that
  error to `visitor.failed` (zip, tar) or raises it for the archive (7z,
  where the error is the archive's).
- **`DecryptingReader(source, decryption)`**: a readable, not seekable, file
  of the plaintext of `source`, which is read in order. It calls `finish` at
  the end of `source`, and raises `DecryptError` from there if the file is
  not authentic.
- **`open_plaintext(open_source, spec, decryptor, spool) -> Plaintext`**:
  the plaintext of the remote file, for the readers. `open_source()` gives a
  new file over the downloaded bytes (the session's `open`); each thread that
  reads gets its own. If no part's `plain_name` is set, the plaintext is the
  source itself.
  - **Random access** (`random_access` gives an object for every encrypted
    part): `Plaintext.file` is a `PlainPartsFile`, a seekable file that joins
    each part's plaintext. For an encrypted part that is its
    `RandomAccessDecryption`; for a plain part, its range of the source. It
    can be read at once, while the download runs. `part_sizes` are the
    objects' `size`s. `random_access` is True, and `verify()` must run: it
    reads every encrypted part in order, on a source of its own, through
    `update` / `finish`. It returns when all have passed and raises
    `DecryptError` for the first that does not. Phase 03 runs it on a thread
    of its own and holds every leaf until it returns (R-TX-8e).
  - **Stream** (otherwise, even for one part without random access):
    `decrypt_parts` writes the plaintext to `spool`, in order, following the
    download. The plaintext of an encrypted part passes through a
    `DecryptingReader`; a plain part is copied as it is. `open_plaintext`
    returns once all of it is there and checked, so `Plaintext.file` (the
    spool, opened) holds only verified bytes. `random_access` is False and
    `verify()` returns at once. A `DecryptError` is raised by
    `open_plaintext` itself.
  - `part_sizes` are the plaintext sizes, which a spanned zip needs.
  - `close()` closes the files. Deleting `spool` is phase 03's.
- **No check of the name alone**: an `.enc` file that `plain_name` does not
  rename is not encrypted, as far as the library knows.
- **Messages**: a `DecryptError` gives the entry path and the type of the
  error the hook raised. It never gives the hook's own text, which may hold
  key material.

### 3.6 Errors (`errors.py`)

| Error | When |
|---|---|
| `ArchiveError(why)` | The base. The archive or one entry cannot be read |
| `NotAnArchive(why)` | `open_archive` cannot open it as the format said: cut short, damaged index |
| `WrongPassword(why)` | No password, or a wrong one |
| `MissingPart(why)` | A spanned zip has fewer parts than its end record says |
| `DecryptError(why)` | The caller's hook raised: in `update` or `finish` (wrong key, not authentic, cut short), or in `random_access` or `read` |

## 4. Pseudo code

```python
def detect(head):
    if head.startswith(SEVEN_ZIP_MAGIC): return SEVEN_ZIP
    if head.startswith(b"PK\x07\x08"):   return SPANNED_ZIP
    if head[:4] in (b"PK\x03\x04", b"PK\x05\x06"): return ZIP
    if head.startswith(b"\x1f\x8b"):     return TAR_GZ if is_tar(inflate(head)) else None
    if head.startswith(XZ_MAGIC):        return TAR_XZ if is_tar(unxz(head)) else None
    return TAR if is_tar(head) else None

def open_archive(file, format, part_sizes=None, password=None):
    password = once(password)                    # asked at most once
    match format:
        case ZIP:         return ZipReader(file, password)
        case SPANNED_ZIP: return ZipReader(SpannedZipView(file, part_sizes or [size(file)]), password)
        case SEVEN_ZIP:   return SevenZipReader(file, password)
        case TAR | TAR_GZ | TAR_XZ: return TarReader(file, compression_of(format))

def extract_into(visitor, entry, read_blocks):   # shared by zip and tar
    if not visitor.wants(entry): return
    sink = visitor.open(entry)
    try:
        for block in read_blocks(): sink.write(block)
    except (EntryError, DecryptError) as error:  # zip and tar; 7z raises for the archive
        sink.abort(); visitor.failed(entry, error); return
    except BaseException:
        sink.abort(); raise
    sink.close()

# ZipReader.extract
for info in sorted(zip.infolist(), key=header_offset):
    if info.is_dir(): continue
    extract_into(visitor, entry(info), lambda: blocks(zip.open(info, pwd=password_if(info))))

# SevenZipReader.extract
factory = Factory(visitor)                       # create(name) -> SinkIO(visitor.open(e)) or NullIO
try:
    archive.extract(factory=factory)
    factory.close_all()                          # close() every sink, in order
except Exception as error:
    factory.abort_open()
    raise WrongPassword(...) if encrypted else ArchiveError(...) from error

# SpannedZipView.__init__
end = find_end_records(file)                     # EOCD, and ZIP64 locator and EOCD
if end.this_disk + 1 != len(part_sizes): raise MissingPart(...)
starts = cumulative(part_sizes)
cd_start = starts[end.cd_disk] + end.cd_offset
records = parse_central_directory(read(file, cd_start, end.cd_size))
for r in records: r.offset = starts[r.disk] + r.offset; r.disk = 0
tail = encode(records) + encode_end(records, cd_start, zip64=needs_zip64(records, cd_start))
# reads below cd_start go to file; reads from cd_start come from tail

# DecryptingSink
def write(data):
    try: sink.write(decryption.update(data))
    except Exception as error: sink.abort(); raise DecryptError(f"{path}: {type(error).__name__}")
def close():
    try: rest = decryption.finish()
    except Exception as error: sink.abort(); raise DecryptError(f"{path}: not authentic ({type(error).__name__})")
    sink.write(rest); sink.close()

# open_plaintext
encrypted = [i for i, part in enumerate(spec.parts) if decryptor and decryptor.plain_name(part.name)]
if not encrypted:
    return Plaintext(open_source(), [p.size for p in spec.parts], random_access=False)
source = open_source()                                    # the readers' thread
pieces = []
for i, (part, start) in enumerate(zip(spec.parts, part_starts)):
    if i not in encrypted:
        pieces.append(RangePiece(source, start, part.size)); continue
    ciphertext = Ciphertext(source, start, part.size)    # read() waits for chunks
    ra = guard(decryptor.random_access(spec, part.name, ciphertext))  # DecryptError on raise
    if ra is None:
        return stream_plaintext(open_source, spec, decryptor, spool)  # decrypt_parts, below
    pieces.append(ra)
return Plaintext(PlainPartsFile(pieces), [p.size for p in pieces], random_access=True,
                 verify=lambda: verify_parts(open_source(), spec, decryptor, encrypted))

def verify_parts(source, spec, decryptor, encrypted):    # on a thread of phase 03
    for i in encrypted:
        decryption = decryptor.decryption(spec, spec.parts[i].name)
        for block in blocks(RangePiece(source, part_starts[i], spec.parts[i].size)):
            decryption.update(block)                      # plaintext dropped: only the check counts
        decryption.finish()                               # raises: DecryptError

# decrypt_parts (stream)
sizes = []
for part, start in zip(spec.parts, part_starts):
    piece = RangePiece(source, start, part.size)          # a view; reads in order
    if decryptor and (plain := decryptor.plain_name(part.name)):
        piece = DecryptingReader(piece, decryptor.decryption(spec, part.name))
    sizes.append(copy_in_blocks(piece, spool))            # DecryptError ends it
return sizes
```

## 5. Files to change

| File | Change |
|---|---|
| `src/remotefilesystem/archives/__init__.py` | New: exports `Format`, `detect`, `HEAD_SIZE`, `Entry`, `Sink`, `Visitor`, `ArchiveReader`, `open_archive`, `PartSet`, `Grouping`, `group_part_sets`, `order_parts` |
| `src/remotefilesystem/archives/_formats.py` | New: `Format`, `detect`, `is_tar` |
| `src/remotefilesystem/archives/_model.py` | New: `Entry`, the `Sink`, `Visitor` and `ArchiveReader` protocols, `extract_into`, the password-once wrapper |
| `src/remotefilesystem/archives/_zip.py` | New: `ZipReader` |
| `src/remotefilesystem/archives/_spanned.py` | New: `SpannedZipView`, and the central directory codec: parse, rewrite, encode, end records with ZIP64 |
| `src/remotefilesystem/archives/_sevenzip.py` | New: `SevenZipReader`, its `WriterFactory` and `Py7zIO` adapter |
| `src/remotefilesystem/archives/_tar.py` | New: `TarReader` |
| `src/remotefilesystem/archives/_partsets.py` | New: `PartSet`, `Grouping`, `group_part_sets`, `order_parts` |
| `src/remotefilesystem/archives/_open.py` | New: `open_archive` |
| `src/remotefilesystem/archives/_decrypt.py` | New: the abstract `FileDecryptor`, `Decryption`, `RandomAccessDecryption`; `Ciphertext`; `DecryptingSink`, `DecryptingReader` |
| `src/remotefilesystem/archives/_plaintext.py` | New: `Plaintext`, `open_plaintext`, `PlainPartsFile`, `decrypt_parts`, `verify_parts` |
| `src/remotefilesystem/spec.py` | `Part.name`: given, or the last segment of `ref`'s URL path (unquoted), or `ref` itself |
| `src/remotefilesystem/errors.py` | `ArchiveError`, `NotAnArchive`, `WrongPassword`, `MissingPart`, `DecryptError` |
| `src/remotefilesystem/__init__.py` | Exports `order_parts`, `FileDecryptor`, `Decryption`, `RandomAccessDecryption` and the new errors |
| `pyproject.toml` | `py7zr` from dev to run time; `pyzipper` added |
| `scripts/mock-server/make_fixtures.py` | `manifest.json` gets `members` for each remote file: each file of the outer archive with its size and SHA-256. A remote file `bugreport-zip-aes` (AES, password `secret`). `spanned_zip` handles ZIP64 end records, for a test fixture of 70,000 entries. File-level encryption in a test format (below): the remote file `bugreport-7z-split-enc` (each part `bugreport.7z.00N.enc`), and in the tree `android/modem.z01.enc`, `.z02.enc`, `.zip.enc` (an encrypted spanned zip), `android/logcat003.tar.gz.enc`, and `android/tampered.log.enc` (one ciphertext byte flipped: must fail). The manifest gives the key, and the leaves under their plain names |
| `tests/data/zipcrypto.zip` | New, about 1 KiB: two ZipCrypto entries, password `secret`, plus one entry with no password. Made once with Info-ZIP `zip -P` (no Python library writes ZipCrypto) |
| `tests/archive_fakes.py` | New: `RecordingVisitor` (wants by a predicate; sinks into memory; records `open`, `close`, `abort`, `failed`, and the thread of each call). `TestGcmDecryptor`: the test format, `nonce (12 bytes) | AES-256-GCM ciphertext | tag (16 bytes)`, with `plain_name` stripping `.enc`. It is a real stream decryption, built on `pycryptodomex` (already installed with `py7zr`). Its `RandomAccessDecryption` subclass reads the nonce through `read_cipher`, gives `size = ciphertext.size - 28`, and decrypts ranges with AES-CTR from counter `2 + block`. `StreamOnlyDecryptor`: the same, keeping the default `random_access` (None). Both record the thread of each call |
| `tests/test_decrypt.py` | New |
| `tests/test_detect.py` | New |
| `tests/test_partsets.py` | New |
| `tests/test_zip_reader.py` | New: zip, spanned, ZIP64, passwords |
| `tests/test_sevenzip_reader.py` | New |
| `tests/test_tar_reader.py` | New |
| `tests/test_readers_over_download.py` | New: each outer archive read through a `DownloadSession` against the mock server |

## 6. Verification

| Test | With | What it checks |
|---|---|---|
| `test_detect` | bytes in memory | Each row of §3.1 from fixtures. A text file named `.zip`, a plain `.gz` of a log, an `.xz` of a log: None. A head cut at 16 bytes. An empty tar.gz. A v7 tar without `ustar`. The name is never looked at: the same bytes give the same result whatever the name |
| `test_partsets` | names | Raw and spanned sets, in any order and any case. The set names. A `.zip` alone is a single file. Gaps listed in `missing`. A set without its `.001` or `.z01` is no set. `order_parts` puts `.zip` last. `order_parts` refuses two sets, a gap, or a single file mixed in. `logcat.001` alone makes a raw set of one part (phase 03 then finds it is not an archive) |
| `test_zip_reader` | fixtures, `RecordingVisitor` | Every member, in header-offset order, matches the manifest's `members`. `list()`. A visitor that wants only some entries. Spanned zip from the fixture parts, and a spanned zip whose last part is gone (`MissingPart`). The rewrite of a central directory with parts that start above 4 GiB (ZIP64 offsets added), read back. A spanned zip of 70,000 entries (ZIP64 end records). AES: the right password, a wrong one, none (`WrongPassword` through `failed`, and the next entry still read). ZipCrypto from `tests/data/zipcrypto.zip`: the same three cases, and the plain entry read in every case. The password provider is called once. A damaged entry fails alone. Every opened sink is closed or aborted, once |
| `test_sevenzip_reader` | fixtures | Every member of the split 7z, joined, matches the manifest. `list()`. The encrypted 7z: the right password; a wrong one and none give `WrongPassword`, and no message holds the password. An empty file: opened and closed. A 7z cut short: `NotAnArchive`. Every sink call is on the caller's thread |
| `test_tar_reader` | fixtures | tar.gz, tar.xz and plain tar: every member matches. `list()` is None. A symlink and a directory are skipped. A tar.gz cut in the middle: the entries before it are closed, the current one aborted, then `ArchiveError` |
| `test_decrypt` | `TestGcmDecryptor`, fakes | `DecryptingSink` fed in pieces of 1 byte, 7 bytes and 1 MiB gives the plaintext and closes the inner sink. A tampered file: the inner sink is aborted, never closed, and `DecryptError` is raised. A wrong key. A file cut short. A hook that raises with a secret in its text: the text is not in the message. `DecryptingReader`: the same cases, read in pieces. `decrypt_parts` over a mix of encrypted and plain parts gives the plaintext and the plain sizes. A part that is not authentic stops it with `DecryptError`. An `.enc` name that `plain_name` does not rename is copied as it is. `RandomAccessDecryption.read` at offsets 0, 15, 16, 17, the last byte, and across a block edge matches the plaintext. `PlainPartsFile` across encrypted and plain parts: seek, read, the end. `open_plaintext` with `TestGcmDecryptor` gives random access, with `StreamOnlyDecryptor` the spool; with no encrypted part, the source itself. A tampered part with random access: reads still give bytes, and `verify()` raises `DecryptError`. A hook that raises in `random_access` or `read`: `DecryptError`, without its text. A subclass that misses an abstract method cannot be made. `Ciphertext.read` past its `size` raises. Each object's calls come from one thread |
| `test_partsets` (more) | names | `x.z01.enc`, `x.z02.enc`, `x.zip.enc` group into `x.zip`. `x.7z.001.enc` with `x.7z.002` (plain) group into `x.7z`. Without `plain_name`, `.enc` names are singles |
| `test_readers_over_download` | mock server, `DownloadSession` | Each outer archive (split 7z, spanned zip, tar.gz, tar.xz, encrypted 7z, AES zip) detected and read from the session's file while it downloads, with every member matching. The spanned zip uses the spec's part sizes. `bugreport-7z-split-enc` with `TestGcmDecryptor`: the 7z is listed before the download ends (its header read at random from the last part), its members match, and `verify()` passes after the last chunk. The same with `StreamOnlyDecryptor`: `decrypt_parts` follows the download, and the 7z read from the spool matches. Among the members, `android/modem.z01.enc` … read through `DecryptingSink`s, grouped by plain name, and joined, read as a spanned zip, and `android/tampered.log.enc` fails with `DecryptError` |

No browser is needed.

## 7. Left for later phases

- Recursion, the filter, the sniffing sink, spooling of inner archives and
  joining inner part sets: phase 03. That phase also decides where
  `open_plaintext` spools to, wraps each sink of an entry that `plain_name`
  renames in a `DecryptingSink`, and with random access runs `verify()` on a
  thread of its own and holds every leaf of the version until it passes.
- Leaves under an encrypted file already written when its `finish` fails:
  phase 03 removes them (R-TX-8b, R-TX-8c). They can only exist if an
  encrypted inner archive is streamed rather than spooled.
- Streaming an inner tar.gz without spooling it. That needs a pipe between a
  sink and a reader on another thread: phase 03 decides.
- Formats not in R-TX-1 (rar, plain `.gz` of one file, `.bz2`, `.zst`).
- A `7z` subprocess in place of `py7zr` (R-NF-6), if phase 06 finds `py7zr` too
  slow.

## 8. As built

Where the code differs from the sections above, and why.

| # | Difference | Why |
|---|---|---|
| 1 | 7z closes each sink when py7zr closes the member (`Py7zIO.close`), not all at the end | py7zr calls it only after the member's CRC passed; one sink open at a time |
| 2 | `extract_into` sends any `ArchiveError` from the blocks, `sink.write` or `sink.close` to `visitor.failed`, then `abort()` | No separate `EntryError`; a `DecryptError` from `DecryptingSink.close` fails that entry only. `abort()` after `close()` is a no-op |
| 3 | `DecryptingSink` and `DecryptingReader` take `path=""` | For error messages |
| 4 | `order_parts` of one name that is not a set raises `ValueError` | As the text of §3.4 says |
| 5 | `detect`: a gzip or xz whose first 512 bytes unpack to zeros is an empty tar; a plain tar of zeros is `None` | A plain zero-filled file cannot be told from an empty tar |
| 6 | `PlainPartsFile.readinto` serves one piece, at most 64 KiB, per call; `Plaintext.file` wraps it in a `BufferedReader` | Filling the whole buffer across parts made one read wait for the whole download |
| 7 | `open_archive(SPANNED_ZIP)` without `part_sizes` treats the file as one part | Wrong offsets then fail per entry on CRC, not silently |
| 8 | `SpannedZipView` raises `MissingPart` when no end record is found | That is how a missing `.zip` part shows |
| 9 | The `.enc` fixtures are in the shared tree, not the broken tree | Phase 01's `test_broken_report_lacks_parts` expects one failure only |
| 10 | `Part.name` is `str \| None` but always set after `__post_init__` | A dataclass field cannot be narrowed |
| 11 | `mypy` and `pycryptodomex` are dev dependencies; `py7zr`, `pyzipper` run-time; Phase 01 tests got type-only fixes | mypy was not installed; Phase 01 had 7 type errors |

Known limits, for later phases:

- A tar cut exactly at an entry boundary reads as complete: `tarfile` in stream
  mode cannot tell it from the end. Outer archives are size-checked by the
  download, so this only matters for a broken source or inner tar; phase 03 can
  check that the compressed stream reached its end.
- py7zr rejects `..` or absolute member names with `Bad7zFile`, so one bad name
  fails the whole 7z, not one entry.
- 7z symlinks are skipped (`NullIO`): regular files only.
- How little py7zr reads of a large 7z while it downloads is not measured: phase 06.
- A hook's `RemoteFileSystemError` (e.g. a failed download inside
  `read_cipher`) passes through; any other hook error becomes `DecryptError`
  `from None`, so its text never reaches a message or traceback.

