"""测试 biliparser/uploader/download.py — cleanup_medias"""

import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from biliparser.model import Author, MediaConstraints, MediaInfo, ParsedContent
from biliparser.provider import ProviderRegistry
from biliparser.uploader.download import cleanup_medias


def test_cleanup_medias_paths():
    """Path 类型的文件应被删除"""
    with tempfile.NamedTemporaryFile(delete=False, suffix=".jpg") as f:
        p = Path(f.name)
        f.write(b"test")
    assert p.exists()
    cleanup_medias([p])
    assert not p.exists()


def test_cleanup_medias_strings():
    """字符串类型（file_id）不应被删除"""
    cleanup_medias(["file_id_123", "another_id"])  # 不应抛异常


def test_cleanup_medias_mixed():
    """混合类型应只删除 Path"""
    with tempfile.NamedTemporaryFile(delete=False, suffix=".mp4") as f:
        p = Path(f.name)
        f.write(b"test")
    cleanup_medias(["file_id", p, "another_id"])
    assert not p.exists()


def test_cleanup_medias_missing_file():
    """不存在的文件不应抛异常"""
    cleanup_medias([Path("/tmp/nonexistent_file_12345.jpg")])


def test_cleanup_medias_empty():
    cleanup_medias([])


def test_telegram_channel_constraints():
    """TelegramChannel.media_constraints 应返回正确的默认值"""
    from biliparser.channel.telegram import TelegramChannel

    ch = TelegramChannel()
    mc = ch.media_constraints
    assert mc.max_upload_size == 50 * 1024 * 1024  # 50MB (non-local mode)
    assert mc.max_download_size == 2 * 1024 * 1024 * 1024
    assert mc.caption_max_length == 1024


def _media_constraints() -> MediaConstraints:
    return MediaConstraints(
        max_upload_size=50 * 1024 * 1024,
        max_download_size=2 * 1024 * 1024 * 1024,
        caption_max_length=1024,
    )


def test_telegram_upload_task_uses_context_message():
    from telegram import Message

    from biliparser.channel.telegram.uploader import TelegramUploadTask

    message = MagicMock(spec=Message)
    task = TelegramUploadTask(
        user_id=1,
        context=message,
        parsed_content=ParsedContent(url="https://example.com", author=Author()),
        media=[],
        mediathumb=None,
        urls=["https://example.com"],
    )

    assert task.message is message


@pytest.mark.asyncio
async def test_telegram_upload_success_deletes_share_message(monkeypatch):
    from biliparser.channel.telegram.uploader import TelegramUploadQueueManager, TelegramUploadTask

    manager = TelegramUploadQueueManager(
        registry=ProviderRegistry(),
        constraints=_media_constraints(),
    )
    message = MagicMock()
    task = TelegramUploadTask(
        user_id=1,
        context=message,
        parsed_content=ParsedContent(url="https://example.com", author=Author()),
        media=[],
        mediathumb=None,
        urls=["https://example.com"],
    )
    upload_media = AsyncMock(return_value=object())
    delete_share_message = AsyncMock()
    monkeypatch.setattr(manager, "_upload_media", upload_media)
    monkeypatch.setattr(manager, "_try_delete_share_message", delete_share_message)

    await manager._do_upload(task)

    upload_media.assert_called_once_with(task)
    delete_share_message.assert_called_once_with(task)


@pytest.mark.asyncio
async def test_fetch_upload_prepares_media_once_under_single_content_lock(monkeypatch):
    import biliparser.uploader.queue as queue_module
    from biliparser.channel.telegram.uploader import TelegramUploadQueueManager, TelegramUploadTask

    class CountingLock:
        def __init__(self):
            self.enter_count = 0

        async def __aenter__(self):
            self.enter_count += 1
            return self

        async def __aexit__(self, *args):
            return False

    class FakeCache:
        def __init__(self, lock):
            self.lock_instance = lock

        def lock(self, key, timeout):
            return self.lock_instance

    lock = CountingLock()
    monkeypatch.setattr(queue_module, "RedisCache", lambda: FakeCache(lock))

    prepare_media = AsyncMock(return_value=(["prepared-video"], None))
    monkeypatch.setattr(queue_module, "get_media_for_content", prepare_media)

    message = MagicMock()
    message.reply_document = AsyncMock(return_value=MagicMock(effective_attachment=object()))
    monkeypatch.setattr(
        "biliparser.channel.telegram.uploader.cache_media",
        AsyncMock(),
    )

    url = "https://example.com/video"
    task = TelegramUploadTask(
        user_id=1,
        context=message,
        message=message,
        parsed_content=ParsedContent(
            url=url,
            author=Author(),
            media=MediaInfo(urls=["source"], type="video", filenames=["video.mp4"]),
        ),
        media=[],
        mediathumb=None,
        urls=[url],
        task_type="fetch",
        fetch_mode="file",
    )
    manager = TelegramUploadQueueManager(
        registry=ProviderRegistry(),
        constraints=_media_constraints(),
    )

    assert await manager._try_upload_once(task, 1, 1)
    assert lock.enter_count == 1
    prepare_media.assert_awaited_once()
    message.reply_document.assert_awaited_once()


class Video:
    def __init__(self, file_id):
        self.file_id = file_id


class Document:
    def __init__(self, file_id):
        self.file_id = file_id


class PhotoSize:
    def __init__(self, file_id):
        self.file_id = file_id


def test_cache_key_document_is_namespaced():
    from biliparser.channel.telegram.uploader import cache_key_for_attachment

    assert cache_key_for_attachment("video.mp4", Document("doc-id")) == "document:video.mp4"


def test_cache_key_video_is_native():
    from biliparser.channel.telegram.uploader import cache_key_for_attachment

    assert cache_key_for_attachment("video.mp4", Video("vid-id")) == "video.mp4"


@pytest.mark.asyncio
async def test_cache_media_document_uses_namespaced_key(monkeypatch):
    from biliparser.channel.telegram.uploader import cache_media

    update_or_create = AsyncMock()
    monkeypatch.setattr(
        "biliparser.channel.telegram.uploader.TelegramFileCache.update_or_create",
        update_or_create,
    )

    await cache_media("video.mp4", Document("doc-id"))

    update_or_create.assert_awaited_once_with(
        mediafilename="document:video.mp4",
        defaults={"file_id": "doc-id"},
    )


@pytest.mark.asyncio
async def test_cache_media_video_uses_native_key(monkeypatch):
    from biliparser.channel.telegram.uploader import cache_media

    update_or_create = AsyncMock()
    monkeypatch.setattr(
        "biliparser.channel.telegram.uploader.TelegramFileCache.update_or_create",
        update_or_create,
    )

    await cache_media("video.mp4", Video("vid-id"))

    update_or_create.assert_awaited_once_with(
        mediafilename="video.mp4",
        defaults={"file_id": "vid-id"},
    )


@pytest.mark.asyncio
async def test_cache_media_photosize_tuple_uses_largest(monkeypatch):
    from biliparser.channel.telegram.uploader import cache_media

    update_or_create = AsyncMock()
    monkeypatch.setattr(
        "biliparser.channel.telegram.uploader.TelegramFileCache.update_or_create",
        update_or_create,
    )

    await cache_media("img.jpg", (PhotoSize("small"), PhotoSize("large")))

    update_or_create.assert_awaited_once_with(
        mediafilename="img.jpg",
        defaults={"file_id": "large"},
    )


@pytest.mark.asyncio
async def test_invalidate_cached_media_deletes_keys_and_file_ids(monkeypatch):
    from biliparser.channel.telegram.uploader import invalidate_cached_media

    delete_mock = AsyncMock()
    filter_calls: list[dict] = []

    def fake_filter(**kwargs):
        filter_calls.append(kwargs)
        return MagicMock(delete=delete_mock)

    monkeypatch.setattr(
        "biliparser.channel.telegram.uploader.TelegramFileCache.filter",
        fake_filter,
    )

    await invalidate_cached_media(
        filenames=["video.mp4"],
        media=["stale-file-id", "https://example.com/video.mp4", Path("/tmp/local.mp4"), ""],
    )

    assert len(filter_calls) == 2
    assert set(filter_calls[0]["mediafilename__in"]) == {
        "video.mp4",
        "document:video.mp4",
        "video_merged.mp4",
        "document:video_merged.mp4",
    }
    assert filter_calls[1] == {"file_id__in": ["stale-file-id"]}
    assert delete_mock.await_count == 2


@pytest.mark.asyncio
async def test_bad_request_invalidates_stale_file_id_and_retries_without_cache(monkeypatch, tmp_path):
    from telegram.error import BadRequest

    import biliparser.uploader.queue as queue_module
    from biliparser.channel.telegram.uploader import TelegramUploadQueueManager, TelegramUploadTask

    class DummyLock:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class DummyRedisCache:
        def lock(self, key, timeout):
            return DummyLock()

    monkeypatch.setattr(queue_module, "RedisCache", DummyRedisCache)

    local_video = tmp_path / "video.mp4"
    local_video.write_bytes(b"video-bytes")

    prepare_calls: list[tuple[bool, bool]] = []

    async def fake_get_media_for_content(
        content: ParsedContent,
        *,
        compression: bool = True,
        media_check_ignore: bool = False,
        no_media: bool = False,
        cache_lookup=None,
        progress_callback=None,
        cancel_event=None,
    ):
        assert content.media is not None
        prepare_calls.append((content.media.need_download, cache_lookup is None))
        if cache_lookup is not None:
            cached = await cache_lookup(content.media.filenames[0])
            if cached:
                return [cached], None
        return [local_video], None

    monkeypatch.setattr(queue_module, "get_media_for_content", fake_get_media_for_content)

    invalidate_mock = AsyncMock()
    monkeypatch.setattr("biliparser.channel.telegram.uploader.invalidate_cached_media", invalidate_mock)

    url = "https://example.com/video"
    initial_content = ParsedContent(
        url=url,
        author=Author(),
        media=MediaInfo(urls=["https://cdn.example.com/video.mp4"], type="video", filenames=["video.mp4"]),
    )
    fresh_content = ParsedContent(
        url=url,
        author=Author(),
        media=MediaInfo(
            urls=["https://cdn.example.com/video.mp4"],
            type="video",
            filenames=["video.mp4"],
            need_download=False,
        ),
    )

    registry = ProviderRegistry()
    registry.parse = AsyncMock(return_value=[fresh_content])

    manager = TelegramUploadQueueManager(
        registry=registry,
        constraints=_media_constraints(),
    )
    monkeypatch.setattr(manager, "_cache_lookup", AsyncMock(return_value="stale-file-id"))

    uploaded_media: list[list] = []

    async def fake_do_upload(upload_task: TelegramUploadTask):
        uploaded_media.append(list(upload_task.media))
        if len(uploaded_media) == 1:
            raise BadRequest("Wrong file identifier/http url specified")
        return MagicMock()

    do_cache = AsyncMock()
    monkeypatch.setattr(manager, "_do_upload", fake_do_upload)
    monkeypatch.setattr(manager, "_do_cache", do_cache)

    message = MagicMock()
    task = TelegramUploadTask(
        user_id=1,
        context=message,
        message=message,
        parsed_content=initial_content,
        media=[],
        mediathumb=None,
        urls=[url],
    )
    manager.active_tasks[task.user_id] = {task.task_id: task}

    await manager._process_upload(task)

    assert prepare_calls == [(False, False), (True, True)]
    assert uploaded_media == [["stale-file-id"], [local_video]]
    invalidate_mock.assert_awaited_once_with(["video.mp4"], ["stale-file-id"])
    assert task.skip_cache is True
    assert task.force_download is True
    registry.parse.assert_awaited_once()
    do_cache.assert_awaited_once()
    assert not local_video.exists()
