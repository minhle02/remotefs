"""7z, solid or not, with or without a password, through ``py7zr``."""

from __future__ import annotations

from typing import BinaryIO

import py7zr
import py7zr.exceptions
import py7zr.io
from py7zr.helpers import get_sanitized_output_path

from remotefilesystem.errors import ArchiveError, NotAnArchive, WrongPassword

from ._formats import Format
from ._model import Entry, PasswordOnce, Sink, Visitor, clean_path

_WRONG_PASSWORD = "wrong password, or the archive is damaged"


class _SinkIO(py7zr.io.Py7zIO):
    """What ``py7zr`` writes one member into: a visitor's sink."""

    def __init__(self, sink: Sink, factory: _Factory) -> None:
        self._sink = sink
        self._factory = factory
        self._size = 0

    def write(self, s: bytes | bytearray) -> int:
        self._sink.write(bytes(s))
        self._size += len(s)
        return len(s)

    def read(self, size: int | None = None) -> bytes:
        return b""

    def seek(self, offset: int, whence: int = 0) -> int:
        return 0

    def seekable(self) -> bool:
        return False

    def flush(self) -> None:
        pass

    def size(self) -> int:
        return self._size

    def close(self) -> None:
        """``py7zr`` calls this when the member is whole and its CRC passed."""
        self._factory.forget(self)
        try:
            self._sink.close()
        except BaseException:
            self._sink.abort()
            raise

    def abort(self) -> None:
        self._sink.abort()


class _Factory(py7zr.io.WriterFactory):
    """Gives ``py7zr`` a writer for each member: the visitor's sink, or nothing."""

    def __init__(self, visitor: Visitor, entries: dict[str, Entry]) -> None:
        self._visitor = visitor
        self._entries = entries
        self._open: list[_SinkIO] = []

    def create(self, filename: str) -> py7zr.io.Py7zIO:
        entry = self._entries.get(filename)
        if entry is None or not self._visitor.wants(entry):
            return py7zr.io.NullIO()
        writer = _SinkIO(self._visitor.open(entry), self)
        self._open.append(writer)
        return writer

    def forget(self, writer: _SinkIO) -> None:
        self._open.remove(writer)

    def abort_open(self) -> None:
        open_, self._open = self._open, []
        for writer in open_:
            writer.abort()


class SevenZipReader:
    """Reads a 7z with ``py7zr``, on the caller's thread.

    The header is read at once. A 7z cannot go on after an error inside a solid
    block, so every error while extracting is the archive's: the sinks still
    open are aborted and ``ArchiveError`` is raised. With a password, an
    error while opening or decoding is ``WrongPassword``.
    """

    format = Format.SEVEN_ZIP

    def __init__(self, file: BinaryIO, password: PasswordOnce | None = None) -> None:
        self._file = file
        self._password = password or PasswordOnce(None)
        self._used: str | None = None
        try:
            self._archive = self._open(None)
        except py7zr.exceptions.PasswordRequired:
            self._archive = self._open_with_password()
        except Exception as error:
            raise NotAnArchive(f"not a readable 7z ({type(error).__name__})") from None
        self._entries = self._index()

    def _open(self, password: str | None) -> py7zr.SevenZipFile:
        self._file.seek(0)
        return py7zr.SevenZipFile(self._file, password=password)

    def _open_with_password(self) -> py7zr.SevenZipFile:
        password = self._password()
        if password is None:
            raise WrongPassword("the archive is encrypted and there is no password") from None
        try:
            archive = self._open(password)
        except Exception:
            raise WrongPassword(_WRONG_PASSWORD) from None
        self._used = password
        return archive

    def _index(self) -> dict[str, Entry]:
        """The regular files, by the name ``py7zr`` gives to their writer."""
        entries: dict[str, Entry] = {}
        seen: dict[str, int] = {}
        encrypted = self._archive.needs_password()
        self.files: list[Entry] = []
        for member in self._archive.files:
            name = member.filename
            if name not in seen:
                seen[name] = 0
            else:  # py7zr renames a repeated name for its writer
                name = f"{name}_{seen[name]}"
                seen[member.filename] += 1
            if (member.is_directory or member.is_symlink or member.is_socket
                    or member.is_junction):
                continue
            entry = Entry(clean_path(member.filename), member.uncompressed, encrypted)
            self.files.append(entry)
            try:
                entries[get_sanitized_output_path(name, None).as_posix()] = entry
            except py7zr.exceptions.ArchiveError:
                pass  # an unsafe name: extraction fails on it, as it must
        return entries

    def list(self) -> list[Entry]:
        return list(self.files)

    def extract(self, visitor: Visitor) -> None:
        if self._archive.needs_password() and self._used is None:
            self._archive = self._open_with_password()
        factory = _Factory(visitor, self._entries)
        try:
            self._archive.extract(factory=factory)
        except ArchiveError:
            factory.abort_open()
            raise
        except BaseException as error:
            factory.abort_open()
            if not isinstance(error, Exception):
                raise
            if self._archive.needs_password():
                raise WrongPassword(_WRONG_PASSWORD) from None
            raise ArchiveError(f"the 7z cannot be read ({type(error).__name__})") from None
        factory.abort_open()
