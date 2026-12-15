from typing import Any

import httpx


def get_async_httpx_client(**options: Any) -> httpx.AsyncClient:
    """
    A new client. Not cached: an AsyncClient belongs to the event loop it first
    runs in, so one client cannot be shared across loops (or tests).
    """
    return httpx.AsyncClient(**options)
