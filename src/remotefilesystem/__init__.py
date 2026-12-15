"""
Remote File System: a local registry of remote archives (see docs/INTENT.md)
"""

from ._build import Outcome, Status
from ._handle import Handle, LeafStream
from ._rfs import RemoteFileSystem
from ._settings import Settings
from .archives import (
    Ciphertext,
    Decryption,
    FileDecryptor,
    RandomAccessDecryption,
    order_parts,
)
from .cache import CacheSettings
from .download import DownloadSettings, Fetcher, HttpFetcher
from .errors import (
    ArchiveError,
    Busy,
    Cancelled,
    Closed,
    DecryptError,
    DownloadFailed,
    EntryNotFound,
    EntryUnavailable,
    FetchError,
    LeafDamaged,
    LeafTimeout,
    MissingPart,
    NotAnArchive,
    NotEnoughSpace,
    ReadTimeout,
    RemoteChanged,
    RemoteFileSystemError,
    StaleSpec,
    UnsafePath,
    WrongPassword,
)
from .events import (
    Completed,
    Downloading,
    EntryAdded,
    EntryCompleted,
    EntryFailed,
    Event,
    Failed,
    PartFailed,
    TranscodeEvent,
)
from .spec import Part, RemoteFileSpec
from .transcode import TranscodeSettings

__all__ = [
    "ArchiveError",
    "Busy",
    "CacheSettings",
    "Cancelled",
    "Ciphertext",
    "Closed",
    "Completed",
    "DecryptError",
    "Decryption",
    "DownloadFailed",
    "Downloading",
    "DownloadSettings",
    "EntryAdded",
    "EntryCompleted",
    "EntryFailed",
    "EntryNotFound",
    "EntryUnavailable",
    "Event",
    "Failed",
    "Fetcher",
    "FetchError",
    "FileDecryptor",
    "Handle",
    "HttpFetcher",
    "LeafDamaged",
    "LeafStream",
    "LeafTimeout",
    "MissingPart",
    "NotAnArchive",
    "NotEnoughSpace",
    "order_parts",
    "Outcome",
    "Part",
    "PartFailed",
    "RandomAccessDecryption",
    "ReadTimeout",
    "RemoteChanged",
    "RemoteFileSpec",
    "RemoteFileSystem",
    "RemoteFileSystemError",
    "Settings",
    "StaleSpec",
    "Status",
    "TranscodeEvent",
    "TranscodeSettings",
    "UnsafePath",
    "WrongPassword",
]
