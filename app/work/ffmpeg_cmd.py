"""FFmpeg command construction, shared by the benchmark and the real worker.

Kept separate from the worker so Phase 0 can exercise exactly the command shapes
that Phase 3 will run in production -- a benchmark that measures a different
command than the one we ship is worse than no benchmark.
"""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from math import floor
from pathlib import Path

# Quality knob per encoder. Lower value = higher quality for all three.
QUALITY_FLAG = {
    "hevc_vaapi": "qp",
    "h264_vaapi": "qp",
    "hevc_qsv": "global_quality",
    "libx265": "crf",
    "libx264": "crf",
}


@dataclass
class VideoSpec:
    encoder: str                    # hevc_vaapi | hevc_qsv | libx265
    quality: float                  # qp / global_quality / crf
    target_height: int | None = None  # set to downscale (e.g. 1080)
    preset: str = "slow"            # software encoders only
    bit_depth: int = 8              # software encoders only
    hw_decode: bool = True          # full hardware pipeline where possible


def _is_vaapi(encoder: str) -> bool:
    return encoder.endswith("_vaapi")


def _is_qsv(encoder: str) -> bool:
    return encoder.endswith("_qsv")


def is_hardware(encoder: str) -> bool:
    return _is_vaapi(encoder) or _is_qsv(encoder)


def _scale_expr(kind: str, target_height: int) -> str:
    """Even-width preserving scale. -2 keeps the aspect and forces divisibility
    by 2, which every HEVC encoder requires. There is no VAAPI kind: VAAPI
    encodes scale in software (see build_video_args)."""
    if kind == "qsv":
        return f"scale_qsv=w=-2:h={target_height}"
    return f"scale=-2:{target_height}:flags=lanczos"


def build_video_args(spec: VideoSpec, vaapi_device: Path | str) -> tuple[list[str], list[str]]:
    """Return (input_prefix_args, output_args) for a video encode.

    Split in two because hardware init flags must appear before -i while the
    codec flags must appear after it.
    """
    device = str(vaapi_device)

    if _is_vaapi(spec.encoder):
        pre = ["-init_hw_device", f"vaapi=va:{device}", "-filter_hw_device", "va"]
        if spec.target_height:
            # Downscale on the CPU, encode on the GPU. scale_vaapi on this
            # iHD driver softens the picture and shifts its colour, and its
            # mode=hq and out_color_* options are silently ignored: on a 4K
            # anime clip at qp 23 it cost 6.7 VMAF against a lanczos scale
            # feeding the same encoder (83.0 vs 89.7), and the softened frames
            # compressed 6% worse as well. Decode in software too, whatever
            # hw_decode says: reading 4K surfaces back out of the GPU for the
            # scaler is the slow part, not the scaler. Measured on 5s of 4K
            # with the box busy: hardware decode then lanczos 1.0 fps (any
            # scaler, any thread count), software decode then lanczos 3.5 fps,
            # the old all-GPU path 5.5 fps. Only 4K SDR takes this path, so
            # the CPU cost is paid on a handful of files.
            vf = ",".join([_scale_expr("sw", spec.target_height), "format=nv12", "hwupload"])
        elif spec.hw_decode:
            # Decode straight into VAAPI surfaces: no round trip through system
            # RAM, which matters a lot on a 4GB box with slow memory.
            pre += ["-hwaccel", "vaapi", "-hwaccel_output_format", "vaapi"]
            vf = None
        else:
            vf = "format=nv12,hwupload"

        out = ["-c:v", spec.encoder, "-rc_mode", "CQP", "-qp", str(int(spec.quality))]
        if vf:
            out = ["-vf", vf] + out
        return pre, out

    if _is_qsv(spec.encoder):
        pre = ["-init_hw_device", f"qsv=hw:{device}", "-filter_hw_device", "hw"]
        if spec.hw_decode:
            pre += ["-hwaccel", "qsv", "-hwaccel_output_format", "qsv"]
            chain = []
            if spec.target_height:
                chain.append(_scale_expr("qsv", spec.target_height))
            vf = ",".join(chain) if chain else None
        else:
            chain = ["hwupload=extra_hw_frames=64", "format=qsv"]
            if spec.target_height:
                chain.append(_scale_expr("qsv", spec.target_height))
            vf = ",".join(chain)

        out = [
            "-c:v", spec.encoder,
            "-global_quality", str(int(spec.quality)),
            # Lookahead needs encoder memory we do not have to spare, and
            # Apollo Lake gains little from it.
            "-look_ahead", "0",
        ]
        if vf:
            out = ["-vf", vf] + out
        return pre, out

    # Software.
    pix_fmt = "yuv420p10le" if spec.bit_depth > 8 else "yuv420p"
    out = [
        "-c:v", spec.encoder,
        "-preset", spec.preset,
        "-crf", str(spec.quality),
        "-pix_fmt", pix_fmt,
    ]
    if spec.target_height:
        out = ["-vf", _scale_expr("sw", spec.target_height)] + out
    return [], out


def build_encode_command(
    *,
    ffmpeg: str,
    source: Path | str,
    dest: Path | str,
    spec: VideoSpec,
    vaapi_device: Path | str,
    audio_args: list[str] | None = None,
    extra_input_args: list[str] | None = None,
    threads: int | None = None,
) -> list[str]:
    pre, video_out = build_video_args(spec, vaapi_device)

    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-y"]
    cmd += pre
    cmd += extra_input_args or []
    cmd += ["-i", str(source)]
    cmd += ["-map", "0:v:0"]
    cmd += video_out

    if audio_args is None:
        cmd += ["-an", "-sn"]
    else:
        cmd += audio_args

    if threads is not None and not is_hardware(spec.encoder):
        cmd += ["-threads", str(threads)]

    # Preserve chapters and file-level metadata across the re-encode.
    cmd += ["-map_metadata", "0", "-map_chapters", "0"]
    cmd += [str(dest)]
    return cmd


def build_remux_command(
    *,
    ffmpeg: str,
    source: Path | str,
    dest: Path | str,
    audio_args: list[str],
) -> list[str]:
    """Rewrite the container without touching the video.

    The video stream is copied bit for bit, so there is no quality question to
    answer afterwards and no VMAF pass to run. All the saving comes from the
    tracks that are not mapped.
    """
    return [
        ffmpeg, "-hide_banner", "-nostdin", "-y",
        "-i", str(source),
        "-map", "0:v:0", "-c:v", "copy",
        *audio_args,
        "-map_metadata", "0", "-map_chapters", "0",
        str(dest),
    ]


def build_vmaf_command(
    *,
    ffmpeg: str,
    distorted: Path | str,
    reference: Path | str,
    log_path: Path | str,
    threads: int = 2,
    score_height: int | None = None,
    start_s: float | None = None,
    duration_s: float | None = None,
    fps: str | float | None = None,
    distorted_shift_s: float = 0.0,
) -> list[str]:
    """Score `distorted` against `reference`.

    When the encode downscaled, pass the output height as `score_height`: the
    reference is scaled down to it with lanczos and the two are compared at
    the output's own resolution. Upscaling the output back to 4K instead, which
    this did until 2026-10, asks the default model -- trained for 1080p
    viewing -- to judge a 4K frame, and charges the encode for the scoring
    upscale: a perfect downscale with no encode at all scored only 96.7 that
    way. The question is whether the encode kept what a 1080p file can hold.

    `fps` forces both legs to one frame rate before they meet libvmaf, and
    must be passed whenever a real score matters. Matroska stores timestamps in
    milliseconds, so 1/23.976s is written as the repeating pattern 42, 42, 41 --
    and an encode re-derives that phase independently of its source. The two
    drift apart, libvmaf's framesync pairs the wrong frames roughly three times
    in every twenty-four, and those frames score near zero however good the
    encode is. Measured on one movie clip: mean 90.6 with min 0.0 unforced,
    against mean 98.2 with min 93.4 forced. Every number this project produced
    before 2026-09-05 is understated for that reason.

    Each leg is zeroed on its first frame *before* `fps`, and the seek lands
    midway between two frames. `fps` rounds to the nearest slot, so a sample
    starting half a frame off the grid let a 1 ms wobble drop a frame from one
    leg and not the other; a seek landing on a frame let the wobble decide
    which leg kept it. Trigun Stampede S01E06 scored 72.7 that way, and 93.9
    with its frames paired correctly.

    `start_s` and `duration_s` score one segment instead of the whole file,
    which is how verification works in production: three 20-second samples of a
    45-minute episode answer the question in a minute rather than an hour. The
    seek goes before each -i so ffmpeg seeks rather than decoding and
    discarding, and both inputs get the same seek so the streams stay aligned.

    `distorted_shift_s` moves the distorted seek alone, to re-pair a source
    whose timestamps the encode did not keep: a source with two frames on one
    timestamp is re-timed evenly by the encoder, and from that point on every
    output frame sits one slot from its source frame. See check_quality.
    """
    scale = ""
    if score_height:
        scale = f"scale=-2:{score_height}:flags=lanczos,"
    rate = f"fps={fps}," if fps else ""

    # log_path goes through two levels of parsing (filtergraph, then filter
    # args), so any directory separator or drive colon in it is a minefield.
    # Pass a bare filename and run ffmpeg with cwd set to the log's directory
    # instead -- that works identically on Linux and Windows.
    graph = (
        f"[0:v]setpts=PTS-STARTPTS,{rate}format=yuv420p[dist];"
        f"[1:v]{scale}setpts=PTS-STARTPTS,{rate}format=yuv420p[ref];"
        f"[dist][ref]libvmaf=log_fmt=json:log_path={_escape_filter_path(log_path)}"
        f":n_threads={threads}"
    )

    def seek(start: float | None) -> list[str]:
        args: list[str] = []
        if start is not None:
            args += ["-ss", f"{start:.3f}"]
        if duration_s is not None:
            args += ["-t", f"{duration_s:.3f}"]
        return args

    if fps and start_s:
        frame_rate = Fraction(str(fps))
        start_s = float((floor(start_s * frame_rate) + Fraction(1, 2)) / frame_rate)

    distorted_start = start_s
    if distorted_shift_s:
        distorted_start = max(0.0, (start_s or 0.0) + distorted_shift_s)

    return [
        ffmpeg, "-hide_banner", "-nostdin",
        *seek(distorted_start), "-i", str(distorted),
        *seek(start_s), "-i", str(reference),
        "-lavfi", graph,
        "-f", "null", "-",
    ]


def _escape_filter_path(path: Path | str) -> str:
    """Filtergraph arguments treat : and \\ specially."""
    text = str(path).replace("\\", "/")
    return text.replace(":", "\\:")
