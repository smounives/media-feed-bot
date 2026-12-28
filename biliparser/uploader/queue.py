"""
平台无关的上传队列骨架

UploadTask: 基类，context: Any 由各 channel 子类具体化
UploadQueueManager: 抽象基类，提供队列/worker/重试骨架，平台相关逻辑由子类实现
"""

import asyncio
import inspect
import threading
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx

from ..model import MediaConstraints, ParsedContent
from ..provider import ProviderRegistry
from ..storage.cache import RedisCache
from ..utils import logger
from .download import cleanup_medias, get_media_for_content

_UPLOAD_LOCK_TIMEOUT = 3600


@asynccontextmanager
async def _safe_upload_lock(key: str, timeout_seconds: int = _UPLOAD_LOCK_TIMEOUT) -> AsyncIterator[Any]:
    """Acquire Redis upload lock and ignore expiry errors during release."""
    lock = RedisCache().lock(key, timeout=timeout_seconds)
    await lock.__aenter__()
    try:
        yield lock
    finally:
        try:
            await lock.__aexit__(None, None, None)
        except Exception as err:
            logger.warning(f"释放上传锁时忽略异常 ({key}): {err}")


@dataclass
class UploadTask:
    """上传任务基类 — context 由各 channel 子类具体化"""

    user_id: int
    context: Any  # Telegram: Message; Discord: TextChannel + Message; etc.
    parsed_content: ParsedContent
    media: list[Path | str]
    mediathumb: Path | str | None
    urls: list[str]
    task_type: str = "parse"
    fetch_mode: str | None = None
    extra: dict | None = None
    task_id: str = field(default_factory=lambda: uuid4().hex)
    cancelled: bool = False
    cancel_event: threading.Event = field(default_factory=threading.Event, repr=False)
    skip_cache: bool = False
    force_download: bool = False

    async def report_progress(self, text: str, *, force: bool = False) -> None:
        """Report human-readable stage progress (implemented by channel subclasses)."""
        return


class UploadQueueManager(ABC):
    """上传队列管理器抽象基类

    子类需实现：
    - _do_upload(task) → Any        平台特定的发送逻辑
    - _do_cache(content, result)    平台特定的缓存逻辑
    - _handle_upload_error(...)     可 override，处理平台特定异常（默认处理 httpx + 通用异常）
    """

    def __init__(
        self,
        registry: ProviderRegistry,
        constraints: MediaConstraints,
        max_workers: int = 4,
        max_user_tasks: int = 5,
        max_queue_size: int = 200,
    ):
        self.registry = registry
        self.constraints = constraints
        self.queue: asyncio.Queue[UploadTask] = asyncio.Queue(maxsize=max_queue_size)
        self.max_workers = max_workers
        self.max_user_tasks = max_user_tasks
        self.active_tasks: dict[int, dict[str, UploadTask]] = {}
        self.processing_tasks: dict[int, dict[str, asyncio.Task]] = {}
        self.workers: list[asyncio.Task] = []
        self._lock = asyncio.Lock()

    # ── 抽象方法（子类必须实现） ──────────────────────────────────────────────

    @abstractmethod
    async def _do_upload(self, task: UploadTask) -> Any:
        """执行平台特定的发送操作，返回平台响应对象（用于缓存），fetch 任务返回 None"""

    @abstractmethod
    async def _do_cache(self, content: ParsedContent, result: Any) -> None:
        """将平台响应中的媒体标识缓存起来"""

    # ── 可 override 的生命周期/错误处理钩子 ─────────────────────────────────────

    async def _on_task_cancelled(self, task: UploadTask) -> None:
        """任务被取消后的清理钩子。"""
        return

    async def _on_task_aborted(self, task: UploadTask, err: Exception | None = None) -> None:
        """任务彻底失败放弃后的清理钩子。"""
        return

    async def _handle_upload_error(self, err: Exception, task: UploadTask, attempt: int, max_retries: int) -> bool:
        """处理上传错误，返回 True 表示应重试，False 表示放弃。子类可 override 处理平台特定异常。"""
        if isinstance(err, httpx.HTTPError):
            logger.error(f"任务 {task.task_id[:8]} 第 {attempt}/{max_retries} 次网络错误: {err}")
            return True
        logger.exception(f"任务 {task.task_id[:8]} 第 {attempt}/{max_retries} 次未预期异常: {err}")
        return False

    # ── 队列管理 ──────────────────────────────────────────────────────────────

    async def submit(self, task: UploadTask) -> None:
        async with self._lock:
            if task.user_id not in self.active_tasks:
                self.active_tasks[task.user_id] = {}
            user_tasks = self.active_tasks[task.user_id]
            if len(user_tasks) >= self.max_user_tasks:
                logger.warning(f"用户 {task.user_id} 的任务数已达上限 ({self.max_user_tasks})，丢弃新任务")
                return
            for existing_task in user_tasks.values():
                if existing_task.urls == task.urls and existing_task.task_type == task.task_type:
                    logger.info(f"用户 {task.user_id} 提交了重复的任务，忽略")
                    return
            self.active_tasks[task.user_id][task.task_id] = task
        await self.queue.put(task)
        logger.info(
            f"任务 {task.task_id[:8]} 已提交 (用户: {task.user_id}, 类型: {task.task_type}), 队列深度: {self.queue.qsize()}"
        )

    async def cancel_user_tasks(self, user_id: int) -> int:
        async with self._lock:
            cancelled_count = 0
            if user_id in self.active_tasks:
                for active_task in self.active_tasks[user_id].values():
                    active_task.cancelled = True
                    active_task.cancel_event.set()
            if user_id in self.processing_tasks:
                for task in self.processing_tasks[user_id].values():
                    task.cancel()
                    cancelled_count += 1
                del self.processing_tasks[user_id]
            if user_id in self.active_tasks:
                # Avoid double-counting tasks that are both in active_tasks and processing_tasks
                cancelled_count = max(cancelled_count, len(self.active_tasks[user_id]))
                for queued_task in list(self.active_tasks[user_id].values()):
                    await self._on_task_cancelled(queued_task)
                del self.active_tasks[user_id]
            if cancelled_count > 0:
                logger.info(f"用户 {user_id} 手动取消了 ({cancelled_count} 个任务)")
            return cancelled_count

    async def cancel_task(self, user_id: int, task_id: str) -> bool:
        cancelled_task: UploadTask | None = None
        async with self._lock:
            user_active = self.active_tasks.get(user_id)
            if user_active and task_id in user_active:
                cancelled_task = user_active.pop(task_id)
                cancelled_task.cancelled = True
                cancelled_task.cancel_event.set()
                if not user_active:
                    del self.active_tasks[user_id]
            user_proc = self.processing_tasks.get(user_id)
            if user_proc and task_id in user_proc:
                proc = user_proc.pop(task_id)
                proc.cancel()
                if not user_proc:
                    del self.processing_tasks[user_id]
        if cancelled_task is None:
            return False
        await self._on_task_cancelled(cancelled_task)
        logger.info(f"用户 {user_id} 取消了任务 {task_id[:8]}")
        return True

    async def get_user_tasks(self, user_id: int) -> list[str]:
        async with self._lock:
            tasks = self.active_tasks.get(user_id, {})
            return [f"{t.parsed_content.url} (ID: {t.task_id[:8]})" for t in tasks.values()]

    # ── Worker 生命周期 ───────────────────────────────────────────────────────

    async def _cleanup_stale_locks(self) -> None:
        try:
            cache = RedisCache()
            if hasattr(cache, "scan_iter"):
                stale = [key async for key in cache.scan_iter("upload_lock:*")]
                if stale:
                    await cache.delete(*stale)
                    logger.info(f"清理了 {len(stale)} 个遗留上传锁")
            elif hasattr(cache, "cache") and isinstance(cache.cache, dict):
                stale = [k for k in list(cache.cache) if isinstance(k, str) and k.startswith("upload_lock:")]
                for k in stale:
                    await cache.delete(k)
        except Exception as err:
            logger.warning(f"清理遗留上传锁失败: {err}")

    async def start_workers(self) -> None:
        await self._cleanup_stale_locks()
        for i in range(self.max_workers):
            worker = asyncio.create_task(self._worker(i))
            self.workers.append(worker)
        logger.info(f"启动了 {self.max_workers} 个上传 Worker")

    async def stop_workers(self) -> None:
        for worker in self.workers:
            worker.cancel()
        await asyncio.gather(*self.workers, return_exceptions=True)
        logger.info("所有上传 Worker 已停止")

    async def _worker(self, worker_id: int) -> None:
        logger.info(f"上传 Worker {worker_id} 启动")
        while True:
            try:
                task = await self.queue.get()
                async with self._lock:
                    user_tasks = self.active_tasks.get(task.user_id, {})
                    if task.task_id not in user_tasks:
                        self.queue.task_done()
                        continue
                process_task = asyncio.create_task(self._process_upload(task))
                async with self._lock:
                    if task.user_id not in self.processing_tasks:
                        self.processing_tasks[task.user_id] = {}
                    self.processing_tasks[task.user_id][task.task_id] = process_task
                try:
                    await process_task
                except asyncio.CancelledError:
                    if not process_task.cancelled():
                        raise
                finally:
                    async with self._lock:
                        if (
                            task.user_id in self.processing_tasks
                            and task.task_id in self.processing_tasks[task.user_id]
                        ):
                            del self.processing_tasks[task.user_id][task.task_id]
                            if not self.processing_tasks[task.user_id]:
                                del self.processing_tasks[task.user_id]
                async with self._lock:
                    if task.user_id in self.active_tasks and task.task_id in self.active_tasks[task.user_id]:
                        del self.active_tasks[task.user_id][task.task_id]
                        if not self.active_tasks[task.user_id]:
                            del self.active_tasks[task.user_id]
                self.queue.task_done()
            except asyncio.CancelledError:
                logger.info(f"Worker {worker_id} 被取消")
                break
            except Exception as e:
                logger.exception(f"Worker {worker_id} 异常: {e}")
                self.queue.task_done()

    # ── 上传流程 ──────────────────────────────────────────────────────────────

    async def _process_upload(self, task: UploadTask) -> None:
        MAX_RETRIES = 4  # noqa: N806
        for attempt in range(1, MAX_RETRIES + 1):
            async with self._lock:
                if task.task_id not in self.active_tasks.get(task.user_id, {}):
                    return
            success = await self._try_upload_once(task, attempt, MAX_RETRIES)
            if success:
                return
            if attempt < MAX_RETRIES and not await self._retry_parse_url(task):
                await self._on_task_aborted(task, RuntimeError("重新解析链接失败"))
                break

    async def _retry_parse_url(self, task: UploadTask) -> bool:
        """重新解析 URL，使用构造时注入的 registry"""
        try:
            logger.info(f"任务 {task.task_id[:8]} 正在重新解析 URL: {task.parsed_content.url}")
            target_url = task.parsed_content.source_url or task.parsed_content.url
            results = await self.registry.parse([target_url], self.constraints, extra=task.extra)
            if results and not isinstance(results[0], Exception):
                task.parsed_content = results[0]
                return True
            logger.error(f"任务 {task.task_id[:8]} 重新解析失败")
            return False
        except Exception as e:
            logger.exception(f"任务 {task.task_id[:8]} 重新解析时发生异常: {e}")
            return False

    async def _prepare_task_media(self, task: UploadTask) -> tuple[list, Path | str | None, list[Path]]:
        f = task.parsed_content
        if task.force_download and f.media is not None:
            f.media.need_download = True
        cache_lookup = None if task.skip_cache else self._cache_lookup
        is_fetch_task = task.task_type == "fetch"
        no_media = is_fetch_task and task.fetch_mode == "cover"
        compression = not is_fetch_task

        if f.provider and f.provider != "bilibili":
            provider = self.registry.get_provider(f.provider)
            if provider is not None:
                kwargs: dict[str, Any] = {
                    "cache_lookup": cache_lookup,
                    "no_media": no_media,
                    "compression": compression,
                    "progress_callback": task.report_progress,
                    "cancel_event": task.cancel_event,
                }
                sig = inspect.signature(provider.prepare_media)
                has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
                supported_kwargs = kwargs if has_var_kw else {k: v for k, v in kwargs.items() if k in sig.parameters}
                prepared = await provider.prepare_media(
                    f,
                    self.constraints,
                    **supported_kwargs,
                )
                return prepared.files, prepared.thumbnail, prepared.cleanup_paths

        media, mediathumb = await get_media_for_content(
            f,
            compression=compression,
            media_check_ignore=is_fetch_task,
            no_media=no_media,
            cache_lookup=cache_lookup,
            progress_callback=task.report_progress,
            cancel_event=task.cancel_event,
        )
        return media, mediathumb, []

    async def _try_upload_once(self, task: UploadTask, attempt: int, max_retries: int) -> bool:
        f = task.parsed_content
        medias: list[Path | str] = []
        try:
            async with _safe_upload_lock(f"upload_lock:{f.url}"):
                media, mediathumb, extra_cleanup = await self._prepare_task_media(task)
                medias.extend(extra_cleanup)

                # 无媒体时用 thumbnail 代替（仅图片类型）
                if not media and mediathumb and f.media and f.media.type not in ["video", "audio"]:
                    media = [mediathumb]
                    mediathumb = None  # 已并入 media，避免重复加入 medias

                task.media = media or []
                task.mediathumb = mediathumb

                # 收集所有需要在 finally 中清理的本地文件
                medias.extend(m for m in task.media if isinstance(m, Path))
                if isinstance(mediathumb, Path):
                    medias.append(mediathumb)

                if task.cancelled or task.cancel_event.is_set():
                    raise asyncio.CancelledError
                result = await self._do_upload(task)
                if result is not None:
                    await self._do_cache(f, result)
                logger.info(f"任务 {task.task_id[:8]} 上传成功 (尝试 {attempt}/{max_retries})")
                return True

        except asyncio.CancelledError:
            task.cancelled = True
            task.cancel_event.set()
            await self._on_task_cancelled(task)
            raise
        except Exception as err:
            should_retry = await self._handle_upload_error(err, task, attempt, max_retries)
            if not should_retry or attempt >= max_retries:
                await self._on_task_aborted(task, err)
            return not should_retry
        finally:
            cleanup_medias(medias)

    async def _cache_lookup(self, filename: str) -> str | None:
        """默认缓存查询：无实现，子类可 override 提供平台特定缓存"""
        return None
