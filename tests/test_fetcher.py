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
