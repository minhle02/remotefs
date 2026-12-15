"""Measure one remote file through the whole pipeline (INTENT section 6.1, phase 06).

    uv run scripts/bench/measure.py --part URL [--part URL ...] [--header 'Authorization: ...']
                                    [--cache DIR] [--include GLOB ...] [--key HEX] [--workers N]
    uv run scripts/bench/measure.py --fixture bugreport-7z-split --rate 5MB --total-rate 20MB

It opens the remote file with ``RemoteFileSystem`` and prints one Markdown block: the download rate (M1),
the first leaf (M2), the tail after the last chunk (M3), the peak memory (M4) and the store size (M5).
"""

from __future__ import annotations

import argparse
import ctypes
import datetime
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path

import httpx

MOCK_SERVER_DIR = Path(__file__).resolve().parents[1] / "mock-server"
sys.path.insert(0, str(MOCK_SERVER_DIR))

from remotefilesystem import (  # noqa: E402
    Completed,
    Decryption,
    DownloadSettings,
    Downloading,
    EntryCompleted,
    Event,
    Failed,
    FileDecryptor,
    HttpFetcher,
    Part,
    RemoteFileSpec,
    RemoteFileSystem,
    Settings,
)
from remotefilesystem.archives import order_parts  # noqa: E402
from remotefilesystem.cache import RemoteCache, remote_folder_name  # noqa: E402

MB = 1_000_000
MiB = 2**20
TARGET_RATE = 18 * MB       # M1: bytes/s
TARGET_TAIL = 10.0          # M3: seconds
TARGET_MEMORY = 300 * MiB   # M4: bytes
SAMPLE_EVERY = 0.2          # seconds


# --- peak memory ---------------------------------------------------------------------------

def peak_memory() -> int:
    """The peak resident memory of this process so far, in bytes. No new dependency."""
    if sys.platform == "win32":
        return _peak_memory_windows()
    import resource
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak if sys.platform == "darwin" else peak * 1024      # macOS: bytes; Linux: KiB


def _peak_memory_windows() -> int:
    from ctypes import wintypes

    class Counters(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t), ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t)]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
    psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
    counters = Counters()
    counters.cb = ctypes.sizeof(Counters)
    if not psapi.GetProcessMemoryInfo(kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
        raise ctypes.WinError(ctypes.get_last_error())
    return int(counters.PeakWorkingSetSize)


class Sampler(threading.Thread):
    """Reads the peak memory every 0.2 s, and once more on ``stop``."""

    def __init__(self, read: Callable[[], int] = peak_memory) -> None:
        super().__init__(name="measure-sampler", daemon=True)
        self._read = read
        self._stop_event = threading.Event()
        self.start_value = read()
        self.peak = self.start_value

    def run(self) -> None:
        while not self._stop_event.wait(SAMPLE_EVERY):
            self.peak = max(self.peak, self._read())

    def stop(self) -> int:
        """The growth of the peak since the start, in bytes."""
        self._stop_event.set()
        self.join()
        self.peak = max(self.peak, self._read())
        return self.peak - self.start_value


# --- what the events say ---------------------------------------------------------------------

class Timeline:
    """The time of the events M1 to M3 need, from the call of ``open``."""

    def __init__(self) -> None:
        self.start = time.monotonic()
        self.last_download: float | None = None
        self.bytes_total = 0
        self.first_leaf: float | None = None
        self.completed: float | None = None
        self.failed: str | None = None
        self.leaves = 0

    def __call__(self, event: Event) -> None:
        now = time.monotonic() - self.start
        if isinstance(event, Downloading):
            self.last_download, self.bytes_total = now, event.bytes_total
        elif isinstance(event, EntryCompleted):
            self.leaves += 1
            if self.first_leaf is None:
                self.first_leaf = now
        elif isinstance(event, Completed):
            self.completed = now
        elif isinstance(event, Failed):
            self.failed = event.why


# --- the remote file -------------------------------------------------------------------------

def parse_rate(text: str) -> float:
    """``"5MB"``, ``"20MB"`` or ``"0"``: bytes per second."""
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(|B|KB|MB|GB|KiB|MiB|GiB)", text.strip())
    if not match:
        raise argparse.ArgumentTypeError(f"not a rate: {text!r}")
    unit = {"": MB, "B": 1, "KB": 1000, "MB": MB, "GB": 1000 * MB,
            "KiB": 2**10, "MiB": 2**20, "GiB": 2**30}[match[2]]
    return float(match[1]) * unit


def parse_header(text: str) -> tuple[str, str]:
    name, separator, value = text.partition(":")
    if not separator or not name.strip():
        raise argparse.ArgumentTypeError(f"a header looks like 'Name: value', not {text!r}")
    return name.strip(), value.strip()


def spec_from_urls(urls: list[str], headers: dict[str, str], include: list[str]) -> RemoteFileSpec:
    """HEAD each part for its size, put the parts in archive order, make one spec."""
    sizes: dict[str, int] = {}
    with httpx.Client(follow_redirects=True, headers=headers, timeout=60) as client:
        for url in urls:
            response = client.head(url)
            response.raise_for_status()
            if "content-length" not in response.headers:
                raise SystemExit("a part has no Content-Length in its HEAD answer")
            sizes[url] = int(response.headers["content-length"])
    if len(urls) == 1:
        ordered = urls
    else:
        parts = [Part(url, sizes[url]) for url in urls]
        names = order_parts([str(p.name) for p in parts])
        by_name = {p.name: p.ref for p in parts}
        ordered = [by_name[name] for name in names]
    parts_in_order = tuple(Part(url, sizes[url]) for url in ordered)
    return RemoteFileSpec(id="measure", version=1, parts=parts_in_order,
                          size_in_bytes=sum(sizes.values()),
                          include=tuple(include) if include else ("**",))


class GcmDecryptor(FileDecryptor):
    """``.enc`` files as ``nonce (12) | AES-256-GCM ciphertext | tag (16)``: the format of the test fixtures.

    A real bug report may use another scheme; then write your own ``FileDecryptor`` here.
    """

    def __init__(self, key: bytes) -> None:
        self._key = key

    def plain_name(self, name: str) -> str | None:
        return name[:-4] if name.endswith(".enc") else None

    def decryption(self, spec: RemoteFileSpec, path: str) -> Decryption:
        from Cryptodome.Cipher import AES

        key = self._key

        class Stream(Decryption):
            def __init__(self) -> None:
                self.buffer = b""
                self.cipher = None

            def update(self, data: bytes) -> bytes:
                self.buffer += data
                if self.cipher is None:
                    if len(self.buffer) < 12:
                        return b""
                    self.cipher = AES.new(key, AES.MODE_GCM, nonce=self.buffer[:12])
                    self.buffer = self.buffer[12:]
                ready = self.buffer[:-16]
                self.buffer = self.buffer[len(ready):]
                return bytes(self.cipher.decrypt(ready)) if ready else b""

            def finish(self) -> bytes:
                if self.cipher is None or len(self.buffer) != 16:
                    raise ValueError("cut short")
                self.cipher.verify(self.buffer)
                return b""

        return Stream()


# --- the run ---------------------------------------------------------------------------------

def run(spec: RemoteFileSpec, headers: dict[str, str], cache: Path, workers: int,
        decryptor: FileDecryptor | None) -> tuple[Timeline, int, tuple[int, int]]:
    """Build the version once. Returns the timeline, the memory growth and (leaf bytes, stored bytes)."""
    fetcher = HttpFetcher(headers=lambda s, p: headers)
    settings = Settings(download=DownloadSettings(workers=workers))
    timeline = Timeline()
    with RemoteFileSystem(cache, fetcher, decryptor=decryptor, settings=settings) as rfs:
        sampler = Sampler()
        sampler.start()
        timeline.start = time.monotonic()
        handle = rfs.open(spec, on_event=timeline)
        outcome = handle.wait()
        handle.close()
        growth = sampler.stop()
        if not outcome.completed:
            timeline.failed = outcome.why or "failed"
    remote = RemoteCache(cache / remote_folder_name(spec))
    try:
        rows = [row for row in remote.entries(spec.version) if row.state == "complete"]
    finally:
        remote.close()
    return timeline, growth, (sum(r.size or 0 for r in rows), sum(r.stored_size or 0 for r in rows))


def verdict(ok: bool) -> str:
    return "pass" if ok else "FAIL"


def report(spec: RemoteFileSpec, kind: str, timeline: Timeline, growth: int, sizes: tuple[int, int],
           workers: int, note: str, fixture: bool = False) -> str:
    """The Markdown block of the run."""
    seconds = timeline.last_download or 0.0
    rate = timeline.bytes_total / seconds if seconds > 0 else 0.0
    tail = (timeline.completed - timeline.last_download
            if timeline.completed is not None and timeline.last_download is not None else float("nan"))
    first = f"{timeline.first_leaf:.2f} s" if timeline.first_leaf is not None else "no leaf"
    lines = [
        f"- Date: {datetime.datetime.now().astimezone().strftime('%Y-%m-%d %H:%M %Z')}",
        f"- Machine: {platform.platform()}, {platform.machine()}, {os.cpu_count()} CPUs",
        f"- Python: {platform.python_version()} ({platform.python_implementation()})",
        f"- Remote file: {kind}, {len(spec.parts)} part(s), {spec.size_in_bytes / MiB:,.1f} MiB",
        f"- Download workers: {workers}" + (f"; {note}" if note else ""),
        f"- Leaves stored: {timeline.leaves}",
        "",
        "| # | Measure | Result | Target | Verdict |",
        "|---|---|---|---|---|",
        f"| M1 | Download rate | {rate / MB:.1f} MB/s ({timeline.bytes_total / MiB:,.1f} MiB in {seconds:.1f} s) "
        f"| >= {TARGET_RATE // MB} MB/s on the real network | "
        f"{'n/a (the mock server sets the speed)' if fixture else verdict(rate >= TARGET_RATE)} |",
        f"| M2 | First leaf | {first} | recorded | n/a |",
        f"| M3 | Tail after the last chunk | {tail:.1f} s | <= {TARGET_TAIL:.0f} s | {verdict(tail <= TARGET_TAIL)} |",
        f"| M4 | Peak memory (growth of the peak RSS) | {growth / MiB:,.0f} MiB "
        f"| <= {TARGET_MEMORY // MiB} MiB | {verdict(growth <= TARGET_MEMORY)} |",
        f"| M5 | Store size | {sizes[1] / MiB:,.1f} MiB of .zst for {sizes[0] / MiB:,.1f} MiB of leaves "
        f"| recorded | n/a |",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--part", action="append", default=[], metavar="URL", help="a part URL; repeat for each part")
    parser.add_argument("--header", action="append", default=[], type=parse_header, metavar="'Name: value'",
                        help="a header for each request, such as Authorization")
    parser.add_argument("--cache", type=Path, help="a folder for the cache (default: a temporary one, deleted after)")
    parser.add_argument("--include", action="append", default=[], metavar="GLOB", help="an include pattern")
    parser.add_argument("--key", help="the file key, in hex, for .enc files in the fixture format")
    parser.add_argument("--workers", type=int, default=16, help="download workers (default 16)")
    parser.add_argument("--fixture", metavar="NAME", help="a generated remote file on a local mock server")
    parser.add_argument("--rate", type=parse_rate, default=5 * MB, help="fixture: bytes/s for each response (default 5MB)")
    parser.add_argument("--total-rate", type=parse_rate, default=20 * MB,
                        help="fixture: bytes/s for all responses (default 20MB)")
    parser.add_argument("--log-size", default="1MiB", help="fixture: the size of each log (default 1MiB)")
    args = parser.parse_args(argv)
    if bool(args.fixture) == bool(args.part):
        parser.error("give --fixture, or one or more --part")

    headers = dict(args.header)
    keep = args.cache is not None
    base = args.cache or Path(tempfile.mkdtemp(prefix="rfs-measure-"))
    base.mkdir(parents=True, exist_ok=True)
    cache = Path(tempfile.mkdtemp(prefix="run-", dir=base))
    server = None
    data_dir: Path | None = None
    try:
        decryptor: FileDecryptor | None = GcmDecryptor(bytes.fromhex(args.key)) if args.key else None
        if args.fixture:
            from mock_server import MockServer
            data_dir = Path(tempfile.mkdtemp(prefix="rfs-fixture-"))
            # In another process: generating the files would raise the peak memory of this one (M4).
            subprocess.run([sys.executable, str(MOCK_SERVER_DIR / "make_fixtures.py"), "--out", str(data_dir / "data"),
                            "--log-size", args.log_size], check=True, capture_output=True)
            manifest = json.loads((data_dir / "data" / "manifest.json").read_text("utf-8"))
            if decryptor is None:
                decryptor = GcmDecryptor(bytes.fromhex(manifest["file_key"]))
            entry = next((r for r in manifest["remote_files"] if r["name"] == args.fixture), None)
            if entry is None:
                parser.error("no such fixture; the names are: "
                             + ", ".join(r["name"] for r in manifest["remote_files"]))
            server = MockServer(data_dir / "data", rate=args.rate, total_rate=args.total_rate).start()
            spec = RemoteFileSpec(
                id=args.fixture, version=1, size_in_bytes=entry["size"], include=tuple(args.include) or ("**",),
                parts=tuple(Part(server.url + p["url"], p["size"], p["url"].rsplit("/", 1)[-1])
                            for p in entry["parts"]))
            kind = f"fixture {args.fixture}"
            note = (f"mock server shaped to {args.rate / MB:g} MB/s each, {args.total_rate / MB:g} MB/s together"
                    if args.rate or args.total_rate else "mock server, no speed limit")
        else:
            spec = spec_from_urls(args.part, headers, args.include)
            kind, note = "real remote file", ""
        timeline, growth, sizes = run(spec, headers, cache, args.workers, decryptor)
        print(report(spec, kind, timeline, growth, sizes, args.workers, note, fixture=bool(args.fixture)))
        if timeline.failed is not None:
            print(f"\nThe build did not complete: {timeline.failed}", file=sys.stderr)
            return 1
        return 0
    finally:
        if server is not None:
            server.stop()
        if data_dir is not None:
            shutil.rmtree(data_dir, ignore_errors=True)
        if not keep:
            shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
