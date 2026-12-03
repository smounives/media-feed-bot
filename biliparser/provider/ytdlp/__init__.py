from .updater import (
    activate_persisted_ytdlp,
    check_ytdlp_updates,
    get_active_ytdlp_info,
    get_bundled_ytdlp_version,
    get_persisted_ytdlp_version,
    get_ytdlp_persist_dir,
    parse_version_key,
    reload_ytdlp_in_process,
    reset_ytdlp_persistent,
    update_ytdlp_persistent,
)

activate_persisted_ytdlp()

from .netease import (  # noqa: E402
    DEFAULT_NETEASE_REAL_IP,
    classify_netease_unavailable_reason,
    get_netease_real_ip,
    patch_ytdlp_netease_geo,
)
from .oauth import (  # noqa: E402
    YouTubeOAuthError,
    clear_youtube_oauth,
    get_youtube_oauth_path,
    has_youtube_oauth,
    load_youtube_oauth,
    patch_ytdlp_tv_oauth,
    poll_device_token,
    request_device_code,
    save_youtube_oauth,
)
from .provider import (  # noqa: E402
    YtDlpException,
    YtDlpProvider,
    format_error_with_cookies_hint,
    requires_cookies_hint,
)
from .twitter import (  # noqa: E402
    DEFAULT_FXTWITTER_API_BASE,
    fetch_fxtwitter_tweet_sync,
    get_fxtwitter_api_base,
    patch_ytdlp_twitter_fallback,
)
from .urls import (  # noqa: E402
    DEFAULT_CHROME_USER_AGENT,
    extract_generic_urls,
    get_ytdlp_user_agent,
    has_dedicated_extractor,
    is_supported_url,
    looks_like_media_url,
    normalize_url,
)

__all__ = [
    "DEFAULT_CHROME_USER_AGENT",
    "DEFAULT_FXTWITTER_API_BASE",
    "DEFAULT_NETEASE_REAL_IP",
    "YouTubeOAuthError",
    "YtDlpException",
    "YtDlpProvider",
    "activate_persisted_ytdlp",
    "check_ytdlp_updates",
    "classify_netease_unavailable_reason",
    "clear_youtube_oauth",
    "extract_generic_urls",
    "fetch_fxtwitter_tweet_sync",
    "format_error_with_cookies_hint",
    "get_active_ytdlp_info",
    "get_bundled_ytdlp_version",
    "get_fxtwitter_api_base",
    "get_netease_real_ip",
    "get_ytdlp_user_agent",
    "get_persisted_ytdlp_version",
    "get_youtube_oauth_path",
    "get_ytdlp_persist_dir",
    "has_dedicated_extractor",
    "has_youtube_oauth",
    "is_supported_url",
    "load_youtube_oauth",
    "looks_like_media_url",
    "normalize_url",
    "parse_version_key",
    "patch_ytdlp_netease_geo",
    "patch_ytdlp_tv_oauth",
    "patch_ytdlp_twitter_fallback",
    "poll_device_token",
    "reload_ytdlp_in_process",
    "request_device_code",
    "requires_cookies_hint",
    "reset_ytdlp_persistent",
    "save_youtube_oauth",
    "update_ytdlp_persistent",
]
