"""The public API end to end over the mock server and ``HttpFetcher`` (phase 05)."""

from __future__ import annotations

import time

import pytest

from api_fakes import (
    EventRecorder,
    api_settings,
    assert_story_in_order,
    decryptor_for,
    leaf_paths,
    open_in_child,
    sha256,
    story,
)
from archive_fakes import file_key, remote_of
from remotefilesystem import Completed, Downloading, EntryAdded, EntryCompleted, HttpFetcher, RemoteFileSpec
from remotefilesystem.spec import Part


# Held: the end of the middle part (of 82 KB), fewer requests than there are workers, so the others go on.
HELD_FROM = 60_000


def server_spec(mock_server, mock_data, name: str, version: int = 1) -> RemoteFileSpec:
    entry = remote_of(mock_data, name)
    return RemoteFileSpec(id=name, version=version,
                          parts=tuple(Part(mock_server.url + p["url"], p["size"]) for p in entry["parts"]),
                          size_in_bytes=entry["size"])


def requests(mock_server) -> int:
    return len(mock_server.stats.snapshot()["requests"])


@pytest.mark.parametrize("name", ["bugreport-7z-split", "bugreport-zip-spanned"])
def test_end_to_end_events_come_in_order_and_every_leaf_reads(mock_server, mock_data, rfs_factory, name):
    spec = server_spec(mock_server, mock_data, name)
    settings = api_settings()
    rfs = rfs_factory(HttpFetcher(), decryptor=decryptor_for(mock_data), settings=settings)
    recorder = EventRecorder()
    handle = rfs.open(spec, on_event=recorder)
    recorder.wait_for(Completed)
    events = recorder.snapshot()
    assert_story_in_order(events)                                            # R-EVT-2
    expected = remote_of(mock_data, name)["leaves"]
    assert set(leaf_paths(events, EntryCompleted)) == set(expected)
    for path, leaf in expected.items():
        assert sha256(handle.read(path)) == leaf["sha256"]
    progress = [(t, e) for t, e in zip(recorder.times, events) if isinstance(e, Downloading)]
    assert progress and progress[-1][1].bytes_done == progress[-1][1].bytes_total == spec.size_in_bytes
    done = [e.bytes_done for _, e in progress]
    assert done == sorted(done)
    interval = settings.download.progress_interval
    for (before, _), (after, _) in zip(progress[:-2], progress[1:-1]):       # the last one is forced
        assert after - before >= interval * 0.8
    assert handle.status == "complete"
    assert requests(mock_server) > 0


def test_a_leaf_is_read_while_the_rest_still_downloads(mock_server, mock_data, rfs_factory):
    name = "bugreport-zip-spanned"
    spec = server_spec(mock_server, mock_data, name)
    middle = remote_of(mock_data, name)["parts"][1]["url"]
    rfs = rfs_factory(HttpFetcher(), decryptor=decryptor_for(mock_data), settings=api_settings())
    recorder = EventRecorder()
    with mock_server.hold(middle, first=HELD_FROM) as hold:                  # the end of the middle part waits
        handle = rfs.open(spec, on_event=recorder)
        first = recorder.wait_for(EntryCompleted, 60).path
        data = handle.read(first)
        assert hold.wait_hit(60)                            # the download reached the held part, and waits
        assert handle.status == "building" and not hold.released
        assert sha256(data) == remote_of(mock_data, name)["leaves"][first]["sha256"]
        last = [e for e in recorder.snapshot() if isinstance(e, Downloading)]
        assert not last or last[-1].bytes_done < spec.size_in_bytes
    assert handle.wait(60).completed
    assert any(isinstance(e, EntryAdded) for e in recorder.snapshot())


def test_a_second_instance_in_another_process_replays_a_complete_version_with_no_request(
        mock_server, mock_data, rfs_factory, tmp_path):
    name = "bugreport-7z-split"
    spec = server_spec(mock_server, mock_data, name)
    rfs = rfs_factory(HttpFetcher(), decryptor=decryptor_for(mock_data), settings=api_settings())
    handle = rfs.open(spec)
    assert handle.wait(60).completed
    asked = requests(mock_server)
    assert asked > 0
    mock_server.stats.reset()
    child = open_in_child(tmp_path / "cache", spec, fetcher="http", key=file_key(mock_data))
    completed, kinds_seen, status, leaves = child.result()
    assert completed and status == "complete" and kinds_seen[-1] == "Completed"
    assert leaves == len(remote_of(mock_data, name)["leaves"])
    assert "Downloading" not in kinds_seen
    assert requests(mock_server) == 0
    assert len(story(handle)) >= leaves * 2
