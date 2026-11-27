"""NetEase Cloud Music yt-dlp geo-bypass, album API fix & error classification."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from typing import Any

DEFAULT_NETEASE_REAL_IP = "118.88.88.88"
NETEASE_ALBUM_VALID_URL = r"https?://(?:y\.)?music\.163\.com/(?:[#m]/)?album\?.*?\bid=(?P<id>[0-9]+)"
_PATCHED_NETEASE = False


def get_netease_real_ip() -> str:
    """Return the Chinese IP address used in X-Real-IP for NetEase Music API requests."""
    return os.environ.get("NETEASE_REAL_IP", "").strip() or DEFAULT_NETEASE_REAL_IP


def classify_netease_unavailable_reason(info: dict[str, Any] | None, player_item: dict[str, Any] | None) -> str:
    """Return an accurate Chinese explanation when NetEase returns no playable audio URL."""
    song_info = info if isinstance(info, dict) else {}
    player = player_item if isinstance(player_item, dict) else {}

    title = str(song_info.get("name") or song_info.get("title") or "").strip()
    label = f"《{title}》" if title else "该歌曲"

    fee = player.get("fee") if player.get("fee") is not None else song_info.get("fee")
    no_copyright = song_info.get("noCopyrightRcmd")
    privilege = player.get("freeTrialPrivilege") if isinstance(player.get("freeTrialPrivilege"), dict) else {}
    code = player.get("code")
    status = song_info.get("status")
    res_consumable = privilege.get("resConsumable")

    if isinstance(no_copyright, dict) and no_copyright:
        type_desc = str(no_copyright.get("typeDesc") or "").strip()
        suffix = f"，{type_desc}" if type_desc else ""
        return f"网易云音乐{label}由于版权限制或已临时下架，无法播放和下载（暂无可用音源{suffix}）"

    if fee == 1:
        return f"网易云音乐{label}为黑胶 VIP 专享曲目，暂无法解析完整音源"
    if fee == 4:
        return f"网易云音乐{label}为付费数字专辑/单曲，需购买后播放，暂无法解析"

    if (isinstance(status, int) and status < 0) or (code == 404 and res_consumable is False):
        return f"网易云音乐{label}暂无版权或已下架，无法播放和下载"

    code_hint = f"，code={code}" if code is not None else ""
    return f"网易云音乐{label}未获取到可用音频流（可能受版权、会员或地区限制{code_hint}）"


def _extract_artists_str(items: Any) -> str:
    if not isinstance(items, list):
        return ""
    return "/".join(str(a["name"]).strip() for a in items if isinstance(a, dict) and a.get("name"))


def _build_album_entries(ie: Any, songs: Any) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    if not isinstance(songs, list):
        return entries
    for song in songs:
        if not isinstance(song, dict) or song.get("id") is None:
            continue
        sid = str(song["id"])
        artists = _extract_artists_str(song.get("ar") or song.get("artists"))
        raw_dt = song.get("dt") if song.get("dt") is not None else song.get("duration")
        duration = round(float(raw_dt) / 1000) if isinstance(raw_dt, (int, float)) and raw_dt > 0 else None
        entries.append(
            ie.url_result(
                f"https://music.163.com/#/song?id={sid}",
                "NetEaseMusic",
                sid,
                str(song.get("name") or sid),
                uploader=artists or None,
                duration=duration,
            )
        )
    return entries


def patch_ytdlp_netease_geo() -> None:
    """Inject X-Real-IP, fix NetEase album API extraction, and classify unavailable errors."""
    global _PATCHED_NETEASE
    if _PATCHED_NETEASE:
        return

    try:
        from yt_dlp.extractor.neteasemusic import NetEaseMusicAlbumIE, NetEaseMusicBaseIE
        from yt_dlp.utils import ExtractorError, GeoRestrictedError
    except ImportError:
        # Minimal test wheels or custom builds may omit optional extractors.
        return

    orig_download_json = NetEaseMusicBaseIE._download_json
    orig_extract_formats = NetEaseMusicBaseIE._extract_formats

    def _patched_download_json(self, *args, **kwargs):
        real_ip = get_netease_real_ip()
        raw_headers = args[8] if len(args) >= 9 else kwargs.get("headers")
        merged_headers = dict(raw_headers or {})
        merged_headers.setdefault("X-Real-IP", real_ip)
        if len(args) >= 9:
            args = (*args[:8], merged_headers, *args[9:])
        else:
            kwargs["headers"] = merged_headers
        result = orig_download_json(self, *args, **kwargs)
        url_arg = args[0] if args else kwargs.get("url_or_request", "")
        if "/song/enhance/player/url" in str(url_arg) and isinstance(result, dict):
            data = result.get("data")
            if isinstance(data, list) and data and isinstance(data[0], dict):
                self._netease_last_player_item = data[0]
        return result

    def _patched_extract_formats(self, info):
        self._netease_last_player_item = None
        try:
            return orig_extract_formats(self, info)
        except GeoRestrictedError as err:
            player_item = getattr(self, "_netease_last_player_item", None)
            reason = classify_netease_unavailable_reason(info, player_item)
            raise ExtractorError(reason, expected=True) from err

    def _patched_album_real_extract(self, url):
        album_id = self._match_id(url)
        data = self._query_api(f"v1/album/{album_id}", album_id, "Downloading album info")
        album = data.get("album") if isinstance(data.get("album"), dict) else {}
        entries = _build_album_entries(self, data.get("songs"))

        album_artists = (
            _extract_artists_str(album.get("artists")) or str((album.get("artist") or {}).get("name") or "").strip()
        )
        publish_time = album.get("publishTime")
        timestamp = int(publish_time // 1000) if isinstance(publish_time, (int, float)) and publish_time > 0 else None

        return self.playlist_result(
            entries,
            album_id,
            title=album.get("name") or album_id,
            description=album.get("description") or None,
            thumbnail=album.get("picUrl") or None,
            uploader=album_artists or None,
            timestamp=timestamp,
            webpage_url=f"https://music.163.com/#/album?id={album_id}",
        )

    NetEaseMusicBaseIE._download_json = _patched_download_json
    NetEaseMusicBaseIE._extract_formats = _patched_extract_formats
    NetEaseMusicAlbumIE._VALID_URL = NETEASE_ALBUM_VALID_URL
    if "_VALID_URL_RE" in NetEaseMusicAlbumIE.__dict__:
        delattr(NetEaseMusicAlbumIE, "_VALID_URL_RE")
    NetEaseMusicAlbumIE._real_extract = _patched_album_real_extract

    try:
        from yt_dlp.extractor import extractors as lazy_extractors

        lazy_album_cls = getattr(lazy_extractors, "NetEaseMusicAlbumIE", None)
    except ImportError:
        lazy_album_cls = None
    if lazy_album_cls is not None and lazy_album_cls is not NetEaseMusicAlbumIE:
        lazy_album_cls._VALID_URL = NETEASE_ALBUM_VALID_URL
        if "_VALID_URL_RE" in lazy_album_cls.__dict__:
            delattr(lazy_album_cls, "_VALID_URL_RE")

    _PATCHED_NETEASE = True
