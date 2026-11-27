"""测试仿 SmartTube 的 YouTube TV OAuth2 设备码登录与 yt-dlp 集成。"""

import stat
import time
from unittest.mock import MagicMock

import httpx
import pytest

from biliparser.provider.ytdlp.oauth import (
    OAuthSlowDownError,
    YouTubeOAuthError,
    clear_youtube_oauth,
    extract_base_js_url,
    extract_client_credentials_from_js,
    get_youtube_oauth_path,
    has_youtube_oauth,
    load_youtube_oauth,
    patch_ytdlp_tv_oauth,
    poll_device_token,
    refresh_access_token_sync,
    save_youtube_oauth,
)
from biliparser.provider.ytdlp.provider import _base_ydl_opts


def test_extract_base_js_url_and_credentials():
    html1 = '<script id="base-js" src="/s/_/kabuki/_/js/k=kabuki.base/m=base"></script>'
    assert extract_base_js_url(html1) == "https://www.youtube.com/s/_/kabuki/_/js/k=kabuki.base/m=base"

    html2 = "var s = {}; s.src = '//www.youtube.com/s/_/kabuki/m=base';"
    assert extract_base_js_url(html2) == "https://www.youtube.com/s/_/kabuki/m=base"

    js_sample = 'var a={clientId:"861556708454-abc123.apps.googleusercontent.com",secret:"s3cr3tVal"};'
    cid, csec = extract_client_credentials_from_js(js_sample)
    assert cid == "861556708454-abc123.apps.googleusercontent.com"
    assert csec == "s3cr3tVal"


def test_save_load_clear_youtube_oauth(monkeypatch, tmp_path):
    oauth_file = tmp_path / "youtube_oauth.json"
    monkeypatch.setenv("YTDLP_OAUTH_FILE", str(oauth_file))

    assert get_youtube_oauth_path() == oauth_file
    assert not has_youtube_oauth()

    save_youtube_oauth(
        {
            "access_token": "tok_a",
            "refresh_token": "ref_a",
            "expires_at": int(time.time()) + 3600,
        }
    )
    assert has_youtube_oauth()
    assert load_youtube_oauth()["refresh_token"] == "ref_a"  # noqa: S105
    mode = stat.S_IMODE(oauth_file.stat().st_mode)
    assert mode == 0o600

    assert clear_youtube_oauth() is True
    assert not has_youtube_oauth()
    assert clear_youtube_oauth() is False


@pytest.mark.asyncio
async def test_poll_device_token_states(monkeypatch):
    def _mock_post(payload):
        class FakeClient:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, *args, **kwargs):
                return httpx.Response(200, json=payload)

        monkeypatch.setattr("biliparser.provider.ytdlp.oauth.httpx.AsyncClient", FakeClient)

    session = {
        "device_code": "dev1",
        "client_id": "cid",
        "client_secret": "csec",
        "device_id": "did",
    }

    _mock_post({"error": "authorization_pending"})
    assert await poll_device_token(session) is None

    _mock_post({"error": "slow_down"})
    with pytest.raises(OAuthSlowDownError):
        await poll_device_token(session)

    _mock_post({"error": "access_denied", "error_description": "User denied"})
    with pytest.raises(YouTubeOAuthError):
        await poll_device_token(session)

    _mock_post({"access_token": "acc123", "refresh_token": "ref123", "expires_in": 3600, "token_type": "Bearer"})
    res = await poll_device_token(session)
    assert res is not None
    assert res["access_token"] == "acc123"  # noqa: S105
    assert res["refresh_token"] == "ref123"  # noqa: S105
    assert res["device_id"] == "did"


def test_refresh_access_token_sync(monkeypatch, tmp_path):
    oauth_file = tmp_path / "youtube_oauth.json"
    monkeypatch.setenv("YTDLP_OAUTH_FILE", str(oauth_file))

    valid_data = {
        "access_token": "still_fresh",
        "refresh_token": "ref1",
        "client_id": "cid",
        "client_secret": "csec",
        "expires_at": int(time.time()) + 600,
    }
    assert refresh_access_token_sync(valid_data)["access_token"] == "still_fresh"  # noqa: S105

    expired_data = {**valid_data, "access_token": "old", "expires_at": int(time.time()) - 10}

    class FakeSyncClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, *args, **kwargs):
            return httpx.Response(200, json={"access_token": "new_fresh", "expires_in": 3600})

    monkeypatch.setattr("biliparser.provider.ytdlp.oauth.httpx.Client", FakeSyncClient)
    refreshed = refresh_access_token_sync(expired_data)
    assert refreshed["access_token"] == "new_fresh"  # noqa: S105
    assert refreshed["refresh_token"] == "ref1"  # noqa: S105
    assert load_youtube_oauth()["access_token"] == "new_fresh"  # noqa: S105


def test_patch_ytdlp_tv_oauth_injects_bearer_only_on_tv_clients(monkeypatch, tmp_path):
    from yt_dlp.extractor.youtube._base import YoutubeBaseInfoExtractor

    oauth_file = tmp_path / "youtube_oauth.json"
    monkeypatch.setenv("YTDLP_OAUTH_FILE", str(oauth_file))
    save_youtube_oauth(
        {
            "access_token": "tv_bearer_token",
            "refresh_token": "ref_token",
            "client_id": "cid",
            "client_secret": "csec",
            "expires_at": int(time.time()) + 3600,
        }
    )

    opts = _base_ydl_opts()
    assert opts["extractor_args"]["youtube"]["player_client"] == ["tv_samsung", "tv", "android_vr", "mweb", "web"]

    patch_ytdlp_tv_oauth()
    ie = MagicMock(spec=YoutubeBaseInfoExtractor)
    ie._select_api_hostname = lambda hostname, client: "www.youtube.com"
    ie._ytcfg_get_safe = lambda ytcfg, getter, default_client="web": (
        "7" if "CLIENT_NAME" in str(getter) else "7.20260707.07.00"
    )
    ie._extract_client_version = lambda ytcfg, client: "7.20260707.07.00"
    ie._extract_visitor_data = lambda ytcfg: None
    ie._generate_cookie_auth_headers = lambda **kwargs: {}

    tv_headers = YoutubeBaseInfoExtractor.generate_api_headers(ie, default_client="tv")
    assert tv_headers["Authorization"] == "Bearer tv_bearer_token"
    assert tv_headers["X-Youtube-Bootstrap-Logged-In"] == "true"

    web_headers = YoutubeBaseInfoExtractor.generate_api_headers(ie, default_client="web")
    assert "Authorization" not in web_headers
