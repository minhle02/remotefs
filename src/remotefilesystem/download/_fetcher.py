"""Fetching one byte range of one part (R-DL-1)."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable, Mapping
from typing import Protocol
from urllib.parse import urlsplit, urlunsplit

import httpx

from remotefilesystem.di import get_logger
from remotefilesystem.errors import FetchError, RemoteChanged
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

    It keeps, for each part, the validator of the first ``206``: the ``ETag`` if it is strong,
    else ``Last-Modified``. Later requests for that part carry it in ``If-Range``. A full answer
    to such a request, or a ``Content-Range`` total that is not the part's size, means the remote
    file changed: ``RemoteChanged``. The downloader calls ``use_validators`` to keep the
    validators on disk, so that a resume days later checks them too.
    """

    def __init__(self, headers: HeadersFor | None = None, timeout: float = 60.0,
                 max_connections: int = 16) -> None:
        self._headers = headers
        self._timeout = timeout
        self._max_connections = max_connections
        self._client: httpx.AsyncClient | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._validators: dict[tuple[str, int, int], str] = {}
        self._listeners: dict[tuple[str, int], Callable[[int, str], None]] = {}
        self._logger = get_logger(__name__)
        self._no_validator_logged = False

    def use_validators(self, spec: RemoteFileSpec, known: Mapping[int, str],
                       on_validator: Callable[[int, str], None]) -> None:
        """Start from ``known`` (part index to validator) for this version of ``spec``, and call
        ``on_validator(part, validator)`` for each new one. Replaces what was kept for it."""
        key = (spec.id, spec.version)
        for old in [k for k in self._validators if k[:2] == key]:
            del self._validators[old]
        for part, validator in known.items():
            self._validators[(*key, part)] = validator
        self._listeners[key] = on_validator

    def drop_validators(self, spec: RemoteFileSpec) -> None:
        """Forget what ``use_validators`` gave, and stop calling its callback."""
        key = (spec.id, spec.version)
        self._listeners.pop(key, None)
        for old in [k for k in self._validators if k[:2] == key]:
            del self._validators[old]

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
        key = (spec.id, spec.version, part)
        validator = self._validators.get(key)
        if validator is not None:
            headers["If-Range"] = validator
        try:
            response = await self._get_client().get(url, headers=headers)
        except httpx.TransportError as error:  # connection, timeout, a body cut short
            raise FetchError(f"{where}: {type(error).__name__}", transient=True) from error

        status = response.status_code
        if status == 200 and validator is not None:
            raise RemoteChanged(part)               # the validator no longer matches: the whole new file
        if status == 206:
            match = _CONTENT_RANGE.fullmatch(response.headers.get("content-range", ""))
            if not match or (int(match[1]), int(match[2])) != (offset, offset + length - 1):
                raise FetchError(f"{where}: wrong Content-Range "
                                 f"{response.headers.get('content-range')!r}", transient=True)
            if match[3] != "*" and int(match[3]) != spec.parts[part].size:
                raise RemoteChanged(part)
            if validator is None:
                self._keep_validator(part, key, response)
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

    def _keep_validator(self, part: int, key: tuple[str, int, int],
                        response: httpx.Response) -> None:
        etag = response.headers.get("etag")
        found = etag if etag and not etag.startswith("W/") else response.headers.get("last-modified")
        if not found:
            if not self._no_validator_logged:
                self._no_validator_logged = True
                self._logger.debug("the server gives no ETag and no Last-Modified: no If-Range")
            return
        if key in self._validators:                  # another fetch of this part came first
            return
        self._validators[key] = found
        listener = self._listeners.get(key[:2])
        if listener is not None:
            listener(part, found)

    async def aclose(self) -> None:
        """Close the client, from the loop that made it."""
        if self._client is not None:
            await self._client.aclose()
            self._client = None
            self._loop = None
