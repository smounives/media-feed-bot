"""
Telegram 专属上传逻辑

TelegramUploadTask: 在基类 UploadTask 上增加 message / status_message 字段与节流进度报告
TelegramUploadQueueManager: 实现 _do_upload/_do_cache/_handle_upload_error
"""

import asyncio
import contextlib
import html
import re
import time
from dataclasses import dataclass, field
from typing import Any

from telegram import InputMediaDocument, InputMediaPhoto, InputMediaVideo, Message
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest, NetworkError, RetryAfter

from ...model import ParsedContent
from ...provider.ytdlp import YtDlpException, format_error_with_cookies_hint
from ...storage.models import TelegramFileCache
from ...uploader.download import cleanup_medias, dash_merged_filename
from ...uploader.queue import UploadQueueManager, UploadTask
from ...utils import logger
from .formatting import format_caption_for_telegram

BILIBILI_SHARE_URL_REGEX = r"(?i)【.*】 https://[\w\.]*?(?:bilibili\.com|b23\.tv|bili2?2?3?3?\.cn)\S+"


DOCUMENT_CACHE_PREFIX = "document:"


def attachment_kind(attachment) -> str:
    """Telegram 附件类型名：Video/Audio/Animation/PhotoSize/Document 等。"""
    if isinstance(attachment, tuple):
        return "PhotoSize"
    if attachment is None:
        return ""
    return type(attachment).__name__


def pick_attachment_for_cache(attachment):
    """PhotoSize 元组取最大尺寸（最后一个）。"""
    if isinstance(attachment, tuple):
        return attachment[-1] if attachment else None
    return attachment


def cache_key_for_attachment(filename: str, attachment) -> str:
    """Document 使用独立键，避免覆盖 Video/Photo 等原生媒体缓存。"""
    if attachment_kind(attachment) == "Document":
        return f"{DOCUMENT_CACHE_PREFIX}{filename}"
    return filename


async def get_cached_media_file_id(filename: str) -> str | None:
    file = await TelegramFileCache.get_or_none(mediafilename=filename)
    if file:
        return file.file_id
    return None


async def cache_media(mediafilename: str, file) -> None:
    file = pick_attachment_for_cache(file)
    if not file:
        return
    try:
        key = cache_key_for_attachment(mediafilename, file)
        await TelegramFileCache.update_or_create(mediafilename=key, defaults=dict(file_id=file.file_id))
    except Exception as e:
        logger.exception(e)


def _is_cached_file_id(item: Any) -> bool:
    return isinstance(item, str) and bool(item) and not item.startswith(("http://", "https://"))


async def invalidate_cached_media(filenames: list[str] | None = None, media: list | None = None) -> None:
    """删除失效的 Telegram file_id 缓存记录。"""
    keys: set[str] = set()
    for fn in filenames or []:
        if not fn:
            continue
        merged = dash_merged_filename(fn)
        keys.update(
            {
                fn,
                f"{DOCUMENT_CACHE_PREFIX}{fn}",
                merged,
                f"{DOCUMENT_CACHE_PREFIX}{merged}",
            }
        )
    file_ids = [item for item in (media or []) if _is_cached_file_id(item)]
    if not keys and not file_ids:
        return
    try:
        if keys:
            await TelegramFileCache.filter(mediafilename__in=list(keys)).delete()
        if file_ids:
            await TelegramFileCache.filter(file_id__in=file_ids).delete()
    except Exception as e:
        logger.warning(f"清理失效 Telegram 缓存失败: {e}")


@dataclass
class TelegramUploadTask(UploadTask):
    """在基类基础上增加 Telegram Message 引用及实时进度更新"""

    message: Message | None = field(default=None)
    status_message: Message | None = field(default=None)
    _progress_lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)
    _last_progress_text: str = field(default="", init=False, repr=False)
    _last_progress_at: float = field(default=0.0, init=False, repr=False)
    _progress_cooldown_until: float = field(default=0.0, init=False, repr=False)
    _progress_closed: bool = field(default=False, init=False, repr=False)
    _error_reported: bool = field(default=False, init=False, repr=False)

    def __post_init__(self) -> None:
        if self.message is None and isinstance(self.context, Message):
            self.message = self.context

    async def report_progress(self, text: str, *, force: bool = False) -> None:
        """Edit Telegram status_message with throttling and FloodWait protection."""
        if self.status_message is None or self._progress_closed or self.cancelled or not text:
            return
        async with self._progress_lock:
            if self.status_message is None or self._progress_closed or self.cancelled:
                return
            if text == self._last_progress_text:
                return
            now = time.monotonic()
            if now < self._progress_cooldown_until:
                return
            min_interval = 1.0 if force else 3.5
            if self._last_progress_at > 0 and (now - self._last_progress_at) < min_interval:
                return
            try:
                await self.status_message.edit_text(html.escape(text), parse_mode=ParseMode.HTML)
                self._last_progress_text = text
                self._last_progress_at = time.monotonic()
            except RetryAfter as err:
                self._progress_cooldown_until = time.monotonic() + float(err.retry_after) + 1.0
            except BadRequest as err:
                msg_lower = err.message.lower()
                if "message is not modified" in msg_lower:
                    self._last_progress_text = text
                elif "message to edit not found" in msg_lower or "message can't be edited" in msg_lower:
                    self._progress_closed = True
                else:
                    logger.debug(f"进度消息更新失败 (BadRequest): {err}")
            except Exception as err:
                logger.debug(f"进度消息更新异常: {err}")

    async def close_progress(self) -> None:
        async with self._progress_lock:
            self._progress_closed = True


class TelegramUploadQueueManager(UploadQueueManager):
    """Telegram 专属上传队列管理器"""

    async def _cache_lookup(self, filename: str) -> str | None:
        return await get_cached_media_file_id(filename)

    async def _delete_status_message(self, task: TelegramUploadTask) -> None:
        await task.close_progress()
        if task.status_message is not None:
            with contextlib.suppress(Exception):
                await task.status_message.delete()
            task.status_message = None

    async def _on_task_cancelled(self, task: UploadTask) -> None:
        if isinstance(task, TelegramUploadTask):
            await self._delete_status_message(task)

    async def _on_task_aborted(self, task: UploadTask, err: Exception | None = None) -> None:
        if isinstance(task, TelegramUploadTask):
            await self._delete_status_message(task)
            if err is not None and not task._error_reported and task.message is not None:
                task._error_reported = True
                with contextlib.suppress(Exception):
                    await task.message.reply_text(
                        html.escape(f"媒体处理失败：{format_error_with_cookies_hint(err)}"),
                        parse_mode=ParseMode.HTML,
                    )

    async def _do_upload(self, task: UploadTask) -> Any:
        assert isinstance(task, TelegramUploadTask)
        try:
            await task.report_progress("📤 正在上传媒体到 Telegram...", force=True)
            if task.task_type == "fetch":
                await self._process_fetch_task(task)
                return None
            result = await self._upload_media(task)
            await self._try_delete_share_message(task)
            return result
        finally:
            await self._delete_status_message(task)

    async def _do_cache(self, content: ParsedContent, result: Any) -> None:
        await self._cache_upload_result(content, result)

    async def _handle_upload_error(self, err: Exception, task: UploadTask, attempt: int, max_retries: int) -> bool:
        """返回 True 表示应重试，False 表示放弃"""
        assert isinstance(task, TelegramUploadTask)
        f = task.parsed_content
        message = task.message

        if isinstance(err, YtDlpException):
            logger.warning(f"任务 {task.task_id[:8]} yt-dlp 处理失败: {err}")
            await self._delete_status_message(task)
            task._error_reported = True
            if message:
                with contextlib.suppress(Exception):
                    await message.reply_text(
                        html.escape(format_error_with_cookies_hint(err)), parse_mode=ParseMode.HTML
                    )
            return False

        if isinstance(err, BadRequest):
            if (
                "Not enough rights to send" in err.message
                or "Need administrator rights in the channel chat" in err.message
            ):
                task._error_reported = True
                if message:
                    await message.chat.leave()
                return False
            if any(x in err.message for x in ["Topic_deleted", "Topic_closed", "Message thread not found"]):
                task._error_reported = True
                return False
            if "Request Entity Too Large" in err.message:
                logger.warning(f"任务 {task.task_id[:8]} 文件超过 Telegram 上传限制: {err}")
                task._error_reported = True
                if message:
                    with contextlib.suppress(Exception):
                        await message.reply_text("媒体文件过大，超过 Telegram 上传大小限制", parse_mode=ParseMode.HTML)
                return False
            logger.error(f"任务 {task.task_id[:8]} 第 {attempt}/{max_retries} 次上传失败 (BadRequest): {err}")
            used_cached_file_id = any(_is_cached_file_id(item) for item in task.media)
            if used_cached_file_id:
                await invalidate_cached_media(f.media.filenames if f.media else None, task.media)
                task.skip_cache = True
            task.force_download = True
            if f.media:
                f.media.need_download = True
            return True

        if isinstance(err, RetryAfter):
            await task.report_progress(f"⏳ 触发 Telegram 限流，等待 {err.retry_after}s 后重试...", force=True)
            await asyncio.sleep(err.retry_after)
            return True

        if isinstance(err, NetworkError):
            logger.error(f"任务 {task.task_id[:8]} 第 {attempt}/{max_retries} 次网络错误: {err}")
            return True

        return await super()._handle_upload_error(err, task, attempt, max_retries)

    async def _upload_media(self, task: TelegramUploadTask) -> Any:
        f = task.parsed_content
        message = task.message
        media = task.media
        mediathumb = task.mediathumb

        caption = format_caption_for_telegram(f, self.constraints)

        if not media or not f.media or not message:
            if message:
                await message.reply_text(caption)
            return None

        if f.media.type == "video":
            result = await message.reply_video(
                media[0],
                caption=caption,
                supports_streaming=True,
                thumbnail=mediathumb,
                duration=f.media.duration,
                filename=f.media.filenames[0] if f.media.filenames else None,
                width=f.media.dimension.get("width", 0),
                height=f.media.dimension.get("height", 0),
            )
        elif f.media.type == "audio":
            result = await message.reply_audio(
                media[0],
                caption=caption,
                duration=f.media.duration,
                performer=f.author.name,
                thumbnail=mediathumb,
                title=f.media.title,
                filename=f.media.filenames[0] if f.media.filenames else None,
            )
        elif len(f.media.urls) == 1:
            if ".gif" in f.media.urls[0]:
                result = await message.reply_animation(
                    media[0],
                    caption=caption,
                    filename=f.media.filenames[0] if f.media.filenames else None,
                )
            else:
                result = await message.reply_photo(
                    media[0],
                    caption=caption,
                    filename=f.media.filenames[0] if f.media.filenames else None,
                )
        else:
            result = await self._upload_media_group(message, f, media, mediathumb, caption)

        return result

    async def _upload_media_group(
        self, message: Message, f: ParsedContent, media: list, mediathumb: Any, caption: str
    ) -> tuple:
        if len(f.media.urls) <= 10:
            splits = [(media, f.media.urls, f.media.filenames)]
        else:
            mid = len(f.media.urls) // 2
            splits = [
                (media[:mid], f.media.urls[:mid], f.media.filenames[:mid]),
                (media[mid:], f.media.urls[mid:], f.media.filenames[mid:]),
            ]
        result = tuple()
        for sub_media, sub_urls, sub_fns in splits:
            sub_result = await message.reply_media_group(
                [
                    (
                        InputMediaVideo(img, caption=caption, filename=fn, supports_streaming=True)
                        if ".gif" in mu
                        else InputMediaPhoto(img, caption=caption, filename=fn)
                    )
                    for img, mu, fn in zip(sub_media, sub_urls, sub_fns, strict=False)
                ],
            )
            result += sub_result
        await message.reply_text(caption)
        return result

    async def _cache_upload_result(self, f: ParsedContent, result: Any) -> None:
        if result is None or not f.media or not f.media.filenames:
            return
        if isinstance(result, tuple):
            for filename, item in zip(f.media.filenames, result, strict=False):
                await cache_media(filename, item.effective_attachment)
        else:
            await cache_media(f.media.filenames[0], result.effective_attachment)

    async def _process_fetch_task(self, task: TelegramUploadTask) -> None:
        f = task.parsed_content
        message = task.message

        if not message or not f.media or not f.media.urls:
            return

        caption = format_caption_for_telegram(f, self.constraints)
        # Media preparation and the per-content lock are owned by the base
        # UploadQueueManager. Fetch tasks only format and send the prepared media.
        medias = list(task.media)
        mediathumb = task.mediathumb
        try:
            if mediathumb:
                medias.insert(0, mediathumb)
                mediafilenames = [f.media.thumbnail_filename, *f.media.filenames]
            else:
                mediafilenames = f.media.filenames

            if len(medias) == 1:
                result = await message.reply_document(
                    document=medias[0],
                    caption=caption,
                    filename=mediafilenames[0],
                )
                await cache_media(mediafilenames[0], result.effective_attachment)
            else:
                if len(medias) <= 10:
                    splits = [(medias, mediafilenames)]
                else:
                    mid = len(medias) // 2
                    splits = [
                        (medias[:mid], mediafilenames[:mid]),
                        (medias[mid:], mediafilenames[mid:]),
                    ]
                result = ()
                for sub_m, sub_fn in splits:
                    sub_result = await message.reply_media_group(
                        [InputMediaDocument(m, filename=fn) for m, fn in zip(sub_m, sub_fn, strict=False)],
                    )
                    result += sub_result
                await message.reply_text(caption)
                for filename, item in zip(mediafilenames, result, strict=False):
                    await cache_media(filename, item.effective_attachment)
        except Exception as err:
            logger.exception(f"fetch 任务失败: {err} - {f.url}")
            raise  # 让 _try_upload_once 的错误处理感知到失败
        finally:
            cleanup_medias(medias)

    async def _try_delete_share_message(self, task: TelegramUploadTask) -> None:
        message = task.message
        if not message:
            return
        urls = task.urls
        try:
            if (
                len(urls) == 1
                and message.chat.type != ChatType.CHANNEL
                and not message.reply_to_message
                and message.text is not None
                and not message.is_automatic_forward
            ):
                match = re.match(BILIBILI_SHARE_URL_REGEX, message.text)
                if urls[0] == message.text or (match and match.group(0) == message.text):
                    await message.delete()
        except Exception as e:
            logger.debug(f"无法删除消息: {e}")
