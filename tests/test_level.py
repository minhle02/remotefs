"""Level: the visitor of one archive, and the part sets found inside it (R-TX-2a, R-TX-2b)."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from archive_fakes import TestGcmDecryptor
from make_fixtures import FILE_KEY, encrypt_file, sevenzip_bytes, spanned_zip, split_raw, zip_bytes
from remotefilesystem.archives import Entry, Format
from remotefilesystem.errors import Cancelled, DecryptError
from remotefilesystem.events import EntryAdded, EntryCompleted, EntryFailed
from remotefilesystem.transcode import TranscodeSettings
from remotefilesystem.transcode._context import Context, InnerArchive
from remotefilesystem.transcode._level import Level
from transcode_fakes import EventLog, MemoryStore, make_context

TEXT = b"plain text, not an archive\n" * 20


def make_level(tmp_path: Path, index: list[Entry] | None = [], depth: int = 0, path: str = "",
               **context: object) -> tuple[Level, Context, MemoryStore, EventLog, list[InnerArchive]]:
    started: list[InnerArchive] = []
    ctx, store, log = make_context(tmp_path, started=started, **context)  # type: ignore[arg-type]
    return Level(ctx, path, depth, index), ctx, store, log, started


def feed(level: Level, name: str, data: bytes) -> None:
    """What a reader does with one entry that arrives whole."""
    entry = Entry(name, len(data))
    assert level.wants(entry), name
    sink = level.open(entry)
    sink.write(data)
    sink.close()


def spools_left(tmp_path: Path) -> list[str]:
    return sorted(p.name for p in (tmp_path / "spool").iterdir())


# --- part names ---------------------------------------------------------------------------

@pytest.mark.parametrize("path, index, expected", [
    ("x.001", None, True),
    ("logs/x.7z.002", None, True),
    ("x.0001", None, True),
    ("x.z01", None, True),
    ("x.Z12", None, True),
    ("x.7z", None, False),
    ("x.tar.gz", None, False),
    ("x.12", None, False),
    ("x.txt", None, False),
    ("x.zip", None, True),                                  # no index (tar): its .z01 may come later
    ("x.zip", [], False),                                   # an index without x.z01
    ("x.zip", [Entry("x.z01", 1), Entry("x.zip", 1)], True),
    ("logs/x.zip", [Entry("logs/x.z01", 1)], True),
    ("logs/x.zip", [Entry("other/x.z01", 1)], False),       # another folder
    ("x.zip", [Entry("X.Z01", 1)], True),                   # case does not matter
    ("x.zip", [Entry("y.z01", 1)], False),
])
def test_part_names(tmp_path: Path, path: str, index: list[Entry] | None, expected: bool):
    level, *_ = make_level(tmp_path, index)
    assert level.is_part_name(path) is expected


def test_part_names_follow_the_plain_names_of_the_index(tmp_path: Path):
    decryptor = TestGcmDecryptor(FILE_KEY)
    index = [Entry("a/x.z01.enc", 1, True), Entry("a/x.zip.enc", 1, True)]
    level, *_ = make_level(tmp_path, index, decryptor=decryptor)
    assert level.is_part_name("a/x.zip") and level.is_part_name("a/x.z01")
    level, *_ = make_level(tmp_path, [Entry("a/x.zip.enc", 1, True)], decryptor=decryptor)
    assert not level.is_part_name("a/x.zip")


# --- wants --------------------------------------------------------------------------------

def test_a_complete_leaf_is_not_wanted_again(tmp_path: Path):
    level, _, store, log, _ = make_level(tmp_path, store=MemoryStore(complete={"a/done.txt"}))
    assert not level.wants(Entry("a/done.txt", 1))
    assert level.wants(Entry("a/todo.txt", 1))
    assert log.events == []


def test_the_filter_decides_what_is_wanted_without_reading(tmp_path: Path):
    level, *_ = make_level(tmp_path, include=("android/**",))
    assert level.wants(Entry("android/a.txt", 1))
    assert level.wants(Entry("android/a.tar.gz", 1))        # something below could match
    assert not level.wants(Entry("qnx/qnx01.tar.gz", 1))
    assert not level.wants(Entry("README.txt", 1))
    assert level.wants(Entry("qnx/x.001", 1))               # a part name: grouped first, judged after
    assert level.wants(Entry("qnx/x.z01", 1))


def test_the_path_of_an_inner_entry_is_below_the_path_of_its_archive(tmp_path: Path):
    level, _, store, log, _ = make_level(tmp_path, path="a/b.zip", depth=1, include=("a/b.zip/*.txt",))
    assert level.wants(Entry("c.txt", 1)) and not level.wants(Entry("c.log", 1))
    feed(level, "c.txt", b"x")
    assert log.events == [EntryAdded("a/b.zip/c.txt", 1), EntryCompleted("a/b.zip/c.txt")]


@pytest.mark.parametrize("name", ["../evil", "/abs", "C:/x", "a/../../b"])
def test_an_unsafe_name_is_not_wanted_and_fails_alone(tmp_path: Path, name: str):
    level, _, store, log, _ = make_level(tmp_path)
    assert not level.wants(Entry(name, 1))
    [failed] = log.of(EntryFailed)
    assert failed.path == name and failed.why.startswith("unsafe entry name")
    assert store.calls == []


def test_a_long_unsafe_name_is_cut_in_the_event(tmp_path: Path):
    level, _, _, log, _ = make_level(tmp_path)
    level.wants(Entry("../" + "y" * 1000, 1))
    [failed] = log.of(EntryFailed)
    assert len(failed.path) <= 200 and "y" * 201 not in failed.why


def test_wants_raises_cancelled_after_a_cancel(tmp_path: Path):
    level, ctx, *_ = make_level(tmp_path)
    ctx.jobs.cancel()
    with pytest.raises(Cancelled):
        level.wants(Entry("a", 1))


# --- where an entry goes ------------------------------------------------------------------

def test_a_text_entry_is_stored_as_a_leaf(tmp_path: Path):
    level, _, store, log, started = make_level(tmp_path)
    feed(level, "d/a.txt", TEXT)
    assert store.leaves == {"d/a.txt": TEXT} and started == []
    assert log.events == [EntryAdded("d/a.txt", len(TEXT)), EntryCompleted("d/a.txt")]


def test_an_archive_entry_is_spooled_and_becomes_a_job_one_level_down(tmp_path: Path):
    level, _, store, log, started = make_level(tmp_path, path="x.zip", depth=2)
    data = zip_bytes({"a.txt": TEXT})
    feed(level, "inner/y.zip", data)
    [job] = started
    assert (job.path, job.depth, job.format, job.is_set) == ("x.zip/inner/y.zip", 3, Format.ZIP, False)
    [spool] = job.spools
    assert spool.file.read_bytes() == data and spool.size == len(data)
    assert store.calls == [] and log.events == []           # the archive itself is not a leaf


def test_an_archive_nothing_below_can_match_is_read_past(tmp_path: Path):
    level, *_ = make_level(tmp_path, include=("android/**",))
    assert not level.wants(Entry("qnx/a.zip", 1))           # not even read
    # The archive's own name matches, but nothing below it could: it is not a leaf.
    level, _, store, log, started = make_level(tmp_path, include=("*.zip",))
    feed(level, "a.zip", zip_bytes({"a.txt": TEXT}))
    assert started == [] and store.calls == [] and log.events == [] and spools_left(tmp_path) == []


def test_an_archive_past_the_depth_limit_is_a_leaf_with_a_warning(tmp_path: Path, caplog):
    level, _, store, log, started = make_level(
        tmp_path, depth=2, settings=TranscodeSettings(max_depth=2))
    data = zip_bytes({"a.txt": TEXT})
    with caplog.at_level(logging.WARNING, logger="remotefilesystem.transcode"):
        feed(level, "deep.zip", data)
    assert started == [] and store.leaves == {"deep.zip": data}
    assert "depth limit" in caplog.text
    level, _, store, log, started = make_level(
        tmp_path, depth=1, settings=TranscodeSettings(max_depth=2))
    feed(level, "ok.zip", data)
    assert len(started) == 1 and started[0].depth == 2


def test_an_entry_named_like_an_archive_with_other_bytes_is_a_leaf_with_a_warning(tmp_path: Path, caplog):
    level, _, store, _, started = make_level(tmp_path, index=[])
    with caplog.at_level(logging.WARNING, logger="remotefilesystem.transcode"):
        feed(level, "notes.zip", TEXT)
    assert store.leaves == {"notes.zip": TEXT} and started == []
    assert "not an archive after all" in caplog.text


def test_a_second_file_of_the_same_name_is_skipped_and_one_of_another_case_fails(tmp_path: Path, caplog):
    level, _, store, log, _ = make_level(tmp_path)
    feed(level, "dup.txt", b"first")
    assert not level.wants(Entry("dup.txt", 6))     # stored already: skipped, as a resume skips it
    with caplog.at_level(logging.WARNING, logger="remotefilesystem.transcode"):
        feed(level, "Log.txt", b"upper")
        feed(level, "log.txt", b"lower")            # the same file on macOS and Windows
    assert store.leaves == {"dup.txt": b"first", "Log.txt": b"upper"}
    assert log.failed == {"log.txt": "a file of this name is already stored"}
    assert "already stored" in caplog.text
    log.assert_ordered()


def test_a_second_entry_of_one_name_while_the_first_is_held_leaves_one_leaf(tmp_path: Path):
    level, ctx, store, log, _ = make_level(tmp_path)
    ctx.gate.hold()                 # the first is whole but not yet committed: not "complete"
    feed(level, "dup.txt", b"first")
    feed(level, "dup.txt", b"second")
    assert log.of(EntryAdded) == [EntryAdded("dup.txt", 5)]
    ctx.gate.open()
    assert store.committed("dup.txt") == 1 and store.leaves == {"dup.txt": b"first"}
    # The failure of the second is not sent: the path has its one end already.
    assert log.failed == {}


# --- encrypted entries --------------------------------------------------------------------

def test_an_encrypted_entry_is_decrypted_and_stored_under_its_plain_name(tmp_path: Path):
    decryptor = TestGcmDecryptor(FILE_KEY)
    level, _, store, log, _ = make_level(tmp_path, decryptor=decryptor)
    feed(level, "d/a.log.enc", encrypt_file(TEXT, "a"))
    assert store.leaves == {"d/a.log": TEXT}
    assert log.events == [EntryAdded("d/a.log", None), EntryCompleted("d/a.log")]   # size unknown
    assert decryptor.decryptions == ["d/a.log.enc"]


def test_an_encrypted_entry_that_is_not_authentic_fails_alone_and_the_reader_goes_on(tmp_path: Path):
    decryptor = TestGcmDecryptor(FILE_KEY)
    level, _, store, log, _ = make_level(tmp_path, decryptor=decryptor)
    bad = bytearray(encrypt_file(TEXT, "a"))
    bad[20] ^= 1
    entry = Entry("a.log.enc", len(bad), True)
    sink = level.open(entry)
    sink.write(bytes(bad))
    sink.close()                    # no exception: a reader like py7zr would stop at one
    sink.close()
    sink.abort()
    assert log.failed == {"a.log": "a.log: not authentic (ValueError)"}
    assert store.files == {} and store.written == {}
    assert EntryCompleted("a.log") not in log.events
    log.assert_ordered()
    feed(level, "b.txt", TEXT)       # the next entry is stored
    assert store.leaves == {"b.txt": TEXT}


def test_an_encrypted_archive_is_read_only_after_it_is_authentic(tmp_path: Path):
    decryptor = TestGcmDecryptor(FILE_KEY)
    level, _, _, log, started = make_level(tmp_path, decryptor=decryptor)
    data = encrypt_file(zip_bytes({"a.txt": TEXT}), "x")
    bad = bytearray(data)
    bad[30] ^= 1
    sink = level.open(Entry("x.zip.enc", len(bad), True))
    sink.write(bytes(bad))
    sink.close()
    assert started == [] and log.failed.keys() == {"x.zip"} and spools_left(tmp_path) == []
    feed(level, "y.zip.enc", encrypt_file(zip_bytes({"a.txt": TEXT}), "y"))
    [job] = started
    assert job.path == "y.zip" and job.format is Format.ZIP


def test_a_hook_that_cannot_start_a_decryption_fails_the_entry(tmp_path: Path):
    class Broken(TestGcmDecryptor):
        def decryption(self, spec, path):
            raise ValueError("secret key material")

    level, _, store, log, _ = make_level(tmp_path, decryptor=Broken(FILE_KEY))
    sink = level.open(Entry("a.log.enc", 5, True))
    sink.write(b"12345")
    sink.close()
    assert list(log.failed) == ["a.log"] and "secret key material" not in log.failed["a.log"]
    assert store.calls == []


def test_an_entry_the_decryptor_does_not_rename_is_not_decrypted(tmp_path: Path):
    level, _, store, _, _ = make_level(tmp_path, decryptor=TestGcmDecryptor(FILE_KEY))
    feed(level, "plain.txt", TEXT)
    assert store.leaves == {"plain.txt": TEXT}


# --- part sets ----------------------------------------------------------------------------

def parts_of(data: bytes, name: str, n: int = 3) -> dict[str, bytes]:
    return dict(split_raw(data, n, name))


def test_parts_in_any_order_make_one_set_in_archive_order(tmp_path: Path):
    level, _, store, log, started = make_level(tmp_path, index=[])
    data = sevenzip_bytes({"a.log": TEXT * 50})
    parts = parts_of(data, "logs/a.7z")
    for name in ("logs/a.7z.003", "logs/a.7z.001", "logs/a.7z.002"):
        feed(level, name, parts[name])
    assert started == []                      # held until the archive ends
    level.finish()
    [job] = started
    assert (job.path, job.depth, job.format, job.is_set) == ("logs/a.7z", 1, Format.SEVEN_ZIP, True)
    assert [s.path for s in job.spools] == ["logs/a.7z.001", "logs/a.7z.002", "logs/a.7z.003"]
    assert b"".join(s.file.read_bytes() for s in job.spools) == data
    assert job.part_sizes is None and store.calls == [] and log.events == []


def test_a_spanned_set_gets_its_part_sizes(tmp_path: Path):
    level, _, _, _, started = make_level(tmp_path, index=None)
    parts = spanned_zip(zip_bytes({"b.log": TEXT * 50}), 3, "logs/b")
    for name, data in reversed(parts):
        feed(level, name, data)
    level.finish()
    [job] = started
    assert (job.path, job.format) == ("logs/b.zip", Format.SPANNED_ZIP)
    assert job.part_sizes == [len(d) for _, d in parts]
    assert [s.path for s in job.spools] == [n for n, _ in parts]


def test_sets_are_grouped_by_folder(tmp_path: Path):
    level, _, _, log, started = make_level(tmp_path)
    one = parts_of(sevenzip_bytes({"a.log": TEXT * 50}), "a/x.7z")
    two = parts_of(sevenzip_bytes({"b.log": TEXT * 70}), "b/x.7z")
    for name in list(one) + list(two):
        feed(level, name, (one | two)[name])
    level.finish()
    assert sorted(job.path for job in started) == ["a/x.7z", "b/x.7z"]
    for job in started:
        assert len(job.spools) == 3 and all(s.path.startswith(job.path) for s in job.spools)
    assert log.events == []


def test_a_missing_part_fails_the_set_alone_and_its_spools_go(tmp_path: Path):
    level, _, store, log, started = make_level(tmp_path)
    parts = parts_of(sevenzip_bytes({"c.log": TEXT * 50}), "logs/c.7z")
    feed(level, "logs/c.7z.001", parts["logs/c.7z.001"])
    feed(level, "logs/c.7z.003", parts["logs/c.7z.003"])
    feed(level, "logs/other.txt", TEXT)
    level.finish()
    assert log.failed == {"logs/c.7z": "part 2 of logs/c.7z is missing"}
    assert started == [] and spools_left(tmp_path) == []
    assert "logs/other.txt" in store.leaves


def test_several_missing_parts_are_all_named(tmp_path: Path):
    level, _, _, log, _ = make_level(tmp_path)
    parts = parts_of(sevenzip_bytes({"c.log": TEXT * 200}), "c.7z", 5)
    feed(level, "c.7z.001", parts["c.7z.001"])
    feed(level, "c.7z.004", parts["c.7z.004"])
    level.finish()
    assert log.failed == {"c.7z": "parts 2, 3 of c.7z are missing"}


def test_z_parts_without_their_zip_fail_as_the_missing_last_part(tmp_path: Path):
    level, _, _, log, started = make_level(tmp_path)
    parts = spanned_zip(zip_bytes({"d.log": TEXT * 50}), 3, "logs/d")
    feed(level, parts[0][0], parts[0][1])
    level.finish()
    assert log.failed == {"logs/d.zip": "the last part of logs/d.zip is missing"}
    assert started == [] and spools_left(tmp_path) == []


def test_a_zip_alone_is_read_as_any_other_archive(tmp_path: Path):
    level, _, _, log, started = make_level(tmp_path, index=None)
    data = zip_bytes({"solo.log": TEXT})
    feed(level, "logs/solo.zip", data)
    assert started == []                    # held: its .z01 may still come
    level.finish()
    [job] = started
    assert (job.path, job.format, job.is_set) == ("logs/solo.zip", Format.ZIP, False)
    assert job.part_sizes is None and log.events == []


def test_a_zip_alone_that_is_text_is_a_leaf(tmp_path: Path):
    level, _, store, _, started = make_level(tmp_path, index=None)
    feed(level, "notes.zip", TEXT)
    level.finish()
    assert started == [] and store.leaves == {"notes.zip": TEXT} and spools_left(tmp_path) == []


def test_a_set_of_one_part_is_a_set(tmp_path: Path):
    level, _, _, _, started = make_level(tmp_path)
    data = sevenzip_bytes({"a.log": TEXT})
    feed(level, "x.7z.001", data)
    level.finish()
    [job] = started
    assert (job.path, job.is_set, len(job.spools)) == ("x.7z", True, 1)


def test_a_number_that_does_not_start_at_one_is_a_single_entry(tmp_path: Path):
    level, _, store, log, started = make_level(tmp_path)
    feed(level, "trace.002", TEXT)
    level.finish()
    assert store.leaves == {"trace.002": TEXT} and started == [] and log.failed == {}


def test_parts_that_are_not_an_archive_are_each_a_leaf_with_a_warning(tmp_path: Path, caplog):
    level, _, store, log, started = make_level(tmp_path)
    feed(level, "rot/trace.001", TEXT)
    feed(level, "rot/trace.002", TEXT[:100])
    with caplog.at_level(logging.WARNING, logger="remotefilesystem.transcode"):
        level.finish()
    assert store.leaves == {"rot/trace.001": TEXT, "rot/trace.002": TEXT[:100]}
    assert started == [] and spools_left(tmp_path) == []
    assert "not an archive" in caplog.text
    log.assert_ordered()


def test_parts_of_a_set_the_filter_does_not_store_are_dropped(tmp_path: Path):
    level, _, store, _, started = make_level(tmp_path, include=("keep/**",))
    feed(level, "rot/trace.001", TEXT)
    level.finish()
    assert store.calls == [] and started == [] and spools_left(tmp_path) == []


def test_a_set_nothing_below_can_match_is_dropped(tmp_path: Path):
    level, _, store, _, started = make_level(tmp_path, include=("keep/**",))
    parts = parts_of(sevenzip_bytes({"a.log": TEXT * 50}), "rot/a.7z")
    for name, data in parts.items():
        feed(level, name, data)
    level.finish()
    assert started == [] and store.calls == [] and spools_left(tmp_path) == []


def test_encrypted_parts_are_grouped_by_their_plain_names(tmp_path: Path):
    decryptor = TestGcmDecryptor(FILE_KEY)
    index = [Entry(f"android/modem.{ext}.enc", 1, True) for ext in ("z01", "z02", "zip")]
    level, _, _, _, started = make_level(tmp_path, index, decryptor=decryptor)
    parts = spanned_zip(zip_bytes({"m.log": TEXT * 50}), 3, "android/modem")
    for name, data in parts:
        feed(level, name + ".enc", encrypt_file(data, name))
    level.finish()
    [job] = started
    assert (job.path, job.format) == ("android/modem.zip", Format.SPANNED_ZIP)
    assert b"".join(s.file.read_bytes() for s in job.spools) == b"".join(d for _, d in parts)


def test_the_same_part_name_twice_keeps_the_last_and_deletes_the_first(tmp_path: Path):
    level, _, _, _, started = make_level(tmp_path)
    data = sevenzip_bytes({"a.log": TEXT})
    feed(level, "x.7z.001", b"older, not an archive")
    feed(level, "x.7z.001", data)
    assert len(spools_left(tmp_path)) == 1
    level.finish()
    [job] = started
    assert job.spools[0].file.read_bytes() == data


def test_after_a_cancel_finish_deletes_what_was_held(tmp_path: Path):
    level, ctx, _, _, started = make_level(tmp_path)
    feed(level, "x.7z.001", sevenzip_bytes({"a.log": TEXT}))
    ctx.jobs.cancel()
    level.finish()
    assert started == [] and spools_left(tmp_path) == []


def test_a_failed_entry_gives_its_reason_under_its_path_in_the_archive(tmp_path: Path):
    level, _, _, log, _ = make_level(tmp_path, path="x.zip", depth=1)
    level.failed(Entry("d/a.txt", 1), DecryptError("d/a.txt: not authentic"))
    assert log.failed == {"x.zip/d/a.txt": "d/a.txt: not authentic"}


def test_z_parts_whose_first_part_is_missing_fail_as_part_one(tmp_path: Path):
    level, _, _, log, started = make_level(tmp_path, index=None)
    parts = spanned_zip(zip_bytes({"d.log": TEXT * 50}), 3, "logs/d")
    feed(level, parts[1][0], parts[1][1])      # d.z02
    feed(level, parts[2][0], parts[2][1])      # d.zip
    level.finish()
    assert log.failed == {"logs/d.zip": "part 1 of logs/d.zip is missing"}
    assert started == [] and spools_left(tmp_path) == []


def test_a_decryption_that_fails_in_update_fails_the_entry_and_the_rest_of_its_bytes_are_ignored(tmp_path: Path):
    from remotefilesystem import Decryption

    class Failing(Decryption):
        def update(self, data: bytes) -> bytes:
            raise ValueError("secret key material")

        def finish(self) -> bytes:
            return b""

    class Hook(TestGcmDecryptor):
        def decryption(self, spec, path):
            return Failing()

    level, _, store, log, _ = make_level(tmp_path, decryptor=Hook(FILE_KEY))
    sink = level.open(Entry("a.log.enc", 30, True))
    sink.write(b"x" * 10)
    sink.write(b"y" * 10)          # no exception, and nothing more is decrypted
    sink.close()
    assert list(log.failed) == ["a.log"] and "secret key material" not in log.failed["a.log"]
    assert store.calls == []        # nothing was sniffed, so no leaf was opened
