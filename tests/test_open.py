"""Opening a remote file: each row of INTENT §5.5, and R-OPEN-1 (phase 05)."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from api_fakes import (
    FileFetcher,
    api_settings,
    assert_story_in_order,
    decryptor_for,
    file_spec,
    kinds,
    leaf_paths,
    open_in_child,
    sha256,
    story,
    wait_until,
)
from archive_fakes import file_key, remote_of
from cache_fakes import HeldLock
from remotefilesystem import (
    Completed,
    Downloading,
    EntryCompleted,
    EntryFailed,
    PartFailed,
    StaleSpec,
)
from remotefilesystem.cache import RemoteCache, remote_folder_name
from remotefilesystem.cache._remote import LOCK_NAME

NAME = "bugreport-7z-split"
SMALL = "bugreport-zip-spanned"


@pytest.fixture
def open_rfs(rfs_factory, mock_data):
    def make(fetcher=None, **settings):
        return rfs_factory(fetcher or FileFetcher(), decryptor=decryptor_for(mock_data),
                           settings=api_settings(**settings))
    return make


def build_to_the_end(rfs, spec):
    handle = rfs.open(spec)
    assert handle.wait(60).completed
    return handle


def disk_bytes_of_chunks(tmp_path: Path, spec) -> int:
    folder = tmp_path / "cache" / remote_folder_name(spec) / f"v{spec.version}" / "download"
    return sum(f.stat().st_size for f in folder.glob("chunk-*.data"))


def test_nothing_in_the_cache_builds_and_tells_the_story_to_the_end(open_rfs, mock_data):
    spec = file_spec(mock_data, NAME)
    fetcher = FileFetcher()
    handle = open_rfs(fetcher).open(spec)
    events = story(handle)
    assert_story_in_order(events)
    assert isinstance(events[-1], Completed)
    expected = remote_of(mock_data, NAME)["leaves"]
    assert set(leaf_paths(events, EntryCompleted)) == set(expected)
    assert {e.path for e in events if isinstance(e, EntryFailed)} == set(remote_of(mock_data, NAME)["failed"])
    assert any(isinstance(e, Downloading) for e in events)
    assert handle.status == "complete" and handle.version == 1 and fetcher.calls


def test_a_complete_version_returns_at_once_with_the_rows_as_events_and_no_fetch(open_rfs, mock_data):
    spec = file_spec(mock_data, "bugreport-zip-split-enc-part2-tampered")
    first = open_rfs()
    original = story(build_to_the_end(first, spec))
    first.close()

    fetcher = FileFetcher()
    handle = open_rfs(fetcher).open(spec)
    assert handle.status == "complete"
    replayed = story(handle)
    assert fetcher.calls == []
    assert_story_in_order(replayed)
    assert isinstance(replayed[-1], Completed) and kinds(replayed).count("Completed") == 1
    assert not any(isinstance(e, Downloading) for e in replayed)
    assert set(leaf_paths(replayed, EntryCompleted)) == set(leaf_paths(original, EntryCompleted))
    assert {e.path: e.why for e in replayed if isinstance(e, EntryFailed)} == \
           {e.path: e.why for e in original if isinstance(e, EntryFailed)} and \
           any(isinstance(e, EntryFailed) for e in replayed)
    assert [e for e in replayed if isinstance(e, PartFailed)] == [e for e in original if isinstance(e, PartFailed)] \
           and any(isinstance(e, PartFailed) for e in replayed)


def test_a_version_half_done_resumes_and_fetches_only_the_missing_chunks(open_rfs, mock_data, tmp_path):
    spec = file_spec(mock_data, SMALL)
    slow = FileFetcher(delay=0.05)
    first = open_rfs(slow)
    handle = first.open(spec)
    wait_until(lambda: len(slow.calls) >= 6, what="some chunks")
    first.close()
    assert handle.status == "cancelled"
    assert RemoteCache(tmp_path / "cache" / remote_folder_name(spec)).state(1).state == "building"  # type: ignore[union-attr]
    on_disk = disk_bytes_of_chunks(tmp_path, spec)
    assert 0 < on_disk < spec.size_in_bytes

    fetcher = FileFetcher()
    second = open_rfs(fetcher)
    resumed = second.open(spec)
    events = story(resumed)
    assert isinstance(events[-1], Completed)
    asked = {(p, o) for _, p, o, _ in fetcher.calls}
    assert len(asked) == len(fetcher.calls)
    assert sum(length for *_, length in fetcher.calls) == spec.size_in_bytes - on_disk
    expected = remote_of(mock_data, SMALL)["leaves"]
    assert set(leaf_paths(events, EntryCompleted)) == set(expected)
    for path, leaf in expected.items():
        assert sha256(resumed.read(path)) == leaf["sha256"]


def test_an_older_version_in_the_cache_builds_the_new_one_while_the_old_one_still_serves(open_rfs, mock_data):
    old, new = file_spec(mock_data, SMALL, version=1), file_spec(mock_data, SMALL, version=2)
    fetcher = FileFetcher()
    rfs = open_rfs(fetcher)
    build_to_the_end(rfs, old)
    fetcher.calls.clear()
    fetcher.hold(0)
    building = rfs.open(new)
    wait_until(lambda: building.status == "building", what="the new build")
    served = rfs.open(old)
    assert served.status == "complete" and served.version == 1
    assert building.status == "building"
    fetcher.release(0)
    assert building.wait(60).completed and building.version == 2
    after = rfs.open(old)                               # the spec is older than the cache now
    assert after.version == 2 and after.status == "complete"


def test_a_newer_version_in_the_cache_serves_the_older_spec_by_default(open_rfs, mock_data):
    first = open_rfs()
    build_to_the_end(first, file_spec(mock_data, SMALL, version=2))
    first.close()
    fetcher = FileFetcher()
    handle = open_rfs(fetcher).open(file_spec(mock_data, SMALL, version=1))
    assert handle.version == 2 and handle.status == "complete" and handle.spec.version == 1
    assert isinstance(story(handle)[-1], Completed) and fetcher.calls == []
    assert handle.identity("a") == f"{SMALL}@2/a"


def test_a_newer_version_in_the_cache_is_stale_spec_with_the_error_setting(open_rfs, mock_data):
    first = open_rfs()
    build_to_the_end(first, file_spec(mock_data, SMALL, version=2))
    first.close()
    fetcher = FileFetcher()
    rfs = open_rfs(fetcher, older_spec="error")
    with pytest.raises(StaleSpec) as caught:
        rfs.open(file_spec(mock_data, SMALL, version=1))
    assert (caught.value.requested, caught.value.serving) == (1, 2) and fetcher.calls == []
    assert rfs.open(file_spec(mock_data, SMALL, version=2)).version == 2     # the same version is fine


def test_eight_threads_opening_one_spec_get_one_build_and_the_same_story(open_rfs, mock_data):
    spec = file_spec(mock_data, NAME)
    fetcher = FileFetcher(delay=0.01)
    rfs = open_rfs(fetcher)
    stories: list = [None] * 8
    handles: list = [None] * 8
    gate = threading.Barrier(8)

    def work(i: int) -> None:
        gate.wait()
        handles[i] = rfs.open(spec)
        stories[i] = story(handles[i])

    threads = [threading.Thread(target=work, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert all(s is not None for s in stories)
    steady = [[e for e in s if not isinstance(e, Downloading)] for s in stories]
    assert all(s == steady[0] for s in steady) and isinstance(steady[0][-1], Completed)
    assert len({(p, o) for _, p, o, _ in fetcher.calls}) == len(fetcher.calls)       # each chunk once
    assert sum(length for *_, length in fetcher.calls) == spec.size_in_bytes
    assert all(h.status == "complete" for h in handles)


def test_another_process_holding_the_writer_lock_leaves_the_build_waiting_until_it_lets_go(
        open_rfs, mock_data, tmp_path):
    spec = file_spec(mock_data, SMALL)
    folder = tmp_path / "cache" / remote_folder_name(spec)
    folder.mkdir(parents=True)
    fetcher = FileFetcher()
    rfs = open_rfs(fetcher)
    with HeldLock(folder / LOCK_NAME, shared=False):
        handle = rfs.open(spec)
        wait_until(lambda: handle.status == "waiting", what="waiting")
        assert handle.status == "waiting" and fetcher.calls == []
        with pytest.raises(TimeoutError):
            handle.wait(0.3)
        assert handle.status == "waiting"
    wait_until(lambda: handle.status in ("building", "complete"), what="building")
    assert handle.wait(60).completed and handle.status == "complete"


def test_a_version_completed_by_another_process_while_we_waited_is_replayed_without_a_fetch(
        open_rfs, mock_data, tmp_path):
    spec = file_spec(mock_data, SMALL)
    child = open_in_child(tmp_path / "cache", spec, delay=0.15, key=file_key(mock_data))
    child.started()
    fetcher = FileFetcher()
    rfs = open_rfs(fetcher)
    handle = rfs.open(spec)
    assert handle.status in ("waiting", "queued")
    completed, child_story, child_status, child_leaves = child.result()
    assert completed and child_status == "complete" and child_leaves > 0
    assert handle.wait(60).completed and handle.status == "complete"
    events = story(handle)
    assert fetcher.calls == []
    assert_story_in_order(events)
    assert set(leaf_paths(events, EntryCompleted)) == set(remote_of(mock_data, SMALL)["leaves"])
    for path, leaf in remote_of(mock_data, SMALL)["leaves"].items():
        assert sha256(handle.read(path)) == leaf["sha256"]


def test_with_one_build_slot_the_second_remote_file_is_queued_until_the_first_ends(open_rfs, mock_data):
    first, second = file_spec(mock_data, SMALL), file_spec(mock_data, "bugreport-tar-gz")
    fetcher = FileFetcher()
    fetcher.hold(0)
    rfs = open_rfs(fetcher, max_builds=1)
    one, two = rfs.open(first), rfs.open(second)
    wait_until(lambda: one.status == "building", what="the first build")
    assert two.status == "queued"
    with pytest.raises(TimeoutError):
        two.wait(0.2)
    fetcher.release(0)
    assert one.wait(60).completed and two.wait(60).completed
    assert two.status == "complete"


def test_the_callback_gets_the_whole_story_on_a_thread_of_its_own(open_rfs, mock_data):
    from api_fakes import EventRecorder
    spec = file_spec(mock_data, SMALL)
    recorder = EventRecorder()
    handle = open_rfs().open(spec, on_event=recorder)
    recorder.wait_for(Completed)
    handle.close()
    assert recorder.snapshot()[-1] == Completed()
    assert threading.get_ident() not in recorder.threads
    assert_story_in_order([e for e in recorder.snapshot()])
