"""测试 Telegram 上传阶段的 EMA 估算进度展示"""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

import biliparser.channel.telegram.uploader as uploader_module
from biliparser.channel.telegram.uploader import (
    _DEFAULT_UPLOAD_SPEED_BPS,
    TelegramUploadTask,
    _format_upload_progress,
    _load_upload_speed_bps,
    _record_upload_speed_bps,
    _track_upload_progress,
)
from biliparser.model import Author, MediaInfo, ParsedContent


def test_format_upload_progress_pure_numeric():
    text = _format_upload_progress(128 * 1024 * 1024, 640 * 1024 * 1024)
    assert text == "📤 正在上传媒体到 Telegram...（128.0 MiB / 640.0 MiB）"
    assert "耗时" not in text
    assert "剩余" not in text


@pytest.mark.asyncio
async def test_load_and_record_upload_speed_ema(monkeypatch):
    store: dict[str, str] = {}

    class FakeCache:
        async def get(self, key):
            return store.get(key)

        async def set(self, key, value, **kwargs):
            store[key] = value

    monkeypatch.setattr(uploader_module, "RedisCache", FakeCache)

    assert await _load_upload_speed_bps() == float(_DEFAULT_UPLOAD_SPEED_BPS)

    # Small / short uploads should not overwrite calibration
    await _record_upload_speed_bps(1024 * 1024, 2.0)
    assert store == {}

    # 20 MiB in 2s -> measured 10 MiB/s; EMA with default 8 MiB/s = 0.4*10 + 0.6*8 = 8.8 MiB/s
    await _record_upload_speed_bps(20 * 1024 * 1024, 2.0)
    updated = await _load_upload_speed_bps()
    assert abs(updated - 8.8 * 1024 * 1024) < 1024


@pytest.mark.asyncio
async def test_track_upload_progress_ticks_caps_and_calibrates(monkeypatch, tmp_path):
    media_file = tmp_path / "video.mp4"
    size = 12 * 1024 * 1024
    media_file.write_bytes(b"\x00")
    # Use sparse truncate so test stays fast and tiny
    with media_file.open("r+b") as f:
        f.truncate(size)

    monkeypatch.setattr(uploader_module, "_UPLOAD_PROGRESS_INTERVAL", 0.02)
    monkeypatch.setattr(uploader_module, "_load_upload_speed_bps", AsyncMock(return_value=10 * 1024 * 1024))
    record_mock = AsyncMock()
    monkeypatch.setattr(uploader_module, "_record_upload_speed_bps", record_mock)

    reports: list[str] = []
    pc = ParsedContent(
        url="https://youtu.be/test",
        author=Author(),
        media=MediaInfo(urls=["https://example.com/v.mp4"], type="video", filenames=["video.mp4"]),
    )
    bot = MagicMock()
    task = TelegramUploadTask(
        user_id=1,
        context=None,
        bot=bot,
        inline_message_id="im_1",
        parsed_content=pc,
        media=[media_file],
        mediathumb=None,
        urls=[pc.url],
    )
    task.report_progress = AsyncMock(side_effect=lambda text, force=False: reports.append(text))

    async with _track_upload_progress(task):
        await asyncio.sleep(0.08)

    assert reports[0] == "📤 正在上传媒体到 Telegram...（0 B / 12.00 MiB）"
    assert len(reports) >= 2
    assert all("耗时" not in r for r in reports)
    record_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_track_upload_progress_skips_ticker_for_cached_file_id():
    pc = ParsedContent(
        url="https://youtu.be/cached",
        author=Author(),
        media=MediaInfo(urls=["https://example.com/v.mp4"], type="video", filenames=["video.mp4"]),
    )
    task = TelegramUploadTask(
        user_id=1,
        context=None,
        bot=MagicMock(),
        inline_message_id="im_2",
        parsed_content=pc,
        media=["cached_file_id"],
        mediathumb=None,
        urls=[pc.url],
    )
    reports: list[str] = []
    task.report_progress = AsyncMock(side_effect=lambda text, force=False: reports.append(text))

    async with _track_upload_progress(task):
        pass

    assert reports == ["📤 正在上传媒体到 Telegram..."]
