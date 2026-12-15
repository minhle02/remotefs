"""What can be set on a ``RemoteFileSystem`` (R-API-1)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from .cache import CacheSettings
from .download import DownloadSettings
from .transcode import TranscodeSettings


@dataclass(frozen=True)
class Settings:
    """``max_builds``: remote files built at once; the others wait their turn.
    ``older_spec``: a spec older than a complete version of the cache is served by the newer
    version (``"serve_newer"``) or refused with ``StaleSpec`` (``"error"``).
    ``sweep_interval``: seconds between the retention sweeps that ``open`` starts."""

    download: DownloadSettings = DownloadSettings()
    transcode: TranscodeSettings = TranscodeSettings()
    cache: CacheSettings = CacheSettings()
    max_builds: int = 2
    older_spec: Literal["serve_newer", "error"] = "serve_newer"
    sweep_interval: float = 3600

    def __post_init__(self) -> None:
        if self.max_builds < 1:
            raise ValueError("max_builds must be at least 1")
        if self.older_spec not in ("serve_newer", "error"):
            raise ValueError(f"older_spec is 'serve_newer' or 'error', not {self.older_spec!r}")
