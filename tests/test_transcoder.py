"""Transcoder over the generated remote files (phase 03)."""

from __future__ import annotations

import hashlib
import io
import logging
import random
import threading
import zipfile
from pathlib import Path
from typing import Any

import pytest

from archive_fakes import StreamOnlyDecryptor, TestGcmDecryptor, file_key, remote_of
from make_fixtures import FILE_KEY, encrypt_file, tar_bytes, tar_in_order, zip_bytes
from remotefilesystem.archives import FileDecryptor, Plaintext, group_part_sets, open_plaintext
from remotefilesystem.errors import (
    ArchiveError,
    Cancelled,
    DecryptError,
    NotAnArchive,
    NotEnoughSpace,
)
from remotefilesystem.events import EntryAdded, EntryCompleted, EntryFailed, PartFailed
from remotefilesystem.spec import Part, RemoteFileSpec
from remotefilesystem.transcode import FolderStore, Transcoder, TranscodeSettings
from transcode_fakes import (
    EventLog,
    MemoryStore,
    Run,
    assert_leaves,
    decompress,
    plaintext_of,
    run_fixture,
    spec_of,
)

BUGREPORTS = ["bugreport-7z-split", "bugreport-zip-spanned", "bugreport-tar-gz", "bugreport-tar-xz",
              "bugreport-7z-encrypted", "bugreport-zip-aes", "bugreport-7z-split-enc"]


def run_of(mock_data, name: str, tmp_path: Path, **kwargs: Any) -> Run:
    """Run a remote file with the test hook for its encrypted entries and the password it needs."""
    entry = remote_of(mock_data, name)
    kwargs.setdefault("decryptor", TestGcmDecryptor(file_key(mock_data)))
    secret = entry.get("password") or entry.get("inner_password")
    kwargs.setdefault("password", lambda spec, path: secret)
    return run_fixture(mock_data, name, tmp_path, **kwargs)


def check_whole(run: Run, entry: dict, tmp_path: Path) -> None:
    """Every leaf of the manifest is stored and matches; the entries that must fail did; no litter."""
    assert run.error is None, repr(run.error)
    assert_leaves(run.leaves, entry["leaves"])
    assert set(run.log.failed) == set(entry["failed"])
    run.log.assert_ordered()
    assert set(entry["leaves"]) <= set(run.log.paths(EntryAdded))
    assert sorted(run.log.paths(EntryCompleted)) == sorted(entry["leaves"])
    assert run.store.written == {}                # no half leaf
    assert run.spools_left() == []                # no spool
    for event in run.log.events:
        assert str(tmp_path) not in repr(event)


@pytest.mark.parametrize("name", BUGREPORTS + ["bugreport-broken-tar-gz"])
def test_every_leaf_of_each_bugreport_is_stored_and_matches(tmp_path, mock_data, name):
    entry = remote_of(mock_data, name)
    run = run_of(mock_data, name, tmp_path)
    check_whole(run, entry, tmp_path)
    for path, expected in entry["leaves"].items():
        assert decompress(run.store.files[path]) == run.leaves[path]
        assert run.store.sizes[path] == expected["size"]
        assert hashlib.sha256(run.leaves[path]).hexdigest() == expected["sha256"]


def test_a_remote_file_with_a_password_asks_for_it_by_archive(tmp_path, mock_data):
    run = run_of(mock_data, "bugreport-7z-encrypted", tmp_path)
    assert run.passwords == [("bugreport-7z-encrypted", "")]      # the remote file is ""
    run = run_of(mock_data, "bugreport-zip-aes", tmp_path / "b")
    assert set(run.passwords) == {("bugreport-zip-aes", "")}


def test_a_wrong_password_for_the_remote_file_raises(tmp_path, mock_data):
    run = run_of(mock_data, "bugreport-7z-encrypted", tmp_path, password=lambda s, p: "nope")
    assert type(run.error).__name__ == "WrongPassword"
    assert run.store.files == {} and run.spools_left() == [] and run.store.written == {}


@pytest.mark.parametrize("workers", [1, 2])
def test_jobs_that_submit_jobs_do_not_deadlock_a_small_pool(tmp_path, mock_data, workers):
    entry = remote_of(mock_data, "bugreport-tar-gz")
    run = run_of(mock_data, "bugreport-tar-gz", tmp_path, settings=TranscodeSettings(workers=workers))
    check_whole(run, entry, tmp_path)


def test_events_come_in_order_and_name_no_local_path(tmp_path, mock_data):
    run = run_of(mock_data, "bugreport-zip-spanned", tmp_path)
    run.log.assert_ordered()
    added = run.log.paths(EntryAdded)
    assert sorted(added) == sorted(set(added)) and set(added) >= set(run.leaves)
    for event in run.log.events:
        assert str(tmp_path) not in repr(event) and "spool" not in repr(event)


# --- nesting ------------------------------------------------------------------------------

def test_nested_deep_opens_eight_levels_and_stores_the_ninth_as_a_leaf(tmp_path, mock_data, caplog):
    entry = remote_of(mock_data, "nested-deep")
    with caplog.at_level(logging.WARNING, logger="remotefilesystem.transcode"):
        run = run_fixture(mock_data, "nested-deep", tmp_path)
    check_whole(run, entry, tmp_path)
    notes = [p for p in run.leaves if p.rsplit("/", 1)[-1].startswith("note")]
    assert len(notes) == 8
    [ninth] = [p for p in run.leaves if p.endswith("a9.7z")]
    assert ninth.count("/") == 8 and run.leaves[ninth].startswith(bytes.fromhex("377abcaf271c"))
    assert "past the depth limit" in caplog.text


def test_a_smaller_depth_limit_stores_the_archive_at_the_limit_as_a_leaf(tmp_path, mock_data):
    run = run_fixture(mock_data, "nested-deep", tmp_path, settings=TranscodeSettings(max_depth=2))
    assert run.error is None
    assert sorted(run.leaves) == ["a1.zip/a2.tar.gz/a3.7z", "a1.zip/a2.tar.gz/note2.txt", "a1.zip/note1.txt"]


def test_nested_sets_join_inner_part_sets_found_by_name(tmp_path, mock_data, caplog):
    entry = remote_of(mock_data, "nested-sets")
    with caplog.at_level(logging.WARNING, logger="remotefilesystem.transcode"):
        run = run_fixture(mock_data, "nested-sets", tmp_path)
    check_whole(run, entry, tmp_path)
    assert {"logs/a.7z/a.log", "logs/b.zip/b.log", "logs/solo.zip/solo.log"} <= set(run.leaves)
    assert run.log.failed == {"logs/c.7z": "part 2 of logs/c.7z is missing",
                              "logs/d.zip": "the last part of logs/d.zip is missing"}
    assert {"rot/trace.001", "rot/trace.002"} <= set(run.leaves)
    assert "not an archive" in caplog.text


def test_fake_archives_are_stored_as_leaves_with_a_warning(tmp_path, mock_data, caplog):
    entry = remote_of(mock_data, "fake-archives")
    with caplog.at_level(logging.WARNING, logger="remotefilesystem.transcode"):
        run = run_fixture(mock_data, "fake-archives", tmp_path)
    check_whole(run, entry, tmp_path)
    assert sorted(run.leaves) == ["cut.7z", "notreally.zip"]       # empty.tar.gz: no leaf
    assert run.log.failed == {}
    assert "notreally.zip: not an archive after all" in caplog.text
    assert "cut.7z: cannot be opened as an archive" in caplog.text
    assert str(tmp_path) not in caplog.text


def test_unsafe_names_fail_alone_and_nothing_is_written_outside_the_store(tmp_path, mock_data):
    entry = remote_of(mock_data, "unsafe-names")
    store = FolderStore(tmp_path / "store")
    log = EventLog()
    spec = spec_of(mock_data, "unsafe-names")
    plaintext = plaintext_of(mock_data, "unsafe-names", spec, None, tmp_path / "pt")
    Transcoder(spec, store, tmp_path / "spool", on_event=log).run(plaintext)
    plaintext.close()
    # On a disk that ignores case (macOS), "log.txt" is "complete" as soon as "Log.txt" is stored,
    # and is skipped quietly; elsewhere it fails. Either way it is not stored.
    assert set(log.failed) - {"log.txt"} == set(entry["failed"]) - {"log.txt"}
    assert log.failed["../evil"].startswith("unsafe entry name")
    on_disk = sorted(p.relative_to(tmp_path / "store").as_posix() for p in (tmp_path / "store").rglob("*")
                     if p.is_file())
    assert on_disk == sorted(f"{path}.zst" for path in entry["leaves"])      # no log.txt.zst beside Log.txt.zst
    assert not list(tmp_path.rglob("evil*")) and not list(tmp_path.rglob("abs*"))
    assert not list((tmp_path / "store").rglob("*.part"))
    assert not list((tmp_path / "spool").iterdir())
    for path, expected in entry["leaves"].items():
        data = decompress((tmp_path / "store" / f"{path}.zst").read_bytes())
        assert hashlib.sha256(data).hexdigest() == expected["sha256"]
    log.assert_ordered()


def test_a_leaf_complete_from_an_earlier_run_still_claims_its_name_against_another_case(tmp_path):
    # A resume: "Log.txt" was committed before, so it is skipped, and "log.txt" must be refused
    # (it would overwrite "Log.txt.zst" on a disk that ignores case). The store is a fake, so this
    # does not depend on the host file system.
    tar = tar_in_order([("Log.txt", b"first"), ("log.txt", b"second")], "gz")
    store = MemoryStore(complete={"Log.txt"})
    run = run_bytes(tmp_path, [("a.tar.gz", tar)], store=store)
    assert run.error is None
    assert "log.txt" not in store.opened and store.opened == []
    assert run.log.failed == {"log.txt": "a file of this name is already stored"}
    assert EntryFailed("log.txt", "a file of this name is already stored") in run.log.events


# --- passwords inside ---------------------------------------------------------------------

def test_an_inner_archive_with_its_password_is_read(tmp_path, mock_data):
    entry = remote_of(mock_data, "inner-password")
    run = run_of(mock_data, "inner-password", tmp_path)
    check_whole(run, entry, tmp_path)
    assert run.passwords == [("inner-password", "secret.7z")]      # bound to the inner archive's path


@pytest.mark.parametrize("password", [lambda s, p: "wrong", lambda s, p: None])
def test_a_wrong_or_missing_password_fails_the_inner_archive_alone(tmp_path, mock_data, password):
    entry = remote_of(mock_data, "inner-password")
    run = run_of(mock_data, "inner-password", tmp_path, password=password)
    assert run.error is None
    assert list(run.log.failed) == ["secret.7z"]
    assert sorted(run.leaves) == ["plain.txt"]
    assert_leaves(run.leaves, entry["leaves"], {"plain.txt"})
    assert run.spools_left() == []


# --- the filter ---------------------------------------------------------------------------

def test_a_filter_stores_only_what_matches_and_does_not_read_the_rest(tmp_path, mock_data):
    entry = remote_of(mock_data, "bugreport-7z-split")
    spools: dict[str, int] = {}

    def grab(name: str):
        def hear(event, transcoder) -> None:
            if transcoder._ctx is not None:
                spools[name] = transcoder._ctx._spool_count
        return hear

    full = run_of(mock_data, "bugreport-7z-split", tmp_path / "a", on_event=grab("full"))
    some = run_of(mock_data, "bugreport-7z-split", tmp_path / "b", include=("android/**",),
                  on_event=grab("android"))
    only = {p for p in entry["leaves"] if p.startswith("android/")}
    assert some.error is None and only and only != set(entry["leaves"])
    assert_leaves(some.leaves, entry["leaves"], only)
    assert all(not p.startswith(("qnx/", "README")) for p in some.store.opened)
    assert all(not p.startswith(("qnx/", "README")) for p in some.log.paths(EntryAdded))
    assert spools["full"] - spools["android"] == 1       # qnx/qnx01.tar.xz was never spooled
    assert len(full.leaves) == len(entry["leaves"])


def test_an_exclude_leaves_out_a_folder_and_an_include_can_name_one_inner_file(tmp_path, mock_data):
    entry = remote_of(mock_data, "bugreport-tar-gz")
    run = run_of(mock_data, "bugreport-tar-gz", tmp_path / "a", exclude=("qnx/**", "android/logcat00*/**"))
    left = {p for p in entry["leaves"] if not p.startswith("qnx/") and "/logcat00" not in p}
    assert_leaves(run.leaves, entry["leaves"], left)
    run = run_of(mock_data, "bugreport-tar-gz", tmp_path / "b",
                 include=("android/logcat002.tar.gz/anr/traces.zip/traces.txt",))
    assert_leaves(run.leaves, entry["leaves"], {"android/logcat002.tar.gz/anr/traces.zip/traces.txt"})


# --- the outer file is not an archive, or is damaged ------------------------------------------

def run_bytes(tmp_path: Path, parts: list[tuple[str, bytes]], *, include=("**",), exclude=(),
              decryptor: FileDecryptor | None = None, store: MemoryStore | None = None) -> Run:
    spec = RemoteFileSpec(id="x", version=1,
                          parts=tuple(Part(f"ref{i}", len(d), n) for i, (n, d) in enumerate(parts)),
                          size_in_bytes=sum(len(d) for _, d in parts), include=include, exclude=exclude)
    joined = b"".join(d for _, d in parts)
    store = store or MemoryStore()
    log = EventLog()
    spool_dir = tmp_path / "spool"
    plaintext = open_plaintext(lambda: io.BytesIO(joined), spec, decryptor, tmp_path / "plain")
    run = Run(store, log, spool_dir=spool_dir)
    try:
        Transcoder(spec, store, spool_dir, decryptor=decryptor, on_event=log).run(plaintext)
    except BaseException as error:
        run.error = error
    finally:
        plaintext.close()
    return run


def test_a_remote_file_that_is_not_an_archive_is_one_leaf_named_by_its_part(tmp_path, mock_data):
    entry = remote_of(mock_data, "plain-log")
    run = run_fixture(mock_data, "plain-log", tmp_path)
    check_whole(run, entry, tmp_path)
    assert list(run.leaves) == ["app.log"]


def test_a_filter_that_does_not_store_the_one_leaf_stores_nothing(tmp_path, mock_data):
    run = run_fixture(mock_data, "plain-log", tmp_path, exclude=("*.log",))
    assert run.error is None and run.store.calls == [] and run.log.events == []


def test_a_part_that_is_not_an_archive_and_has_many_parts_is_not_an_archive(tmp_path):
    run = run_bytes(tmp_path, [("x.001", b"text one\n" * 10), ("x.002", b"text two\n" * 10)])
    assert isinstance(run.error, NotAnArchive) and run.store.calls == []


def test_an_encrypted_plain_file_is_one_leaf_under_its_plain_name(tmp_path):
    text = b"a log line\n" * 50
    run = run_bytes(tmp_path, [("app.log.enc", encrypt_file(text, "app.log"))],
                    decryptor=TestGcmDecryptor(FILE_KEY))
    assert run.error is None and run.leaves == {"app.log": text}


def test_a_damaged_outer_archive_raises_and_leaves_nothing_behind(tmp_path):
    good = zip_bytes({"a.txt": b"a" * 5000})
    for data in (good[:len(good) // 2], b"PK\x03\x04" + b"\0" * 100):
        run = run_bytes(tmp_path / str(len(data)), [("x.zip", data)])
        assert isinstance(run.error, NotAnArchive), run.error
        assert run.store.calls == [] and run.spools_left() == []


def test_an_outer_archive_that_ends_with_an_error_keeps_the_leaves_it_committed(tmp_path):
    noise = random.Random(7).randbytes(300_000)
    data = tar_bytes({"a.txt": b"first leaf\n" * 100, "b.bin": noise}, "gz")
    run = run_bytes(tmp_path, [("x.tar.gz", data[:len(data) - 100_000])])
    assert isinstance(run.error, ArchiveError)
    assert run.leaves == {"a.txt": b"first leaf\n" * 100}
    assert "b.bin" not in run.store.files and "b.bin" not in run.store.written
    assert run.store.written == {} and run.spools_left() == []
    run.log.assert_ordered()


@pytest.mark.parametrize("name", ["bugreport-tar-gz", "bugreport-7z-split", "bugreport-zip-spanned"])
def test_a_full_disk_ends_the_run(tmp_path, mock_data, name):
    import errno
    store = MemoryStore()
    store.open_error = OSError(errno.ENOSPC, "No space left on device", "/disk/x")
    run = run_of(mock_data, name, tmp_path, store=store)
    assert isinstance(run.error, NotEnoughSpace) and "/disk" not in str(run.error)
    assert run.spools_left() == []


def test_a_disk_error_on_one_leaf_fails_that_entry_only(tmp_path, mock_data):
    import errno
    store = MemoryStore()
    store.open_error_for["android/logcat001.tar.gz/events.txt"] = OSError(errno.EACCES, "no", "/disk/y")
    run = run_of(mock_data, "bugreport-tar-gz", tmp_path, store=store)
    entry = remote_of(mock_data, "bugreport-tar-gz")
    assert run.error is None
    assert "android/logcat001.tar.gz/events.txt" in run.log.failed
    assert "/disk" not in run.log.failed["android/logcat001.tar.gz/events.txt"]
    assert set(run.leaves) == set(entry["leaves"]) - {"android/logcat001.tar.gz/events.txt"}


# --- cancel and resume ------------------------------------------------------------------------

@pytest.mark.parametrize("name", ["bugreport-tar-gz", "bugreport-7z-split", "bugreport-zip-spanned"])
def test_cancel_in_the_middle_leaves_no_part_file_and_no_spool(tmp_path, mock_data, name):
    seen: list[str] = []

    def stop_at_the_third(event, transcoder: Transcoder) -> None:
        if isinstance(event, EntryAdded):
            seen.append(event.path)
            if len(seen) == 3:
                transcoder.cancel()

    run = run_of(mock_data, name, tmp_path, on_event=stop_at_the_third)
    assert isinstance(run.error, Cancelled)
    assert run.store.written == {} and run.spools_left() == []
    assert len(run.store.files) < len(remote_of(mock_data, name)["leaves"])
    assert all(p in run.log.paths(EntryCompleted) for p in run.store.files)


def test_cancel_before_the_run_raises_cancelled_at_once(tmp_path, mock_data):
    spec = spec_of(mock_data, "bugreport-tar-gz")
    plaintext = plaintext_of(mock_data, "bugreport-tar-gz", spec, None, tmp_path / "pt")
    transcoder = Transcoder(spec, MemoryStore(), tmp_path / "spool")
    transcoder.cancel()
    with pytest.raises(Cancelled):
        transcoder.run(plaintext)
    plaintext.close()


def test_a_second_run_over_a_store_with_some_leaves_writes_only_the_others(tmp_path, mock_data):
    entry = remote_of(mock_data, "bugreport-7z-split")
    store = FolderStore(tmp_path / "store")

    def go(sub: str) -> EventLog:
        log = EventLog()
        spec = spec_of(mock_data, "bugreport-7z-split")
        plaintext = plaintext_of(mock_data, "bugreport-7z-split", spec, None, tmp_path / sub)
        Transcoder(spec, store, tmp_path / "spool", decryptor=TestGcmDecryptor(file_key(mock_data)),
                   on_event=log).run(plaintext)
        plaintext.close()
        return log

    first = go("p1")
    assert len(first.paths(EntryCompleted)) == len(entry["leaves"])
    root = tmp_path / "store"
    removed = ["README.txt", "android/radio.7z/radio.log", "android/logcat002.tar.gz/anr/traces.zip/traces.txt"]
    for path in removed:
        (root / f"{path}.zst").unlink()
    kept = {p: (root / f"{p}.zst").stat().st_mtime_ns for p in entry["leaves"] if p not in removed}
    second = go("p2")
    # The tampered file was not stored the first time, and is tried (and fails) again.
    assert sorted(second.paths(EntryAdded)) == sorted([*removed, "android/tampered.log"])
    assert list(second.failed) == ["android/tampered.log"]
    assert sorted(second.paths(EntryCompleted)) == sorted(removed)
    assert kept == {p: (root / f"{p}.zst").stat().st_mtime_ns for p in kept}
    for path, expected in entry["leaves"].items():
        data = decompress((root / f"{path}.zst").read_bytes())
        assert hashlib.sha256(data).hexdigest() == expected["sha256"]


def test_a_resume_that_has_everything_stores_nothing_and_still_succeeds(tmp_path, mock_data):
    entry = remote_of(mock_data, "bugreport-tar-gz")
    store = MemoryStore(complete=set(entry["leaves"]))
    run = run_of(mock_data, "bugreport-tar-gz", tmp_path, store=store)
    assert run.error is None and run.spools_left() == []
    assert store.opened == ["android/tampered.log"]       # the one that never completes


# --- encryption ---------------------------------------------------------------------------------

def test_the_tampered_entry_fails_alone_and_is_never_completed(tmp_path, mock_data):
    run = run_of(mock_data, "bugreport-tar-gz", tmp_path)
    assert "android/tampered.log" in run.log.failed
    assert "android/tampered.log" not in run.log.paths(EntryCompleted)
    assert "android/tampered.log" not in run.store.files and run.store.written == {}
    # a leaf below an encrypted entry is read only after it was found authentic
    assert "android/logcat003.tar.gz/logcat.txt" in run.leaves
    assert "android/modem.zip/modem.log" in run.leaves     # android/modem.z0N.enc read as android/modem.zip


class GatedDecryptor(TestGcmDecryptor):
    """Holds the check of the remote file's parts until ``release``: the entries' own decryptions go on."""
    __test__ = False

    def __init__(self, key: bytes) -> None:
        super().__init__(key)
        self.release = threading.Event()

    def decryption(self, spec, path):
        if path.startswith("bugreport."):
            assert self.release.wait(30)
        return super().decryption(spec, path)


def test_with_random_access_leaves_are_held_until_verify_passes_and_then_all_complete(tmp_path, mock_data):
    entry = remote_of(mock_data, "bugreport-7z-split-enc")
    decryptor = GatedDecryptor(file_key(mock_data))
    store = MemoryStore()
    result: list[Run] = []

    def go() -> None:
        result.append(run_fixture(mock_data, "bugreport-7z-split-enc", tmp_path, store=store,
                                  decryptor=decryptor))

    worker = threading.Thread(target=go)
    worker.start()
    expected = len(entry["leaves"])
    for _ in range(3000):
        if len(store.written) >= expected:
            break
        threading.Event().wait(0.01)
    try:
        assert len(store.written) == expected                 # every leaf is whole, and held
        assert [c for c, _ in store.calls if c == "commit"] == []
        assert store.files == {}
    finally:
        decryptor.release.set()
        worker.join(30)
    [run] = result
    assert run.error is None
    assert_leaves(run.leaves, entry["leaves"])
    assert sorted(run.log.paths(EntryCompleted)) == sorted(entry["leaves"])
    assert all(store.committed(p) == 1 for p in entry["leaves"])
    assert run.store.written == {}
    run.log.assert_ordered()


def test_a_stream_only_hook_reads_from_the_decrypted_spool(tmp_path, mock_data):
    entry = remote_of(mock_data, "bugreport-7z-split-enc")
    decryptor = StreamOnlyDecryptor(file_key(mock_data))
    run = run_fixture(mock_data, "bugreport-7z-split-enc", tmp_path, decryptor=decryptor)
    check_whole(run, entry, tmp_path)
    assert {"bugreport.7z.001.enc", "bugreport.7z.002.enc", "bugreport.7z.003.enc"} <= set(decryptor.decryptions)
    assert (tmp_path / "plaintext").exists()           # the plaintext spool of the readers
    assert run.log.parts_failed == []


# --- holes (R-TX-8c) --------------------------------------------------------------------------------

DECRYPTORS = [TestGcmDecryptor, StreamOnlyDecryptor]


def part_name(mock_data, name: str, index: int) -> str:
    return spec_of(mock_data, name).parts[index].name  # type: ignore[return-value]


def members_in_part(mock_data, tmp_path: Path, index: int) -> set[str]:
    """The zip members of ``bugreport-zip-split-enc`` with a byte in part ``index``."""
    entry = remote_of(mock_data, "bugreport-zip-split-enc")
    spec = spec_of(mock_data, "bugreport-zip-split-enc")
    plaintext = plaintext_of(mock_data, "bugreport-zip-split-enc", spec,
                             TestGcmDecryptor(file_key(mock_data)), tmp_path / "ref")
    data = plaintext.file.read()
    plaintext.close()
    sizes = [p["size"] for p in entry["plaintext_parts"]]
    low, high = sum(sizes[:index]), sum(sizes[:index + 1])
    infos = sorted(zipfile.ZipFile(io.BytesIO(data)).infolist(), key=lambda i: i.header_offset)
    ends = [i.header_offset for i in infos[1:]] + [data.rfind(b"PK\x01\x02")]
    return {info.filename for info, end in zip(infos, ends) if info.header_offset < high and end > low}


def logical_names(mock_data, members: set[str]) -> set[str]:
    """The names a transcoder gives to members: plain names, and one for a whole part set."""
    decryptor = TestGcmDecryptor(file_key(mock_data))
    names = list(remote_of(mock_data, "bugreport-zip-split-enc")["members"])
    of_part = {part: part_set.name for part_set in group_part_sets(names, decryptor.plain_name).sets
               for part in part_set.parts}
    return {of_part.get(m) or decryptor.plain_name(m) or m for m in members}


@pytest.mark.parametrize("decryptor_class", DECRYPTORS)
def test_a_part_that_is_not_authentic_fails_only_what_needs_it(tmp_path, mock_data, decryptor_class):
    name = "bugreport-zip-split-enc-part2-tampered"
    entry = remote_of(mock_data, name)
    manifest = remote_of(mock_data, "bugreport-zip-split-enc")["leaves"]
    affected = members_in_part(mock_data, tmp_path, 1)
    assert affected and len(affected) < len(manifest)
    gone = logical_names(mock_data, affected)
    expected = {p for p in manifest if not any(p == g or p.startswith(g + "/") for g in gone)}
    run = run_fixture(mock_data, name, tmp_path / "run", decryptor=decryptor_class(file_key(mock_data)))
    assert run.error is None, repr(run.error)
    assert run.log.parts_failed == [part_name(mock_data, name, 1)]
    assert_leaves(run.leaves, manifest, expected)
    decryptor = TestGcmDecryptor(file_key(mock_data))
    for member in affected:
        assert (decryptor.plain_name(member) or member) in run.log.failed, member
    for path in manifest:
        assert (path in run.leaves) or any(path == g or path.startswith(g + "/") for g in gone)
    # one Added and one end for each path, over both passes; nothing completes before the verdict
    run.log.assert_ordered()
    first_completed = min(run.log.index(e) for e in run.log.of(EntryCompleted))
    assert run.log.index(run.log.of(PartFailed)[0]) < first_completed
    assert all(run.store.committed(p) == 1 for p in run.leaves)
    assert run.store.written == {} and run.spools_left() == []
    assert entry["tampered_part"] == 1


@pytest.mark.parametrize("decryptor_class", DECRYPTORS)
def test_a_hole_in_the_central_directory_fails_the_run_and_stores_nothing(tmp_path, mock_data, decryptor_class):
    name = "bugreport-zip-split-enc-part3-tampered"
    run = run_fixture(mock_data, name, tmp_path, decryptor=decryptor_class(file_key(mock_data)))
    assert isinstance(run.error, DecryptError)
    assert part_name(mock_data, name, 2) in run.error.why
    assert run.log.parts_failed == [part_name(mock_data, name, 2)]
    assert run.store.files == {} and run.store.written == {}
    assert run.log.of(EntryCompleted) == [] and run.spools_left() == []
    run.log.assert_ordered()


@pytest.mark.parametrize("decryptor_class", DECRYPTORS)
def test_a_hole_in_the_middle_of_a_7z_keeps_what_comes_before_it(tmp_path, mock_data, decryptor_class):
    name = "bugreport-7z-split-enc-part2-tampered"
    manifest = remote_of(mock_data, "bugreport-7z-split-enc")["leaves"]
    run = run_fixture(mock_data, name, tmp_path, decryptor=decryptor_class(file_key(mock_data)))
    assert run.error is None, repr(run.error)             # completed with failures
    assert run.log.parts_failed == [part_name(mock_data, name, 1)]
    assert 0 < len(run.leaves) < len(manifest)
    assert_leaves(run.leaves, manifest, set(run.leaves))
    assert sorted(run.log.paths(EntryCompleted)) == sorted(run.leaves)
    run.log.assert_ordered()
    assert run.store.written == {} and run.spools_left() == []


def test_a_random_access_run_that_finds_holes_without_a_way_to_reopen_raises(tmp_path, mock_data):
    run = run_fixture(mock_data, "bugreport-zip-split-enc-part2-tampered", tmp_path,
                      decryptor=TestGcmDecryptor(file_key(mock_data)), with_reopen=False)
    assert isinstance(run.error, DecryptError)
    assert run.store.files == {} and run.store.written == {}


def test_the_plaintext_is_closed_by_whoever_opened_it(tmp_path, mock_data):
    spec = spec_of(mock_data, "bugreport-zip-split-enc-part2-tampered")
    decryptor = TestGcmDecryptor(file_key(mock_data))
    opened: list[Plaintext] = []

    def reopen(holes: list[int]) -> Plaintext:
        opened.append(plaintext_of(mock_data, "bugreport-zip-split-enc-part2-tampered", spec, decryptor,
                                   tmp_path / "pt2", tuple(holes)))
        return opened[-1]

    first = plaintext_of(mock_data, "bugreport-zip-split-enc-part2-tampered", spec, decryptor, tmp_path / "pt")
    Transcoder(spec, MemoryStore(), tmp_path / "spool", decryptor=decryptor).run(first, reopen)
    assert opened[0].file.closed and not first.file.closed       # run closes the one it asked for
    first.close()
