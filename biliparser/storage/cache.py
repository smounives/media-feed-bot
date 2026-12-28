import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any

import redis.asyncio as redis

LOCAL_FILE_PATH = Path(os.environ.get("LOCAL_TEMP_FILE_PATH", str(Path.cwd())))

_MEDIA_CACHE_PREFIXES = (
    "video:",
    "bangumi:",
    "audio:",
    "opus:",
    "live:",
    "read:",
    "new_reply:",
    "ytdlp:info:",
)


def _is_media_cache_key(key: str | bytes) -> bool:
    name = key.decode("utf-8", errors="ignore") if isinstance(key, bytes) else str(key)
    return name.startswith(_MEDIA_CACHE_PREFIXES)


async def clear_all_cache(cache: Any | None = None) -> int:
    """Clear parsed link/media cache entries in Redis/FakeRedis without touching login state, limits, or locks."""
    store = RedisCache() if cache is None else cache
    if hasattr(store, "scan_iter"):
        to_delete = [key async for key in store.scan_iter("*") if _is_media_cache_key(key)]
        deleted = 0
        for i in range(0, len(to_delete), 500):
            batch = to_delete[i : i + 500]
            if batch:
                result = await store.delete(*batch)
                deleted += int(result) if isinstance(result, int) else len(batch)
        return deleted
    if hasattr(store, "cache") and isinstance(store.cache, dict):
        to_delete = [k for k in list(store.cache) if isinstance(k, str) and _is_media_cache_key(k)]
        for k in to_delete:
            await store.delete(k)
        return len(to_delete)
    return 0


class FakeLock:
    def __init__(self, store, lock_key, timeout=10):
        self.store = store
        self.lock_key = lock_key
        self.timeout = timeout
        self._acquired = False

    async def acquire(self):
        current_time = int(time.time())
        lock_value = await self.store.get(self.lock_key)
        if lock_value:
            if current_time - float(lock_value) > self.timeout:
                await self.store.set(self.lock_key, str(current_time))
                self._acquired = True
                return True
            return False
        await self.store.set(self.lock_key, str(current_time))
        self._acquired = True
        return True

    async def release(self):
        if self._acquired:
            await self.store.delete(self.lock_key)
            self._acquired = False

    async def __aenter__(self):
        while not await self.acquire():
            await asyncio.sleep(0.1)
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.release()


class FakeRedis:
    def __init__(self):
        self.cache_file = LOCAL_FILE_PATH / "cache.json"
        self.cache = self._load_cache()

    def _load_cache(self) -> dict[Any, Any]:
        try:
            with self.cache_file.open(encoding="utf-8") as f:
                result = json.load(f)
                if isinstance(result, dict) and result.get("__version") == 2:
                    return result
        except (OSError, json.JSONDecodeError):
            pass
        return {"__version": 2}

    def _save_cache(self):
        with self.cache_file.open("w", encoding="utf-8") as f:
            json.dump(self.cache, f, ensure_ascii=False)

    async def get(self, key: str):
        if key == "__version":
            return None
        target = self.cache.get(key)
        if target and isinstance(target, dict):
            if target.get("timeout") and target["timeout"] < int(time.time()):
                del self.cache[key]
                self._save_cache()
                return None
            return target.get("value")
        return None

    async def set(
        self, key: str, value: str | bytes, ex: int | None = None, nx: bool | None = None, *args, **kwargs
    ) -> None:
        if isinstance(value, bytes):
            value = value.decode("utf-8")
        if nx and key in self.cache:
            return
        self.cache[key] = {"value": value}
        if isinstance(ex, int):
            self.cache[key]["timeout"] = int(time.time()) + ex
        self._save_cache()

    async def incr(self, key: str) -> int:
        value = await self.get(key)
        count = int(value or 0) + 1
        timeout = self.cache.get(key, {}).get("timeout")
        self.cache[key] = {"value": str(count)}
        if timeout:
            self.cache[key]["timeout"] = timeout
        self._save_cache()
        return count

    async def expire(self, key: str, time_seconds: int) -> bool:
        if key not in self.cache:
            return False
        self.cache[key]["timeout"] = int(time.time()) + time_seconds
        self._save_cache()
        return True

    async def ttl(self, key: str) -> int:
        if await self.get(key) is None:
            return -2
        timeout = self.cache.get(key, {}).get("timeout")
        if not timeout:
            return -1
        return max(0, timeout - int(time.time()))

    async def delete(self, key: str) -> None:
        if key in self.cache:
            del self.cache[key]
            self._save_cache()

    def lock(self, key: str, timeout: int = 3600):
        return FakeLock(self, key, timeout)


class RedisCache:
    def __new__(cls):
        if not hasattr(cls, "instance"):
            if os.environ.get("REDIS_URL"):
                cls.instance = redis.Redis.from_url(os.environ["REDIS_URL"])
            else:
                cls.instance = FakeRedis()
        return cls.instance
