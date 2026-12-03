"""URL extraction, SSRF validation, and yt-dlp extractor matching helpers."""

import ipaddress
import os
import re
import socket
from functools import lru_cache
from urllib.parse import urlsplit, urlunsplit

from ..bilibili.urls import is_bilibili_link

_BARE_DOMAIN_TLDS = "com|net|org|tv|be|cn|io|me|gg|jp|co|cc|fm|ly|im|so|app|video|live|social|moe|ink|to|re|is|it|ru|de|uk|fr|kr|tw|hk|sg"
GENERIC_URL_REGEX = re.compile(
    rf"(?:https?://[A-Za-z0-9\-._~:/?#\[\]@!$&()*+,;=%]+"
    rf"|(?<![A-Za-z0-9@./:-])(?:[A-Za-z0-9-]+\.)+(?:{_BARE_DOMAIN_TLDS})/[A-Za-z0-9\-._~:/?#\[\]@!$&()*+,;=%]+)",
    re.IGNORECASE,
)
_TRAILING_PUNCTUATION = ".,;:!?)]}>\"'。，；：！？）】》」』、"

DIRECT_MEDIA_EXTENSIONS = (
    ".mp4",
    ".mov",
    ".webm",
    ".mkv",
    ".avi",
    ".flv",
    ".m4v",
    ".mp3",
    ".m4a",
    ".flac",
    ".ogg",
    ".opus",
    ".wav",
    ".aac",
    ".m3u8",
)

_BLOCKED_HOSTNAMES = {"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"}
_BLOCKED_SUFFIXES = (".local", ".internal", ".localhost", ".arpa", ".home.arpa")
_ALLOWED_PORTS = (None, 80, 443)
_BLOCKED_LOGIN_HOSTS = ("vimeo.com", "reddit.com", "redd.it", "facebook.com", "fb.watch", "fb.com")
_TWITTER_MIRROR_HOSTS = frozenset({"fxtwitter.com", "fixupx.com", "vxtwitter.com", "twittpr.com"})
_TWITTER_STATUS_PATH_RE = re.compile(r"^/(?:i/web/|[^/]+/)?status(?:es)?/\d+(?:/|$)", re.IGNORECASE)
DEFAULT_CHROME_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"
)


def get_ytdlp_user_agent() -> str:
    """Return the Chrome User-Agent string used by yt-dlp extractors and media fetches."""
    configured = os.environ.get("YTDLP_USER_AGENT", "").strip()
    return configured or DEFAULT_CHROME_USER_AGENT


class YtDlpUrlError(ValueError):
    """Raised when a URL fails validation for yt-dlp."""


def _strip_trailing_punctuation(url: str) -> str:
    while url and url[-1] in _TRAILING_PUNCTUATION:
        # Preserve balanced closing parens in Wikipedia-style URLs like https://en.wikipedia.org/wiki/Foo_(bar)
        if url[-1] == ")" and url.count("(") >= url.count(")"):
            break
        url = url[:-1]
    return url


def extract_generic_urls(text: str) -> list[str]:
    """Extract clean http(s) URLs from message text."""
    if not text:
        return []
    urls: list[str] = []
    for match in GENERIC_URL_REGEX.findall(text):
        cleaned = _strip_trailing_punctuation(match)
        if cleaned:
            urls.append(cleaned)
    return urls


def _is_disallowed_ip(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    return ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified


def allowed_public_url(url: str) -> bool:
    """Validate that URL is a safe public http(s) URL (no SSRF, no local hosts)."""
    if not url or "\\" in url or any(ord(c) <= 32 or ord(c) == 127 for c in url):
        return False
    try:
        parsed = urlsplit(url)
        hostname = (parsed.hostname or "").rstrip(".").lower()
        if (
            parsed.scheme.lower() not in ("http", "https")
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port not in _ALLOWED_PORTS
            or not hostname
        ):
            return False
    except ValueError:
        return False

    if hostname in _BLOCKED_HOSTNAMES or any(hostname.endswith(sfx) for sfx in _BLOCKED_SUFFIXES):
        return False

    try:
        ipaddress.ip_address(hostname)
        return not _is_disallowed_ip(hostname)
    except ValueError:
        # Domain name: require at least one dot (blocks single-label Docker service names like "redis")
        return "." in hostname


def is_blocked_login_host(hostname: str) -> bool:
    """Return True if hostname belongs to a disabled login-required site."""
    host = (hostname or "").rstrip(".").lower()
    return any(host == blocked or host.endswith(f".{blocked}") for blocked in _BLOCKED_LOGIN_HOSTS)


def _is_twitter_mirror_host(hostname: str) -> bool:
    return hostname in _TWITTER_MIRROR_HOSTS or any(
        hostname == f"{prefix}{host}" for host in _TWITTER_MIRROR_HOSTS for prefix in ("www.", "m.", "mobile.")
    )


def normalize_url(url: str) -> str:
    """Normalize and validate an external URL for yt-dlp."""
    raw = (url or "").strip()
    if not raw:
        raise YtDlpUrlError("空链接")
    candidate = raw if "://" in raw else f"https://{raw}"
    if not allowed_public_url(candidate):
        raise YtDlpUrlError(f"不支持或不安全的链接: {raw}")
    parsed = urlsplit(candidate)
    hostname = (parsed.hostname or "").rstrip(".").lower()
    if is_blocked_login_host(hostname):
        raise YtDlpUrlError(f"暂不支持需要登录的站点: {hostname}")
    if _is_twitter_mirror_host(hostname) and _TWITTER_STATUS_PATH_RE.match(parsed.path):
        netloc = "x.com" if parsed.port is None else f"x.com:{parsed.port}"
        return urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))
    return candidate


def is_supported_url(url: str) -> bool:
    """Return True if URL is a valid public HTTP(S) URL not owned by BilibiliProvider."""
    raw = (url or "").strip()
    if not raw or is_bilibili_link(raw):
        return False
    if "://" not in raw and "." not in raw.split("/", 1)[0]:
        return False
    try:
        normalize_url(raw)
        return True
    except YtDlpUrlError:
        return False


def _resolve_host_ips(hostname: str) -> list[str]:
    infos = socket.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
    return [info[4][0] for info in infos if info and info[4]]


def verify_public_host(url: str) -> None:
    """Resolve hostname via DNS and reject private/loopback/link-local targets."""
    parsed = urlsplit(url)
    hostname = (parsed.hostname or "").rstrip(".").lower()
    if not hostname:
        raise YtDlpUrlError(f"无效主机名: {url}")
    try:
        ipaddress.ip_address(hostname)
        if _is_disallowed_ip(hostname):
            raise YtDlpUrlError(f"拒绝访问内网地址: {hostname}")
        return
    except ValueError:
        pass

    try:
        ips = _resolve_host_ips(hostname)
    except socket.gaierror:
        # Let yt-dlp report network/DNS error if resolution fails transiently
        return
    for ip in ips:
        if _is_disallowed_ip(ip):
            raise YtDlpUrlError(f"拒绝访问内网解析地址: {hostname} -> {ip}")


@lru_cache(maxsize=1)
def _dedicated_extractor_classes() -> tuple:
    from yt_dlp.extractor import gen_extractor_classes

    from .netease import patch_ytdlp_netease_geo

    patch_ytdlp_netease_geo()
    return tuple(cls for cls in gen_extractor_classes() if getattr(cls, "IE_NAME", "") != "generic")


def has_dedicated_extractor(url: str) -> bool:
    """Return True if yt-dlp has a dedicated (non-generic) extractor matching this URL."""
    try:
        normalized = normalize_url(url)
    except YtDlpUrlError:
        return False
    return any(cls.suitable(normalized) for cls in _dedicated_extractor_classes())


def looks_like_media_url(url: str) -> bool:
    """Return True if URL path ends with a common direct media file extension."""
    try:
        path = urlsplit(url).path.lower()
    except ValueError:
        return False
    return any(path.endswith(ext) for ext in DIRECT_MEDIA_EXTENSIONS)
