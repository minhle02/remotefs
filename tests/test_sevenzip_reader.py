"""SevenZipReader: solid, split, encrypted, with py7zr."""

from __future__ import annotations

import io
import random
import threading

import py7zr
import pytest

from archive_fakes import RecordingVisitor, assert_matches, remote_of, remote_parts
from make_fixtures import PASSWORD, log_text, sevenzip_bytes
from remotefilesystem.archives import Format, open_archive
from remotefilesystem.errors import ArchiveError, DecryptError, NotAnArchive, WrongPassword

FILES = {"a.txt": b"alpha line\n" * 300, "dir/b.txt": b"beta line\n" * 300, "empty": b""}


def reader(data: bytes, password=None):
    return open_archive(io.BytesIO(data), Format.SEVEN_ZIP, password=password)


def test_split_7z_joined_matches_the_manifest(mock_data):
    remote = remote_of(mock_data, "bugreport-7z-split")
    joined = b"".join(remote_parts(mock_data, "bugreport-7z-split"))
    seven = reader(joined)
    visitor = RecordingVisitor()
    seven.extract(visitor)
    assert_matches(visitor.files, remote["members"])
    visitor.assert_balanced()
    assert [e.path for e in seven.list() or []] == sorted(remote["members"])


def test_list_gives_paths_sizes_and_encryption():
    entries = reader(sevenzip_bytes(FILES)).list() or []
    assert [(e.path, e.size, e.encrypted) for e in entries] == [
        ("a.txt", len(FILES["a.txt"]), False), ("dir/b.txt", len(FILES["dir/b.txt"]), False),
        ("empty", 0, False)]


def test_a_visitor_that_wants_some():
    visitor = RecordingVisitor(lambda entry: entry.path == "dir/b.txt")
    reader(sevenzip_bytes(FILES)).extract(visitor)
    assert visitor.files == {"dir/b.txt": FILES["dir/b.txt"]}
    visitor.assert_balanced()


def test_an_empty_file_is_opened_and_closed_with_no_write():
    visitor = RecordingVisitor()
    reader(sevenzip_bytes(FILES)).extract(visitor)
    assert [call for call, path in visitor.events if path == "empty"] == [
        "wants", "open", "close"]
    assert visitor.files["empty"] == b""


def test_every_call_is_on_the_callers_thread():
    visitor = RecordingVisitor()
    reader(sevenzip_bytes(FILES)).extract(visitor)
    assert visitor.threads == {threading.get_ident()}


def test_the_encrypted_7z_with_the_right_password(mock_data):
    remote = remote_of(mock_data, "bugreport-7z-encrypted")
    [data] = remote_parts(mock_data, "bugreport-7z-encrypted")
    calls = []

    def password() -> str:
        calls.append(1)
        return PASSWORD

    seven = reader(data, password)
    assert all(entry.encrypted for entry in seven.list() or [])
    visitor = RecordingVisitor()
    seven.extract(visitor)
    assert_matches(visitor.files, remote["members"])
    assert len(calls) == 1  # asked once, for the header and the content


@pytest.mark.parametrize("password", [lambda: "wrong", lambda: None, None])
def test_the_encrypted_7z_with_a_wrong_or_no_password(mock_data, password):
    [data] = remote_parts(mock_data, "bugreport-7z-encrypted")
    with pytest.raises(WrongPassword) as caught:
        reader(data, password)
    assert PASSWORD not in caught.value.why and "wrong" not in caught.value.why.replace(
        "wrong password", "")


def _content_encrypted() -> bytes:
    buffer = io.BytesIO()
    with py7zr.SevenZipFile(buffer, "w", password=PASSWORD, header_encryption=False) as archive:
        for name, data in FILES.items():
            archive.writestr(data, name)
    return buffer.getvalue()


def test_only_the_content_encrypted():
    data = _content_encrypted()
    visitor = RecordingVisitor()
    reader(data, lambda: PASSWORD).extract(visitor)
    assert visitor.files == FILES


@pytest.mark.parametrize("password", [lambda: "wrong", lambda: None, None])
def test_only_the_content_encrypted_with_a_wrong_or_no_password(password):
    visitor = RecordingVisitor()
    seven = reader(_content_encrypted(), password)  # the header is readable
    with pytest.raises(WrongPassword) as caught:
        seven.extract(visitor)
    assert PASSWORD not in caught.value.why
    assert visitor.closed == []
    visitor.assert_balanced()


def test_a_7z_cut_short():
    data = sevenzip_bytes({"a.log": log_text(random.Random(1), 20_000)})
    with pytest.raises(NotAnArchive):
        reader(data[:len(data) // 2])
    with pytest.raises(NotAnArchive):
        reader(b"not a 7z at all")


def test_an_error_inside_the_data_is_the_archives_and_open_sinks_are_aborted():
    data = bytearray(sevenzip_bytes({"a.log": log_text(random.Random(1), 20_000),
                                     "b.log": log_text(random.Random(2), 20_000)}))
    for i in range(40, 400):
        data[i] ^= 0xFF  # inside the compressed stream, after the 32-byte start header
    visitor = RecordingVisitor()
    with pytest.raises(ArchiveError) as caught:
        reader(bytes(data)).extract(visitor)
    assert not isinstance(caught.value, WrongPassword)
    assert visitor.closed == []
    visitor.assert_balanced()


def test_a_sink_error_that_is_an_archive_error_goes_up_as_it_is():
    class Failing(RecordingVisitor):
        def open(self, entry):
            sink = super().open(entry)

            def close() -> None:
                raise DecryptError(f"{entry.path}: not authentic")
            sink.close = close  # type: ignore[method-assign]
            return sink

    visitor = Failing()
    with pytest.raises(DecryptError):
        reader(sevenzip_bytes(FILES)).extract(visitor)
    assert visitor.aborted  # the sink whose close failed is aborted
