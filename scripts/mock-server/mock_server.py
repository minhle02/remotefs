"""Mock HTTP file server for the Remote File System tests.

Serves a folder (by default the one make_fixtures.py writes) with HTTP Range
requests, at a limited speed, and with faults injected on purpose: 503s,
connections dropped partway through a body, and latency.

    uv run scripts/mock-server/mock_server.py --port 8765 --fail-rate 0.05

In pytest, run it in the test's process:

    with MockServer(root, rate=0, total_rate=0) as server:
        httpx.get(server.url + "/plain-log/app.log", headers={"Range": "bytes=0-99"})
        server.settings.drop_rate = 0.5      # change the faults while it runs
        server.stats.snapshot()              # what was served
        server.replace_file("plain-log/app.log", b"new bytes")   # a file that changes under it
        with server.hold("plain-log/app.log", first=1000) as hold:   # requests for byte 1000 on wait...
            hold.wait_hit(5)                 # ...until one has come, and then
        # the ``with`` ends: the held requests go on

Endpoints:
    GET, HEAD /<path>     the file; the query string is ignored (like a signed URL)
    GET  /_stats          requests served so far
    POST /_stats/reset
    GET, PUT /_settings   the speed and faults; PUT takes a JSON object of fields

Validators: each answer has an ``ETag`` and a ``Last-Modified``. ``etag`` in the settings is
``"strong"``, ``"weak"`` or ``"none"``; ``last_modified`` False leaves the header out. A request with
``If-Range`` that does not match gets the whole file, as RFC 9110 says.
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Callable
import email.utils
import logging
import os
import random
import re
import threading
import time
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import AsyncIterator

import uvicorn
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

DEFAULT_ROOT = Path(__file__).parent / "data"
MB = 1_000_000


@dataclass
class Settings:
    """Speed and faults. Fields may be changed while the server runs."""
    rate: float = 5 * MB          # bytes/s for each response; 0: no limit
    total_rate: float = 20 * MB   # bytes/s for all responses together; 0: no limit
    latency: float = 0.0          # seconds before each response
    fail_rate: float = 0.0        # chance that a file request gets a 503
    drop_rate: float = 0.0        # chance that a body stops partway and the connection closes
    token: str | None = None      # if set, requests need "Authorization: Bearer <token>"
    block_size: int = 64 * 1024   # bytes written at a time
    etag: str = "strong"          # "strong", "weak" (W/"..."), or "none": no ETag header
    last_modified: bool = True    # False: no Last-Modified header


class Hold:
    """Requests for a range of a file wait, before the first byte of their body, until ``release``.

    A request is held if its path is ``path`` and its range overlaps ``first`` to ``last``
    (``last`` None: to the end of the file). Made by ``MockServer.hold``; also a context manager.
    """

    def __init__(self, path: str, first: int = 0, last: int | None = None) -> None:
        self.path = "/" + path.lstrip("/")
        self.first, self.last = first, last
        self._released = threading.Event()
        self._hit = threading.Event()
        self.hits = 0

    def matches(self, path: str, first: int, last: int) -> bool:
        return (path == self.path and last >= self.first
                and (self.last is None or first <= self.last))

    @property
    def released(self) -> bool:
        return self._released.is_set()

    def release(self) -> None:
        """Let the held requests, and later ones, go."""
        self._released.set()

    def wait_hit(self, timeout: float) -> bool:
        """Wait until a request is held. False if none came in ``timeout`` seconds."""
        return self._hit.wait(timeout)

    def _arrive(self) -> None:
        self.hits += 1
        self._hit.set()

    def __enter__(self) -> Hold:
        return self

    def __exit__(self, *_) -> None:
        self.release()


class Stats:
    """A record of each file request, safe to read from another thread."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._requests: list[dict] = []

    def add(self, record: dict) -> dict:
        with self._lock:
            self._requests.append(record)
        return record

    def reset(self) -> None:
        with self._lock:
            self._requests.clear()

    def snapshot(self) -> dict:
        with self._lock:
            requests = [dict(r) for r in self._requests]
        return {
            "requests": requests,
            "bytes_sent": sum(r["bytes_sent"] for r in requests),
            "by_status": {s: sum(r["status"] == s for r in requests)
                          for s in sorted({r["status"] for r in requests})},
        }


class TokenBucket:
    """Limits bytes per second. A take that overdraws waits until the debt is paid."""

    def __init__(self, rate_of: Callable[[], float]) -> None:
        self._rate_of = rate_of           # read each time, so a change applies at once
        self._tokens = 0.0
        self._time = time.monotonic()
        self._lock = asyncio.Lock()

    async def take(self, count: int) -> None:
        rate = self._rate_of()
        if rate <= 0:
            return
        async with self._lock:
            now = time.monotonic()
            burst = rate / 10             # at most 100 ms of bytes saved up
            self._tokens = min(burst, self._tokens + (now - self._time) * rate) - count
            self._time = now
            if self._tokens < 0:
                await asyncio.sleep(-self._tokens / rate)


class DroppedConnection(Exception):
    """Raised inside a body on purpose, so the server closes the connection."""


class _HideDropped(logging.Filter):
    """Keeps the traceback of a DroppedConnection out of uvicorn's log."""

    def filter(self, record: logging.LogRecord) -> bool:
        return not (record.exc_info and _is_dropped(record.exc_info[1]))


def _is_dropped(error: BaseException | None) -> bool:
    if error is None:
        return False
    if isinstance(error, DroppedConnection):
        return True
    if isinstance(error, BaseExceptionGroup):
        return any(_is_dropped(e) for e in error.exceptions)
    return _is_dropped(error.__cause__ or error.__context__)


logging.getLogger("uvicorn.error").addFilter(_HideDropped())

_RANGE = re.compile(r"bytes=(\d*)-(\d*)")


def parse_range(header: str | None, size: int) -> tuple[int, int] | None:
    """The first and last byte a Range header asks for, or None to send the whole file.

    A header that is malformed or has several ranges is ignored, as RFC 9110
    allows. Raises ValueError for a range that is out of bounds (416).
    """
    if not header:
        return None
    match = _RANGE.fullmatch(header.strip())
    if not match or (not match[1] and not match[2]):
        return None
    if not match[1]:                       # bytes=-n: the last n bytes
        count = int(match[2])
        if count == 0 or size == 0:
            raise ValueError
        return max(0, size - count), size - 1
    first = int(match[1])
    last = int(match[2]) if match[2] else size - 1
    if first >= size or first > last:
        raise ValueError
    return first, min(last, size - 1)


def create_app(root: Path, settings: Settings | None = None, stats: Stats | None = None,
               seed: int | None = None) -> FastAPI:
    """The FastAPI app. ``seed`` makes the injected faults repeat from run to run."""
    root = Path(root).resolve()
    settings = settings or Settings()
    stats = stats or Stats()
    rng = random.Random(seed)
    app = FastAPI(title="Remote File System mock server", docs_url="/_docs", redoc_url=None)
    app.state.settings, app.state.stats = settings, stats
    buckets: dict[str, TokenBucket] = {}   # made in the server's event loop
    generations: dict[Path, int] = {}      # how often ``replace_file`` changed a file
    holds: list[Hold] = []                 # added and removed from the test's thread; read here
    app.state.root, app.state.generations, app.state.holds = root, generations, holds

    def total_bucket() -> TokenBucket:
        if "total" not in buckets:
            buckets["total"] = TokenBucket(lambda: settings.total_rate)
        return buckets["total"]

    @app.get("/_stats")
    def get_stats() -> dict:
        return stats.snapshot()

    @app.post("/_stats/reset")
    def reset_stats() -> dict:
        stats.reset()
        return {}

    @app.get("/_settings")
    def get_settings() -> dict:
        return asdict(settings)

    @app.put("/_settings")
    async def put_settings(request: Request) -> Response:
        changes = await request.json()
        known = {f.name for f in fields(Settings)}
        if not isinstance(changes, dict) or set(changes) - known:
            return JSONResponse({"error": f"fields are {sorted(known)}"}, status_code=400)
        for name, value in changes.items():
            setattr(settings, name, value)
        return JSONResponse(asdict(settings))

    @app.api_route("/{path:path}", methods=["GET", "HEAD"])
    async def serve(path: str, request: Request) -> Response:
        record = stats.add({"method": request.method, "path": "/" + path,
                            "range": request.headers.get("range"),
                            "if_range": request.headers.get("if-range"), "status": 0,
                            "first": None, "last": None, "bytes_sent": 0, "dropped": False})

        def reply(status: int, headers: dict | None = None) -> Response:
            record["status"] = status
            return Response(status_code=status, headers=headers)

        if settings.latency:
            await asyncio.sleep(settings.latency)
        if settings.token and request.headers.get("authorization") != f"Bearer {settings.token}":
            return reply(401, {"WWW-Authenticate": "Bearer"})
        file = (root / path).resolve()
        if not file.is_relative_to(root) or not file.is_file():
            return reply(404)
        if rng.random() < settings.fail_rate:
            return reply(503, {"Retry-After": "0"})

        info = file.stat()
        size = info.st_size
        etag = f'"{size:x}-{info.st_mtime_ns:x}-{generations.get(file, 0):x}"'
        modified = email.utils.formatdate(info.st_mtime, usegmt=True)
        headers = {"Accept-Ranges": "bytes"}
        matching = []                      # what ``If-Range`` may hold; a weak ETag never matches
        if settings.etag != "none":
            headers["ETag"] = f"W/{etag}" if settings.etag == "weak" else etag
        if settings.etag == "strong":
            matching.append(etag)
        if settings.last_modified:
            headers["Last-Modified"] = modified
            matching.append(modified)

        if_range = request.headers.get("if-range")
        range_header = request.headers.get("range")
        if if_range and if_range not in matching:
            range_header = None            # the file changed: send all of it
        try:
            wanted = parse_range(range_header, size)
        except ValueError:
            return reply(416, {**headers, "Content-Range": f"bytes */{size}"})

        first, last = wanted if wanted else (0, size - 1)
        length = last - first + 1 if size else 0
        status = 206 if wanted else 200
        headers["Content-Length"] = str(length)
        if wanted:
            headers["Content-Range"] = f"bytes {first}-{last}/{size}"
        record.update(first=first, last=last)
        if request.method == "HEAD":
            return reply(status, headers)

        for hold in list(holds):
            if not hold.released and hold.matches("/" + path, first, last):
                hold._arrive()
                while not hold.released:
                    await asyncio.sleep(0.01)
        drop_at = rng.randrange(length) if length and rng.random() < settings.drop_rate else None
        record["status"] = status
        return StreamingResponse(_body(file, first, length, drop_at, record),
                                 status_code=status, headers=headers,
                                 media_type="application/octet-stream")

    async def _body(file: Path, first: int, length: int, drop_at: int | None,
                    record: dict) -> AsyncIterator[bytes]:
        own = TokenBucket(lambda: settings.rate)
        total = total_bucket()
        end = drop_at if drop_at is not None else length
        with file.open("rb") as handle:
            handle.seek(first)
            sent = 0
            while sent < end:
                data = handle.read(min(settings.block_size, end - sent))
                await own.take(len(data))
                await total.take(len(data))
                yield data
                sent += len(data)
                record["bytes_sent"] = sent
        if drop_at is not None:
            record["dropped"] = True
            raise DroppedConnection(f"dropped after {drop_at} of {length} bytes")

    return app


class MockServer:
    """Runs the app with uvicorn in a background thread, on a free port.

    ``url`` is set once the server is listening. Settings can be changed through
    ``server.settings`` while it runs; ``server.stats`` records what was served.
    """

    def __init__(self, root: Path = DEFAULT_ROOT, host: str = "127.0.0.1", port: int = 0,
                 seed: int | None = None, **settings) -> None:
        self.settings = Settings(**settings)
        self.stats = Stats()
        self.root = Path(root).resolve()
        self.app = create_app(root, self.settings, self.stats, seed)
        self._server = uvicorn.Server(uvicorn.Config(
            self.app, host=host, port=port, log_level="warning", lifespan="off"))
        self._thread: threading.Thread | None = None
        self.url = ""

    def start(self) -> MockServer:
        self._thread = threading.Thread(target=self._server.run, name="mock-server", daemon=True)
        self._thread.start()
        deadline = time.monotonic() + 10
        while not self._server.started:
            if not self._thread.is_alive() or time.monotonic() > deadline:
                raise RuntimeError("the mock server did not start")
            time.sleep(0.01)
        host, port = self._server.servers[0].sockets[0].getsockname()[:2]
        self.url = f"http://{host}:{port}"
        return self

    def replace_file(self, relative: str, data: bytes) -> None:
        """Change a served file: its bytes, its ETag and its Last-Modified, whatever the clock says."""
        file = (self.root / relative).resolve()
        if not file.is_relative_to(self.root):
            raise ValueError("the path leaves the folder")
        old = file.stat().st_mtime_ns if file.exists() else time.time_ns()
        temporary = file.with_name(file.name + ".replace")
        temporary.write_bytes(data)
        os.utime(temporary, ns=(old + 10_000_000_000, old + 10_000_000_000))   # 10 s on: a new HTTP date
        os.replace(temporary, file)
        generations = self.app.state.generations
        generations[file] = generations.get(file, 0) + 1

    def hold(self, relative: str, first: int = 0, last: int | None = None) -> Hold:
        """Make requests for bytes ``first`` to ``last`` of a file wait until ``Hold.release``."""
        hold = Hold(relative, first, last)
        self.app.state.holds.append(hold)
        return hold

    def stop(self) -> None:
        for hold in self.app.state.holds:
            hold.release()
        if self._thread:
            self._server.should_exit = True
            self._thread.join(timeout=10)
            self._thread = None

    def __enter__(self) -> MockServer:
        return self.start()

    def __exit__(self, *_) -> None:
        self.stop()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT,
                        help="folder to serve (default: make_fixtures.py's data/)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--rate", type=float, default=5,
                        help="MB/s for each response, 0 for no limit (default 5)")
    parser.add_argument("--total-rate", type=float, default=20,
                        help="MB/s for all responses together, 0 for no limit (default 20)")
    parser.add_argument("--latency", type=float, default=0, help="seconds before each response")
    parser.add_argument("--fail-rate", type=float, default=0, help="chance of a 503, 0 to 1")
    parser.add_argument("--drop-rate", type=float, default=0,
                        help="chance of closing the connection partway through a body, 0 to 1")
    parser.add_argument("--token", help="require 'Authorization: Bearer <token>'")
    parser.add_argument("--seed", type=int, help="repeat the same faults from run to run")
    args = parser.parse_args()
    if not args.root.is_dir():
        parser.error(f"{args.root} is not a folder; run make_fixtures.py first")

    settings = Settings(rate=args.rate * MB, total_rate=args.total_rate * MB,
                        latency=args.latency, fail_rate=args.fail_rate,
                        drop_rate=args.drop_rate, token=args.token)
    app = create_app(args.root, settings, seed=args.seed)
    print(f"serving {args.root.resolve()} at http://{args.host}:{args.port}")
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
