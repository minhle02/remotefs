"""A download session end to end: the mock server, HttpFetcher, and real archive readers."""

from __future__ import annotations

import hashlib
import tarfile
import time
from typing import Any

import py7zr
import pytest
from py7zr.io import BytesIOFactory

from remotefilesystem.download import DownloadSession, DownloadSettings, HttpFetcher
from remotefilesystem.spec import Part, RemoteFileSpec

CHUNK = 32 * 1024


def settings(**changes) -> DownloadSettings:
    values: dict[str, Any] = dict(chunk_size=CHUNK, workers=16, backoff=0.01, free_space_margin=0)
    values.update(changes)
    return DownloadSettings(**values)


def remote(mock_data, name: str) -> dict:
    _, manifest = mock_data
    return next(r for r in manifest["remote_files"] if r["name"] == name)


def spec_for(mock_server, entry: dict) -> RemoteFileSpec:
    return RemoteFileSpec(id=entry["name"], version=1,
                          parts=tuple(Part(mock_server.url + p["url"], p["size"])
                                      for p in entry["parts"]),
                          size_in_bytes=entry["size"])


def session_for(tmp_path, mock_server, entry: dict, **changes) -> DownloadSession:
    return DownloadSession(spec_for(mock_server, entry), tmp_path / "download",
                           HttpFetcher(), settings(**changes))


def joined_sha(mock_data, entry: dict) -> str:
    root, _ = mock_data
    digest = hashlib.sha256()
    for part in entry["parts"]:
        digest.update((root / part["url"].lstrip("/")).read_bytes())
    return digest.hexdigest()


def downloaded_sha(session: DownloadSession) -> str:
    return hashlib.sha256(session.open().read()).hexdigest()


def requested_starts(mock_server) -> list[tuple[str, int]]:
    return [(r["path"], r["first"]) for r in mock_server.stats.snapshot()["requests"]]


def test_a_split_7z_downloads_whole(tmp_path, mock_server, mock_data):
    entry = remote(mock_data, "bugreport-7z-split")
    with session_for(tmp_path, mock_server, entry) as session:
        session.wait(30)
        assert downloaded_sha(session) == joined_sha(mock_data, entry)
    # Chunks cross the ends of the parts: some chunks need two requests.
    assert len(mock_server.stats.snapshot()["requests"]) > len(session.plan.chunks)


def test_py7zr_reads_the_archive_while_it_downloads(tmp_path, mock_server, mock_data):
    entry = remote(mock_data, "bugreport-7z-split")
    mock_server.settings.total_rate = 500_000         # about 1 s for the whole file
    with session_for(tmp_path, mock_server, entry) as session:
        with py7zr.SevenZipFile(session.open()) as archive:
            names = archive.getnames()
            listed_before_the_end = not session.done
            factory = BytesIOFactory(limit=10 * 2**20)
            archive.extract(targets=["README.txt"], factory=factory)
        assert "android/radio.7z.001" in names
        assert factory.get("README.txt").read().startswith(b"Bug report")
        assert listed_before_the_end
        session.wait(30)
    # 7z keeps its header at the end: the last part is asked for among the first.
    first_paths = [path for path, _ in requested_starts(mock_server)[:4]]
    assert any(path.endswith(".003") for path in first_paths)


def test_tarfile_reads_while_it_downloads(tmp_path, mock_server, mock_data):
    entry = remote(mock_data, "bugreport-tar-xz")
    mock_server.settings.total_rate = 500_000
    with session_for(tmp_path, mock_server, entry) as session:
        with tarfile.open(fileobj=session.open(), mode="r:xz") as archive:
            readme = archive.extractfile("README.txt").read()
        assert readme.startswith(b"Bug report")
        session.wait(30)


def test_it_completes_through_dropped_connections_and_503s(tmp_path, mock_server, mock_data):
    entry = remote(mock_data, "bugreport-zip-spanned")
    mock_server.settings.drop_rate = 0.2
    mock_server.settings.fail_rate = 0.2
    with session_for(tmp_path, mock_server, entry, retries=10) as session:
        session.wait(60)
        assert downloaded_sha(session) == joined_sha(mock_data, entry)
    statuses = mock_server.stats.snapshot()["by_status"]
    assert statuses.get(503, 0) > 0


def test_a_second_session_on_a_complete_folder_fetches_nothing(tmp_path, mock_server, mock_data):
    entry = remote(mock_data, "plain-log")
    with session_for(tmp_path, mock_server, entry) as session:
        session.wait(30)
    mock_server.stats.reset()
    with session_for(tmp_path, mock_server, entry) as session:
        session.wait(30)
        assert downloaded_sha(session) == joined_sha(mock_data, entry)
    assert mock_server.stats.snapshot()["requests"] == []


def test_a_session_closed_halfway_resumes_with_only_the_missing_chunks(tmp_path, mock_server, mock_data):
    entry = remote(mock_data, "bugreport-tar-xz")      # one part: one request per chunk
    mock_server.settings.total_rate = 300_000
    session = session_for(tmp_path, mock_server, entry).start()
    deadline = time.monotonic() + 30
    while session.bytes_done < entry["size"] // 3 and time.monotonic() < deadline:
        time.sleep(0.02)
    session.close()
    on_disk = {p.name for p in (tmp_path / "download").glob("chunk-*.data")}
    assert 0 < len(on_disk) < len(session.plan.chunks)

    mock_server.stats.reset()
    mock_server.settings.total_rate = 0
    with session_for(tmp_path, mock_server, entry) as resumed:
        resumed.wait(30)
        assert downloaded_sha(resumed) == joined_sha(mock_data, entry)
        fetched = {resumed.plan.file_name(resumed.plan.chunk_at(first))
                   for _, first in requested_starts(mock_server) if first is not None}
    assert fetched == {resumed.plan.file_name(c) for c in resumed.plan.chunks} - on_disk


@pytest.mark.parametrize("name", ["bugreport-7z-split", "bugreport-zip-spanned",
                                  "bugreport-tar-gz", "bugreport-7z-encrypted"])
def test_every_remote_file_downloads(tmp_path, mock_server, mock_data, name):
    entry = remote(mock_data, name)
    with session_for(tmp_path, mock_server, entry) as session:
        session.wait(30)
        assert downloaded_sha(session) == joined_sha(mock_data, entry)
