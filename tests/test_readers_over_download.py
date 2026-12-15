"""Each outer archive, read through a DownloadSession against the mock server."""

from __future__ import annotations

import hashlib
import io
import threading
from pathlib import Path
from typing import Any

import pytest

from archive_fakes import (
    RecordingVisitor,
    StreamOnlyDecryptor,
    TestGcmDecryptor,
    assert_matches,
    file_key,
    remote_of,
    remote_parts,
)
from fakes import FakeFetcher
from remotefilesystem.archives import (
    HEAD_SIZE,
    DecryptingSink,
    Entry,
    Format,
    detect,
    group_part_sets,
    open_archive,
    open_plaintext,
)
from remotefilesystem.download import ChunkPlan, DownloadSession, DownloadSettings, HttpFetcher
from remotefilesystem.errors import DecryptError
from remotefilesystem.spec import Part, RemoteFileSpec

CHUNK = 32 * 1024


def settings(**changes) -> DownloadSettings:
    values: dict[str, Any] = dict(chunk_size=CHUNK, workers=16, backoff=0.01, free_space_margin=0)
    values.update(changes)
    return DownloadSettings(**values)


def spec_for(mock_server, entry: dict) -> RemoteFileSpec:
    return RemoteFileSpec(id=entry["name"], version=1,
                          parts=tuple(Part(mock_server.url + p["url"], p["size"])
                                      for p in entry["parts"]),
                          size_in_bytes=entry["size"])


def session_for(tmp_path: Path, mock_server, entry: dict, **changes) -> DownloadSession:
    return DownloadSession(spec_for(mock_server, entry), tmp_path / "download", HttpFetcher(),
                           settings(**changes))


@pytest.mark.parametrize("name, format", [
    ("bugreport-7z-split", Format.SEVEN_ZIP),
    ("bugreport-zip-spanned", Format.SPANNED_ZIP),
    ("bugreport-tar-gz", Format.TAR_GZ),
    ("bugreport-tar-xz", Format.TAR_XZ),
    ("bugreport-7z-encrypted", Format.SEVEN_ZIP),
    ("bugreport-zip-aes", Format.ZIP),
])
def test_each_outer_archive_is_detected_and_read_while_it_downloads(
        tmp_path, mock_server, mock_data, name, format):
    entry = remote_of(mock_data, name)
    mock_server.settings.total_rate = 1_000_000
    with session_for(tmp_path, mock_server, entry) as session:
        assert detect(session.open().read(HEAD_SIZE)) is format
        reader = open_archive(session.open(), format,
                              part_sizes=[part.size for part in session.spec.parts],
                              password=lambda: entry["password"])
        listed = reader.list()
        if listed is not None:
            assert sorted(e.path for e in listed) == sorted(entry["members"])
        visitor = RecordingVisitor()
        reader.extract(visitor)
        assert_matches(visitor.files, entry["members"])
        visitor.assert_balanced()
        session.wait(30)


def test_a_wrong_password_over_the_download(tmp_path, mock_server, mock_data):
    from remotefilesystem.errors import WrongPassword
    entry = remote_of(mock_data, "bugreport-7z-encrypted")
    with session_for(tmp_path, mock_server, entry) as session:
        with pytest.raises(WrongPassword):
            open_archive(session.open(), Format.SEVEN_ZIP, password=lambda: "nope")


def test_encrypted_parts_with_random_access_list_before_the_download_ends(tmp_path, mock_data):
    entry = remote_of(mock_data, "bugreport-7z-split-enc")
    parts = remote_parts(mock_data, "bugreport-7z-split-enc")
    spec = RemoteFileSpec(
        id=entry["name"], version=1, size_in_bytes=entry["size"],
        parts=tuple(Part(f"ref{i}", len(data), p["url"].rsplit("/", 1)[-1])
                    for i, (data, p) in enumerate(zip(parts, entry["parts"]))))
    # The chunks in the middle are held back: the header, at the end, is not among them.
    fetcher = FakeFetcher(parts)
    plan = ChunkPlan(spec, CHUNK)
    for chunk in plan.chunks[3:-3]:
        for part_range in plan.ranges(chunk):
            fetcher.hold(part_range.part, part_range.offset)
    decryptor = TestGcmDecryptor(file_key(mock_data))
    me = threading.get_ident()
    with DownloadSession(spec, tmp_path / "download", fetcher,
                         settings(read_timeout=10)) as session:
        plaintext = open_plaintext(session.open, spec, decryptor, tmp_path / "spool")
        assert plaintext.random_access
        assert plaintext.part_sizes == [p["size"] for p in entry["plaintext_parts"]]
        assert detect(plaintext.file.read(HEAD_SIZE)) is Format.SEVEN_ZIP
        reader = open_archive(plaintext.file, Format.SEVEN_ZIP)
        listed = reader.list() or []
        assert sorted(e.path for e in listed) == sorted(entry["members"])
        assert not session.done  # listed from the header, read at random from the last part
        fetcher.release_all()
        visitor = RecordingVisitor()
        reader.extract(visitor)
        assert_matches(visitor.files, entry["members"])
        assert decryptor.threads_of("read") == {me}
        assert decryptor.decryptions == []  # nothing verified yet
        session.wait(30)
        assert plaintext.verify() == []  # passes after the last chunk
        assert sorted(decryptor.decryptions) == [part.name for part in spec.parts]
        plaintext.close()
        assert not (tmp_path / "spool").exists()


def test_encrypted_parts_with_a_stream_only_hook_follow_the_download(
        tmp_path, mock_server, mock_data):
    entry = remote_of(mock_data, "bugreport-7z-split-enc")
    decryptor = StreamOnlyDecryptor(file_key(mock_data))
    with session_for(tmp_path, mock_server, entry) as session:
        plaintext = open_plaintext(session.open, session.spec, decryptor, tmp_path / "spool")
        assert not plaintext.random_access
        session.wait(30)  # it returned only once all of it was there
        assert plaintext.part_sizes == [p["size"] for p in entry["plaintext_parts"]]
        reader = open_archive(plaintext.file, Format.SEVEN_ZIP)
        visitor = RecordingVisitor()
        reader.extract(visitor)
        assert_matches(visitor.files, entry["members"])
        spooled = (tmp_path / "spool").read_bytes()
        assert [hashlib.sha256(spooled[a:b]).hexdigest() for a, b in _bounds(plaintext.part_sizes)] \
            == [p["sha256"] for p in entry["plaintext_parts"]]
        plaintext.close()


def _bounds(sizes: list[int]) -> list[tuple[int, int]]:
    out, start = [], 0
    for size in sizes:
        out.append((start, start + size))
        start += size
    return out


class DecryptingVisitor(RecordingVisitor):
    """Gives each entry that the hook renames a ``DecryptingSink``, under its plain name."""

    def __init__(self, decryptor: TestGcmDecryptor, spec: RemoteFileSpec) -> None:
        super().__init__()
        self.decryptor = decryptor
        self.spec = spec

    def open(self, entry: Entry):  # type: ignore[override]
        plain = self.decryptor.plain_name(entry.path)
        if plain is None:
            return super().open(entry)
        sink = super().open(Entry(plain, None))
        return DecryptingSink(sink, self.decryptor.decryption(self.spec, entry.path), entry.path)


def test_encrypted_entries_are_decrypted_by_their_sinks_and_joined_by_plain_name(
        tmp_path, mock_server, mock_data):
    entry = remote_of(mock_data, "bugreport-tar-gz")
    decryptor = TestGcmDecryptor(file_key(mock_data))
    with session_for(tmp_path, mock_server, entry) as session:
        visitor = DecryptingVisitor(decryptor, session.spec)
        open_archive(session.open(), Format.TAR_GZ).extract(visitor)
        session.wait(30)

    # The tampered file fails alone: its sink is aborted, the others are read.
    assert [(path, type(error)) for path, error in visitor.failures] == [
        ("android/tampered.log.enc", DecryptError)]
    assert "android/tampered.log" in visitor.aborted
    assert "android/tampered.log" not in visitor.files
    assert "android/logcat001.tar.gz" in visitor.files  # the rest was read

    # Grouped on plain names: x.z01.enc, x.z02.enc, x.zip.enc make one spanned zip.
    grouping = group_part_sets(list(entry["members"]), decryptor.plain_name)
    [modem] = [s for s in grouping.sets if s.name == "android/modem.zip"]
    assert modem.parts == ["android/modem.z01.enc", "android/modem.z02.enc", "android/modem.zip.enc"]
    plain_parts = [visitor.files[decryptor.plain_name(p)] for p in modem.parts]  # type: ignore[index]
    reader = open_archive(io.BytesIO(b"".join(plain_parts)), Format.SPANNED_ZIP,
                          part_sizes=[len(p) for p in plain_parts])
    inner = RecordingVisitor()
    reader.extract(inner)
    assert_matches({f"android/modem.zip/{k}": v for k, v in inner.files.items()},
                   entry["leaves"], {p for p in entry["leaves"] if p.startswith("android/modem.zip/")})

    # An encrypted tar.gz, read after decryption.
    tar = RecordingVisitor()
    open_archive(io.BytesIO(visitor.files["android/logcat003.tar.gz"]), Format.TAR_GZ).extract(tar)
    assert_matches({f"android/logcat003.tar.gz/{k}": v for k, v in tar.files.items()},
                   entry["leaves"], {"android/logcat003.tar.gz/logcat.txt"})
