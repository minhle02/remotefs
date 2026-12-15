"""File names on disk (R-CACHE-1)."""

from __future__ import annotations

import re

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
