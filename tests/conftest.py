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
    for field in fields(Settings):
        setattr(_session_server.settings, field.name, defaults[field.name])
