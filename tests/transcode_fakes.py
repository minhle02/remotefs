"""Fakes for the transcoder tests: a store in memory, an event log, and a way to run a fixture."""

from __future__ import annotations

import hashlib
import io
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import zstandard

from archive_fakes import remote_of, remote_parts
from remotefilesystem.archives import FileDecryptor, Plaintext, open_plaintext
from remotefilesystem.events import (
    EntryAdded,
    EntryCompleted,
    EntryFailed,
    PartFailed,
    TranscodeEvent,
)
from remotefilesystem.spec import Part, RemoteFileSpec
from remotefilesystem.transcode import Transcoder, TranscodeSettings
from remotefilesystem.transcode._context import Context, InnerArchive


class _MemoryLeaf(io.BytesIO):
    """The file ``MemoryStore.open_leaf`` gives: its bytes are kept when it is closed."""

    def __init__(self, store: MemoryStore, path: str) -> None:
        super().__init__()
        self._store = store
        self._path = path

    def close(self) -> None:
        if not self.closed:
            self._store.written[self._path] = self.getvalue()
        super().close()


class MemoryStore:
    """A ``LeafStore`` in memory that records what is done to it.

    - ``calls``: ``(call, path)`` in order: open, commit, discard.
    - ``written``: the bytes of each leaf as written (not yet committed).
    - ``files``: the committed ``.zst`` of each leaf.
    - ``complete``: paths that ``is_complete`` says are done (a resume).
    - ``open_error``: an ``OSError`` that ``open_leaf`` raises, for every path or for one.
    """

    def __init__(self, complete: set[str] | None = None) -> None:
        self.calls: list[tuple[str, str]] = []
        self.written: dict[str, bytes] = {}
        self.files: dict[str, bytes] = {}
        self.sizes: dict[str, int] = {}
        self.complete = set(complete or ())
        self.open_error: OSError | None = None
        self.open_error_for: dict[str, OSError] = {}
        self.opened: list[str] = []
        self._lock = threading.Lock()

    def is_complete(self, path: str) -> bool:
        return path in self.complete or path in self.files

    def open_leaf(self, path: str) -> _MemoryLeaf:
        with self._lock:
            self.calls.append(("open", path))
            self.opened.append(path)
        error = self.open_error_for.get(path, self.open_error)
        if error is not None:
            raise error
        return _MemoryLeaf(self, path)

    def commit(self, path: str, size: int) -> None:
        with self._lock:
            self.calls.append(("commit", path))
            self.files[path] = self.written.pop(path)
            self.sizes[path] = size

    def discard(self, path: str) -> None:
        with self._lock:
            self.calls.append(("discard", path))
            self.written.pop(path, None)
            self.files.pop(path, None)

    def committed(self, path: str) -> int:
        return sum(1 for call, p in self.calls if call == "commit" and p == path)

    @property
    def leaves(self) -> dict[str, bytes]:
        """The plaintext of every committed leaf."""
        return {path: decompress(data) for path, data in self.files.items()}


def decompress(data: bytes) -> bytes:
    return zstandard.ZstdDecompressor().stream_reader(io.BytesIO(data)).read()


class EventLog:
    """Keeps every event, from any thread."""

    def __init__(self) -> None:
        self.events: list[TranscodeEvent] = []
        self._lock = threading.Lock()

    def __call__(self, event: TranscodeEvent) -> None:
        with self._lock:
            self.events.append(event)

    def paths(self, kind: type) -> list[str]:
        return [e.path for e in self.events if isinstance(e, kind) and not isinstance(e, PartFailed)]

    def of(self, kind: type) -> list[Any]:
        return [e for e in self.events if isinstance(e, kind)]

    def index(self, event: TranscodeEvent) -> int:
        return self.events.index(event)

    @property
    def failed(self) -> dict[str, str]:
        return {e.path: e.why for e in self.events if isinstance(e, EntryFailed)}

    @property
    def parts_failed(self) -> list[str]:
        return [e.name for e in self.events if isinstance(e, PartFailed)]

    def assert_ordered(self) -> None:
        """Each path: one EntryAdded at most, before its one end; no end twice."""
        added: dict[str, int] = {}
        ended: dict[str, int] = {}
        for i, event in enumerate(self.events):
            if isinstance(event, EntryAdded):
                assert event.path not in added, f"{event.path} added twice"
                added[event.path] = i
            elif isinstance(event, (EntryCompleted, EntryFailed)):
                assert event.path not in ended, f"{event.path} ended twice"
                ended[event.path] = i
                if event.path in added:
                    assert added[event.path] < i
        for path in added:
            assert path in ended, f"{path} never ended"


def make_context(tmp_path: Path, store: MemoryStore | None = None, *,
                 decryptor: FileDecryptor | None = None,
                 settings: TranscodeSettings | None = None,
                 include: tuple[str, ...] = ("**",), exclude: tuple[str, ...] = (),
                 started: list[InnerArchive] | None = None) -> tuple[Context, MemoryStore, EventLog]:
    """A context for sink and level tests: jobs that start are collected in ``started``, not run."""
    store = store if store is not None else MemoryStore()
    log = EventLog()
    spec = RemoteFileSpec(id="t", version=1, parts=(Part("ref", 1, "t.bin"),), size_in_bytes=1,
                          include=include, exclude=exclude)
    collected = started if started is not None else []
    spool_dir = tmp_path / "spool"
    spool_dir.mkdir(exist_ok=True)
    ctx = Context(spec, store, spool_dir, decryptor, None, settings or TranscodeSettings(), log,
                  collected.append)
    ctx.begin_pass()
    return ctx, store, log


def spec_of(mock_data: tuple[Any, dict], name: str, **changes: Any) -> RemoteFileSpec:
    """A spec over the files of one generated remote file, parts named as on disk."""
    entry = remote_of(mock_data, name)
    parts = tuple(Part(f"ref{i}", p["size"], p["url"].rsplit("/", 1)[-1])
                  for i, p in enumerate(entry["parts"]))
    return RemoteFileSpec(id=name, version=1, parts=parts, size_in_bytes=entry["size"], **changes)


def plaintext_of(mock_data: tuple[Any, dict], name: str, spec: RemoteFileSpec,
                 decryptor: FileDecryptor | None, spool: Path,
                 unreadable: tuple[int, ...] = ()) -> Plaintext:
    joined = b"".join(remote_parts(mock_data, name))
    return open_plaintext(lambda: io.BytesIO(joined), spec, decryptor, spool, unreadable)


@dataclass
class Run:
    """What one run of the transcoder over a fixture left behind."""

    store: MemoryStore
    log: EventLog
    error: BaseException | None = None
    transcoder: Transcoder | None = None
    spool_dir: Path | None = None
    passwords: list[tuple[str, str]] = field(default_factory=list)

    @property
    def leaves(self) -> dict[str, bytes]:
        return self.store.leaves

    def spools_left(self) -> list[str]:
        return sorted(p.name for p in self.spool_dir.iterdir()) if self.spool_dir else []


def run_fixture(mock_data: tuple[Any, dict], name: str, tmp_path: Path, *,
                store: MemoryStore | None = None, decryptor: FileDecryptor | None = None,
                password: Callable[[RemoteFileSpec, str], str | None] | None = None,
                settings: TranscodeSettings = TranscodeSettings(), include: tuple[str, ...] = ("**",),
                exclude: tuple[str, ...] = (), raises: bool = False,
                with_reopen: bool = True,
                on_event: Callable[[TranscodeEvent, Transcoder], None] | None = None) -> Run:
    """Transcode one generated remote file; the error it raised, if any, is in ``Run.error``."""
    store = store if store is not None else MemoryStore()
    log = EventLog()
    tmp_path.mkdir(parents=True, exist_ok=True)
    spec = spec_of(mock_data, name, include=include, exclude=exclude)
    passwords: list[tuple[str, str]] = []

    def ask(s: RemoteFileSpec, path: str) -> str | None:
        passwords.append((s.id, path))
        return password(s, path) if password is not None else None

    spool_dir = tmp_path / "spool"
    holder: list[Transcoder] = []

    def hear(event: TranscodeEvent) -> None:
        log(event)
        if on_event is not None:
            on_event(event, holder[0])

    transcoder = Transcoder(spec, store, spool_dir, decryptor=decryptor, password=ask,
                            settings=settings, on_event=hear)
    holder.append(transcoder)
    plaintext_spool = tmp_path / "plaintext"
    plaintext = plaintext_of(mock_data, name, spec, decryptor, plaintext_spool)
    reopen = None
    if with_reopen:
        def reopen(holes: list[int]) -> Plaintext:
            return plaintext_of(mock_data, name, spec, decryptor, plaintext_spool, tuple(holes))
    result = Run(store, log, transcoder=transcoder, spool_dir=spool_dir, passwords=passwords)
    try:
        transcoder.run(plaintext, reopen)
    except BaseException as error:
        if raises:
            raise
        result.error = error
    finally:
        plaintext.close()
    return result


def expected_leaves(mock_data: tuple[Any, dict], name: str) -> dict[str, dict]:
    return remote_of(mock_data, name)["leaves"]


def assert_leaves(leaves: dict[str, bytes], expected: dict[str, dict], only: set[str] | None = None) -> None:
    """``leaves`` hold exactly the manifest's leaves (or those in ``only``), byte for byte."""
    names = set(expected) if only is None else only
    assert set(leaves) == names, (sorted(set(leaves) ^ names))
    for path in names:
        assert hashlib.sha256(leaves[path]).hexdigest() == expected[path]["sha256"], path

