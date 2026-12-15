"""ZipReader and SpannedZipView: zip, spanned, ZIP64, passwords."""

from __future__ import annotations

import io
import struct
import threading
import zipfile
from pathlib import Path

import pyzipper
import pytest

from archive_fakes import RecordingVisitor, SparseFile, assert_matches, remote_of, remote_parts
from make_fixtures import FIXED_DATE, PASSWORD, spanned_zip, zip_bytes
from remotefilesystem.archives import Format, open_archive
from remotefilesystem.archives._spanned import SpannedZipView
from remotefilesystem.errors import ArchiveError, MissingPart, NotAnArchive, WrongPassword

ZIPCRYPTO = Path(__file__).parent / "data" / "zipcrypto.zip"
ZIPCRYPTO_FILES = {
    "secret_one.txt": b"the first secret entry\n" * 6,
    "secret_two.txt": b"the second secret entry\n" * 6,
    "plain.txt": b"an entry with no password\n" * 6,
}


def zip_reader(data: bytes, password=None, format: Format = Format.ZIP, part_sizes=None):
    return open_archive(io.BytesIO(data), format, part_sizes=part_sizes, password=password)


def test_every_member_in_header_order(mock_data):
    remote = remote_of(mock_data, "bugreport-zip-aes")
    [data] = remote_parts(mock_data, "bugreport-zip-aes")
    visitor = RecordingVisitor()
    zip_reader(data, lambda: PASSWORD).extract(visitor)
    assert_matches(visitor.files, remote["members"])
    assert visitor.paths == sorted(remote["members"])  # written in that order
    visitor.assert_balanced()
    assert visitor.threads == {threading.get_ident()}


def test_list_and_a_visitor_that_wants_some(mock_data):
    plain = zip_bytes({"a/one.txt": b"1" * 10, "b/two.txt": b"2" * 20, "three": b""})
    reader = zip_reader(plain)
    assert [(e.path, e.size, e.encrypted) for e in reader.list() or []] == [
        ("a/one.txt", 10, False), ("b/two.txt", 20, False), ("three", 0, False)]
    visitor = RecordingVisitor(lambda entry: entry.path.startswith("b/") or entry.size == 0)
    reader.extract(visitor)
    assert visitor.files == {"b/two.txt": b"2" * 20, "three": b""}
    assert ("open", "a/one.txt") not in visitor.events
    visitor.assert_balanced()


def test_directories_are_skipped_and_names_cleaned():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("dir/", b"")
        archive.writestr("./dir\\file.txt", b"x")
    visitor = RecordingVisitor()
    zip_reader(buffer.getvalue()).extract(visitor)
    assert visitor.files == {"dir/file.txt": b"x"}


def test_spanned_zip_from_the_fixture_parts(mock_data):
    remote = remote_of(mock_data, "bugreport-zip-spanned")
    parts = remote_parts(mock_data, "bugreport-zip-spanned")
    reader = zip_reader(b"".join(parts), format=Format.SPANNED_ZIP,
                        part_sizes=[len(p) for p in parts])
    assert [e.path for e in reader.list() or []] == sorted(remote["members"])
    visitor = RecordingVisitor()
    reader.extract(visitor)
    assert_matches(visitor.files, remote["members"])
    visitor.assert_balanced()


def test_spanned_zip_without_part_sizes_is_one_part(mock_data):
    data = zip_bytes({"a": b"x" * 100})
    parts = spanned_zip(data, 2, "k")
    # one part holding the whole joined bytes: the end record says it has more
    with pytest.raises(MissingPart):
        zip_reader(b"".join(d for _, d in parts), format=Format.SPANNED_ZIP)


def test_spanned_zip_whose_last_part_is_gone(mock_data):
    parts = remote_parts(mock_data, "bugreport-zip-spanned")
    joined = b"".join(parts[:-1])
    with pytest.raises(MissingPart):
        zip_reader(joined, format=Format.SPANNED_ZIP, part_sizes=[len(p) for p in parts[:-1]])


def test_spanned_zip_with_a_middle_part_given_wrongly(mock_data):
    parts = remote_parts(mock_data, "bugreport-zip-spanned")
    sizes = [len(p) for p in parts]
    with pytest.raises(MissingPart):  # the end record says 3 parts; only 2 sizes given
        zip_reader(b"".join(parts), format=Format.SPANNED_ZIP, part_sizes=[sizes[0], sizes[1] + sizes[2]])


def test_not_a_zip():
    with pytest.raises(NotAnArchive):
        zip_reader(b"PK\x03\x04" + b"junk" * 50)
    with pytest.raises(NotAnArchive):
        zip_reader(zip_bytes({"a": b"x" * 5000})[:-10])


def _patch_for_part_one(data: bytes) -> bytes:
    """A one-file zip turned into the second part of a spanned zip: disk 1 everywhere."""
    out = bytearray(data)
    end = data.rfind(b"PK\x05\x06")
    _, _, _, _, entries, _, cd_offset, _ = struct.unpack_from("<IHHHHIIH", data, end)
    struct.pack_into("<HH", out, end + 4, 1, 1)
    position = cd_offset
    for _ in range(entries):
        name_len, extra_len, comment_len = struct.unpack_from("<HHH", data, position + 28)
        struct.pack_into("<H", out, position + 34, 1)
        position += 46 + name_len + extra_len + comment_len
    return bytes(out)


def test_central_directory_of_parts_above_4_gib_gets_zip64_offsets():
    files = {"a.txt": b"alpha " * 100, "b.txt": b"beta " * 100}
    patched = _patch_for_part_one(zip_bytes(files))
    first = 5 * 2**30
    file = SparseFile(first + len(patched), {0: b"PK\x07\x08", first: patched})
    view = SpannedZipView(file, [first, len(patched)])  # type: ignore[arg-type]
    with zipfile.ZipFile(view) as archive:
        offsets = [info.header_offset for info in archive.infolist()]
        assert all(offset >= first for offset in offsets)
        assert offsets[0] == first
        assert archive.read("a.txt") == files["a.txt"]
        assert archive.read("b.txt") == files["b.txt"]
    reader = open_archive(file, Format.SPANNED_ZIP, part_sizes=[first, len(patched)])  # type: ignore[arg-type]
    visitor = RecordingVisitor()
    reader.extract(visitor)
    assert visitor.files == files


def test_a_spanned_zip_of_70000_entries_has_zip64_end_records():
    files = {f"e{i:05d}": b"%d" % i for i in range(70_000)}
    data = zip_bytes(files, zip64=True)
    assert b"PK\x06\x06" in data
    parts = spanned_zip(data, 3, "big")
    assert len(parts) == 3
    joined = b"".join(d for _, d in parts)
    reader = zip_reader(joined, format=Format.SPANNED_ZIP, part_sizes=[len(d) for _, d in parts])
    assert len(reader.list() or []) == 70_000
    visitor = RecordingVisitor(lambda entry: entry.path.endswith("99"))
    reader.extract(visitor)
    assert visitor.files == {k: v for k, v in files.items() if k.endswith("99")}


# --- Passwords -----------------------------------------------------------------------

def _mixed_aes_zip() -> bytes:
    """A plain entry, then two AES entries, in one zip."""
    buffer = io.BytesIO(zip_bytes({"a_plain.txt": b"no password here\n" * 5}))
    with pyzipper.AESZipFile(buffer, "a", compression=zipfile.ZIP_DEFLATED,
                             encryption=pyzipper.WZ_AES) as archive:
        archive.setpassword(PASSWORD.encode())
        archive.writestr("b_secret.txt", b"secret b\n" * 5)
        archive.writestr("c_secret.txt", b"secret c\n" * 5)
    return buffer.getvalue()


MIXED_AES = {"a_plain.txt": b"no password here\n" * 5, "b_secret.txt": b"secret b\n" * 5,
             "c_secret.txt": b"secret c\n" * 5}


def test_aes_with_the_right_password():
    visitor = RecordingVisitor()
    reader = zip_reader(_mixed_aes_zip(), lambda: PASSWORD)
    assert [e.encrypted for e in reader.list() or []] == [False, True, True]
    reader.extract(visitor)
    assert visitor.files == MIXED_AES
    assert visitor.failures == []


@pytest.mark.parametrize("password", [lambda: "wrong", lambda: None, None])
def test_aes_with_a_wrong_or_no_password(password):
    visitor = RecordingVisitor()
    zip_reader(_mixed_aes_zip(), password).extract(visitor)
    assert visitor.files == {"a_plain.txt": MIXED_AES["a_plain.txt"]}  # read in every case
    assert [(path, type(error)) for path, error in visitor.failures] == [
        ("b_secret.txt", WrongPassword), ("c_secret.txt", WrongPassword)]
    assert visitor.aborted == ["b_secret.txt", "c_secret.txt"]
    visitor.assert_balanced()
    for _, error in visitor.failures:
        assert PASSWORD not in error.why


def test_zipcrypto_in_the_three_cases():
    data = ZIPCRYPTO.read_bytes()
    assert len(data) < 2048
    right = RecordingVisitor()
    zip_reader(data, lambda: "secret").extract(right)
    assert right.files == ZIPCRYPTO_FILES and right.failures == []
    for password in (lambda: "nope", lambda: None):
        visitor = RecordingVisitor()
        zip_reader(data, password).extract(visitor)
        assert visitor.files == {"plain.txt": ZIPCRYPTO_FILES["plain.txt"]}
        assert sorted(path for path, _ in visitor.failures) == ["secret_one.txt", "secret_two.txt"]
        assert all(isinstance(error, WrongPassword) for _, error in visitor.failures)
        visitor.assert_balanced()


def test_the_password_provider_is_called_once():
    calls = []

    def provider() -> str:
        calls.append(1)
        return "secret"

    zip_reader(ZIPCRYPTO.read_bytes(), provider).extract(RecordingVisitor())
    assert len(calls) == 1
    calls.clear()

    def none_provider() -> None:
        calls.append(1)

    zip_reader(ZIPCRYPTO.read_bytes(), none_provider).extract(RecordingVisitor())
    assert len(calls) == 1  # None is an answer too
    calls.clear()
    zip_reader(zip_bytes({"a": b"x"}), provider).extract(RecordingVisitor())
    assert calls == []  # nothing encrypted: never asked


def test_a_damaged_entry_fails_alone():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as archive:
        for name, byte in (("a", b"A"), ("b", b"B"), ("c", b"C")):
            archive.writestr(zipfile.ZipInfo(name, FIXED_DATE), byte * 2000)
    data = bytearray(buffer.getvalue())
    data[data.index(b"B" * 2000) + 500] ^= 0xFF
    visitor = RecordingVisitor()
    zip_reader(bytes(data)).extract(visitor)
    assert visitor.files == {"a": b"A" * 2000, "c": b"C" * 2000}
    [(path, error)] = visitor.failures
    assert path == "b" and type(error) is ArchiveError
    assert visitor.aborted == ["b"]
    visitor.assert_balanced()


def test_a_damaged_deflated_entry_fails_alone():
    data = bytearray(zip_bytes({"a": bytes(range(256)) * 40, "b": b"fine " * 100}))
    data[60] ^= 0xFF  # inside entry a's compressed data
    visitor = RecordingVisitor()
    zip_reader(bytes(data)).extract(visitor)
    assert visitor.files == {"b": b"fine " * 100}
    assert [path for path, _ in visitor.failures] == ["a"]
    visitor.assert_balanced()


def test_a_sink_that_raises_is_aborted_and_the_error_goes_up():
    class Boom(RecordingVisitor):
        def open(self, entry):
            sink = super().open(entry)

            def write(data: bytes) -> None:
                raise OSError("disk full")
            sink.write = write  # type: ignore[method-assign]
            return sink

    visitor = Boom()
    with pytest.raises(OSError):
        zip_reader(zip_bytes({"a": b"x"})).extract(visitor)
    assert visitor.aborted == ["a"]
    visitor.assert_balanced()
