"""测试 YtDlpProvider、通用 URL 提取与路由、Telegram 格式化/inline/上传队列集成。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram import Chat, InlineQueryResultArticle, InlineQueryResultVideo, Message, MessageEntity, Update, User

from biliparser.channel.telegram.bot import message_to_urls, message_to_urls_sync
from biliparser.channel.telegram.formatting import format_caption_for_telegram
from biliparser.channel.telegram.inline import build_media_inline_results
from biliparser.channel.telegram.uploader import TelegramUploadQueueManager, TelegramUploadTask
from biliparser.model import Author, MediaConstraints, MediaInfo, ParsedContent, PreparedMedia
from biliparser.provider import ProviderRegistry
from biliparser.provider.bilibili import BilibiliProvider
from biliparser.provider.ytdlp import YtDlpProvider
from biliparser.provider.ytdlp.provider import _build_parsed_content, _select_formats
from biliparser.provider.ytdlp.urls import (
    extract_generic_urls,
    has_dedicated_extractor,
    is_supported_url,
    looks_like_media_url,
    normalize_url,
    verify_public_host,
)


def _mc(local_mode: bool = False) -> MediaConstraints:
    return MediaConstraints(
        max_upload_size=2 * 1024 * 1024 * 1024 if local_mode else 50 * 1024 * 1024,
        max_download_size=2 * 1024 * 1024 * 1024,
        caption_max_length=1024,
        local_mode=local_mode,
    )


class TestYtDlpUrlsAndRouting:
    def test_extract_generic_urls_strips_trailing_punctuation(self):
        text = "看看这个 https://www.youtube.com/watch?v=dQw4w9WgXcQ，还有 (https://youtu.be/dQw4w9WgXcQ)!"
        assert extract_generic_urls(text) == [
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "https://youtu.be/dQw4w9WgXcQ",
        ]

    def test_extract_generic_urls_preserves_balanced_parens(self):
        text = "https://en.wikipedia.org/wiki/Foo_(bar)"
        assert extract_generic_urls(text) == [text]

    @pytest.mark.parametrize(
        "url",
        [
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "https://youtu.be/dQw4w9WgXcQ",
            "https://x.com/user/status/123456",
            "https://soundcloud.com/artist/track",
            "https://www.tiktok.com/@user/video/123",
        ],
    )
    def test_supported_external_urls(self, url):
        assert is_supported_url(url)

    @pytest.mark.parametrize(
        "url",
        [
            "https://www.bilibili.com/video/BV1bW411n7fY",
            "https://b23.tv/xZCcov",
            "BV1bW411n7fY",
            "http://127.0.0.1/secret",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.1/admin",
            "http://192.168.1.1/status",
            "http://localhost/test",
            "http://redis:6379",
            "http://telegram-bot-api:8081/bot",
            "https://user:pass@youtube.com/watch?v=1",
            "file:///etc/passwd",
            "not-a-url",
        ],
    )
    def test_rejected_urls(self, url):
        assert not is_supported_url(url)

    def test_registry_prefers_bilibili_over_ytdlp(self):
        registry = ProviderRegistry()
        bili = BilibiliProvider()
        ytdlp = YtDlpProvider()
        registry.register(bili)
        registry.register(ytdlp)

        assert registry.find_provider("https://www.bilibili.com/video/BV1bW411n7fY") is bili
        assert registry.find_provider("BV1bW411n7fY") is bili
        assert registry.find_provider("https://www.youtube.com/watch?v=dQw4w9WgXcQ") is ytdlp
        assert registry.find_provider("https://x.com/user/status/123") is ytdlp
        assert registry.find_provider("http://127.0.0.1/test") is None

    def test_has_dedicated_extractor(self):
        assert has_dedicated_extractor("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
        assert has_dedicated_extractor("https://soundcloud.com/artist/track")
        assert not has_dedicated_extractor("https://example.com/some-blog-post")

    def test_looks_like_media_url(self):
        assert looks_like_media_url("https://cdn.example.com/clip.mp4?token=abc")
        assert looks_like_media_url("https://cdn.example.com/song.mp3")
        assert not looks_like_media_url("https://example.com/article.html")

    def test_verify_public_host_blocks_private_dns(self, monkeypatch):
        monkeypatch.setattr(
            "biliparser.provider.ytdlp.urls._resolve_host_ips",
            lambda hostname: ["127.0.0.1"],
        )
        with pytest.raises(Exception, match="内网"):
            verify_public_host("https://evil.example/video.mp4")

    def test_normalize_url_adds_https(self):
        assert normalize_url("youtu.be/dQw4w9WgXcQ") == "https://youtu.be/dQw4w9WgXcQ"


class TestFormatSelectionAndBuildContent:
    def test_video_format_selection_respects_size_limit(self):
        info = {
            "id": "abc123",
            "title": "Test Video",
            "extractor_key": "Youtube",
            "webpage_url": "https://www.youtube.com/watch?v=abc123",
            "duration": 120,
            "formats": [
                {
                    "format_id": "137",
                    "ext": "mp4",
                    "vcodec": "avc1.640028",
                    "acodec": "none",
                    "width": 1920,
                    "height": 1080,
                    "tbr": 4000,
                    "filesize": 120 * 1024 * 1024,
                },
                {
                    "format_id": "136",
                    "ext": "mp4",
                    "vcodec": "avc1.4d401f",
                    "acodec": "none",
                    "width": 1280,
                    "height": 720,
                    "tbr": 1500,
                    "filesize": 25 * 1024 * 1024,
                },
                {
                    "format_id": "140",
                    "ext": "m4a",
                    "vcodec": "none",
                    "acodec": "mp4a.40.2",
                    "abr": 128,
                    "filesize": 2 * 1024 * 1024,
                },
                {
                    "format_id": "18",
                    "ext": "mp4",
                    "vcodec": "avc1.42001E",
                    "acodec": "mp4a.40.2",
                    "width": 640,
                    "height": 360,
                    "tbr": 500,
                    "filesize": 8 * 1024 * 1024,
                    "protocol": "https",
                    "url": "https://cdn.example.com/360p.mp4",
                },
            ],
        }
        media_type, fmt_spec, qtag, ext, w, h, fallback = _select_formats(
            info,
            size_limit=50 * 1024 * 1024,
            max_height=None,
            media_type_override=None,
            codec_pref="avc",
            preferred_audio_ext="m4a",
        )
        assert media_type == "video"
        assert fmt_spec.startswith("136+140/")
        assert qtag == "720p"
        assert ext == "mp4"
        assert (w, h) == (1280, 720)
        assert fallback == "https://cdn.example.com/360p.mp4"

    def test_audio_only_site_detected_as_audio(self):
        info = {
            "id": "track1",
            "title": "Cool Song",
            "uploader": "Artist",
            "uploader_url": "https://soundcloud.com/artist",
            "extractor_key": "Soundcloud",
            "webpage_url": "https://soundcloud.com/artist/cool-song",
            "duration": 200,
            "formats": [
                {
                    "format_id": "http_mp3_128",
                    "ext": "mp3",
                    "vcodec": "none",
                    "acodec": "mp3",
                    "abr": 128,
                    "protocol": "https",
                    "url": "https://cdn.example.com/track.mp3",
                }
            ],
        }
        pc = _build_parsed_content(info, info["webpage_url"], _mc(), None, "ytdlp:info:1")
        assert pc.provider == "ytdlp"
        assert pc.author.name == "Artist"
        assert pc.author.url == "https://soundcloud.com/artist"
        assert pc.media is not None
        assert pc.media.type == "audio"
        assert pc.media.fallback_url == "https://cdn.example.com/track.mp3"

    def test_youtube_prefers_highest_h264_even_when_video_codec_hev(self, monkeypatch):
        monkeypatch.setenv("VIDEO_CODEC", "hev")
        info = {
            "id": "yt123",
            "title": "YouTube Demo",
            "uploader": "Channel",
            "extractor_key": "Youtube",
            "webpage_url": "https://www.youtube.com/watch?v=yt123",
            "duration": 120,
            "width": 2560,
            "height": 1440,
            "formats": [
                {
                    "format_id": "400",
                    "ext": "mp4",
                    "vcodec": "av01.0.12M.08",
                    "acodec": "none",
                    "width": 2560,
                    "height": 1440,
                    "tbr": 4000,
                    "filesize": 120 * 1024 * 1024,
                    "protocol": "https",
                },
                {
                    "format_id": "299",
                    "ext": "mp4",
                    "vcodec": "avc1.64002A",
                    "acodec": "none",
                    "width": 1920,
                    "height": 1080,
                    "tbr": 3500,
                    "filesize": 90 * 1024 * 1024,
                    "protocol": "https",
                },
                {
                    "format_id": "136",
                    "ext": "mp4",
                    "vcodec": "avc1.4D401F",
                    "acodec": "none",
                    "width": 1280,
                    "height": 720,
                    "tbr": 1800,
                    "filesize": 45 * 1024 * 1024,
                    "protocol": "https",
                },
                {
                    "format_id": "140",
                    "ext": "m4a",
                    "vcodec": "none",
                    "acodec": "mp4a.40.2",
                    "abr": 128,
                    "filesize": 5 * 1024 * 1024,
                    "protocol": "https",
                },
            ],
        }
        mc = MediaConstraints(2 * 1024 * 1024 * 1024, 2 * 1024 * 1024 * 1024, 1024)
        pc = _build_parsed_content(info, info["webpage_url"], mc, None, "ytdlp:info:yt123")
        assert pc.media is not None
        assert pc.media.meta["format_spec"].startswith("299+140/")
        assert pc.media.meta["quality_tag"] == "1080p"
        assert pc.media.dimension["width"] == 1920
        assert pc.media.dimension["height"] == 1080

    @pytest.mark.asyncio
    async def test_prepare_media_disables_hevc_transcode_for_youtube(self, monkeypatch, tmp_path):
        monkeypatch.setenv("VIDEO_CODEC", "hev")
        monkeypatch.setattr("biliparser.provider.ytdlp.provider.verify_public_host", lambda url: None)
        monkeypatch.setattr("biliparser.provider.ytdlp.provider._LOCAL_MEDIA_DIR", tmp_path)

        calls = []

        def fake_download(url, out_dir, fmt, mtype, audio_ext, **kwargs):
            p = out_dir / "media.mp4"
            p.write_bytes(b"mp4bytes")
            return p, {"width": 1920, "height": 1080, "duration": 60}

        def fake_hevc(path, **kwargs):
            calls.append((path.name, kwargs.get("force_hevc")))
            return path

        monkeypatch.setattr("biliparser.provider.ytdlp.provider._download_media_sync", fake_download)
        monkeypatch.setattr("biliparser.provider.ytdlp.provider.ensure_apple_hevc", fake_hevc)

        provider = YtDlpProvider()
        mc = MediaConstraints(2 * 1024 * 1024 * 1024, 2 * 1024 * 1024 * 1024, 1024)

        yt_pc = ParsedContent(
            url="https://www.youtube.com/watch?v=yt123",
            author=Author(name="Creator"),
            media=MediaInfo(
                urls=["https://www.youtube.com/watch?v=yt123"],
                type="video",
                filenames=["ytdlp_youtube_yt123_1080p.mp4"],
                meta={"webpage_url": "https://www.youtube.com/watch?v=yt123", "extractor": "Youtube"},
            ),
            provider="ytdlp",
        )
        await provider.prepare_media(yt_pc, mc)

        other_pc = ParsedContent(
            url="https://www.dailymotion.com/video/x123",
            author=Author(name="Creator"),
            media=MediaInfo(
                urls=["https://www.dailymotion.com/video/x123"],
                type="video",
                filenames=["ytdlp_dailymotion_x123_1080p.mp4"],
                meta={"webpage_url": "https://www.dailymotion.com/video/x123", "extractor": "Dailymotion"},
            ),
            provider="ytdlp",
        )
        await provider.prepare_media(other_pc, mc)

        assert calls == [("media.mp4", False), ("media.mp4", None)]

    def test_live_stream_has_no_downloadable_media(self):
        info = {
            "id": "live1",
            "title": "Live Stream",
            "extractor_key": "TwitchStream",
            "webpage_url": "https://www.twitch.tv/streamer",
            "is_live": True,
            "formats": [],
        }
        pc = _build_parsed_content(info, info["webpage_url"], _mc(), None, "ytdlp:info:live")
        assert pc.media is None
        assert "直播" in pc.content


class TestTelegramFormattingAndInlineForYtDlp:
    def test_format_caption_with_author_url(self):
        pc = ParsedContent(
            url="https://www.youtube.com/watch?v=abc",
            title="Video_Title",
            author=Author(name="Creator", uid="", url="https://www.youtube.com/@creator"),
            content="Youtube · 1080p",
            extra_markdown="[Video\\_Title](https://www.youtube.com/watch?v=abc)",
            provider="ytdlp",
        )
        caption = format_caption_for_telegram(pc, _mc())
        assert "https://www.youtube.com/@creator" in caption
        assert "space.bilibili.com" not in caption

    @pytest.mark.asyncio
    async def test_inline_ytdlp_without_direct_mp4_falls_back_to_article(self, monkeypatch):
        monkeypatch.setattr("biliparser.channel.telegram.inline.get_cached_media_file_id", AsyncMock(return_value=None))
        pc = ParsedContent(
            url="https://www.youtube.com/watch?v=abc",
            title="HLS Only Video",
            author=Author(name="Creator"),
            content="Youtube · 1080p",
            media=MediaInfo(
                urls=["https://www.youtube.com/watch?v=abc"],
                type="video",
                filenames=["ytdlp_youtube_abc_1080p.mp4"],
                fallback_url="",
            ),
            provider="ytdlp",
        )
        primary, fallback = await build_media_inline_results(pc, "caption")
        assert len(primary) == 1
        assert isinstance(primary[0], InlineQueryResultArticle)
        assert primary == fallback

    @pytest.mark.asyncio
    async def test_inline_ytdlp_with_direct_mp4_uses_raw_url_no_bilibili_referer(self, monkeypatch):
        monkeypatch.setattr("biliparser.channel.telegram.inline.get_cached_media_file_id", AsyncMock(return_value=None))
        pc = ParsedContent(
            url="https://www.youtube.com/watch?v=abc",
            title="Direct MP4",
            author=Author(name="Creator"),
            content="Youtube · 360p",
            media=MediaInfo(
                urls=["https://www.youtube.com/watch?v=abc"],
                type="video",
                thumbnail="https://i.ytimg.com/vi/abc/hqdefault.jpg",
                filenames=["ytdlp_youtube_abc_360p.mp4"],
                fallback_url="https://cdn.example.com/360p.mp4",
            ),
            provider="ytdlp",
        )
        primary, _ = await build_media_inline_results(pc, "caption")
        assert isinstance(primary[0], InlineQueryResultVideo)
        assert primary[0].video_url == "https://cdn.example.com/360p.mp4"
        assert "referer.simonsmh.workers.dev" not in primary[0].video_url


class TestMessageUrlExtractionAndQueueRouting:
    def _make_msg(self, text: str, chat_type: str = "private", entities=None):
        chat = Chat(id=123, type=chat_type)
        user = User(id=456, is_bot=False, first_name="Tester")
        msg = MagicMock(spec=Message)
        msg.text = text
        msg.caption = None
        msg.entities = entities or []
        msg.caption_entities = []
        msg.chat = chat
        msg.from_user = user
        msg.forward_origin = None
        msg.message_id = 1
        return msg

    def test_sync_extracts_both_bilibili_and_youtube(self):
        msg = self._make_msg("看这两个 BV1zvQbBkEcG 和 https://youtu.be/dQw4w9WgXcQ")
        urls = message_to_urls_sync(msg, "bot", "Media Feed Bot")
        assert urls == ["BV1zvQbBkEcG", "https://youtu.be/dQw4w9WgXcQ"]

    def test_bilibili_url_not_duplicated(self):
        msg = self._make_msg("https://www.bilibili.com/video/BV1zvQbBkEcG")
        urls = message_to_urls_sync(msg, "bot", "Media Feed Bot")
        assert urls == ["https://www.bilibili.com/video/BV1zvQbBkEcG"]

    @pytest.mark.asyncio
    async def test_group_auto_skips_random_non_media_links(self):
        msg = self._make_msg("推荐看这个仓库 https://github.com/yt-dlp/yt-dlp", chat_type="group")
        update = MagicMock(spec=Update)
        update.message = msg
        update.channel_post = None
        ctx = SimpleNamespace(bot=SimpleNamespace(username="bot", first_name="Bot", id=999))
        _, urls = await message_to_urls(update, ctx, filter_group_auto=True)
        assert urls == []

    @pytest.mark.asyncio
    async def test_group_auto_keeps_youtube_and_direct_mp4(self):
        msg = self._make_msg(
            "看 https://youtu.be/dQw4w9WgXcQ 和 https://cdn.example.com/demo.mp4",
            chat_type="supergroup",
        )
        update = MagicMock(spec=Update)
        update.message = msg
        update.channel_post = None
        ctx = SimpleNamespace(bot=SimpleNamespace(username="bot", first_name="Bot", id=999))
        _, urls = await message_to_urls(update, ctx, filter_group_auto=True)
        assert urls == ["https://youtu.be/dQw4w9WgXcQ", "https://cdn.example.com/demo.mp4"]

    @pytest.mark.asyncio
    async def test_upload_queue_delegates_ytdlp_to_provider_prepare_media(self, monkeypatch, tmp_path):
        import biliparser.uploader.queue as queue_module

        class DummyCache:
            def lock(self, key, timeout):
                class _Lock:
                    async def __aenter__(self):
                        return self

                    async def __aexit__(self, *args):
                        return False

                return _Lock()

        monkeypatch.setattr(queue_module, "RedisCache", lambda: DummyCache())
        monkeypatch.setattr("biliparser.channel.telegram.uploader.cache_media", AsyncMock())

        video_file = tmp_path / "video.mp4"
        video_file.write_bytes(b"video")

        provider = YtDlpProvider()
        prepare_mock = AsyncMock(
            return_value=PreparedMedia(files=[video_file], thumbnail=None, cleanup_paths=[video_file])
        )
        monkeypatch.setattr(provider, "prepare_media", prepare_mock)

        registry = ProviderRegistry()
        registry.register(BilibiliProvider())
        registry.register(provider)

        message = MagicMock()
        message.reply_video = AsyncMock(return_value=MagicMock(effective_attachment=object()))
        message.chat = Chat(id=1, type="private")
        message.reply_to_message = None
        message.text = "https://youtu.be/abc"
        message.is_automatic_forward = False

        pc = ParsedContent(
            url="https://youtu.be/abc",
            author=Author(name="Creator"),
            media=MediaInfo(
                urls=["https://youtu.be/abc"],
                type="video",
                filenames=["ytdlp_youtube_abc_720p.mp4"],
                need_download=True,
            ),
            provider="ytdlp",
        )
        task = TelegramUploadTask(
            user_id=1,
            context=message,
            message=message,
            parsed_content=pc,
            media=[],
            mediathumb=None,
            urls=["https://youtu.be/abc"],
        )
        manager = TelegramUploadQueueManager(registry=registry, constraints=_mc())
        assert await manager._try_upload_once(task, 1, 1)
        prepare_mock.assert_awaited_once()
        message.reply_video.assert_awaited_once()
        assert not video_file.exists()

    @pytest.mark.asyncio
    async def test_ytdlp_parse_mocked_extract(self, monkeypatch, tmp_path):
        from biliparser.storage.cache import FakeRedis

        fake_cache = FakeRedis()
        fake_cache.cache_file = tmp_path / "cache.json"
        fake_cache.cache = {"__version": 2}
        monkeypatch.setattr("biliparser.provider.ytdlp.provider.RedisCache", lambda: fake_cache)
        monkeypatch.setattr("biliparser.provider.ytdlp.provider.verify_public_host", lambda url: None)
        monkeypatch.setattr(
            "biliparser.provider.ytdlp.provider._extract_info_sync",
            lambda url: {
                "id": "dQw4w9WgXcQ",
                "title": "Demo Video",
                "description": "Test description",
                "uploader": "Channel",
                "uploader_url": "https://www.youtube.com/@channel",
                "extractor_key": "Youtube",
                "webpage_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                "duration": 42,
                "width": 1280,
                "height": 720,
                "thumbnail": "https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg",
                "view_count": 12345,
                "like_count": 678,
                "upload_date": "20260101",
                "is_live": False,
                "formats": [
                    {
                        "format_id": "22",
                        "ext": "mp4",
                        "vcodec": "avc1",
                        "acodec": "mp4a",
                        "width": 1280,
                        "height": 720,
                        "filesize": 10 * 1024 * 1024,
                        "protocol": "https",
                        "url": "https://cdn.example.com/22.mp4",
                    }
                ],
            },
        )

        provider = YtDlpProvider()
        results = await provider.parse(["https://youtu.be/dQw4w9WgXcQ"], _mc())
        assert len(results) == 1
        pc = results[0]
        assert isinstance(pc, ParsedContent)
        assert pc.provider == "ytdlp"
        assert pc.title == "Demo Video"
        assert pc.author.url == "https://www.youtube.com/@channel"
        assert pc.media is not None
        assert pc.media.type == "video"
        assert pc.media.fallback_url == "https://cdn.example.com/22.mp4"
        assert "ytdlp:info" in pc.cache_keys

    def test_non_youtube_prefers_h264_over_av1_when_video_codec_hev(self, monkeypatch):
        monkeypatch.setenv("VIDEO_CODEC", "hev")
        info = {
            "id": "dm123",
            "title": "Dailymotion Demo",
            "uploader": "Creator",
            "extractor_key": "Dailymotion",
            "webpage_url": "https://www.dailymotion.com/video/x123",
            "duration": 30,
            "width": 1920,
            "height": 1080,
            "formats": [
                {
                    "format_id": "av1-1080",
                    "ext": "mp4",
                    "vcodec": "av01.0.08M.08",
                    "acodec": "none",
                    "width": 1920,
                    "height": 1080,
                    "tbr": 2600,
                    "filesize": 10 * 1024 * 1024,
                },
                {
                    "format_id": "avc-1080",
                    "ext": "mp4",
                    "vcodec": "avc1.64002A",
                    "acodec": "none",
                    "width": 1920,
                    "height": 1080,
                    "tbr": 2200,
                    "filesize": 9 * 1024 * 1024,
                },
                {
                    "format_id": "m4a-128",
                    "ext": "m4a",
                    "vcodec": "none",
                    "acodec": "mp4a.40.2",
                    "abr": 128,
                    "filesize": 1 * 1024 * 1024,
                },
            ],
        }
        mc = MediaConstraints(2 * 1024 * 1024 * 1024, 2 * 1024 * 1024 * 1024, 1024)
        pc = _build_parsed_content(info, info["webpage_url"], mc, None, "ytdlp:info:vm123")
        assert pc.media is not None
        assert pc.media.meta["format_spec"].startswith("avc-1080+m4a-128/")

    def test_tiktok_prefers_native_h265_over_h264_when_video_codec_hev(self, monkeypatch):
        monkeypatch.setenv("VIDEO_CODEC", "hev")
        info = {
            "id": "tt123",
            "title": "TikTok Demo",
            "uploader": "Creator",
            "extractor_key": "TikTok",
            "webpage_url": "https://www.tiktok.com/@u/video/123",
            "duration": 15,
            "width": 720,
            "height": 1280,
            "formats": [
                {
                    "format_id": "h264_1024",
                    "ext": "mp4",
                    "vcodec": "h264",
                    "acodec": "aac",
                    "width": 576,
                    "height": 1024,
                    "tbr": 1200,
                    "filesize": 3 * 1024 * 1024,
                },
                {
                    "format_id": "h265_1280",
                    "ext": "mp4",
                    "vcodec": "h265",
                    "acodec": "aac",
                    "width": 720,
                    "height": 1280,
                    "tbr": 1000,
                    "filesize": 2 * 1024 * 1024,
                },
            ],
        }
        mc = MediaConstraints(2 * 1024 * 1024 * 1024, 2 * 1024 * 1024 * 1024, 1024)
        pc = _build_parsed_content(info, info["webpage_url"], mc, None, "ytdlp:info:tt123")
        assert pc.media is not None
        assert pc.media.meta["format_spec"].startswith("h265_1280/")


class TestCookiesAndLockCleanup:
    @pytest.mark.parametrize(
        "url",
        [
            "https://vimeo.com/123456",
            "https://player.vimeo.com/video/123456",
            "https://www.reddit.com/r/aww/comments/90bu6w/test/",
            "https://redd.it/90bu6w",
            "https://v.redd.it/abcdef",
            "https://www.facebook.com/watch/?v=123",
            "https://fb.watch/abc123/",
            "https://fb.com/reel/123",
        ],
    )
    def test_blocked_login_sites_rejected(self, url):
        from biliparser.provider.ytdlp.urls import YtDlpUrlError, normalize_url

        assert is_supported_url(url) is False
        assert has_dedicated_extractor(url) is False
        with pytest.raises(YtDlpUrlError, match="暂不支持需要登录的站点"):
            normalize_url(url)

    @pytest.mark.asyncio
    async def test_blocked_login_sites_rejected_by_provider_parse(self):
        from biliparser.provider.ytdlp import YtDlpException

        provider = YtDlpProvider()
        results = await provider.parse(
            [
                "https://vimeo.com/123456",
                "https://www.reddit.com/r/aww/comments/90bu6w/test/",
                "https://fb.watch/abc123/",
            ],
            _mc(),
        )
        assert len(results) == 3
        for item in results:
            assert isinstance(item, YtDlpException)
            assert item.is_unsupported is True

    def test_telegram_add_handlers_does_not_register_upload_cookies(self):
        import biliparser.channel.telegram.bot as bot_mod

        assert not hasattr(bot_mod, "upload_cookies")
        registered = []
        fake_app = MagicMock()
        fake_app.add_handler = lambda handler: registered.append(handler)
        bot_mod.add_handlers(fake_app)
        assert all(getattr(h.callback, "__name__", "") != "upload_cookies" for h in registered)

    @pytest.mark.asyncio
    async def test_upload_queue_clears_stale_upload_locks(self, monkeypatch, tmp_path):
        import biliparser.uploader.queue as queue_module
        from biliparser.storage.cache import FakeRedis

        fake = FakeRedis()
        fake.cache_file = tmp_path / "cache.json"
        fake.cache = {
            "__version": 2,
            "upload_lock:https://example.com/1": {"value": "123"},
            "video:aid:1": {"value": "keep"},
        }
        monkeypatch.setattr(queue_module, "RedisCache", lambda: fake)
        manager = TelegramUploadQueueManager(registry=ProviderRegistry(), constraints=_mc())
        await manager._cleanup_stale_locks()
        assert "upload_lock:https://example.com/1" not in fake.cache
        assert "video:aid:1" in fake.cache


class TestInlineGroupAndChannelMatching:
    @pytest.mark.asyncio
    async def test_channel_post_with_cjk_punctuation_strips_trailing_punct(self):
        ch = Chat(id=-100123, type="channel")
        msg = MagicMock(spec=Message)
        msg.text = "看看这个 https://b23.tv/xZCcov，太好看了！"
        msg.caption = None
        msg.entities = []
        msg.caption_entities = []
        msg.chat = ch
        msg.from_user = None
        msg.forward_origin = None
        msg.reply_to_message = None

        update = MagicMock(spec=Update)
        update.message = None
        update.channel_post = msg
        ctx = SimpleNamespace(bot=SimpleNamespace(username="bot", first_name="Bot", id=999))

        resolved_msg, urls = await message_to_urls(update, ctx, filter_group_auto=True)
        assert resolved_msg is msg
        assert urls == ["https://b23.tv/xZCcov"]

    @pytest.mark.asyncio
    async def test_group_emoji_utf16_entity_and_schemeless_domains_extract_cleanly(self):
        ch = Chat(id=-100456, type="supergroup")
        user = User(id=42, is_bot=False, first_name="U")
        txt = "🔥 youtu.be/dQw4w9WgXcQ 和 x.com/SpaceX/status/123"
        # UTF-16 offset for first URL after "🔥 " is 3, length 20
        ent = MessageEntity(type=MessageEntity.URL, offset=3, length=20)
        msg = MagicMock(spec=Message)
        msg.text = txt
        msg.caption = None
        msg.entities = [ent]
        msg.caption_entities = []
        msg.chat = ch
        msg.from_user = user
        msg.forward_origin = None
        msg.reply_to_message = None

        update = MagicMock(spec=Update)
        update.message = msg
        update.channel_post = None
        ctx = SimpleNamespace(bot=SimpleNamespace(username="bot", first_name="Bot", id=999))

        _, urls = await message_to_urls(update, ctx, filter_group_auto=True)
        assert urls == ["youtu.be/dQw4w9WgXcQ", "x.com/SpaceX/status/123"]

    @pytest.mark.asyncio
    async def test_group_reply_command_extracts_from_reply_only_when_explicit(self):
        ch = Chat(id=-100456, type="supergroup")
        user = User(id=42, is_bot=False, first_name="U")
        replied = MagicMock(spec=Message)
        replied.text = "https://youtu.be/dQw4w9WgXcQ"
        replied.caption = None
        replied.entities = []
        replied.caption_entities = []

        cmd_msg = MagicMock(spec=Message)
        cmd_msg.text = "/parse@tg_media_feed_bot"
        cmd_msg.caption = None
        cmd_msg.entities = []
        cmd_msg.caption_entities = []
        cmd_msg.chat = ch
        cmd_msg.from_user = user
        cmd_msg.forward_origin = None
        cmd_msg.reply_to_message = replied

        update = MagicMock(spec=Update)
        update.message = cmd_msg
        update.channel_post = None
        ctx = SimpleNamespace(bot=SimpleNamespace(username="tg_media_feed_bot", first_name="Bot", id=999))

        _, explicit_urls = await message_to_urls(update, ctx, filter_group_auto=False, include_reply=True)
        _, passive_urls = await message_to_urls(update, ctx, filter_group_auto=True, include_reply=False)
        assert explicit_urls == ["https://youtu.be/dQw4w9WgXcQ"]
        assert passive_urls == []

    @pytest.mark.asyncio
    async def test_inline_extracts_bare_av_and_schemeless_youtube(self, monkeypatch):
        from biliparser.channel.telegram.bot import _extract_urls_from_text

        assert _extract_urls_from_text("av170001") == ["av170001"]
        assert _extract_urls_from_text("ep12345") == ["ep12345"]
        assert _extract_urls_from_text("youtu.be/dQw4w9WgXcQ") == ["youtu.be/dQw4w9WgXcQ"]


class TestNetEaseGeoBypassPatch:
    def test_netease_urls_match_dedicated_extractor(self):
        netease_urls = [
            "https://music.163.com/song?id=186016",
            "https://music.163.com/#/song?id=32102397",
            "https://y.music.163.com/m/song?id=95670",
            "https://music.163.com/#/mv?id=415350",
        ]
        assert extract_generic_urls("听听这首 https://music.163.com/#/song?id=32102397！") == [
            "https://music.163.com/#/song?id=32102397"
        ]
        for url in netease_urls:
            assert is_supported_url(url)
            assert has_dedicated_extractor(url)

    def test_patch_ytdlp_netease_geo_injects_x_real_ip_and_respects_override(self, monkeypatch):
        from yt_dlp.extractor.neteasemusic import NetEaseMusicBaseIE, NetEaseMusicIE

        import biliparser.provider.ytdlp.netease as netease_mod

        captured_headers = []

        def fake_download_json(self, url_or_request, video_id, *args, headers=None, **kwargs):
            captured_headers.append(dict(headers or {}))
            return {"code": 200, "data": []}

        monkeypatch.setattr(netease_mod, "_PATCHED_NETEASE", False)
        monkeypatch.setattr(NetEaseMusicBaseIE, "_download_json", fake_download_json)
        monkeypatch.setattr(NetEaseMusicBaseIE, "_extract_formats", NetEaseMusicBaseIE._extract_formats)
        monkeypatch.delenv("NETEASE_REAL_IP", raising=False)

        patch_ytdlp_netease_geo_fn = netease_mod.patch_ytdlp_netease_geo
        patch_ytdlp_netease_geo_fn()
        assert netease_mod._PATCHED_NETEASE is True

        import yt_dlp

        ie = NetEaseMusicIE(yt_dlp.YoutubeDL({"quiet": True}))

        # _call_player_api -> _download_eapi_json -> _download_json receives default X-Real-IP
        ie._call_player_api("32102397", "standard")
        # _query_api -> _download_json also receives X-Real-IP
        ie._query_api("mv/detail?id=415350&type=mp4", "415350", "Downloading mv info")

        assert captured_headers[0]["X-Real-IP"] == "118.88.88.88"
        assert captured_headers[1]["X-Real-IP"] == "118.88.88.88"

        # NETEASE_REAL_IP overrides default without re-patching
        monkeypatch.setenv("NETEASE_REAL_IP", "202.96.128.86")
        ie._call_player_api("32102397", "standard")
        assert captured_headers[2]["X-Real-IP"] == "202.96.128.86"

        # Explicit caller header is preserved
        ie._download_eapi_json(
            "/song/enhance/player/url/v1",
            "32102397",
            {"ids": "[32102397]"},
            headers={"X-Real-IP": "1.2.3.4"},
        )
        assert captured_headers[3]["X-Real-IP"] == "1.2.3.4"

    def test_classify_netease_unavailable_reasons(self):
        from biliparser.provider.ytdlp.netease import classify_netease_unavailable_reason

        copyright_msg = classify_netease_unavailable_reason(
            {"name": "辞九门回忆+莫问归期DJ", "fee": 0, "noCopyrightRcmd": {"type": 2, "typeDesc": "其它版本可播"}},
            {"code": 404, "fee": 0, "freeTrialPrivilege": {"resConsumable": False, "cannotListenReason": 1}},
        )
        assert "由于版权限制或已临时下架" in copyright_msg
        assert "其它版本可播" in copyright_msg

        removed_msg = classify_netease_unavailable_reason(
            {"name": "晴天", "fee": 0, "status": 0},
            {"code": 404, "fee": 0, "freeTrialPrivilege": {"resConsumable": False, "cannotListenReason": 1}},
        )
        assert "暂无版权或已下架" in removed_msg

        vip_msg = classify_netease_unavailable_reason({"name": "VIP歌", "fee": 1}, {"code": 404, "fee": 1})
        assert "黑胶 VIP" in vip_msg

        paid_msg = classify_netease_unavailable_reason({"name": "数字专辑", "fee": 4}, {"code": 404, "fee": 4})
        assert "付费数字专辑" in paid_msg

    def test_extract_formats_translates_georestricted_to_copyright_error(self, monkeypatch):
        import yt_dlp
        from yt_dlp.extractor.neteasemusic import NetEaseMusicBaseIE, NetEaseMusicIE
        from yt_dlp.utils import ExtractorError

        import biliparser.provider.ytdlp.netease as netease_mod

        def fake_download_json(self, url_or_request, video_id, *args, headers=None, **kwargs):
            return {
                "code": 200,
                "data": [
                    {
                        "id": 3319649143,
                        "url": None,
                        "code": 404,
                        "fee": 0,
                        "freeTrialPrivilege": {"resConsumable": False, "cannotListenReason": 1},
                    }
                ],
            }

        monkeypatch.setattr(netease_mod, "_PATCHED_NETEASE", False)
        monkeypatch.setattr(NetEaseMusicBaseIE, "_download_json", fake_download_json)
        monkeypatch.setattr(NetEaseMusicBaseIE, "_extract_formats", NetEaseMusicBaseIE._extract_formats)
        netease_mod.patch_ytdlp_netease_geo()

        ie = NetEaseMusicIE(yt_dlp.YoutubeDL({"quiet": True}))
        with pytest.raises(ExtractorError, match="由于版权限制或已临时下架"):
            ie._extract_formats(
                {
                    "id": "3319649143",
                    "name": "辞九门回忆+莫问归期DJ",
                    "fee": 0,
                    "noCopyrightRcmd": {"type": 2, "typeDesc": "其它版本可播"},
                }
            )

    def test_netease_album_url_matching_and_v1_api_extraction(self, monkeypatch):
        import yt_dlp
        from yt_dlp.extractor.neteasemusic import NetEaseMusicAlbumIE

        import biliparser.provider.ytdlp.netease as netease_mod

        assert has_dedicated_extractor("https://music.163.com/#/album?id=412155428")
        assert has_dedicated_extractor("https://y.music.163.com/m/album?id=412155428&app_version=8.8")

        def fake_query_api(self, endpoint, video_id, note):
            assert endpoint == "v1/album/220780"
            return {
                "code": 200,
                "album": {
                    "name": "B Day",
                    "description": "Album desc",
                    "picUrl": "https://img.example/album.jpg",
                    "publishTime": 1156953600000,
                    "artist": {"name": "Beyoncé"},
                },
                "songs": [
                    {"id": 2188991, "name": "Track One", "ar": [{"name": "Beyoncé"}], "dt": 236000},
                    {"id": 2188995, "name": "Track Two", "ar": [{"name": "Beyoncé"}], "dt": 240000},
                ],
            }

        monkeypatch.setattr(netease_mod, "_PATCHED_NETEASE", False)
        monkeypatch.setattr(NetEaseMusicAlbumIE, "_download_json", NetEaseMusicAlbumIE._download_json)
        monkeypatch.setattr(NetEaseMusicAlbumIE, "_extract_formats", NetEaseMusicAlbumIE._extract_formats)
        monkeypatch.setattr(NetEaseMusicAlbumIE, "_real_extract", NetEaseMusicAlbumIE._real_extract)
        netease_mod.patch_ytdlp_netease_geo()

        ie = NetEaseMusicAlbumIE(yt_dlp.YoutubeDL({"quiet": True}))
        monkeypatch.setattr(ie, "_query_api", fake_query_api.__get__(ie, NetEaseMusicAlbumIE))
        result = ie._real_extract("https://music.163.com/#/album?id=220780")
        assert result["_type"] == "playlist"
        assert result["title"] == "B Day"
        assert result["uploader"] == "Beyoncé"
        entries = list(result["entries"])
        assert len(entries) == 2
        assert entries[0]["url"] == "https://music.163.com/#/song?id=2188991"
        assert entries[0]["title"] == "Track One"
        assert entries[0]["duration"] == 236

    def test_build_parsed_content_preserves_playlist_entries(self):
        info = {
            "_type": "playlist",
            "id": "220780",
            "title": "B Day",
            "uploader": "Beyoncé",
            "extractor_key": "NetEaseMusicAlbum",
            "webpage_url": "https://music.163.com/#/album?id=220780",
            "entries": [
                {
                    "id": "1",
                    "title": "Song A",
                    "url": "https://music.163.com/#/song?id=1",
                    "uploader": "Beyoncé",
                    "duration": 200,
                },
                {
                    "id": "2",
                    "title": "Song B",
                    "url": "https://music.163.com/#/song?id=2",
                    "uploader": "Beyoncé",
                    "duration": 180,
                },
            ],
        }
        pc = _build_parsed_content(info, info["webpage_url"], _mc(), None, "ytdlp:info:album")
        assert pc.media is None
        assert len(pc.playlist_entries) == 2
        assert pc.playlist_entries[0].title == "Song A"
        assert pc.playlist_entries[1].url == "https://music.163.com/#/song?id=2"


class TestTelegramPlaylistAlbumMenu:
    @pytest.mark.asyncio
    async def test_parse_album_replies_with_menu_and_callbacks_work(self, monkeypatch):
        from telegram.constants import ParseMode

        import biliparser.channel.telegram.bot as bot_mod
        from biliparser.model import PlaylistEntry
        from biliparser.provider.ytdlp import YtDlpException

        entries = [
            PlaylistEntry(
                title=f"Track {i}", url=f"https://music.163.com/#/song?id={100 + i}", artist="Artist", duration=180
            )
            for i in range(1, 11)
        ]
        album_pc = ParsedContent(
            url="https://music.163.com/#/album?id=999",
            author=Author(name="Artist"),
            title="Test Album",
            content="NetEaseMusicAlbum · 专辑/合集 · 共 10 首",
            media=None,
            playlist_entries=entries,
            provider="ytdlp",
        )
        song_pc = ParsedContent(
            url="https://music.163.com/#/song?id=101",
            author=Author(name="Artist"),
            title="Track 1",
            media=MediaInfo(
                urls=["https://music.163.com/#/song?id=101"], type="audio", filenames=["t1.mp3"], need_download=True
            ),
            provider="ytdlp",
        )

        msg = MagicMock()
        msg.text = "https://music.163.com/#/album?id=999"
        msg.caption = None
        msg.entities = []
        msg.caption_entities = []
        msg.reply_to_message = None
        msg.chat = Chat(id=123, type="private")
        msg.from_user = User(id=456, is_bot=False, first_name="Tester")
        msg.reply_chat_action = AsyncMock()
        msg.reply_text = AsyncMock(return_value=MagicMock(edit_text=AsyncMock()))

        monkeypatch.setattr(
            bot_mod,
            "message_to_urls",
            AsyncMock(return_value=(msg, ["https://music.163.com/#/album?id=999"])),
        )
        monkeypatch.setattr(bot_mod, "check_message_request_limit", AsyncMock(return_value=True))

        async def fake_parse(urls, mc, extra=None):
            if "album" in urls[0]:
                return [album_pc]
            if urls[0].endswith("102"):
                return [YtDlpException("媒体解析失败", urls[0], "版权下架")]
            return [song_pc]

        registry = MagicMock()
        registry.parse = AsyncMock(side_effect=fake_parse)
        queue_mgr = MagicMock()
        queue_mgr.max_user_tasks = 5
        queue_mgr.active_tasks = {}
        queue_mgr.submit = AsyncMock()
        channel = MagicMock(media_constraints=_mc())
        ctx = SimpleNamespace(
            bot_data={
                "provider_registry": registry,
                "telegram_channel": channel,
                "upload_queue_manager": queue_mgr,
            }
        )
        update = MagicMock(message=msg, channel_post=None)

        await bot_mod.parse(update, ctx)
        msg.reply_text.assert_awaited_once()
        menu_text = msg.reply_text.call_args.args[0]
        menu_kwargs = msg.reply_text.call_args.kwargs
        assert menu_kwargs["parse_mode"] == ParseMode.HTML
        assert "Test Album" in menu_text
        markup = menu_kwargs["reply_markup"]
        all_btn = markup.inline_keyboard[0][0]
        assert "解析整张专辑 (10 首)" in all_btn.text
        menu_id = all_btn.callback_data.split(":")[1]

        # Test pagination to page 1
        page_query = MagicMock()
        page_query.data = f"pl:{menu_id}:page:1"
        page_query.message = msg
        page_query.from_user = User(id=456, is_bot=False, first_name="Tester")
        page_query.answer = AsyncMock()
        page_query.edit_message_text = AsyncMock()
        await bot_mod.playlist_callback(MagicMock(callback_query=page_query), ctx)
        page_query.edit_message_text.assert_awaited_once()
        assert "第 2/2 页" in page_query.edit_message_text.call_args.args[0]

        # Test clicking track 0
        item_query = MagicMock()
        item_query.data = f"pl:{menu_id}:item:0"
        item_query.message = msg
        item_query.from_user = User(id=456, is_bot=False, first_name="Tester")
        item_query.answer = AsyncMock()
        await bot_mod.playlist_callback(MagicMock(callback_query=item_query), ctx)
        queue_mgr.submit.assert_awaited()

        # Test clicking "all"
        queue_mgr.submit.reset_mock()
        progress_msg = MagicMock()
        progress_msg.edit_text = AsyncMock()
        msg.reply_text = AsyncMock(return_value=progress_msg)
        all_query = MagicMock()
        all_query.data = f"pl:{menu_id}:all"
        all_query.message = msg
        all_query.from_user = User(id=456, is_bot=False, first_name="Tester")
        all_query.answer = AsyncMock()
        await bot_mod.playlist_callback(MagicMock(callback_query=all_query), ctx)
        for pending in list(ctx.bot_data.get("playlist_tasks") or ()):
            await pending
        # 9 succeeded, 1 failed (song 102)
        assert queue_mgr.submit.await_count == 9
        final_summary = progress_msg.edit_text.call_args.args[0]
        assert "9/10 首已加入上传队列" in final_summary
        assert "以下 1 首无法解析" in final_summary


class TestTwitterFxEmbedFallback:
    def test_mirror_urls_normalize_to_x_and_match_dedicated_extractor(self):
        mirrors = [
            "https://fixupx.com/example_user/status/1900000000000000001",
            "https://fxtwitter.com/example_user/status/1900000000000000001?s=20",
            "https://www.vxtwitter.com/example_user/status/1900000000000000001/video/1",
            "https://twittpr.com/i/status/1900000000000000001",
        ]
        for url in mirrors:
            normalized = normalize_url(url)
            assert normalized.startswith("https://x.com/")
            assert has_dedicated_extractor(url)

    def test_build_video_info_from_fxtwitter_formats_and_selection(self):
        import yt_dlp
        from yt_dlp.extractor.twitter import TwitterIE

        from biliparser.provider.ytdlp.twitter import build_info_from_fxtwitter

        tweet = {
            "url": "https://x.com/example_user/status/1900000000000000001",
            "text": "Sample video tweet",
            "created_timestamp": 1796125944,
            "views": 12000,
            "likes": 900,
            "retweets": 100,
            "replies": 25,
            "author": {"name": "Example User", "screen_name": "example_user", "url": "https://x.com/example_user"},
            "media": {
                "videos": [
                    {
                        "type": "video",
                        "duration": 20.316,
                        "width": 3840,
                        "height": 2160,
                        "thumbnail_url": "https://pbs.twimg.com/ext_tw_video_thumb/1900000000000000001/pu/img/thumb.jpg",
                        "url": "https://video.twimg.com/ext_tw_video/1900000000000000001/pu/vid/avc1/1920x1080/hd.mp4",
                        "formats": [
                            {
                                "url": "https://video.twimg.com/ext_tw_video/1900000000000000001/pu/pl/master.m3u8",
                                "container": "m3u8",
                                "codec": "h264",
                            },
                            {
                                "url": "https://video.twimg.com/ext_tw_video/1900000000000000001/pu/vid/avc1/1920x1080/hd.mp4",
                                "container": "mp4",
                                "bitrate": 10368000,
                                "codec": "h264",
                            },
                            {
                                "url": "https://video.twimg.com/ext_tw_video/1900000000000000001/pu/vid/avc1/3840x2160/4k.mp4",
                                "container": "mp4",
                                "bitrate": 25128000,
                                "codec": "h264",
                            },
                        ],
                    }
                ]
            },
        }

        ie = TwitterIE(yt_dlp.YoutubeDL({"quiet": True}))
        info = build_info_from_fxtwitter(ie, tweet, "1900000000000000001", screen_name="example_user")
        assert info is not None
        assert info["id"] == "1900000000000000001"
        assert info["uploader"] == "Example User (@example_user)"
        assert info["width"] == 3840
        assert info["height"] == 2160
        assert info["duration"] == pytest.approx(20.316)

        mp4_formats = [f for f in info["formats"] if f["protocol"] == "https"]
        assert [(f["width"], f["height"], f["tbr"]) for f in mp4_formats] == [
            (1920, 1080, 10368.0),
            (3840, 2160, 25128.0),
        ]

        # Local mode (2GB cap) picks 4K format; bot API (50MB cap) prefers 1080p under cap (~26MB vs ~64MB)
        mtype_local, _, _, _, w_local, h_local, _ = _select_formats(
            info, _mc(local_mode=True).max_upload_size, None, None, "avc", "m4a"
        )
        assert (mtype_local, w_local, h_local) == ("video", 3840, 2160)

        mtype_bot, _, _, _, w_bot, h_bot, _ = _select_formats(
            info, _mc(local_mode=False).max_upload_size, None, None, "avc", "m4a"
        )
        assert (mtype_bot, w_bot, h_bot) == ("video", 1920, 1080)

    def test_patch_ytdlp_twitter_fallback_on_extractor_error(self, monkeypatch):
        import yt_dlp
        from yt_dlp.extractor.twitter import TwitterIE
        from yt_dlp.utils import ExtractorError

        import biliparser.provider.ytdlp.twitter as twitter_mod

        def failing_real_extract(self, url):
            raise ExtractorError("No video could be found in this tweet", expected=True)

        fake_tweet = {
            "url": "https://x.com/example_user/status/1900000000000000001",
            "text": "Sample clip",
            "author": {"name": "Example User", "screen_name": "example_user"},
            "media": {
                "videos": [
                    {
                        "type": "video",
                        "duration": 20.0,
                        "width": 1920,
                        "height": 1080,
                        "thumbnail_url": "https://pbs.twimg.com/thumb.jpg",
                        "formats": [
                            {
                                "url": "https://video.twimg.com/ext_tw_video/1900000000000000001/pu/vid/avc1/1920x1080/hd.mp4",
                                "container": "mp4",
                                "bitrate": 5000000,
                                "codec": "h264",
                            }
                        ],
                    }
                ]
            },
        }

        monkeypatch.setattr(twitter_mod, "_PATCHED_TWITTER", False)
        monkeypatch.setattr(TwitterIE, "_real_extract", failing_real_extract)
        fetched_args = []

        def fake_fetch(screen_name, twid, proxy=None):
            fetched_args.append((screen_name, twid, proxy))
            return fake_tweet

        monkeypatch.setattr(twitter_mod, "fetch_fxtwitter_tweet_sync", fake_fetch)
        twitter_mod.patch_ytdlp_twitter_fallback()
        assert twitter_mod._PATCHED_TWITTER is True

        ie = TwitterIE(yt_dlp.YoutubeDL({"quiet": True}))
        info = ie._real_extract("https://x.com/example_user/status/1900000000000000001")
        assert fetched_args == [("example_user", "1900000000000000001", None)]
        assert info["id"] == "1900000000000000001"
        assert info["formats"][0]["height"] == 1080

        # Multi-video tweet returns playlist_result and /video/2 selects clip 2
        multi_tweet = {
            **fake_tweet,
            "media": {
                "videos": [
                    *fake_tweet["media"]["videos"],
                    {
                        "type": "video",
                        "duration": 10.0,
                        "width": 1280,
                        "height": 720,
                        "formats": [
                            {
                                "url": "https://video.twimg.com/ext_tw_video/1900000000000000001/pu/vid/avc1/1280x720/clip2.mp4",
                                "container": "mp4",
                                "bitrate": 2000000,
                            }
                        ],
                    },
                ]
            },
        }
        monkeypatch.setattr(twitter_mod, "fetch_fxtwitter_tweet_sync", lambda *a, **kw: multi_tweet)
        pl_info = ie._real_extract("https://x.com/example_user/status/1900000000000000001")
        assert pl_info["_type"] == "playlist"
        assert len(pl_info["entries"]) == 2
        assert pl_info["entries"][1]["url"] == "https://x.com/example_user/status/1900000000000000001/video/2"

        clip2_info = ie._real_extract("https://x.com/example_user/status/1900000000000000001/video/2")
        assert clip2_info["id"] == "1900000000000000001_2"
        assert clip2_info["height"] == 720

        # Text-only tweet still raises original ExtractorError
        monkeypatch.setattr(
            twitter_mod, "fetch_fxtwitter_tweet_sync", lambda *a, **kw: {"url": "x", "text": "only text"}
        )
        with pytest.raises(ExtractorError, match="No video could be found"):
            ie._real_extract("https://x.com/example_user/status/1900000000000000001")


class TestYtDlpChromeFingerprint:
    def test_base_ydl_opts_sets_chrome_158_ua_and_impersonate(self, monkeypatch):
        import yt_dlp
        from yt_dlp.networking.impersonate import ImpersonateTarget

        from biliparser.provider.ytdlp import DEFAULT_CHROME_USER_AGENT
        from biliparser.provider.ytdlp.provider import _base_ydl_opts

        expected_ua = (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"
        )
        assert expected_ua == DEFAULT_CHROME_USER_AGENT

        monkeypatch.delenv("YTDLP_USER_AGENT", raising=False)
        opts = _base_ydl_opts()
        assert opts["http_headers"]["User-Agent"] == expected_ua
        assert isinstance(opts["impersonate"], ImpersonateTarget)
        assert opts["impersonate"].client == "chrome"

        ydl = yt_dlp.YoutubeDL(opts)
        assert ydl.params["http_headers"]["User-Agent"] == expected_ua
        assert ydl.params["impersonate"].client == "chrome"

        monkeypatch.setenv("YTDLP_USER_AGENT", "CustomChrome/159.0")
        assert _base_ydl_opts()["http_headers"]["User-Agent"] == "CustomChrome/159.0"


@pytest.mark.asyncio
async def test_telegram_start_has_no_source_code_button(monkeypatch):
    import biliparser.channel.telegram.bot as bot_mod

    monkeypatch.setattr(bot_mod, "get_description", AsyncMock(return_value="帮助说明"))
    msg = MagicMock()
    msg.reply_text = AsyncMock()
    update = MagicMock(effective_message=msg)
    ctx = MagicMock()

    await bot_mod.start(update, ctx)
    msg.reply_text.assert_awaited_once_with("帮助说明")
