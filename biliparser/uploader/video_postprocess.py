"""Video post-processing helpers: Apple-compatible hvc1 tagging, HEVC transcoding, and HDR/Dolby Vision preservation."""

import json
import os
import subprocess
import tempfile
import threading
import time
from fractions import Fraction
from pathlib import Path

from ..utils import logger
from .progress import (
    SyncProgressCallback,
    format_ffmpeg_progress,
    parse_ffmpeg_progress_line,
)

_HEVC_CODEC_ALIASES = {"hev", "hevc", "h265", "hev1", "hvc1"}
_IOS_PASSTHROUGH_CODECS = {"h264", "av1", "mpeg4"}
_MP4_COMPATIBLE_AUDIO = {"aac", "mp3", "ac3", "eac3", "alac"}
_HDR_TRANSFERS = {"smpte2084", "arib-std-b67"}


class PostprocessCancelled(Exception):
    """Raised when ffmpeg post-processing is cancelled."""


def is_hevc_preferred(codec_env: str | None = None) -> bool:
    """Return True if VIDEO_CODEC requests HEVC output."""
    val = (codec_env if codec_env is not None else os.environ.get("VIDEO_CODEC", "")).strip().lower()
    return val in _HEVC_CODEC_ALIASES


def is_force_hevc_transcode_enabled() -> bool:
    """Return True if FORCE_HEVC_TRANSCODE explicitly requests CPU transcoding of non-HEVC streams."""
    return os.environ.get("FORCE_HEVC_TRANSCODE", "").strip().lower() in {"1", "true", "yes", "on"}


def _ffprobe_bin() -> str:
    ffmpeg_path = os.environ.get("FFMPEG_PATH", "ffmpeg")
    if ffmpeg_path != "ffmpeg":
        candidate = Path(ffmpeg_path).with_name("ffprobe")
        if candidate.exists():
            return str(candidate)
    return "ffprobe"


def _ffmpeg_bin() -> str:
    return os.environ.get("FFMPEG_PATH", "ffmpeg")


def probe_media(path: Path) -> dict:
    """Probe video/audio stream metadata via ffprobe."""
    cmd = [
        _ffprobe_bin(),
        "-v",
        "error",
        "-show_entries",
        (
            "stream=index,codec_type,codec_name,codec_tag_string,profile,pix_fmt,"
            "color_range,color_space,color_transfer,color_primaries,width,height,side_data_list"
        ),
        "-show_entries",
        "format=format_name,duration",
        "-of",
        "json",
        str(path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=True)  # noqa: S603
    return json.loads(res.stdout or "{}")


def _parse_rational(value: object) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(Fraction(value))
        except (ValueError, ZeroDivisionError):
            return None
    return None


def _format_master_display(side_data: dict) -> str | None:
    """Convert ffprobe Mastering display metadata into x265 master-display string."""
    keys_xy = ("green_x", "green_y", "blue_x", "blue_y", "red_x", "red_y", "white_point_x", "white_point_y")
    coords: list[int] = []
    for k in keys_xy:
        v = _parse_rational(side_data.get(k))
        if v is None:
            return None
        coords.append(round(v * 50000))
    max_lum = _parse_rational(side_data.get("max_luminance"))
    min_lum = _parse_rational(side_data.get("min_luminance"))
    if max_lum is None or min_lum is None:
        return None
    return (
        f"G({coords[0]},{coords[1]})"
        f"B({coords[2]},{coords[3]})"
        f"R({coords[4]},{coords[5]})"
        f"WP({coords[6]},{coords[7]})"
        f"L({round(max_lum * 10000)},{round(min_lum * 10000)})"
    )


def _extract_hdr_info(video_stream: dict) -> dict:
    """Inspect video stream for HDR10, HLG, 10-bit, and Dolby Vision metadata."""
    side_data_list = video_stream.get("side_data_list") or []
    color_transfer = (video_stream.get("color_transfer") or "").lower()
    color_primaries = (video_stream.get("color_primaries") or "").lower()
    color_space = (video_stream.get("color_space") or "").lower()
    color_range = (video_stream.get("color_range") or "").lower()
    pix_fmt = (video_stream.get("pix_fmt") or "").lower()
    profile = (video_stream.get("profile") or "").lower()

    master_display = None
    max_cll = None
    has_dovi = False
    dovi_profile = None

    for sd in side_data_list:
        if not isinstance(sd, dict):
            continue
        sd_type = str(sd.get("side_data_type") or "")
        sd_lower = sd_type.lower()
        if "mastering display" in sd_lower:
            master_display = _format_master_display(sd)
        elif "content light level" in sd_lower:
            max_c = sd.get("max_content")
            max_f = sd.get("max_average")
            if max_c is not None and max_f is not None:
                max_cll = f"{int(max_c)},{int(max_f)}"
        elif "dovi" in sd_lower or "dolby vision" in sd_lower:
            has_dovi = True
            if sd.get("dv_profile") is not None:
                dovi_profile = int(sd["dv_profile"])

    is_hdr = (
        color_transfer in _HDR_TRANSFERS
        or color_primaries == "bt2020"
        or master_display is not None
        or max_cll is not None
        or has_dovi
    )
    is_10bit = is_hdr or "10" in pix_fmt or "12" in pix_fmt or "main 10" in profile or "profile 2" in profile

    return {
        "is_hdr": is_hdr,
        "is_10bit": is_10bit,
        "has_dovi": has_dovi,
        "dovi_profile": dovi_profile,
        "color_transfer": color_transfer,
        "color_primaries": color_primaries,
        "color_space": color_space,
        "color_range": color_range,
        "master_display": master_display,
        "max_cll": max_cll,
    }


def _x265_color_matrix(color_space: str) -> str:
    mapping = {
        "bt2020nc": "bt2020nc",
        "bt2020c": "bt2020c",
        "bt2020": "bt2020nc",
        "bt709": "bt709",
    }
    return mapping.get(color_space, color_space)


def build_hevc_ffmpeg_command(
    input_path: Path,
    output_path: Path,
    probe_data: dict,
    *,
    size_limit: int = 0,
    preset: str | None = None,
    crf: int = 23,
    enable_dovi: bool = True,
    avoid_video_transcode: bool = False,
    prefer_fast_h264_on_fallback: bool = False,
) -> tuple[list[str], str] | None:
    """
    Build an ffmpeg command to ensure Apple-compatible HEVC (hvc1) while preserving HDR/Dolby Vision metadata.

    Returns (cmd, mode) where mode is "remux" or "transcode", or None if no changes are needed.
    """
    streams = probe_data.get("streams") or []
    video_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not video_stream:
        return None
    audio_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)

    v_codec = (video_stream.get("codec_name") or "").lower()
    v_tag = (video_stream.get("codec_tag_string") or "").lower()
    a_codec = (audio_stream.get("codec_name") or "").lower() if audio_stream else ""
    fmt_names = (probe_data.get("format", {}).get("format_name") or "").lower()
    is_mp4_container = "mp4" in fmt_names or input_path.suffix.lower() in (".mp4", ".m4v")

    hdr = _extract_hdr_info(video_stream)

    # Case 1: Video is already HEVC -> lossless copy + Apple-compatible hvc1 tag
    if v_codec == "hevc":
        # Always use hvc1 unless input is Dolby Vision Profile 5 already tagged dvh1 (no HDR10 base layer)
        target_tag = "dvh1" if (hdr["has_dovi"] and hdr["dovi_profile"] == 5 and v_tag == "dvh1") else "hvc1"
        audio_needs_transcode = bool(audio_stream and a_codec not in _MP4_COMPATIBLE_AUDIO)
        if is_mp4_container and v_tag == target_tag and not audio_needs_transcode:
            return None

        cmd = [
            _ffmpeg_bin(),
            "-y",
            "-i",
            str(input_path),
            "-map",
            "0:v:0",
            "-map",
            "0:a?",
            "-c:v",
            "copy",
            "-tag:v",
            target_tag,
            "-strict",
            "unofficial",
        ]
        if audio_stream:
            if audio_needs_transcode:
                cmd.extend(["-c:a", "aac", "-b:a", "192k"])
            else:
                cmd.extend(["-c:a", "copy"])
        cmd.extend(["-movflags", "+faststart", str(output_path)])
        return cmd, "remux"

    # Case 1b: Already Apple/Telegram-iOS playable video (H.264 8-bit / AV1 / MPEG4) -> skip CPU transcode
    if avoid_video_transcode and v_codec in _IOS_PASSTHROUGH_CODECS and not (v_codec == "h264" and hdr["is_10bit"]):
        audio_needs_transcode = bool(audio_stream and a_codec not in _MP4_COMPATIBLE_AUDIO)
        if is_mp4_container and not audio_needs_transcode:
            return None

        cmd = [
            _ffmpeg_bin(),
            "-y",
            "-i",
            str(input_path),
            "-map",
            "0:v:0",
            "-map",
            "0:a?",
            "-c:v",
            "copy",
        ]
        if audio_stream:
            if audio_needs_transcode:
                cmd.extend(["-c:a", "aac", "-b:a", "192k"])
            else:
                cmd.extend(["-c:a", "copy"])
        cmd.extend(["-movflags", "+faststart", str(output_path)])
        return cmd, "remux"

    # Case 2: Unsupported video codec (e.g., VP9 / VP8 / 10-bit H.264) or forced HEVC transcode
    use_fast_h264 = prefer_fast_h264_on_fallback and not hdr["is_hdr"] and not hdr["is_10bit"] and not hdr["has_dovi"]
    if use_fast_h264:
        cmd = [
            _ffmpeg_bin(),
            "-y",
            "-i",
            str(input_path),
            "-map",
            "0:v:0",
            "-map",
            "0:a?",
            "-c:v",
            "libx264",
            "-preset",
            preset or os.environ.get("H264_PRESET", os.environ.get("HEVC_PRESET", "veryfast")),
            "-crf",
            str(crf),
            "-pix_fmt",
            "yuv420p",
        ]
        for flag, key in (
            ("-color_primaries", "color_primaries"),
            ("-color_trc", "color_transfer"),
            ("-colorspace", "color_space"),
            ("-color_range", "color_range"),
        ):
            if hdr[key] and hdr[key] != "unknown":
                cmd.extend([flag, hdr[key]])
        duration = _parse_rational(probe_data.get("format", {}).get("duration")) or 0.0
        if size_limit > 0 and duration > 0:
            audio_kbps = 192 if audio_stream else 0
            total_kbps = int((size_limit * 0.88 * 8) / duration / 1000)
            video_max_kbps = total_kbps - audio_kbps
            if 200 <= video_max_kbps < 12000:
                cmd.extend(["-maxrate", f"{video_max_kbps}k", "-bufsize", f"{video_max_kbps * 2}k"])
        if audio_stream:
            if a_codec in _MP4_COMPATIBLE_AUDIO:
                cmd.extend(["-c:a", "copy"])
            else:
                cmd.extend(["-c:a", "aac", "-b:a", "192k"])
        cmd.extend(["-movflags", "+faststart", str(output_path)])
        return cmd, "transcode"

    cmd = [
        _ffmpeg_bin(),
        "-y",
        "-i",
        str(input_path),
        "-map",
        "0:v:0",
        "-map",
        "0:a?",
        "-c:v",
        "libx265",
        "-preset",
        preset or os.environ.get("HEVC_PRESET", "veryfast"),
        "-crf",
        str(crf),
        "-tag:v",
        "hvc1",
    ]

    x265_params: list[str] = []
    if hdr["is_10bit"]:
        cmd.extend(["-pix_fmt", "yuv420p10le", "-profile:v", "main10"])
    else:
        cmd.extend(["-pix_fmt", "yuv420p"])

    if hdr["is_hdr"]:
        primaries = hdr["color_primaries"] or "bt2020"
        transfer = hdr["color_transfer"] or "smpte2084"
        colorspace = hdr["color_space"] or "bt2020nc"
        color_range = hdr["color_range"] or "tv"
        cmd.extend(
            [
                "-color_primaries",
                primaries,
                "-color_trc",
                transfer,
                "-colorspace",
                colorspace,
                "-color_range",
                color_range,
            ]
        )
        x265_params.extend(
            [
                "hdr-opt=1",
                "repeat-headers=1",
                f"colorprim={primaries}",
                f"transfer={transfer}",
                f"colormatrix={_x265_color_matrix(colorspace)}",
            ]
        )
        if hdr["master_display"]:
            x265_params.append(f"master-display={hdr['master_display']}")
        if hdr["max_cll"]:
            x265_params.append(f"max-cll={hdr['max_cll']}")
    else:
        if hdr["color_primaries"] and hdr["color_primaries"] != "unknown":
            cmd.extend(["-color_primaries", hdr["color_primaries"]])
        if hdr["color_transfer"] and hdr["color_transfer"] != "unknown":
            cmd.extend(["-color_trc", hdr["color_transfer"]])
        if hdr["color_space"] and hdr["color_space"] != "unknown":
            cmd.extend(["-colorspace", hdr["color_space"]])
        if hdr["color_range"] and hdr["color_range"] != "unknown":
            cmd.extend(["-color_range", hdr["color_range"]])

    if enable_dovi and hdr["has_dovi"]:
        cmd.extend(["-dolbyvision", "1"])

    duration = _parse_rational(probe_data.get("format", {}).get("duration")) or 0.0
    if size_limit > 0 and duration > 0:
        audio_kbps = 192 if audio_stream else 0
        total_kbps = int((size_limit * 0.88 * 8) / duration / 1000)
        video_max_kbps = total_kbps - audio_kbps
        if 200 <= video_max_kbps < 12000:
            cmd.extend(["-maxrate", f"{video_max_kbps}k", "-bufsize", f"{video_max_kbps * 2}k"])

    if x265_params:
        cmd.extend(["-x265-params", ":".join(x265_params)])

    if audio_stream:
        if a_codec in _MP4_COMPATIBLE_AUDIO:
            cmd.extend(["-c:a", "copy"])
        else:
            cmd.extend(["-c:a", "aac", "-b:a", "192k"])

    cmd.extend(["-movflags", "+faststart", str(output_path)])
    return cmd, "transcode"


def _with_ffmpeg_progress_flags(cmd: list[str]) -> list[str]:
    """Insert `-progress pipe:1 -nostats -loglevel error` right after `-y` (or binary)."""
    insert_at = cmd.index("-y") + 1 if "-y" in cmd else 1
    return [
        *cmd[:insert_at],
        "-progress",
        "pipe:1",
        "-nostats",
        "-loglevel",
        "error",
        *cmd[insert_at:],
    ]


def _terminate_process(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def _run_ffmpeg_with_progress(
    cmd: list[str],
    *,
    mode: str,
    duration: float,
    progress_callback: SyncProgressCallback | None = None,
    cancel_event: threading.Event | None = None,
) -> None:
    """Execute ffmpeg with live progress reporting and cooperative cancellation."""
    if mode == "transcode":
        action_label = "正在转码 H.264 (兼容格式)..." if "libx264" in cmd else "正在转码 HEVC (hvc1)..."
    elif "hvc1" in cmd or "dvh1" in cmd:
        action_label = "正在封装 HEVC (hvc1)..."
    else:
        action_label = "正在封装 MP4 (无损视频流)..."
    if progress_callback is not None:
        progress_callback(f"🔄 {action_label}")

    run_cmd = _with_ffmpeg_progress_flags(cmd)
    last_emit = 0.0
    state: dict[str, str] = {}
    done_event = threading.Event()

    with tempfile.TemporaryFile(mode="w+b") as stderr_file:
        proc = subprocess.Popen(  # noqa: S603
            run_cmd,
            stdout=subprocess.PIPE,
            stderr=stderr_file,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

        watcher: threading.Thread | None = None
        if cancel_event is not None:

            def _watch_cancel() -> None:
                while not done_event.is_set():
                    if cancel_event.wait(0.3):
                        _terminate_process(proc)
                        return

            watcher = threading.Thread(target=_watch_cancel, daemon=True)
            watcher.start()

        try:
            if proc.stdout is not None:
                for line in proc.stdout:
                    if cancel_event is not None and cancel_event.is_set():
                        _terminate_process(proc)
                        raise PostprocessCancelled("视频后处理已取消")
                    parsed = parse_ffmpeg_progress_line(line, state)
                    if parsed is not None and progress_callback is not None:
                        out_time_s, speed_x = parsed
                        now = time.monotonic()
                        if now - last_emit >= 3.0 or state.get("progress") == "end":
                            last_emit = now
                            progress_callback(format_ffmpeg_progress(action_label, out_time_s, duration, speed_x))
            returncode = proc.wait()
        finally:
            done_event.set()
            if watcher is not None:
                watcher.join(timeout=1.0)

        if cancel_event is not None and cancel_event.is_set():
            raise PostprocessCancelled("视频后处理已取消")

        if returncode != 0:
            stderr_file.seek(0)
            stderr_text = stderr_file.read().decode("utf-8", errors="replace")
            raise subprocess.CalledProcessError(returncode, cmd, output="", stderr=stderr_text)


def ensure_apple_hevc(
    input_path: Path,
    *,
    size_limit: int = 0,
    force_hevc: bool | None = None,
    avoid_video_transcode: bool | None = None,
    progress_callback: SyncProgressCallback | None = None,
    cancel_event: threading.Event | None = None,
) -> Path:
    """
    Ensure downloaded video is Apple/Telegram-iOS compatible without unnecessary CPU video transcoding.
    - Existing HEVC -> lossless remux to hvc1/dvh1 with HDR/Dolby Vision metadata preserved.
    - H.264 (8-bit) / AV1 / MPEG4 -> skipped when already MP4+AAC, or lossless video remux to MP4 (unless FORCE_HEVC_TRANSCODE=1).
    - Unplayable codecs (e.g., VP9 / VP8 / 10-bit H.264) -> transcoded (fast libx264 for SDR, libx265/hvc1 for HDR/10-bit).
    Returns the final Path (replaces input_path in-place when converting to .mp4).
    """
    force_hevc_transcode = force_hevc is True or (force_hevc is None and is_force_hevc_transcode_enabled())
    skip_video_transcode = (not force_hevc_transcode) if avoid_video_transcode is None else avoid_video_transcode
    prefer_fast_h264 = skip_video_transcode
    try:
        probe_data = probe_media(input_path)
    except Exception as err:
        logger.warning(f"ffprobe 检测失败，跳过视频后处理 ({input_path.name}): {err}")
        return input_path

    streams = probe_data.get("streams") or []
    video_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not video_stream:
        return input_path

    v_codec = (video_stream.get("codec_name") or "").lower()
    out_suffix = "hvc1" if v_codec == "hevc" else "mp4"
    out_path = input_path.with_name(f"{input_path.stem}_{out_suffix}.mp4")
    built = build_hevc_ffmpeg_command(
        input_path,
        out_path,
        probe_data,
        size_limit=size_limit,
        avoid_video_transcode=skip_video_transcode,
        prefer_fast_h264_on_fallback=prefer_fast_h264,
    )
    if built is None:
        return input_path

    cmd, mode = built
    duration = _parse_rational(probe_data.get("format", {}).get("duration")) or 0.0
    target_label = "HEVC/hvc1" if ("hvc1" in cmd or "dvh1" in cmd) else ("H.264" if "libx264" in cmd else "MP4")
    logger.info(f"视频后处理 ({mode} -> {target_label}): {' '.join(cmd)}")
    try:
        _run_ffmpeg_with_progress(
            cmd,
            mode=mode,
            duration=duration,
            progress_callback=progress_callback,
            cancel_event=cancel_event,
        )
    except PostprocessCancelled:
        out_path.unlink(missing_ok=True)
        raise
    except subprocess.CalledProcessError as err:
        if "-dolbyvision" in cmd:
            logger.warning("带 -dolbyvision 转码失败，尝试保留 HDR10 元数据重新转码")
            out_path.unlink(missing_ok=True)
            retry = build_hevc_ffmpeg_command(
                input_path,
                out_path,
                probe_data,
                size_limit=size_limit,
                enable_dovi=False,
                avoid_video_transcode=skip_video_transcode,
                prefer_fast_h264_on_fallback=prefer_fast_h264,
            )
            if retry is None:
                return input_path
            try:
                _run_ffmpeg_with_progress(
                    retry[0],
                    mode=retry[1],
                    duration=duration,
                    progress_callback=progress_callback,
                    cancel_event=cancel_event,
                )
            except PostprocessCancelled:
                out_path.unlink(missing_ok=True)
                raise
            except subprocess.CalledProcessError as err2:
                logger.error(f"视频后处理失败 ({mode}): {err2.stderr}")
                out_path.unlink(missing_ok=True)
                return input_path
        else:
            logger.error(f"视频后处理失败 ({mode}): {err.stderr}")
            out_path.unlink(missing_ok=True)
            return input_path

    if not out_path.exists() or out_path.stat().st_size == 0:
        out_path.unlink(missing_ok=True)
        return input_path

    if size_limit > 0 and out_path.stat().st_size > size_limit and input_path.stat().st_size <= size_limit:
        logger.warning("转换后文件超出上传大小限制，保留原文件")
        out_path.unlink(missing_ok=True)
        return input_path

    final_path = input_path.with_suffix(".mp4")
    if final_path != input_path:
        input_path.unlink(missing_ok=True)
    out_path.replace(final_path)
    return final_path
