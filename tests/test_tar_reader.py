"""TarReader: tar, tar.gz and tar.xz as streams."""

from __future__ import annotations

import io
import tarfile
import threading

import pytest

from archive_fakes import RecordingVisitor, assert_matches, remote_of, remote_parts
from make_fixtures import FIXED_MTIME, tar_bytes
from remotefilesystem.archives import Format, open_archive
from remotefilesystem.errors import ArchiveError


def reader(data: bytes, format: Format):
    return open_archive(io.BytesIO(data), format)


@pytest.mark.parametrize("name, format", [
    ("bugreport-tar-gz", Format.TAR_GZ),
    ("bugreport-tar-xz", Format.TAR_XZ),
])
def test_every_member_matches(mock_data, name, format):
    remote = remote_of(mock_data, name)
    [data] = remote_parts(mock_data, name)
    tar = reader(data, format)
    assert tar.list() is None
    visitor = RecordingVisitor()
    tar.extract(visitor)
    assert_matches(visitor.files, remote["members"])
    assert visitor.paths == sorted(remote["members"])
    visitor.assert_balanced()
    assert visitor.threads == {threading.get_ident()}


def test_plain_tar():
    files = {"a.txt": b"alpha\n" * 100, "b/c.txt": b"c" * 3000, "empty": b""}
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    visitor = RecordingVisitor()
    reader(buffer.getvalue(), Format.TAR).extract(visitor)
    assert visitor.files == files
    assert [call for call, path in visitor.events if path == "empty"] == ["wants", "open", "close"]


def test_a_visitor_that_wants_some():
    data = tar_bytes({"a": b"1" * 50, "b": b"2" * 50, "c": b"3" * 50}, "gz")
    visitor = RecordingVisitor(lambda entry: entry.path == "b")
    reader(data, Format.TAR_GZ).extract(visitor)
    assert visitor.files == {"b": b"2" * 50}


def test_links_and_directories_are_skipped(caplog):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        directory = tarfile.TarInfo("dir")
        directory.type = tarfile.DIRTYPE
        archive.addfile(directory)
        link = tarfile.TarInfo("link")
        link.type, link.linkname = tarfile.SYMTYPE, "dir/file.txt"
        archive.addfile(link)
        fifo = tarfile.TarInfo("fifo")
        fifo.type = tarfile.FIFOTYPE
        archive.addfile(fifo)
        info = tarfile.TarInfo("./dir/file.txt")
        info.size, info.mtime = 4, FIXED_MTIME
        archive.addfile(info, io.BytesIO(b"data"))
    visitor = RecordingVisitor()
    with caplog.at_level("WARNING", logger="remotefilesystem.archives"):
        reader(buffer.getvalue(), Format.TAR_GZ).extract(visitor)
    assert visitor.files == {"dir/file.txt": b"data"}
    assert "link" in caplog.text and "fifo" in caplog.text


@pytest.mark.parametrize("compression, format", [("gz", Format.TAR_GZ), ("xz", Format.TAR_XZ)])
def test_a_tar_cut_in_the_middle(compression, format):
    import random
    rng = random.Random(3)
    files = {f"f{i}": rng.randbytes(40_000) for i in range(6)}  # incompressible
    data = tar_bytes(files, compression)
    visitor = RecordingVisitor()
    with pytest.raises(ArchiveError):
        reader(data[:len(data) * 6 // 10], format).extract(visitor)
    assert 0 < len(visitor.closed) < 6
    for path, content in visitor.closed:
        assert content == files[path]  # the entries before the cut are whole
    assert len(visitor.aborted) == 1  # the one being read
    visitor.assert_balanced()


def test_a_damaged_gz():
    data = bytearray(tar_bytes({"a": b"x" * 5000}, "gz"))
    data[30:60] = bytes(30)
    with pytest.raises(ArchiveError):
        reader(bytes(data), Format.TAR_GZ).extract(RecordingVisitor())
