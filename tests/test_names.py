"""File names on disk (R-CACHE-1)."""

from __future__ import annotations

import ntpath
import re
import sys
from pathlib import Path

import pytest

from remotefilesystem.cache import clean_name, remote_folder_name
from remotefilesystem.cache._names import safe_join
from remotefilesystem.spec import Part, RemoteFileSpec

HASHED = re.compile(r"^[A-Za-z0-9._-]*~[0-9a-f]{8}$")


def test_a_clean_name_is_kept():
    assert clean_name("abc-1.2_x") == "abc-1.2_x"


@pytest.mark.parametrize("text", ["a/b", "a b", "é", "..", "x."])
def test_a_name_that_changes_gets_a_hash(text):
    cleaned = clean_name(text)
    assert HASHED.match(cleaned), cleaned
    assert "/" not in cleaned and not cleaned.startswith(".")


def test_names_that_clean_alike_stay_apart():
    assert clean_name("a/b") != clean_name("a_b") and clean_name("a_b") == "a_b"
    assert clean_name("a/b") != clean_name("a b")


def test_a_long_name_is_cut_to_48_then_a_hash():
    cleaned = clean_name("x" * 200)
    assert cleaned.startswith("x" * 48 + "~") and len(cleaned) == 48 + 1 + 8


@pytest.mark.parametrize("name", ["CON", "nul", "com1", "Lpt9", "con.txt"])
def test_a_windows_device_name_gets_an_underscore(name):
    assert clean_name(name) == f"_{name}"


def test_an_empty_name_is_an_underscore():
    assert clean_name("") == "_"


def test_remote_folder_name_with_and_without_a_prefix():
    parts = (Part("r", 1),)
    plain = RemoteFileSpec(id="abc", version=1, parts=parts, size_in_bytes=1)
    prefixed = RemoteFileSpec(id="abc", version=1, parts=parts, size_in_bytes=1, prefix="my site")
    assert remote_folder_name(plain) == "abc"
    assert remote_folder_name(prefixed) == f"{clean_name('my site')}-abc"


def test_safe_join_refuses_a_path_that_leaves(tmp_path):
    assert safe_join(tmp_path, "a/b") == tmp_path / "a/b"
    with pytest.raises(ValueError):
        safe_join(tmp_path, "../x")


# --- disk names: one rule on every OS (phase 06 section 3.1) ------------------------------------

from remotefilesystem.cache import disk_path, long_path  # noqa: E402
from remotefilesystem.cache._names import disk_segment, portable  # noqa: E402


@pytest.mark.parametrize("segment", ["a:b.txt", "x.", "x ", "aux.log", "Com1", "NUL", "lpt9.tar.gz", "a\tb",
                                     "a<b", 'a"b', "a|b", "a?b", "a*b", "a\\b", "a\x00b", "x" * 121])
def test_a_segment_windows_refuses_is_not_portable_and_gets_a_clean_hashed_name(segment):
    assert not portable(segment)
    name = disk_segment(segment)
    assert portable(name) and name != segment and HASHED.match(name), name
    assert len(name) <= 120


@pytest.mark.parametrize("segment", ["app.log", "a b.txt", "é.txt", "x" * 120, "com10", "console.txt",
                                     "a.b.c", ".hidden", "x~12345678", "auxiliary.log"])
def test_a_portable_segment_is_unchanged(segment):
    assert portable(segment) and disk_segment(segment) == segment


def test_two_segments_that_clean_alike_stay_apart_even_a_device_name():
    assert disk_segment("aux.log") != disk_segment("_aux.log") != disk_segment("Aux.log")
    assert disk_segment("a:b") != disk_segment("a?b")


def test_disk_path_is_stable_and_cleans_each_segment_only():
    entry = "android/aux.log/a:b.txt/ok.txt"
    first = disk_path(entry)
    assert first == disk_path(entry)
    head, middle, tail, ok = first.split("/")
    assert head == "android" and ok == "ok.txt" and middle != "aux.log" and tail != "a:b.txt"
    assert disk_path("plain/path.txt") == "plain/path.txt"


def test_a_path_that_leaves_stays_visible_to_safe_join(tmp_path):
    assert disk_path("a/../b") == "a/../b"
    with pytest.raises(ValueError):
        safe_join(tmp_path, disk_path("../x"))


def test_long_path_is_the_path_itself_off_windows(tmp_path, monkeypatch):
    monkeypatch.setattr("sys.platform", "linux")
    assert long_path(tmp_path / "a") == tmp_path / "a"
    assert long_path("rel/x") == Path("rel/x")


def test_long_path_prefixes_on_windows_only(monkeypatch):
    # The logic runs here with ``sys.platform`` patched; on the Windows runner ``test_long_path_works_for_real`` runs it.
    monkeypatch.setattr("sys.platform", "win32")
    assert str(long_path("C:/dir/x.txt")) == "\\\\?\\C:\\dir\\x.txt"
    # a path with no drive gets the current one on Windows: the expectation is made the same way
    assert str(long_path("/c/dir/x.txt")) == "\\\\?\\" + ntpath.abspath("/c/dir/x.txt")
    already = long_path("/c/dir")
    assert long_path(already) == already
    assert str(long_path("//server/share/x")) == "\\\\?\\UNC\\server\\share\\x"


@pytest.mark.skipif(sys.platform != "win32", reason="the long path prefix is for Windows")
def test_long_path_works_for_real(tmp_path):
    deep = tmp_path.joinpath(*["d" * 50] * 8)            # well over 260 characters
    target = long_path(deep) / "f.txt"
    assert str(target).startswith("\\\\?\\")
    target.parent.mkdir(parents=True)
    target.write_bytes(b"x")
    assert target.stat().st_size == 1 and long_path(target).is_file()
    assert long_path(long_path(deep)) == long_path(deep)
