"""Shared httpx client factory: explicit timeouts, X-Request-ID propagation, client metrics."""

import time

import httpx

from common import metrics, tracing
from common.config import BaseServiceSettings


class InstrumentedClient(httpx.AsyncClient):
    def __init__(self, *, target: str, **kwargs) -> None:
        super().__init__(**kwargs)
        self.target = target

    async def send(self, request: httpx.Request, **kwargs) -> httpx.Response:
        trace_id = tracing.trace_id_var.get()
        if trace_id:
            request.headers[tracing.TRACE_HEADER] = trace_id
        status = "error"
        start = time.perf_counter()
        try:
            response = await super().send(request, **kwargs)
            status = str(response.status_code)
            return response
        except httpx.TimeoutException:
            status = "timeout"
            raise
        finally:
            metrics.CLIENT_REQUESTS.labels(metrics.SERVICE, self.target, status).inc()
            metrics.CLIENT_DURATION.labels(metrics.SERVICE, self.target).observe(
                time.perf_counter() - start
            )


def make_client(
    settings: BaseServiceSettings, target: str, base_url: str = ""
) -> InstrumentedClient:
    """`target` is the called service's name; it becomes the metrics `target` label."""
    read = settings.http_read_timeout
    timeout = httpx.Timeout(connect=settings.http_connect_timeout, read=read, write=read, pool=read)
    return InstrumentedClient(target=target, base_url=base_url, timeout=timeout)
