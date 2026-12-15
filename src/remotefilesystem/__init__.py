"""
Remote File System: a local registry of remote archives (see docs/INTENT.md)
"""

from .archives import (
    Decryption,
    FileDecryptor,
    RandomAccessDecryption,
    order_parts,
)
from .errors import (
    ArchiveError,
    DecryptError,
    DownloadFailed,
    FetchError,
    MissingPart,
    NotAnArchive,
    NotEnoughSpace,
    ReadTimeout,
    RemoteFileSystemError,
    WrongPassword,
)
from .spec import Part, RemoteFileSpec

__all__ = [
    "ArchiveError",
    "DecryptError",
    "Decryption",
    "DownloadFailed",
    "FetchError",
    "FileDecryptor",
    "MissingPart",
    "NotAnArchive",
    "NotEnoughSpace",
    "Part",
    "RandomAccessDecryption",
    "ReadTimeout",
    "RemoteFileSpec",
    "RemoteFileSystemError",
    "WrongPassword",
    "order_parts",
]
