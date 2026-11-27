"""测试 HEVC hvc1 标签与 HDR / Dolby Vision 元数据保留逻辑。"""

from pathlib import Path

from biliparser.uploader.video_postprocess import (
    _extract_hdr_info,
    _format_master_display,
    build_hevc_ffmpeg_command,
    is_hevc_preferred,
)


def test_is_hevc_preferred():
    assert is_hevc_preferred("hev")
    assert is_hevc_preferred("HEVC")
    assert is_hevc_preferred("h265")
    assert not is_hevc_preferred("avc")
    assert not is_hevc_preferred("")


def test_format_master_display():
    sd = {
        "red_x": "34000/50000",
        "red_y": "16000/50000",
        "green_x": "13250/50000",
        "green_y": "34500/50000",
        "blue_x": "7500/50000",
        "blue_y": "3000/50000",
        "white_point_x": "15635/50000",
        "white_point_y": "16450/50000",
        "max_luminance": "10000000/10000",
        "min_luminance": "50/10000",
    }
    assert _format_master_display(sd) == "G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,50)"


def test_hevc_hev1_remuxes_losslessly_to_hvc1():
    probe_data = {
        "format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2", "duration": "60.0"},
        "streams": [
            {
                "codec_type": "video",
                "codec_name": "hevc",
                "codec_tag_string": "hev1",
                "pix_fmt": "yuv420p10le",
                "color_primaries": "bt2020",
                "color_transfer": "smpte2084",
                "color_space": "bt2020nc",
                "side_data_list": [],
            },
            {"codec_type": "audio", "codec_name": "aac"},
        ],
    }
    built = build_hevc_ffmpeg_command(Path("in.mp4"), Path("out.mp4"), probe_data)
    assert built is not None
    cmd, mode = built
    assert mode == "remux"
    assert "-c:v" in cmd and cmd[cmd.index("-c:v") + 1] == "copy"
    assert "-tag:v" in cmd and cmd[cmd.index("-tag:v") + 1] == "hvc1"


def test_hevc_already_hvc1_mp4_aac_skips():
    probe_data = {
        "format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2", "duration": "60.0"},
        "streams": [
            {
                "codec_type": "video",
                "codec_name": "hevc",
                "codec_tag_string": "hvc1",
                "pix_fmt": "yuv420p10le",
                "side_data_list": [],
            },
            {"codec_type": "audio", "codec_name": "aac"},
        ],
    }
    assert build_hevc_ffmpeg_command(Path("in.mp4"), Path("out.mp4"), probe_data) is None


def test_vp9_hdr10_transcodes_to_10bit_hevc_hvc1_with_hdr_metadata():
    probe_data = {
        "format": {"format_name": "matroska,webm", "duration": "30.0"},
        "streams": [
            {
                "codec_type": "video",
                "codec_name": "vp9",
                "codec_tag_string": "[0][0][0][0]",
                "profile": "Profile 2",
                "pix_fmt": "yuv420p10le",
                "color_primaries": "bt2020",
                "color_transfer": "smpte2084",
                "color_space": "bt2020nc",
                "color_range": "tv",
                "side_data_list": [
                    {
                        "side_data_type": "Mastering display metadata",
                        "red_x": "34000/50000",
                        "red_y": "16000/50000",
                        "green_x": "13250/50000",
                        "green_y": "34500/50000",
                        "blue_x": "7500/50000",
                        "blue_y": "3000/50000",
                        "white_point_x": "15635/50000",
                        "white_point_y": "16450/50000",
                        "max_luminance": "10000000/10000",
                        "min_luminance": "50/10000",
                    },
                    {
                        "side_data_type": "Content light level metadata",
                        "max_content": 1000,
                        "max_average": 400,
                    },
                ],
            },
            {"codec_type": "audio", "codec_name": "opus"},
        ],
    }
    built = build_hevc_ffmpeg_command(Path("in.webm"), Path("out.mp4"), probe_data)
    assert built is not None
    cmd, mode = built
    assert mode == "transcode"
    assert cmd[cmd.index("-c:v") + 1] == "libx265"
    assert cmd[cmd.index("-tag:v") + 1] == "hvc1"
    assert cmd[cmd.index("-pix_fmt") + 1] == "yuv420p10le"
    assert cmd[cmd.index("-profile:v") + 1] == "main10"
    assert cmd[cmd.index("-color_primaries") + 1] == "bt2020"
    assert cmd[cmd.index("-color_trc") + 1] == "smpte2084"
    assert cmd[cmd.index("-colorspace") + 1] == "bt2020nc"
    assert cmd[cmd.index("-c:a") + 1] == "aac"
    x265_params = cmd[cmd.index("-x265-params") + 1]
    assert "hdr-opt=1" in x265_params
    assert "repeat-headers=1" in x265_params
    assert "master-display=G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,50)" in x265_params
    assert "max-cll=1000,400" in x265_params


def test_dovi_metadata_detected_and_preserved():
    stream = {
        "codec_type": "video",
        "codec_name": "av1",
        "pix_fmt": "yuv420p10le",
        "color_primaries": "bt2020",
        "color_transfer": "smpte2084",
        "color_space": "bt2020nc",
        "side_data_list": [{"side_data_type": "DOVI configuration record", "dv_profile": 10}],
    }
    hdr = _extract_hdr_info(stream)
    assert hdr["is_hdr"] is True
    assert hdr["is_10bit"] is True
    assert hdr["has_dovi"] is True
    assert hdr["dovi_profile"] == 10

    built = build_hevc_ffmpeg_command(
        Path("in.mp4"),
        Path("out.mp4"),
        {"format": {"format_name": "mp4", "duration": "10.0"}, "streams": [stream]},
    )
    assert built is not None
    cmd, mode = built
    assert mode == "transcode"
    assert "-dolbyvision" in cmd and cmd[cmd.index("-dolbyvision") + 1] == "1"
    assert cmd[cmd.index("-tag:v") + 1] == "hvc1"


def test_avoid_video_transcode_skips_h264_mp4_and_av1_mp4():
    for codec in ("h264", "av1"):
        probe_data = {
            "format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2", "duration": "15.0"},
            "streams": [
                {"codec_type": "video", "codec_name": codec, "pix_fmt": "yuv420p"},
                {"codec_type": "audio", "codec_name": "aac"},
            ],
        }
        assert (
            build_hevc_ffmpeg_command(Path("in.mp4"), Path("out.mp4"), probe_data, avoid_video_transcode=True) is None
        )


def test_avoid_video_transcode_remuxes_h264_mkv_opus_without_video_reencode():
    probe_data = {
        "format": {"format_name": "matroska,webm", "duration": "20.0"},
        "streams": [
            {"codec_type": "video", "codec_name": "h264", "pix_fmt": "yuv420p"},
            {"codec_type": "audio", "codec_name": "opus"},
        ],
    }
    built = build_hevc_ffmpeg_command(Path("in.mkv"), Path("out.mp4"), probe_data, avoid_video_transcode=True)
    assert built is not None
    cmd, mode = built
    assert mode == "remux"
    assert cmd[cmd.index("-c:v") + 1] == "copy"
    assert cmd[cmd.index("-c:a") + 1] == "aac"
    assert "libx265" not in cmd


def test_avoid_video_transcode_still_transcodes_vp9_fallback():
    probe_data = {
        "format": {"format_name": "matroska,webm", "duration": "20.0"},
        "streams": [
            {"codec_type": "video", "codec_name": "vp9", "pix_fmt": "yuv420p"},
            {"codec_type": "audio", "codec_name": "opus"},
        ],
    }
    built = build_hevc_ffmpeg_command(Path("in.webm"), Path("out.mp4"), probe_data, avoid_video_transcode=True)
    assert built is not None
    cmd, mode = built
    assert mode == "transcode"
    assert cmd[cmd.index("-c:v") + 1] == "libx265"


def test_ensure_apple_hevc_defaults_to_skipping_h264_cpu_transcode(monkeypatch, tmp_path):
    from biliparser.uploader import video_postprocess as vp

    src = tmp_path / "sample.mp4"
    src.write_bytes(b"fake mp4")

    monkeypatch.setenv("VIDEO_CODEC", "hev")
    monkeypatch.delenv("FORCE_HEVC_TRANSCODE", raising=False)
    monkeypatch.setattr(
        vp,
        "probe_media",
        lambda _p: {
            "format": {"format_name": "mov,mp4,m4a", "duration": "10.0"},
            "streams": [
                {"codec_type": "video", "codec_name": "h264", "pix_fmt": "yuv420p"},
                {"codec_type": "audio", "codec_name": "aac"},
            ],
        },
    )

    called = {"count": 0}

    def _fail_if_called(*args, **kwargs):
        called["count"] += 1

    monkeypatch.setattr(vp, "_run_ffmpeg_with_progress", _fail_if_called)

    out = vp.ensure_apple_hevc(src)
    assert out == src
    assert called["count"] == 0


def test_prefer_fast_h264_on_fallback_uses_libx264_for_sdr_vp9_and_libx265_for_hdr10():
    sdr_probe = {
        "format": {"format_name": "matroska,webm", "duration": "20.0"},
        "streams": [
            {"codec_type": "video", "codec_name": "vp9", "pix_fmt": "yuv420p"},
            {"codec_type": "audio", "codec_name": "opus"},
        ],
    }
    sdr_built = build_hevc_ffmpeg_command(
        Path("in.webm"),
        Path("out.mp4"),
        sdr_probe,
        avoid_video_transcode=True,
        prefer_fast_h264_on_fallback=True,
    )
    assert sdr_built is not None
    cmd_sdr, mode_sdr = sdr_built
    assert mode_sdr == "transcode"
    assert cmd_sdr[cmd_sdr.index("-c:v") + 1] == "libx264"
    assert cmd_sdr[cmd_sdr.index("-c:a") + 1] == "aac"

    hdr_probe = {
        "format": {"format_name": "matroska,webm", "duration": "20.0"},
        "streams": [
            {
                "codec_type": "video",
                "codec_name": "vp9",
                "pix_fmt": "yuv420p10le",
                "color_primaries": "bt2020",
                "color_transfer": "smpte2084",
                "color_space": "bt2020nc",
                "side_data_list": [],
            },
            {"codec_type": "audio", "codec_name": "opus"},
        ],
    }
    hdr_built = build_hevc_ffmpeg_command(
        Path("in.webm"),
        Path("out.mp4"),
        hdr_probe,
        avoid_video_transcode=True,
        prefer_fast_h264_on_fallback=True,
    )
    assert hdr_built is not None
    cmd_hdr, mode_hdr = hdr_built
    assert mode_hdr == "transcode"
    assert cmd_hdr[cmd_hdr.index("-c:v") + 1] == "libx265"
    assert cmd_hdr[cmd_hdr.index("-tag:v") + 1] == "hvc1"


def test_ensure_apple_hevc_transcodes_unsupported_vp9_even_when_force_hevc_false(monkeypatch, tmp_path):
    from biliparser.uploader import video_postprocess as vp

    src = tmp_path / "vp9.webm"
    src.write_bytes(b"fake webm")
    monkeypatch.delenv("FORCE_HEVC_TRANSCODE", raising=False)
    monkeypatch.setattr(
        vp,
        "probe_media",
        lambda _p: {
            "format": {"format_name": "matroska,webm", "duration": "12.0"},
            "streams": [
                {"codec_type": "video", "codec_name": "vp9", "pix_fmt": "yuv420p"},
                {"codec_type": "audio", "codec_name": "opus"},
            ],
        },
    )

    recorded = []

    def fake_run(cmd, **kwargs):
        recorded.append((cmd, kwargs.get("mode")))
        Path(cmd[-1]).write_bytes(b"transcoded mp4")

    monkeypatch.setattr(vp, "_run_ffmpeg_with_progress", fake_run)

    out = vp.ensure_apple_hevc(src, force_hevc=False)
    assert out == src.with_suffix(".mp4")
    assert len(recorded) == 1
    assert recorded[0][1] == "transcode"
    assert recorded[0][0][recorded[0][0].index("-c:v") + 1] == "libx264"
