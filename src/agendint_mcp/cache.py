"""Persistent JSON TTL cache with stale-on-error support.

Never stores credentials or session cookies — only parsed calendars, events,
event details, and resource metadata.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger("agendint_mcp.cache")


@dataclass(frozen=True)
class CacheEntry:
    value: Any
    cached_at: float
    ttl: int

    @property
    def age_seconds(self) -> float:
        return max(0.0, time.time() - self.cached_at)

    @property
    def is_fresh(self) -> bool:
        return self.ttl > 0 and self.age_seconds < self.ttl

    @property
    def cached_at_iso(self) -> str:
        return datetime.fromtimestamp(self.cached_at, tz=timezone.utc).isoformat()


class ScheduleCache:
    """In-memory dictionary mirrored atomically to a JSON file on disk."""

    def __init__(self, cache_dir: Path, filename: str = "agendint_cache.json") -> None:
        self.cache_dir = Path(cache_dir)
        self.cache_path = self.cache_dir / filename
        self._lock = asyncio.Lock()
        self._store: dict[str, dict[str, Any]] = {}
        self._loaded = False

    def _load_from_disk_sync(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        if not self.cache_path.is_file():
            return
        try:
            raw = self.cache_path.read_text(encoding="utf-8")
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                logger.warning("Cache file %s is not a JSON object; resetting.", self.cache_path)
                self._store = {}
                return
            valid: dict[str, dict[str, Any]] = {}
            for key, item in parsed.items():
                if (
                    isinstance(key, str)
                    and isinstance(item, dict)
                    and "value" in item
                    and isinstance(item.get("cached_at"), (int, float))
                    and isinstance(item.get("ttl"), (int, float))
                ):
                    valid[key] = {
                        "value": item["value"],
                        "cached_at": float(item["cached_at"]),
                        "ttl": int(item["ttl"]),
                    }
            self._store = valid
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            logger.warning("Could not load cache file %s (%s); starting empty.", self.cache_path, exc)
            self._store = {}

    def _save_to_disk_sync(self) -> None:
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            tmp_path = self.cache_path.with_suffix(f".tmp.{os.getpid()}")
            payload = json.dumps(self._store, ensure_ascii=False, separators=(",", ":"))
            tmp_path.write_text(payload, encoding="utf-8")
            os.replace(tmp_path, self.cache_path)
        except OSError as exc:
            logger.warning("Failed to persist cache to %s: %s", self.cache_path, exc)

    async def get(self, key: str) -> Optional[CacheEntry]:
        async with self._lock:
            self._load_from_disk_sync()
            item = self._store.get(key)
            if item is None:
                return None
            return CacheEntry(
                value=item["value"],
                cached_at=float(item["cached_at"]),
                ttl=int(item["ttl"]),
            )

    async def set(self, key: str, value: Any, ttl: int) -> None:
        async with self._lock:
            self._load_from_disk_sync()
            self._store[key] = {
                "value": value,
                "cached_at": time.time(),
                "ttl": int(ttl),
            }
            self._save_to_disk_sync()

    async def clear(self) -> int:
        async with self._lock:
            self._load_from_disk_sync()
            count = len(self._store)
            self._store.clear()
            if self.cache_path.is_file():
                try:
                    self.cache_path.unlink()
                except OSError as exc:
                    logger.warning("Could not delete cache file %s: %s", self.cache_path, exc)
            return count

    async def stats(self) -> dict:
        async with self._lock:
            self._load_from_disk_sync()
            now = time.time()
            ages = [max(0.0, now - float(v["cached_at"])) for v in self._store.values()]
            month_keys = sorted(k for k in self._store if k.startswith("month:"))
            return {
                "cache_path": str(self.cache_path),
                "entry_count": len(self._store),
                "month_keys": month_keys,
                "freshest_age_seconds": round(min(ages), 1) if ages else None,
                "oldest_age_seconds": round(max(ages), 1) if ages else None,
            }
