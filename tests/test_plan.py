"""The spec, and how a byte space is cut into chunks and mapped onto parts."""

from __future__ import annotations

import pytest

from fakes import make_spec
from remotefilesystem.download import ChunkPlan, PartRange
from remotefilesystem.spec import Part, RemoteFileSpec


def plan_of(part_sizes: list[int], chunk_size: int) -> ChunkPlan:
    return ChunkPlan(make_spec([bytes(n) for n in part_sizes]), chunk_size)


def test_chunks_cover_the_byte_space_and_the_last_is_shorter():
    plan = plan_of([10], 4)
    assert [(c.start, c.end) for c in plan.chunks] == [(0, 3), (4, 7), (8, 9)]
    assert [c.length for c in plan.chunks] == [4, 4, 2]
    assert [c.index for c in plan.chunks] == [0, 1, 2]


@pytest.mark.parametrize("part_sizes, chunk_size", [
    ([10], 4), ([8], 4), ([1], 4), ([3, 0, 5, 2], 4), ([1, 1, 1, 5], 4),
    ([100, 37, 63], 16), ([5, 5], 1),
])
def test_ranges_cover_each_chunk_exactly(part_sizes, chunk_size):
    plan = plan_of(part_sizes, chunk_size)
    starts = [sum(part_sizes[:i]) for i in range(len(part_sizes))]
    covered = []
    for chunk in plan.chunks:
        ranges = plan.ranges(chunk)
        assert sum(r.length for r in ranges) == chunk.length
        for r in ranges:
            assert r.length > 0 and r.offset + r.length <= part_sizes[r.part]
            covered.extend(range(starts[r.part] + r.offset, starts[r.part] + r.offset + r.length))
    assert covered == list(range(sum(part_sizes)))


def test_a_chunk_across_parts_and_an_empty_part():
    plan = plan_of([3, 0, 5, 2], 4)
    assert plan.ranges(plan.chunks[0]) == [PartRange(0, 0, 3), PartRange(2, 0, 1)]
    assert plan.ranges(plan.chunks[1]) == [PartRange(2, 1, 4)]
    assert plan.ranges(plan.chunks[2]) == [PartRange(3, 0, 2)]


def test_a_chunk_across_three_parts():
    plan = plan_of([1, 1, 1, 5], 4)
    assert plan.ranges(plan.chunks[0]) == [PartRange(0, 0, 1), PartRange(1, 0, 1),
                                           PartRange(2, 0, 1), PartRange(3, 0, 1)]


def test_chunk_at_each_edge():
    plan = plan_of([10], 4)
    assert plan.chunk_at(0).index == 0
    assert plan.chunk_at(3).index == 0
    assert plan.chunk_at(4).index == 1
    assert plan.chunk_at(9).index == 2
    for offset in (-1, 10):
        with pytest.raises(IndexError):
            plan.chunk_at(offset)


def test_file_names_are_padded_and_sort_in_byte_order():
    plan = plan_of([1000], 100)
    assert plan.file_name(plan.chunks[0]) == "chunk-000-099.data"
    assert plan.file_name(plan.chunks[-1]) == "chunk-900-999.data"
    longer = plan_of([2500], 100)
    names = [longer.file_name(c) for c in longer.chunks]
    assert names == sorted(names)
    assert names[0] == "chunk-0000-0099.data"


def test_an_empty_remote_file_has_no_chunks():
    assert plan_of([0], 4).chunks == []


def test_chunk_size_must_be_positive():
    with pytest.raises(ValueError):
        plan_of([10], 0)


def test_spec_refuses_no_parts_and_wrong_sizes():
    with pytest.raises(ValueError):
        RemoteFileSpec(id="a", version=1, parts=(), size_in_bytes=0)
    with pytest.raises(ValueError):
        RemoteFileSpec(id="a", version=1, parts=(Part("p", 3),), size_in_bytes=4)
    with pytest.raises(ValueError):
        RemoteFileSpec(id="", version=1, parts=(Part("p", 3),), size_in_bytes=3)
    with pytest.raises(ValueError):
        Part("p", -1)
    with pytest.raises(ValueError):
        Part("", 1)


def test_spec_keeps_lists_as_tuples_and_is_hashable():
    spec = RemoteFileSpec(id="a", version=1, parts=[Part("p", 3)], size_in_bytes=3,  # type: ignore[arg-type]
                          include=["android/**"])  # type: ignore[arg-type]
    assert spec.parts == (Part("p", 3),)
    assert spec.include == ("android/**",)
    assert hash(spec) == hash(spec)
