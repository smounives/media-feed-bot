"""Telegram inline query helpers: cache lookup, progressive placeholders, Cached*/URL results, answer-with-fallback."""

import asyncio
import os
import time
from dataclasses import dataclass, field
from uuid import uuid4

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQueryResultArticle,
    InlineQueryResultAudio,
    InlineQueryResultCachedAudio,
    InlineQueryResultCachedGif,
    InlineQueryResultCachedPhoto,
    InlineQueryResultCachedVideo,
    InlineQueryResultGif,
    InlineQueryResultPhoto,
    InlineQueryResultVideo,
    InputTextMessageContent,
)
from telegram.error import BadRequest

from ...model import ParsedContent
from ...provider.bilibili.api import referer_url
from ...uploader.download import dash_merged_filename
from ...utils import logger
from .uploader import get_cached_media_file_id

INLINE_QUERY_TIMEOUT_MESSAGE = "Query is too old and response timeout expired or query id is invalid"
INLINE_RESULT_ID_PREFIX = "inl:"
INLINE_CANCEL_CALLBACK_PREFIX = "inlcancel:"
INLINE_PENDING_TTL_SECONDS = 600.0
INLINE_PENDING_MAX_ITEMS = 500


def _get_env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(0.0, float(raw))
    except ValueError:
        return default


def _get_env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(0, int(raw))
    except ValueError:
        return default


@dataclass
class PendingInlineTask:
    """Metadata saved between InlineQuery and ChosenInlineResult."""

    token: str
    url: str
    user_id: int
    parsed_content: ParsedContent | None = None
    caption: str = ""
    created_at: float = field(default_factory=time.monotonic)


class PendingInlineStore:
    """Bounded in-memory TTL store for pending inline download placeholders."""

    def __init__(
        self,
        ttl_seconds: float = INLINE_PENDING_TTL_SECONDS,
        max_items: int = INLINE_PENDING_MAX_ITEMS,
    ) -> None:
        self._ttl_seconds = ttl_seconds
        self._max_items = max_items
        self._items: dict[str, PendingInlineTask] = {}

    def _prune(self, now: float) -> None:
        expired = [k for k, v in self._items.items() if (now - v.created_at) > self._ttl_seconds]
        for k in expired:
            del self._items[k]
        while len(self._items) >= self._max_items:
            oldest_key = min(self._items, key=lambda k: self._items[k].created_at)
            del self._items[oldest_key]

    def save(
        self,
        url: str,
        user_id: int,
        parsed_content: ParsedContent | None = None,
        caption: str = "",
    ) -> PendingInlineTask:
        now = time.monotonic()
        self._prune(now)
        token = uuid4().hex[:16]
        task = PendingInlineTask(
            token=token,
            url=url,
            user_id=user_id,
            parsed_content=parsed_content,
            caption=caption,
            created_at=now,
        )
        self._items[f"{INLINE_RESULT_ID_PREFIX}{token}"] = task
        return task

    def pop(self, result_id: str) -> PendingInlineTask | None:
        now = time.monotonic()
        item = self._items.pop(result_id, None)
        if item is None:
            return None
        if (now - item.created_at) > self._ttl_seconds:
            return None
        return item


def build_inline_progress_markup(token: str) -> InlineKeyboardMarkup:
    """Build inline keyboard required by Telegram so inline_message_id is supplied."""
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("取消下载", callback_data=f"{INLINE_CANCEL_CALLBACK_PREFIX}{token}")]]
    )


def _format_duration_brief(seconds: int) -> str:
    if seconds <= 0:
        return ""
    mins, secs = divmod(seconds, 60)
    hours, mins = divmod(mins, 60)
    if hours > 0:
        return f"{hours}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def build_inline_placeholder_result(
    task: PendingInlineTask,
    *,
    include_thumbnail: bool = True,
) -> InlineQueryResultArticle:
    """Build placeholder Article result that triggers ChosenInlineResult progress updates."""
    f = task.parsed_content
    if f is not None and f.media is not None:
        media = f.media
        raw_title = media.title or f.title or f.author.name or f.url
        title = f"📥 发送：{raw_title}"[:200]
        parts: list[str] = []
        if media.type == "video":
            parts.append("视频")
        elif media.type == "audio":
            parts.append("音频")
        else:
            parts.append("媒体")
        height = int((media.dimension or {}).get("height") or 0)
        if height > 0 and media.type == "video":
            parts.append(f"{height}p")
        dur_text = _format_duration_brief(int(media.duration or 0))
        if dur_text:
            parts.append(dur_text)
        est_bytes = int((media.meta or {}).get("estimated_size_bytes") or 0)
        if est_bytes > 0:
            parts.append(f"约 {est_bytes / (1024 * 1024):.1f} MB")
        parts.append("点击发送后实时显示下载/上传进度")
        description = " · ".join(parts)[:200]
        thumb_url = media.thumbnail if (include_thumbnail and media.thumbnail) else None
        initial_text = "⏳ 正在加入下载队列..."
    else:
        title = f"⏳ 准备解析：{task.url}"[:200]
        description = "点击发送，将实时显示解析/下载/上传进度并自动替换为媒体"
        thumb_url = None
        initial_text = "⏳ 正在解析链接..."

    return InlineQueryResultArticle(
        id=f"{INLINE_RESULT_ID_PREFIX}{task.token}",
        title=title,
        description=description,
        thumbnail_url=thumb_url,
        input_message_content=InputTextMessageContent(initial_text, parse_mode=None),
        reply_markup=build_inline_progress_markup(task.token),
    )


def video_cache_candidate_names(filenames: list[str], merge_streams: bool) -> list[str]:
    """Inline 视频缓存查找名，按优先级：原始文件名，DASH 合并名。"""
    if not filenames:
        return []
    names = [filenames[0]]
    if merge_streams:
        merged = dash_merged_filename(filenames[0])
        if merged != names[0]:
            names.append(merged)
    return names


def pad_cache_ids(urls: list[str], cache_ids: list[str | None]) -> list[str | None]:
    """保证每个 media url 都有一个 cache id 槽位（缺失时为 None）。"""
    padded: list[str | None] = list(cache_ids)
    if len(padded) < len(urls):
        padded.extend([None] * (len(urls) - len(padded)))
    return padded[: len(urls)]


async def resolve_cached_file_id(candidate_names: list[str]) -> str | None:
    """按候选名顺序查找，返回第一个命中的 file_id。"""
    for name in candidate_names:
        file_id = await get_cached_media_file_id(name)
        if file_id:
            return file_id
    return None


async def answer_inline_query(inline_query, results, fallback=None, article_fallback=None) -> None:
    """回答 inline query。缓存 file_id 不可用时回退 URL 结果；外部 URL 也被拒时回退文章卡片；超时不重试。"""
    candidates = [("primary", results)]
    if fallback is not None and fallback is not results:
        candidates.append(("url_fallback", fallback))
    if article_fallback is not None:
        candidates.append(("article_fallback", article_fallback))

    last_err: Exception | None = None
    for idx, (stage, payload) in enumerate(candidates):
        try:
            await inline_query.answer(payload, cache_time=0, is_personal=True)
            return
        except BadRequest as err:
            if INLINE_QUERY_TIMEOUT_MESSAGE in err.message:
                logger.error(f"{err} -> Inline请求超时")
                return
            last_err = err
            if idx + 1 < len(candidates):
                logger.warning(f"Inline {stage} 失败，尝试下一级回退: {err}")
                continue
            # Last chance: if an Article result failed due to an unreachable thumbnail_url, retry without thumbnails
            if any(
                isinstance(item, InlineQueryResultArticle) and getattr(item, "thumbnail_url", None) for item in payload
            ):
                stripped = [
                    InlineQueryResultArticle(
                        id=item.id,
                        title=item.title,
                        description=item.description,
                        input_message_content=item.input_message_content,
                        reply_markup=item.reply_markup,
                    )
                    if isinstance(item, InlineQueryResultArticle)
                    else item
                    for item in payload
                ]
                try:
                    await inline_query.answer(stripped, cache_time=0, is_personal=True)
                    return
                except BadRequest as err2:
                    if INLINE_QUERY_TIMEOUT_MESSAGE in err2.message:
                        return
                    last_err = err2
            logger.exception(last_err)
            raise last_err
        except Exception as err:
            logger.exception(err)
            raise err


def _is_bilibili_content(f: ParsedContent) -> bool:
    return f.provider in ("", "bilibili")


async def has_cached_media(f: ParsedContent) -> bool:
    """Return True if media already has a reusable Telegram file_id cached."""
    media = f.media
    if media is None or not media.urls:
        return False
    if media.type == "video":
        return bool(await resolve_cached_file_id(video_cache_candidate_names(media.filenames, media.merge_streams)))
    if media.type == "audio":
        return bool(await resolve_cached_file_id(media.filenames[:1]))
    if not media.filenames:
        return False
    cache_ids = list(await asyncio.gather(*[get_cached_media_file_id(fn) for fn in media.filenames]))
    return len(cache_ids) >= len(media.urls) and all(bool(cid) for cid in cache_ids[: len(media.urls)])


async def should_use_progressive_inline(f: ParsedContent) -> bool:
    """Decide whether inline mode should send a progress placeholder first or send directly.

    Already-cached media, images, and short/small direct-URL clips bypass the progress step
    for faster delivery. Longer, larger, HLS-only, or unsendable clips use progressive
    download -> upload -> edit_message_media replacement so Telegram inline sends never time out.
    """
    media = f.media
    if media is None or not media.urls:
        return False
    if media.type == "image":
        return False
    if await has_cached_media(f):
        return False

    max_video_duration = _get_env_int("INLINE_DIRECT_MAX_DURATION", 60)
    max_audio_duration = _get_env_int("INLINE_DIRECT_AUDIO_MAX_DURATION", 300)
    max_size_bytes = int(_get_env_float("INLINE_DIRECT_MAX_SIZE_MB", 15.0) * 1024 * 1024)
    duration = int(media.duration or 0)
    estimated_size = int((media.meta or {}).get("estimated_size_bytes") or 0)

    if media.type == "video":
        direct_url = (media.fallback_url or media.urls[0]) if _is_bilibili_content(f) else media.fallback_url
        if not direct_url or ".m3u8" in direct_url.lower() or not media.thumbnail:
            return True
        if max_size_bytes > 0 and estimated_size > max_size_bytes:
            return True
        if duration <= 0 or duration > max_video_duration:
            return True
        if estimated_size > 0:
            return False
        w = int((media.dimension or {}).get("width") or 0)
        h = int((media.dimension or {}).get("height") or 0)
        short_side = min(w, h) if (w > 0 and h > 0) else max(w, h)
        return not (
            (duration <= 30 and max(w, h) <= 1280) or (duration <= max_video_duration and 0 < short_side <= 720)
        )

    if media.type == "audio":
        direct_url = media.urls[0] if _is_bilibili_content(f) else media.fallback_url
        if not direct_url or ".m3u8" in direct_url.lower():
            return True
        if max_size_bytes > 0 and estimated_size > max_size_bytes:
            return True
        return duration <= 0 or duration > max_audio_duration

    return False


def _article_fallback(f: ParsedContent, caption: str) -> InlineQueryResultArticle:
    title = (f.media.title if f.media and f.media.title else "") or f.title or f.author.name or f.url
    desc = f"{f.author.name}: {f.content}" if f.author.name and f.content else (f.content or f.author.name or f.url)
    return InlineQueryResultArticle(
        id=uuid4().hex,
        title=title[:200],
        description=desc[:200],
        thumbnail_url=f.media.thumbnail if f.media and f.media.thumbnail else None,
        input_message_content=InputTextMessageContent(caption),
    )


def build_article_fallback(f: ParsedContent, caption: str) -> list[InlineQueryResultArticle]:
    """Build a single-article fallback result safe for any media item."""
    return [_article_fallback(f, caption)]


def _url_video_result(f: ParsedContent, caption: str):
    if _is_bilibili_content(f):
        inline_video_url = f.media.fallback_url or f.media.urls[0]
        if not f.media.thumbnail:
            return _article_fallback(f, caption)
        return InlineQueryResultVideo(
            id=uuid4().hex,
            caption=caption,
            title=f.media.title or f.title or f.url,
            description=f"{f.author.name}: {f.content}" if f.author.name else f.content,
            mime_type="video/mp4",
            thumbnail_url=f.media.thumbnail,
            video_url=referer_url(inline_video_url, f.url),
            video_duration=f.media.duration,
            video_width=f.media.dimension.get("width", 0),
            video_height=f.media.dimension.get("height", 0),
        )

    inline_video_url = f.media.fallback_url
    if not inline_video_url or ".m3u8" in inline_video_url.lower() or not f.media.thumbnail:
        return _article_fallback(f, caption)
    return InlineQueryResultVideo(
        id=uuid4().hex,
        caption=caption,
        title=f.media.title or f.title or f.url,
        description=f"{f.author.name}: {f.content}" if f.author.name else f.content,
        mime_type="video/mp4",
        thumbnail_url=f.media.thumbnail,
        video_url=inline_video_url,
        video_duration=f.media.duration,
        video_width=f.media.dimension.get("width", 0),
        video_height=f.media.dimension.get("height", 0),
    )


def _cached_video_result(cache_file_id: str, f: ParsedContent, caption: str) -> InlineQueryResultCachedVideo:
    return InlineQueryResultCachedVideo(
        id=uuid4().hex,
        video_file_id=cache_file_id,
        caption=caption,
        title=f.media.title or f.title or f.url,
        description=f"{f.author.name}: {f.content}" if f.author.name else f.content,
    )


def _url_audio_result(f: ParsedContent, caption: str):
    if _is_bilibili_content(f):
        return InlineQueryResultAudio(
            id=uuid4().hex,
            caption=caption,
            title=f.media.title,
            audio_duration=f.media.duration,
            audio_url=referer_url(f.media.urls[0], f.url),
            performer=f.author.name,
        )

    inline_audio_url = f.media.fallback_url
    if not inline_audio_url or ".m3u8" in inline_audio_url.lower():
        return _article_fallback(f, caption)
    return InlineQueryResultAudio(
        id=uuid4().hex,
        caption=caption,
        title=f.media.title or f.title or f.url,
        audio_duration=f.media.duration,
        audio_url=inline_audio_url,
        performer=f.author.name,
    )


def _cached_audio_result(cache_file_id: str, f: ParsedContent, caption: str) -> InlineQueryResultCachedAudio:
    return InlineQueryResultCachedAudio(
        id=uuid4().hex,
        audio_file_id=cache_file_id,
        caption=caption,
    )


def _url_image_result(mediaurl: str, f: ParsedContent, caption: str):
    if ".gif" in mediaurl:
        return InlineQueryResultGif(
            id=uuid4().hex,
            caption=caption,
            title=f"{f.author.name}: {f.content}" if f.author.name else f.content,
            gif_url=mediaurl,
            thumbnail_url=mediaurl,
        )
    if _is_bilibili_content(f):
        return InlineQueryResultPhoto(
            id=uuid4().hex,
            caption=caption,
            title=f.author.name,
            description=f.content,
            photo_url=mediaurl + "@1280w.jpg",
            thumbnail_url=mediaurl + "@512w_512h.jpg",
        )
    return InlineQueryResultPhoto(
        id=uuid4().hex,
        caption=caption,
        title=f.author.name or f.title or f.url,
        description=f.content,
        photo_url=mediaurl,
        thumbnail_url=f.media.thumbnail or mediaurl if f.media else mediaurl,
    )


def _cached_image_result(mediaurl: str, cache_file_id: str, f: ParsedContent, caption: str):
    if ".gif" in mediaurl:
        return InlineQueryResultCachedGif(
            id=uuid4().hex,
            gif_file_id=cache_file_id,
            caption=caption,
            title=f"{f.author.name}: {f.content}",
        )
    return InlineQueryResultCachedPhoto(
        id=uuid4().hex,
        photo_file_id=cache_file_id,
        caption=caption,
        title=f.author.name or f.title or f.url,
        description=f.content,
    )


async def build_media_inline_results(f: ParsedContent, caption: str) -> tuple[list, list]:
    """构建 (优先缓存的结果, 纯 URL 回退结果)。"""
    media = f.media
    if media is None:
        return [], []
    if media.type == "video":
        cache_file_id = await resolve_cached_file_id(video_cache_candidate_names(media.filenames, media.merge_streams))
        fallback = [_url_video_result(f, caption)]
        if cache_file_id:
            return [_cached_video_result(cache_file_id, f, caption)], fallback
        return fallback, fallback

    if media.type == "audio":
        cache_file_id = await resolve_cached_file_id(media.filenames[:1])
        fallback = [_url_audio_result(f, caption)]
        if cache_file_id:
            return [_cached_audio_result(cache_file_id, f, caption)], fallback
        return fallback, fallback

    cache_ids: list[str | None] = []
    if media.filenames:
        cache_ids = list(await asyncio.gather(*[get_cached_media_file_id(fn) for fn in media.filenames]))
    cache_ids = pad_cache_ids(media.urls, cache_ids)
    fallback = [_url_image_result(url, f, caption) for url in media.urls]
    primary = [
        _cached_image_result(url, cache_id, f, caption) if cache_id else _url_image_result(url, f, caption)
        for url, cache_id in zip(media.urls, cache_ids, strict=True)
    ]
    return primary, fallback
