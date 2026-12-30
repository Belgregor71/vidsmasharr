"""FFmpeg command construction tests.

These lock in details that are easy to break silently and expensive to discover
on a NAS three weeks into a run.
"""

from fractions import Fraction

import pytest

from app.work.ffmpeg_cmd import (
    VideoSpec, build_encode_command, build_vmaf_command, build_video_args, is_hardware,
)

DEVICE = "/dev/dri/renderD128"


def _cmd(spec: VideoSpec, **kwargs) -> list[str]:
    return build_encode_command(
        ffmpeg="ffmpeg", source="/m/in.mkv", dest="/s/out.mkv",
        spec=spec, vaapi_device=DEVICE, **kwargs
    )


def test_hardware_init_flags_come_before_the_input():
    cmd = _cmd(VideoSpec("hevc_vaapi", 24))
    assert cmd.index("-init_hw_device") < cmd.index("-i")
    assert cmd.index("-filter_hw_device") < cmd.index("-i")


def test_codec_flags_come_after_the_input():
    cmd = _cmd(VideoSpec("hevc_vaapi", 24))
    assert cmd.index("-c:v") > cmd.index("-i")


def test_vaapi_uses_integer_qp_under_cqp():
    cmd = _cmd(VideoSpec("hevc_vaapi", 24.7))
    assert "-rc_mode" in cmd and cmd[cmd.index("-rc_mode") + 1] == "CQP"
    # -qp will not accept a float.
    assert cmd[cmd.index("-qp") + 1] == "24"


def test_qsv_uses_global_quality_and_no_lookahead():
    cmd = _cmd(VideoSpec("hevc_qsv", 24))
    assert cmd[cmd.index("-global_quality") + 1] == "24"
    assert cmd[cmd.index("-look_ahead") + 1] == "0"


def test_vaapi_downscale_scales_in_software_before_the_upload():
    # scale_vaapi softens and colour-shifts on this driver and ignores mode=hq:
    # 83.0 VMAF against 89.7 for lanczos feeding the same encoder.
    cmd = _cmd(VideoSpec("hevc_vaapi", 26, target_height=1080))
    vf = cmd[cmd.index("-vf") + 1]
    assert "scale_vaapi" not in vf
    # -2 keeps the aspect ratio and guarantees an even width.
    assert vf.index("scale=-2:1080:flags=lanczos") < vf.index("hwupload")


def test_vaapi_downscale_decodes_in_software_even_when_hw_decode_is_on():
    # Reading 4K surfaces back out of the GPU for the scaler ran at 1.0 fps;
    # decoding in software ran at 3.5.
    on = _cmd(VideoSpec("hevc_vaapi", 26, target_height=1080, hw_decode=True))
    off = _cmd(VideoSpec("hevc_vaapi", 26, target_height=1080, hw_decode=False))
    assert on == off
    assert "-hwaccel" not in on


def test_vaapi_without_a_downscale_has_no_scaler():
    pre, out = build_video_args(VideoSpec("hevc_vaapi", 24, hw_decode=True), DEVICE)
    assert "-vf" not in out


def test_software_downscale_uses_a_software_scaler():
    cmd = _cmd(VideoSpec("libx265", 20, target_height=1080))
    assert "scale=-2:1080" in cmd[cmd.index("-vf") + 1]


def test_x265_ten_bit_selects_a_ten_bit_pixel_format():
    cmd = _cmd(VideoSpec("libx265", 20, bit_depth=10))
    assert cmd[cmd.index("-pix_fmt") + 1] == "yuv420p10le"


def test_x265_eight_bit_selects_eight_bit():
    cmd = _cmd(VideoSpec("libx265", 20, bit_depth=8))
    assert cmd[cmd.index("-pix_fmt") + 1] == "yuv420p"


def test_thread_cap_applies_to_software_only():
    # Capping threads on a hardware encode does nothing useful; the throttle for
    # hardware is the scheduler, not -threads.
    assert "-threads" in _cmd(VideoSpec("libx265", 20), threads=2)
    assert "-threads" not in _cmd(VideoSpec("hevc_vaapi", 24), threads=2)


def test_chapters_and_metadata_are_preserved():
    cmd = _cmd(VideoSpec("hevc_vaapi", 24))
    assert cmd[cmd.index("-map_metadata") + 1] == "0"
    assert cmd[cmd.index("-map_chapters") + 1] == "0"


def test_audio_is_dropped_only_when_no_audio_args_given():
    assert "-an" in _cmd(VideoSpec("hevc_vaapi", 24))
    custom = _cmd(VideoSpec("hevc_vaapi", 24), audio_args=["-c:a", "copy"])
    assert "-an" not in custom and "copy" in custom


def test_is_hardware_classification():
    assert is_hardware("hevc_vaapi")
    assert is_hardware("hevc_qsv")
    assert not is_hardware("libx265")


def test_vaapi_hw_decode_requests_vaapi_output_format():
    pre, _ = build_video_args(VideoSpec("hevc_vaapi", 24, hw_decode=True), DEVICE)
    assert "-hwaccel" in pre and pre[pre.index("-hwaccel_output_format") + 1] == "vaapi"


def test_vaapi_software_decode_uploads_frames_explicitly():
    _, out = build_video_args(VideoSpec("hevc_vaapi", 24, hw_decode=False), DEVICE)
    vf = out[out.index("-vf") + 1]
    assert "hwupload" in vf and "format=nv12" in vf


def test_vmaf_log_path_stays_a_bare_filename():
    # log_path is parsed twice (filtergraph, then filter args), so a directory
    # separator or a drive colon in it breaks the graph. The runner passes a
    # bare name and sets cwd instead.
    cmd = build_vmaf_command(
        ffmpeg="ffmpeg", distorted="/s/out.mkv", reference="/s/ref.mkv",
        log_path="vmaf_abc.json",
    )
    graph = cmd[cmd.index("-lavfi") + 1]
    assert "log_path=vmaf_abc.json" in graph
    assert "/" not in graph.split("log_path=")[1]


def test_vmaf_scores_a_downscale_at_the_output_height():
    # The reference comes down to the output's size; upscaling the output to
    # 4K instead cost a perfect downscale 3 points before any encode.
    cmd = build_vmaf_command(
        ffmpeg="ffmpeg", distorted="/s/out.mkv", reference="/s/ref.mkv",
        log_path="v.json", score_height=1080,
    )
    dist, ref = cmd[cmd.index("-lavfi") + 1].split(";")[:2]
    assert "scale=" not in dist
    assert ref.startswith("[1:v]scale=-2:1080:flags=lanczos")


def test_vmaf_omits_scaling_when_resolution_is_unchanged():
    cmd = build_vmaf_command(
        ffmpeg="ffmpeg", distorted="/s/out.mkv", reference="/s/ref.mkv",
        log_path="v.json",
    )
    graph = cmd[cmd.index("-lavfi") + 1]
    assert "scale=" not in graph


def test_vmaf_forces_one_frame_rate_on_both_legs():
    # Matroska rounds timestamps to milliseconds, so 1/23.976s alternates
    # 42, 42, 41 -- and an encode re-derives that phase independently of its
    # source. Without a common cadence libvmaf's framesync pairs the wrong
    # frames about three times in twenty-four, and those score near zero
    # however good the encode is. Measured: mean 90.6 / min 0.0 unforced
    # against mean 98.2 / min 93.4 forced, on the same file.
    cmd = build_vmaf_command(
        ffmpeg="ffmpeg", distorted="/s/out.mkv", reference="/s/ref.mkv",
        log_path="v.json", fps=23.976023976023978,
    )
    graph = cmd[cmd.index("-lavfi") + 1]
    dist, ref = graph.split(";")[0], graph.split(";")[1]
    assert "fps=23.976023976023978," in dist
    assert "fps=23.976023976023978," in ref


def test_vmaf_omits_the_frame_rate_filter_when_none_is_known():
    cmd = build_vmaf_command(
        ffmpeg="ffmpeg", distorted="/s/out.mkv", reference="/s/ref.mkv",
        log_path="v.json",
    )
    assert "fps=" not in cmd[cmd.index("-lavfi") + 1]


def test_vmaf_scales_the_reference_before_forcing_the_rate():
    # Order matters: scale is a reference-only concern, the rate applies to
    # both, and format must be last so libvmaf sees a plain planar frame.
    cmd = build_vmaf_command(
        ffmpeg="ffmpeg", distorted="/s/out.mkv", reference="/s/ref.mkv",
        log_path="v.json", score_height=1080, fps="24000/1001",
    )
    ref = cmd[cmd.index("-lavfi") + 1].split(";")[1]
    assert ref.index("scale=") < ref.index("fps=") < ref.index("format=")


def _seeks(cmd: list[str]) -> list[str]:
    return [cmd[i + 1] for i, arg in enumerate(cmd) if arg == "-ss"]


def test_vmaf_shift_moves_only_the_distorted_seek():
    cmd = build_vmaf_command(
        ffmpeg="ffmpeg", distorted="/s/out.mkv", reference="/s/ref.mkv",
        log_path="v.json", start_s=700.0, duration_s=20.0,
        distorted_shift_s=1001 / 24000,
    )
    assert _seeks(cmd) == ["700.042", "700.000"]
    # Both legs still score the same length.
    assert [cmd[i + 1] for i, a in enumerate(cmd) if a == "-t"] == ["20.000", "20.000"]


def test_vmaf_shift_never_seeks_before_the_start():
    cmd = build_vmaf_command(
        ffmpeg="ffmpeg", distorted="/s/out.mkv", reference="/s/ref.mkv",
        log_path="v.json", start_s=0.0, distorted_shift_s=-0.042,
    )
    assert _seeks(cmd) == ["0.000", "0.000"]


def test_vmaf_without_a_shift_seeks_both_legs_alike():
    cmd = build_vmaf_command(
        ffmpeg="ffmpeg", distorted="/s/out.mkv", reference="/s/ref.mkv",
        log_path="v.json", start_s=700.0,
    )
    assert _seeks(cmd) == ["700.000", "700.000"]


@pytest.mark.parametrize("fps", [24000 / 1001, "24000/1001", 25.0])
@pytest.mark.parametrize("start_s", [328.0, 700.0, 707.52, 1072.0])
def test_vmaf_seeks_midway_between_frames(fps, start_s):
    # On a frame, a 1 ms timestamp wobble decides which leg keeps it.
    cmd = build_vmaf_command(
        ffmpeg="ffmpeg", distorted="/s/out.mkv", reference="/s/ref.mkv",
        log_path="v.json", start_s=start_s, fps=fps,
    )
    seeks = _seeks(cmd)
    assert seeks[0] == seeks[1]
    rate = float(Fraction(str(fps)))
    assert float(seeks[0]) * rate % 1 == pytest.approx(0.5, abs=0.02)
    assert abs(float(seeks[0]) - start_s) <= 0.5 / rate + 0.001


def test_vmaf_zeroes_each_leg_before_forcing_the_rate():
    # The other way round, fps rounds a half-frame phase and drops different
    # frames from each leg: good encodes then score 0.0 on some frames.
    cmd = build_vmaf_command(
        ffmpeg="ffmpeg", distorted="/s/out.mkv", reference="/s/ref.mkv",
        log_path="v.json", fps="24000/1001",
    )
    for leg in cmd[cmd.index("-lavfi") + 1].split(";")[:2]:
        assert leg.index("setpts=") < leg.index("fps=")
