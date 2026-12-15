"""Example client: read AES-GCM encrypted remote files behind HTTP Basic auth.

Usage: uv run src/main.py URL [URL ...] --user NAME --key HEX [--cache DIR]
The server must support HTTP Range requests (206 responses).
The password comes from --password or from the environment variable RFS_PASSWORD.
The key comes from --key or from the environment variable RFS_KEY.

File format: 12-byte nonce, then the ciphertext, then a 16-byte tag.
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
    EntryAdded,
    EntryFailed,
    FileDecryptor,
    HttpFetcher,
    Part,
    PartFailed,
    RandomAccessDecryption,
    RemoteFileSpec,
    RemoteFileSystem,
    RemoteFileSystemError,
)

NONCE = 12
TAG = 16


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
        # This data is not verified. The stream decryption checks the tag later.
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


def make_spec(url: str, auth: dict[str, str]) -> RemoteFileSpec:
    """Use a HEAD request, with the same auth, to get the size and the date."""
    response = httpx.head(url, headers=auth, follow_redirects=True)
    response.raise_for_status()
    size = int(response.headers["Content-Length"])
    modified = response.headers.get("Last-Modified")
    version = int(parsedate_to_datetime(modified).timestamp()) if modified else 1
    return RemoteFileSpec(
        id=hashlib.sha256(url.encode()).hexdigest(),
        version=version,
        parts=(Part(url, size),),
        size_in_bytes=size,
    )


def show_remote_file(rfs: RemoteFileSystem, url: str, auth: dict[str, str]) -> None:
    spec = make_spec(url, auth)
    print(f"\n== {url}  (size {spec.size_in_bytes})")
    with rfs.open(spec) as handle:
        outcome = handle.wait()
        events = list(handle.events())  # the whole story, from the start
        leaves = [e.path for e in events if isinstance(e, EntryAdded)]
        print(f"  outcome: completed={outcome.completed}, why={outcome.why!r}")
        print(f"  leaves: {leaves}")
        for event in events:
            if isinstance(event, (PartFailed, EntryFailed)):
                print("  failure event:", event)
        for path in leaves:
            try:
                data = handle.read(path, timeout=30)
            except RemoteFileSystemError as error:
                print(f"  cannot read {path}: {type(error).__name__}: {error}")
                continue
            print(f"  {path}: {data[:60]!r}{' ...' if len(data) > 60 else ''} ({len(data)} bytes)")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("urls", nargs="+", help="URLs of remote files (.zip, .7z.enc, .txt.enc, ...)")
    parser.add_argument("--user", required=True)
    parser.add_argument("--password", default=os.environ.get("RFS_PASSWORD"))
    parser.add_argument("--key", default=os.environ.get("RFS_KEY"), help="the AES key, 32 bytes in hex")
    parser.add_argument("--wrong-key", action="store_true", help="demo: change the key to show the failures")
    parser.add_argument("--cache", default="cache", type=Path, help="the cache folder")
    args = parser.parse_args()
    if args.password is None or args.key is None:
        parser.error("give --password and --key, or set RFS_PASSWORD and RFS_KEY")

    key = bytes.fromhex(args.key)
    if args.wrong_key:
        key = bytes([key[0] ^ 1]) + key[1:]
    token = base64.b64encode(f"{args.user}:{args.password}".encode()).decode()
    auth = {"Authorization": f"Basic {token}"}

    # The fetcher adds the header to each Range request.
    fetcher = HttpFetcher(headers=lambda spec, part: auth)
    with RemoteFileSystem(args.cache, fetcher, decryptor=AesGcmDecryptor(key)) as rfs:
        for url in args.urls:
            try:
                show_remote_file(rfs, url, auth)
            except (RemoteFileSystemError, httpx.HTTPError) as error:
                print(f"  error for {url}: {error}")


if __name__ == "__main__":
    main()
