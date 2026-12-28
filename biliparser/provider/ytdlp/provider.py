"""Universal video/audio provider powered by yt-dlp."""

import asyncio
import datetime
import hashlib
import os
import re
import shutil
import threading
import time
from collections.abc import Callable
from io import BytesIO
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import orjson
import yt_dlp
from yt_dlp.utils import DownloadCancelled, DownloadError, ExtractorError

from ...model import (
    Author,
    MediaConstraints,
    MediaInfo,
    ParsedContent,
    PlaylistEntry,
    PreparedMedia,
)
from ...storage.cache import RedisCache
from ...uploader.progress import (
    ProgressCallback,
    SyncProgressBridge,
    SyncProgressCallback,
    format_download_progress,
)
from ...uploader.video_postprocess import PostprocessCancelled, ensure_apple_hevc, is_hevc_preferred
from ...utils import compress, escape_markdown, logger
from .. import Provider
from .fast_dl import FastDownloadCancelled, try_download_youtube_parallel
from .netease import patch_ytdlp_netease_geo
from .oauth import has_youtube_oauth, patch_ytdlp_tv_oauth
from .twitter import patch_ytdlp_twitter_fallback
from .urls import YtDlpUrlError, get_ytdlp_user_agent, is_supported_url, normalize_url, verify_public_host

_DEFAULT_CACHE_TTL = 1800  # 30 minutes
_EXTRACT_TIMEOUT = 60
_DOWNLOAD_TIMEOUT = 1200
_LOCAL_MEDIA_DIR = Path(os.environ.get("LOCAL_TEMP_FILE_PATH", str(Path.cwd()))) / ".tmp"

_AUDIO_QUALITIES = {"audio", "mp3", "m4a", "aac", "flac", "opus"}
_QUALITY_ALIASES = {
    "8K": 4320,
    "4K": 2160,
    "2K": 1440,
}
_CODEC_MATCHERS = {
    "avc": ("avc", "h264"),
    "h264": ("avc", "h264"),
    "hev": ("hev", "hvc", "h265"),
    "hevc": ("hev", "hvc", "h265"),
    "h265": ("hev", "hvc", "h265"),
    "av1": ("av01", "av1"),
    "av01": ("av01", "av1"),
}


class YtDlpException(Exception):
    def __init__(self, msg: str, url: str, res: Any = None, *, is_unsupported: bool = False):
        self.msg = msg
        self.url = url
        self.res = str(res) if res else None
        self.is_unsupported = is_unsupported

    def __str__(self) -> str:
        if self.res:
            return f"{self.msg}: {self.url} ->\n{self.res}"
        return f"{self.msg}: {self.url}"


_COOKIES_ERROR_PATTERNS = (
    "--cookies",
    "cookies-from-browser",
    "use cookies",
    "logged-in",
    "logged in",
    "login page",
    "login required",
    "log in to",
    "please log in",
    "authentication is required",
    "requires authentication",
    "must be authenticated",
    "sign in to confirm",
    "please sign in",
    "sign in to view",
    "registered users",
    "members-only",
    "this video is private",
    "private video",
    "请先登录",
    "账号未登录",
    "未登录",
    "需要登录",
    "登录后查看",
    "大会员",
)


def requires_cookies_hint(err_text: str) -> bool:
    """Return True if an error message indicates login/cookies authentication is required."""
    lower = (err_text or "").lower()
    return any(pattern in lower for pattern in _COOKIES_ERROR_PATTERNS)


def format_error_with_cookies_hint(err: Exception | str) -> str:
    """Append an actionable login hint when an error requires authentication."""
    raw = str(err).strip()
    if not raw or not requires_cookies_hint(raw):
        return raw
    lower = raw.lower()
    is_bilibili_err = type(err).__name__ == "ParserException" or any(
        k in lower for k in ("bilibili", "b23.tv", "parserexception", "大会员", "请先登录")
    )
    if is_bilibili_err:
        return f"{raw}\n\n🔐 该内容需要登录后才能解析，请使用 /login 扫码登录 B 站。"
    if "youtube" in lower or "youtu.be" in lower:
        return f"{raw}\n\n🔐 该视频需要登录后才能解析，可使用 /ytlogin 通过 yt.be/activate 授权登录。"
    return f"{raw}\n\n🔐 该内容当前需要登录鉴权才能访问，Bot 暂不支持需登录或上传 Cookies 解析的内容。"


def _cache_ttl() -> int:
    try:
        return max(60, int(os.environ.get("YTDLP_CACHE_TIME", _DEFAULT_CACHE_TTL)))
    except ValueError:
        return _DEFAULT_CACHE_TTL


def _escape_markdown_url(url: str) -> str:
    return url.replace("\\", "\\\\").replace(")", "\\)")


def _format_count(num: int | float | None) -> str:
    if num is None:
        return "0"
    n = int(num)
    if n >= 10000:
        return f"{n / 10000:.2f}万"
    return str(n)


def _format_duration(seconds: int) -> str:
    if seconds <= 0:
        return ""
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours:d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def _format_upload_date(info: dict) -> str:
    upload_date = info.get("upload_date")
    if isinstance(upload_date, str) and len(upload_date) == 8 and upload_date.isdigit():
        return f"{upload_date[:4]}-{upload_date[4:6]}-{upload_date[6:8]}"
    ts = info.get("timestamp")
    if isinstance(ts, (int, float)) and ts > 0:
        return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
    return ""


def _sanitize_filename_part(value: str, max_len: int = 48) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "_", value or "").strip("._-")
    if not cleaned:
        cleaned = "media"
    if len(cleaned) > max_len:
        digest = hashlib.sha1(cleaned.encode("utf-8")).hexdigest()[:8]  # noqa: S324
        cleaned = f"{cleaned[: max_len - 9]}_{digest}"
    return cleaned


def _parse_quality_extra(extra: dict | None) -> tuple[int | None, str | None, str]:
    """Parse extra options -> (max_height, media_type_override, preferred_audio_ext)."""
    if not extra:
        return None, None, "m4a"
    media_type_override = extra.get("media_type")
    raw_quality = (extra.get("quality") or "").strip()
    if not raw_quality:
        return None, media_type_override, "m4a"

    q_lower = raw_quality.lower()
    if q_lower in _AUDIO_QUALITIES:
        audio_ext = "mp3" if q_lower == "mp3" else "m4a"
        return None, "audio", audio_ext

    q_upper = raw_quality.upper()
    if q_upper in _QUALITY_ALIASES:
        return _QUALITY_ALIASES[q_upper], media_type_override, "m4a"

    match = re.search(r"(\d{3,4})", raw_quality)
    if match:
        return max(144, int(match.group(1))), media_type_override, "m4a"
    return None, media_type_override, "m4a"


def _estimate_size_bytes(fmt: dict, duration: float) -> int:
    for key in ("filesize", "filesize_approx"):
        val = fmt.get(key)
        if isinstance(val, (int, float)) and val > 0:
            return int(val)
    tbr = fmt.get("tbr") or fmt.get("vbr") or fmt.get("abr")
    if isinstance(tbr, (int, float)) and tbr > 0 and duration > 0:
        return int(tbr * 125 * duration)
    return 0


def _estimate_fallback_size_bytes(info: dict, fallback_url: str, duration: float) -> int:
    if not fallback_url:
        return 0
    for fmt in info.get("formats") or []:
        if isinstance(fmt, dict) and fmt.get("url") == fallback_url:
            return _estimate_size_bytes(fmt, duration)
    return 0


def _pick_best_thumbnail(info: dict) -> str:
    thumb = info.get("thumbnail")
    thumbs = info.get("thumbnails") or []
    if thumbs:
        valid = [t for t in thumbs if isinstance(t, dict) and t.get("url")]
        if valid:
            # Prefer jpg/png over webp when available at good resolution
            valid.sort(
                key=lambda t: (
                    (t.get("width") or 0) * (t.get("height") or 0),
                    0 if str(t.get("url", "")).lower().endswith(".webp") else 1,
                ),
                reverse=True,
            )
            return str(valid[0]["url"])
    return str(thumb or "")


def _is_youtube_extractor(extractor: str = "", url: str = "") -> bool:
    ext = (extractor or "").lower()
    if "youtube" in ext:
        return True
    lowered_url = (url or "").lower()
    return "youtube.com/" in lowered_url or "youtu.be/" in lowered_url or "music.youtube.com/" in lowered_url


def _codec_matches(vcodec: str, pref: str) -> bool:
    vc = (vcodec or "").lower()
    prefixes = _CODEC_MATCHERS.get(pref.lower(), (pref.lower(),))
    return any(vc.startswith(p) or p in vc for p in prefixes)


def _codec_priority(vcodec: str, pref: str) -> int:
    """Rank video codecs to prefer Telegram-iOS playable streams without CPU transcoding.

    Tier 3: matches configured codec_pref (e.g. HEVC when VIDEO_CODEC=hev, or H.264 on YouTube)
    Tier 2: H.264 fallback when HEVC is requested, or HEVC fallback when H.264/AV1 is requested
    Tier 1: AV1 (native iOS passthrough, zero video transcode when HEVC/H.264 are unavailable)
    Tier 0: other codecs (e.g. VP9 / unknown)
    """
    if _codec_matches(vcodec, pref):
        return 3
    if is_hevc_preferred(pref):
        if _codec_matches(vcodec, "avc"):
            return 2
        if _codec_matches(vcodec, "av01"):
            return 1
        return 0
    if _codec_matches(vcodec, "hev"):
        return 2
    if _codec_matches(vcodec, "avc") or _codec_matches(vcodec, "av01"):
        return 1
    return 0


def _select_formats(
    info: dict,
    size_limit: int,
    max_height: int | None,
    media_type_override: str | None,
    codec_pref: str,
    preferred_audio_ext: str,
) -> tuple[str, str, str, str, int, int, str]:
    """Select optimal media type, yt-dlp format spec, tag, ext, dimensions, and inline fallback URL."""
    if info.get("is_live"):
        return "live", "", "live", "", 0, 0, ""

    formats = [f for f in (info.get("formats") or []) if isinstance(f, dict)]
    duration = float(info.get("duration") or 0)
    ext_hint = str(info.get("ext") or "").lower()

    has_video = any((f.get("vcodec") not in (None, "none")) for f in formats if f.get("ext") != "mhtml")
    has_audio = any((f.get("acodec") not in (None, "none")) for f in formats)
    if not formats and info.get("url"):
        has_video = ext_hint not in {
            "mp3",
            "m4a",
            "ogg",
            "opus",
            "flac",
            "wav",
            "aac",
            "jpg",
            "jpeg",
            "png",
            "webp",
            "gif",
        }
        has_audio = ext_hint in {"mp3", "m4a", "ogg", "opus", "flac", "wav", "aac"}

    # Pure image post
    if not has_video and not has_audio and ext_hint in {"jpg", "jpeg", "png", "webp", "gif"}:
        return (
            "image",
            "",
            "orig",
            ext_hint,
            int(info.get("width") or 0),
            int(info.get("height") or 0),
            str(info.get("url") or ""),
        )

    # Audio mode
    if media_type_override == "audio" or (has_audio and not has_video):
        audio_formats = [
            f for f in formats if f.get("acodec") not in (None, "none") and f.get("vcodec") in (None, "none")
        ]
        safe_cap = int(size_limit * 0.95)
        fitting = [
            f
            for f in audio_formats
            if (_estimate_size_bytes(f, duration) <= safe_cap or _estimate_size_bytes(f, duration) == 0)
        ]
        candidates = fitting or audio_formats
        candidates.sort(
            key=lambda f: (
                1 if f.get("ext") in ("m4a", "mp3") else 0,
                float(f.get("abr") or f.get("tbr") or 0),
            ),
            reverse=True,
        )
        fallback_url = ""
        for f in candidates:
            u = f.get("url") or ""
            proto = str(f.get("protocol") or "")
            if u and proto in ("http", "https", "") and f.get("ext") in ("m4a", "mp3"):
                est = _estimate_size_bytes(f, duration)
                if est == 0 or est <= size_limit:
                    fallback_url = u
                    break
        if not fallback_url and not formats and info.get("url"):
            fallback_url = str(info["url"])

        fmt_spec = "bestaudio/best"
        if candidates and candidates[0].get("format_id"):
            fmt_spec = f"{candidates[0]['format_id']}/bestaudio/best"
        return "audio", fmt_spec, f"audio_{preferred_audio_ext}", preferred_audio_ext, 0, 0, fallback_url

    # Video mode
    safe_cap = int(size_limit * 0.94)
    prog_mp4 = [
        f
        for f in formats
        if f.get("vcodec") not in (None, "none")
        and f.get("acodec") not in (None, "none")
        and f.get("ext") == "mp4"
        and str(f.get("protocol") or "https") in ("http", "https", "")
    ]
    prog_mp4.sort(key=lambda f: (int(f.get("height") or 0), float(f.get("tbr") or 0)), reverse=True)
    fallback_url = ""
    for f in prog_mp4:
        est = _estimate_size_bytes(f, duration)
        if (
            f.get("url")
            and (est == 0 or est <= size_limit)
            and (max_height is None or int(f.get("height") or 0) <= max_height)
        ):
            fallback_url = str(f["url"])
            break

    # Separate video-only + audio-only streams and combined streams
    video_only = [
        f
        for f in formats
        if f.get("vcodec") not in (None, "none") and f.get("acodec") in (None, "none") and f.get("ext") != "mhtml"
    ]
    combined = [
        f
        for f in formats
        if f.get("vcodec") not in (None, "none") and f.get("acodec") not in (None, "none") and f.get("ext") != "mhtml"
    ]
    audio_only = [f for f in formats if f.get("acodec") not in (None, "none") and f.get("vcodec") in (None, "none")]
    audio_only.sort(
        key=lambda f: (1 if f.get("ext") == "m4a" else 0, float(f.get("abr") or f.get("tbr") or 0)),
        reverse=True,
    )

    best_audio = audio_only[0] if audio_only else None
    audio_size = _estimate_size_bytes(best_audio, duration) if best_audio else 0

    def _within_height(f: dict) -> bool:
        if max_height is None:
            return True
        h = int(f.get("height") or 0)
        return h == 0 or h <= max_height

    # Score candidate video plans: (codec_tier, height, is_mp4, tbr)
    best_plan: tuple[dict, dict | None] | None = None
    best_score: tuple[int, int, int, float] = (-1, -1, -1, -1.0)

    if best_audio:
        for vf in video_only:
            if not _within_height(vf):
                continue
            v_size = _estimate_size_bytes(vf, duration)
            total_est = (v_size + audio_size) if (v_size > 0 and audio_size > 0) else 0
            if total_est > safe_cap:
                continue
            score = (
                _codec_priority(str(vf.get("vcodec") or ""), codec_pref),
                int(vf.get("height") or 0),
                1 if vf.get("ext") == "mp4" else 0,
                float(vf.get("tbr") or 0),
            )
            if score > best_score:
                best_score = score
                best_plan = (vf, best_audio)

    for cf in combined:
        if not _within_height(cf):
            continue
        c_size = _estimate_size_bytes(cf, duration)
        if c_size > safe_cap:
            continue
        score = (
            _codec_priority(str(cf.get("vcodec") or ""), codec_pref),
            int(cf.get("height") or 0),
            1 if cf.get("ext") == "mp4" else 0,
            float(cf.get("tbr") or 0),
        )
        if score > best_score:
            best_score = score
            best_plan = (cf, None)

    height_filter = f"[height<={max_height}]" if max_height else ""
    if is_hevc_preferred(codec_pref):
        fallback_chain = (
            f"bestvideo{height_filter}[vcodec~='^(hev|hvc|h265)']+bestaudio[ext=m4a]/"
            f"bestvideo{height_filter}[vcodec~='^(avc|h264)']+bestaudio[ext=m4a]/"
            f"bestvideo{height_filter}[vcodec~='^(avc|h264)']+bestaudio/"
            f"best{height_filter}[vcodec~='^(avc|h264)']/"
            f"bestvideo{height_filter}+bestaudio/"
            f"best{height_filter}/bv*+ba/b"
        )
    else:
        fallback_chain = (
            f"bestvideo{height_filter}[vcodec~='^(avc|h264)']+bestaudio[ext=m4a]/"
            f"bestvideo{height_filter}[vcodec~='^(avc|h264)']+bestaudio/"
            f"best{height_filter}[vcodec~='^(avc|h264)']/"
            f"bestvideo{height_filter}+bestaudio/"
            f"best{height_filter}/bv*+ba/b"
        )

    if best_plan is not None:
        vf, af = best_plan
        width = int(vf.get("width") or info.get("width") or 0)
        height = int(vf.get("height") or info.get("height") or 0)
        if af is not None and vf.get("format_id") and af.get("format_id"):
            fmt_spec = f"{vf['format_id']}+{af['format_id']}/{fallback_chain}"
        elif vf.get("format_id"):
            fmt_spec = f"{vf['format_id']}/{fallback_chain}"
        else:
            fmt_spec = fallback_chain
    else:
        width = int(info.get("width") or 0)
        height = int(info.get("height") or 0)
        fmt_spec = fallback_chain

    quality_tag = f"{max_height}p" if max_height else (f"{height}p" if height else "best")
    return "video", fmt_spec, quality_tag, "mp4", width, height, fallback_url


def _sanitize_info_for_cache(info: dict) -> dict:
    """Keep only fields needed for format selection and caption rendering."""
    if info.get("_type") == "playlist":
        entries = []
        for entry in info.get("entries") or []:
            if not isinstance(entry, dict):
                continue
            entry_url = entry.get("url") or entry.get("webpage_url") or ""
            if not entry_url:
                continue
            entries.append(
                {
                    "id": str(entry.get("id") or ""),
                    "title": str(entry.get("title") or entry.get("fulltitle") or entry_url),
                    "url": str(entry_url),
                    "uploader": str(entry.get("uploader") or entry.get("channel") or entry.get("creator") or ""),
                    "duration": round(float(entry.get("duration") or 0)),
                }
            )
        return {
            "_type": "playlist",
            "id": info.get("id"),
            "title": info.get("title") or info.get("fulltitle") or "",
            "description": info.get("description") or "",
            "uploader": info.get("uploader")
            or info.get("channel")
            or info.get("creator")
            or info.get("uploader_id")
            or "",
            "uploader_url": info.get("uploader_url") or info.get("channel_url") or "",
            "extractor_key": info.get("extractor_key") or info.get("extractor") or "Media",
            "webpage_url": info.get("webpage_url") or info.get("original_url") or "",
            "thumbnail": _pick_best_thumbnail(info),
            "upload_date": info.get("upload_date"),
            "timestamp": info.get("timestamp"),
            "entries": entries,
        }

    formats = []
    for f in info.get("formats") or []:
        if not isinstance(f, dict):
            continue
        formats.append(
            {
                "format_id": f.get("format_id"),
                "ext": f.get("ext"),
                "vcodec": f.get("vcodec"),
                "acodec": f.get("acodec"),
                "width": f.get("width"),
                "height": f.get("height"),
                "tbr": f.get("tbr"),
                "abr": f.get("abr"),
                "vbr": f.get("vbr"),
                "filesize": f.get("filesize"),
                "filesize_approx": f.get("filesize_approx"),
                "protocol": f.get("protocol"),
                "url": f.get("url"),
            }
        )
    return {
        "id": info.get("id"),
        "title": info.get("title") or info.get("fulltitle") or "",
        "description": info.get("description") or "",
        "uploader": info.get("uploader") or info.get("channel") or info.get("creator") or info.get("uploader_id") or "",
        "uploader_url": info.get("uploader_url") or info.get("channel_url") or "",
        "extractor_key": info.get("extractor_key") or info.get("extractor") or "Media",
        "webpage_url": info.get("webpage_url") or info.get("original_url") or "",
        "duration": info.get("duration") or 0,
        "width": info.get("width") or 0,
        "height": info.get("height") or 0,
        "ext": info.get("ext") or "",
        "url": info.get("url") or "",
        "thumbnail": _pick_best_thumbnail(info),
        "view_count": info.get("view_count"),
        "like_count": info.get("like_count"),
        "comment_count": info.get("comment_count"),
        "repost_count": info.get("repost_count"),
        "upload_date": info.get("upload_date"),
        "timestamp": info.get("timestamp"),
        "is_live": bool(info.get("is_live")),
        "formats": formats,
    }


def _resolve_chrome_impersonate_target() -> Any:
    try:
        from yt_dlp.networking.impersonate import ImpersonateTarget
    except ImportError:
        return None
    return ImpersonateTarget.from_str("chrome")


def _base_ydl_opts() -> dict[str, Any]:
    patch_ytdlp_tv_oauth()
    patch_ytdlp_netease_geo()
    patch_ytdlp_twitter_fallback()
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "no_color": True,
        "noplaylist": True,
        "playlist_items": "1",
        "socket_timeout": 20,
        "retries": 2,
        "fragment_retries": 3,
        "http_headers": {"User-Agent": get_ytdlp_user_agent()},
    }
    impersonate_target = _resolve_chrome_impersonate_target()
    if impersonate_target is not None:
        opts["impersonate"] = impersonate_target
    proxy = os.environ.get("YTDLP_PROXY") or os.environ.get("HTTP_PROXY")
    if proxy:
        opts["proxy"] = proxy
    if has_youtube_oauth():
        opts["extractor_args"] = {"youtube": {"player_client": ["tv_samsung", "tv", "android_vr", "mweb", "web"]}}
    ffmpeg_path = os.environ.get("FFMPEG_PATH")
    if ffmpeg_path:
        opts["ffmpeg_location"] = ffmpeg_path
    return opts


def _extract_info_sync(url: str) -> dict:
    opts = _base_ydl_opts()
    opts["extract_flat"] = "in_playlist"
    opts.pop("playlist_items", None)
    opts["playlistend"] = 50
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
        if not info:
            raise YtDlpException("无法提取媒体信息", url)
        if info.get("_type") == "playlist":
            entries = [
                e for e in (info.get("entries") or []) if isinstance(e, dict) and (e.get("url") or e.get("webpage_url"))
            ]
            if not entries:
                raise YtDlpException("播放列表或专辑为空", url)
            info = {**info, "entries": entries}
        return _sanitize_info_for_cache(info)


def _stream_download_label(info_dict: dict[str, Any] | None) -> str:
    if not isinstance(info_dict, dict):
        return "正在下载媒体..."
    vcodec = info_dict.get("vcodec")
    acodec = info_dict.get("acodec")
    if vcodec not in (None, "none") and acodec in (None, "none"):
        return "正在下载视频流..."
    if acodec not in (None, "none") and vcodec in (None, "none"):
        return "正在下载音频流..."
    return "正在下载媒体..."


def _make_ytdlp_hooks(
    progress_callback: SyncProgressCallback | None,
    cancel_event: threading.Event | None,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[Callable[[dict[str, Any]], None], Callable[[dict[str, Any]], None]]:
    """Build (progress_hook, postprocessor_hook) for yt-dlp."""
    last_emit = [0.0]

    def progress_hook(d: dict[str, Any]) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise DownloadCancelled("任务已取消")
        if progress_callback is None:
            return
        status = d.get("status")
        if status == "downloading":
            now = clock()
            if last_emit[0] > 0 and now - last_emit[0] < 2.5:
                return
            last_emit[0] = now
            downloaded = d.get("downloaded_bytes") or 0
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            speed = d.get("speed")
            eta = d.get("eta")
            label = _stream_download_label(d.get("info_dict"))
            progress_callback(format_download_progress(label, downloaded, total, speed, eta))
        elif status == "finished":
            last_emit[0] = 0.0
            progress_callback("📥 下载完成，正在处理媒体...")

    def postprocessor_hook(d: dict[str, Any]) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise DownloadCancelled("任务已取消")
        if progress_callback is None or d.get("status") != "started":
            return
        pp = str(d.get("postprocessor") or "")
        if "Merger" in pp:
            progress_callback("🔧 正在合并音视频流...")
        elif "ExtractAudio" in pp:
            progress_callback("🎵 正在提取并转换音频...")

    return progress_hook, postprocessor_hook


def _download_media_sync(
    url: str,
    out_dir: Path,
    format_spec: str,
    media_type: str,
    preferred_audio_ext: str,
    *,
    progress_callback: SyncProgressCallback | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[Path, dict]:
    opts = _base_ydl_opts()
    if _is_youtube_extractor("", url):
        try:
            fast_result = try_download_youtube_parallel(
                url,
                out_dir,
                opts,
                format_spec=format_spec,
                media_type=media_type,
                preferred_audio_ext=preferred_audio_ext,
                progress_callback=progress_callback,
                cancel_event=cancel_event,
            )
            if fast_result is not None:
                return fast_result
        except FastDownloadCancelled as err:
            raise DownloadCancelled(str(err)) from err

    opts["outtmpl"] = str(out_dir / "media.%(ext)s")
    opts["format"] = format_spec
    opts["overwrites"] = True
    if progress_callback is not None or cancel_event is not None:
        p_hook, pp_hook = _make_ytdlp_hooks(progress_callback, cancel_event)
        opts["progress_hooks"] = [p_hook]
        opts["postprocessor_hooks"] = [pp_hook]
    if media_type == "video":
        opts["merge_output_format"] = "mp4"
    elif media_type == "audio":
        opts["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": preferred_audio_ext,
                "preferredquality": "0",
            }
        ]

    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
        if info and info.get("_type") == "playlist":
            entries = [e for e in (info.get("entries") or []) if e]
            if entries:
                info = entries[0]

    files = [p for p in out_dir.iterdir() if p.is_file() and not p.name.endswith((".part", ".ytdl"))]
    if not files:
        raise YtDlpException("媒体下载失败，未生成输出文件", url)
    files.sort(key=lambda p: p.stat().st_size, reverse=True)
    return files[0], (info or {})


def _build_parsed_content(
    info: dict,
    source_url: str,
    constraints: MediaConstraints,
    extra: dict | None,
    cache_key: str,
) -> ParsedContent:
    size_limit = int(os.environ.get("VIDEO_SIZE_LIMIT", constraints.max_upload_size))
    max_height, media_type_override, preferred_audio_ext = _parse_quality_extra(extra)
    codec_pref = os.environ.get("VIDEO_CODEC", "avc")
    if _is_youtube_extractor(str(info.get("extractor_key") or ""), str(info.get("webpage_url") or source_url)):
        codec_pref = "avc"

    webpage_url = info.get("webpage_url") or source_url
    title = info.get("title") or webpage_url
    extractor = info.get("extractor_key") or "Media"
    media_id = str(info.get("id") or hashlib.sha1(webpage_url.encode("utf-8")).hexdigest()[:12])  # noqa: S324
    duration = round(float(info.get("duration") or 0))

    if info.get("_type") == "playlist" and info.get("entries"):
        playlist_entries = [
            PlaylistEntry(
                title=str(e.get("title") or e.get("url")),
                url=str(e["url"]),
                artist=str(e.get("uploader") or ""),
                duration=round(float(e.get("duration") or 0)),
            )
            for e in info["entries"]
            if isinstance(e, dict) and e.get("url")
        ]
        if playlist_entries:
            pl_lines = [f"{extractor} · 专辑/合集 · 共 {len(playlist_entries)} 首"]
            pl_date = _format_upload_date(info)
            if pl_date:
                pl_lines.append(f"发布日期:{pl_date}")
            pl_desc = (info.get("description") or "").strip()
            if pl_desc:
                if len(pl_desc) > 300:
                    pl_desc = pl_desc[:297] + "..."
                pl_lines.append(pl_desc)
            return ParsedContent(
                url=webpage_url,
                source_url=source_url,
                author=Author(name=info.get("uploader") or "", uid="", url=info.get("uploader_url") or ""),
                title=title,
                content="\n".join(pl_lines),
                extra_markdown=f"[{escape_markdown(title)}]({_escape_markdown_url(webpage_url)})",
                media=None,
                playlist_entries=playlist_entries,
                cache_keys={"ytdlp:info": cache_key},
                provider="ytdlp",
            )

    media_type, format_spec, quality_tag, expected_ext, width, height, fallback_url = _select_formats(
        info,
        size_limit=size_limit,
        max_height=max_height,
        media_type_override=media_type_override,
        codec_pref=codec_pref,
        preferred_audio_ext=preferred_audio_ext,
    )

    lines: list[str] = []
    header_parts = [extractor]
    if media_type == "live":
        header_parts.append("🔴 直播中")
    elif height > 0 and media_type == "video":
        header_parts.append(f"{height}p")
    elif media_type == "audio":
        header_parts.append("音频")
    if duration > 0:
        header_parts.append(_format_duration(duration))
    lines.append(" · ".join(header_parts))

    stat_parts: list[str] = []
    if info.get("view_count") is not None:
        stat_parts.append(f"播放:{_format_count(info['view_count'])}")
    if info.get("like_count") is not None:
        stat_parts.append(f"点赞:{_format_count(info['like_count'])}")
    if info.get("comment_count") is not None:
        stat_parts.append(f"评论:{_format_count(info['comment_count'])}")
    if info.get("repost_count") is not None:
        stat_parts.append(f"转发:{_format_count(info['repost_count'])}")
    if stat_parts:
        lines.append(" ".join(stat_parts))

    upload_date = _format_upload_date(info)
    if upload_date:
        lines.append(f"发布日期:{upload_date}")

    if media_type == "live":
        lines.append("直播流暂不支持直接下载上传，请点击上方链接观看。")

    desc = (info.get("description") or "").strip()
    if desc:
        if len(desc) > 500:
            desc = desc[:497] + "..."
        lines.append(desc)

    safe_ext = _sanitize_filename_part(extractor.lower(), 24)
    safe_id = _sanitize_filename_part(media_id, 64)
    safe_tag = _sanitize_filename_part(quality_tag, 24)

    media_info: MediaInfo | None = None
    if media_type == "image" and fallback_url:
        media_info = MediaInfo(
            urls=[fallback_url],
            type="image",
            thumbnail=info.get("thumbnail") or fallback_url,
            dimension={"width": width, "height": height, "rotate": 0},
            title=title,
            filenames=[f"ytdlp_{safe_ext}_{safe_id}.{expected_ext or 'jpg'}"],
            thumbnail_filename=f"ytdlp_{safe_ext}_{safe_id}_thumb.jpg",
            need_download=True,
            fallback_url=fallback_url,
            meta={
                "webpage_url": webpage_url,
                "extractor": extractor,
            },
        )
    elif media_type in ("video", "audio"):
        media_info = MediaInfo(
            urls=[webpage_url],
            type=media_type,
            thumbnail=info.get("thumbnail") or "",
            duration=duration,
            dimension={"width": width, "height": height, "rotate": 0},
            title=title,
            filenames=[f"ytdlp_{safe_ext}_{safe_id}_{safe_tag}.{expected_ext}"],
            thumbnail_filename=f"ytdlp_{safe_ext}_{safe_id}_thumb.jpg",
            need_download=True,
            merge_streams=False,
            fallback_url=fallback_url,
            meta={
                "webpage_url": webpage_url,
                "format_spec": format_spec,
                "quality_tag": quality_tag,
                "max_height": max_height,
                "preferred_audio_ext": preferred_audio_ext,
                "extractor": extractor,
                **(
                    {"estimated_size_bytes": est_size}
                    if (est_size := _estimate_fallback_size_bytes(info, fallback_url, float(duration or 0))) > 0
                    else {}
                ),
            },
        )

    return ParsedContent(
        url=webpage_url,
        source_url=source_url,
        author=Author(name=info.get("uploader") or "", uid="", url=info.get("uploader_url") or ""),
        title=title,
        content="\n".join(lines),
        extra_markdown=f"[{escape_markdown(title)}]({_escape_markdown_url(webpage_url)})",
        media=media_info,
        cache_keys={"ytdlp:info": cache_key},
        provider="ytdlp",
    )


class YtDlpProvider(Provider):
    name = "ytdlp"

    def can_handle(self, url: str) -> bool:
        return is_supported_url(url)

    async def _parse_one(
        self,
        raw_url: str,
        constraints: MediaConstraints,
        extra: dict | None = None,
    ) -> ParsedContent:
        try:
            normalized = normalize_url(raw_url)
            verify_public_host(normalized)
        except YtDlpUrlError as err:
            raise YtDlpException("链接校验失败", raw_url, err, is_unsupported=True)

        cache_key = f"ytdlp:info:{hashlib.sha256(normalized.encode('utf-8')).hexdigest()}"
        info: dict | None = None
        try:
            cached = await RedisCache().get(cache_key)
            if cached:
                info = orjson.loads(cached)
                logger.info(f"命中 yt-dlp 缓存: {normalized}")
        except Exception as err:
            logger.warning(f"读取 yt-dlp 缓存失败: {err}")

        if info is None:
            try:
                info = await asyncio.wait_for(
                    asyncio.to_thread(_extract_info_sync, normalized),
                    timeout=_EXTRACT_TIMEOUT,
                )
            except asyncio.TimeoutError:
                raise YtDlpException("媒体解析超时", normalized)
            except (ExtractorError, DownloadError) as err:
                msg = str(err)
                unsupported = "Unsupported URL" in msg or "No video formats found" in msg
                raise YtDlpException("媒体解析失败", normalized, msg, is_unsupported=unsupported)
            except YtDlpException:
                raise
            except Exception as err:
                raise YtDlpException("媒体解析异常", normalized, err)

            try:
                await RedisCache().set(
                    cache_key,
                    orjson.dumps(info),
                    ex=_cache_ttl(),
                    nx=False,
                )
            except Exception as err:
                logger.warning(f"写入 yt-dlp 缓存失败: {err}")

        return _build_parsed_content(info, normalized, constraints, extra, cache_key)

    async def parse(
        self,
        urls: list[str],
        constraints: MediaConstraints,
        extra: dict | None = None,
    ) -> list[ParsedContent | Exception]:
        unique_urls = list(dict.fromkeys(urls))
        tasks = [self._parse_one(url, constraints, extra=extra) for url in unique_urls]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        return list(results)

    async def _download_thumbnail(
        self,
        thumb_url: str,
        filename: str,
        compression: bool,
    ) -> Path | None:
        if not thumb_url:
            return None
        try:
            verify_public_host(normalize_url(thumb_url))
        except YtDlpUrlError:
            return None

        _LOCAL_MEDIA_DIR.mkdir(parents=True, exist_ok=True)
        out_path = _LOCAL_MEDIA_DIR / f"{uuid4().hex}_{filename or 'thumb.jpg'}"
        proxy = os.environ.get("FILE_PROXY") or os.environ.get("HTTP_PROXY")
        try:
            async with httpx.AsyncClient(
                http2=True,
                follow_redirects=True,
                proxy=proxy,
                timeout=20.0,
                headers={"User-Agent": get_ytdlp_user_agent()},
            ) as client:
                resp = await client.get(thumb_url)
                resp.raise_for_status()
                raw_bytes = resp.content
            if compression:
                img_bytes = compress(BytesIO(raw_bytes), size=320, format="JPEG").getvalue()
            else:
                img_bytes = raw_bytes
            out_path.write_bytes(img_bytes)
            return out_path
        except Exception as err:
            logger.warning(f"缩略图下载失败: {thumb_url} -> {err}")
            out_path.unlink(missing_ok=True)
            return None

    async def prepare_media(
        self,
        content: ParsedContent,
        constraints: MediaConstraints,
        *,
        cache_lookup=None,
        no_media: bool = False,
        compression: bool = True,
        progress_callback: ProgressCallback | None = None,
        cancel_event: threading.Event | None = None,
    ) -> PreparedMedia:
        if not content.media:
            return PreparedMedia(files=[], thumbnail=None)

        thumb_path = await self._download_thumbnail(
            content.media.thumbnail,
            content.media.thumbnail_filename,
            compression=compression,
        )
        cleanup_paths: list[Path] = [thumb_path] if thumb_path else []

        if no_media:
            return PreparedMedia(files=[], thumbnail=thumb_path, cleanup_paths=cleanup_paths)

        logical_filename = content.media.filenames[0] if content.media.filenames else ""
        if cache_lookup is not None and logical_filename:
            cached_id = await cache_lookup(logical_filename)
            if cached_id:
                logger.info(f"命中媒体缓存: {logical_filename}")
                return PreparedMedia(files=[cached_id], thumbnail=thumb_path, cleanup_paths=cleanup_paths)

        if content.media.type == "image":
            img_url = content.media.urls[0]
            try:
                verify_public_host(normalize_url(img_url))
            except YtDlpUrlError as err:
                raise YtDlpException("图片链接校验失败", img_url, err)
            _LOCAL_MEDIA_DIR.mkdir(parents=True, exist_ok=True)
            img_path = _LOCAL_MEDIA_DIR / f"{uuid4().hex}_{logical_filename or 'image.jpg'}"
            proxy = os.environ.get("FILE_PROXY") or os.environ.get("HTTP_PROXY")
            async with httpx.AsyncClient(
                http2=True,
                follow_redirects=True,
                proxy=proxy,
                timeout=30.0,
                headers={"User-Agent": get_ytdlp_user_agent()},
            ) as client:
                resp = await client.get(img_url)
                resp.raise_for_status()
                data = compress(BytesIO(resp.content)).getvalue() if compression else resp.content
            img_path.write_bytes(data)
            cleanup_paths.append(img_path)
            return PreparedMedia(files=[img_path], thumbnail=thumb_path, cleanup_paths=cleanup_paths)

        source_url = content.media.meta.get("webpage_url") or content.url
        try:
            verify_public_host(normalize_url(source_url))
        except YtDlpUrlError as err:
            raise YtDlpException("下载链接校验失败", source_url, err)

        size_limit = int(os.environ.get("VIDEO_SIZE_LIMIT", constraints.max_upload_size))
        format_spec = content.media.meta.get("format_spec") or "bv*+ba/b"
        preferred_audio_ext = content.media.meta.get("preferred_audio_ext") or "m4a"

        _LOCAL_MEDIA_DIR.mkdir(parents=True, exist_ok=True)
        work_dir = _LOCAL_MEDIA_DIR / f"ytdlp_{uuid4().hex}"
        work_dir.mkdir(parents=True, exist_ok=True)

        is_youtube = _is_youtube_extractor(str(content.media.meta.get("extractor") or ""), source_url)
        force_hevc = False if is_youtube else None

        local_cancel = cancel_event or threading.Event()
        bridge = SyncProgressBridge(asyncio.get_running_loop(), progress_callback) if progress_callback else None
        sync_cb = bridge.emit if bridge else None

        try:
            if progress_callback is not None:
                await progress_callback("📥 正在连接并下载媒体...")
            downloaded_path, dl_info = await asyncio.wait_for(
                asyncio.to_thread(
                    _download_media_sync,
                    source_url,
                    work_dir,
                    format_spec,
                    content.media.type,
                    preferred_audio_ext,
                    progress_callback=sync_cb,
                    cancel_event=local_cancel,
                ),
                timeout=_DOWNLOAD_TIMEOUT,
            )

            if content.media.type == "video":
                downloaded_path = await asyncio.to_thread(
                    ensure_apple_hevc,
                    downloaded_path,
                    size_limit=size_limit,
                    force_hevc=force_hevc,
                    progress_callback=sync_cb,
                    cancel_event=local_cancel,
                )

            file_size = downloaded_path.stat().st_size
            if file_size > size_limit and content.media.type == "video" and size_limit <= 100 * 1024 * 1024:
                logger.warning(
                    f"下载文件大小 ({file_size / 1024 / 1024:.1f} MB) 超出限制 "
                    f"({size_limit / 1024 / 1024:.1f} MB)，尝试降级到 480p 重新下载"
                )
                if progress_callback is not None:
                    await progress_callback("📥 原画质超出上传限制，正在降级为 480p 下载...")
                downloaded_path.unlink(missing_ok=True)
                use_hevc_filter = is_hevc_preferred() and not is_youtube
                pref_filter = "[vcodec~='^(hev|hvc|h265)']" if use_hevc_filter else "[vcodec~='^(avc|h264)']"
                fallback_spec = (
                    f"bestvideo[height<=480]{pref_filter}+bestaudio[ext=m4a]/"
                    "bestvideo[height<=480]+bestaudio/best[height<=480]/best[height<=360]/worst"
                )
                downloaded_path, dl_info = await asyncio.wait_for(
                    asyncio.to_thread(
                        _download_media_sync,
                        source_url,
                        work_dir,
                        fallback_spec,
                        "video",
                        preferred_audio_ext,
                        progress_callback=sync_cb,
                        cancel_event=local_cancel,
                    ),
                    timeout=_DOWNLOAD_TIMEOUT,
                )
                downloaded_path = await asyncio.to_thread(
                    ensure_apple_hevc,
                    downloaded_path,
                    size_limit=size_limit,
                    force_hevc=force_hevc,
                    progress_callback=sync_cb,
                    cancel_event=local_cancel,
                )
                file_size = downloaded_path.stat().st_size

            if file_size > size_limit:
                raise YtDlpException(
                    f"媒体文件过大 ({file_size / 1024 / 1024:.1f} MB)，超过上传限制 ({size_limit / 1024 / 1024:.1f} MB)",
                    source_url,
                )

            actual_ext = downloaded_path.suffix.lstrip(".") or (
                preferred_audio_ext if content.media.type == "audio" else "mp4"
            )
            if logical_filename:
                final_logical_name = str(Path(logical_filename).with_suffix(f".{actual_ext}"))
                content.media.filenames = [final_logical_name]
            else:
                final_logical_name = downloaded_path.name

            if dl_info:
                w = int(dl_info.get("width") or content.media.dimension.get("width") or 0)
                h = int(dl_info.get("height") or content.media.dimension.get("height") or 0)
                if w and h:
                    content.media.dimension = {"width": w, "height": h, "rotate": 0}
                dur = round(float(dl_info.get("duration") or 0))
                if dur > 0:
                    content.media.duration = dur

            final_path = _LOCAL_MEDIA_DIR / f"{uuid4().hex}_{final_logical_name}"
            shutil.move(str(downloaded_path), str(final_path))
            cleanup_paths.append(final_path)
            logger.info(f"yt-dlp 下载完成: {final_path} ({file_size / 1024 / 1024:.2f} MB)")
            return PreparedMedia(files=[final_path], thumbnail=thumb_path, cleanup_paths=cleanup_paths)
        except asyncio.CancelledError:
            local_cancel.set()
            raise
        except (DownloadCancelled, PostprocessCancelled):
            local_cancel.set()
            raise asyncio.CancelledError
        except asyncio.TimeoutError:
            local_cancel.set()
            raise YtDlpException("媒体下载超时", source_url)
        except (ExtractorError, DownloadError) as err:
            raise YtDlpException("媒体下载失败", source_url, err)
        finally:
            if bridge is not None:
                bridge.close()
            shutil.rmtree(work_dir, ignore_errors=True)
