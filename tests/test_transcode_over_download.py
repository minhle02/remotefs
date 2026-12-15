"""The transcoder next to a download from the mock server (phase 03)."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

import pytest

from archive_fakes import StreamOnlyDecryptor, TestGcmDecryptor, assert_matches, file_key, remote_of
from remotefilesystem.archives import open_plaintext
from remotefilesystem.download import DownloadSession, DownloadSettings, HttpFetcher
from remotefilesystem.events import EntryCompleted, TranscodeEvent
from remotefilesystem.spec import Part, RemoteFileSpec
from remotefilesystem.transcode import Transcoder
from mock_server import Hold
from transcode_fakes import EventLog, MemoryStore, assert_leaves

CHUNK = 16 * 1024
# Held: the end of the middle part (of 82 KB), fewer requests than there are workers, so the others go on.
HELD_FROM = 60_000


def settings(**changes: Any) -> DownloadSettings:
    values: dict[str, Any] = dict(chunk_size=CHUNK, workers=4, backoff=0.01, free_space_margin=0,
                                  read_timeout=30)
    values.update(changes)
    return DownloadSettings(**values)


def spec_for(mock_server, entry: dict) -> RemoteFileSpec:
    return RemoteFileSpec(id=entry["name"], version=1,
                          parts=tuple(Part(mock_server.url + p["url"], p["size"]) for p in entry["parts"]),
                          size_in_bytes=entry["size"])


def transcode(tmp_path: Path, mock_server, mock_data, name: str, rate: int,
              decryptor: TestGcmDecryptor | None = None, hold: Hold | None = None) -> tuple[MemoryStore, EventLog, list[bool]]:
    """Run the transcoder over a download; note, at each EntryCompleted, whether the download was done.

    A ``hold`` of the mock server is released after the first EntryCompleted has been noted."""
    entry = remote_of(mock_data, name)
    mock_server.settings.total_rate = rate
    store, log = MemoryStore(), EventLog()
    done_when_completed: list[bool] = []
    with DownloadSession(spec_for(mock_server, entry), tmp_path / "download", HttpFetcher(),
                         settings()) as session:
        decryptor = decryptor or TestGcmDecryptor(file_key(mock_data))

        def hear(event: TranscodeEvent) -> None:
            log(event)
            if isinstance(event, EntryCompleted):
                done_when_completed.append(session.done)
                if hold is not None:
                    hold.release()

        transcoder = Transcoder(session.spec, store, tmp_path / "spool", decryptor=decryptor,
                                password=lambda spec, path: entry["password"], on_event=hear)
        plaintext = open_plaintext(session.open, session.spec, decryptor, tmp_path / "plaintext")
        try:
            transcoder.run(plaintext)
            session.wait(60)
        finally:
            plaintext.close()
    return store, log, done_when_completed


@pytest.mark.parametrize("name", ["bugreport-7z-split", "bugreport-zip-spanned"])
def test_leaves_match_the_manifest_while_the_download_runs(tmp_path, mock_server, mock_data, name):
    entry = remote_of(mock_data, name)
    store, log, _ = transcode(tmp_path, mock_server, mock_data, name, rate=2_000_000)
    assert_leaves(store.leaves, entry["leaves"])
    log.assert_ordered()
    assert not list((tmp_path / "spool").iterdir()) and store.written == {}


def test_the_first_leaf_completes_before_the_download_is_done(tmp_path, mock_server, mock_data):
    # A zip is read entry by entry, so its first leaf is whole when the first chunks are there.
    # (py7zr asks for a whole solid block at once, so a 7z waits for its block: not checked here.)
    entry = remote_of(mock_data, "bugreport-zip-spanned")
    middle = entry["parts"][1]["url"]
    with mock_server.hold(middle, first=HELD_FROM) as hold:      # the end of the middle part waits; released when the first leaf is noted
        store, log, done_when_completed = transcode(tmp_path, mock_server, mock_data,
                                                    "bugreport-zip-spanned", rate=0, hold=hold)
    assert_leaves(store.leaves, entry["leaves"])
    assert done_when_completed and done_when_completed[0] is False


def test_encrypted_parts_with_random_access_complete_only_after_the_whole_download_was_checked(
        tmp_path, mock_server, mock_data):
    entry = remote_of(mock_data, "bugreport-7z-split-enc")
    store, log, done_when_completed = transcode(tmp_path, mock_server, mock_data,
                                                "bugreport-7z-split-enc", rate=1_000_000)
    assert_leaves(store.leaves, entry["leaves"])
    assert done_when_completed and all(done_when_completed)    # verify needs every byte
    assert sorted(log.paths(EntryCompleted)) == sorted(entry["leaves"])


def test_encrypted_parts_with_a_stream_only_hook_over_the_download(tmp_path, mock_server, mock_data):
    entry = remote_of(mock_data, "bugreport-7z-split-enc")
    store, log, _ = transcode(tmp_path, mock_server, mock_data, "bugreport-7z-split-enc",
                              rate=2_000_000, decryptor=StreamOnlyDecryptor(file_key(mock_data)))
    assert_leaves(store.leaves, entry["leaves"])
    log.assert_ordered()


def test_cancel_while_downloading_stops_the_run_and_leaves_nothing(tmp_path, mock_server, mock_data):
    from remotefilesystem.errors import Cancelled
    entry = remote_of(mock_data, "bugreport-zip-spanned")
    mock_server.settings.total_rate = 200_000
    store = MemoryStore()
    with DownloadSession(spec_for(mock_server, entry), tmp_path / "download", HttpFetcher(),
                         settings()) as session:
        transcoder = Transcoder(session.spec, store, tmp_path / "spool", on_event=lambda e: None)
        plaintext = open_plaintext(session.open, session.spec, None, tmp_path / "plaintext")
        timer = threading.Timer(0.5, transcoder.cancel)
        timer.start()
        try:
            with pytest.raises(Cancelled):
                transcoder.run(plaintext)
        finally:
            timer.cancel()
            plaintext.close()
    assert store.written == {} and not list((tmp_path / "spool").iterdir())
    assert len(store.files) < len(entry["leaves"])
    assert_matches({p: d for p, d in store.leaves.items()}, entry["leaves"], set(store.files))
