"""Global token-bucket rate limiter and httpx transport wrapper."""

from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from typing import AsyncIterator, Optional

import httpx


class TokenBucketRateLimiter:
    """Async token-bucket limiter with signed token debt and concurrency cap.

    Ensures the caller never holds ``_lock`` while sleeping, so concurrent
    waiters reserve evenly spaced future slots instead of racing.
    """

    def __init__(
        self,
        rate: float = 2.0,
        burst: int = 2,
        max_concurrency: int = 1,
    ) -> None:
        if rate <= 0:
            raise ValueError("rate must be > 0")
        if burst < 1:
            raise ValueError("burst must be >= 1")
        if max_concurrency < 1:
            raise ValueError("max_concurrency must be >= 1")

        self.rate = float(rate)
        self.burst = int(burst)
        self.max_concurrency = int(max_concurrency)

        self._tokens = float(burst)
        self._last_refill = time.monotonic()
        self._lock = asyncio.Lock()
        self._semaphore = asyncio.Semaphore(self.max_concurrency)

        self._total_requests = 0
        self._total_throttled = 0
        self._total_wait_seconds = 0.0

    async def acquire(self) -> float:
        """Reserve one request slot and sleep if needed. Returns wait time (s)."""
        async with self._lock:
            now = time.monotonic()
            elapsed = max(0.0, now - self._last_refill)
            self._tokens = min(float(self.burst), self._tokens + elapsed * self.rate)
            self._last_refill = now
            self._tokens -= 1.0
            wait = max(0.0, -self._tokens / self.rate)
            self._total_requests += 1
            if wait > 0:
                self._total_throttled += 1
                self._total_wait_seconds += wait

        if wait > 0:
            await asyncio.sleep(wait)
        return wait

    @asynccontextmanager
    async def slot(self) -> AsyncIterator[None]:
        """Acquire both a concurrency slot and a rate-limit token."""
        async with self._semaphore:
            await self.acquire()
            yield

    def stats(self) -> dict:
        return {
            "max_rps": self.rate,
            "burst": self.burst,
            "max_concurrency": self.max_concurrency,
            "total_requests": self._total_requests,
            "total_throttled": self._total_throttled,
            "total_wait_seconds": round(self._total_wait_seconds, 3),
        }


class RateLimitedTransport(httpx.AsyncBaseTransport):
    """httpx async transport that funnels every HTTP call through a limiter."""

    def __init__(
        self,
        limiter: TokenBucketRateLimiter,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ) -> None:
        self._limiter = limiter
        self._transport = transport if transport is not None else httpx.AsyncHTTPTransport()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        async with self._limiter.slot():
            return await self._transport.handle_async_request(request)

    async def aclose(self) -> None:
        await self._transport.aclose()
