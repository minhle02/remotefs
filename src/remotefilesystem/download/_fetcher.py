"""Fetching one byte range of one part (R-DL-1)."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable, Mapping
from typing import Protocol
from urllib.parse import urlsplit, urlunsplit

import httpx

from remotefilesystem.errors import FetchError
from remotefilesystem.spec import RemoteFileSpec

HeadersFor = Callable[[RemoteFileSpec, int], Mapping[str, str]]

_CONTENT_RANGE = re.compile(r"bytes (\d+)-(\d+)/(\d+|\*)")


class Fetcher(Protocol):
    """Gives exactly ``length`` bytes of part ``part``, from ``offset`` inside it.

    Raises ``FetchError``, with ``transient`` set when trying again may work.
    The library retries; a fetcher tries once.
    """

    async def fetch(self, spec: RemoteFileSpec, part: int, offset: int, length: int) -> bytes: ...


def _without_query(url: str) -> str:
    """The URL without its query and fragment, which may hold a signature."""
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


class HttpFetcher:
    """A ``Fetcher`` over HTTP Range requests. A part's ``ref`` is its URL.

    One ``httpx.AsyncClient`` serves every fetch. It is made on the first fetch,
    in the event loop that runs it, since a client belongs to one loop.
    ``headers(spec, part)`` gives extra headers, such as auth, for each request.
    """

    def __init__(self, headers: HeadersFor | None = None, timeout: float = 60.0,
                 max_connections: int = 16) -> None:
        self._headers = headers
        self._timeout = timeout
        self._max_connections = max_connections
        self._client: httpx.AsyncClient | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    def _get_client(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        if self._client is None or self._loop is not loop:
            self._client = httpx.AsyncClient(
                timeout=self._timeout, follow_redirects=True,
                limits=httpx.Limits(max_connections=self._max_connections,
                                    max_keepalive_connections=self._max_connections))
            self._loop = loop
        return self._client

    async def fetch(self, spec: RemoteFileSpec, part: int, offset: int, length: int) -> bytes:
        if length == 0:
            return b""
        url = spec.parts[part].ref
        where = f"{_without_query(url)} bytes {offset}-{offset + length - 1}"
        headers = dict(self._headers(spec, part)) if self._headers else {}
        headers["Range"] = f"bytes={offset}-{offset + length - 1}"
        try:
            response = await self._get_client().get(url, headers=headers)
        except httpx.TransportError as error:  # connection, timeout, a body cut short
            raise FetchError(f"{where}: {type(error).__name__}", transient=True) from error

        status = response.status_code
        if status == 206:
            match = _CONTENT_RANGE.fullmatch(response.headers.get("content-range", ""))
            if not match or (int(match[1]), int(match[2])) != (offset, offset + length - 1):
                raise FetchError(f"{where}: wrong Content-Range "
                                 f"{response.headers.get('content-range')!r}", transient=True)
        elif status == 200:
            # The server ignored the range. Only a request for the whole part may take it.
            if offset != 0 or len(response.content) != length:
                raise FetchError(f"{where}: the server ignored the range", transient=True)
        else:
            transient = status in (408, 429) or status >= 500
            raise FetchError(f"{where}: HTTP {status}", transient=transient)

        if len(response.content) != length:
            raise FetchError(f"{where}: got {len(response.content)} bytes", transient=True)
        return response.content

    async def aclose(self) -> None:
        """Close the client, from the loop that made it."""
        if self._client is not None:
            await self._client.aclose()
            self._client = None
            self._loop = None
