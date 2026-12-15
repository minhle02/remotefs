"""safe_path and PathRegistry (R-TX-4 and the names that are one file on some disks)."""

from __future__ import annotations

import threading

import pytest

from remotefilesystem.errors import ArchiveError, UnsafePath
from remotefilesystem.transcode import safe_path
from remotefilesystem.transcode._paths import PathRegistry


@pytest.mark.parametrize("name", [
    "/abs", "/", "C:/x", "c:x", "../evil", "a/../b", "a/..", "..", "a/b/../../..",
    "a\0b", "\0", "", ".", "./", "//", "./.", "././/./",
])
def test_an_unsafe_name_is_refused(name):
    with pytest.raises(UnsafePath) as caught:
        safe_path(name)
    assert isinstance(caught.value, ArchiveError)


def test_the_message_holds_at_most_200_characters_of_the_name():
    name = "../" + "x" * 500
    with pytest.raises(UnsafePath) as caught:
        safe_path(name)
    assert name[:200] in caught.value.why and "x" * 201 not in caught.value.why
    assert caught.value.why == str(caught.value)


@pytest.mark.parametrize("name, expected", [
    ("a/b/c", "a/b/c"),
    ("a//b/./c", "a/b/c"),
    ("./a", "a"),
    ("a/", "a"),
    ("a/.hidden", "a/.hidden"),
    ("a/..b", "a/..b"),
    ("a/b..", "a/b.."),
    ("name with spaces.txt", "name with spaces.txt"),
    ("dir/c:file", "dir/c:file"),           # only a first segment can be a drive
])
def test_a_safe_name_is_cleaned(name, expected):
    assert safe_path(name) == expected


def test_the_registry_gives_a_path_to_the_first_claim_only_and_ignores_case():
    registry = PathRegistry()
    assert registry.claim("dup.txt")
    assert not registry.claim("dup.txt")
    assert registry.claim("log.txt")
    assert not registry.claim("Log.txt")
    assert registry.claim("dir/log.txt")


def test_the_registry_tells_the_same_spelling_from_another_case():
    registry = PathRegistry()
    registry.claim("Log.txt")
    assert registry.is_same_file("Log.txt")
    assert not registry.is_same_file("log.txt")
    assert not registry.is_same_file("other.txt")


def test_the_registry_is_exact_under_eight_threads():
    registry = PathRegistry()
    wins: list[str] = []
    lock = threading.Lock()
    barrier = threading.Barrier(8)

    def claim_all() -> None:
        barrier.wait()
        for i in range(200):
            for spelling in (f"f{i}.txt", f"F{i}.TXT"):
                if registry.claim(spelling):
                    with lock:
                        wins.append(spelling.lower())

    threads = [threading.Thread(target=claim_all) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(wins) == sorted(f"f{i}.txt" for i in range(200))
