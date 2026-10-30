import sys
import time
from datetime import datetime
from pathlib import Path

import pytest

from app.config import Config
from app.db import Database
from app.scan.probe import AudioTrack, MediaInfo, SubtitleTrack
from app.work import schedule, streams, swap, verify, vmaf, worker

GB = 1024**3
MB = 1024**2


@pytest.fixture
def db(tmp_path):
    return Database(tmp_path / "work.db")


@pytest.fixture
def config(tmp_path):
    config = Config(config_dir=tmp_path, scratch_dir=tmp_path / "scratch")
    config.safety.min_free_bytes = 0
    return config


def audio(index=1, codec="eac3", channels=6, language="eng", bitrate=640_000,
          forced=False, commentary=False):
    return AudioTrack(
        index=index, codec=codec, profile=None, channels=channels,
        language=language, title=None, bitrate=bitrate, is_default=index == 1,
        is_forced=forced, is_commentary=commentary,
    )


def subtitle(index=5, codec="subrip", language="eng", forced=False):
    return SubtitleTrack(
        index=index, codec=codec, language=language, title=None,
        is_default=False, is_forced=forced, is_sdh=False,
    )


def fake_info(**kwargs) -> MediaInfo:
    defaults = dict(
        path="/media/tv/a.mkv", size_bytes=3 * GB, container="matroska,webm",
        duration_s=2700.0, bitrate=9_000_000, v_codec="h264", v_profile="High",
        v_bit_depth=8, v_width=1920, v_height=1080, v_bitrate=8_000_000,
        v_fps=24.0, pix_fmt="yuv420p", color_transfer="bt709",
        color_primaries="bt709", hdr_type="sdr",
        audio=[audio()], subs=[],
    )
    defaults.update(kwargs)
    return MediaInfo(**defaults)


# ------------------------------------------------------------------- schedule


class TestWindow:
    def test_night_window_wraps_past_midnight(self, config):
        cfg = config.schedule  # 23:00 -> 07:00
        assert schedule.is_night(datetime(2026, 8, 28, 23, 30), cfg)
        assert schedule.is_night(datetime(2026, 8, 28, 2, 0), cfg)
        assert schedule.is_night(datetime(2026, 8, 28, 6, 59), cfg)
        assert not schedule.is_night(datetime(2026, 8, 28, 7, 0), cfg)
        assert not schedule.is_night(datetime(2026, 8, 28, 19, 0), cfg)

    def test_a_same_day_window_does_not_wrap(self, config):
        config.schedule.night_start = "01:00"
        config.schedule.night_end = "05:00"
        assert schedule.is_night(datetime(2026, 8, 28, 3, 0), config.schedule)
        assert not schedule.is_night(datetime(2026, 8, 28, 23, 0), config.schedule)

    def test_daytime_is_throttled_not_stopped(self, config):
        window = schedule.window_for(datetime(2026, 8, 28, 14, 0), config.schedule)
        assert window.working
        assert window.threads == config.schedule.day_threads
        assert window.nice == config.schedule.day_nice

    def test_daytime_can_be_turned_off_entirely(self, config):
        config.schedule.day_enabled = False
        window = schedule.window_for(datetime(2026, 8, 28, 14, 0), config.schedule)
        assert not window.working

    def test_night_runs_at_full_width(self, config):
        window = schedule.window_for(datetime(2026, 8, 28, 1, 0), config.schedule)
        assert window.threads == config.schedule.night_threads
        assert window.nice == 0


class TestStreamingPause:
    def test_an_active_stream_pauses_work(self, config, monkeypatch):
        monkeypatch.setattr(schedule, "tautulli_streams", lambda c: 2)
        paused, reason = schedule.someone_is_watching(config)
        assert paused
        assert "2 active stream" in reason

    def test_nobody_watching_lets_work_continue(self, config, monkeypatch):
        monkeypatch.setattr(schedule, "tautulli_streams", lambda c: 0)
        paused, _ = schedule.someone_is_watching(config)
        assert not paused

    def test_plex_is_the_fallback_when_tautulli_cannot_answer(self, config, monkeypatch):
        monkeypatch.setattr(schedule, "tautulli_streams", lambda c: None)
        monkeypatch.setattr(schedule, "plex_streams", lambda c: 1)
        paused, reason = schedule.someone_is_watching(config)
        assert paused
        assert "Plex" in reason

    def test_being_unable_to_ask_pauses_rather_than_assumes(self, config, monkeypatch):
        """One video engine. Guessing wrong makes someone's film stutter."""
        config.plex.enabled = True
        config.plex.token = "x"
        monkeypatch.setattr(schedule, "tautulli_streams", lambda c: None)
        monkeypatch.setattr(schedule, "plex_streams", lambda c: None)
        paused, reason = schedule.someone_is_watching(config)
        assert paused
        assert "pausing to be safe" in reason

    def test_nothing_configured_does_not_block_work_forever(self, config, monkeypatch):
        monkeypatch.setattr(schedule, "tautulli_streams", lambda c: None)
        monkeypatch.setattr(schedule, "plex_streams", lambda c: None)
        paused, _ = schedule.someone_is_watching(config)
        assert not paused

    def test_pausing_can_be_disabled(self, config, monkeypatch):
        config.schedule.pause_when_streaming = False
        monkeypatch.setattr(schedule, "tautulli_streams", lambda c: 5)
        paused, _ = schedule.someone_is_watching(config)
        assert not paused


# ---------------------------------------------------------------------- swap


class TestInstall:
    def test_nothing_is_installed_while_deletion_is_off(self, tmp_path):
        original = tmp_path / "show.mkv"
        original.write_bytes(b"original")
        output = tmp_path / "scratch" / "show.mkv"
        output.parent.mkdir()
        output.write_bytes(b"new")

        result = swap.install(output, original, delete_original=False)

        assert result.ok
        assert not result.original_deleted
        assert original.read_bytes() == b"original"
        assert output.exists()

    def test_same_extension_is_replaced_in_place(self, tmp_path):
        original = tmp_path / "show.mkv"
        original.write_bytes(b"original bytes")
        output = tmp_path / "show-new.mkv"
        output.write_bytes(b"new")

        result = swap.install(output, original, delete_original=True)

        assert result.ok
        assert result.original_deleted
        assert result.final_path == original
        assert original.read_bytes() == b"new"
        assert not output.exists()

    def test_a_different_extension_removes_the_original(self, tmp_path):
        original = tmp_path / "show.avi"
        original.write_bytes(b"old avi")
        output = tmp_path / "show-new.mkv"
        output.write_bytes(b"new mkv")

        result = swap.install(output, original, delete_original=True)

        assert result.ok
        assert result.final_path == tmp_path / "show.mkv"
        assert result.final_path.read_bytes() == b"new mkv"
        assert not original.exists()

    def test_a_short_copy_never_replaces_the_original(self, tmp_path, monkeypatch):
        original = tmp_path / "show.mkv"
        original.write_bytes(b"the original, still needed")
        output = tmp_path / "out.mkv"
        output.write_bytes(b"new content")

        # Simulate the disk filling mid-copy.
        real_copy = swap.shutil.copyfileobj

        def truncated(src, dst, length=0):
            dst.write(src.read(3))

        monkeypatch.setattr(swap.shutil, "copyfileobj", truncated)
        result = swap.install(output, original, delete_original=True)
        monkeypatch.setattr(swap.shutil, "copyfileobj", real_copy)

        assert not result.ok
        assert "short file" in (result.error or "")
        assert original.read_bytes() == b"the original, still needed"
        assert not (tmp_path / ("show.mkv" + swap.TEMP_SUFFIX)).exists()

    def test_no_room_beside_the_original_is_refused(self, tmp_path, monkeypatch):
        original = tmp_path / "show.mkv"
        original.write_bytes(b"original")
        output = tmp_path / "out.mkv"
        output.write_bytes(b"new")
        monkeypatch.setattr(swap, "free_bytes", lambda p: 0)

        result = swap.install(output, original, delete_original=True)

        assert not result.ok
        assert original.exists()

    def test_dry_run_touches_nothing(self, tmp_path):
        original = tmp_path / "show.avi"
        original.write_bytes(b"original")
        output = tmp_path / "out.mkv"
        output.write_bytes(b"new")

        result = swap.install(output, original, delete_original=True, dry_run=True)

        assert result.ok
        assert not result.original_deleted
        assert original.exists()
        assert not (tmp_path / "show.mkv").exists()


class TestReviewCopy:
    def test_a_held_output_is_copied_and_the_scratch_file_stays(self, tmp_path):
        """A copy, not a move: `install_held` installs from the scratch path
        on the job row, and treats a missing file as needing a re-encode."""
        output = tmp_path / "scratch" / "show.mkv"
        output.parent.mkdir()
        output.write_bytes(b"encoded")
        review = tmp_path / "media" / "vidsmasharr-test"

        copy = swap.copy_for_review(output, review)

        assert copy == review / "show.mkv"
        assert copy.read_bytes() == b"encoded"
        assert output.read_bytes() == b"encoded"
        assert not list(review.glob("*" + swap.TEMP_SUFFIX))

    def test_a_missing_output_copies_nothing(self, tmp_path):
        assert swap.copy_for_review(tmp_path / "gone.mkv", tmp_path / "review") is None


class TestQuarantine:
    def test_a_failed_output_is_kept_with_its_reason(self, tmp_path):
        output = tmp_path / "bad.mkv"
        output.write_bytes(b"x")
        held = swap.quarantine(output, tmp_path / "scratch", "VMAF 61.2 below floor")

        assert held is not None
        assert held.exists()
        assert not output.exists()
        assert "VMAF 61.2" in held.with_suffix(held.suffix + ".txt").read_text()

    def test_a_second_failure_does_not_overwrite_the_first(self, tmp_path):
        for _ in range(2):
            output = tmp_path / "bad.mkv"
            output.write_bytes(b"x")
            swap.quarantine(output, tmp_path / "scratch", "reason")

        held = list((tmp_path / "scratch" / "quarantine").glob("bad*.mkv"))
        assert len(held) == 2


# -------------------------------------------------------------------- verify


class TestStructuralChecks:
    def _output(self, tmp_path, size=1 * GB):
        path = tmp_path / "out.mkv"
        path.write_bytes(b"x")
        return path

    def test_a_missing_output_fails(self, tmp_path):
        result = verify.check_structure(
            fake_info(), tmp_path / "nope.mkv", ffprobe="ffprobe"
        )
        assert not result.ok

    def test_an_empty_output_fails(self, tmp_path):
        path = tmp_path / "out.mkv"
        path.write_bytes(b"")
        result = verify.check_structure(fake_info(), path, ffprobe="ffprobe")
        assert not result.ok
        assert "empty" in result.failures[0]

    def test_a_truncated_encode_is_caught_by_duration(self, tmp_path, monkeypatch):
        out = self._output(tmp_path)
        monkeypatch.setattr(
            verify, "probe",
            lambda p, f: fake_info(v_codec="hevc", duration_s=800.0, size_bytes=1 * GB),
        )
        result = verify.check_structure(fake_info(), out, ffprobe="ffprobe")
        assert not result.ok
        assert "truncated" in result.summary

    def test_dropping_a_dub_that_overhangs_the_credits_is_not_truncation(
        self, tmp_path, monkeypatch
    ):
        """The Wicked For Good case, and five others like it.

        The source's container runs to its longest stream -- an Italian dub
        4.5 minutes past the end of the picture. The remux drops that track, so
        the output's container ends with the video. Nothing was truncated.
        """
        out = self._output(tmp_path)
        source = fake_info(duration_s=8521.6, v_duration_s=8252.2, size_bytes=12 * GB)
        monkeypatch.setattr(
            verify, "probe",
            lambda p, f: fake_info(
                v_codec="hevc", duration_s=8252.3, v_duration_s=8252.2,
                size_bytes=8 * GB,
            ),
        )
        result = verify.check_structure(source, out, ffprobe="ffprobe")
        assert result.ok, result.summary

    def test_a_truncated_picture_is_still_caught_when_a_dub_overhangs(
        self, tmp_path, monkeypatch
    ):
        """The half of that comparison that must keep failing."""
        out = self._output(tmp_path)
        source = fake_info(duration_s=8521.6, v_duration_s=8252.2, size_bytes=12 * GB)
        monkeypatch.setattr(
            verify, "probe",
            lambda p, f: fake_info(
                v_codec="hevc", duration_s=7000.0, v_duration_s=7000.0,
                size_bytes=8 * GB,
            ),
        )
        result = verify.check_structure(source, out, ffprobe="ffprobe")
        assert not result.ok
        assert "truncated" in result.summary

    def test_duration_falls_back_to_the_container_when_the_picture_is_unmeasured(
        self, tmp_path, monkeypatch
    ):
        """Sources without per-stream durations get the old, blunter check."""
        out = self._output(tmp_path)
        monkeypatch.setattr(
            verify, "probe",
            lambda p, f: fake_info(v_codec="hevc", duration_s=800.0, size_bytes=1 * GB),
        )
        result = verify.check_structure(fake_info(), out, ffprobe="ffprobe")
        assert not result.ok
        assert "truncated" in result.summary

    def test_a_tagless_source_is_measured_rather_than_compared_to_its_container(
        self, tmp_path, monkeypatch
    ):
        """The Pride (2014) case: the seventh file lost to the same mistake.

        The source is a Bluray rip with no DURATION tag on its video stream, so
        its only recorded length is the container's -- which runs to the AC3
        track, 58.3s past the end of the picture. The output ffmpeg wrote does
        carry the tag. Comparing one against the other reported a 58.3s
        truncation in a file whose every timestamp matched the source's.
        """
        out = self._output(tmp_path)
        source = fake_info(duration_s=7280.7, v_duration_s=None, size_bytes=15 * GB)
        monkeypatch.setattr(
            verify, "probe",
            lambda p, f: fake_info(
                v_codec="hevc", duration_s=7280.7, v_duration_s=7222.4,
                size_bytes=6 * GB,
            ),
        )
        # The source's picture is not tagged, so it gets measured from packets.
        monkeypatch.setattr(
            verify.probe_module, "measure_picture_end",
            lambda path, ffprobe, **kw: 7222.3,
        )
        result = verify.check_structure(source, out, ffprobe="ffprobe")
        assert result.ok, result.summary

    def test_an_unmeasurable_source_falls_back_on_both_sides_at_once(
        self, tmp_path, monkeypatch
    ):
        """Never a picture on one side and a container on the other."""
        out = self._output(tmp_path)
        source = fake_info(duration_s=7280.7, v_duration_s=None, size_bytes=15 * GB)
        monkeypatch.setattr(
            verify, "probe",
            lambda p, f: fake_info(
                v_codec="hevc", duration_s=7280.7, v_duration_s=7222.4,
                size_bytes=6 * GB,
            ),
        )
        monkeypatch.setattr(
            verify.probe_module, "measure_picture_end",
            lambda path, ffprobe, **kw: None,
        )
        result = verify.check_structure(source, out, ffprobe="ffprobe")
        # Container against container: 7280.7 both sides, so still a pass.
        assert result.ok, result.summary

    def test_losing_the_audio_is_caught(self, tmp_path, monkeypatch):
        out = self._output(tmp_path)
        monkeypatch.setattr(
            verify, "probe",
            lambda p, f: fake_info(v_codec="hevc", size_bytes=1 * GB, audio=[]),
        )
        result = verify.check_structure(fake_info(), out, ffprobe="ffprobe")
        assert not result.ok
        assert "no audio" in result.summary

    def test_an_output_that_grew_is_rejected(self, tmp_path, monkeypatch):
        out = self._output(tmp_path)
        monkeypatch.setattr(
            verify, "probe",
            lambda p, f: fake_info(v_codec="hevc", size_bytes=4 * GB),
        )
        result = verify.check_structure(fake_info(), out, ffprobe="ffprobe")
        assert not result.ok
        assert "did not earn its time" in result.summary

    def test_the_wrong_codec_is_rejected(self, tmp_path, monkeypatch):
        out = self._output(tmp_path)
        monkeypatch.setattr(
            verify, "probe", lambda p, f: fake_info(size_bytes=1 * GB)
        )
        result = verify.check_structure(fake_info(), out, ffprobe="ffprobe")
        assert not result.ok
        assert "expected hevc" in result.summary

    def test_a_good_output_passes(self, tmp_path, monkeypatch):
        out = self._output(tmp_path)
        monkeypatch.setattr(
            verify, "probe",
            lambda p, f: fake_info(v_codec="hevc", size_bytes=1 * GB),
        )
        result = verify.check_structure(fake_info(), out, ffprobe="ffprobe")
        assert result.ok, result.summary

    def test_a_downscale_must_land_on_the_target_height(self, tmp_path, monkeypatch):
        out = self._output(tmp_path)
        monkeypatch.setattr(
            verify, "probe",
            lambda p, f: fake_info(v_codec="hevc", size_bytes=1 * GB, v_height=1080),
        )
        source = fake_info(v_width=3840, v_height=2160, size_bytes=20 * GB)
        assert verify.check_structure(
            source, out, ffprobe="ffprobe", expect_height=1080
        ).ok
        assert not verify.check_structure(
            source, out, ffprobe="ffprobe", expect_height=720
        ).ok


class TestQualityGate:
    def _score(self, value):
        return lambda *a, **k: vmaf.VmafScore(mean=value, min=value - 2, p1=value - 4)

    def test_every_sample_must_clear_the_bar(self, tmp_path, config, monkeypatch):
        scores = iter([96.0, 88.0, 97.0])
        monkeypatch.setattr(
            vmaf, "score",
            lambda *a, **k: vmaf.VmafScore(mean=next(scores), min=80.0, p1=70.0),
        )
        result = verify.check_quality(
            tmp_path / "src.mkv", tmp_path / "out.mkv", source=fake_info(),
            config=config, target_vmaf=95.0, work_dir=tmp_path,
        )
        assert not result.ok
        assert "below the" in result.summary

    def test_a_pass_records_the_samples(self, tmp_path, config, monkeypatch):
        monkeypatch.setattr(vmaf, "score", self._score(96.0))
        result = verify.check_quality(
            tmp_path / "src.mkv", tmp_path / "out.mkv", source=fake_info(),
            config=config, target_vmaf=95.0, work_dir=tmp_path,
        )
        assert result.ok
        assert len(result.samples) == config.quality.vmaf_sample_count

    def test_an_unmeasurable_score_is_never_a_pass(self, tmp_path, config, monkeypatch):
        """No libvmaf means no verification, and no verification means no delete."""
        monkeypatch.setattr(
            vmaf, "score", lambda *a, **k: vmaf.VmafScore(error="no libvmaf here")
        )
        result = verify.check_quality(
            tmp_path / "src.mkv", tmp_path / "out.mkv", source=fake_info(),
            config=config, target_vmaf=95.0, work_dir=tmp_path,
        )
        assert not result.ok
        assert "could not be measured" in result.summary

    def _scored_by_shift(self, monkeypatch, by_shift):
        """vmaf.score that answers per distorted shift, in frames at 24 fps."""
        calls = []

        def fake(*a, distorted_shift_s=0.0, **k):
            frames = round(distorted_shift_s * 24)
            calls.append(frames)
            mean, minimum = by_shift[frames]
            return vmaf.VmafScore(mean=mean, min=minimum, p1=minimum)

        monkeypatch.setattr(vmaf, "score", fake)
        return calls

    def _check(self, tmp_path, config, **kwargs):
        return verify.check_quality(
            tmp_path / "src.mkv", tmp_path / "out.mkv", source=fake_info(),
            config=config, target_vmaf=92.0, work_dir=tmp_path, **kwargs,
        )

    def test_a_sample_paired_one_frame_off_is_re_paired(self, tmp_path, config, monkeypatch):
        # Duplicate source timestamps: unshifted, frames score near zero.
        calls = self._scored_by_shift(monkeypatch, {0: (44.2, 0.0), 1: (93.0, 85.0), -1: (40.0, 0.0)})
        result = self._check(tmp_path, config)
        assert result.ok, result.summary
        assert "shifted +1 frame" in " ".join(result.warnings)
        # Found on the first try, so -1 is never paid for.
        assert -1 not in calls

    def test_re_pairing_keeps_the_best_shift_even_when_it_still_fails(
        self, tmp_path, config, monkeypatch
    ):
        self._scored_by_shift(monkeypatch, {0: (44.2, 0.0), 1: (60.0, 0.0), -1: (80.0, 10.0)})
        result = self._check(tmp_path, config)
        assert not result.ok
        assert "VMAF 80.0" in result.summary

    def test_a_plain_quality_miss_is_not_re_paired(self, tmp_path, config, monkeypatch):
        # No near-zero frames: a soft encode, not a pairing fault. Retrying
        # would only spend two more scoring runs on a file that fails anyway.
        calls = self._scored_by_shift(monkeypatch, {0: (87.0, 78.0)})
        result = self._check(tmp_path, config)
        assert not result.ok
        assert set(calls) == {0}

    def test_a_passing_sample_is_scored_once(self, tmp_path, config, monkeypatch):
        calls = self._scored_by_shift(monkeypatch, {0: (95.0, 2.0)})
        assert self._check(tmp_path, config).ok
        assert set(calls) == {0}

    def test_a_downscale_is_scored_at_its_target_height(self, tmp_path, config, monkeypatch):
        seen = {}

        def fake(*a, **k):
            seen.update(k)
            return vmaf.VmafScore(mean=95.0, min=90.0, p1=90.0)

        monkeypatch.setattr(vmaf, "score", fake)
        self._check(tmp_path, config, target_height=1080)
        assert seen["score_height"] == 1080

    def test_the_margin_allows_a_small_shortfall(self, tmp_path, config, monkeypatch):
        config.quality.vmaf_fail_margin = 3.0
        monkeypatch.setattr(vmaf, "score", self._score(92.5))
        result = verify.check_quality(
            tmp_path / "src.mkv", tmp_path / "out.mkv", source=fake_info(),
            config=config, target_vmaf=95.0, work_dir=tmp_path,
        )
        assert result.ok


class TestSampleOffsets:
    def test_samples_avoid_the_credits_at_both_ends(self):
        offsets = vmaf.sample_offsets(3600.0, 3, 20.0)
        assert len(offsets) == 3
        assert all(360.0 <= o <= 3240.0 for o in offsets)

    def test_a_very_short_file_still_gets_one_sample(self):
        assert vmaf.sample_offsets(10.0, 3, 20.0) == [0.0]

    def test_no_duration_means_no_samples(self):
        assert vmaf.sample_offsets(0.0, 3, 20.0) == []


# ------------------------------------------------------------------- streams


class TestStreamPlan:
    def test_keeps_the_best_english_track_and_maps_by_absolute_index(self, config):
        info = fake_info(audio=[
            audio(index=1, channels=2, language="eng"),
            audio(index=3, channels=6, language="eng"),
            audio(index=4, channels=6, language="fra"),
        ])
        plan = streams.build_stream_plan(info, config)

        assert plan.kept_audio == [3]
        assert sorted(plan.dropped_audio) == [1, 4]
        assert "-map" in plan.args and "0:3" in plan.args
        assert "0:4" not in plan.args

    def test_passthrough_audio_is_copied_not_re_encoded(self, config):
        plan = streams.build_stream_plan(fake_info(), config)
        assert "-c:a" in plan.args
        assert plan.args[plan.args.index("-c:a") + 1] == "copy"
        assert not plan.audio_transcoded

    def test_lossless_audio_is_transcoded_without_upmixing(self, config):
        info = fake_info(audio=[
            audio(index=1, codec="truehd", channels=2, bitrate=None)
        ])
        plan = streams.build_stream_plan(info, config)

        assert plan.audio_transcoded
        assert plan.args[plan.args.index("-c:a") + 1] == config.audio.target_codec
        # Stereo source stays stereo even though the target is 5.1.
        assert plan.args[plan.args.index("-ac") + 1] == "2"

    def test_a_forced_subtitle_survives_whatever_its_language(self, config):
        """Forced subs carry the foreign dialogue inside an English film."""
        info = fake_info(subs=[
            subtitle(index=5, language="eng"),
            subtitle(index=6, language="spa", forced=True),
            subtitle(index=7, language="deu"),
        ])
        plan = streams.build_stream_plan(info, config)

        assert sorted(plan.kept_subs) == [5, 6]
        assert plan.dropped_subs == [7]

    def test_kept_subtitles_bring_their_fonts_with_them(self, config):
        """An ASS track without its fonts is not the track we chose to keep.

        Anime rips attach the typeface the signs and songs are styled in. The
        first real remux dropped fifteen of them and nothing noticed, because
        nothing was looking.
        """
        info = fake_info(subs=[
            subtitle(index=14, language="eng"),
            subtitle(index=16, language="nor"),
        ])
        plan = streams.build_stream_plan(info, config)

        assert plan.kept_attachments
        assert "0:t?" in plan.args
        assert "fonts kept" in plan.summary

    def test_no_subtitles_means_no_fonts_worth_carrying(self, config):
        info = fake_info(subs=[subtitle(index=16, language="nor")])
        plan = streams.build_stream_plan(info, config)

        assert not plan.kept_subs
        assert not plan.kept_attachments
        assert "0:t?" not in plan.args
        assert "-sn" in plan.args

    def test_the_kept_track_is_made_default(self, config):
        plan = streams.build_stream_plan(fake_info(), config)
        assert "-disposition:a:0" in plan.args

    def test_a_japanese_only_file_keeps_its_audio(self, config):
        info = fake_info(audio=[audio(index=1, language="jpn", codec="aac")])
        plan = streams.build_stream_plan(info, config)
        assert plan.kept_audio == [1]
        assert plan.dropped_audio == []


# -------------------------------------------------------------------- worker


def seed_job(db, tmp_path, *, size=4096, hdr="sdr", action="encode"):
    """A real file on disk plus a matching pending decision."""
    source = tmp_path / "media" / "show.mkv"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(b"0" * size)
    stat = source.stat()

    now = time.time()
    db.execute(
        "INSERT INTO media_file (path, library_root, size_bytes, mtime, probe_version, "
        "probed_at, container, duration_s, v_codec, v_bit_depth, v_width, v_height, "
        "v_bitrate, v_fps, hdr_type, audio_json, first_seen, last_seen, missing) "
        "VALUES (?,?,?,?,1,?,'matroska,webm',2700.0,'h264',8,1920,1080,8000000,24.0,?,"
        "'[]',?,?,0)",
        (str(source), str(source.parent), stat.st_size, stat.st_mtime, now, hdr,
         now, now),
    )
    file_id = db.scalar("SELECT last_insert_rowid()")
    db.execute(
        "INSERT INTO decision (file_id, action, profile, reason, est_out_bytes, "
        "est_saved_bytes, est_cpu_seconds, priority, state, detail_json, "
        "estimate_basis, encoder, created_at) "
        "VALUES (?,?,'hevc_vaapi qp24','because',1000,3000,600,5.0,'pending',?,"
        "'ladder-bitrate','hevc_vaapi',?)",
        (file_id, action, '{"encoder": "hevc_vaapi", "quality": 24}', now),
    )
    return source, file_id, db.scalar("SELECT last_insert_rowid()")


class TestPreflight:
    def test_a_healthy_file_passes(self, db, config, tmp_path, monkeypatch):
        seed_job(db, tmp_path)
        monkeypatch.setattr(worker, "probe", lambda p, f: fake_info())
        row = worker.next_decision(db)
        assert worker.preflight(db, config, row).ok

    def test_protection_is_re_checked_against_the_fresh_probe(
        self, db, config, tmp_path, monkeypatch
    ):
        """The database says SDR; the file on disk is HDR. Disk wins.

        This is the case where an *arr upgrade replaced the release between
        planning and encoding. Trusting the plan here would flatten an HDR
        grade to 8-bit SDR and then delete the original.
        """
        seed_job(db, tmp_path, hdr="sdr")
        monkeypatch.setattr(worker, "probe", lambda p, f: fake_info(hdr_type="hdr10"))

        result = worker.preflight(db, config, worker.next_decision(db))

        assert not result.ok
        assert "protected" in result.error
        assert result.permanent

    def test_a_file_that_changed_on_disk_is_not_encoded(
        self, db, config, tmp_path, monkeypatch
    ):
        source, _, _ = seed_job(db, tmp_path)
        source.write_bytes(b"1" * 9999)  # different size than the row records
        monkeypatch.setattr(worker, "probe", lambda p, f: fake_info())

        result = worker.preflight(db, config, worker.next_decision(db))

        assert not result.ok
        assert "changed on disk" in result.error

    def test_a_missing_file_is_not_encoded(self, db, config, tmp_path, monkeypatch):
        source, _, _ = seed_job(db, tmp_path)
        source.unlink()
        result = worker.preflight(db, config, worker.next_decision(db))
        assert not result.ok
        assert "no longer exists" in result.error

    def test_the_free_space_floor_stops_work(self, db, config, tmp_path, monkeypatch):
        seed_job(db, tmp_path)
        config.safety.min_free_bytes = 500 * GB
        monkeypatch.setattr(worker, "probe", lambda p, f: fake_info())
        monkeypatch.setattr(swap, "free_bytes", lambda p: 10 * GB)

        result = worker.preflight(db, config, worker.next_decision(db))

        assert not result.ok
        assert "below the" in result.error
        # Not permanent: deleting something fixes it, and re-planning should not
        # throw the decision away.
        assert not result.permanent


class TestFailureStates:
    def test_a_stale_plan_returns_to_the_regenerable_pool(self, db, tmp_path):
        seed_job(db, tmp_path)
        row = worker.next_decision(db)
        worker._fail(db, row, "file changed on disk", permanent=True)
        assert db.scalar("SELECT state FROM decision") == "skipped"

    def test_a_real_failure_sticks(self, db, tmp_path):
        seed_job(db, tmp_path)
        row = worker.next_decision(db)
        worker._fail(db, row, "encode failed (1): boom")
        assert db.scalar("SELECT state FROM decision") == "failed"

    def test_failed_decisions_can_be_put_back_deliberately(self, db, tmp_path):
        seed_job(db, tmp_path)
        worker._fail(db, worker.next_decision(db), "encode failed")

        assert worker.retry_failed(db) == 1
        assert db.scalar("SELECT state FROM decision") == "pending"


class TestRecovery:
    def test_a_killed_run_leaves_nothing_stuck(self, db, tmp_path):
        seed_job(db, tmp_path)
        decision_id = db.scalar("SELECT id FROM decision")
        db.execute("UPDATE decision SET state='running' WHERE id=?", (decision_id,))
        db.execute(
            "INSERT INTO job (decision_id, state, attempts, started_at) "
            "VALUES (?, 'running', 1, ?)",
            (decision_id, time.time()),
        )

        assert worker.reclaim_stale(db) == 1
        assert db.scalar("SELECT state FROM decision") == "pending"
        assert db.scalar("SELECT state FROM job") == "interrupted"


class TestNowStillYieldsToStreams:
    """`--now` says "still pauses for streams" in its help. It has to mean it.

    The flag overrides the *schedule window*, so a run can be started at noon.
    It does not override the stream check: the box has one video engine, and an
    encode started while someone is watching fights Plex for it -- the single
    thing the schedule exists to prevent.
    """

    def test_now_yields_to_an_active_stream(self, db, config, tmp_path, monkeypatch):
        seed_job(db, tmp_path)
        monkeypatch.setattr(worker, "probe", lambda p, f: fake_info())
        monkeypatch.setattr(schedule, "tautulli_streams", lambda c: 1)

        stats = worker.run(db, config, ignore_schedule=True, progress=None)

        assert stats.attempted == 0
        assert "1 active stream" in stats.stopped_because

    def test_now_runs_at_any_hour_when_nobody_is_watching(
        self, db, config, tmp_path, monkeypatch
    ):
        seed_job(db, tmp_path)
        monkeypatch.setattr(worker, "probe", lambda p, f: fake_info())
        monkeypatch.setattr(schedule, "tautulli_streams", lambda c: 0)

        stats = worker.run(db, config, ignore_schedule=True, progress=None)

        assert stats.attempted == 1


def add_held(db, tmp_path, name="held.mkv"):
    """A second file whose output is encoded and waiting for review."""
    now = time.time()
    db.execute(
        "INSERT INTO media_file (path, library_root, size_bytes, mtime, probe_version, "
        "probed_at, container, duration_s, v_codec, v_bit_depth, v_width, v_height, "
        "v_bitrate, v_fps, hdr_type, audio_json, first_seen, last_seen, missing) "
        "VALUES (?,?,4096,0,1,?,'matroska,webm',2700.0,'h264',8,1920,1080,8000000,"
        "24.0,'sdr','[]',?,?,0)",
        (str(tmp_path / "media" / name), str(tmp_path / "media"), now, now, now),
    )
    db.execute(
        "INSERT INTO decision (file_id, action, reason, priority, state, created_at) "
        "VALUES (?, 'encode', 'because', 1.0, 'held', ?)",
        (db.scalar("SELECT last_insert_rowid()"), now),
    )


class TestWaitingOutAStream:
    """The run waits for a stream to end rather than ending with it.

    On 2026-09-08 job 1 finished at 19:50, someone was watching, `app work`
    exited, and the whole 22:00-07:00 window went unused.
    """

    @pytest.fixture
    def naps(self, monkeypatch):
        taken = []
        monkeypatch.setattr(worker, "_sleep", taken.append)
        return taken

    def test_a_stream_is_waited_out_and_work_resumes(
        self, db, config, tmp_path, monkeypatch, naps
    ):
        seed_job(db, tmp_path)
        monkeypatch.setattr(worker, "probe", lambda p, f: fake_info())
        streams = iter([1, 1, 0])
        monkeypatch.setattr(schedule, "tautulli_streams", lambda c: next(streams, 0))

        stats = worker.run(
            db, config, ignore_schedule=True, wait_for_streams=True, limit=1,
            progress=None,
        )

        assert stats.attempted == 1
        assert naps == [config.schedule.plex_poll_seconds] * 2

    def test_a_closed_window_still_ends_the_run(
        self, db, config, tmp_path, monkeypatch, naps
    ):
        """A stream ends within the hour. A shut window does not, and waiting
        on one would hold the lock all day."""
        seed_job(db, tmp_path)
        windows = iter([
            schedule.WorkWindow(False, 0, 0, "1 active stream(s)", paused=True),
            schedule.WorkWindow(False, 0, 0, "outside the night window"),
        ])
        monkeypatch.setattr(schedule, "may_work_now", lambda c: next(windows))

        stats = worker.run(db, config, wait_for_streams=True, progress=None)

        assert stats.attempted == 0
        assert stats.stopped_because == "outside the night window"
        assert len(naps) == 1

    def test_a_bad_config_reload_keeps_the_old_config(
        self, db, config, tmp_path, monkeypatch
    ):
        """A config.yaml saved half-way through an edit must not kill a night."""
        seed_job(db, tmp_path)
        monkeypatch.setattr(worker, "probe", lambda p, f: fake_info())
        monkeypatch.setattr(schedule, "tautulli_streams", lambda c: 0)

        def broken():
            raise ValueError("mapping values are not allowed here")

        stats = worker.run(
            db, config, ignore_schedule=True, limit=1, reload=broken, progress=None
        )

        assert stats.attempted == 1


class TestAlwaysOnGuards:
    def test_the_review_cap_stops_new_encodes(self, db, config, tmp_path, monkeypatch):
        seed_job(db, tmp_path)
        add_held(db, tmp_path)
        config.safety.max_held = 1
        monkeypatch.setattr(schedule, "tautulli_streams", lambda c: 0)

        stats = worker.run(db, config, execute=True, ignore_schedule=True, progress=None)

        assert stats.attempted == 0
        assert "1 output(s) are waiting for review" in stats.stopped_because

    def test_the_review_cap_is_moot_once_originals_are_replaced(
        self, db, config, tmp_path, monkeypatch
    ):
        """With deletion on nothing is held, so a leftover count must not
        block the queue."""
        seed_job(db, tmp_path)
        add_held(db, tmp_path)
        config.safety.max_held = 1
        config.safety.delete_original_on_success = True
        monkeypatch.setattr(worker, "probe", lambda p, f: fake_info())
        monkeypatch.setattr(schedule, "tautulli_streams", lambda c: 0)

        stats = worker.run(db, config, ignore_schedule=True, limit=1, progress=None)

        assert stats.attempted == 1

    def test_a_second_worker_is_refused(self, db, config, tmp_path, monkeypatch):
        """Its reclaim_stale would hand the first worker's live job out again."""
        seed_job(db, tmp_path)
        db.execute("UPDATE decision SET state='running'")
        monkeypatch.setattr(worker, "_acquire_lock", lambda c: None)

        stats = worker.run(db, config, ignore_schedule=True, progress=None)

        assert stats.attempted == 0
        assert "another worker" in stats.stopped_because
        assert db.scalar("SELECT state FROM decision") == "running"


class TestDryRun:
    def test_a_dry_run_reports_a_problem_without_recording_it(
        self, db, config, tmp_path, monkeypatch
    ):
        source, _, _ = seed_job(db, tmp_path)
        source.unlink()

        stats = worker.run(db, config, ignore_schedule=True, progress=None)

        assert stats.failed == 1
        # Still pending: a dry run reports, it does not decide.
        assert db.scalar("SELECT state FROM decision") == "pending"

    def test_a_dry_run_changes_nothing_and_terminates(
        self, db, config, tmp_path, monkeypatch
    ):
        seed_job(db, tmp_path)
        monkeypatch.setattr(worker, "probe", lambda p, f: fake_info())
        assert config.safety.dry_run is True

        stats = worker.run(db, config, ignore_schedule=True, progress=None)

        assert stats.attempted == 1
        assert stats.succeeded == 1
        assert db.scalar("SELECT state FROM decision") == "pending"
        assert db.scalar("SELECT COUNT(*) FROM job") == 0
        assert db.scalar("SELECT COUNT(*) FROM outcome") == 0

    def test_the_command_it_would_run_is_a_real_encode_command(
        self, db, config, tmp_path, monkeypatch
    ):
        seed_job(db, tmp_path)
        monkeypatch.setattr(worker, "probe", lambda p, f: fake_info())
        row = worker.next_decision(db)
        cmd, plan, spec = worker.build_command(
            row, fake_info(), config, dest=tmp_path / "out.mkv", threads=4
        )
        assert "hevc_vaapi" in cmd
        assert "-qp" in cmd
        assert str(tmp_path / "out.mkv") == cmd[-1]

    def test_a_remux_copies_the_video_stream(self, db, config, tmp_path, monkeypatch):
        seed_job(db, tmp_path, action="remux")
        monkeypatch.setattr(worker, "probe", lambda p, f: fake_info())
        row = worker.next_decision(db)
        cmd, _, spec = worker.build_command(
            row, fake_info(), config, dest=tmp_path / "out.mkv", threads=4
        )
        assert spec is None
        assert cmd[cmd.index("-c:v") + 1] == "copy"

    def test_progress_reporting_is_asked_for_machine_readably(self):
        cmd = worker.with_progress(["ffmpeg", "-i", "a.mkv", "out.mkv"])
        assert cmd[:4] == ["ffmpeg", "-progress", "pipe:1", "-nostats"]

    def test_a_loud_stderr_does_not_deadlock_the_progress_read(self, monkeypatch):
        """The failure that stopped the first real remux dead.

        ffmpeg dumps every stream to stderr before it opens the output, and a
        many-track source overruns the 64K pipe buffer doing it. stderr must not
        be a pipe we only drain after stdout closes, or ffmpeg blocks writing
        the banner while we block waiting for progress, for as long as anyone
        leaves it.
        """
        monkeypatch.setattr(worker, "with_progress", lambda cmd: cmd)
        noisy = (
            "import sys; "
            "sys.stderr.write('x' * 300_000); "
            "sys.stdout.write('out_time_ms=1000000' + chr(10))"
        )
        seen: list[float] = []
        code, stderr, _ = worker._run_with_progress(
            [sys.executable, "-c", noisy], timeout=60, on_progress=seen.append
        )
        assert code == 0
        assert len(stderr) == 300_000
        assert seen == [1.0]

    def test_a_silent_process_is_killed_at_the_deadline(self, monkeypatch):
        """The timeout has to hold even when no progress line ever arrives."""
        monkeypatch.setattr(worker, "with_progress", lambda cmd: cmd)
        code, stderr, elapsed = worker._run_with_progress(
            [sys.executable, "-c", "import time; time.sleep(120)"], timeout=1
        )
        assert code == -1
        assert "1s" in stderr
        assert elapsed < 60


class TestTheRecordItLeaves:
    """A finished job has to leave behind enough to calibrate the estimator.

    The worker deletes the decision the moment it replaces an original, and
    `outcome` is the only permanent record of what that job cost and returned.
    """

    def succeed(self, db, config, tmp_path, monkeypatch, *, delete=True):
        source, _, _ = seed_job(db, tmp_path)
        config.safety.dry_run = False
        config.safety.delete_original_on_success = delete

        out_info = fake_info(size_bytes=1500, path=str(source))
        monkeypatch.setattr(worker, "probe", lambda p, f: fake_info(path=str(source)))
        monkeypatch.setattr(
            worker, "_run_with_progress",
            lambda cmd, timeout, nice=0, on_progress=None: (0, "", 1234.0),
        )
        monkeypatch.setattr(
            verify, "check_structure",
            lambda *a, **k: verify.Verification(ok=True, out_info=out_info),
        )
        monkeypatch.setattr(
            verify, "check_quality",
            lambda *a, **k: verify.Verification(
                ok=True, vmaf_mean=94.5, vmaf_min=93.1, out_info=out_info
            ),
        )
        monkeypatch.setattr(
            swap, "install",
            lambda dest, src, delete_original: swap.InstallResult(
                ok=True, final_path=src, original_deleted=delete_original
            ),
        )
        monkeypatch.setattr(worker, "_adopt_output", lambda *a, **k: None)

        row = worker.next_decision(db)
        window = schedule.WorkWindow(True, 4, 0, "test", is_night=True)
        return worker.run_decision(
            db, config, row, window=window, dry_run=False, progress=None
        )

    def test_the_outcome_carries_what_calibration_needs(
        self, db, config, tmp_path, monkeypatch
    ):
        result = self.succeed(db, config, tmp_path, monkeypatch)
        assert result.ok, result.error

        row = db.one("SELECT * FROM outcome")
        assert row["est_out_bytes"] == 1000       # what the plan predicted
        assert row["after_bytes"] == 1500         # what it actually produced
        assert row["est_cpu_seconds"] == 600      # predicted
        assert row["cpu_seconds"] == 1234.0       # measured
        assert row["encoder"] == "hevc_vaapi"
        assert row["resolution"] == "1080p"
        assert row["content_class"] == "tv"

    def test_it_survives_the_decision_being_deleted(
        self, db, config, tmp_path, monkeypatch
    ):
        self.succeed(db, config, tmp_path, monkeypatch, delete=True)

        assert db.scalar("SELECT COUNT(*) FROM decision") == 0
        assert db.scalar("SELECT COUNT(*) FROM outcome") == 1
        assert db.scalar("SELECT COUNT(*) FROM job") == 1

    def test_calibration_can_read_it_back(self, db, config, tmp_path, monkeypatch):
        """End to end: a real job through the worker, measured by the module
        that corrects the estimator."""
        from app.plan import calibrate

        self.succeed(db, config, tmp_path, monkeypatch)
        report = calibrate.measure(db, min_samples=1)

        assert report.used == 1
        assert report.calibration.size_factor("ladder-bitrate") == pytest.approx(1.5)
        assert report.calibration.speed_factor("hevc_vaapi:1080p") == pytest.approx(
            1234.0 / 600
        )

    def test_installing_a_held_output_does_not_write_a_second_outcome(
        self, db, config, tmp_path, monkeypatch
    ):
        """One job, one row.

        Found by running the pipeline against real ffmpeg: three files produced
        six outcomes, because the encode records one and the later install
        recorded another. That doubles the reclaimed total on /activity and
        gives the estimator two votes for one file -- and the duplicate carries
        no encode time and no VMAF, because neither can be measured once the
        source has already been replaced.
        """
        self.succeed(db, config, tmp_path, monkeypatch, delete=False)
        assert db.scalar("SELECT COUNT(*) FROM outcome") == 1
        assert db.scalar("SELECT state FROM decision") == "held"

        config.safety.delete_original_on_success = True
        monkeypatch.setattr(
            verify, "check_structure",
            lambda *a, **k: verify.Verification(ok=True, out_info=fake_info(size_bytes=1500)),
        )
        scratch = db.scalar("SELECT scratch_path FROM job")
        Path(scratch).parent.mkdir(parents=True, exist_ok=True)
        Path(scratch).write_bytes(b"0" * 1500)

        stats = worker.install_held(db, config, progress=None)

        assert stats.succeeded == 1
        assert db.scalar("SELECT COUNT(*) FROM outcome") == 1
        row = db.one("SELECT * FROM outcome")
        assert row["original_deleted"] == 1
        # The encode's own measurements survive the install untouched.
        assert row["cpu_seconds"] == 1234.0
        assert row["vmaf_mean"] == 94.5

    def test_a_held_output_is_copied_to_the_review_dir(
        self, db, config, tmp_path, monkeypatch
    ):
        review = tmp_path / "media" / "vidsmasharr-test"
        config.safety.review_dir = review
        copied = []
        monkeypatch.setattr(
            swap, "copy_for_review",
            lambda output, where: copied.append((output, where)) or where / output.name,
        )

        result = self.succeed(db, config, tmp_path, monkeypatch, delete=False)

        assert len(copied) == 1
        assert copied[0][1] == review
        assert "copy to watch at" in result.note

    def test_nothing_is_copied_for_review_once_originals_are_replaced(
        self, db, config, tmp_path, monkeypatch
    ):
        config.safety.review_dir = tmp_path / "review"
        copied = []
        monkeypatch.setattr(
            swap, "copy_for_review", lambda *a: copied.append(a) or None
        )

        self.succeed(db, config, tmp_path, monkeypatch, delete=True)

        assert copied == []

    def test_installing_a_held_output_removes_its_review_copy(
        self, db, config, tmp_path, monkeypatch
    ):
        review = tmp_path / "review"
        self.succeed(db, config, tmp_path, monkeypatch, delete=False)

        config.safety.delete_original_on_success = True
        config.safety.review_dir = review
        monkeypatch.setattr(
            verify, "check_structure",
            lambda *a, **k: verify.Verification(ok=True, out_info=fake_info(size_bytes=1500)),
        )
        scratch = Path(db.scalar("SELECT scratch_path FROM job"))
        scratch.parent.mkdir(parents=True, exist_ok=True)
        scratch.write_bytes(b"0" * 1500)
        review.mkdir()
        (review / scratch.name).write_bytes(b"0" * 1500)

        stats = worker.install_held(db, config, progress=None)

        assert stats.succeeded == 1
        assert not (review / scratch.name).exists()

    def test_the_arr_is_told_only_once_the_original_is_really_gone(
        self, db, config, tmp_path, monkeypatch
    ):
        """While the output is held in scratch, the file in the library is
        still the one the *arr already knows about. Telling it to re-read an
        unchanged file would be noise at best, and at worst would rename
        something we have not touched."""
        from app.guard import arr_notify

        told = []
        monkeypatch.setattr(
            arr_notify, "notify_replaced",
            lambda cfg, path, progress=None: told.append(str(path)),
        )

        self.succeed(db, config, tmp_path, monkeypatch, delete=False)
        assert told == []

    def test_the_arr_is_told_when_the_original_is_replaced(
        self, db, config, tmp_path, monkeypatch
    ):
        from app.guard import arr_notify

        told = []
        monkeypatch.setattr(
            arr_notify, "notify_replaced",
            lambda cfg, path, progress=None: told.append(str(path)),
        )

        self.succeed(db, config, tmp_path, monkeypatch, delete=True)
        assert len(told) == 1

    def test_a_downscale_is_recorded_at_the_resolution_it_ran_at(
        self, db, config, tmp_path, monkeypatch
    ):
        """A 4K source downscaled to 1080p is a 1080p encode, and belongs with
        the other 1080p encodes when speed is calibrated."""
        seed_job(db, tmp_path)
        db.execute(
            "UPDATE decision SET detail_json=?",
            ('{"encoder": "hevc_vaapi", "quality": 24, "target_height": 1080}',),
        )
        db.execute("UPDATE media_file SET v_width=3840, v_height=2160")
        row = db.one("SELECT d.*, mf.library_root, NULL AS title_kind FROM decision d "
                     "JOIN media_file mf ON mf.id = d.file_id")
        info = fake_info(v_width=3840, v_height=2160)

        assert worker._outcome_shape(row, info, worker._detail(row)) == ("tv", "1080p")


class TestSafetyCeilings:
    def test_the_worker_stops_when_the_schedule_says_so(
        self, db, config, tmp_path, monkeypatch
    ):
        seed_job(db, tmp_path)
        monkeypatch.setattr(
            schedule, "may_work_now",
            lambda c: schedule.WorkWindow(False, 0, 0, "someone is watching"),
        )
        stats = worker.run(db, config, progress=None)

        assert stats.attempted == 0
        assert "watching" in stats.stopped_because

    def test_install_held_refuses_while_deletion_is_off(self, db, config):
        stats = worker.install_held(db, config, progress=None)
        assert stats.attempted == 0
        assert "delete_original_on_success is off" in stats.stopped_because


class TestApprovalFromReview:
    """Approving one output is a narrower permission than the master switch.

    `delete_original_on_success` says "install everything you verify, without
    asking". Ticking one file on /review says something better informed than
    that, and must not require turning the blanket switch on -- doing so used to
    open a window in which a *newly finished* encode could delete an original
    nobody had watched, because the worker re-reads config before every job.
    """

    def _held(self, db, config, tmp_path, monkeypatch, *, state="approved"):
        recorder = TestTheRecordItLeaves()
        recorder.succeed(db, config, tmp_path, monkeypatch, delete=False)
        assert db.scalar("SELECT state FROM decision") == "held"

        scratch = db.scalar("SELECT scratch_path FROM job")
        Path(scratch).parent.mkdir(parents=True, exist_ok=True)
        Path(scratch).write_bytes(b"0" * 1500)
        db.execute("UPDATE decision SET state=?", (state,))
        monkeypatch.setattr(
            verify, "check_structure",
            lambda *a, **k: verify.Verification(
                ok=True, out_info=fake_info(size_bytes=1500)
            ),
        )
        return scratch

    def test_an_approved_output_installs_with_the_master_switch_still_off(
        self, db, config, tmp_path, monkeypatch
    ):
        self._held(db, config, tmp_path, monkeypatch)
        assert config.safety.delete_original_on_success is False

        stats = worker.install_approved(db, config, progress=None)

        assert stats.succeeded == 1
        assert stats.deleted == 1
        assert db.scalar("SELECT COUNT(*) FROM decision") == 0
        assert db.one("SELECT * FROM outcome")["original_deleted"] == 1

    def test_a_held_output_nobody_approved_is_left_alone(
        self, db, config, tmp_path, monkeypatch
    ):
        self._held(db, config, tmp_path, monkeypatch, state="held")

        stats = worker.install_approved(db, config, progress=None)

        assert stats.attempted == 0
        assert db.scalar("SELECT state FROM decision") == "held"

    def test_install_held_still_refuses_without_the_master_switch(
        self, db, config, tmp_path, monkeypatch
    ):
        """The batch path keeps its old gate; only per-file approval bypasses it."""
        self._held(db, config, tmp_path, monkeypatch, state="held")

        stats = worker.install_held(db, config, progress=None)

        assert stats.attempted == 0
        assert "delete_original_on_success is off" in stats.stopped_because

    def test_the_loop_installs_held_outputs_once_the_master_switch_is_on(
        self, db, config, tmp_path, monkeypatch
    ):
        """No approval stage: with deletion on, nothing waits for a human."""
        self._held(db, config, tmp_path, monkeypatch, state="held")
        config.safety.delete_original_on_success = True
        monkeypatch.setattr(
            schedule, "may_work_now",
            lambda cfg: schedule.WorkWindow(True, 4, 0, "test", is_night=True),
        )

        stats = worker.run(db, config, limit=1, execute=True, progress=None)

        assert stats.installed == 1
        assert stats.deleted == 1
        assert db.scalar("SELECT COUNT(*) FROM decision") == 0
        assert db.one("SELECT * FROM outcome")["original_deleted"] == 1

    def test_the_loop_leaves_held_outputs_alone_while_the_switch_is_off(
        self, db, config, tmp_path, monkeypatch
    ):
        self._held(db, config, tmp_path, monkeypatch, state="held")
        monkeypatch.setattr(
            schedule, "may_work_now",
            lambda cfg: schedule.WorkWindow(True, 4, 0, "test", is_night=True),
        )

        stats = worker.run(db, config, limit=1, execute=True, progress=None)

        assert stats.installed == 0
        assert db.scalar("SELECT state FROM decision") == "held"

    def test_rejecting_removes_both_copies_and_never_the_original(
        self, db, config, tmp_path, monkeypatch
    ):
        review = tmp_path / "review"
        review.mkdir()
        config.safety.review_dir = review
        scratch = self._held(db, config, tmp_path, monkeypatch,
                             state="rejected_pending")
        watchable = review / Path(scratch).name
        watchable.write_bytes(b"0" * 1500)
        original = Path(db.scalar("SELECT path FROM media_file"))

        assert worker.discard_rejected(db, config, progress=None) == 1

        assert not Path(scratch).exists()
        assert not watchable.exists()
        assert original.exists(), "the original was never the file under review"
        assert db.scalar("SELECT state FROM decision") == "rejected"

    def test_a_rejected_decision_is_not_replanned_as_pending(
        self, db, config, tmp_path, monkeypatch
    ):
        self._held(db, config, tmp_path, monkeypatch, state="rejected_pending")
        worker.discard_rejected(db, config, progress=None)

        assert worker.next_decision(db) is None


class TestRecheckingQuarantine:
    """A verifier bug costs CPU, not data -- provided the output can be rejudged."""

    def _quarantine(self, db, config, tmp_path, monkeypatch):
        recorder = TestTheRecordItLeaves()
        recorder.succeed(db, config, tmp_path, monkeypatch, delete=False)
        scratch = Path(db.scalar("SELECT scratch_path FROM job"))

        # Put it where a failed verification would have left it.
        quarantine = Path(config.scratch_dir) / "quarantine"
        quarantine.mkdir(parents=True, exist_ok=True)
        held = quarantine / scratch.name
        held.write_bytes(b"0" * 1500)
        db.execute(
            "UPDATE job SET state='failed', error=? ",
            (f"output is 7222.4s against the source's 7280.7s (kept at {held})",),
        )
        db.execute("UPDATE decision SET state='failed'")
        db.execute("DELETE FROM outcome")
        return held

    def test_an_output_that_passes_now_becomes_held_not_installed(
        self, db, config, tmp_path, monkeypatch
    ):
        held = self._quarantine(db, config, tmp_path, monkeypatch)
        monkeypatch.setattr(
            verify, "check_structure",
            lambda *a, **k: verify.Verification(
                ok=True, out_info=fake_info(size_bytes=1500)
            ),
        )
        monkeypatch.setattr(
            verify, "check_quality",
            lambda *a, **k: verify.Verification(
                ok=True, vmaf_mean=95.5, out_info=fake_info(size_bytes=1500)
            ),
        )
        original = Path(db.scalar("SELECT path FROM media_file"))

        stats = worker.recheck_quarantined(db, config, progress=None)

        assert stats.recovered == 1
        assert db.scalar("SELECT state FROM decision") == "held"
        assert db.scalar("SELECT state FROM job") == "done"
        # Moved back out of quarantine, and the original still untouched.
        assert not held.exists()
        assert Path(db.scalar("SELECT scratch_path FROM job")).exists()
        assert original.exists()

    def test_it_is_scored_so_review_has_something_to_show(
        self, db, config, tmp_path, monkeypatch
    ):
        """The encode failed structurally, so VMAF never ran the first time."""
        self._quarantine(db, config, tmp_path, monkeypatch)
        monkeypatch.setattr(
            verify, "check_structure",
            lambda *a, **k: verify.Verification(
                ok=True, out_info=fake_info(size_bytes=1500)
            ),
        )
        scored = []
        monkeypatch.setattr(
            verify, "check_quality",
            lambda *a, **k: scored.append(1) or verify.Verification(
                ok=True, vmaf_mean=95.5, out_info=fake_info(size_bytes=1500)
            ),
        )

        worker.recheck_quarantined(db, config, progress=None)

        assert scored, "an encode must be scored before a human is asked to approve it"
        assert "95.5" in (db.scalar("SELECT vmaf_json FROM job") or "")

    def test_one_that_still_fails_stays_quarantined(
        self, db, config, tmp_path, monkeypatch
    ):
        held = self._quarantine(db, config, tmp_path, monkeypatch)
        monkeypatch.setattr(
            verify, "check_structure",
            lambda *a, **k: verify.Verification(ok=False, failures=["really truncated"]),
        )

        stats = worker.recheck_quarantined(db, config, progress=None)

        assert stats.recovered == 0
        assert stats.still_failing == 1
        assert held.exists()
        assert db.scalar("SELECT state FROM decision") == "failed"


class TestInstallIsAudible:
    """An hour of silent disk work reads as a hung worker.

    Installing approved outputs is a multi-gigabyte copy per file, and it is the
    one operation that deletes originals. It has to announce itself before the
    first copy starts and report each file as it lands, not summarise once the
    whole batch is done.
    """

    def test_the_batch_announces_itself_before_any_copying(
        self, db, config, tmp_path, monkeypatch
    ):
        approval = TestApprovalFromReview()
        approval._held(db, config, tmp_path, monkeypatch)
        said = []

        worker.install_approved(db, config, progress=said.append)

        assert said, "installing said nothing at all"
        assert "installing 1 approved output(s)" in said[0]
        assert "GB of originals to replace" in said[0]
        assert any("installed" in line for line in said[1:]), said

    def test_the_loop_passes_its_progress_through(
        self, db, config, tmp_path, monkeypatch
    ):
        """The regression: the loop used to call it with progress=None."""
        approval = TestApprovalFromReview()
        approval._held(db, config, tmp_path, monkeypatch)
        said = []

        monkeypatch.setattr(
            schedule, "may_work_now",
            lambda cfg: schedule.WorkWindow(True, 4, 0, "test", is_night=True),
        )
        worker.run(db, config, limit=1, execute=True, progress=said.append)

        assert any("installing 1 approved" in line for line in said), said


# Real stderr tails from the failures reviewed on 2026-09-17.
GPU_HANG_STDERR = """\
frame=84769 fps= 41 q=-0.0 size= 2470000KiB time=00:58:55.00 bitrate=5741.1kbits/s speed=1.69x
[vf#0:0 @ 0x55cd883a8d00] Error while filtering: Input/output error
[vf#0:0 @ 0x55cd883a8d00] Task finished with error code: -5 (Input/output error)
[out#0/matroska @ 0x55cd883a8d00] video:2170329KiB audio:279715KiB subtitle:26236KiB muxing overhead: 0.060581%
frame=84769 fps= 41 q=-0.0 Lsize= 2477780KiB time=00:58:55.53 bitrate=5741.1kbits/s speed=1.69x
Conversion failed!
"""

REINIT_STDERR = """\
[h264 @ 0x55c1add95540] SEI type 0 overread by 8 bits
Impossible to convert between the formats supported by the filter 'Parsed_null_0' and the filter 'auto_scale_0'
[vf#0:0 @ 0x55c1adcb3b80] Error reinitializing filters!
[vf#0:0 @ 0x55c1adcb3b80] Task finished with error code: -38 (Function not implemented)
[out#0/matroska @ 0x5611737917c0] video:2496KiB audio:440KiB subtitle:0KiB muxing overhead: 0.147426%
frame=  101 fps= 33 q=-0.0 Lsize=    2939KiB time=00:00:04.33 bitrate=5551.4kbits/s speed=1.43x
Conversion failed!
"""


class TestEncodeFailures:
    """Exit 251 is the iGPU hanging, not the file; everything else is the file."""

    def run_with_exits(self, db, config, tmp_path, monkeypatch, exits):
        source, _, _ = seed_job(db, tmp_path)
        config.safety.dry_run = False
        monkeypatch.setattr(worker, "probe", lambda p, f: fake_info(path=str(source)))
        outcomes = iter(exits)

        def fake_run(cmd, timeout, nice=0, on_progress=None):
            code, stderr = next(outcomes)
            return code, stderr, 100.0

        monkeypatch.setattr(worker, "_run_with_progress", fake_run)
        slept: list[float] = []
        monkeypatch.setattr(worker, "_sleep", slept.append)
        # Anything that gets as far as verification is a success for these tests.
        monkeypatch.setattr(
            verify, "check_structure",
            lambda *a, **k: verify.Verification(ok=False, failures=["stop here"]),
        )
        monkeypatch.setattr(swap, "quarantine", lambda *a, **k: None)

        said: list[str] = []
        row = worker.next_decision(db)
        window = schedule.WorkWindow(True, 4, 0, "test", is_night=True)
        result = worker.run_decision(
            db, config, row, window=window, dry_run=False, progress=said.append
        )
        return result, slept, said

    def test_a_gpu_hang_gets_one_more_go(self, db, config, tmp_path, monkeypatch):
        result, slept, said = self.run_with_exits(
            db, config, tmp_path, monkeypatch,
            [(251, GPU_HANG_STDERR), (0, "")],
        )

        assert "encode failed" not in (result.error or "")
        assert slept == [worker.GPU_HANG_PAUSE_S]
        assert any("GPU hang" in line for line in said), said
        jobs = db.query("SELECT state, attempts FROM job ORDER BY id")
        assert [(j["state"], j["attempts"]) for j in jobs][0] == ("failed", 1)
        assert jobs[1]["attempts"] == 2
        assert result.cpu_seconds == 200.0  # both attempts cost CPU

    def test_a_second_gpu_hang_fails_the_decision(
        self, db, config, tmp_path, monkeypatch
    ):
        result, slept, _ = self.run_with_exits(
            db, config, tmp_path, monkeypatch,
            [(251, GPU_HANG_STDERR), (251, GPU_HANG_STDERR)],
        )

        assert result.error.startswith("encode failed (251)")
        assert len(slept) == 1
        assert db.scalar("SELECT state FROM decision") == "failed"
        assert db.scalar("SELECT COUNT(*) FROM job WHERE state='failed'") == 2

    def test_other_exits_are_not_retried(self, db, config, tmp_path, monkeypatch):
        result, slept, _ = self.run_with_exits(
            db, config, tmp_path, monkeypatch, [(218, REINIT_STDERR)],
        )

        assert slept == []
        assert db.scalar("SELECT state FROM decision") == "failed"
        assert db.scalar("SELECT COUNT(*) FROM job") == 1
        assert "Error reinitializing filters" in result.error


class TestFfmpegErrorSummary:
    def test_it_keeps_the_cause_not_the_byte_count(self):
        summary = worker.ffmpeg_error_summary(REINIT_STDERR)
        assert "Impossible to convert" in summary
        assert "Function not implemented" in summary
        assert "muxing overhead" not in summary
        assert "Conversion failed!" not in summary

    def test_it_falls_back_to_the_tail_when_nothing_looks_like_an_error(self):
        assert worker.ffmpeg_error_summary("a\nb\nc\nd") == "b | c | d"

    def test_nothing_is_nothing(self):
        assert worker.ffmpeg_error_summary(None) == ""
