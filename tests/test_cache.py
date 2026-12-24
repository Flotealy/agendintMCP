"""Tests for ScheduleCache persistence, freshness, stale entries, and recovery."""

from __future__ import annotations

import time
from pathlib import Path

from agendint_mcp.cache import ScheduleCache


async def test_set_get_and_disk_reload(tmp_path: Path):
    cache = ScheduleCache(tmp_path)
    await cache.set("month:USR1:2026-12", [{"id": "1", "name": "Maths"}], ttl=60)

    entry = await cache.get("month:USR1:2026-12")
    assert entry is not None
    assert entry.is_fresh is True
    assert entry.value == [{"id": "1", "name": "Maths"}]

    reloaded = ScheduleCache(tmp_path)
    entry2 = await reloaded.get("month:USR1:2026-12")
    assert entry2 is not None
    assert entry2.is_fresh is True
    assert entry2.value == [{"id": "1", "name": "Maths"}]

    stats = await reloaded.stats()
    assert stats["entry_count"] == 1
    assert stats["month_keys"] == ["month:USR1:2026-12"]


async def test_expired_entry_still_returned_as_stale(tmp_path: Path):
    cache = ScheduleCache(tmp_path)
    await cache.set("month:USR1:2026-11", [{"id": "2"}], ttl=1)
    # Force cached_at into the past
    cache._store["month:USR1:2026-11"]["cached_at"] = time.time() - 10

    entry = await cache.get("month:USR1:2026-11")
    assert entry is not None
    assert entry.is_fresh is False
    assert entry.age_seconds >= 9.0
    assert entry.value == [{"id": "2"}]


async def test_corrupted_disk_cache_recovers_gracefully(tmp_path: Path):
    cache_file = tmp_path / "agendint_cache.json"
    cache_file.write_text("{not valid json", encoding="utf-8")

    cache = ScheduleCache(tmp_path)
    assert await cache.get("missing") is None
    await cache.set("k", {"ok": True}, ttl=60)
    entry = await cache.get("k")
    assert entry is not None
    assert entry.value == {"ok": True}


async def test_clear_removes_entries_and_file(tmp_path: Path):
    cache = ScheduleCache(tmp_path)
    await cache.set("a", 1, ttl=60)
    await cache.set("b", 2, ttl=60)
    assert cache.cache_path.is_file()

    removed = await cache.clear()
    assert removed == 2
    assert not cache.cache_path.is_file()
    assert await cache.get("a") is None
