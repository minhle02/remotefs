"""PathFilter: globs on entry paths, and which archives are worth entering (R-FILTER-1)."""

from __future__ import annotations

import pytest

from remotefilesystem.transcode import PathFilter


@pytest.mark.parametrize("pattern, path, expected", [
    ("*.log", "a.log", True),
    ("*.log", ".log", True),
    ("*.log", "dir/a.log", False),            # * stops at /
    ("*.log", "a.logx", False),
    ("a?c", "abc", True),
    ("a?c", "ac", False),
    ("a?c", "a/c", False),                    # ? is never /
    ("a/**/b", "a/b", True),                  # ** matches no segment
    ("a/**/b", "a/x/b", True),                # one
    ("a/**/b", "a/x/y/z/b", True),            # many
    ("a/**/b", "a/x/c", False),
    ("**", "x", True),
    ("**", "x/y/z", True),
    ("android/**", "android/a.log", True),
    ("android/**", "android", True),          # ** may be nothing: the folder itself
    ("android/**", "qnx/a.log", False),
    ("**/*.log", "a.log", True),
    ("**/*.log", "a/b/c.log", True),
    ("**/*.log", "a/b/c.txt", False),
    ("a*b", "a/b", False),
    ("android/*.log", "android/x/a.log", False),
    ("Android/**", "android/a.log", False),   # case matters
    ("*.LOG", "a.log", False),
    ("a.b", "axb", False),                    # a dot is a dot
    ("a[1].log", "a[1].log", True),           # brackets are plain characters
    ("a[1].log", "a1.log", False),
])
def test_a_pattern_matches_the_whole_path(pattern, path, expected):
    assert PathFilter(include=(pattern,)).stores(path) is expected


def test_stores_needs_an_include_and_no_exclude():
    f = PathFilter(include=("android/**", "README.txt"), exclude=("**/*.tmp", "android/secret/**"))
    assert f.stores("android/a.log")
    assert f.stores("README.txt")
    assert not f.stores("qnx/a.log")
    assert not f.stores("android/a.tmp")
    assert not f.stores("android/secret/key.txt")
    assert PathFilter().stores("anything/at/all")
    assert not PathFilter(include=()).stores("x")


@pytest.mark.parametrize("path, expected", [
    ("android", True),
    ("android/logcat001.tar.gz", True),
    ("android/logcat001.tar.gz/anr/traces.zip", True),
    ("qnx/qnx01.tar.gz", False),
    ("qnx", False),
    ("README.txt", False),
])
def test_may_enter_an_archive_only_if_something_below_could_match(path, expected):
    assert PathFilter(include=("android/**",)).may_enter(path) is expected


def test_may_enter_follows_the_segments_of_a_pattern():
    f = PathFilter(include=("*.7z/**",))
    assert f.may_enter("x.7z")                  # a top-level archive whose leaves match
    assert not f.may_enter("android/x.7z")
    f = PathFilter(include=("android/*/trace.txt",))
    assert f.may_enter("android")
    assert f.may_enter("android/a.zip")         # android/a.zip/trace.txt could match
    assert not f.may_enter("android/a.zip/deeper.zip")
    assert not f.may_enter("android/a.zip/trace.txt")   # nothing below a leaf's own path


def test_a_pattern_with_a_leading_double_star_enters_everything():
    f = PathFilter(include=("**/*.log",))
    for path in ("x.7z", "a/b/c.zip", "android", "a/b/c/d/e/f.tar.gz"):
        assert f.may_enter(path)


def test_an_exclude_that_covers_everything_below_stops_the_entering():
    f = PathFilter(exclude=("qnx/**",))
    assert not f.may_enter("qnx/a.tar.gz")
    assert not f.may_enter("qnx")
    assert not f.may_enter("qnx/deep/er/a.zip")
    assert f.may_enter("android/a.tar.gz")
    assert f.may_enter("qnx2/a.tar.gz")
    deep = PathFilter(exclude=("**/tmp/**",))
    assert not deep.may_enter("a/tmp/b.zip")
    assert deep.may_enter("a/b.zip")


def test_an_exclude_of_files_does_not_stop_the_entering():
    f = PathFilter(exclude=("**/*.tmp",))
    assert f.may_enter("a/b.zip")           # the archive may hold other files
    assert not f.stores("a/b.tmp")


def test_case_matters_for_entering():
    assert not PathFilter(include=("Android/**",)).may_enter("android")
    assert PathFilter(include=("Android/**",)).may_enter("Android")
