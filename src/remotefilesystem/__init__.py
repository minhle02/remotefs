"""
Remote File System: a local registry of remote archives (see docs/INTENT.md)
"""

from .errors import (
    DownloadFailed,
    FetchError,
    NotEnoughSpace,
    ReadTimeout,
    RemoteFileSystemError,
)
from .spec import Part, RemoteFileSpec

__all__ = [
    "DownloadFailed",
    "FetchError",
    "NotEnoughSpace",
    "Part",
    "ReadTimeout",
    "RemoteFileSpec",
    "RemoteFileSystemError",
]
