"""``RemoteFileSystem``: closing, resuming, sweeps on open, no local path in a message, fakes of failure."""

from __future__ import annotations

import logging
import threading

import pytest

from api_fakes import (
    EventRecorder,
    FileFetcher,
    api_settings,
    assert_story_in_order,
    decryptor_for,
    file_spec,
    leaf_paths,
    settle_sweep,
    sha256,
    story,
    wait_until,
)
from archive_fakes import file_key, remote_of
from cache_fakes import FakeClock, HeldLock
from remotefilesystem import (
    CacheSettings,
    Closed,
    Completed,
    EntryCompleted,
    EntryFailed,
    Failed,
    FetchError,
    PartFailed,
    RemoteFileSystem,
)
from remotefilesystem.cache import RemoteCache, remote_folder_name
from remotefilesystem.cache._remote import LOCK_NAME

SMALL = "bugreport-zip-spanned"


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def open_rfs(rfs_factory, mock_data, clock):
    def make(fetcher=None, **settings):
        settings.setdefault("cache", CacheSettings(clock=clock))
        return rfs_factory(fetcher or FileFetcher(), decryptor=decryptor_for(mock_data),
                           settings=api_settings(**settings))
    return make


def state_of(tmp_path, spec, version=1):
    remote = RemoteCache(tmp_path / "cache" / remote_folder_name(spec))
    try:
        info = remote.state(version)
        return info.state if info else None
    finally:
        remote.close()


def test_close_during_a_build_tells_closed_leaves_the_version_building_and_a_new_instance_resumes(
        open_rfs, rfs_factory, mock_data, tmp_path):
    spec = file_spec(mock_data, SMALL)
    slow = FileFetcher(delay=0.05)
    rfs = open_rfs(slow)
    recorder = EventRecorder()
    handle = rfs.open(spec, on_event=recorder)
    wait_until(lambda: len(slow.calls) >= 4, what="some chunks")
    rfs.close()
    assert recorder.snapshot()[-1] == Failed("closed") and handle.status == "cancelled"
    assert state_of(tmp_path, spec) == "building"
    with pytest.raises(Closed):
        handle.read("README.txt")

    again = open_rfs(FileFetcher())
    resumed = again.open(spec)
    assert resumed.wait(60).completed
    expected = remote_of(mock_data, SMALL)["leaves"]
    assert set(leaf_paths(story(resumed), EntryCompleted)) == set(expected)
    for path, leaf in expected.items():
        assert sha256(resumed.read(path)) == leaf["sha256"]


def test_close_tells_closed_to_a_queued_build_and_to_one_waiting_for_the_writer_lock(
        open_rfs, mock_data, tmp_path):
    first, second = file_spec(mock_data, SMALL), file_spec(mock_data, "bugreport-tar-gz")
    folder = tmp_path / "cache" / remote_folder_name(first)
    folder.mkdir(parents=True)
    rfs = open_rfs(max_builds=1)
    with HeldLock(folder / LOCK_NAME, shared=False):
        one = rfs.open(first, on_event=(rec_one := EventRecorder()))
        two = rfs.open(second, on_event=(rec_two := EventRecorder()))
        wait_until(lambda: one.status == "waiting", what="waiting")
        assert two.status == "queued"
        rfs.close()                                      # does not wait for the other process
    assert rec_one.snapshot()[-1] == Failed("closed") and rec_two.snapshot()[-1] == Failed("closed")
    assert one.status == two.status == "cancelled"
    assert state_of(tmp_path, second) is None            # never began


def test_open_and_sweep_after_close_raise_closed_and_close_is_idempotent(open_rfs, mock_data):
    rfs = open_rfs()
    rfs.close()
    rfs.close()
    with pytest.raises(Closed):
        rfs.open(file_spec(mock_data, SMALL))
    with pytest.raises(Closed):
        rfs.sweep()


def test_the_context_manager_closes_and_closes_the_fetcher(mock_data, tmp_path, no_leaked_threads):
    fetcher = FileFetcher()
    with RemoteFileSystem(tmp_path / "cache", fetcher, decryptor=decryptor_for(mock_data),
                          settings=api_settings()) as rfs:
        assert rfs.open(file_spec(mock_data, SMALL)).wait(60).completed
    assert fetcher.closed


def test_open_sweeps_at_most_once_per_interval(open_rfs, mock_data, clock):
    rfs = open_rfs(sweep_interval=3600)
    calls: list[float] = []
    real = rfs._root.sweep

    def counted():
        calls.append(clock.now)
        return real()

    rfs._root.sweep = counted                              # type: ignore[method-assign]
    spec = file_spec(mock_data, SMALL)
    rfs.open(spec)
    settle_sweep(rfs)
    rfs.open(spec)
    clock.advance(seconds=3000)
    rfs.open(spec)
    settle_sweep(rfs)
    assert len(calls) == 1
    clock.advance(seconds=700)
    rfs.open(spec)
    settle_sweep(rfs)
    assert len(calls) == 2
    assert rfs.sweep() is not None and len(calls) == 3     # an explicit sweep runs now


def test_the_sweep_on_open_deletes_what_has_expired(open_rfs, mock_data, clock, tmp_path):
    spec_a, spec_b = file_spec(mock_data, SMALL), file_spec(mock_data, "plain-log")
    rfs = open_rfs(sweep_interval=3600)
    first = rfs.open(spec_a)
    assert first.wait(60).completed
    first.close()
    settle_sweep(rfs)
    clock.advance(days=4)
    rfs.open(spec_b)
    settle_sweep(rfs)
    assert state_of(tmp_path, spec_a) is None


def test_no_event_and_no_error_names_a_local_path(open_rfs, rfs_factory, mock_data, tmp_path, caplog):
    cache = str(tmp_path)
    data_root = str(mock_data[0])
    tampered = file_spec(mock_data, "bugreport-7z-split-enc-part2-tampered")
    broken = file_spec(mock_data, "bugreport-broken-tar-gz")
    gone = file_spec(mock_data, "bugreport-tar-xz", version=3)
    fetcher = FileFetcher()
    fetcher.errors = [FetchError("not there", transient=False)] * 20
    seen: list = []
    with caplog.at_level(logging.INFO, logger="remotefilesystem"):
        rfs = open_rfs()
        for spec in (tampered, broken):
            handle = rfs.open(spec)
            handle.wait(60)
            events = story(handle)
            seen.extend(events)
            for event in events:
                if isinstance(event, (EntryFailed, PartFailed, Failed)):
                    assert cache not in repr(event) and data_root not in repr(event)
            for event in events:
                if isinstance(event, EntryFailed):
                    with pytest.raises(Exception) as caught:
                        handle.read(event.path)
                    assert cache not in str(caught.value) and data_root not in str(caught.value)
            with pytest.raises(Exception) as caught:
                handle.read("not/there")
            assert cache not in str(caught.value)
        down = open_rfs(fetcher)
        failed_handle = down.open(gone)
        outcome = failed_handle.wait(60)
        assert not outcome.completed and outcome.why
        seen.extend(story(failed_handle))
    assert any(isinstance(e, Failed) for e in seen) and any(isinstance(e, PartFailed) for e in seen)
    assert all(cache not in repr(e) and data_root not in repr(e) for e in seen)
    assert all(cache not in r.getMessage() and data_root not in r.getMessage() for r in caplog.records)


def test_a_tampered_part_is_part_failed_the_version_completes_and_the_other_leaves_read(open_rfs, mock_data):
    name = "bugreport-7z-split-enc-part2-tampered"
    entry = remote_of(mock_data, name)
    manifest = remote_of(mock_data, "bugreport-7z-split-enc")["leaves"]
    rfs = open_rfs()
    recorder = EventRecorder()
    handle = rfs.open(file_spec(mock_data, name), on_event=recorder)
    recorder.wait_for(Completed)
    events = recorder.snapshot()
    assert_story_in_order(events)
    assert [e.name for e in events if isinstance(e, PartFailed)] == \
           [entry["parts"][1]["url"].rsplit("/", 1)[-1]]
    done = leaf_paths(events, EntryCompleted)
    assert done and set(done) <= set(manifest)
    for path in done:
        assert sha256(handle.read(path)) == manifest[path]["sha256"]


def test_a_download_that_fails_for_good_is_failed_and_the_next_open_tries_again(open_rfs, mock_data, tmp_path):
    spec = file_spec(mock_data, SMALL)
    fetcher = FileFetcher()
    fetcher.errors = [FetchError("gone", transient=False)] * 50
    rfs = open_rfs(fetcher)
    handle = rfs.open(spec)
    outcome = handle.wait(60)
    assert not outcome.completed and "gone" in (outcome.why or "") and handle.status == "failed"
    assert story(handle)[-1] == Failed(outcome.why or "")
    assert state_of(tmp_path, spec) == "failed"
    fetcher.errors = []
    again = rfs.open(spec)
    assert again.wait(60).completed and again.status == "complete"


def test_a_bug_in_a_hook_is_an_internal_error_logged_not_swallowed(rfs_factory, mock_data, caplog):
    from remotefilesystem.archives import FileDecryptor

    class Broken(FileDecryptor):
        def plain_name(self, name):
            raise RuntimeError("a bug in the caller's hook")

        def decryption(self, spec, path):
            raise AssertionError

    rfs = rfs_factory(FileFetcher(), decryptor=Broken(), settings=api_settings())
    with caplog.at_level(logging.ERROR, logger="remotefilesystem"):
        handle = rfs.open(file_spec(mock_data, SMALL))
        outcome = handle.wait(60)
    assert not outcome.completed and outcome.why == "internal error"
    assert any("unexpected error" in r.getMessage() for r in caplog.records)


def test_a_callback_never_runs_with_a_lock_of_the_library_held(open_rfs, mock_data):
    rfs = open_rfs()
    recorder = EventRecorder(probes=[rfs._lock])
    handle = rfs.open(file_spec(mock_data, SMALL), on_event=recorder)
    recorder.probes.extend([handle._bus._lock, handle._lock])
    recorder.wait_for(Completed)
    assert recorder.free and all(recorder.free)
    assert threading.get_ident() not in recorder.threads
    late = EventRecorder(probes=[rfs._lock, handle._bus._lock, handle._lock])
    again = rfs.open(handle.spec, on_event=late)           # a complete version: the callback gets the replay
    late.wait_for(Completed)
    assert all(late.free) and len(late.events) > 1 and again.status == "complete"


# --- a remote file that changes between two opens of one version (phase 06 section 3.4) ----------

import asyncio  # noqa: E402

from remotefilesystem import HttpFetcher, Part, RemoteFileSpec  # noqa: E402
from remotefilesystem.cache._names import long_path  # noqa: E402

CHUNK_SIZE = 16 * 1024


class StallingHttpFetcher(HttpFetcher):
    """A real ``HttpFetcher`` that never answers for the ranges ``stall`` picks: a download cut short."""

    def __init__(self, stall) -> None:
        super().__init__()
        self._stall = stall

    async def fetch(self, spec, part, offset, length):
        while self._stall(offset):
            await asyncio.sleep(0.01)
        return await super().fetch(spec, part, offset, length)


def test_a_file_that_changes_between_two_opens_fails_the_resume_and_stores_nothing_of_it(
        open_rfs, mock_server, mock_data, tmp_path):
    folder = mock_data[0] / "changing-rfs"
    folder.mkdir(exist_ok=True)
    old, new = bytes(range(256)) * 400, bytes(reversed(range(256))) * 450       # 100 KiB, then 112.5 KiB
    (folder / "app.log").write_bytes(old)
    url = mock_server.url + "/changing-rfs/app.log"
    spec = RemoteFileSpec(id="changing", version=1, parts=(Part(url, len(old)),), size_in_bytes=len(old))
    download = tmp_path / "cache" / remote_folder_name(spec) / "v1" / "download"
    try:
        first = open_rfs(StallingHttpFetcher(lambda offset: offset == 4 * CHUNK_SIZE))
        first.open(spec)
        wait_until(lambda: (download / "validators.json").is_file()
                   and len(list(download.glob("chunk-*.data"))) >= 4, what="a part of the download")
        first.close()                                                       # the version stays building
        assert state_of(tmp_path, spec) == "building"

        mock_server.replace_file("changing-rfs/app.log", new)               # the same version, a new file
        second = open_rfs(HttpFetcher())
        recorder = EventRecorder()
        handle = second.open(spec, on_event=recorder)
        outcome = handle.wait(60)
        assert not outcome.completed and "remote file changed" in (outcome.why or "")
        assert story(handle)[-1] == Failed(outcome.why or "")
        assert not leaf_paths(story(handle), EntryCompleted)
        assert state_of(tmp_path, spec) == "failed"
        assert not list(long_path(download).glob("chunk-*")) and not (download / "validators.json").exists()
        remote = RemoteCache(tmp_path / "cache" / remote_folder_name(spec))
        try:
            assert [e for e in remote.entries(1) if e.state == "complete"] == []
            assert not list((remote.version_folder(1) / "store").rglob("*.zst"))
        finally:
            remote.close()

        newer = RemoteFileSpec(id="changing", version=2, parts=(Part(url, len(new)),), size_in_bytes=len(new))
        again = second.open(newer)                                         # a new version starts clean
        assert again.wait(60).completed and again.read("app.log") == new
    finally:
        (folder / "app.log").unlink(missing_ok=True)
