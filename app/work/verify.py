"""Is this output good enough to replace the original with?

The answer has to be "no" by default. Every check below is written so that
missing information fails rather than passes: an unreadable output, a VMAF pass
that could not run, a duration we could not measure. The cost of a false "no"
is one wasted encode. The cost of a false "yes" is a file the user cannot get
back, because the next step deletes the original.

Two gates, in order:

1. **Structural.** Does the file open, is it the length it should be, does it
   still have video and audio, is it actually smaller. These are cheap and
   catch the failures that actually happen -- a truncated encode from a full
   disk, a dropped audio track from a bad map, an "encode" that grew.
2. **Perceptual.** Sampled VMAF against the source. Expensive, so it runs only
   after the structural checks pass, and not at all for a remux, where the
   video stream is copied bit for bit and there is nothing to score.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from app.scan import probe as probe_module
from app.scan.probe import MediaInfo, ProbeError, probe
from app.work import vmaf

# A container rewrite shifts duration by a frame or two; a truncated encode
# shifts it by minutes. Allow the larger of half a percent and one second.
DURATION_TOLERANCE_PCT = 0.005
DURATION_TOLERANCE_MIN_S = 1.0

# An output at or above this fraction of the source did not earn its CPU.
MAX_ACCEPTABLE_SIZE_RATIO = 0.98

# A frame scoring below this is not a weak encode but two different pictures
# compared: the sign of a sample paired one frame off. See check_quality.
MISPAIRED_FRAME_VMAF = 40.0


@dataclass
class Verification:
    ok: bool = False
    failures: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    vmaf_mean: float | None = None
    vmaf_min: float | None = None
    vmaf_p1: float | None = None
    samples: list[float] = field(default_factory=list)
    out_info: MediaInfo | None = None

    def fail(self, reason: str) -> "Verification":
        self.failures.append(reason)
        self.ok = False
        return self

    @property
    def summary(self) -> str:
        if self.ok:
            score = f", VMAF {self.vmaf_mean:.1f}" if self.vmaf_mean is not None else ""
            return f"verified{score}"
        return "; ".join(self.failures) or "failed"


def _picture_end(info: MediaInfo, ffprobe: str) -> float | None:
    """One file's picture length: the tag if it has one, else the packets."""
    if info.v_duration_s:
        return info.v_duration_s
    return probe_module.measure_picture_end(
        info.path, ffprobe, hint_s=info.duration_s
    )


def _paired_durations(
    source: MediaInfo, output: MediaInfo, ffprobe: str
) -> tuple[float, float, str]:
    """Two lengths measured the same way, and the name of the clock used.

    Never mixes a picture length with a container length: if either side cannot
    give up its picture, both fall back to the container, which is the older and
    blunter comparison but at least an honest one.
    """
    source_picture = _picture_end(source, ffprobe)
    output_picture = _picture_end(output, ffprobe)
    if source_picture and output_picture:
        return source_picture, output_picture, "picture"
    return source.duration_s, output.duration_s, "container"


def check_structure(
    source: MediaInfo,
    output: Path,
    *,
    ffprobe: str,
    expect_codec: str | None = "hevc",
    expect_height: int | None = None,
    expect_audio_tracks: int | None = None,
) -> Verification:
    result = Verification()

    if not output.exists():
        return result.fail("output file does not exist")
    if output.stat().st_size == 0:
        return result.fail("output file is empty")

    try:
        info = probe(output, ffprobe)
    except ProbeError as exc:
        return result.fail(f"output will not probe: {exc}")
    result.out_info = info

    if not info.v_codec:
        return result.fail("output has no video stream")
    if expect_codec and info.v_codec != expect_codec:
        result.fail(f"output video is {info.v_codec}, expected {expect_codec}")

    # Compare picture with picture, not container with container. A container's
    # duration is its longest stream, so dropping a foreign dub that runs past
    # the credits legitimately shortens the output by exactly that overhang --
    # and the file is perfect. Six sound remuxes were refused as "truncated" for
    # this in the 2026-09 tier (38-270s of Italian, Russian, German or Polish
    # audio hanging off the end of a Bluray rip), 2.8% of everything attempted.
    #
    # Getting the two lengths from different places is the same bug wearing a
    # different hat, and it took a seventh file to see it: a source Bluray rip
    # usually carries no DURATION tag on its video stream, while the file ffmpeg
    # writes always does. Falling back per side then measured the output's
    # picture against the source's *container* -- two clocks again. Pride (2014)
    # died on a 58.3s gap that was its own AC3 track playing over the credits,
    # present and identical in both files.
    #
    # So resolve both sides the same way: the tag if it is there, the packets if
    # it is not, and only the container if neither side can do better.
    reference, measured, clock = _paired_durations(source, info, ffprobe)
    tolerance = max(DURATION_TOLERANCE_MIN_S, reference * DURATION_TOLERANCE_PCT)
    if reference > 0:
        if measured <= 0:
            result.fail("output duration could not be read")
        elif abs(measured - reference) > tolerance:
            result.fail(
                f"output is {measured:.1f}s against the source's "
                f"{reference:.1f}s ({clock}) -- truncated or wrongly muxed"
            )

    if expect_height and info.v_height and abs(info.v_height - expect_height) > 8:
        result.fail(f"output is {info.v_height} rows, expected {expect_height}")

    # A file that lost its audio plays silently and looks fine in a thumbnail.
    if source.audio and not info.audio:
        result.fail("output has no audio at all but the source did")
    elif expect_audio_tracks is not None and len(info.audio) != expect_audio_tracks:
        result.fail(
            f"output has {len(info.audio)} audio track(s), expected "
            f"{expect_audio_tracks}"
        )

    if source.size_bytes:
        ratio = info.size_bytes / source.size_bytes
        if ratio >= MAX_ACCEPTABLE_SIZE_RATIO:
            result.fail(
                f"output is {ratio * 100:.0f}% of the source; the encode did not "
                f"earn its time"
            )

    result.ok = not result.failures
    return result


def check_quality(
    source_path: Path,
    output: Path,
    *,
    source: MediaInfo,
    config,
    target_vmaf: float,
    work_dir: Path,
    target_height: int | None = None,
    threads: int = 2,
    progress=None,
) -> Verification:
    """Sampled VMAF. Every sample must clear the bar, not just the average.

    Scoring the mean of the means would let one badly handled scene hide behind
    two easy ones, and the badly handled scene is the whole reason to check.

    A sample that misses with near-zero frames in it is scored again with the
    output shifted one frame each way, and the best pairing counts. That shape
    is a pairing fault, not an encode fault: some sources carry two frames on
    one timestamp, the encoder re-times them evenly, and from there on every
    output frame is scored against its neighbour. Mushoku Tensei S02E19 scored
    44.2 at 12m that way; shifted one frame its PSNR went from 34 dB to 43 dB.
    A real encode fault scores just as badly shifted, so it still fails.
    """
    result = Verification()
    floor = target_vmaf - config.quality.vmaf_fail_margin

    offsets = vmaf.sample_offsets(
        source.duration_s,
        config.quality.vmaf_sample_count,
        config.quality.vmaf_sample_seconds,
    )
    if not offsets:
        return result.fail("could not choose VMAF sample points (unknown duration)")

    means: list[float] = []
    for offset in offsets:
        if progress:
            progress(f"      VMAF sample at {offset / 60:.0f}m ...")
        def measure(shift_s: float = 0.0) -> vmaf.VmafScore:
            return vmaf.score(
                output, source_path,
                ffmpeg=config.vmaf_ffmpeg,
                work_dir=work_dir,
                score_height=target_height,
                threads=threads,
                start_s=offset,
                duration_s=float(config.quality.vmaf_sample_seconds),
                # Both legs on one cadence, or framesync mispairs ~3 frames in
                # 24 and the samples come back tens of points low. See
                # build_vmaf_command.
                fps=source.v_fps,
                distorted_shift_s=shift_s,
            )

        score = measure()
        if not score.ok:
            # Could not measure means could not verify. Never a pass.
            return result.fail(f"VMAF could not be measured: {score.error}")

        if (score.mean < floor and score.min is not None
                and score.min < MISPAIRED_FRAME_VMAF and source.v_fps):
            best_shift = 0
            for frames in (1, -1):
                if progress:
                    progress(f"      re-pairing the {offset / 60:.0f}m sample, {frames:+d} frame ...")
                shifted = measure(frames / source.v_fps)
                if shifted.ok and shifted.mean > score.mean:
                    score, best_shift = shifted, frames
                if score.mean >= floor:
                    break
            if best_shift:
                result.warnings.append(
                    f"the {offset / 60:.0f}m sample only lines up shifted "
                    f"{best_shift:+d} frame (the source has irregular timestamps)"
                )

        means.append(score.mean)
        result.samples.append(round(score.mean, 2))
        if result.vmaf_min is None or (score.min is not None and score.min < result.vmaf_min):
            result.vmaf_min = score.min
        if score.p1 is not None and (result.vmaf_p1 is None or score.p1 < result.vmaf_p1):
            result.vmaf_p1 = score.p1

        if score.mean < floor:
            result.fail(
                f"VMAF {score.mean:.1f} at {offset / 60:.0f}m is below the "
                f"{floor:.1f} floor (target {target_vmaf:.0f})"
            )

    result.vmaf_mean = sum(means) / len(means)
    result.ok = not result.failures
    return result


def merge(structure: Verification, quality: Verification | None) -> Verification:
    """One verdict from both gates."""
    if quality is None:
        return structure
    return Verification(
        ok=structure.ok and quality.ok,
        failures=structure.failures + quality.failures,
        warnings=structure.warnings + quality.warnings,
        vmaf_mean=quality.vmaf_mean,
        vmaf_min=quality.vmaf_min,
        vmaf_p1=quality.vmaf_p1,
        samples=quality.samples,
        out_info=structure.out_info,
    )
