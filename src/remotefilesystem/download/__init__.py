"""
Downloading a remote file into chunk files, and reading it while it downloads (phase 01)
"""

from ._chunkfile import ChunkFile
from ._downloader import Downloader, DownloadSettings
from ._fetcher import Fetcher, HttpFetcher
from ._plan import Chunk, ChunkPlan, PartRange
from ._session import DownloadSession
from ._store import ChunkStore

__all__ = [
    "Chunk",
    "ChunkFile",
    "ChunkPlan",
    "ChunkStore",
    "DownloadSession",
    "DownloadSettings",
    "Downloader",
    "Fetcher",
    "HttpFetcher",
    "PartRange",
]
