"""Zip, whole or spanned, with ZipCrypto or AES passwords."""

from __future__ import annotations

import zipfile
import zlib
from collections.abc import Iterator
from typing import BinaryIO

import pyzipper

from remotefilesystem.errors import ArchiveError, MissingPart, NotAnArchive, WrongPassword

from ._formats import Format
from ._model import BLOCK_SIZE, Entry, PasswordOnce, Visitor, clean_path, extract_into
from ._spanned import SpannedZipView

_AES_METHOD = 99
_ENCRYPTED_FLAG = 0x1


class ZipReader:
    """Reads the entries of a zip in the order of their local headers.

    Opens the central directory at once: ``NotAnArchive`` if it is damaged, and
    ``MissingPart`` for a spanned zip with parts missing. A wrong or missing
    password fails the entry (``visitor.failed``), and the next is read.
    """

    def __init__(self, file: BinaryIO, password: PasswordOnce | None = None,
                 spanned_part_sizes: list[int] | None = None) -> None:
        self.format = Format.ZIP if spanned_part_sizes is None else Format.SPANNED_ZIP
        self._password = password or PasswordOnce(None)
        self._source: BinaryIO = (file if spanned_part_sizes is None
                                  else SpannedZipView(file, spanned_part_sizes))  # type: ignore[assignment]
        self._zip = self._open()
        self._infos = sorted((info for info in self._zip.infolist() if not info.is_dir()),
                             key=lambda info: info.header_offset)

    def _open(self) -> zipfile.ZipFile:
        try:
            archive = zipfile.ZipFile(self._source)
            if any(info.compress_type == _AES_METHOD for info in archive.infolist()):
                archive = pyzipper.AESZipFile(self._source)
            return archive
        except (MissingPart, NotAnArchive):
            raise
        except (zipfile.BadZipFile, EOFError, OSError, ValueError) as error:
            raise NotAnArchive(f"not a readable zip ({type(error).__name__})") from None

    def list(self) -> list[Entry]:
        return [_entry(info) for info in self._infos]

    def extract(self, visitor: Visitor) -> None:
        for info in self._infos:
            entry = _entry(info)
            extract_into(visitor, entry, lambda info=info: self._blocks(info))  # type: ignore[misc]

    def _blocks(self, info: zipfile.ZipInfo) -> Iterator[bytes]:
        encrypted = bool(info.flag_bits & _ENCRYPTED_FLAG)
        password = None
        if encrypted:
            text = self._password()
            if text is None:
                raise WrongPassword("the entry is encrypted and there is no password")
            password = text.encode()
        try:
            with self._zip.open(info, pwd=password) as stream:
                while block := stream.read(BLOCK_SIZE):
                    yield block
        except (RuntimeError, zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError) as error:
            if encrypted:
                raise WrongPassword("wrong password, or the entry is damaged") from None
            raise ArchiveError(f"the entry cannot be read ({type(error).__name__})") from None


def _entry(info: zipfile.ZipInfo) -> Entry:
    return Entry(clean_path(info.filename), info.file_size, bool(info.flag_bits & _ENCRYPTED_FLAG))
