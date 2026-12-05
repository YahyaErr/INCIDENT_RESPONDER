"""Shared httpx client factory with explicit timeouts."""

import httpx

from common.config import BaseServiceSettings


def make_client(settings: BaseServiceSettings, base_url: str = "") -> httpx.AsyncClient:
    read = settings.http_read_timeout
    timeout = httpx.Timeout(connect=settings.http_connect_timeout, read=read, write=read, pool=read)
    return httpx.AsyncClient(base_url=base_url, timeout=timeout)
