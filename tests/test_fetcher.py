"""HttpFetcher against the mock server."""

from __future__ import annotations

import asyncio

import pytest

from remotefilesystem.download import HttpFetcher
from remotefilesystem.errors import FetchError
from remotefilesystem.spec import Part, RemoteFileSpec

PLAIN = "/plain-log/app.log"


@pytest.fixture
def plain(mock_server, mock_data):
    """(spec, bytes) of the plain log, one part."""
    root, _ = mock_data
    data = (root / PLAIN.lstrip("/")).read_bytes()
    spec = RemoteFileSpec(id="plain", version=1, parts=(Part(mock_server.url + PLAIN, len(data)),),
                          size_in_bytes=len(data))
    return spec, data


@pytest.fixture
async def fetcher():
    fetcher = HttpFetcher()
    yield fetcher
    await fetcher.aclose()


def _spec_for(url: str, size: int = 100) -> RemoteFileSpec:
    return RemoteFileSpec(id="x", version=1, parts=(Part(url, size),), size_in_bytes=size)


async def test_a_range(fetcher, plain):
    spec, data = plain
    assert await fetcher.fetch(spec, 0, 100, 50) == data[100:150]
    assert await fetcher.fetch(spec, 0, 0, 0) == b""


async def test_not_found_is_permanent_and_hides_the_query(fetcher, mock_server):
    spec = _spec_for(mock_server.url + "/nothing?sig=SECRET")
    with pytest.raises(FetchError) as caught:
        await fetcher.fetch(spec, 0, 0, 10)
    assert not caught.value.transient
    assert "HTTP 404" in str(caught.value)
    assert "SECRET" not in str(caught.value)


async def test_a_signed_url_query_is_sent(fetcher, plain, mock_server):
    spec, data = plain
    signed = _spec_for(spec.parts[0].ref + "?sig=abc&expires=1", len(data))
    assert await fetcher.fetch(signed, 0, 0, 10) == data[:10]


async def test_unavailable_is_transient(fetcher, plain, mock_server):
    spec, _ = plain
    mock_server.settings.fail_rate = 1
    with pytest.raises(FetchError) as caught:
        await fetcher.fetch(spec, 0, 0, 10)
    assert caught.value.transient and "HTTP 503" in str(caught.value)


async def test_a_dropped_body_is_transient(fetcher, plain, mock_server):
    spec, _ = plain
    mock_server.settings.drop_rate = 1
    with pytest.raises(FetchError) as caught:
        await fetcher.fetch(spec, 0, 0, 10_000)
    assert caught.value.transient


async def test_headers_carry_the_token(plain, mock_server):
    spec, data = plain
    mock_server.settings.token = "t0k"
    without = HttpFetcher()
    with pytest.raises(FetchError) as caught:
        await without.fetch(spec, 0, 0, 10)
    assert not caught.value.transient and "HTTP 401" in str(caught.value)
    with_token = HttpFetcher(headers=lambda spec, part: {"Authorization": "Bearer t0k"})
    assert await with_token.fetch(spec, 0, 0, 10) == data[:10]
    await without.aclose()
    await with_token.aclose()


async def test_one_client_serves_many_fetches_at_once(fetcher, plain, mock_server):
    spec, data = plain
    await fetcher.fetch(spec, 0, 0, 1)
    client = fetcher._client
    results = await asyncio.gather(*(fetcher.fetch(spec, 0, i * 1000, 1000) for i in range(16)))
    assert results == [data[i * 1000:(i + 1) * 1000] for i in range(16)]
    assert fetcher._client is client


async def test_fetch_after_aclose_makes_a_new_client(plain):
    spec, data = plain
    fetcher = HttpFetcher()
    await fetcher.fetch(spec, 0, 0, 1)
    await fetcher.aclose()
    assert await fetcher.fetch(spec, 0, 5, 5) == data[5:10]
    await fetcher.aclose()


# --- a remote file that changes (phase 06 section 3.4) ------------------------------------------

import httpx  # noqa: E402

from remotefilesystem.errors import RemoteChanged  # noqa: E402

OLD = bytes(range(256)) * 40
NEW = bytes(reversed(range(256))) * 60                       # other bytes, and a larger file


@pytest.fixture
def changing(mock_server, mock_data):
    """(spec, url): a file of its own under the server, which a test may replace."""
    root, _ = mock_data
    folder = root / "changing"
    folder.mkdir(exist_ok=True)
    file = folder / "file.bin"
    file.write_bytes(OLD)
    url = mock_server.url + "/changing/file.bin"
    yield _spec_for(url, len(OLD)), url
    file.unlink(missing_ok=True)


def _if_ranges(mock_server) -> list[str | None]:
    return [r["if_range"] for r in mock_server.stats.snapshot()["requests"] if r["method"] == "GET"]


async def test_the_first_206_keeps_a_strong_etag_and_later_requests_carry_it(fetcher, changing, mock_server):
    spec, url = changing
    etag = httpx.head(url).headers["etag"]
    assert not etag.startswith("W/")
    mock_server.stats.reset()
    assert await fetcher.fetch(spec, 0, 0, 100) == OLD[:100]
    assert await fetcher.fetch(spec, 0, 100, 100) == OLD[100:200]
    assert await fetcher.fetch(spec, 0, 5000, 10) == OLD[5000:5010]
    assert _if_ranges(mock_server) == [None, etag, etag]


async def test_a_weak_etag_falls_back_to_last_modified(fetcher, changing, mock_server):
    spec, url = changing
    mock_server.settings.etag = "weak"
    modified = httpx.head(url).headers["last-modified"]
    mock_server.stats.reset()
    await fetcher.fetch(spec, 0, 0, 100)
    assert await fetcher.fetch(spec, 0, 100, 100) == OLD[100:200]
    assert _if_ranges(mock_server) == [None, modified]


async def test_each_part_keeps_its_own_validator(fetcher, mock_server, mock_data):
    root, _ = mock_data
    folder = root / "changing"
    folder.mkdir(exist_ok=True)
    (folder / "one.bin").write_bytes(OLD)
    (folder / "two.bin").write_bytes(OLD[:3000])
    spec = RemoteFileSpec(id="two", version=1, size_in_bytes=len(OLD) + 3000,
                          parts=(Part(mock_server.url + "/changing/one.bin", len(OLD)),
                                 Part(mock_server.url + "/changing/two.bin", 3000)))
    try:
        mock_server.stats.reset()
        await fetcher.fetch(spec, 0, 0, 10)
        await fetcher.fetch(spec, 1, 0, 10)
        await fetcher.fetch(spec, 1, 10, 10)
        first, second, third = _if_ranges(mock_server)
        assert first is None and second is None and third and third != httpx.head(spec.parts[0].ref).headers["etag"]
    finally:
        (folder / "one.bin").unlink()
        (folder / "two.bin").unlink()


async def test_with_neither_validator_there_is_no_if_range(fetcher, changing, mock_server):
    spec, _ = changing
    mock_server.settings.etag = "none"
    mock_server.settings.last_modified = False
    await fetcher.fetch(spec, 0, 0, 100)
    assert await fetcher.fetch(spec, 0, 100, 100) == OLD[100:200]
    assert _if_ranges(mock_server) == [None, None]


async def test_the_file_replaced_half_way_is_remote_changed(fetcher, changing, mock_server):
    spec, url = changing
    assert await fetcher.fetch(spec, 0, 0, 100) == OLD[:100]
    mock_server.replace_file("changing/file.bin", NEW)
    with pytest.raises(RemoteChanged) as caught:
        await fetcher.fetch(spec, 0, 100, 100)
    assert not caught.value.transient and caught.value.part == 0 and isinstance(caught.value, FetchError)
    assert url not in str(caught.value)


async def test_the_file_replaced_half_way_is_seen_with_last_modified_too(fetcher, changing, mock_server):
    spec, _ = changing
    mock_server.settings.etag = "weak"
    await fetcher.fetch(spec, 0, 0, 100)
    mock_server.replace_file("changing/file.bin", NEW)
    with pytest.raises(RemoteChanged):
        await fetcher.fetch(spec, 0, 100, 100)


async def test_a_changed_content_range_total_is_remote_changed_even_without_a_validator(
        fetcher, changing, mock_server):
    spec, _ = changing
    mock_server.settings.etag = "none"
    mock_server.settings.last_modified = False
    await fetcher.fetch(spec, 0, 0, 100)
    mock_server.replace_file("changing/file.bin", NEW)          # no If-Range: a 206 of the new file
    with pytest.raises(RemoteChanged):
        await fetcher.fetch(spec, 0, 100, 100)


async def test_validators_from_an_earlier_run_are_sent_from_the_first_request(fetcher, changing, mock_server):
    spec, url = changing
    etag = httpx.head(url).headers["etag"]
    saved: list[tuple[int, str]] = []
    fetcher.use_validators(spec, {0: etag}, lambda part, validator: saved.append((part, validator)))
    mock_server.stats.reset()
    assert await fetcher.fetch(spec, 0, 0, 50) == OLD[:50]
    assert _if_ranges(mock_server) == [etag] and saved == []          # nothing new to tell
    mock_server.replace_file("changing/file.bin", NEW)
    with pytest.raises(RemoteChanged):                                  # a resume after the change
        await fetcher.fetch(spec, 0, 50, 50)


async def test_a_new_validator_is_told_once_and_use_validators_starts_over(fetcher, changing, mock_server):
    spec, url = changing
    saved: list[tuple[int, str]] = []
    fetcher.use_validators(spec, {}, lambda part, validator: saved.append((part, validator)))
    await asyncio.gather(*(fetcher.fetch(spec, 0, i * 100, 100) for i in range(4)))
    assert saved == [(0, httpx.head(url).headers["etag"])]
    fetcher.use_validators(spec, {}, lambda part, validator: saved.append((part, validator)))
    mock_server.stats.reset()
    await fetcher.fetch(spec, 0, 0, 10)
    assert _if_ranges(mock_server) == [None]                            # an old validator is not kept
    fetcher.drop_validators(spec)
    mock_server.stats.reset()
    await fetcher.fetch(spec, 0, 0, 10)
    assert _if_ranges(mock_server) == [None]


async def test_a_validator_of_another_version_of_the_spec_is_not_used(fetcher, changing, mock_server):
    spec, _ = changing
    await fetcher.fetch(spec, 0, 0, 10)
    mock_server.replace_file("changing/file.bin", NEW)
    newer = RemoteFileSpec(id=spec.id, version=2, parts=(Part(spec.parts[0].ref, len(NEW)),),
                           size_in_bytes=len(NEW))
    assert await fetcher.fetch(newer, 0, 0, 10) == NEW[:10]
