"""The chunks as one blocking file, read from another thread than the download."""

from __future__ import annotations

import io
import os
import threading
import time
from typing import Any

import pytest

from fakes import FakeFetcher, make_bytes, make_spec, permanent
from remotefilesystem.download import ChunkFile, ChunkPlan, ChunkStore, DownloadSession, DownloadSettings
from remotefilesystem.errors import DownloadFailed, ReadTimeout

CHUNK = 16


def settings(**changes) -> DownloadSettings:
    values: dict[str, Any] = dict(chunk_size=CHUNK, workers=4, backoff=0.001, free_space_margin=0)
    values.update(changes)
    return DownloadSettings(**values)


@pytest.fixture
def full_store(tmp_path):
    """A store with every chunk on disk, of a remote file in three parts."""
    parts = [make_bytes(20, 1), make_bytes(30, 2), make_bytes(13, 3)]
    store = ChunkStore(tmp_path, ChunkPlan(make_spec(parts), CHUNK))
    data = b"".join(parts)
    for chunk in store.plan.chunks:
        store.write(chunk, data[chunk.start:chunk.end + 1])
    return store, data


def never(index: int) -> None:
    raise AssertionError(f"chunk {index} should be on disk")


def test_read_all(full_store):
    store, data = full_store
    assert io.BufferedReader(ChunkFile(store, never)).read() == data


def test_a_raw_read_stops_at_the_end_of_its_chunk(full_store):
    store, data = full_store
    raw = ChunkFile(store, never)
    raw.seek(CHUNK - 3)
    assert raw.read(100) == data[CHUNK - 3:CHUNK]


def test_seek_tell_and_the_end(full_store):
    store, data = full_store
    file = io.BufferedReader(ChunkFile(store, never))
    assert file.seek(10) == 10 and file.read(4) == data[10:14]
    assert file.seek(5, os.SEEK_CUR) == 19 and file.read(3) == data[19:22]
    assert file.seek(-5, os.SEEK_END) == len(data) - 5
    assert file.read() == data[-5:]
    assert file.read(10) == b""
    assert file.seek(len(data) + 10) == len(data) + 10 and file.read(1) == b""
    with pytest.raises(ValueError):
        ChunkFile(store, never).seek(-1)


def test_reads_across_chunk_and_part_boundaries(full_store):
    store, data = full_store
    file = io.BufferedReader(ChunkFile(store, never), buffer_size=7)
    for start in (CHUNK - 2, 19, 2 * CHUNK - 1, 49):
        file.seek(start)
        assert file.read(5) == data[start:start + 5]


def test_closed_file_refuses_reads(full_store):
    store, _ = full_store
    raw = ChunkFile(store, never)
    raw.close()
    with pytest.raises(ValueError):
        raw.read(1)


def _session(tmp_path, fetcher: FakeFetcher, data: bytes, **changes) -> DownloadSession:
    return DownloadSession(make_spec([data]), tmp_path, fetcher, settings(**changes))


def test_a_read_of_a_missing_chunk_waits_until_it_arrives(tmp_path):
    data = make_bytes(CHUNK * 6)
    fetcher = FakeFetcher([data])
    fetcher.hold(0, 3 * CHUNK)
    with _session(tmp_path, fetcher, data) as session:
        file = session.open()
        result: list[bytes] = []
        reader = threading.Thread(target=lambda: (file.seek(3 * CHUNK), result.append(file.read(4))))
        reader.start()
        time.sleep(0.1)
        assert reader.is_alive()                 # blocked on the held chunk
        fetcher.release(0, 3 * CHUNK)
        reader.join(5)
        assert result == [data[3 * CHUNK:3 * CHUNK + 4]]
        session.wait(5)
        file.seek(0)
        assert file.read() == data


def test_a_read_times_out(tmp_path):
    data = make_bytes(CHUNK * 4)
    fetcher = FakeFetcher([data])
    fetcher.hold(0, 2 * CHUNK)
    with _session(tmp_path, fetcher, data, read_timeout=0.1) as session:
        file = session.open()
        file.seek(2 * CHUNK)
        with pytest.raises(ReadTimeout) as caught:
            file.read(1)
        assert caught.value.chunk == 2
        fetcher.release_all()
        session.wait(5)
        assert file.read(1) == data[2 * CHUNK:2 * CHUNK + 1]


def test_a_failed_download_raises_in_the_reader(tmp_path):
    data = make_bytes(CHUNK * 4)
    fetcher = FakeFetcher([data])
    fetcher.errors_at[(0, 2 * CHUNK)] = [permanent("HTTP 404")]
    with _session(tmp_path, fetcher, data) as session:
        file = session.open()
        file.seek(2 * CHUNK)
        with pytest.raises(DownloadFailed, match="HTTP 404"):
            file.read(1)
        with pytest.raises(DownloadFailed):
            session.wait(5)


def test_two_readers_on_their_own_threads(tmp_path):
    data = make_bytes(CHUNK * 30)
    fetcher = FakeFetcher([data], delay=0.002)
    with _session(tmp_path, fetcher, data) as session:
        results: dict[int, bytes] = {}

        def read_from(start: int) -> None:
            file = session.open()
            file.seek(start)
            results[start] = file.read()

        readers = [threading.Thread(target=read_from, args=(s,)) for s in (0, 17 * CHUNK + 5)]
        for reader in readers:
            reader.start()
        for reader in readers:
            reader.join(10)
        assert results == {0: data, 17 * CHUNK + 5: data[17 * CHUNK + 5:]}


def test_session_must_start_before_open_and_wait(tmp_path):
    data = make_bytes(CHUNK)
    session = _session(tmp_path, FakeFetcher([data]), data)
    with pytest.raises(RuntimeError):
        session.open()
    with pytest.raises(RuntimeError):
        session.wait()
    session.close()
    session.close()


def test_a_chunk_deleted_between_the_check_and_the_read_gives_the_download_error(full_store):
    """Seen on Windows CI: the download failed (the remote file changed) and deleted
    the chunks after the reader saw chunk 0 there. The reader must get the download's
    error, not a KeyError."""
    store, _ = full_store

    class RacingStore(ChunkStore):
        def has(self, index: int) -> bool:   # the check passes, as it did before the delete
            return True

    racing = RacingStore(store.folder, store.plan)
    racing.discard()
    failure = DownloadFailed(None, "the remote file changed; give a new version")

    def wait_for(index: int) -> None:
        raise failure

    with pytest.raises(DownloadFailed, match="remote file changed"):
        ChunkFile(racing, wait_for).read(4)
