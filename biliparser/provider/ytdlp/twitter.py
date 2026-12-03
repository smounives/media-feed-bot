"""Twitter/X FxEmbed (FxTwitter API) runtime fallback for yt-dlp."""

from __future__ import annotations

import os
import re
from typing import TYPE_CHECKING

import httpx

from ...utils import logger
from .oauth import _proxy_from_env
from .urls import allowed_public_url, get_ytdlp_user_agent

if TYPE_CHECKING:
    from typing import Any

DEFAULT_FXTWITTER_API_BASE = "https://api.fxtwitter.com"
_STATUS_URL_RE = re.compile(
    r"https?://(?:(?:www|m(?:obile)?)\.)?(?:twitter\.com|x\.com|fxtwitter\.com|fixupx\.com|vxtwitter\.com|twittpr\.com)/"
    r"(?P<screen_name>[^/?#]+)/status(?:es)?/(?P<id>\d+)(?:/(?P<media_type>video|photo)/(?P<index>\d+))?",
    re.IGNORECASE,
)
_DIM_IN_URL_RE = re.compile(r"/(\d{2,5})x(\d{2,5})/")
_IMAGE_EXTS = {"jpg", "jpeg", "png", "webp", "gif"}
_PATCHED_TWITTER = False


def get_fxtwitter_api_base() -> str:
    """Return configured FxTwitter API base URL."""
    configured = os.environ.get("FXTWITTER_API_BASE", "").strip().rstrip("/")
    return configured or DEFAULT_FXTWITTER_API_BASE


def parse_twitter_status_url(url: str) -> tuple[str | None, str, str | None, int | None] | None:
    """Extract (screen_name, tweet_id, media_type, 1-based index) from a Twitter/X URL."""
    match = _STATUS_URL_RE.match((url or "").strip())
    if not match:
        return None
    screen_name = match.group("screen_name")
    twid = match.group("id")
    media_type = match.group("media_type")
    idx_raw = match.group("index")
    index = int(idx_raw) if idx_raw and idx_raw.isdigit() else None
    return screen_name, twid, media_type.lower() if media_type else None, index


def _extract_dims_from_url(url: str) -> tuple[int, int]:
    match = _DIM_IN_URL_RE.search(url)
    if not match:
        return 0, 0
    return int(match.group(1)), int(match.group(2))


def _infer_image_ext(url: str) -> str:
    lower = url.split("?", 1)[0].lower()
    if "." in lower.rsplit("/", 1)[-1]:
        ext = lower.rsplit(".", 1)[-1]
        if ext in _IMAGE_EXTS:
            return ext
    for ext in _IMAGE_EXTS:
        if f"format={ext}" in url.lower():
            return ext
    return "jpg"


def _author_fields(tweet: dict[str, Any], fallback_screen: str | None) -> tuple[str, str, str]:
    author = tweet.get("author") if isinstance(tweet.get("author"), dict) else {}
    screen_name = str(author.get("screen_name") or fallback_screen or "").strip()
    name = str(author.get("name") or "").strip()
    if name and screen_name:
        display = f"{name} (@{screen_name})"
    else:
        display = name or (f"@{screen_name}" if screen_name else "Twitter")
    uploader_url = str(author.get("url") or (f"https://x.com/{screen_name}" if screen_name else "")).strip()
    return display, screen_name, uploader_url


def _format_title(tweet_text: str, author_display: str, twid: str, index: int | None = None, total: int = 1) -> str:
    clean_text = " ".join((tweet_text or "").split()).strip()
    base = f"{author_display} - {clean_text}" if clean_text else f"{author_display} - {twid}"
    if len(base) > 120:
        base = f"{base[:117].rstrip()}..."
    if total > 1 and index is not None:
        return f"{base} ({index}/{total})"
    return base


def _collect_tweet_media(tweet: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Collect (videos_and_gifs, photos) from tweet media or its quoted tweet."""
    media = tweet.get("media")
    if not isinstance(media, dict) or not any(media.get(k) for k in ("videos", "photos", "all")):
        quote = tweet.get("quote")
        media = quote.get("media") if isinstance(quote, dict) else None
    if not isinstance(media, dict):
        return [], []

    videos: list[dict[str, Any]] = []
    seen_video_urls: set[str] = set()

    def _add_video(item: Any) -> None:
        if not isinstance(item, dict):
            return
        item_url = str(item.get("url") or "").strip()
        if item_url and item_url in seen_video_urls:
            return
        if item_url:
            seen_video_urls.add(item_url)
        videos.append(item)

    for v in media.get("videos") or []:
        _add_video(v)
    for item in media.get("all") or []:
        if isinstance(item, dict) and str(item.get("type") or "").lower() in {"video", "gif"}:
            _add_video(item)

    photos: list[dict[str, Any]] = [
        p for p in (media.get("photos") or []) if isinstance(p, dict) and str(p.get("url") or "").strip()
    ]
    if not photos:
        photos = [
            p
            for p in (media.get("all") or [])
            if isinstance(p, dict) and str(p.get("type") or "").lower() == "photo" and str(p.get("url") or "").strip()
        ]
    return videos, photos


def _build_video_formats(media: dict[str, Any]) -> tuple[list[dict[str, Any]], int, int]:
    media_w = int(media.get("width") or 0)
    media_h = int(media.get("height") or 0)
    raw_formats = media.get("formats") or media.get("variants") or []

    formats: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    used_ids: set[str] = set()

    def _unique_id(prefix: str) -> str:
        candidate = prefix
        suffix = 1
        while candidate in used_ids:
            candidate = f"{prefix}-{suffix}"
            suffix += 1
        used_ids.add(candidate)
        return candidate

    for fmt in raw_formats if isinstance(raw_formats, list) else []:
        if not isinstance(fmt, dict):
            continue
        fmt_url = str(fmt.get("url") or "").strip()
        if not fmt_url or fmt_url in seen_urls or not allowed_public_url(fmt_url):
            continue
        seen_urls.add(fmt_url)

        container = str(fmt.get("container") or "").lower()
        clean_path = fmt_url.split("?", 1)[0].lower()
        is_hls = container in {"m3u8", "hls"} or clean_path.endswith(".m3u8")
        codec = str(fmt.get("codec") or "h264").strip() or "h264"

        if is_hls:
            formats.append(
                {
                    "format_id": _unique_id("hls"),
                    "url": fmt_url,
                    "ext": "mp4",
                    "protocol": "m3u8_native",
                    "vcodec": codec,
                    "acodec": "mp4a.40.2",
                    "preference": -1,
                }
            )
            continue

        raw_bitrate = fmt.get("bitrate")
        tbr = float(raw_bitrate) / 1000.0 if isinstance(raw_bitrate, (int, float)) and raw_bitrate > 0 else 0.0
        url_w, url_h = _extract_dims_from_url(fmt_url)
        width = int(fmt.get("width") or 0) or url_w or (media_w if len(raw_formats) == 1 else 0)
        height = int(fmt.get("height") or 0) or url_h or (media_h if len(raw_formats) == 1 else 0)
        fmt_entry: dict[str, Any] = {
            "format_id": _unique_id(f"http-{round(tbr)}" if tbr > 0 else "http"),
            "url": fmt_url,
            "ext": "mp4",
            "protocol": "https",
            "vcodec": codec,
            "acodec": "mp4a.40.2",
        }
        if width > 0:
            fmt_entry["width"] = width
        if height > 0:
            fmt_entry["height"] = height
        if tbr > 0:
            fmt_entry["tbr"] = round(tbr, 3)
        formats.append(fmt_entry)

    direct_url = str(media.get("url") or "").strip()
    if direct_url and direct_url not in seen_urls and allowed_public_url(direct_url):
        seen_urls.add(direct_url)
        url_w, url_h = _extract_dims_from_url(direct_url)
        direct_entry: dict[str, Any] = {
            "format_id": _unique_id("http-direct"),
            "url": direct_url,
            "ext": "mp4",
            "protocol": "https",
            "vcodec": "h264",
            "acodec": "mp4a.40.2",
        }
        if url_w or media_w:
            direct_entry["width"] = url_w or media_w
        if url_h or media_h:
            direct_entry["height"] = url_h or media_h
        formats.append(direct_entry)

    max_w = max([int(f.get("width") or 0) for f in formats] + [media_w])
    max_h = max([int(f.get("height") or 0) for f in formats] + [media_h])
    return formats, max_w, max_h


def _base_tweet_metadata(tweet: dict[str, Any], twid: str, screen_name: str | None) -> dict[str, Any]:
    author_display, norm_screen, uploader_url = _author_fields(tweet, screen_name)
    created_ts = tweet.get("created_timestamp")
    timestamp = int(created_ts) if isinstance(created_ts, (int, float)) and created_ts > 0 else None
    webpage_url = str(tweet.get("url") or f"https://x.com/{norm_screen or 'i'}/status/{twid}").strip()
    if not allowed_public_url(webpage_url):
        webpage_url = f"https://x.com/{norm_screen or 'i'}/status/{twid}"

    return {
        "description": str(tweet.get("text") or ""),
        "uploader": author_display,
        "uploader_id": norm_screen or None,
        "uploader_url": uploader_url or None,
        "timestamp": timestamp,
        "view_count": tweet.get("views") if isinstance(tweet.get("views"), int) else None,
        "like_count": tweet.get("likes") if isinstance(tweet.get("likes"), int) else None,
        "repost_count": tweet.get("retweets") if isinstance(tweet.get("retweets"), int) else None,
        "comment_count": tweet.get("replies") if isinstance(tweet.get("replies"), int) else None,
        "webpage_url": webpage_url,
        "extractor": "twitter",
        "extractor_key": "Twitter",
    }


def _video_info_dict(
    tweet: dict[str, Any],
    twid: str,
    screen_name: str | None,
    media: dict[str, Any],
    index: int | None = None,
    total: int = 1,
) -> dict[str, Any] | None:
    formats, width, height = _build_video_formats(media)
    if not formats:
        return None
    meta = _base_tweet_metadata(tweet, twid, screen_name)
    thumb = str(media.get("thumbnail_url") or "").strip()
    duration_raw = media.get("duration")
    duration = float(duration_raw) if isinstance(duration_raw, (int, float)) and duration_raw > 0 else None
    return {
        **meta,
        "id": f"{twid}_{index}" if total > 1 and index is not None else twid,
        "title": _format_title(meta["description"], meta["uploader"], twid, index=index, total=total),
        "duration": duration,
        "width": width or None,
        "height": height or None,
        "thumbnail": thumb if thumb and allowed_public_url(thumb) else None,
        "formats": formats,
    }


def _photo_info_dict(
    tweet: dict[str, Any],
    twid: str,
    screen_name: str | None,
    photo: dict[str, Any],
    index: int | None = None,
    total: int = 1,
) -> dict[str, Any] | None:
    photo_url = str(photo.get("url") or "").strip()
    if not photo_url or not allowed_public_url(photo_url):
        return None
    meta = _base_tweet_metadata(tweet, twid, screen_name)
    ext = _infer_image_ext(photo_url)
    return {
        **meta,
        "id": f"{twid}_p{index}" if total > 1 and index is not None else twid,
        "title": _format_title(meta["description"], meta["uploader"], twid, index=index, total=total),
        "url": photo_url,
        "ext": ext,
        "vcodec": "none",
        "acodec": "none",
        "width": int(photo.get("width") or 0) or None,
        "height": int(photo.get("height") or 0) or None,
        "thumbnail": photo_url,
    }


def build_info_from_fxtwitter(
    ie: Any,
    tweet: dict[str, Any],
    twid: str,
    screen_name: str | None = None,
    media_type: str | None = None,
    index: int | None = None,
) -> dict[str, Any] | None:
    """Convert an FxTwitter tweet payload into a yt-dlp single info_dict or playlist_result."""
    videos, photos = _collect_tweet_media(tweet)
    if not videos and not photos:
        return None

    meta = _base_tweet_metadata(tweet, twid, screen_name)
    norm_screen = str(meta.get("uploader_id") or screen_name or "i")

    if videos and media_type != "photo":
        if index is not None and 1 <= index <= len(videos):
            return _video_info_dict(
                tweet,
                twid,
                screen_name,
                videos[index - 1],
                index=index,
                total=len(videos),
            )
        if len(videos) == 1:
            return _video_info_dict(tweet, twid, screen_name, videos[0])

        entries: list[dict[str, Any]] = []
        for idx, video in enumerate(videos, start=1):
            dur_raw = video.get("duration")
            dur = round(float(dur_raw)) if isinstance(dur_raw, (int, float)) and dur_raw > 0 else None
            entries.append(
                ie.url_result(
                    f"https://x.com/{norm_screen}/status/{twid}/video/{idx}",
                    "Twitter",
                    f"{twid}_{idx}",
                    _format_title(meta["description"], meta["uploader"], twid, index=idx, total=len(videos)),
                    uploader=meta["uploader"],
                    duration=dur,
                )
            )
        first_thumb = str(videos[0].get("thumbnail_url") or "").strip()
        return ie.playlist_result(
            entries,
            twid,
            title=_format_title(meta["description"], meta["uploader"], twid),
            description=meta["description"] or None,
            thumbnail=first_thumb if first_thumb and allowed_public_url(first_thumb) else None,
            uploader=meta["uploader"],
            timestamp=meta["timestamp"],
            webpage_url=meta["webpage_url"],
        )

    if photos:
        if index is not None and 1 <= index <= len(photos):
            return _photo_info_dict(
                tweet,
                twid,
                screen_name,
                photos[index - 1],
                index=index,
                total=len(photos),
            )
        if len(photos) == 1:
            return _photo_info_dict(tweet, twid, screen_name, photos[0])

        entries = []
        for idx, _photo in enumerate(photos, start=1):
            entries.append(
                ie.url_result(
                    f"https://x.com/{norm_screen}/status/{twid}/photo/{idx}",
                    "Twitter",
                    f"{twid}_p{idx}",
                    _format_title(meta["description"], meta["uploader"], twid, index=idx, total=len(photos)),
                    uploader=meta["uploader"],
                )
            )
        first_photo = str(photos[0].get("url") or "").strip()
        return ie.playlist_result(
            entries,
            twid,
            title=_format_title(meta["description"], meta["uploader"], twid),
            description=meta["description"] or None,
            thumbnail=first_photo if first_photo and allowed_public_url(first_photo) else None,
            uploader=meta["uploader"],
            timestamp=meta["timestamp"],
            webpage_url=meta["webpage_url"],
        )

    return None


def fetch_fxtwitter_tweet_sync(
    screen_name: str | None,
    twid: str,
    proxy: str | None = None,
) -> dict[str, Any] | None:
    """Query FxTwitter API (using curl_cffi TLS impersonation) for a tweet JSON payload."""
    user_seg = screen_name.strip() if screen_name and screen_name.strip() else "i"
    api_url = f"{get_fxtwitter_api_base()}/{user_seg}/status/{twid}"
    if not allowed_public_url(api_url):
        return None

    eff_proxy = proxy or _proxy_from_env()
    headers = {"Accept": "application/json", "User-Agent": get_ytdlp_user_agent()}

    try:
        from curl_cffi import requests as curl_requests

        proxies = {"http": eff_proxy, "https": eff_proxy} if eff_proxy else None
        resp = curl_requests.get(
            api_url,
            impersonate="chrome",
            headers=headers,
            proxies=proxies,
            timeout=15,
        )
    except ImportError:
        resp = httpx.get(
            api_url,
            headers=headers,
            proxy=eff_proxy,
            follow_redirects=True,
            timeout=15.0,
        )

    if getattr(resp, "status_code", 0) != 200:
        logger.debug(f"FxTwitter API returned HTTP {getattr(resp, 'status_code', None)} for status {twid}")
        return None

    try:
        payload = resp.json()
    except ValueError:
        return None

    if not isinstance(payload, dict) or not isinstance(payload.get("tweet"), dict):
        return None
    return payload["tweet"]


def patch_ytdlp_twitter_fallback() -> None:
    """Patch TwitterIE._real_extract to fall back to FxTwitter API when yt-dlp fails."""
    global _PATCHED_TWITTER
    if _PATCHED_TWITTER:
        return

    try:
        from yt_dlp.extractor.twitter import TwitterIE
        from yt_dlp.utils import ExtractorError
    except ImportError:
        # Minimal test wheels or custom builds may omit optional extractors.
        return

    orig_real_extract = TwitterIE._real_extract

    def _patched_real_extract(self, url):
        try:
            return orig_real_extract(self, url)
        except ExtractorError as orig_err:
            parsed = parse_twitter_status_url(url)
            if parsed is None:
                try:
                    twid = self._match_id(url)
                except Exception:
                    raise orig_err from None
                screen_name, media_type, index = None, None, None
            else:
                screen_name, twid, media_type, index = parsed

            proxy = self.get_param("proxy") if hasattr(self, "get_param") else None
            try:
                tweet = fetch_fxtwitter_tweet_sync(screen_name, twid, proxy=proxy)
            except Exception as fb_err:
                logger.debug(f"FxTwitter fallback request failed for {twid}: {fb_err}")
                raise orig_err from None

            if not tweet:
                raise orig_err from None

            info = build_info_from_fxtwitter(
                self,
                tweet,
                twid,
                screen_name=screen_name,
                media_type=media_type,
                index=index,
            )
            if not info:
                raise orig_err from None

            logger.info(f"Twitter/X yt-dlp extraction failed ({orig_err}); fell back to FxTwitter for {twid}")
            return info

    TwitterIE._real_extract = _patched_real_extract
    _PATCHED_TWITTER = True
