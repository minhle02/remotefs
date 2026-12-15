"""Telling the format of an archive from its first bytes (R-TX-2c)."""

from __future__ import annotations

import enum
import lzma
import zlib

HEAD_SIZE = 64 * 1024

SEVEN_ZIP_MAGIC = bytes.fromhex("377abcaf271c")
XZ_MAGIC = bytes.fromhex("fd377a585a00")
_TAR_BLOCK = 512
_INFLATE_LIMIT = 4096  # decompress no more of the head than needed to see a tar header


class Format(enum.Enum):
    ZIP = "zip"
    SPANNED_ZIP = "spanned zip"
    SEVEN_ZIP = "7z"
    TAR = "tar"
    TAR_GZ = "tar.gz"
    TAR_XZ = "tar.xz"


def _is_tar_header(block: bytes) -> bool:
    """``ustar`` at byte 257, or a v7 header whose checksum adds up."""
    if block[257:262] == b"ustar":
        return True
    if len(block) < _TAR_BLOCK or block[0] == 0:
        return False
    field = block[148:156].strip(b"\0 ")
    try:
        stored = int(field, 8)
    except ValueError:
        return False
    unsigned = sum(block[:148]) + 8 * 32 + sum(block[156:_TAR_BLOCK])
    signed = (sum(b - 256 if b > 127 else b for b in block[:148]) + 8 * 32
              + sum(b - 256 if b > 127 else b for b in block[156:_TAR_BLOCK]))
    return stored in (unsigned, signed)


def is_tar(head: bytes) -> bool:
    """Whether ``head`` starts with a tar header."""
    return _is_tar_header(head[:_TAR_BLOCK])


def _is_compressed_tar(data: bytes, ended: bool) -> bool:
    """A decompressed head holds a tar: a header, or nothing at all if the stream ended.

    An empty tar is blocks of zeros (or nothing, once compressed).
    """
    if len(data) >= _TAR_BLOCK:
        return _is_tar_header(data[:_TAR_BLOCK]) or not any(data[:_TAR_BLOCK])
    if len(data) >= 262 and data[257:262] == b"ustar":
        return True
    return ended and not any(data)


def _inflate(head: bytes) -> tuple[bytes, bool] | None:
    decompressor = zlib.decompressobj(31)
    try:
        return decompressor.decompress(head, _INFLATE_LIMIT), decompressor.eof
    except zlib.error:
        return None


def _unxz(head: bytes) -> tuple[bytes, bool] | None:
    decompressor = lzma.LZMADecompressor()
    try:
        return decompressor.decompress(head, _INFLATE_LIMIT), decompressor.eof
    except lzma.LZMAError:
        return None


def detect(head: bytes) -> Format | None:
    """The format of an archive from its first bytes (up to ``HEAD_SIZE``), or None.

    The name of the file plays no part. A plain ``.gz`` or ``.xz`` that holds
    no tar is None.
    """
    if head.startswith(SEVEN_ZIP_MAGIC):
        return Format.SEVEN_ZIP
    if head.startswith(b"PK\x07\x08"):
        return Format.SPANNED_ZIP
    if head[:4] in (b"PK\x03\x04", b"PK\x05\x06"):
        return Format.ZIP
    if head.startswith(b"\x1f\x8b"):
        inflated = _inflate(head)
        if inflated is not None and _is_compressed_tar(*inflated):
            return Format.TAR_GZ
        return None
    if head.startswith(XZ_MAGIC):
        unxzed = _unxz(head)
        if unxzed is not None and _is_compressed_tar(*unxzed):
            return Format.TAR_XZ
        return None
    return Format.TAR if is_tar(head) else None
