"""测试 /clear all 管理员清空全部缓存命令及 /clear <url> 清理 file_id"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram.constants import ChatType

import biliparser.channel.telegram.bot as bot_module
from biliparser.model import Author, MediaInfo, ParsedContent


def _make_update(user_id: int, chat_type: str = ChatType.PRIVATE):
    message = MagicMock()
    message.chat = SimpleNamespace(type=chat_type)
    message.reply_text = AsyncMock()
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=user_id),
        effective_message=message,
        message=message,
    )


def _make_context(args, *, active_tasks=None, menus=None):
    queue_manager = SimpleNamespace(active_tasks=active_tasks or {})
    return SimpleNamespace(
        args=args,
        bot_data={
            "upload_queue_manager": queue_manager,
            "playlist_menus": menus if menus is not None else {},
        },
    )


@pytest.mark.asyncio
async def test_clear_all_rejects_non_admin(monkeypatch):
    monkeypatch.setenv("ADMIN_USER_ID", "42")
    clear_redis = AsyncMock(return_value=5)
    monkeypatch.setattr(bot_module, "clear_all_cache", clear_redis)

    update = _make_update(user_id=999, chat_type=ChatType.PRIVATE)
    context = _make_context(["all"])

    await bot_module.clear(update, context)

    clear_redis.assert_not_awaited()
    update.effective_message.reply_text.assert_awaited_once()
    assert "仅管理员" in update.effective_message.reply_text.await_args.args[0]


@pytest.mark.asyncio
async def test_clear_all_clears_media_caches_and_preserves_login(monkeypatch, tmp_path):
    monkeypatch.setenv("ADMIN_USER_ID", "42")
    monkeypatch.setattr(bot_module, "LOCAL_MEDIA_FILE_PATH", tmp_path)
    (tmp_path / "a.mp4").write_bytes(b"123")
    (tmp_path / "b.jpg").write_bytes(b"456")

    clear_redis = AsyncMock(return_value=12)
    monkeypatch.setattr(bot_module, "clear_all_cache", clear_redis)

    fake_qs = MagicMock()
    fake_qs.delete = AsyncMock(return_value=7)
    monkeypatch.setattr(bot_module.TelegramFileCache, "all", lambda: fake_qs)

    menus = {"idle": {"all_running": False}}
    update = _make_update(user_id=42)
    context = _make_context(["ALL"], menus=menus)

    await bot_module.clear(update, context)

    clear_redis.assert_awaited_once()
    fake_qs.delete.assert_awaited_once()
    assert list(tmp_path.iterdir()) == []
    assert list(menus.keys()) == ["idle"]
    reply = update.effective_message.reply_text.await_args.args[0]
    assert "12" in reply
    assert "7" in reply
    assert "2 个" in reply
    assert "登录状态：已保留" in reply


@pytest.mark.asyncio
async def test_clear_all_skips_temp_when_tasks_active(monkeypatch, tmp_path):
    monkeypatch.setenv("ADMIN_USER_ID", "42")
    monkeypatch.setattr(bot_module, "LOCAL_MEDIA_FILE_PATH", tmp_path)
    temp_file = tmp_path / "inflight.mp4"
    temp_file.write_bytes(b"data")

    monkeypatch.setattr(bot_module, "clear_all_cache", AsyncMock(return_value=1))
    fake_qs = MagicMock()
    fake_qs.delete = AsyncMock(return_value=0)
    monkeypatch.setattr(bot_module.TelegramFileCache, "all", lambda: fake_qs)

    update = _make_update(user_id=42)
    context = _make_context(["all"], active_tasks={42: {"t1": object()}})

    await bot_module.clear(update, context)

    assert temp_file.exists()
    reply = update.effective_message.reply_text.await_args.args[0]
    assert "已跳过临时文件清理" in reply


@pytest.mark.asyncio
async def test_clear_single_url_also_deletes_telegram_file_cache(monkeypatch):
    parsed = ParsedContent(
        url="https://www.bilibili.com/video/av1?p=1",
        author=Author(name="up", uid="1"),
        media=MediaInfo(
            urls=["https://cdn.example/1-30121.m4s", "https://cdn.example/1-30280.m4s"],
            type="video",
            filenames=["1-30121.m4s", "1-30280.m4s"],
            thumbnail_filename="cover.jpg",
            merge_streams=True,
            fallback_url="https://cdn.example/1-192.mp4",
        ),
        cache_keys={"video:bvid": "video:bvid:BV1example01"},
    )
    registry = SimpleNamespace(parse=AsyncMock(return_value=[parsed]))
    telegram_channel = SimpleNamespace(media_constraints=object())
    fake_redis = SimpleNamespace(delete=AsyncMock())
    monkeypatch.setattr(bot_module, "RedisCache", lambda: fake_redis)

    deleted_filters = []

    def fake_filter(**kwargs):
        deleted_filters.append(kwargs)
        qs = MagicMock()
        qs.delete = AsyncMock(return_value=1)
        return qs

    monkeypatch.setattr(bot_module.TelegramFileCache, "filter", fake_filter)
    monkeypatch.setattr(
        bot_module,
        "message_to_urls",
        AsyncMock(return_value=(_make_update(42).effective_message, ["https://www.bilibili.com/video/BV1example01/"])),
    )

    update = _make_update(user_id=42)
    context = SimpleNamespace(
        args=["https://www.bilibili.com/video/BV1example01/"],
        bot_data={"provider_registry": registry, "telegram_channel": telegram_channel},
    )

    await bot_module.clear(update, context)

    fake_redis.delete.assert_awaited_once_with("video:bvid:BV1example01")
    assert len(deleted_filters) == 1
    keys = set(deleted_filters[0]["mediafilename__in"])
    assert {
        "1-30121.m4s",
        "document:1-30121.m4s",
        "1-30280.m4s",
        "1-30121_merged.mp4",
        "document:1-30121_merged.mp4",
        "1-192.mp4",
        "cover.jpg",
    }.issubset(keys)
