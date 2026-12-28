"""
平台无关的媒体下载逻辑

提供给所有 channel 复用：get_media, handle_dash_media, get_media_for_content, cleanup_medias

cache_lookup: 可选的缓存查询函数，签名为 async (filename: str) -> str | None
  由调用方注入（如 Telegram channel 注入 TelegramFileCache 查询）
  不传则跳过缓存查询，始终重新下载
"""

import asyncio
import os
import re
import subprocess
import threading
import time
from collections.abc import Callable, Coroutine
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from async_timeout import timeout
from tqdm import tqdm

from ..model import ParsedContent
from ..provider.bilibili.api import BILIBILI_DESKTOP_HEADER, CACHES_TIMER, referer_url
from ..provider.bilibili.urls import IMAGE_HOSTS, checked_stream
from ..utils import compress, logger
from .progress import ProgressCallback, SyncProgressBridge, format_download_progress
from .video_postprocess import PostprocessCancelled, ensure_apple_hevc

LOCAL_MEDIA_FILE_PATH = Path(os.environ.get("LOCAL_TEMP_FILE_PATH", str(Path.cwd()))) / ".tmp"
LOCAL_MODE = bool(os.environ.get("LOCAL_MODE", False))

_RANGE_CHUNK_SIZE = 10 * 1024 * 1024  # 10 MiB; 部分 B 站 CDN（如 Akamai）拒绝无 Range 或开放式 Range
_CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+|\*)$", re.IGNORECASE)
_RANGE_REQUIRED_HOSTS = ("bilivideo.com", "bilivideo.cn", "akamaized.net")

CacheLookup = Callable[[str], Coroutine[None, None, str | None]]
StreamProgressHook = Callable[[int, int], Coroutine[Any, Any, None]]


def _effective_size_limit() -> int:
    default_limit = 2 * 1024 * 1024 * 1024 if LOCAL_MODE else 50 * 1024 * 1024
    try:
        return int(os.environ.get("VIDEO_SIZE_LIMIT", default_limit))
    except ValueError:
        return default_limit


def _needs_range_chunks(url: str) -> bool:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    if any(host == h or host.endswith("." + h) for h in _RANGE_REQUIRED_HOSTS):
        return True
    return parsed.path.lower().endswith(".m4s")


def _parse_content_range(value: str | None) -> tuple[int, int, int] | None:
    if not value:
        return None
    match = _CONTENT_RANGE_RE.match(value.strip())
    if not match:
        return None
    start = int(match.group(1))
    end = int(match.group(2))
    total = int(match.group(3)) if match.group(3) != "*" else 0
    return start, end, total


def dash_merged_filename(filename: str) -> str:
    """DASH 音视频合并后的缓存/落盘文件名。"""
    return Path(filename).stem + "_merged.mp4"


def cleanup_medias(medias) -> None:
    """删除临时下载的媒体文件（Path 类型），跳过字符串（file_id）"""
    for item in medias:
        if isinstance(item, Path):
            item.unlink(missing_ok=True)


async def _write_stream_chunks(
    response,
    file,
    pbar: tqdm,
    downloaded: int,
    total: int,
    start_time: float,
    last_emit: list[float],
    cancel_event: threading.Event | None,
    stream_progress_hook: StreamProgressHook | None,
    progress_callback: ProgressCallback | None,
) -> tuple[int, int]:
    chunk_bytes = 0
    async for chunk in response.aiter_bytes():
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError
        file.write(chunk)
        chunk_len = len(chunk)
        chunk_bytes += chunk_len
        downloaded += chunk_len
        pbar.update(chunk_len)
        now = time.monotonic()
        if stream_progress_hook is not None:
            await stream_progress_hook(downloaded, total)
        elif progress_callback is not None and now - last_emit[0] >= 2.5:
            last_emit[0] = now
            elapsed = max(0.001, now - start_time)
            speed = downloaded / elapsed
            eta = (total - downloaded) / speed if total > downloaded and speed > 0 else None
            await progress_callback(format_download_progress("正在下载媒体...", downloaded, total or None, speed, eta))
    return downloaded, chunk_bytes


async def _download_with_range_chunks(
    client: httpx.AsyncClient,
    url: str,
    referer,
    filename: str,
    temp_media: Path,
    base_header: dict[str, str],
    cancel_event: threading.Event | None,
    stream_progress_hook: StreamProgressHook | None,
    progress_callback: ProgressCallback | None,
    chunk_size: int | None = None,
) -> None:
    effective_chunk_size = _RANGE_CHUNK_SIZE if chunk_size is None else chunk_size
    offset = 0
    total = 0
    start_time = time.monotonic()
    last_emit = [0.0]
    file = None
    pbar = None
    try:
        while True:
            end_req = offset + effective_chunk_size - 1
            if total > 0:
                end_req = min(end_req, total - 1)
            header = base_header.copy()
            header["Range"] = f"bytes={offset}-{end_req}"
            async with client.stream("GET", url, headers=header) as response:
                if offset == 0:
                    logger.info(f"下载开始: {url}")
                    if response.status_code not in (200, 206):
                        raise httpx.HTTPStatusError(
                            f"媒体文件获取错误: {response.status_code} {url}->{referer}",
                            request=response.request,
                            response=response,
                        )
                elif response.status_code != 206:
                    raise httpx.HTTPStatusError(
                        f"媒体分片获取错误: {response.status_code} {url}->{referer}",
                        request=response.request,
                        response=response,
                    )

                content_type = response.headers.get("content-type")
                if content_type is None:
                    raise httpx.HTTPStatusError(
                        f"媒体文件获取错误: 无法获取 content-type {url}->{referer}",
                        request=response.request,
                        response=response,
                    )
                mediatype = content_type.split("/")
                if mediatype[0] not in ["video", "audio", "application"]:
                    raise ValueError(f"媒体文件类型错误: {mediatype} {url}->{referer}")

                if response.status_code == 206:
                    content_range = _parse_content_range(response.headers.get("content-range"))
                    if content_range is None:
                        raise httpx.HTTPStatusError(
                            f"媒体分片获取错误: 无法解析 content-range {url}->{referer}",
                            request=response.request,
                            response=response,
                        )
                    range_start, range_end, range_total = content_range
                    if range_start != offset:
                        raise httpx.HTTPStatusError(
                            f"媒体分片偏移异常: expected {offset}, got {range_start} {url}->{referer}",
                            request=response.request,
                            response=response,
                        )
                    if range_total > 0:
                        total = range_total
                else:
                    total = int(response.headers.get("content-length", 0))
                    range_end = total - 1 if total > 0 else 0

                if file is None:
                    file = temp_media.open("wb")
                    desc = f"{response.request.url.host}->{filename}"
                    pbar = tqdm(total=total, unit_scale=True, unit_divisor=1024, unit="B", desc=desc)
                    if stream_progress_hook is not None:
                        await stream_progress_hook(0, total)

                offset, chunk_bytes = await _write_stream_chunks(
                    response=response,
                    file=file,
                    pbar=pbar,
                    downloaded=offset,
                    total=total,
                    start_time=start_time,
                    last_emit=last_emit,
                    cancel_event=cancel_event,
                    stream_progress_hook=stream_progress_hook,
                    progress_callback=progress_callback,
                )

                if response.status_code == 200:
                    break
                if total > 0 and offset >= total:
                    break
                if chunk_bytes == 0:
                    raise httpx.RemoteProtocolError(
                        f"媒体分片返回空数据: offset={offset}, total={total}, range_end={range_end}",
                        request=response.request,
                    )
    finally:
        if pbar is not None:
            pbar.close()
        if file is not None:
            file.close()


async def get_media(
    client: httpx.AsyncClient,
    referer,
    url: Path | str,
    filename: str,
    compression: bool = True,
    media_check_ignore: bool = False,
    no_cache: bool = False,
    is_thumbnail: bool = False,
    cache_lookup: CacheLookup | None = None,
    progress_callback: ProgressCallback | None = None,
    cancel_event: threading.Event | None = None,
    stream_progress_hook: StreamProgressHook | None = None,
    use_range_chunks: bool = False,
) -> Path | str | None:
    """下载单个媒体文件到本地临时目录，返回本地 Path 或缓存 file_id"""
    if isinstance(url, Path):
        return url
    if not no_cache and cache_lookup is not None:
        file_id = await cache_lookup(filename)
        if file_id:
            return file_id
    LOCAL_MEDIA_FILE_PATH.mkdir(parents=True, exist_ok=True)
    media = LOCAL_MEDIA_FILE_PATH / filename
    temp_media = LOCAL_MEDIA_FILE_PATH / uuid4().hex
    try:
        header = BILIBILI_DESKTOP_HEADER.copy()
        header["Referer"] = referer
        is_article = "/read/" in str(referer)
        should_chunk = not is_article and (use_range_chunks or _needs_range_chunks(url))
        if should_chunk:
            async with timeout(CACHES_TIMER["LOCK"]):
                await _download_with_range_chunks(
                    client=client,
                    url=url,
                    referer=referer,
                    filename=filename,
                    temp_media=temp_media,
                    base_header=header,
                    cancel_event=cancel_event,
                    stream_progress_hook=stream_progress_hook,
                    progress_callback=progress_callback,
                )
            media.unlink(missing_ok=True)
            temp_media.rename(media)
            logger.info(f"完成下载: {media}")
            return media

        # Article images may also come from a cache populated before URL validation.
        stream = (
            checked_stream(client, "GET", url, IMAGE_HOSTS, headers=header)
            if is_article
            else client.stream("GET", url, headers=header)
        )
        async with timeout(CACHES_TIMER["LOCK"]), stream as response:
            logger.info(f"下载开始: {url}")
            if response.status_code != 200:
                raise httpx.HTTPStatusError(
                    f"媒体文件获取错误: {response.status_code} {url}->{referer}",
                    request=response.request,
                    response=response,
                )
            content_type = response.headers.get("content-type")
            if content_type is None:
                raise httpx.HTTPStatusError(
                    f"媒体文件获取错误: 无法获取 content-type {url}->{referer}",
                    request=response.request,
                    response=response,
                )
            mediatype = content_type.split("/")
            total = int(response.headers.get("content-length", 0))
            if mediatype[0] in ["video", "audio", "application"]:
                start_time = time.monotonic()
                last_emit = [0.0]
                if stream_progress_hook is not None:
                    await stream_progress_hook(0, total)
                with (
                    temp_media.open("wb") as file,
                    tqdm(
                        total=total,
                        unit_scale=True,
                        unit_divisor=1024,
                        unit="B",
                        desc=response.request.url.host + "->" + filename,
                    ) as pbar,
                ):
                    await _write_stream_chunks(
                        response=response,
                        file=file,
                        pbar=pbar,
                        downloaded=0,
                        total=total,
                        start_time=start_time,
                        last_emit=last_emit,
                        cancel_event=cancel_event,
                        stream_progress_hook=stream_progress_hook,
                        progress_callback=progress_callback,
                    )
            elif media_check_ignore or mediatype[0] == "image":
                img = await response.aread()
                if compression and mediatype[1] in ["jpeg", "png"]:
                    logger.info(f"压缩: {url} {mediatype[1]}")
                    if is_thumbnail:
                        img = compress(BytesIO(img), size=320, format="JPEG").getvalue()
                    else:
                        img = compress(BytesIO(img)).getvalue()
                with temp_media.open("wb") as file:
                    file.write(img)
            else:
                raise ValueError(f"媒体文件类型错误: {mediatype} {url}->{referer}")
            media.unlink(missing_ok=True)
            temp_media.rename(media)
            logger.info(f"完成下载: {media}")
            return media
    except asyncio.CancelledError:
        raise
    except asyncio.TimeoutError:
        logger.error(f"下载超时: {url}->{referer}")
        raise httpx.TimeoutException(f"下载超时: {url}")
    except Exception as e:
        logger.error(f"下载错误: {url}->{referer}")
        logger.exception(e)
    finally:
        temp_media.unlink(missing_ok=True)


async def handle_dash_media(
    f: ParsedContent,
    client: httpx.AsyncClient,
    cache_lookup: CacheLookup | None = None,
    progress_callback: ProgressCallback | None = None,
    cancel_event: threading.Event | None = None,
):
    """处理 DASH 视频合并（多轨流下载后用 ffmpeg 合并）"""
    if not f.media or not f.media.merge_streams or len(f.media.urls) < 2:
        return []
    res = []
    bridge: SyncProgressBridge | None = None
    try:
        # Use a distinct merged filename to avoid ffmpeg reading and writing the same file
        base_name = f.media.filenames[0] if f.media.filenames else "merged"
        merged_name = dash_merged_filename(base_name)
        cache_dash_file = LOCAL_MEDIA_FILE_PATH / merged_name

        if cache_lookup is not None:
            cache_dash = await cache_lookup(cache_dash_file.name)
            if cache_dash:
                f.media.urls = [str(cache_dash_file.absolute())]
                f.media.filenames = [cache_dash_file.name]
                f.media.merge_streams = False
                return [cache_dash]

        if progress_callback is not None:
            await progress_callback("📥 正在下载音视频流...")

        stream_stats: dict[str, tuple[int, int]] = {}
        start_time = time.monotonic()
        last_emit = [0.0]

        def _make_hook(key: str) -> StreamProgressHook | None:
            if progress_callback is None:
                return None

            async def _hook(downloaded: int, total: int) -> None:
                stream_stats[key] = (downloaded, total)
                now = time.monotonic()
                if last_emit[0] > 0 and now - last_emit[0] < 2.5:
                    return
                last_emit[0] = now
                sum_dl = sum(d for d, _ in stream_stats.values())
                totals = [t for _, t in stream_stats.values()]
                sum_total = sum(totals) if totals and all(t > 0 for t in totals) else 0
                elapsed = max(0.001, now - start_time)
                speed = sum_dl / elapsed
                eta = (sum_total - sum_dl) / speed if sum_total > sum_dl and speed > 0 else None
                await progress_callback(
                    format_download_progress("正在下载媒体...", sum_dl, sum_total or None, speed, eta)
                )

            return _hook

        tasks = [
            get_media(
                client,
                f.url,
                m,
                fn,
                no_cache=True,
                cache_lookup=cache_lookup,
                cancel_event=cancel_event,
                stream_progress_hook=_make_hook(fn or str(idx)),
                use_range_chunks=True,
            )
            for idx, (m, fn) in enumerate(zip(f.media.urls, f.media.filenames, strict=False))
        ]
        res = [m for m in await asyncio.gather(*tasks) if m]
        if len(res) < 2:
            logger.error(f"DASH媒体下载失败: {f.url}")
            return []

        if progress_callback is not None:
            await progress_callback("🔧 正在合并音视频流...")

        cmd = [os.environ.get("FFMPEG_PATH", "ffmpeg"), "-y"]
        for item in res:
            cmd.extend(["-i", str(item)])
        cmd.extend(["-vcodec", "copy", "-acodec", "copy", "-movflags", "+faststart", str(cache_dash_file.absolute())])
        logger.info(f"开始合并，执行命令：{' '.join(cmd)}")
        await asyncio.to_thread(subprocess.run, cmd, check=True)

        bridge = SyncProgressBridge(asyncio.get_running_loop(), progress_callback) if progress_callback else None
        cache_dash_file = await asyncio.to_thread(
            ensure_apple_hevc,
            cache_dash_file,
            size_limit=_effective_size_limit(),
            progress_callback=bridge.emit if bridge else None,
            cancel_event=cancel_event,
        )

        f.media.urls = [str(cache_dash_file.absolute())]
        f.media.filenames = [cache_dash_file.name]
        f.media.merge_streams = False
        logger.debug(f"合并完成: {f.url}")
        return [cache_dash_file]
    except (asyncio.CancelledError, PostprocessCancelled):
        if cancel_event is not None:
            cancel_event.set()
        raise asyncio.CancelledError
    except subprocess.CalledProcessError as e:
        logger.error(f"DASH媒体处理失败: {f.url} - {e!s}")
        return []
    finally:
        if bridge is not None:
            bridge.close()
        for item in res:
            if isinstance(item, Path):
                item.unlink(missing_ok=True)


async def get_media_for_content(
    f: ParsedContent,
    compression: bool = True,
    media_check_ignore: bool = False,
    no_media: bool = False,
    cache_lookup: CacheLookup | None = None,
    progress_callback: ProgressCallback | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[list, Path | str | None]:
    """下载并准备媒体文件，返回 (media_list, thumbnail)"""
    if not f.media:
        return [], None

    async with httpx.AsyncClient(
        http2=True,
        follow_redirects=True,
        proxy=os.environ.get("FILE_PROXY", os.environ.get("HTTP_PROXY")),
    ) as client:
        mediathumb = None
        if f.media.thumbnail:
            if f.media.need_download or LOCAL_MODE:
                mediathumb = await get_media(
                    client,
                    f.url,
                    f.media.thumbnail,
                    f.media.thumbnail_filename,
                    compression=compression,
                    media_check_ignore=False,
                    no_cache=True,
                    is_thumbnail=True,
                    cache_lookup=cache_lookup,
                    cancel_event=cancel_event,
                )
            else:
                mediathumb = referer_url(f.media.thumbnail, f.url)

        media = []
        if no_media:
            return media, mediathumb

        if f.media.merge_streams:
            # DASH 多轨流必须下载后合并，无论是否 local 模式
            media = await handle_dash_media(
                f,
                client,
                cache_lookup=cache_lookup,
                progress_callback=progress_callback,
                cancel_event=cancel_event,
            )
            if media:
                return media, mediathumb
        elif f.media.need_download or LOCAL_MODE:
            if progress_callback is not None and f.media.type in ["video", "audio"]:
                await progress_callback("📥 正在连接并下载媒体...")
            tasks = [
                get_media(
                    client,
                    f.url,
                    m,
                    fn,
                    compression=compression,
                    media_check_ignore=media_check_ignore,
                    cache_lookup=cache_lookup,
                    progress_callback=progress_callback if f.media.type in ["video", "audio"] else None,
                    cancel_event=cancel_event,
                )
                for m, fn in zip(f.media.urls, f.media.filenames, strict=False)
            ]
            media = [m for m in await asyncio.gather(*tasks) if m]
            if f.media.type == "video" and media:
                size_limit = _effective_size_limit()
                bridge = (
                    SyncProgressBridge(asyncio.get_running_loop(), progress_callback) if progress_callback else None
                )
                try:
                    processed = []
                    for m in media:
                        if isinstance(m, Path):
                            processed.append(
                                await asyncio.to_thread(
                                    ensure_apple_hevc,
                                    m,
                                    size_limit=size_limit,
                                    progress_callback=bridge.emit if bridge else None,
                                    cancel_event=cancel_event,
                                )
                            )
                        else:
                            processed.append(m)
                    media = processed
                except PostprocessCancelled:
                    if cancel_event is not None:
                        cancel_event.set()
                    raise asyncio.CancelledError
                finally:
                    if bridge is not None:
                        bridge.close()
        else:
            if f.media.type in ["video", "audio"]:
                media = [referer_url(f.media.urls[0], f.url)]
            else:
                media = f.media.urls

        return media, mediathumb
