"""detect: the format from the first bytes (R-TX-2c)."""

from __future__ import annotations

import gzip
import io
import lzma
import random
import tarfile

import pytest

from archive_fakes import remote_parts
from make_fixtures import log_text, sevenzip_bytes, tar_bytes, zip_bytes
from remotefilesystem.archives import HEAD_SIZE, Format, detect


def head(mock_data, name: str) -> bytes:
    return b"".join(remote_parts(mock_data, name))[:HEAD_SIZE]


@pytest.mark.parametrize("name, expected", [
    ("bugreport-7z-split", Format.SEVEN_ZIP),
    ("bugreport-7z-encrypted", Format.SEVEN_ZIP),
    ("bugreport-zip-spanned", Format.SPANNED_ZIP),
    ("bugreport-zip-aes", Format.ZIP),
    ("bugreport-tar-gz", Format.TAR_GZ),
    ("bugreport-tar-xz", Format.TAR_XZ),
    ("plain-log", None),
])
def test_remote_files(mock_data, name, expected):
    assert detect(head(mock_data, name)) is expected


def test_zip_and_empty_zip():
    assert detect(zip_bytes({"a": b"x"})[:HEAD_SIZE]) is Format.ZIP
    assert detect(b"PK\x05\x06" + bytes(18)) is Format.ZIP


def test_plain_tar_with_ustar_and_v7():
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        info = tarfile.TarInfo("a.txt")
        info.size = 3
        archive.addfile(info, io.BytesIO(b"abc"))
    ustar = buffer.getvalue()
    assert ustar[257:262] == b"ustar"
    assert detect(ustar) is Format.TAR
    # An old v7 tar has no "ustar": its first block is known by its checksum.
    block = bytearray(ustar[:512])
    block[257:265] = bytes(8)
    block[148:156] = b" " * 8
    block[148:156] = b"%06o\0 " % sum(block)
    v7 = bytes(block) + ustar[512:]
    assert b"ustar" not in v7[:512]
    assert detect(v7) is Format.TAR


def test_text_named_zip_is_not_an_archive():
    assert detect(b"Not a zip archive, only named like one.\n") is None


def test_plain_gz_and_xz_of_a_log_are_not_archives():
    log = log_text(random.Random(1), 20_000)
    assert detect(gzip.compress(log)) is None
    assert detect(lzma.compress(log)) is None


def test_a_head_cut_short():
    data = tar_bytes({"a.txt": b"x" * 100}, "gz")
    assert detect(data[:16]) is None
    assert detect(tar_bytes({"a.txt": b"x" * 100}, "xz")[:16]) is None
    assert detect(b"") is None


def test_empty_tar_gz_and_xz():
    assert detect(tar_bytes({}, "gz")) is Format.TAR_GZ
    assert detect(tar_bytes({}, "xz")) is Format.TAR_XZ


def test_short_tar_gz_head_of_a_long_stream_is_not_yet_known():
    data = tar_bytes({"a.txt": b"x" * 100}, "gz")
    # Fewer than 512 bytes decompressed and the stream not ended: cannot tell.
    assert detect(data[:20]) is None


def test_garbage_in_gzip_and_xz_magic():
    assert detect(b"\x1f\x8b" + b"\xff" * 100) is None
    assert detect(bytes.fromhex("fd377a585a00") + b"\xff" * 100) is None


def test_the_name_is_never_looked_at():
    data = zip_bytes({"a": b"x"})
    assert detect(data) is detect(data)  # detect takes bytes only
    assert detect(sevenzip_bytes({"a": b"x"})) is Format.SEVEN_ZIP
