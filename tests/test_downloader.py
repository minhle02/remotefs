"""The Downloader, with a fake fetcher and a temp folder."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from fakes import FakeFetcher, make_bytes, make_spec, permanent, transient
from remotefilesystem.download import ChunkPlan, ChunkStore, Downloader, DownloadSettings
from remotefilesystem.errors import DownloadFailed, NotEnoughSpace

CHUNK = 16


def settings(**changes) -> DownloadSettings:
    values: dict[str, Any] = dict(chunk_size=CHUNK, workers=4, backoff=0.001, free_space_margin=0,
                  progress_interval=0)
    values.update(changes)
    return DownloadSettings(**values)


def make(tmp_path, parts: list[bytes], fetcher: FakeFetcher | None = None, **kwargs):
    spec = make_spec(parts)
    s = kwargs.pop("settings", None) or settings()
    store = ChunkStore(tmp_path / "download", ChunkPlan(spec, s.chunk_size))
    fetcher = fetcher or FakeFetcher(parts)
    return Downloader(spec, store, fetcher, s, **kwargs), store, fetcher


def joined(store: ChunkStore) -> bytes:
    return b"".join(store.read(c, 0, c.length) for c in store.plan.chunks)


async def test_every_chunk_is_written_across_parts(tmp_path):
    parts = [make_bytes(37, 1), make_bytes(5, 2), make_bytes(70, 3)]
    downloader, store, fetcher = make(tmp_path, parts)
    await downloader.run()
    assert joined(store) == b"".join(parts)
    assert len(list(store.folder.iterdir())) == len(store.plan.chunks)


async def test_first_and_last_chunks_come_before_the_rest(tmp_path):
    data = make_bytes(CHUNK * 6)
    downloader, _, fetcher = make(tmp_path, [data], settings=settings(workers=1))
    await downloader.run()
    assert fetcher.offsets() == [0, 5 * CHUNK, CHUNK, 2 * CHUNK, 3 * CHUNK, 4 * CHUNK]


async def test_want_moves_a_chunk_to_the_front(tmp_path):
    data = make_bytes(CHUNK * 20)
    fetcher = FakeFetcher([data], delay=0.01)
    downloader, _, _ = make(tmp_path, [data], fetcher, settings=settings(workers=1))
    run = asyncio.create_task(downloader.run())
    while len(fetcher.calls) < 3:
        await asyncio.sleep(0.001)
    await downloader.want(15)
    assert 15 * CHUNK in fetcher.offsets()[3:5]
    await run


async def test_want_before_the_download_starts_is_kept(tmp_path):
    data = make_bytes(CHUNK * 6)
    downloader, _, fetcher = make(tmp_path, [data], settings=settings(workers=1))
    wanted = asyncio.create_task(downloader.want(3))
    await asyncio.sleep(0)
    await downloader.run()
    await wanted
    assert fetcher.offsets()[0] == 3 * CHUNK


async def test_transient_errors_and_short_bodies_are_retried(tmp_path):
    data = make_bytes(CHUNK * 4)
    fetcher = FakeFetcher([data])
    fetcher.errors = [transient(), transient(), transient()]
    fetcher.short = {(0, 2 * CHUNK)}
    downloader, store, _ = make(tmp_path, [data], fetcher)
    await downloader.run()
    assert joined(store) == data
    assert len(fetcher.calls) == 4 + 3 + 1


async def test_a_permanent_error_fails_at_once_and_stops_the_others(tmp_path):
    data = make_bytes(CHUNK * 40)
    fetcher = FakeFetcher([data], delay=0.005)
    fetcher.errors_at[(0, 0)] = [permanent("HTTP 404")]
    downloader, _, _ = make(tmp_path, [data], fetcher, settings=settings(workers=2))
    waiting = asyncio.create_task(downloader.want(30))
    with pytest.raises(DownloadFailed) as caught:
        await downloader.run()
    assert caught.value.chunk == 0 and "HTTP 404" in str(caught.value)
    assert fetcher.offsets().count(0) == 1          # not retried
    assert len(fetcher.calls) < 40                  # the others stopped
    with pytest.raises(DownloadFailed):
        await waiting


async def test_the_last_retry_fails_the_download(tmp_path):
    data = make_bytes(CHUNK * 2)
    fetcher = FakeFetcher([data])
    fetcher.errors_at[(0, CHUNK)] = [transient()] * 3
    downloader, _, _ = make(tmp_path, [data], fetcher, settings=settings(retries=2))
    with pytest.raises(DownloadFailed) as caught:
        await downloader.run()
    assert caught.value.chunk == 1
    assert fetcher.offsets().count(CHUNK) == 3


async def test_a_resume_fetches_only_the_missing_chunks(tmp_path):
    data = make_bytes(CHUNK * 5)
    downloader, store, fetcher = make(tmp_path, [data])
    for index in (0, 2, 3):
        chunk = store.plan.chunks[index]
        store.write(chunk, data[chunk.start:chunk.end + 1])
    await downloader.run()
    assert sorted(fetcher.offsets()) == [CHUNK, 4 * CHUNK]
    assert joined(store) == data


async def test_a_complete_download_fetches_nothing(tmp_path):
    data = make_bytes(CHUNK * 3)
    first, _, _ = make(tmp_path, [data])
    await first.run()
    again, store, fetcher = make(tmp_path, [data])
    await again.run()
    assert fetcher.calls == []
    await again.want(1)


async def test_not_enough_space_comes_before_any_fetch(tmp_path):
    data = make_bytes(CHUNK * 3)
    downloader, _, fetcher = make(tmp_path, [data],
                                  disk_usage=lambda _: SimpleNamespace(free=10))
    with pytest.raises(NotEnoughSpace) as caught:
        await downloader.run()
    assert caught.value.needed == len(data) and caught.value.free == 10
    assert fetcher.calls == []
    with pytest.raises(NotEnoughSpace):
        await downloader.want(0)


async def test_progress_ends_at_the_total(tmp_path):
    data = make_bytes(CHUNK * 4)
    calls: list[tuple[int, int]] = []
    downloader, _, _ = make(tmp_path, [data], on_progress=lambda d, t: calls.append((d, t)))
    await downloader.run()
    assert calls[-1] == (len(data), len(data))
    assert [d for d, _ in calls] == sorted(d for d, _ in calls)


async def test_progress_is_throttled(tmp_path):
    data = make_bytes(CHUNK * 8)
    calls: list[tuple[int, int]] = []
    downloader, _, _ = make(tmp_path, [data], settings=settings(progress_interval=60),
                            on_progress=lambda d, t: calls.append((d, t)))
    await downloader.run()
    assert len(calls) == 2                      # the first chunk, then the end
    assert calls[-1] == (len(data), len(data))


async def test_a_progress_callback_that_raises_does_not_stop_the_download(tmp_path):
    data = make_bytes(CHUNK * 2)
    def broken(done: int, total: int) -> None:
        raise RuntimeError("callback")
    downloader, store, _ = make(tmp_path, [data], on_progress=broken)
    await downloader.run()
    assert joined(store) == data


async def test_close_fails_the_download_and_the_readers(tmp_path):
    data = make_bytes(CHUNK * 10)
    fetcher = FakeFetcher([data], delay=0.02)
    downloader, _, _ = make(tmp_path, [data], fetcher, settings=settings(workers=1))
    run = asyncio.create_task(downloader.run())
    await asyncio.sleep(0.03)                    # chunk 0 is done, the last one is fetching
    waiting = asyncio.create_task(downloader.want(7))
    await asyncio.sleep(0)
    await downloader.close()
    with pytest.raises(DownloadFailed, match="closed"):
        await run
    with pytest.raises(DownloadFailed, match="closed"):
        await waiting


class _FullDiskStore(ChunkStore):
    """A store whose disk fills up: every write raises, as the OS would."""

    def write(self, chunk, data):
        raise OSError(28, "No space left on device", "/home/someone/secret/chunk.part")


async def test_a_write_error_fails_the_download_without_naming_a_path(tmp_path):
    data = make_bytes(CHUNK * 2)
    spec = make_spec([data])
    store = _FullDiskStore(tmp_path / "download", ChunkPlan(spec, CHUNK))
    downloader = Downloader(spec, store, FakeFetcher([data]), settings())
    with pytest.raises(DownloadFailed) as caught:
        await downloader.run()
    assert "No space left on device" in str(caught.value)
    assert "secret" not in str(caught.value)
