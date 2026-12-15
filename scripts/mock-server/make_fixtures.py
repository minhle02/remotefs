"""Generate mock remote files for the Remote File System tests.

Each remote file is a bug report in one of the supported layouts, with nested
archives inside it, and an entry in ``manifest.json`` that says what a correct
transcoder stores: every leaf's entry path, size and SHA-256, and the entries
that must fail.

    uv run scripts/mock-server/make_fixtures.py --out scripts/mock-server/data
    uv run scripts/mock-server/make_fixtures.py --log-size 64MiB   # for timing

The content comes from a seeded generator: the same seed and sizes give the
same leaves. (The archive bytes may still differ, e.g. gzip's timestamp.)
"""

from __future__ import annotations

import argparse
import bisect
import hashlib
import io
import json
import math
import random
import re
import shutil
import struct
import tarfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

import py7zr
import pyzipper
from Cryptodome.Cipher import AES

PASSWORD = "secret"
# The key of the test file-level encryption: AES-256-GCM, each file as
# ``nonce (12 bytes) | ciphertext | tag (16 bytes)``, the nonce made from the file's name.
FILE_KEY = bytes(range(32))
FIXED_DATE = (2026, 12, 14, 10, 0, 0)
FIXED_MTIME = 1_797_242_400  # 2026-12-14 10:00:00 UTC
DEFAULT_OUT = Path(__file__).parent / "data"


# --- Content -------------------------------------------------------------------

_TAGS = ["ActivityManager", "WindowManager", "PackageManager", "AudioFlinger",
         "SurfaceFlinger", "ConnectivityService", "Telephony", "BluetoothAdapter",
         "InputDispatcher", "PowerManagerService", "chatty", "kernel"]
_MESSAGES = [
    "Start proc {pid}:com.example.app{n}/u0a{n} for activity {{com.example.app{n}/.Main}}",
    "Displayed com.example.app{n}/.Main: +{ms}ms",
    "Waited long enough for: ServiceRecord{{{hex} u0 com.example.svc{n}}}",
    "uid={n} identical {ms} lines",
    "setRequestedOrientation: {n} token={hex}",
    "onRadioStateChanged: state=RADIO_ON serial={hex}",
    "binder: {pid}:{n} transaction failed 29189/-22, size {ms}-{n}",
]


def log_text(rng: random.Random, size: int) -> bytes:
    """Log lines in logcat style, about ``size`` bytes. Compresses about 4-6x."""
    out = io.StringIO()
    written = 0
    seconds = float(rng.randrange(86_400))
    while written < size:
        seconds += rng.random() * 0.05
        h, rem = divmod(int(seconds) % 86_400, 3600)
        m, s = divmod(rem, 60)
        message = rng.choice(_MESSAGES).format(
            pid=rng.randrange(100, 32_000), n=rng.randrange(1000),
            ms=rng.randrange(5000), hex=f"{rng.getrandbits(32):08x}")
        line = (f"12-14 {h:02d}:{m:02d}:{s:02d}.{int(seconds * 1000) % 1000:03d} "
                f"{rng.randrange(100, 32_000):5d} {rng.randrange(100, 32_000):5d} "
                f"{rng.choice('VDIWE')} {rng.choice(_TAGS)}: {message}\n")
        out.write(line)
        written += len(line)
    return out.getvalue().encode()


# --- Archive writers -----------------------------------------------------------

def tar_bytes(files: dict[str, bytes], compression: str) -> bytes:
    """A tar archive, compressed with ``"gz"`` or ``"xz"``, its files sorted by name."""
    return tar_in_order(sorted(files.items()), compression)


def tar_in_order(files: list[tuple[str, bytes]], compression: str) -> bytes:
    """A tar archive with its files in the order given, names as given (a name may repeat)."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode=f"w:{compression}") as archive:  # type: ignore[call-overload]
        for name, data in files:
            info = tarfile.TarInfo(name)
            info.size, info.mtime, info.mode = len(data), FIXED_MTIME, 0o644
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def zip_bytes(files: dict[str, bytes], zip64: bool = False) -> bytes:
    """A zip archive. ZIP64 records only where a count needs them, and only if ``zip64``."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED, allowZip64=zip64) as archive:
        for name, data in sorted(files.items()):
            info = zipfile.ZipInfo(name, FIXED_DATE)
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, data)
    return buffer.getvalue()


def aes_zip_bytes(files: dict[str, bytes], password: str) -> bytes:
    """A zip archive whose entries are encrypted with WinZip AES-256."""
    buffer = io.BytesIO()
    with pyzipper.AESZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED,
                             encryption=pyzipper.WZ_AES) as archive:
        archive.setpassword(password.encode())
        archive.setencryption(pyzipper.WZ_AES, nbits=256)
        for name, data in sorted(files.items()):
            info = archive.zipinfo_cls(name, FIXED_DATE)
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, data)
    return buffer.getvalue()


def encrypt_file(data: bytes, name: str, key: bytes = FILE_KEY) -> bytes:
    """The test file-level encryption: ``nonce | AES-256-GCM ciphertext | tag``."""
    nonce = hashlib.sha256(name.encode()).digest()[:12]
    cipher = AES.new(key, AES.MODE_GCM, nonce=nonce)
    ciphertext, tag = cipher.encrypt_and_digest(data)
    return nonce + ciphertext + tag


def sevenzip_bytes(files: dict[str, bytes], password: str | None = None) -> bytes:
    """A solid 7z archive (LZMA2); with a password, AES with encrypted headers."""
    buffer = io.BytesIO()
    with py7zr.SevenZipFile(buffer, "w", password=password,
                            header_encryption=password is not None) as archive:
        for name, data in sorted(files.items()):
            archive.writestr(data, name)
    return buffer.getvalue()


def split_raw(data: bytes, parts: int, name: str) -> list[tuple[str, bytes]]:
    """Cut an archive into ``parts`` pieces as 7-Zip does: name.001, name.002, ..."""
    size = math.ceil(len(data) / parts)
    pieces = [data[i:i + size] for i in range(0, len(data), size)]
    if len(pieces) < 2:
        raise ValueError(f"{name}: {len(data)} bytes is too small to split")
    return [(f"{name}.{i:03d}", piece) for i, piece in enumerate(pieces, 1)]


_SPLIT_SIGNATURE = b"PK\x07\x08"
_CENTRAL_HEADER = b"PK\x01\x02"
_END_OF_CENTRAL_DIR = b"PK\x05\x06"
_ZIP64_END = b"PK\x06\x06"
_ZIP64_LOCATOR = b"PK\x06\x07"


def spanned_zip(data: bytes, parts: int, stem: str) -> list[tuple[str, bytes]]:
    """Turn a one-file zip into a spanned zip: stem.z01, stem.z02, ..., stem.zip.

    As Info-ZIP's ``zip -s`` writes it (APPNOTE 8.5): the first part starts with
    the split signature, and every position in the central directory and in the
    end records (ZIP64 ones too) is a part number and an offset from the start
    of that part. No bytes move; only those fields are rewritten. The entries
    themselves must not need ZIP64 fields.
    """
    end = data.rfind(_END_OF_CENTRAL_DIR)
    (_, _, _, _, entries, cd_size, cd_offset, _) = struct.unpack_from("<IHHHHIIH", data, end)
    zip64_at = data.rfind(_ZIP64_END, 0, end)
    if zip64_at >= 0:
        (_, _, _, _, _, _, _, entries, cd_size, cd_offset) = struct.unpack_from(
            "<4sQHHIIQQQQ", data, zip64_at)
    first_end = zip64_at if zip64_at >= 0 else end

    stream = bytearray(_SPLIT_SIGNATURE + data)
    shift = len(_SPLIT_SIGNATURE)
    first_end += shift
    end += shift
    size = math.ceil(len(stream) / parts)
    starts = list(range(0, len(stream), size))
    while len(starts) > 1 and starts[-1] > first_end:  # the end records stay in the last part
        starts.pop()
    if len(starts) < 2:
        raise ValueError(f"{stem}: {len(data)} bytes is too small to span")
    last = len(starts) - 1

    def part_of(position: int) -> int:
        return bisect.bisect_right(starts, position) - 1

    position = cd_offset + shift
    entries_in_last = 0
    for _ in range(entries):
        if stream[position:position + 4] != _CENTRAL_HEADER:
            raise ValueError("central directory not where the end record says")
        name_len, extra_len, comment_len = struct.unpack_from("<HHH", stream, position + 28)
        local = struct.unpack_from("<I", stream, position + 42)[0]
        if local == 0xFFFFFFFF:
            raise ValueError("entries with ZIP64 offsets are not handled")
        local += shift
        part = part_of(local)
        struct.pack_into("<H", stream, position + 34, part)
        struct.pack_into("<I", stream, position + 42, local - starts[part])
        entries_in_last += part_of(position) == last
        position += 46 + name_len + extra_len + comment_len

    cd_start = cd_offset + shift
    cd_part = part_of(cd_start)
    if zip64_at >= 0:
        zip64_at += shift
        struct.pack_into("<II", stream, zip64_at + 16, last, cd_part)
        struct.pack_into("<Q", stream, zip64_at + 24, entries_in_last)
        struct.pack_into("<Q", stream, zip64_at + 48, cd_start - starts[cd_part])
        struct.pack_into("<IQI", stream, zip64_at + 56 + 4, last, zip64_at - starts[last], last + 1)
        struct.pack_into("<HHHH", stream, end + 4, last, cd_part, min(entries_in_last, 0xFFFF),
                         0xFFFF)
        struct.pack_into("<I", stream, end + 16, 0xFFFFFFFF)
    else:
        struct.pack_into("<HHHHII", stream, end + 4, last, cd_part, entries_in_last,
                         entries, cd_size, cd_start - starts[cd_part])

    bounds = starts + [len(stream)]
    return [(f"{stem}.zip" if i == last else f"{stem}.z{i + 1:02d}",
             bytes(stream[bounds[i]:bounds[i + 1]])) for i in range(len(starts))]


# --- The bug report ------------------------------------------------------------

@dataclass
class Tree:
    """What goes into an outer archive, and what a transcoder stores from it."""
    members: dict[str, bytes] = field(default_factory=dict)  # files of the outer archive
    leaves: dict[str, bytes] = field(default_factory=dict)   # entry path -> content
    failed: list[str] = field(default_factory=list)          # entry paths that fail


def build_tree(rng: random.Random, log_size: int, broken: bool = False) -> Tree:
    """The files of one bug report: logs in nested archives of every kind.

    android/logcat001.tar.gz        logcat.txt, events.txt
    android/logcat002.tar.gz        logcat.txt, anr/traces.zip (traces.txt, tombstone_00.txt)
    android/radio.7z.001 .. .003    a raw split 7z: radio.log
    android/kernel.z01 .. .zip      a spanned zip: dmesg.txt, last_kmsg.txt
    android/notes.zip               text named like a zip: stored as a leaf
    qnx/qnx01.tar.xz                slog2.txt
    README.txt                      plain
    android/modem.z01.enc ..        a spanned zip (dmesg-like modem.log), each part
      .z02.enc, .zip.enc            encrypted on its own (R-TX-8)
    android/logcat003.tar.gz.enc    an encrypted tar.gz: logcat.txt
    android/tampered.log.enc        encrypted, one ciphertext byte flipped: must fail
    android/broken.7z.001           only with broken: parts 2 and 3 are missing
    """
    tree = Tree()

    def log() -> bytes:
        return log_text(rng, log_size)

    inner = {"logcat.txt": log(), "events.txt": log()}
    tree.members["android/logcat001.tar.gz"] = tar_bytes(inner, "gz")
    tree.leaves.update({f"android/logcat001.tar.gz/{k}": v for k, v in inner.items()})

    traces = {"traces.txt": log(), "tombstone_00.txt": log()}
    inner = {"logcat.txt": log(), "anr/traces.zip": zip_bytes(traces)}
    tree.members["android/logcat002.tar.gz"] = tar_bytes(inner, "gz")
    tree.leaves["android/logcat002.tar.gz/logcat.txt"] = inner["logcat.txt"]
    tree.leaves.update({f"android/logcat002.tar.gz/anr/traces.zip/{k}": v
                        for k, v in traces.items()})

    inner = {"radio.log": log()}
    for name, data in split_raw(sevenzip_bytes(inner), 3, "android/radio.7z"):
        tree.members[name] = data
    tree.leaves["android/radio.7z/radio.log"] = inner["radio.log"]

    inner = {"dmesg.txt": log(), "last_kmsg.txt": log()}
    for name, data in spanned_zip(zip_bytes(inner), 3, "android/kernel"):
        tree.members[name] = data
    tree.leaves.update({f"android/kernel.zip/{k}": v for k, v in inner.items()})

    notes = b"Not a zip archive, only named like one.\n"
    tree.members["android/notes.zip"] = notes
    tree.leaves["android/notes.zip"] = notes

    inner = {"slog2.txt": log()}
    tree.members["qnx/qnx01.tar.xz"] = tar_bytes(inner, "xz")
    tree.leaves["qnx/qnx01.tar.xz/slog2.txt"] = inner["slog2.txt"]

    readme = b"Bug report generated by make_fixtures.py\n"
    tree.members["README.txt"] = readme
    tree.leaves["README.txt"] = readme

    if not broken:
        _add_encrypted_files(tree, rng, log_size)
    if broken:
        first, *_ = split_raw(sevenzip_bytes({"lost.log": log()}), 3, "android/broken.7z")
        tree.members[first[0]] = first[1]
        tree.failed.append("android/broken.7z")
    return tree


def _add_encrypted_files(tree: Tree, rng: random.Random, log_size: int) -> None:
    """Files encrypted one by one (R-TX-8), and what a transcoder stores from them."""
    def log() -> bytes:
        return log_text(rng, log_size)

    inner = {"modem.log": log(), "modem_crash.txt": log()}
    for name, data in spanned_zip(zip_bytes(inner), 3, "android/modem"):
        tree.members[name + ".enc"] = encrypt_file(data, name)
    tree.leaves.update({f"android/modem.zip/{k}": v for k, v in inner.items()})

    inner = {"logcat.txt": log()}
    tree.members["android/logcat003.tar.gz.enc"] = encrypt_file(
        tar_bytes(inner, "gz"), "android/logcat003.tar.gz")
    tree.leaves["android/logcat003.tar.gz/logcat.txt"] = inner["logcat.txt"]

    tampered = bytearray(encrypt_file(log(), "android/tampered.log"))
    tampered[12 + 10] ^= 0x01
    tree.members["android/tampered.log.enc"] = bytes(tampered)
    tree.failed.append("android/tampered.log")


# --- Fixtures for the transcoder (phase 03) -----------------------------------------

_CHAIN_FORMATS = [("zip", lambda files: zip_bytes(files)),
                  ("tar.gz", lambda files: tar_bytes(files, "gz")),
                  ("7z", lambda files: sevenzip_bytes(files))]
CHAIN_LENGTH = 9


def nested_deep_tree() -> Tree:
    """A 7z holding a zip, holding a tar.gz, holding a 7z ... ``CHAIN_LENGTH`` archives down.

    Archive k holds ``note<k>.txt`` and archive k+1. The remote file is depth 0, so
    archives 1 to 8 are read (the default limit) and the 9th is stored as a leaf.
    """
    def name(k: int) -> str:
        return f"a{k}.{_CHAIN_FORMATS[(k - 1) % len(_CHAIN_FORMATS)][0]}"

    levels: dict[int, bytes] = {}
    for k in range(CHAIN_LENGTH, 0, -1):    # from the innermost out, each built once
        files = {f"note{k}.txt": f"note of level {k}\n".encode() * 40}
        if k < CHAIN_LENGTH:
            files[name(k + 1)] = levels[k + 1]
        levels[k] = _CHAIN_FORMATS[(k - 1) % len(_CHAIN_FORMATS)][1](files)

    tree = Tree(members={name(1): levels[1]})
    # The leaves: each level's note, and the last archive as it is.
    chain = [name(k) for k in range(1, CHAIN_LENGTH + 1)]
    for k in range(1, CHAIN_LENGTH):
        tree.leaves["/".join([*chain[:k], f"note{k}.txt"])] = f"note of level {k}\n".encode() * 40
    tree.leaves["/".join(chain)] = levels[CHAIN_LENGTH]
    return tree


def nested_sets_tree(rng: random.Random, log_size: int) -> Tree:
    """A tar.gz of inner part sets, in an order that is not the archive order.

    logs/a.7z.002, a.7z.001, a.7z.003   whole, out of order        -> logs/a.7z/a.log
    logs/b.z01, b.z02, b.zip            a spanned zip              -> logs/b.zip/b.log
    logs/c.7z.001, c.7z.003             part 2 is missing          -> fails: logs/c.7z
    logs/d.z01                          no d.zip                   -> fails: logs/d.zip
    logs/solo.zip                       a zip, alone               -> logs/solo.zip/solo.log
    rot/trace.001, trace.002            text, not an archive       -> two leaves
    """
    tree = Tree()
    members: dict[str, bytes] = {}

    def log() -> bytes:
        return log_text(rng, log_size)

    a = {"a.log": log()}
    a_parts = dict(split_raw(sevenzip_bytes(a), 3, "logs/a.7z"))
    for name in ("logs/a.7z.002", "logs/a.7z.001", "logs/a.7z.003"):
        members[name] = a_parts[name]
    tree.leaves["logs/a.7z/a.log"] = a["a.log"]

    b = {"b.log": log()}
    for name, data in spanned_zip(zip_bytes(b), 3, "logs/b"):
        members[name] = data
    tree.leaves["logs/b.zip/b.log"] = b["b.log"]

    c_parts = split_raw(sevenzip_bytes({"c.log": log()}), 3, "logs/c.7z")
    members[c_parts[0][0]] = c_parts[0][1]
    members[c_parts[2][0]] = c_parts[2][1]
    tree.failed.append("logs/c.7z")

    d_parts = spanned_zip(zip_bytes({"d.log": log()}), 3, "logs/d")
    members[d_parts[0][0]] = d_parts[0][1]
    tree.failed.append("logs/d.zip")

    solo = {"solo.log": log()}
    members["logs/solo.zip"] = zip_bytes(solo)
    tree.leaves["logs/solo.zip/solo.log"] = solo["solo.log"]

    for name in ("rot/trace.001", "rot/trace.002"):
        members[name] = log()[:2000]
        tree.leaves[name] = members[name]

    tree.members = members
    return tree


def fake_archives_tree(rng: random.Random, log_size: int) -> Tree:
    """Names and magic that promise an archive that is not there: all stored as they are."""
    text = b"Not a zip archive, only named like one.\n"
    cut = sevenzip_bytes({"x.log": log_text(rng, log_size)})
    cut = cut[:len(cut) // 2]
    tree = Tree(members={"notreally.zip": text, "cut.7z": cut,
                         "empty.tar.gz": tar_bytes({}, "gz")})
    tree.leaves = {"notreally.zip": text, "cut.7z": cut}   # empty.tar.gz: an archive, no leaf
    return tree


def unsafe_names_items(rng: random.Random) -> tuple[list[tuple[str, bytes]], Tree]:
    """The members of a tar, in order, with names that must not be trusted.

    ``../evil``, ``/abs``, ``C:/x`` fail; ``a//b/./c`` is stored as ``a/b/c``; the second
    ``dup.txt`` and ``log.txt`` (``Log.txt`` is first) are skipped.
    """
    def text(label: str) -> bytes:
        return (label + "\n").encode() * 20

    items = [("ok.txt", text("ok")), ("../evil", text("evil")), ("/abs", text("abs")),
             ("a//b/./c", text("abc")), ("C:/x", text("drive")), ("dup.txt", text("first")),
             ("dup.txt", text("second")), ("Log.txt", text("upper")), ("log.txt", text("lower"))]
    tree = Tree(members={name: data for name, data in items})
    tree.leaves = {"ok.txt": text("ok"), "a/b/c": text("abc"), "dup.txt": text("first"),
                   "Log.txt": text("upper")}
    tree.failed = ["../evil", "/abs", "C:/x", "log.txt"]   # the second dup.txt is a warning only
    return items, tree


def inner_password_tree(rng: random.Random, log_size: int) -> Tree:
    """A zip holding ``secret.7z`` (password ``PASSWORD``) and ``plain.txt``."""
    secret = {"secret.log": log_text(rng, log_size)}
    plain = b"plain beside the secret\n"
    tree = Tree(members={"secret.7z": sevenzip_bytes(secret, PASSWORD), "plain.txt": plain})
    tree.leaves = {"secret.7z/secret.log": secret["secret.log"], "plain.txt": plain}
    return tree


def tamper(parts: list[tuple[str, bytes]], index: int) -> list[tuple[str, bytes]]:
    """The parts with one ciphertext byte of part ``index`` flipped."""
    out = list(parts)
    name, data = out[index]
    flipped = bytearray(data)
    flipped[12 + 10] ^= 0x01
    out[index] = (name, bytes(flipped))
    return out


# --- Remote files and the manifest ---------------------------------------------

def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _remote_file(name: str, kind: str, parts: list[tuple[str, bytes]], tree: Tree,
                 out: Path, password: str | None = None,
                 plaintext_parts: list[bytes] | None = None,
                 inner_password: str | None = None) -> dict:
    folder = out / name
    folder.mkdir(parents=True)
    for part_name, data in parts:
        (folder / part_name).write_bytes(data)
    remote = {
        "name": name,
        "kind": kind,
        "password": password,
        "size": sum(len(data) for _, data in parts),
        "parts": [{"url": f"/{name}/{part_name}", "size": len(data), "sha256": _sha256(data)}
                  for part_name, data in parts],
        "members": {path: {"size": len(data), "sha256": _sha256(data)}
                    for path, data in sorted(tree.members.items())},
        "leaves": {path: {"size": len(data), "sha256": _sha256(data)}
                   for path, data in sorted(tree.leaves.items())},
        "failed": sorted(tree.failed),
    }
    if inner_password is not None:   # for an archive inside the remote file
        remote["inner_password"] = inner_password
    if plaintext_parts is not None:  # each part is encrypted on its own: say what is inside
        remote["plaintext_parts"] = [{"size": len(data), "sha256": _sha256(data)}
                                     for data in plaintext_parts]
    return remote


def generate(out: Path, log_size: int = 256 * 1024, parts: int = 3, seed: int = 1) -> dict:
    """Write every remote file and ``manifest.json`` into ``out``; return the manifest.

    ``out`` must be empty, missing, or a folder this function made before.
    """
    out = Path(out)
    if out.exists():
        if any(out.iterdir()) and not (out / "manifest.json").exists():
            raise ValueError(f"{out} is not empty and was not made by make_fixtures")
        shutil.rmtree(out)
    out.mkdir(parents=True)
    rng = random.Random(seed)

    tree = build_tree(rng, log_size)
    broken = build_tree(rng, log_size, broken=True)
    plain = Tree(leaves={"app.log": log_text(rng, log_size)})

    enc_plain = split_raw(sevenzip_bytes(tree.members), parts, "bugreport.7z")
    enc_parts = [(f"{name}.enc", encrypt_file(data, name)) for name, data in enc_plain]

    files = [
        _remote_file("bugreport-7z-split", "7z",
                     split_raw(sevenzip_bytes(tree.members), parts, "bugreport.7z"), tree, out),
        _remote_file("bugreport-zip-spanned", "zip",
                     spanned_zip(zip_bytes(tree.members), parts, "bugreport"), tree, out),
        _remote_file("bugreport-tar-gz", "tar.gz",
                     [("bugreport.tar.gz", tar_bytes(tree.members, "gz"))], tree, out),
        _remote_file("bugreport-tar-xz", "tar.xz",
                     [("bugreport.tar.xz", tar_bytes(tree.members, "xz"))], tree, out),
        _remote_file("bugreport-7z-encrypted", "7z",
                     [("bugreport.7z", sevenzip_bytes(tree.members, PASSWORD))], tree, out,
                     password=PASSWORD),
        _remote_file("bugreport-zip-aes", "zip",
                     [("bugreport.zip", aes_zip_bytes(tree.members, PASSWORD))], tree, out,
                     password=PASSWORD),
        _remote_file("bugreport-7z-split-enc", "7z", enc_parts, tree, out,
                     plaintext_parts=[data for _, data in enc_plain]),
        _remote_file("bugreport-broken-tar-gz", "tar.gz",
                     [("bugreport.tar.gz", tar_bytes(broken.members, "gz"))], broken, out),
        _remote_file("plain-log", "file", [("app.log", plain.leaves["app.log"])], plain, out),
    ]
    files += _transcoder_fixtures(out, rng, log_size, parts, tree, enc_parts,
                                  [data for _, data in enc_plain])
    manifest = {"seed": seed, "log_size": log_size, "file_key": FILE_KEY.hex(),
                "remote_files": files}
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest


def _transcoder_fixtures(out: Path, rng: random.Random, log_size: int, parts: int, tree: Tree,
                         enc_parts: list[tuple[str, bytes]], enc_plain: list[bytes]) -> list[dict]:
    """The remote files of phase 03. They draw from ``rng`` after the older ones, so those are unchanged."""
    deep = nested_deep_tree()
    sets = nested_sets_tree(rng, log_size)
    fake = fake_archives_tree(rng, log_size)
    items, unsafe = unsafe_names_items(rng)
    inner = inner_password_tree(rng, log_size)

    zip_plain = split_raw(zip_bytes(tree.members), parts, "bugreport.zip")
    zip_enc = [(f"{name}.enc", encrypt_file(data, name)) for name, data in zip_plain]
    zip_plain_parts = [data for _, data in zip_plain]

    files = [
        _remote_file("nested-deep", "7z", [("nested-deep.7z", sevenzip_bytes(deep.members))],
                     deep, out),
        _remote_file("nested-sets", "tar.gz",
                     [("nested-sets.tar.gz", tar_in_order(list(sets.members.items()), "gz"))],
                     sets, out),
        _remote_file("fake-archives", "zip", [("fake-archives.zip", zip_bytes(fake.members))],
                     fake, out),
        _remote_file("bugreport-zip-split-enc", "zip", zip_enc, tree, out,
                     plaintext_parts=zip_plain_parts),
        _remote_file("unsafe-names", "tar.gz", [("unsafe-names.tar.gz", tar_in_order(items, "gz"))],
                     unsafe, out),
        _remote_file("inner-password", "zip", [("inner-password.zip", zip_bytes(inner.members))],
                     inner, out, inner_password=PASSWORD),
    ]
    # The same remote files with one part not authentic.
    for name, kind, good, plain_parts, index in [
            ("bugreport-zip-split-enc-part2-tampered", "zip", zip_enc, zip_plain_parts, 1),
            ("bugreport-zip-split-enc-part3-tampered", "zip", zip_enc, zip_plain_parts, 2),
            ("bugreport-7z-split-enc-part2-tampered", "7z", enc_parts, enc_plain, 1)]:
        remote = _remote_file(name, kind, tamper(good, index), tree, out, plaintext_parts=plain_parts)
        remote["tampered_part"] = index
        files.append(remote)
    return files


def parse_size(text: str) -> int:
    """``"256KiB"``, ``"64MiB"``, ``"1GiB"`` or a number of bytes."""
    match = re.fullmatch(r"(\d+)\s*(|B|KiB|MiB|GiB)", text.strip())
    if not match:
        raise argparse.ArgumentTypeError(f"not a size: {text!r}")
    unit = {"": 1, "B": 1, "KiB": 2**10, "MiB": 2**20, "GiB": 2**30}[match[2]]
    return int(match[1]) * unit


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="output folder (replaced)")
    parser.add_argument("--log-size", type=parse_size, default=256 * 1024,
                        help="size of each log file, e.g. 256KiB, 64MiB (default 256KiB)")
    parser.add_argument("--parts", type=int, default=3,
                        help="parts of each multipart outer archive (default 3)")
    parser.add_argument("--seed", type=int, default=1)
    args = parser.parse_args()
    manifest = generate(args.out, args.log_size, args.parts, args.seed)
    for remote in manifest["remote_files"]:
        print(f"{remote['name']:26} {len(remote['parts'])} part(s) {remote['size']:>12,} bytes"
              f"  {len(remote['leaves'])} leaves")
    print(f"manifest: {args.out / 'manifest.json'}")


if __name__ == "__main__":
    main()
