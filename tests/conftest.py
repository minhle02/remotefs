"""Shared fixtures: generated remote files, and a mock server that serves them."""

from __future__ import annotations

from dataclasses import asdict, fields
from pathlib import Path

import pytest

# scripts/mock-server is on the path through [tool.pytest.ini_options] in pyproject.toml.
from make_fixtures import generate
from mock_server import MockServer, Settings


@pytest.fixture(scope="session")
def mock_data(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, dict]:
    """(folder, manifest) of the generated remote files, made once per session."""
    root = tmp_path_factory.mktemp("mock-data")
    return root, generate(root, log_size=64 * 1024)


@pytest.fixture(scope="session")
def _session_server(mock_data):
    root, _ = mock_data
    with MockServer(root, seed=1, rate=0, total_rate=0) as server:
        yield server


@pytest.fixture
def mock_server(_session_server: MockServer):
    """The mock server, with no speed limit and no faults; changes are undone after the test."""
    defaults = asdict(Settings(rate=0, total_rate=0))
    _session_server.stats.reset()
    yield _session_server
    for hold in list(_session_server.app.state.holds):      # a test that did not release leaves none behind
        hold.release()
    _session_server.app.state.holds.clear()
    for field in fields(Settings):
        setattr(_session_server.settings, field.name, defaults[field.name])


@pytest.fixture
def no_leaked_threads():
    """After the test (and the fixtures that depend on this one), no thread it started is still alive."""
    import threading
    import time
    before = set(threading.enumerate())
    yield
    deadline = time.monotonic() + 3
    while True:
        extra = [t for t in threading.enumerate() if t not in before and t.is_alive()]
        if not extra or time.monotonic() > deadline:
            break
        time.sleep(0.02)
    assert not extra, f"threads left running: {[t.name for t in extra]}"


@pytest.fixture
def rfs_factory(tmp_path: Path, no_leaked_threads):
    """Makes ``RemoteFileSystem`` instances on ``tmp_path / 'cache'``; closes them after the test."""
    from remotefilesystem import RemoteFileSystem
    made: list[RemoteFileSystem] = []

    def make(fetcher, *, root: Path | None = None, **options) -> RemoteFileSystem:
        rfs = RemoteFileSystem(root or tmp_path / "cache", fetcher, **options)
        made.append(rfs)
        return rfs

    yield make
    for rfs in reversed(made):
        rfs.close()
