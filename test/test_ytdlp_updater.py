"""Tests for persistent yt-dlp updater, startup activation, cookies hints, and /ytdlp admin menu."""

import hashlib
import io
import os
import sys
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from biliparser.provider.ytdlp.provider import (
    YtDlpException,
    YtDlpProvider,
    format_error_with_cookies_hint,
    requires_cookies_hint,
)
from biliparser.provider.ytdlp.updater import (
    _pick_wheel,
    _read_version_from_dir,
    _safe_extract_wheel,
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


def _make_wheel_bytes(files: dict[str, str]) -> tuple[bytes, str]:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    raw = buf.getvalue()
    return raw, hashlib.sha256(raw).hexdigest()


def _make_fake_ytdlp_wheel(version: str) -> tuple[bytes, str]:
    return _make_wheel_bytes(
        {
            "yt_dlp/__init__.py": (
                "from . import utils, version\n"
                "class YoutubeDL:\n"
                "    def __init__(self, params=None):\n"
                "        self.params = params or {}\n"
            ),
            "yt_dlp/version.py": f'__version__ = "{version}"\n',
            "yt_dlp/utils/__init__.py": (
                "class DownloadCancelled(Exception): pass\n"
                "class DownloadError(Exception): pass\n"
                "class ExtractorError(Exception): pass\n"
            ),
            "yt_dlp/extractor/__init__.py": (
                "class FakeIE:\n"
                "    IE_NAME = 'fake'\n"
                "    @classmethod\n"
                "    def suitable(cls, url):\n"
                "        return False\n"
                "def gen_extractor_classes():\n"
                "    return [FakeIE]\n"
            ),
            "yt_dlp/extractor/youtube/__init__.py": "",
            "yt_dlp/extractor/youtube/_base.py": (
                "class YoutubeBaseInfoExtractor:\n"
                "    def generate_api_headers(self, *args, **kwargs):\n"
                "        return {}\n"
            ),
            f"yt_dlp-{version}.dist-info/METADATA": f"Metadata-Version: 2.1\nName: yt-dlp\nVersion: {version}\n",
        }
    )


def _make_fake_ejs_wheel(version: str) -> tuple[bytes, str]:
    return _make_wheel_bytes(
        {
            "yt_dlp_ejs/__init__.py": f'__version__ = "{version}"\n',
            f"yt_dlp_ejs-{version}.dist-info/METADATA": f"Metadata-Version: 2.1\nName: yt-dlp-ejs\nVersion: {version}\n",
        }
    )


@pytest.fixture
def isolated_ytdlp_env(monkeypatch, tmp_path):
    persist_dir = tmp_path / "ytdlp_pkg"
    monkeypatch.setenv("YTDLP_PERSIST_DIR", str(persist_dir))
    orig_path = list(sys.path)
    orig_env_path = os.environ.get("PATH", "")
    try:
        yield persist_dir
    finally:
        monkeypatch.delenv("YTDLP_PERSIST_DIR", raising=False)
        sys.path[:] = orig_path
        os.environ["PATH"] = orig_env_path
        reload_ytdlp_in_process()


def test_parse_version_key_ordering():
    assert parse_version_key("2026.10.26") < parse_version_key("2026.11.23")
    assert parse_version_key("2026.11.23") < parse_version_key("2026.11.23.post1")
    assert parse_version_key("2026.11.23.post1") < parse_version_key("2026.11.24")
    assert parse_version_key(None) == ()


def test_get_ytdlp_persist_dir_resolution(monkeypatch, tmp_path):
    custom = tmp_path / "custom_pkg"
    monkeypatch.setenv("YTDLP_PERSIST_DIR", str(custom))
    assert get_ytdlp_persist_dir() == custom

    monkeypatch.delenv("YTDLP_PERSIST_DIR", raising=False)
    expected = Path("/app/data/ytdlp_pkg") if Path("/app/data").is_dir() else Path.cwd() / "data" / "ytdlp_pkg"
    assert get_ytdlp_persist_dir() == expected


def test_read_version_from_dir_without_importing(tmp_path):
    pkg = tmp_path / "yt_dlp"
    pkg.mkdir(parents=True)
    (pkg / "version.py").write_text("__version__ = '2026.11.23'\n", encoding="utf-8")
    assert _read_version_from_dir(tmp_path) == "2026.11.23"
    assert _read_version_from_dir(tmp_path / "missing") is None


def test_activate_persisted_ytdlp_only_when_newer(isolated_ytdlp_env):
    persist_dir = isolated_ytdlp_env
    bundled = get_bundled_ytdlp_version()
    assert bundled is not None

    # No overlay yet
    assert get_persisted_ytdlp_version() is None
    assert activate_persisted_ytdlp() is False

    # Older/equal overlay should not be activated
    (persist_dir / "yt_dlp").mkdir(parents=True)
    (persist_dir / "yt_dlp" / "version.py").write_text(f'__version__ = "{bundled}"\n', encoding="utf-8")
    assert activate_persisted_ytdlp() is False
    assert str(persist_dir) not in sys.path

    # Newer overlay should move to sys.path[0] and prepend bin/ to PATH
    (persist_dir / "bin").mkdir(parents=True)
    (persist_dir / "yt_dlp" / "version.py").write_text('__version__ = "2099.01.01"\n', encoding="utf-8")
    assert activate_persisted_ytdlp() is True
    assert Path(sys.path[0]).resolve() == persist_dir.resolve()
    assert os.environ["PATH"].split(os.pathsep)[0] == str(persist_dir / "bin")


def test_safe_extract_wheel_blocks_zipslip(tmp_path):
    bad_bytes, _ = _make_wheel_bytes({"../escape.py": "print('evil')"})
    with pytest.raises(ValueError, match="不安全"):
        _safe_extract_wheel(bad_bytes, tmp_path / "dest")

    abs_bytes, _ = _make_wheel_bytes({"/etc/passwd": "nope"})
    with pytest.raises(ValueError, match="不安全"):
        _safe_extract_wheel(abs_bytes, tmp_path / "dest2")

    good_bytes, _ = _make_wheel_bytes({"pkg/__init__.py": "x = 1\n"})
    dest = tmp_path / "good"
    dest.mkdir()
    _safe_extract_wheel(good_bytes, dest)
    assert (dest / "pkg" / "__init__.py").read_text(encoding="utf-8") == "x = 1\n"


def test_pick_wheel_prefers_py3_none_any():
    files = [
        {"packagetype": "sdist", "filename": "yt-dlp.tar.gz", "url": "https://x/sdist", "digests": {"sha256": "aaa"}},
        {
            "packagetype": "bdist_wheel",
            "filename": "yt_dlp-1-cp314-cp314-linux.whl",
            "url": "https://x/cp",
            "digests": {"sha256": "bbb"},
        },
        {
            "packagetype": "bdist_wheel",
            "filename": "yt_dlp-1-py3-none-any.whl",
            "url": "https://x/any",
            "digests": {"sha256": "ccc"},
        },
    ]
    assert _pick_wheel(files) == ("yt_dlp-1-py3-none-any.whl", "https://x/any", "ccc")


@pytest.mark.asyncio
async def test_check_update_and_reset_persistent_roundtrip(monkeypatch, isolated_ytdlp_env):
    import biliparser.provider.ytdlp.netease as netease_mod
    import biliparser.provider.ytdlp.oauth as oauth_mod
    import biliparser.provider.ytdlp.provider as prov_mod
    import biliparser.provider.ytdlp.twitter as twitter_mod
    import biliparser.provider.ytdlp.updater as updater_mod
    import biliparser.provider.ytdlp.urls as urls_mod

    persist_dir = isolated_ytdlp_env
    ytdlp_whl, ytdlp_sha = _make_fake_ytdlp_wheel("2099.12.31")
    ejs_whl, ejs_sha = _make_fake_ejs_wheel("9.9.9")

    class FakeResp:
        def __init__(self, json_data=None, content=b""):
            self._json = json_data
            self.content = content

        def raise_for_status(self):
            return None

        def json(self):
            return self._json

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url: str):
            if url.endswith("/yt-dlp/json"):
                return FakeResp(
                    json_data={
                        "info": {"version": "2099.12.31"},
                        "urls": [
                            {
                                "packagetype": "bdist_wheel",
                                "filename": "yt_dlp-2099.12.31-py3-none-any.whl",
                                "url": "https://files.example/yt_dlp.whl",
                                "digests": {"sha256": ytdlp_sha},
                            }
                        ],
                    }
                )
            if url.endswith("/yt-dlp-ejs/json"):
                return FakeResp(
                    json_data={
                        "info": {"version": "9.9.9"},
                        "urls": [
                            {
                                "packagetype": "bdist_wheel",
                                "filename": "yt_dlp_ejs-9.9.9-py3-none-any.whl",
                                "url": "https://files.example/yt_dlp_ejs.whl",
                                "digests": {"sha256": ejs_sha},
                            }
                        ],
                    }
                )
            if url == "https://files.example/yt_dlp.whl":
                return FakeResp(content=ytdlp_whl)
            if url == "https://files.example/yt_dlp_ejs.whl":
                return FakeResp(content=ejs_whl)
            raise AssertionError(f"Unexpected URL: {url}")

    class FakeRedis:
        def __init__(self):
            self.cache = {"ytdlp:info:abc": {"value": "1"}, "other:key": {"value": "2"}}
            self.deleted: list[str] = []

        async def delete(self, key: str):
            self.deleted.append(key)
            self.cache.pop(key, None)

    fake_redis = FakeRedis()
    monkeypatch.setattr(updater_mod.httpx, "AsyncClient", FakeClient)
    monkeypatch.setattr(updater_mod, "RedisCache", lambda: fake_redis)

    # Check updates
    check_res = await check_ytdlp_updates()
    assert check_res["has_ytdlp_update"] is True
    assert check_res["latest_version"] == "2099.12.31"
    assert check_res["has_ejs_update"] is True

    # Identity checks before hot-reload
    exc_cls_before = prov_mod.YtDlpException
    prov_cls_before = prov_mod.YtDlpProvider
    assert exc_cls_before is YtDlpException
    assert prov_cls_before is YtDlpProvider

    oauth_mod._PATCHED_YTDLP = True
    patch_calls = []
    monkeypatch.setattr(oauth_mod, "patch_ytdlp_tv_oauth", lambda: patch_calls.append(True))
    netease_mod._PATCHED_NETEASE = True
    netease_patch_calls = []
    monkeypatch.setattr(netease_mod, "patch_ytdlp_netease_geo", lambda: netease_patch_calls.append(True))
    # Populate urls lru_cache before asserting update-time re-patch calls
    urls_mod._dedicated_extractor_classes()
    assert urls_mod._dedicated_extractor_classes.cache_info().currsize == 1
    patch_calls.clear()
    netease_patch_calls.clear()
    twitter_mod._PATCHED_TWITTER = True
    twitter_patch_calls = []
    monkeypatch.setattr(twitter_mod, "patch_ytdlp_twitter_fallback", lambda: twitter_patch_calls.append(True))
    twitter_patch_calls.clear()

    # Perform persistent update
    upd_res = await update_ytdlp_persistent()
    assert upd_res["updated"] is True
    assert upd_res["new_version"] == "2099.12.31"
    assert (persist_dir / "bin" / "yt-dlp").is_file()
    assert os.access(persist_dir / "bin" / "yt-dlp", os.X_OK)
    assert fake_redis.deleted == ["ytdlp:info:abc"]

    # Identity preserved and hot-reloaded references updated
    assert prov_mod.YtDlpException is exc_cls_before
    assert prov_mod.YtDlpProvider is prov_cls_before
    assert prov_mod.yt_dlp.version.__version__ == "2099.12.31"
    assert patch_calls == [True]
    assert netease_patch_calls == [True]
    assert netease_mod._PATCHED_NETEASE is False
    assert twitter_patch_calls == [True]
    assert twitter_mod._PATCHED_TWITTER is False
    assert urls_mod._dedicated_extractor_classes.cache_info().currsize == 0

    active = get_active_ytdlp_info()
    assert active["active_version"] == "2099.12.31"
    assert active["persisted_version"] == "2099.12.31"
    assert active["is_persisted_active"] is True

    # Reset back to bundled
    fake_redis.cache["ytdlp:info:def"] = {"value": "3"}
    reset_res = await reset_ytdlp_persistent()
    assert reset_res["reset"] is True
    assert not persist_dir.exists()
    assert "ytdlp:info:def" in fake_redis.deleted
    assert get_active_ytdlp_info()["is_persisted_active"] is False


@pytest.mark.asyncio
async def test_update_ytdlp_sha256_mismatch_leaves_persist_dir_untouched(monkeypatch, isolated_ytdlp_env):
    import biliparser.provider.ytdlp.updater as updater_mod

    persist_dir = isolated_ytdlp_env
    ytdlp_whl, _ = _make_fake_ytdlp_wheel("2099.12.31")
    ejs_whl, ejs_sha = _make_fake_ejs_wheel("9.9.9")

    class FakeResp:
        def __init__(self, json_data=None, content=b""):
            self._json = json_data
            self.content = content

        def raise_for_status(self):
            return None

        def json(self):
            return self._json

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url: str):
            if url.endswith("/yt-dlp/json"):
                return FakeResp(
                    json_data={
                        "info": {"version": "2099.12.31"},
                        "urls": [
                            {
                                "packagetype": "bdist_wheel",
                                "filename": "yt_dlp-2099.12.31-py3-none-any.whl",
                                "url": "https://files.example/yt_dlp.whl",
                                "digests": {"sha256": "0" * 64},
                            }
                        ],
                    }
                )
            if url.endswith("/yt-dlp-ejs/json"):
                return FakeResp(
                    json_data={
                        "info": {"version": "9.9.9"},
                        "urls": [
                            {
                                "packagetype": "bdist_wheel",
                                "filename": "yt_dlp_ejs-9.9.9-py3-none-any.whl",
                                "url": "https://files.example/yt_dlp_ejs.whl",
                                "digests": {"sha256": ejs_sha},
                            }
                        ],
                    }
                )
            if url == "https://files.example/yt_dlp.whl":
                return FakeResp(content=ytdlp_whl)
            return FakeResp(content=ejs_whl)

    monkeypatch.setattr(updater_mod.httpx, "AsyncClient", FakeClient)
    with pytest.raises(ValueError, match="SHA256"):
        await update_ytdlp_persistent()
    assert not persist_dir.exists()


def test_requires_cookies_hint_and_formatting():
    assert requires_cookies_hint("ERROR: [Instagram] Sign in to confirm your age")
    assert requires_cookies_hint("Use --cookies-from-browser or --cookies for authentication")
    assert requires_cookies_hint("请先登录")
    assert not requires_cookies_hint("HTTP Error 404: Not Found")

    # Generic / Instagram auth-gated post
    generic_err = YtDlpException("无法提取媒体信息", "https://www.instagram.com/reel/abc/", "Login required")
    generic_msg = format_error_with_cookies_hint(generic_err)
    assert "暂不支持需登录或上传 Cookies 解析的内容" in generic_msg
    assert "cookies.txt" not in generic_msg
    assert "/ytlogin" not in generic_msg

    # YouTube
    yt_err = YtDlpException(
        "无法提取媒体信息", "https://www.youtube.com/watch?v=123", "Sign in to confirm you're not a bot"
    )
    yt_msg = format_error_with_cookies_hint(yt_err)
    assert "/ytlogin" in yt_msg
    assert "cookies.txt" not in yt_msg
    assert "上传" not in yt_msg

    # Bilibili
    class ParserException(Exception):
        pass

    bili_msg = format_error_with_cookies_hint(ParserException("请先登录后查看大会员内容"))
    assert "/login" in bili_msg
    assert "cookies.txt" not in bili_msg
    assert "上传" not in bili_msg

    # Non-auth error -> unchanged
    plain = "网络超时"
    assert format_error_with_cookies_hint(plain) == plain


@pytest.mark.asyncio
async def test_telegram_ytdlp_menu_and_callbacks(monkeypatch):
    from telegram.constants import ChatType

    import biliparser.channel.telegram.bot as bot_mod

    monkeypatch.setenv("ADMIN_USER_ID", "42")

    sample_info = {
        "active_version": "2026.11.23",
        "ejs_version": "0.8.0",
        "bundled_version": "2026.11.23",
        "persisted_version": None,
        "is_persisted_active": False,
        "persist_dir": "/app/data/ytdlp_pkg",
        "deno_version": "deno 2.0.0",
    }
    monkeypatch.setattr(bot_mod, "get_active_ytdlp_info", lambda: sample_info)
    monkeypatch.setattr(
        bot_mod,
        "check_ytdlp_updates",
        AsyncMock(
            return_value={
                "active_version": "2026.11.23",
                "latest_version": "2026.12.01",
                "has_ytdlp_update": True,
                "ejs_version": "0.8.0",
                "latest_ejs_version": "0.8.0",
                "has_ejs_update": False,
            }
        ),
    )

    # Admin private /ytdlp opens menu
    msg = MagicMock()
    msg.chat.type = ChatType.PRIVATE
    msg.reply_text = AsyncMock()
    update = MagicMock()
    update.effective_message = msg
    update.effective_user = MagicMock(id=42)
    ctx = MagicMock(args=[])

    await bot_mod.ytdlp_menu(update, ctx)
    msg.reply_text.assert_awaited_once()
    sent_text = msg.reply_text.call_args.args[0]
    assert "2026.11.23" in sent_text
    assert "容器内置镜像" in sent_text

    # Non-admin callback rejected
    non_admin_query = MagicMock()
    non_admin_query.message = MagicMock(chat=MagicMock(type=ChatType.PRIVATE))
    non_admin_query.answer = AsyncMock()
    non_admin_update = MagicMock(callback_query=non_admin_query, effective_user=MagicMock(id=999))
    await bot_mod.ytdlp_callback(non_admin_update, ctx)
    non_admin_query.answer.assert_awaited_once_with("仅管理员可操作", show_alert=True)

    # Admin ytdlp:check callback edits message with PyPI result
    admin_query = MagicMock()
    admin_query.data = "ytdlp:check"
    admin_query.message = MagicMock(chat=MagicMock(type=ChatType.PRIVATE))
    admin_query.answer = AsyncMock()
    admin_query.edit_message_text = AsyncMock()
    admin_cb_update = MagicMock(callback_query=admin_query, effective_user=MagicMock(id=42))
    await bot_mod.ytdlp_callback(admin_cb_update, ctx)
    admin_query.edit_message_text.assert_awaited_once()
    edited_text = admin_query.edit_message_text.call_args.args[0]
    assert "2026.12.01" in edited_text
    assert "有新版本可用" in edited_text


@pytest.mark.asyncio
async def test_telegram_group_login_hint_for_instagram(monkeypatch):
    from telegram.constants import ChatType

    import biliparser.channel.telegram.bot as bot_mod

    group_msg = MagicMock()
    group_msg.text = "https://www.instagram.com/reel/abc/"
    group_msg.caption = None
    group_msg.entities = []
    group_msg.caption_entities = []
    group_msg.reply_to_message = None
    group_msg.chat = MagicMock(id=-100, type=ChatType.SUPERGROUP)
    group_msg.from_user = MagicMock(id=99)
    group_msg.reply_chat_action = AsyncMock()
    group_msg.reply_text = AsyncMock()

    monkeypatch.setattr(
        bot_mod,
        "message_to_urls",
        AsyncMock(return_value=(group_msg, ["https://www.instagram.com/reel/abc/"])),
    )
    monkeypatch.setattr(bot_mod, "check_message_request_limit", AsyncMock(return_value=True))

    registry = MagicMock()
    registry.parse = AsyncMock(
        return_value=[
            YtDlpException(
                "无法提取媒体信息",
                "https://www.instagram.com/reel/abc/",
                "ERROR: [Instagram] Please log in to view this content",
            )
        ]
    )
    channel = MagicMock(media_constraints=MagicMock())
    ctx = MagicMock(bot_data={"provider_registry": registry, "telegram_channel": channel})
    grp_update = MagicMock(message=group_msg, channel_post=None)

    await bot_mod.parse(grp_update, ctx)
    group_msg.reply_text.assert_awaited_once()
    reply = group_msg.reply_text.call_args.args[0]
    assert "暂不支持需登录或上传 Cookies 解析的内容" in reply
    assert "cookies.txt" not in reply
