"""Concurrent bounded-Range downloader for YouTube googlevideo.com streams.

YouTube CDN nodes throttle bare GET requests and single Range requests larger
than ~10 MiB down to ~0.2 MiB/s (or HTTP 403). yt-dlp splits streams into
10 MiB Range chunks but fetches them sequentially over one connection.
Fetching those same bounded chunks concurrently preserves progress hooks,
cancellation, and avoids adding external binaries like aria2c.
"""

from __future__ import annotations

import contextlib
import os
import re
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import httpx
import yt_dlp

from ...uploader.progress import SyncProgressCallback, format_download_progress
from ...uploader.video_postprocess import PostprocessCancelled
from ...utils import logger
from .urls import YtDlpUrlError, normalize_url, verify_public_host

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

_DEFAULT_CHUNK_SIZE = 10 * 1024 * 1024  # 10 MiB; YouTube throttles larger single Range requests
_DEFAULT_CONCURRENCY = 8
_MAX_CHUNK_RETRIES = 3
_PROGRESS_INTERVAL = 2.5
_CONTENT_RANGE_TOTAL_RE = re.compile(r"/(\d+)$")


class FastDownloadCancelled(Exception):
    """Raised when a concurrent Range download is cancelled by user."""


class _FallbackToYtDlp(Exception):
    """Raised internally when a stream should fall back to standard yt-dlp download."""


def parse_content_range_total(content_range: str | None) -> int:
    if not content_range:
        return 0
    match = _CONTENT_RANGE_TOTAL_RE.search(content_range.strip())
    return int(match.group(1)) if match else 0


def get_parallel_concurrency(default: int = _DEFAULT_CONCURRENCY) -> int:
    raw = os.environ.get("YTDLP_CONCURRENCY", "").strip()
    if not raw:
        return default
    try:
        return max(1, min(16, int(raw)))
    except ValueError:
        return default


def _is_googlevideo_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    return parsed.scheme in ("http", "https") and (host == "googlevideo.com" or host.endswith(".googlevideo.com"))


def _probe_total_size(
    url: str,
    headers: dict[str, str],
    *,
    proxy: str | None,
    chunk_size: int,
) -> int:
    probe_headers = dict(headers)
    probe_headers["Range"] = "bytes=0-0"
    with (
        httpx.Client(http2=False, follow_redirects=True, proxy=proxy, timeout=20.0) as client,
        client.stream("GET", url, headers=probe_headers) as resp,
    ):
        if resp.status_code != 206:
            raise _FallbackToYtDlp(f"probe returned HTTP {resp.status_code}")
        total = parse_content_range_total(resp.headers.get("content-range"))
        if total <= 0:
            raise _FallbackToYtDlp("probe missing total size in Content-Range")
        return total


def _write_at(fd: int, write_lock: threading.Lock, data: bytes, offset: int) -> None:
    if hasattr(os, "pwrite"):
        written = 0
        view = memoryview(data)
        while written < len(data):
            n = os.pwrite(fd, view[written:], offset + written)
            if n <= 0:
                raise OSError("pwrite returned 0 bytes")
            written += n
        return
    with write_lock:
        os.lseek(fd, offset, os.SEEK_SET)
        os.write(fd, data)


def download_url_parallel(
    url: str,
    out_path: Path,
    headers: dict[str, str] | None = None,
    *,
    proxy: str | None = None,
    chunk_size: int = _DEFAULT_CHUNK_SIZE,
    concurrency: int | None = None,
    label: str = "正在下载媒体...",
    progress_callback: SyncProgressCallback | None = None,
    cancel_event: threading.Event | None = None,
    client_factory: Callable[[], httpx.Client] | None = None,
    known_total: int | None = None,
    progress_offset: int = 0,
    progress_grand_total: int | None = None,
) -> int:
    """Download a Range-supporting URL into out_path using concurrent bounded chunks.

    Returns total downloaded byte count for this stream.
    """
    req_headers = dict(headers or {})
    workers = get_parallel_concurrency() if concurrency is None else max(1, min(16, concurrency))

    if cancel_event is not None and cancel_event.is_set():
        raise FastDownloadCancelled("任务已取消")

    def _make_client() -> httpx.Client:
        if client_factory is not None:
            return client_factory()
        return httpx.Client(http2=False, follow_redirects=True, proxy=proxy, timeout=30.0)

    if known_total is not None and known_total > 0:
        total = known_total
    else:
        probe_headers = dict(req_headers)
        probe_headers["Range"] = "bytes=0-0"
        with _make_client() as probe_client, probe_client.stream("GET", url, headers=probe_headers) as resp:
            if resp.status_code != 206:
                raise _FallbackToYtDlp(f"HTTP {resp.status_code} on Range probe")
            total = parse_content_range_total(resp.headers.get("content-range"))
            if total <= 0:
                raise _FallbackToYtDlp("missing Content-Range total")

    ranges = [(start, min(start + chunk_size - 1, total - 1)) for start in range(0, total, chunk_size)]
    effective_total = progress_grand_total if progress_grand_total and progress_grand_total > 0 else total

    out_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(out_path), os.O_CREAT | os.O_RDWR | os.O_TRUNC, 0o644)
    os.ftruncate(fd, total)

    write_lock = threading.Lock()
    state_lock = threading.Lock()
    downloaded = 0
    start_time = time.monotonic()
    last_emit = 0.0
    abort_event = threading.Event()
    thread_local = threading.local()
    created_clients: list[httpx.Client] = []
    clients_lock = threading.Lock()

    def _should_abort() -> bool:
        return abort_event.is_set() or (cancel_event is not None and cancel_event.is_set())

    def _get_thread_client() -> httpx.Client:
        client = getattr(thread_local, "client", None)
        if client is None:
            client = _make_client()
            thread_local.client = client
            with clients_lock:
                created_clients.append(client)
        return client

    def _emit_progress(delta: int, *, force: bool = False) -> None:
        nonlocal downloaded, last_emit
        with state_lock:
            downloaded += delta
            if progress_callback is None:
                return
            now = time.monotonic()
            if not force and last_emit > 0 and (now - last_emit) < _PROGRESS_INTERVAL:
                return
            last_emit = now
            overall_dl = progress_offset + downloaded
            elapsed = max(0.001, now - start_time)
            speed = downloaded / elapsed
            remaining = max(0, effective_total - overall_dl)
            eta = remaining / speed if remaining > 0 and speed > 0 else None
        progress_callback(format_download_progress(label, overall_dl, effective_total, speed, eta))

    def _fetch_chunk(start: int, end: int) -> None:
        expected = end - start + 1
        for attempt in range(1, _MAX_CHUNK_RETRIES + 1):
            if _should_abort():
                raise FastDownloadCancelled("任务已取消")
            chunk_headers = dict(req_headers)
            chunk_headers["Range"] = f"bytes={start}-{end}"
            got = 0
            try:
                client = _get_thread_client()
                with client.stream("GET", url, headers=chunk_headers) as resp:
                    if resp.status_code in (429, 500, 502, 503, 504):
                        raise httpx.HTTPStatusError(
                            f"transient chunk HTTP {resp.status_code} for {start}-{end}",
                            request=resp.request,
                            response=resp,
                        )
                    if resp.status_code != 206:
                        raise _FallbackToYtDlp(f"chunk HTTP {resp.status_code} for {start}-{end}")
                    for data in resp.iter_bytes(131072):
                        if _should_abort():
                            raise FastDownloadCancelled("任务已取消")
                        if not data:
                            continue
                        _write_at(fd, write_lock, data, start + got)
                        got += len(data)
                        _emit_progress(len(data))
                if got != expected:
                    raise httpx.RemoteProtocolError(f"short chunk read: got {got}, expected {expected}")
                return
            except FastDownloadCancelled:
                raise
            except _FallbackToYtDlp:
                abort_event.set()
                raise
            except Exception as err:
                if got > 0:
                    _emit_progress(-got)
                if attempt >= _MAX_CHUNK_RETRIES or _should_abort():
                    abort_event.set()
                    raise _FallbackToYtDlp(f"chunk {start}-{end} failed after {attempt} attempts: {err}") from err
                time.sleep(0.4 * attempt)

    succeeded = False
    try:
        if progress_callback is not None:
            _emit_progress(0, force=True)
        with ThreadPoolExecutor(max_workers=min(workers, len(ranges))) as pool:
            futures = [pool.submit(_fetch_chunk, s, e) for s, e in ranges]
            for fut in as_completed(futures):
                fut.result()
        if cancel_event is not None and cancel_event.is_set():
            raise FastDownloadCancelled("任务已取消")
        succeeded = True
        return total
    finally:
        abort_event.set()
        for c in created_clients:
            with contextlib.suppress(Exception):
                c.close()
        os.close(fd)
        if not succeeded:
            out_path.unlink(missing_ok=True)


def _stream_label(fmt: dict[str, Any]) -> str:
    vcodec = fmt.get("vcodec")
    acodec = fmt.get("acodec")
    if vcodec not in (None, "none") and acodec in (None, "none"):
        return "正在下载视频流..."
    if acodec not in (None, "none") and vcodec in (None, "none"):
        return "正在下载音频流..."
    return "正在下载媒体..."


def _resolve_ffmpeg(opts: dict[str, Any]) -> str:
    configured = opts.get("ffmpeg_location") or os.environ.get("FFMPEG_PATH")
    return str(configured) if configured else "ffmpeg"


def try_download_youtube_parallel(
    url: str,
    out_dir: Path,
    base_opts: dict[str, Any],
    *,
    format_spec: str,
    media_type: str,
    preferred_audio_ext: str,
    progress_callback: SyncProgressCallback | None = None,
    cancel_event: threading.Event | None = None,
    chunk_size: int = _DEFAULT_CHUNK_SIZE,
) -> tuple[Path, dict[str, Any]] | None:
    """Attempt fast concurrent Range download for YouTube googlevideo.com streams.

    Returns (output_path, info_dict) on success, or None to fall back to yt-dlp.
    Raises FastDownloadCancelled / PostprocessCancelled if cancelled.
    """
    if media_type not in ("video", "audio"):
        return None

    extract_opts = dict(base_opts)
    extract_opts["format"] = format_spec
    extract_opts.pop("progress_hooks", None)
    extract_opts.pop("postprocessor_hooks", None)

    temp_files: list[Path] = []
    try:
        with yt_dlp.YoutubeDL(extract_opts) as ydl:
            info = ydl.extract_info(url, download=False)
        if not info:
            return None
        if info.get("_type") == "playlist":
            entries = [e for e in (info.get("entries") or []) if e]
            if not entries:
                return None
            info = entries[0]

        streams = list(info.get("requested_formats") or [info])
        if not streams:
            return None
        for fmt in streams:
            fmt_url = str(fmt.get("url") or "")
            proto = str(fmt.get("protocol") or "https").lower()
            if proto not in ("https", "http") or not _is_googlevideo_url(fmt_url):
                return None
            try:
                verify_public_host(normalize_url(fmt_url))
            except YtDlpUrlError:
                return None

        # For audio requiring conversion, let yt-dlp run its FFmpegExtractAudio pipeline
        if media_type == "audio":
            if len(streams) != 1:
                return None
            fmt_ext = str(streams[0].get("ext") or "").lower()
            if fmt_ext != preferred_audio_ext.lower():
                return None

        proxy = base_opts.get("proxy")
        stream_sizes: list[int] = []
        for fmt in streams:
            hint = int(fmt.get("filesize") or fmt.get("filesize_approx") or 0)
            if hint > 0:
                stream_sizes.append(hint)
            else:
                headers = dict(base_opts.get("http_headers") or {})
                headers.update(dict(fmt.get("http_headers") or {}))
                stream_sizes.append(_probe_total_size(str(fmt["url"]), headers, proxy=proxy, chunk_size=chunk_size))

        # Small streams gain nothing from parallel Range splitting
        if max(stream_sizes, default=0) <= chunk_size:
            return None

        grand_total = sum(stream_sizes)
        offset = 0
        downloaded_paths: list[Path] = []
        for idx, (fmt, _size_hint) in enumerate(zip(streams, stream_sizes, strict=False)):
            ext = str(fmt.get("ext") or "mp4").lstrip(".") or "mp4"
            part_path = out_dir / f"fast_stream_{idx}.{ext}"
            temp_files.append(part_path)
            headers = dict(base_opts.get("http_headers") or {})
            headers.update(dict(fmt.get("http_headers") or {}))
            dl_bytes = download_url_parallel(
                str(fmt["url"]),
                part_path,
                headers,
                proxy=proxy,
                chunk_size=chunk_size,
                label=_stream_label(fmt),
                progress_callback=progress_callback,
                cancel_event=cancel_event,
                progress_offset=offset,
                progress_grand_total=grand_total,
            )
            offset += dl_bytes
            downloaded_paths.append(part_path)

        if cancel_event is not None and cancel_event.is_set():
            raise FastDownloadCancelled("任务已取消")

        if len(downloaded_paths) == 1:
            ext = downloaded_paths[0].suffix or (f".{preferred_audio_ext}" if media_type == "audio" else ".mp4")
            final_path = out_dir / f"media{ext}"
            final_path.unlink(missing_ok=True)
            downloaded_paths[0].rename(final_path)
            temp_files.clear()
            logger.info(
                f"YouTube 并发分片下载完成: {final_path.name} ({offset / (1024 * 1024):.1f} MiB, "
                f"{get_parallel_concurrency()} 线程)"
            )
            return final_path, info

        if progress_callback is not None:
            progress_callback("🔧 正在合并音视频流...")

        final_path = out_dir / "media.mp4"
        final_path.unlink(missing_ok=True)
        cmd = [_resolve_ffmpeg(base_opts), "-y"]
        for p in downloaded_paths:
            cmd.extend(["-i", str(p)])
        cmd.extend(["-c", "copy", "-movflags", "+faststart", str(final_path)])
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)  # noqa: S603
        logger.info(
            f"YouTube 并发分片下载并合并完成: {final_path.name} ({final_path.stat().st_size / (1024 * 1024):.1f} MiB, "
            f"{get_parallel_concurrency()} 线程)"
        )
        return final_path, info
    except (FastDownloadCancelled, PostprocessCancelled):
        raise
    except Exception as err:
        logger.warning(f"YouTube 并发分片下载未生效，回退 yt-dlp 默认下载: {err}")
        return None
    finally:
        for p in temp_files:
            p.unlink(missing_ok=True)
