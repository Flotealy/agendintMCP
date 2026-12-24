"""Tests for TokenBucketRateLimiter and RateLimitedTransport."""

from __future__ import annotations

import asyncio
import time

import httpx
import pytest

from agendint_mcp.rate_limiter import RateLimitedTransport, TokenBucketRateLimiter


async def test_burst_allows_immediate_requests_then_throttles():
    limiter = TokenBucketRateLimiter(rate=5.0, burst=2, max_concurrency=2)

    t0 = time.monotonic()
    waits = [await limiter.acquire() for _ in range(4)]
    elapsed = time.monotonic() - t0

    assert waits[0] == 0.0
    assert waits[1] == 0.0
    assert waits[2] >= 0.15
    assert waits[3] >= 0.15
    # 2 tokens over burst at 5 rps => ~0.4s total wait
    assert elapsed >= 0.32
    stats = limiter.stats()
    assert stats["total_requests"] == 4
    assert stats["total_throttled"] == 2


async def test_concurrent_calls_are_spaced_and_concurrency_capped():
    limiter = TokenBucketRateLimiter(rate=10.0, burst=1, max_concurrency=1)
    active = 0
    max_active = 0

    async def worker() -> float:
        nonlocal active, max_active
        async with limiter.slot():
            active += 1
            max_active = max(max_active, active)
            await asyncio.sleep(0.01)
            ts = time.monotonic()
            active -= 1
            return ts

    timestamps = sorted(await asyncio.gather(*(worker() for _ in range(4))))
    assert max_active == 1
    assert timestamps[-1] - timestamps[0] >= 0.25


async def test_rate_limited_transport_wraps_httpx_requests():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, text="ok")

    limiter = TokenBucketRateLimiter(rate=10.0, burst=1, max_concurrency=1)
    transport = RateLimitedTransport(limiter, transport=httpx.MockTransport(handler))

    async with httpx.AsyncClient(transport=transport) as client:
        r1 = await client.get("https://example.test/1")
        r2 = await client.get("https://example.test/2")

    assert r1.status_code == 200
    assert r2.status_code == 200
    assert calls == ["https://example.test/1", "https://example.test/2"]
    assert limiter.stats()["total_requests"] == 2
    assert limiter.stats()["total_throttled"] >= 1


def test_invalid_limiter_parameters():
    with pytest.raises(ValueError):
        TokenBucketRateLimiter(rate=0)
    with pytest.raises(ValueError):
        TokenBucketRateLimiter(burst=0)
    with pytest.raises(ValueError):
        TokenBucketRateLimiter(max_concurrency=0)
