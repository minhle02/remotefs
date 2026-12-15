"""Chunk files on disk."""

from __future__ import annotations

import pytest

from fakes import make_bytes, make_spec
from remotefilesystem.download import ChunkPlan, ChunkStore

DATA = make_bytes(10)


@pytest.fixture
def store(tmp_path):
    return ChunkStore(tmp_path / "download", ChunkPlan(make_spec([DATA]), 4))


def write(store: ChunkStore, index: int) -> None:
    chunk = store.plan.chunks[index]
    store.write(chunk, DATA[chunk.start:chunk.end + 1])


def test_write_then_has_and_read(store):
    write(store, 1)
    assert store.has(1) and not store.has(0)
    chunk = store.plan.chunks[1]
    assert store.read(chunk, 0, 4) == DATA[4:8]
    assert store.read(chunk, 2, 10) == DATA[6:8]
    assert store.path(chunk).name == "chunk-4-7.data"


def test_read_of_a_missing_chunk_raises(store):
    with pytest.raises(KeyError):
        store.read(store.plan.chunks[0], 0, 4)


def test_write_of_the_wrong_length_raises_and_leaves_nothing(store):
    with pytest.raises(ValueError):
        store.write(store.plan.chunks[0], b"abc")
    assert list(store.folder.iterdir()) == []


def test_scan_keeps_good_chunks_and_deletes_the_rest(store):
    write(store, 0)
    write(store, 2)
    folder = store.folder
    (folder / "chunk-4-7.data.part").write_bytes(b"half")      # a crash before the rename
    (folder / "chunk-8-9.data").write_bytes(b"x")               # the wrong length
    (folder / "chunk-0-5.data").write_bytes(b"123456")          # another chunk size
    (folder / "notes.txt").write_text("not ours")               # left alone

    fresh = ChunkStore(folder, store.plan)
    assert fresh.scan() == {0}
    assert sorted(p.name for p in folder.iterdir()) == ["chunk-0-3.data", "notes.txt"]
    assert fresh.has(0) and not fresh.has(1) and not fresh.has(2)


def test_delete_all(store):
    write(store, 0)
    store.read(store.plan.chunks[0], 0, 1)  # an open handle
    (store.folder / "chunk-4-7.data.part").write_bytes(b"half")
    (store.folder / "notes.txt").write_text("not ours")
    store.delete_all()
    assert [p.name for p in store.folder.iterdir()] == ["notes.txt"]
    assert not store.has(0)


def test_handles_are_reused_and_bounded(tmp_path):
    data = make_bytes(100)
    store = ChunkStore(tmp_path, ChunkPlan(make_spec([data]), 10), max_open=3)
    for chunk in store.plan.chunks:
        store.write(chunk, data[chunk.start:chunk.end + 1])
    for _ in range(2):
        for chunk in store.plan.chunks:
            assert store.read(chunk, 0, 10) == data[chunk.start:chunk.end + 1]
            assert len(store._handles) <= 3
    store.close()
    assert len(store._handles) == 0
