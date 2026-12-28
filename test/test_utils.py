"""测试 utils.py — logger、compress、escape_markdown、get_filename"""

import io

from PIL import Image

import biliparser.utils as utils_module
from biliparser.utils import (
    LOG_DIAGNOSE,
    LOG_LEVEL,
    compress,
    configure_logger,
    escape_markdown,
    get_filename,
    logger,
)


def test_escape_markdown_special_chars():
    assert escape_markdown("hello_world") == r"hello\_world"
    assert escape_markdown("a*b") == r"a\*b"
    assert escape_markdown("[link](url)") == r"\[link\]\(url\)"


def test_escape_markdown_empty():
    assert escape_markdown("") == ""
    assert escape_markdown(None) == ""


def test_escape_markdown_html_entities():
    """html.unescape 先解码 &amp; -> &，& 不是 MarkdownV2 特殊字符所以不转义"""
    result = escape_markdown("a&amp;b")
    assert "&amp;" not in result
    assert result == "a&b"


def test_get_filename_normal():
    assert get_filename("https://example.com/path/image.jpg") == "image.jpg"
    assert get_filename("https://example.com/path/video.mp4?quality=high") == "video.mp4"


def test_get_filename_no_match():
    assert get_filename("no-extension-url") == "no-extension-url"


def test_compress_png():
    img = Image.new("RGBA", (100, 100), (255, 0, 0, 255))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    buf.seek(0)
    result = compress(buf, size=50)
    assert isinstance(result, io.BytesIO)
    result.seek(0)
    out = Image.open(result)
    assert max(out.size) <= 50


def test_compress_jpeg():
    img = Image.new("RGB", (200, 200), (0, 255, 0))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    buf.seek(0)
    result = compress(buf, size=100, format="JPEG")
    result.seek(0)
    out = Image.open(result)
    assert out.mode == "RGB"


def test_compress_fix_ratio_wide():
    """超宽图应被 pad 到 1:20 比例"""
    img = Image.new("RGBA", (2100, 10), (0, 0, 255, 255))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    buf.seek(0)
    result = compress(buf, size=0, fix_ratio=True)
    result.seek(0)
    out = Image.open(result)
    w, h = out.size
    assert w / h <= 20


def test_logger_exists():
    assert logger is not None


def test_logger_defaults_are_tightened(monkeypatch):
    assert LOG_LEVEL == "INFO"
    assert LOG_DIAGNOSE is False
    monkeypatch.setenv("LOG_TO_FILE", "1")
    calls = []
    monkeypatch.setattr(utils_module.logger, "remove", lambda: None)
    monkeypatch.setattr(utils_module.logger, "add", lambda sink, **kwargs: calls.append((sink, kwargs)))

    configure_logger()

    assert len(calls) == 2
    assert calls[0][1]["level"] == "INFO"
    assert calls[0][1]["diagnose"] is False
    assert calls[1][0] == "bili_feed.log"
    assert calls[1][1]["level"] == "INFO"
    assert calls[1][1]["diagnose"] is False


def test_logger_info_hides_debug_and_redacts_locals():
    buf = io.StringIO()
    sink_id = logger.add(buf, level="INFO", backtrace=True, diagnose=False)
    try:
        logger.debug("debug-hidden-message")
        logger.info("info-visible-message")
        try:
            local_marker = "should-not-leak-in-traceback"
            raise RuntimeError(f"boom {len(local_marker)}")
        except RuntimeError:
            logger.exception("caught")
    finally:
        logger.remove(sink_id)

    output = buf.getvalue()
    assert "debug-hidden-message" not in output
    assert "info-visible-message" in output
    assert "should-not-leak-in-traceback" not in output
