"""测试实时进度格式化、FFmpeg/yt-dlp 进度钩子与 Telegram 状态消息节流更新。"""

import asyncio
import threading
from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram.constants import ParseMode
from telegram.error import BadRequest, RetryAfter
from yt_dlp.utils import DownloadCancelled

from biliparser.channel.telegram.uploader import TelegramUploadQueueManager, TelegramUploadTask
from biliparser.model import Author, MediaConstraints, ParsedContent
from biliparser.provider import ProviderRegistry
from biliparser.provider.ytdlp.provider import _make_ytdlp_hooks
from biliparser.uploader.progress import (
    SyncProgressBridge,
    format_bytes,
    format_download_progress,
    format_eta,
    format_ffmpeg_progress,
    parse_ffmpeg_progress_line,
)


def test_format_bytes_and_eta():
    assert format_bytes(512) == "512 B"
    assert format_bytes(1024 * 1024 * 12.5) == "12.50 MiB"
    assert format_bytes(1024 * 1024 * 1024 * 1.69) == "1.69 GiB"
    assert format_eta(65) == "01:05"
    assert format_eta(3661) == "1:01:01"
    assert format_eta(None) == "--:--"


def test_format_download_progress():
    known = format_download_progress(
        "正在下载媒体...",
        50 * 1024 * 1024,
        100 * 1024 * 1024,
        speed=10 * 1024 * 1024,
        eta=5,
    )
    assert "50.0%" in known
    assert "50.00 MiB / 100.0 MiB" in known
    assert "10.00 MiB/s" in known
    assert "剩余 00:05" in known

    unknown = format_download_progress("正在下载媒体...", 10 * 1024 * 1024, None, speed=2 * 1024 * 1024)
    assert "10.00 MiB" in unknown
    assert "2.00 MiB/s" in unknown
    assert "%" not in unknown


def test_parse_and_format_ffmpeg_progress():
    state: dict[str, str] = {}
    assert parse_ffmpeg_progress_line("frame=120", state) is None
    assert parse_ffmpeg_progress_line("out_time_us=15000000", state) is None
    assert parse_ffmpeg_progress_line("speed=0.50x", state) is None
    parsed = parse_ffmpeg_progress_line("progress=continue", state)
    assert parsed == (15.0, 0.5)

    text = format_ffmpeg_progress("正在转码 HEVC (hvc1)...", out_time_s=15.0, duration_s=60.0, speed_x=0.5)
    assert "25.0%" in text
    assert "00:15 / 01:00" in text
    assert "速度 0.50x" in text
    assert "预计剩余 01:30" in text


@pytest.mark.asyncio
async def test_sync_progress_bridge_coalesces_updates():
    received: list[str] = []

    async def cb(text: str) -> None:
        received.append(text)
        await asyncio.sleep(0.01)

    bridge = SyncProgressBridge(asyncio.get_running_loop(), cb)
    bridge.emit("msg-1")
    bridge.emit("msg-2")
    bridge.emit("msg-3")
    await asyncio.sleep(0.06)
    bridge.close()
    bridge.emit("msg-after-close")
    await asyncio.sleep(0.02)

    assert "msg-3" in received
    assert "msg-after-close" not in received


def test_ytdlp_hooks_throttle_and_cancel():
    updates: list[str] = []
    now = [100.0]
    cancel = threading.Event()
    p_hook, pp_hook = _make_ytdlp_hooks(updates.append, cancel, clock=lambda: now[0])

    p_hook(
        {
            "status": "downloading",
            "downloaded_bytes": 1024,
            "total_bytes": 10240,
            "speed": 512,
            "eta": 18,
            "info_dict": {"vcodec": "av01", "acodec": "none"},
        }
    )
    # Within 2.5s -> throttled
    now[0] = 101.0
    p_hook({"status": "downloading", "downloaded_bytes": 2048, "total_bytes": 10240})
    assert len(updates) == 1
    assert "正在下载视频流..." in updates[0]

    # After 2.5s -> emits again
    now[0] = 103.0
    p_hook({"status": "downloading", "downloaded_bytes": 4096, "total_bytes": 10240})
    assert len(updates) == 2

    pp_hook({"status": "started", "postprocessor": "FFmpegMerger"})
    assert updates[-1] == "🔧 正在合并音视频流..."

    cancel.set()
    with pytest.raises(DownloadCancelled):
        p_hook({"status": "downloading", "downloaded_bytes": 5120})


@pytest.mark.asyncio
async def test_telegram_status_message_throttling_and_retry_after():
    status_msg = MagicMock()
    status_msg.edit_text = AsyncMock()
    task = TelegramUploadTask(
        user_id=1,
        context=MagicMock(),
        status_message=status_msg,
        parsed_content=ParsedContent(url="https://example.com", author=Author()),
        media=[],
        mediathumb=None,
        urls=["https://example.com"],
    )

    await task.report_progress("阶段 <1>")
    status_msg.edit_text.assert_awaited_once_with("阶段 &lt;1&gt;", parse_mode=ParseMode.HTML)

    # Immediate second call within 3.5s should be throttled
    await task.report_progress("阶段 <2>")
    assert status_msg.edit_text.await_count == 1

    # Simulate RetryAfter cooldown
    task._last_progress_at = 0.0
    status_msg.edit_text = AsyncMock(side_effect=RetryAfter(10))
    await task.report_progress("阶段 <3>", force=True)
    assert task._progress_cooldown_until > 0

    # Ignored during cooldown
    status_msg.edit_text.reset_mock()
    await task.report_progress("阶段 <4>", force=True)
    status_msg.edit_text.assert_not_awaited()

    # After close_progress, no edits happen
    task._progress_cooldown_until = 0.0
    status_msg.edit_text = AsyncMock(side_effect=BadRequest("Message is not modified"))
    await task.report_progress("阶段 <5>", force=True)
    await task.close_progress()
    await task.report_progress("阶段 <6>", force=True)
    assert status_msg.edit_text.await_count == 1


@pytest.mark.asyncio
async def test_telegram_on_task_aborted_deletes_status_and_notifies():
    msg = MagicMock()
    msg.reply_text = AsyncMock()
    status_msg = MagicMock()
    status_msg.delete = AsyncMock()
    manager = TelegramUploadQueueManager(
        registry=ProviderRegistry(),
        constraints=MediaConstraints(50 * 1024 * 1024, 2 * 1024 * 1024 * 1024, 1024),
    )
    task = TelegramUploadTask(
        user_id=1,
        context=msg,
        message=msg,
        status_message=status_msg,
        parsed_content=ParsedContent(url="https://example.com", author=Author()),
        media=[],
        mediathumb=None,
        urls=["https://example.com"],
    )

    await manager._on_task_aborted(task, RuntimeError("network exploded"))

    status_msg.delete.assert_awaited_once()
    msg.reply_text.assert_awaited_once()
    assert "network exploded" in msg.reply_text.await_args.args[0]
