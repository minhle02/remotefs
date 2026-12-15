from dataclasses import asdict, dataclass
from functools import cache

import httpx


@dataclass
class DefaultConfig:
    pass

@cache
def get_async_httpx_client(config : dict | None = None) -> httpx.AsyncClient:
    if config is None:
        config = asdict(DefaultConfig())
    client = httpx.AsyncClient(**config)
    return client
