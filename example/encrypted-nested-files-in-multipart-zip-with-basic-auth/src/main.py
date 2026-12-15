"""Example client: read multipart archives that hold a nested encrypted file, behind Basic auth.

Usage:
  uv run src/main.py --user NAME --key HEX \
      --remote http://host/b.7z.001 http://host/b.7z.002 \
      --remote http://host/p.zip http://host/p.z01

Use one --remote option for each remote file. Give all part URLs of that remote file.
You can give the URLs in any order: the client puts them in archive order.
The server must support HTTP Range requests (206 responses).
The password comes from --password or from the environment variable RFS_PASSWORD.
The key comes from --key or from the environment variable RFS_KEY.

File format of a .enc file: 12-byte nonce, then the ciphertext, then a 16-byte tag.
"""

import argparse
import base64
import hashlib
import os
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import unquote, urlparse

import httpx
from Cryptodome.Cipher import AES

from remotefilesystem import (
    Decryption,
    Downloading,
    EntryAdded,
    FileDecryptor,
    HttpFetcher,
    Part,
    RandomAccessDecryption,
    RemoteFileSpec,
    RemoteFileSystem,
    RemoteFileSystemError,
    order_parts,
)

NONCE = 12
TAG = 16
NESTED = "sample/log.tar.gz"  # the entry path of the nested file, without ".enc"


# --- The decryptor (a copy of the one in the other encrypted example) -------------------

class AesGcmStream(Decryption):
    """Decrypt one file as a stream. Hold back the last 16 bytes: they are the tag."""

    def __init__(self, key: bytes) -> None:
        self._key = key
        self._buffer = b""
        self._cipher = None

    def update(self, data: bytes) -> bytes:
        self._buffer += data
        if self._cipher is None:
            if len(self._buffer) < NONCE:
                return b""
            self._cipher = AES.new(self._key, AES.MODE_GCM, nonce=self._buffer[:NONCE])
            self._buffer = self._buffer[NONCE:]
        ready = self._buffer[:-TAG]  # everything except the possible tag
        self._buffer = self._buffer[len(ready):]
        return self._cipher.decrypt(ready) if ready else b""

    def finish(self) -> bytes:
        if self._cipher is None or len(self._buffer) != TAG:
            raise ValueError("the file is cut short")
        self._cipher.verify(self._buffer)  # raises ValueError if the tag is wrong
        return b""


class AesGcmRange(RandomAccessDecryption):
    """Read plaintext at any offset. GCM uses AES-CTR from counter 2."""

    def __init__(self, ciphertext, key: bytes) -> None:
        super().__init__(ciphertext)
        self._key = key

    @property
    def size(self) -> int:
        return self.ciphertext.size - NONCE - TAG

    def read(self, offset: int, length: int) -> bytes:
        nonce = self.read_cipher(0, NONCE)
        block = offset // 16
        raw = self.read_cipher(NONCE + block * 16, offset + length - block * 16)
        cipher = AES.new(self._key, AES.MODE_CTR, nonce=nonce, initial_value=2 + block)
        return cipher.decrypt(raw)[offset - block * 16:]


class AesGcmDecryptor(FileDecryptor):
    """The caller's scheme. The library knows no cipher."""

    def __init__(self, key: bytes) -> None:
        self._key = key

    def plain_name(self, name: str) -> str | None:
        return name[:-4] if name.endswith(".enc") else None  # None: not encrypted

    def decryption(self, spec: RemoteFileSpec, path: str) -> Decryption:
        return AesGcmStream(self._key)

    def random_access(self, spec, path, ciphertext) -> RandomAccessDecryption | None:
        return AesGcmRange(ciphertext, self._key)


# --- The spec ------------------------------------------------------------------------------

def part_name(url: str) -> str:
    return unquote(urlparse(url).path.rsplit("/", 1)[-1])


def make_spec(urls: list[str], auth: dict[str, str]) -> RemoteFileSpec:
    """Make ONE spec for all part URLs of one remote file."""
    by_name = {part_name(url): url for url in urls}
    # order_parts puts the names in archive order: .001, .002 ... or .z01, ... and .zip last.
    # It raises ValueError if the names are not exactly one complete set.
    ordered = order_parts(list(by_name))
    parts, versions = [], []
    for name in ordered:
        url = by_name[name]
        response = httpx.head(url, headers=auth, follow_redirects=True)  # HEAD with the same auth
        response.raise_for_status()
        parts.append(Part(url, int(response.headers["Content-Length"])))
        modified = response.headers.get("Last-Modified")
        versions.append(int(parsedate_to_datetime(modified).timestamp()) if modified else 1)
    return RemoteFileSpec(
        id=hashlib.sha256("\n".join(p.ref for p in parts).encode()).hexdigest(),
        version=max(versions),  # the newest part gives the version
        parts=tuple(parts),
        size_in_bytes=sum(p.size for p in parts),
    )


def show_event(event) -> None:
    """The callback. The library calls it on a thread of its own."""
    if not isinstance(event, Downloading):
        print("  event:", event)


def show_remote_file(rfs: RemoteFileSystem, urls: list[str], auth: dict[str, str]) -> None:
    spec = make_spec(urls, auth)
    print(f"\n== {len(spec.parts)} parts, in this order:")
    for part in spec.parts:
        print(f"   {part.name} ({part.size} bytes)")
    with rfs.open(spec, on_event=show_event) as handle:
        outcome = handle.wait()
        print(f"  outcome: completed={outcome.completed}, why={outcome.why!r}")
        leaves = [e.path for e in handle.events() if isinstance(e, EntryAdded)]
        print("  leaves:")
        for path in leaves:
            print("   ", path)
        nested = [p for p in leaves if p.startswith(NESTED + "/")]
        if not nested:
            print(f"  no leaf below {NESTED}")
            return
        for path in nested[:2]:
            lines = handle.read(path, timeout=30).decode().splitlines()
            print(f"  read {path}: {len(lines)} lines, first: {lines[0]!r}")
        with handle.materialize(nested[0]) as plain:  # a plain file, kept while the block lasts
            print(f"  plain copy: {plain.name}, {plain.stat().st_size} bytes")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--remote", nargs="+", action="append", required=True, metavar="URL",
                        help="the part URLs of one remote file; repeat for more remote files")
    parser.add_argument("--user", required=True)
    parser.add_argument("--password", default=os.environ.get("RFS_PASSWORD"))
    parser.add_argument("--key", default=os.environ.get("RFS_KEY"), help="the AES key, 32 bytes in hex")
    parser.add_argument("--cache", default="cache", type=Path, help="the cache folder")
    args = parser.parse_args()
    if args.password is None or args.key is None:
        parser.error("give --password and --key, or set RFS_PASSWORD and RFS_KEY")

    token = base64.b64encode(f"{args.user}:{args.password}".encode()).decode()
    auth = {"Authorization": f"Basic {token}"}
    fetcher = HttpFetcher(headers=lambda spec, part: auth)  # the header goes with each Range request
    with RemoteFileSystem(args.cache, fetcher, decryptor=AesGcmDecryptor(bytes.fromhex(args.key))) as rfs:
        for urls in args.remote:
            try:
                show_remote_file(rfs, urls, auth)
            except (RemoteFileSystemError, httpx.HTTPError, ValueError) as error:
                print(f"  error for {urls}: {error}")


if __name__ == "__main__":
    main()
