"""One door to every reader."""

from __future__ import annotations

from typing import BinaryIO

from ._formats import Format
from ._model import ArchiveReader, PasswordOnce, PasswordProvider
from ._sevenzip import SevenZipReader
from ._tar import TarReader
from ._zip import ZipReader


def open_archive(file: BinaryIO, format: Format, *, part_sizes: list[int] | None = None,
                 password: PasswordProvider | None = None) -> ArchiveReader:
    """A reader for ``file``, which holds the archive from its first byte.

    ``part_sizes`` (the size of each part) is for a spanned zip; for any other
    format the parts are one byte space and need no mention. ``password`` is
    called with no arguments, at most once, when an encrypted entry or header
    is met. Raises ``NotAnArchive``, ``MissingPart`` or ``WrongPassword``.
    """
    once = PasswordOnce(password)
    match format:
        case Format.ZIP:
            return ZipReader(file, once)
        case Format.SPANNED_ZIP:
            if part_sizes is None:
                file.seek(0, 2)
                part_sizes = [file.tell()]
            return ZipReader(file, once, spanned_part_sizes=part_sizes)
        case Format.SEVEN_ZIP:
            return SevenZipReader(file, once)
        case Format.TAR | Format.TAR_GZ | Format.TAR_XZ:
            return TarReader(file, format)
