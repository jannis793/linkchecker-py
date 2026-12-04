from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Protocol
from urllib.parse import urlparse

import httpx

TRANSIENT_STATUS_CODES = frozenset({429, 502, 503, 504})


class HttpRequestOptions(Protocol):
    concurrency: int
    rate_limit: float
    retries: int
    retry_backoff: float
    retry_max_delay: float


class HttpRequester:
    """Apply concurrency, pacing, and retry policy to HTTP GET requests."""

    def __init__(self, client: httpx.AsyncClient, options: HttpRequestOptions) -> None:
        self.client = client
        self.options = options
        self._semaphore = asyncio.Semaphore(options.concurrency)
        self._pace_locks: dict[str, asyncio.Lock] = {}
        self._last_requests: dict[str, float] = {}

    async def get(self, url: str) -> httpx.Response:
        for attempt in range(self.options.retries + 1):
            try:
                async with self._semaphore:
                    await self._pace(url)
                    response = await self.client.get(url)
            except httpx.TransportError:
                if attempt >= self.options.retries:
                    raise
                await asyncio.sleep(self._retry_delay(None, attempt))
                continue
            if (
                response.status_code not in TRANSIENT_STATUS_CODES
                or attempt >= self.options.retries
            ):
                return response
            await asyncio.sleep(self._retry_delay(response, attempt))
        raise AssertionError("retry loop did not return")

    async def _pace(self, url: str) -> None:
        if self.options.rate_limit <= 0:
            return
        parsed = urlparse(url)
        host = (parsed.hostname or parsed.netloc).lower()
        lock = self._pace_locks.setdefault(host, asyncio.Lock())
        interval = 1 / self.options.rate_limit
        async with lock:
            now = asyncio.get_running_loop().time()
            wait_for = self._last_requests.get(host, 0.0) + interval - now
            if wait_for > 0:
                await asyncio.sleep(wait_for)
            self._last_requests[host] = asyncio.get_running_loop().time()

    def _retry_delay(self, response: httpx.Response | None, attempt: int) -> float:
        retry_after = response.headers.get("Retry-After") if response is not None else None
        if retry_after:
            delay: float | None
            try:
                delay = float(retry_after)
            except ValueError:
                try:
                    parsed = parsedate_to_datetime(retry_after)
                    if parsed.tzinfo is None:
                        parsed = parsed.replace(tzinfo=timezone.utc)
                    delay = (parsed - datetime.now(timezone.utc)).total_seconds()
                except (TypeError, ValueError, OverflowError):
                    delay = None
            if delay is not None:
                return max(0.0, min(delay, self.options.retry_max_delay))
        return min(self.options.retry_backoff * (2**attempt), self.options.retry_max_delay)
