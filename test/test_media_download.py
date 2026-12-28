from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

import biliparser.uploader.download as download_module
from biliparser.channel.telegram.uploader import TelegramUploadQueueManager, TelegramUploadTask
from biliparser.model import Author, MediaConstraints, MediaInfo, ParsedContent
from biliparser.provider import ProviderRegistry
from biliparser.uploader.download import dash_merged_filename


class TruncatedResponse:
    status_code = 200
    headers = {"content-type": "video/mp4", "content-length": str(29_256_993)}
    request = httpx.Request("GET", "https://cdn.invalid/stream.m4s")

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def aiter_bytes(self):
        yield b"x" * (1024 * 1024)
        raise httpx.RemoteProtocolError(
            "peer closed connection without sending complete message body (received 1048576 bytes, expected 29256993)",
            request=self.request,
        )


class TruncatedClient:
    def stream(self, *args, **kwargs):
        return TruncatedResponse()


@pytest.mark.asyncio
async def test_truncated_dash_stream_is_dropped_to_empty_media():
    content = ParsedContent(
        url="https://www.bilibili.com/video/BV-truncated",
        author=Author(),
        media=MediaInfo(
            urls=["https://cdn.invalid/video.m4s", "https://cdn.invalid/audio.m4s"],
            type="video",
            filenames=["video.m4s", "audio.m4s"],
            merge_streams=True,
        ),
    )

    result = await download_module.handle_dash_media(content, TruncatedClient())

    assert result == []


@pytest.mark.asyncio
async def test_file_fetch_sends_thumbnail_when_media_is_empty(monkeypatch):
    message = MagicMock()
    message.reply_document = AsyncMock(return_value=MagicMock(effective_attachment=object()))
    cache_media = AsyncMock()
    monkeypatch.setattr("biliparser.channel.telegram.uploader.cache_media", cache_media)

    url = "https://www.bilibili.com/video/BV-truncated"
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
        mediathumb="cover.jpg",
        urls=[url],
        task_type="fetch",
        fetch_mode="file",
    )
    manager = TelegramUploadQueueManager(
        registry=ProviderRegistry(),
        constraints=MediaConstraints(50 * 1024 * 1024, 2 * 1024 * 1024 * 1024, 1024),
    )

    await manager._process_fetch_task(task)

    message.reply_document.assert_awaited_once()
    assert message.reply_document.await_args.kwargs["document"] == "cover.jpg"
    cache_media.assert_awaited_once()


def test_dash_merged_filename():
    assert dash_merged_filename("CID-1-30080.m4s") == "CID-1-30080_merged.mp4"


@pytest.mark.asyncio
async def test_handle_dash_media_cache_lookup_uses_merged_filename():
    content = ParsedContent(
        url="https://www.bilibili.com/video/BV-cached",
        author=Author(),
        media=MediaInfo(
            urls=["https://cdn.invalid/video.m4s", "https://cdn.invalid/audio.m4s"],
            type="video",
            filenames=["CID-1-30080.m4s", "audio.m4s"],
            merge_streams=True,
        ),
    )
    cache_lookup = AsyncMock(return_value="cached-file-id")

    result = await download_module.handle_dash_media(content, MagicMock(), cache_lookup=cache_lookup)

    cache_lookup.assert_awaited_once_with("CID-1-30080_merged.mp4")
    assert result == ["cached-file-id"]
    assert content.media.filenames == ["CID-1-30080_merged.mp4"]
    assert content.media.merge_streams is False


@pytest.mark.asyncio
async def test_get_media_downloads_bilibili_m4s_with_bounded_range_chunks(monkeypatch, tmp_path):
    monkeypatch.setattr(download_module, "LOCAL_MEDIA_FILE_PATH", tmp_path)
    monkeypatch.setattr(download_module, "_RANGE_CHUNK_SIZE", 4)
    payload = b"0123456789"
    seen_ranges = []

    def handler(request: httpx.Request) -> httpx.Response:
        rng = request.headers.get("Range")
        seen_ranges.append(rng)
        if not rng:
            return httpx.Response(403, text="missing range")
        start_s, end_s = rng.removeprefix("bytes=").split("-")
        start = int(start_s)
        end = min(int(end_s), len(payload) - 1)
        return httpx.Response(
            206,
            content=payload[start : end + 1],
            headers={
                "content-type": "video/mp4",
                "content-range": f"bytes {start}-{end}/{len(payload)}",
                "content-length": str(end - start + 1),
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        path = await download_module.get_media(
            client,
            "https://www.bilibili.com/video/av1?p=1",
            "https://upos-hz-mirrorakam.akamaized.net/upgcxcode/1/test.m4s",
            "test.m4s",
            no_cache=True,
        )

    assert path == tmp_path / "test.m4s"
    assert path.read_bytes() == payload
    assert seen_ranges == ["bytes=0-3", "bytes=4-7", "bytes=8-9"]
