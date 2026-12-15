"""
Remote File System: a local registry of remote archives (see docs/INTENT.md)
"""

from .archives import (
    Decryption,
    FileDecryptor,
    RandomAccessDecryption,
    order_parts,
)
from .cache import CacheSettings
from .errors import (
    ArchiveError,
    Busy,
    Cancelled,
    DecryptError,
    DownloadFailed,
    FetchError,
    MissingPart,
    NotAnArchive,
    NotEnoughSpace,
    ReadTimeout,
    RemoteFileSystemError,
    UnsafePath,
    WrongPassword,
)
from .events import EntryAdded, EntryCompleted, EntryFailed, PartFailed, TranscodeEvent
from .spec import Part, RemoteFileSpec
from .transcode import TranscodeSettings

__all__ = [
    "ArchiveError",
    "Busy",
    "CacheSettings",
    "Cancelled",
    "DecryptError",
    "Decryption",
    "DownloadFailed",
    "EntryAdded",
    "EntryCompleted",
    "EntryFailed",
    "FetchError",
    "FileDecryptor",
    "MissingPart",
    "NotAnArchive",
    "NotEnoughSpace",
    "Part",
    "PartFailed",
    "RandomAccessDecryption",
    "ReadTimeout",
    "RemoteFileSpec",
    "RemoteFileSystemError",
    "TranscodeEvent",
    "TranscodeSettings",
    "UnsafePath",
    "WrongPassword",
    "order_parts",
]
