"""
Dependency Injection for the whole package, responsbile for creating / getting dependencies
"""

from ._httpx import get_async_httpx_client
from ._logger import get_logger

__all__ : list = [
    "get_async_httpx_client",
    "get_logger",
]