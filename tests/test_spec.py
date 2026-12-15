"""Part.name (R-ID-1a)."""

from __future__ import annotations

import pytest

from remotefilesystem import Part


@pytest.mark.parametrize("ref, name", [
    ("https://host/path/bugreport.7z.001?sig=abc&exp=1", "bugreport.7z.001"),
    ("https://host/a/b%20c.zip", "b c.zip"),
    ("part0", "part0"),                      # no URL path: the ref itself
    ("https://host/", "https://host/"),      # the path has no last segment: the ref itself
    ("s3-key/folder/x.z01.enc", "x.z01.enc"),
])
def test_the_default_name_is_the_last_segment_of_the_url_path(ref, name):
    assert Part(ref, 10).name == name


def test_a_given_name_is_kept():
    assert Part("https://host/a/b", 10, "logcat.001").name == "logcat.001"


def test_an_empty_name_is_refused():
    with pytest.raises(ValueError):
        Part("https://host/a", 10, "")


def test_equality_and_hash_follow_the_resolved_name():
    assert Part("https://host/a/b", 10) == Part("https://host/a/b", 10, "b")
    assert len({Part("https://host/a/b", 10), Part("https://host/a/b", 10, "b")}) == 1
