"""Part-set names (R-ID-1b, R-TX-1a, R-TX-8a)."""

from __future__ import annotations

import pytest

from remotefilesystem import order_parts
from remotefilesystem.archives import group_part_sets


def enc(name: str) -> str | None:
    return name[:-4] if name.endswith(".enc") else None


def test_raw_set_in_any_order_and_case():
    grouping = group_part_sets(["BUG.7z.003", "bug.7Z.001", "bug.7z.002", "README.txt"])
    assert [(s.name, s.kind, s.parts, s.missing) for s in grouping.sets] == [
        ("bug.7Z", "raw", ["bug.7Z.001", "bug.7z.002", "BUG.7z.003"], [])]
    assert grouping.singles == ["README.txt"]


def test_spanned_set():
    grouping = group_part_sets(["a/k.zip", "a/k.z02", "a/k.z01"])
    [only] = grouping.sets
    assert (only.name, only.kind, only.parts, only.missing) == (
        "a/k.zip", "spanned", ["a/k.z01", "a/k.z02", "a/k.zip"], [])
    assert grouping.singles == []


def test_a_zip_alone_is_a_single_file():
    grouping = group_part_sets(["notes.zip", "x.tar.gz"])
    assert grouping.sets == []
    assert grouping.singles == ["notes.zip", "x.tar.gz"]


def test_a_set_without_its_first_part_is_no_set():
    assert group_part_sets(["x.7z.002", "x.7z.003"]).sets == []
    grouping = group_part_sets(["x.z02", "x.zip"])
    assert grouping.sets == []
    assert sorted(grouping.singles) == ["x.z02", "x.zip"]
    grouping = group_part_sets(["x.z01", "x.z02"])  # no .zip
    assert grouping.sets == []
    assert grouping.singles == ["x.z01", "x.z02"]


def test_gaps_are_listed():
    [raw] = group_part_sets(["x.7z.001", "x.7z.004"]).sets
    assert raw.missing == ["x.7z.002", "x.7z.003"]
    [span] = group_part_sets(["x.z01", "x.z04", "x.zip"]).sets
    assert span.missing == ["x.z02", "x.z03"]


def test_a_single_part_raw_set():
    [only] = group_part_sets(["logcat.001"]).sets
    assert (only.name, only.parts, only.missing) == ("logcat", ["logcat.001"], [])


def test_two_sets_side_by_side():
    grouping = group_part_sets(["a.7z.001", "b.z01", "a.7z.002", "b.zip"])
    assert [s.name for s in grouping.sets] == ["a.7z", "b.zip"]


def test_order_parts_puts_zip_last():
    assert order_parts(["x.zip", "x.z02", "x.z01"]) == ["x.z01", "x.z02", "x.zip"]
    assert order_parts(["x.7z.002", "x.7z.001"]) == ["x.7z.001", "x.7z.002"]
    assert order_parts(["logcat.001"]) == ["logcat.001"]


@pytest.mark.parametrize("names", [
    ["a.7z.001", "b.7z.001"],               # two sets
    ["x.7z.001", "x.7z.003"],               # a gap
    ["x.7z.001", "x.7z.002", "other.txt"],  # a single mixed in
    ["x.tar.gz"],                           # no set at all
    [],
])
def test_order_parts_refuses(names):
    with pytest.raises(ValueError):
        order_parts(names)


def test_plain_names_group_encrypted_parts():
    names = ["x.z01.enc", "x.z02.enc", "x.zip.enc"]
    [only] = group_part_sets(names, enc).sets
    assert (only.name, only.kind, only.parts) == ("x.zip", "spanned", names)
    assert order_parts(["x.zip.enc", "x.z02.enc", "x.z01.enc"], enc) == names


def test_a_set_may_mix_encrypted_and_plain_parts():
    [only] = group_part_sets(["x.7z.002", "x.7z.001.enc"], enc).sets
    assert (only.name, only.kind, only.parts) == ("x.7z", "raw", ["x.7z.001.enc", "x.7z.002"])


def test_without_plain_name_enc_names_are_singles():
    grouping = group_part_sets(["x.z01.enc", "x.z02.enc", "x.zip.enc"])
    assert grouping.sets == []
    assert grouping.singles == ["x.z01.enc", "x.z02.enc", "x.zip.enc"]
