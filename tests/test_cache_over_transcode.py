"""The store under a real download and transcoder: build, resume, R-TX-7, leases (phase 04)."""

from __future__ import annotations

import hashlib
import io
import os
from pathlib import Path
from typing import Any

import pytest
import zstandard

from archive_fakes import TestGcmDecryptor, file_key, remote_of
from cache_fakes import FakeClock
from remotefilesystem.archives import Plaintext, open_plaintext
from remotefilesystem.cache import CacheSettings, RemoteCache, VersionBuild
from remotefilesystem.download import DownloadSession, DownloadSettings, HttpFetcher
from remotefilesystem.errors import Cancelled
from remotefilesystem.events import EntryCompleted, TranscodeEvent
from remotefilesystem.spec import Part, RemoteFileSpec
from remotefilesystem.transcode import Transcoder

CHUNK = 16 * 1024


def spec_for(mock_server, entry: dict, version: int = 1) -> RemoteFileSpec:
    return RemoteFileSpec(id=entry["name"], version=version,
                          parts=tuple(Part(mock_server.url + p["url"], p["size"]) for p in entry["parts"]),
                          size_in_bytes=entry["size"])


class RecordingStore:
    """The build's store, noting which leaves were opened for writing."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.opened: list[str] = []

    def is_complete(self, path: str) -> bool:
        return self.inner.is_complete(path)

    def open_leaf(self, path: str):
        self.opened.append(path)
        return self.inner.open_leaf(path)

    def commit(self, path: str, size: int) -> None:
        self.inner.commit(path, size)

    def discard(self, path: str) -> None:
        self.inner.discard(path)


def run_build(build: VersionBuild, mock_server, mock_data, name: str, *, stop_after: int | None = None,
              version: int = 1) -> tuple[RecordingStore, Exception | None]:
    """Download and transcode ``name`` into the build; ``stop_after`` completed leaves cancel the run.

    The download is waited for either way, so every chunk is on disk when this returns.
    """
    entry = remote_of(mock_data, name)
    spec = spec_for(mock_server, entry, version)
    decryptor = TestGcmDecryptor(file_key(mock_data))
    store = RecordingStore(build.store)
    holder: list[Transcoder] = []
    completed = 0

    def hear(event: TranscodeEvent) -> None:
        nonlocal completed
        build.record(event)
        if isinstance(event, EntryCompleted):
            completed += 1
            if stop_after is not None and completed >= stop_after:
                holder[0].cancel()

    error: Exception | None = None
    with DownloadSession(spec, build.download_dir, HttpFetcher(),
                         DownloadSettings(chunk_size=CHUNK, workers=4, backoff=0.01, free_space_margin=0,
                                          read_timeout=30)) as session:
        transcoder = Transcoder(spec, store, build.spool_dir, decryptor=decryptor,
                                password=lambda s, p: entry["password"], on_event=hear)
        holder.append(transcoder)
        spool = build.spool_dir / "plaintext"
        plaintext = open_plaintext(session.open, spec, decryptor, spool)

        def reopen(holes: list[int]) -> Plaintext:
            return open_plaintext(session.open, spec, decryptor, spool, holes)

        try:
            transcoder.run(plaintext, reopen)
        except Exception as caught:
            error = caught
        finally:
            plaintext.close()
        session.wait(60)
    return store, error


def failed_paths(remote: RemoteCache, version: int = 1) -> set[str]:
    """Entries that fail by design in the fixtures (a tampered file): opened, then discarded."""
    return {row.path for row in remote.entries(version) if row.state == "failed"}


def requests(mock_server) -> int:
    return len(mock_server.stats.snapshot()["requests"])


def plain_of(path: Path) -> bytes:
    return zstandard.ZstdDecompressor().stream_reader(io.BytesIO(path.read_bytes())).read()


def assert_complete(remote: RemoteCache, version: int, expected: dict[str, dict]) -> None:
    rows = {row.path: row for row in remote.entries(version) if row.state == "complete"}
    assert set(rows) == set(expected)     # (the fixtures hold one entry that fails by design: a failed row)
    for path, row in rows.items():
        leaf = remote.leaf_path(version, path)
        assert row.state == "complete" and row.size == expected[path]["size"], path
        assert row.stored_size == leaf.stat().st_size, path
        assert hashlib.sha256(plain_of(leaf)).hexdigest() == expected[path]["sha256"], path


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def remote(tmp_path, clock):
    cache = RemoteCache(tmp_path / "cache" / "remote", CacheSettings(clock=clock, lock_timeout=1))
    yield cache
    cache.close()


NAME = "bugreport-7z-split"


def test_a_build_stores_every_leaf_and_deletes_the_chunks_on_finish(remote, mock_server, mock_data):
    expected = remote_of(mock_data, NAME)["leaves"]
    with remote.begin(1) as build:
        store, error = run_build(build, mock_server, mock_data, NAME)
        assert error is None
        assert list(build.download_dir.glob("chunk-*"))
        (build.spool_dir / "left-over").write_bytes(b"s")
        build.finish()
        assert not build.download_dir.exists() and not build.spool_dir.exists()
    assert remote.state(1).state == "complete"                                # type: ignore[union-attr]
    assert_complete(remote, 1, expected)
    assert not list(remote.version_folder(1).rglob("*.part"))


def test_a_run_cut_short_resumes_without_writing_the_complete_leaves_or_downloading_again(
        remote, mock_server, mock_data):
    expected = remote_of(mock_data, "bugreport-zip-spanned")["leaves"]
    name = "bugreport-zip-spanned"
    with remote.begin(1) as build:
        _, error = run_build(build, mock_server, mock_data, name, stop_after=3)
        assert isinstance(error, Cancelled)
    kept = {row.path: remote.leaf_path(1, row.path).stat().st_mtime_ns
            for row in remote.entries(1) if row.state == "complete"}
    assert 3 <= len(kept) < len(expected) and remote.state(1).state == "building"   # type: ignore[union-attr]
    mock_server.stats.reset()
    with remote.begin(1) as build:
        assert build.resumed
        store, error = run_build(build, mock_server, mock_data, name)
        assert error is None
        build.finish()
    assert requests(mock_server) == 0                                   # every chunk was on disk
    assert not set(kept) & set(store.opened)
    assert set(store.opened) - failed_paths(remote) == set(expected) - set(kept)
    assert {p: remote.leaf_path(1, p).stat().st_mtime_ns for p in kept} == kept
    assert_complete(remote, 1, expected)


def test_a_leaf_that_does_not_match_writes_every_leaf_again_but_downloads_nothing(
        remote, mock_server, mock_data):
    name = "bugreport-zip-spanned"
    expected = remote_of(mock_data, name)["leaves"]
    with remote.begin(1) as build:
        _, error = run_build(build, mock_server, mock_data, name, stop_after=3)
        assert isinstance(error, Cancelled)
    done = [row.path for row in remote.entries(1) if row.state == "complete"]
    assert done
    leaf = remote.leaf_path(1, done[0])
    leaf.write_bytes(leaf.read_bytes()[:-1])                             # one byte short
    mock_server.stats.reset()
    with remote.begin(1) as build:
        assert remote.entries(1) == []
        store, error = run_build(build, mock_server, mock_data, name)
        assert error is None
        build.finish()
    assert requests(mock_server) == 0
    assert sorted(set(store.opened) - failed_paths(remote)) == sorted(expected)
    assert_complete(remote, 1, expected)


def test_a_newer_version_is_built_beside_a_leased_old_one(remote, mock_server, mock_data):
    name = "bugreport-zip-spanned"
    expected = remote_of(mock_data, name)["leaves"]
    with remote.begin(1) as build:
        run_build(build, mock_server, mock_data, name)
        build.finish()
    lease = remote.lease(1)
    with remote.begin(2) as build:
        assert remote.serving() == 1                                     # the old one serves meanwhile
        run_build(build, mock_server, mock_data, name, version=2)
        assert remote.serving() == 1
        build.finish()
    assert remote.serving() == 2 and remote.state(1).state == "superseded"   # type: ignore[union-attr]
    assert remote.leaf_path(1, next(iter(expected))).exists()            # still readable under the lease
    lease.close()
    report = remote.sweep()
    assert report.versions_deleted == 1
    assert remote.state(1) is None and not remote.version_folder(1).exists()
    assert_complete(remote, 2, expected)


def test_a_tampered_part_is_recorded_as_failed_parts_and_failed_entries(remote, mock_server, mock_data):
    name = "bugreport-zip-split-enc-part2-tampered"
    manifest = remote_of(mock_data, "bugreport-zip-split-enc")["leaves"]
    entry = remote_of(mock_data, name)
    with remote.begin(1) as build:
        _, error = run_build(build, mock_server, mock_data, name)
        assert error is None, repr(error)
        build.finish()
    part_name = entry["parts"][1]["url"].rsplit("/", 1)[-1]
    assert [(p.name) for p in remote.failed_parts(1)] == [part_name]
    rows = remote.entries(1)
    failed = [r for r in rows if r.state == "failed"]
    complete = {r.path: r for r in rows if r.state == "complete"}
    assert failed and all(r.why for r in failed)
    assert complete and set(complete) <= set(manifest)
    for path, row in complete.items():
        assert row.size == manifest[path]["size"]
        assert hashlib.sha256(plain_of(remote.leaf_path(1, path))).hexdigest() == manifest[path]["sha256"]
    assert not any(str(remote.folder) in (r.why or "") for r in rows)
