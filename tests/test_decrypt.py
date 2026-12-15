"""File-level decryption (R-TX-8): the adapters, with a real cipher in the test format."""

from __future__ import annotations

import io
import threading
from pathlib import Path

import pytest

from archive_fakes import MemorySink, RecordingVisitor, StreamOnlyDecryptor, TestGcmDecryptor
from fakes import make_bytes
from make_fixtures import FILE_KEY, encrypt_file
from remotefilesystem import Decryption, FileDecryptor, Part, RandomAccessDecryption, RemoteFileSpec
from remotefilesystem.archives import (
    Ciphertext,
    DecryptingReader,
    DecryptingSink,
    Entry,
    PlainPartsFile,
    open_plaintext,
)
from remotefilesystem.archives._plaintext import decrypt_parts
from remotefilesystem.errors import DecryptError

PLAIN = make_bytes(5000, seed=3)


def encrypted(data: bytes = PLAIN, name: str = "f", key: bytes = FILE_KEY) -> bytes:
    return encrypt_file(data, name, key)


def tampered(data: bytes = PLAIN) -> bytes:
    out = bytearray(encrypted(data))
    out[12 + 100] ^= 1
    return bytes(out)


def make_sink() -> tuple[RecordingVisitor, MemorySink]:
    visitor = RecordingVisitor()
    return visitor, visitor.open(Entry("f", None))


def push(data: bytes, step: int, decryptor: TestGcmDecryptor | None = None,
         visitor_sink: tuple[RecordingVisitor, MemorySink] | None = None) -> tuple[RecordingVisitor, DecryptingSink]:
    visitor, inner = visitor_sink or make_sink()
    decryptor = decryptor or TestGcmDecryptor(FILE_KEY)
    sink = DecryptingSink(inner, decryptor.decryption(_spec([b""]), "f"), "f")
    for i in range(0, len(data), step):
        sink.write(data[i:i + step])
    return visitor, sink


def _spec(parts: list[bytes], names: list[str] | None = None) -> RemoteFileSpec:
    names = names or [f"p{i}" for i in range(len(parts))]
    return RemoteFileSpec(id="x", version=1,
                          parts=tuple(Part(f"ref{i}", len(p), n) for i, (p, n) in enumerate(zip(parts, names))),
                          size_in_bytes=sum(len(p) for p in parts))


# --- DecryptingSink --------------------------------------------------------------------

@pytest.mark.parametrize("step", [1, 7, 1024 * 1024])
def test_sink_gives_the_plaintext_and_closes_the_inner_sink(step):
    visitor, sink = push(encrypted(), step)
    sink.close()
    assert visitor.closed == [("f", PLAIN)]
    assert visitor.aborted == []
    visitor.assert_balanced()


def test_sink_with_a_tampered_file_aborts_and_never_closes():
    visitor, sink = push(tampered(), 100)
    with pytest.raises(DecryptError) as caught:
        sink.close()
    assert "f" in caught.value.why
    sink.abort()  # the reader that pushed sends this after the error: no second end
    assert visitor.closed == []
    assert visitor.aborted == ["f"]
    visitor.assert_balanced()


def test_sink_with_a_wrong_key_and_a_file_cut_short():
    visitor, sink = push(encrypt_file(PLAIN, "f", bytes(32)), 100)
    with pytest.raises(DecryptError):
        sink.close()
    assert visitor.closed == [] and visitor.aborted == ["f"]
    visitor, sink = push(encrypted()[:-5], 100)
    with pytest.raises(DecryptError):
        sink.close()
    assert visitor.closed == [] and visitor.aborted == ["f"]
    visitor, sink = push(encrypted()[:5], 100)  # not even a nonce
    with pytest.raises(DecryptError):
        sink.close()
    visitor.assert_balanced()


def test_sink_abort_aborts_the_inner_sink_once():
    visitor, sink = push(encrypted(), 1000)
    sink.abort()
    sink.abort()
    assert visitor.aborted == ["f"] and visitor.closed == []


SECRET = "key-material-0123456789"


class RaisingDecryption(Decryption):
    def __init__(self, where: str) -> None:
        self.where = where

    def update(self, data: bytes) -> bytes:
        if self.where == "update":
            raise ValueError(SECRET)
        return data

    def finish(self) -> bytes:
        if self.where == "finish":
            raise ValueError(SECRET)
        return b""


@pytest.mark.parametrize("where", ["update", "finish"])
def test_a_hook_that_raises_gives_a_message_without_its_text(where):
    visitor, inner = make_sink()
    sink = DecryptingSink(inner, RaisingDecryption(where), "dir/file.log")
    with pytest.raises(DecryptError) as caught:
        sink.write(b"abc")
        sink.close()
    assert SECRET not in str(caught.value) and SECRET not in repr(caught.value.__cause__)
    assert "dir/file.log" in caught.value.why and "ValueError" in caught.value.why
    assert caught.value.__suppress_context__
    assert visitor.aborted == ["f"]


# --- DecryptingReader -------------------------------------------------------------------

def read_in_pieces(reader: io.RawIOBase, step: int) -> bytes:
    out = b""
    while piece := reader.read(step):
        out += piece
    return out


@pytest.mark.parametrize("step", [1, 7, 1024 * 1024])
def test_reader_gives_the_plaintext(step):
    reader = DecryptingReader(io.BytesIO(encrypted()), TestGcmDecryptor(FILE_KEY).decryption(_spec([b""]), "f"), "f")
    assert read_in_pieces(reader, step) == PLAIN
    assert not reader.seekable()


@pytest.mark.parametrize("data", [tampered(), encrypt_file(PLAIN, "f", bytes(32)),
                                  encrypted()[:-5], encrypted()[:5]])
def test_reader_raises_decrypt_error_at_the_end(data):
    reader = DecryptingReader(io.BytesIO(data), TestGcmDecryptor(FILE_KEY).decryption(_spec([b""]), "f"), "f")
    with pytest.raises(DecryptError):
        read_in_pieces(reader, 100)


def test_reader_hook_text_is_not_in_the_message():
    for where in ("update", "finish"):
        reader = DecryptingReader(io.BytesIO(b"abcdef"), RaisingDecryption(where), "f")
        with pytest.raises(DecryptError) as caught:
            reader.read()
        assert SECRET not in str(caught.value)


# --- decrypt_parts ------------------------------------------------------------------------

PART_PLAINS = [make_bytes(3000, 1), make_bytes(2500, 2), make_bytes(100, 3)]


def mixed_parts(tamper_part: int | None = None) -> tuple[RemoteFileSpec, bytes]:
    names = ["a.001.enc", "a.002", "a.003.enc"]
    parts = [encrypted(PART_PLAINS[0], names[0]), PART_PLAINS[1], encrypted(PART_PLAINS[2], names[2])]
    if tamper_part is not None:
        part = bytearray(parts[tamper_part])
        part[20] ^= 1
        parts[tamper_part] = bytes(part)
    return _spec(parts, names), b"".join(parts)


def test_decrypt_parts_over_encrypted_and_plain_parts(tmp_path: Path):
    spec, joined = mixed_parts()
    sizes = decrypt_parts(io.BytesIO(joined), spec, TestGcmDecryptor(FILE_KEY), tmp_path / "spool")
    assert sizes == [3000, 2500, 100]
    assert (tmp_path / "spool").read_bytes() == b"".join(PART_PLAINS)


def test_decrypt_parts_stops_at_a_part_that_is_not_authentic(tmp_path: Path):
    spec, joined = mixed_parts(tamper_part=2)
    with pytest.raises(DecryptError):
        decrypt_parts(io.BytesIO(joined), spec, TestGcmDecryptor(FILE_KEY), tmp_path / "spool")


def test_an_enc_name_that_plain_name_does_not_rename_is_copied_as_is(tmp_path: Path):
    spec = _spec([b"raw bytes"], ["x.enc"])

    class Nothing(TestGcmDecryptor):
        def plain_name(self, name: str) -> str | None:
            return None

    sizes = decrypt_parts(io.BytesIO(b"raw bytes"), spec, Nothing(FILE_KEY), tmp_path / "spool")
    assert sizes == [9] and (tmp_path / "spool").read_bytes() == b"raw bytes"


# --- random access ------------------------------------------------------------------------

def one_part_random_access(data: bytes = PLAIN, name: str = "f") -> RandomAccessDecryption:
    ciphertext_bytes = encrypted(data, name)
    ciphertext = Ciphertext(io.BytesIO(ciphertext_bytes), 0, len(ciphertext_bytes))
    access = TestGcmDecryptor(FILE_KEY).random_access(_spec([ciphertext_bytes]), name, ciphertext)
    assert access is not None
    return access


@pytest.mark.parametrize("offset, length", [
    (0, 1), (0, 16), (15, 1), (15, 2), (16, 1), (17, 30), (31, 2), (32, 64), (4999, 1),
    (4990, 10), (0, 5000), (100, 0),
])
def test_random_read_matches_the_plaintext(offset, length):
    access = one_part_random_access()
    assert access.size == len(PLAIN)
    assert access.read(offset, length) == PLAIN[offset:offset + length]


def test_ciphertext_read_past_its_size_raises():
    ciphertext = Ciphertext(io.BytesIO(b"x" * 50), 10, 20)
    assert ciphertext.size == 20
    assert ciphertext.read(0, 20) == b"x" * 20
    with pytest.raises(ValueError):
        ciphertext.read(10, 11)
    with pytest.raises(ValueError):
        ciphertext.read(-1, 1)


def test_plain_parts_file_across_encrypted_and_plain_parts():
    spec, joined = mixed_parts()
    source = io.BytesIO(joined)
    plaintext = open_plaintext(lambda: io.BytesIO(joined), spec, TestGcmDecryptor(FILE_KEY), Path("unused"))
    assert plaintext.random_access
    assert plaintext.part_sizes == [3000, 2500, 100]
    whole = b"".join(PART_PLAINS)
    file = plaintext.file
    assert file.read() == whole
    assert file.read(10) == b""  # the end
    file.seek(2995)
    assert file.read(10) == whole[2995:3005]  # across a part edge
    file.seek(-5, 2)
    assert file.read() == whole[-5:]
    file.seek(5500)
    assert file.read(300) == whole[5500:5600]
    plaintext.close()
    source.close()


def test_plain_parts_file_directly():
    class Piece:
        def __init__(self, data: bytes) -> None:
            self.data, self.size = data, len(data)

        def read(self, offset: int, length: int) -> bytes:
            return self.data[offset:offset + length]

    file = io.BufferedReader(PlainPartsFile([Piece(b"abc"), Piece(b""), Piece(b"defg")]))
    assert file.read(2) == b"ab"
    assert file.read(4) == b"cdef"
    assert file.tell() == 6
    assert file.seek(0, 2) == 7 and file.read(1) == b""
    assert file.seek(-3, 1) == 4 and file.read() == b"efg"


def test_open_plaintext_with_random_access_verifies_later():
    spec, joined = mixed_parts()
    decryptor = TestGcmDecryptor(FILE_KEY)
    plaintext = open_plaintext(lambda: io.BytesIO(joined), spec, decryptor, Path("unused"))
    assert plaintext.random_access
    assert decryptor.decryptions == []  # nothing is verified until verify()
    plaintext.verify()
    assert decryptor.decryptions == ["a.001.enc", "a.003.enc"]
    plaintext.close()


def test_open_plaintext_with_stream_only_gives_the_spool(tmp_path: Path):
    spec, joined = mixed_parts()
    decryptor = StreamOnlyDecryptor(FILE_KEY)
    plaintext = open_plaintext(lambda: io.BytesIO(joined), spec, decryptor, tmp_path / "spool")
    assert not plaintext.random_access
    assert plaintext.part_sizes == [3000, 2500, 100]
    assert plaintext.file.read() == b"".join(PART_PLAINS)
    plaintext.verify()  # returns at once
    plaintext.close()


def test_open_plaintext_with_stream_only_raises_for_a_part_not_authentic(tmp_path: Path):
    spec, joined = mixed_parts(tamper_part=0)
    with pytest.raises(DecryptError):
        open_plaintext(lambda: io.BytesIO(joined), spec, StreamOnlyDecryptor(FILE_KEY), tmp_path / "spool")


def test_open_plaintext_with_no_encrypted_part_is_the_source_itself(tmp_path: Path):
    spec = _spec([b"abc", b"defg"], ["x.001", "x.002"])
    sources = []

    def open_source() -> io.BytesIO:
        sources.append(io.BytesIO(b"abcdefg"))
        return sources[-1]

    for decryptor in (None, TestGcmDecryptor(FILE_KEY)):
        plaintext = open_plaintext(open_source, spec, decryptor, tmp_path / "spool")
        assert plaintext.file is sources[-1]
        assert plaintext.part_sizes == [3, 4] and not plaintext.random_access
        plaintext.verify()
    assert not (tmp_path / "spool").exists()


def test_a_tampered_part_with_random_access_reads_but_verify_raises():
    spec, joined = mixed_parts(tamper_part=0)
    plaintext = open_plaintext(lambda: io.BytesIO(joined), spec, TestGcmDecryptor(FILE_KEY), Path("unused"))
    data = plaintext.file.read()
    assert len(data) == 5600  # reads still give bytes
    with pytest.raises(DecryptError):
        plaintext.verify()
    plaintext.close()


class BrokenAccess(TestGcmDecryptor):
    def __init__(self, where: str) -> None:
        super().__init__(FILE_KEY)
        self.where = where

    def random_access(self, spec, path, ciphertext):
        if self.where == "random_access":
            raise ValueError(SECRET)
        outer = self

        class Access(RandomAccessDecryption):
            @property
            def size(self) -> int:
                if outer.where == "size":
                    raise ValueError(SECRET)
                return 10

            def read(self, offset: int, length: int) -> bytes:
                raise ValueError(SECRET)

        return Access(ciphertext)


@pytest.mark.parametrize("where", ["random_access", "size", "read"])
def test_a_hook_that_raises_in_random_access_is_a_decrypt_error(where):
    spec, joined = mixed_parts()
    with pytest.raises(DecryptError) as caught:
        plaintext = open_plaintext(lambda: io.BytesIO(joined), spec, BrokenAccess(where), Path("unused"))
        plaintext.file.read()
    assert SECRET not in str(caught.value) and "ValueError" in caught.value.why


def test_a_subclass_that_misses_an_abstract_method_cannot_be_made():
    class NoDecryption(FileDecryptor):
        def plain_name(self, name: str) -> str | None:
            return None

    class NoFinish(Decryption):
        def update(self, data: bytes) -> bytes:
            return data

    class NoRead(RandomAccessDecryption):
        @property
        def size(self) -> int:
            return 0

    with pytest.raises(TypeError):
        NoDecryption()  # type: ignore[abstract]
    with pytest.raises(TypeError):
        NoFinish()  # type: ignore[abstract]
    with pytest.raises(TypeError):
        NoRead(Ciphertext(io.BytesIO(), 0, 0))  # type: ignore[abstract]


def test_the_default_random_access_is_none_and_the_hook_gets_the_part_name():
    class Plain(FileDecryptor):
        def plain_name(self, name: str) -> str | None:
            return None

        def decryption(self, spec, path):
            raise AssertionError

    assert Plain().random_access(_spec([b""]), "x", Ciphertext(io.BytesIO(), 0, 0)) is None


# --- threads --------------------------------------------------------------------------------

def test_each_objects_calls_come_from_the_thread_that_reads(tmp_path: Path):
    spec, joined = mixed_parts()
    decryptor = TestGcmDecryptor(FILE_KEY)
    me = threading.get_ident()
    plaintext = open_plaintext(lambda: io.BytesIO(joined), spec, decryptor, Path("unused"))
    plaintext.file.read()
    assert decryptor.threads_of("random_access") == {me}
    assert decryptor.threads_of("read") == {me}

    verifier = threading.Thread(target=plaintext.verify)
    verifier.start()
    verifier.join()
    assert decryptor.threads_of("update") == {verifier.ident}
    assert decryptor.threads_of("finish") == {verifier.ident}
    plaintext.close()

    stream = StreamOnlyDecryptor(FILE_KEY)
    open_plaintext(lambda: io.BytesIO(joined), spec, stream, tmp_path / "spool").close()
    assert stream.threads_of("update") == {me} and stream.threads_of("finish") == {me}
