"""``Handle``: read, stream, materialize, leases, damage and closing (R-API-1 to R-API-6)."""

from __future__ import annotations

import io
import sys
import threading

import pytest

from api_fakes import (
    FileFetcher,
    api_settings,
    decryptor_for,
    file_spec,
    settle_sweep,
    sha256,
)
from archive_fakes import remote_of
from cache_fakes import FakeClock
from remotefilesystem import (
    CacheSettings,
    Closed,
    EntryNotFound,
    EntryUnavailable,
    LeafDamaged,
    LeafStream,
)
from remotefilesystem.cache import RemoteCache, remote_folder_name

NAME = "bugreport-7z-split"
LOG = "android/kernel.zip/dmesg.txt"

@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()

@pytest.fixture
def expected(mock_data):
    return remote_of(mock_data, NAME)["leaves"]

@pytest.fixture
def make_handle(rfs_factory, mock_data, clock):
    """Opens ``NAME`` on a fresh ``RemoteFileSystem`` and waits for the build, unless told not to."""
    def make(*, wait: bool = True, fetcher=None, name: str = NAME, version: int = 1, **options):
        rfs = rfs_factory(fetcher or FileFetcher(), decryptor=decryptor_for(mock_data),
                          settings=api_settings(cache=CacheSettings(clock=clock), sweep_interval=1e12,
                                                **options))
        handle = rfs.open(file_spec(mock_data, name, version=version))
        if wait:
            assert handle.wait(60).completed
        return rfs, handle
    return make

def test_read_gives_every_leaf_of_the_manifest(make_handle, expected):
    _, handle = make_handle()
    for path, leaf in expected.items():
        data = handle.read(path)
        assert len(data) == leaf["size"] and sha256(data) == leaf["sha256"], path

def test_a_read_before_the_leaf_is_done_waits_and_returns_it(make_handle, expected):
    fetcher = FileFetcher()
    fetcher.hold(0)
    _, handle = make_handle(wait=False, fetcher=fetcher)
    result: list = []
    thread = threading.Thread(target=lambda: result.append(handle.read(LOG, 60)))
    thread.start()
    thread.join(0.3)
    assert thread.is_alive() and not result
    fetcher.release(0)
    thread.join(60)
    assert sha256(result[0]) == expected[LOG]["sha256"]

def test_a_read_with_a_timeout_raises_leaf_timeout(make_handle):
    from remotefilesystem import LeafTimeout
    fetcher = FileFetcher()
    fetcher.hold(0)
    _, handle = make_handle(wait=False, fetcher=fetcher)
    with pytest.raises(LeafTimeout):
        handle.read(LOG, timeout=0.1)
    fetcher.release_all()

def test_a_stream_reads_in_one_byte_and_in_64_kib_pieces(make_handle, expected):
    _, handle = make_handle()
    whole = handle.read(LOG)
    with handle.stream(LOG) as stream:
        assert isinstance(stream, LeafStream)
        assert b"".join(iter(lambda: stream.read(64 * 1024), b"")) == whole
    with handle.stream("README.txt") as stream:
        assert b"".join(iter(lambda: stream.read(1), b"")) == handle.read("README.txt")
    with handle.stream(LOG) as stream:
        assert [stream.read(1) for _ in range(5)] == [bytes([b]) for b in whole[:5]]

def test_a_stream_seeks_forward_only(make_handle):
    _, handle = make_handle()
    whole = handle.read(LOG)
    with handle.stream(LOG) as stream:
        assert stream.seek(1000) == 1000
        assert stream.read(10) == whole[1000:1010]
        assert stream.seek(10, io.SEEK_CUR) == 1020
        assert stream.read(4) == whole[1020:1024]
        assert stream.seek(len(whole) - 3) == len(whole) - 3 and stream.read() == whole[-3:]
        with pytest.raises(io.UnsupportedOperation):
            stream.raw.seek(0)
        with pytest.raises(io.UnsupportedOperation):
            stream.seek(0, io.SEEK_END)

def test_a_stream_outlives_the_handle_and_holds_the_version(make_handle, clock):
    rfs, handle = make_handle()
    settle_sweep(rfs)
    whole = handle.read(LOG)
    stream = handle.stream(LOG)
    handle.close()
    clock.advance(days=4)
    assert rfs.sweep().versions_deleted == 0
    assert stream.read() == whole
    stream.close()
    assert rfs.sweep().versions_deleted == 1

def test_materialize_gives_the_file_and_reuses_it(make_handle, expected):
    _, handle = make_handle()
    with handle.materialize(LOG) as path:
        assert sha256(path.read_bytes()) == expected[LOG]["sha256"]
        stamp = path.stat().st_mtime_ns
        assert handle._remote.has_plain(handle.version, LOG)
        assert handle._remote.db.entry(handle.version, LOG).plain_access is not None   # type: ignore[union-attr]
    with handle.materialize(LOG) as again:
        assert again == path and again.stat().st_mtime_ns == stamp
    assert not list(path.parent.glob("*.part*"))

def test_eight_threads_materializing_one_path_make_one_file(make_handle, expected):
    rfs, handle = make_handle()
    other = rfs.open(handle.spec)
    paths: list = []
    gate = threading.Barrier(8)

    def work(i: int) -> None:
        gate.wait()
        with (handle if i % 2 else other).materialize(LOG) as path:
            paths.append((path, sha256(path.read_bytes())))

    threads = [threading.Thread(target=work, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert len(paths) == 8 and len({p for p, _ in paths}) == 1
    assert {digest for _, digest in paths} == {expected[LOG]["sha256"]}
    plain = paths[0][0].parent
    assert [f.name for f in plain.iterdir()] == [paths[0][0].name]

def test_a_materialized_copy_is_leased_and_a_version_is_deleted_only_after_the_leases_end(make_handle, clock):
    rfs, handle = make_handle()
    settle_sweep(rfs)
    with handle.materialize("README.txt"):
        clock.advance(days=4)
        assert rfs.sweep().versions_deleted == 0
    assert rfs.sweep().versions_deleted == 0                 # the handle itself still holds the version
    handle.close()
    report = rfs.sweep()
    assert report.versions_deleted == 1
    assert RemoteCache(handle._remote.folder).state(1) is None

def test_the_plain_copy_is_deleted_after_its_days_but_the_leaf_stays(make_handle, clock):
    rfs, handle = make_handle()
    settle_sweep(rfs)
    with handle.materialize("README.txt") as path:
        pass
    clock.advance(days=2)
    handle.read(LOG)                                          # the version is read, so it is kept
    clock.advance(days=2)
    handle.read(LOG)
    handle.close()
    assert rfs.sweep().plain_deleted == 1 and not path.exists()

def test_identity_names_the_remote_file_the_version_and_the_path(make_handle):
    _, handle = make_handle(version=7)
    assert handle.identity("a/b.txt") == f"{NAME}@7/a/b.txt"
    handle.close()
    assert handle.identity("x") == f"{NAME}@7/x"

def test_a_read_touches_the_last_access_of_the_leaf(make_handle, clock):
    _, handle = make_handle()
    before = handle._remote.db.entry(1, LOG).last_access      # type: ignore[union-attr]
    clock.advance(days=1)
    handle.read(LOG)
    assert handle._remote.db.entry(1, LOG).last_access == clock.now > before   # type: ignore[union-attr]
    clock.advance(days=1)
    with handle.materialize(LOG):
        pass
    assert handle._remote.db.entry(1, LOG).last_access == clock.now             # type: ignore[union-attr]

def test_a_truncated_leaf_is_damaged_and_a_flipped_byte_too(make_handle, tmp_path):
    _, handle = make_handle()
    leaf = handle._remote.leaf_path(1, LOG)
    good = leaf.read_bytes()
    leaf.write_bytes(good[:len(good) // 2])
    with pytest.raises(LeafDamaged):
        handle.read(LOG)
    with pytest.raises(LeafDamaged), handle.materialize(LOG):
        pass
    flipped = bytearray(good)
    flipped[len(good) // 2] ^= 0xFF
    leaf.write_bytes(bytes(flipped))                         # same size: only the content tells
    with pytest.raises(LeafDamaged):
        handle.read(LOG)
    with pytest.raises(LeafDamaged), handle.materialize(LOG):
        pass
    plain = handle._remote.plain_path(1, LOG, make_parents=False)
    assert not plain.exists() and not list(plain.parent.glob("*.part*"))
    assert not handle._remote.has_plain(1, LOG)
    leaf.unlink()
    with pytest.raises(LeafDamaged):
        handle.read(LOG)

def test_a_failed_entry_is_unavailable_and_a_path_not_in_the_archive_is_not_found(make_handle):
    _, handle = make_handle()
    with pytest.raises(EntryUnavailable) as caught:
        handle.read("android/tampered.log")
    assert caught.value.why and "android/tampered.log" in str(caught.value)
    with pytest.raises(EntryNotFound):
        handle.read("no/such/file.txt")
    with pytest.raises(EntryNotFound):
        handle.stream("../../etc/passwd")

def test_a_path_not_in_the_archive_is_not_found_once_the_build_ends(make_handle):
    fetcher = FileFetcher()
    fetcher.hold(0)
    _, handle = make_handle(wait=False, fetcher=fetcher)
    errors: list = []

    def work() -> None:
        try:
            handle.read("no/such/file.txt", 60)
        except EntryNotFound as error:
            errors.append(error)

    thread = threading.Thread(target=work)
    thread.start()
    thread.join(0.3)
    assert thread.is_alive()
    fetcher.release(0)
    thread.join(60)
    assert len(errors) == 1

def test_after_close_everything_but_identity_raises_closed(make_handle):
    _, handle = make_handle()
    handle.close()
    handle.close()                                           # twice is fine
    for call in (lambda: handle.read(LOG), lambda: handle.stream(LOG), lambda: handle.events(),
                 lambda: handle.wait(1), lambda: handle.materialize(LOG).__enter__()):
        with pytest.raises(Closed):
            call()

def test_closing_a_handle_does_not_stop_the_build_and_ends_its_event_iterators(make_handle):
    fetcher = FileFetcher()
    fetcher.hold(0)
    rfs, handle = make_handle(wait=False, fetcher=fetcher)
    events = handle.events()
    other = rfs.open(handle.spec)
    results: list = []
    thread = threading.Thread(target=lambda: results.append(list(events)))
    thread.start()
    thread.join(0.2)
    assert thread.is_alive()
    handle.close()
    thread.join(10)
    assert not thread.is_alive()
    fetcher.release(0)
    assert other.wait(60).completed                           # the build went on


# --- a plain copy that a consumer holds open (phase 06 section 3.3) -----------------------------

def _refuse(source, target):
    raise PermissionError(13, "the file is in use")


def _parts_of(folder):
    return [p.name for p in folder.iterdir() if ".part-" in p.name]


def test_a_refused_replace_uses_the_recorded_complete_copy_and_leaves_no_part(make_handle, monkeypatch):
    _, handle = make_handle()
    with handle.materialize(LOG) as target:
        first = target.read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr("remotefilesystem._handle.os.replace", _refuse)
        handle._make_plain(LOG, target)              # the copy is "open elsewhere": the replace is refused
    assert target.read_bytes() == first and _parts_of(target.parent) == []


def test_a_refused_replace_with_no_record_is_entry_unavailable_and_leaves_no_part(make_handle, monkeypatch):
    _, handle = make_handle()
    with handle.materialize(LOG) as target:
        first = target.read_bytes()
    handle._remote.db.clear_plain(handle.version, LOG)
    with monkeypatch.context() as patch:
        patch.setattr("remotefilesystem._handle.os.replace", _refuse)
        with pytest.raises(EntryUnavailable) as caught:
            handle._make_plain(LOG, target)
    assert "in use" in caught.value.why and str(target.parent) not in str(caught.value)
    assert target.read_bytes() == first and _parts_of(target.parent) == []


def test_a_refused_replace_with_a_copy_of_another_size_is_entry_unavailable(make_handle, monkeypatch):
    _, handle = make_handle()
    with handle.materialize(LOG) as target:
        target.write_bytes(b"cut")
    with monkeypatch.context() as patch:
        patch.setattr("remotefilesystem._handle.os.replace", _refuse)
        with pytest.raises(EntryUnavailable):
            handle._make_plain(LOG, target)
    assert _parts_of(target.parent) == []


@pytest.mark.skipif(sys.platform != "win32", reason="only Windows refuses to replace an open file")
def test_windows_a_plain_copy_that_is_really_open_is_used_or_unavailable(make_handle):
    _, handle = make_handle()
    with handle.materialize(LOG) as target:
        pass
    with open(target, "rb") as held:
        handle._make_plain(LOG, target)              # recorded and complete: used as it is
        assert held.read() == target.read_bytes() and _parts_of(target.parent) == []
        handle._remote.db.clear_plain(handle.version, LOG)
        with pytest.raises(EntryUnavailable):        # not recorded: not used
            handle._make_plain(LOG, target)
        assert _parts_of(target.parent) == []
    with handle.materialize(LOG) as again:           # closed: it works as before
        assert again == target
