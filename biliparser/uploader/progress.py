"""Platform-agnostic progress formatting and thread-to-asyncio callback bridge."""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Callable, Coroutine
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import asyncio

ProgressCallback = Callable[[str], Coroutine[Any, Any, None]]
SyncProgressCallback = Callable[[str], None]


def format_bytes(num_bytes: int | float) -> str:
    """Format a byte count into human-readable IEC units."""
    val = max(0.0, float(num_bytes))
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if val < 1024.0 or unit == "TiB":
            if unit == "B":
                return f"{int(val)} B"
            return f"{val:.1f} {unit}" if val >= 100 else f"{val:.2f} {unit}"
        val /= 1024.0
    return f"{int(val)} B"


def format_eta(seconds: int | float | None) -> str:
    """Format seconds as MM:SS or H:MM:SS."""
    if seconds is None or seconds < 0:
        return "--:--"
    total_sec = round(float(seconds))
    hours, remainder = divmod(total_sec, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def format_download_progress(
    label: str,
    downloaded: int | float,
    total: int | float | None,
    speed: float | None = None,
    eta: float | None = None,
) -> str:
    """Format download progress into a concise single-line status message."""
    speed_part = f" · {format_bytes(speed)}/s" if speed and speed > 0 else ""
    eta_part = f" · 剩余 {format_eta(eta)}" if eta is not None and eta >= 0 else ""
    if total and total > 0:
        pct = min(100.0, max(0.0, float(downloaded) * 100.0 / float(total)))
        return f"📥 {label} {pct:.1f}% ({format_bytes(downloaded)} / {format_bytes(total)}{speed_part}{eta_part})"
    return f"📥 {label} {format_bytes(downloaded)}{speed_part}"


def _parse_ffmpeg_time_str(raw: str) -> float | None:
    text = raw.strip()
    if not text or text == "N/A":
        return None
    parts = text.split(":")
    if len(parts) != 3:
        return None
    try:
        hours = float(parts[0])
        minutes = float(parts[1])
        secs = float(parts[2])
        return max(0.0, hours * 3600.0 + minutes * 60.0 + secs)
    except ValueError:
        return None


def parse_ffmpeg_progress_line(line: str, state: dict[str, str]) -> tuple[float, float | None] | None:
    """
    Consume one line from `ffmpeg -progress pipe:1`.

    Accumulates key=value fields into `state`. When a block terminates with
    `progress=continue` or `progress=end`, returns `(out_time_seconds, speed_multiplier)`.
    """
    stripped = line.strip()
    if not stripped or "=" not in stripped:
        return None
    key, value = stripped.split("=", 1)
    key = key.strip()
    value = value.strip()
    state[key] = value
    if key != "progress":
        return None

    out_time_s = 0.0
    raw_us = state.get("out_time_us")
    raw_ms = state.get("out_time_ms")
    if raw_us and raw_us not in ("N/A", ""):
        try:
            out_time_s = max(0.0, int(raw_us) / 1_000_000.0)
        except ValueError:
            out_time_s = 0.0
    elif raw_ms and raw_ms not in ("N/A", ""):
        # ffmpeg writes microseconds into out_time_ms historically
        try:
            out_time_s = max(0.0, int(raw_ms) / 1_000_000.0)
        except ValueError:
            out_time_s = 0.0
    elif "out_time" in state:
        parsed_time = _parse_ffmpeg_time_str(state["out_time"])
        if parsed_time is not None:
            out_time_s = parsed_time

    speed_x: float | None = None
    raw_speed = state.get("speed", "")
    if raw_speed and raw_speed != "N/A":
        cleaned_speed = raw_speed.rstrip("xX ")
        try:
            parsed_speed = float(cleaned_speed)
            if parsed_speed > 0:
                speed_x = parsed_speed
        except ValueError:
            pass

    return out_time_s, speed_x


def format_ffmpeg_progress(
    action_label: str,
    out_time_s: float,
    duration_s: float,
    speed_x: float | None = None,
) -> str:
    """Format ffmpeg transcode/remux progress into a concise single-line status message."""
    speed_part = f" · 速度 {speed_x:.2f}x" if speed_x and speed_x > 0 else ""
    if duration_s > 0:
        pct = min(99.9, max(0.0, out_time_s * 100.0 / duration_s))
        eta_part = ""
        if speed_x and speed_x > 0 and duration_s > out_time_s:
            eta_s = (duration_s - out_time_s) / speed_x
            eta_part = f" · 预计剩余 {format_eta(eta_s)}"
        return (
            f"🔄 {action_label} {pct:.1f}% ({format_eta(out_time_s)} / {format_eta(duration_s)}{speed_part}{eta_part})"
        )
    return f"🔄 {action_label} {format_eta(out_time_s)}{speed_part}"


class SyncProgressBridge:
    """Coalescing thread-safe bridge from sync worker progress hooks to an async callback."""

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        callback: ProgressCallback | None,
    ) -> None:
        self._loop = loop
        self._callback = callback
        self._lock = threading.Lock()
        self._pending_text: str | None = None
        self._scheduled = False
        self._closed = False

    def emit(self, text: str) -> None:
        if self._callback is None:
            return
        with self._lock:
            if self._closed:
                return
            self._pending_text = text
            if self._scheduled:
                return
            self._scheduled = True
        with contextlib.suppress(RuntimeError):
            self._loop.call_soon_threadsafe(self._start_drain)

    def _start_drain(self) -> None:
        with contextlib.suppress(RuntimeError):
            self._loop.create_task(self._drain())

    async def _drain(self) -> None:
        while True:
            with self._lock:
                if self._closed or self._pending_text is None:
                    self._scheduled = False
                    return
                text = self._pending_text
                self._pending_text = None
            if self._callback is not None:
                with contextlib.suppress(Exception):
                    await self._callback(text)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._pending_text = None
