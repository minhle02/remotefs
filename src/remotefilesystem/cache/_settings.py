"""What can be set on the cache (R-RET-1, R-RET-3, R-LOCK-2)."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass


@dataclass(frozen=True)
class CacheSettings:
    """``plain_days`` and ``version_days``: how long unread plain copies and versions are kept.
    ``lock_timeout``: seconds to wait for the writer lock. ``touch_interval``: seconds before the
    same row's last access is written again. ``clock``: seconds since the epoch."""

    plain_days: float = 3
    version_days: float = 3
    lock_timeout: float = 1800
    touch_interval: float = 60
    clock: Callable[[], float] = time.time
