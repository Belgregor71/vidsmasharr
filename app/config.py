"""Configuration: YAML file in /config, overridable by VIDSMASHARR_* env vars.

Defaults are deliberately conservative. Anything that can delete data or spend
hours of CPU starts in its safe position and has to be turned on explicitly.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator

GB = 1024**3

# ---------------------------------------------------------------- sub-sections


class PlexConfig(BaseModel):
    enabled: bool = False
    url: str = "http://localhost:32400"
    token: str = ""
    # Directory holding com.plexapp.plugins.library.db. Mounted read-only; we
    # always copy before opening (see identity/plex.py) rather than touching the
    # live file while the server is running.
    db_dir: Path | None = None
    # Path prefix rewriting: Plex's view of a file vs ours inside the container.
    path_map: dict[str, str] = Field(default_factory=dict)


class ArrConfig(BaseModel):
    enabled: bool = False
    url: str = ""
    api_key: str = ""
    path_map: dict[str, str] = Field(default_factory=dict)
    # Seconds. Both the guard and Phase 1 identity ask for the WHOLE library in
    # one call -- Sonarr's /series and Radarr's /movie, which embeds every
    # movie's file record. Measured on the DS1019+ 2026-08-30: 46s for 2.6MB of
    # series, 27s for 11.6MB of movies. The old 30s default failed the first
    # outright and the second about half the time, and an *arr that is merely
    # slow is not an *arr that is down, so the generous value is the right one.
    timeout: float = 180.0
    # After we replace a file, ask this *arr to re-read it. Nothing on disk
    # changes -- it only updates the *arr's own idea of what the file is, which
    # is what lets the guard's custom format match it and what makes a later
    # `app arr-rename` able to propose anything. Off by default because it is a
    # write to something outside this project, however harmless.
    notify_on_replace: bool = False


class TautulliConfig(BaseModel):
    """Asked before Plex for "is anyone watching?" -- one small JSON call, and
    it does not need the Plex token."""
    enabled: bool = False
    url: str = ""
    api_key: str = ""
    timeout: float = 15.0


class GuardConfig(BaseModel):
    """The *arr guard: stop Sonarr and Radarr undoing every night of encoding.

    Left to themselves the *arrs keep hunting for a "better" release of a file
    they have already got, and a fresh H.264 download replaces -- and deletes --
    the HEVC file we spent hours producing.

    The lever is a custom format matching HEVC with a *positive* score. Sonarr
    and Radarr compare a candidate release's custom-format score against the
    score of the file already on disk, and reject anything that is not strictly
    better at the same quality. A high score on the file we made is therefore
    what protects it. A negative score would do the exact opposite -- it would
    make every H.264 release an upgrade over our work.
    """

    format_name: str = "vidsmasharr HEVC"
    # Matched against the release title, which is what an *arr scores a file
    # by. Written for .NET's regex engine as well as Python's, because
    # Sonarr runs it and we predict its result before writing anything:
    # both understand (?i) and a word boundary.
    match_regex: str = r"(?i)\b(?:[xh][\s._-]?265|hevc)\b"
    # Well clear of any hand-tuned score in a real profile, so our format wins
    # without needing to know what else the user scores.
    score: int = 1000
    # How many of the *arr's own files to sample when checking whether the
    # format actually matches the files it is meant to protect.
    sample_files: int = 200


class ScheduleConfig(BaseModel):
    # Full-speed window. Local time, HH:MM. Wraps past midnight.
    night_start: str = "23:00"
    night_end: str = "07:00"
    night_threads: int = 4
    # Outside the window we keep working but stay out of the way.
    day_enabled: bool = True
    day_threads: int = 1
    day_nice: int = 15
    # Suspend encoding entirely while someone is actually watching, so we do not
    # contend for /dev/dri and the disks with a live Plex stream.
    pause_when_streaming: bool = True
    # While paused for a stream, how often to ask Tautulli whether it has ended.
    plex_poll_seconds: int = 30
    # Once each night window the always-on worker scans the libraries and
    # re-plans, so new downloads join the queue without a hand-run scan.
    nightly_refresh: bool = True


class QualityConfig(BaseModel):
    movie_vmaf: float = 95.0
    tv_vmaf: float = 92.0
    # Never spend CPU for a rounding error: skip anything we predict will shrink
    # by less than this.
    savings_floor_pct: float = 20.0
    # Post-encode verification.
    vmaf_sample_count: int = 3
    vmaf_sample_seconds: int = 20
    vmaf_fail_margin: float = 3.0  # allowed shortfall below the target


class EncoderConfig(BaseModel):
    # "auto" resolves from bench results; explicit values override.
    preferred: Literal["auto", "vaapi", "qsv", "x265"] = "auto"
    vaapi_device: Path = Path("/dev/dri/renderD128")
    x265_preset: str = "slow"
    # Software x265 is ~3-6 fps on a J3455. Only files explicitly listed here
    # ever get it, and only in the night window.
    keepers_file: Path | None = None


class AudioConfig(BaseModel):
    keep_languages: list[str] = Field(default_factory=lambda: ["eng", "und"])
    # Copy through if the source track is already one of these and small enough.
    passthrough_codecs: list[str] = Field(
        default_factory=lambda: ["eac3", "ac3", "aac"]
    )
    passthrough_max_bitrate: int = 640_000
    target_codec: str = "eac3"
    target_bitrate: str = "640k"
    target_channels: int = 6
    keep_forced_subs: bool = True


class SafetyConfig(BaseModel):
    # Halt before starting a job if free space would drop below this.
    min_free_bytes: int = 250 * GB
    # Job needs room for the output plus headroom while it works.
    scratch_headroom_factor: float = 1.5
    # Master switch. While False the worker encodes and verifies but leaves the
    # original in place, so a first batch can be eyeballed on the TVs.
    delete_original_on_success: bool = False
    # Where a copy of each held output goes to be watched, e.g.
    # /media/vidsmasharr-test. Scratch is invisible to the NAS login user and
    # to Plex, so without this a trial batch cannot be looked at. A copy, not
    # a move: `install_held` installs from scratch, and removes the copy then.
    review_dir: Path | None = None
    # While originals are kept, stop starting encodes once this many outputs
    # are waiting to be watched and installed. An always-on worker in review
    # mode otherwise adds a night's output to the pile every night, unwatched.
    # None = no cap.
    max_held: int | None = None
    # Absolute ceiling on damage from a runaway loop.
    max_deletes_per_run: int = 50
    dry_run: bool = True


class PolicyConfig(BaseModel):
    # Target video bitrates (bits/sec) for HEVC output. Anything already at or
    # below its target is not worth re-encoding.
    target_bitrate_1080p: int = 3_500_000
    target_bitrate_720p: int = 1_800_000
    target_bitrate_sd: int = 1_000_000
    # SDR 4K is downscaled to 1080p; HDR 4K is never touched (8-bit hardware
    # encode only -- see rules.py).
    downscale_sdr_4k: bool = True
    # Below this, a file is not worth queueing at any ratio: it costs the same
    # per-file overhead as a big one and reclaims a fraction as much. The
    # library census found SD to be 35.7% of files but a small share of bytes,
    # which is exactly the shape this exists to filter out. Set to 0 to encode
    # everything regardless of size.
    min_source_bytes: int = 700 * 1024**2
    # Resolution tiers to leave alone entirely, e.g. ["sd"]. A tier can be
    # calibrated and still not be worth encoding: the 2026-09-08 sd rung
    # measured 79% of source, i.e. most of a night's CPU for a fifth of the
    # bytes. Named tiers still get the free audio-only remux if there is one --
    # this passes on the *encode*, not on the file.
    skip_resolutions: list[str] = Field(default_factory=list)
    # Don't let one big show monopolise the queue for weeks.
    max_queued_per_title: int = 25
    # Re-muxing purely to drop audio tracks is nearly free; do it when it buys
    # at least this much.
    audio_remux_min_saving_bytes: int = 300 * 1024 * 1024

    @field_validator("skip_resolutions")
    @classmethod
    def _known_tiers(cls, value: list[str]) -> list[str]:
        """A misspelt tier must not read as "encode everything".

        `skip_resolutions: [SD]` matching nothing is the same silent no-op this
        project has been bitten by twice: the config says one thing and the
        plan does another, and nothing in between says so.
        """
        known = {"2160p", "1080p", "720p", "sd"}
        cleaned = [tier.strip().lower() for tier in value]
        unknown = sorted(set(cleaned) - known)
        if unknown:
            raise ValueError(
                f"unknown resolution tier(s): {', '.join(unknown)}. "
                f"Known tiers are {', '.join(sorted(known))}"
            )
        return cleaned


# ---------------------------------------------------------------- root


class Config(BaseModel):
    libraries: list[Path] = Field(default_factory=list)
    scratch_dir: Path = Path("/scratch")
    config_dir: Path = Path("/config")

    plex: PlexConfig = Field(default_factory=PlexConfig)
    tautulli: TautulliConfig = Field(default_factory=TautulliConfig)
    sonarr: ArrConfig = Field(default_factory=ArrConfig)
    radarr: ArrConfig = Field(default_factory=ArrConfig)
    schedule: ScheduleConfig = Field(default_factory=ScheduleConfig)
    guard: GuardConfig = Field(default_factory=GuardConfig)
    quality: QualityConfig = Field(default_factory=QualityConfig)
    encoder: EncoderConfig = Field(default_factory=EncoderConfig)
    audio: AudioConfig = Field(default_factory=AudioConfig)
    safety: SafetyConfig = Field(default_factory=SafetyConfig)
    policy: PolicyConfig = Field(default_factory=PolicyConfig)

    ffmpeg: str = "ffmpeg"
    ffprobe: str = "ffprobe"
    # Scoring binary. jellyfin-ffmpeg has VAAPI but no libvmaf, so quality
    # scoring runs on a separate static build. Defaults to `ffmpeg` when unset,
    # which is right for a workstation where one binary does both.
    ffmpeg_vmaf: str = ""
    web_host: str = "0.0.0.0"
    web_port: int = 8330
    log_level: str = "INFO"

    @property
    def vmaf_ffmpeg(self) -> str:
        return self.ffmpeg_vmaf or self.ffmpeg

    @property
    def db_path(self) -> Path:
        return self.config_dir / "vidsmasharr.db"

    @property
    def profiles_path(self) -> Path:
        return self.config_dir / "profiles.yaml"

    # Video extensions we consider part of a media library.
    media_extensions: set[str] = Field(
        default_factory=lambda: {
            ".mkv", ".mp4", ".m4v", ".avi", ".mov", ".wmv",
            ".ts", ".m2ts", ".mpg", ".mpeg", ".vob", ".divx",
        }
    )


def _env_overrides() -> dict:
    """VIDSMASHARR_PLEX__TOKEN=abc -> {"plex": {"token": "abc"}}."""
    out: dict = {}
    prefix = "VIDSMASHARR_"
    for key, value in os.environ.items():
        if not key.startswith(prefix):
            continue
        path = key[len(prefix):].lower().split("__")
        cursor = out
        for part in path[:-1]:
            cursor = cursor.setdefault(part, {})
        cursor[path[-1]] = value
    return out


def _deep_merge(base: dict, overlay: dict) -> dict:
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _deep_merge(base[key], value)
        else:
            base[key] = value
    return base


def load_config(path: Path | None = None) -> Config:
    config_dir = Path(os.environ.get("VIDSMASHARR_CONFIG_DIR", "/config"))
    path = path or config_dir / "config.yaml"

    data: dict = {}
    if path.exists():
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    data.setdefault("config_dir", str(config_dir))
    _deep_merge(data, _env_overrides())
    return Config.model_validate(data)
