"""测试 Telegram inline 缓存候选名、URL 回退与空 filenames。"""

from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram import (
    InlineQueryResultCachedGif,
    InlineQueryResultCachedVideo,
    InlineQueryResultGif,
    InlineQueryResultPhoto,
    InlineQueryResultVideo,
)
from telegram.error import BadRequest

from biliparser.channel.telegram.inline import (
    INLINE_QUERY_TIMEOUT_MESSAGE,
    answer_inline_query,
    build_media_inline_results,
    pad_cache_ids,
    video_cache_candidate_names,
)
from biliparser.model import Author, MediaInfo, ParsedContent


def test_video_cache_candidate_names_with_merge_streams():
    assert video_cache_candidate_names(["CID-1-30080.m4s"], True) == [
        "CID-1-30080.m4s",
        "CID-1-30080_merged.mp4",
    ]


def test_video_cache_candidate_names_without_merge_streams():
    assert video_cache_candidate_names(["video.mp4"], False) == ["video.mp4"]


def test_video_cache_candidate_names_empty():
    assert video_cache_candidate_names([], True) == []


def test_pad_cache_ids_empty_filenames():
    urls = ["https://i.example.com/1.jpg", "https://i.example.com/2.jpg"]
    assert pad_cache_ids(urls, []) == [None, None]


@pytest.mark.asyncio
async def test_answer_inline_retries_fallback_on_bad_cached_file_id():
    inline_query = AsyncMock()
    inline_query.answer = AsyncMock(side_effect=[BadRequest("Wrong file identifier/HTTP URL specified"), None])
    primary = [object()]
    fallback = [object()]

    await answer_inline_query(inline_query, primary, fallback=fallback)

    assert inline_query.answer.await_count == 2
    assert inline_query.answer.await_args_list[0].args[0] is primary
    assert inline_query.answer.await_args_list[1].args[0] is fallback


@pytest.mark.asyncio
async def test_answer_inline_timeout_does_not_retry():
    inline_query = AsyncMock()
    inline_query.answer = AsyncMock(side_effect=BadRequest(INLINE_QUERY_TIMEOUT_MESSAGE))
    fallback = [object()]

    await answer_inline_query(inline_query, [object()], fallback=fallback)

    assert inline_query.answer.await_count == 1


@pytest.mark.asyncio
async def test_answer_inline_fallback_failure_reraises():
    inline_query = AsyncMock()
    inline_query.answer = AsyncMock(
        side_effect=[
            BadRequest("Wrong file identifier/HTTP URL specified"),
            BadRequest("another bad request"),
        ]
    )

    with pytest.raises(BadRequest, match="another bad request"):
        await answer_inline_query(inline_query, [object()], fallback=[object()])


@pytest.mark.asyncio
async def test_empty_filenames_still_produce_url_photo_results():
    content = ParsedContent(
        url="https://example.com/opus",
        author=Author(name="author"),
        content="hi",
        media=MediaInfo(
            urls=["https://i.example.com/1.jpg", "https://i.example.com/2.jpg"],
            type="image",
            filenames=[],
        ),
    )

    primary, fallback = await build_media_inline_results(content, "caption")

    assert len(primary) == 2
    assert len(fallback) == 2
    assert all(isinstance(item, InlineQueryResultPhoto) for item in primary)
    assert all(isinstance(item, InlineQueryResultPhoto) for item in fallback)


@pytest.mark.asyncio
async def test_gif_cache_hit_prefers_cached_gif_with_url_fallback(monkeypatch):
    monkeypatch.setattr(
        "biliparser.channel.telegram.inline.get_cached_media_file_id",
        AsyncMock(return_value="gif-file-id"),
    )
    content = ParsedContent(
        url="https://example.com/opus",
        author=Author(name="author"),
        content="hi",
        media=MediaInfo(
            urls=["https://i.example.com/a.gif"],
            type="image",
            filenames=["a.gif"],
        ),
    )

    primary, fallback = await build_media_inline_results(content, "caption")

    assert len(primary) == 1
    assert isinstance(primary[0], InlineQueryResultCachedGif)
    assert isinstance(fallback[0], InlineQueryResultGif)


@pytest.mark.asyncio
async def test_video_inline_looks_up_merged_cache_name(monkeypatch):
    looked_up: list[str] = []

    async def fake_get(name: str):
        looked_up.append(name)
        if name.endswith("_merged.mp4"):
            return "file-id-merged"
        return None

    monkeypatch.setattr("biliparser.channel.telegram.inline.get_cached_media_file_id", fake_get)
    content = ParsedContent(
        url="https://www.bilibili.com/video/BVxxx",
        author=Author(name="author"),
        content="hi",
        media=MediaInfo(
            urls=["https://cdn.invalid/v.m4s", "https://cdn.invalid/a.m4s"],
            type="video",
            filenames=["CID-1-30080.m4s", "audio.m4s"],
            merge_streams=True,
            title="title",
            fallback_url="https://cdn.invalid/v.mp4",
            thumbnail="https://cdn.invalid/t.jpg",
        ),
    )

    primary, fallback = await build_media_inline_results(content, "caption")

    assert looked_up == ["CID-1-30080.m4s", "CID-1-30080_merged.mp4"]
    assert isinstance(primary[0], InlineQueryResultCachedVideo)
    assert isinstance(fallback[0], InlineQueryResultVideo)


@pytest.mark.asyncio
async def test_answer_inline_falls_back_to_article_when_url_rejected():
    from telegram import InlineQueryResultArticle, InputTextMessageContent

    inline_query = AsyncMock()
    inline_query.answer = AsyncMock(
        side_effect=[
            BadRequest("Wrong file identifier/HTTP URL specified"),
            BadRequest("WEBPAGE_MEDIA_EMPTY"),
            None,
        ]
    )
    primary = [object()]
    fallback = [object()]
    article = [
        InlineQueryResultArticle(
            id="art1",
            title="Video",
            input_message_content=InputTextMessageContent("caption"),
        )
    ]

    await answer_inline_query(inline_query, primary, fallback=fallback, article_fallback=article)

    assert inline_query.answer.await_count == 3
    assert inline_query.answer.await_args_list[2].args[0] is article


@pytest.mark.asyncio
async def test_inline_ytdlp_without_thumbnail_falls_back_to_article_not_mp4_thumb(monkeypatch):
    from telegram import InlineQueryResultArticle

    monkeypatch.setattr("biliparser.channel.telegram.inline.get_cached_media_file_id", AsyncMock(return_value=None))
    content = ParsedContent(
        url="https://example.com/v",
        title="No Thumb",
        author=Author(name="Creator"),
        content="demo",
        media=MediaInfo(
            urls=["https://example.com/v"],
            type="video",
            thumbnail="",
            filenames=["v.mp4"],
            fallback_url="https://cdn.example.com/v.mp4",
        ),
        provider="ytdlp",
    )

    primary, fallback = await build_media_inline_results(content, "caption")
    assert len(primary) == 1
    assert isinstance(primary[0], InlineQueryResultArticle)
    assert primary == fallback


def _make_content(
    *,
    type: str = "video",
    duration: int = 0,
    dimension: dict | None = None,
    thumbnail: str = "",
    fallback_url: str = "",
    filenames: list[str] | None = None,
    meta: dict | None = None,
    provider: str = "bilibili",
    url: str = "https://example.com/v/1",
) -> ParsedContent:
    return ParsedContent(
        url=url,
        title="Sample Title",
        author=Author(name="Creator"),
        content="Sample Content",
        provider=provider,
        media=MediaInfo(
            urls=[url],
            type=type,
            duration=duration,
            dimension=dimension or {},
            thumbnail=thumbnail,
            fallback_url=fallback_url,
            filenames=filenames or ["sample_media.mp4"],
            meta=meta or {},
        ),
    )


@pytest.mark.asyncio
async def test_pending_inline_store_save_pop_and_expiry(monkeypatch):
    from biliparser.channel.telegram.inline import INLINE_RESULT_ID_PREFIX, PendingInlineStore

    now = [100.0]
    monkeypatch.setattr("biliparser.channel.telegram.inline.time.monotonic", lambda: now[0])
    store = PendingInlineStore(ttl_seconds=10.0, max_items=2)

    t1 = store.save("https://example.com/1", user_id=1)
    assert f"{INLINE_RESULT_ID_PREFIX}{t1.token}".startswith("inl:")
    t2 = store.save("https://example.com/2", user_id=1)
    now[0] = 101.0
    t3 = store.save("https://example.com/3", user_id=1)
    # Max items pruned oldest (t1)
    assert store.pop(f"{INLINE_RESULT_ID_PREFIX}{t1.token}") is None
    assert store.pop(f"{INLINE_RESULT_ID_PREFIX}{t2.token}") is t2
    # TTL expiry
    now[0] = 120.0
    assert store.pop(f"{INLINE_RESULT_ID_PREFIX}{t3.token}") is None


@pytest.mark.asyncio
async def test_should_use_progressive_inline_matrix(monkeypatch):
    from biliparser.channel.telegram.inline import should_use_progressive_inline

    monkeypatch.setattr("biliparser.channel.telegram.inline.get_cached_media_file_id", AsyncMock(return_value=None))
    monkeypatch.delenv("INLINE_DIRECT_MAX_DURATION", raising=False)
    monkeypatch.delenv("INLINE_DIRECT_MAX_SIZE_MB", raising=False)
    monkeypatch.delenv("INLINE_DIRECT_AUDIO_MAX_DURATION", raising=False)

    # Short small direct MP4 -> bypass placeholder
    short_small = _make_content(
        type="video",
        duration=20,
        dimension={"width": 1280, "height": 720, "rotate": 0},
        thumbnail="https://i.example.com/thumb.jpg",
        fallback_url="https://cdn.example.com/short.mp4",
        meta={"estimated_size_bytes": 6 * 1024 * 1024},
        provider="ytdlp",
    )
    assert await should_use_progressive_inline(short_small) is False

    # Short 720p direct MP4 without known size -> bypass placeholder
    short_720_unknown = _make_content(
        type="video",
        duration=25,
        dimension={"width": 1280, "height": 720, "rotate": 0},
        thumbnail="https://i.example.com/thumb.jpg",
        fallback_url="https://cdn.example.com/720p.mp4",
        provider="ytdlp",
    )
    assert await should_use_progressive_inline(short_720_unknown) is False

    # Long video -> progressive
    long_video = _make_content(
        type="video",
        duration=180,
        dimension={"width": 1280, "height": 720, "rotate": 0},
        thumbnail="https://i.example.com/thumb.jpg",
        fallback_url="https://cdn.example.com/long.mp4",
        meta={"estimated_size_bytes": 10 * 1024 * 1024},
        provider="ytdlp",
    )
    assert await should_use_progressive_inline(long_video) is True

    # Large video -> progressive
    large_video = _make_content(
        type="video",
        duration=20,
        dimension={"width": 1920, "height": 1080, "rotate": 0},
        thumbnail="https://i.example.com/thumb.jpg",
        fallback_url="https://cdn.example.com/4k.mp4",
        meta={"estimated_size_bytes": 35 * 1024 * 1024},
        provider="ytdlp",
    )
    assert await should_use_progressive_inline(large_video) is True

    # 4K unknown size -> progressive
    uhd_unknown = _make_content(
        type="video",
        duration=20,
        dimension={"width": 3840, "height": 2160, "rotate": 0},
        thumbnail="https://i.example.com/thumb.jpg",
        fallback_url="https://cdn.example.com/uhd.mp4",
        provider="ytdlp",
    )
    assert await should_use_progressive_inline(uhd_unknown) is True

    # HLS / missing thumbnail -> progressive
    hls_video = _make_content(
        type="video",
        duration=15,
        thumbnail="https://i.example.com/thumb.jpg",
        fallback_url="",
        provider="ytdlp",
    )
    assert await should_use_progressive_inline(hls_video) is True

    # Cached large video -> bypass placeholder
    monkeypatch.setattr(
        "biliparser.channel.telegram.inline.get_cached_media_file_id",
        AsyncMock(return_value="cached_vid_id"),
    )
    assert await should_use_progressive_inline(large_video) is False


@pytest.mark.asyncio
async def test_answer_inline_strips_thumbnail_on_primary_article():
    from telegram import InlineQueryResultArticle, InputTextMessageContent

    iq = MagicMock()
    iq.answer = AsyncMock(side_effect=[BadRequest("Failed to get HTTP URL content"), None])
    article = InlineQueryResultArticle(
        id="inl:abc",
        title="placeholder",
        description="desc",
        thumbnail_url="https://bad.example.com/thumb.jpg",
        input_message_content=InputTextMessageContent("⏳ 正在下载..."),
    )
    await answer_inline_query(iq, [article])
    assert iq.answer.await_count == 2
    retried = iq.answer.call_args_list[1].args[0][0]
    assert retried.thumbnail_url is None


@pytest.mark.asyncio
async def test_inline_upload_task_progress_and_staging_edit_media(monkeypatch, tmp_path):
    from pathlib import Path

    from telegram import InputMediaVideo
    from telegram.constants import ParseMode
    from telegram.error import Forbidden

    from biliparser.channel.telegram.inline import build_inline_progress_markup
    from biliparser.channel.telegram.uploader import TelegramUploadQueueManager, TelegramUploadTask
    from biliparser.model import MediaConstraints

    bot = MagicMock()
    bot.edit_message_text = AsyncMock()
    bot.edit_message_media = AsyncMock()

    sent_msg = MagicMock()
    sent_msg.effective_attachment = MagicMock(file_id="staged_file_id_123")
    sent_msg.delete = AsyncMock()

    # First staging chat raises Forbidden, second (user DM) succeeds
    bot.send_video = AsyncMock(side_effect=[Forbidden("bot can't initiate"), sent_msg])

    cached_calls = []
    monkeypatch.setattr(
        "biliparser.channel.telegram.uploader.cache_media",
        AsyncMock(side_effect=lambda fn, att: cached_calls.append((fn, att.file_id))),
    )

    video_file = tmp_path / "sample.mp4"
    video_file.write_bytes(b"mp4data")

    pc = _make_content(
        type="video",
        duration=120,
        dimension={"width": 1920, "height": 1080, "rotate": 0},
        filenames=["ytdlp_test_1.mp4"],
        provider="ytdlp",
    )
    markup = build_inline_progress_markup("tok123")
    task = TelegramUploadTask(
        user_id=777,
        context=None,
        bot=bot,
        inline_message_id="inline_msg_1",
        inline_reply_markup=markup,
        inline_upload_chat_id=-100999,
        parsed_content=pc,
        media=[Path(video_file)],
        mediathumb=None,
        urls=[pc.url],
    )

    await task.report_progress("📥 下载中 50%", force=True)
    bot.edit_message_text.assert_awaited_once()
    assert bot.edit_message_text.call_args.kwargs["inline_message_id"] == "inline_msg_1"
    assert bot.edit_message_text.call_args.kwargs["reply_markup"] is markup

    mc = MediaConstraints(max_upload_size=50 * 1024 * 1024, max_download_size=50 * 1024 * 1024, caption_max_length=1024)
    mgr = TelegramUploadQueueManager(registry=MagicMock(), constraints=mc)
    await mgr._upload_inline_media(task)

    assert bot.send_video.await_count == 2
    assert bot.send_video.call_args_list[0].kwargs["chat_id"] == -100999
    assert bot.send_video.call_args_list[1].kwargs["chat_id"] == 777
    assert cached_calls == [("ytdlp_test_1.mp4", "staged_file_id_123")]
    sent_msg.delete.assert_awaited_once()

    bot.edit_message_media.assert_awaited_once()
    em_kwargs = bot.edit_message_media.call_args.kwargs
    assert em_kwargs["inline_message_id"] == "inline_msg_1"
    assert em_kwargs["reply_markup"] is None
    assert isinstance(em_kwargs["media"], InputMediaVideo)
    assert em_kwargs["media"].media == "staged_file_id_123"
    assert em_kwargs["media"].parse_mode == ParseMode.MARKDOWN_V2


@pytest.mark.asyncio
async def test_inline_parse_chosen_and_cancel_flow(monkeypatch):
    import asyncio

    from telegram import InlineQueryResultArticle, InlineQueryResultVideo

    import biliparser.channel.telegram.bot as bot_mod
    from biliparser.model import MediaConstraints

    monkeypatch.setattr("biliparser.channel.telegram.inline.get_cached_media_file_id", AsyncMock(return_value=None))

    mc = MediaConstraints(max_upload_size=50 * 1024 * 1024, max_download_size=50 * 1024 * 1024, caption_max_length=1024)
    channel = MagicMock(media_constraints=mc)
    queue_mgr = MagicMock()
    queue_mgr.submit = AsyncMock()
    queue_mgr.cancel_task = AsyncMock(return_value=True)

    # 1. Long video -> placeholder article with reply_markup
    long_pc = _make_content(
        type="video",
        duration=240,
        dimension={"width": 1920, "height": 1080, "rotate": 0},
        thumbnail="https://i.example.com/thumb.jpg",
        fallback_url="https://cdn.example.com/long.mp4",
        provider="ytdlp",
    )
    registry = MagicMock()
    registry.parse = AsyncMock(return_value=[long_pc])

    ctx = MagicMock()
    ctx.bot = MagicMock()
    ctx.bot.edit_message_text = AsyncMock()
    ctx.bot_data = {
        "provider_registry": registry,
        "telegram_channel": channel,
        "upload_queue_manager": queue_mgr,
    }

    iq = MagicMock(query=long_pc.url, from_user=MagicMock(id=42))
    iq.answer = AsyncMock()
    await bot_mod.inlineparse(MagicMock(inline_query=iq), ctx)
    payload = iq.answer.call_args.args[0]
    assert len(payload) == 1
    assert isinstance(payload[0], InlineQueryResultArticle)
    assert payload[0].id.startswith("inl:")
    assert payload[0].reply_markup is not None

    assert payload[0].input_message_content.parse_mode is None

    # User selects placeholder -> ChosenInlineResult submits inline upload task
    chosen = MagicMock(result_id=payload[0].id, inline_message_id="inl_msg_99", from_user=MagicMock(id=42))
    await bot_mod.chosen_inline_parse(MagicMock(chosen_inline_result=chosen), ctx)
    queue_mgr.submit.assert_awaited_once()
    submitted_task = queue_mgr.submit.call_args.args[0]
    assert submitted_task.inline_message_id == "inl_msg_99"
    assert submitted_task.is_inline is True

    # Non-owner cancel rejected, owner cancel succeeds
    token = payload[0].id.removeprefix("inl:")
    other_q = MagicMock(data=f"inlcancel:{token}", from_user=MagicMock(id=999), answer=AsyncMock())
    monkeypatch.setattr(bot_mod, "_get_admin_user_id", lambda: None)
    await bot_mod.inline_cancel_callback(MagicMock(callback_query=other_q), ctx)
    other_q.answer.assert_awaited_once_with("仅发起人可取消", show_alert=True)
    queue_mgr.cancel_task.assert_not_awaited()

    owner_q = MagicMock(data=f"inlcancel:{token}", from_user=MagicMock(id=42), answer=AsyncMock())
    await bot_mod.inline_cancel_callback(MagicMock(callback_query=owner_q), ctx)
    queue_mgr.cancel_task.assert_awaited_once_with(42, submitted_task.task_id)

    # 2. Short small video -> sent directly without placeholder
    short_pc = _make_content(
        type="video",
        duration=15,
        dimension={"width": 1280, "height": 720, "rotate": 0},
        thumbnail="https://i.example.com/thumb.jpg",
        fallback_url="https://cdn.example.com/short.mp4",
        meta={"estimated_size_bytes": 4 * 1024 * 1024},
        provider="ytdlp",
    )
    registry.parse = AsyncMock(return_value=[short_pc])
    iq2 = MagicMock(query=short_pc.url, from_user=MagicMock(id=42))
    iq2.answer = AsyncMock()
    await bot_mod.inlineparse(MagicMock(inline_query=iq2), ctx)
    payload2 = iq2.answer.call_args.args[0]
    assert len(payload2) == 1
    assert isinstance(payload2[0], InlineQueryResultVideo)

    # 3. Parse timeout -> placeholder returned immediately
    async def slow_parse(*args, **kwargs):
        await asyncio.sleep(5)

    monkeypatch.setattr(bot_mod, "_get_inline_parse_timeout", lambda: 0.01)
    registry.parse = AsyncMock(side_effect=slow_parse)
    iq3 = MagicMock(query="https://example.com/slow", from_user=MagicMock(id=42))
    iq3.answer = AsyncMock()
    await bot_mod.inlineparse(MagicMock(inline_query=iq3), ctx)
    payload3 = iq3.answer.call_args.args[0]
    assert len(payload3) == 1
    assert isinstance(payload3[0], InlineQueryResultArticle)
    assert payload3[0].id.startswith("inl:")


@pytest.mark.asyncio
async def test_inline_staging_timeout_and_cancel_safety(monkeypatch, tmp_path):
    import asyncio
    from pathlib import Path

    from telegram.error import TimedOut

    from biliparser.channel.telegram.uploader import (
        _MEDIA_UPLOAD_TIMEOUT,
        TelegramUploadQueueManager,
        TelegramUploadTask,
    )
    from biliparser.model import MediaConstraints

    mc = MediaConstraints(max_upload_size=50 * 1024 * 1024, max_download_size=50 * 1024 * 1024, caption_max_length=1024)
    mgr = TelegramUploadQueueManager(registry=MagicMock(), constraints=mc)
    video_file = tmp_path / "big.mp4"
    video_file.write_bytes(b"mp4data")
    pc = _make_content(type="video", duration=120, filenames=["big.mp4"], provider="ytdlp")

    monkeypatch.setattr("biliparser.channel.telegram.uploader.cache_media", AsyncMock())

    # 1. Pre-cancelled task never calls send_video
    bot1 = MagicMock()
    bot1.send_video = AsyncMock()
    bot1.edit_message_media = AsyncMock()
    task1 = TelegramUploadTask(
        user_id=777,
        context=None,
        bot=bot1,
        inline_message_id="im1",
        parsed_content=pc,
        media=[Path(video_file)],
        mediathumb=None,
        urls=[pc.url],
    )
    task1.cancel_event.set()
    with pytest.raises(asyncio.CancelledError):
        await mgr._upload_inline_media(task1)
    bot1.send_video.assert_not_awaited()

    # 2. Cancelled right after send_video returns still deletes staging message and skips edit_message_media
    bot2 = MagicMock()
    bot2.edit_message_media = AsyncMock()
    sent_msg = MagicMock()
    sent_msg.effective_attachment = MagicMock(file_id="fid_cancel")
    sent_msg.delete = AsyncMock()
    task2 = TelegramUploadTask(
        user_id=777,
        context=None,
        bot=bot2,
        inline_message_id="im2",
        parsed_content=pc,
        media=[Path(video_file)],
        mediathumb=None,
        urls=[pc.url],
    )

    async def _send_then_cancel(**kwargs):
        assert kwargs["read_timeout"] == _MEDIA_UPLOAD_TIMEOUT
        assert kwargs["write_timeout"] == _MEDIA_UPLOAD_TIMEOUT
        task2.cancel_event.set()
        return sent_msg

    bot2.send_video = AsyncMock(side_effect=_send_then_cancel)
    with pytest.raises(asyncio.CancelledError):
        await mgr._upload_inline_media(task2)
    sent_msg.delete.assert_awaited_once()
    bot2.edit_message_media.assert_not_awaited()

    # 3. TimedOut during staging upload does NOT retry blindly
    bot3 = MagicMock()
    bot3.edit_message_text = AsyncMock()
    task3 = TelegramUploadTask(
        user_id=777,
        context=None,
        bot=bot3,
        inline_message_id="im3",
        parsed_content=pc,
        media=[Path(video_file)],
        mediathumb=None,
        urls=[pc.url],
    )
    task3._staging_upload_started = True
    should_retry = await mgr._handle_upload_error(TimedOut("Timed out"), task3, attempt=1, max_retries=4)
    assert should_retry is False
    bot3.edit_message_text.assert_awaited_once()
    assert "停止重试" in bot3.edit_message_text.call_args.kwargs["text"]
