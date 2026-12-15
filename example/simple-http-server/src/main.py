"""Example client: open remote files over HTTP and read their leaves.

Usage: uv run src/main.py URL [URL ...] [--cache DIR]
The server must support HTTP Range requests (206 responses).
"""

import argparse
import hashlib
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import unquote, urlparse

import httpx

from remotefilesystem import (
    Completed,
    EntryAdded,
    EntryFailed,
    Failed,
    HttpFetcher,
    Part,
    RemoteFileSpec,
    RemoteFileSystem,
    RemoteFileSystemError,
)


def make_spec(url: str) -> RemoteFileSpec:
    """Ask the server for the size and the date, then describe the remote file."""
    response = httpx.head(url, follow_redirects=True)
    response.raise_for_status()
    size = int(response.headers["Content-Length"])
    modified = response.headers.get("Last-Modified")
    # The version must grow when the file changes. Use the date if the server gives one.
    version = int(parsedate_to_datetime(modified).timestamp()) if modified else 1
    return RemoteFileSpec(
        id=hashlib.sha256(url.encode()).hexdigest(),  # stable key of the remote file
        version=version,
        parts=(Part(url, size),),  # one URL is one part; the name is the last URL segment
        size_in_bytes=size,
    )


def show_event(event) -> None:
    """The callback. The library calls it on a thread of its own."""
    print("  event:", event)


def first_lines(data: bytes, count: int = 3) -> list[str]:
    return data.decode(errors="replace").splitlines()[:count]


def show_remote_file(rfs: RemoteFileSystem, url: str) -> None:
    spec = make_spec(url)
    print(f"\n== {url}  (size {spec.size_in_bytes}, version {spec.version})")
    with rfs.open(spec, on_event=show_event) as handle:
        outcome = handle.wait()  # wait until the build ends
        print("  outcome:", outcome)
        # The iterator gives the whole story again, from the start.
        events = list(handle.events())
        leaves = [e.path for e in events if isinstance(e, EntryAdded)]
        failed = [e for e in events if isinstance(e, EntryFailed)]
        print(f"  {len(leaves)} leaves, {len(failed)} failed, last event: {events[-1]!r}")
        if not outcome.completed:
            return
        if urlparse(url).path.endswith((".zip", ".7z")):
            show_archive(handle, leaves)
        else:
            show_plain_file(handle, url, leaves)


def show_archive(handle, leaves: list[str]) -> None:
    """Read leaves of an archive by entry path."""
    for path in leaves[:2]:
        print(f"  read {path}: {first_lines(handle.read(path, timeout=30))}")
    print("  identity:", handle.identity(leaves[0]))
    with handle.materialize(leaves[0]) as plain:  # a plain file on disk, kept while the block lasts
        print(f"  plain copy: {plain.name}, {plain.stat().st_size} bytes")


def show_plain_file(handle, url: str, leaves: list[str]) -> None:
    """A file that is not an archive is a remote file with one leaf. Its path is its name."""
    name = unquote(urlparse(url).path.rsplit("/", 1)[-1])
    assert leaves == [name], leaves
    with handle.stream(name) as stream:  # a forward-only file
        head = stream.read(40)
    print(f"  one leaf {name!r}; first bytes: {head[:40]!r}")
    print(f"  total size read: {len(handle.read(name))} bytes")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("urls", nargs="+", help="URLs of remote files (.zip, .7z, .txt, .mp4)")
    parser.add_argument("--cache", default="cache", type=Path, help="the cache folder")
    args = parser.parse_args()
    fetcher = HttpFetcher()  # no headers: the server needs no auth
    # The with-block closes the handles, stops the threads and closes the fetcher.
    with RemoteFileSystem(args.cache, fetcher) as rfs:
        for url in args.urls:
            try:
                show_remote_file(rfs, url)
            except (RemoteFileSystemError, httpx.HTTPError) as error:
                print(f"  error for {url}: {error}")


if __name__ == "__main__":
    main()
