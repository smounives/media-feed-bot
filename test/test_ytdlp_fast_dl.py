"""测试 YouTube 并发有界 Range 下载器"""

import threading

import httpx
import pytest

from biliparser.provider.ytdlp.fast_dl import (
    FastDownloadCancelled,
    _FallbackToYtDlp,
    download_url_parallel,
    get_parallel_concurrency,
    parse_content_range_total,
    try_download_youtube_parallel,
)


def test_parse_content_range_total():
    assert parse_content_range_total("bytes 0-0/12345") == 12345
    assert parse_content_range_total("bytes 10-19/*") == 0
    assert parse_content_range_total(None) == 0


def test_get_parallel_concurrency_clamps_and_defaults(monkeypatch):
    monkeypatch.delenv("YTDLP_CONCURRENCY", raising=False)
    assert get_parallel_concurrency() == 8
    monkeypatch.setenv("YTDLP_CONCURRENCY", "99")
    assert get_parallel_concurrency() == 16
    monkeypatch.setenv("YTDLP_CONCURRENCY", "0")
    assert get_parallel_concurrency() == 1
    monkeypatch.setenv("YTDLP_CONCURRENCY", "bad")
    assert get_parallel_concurrency() == 8


def test_download_url_parallel_assembles_chunks_with_retry(tmp_path):
    payload = bytes(range(256)) * 40  # 10240 bytes
    out = tmp_path / "video.mp4"
    attempts: dict[str, int] = {}
    progress_updates: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        rng = request.headers.get("Range")
        if not rng:
            return httpx.Response(403, text="missing range")
        start_s, end_s = rng.removeprefix("bytes=").split("-")
        start = int(start_s)
        end = min(int(end_s), len(payload) - 1)
        if rng == "bytes=2048-4095":
            attempts[rng] = attempts.get(rng, 0) + 1
            if attempts[rng] == 1:
                return httpx.Response(500, text="transient error")
        return httpx.Response(
            206,
            content=payload[start : end + 1],
            headers={
                "content-range": f"bytes {start}-{end}/{len(payload)}",
                "content-length": str(end - start + 1),
            },
        )

    transport = httpx.MockTransport(handler)
    total = download_url_parallel(
        "https://rr1---sn-test.googlevideo.com/videoplayback",
        out,
        chunk_size=2048,
        concurrency=4,
        progress_callback=progress_updates.append,
        client_factory=lambda: httpx.Client(transport=transport),
    )

    assert total == len(payload)
    assert out.read_bytes() == payload
    assert attempts["bytes=2048-4095"] == 2
    assert len(progress_updates) >= 1


def test_download_url_parallel_cancel_removes_partial_file(tmp_path):
    payload = b"a" * 8192
    out = tmp_path / "cancel.mp4"
    cancel = threading.Event()

    def handler(request: httpx.Request) -> httpx.Response:
        rng = request.headers.get("Range", "")
        if rng == "bytes=0-0":
            return httpx.Response(
                206,
                content=b"a",
                headers={"content-range": f"bytes 0-0/{len(payload)}", "content-length": "1"},
            )
        cancel.set()
        return httpx.Response(
            206,
            content=payload[:2048],
            headers={"content-range": f"bytes 0-2047/{len(payload)}", "content-length": "2048"},
        )

    transport = httpx.MockTransport(handler)
    with pytest.raises(FastDownloadCancelled):
        download_url_parallel(
            "https://rr1---sn-test.googlevideo.com/videoplayback",
            out,
            chunk_size=2048,
            concurrency=2,
            cancel_event=cancel,
            client_factory=lambda: httpx.Client(transport=transport),
        )
    assert not out.exists()


def test_download_url_parallel_falls_back_on_non_206(tmp_path):
    out = tmp_path / "fallback.mp4"
    transport = httpx.MockTransport(lambda req: httpx.Response(200, content=b"full"))
    with pytest.raises(_FallbackToYtDlp):
        download_url_parallel(
            "https://rr1---sn-test.googlevideo.com/videoplayback",
            out,
            chunk_size=2048,
            concurrency=2,
            client_factory=lambda: httpx.Client(transport=transport),
        )
    assert not out.exists()


def test_try_download_youtube_parallel_ignores_non_googlevideo(monkeypatch, tmp_path):
    class FakeYDL:
        def __init__(self, opts):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def extract_info(self, url, download=False):
            return {"url": "https://cdn.example.com/video.mp4", "protocol": "https", "filesize": 50 * 1024 * 1024}

    monkeypatch.setattr("biliparser.provider.ytdlp.fast_dl.yt_dlp.YoutubeDL", FakeYDL)
    result = try_download_youtube_parallel(
        "https://www.youtube.com/watch?v=abc",
        tmp_path,
        {},
        format_spec="bv*+ba/b",
        media_type="video",
        preferred_audio_ext="m4a",
    )
    assert result is None
