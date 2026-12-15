"""``scripts/bench/measure.py`` runs on a fixture and prints M1 to M5 (phase 06 section 3.6)."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

MEASURE = Path(__file__).resolve().parents[1] / "scripts" / "bench" / "measure.py"
SLOW = 3 if sys.platform == "win32" else 1


def load_measure() -> Any:
    spec = importlib.util.spec_from_file_location("measure", MEASURE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, "-I", str(MEASURE), *args], capture_output=True, text=True,
                          timeout=180 * SLOW, check=False)


def test_a_fixture_run_ends_and_prints_the_five_measures():
    done = run("--fixture", "bugreport-zip-spanned", "--rate", "0", "--total-rate", "0", "--log-size", "64KiB")
    assert done.returncode == 0, done.stderr
    for row in ("| M1 |", "| M2 |", "| M3 |", "| M4 |", "| M5 |"):
        assert row in done.stdout, done.stdout
    assert "fixture bugreport-zip-spanned" in done.stdout and "MB/s" in done.stdout
    assert "Leaves stored: 14" in done.stdout
    assert "http://" not in done.stdout                    # the report names no URL


def test_it_needs_one_source():
    assert run().returncode == 2
    assert run("--fixture", "bugreport-zip-spanned", "--part", "http://x/y").returncode == 2


def test_an_unknown_fixture_is_refused_with_the_names():
    done = run("--fixture", "nope", "--log-size", "1KiB")
    assert done.returncode == 2 and "bugreport-7z-split" in done.stderr


def test_the_peak_memory_is_a_positive_number_of_bytes():
    measure = load_measure()
    first = measure.peak_memory()
    assert first > 10 * 2**20                              # a Python process with the library loaded
    hog = bytearray(64 * 2**20)
    hog[::4096] = b"x" * len(hog[::4096])                  # touch the pages: they count as resident
    assert measure.peak_memory() >= first
    del hog


def test_parse_rate_and_parse_header():
    measure = load_measure()
    assert measure.parse_rate("5MB") == 5_000_000 and measure.parse_rate("0") == 0
    with pytest.raises(Exception):
        measure.parse_rate("fast")
    assert measure.parse_header("Authorization: Bearer x:y") == ("Authorization", "Bearer x:y")
    with pytest.raises(Exception):
        measure.parse_header("no colon")
