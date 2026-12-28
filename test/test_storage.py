"""测试 storage 层 — RedisCache、FakeRedis、FakeLock、TelegramFileCache、clear_all_cache"""

import tempfile
from pathlib import Path

import pytest

from biliparser.storage.cache import FakeLock, FakeRedis, RedisCache, clear_all_cache
from biliparser.storage.models import TelegramFileCache


class TestFakeRedis:
    def _make_cache(self, tmpdir):
        cache = FakeRedis()
        cache.cache_file = Path(tmpdir) / "test_cache.json"
        cache.cache = {"__version": 2}
        return cache

    @pytest.mark.asyncio
    async def test_set_get(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cache = self._make_cache(tmpdir)
            await cache.set("key1", "value1", ex=60)
            result = await cache.get("key1")
            assert result == "value1"

    @pytest.mark.asyncio
    async def test_set_bytes(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cache = self._make_cache(tmpdir)
            await cache.set("key1", b"bytes_value")
            result = await cache.get("key1")
            assert result == "bytes_value"

    @pytest.mark.asyncio
    async def test_get_nonexistent(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cache = self._make_cache(tmpdir)
            result = await cache.get("nonexistent")
            assert result is None

    @pytest.mark.asyncio
    async def test_nx_flag(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cache = self._make_cache(tmpdir)
            await cache.set("nx_key", "first", nx=True)
            await cache.set("nx_key", "second", nx=True)
            result = await cache.get("nx_key")
            assert result == "first"

    @pytest.mark.asyncio
    async def test_delete(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cache = self._make_cache(tmpdir)
            await cache.set("del_key", "value")
            await cache.delete("del_key")
            result = await cache.get("del_key")
            assert result is None

    @pytest.mark.asyncio
    async def test_delete_nonexistent(self):
        """删除不存在的 key 不应报错"""
        with tempfile.TemporaryDirectory() as tmpdir:
            cache = self._make_cache(tmpdir)
            await cache.delete("nonexistent")

    @pytest.mark.asyncio
    async def test_expiry(self):
        """过期的 key 应返回 None"""
        import time

        with tempfile.TemporaryDirectory() as tmpdir:
            cache = self._make_cache(tmpdir)
            await cache.set("exp_key", "value", ex=1)
            # 手动设置过期时间为过去
            cache.cache["exp_key"]["timeout"] = int(time.time()) - 10
            result = await cache.get("exp_key")
            assert result is None

    @pytest.mark.asyncio
    async def test_incr_expire_ttl(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cache = self._make_cache(tmpdir)
            assert await cache.incr("counter") == 1
            assert await cache.incr("counter") == 2
            assert await cache.get("counter") == "2"
            assert await cache.ttl("counter") == -1
            assert await cache.expire("counter", 60) is True
            assert 0 < await cache.ttl("counter") <= 60

    @pytest.mark.asyncio
    async def test_version_key_returns_none(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cache = self._make_cache(tmpdir)
            result = await cache.get("__version")
            assert result is None

    def test_lock_returns_fake_lock(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cache = self._make_cache(tmpdir)
            lock = cache.lock("test_lock", timeout=10)
            assert isinstance(lock, FakeLock)

    @pytest.mark.asyncio
    async def test_persistence(self):
        """写入后文件应存在"""
        with tempfile.TemporaryDirectory() as tmpdir:
            cache = self._make_cache(tmpdir)
            await cache.set("persist_key", "persist_value")
            assert cache.cache_file.exists()


class TestFakeLock:
    @pytest.mark.asyncio
    async def test_acquire_release(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            store = FakeRedis()
            store.cache_file = Path(tmpdir) / "lock_cache.json"
            store.cache = {"__version": 2}
            lock = FakeLock(store, "test_lock", timeout=10)
            acquired = await lock.acquire()
            assert acquired is True
            await lock.release()

    @pytest.mark.asyncio
    async def test_context_manager(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            store = FakeRedis()
            store.cache_file = Path(tmpdir) / "lock_cache.json"
            store.cache = {"__version": 2}
            lock = FakeLock(store, "ctx_lock", timeout=10)
            async with lock:
                pass  # 不应抛异常


class TestClearAllCache:
    @pytest.mark.asyncio
    async def test_clear_all_cache_fake_redis_preserves_protected_keys(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            store = FakeRedis()
            store.cache_file = Path(tmpdir) / "clear_cache.json"
            store.cache = {"__version": 2}
            await store.set("credential", "cookies")
            await store.set("request_limit:60:42", "3")
            await store.set("upload_lock:abc", "123")
            await store.set("video:bvid:BV1", "cached")
            await store.set("playlist_menu:keep", "active")
            await store.set("custom_login_session", "keep")
            await store.set("new_reply:1:1", "cached")
            await store.set("ytdlp:info:1", "cached")

            deleted = await clear_all_cache(store)

            assert deleted == 3
            assert await store.get("credential") == "cookies"
            assert await store.get("request_limit:60:42") == "3"
            assert await store.get("upload_lock:abc") == "123"
            assert await store.get("playlist_menu:keep") == "active"
            assert await store.get("custom_login_session") == "keep"
            assert await store.get("video:bvid:BV1") is None
            assert await store.get("new_reply:1:1") is None
            assert await store.get("ytdlp:info:1") is None

    @pytest.mark.asyncio
    async def test_clear_all_cache_real_redis_bytes_keys(self):
        deleted_batches = []

        class MockRedis:
            async def scan_iter(self, pattern="*"):
                for k in [
                    b"credential",
                    b"request_limit:60:1",
                    b"upload_lock:x",
                    b"video:aid:123",
                    b"playlist_menu:m1",
                ]:
                    yield k

            async def delete(self, *keys):
                deleted_batches.append(list(keys))
                return len(keys)

        deleted = await clear_all_cache(MockRedis())

        assert deleted == 1
        assert deleted_batches == [[b"video:aid:123"]]


class TestRedisCacheSingleton:
    def test_singleton(self):
        """RedisCache 应返回同一实例"""
        a = RedisCache()
        b = RedisCache()
        assert a is b


class TestTelegramFileCache:
    def test_model_table(self):
        assert TelegramFileCache._meta.db_table is not None

    def test_model_fields(self):
        field_names = {f for f in TelegramFileCache._meta.fields_map}
        assert "mediafilename" in field_names
        assert "file_id" in field_names
        assert "created" in field_names
        assert TelegramFileCache._meta.fields_map["mediafilename"].max_length == 255
        assert TelegramFileCache._meta.fields_map["file_id"].max_length == 512
