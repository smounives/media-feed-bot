"""SmartTube-style YouTube TV OAuth2 device-code authentication & yt-dlp header integration."""

from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx

from ...utils import logger

TV_USER_AGENT = (
    "Mozilla/5.0 (ChromiumStylePlatform) Cobalt/25.lts.30.1034943-gold "
    "(unlike Gecko), Unknown_TV_Unknown_0/Unknown (Unknown, Unknown)"
)
_YOUTUBE_TV_URL = "https://www.youtube.com/tv"
_DEVICE_CODE_URL = "https://www.youtube.com/o/oauth2/device/code"
_OAUTH_ENDPOINT = "https://www.youtube.com/o/oauth2/token"
_TV_SCOPE = "http://gdata.youtube.com https://www.googleapis.com/auth/youtube-paid-content"
_DEVICE_GRANT_TYPE = "http://oauth.net/grant_type/device/1.0"
_TV_CLIENT_NAMES = {"tv", "tv_samsung", "tv_downgraded", "tv_simply"}

_OAUTH_LOCK = threading.Lock()
_CACHED_CLIENT_CREDS: tuple[str, str] | None = None
_PATCHED_YTDLP = False


class YouTubeOAuthError(Exception):
    """Raised when YouTube TV OAuth2 device-code authorization fails."""


class OAuthSlowDownError(Exception):
    """Raised when YouTube OAuth token endpoint asks the poller to back off."""


def get_youtube_oauth_path() -> Path:
    """Return path to stored YouTube TV OAuth2 token JSON."""
    configured = os.environ.get("YTDLP_OAUTH_FILE", "").strip()
    if configured:
        return Path(configured)
    data_dir = Path("/app/data")
    if data_dir.is_dir():
        return data_dir / "youtube_oauth.json"
    return Path.cwd() / "data" / "youtube_oauth.json"


def load_youtube_oauth() -> dict[str, Any] | None:
    """Load persisted OAuth token payload from disk, or return None."""
    path = get_youtube_oauth_path()
    if not path.is_file() or path.stat().st_size == 0:
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as err:
        logger.warning(f"读取 YouTube OAuth 凭证失败: {err}")
        return None
    if not isinstance(data, dict) or not data.get("refresh_token"):
        return None
    return data


def save_youtube_oauth(token_data: dict[str, Any]) -> Path:
    """Persist YouTube OAuth token payload with 0600 permissions."""
    path = get_youtube_oauth_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(token_data, ensure_ascii=False, indent=2), encoding="utf-8")
    path.chmod(0o600)
    return path


def clear_youtube_oauth() -> bool:
    """Delete persisted YouTube OAuth token file if present."""
    path = get_youtube_oauth_path()
    if path.exists():
        path.unlink(missing_ok=True)
        return True
    return False


def has_youtube_oauth() -> bool:
    """Return True if a usable YouTube OAuth refresh token exists."""
    return load_youtube_oauth() is not None


def _proxy_from_env() -> str | None:
    return os.environ.get("YTDLP_PROXY") or os.environ.get("HTTP_PROXY") or None


def extract_base_js_url(tv_html: str) -> str:
    """Extract base.js script URL from YouTube TV HTML using SmartTube patterns."""
    patterns = (
        r'id="base-js"\s+src="(.*?)"',
        r"\.src\s*=\s*'(.*?m=base)'",
        r"\.src\s*=\s*'(.*?)';\s*\w\.id\s*=\s*'base-js'",
    )
    for pattern in patterns:
        match = re.search(pattern, tv_html)
        if match:
            url = match.group(1)
            if url.startswith("//"):
                return "https:" + url
            if url.startswith("/"):
                return "https://www.youtube.com" + url
            return url
    raise YouTubeOAuthError("无法从 YouTube TV 页面解析 base.js 脚本地址")


def extract_client_credentials_from_js(js_text: str) -> tuple[str, str]:
    """Extract official TVHTML5 clientId and clientSecret from base.js."""
    patterns = (
        r'clientId:"([-\w]+\.apps\.googleusercontent\.com)",\n?[$\w]+:"(\w+)"',
        r'clientId\s*:\s*"([-\w]+\.apps\.googleusercontent\.com)"[^}]{0,160}?(?:secret|clientSecret|[$\w]+)\s*:\s*"([-\w]+)"',
    )
    for pattern in patterns:
        match = re.search(pattern, js_text)
        if match:
            return match.group(1), match.group(2)
    raise YouTubeOAuthError("无法从 YouTube TV base.js 中提取 OAuth client_id / client_secret")


async def extract_tv_client_credentials(force_refresh: bool = False) -> tuple[str, str]:
    """Fetch YouTube TV HTML + base.js and extract official TV client credentials."""
    global _CACHED_CLIENT_CREDS
    if _CACHED_CLIENT_CREDS is not None and not force_refresh:
        return _CACHED_CLIENT_CREDS

    async with httpx.AsyncClient(
        http2=True,
        follow_redirects=True,
        proxy=_proxy_from_env(),
        timeout=20.0,
        headers={"User-Agent": TV_USER_AGENT},
    ) as client:
        resp_tv = await client.get(_YOUTUBE_TV_URL)
        resp_tv.raise_for_status()
        base_js_url = extract_base_js_url(resp_tv.text)
        resp_js = await client.get(base_js_url)
        resp_js.raise_for_status()

    creds = extract_client_credentials_from_js(resp_js.text)
    _CACHED_CLIENT_CREDS = creds
    return creds


async def request_device_code(device_id: str | None = None) -> dict[str, Any]:
    """Request user_code and device_code from YouTube TV OAuth device endpoint."""
    client_id, client_secret = await extract_tv_client_credentials()
    existing = load_youtube_oauth()
    effective_device_id = device_id or (existing.get("device_id") if existing else None) or str(uuid4())

    async with httpx.AsyncClient(
        http2=True,
        follow_redirects=True,
        proxy=_proxy_from_env(),
        timeout=20.0,
        headers={"User-Agent": TV_USER_AGENT},
    ) as client:
        resp = await client.post(
            _DEVICE_CODE_URL,
            json={
                "client_id": client_id,
                "device_id": effective_device_id,
                "model_name": "ytlr::",
                "scope": _TV_SCOPE,
            },
        )
        resp.raise_for_status()
        data = resp.json()

    if not data.get("device_code") or not data.get("user_code"):
        raise YouTubeOAuthError(f"申请 YouTube 激活码失败: {data.get('error_description') or data}")

    return {
        "client_id": client_id,
        "client_secret": client_secret,
        "device_id": effective_device_id,
        "device_code": data["device_code"],
        "user_code": data["user_code"],
        "verification_url": data.get("verification_url") or "https://www.google.com/device",
        "expires_in": int(data.get("expires_in") or 1800),
        "interval": max(3, int(data.get("interval") or 5)),
    }


async def poll_device_token(session: dict[str, Any]) -> dict[str, Any] | None:
    """Poll YouTube OAuth token endpoint once. Returns token dict on success, None while pending."""
    async with httpx.AsyncClient(
        http2=True,
        follow_redirects=True,
        proxy=_proxy_from_env(),
        timeout=20.0,
        headers={"User-Agent": TV_USER_AGENT},
    ) as client:
        resp = await client.post(
            _OAUTH_ENDPOINT,
            json={
                "code": session["device_code"],
                "client_id": session["client_id"],
                "client_secret": session["client_secret"],
                "grant_type": _DEVICE_GRANT_TYPE,
            },
        )
        data = resp.json()

    err = data.get("error")
    if err:
        if err == "authorization_pending":
            return None
        if err == "slow_down":
            raise OAuthSlowDownError
        desc = data.get("error_description") or err
        raise YouTubeOAuthError(f"授权失败 ({err}): {desc}")

    access_token = data.get("access_token")
    refresh_token = data.get("refresh_token")
    if not access_token or not refresh_token:
        raise YouTubeOAuthError("YouTube 返回的令牌数据不完整")

    expires_in = int(data.get("expires_in") or 3600)
    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "token_type": data.get("token_type") or "Bearer",
        "expires_at": int(time.time()) + expires_in,
        "client_id": session["client_id"],
        "client_secret": session["client_secret"],
        "device_id": session["device_id"],
        "updated_at": int(time.time()),
    }


def refresh_access_token_sync(token_data: dict[str, Any], *, force: bool = False) -> dict[str, Any]:
    """Refresh YouTube TV OAuth access_token synchronously when missing or near expiry."""
    now = time.time()
    if not force and token_data.get("access_token") and float(token_data.get("expires_at") or 0) - now > 120:
        return token_data

    refresh_token = token_data.get("refresh_token")
    client_id = token_data.get("client_id")
    client_secret = token_data.get("client_secret")
    if not refresh_token or not client_id or not client_secret:
        raise YouTubeOAuthError("OAuth 凭证缺少 refresh_token / client_id / client_secret")

    with httpx.Client(
        http2=True,
        follow_redirects=True,
        proxy=_proxy_from_env(),
        timeout=20.0,
        headers={"User-Agent": TV_USER_AGENT},
    ) as client:
        resp = client.post(
            _OAUTH_ENDPOINT,
            json={
                "refresh_token": refresh_token,
                "client_id": client_id,
                "client_secret": client_secret,
                "grant_type": "refresh_token",
            },
        )
        data = resp.json()

    if data.get("error") or not data.get("access_token"):
        err_msg = data.get("error_description") or data.get("error") or f"HTTP {resp.status_code}"
        raise YouTubeOAuthError(f"刷新 YouTube OAuth Token 失败: {err_msg}")

    expires_in = int(data.get("expires_in") or 3600)
    updated = {
        **token_data,
        "access_token": data["access_token"],
        "refresh_token": data.get("refresh_token") or refresh_token,
        "token_type": data.get("token_type") or token_data.get("token_type") or "Bearer",
        "expires_at": int(time.time()) + expires_in,
        "updated_at": int(time.time()),
    }
    save_youtube_oauth(updated)
    return updated


def get_valid_access_token_sync() -> str | None:
    """Return a valid Bearer access_token (refreshing on demand), or None."""
    with _OAUTH_LOCK:
        token_data = load_youtube_oauth()
        if token_data is None:
            return None
        try:
            fresh = refresh_access_token_sync(token_data)
            return str(fresh["access_token"])
        except Exception as err:
            logger.warning(f"获取/刷新 YouTube OAuth access_token 失败: {err}")
            return None


def patch_ytdlp_tv_oauth() -> None:
    """Inject SmartTube-style Bearer auth into yt-dlp TV Innertube requests when configured."""
    global _PATCHED_YTDLP
    if _PATCHED_YTDLP:
        return

    from yt_dlp.extractor.youtube._base import YoutubeBaseInfoExtractor

    orig_generate_api_headers = YoutubeBaseInfoExtractor.generate_api_headers

    def _patched_generate_api_headers(
        self,
        *,
        ytcfg=None,
        delegated_session_id=None,
        user_session_id=None,
        session_index=None,
        visitor_data=None,
        api_hostname=None,
        default_client="web",
        **kwargs,
    ):
        headers = orig_generate_api_headers(
            self,
            ytcfg=ytcfg,
            delegated_session_id=delegated_session_id,
            user_session_id=user_session_id,
            session_index=session_index,
            visitor_data=visitor_data,
            api_hostname=api_hostname,
            default_client=default_client,
            **kwargs,
        )
        base_client = str(default_client).split(".", 1)[0]
        if base_client in _TV_CLIENT_NAMES and "Authorization" not in headers:
            access_token = get_valid_access_token_sync()
            if access_token:
                headers["Authorization"] = f"Bearer {access_token}"
                headers["X-Youtube-Bootstrap-Logged-In"] = "true"
        return headers

    YoutubeBaseInfoExtractor.generate_api_headers = _patched_generate_api_headers
    _PATCHED_YTDLP = True
