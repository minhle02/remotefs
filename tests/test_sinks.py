"""The sinks of the transcoder: leaf, sniff, spool, null."""

from __future__ import annotations

import errno
from pathlib import Path

import pytest

from archive_fakes import MemorySink, RecordingVisitor
from remotefilesystem.cache._names import long_path
from remotefilesystem.archives import HEAD_SIZE, Entry
from remotefilesystem.errors import ArchiveError, Cancelled, NotEnoughSpace
from remotefilesystem.events import EntryAdded, EntryCompleted
from remotefilesystem.transcode import TranscodeSettings
from remotefilesystem.transcode._sinks import NullSink, SniffSink, SpoolSink, ZstdLeafSink
from transcode_fakes import decompress, make_context

DATA = bytes(range(256)) * 40


# --- ZstdLeafSink -------------------------------------------------------------------------

@pytest.mark.parametrize("step", [1, 7, 1024 * 1024])
def test_a_leaf_written_in_any_step_decompresses_to_its_input(tmp_path: Path, step: int):
    ctx, store, log = make_context(tmp_path)
    data = DATA if step < 1000 else DATA * 120      # 1 MiB writes need more than one block
    sink = ZstdLeafSink(ctx, "dir/a.log", len(data))
    for i in range(0, len(data), step):
        sink.write(data[i:i + step])
    sink.close()
    assert decompress(store.files["dir/a.log"]) == data
    assert store.sizes["dir/a.log"] == len(data)
    assert log.events == [EntryAdded("dir/a.log", len(data)), EntryCompleted("dir/a.log")]


def test_entry_added_comes_before_the_first_byte_and_the_size_may_be_unknown(tmp_path: Path):
    ctx, store, log = make_context(tmp_path)
    sink = ZstdLeafSink(ctx, "a", None)
    assert log.events == [EntryAdded("a", None)] and store.calls == [("open", "a")]
    sink.write(b"x")
    sink.close()
    assert store.calls == [("open", "a"), ("commit", "a")]


def test_a_leaf_is_compressed_at_the_level_of_the_settings(tmp_path: Path):
    data = b"abc" * 1000 + bytes(range(256)) * 50
    sizes = []
    for level in (1, 19):
        ctx, store, _ = make_context(tmp_path, settings=TranscodeSettings(level=level))
        sink = ZstdLeafSink(ctx, "a", None)
        sink.write(data)
        sink.close()
        sizes.append(len(store.files["a"]))
        assert decompress(store.files["a"]) == data
    assert sizes[1] <= sizes[0]


def test_abort_discards_the_leaf_and_never_completes_it(tmp_path: Path):
    ctx, store, log = make_context(tmp_path)
    sink = ZstdLeafSink(ctx, "a", 10)
    sink.write(b"some")
    sink.abort()
    sink.abort()
    sink.close()                # a sink ends once: the rest is ignored
    assert store.calls == [("open", "a"), ("discard", "a")]
    assert store.files == {} and store.written == {}
    assert log.events == [EntryAdded("a", 10)]
    assert ctx.gate.committed == 0


def test_close_twice_commits_once(tmp_path: Path):
    ctx, store, _ = make_context(tmp_path)
    sink = ZstdLeafSink(ctx, "a", 1)
    sink.write(b"x")
    sink.close()
    sink.close()
    sink.abort()
    assert store.committed("a") == 1 and ("discard", "a") not in store.calls


def test_a_full_disk_ends_the_run_and_any_other_disk_error_fails_the_entry(tmp_path: Path):
    ctx, store, _ = make_context(tmp_path)
    store.open_error = OSError(errno.ENOSPC, "No space left on device", "/disk/secret/a.zst.part")
    with pytest.raises(NotEnoughSpace) as full:
        ZstdLeafSink(ctx, "a", 1)
    assert isinstance(ctx.jobs.first_error, NotEnoughSpace) and "/disk" not in str(full.value)

    ctx, store, _ = make_context(tmp_path)
    store.open_error = OSError(errno.EACCES, "Permission denied", "/disk/secret/a.zst.part")
    with pytest.raises(ArchiveError) as denied:
        ZstdLeafSink(ctx, "dir/a", 1)
    assert "dir/a" in denied.value.why
    assert "/disk" not in denied.value.why and "secret" not in denied.value.why
    assert ctx.jobs.first_error is None


def test_cancel_makes_write_raise_cancelled(tmp_path: Path):
    ctx, store, _ = make_context(tmp_path)
    sink = ZstdLeafSink(ctx, "a", 1)
    ctx.jobs.cancel()
    with pytest.raises(Cancelled):
        sink.write(b"x")
    sink.abort()
    assert store.files == {}


# --- SpoolSink ----------------------------------------------------------------------------

def test_a_spool_gets_the_bytes_and_on_close_gets_the_size(tmp_path: Path):
    ctx, _, _ = make_context(tmp_path)
    got: list[tuple[Path, int]] = []
    sink = SpoolSink(ctx, lambda spool, size: got.append((spool, size)), "x.zip")
    sink.write(b"abc")
    sink.write(b"defg")
    sink.close()
    sink.close()
    sink.abort()
    [(spool, size)] = got
    assert size == 7 and spool.read_bytes() == b"abcdefg"
    assert spool.parent == long_path(tmp_path / "spool") and spool.name.startswith("spool-")
    assert "x.zip" not in spool.name         # never named after an entry


def test_abort_deletes_the_spool_and_on_close_is_not_called(tmp_path: Path):
    ctx, _, _ = make_context(tmp_path)
    got: list[object] = []
    sink = SpoolSink(ctx, lambda *a: got.append(a), "x.zip")
    sink.write(b"abc")
    sink.abort()
    sink.abort()
    sink.close()
    assert got == [] and list((tmp_path / "spool").iterdir()) == []


def test_two_spools_have_two_names(tmp_path: Path):
    ctx, _, _ = make_context(tmp_path)
    names = set()
    for _ in range(3):
        sink = SpoolSink(ctx, lambda spool, size: names.add(spool.name), "x")
        sink.close()
    assert len(names) == 3


def test_a_spool_that_cannot_be_opened_fails_the_entry_with_no_disk_path(tmp_path: Path):
    ctx, _, _ = make_context(tmp_path)
    ctx.spool_dir = tmp_path / "missing" / "folder"
    with pytest.raises(ArchiveError) as caught:
        SpoolSink(ctx, lambda *a: None, "inner/x.zip")
    assert "inner/x.zip" in caught.value.why and str(tmp_path) not in caught.value.why


def test_cancel_makes_every_sink_raise_cancelled_in_write(tmp_path: Path):
    ctx, _, _ = make_context(tmp_path)
    spool = SpoolSink(ctx, lambda *a: None, "x")
    null = NullSink(ctx)
    sniff = SniffSink(ctx, RecordingChooser(), "x", None)
    ctx.jobs.cancel()
    for sink in (spool, null, sniff):
        with pytest.raises(Cancelled):
            sink.write(b"x")
    spool.abort()
    assert list((tmp_path / "spool").iterdir()) == []


# --- SniffSink ----------------------------------------------------------------------------

class RecordingChooser:
    """Decides nothing: it hands the sniffed entry to a recording sink, and notes the head."""

    def __init__(self) -> None:
        self.visitor = RecordingVisitor()
        self.heads: list[bytes] = []
        self.choices: list[tuple[str, int | None]] = []

    def sink_for(self, path: str, size: int | None, head: bytes) -> MemorySink:
        self.heads.append(head)
        self.choices.append((path, size))
        return self.visitor.open(Entry(path, size))


def test_a_small_entry_is_decided_at_close_with_all_its_bytes(tmp_path: Path):
    ctx, _, _ = make_context(tmp_path)
    chooser = RecordingChooser()
    sink = SniffSink(ctx, chooser, "a/b", 5)
    sink.write(b"ab")
    sink.write(b"cde")
    assert chooser.heads == []             # not yet: it may still grow
    sink.close()
    assert chooser.heads == [b"abcde"] and chooser.choices == [("a/b", 5)]
    assert chooser.visitor.closed == [("a/b", b"abcde")]


def test_an_empty_entry_is_decided_at_close_too(tmp_path: Path):
    ctx, _, _ = make_context(tmp_path)
    chooser = RecordingChooser()
    sink = SniffSink(ctx, chooser, "e", 0)
    sink.close()
    assert chooser.heads == [b""] and chooser.visitor.closed == [("e", b"")]


@pytest.mark.parametrize("step", [1000, HEAD_SIZE - 1, HEAD_SIZE, HEAD_SIZE + 1, 500_000])
def test_a_head_split_across_many_writes_is_the_same_as_one_write(tmp_path: Path, step: int):
    data = bytes((i * 31) % 251 for i in range(HEAD_SIZE * 2 + 123))
    ctx, _, _ = make_context(tmp_path)
    chooser = RecordingChooser()
    sink = SniffSink(ctx, chooser, "big", None)
    for i in range(0, len(data), step):
        sink.write(data[i:i + step])
    sink.close()
    [head] = chooser.heads
    assert len(head) >= HEAD_SIZE and head == data[:len(head)]
    assert chooser.visitor.closed == [("big", data)]    # the head, then the rest, in order


def test_a_sniff_sink_ends_once(tmp_path: Path):
    ctx, _, _ = make_context(tmp_path)
    chooser = RecordingChooser()
    sink = SniffSink(ctx, chooser, "x", None)
    sink.write(b"abc")
    sink.close()
    sink.close()
    sink.abort()
    chooser.visitor.assert_balanced()
    assert chooser.visitor.aborted == [] and len(chooser.visitor.closed) == 1

    chooser = RecordingChooser()
    sink = SniffSink(ctx, chooser, "x", None)
    sink.write(b"x" * (HEAD_SIZE + 1))     # decided: the inner sink exists
    sink.abort()
    sink.abort()
    sink.close()
    assert chooser.visitor.aborted == ["x"] and chooser.visitor.closed == []
    chooser.visitor.assert_balanced()


def test_aborting_before_the_decision_chooses_nothing(tmp_path: Path):
    ctx, _, _ = make_context(tmp_path)
    chooser = RecordingChooser()
    sink = SniffSink(ctx, chooser, "x", None)
    sink.write(b"abc")
    sink.abort()
    assert chooser.heads == [] and chooser.visitor.events == []


def test_the_chooser_failing_at_close_is_the_sinks_failure(tmp_path: Path):
    ctx, _, _ = make_context(tmp_path)

    class Failing:
        def sink_for(self, path: str, size: int | None, head: bytes) -> MemorySink:
            raise ArchiveError("cannot store x")

    sink = SniffSink(ctx, Failing(), "x", None)
    sink.write(b"abc")
    with pytest.raises(ArchiveError):
        sink.close()
    sink.abort()                       # the reader sends this after the error: nothing to end


def test_null_sink_keeps_nothing(tmp_path: Path):
    ctx, store, log = make_context(tmp_path)
    sink = NullSink(ctx)
    sink.write(b"abc")
    sink.close()
    sink.abort()
    assert store.calls == [] and log.events == [] and list((tmp_path / "spool").iterdir()) == []
